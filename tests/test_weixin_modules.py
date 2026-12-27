"""微信渠道模块契约：可独立导入、纯函数行为、队列/确认/会话映射。"""

from __future__ import annotations

import base64
import importlib
from pathlib import Path

import pytest

CHANNEL_DIR = Path(__file__).resolve().parents[1] / "channels" / "weixin"
MODULES = [
    "weixin_common",
    "weixin_settings",
    "weixin_store",
    "weixin_client",
    "weixin_gateway",
]


@pytest.fixture
def channel_path(monkeypatch):
    monkeypatch.syspath_prepend(str(CHANNEL_DIR))
    return CHANNEL_DIR


@pytest.fixture
def settings(channel_path, tmp_path):
    settings_module = importlib.import_module("weixin_settings")
    return settings_module.Settings(
        token="test-token",
        base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c",
        route_tag="",
        state_dir=tmp_path / "state",
        session_db=tmp_path / "weixin.db",
        media_dir=tmp_path / "media",
        allow_from=("u1",),
        media_roots=(tmp_path,),
        markbot_url="http://127.0.0.1:8787",
        markbot_timeout_s=10.0,
        poll_timeout_s=35,
        host="127.0.0.1",
        port=8791,
        workers=2,
        async_tasks=False,
        task_wait_s=60.0,
        send_typing=False,
        max_message_len=1800,
    )


