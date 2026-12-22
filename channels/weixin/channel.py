#!/usr/bin/env python3
"""微信个人号渠道：iLink 长轮询收消息 → MarkBot HTTP /chat → 微信消息。

功能（与飞书渠道对齐，去掉微信不支持的卡片/流式/话题）：

- 扫码登录（二维码打印在终端），token 存 ``<state_dir>/account.json``（0600）；
- 文本、图片、语音、文件、视频消息：媒体下载并解密后把本地路径写进提示词，
  语音优先用微信自带的转写文字，否则调用 ``/audio/transcriptions``；
- 回复按 1800 字分片发送，Markdown 中的裸尖括号换成全角（微信会吞掉后续内容）；
- 出站媒体（图片/语音/视频/文件）加密上传到微信 CDN 后发送；
- 聊天内授权确认（回复 1/2/3）、``/new``、``/session``、``/allow``、``/deny``、
  ``/project``、``/retry``，以及由 MarkBot 统一实现的 ``/stop``、``/status``、``/btw``；
- 异步任务：提交后长轮询事件，等待超时转后台，结果由服务端通过 ``/notify`` 推送；
- 收件箱/发件箱：消息先落库再处理，重启不丢；主动通知失败退避重试。

配置统一放在 ~/.markbot/config.toml：

    [channels.weixin]
    markbot_url = "http://127.0.0.1:8787"
    # token = "..."            # 一般不填：扫码登录会自动写入 account.json
    # state_dir = "~/.markbot/channels/weixin"

启动：

    python channels/weixin/channel.py            # 首次会打印二维码
    python channels/weixin/channel.py --login    # 只做扫码登录
    python channels/weixin/channel.py --check    # 校验配置、登录状态与 MarkBot 连通性

模块划分：

    channel.py          入口：本地回调 HTTP 服务、长轮询主循环、--check/--login
    weixin_common.py    常量、日志、home、本机令牌、文本分片与媒体引用
    weixin_settings.py  配置加载
    weixin_store.py     SQLite：去重、会话映射、授权、收件箱/发件箱
    weixin_client.py    iLink API 客户端（登录、收发、媒体、转写）
    weixin_gateway.py   消息处理、确认、命令、调用 MarkBot、主动通知
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import argparse
import json
import sys
import threading
import traceback
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# 由 `markbot gateway` 以 runpy.run_path 启动：sys.path 不含本目录，先补上再导入同级模块
_HERE = str(Path(__file__).resolve().parent)
_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
for _dir in (_CHANNELS_DIR, _HERE):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from _shared import MAX_WEBHOOK_BYTES, prune_media_dir
from weixin_client import WeixinAPIError, WeixinAuthError, WeixinClient
from weixin_common import (
    AUTH_HEADER,
    default_config_path,
    gateway_log,
    log,
    markbot_home,
)
from weixin_gateway import Gateway
from weixin_settings import Settings, load_settings
from weixin_store import Store


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def make_handler(gateway: Gateway):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/health":
                _json_response(
                    self,
                    200,
                    {
                        "status": "ok",
                        "queue": gateway.queue_size(),
                        "workers": len(gateway.queues),
                    },
                )
            else:
                log(f"[http] GET {self.path} -> 404")
                _json_response(self, 404, {"error": "not found"})

        def _authorized(self) -> bool:
            import hmac

            presented = str(self.headers.get(AUTH_HEADER) or "")
            return bool(presented) and hmac.compare_digest(
                presented.encode(), gateway.auth_token.encode()
            )

        def _read_payload(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                _json_response(self, 400, {"error": "invalid content-length"})
                return None
            if length < 0 or length > MAX_WEBHOOK_BYTES:
                _json_response(self, 413, {"error": "payload too large"})
                return None
            try:
                payload = json.loads(self.rfile.read(length) if length else b"{}")
            except ValueError:
                _json_response(self, 400, {"error": "invalid json"})
                return None
            return payload if isinstance(payload, dict) else {}

        def do_POST(self) -> None:
            if self.path not in ("/confirm-request", "/notify"):
                log(f"[http] POST {self.path} -> 404")
                _json_response(self, 404, {"error": "not found"})
                return
            # 内部回调只接受带本机令牌的请求，防止被冒充发消息或伪造确认
            if not self._authorized():
                log(f"[http] 拒绝未鉴权的内部回调 {self.path} peer={self.client_address[0]}")
                _json_response(self, 401, {"error": "unauthorized"})
                return
            payload = self._read_payload()
            if payload is None:
                return
            if self.path == "/confirm-request":
                ok = gateway.request_confirmation(payload)
                _json_response(self, 200 if ok else 400, {"ok": ok})
                return
            result = gateway.notify_result(
                str(payload.get("chat_id") or ""), str(payload.get("text") or ""),
                # priority 随 payload 消费（urgent 穿透免打扰，见 _shared 门控）
                priority=str(payload.get("priority") or "normal"),
            )
            ok = bool(result["stored"] or result["delivered"])
            _json_response(self, 200 if ok else 400, {"ok": ok, **result})

        def log_message(self, fmt: str, *args: Any) -> None:
            log(f"[http] {fmt % args}")

    return Handler


def poll_loop(client: WeixinClient, gateway: Gateway, stopping: threading.Event) -> None:
    """长轮询主循环：confirm/control 命令在收消息线程里就地处理，其余入队。"""
    failures = 0
    client.notify_lifecycle("start")
    while not stopping.is_set():
        try:
            data = client.get_updates()
        except WeixinAuthError:
            if client.reload_token():
                log("检测到新的微信凭据，继续轮询")
                client.notify_lifecycle("start")
                continue
            log("微信登录已失效，请重新扫码：python channels/weixin/channel.py --login")
            return
        except WeixinAPIError as exc:
            if not exc.retryable:
                log(f"长轮询失败（不可重试）: {exc}")
                return
            failures += 1
            delay = 2.0 if failures < 3 else 30.0
            log(f"长轮询失败（第 {failures} 次），{delay:.0f}s 后重试: {exc}")
            stopping.wait(delay)
            continue
        failures = 0
        batch_ok = True
        for msg in data.get("msgs") or []:
            if not isinstance(msg, dict):
                continue
            try:
                if gateway.intercept_confirmation(msg) or gateway.intercept_control(msg):
                    continue
                gateway.enqueue(msg)
            except Exception:  # noqa: BLE001 - 单条消息失败不能终止轮询
                batch_ok = False
                log(f"消息入队失败: {msg.get('message_id') or '-'}")
                log(traceback.format_exc())
        if batch_ok:
            # 整批都已落收件箱（或被确认/控制处理）后才持久化游标；
            # 失败时保留旧游标，服务端重投整批，靠收件箱/去重表幂等
            client.commit_get_updates_buf(str(data.get("get_updates_buf") or ""))
        else:
            log("本批消息未全部落库，游标不推进，等待服务端重投")


def check(settings: Settings, client: WeixinClient) -> int:
    print(f"config: {settings.config_path or default_config_path()}")
    print(f"base_url: {settings.base_url}")
    print(f"cdn_base_url: {settings.cdn_base_url}")
    print(f"state dir: {settings.state_dir}")
    print(f"session db: {settings.session_db}")
    print(f"media dir: {settings.media_dir}")
    print(f"markbot: {settings.markbot_url}")
    print(f"workers: {settings.workers}  poll_timeout: {settings.poll_timeout_s}s")
    print(f"typing: {'on' if settings.send_typing else 'off'}")
    print(f"allow_from: {'、'.join(settings.allow_from) or '未配置（拒绝所有，首次消息会回复引导）'}")
    if settings.transcribe_enabled:
        print(f"transcription: on ({settings.transcribe_provider}/{settings.transcribe_model})")
    else:
        print("transcription: off（[transcription] 未启用或缺少 API Key）")
    print(f"login: {'已登录' if client.token else '未登录（运行 --login 扫码）'}")
    if client.token:
        print("PASS 微信登录凭据已加载")
    try:
        with urllib.request.urlopen(
            settings.markbot_url + "/health", timeout=5
        ) as response:
            health = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL 无法连接 MarkBot: {exc}")
        return 1
    print(f"PASS MarkBot 可用: {health}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="微信个人号渠道（外置网关）")
    parser.add_argument("--config", type=Path, default=None, help="config.toml 路径")
    parser.add_argument("--check", action="store_true", help="只校验配置与 MarkBot 连通性")
    parser.add_argument("--login", action="store_true", help="只做扫码登录并保存凭据")
    parser.add_argument("--force", action="store_true", help="与 --login 一起用：强制重新登录")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    client = WeixinClient(settings)
    if args.check:
        return check(settings, client)
    if args.login:
        try:
            return 0 if client.login(force=args.force) else 1
        except (WeixinAPIError, RuntimeError) as exc:
            log(f"扫码登录失败: {exc}")
            return 1

    log_file = gateway_log.install(markbot_home())
    store = Store(settings.session_db)
    gateway = Gateway(settings, store, client)
    if not client.token:
        log("没有微信登录凭据，开始扫码登录（微信 → 扫一扫）")
        try:
            if not client.login():
                log("扫码登录失败；可稍后运行 python channels/weixin/channel.py --login")
                return 1
        except (WeixinAPIError, RuntimeError) as exc:
            log(f"扫码登录失败: {exc}")
            return 1

    for index in range(len(gateway.queues)):
        threading.Thread(
            target=gateway.worker, args=(index,), daemon=True, name=f"weixin-worker-{index}"
        ).start()
    log(f"日志文件: {log_file}")
    log(
        f"配置已加载 {gateway.config_path} markbot={settings.markbot_url} "
        f"会话库={settings.session_db} 媒体目录={settings.media_dir}"
    )
    log(f"allow_from: {'、'.join(settings.allow_from) or '未配置（拒绝所有）'}（修改后自动生效）")
    log(f"消息处理线程已启动 workers={len(gateway.queues)}（同一用户串行）")
    try:
        store.prune_seen(7)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
        log(f"清理过期记录失败: {exc}")
    try:
        prune_media_dir(settings.media_dir)
    except Exception as exc:  # noqa: BLE001
        log(f"媒体目录清理失败: {exc}")
    threading.Thread(target=gateway.outbox_worker, daemon=True, name="weixin-outbox").start()
    gateway.recover_inbox()

    server: ThreadingHTTPServer | None
    try:
        server = ThreadingHTTPServer((settings.host, settings.port), make_handler(gateway))
    except OSError as exc:
        # 端口被占用时不影响收发消息，只是聊天内的授权确认会失败
        log(f"确认回调端口绑定失败（{settings.host}:{settings.port}）: {exc}")
        server = None
    if server is not None:
        threading.Thread(
            target=server.serve_forever, daemon=True, name="weixin-confirm"
        ).start()
        log(f"授权确认回调已启动: http://{settings.host}:{settings.port}/confirm-request")

    stopping = threading.Event()
    log("微信渠道已启动（长轮询）")
    try:
        poll_loop(client, gateway, stopping)
    except KeyboardInterrupt:
        log("收到退出信号")
    finally:
        stopping.set()
        client.notify_lifecycle("stop")
        if server is not None:
            server.shutdown()
            server.server_close()
        log("微信渠道已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
