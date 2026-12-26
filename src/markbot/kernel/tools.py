"""工具注册表与工具执行上下文。"""

from __future__ import annotations

import inspect
import json
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from markbot.api.execution import ExecutionEnvironment
from markbot.api.extension import Command
from markbot.api.tool import Tool
from markbot.api.ui import UI, NullUI
from markbot.kernel.execution import LocalExecution
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.session import ACTIVE_TOOLS_KEY

# 按 routing category 的工具子集（固定开销降档）：simple_qa 只带少量只读
# 工具 + load_tools 逃生口（被子集挡住的 direct 工具与 deferred 工具都可
# 经 load_tools 按名激活，见 SessionToolCatalog）；编码/评审/长任务等
# 其余类别给全集，避免误分类把干活工具藏起来。None = 全集。
SIMPLE_QA_TOOLS = frozenset({
    "load_tools", "read_file", "list_dir", "glob_files", "grep_search",
    "memory_search", "memory_read", "list_skills", "read_skill",
    "fetch_url", "web_search", "todo_read",
    "echo",  # 诊断工具；非 debug 档由 loop 的 expose_debug_tools 过滤
})
CATEGORY_TOOL_SUBSETS: dict[str, frozenset[str] | None] = {
    "simple_qa": SIMPLE_QA_TOOLS,
    "coding": None,
    "review": None,
    "long_task": None,
    "multi_step": None,
    "general": None,
}


def tool_subset_for_category(category: str | None) -> frozenset[str] | None:
    """类别 -> 工具子集；未知类别给全集（fail-open，不藏工具）。"""
    return CATEGORY_TOOL_SUBSETS.get(str(category or ""))


@dataclass
class Conflict:
    tool: str
    winner: str
    loser: str


