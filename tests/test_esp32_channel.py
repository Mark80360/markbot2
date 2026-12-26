"""ESP32 语音渠道：配置、语音分段、事件存储与固定流水线。"""

from __future__ import annotations

import http.client
import importlib
import importlib.util
import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHANNEL_DIR = REPO / "channels" / "esp32"
DEVICE_TOKEN = "token-kitchen-0123456789"


@pytest.fixture
def mods(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    for path in (str(REPO / "channels"), str(CHANNEL_DIR)):
        if path not in sys.path:
            monkeypatch.syspath_prepend(path)
    return {
        name: importlib.import_module(name)
        for name in ("esp32_common", "esp32_settings", "esp32_store", "esp32_bridge")
    }


def _wav() -> bytes:
    return b"RIFF" + (40).to_bytes(4, "little") + b"WAVE" + b"\x00" * 32


def _tts_wav() -> bytes:
    return b"RIFF" + (32).to_bytes(4, "little") + b"WAVE" + b"data" + b"\x00" * 32


class FakeAsr:
    def __init__(self, text: str = "打开客厅的灯") -> None:
        self.text = text
        self.paths: list[Path] = []

    def transcribe(self, path: Path) -> str:
        self.paths.append(Path(path))
        return self.text


class FakeTts:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.texts.append(text)
        return _tts_wav()


class FakeMarkBot:
    def __init__(self, events: list[dict] | None = None) -> None:
        self.events = list(events or [])
        self.submitted: list[dict] = []
        self.cancelled: list[str] = []
        self.confirms: list[tuple[str, bool]] = []
        self.block: threading.Event | None = None
        self.blocked = threading.Event()

    def submit_task(self, payload: dict):
        self.submitted.append(payload)
        return 202, {"task_id": "task-1", "session_id": payload.get("session_id", "")}

    def task_events(self, task_id: str, after: int, wait_s: float):
        if self.block is not None:
            self.blocked.set()
            self.block.wait(5)
        return 200, {"events": self.events[after:], "next": len(self.events)}

    def cancel_task(self, task_id: str):
        self.cancelled.append(task_id)
        return 200, {}

    def confirm(self, token: str, approved: bool):
        self.confirms.append((token, approved))
        return 200, {"ok": True}


def _settings(mods, tmp_path):
    settings_mod = mods["esp32_settings"]
    return settings_mod.Settings(
        host="0.0.0.0",
        port=8792,
        allow_from=("kitchen",),
        devices={"kitchen": DEVICE_TOKEN},
        state_dir=tmp_path / "state",
        session_db=tmp_path / "state" / "esp32.db",
        media_dir=tmp_path / "media",
        asr_enabled=True,
        asr_api_base="http://127.0.0.1:1/v1",
        asr_model="asr-test",
        asr_api_key="asr-key",
        tts_enabled=True,
        tts_api_base="http://127.0.0.1:1/v1",
        tts_model="tts-test",
        tts_api_key="tts-key",
        tts_voice="alloy",
        tts_format="wav",
    )


def _gateway(mods, tmp_path, markbot, asr=None, tts=None):
    settings = _settings(mods, tmp_path)
    store = mods["esp32_store"].Store(settings.session_db)
    gateway = mods["esp32_bridge"].Gateway(
        settings, store, markbot, asr or FakeAsr(), tts or FakeTts(), "local-token"
    )
    return gateway, store, settings


def _wait(predicate, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def test_load_settings_resolves_devices_and_services(mods, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        """
[channels.esp32]
allow_from = ["kitchen"]
port = 9000

[channels.esp32.devices]
kitchen = "secret:ESP32_KITCHEN_TOKEN"
ignored = "secret:OTHER_TOKEN"

[secrets]
ESP32_KITCHEN_TOKEN = "token-kitchen-0123456789"
OTHER_TOKEN = "token-other-0123456789"
TRANSCRIPTION_API_KEY = "asr-secret"
TTS_API_KEY = "tts-secret"

[transcription]
provider = "openai"
language = "zh"

[tts]
provider = "openai"
model = "tts-1"
voice = "nova"
""",
        encoding="utf-8",
    )
    settings = mods["esp32_settings"].load_settings(config)
    assert settings.devices == {"kitchen": DEVICE_TOKEN}
    assert "ignored" not in settings.devices
    assert settings.port == 9000
    assert settings.callback_base == "http://127.0.0.1:9000"
    assert settings.asr_enabled and settings.asr_provider == "openai"
    assert settings.asr_api_key == "asr-secret" and settings.asr_language == "zh"
    assert settings.tts_enabled and settings.tts_api_key == "tts-secret"
    assert settings.tts_voice == "nova" and settings.tts_format == "wav"


def test_load_settings_rejects_weak_or_missing_device_tokens(mods, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        """
[channels.esp32]
allow_from = ["kitchen"]
[channels.esp32.devices]
kitchen = "short"
""",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit):
        mods["esp32_settings"].load_settings(config)


def test_speech_segmenter_skips_code_and_speaks_sentences(mods):
    segmenter = mods["esp32_bridge"].SpeechSegmenter(max_chars=80)
    assert segmenter.feed("开始。``") == ["开始。"]
    assert segmenter._pending == "``"  # noqa: SLF001 - 跨 delta 的半个围栏
    assert segmenter.feed("`code```结束。") == ["结束。"]
    assert segmenter.flush() == []

    plain = mods["esp32_bridge"].SpeechSegmenter(max_chars=80)
    assert plain.feed("**加粗** 和 [链接](https://example.com/a)。") == ["加粗 和 链接。"]


def test_store_turns_events_and_idempotency(mods, tmp_path):
    settings = _settings(mods, tmp_path)
    store = mods["esp32_store"].Store(settings.session_db)
    first, created = store.create_turn("kitchen", "u1", "esp32.kitchen.aaaa")
    assert created and first["state"] == "transcribing"
    again, created_again = store.create_turn("kitchen", "u1", "esp32.kitchen.aaaa")
    assert not created_again and again["turn_id"] == first["turn_id"]
    assert store.active_turn("kitchen")["turn_id"] == first["turn_id"]

    seq1 = store.add_event("kitchen", "turn.status", {"state": "thinking"})
    seq2 = store.add_event("kitchen", "turn.delta", {"text": "你好"})
    events = store.events_after("kitchen", 0, 0)
    assert [event["seq"] for event in events] == [seq1, seq2]
    assert events[1]["text"] == "你好"
    assert store.head_seq("kitchen") == seq2
    assert store.events_after("other", 0, 0) == []

    assert store.finish_turn(first["turn_id"], "cancelled") is True
    assert store.finish_turn(first["turn_id"], "done") is False
    assert store.active_turn("kitchen") is None
    store.set_session("kitchen", "esp32.kitchen.bbbb")
    assert store.get_session("kitchen") == "esp32.kitchen.bbbb"


def test_gateway_pipeline_streams_text_audio_and_done(mods, tmp_path):
    markbot = FakeMarkBot(
        events=[
            {"type": "delta", "text": "好的。"},
            {"type": "delta", "text": "灯已经打开。"},
            {"type": "done", "state": "completed", "text": "好的。灯已经打开。", "error": None},
        ]
    )
    asr = FakeAsr()
    tts = FakeTts()
    gateway, store, settings = _gateway(mods, tmp_path, markbot, asr, tts)
    assert gateway.authenticate("kitchen", DEVICE_TOKEN)
    assert not gateway.authenticate("kitchen", "wrong")
    assert not gateway.authenticate("unknown", DEVICE_TOKEN)

    status, payload = gateway.submit_utterance("kitchen", _wav(), "utt-1")
    assert status == 202 and payload["state"] == "transcribing"
    turn_id = payload["turn_id"]
    _wait(lambda: store.get_turn(turn_id)["state"] == "done")

    record = store.get_turn(turn_id)
    assert record["text"] == "好的。灯已经打开。"
    assert record["transcript"] == "打开客厅的灯"
    events = store.events_after("kitchen", 0, 0)
    kinds = [event["type"] for event in events]
    assert "turn.transcript" in kinds
    assert kinds.count("turn.delta") == 2
    assert kinds.count("turn.audio") == 2
    assert kinds[-1] == "turn.done"
    assert tts.texts == ["好的。", "灯已经打开。"]

    submitted = markbot.submitted[0]
    assert submitted["prompt"] == "打开客厅的灯"
    assert submitted["channel"] == "esp32"
    assert submitted["session_id"] == record["session_id"]
    assert "grants" not in submitted and "project" not in submitted
    assert submitted["notify_hook"]["url"] == "http://127.0.0.1:8792/notify"
    assert submitted["notify_hook"]["chat_id"] == "kitchen"
    assert submitted["confirm_hook"]["url"] == "http://127.0.0.1:8792/confirm-request"
    assert submitted["idempotency_key"].startswith("esp32-")

    audio_events = [event for event in events if event["type"] == "turn.audio"]
    for event in audio_events:
        name = event["url"].rsplit("/", 1)[-1]
        path = gateway.audio_file("kitchen", turn_id, name)
        assert path is not None and path.is_file()
        assert gateway.audio_file("other", turn_id, name) is None
    assert not asr.paths[0].exists()  # keep_audio=false 时原始录音删除

    dup_status, dup = gateway.submit_utterance("kitchen", _wav(), "utt-1")
    assert dup_status == 202 and dup["deduplicated"] is True
    assert len(markbot.submitted) == 1
    assert settings.callback_base == "http://127.0.0.1:8792"


def test_gateway_active_turn_conflict_confirm_and_cancel(mods, tmp_path):
    markbot = FakeMarkBot(events=[])
    markbot.block = threading.Event()
    gateway, store, _ = _gateway(mods, tmp_path, markbot)
    status, payload = gateway.submit_utterance("kitchen", _wav(), "utt-1")
    assert status == 202
    turn_id = payload["turn_id"]
    _wait(lambda: store.get_turn(turn_id)["task_id"] == "task-1")
    assert markbot.blocked.wait(2)

    with pytest.raises(mods["esp32_bridge"].GatewayError) as exc:
        gateway.submit_utterance("kitchen", _wav(), "utt-2")
    assert exc.value.status == 409
    assert exc.value.extra["active_turn"]["turn_id"] == turn_id

    assert gateway.confirm_request(
        {"chat_id": "kitchen", "token": "confirm-token", "title": "执行命令", "message": "ls"}
    )
    confirms = [event for event in store.events_after("kitchen", 0, 0) if event["type"] == "confirm"]
    assert len(confirms) == 1 and confirms[0]["title"] == "执行命令"
    with pytest.raises(mods["esp32_bridge"].GatewayError):
        gateway.confirm_reply("other", confirms[0]["confirm_id"], False)
    result = gateway.confirm_reply("kitchen", confirms[0]["confirm_id"], True)
    assert result["ok"] is True
    assert markbot.confirms == [("confirm-token", True)]

    cancelled = gateway.cancel_turn("kitchen", turn_id)
    assert cancelled["state"] == "cancelled"
    assert markbot.cancelled == ["task-1"]
    _wait(lambda: store.get_turn(turn_id)["state"] == "cancelled")
    dones = [
        event
        for event in store.events_after("kitchen", 0, 0)
        if event["type"] == "turn.done" and event["turn_id"] == turn_id
    ]
    assert len(dones) == 1 and dones[0]["state"] == "cancelled"

    # 没有进行中的轮次时确认直接拒绝，避免 MarkBot 悬挂等待
    assert gateway.confirm_request({"chat_id": "kitchen", "token": "late-token"})
    assert markbot.confirms[-1] == ("late-token", False)
    markbot.block.set()


def test_notify_and_channel_entry(mods, tmp_path):
    markbot = FakeMarkBot()
    gateway, store, _ = _gateway(mods, tmp_path, markbot)
    assert gateway.notify_result({"chat_id": "kitchen", "text": "早报好了", "priority": "urgent"})
    events = store.events_after("kitchen", 0, 0)
    assert events[0]["type"] == "notification" and events[0]["priority"] == "urgent"
    assert not gateway.notify_result({"chat_id": "unknown", "text": "x"})

    spec = importlib.util.spec_from_file_location("esp32_channel_entry", CHANNEL_DIR / "channel.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("main", "make_handler", "check"):
        assert hasattr(module, name)


def test_gateway_recognizes_esp32_channel(tmp_path):
    from markbot.cli import gateway as gateway_module

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        "[channels.esp32]\nallow_from = ['kitchen']\n", encoding="utf-8"
    )
    assert "esp32" in gateway_module._enabled_channels(home)
    script = gateway_module._channel_script("esp32")
    assert script is not None and script.name == "channel.py"


class _FakeGateway:
    def __init__(self, settings):
        self.settings = settings
        self.auth_token = "local-token"
        self.calls = []

    def authenticate(self, device_id, token):
        return device_id == "kitchen" and token == "dev-token"

    def hello(self, device_id):
        return {"device_id": device_id, "head": 7, "active_turn": None}

    def submit_utterance(self, device_id, audio, utterance_id):
        self.calls.append(("utterance", device_id, len(audio), utterance_id))
        return 202, {"turn_id": "t1", "state": "transcribing"}

    def poll_events(self, device_id, after, wait_s):
        self.calls.append(("poll", device_id, after, wait_s))
        return {"events": [], "head": 7}

    def notify_result(self, payload):
        self.calls.append(("notify", payload))
        return True

    def confirm_request(self, payload):
        self.calls.append(("confirm", payload))
        return True

    def audio_file(self, device_id, turn_id, name):
        return None


def test_http_device_auth_and_internal_callbacks(mods, monkeypatch, tmp_path):
    settings = mods["esp32_settings"].Settings(host="127.0.0.1", port=0)
    gateway = _FakeGateway(settings)
    spec = importlib.util.spec_from_file_location("esp32_channel_http", CHANNEL_DIR / "channel.py")
    assert spec and spec.loader
    channel_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(channel_module)
    server = ThreadingHTTPServer(("127.0.0.1", 0), channel_module.make_handler(gateway, settings))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    device_headers = {"X-Device-Id": "kitchen", "X-Device-Token": "dev-token"}

    def call(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw.decode("utf-8")) if raw else {}
        finally:
            conn.close()

    try:
        status, payload = call("GET", "/health")
        assert status == 200 and payload["status"] == "ok"
        status, _ = call("GET", "/v1/hello")
        assert status == 401
        status, payload = call("GET", "/v1/hello", headers=device_headers)
        assert status == 200 and payload["head"] == 7

        status, payload = call(
            "POST",
            "/v1/utterances",
            body=_wav(),
            headers={
                **device_headers,
                "Content-Type": "audio/wav",
                "X-Utterance-Id": "u1",
            },
        )
        assert status == 202 and payload["turn_id"] == "t1"
        assert ("utterance", "kitchen", len(_wav()), "u1") in gateway.calls

        status, payload = call("GET", "/v1/events?after=3&wait=0", headers=device_headers)
        assert status == 200 and payload["events"] == []
        assert ("poll", "kitchen", 3, 0.0) in gateway.calls

        notify = json.dumps({"chat_id": "kitchen", "text": "hi"}).encode()
        status, _ = call(
            "POST",
            "/notify",
            body=notify,
            headers={"Content-Type": "application/json", "X-MarkBot-Token": "local-token"},
        )
        assert status == 200
        assert any(call_item[0] == "notify" for call_item in gateway.calls)
        status, _ = call(
            "POST",
            "/notify",
            body=notify,
            headers={"Content-Type": "application/json", "X-MarkBot-Token": "wrong"},
        )
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
