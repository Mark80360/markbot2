"""ESP32 渠道 SQLite：设备会话映射、语音轮次与有序事件流。

所有事件按设备分频、以自增 seq 落库；设备用 ``after`` 游标长轮询，
断线重连后从游标续读。事件与轮次都按保留天数清理。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

TERMINAL_STATES = frozenset({"done", "error", "cancelled"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    turn_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    utterance_id TEXT NOT NULL,
    state TEXT NOT NULL,
    transcript TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(device_id, utterance_id)
);
CREATE INDEX IF NOT EXISTS idx_turns_device_created ON turns(device_id, created_at);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_device_seq ON events(device_id, seq);
CREATE TABLE IF NOT EXISTS sessions (
    device_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    # ------------------------------------------------------------ 轮次
    def create_turn(
        self, device_id: str, utterance_id: str, session_id: str
    ) -> tuple[dict[str, Any], bool]:
        """创建轮次；同设备同 utterance_id 返回原记录（重试幂等）。"""
        with self._cond:
            existing = self._conn.execute(
                "SELECT * FROM turns WHERE device_id = ? AND utterance_id = ?",
                (device_id, utterance_id),
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            now = time.time()
            turn_id = f"t{uuid.uuid4().hex[:16]}"
            self._conn.execute(
                "INSERT INTO turns(turn_id, device_id, utterance_id, state, session_id, "
                "created_at, updated_at) VALUES(?, ?, ?, 'transcribing', ?, ?, ?)",
                (turn_id, device_id, utterance_id, session_id, now, now),
            )
            self._conn.commit()
            record = self._conn.execute(
                "SELECT * FROM turns WHERE turn_id = ?", (turn_id,)
            ).fetchone()
            return dict(record), True

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._conn.execute(
                    "SELECT * FROM turns WHERE turn_id = ?", (turn_id,)
                ).fetchone()
            )

    def find_turn(self, device_id: str, utterance_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._conn.execute(
                    "SELECT * FROM turns WHERE device_id = ? AND utterance_id = ?",
                    (device_id, utterance_id),
                ).fetchone()
            )

    def active_turn(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(
                self._conn.execute(
                    "SELECT * FROM turns WHERE device_id = ? AND state NOT IN "
                    "('done','error','cancelled') ORDER BY created_at DESC, turn_id DESC LIMIT 1",
                    (device_id,),
                ).fetchone()
            )

    def unfinished_turns(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM turns WHERE state NOT IN ('done','error','cancelled') "
                "ORDER BY created_at"
            ).fetchall()
            return [dict(row) for row in rows]

    def update_turn(self, turn_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"transcript", "text", "error", "task_id", "session_id"}
        picked = {key: value for key, value in fields.items() if key in allowed}
        with self._cond:
            if picked:
                assigns = ", ".join(f"{key} = ?" for key in picked)
                values = [*picked.values(), time.time(), turn_id]
                self._conn.execute(
                    f"UPDATE turns SET {assigns}, updated_at = ? WHERE turn_id = ?",
                    values,
                )
                self._conn.commit()
            return self.get_turn(turn_id)

    def set_state(self, turn_id: str, state: str) -> bool:
        """切换非终态；已终态（完成/取消/错误）不再改，返回 False。"""
        with self._cond:
            cur = self._conn.execute(
                "UPDATE turns SET state = ?, updated_at = ? WHERE turn_id = ? "
                "AND state NOT IN ('done','error','cancelled')",
                (state, time.time(), turn_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def finish_turn(
        self, turn_id: str, state: str, *, text: str = "", error: str = ""
    ) -> bool:
        """原子落终态；只有第一次生效（取消与后台线程收尾竞争时只记一次）。"""
        if state not in TERMINAL_STATES:
            raise ValueError(f"not a terminal state: {state}")
        with self._cond:
            cur = self._conn.execute(
                "UPDATE turns SET state = ?, text = ?, error = ?, updated_at = ? "
                "WHERE turn_id = ? AND state NOT IN ('done','error','cancelled')",
                (state, text, error, time.time(), turn_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------ 会话
    def get_session(self, device_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM sessions WHERE device_id = ?", (device_id,)
            ).fetchone()
            return str(row["session_id"]) if row is not None else None

    def set_session(self, device_id: str, session_id: str) -> None:
        with self._cond:
            self._conn.execute(
                "INSERT INTO sessions(device_id, session_id, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(device_id) DO UPDATE SET session_id = excluded.session_id, "
                "updated_at = excluded.updated_at",
                (device_id, session_id, time.time()),
            )
            self._conn.commit()

    # ------------------------------------------------------------ 事件
    def add_event(self, device_id: str, kind: str, payload: dict[str, Any]) -> int:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._cond:
            cur = self._conn.execute(
                "INSERT INTO events(device_id, type, payload, created_at) VALUES(?, ?, ?, ?)",
                (device_id, kind, encoded, time.time()),
            )
            self._conn.commit()
            self._cond.notify_all()
            return int(cur.lastrowid or 0)

    def head_seq(self, device_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS head FROM events WHERE device_id = ?",
                (device_id,),
            ).fetchone()
            return int(row["head"] if row is not None else 0)

    def events_after(
        self, device_id: str, after: int, wait_s: float = 0.0, limit: int = 200
    ) -> list[dict[str, Any]]:
        """返回 seq > after 的事件；没有时最多长轮询 wait_s 秒。"""
        deadline = time.monotonic() + max(0.0, min(float(wait_s or 0), 30.0))
        with self._cond:
            while True:
                rows = self._conn.execute(
                    "SELECT seq, type, payload, created_at FROM events "
                    "WHERE device_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                    (device_id, int(after), max(1, int(limit))),
                ).fetchall()
                if rows:
                    return [
                        {
                            "seq": int(row["seq"]),
                            "type": str(row["type"]),
                            "ts": round(float(row["created_at"]), 3),
                            **json.loads(row["payload"]),
                        }
                        for row in rows
                    ]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._cond.wait(timeout=remaining)

    # ------------------------------------------------------------ 清理
    def prune(self, retention_days: float, now: float | None = None) -> dict[str, int]:
        cutoff = (time.time() if now is None else now) - max(1.0, retention_days) * 86400
        with self._cond:
            events = self._conn.execute(
                "DELETE FROM events WHERE created_at < ?", (cutoff,)
            ).rowcount
            turns = self._conn.execute(
                "DELETE FROM turns WHERE updated_at < ? AND state IN "
                "('done','error','cancelled')",
                (cutoff,),
            ).rowcount
            self._conn.commit()
            return {"events": max(0, events), "turns": max(0, turns)}
