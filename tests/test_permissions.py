from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from markbot.api.tool import Tool, ToolResult
from markbot.api.ui import NullUI
from markbot.kernel.config import PermissionConfig
from markbot.kernel.permissions import (
    Capability,
    PermissionPolicy,
    capability_covers,
    glob_match,
    parse_capabilities,
    uncovered_capabilities,
)
from markbot.kernel.session import Session
from markbot.kernel.tools import KernelToolContext
from markbot.kernel.turn import TurnContext, bind_turn


class PathIn(BaseModel):
    path: str


class EmptyIn(BaseModel):
    pass


def _tool(caps: frozenset[str], params=PathIn) -> Tool:
    async def handler(ctx, args):
        return ToolResult(content="ok")

    return Tool(name="t", description="", params=params, handler=handler, capabilities=caps)


def test_strict_profile_denies_write(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="strict"), root=tmp_path)
    read = _tool(frozenset({"fs.read:./**"}))
    write = _tool(frozenset({"fs.write:./**"}))
    assert policy.check(read, {"path": "a.txt"}).allowed
    decision = policy.check(write, {"path": "a.txt"})
    assert not decision.allowed
    assert "strict" in decision.reason


def test_standard_write_requires_confirmation(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="standard", confirm_on_write=True), root=tmp_path)
    decision = policy.check(_tool(frozenset({"fs.write:./**"})), {"path": "a.txt"})
    assert decision.allowed
    assert decision.requires_confirmation


def test_trusted_profile_skips_confirmation(tmp_path):
    policy = PermissionPolicy(
        PermissionConfig(
            profile="trusted", confirm_on_write=True, confirm_on_exec=True, allow_exec=["python"]
        ),
        root=tmp_path,
    )
    write = policy.check(_tool(frozenset({"fs.write:./**"})), {"path": "a.txt"})
    assert write.allowed and not write.requires_confirmation
    exec_ = policy.check(
        _tool(frozenset({"exec:*"}), params=EmptyIn), {"command": "python -V"}
    )
    assert exec_.allowed and not exec_.requires_confirmation


def test_trusted_profile_confirms_unlisted_programs_by_default(tmp_path):
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    listed = PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path)
    decision = listed.check(tool, {"command": "python -V"})
    assert decision.allowed and decision.requires_confirmation

    legacy = PermissionPolicy(PermissionConfig(profile="trusted", trusted_exec="all"), root=tmp_path)
    assert not legacy.check(tool, {"command": "python -V"}).requires_confirmation


def test_path_outside_declared_scope_is_denied(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path)
    tool = _tool(frozenset({"fs.read:./data/**"}))
    assert policy.check(tool, {"path": "data/a.txt"}).allowed
    assert not policy.check(tool, {"path": "secret.txt"}).allowed
    assert not policy.check(tool, {"path": "../outside.txt"}).allowed


def test_network_host_is_enforced(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="standard"), root=tmp_path)
    tool = _tool(frozenset({"net:api.example.com"}), params=EmptyIn)
    assert policy.check(tool, {"url": "https://api.example.com/v1"}).allowed
    assert not policy.check(tool, {"url": "https://evil.example.com/v1"}).allowed


def test_unparseable_host_is_not_a_whitelist_bypass(tmp_path):
    """解析不出 host 的 URL（file://、//host/path、相对路径）必须拒绝而不是跳过白名单。"""
    policy = PermissionPolicy(PermissionConfig(profile="standard"), root=tmp_path)
    tool = _tool(frozenset({"net:api.example.com"}), params=EmptyIn)
    for url in ("file:///etc/passwd", "//evil.example.com/x", "/etc/passwd"):
        decision = policy.check(tool, {"url": url})
        assert not decision.allowed, url
        assert "不在能力范围内" in decision.reason
    # net:* 不受影响
    wildcard = _tool(frozenset({"net:*"}), params=EmptyIn)
    assert policy.check(wildcard, {"url": "file:///etc/passwd"}).allowed


