"""最小 UI 契约：确认框与文本输出。"""

from __future__ import annotations

import asyncio
import sys
from typing import Protocol

from markbot.api.style import enabled as style_enabled
from markbot.api.style import paint, symbols


class UI(Protocol):
    def info(self, message: str) -> None: ...

    def status(self, message: str) -> None:
        """执行过程提示（模型请求、工具调用等）。"""
        ...

    def warn(self, message: str) -> None: ...

    def error(self, message: str) -> None: ...

    async def confirm(self, title: str, message: str) -> bool: ...

    async def prompt(self, label: str) -> str: ...


# 过程提示的语义分类：只决定图标与颜色，不改变消息本身的文字。
_STATUS_STYLES: tuple[tuple[str, str, str], ...] = (
    ("调用工具", "arrow", "cyan"),
    ("工具完成", "ok", "green"),
    ("工具失败", "fail", "red"),
    ("权限拒绝", "warn", "yellow"),
    ("工具被拦截", "warn", "yellow"),
    ("未知工具", "warn", "yellow"),
    ("重复工具调用", "warn", "yellow"),
    ("提醒", "warn", "yellow"),
)
_STATUS_DEFAULT = ("bullet", "gray")


class ConsoleUI:
    """终端 UI；非交互时确认一律拒绝。

    纯文本（非 tty / NO_COLOR）下的输出与旧版逐字节一致：``· message``、
    ``warning: ...``、``error: ...``。只有真正的交互终端才追加图标与颜色，
    这样管道、日志与测试拿到的仍是稳定格式。
    """

    def __init__(
        self, *, interactive: bool | None = None, show_status: bool = True
    ) -> None:
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.show_status = show_status

    @property
    def styled(self) -> bool:
        return self.interactive and style_enabled()

    def info(self, message: str) -> None:
        print(message)

    def status(self, message: str) -> None:
        if not (self.interactive and self.show_status):
            return
        if not self.styled:
            print(f"· {message}", file=sys.stderr, flush=True)
            return
        sym = symbols()
        glyph, tone = _STATUS_DEFAULT
        for prefix, icon, color in _STATUS_STYLES:
            if message.startswith(prefix):
                glyph, tone = icon, color
                break
        head = paint(getattr(sym, glyph), tone, "bold")
        body = message if tone in {"red", "yellow"} else paint(message, "dim")
        print(f"  {head} {body}", file=sys.stderr, flush=True)

    def warn(self, message: str) -> None:
        prefix = paint("warning:", "yellow", "bold") if self.styled else "warning:"
        print(f"{prefix} {message}", file=sys.stderr)

    def error(self, message: str) -> None:
        prefix = paint("error:", "red", "bold") if self.styled else "error:"
        print(f"{prefix} {message}", file=sys.stderr)

    async def confirm(self, title: str, message: str) -> bool:
        if not self.interactive:
            return False
        try:
            answer = await asyncio.to_thread(input, self._confirm_label(title, message))
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return False
        return answer.strip().lower() in {"y", "yes"}

    async def prompt(self, label: str) -> str:
        return await asyncio.to_thread(input, paint(label, "cyan") if self.styled else label)

    def _confirm_label(self, title: str, message: str) -> str:
        if not self.styled:
            return f"{title}\n{message}\n[y/N] "
        body = "\n".join(f"    {line}" for line in str(message).splitlines())
        head = f"{paint(symbols().warn, 'yellow', 'bold')} {paint(title, 'bold')}"
        return f"\n  {head}\n{body}\n  {paint('[y/N]', 'bold')} "


class NullUI:
    def info(self, message: str) -> None:
        pass

    def status(self, message: str) -> None:
        pass

    def warn(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        pass

    async def confirm(self, title: str, message: str) -> bool:
        return False

    async def prompt(self, label: str) -> str:
        return ""


__all__ = ["ConsoleUI", "NullUI", "UI"]
