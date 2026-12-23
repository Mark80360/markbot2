"""上下文压缩：超过字符预算时，把较早的消息摘要成一条锚点消息。

参考 Pi 的 compaction 策略：
- 保留最近一段原文，只压缩更早的前缀；
- 优先切在 user 边界；当前回合本身就超出预算时（长工具循环只有一条 user 消息），
  退到回合内的 assistant 边界——切在 assistant 前面不会拆散 tool call 与 tool result；
- 被移除的部分只剩上一次的摘要锚点时不压缩：那只是重新摘要一遍摘要，白花一次模型调用；
- 优先用模型生成结构化摘要，失败时退化为确定性摘要。

预算口径（v2）：每轮 payload 含固定开销（系统提示+工具定义，实测约 16,831
字符）。未配 context_window 时按 max_tokens=4096 估算的 trigger 只有 9,830，
小于固定开销本身，会恒压缩。因此预算下限 = 固定开销 x2，trigger 先扣固定
开销再按比例算历史额度；摘要输入/输出都有封顶。context-too-long 的识别与
压缩重发接口：is_context_overflow(exc) + Compactor.compact(force=True) /
compact_for_overflow()，供 loop 在 provider 溢出时压缩后重发一次。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from markbot.api.redaction import redact_secrets
from markbot.kernel.providers.base import Provider, is_context_overflow
from markbot.kernel.session import COMPACTION_PREFIX, COMPACTION_SUFFIX, Session
from markbot.schema.locking import learned_write_lock
from markbot.schema.models import Message

TOOL_RESULT_MAX_CHARS = 2000
TRIGGER_RATIO = 0.8
KEEP_RATIO = 0.4
# 保留区的上限：超过它说明保留下来的仍会很快再次触发压缩，需要切进当前回合
MAX_KEEP_RATIO = 0.6
MIN_KEEP_CHARS = 4000
CURRENT_REQUEST_MAX_CHARS = 2000
# 固定开销（系统提示+工具定义）的实测默认值；接线层能测 payload 时应传实测值
# （fixed_overhead_chars(payload) 或 [compaction].fixed_overhead_chars）
DEFAULT_FIXED_OVERHEAD_CHARS = 16_831
# 摘要输入/输出封顶：输入超长时采样（保头保尾），输出超长时按段截断
SUMMARY_INPUT_MAX_CHARS = 60_000
SUMMARY_OUTPUT_MAX_CHARS = 8_000
_logger = logging.getLogger("markbot.compaction")
_warned_unconfigured = False
_ARTIFACT_INDEX = "index.txt"
_ARTIFACT_INDEX_HEADER = "# 本会话工具结果索引（按需读取对应文件，不要整份回读）\n"
_ARTIFACT_NAME = re.compile(r"[^A-Za-z0-9_-]+")
# 单会话落盘配额：超限结果再大也不能把磁盘写满；超配额由调用方截断预览
SPILL_MAX_TOTAL_BYTES = 64 << 20
_SPILL_LOCKS: dict[str, threading.Lock] = {}
_SPILL_LOCKS_GUARD = threading.Lock()


def _spill_lock(files_dir: Path) -> threading.Lock:
    key = str(files_dir)
    with _SPILL_LOCKS_GUARD:
        return _SPILL_LOCKS.setdefault(key, threading.Lock())


def _artifact_name(tool: str, digest: str) -> str:
    safe = _ARTIFACT_NAME.sub("_", str(tool or "")).strip("_")[:40] or "result"
    return f"tool-{safe}-{digest}.txt"


def _append_artifact_index(files_dir: Path, path: Path, tool: str, text: str) -> None:
    """在结果目录维护一份只供检索的索引；索引只是文件名/摘要视图，可随时重建。

    调用方须持有该目录的落盘锁：读-改-写索引在并发落盘时会互相覆盖。
    """
    index = files_dir / _ARTIFACT_INDEX
    key = f"- {path.name} |"
    snippet = redact_secrets(" ".join(text.split()))[:160]
    line = f"{key} {tool or 'tool'} | {len(text)} 字符 | {snippet}\n"
    try:
        # 索引异常膨胀时不整读：跳过去重检查直接追加（索引可重建）
        existing = (
            index.read_text(encoding="utf-8")
            if index.exists() and index.stat().st_size <= (1 << 20)
            else ""
        )
    except OSError:
        existing = ""
    if key in existing:
        return
    header = "" if existing.startswith("#") else _ARTIFACT_INDEX_HEADER
    tmp = index.with_name(f".{index.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(header + existing + line, encoding="utf-8")
        os.replace(tmp, index)
    except OSError:
        tmp.unlink(missing_ok=True)


def spill_tool_result(
    text: str,
    files_dir: Path,
    cap: int = 16_000,
    *,
    tool: str = "",
    session_id: str | None = None,
    max_total_bytes: int = SPILL_MAX_TOTAL_BYTES,
) -> tuple[str, Path | None]:
    """超限工具结果落盘，上下文只留路径、索引与预览；返回 ``(替换文本, 落盘路径)``。

    - 落盘前脱敏（形状+已登记密钥），预览与索引同样只见脱敏文本；
    - 文件名用完整 sha256，不同内容不会因短哈希碰撞互相覆盖；
    - 同目录落盘串行化（索引锁），文件原子替换；
    - ``session_id`` 给出时目录必须是 ``<...>/<session_id>/files``，
      落盘结果绑死本会话，不能写进别的会话目录；
    - 目录总字节超配额抛 ``OSError``，由调用方截断预览兜底。
    """
    if len(text) <= cap:
        return text, None
    files_dir = Path(files_dir)
    if session_id is not None:
        if (
            ".." in str(session_id)
            or "/" in str(session_id)
            or "\\" in str(session_id)
            or files_dir.name != "files"
            or files_dir.parent.name != str(session_id)
        ):
            raise ValueError(f"落盘目录与会话不匹配: {files_dir} (session={session_id})")
    safe_text = redact_secrets(text)
    data = safe_text.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    path = files_dir / _artifact_name(tool, digest)
    with _spill_lock(files_dir), learned_write_lock(files_dir, timeout_s=30.0):
        files_dir.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            used = sum(
                entry.stat().st_size
                for entry in files_dir.iterdir()
                if entry.is_file()
            )
            if used + len(data) > max(0, int(max_total_bytes)):
                raise OSError(
                    f"工具结果落盘配额已满: 已用 {used} 字节，上限 {max_total_bytes} 字节"
                )
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        _append_artifact_index(files_dir, path, tool, safe_text)
    head = max(100, min(3000, cap // 2))
    tail = max(50, min(1000, cap // 4))
    preview = (
        f"[结果已落盘：{path}]\n[总长 {len(safe_text)} 字符；本会话索引 {files_dir / _ARTIFACT_INDEX}]\n"
        f"[开头]\n{safe_text[:head]}\n[... 中间省略 ...]\n[结尾]\n{safe_text[-tail:]}"
    )
    return preview, path


SUMMARIZATION_SYSTEM_PROMPT = (
    "你是上下文摘要助手。请阅读用户与 AI 助手的对话，"
    "输出结构化摘要，供另一个 LLM 继续完成任务。\n"
    "不要继续对话，不要回答对话中的问题，只输出摘要。"
)

SUMMARIZATION_PROMPT = """以上是需要压缩的对话。请生成结构化上下文摘要。

