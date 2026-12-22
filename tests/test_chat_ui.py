from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from prompt_toolkit.application import create_app_session
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from markbot.cli import chat_ui
from markbot.cli.main import main
from markbot.kernel.loop import TurnResult


def test_chat_completer_commits_commands_and_skills():
    completer = chat_ui._ChatCompleter(lambda: ["weekly-report", "code-review"])
    event = SimpleNamespace()

    def texts(prefix: str) -> list[str]:
        document = Document(prefix)
        return [
            item.text for item in completer.get_completions(document, event)
        ]

    assert "/help" in texts("/he")
    assert "/skill:" in texts("/ski")
    assert texts("/skill:") == ["weekly-report", "code-review"]
    assert texts("/skill:week") == ["weekly-report"]
    assert texts("plain text") == []


def test_chat_prompt_supports_enter_alt_enter_and_history(tmp_path):
    history = tmp_path / "history.txt"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        prompt = chat_ui.build_prompt_session(
            history_path=history,
            skill_names=lambda: ["demo"],
            toolbar=lambda: [("class:bottom-toolbar", " model=test ")],
        )
        pipe.send_text("hello\r")
        assert prompt.prompt() == "hello"
    assert history.exists()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        prompt = chat_ui.build_prompt_session(
            history_path=history,
            skill_names=lambda: ["demo"],
        )
        pipe.send_text("line1\x1b\rline2\r")
        assert prompt.prompt() == "line1\nline2"


def test_chat_ui_status_warn_error_and_spinner(capsys):
    ui = chat_ui.ChatUI()
    err = io.StringIO()
    ui.err_console = Console(file=err, force_terminal=False, width=100, color_system=None)
    ui.show_status = True
    ui.status("调用工具 echo")
    ui.warn("注意")
    ui.error("出错")
    ui.start_thinking("思考中…")
    ui.status("工具完成 echo")
    ui.stop_thinking()
    output = err.getvalue()
    assert "调用工具 echo" in output
    assert "warning:" in output and "注意" in output
    assert "error:" in output and "出错" in output
    assert "工具完成 echo" in output
    assert capsys.readouterr().err == ""


def test_chat_ui_confirm_and_prompt(monkeypatch):
    ui = chat_ui.ChatUI()
    ui.err_console = Console(file=io.StringIO(), force_terminal=False, width=100)
    monkeypatch.setattr(chat_ui.Confirm, "ask", classmethod(lambda cls, *a, **k: True))
    assert asyncio.run(ui.confirm("标题", "是否继续？")) is True

    monkeypatch.setattr(
        ui.err_console, "input", lambda prompt: "answer", raising=False
    )
    assert asyncio.run(ui.prompt("输入：")) == "answer"


def test_chat_render_helpers_smoke(make_kernel, capsys):
    kernel = make_kernel()
    console = Console(force_terminal=False, width=100, color_system=None)
    chat_ui.print_banner(console, kernel, "demo-project", err_console=console)
    chat_ui.print_hints(console)
    chat_ui.print_chat_help(console)
    chat_ui.print_skills(console, [])
    chat_ui.print_skills(
        console,
        [SimpleNamespace(name="weekly-report", description="生成周报", source="builtin")],
    )
    chat_ui.print_session(console, kernel, "demo-project")
    chat_ui.print_response(console, "# 标题\n\n- 列表")
    chat_ui.print_turn_footer(
        console,
        TurnResult(
            text="ok",
            tool_calls=2,
            stopped_reason="max_steps",
            total_usage={"tokens_in": 1200, "tokens_out": 300},
        ),
        1.5,
    )
    out = capsys.readouterr().out
    assert "MarkBot" in out
    assert "demo-project" in out
    assert "/help" in out
    assert "weekly-report" in out
    assert "生成周报" in out
    assert "标题" in out
    assert "1 个工具调用" not in out
    assert "2 个工具调用" in out
    assert "1.2k in" in out
    assert "达到步数上限" in out


def test_chat_non_tty_fallback_commands(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setenv("MARKBOT_HOME", str(home))
    assert main(["init", "--model", "echo", "--provider", "echo", "--profile", "standard"]) == 0
    answers = iter(["/help", "/session", "/skills", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert main(["chat"]) == 0
    out = capsys.readouterr().out
    assert "/help" in out
    assert "session:" in out
