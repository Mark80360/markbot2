"""运行时视图：把四条车道的贡献合成为 Kernel 唯一认识的形态。"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from markbot.api.extension import Command
from markbot.api.tool import Tool
from markbot.kernel.tools import CommandRegistry, ToolRegistry
from markbot.schema.hashing import tree_hash

DEFAULT_SYSTEM_PROMPT = """你是 MarkBot，一个边界清晰、可审计的个人助手。

工作方式：
- 先确认目标与约束，再动手；信息不足时说明缺口，不要编造。
- 优先使用已注册工具完成可验证的操作，不要臆测文件内容或命令输出。
- 技能只提供索引，需要时用 read_skill 读取正文，再按正文执行；先查技能索引和已有记忆里的命令，
  不要从头摸索一个已经沉淀过的工具流程。
- 工具列表只含常用工具；需要浏览器、表格、Git 进阶、后台进程、系统诊断、桌面操作，
  或已接入的 MCP 服务工具时，先用 load_tools 按工具名、关键词或服务前缀加载
  （例如 load_tools(query="browser")、load_tools(names=["mcp_github"])），再调用。
- 同一轮里互不依赖的工具调用一次性全部发出（例如同时读多个文件、同时跑多个查询），
  不要等一个结果再发下一个；只有后一步依赖前一步结果时才串行。摸清一个工具的多条查询
  合并进一次 run_command，脚本里完成循环与解析，只输出简洁摘要（通常不超过 30 行），
  不要把整篇 HTML/JSON 或长列表原样打印进上下文。
- 工具结果被落盘时，上下文里只有预览；用 <env> 里的工具结果目录或 index.txt 找到需要的
  文件，再用 read_file 分段读取，不要把整份文件回读进上下文。
- 确认某工具或接口不支持所需能力后，最多再用 1–2 次调用确认就停止探测，直接向用户说明
  限制并给出替代方案或询问；不要用 strings/grep/反复换参数去证明它不支持。
- 交付物要落盘，并在回复中给出路径与关键结论；任务明确要求直接输出成品全文时按任务要求输出。
"""

MINIMAL_GUARDRAILS = """- 不得绕过权限策略；越权请求应直接报告。
- 写文件、执行命令、网络访问前遵守确认策略。
- 密钥只在工具边界使用，绝不写入回复、日志或文件。需要密钥时只引用名称，交给工具在执行时注入
  （run_command 的 secrets 参数）；不要读取配置文件、日志或环境去获取密钥值，
  也不要还原、拆分或编码被遮蔽的 [REDACTED]。
- 用户在对话里主动提供、并明确要求使用的凭证（网站 Cookie、一次性口令等）属于用户授权：
  可以在本次任务里按要求使用，只是不要在回复里复述、不要写进长期记忆；
  被遮蔽成 [REDACTED] 的部分请用户换一种方式提供，不要猜。
- 自己能做什么以工具列表和 <env> 为准（例如「对话渠道」说明了能否发图片/文件），
  不要臆测「没有接入」「不支持」；确实受限时说明是哪条规则或哪个配置项。
- MarkBot 数据目录受保护：技能与长期记忆只能用 memory_* 工具写入，不要用文件或命令工具
  直接修改；临时脚本与数据写到工作区或 MarkBot 临时目录（默认 ~/.markbot/workspace）。
- 不要重启或停止 markbot gateway / serve 进程（会中断正在进行的回合和其他任务）；
  需要重启时只告诉用户要执行的命令，由用户自己执行。
- 无人值守会话没有确认对象：内联解释器（python -c / node -e / sh -c）与命令替换（$(...)）
  会被拒绝，脚本写到工作区文件里执行。
- 工具结果被替换为「触发上游内容安全策略」的占位文本时，说明这段内容已不在上下文里；
  不要凭印象复述或编造，需要时换一种方式重新获取，取不到就如实说明缺失。"""

DEFAULT_GUARDRAILS = MINIMAL_GUARDRAILS + """
- 工具失败时如实报告错误，并尝试可替代的路径；超时或权限被拒时不要原样重试同一调用
  （超时就缩小范围或改后台执行，权限被拒就换成可静态检查的写法或报告给用户）。
- 使用用户提供的临时凭证时，临时文件放在会话临时目录、用完删除。"""

# 原生 agent 模型档位：只保留环境/工具事实与安全契约，不把工作方式教学写进系统提示。
MINIMAL_SYSTEM_PROMPT = """你是 MarkBot，一个在本机运行、可审计的个人助手。

