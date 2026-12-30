"""HTTP 应用层：`markbot serve` 的服务实现（与 CLI 参数解析分离）。

职责：
- ``POST /chat``（含 NDJSON 流式）、``POST /confirm``、``GET /health``（未鉴权只回
  ``status``，细节需令牌）；
- 异步任务 ``POST /tasks``（支持 ``Idempotency-Key`` 去重）、``GET /tasks/<id>[/events]``、
  ``POST /tasks/<id>/cancel|detach|ack``、
  会话控制 ``POST /sessions/<id>/cancel``、``GET /sessions/<id>/status``、
  统一命令 ``POST /commands``（ADR 0010、0017）；
- 后台组件受 :class:`Supervisor` 守护，崩溃自动重启；SIGTERM 时优雅停机；
- 本机令牌鉴权、回调地址白名单、运行时授权清洗（ADR 0004）；
- 后台线程：运行时热重载、定时任务调度、记忆整理、空闲归档；
- 并发：``RunGate`` 让不同会话并发、同一会话串行、维护任务独占（ADR 0005）。

CLI（``markbot.cli.main.cmd_serve``）只负责解析参数、校验监听地址、构建 Kernel，
然后调用 :func:`run_server`。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from markbot._resources import bundled_path
from markbot.api.ui import NullUI
from markbot.cron.commitments import CommitmentStore, check_due_commitments
from markbot.cron.logctx import bind_log_context, install_log_context
from markbot.cron.notify import NotifyGate
from markbot.cron.runner import _deliver as _cron_deliver
from markbot.cron.runner import build_failure_notifier, build_job_runner
from markbot.cron.service import CronService, set_service
from markbot.kernel import local_auth
from markbot.kernel.app import Kernel
from markbot.kernel.config import markbot_home
from markbot.kernel.session import new_session_id
from markbot.kernel.turn import RunGate, session_scope
from markbot.memory.consolidator import Consolidator
from markbot.server.commands import SessionCommands, parse_command
from markbot.server.lock import ServeLock, ServeLockError
from markbot.server.supervisor import Supervisor, sd_notify
from markbot.server.tasks import IdempotencyConflict, TaskLimitError, TaskManager

_WATCH_SKIP_DIRS = {"__pycache__", ".git", "node_modules", ".venv", ".ruff_cache"}
# 学习层里已按回合热刷新的部分：技能索引按目录指纹刷新，常驻记忆每轮重新渲染。
# 它们变化时不需要整份 reload（reload 会重新导入扩展、重连 MCP），否则每次写记忆都触发一次。
_HOT_LEARNED_DIRS = {"memory", "skills"}
_HOT_LEARNED_FILES = {"strategy/memory.md"}

_LOG = logging.getLogger("markbot.serve")
_HTTP_LOG = logging.getLogger("markbot.http")


def _runtime_fingerprint(kernel: Kernel) -> tuple[tuple[str, int, int], ...]:
    """收集扩展相关路径的 mtime/size 指纹，用于发现插件安装、删除与信任变更。"""
    roots = [
        kernel.home / "packages",
        kernel.home / "learned",
        kernel.home / "trust.json",
        kernel.home / "config.toml",
        kernel.home / "secrets.toml",
        kernel.project_root / "capabilities",
        bundled_path("capabilities"),
        kernel.project_root / ".markbot",
    ]
    entries: list[tuple[str, int, int]] = []
    for root in roots:
        if not root.exists():
            entries.append((str(root), -1, -1))
            continue
        if root.is_file():
            stat = root.stat()
            entries.append((str(root), stat.st_mtime_ns, stat.st_size))
            continue
        learned = root == kernel.home / "learned"
        for dirpath, dirnames, filenames in os.walk(root):
            at_learned_root = learned and Path(dirpath) == root
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in _WATCH_SKIP_DIRS
                and not (at_learned_root and d in _HOT_LEARNED_DIRS)
            )
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if learned and path.relative_to(root).as_posix() in _HOT_LEARNED_FILES:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                entries.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(entries)


def _watch_runtime(
    kernel: Kernel, run_lock: Any, interval_s: float = 2.0
) -> None:
    fingerprint = _runtime_fingerprint(kernel)
    while True:
        time.sleep(interval_s)
        current = _runtime_fingerprint(kernel)
        if current == fingerprint:
            continue
        time.sleep(0.5)  # 等待写入完成，避免读到半个文件
        fingerprint = _runtime_fingerprint(kernel)
        with run_lock:
            try:
                view = kernel.reload_from_disk()
            except Exception as exc:  # noqa: BLE001 - 非法配置保持旧运行时
                print(f"[watch] 重新加载失败（保持当前配置）: {exc}", file=sys.stderr)
                continue
        print(
            f"[watch] 检测到扩展/配置变更，已重新加载 tools={len(view.tools)} "
            f"skills={len(view.skills)}",
            file=sys.stderr,
        )
        for warning in kernel.warnings:
            print(f"[watch] warning: {warning}", file=sys.stderr)
        if kernel.restart_required:
            print(
                "[watch] restart_required: "
                + ", ".join(kernel.restart_required),
                file=sys.stderr,
            )


_CONFIRM_LOCK = threading.Lock()
_PENDING_CONFIRMS: dict[str, dict[str, Any]] = {}
MAX_PENDING_CONFIRMS = 128


class _ChatConfirmUI(NullUI):
    """把工具的确认请求转发到聊天，并等待用户回复。

    服务端无法直接给用户发消息，因此把问题 POST 给渠道（``hook``），渠道负责
    发消息；用户在聊天里回复后，渠道回调 ``POST /confirm`` 唤醒这里。
    """

    def __init__(
        self,
        hook: str,
        chat_id: str,
        user_id: str = "",
        timeout_s: float = 180.0,
        *,
        token: str = "",
    ) -> None:
        self._hook = hook
        self._chat_id = chat_id
        self._user_id = user_id
        self._timeout_s = timeout_s
        self._token = token

    def _post_hook(self, token: str, title: str, message: str) -> None:
        body = json.dumps(
            {
                "token": token,
                "chat_id": self._chat_id,
                "user_id": self._user_id,
                "title": title,
                "message": message,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers[local_auth.HEADER] = self._token
        request = urllib.request.Request(self._hook, data=body, headers=headers, method="POST")
        urllib.request.urlopen(request, timeout=10).read()

    async def confirm(self, title: str, message: str) -> bool:
        token = uuid.uuid4().hex
        slot = {"event": threading.Event(), "approved": False}
        with _CONFIRM_LOCK:
            if len(_PENDING_CONFIRMS) >= MAX_PENDING_CONFIRMS:
                logging.getLogger("markbot.serve").warning("待确认请求过多，按拒绝处理")
                return False
            _PENDING_CONFIRMS[token] = slot
        try:
            # 同步 HTTP 不能跑在事件循环里：渠道慢/挂时不能阻塞整个回合的其它协程
            await asyncio.to_thread(self._post_hook, token, title, message)
            delivered = True
        except Exception as exc:  # noqa: BLE001 - 渠道不可达时按拒绝处理
            logging.getLogger("markbot.serve").warning(
                "确认请求发送失败: %s", type(exc).__name__
            )
            delivered = False
        if not delivered:
            with _CONFIRM_LOCK:
                _PENDING_CONFIRMS.pop(token, None)
            return False
        try:
            await asyncio.to_thread(slot["event"].wait, self._timeout_s)
        finally:
            with _CONFIRM_LOCK:
                _PENDING_CONFIRMS.pop(token, None)
        return bool(slot["approved"] and slot["event"].is_set())


def _resolve_confirm(token: str, approved: bool) -> bool:
    # 原子认领：先摘除再唤醒，重复/迟到的回调只有一个生效，不能覆盖先到的决定
    with _CONFIRM_LOCK:
        slot = _PENDING_CONFIRMS.pop(token, None)
    if slot is None:
        return False
    slot["approved"] = bool(approved)
    slot["event"].set()
    return True


def _memory_idle_loop(kernel: Kernel, run_lock: threading.Lock, idle_minutes: int) -> None:
    """定期整理记忆；模型调用不占锁，只有落盘/回滚阶段与聊天串行。"""
    logger = logging.getLogger("markbot.memory")
    interval = max(60, int(idle_minutes) * 60)
    while True:
        time.sleep(interval)
        try:
            report = asyncio.run(
                Consolidator(
                    kernel.home / "learned",
                    home=kernel.home,
                    # 记忆整理走 fast 角色模型（未配置时就是主模型，ADR 0011）
                    provider=kernel.role_provider("fast")
                    if hasattr(kernel, "role_provider")
                    else kernel.provider,
                    max_sessions=kernel.config.memory.max_sessions_per_run,
                    apply_lock=run_lock,
                    config=kernel.config,
                ).run()
            )
            logger.info(
                "记忆整理 sessions=%d written=%d skipped=%d failed=%d cursor=%s "
                "calls=%d skipped_dup=%d skipped_capacity=%d rejected_invalid=%d "
                "failed_units=%d budget_exhausted=%s compacted=%s "
                "compact_chars=%d->%d duration_ms=%d",
                report.sessions,
                report.written,
                report.skipped,
                report.failed,
                report.cursor_advanced,
                report.calls,
                report.skipped_dup,
                report.skipped_capacity,
                report.rejected_invalid,
                report.failed_units,
                report.budget_exhausted,
                report.compacted,
                report.compacted_before,
                report.compacted_after,
                report.duration_ms,
            )
        except Exception:
            logger.exception("记忆整理异常")


def _idle_archive_loop(
    kernel: Kernel, run_lock: threading.Lock, idle_minutes: int
) -> None:
    """长驻会话空闲后补写归档，让整理器能看到聊到一半的内容。

    每 60 秒检查一次；内核忙时直接跳过，下个周期再试。
    """
    logger = logging.getLogger("markbot.memory")
    while True:
        time.sleep(60)
        if not run_lock.acquire(blocking=False):
            continue
        try:
            sessions = asyncio.run(kernel.archive_idle(idle_minutes))
            if sessions:
                logger.info("空闲归档 sessions=%d", len(sessions))
        except Exception:
            logger.exception("空闲归档异常")
        finally:
            run_lock.release()


# 运行时授权只接受普通程序名；"*"、路径、带空白的值一律丢弃
_GRANT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


def _sanitize_grants(raw: Any) -> tuple[list[str], list[str]]:
    """返回 (合法授权, 被丢弃的值)。"""
    if not isinstance(raw, list):
        return [], [] if raw in (None, "", []) else [str(raw)]
    kept: list[str] = []
    dropped: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        (kept if _GRANT_NAME.match(text) else dropped).append(text)
    return kept, dropped


def _hook_url(hook: Any) -> tuple[str, str | None]:
    """取回调地址；非回环地址返回错误原因。"""
    if not isinstance(hook, dict):
        return "", None
    url = str(hook.get("url") or "").strip()
    # 渠道 webhook 模式可能绑定在本机局域网 IP 上：允许本机地址，外部地址一律拒绝
    if url and not local_auth.is_local_url(url):
        return "", f"callback url must be a local address: {url[:80]}"
    return url, None




def _log_retention_loop(kernel: Kernel, interval_s: float = 6 * 3600) -> None:
    """长驻进程每 6 小时按保留策略清理一次按日日志（启动时 Kernel 已清理过一次）。"""
    while True:
        time.sleep(interval_s)
        try:
            kernel.prune_logs()
        except Exception:
            logging.getLogger("markbot.retention").exception("日志清理异常")



# 优雅停机：停止接收请求后，最多等待在途回合这么久，再取消剩余回合
DRAIN_TIMEOUT_S = 60.0
# 同一组件的崩溃告警最短间隔
ALERT_INTERVAL_S = 600.0
# 首字符须为字母数字且不允许连续点：拒绝 ".."、"a..b"、".hidden" 这类路径形状
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_~-]*(\.[A-Za-z0-9_~-]+)*$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:~-]{0,127}$")
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_PROMPT_CHARS = 100_000
BODY_READ_TIMEOUT_S = 10.0
MAX_HANDLER_THREADS = 64
STREAM_PING_S = 15.0


def _valid_session_id(value: str) -> bool:
    return 0 < len(value) <= 160 and bool(_SESSION_ID.match(value))


def _valid_chat_id(value: str) -> bool:
    return 0 < len(value) <= 256 and all(ch.isprintable() for ch in value)


class _BodyError(Exception):
    """请求体不合法（过大/超时/分块传输），携带要返回的 HTTP 状态码。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_CHANNEL = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
