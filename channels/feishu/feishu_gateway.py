"""渠道核心：消息队列与处理、聊天内确认、命令（/allow /deny /btw）、调用 MarkBot、主动通知。

从 channel.py 拆出（ADR 0005）；入口仍是 channel.py。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import hmac
import json
import queue
import threading
import time
import traceback
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# channels/_shared.py 在父目录：独立进程启动时 sys.path 未必含它，先补齐再导入
import sys as _sys
from pathlib import Path as _Path

_CHANNELS_DIR = str(_Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in _sys.path:
    _sys.path.insert(0, _CHANNELS_DIR)

from _shared import (
    MAX_MARKBOT_BYTES,
    call_send_answer,
    enqueue_inbox,
    fallback_inbox_key,
    filter_outbound_media,
    is_allowed,
    media_roots_for,
    prune_media_dir,
    read_limited,
    retry_received,
)
from feishu_client import (
    _ALL_WORDS,
    _NO_WORDS,
    _YES_WORDS,
    MSG_TYPE_MAP,
    FeishuClient,
    _extract_local_media,
    _failure_text,
    _multipart_body,
    _safe_filename,
    _transcription_endpoint,
    strip_local_media_markdown,
)
from feishu_common import (
    AUTH_HEADER,
    CARD_TEXT_LIMIT,
    CONFIRM_TTL_S,
    STREAM_EDIT_INTERVAL,
    STREAM_REOPEN_INTERVAL,
    _auth_token,
    _preview,
    log,
    markbot_home,
)
from feishu_parse import (
    _extract_post_attachments,
    _extract_post_content,
    _extract_share_card_content,
    _is_bot_mentioned,
    _resolve_mentions,
    _strip_leading_bot_mention,
    _strip_mention_keys,
)
from feishu_settings import (
    Settings,
)
from feishu_store import (
    Store,
)


def _inbox_key(data: dict[str, Any]) -> str:
    header = data.get("header") or {}
    event_id = str(header.get("event_id") or "")
    if event_id:
        return f"event:{event_id}"
    message_id = str(((data.get("event") or {}).get("message") or {}).get("message_id") or "")
    return f"msg:{message_id}" if message_id else ""


class _TasksUnsupported(Exception):
    """服务端没有 /tasks 接口（旧版本）。"""


def _format_status(data: dict[str, Any]) -> str:
    lines: list[str] = []
    tasks = data.get("tasks") or []
    queued = sum(1 for item in tasks if item.get("state") == "queued")
    if data.get("running"):
        tool = data.get("current_tool")
        activity = str(data.get("activity") or "").strip()
        if not activity:
            activity = "使用工具中…" if tool else "思考中…"
        lines.append(
            f"▶️ 正在执行：{activity} · 第 {data.get('steps', 0)} 步，已调用工具 "
            f"{data.get('tool_calls', 0)} 次，已用 {data.get('elapsed_s', 0)}s"
        )
        if tool:
            lines.append(f"当前工具：{tool}")
    else:
        lines.append(
            "当前没有正在执行的回合。" + (f"（{queued} 个任务排队中）" if queued else "")
        )
    todos = data.get("todos") or []
    if todos:
        marks = {"pending": "⬜", "in_progress": "🔄", "completed": "✅", "cancelled": "➖"}
        done = sum(1 for item in todos if item.get("status") == "completed")
        lines.append(f"任务清单（{done}/{len(todos)}）:")
        lines.extend(
            f"{marks.get(item.get('status'), '⬜')} {item.get('content', '')}" for item in todos[:15]
        )
    for task in tasks[:5]:
        state = "排队中" if task.get("state") == "queued" else task.get("state")
        lines.append(
            f"- {state} · {task.get('prompt_preview', '')} · {task.get('elapsed_s', 0)}s"
        )
    lines.append("发送 /stop 停止当前任务，/retry 重新执行上一条请求。")
    return "\n".join(lines)


# 核心会话控制命令（MarkBot 提供，飞书只做转发）。与 markbot.server.commands.ALIASES 对应。
_CORE_COMMAND_ALIASES = {
    "/stop": "stop",
    "/cancel": "stop",
    "停止": "stop",
    "/status": "status",
    "/tasks": "status",
    "状态": "status",
    "/btw": "btw",
    "插话": "btw",
    "/help": "help",
    "帮助": "help",
}


def _parse_core_command(text: str) -> tuple[str, str] | None:
    """解析核心命令，返回 (规范名, 参数)；不是核心命令时返回 None。"""
    stripped = (text or "").strip()
    if not stripped:
        return None
    parts = stripped.split(None, 1)
    head = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    name = _CORE_COMMAND_ALIASES.get(head.lower())
    if name is None:
        return None
    return name, rest


def _verify_token(settings: Settings, data: dict[str, Any]) -> bool:
    expected = settings.verification_token
    if not expected:
        return False
    header = data.get("header") or {}
    token = str(header.get("token") or data.get("token") or "")
    # 定时比较：token 是唯一的事件来源凭据，逐字节比较会泄露前缀
    return hmac.compare_digest(token.encode(), expected.encode())


class _StreamCard:
    """把模型增量文本渐进写入一张 CardKit 卡片；失败时由调用方回退普通发送。"""

    def __init__(
        self,
        client: FeishuClient,
        chat_id: str,
        reply_to: str | None,
        reply_in_thread: bool,
    ) -> None:
        self._client = client
        self._chat_id = chat_id
        self._reply_to = reply_to
        self._reply_in_thread = reply_in_thread
        self._text = ""
        self._pushed = ""
        self._card_id: str | None = None
        self._sequence = 0  # 已用的最大序号；每次卡片操作前递增
        self._last_edit = 0.0
        self._failed = False
        self._status = ""
        self._opened_at = 0.0

    def _render(self) -> str:
        """卡片不接受本地图片路径（飞书要求 image_key），推送前先剔除媒体 Markdown。"""
        if self._text.strip():
            return strip_local_media_markdown(self._text)
        return f"⏳ {self._status}" if self._status else ""

    def set_status(self, text: str) -> None:
        """正文还没开始输出时，用卡片显示一行进度（当前动作、第几步、已用时）。"""
        if self._failed or not str(text or "").strip() or self._text.strip():
            return
        self._status = str(text).strip()
        content = self._render()
        now = time.monotonic()
        if self._card_id is not None and now - self._last_edit < STREAM_EDIT_INTERVAL:
            return
        self._push(content, now)

    def feed(self, delta: str) -> None:
        """收到一段增量文本：必要时创建卡片，并按节流更新内容。"""
        if self._failed:
            return
        self._text += delta
        if not self._text.strip() or len(self._text) > CARD_TEXT_LIMIT:
            # 超长内容交给普通发送分片，避免卡片体积超限
            return
        content = self._render()
        now = time.monotonic()
        if self._card_id is not None and now - self._last_edit < STREAM_EDIT_INTERVAL:
            return
        self._push(content, now)

    def _refresh_stream_mode(self) -> bool:
        """临近飞书 10 分钟自动关闭时限时重开流式模式，沿用同一张卡片。

        飞书按「上次开启」计时；流式模式还开着时直接再设 true 不会续期，
        所以先关再开（仍关闭时关的操作可能报错，不影响随后重开）。
        """
        if time.monotonic() - self._opened_at < STREAM_REOPEN_INTERVAL:
            return True
        self._sequence += 1
        self._client.close_stream_card(self._card_id, self._sequence)
        self._sequence += 1
        if not self._client.reopen_stream_card(self._card_id, self._sequence):
            return False
        self._opened_at = time.monotonic()
        return True

    def _push(self, content: str, now: float) -> bool:
        if self._card_id is None:
            card_id = self._client.create_stream_card(
                self._chat_id, self._reply_to, self._reply_in_thread
            )
            if not card_id:
                self._failed = True
                return False
            self._card_id = card_id
            self._opened_at = now
        elif not self._refresh_stream_mode():
            self._failed = True
            return False
        self._sequence += 1
        if self._client.update_stream_card(self._card_id, content, self._sequence):
            self._last_edit = now
            self._pushed = content
            return True
        else:
            self._failed = True
            return False

    def finish(self, text: str | None = None) -> bool:
        """把卡片定稿为最终答复并关闭流式模式；返回是否已展示答复。

        ``text`` 是最终展示文本，空串也是有效结果（例如答复只有本地媒体，
        媒体已单独发送），必须用它覆盖流式过程中推送过的半截 Markdown；
        仅当调用方完全不传（``None``）时才回退到累积的流式内容。
        """
        if self._card_id is None or self._failed:
            return False
        final = self._render().strip() if text is None else text.strip()
        if len(final) > CARD_TEXT_LIMIT:
            self._sequence += 1
            self._client.close_stream_card(self._card_id, self._sequence)
            return False
        ok = True
        if final != self._pushed:
            if not self._refresh_stream_mode():
                return False
            self._sequence += 1
            ok = self._client.update_stream_card(
                self._card_id, final, self._sequence
            )
            if ok:
                self._pushed = final
        self._sequence += 1
        closed = self._client.close_stream_card(self._card_id, self._sequence)
        if ok and closed:
            log(
                f"流式卡片完成 card={self._card_id} chat={self._chat_id} "
                f"长度={len(self._pushed)}"
            )
        return ok and closed

    def finish_with_note(self, note: str) -> bool:
        """保留已输出内容，在末尾追加一行说明后定稿（tail 异常/中断时用）。"""
        current = self._render().strip()
        return self.finish(f"{current}\n\n{note}".strip() if note else current)


@dataclass
class _TurnCtx:
    """一次问答的投递上下文。

    工作线程和 tail 线程都通过它把结果送回同一个聊天、同一个话题、同一张卡片，
    收尾（表情、本轮授权）也只做一次。
    """

    chat_key: str
    chat_id: str
    reply_to: str | None
    reply_in_thread: bool
    message_id: str
    reaction_id: str | None
    stream: _StreamCard | None
    started: float


class _TaskGone(RuntimeError):
    """服务端已没有这个任务（通常意味着进程重启过）。"""


# tail 连续失败多少次后放弃；放弃后不再轮询，服务端会在无人领取时兜底推送结果
MAX_PUMP_FAILURES = 30


def _task_result(record: dict[str, Any], session_id: str) -> dict[str, Any]:
    return {
        "text": record.get("text") or "",
        "stopped_reason": record.get("stopped_reason"),
        "error": record.get("error"),
        "session_id": record.get("session_id") or session_id,
    }


class _TaskPump:
    """异步任务的事件泵：事件处理只有这一份实现。

    ``run()`` 带预算时供渠道工作线程内联使用，预算耗尽返回 ``None``；之后由
    ``_tail_task`` 在独立线程里不带预算地继续调用，直到 ``done``。任务的流式输出
    和结果投递因此不再和「处理这条消息的工作线程」绑定：到点既不会切断正在输出的
    内容，也不会让同一聊天的后续消息一直排队。
    """

    def __init__(
        self,
        call: Any,
        *,
        task_id: str,
        session_id: str,
        on_delta: Any,
        submitted: float | None = None,
        on_progress: Any = None,
    ) -> None:
        self._call = call
        self.task_id = task_id
        self.session_id = session_id
        self._on_delta = on_delta
        self._on_progress = on_progress
        self._after = 0
        self._submitted = time.monotonic() if submitted is None else submitted

    def run(
        self, *, budget_s: float | None = None, queue_budget_s: float | None = None
    ) -> dict[str, Any] | None:
        """泵事件直到 ``done`` 或预算耗尽；``budget_s=None`` 表示不设上限（tail）。"""
        failures = 0
        run_started: float | None = None
        while True:
            now = time.monotonic()
            left = self._remaining(now, run_started, budget_s, queue_budget_s)
            if left is not None and left <= 0:
                return None
            wait = 25.0 if left is None else min(25.0, max(1.0, left))
            status, data = self._call(
                "GET",
                f"/tasks/{self.task_id}/events?after={self._after}&wait={wait:.0f}",
                timeout=wait + 15,
            )
            if status != 200:
                failures += 1
                if status == 404 and failures > 3:
                    raise _TaskGone("任务已不存在（服务可能重启过）")
                # 退避上限要小于服务端的 UNCLAIMED_AFTER_S（30s）减去一次长轮询（25s），
                # 否则任务恰好在这段空档结束会被判定为「没人领取」，推送和 tail 各发一次。
                pause = min(4.0, 1.0 * failures)
                if budget_s is None:
                    if failures > MAX_PUMP_FAILURES:
                        raise RuntimeError(
                            f"任务事件轮询失败（HTTP {status}），已重试 {failures} 次"
                        )
                else:
                    # 内联阶段不拿工作线程死磕网络故障：预算用完就交接/放手
                    left = self._remaining(
                        time.monotonic(), run_started, budget_s, queue_budget_s
                    )
                    if left is not None and left <= 0:
                        return None
                    pause = min(pause, max(0.0, left or 0.0))
                # 服务端重启或短暂不可达：退避重试；结果最终会由服务端主动推送
                time.sleep(pause)
                continue
            failures = 0
            # 兼容旧服务端（没有 queued 阶段）：任务元数据已经是 running 就按已开始计时
            if run_started is None and (data.get("task") or {}).get("state") == "running":
                run_started = time.monotonic()
            for event in data.get("events") or []:
                kind = event.get("type")
                if kind == "status" and event.get("state") == "running" and run_started is None:
                    # 回合真正开始执行：从这里起计算内联预算，排队时间不计入
                    run_started = time.monotonic()
                elif kind == "delta" and self._on_delta is not None:
                    text = event.get("text")
                    if isinstance(text, str) and text:
                        self._on_delta(text)
                elif kind == "progress" and self._on_progress is not None:
                    text = event.get("text")
                    if not isinstance(text, str) or not text:
                        step = event.get("steps") or 0
                        tool = event.get("current_tool") or ""
                        activity = event.get("activity") or (
                            "使用工具中…" if tool else "思考中…"
                        )
                        elapsed = event.get("elapsed_s") or 0
                        text = f"第 {step} 步 · {activity}"
                        if tool:
                            text += f"（{tool}）"
                        text += f" · 已用 {elapsed:g}s"
                    try:
                        self._on_progress(text)
                    except Exception:  # noqa: BLE001 - 进度展示失败不影响任务
                        pass
                elif kind == "done":
                    log(
                        f"任务完成 {self.task_id} 耗时={time.monotonic() - self._submitted:.1f}s "
                        f"state={event.get('state')}"
                    )
                    # ack 告知服务端结果已领取，避免 30s 后补投重复推送；
                    # 回复随后落发件箱，渠道崩溃时 inbox 重放 + 幂等键可恢复。
                    try:
                        self._call("POST", f"/tasks/{self.task_id}/ack", {})
                    except Exception:  # noqa: BLE001 - ack 失败只会导致补投，不丢结果
                        pass
                    return _task_result(event, self.session_id)
            self._after = int(data.get("next") or self._after)

    def _remaining(
        self,
        now: float,
        run_started: float | None,
        budget_s: float | None,
        queue_budget_s: float | None,
    ) -> float | None:
        """剩余内联预算；``None`` 表示 tail 阶段不设上限。"""
        if budget_s is None:
            return None
        if run_started is not None:
            return budget_s - (now - run_started)
        # 排队等锁的时间不计入内联预算
        queue_limit = queue_budget_s if queue_budget_s is not None else budget_s
        return queue_limit - (now - self._submitted)


class Gateway:
    def __init__(self, settings: Settings, store: Store) -> None:
        self._settings = settings
        self._store = store
        self._client = FeishuClient(settings)
        # 按 chat_id 分片的队列：不同聊天并行处理（服务端会话间本就并发），同一聊天
        # 永远落到同一分片、严格串行——确认状态（_pending / _auto_approve）按 chat_id
        # 记录，同一聊天并行两个回合会互相覆盖
        shards = max(1, int(getattr(settings, "workers", 1) or 1))
        self.queues: list[queue.Queue[dict[str, Any]]] = [
            queue.Queue(maxsize=max(1, 1000 // shards)) for _ in range(shards)
        ]
        # 兼容旧引用：第一个分片
        self.queue = self.queues[0]
        # chat_id -> (token, 过期时间, 发起人的 open_id)
        self._pending: dict[str, tuple[str, float, str]] = {}
        # 本轮问答内已选择“不再重复确认”的 chat_id，回合结束即清除
        # (chat_id, 发起人 open_id)：自动放行绑定发起人，群里其他人不共享
        self._auto_approve: set[tuple[str, str]] = set()
        # chat_id -> 当前回合的回复目标（消息 id, 是否在话题内）。
        # 确认提示不是由回合线程直接发送的，需要靠它回到用户发起对话的那个话题。
        self._turn_targets: dict[str, tuple[str | None, bool]] = {}
        self._pending_lock = threading.Lock()
        self.auth_token = _auth_token()
        # chat_key -> 最近一次发给 MarkBot 的请求（/retry 用）；仅内存
        self._last_prompts: dict[str, str] = {}
        # 服务端是否支持异步任务接口；第一次 404 后回退同步 /chat
        self._tasks_supported = True
        # task_id -> tail 线程：同一任务只允许一个事件泵（防重复交接叠出多个长轮询）
        self._tails: dict[str, threading.Thread] = {}
        self._tails_lock = threading.Lock()
        # 当前工作线程正在处理的收件箱条目（提交任务后记下 task_id，重启时不重复提交）
        self._local = threading.local()
        self._outbox_wake = threading.Event()
        self._queued_inbox: set[str] = set()
        self._queued_lock = threading.Lock()
        self._allow_warned = False
        if not settings.allow_from:
            log("警告：[channels.feishu].allow_from 未配置，普通消息暂不限制发送者，"
                "但授权确认将被拒绝；请尽快填入 open_id 白名单")

    @property
    def confirm_hook(self) -> str:
        # 监听 0.0.0.0 时客户端要用回环地址才能连上自己
        host = self._settings.host
        if host in ("", "0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{self._settings.port}/confirm-request"

    @property
    def notify_hook(self) -> str:
        """后台流程（如定时任务）主动发消息的本地回调地址。"""
        host = self._settings.host
        if host in ("", "0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{self._settings.port}/notify"

    def request_confirmation(self, payload: dict[str, Any]) -> bool:
        """服务端要求用户在聊天里确认时调用：发消息并登记 token。

        确认是授权动作：allow_from 为空、或发起人不在白名单内时一律拒绝，
        也不走“本轮不再确认”的自动放行。
        """
        chat_id = str(payload.get("chat_id") or "")
        token = str(payload.get("token") or "")
        if not chat_id or not token:
            return False
        user_id = str(payload.get("user_id") or "")
        if not is_allowed(self._settings.allow_from, user_id):
            log(f"拒绝确认请求：发起人不在 allow_from chat={chat_id} user={user_id or '-'}")
            return False
        now = time.monotonic()
        with self._pending_lock:
            auto = (chat_id, user_id) in self._auto_approve
            if not auto:
                for key, (_, expire_at, _user) in list(self._pending.items()):
                    if expire_at < now:
                        self._pending.pop(key, None)
                self._pending[chat_id] = (token, now + CONFIRM_TTL_S, user_id)
        if auto:
            log(f"本轮已选择不再确认，自动放行 chat={chat_id} token={token[:8]}")
            self._send_confirm(token, True)
            return True
        log(f"请求用户确认 chat={chat_id} token={token[:8]}")
        reply_to, reply_in_thread = self._turn_target(chat_id)
        self._reply(
            chat_id,
            f"【需要授权】{payload.get('title') or '执行命令'}\n"
            f"{payload.get('message') or ''}\n\n"
            f"回复 1 允许，回复 2 拒绝，回复 3 本轮不再确认"
            f"（{int(CONFIRM_TTL_S // 60)} 分钟内有效）",
            reply_to=reply_to,
            reply_in_thread=reply_in_thread,
            durable=False,
        )
        return True

    def intercept_confirmation(self, data: dict[str, Any]) -> bool:
        """识别“1/2”这类确认回复并在收事件线程里直接处理，避免阻塞工作线程。

        必须同时满足：sender 在 allow_from 内（为空即拒绝）、sender 与发起人
        一致、同一 message_id 只处理一次。不满足时吞掉该确认词（不进普通
        消息流程），且不清除 pending，发起人仍可正常回复。
        """
        header = data.get("header") or {}
        if str(header.get("event_type") or "") != "im.message.receive_v1":
            return False
        event = data.get("event") or {}
        message = event.get("message") or {}
        if (event.get("sender") or {}).get("sender_type") == "app":
            return False
        if str(message.get("message_type") or "") != "text":
            return False
        chat_id = str(message.get("chat_id") or "")
        with self._pending_lock:
            entry = self._pending.get(chat_id)
        if not entry:
            return False
        try:
            payload = json.loads(message.get("content") or "{}")
        except ValueError:
            return False
        mentions = message.get("mentions") or []
        text = _strip_mention_keys(str(payload.get("text") or ""), mentions).lower()
        approve_all = text in _ALL_WORDS
        approved = approve_all or text in _YES_WORDS
        if not approved and text not in _NO_WORDS:
            return False
        token, expire_at, user_id = entry
        sender_ids = (event.get("sender") or {}).get("sender_id") or {}
        sender = str(sender_ids.get("open_id") or "")
        message_id = str(message.get("message_id") or "")
        if message_id and not self._store.first_seen(f"msg:{message_id}"):
            log(f"忽略重复确认消息 {message_id}")
            return True
        if not user_id or sender != user_id or not is_allowed(
            self._settings.allow_from, sender, str(sender_ids.get("user_id") or "")
        ):
            log(
                f"拒绝确认回复：sender 与发起人不一致或不在 allow_from "
                f"chat={chat_id} sender={sender or '-'}"
            )
            return True
        with self._pending_lock:
            self._pending.pop(chat_id, None)
        reply_to, reply_in_thread = self._turn_target(chat_id)
        if time.monotonic() > expire_at:
            self._reply(
                chat_id,
                "确认已过期，请重新发起请求。",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                durable=False,
            )
            return True
        if approve_all:
            with self._pending_lock:
                self._auto_approve.add((chat_id, user_id))
        self._send_confirm(token, approved)
        if approve_all:
            self._reply(
                chat_id,
                "已允许，本轮后续操作不再询问。",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                durable=False,
            )
        else:
            self._reply(
                chat_id,
                "已允许，继续执行…" if approved else "已拒绝执行。",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                durable=False,
            )
        return True

    _CONTROL_WORDS = frozenset(_CORE_COMMAND_ALIASES)

    def intercept_control(self, data: dict[str, Any]) -> bool:
        """/stop、/status、/btw 在收事件线程里识别并另起线程处理，不排在正在等待任务的工作线程后面。"""
        header = data.get("header") or {}
        if str(header.get("event_type") or "") != "im.message.receive_v1":
            return False
        event = data.get("event") or {}
        message = event.get("message") or {}
        sender = event.get("sender") or {}
        if sender.get("sender_type") in ("app", "bot"):
            return False
        if str(message.get("message_type") or "") != "text":
            return False
        try:
            payload = json.loads(message.get("content") or "{}")
        except ValueError:
            return False
        mentions = message.get("mentions") or []
        text = _strip_mention_keys(str(payload.get("text") or ""), mentions).strip()
        if _parse_core_command(text) is None:
            return False
        sender_ids = sender.get("sender_id") or {}
        if not self._is_allowed(
            str(sender_ids.get("open_id") or ""), str(sender_ids.get("user_id") or "")
        ):
            return False
        message_id = str(message.get("message_id") or "")
        if message_id and not self._store.first_seen(f"msg:{message_id}"):
            return True
        chat_id = str(message.get("chat_id") or "")
        chat_type = str(message.get("chat_type") or "")
        chat_key = self._chat_key(chat_id, chat_type, message)
        reply_to, reply_in_thread = self._reply_target(message_id, chat_type, message)
        log(f"控制命令 {text} chat={chat_id}")
        threading.Thread(
            target=self._handle_command,
            args=(chat_key, chat_id, text, reply_to, reply_in_thread),
            daemon=True,
            name="feishu-control",
        ).start()
        return True

    def _remember_turn_target(
        self, chat_id: str, reply_to: str | None, reply_in_thread: bool
    ) -> None:
        """记录本回合的回复目标，供确认提示回到同一话题。"""
        with self._pending_lock:
            if reply_to:
                self._turn_targets[chat_id] = (reply_to, reply_in_thread)
            else:
                self._turn_targets.pop(chat_id, None)

    def _turn_target(self, chat_id: str) -> tuple[str | None, bool]:
        with self._pending_lock:
            return self._turn_targets.get(chat_id, (None, False))

    def _clear_auto_approve(self, chat_id: str) -> None:
        with self._pending_lock:
            self._auto_approve = {item for item in self._auto_approve if item[0] != chat_id}

    def _send_confirm(self, token: str, approved: bool) -> None:
        url = self._settings.markbot_url.rstrip("/") + "/confirm"
        body = json.dumps({"token": token, "approved": approved}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", AUTH_HEADER: self.auth_token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                read_limited(response, MAX_MARKBOT_BYTES)
            log(f"确认结果已提交 token={token[:8]} approved={approved}")
        except Exception as exc:  # noqa: BLE001 - 失败只记录，不能影响收消息
            log(f"提交确认结果失败 token={token[:8]}: {type(exc).__name__}: {exc}")

    def enqueue(self, data: dict[str, Any]) -> bool:
        header = data.get("header") or {}
        event_id = str(header.get("event_id") or "")
        event_type = str(header.get("event_type") or "")
        log(f"接收到事件 event_type={event_type or '-'} event_id={event_id or '-'}")
        key = _inbox_key(data) or fallback_inbox_key(data)
        status = enqueue_inbox(
            store=self._store,
            queues=self.queues,
            shard=self._shard_of(data),
            key=key,
            item=data,
            queued=self._queued_inbox,
            queued_lock=self._queued_lock,
        )
        if status == "deferred":
            # 队列满：保持 received，由 outbox_worker 周期重试入队，不丢事件；
            # 对飞书仍返回已接收，避免其重试风暴（本地已落库）
            log(f"队列已满，事件保持 received 等待重试 {key}")
            return True
        if status == "duplicate":
            log(f"忽略重复事件 {key}")
            return False
        log(f"事件已入队 event_id={event_id or '-'} key={key}")
        return True

    def _shard_of(self, data: dict[str, Any]) -> int:
        """同一 chat_id 总是映射到同一分片（crc32 稳定，不受 PYTHONHASHSEED 影响）。"""
        if len(self.queues) == 1:
            return 0
        message = (data.get("event") or {}).get("message") or {}
        key = str(message.get("chat_id") or "")
        if not key:
            key = str((data.get("header") or {}).get("event_id") or "")
        return zlib.crc32(key.encode("utf-8")) % len(self.queues)

    def queue_size(self) -> int:
        return sum(q.qsize() for q in self.queues)

    def worker(self, index: int = 0) -> None:
        source = self.queues[index % len(self.queues)]
        while True:
            data = source.get()
            key = str(data.get("_inbox") or "")
            self._local.inbox_key = key
            self._local.handed_off = False
            try:
                # 原子领取：retry_received 可能把仍在 processing 窗口里的同一条目
                # 再塞一次队列，只有领取成功的那份才能进入 process，避免重复回复。
                if key and not self._store.inbox_claim(key):
                    log(f"跳过重复收件箱条目 {key}")
                    continue
                try:
                    self.process(data)
                    if key:
                        handed = bool(getattr(self._local, "handed_off", False))
                        self._store.inbox_mark(key, "handed_off" if handed else "done")
                except Exception as exc:  # noqa: BLE001 - 单个事件失败不退出
                    header = data.get("header") or {}
                    message = (data.get("event") or {}).get("message") or {}
                    log(
                        f"处理事件失败 event_id={header.get('event_id') or '-'} "
                        f"chat={message.get('chat_id') or '-'}:\n{traceback.format_exc()}"
                    )
                    if key:
                        self._store.inbox_mark(key, "failed", f"{type(exc).__name__}: {exc}"[:300])
            finally:
                # 在整个处理期间保留 queued 占位，防止 outbox 重试线程误判为滞留项
                if key:
                    with self._queued_lock:
                        self._queued_inbox.discard(key)
                self._local.inbox_key = ""
                self._local.handed_off = False
                source.task_done()

    # ------------------------------------------------------------ 收件箱恢复
    def recover_inbox(self, *, max_attempts: int = 2) -> dict[str, int]:
        """启动时处理上次没处理完的事件（ADR 0011）；队列满保持 received 重试。"""
        counts = {"replayed": 0, "handed_off": 0, "abandoned": 0}
        for row in self._store.inbox_pending():
            key = row["key"]
            try:
                data = json.loads(row["payload"])
            except ValueError:
                self._store.inbox_mark(key, "failed", "payload 不可解析")
                continue
            message = (data.get("event") or {}).get("message") or {}
            chat_id = str(message.get("chat_id") or "")
            if row.get("task_id"):
                self._store.inbox_mark(key, "handed_off")
                counts["handed_off"] += 1
                log(f"收件箱恢复：{key} 已提交为任务 {row['task_id']}，等待服务端推送结果")
                continue
            if row["attempts"] >= max_attempts:
                self._store.inbox_mark(key, "failed", "多次处理中断，已放弃")
                counts["abandoned"] += 1
                if chat_id:
                    # 用户正在等回复的消息丢失提示：urgent 穿透免打扰
                    self.notify(chat_id, "⚠️ 渠道重启，有一条消息没处理完，请重新发送。", priority="urgent")
                continue
            data["_inbox"] = key
            data["_replay"] = True
            if row.get("state") != "received":
                # 上次崩溃停在 processing：退回 received，交由工作线程原子 claim
                self._store.inbox_mark(key, "received", "中断后恢复重放")
            with self._queued_lock:
                self._queued_inbox.add(key)
            try:
                self.queues[self._shard_of(data)].put_nowait(data)
            except queue.Full:
                with self._queued_lock:
                    self._queued_inbox.discard(key)
                if row.get("state") != "received":
                    self._store.inbox_mark(key, "received", "queue full, retrying")
                counts["deferred"] = counts.get("deferred", 0) + 1
                continue
            counts["replayed"] += 1
        if any(counts.values()):
            log(f"收件箱恢复完成 {counts}")
        return counts

    # ------------------------------------------------------------ 发件箱
    def _media_roots(self, session_id: str | None = None):
        return media_roots_for(self._settings, markbot_home(), session_id=session_id)

    def _send(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        progress: int = 0,
        on_progress=None,
        session_id: str | None = None,
    ) -> tuple[bool, str]:
        media = _extract_local_media(text, self._media_roots(session_id))
        try:
            ok = call_send_answer(
                self._client.send_answer,
                chat_id,
                text,
                media=media or None,
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                progress=progress,
                on_progress=on_progress,
                session_id=session_id or None,
            )
            return bool(ok), ""
        except Exception as exc:  # noqa: BLE001 - 由发件箱重试
            return False, f"{type(exc).__name__}: {exc}"

    def outbox_worker(self, interval_s: float = 5.0) -> None:
        """后台重试：队列满滞留的 received 入队 + 发件箱退避重试（最多 8 次）。"""
        while True:
            self._outbox_wake.wait(interval_s)
            self._outbox_wake.clear()
            try:
                retry_received(
                    store=self._store,
                    queues=self.queues,
                    shard_of=self._shard_of,
                    queued=self._queued_inbox,
                    queued_lock=self._queued_lock,
                )
                for item in self._store.outbox_due():
                    ok, error = self._send(
                        item["chat_id"],
                        item["text"],
                        reply_to=item.get("reply_to"),
                        reply_in_thread=bool(item.get("reply_in_thread")),
                        progress=int(item.get("progress") or 0),
                        on_progress=lambda n, item_id=item["id"]: self._store.outbox_progress(item_id, n),
                        session_id=item.get("session_id"),
                    )
                    state = self._store.outbox_result(item["id"], ok, error=error)
                    log(
                        f"发件箱重试 id={item['id']} chat={item['chat_id']} "
                        f"第 {item['attempts'] + 1} 次 -> {state}"
                    )
            except Exception:  # noqa: BLE001 - 后台线程不能退出
                log(f"发件箱处理异常:\n{traceback.format_exc()}")

    # ---------------------------------------------------------------- 处理
    def process(self, data: dict[str, Any]) -> None:
        header = data.get("header") or {}
        event_type = str(header.get("event_type") or "")
        if event_type != "im.message.receive_v1":
            log(f"忽略非消息事件 event_type={event_type or '-'}")
            return
        event = data.get("event") or {}
        message = event.get("message") or {}
        sender = event.get("sender") or {}
        if sender.get("sender_type") in ("app", "bot"):
            log("忽略机器人自己发送的消息")
            return

        chat_id = str(message.get("chat_id") or "")
        chat_type = str(message.get("chat_type") or "")
        message_type = str(message.get("message_type") or "")
        message_id = str(message.get("message_id") or "")
        sender_ids = sender.get("sender_id") or {}
        sender_id = str(sender_ids.get("open_id") or "")
        if not chat_id or not sender_id:
            log("事件缺少 chat_id/sender_id，跳过")
            return
        if message_id and not self._store.first_seen(f"msg:{message_id}") and not data.get("_replay"):
            log(f"忽略重复消息 {message_id}")
            return

        log(
            f"处理消息 chat={chat_id} chat_type={chat_type or '-'} "
            f"message_type={message_type or '-'} sender={sender_id}"
        )

        if not self._is_allowed(sender_id, str(sender_ids.get("user_id") or "")):
            if chat_type == "p2p" and self._store.first_seen(
                f"allow-guidance:{sender_id}"
            ):
                self._reply(
                    chat_id,
                    f"未授权：你的 open_id 是 {sender_id}，"
                    "请把该 id 加入 [channels.feishu].allow_from 后重启渠道。",
                    durable=False,
                )
            log(f"发送者不在 allow_from，忽略 chat={chat_id} sender={sender_id}")
            return

        mentions = [item for item in (message.get("mentions") or []) if isinstance(item, dict)]
        content_json = self._parse_content(message.get("content"))
        bot_open_id = self._client.bot_open_id() if chat_type in ("group", "topic") else ""
        if chat_type in ("group", "topic") and self._settings.group_policy == "mention":
            if not _is_bot_mentioned(
                str(message.get("content") or ""), mentions, bot_open_id
            ):
                log(f"群聊消息未 @机器人，跳过 chat={chat_id}")
                return

        content, media = self._collect_content(
            message_type, content_json, message_id, mentions, bot_open_id
        )
        parent_id = str(message.get("parent_id") or "")
        if parent_id:
            reply_context = self._client.message_text(parent_id)
            if reply_context:
                content = f"{reply_context}\n{content}" if content else reply_context
        if not content and not media:
            log(f"消息内容为空，跳过 chat={chat_id}")
            return

        chat_key = self._chat_key(chat_id, chat_type, message)
        reply_to, reply_in_thread = self._reply_target(message_id, chat_type, message)

        if content.strip() in ("/retry", "重试"):
            previous = self._last_prompts.get(chat_key)
            if not previous:
                self._reply(chat_id, "没有可以重试的请求。", reply_to=reply_to,
                            reply_in_thread=reply_in_thread)
                return
            log(f"重试上一条请求 chat={chat_id}")
            content = previous
        elif self._handle_command(chat_key, chat_id, content, reply_to, reply_in_thread):
            return
        self._last_prompts[chat_key] = content

        # 记录本回合回复目标：确认提示由服务端回调触发，必须回到同一个话题
        self._remember_turn_target(chat_id, reply_to, reply_in_thread)

        log(f"收到消息 chat={chat_id} 长度={len(content)} 内容={_preview(content)}")
        reaction_id = self._client.add_reaction(message_id, self._settings.react_emoji)
        stream = (
            _StreamCard(self._client, chat_id, reply_to, reply_in_thread)
            if self._settings.streaming
            else None
        )
        ctx = _TurnCtx(
            chat_key=chat_key,
            chat_id=chat_id,
            reply_to=reply_to,
            reply_in_thread=reply_in_thread,
            message_id=message_id,
            reaction_id=reaction_id,
            stream=stream,
            started=time.monotonic(),
        )
        handed_off = False
        try:
            result = self._ask_markbot(
                content,
                self._store.get_session(chat_key),
                chat_key=chat_key,
                chat_id=chat_id,
                sender_id=sender_id,
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                on_delta=stream.feed if stream is not None else None,
                on_progress=getattr(stream, "set_status", None) if stream is not None else None,
            )
            pump = result.get("handoff")
            if pump is not None:
                # 到点还没结束：把事件泵交给 tail，工作线程立刻回去处理下一条消息。
                # 卡片继续流式更新，结果由 tail 定稿并投递，不再走 detach + 推送。
                # 先起线程再标记交接：即使 tail 立刻完成，也只会由它收尾一次。
                self._start_tail(pump, ctx)
                handed_off = True
                self._local.handed_off = True
                return
        except Exception as exc:  # noqa: BLE001 - 失败要落日志并告知用户，不能静默
            elapsed = time.monotonic() - ctx.started
            log(
                f"处理失败 chat={chat_id} 耗时={elapsed:.1f}s "
                f"错误={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            )
            failure = _failure_text(exc, elapsed)
            if not (stream is not None and stream.finish(failure)):
                self._reply(
                    chat_id,
                    failure,
                    reply_to=reply_to,
                    reply_in_thread=reply_in_thread,
                )
            return
        finally:
            # 交接给 tail 时由 tail 在任务真正结束时收尾，工作线程不提前摘表情
            if not handed_off:
                self._finish_turn(ctx)
        self._deliver_turn(result, ctx)

    def _finish_turn(self, ctx: _TurnCtx) -> None:
        """回合收尾：清“本轮不再确认”、换表情。交接给 tail 时由 tail 在结束时调用。"""
        self._clear_auto_approve(ctx.chat_id)
        if ctx.reaction_id:
            self._client.remove_reaction(ctx.message_id, ctx.reaction_id)
        if self._settings.done_emoji:
            self._client.add_reaction(ctx.message_id, self._settings.done_emoji)

    def _deliver_turn(self, result: dict[str, Any], ctx: _TurnCtx) -> None:
        """把任务结果送回聊天：会话映射、错误拼接、媒体提取、卡片定稿。

        工作线程和 tail 线程共用这一份实现，保证两条路径的投递行为完全一致。
        """
        elapsed = time.monotonic() - ctx.started
        result_session = str(result.get("session_id") or "")
        if result_session:
            self._store.set_session(ctx.chat_key, result_session)
            log(f"更新会话映射 {ctx.chat_key} -> {result_session}")
        answer = str(result.get("text") or "").strip()
        error = result.get("error")
        if not answer:
            reason = str(result.get("stopped_reason") or "")
            if reason == "completed":
                reason = ""  # 正常结束却无正文时不要显示「处理失败：completed」
            answer = f"处理失败：{error or reason or '未返回内容'}"
        elif error:
            answer += f"\n\n[错误] {error}"
        log(
            f"MarkBot 返回 chat={ctx.chat_id} 耗时={elapsed:.2f}s "
            f"长度={len(answer)} 错误={error or '无'} 内容={_preview(answer)}"
        )
        session_id = result_session or self._store.get_session(ctx.chat_key) or None
        roots = self._media_roots(session_id)
        media = filter_outbound_media(
            [str(item) for item in (result.get("media") or []) if str(item).strip()],
            roots,
        )
        for path in _extract_local_media(answer, roots):
            if path not in media:
                media.append(path)
        # 无论卡片是否定稿成功、最终走卡片还是纯文本回退，都先去掉本地媒体
        # Markdown：它们已作为媒体单独发送，留在文本里只会显示原始路径并触发
        # 渠道内容错误。未通过白名单的本地引用同样不暴露绝对路径。
        display_text = strip_local_media_markdown(answer)
        if display_text != answer:
            log(f"回复已剔除本地媒体 Markdown chat={ctx.chat_id}")
        try:
            streamed = ctx.stream is not None and ctx.stream.finish(display_text)
        except Exception as exc:  # noqa: BLE001 - 卡片定稿失败不能吞掉答复
            log(f"卡片定稿失败 chat={ctx.chat_id}: {type(exc).__name__}: {exc}")
            streamed = False
        self._reply(
            ctx.chat_id,
            "" if streamed else display_text,
            reply_to=ctx.reply_to,
            reply_in_thread=ctx.reply_in_thread,
            media=media,
            session_id=session_id or None,
        )

    def _is_allowed(self, open_id: str, user_id: str) -> bool:
        """普通消息/控制命令的发送者校验。

        allow_from 为空时暂不限制（兼容旧配置）但明确警告；授权确认不走
        这里，见 request_confirmation / intercept_confirmation 的严格校验。
        """
        allowed = self._settings.allow_from
        if not allowed:
            if not self._allow_warned:
                self._allow_warned = True
                log("警告：allow_from 为空，普通消息不限制发送者；"
                    "请在 [channels.feishu].allow_from 填入 open_id 白名单")
            return True
        return is_allowed(allowed, open_id, user_id)

    @staticmethod
    def _parse_content(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, str) or not raw:
            return {}
        try:
            payload = json.loads(raw)
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _collect_content(
        self,
        msg_type: str,
        content_json: dict[str, Any],
        message_id: str,
        mentions: list[dict[str, Any]],
        bot_open_id: str,
    ) -> tuple[str, list[str]]:
        parts: list[str] = []
        media: list[str] = []

        if msg_type == "text":
            text = str(content_json.get("text") or "")
            text = _strip_leading_bot_mention(text, mentions, bot_open_id)
            text = _resolve_mentions(text, mentions)
            if text.strip():
                parts.append(text.strip())
        elif msg_type == "post":
            text, image_keys = _extract_post_content(content_json)
            if text:
                parts.append(text)
            for image_key in image_keys:
                path, note = self._download_media("image", {"image_key": image_key}, message_id)
                if path:
                    media.append(path)
                parts.append(note)
            files, folders = _extract_post_attachments(content_json)
            for folder in folders:
                parts.append(f"[folder: {folder} — 文件夹无法下载，请让用户压缩后发送]")
            for entry in files:
                path, note = self._download_media("file", entry, message_id)
                if path:
                    media.append(path)
                parts.append(note)
        elif msg_type in ("image", "audio", "file", "media"):
            path, note = self._download_media(msg_type, content_json, message_id)
            if path:
                media.append(path)
            parts.append(note)
        elif msg_type in (
            "share_chat",
            "share_user",
            "interactive",
            "share_calendar_event",
            "system",
            "merge_forward",
        ):
            text = _extract_share_card_content(content_json, msg_type)
            if text:
                parts.append(text)
        else:
            parts.append(MSG_TYPE_MAP.get(msg_type, f"[{msg_type}]"))

        return "\n".join(part for part in parts if part), media

    def _download_media(
        self, msg_type: str, content_json: dict[str, Any], message_id: str
    ) -> tuple[str | None, str]:
        if msg_type == "image":
            key = content_json.get("image_key")
            resource_type = "image"
            fallback = f"{str(key)[:16]}.jpg" if isinstance(key, str) and key else "image.jpg"
            supplied = None
        else:
            key = content_json.get("file_key")
            resource_type = "file"  # audio/media 下载时也统一用 file
            fallback = str(key)[:16] if isinstance(key, str) and key else msg_type
            supplied = content_json.get("file_name")
        if not isinstance(key, str) or not key:
            return None, f"[{msg_type}: missing file_key]"
        if not message_id:
            return None, f"[{msg_type}: missing message_id]"

        try:
            data, filename = self._client.download_resource(message_id, key, resource_type)
        except RuntimeError as exc:
            log(f"下载 {msg_type} 失败: {exc}")
            return None, f"[{msg_type}: download failed]"
        if not data:
            return None, f"[{msg_type}: download failed]"
        safe_name = _safe_filename(
            filename or (supplied if isinstance(supplied, str) else None), fallback
        )
        if msg_type == "audio" and not safe_name.lower().endswith((".opus", ".ogg", ".oga")):
            safe_name = f"{safe_name}.ogg"
        target = self._settings.media_dir / safe_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        prune_media_dir(self._settings.media_dir)
        log(f"已下载 {msg_type} -> {target} ({len(data)} 字节)")
        note = f"[{msg_type}: {target}]"
        if msg_type == "audio":
            transcript = self._transcribe_audio(target)
            if transcript:
                log(f"语音转写完成 {target.name}: {_preview(transcript, 80)}")
                note += f"\n[transcription: {transcript}]"
        return str(target), note

    def _transcribe_audio(self, path: Path) -> str:
        """调用 OpenAI 兼容的 /audio/transcriptions 接口；失败返回空串。"""
        settings = self._settings
        endpoint = _transcription_endpoint(settings)
        if not settings.transcribe_enabled or not endpoint:
            return ""
        try:
            size = path.stat().st_size
        except OSError:
            return ""
        limit = max(1, settings.transcribe_max_upload_mb) * 1024 * 1024
        if size > limit:
            log(
                f"语音文件超过转写上限 {settings.transcribe_max_upload_mb}MB，跳过: {path}"
            )
            return ""
        fields = {"model": settings.transcribe_model}
        if settings.transcribe_language:
            fields["language"] = settings.transcribe_language
        try:
            body, content_type = _multipart_body(fields, "file", path)
            request = urllib.request.Request(
                endpoint,
                data=body,
                headers={
                    "Authorization": f"Bearer {settings.transcribe_api_key}",
                    "Content-Type": content_type,
                },
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = read_limited(response, MAX_MARKBOT_BYTES).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read(65536).decode("utf-8", "replace")
            log(f"语音转写失败 HTTP {exc.code}: {_preview(detail, 200)}")
            return ""
        except (OSError, ValueError) as exc:
            log(f"语音转写失败: {exc}")
            return ""
        try:
            payload = json.loads(raw)
        except ValueError:
            log(f"语音转写响应不是合法 JSON: {_preview(raw, 200)}")
            return ""
        text = payload.get("text") if isinstance(payload, dict) else ""
        return text.strip() if isinstance(text, str) else ""

    def _chat_key(self, chat_id: str, chat_type: str, message: dict[str, Any]) -> str:
        """群内按话题隔离上下文；私聊固定为 chat_id。"""
        if chat_type in ("group", "topic") and self._settings.topic_isolation:
            thread_key = str(
                message.get("thread_id")
                or message.get("root_id")
                or message.get("message_id")
                or ""
            )
            if thread_key:
                return f"feishu:{chat_id}:{thread_key}"
        return f"feishu:{chat_id}"

    def _reply_target(
        self, message_id: str, chat_type: str, message: dict[str, Any]
    ) -> tuple[str | None, bool]:
        """返回（引用哪条消息, 是否在话题内回复）。"""
        if not message_id:
            return None, False
        # 话题群里的消息自带 thread_id：无论在哪个话题里交互，回复都留在该话题内
        if message.get("thread_id"):
            return message_id, True
        # 话题群（chat_type=topic）的消息即使事件里没带 thread_id，也按话题内回复处理
        if chat_type == "topic":
            return message_id, True
        if self._settings.reply_to_message:
            return message_id, chat_type in ("group", "topic")
        return None, False

    def _handle_command(
        self,
        chat_key: str,
        chat_id: str,
        text: str,
        reply_to: str | None,
        reply_in_thread: bool,
    ) -> bool:
        stripped = text.strip()
        if self._handle_core_command(chat_key, chat_id, stripped, reply_to, reply_in_thread):
            return True
        if stripped in ("/new", "新会话"):
            self._store.clear_session(chat_key)
            log(f"已清除会话映射 {chat_key}")
            self._reply(
                chat_id,
                "已开始新会话。",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True
        if stripped == "/session":
            session_id = self._store.get_session(chat_key)
            log(f"查询会话 {chat_key} -> {session_id or '无'}")
            self._reply(
                chat_id,
                session_id or "当前没有进行中的会话。",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True

        parts = stripped.split()
        if parts and parts[0].lower() in ("/allow", "/grants"):
            programs = parts[1:]
            if not programs or programs[0].lower() in ("list", "列表"):
                current = self._store.list_grants(chat_key)
                self._reply(
                    chat_id,
                    "本会话已授权命令: " + "、".join(current)
                    if current
                    else "本会话还没有授权任何命令。发送 /allow curl 允许执行 curl。",
                    reply_to=reply_to,
                    reply_in_thread=reply_in_thread,
                )
                return True
            added = self._store.add_grants(chat_key, programs)
            log(f"新增命令授权 {chat_key} -> {added}")
            current = self._store.list_grants(chat_key)
            self._reply(
                chat_id,
                f"已授权: {'、'.join(added) if added else '（原本已授权）'}\n"
                f"当前授权: {'、'.join(current)}",
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True
        if parts and parts[0].lower() == "/project":
            self._project_command(chat_key, chat_id, parts[1:], reply_to, reply_in_thread)
            return True
        if parts and parts[0].lower() == "/deny":
            programs = parts[1:]
            self._store.remove_grants(chat_key, programs or None)
            current = self._store.list_grants(chat_key)
            log(f"撤销命令授权 {chat_key} -> {programs or '全部'} 剩余={current}")
            self._reply(
                chat_id,
                "已撤销。" + ("当前授权: " + "、".join(current) if current else "本会话已无授权。"),
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True
        return False

    def _handle_core_command(
        self,
        chat_key: str,
        chat_id: str,
        text: str,
        reply_to: str | None,
        reply_in_thread: bool,
    ) -> bool:
        """把 /stop、/status、/btw 等核心命令转发给 MarkBot 的统一命令层。

        飞书只负责会话映射、回复目标与权限校验；命令语义在 ``markbot.server.commands``。
        """
        parsed = _parse_core_command(text)
        if parsed is None:
            return False
        name, args = parsed
        session_id = self._store.get_session(chat_key)
        needs_session = name in {"stop", "status", "btw"}
        if needs_session and not session_id and not chat_id:
            self._reply(
                chat_id, "当前没有进行中的会话。", reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True
        payload: dict[str, Any] = {"command": name, "args": args}
        if session_id:
            payload["session_id"] = session_id
        if chat_id:
            # 话题隔离下顶层消息各有独立 chat_key；本地没有映射时交给服务端
            # 按 chat_id 在活跃任务里定位（ADR 0021）。
            payload["chat_id"] = chat_id
        status, data = self._markbot_call("POST", "/commands", payload)
        if needs_session and not session_id and status in {0, 404}:
            # 服务端不可达或版本不支持按 chat_id 定位：保留原有本地提示。
            self._reply(
                chat_id, "当前没有进行中的会话。", reply_to=reply_to,
                reply_in_thread=reply_in_thread,
            )
            return True
        if status == 404 and name in {"stop", "status"}:
            # 旧服务端没有 /commands：保留原来的会话接口，升级期间不打断使用。
            return self._legacy_core_command(
                name, session_id or "", chat_id, reply_to, reply_in_thread
            )
        reply = str(data.get("text") or "") or f"命令执行失败（HTTP {status}）"
        if name == "help":
            reply = (
                f"{reply}\n\n飞书渠道命令：/new、/session、/allow、/deny、/project、/retry"
            )
        log(f"核心命令 {name} chat={chat_id} session={session_id or '-'} -> {status}")
        self._reply(chat_id, reply, reply_to=reply_to, reply_in_thread=reply_in_thread)
        return True

    def _legacy_core_command(
        self,
        name: str,
        session_id: str,
        chat_id: str,
        reply_to: str | None,
        reply_in_thread: bool,
    ) -> bool:
        if name == "stop":
            status, data = self._markbot_call("POST", f"/sessions/{session_id}/cancel", {})
            ok = status == 200 and bool(data.get("cancelled"))
            text = "已请求停止当前任务，已完成的部分会保留。" if ok else "当前没有正在执行的任务。"
        else:
            status, data = self._markbot_call("GET", f"/sessions/{session_id}/status")
            text = _format_status(data) if status == 200 else f"查询失败（HTTP {status}）"
        log(f"核心命令（旧服务端）{name} chat={chat_id} session={session_id} -> {status}")
        self._reply(chat_id, text, reply_to=reply_to, reply_in_thread=reply_in_thread)
        return True

    def _ask_markbot(
        self,
        prompt: str,
        session_id: str | None,
        *,
        chat_key: str = "",
        chat_id: str = "",
        sender_id: str = "",
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        on_delta: Any = None,
        on_progress: Any = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"prompt": prompt}
        if session_id:
            payload["session_id"] = session_id
        grants = self._store.list_grants(chat_key) if chat_key else []
        if grants:
            payload["grants"] = grants
        project = self._store.get_project(chat_key) if chat_key else None
        if project:
            payload["project"] = project
        # 让服务端在需要确认时回调本渠道，由渠道去问用户
        payload["confirm_hook"] = {
            "url": self.confirm_hook,
            "chat_id": chat_id,
            "user_id": sender_id,
        }
        # 定时任务等后台流程要主动发消息时，通过这个回调回到原聊天
        if chat_id:
            payload["notify_hook"] = {"url": self.notify_hook, "chat_id": chat_id}
            # 本回合发生在话题里时，后台任务结果也要回到同一个话题，而不是群里
            if reply_to:
                payload["notify_hook"]["reply_to"] = reply_to
                payload["notify_hook"]["reply_in_thread"] = reply_in_thread
        # 告诉服务端回复发往飞书：模型据此知道可以在回复里嵌入本地图片/文件
        payload["channel"] = "feishu"
        # 幂等键 = 收件箱 key：渠道重试/重投时服务端可据此去重
        # （服务端幂等实现不在渠道侧；payload 与 Idempotency-Key 头都带上）
        inbox_key = getattr(getattr(self, "_local", None), "inbox_key", "")
        if inbox_key:
            payload["idempotency_key"] = inbox_key
        if getattr(self._settings, "async_tasks", True) and self._tasks_supported:
            try:
                if on_progress is not None:
                    return self._run_task(
                        payload,
                        chat_key=chat_key,
                        on_delta=on_delta,
                        on_progress=on_progress,
                    )
                return self._run_task(payload, chat_key=chat_key, on_delta=on_delta)
            except _TasksUnsupported:
                self._tasks_supported = False
                log("服务端不支持 /tasks，回退同步 /chat")
        if on_delta is not None:
            payload["stream"] = True
        url = self._settings.markbot_url.rstrip("/") + "/chat"
        log(
            f"请求 MarkBot {url} 长度={len(prompt)} "
            f"session_id={session_id or '新建'} 超时={self._settings.markbot_timeout_s}s "
            f"流式={'是' if on_delta is not None else '否'}"
        )
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                AUTH_HEADER: self.auth_token,
                **({"Idempotency-Key": str(payload["idempotency_key"])}
                   if payload.get("idempotency_key") else {}),
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(
                request, timeout=self._settings.markbot_timeout_s
            ) as response:
                if on_delta is not None:
                    return self._consume_stream(response, on_delta, started)
                body = read_limited(response, MAX_MARKBOT_BYTES).decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read(65536).decode("utf-8", "replace")
            log(
                f"请求 MarkBot 失败 HTTP {exc.code} 耗时={time.monotonic() - started:.1f}s "
                f"body={_preview(raw, 300)}"
            )
            raise RuntimeError(f"MarkBot HTTP {exc.code}: {_preview(raw, 200)}") from exc
        except Exception as exc:
            log(
                f"请求 MarkBot 失败 耗时={time.monotonic() - started:.1f}s "
                f"超时={self._settings.markbot_timeout_s}s "
                f"错误={type(exc).__name__}: {exc}"
            )
            raise
        log(f"MarkBot 响应 {len(body)} 字节 耗时={time.monotonic() - started:.1f}s")
        try:
            return json.loads(body)
        except ValueError as exc:
            log(f"MarkBot 响应不是合法 JSON: {_preview(body, 300)}")
            raise RuntimeError(f"MarkBot 响应不是合法 JSON: {_preview(body, 200)}") from exc

    def _project_command(
        self, chat_key: str, chat_id: str, args: list[str], reply_to: str | None, reply_in_thread: bool
    ) -> None:
        """/project 查看与切换；/project <名称> 绑定；/project off 解除（ADR 0013）。"""
        status, data = self._markbot_call("GET", "/projects")
        projects = data.get("projects") if status == 200 else None
        current = self._store.get_project(chat_key)
        if not args:
            if projects is None:
                text = f"查询项目失败（HTTP {status}）"
            else:
                listing = "\n".join(
                    f"{'👉' if name == current else '-'} {name}: {path}" for name, path in projects.items()
                ) or "（还没有登记项目：在终端运行 markbot project add <名称> <路径>）"
                text = (
                    f"当前项目：{current or '默认工作区'}\n已登记的项目：\n{listing}\n"
                    "发送 /project <名称> 切换，/project off 回到默认工作区。"
                )
        elif args[0].lower() in ("off", "none", "default", "关闭"):
            self._store.set_project(chat_key, None)
            text = "已回到默认工作区。"
        elif projects is not None and args[0] not in projects:
            text = f"没有登记项目 {args[0]}。已登记：{'、'.join(projects) or '（无）'}"
        else:
            self._store.set_project(chat_key, args[0])
            text = (
                f"已切换到项目 {args[0]}，之后的文件读写与命令都在该项目目录里执行。"
                "建议发送 /new 开一个新会话，避免沿用上一个项目的上下文。"
            )
        log(f"项目命令 chat={chat_id} args={args} -> {text[:60]}")
        self._reply(chat_id, text, reply_to=reply_to, reply_in_thread=reply_in_thread)

    # ------------------------------------------------------------ 异步任务（ADR 0010）
    def _markbot_call(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 15
    ) -> tuple[int, dict[str, Any]]:
        """调用 MarkBot 的 JSON 接口；返回 (HTTP 状态, 响应体)。网络错误返回 (0, {})。"""
        url = self._settings.markbot_url.rstrip("/") + path
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {AUTH_HEADER: self.auth_token}
        if payload and payload.get("idempotency_key"):
            headers["Idempotency-Key"] = str(payload["idempotency_key"])
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = read_limited(response, MAX_MARKBOT_BYTES).decode("utf-8", "replace")
                status = response.status
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:  # noqa: BLE001 - 由调用方决定是否重试
            log(f"调用 MarkBot 失败 {method} {path}: {type(exc).__name__}: {exc}")
            return 0, {}
        try:
            parsed = json.loads(body) if body else {}
        except ValueError:
            parsed = {"raw": body[:300]}
        return status, parsed if isinstance(parsed, dict) else {"data": parsed}

    def _run_task(
        self,
        payload: dict[str, Any],
        *,
        chat_key: str,
        on_delta: Any,
        on_progress: Any = None,
    ) -> dict[str, Any]:
        """提交异步任务并在工作线程里内联泵事件。

        同一会话串行：前面还有任务在跑时立即告知并放手，不让工作线程卡在队列里；
        内联预算（``task_wait_s``）只从回合真正开始执行（服务端状态转 running）时算起。
        预算耗尽时：有流式卡片就返回 ``handoff``，由 tail 线程接着泵到结束；没有流式
        （或服务端不支持）才 ``detach``，结果由服务端主动推送。
        """
        submitted = time.monotonic()
        status, task = self._markbot_call("POST", "/tasks", payload, timeout=30)
        if status == 404:
            raise _TasksUnsupported()
        if status != 202 or not task.get("task_id"):
            raise RuntimeError(f"提交任务失败（HTTP {status}）: {_preview(json.dumps(task, ensure_ascii=False), 200)}")
        task_id = str(task["task_id"])
        session_id = str(task.get("session_id") or "")
        inbox_key = getattr(getattr(self, "_local", None), "inbox_key", "")
        if inbox_key:
            # 渠道若在等待期间崩溃，重启后不再重复提交这条消息
            self._store.inbox_set_task(inbox_key, task_id)
        if chat_key and session_id:
            # 提交即建立会话映射：即使本次等待放手，后续消息也接在同一个会话上
            self._store.set_session(chat_key, session_id)
        soft_limit = max(30.0, float(self._settings.markbot_timeout_s))
        task_wait = float(getattr(self._settings, "task_wait_s", 0) or 0)
        if task_wait > 0:
            soft_limit = min(soft_limit, max(30.0, task_wait))
        log(f"已提交任务 {task_id} session={session_id} 软超时={soft_limit:g}s")
        ahead = int(task.get("queued_ahead") or 0)
        if ahead > 0:
            # 同一会话串行：前面还有任务在跑。立刻告知并放手，避免工作线程卡在队列里，
            # 否则这条消息后面的新消息又会排队。结果仍由服务端在完成时推送回来。
            status, record = self._markbot_call("POST", f"/tasks/{task_id}/detach", {})
            if status == 200 and record.get("state") in {
                "completed", "failed", "cancelled", "interrupted",
            }:
                return _task_result(record, session_id)
            log(f"任务 {task_id} 排队中（前面 {ahead} 个），已转后台推送")
            return {
                "text": (
                    f"⏳ 当前任务还在执行，你的消息已排队（前面还有 {ahead} 个任务）。"
                    "轮到它后会直接回复你；发送 /status 查看进度，/stop 停止。"
                ),
                "stopped_reason": "detached",
                "error": None,
                "session_id": session_id,
            }
        # 排队等锁的阶段不计入 soft_limit，单独给一个宽松上限防止工作线程被永久占用
        queue_limit = max(soft_limit, float(self._settings.markbot_timeout_s))
        pump = _TaskPump(
            self._markbot_call,
            task_id=task_id,
            session_id=session_id,
            on_delta=on_delta,
            submitted=submitted,
            on_progress=on_progress,
        )
        result = pump.run(budget_s=soft_limit, queue_budget_s=queue_limit)
        if result is not None:
            return result
        if on_delta is not None:
            # 有流式卡片可续：不切断正在输出的内容，也不让工作线程继续占着聊天队列。
            # 事件泵交给 tail 接着跑，结果由它定稿并投递（服务端不再重复推送）。
            log(f"任务 {task_id} 超过内联等待 {soft_limit:.0f}s，交给 tail 继续流式输出")
            return {"text": "", "session_id": session_id, "handoff": pump}
        return self._detach_task(task_id, session_id)

    def _start_tail(self, pump: _TaskPump, ctx: _TurnCtx) -> None:
        """把任务的事件泵交给后台线程：卡片继续流式更新，工作线程立即返回。"""
        with self._tails_lock:
            running = self._tails.get(pump.task_id)
            if running is not None and running.is_alive():
                # 同一任务只留一个 tail：重复交接会让同一个任务叠出多个长轮询，
                # 收尾时几十个等待线程同时被唤醒（总线和线程都被白占）。
                # 结果仍由已在跑的那个 tail 投递，这里只把当前回合收尾，避免卡片卡住。
                duplicate = True
                thread = None
            else:
                duplicate = False
                thread = threading.Thread(
                    target=self._tail_task,
                    args=(pump, ctx),
                    daemon=True,
                    name=f"tail-{pump.task_id[-8:]}",
                )
                self._tails[pump.task_id] = thread
        if duplicate:
            log(f"任务 {pump.task_id} 已有 tail 在泵事件，跳过重复交接并收尾当前回合")
            self._close_stream(ctx, "")
            self._finish_turn(ctx)
            return
        assert thread is not None
        thread.start()

    def _tail_task(self, pump: _TaskPump, ctx: _TurnCtx) -> None:
        try:
            self._run_tail(pump, ctx)
        finally:
            with self._tails_lock:
                self._tails.pop(pump.task_id, None)

    def _run_tail(self, pump: _TaskPump, ctx: _TurnCtx) -> None:
        """交接后的任务回合：一直泵到 done，并负责唯一的投递与收尾。"""
        try:
            result = pump.run()
        except _TaskGone as exc:
            # 服务端重启会把任务标为 interrupted 并主动通知原聊天；这里只把卡片
            # 定稿（保留已输出内容），不再补一条重复的失败消息。
            log(f"任务 {pump.task_id} 已不存在，停止 tail: {exc}")
            self._close_stream(ctx, "")
            self._finish_turn(ctx)
            return
        except Exception as exc:  # noqa: BLE001 - tail 线程不能静默死掉
            log(
                f"后台任务 {pump.task_id} 轮询失败: {type(exc).__name__}: {exc}\n"
                f"{traceback.format_exc()}"
            )
            note = "⚠️ 与 MarkBot 的连接中断，结果稍后补发。"
            if not self._close_stream(ctx, note):
                self._reply(
                    ctx.chat_id,
                    note,
                    reply_to=ctx.reply_to,
                    reply_in_thread=ctx.reply_in_thread,
                )
            self._finish_turn(ctx)
            return
        try:
            if result is not None:
                self._deliver_turn(result, ctx)
        except Exception as exc:  # noqa: BLE001 - tail 线程不能静默死掉
            log(
                f"后台任务 {pump.task_id} 投递失败: {type(exc).__name__}: {exc}\n"
                f"{traceback.format_exc()}"
            )
        finally:
            self._finish_turn(ctx)

    def _close_stream(self, ctx: _TurnCtx, note: str) -> bool:
        """tail 异常时定稿卡片：保留已输出内容，只在末尾追加说明。"""
        if ctx.stream is None:
            return False
        try:
            return ctx.stream.finish_with_note(note)
        except Exception as exc:  # noqa: BLE001 - 定稿失败不能挡住提示消息
            log(f"卡片定稿失败 chat={ctx.chat_id}: {type(exc).__name__}: {exc}")
            return False

    def _detach_task(self, task_id: str, session_id: str) -> dict[str, Any]:
        status, record = self._markbot_call("POST", f"/tasks/{task_id}/detach", {})
        if status == 200 and record.get("state") in {"completed", "failed", "cancelled", "interrupted"}:
            # 恰好在放手前结束：直接用结果回复
            return _task_result(record, session_id)
        log(f"任务 {task_id} 超过等待时间，转为后台执行")
        return {
            "text": (
                "⏳ 任务比较耗时，已转到后台继续执行，完成后会把结果发到这里。\n"
                "发送 /status 查看进度，/stop 停止。"
            ),
            "stopped_reason": "detached",
            "error": None,
            "session_id": session_id,
        }

    def _consume_stream(
        self, response: Any, on_delta: Any, started: float
    ) -> dict[str, Any]:
        """逐行读取 NDJSON：delta 交给 on_delta，done/error 结束本轮。"""
        result: dict[str, Any] | None = None
        total = 0
        for raw in response:
            total += len(raw)
            if total > MAX_MARKBOT_BYTES:
                raise RuntimeError("MarkBot 流式响应超过上限")
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "delta":
                text = event.get("text")
                if isinstance(text, str) and text:
                    on_delta(text)
            elif kind == "done":
                result = {
                    "text": event.get("text") or "",
                    "stopped_reason": event.get("stopped_reason"),
                    "error": event.get("error"),
                    "session_id": event.get("session_id"),
                }
            elif kind == "error":
                raise RuntimeError(
                    f"MarkBot 流式处理失败: {event.get('error') or 'unknown'}"
                )
        if result is None:
            raise RuntimeError("MarkBot 流式响应缺少 done 事件")
        log(f"MarkBot 流式响应完成 耗时={time.monotonic() - started:.1f}s")
        return result

    def _reply(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        media: list[str] | None = None,
        durable: bool = True,
        session_id: str | None = None,
    ) -> bool:
        """普通回复也走发件箱：先落库再发送，失败退避重试且按分片进度续发。

        ``durable=False`` 用于确认提示/未授权引导等一次性消息，直接发送。
        媒体路径以 Markdown 引用并入落库文本，重试时重新提取发送。
        """
        stored = (text or "").strip()
        for raw in filter_outbound_media(media or [], self._media_roots(session_id)):
            if raw not in stored:
                stored = f"{stored}\n![媒体]({raw})".strip()
        if not stored:
            return False
        if not durable:
            ok, error = self._send(
                chat_id,
                stored,
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                session_id=session_id,
            )
            if not ok:
                log(f"发送飞书消息失败 chat={chat_id}: {error}")
            return ok
        result = self._enqueue_and_send(
            chat_id,
            stored,
            reply_to=reply_to,
            reply_in_thread=reply_in_thread,
            session_id=session_id,
        )
        return bool(result["stored"] or result["delivered"])

    def _enqueue_and_send(
        self, chat_id: str, text: str, *, reply_to=None, reply_in_thread: bool = False,
        proactive: bool = False, priority: str = "normal",
        session_id: str | None = None,
    ) -> dict:
        """落库与送达分开报告：stored=已进发件箱，delivered=本次已送达。

        proactive=True 过通知门控（去重/免打扰，priority=urgent 穿透）：
        outbox 返回 0 = 被抑制、pending = 免打扰延迟，两者都不直发。
        """
        try:
            item_id = self._store.outbox_add(
                chat_id, text, reply_to=reply_to, reply_in_thread=reply_in_thread,
                proactive=proactive, priority=priority, session_id=session_id,
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败时至少尝试直接发送
            log(f"发件箱写入失败，直接发送 chat={chat_id}: {exc}")
            ok, _error = self._send(
                chat_id,
                text,
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                session_id=session_id,
            )
            return {"stored": False, "delivered": ok,
                    "state": "sent" if ok else "failed", "id": None}
        if not item_id:  # 门控抑制（去重/NO_REPLY）：不直发
            return {"stored": False, "delivered": False,
                    "state": "suppressed", "id": None}
        row = self._store.outbox_get(item_id)
        if row and row["state"] == "pending":  # 免打扰延迟：到点由 worker 刷出
            self._outbox_wake.set()
            return {"stored": True, "delivered": False,
                    "state": "pending", "id": item_id}
        ok, error = self._send(
            chat_id,
            text,
            reply_to=reply_to,
            reply_in_thread=reply_in_thread,
            on_progress=lambda n: self._store.outbox_progress(item_id, n),
            session_id=session_id,
        )
        state = self._store.outbox_result(item_id, ok, error=error)
        if not ok:
            log(f"发送失败，已进入发件箱重试 id={item_id} state={state}: {error or '-'}")
            self._outbox_wake.set()
        return {"stored": True, "delivered": ok, "state": state, "id": item_id}

    def notify_result(
        self, chat_id: str, text: str, *, reply_to=None, reply_in_thread: bool = False,
        priority: str = "normal",
    ) -> dict:
        """主动通知，区分落库（stored）与送达（delivered）；过通知门控。"""
        chat_id = str(chat_id or "").strip()
        text = str(text or "").strip()
        if not chat_id or not text:
            return {"stored": False, "delivered": False, "state": "rejected", "id": None}
        log(f"主动通知 chat={chat_id} 长度={len(text)} 话题={reply_to or '-'}")
        return self._enqueue_and_send(
            chat_id, text, reply_to=reply_to, reply_in_thread=reply_in_thread,
            proactive=True, priority=priority,
        )

    def notify(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        priority: str = "normal",
    ) -> bool:
        """兼容旧接口：返回 True 表示已落库（将重试送达），不代表已送达。"""
        result = self.notify_result(
            chat_id, text, reply_to=reply_to, reply_in_thread=reply_in_thread,
            priority=priority,
        )
        return bool(result["stored"] or result["delivered"])