- 以用户当前请求、项目约定与工具返回的事实为准；信息不足先查证，不要编造。
- 只常驻常用工具；需要浏览器、表格、Git 进阶、后台进程或 MCP 服务等工具时先用 load_tools 加载。
- 交付物落盘，并在回复中给出路径与关键结论；任务明确要求直接输出成品全文时按任务要求输出；
  完成前确认改动已按项目要求验证。
- 环境、时间、工作目录、渠道能力以 <env> 为准；技能与工具按各自索引和描述的指引使用。"""


SKILL_NAME_MAX = 64
SKILL_DESCRIPTION_MAX = 1024
SKILL_ASSET_MAX_CHARS = 40_000
SKILL_RAW_MAX_CHARS = 20_000

# 与 Agent Skills 约定一致：小写、数字、单个短横线，且不以短横线收尾。
_SKILL_NAME = re.compile(r"^(?!.*--)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    path: Path
    source: str
    allowed_tools: tuple[str, ...] = ()
    auto_invocable: bool = True
    priority: int = 0
    requires_bins: tuple[str, ...] = ()
    requires_env: tuple[str, ...] = ()


@dataclass
class Strategy:
    system_prompt: str = ""
    guardrails: str = ""
    memory: str = ""
    tool_notes: str = ""
    prompts: list[str] = field(default_factory=list)
    origins: dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        parts = [
            self.system_prompt,
            self.guardrails,
            self.memory,
            self.tool_notes,
        ]
        parts.extend(self.prompts)
        return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _split_frontmatter(text: str) -> tuple[str, str]:
    stripped = text.lstrip("\ufeff")
    if not stripped.startswith("---"):
        return "", stripped
    lines = stripped.splitlines()
    if len(lines) < 2:
        return "", stripped
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            head = "\n".join(lines[1:index])
            body = "\n".join(lines[index + 1 :])
            return head, body
    return "", stripped


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _requirements(data: dict[str, Any]) -> dict[str, Any]:
    """读取 ``requires``；兼容 ``metadata.markbot`` / ``metadata.markbot``。"""
    requires = data.get("requires")
    if isinstance(requires, dict):
        return requires
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        for key in ("markbot", "markbot"):
            payload = metadata.get(key)
            if isinstance(payload, dict) and isinstance(payload.get("requires"), dict):
                return payload["requires"]
    return {}


def validate_skill_metadata(data: Any, directory: str) -> str | None:
    """检查技能 frontmatter 的身份契约；合规返回 None，否则返回原因。"""
    if not isinstance(data, dict):
        return "frontmatter 不是映射"
    name = data.get("name")
    if not isinstance(name, str) or not name:
        return "缺少 name"
    if name != directory:
        return f"name 必须与目录名一致（期望 {directory}）"
    if len(name) > SKILL_NAME_MAX or _SKILL_NAME.fullmatch(name) is None:
        return f"name 必须是小写短横线格式且不超过 {SKILL_NAME_MAX} 字符"
    description = data.get("description")
    if not isinstance(description, str) or not 1 <= len(description.strip()) <= SKILL_DESCRIPTION_MAX:
        return f"description 必须是 1~{SKILL_DESCRIPTION_MAX} 字符的字符串"
    allowed = data.get("allowed-tools", data.get("allowed_tools"))
    if allowed is not None and not isinstance(allowed, (str, list)):
        return "allowed-tools 必须是字符串或列表"
    requires = data.get("requires")
    if requires is not None and not isinstance(requires, dict):
        return "requires 必须是映射"
    return None


def parse_skill(
    path: Path,
    origin: str = "builtin",
    priority: int = 0,
    *,
    strict_dir: bool = True,
) -> tuple[SkillMeta | None, str]:
    """解析 SKILL.md，返回 ``(元数据, 错误原因)``。

    ``strict_dir=False`` 只用于导入：校验 frontmatter 内容，但允许所在目录名与 ``name``
    不一致（导入后会落到以 ``name`` 命名的目录，再做一次严格校验）。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"读取失败: {exc}"
    head, _ = _split_frontmatter(text)
    try:
        data = yaml.safe_load(head) if head.strip() else {}
    except yaml.YAMLError as exc:
        return None, f"frontmatter YAML 不合法: {exc}"
    declared = str(data.get("name") or "") if isinstance(data, dict) else ""
    error = validate_skill_metadata(data, path.parent.name if strict_dir else declared)
    if error is not None or not isinstance(data, dict):
        return None, error or "frontmatter 不是映射"
    requires = _requirements(data)
    return (
        SkillMeta(
            name=str(data["name"]).strip(),
            description=str(data["description"]).strip(),
            path=path,
            source=origin,
            allowed_tools=tuple(_string_list(data.get("allowed-tools", data.get("allowed_tools")))),
            auto_invocable=not bool(data.get("disable-model-invocation", False)),
            priority=priority,
            requires_bins=tuple(_string_list(requires.get("bins"))),
            requires_env=tuple(_string_list(requires.get("env"))),
        ),
        "",
    )