严格使用以下六段格式，段落不要省略、不要改名、不要输出结构之外的文本；
某段没有内容时在该段写“(无)”：

## 目标
[用户想完成什么；可能包含多个任务]

## 已做决定
- [已经做出的决定及简要理由；用户提出的约束与偏好、已完成事项也写在这里]
- [没有则写“(无)”]

## 改动文件
- [逐行列出已改动或涉及的文件路径及改动内容]
- [没有则写“(无)”]

## 未完成
- [尚未完成、进行中或下一步要做的事，按顺序列出]
- [没有则写“(无)”]

## 验收标准
- [可验证的完成标准：跑什么检查、看到什么结果算完成]
- [没有则写“(无)”]

## 风险与关键标识符
- [风险、受阻问题、继续工作所需的关键上下文]
- [关键标识符逐字列出，见下]
- [没有则写“(无)”]

标识符必须逐字保留原文，不要改写、缩写、翻译或臆造：文件路径、commit hash、
ID、URL、命令、错误码、函数名与类名、分支名都要与对话中出现的写法完全一致，
并集中列在“风险与关键标识符”段。对话里若有上一份压缩摘要，其中的标识符
也要继续逐字保留。保持简洁，但不要为了简洁丢掉标识符。"""


# ------------------------------------------------------------------ 结构化摘要
#
# 摘要固定六段：目标 / 已做决定 / 改动文件 / 未完成 / 验收标准 / 风险与关键标识符。
# 解析容错：缺段、乱序、重复段、旧版段名（关键决策/下一步/关键上下文等）、
# 段外多余文本都不丢——未知段与段外文本原样进 ``extra``，完全没有可识别段落的
# 自由文本（旧摘要、模型没按结构输出）整体作为「目标」保留原文。

# (字段名, 规范段名, 别名)；别名含旧版提示词的段名，保证旧摘要可迁移
_SUMMARY_SECTIONS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("goal", "目标", ("任务目标", "目标与背景", "背景与目标", "当前请求原文",
                      "goal", "goals", "objective")),
    ("decisions", "已做决定", ("已作决定", "决定", "关键决策", "决策", "已决定事项",
                               "decisions", "decision", "keydecisions", "decisionsmade")),
    ("changed_files", "改动文件", ("修改文件", "已改文件", "涉及文件", "文件改动",
                                   "变更文件", "changedfiles", "fileschanged",
                                   "modifiedfiles")),
    ("pending", "未完成", ("未完成事项", "待办", "待办事项", "下一步", "进行中",
                           "任务清单", "pending", "todo", "todos", "nextsteps",
                           "remaining")),
    ("acceptance", "验收标准", ("验收", "完成标准", "验收条件", "acceptancecriteria",
                                "acceptance", "definitionofdone")),
    ("risks_and_identifiers", "风险与关键标识符",
     ("风险", "关键标识符", "标识符", "关键上下文", "风险与标识符",
      "risksandidentifiers", "risks", "keyidentifiers", "identifiers",
      "criticalcontext")),
    ("extra", "背景", ("其他", "其它", "补充", "备注", "background", "extra", "notes")),
)
_CANONICAL_SECTIONS = _SUMMARY_SECTIONS[:6]


def _normalize_heading(title: str) -> str:
    title = title.strip().strip("*`# ").rstrip(":：")
    title = re.sub(r"^(?:\d+|[一二三四五六七八九十]+)[.、)]\s*", "", title)
    return re.sub(r"[\s_-]+", "", title).lower()


_HEADING_FIELDS: dict[str, str] = {}
for _field_name, _heading, _aliases in _SUMMARY_SECTIONS:
    _HEADING_FIELDS[_normalize_heading(_heading)] = _field_name
    for _alias in _aliases:
        _HEADING_FIELDS[_normalize_heading(_alias)] = _field_name

_MD_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s*(.+?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:[-*•]\s*)?\*\*(.+?)\*\*\s*[:：]?\s*(.*)$")
_LABEL_HEADING = re.compile(r"^\s*(?:[-*•]\s*)?([^:：]{2,24}?)\s*[:：]\s*(.*)$")
_NUMBERED_HEADING = re.compile(r"^\s*(?:\d+|[一二三四五六七八九十]+)[.、)]\s*(.+?)\s*[:：]?\s*$")
_PLACEHOLDER_LINE = re.compile(
    r"^[-*•]?\s*[（(]?(?:无|暂无|没有|none|n/a)[）)]?[。.]?$", re.IGNORECASE
)


def _clean_section(text: str) -> str:
    """段内容去空白；整段只是「(无)」占位时归一为空串，渲染时再补回。"""
    text = text.strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(_PLACEHOLDER_LINE.match(line) for line in lines):
        return ""
    return text


@dataclass
class StructuredSummary:
    """结构化压缩摘要。六个规范段 + ``extra``（未知段/段外文本，原样保留）。"""

    goal: str = ""
    decisions: str = ""
    changed_files: str = ""
    pending: str = ""
    acceptance: str = ""
    risks_and_identifiers: str = ""
    extra: str = ""
    # 解析时是否识别出至少两段结构（自由文本降级为 False）；不参与相等比较，
    # 这样 render→parse 往返与手工构造的对象可直接比较
    structured: bool = field(default=True, compare=False, repr=False)

    def render(self) -> str:
        return render_structured_summary(self)

    @classmethod
    def parse(cls, text: str) -> StructuredSummary:
        return parse_structured_summary(text)


def render_structured_summary(summary: StructuredSummary | str) -> str:
    """渲染为规范六段文本；传字符串时先解析再渲染（即规范化旧/畸形摘要）。"""
    if isinstance(summary, str):
        summary = parse_structured_summary(summary)
    parts = [
        f"## {heading}\n{getattr(summary, name).strip() or '(无)'}"
        for name, heading, _ in _CANONICAL_SECTIONS
    ]
    extra = summary.extra.strip()
    if extra:
        # extra 以未知段标题开头时原样附在末尾（再解析仍进 extra，往返稳定）；
        # 纯文本 extra 放进「背景」段，避免被误读为最后一段的内容
        if extra.startswith("#"):
            parts.append(extra)
        else:
            parts.append(f"## 背景\n{extra}")
    return "\n\n".join(parts)


def parse_structured_summary(text: str) -> StructuredSummary:
    """容错解析摘要文本：缺段、乱序、重复段、旧段名、多余文本都不丢信息。

    - 可识别段（规范名/别名/旧段名，含加粗与编号标题）进对应字段，重复段拼接；
    - 未知 ``##`` 段与段前多余文本原样进 ``extra``；
    - 一个可识别段都没有的自由文本整体作为 ``goal`` 原文保留，``structured=False``；
    - 接受带压缩锚点包裹（``COMPACTION_PREFIX``/``<summary>``）的整条消息文本。
    """
    raw = (text or "").strip()
    if raw.startswith(COMPACTION_PREFIX):
        raw = raw[len(COMPACTION_PREFIX):].strip()
    if raw.startswith("<summary>"):
        raw = raw[len("<summary>"):].strip()
    if raw.endswith(COMPACTION_SUFFIX.strip()):
        raw = raw[: -len(COMPACTION_SUFFIX.strip())].strip()
    if not raw:
        return StructuredSummary(structured=False)

    blocks: dict[str, list[str]] = {name: [] for name, _, _ in _SUMMARY_SECTIONS}
    extra_blocks: list[str] = []
    preamble: list[str] = []
    recognized = 0
    # 当前收集目标：字段名 / "extra_block"（未知段，含标题行）/ None（段前文本）
    target: str | None = None
    current: list[str] = []

    def flush() -> None:
        nonlocal current
        body = "\n".join(current).strip("\n")
        if target is None:
            if body.strip():
                preamble.append(body.strip())
        elif target in ("extra_block", "extra"):
            # 未知段（含标题）与「背景」段按原文顺序进 extra，不重排
            if body.strip():
                extra_blocks.append(body.strip())
        elif body.strip():
            blocks[target].append(body.strip())
        current = []

    for line in raw.splitlines():
        field_name: str | None = None
        inline = ""
        unknown_heading = False
        md = _MD_HEADING.match(line)
        if md:
            # 「## 目标：修复 X」这类标题行内带内容也要认，内容不丢
            title, _, rest = md.group(2).partition("：")
            if not rest:
                title, _, rest = md.group(2).partition(":")
            field_name = _HEADING_FIELDS.get(_normalize_heading(title))
            if field_name is not None:
                inline = rest.strip()
            # 未知的 ## / # 是真段落（原样保留）；### 以下多半是段内小标题，算内容
            unknown_heading = field_name is None and len(md.group(1)) <= 2
        else:
            bold = _BOLD_HEADING.match(line)
            label = None if bold else _LABEL_HEADING.match(line)
            numbered = None if (bold or label) else _NUMBERED_HEADING.match(line)
            match = bold or label or numbered
            if match is not None:
                field_name = _HEADING_FIELDS.get(_normalize_heading(match.group(1)))
                if field_name is not None and match is not numbered:
                    inline = match.group(2).strip()
        if field_name is not None:
            flush()
            recognized += 1
            target = field_name
            if inline:
                current = [inline]
        elif unknown_heading:
            flush()
            target = "extra_block"
            current = [line.strip()]
        else:
            current.append(line)
    flush()

    if recognized == 0 and not extra_blocks:
        # 旧自由文本摘要 / 模型没按结构输出：原文整体作目标，不丢一个字
        return StructuredSummary(goal=raw, structured=False)

    extra_parts = [*preamble, *extra_blocks]
    values = {
        name: _clean_section("\n\n".join(blocks[name]))
        for name, _, _ in _CANONICAL_SECTIONS
    }
    return StructuredSummary(
        **values,
        extra="\n\n".join(part for part in extra_parts if part.strip()),
        structured=recognized >= 2,
    )


# 标识符提取：模型可能漏抄，确定性地从原文补回「风险与关键标识符」段。
# 只收形状明确的标识符（URL/路径/commit/ID/命令/错误码等），脱敏后有变化的
# 候选（疑似密钥）直接丢弃，绝不把原文密钥形状带进摘要。
_IDENTIFIER_PATTERNS: tuple[re.Pattern[str], ...] = (
    # URL（不吞中文标点后的正文）
    re.compile(r"https?://[^\s<>\"'）)\]，。；：、！？《》【】「」『』]+"),
    re.compile(r"\b[A-Za-z]:\\(?:[A-Za-z0-9_.-]+\\)*[A-Za-z0-9_.-]+"),  # Windows 路径
    re.compile(r"(?<![\w/.-])(?:~/|\.{1,2}/)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*"),
    re.compile(r"(?<![\w/.-])(?:/[A-Za-z0-9_.-]+){2,}"),  # 绝对路径
    re.compile(r"\b[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\b"),  # 相对路径/分支名（再过滤）
    re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
               r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),  # UUID
    re.compile(r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"),  # commit hash
    re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b"),  # UPPER_SNAKE 常量/环境变量
    re.compile(r"\b(?:HTTP|ERR|ERROR|E)[- ]?\d{3,5}\b"),  # 错误码
    re.compile(r"\b[a-z][a-z0-9]*[-_][A-Za-z0-9]*\d[A-Za-z0-9_-]*\b"),  # 带数字的 ID
    re.compile(r"\b[A-Za-z0-9_-]+\.(?:py|md|toml|jsonl?|ya?ml|txt|sh|tsx?|jsx?|rs|go|"
               r"lock|cfg|ini|sql|html|css)\b"),  # 裸文件名
)
_FENCED_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]{2,300})`")
_MAX_IDENTIFIERS = 80
_MAX_IDENTIFIER_CHARS = 2400


def _is_path_like(candidate: str) -> bool:
    """相对路径/分支名候选过滤：排除 and/or、日期这类普通斜杠词组。"""
    segments = candidate.split("/")
    if all(segment.isdigit() for segment in segments):
        return False
    last = segments[-1]
    return (
        "." in last
        or any("-" in segment or "_" in segment for segment in segments)
        or len(segments) >= 3
    )


def extract_identifiers(text: str, *, limit: int = _MAX_IDENTIFIERS) -> list[str]:
    """按出现顺序提取文本中的标识符（去重、长者优先、脱敏疑似者丢弃）。"""
    found: list[tuple[int, int, str]] = []  # (起点, 终点, 原文)
    for match in _FENCED_BLOCK.finditer(text or ""):
        for line in match.group(1).splitlines():
            line = line.strip()
            if 2 <= len(line) <= 300:
                found.append((match.start(1), match.end(1), line))
    for match in _INLINE_CODE.finditer(text or ""):
        value = match.group(1).strip()
        if value:
            found.append((match.start(), match.end(), value))
    for pattern in _IDENTIFIER_PATTERNS:
        for match in pattern.finditer(text or ""):
            value = match.group(0).rstrip(".,;:，。；：、)）]】\"'")
            if "/" in value and "://" not in value and "\\" not in value:
                if not value.startswith(("/", "~", ".")) and not _is_path_like(value):
                    continue
            if len(value) >= 2:
                found.append((match.start(), match.start() + len(value), value))

    found.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    identifiers: list[str] = []
    seen: set[str] = set()
    kept_spans: list[tuple[int, int]] = []
    for start, end, value in found:
        if value in seen or value.isdigit():
            continue
        # 与已保留的更长候选重叠（如 URL 内的路径、命令内的文件名）不再单列
        if any(start < kept_end and kept_start < end for kept_start, kept_end in kept_spans):
            continue
        if redact_secrets(value) != value:
            continue
        seen.add(value)
        kept_spans.append((start, end))
        identifiers.append(value)
        if len(identifiers) >= max(0, limit):
            break
    return identifiers


def _append_missing_identifiers(summary: StructuredSummary, source_text: str) -> None:
    """把原文中出现、摘要里却没有的标识符逐字补进「风险与关键标识符」段。"""
    # 以「风险与关键标识符」段为准：标识符只出现在别段也要在此集中列一份
    existing = summary.risks_and_identifiers
    missing: list[str] = []
    total = 0
    for identifier in extract_identifiers(source_text):
        if identifier in existing:
            continue
        if total + len(identifier) > _MAX_IDENTIFIER_CHARS:
            break
        missing.append(identifier)
        total += len(identifier) + 3
    if not missing:
        return
    block = "关键标识符（原文保留）：\n" + "\n".join(f"- {item}" for item in missing)
    summary.risks_and_identifiers = (
        f"{summary.risks_and_identifiers.strip()}\n\n{block}".strip()
    )


def _identifier_source(messages: list[Message]) -> str:
    parts: list[str] = []
    for message in messages:
        if message.content:
            parts.append(message.content)
        for call in message.tool_calls:
            parts.append(
                f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"
            )
    return "\n".join(parts)


def message_chars(message: Message) -> int:
    size = len(message.content or "")
    for call in message.tool_calls:
        size += len(call.name) + len(json.dumps(call.arguments, ensure_ascii=False)) + 32
    if message.native_blocks:
        # 推理块在下一轮要随消息回传，真实占用输入 token，预算必须计入
        size += len(json.dumps(message.native_blocks, ensure_ascii=False))
    return size + 32


def estimate_chars(payload: dict[str, Any]) -> int:
    total = len(payload.get("system") or "")
    for message in payload.get("messages") or []:
        total += len(str(message.get("content") or ""))
        for call in message.get("tool_calls") or []:
            total += len(json.dumps(call.get("arguments") or {}, ensure_ascii=False)) + 32
        if message.get("native_blocks"):
            total += len(json.dumps(message["native_blocks"], ensure_ascii=False))
    for tool in payload.get("tools") or []:
        total += len(json.dumps(tool, ensure_ascii=False))
    return total


def is_compaction_marker(message: Message) -> bool:
    return message.role == "user" and (message.content or "").startswith(COMPACTION_PREFIX)


def _last_request_index(messages: list[Message]) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role == "user" and not is_compaction_marker(messages[index]):
            return index
    return None


def select_cut(
    messages: list[Message], keep_chars: int, max_keep_chars: int | None = None
) -> int | None:
    """从尾部向前累计，找到保留区起点（``messages[cut:]`` 原样保留）。

    1. 优先切在 user 边界：取保留量达到 ``keep_chars`` 处之后的第一条 user 消息；
    2. 没有这样的 user 边界时保留整个最近回合；但若最近回合本身超过
       ``max_keep_chars``，就切进回合内部，落在 assistant 消息前面（其 tool 结果紧随其后，
       调用与结果不会被拆开）；
    3. 被移除的前缀只有压缩锚点时返回 ``None``：没有可节省的内容。
    """
    users = [index for index, message in enumerate(messages) if message.role == "user"]
    if not users:
        return None
    start: int | None = None
    kept = 0
    for index in range(len(messages) - 1, -1, -1):
        kept += message_chars(messages[index])
        if kept >= keep_chars:
            start = index
            break
    if start is None:
        return None

    cut = next((item for item in users if item >= start), None)
    if cut is None:
        cut = users[-1]
        turn_chars = sum(message_chars(message) for message in messages[cut:])
        if max_keep_chars is not None and turn_chars > max_keep_chars:
            inner = [
                index
                for index, message in enumerate(messages)
                if index > cut and message.role == "assistant"
            ]
            if inner:
                cut = next((item for item in inner if item >= start), inner[-1])
    if cut <= 0:
        return None
    if all(is_compaction_marker(message) for message in messages[:cut]):
        return None
    return cut


def _truncate(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[... 已截断 {len(text) - limit} 字符]"


def _sample_cap(text: str, max_chars: int) -> str:
    """超长文本采样封顶：保头 40% + 保尾 60%（尾部离当前任务最近），中间标注省略量。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    marker = f"\n\n[... 摘要输入过长，中间省略 {len(text) - max_chars} 字符 ...]\n\n"
    room = max(0, max_chars - len(marker))
    head = room * 2 // 5
    return text[:head] + marker + text[-(room - head):] if room else marker.strip()