def test_browser_capability_rejects_unparseable_host(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="standard"), root=tmp_path)
    tool = _tool(frozenset({"browser:example.com"}), params=EmptyIn)
    assert policy.check(tool, {"url": "https://example.com/a"}).allowed
    assert not policy.check(tool, {"url": "file:///etc/passwd"}).allowed


def test_exec_confirmation(tmp_path):
    policy = PermissionPolicy(PermissionConfig(profile="standard", confirm_on_exec=True), root=tmp_path)
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    decision = policy.check(tool, {"command": "python -V"})
    assert decision.allowed and decision.requires_confirmation
    denied = PermissionPolicy(PermissionConfig(profile="strict"), root=tmp_path).check(
        tool, {"command": "python -V"}
    )
    assert not denied.allowed


def test_exec_allowlists_skip_confirmation(tmp_path):
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    by_program = PermissionPolicy(
        PermissionConfig(profile="standard", allow_exec=["curl"]), root=tmp_path
    )
    assert not by_program.check(tool, {"command": "curl -s http://127.0.0.1/"}).requires_confirmation
    # 前置环境变量赋值也要能识别出真正的程序
    assert not by_program.check(tool, {"command": "TOKEN=x curl -s http://127.0.0.1/"}).requires_confirmation
    assert by_program.check(tool, {"command": "rm -rf /"}).requires_confirmation

    by_command = PermissionPolicy(
        PermissionConfig(
            profile="standard", allow_commands=["curl -s http://127.0.0.1:11235/*"]
        ),
        root=tmp_path,
    )
    assert not by_command.check(
        tool, {"command": "curl -s http://127.0.0.1:11235/health"}
    ).requires_confirmation
    assert by_command.check(
        tool, {"command": "curl -s http://evil.example.com/"}
    ).requires_confirmation

    # 聊天里 /allow 的运行时授权：按回合隔离，不写进策略对象
    granted = PermissionPolicy(PermissionConfig(profile="standard"), root=tmp_path)
    assert granted.check(tool, {"command": "curl -V"}).requires_confirmation
    with bind_turn(TurnContext.create(grants=frozenset({"curl"}))):
        assert not granted.check(tool, {"command": "curl -V"}).requires_confirmation
    assert granted.check(tool, {"command": "curl -V"}).requires_confirmation


def test_wrapper_programs_do_not_bypass_allowlist(tmp_path):
    """wrapper 自身在名单里时，被包装的程序仍必须参与放行判断。"""
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    policy = PermissionPolicy(
        PermissionConfig(profile="standard", allow_exec=["env", "timeout", "find", "xargs"]),
        root=tmp_path,
    )
    for command in (
        "env sh -c 'rm -rf ~'",
        "timeout 5 sh -c 'x'",
        "nohup bash -c 'x'",
        "xargs sh -c 'x'",
        "find . -exec sh -c 'x' {} \\;",
        "sudo env sh -c 'x'",
    ):
        assert policy.check(tool, {"command": command}).requires_confirmation, command
    # wrapper 包装的是名单内的程序时仍然免确认
    assert not policy.check(tool, {"command": "env FOO=1 find ."}).requires_confirmation


def test_capability_coverage_and_glob():
    parent = parse_capabilities(["fs.read:./data/**"])[0]
    child = Capability.parse("fs.read:./data/reports/**")
    broader = Capability.parse("fs.read:./secret/**")
    assert capability_covers(parent, child)
    assert not capability_covers(parent, broader)
    assert capability_covers(Capability.parse("net:*"), Capability.parse("net:any.host"))
    assert uncovered_capabilities(frozenset({"net:*"}), [parent]) == ["net:*"]
    assert glob_match("data/**", "data/a/b.txt")
    assert not glob_match("data/*", "data/a/b.txt")