@dataclass(frozen=True)
class _SkillRoot:
    path: Path
    origin: str
    priority: int
    # 包技能守卫：(包目录, 批准时 hash)。刷新时复核，hash 变了就跳过该根
    # 的全部技能（内容已不是用户批准的那份，需重新 trust）。learned/内置
    # 不设守卫，运行期写入自动刷新。
    guard_dir: Path | None = None
    guard_hash: str = ""


def _skill_files(root: Path) -> list[Path]:
    files: list[Path] = []
    direct = root / "SKILL.md"
    if direct.is_file():
        files.append(direct)
    try:
        children = sorted(root.iterdir())
    except OSError:
        return files
    for child in children:
        candidate = child / "SKILL.md"
        if child.is_dir() and candidate.is_file():
            files.append(candidate)
    return files


def _clip_lines(header: str, lines: list[str], max_chars: int) -> str:
    marker = f"\n[… 技能索引已截断，共 {len(lines)} 个，用 list_skills 查看全部]"
    limit = max(max_chars - len(marker), len(header))
    kept: list[str] = []
    total = len(header)
    for line in lines:
        if total + 1 + len(line) > limit:
            break
        kept.append(line)
        total += 1 + len(line)
    body = header + ("\n" + "\n".join(kept) if kept else "")
    return body + marker


def _index_summary(description: str, limit: int = 160) -> str:
    """技能索引里只放一行短说明：正文已在 SKILL.md，索引过长会拖慢每轮请求。"""
    first = next(
        (line.strip() for line in str(description or "").splitlines() if line.strip()), ""
    )
    if len(first) <= limit:
        return first
    for sep in ("。", "；", "; ", ". ", "! ", "? "):
        index = first.find(sep)
        if 0 < index < limit:
            return first[: index + len(sep)].strip()
    return first[:limit].rstrip() + "…"


