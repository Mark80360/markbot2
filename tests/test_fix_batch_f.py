"""Batch F 回归：agents / shell / desktop / mcp / web / service / config / kernel."""

from __future__ import annotations

import asyncio
import logging
import os
from types import SimpleNamespace

import pytest

from markbot.api.ui import NullUI
from markbot.extensions import _tracking, agents, desktop, mcp, shell
from markbot.extensions.desktop import backends
from markbot.kernel.compaction import cap_summary_text, summarize
from markbot.kernel.config import PermissionConfig
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.registry import StagedExtensionAPI
from markbot.kernel.session import Session, project_messages
from markbot.kernel.tools import KernelToolContext
from markbot.schema.models import Message


def _tools(module, config=None):
    from markbot.kernel.runtime_view import SourceSet

    src = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("test", source=src, ui=NullUI(), config=config or {})
    module.setup(api)
    api.commit()
    return {tool.name: tool for tool in src.tools}


def _agent_ctx(runner, session_id="s1", names=None):
    session = SimpleNamespace(
        id=session_id,
        metadata={},
        runtime=SimpleNamespace(
            tools=SimpleNamespace(names=lambda: list(names or ["read_file", "write_file"])),
            sub_agents={},
        ),
    )
    return SimpleNamespace(session=session, run_subagent=runner)


def test_spawn_internal_type_error_runs_once_and_propagates():
    tool = _tools(agents)["spawn_agent"]
    calls: list[int] = []

    async def runner(prompt, *, tools, max_steps, label, role=""):
        calls.append(1)
        raise TypeError("inside runner")

    with pytest.raises(TypeError, match="inside runner"):
        asyncio.run(tool.handler(_agent_ctx(runner), tool.params(task="x", role="explorer")))
    assert len(calls) == 1


def test_spawn_semaphores_cleanup_and_researcher_has_web_search():
    tool = _tools(agents)["spawn_agent"]
    captured: list[list[str]] = []

    async def runner(prompt, *, tools, max_steps, label, role=""):
        captured.append(list(tools))
        return {"text": "ok", "steps": 1, "tool_calls": 0, "stopped_reason": "completed"}

    async def main():
        for index in range(5):
            ctx = _agent_ctx(
                runner, session_id=f"s{index}",
                names=["fetch_url", "web_search", "read_file"],
            )
            await tool.handler(ctx, tool.params(task="research", role="researcher"))

    asyncio.run(main())
    assert "web_search" in captured[0]
    assert not agents._SEMAPHORES
    assert not agents._ACTIVE


@pytest.mark.parametrize(
    "command,expected",
    [
        ("pytest & true", False),
        ("pytest &", False),
        ("pytest |& cat", False),
        ("pytest && true", True),
        ('echo "pytest & true"; pytest -q', True),
        ("pytest -q && echo ok", True),
        ("echo 'a & b' && pytest", True),
    ],
)
def test_shell_verification_segment_ampersand_rules(command, expected):
    assert shell.is_verification_command(command) is expected


def test_tracking_git_uses_injected_env(tmp_path):
    calls: list[list[str]] = []

    class FakeEnv:
        async def exec_argv(self, argv, *, cwd=None, timeout_s=10.0):
            calls.append(list(argv))
            if argv[1:4] == ["-C", str(tmp_path), "rev-parse"]:
                stdout = str(tmp_path) + "\n"
            else:
                stdout = " M a.py\0"
            return SimpleNamespace(returncode=0, ok=True, stdout=stdout, timed_out=False)

    snapshot = asyncio.run(_tracking.git_status_snapshot_async(tmp_path, FakeEnv()))
    assert snapshot is not None
    assert snapshot["a.py"].startswith(" M") and snapshot["\0repo"] == str(tmp_path)
    assert calls and calls[0][0] == "git"


def test_desktop_launch_denial_attached_flags():
    assert desktop.launch_denial("python", ["-cprint(1)"])
    assert desktop.launch_denial("python", ["-mhttp.server"])
    assert desktop.launch_denial("python", ["-Bc", "print(1)"])
    assert desktop.launch_denial("bash", ["-lc", "id"])
    assert desktop.launch_denial("cmd", ["/cdir"])
    assert desktop.launch_denial("python", ["-u", "script.py"]) is None


def test_desktop_launch_and_focus_go_through_guard_confirm(tmp_path, monkeypatch):
    launched: list[tuple[str, list[str]]] = []
    focused: list[str] = []

    class YesUI(NullUI):
        def __init__(self):
            self.asked = []

        async def confirm(self, title, message):
            self.asked.append(message)
            return True

    window = backends.Window(
        handle="1", title="Notepad", process="notepad.exe", active=True,
        rect=(0, 0, 100, 100),
    )
    monkeypatch.setattr(backends, "has_display", lambda: True)
    monkeypatch.setattr(backends, "active_window", lambda: window)
    monkeypatch.setattr(backends, "list_windows", lambda: [window])
    monkeypatch.setattr(backends, "launch", lambda program, args: launched.append((program, list(args))) or 123)
    monkeypatch.setattr(backends, "focus_window", lambda handle: focused.append(handle))
    monkeypatch.setattr(backends, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(backends, "screenshot", lambda target, max_width=1600: backends.Shot(str(target), 10, 10, 10, 10))

    tools = _tools(desktop, {"tools": {"desktop": {"enabled": True, "settle_s": 0, "confirm": "first"}}})
    ui = YesUI()
    policy = PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path)
    ctx = KernelToolContext(session=Session("t"), policy=policy, ui=ui)
    result = asyncio.run(
        tools["desktop_launch"].handler(
            ctx, tools["desktop_launch"].params(program="notepad", wait_s=0)
        )
    )
    assert not result.is_error, result.content
    assert launched == [("notepad", [])]
    assert len(ui.asked) == 1  # 首个动作经过 _guard 确认
    focus = asyncio.run(
        tools["desktop_focus"].handler(
            ctx, tools["desktop_focus"].params(target="Notepad")
        )
    )
    assert not focus.is_error
    assert focused == ["1"]


