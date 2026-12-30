"""长期记忆存储：原子写、容量上限、写后校验、路径白名单。

只允许两类落盘目标（相对 ``learned/``）：
- ``strategy/memory.md``：常驻记忆，每轮进入系统提示；
- ``memory/wiki/<slug>.md`` + ``memory/wiki/index.json``：按需检索的知识页。

每次写入都经过 ``schema.learned.allowed_path`` 白名单与容量检查，写后重新读盘
校验；校验失败会回滚到写入前的文本。日志只记录动作、路径、字符数与校验结果，
不记录记忆正文。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from functools import wraps
from pathlib import Path

from markbot.api.redaction import redact_secrets
from markbot.memory.lifespan import (
    LIFESPANS,
    annotate,
    mark_superseded,
    parse_date,
    review_days,
    split_meta,
)
from markbot.schema.learned import allowed_path
from markbot.schema.locking import learned_write_lock
from markbot.schema.trees import atomic_write_text, iter_tree_files

_logger = logging.getLogger("markbot.memory")

RESIDENT_REL = "strategy/memory.md"
WIKI_REL = "memory/wiki"
INDEX_REL = "memory/wiki/index.json"
RESIDENT_LIMIT = 6_000
WIKI_LIMIT = 8_000
INDEX_LIMIT = 2_000
SNIPPET_CHARS = 200

# --------------------------------------------------------------------- 配置
# 本模块只读配置，不定义配置键（键的声明在 config.py，A 线负责）。
# ``config`` 可为完整 Config 对象、memory 配置节对象，或等价 dict；
# 全部经 getattr/dict 安全读取，缺键即用默认值，无配置时行为与旧版一致。
# 读取的键（memory.*）：embedding_enabled / embedding_endpoint /
# embedding_model / embedding_api_key / embedding_timeout_s /
# vector_weak_threshold / vector_min_cosine / search_weights（dict，
# 子键见 _DEFAULT_WEIGHTS）/ max_fact_chars / journal_max_sessions /
# journal_max_days（后两键由 journal.py 读取）。

_DEFAULT_WEIGHTS = {
    "title_weight": 5.0,        # FTS5 BM25 标题列权重 / 词频降级标题倍数
    "phrase_title": 1.5,        # 查询短语命中标题的加分
    "phrase_body": 0.75,        # 查询短语命中正文的加分
    "coverage_floor": 0.4,      # 覆盖率合成：floor + (1-floor)*coverage
    "tf_weight": 0.3,           # 词频对数项系数
    "lifespan_permanent": 1.15,
    "lifespan_durable": 1.0,
    "lifespan_ephemeral": 0.85,
    "stale_weight": 0.7,        # 待复核降权
    "superseded_weight": 0.5,   # 已被新条目取代的旧条目降权
    "recency_weight": 0.1,      # 时效加成上限（+10%）
    "usage_weight": 0.15,       # usage 计数（命中/引用）加权系数
    "entity_boost": 1.2,        # 实体页（people/<name> 等）精确命中加成
}


def _cfg_section(config):
    """取 memory 配置节：完整配置取 .memory / ["memory"]，否则视为配置节本身。"""
    if config is None:
        return None
    if isinstance(config, dict):
        section = config.get("memory")
        return section if isinstance(section, (dict,)) or section is not None else config
    return getattr(config, "memory", config)


def cfg_get(config, name: str, default=None):
    """从 memory 配置节安全读一个键（对象 getattr / dict get，缺失用 default）。"""
    section = _cfg_section(config)
    if section is None:
        return default
    if isinstance(section, dict):
        value = section.get(name, default)
    else:
        value = getattr(section, name, default)
    return default if value is None else value


def _cfg_nested(config, section_name: str, name: str, default=None):
    """读 memory.<section_name>.<name>（A 线嵌套表，如 embedding/retrieval）。"""
    section = cfg_get(config, section_name, None)
    if section is None:
        return default
    value = section.get(name, default) if isinstance(section, dict) else getattr(
        section, name, default
    )
    return default if value is None else value


def _weights(config) -> dict[str, float]:
    raw = cfg_get(config, "search_weights", None)
    out = dict(_DEFAULT_WEIGHTS)
    # A 线 [memory.retrieval] 信号权重映射（search_weights 同名键优先）
    retrieval_map = {
        "recency_weight": "recency_weight",
        "importance_weight": "usage_weight",
    }
    for source_key, target_key in retrieval_map.items():
        value = _cfg_nested(config, "retrieval", source_key, None)
        try:
            if value is not None:
                out[target_key] = float(value)
        except (TypeError, ValueError):
            pass
    if raw is not None:
        for key in out:
            value = raw.get(key) if isinstance(raw, dict) else getattr(raw, key, None)
            try:
                if value is not None:
                    out[key] = float(value)
            except (TypeError, ValueError):
                pass
    return out


def _resolve_secret_ref(value: str) -> str:
    """``env:NAME`` 引用按现有 secret 机制语义解析；其余原样返回。"""
    text = str(value or "").strip()
    if text.startswith("env:"):
        return os.environ.get(text[4:].strip(), "")
    return text


# provenance 分级：verified_by 只允许这四类来源，不再默认写死 "user"。
# agent 经工具写入的事实是 agent 来源；只有用户明确确认过的才标 user。
PROVENANCE_KINDS = ("user", "agent", "consolidator", "tool")
_PROVENANCE_ALIASES = {"dream": "consolidator", "system": "tool", "model": "agent"}


def normalize_provenance(value: str) -> str:
    kind = _normalize(value).lower()
    kind = _PROVENANCE_ALIASES.get(kind, kind)
    return kind if kind in PROVENANCE_KINDS else "agent"


# 实体页约定：topic 用 ``people/<name>``、``projects/<name>`` 等前缀归组，
# 落盘 slug 为 ``people-<name>``（白名单不允许子目录），索引与检索保留分组。
ENTITY_GROUPS = ("people", "projects", "orgs", "places")


def parse_entity_topic(topic: str) -> tuple[str, str, str]:
    """返回 ``(group, entity, slug)``；无实体前缀时 group/entity 为空。"""
    raw = _normalize(topic)
    if "/" in raw:
        head, _, rest = raw.partition("/")
        group = head.strip().lower()
        entity = _normalize(rest)
        if group in ENTITY_GROUPS and entity:
            return group, entity, f"{group}-{_slug(entity)}"
    return "", "", _slug(raw)


_LOCK_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


@contextmanager
def _lock_for(path: Path):
    """进程内单文件锁：配合 ``os.replace`` 的原子性，避免并发写互相覆盖。"""
    key = str(path)
    with _LOCK_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:
        yield


def _learned_locked(method):
    """MemoryStore 的写入口：跨进程互斥（与优化器、整理器、回滚共用一把学习层写锁）。"""

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with learned_write_lock(self.root):
            return method(self, *args, **kwargs)

    return wrapper


def _clean_line(line: str) -> str:
    """去掉 bullet 前缀与行尾时效注释，得到可比较的正文。"""
    text = line.strip()
    while text[:2] in {"- ", "* ", "+ "}:
        text = text[2:].strip()
    return split_meta(text)[0]


def _normalize(text: str) -> str:
    return " ".join(str(text or "").split())


def _normalize_replaces(replaces: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """把 ``replaces`` 规范成去重后的旧内容片段列表；兼容单字符串与数组。"""
    if isinstance(replaces, str):
        raw = [replaces]
    elif isinstance(replaces, (list, tuple)):
        raw = [str(item) for item in replaces if item is not None]
    elif replaces is None:
        raw = []
    else:
        raw = [str(replaces)]
    out: list[str] = []
    for item in raw:
        needle = _normalize(item)
        if needle and needle not in out:
            out.append(needle)
    return out


def _is_bullet(line: str) -> bool:
    return line.lstrip().startswith(("- ", "* ", "+ "))


def _slug(topic: str) -> str:
    """把页名收敛为白名单字符；纯中文等无法转写的页名用稳定哈希兜底。"""
    raw = _normalize(topic).lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = "topic-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return slug[:60]


def _skill_slug(topic: str) -> str:
    """技能名遵循 Agent Skills 约定：只保留小写字母、数字与单个短横线。"""
    slug = _slug(topic).replace("_", "-")
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug[:64]


def _percent(used: int, limit: int) -> str:
    return f"{(used / limit * 100):.0f}%" if limit else "-"


def _short(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _dates(lifespan: str) -> tuple[str, str]:
    """返回 ``(更新日期, 复核期限)``；permanent 的复核期限为空串。"""
    now = datetime.now().astimezone().date()
    days = review_days(lifespan)
    review = "" if days is None else (now + timedelta(days=days)).isoformat()
    return now.isoformat(), review


def _new_page(slug: str, title: str, lifespan: str) -> list[str]:
    updated, review = _dates(lifespan)
    lifespan = lifespan if lifespan in {"permanent", "durable", "ephemeral"} else "durable"
    lines = ["---", f"topic: {slug}", f"lifespan: {lifespan}", f"updated_at: {updated}"]
    if review:
        lines.append(f"review_after: {review}")
    lines.extend(["---", f"# {title}", ""])
    return lines


def index_lines(entries: dict, *, today: str | None = None) -> list[str]:
    """wiki 索引注入上下文时的行格式；写入容量检查与渲染共用，保证两边口径一致。"""
    today = today or datetime.now().astimezone().date().isoformat()
    lines: list[str] = []
    for slug in sorted(entries):
        entry = entries.get(slug) or {}
        if not isinstance(entry, dict) or entry.get("indexed") is False:
            # 被容量整理移出索引的页面：正文仍在，memory_search 仍能检索到
            continue
        title = str(entry.get("title") or slug).strip()
        summary = str(entry.get("summary") or "").strip()
        review = str(entry.get("review_after") or "")
        mark = "（待复核）" if review and review <= today else ""
        lines.append(f"- {slug}{mark}: {summary or title}")
    return lines


def render_index(entries: dict, *, today: str | None = None) -> str:
    return "\n".join(index_lines(entries, today=today))


def _atomic_write(path: Path, text: str) -> None:
    atomic_write_text(path, text)


_PUNCT = re.compile(r"[\s，。；：、,.;:!?！？（）()\[\]【】\"'“”‘’·…-]+")
# 包含关系去重的最短长度：太短的片段（「中文」）容易误判
DEDUP_MIN_CHARS = 8
# replaces 模糊匹配：最短比较长度与相似度阈值。太短的条目（「用户偏好：回复用中文」）
# 只差一两个字，模糊匹配容易替换到相邻的同类条目，因此低于该长度不做模糊匹配。
FUZZY_MIN_CHARS = 12
FUZZY_MIN_RATIO = 0.75


def _canon(text: str) -> str:
    """比较用的规范形式：去掉空白与标点，统一大小写。"""
    return _PUNCT.sub("", str(text or "")).lower()


_NUMBER_RE = re.compile(r"\d+(?:[.,:/-]\d+)*%?")
_NEGATIONS = (
    "不要", "不能", "不可", "不许", "禁止", "没有", "没", "未", "无", "非", "不",
    "never", "not", "no", "without", "don't", "dont",
)


def _critical_tokens(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """数字/日期与否定词：模糊重述里这些不同就不是同一条事实。"""
    low = str(text or "").lower()
    numbers = tuple(sorted(_NUMBER_RE.findall(low)))
    negations = tuple(sorted({word for word in _NEGATIONS if word in low}))
    return numbers, negations


def _locate_replace(lines: list[str], needle: str) -> tuple[list[int], str, str]:
    """按 ``replaces`` 定位要替换的条目，返回 ``(行号, 校验 needle, state)``。

    三级匹配：原文片段 -> 忽略空白与标点 -> 模糊相似。任一级多命中都返回
    ``ambiguous`` 拒绝替换（旧实现会把多条一起删掉）；模糊级还要求数字/日期
    与否定词完全一致，且最佳与次佳不能接近，否则同样拒绝。
    """
    if not needle:
        return [], "", ""
    hits = [
        index
        for index, line in enumerate(lines)
        if _is_bullet(line) and needle in _clean_line(line)
    ]
    if len(hits) > 1:
        return hits, needle, "ambiguous"
    if hits:
        return hits, needle, ""
    canon = _canon(needle)
    if len(canon) < FUZZY_MIN_CHARS:
        return [], needle, ""
    relaxed = [
        index
        for index, line in enumerate(lines)
        if _is_bullet(line) and canon in _canon(_clean_line(line))
    ]
    if len(relaxed) > 1:
        return relaxed, needle, "ambiguous"
    if relaxed:
        return relaxed, _clean_line(lines[relaxed[0]]), ""
    scored: list[tuple[float, int]] = []
    needle_critical = _critical_tokens(needle)
    for index, line in enumerate(lines):
        if not _is_bullet(line):
            continue
        body = _clean_line(line)
        canon_body = _canon(body)
        if len(canon_body) < FUZZY_MIN_CHARS:
            continue
        if _critical_tokens(body) != needle_critical:
            continue
        scored.append((SequenceMatcher(None, canon, canon_body).ratio(), index))
    scored.sort(reverse=True)
    if scored and scored[0][0] >= FUZZY_MIN_RATIO:
        if (
            len(scored) > 1
            and scored[1][0] >= FUZZY_MIN_RATIO
            and scored[0][0] - scored[1][0] < 0.05
        ):
            return [scored[0][1], scored[1][1]], needle, "ambiguous"
        best = scored[0][1]
        return [best], _clean_line(lines[best]), ""
    return [], needle, ""


def _subject_of(text: str) -> str:
    """条目的主题段（首个冒号/逗号之前），矛盾预检的同主题判据。"""
    head = re.split(r"[：:，,；;]", str(text or ""), maxsplit=1)[0]
    return _canon(head)


def _find_conflicts(lines: list[str], fact: str) -> list[tuple[int, str]]:
    """矛盾预检：与新事实同主题但关键 token（数字/否定）不同的旧条目。

    先用 ``_locate_replace`` 排除「同一条事实的重述」（那走去重/替换），
    再按同主题段或高相似度找关键 token 不一致的旧条目——这类若静默
    共存，注入时两条互相矛盾的事实会同时进上下文。
    """
    hits, _needle, state = _locate_replace(lines, fact)
    if hits and state != "ambiguous":
        return []  # 已有同事实条目，交给去重逻辑
    fact_canon = _canon(fact)
    fact_critical = _critical_tokens(fact)
    fact_subject = _subject_of(fact)
    conflicts: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        if not _is_bullet(line):
            continue
        body = _clean_line(line)
        if not body or _canon(body) == fact_canon:
            continue
        if _critical_tokens(body) == fact_critical:
            continue  # 关键 token 相同：补充而非矛盾
        same_subject = (
            len(fact_subject) >= 2 and _subject_of(body) == fact_subject
        )
        similar = (
            len(fact_canon) >= FUZZY_MIN_CHARS
            and SequenceMatcher(None, fact_canon, _canon(body)).ratio() >= 0.72
        )
        if same_subject or similar:
            conflicts.append((index, body))
    return conflicts


def _merge_lines(
    lines: list[str],
    fact: str,
    replaces: str | list[str] | tuple[str, ...],
    lifespan: str = "durable",
    *,
    key: str = "",
    verified_by: str = "",
    sources: tuple[str, ...] | list[str] = (),
    project_rev: str = "",
    strict_replace: bool = True,
) -> tuple[list[str], list[str], str | list[str], str, list[str]]:
    """把一条事实并入行列表。

    返回 ``(新行, 被替换的旧行, needle, state, conflicts)``，state 为
    ``appended`` / ``replaced`` / ``same`` / ``missing`` / ``ambiguous``。
    ``replaces`` 可以是单个字符串或字符串数组（数组用于把多条旧条目合并成一条，
    每条都必须唯一命中，任一条缺失或模糊即拒绝，避免只删一半）；``key`` 按元数据
    冲突键定位。``strict_replace=False`` 时 ``replaces`` 未命中不再报错，按普通
    追加处理，避免离线整理因为一条对不上就整批回滚。
    """
    needles = _normalize_replaces(replaces)
    entry = f"- {annotate(fact, lifespan, key=key, verified_by=verified_by,
                          sources=sources, project_rev=project_rev)}"
    hit_indices: list[int] = []
    verify: list[str] = []
    missing = False
    for needle in needles:
        hits, matched, locate_state = _locate_replace(lines, needle)
        if locate_state == "ambiguous":
            return lines, [], matched or needle, "ambiguous", []
        if not hits:
            missing = True
            continue
        for index in hits:
            if index not in hit_indices:
                hit_indices.append(index)
        if matched and matched not in verify:
            verify.append(matched)
    needle_check: str | list[str] = (
        verify[0] if len(verify) == 1 else verify
    )
    if missing:
        if strict_replace:
            return lines, [], needle_check, "missing", []
        # 宽松模式不做部分替换，退回普通追加；避免只删掉数组里命中的那部分
        hit_indices = []
        verify = []
        needle_check = ""
    if not hit_indices and key:
        key_hits = [
            index
            for index, line in enumerate(lines)
            if _is_bullet(line) and split_meta(line.strip())[1].get("key") == key
        ]
        if len(key_hits) > 1:
            return lines, [], needle_check, "ambiguous", []
        if key_hits:
            hit_indices, needle_check = key_hits, ""
    if hit_indices:
        unique_hits = sorted(set(hit_indices))
        removed = [_clean_line(lines[index]) for index in unique_hits]
        dropped = set(unique_hits)
        kept = [line for index, line in enumerate(lines) if index not in dropped]
        kept.insert(min(unique_hits[0], len(kept)), entry)
        return kept, removed, needle_check, "replaced", []
    if any(_clean_line(line) == fact for line in lines):
        return lines, [], "", "same", []
    # 内容去重（ADR 0009）：规范化后相同、或新旧一方完整包含另一方时不重复追加。
    # 新事实更完整 -> 替换旧行（旧行进归档）；新事实只是旧行的一部分 -> 视为无变化。
    canon = _canon(fact)
    if len(canon) >= DEDUP_MIN_CHARS:
        for index, line in enumerate(lines):
            if not _is_bullet(line):
                continue
            body = _clean_line(line)
            other = _canon(body)
            if len(other) < DEDUP_MIN_CHARS:
                continue
            if other == canon or canon in other:
                return lines, [], "", "same", []
            if other in canon:
                kept = [*lines[:index], entry, *lines[index + 1 :]]
                return kept, [body], "", "replaced", []
    # 矛盾预检：无 replaces/key 命中时，同主题但关键 token 不同的旧条目
    # 不静默共存——旧条目标记 superseded，新条目 meta 记 supersedes 哈希，
    # 回执 conflicts 提示调用方（可用 replaces 做彻底替换）。
    conflicts = _find_conflicts(lines, fact)
    if conflicts:
        marked = list(lines)
        for index, _body in conflicts:
            marked[index] = mark_superseded(marked[index])
        digest = hashlib.sha1(conflicts[0][1].encode("utf-8")).hexdigest()[:12]
        entry = f"- {annotate(fact, lifespan, key=key, verified_by=verified_by, sources=sources, project_rev=project_rev, supersedes=digest)}"
        return [*marked, entry], [], "", "appended", [body for _i, body in conflicts]
    return [*lines, entry], [], "", "appended", []


_LIFESPAN_ORDER = {"ephemeral": 0, "durable": 1, "permanent": 2}
SHORT_SUMMARY_CHARS = 40


def fit_index(entries: dict, *, keep: str = "", limit: int | None = None) -> list[str]:
    """把索引的渲染结果压到 ``limit`` 以内，原地修改 ``entries``，返回所做整理的说明。

    顺序：先缩短最旧条目的摘要（短期 -> 长期 -> 永久，同类按更新时间从旧到新），
    仍超出再把最旧的非永久页面标记为 ``indexed: false``（页面正文不动）。
    ``keep`` 是本次写入的页面，不参与整理。永久页面只缩短摘要，不移出索引。
    """
    limit = INDEX_LIMIT if limit is None else limit
    notes: list[str] = []
    if len(render_index(entries)) <= limit:
        return notes

    def order(slug: str) -> tuple[int, str, str]:
        entry = entries.get(slug) or {}
        return (
            _LIFESPAN_ORDER.get(str(entry.get("lifespan") or "durable"), 1),
            str(entry.get("updated_at") or ""),
            slug,
        )

    candidates = sorted(
        (
            slug
            for slug, entry in entries.items()
            if slug != keep and isinstance(entry, dict) and entry.get("indexed") is not False
        ),
        key=order,
    )
    for slug in candidates:
        entry = entries[slug]
        summary = str(entry.get("summary") or "")
        if len(summary) > SHORT_SUMMARY_CHARS + 1:
            entry["summary"] = _short(summary, SHORT_SUMMARY_CHARS)
            notes.append(f"缩短摘要 {slug}")
        if len(render_index(entries)) <= limit:
            return notes
    for slug in candidates:
        entry = entries[slug]
        if str(entry.get("lifespan") or "durable") == "permanent":
            continue
        entry["indexed"] = False
        notes.append(f"移出索引 {slug}（正文保留，可用 memory_search 检索）")
        if len(render_index(entries)) <= limit:
            return notes
    return notes


def _meaningful_lines(lines: list[str]) -> list[str]:
    """去掉 frontmatter/标题/空行后还剩的正文行（判断页面是否已被删空）。"""
    out: list[str] = []
    in_front = bool(lines and lines[0].strip() == "---")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if in_front:
            if index > 0 and stripped == "---":
                in_front = False
            continue
        if stripped and not stripped.startswith("#"):
            out.append(line)
    return out


def _prune_json(value, needles: list[str]):
    """递归剪掉含任一 needle 的字符串/条目，返回 (新值, 删除数, 是否保留)。"""
    def contains(text: str) -> bool:
        return any(item in text for item in needles)

    if isinstance(value, str):
        return (None, 1, False) if contains(value) else (value, 0, True)
    if isinstance(value, dict):
        out, removed = {}, 0
        for key, item in value.items():
            if contains(str(key)):
                removed += 1
                continue
            pruned, count, keep = _prune_json(item, needles)
            removed += count
            if keep:
                out[key] = pruned
            elif count == 0:
                out[key] = item
        return out, removed, bool(out)
    if isinstance(value, list):
        out, removed = [], 0
        for item in value:
            pruned, count, keep = _prune_json(item, needles)
            removed += count
            if keep:
                out.append(pruned)
        return out, removed, bool(out)
    return value, 0, True


@dataclass
class Receipt:
    action: str
    ok: bool = False
    changed: bool = False
    path: str = ""
    written: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    verified: bool = False
    chars: int = 0
    message: str = ""
    # forget 未能删除的残留位置（如 session archive），只记路径不记原文
    remaining: list[str] = field(default_factory=list)
    # 写入时检出的矛盾旧条目（已标记 superseded）；非空表示不是静默共存
    conflicts: list[str] = field(default_factory=list)

    @property
    def archive_only(self) -> bool:
        """剩余命中是否全部来自只读 session 归档。

        ``forget`` 按设计不改写 session 归档（见 ADR 0007）；只要当前会话
        记录了这次调用，归档里就必然还能搜到该词。可写面清干净后这种残留
        属于预期提示，不是删除失败，工具层不应据此标成 is_error。
        """
        return bool(self.remaining) and all(
            str(item).startswith("sessions/") for item in self.remaining
        )

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "ok": self.ok,
            "changed": self.changed,
            "path": self.path,
            "written": list(self.written),
            "removed": list(self.removed),
            "verified": self.verified,
            "chars": self.chars,
            "message": self.message,
            "remaining": list(self.remaining),
            "conflicts": list(self.conflicts),
            "archive_only": self.archive_only,
        }


# --------------------------------------------------------------------- 检索
# 混合检索：常驻条目与 wiki 页进同一个候选池统一排序，不再「常驻先占满
# limit、wiki 只补剩余名额」。排序信号：SQLite FTS5 BM25（标题列加权）
# 为主，叠加查询词覆盖率、短语命中、lifespan 重要性与时效衰减。
#
# 索引方案：FTS5 索引只建在内存里、不落盘，并按文件 stamp 缓存复用。
# - learned/ 有路径白名单（schema.learned），.db 文件不在白名单内，
#   落盘会污染 tree_hash 并被快照整份复制；
# - 落盘索引含记忆原文，forget 真删除时还要额外同步清索引，漏清即残留；
#   内存缓存同理只活在进程内，forget/remember 后 stamp 变化即失效，
#   且写入口显式失效缓存，双保险保真删除语义；
# - 旧实现每查全语料读盘 + 两遍分词 + 现建索引，500 页量级每查秒级
#   并阻塞事件循环；现在 stamp（path, mtime_ns, size）未变时直接复用
#   docs 与 FTS 索引，分词只在建索引时做一遍，搜索 handler 走
#   ``search_async``（asyncio.to_thread）不阻塞事件循环。
# - 文件仍是唯一真相：任一文件变化（mtime_ns/size）下一次 search
#   必然重建，无过期索引。外部改写若伪造相同 mtime_ns+size 则无法
#   感知——本进程写入口另有显式失效，覆盖正常写入路径。
# FTS5 不可用（老 SQLite 无该模块等）时降级为同池的词频打分，排序
# 口径（覆盖率/标题/时效加权）保持一致。排序权重经
# ``memory.search_weights`` 配置（见 _DEFAULT_WEIGHTS），默认即旧口径。

# 测试与部署开关：置 False 可强制走词频降级路径
_FTS5_ENABLED = True
_TITLE_WEIGHT = _DEFAULT_WEIGHTS["title_weight"]
_CJK_RE = re.compile("[\\u3040-\\u30ff\\u3400-\\u4dbf\\u4e00-\\u9fff\\uf900-\\ufaff\\uac00-\\ud7af]")
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _search_tokens(text: str) -> list[str]:
    """检索分词：查询与文档共用同一预处理。

    拉丁/数字串按词切分；CJK 连续串切成单字 + 相邻二元组——中文没有
    空格分词，二元组让「中文回复」这类短语查询能命中且有区分度，单字
    保证单字查询也有召回（多字查询时单字命中不单独构成结果，见
    ``_significant_tokens`` 的过滤）。
    """
    tokens: list[str] = []
    for chunk in _WORD_RE.findall(str(text or "").lower()):
        run = ""
        run_cjk: bool | None = None

        def flush() -> None:
            if not run:
                return
            if run_cjk:
                tokens.extend(run)
                tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
            else:
                tokens.append(run)

        for char in chunk:
            is_cjk = bool(_CJK_RE.match(char))
            if run_cjk is None or is_cjk == run_cjk:
                run += char
                run_cjk = is_cjk
            else:
                flush()
                run, run_cjk = char, is_cjk
        flush()
    return tokens


def _significant_tokens(tokens: list[str]) -> list[str]:
    """决定「是否命中」的词：CJK 二元组与非 CJK 词；纯单字查询时退回单字。

    多字中文查询若只命中单个常用字（如「的」）不算命中，避免噪声结果
    挤占名额；二元组/词命中才算。
    """
    significant = [
        token
        for token in dict.fromkeys(tokens)
        if len(token) >= 2 or not _CJK_RE.match(token)
    ]
    return significant or list(dict.fromkeys(tokens))


# 中文同义扩展：查询含左词时把右词一并纳入检索（双向）。
# 只做小而稳的常用对，避免扩展把噪声带进结果；校准集见
# tests/test_v2_memory_calibration.py。
_SYNONYM_PAIRS = (
    ("电脑", "计算机"), ("手机", "移动电话"), ("回复", "答复"),
    ("偏好", "喜好"), ("部署", "发布"), ("备份", "存档"),
    ("密码", "口令"), ("邮件", "邮箱"), ("会议", "例会"),
    ("文档", "文件"), ("图片", "照片"), ("视频", "录像"),
    ("地址", "住址"), ("电话", "号码"), ("价格", "价钱"),
    ("便宜", "实惠"), ("快速", "迅速"), ("检查", "核查"),
    ("删除", "移除"), ("新建", "创建"), ("修改", "更改"),
    ("错误", "故障"), ("日志", "记录"), ("账号", "账户"),
    ("登录", "登陆"), ("孩子", "小孩"), ("老婆", "妻子"),
    ("老公", "丈夫"), ("妈妈", "母亲"), ("爸爸", "父亲"),
)
_SYNONYMS: dict[str, tuple[str, ...]] = {}
for _a, _b in _SYNONYM_PAIRS:
    _SYNONYMS[_a] = (*_SYNONYMS.get(_a, ()), _b)
    _SYNONYMS[_b] = (*_SYNONYMS.get(_b, ()), _a)


def _expand_query_tokens(query: str, tokens: list[str]) -> list[str]:
    """同义扩展后的查询分词（原词在前，扩展词去重追加）。"""
    extra: list[str] = []
    for word, synonyms in _SYNONYMS.items():
        if word in query:
            for synonym in synonyms:
                extra.extend(_search_tokens(synonym))
    return list(dict.fromkeys([*tokens, *extra]))


def _term_count(counter: Counter, term: str) -> int:
    """词频：非 CJK 词（≥3 字符）按前缀匹配，容忍英文词形变化与截断查询。"""
    if len(term) >= 3 and not _CJK_RE.match(term):
        return sum(count for token, count in counter.items() if token.startswith(term))
    return counter.get(term, 0)


@dataclass
class _SearchDoc:
    """统一候选池里的一条文档：常驻的一行，或一整页 wiki。"""

    source: str  # 兼容旧返回：memory / wiki
    kind: str  # resident / wiki
    path: str
    line: int
    title: str
    body: str
    # 标题列的索引文本（可含 slug 等别名）；展示用 title 保持干净
    title_text: str = ""
    snippet_lines: list[str] = field(default_factory=list)
    lifespan: str = "durable"
    updated_at: str = ""
    review_after: str = ""
    mtime: float = 0.0
    entity_group: str = ""  # people/projects/...（实体页归组）
    entity: str = ""
    superseded: bool = False
    title_counts: Counter = field(default_factory=Counter)
    body_counts: Counter = field(default_factory=Counter)
    # 分词只做一遍：计数与 FTS 索引文本共用同一份 token 序列
    title_joined: str = ""
    body_joined: str = ""
    canon_title: str = ""
    canon_body: str = ""
    doc_key: str = ""

    def __post_init__(self) -> None:
        title_tokens = _search_tokens(self.title_text or self.title)
        body_tokens = _search_tokens(self.body)
        self.title_counts = Counter(title_tokens)
        self.body_counts = Counter(body_tokens)
        self.title_joined = " ".join(title_tokens)
        self.body_joined = " ".join(body_tokens)
        self.canon_title = _canon(self.title)
        self.canon_body = _canon(self.body)
        # 内容寻址 id（路径+正文哈希），usage/向量索引共用，不含原文
        self.doc_key = hashlib.sha256(
            f"{self.path}\n{self.line}\n{self.title}\n{self.body}".encode()
        ).hexdigest()[:24]


def _build_fts_conn(docs: list[_SearchDoc]) -> sqlite3.Connection | None:
    """建内存 FTS5 索引（随 docs 一起按 stamp 缓存）；不可用返回 None。"""
    if not _FTS5_ENABLED or not docs:
        return None
    try:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.execute("CREATE VIRTUAL TABLE docs USING fts5(title, body)")
        conn.executemany(
            "INSERT INTO docs(rowid, title, body) VALUES (?, ?, ?)",
            [
                (index + 1, doc.title_joined, doc.body_joined)
                for index, doc in enumerate(docs)
            ],
        )
        return conn
    except sqlite3.Error as exc:
        _logger.warning("FTS5 不可用，记忆检索降级为词频排序 error=%s", exc)
        return None


def _fts5_base_scores(
    docs: list[_SearchDoc],
    query_tokens: list[str],
    *,
    title_weight: float = _TITLE_WEIGHT,
    conn: sqlite3.Connection | None = None,
) -> dict[int, float] | None:
    """FTS5 BM25 基础分（越大越相关）；FTS 不可用返回 None 走降级。"""
    if not _FTS5_ENABLED or not docs:
        return None
    match = " OR ".join(
        f'"{token}"*' if len(token) >= 3 and not _CJK_RE.match(token) else f'"{token}"'
        for token in dict.fromkeys(query_tokens)
    )
    own_conn = conn is None
    try:
        if own_conn:
            conn = _build_fts_conn(docs)
            if conn is None:
                return None
        rows = conn.execute(
            "SELECT rowid, bm25(docs, ?, ?) FROM docs WHERE docs MATCH ?",
            (title_weight, 1.0, match),
        ).fetchall()
    except sqlite3.Error as exc:
        _logger.warning("FTS5 查询失败，记忆检索降级为词频排序 error=%s", exc)
        return None
    finally:
        if own_conn and conn is not None:
            conn.close()
    # bm25() 返回负数，越小越相关
    return {rowid - 1: -rank for rowid, rank in rows}


def _tf_base_scores(
    docs: list[_SearchDoc], significant: list[str], *, title_weight: float = _TITLE_WEIGHT
) -> dict[int, float]:
    """降级路径：标题加权词频（对数压缩，避免重复堆词刷分）。"""
    scores: dict[int, float] = {}
    for index, doc in enumerate(docs):
        total = 0.0
        for term in significant:
            weighted = title_weight * _term_count(doc.title_counts, term) + _term_count(
                doc.body_counts, term
            )
            if weighted:
                total += math.log1p(weighted)
        if total > 0:
            scores[index] = total
    return scores


def _recency_weight(doc: _SearchDoc, today: date, amount: float = 0.1) -> float:
    """时效衰减：越新权重越高，上限 +amount，不压过相关性本身。"""
    updated = parse_date(doc.updated_at)
    if updated is None and doc.mtime:
        updated = datetime.fromtimestamp(doc.mtime).astimezone().date()
    if updated is None:
        return 1.0
    age_days = max(0, (today - updated).days)
    return 1.0 + amount * math.exp(-age_days / 180.0)


def _rank_search(
    docs: list[_SearchDoc],
    query: str,
    base_scores: dict[int, float],
    *,
    weights: dict[str, float] | None = None,
    usage: dict[str, dict] | None = None,
    significant: list[str] | None = None,
) -> list[dict]:
    """把基础分（BM25 或词频）与覆盖率/短语/重要性/时效/usage 合成排序。"""
    w = weights or _DEFAULT_WEIGHTS
    if significant is None:
        significant = _significant_tokens(
            _expand_query_tokens(query, _search_tokens(query))
        )
    phrase = _canon(query)
    today = datetime.now().astimezone().date()
    today_text = today.isoformat()
    hits: list[dict] = []
    for index, base in base_scores.items():
        doc = docs[index]
        matched = [
            term
            for term in significant
            if _term_count(doc.title_counts, term) or _term_count(doc.body_counts, term)
        ]
        if significant and not matched:
            continue  # 只有单字命中：噪声，不进结果
        coverage = len(matched) / len(significant) if significant else 1.0
        tf = sum(
            _term_count(doc.title_counts, term) + _term_count(doc.body_counts, term)
            for term in matched
        )
        floor = w["coverage_floor"]
        score = (
            max(base, 0.0) * (floor + (1.0 - floor) * coverage)
            + w["tf_weight"] * math.log1p(tf) * coverage
        )
        if len(phrase) >= 2:
            if phrase in doc.canon_title:
                score += w["phrase_title"]
            elif phrase in doc.canon_body:
                score += w["phrase_body"]
        score *= w.get(f"lifespan_{doc.lifespan}", 1.0)
        if doc.review_after and doc.review_after <= today_text:
            score *= w["stale_weight"]  # 待复核：降权但不隐藏
        if doc.superseded:
            score *= w["superseded_weight"]  # 已被取代：降权但可追溯
        score *= _recency_weight(doc, today, w["recency_weight"])
        if usage:
            counts = usage.get(doc.doc_key) or {}
            used = int(counts.get("hits") or 0) + 2 * int(counts.get("cites") or 0)
            if used:
                # 被反复命中/引用的条目更可能有用；对数压缩防马太效应失控
                score *= 1.0 + w["usage_weight"] * math.log1p(used)
        if doc.entity_group and (
            doc.entity_group in query.lower()
            or (doc.entity and doc.entity in query)
        ):
            score *= w["entity_boost"]
        if score <= 0:
            continue
        hits.append(
            {
                "source": doc.source,
                "path": doc.path,
                "line": doc.line,
                # snippet 延迟到最终结果再生成（全候选生成是主要成本之一）
                "text": "",
                "_matched": matched,
                "score": round(score, 4),
                "kind": doc.kind,
                "title": doc.title,
                "entity_group": doc.entity_group,
                "superseded": doc.superseded,
                "_doc_key": doc.doc_key,
            }
        )
    hits.sort(key=lambda hit: (-hit["score"], hit["path"], hit["line"]))
    return hits


def _search_snippet(doc: _SearchDoc, matched: list[str]) -> str:
    """片段：命中词最多的行（常驻即条目本身）；无行可挑时退回标题。"""
    best, best_hits = "", 0
    for line in doc.snippet_lines:
        low = line.lower()
        hits = sum(1 for term in matched if term in low)
        if hits > best_hits:
            best, best_hits = line, hits
    if not best and doc.snippet_lines:
        # 标题/向量命中而正文无词面命中：给首行正文而不是只给标题
        best = doc.snippet_lines[0]
    return _short(best or doc.title or doc.path, SNIPPET_CHARS)


def _prune_cron_tips(data, needles: list[str]):
    """清 jobs.json 里 tips 字段的命中行；返回 (新数据, 是否改动, 非tips命中数)。"""
    changed = False
    other_hits = 0

    def contains(text: str) -> bool:
        return any(item in text for item in needles)

    def walk(value):
        nonlocal changed, other_hits
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if key == "tips" and isinstance(item, str) and contains(item):
                    kept = [
                        line for line in item.splitlines() if not contains(line)
                    ]
                    out[key] = "\n".join(kept).strip()
                    changed = True
                else:
                    out[key] = walk(item)
            return out
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, str) and contains(value):
            other_hits += 1
        return value

    return walk(data), changed, other_hits


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _conflict_message(conflicts: list[str] | None) -> str:
    if not conflicts:
        return ""
    return (
        f"与 {len(conflicts)} 条已有条目矛盾，旧条目已标记 superseded（降权保留）；"
        "如需彻底替换请用 replaces 指明旧条目原文"
    )


@dataclass
class _CorpusCache:
    stamps: tuple
    docs: list[_SearchDoc]
    conn: sqlite3.Connection | None


# (learned 根, scope) -> 缓存。只存进程内存、不落盘；文件 stamp 变化或
# 本进程写入口显式失效时重建。条数有界，防多 home 长驻进程无界增长。
_CORPUS_CACHE: dict[tuple[str, str], _CorpusCache] = {}
_CORPUS_CACHE_LOCK = threading.Lock()
_CORPUS_CACHE_MAX = 4


def _invalidate_corpus_cache(root: Path) -> None:
    prefix = str(Path(root).resolve())
    with _CORPUS_CACHE_LOCK:
        for key in [k for k in _CORPUS_CACHE if k[0] == prefix]:
            entry = _CORPUS_CACHE.pop(key)
            if entry.conn is not None:
                entry.conn.close()


class MemoryStore:
    def __init__(
        self,
        learned_dir: Path,
        *,
        config=None,
        embedding_client=None,
    ) -> None:
        """``config`` 为完整配置或 memory 配置节（对象/dict 均可，getattr
        安全读取，见 cfg_get）；``embedding_client`` 为测试注入点：
        ``callable(list[str]) -> list[list[float]]``，生产走 httpx。"""
        self.root = Path(learned_dir)
        self.config = config
        self._embedding_client = embedding_client

    # ------------------------------------------------------------------ paths
    @property
    def resident_path(self) -> Path:
        return self.root / RESIDENT_REL

    @property
    def wiki_dir(self) -> Path:
        return self.root / WIKI_REL

    @property
    def index_path(self) -> Path:
        return self.root / INDEX_REL

    # ------------------------------------------------------------------ write
    @_learned_locked
    def remember(
        self,
        text: str,
        *,
        target: str = "memory",
        topic: str = "",
        replaces: str | list[str] | tuple[str, ...] = "",
        lifespan: str = "durable",
        key: str = "",
        verified_by: str = "agent",
        sources: tuple[str, ...] | list[str] = (),
        project_rev: str = "",
        session_id: str = "",
        strict_replace: bool = True,
        summary: str = "",
    ) -> Receipt:
        fact = _normalize(text)
        if not fact:
            return self._refuse("remember", "内容为空", "", session_id)
        if redact_secrets(fact) != fact:
            return self._refuse("remember", "疑似包含密钥，拒绝写入", "", session_id)
        # 写入门禁：单条长度上限（memory.max_fact_chars，默认 1000）
        try:
            max_fact = int(cfg_get(self.config, "max_fact_chars", 1000) or 1000)
        except (TypeError, ValueError):
            max_fact = 1000
        if max_fact > 0 and len(fact) > max_fact:
            return self._refuse(
                "remember",
                f"单条超出容量上限（{len(fact)}/{max_fact} 字符）：请拆成多条"
                "一句话事实，或把细节写到 target=wiki 页面、常驻只留摘要",
                "",
                session_id,
            )
        # ephemeral 是短期信息，不直入常驻（每轮注入）；去 wiki 页并带复核期
        if target != "wiki" and lifespan == "ephemeral":
            return self._refuse(
                "remember",
                "ephemeral 条目不直入常驻记忆：请用 target=wiki 并给 topic，"
                "或确认是长期事实后改 lifespan=durable/permanent",
                RESIDENT_REL,
                session_id,
            )
        origin = {
            "lifespan": lifespan,
            "key": _normalize(key),
            "verified_by": normalize_provenance(verified_by),
            "sources": tuple(str(item) for item in sources),
            "project_rev": _normalize(project_rev),
            "strict_replace": strict_replace,
        }
        if target == "wiki":
            if not _normalize(topic):
                return self._refuse("remember", "target=wiki 需要 topic", "", session_id)
            return self._remember_wiki(
                fact, topic, replaces, origin, session_id, summary=summary
            )
        return self._remember_resident(fact, replaces, origin, session_id)

    @_learned_locked
    def compact_resident(
        self,
        entries: list[dict],
        *,
        limit: int | None = None,
        verified_by: str = "consolidator",
        session_id: str = "",
    ) -> Receipt:
        """用整理后的完整条目列表原子重写常驻记忆。

        供 Dream 的压缩轮使用：不依赖逐条 replaces 精确命中，改为整体压缩后
        一次性校验长度、写后回滚并归档被移除/改写的旧条目。正文完全一致的旧
        条目复用原行（保留原有元数据）；改写或合并出的条目重新生成元数据。
        """
        path = self.resident_path
        if not allowed_path(RESIDENT_REL):
            return self._refuse("compact", f"目标越界: {RESIDENT_REL}", RESIDENT_REL, session_id)
        cap = RESIDENT_LIMIT if limit is None else max(1, int(limit))
        try:
            max_fact = int(cfg_get(self.config, "max_fact_chars", 1000) or 1000)
        except (TypeError, ValueError):
            max_fact = 1000
        with _lock_for(path):
            try:
                old = self._read(path)
            except OSError as exc:
                return self._refuse("compact", f"读取失败: {exc}", RESIDENT_REL, session_id)

            old_rows: list[tuple[str, str, dict]] = []
            for line in old.splitlines():
                if not _is_bullet(line):
                    continue
                body = _clean_line(line)
                if body:
                    old_rows.append((line, body, split_meta(line)[1]))

            new_lines: list[str] = []
            used_old: set[int] = set()
            seen: set[str] = set()
            for item in entries or []:
                if not isinstance(item, dict):
                    return self._refuse("compact", "压缩条目格式无效", RESIDENT_REL, session_id)
                fact = _normalize(str(item.get("text") or ""))
                if not fact:
                    return self._refuse("compact", "压缩条目包含空内容", RESIDENT_REL, session_id)
                if fact in seen:
                    continue
                seen.add(fact)
                if redact_secrets(fact) != fact:
                    return self._refuse(
                        "compact", "疑似包含密钥，拒绝写入", RESIDENT_REL, session_id
                    )
                if max_fact > 0 and len(fact) > max_fact:
                    return self._refuse(
                        "compact",
                        f"单条超出容量上限（{len(fact)}/{max_fact} 字符）：请拆成多条"
                        "一句话事实，或把细节写到 target=wiki 页面、常驻只留摘要",
                        RESIDENT_REL,
                        session_id,
                    )
                lifespan = str(item.get("lifespan") or "").strip().lower()
                if lifespan and lifespan not in LIFESPANS:
                    lifespan = ""
                if lifespan == "ephemeral":
                    return self._refuse(
                        "compact",
                        "ephemeral 条目不能进入常驻记忆：请改写为永久/durable 条目",
                        RESIDENT_REL,
                        session_id,
                    )
                key = _normalize(item.get("key") or "")

                match_index = next(
                    (
                        index
                        for index, (_line, body, _meta) in enumerate(old_rows)
                        if index not in used_old and body == fact
                    ),
                    None,
                )
                if match_index is not None:
                    old_line, _body, old_meta = old_rows[match_index]
                    old_lifespan = str(old_meta.get("lifespan") or "durable")
                    old_key = str(old_meta.get("key") or "")
                    if (not lifespan or lifespan == old_lifespan) and (
                        not key or key == old_key
                    ):
                        new_lines.append(old_line)
                        used_old.add(match_index)
                        continue
                    used_old.add(match_index)

                final_lifespan = lifespan or "durable"
                sources: tuple[str, ...] = ()
                raw_sources = item.get("sources")
                if isinstance(raw_sources, (list, tuple)):
                    sources = tuple(str(part) for part in raw_sources if str(part).strip())
                new_lines.append(
                    "- "
                    + annotate(
                        fact,
                        final_lifespan,
                        verified_by=verified_by,
                        sources=sources,
                        key=key,
                    )
                )

            if not new_lines and old_rows:
                return self._refuse(
                    "compact", "压缩结果为空，拒绝清空常驻记忆", RESIDENT_REL, session_id
                )
            new_text = "\n".join(new_lines).rstrip("\n") + "\n"
            if len(new_text) > cap:
                return self._refuse(
                    "compact",
                    f"压缩结果仍超出容量（{len(new_text)}/{cap} 字符）：请继续合并压缩或改写 wiki",
                    RESIDENT_REL,
                    session_id,
                )
            if new_text == old:
                return Receipt(
                    "compact",
                    ok=True,
                    changed=False,
                    path=RESIDENT_REL,
                    verified=True,
                    chars=len(new_text),
                    message="压缩后内容无变化",
                )
            try:
                _atomic_write(path, new_text)
                written = self._read(path)
            except OSError as exc:
                self._restore(path, old)
                return self._refuse("compact", f"写入失败: {exc}", RESIDENT_REL, session_id)
            if written != new_text:
                self._restore(path, old)
                return self._refuse(
                    "compact", "写入后校验失败，已回滚", RESIDENT_REL, session_id
                )

            removed = [
                body
                for index, (_line, body, _meta) in enumerate(old_rows)
                if index not in used_old
            ]
            if removed:
                self._archive(removed, "常驻记忆压缩")
            _invalidate_corpus_cache(self.root)
            _logger.info(
                "记忆压缩 path=%s chars=%d→%d removed=%d verified=True session=%s",
                RESIDENT_REL,
                len(old),
                len(new_text),
                len(removed),
                session_id or "-",
            )
            return Receipt(
                "compact",
                ok=True,
                changed=True,
                path=RESIDENT_REL,
                removed=[_short(item) for item in removed],
                verified=True,
                chars=len(new_text),
                message=(
                    f"常驻记忆已压缩：{len(old_rows)} 条 → {len(new_lines)} 条，"
                    f"{len(old)} → {len(new_text)} 字符"
                ),
            )

    def _remember_resident(
        self,
        fact: str,
        replaces: str | list[str] | tuple[str, ...],
        origin: dict,
        session_id: str,
    ) -> Receipt:
        path = self.resident_path
        if not allowed_path(RESIDENT_REL):
            return self._refuse("remember", f"目标越界: {RESIDENT_REL}", RESIDENT_REL, session_id)
        with _lock_for(path):
            try:
                old = self._read(path)
            except OSError as exc:
                return self._refuse("remember", f"读取失败: {exc}", RESIDENT_REL, session_id)

            lines, removed, needle, state, conflicts = _merge_lines(
                old.splitlines(), fact, replaces, **origin
            )
            if state == "missing":
                return self._refuse(
                    "remember", "未找到要替换的旧内容", RESIDENT_REL, session_id
                )
            if state == "ambiguous":
                return self._refuse(
                    "remember",
                    "replaces 多处命中或模糊匹配不明确，拒绝替换（请给出更完整的旧条目原文）",
                    RESIDENT_REL,
                    session_id,
                )
            if state == "same":
                _logger.info(
                    "记忆无变化 path=%s session=%s", RESIDENT_REL, session_id or "-"
                )
                return Receipt(
                    "remember", ok=True, path=RESIDENT_REL, verified=True, chars=len(old),
                    message="无变化",
                )

            new_text = "\n".join(lines).rstrip("\n") + "\n"
            return self._commit(
                path,
                RESIDENT_REL,
                old,
                new_text,
                fact=fact,
                needle=needle,
                key=origin["key"],
                limit=RESIDENT_LIMIT,
                removed=removed,
                session_id=session_id,
                conflicts=conflicts,
            )

    def _remember_wiki(
        self,
        fact: str,
        topic: str,
        replaces: str | list[str] | tuple[str, ...],
        origin: dict,
        session_id: str,
        *,
        summary: str = "",
    ) -> Receipt:
        lifespan = origin["lifespan"]
        group, entity, slug = parse_entity_topic(topic)
        rel = f"{WIKI_REL}/{slug}.md"
        if not allowed_path(rel):
            return self._refuse("remember", f"目标越界: {rel}", rel, session_id)
        title = _normalize(topic)
        path = self.root / rel

        with _lock_for(path):
            try:
                old = self._read(path)
            except OSError as exc:
                return self._refuse("remember", f"读取失败: {exc}", rel, session_id)

            lines = old.splitlines() if old.strip() else _new_page(slug, title, lifespan)
            merged, removed, needle, state, conflicts = _merge_lines(
                lines, fact, replaces, **origin
            )
            if state == "missing":
                return self._refuse(
                    "remember", "未找到要替换的旧内容", rel, session_id
                )
            if state == "ambiguous":
                return self._refuse(
                    "remember",
                    "replaces 多处命中或模糊匹配不明确，拒绝替换（请给出更完整的旧条目原文）",
                    rel,
                    session_id,
                )
            if state == "same":
                return Receipt(
                    "remember", ok=True, path=rel, verified=True, chars=len(old),
                    message="无变化",
                )

            new_text = "\n".join(merged).rstrip("\n") + "\n"
            if len(new_text) > WIKI_LIMIT:
                return self._refuse(
                    "remember", f"页面超出容量（{len(new_text)}/{WIKI_LIMIT} 字符）", rel, session_id
                )

            updated, review = _dates(lifespan)
            # 页锁 -> 索引锁：所有 wiki 写路径保持同一顺序，避免死锁
            with _lock_for(self.index_path):
                index = self._read_index()
                previous = dict(index)
                old_entry = index.get(slug) if isinstance(index.get(slug), dict) else {}
                # summary 是页面级摘要，不被最后一条 fact 覆盖：显式 summary
                # 优先；已有摘要保留，除非它正是被替换掉的旧事实；新页才用
                # 首条 fact。其它已有字段（entity 等）一并保留不丢。
                old_summary = str(old_entry.get("summary") or "").strip()
                if _normalize(summary):
                    page_summary = _short(_normalize(summary))
                elif old_summary and not any(
                    old_summary in item or item in old_summary for item in removed
                ):
                    page_summary = old_summary
                else:
                    page_summary = _short(fact)
                entry = dict(old_entry)
                entry.update(
                    {
                        "title": title,
                        "summary": page_summary,
                        "updated_at": updated,
                        "review_after": review,
                        "lifespan": lifespan if lifespan in {"permanent", "durable", "ephemeral"} else "durable",
                        "verified_by": origin["verified_by"],
                        "source_sessions": list(origin["sources"])[:5],
                        "chars": len(new_text),
                        "indexed": True,
                    }
                )
                if group:
                    entry["entity_group"] = group
                    entry["entity"] = entity
                index[slug] = entry
                # 容量按「注入上下文的渲染结果」计算，而不是 index.json 的字节数：
                # JSON 带缩进与 title/日期/来源等元数据，旧口径下 4~5 页就把 2000 字符占满了。
                # 超出时不再拒绝写入（ADR 0009）：先缩短最旧条目的摘要，仍超出再把最旧的
                # 非永久页面移出索引（页面正文保留，memory_search 仍可检索）。
                fitted = fit_index(index, keep=slug)
                rendered = len(render_index(index))
                if rendered > INDEX_LIMIT:
                    topics = "、".join(sorted(previous)) or "（无）"
                    return self._refuse(
                        "remember",
                        f"记忆索引已满（注入 {rendered}/{INDEX_LIMIT} 字符，{len(previous)} 页），"
                        "且都是永久页面无法自动整理。"
                        f"不要原样重试：把内容并入已有主题（topic 取其一：{topics}），"
                        "或先用 memory_forget 删除过期页面",
                        rel,
                        session_id,
                    )
                index_text = self._dump_index(index)

                try:
                    _atomic_write(path, new_text)
                    if not self._page_ok(path, fact, needle, origin["key"]):
                        self._restore(path, old)
                        return self._refuse("remember", "写入后校验失败，已回滚", rel, session_id)
                    _atomic_write(self.index_path, index_text)
                except OSError as exc:
                    self._restore(path, old)
                    return self._refuse("remember", f"写入失败: {exc}", rel, session_id)

                verified = self._page_ok(path, fact, needle, origin["key"]) and slug in self._read_index()
                if not verified:
                    self._restore(path, old)
                    try:
                        _atomic_write(self.index_path, self._dump_index(previous))
                    except OSError as exc:
                        _logger.error("记忆索引回滚失败 path=%s error=%s", INDEX_REL, exc)
                    return self._refuse("remember", "索引校验失败，已回滚", rel, session_id)

            self._archive(removed, fact)
            _invalidate_corpus_cache(self.root)
            _logger.info(
                "记忆写入 path=%s chars=%d verified=%s session=%s fitted=%d",
                rel, len(new_text), verified, session_id or "-", len(fitted),
            )
            return Receipt(
                "remember",
                ok=True,
                changed=True,
                path=rel,
                written=[_short(f"- {fact}")],
                removed=[_short(item) for item in removed],
                verified=verified,
                chars=len(new_text),
                message="；".join(
                    part
                    for part in (
                        ("索引容量整理：" + "；".join(fitted)) if fitted else "",
                        _conflict_message(conflicts),
                    )
                    if part
                ),
                conflicts=[_short(item) for item in conflicts],
            )

    def _commit(
        self,
        path: Path,
        rel: str,
        old: str,
        new_text: str,
        *,
        fact: str,
        needle: str | list[str],
        key: str = "",
        limit: int,
        removed: list[str],
        session_id: str,
        conflicts: list[str] | None = None,
    ) -> Receipt:
        if len(new_text) > limit:
            return self._refuse(
                "remember",
                f"超出容量（{len(new_text)}/{limit} 字符）。"
                "请先用 replaces 合并/替换重复或过期的条目（或 forget 删除不需要的），再写入新内容；"
                "也可以把细节写到 target=wiki 的页面，常驻记忆只留一句摘要",
                rel,
                session_id,
            )
        try:
            _atomic_write(path, new_text)
        except OSError as exc:
            return self._refuse("remember", f"写入失败: {exc}", rel, session_id)

        verified = self._page_ok(path, fact, needle, key)
        if not verified:
            self._restore(path, old)
            return self._refuse("remember", "写入后校验失败，已回滚", rel, session_id)

        self._archive(removed, fact)
        _invalidate_corpus_cache(self.root)
        _logger.info(
            "记忆写入 path=%s chars=%d verified=%s session=%s",
            rel, len(new_text), verified, session_id or "-",
        )
        return Receipt(
            "remember",
            ok=True,
            changed=True,
            path=rel,
            written=[_short(f"- {fact}")],
            removed=[_short(item) for item in removed],
            verified=True,
            chars=len(new_text),
            message=_conflict_message(conflicts),
            conflicts=[_short(item) for item in conflicts or []],
        )

    @_learned_locked
    def forget(self, *, text: str = "", topic: str = "", session_id: str = "") -> Receipt:
        """删除长期记忆，按 ``text`` / ``topic`` 区分作用域。

        - ``text``：真删除内容，覆盖全部已知副本面。resident/wiki/index/archive/skills、
          learned 其余文件（tool_notes/strategy/sub_agents/manifest）、staging、记忆与
          优化器快照、optimizer 整树（runs/rejected/pending 等）、logs/interaction 与
          logs/runtime、cron/runs、cron/jobs.json 的 tips 字段、usage 计数与向量索引
          （无原文，同步删向量）都会按片段清理。
        - ``topic``：只删除精确匹配的 wiki 页、索引项与同名 skill；不再按子串扫描
          其他页面、常驻记忆、archive、日志或快照。短 topic（如 ``noca``）曾因全局
          ``contains`` 把其他页面的正文行删空并整页误删，这里保持页面级作用域。

        删除的原文不进 archive、不进回执（``removed`` 只记位置标签）。
        ``text`` 模式下清不掉的（如 session archive 原始会话、jobs.json 非 tips 字段）
        明确返回 ``ok=False`` 并在 ``remaining`` 列出残留；``verified`` 在写后复查干净时为 True。
        session archive 两种模式都只查不删，命中会如实返回。
        """
        topic = _normalize(topic)
        needle = _normalize(text)
        if not topic and not needle:
            return self._refuse("forget", "需要提供 text 或 topic", "", session_id)
        # topic-only 是页面级删除；显式给 text 时才走全副本内容清理。
        topic_only = bool(topic) and not needle
        slug = parse_entity_topic(topic)[2] if topic else ""
        needles = [item for item in dict.fromkeys([needle, topic, slug]) if item]
        home = self.root.parent
        # plan: (path, new_text or None=删除文件/目录, label)
        plan: list[tuple[Path, str | None, str]] = []
        deleted_pages: set[str] = set()

        def contains(value: str) -> bool:
            return any(item in value for item in needles)

        def plan_lines(path: Path, label: str, *, delete_if_hollow: bool) -> int:
            try:
                old = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return 0
            lines = old.splitlines()
            kept = [line for line in lines if not contains(line)]
            removed = len(lines) - len(kept)
            if not removed:
                return 0
            hollow = not _meaningful_lines(kept)
            if delete_if_hollow and hollow:
                plan.append((path, None, label))
            else:
                new_text = "\n".join(kept).rstrip("\n")
                plan.append((path, new_text + "\n" if new_text else "", label))
            return removed

        def already_planned(path: Path) -> bool:
            return any(
                path == planned or planned in path.parents
                for planned, _text, _label in plan
            )

        def plan_json_file(path: Path, label: str) -> None:
            """JSON 副本按结构剪枝；剪空删文件，解析失败退回逐行。"""
            if already_planned(path):
                return
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                plan_lines(path, label, delete_if_hollow=True)
                return
            pruned, removed_count, keep = _prune_json(data, needles)
            if not removed_count:
                return
            if not keep or pruned in ({}, [], {"candidates": []}):
                plan.append((path, None, label))
            else:
                plan.append(
                    (path, json.dumps(pruned, ensure_ascii=False, indent=2) + "\n", label)
                )

        def plan_tree(root: Path, label_prefix: str) -> None:
            """整树副本面：JSON 剪枝、文本逐行，删空的文件删除。"""
            if not root.exists():
                return
            for rel, path in iter_tree_files(root):
                if already_planned(path):
                    continue
                label = f"{label_prefix}/{rel}"
                if path.suffix == ".json":
                    plan_json_file(path, label)
                else:
                    plan_lines(path, label, delete_if_hollow=True)

        # 删除前记下命中 doc 的 key，事后同步清 usage/向量（两者只存哈希）
        try:
            docs = self._corpus("all").docs
        except Exception:  # noqa: BLE001 - 语料不可读时仍继续删文件面
            docs = []
        if topic_only:
            target_rel = f"{WIKI_REL}/{slug}.md"
            matching_doc_keys = {
                doc.doc_key for doc in docs if doc.path == target_rel
            }
        else:
            matching_doc_keys = {
                doc.doc_key
                for doc in docs
                if contains(doc.body) or contains(doc.title) or contains(doc.path)
            }

        # resident
        if not topic_only and self.resident_path.exists():
            plan_lines(self.resident_path, RESIDENT_REL, delete_if_hollow=False)
        # wiki pages + archive
        if self.wiki_dir.exists():
            for page in sorted(self.wiki_dir.glob("*.md")):
                rel = f"{WIKI_REL}/{page.name}"
                if topic and page.stem == slug:
                    plan.append((page, None, rel))
                    deleted_pages.add(page.stem)
                elif not topic_only and plan_lines(page, rel, delete_if_hollow=True):
                    if plan and plan[-1][0] == page and plan[-1][1] is None:
                        deleted_pages.add(page.stem)
            archive_dir = self.wiki_dir / "archive"
            if not topic_only and archive_dir.exists():
                for page in sorted(archive_dir.glob("*.md")):
                    plan_lines(
                        page, f"{WIKI_REL}/archive/{page.name}", delete_if_hollow=True
                    )
        # index entries
        index = self._read_index()

        def index_hit(key: str, entry: object) -> bool:
            if key in deleted_pages or (topic and key == slug):
                return True
            if topic_only:
                return False
            return contains(key) or (
                isinstance(entry, dict)
                and contains(
                    f"{entry.get('title') or ''} {entry.get('summary') or ''}"
                )
            )

        kept_index = {
            key: entry
            for key, entry in index.items()
            if not index_hit(key, entry)
        }
        if kept_index != index:
            plan.append((self.index_path, self._dump_index(kept_index), INDEX_REL))
        # skills: 整目录（名字/描述命中或删空）或逐行
        skills_dir = self.root / "skills"
        if skills_dir.exists():
            for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
                skill_md = skill_dir / "SKILL.md"
                whole = bool(topic and skill_dir.name == slug)
                if not whole and not topic_only and skill_md.exists():
                    try:
                        body = skill_md.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        body = ""
                    head = "\n".join(body.splitlines()[:12])
                    kept = [line for line in body.splitlines() if not contains(line)]
                    whole = (contains(head) and any(
                        line.startswith(("name:", "description:", "#"))
                        for line in body.splitlines()
                        if contains(line)
                    )) or (contains(body) and not _meaningful_lines(kept))
                if whole:
                    plan.append((skill_dir, None, f"skills/{skill_dir.name}"))
                    continue
                if topic_only:
                    continue
                for rel, path in iter_tree_files(skill_dir):
                    plan_lines(
                        path,
                        f"skills/{skill_dir.name}/{rel}",
                        delete_if_hollow=True,
                    )
        remaining: list[str] = []
        memory_home = home / "memory"
        if not topic_only:
            # staging（整理器候选计划等运行时暂存）：JSON 按结构剪枝，其余逐行
            plan_tree(home / "memory" / "staging", "memory/staging")
            # 索引损坏备份也可能含原文，一并清除
            if memory_home.exists():
                for backup in sorted(memory_home.glob("index-corrupt-*.json")):
                    if contains(backup.read_bytes().decode("utf-8", errors="ignore")):
                        plan.append((backup, None, f"memory/{backup.name}"))
            # 快照里是 learned/ 的整份副本：留着等于没删，整份快照一并清除
            for snapshots_root, label_prefix in (
                (home / "memory" / "snapshots", "memory/snapshots"),
                (home / "snapshots", "snapshots"),
            ):
                if not snapshots_root.exists():
                    continue
                for snap in sorted(p for p in snapshots_root.iterdir() if p.is_dir()):
                    if any(
                        contains(path.read_bytes().decode("utf-8", errors="ignore"))
                        for _rel, path in iter_tree_files(snap)
                    ):
                        plan.append((snap, None, f"{label_prefix}/{snap.name}"))

            # learned 其余副本：tool_notes / strategy 其它文件 / sub_agents /
            # manifest 等（已计划的 resident/wiki/skills 自动跳过）
            plan_tree(self.root, "learned")
            # optimizer 整树副本：runs / rejected / pending 及其它（副本保留
            # 上限归 D 线，这里只保证 forget 扫描面覆盖整树）
            plan_tree(home / "optimizer", "optimizer")
            # 交互/运行日志里的报文副本
            plan_tree(home / "logs" / "interaction", "logs/interaction")
            plan_tree(home / "logs" / "runtime", "logs/runtime")
            # cron 运行明细副本
            plan_tree(home / "cron" / "runs", "cron/runs")
            # home/memory 其余运行时文件（cursor/usage/失败状态等）
            if memory_home.exists():
                for path in sorted(memory_home.glob("*.json")):
                    if path.name.startswith("index-corrupt-"):
                        continue
                    plan_json_file(path, f"memory/{path.name}")
            # cron tips：只清 jobs.json 的 tips 字段；非 tips 字段命中
            # （如任务 prompt 本身）不擅自改任务定义，如实列 remaining。
            jobs_path = home / "cron" / "jobs.json"
            if jobs_path.exists():
                try:
                    jobs_data = json.loads(jobs_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    jobs_data = None
                if jobs_data is not None:
                    cleaned, tips_changed, other_hits = _prune_cron_tips(
                        jobs_data, needles
                    )
                    if tips_changed:
                        plan.append(
                            (
                                jobs_path,
                                json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n",
                                "cron/jobs.json:tips",
                            )
                        )
                    if other_hits:
                        remaining.append("cron/jobs.json（非 tips 字段）")
                elif contains(jobs_path.read_bytes().decode("utf-8", errors="ignore")):
                    remaining.append("cron/jobs.json（无法解析）")

        # session archive：只查不删，命中必须明确返回
        sessions = home / "sessions"
        if sessions.exists():
            for rel, path in iter_tree_files(sessions):
                try:
                    body = path.read_bytes().decode("utf-8", errors="ignore")
                except OSError:
                    continue
                if contains(body):
                    remaining.append(f"sessions/{rel}")
                    if len(remaining) >= 20:
                        break

        removed_labels: list[str] = []
        try:
            for path, new_text, label in plan:
                if new_text is None:
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink(missing_ok=True)
                else:
                    _atomic_write(path, new_text)
                removed_labels.append(label)
        except OSError as exc:
            _invalidate_corpus_cache(self.root)
            receipt = self._refuse(
                "forget", f"删除失败: {exc}", RESIDENT_REL, session_id
            )
            receipt.removed = removed_labels
            receipt.remaining = [
                label for _p, _t, label in plan[len(removed_labels):]
            ]
            return receipt
        _invalidate_corpus_cache(self.root)
        # usage / 向量同步清理：只存哈希，按命中 doc key 与存活 doc 对账
        try:
            live_keys = {doc.doc_key for doc in self._corpus("all").docs}
        except Exception:  # noqa: BLE001
            live_keys = set()
        usage = self._load_usage()
        kept_usage = {
            key: value
            for key, value in usage.items()
            if key not in matching_doc_keys and key in live_keys
        }
        if kept_usage != usage:
            self._save_usage(kept_usage)
            removed_labels.append("memory/usage.json")
        if self._vector_index_path.exists():
            vector_index = self._load_vector_index()
            entries = vector_index.get("entries") or {}
            if topic_only:
                kept_entries = {
                    key: entry
                    for key, entry in entries.items()
                    if key not in matching_doc_keys and key in live_keys
                }
            else:
                kept_entries = {
                    key: entry
                    for key, entry in entries.items()
                    if key not in matching_doc_keys
                    and key in live_keys
                    and not contains(str((entry or {}).get("path") or ""))
                }
            if kept_entries != entries:
                vector_index["entries"] = kept_entries
                try:
                    self._save_vector_index(vector_index)
                    removed_labels.append("vector_index/index.json")
                except OSError as exc:
                    remaining.append(f"vector_index/index.json（{exc}）")

        # 写后校验：可删范围内不应再有残留
        if topic_only:
            mutable_remaining: list[str] = []
            target_page = self.root / f"{WIKI_REL}/{slug}.md"
            if target_page.exists():
                mutable_remaining.append(f"{WIKI_REL}/{slug}.md")
            if slug in self._read_index():
                mutable_remaining.append(INDEX_REL)
            skill_dir = self.root / "skills" / slug
            if skill_dir.is_dir():
                mutable_remaining.append(f"skills/{slug}")
        else:
            mutable_remaining = [
                label
                for label, path in self._forget_scan_paths()
                if path.is_file()
                and contains(path.read_bytes().decode("utf-8", errors="ignore"))
            ]
        remaining.extend(mutable_remaining)
        changed = bool(removed_labels)
        first_path = (
            f"{WIKI_REL}/{slug}.md"
            if topic
            else (removed_labels[0] if removed_labels else RESIDENT_REL)
        )
        if remaining:
            session_part = [item for item in remaining if item.startswith("sessions/")]
            if session_part:
                message = (
                    f"已从长期记忆删除 {len(removed_labels)} 处，但 session archive "
                    "原始会话归档不能由 forget 删除，仍含该内容："
                    + "、".join(session_part[:5])
                )
            else:
                message = "删除后校验仍有残留：" + "、".join(remaining[:5])
            _logger.warning(
                "记忆删除未完全完成 removed=%d remaining=%d session=%s",
                len(removed_labels), len(remaining), session_id or "-",
            )
            return Receipt(
                "forget",
                ok=False,
                changed=changed,
                path=first_path,
                removed=removed_labels,
                verified=False,
                message=message,
                remaining=remaining,
            )
        if not changed:
            return Receipt(
                "forget",
                ok=True,
                path=first_path,
                verified=True,
                message="未找到匹配条目，未修改",
            )
        _logger.info(
            "记忆删除 removed=%d session=%s", len(removed_labels), session_id or "-"
        )
        return Receipt(
            "forget",
            ok=True,
            changed=True,
            path=first_path,
            removed=removed_labels,
            verified=True,
            message=f"已真删除 {len(removed_labels)} 处（未归档原文）",
        )

    def _forget_scan_paths(self) -> list[tuple[str, Path]]:
        """``forget(text=...)`` 可删范围内的文件（写后校验用），与删除覆盖面一致。

        cron/jobs.json 不在此列：非 tips 字段命中已单独列 remaining，
        tips 清理结果由计划本身保证；其余面全扫描复查。
        ``forget(topic=...)`` 不做全库子串扫描，改在调用处按目标页/索引/技能精确复查。
        """
        home = self.root.parent
        out: list[tuple[str, Path]] = []
        for root, prefix in (
            (self.root, "learned"),
            (home / "memory", "memory"),
            (home / "optimizer", "optimizer"),
            (home / "logs" / "interaction", "logs/interaction"),
            (home / "logs" / "runtime", "logs/runtime"),
            (home / "cron" / "runs", "cron/runs"),
            (home / "vector_index", "vector_index"),
        ):
            for rel, path in iter_tree_files(root):
                # 快照整份删除已在计划内；残留快照由下方整树扫描覆盖
                out.append((f"{prefix}/{rel}", path))
        for snapshots_root, prefix in (
            (home / "snapshots", "snapshots"),
        ):
            for rel, path in iter_tree_files(snapshots_root):
                out.append((f"{prefix}/{rel}", path))
        return out

    # ------------------------------------------------------------------- read
    def search(self, query: str, *, limit: int = 5, scope: str = "all") -> list[dict]:
        """混合检索常驻记忆与 wiki：同一候选池统一排序；sessions 由 ``journal`` 负责。

        返回结构兼容旧版（``source``/``path``/``line``/``text``），另加
        ``score``（越大越相关）、``kind``（resident/wiki）与 ``title``。
        docs 与 FTS 索引按文件 stamp 在内存缓存（不落盘），文件变化或
        本进程写入后自动失效；forget/remember 后立即生效。
        向量混合检索默认关（memory.embedding_enabled），开启后也只在
        FTS 弱命中/零命中时触发，失败降级为纯 FTS（见 _vector_hits）。
        """
        query_tokens = _search_tokens(query)
        if not query_tokens or limit <= 0:
            return []
        expanded = _expand_query_tokens(query, query_tokens)
        significant = _significant_tokens(expanded)
        weights = _weights(self.config)
        corpus = self._corpus(scope)
        docs = corpus.docs
        if not docs:
            return []
        with _CORPUS_CACHE_LOCK:
            base_scores = _fts5_base_scores(
                docs, expanded,
                title_weight=weights["title_weight"], conn=corpus.conn,
            )
        if base_scores is None:
            base_scores = _tf_base_scores(
                docs, significant, title_weight=weights["title_weight"]
            )
        usage = self._load_usage()
        hits = _rank_search(
            docs, query, base_scores,
            weights=weights, usage=usage, significant=significant,
        )
        hits = self._maybe_vector_fuse(query, docs, hits, limit)
        result = hits[:limit]
        self._record_usage(result)
        docs_by_key = {doc.doc_key: doc for doc in docs}
        for hit in result:
            doc = docs_by_key.get(hit.pop("_doc_key", ""))
            matched = hit.pop("_matched", [])
            if not hit["text"] and doc is not None:
                hit["text"] = _search_snippet(doc, matched)
        return result

    async def search_async(
        self, query: str, *, limit: int = 5, scope: str = "all"
    ) -> list[dict]:
        """异步入口：检索（含可能的 embedding 调用）放线程池，不阻塞事件循环。

        搜索 handler 应调用本方法而非同步 ``search``。
        """
        return await asyncio.to_thread(self.search, query, limit=limit, scope=scope)

    # ------------------------------------------------------------ corpus 缓存
    def _corpus_stamps(self, scope: str) -> tuple:
        stamps: list[tuple[str, int, int]] = []

        def stamp(path: Path) -> None:
            try:
                stat = os.stat(path)
                stamps.append((str(path), stat.st_mtime_ns, stat.st_size))
            except OSError:
                stamps.append((str(path), -1, -1))

        if scope in {"all", "memory"}:
            stamp(self.resident_path)
        if scope in {"all", "wiki"}:
            stamp(self.index_path)
            try:
                with os.scandir(self.wiki_dir) as entries:
                    pages = sorted(
                        entry.name for entry in entries if entry.name.endswith(".md")
                    )
            except OSError:
                pages = []
            for name in pages:
                stamp(self.wiki_dir / name)
        return tuple(stamps)

    def _corpus(self, scope: str) -> _CorpusCache:
        key = (str(self.root.resolve()), scope)
        stamps = self._corpus_stamps(scope)
        with _CORPUS_CACHE_LOCK:
            cached = _CORPUS_CACHE.get(key)
            if cached is not None and cached.stamps == stamps:
                return cached
        docs = self._search_docs(scope)
        conn = _build_fts_conn(docs)
        # 建索引期间文件若又变了，stamp 与 docs 可能不一致：以建后 stamp
        # 为准存入，下一次 search 发现不一致会重建，不会长期过期。
        entry = _CorpusCache(stamps=self._corpus_stamps(scope), docs=docs, conn=conn)
        with _CORPUS_CACHE_LOCK:
            old = _CORPUS_CACHE.pop(key, None)
            if old is not None and old.conn is not None:
                old.conn.close()
            _CORPUS_CACHE[key] = entry
            while len(_CORPUS_CACHE) > _CORPUS_CACHE_MAX:
                _old_key, evicted = next(iter(_CORPUS_CACHE.items()))
                del _CORPUS_CACHE[_old_key]
                if evicted.conn is not None:
                    evicted.conn.close()
        return entry

    # ------------------------------------------------------------------ usage
    @property
    def _usage_path(self) -> Path:
        # 放在 learned/ 之外（home/memory/），不进 tree_hash/快照；
        # 只存 doc_key 哈希与计数，不存原文，forget 时同步清理。
        return self.root.parent / "memory" / "usage.json"

    def _load_usage(self) -> dict[str, dict]:
        try:
            data = json.loads(self._usage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_usage(self, usage: dict[str, dict]) -> None:
        try:
            self._usage_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(
                self._usage_path,
                json.dumps(usage, ensure_ascii=False, sort_keys=True) + "\n",
            )
        except OSError as exc:
            _logger.warning("记忆 usage 写入失败 error=%s", exc)

    def _record_usage(self, hits: list[dict]) -> None:
        keys = [hit.get("_doc_key") for hit in hits if hit.get("_doc_key")]
        if not keys:
            return
        usage = self._load_usage()
        today = datetime.now().astimezone().date().isoformat()
        for key in keys:
            entry = usage.setdefault(key, {"hits": 0, "cites": 0})
            entry["hits"] = int(entry.get("hits") or 0) + 1
            entry["last"] = today
        self._save_usage(usage)

    def _record_usage_for_path(self, rel: str, *, cite: bool = False) -> None:
        """read_page 引用计数：按路径找到对应 doc 后记一次 cite。"""
        try:
            docs = self._corpus("all").docs
        except Exception:  # noqa: BLE001 - 计数失败不影响读取
            return
        usage = self._load_usage()
        changed = False
        for doc in docs:
            if doc.path == rel:
                entry = usage.setdefault(doc.doc_key, {"hits": 0, "cites": 0})
                field_name = "cites" if cite else "hits"
                entry[field_name] = int(entry.get(field_name) or 0) + 1
                changed = True
        if changed:
            self._save_usage(usage)

    def record_citation(self, topic_or_path: str) -> None:
        """外部引用一条记忆时记 cite（参与排序加权）。"""
        _group, _entity, slug = parse_entity_topic(topic_or_path)
        rel = topic_or_path if "/" in topic_or_path and topic_or_path.endswith(".md") else f"{WIKI_REL}/{slug}.md"
        self._record_usage_for_path(rel, cite=True)

    def _search_docs(self, scope: str) -> list[_SearchDoc]:
        """把常驻条目（逐行）与 wiki 页（整页）收进同一个候选池。"""
        docs: list[_SearchDoc] = []
        if scope in {"all", "memory"}:
            mtime = self._mtime_of(self.resident_path)
            resident = self._read_or_empty(self.resident_path)
            for number, line in enumerate(resident.splitlines(), start=1):
                text = _clean_line(line)
                if not text:
                    continue
                meta = split_meta(line.strip())[1]
                docs.append(
                    _SearchDoc(
                        source="memory",
                        kind="resident",
                        path=RESIDENT_REL,
                        line=number,
                        title=text.lstrip("# ").strip() if text.startswith("#") else "",
                        body=text,
                        snippet_lines=[text],
                        lifespan=str(meta.get("lifespan") or "durable"),
                        updated_at=str(meta.get("updated_at") or ""),
                        review_after=str(meta.get("review_after") or ""),
                        mtime=mtime,
                        superseded=bool(meta.get("superseded")),
                    )
                )
        if scope in {"all", "wiki"} and self.wiki_dir.exists():
            entries = self._index_entries_quiet()
            for page in sorted(self.wiki_dir.glob("*.md")):
                doc = self._wiki_search_doc(page, entries.get(page.stem))
                if doc is not None:
                    docs.append(doc)
        return docs

    def _wiki_search_doc(self, page: Path, entry) -> _SearchDoc | None:
        body = self._read_or_empty(page)
        if not body.strip():
            return None
        entry = entry if isinstance(entry, dict) else {}
        meta: dict[str, str] = {}
        title = ""
        lines: list[str] = []
        raw_lines = body.splitlines()
        in_front = bool(raw_lines and raw_lines[0].strip() == "---")
        for index, line in enumerate(raw_lines):
            stripped = line.strip()
            if in_front:
                if index > 0 and stripped == "---":
                    in_front = False
                elif ":" in stripped:
                    key, value = stripped.split(":", 1)
                    meta[key.strip()] = value.strip().strip("\"'")
                continue
            if stripped.startswith("# ") and not title:
                title = stripped[2:].strip()
                continue
            text = _clean_line(line)
            if text:
                lines.append(text)
        title = str(entry.get("title") or title or page.stem)
        group = str(entry.get("entity_group") or "")
        entity = str(entry.get("entity") or "")
        if not group:
            for candidate in ENTITY_GROUPS:
                if page.stem.startswith(candidate + "-"):
                    group, entity = candidate, page.stem[len(candidate) + 1:]
                    break
        return _SearchDoc(
            source="wiki",
            kind="wiki",
            path=f"{WIKI_REL}/{page.name}",
            line=0,
            title=title,
            title_text=f"{title} {page.stem} {group} {entity}",
            body="\n".join(lines),
            snippet_lines=lines,
            lifespan=str(entry.get("lifespan") or meta.get("lifespan") or "durable"),
            updated_at=str(entry.get("updated_at") or meta.get("updated_at") or ""),
            review_after=str(entry.get("review_after") or meta.get("review_after") or ""),
            mtime=self._mtime_of(page),
            entity_group=group,
            entity=entity,
        )


    # ------------------------------------------------------- 向量混合检索
    # opt-in，默认关（memory.embedding_enabled）。隐私代价：开启后，
    # 建索引时记忆正文、查询时查询文本会发送到配置的 embedding
    # endpoint——等同于把长期记忆交给该服务商处理，只应在信任该
    # endpoint（自托管或已签约服务）时开启。索引文件只存向量 +
    # doc_key（内容哈希）+ 路径/行号，不存原文，放在 learned/ 之外
    # 的 home/vector_index/，不进 tree_hash/快照；forget 时同步删
    # 向量，且因无原文靠构造免疫残留。无配置时行为与纯 FTS 完全一致，
    # 不创建任何文件；embedding 调用失败一律降级 FTS，不报错。
    @property
    def _vector_index_path(self) -> Path:
        return self.root.parent / "vector_index" / "index.json"

    def _embedding_settings(self) -> dict | None:
        # 扁平键（memory.embedding_enabled 等）与 A 线嵌套表
        # （memory.embedding.enabled 等）都认，扁平优先。
        enabled = cfg_get(self.config, "embedding_enabled", None)
        if enabled is None:
            enabled = _cfg_nested(self.config, "embedding", "enabled", False)
        if not enabled:
            return None
        endpoint = str(
            cfg_get(self.config, "embedding_endpoint", "")
            or _cfg_nested(self.config, "embedding", "endpoint", "")
            or ""
        ).strip()
        model = str(
            cfg_get(self.config, "embedding_model", "")
            or _cfg_nested(self.config, "embedding", "model", "")
            or ""
        ).strip()
        if self._embedding_client is None and not (endpoint and model):
            return None
        try:
            weak = float(cfg_get(self.config, "vector_weak_threshold", 1.0))
        except (TypeError, ValueError):
            weak = 1.0
        try:
            min_cosine = float(cfg_get(self.config, "vector_min_cosine", 0.2))
        except (TypeError, ValueError):
            min_cosine = 0.2
        try:
            timeout = float(
                cfg_get(self.config, "embedding_timeout_s", None)
                or _cfg_nested(self.config, "embedding", "timeout_s", 10.0)
            )
        except (TypeError, ValueError):
            timeout = 10.0
        try:
            batch_size = max(
                1, int(_cfg_nested(self.config, "embedding", "batch_size", 32))
            )
        except (TypeError, ValueError):
            batch_size = 32
        # RRF 两路权重：memory.retrieval.keyword_weight / vector_weight
        # （或扁平 embedding_weight）
        try:
            keyword_weight = float(
                _cfg_nested(self.config, "retrieval", "keyword_weight", 1.0)
            )
        except (TypeError, ValueError):
            keyword_weight = 1.0
        vector_weight_raw = cfg_get(self.config, "embedding_weight", None)
        if vector_weight_raw is None:
            vector_weight_raw = _cfg_nested(
                self.config, "retrieval", "vector_weight", 1.0
            )
        try:
            vector_weight = float(vector_weight_raw)
        except (TypeError, ValueError):
            vector_weight = 1.0
        return {
            "endpoint": endpoint,
            "model": model,
            "api_key": _resolve_secret_ref(
                str(
                    cfg_get(self.config, "embedding_api_key", "")
                    or _cfg_nested(self.config, "embedding", "api_key", "")
                    or ""
                )
            ),
            "weak_threshold": weak,
            "min_cosine": min_cosine,
            "timeout": timeout,
            "batch_size": batch_size,
            "keyword_weight": keyword_weight,
            "vector_weight": vector_weight,
        }

    def _embed(self, texts: list[str], settings: dict) -> list[list[float]]:
        """调 embedding 后端（OpenAI 兼容 /embeddings，httpx 零新依赖）。"""
        if self._embedding_client is not None:
            vectors = self._embedding_client(list(texts))
            return [[float(x) for x in vector] for vector in vectors]
        import httpx  # 已有依赖；懒导入，无向量配置时零成本

        endpoint = settings["endpoint"].rstrip("/")
        url = endpoint if endpoint.endswith("/embeddings") else endpoint + "/embeddings"
        headers = {"Content-Type": "application/json"}
        if settings["api_key"]:
            headers["Authorization"] = f"Bearer {settings['api_key']}"
        response = httpx.post(
            url,
            json={"model": settings["model"], "input": texts},
            headers=headers,
            timeout=settings["timeout"],
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        ordered = sorted(data, key=lambda item: int(item.get("index") or 0))
        return [[float(x) for x in item["embedding"]] for item in ordered]

    def _load_vector_index(self) -> dict:
        try:
            data = json.loads(self._vector_index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "entries": {}}
        if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
            return {"version": 1, "entries": {}}
        return data

    def _save_vector_index(self, index: dict) -> None:
        self._vector_index_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            self._vector_index_path,
            json.dumps(index, ensure_ascii=False, sort_keys=True) + "\n",
        )

    def _sync_vector_index(
        self, docs: list[_SearchDoc], settings: dict
    ) -> dict[str, list[float]]:
        """补齐缺失 doc 的向量、剪掉已不存在 doc 的条目，返回 key->向量。"""
        index = self._load_vector_index()
        entries: dict = index["entries"]
        live = {doc.doc_key: doc for doc in docs}
        stale = [key for key in entries if key not in live]
        for key in stale:
            del entries[key]
        missing = [doc for doc in docs if doc.doc_key not in entries]
        if missing:
            # 隐私：此处把缺失 doc 的正文发往 embedding endpoint（见上）
            texts = [f"{doc.title}\n{doc.body}"[:4000] for doc in missing]
            vectors: list[list[float]] = []
            batch = settings.get("batch_size") or 32
            for start in range(0, len(texts), batch):
                vectors.extend(self._embed(texts[start:start + batch], settings))
            if len(vectors) != len(missing):
                raise ValueError("embedding 返回数量与输入不一致")
            for doc, vector in zip(missing, vectors, strict=True):
                entries[doc.doc_key] = {
                    "path": doc.path,
                    "line": doc.line,
                    "kind": doc.kind,
                    "hash": doc.doc_key,
                    "vector": vector,
                }
        if missing or stale:
            index["model"] = settings["model"]
            self._save_vector_index(index)
        return {
            key: entry["vector"]
            for key, entry in entries.items()
            if isinstance(entry, dict) and entry.get("vector")
        }

    def _maybe_vector_fuse(
        self, query: str, docs: list[_SearchDoc], hits: list[dict], limit: int
    ) -> list[dict]:
        """FTS 弱命中/零命中才触发向量查询，RRF 融合；失败降级纯 FTS。"""
        settings = self._embedding_settings()
        if settings is None:
            return hits
        if hits and hits[0]["score"] >= settings["weak_threshold"]:
            return hits  # FTS 强命中：不花 embedding 成本
        try:
            vectors = self._sync_vector_index(docs, settings)
            if not vectors:
                return hits
            query_vector = self._embed([query], settings)[0]
        except Exception as exc:  # noqa: BLE001 - 向量是增强，失败不报错
            _logger.warning("向量检索失败，降级为 FTS error=%s", exc)
            return hits
        by_key = {doc.doc_key: doc for doc in docs}
        scored: list[tuple[float, str]] = []
        for key, vector in vectors.items():
            if key not in by_key:
                continue
            cosine = _cosine(query_vector, vector)
            if cosine >= settings["min_cosine"]:
                scored.append((cosine, key))
        scored.sort(reverse=True)
        vector_rank = {key: rank for rank, (_c, key) in enumerate(scored[: max(limit * 3, 10)])}
        if not vector_rank:
            return hits
        # RRF（k=60）：两路排名融合，不依赖两路分数尺度可比
        fused: dict[str, dict] = {}
        for rank, hit in enumerate(hits):
            entry = dict(hit)
            entry["_rrf"] = settings["keyword_weight"] / (60 + rank)
            fused[hit["_doc_key"]] = entry
        for key, rank in vector_rank.items():
            if key in fused:
                fused[key]["_rrf"] += settings["vector_weight"] / (60 + rank)
            else:
                doc = by_key[key]
                fused[key] = {
                    "source": doc.source,
                    "path": doc.path,
                    "line": doc.line,
                    "text": _search_snippet(doc, []),
                    "score": 0.0,
                    "kind": doc.kind,
                    "title": doc.title,
                    "entity_group": doc.entity_group,
                    "superseded": doc.superseded,
                    "_doc_key": key,
                    "_rrf": settings["vector_weight"] / (60 + rank),
                    "vector": True,
                }
        out = sorted(
            fused.values(),
            key=lambda hit: (-hit["_rrf"], hit["path"], hit["line"]),
        )
        for hit in out:
            hit["score"] = round(hit.pop("_rrf") * 100, 4)
        return out

    def _index_entries_quiet(self) -> dict:
        """只读解析 index.json（检索不触发损坏重建等写副作用）；失败按空处理。"""
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = data.get("entries") if isinstance(data, dict) else None
        return entries if isinstance(entries, dict) else {}

    @staticmethod
    def _mtime_of(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def skill_path(self, name: str) -> Path:
        return self.root / "skills" / _skill_slug(name) / "SKILL.md"

    def read_page(self, topic: str) -> dict:
        """读取 wiki 页正文（``topic`` 按 slug 归一）；空 ``topic`` 读常驻记忆。

        学习层对文件工具不开放，模型只能靠 ``memory_search`` 的片段拼凑整页内容，
        于是反复去 ``cat``/``read_file`` 被权限策略拒绝。这里提供唯一的整页读取入口。
        """
        if not _normalize(topic):
            text = self._read_or_empty(self.resident_path)
            return {"path": RESIDENT_REL, "topic": "", "text": text}
        _group, _entity, slug = parse_entity_topic(topic)
        rel = f"{WIKI_REL}/{slug}.md"
        path = self.root / rel
        if not allowed_path(rel) or not path.exists():
            return {"path": rel, "topic": slug, "text": ""}
        self._record_usage_for_path(rel, cite=True)
        return {"path": rel, "topic": slug, "text": self._read(path)}

    @staticmethod
    def skill_text(name: str, description: str, steps: list[str] | tuple[str, ...]) -> str:
        """技能文件正文的唯一渲染口径（整理器待审批提案与正式写入共用）。"""
        slug = _skill_slug(name)
        desc = _normalize(description)[:1024]
        clean_steps = [step for step in (_normalize(item) for item in steps) if step]
        title = _normalize(name) or slug
        # description 用 JSON 双引号字面量写进 frontmatter：YAML 1.2 是 JSON 的超集，
        # 这样描述里的 ``: ``、`` #``、引号与换行都不会被当成结构符（否则要么整段
        # frontmatter 解析失败，要么被 ``#`` 截断，技能从此进不了索引）。
        desc_yaml = json.dumps(desc, ensure_ascii=False)
        lines = ["---", f"name: {slug}", f"description: {desc_yaml}", "---", "", f"# {title}", ""]
        lines.extend(f"{index}. {step}" for index, step in enumerate(clean_steps, 1))
        return "\n".join(lines) + "\n"

    @_learned_locked
    def remember_skill(
        self,
        name: str,
        description: str,
        steps: list[str] | tuple[str, ...],
        *,
        session_id: str = "",
    ) -> Receipt:
        """写入可复用流程 ``skills/<name>/SKILL.md``（含 description frontmatter）。"""
        slug = _skill_slug(name)
        rel = f"skills/{slug}/SKILL.md"
        if not allowed_path(rel):
            return self._refuse("skill", f"目标越界: {rel}", rel, session_id)
        desc = _normalize(description)[:1024]
        clean_steps = [step for step in (_normalize(item) for item in steps) if step]
        if not desc:
            return self._refuse("skill", "缺少技能描述", rel, session_id)
        if not clean_steps:
            return self._refuse("skill", "缺少可执行步骤", rel, session_id)
        joined = "\n".join([_normalize(name), desc, *clean_steps])
        if redact_secrets(joined) != joined:
            return self._refuse("skill", "疑似包含密钥，拒绝写入", rel, session_id)

        text = self.skill_text(name, desc, clean_steps)
        if len(text) > WIKI_LIMIT:
            return self._refuse("skill", f"技能超出容量（{len(text)}/{WIKI_LIMIT}）", rel, session_id)

        path = self.root / rel
        with _lock_for(path):
            try:
                old = self._read(path)
            except OSError as exc:
                return self._refuse("skill", f"读取失败: {exc}", rel, session_id)
            if old == text:
                return Receipt("skill", ok=True, path=rel, verified=True, chars=len(text),
                               message="无变化")
            try:
                _atomic_write(path, text)
                restored = self._read(path)
            except OSError as exc:
                self._restore(path, old)
                return self._refuse("skill", f"写入失败: {exc}", rel, session_id)
            if restored != text:
                self._restore(path, old)
                return self._refuse("skill", "写入后校验失败，已回滚", rel, session_id)

        _invalidate_corpus_cache(self.root)
        _logger.info(
            "技能写入 path=%s steps=%d session=%s", rel, len(clean_steps), session_id or "-"
        )
        return Receipt(
            "skill",
            ok=True,
            changed=True,
            path=rel,
            written=[f"{len(clean_steps)} 步"],
            removed=[_short(old)] if old.strip() else [],
            verified=True,
            chars=len(text),
        )

    def status(self) -> dict:
        resident = self._read_or_empty(self.resident_path)
        pages = sorted(self.wiki_dir.glob("*.md")) if self.wiki_dir.exists() else []
        index = self._read_index()
        rendered = len(render_index(index))
        hidden = sorted(
            slug for slug, entry in index.items()
            if isinstance(entry, dict) and entry.get("indexed") is False
        )
        return {
            "resident": {
                "path": RESIDENT_REL,
                "chars": len(resident),
                "limit": RESIDENT_LIMIT,
                "usage": _percent(len(resident), RESIDENT_LIMIT),
            },
            "wiki": {
                "path": WIKI_REL,
                "pages": len(pages),
                "topics": [page.stem for page in pages],
            },
            "index": {
                "path": INDEX_REL,
                "entries": len(index),
                "limit": INDEX_LIMIT,
                "rendered_chars": rendered,
                "usage": _percent(rendered, INDEX_LIMIT),
                "unindexed": hidden,
            },
        }

    # ---------------------------------------------------------------- helpers
    def _refuse(self, action: str, reason: str, rel: str, session_id: str) -> Receipt:
        _logger.warning(
            "记忆操作被拒绝 action=%s reason=%s path=%s session=%s",
            action, reason, rel or "-", session_id or "-",
        )
        return Receipt(action, ok=False, path=rel, message=reason)

    @staticmethod
    def _read(path: Path) -> str:
        """读文件；不存在视为空文件，其他 IO 错误向上抛出。"""
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    def _read_or_empty(self, path: Path) -> str:
        try:
            return self._read(path)
        except OSError:
            return ""

    @staticmethod
    def _restore(path: Path, old: str) -> None:
        try:
            if old:
                _atomic_write(path, old)
            elif path.exists():
                path.unlink()
        except OSError as exc:
            _logger.error("记忆回滚失败 path=%s error=%s", path.name, exc)

    def _archive(self, removed: list[str], superseded_by: str) -> None:
        """把被替换/删除的旧事实留存到 ``memory/wiki/archive/``，不参与注入。

        归档失败只告警，不影响主写入；旧事实仍可从日志与快照追溯。
        """
        bodies = [body for body in removed if body.strip()]
        if not bodies:
            return
        month = datetime.now().astimezone().strftime("%Y-%m")
        rel = f"{WIKI_REL}/archive/superseded-{month}.md"
        if not allowed_path(rel):
            _logger.warning("记忆归档被拒绝 path=%s reason=gate", rel)
            return
        path = self.root / rel
        stamp = datetime.now().astimezone().date().isoformat()
        lines = [
            f"- {body} <!-- superseded_by: {_short(superseded_by, 80)};at={stamp} -->"
            for body in bodies
        ]
        with _lock_for(path):
            try:
                old = self._read_or_empty(path)
                head = "" if old.strip() else f"# 已替换记忆（{month}）\n"
                _atomic_write(path, head + old + "\n".join(lines) + "\n")
            except OSError as exc:
                _logger.warning("记忆归档失败 path=%s error=%s", rel, exc)
                return
        _logger.info("记忆归档 path=%s removed=%d", rel, len(bodies))

    @staticmethod
    def _page_ok(
        path: Path,
        fact: str,
        needle: str | list[str] | tuple[str, ...] = "",
        key: str = "",
    ) -> bool:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        bodies = [_clean_line(line) for line in lines if _is_bullet(line)]
        if fact not in bodies:
            return False
        needles = _normalize_replaces(needle)
        if needles:
            return all(
                body == fact
                for body in bodies
                if any(item in body for item in needles)
            )
        if key:
            keyed = [
                body
                for line, body in ((line, _clean_line(line)) for line in lines if _is_bullet(line))
                if split_meta(line)[1].get("key") == key
            ]
            return keyed == [fact]
        return True

    def read_index(self) -> dict:
        """读取 wiki 索引；损坏时备份原文件并按页面重建（见 ``_read_index``）。"""
        return self._read_index()

    def _read_index(self) -> dict:
        try:
            raw = self.index_path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            _logger.warning("记忆索引不可读，按页面重建 path=%s error=%s", INDEX_REL, exc)
            return self._rebuild_index()
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        entries = data.get("entries") if isinstance(data, dict) else None
        if isinstance(entries, dict):
            return entries
        # 损坏不能按空索引处理：下一次写入会把所有页面条目永久覆盖掉。
        # 先把原文件备份到 learned/ 外（不污染 tree_hash），再按页面重建并落盘。
        backup = self._backup_corrupt_index(raw)
        rebuilt = self._rebuild_index()
        try:
            _atomic_write(self.index_path, self._dump_index(rebuilt))
        except OSError as exc:
            _logger.error("记忆索引重建落盘失败 path=%s error=%s", INDEX_REL, exc)
        _logger.warning(
            "记忆索引损坏，已备份并按页面重建 backup=%s entries=%d",
            backup or "-", len(rebuilt),
        )
        return rebuilt

    def _backup_corrupt_index(self, raw: bytes) -> str:
        digest = hashlib.sha256(raw).hexdigest()[:12]
        dest = self.root.parent / "memory" / f"index-corrupt-{digest}.json"
        try:
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            return str(dest)
        except OSError as exc:
            _logger.error("记忆索引损坏备份失败 error=%s", exc)
            return ""

    def _rebuild_index(self) -> dict:
        """从 wiki 页面 frontmatter/标题/首条正文重建索引条目。"""
        entries: dict[str, dict] = {}
        if not self.wiki_dir.exists():
            return entries
        for page in sorted(self.wiki_dir.glob("*.md")):
            try:
                text = page.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta: dict[str, str] = {}
            title = page.stem
            summary = ""
            lines = text.splitlines()
            in_front = bool(lines and lines[0].strip() == "---")
            for index, line in enumerate(lines):
                stripped = line.strip()
                if in_front:
                    if index > 0 and stripped == "---":
                        in_front = False
                    elif ":" in stripped:
                        key, value = stripped.split(":", 1)
                        meta[key.strip()] = value.strip().strip("\"'")
                    continue
                if stripped.startswith("# ") and title == page.stem:
                    title = stripped[2:].strip() or title
                elif stripped and not summary:
                    summary = _short(_clean_line(line))
            lifespan = meta.get("lifespan") or "durable"
            entries[page.stem] = {
                "title": title,
                "summary": summary or title,
                "updated_at": meta.get("updated_at", ""),
                "review_after": meta.get("review_after", ""),
                "lifespan": lifespan if lifespan in {"permanent", "durable", "ephemeral"} else "durable",
                "verified_by": meta.get("verified_by", ""),
                "source_sessions": [],
                "chars": len(text),
            }
        return entries

    @staticmethod
    def _dump_index(entries: dict) -> str:
        return json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2) + "\n"

    @staticmethod
    def _today() -> str:
        return datetime.now().astimezone().strftime("%Y-%m-%d")


__all__ = [
    "INDEX_LIMIT",
    "INDEX_REL",
    "RESIDENT_LIMIT",
    "RESIDENT_REL",
    "WIKI_REL",
    "MemoryStore",
    "Receipt",
    "fit_index",
    "index_lines",
    "render_index",
]