class SkillIndex:
    """技能索引：启动时只加载元数据，正文与附带资源按需读取。

    每次访问都会比对目录指纹，因此学习层在运行期写入的
    ``skills/<name>/SKILL.md`` 无需重启或手动 reload 就能进入索引。
    """

    def __init__(self) -> None:
        self._skills: dict[str, SkillMeta] = {}
        self._roots: list[_SkillRoot] = []
        self._fingerprint: tuple[tuple[str, int | None, int], ...] | None = None
        # index_prompt 渲染缓存：键 = (技能指纹, max_chars)。指纹每步仍
        # stat 校验（失效条件不变：任一 SKILL.md mtime/size/增删变化即
        # 指纹变化），命中时跳过重渲染与 missing_requirements 的 which 探测。
        self._index_cache: dict[tuple[Any, int], str] = {}
        self._lock = threading.RLock()
        self.warnings: list[str] = []

    def add_root(
        self,
        root: Path,
        *,
        origin: str,
        priority: int = 0,
        guard_dir: Path | None = None,
        guard_hash: str = "",
    ) -> None:
        # 目录可以暂不存在：学习层与项目技能会在运行期创建。
        with self._lock:
            self._roots.append(
                _SkillRoot(Path(root), origin, priority, guard_dir, guard_hash)
            )
            self._rebuild()
            self._fingerprint = self._scan_fingerprint()

    def _guard_ok(self, root: _SkillRoot) -> bool:
        if root.guard_dir is None or not root.guard_hash:
            return True
        try:
            return tree_hash(root.guard_dir) == root.guard_hash
        except OSError:
            return False

    def _rebuild(self) -> None:
        skills: dict[str, SkillMeta] = {}
        warnings: list[str] = []
        for root in self._roots:
            if not self._guard_ok(root):
                warnings.append(
                    f"包内容已变更（hash 与批准时不一致），技能已跳过: {root.path}"
                    "（确认内容后重新运行 markbot trust）"
                )
                continue
            for skill_file in _skill_files(root.path):
                meta, error = parse_skill(
                    skill_file, origin=root.origin, priority=root.priority
                )
                if meta is None:
                    warnings.append(f"技能已跳过（{error}）: {skill_file}")
                    continue
                existing = skills.get(meta.name)
                if existing and existing.priority >= meta.priority:
                    warnings.append(
                        f"技能重名，保留 {existing.source}: {meta.name}（忽略 {root.origin}）"
                    )
                    continue
                skills[meta.name] = meta
        self._skills = skills
        self.warnings = warnings

    def _scan_fingerprint(self) -> tuple[tuple[str, int | None, int], ...]:
        parts: list[tuple[str, int | None, int]] = []
        for root in self._roots:
            if root.guard_dir is not None and root.guard_hash:
                # 守卫根：指纹直接用包 hash，包内任何变化（含保留 mtime 的
                # 同尺寸改写、链接改指向）都触发刷新复核。包通常不大；
                # learned/内置无守卫，仍走便宜的 mtime 指纹。
                try:
                    digest = tree_hash(root.guard_dir)
                except OSError:
                    digest = ""
                marker = int(digest.split(":", 1)[-1][:15] or "0", 16) if digest else None
                parts.append((root.guard_dir.as_posix(), marker, 0))
                continue
            if not root.path.exists():
                parts.append((root.path.as_posix(), None, 0))
                continue
            for skill_file in _skill_files(root.path):
                try:
                    stat = skill_file.stat()
                except OSError:
                    continue
                parts.append((skill_file.as_posix(), stat.st_mtime_ns, stat.st_size))
        return tuple(parts)

    def _ensure_fresh(self) -> None:
        if not self._roots:
            return
        current = self._scan_fingerprint()
        if self._fingerprint is None:
            self._fingerprint = current
            return
        if current == self._fingerprint:
            return
        with self._lock:
            current = self._scan_fingerprint()
            if current == self._fingerprint:
                return
            self._rebuild()
            self._fingerprint = current

    def get(self, name: str) -> SkillMeta | None:
        self._ensure_fresh()
        return self._skills.get(name)

    def names(self) -> list[str]:
        self._ensure_fresh()
        return sorted(self._skills)

    def all(self) -> list[SkillMeta]:
        self._ensure_fresh()
        return [self._skills[name] for name in sorted(self._skills)]

    def __len__(self) -> int:
        self._ensure_fresh()
        return len(self._skills)

    @staticmethod
    def missing_requirements(meta: SkillMeta) -> list[str]:
        missing = [
            f"CLI: {binary}" for binary in meta.requires_bins if shutil.which(binary) is None
        ]
        missing.extend(
            f"ENV: {name}" for name in meta.requires_env if not os.environ.get(name)
        )
        return missing

    def index_prompt(self, max_chars: int = 8000) -> str:
        self._ensure_fresh()
        cache_key = (self._fingerprint, int(max_chars))
        cached = self._index_cache.get(cache_key)
        if cached is not None:
            return cached
        rendered = self._render_index_prompt(max_chars)
        if len(self._index_cache) > 8:
            self._index_cache.clear()
        self._index_cache[cache_key] = rendered
        return rendered

    def _render_index_prompt(self, max_chars: int = 8000) -> str:
        entries = [meta for meta in self.all() if meta.auto_invocable]
        if not entries:
            return ""

        available: list[SkillMeta] = []
        unavailable: list[SkillMeta] = []
        for meta in entries:
            (unavailable if self.missing_requirements(meta) else available).append(meta)

        def line(meta: SkillMeta, *, short: bool = False) -> str:
            desc = _index_summary(meta.description, 60 if short else 160)
            return f"- {meta.name}: {desc}"

        header = "可用技能："
        if available:
            base = header + "\n" + "\n".join(line(meta) for meta in available)
            if len(base) > max_chars:
                base = header + "\n" + "\n".join(line(meta, short=True) for meta in available)
            if len(base) > max_chars:
                base = _clip_lines(
                    header, [line(meta, short=True) for meta in available], max_chars
                )
        else:
            base = "可用技能：暂无（其余技能缺少依赖，见 list_skills）"

        if unavailable:
            note = "\n不可用技能（缺少依赖）：" + "、".join(meta.name for meta in unavailable)
            if len(base) + len(note) <= max_chars:
                base += note
        return base

    def search(self, query: str = "") -> list[SkillMeta]:
        """按名称/描述检索技能；空查询返回全部。"""
        self._ensure_fresh()
        needle = str(query or "").strip().lower()
        metas = self.all()
        if not needle:
            return metas
        terms = [term for term in needle.split() if term]
        return [
            meta
            for meta in metas
            if all(
                term in meta.name.lower() or term in meta.description.lower()
                for term in terms
            )
        ]

    def read_body(self, name: str) -> tuple[SkillMeta, str]:
        meta = self.get(name)
        if meta is None:
            raise KeyError(name)
        text = meta.path.read_text(encoding="utf-8", errors="replace")
        _, body = _split_frontmatter(text)
        # 兼容外部技能里的 {baseDir} 占位符，统一换成本技能所在目录。
        return meta, body.strip().replace("{baseDir}", str(meta.path.parent.resolve()))

    def read_skipped(
        self, name: str, *, max_chars: int = SKILL_RAW_MAX_CHARS
    ) -> tuple[Path, str] | None:
        """按目录名读取被跳过的技能原文（只读）。

        frontmatter 不合规时技能进不了索引，而学习层文件又不对 ``read_file`` 开放；
        不把原文交出去，模型就只能靠猜重写，往往越改越坏。
        """
        self._ensure_fresh()
        target = str(name or "").strip()
        # 技能名来自工具参数：不允许任何能跳出技能根目录的写法（含 Windows 盘符）
        if not target or target in {".", ".."} or any(
            char in target for char in ("/", "\\", ":")
        ):
            return None
        for root in self._roots:
            if not self._guard_ok(root):
                continue
            base = root.path.resolve()
            candidates = [base / target / "SKILL.md"]
            if base.name == target:
                # 根目录本身就是这个技能（_skill_files 也认这种布局）
                candidates.append(base / "SKILL.md")
            for path in candidates:
                try:
                    resolved = path.resolve()
                    resolved.relative_to(base)
                except (OSError, ValueError):
                    continue
                if not resolved.is_file():
                    continue
                try:
                    text = resolved.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return None
                if len(text) > max_chars:
                    text = text[:max_chars] + "\n…（已截断）"
                return resolved, text
        return None

    def read_asset(
        self,
        name: str,
        rel_path: str,
        *,
        max_chars: int = SKILL_ASSET_MAX_CHARS,
    ) -> tuple[SkillMeta, Path, str]:
        """读取技能目录内的附带文件（references/assets 等）。

        资源读取限定在该技能的目录内，越界直接拒绝，避免绕过工作区边界。
        """
        meta = self.get(name)
        if meta is None:
            raise KeyError(name)
        base = meta.path.parent.resolve()
        target = (base / rel_path).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise PermissionError(f"技能资源越界: {rel_path}") from exc
        if not target.is_file():
            raise FileNotFoundError(rel_path)
        text = target.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + "\n…（已截断）"
        return meta, target, text


