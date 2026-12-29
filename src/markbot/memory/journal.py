"""跨会话历史检索：直接扫描内核归档，不复制第二份事实。

事实来源是 ``~/.markbot/sessions/<id>/events.jsonl``，经 ``schema.session_log.SessionLog``
投影成「轨迹」与「压缩段」两个视图（旧归档没有事件日志时回退读 ``trajectory.jsonl`` /
``compacted.jsonl``）。检索只返回 ``session_id + 视图名 + 序号 + 片段``。

整理游标放在运行时私有目录 ``~/.markbot/memory/cursor.json``，不进入
``learned/``，避免污染 ``tree_hash`` 与晋升评估。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from markbot.api.redaction import redact_secrets
from markbot.schema.session_log import SessionLog
from markbot.schema.trees import atomic_write_text

_logger = logging.getLogger("markbot.memory")

CURSOR_REL = "memory/cursor.json"
SNIPPET_CHARS = 240
EXCERPT_CHARS = 3000
# 摘录只给模型看高密度文本：工具输出与工具参数只保留短预览，避免几 MB 的
# 被压缩原文/工具回显把单次整理切成数百次模型调用。
EXCERPT_TOOL_CHARS = 300
EXCERPT_ARGS_CHARS = 160
MAX_DONE_UNITS = 512


@dataclass(frozen=True)
class JournalHit:
    session_id: str
    source: str  # trajectory | compacted
    line: int
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "source": self.source,
            "line": self.line,
            "text": self.text,
        }


@dataclass
class SessionBatch:
    """一个待整理的会话及其已归档规模。"""

    session_id: str
    messages: int
    compactions: int
    ended: bool = False
    page: str = "trajectory.jsonl"


@dataclass(frozen=True)
class ExcerptChunk:
    """一个可独立结算的摘录分片：``digest`` 是分片正文的内容哈希。"""

    text: str
    digest: str


@dataclass
class Cursor:
    consumed: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_run: str = ""

    def advance(self, batches: Iterable[SessionBatch]) -> None:
        for batch in batches:
            entry = self.consumed.setdefault(batch.session_id, {})
            entry["messages"] = batch.messages
            entry["compactions"] = batch.compactions
            # done_units 保留下一次追加消息时继续跳过已处理分片；为空则删掉键，
            # 保持旧格式（只有 messages/compactions）兼容。
            if not entry.get("done_units"):
                entry.pop("done_units", None)

    def done_units(self, session_id: str) -> set[str]:
        entry = self.consumed.get(session_id) or {}
        return {str(item) for item in (entry.get("done_units") or ())}

    def mark_unit_done(self, session_id: str, digest: str) -> None:
        entry = self.consumed.setdefault(
            session_id, {"messages": 0, "compactions": 0}
        )
        units = [str(item) for item in (entry.get("done_units") or ())]
        if digest not in units:
            units.append(digest)
        if len(units) > MAX_DONE_UNITS:
            units = units[-MAX_DONE_UNITS:]
        entry["done_units"] = units

    def prune_units(self, session_id: str, keep: Iterable[str]) -> bool:
        """只保留仍属于当前摘录的分片哈希；返回是否有变化。"""
        entry = self.consumed.get(session_id)
        if not isinstance(entry, dict) or "done_units" not in entry:
            return False
        keep_set = set(keep)
        old = [str(item) for item in (entry.get("done_units") or ())]
        new = [item for item in old if item in keep_set]
        if new == old:
            return False
        if new:
            entry["done_units"] = new
        else:
            entry.pop("done_units", None)
            if not entry.get("messages") and not entry.get("compactions"):
                self.consumed.pop(session_id, None)
        return True


def cursor_path(home: Path) -> Path:
    return Path(home) / CURSOR_REL


def load_cursor(home: Path) -> Cursor:
    path = cursor_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Cursor()
    except (OSError, ValueError) as exc:
        _logger.warning("记忆游标不可读，按空游标处理 path=%s error=%s", path, exc)
        return Cursor()
    if not isinstance(data, dict):
        _logger.warning("记忆游标格式异常，按空游标处理 path=%s", path)
        return Cursor()
    consumed = data.get("consumed")
    clean: dict[str, dict[str, Any]] = {}
    if isinstance(consumed, dict):
        for key, value in consumed.items():
            if not isinstance(value, dict):
                continue
            entry: dict[str, Any] = {
                "messages": _count(value.get("messages")),
                "compactions": _count(value.get("compactions")),
            }
            raw_units = value.get("done_units")
            if isinstance(raw_units, list):
                units = list(
                    dict.fromkeys(
                        str(item) for item in raw_units if isinstance(item, str) and item
                    )
                )
                if units:
                    entry["done_units"] = units[-MAX_DONE_UNITS:]
            clean[str(key)] = entry
    return Cursor(consumed=clean, last_run=str(data.get("last_run") or ""))


def _count(value: Any) -> int:
    """游标里损坏的计数按 0 处理：宁可多整理一次，也不要卡死整个流程。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def save_cursor(home: Path, cursor: Cursor) -> None:
    payload = {
        "version": 2,
        "consumed": cursor.consumed,
        "last_run": cursor.last_run,
    }
    atomic_write_text(
        cursor_path(home), json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )


# journal 搜索限窗默认值：只扫最近 N 个会话 / 最近 D 天，避免会话
# 归档无限增长后每查全量扫描。可经 memory.journal_max_sessions /
# memory.journal_max_days 配置（getattr 安全读取，config.py 由 A 线
# 负责声明），或构造/调用参数覆盖；0 表示不限。
DEFAULT_MAX_SESSIONS = 100
DEFAULT_MAX_DAYS = 180


def _cfg_int(config, name: str, default: int) -> int:
    section = config
    if isinstance(config, dict):
        section = config.get("memory", config)
    elif config is not None:
        section = getattr(config, "memory", config)
    if section is None:
        return default
    value = section.get(name, default) if isinstance(section, dict) else getattr(
        section, name, default
    )
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Journal:
    def __init__(
        self,
        home: Path,
        *,
        config=None,
        max_sessions: int | None = None,
        max_days: int | None = None,
    ) -> None:
        self.home = Path(home)
        self.root = self.home / "sessions"
        self.max_sessions = (
            _cfg_int(config, "journal_max_sessions", DEFAULT_MAX_SESSIONS)
            if max_sessions is None
            else int(max_sessions)
        )
        self.max_days = (
            _cfg_int(config, "journal_max_days", DEFAULT_MAX_DAYS)
            if max_days is None
            else int(max_days)
        )

    # ------------------------------------------------------------------ scan
    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        max_sessions: int | None = None,
        max_days: int | None = None,
    ) -> list[JournalHit]:
        terms = [term.lower() for term in str(query or "").split() if term]
        if not terms:
            return []
        hits: list[JournalHit] = []
        for directory in self._session_dirs(
            window=True, max_sessions=max_sessions, max_days=max_days
        ):
            for source, rows in self._views(directory):
                for number, row in rows:
                    text = redact_secrets(_row_text(row))
                    if not text or not any(term in text.lower() for term in terms):
                        continue
                    hits.append(
                        JournalHit(
                            session_id=directory.name,
                            source=source,
                            line=number,
                            text=_snippet(text),
                        )
                    )
                    if len(hits) >= limit:
                        return hits
        return hits

    async def search_async(self, query: str, *, limit: int = 5) -> list[JournalHit]:
        """异步入口：归档扫描放线程池，不阻塞事件循环（handler 应调用它）。"""
        return await asyncio.to_thread(self.search, query, limit=limit)

    def scan_since(self, cursor: Cursor, *, max_sessions: int = 20) -> list[SessionBatch]:
        """返回相对游标有增量的会话；只有整批成功才应推进游标。"""
        batches: list[SessionBatch] = []
        for directory in self._session_dirs():
            counts = self._counts(directory)
            if counts is None:
                continue
            messages, compactions = counts
            if messages <= 0:
                continue
            seen = cursor.consumed.get(directory.name) or {}
            if (
                messages <= int(seen.get("messages") or 0)
                and compactions <= int(seen.get("compactions") or 0)
            ):
                continue
            batches.append(
                SessionBatch(
                    session_id=directory.name,
                    messages=messages,
                    compactions=compactions,
                    ended=_ended(directory),
                )
            )
            if len(batches) >= max_sessions:
                break
        return batches

    def _excerpt_lines(self, batch: SessionBatch) -> list[str]:
        directory = self.root / batch.session_id
        log = SessionLog(directory)
        # 摘录只用 trajectory：它已经带压缩摘要与当前尾部；compacted 是压缩时
        # 被移除的原始消息，与摘要语义重复且常有 MB 级工具回显，只在没有
        # trajectory 的旧归档里兜底。
        source = "trajectory"
        rows = log.trajectory()
        if not rows:
            source = "compacted"
            rows = log.compacted()
        lines: list[str] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            role = str(row.get("role") or source)
            text = redact_secrets(_excerpt_row_text(row, role)).strip()
            if not text:
                continue
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if digest in seen:
                continue
            seen.add(digest)
            lines.append(f"[{role}] {text}")
        return lines

    def excerpt(self, batch: SessionBatch, *, chars: int = EXCERPT_CHARS) -> str:
        """为整理器抽取会话文本（有上限，避免把整段历史塞进提示）。"""
        lines: list[str] = []
        used = 0
        for line in self._excerpt_lines(batch):
            if used + len(line) > chars:
                lines.append("…（已截断）")
                return "\n".join(lines)
            lines.append(line)
            used += len(line)
        return "\n".join(lines)

    def excerpt_chunk_units(self, batch: SessionBatch, *, chars: int) -> list[ExcerptChunk]:
        """把会话摘录切成带稳定摘要的分片，不丢任何一行；单行超长时按字符硬切。"""
        chars = max(100, int(chars))
        chunks: list[str] = []
        current: list[str] = []
        used = 0
        for line in self._excerpt_lines(batch):
            pieces = [line[i : i + chars] for i in range(0, len(line), chars)] or [line]
            for piece in pieces:
                extra = len(piece) + (1 if current else 0)
                if current and used + extra > chars:
                    chunks.append("\n".join(current))
                    current, used = [], 0
                    extra = len(piece)
                current.append(piece)
                used += extra
        if current:
            chunks.append("\n".join(current))
        return [
            ExcerptChunk(
                text=chunk,
                digest=hashlib.sha256(chunk.encode("utf-8")).hexdigest()[:16],
            )
            for chunk in chunks
        ]

    def excerpt_chunks(self, batch: SessionBatch, *, chars: int) -> list[str]:
        """把会话摘录切成每片不超过 ``chars`` 的分片，不丢任何一行。"""
        return [unit.text for unit in self.excerpt_chunk_units(batch, chars=chars)]

    # --------------------------------------------------------------- helpers
    def _session_dirs(
        self,
        *,
        window: bool = False,
        max_sessions: int | None = None,
        max_days: int | None = None,
    ) -> list[Path]:
        if not self.root.exists():
            return []
        dirs = [path for path in self.root.iterdir() if path.is_dir()]
        dirs.sort(key=_mtime, reverse=True)
        if not window:
            return dirs
        # 搜索限窗：最近 max_days 天内、至多 max_sessions 个会话（0=不限）。
        # scan_since（整理器）不走窗口，避免旧会话永远整理不到。
        days = self.max_days if max_days is None else int(max_days)
        count = self.max_sessions if max_sessions is None else int(max_sessions)
        if days > 0:
            cutoff = time.time() - days * 86400
            dirs = [path for path in dirs if _mtime(path) >= cutoff]
        if count > 0:
            dirs = dirs[:count]
        return dirs

    def _views(self, directory: Path) -> list[tuple[str, list[tuple[int, dict[str, Any]]]]]:
        """``[("trajectory", rows), ("compacted", rows)]``；序号从 1 开始，空视图省略。"""
        log = SessionLog(directory)
        views: list[tuple[str, list[tuple[int, dict[str, Any]]]]] = []
        for source, rows in (("trajectory", log.trajectory()), ("compacted", log.compacted())):
            if rows:
                views.append((source, list(enumerate(rows, start=1))))
        return views

    def _counts(self, directory: Path) -> tuple[int, int] | None:
        # 只整理已经归档过的会话：长驻会话的 events.jsonl 实时追加，没归档前不进入整理，
        # 与旧行为一致。归档的标志是 meta.json；旧归档只有 trajectory.jsonl（也是归档时写的）
        if not ((directory / "meta.json").is_file() or (directory / "trajectory.jsonl").is_file()):
            return None
        log = SessionLog(directory)
        messages = len(log.trajectory())
        if messages <= 0:
            return None
        return messages, len(log.compacted())


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _ended(directory: Path) -> bool:
    try:
        data = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(data, dict) and data.get("ended_at"))


