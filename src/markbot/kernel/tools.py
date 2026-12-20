"""工具注册表与工具执行上下文。"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from markbot.api.execution import ExecutionEnvironment
from markbot.api.extension import Command
from markbot.api.tool import Tool
from markbot.api.ui import UI, NullUI
from markbot.kernel.execution import LocalExecution
from markbot.kernel.permissions import PermissionPolicy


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
        self, expose: tuple[str, ...] = ("direct",), active: Any = ()
    ) -> list[dict[str, Any]]:
        """返回发给模型的工具 schema。

        ``expose="deferred"`` 的工具不常驻提示词，只有被本会话 ``load_tools`` 激活后
        才出现在后续请求里（压缩上下文占用与工具选择噪音）；``hidden`` 永不下发。
        常驻工具保持排序稳定，激活的 deferred 工具追加在末尾：中途加载不改变已缓存
        前缀里的工具顺序。
        """
        active_names = set(active or ())
        tools = self.all()
        selected = [tool for tool in tools if tool.expose in expose]
        names = {tool.name for tool in selected}
        selected.extend(
            tool
            for tool in tools
            if tool.expose == "deferred" and tool.name in active_names and tool.name not in names
        )
        return [tool.schema() for tool in selected]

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
    """会话级按需工具目录：让模型用 ``load_tools`` 激活 deferred 工具。

    激活状态放在 ``session.metadata['_active_tools']``，只在当前回合有效；
    ``Kernel._drive`` 在回合结束时清理，避免临时加载的 schema 永久占用后续回合。
    """

    ACTIVE_KEY = "_active_tools"

    def __init__(self, registry: ToolRegistry, session: Any) -> None:
        self.registry = registry
        self.session = session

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
        metadata[self.ACTIVE_KEY] = sorted(set(names))

    def catalog(self, query: str = "") -> list[dict[str, str]]:
        terms = [term for term in str(query or "").lower().split() if term]
        rows: list[dict[str, str]] = []
        for tool in self.registry.deferred_tools():
            haystack = f"{tool.name} {tool.description}".lower()
            if terms and not (
                all(term in haystack for term in terms)
                or any(term == tool.name or tool.name.startswith(term + "_") for term in terms)
            ):
                continue
            rows.append({"name": tool.name, "summary": tool_summary(tool)})
        return rows

    def activate(self, *, names: list[str] | None = None, query: str = "") -> dict[str, Any]:
        deferred = {tool.name: tool for tool in self.registry.deferred_tools()}
        direct = {
            tool.name
            for tool in self.registry.all()
            if tool.expose != "deferred"
        }
        active = set(self.active())
        activated: list[str] = []
        already: list[str] = []
        unknown: list[str] = []
        for raw in names or []:
            name = str(raw or "").strip()
            if not name:
                continue
            if name in deferred:
                matches = [name]
            elif name in direct:
                if name not in already:
                    already.append(name)
                continue
            else:
                matches = [
                    key for key in deferred if key == name or key.startswith(name + "_")
                ]
            if not matches:
                unknown.append(name)
                continue
            for key in matches:
                if key in active:
                    if key not in already:
                        already.append(key)
                elif key not in activated:
                    activated.append(key)
                    active.add(key)
        query_text = str(query or "").strip()
        if query_text:
            terms = [term for term in query_text.lower().split() if term]
            for key, tool in deferred.items():
                haystack = f"{key} {tool.description}".lower()
                if not (
                    all(term in haystack for term in terms)
                    or any(term == key or key.startswith(term + "_") for term in terms)
                ):
                    continue
                if key in active:
                    if key not in already and key not in activated:
                        already.append(key)
                elif key not in activated:
                    activated.append(key)
                    active.add(key)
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
        self, prompt: str, *, tools: list[str], max_steps: int = 20, label: str = "sub"
    ) -> dict[str, Any]:
        """在独立子会话里运行一个子代理，只返回结果摘要（ADR 0013）。"""
        if self._subagent is None:
            raise RuntimeError("当前环境不支持子代理")
        return await self._subagent(
            self.session, prompt, tools=tools, max_steps=max_steps, label=label
        )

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
        return await self._ui.confirm(title, message)


__all__ = [
    "CommandRegistry",
    "Conflict",
    "KernelToolContext",
    "SessionToolCatalog",
    "ToolCancelled",
    "ToolRegistry",
    "tool_summary",
]
