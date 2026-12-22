"""通知门控：NO_REPLY 约定、内容指纹去重、免打扰延迟、优先级。

cron 结果、失败告警、异步任务主动推送、commitments 到期提醒都先过这里，
再投递到渠道 ``/notify``。渠道侧 ``channels/_shared.py`` 有同口径的纯函数
与 outbox 门控（渠道是独立进程、不能 import markbot）；发送侧门控是当前
真正生效的一道，渠道侧是第二道防线。

配置（``[notify]``，由 config 层声明；这里用 getattr 读取，缺省即默认）：
- ``enabled``：总开关，默认 True（关掉时只保留 NO_REPLY 约定）；
- ``quiet_start`` / ``quiet_end``：免打扰时段 ``"23:00"`` / ``"07:00"``
  （可跨夜；任一为空表示不启用）；
- ``dedupe_window_s``：相同内容去重窗口秒数，默认 3600，0 关闭；
- ``timezone``：免打扰时段的时区，默认本机时区。

优先级 ``urgent`` 穿透免打扰；``normal`` / ``low`` 在免打扰时段延迟到
时段结束再投递（延迟队列落 SQLite，由 cron 调度 tick 刷出，不另起调度器）。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("markbot.notify")

PRIORITIES = ("low", "normal", "urgent")
_NO_REPLY_TOKENS = frozenset({"NO_REPLY", "NO_REPLY.", "<NO_REPLY>", "[NO_REPLY]", "[[NO_REPLY]]"})


def is_no_reply(text: str) -> bool:
    """回复为 NO_REPLY / 空标记时不投递（模型表示「无需打扰用户」）。"""
    stripped = str(text or "").strip()
    return not stripped or stripped.upper() in _NO_REPLY_TOKENS


def fingerprint(chat_id: str, text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    return hashlib.sha256(f"{chat_id}\0{normalized}".encode()).hexdigest()


def normalize_priority(value: Any) -> str:
    priority = str(value or "normal").strip().lower()
    return priority if priority in PRIORITIES else "normal"


@dataclass(frozen=True)
class NotifySettings:
    enabled: bool = True
    quiet_start: str = ""
    quiet_end: str = ""
    dedupe_window_s: float = 3600.0
    timezone: str = ""
    urgent_bypasses_quiet_hours: bool = True
    max_per_hour: int = 0  # 每聊天每小时主动消息上限，0 = 不限（urgent 豁免）

    @classmethod
    def from_config(cls, config: Any) -> NotifySettings:
        """从 Config 对象 / dict 读取 [notify]；config 层未声明时用默认值。"""
        section: Any = None
        if isinstance(config, dict):
            section = config.get("notify")
        elif config is not None:
            section = getattr(config, "notify", None)
            if section is None:
                raw = getattr(config, "raw", None)
                if isinstance(raw, dict):
                    section = raw.get("notify")

        def get(name: str, default: Any) -> Any:
            if isinstance(section, dict):
                return section.get(name, default)
            return getattr(section, name, default) if section is not None else default

        try:
            window = float(get("dedupe_window_s", get("dedupe_window_seconds", 3600.0)))
        except (TypeError, ValueError):
            window = 3600.0
        quiet_start = str(get("quiet_start", "") or "").strip()
        quiet_end = str(get("quiet_end", "") or "").strip()
        if isinstance(section, dict) and not quiet_start:
            if section.get("quiet_hours_enabled"):
                quiet_start = str(section.get("quiet_hours_start") or "").strip()
                quiet_end = str(section.get("quiet_hours_end") or "").strip()
        return cls(
            enabled=bool(get("enabled", True)),
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            dedupe_window_s=max(0.0, window),
            timezone=str(get("timezone", "") or "").strip(),
            urgent_bypasses_quiet_hours=bool(
                get("urgent_bypasses_quiet_hours", True)
            ),
            max_per_hour=max(0, int(get("max_per_hour", 0) or 0)),
        )


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(value or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def quiet_until(
    settings: NotifySettings, now: datetime | None = None
) -> datetime | None:
    """当前处于免打扰时段时返回时段结束时刻，否则 None。"""
    start = _parse_hhmm(settings.quiet_start)
    end = _parse_hhmm(settings.quiet_end)
    if start is None or end is None or start == end:
        return None
    tz = None
    if settings.timezone:
        try:
            tz = ZoneInfo(settings.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            tz = None
    current = now or datetime.now(tz=tz)
    if tz is not None and current.tzinfo is not None:
        current = current.astimezone(tz)
    minutes = current.hour * 60 + current.minute
    start_m = start[0] * 60 + start[1]
    end_m = end[0] * 60 + end[1]
    if start_m < end_m:
        inside = start_m <= minutes < end_m
    else:  # 跨夜，如 23:00 -> 07:00
        inside = minutes >= start_m or minutes < end_m
    if not inside:
        return None
    until = current.replace(hour=end[0], minute=end[1], second=0, microsecond=0)
    if until <= current:
        until += timedelta(days=1)
    return until


@dataclass
class GateDecision:
    action: str  # deliver | suppress | defer
    reason: str = ""  # no_reply | duplicate | quiet_hours
    until: float | None = None  # defer 时的投递时刻（epoch 秒）
    reservation: str = ""  # deliver 时的去重预留指纹，失败时 release


class NotifyGate:
    """持久化门控状态：去重指纹 + 延迟队列（SQLite，跨进程重启不丢）。"""

    def __init__(self, store_path: Path | str, settings: NotifySettings | None = None):
        self.store_path = Path(store_path)
        self.settings = settings or NotifySettings()
        self._lock = threading.Lock()
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.store_path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS notify_sent ("
            "fingerprint TEXT PRIMARY KEY, chat_id TEXT NOT NULL, sent_at REAL NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS notify_delayed ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, "
            "chat_id TEXT NOT NULL, text TEXT NOT NULL, priority TEXT NOT NULL, "
            "next_at REAL NOT NULL, created_at REAL NOT NULL, "
            "reply_to TEXT, reply_in_thread INTEGER NOT NULL DEFAULT 0, "
            "state TEXT NOT NULL DEFAULT 'pending')"
        )
        self._conn.commit()

    @classmethod
    def for_home(cls, home: Path | str, config: Any = None) -> NotifyGate:
        return cls(Path(home) / "notify.db", NotifySettings.from_config(config))

    def admit(
        self,
        *,
        chat_id: str,
        text: str,
        priority: str = "normal",
        now: float | None = None,
    ) -> GateDecision:
        """判定一条主动消息：投递 / 抑制 / 延迟。

        deliver 时已预留去重指纹；发送失败须调用 :meth:`release`，
        否则重试会被自己的预留误判为重复。
        """
        moment = time.time() if now is None else now
        if is_no_reply(text):
            return GateDecision("suppress", reason="no_reply")
        if not self.settings.enabled:
            return GateDecision("deliver")
        priority = normalize_priority(priority)
        digest = fingerprint(chat_id, text)
        window = self.settings.dedupe_window_s
        with self._lock:
            if window > 0:
                row = self._conn.execute(
                    "SELECT sent_at FROM notify_sent WHERE fingerprint = ?", (digest,)
                ).fetchone()
                if row and moment - float(row[0]) < window:
                    return GateDecision("suppress", reason="duplicate")
            if (
                self.settings.max_per_hour > 0 and priority != "urgent"
            ):
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM notify_sent "
                    "WHERE chat_id = ? AND sent_at > ?",
                    (chat_id, moment - 3600),
                ).fetchone()
                if row and int(row[0]) >= self.settings.max_per_hour:
                    return GateDecision("suppress", reason="rate_limited")
            until = None
            if priority != "urgent" or not self.settings.urgent_bypasses_quiet_hours:
                quiet = quiet_until(
                    self.settings, datetime.fromtimestamp(moment).astimezone()
                )
                until = quiet.timestamp() if quiet else None
            if until is not None:
                # 延迟也记指纹：免打扰期间同内容重复触发只排一条
                self._record_locked(digest, chat_id, moment)
                return GateDecision("defer", reason="quiet_hours", until=until)
            self._record_locked(digest, chat_id, moment)
            self._prune_locked(moment)
            return GateDecision("deliver", reservation=digest)

    def _record_locked(self, digest: str, chat_id: str, moment: float) -> None:
        self._conn.execute(
            "INSERT INTO notify_sent(fingerprint, chat_id, sent_at) VALUES (?, ?, ?) "
            "ON CONFLICT(fingerprint) DO UPDATE SET sent_at = excluded.sent_at",
            (digest, chat_id, moment),
        )
        self._conn.commit()

    def _prune_locked(self, moment: float) -> None:
        horizon = max(self.settings.dedupe_window_s, 86400.0)
        self._conn.execute(
            "DELETE FROM notify_sent WHERE sent_at < ?", (moment - horizon,)
        )
        self._conn.execute(
            "DELETE FROM notify_delayed WHERE state != 'pending' AND created_at < ?",
            (moment - 7 * 86400,),
        )
        self._conn.commit()

    def release(self, decision: GateDecision) -> None:
        """投递失败时撤销去重预留，允许重试。"""
        if not decision.reservation:
            return
        with self._lock:
            self._conn.execute(
                "DELETE FROM notify_sent WHERE fingerprint = ?", (decision.reservation,)
            )
            self._conn.commit()

    # ------------------------------------------------------------ 延迟队列
    def enqueue_delayed(
        self,
        *,
        url: str,
        chat_id: str,
        text: str,
        until: float,
        priority: str = "normal",
        reply_to: str = "",
        reply_in_thread: bool = False,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO notify_delayed(url, chat_id, text, priority, next_at, "
                "created_at, reply_to, reply_in_thread) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    url, chat_id, text, normalize_priority(priority), float(until),
                    time.time(), reply_to or None, int(reply_in_thread),
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def due_delayed(self, now: float | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        moment = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, url, chat_id, text, priority, next_at, reply_to, "
                "reply_in_thread FROM notify_delayed "
                "WHERE state = 'pending' AND next_at <= ? ORDER BY next_at, id LIMIT ?",
                (moment, limit),
            ).fetchall()
        return [
            {
                "id": row[0], "url": row[1], "chat_id": row[2], "text": row[3],
                "priority": row[4], "next_at": row[5], "reply_to": row[6] or "",
                "reply_in_thread": bool(row[7]),
            }
            for row in rows
        ]

    def mark_delayed(self, item_id: int, *, ok: bool, retry_after_s: float = 300.0) -> None:
        with self._lock:
            if ok:
                self._conn.execute(
                    "UPDATE notify_delayed SET state = 'sent' WHERE id = ?", (item_id,)
                )
            else:
                self._conn.execute(
                    "UPDATE notify_delayed SET next_at = ? WHERE id = ?",
                    (time.time() + retry_after_s, item_id),
                )
            self._conn.commit()

    def flush_delayed(self, deliver: Any, now: float | None = None) -> int:
        """刷出到期的延迟消息；``deliver(item) -> bool`` 由调用方提供（含令牌）。"""
        sent = 0
        for item in self.due_delayed(now):
            try:
                ok = bool(deliver(item))
            except Exception:  # 单条失败不挡其余，稍后重试
                logger.exception("延迟通知投递失败 id=%s", item["id"])
                ok = False
            self.mark_delayed(item["id"], ok=ok)
            sent += int(ok)
        return sent


def gate_for_kernel(kernel: Any) -> NotifyGate | None:
    """从 Kernel 取 home/config 构造门控；取不到时返回 None（调用方直投）。"""
    home = getattr(kernel, "home", None)
    if home is None:
        return None
    try:
        return NotifyGate.for_home(home, getattr(kernel, "config", None))
    except Exception:  # 门控存储故障不能挡住通知本身
        logger.exception("通知门控初始化失败，本次直投")
        return None


__all__ = [
    "PRIORITIES",
    "GateDecision",
    "NotifyGate",
    "NotifySettings",
    "fingerprint",
    "gate_for_kernel",
    "is_no_reply",
    "normalize_priority",
    "quiet_until",
]