class ToolRegistry:
    """同名工具按优先级取高者；冲突记录但不静默合并。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._origins: dict[str, str] = {}
        self._priority: dict[str, int] = {}
        self.conflicts: list[Conflict] = []
        # schema 缓存：注册表变更（register 成功）即失效。旧实现每步重建
        # 全部 schema（pydantic model_json_schema），31 个工具纯属浪费。
        self._version = 0
        self._schema_cache: dict[tuple, tuple[list[dict[str, Any]], int]] = {}

    def register(self, tool: Tool, *, origin: str = "builtin", priority: int = 0) -> bool:
        current = self._tools.get(tool.name)
        if current is not None:
            winner_priority = self._priority[tool.name]
            if priority <= winner_priority:
                self.conflicts.append(Conflict(tool.name, self._origins[tool.name], origin))
                return False
            self.conflicts.append(Conflict(tool.name, origin, self._origins[tool.name]))
        self._tools[tool.name] = tool
        self._origins[tool.name] = origin
        self._priority[tool.name] = priority
        self._version += 1
        self._schema_cache.clear()
        return True

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def origin_of(self, name: str) -> str:
        return self._origins.get(name, "unknown")

    def names(self) -> list[str]:
        return sorted(self._tools)

    def all(self) -> list[Tool]:
        return [self._tools[name] for name in self.names()]

    def schemas(
        self,
        expose: tuple[str, ...] = ("direct",),
        active: Any = (),
        only: Collection[str] | None = None,
    ) -> list[dict[str, Any]]:
        """返回发给模型的工具 schema（带缓存，注册表变更时失效）。

        ``expose="deferred"`` 的工具不常驻提示词，只有被本会话 ``load_tools`` 激活后
        才出现在后续请求里；``hidden`` 永不下发。``only`` 是类别工具子集：
        direct 工具只下发子集内的，被挡住的 direct 工具经 load_tools 激活
        后同样追加在末尾（逃生口）。常驻工具保持排序稳定，激活工具追加在
        末尾：中途加载不改变已缓存前缀里的工具顺序。返回列表副本，
        schema dict 本体共享（调用方不得改写）。
        """
        return list(self._schemas_cached(expose, active, only)[0])

    def schemas_chars(
        self,
        expose: tuple[str, ...] = ("direct",),
        active: Any = (),
        only: Collection[str] | None = None,
    ) -> int:
        """schemas() 的 JSON 字符数（与缓存同生命周期，不重复序列化）。"""
        return self._schemas_cached(expose, active, only)[1]

    def _schemas_cached(
        self, expose: tuple[str, ...], active: Any, only: Collection[str] | None
    ) -> tuple[list[dict[str, Any]], int]:
        active_names = frozenset(str(name) for name in (active or ()))
        only_names = None if only is None else frozenset(str(name) for name in only)
        key = (self._version, tuple(expose), active_names, only_names)
        hit = self._schema_cache.get(key)
        if hit is not None:
            return hit
        tools = self.all()
        selected = [
            tool for tool in tools
            if tool.expose in expose and (only_names is None or tool.name in only_names)
        ]
        names = {tool.name for tool in selected}
        selected.extend(
            tool
            for tool in tools
            if tool.name in active_names
            and tool.name not in names
            and tool.expose != "hidden"
            and (tool.expose == "deferred" or only_names is not None)
        )
        schemas = [tool.schema() for tool in selected]
        chars = len(json.dumps(schemas, ensure_ascii=False))
        if len(self._schema_cache) > 64:
            self._schema_cache.clear()
        self._schema_cache[key] = (schemas, chars)
        return schemas, chars

    def deferred_tools(self) -> list[Tool]:
        return [tool for tool in self.all() if tool.expose == "deferred"]

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools


@dataclass
class CommandRegistry:
    _commands: dict[str, tuple[Command, str]] = field(default_factory=dict)
    conflicts: list[Conflict] = field(default_factory=list)

    def register(self, command: Command, *, origin: str = "builtin", priority: int = 0) -> bool:
        existing = self._commands.get(command.name)
        if existing and priority <= existing[1]:
            self.conflicts.append(Conflict(command.name, existing[0].name, origin))
            return False
        self._commands[command.name] = (command, priority)
        return True

    def get(self, name: str) -> Command | None:
        entry = self._commands.get(name)
        return entry[0] if entry else None

    def names(self) -> list[str]:
        return sorted(self._commands)

    def all(self) -> list[Command]:
        return [self._commands[n][0] for n in self.names()]


def tool_summary(tool: Tool, limit: int = 96) -> str:
    """工具目录里的一行说明：截取描述的第一句，避免目录本身撑大上下文。"""
    text = " ".join(str(tool.description or "").split())
    if len(text) <= limit:
        return text
    for sep in ("。", "；", ". ", "; "):
        index = text.find(sep)
        if 0 < index < limit:
            return text[: index + len(sep)].strip()
    return text[:limit].rstrip() + "…"


class SessionToolCatalog:
    """会话级按需工具目录：让模型用 ``load_tools`` 激活未常驻工具。

    可激活范围 = deferred 工具 + 被类别子集挡住的 direct 工具（simple_qa
    逃生口：误分类时模型仍能按名加载 write_file 等）。激活状态放在
    ``session.metadata['_active_tools']`` 并按会话保留、跨回合不清零
    （旧实现每回合清零，模型每轮都要重新 load_tools，白费一步）；
    归档时写入 ``SessionMeta.active_tools``，``Session.load`` 恢复后继续生效；
    上限 MAX_ACTIVE 防无限膨胀。目录排序可注入 ranker（工具学习
    成功率+延迟加权），缺省按名。
    """

    ACTIVE_KEY = ACTIVE_TOOLS_KEY
    MAX_ACTIVE = 64

    def __init__(
        self,
        registry: ToolRegistry,
        session: Any,
        *,
        only: Collection[str] | None = None,
        ranker: Callable[[list[str]], list[str]] | None = None,
    ) -> None:
        self.registry = registry
        self.session = session
        self._only = None if only is None else {str(name) for name in only}
        self._ranker = ranker

    def active(self) -> list[str]:
        metadata = getattr(self.session, "metadata", None)
        if not isinstance(metadata, dict):
            return []
        value = metadata.get(self.ACTIVE_KEY) or []
        return [str(item) for item in value]

    def _store(self, names: list[str]) -> None:
        metadata = getattr(self.session, "metadata", None)
        if not isinstance(metadata, dict):
            return
        metadata[self.ACTIVE_KEY] = sorted(set(names))[: self.MAX_ACTIVE]

    def _loadable(self) -> dict[str, Tool]:
        """当前未常驻、可经 load_tools 激活的工具（deferred + 子集挡住的 direct）。"""
        out: dict[str, Tool] = {}
        for tool in self.registry.all():
            if tool.expose == "deferred":
                out[tool.name] = tool
            elif (
                tool.expose == "direct"
                and self._only is not None
                and tool.name not in self._only
            ):
                out[tool.name] = tool
        return out

    def _ranked(self, names: list[str]) -> list[str]:
        if self._ranker is None:
            return sorted(names)
        try:
            ranked = [name for name in self._ranker(list(names)) if name in names]
        except Exception:  # noqa: BLE001 - 排序失败退回按名，不挡加载
            return sorted(names)
        return ranked + sorted(set(names) - set(ranked))

    def catalog(self, query: str = "") -> list[dict[str, str]]:
        terms = [term for term in str(query or "").lower().split() if term]
        loadable = self._loadable()
        rows: list[dict[str, str]] = []
        for name in self._ranked(list(loadable)):
            tool = loadable[name]
            haystack = f"{tool.name} {tool.description}".lower()
            if terms and not (
                all(term in haystack for term in terms)
                or any(term == tool.name or tool.name.startswith(term + "_") for term in terms)
            ):
                continue
            rows.append({"name": tool.name, "summary": tool_summary(tool)})
        return rows

    def activate(self, *, names: list[str] | None = None, query: str = "") -> dict[str, Any]:
        loadable = self._loadable()
        resident = {
            tool.name
            for tool in self.registry.all()
            if tool.expose == "direct"
            and (self._only is None or tool.name in self._only)
        }
        active = set(self.active())
        activated: list[str] = []
        already: list[str] = []
        unknown: list[str] = []

        def take(key: str) -> None:
            if key in active:
                if key not in already and key not in activated:
                    already.append(key)
            elif key not in activated:
                activated.append(key)
                active.add(key)

        for raw in names or []:
            name = str(raw or "").strip()
            if not name:
                continue
            if name in loadable:
                matches = [name]
            elif name in resident:
                if name not in already:
                    already.append(name)
                continue
            else:
                matches = [
                    key for key in loadable if key == name or key.startswith(name + "_")
                ]
            if not matches:
                unknown.append(name)
                continue
            for key in self._ranked(matches):
                take(key)
        query_text = str(query or "").strip()
        if query_text:
            terms = [term for term in query_text.lower().split() if term]
            matched = []
            for key, tool in loadable.items():
                haystack = f"{key} {tool.description}".lower()
                if (
                    all(term in haystack for term in terms)
                    or any(term == key or key.startswith(term + "_") for term in terms)
                ):
                    matched.append(key)
            for key in self._ranked(matched):
                take(key)
        if activated:
            self._store(list(active))
        return {
            "activated": activated,
            "already": already,
            "unknown": unknown,
            "catalog": self.catalog(query_text) if (not activated and not already) else [],
        }


class ToolCancelled(RuntimeError):
    """工具已被超时/回合取消标记；同步 handler 应尽快停止副作用并返回。"""


class KernelToolContext:
    """实现 ``markbot.api.ToolContext``。

    取消标记：同步 handler 跑在守护线程里，超时后线程无法强杀。Loop
    超时/取消时调用 :meth:`cancel`，handler 可轮询 ``cancelled`` 或在
    副作用前调用 :meth:`check_cancelled` 及时停手，避免超时后仍在
    写文件/发请求而调用方以为它没执行。
    """

    def __init__(
        self,
        *,
        session: Any,
        policy: PermissionPolicy,
        secrets: Mapping[str, str] | None = None,
        ui: UI | None = None,
        env: ExecutionEnvironment | None = None,
        subagent: Any = None,
        vision: Any = None,
        tool_catalog: Any = None,
    ) -> None:
        self.session = session
        self._subagent = subagent
        self._vision = vision
        # load_tools 元工具通过它访问注册表并按会话激活 deferred 工具
        self.tool_catalog = tool_catalog
        # 主模型能否直接看图（AgentLoop 按 ContextBuilder.vision 设置；ADR 0015）
        self.main_vision = False
        self.policy = policy
        self.env = env or LocalExecution(
            policy.root,
            guard=getattr(policy, "guard", None),
            os_sandbox_mode=getattr(policy, "os_sandbox", "off"),
        )
        self._secrets = secrets or {}
        self._ui = ui or NullUI()
        self._cancel_event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()

    def check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise ToolCancelled("工具已被取消（超时或回合中断），停止执行")

    async def run_subagent(
        self,
        prompt: str,
        *,
        tools: list[str],
        max_steps: int = 20,
        label: str = "sub",
        role: str = "",
    ) -> dict[str, Any]:
        """在独立子会话里运行一个子代理，只返回结果摘要（ADR 0013）。

        role 供运行器按角色选模型（explorer 不用 coder 档）；旧运行器
        不接受 role 参数时退回不带 role 的调用，保持兼容。
        """
        if self._subagent is None:
            raise RuntimeError("当前环境不支持子代理")
        kwargs: dict[str, Any] = {"tools": tools, "max_steps": max_steps, "label": label}
        try:
            params = inspect.signature(self._subagent).parameters
        except (TypeError, ValueError):
            params = {}
        if "role" in params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        ):
            kwargs["role"] = role or label
        return await self._subagent(self.session, prompt, **kwargs)

    async def describe_image(self, path: str, question: str = "") -> str:
        """交给视觉模型描述图片（ADR 0015）；没有可用的视觉模型时抛 RuntimeError。"""
        if self._vision is None:
            raise RuntimeError("当前环境没有可用的视觉模型")
        return await self._vision(path, question)

    @property
    def vision_available(self) -> bool:
        return self._vision is not None

    def secret_names(self) -> list[str]:
        """已配置的密钥名（只有名字，没有值），供定时任务预检等使用。"""
        return sorted(name for name, value in self._secrets.items() if value)

    def secret(self, name: str) -> str:
        value = self._secrets.get(name)
        if not value:
            raise KeyError(f"未配置密钥: {name}")
        return value

    async def confirm(self, title: str, message: str) -> bool:
        # unrestricted 是完全可信任档位：工具自身的确认（长期记忆覆盖/删除、
        # 非内置技能脚本、浏览器/桌面/MCP 动作等）也一律不再询问。
        # 只跳过「询问」；能力清单、受保护路径与 strict 拒绝仍由 PermissionPolicy 生效。
        if getattr(self.policy, "full_trust", False) or (
            str(getattr(self.policy, "profile", "") or "") == "unrestricted"
        ):
            return True
        return await self._ui.confirm(title, message)


__all__ = [
    "CATEGORY_TOOL_SUBSETS",
    "SIMPLE_QA_TOOLS",
    "CommandRegistry",
    "Conflict",
    "KernelToolContext",
    "SessionToolCatalog",
    "ToolCancelled",
    "ToolRegistry",
    "tool_subset_for_category",
    "tool_summary",
]
