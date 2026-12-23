"""子代理：``spawn_agent``（ADR 0013）。

主代理把独立的子任务（探索代码、评审改动、写/跑测试、调研）派给子代理：子代理在独立子会话里运行，
有自己的步数上限与工具子集，只把结果摘要返回给主会话——主会话的上下文只增加这份摘要。

角色：
- 内置 ``explorer``（只读探索）、``reviewer``（评审，只读 + 静态检查）、``tester``（写测试并运行）、
  ``researcher``（网页调研）、``general``（除子代理外的全部工具）；
- 能力包或学习层的 ``sub_agents/<name>.md`` 可以新增/覆盖角色：正文是角色说明，可选 frontmatter
  ``tools: [read_file, grep_search]`` 指定工具。

一次回复里的多个 ``spawn_agent`` 会并行执行（上限 ``[subagents] max_parallel``）。子代理的权限、
确认 UI 与工作区和主代理相同，不能再派生子代理。

结果统一为五段结构：结论 / 证据 / 改动文件 / 风险 / 未完成。子代理被要求按
``【结论】`` 等标题输出，:func:`parse_subagent_result` 可解析该结构（容错
``## 结论``、``结论：``、``**结论**`` 与英文标题）；旧角色的纯文本输出无标题时
整段作为结论，其余字段为空。改动文件以运行器上报的实际文件集合为准并入。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import threading
import weakref
from typing import Any

import yaml
from pydantic import BaseModel, Field

from markbot.api import EventName, ExtensionAPI, Tool, ToolResult

READ_ONLY = [
    "read_file", "list_dir", "glob_files", "grep_search", "file_outline",
    "git_status", "git_diff", "git_log", "memory_search", "list_skills", "read_skill", "read_skill_file",
]
WRITE = ["edit_file", "apply_patch", "write_file"]

BUILTIN_ROLES: dict[str, dict[str, Any]] = {
    "explorer": {
        "description": "只读探索：定位相关代码、理清调用关系与现状",
        "tools": READ_ONLY,
        "prompt": (
            "你是代码探索子代理，只读不改。用 grep_search / file_outline / read_file 找到与任务相关的代码，"
            "理清调用关系、数据流与现有约定。输出：结论（直接回答问题）、关键文件与行号、依据（引用代码片段），"
            "以及你不确定的地方。不要给出没有读过代码就做出的推测。"
        ),
    },
    "reviewer": {
        "description": "代码评审：找出改动里的缺陷、风险与遗漏",
        "tools": [*READ_ONLY, "run_checks"],
        "prompt": (
            "你是代码评审子代理，只读不改。重点看正确性（边界条件、错误处理、并发、资源释放）、"
            "安全（注入、越权、密钥）、与项目约定的一致性、测试是否覆盖。可以运行 run_checks。"
            "输出按严重程度分组（必须修复 / 建议修复 / 可选），每条写明 文件:行号、问题、原因、修改建议；"
            "没有问题就明确说没有发现问题。"
        ),
    },
    "tester": {
        "description": "测试：补充测试用例并运行，报告结果",
        "tools": [*READ_ONLY, *WRITE, "run_tests", "run_checks"],
        "prompt": (
            "你是测试子代理。先读被测代码与已有测试，按项目已有的测试风格补充用例（覆盖正常路径、边界与错误），"
            "只修改/新增测试文件，不修改被测代码；然后用 run_tests 运行。输出：新增/修改了哪些测试、运行结果、"
            "发现的被测代码缺陷（附失败用例与原因）。"
        ),
    },
    "researcher": {
        "description": "调研：查找资料并整理成带来源的结论",
        "tools": ["fetch_url", "web_search", "memory_search", "read_file", "grep_search"],
        "prompt": (
            "你是调研子代理。围绕任务查找可靠来源，提取关键事实与数据，整理成结论。"
            "每条关键事实附来源链接；区分事实与推测；信息不足时说明缺口。"
        ),
    },
    "general": {
        "description": "通用：可以使用除子代理以外的全部工具",
        "tools": ["*"],
        "prompt": "你是子代理，独立完成分配给你的子任务，完成后给出简洁、完整的结果。",
    },
}


RESULT_SECTIONS = ("conclusion", "evidence", "changed_files", "risks", "unfinished")
_SECTION_LABELS: dict[str, str] = {
    "conclusion": "结论",
    "evidence": "证据",
    "changed_files": "改动文件",
    "risks": "风险",
    "unfinished": "未完成",
}
_SECTION_ALIASES: dict[str, str] = {
    "结论": "conclusion", "結論": "conclusion", "任务结果": "conclusion",
    "conclusion": "conclusion", "summary": "conclusion",
    "证据": "evidence", "依据": "evidence", "evidence": "evidence",
    "改动文件": "changed_files", "修改文件": "changed_files", "变更文件": "changed_files",
    "changed files": "changed_files", "changed_files": "changed_files",
    "files changed": "changed_files",
    "风险": "risks", "risks": "risks", "risk": "risks",
    "未完成": "unfinished", "未完成事项": "unfinished", "遗留事项": "unfinished",
    "待办": "unfinished", "unfinished": "unfinished", "todo": "unfinished",
}
# 标题行：## 结论 / 【结论】 / **结论** / 结论：正文 / Conclusion: text
_HEADING_RE = re.compile(
    r"^(?:#{1,6}\s*)?(?:【\s*(?P<bracket>[^】]{1,20})\s*】"
    r"|\*\*\s*(?P<bold>[^*]{1,20}?)\s*\*\*"
    r"|(?P<plain>[A-Za-z_ ]{3,20}|[\u4e00-\u9fff]{2,6}))"
    r"\s*(?P<colon>[:：])?\s*(?P<rest>.*)$"
)
_EMPTY_FILE_MARKERS = {"", "无", "无改动", "没有改动", "none", "n/a", "-", "—"}

RESULT_FORMAT_INSTRUCTION = (
    "最终回复必须按以下五段结构输出（标题单独一行、不要改名、不要省略，"
    "某段无内容时写「无」；角色要求的细节放进【结论】或【证据】）：\n"
    "【结论】\n直接回答任务的结果\n"
    "【证据】\n文件:行号、命令与测试输出、来源链接等依据\n"
    "【改动文件】\n逐行列出你修改/新增的文件路径，无改动写「无」\n"
    "【风险】\n不确定点、副作用、需要主代理复核的地方\n"
    "【未完成】\n没做完或被阻塞的事项，无则写「无」"
)


def _heading_of(line: str) -> tuple[str, str] | None:
    """识别段标题行，返回 (字段名, 标题后同行正文)；普通正文返回 None。"""
    match = _HEADING_RE.match(line.strip())
    if not match:
        return None
    label = (match.group("bracket") or match.group("bold") or match.group("plain") or "").strip()
    field = _SECTION_ALIASES.get(label.lower())
    if field is None:
        return None
    rest = match.group("rest").strip()
    # 裸标题（无括号/加粗/冒号）只认整行就是标题，避免把正文句子误切段
    if match.group("plain") and not match.group("colon") and rest:
        return None
    return field, rest


def _parse_changed_files(text: str) -> list[str]:
    files: list[str] = []
    for chunk in re.split(r"[\n、，,;；]+", text):
        item = chunk.strip().lstrip("-*•·").strip()
        item = re.sub(r"^\d+[.)、]\s*", "", item).strip("` ").strip()
        # 「src/a.py：新增解析」只取路径部分（前缀像路径时才切）
        for sep in ("：", " - ", " — "):
            head, found, _ = item.partition(sep)
            if found and ("/" in head or "." in head) and " " not in head.strip():
                item = head.strip("` ")
                break
        if item.lower() not in _EMPTY_FILE_MARKERS and item not in files:
            files.append(item)
    return files


def parse_subagent_result(
    text: str | None, *, changed_files: list[str] | None = None
) -> dict[str, Any]:
    """把子代理回复解析为统一结构（JSON 可序列化）。

    返回 ``{conclusion, evidence, changed_files: list[str], risks, unfinished,
    structured}``。无段标题的纯文本整段作为 ``conclusion``（``structured=False``，
    兼容旧角色输出）；有标题时标题前的前言并入结论。``changed_files`` 为运行器
    上报的实际改动文件，优先并入并去重。
    """
    raw = str(text or "").strip()
    sections: dict[str, list[str]] = {name: [] for name in RESULT_SECTIONS}
    preamble: list[str] = []
    current: str | None = None
    structured = False
    for line in raw.splitlines():
        heading = _heading_of(line)
        if heading is not None:
            current, rest = heading
            structured = True
            if rest:
                sections[current].append(rest)
        elif current is None:
            preamble.append(line)
        else:
            sections[current].append(line)
    if not structured:
        parsed: dict[str, Any] = {
            "conclusion": raw, "evidence": "", "changed_files": [],
            "risks": "", "unfinished": "", "structured": False,
        }
    else:
        conclusion_parts = ["\n".join(preamble).strip(), "\n".join(sections["conclusion"]).strip()]
        parsed = {
            "conclusion": "\n\n".join(part for part in conclusion_parts if part),
            "evidence": "\n".join(sections["evidence"]).strip(),
            "changed_files": _parse_changed_files("\n".join(sections["changed_files"])),
            "risks": "\n".join(sections["risks"]).strip(),
            "unfinished": "\n".join(sections["unfinished"]).strip(),
            "structured": True,
        }
    merged: list[str] = []
    for name in [*(changed_files or []), *parsed["changed_files"]]:
        cleaned = str(name).strip()
        if cleaned and cleaned not in merged:
            merged.append(cleaned)
    parsed["changed_files"] = merged
    return parsed


def format_subagent_result(result: dict[str, Any]) -> str:
    """把结构化结果渲染为规范五段文本（与解析格式互逆）。"""
    lines: list[str] = []
    for field in RESULT_SECTIONS:
        lines.append(f"【{_SECTION_LABELS[field]}】")
        if field == "changed_files":
            files = [str(name) for name in result.get(field) or []]
            lines.extend([f"- {name}" for name in files] or ["无"])
        else:
            lines.append(str(result.get(field) or "").strip() or "无")
        lines.append("")
    return "\n".join(lines).strip()


def _fit_result(result: dict[str, Any], limit: int) -> dict[str, Any]:
    """把渲染结果压进字符上限：先截证据/结论，保住改动文件/风险/未完成段。"""
    fitted = dict(result)
    note = "\n…（子代理结果过长，此段已截断）"
    for field in ("evidence", "conclusion", "risks", "unfinished"):
        excess = len(format_subagent_result(fitted)) - limit
        if excess <= 0:
            break
        value = str(fitted.get(field) or "")
        keep = max(0, len(value) - excess - len(note))
        if keep < len(value):
            fitted[field] = value[:keep].rstrip() + note
    return fitted


def _parse_role(text: str) -> dict[str, Any]:
    body = text.lstrip("\ufeff")
    meta: dict[str, Any] = {}
    if body.startswith("---"):
        parts = body.split("\n---", 1)
        if len(parts) == 2:
            try:
                loaded = yaml.safe_load(parts[0][3:]) or {}
                meta = loaded if isinstance(loaded, dict) else {}
            except yaml.YAMLError:
                meta = {}
            body = parts[1].lstrip("-\n")
    tools = meta.get("tools")
    if isinstance(tools, str):
        tools = [item.strip() for item in tools.split(",") if item.strip()]
    first_line = body.strip().splitlines()[0][:80] if body.strip() else ""
    return {
        "description": str(meta.get("description") or first_line),
        "tools": [str(item) for item in tools] if isinstance(tools, list) else READ_ONLY,
        "prompt": body.strip(),
    }


def roles(session: Any) -> dict[str, dict[str, Any]]:
    out = {name: dict(spec) for name, spec in BUILTIN_ROLES.items()}
    custom = getattr(getattr(session, "runtime", None), "sub_agents", None) or {}
    for name, text in custom.items():
        out[str(name)] = _parse_role(str(text))
    return out


def _available(session: Any) -> list[str]:
    tools = getattr(getattr(session, "runtime", None), "tools", None)
    names = getattr(tools, "names", None)
    return list(names()) if callable(names) else []


class SpawnIn(BaseModel):
    task: str = Field(description="交给子代理的完整任务说明：目标、范围、需要返回什么（子代理看不到主会话历史）")
    role: str = Field(default="explorer", description="角色：explorer / reviewer / tester / researcher / general 或自定义角色")
    context: str = Field(default="", description="子代理需要知道的背景（相关文件、已知结论、约束）")
    tools: list[str] = Field(default_factory=list, description="在角色工具集内进一步缩小工具列表（不能超出角色定义）")
    max_steps: int = Field(default=0, ge=0, le=60, description="步数上限；0 用默认值")


class EmptyIn(BaseModel):
    pass


# 并行上限用信号量排队而非报错：超限的 spawn 等前面的完成再跑
# （旧实现直接返回错误，模型还得自己重试）。按 (会话, 事件循环) 建
# 信号量；引用计数归零或事件循环关闭即清理，避免多次会话后表无限增长。
_ACTIVE: dict[str, int] = {}
# key -> [limit, semaphore, users, weakref(loop)]
_SEMAPHORES: dict[tuple[str, int], list[Any]] = {}
_LOCK = threading.Lock()


def _prune_closed_semaphores_locked() -> None:
    for key, entry in list(_SEMAPHORES.items()):
        loop_ref = entry[3] if len(entry) > 3 else None
        loop = loop_ref() if callable(loop_ref) else None
        if loop is None or loop.is_closed():
            _SEMAPHORES.pop(key, None)


def _acquire_semaphore(key: str, limit: int) -> tuple[tuple[str, int], list[Any]]:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    with _LOCK:
        _prune_closed_semaphores_locked()
        map_key = (key, loop_id)
        entry = _SEMAPHORES.get(map_key)
        if (
            entry is None
            or entry[0] != limit
            or (len(entry) > 3 and entry[3]() is not loop)
        ):
            entry = [limit, asyncio.Semaphore(limit), 0, weakref.ref(loop)]
            _SEMAPHORES[map_key] = entry
        entry[2] += 1
        return map_key, entry


def _release_semaphore(map_key: tuple[str, int], entry: list[Any]) -> None:
    with _LOCK:
        entry[2] = max(0, int(entry[2]) - 1)
        if entry[2] == 0 and _SEMAPHORES.get(map_key) is entry:
            _SEMAPHORES.pop(map_key, None)


def _semaphore_for(key: str, limit: int) -> asyncio.Semaphore:
    """兼容旧调用：返回该 key 的信号量（仍由 spawn 的引用计数负责清理）。"""
    map_key, entry = _acquire_semaphore(key, limit)
    _release_semaphore(map_key, entry)
    return entry[1]


def _runner_accepts_kwarg(runner: Any, name: str) -> bool:
    """只看签名绑定阶段决定能否传 ``role``，不靠运行时 TypeError 重试。"""
    try:
        signature = inspect.signature(runner)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name
        for param in signature.parameters.values()
    )


def _settings(config: Any) -> dict[str, Any]:
    section = (config or {}).get("subagents") if isinstance(config, dict) else None
    return section if isinstance(section, dict) else {}


def setup(api: ExtensionAPI) -> None:
    settings = _settings(getattr(api, "config", None))
    default_steps = int(settings.get("max_steps") or 20)
    max_parallel = max(1, int(settings.get("max_parallel") or 3))
    result_chars = max(1000, int(settings.get("result_max_chars") or 8000))

    async def spawn_agent(ctx, args: SpawnIn) -> ToolResult:
        runner = getattr(ctx, "run_subagent", None)
        if not callable(runner):
            return ToolResult.error("当前环境不支持子代理")
        session = ctx.session
        if (getattr(session, "metadata", None) or {}).get("subagent"):
            return ToolResult.error("子代理不能再派生子代理")
        catalog = roles(session)
        spec = catalog.get(args.role)
        if spec is None:
            return ToolResult.error(f"未知角色: {args.role}。可用角色：{'、'.join(catalog)}")
        available = _available(session)
        # 工具集只能取交集：角色定义 ∩ 当前可用 ∩ 本次请求（请求只能缩小，
        # 不能把只读角色扩成可写；"*" 只在角色本身为全量时有效）
        role_tools = list(spec["tools"])
        if "*" in role_tools:
            allowed = [name for name in available if name not in {"spawn_agent", "list_agents"}]
        else:
            allowed = [name for name in role_tools if name in available]
        if args.tools:
            requested = set(args.tools)
            tools = [name for name in allowed if name in requested]
        else:
            tools = allowed
        tools = list(dict.fromkeys(
            name for name in tools if name not in {"spawn_agent", "list_agents"}
        ))
        if not tools:
            return ToolResult.error("子代理没有可用工具：检查 tools 参数或角色定义")
        key = str(getattr(session, "id", ""))
        prompt = (
            f"{spec['prompt']}\n\n## 任务\n{args.task.strip()}"
            + (f"\n\n## 背景\n{args.context.strip()}" if args.context.strip() else "")
            + f"\n\n完成后直接给出结果（不要寒暄）。{RESULT_FORMAT_INSTRUCTION}"
        )
        map_key, semaphore_entry = _acquire_semaphore(key, max_parallel)
        semaphore = semaphore_entry[1]
        try:
            async with semaphore:  # 超限排队等待，不报错
                with _LOCK:
                    _ACTIVE[key] = _ACTIVE.get(key, 0) + 1
                try:
                    kwargs: dict[str, Any] = {
                        "prompt": prompt,
                        "tools": tools,
                        "max_steps": args.max_steps or default_steps,
                        "label": args.role,
                    }
                    if _runner_accepts_kwarg(runner, "role"):
                        kwargs["role"] = args.role
                    outcome = await runner(**kwargs)
                finally:
                    with _LOCK:
                        remaining = _ACTIVE.get(key, 1) - 1
                        if remaining > 0:
                            _ACTIVE[key] = remaining
                        else:
                            _ACTIVE.pop(key, None)
        finally:
            _release_semaphore(map_key, semaphore_entry)
        text = str(outcome.get("text") or "").strip()
        reason = outcome.get("stopped_reason")
        head = (
            f"[子代理 {args.role} · {outcome.get('steps', 0)} 步 · 工具调用 {outcome.get('tool_calls', 0)} 次"
            + ("" if reason == "completed" else f" · 结束原因 {reason}") + "]"
        )
        # 统一五段结构：纯文本整段作结论；实际改动文件以运行器上报为准并入。
        parsed = parse_subagent_result(text, changed_files=outcome.get("changed_files") or [])
        if outcome.get("error") and not parsed["unfinished"]:
            parsed["unfinished"] = f"子代理错误：{outcome['error']}"
        if not text and not parsed["conclusion"]:
            parsed["conclusion"] = "（子代理没有返回内容）"
        parsed = _fit_result(parsed, result_chars)
        body = format_subagent_result(parsed)
        if len(body) > result_chars:  # 改动文件清单本身超限时的兜底
            body = body[:result_chars] + f"\n…（子代理结果过长，已截断到 {result_chars} 字符）"
        return ToolResult(
            content=f"{head}\n{body}",
            is_error=reason not in ("completed", "max_steps") and not text,
            details={
                **{k: outcome.get(k) for k in
                   ("session_id", "steps", "tool_calls", "stopped_reason", "usage")},
                "changed_files": parsed["changed_files"],
                "result": parsed,
            },
        )

    async def list_agents(ctx, args: EmptyIn) -> ToolResult:
        catalog = roles(ctx.session)
        lines = [
            f"- {name}: {spec.get('description', '')}（工具：{'、'.join(spec['tools'][:8])}{'…' if len(spec['tools']) > 8 else ''}）"
            for name, spec in catalog.items()
        ]
        return ToolResult(content="可用子代理角色：\n" + "\n".join(lines))

    def _on_session_end(*_args: Any, **kwargs: Any) -> None:
        session = kwargs.get("session")
        if session is None:
            return
        key = str(getattr(session, "id", ""))
        with _LOCK:
            for map_key in [item for item in _SEMAPHORES if item[0] == key]:
                _SEMAPHORES.pop(map_key, None)
            _ACTIVE.pop(key, None)

    api.on(EventName.SESSION_END, _on_session_end)

    api.register_tool(
        Tool(
            name="spawn_agent",
            description=(
                "把独立的子任务交给子代理在独立会话里完成，只返回结果摘要（节省主会话上下文）。"
                "适合：并行探索多处代码、评审改动、补测试、调研。一次回复里的多个调用会并行执行。"
                "子代理看不到主会话历史，task 要写完整"
            ),
            params=SpawnIn,
            handler=spawn_agent,
            # 子代理实际能用的工具各自走权限策略；spawn 本身只是会话级调度
            capabilities=frozenset({"ui"}),
            timeout_s=1800.0,
            concurrency_safe=True,
        )
    )
    api.register_tool(
        Tool(name="list_agents", description="列出可用的子代理角色", params=EmptyIn, handler=list_agents,
             capabilities=frozenset({"ui"}), safe_readonly=True)
    )


__all__ = [
    "BUILTIN_ROLES",
    "RESULT_FORMAT_INSTRUCTION",
    "RESULT_SECTIONS",
    "format_subagent_result",
    "parse_subagent_result",
    "roles",
    "setup",
]