# 渠道消息 id（飞书 om_…）：后台结果回到原话题时只接受这种形状
_MESSAGE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _parse_bool(value: Any) -> bool | None:
    """严格解析布尔值：只接受 bool、0/1 与明确的 "true"/"false"。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
        if lowered in {"0", "1"}:
            return lowered == "1"
    return None


def _notify_target(hook: dict[str, Any]) -> dict[str, str]:
    """取渠道给出的回复位置（引用哪条消息、是否在话题内）；非法值直接忽略。"""
    reply_to = str(hook.get("reply_to") or "").strip()
    if not reply_to or not _MESSAGE_ID.match(reply_to):
        return {}
    value = hook.get("reply_in_thread")
    in_thread = value if isinstance(value, bool) else str(value or "").lower() in {
        "1", "true", "yes", "on",
    }
    return {"reply_to": reply_to, "reply_in_thread": "true" if in_thread else "false"}


def parse_chat_request(data: Any) -> tuple[dict[str, Any] | None, str | None]:
    """解析 /chat 与 /tasks 共用的请求体；返回 ``(参数, 错误)``。"""
    if not isinstance(data, dict):
        return None, "invalid json"
    prompt = str(data.get("prompt") or "").strip()
    if len(prompt) > MAX_PROMPT_CHARS:
        return None, "prompt too long"
    session_id = str(data.get("session_id") or "") or None
    if session_id and not _valid_session_id(session_id):
        return None, "invalid session_id"
    idempotency_key = str(data.get("idempotency_key") or "").strip()
    if idempotency_key and not _IDEMPOTENCY_KEY.match(idempotency_key):
        return None, "invalid idempotency_key"
    grants, dropped = _sanitize_grants(data.get("grants"))
    confirm_hook = data.get("confirm_hook") or {}
    notify_hook = data.get("notify_hook") or {}
    if not isinstance(confirm_hook, dict):
        confirm_hook = {}
    if not isinstance(notify_hook, dict):
        notify_hook = {}
    for hook in (confirm_hook, notify_hook):
        _, reason = _hook_url(hook)
        if reason:
            return None, reason
    # 后台任务结果要回到发起它的话题：只保留合法形状的回复目标
    notify_hook = {
        key: value
        for key, value in notify_hook.items()
        if key not in ("reply_to", "reply_in_thread")
    } | _notify_target(notify_hook)
    if not prompt:
        return None, "prompt is required"
    # 只接受已登记项目的名称（不接受路径）：请求体不能把工作区指到任意目录（ADR 0013）
    project = str(data.get("project") or "").strip() or None
    if project and not _PROJECT.match(project):
        return None, "invalid project"
    # 渠道名只用于告诉模型「回复发到哪、能不能发图片」，不影响权限
    channel = str(data.get("channel") or "").strip().lower() or None
    if channel and not _CHANNEL.match(channel):
        channel = None
    return {
        "channel": channel,
        "project": project,
        "prompt": prompt,
        "session_id": session_id,
        "grants": grants,
        "dropped": dropped,
        "confirm_hook": confirm_hook,
        "notify_hook": notify_hook,
        "stream": bool(data.get("stream")),
        "idempotency_key": idempotency_key,
    }, None


def execute_chat(
    kernel: Kernel,
    run_lock: Any,
    auth_token: str,
    prompt: str,
    session_id: str | None,
    grants: list[str],
    confirm_hook: dict[str, Any],
    notify_hook: dict[str, Any],
    *,
    on_delta: Any = None,
    on_event: Any = None,
    project: str | None = None,
    channel: str | None = None,
    should_run: Any = None,
    on_start: Any = None,
):
    """执行一个聊天回合（/chat 与异步任务共用）。确认 UI 与授权只属于本回合。

    ``should_run``：拿到会话锁之后再问一次是否还要执行。排在同一会话后面的任务在等锁期间
    被 /stop 取消时，不能拿到锁之后照常跑（2026-11-23：/stop 后排队的消息又跑了 112 秒）。
    ``on_start``：确定要执行后回调，异步任务据此把状态从 queued 改成 running。
    """
    with session_scope(run_lock, session_id), bind_log_context(
        session_id=session_id or ""
    ):
        if should_run is not None and not should_run():
            from markbot.kernel.loop import TurnResult

            return TurnResult(
                stopped_reason="cancelled", error="任务在开始前被取消", session_id=session_id
            )
        if on_start is not None:
            on_start()
        turn_ui = None
        hook_url, _ = _hook_url(confirm_hook)
        if hook_url:
            # 确认等待必须短于工具超时：否则工具先在 60s 超时返回，用户随后回复也没人接收
            tool_timeout = float(getattr(kernel.config.agent, "tool_timeout_s", 60.0) or 60.0)
            turn_ui = _ChatConfirmUI(
                hook_url,
                str(confirm_hook.get("chat_id") or ""),
                str(confirm_hook.get("user_id") or ""),
                timeout_s=max(10.0, tool_timeout - 10.0),
                token=auth_token,
            )
        # 渠道把“主动发消息”的回调地址带进来，cron 工具据此决定结果投递到哪
        notify_url, _ = _hook_url(notify_hook)
        notify_chat = str(notify_hook.get("chat_id") or "")
        metadata: dict[str, Any] = {}
        if notify_url and notify_chat:
            metadata["notify"] = {"url": notify_url, "chat_id": notify_chat}
            # 话题回复目标：后台任务、定时任务的结果都应回到原话题
            metadata["notify"].update(_notify_target(notify_hook))
        if channel:
            metadata["channel"] = channel
        return asyncio.run(
            kernel.run(
                prompt,
                session_id=session_id,
                # 预先分配的新会话 id（异步任务）走 session_id 分支：找不到归档时按该 id 新建
                new_session=not session_id,
                # 多个聊天并存：开新会话时不能结束其他聊天的会话
                end_previous=False,
                metadata=metadata or None,
                on_delta=on_delta,
                on_event=on_event,
                ui=turn_ui,
                grants=grants,
                project=project,
            )
        )


class _Alerts:
    """后台组件崩溃等运维告警：发到最近一次对话的渠道（个人助手只有一个主人），按组件限频。"""

    def __init__(self, token: str, deliver: Any) -> None:
        self._token = token
        self._deliver = deliver
        self._target: dict[str, str] = {}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self.logger = logging.getLogger("markbot.alerts")

    def remember(self, notify_hook: dict[str, Any]) -> None:
        url, _ = _hook_url(notify_hook)
        chat_id = str(notify_hook.get("chat_id") or "")
        if url and chat_id:
            with self._lock:
                self._target = {"url": url, "chat_id": chat_id}

    def send(self, key: str, text: str) -> None:
        now = time.time()
        with self._lock:
            target = dict(self._target)
            if now - self._last.get(key, 0.0) < ALERT_INTERVAL_S:
                return
            self._last[key] = now
        self.logger.warning("告警 %s chars=%d", key, len(text))
        if target:
            try:
                self._deliver(target, text)
            except Exception:
                self.logger.exception("告警发送失败")


@dataclass
class _ServerDeps:
    """装配结果：HTTP 入口与后台组件共用，Handler 通过 ``self.server.deps`` 取用。"""

    kernel: Kernel
    run_lock: Any
    auth_token: str
    tasks: TaskManager
    commands: SessionCommands
    alerts: _Alerts
    supervisor: Supervisor
    cron: CronService | None


class _Segment:
    """路由模式里的「任意一段」占位符。"""

    __slots__ = ()


_SEG = _Segment()


@dataclass(frozen=True)
class _Route:
    pattern: tuple[Any, ...]
    handler: Callable[[Any, list[str], dict[str, str]], None]
    auth: bool = True


def _match(pattern: tuple[Any, ...], parts: list[str]) -> list[str] | None:
    """匹配成功返回按顺序抓到的动态段，否则 ``None``。"""
    if len(pattern) != len(parts):
        return None
    captured: list[str] = []
    for want, got in zip(pattern, parts, strict=True):
        if isinstance(want, _Segment):
            captured.append(got)
        elif want != got:
            return None
    return captured


class _Handler(BaseHTTPRequestHandler):
    """请求处理；依赖从 ``self.server.deps`` 取，不靠闭包捕获。"""

    # 慢速连接（slowloris）不能无限占着处理线程；长轮询/流式靠 ping 写保活
    timeout = 30.0

    @property
    def deps(self) -> _ServerDeps:
        return self.server.deps  # type: ignore[attr-defined]

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> tuple[list[str], dict[str, str]]:
        parsed = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        return parts, query

    def _authorized(self) -> bool:
        return local_auth.verify(self.headers.get(local_auth.HEADER), self.deps.auth_token)

    def _read_json(self) -> Any:
        if self.headers.get("Transfer-Encoding"):
            raise _BodyError(400, "chunked transfer encoding is not supported")
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            raise _BodyError(400, "invalid content-length") from None
        if length < 0:
            raise _BodyError(400, "invalid content-length")
        if length > MAX_BODY_BYTES:
            raise _BodyError(413, "request body too large")
        if length == 0:
            return {}
        try:
            self.connection.settimeout(BODY_READ_TIMEOUT_S)
            try:
                body = self.rfile.read(length)
            finally:
                self.connection.settimeout(self.timeout)
        except (TimeoutError, OSError):
            raise _BodyError(408, "request body read timeout") from None
        if len(body) < length:
            raise _BodyError(400, "incomplete request body")
        try:
            return json.loads(body or b"{}")
        except ValueError:
            return None

    def do_GET(self) -> None:
        parts, query = self._route()
        self._dispatch(_GET_ROUTES, parts, query)

    def do_POST(self) -> None:
        parts, query = self._route()
        self._dispatch(_POST_ROUTES, parts, query)

    def _dispatch(
        self, routes: tuple[_Route, ...], parts: list[str], query: dict[str, str]
    ) -> None:
        route: _Route | None = None
        ids: list[str] = []
        for candidate in routes:
            captured = _match(candidate.pattern, parts)
            if captured is not None:
                route, ids = candidate, captured
                break
        # 没匹配到的路径也要先过鉴权：不让未鉴权方探测出哪些端点存在
        if (route is None or route.auth) and not self._authorized():
            if self.command == "POST":
                _LOG.warning(
                    "拒绝未鉴权请求 path=%s peer=%s",
                    urllib.parse.urlsplit(self.path).path,
                    self.client_address[0],
                )
            self._json(401, {"error": "unauthorized"})
            return
        if route is None:
            self._json(404, {"error": "not found"})
            return
        try:
            route.handler(self, ids, query)
        except _BodyError as exc:
            self.close_connection = True
            try:
                self._json(exc.status, {"error": exc.message})
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            _HTTP_LOG.exception(
                "处理请求失败 path=%s", urllib.parse.urlsplit(self.path).path
            )
            try:
                self._json(500, {"error": "internal error"})
            except OSError:
                pass

    # ------------------------------------------------------------ GET
    def _get_health(self, ids: list[str], query: dict[str, str]) -> None:
        # 未鉴权只给 status（存活探针够用）；组件/模型/用量细节需令牌
        if self._authorized():
            self._json(200, self._health())
        else:
            self._json(200, {"status": self._health_status()})

    def _get_metrics(self, ids: list[str], query: dict[str, str]) -> None:
        deps = self.deps
        stats = deps.run_lock.stats()
        components = deps.supervisor.status()
        extra = {
            "markbot_turns_active": float(stats.get("active", 0)),
            "markbot_tasks_active": float(deps.tasks.active_count()),
            "markbot_components_down": float(
                sum(1 for item in components.values() if not item["alive"])
            ),
            "markbot_cron_running": float(
                len(deps.cron.running_jobs()) if deps.cron is not None else 0
            ),
        }
        body = deps.kernel.logs.metrics.prometheus(extra).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _get_projects(self, ids: list[str], query: dict[str, str]) -> None:
        self._json(200, {"projects": self.deps.kernel.projects()})

    def _get_tasks(self, ids: list[str], query: dict[str, str]) -> None:
        items = self.deps.tasks.list(
            session_id=query.get("session_id") or None,
            active=query.get("active") in {"1", "true", "yes"},
            limit=_int(query.get("limit"), 20),
        )
        self._json(200, {"tasks": [item.as_dict() for item in items]})

    def _get_task(self, ids: list[str], query: dict[str, str]) -> None:
        record = self.deps.tasks.get(ids[0])
        if record is None:
            self._json(404, {"error": "task not found"})
        else:
            self._json(200, record.as_dict())

    def _get_task_events(self, ids: list[str], query: dict[str, str]) -> None:
        payload = self.deps.tasks.events(
            ids[0], after=_int(query.get("after"), 0), wait_s=_float(query.get("wait"), 0.0)
        )
        if payload is None:
            self._json(404, {"error": "task not found"})
        else:
            self._json(200, payload)

    def _get_session_status(self, ids: list[str], query: dict[str, str]) -> None:
        if not _valid_session_id(ids[0]):
            self._json(400, {"error": "invalid session_id"})
            return
        info = self.deps.kernel.turn_status(ids[0])
        info["tasks"] = [
            item.as_dict() for item in self.deps.tasks.list(session_id=ids[0], limit=5)
        ]
        self._json(200, info)

    def _health_status(self) -> str:
        deps = self.deps
        status = deps.supervisor.overall()
        # 线程活着但任务文件持续读不出来：业务已停摆，不能让顶层状态继续报 ok
        if (
            deps.cron is not None
            and deps.cron.health()["state"] == "degraded"
            and status == "ok"
        ):
            status = "degraded"
        return status

    def _health(self) -> dict[str, Any]:
        deps = self.deps
        status = self._health_status()
        jobs = 0
        cron_health: dict[str, Any] = {}
        if deps.cron is not None:
            cron_health = deps.cron.health()
            try:
                jobs = len(deps.cron.list_jobs())
            except Exception:  # noqa: BLE001 - 健康检查不能因坏文件失败
                jobs = -1
        return {
            "status": status,
            "tools": len(deps.kernel.runtime.tools),
            "skills": len(deps.kernel.runtime.skills),
            "cron": {
                "enabled": deps.cron is not None,
                "state": cron_health.get("state", "disabled"),
                "jobs": jobs,
                "running": deps.cron.running_jobs() if deps.cron is not None else [],
                "load_failures": cron_health.get("load_failures", 0),
                "last_load_error": cron_health.get("last_load_error", ""),
            },
            "turns": deps.run_lock.stats(),
            "tasks": {"active": deps.tasks.active_count()},
            "components": deps.supervisor.status(),
            "restart_required": list(
                getattr(deps.kernel, "restart_required", []) or []
            ),
            "models": deps.kernel.provider.status() if hasattr(deps.kernel.provider, "status") else [],
            "tokens_today": deps.kernel.logs.metrics.tokens_today(),
        }

    # ------------------------------------------------------------ POST
    def _post_confirm(self, ids: list[str], query: dict[str, str]) -> None:
        data = self._read_json()
        if not isinstance(data, dict):
            self._json(400, {"error": "invalid json"})
            return
        approved = _parse_bool(data.get("approved"))
        if approved is None:
            self._json(400, {"error": "invalid approved"})
            return
        token = str(data.get("token") or "")
        ok = _resolve_confirm(token, approved)
        _LOG.info("/confirm approved=%s ok=%s", approved, ok)
        self._json(200 if ok else 404, {"ok": ok})

    def _post_command(self, ids: list[str], query: dict[str, str]) -> None:
        """统一命令入口：``{"text": "/btw ..."}`` 或 ``{"command": "btw", "args": "..."}``。

        ``chat_id`` 可选：渠道的会话键（话题隔离）查不到 session_id 时，服务端据
        任务记录里的 notify.chat_id 在唯一活跃会话中定位（ADR 0021）。
        """
        service = self.deps.commands
        data = self._read_json()
        if not isinstance(data, dict):
            self._json(400, {"error": "invalid json"})
            return
        session_id = str(data.get("session_id") or "").strip() or None
        if session_id and not _valid_session_id(session_id):
            self._json(400, {"error": "invalid session_id"})
            return
        chat_id = str(data.get("chat_id") or "").strip() or None
        if chat_id and not _valid_chat_id(chat_id):
            self._json(400, {"error": "invalid chat_id"})
            return
        line = str(data.get("text") or "").strip()
        if line:
            result = service.execute_line(line, session_id=session_id, chat_id=chat_id)
        else:
            result = service.execute(
                str(data.get("command") or ""), str(data.get("args") or ""),
                session_id=session_id, chat_id=chat_id,
            )
        if result is None:
            self._json(404, {"error": "unknown command"})
            return
        parsed = parse_command(line) if line else None
        _LOG.info(
            "命令 %s session=%s chat=%s ok=%s status=%s chars=%d",
            (parsed[0] if parsed else str(data.get("command") or "-")[:32]),
            session_id or "-",
            chat_id or "-",
            result.ok,
            result.status,
            len(line),
        )
        payload: dict[str, Any] = {"ok": result.ok, "text": result.text}
        if result.data:
            payload["data"] = result.data
        self._json(result.status, payload)

    def _post_chat(self, ids: list[str], query: dict[str, str]) -> None:
        request = self._parse()
        if request is None:
            return
        _LOG.info(
            "/chat 请求 session=%s prompt_chars=%d grants=%s stream=%s",
            request["session_id"] or "-",
            len(request["prompt"]),
            ",".join(request["grants"]) or "-",
            request["stream"],
        )
        if request["stream"]:
            self._stream_chat(request)
            return
        result = self._run_chat(request)
        _LOG.info(
            "/chat 完成 session=%s reason=%s has_error=%s",
            result.session_id,
            result.stopped_reason,
            bool(result.error),
        )
        self._json(
            200,
            {
                "text": result.text,
                "stopped_reason": result.stopped_reason,
                "error": result.error,
                "session_id": result.session_id,
            },
        )

    def _post_task(self, ids: list[str], query: dict[str, str]) -> None:
        request = self._parse()
        if request is None:
            return
        session_id = request["session_id"] or new_session_id()
        notify_url, _ = _hook_url(request["notify_hook"])
        notify = (
            {"url": notify_url, "chat_id": str(request["notify_hook"].get("chat_id") or "")}
            if notify_url and request["notify_hook"].get("chat_id")
            else {}
        )
        if notify:
            notify.update(_notify_target(request["notify_hook"]))
        raw_key = (
            self.headers.get("Idempotency-Key") or request.get("idempotency_key") or ""
        ).strip()
        if raw_key and not _IDEMPOTENCY_KEY.match(raw_key):
            self._json(400, {"error": "invalid idempotency_key"})
            return
        # 按目标聊天作用域哈希：不同聊天复用同一键互不干扰，键本身不落盘明文
        scoped_key = (
            hashlib.sha256(
                f"{notify.get('chat_id', '')}\0{raw_key}".encode()
            ).hexdigest()
            if raw_key
            else ""
        )
        try:
            record = self.deps.tasks.submit(
                prompt=request["prompt"],
                session_id=session_id,
                notify=notify,
                args={
                    "grants": request["grants"],
                    "confirm_hook": request["confirm_hook"],
                    "notify_hook": request["notify_hook"],
                    "project": request["project"],
                    "channel": request["channel"],
                },
                idempotency_key=scoped_key,
            )
        except TaskLimitError:
            self._json(429, {"error": "too many active tasks"})
            return
        except IdempotencyConflict:
            self._json(409, {"error": "idempotency key conflict"})
            return
        _LOG.info(
            "/tasks 提交 task=%s session=%s prompt_chars=%d",
            record.task_id, session_id, len(request["prompt"]),
        )
        self._json(202, record.as_dict())

    def _post_task_cancel(self, ids: list[str], query: dict[str, str]) -> None:
        self._task_action(self.deps.tasks.cancel, ids[0])

    def _post_task_detach(self, ids: list[str], query: dict[str, str]) -> None:
        self._task_action(self.deps.tasks.detach, ids[0])

    def _post_task_ack(self, ids: list[str], query: dict[str, str]) -> None:
        self._task_action(self.deps.tasks.ack, ids[0])

    def _task_action(self, action: Callable[[str], Any], task_id: str) -> None:
        record = action(task_id)
        if record is None:
            self._json(404, {"error": "task not found"})
        else:
            self._json(200, record.as_dict())

    def _post_session_cancel(self, ids: list[str], query: dict[str, str]) -> None:
        if not _valid_session_id(ids[0]):
            self._json(400, {"error": "invalid session_id"})
            return
        cancelled = self.deps.tasks.cancel_session(ids[0])
        direct = self.deps.kernel.cancel(ids[0])
        self._json(200, {"cancelled": bool(cancelled or direct), "tasks": cancelled})

    # ------------------------------------------------------------ 聊天
    def _parse(self) -> dict[str, Any] | None:
        request, error = parse_chat_request(self._read_json())
        if error:
            if error.startswith("callback url"):
                _LOG.warning("拒绝非本机回调地址")
            self._json(400, {"error": error})
            return None
        assert request is not None
        if request["dropped"]:
            _LOG.warning("丢弃不合法的运行时授权 count=%d", len(request["dropped"]))
        self.deps.alerts.remember(request["notify_hook"])
        return request

    def _run_chat(self, request: dict[str, Any], on_delta=None, should_run=None):
        deps = self.deps
        return execute_chat(
            deps.kernel,
            deps.run_lock,
            deps.auth_token,
            request["prompt"],
            request["session_id"],
            request["grants"],
            request["confirm_hook"],
            request["notify_hook"],
            on_delta=on_delta,
            project=request["project"],
            channel=request["channel"],
            should_run=should_run,
        )

    def _stream_chat(self, request: dict[str, Any]) -> None:
        """NDJSON 流式返回：每行一个事件，最后一行是 done/error。

        客户端断开（写失败，含 ping 保活探测）即取消回合：不让无人接收的
        回合继续消耗模型与工具。ping 是未知 type 事件，旧客户端会忽略。
        """
        # 预分配会话 id：断开时才知道要取消哪个回合（新会话也一样）
        session_id = request["session_id"] or new_session_id()
        request = {**request, "session_id": session_id}
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        disconnected = threading.Event()
        write_lock = threading.Lock()

        def write_line(payload: dict[str, Any]) -> bool:
            with write_lock:
                try:
                    self.wfile.write(
                        (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                    self.wfile.flush()
                    return True
                except OSError:
                    return False

        def emit(payload: dict[str, Any]) -> None:
            if disconnected.is_set():
                return
            if not write_line(payload):
                disconnected.set()
                # 回合可能还没拿到会话锁：kernel.cancel 返回 False 时靠
                # should_run 在开跑前拦下；已在跑则直接取消。
                try:
                    self.deps.kernel.cancel(session_id)
                except Exception:  # noqa: BLE001 - 取消失败不能拖垮连接处理
                    _LOG.exception("流式断开后取消回合失败 session=%s", session_id)

        def on_delta(text: str) -> None:
            emit({"type": "delta", "text": text})

        def ping_loop() -> None:
            while not disconnected.wait(STREAM_PING_S):
                emit({"type": "ping"})

        pinger = threading.Thread(target=ping_loop, daemon=True, name="stream-ping")
        pinger.start()
        try:
            result = self._run_chat(
                request, on_delta=on_delta, should_run=lambda: not disconnected.is_set()
            )
        except Exception as exc:
            _LOG.exception("/chat 流式处理失败")
            emit({"type": "error", "error": f"{type(exc).__name__}: {exc}"})
            return
        finally:
            # 先停 ping 再发 done，避免 done 之后还有 ping 行
            was_disconnected = disconnected.is_set()
            disconnected.set()
            pinger.join(timeout=1.0)
            if was_disconnected:
                disconnected.set()
        _LOG.info(
            "/chat 流式完成 session=%s reason=%s has_error=%s",
            result.session_id,
            result.stopped_reason,
            bool(result.error),
        )
        if not was_disconnected:
            write_line(
                {
                    "type": "done",
                    "text": result.text,
                    "stopped_reason": result.stopped_reason,
                    "error": result.error,
                    "session_id": result.session_id,
                }
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        # 访问日志只记方法/路径（不带 query）/状态：query 里可能有会话 id 等内容
        request_line = str(args[0]) if args else ""
        parts = request_line.split()
        path = urllib.parse.urlsplit(parts[1]).path if len(parts) > 1 else "-"
        _HTTP_LOG.info(
            "%s %s %s", parts[0] if parts else "-", path, args[1] if len(args) > 1 else "-"
        )


# /health 未鉴权只回 status，便于探活；/metrics 含用量与任务计数，
# 与其余端点一样要求本机令牌（抓取端带 X-MarkBot-Token 头即可）。
_GET_ROUTES = (
    _Route(("health",), _Handler._get_health, auth=False),
    _Route(("metrics",), _Handler._get_metrics),
    _Route(("projects",), _Handler._get_projects),
    _Route(("tasks",), _Handler._get_tasks),
    _Route(("tasks", _SEG), _Handler._get_task),
    _Route(("tasks", _SEG, "events"), _Handler._get_task_events),
    _Route(("sessions", _SEG, "status"), _Handler._get_session_status),
)
_POST_ROUTES = (
    _Route(("confirm",), _Handler._post_confirm),
    _Route(("chat",), _Handler._post_chat),
    _Route(("commands",), _Handler._post_command),
    _Route(("tasks",), _Handler._post_task),
    _Route(("tasks", _SEG, "cancel"), _Handler._post_task_cancel),
    _Route(("tasks", _SEG, "detach"), _Handler._post_task_detach),
    _Route(("tasks", _SEG, "ack"), _Handler._post_task_ack),
    _Route(("sessions", _SEG, "cancel"), _Handler._post_session_cancel),
)


class _LimitedHTTPServer(ThreadingHTTPServer):
    """处理线程有上限的 HTTP 服务：超限连接直接 503，不无界起线程。"""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, *args: Any, max_threads: int = MAX_HANDLER_THREADS, **kwargs: Any):
        self._slots = threading.BoundedSemaphore(max(1, int(max_threads)))
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\nContent-Length: 24\r\n"
                    b"Connection: close\r\n\r\n{\"error\": \"server busy\"}"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _start_cron(
    kernel: Kernel, run_lock: Any, supervisor: Supervisor, auth_token: str = ""
) -> CronService | None:
    """按配置装配并启动定时任务调度器；未启用时返回 ``None``。"""
    if not kernel.config.cron.enabled:
        _LOG.info("定时任务调度器已关闭（[cron] enabled = false）")
        return None
    cron_cfg = kernel.config.cron
    cron = CronService(
        kernel.home / "cron" / "jobs.json",
        on_job=build_job_runner(kernel, run_lock=run_lock),
        default_delivery=cron_cfg.default_delivery,
        default_timezone=cron_cfg.timezone or None,
        max_concurrent=cron_cfg.max_concurrent,
        job_timeout_s=cron_cfg.job_timeout_s,
        max_retries=cron_cfg.max_retries,
        retry_backoff_s=cron_cfg.retry_backoff_s,
        misfire_policy=cron_cfg.misfire_policy,
        misfire_grace_s=cron_cfg.misfire_grace_s,
        alert_after_failures=cron_cfg.alert_after_failures,
        on_failure=build_failure_notifier(kernel),
    )
    # commitments 到期检查 + 延迟通知刷出：复用 cron tick，不另起调度器。
    # 提醒投递走与 cron 相同的通知门控（_cron_deliver）。
    gate = NotifyGate.for_home(kernel.home, kernel.config)
    commitments = CommitmentStore.for_home(kernel.home)

    def _commitment_deliver(item: dict, text: str) -> bool:
        from types import SimpleNamespace

        job = SimpleNamespace(
            id=f"commitment:{item['id']}",
            payload=SimpleNamespace(notify=item.get("notify") or {}),
        )
        return _cron_deliver(
            job, text, auth_token,
            priority=str(item.get("priority") or "normal"), gate=gate,
        )

    def _flush_delayed(item: dict) -> bool:
        from types import SimpleNamespace

        job = SimpleNamespace(
            id=f"delayed:{item['id']}",
            payload=SimpleNamespace(notify={
                "url": item["url"], "chat_id": item["chat_id"],
                "reply_to": item.get("reply_to") or "",
                "reply_in_thread": item.get("reply_in_thread") or "",
            }),
        )
        # 延迟消息在入队时已过门控（指纹已记录），刷出时直投不再判定，
        # 否则会被自己的指纹误判为重复。
        return _cron_deliver(
            job, item["text"], auth_token, priority="urgent", pre_admitted=True
        )

    def _tick_hook() -> None:
        cfg = getattr(kernel.config, "commitments", None)
        if cfg is None or (
            getattr(cfg, "enabled", True) and getattr(cfg, "reminder_enabled", True)
        ):
            check_due_commitments(
                commitments,
                _commitment_deliver,
                lead_minutes=float(getattr(cfg, "reminder_lead_minutes", 0) or 0),
                max_reminders=int(getattr(cfg, "max_reminders_per_item", 1) or 0),
            )
        gate.flush_delayed(_flush_delayed)

    cron.register_tick_hook(_tick_hook, background=True)
    set_service(cron)
    cron.start_in_thread()
    supervisor.watch("cron-scheduler", cron.is_running, cron.start_in_thread)
    _LOG.info("定时任务调度器已启动 store=%s", cron.store_path)
    return cron


def _spawn_idle_loops(kernel: Kernel, run_lock: Any, supervisor: Supervisor) -> None:
    """记忆整理与空闲归档两个后台循环；按 ``[memory]`` 配置决定是否启动。"""
    memory = kernel.config.memory
    if memory.enabled and memory.auto_consolidate and memory.idle_minutes > 0:
        supervisor.spawn("memory-idle", _memory_idle_loop, kernel, run_lock, memory.idle_minutes)
        _LOG.info("记忆整理已启用 interval_minutes=%d", memory.idle_minutes)
    else:
        _LOG.info("记忆整理未启用（[memory] enabled/auto_consolidate/idle_minutes）")
    if memory.enabled and memory.idle_archive_minutes > 0:
        supervisor.spawn(
            "memory-idle-archive",
            _idle_archive_loop,
            kernel,
            run_lock,
            memory.idle_archive_minutes,
        )
        _LOG.info("空闲归档已启用 idle_minutes=%d", memory.idle_archive_minutes)
    else:
        _LOG.info("空闲归档未启用（[memory] enabled/idle_archive_minutes）")


def _assemble(kernel: Kernel, auth_token: str) -> _ServerDeps:
    """装配并发闸门、任务/命令层、告警与全部后台组件。"""
    # 同一会话串行、不同会话并发；运行时重载/记忆整理/空闲归档以独占方式执行
    run_lock = RunGate(kernel.config.agent.max_concurrent_turns)

    def task_runner(record, args, on_delta, on_event):
        return execute_chat(
            kernel,
            run_lock,
            auth_token,
            args["prompt"],
            record.session_id,
            list(args.get("grants") or []),
            dict(args.get("confirm_hook") or {}),
            dict(args.get("notify_hook") or {}),
            on_delta=on_delta,
            on_event=on_event,
            project=args.get("project"),
            channel=args.get("channel"),
            should_run=lambda: not record.cancel_requested,
            on_start=args.get("_on_start"),
        )

    tasks = TaskManager(
        kernel.home,
        task_runner,
        notify_config=kernel.config,
        token=auth_token,
        cancel=kernel.cancel,
        show_progress=kernel.config.ui.show_progress,
    )
    # 统一命令层：/stop、/status、/btw 等会话控制由这里实现，渠道只负责转发
    commands = SessionCommands(kernel, tasks)
    alerts = _Alerts(
        auth_token,
        lambda target, text: tasks._post_notify(target, text, priority="urgent"),
    )
    supervisor = Supervisor(
        on_crash=lambda name, reason: alerts.send(
            f"component:{name}", f"⚠️ MarkBot 后台组件「{name}」异常，已自动重启：{reason[:200]}"
        )
    )
    if hasattr(kernel.provider, "on_circuit_open"):
        kernel.provider.on_circuit_open = lambda label, count: alerts.send(
            f"circuit:{label}",
            f"⚠️ 模型 {label} 连续失败 {count} 次，已暂时切换到备用模型。",
        )
    supervisor.spawn("log-retention", _log_retention_loop, kernel)
    supervisor.spawn("runtime-watch", _watch_runtime, kernel, run_lock)
    cron = _start_cron(kernel, run_lock, supervisor, auth_token)
    _spawn_idle_loops(kernel, run_lock, supervisor)
    supervisor.start_monitor()
    return _ServerDeps(
        kernel=kernel,
        run_lock=run_lock,
        auth_token=auth_token,
        tasks=tasks,
        commands=commands,
        alerts=alerts,
        supervisor=supervisor,
        cron=cron,
    )


def run_server(
    kernel: Kernel,
    *,
    host: str,
    port: int,
    log_file: Path | str,
    auth_token: str,
) -> int:
    """启动 HTTP 入口并阻塞到退出；返回进程退出码。"""
    # 同 home 双 serve 锁：第二个实例明确报错，而不是与已有实例抢
    # 同一份任务/会话状态（不同端口也拦）。
    serve_lock = ServeLock(kernel.home)
    try:
        serve_lock.acquire()
    except ServeLockError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    install_log_context()
    # 先占住端口再装配：端口被占用时不能先去恢复任务、启动后台线程，
    # 否则启动失败的实例会改写正在运行的实例的任务状态。
    try:
        server = _LimitedHTTPServer((host, port), _Handler)
    except Exception:
        serve_lock.release()
        raise
    try:
        deps = _assemble(kernel, auth_token)
    except Exception:
        server.server_close()
        serve_lock.release()
        raise
    server.deps = deps
    server.daemon_threads = True
    print(
        f"MarkBot2 HTTP 入口: http://{host}:{port}  "
        "(GET /health, POST /chat, POST /tasks, POST /confirm)"
    )
    print(f"运行日志: {log_file}")
    print(f"鉴权令牌: {local_auth.token_path(markbot_home())}（请求需带 {local_auth.HEADER} 头）")
    print(f"定时任务: {'已启用 ' + str(deps.cron.store_path) if deps.cron is not None else '已禁用'}")

    stopping = threading.Event()

    def request_stop(*_args: Any) -> None:
        if stopping.is_set():
            return
        stopping.set()
        _LOG.info("收到停止信号，开始优雅停机")
        sd_notify("STOPPING=1")
        # serve_forever 在主线程里阻塞：shutdown() 必须从别的线程调用
        threading.Thread(target=server.shutdown, daemon=True, name="http-shutdown").start()

    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None and threading.current_thread() is threading.main_thread():
            try:
                signal.signal(sig, request_stop)
            except (OSError, ValueError):
                pass

    recovery_timer = _start_recovery_timer(deps.tasks)
    sd_notify("READY=1")
    exit_code = 0
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception:
        _LOG.exception("HTTP 服务异常退出")
        exit_code = 1
    finally:
        if recovery_timer is not None:
            recovery_timer.cancel()
            if recovery_timer.is_alive() and recovery_timer is not threading.current_thread():
                recovery_timer.join(timeout=5.0)
                if recovery_timer.is_alive():
                    _LOG.warning("恢复通知定时器在停机时仍未结束")
        deps.supervisor.stop()
        if deps.cron is not None:
            deps.cron.stop()
            set_service(None)
        server.server_close()
        _drain(kernel, deps.tasks, _LOG)
        asyncio.run(kernel.shutdown())
        serve_lock.release()
    return exit_code


def _start_recovery_timer(
    tasks: TaskManager, delay_s: float = 10.0
) -> threading.Timer | None:
    """稍后通知被中断任务 / 补投未送达结果；返回 daemon Timer 供停机 cancel/join。"""
    if not (tasks.recovered or tasks.pending_delivery):
        return None
    timer = threading.Timer(delay_s, tasks.notify_recovered)
    timer.daemon = True
    timer.start()
    return timer


def _active_task_ids(tasks: TaskManager) -> list[str]:
    getter = getattr(tasks, "active_ids", None)
    if callable(getter):
        try:
            return sorted(str(item) for item in getter())
        except Exception:  # noqa: BLE001 - 停机收尾日志不能因查询失败中断
            return []
    counter = getattr(tasks, "active_count", None)
    if callable(counter):
        try:
            count = max(0, int(counter()))
        except Exception:  # noqa: BLE001
            return []
        return [f"task#{index}" for index in range(count)]
    return []


def _drain(kernel: Kernel, tasks: TaskManager, logger: logging.Logger) -> None:
    """等待在途回合与异步任务收尾；总超时后取消剩余工作并记录未完成任务。"""
    deadline = time.monotonic() + DRAIN_TIMEOUT_S
    while time.monotonic() < deadline:
        if not kernel.running_sessions() and not _active_task_ids(tasks):
            break
        time.sleep(0.2)
    remaining = list(kernel.running_sessions())
    remaining_tasks = _active_task_ids(tasks)
    if remaining:
        logger.warning("停机等待超时，取消在途回合 sessions=%s", ",".join(remaining))
        for session_id in remaining:
            kernel.cancel(session_id)
    if remaining_tasks:
        logger.warning("停机等待超时，取消未结束任务 tasks=%s", ",".join(remaining_tasks))
        for task_id in remaining_tasks:
            try:
                tasks.cancel(task_id)
            except Exception:  # noqa: BLE001 - 停机收尾尽力而为
                logger.exception("取消未结束任务失败 task=%s", task_id)
    if remaining or remaining_tasks:
        # 取消后给收尾留有限时间（补齐中断结果、落盘/归档），总时长仍有界
        grace_deadline = time.monotonic() + 10.0
        while time.monotonic() < grace_deadline:
            if not kernel.running_sessions() and not _active_task_ids(tasks):
                break
            time.sleep(0.2)
        leftover = _active_task_ids(tasks)
        if leftover:
            logger.warning("停机退出时仍有未完成任务 tasks=%s", ",".join(leftover))


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


__all__ = [
    "_ChatConfirmUI",
    "_LimitedHTTPServer",
    "_hook_url",
    "_idle_archive_loop",
    "_memory_idle_loop",
    "_resolve_confirm",
    "_runtime_fingerprint",
    "_sanitize_grants",
    "_valid_chat_id",
    "_valid_session_id",
    "_watch_runtime",
    "execute_chat",
    "parse_chat_request",
    "run_server",
    "_parse_bool",
    "_start_recovery_timer",
]
