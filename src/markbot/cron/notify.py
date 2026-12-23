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

from markbot.api.redaction import redact_secrets

logger = logging.getLogger("markbot.notify")

PRIORITIES = ("low", "normal", "urgent")
_NO_REPLY_TOKENS = frozenset({"NO_REPLY", "NO_REPLY.", "<NO_REPLY>", "[NO_REPLY]", "[[NO_REPLY]]"})
# 延迟/补投队列：失败指数退避，达到上限后进死信（state='dead'），避免永久占队列
MAX_DELAYED_ATTEMPTS = 5
DELAYED_RETRY_BASE_S = 60.0
DELAYED_RETRY_MAX_S = 3600.0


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


def _coerce_bool(value: Any, default: bool) -> bool:
    """严格解析配置里的布尔值：兼容 bool / 0-1 / "true"/"false"/"yes"/"no"/"on"/"off"。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return default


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
        if not quiet_start:
            # 原始 TOML / NotifyConfig 用 quiet_hours_enabled + quiet_hours_start/end
            quiet_enabled_raw = get("quiet_hours_enabled", None)
            quiet_enabled = (
                _coerce_bool(quiet_enabled_raw, False)
                if quiet_enabled_raw is not None
                else False
            )
            if quiet_enabled:
                quiet_start = str(get("quiet_hours_start", "") or "").strip()
                quiet_end = str(get("quiet_hours_end", "") or "").strip()
        try:
            max_per_hour = max(0, int(get("max_per_hour", 0) or 0))
        except (TypeError, ValueError):
            max_per_hour = 0
        return cls(
            enabled=_coerce_bool(get("enabled", True), True),
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            dedupe_window_s=max(0.0, window),
            timezone=str(get("timezone", "") or "").strip(),
            urgent_bypasses_quiet_hours=_coerce_bool(
                get("urgent_bypasses_quiet_hours", True), True
            ),
            max_per_hour=max_per_hour,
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
        # 多个组件（cron / TaskManager / 失败告警）各自打开同一个 notify.db：
        # busy_timeout 让并发写等锁而不是立刻报 database is locked，WAL 读写不互斥。
        self._conn = sqlite3.connect(
            self.store_path, timeout=10.0, check_same_thread=False, isolation_level=None
        )
        self._conn.execute("PRAGMA busy_timeout = 10000")
        try:
            self._conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as exc:
            logger.warning("通知门控切换 WAL 失败，继续使用默认日志模式: %s", exc)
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
            "state TEXT NOT NULL DEFAULT 'pending', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "last_error TEXT NOT NULL DEFAULT '')"
        )
        columns = {
            str(row[1])
            for row in self._conn.execute("PRAGMA table_info(notify_delayed)").fetchall()
        }
        if "attempts" not in columns:
            self._conn.execute(
                "ALTER TABLE notify_delayed ADD COLUMN "
                "attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_error" not in columns:
            self._conn.execute(
                "ALTER TABLE notify_delayed ADD COLUMN "
                "last_error TEXT NOT NULL DEFAULT ''"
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
            # 判定 + 预留必须在同一个写事务里：多个连接并发 admit 同一内容时，
            # 只有第一个看到未占用并放行，其余等锁后看到指纹被判重复。
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if window > 0:
                    row = self._conn.execute(
                        "SELECT sent_at FROM notify_sent WHERE fingerprint = ?", (digest,)
                    ).fetchone()
                    if row and moment - float(row[0]) < window:
                        self._conn.commit()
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
                        self._conn.commit()
                        return GateDecision("suppress", reason="rate_limited")
                until = None
                if priority != "urgent" or not self.settings.urgent_bypasses_quiet_hours:
                    quiet = quiet_until(
                        self.settings, datetime.fromtimestamp(moment).astimezone()
                    )
                    until = quiet.timestamp() if quiet else None
                if until is not None:
                    # 延迟也记指纹：免打扰期间同内容重复触发只排一条；
                    # reservation 供入队失败时 release，避免重试被自己判重。
                    self._record_locked(digest, chat_id, moment)
                    self._conn.commit()
                    return GateDecision(
                        "defer", reason="quiet_hours", until=until, reservation=digest
                    )
                self._record_locked(digest, chat_id, moment)
                self._prune_locked(moment)
                self._conn.commit()
                return GateDecision("deliver", reservation=digest)
            except BaseException:
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def _record_locked(self, digest: str, chat_id: str, moment: float) -> None:
        self._conn.execute(
            "INSERT INTO notify_sent(fingerprint, chat_id, sent_at) VALUES (?, ?, ?) "
            "ON CONFLICT(fingerprint) DO UPDATE SET sent_at = excluded.sent_at",
            (digest, chat_id, moment),
        )

    def _prune_locked(self, moment: float) -> None:
        horizon = max(self.settings.dedupe_window_s, 86400.0)
        self._conn.execute(
            "DELETE FROM notify_sent WHERE sent_at < ?", (moment - horizon,)
        )
        self._conn.execute(
            "DELETE FROM notify_delayed WHERE state != 'pending' AND created_at < ?",
            (moment - 7 * 86400,),
        )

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
                "reply_in_thread, attempts, last_error FROM notify_delayed "
                "WHERE state = 'pending' AND next_at <= ? ORDER BY next_at, id LIMIT ?",
                (moment, limit),
            ).fetchall()
        return [
            {
                "id": row[0], "url": row[1], "chat_id": row[2], "text": row[3],
                "priority": row[4], "next_at": row[5], "reply_to": row[6] or "",
                "reply_in_thread": bool(row[7]), "attempts": int(row[8] or 0),
                "last_error": row[9] or "",
            }
            for row in rows
        ]

    def mark_delayed(
        self,
        item_id: int,
        *,
        ok: bool,
        retry_after_s: float = DELAYED_RETRY_BASE_S,
        error: str = "",
        max_attempts: int = MAX_DELAYED_ATTEMPTS,
        now: float | None = None,
    ) -> str:
        """更新延迟消息状态；失败累计尝试次数并退避，超过上限进入死信。"""
        moment = time.time() if now is None else now
        detail = redact_secrets(str(error or ""))[:300]
        with self._lock:
            if ok:
                self._conn.execute(
                    "UPDATE notify_delayed SET state = 'sent', last_error = '' WHERE id = ?",
                    (item_id,),
                )
                self._conn.commit()
                return "sent"
            row = self._conn.execute(
                "SELECT attempts FROM notify_delayed WHERE id = ?", (item_id,)
            ).fetchone()
            attempts = int(row[0] if row else 0) + 1
            if max_attempts > 0 and attempts >= max_attempts:
                state = "dead"
                self._conn.execute(
                    "UPDATE notify_delayed SET state = ?, attempts = ?, last_error = ? "
                    "WHERE id = ?",
                    (state, attempts, detail, item_id),
                )
                logger.warning(
                    "延迟通知重试 %d 次仍失败，进入死信 id=%s error=%s",
                    attempts, item_id, detail,
                )
            else:
                state = "pending"
                self._conn.execute(
                    "UPDATE notify_delayed SET state = 'pending', attempts = ?, "
                    "last_error = ?, next_at = ? WHERE id = ?",
                    (attempts, detail, moment + max(0.0, float(retry_after_s)), item_id),
                )
            self._conn.commit()
        return state

    def flush_delayed(
        self,
        deliver: Any,
        now: float | None = None,
        *,
        max_attempts: int = MAX_DELAYED_ATTEMPTS,
        retry_base_s: float = DELAYED_RETRY_BASE_S,
        retry_max_s: float = DELAYED_RETRY_MAX_S,
    ) -> int:
        """刷出到期的延迟消息；``deliver(item) -> bool`` 由调用方提供（含令牌）。

        单条失败只影响自己：记录错误并按指数退避安排下次重试，达到
        ``max_attempts`` 后标为死信，不阻塞队列中其它消息。
        """
        sent = 0
        for item in self.due_delayed(now):
            error = ""
            try:
                ok = bool(deliver(item))
                if not ok:
                    error = "投递返回失败"
            except Exception as exc:  # 单条失败不挡其余，稍后重试
                logger.exception("延迟通知投递失败 id=%s", item["id"])
                error = f"{type(exc).__name__}: {exc}"
                ok = False
            attempts = int(item.get("attempts") or 0)
            delay = min(
                retry_max_s,
                retry_base_s * (2 ** min(attempts, 4)),
            ) if retry_base_s > 0 else 0.0
            self.mark_delayed(
                item["id"],
                ok=ok,
                retry_after_s=delay,
                error=error,
                max_attempts=max_attempts,
                now=now,
            )
            sent += int(ok)
        return sent


def gate_for_kernel(kernel: Any) -> NotifyGate | None:
    """从 Kernel 取 home/config 构造门控；失败返回 None，调用方必须 fail-closed。"""
    home = getattr(kernel, "home", None)
    if home is None:
        return None
    try:
        return NotifyGate.for_home(home, getattr(kernel, "config", None))
    except Exception:  # 门控存储故障时拒绝直投，不能绕过免打扰/去重
        logger.exception("通知门控初始化失败，拒绝直投（fail-closed）")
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
