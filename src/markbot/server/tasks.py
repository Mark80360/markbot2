"""异步任务：提交后立即返回 ``task_id``，执行与 HTTP 连接解耦（ADR 0010）。

旧模型下渠道用一次同步 ``POST /chat`` 等到回合结束（超时 600s）。长任务超时后渠道放弃，
服务端仍在执行，结果回写时 ``BrokenPipe``，用户既拿不到结果也看不到进度。

新模型：

- ``submit`` 登记任务并在独立线程里执行（仍经 ``RunGate`` 限流、同会话串行）；
  任务在拿到会话锁之前保持 ``queued``，开始执行时才转 ``running``（``queued_ahead`` 给出前面
  还有几个同会话任务），渠道据此区分「在运行」和「在排队」；
- 进度（流式文本、工具调用、状态）进入内存事件缓冲，客户端按序号长轮询续读，
  断线重连不丢不重；
- 任务元数据持久化到 ``<home>/tasks/<task_id>.json``（只有状态与结果摘要，会话事实仍以
  ``sessions/<id>/events.jsonl`` 为准，不重复落盘）；
- 结束时如果客户端已「放手」（detach），或 30 秒内没有任何轮询（渠道进程重启了），
  就经 ``notify_hook`` 把结果主动推回聊天；
- ``delivered`` 只由客户端显式 ack（``POST /tasks/<id>/ack``）或主动推送成功驱动：
  轮询到 done / 游标越过 done 只说明服务端发过，不说明客户端收到，绝不隐式 ack；
  结束后 30 秒仍未 ack 就补投；进程重启时也会补投窗口内的未送达终态结果；
- 幂等键与请求指纹随任务记录持久化：请求指纹覆盖会话/项目/授权/渠道/回复目标等
  上下文，重启后仍可从保留期（``RETENTION_DAYS``）内的任务文件识别旧幂等键；
- 进程重启后，未结束的任务标记为 ``interrupted`` 并通知原聊天。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from markbot.api.redaction import redact_secrets
from markbot.cron.notify import NotifyGate, is_no_reply
from markbot.kernel import local_auth
from markbot.kernel.progress import activity_label

logger = logging.getLogger("markbot.tasks")

ACTIVE_STATES = frozenset({"queued", "running"})
FINAL_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})
# 结束时距最近一次轮询超过这个时间，视为没有客户端在等，改为主动推送
UNCLAIMED_AFTER_S = 30.0
# 结束后事件缓冲在内存里保留的时间；之后只能查元数据
KEEP_EVENTS_S = 3600.0
MAX_EVENTS = 20_000
MAX_WAIT_S = 30.0
RETENTION_DAYS = 7
PREVIEW_CHARS = 60
# 补投失败后再试几次：渠道可能正在重启，但不能无限重试
DELIVERY_RETRIES = 3
# 单次渠道回调超时（秒）：失败交给异步 Timer 退避重试，不再在调用线程里长睡
NOTIFY_TIMEOUT_S = 10.0
DELIVERY_RETRY_BASE_S = 5.0
DELIVERY_RETRY_MAX_S = 60.0
# 重启后补投未送达终态结果的时间窗口（秒）；构造 TaskManager 可覆盖，0 关闭
PENDING_DELIVERY_WINDOW_S = 24 * 3600.0
# 恢复时保留在内存里的最近终态任务条数（幂等键与补投另按保留期/窗口恢复）
RECENT_FINISHED_CACHE = 200
# 同时处于 queued/running 的任务上限：每个任务占一个线程等会话锁，不能无界排队
MAX_ACTIVE_TASKS = 64


class TaskLimitError(RuntimeError):
    """活动任务数已达上限（HTTP 层映射为 429）。"""


class IdempotencyConflict(ValueError):
    """同一幂等键对应了不同的请求内容（HTTP 层映射为 409）。"""


def _now() -> float:
    return time.time()


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _legacy_fingerprint(prompt: str, notify: dict[str, str]) -> str:
    """旧版请求指纹（仅 prompt/url/chat_id）：只用于兼容升级前已落盘的记录。"""
    return hashlib.sha256(
        "\0".join([prompt, notify.get("url", ""), notify.get("chat_id", "")]).encode("utf-8")
    ).hexdigest()


def _request_fingerprint(
    prompt: str,
    session_id: str,
    notify: dict[str, str],
    args: dict[str, Any],
) -> str:
    """覆盖会影响任务语义的完整请求上下文，避免同 prompt 不同上下文被误判重复。"""
    grants = args.get("grants") or []
    if isinstance(grants, (list, tuple, set)):
        grants_norm = sorted({str(item) for item in grants})
    else:
        grants_norm = sorted({str(grants)})
    payload = {
        "v": 2,
        "prompt": str(prompt),
        "session_id": str(session_id or ""),
        "project": str(args.get("project") or ""),
        "channel": str(args.get("channel") or ""),
        "grants": grants_norm,
        "notify": {str(k): str(v) for k, v in sorted((notify or {}).items()) if v},
    }
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "v2:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _fingerprint_matches(stored: str, current: str, legacy: str) -> bool:
    if stored == current:
        return True
    # 升级前的记录没有 v2 前缀：用旧公式再比一次，命中后升级为 v2 指纹
    return bool(stored) and not stored.startswith("v2:") and stored == legacy


@dataclass
class TaskRecord:
    task_id: str
    session_id: str
    prompt_preview: str
    created_at: float
    state: str = "queued"
    started_at: float | None = None
    finished_at: float | None = None
    text: str = ""
    error: str | None = None
    stopped_reason: str = ""
    notify: dict[str, str] = field(default_factory=dict)
    detached: bool = False
    delivered: bool = False
    cancel_requested: bool = False
    tool_calls: int = 0
    steps: int = 0
    current_tool: str | None = None
    # 用户可读的当前动作（思考中… / 网上找资料中…），供 /status 与旧客户端展示
    activity: str | None = None
    # 提交时同一会话里排在它前面的任务数；大于 0 表示还没轮到它执行
    queued_ahead: int = 0
    # 幂等键（已按调用方作用域哈希）与请求指纹：只用于去重，不对外暴露
    idempotency_key: str = ""
    request_fingerprint: str = ""
    # 本次提交是否命中了已有任务（仅响应时为 True，不持久化为 True）
    deduplicated: bool = False

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("idempotency_key", None)
        data.pop("request_fingerprint", None)
        data["elapsed_s"] = round(
            (self.finished_at or _now()) - (self.started_at or self.created_at), 1
        )
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskRecord:
        fields = cls.__dataclass_fields__
        return cls(**{key: value for key, value in data.items() if key in fields})


TaskRunner = Callable[[TaskRecord, dict[str, Any], Callable[[str], None], Callable[[Any], None]], Any]


class TaskManager:
    """任务登记、执行、事件缓冲、持久化与结果推送。"""

    def __init__(
        self,
        home: Path,
        runner: TaskRunner,
        *,
        token: str = "",
        cancel: Callable[[str], bool] | None = None,
        deliver: Callable[[dict[str, str], str], bool] | None = None,
        show_progress: bool = True,
        notify_config: Any = None,
        pending_delivery_window_s: float | None = None,
    ) -> None:
        self.dir = Path(home) / "tasks"
        self._home = Path(home)
        self._notify_config = notify_config
        self._pending_delivery_window_s = (
            PENDING_DELIVERY_WINDOW_S
            if pending_delivery_window_s is None
            else max(0.0, float(pending_delivery_window_s))
        )
        self._gate: NotifyGate | None = None
        self._gate_lock = threading.Lock()
        self._runner = runner
        self._token = token
        self._cancel_session = cancel
        self._deliver = deliver or self._post_notify
        # [ui].show_progress：关闭时仍维护任务元数据供 /status 查询，但不推送 progress 事件
        self._show_progress = bool(show_progress)
        self._cond = threading.Condition()
        self._records: dict[str, TaskRecord] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._args: dict[str, dict[str, Any]] = {}
        self._last_poll: dict[str, float] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._delivery_attempts: dict[str, int] = {}
        # 每个任务至多一个待触发的补投检查 Timer（防重复叠加）
        self._delivery_timers: dict[str, threading.Timer] = {}
        # 正在推送的任务：检查-占位必须原子，否则并发补投会重复发送
        self._delivering: set[str] = set()
        self._idempotent: dict[str, str] = {}
        self.recovered: list[TaskRecord] = []
        # 上次进程退出时已结束但没送达的结果：服务就绪后再推一次
        self.pending_delivery: list[TaskRecord] = []
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("任务目录不可写，任务状态不会持久化: %s", exc)
        self._recover()

    # ------------------------------------------------------------------ 提交
    def submit(
        self,
        *,
        prompt: str,
        session_id: str,
        notify: dict[str, str] | None = None,
        args: dict[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> TaskRecord:
        clean_notify = {k: str(v) for k, v in (notify or {}).items() if v}
        request_args = args or {}
        fingerprint = _request_fingerprint(
            prompt, session_id, clean_notify, request_args
        )
        legacy_fingerprint = _legacy_fingerprint(prompt, clean_notify)
        record = TaskRecord(
            task_id="task_" + uuid.uuid4().hex[:12],
            session_id=session_id,
            prompt_preview=_preview(redact_secrets(prompt)),
            created_at=_now(),
            notify=clean_notify,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint if idempotency_key else "",
        )
        with self._cond:
            self._gc_locked()
            if idempotency_key:
                existing_id = self._idempotent.get(idempotency_key)
                existing = self._records.get(existing_id or "")
                if existing is None and existing_id:
                    existing = self._load_record_locked(existing_id)
                    if existing is None:
                        self._idempotent.pop(idempotency_key, None)
                if existing is not None:
                    if not _fingerprint_matches(
                        existing.request_fingerprint, fingerprint, legacy_fingerprint
                    ):
                        raise IdempotencyConflict(
                            "idempotency key already used with a different request"
                        )
                    if existing.request_fingerprint != fingerprint:
                        existing.request_fingerprint = fingerprint
                        self._persist(existing)
                    # 渠道重试/网络重发：返回原任务，不再起第二个回合
                    return replace(existing, deduplicated=True)
            active = sum(
                1 for item in self._records.values() if item.state in ACTIVE_STATES
            )
            if active >= MAX_ACTIVE_TASKS:
                raise TaskLimitError("too many active tasks")
            # 同一会话串行：提交时先记下前面还有几个未结束的任务，供渠道立刻提示「排队中」
            record.queued_ahead = sum(
                1
                for item in self._records.values()
                if item.session_id == session_id and item.state in ACTIVE_STATES
            )
            self._records[record.task_id] = record
            if idempotency_key:
                self._idempotent[idempotency_key] = record.task_id
            self._events[record.task_id] = []
            self._args[record.task_id] = {"prompt": prompt, **(args or {})}
            self._last_poll[record.task_id] = _now()
        self._persist(record)
        self._emit(record.task_id, {"type": "status", "state": "queued"})
        thread = threading.Thread(
            target=self._run, args=(record.task_id,), daemon=True, name=f"task-{record.task_id}"
        )
        with self._cond:
            self._threads[record.task_id] = thread
        thread.start()
        logger.info("任务已提交 task=%s session=%s", record.task_id, session_id)
        return record

    def _run(self, task_id: str) -> None:
        with self._cond:
            record = self._records[task_id]
            args = self._args.get(task_id, {})
            cancelled_early = record.cancel_requested
            already_final = record.state in FINAL_STATES
        if already_final:
            return  # queued 阶段已被取消并直接终态，线程只是迟到
        if cancelled_early:
            self._finish(task_id, state="cancelled", text="", error="任务在开始前被取消",
                         stopped_reason="cancelled")
            return
        # 执行器拿到会话锁、真正开始回合时回调；在那之前任务保持 queued，
        # 渠道才能区分「在排队」和「正在执行」。
        args["_on_start"] = lambda: self._mark_started(task_id)

        def on_delta(text: str) -> None:
            if text:
                self._emit(task_id, {"type": "delta", "text": text})

        def on_event(event: Any) -> None:
            kind = getattr(event, "type", "")
            data = getattr(event, "data", None) or {}
            if kind == "assistant_message":
                names = [
                    str(call.get("name"))
                    for call in (data.get("tool_calls") or [])
                    if isinstance(call, dict) and call.get("name")
                ]
                if names:
                    with self._cond:
                        record.tool_calls += len(names)
                        record.current_tool = names[-1]
                        record.activity = activity_label("tool", names[-1])
                    self._emit(task_id, {"type": "tool", "names": names})
            elif kind == "tool_result":
                with self._cond:
                    record.current_tool = None
                    record.activity = None
            elif kind == "progress":
                payload = data if isinstance(data, dict) else {}
                phase = str(payload.get("kind") or "").strip()
                tool = str(payload.get("tool") or "").strip()
                activity = str(
                    payload.get("activity") or payload.get("label") or ""
                ).strip()
                if not activity:
                    activity = activity_label(phase, tool)
                step = payload.get("step")
                with self._cond:
                    if isinstance(step, int) and step > record.steps:
                        record.steps = step
                    if phase == "thinking":
                        record.current_tool = None
                    elif tool:
                        record.current_tool = tool
                    record.activity = activity
                    elapsed = round(
                        _now() - (record.started_at or record.created_at), 1
                    )
                    text = f"第 {record.steps} 步"
                    if activity:
                        text += f" · {activity}"
                    if record.current_tool:
                        if activity:
                            text += f"（{record.current_tool}）"
                        else:
                            text += f" · {record.current_tool}"
                    text += f" · 已用 {elapsed:g}s"
                if self._show_progress:
                    self._emit(
                        task_id,
                        {
                            "type": "progress",
                            "steps": record.steps,
                            "current_tool": record.current_tool,
                            "activity": record.activity,
                            "elapsed_s": elapsed,
                            "text": text,
                        },
                    )

        try:
            result = self._runner(record, args, on_delta, on_event)
        except Exception as exc:
            logger.exception("任务执行异常 task=%s", task_id)
            self._finish(task_id, state="failed", text="", error=f"{type(exc).__name__}: {exc}",
                         stopped_reason="error")
            return
        reason = str(getattr(result, "stopped_reason", "") or "completed")
        state = {"completed": "completed", "cancelled": "cancelled"}.get(reason, "failed")
        self._finish(
            task_id,
            state=state,
            text=str(getattr(result, "text", "") or ""),
            error=getattr(result, "error", None),
            stopped_reason=reason,
            session_id=getattr(result, "session_id", None),
        )

    def _mark_started(self, task_id: str) -> None:
        """回合真正开始（已拿到会话锁）时调用：queued -> running。"""
        with self._cond:
            record = self._records.get(task_id)
            if record is None or record.state != "queued":
                return
            record.state = "running"
            record.started_at = _now()
        self._persist(record)
        self._emit(task_id, {"type": "status", "state": "running"})

    def _finish(
        self,
        task_id: str,
        *,
        state: str,
        text: str,
        error: str | None,
        stopped_reason: str,
        session_id: str | None = None,
    ) -> None:
        with self._cond:
            record = self._records[task_id]
            if record.state in FINAL_STATES:
                return  # 已终态（queued 取消先行）：迟到的执行结果不能覆盖/重复推送
            record.state = state
            record.text = redact_secrets(text)
            record.error = redact_secrets(error) if error else None
            record.stopped_reason = stopped_reason
            record.finished_at = _now()
            record.current_tool = None
            record.activity = None
            if session_id:
                record.session_id = session_id
            self._args.pop(task_id, None)
            self._threads.pop(task_id, None)
            claimed = _now() - self._last_poll.get(task_id, 0.0) < UNCLAIMED_AFTER_S
            push = bool(record.notify) and (record.detached or not claimed)
            # 顺序：先落盘终态，再追加 done 事件，且都在同一把锁里（Condition 默认是可重入锁）。
            # 轮询方看到 done 时，状态文件一定已经是终态；也不会出现「终态已可见、done 还没追加」
            self._persist(record)
            self._emit(
                task_id,
                {
                    "type": "done",
                    "state": state,
                    "text": record.text,
                    "error": record.error,
                    "stopped_reason": stopped_reason,
                    "session_id": record.session_id,
                },
            )
        logger.info(
            "任务结束 task=%s state=%s reason=%s push=%s", task_id, state, stopped_reason, push
        )
        if push:
            self._push_result(record)
        elif record.notify:
            # 「30 秒内有人轮询」不等于「那个人还活着」：渠道可能刚崩溃。
            # 结束后再等一个窗口，仍没人取走 done 事件就补投。
            self._schedule_delivery_check(task_id)

    def _schedule_delivery_check(
        self, task_id: str, *, delay_s: float | None = None
    ) -> None:
        """每任务至多一个补投检查 Timer；重复调用不叠加。"""
        wait = UNCLAIMED_AFTER_S if delay_s is None else max(0.0, float(delay_s))
        with self._cond:
            existing = self._delivery_timers.get(task_id)
            if existing is not None and existing.is_alive():
                return
            timer = threading.Timer(wait, self._delivery_check_fired, args=(task_id,))
            timer.daemon = True
            self._delivery_timers[task_id] = timer
        timer.start()

    def _delivery_check_fired(self, task_id: str) -> None:
        # 先摘除自身再补投：否则 _push_result 失败时 _retry_delivery 调
        # _schedule_delivery_check 会看到当前 Timer 仍 alive 而漏排下一次重试。
        with self._cond:
            current = threading.current_thread()
            if self._delivery_timers.get(task_id) is current:
                self._delivery_timers.pop(task_id, None)
        self._ensure_delivered(task_id)

    def _ensure_delivered(self, task_id: str) -> None:
        """结束后仍未 ack（渠道重启/崩溃，或 done 响应丢失）就主动推送。

        轮询过 done 不算送达：只有 ack / 推送成功才置 delivered（见 ack()）。
        检查与占位在 _push_result 内原子完成，这里不预检。
        """
        with self._cond:
            record = self._records.get(task_id)
            if record is None or record.delivered or not record.notify:
                return
            if record.state not in FINAL_STATES:
                return
        logger.info("任务结果未 ack，补投 task=%s", task_id)
        self._push_result(record)

    # ------------------------------------------------------------------ 事件
    def _emit(self, task_id: str, event: dict[str, Any]) -> None:
        with self._cond:
            events = self._events.get(task_id)
            if events is None:
                return
            if len(events) >= MAX_EVENTS and event.get("type") == "delta":
                # 极端长输出：后续增量不再缓存，最终结果仍在 done 事件里
                return
            event = {"seq": len(events) + 1, "ts": round(_now(), 3), **event}
            events.append(event)
            self._cond.notify_all()

    def events(
        self, task_id: str, *, after: int = 0, wait_s: float = 0.0
    ) -> dict[str, Any] | None:
        """返回 ``after`` 之后的事件；没有新事件时最多等待 ``wait_s`` 秒（长轮询）。"""
        deadline = _now() + max(0.0, min(float(wait_s or 0), MAX_WAIT_S))
        with self._cond:
            record = self._records.get(task_id)
            if record is None:
                return None
            self._last_poll[task_id] = _now()
            while True:
                events = self._events.get(task_id)
                if events is None:
                    # 事件缓冲已回收（或重启后的旧任务）：用元数据合成一个 done 事件
                    done = record.state in FINAL_STATES
                    synthetic = (
                        [{"seq": after + 1, "type": "done", "state": record.state,
                          "text": record.text, "error": record.error,
                          "stopped_reason": record.stopped_reason,
                          "session_id": record.session_id}]
                        if done
                        else []
                    )
                    return {"task": record.as_dict(), "events": synthetic, "next": after + len(synthetic)}
                fresh = events[after:] if after >= 0 else events
                remaining = deadline - _now()
                if fresh or record.state in FINAL_STATES or remaining <= 0:
                    self._last_poll[task_id] = _now()
                    # 只有显式 POST /tasks/<id>/ack 才置 delivered；
                    # 轮询/游标越过 done 不代表客户端收到，不能隐式 ack。
                    return {
                        "task": record.as_dict(),
                        "events": list(fresh),
                        "next": len(events),
                    }
                self._cond.wait(timeout=remaining)

    # ------------------------------------------------------------------ 控制
    def get(self, task_id: str) -> TaskRecord | None:
        with self._cond:
            return self._records.get(task_id)

    def list(
        self, *, session_id: str | None = None, active: bool = False, limit: int = 20
    ) -> list[TaskRecord]:
        with self._cond:
            items = list(self._records.values())
        if session_id:
            items = [item for item in items if item.session_id == session_id]
        if active:
            items = [item for item in items if item.state in ACTIVE_STATES]
        items.sort(key=lambda item: item.created_at, reverse=True)
        return items[: max(1, int(limit))]

    def ack(self, task_id: str) -> TaskRecord | None:
        """客户端确认已收到终态结果：原子地置 delivered，阻止补投。"""
        with self._cond:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.state in FINAL_STATES and not record.delivered:
                record.delivered = True
                self._persist(record)
            return record

    def cancel(self, task_id: str) -> TaskRecord | None:
        with self._cond:
            record = self._records.get(task_id)
            if record is None:
                return None
            if record.state in FINAL_STATES:
                return record
            record.cancel_requested = True
            queued = record.state == "queued"
            running = record.state == "running"
            session_id = record.session_id
        if queued:
            # 还没开始执行：直接终态，不等它排到会话锁（可能排很久）；
            # 线程迟到时见终态直接退出，should_run 也会拦住回合。
            # 注意不能调 _cancel_session：那会误杀同会话正在跑的回合。
            self._finish(
                task_id, state="cancelled", text="", error="任务在开始前被取消",
                stopped_reason="cancelled",
            )
            return record
        if running and self._cancel_session is not None:
            self._cancel_session(session_id)
        self._emit(task_id, {"type": "status", "state": "cancelling"})
        return record

    def cancel_session(self, session_id: str) -> list[str]:
        """取消会话的全部未结束任务；返回被取消的 task_id。"""
        ids = [item.task_id for item in self.list(session_id=session_id, active=True, limit=100)]
        for task_id in ids:
            self.cancel(task_id)
        return ids

    def detach(self, task_id: str) -> TaskRecord | None:
        """客户端不再等待：任务结束后改为主动推送结果。

        已结束的任务把结果随响应返回，但 detach 本身不是 ack：响应丢失时
        客户端应重试 detach 或调 ack；仍未 ack 则按补投窗口推送，避免结果丢失。
        """
        with self._cond:
            record = self._records.get(task_id)
            if record is None:
                return None
            record.detached = True
            needs_check = (
                record.state in FINAL_STATES and not record.delivered and bool(record.notify)
            )
        self._persist(record)
        if needs_check:
            self._schedule_delivery_check(task_id)
        return record

    def active_count(self) -> int:
        with self._cond:
            return sum(1 for item in self._records.values() if item.state in ACTIVE_STATES)

    def active_ids(self) -> list[str]:
        with self._cond:
            return sorted(
                task_id
                for task_id, item in self._records.items()
                if item.state in ACTIVE_STATES
            )

    def wait_idle(self, timeout_s: float) -> bool:
        """等待所有任务线程结束（优雅停机）；超时返回 False。"""
        deadline = _now() + max(0.0, timeout_s)
        while _now() < deadline:
            with self._cond:
                threads = list(self._threads.values())
            if not threads:
                return True
            threads[0].join(timeout=max(0.05, min(1.0, deadline - _now())))
        with self._cond:
            return not self._threads

    # ------------------------------------------------------------------ 推送
    def _result_text(self, record: TaskRecord) -> str:
        if record.state == "completed":
            body = record.text or "（任务完成，但没有返回内容）"
            return f"✅ 后台任务完成：{record.prompt_preview}\n\n{body}"
        if record.state == "cancelled":
            return f"⏹ 任务已取消：{record.prompt_preview}" + (
                f"\n\n{record.text}" if record.text else ""
            )
        if record.stopped_reason == "stagnation" and record.text:
            # 停滞时 text 已是面向用户的友好说明；内部技术报告保留在 error/日志里
            return (
                f"❌ 任务未完成：{record.prompt_preview}\n\n{record.text}"
                "\n\n回复 /retry 可以重新执行。"
            )
        return (
            f"❌ 任务未完成：{record.prompt_preview}\n原因：{record.error or record.stopped_reason}"
            + (f"\n\n{record.text}" if record.text else "")
            + "\n\n回复 /retry 可以重新执行。"
        )

    def _deliver_once(self, record: TaskRecord, text: str) -> bool | None:
        """原子占位后推送一次；成功（或已被 ack）才算送达。

        检查 delivered 与登记「推送中」在同一把锁里：并发补投只有一个真正发送；
        推送期间客户端 ack 后，推送失败也不能把 delivered 改回 False。
        """
        with self._cond:
            if record.delivered or not record.notify:
                return record.delivered
            if record.task_id in self._delivering:
                return None  # 已有推送在途：不重复发送，也不计入重试次数
            self._delivering.add(record.task_id)
            notify = dict(record.notify)
        ok = False
        try:
            ok = bool(self._deliver(notify, text))
        except Exception as exc:  # noqa: BLE001 - 推送失败只记录
            logger.warning("任务结果推送失败 task=%s: %s", record.task_id, exc)
        with self._cond:
            self._delivering.discard(record.task_id)
            if ok:
                record.delivered = True
                self._delivery_attempts.pop(record.task_id, None)
            delivered = record.delivered
        self._persist(record)
        return delivered

    def _push_result(self, record: TaskRecord) -> None:
        with self._cond:
            if record.state not in FINAL_STATES:
                return
            text = self._result_text(record)
        if self._deliver_once(record, text) is False:
            self._retry_delivery(record.task_id)

    def _retry_delivery(self, task_id: str) -> None:
        """推送失败（渠道可能正在重启）：异步退避重试，避免阻塞和结果丢失。"""
        with self._cond:
            record = self._records.get(task_id)
            if record is None or record.delivered:
                self._delivery_attempts.pop(task_id, None)
                return
            attempts = self._delivery_attempts.get(task_id, 0) + 1
            if attempts > DELIVERY_RETRIES:
                self._delivery_attempts.pop(task_id, None)
                logger.warning("任务结果补投失败，已放弃 task=%s", task_id)
                return
            self._delivery_attempts[task_id] = attempts
        delay = min(
            DELIVERY_RETRY_MAX_S,
            DELIVERY_RETRY_BASE_S * (2 ** max(0, attempts - 1)),
        )
        self._schedule_delivery_check(task_id, delay_s=delay)

    def _notify_gate(self) -> NotifyGate | None:
        with self._gate_lock:
            if self._gate is None:
                try:
                    self._gate = NotifyGate.for_home(self._home, self._notify_config)
                except Exception:  # 门控故障时按 fail-closed 拒绝直投
                    logger.exception("通知门控初始化失败，拒绝直投（fail-closed）")
                    return None
            return self._gate

    def _post_notify(
        self, notify: dict[str, str], text: str, *, priority: str = "normal"
    ) -> bool:
        """主动推送过通知门控：NO_REPLY 不投递、去重、免打扰延迟。

        抑制/延迟返回 True（已受理），避免任务被标未送达反复补投。
        """
        url = str(notify.get("url") or "")
        chat_id = str(notify.get("chat_id") or "")
        if is_no_reply(text):
            logger.info("主动推送为 NO_REPLY，不投递 chat=%s", chat_id)
            return True
        if not url or not chat_id or not local_auth.is_local_url(url):
            return False
        gate = self._notify_gate()
        if gate is None:
            logger.error("通知门控不可用，拒绝直投 chat=%s", chat_id)
            return False
        try:
            decision = gate.admit(chat_id=chat_id, text=text, priority=priority)
        except Exception:  # noqa: BLE001 - 门控故障 fail-closed，不绕过直投
            logger.exception("通知门控判定失败，拒绝直投 chat=%s", chat_id)
            return False
        if decision.action == "suppress":
            logger.info("主动推送被门控抑制（%s）chat=%s", decision.reason, chat_id)
            return True
        if decision.action == "defer" and decision.until:
            try:
                gate.enqueue_delayed(
                    url=url, chat_id=chat_id, text=text, until=decision.until,
                    priority=priority,
                    reply_to=str(notify.get("reply_to") or ""),
                    reply_in_thread=bool(notify.get("reply_in_thread")),
                )
            except Exception:  # noqa: BLE001 - 入队失败返回 False 让层重试
                logger.exception("主动推送延迟入队失败 chat=%s", chat_id)
                try:
                    gate.release(decision)
                except Exception:  # noqa: BLE001
                    logger.exception("主动推送释放门控预留失败 chat=%s", chat_id)
                return False
            logger.info("主动推送延迟到免打扰结束 chat=%s", chat_id)
            return True
        body_data: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if priority != "normal":
            body_data["priority"] = priority
        # 回到发起任务的话题：渠道侧据此在话题内回复，而不是把结果丢到群里
        for key in ("reply_to", "reply_in_thread"):
            if notify.get(key):
                body_data[key] = notify[key]
        body = json.dumps(body_data, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers[local_auth.HEADER] = self._token
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=NOTIFY_TIMEOUT_S) as response:
                response.read()
            return True
        except Exception as exc:  # noqa: BLE001 - 单次短超时失败，由调用方异步重试
            logger.warning("任务结果推送失败 chat=%s: %s", chat_id, exc)
            if decision is not None:
                try:
                    gate.release(decision)
                except Exception:  # noqa: BLE001
                    logger.exception("任务结果释放门控预留失败 chat=%s", chat_id)
            return False

    # ------------------------------------------------------------------ 持久化
    def _path(self, task_id: str) -> Path:
        return self.dir / f"{task_id}.json"

    def _persist(self, record: TaskRecord) -> None:
        # 快照与替换必须在同一把锁里：否则 detach() 拿到的旧状态可能晚于 _finish()
        # 的终态落盘，重启后把已完成任务读回 running 并误报中断。
        with self._cond:
            data = asdict(record)
            path = self._path(record.task_id)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data, ensure_ascii=False, indent=2))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
                _fsync_dir(path.parent)
            except OSError as exc:
                logger.warning("任务状态写入失败 task=%s: %s", record.task_id, exc)
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _load_record_locked(self, task_id: str) -> TaskRecord | None:
        """按需从磁盘加载保留期内的旧任务（恢复时未常驻内存的那部分）。"""
        path = self._path(task_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            record = TaskRecord.from_dict(data)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("任务记录不可读，已跳过 %s: %s", path.name, exc)
            return None
        record.deduplicated = False
        self._records[record.task_id] = record
        return record

    def _recover(self) -> None:
        """启动时加载保留期内的任务；未结束的标记 interrupted，失败结果待补投。"""
        if not self.dir.exists():
            return
        cutoff = _now() - RETENTION_DAYS * 86400
        loaded: list[TaskRecord] = []
        for path in sorted(self.dir.glob("task_*.json")):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    continue
                record = TaskRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("任务记录不可读，已跳过 %s: %s", path.name, exc)
                continue
            loaded.append(record)
        loaded.sort(key=lambda item: item.created_at)
        active = [record for record in loaded if record.state in ACTIVE_STATES]
        finished = [record for record in loaded if record.state not in ACTIVE_STATES]
        now = _now()
        window = self._pending_delivery_window_s
        pending = [
            record
            for record in finished
            if record.notify
            and not record.delivered
            and window > 0
            and (record.finished_at or 0.0) >= now - window
        ]
        # 活跃任务与补投候选必须全部恢复：不能因最近 200 条终态截断而丢失
        selected: dict[str, TaskRecord] = {
            record.task_id: record
            for record in [*active, *finished[-RECENT_FINISHED_CACHE:], *pending]
        }
        # 幂等索引按保留期恢复全部任务记录（不限于常驻内存的 200 条），
        # 保留期外随任务文件删除而失效；命中的旧记录由 submit 按需加载。
        for record in loaded:
            record.deduplicated = False
            if record.idempotency_key:
                self._idempotent[record.idempotency_key] = record.task_id
        pending_ids = {record.task_id for record in pending}
        for record in sorted(selected.values(), key=lambda item: item.created_at):
            self._records[record.task_id] = record
            if record.state in ACTIVE_STATES:
                record.state = "interrupted"
                record.error = "服务重启，任务被中断"
                record.stopped_reason = "interrupted"
                record.finished_at = _now()
                self._persist(record)
                self.recovered.append(record)
            elif record.task_id in pending_ids:
                # 上次进程结束时结果没送到（推送失败或推送前就退了）：稍后补投
                self.pending_delivery.append(record)

    def notify_recovered(self) -> int:
        """把重启中断的任务告知原聊天（在服务就绪后调用，渠道可能也刚启动）。"""
        sent = 0
        for record in self.recovered:
            if not record.notify or record.delivered:
                continue
            text = (
                f"⚠️ 服务重启，任务被中断：{record.prompt_preview}\n"
                "已完成的部分保留在会话里；回复 /retry 重新执行，或直接继续对话。"
            )
            outcome = self._deliver_once(record, text)
            if outcome:
                sent += 1
            elif outcome is False:
                self._retry_delivery(record.task_id)
        self.recovered = []
        for record in self.pending_delivery:
            if record.delivered or not record.notify:
                continue
            self._push_result(record)
            sent += int(record.delivered)
        self.pending_delivery = []
        return sent

    def _gc_locked(self) -> None:
        """回收已结束较久的任务的事件缓冲与内存记录（持久化文件保留到 RETENTION_DAYS）。"""
        now = _now()
        for task_id, record in list(self._records.items()):
            if record.state not in FINAL_STATES or not record.finished_at:
                continue
            age = now - record.finished_at
            if age > KEEP_EVENTS_S:
                self._events.pop(task_id, None)
                self._last_poll.pop(task_id, None)
            if age > RETENTION_DAYS * 86400:
                self._records.pop(task_id, None)
                self._delivery_attempts.pop(task_id, None)
                self._delivering.discard(task_id)
                timer = self._delivery_timers.pop(task_id, None)
                if timer is not None:
                    timer.cancel()
                if record.idempotency_key:
                    self._idempotent.pop(record.idempotency_key, None)


__all__ = [
    "ACTIVE_STATES",
    "FINAL_STATES",
    "IdempotencyConflict",
    "TaskLimitError",
    "TaskManager",
    "TaskRecord",
]
