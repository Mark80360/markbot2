"""ESP32 语音桥接核心：固定流水线，不让模型决定如何处理音频。

一个轮次（turn）：

    ESP32 上传 WAV → ASR → MarkBot HTTP /tasks → 长轮询事件
        ├─ 文本 delta → 上屏事件
        └─ 文本按句切分 → TTS → WAV 下载地址事件

MarkBot 只收发文本；确认、主动通知经本机回调进入设备事件流。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from esp32_common import AUTH_HEADER, log
from esp32_settings import Settings
from esp32_store import TERMINAL_STATES, Store

__all__ = [
    "AsrClient",
    "Gateway",
    "GatewayError",
    "MarkBotClient",
    "SpeechSegmenter",
    "TtsClient",
    "speakable_text",
]


class GatewayError(Exception):
    """带 HTTP 状态码的请求错误；handler 直接转成 JSON 响应。"""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


# ====================================================================== MarkBot
class MarkBotClient:
    """调用 markbot serve 的本机 HTTP 接口（带 X-MarkBot-Token）。"""

    def __init__(self, base_url: str, token: str, *, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {AUTH_HEADER: self.token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                raw = response.read(16 * 1024 * 1024).decode("utf-8", "replace")
                status = response.status
        except urllib.error.HTTPError as exc:
            raw = exc.read(65536).decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:  # noqa: BLE001 - 由调用方决定重试
            log(f"调用 MarkBot 失败 {method} {path}: {type(exc).__name__}: {exc}")
            return 0, {}
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw[:300]}
        return status, parsed if isinstance(parsed, dict) else {"data": parsed}

    def submit_task(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._call("POST", "/tasks", payload, timeout=30)

    def task_events(
        self, task_id: str, after: int, wait_s: float
    ) -> tuple[int, dict[str, Any]]:
        path = f"/tasks/{task_id}/events?after={int(after)}&wait={float(wait_s):g}"
        return self._call("GET", path, timeout=wait_s + 15)

    def cancel_task(self, task_id: str) -> tuple[int, dict[str, Any]]:
        return self._call("POST", f"/tasks/{task_id}/cancel", {}, timeout=15)

    def confirm(self, token: str, approved: bool) -> tuple[int, dict[str, Any]]:
        return self._call(
            "POST", "/confirm", {"token": token, "approved": bool(approved)}, timeout=15
        )

    def health(self) -> tuple[int, dict[str, Any]]:
        return self._call("GET", "/health", timeout=5)


# ====================================================================== ASR / TTS
class AsrError(RuntimeError):
    pass


class TtsError(RuntimeError):
    pass


class AsrClient:
    """OpenAI 兼容 /audio/transcriptions（整段 WAV 上传）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def transcribe(self, path: Path) -> str:
        settings = self.settings
        if not settings.asr_enabled:
            raise AsrError("asr not configured")
        target = Path(path)
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise AsrError(f"audio file unavailable: {exc}") from exc
        if size > settings.max_audio_bytes:
            raise AsrError("audio too large")
        endpoint = settings.asr_api_base
        if not endpoint.endswith("/audio/transcriptions"):
            endpoint = endpoint.rstrip("/") + "/audio/transcriptions"
        boundary = f"----markbot{uuid.uuid4().hex}"
        parts: list[bytes] = []
        fields = {"model": settings.asr_model}
        if settings.asr_language:
            fields["language"] = settings.asr_language
        for name, value in fields.items():
            if value:
                parts.append(
                    (
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                    ).encode()
                )
        parts.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode()
        )
        parts.append(target.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {settings.asr_api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=settings.asr_timeout_s
            ) as response:
                raw = response.read(8 * 1024 * 1024).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            raise AsrError(f"{type(exc).__name__}: {exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise AsrError("transcription response is not json") from exc
        text = payload.get("text") if isinstance(payload, dict) else ""
        return str(text or "").strip()


class TtsClient:
    """OpenAI 兼容 /audio/speech；要求返回 WAV（ESP32 直接播放）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def synthesize(self, text: str) -> bytes:
        settings = self.settings
        if not settings.tts_enabled:
            raise TtsError("tts not configured")
        endpoint = settings.tts_api_base
        if not endpoint.endswith("/audio/speech"):
            endpoint = endpoint.rstrip("/") + "/audio/speech"
        payload = {
            "model": settings.tts_model,
            "input": text,
            "voice": settings.tts_voice,
            "response_format": settings.tts_format,
        }
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {settings.tts_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=settings.tts_timeout_s) as response:
                audio = response.read(30 * 1024 * 1024)
        except Exception as exc:  # noqa: BLE001
            raise TtsError(f"{type(exc).__name__}: {exc}") from exc
        if len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
            raise TtsError("tts response is not wav")
        return audio


# ====================================================================== 语音分段
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)]*)\)")
_URL = re.compile(r"https?://\S+")
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MARKDOWN_MARKS = re.compile(r"[*_~#>]+")
_LIST_MARK = re.compile(r"(?m)^\s*(?:[-+*]|\d+\.)\s+")
_SPACES = re.compile(r"\s+")


def speakable_text(text: str) -> str:
    """把一段面向屏幕的文本转成适合朗读的纯文本（确定性，不调用模型）。"""
    value = str(text or "")
    value = _MARKDOWN_LINK.sub(lambda m: m.group(1), value)
    value = _URL.sub("链接", value)
    value = _INLINE_CODE.sub(lambda m: m.group(1), value)
    value = _MARKDOWN_MARKS.sub("", value)
    value = _LIST_MARK.sub("", value)
    value = value.replace("|", " ").replace("`", "")
    value = _SPACES.sub(" ", value)
    return value.strip()


class SpeechSegmenter:
    """流式文本 → 可朗读句子。

    - 忽略围栏代码块（``` ... ```）里的内容，只保留屏幕显示；
    - 按中文/英文句末标点、换行切分；过长时在逗号/空格处截断；
    - 跨 delta 边界正确拼接（包括被拆开的代码围栏）。
    """

    _END_CHARS = "。！？!?；;\n"
    _BREAK_CHARS = "，,、 "

    def __init__(self, *, min_chars: int = 4, max_chars: int = 180) -> None:
        self.min_chars = max(1, int(min_chars))
        self.max_chars = max(16, int(max_chars))
        self._pending = ""
        self._speak = ""
        self._in_code = False

    def feed(self, text: str) -> list[str]:
        self._pending += str(text or "")
        self._consume_fences()
        return self._take()

    def flush(self) -> list[str]:
        self._consume_fences()
        out = self._take()
        rest = self._speak.strip()
        self._speak = ""
        if rest:
            out.extend(self._emit(rest))
        return out

    def _consume_fences(self) -> None:
        while True:
            index = self._pending.find("```")
            if self._in_code:
                if index == -1:
                    # 只保留可能是半个结束围栏的尾部反引号
                    if self._pending.endswith("``"):
                        self._pending = self._pending[-2:]
                    elif self._pending.endswith("`"):
                        self._pending = self._pending[-1:]
                    else:
                        self._pending = ""
                    return
                self._pending = self._pending[index + 3 :]
                self._in_code = False
                continue
            if index == -1:
                tail = self._pending
                stripped = tail.rstrip("`")
                self._speak += stripped
                self._pending = tail[len(stripped) :]
                return
            self._speak += self._pending[:index]
            self._pending = self._pending[index + 3 :]
            self._in_code = True

    def _take(self) -> list[str]:
        out: list[str] = []
        while self._speak:
            cut = self._find_cut()
            if cut is None:
                break
            piece = self._speak[:cut]
            self._speak = self._speak[cut:]
            out.extend(self._emit(piece))
        return out

    def _find_cut(self) -> int | None:
        text = self._speak
        end = min(len(text), self.max_chars)
        for index in range(end):
            char = text[index]
            if char in self._END_CHARS:
                return index + 1
            if char == "." and (
                index + 1 >= len(text) or text[index + 1].isspace()
            ):
                return index + 1
        if len(text) > self.max_chars:
            window = text[: self.max_chars]
            best = -1
            for index, char in enumerate(window):
                if char in self._BREAK_CHARS and index + 1 >= self.min_chars:
                    best = index + 1
            return best if best > 0 else self.max_chars
        return None

    def _emit(self, piece: str) -> list[str]:
        spoken = speakable_text(piece)
        if not spoken:
            return []
        return [spoken]


# ====================================================================== Gateway
class Gateway:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        markbot: Any,
        asr: Any,
        tts: Any,
        auth_token: str,
    ) -> None:
        self.settings = settings
        self.store = store
        self._markbot = markbot
        self._asr = asr
        self._tts = tts
        self.auth_token = auth_token
        self._submit_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._confirm_lock = threading.Lock()
        self._confirms: dict[str, dict[str, Any]] = {}
        self._recover_interrupted()

    # ------------------------------------------------------------ 启动恢复
    def _recover_interrupted(self) -> None:
        for record in self.store.unfinished_turns():
            turn_id = str(record["turn_id"])
            device_id = str(record["device_id"])
            if self.store.finish_turn(turn_id, "error", text=str(record["text"] or ""),
                                      error="bridge_restarted"):
                self._emit(
                    device_id,
                    "turn.done",
                    {
                        "turn_id": turn_id,
                        "state": "error",
                        "text": str(record["text"] or ""),
                        "error": "bridge_restarted",
                    },
                )
                log(f"标记上次未完成轮次为中断 turn={turn_id} device={device_id}")

    # ------------------------------------------------------------ 设备认证
    def authenticate(self, device_id: str, token: str) -> bool:
        expected = self.settings.devices.get(device_id or "")
        if not expected or not token:
            return False
        return hmac.compare_digest(str(token).encode(), expected.encode())

    def hello(self, device_id: str) -> dict[str, Any]:
        active = self.store.active_turn(device_id)
        return {
            "device_id": device_id,
            "head": self.store.head_seq(device_id),
            "active_turn": self._public_turn(active),
        }

    @staticmethod
    def _public_turn(record: dict[str, Any] | None) -> dict[str, Any] | None:
        if not record:
            return None
        return {
            "turn_id": record.get("turn_id"),
            "state": record.get("state"),
            "transcript": record.get("transcript") or "",
        }

    def poll_events(self, device_id: str, after: int, wait_s: float) -> dict[str, Any]:
        events = self.store.events_after(device_id, after, wait_s)
        return {"events": events, "head": self.store.head_seq(device_id)}

    # ------------------------------------------------------------ 上传语音
    def submit_utterance(
        self, device_id: str, audio: bytes, utterance_id: str | None
    ) -> tuple[int, dict[str, Any]]:
        if device_id not in self.settings.devices:
            raise GatewayError(403, "unknown device")
        if not audio:
            raise GatewayError(400, "empty audio")
        if len(audio) > self.settings.max_audio_bytes:
            raise GatewayError(413, "audio too large")
        if not _looks_like_wav(audio):
            raise GatewayError(415, "audio must be wav")
        key = (utterance_id or "").strip() or uuid.uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}", key):
            raise GatewayError(400, "invalid utterance_id")
        with self._submit_lock:
            existing = self.store.find_turn(device_id, key)
            if existing is not None:
                return 202, {
                    "turn_id": existing["turn_id"],
                    "state": existing["state"],
                    "deduplicated": True,
                }
            active = self.store.active_turn(device_id)
            if active is not None:
                raise GatewayError(
                    409,
                    "turn in progress",
                    active_turn=self._public_turn(active),
                )
            session_id = self._session_for(device_id)
            record, _ = self.store.create_turn(device_id, key, session_id)
            turn_id = str(record["turn_id"])
            target = self._audio_input_path(turn_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(audio)
            try:
                target.chmod(0o600)
            except OSError:
                pass
            cancel = threading.Event()
            with self._cancel_lock:
                self._cancel_events[turn_id] = cancel
            self._emit(device_id, "turn.status", {"turn_id": turn_id, "state": "transcribing"})
            thread = threading.Thread(
                target=self._run_turn,
                args=(turn_id, device_id, target, key, cancel),
                daemon=True,
                name=f"esp32-turn-{turn_id}",
            )
            self._threads[turn_id] = thread
            thread.start()
            return 202, {"turn_id": turn_id, "state": "transcribing"}

    def _audio_input_path(self, turn_id: str) -> Path:
        return self.settings.media_dir / turn_id / "input.wav"

    def _session_for(self, device_id: str) -> str:
        existing = self.store.get_session(device_id)
        if existing:
            return existing
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", device_id).strip("-_") or "device"
        session_id = f"esp32.{safe[:40]}.{uuid.uuid4().hex[:8]}"
        self.store.set_session(device_id, session_id)
        return session_id

    # ------------------------------------------------------------ 取消 / 确认
    def cancel_turn(self, device_id: str, turn_id: str) -> dict[str, Any]:
        record = self.store.get_turn(turn_id)
        if record is None or record.get("device_id") != device_id:
            raise GatewayError(404, "turn not found")
        if record["state"] in TERMINAL_STATES:
            return {"ok": True, "turn_id": turn_id, "state": record["state"]}
        with self._cancel_lock:
            cancel = self._cancel_events.get(turn_id)
            if cancel is not None:
                cancel.set()
        task_id = str(record.get("task_id") or "")
        if task_id:
            self._markbot.cancel_task(task_id)
        text = str(record.get("text") or "")
        if self.store.finish_turn(turn_id, "cancelled", text=text, error=""):
            self._emit(
                device_id,
                "turn.done",
                {"turn_id": turn_id, "state": "cancelled", "text": text, "error": ""},
            )
        return {"ok": True, "turn_id": turn_id, "state": "cancelled"}

    def confirm_request(self, payload: dict[str, Any]) -> bool:
        device_id = str(payload.get("chat_id") or "")
        token = str(payload.get("token") or "")
        if device_id not in self.settings.devices or not token:
            return False
        self._prune_confirms()
        active = self.store.active_turn(device_id)
        if active is None:
            # 没有进行中的会话：不存在可等待的确认，直接拒绝让 MarkBot 尽快收尾
            self._markbot.confirm(token, False)
            return True
        confirm_id = f"c{uuid.uuid4().hex[:16]}"
        with self._confirm_lock:
            self._confirms[confirm_id] = {
                "device_id": device_id,
                "token": token,
                "turn_id": active["turn_id"],
                "created": time.monotonic(),
            }
        self._emit(
            device_id,
            "confirm",
            {
                "confirm_id": confirm_id,
                "turn_id": active["turn_id"],
                "title": str(payload.get("title") or ""),
                "message": str(payload.get("message") or ""),
            },
        )
        log(f"请求设备确认 device={device_id} confirm={confirm_id}")
        return True

    def _prune_confirms(self) -> None:
        cutoff = time.monotonic() - 600.0
        with self._confirm_lock:
            for key, item in list(self._confirms.items()):
                if item["created"] < cutoff:
                    self._confirms.pop(key, None)

    def confirm_reply(self, device_id: str, confirm_id: str, approved: bool) -> dict[str, Any]:
        with self._confirm_lock:
            item = self._confirms.get(confirm_id)
            if item is None or item["device_id"] != device_id:
                raise GatewayError(404, "confirm not found")
            self._confirms.pop(confirm_id)
        if time.monotonic() - float(item["created"]) > 600.0:
            raise GatewayError(410, "confirm expired")
        status, data = self._markbot.confirm(str(item["token"]), bool(approved))
        ok = status == 200 and bool(data.get("ok"))
        log(f"设备确认结果 device={device_id} confirm={confirm_id} approved={approved} ok={ok}")
        return {"ok": ok, "approved": bool(approved)}

    def notify_result(self, payload: dict[str, Any]) -> bool:
        device_id = str(payload.get("chat_id") or "")
        text = str(payload.get("text") or "").strip()
        if device_id not in self.settings.devices or not text:
            return False
        priority = str(payload.get("priority") or "normal").lower()
        if priority not in ("low", "normal", "urgent"):
            priority = "normal"
        self._emit(
            device_id,
            "notification",
            {"text": text, "priority": priority},
        )
        log(f"收到主动通知 device={device_id} priority={priority} chars={len(text)}")
        return True

    # ------------------------------------------------------------ 事件
    def _emit(self, device_id: str, kind: str, payload: dict[str, Any]) -> int:
        return self.store.add_event(device_id, kind, payload)

    def _is_cancelled(self, turn_id: str) -> bool:
        with self._cancel_lock:
            cancel = self._cancel_events.get(turn_id)
        if cancel is not None and cancel.is_set():
            return True
        record = self.store.get_turn(turn_id)
        return record is None or record["state"] in TERMINAL_STATES

    def _finalize(
        self,
        turn_id: str,
        device_id: str,
        state: str,
        *,
        text: str = "",
        error: str = "",
    ) -> bool:
        changed = self.store.finish_turn(turn_id, state, text=text, error=error)
        if changed:
            self._emit(
                device_id,
                "turn.done",
                {"turn_id": turn_id, "state": state, "text": text, "error": error},
            )
        return changed

    def _set_state(self, turn_id: str, device_id: str, state: str) -> bool:
        if not self.store.set_state(turn_id, state):
            return False
        self._emit(device_id, "turn.status", {"turn_id": turn_id, "state": state})
        return True

    def _save_audio(self, turn_id: str, index: int, audio: bytes) -> tuple[Path, str]:
        name = f"audio-{index:04d}.wav"
        directory = self.settings.media_dir / turn_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        temp = directory / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
        temp.write_bytes(audio)
        temp.replace(target)
        return target, name

    def audio_file(self, device_id: str, turn_id: str, name: str) -> Path | None:
        if not re.fullmatch(r"audio-\d{4,6}\.wav", name):
            return None
        record = self.store.get_turn(turn_id)
        if record is None or record.get("device_id") != device_id:
            return None
        root = self.settings.media_dir.resolve()
        target = (self.settings.media_dir / turn_id / name).resolve()
        if root not in target.parents or not target.is_file():
            return None
        return target

    # ------------------------------------------------------------ 轮次执行
    def _run_turn(
        self,
        turn_id: str,
        device_id: str,
        audio_path: Path,
        utterance_id: str,
        cancel: threading.Event,
    ) -> None:
        try:
            self._execute_turn(turn_id, device_id, audio_path, utterance_id, cancel)
        except Exception as exc:  # noqa: BLE001 - 单个轮次失败不能终止桥接进程
            log(f"轮次处理异常 turn={turn_id}: {type(exc).__name__}: {exc}")
            if not self._is_cancelled(turn_id):
                self._finalize(turn_id, device_id, "error", error="internal_error")
        finally:
            with self._cancel_lock:
                self._cancel_events.pop(turn_id, None)
            with self._submit_lock:
                self._threads.pop(turn_id, None)

    def _execute_turn(
        self,
        turn_id: str,
        device_id: str,
        audio_path: Path,
        utterance_id: str,
        cancel: threading.Event,
    ) -> None:
        settings = self.settings
        segmenter = SpeechSegmenter(max_chars=settings.tts_max_chars)
        audio_index = 0
        spoken_any = False
        local_state = ["transcribing"]

        def cancelled() -> bool:
            return cancel.is_set() or self._is_cancelled(turn_id)

        def set_state(state: str) -> bool:
            if state == local_state[0]:
                return True
            if cancelled():
                return False
            if not self._set_state(turn_id, device_id, state):
                return False
            local_state[0] = state
            return True

        def speak(sentence: str) -> bool:
            nonlocal audio_index, spoken_any
            text = str(sentence or "").strip()
            if not text or cancelled():
                return False
            if not settings.tts_enabled:
                return False
            try:
                audio = self._tts.synthesize(text)
            except Exception as exc:  # noqa: BLE001 - TTS 失败不阻断文字结果
                log(f"TTS 失败 turn={turn_id}: {type(exc).__name__}: {exc}")
                return False
            if cancelled():
                return False
            audio_index += 1
            try:
                self._save_audio(turn_id, audio_index, audio)
            except OSError as exc:
                log(f"保存 TTS 音频失败 turn={turn_id}: {exc}")
                return False
            if cancelled():
                return False
            if not set_state("speaking"):
                return False
            self._emit(
                device_id,
                "turn.audio",
                {
                    "turn_id": turn_id,
                    "index": audio_index,
                    "text": text,
                    "format": "wav",
                    "url": f"/v1/turns/{turn_id}/audio/audio-{audio_index:04d}.wav",
                },
            )
            spoken_any = True
            return True

        try:
            try:
                transcript = self._asr.transcribe(audio_path)
            except Exception as exc:  # noqa: BLE001
                log(f"ASR 失败 turn={turn_id}: {type(exc).__name__}: {exc}")
                if not cancelled():
                    speak("识别服务暂时不可用，请稍后再试。")
                    self._finalize(turn_id, device_id, "error", error="asr_failed")
                return
            finally:
                if not settings.keep_audio:
                    try:
                        audio_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if cancelled():
                return
            transcript = str(transcript or "").strip()
            if not transcript:
                speak("没听清，请再说一次。")
                self._finalize(turn_id, device_id, "error", error="empty_transcript")
                return
            self.store.update_turn(turn_id, transcript=transcript)
            self._emit(device_id, "turn.transcript", {"turn_id": turn_id, "text": transcript})
            if not set_state("thinking"):
                return

            session_id = self._session_for(device_id)
            callback_base = settings.callback_base
            payload = {
                "prompt": transcript,
                "session_id": session_id,
                "channel": "esp32",
                "notify_hook": {
                    "url": f"{callback_base}/notify",
                    "chat_id": device_id,
                },
                "confirm_hook": {
                    "url": f"{callback_base}/confirm-request",
                    "chat_id": device_id,
                },
                "idempotency_key": "esp32-"
                + hashlib.sha256(f"{device_id}\0{utterance_id}".encode()).hexdigest(),
            }
            result: dict[str, Any] | None = None
            status = 0
            for attempt in range(3):
                if cancelled():
                    return
                status, result = self._markbot.submit_task(payload)
                if status == 202 and result and result.get("task_id"):
                    break
                if status in (0, 500, 502, 503, 504) and attempt < 2:
                    if cancel.wait(1.0 * (attempt + 1)):
                        return
                    continue
                result = None
                break
            if not result or not result.get("task_id"):
                log(f"提交任务失败 turn={turn_id} status={status}")
                speak("处理服务暂时不可用，请稍后再试。")
                self._finalize(turn_id, device_id, "error", error=f"submit_failed:{status}")
                return
            task_id = str(result["task_id"])
            session_id = str(result.get("session_id") or session_id)
            self.store.update_turn(turn_id, task_id=task_id, session_id=session_id)
            self.store.set_session(device_id, session_id)

            after = 0
            full_text = ""
            failures = 0
            while True:
                if cancelled():
                    # 取消请求可能早于 task_id 落库：这里补一次取消，避免 MarkBot
                    # 侧任务继续跑完并通过 notify 推回设备
                    self._markbot.cancel_task(task_id)
                    return
                status, payload_events = self._markbot.task_events(task_id, after, 25.0)
                if status == 404:
                    speak("刚才的任务已经找不到了，请重新说一次。")
                    self._finalize(turn_id, device_id, "error", error="task_lost")
                    return
                if status != 200:
                    failures += 1
                    if failures >= 8:
                        speak("连接处理服务失败，请稍后再试。")
                        self._finalize(turn_id, device_id, "error", error="task_events_failed")
                        return
                    if cancel.wait(min(5.0, 0.5 * failures)):
                        return
                    continue
                failures = 0
                events = payload_events.get("events") or []
                for event in events:
                    if not isinstance(event, dict) or cancelled():
                        if cancelled():
                            return
                        continue
                    kind = str(event.get("type") or "")
                    if kind == "delta":
                        chunk = str(event.get("text") or "")
                        if not chunk:
                            continue
                        full_text += chunk
                        self._emit(device_id, "turn.delta", {"turn_id": turn_id, "text": chunk})
                        for sentence in segmenter.feed(chunk):
                            if not speak(sentence):
                                if cancelled():
                                    return
                    elif kind == "tool":
                        names = [
                            str(name)
                            for name in (event.get("names") or [])
                            if str(name).strip()
                        ]
                        if names:
                            self._emit(
                                device_id,
                                "turn.progress",
                                {"turn_id": turn_id, "text": "正在使用 " + "、".join(names)},
                            )
                    elif kind == "progress":
                        label = str(event.get("activity") or event.get("text") or "").strip()
                        if label:
                            self._emit(
                                device_id,
                                "turn.progress",
                                {"turn_id": turn_id, "text": label},
                            )
                    elif kind == "done":
                        final_text = str(event.get("text") or "")
                        if final_text:
                            if not full_text:
                                for sentence in segmenter.feed(final_text):
                                    if not speak(sentence):
                                        if cancelled():
                                            return
                            elif final_text.startswith(full_text):
                                extra = final_text[len(full_text):]
                                for sentence in segmenter.feed(extra):
                                    if not speak(sentence):
                                        if cancelled():
                                            return
                            full_text = final_text
                        for sentence in segmenter.flush():
                            if not speak(sentence):
                                if cancelled():
                                    return
                        raw_state = str(event.get("state") or "completed")
                        if raw_state == "completed":
                            state = "done"
                        elif raw_state == "cancelled":
                            state = "cancelled"
                        else:
                            state = "error"
                        error = str(event.get("error") or "")
                        if state == "error" and not spoken_any:
                            speak("处理没有成功，请稍后再试。")
                        self._finalize(turn_id, device_id, state, text=full_text, error=error)
                        return
                next_after = payload_events.get("next")
                if isinstance(next_after, int) and next_after >= 0:
                    after = next_after
        finally:
            if not settings.keep_audio:
                try:
                    audio_path.unlink(missing_ok=True)
                except OSError:
                    pass

    # ------------------------------------------------------------ 关停/维护
    def maintenance(self) -> None:
        removed = self.store.prune(self.settings.retention_days)
        media_removed = self._prune_media()
        if removed["events"] or removed["turns"] or media_removed:
            log(
                f"清理过期数据 events={removed['events']} turns={removed['turns']} "
                f"media={media_removed}"
            )

    def _prune_media(self) -> int:
        cutoff = time.time() - self.settings.retention_days * 86400
        removed = 0
        root = self.settings.media_dir
        if not root.is_dir():
            return 0
        for child in root.iterdir():
            try:
                if child.stat().st_mtime >= cutoff:
                    continue
                if child.is_dir():
                    for item in child.iterdir():
                        if item.is_file():
                            item.unlink(missing_ok=True)
                    child.rmdir()
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return removed

    def shutdown(self) -> None:
        for record in self.store.unfinished_turns():
            self.cancel_turn(str(record["device_id"]), str(record["turn_id"]))


def _looks_like_wav(data: bytes) -> bool:
    return len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
