"""CLI 统一终端呈现：共享配色、状态行、面板与表格。

只负责展示，不参与任何业务判断：
- 是否上色复用 ``markbot.api.style`` 的探测与降级（TTY / ``NO_COLOR`` /
  ``MARKBOT_COLOR``），不在这里重新造开关；
- 富文本布局使用项目已有依赖 rich，配色与 ``chat`` / ``config`` 向导一致；
- 非彩色终端（管道、重定向、CI 日志）自动退回纯文本行，保持输出干净。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from rich import box
from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from markbot.api import style as api_style

ACCENT = "#6B9BFA"
BORDER = "#4E5254"
TEXT = "#A9B7C6"
MUTED = "#80868B"
SUCCESS = "#6AAB73"
WARN = "#E5C07B"
ERROR = "#E06C75"
ORANGE = "#FF8700"

TONE_COLORS = {
    "accent": ACCENT,
    "text": TEXT,
    "muted": MUTED,
    "success": SUCCESS,
    "warn": WARN,
    "error": ERROR,
    "orange": ORANGE,
}


def tone_color(tone: str) -> str:
    return TONE_COLORS.get(tone, MUTED)


def _plain(value: Any) -> str:
    if isinstance(value, Text):
        return value.plain
    return str(value)


def _renderable(value: Any) -> RenderableType:
    if isinstance(value, (Text,)):
        return value
    if isinstance(value, str):
        return Text(value, style=TEXT)
    return value


class CliUI:
    """一套 stdout/stderr 视图：彩色终端走 rich，其余退回纯文本。"""

    def __init__(
        self,
        *,
        rich: bool | None = None,
        console: Console | None = None,
        err_console: Console | None = None,
    ) -> None:
        self.rich = api_style.enabled() if rich is None else rich
        no_color = not self.rich
        self.out = console or Console(no_color=no_color, highlight=False)
        self.err = err_console or Console(
            stderr=True, no_color=no_color, highlight=False
        )

    # ------------------------------------------------------------------ 单行
    def line(self, text: str, *, tone: str = "text", err: bool = False) -> None:
        stream = self.err if err else self.out
        if not self.rich or tone == "text":
            stream.print(text, soft_wrap=True)
            return
        stream.print(Text(text, style=tone_color(tone)), soft_wrap=True)

    def ok(self, message: str) -> None:
        if not self.rich:
            self.out.print(message, soft_wrap=True)
            return
        line = Text("  ")
        line.append(api_style.symbols().ok, style=f"bold {SUCCESS}")
        line.append(" ")
        line.append(message, style=SUCCESS)
        self.out.print(line, soft_wrap=True)

    def info(self, message: str) -> None:
        self.line(message, tone="muted")

    def warning(self, message: str) -> None:
        if not self.rich:
            self.err.print(f"warning: {message}", soft_wrap=True)
            return
        line = Text()
        line.append("warning:", style=f"bold {WARN}")
        line.append(f" {message}")
        self.err.print(line, soft_wrap=True)

    def error(self, message: str) -> None:
        if not self.rich:
            self.err.print(f"error: {message}", soft_wrap=True)
            return
        line = Text()
        line.append("error:", style=f"bold {ERROR}")
        line.append(f" {message}")
        self.err.print(line, soft_wrap=True)

    def pass_line(self, message: str) -> None:
        if not self.rich:
            self.out.print(f"PASS {message}", soft_wrap=True)
            return
        line = Text("  ")
        line.append(api_style.symbols().ok, style=f"bold {SUCCESS}")
        line.append(" ")
        line.append(message, style=TEXT)
        self.out.print(line, soft_wrap=True)

    def fail_line(self, message: str) -> None:
        if not self.rich:
            self.err.print(f"FAIL {message}", soft_wrap=True)
            return
        line = Text("  ")
        line.append(api_style.symbols().fail, style=f"bold {ERROR}")
        line.append(" ")
        line.append(message, style=ERROR)
        self.err.print(line, soft_wrap=True)

    def badge(
        self, text: str, *, tone: str = "success", symbol: str | None = "ok"
    ) -> Any:
        """带色状态标签：彩色模式下返回 Text，纯文本模式返回原文。"""
        if not self.rich:
            return text
        color = tone_color(tone)
        line = Text()
        if symbol:
            glyph = getattr(api_style.symbols(), symbol)
            line.append(f"{glyph} ", style=f"bold {color}")
        line.append(text, style=color)
        return line

    # ------------------------------------------------------------- 面板/表格
    def panel(
        self,
        title: str | None,
        rows: Sequence[tuple[str, Any]],
        *,
        footer: str | None = None,
    ) -> None:
        if not self.rich:
            if title:
                self.out.print(title)
            for label, value in rows:
                text = _plain(value)
                if label:
                    self.out.print(f"  {label}: {text}")
                else:
                    self.out.print(f"  {text}")
            if footer:
                self.out.print(f"  {footer}")
            return
        grid = Table.grid(padding=(0, 2))
        if any(label for label, _ in rows):
            grid.add_column(style=MUTED, no_wrap=True)
            grid.add_column(style=TEXT, overflow="fold")
        else:
            grid.add_column(style=TEXT, overflow="fold")
        for label, value in rows:
            cell = _renderable(value)
            if label:
                grid.add_row(Text(label, style=MUTED), cell)
            else:
                grid.add_row(cell)
        content: RenderableType = grid
        if footer:
            content = Group(grid, Text(""), Text(footer, style=MUTED))
        self.out.print()
        self.out.print(
            Panel(
                content,
                title=Text(title, style=f"bold {TEXT}") if title else None,
                border_style=BORDER,
                padding=(1, 2),
            )
        )

    def table(
        self,
        title: str | None,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        footer: str | None = None,
    ) -> None:
        if not rows:
            return
        if not self.rich:
            if title:
                self.out.print(title)
            widths = [api_style.width(column) for column in columns]
            for row in rows:
                for index, cell in enumerate(row):
                    widths[index] = max(widths[index], api_style.width(_plain(cell)))
            if columns:
                header = "  ".join(
                    api_style.pad(column, widths[index])
                    for index, column in enumerate(columns)
                )
                self.out.print(f"  {header.rstrip()}")
            for row in rows:
                cells = [
                    api_style.pad(_plain(cell), widths[index])
                    for index, cell in enumerate(row)
                ]
                self.out.print(f"  {'  '.join(cells).rstrip()}")
            if footer:
                self.out.print(f"  {footer}")
            return
        table = Table(
            title=Text(title, style=f"bold {TEXT}") if title else None,
            box=box.ROUNDED,
            border_style=BORDER,
            header_style=f"bold {ACCENT}",
            padding=(0, 1),
        )
        for column in columns:
            table.add_column(column)
        for row in rows:
            table.add_row(*(_renderable(cell) for cell in row))
        self.out.print()
        self.out.print(table)
        if footer:
            self.out.print(Text(f"  {footer}", style=MUTED))

    def log_tail(self, lines: Sequence[str], *, title: str = "日志末尾") -> None:
        if not lines:
            return
        if not self.rich:
            self.err.print(f"--- {title} ---")
            for line in lines:
                self.err.print(line)
            return
        self.err.print()
        self.err.print(
            Panel(
                Text("\n".join(lines), style=MUTED),
                title=Text(title, style=f"bold {TEXT}"),
                border_style=BORDER,
                padding=(1, 1),
            )
        )
