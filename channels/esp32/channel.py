#!/usr/bin/env python3
"""ESP32 语音终端渠道：局域网设备 ↔ ASR/TTS 固定流水线 ↔ MarkBot 文本回合。

设备侧协议（全部 JSON，音频用 WAV；设备请求带 X-Device-Id / X-Device-Token）：

    GET  /health                                 无鉴权，仅返回 status
    GET  /v1/hello                               设备认证；返回 head 游标与进行中轮次
    POST /v1/utterances                          body=audio/wav；可选 X-Utterance-Id；返回 turn_id
    GET  /v1/events?after=N&wait=25              设备事件长轮询
    POST /v1/turns/<turn_id>/cancel              取消当前轮次
    POST /v1/confirm                             {"confirm_id","approved"} 回应授权确认
    GET  /v1/turns/<turn_id>/audio/<name>.wav    TTS 音频下载

MarkBot 侧回调（只接受回环地址 + X-MarkBot-Token）：

    POST /notify                                 主动通知 → 设备事件流
    POST /confirm-request                        工具确认请求 → 设备事件流

启动：

    python channels/esp32/channel.py            # 常驻（也可由 markbot gateway 托管）
    python channels/esp32/channel.py --check    # 只校验配置与 MarkBot 连通性
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
for _dir in (_CHANNELS_DIR, _HERE):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from esp32_bridge import (  # noqa: E402
    AsrClient,
    Gateway,
    GatewayError,
    MarkBotClient,
    TtsClient,
)
from esp32_common import (  # noqa: E402
    AUTH_HEADER,
    DEVICE_ID_HEADER,
    DEVICE_TOKEN_HEADER,
    UTTERANCE_ID_HEADER,
    _register_channel_secrets,
    auth_token,
    install_log,
    log,
    markbot_home,
)
from esp32_settings import Settings, load_settings  # noqa: E402
from esp32_store import Store  # noqa: E402

from markbot.kernel import local_auth  # noqa: E402

MAX_JSON_BYTES = 64 * 1024
BODY_READ_TIMEOUT_S = 30.0
POLL_MAX_WAIT_S = 30.0
POLL_DEFAULT_WAIT_S = 20.0


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return None


def _is_loopback(host: str) -> bool:
    try:
        address = ipaddress.ip_address(str(host or "").strip().strip("[]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def make_handler(gateway: Gateway, settings: Settings):
    class Handler(BaseHTTPRequestHandler):
        # 长轮询与设备请求都短小；不让慢连接无限占着线程
        timeout = 35.0

        def log_message(self, fmt: str, *args: Any) -> None:
            # 请求日志默认不记（5 秒一次的长轮询会刷屏）；只记业务事件
            return

        def _route(self) -> tuple[list[str], dict[str, list[str]]]:
            parsed = urllib.parse.urlsplit(self.path)
            parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
            query = urllib.parse.parse_qs(parsed.query)
            return parts, query

        def _internal_authorized(self) -> bool:
            peer = self.client_address[0]
            # MarkBot 与本渠道同机：回环，或 host 绑定到本机网卡 IP 时的本机地址
            if not _is_loopback(peer) and not local_auth.is_local_address(peer):
                return False
            presented = str(self.headers.get(AUTH_HEADER) or "")
            return bool(presented) and hmac.compare_digest(
                presented.encode(), gateway.auth_token.encode()
            )

        def _require_device(self) -> str | None:
            device_id = str(self.headers.get(DEVICE_ID_HEADER) or "").strip()
            token = str(self.headers.get(DEVICE_TOKEN_HEADER) or "")
            if not gateway.authenticate(device_id, token):
                log(
                    f"[http] 拒绝未鉴权的设备请求 path={self.path.split('?')[0]} "
                    f"device={device_id or '-'} peer={self.client_address[0]}"
                )
                _json_response(self, 401, {"error": "unauthorized"})
                return None
            return device_id

        def _read_body(self, limit: int) -> bytes:
            if self.headers.get("Transfer-Encoding"):
                raise _HttpError(400, "chunked body not supported")
            raw_length = self.headers.get("Content-Length")
            try:
                length = int(raw_length) if raw_length is not None else 0
            except ValueError as exc:
                raise _HttpError(400, "invalid content-length") from exc
            if length < 0:
                raise _HttpError(400, "invalid content-length")
            if length > limit:
                raise _HttpError(413, "request body too large")
            if length == 0:
                return b""
            try:
                self.connection.settimeout(BODY_READ_TIMEOUT_S)
                body = self.rfile.read(length)
            except OSError as exc:
                raise _HttpError(408, "request body read timeout") from exc
            if len(body) != length:
                raise _HttpError(400, "incomplete body")
            return body

        def _read_json(self) -> dict[str, Any]:
            raw = self._read_body(MAX_JSON_BYTES)
            try:
                data = json.loads(raw.decode("utf-8") if raw else "{}")
            except (ValueError, UnicodeDecodeError) as exc:
                raise _HttpError(400, "invalid json") from exc
            if not isinstance(data, dict):
                raise _HttpError(400, "json object required")
            return data

        def do_GET(self) -> None:
            parts, query = self._route()
            try:
                if parts == ["health"]:
                    _json_response(self, 200, {"status": "ok", "channel": "esp32"})
                    return
                self._dispatch_get(parts, query)
            except BrokenPipeError:
                return
            except GatewayError as exc:
                _json_response(self, exc.status, {"error": exc.message, **exc.extra})
            except _HttpError as exc:
                _json_response(self, exc.status, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001 - 单个请求失败不能打崩进程
                log(f"[http] GET 异常 {type(exc).__name__}: {exc}")
                try:
                    _json_response(self, 500, {"error": "internal error"})
                except OSError:
                    pass

        def do_POST(self) -> None:
            parts, _ = self._route()
            try:
                if parts == ["notify"] or parts == ["confirm-request"]:
                    self._dispatch_internal(parts)
                    return
                self._dispatch_post(parts)
            except BrokenPipeError:
                return
            except GatewayError as exc:
                _json_response(self, exc.status, {"error": exc.message, **exc.extra})
            except _HttpError as exc:
                _json_response(self, exc.status, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001
                log(f"[http] POST 异常 {type(exc).__name__}: {exc}")
                try:
                    _json_response(self, 500, {"error": "internal error"})
                except OSError:
                    pass

        # ------------------------------------------------------ 内部回调
        def _dispatch_internal(self, parts: list[str]) -> None:
            if not self._internal_authorized():
                log(
                    f"[http] 拒绝未鉴权的内部回调 {self.path.split('?')[0]} "
                    f"peer={self.client_address[0]}"
                )
                _json_response(self, 401, {"error": "unauthorized"})
                return
            payload = self._read_json()
            if parts == ["notify"]:
                ok = gateway.notify_result(payload)
                _json_response(self, 200 if ok else 400, {"ok": ok})
                return
            ok = gateway.confirm_request(payload)
            _json_response(self, 200 if ok else 400, {"ok": ok})

        # ------------------------------------------------------ GET
        def _dispatch_get(
            self, parts: list[str], query: dict[str, list[str]]
        ) -> None:
            if not parts or parts[0] != "v1":
                _json_response(self, 404, {"error": "not found"})
                return
            if parts == ["v1", "hello"]:
                device_id = self._require_device()
                if device_id is None:
                    return
                _json_response(self, 200, gateway.hello(device_id))
                return
            if parts == ["v1", "events"]:
                device_id = self._require_device()
                if device_id is None:
                    return
                after = self._int_param(query, "after", 0, minimum=0)
                wait = self._float_param(query, "wait", POLL_DEFAULT_WAIT_S, 0.0, POLL_MAX_WAIT_S)
                _json_response(self, 200, gateway.poll_events(device_id, after, wait))
                return
            if len(parts) == 5 and parts[:2] == ["v1", "turns"] and parts[3] == "audio":
                device_id = self._require_device()
                if device_id is None:
                    return
                path = gateway.audio_file(device_id, parts[2], parts[4])
                if path is None:
                    _json_response(self, 404, {"error": "audio not found"})
                    return
                try:
                    body = path.read_bytes()
                except OSError:
                    _json_response(self, 404, {"error": "audio not found"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            _json_response(self, 404, {"error": "not found"})

        # ------------------------------------------------------ POST
        def _dispatch_post(self, parts: list[str]) -> None:
            if parts == ["v1", "utterances"]:
                device_id = self._require_device()
                if device_id is None:
                    return
                body = self._read_body(settings.max_audio_bytes)
                utterance_id = str(self.headers.get(UTTERANCE_ID_HEADER) or "").strip()
                status, payload = gateway.submit_utterance(device_id, body, utterance_id or None)
                _json_response(self, status, payload)
                return
            if len(parts) == 4 and parts[:2] == ["v1", "turns"] and parts[3] == "cancel":
                device_id = self._require_device()
                if device_id is None:
                    return
                self._read_body(MAX_JSON_BYTES)
                _json_response(self, 200, gateway.cancel_turn(device_id, parts[2]))
                return
            if parts == ["v1", "confirm"]:
                device_id = self._require_device()
                if device_id is None:
                    return
                payload = self._read_json()
                approved = _parse_bool(payload.get("approved"))
                if approved is None:
                    raise _HttpError(400, "invalid approved")
                confirm_id = str(payload.get("confirm_id") or "").strip()
                if not confirm_id:
                    raise _HttpError(400, "confirm_id is required")
                _json_response(
                    self, 200, gateway.confirm_reply(device_id, confirm_id, approved)
                )
                return
            _json_response(self, 404, {"error": "not found"})

        # ------------------------------------------------------ query 解析
        @staticmethod
        def _int_param(
            query: dict[str, list[str]], name: str, default: int, *, minimum: int = 0
        ) -> int:
            raw = (query.get(name) or [""])[-1]
            if not raw:
                return default
            try:
                value = int(raw)
            except ValueError as exc:
                raise _HttpError(400, f"invalid {name}") from exc
            if value < minimum:
                raise _HttpError(400, f"invalid {name}")
            return value

        @staticmethod
        def _float_param(
            query: dict[str, list[str]],
            name: str,
            default: float,
            minimum: float,
            maximum: float,
        ) -> float:
            raw = (query.get(name) or [""])[-1]
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError as exc:
                raise _HttpError(400, f"invalid {name}") from exc
            return max(minimum, min(maximum, value))

    return Handler


def _maintenance_loop(gateway: Gateway, stopping: threading.Event) -> None:
    while not stopping.wait(6 * 3600):
        try:
            gateway.maintenance()
        except Exception as exc:  # noqa: BLE001
            log(f"维护任务失败: {type(exc).__name__}: {exc}")


def check(settings: Settings) -> int:
    print(f"config: {settings.config_path}")
    print(f"listen: {settings.host}:{settings.port}   回调: {settings.callback_base}")
    print(f"markbot: {settings.markbot_url}")
    print(f"devices: {', '.join(settings.allow_from)}")
    print(f"state db: {settings.session_db}")
    print(f"media dir: {settings.media_dir}")
    if settings.asr_enabled:
        print(f"asr: {settings.asr_provider}/{settings.asr_model} @ {settings.asr_api_base}")
    else:
        print("asr: 未配置")
    if settings.tts_enabled:
        print(
            f"tts: {settings.tts_provider}/{settings.tts_model} "
            f"voice={settings.tts_voice} format={settings.tts_format}"
        )
    else:
        print("tts: 未启用（仅文字输出）")
    try:
        token = auth_token()
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL 无法读取本机令牌: {exc}")
        return 1
    client = MarkBotClient(settings.markbot_url, token)
    status, health = client.health()
    if status != 200:
        print(f"FAIL 无法连接 MarkBot {settings.markbot_url}/health (status={status})")
        return 1
    print(f"PASS MarkBot 可用: {health.get('status', 'ok')}")
    if not settings.asr_enabled:
        print("FAIL 未配置语音转写")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ESP32 语音终端渠道（局域网桥接）")
    parser.add_argument("--config", type=Path, default=None, help="config.toml 路径")
    parser.add_argument("--check", action="store_true", help="只校验配置与 MarkBot 连通性")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    if args.check:
        return check(settings)
    _register_channel_secrets(*settings.secret_values())

    home = markbot_home()
    install_log()
    token = auth_token()
    store = Store(settings.session_db)
    markbot = MarkBotClient(settings.markbot_url, token)
    gateway = Gateway(
        settings, store, markbot, AsrClient(settings), TtsClient(settings), token
    )
    try:
        gateway.maintenance()
    except Exception as exc:  # noqa: BLE001
        log(f"启动清理失败（忽略）: {type(exc).__name__}: {exc}")

    try:
        server = ThreadingHTTPServer((settings.host, settings.port), make_handler(gateway, settings))
    except OSError as exc:
        log(f"监听失败 {settings.host}:{settings.port}: {exc}")
        store.close()
        return 1
    server.daemon_threads = True
    log(
        f"ESP32 语音渠道已启动 http://{settings.host}:{settings.port} "
        f"markbot={settings.markbot_url} devices={','.join(settings.allow_from)}"
    )
    log(
        f"配置已加载 {settings.config_path} 数据库={settings.session_db} "
        f"媒体目录={settings.media_dir} ASR={settings.asr_provider}/{settings.asr_model} "
        f"TTS={'on' if settings.tts_enabled else 'off'}"
    )
    log(f"设备回调地址（仅本机）: {settings.callback_base}")

    stopping = threading.Event()

    def request_stop(*_args: Any) -> None:
        stopping.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, request_stop)
            except (OSError, ValueError):
                pass

    threading.Thread(
        target=_maintenance_loop, args=(gateway, stopping), daemon=True, name="esp32-maintenance"
    ).start()
    server_thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True, name="esp32-http"
    )
    server_thread.start()
    try:
        while not stopping.wait(0.5):
            if not server_thread.is_alive():
                log("HTTP 服务线程意外退出")
                break
    except KeyboardInterrupt:
        pass
    finally:
        log("正在停止 ESP32 语音渠道…")
        server.shutdown()
        server.server_close()
        try:
            gateway.shutdown()
        except Exception as exc:  # noqa: BLE001
            log(f"停止时取消失败（忽略）: {type(exc).__name__}: {exc}")
        store.close()
        log(f"已停止（home={home}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