class FakeClient:
    """只实现网关用到的接口，不触网。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.context_tokens: dict[str, str] = {}
        self.typing: list[tuple[str, bool]] = []

    def remember_context_token(self, user_id: str, token: str) -> None:
        if token:
            self.context_tokens[user_id] = token

    def context_token(self, user_id: str) -> str:
        return self.context_tokens.get(user_id, "")

    def send_answer(self, user_id, text, media=None):
        self.sent.append({"user": user_id, "text": text, "media": media or []})
        return True

    def download_media(self, typed_item, media_type, filename=None):
        return None

    def transcribe(self, path):
        return ""

    def set_typing(self, user_id, typing):
        self.typing.append((user_id, typing))


def _gateway(tmp_path, monkeypatch, settings):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    gateway_module = importlib.import_module("weixin_gateway")
    store_module = importlib.import_module("weixin_store")
    client = FakeClient()
    gateway = gateway_module.Gateway(
        settings, store_module.Store(settings.session_db), client
    )
    return gateway, client


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(channel_path, name):
    assert importlib.import_module(name) is not None


def test_entry_exposes_runtime_names(channel_path):
    # 飞书与微信的入口都叫 channel.py：按文件路径加载，避免命中 sys.modules 里的另一个
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "weixin_channel_entry", CHANNEL_DIR / "channel.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("main", "make_handler", "poll_loop", "check", "Gateway"):
        assert hasattr(module, name), name


def test_layering_has_no_back_edges(channel_path):
    """纯函数/公共模块不能反向依赖网关或入口。"""
    import ast

    forbidden = {
        "weixin_common": {m for m in MODULES if m != "weixin_common"},
        "weixin_settings": {"weixin_client", "weixin_gateway", "channel"},
        "weixin_store": {"weixin_client", "weixin_gateway", "channel"},
        "weixin_client": {"weixin_gateway", "channel"},
        "weixin_gateway": {"channel"},
    }
    for module, bad in forbidden.items():
        tree = ast.parse((CHANNEL_DIR / f"{module}.py").read_text(encoding="utf-8"))
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert not (imported & bad), (module, imported & bad)


def test_split_balances_fences_and_length(channel_path):
    common = importlib.import_module("weixin_common")
    text = "开头\n```python\n" + "x = 1\n" * 400 + "```\n结尾"
    chunks = common.split_weixin_message(text, 300)
    assert len(chunks) > 1
    assert all(len(chunk) <= 300 for chunk in chunks)
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0, chunk[-40:]


def test_sanitize_keeps_code_untouched(channel_path):
    common = importlib.import_module("weixin_common")
    text = "普通 <tag> 文本\n`<b>` 行内\n```\n<a>\n```"
    out = common.sanitize_weixin_markdown(text)
    assert "普通 ＜tag＞ 文本" in out
    assert "`<b>`" in out
    assert "```\n<a>\n```" in out


def test_sanitize_keeps_remote_images_and_drops_local_paths(channel_path, tmp_path):
    common = importlib.import_module("weixin_common")
    remote = "![图](https://example.com/a.png)"
    out = common.sanitize_weixin_markdown(f"远程 {remote}")
    assert remote in out
    picture = tmp_path / "local.png"
    picture.write_bytes(b"png")
    local_out = common.sanitize_weixin_markdown(f"本地 ![图]({picture})")
    assert str(picture) not in local_out
    assert "![" not in local_out


def test_local_media_extraction_skips_code(channel_path, tmp_path):
    common = importlib.import_module("weixin_common")
    picture = tmp_path / "shot.png"
    picture.write_bytes(b"png")
    assert common.extract_local_media(f"```\n![图]({picture})\n```") == []
    assert common.extract_local_media(f"![图]({picture})", (tmp_path,)) == [str(picture.resolve())]
    assert str(picture) not in common.strip_local_media_markdown(f"![图]({picture})")


def test_load_settings_from_config(channel_path, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[channels.weixin]",
                'markbot_url = "http://127.0.0.1:9999"',
                'allow_from = ["u1", "u2"]',
                "workers = 3",
                'state_dir = "{}"'.format(str(tmp_path / "state").replace("\\", "\\\\")),
                "[secrets]",
                'WEIXIN_TOKEN = "secret-token"',
                "[transcription]",
                "enabled = false",
            ]
        ),
        encoding="utf-8",
    )
    settings_module = importlib.import_module("weixin_settings")
    loaded = settings_module.load_settings(config)
    assert loaded.token == "secret-token"
    assert loaded.allow_from == ("u1", "u2")
    assert loaded.workers == 3
    assert loaded.markbot_url == "http://127.0.0.1:9999"
    assert loaded.session_db == tmp_path / "state" / "weixin.db"
    assert loaded.transcribe_enabled is False


def test_store_dedupe_session_and_outbox(channel_path, tmp_path):
    store_module = importlib.import_module("weixin_store")
    store = store_module.Store(tmp_path / "weixin.db")
    assert store.first_seen("msg:1") is True
    assert store.first_seen("msg:1") is False
    store.set_session("weixin:u1", "sess-1")
    assert store.get_session("weixin:u1") == "sess-1"
    item = store.outbox_add("u1", "hello", lease_s=0)
    due = [row for row in store.outbox_due() if row["id"] == item]
    assert due and due[0]["chat_id"] == "u1"
    assert store.outbox_result(item, False, error="boom") == "pending"


def test_allow_from_hot_reload(channel_path, settings, tmp_path, monkeypatch):
    """改完配置不用重启：被拒绝时会重读一次，命中新白名单即放行。"""
    import dataclasses
    import os

    config = tmp_path / "config.toml"
    config.write_text('[channels.weixin]\nallow_from = ["u2"]\n', encoding="utf-8")
    custom = dataclasses.replace(settings, allow_from=("u2",), config_path=config)
    gateway, _client = _gateway(tmp_path, monkeypatch, custom)
    assert gateway._is_allowed("u2") is True
    assert gateway._is_allowed("u1") is False

    config.write_text('[channels.weixin]\nallow_from = ["u1"]\n', encoding="utf-8")
    stat = config.stat()
    os.utime(config, (stat.st_atime, stat.st_mtime + 10))
    assert gateway._is_allowed("u1") is True


def test_gateway_shard_is_stable(channel_path, settings, tmp_path, monkeypatch):
    gateway, _client = _gateway(tmp_path, monkeypatch, settings)
    assert gateway._shard_of({"from_user_id": "u1"}) == gateway._shard_of(
        {"from_user_id": "u1"}
    )
    assert gateway._shard_of({"from_user_id": "u1"}) < len(gateway.queues)


def test_process_replies_and_saves_session(channel_path, settings, tmp_path, monkeypatch):
    gateway, client = _gateway(tmp_path, monkeypatch, settings)
    monkeypatch.setattr(
        gateway, "_ask_markbot", lambda *a, **k: {"text": "好的", "session_id": "s1"}
    )
    monkeypatch.setattr(gateway, "_reply", lambda chat_id, text, **k: client.send_answer(chat_id, text))
    gateway.process(
        {
            "message_id": "m1",
            "from_user_id": "u1",
            "message_type": 1,
            "context_token": "ctx",
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        }
    )
    assert client.context_tokens["u1"] == "ctx"
    assert gateway._store.get_session("weixin:u1") == "s1"
    assert client.sent and client.sent[-1]["text"] == "好的"

    # 同一条消息重复投递只处理一次
    gateway.process(
        {
            "message_id": "m1",
            "from_user_id": "u1",
            "message_type": 1,
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        }
    )
    assert len(client.sent) == 1


def test_image_note_uses_kernel_convention(channel_path, settings, tmp_path, monkeypatch):
    """图片提示词必须是 [image: 路径]，kernel 的视觉管线靠它识别渠道图片。"""
    gateway, client = _gateway(tmp_path, monkeypatch, settings)
    picture = tmp_path / "photo.jpg"
    picture.write_bytes(b"jpg")
    monkeypatch.setattr(client, "download_media", lambda *a, **k: picture)
    content, media = gateway._collect_content({"item_list": [{"type": 2, "image_item": {}}]})
    assert f"[image: {picture}]" in content
    assert media == [str(picture)]


def test_confirmation_round_trip(channel_path, settings, tmp_path, monkeypatch):
    gateway, client = _gateway(tmp_path, monkeypatch, settings)
    monkeypatch.setattr(gateway, "_reply", lambda chat_id, text, **k: client.send_answer(chat_id, text))
    assert gateway.request_confirmation(
        {"chat_id": "u1", "token": "t" * 8, "title": "执行命令", "message": "rm -rf"}
    )
    assert "需要授权" in client.sent[-1]["text"]

    confirmed: list[bool] = []
    monkeypatch.setattr(gateway, "_send_confirm", lambda token, ok: confirmed.append(ok))
    handled = gateway.intercept_confirmation(
        {
            "message_id": "m2",
            "from_user_id": "u1",
            "message_type": 1,
            "item_list": [{"type": 1, "text_item": {"text": "1"}}],
        }
    )
    assert handled is True
    assert confirmed == [True]


def test_core_command_without_session(channel_path, settings, tmp_path, monkeypatch):
    gateway, client = _gateway(tmp_path, monkeypatch, settings)
    calls: list[tuple] = []

    def fake_call(method, path, payload=None, *, timeout=15):
        calls.append((method, path, payload))
        return 409, {"ok": False, "text": "当前没有进行中的会话。"}

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    monkeypatch.setattr(gateway, "_reply", lambda chat_id, text, **k: client.send_answer(chat_id, text))
    assert gateway._handle_command("weixin:u1", "u1", "/stop") is True
    assert calls == [
        ("POST", "/commands", {"command": "stop", "args": "", "chat_id": "u1"})
    ]
    assert "没有进行中的会话" in client.sent[-1]["text"]


def test_client_send_text_splits_and_requires_context(channel_path, settings, monkeypatch):
    client_module = importlib.import_module("weixin_client")
    client = client_module.WeixinClient(settings)
    sent: list[dict] = []
    monkeypatch.setattr(
        client, "_send_message_item", lambda user, item, token: sent.append(item)
    )
    client.remember_context_token("u1", "ctx")
    client.send_text("u1", "字" * 4000)
    assert len(sent) > 1

    with pytest.raises(client_module.WeixinQuotaError):
        client.send_text("u2", "没有 context_token")


def test_parse_aes_key_accepts_both_encodings(channel_path):
    client_module = importlib.import_module("weixin_client")
    raw = bytes(range(16))
    assert client_module._parse_aes_key(base64.b64encode(raw).decode()) == raw
    assert client_module._parse_aes_key(base64.b64encode(raw.hex().encode()).decode()) == raw
