"""``markbot chat`` 的交互终端层：prompt_toolkit 输入 + rich 渲染。

非 TTY / 重定向场景由 ``main.cmd_chat`` 走旧的纯文本分支；这里只服务真正的
交互式终端：
- 带历史记录的 ``PromptSession``，Enter 发送、Alt+Enter / Shift+Enter 换行；
- 斜杠命令与技能名补全；
- 底部状态栏显示模型、权限档位、当前会话与绑定项目；
- rich Markdown 渲染回答、表格展示帮助与技能、状态/错误统一着色；
- 思考期间显示 spinner；工具进度消息到来时短暂暂停 spinner 再恢复。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style
from rich import box
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm
from rich.table import Table
from rich.text import Text

from markbot import __version__
from markbot.api import style as api_style
from markbot.api.ui import ConsoleUI
from markbot.cli import ui as cli_ui

_UI_ACCENT = cli_ui.ACCENT
_UI_BORDER = cli_ui.BORDER
_UI_TEXT = cli_ui.TEXT
_UI_MUTED = cli_ui.MUTED
_UI_SUCCESS = cli_ui.SUCCESS
_UI_WARN = cli_ui.WARN
_UI_ERROR = cli_ui.ERROR
_UI_ORANGE = cli_ui.ORANGE

__all__ = [
    "CHAT_COMMANDS",
    "ChatPrompt",
    "ChatUI",
    "build_prompt_session",
    "make_toolbar",
    "print_banner",
    "print_chat_help",
    "print_response",
    "print_session",
    "print_skills",
    "print_turn_footer",
]

_TONE_COLORS = {
    "cyan": _UI_ACCENT,
    "green": _UI_SUCCESS,
    "red": _UI_ERROR,
    "yellow": _UI_WARN,
    "gray": _UI_MUTED,
}

CHAT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "显示本帮助"),
    ("/new", "结束当前会话，下一条输入开启新会话"),
    ("/session", "显示当前会话 id"),
    ("/skills", "列出可用技能"),
    ("/skill:<name> [补充]", "直接运行技能"),
    ("/exit, /quit", "退出"),
)

_COMPLETION_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "显示帮助"),
    ("/new", "开启新会话"),
    ("/session", "查看会话 id"),
    ("/skills", "列出技能"),
    ("/skill:", "运行技能"),
    ("/exit", "退出"),
    ("/quit", "退出"),
)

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

_STOP_REASONS = {
    "max_steps": "达到步数上限",
    "budget": "预算用尽",
    "cancelled": "已取消",
    "blocked": "被事件拦截",
    "guarded": "被守卫拦截",
    "error": "出错",
}


def _prompt_style() -> Style:
    return Style.from_dict({
        "prompt": f"bold {_UI_ACCENT}",
        "continuation": _UI_MUTED,
        "bottom-toolbar": f"bg:#1e2227 {_UI_MUTED}",
        "bottom-toolbar.text": f"bg:#1e2227 {_UI_MUTED}",
        "completion-menu.completion": "bg:#1e2227 #a9b7c6",
        "completion-menu.completion.current": f"bg:#2c313a {_UI_ACCENT} bold",
        "completion-menu.meta.completion": "bg:#1e2227 #80868b",
        "completion-menu.meta.completion.current": "bg:#2c313a #80868b",
        "scrollbar.background": "bg:#1e2227",
        "scrollbar.button": "bg:#4e5254",
    })


def _sanitize_history(text: str) -> str:
    return "".join(ch for ch in text if not 0xD800 <= ord(ch) <= 0xDFFF)


class _SafeFileHistory(FileHistory):
    def store_string(self, string: str) -> None:
        super().store_string(_sanitize_history(string))


def _prepare_history_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.close(fd)
    elif os.name == "posix":
        with suppress(OSError):
            os.chmod(path, 0o600)
    return path


def _build_key_bindings() -> KeyBindings:
    """Enter 发送；Alt+Enter / Shift+Enter / Ctrl+Enter 插入换行。"""
    with suppress(Exception):
        from prompt_toolkit.input import ansi_escape_sequences as _aes

        _aes.ANSI_SEQUENCES.setdefault("\x1b[13;2u", Keys.ControlF3)

    kb = KeyBindings()

    @kb.add("enter")
    def _submit(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.current_buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _newline_alt(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.current_buffer.insert_text("\n")

    @kb.add("escape", Keys.ControlJ)
    def _newline_alt_lf(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.current_buffer.insert_text("\n")

    @kb.add(Keys.ControlF3)
    def _newline_shift(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.current_buffer.insert_text("\n")

    return kb


class _ChatCompleter(Completer):
    def __init__(self, skill_names: Callable[[], Iterable[str]]) -> None:
        self._skill_names = skill_names

    def get_completions(self, document: Document, complete_event: Any) -> Iterable[Completion]:
        _ = complete_event
        text = document.text_before_cursor
        if "\n" in text or not text.startswith("/"):
            return
        if text.startswith("/skill:"):
            prefix = text[len("/skill:") :]
            for name in self._skill_names():
                if name.startswith(prefix):
                    yield Completion(
                        name,
                        start_position=-len(prefix),
                        display=name,
                        display_meta="技能",
                    )
            return
        for command, description in _COMPLETION_COMMANDS:
            if command.startswith(text):
                yield Completion(
                    command,
                    start_position=-len(text),
                    display=command,
                    display_meta=description,
                )


class ChatPrompt:
    """封装 PromptSession，负责提示符、补全、历史和多行输入。"""

    def __init__(
        self,
        *,
        history_path: Path,
        skill_names: Callable[[], Iterable[str]],
        toolbar: Callable[[], Any] | None = None,
    ) -> None:
        self._session: Any = PromptSession(
            history=_SafeFileHistory(str(_prepare_history_file(history_path))),
            completer=_ChatCompleter(skill_names),
            complete_while_typing=True,
            complete_style=CompleteStyle.COLUMN,
            multiline=True,
            key_bindings=_build_key_bindings(),
            style=_prompt_style(),
            bottom_toolbar=toolbar,
            enable_open_in_editor=False,
            search_ignore_case=True,
            prompt_continuation=(
                lambda width, line_number, is_soft_wrap: [
                    (
                        "class:continuation",
                        " " * max(0, width - 2) + "↳ ",
                    )
                ]
            ),
        )

    def prompt(self) -> str:
        message = HTML(f"<b><style fg='{_UI_ACCENT}'>You</style> &gt; </b>")
        result = self._session.prompt(message)
        return str(result or "").strip()


def build_prompt_session(
    *,
    history_path: Path,
    skill_names: Callable[[], Iterable[str]],
    toolbar: Callable[[], Any] | None = None,
) -> ChatPrompt:
    return ChatPrompt(
        history_path=history_path,
        skill_names=skill_names,
        toolbar=toolbar,
    )


def make_toolbar(kernel: Any, project: str | None = None) -> Callable[[], list[tuple[str, str]]]:
    def toolbar() -> list[tuple[str, str]]:
        cfg = kernel.config
        model = cfg.agent.model or "未配置模型"
        session = kernel.session.id[:8] if getattr(kernel, "session", None) else "新会话"
        parts = [model, f"权限 {cfg.permissions.profile}", f"会话 {session}"]
        if project:
            parts.insert(0, f"项目 {project}")
        return [("class:bottom-toolbar", " " + "  ·  ".join(parts) + " ")]

    return toolbar


class ChatUI(ConsoleUI):
    """交互式终端 UI：rich 状态输出 + thinking spinner + 工具确认框。"""

    def __init__(self) -> None:
        super().__init__(interactive=True)
        no_color = not api_style.enabled()
        self.console = Console(no_color=no_color)
        self.err_console = Console(stderr=True, no_color=no_color)
        self._spinner: Any = None
        self._spinner_text = ""

    def _begin_spinner(self, text: str) -> None:
        if not (self.interactive and self.show_status):
            return
        self._spinner_text = text
        self._spinner = self.err_console.status(
            Text(text, style=f"dim {_UI_TEXT}"),
            spinner="dots",
            spinner_style=_UI_ACCENT,
        )
        self._spinner.start()

    def _stop_spinner(self) -> bool:
        spinner = self._spinner
        self._spinner = None
        if spinner is None:
            return False
        with suppress(Exception):
            spinner.stop()
        return True

    def _restart_spinner(self) -> None:
        if self._spinner_text:
            self._begin_spinner(self._spinner_text)

    def start_thinking(self, text: str = "思考中…") -> None:
        if self._spinner is None:
            self._begin_spinner(text)

    def stop_thinking(self) -> None:
        was_active = self._stop_spinner()
        if was_active:
            self._spinner_text = ""

    def _pause_spinner(self) -> bool:
        return self._stop_spinner()

    def _resume_spinner(self, was_active: bool) -> None:
        if was_active:
            self._restart_spinner()

    def _status_style(self, message: str) -> tuple[str, str]:
        sym = api_style.symbols()
        glyph, tone = _STATUS_DEFAULT
        for prefix, icon, color in _STATUS_STYLES:
            if message.startswith(prefix):
                glyph, tone = icon, color
                break
        return getattr(sym, glyph), tone

    def status(self, message: str) -> None:
        if not (self.interactive and self.show_status):
            return
        was_active = self._pause_spinner()
        try:
            glyph, tone = self._status_style(message)
            color = _TONE_COLORS.get(tone, _UI_MUTED)
            line = Text("  ")
            line.append(glyph, style=f"bold {color}")
            line.append(" ")
            line.append(message, style=color if tone in {"red", "yellow"} else _UI_MUTED)
            self.err_console.print(line)
        finally:
            self._resume_spinner(was_active)

    def warn(self, message: str) -> None:
        was_active = self._pause_spinner()
        try:
            line = Text()
            line.append("warning:", style=f"bold {_UI_WARN}")
            line.append(f" {message}")
            self.err_console.print(line)
        finally:
            self._resume_spinner(was_active)

    def error(self, message: str) -> None:
        was_active = self._pause_spinner()
        try:
            line = Text()
            line.append("error:", style=f"bold {_UI_ERROR}")
            line.append(f" {message}")
            self.err_console.print(line)
        finally:
            self._resume_spinner(was_active)

    async def confirm(self, title: str, message: str) -> bool:
        if not self.interactive:
            return False
        was_active = self._pause_spinner()
        try:
            def _ask() -> bool:
                self.err_console.print(
                    Panel(
                        Text(message),
                        title=f"[bold {_UI_WARN}]{escape(title)}[/]",
                        border_style=_UI_WARN,
                    )
                )
                try:
                    return bool(
                        Confirm.ask(
                            "允许执行？", default=False, console=self.err_console
                        )
                    )
                except (EOFError, KeyboardInterrupt):
                    return False

            return await asyncio.to_thread(_ask)
        finally:
            self._resume_spinner(was_active)

    async def prompt(self, label: str) -> str:
        if not self.interactive:
            return ""
        was_active = self._pause_spinner()
        try:
            def _ask() -> str:
                try:
                    return self.err_console.input(
                        f"[bold {_UI_ACCENT}]{escape(label)}[/] "
                    )
                except (EOFError, KeyboardInterrupt):
                    return ""

            return await asyncio.to_thread(_ask)
        finally:
            self._resume_spinner(was_active)


# ------------------------------------------------------------------ rich 渲染
def print_banner(
    console: Console,
    kernel: Any,
    project: str | None = None,
    *,
    err_console: Console | None = None,
) -> None:
    cfg = kernel.config
    summary = kernel.summary()
    rows: list[tuple[str, str]] = [
        ("provider", type(kernel.provider).__name__),
        ("model", cfg.agent.model or "（未配置）"),
    ]
    if project:
        rows.append(("项目", project))
    rows.append(("权限", cfg.permissions.profile))
    rows.append(
        (
            "能力",
            f"{summary.get('tools', 0)} 工具 / {summary.get('skills', 0)} 技能 / "
            f"{summary.get('commands', 0)} 命令",
        )
    )
    table = Table.grid(padding=(0, 2))
    table.add_column(style=_UI_MUTED, no_wrap=True)
    table.add_column(style=_UI_TEXT)
    for label, value in rows:
        table.add_row(label, Text(str(value)))
    console.print()
    console.print(
        Panel(
            table,
            title=f"[bold {_UI_TEXT}]MarkBot v{escape(__version__)}[/]",
            border_style=_UI_BORDER,
            padding=(1, 2),
        )
    )
    console.print()
    err = err_console or console
    for warning in kernel.warnings:
        line = Text()
        line.append("warning:", style=f"bold {_UI_WARN}")
        line.append(f" {warning}")
        err.print(line)


def print_hints(console: Console) -> None:
    hints = (
        ("/help", "全部命令"),
        ("/new", "新会话"),
        ("/session", "会话 id"),
        ("/skills", "技能"),
        ("/exit", "退出"),
    )
    line = Text("  ")
    for index, (name, label) in enumerate(hints):
        if index:
            line.append(" · ", style=_UI_MUTED)
        line.append(name, style=f"bold {_UI_ACCENT}")
        line.append(f" {label}", style=_UI_MUTED)
    console.print(line)


def print_chat_help(console: Console) -> None:
    console.print()
    table = Table(
        title="对话命令",
        box=box.ROUNDED,
        border_style=_UI_BORDER,
        header_style=f"bold {_UI_ACCENT}",
    )
    table.add_column("命令", style=_UI_ACCENT, no_wrap=True)
    table.add_column("说明", style=_UI_TEXT)
    for name, description in CHAT_COMMANDS:
        table.add_row(name, description)
    console.print(table)
    console.print(
        Text(
            "输入技巧：Enter 发送 · Alt+Enter / Shift+Enter 换行 · Tab 补全命令与技能 · "
            "Ctrl+C 取消当前输入 · Ctrl+D 或 /exit 退出",
            style=_UI_MUTED,
        )
    )


def print_skills(console: Console, metas: list[Any]) -> None:
    if not metas:
        console.print(Text("（无技能）", style=_UI_MUTED))
        return
    table = Table(
        title="可用技能",
        box=box.ROUNDED,
        border_style=_UI_BORDER,
        header_style=f"bold {_UI_ACCENT}",
    )
    table.add_column("名称", style=_UI_ACCENT, no_wrap=True)
    table.add_column("描述", style=_UI_TEXT)
    table.add_column("来源", style=_UI_MUTED, no_wrap=True)
    for meta in metas:
        table.add_row(meta.name, meta.description, f"[{meta.source}]")
    console.print()
    console.print(table)


def print_session(console: Console, kernel: Any, project: str | None = None) -> None:
    cfg = kernel.config
    session = kernel.session
    table = Table.grid(padding=(0, 2))
    table.add_column(style=_UI_MUTED, no_wrap=True)
    table.add_column(style=_UI_TEXT)
    table.add_row("session", Text(session.id if session else "(未开始)"))
    table.add_row("model", Text(cfg.agent.model or "（未配置）"))
    table.add_row("权限", Text(cfg.permissions.profile))
    if project:
        table.add_row("项目", Text(project))
    console.print()
    console.print(
        Panel(
            table,
            title=f"[bold {_UI_TEXT}]当前会话[/]",
            border_style=_UI_BORDER,
        )
    )


def print_response(console: Console, text: str) -> None:
    console.print()
    console.print(Text("MarkBot >", style=f"bold {_UI_ORANGE}"))
    try:
        console.print(Markdown(text))
    except Exception:  # noqa: BLE001 - Markdown 渲染失败时退回原文
        console.print(Text(text))


def _format_tokens(value: int) -> str:
    if value < 1000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}k"
    return f"{value / 1_000_000:.1f}m"


def print_turn_footer(console: Console, result: Any, elapsed: float) -> None:
    parts = [f"{elapsed:.1f}s"]
    if result.tool_calls:
        parts.append(f"{result.tool_calls} 个工具调用")
    tokens_in = int(result.total_usage.get("tokens_in", 0) or 0)
    tokens_out = int(result.total_usage.get("tokens_out", 0) or 0)
    if tokens_in or tokens_out:
        parts.append(
            f"{_format_tokens(tokens_in)} in / {_format_tokens(tokens_out)} out"
        )
    line = Text("  ")
    line.append(" · ".join(parts), style=_UI_MUTED)
    if result.stopped_reason and result.stopped_reason != "completed":
        label = _STOP_REASONS.get(result.stopped_reason, result.stopped_reason)
        line.append(f" · {label}", style=_UI_WARN)
    console.print(line)
