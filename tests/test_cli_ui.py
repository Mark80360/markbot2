from __future__ import annotations

import io

from rich.console import Console

from markbot.api import style as api_style
from markbot.cli import gateway
from markbot.cli.ui import CliUI


def _rich_ui() -> tuple[CliUI, io.StringIO, io.StringIO]:
    out, err = io.StringIO(), io.StringIO()
    ui = CliUI(
        rich=True,
        console=Console(
            file=out, force_terminal=True, color_system="truecolor", width=100
        ),
        err_console=Console(
            file=err, force_terminal=True, color_system="truecolor", width=100
        ),
    )
    return ui, out, err


def test_cli_ui_plain_fallback_keeps_readable_output():
    out, err = io.StringIO(), io.StringIO()
    ui = CliUI(
        rich=False,
        console=Console(file=out, no_color=True, highlight=False),
        err_console=Console(file=err, no_color=True, highlight=False),
    )

    ui.ok("started")
    ui.warning("careful")
    ui.pass_line("manifest")
    ui.fail_line("broken")
    ui.panel("Gateway", [("状态", "运行中"), ("日志", "/tmp/g.log")], footer="hint")
    ui.table("组件", ["组件", "状态"], [["serve", "运行中"]])

    stdout = out.getvalue()
    assert "started" in stdout
    assert "PASS manifest" in stdout
    assert "Gateway" in stdout
    assert "状态: 运行中" in stdout
    assert "serve" in stdout
    assert "\x1b[" not in stdout
    assert "warning: careful" in err.getvalue()
    assert "FAIL broken" in err.getvalue()


def test_cli_ui_rich_panel_table_badges_and_status_lines():
    ui, out, err = _rich_ui()
    symbols = api_style.symbols()

    ui.panel(
        "MarkBot Gateway",
        [("状态", ui.badge("运行中")), ("日志", "/tmp/g.log")],
        footer="markbot gateway status",
    )
    ui.table(
        "组件",
        ["组件", "状态", "PID"],
        [["markbot serve", ui.badge("运行中"), "123"]],
    )
    ui.ok("stopped")
    ui.pass_line("manifest")
    ui.fail_line("broken")

    stdout = out.getvalue()
    assert "MarkBot Gateway" in stdout
    assert "运行中" in stdout
    assert symbols.ok in stdout
    assert "markbot gateway status" in stdout
    assert "markbot serve" in stdout
    assert "stopped" in stdout
    assert symbols.fail in err.getvalue()
    assert "broken" in err.getvalue()


def test_gateway_status_rich_uses_panel_and_component_table(tmp_path, monkeypatch):
    home = tmp_path / "home"
    out, err = io.StringIO(), io.StringIO()
    ui = CliUI(
        rich=True,
        console=Console(
            file=out, force_terminal=True, color_system="truecolor", width=100
        ),
        err_console=Console(
            file=err, force_terminal=True, color_system="truecolor", width=100
        ),
    )
    monkeypatch.setattr(gateway, "CliUI", lambda: ui)
    monkeypatch.setattr(
        gateway,
        "_read_state",
        lambda _home: {
            "started_at": "2026-01-01T00:00:00",
            "log": "/tmp/gateway.log",
            "server": {"pid": 10, "host": "127.0.0.1", "port": 8787},
            "channels": {"feishu": {"pid": 11, "script": "/tmp/feishu.py"}},
        },
    )
    monkeypatch.setattr(gateway, "_entry_alive", lambda _entry: True)
    monkeypatch.setattr(
        gateway,
        "_health",
        lambda: {
            "status": "ok",
            "tools": 3,
            "skills": 2,
            "cron": {"enabled": True, "state": "ok", "jobs": 1},
        },
    )
    monkeypatch.setattr(gateway, "_channel_label", lambda name, _home=None: name)

    assert gateway.status(["--home", str(home)]) == 0

    stdout = out.getvalue()
    assert "MarkBot Gateway" in stdout
    assert "markbot serve" in stdout
    assert "2026-01-01T00:00:00" in stdout
    assert "3 工具" in stdout
    assert "定时任务 1 个（ok）" in stdout
    assert "feishu" in stdout


def test_gateway_status_plain_reports_stopped_gateway(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(api_style, "enabled", lambda: False)
    monkeypatch.setattr(gateway, "_read_state", lambda _home: {})

    assert gateway.status(["--home", str(tmp_path / "home")]) == 1
    out = capsys.readouterr().out
    assert "gateway 未运行。" in out
    assert "日志目录:" in out