def load_strategy_dir(directory: Path) -> Strategy | None:
    directory = Path(directory)
    if not directory.exists():
        return None
    strategy = Strategy()
    files = {
        "system_prompt": directory / "system_prompt.md",
        "guardrails": directory / "guardrails.md",
        "memory": directory / "memory.md",
    }
    for attr, path in files.items():
        if path.exists():
            setattr(strategy, attr, path.read_text(encoding="utf-8", errors="replace"))
    notes_dir = directory / "tool_notes"
    if notes_dir.exists():
        notes = [
            p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(notes_dir.glob("*.md"))
        ]
        strategy.tool_notes = "\n\n".join(n for n in notes if n.strip())
    return strategy


@dataclass
class SourceSet:
    name: str
    origin: str
    priority: int = 0
    tools: list[Tool] = field(default_factory=list)
    skill_roots: list[Path] = field(default_factory=list)
    # skill_root 路径 -> (包目录, 批准 hash)；见 SkillIndex 守卫
    skill_guards: dict[str, tuple[Path, str]] = field(default_factory=dict)
    strategy: Strategy | None = None
    sub_agents: dict[str, str] = field(default_factory=dict)
    commands: list[Command] = field(default_factory=list)
    providers: list[Any] = field(default_factory=list)
    subscriptions: list[tuple[str, str, Any]] = field(default_factory=list)
    entries: dict[str, list[Any]] = field(default_factory=dict)
    packages: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class RuntimeView:
    tools: ToolRegistry
    skills: SkillIndex
    strategy: Strategy
    sub_agents: dict[str, str]
    commands: CommandRegistry
    providers: list[Any]
    subscriptions: list[tuple[str, str, Any]]
    entries: dict[str, list[Any]]
    sources: dict[str, str]
    warnings: list[str]
    conflicts: list[Any]
    packages: list[dict[str, Any]]
    harness_snapshot: str | None = None
    # learned/ 是记忆与技能的落盘根；运行期记忆工具据此定位写入位置
    learned_dir: Path | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "tools": len(self.tools),
            "skills": len(self.skills),
            "commands": len(self.commands.names()),
            "sub_agents": len(self.sub_agents),
            "packages": len(self.packages),
            "sources": dict(sorted(self.sources.items())),
            "harness_snapshot": self.harness_snapshot,
        }

    def save_snapshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            **self.summary(),
            "packages": self.packages,
            "warnings": self.warnings,
            "conflicts": [
                {"name": c.tool, "winner": c.winner, "loser": c.loser} for c in self.conflicts
            ],
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def compose(sources: list[SourceSet]) -> RuntimeView:
    """按优先级合并：project > packages > learned > builtin。"""
    ordered = sorted(sources, key=lambda s: (s.priority, s.name))
    tools = ToolRegistry()
    skills = SkillIndex()
    commands = CommandRegistry()
    strategy = Strategy()
    sub_agents: dict[str, str] = {}
    providers: list[Any] = []
    subscriptions: list[tuple[str, str, Any]] = []
    entries: dict[str, list[Any]] = {}
    source_map: dict[str, str] = {}
    warnings: list[str] = []
    packages: list[dict[str, Any]] = []

    for source in ordered:
        for tool in source.tools:
            tools.register(tool, origin=source.origin, priority=source.priority)
        for root in source.skill_roots:
            guard = source.skill_guards.get(str(root))
            skills.add_root(
                root,
                origin=source.origin,
                priority=source.priority,
                guard_dir=guard[0] if guard else None,
                guard_hash=guard[1] if guard else "",
            )
        for command in source.commands:
            commands.register(command, origin=source.origin, priority=source.priority)
        providers.extend(source.providers)
        subscriptions.extend(source.subscriptions)
        for key, values in source.entries.items():
            entries.setdefault(key, []).extend(values)
        sub_agents.update(source.sub_agents)
        packages.extend(source.packages)
        warnings.extend(source.warnings)

        if source.strategy is not None:
            if source.strategy.system_prompt:
                strategy.system_prompt = source.strategy.system_prompt
            if source.strategy.guardrails:
                strategy.guardrails = (
                    f"{strategy.guardrails}\n\n{source.strategy.guardrails}".strip()
                    if strategy.guardrails
                    else source.strategy.guardrails
                )
            if source.strategy.memory:
                strategy.memory = source.strategy.memory
            if source.strategy.tool_notes:
                strategy.tool_notes = (
                    f"{strategy.tool_notes}\n\n{source.strategy.tool_notes}".strip()
                    if strategy.tool_notes
                    else source.strategy.tool_notes
                )
            strategy.prompts.extend(source.strategy.prompts)

    for tool in tools.all():
        source_map[tool.name] = tools.origin_of(tool.name)
    for meta in skills.all():
        source_map[f"skill:{meta.name}"] = meta.source

    warnings.extend(skills.warnings)
    return RuntimeView(
        tools=tools,
        skills=skills,
        strategy=strategy,
        sub_agents=sub_agents,
        commands=commands,
        providers=providers,
        subscriptions=subscriptions,
        entries=entries,
        sources=source_map,
        warnings=warnings,
        conflicts=tools.conflicts + commands.conflicts,
        packages=packages,
    )


def build_runtime_view(sources: list[SourceSet], learned_dir: Path | None = None) -> RuntimeView:
    view = compose(sources)
    if learned_dir is not None:
        view.learned_dir = Path(learned_dir)
        if view.learned_dir.exists():
            view.harness_snapshot = tree_hash(view.learned_dir)
    return view


__all__ = [
    "DEFAULT_GUARDRAILS",
    "DEFAULT_SYSTEM_PROMPT",
    "MINIMAL_GUARDRAILS",
    "MINIMAL_SYSTEM_PROMPT",
    "RuntimeView",
    "SkillIndex",
    "SkillMeta",
    "SourceSet",
    "Strategy",
    "build_runtime_view",
    "compose",
    "load_strategy_dir",
    "parse_skill",
]