def _rows(path: Path) -> Iterable[tuple[int, dict[str, Any]]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        _logger.warning("会话归档不可读 path=%s error=%s", path.name, exc)
        return
    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield number, row


def _row_count(path: Path) -> int:
    return sum(1 for _ in _rows(path))


def _row_text(row: dict[str, Any]) -> str:
    content = row.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    calls = row.get("tool_calls")
    if isinstance(calls, list):
        parts = [
            f"{call.get('name')}({json.dumps(call.get('arguments') or {}, ensure_ascii=False)})"
            for call in calls
            if isinstance(call, dict)
        ]
        return " ".join(parts).strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict)
        ]
        return " ".join(part for part in parts if part).strip()
    nested = row.get("messages")
    if isinstance(nested, list):
        return " ".join(
            _row_text(item) for item in nested if isinstance(item, dict)
        ).strip()
    return ""


def _snippet(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= SNIPPET_CHARS else flat[:SNIPPET_CHARS] + "…"


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"…[截断 {len(text) - limit} 字符]"


def _excerpt_row_text(row: dict[str, Any], role: str) -> str:
    """整理摘录用的一行文本：保留对话/摘要，裁剪工具回显与工具参数。"""
    parts: list[str] = []
    content = row.get("content")
    if isinstance(content, str) and content.strip():
        parts.append(content.strip())
    elif isinstance(content, list):
        text = _row_text(row)
        if text:
            parts.append(text)
    calls = row.get("tool_calls")
    if isinstance(calls, list):
        rendered: list[str] = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            args = json.dumps(call.get("arguments") or {}, ensure_ascii=False)
            rendered.append(f"{name}({_clip(args, EXCERPT_ARGS_CHARS)})")
        if rendered:
            parts.append(" ".join(rendered))
    text = " ".join(part for part in parts if part).strip()
    if not text:
        text = _row_text(row)
    if role == "tool":
        text = _clip(text, EXCERPT_TOOL_CHARS)
    return text


__all__ = [
    "CURSOR_REL",
    "DEFAULT_MAX_DAYS",
    "DEFAULT_MAX_SESSIONS",
    "Cursor",
    "ExcerptChunk",
    "Journal",
    "JournalHit",
    "SessionBatch",
    "cursor_path",
    "load_cursor",
    "save_cursor",
]