def test_mcp_invalid_timeout_does_not_crash_and_loop_stops_cleanly():
    servers = mcp._parse_servers({
        "tools": {"mcp_servers": {
            "demo": {
                "command": "echo", "tool_timeout": "bad", "connect_timeout": "nan",
            }
        }}
    })
    assert servers["demo"].tool_timeout == 30.0
    assert servers["demo"].connect_timeout == 20.0

    loop = mcp._MCPLoop(name="test-mcp-loop")
    loop.start()
    cancelled: list[bool] = []

    async def sleeper():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    future = loop.submit(sleeper())
    import time

    time.sleep(0.05)
    loop.stop()
    assert future.cancelled() or cancelled
    assert not loop._thread.is_alive()
    assert loop.closed


def test_service_dry_run_without_systemctl_succeeds(tmp_path, monkeypatch, capsys):
    from markbot.cli import service

    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert service.install(["--dry-run"]) == 0
    assert "WorkingDirectory=" in capsys.readouterr().out
    assert not (tmp_path / "xdg").exists()


def test_config_flag_equals_and_gateway_home_parse(tmp_path):
    from markbot.cli import config_cmd, gateway

    home = tmp_path / "home"
    parsed_home, values, force, no_restart = config_cmd._parse_argv([
        f"--home={home}", "--model=echo-b", "--provider=echo", "--restart",
    ])
    assert parsed_home == home
    assert values == {"model": "echo-b", "provider": "echo"}
    assert force and not no_restart
    gh, rest = gateway._parse_home([f"--home={home}", "--x"])
    assert gh == home and rest == ["--x"]


@pytest.mark.skipif(os.name != "nt", reason="Windows taskkill semantics")
def test_windows_kill_tree_tries_graceful_before_force(monkeypatch):
    from markbot.cli import gateway

    commands: list[list[str]] = []
    monkeypatch.setattr(gateway, "_is_alive", lambda pid: True)
    monkeypatch.setattr(
        gateway.subprocess, "run",
        lambda cmd, **kwargs: commands.append(list(cmd)),
    )
    gateway._kill_tree(4242, timeout_s=0)
    assert len(commands) == 2
    assert "/F" not in commands[0] and "/F" in commands[1]


def test_web_single_target_check_per_request(tmp_path, monkeypatch):
    import markbot.extensions.web as web

    async def fake_check(url, config):
        checks.append(url)
        return None, True

    class Resp:
        status_code = 200
        headers = {"content-type": "text/plain"}
        content = b"hello"
        text = "hello"

        async def aiter_bytes(self):
            yield self.content

    class Stream:
        async def __aenter__(self):
            return Resp()

        async def __aexit__(self, *exc):
            return False

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url):
            return Stream()

    checks: list[str] = []
    monkeypatch.setattr(web, "check_target", fake_check)
    monkeypatch.setattr(web.httpx, "AsyncClient", Client)
    tool = _tools(web)["fetch_url"]
    policy = PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path)
    ctx = KernelToolContext(session=Session("w"), policy=policy, ui=NullUI())
    result = asyncio.run(
        tool.handler(ctx, tool.params(url="https://example.com/", verify_tls=True))
    )
    assert not result.is_error, result.content
    # _fetch 前置检查 1 次 + _get 请求前 1 次；旧实现 _get 内重复检查共 3 次
    assert len(checks) == 2


def test_concurrency_safe_unknown_tool_defaults_false(make_kernel):
    kernel = make_kernel()
    assert not kernel.loop._concurrency_safe(SimpleNamespace(name="not_a_tool"))
    assert kernel.loop._concurrency_safe(SimpleNamespace(name="read_file"))


def test_cap_summary_text_keeps_six_sections_under_tiny_budget():
    text = "\n\n".join(
        f"## {name}\n" + "内容" * 500
        for name in ("目标", "已做决定", "改动文件", "未完成", "验收标准", "风险与关键标识符")
    )
    capped = cap_summary_text(text, 800)
    assert len(capped) <= 800
    for name in ("目标", "已做决定", "改动文件", "未完成", "验收标准", "风险与关键标识符"):
        assert f"## {name}" in capped


def test_summarize_logs_failure_and_degrades(caplog):
    class Broken:
        async def complete(self, payload):
            raise RuntimeError("summary backend down")

    with caplog.at_level(logging.WARNING, logger="markbot.compaction"):
        result = asyncio.run(summarize(Broken(), [Message(role="user", content="hi")]))
    assert "模型摘要失败" in caplog.text
    assert "模型摘要不可用" in result


def test_redact_delete_clears_memory_projection(tmp_path):
    session = Session("secret-request-123", session_id="sess_del_mem", events_dir=tmp_path / "s")
    session.append_assistant("secret-answer-456")
    session.redact_messages([0, 1], "[REDACTED]", delete=True)
    memory = str([m.model_dump() for m in session.messages])
    restored = str([m.model_dump() for m in project_messages(session.events)])
    assert "secret-request-123" not in memory and "secret-answer-456" not in memory
    assert "secret-request-123" not in restored and "secret-answer-456" not in restored
    assert session.request == ""
