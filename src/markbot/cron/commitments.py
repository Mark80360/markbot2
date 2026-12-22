"""Commitments：用户承诺/待办事项的数据模型与工具。

与 cron 定时任务的区别：cron 是「到点驱动 Agent 执行」，commitments 是
「记下要做的事，到期提醒用户」。到期检查复用 cron 调度器的 tick
（``CronService.register_tick_hook``），不另起调度器；提醒投递走通知
门控（NO_REPLY/去重/免打扰/优先级与 cron、主动消息统一）。

存储：``<home>/commitments.db``（SQLite）。工具经 cron 能力包注册
（capabilities/cron/extensions/cron.py），声明 ``ui`` 能力——与 cron
工具同口径：状态不在 workspace 文件系统内，无声明会被权限策略拒绝。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from markbot.api.tool import Tool, ToolResult
from markbot.cron.notify import normalize_priority

logger = logging.getLogger("markbot.commitments")

STATUSES = ("open", "done", "cancelled")
MAX_TITLE_CHARS = 500


class CommitmentError(ValueError):
    pass


def parse_due(value: str) -> float:
    """ISO8601 / 'YYYY-MM-DD HH:MM' / 'YYYY-MM-DD' -> epoch 秒。"""
    text = str(value or "").strip()
    if not text:
        raise CommitmentError("due 不能为空（ISO8601 或 'YYYY-MM-DD HH:MM'）")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CommitmentError(f"due 时间格式不合法: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def _iso(epoch: float | None) -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


class CommitmentStore:
    def __init__(self, store_path: Path | str):
        self.store_path = Path(store_path)
        self._lock = threading.Lock()
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.store_path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS commitments ("
            "id TEXT PRIMARY KEY, title TEXT NOT NULL, due_at REAL NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'open', source TEXT NOT NULL DEFAULT '', "
            "priority TEXT NOT NULL DEFAULT 'normal', notify TEXT NOT NULL DEFAULT '{}', "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL, reminded_at REAL, "
            "reminder_count INTEGER NOT NULL DEFAULT 0)"
        )
        columns = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(commitments)").fetchall()
        }
        if "reminder_count" not in columns:
            self._conn.execute(
                "ALTER TABLE commitments ADD COLUMN "
                "reminder_count INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_commitments_due "
            "ON commitments(status, due_at)"
        )
        self._conn.commit()

    @classmethod
    def for_home(cls, home: Path | str) -> CommitmentStore:
        return cls(Path(home) / "commitments.db")

    def add(
        self,
        title: str,
        due_at: float,
        *,
        source: str = "",
        priority: str = "normal",
        notify: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        title = str(title or "").strip()
        if not title:
            raise CommitmentError("title 不能为空")
        if len(title) > MAX_TITLE_CHARS:
            raise CommitmentError(f"title 过长（上限 {MAX_TITLE_CHARS} 字符）")
        now = time.time()
        item = {
            "id": uuid.uuid4().hex[:8],
            "title": title,
            "due_at": float(due_at),
            "status": "open",
            "source": str(source or "")[:200],
            "priority": normalize_priority(priority),
            "notify": {str(k): str(v) for k, v in (notify or {}).items() if v},
            "created_at": now,
            "updated_at": now,
            "reminded_at": None,
        }
        with self._lock:
            self._conn.execute(
                "INSERT INTO commitments(id, title, due_at, status, source, priority, "
                "notify, created_at, updated_at, reminded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["id"], item["title"], item["due_at"], item["status"],
                    item["source"], item["priority"],
                    json.dumps(item["notify"], ensure_ascii=False),
                    now, now, None,
                ),
            )
            self._conn.commit()
        return item

    def list(
        self, *, status: str = "open", limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status in STATUSES:
                cursor = self._conn.execute(
                    "SELECT * FROM commitments WHERE status = ? "
                    "ORDER BY due_at LIMIT ?",
                    (status, limit),
                )
            else:
                cursor = self._conn.execute(
                    "SELECT * FROM commitments ORDER BY due_at LIMIT ?", (limit,)
                )
            rows = cursor.fetchall()
            columns = [d[0] for d in cursor.description]
        return [self._row(columns, row) for row in rows]

    def get(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            cursor = self._conn.execute(
                "SELECT * FROM commitments WHERE id = ?", (item_id,)
            )
            row = cursor.fetchone()
            columns = [d[0] for d in cursor.description]
        return self._row(columns, row) if row else None

    def set_status(self, item_id: str, status: str) -> dict[str, Any] | None:
        if status not in STATUSES:
            raise CommitmentError(f"status 只能是 {'|'.join(STATUSES)}")
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE commitments SET status = ?, updated_at = ? WHERE id = ?",
                (status, time.time(), item_id),
            )
            self._conn.commit()
            changed = cursor.rowcount == 1
        return self.get(item_id) if changed else None

    def due_unreminded(
        self,
        now: float | None = None,
        *,
        lead_minutes: float = 0,
        max_reminders: int = 1,
        repeat_after_s: float = 3600.0,
    ) -> list[dict[str, Any]]:
        """到期（或提前 lead 分钟）且未达提醒上限的条目。

        首次提醒在 due_at - lead 时刻；逾期后每 repeat_after_s 重复
        提醒，直到 reminder_count 达到 max_reminders（0 = 不限）。
        """
        moment = time.time() if now is None else now
        horizon = moment + max(0.0, lead_minutes) * 60
        with self._lock:
            cursor = self._conn.execute(
                "SELECT * FROM commitments WHERE status = 'open' "
                "AND due_at <= ? "
                "AND (? = 0 OR reminder_count < ?) "
                "AND (reminded_at IS NULL OR (due_at <= ? AND reminded_at <= ?)) "
                "ORDER BY due_at",
                (horizon, max_reminders, max_reminders, moment, moment - repeat_after_s),
            )
            rows = cursor.fetchall()
            columns = [d[0] for d in cursor.description]
        return [self._row(columns, row) for row in rows]

    def mark_reminded(self, item_id: str, now: float | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE commitments SET reminded_at = ?, updated_at = ?, "
                "reminder_count = reminder_count + 1 WHERE id = ?",
                (time.time() if now is None else now, time.time(), item_id),
            )
            self._conn.commit()

    @staticmethod
    def _row(columns: list[str], row: Any) -> dict[str, Any]:
        item = dict(zip(columns, row, strict=False))
        try:
            item["notify"] = json.loads(item.get("notify") or "{}")
        except ValueError:
            item["notify"] = {}
        return item


def check_due_commitments(
    store: CommitmentStore,
    deliver: Callable[[dict[str, Any], str], bool],
    now: float | None = None,
    *,
    lead_minutes: float = 0,
    max_reminders: int = 1,
) -> int:
    """到期未提醒的 commitments 逐条提醒；投递成功才标记已提醒。

    ``deliver(item, text)`` 由装配层提供，内部走通知门控（延迟也算
    已受理：门控已把消息排进延迟队列）。投递失败不标记，下个 tick 重试。
    没有渠道绑定（notify 为空）的条目只记日志并标记，避免每 tick 空转。
    """
    reminded = 0
    for item in store.due_unreminded(
        now, lead_minutes=lead_minutes, max_reminders=max_reminders
    ):
        text = (
            f"⏰ 承诺到期：{item['title']}\n"
            f"到期时间：{_iso(item['due_at'])}"
            + (f"\n来源：{item['source']}" if item.get("source") else "")
            + "\n完成后告诉我，我会把它标记为完成；不需要了也可以取消。"
        )
        notify = item.get("notify") or {}
        if not notify.get("url") or not notify.get("chat_id"):
            logger.info("commitment 到期但无渠道绑定，仅记录 id=%s", item["id"])
            store.mark_reminded(item["id"], now)
            reminded += 1
            continue
        try:
            ok = bool(deliver(item, text))
        except Exception:  # 单条失败下个 tick 重试
            logger.exception("commitment 提醒投递失败 id=%s", item["id"])
            ok = False
        if ok:
            store.mark_reminded(item["id"], now)
            reminded += 1
    return reminded


# ---------------------------------------------------------------------- 工具
class CommitmentsIn(BaseModel):
    action: Literal["add", "list", "complete", "cancel"] = Field(
        description="add 记录承诺；list 查看；complete 标记完成；cancel 取消"
    )
    title: str = Field(default="", description="承诺/待办内容（add 必填）")
    due: str = Field(
        default="",
        description="到期时间 ISO8601 或 'YYYY-MM-DD HH:MM'（add 必填）",
    )
    item_id: str = Field(default="", description="条目 id（complete/cancel 必填）")
    priority: Literal["low", "normal", "urgent"] = Field(
        default="normal", description="提醒优先级；urgent 穿透免打扰时段"
    )
    status: Literal["open", "done", "cancelled", "all"] = Field(
        default="open", description="list 时按状态过滤"
    )


def _default_store() -> CommitmentStore:
    from markbot.cron.service import get_service

    service = get_service()
    if service is not None:
        # jobs.json 在 <home>/cron/ 下
        return CommitmentStore.for_home(service.store_path.parent.parent)
    home = os.environ.get("MARKBOT_HOME") or str(Path.home() / ".markbot")
    return CommitmentStore.for_home(home)


def _format_item(item: dict[str, Any]) -> str:
    overdue = item["status"] == "open" and item["due_at"] <= time.time()
    return (
        f"- [{item['id']}] {item['title']}（到期 {_iso(item['due_at'])}"
        f"{'，已逾期' if overdue else ''}，{item['status']}"
        f"{'，来源 ' + item['source'] if item.get('source') else ''}）"
    )


def build_commitments_tool(
    store_provider: Callable[[], CommitmentStore] | None = None,
) -> Tool:
    provider = store_provider or _default_store

    async def handler(ctx: Any, args: CommitmentsIn) -> ToolResult:
        try:
            store = provider()
            if args.action == "add":
                metadata = getattr(getattr(ctx, "session", None), "metadata", None) or {}
                notify = metadata.get("notify") if isinstance(metadata, dict) else {}
                item = store.add(
                    args.title,
                    parse_due(args.due),
                    source=str(getattr(getattr(ctx, "session", None), "id", "") or ""),
                    priority=args.priority,
                    notify=notify if isinstance(notify, dict) else {},
                )
                return ToolResult(
                    content=f"已记录承诺：\n{_format_item(item)}\n到期会提醒你。"
                )
            if args.action == "list":
                items = store.list(status=args.status)
                if not items:
                    return ToolResult(content="（没有符合条件的承诺）")
                return ToolResult(content="\n".join(_format_item(i) for i in items))
            status = "done" if args.action == "complete" else "cancelled"
            item = store.set_status(args.item_id.strip(), status)
            if item is None:
                return ToolResult.error(f"找不到承诺: {args.item_id}")
            return ToolResult(content=f"已{'完成' if status == 'done' else '取消'}：\n{_format_item(item)}")
        except CommitmentError as exc:
            return ToolResult.error(str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具边界统一转可读错误
            return ToolResult.error(f"承诺操作失败: {type(exc).__name__}: {exc}")

    return Tool(
        name="commitments",
        description=(
            "记录与管理用户的承诺/待办事项：add 记录（标题+到期时间），"
            "list 查看，complete 标记完成，cancel 取消。到期后系统会经"
            "通知门控提醒用户（免打扰时段延迟，urgent 穿透）。"
            "与 cron 的区别：cron 到点驱动 Agent 执行任务，commitments "
            "只是到期提醒用户本人。"
        ),
        params=CommitmentsIn,
        handler=handler,
        # 与 cron 工具同口径：状态不在 workspace 内，用 ui 声明；
        # 无声明会被权限策略 fail-closed 拒绝。
        capabilities=frozenset({"ui"}),
        source="builtin",
        expose="deferred",
        concurrency_safe=False,
    )


__all__ = [
    "STATUSES",
    "CommitmentError",
    "CommitmentStore",
    "CommitmentsIn",
    "build_commitments_tool",
    "check_due_commitments",
    "parse_due",
]
