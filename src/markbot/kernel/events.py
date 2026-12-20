"""事件总线：按注册顺序执行，block 短路。

非阻断事件的钩子异常被隔离（单个扩展失败不影响其它扩展）；阻断事件
（``BLOCKABLE``）的钩子异常 fail-closed：钩子本意是把关，把关者崩了
不能等于放行。
"""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from markbot.api.events import BLOCKABLE

Handler = Callable[..., Any]


@dataclass
class EventOutcome:
    blocked: bool = False
    block_reason: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[str, list[tuple[str, Handler]]] = defaultdict(list)

    def subscribe(self, event: str, owner: str, handler: Handler) -> Callable[[], None]:
        entry = (owner, handler)
        self._handlers[event].append(entry)

        def unsubscribe() -> None:
            if entry in self._handlers[event]:
                self._handlers[event].remove(entry)

        return unsubscribe

    def handler_count(self, event: str | None = None) -> int:
        if event is None:
            return sum(len(v) for v in self._handlers.values())
        return len(self._handlers.get(event, ()))

    async def emit(self, event: str, **kwargs: Any) -> EventOutcome:
        outcome = EventOutcome()
        for owner, handler in list(self._handlers.get(event, ())):
            try:
                result = handler(**kwargs)
                if inspect.isawaitable(result):
                    result = await result
            except Exception as exc:  # noqa: BLE001 - 钩子异常按事件类型处置（见模块说明）
                outcome.data.setdefault("errors", []).append({"owner": owner, "error": str(exc)})
                if event in BLOCKABLE:
                    outcome.blocked = True
                    outcome.block_reason = (
                        f"阻断钩子 {owner} 异常，已按 fail-closed 拦截: {exc}"
                    )
                    break
                continue
            if isinstance(result, dict):
                if result.get("block"):
                    outcome.blocked = True
                    outcome.block_reason = result.get("reason")
                    break
                if isinstance(result.get("data"), dict):
                    outcome.data.update(result["data"])
        return outcome

    def emit_sync(self, event: str, **kwargs: Any) -> EventOutcome:
        """同步上下文触发事件；已经在事件循环里时转为后台任务。

        阻断事件在事件循环里无法同步等待钩子结果：与其假装放行，不如
        fail-closed 返回 blocked，调用方应改用 ``await emit``。
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.emit(event, **kwargs))
        if event in BLOCKABLE:
            return EventOutcome(
                blocked=True,
                block_reason=f"阻断事件 {event} 不能在事件循环里同步触发，已按 fail-closed 拦截",
            )
        asyncio.ensure_future(self.emit(event, **kwargs))
        return EventOutcome()


__all__ = ["EventBus", "EventOutcome", "Handler"]