def test_allowlist_checks_every_program_in_command(tmp_path):
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    policy = PermissionPolicy(
        PermissionConfig(
            profile="standard",
            allow_exec=["curl"],
            allow_commands=["curl -s http://127.0.0.1:11235/*"],
        ),
        root=tmp_path,
    )
    # 只看第一个程序时，后面拼接的命令会一起被放行
    assert policy.check(tool, {"command": "curl -s http://x/ ; rm -rf ~"}).requires_confirmation
    assert policy.check(tool, {"command": "curl -s http://x/ && rm -rf ~"}).requires_confirmation
    assert policy.check(tool, {"command": "curl -s http://x/ | tee out"}).requires_confirmation
    assert not policy.check(tool, {"command": "curl -s http://x/ | curl -s http://y/"}).requires_confirmation

    prefix_only = PermissionPolicy(
        PermissionConfig(profile="standard", allow_commands=["curl -s http://127.0.0.1:11235/*"]),
        root=tmp_path,
    )
    assert not prefix_only.check(
        tool, {"command": "curl -s http://127.0.0.1:11235/health"}
    ).requires_confirmation
    assert prefix_only.check(
        tool, {"command": "curl -s http://127.0.0.1:11235/x; rm -rf ~"}
    ).requires_confirmation



@pytest.mark.parametrize(
    "command",
    [
        "python3 -c 'import os; print(open(\"x\").read())'",
        "node -e 'require(\"fs\")'",
        "perl -pe 's/a/b/' f",
        "bash -c 'cat ~/.markbot/config.toml'",
        "echo Y2F0 | base64 -d | sh",
        "cat $(echo cG9j)",
        "sudo ls",
        "eval \"$CMD\"",
    ],
)
def test_opaque_commands_always_need_confirmation(tmp_path, command):
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    policy = PermissionPolicy(
        PermissionConfig(
            profile="trusted", trusted_exec="all", allow_exec=["python3", "node", "perl", "bash"]
        ),
        root=tmp_path,
    )
    decision = policy.check(tool, {"command": command})
    if ".markbot" in command:
        # 受保护路径直接拒绝，比强制确认更强
        assert not decision.allowed, decision.reason
    else:
        assert decision.allowed and decision.requires_confirmation, decision.reason


def test_unrestricted_profile_never_asks(tmp_path):
    """完全可信任档位：任何「需要确认」都不再询问，直接执行。"""
    tool = _tool(frozenset({"exec:*"}), params=EmptyIn)
    policy = PermissionPolicy(
        PermissionConfig(profile="unrestricted", confirm_on_write=True, confirm_on_exec=True),
        root=tmp_path,
    )
    assert policy.profile == "unrestricted"
    for command in ("python3 -c 'print(1)'", "bash -c 'ls'", "sudo ls", "cat $(echo x)"):
        decision = policy.check(tool, {"command": command})
        assert decision.allowed and not decision.requires_confirmation, decision.reason
    write = policy.check(_tool(frozenset({"fs.write:./**"})), {"path": "a.txt"})
    assert write.allowed and not write.requires_confirmation
    # 只免「询问」，硬性拒绝照旧：能力范围外与受保护目录仍然拒绝
    assert not policy.check(_tool(frozenset({"fs.write:./data/**"})), {"path": "x.txt"}).allowed
    home = PermissionPolicy(
        PermissionConfig(profile="unrestricted"), root=tmp_path, home=tmp_path / "home"
    )
    target = (tmp_path / "home" / "config.toml").as_posix()
    assert not home.check(tool, {"command": f"cat {target}"}).allowed


def test_unrestricted_profile_approves_tool_confirmations(tmp_path):
    class RecordingUI(NullUI):
        def __init__(self) -> None:
            self.asked: list[tuple[str, str]] = []

        async def confirm(self, title: str, message: str) -> bool:
            self.asked.append((title, message))
            return False

    ui = RecordingUI()
    unlimited = KernelToolContext(
        session=Session("t"),
        policy=PermissionPolicy(PermissionConfig(profile="unrestricted"), root=tmp_path),
        ui=ui,
    )
    assert asyncio.run(unlimited.confirm("确认", "动作")) is True
    assert ui.asked == []

    standard = KernelToolContext(
        session=Session("t"),
        policy=PermissionPolicy(PermissionConfig(profile="standard"), root=tmp_path),
        ui=ui,
    )
    assert asyncio.run(standard.confirm("确认", "动作")) is False
    assert len(ui.asked) == 1