def serialize_messages(
    messages: list[Message],
    *,
    max_chars: int = SUMMARY_INPUT_MAX_CHARS,
    tool_result_max_chars: int = TOOL_RESULT_MAX_CHARS,
) -> str:
    """把待压缩消息序列化为摘要输入；工具结果单条截断，整体再采样封顶。"""
    parts: list[str] = []
    for message in messages:
        if message.role == "user":
            if message.content.strip():
                parts.append(f"[User]: {message.content}")
        elif message.role == "assistant":
            if message.content.strip():
                parts.append(f"[Assistant]: {message.content}")
            calls = [
                f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"
                for call in message.tool_calls
            ]
            if calls:
                parts.append(f"[Assistant tool calls]: {'; '.join(calls)}")
        elif message.role == "tool":
            if message.content.strip():
                parts.append(
                    f"[Tool result]: {_truncate(message.content, tool_result_max_chars)}"
                )
    return _sample_cap("\n\n".join(parts), max_chars)


def cap_summary_text(text: str, max_chars: int = SUMMARY_OUTPUT_MAX_CHARS) -> str:
    """摘要输出封顶：按六段骨架分配字符预算，超限逐段截断并保持结构完整。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    summary = parse_structured_summary(text)
    fields = ("goal", "decisions", "changed_files", "pending",
              "acceptance", "risks_and_identifiers")
    # 先量空骨架长度（含六段标题与占位），剩余预算按各段原长比例分配
    skeleton = StructuredSummary(extra="")
    base = len(skeleton.render())
    if base >= max_chars:
        # 极端小预算也必须保留段落顺序：按行安全截断到上限
        return summary.render()[:max_chars]
    items: list[tuple[str, str]] = [
        (name, getattr(summary, name)) for name in fields
    ]
    if summary.extra:
        items.append(("extra", summary.extra))
    total = sum(len(value) for _, value in items)
    if total > 0:
        room = max(0, max_chars - base)
        # extra 可能带“## 背景”外壳，且截断标记/段落间空行也要余量
        extra_wrapper = 8 if summary.extra else 0
        room = max(0, room - extra_wrapper - 8)
        allocations: dict[str, int] = {}
        remaining = room
        for index, (name, value) in enumerate(items):
            if index == len(items) - 1:
                allocation = min(len(value), remaining)
            else:
                allocation = min(len(value), remaining * len(value) // max(1, total))
            allocations[name] = allocation
            remaining -= allocation
        for name, value in items:
            allowance = allocations.get(name, 0)
            clipped = value[:allowance].rstrip()
            if len(value) > allowance and allowance > 0:
                clipped = (clipped[:-1] + "…") if clipped else "…"
            setattr(summary, name, clipped)
    rendered = summary.render()
    # 渲染后仍可能因省略标记/段间空行略超：从最长段开始继续截，保持段落骨架
    guard = 0
    while len(rendered) > max_chars and guard < 64:
        guard += 1
        excess = len(rendered) - max_chars
        candidates = [
            (len(getattr(summary, name)), name)
            for name in (*fields, "extra")
            if len(getattr(summary, name)) > 0
        ]
        if not candidates:
            break
        _, longest = max(candidates)
        value = getattr(summary, longest)
        cut = max(1, min(len(value), excess))
        setattr(summary, longest, value[:-cut].rstrip())
        rendered = summary.render()
    return rendered if len(rendered) <= max_chars else rendered[:max_chars]


def fallback_summary(
    messages: list[Message], *, output_max_chars: int = SUMMARY_OUTPUT_MAX_CHARS
) -> str:
    """模型摘要不可用时的确定性摘要，同样输出结构化六段。

    摘录进 ``extra``（背景），首条用户请求作目标，原文标识符逐字补进
    「风险与关键标识符」段——截断摘录丢掉的路径/commit/ID 不会跟着丢。
    """
    lines: list[str] = []
    goal = ""
    for message in messages:
        if message.role == "user" and message.content.strip():
            if not goal and not is_compaction_marker(message):
                goal = _truncate(message.content.strip(), 240)
            lines.append(f"- 用户: {_truncate(message.content.strip(), 240)}")
        elif message.role == "assistant" and message.content.strip():
            lines.append(f"- 助手: {_truncate(message.content.strip(), 160)}")
        elif message.role == "tool":
            lines.append(f"- 工具 {message.name or ''}: {_truncate(message.content.strip(), 120)}")
    if not lines:
        lines.append("- （更早的对话没有可提取的文本）")
    summary = StructuredSummary(
        goal=goal,
        extra="（模型摘要不可用，以下为确定性摘录）\n" + "\n".join(lines),
        structured=False,
    )
    _append_missing_identifiers(summary, _identifier_source(messages))
    return cap_summary_text(summary.render(), output_max_chars)


async def summarize(
    provider: Provider,
    messages: list[Message],
    *,
    on_usage: Callable[[dict[str, Any]], None] | None = None,
    input_max_chars: int = SUMMARY_INPUT_MAX_CHARS,
    output_max_chars: int = SUMMARY_OUTPUT_MAX_CHARS,
    tool_result_max_chars: int = TOOL_RESULT_MAX_CHARS,
) -> str:
    conversation = serialize_messages(
        messages, max_chars=input_max_chars,
        tool_result_max_chars=tool_result_max_chars,
    )
    prompt = (
        f"<conversation>\n{conversation}\n</conversation>\n\n{SUMMARIZATION_PROMPT}"
    )
    payload = {
        "system": SUMMARIZATION_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": prompt}],
        "tools": [],
        # 摘要是结构化还原任务：固定温度，避免采样波动导致摘要漂移
        "temperature": 0,
    }
    try:
        reply = await provider.complete(payload)
        if on_usage is not None:
            # 摘要也是一次真实模型调用：usage 必须进统一计量，不能只算主调用
            on_usage(dict(getattr(reply, "usage", None) or {}))
        text = (getattr(reply, "text", "") or "").strip()
        if text:
            # 规范化为结构化六段：模型没按结构输出时原文整体进「目标」不丢；
            # 模型漏抄的标识符从原文逐字补回「风险与关键标识符」段
            summary = parse_structured_summary(text)
            _append_missing_identifiers(summary, _identifier_source(messages))
            return cap_summary_text(summary.render(), output_max_chars)
        _logger.warning("模型摘要输出为空，降级为确定性摘要")
    except Exception as exc:  # noqa: BLE001 - 摘要失败不能让主循环失败
        _logger.warning(
            "模型摘要失败，降级为确定性摘要 error=%s: %s",
            type(exc).__name__, redact_secrets(str(exc))[:200],
        )
    return fallback_summary(messages, output_max_chars=output_max_chars)


@dataclass
class CompactionOutcome:
    before: int
    kept: int
    removed: int
    summary_chars: int


def fixed_overhead_chars(payload: dict[str, Any]) -> int:
    """测量 payload 的固定开销：系统提示 + 工具定义（不含历史消息）。"""
    total = len(payload.get("system") or "")
    for tool in payload.get("tools") or []:
        total += len(json.dumps(tool, ensure_ascii=False))
    return total


@dataclass(frozen=True)
class CompactionBudget:
    """解析后的压缩预算（字符口径）。"""

    budget_chars: int
    trigger_chars: int
    fixed_overhead_chars: int
    context_window_configured: bool
    warning: str = ""


def resolve_compaction_budget(
    *,
    context_window_tokens: int = 0,
    max_tokens: int = 4096,
    chars_per_token: float = 3.0,
    trigger_ratio: float = TRIGGER_RATIO,
    fixed_overhead: int = 0,
    min_budget_multiplier: float = 2.0,
) -> CompactionBudget:
    """由配置解析压缩预算：下限 = 固定开销 x min_budget_multiplier。

    context_window_tokens=0（未配）时按 max_tokens 估算并给出 warning
    （接线层启动时记日志）；固定开销未声明时用实测默认值。
    trigger = 固定开销 + (budget - 固定开销) x trigger_ratio，
    即先扣固定开销再算历史额度，固定开销本身不会触发压缩。
    """
    overhead = int(fixed_overhead or 0) or DEFAULT_FIXED_OVERHEAD_CHARS
    configured = bool(context_window_tokens and context_window_tokens > 0)
    window_tokens = context_window_tokens if configured else max(1, int(max_tokens or 4096))
    budget = int(window_tokens * max(0.5, float(chars_per_token or 3.0)))
    budget = max(budget, int(overhead * max(1.0, float(min_budget_multiplier or 2.0))))
    ratio = min(0.95, max(0.1, float(trigger_ratio or TRIGGER_RATIO)))
    trigger = overhead + int((budget - overhead) * ratio)
    warning = "" if configured else (
        "context_window 未配置：压缩预算按 max_tokens 估算并以固定开销下限兜底"
        f"（budget={budget} 字符，trigger={trigger}，固定开销={overhead}）；"
        "请在 [agent] 补上 context_window"
    )
    return CompactionBudget(
        budget_chars=budget, trigger_chars=trigger,
        fixed_overhead_chars=overhead,
        context_window_configured=configured, warning=warning,
    )


def compaction_budget_from_config(
    cfg: Any, *, fixed_overhead: int = 0, chars_per_token: float = 3.0
) -> CompactionBudget:
    """从完整 Config 解析压缩预算（[agent] + [compaction] 两节）。"""
    agent = getattr(cfg, "agent", None)
    comp = getattr(cfg, "compaction", None)
    overhead = fixed_overhead or int(getattr(comp, "fixed_overhead_chars", 0) or 0)
    return resolve_compaction_budget(
        context_window_tokens=int(getattr(agent, "context_window", 0) or 0),
        max_tokens=int(getattr(agent, "max_tokens", 4096) or 4096),
        chars_per_token=chars_per_token,
        trigger_ratio=float(getattr(agent, "context_budget_ratio", TRIGGER_RATIO)
                            or TRIGGER_RATIO),
        fixed_overhead=overhead,
        min_budget_multiplier=float(
            getattr(comp, "min_budget_multiplier", 2.0) or 2.0),
    )


class Compactor:
    def __init__(
        self,
        provider: Provider,
        *,
        budget_chars: int = 60_000,
        trigger_ratio: float = TRIGGER_RATIO,
        fixed_overhead_chars: int = 0,
        min_budget_multiplier: float = 2.0,
        context_window_configured: bool | None = None,
        summary_input_max_chars: int = SUMMARY_INPUT_MAX_CHARS,
        summary_output_max_chars: int = SUMMARY_OUTPUT_MAX_CHARS,
        summary_tool_result_max_chars: int = TOOL_RESULT_MAX_CHARS,
    ) -> None:
        self.provider = provider
        # 触发比例：历史额度（扣固定开销后）的多少算「该压缩了」
        self.trigger_ratio = min(0.95, max(0.1, float(trigger_ratio or TRIGGER_RATIO)))
        # 0 = 未声明固定开销，保持旧口径（trigger = budget x ratio）；
        # 接线层应传实测值或 resolve_compaction_budget 的结果
        self.fixed_overhead_chars = max(0, int(fixed_overhead_chars or 0))
        self.min_budget_multiplier = max(1.0, float(min_budget_multiplier or 2.0))
        self.summary_input_max_chars = int(summary_input_max_chars)
        self.summary_output_max_chars = int(summary_output_max_chars)
        self.summary_tool_result_max_chars = int(summary_tool_result_max_chars)
        if context_window_configured is False:
            global _warned_unconfigured
            if not _warned_unconfigured:
                _warned_unconfigured = True
                _logger.warning(
                    "context_window 未配置：压缩预算以固定开销下限兜底"
                    "（固定开销 %d 字符，预算下限 %d）；请在 [agent] 补上 "
                    "context_window（模型上下文窗口，例如 200000）",
                    self.fixed_overhead_chars or DEFAULT_FIXED_OVERHEAD_CHARS,
                    int((self.fixed_overhead_chars or DEFAULT_FIXED_OVERHEAD_CHARS)
                        * self.min_budget_multiplier),
                )
        self.resize(budget_chars)

    @classmethod
    def from_config(
        cls, provider: Provider, cfg: Any, *, fixed_overhead: int = 0
    ) -> Compactor:
        """按 Config 构造：预算/trigger/封顶全部取 [agent]+[compaction]。"""
        budget = compaction_budget_from_config(cfg, fixed_overhead=fixed_overhead)
        comp = getattr(cfg, "compaction", None)
        return cls(
            provider,
            budget_chars=budget.budget_chars,
            trigger_ratio=float(getattr(getattr(cfg, "agent", None),
                                        "context_budget_ratio", TRIGGER_RATIO)
                                or TRIGGER_RATIO),
            fixed_overhead_chars=budget.fixed_overhead_chars,
            min_budget_multiplier=float(
                getattr(comp, "min_budget_multiplier", 2.0) or 2.0),
            context_window_configured=budget.context_window_configured,
            summary_input_max_chars=int(
                getattr(comp, "summary_input_max_chars", SUMMARY_INPUT_MAX_CHARS)
                or SUMMARY_INPUT_MAX_CHARS),
            summary_output_max_chars=int(
                getattr(comp, "summary_output_max_chars", SUMMARY_OUTPUT_MAX_CHARS)
                or SUMMARY_OUTPUT_MAX_CHARS),
            summary_tool_result_max_chars=int(
                getattr(comp, "summary_tool_result_max_chars", TOOL_RESULT_MAX_CHARS)
                or TOOL_RESULT_MAX_CHARS),
        )

    def resize(self, budget_chars: int) -> None:
        """按新的字符预算重算阈值（token 预算校准后调用；ADR 0013）。

        声明了固定开销时预算下限 = 固定开销 x min_budget_multiplier，
        trigger 先扣固定开销：trigger = overhead + (budget-overhead) x ratio，
        历史额度 = trigger - overhead。未声明时保持旧口径。
        """
        budget = max(2000, int(budget_chars))
        if self.fixed_overhead_chars:
            budget = max(
                budget,
                int(self.fixed_overhead_chars * self.min_budget_multiplier),
            )
            self.trigger_chars = self.fixed_overhead_chars + int(
                (budget - self.fixed_overhead_chars) * self.trigger_ratio
            )
        else:
            self.trigger_chars = int(budget * self.trigger_ratio)
        self.budget_chars = budget
        history_budget = max(0, budget - self.fixed_overhead_chars)
        self.keep_chars = max(MIN_KEEP_CHARS, int(history_budget * KEEP_RATIO))
        self.max_keep_chars = max(
            self.keep_chars, int(history_budget * MAX_KEEP_RATIO))

    @property
    def history_trigger_chars(self) -> int:
        """扣掉固定开销后的历史触发额度（trigger 扣固定开销的口径）。"""
        return max(0, self.trigger_chars - self.fixed_overhead_chars)

    def should_compact(self, payload: dict[str, Any]) -> bool:
        return estimate_chars(payload) > self.trigger_chars

    async def compact(
        self,
        session: Session,
        *,
        on_usage: Callable[[dict[str, Any]], None] | None = None,
        force: bool = False,
    ) -> CompactionOutcome | None:
        """压缩较早历史。force=True 时即使保留区很大也切（溢出重发用）：
        常规切点找不到时逐步缩小保留区再试，直到只剩锚点为止。"""
        before = len(session.messages)
        cut = select_cut(session.messages, self.keep_chars, self.max_keep_chars)
        if cut is None and force:
            keep = self.keep_chars
            while cut is None and keep > 500:
                keep //= 2
                cut = select_cut(session.messages, keep, max(keep, self.max_keep_chars))
        if cut is None:
            return None
        raw_summary = await summarize(
            self.provider, session.messages[:cut], on_usage=on_usage,
            input_max_chars=self.summary_input_max_chars,
            output_max_chars=self.summary_output_max_chars,
            tool_result_max_chars=self.summary_tool_result_max_chars,
        )
        # 当前请求原文与任务清单并入对应结构段（目标/未完成），摘要保持规范六段，
        # 下一次压缩解析时不会变成段外文本
        summary = parse_structured_summary(raw_summary)
        request_index = _last_request_index(session.messages)
        if request_index is not None and request_index < cut:
            # 切进了当前回合：用户这一轮的原始请求会被摘要掉，原文附在目标段，避免目标走样
            request = _truncate(session.messages[request_index].content, CURRENT_REQUEST_MAX_CHARS)
            block = f"【当前请求原文】\n{request}"
            summary.goal = f"{summary.goal.strip()}\n\n{block}".strip()
        todos = getattr(session, "todos", None) or []
        if todos:
            # 任务清单原样保留（每轮也会注入系统提示；这里让摘要本身自洽）
            rows = "\n".join(f"- [{item.get('status')}] {item.get('content')}" for item in todos)
            block = f"【任务清单】\n{rows}"
            summary.pending = f"{summary.pending.strip()}\n\n{block}".strip()
        summary_text = cap_summary_text(
            summary.render(), self.summary_output_max_chars)
        session.apply_compaction(summary_text, cut)
        return CompactionOutcome(
            before=before,
            kept=len(session.messages),
            removed=cut,
            summary_chars=len(summary_text),
        )


async def compact_for_overflow(
    compactor: Compactor,
    session: Session,
    *,
    on_usage: Callable[[dict[str, Any]], None] | None = None,
) -> CompactionOutcome | None:
    """context-too-long 后的强制压缩（loop 压缩重发接口）。

    loop 接法：
        try:
            reply = await provider.complete(payload)
        except ProviderError as exc:
            if not is_context_overflow(exc) or compactor is None:
                raise
            outcome = await compact_for_overflow(compactor, session,
                                                 on_usage=record_usage)
            if outcome is None:
                raise
            payload = rebuild_payload(session)  # 重新 build，不能复用旧 payload
            reply = await provider.complete(payload)  # 只重发一次
    返回 None 表示没有可压缩内容（只剩锚点/当前回合），调用方应原样抛错。
    """
    return await compactor.compact(session, on_usage=on_usage, force=True)

__all__ = [
    "COMPACTION_PREFIX",
    "COMPACTION_SUFFIX",
    "DEFAULT_FIXED_OVERHEAD_CHARS",
    "SPILL_MAX_TOTAL_BYTES",
    "SUMMARIZATION_PROMPT",
    "SUMMARIZATION_SYSTEM_PROMPT",
    "SUMMARY_INPUT_MAX_CHARS",
    "SUMMARY_OUTPUT_MAX_CHARS",
    "CompactionBudget",
    "CompactionOutcome",
    "Compactor",
    "StructuredSummary",
    "cap_summary_text",
    "compact_for_overflow",
    "compaction_budget_from_config",
    "estimate_chars",
    "extract_identifiers",
    "fallback_summary",
    "fixed_overhead_chars",
    "is_compaction_marker",
    "is_context_overflow",
    "parse_structured_summary",
    "render_structured_summary",
    "resolve_compaction_budget",
    "select_cut",
    "serialize_messages",
    "spill_tool_result",
    "summarize",
]
