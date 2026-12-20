"""代码评审修复回归测试：扩展与能力包分区（条目 7/13/14/15/16/17）。

覆盖 capabilities/readonly 补齐、strict 只读、浏览器 eval/secret/子资源、
桌面 blocked_apps/launch、MCP 角色/重放/deadline/上限、SSRF/流式/缓存
隔离，以及子代理交集、git 提交集合、dev/skills/sysops/process/fs/search/
xlsx/ClawHub 的各项加固。浏览器/桌面用单元级 mock 与纯函数验证。
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from markbot.api.ui import NullUI
from markbot.extensions import (
    agents,
    browser,
    desktop,
    dev,
    echo,
    fs,
    git,
    mcp,
    memory,
    plan,
    process,
    report,
    search,
    shell,
    skills,
    sysops,
    tools,
    vision,
    web,
)
from markbot.extensions.desktop import backends
from markbot.kernel.config import PermissionConfig
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.registry import StagedExtensionAPI
from markbot.kernel.runtime_view import SkillIndex, SourceSet
from markbot.kernel.session import Session
from markbot.kernel.tools import KernelToolContext

REPO = Path(__file__).resolve().parents[1]


class _YesUI(NullUI):
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def confirm(self, title: str, message: str) -> bool:
        self.asked.append(message)
        return True


def _setup(module, config=None) -> dict:
    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("test", source=source, ui=NullUI(), config=config or {})
    module.setup(api)
    api.commit()
    return {tool.name: tool for tool in source.tools}


def _ctx(root: Path, profile: str = "trusted", ui=None, secrets=None, **session_kwargs):
    session = Session("测试", **session_kwargs)
    policy = PermissionPolicy(PermissionConfig(profile=profile), root=root)
    return KernelToolContext(session=session, policy=policy, ui=ui, secrets=secrets or {})


def _call(tool, ctx, **kwargs):
    async def invoke():
        outcome = tool.handler(ctx, tool.params(**kwargs))
        if hasattr(outcome, "__await__"):
            return await outcome
        return outcome

    return asyncio.run(invoke())


# ================================================================== 7 capabilities
def test_all_builtin_tools_declare_capabilities_or_readonly(tmp_path):
    modules = [
        (echo, None), (agents, None), (dev, None), (fs, None), (git, None),
        (memory, None), (plan, None), (process, None), (report, None),
        (search, None), (shell, None), (skills, None), (sysops, None),
        (tools, None), (vision, None), (web, None),
        (browser, {"tools": {"browser": {"enabled": True}}}),
        (desktop, {"tools": {"desktop": {"enabled": True}}}),
    ]
    missing = []
    for module, config in modules:
        for name, tool in _setup(module, config).items():
            if not tool.capabilities and not getattr(tool, "safe_readonly", False):
                missing.append(name)
    assert missing == []


def test_memory_strict_is_readonly(tmp_path):
    toolset = _setup(memory)
    strict = _ctx(tmp_path, profile="strict")
    for name, kwargs in (
        ("memory_remember", {"text": "x"}),
        ("memory_forget", {"text": "x"}),
    ):
        result = _call(toolset[name], strict, **kwargs)
        assert result.is_error and result.details.get("denied"), name
    # 只读工具在 strict 下不被 handler 拒绝（无 learned 目录时是普通错误）
    result = _call(toolset["memory_search"], strict, query="x")
    assert not result.details.get("denied")
    assert toolset["memory_search"].safe_readonly is True


def test_cron_strict_write_denied_list_allowed(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "cron_ext", REPO / "capabilities" / "cron" / "extensions" / "cron.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake_service = SimpleNamespace(list_jobs=lambda include_disabled=False: [])
    monkeypatch.setattr(module, "get_service", lambda: fake_service)
    tool = _setup(module)["cron"]
    assert tool.capabilities
    strict = _ctx(tmp_path, profile="strict")
    denied = _call(tool, strict, action="add", message="x", every_seconds=60)
    assert denied.is_error and denied.details.get("denied")
    denied = _call(tool, strict, action="run", job_id="j1")
    assert denied.is_error and denied.details.get("denied")
    listed = _call(tool, strict, action="list")
    assert not listed.is_error


def test_process_and_sysops_capabilities(tmp_path):
    proc = _setup(process)
    for name in ("process_read", "process_write", "process_kill", "process_list"):
        assert "exec:*" in proc[name].capabilities, name
    sys_tools = _setup(sysops)
    for name in ("system_info", "list_processes", "service_status", "kill_process"):
        assert "exec:*" in sys_tools[name].capabilities, name
    assert sys_tools["system_info"].safe_readonly is True
    # strict 下 sysops 只读枚举也被 exec 能力拒绝
    strict = _ctx(tmp_path, profile="strict")
    assert not strict.policy.check(sys_tools["list_processes"], {}).allowed


# ================================================================== 13 browser
def test_browser_eval_confirm_by_default():
    assert browser.parse_settings({}).confirm_script is True
    assert browser.BrowserSettings().confirm_script is True
    assert browser.parse_settings(
        {"tools": {"browser": {"confirm_script": False}}}
    ).confirm_script is False


def test_browser_secret_bound_to_origin_and_password_field():
    settings = browser.parse_settings(
        {"tools": {"browser": {"secrets": ["SITE_PW@https://example.com", "LOOSE"]}}}
    )
    assert settings.secrets == ["SITE_PW", "LOOSE"]
    assert settings.secret_origins == {"SITE_PW": ["https://example.com"]}
    pw = {"type": "password", "tag": "input"}
    assert browser.secret_denial(settings, "SITE_PW", "https://example.com/login", pw) is None
    # origin 不符 / 非 password 字段 / 未绑 origin 全部拒绝
    assert browser.secret_denial(settings, "SITE_PW", "https://evil.com/login", pw)
    assert browser.secret_denial(
        settings, "SITE_PW", "https://example.com/login", {"type": "text", "tag": "input"}
    )
    assert browser.secret_denial(settings, "LOOSE", "https://example.com/login", pw)
    assert browser.secret_denial(settings, "NOPE", "https://example.com/", pw)
    # dict 写法
    settings2 = browser.parse_settings(
        {"tools": {"browser": {"secrets": {"K": ["https://a.com:8443"]}}}}
    )
    assert settings2.secret_origins == {"K": ["https://a.com:8443"]}


def test_browser_snapshot_masks_sensitive_values():
    data = {
        "title": "t",
        "url": "https://example.com/?token=abc123",
        "items": [
            {"ref": "e1", "role": "password", "name": "密码", "value": "hunter2", "inView": True},
            {"ref": "e2", "role": "text", "name": "api_key", "value": "sk-live-123", "inView": True},
            {"ref": "e3", "role": "link", "name": "x", "href": "/cb?token=abc123", "inView": True},
        ],
        "total": 3,
        "text": "password: hunter2 其余文本",
        "scrollY": 0,
        "height": 100,
        "viewport": 100,
    }
    text = browser.render_snapshot(data)
    assert "hunter2" not in text
    assert "sk-live-123" not in text
    assert "abc123" not in text
    assert "***" in text


def test_browser_subresource_denial(monkeypatch):
    async def resolve(host, port):
        table = {"internal.example": "10.0.0.5", "example.com": "93.184.216.34"}
        try:
            return [ipaddress.ip_address(host)]
        except ValueError:
            return [ipaddress.ip_address(table.get(host, "93.184.216.34"))]

    monkeypatch.setattr(web, "_resolve_host", resolve)
    settings = browser.BrowserSettings(blocked_domains=["bad.com"])
    run = asyncio.run
    # 子资源：内网与 blocked 拦截，公网放行
    assert run(browser.navigation_denial(
        "http://internal.example/x.js", settings, {}, navigation=False))
    assert run(browser.navigation_denial(
        "https://cdn.bad.com/x.js", settings, {}, navigation=False))
    assert run(browser.navigation_denial(
        "https://example.com/x.js", settings, {}, navigation=False)) is None
    assert run(browser.navigation_denial(
        "ws://127.0.0.1:9000/socket", settings, {}, navigation=False))
    assert run(browser.navigation_denial(
        "file:///etc/passwd", settings, {}, navigation=False))
    # allowed_domains 只约束导航，不误杀子资源 CDN
    only = browser.BrowserSettings(allowed_domains=["example.com"])
    assert run(browser.navigation_denial(
        "https://cdn.other.com/x.js", only, {}, navigation=False)) is None
    assert run(browser.navigation_denial(
        "https://other.com/", only, {}, navigation=True))


def test_browser_route_aborts_subresource(monkeypatch):
    async def resolve(host, port):
        return [ipaddress.ip_address("10.0.0.5")]

    monkeypatch.setattr(web, "_resolve_host", resolve)
    runtime = browser._Runtime(browser.BrowserSettings(), {})
    actions: list[str] = []

    class _Route:
        request = SimpleNamespace(
            url="http://internal.example/api",
            resource_type="fetch",
            is_navigation_request=lambda: False,
            frame=SimpleNamespace(page=None),
        )

        async def abort(self, reason):
            actions.append(f"abort:{reason}")

        async def continue_(self):
            actions.append("continue")

    asyncio.run(runtime._route(_Route()))
    assert actions == ["abort:blockedbyclient"]


# ================================================================== 14 desktop
class _FakeDesk:
    def __init__(self, monkeypatch, title="记事本", process="notepad.exe", active=True):
        self.actions: list[tuple] = []
        self.shots = 0
        self.window = (
            backends.Window(handle="42", title=title, process=process, active=True,
                            rect=(0, 0, 800, 600))
            if active else None
        )
        self.windows = [self.window] if self.window else []
        monkeypatch.setattr(backends, "has_display", lambda: True)
        monkeypatch.setattr(backends, "active_window", lambda: self.window)
        monkeypatch.setattr(backends, "list_windows", lambda: list(self.windows))
        monkeypatch.setattr(backends, "cursor_position", lambda: (10, 10))
        monkeypatch.setattr(backends, "screenshot", self._shot)
        monkeypatch.setattr(
            backends, "type_text", lambda text: self.actions.append(("type", text))
        )
        monkeypatch.setattr(
            backends, "press_keys", lambda keys: self.actions.append(("keys", tuple(keys)))
        )

    def _shot(self, target, max_width=1600):
        self.shots += 1
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(b"\x89PNG")
        return backends.Shot(str(target), 800, 600, 800, 600)


def _desk(tmp_path, ui=None, **settings):
    config = {"tools": {"desktop": {"enabled": True, "settle_s": 0, **settings}}}
    return _setup(desktop, config), _ctx(
        tmp_path, ui=ui, secrets={"PW": "s3cret-value"}
    )


def test_desktop_screenshot_blocked_and_unknown_active(tmp_path, monkeypatch):
    fake = _FakeDesk(monkeypatch, title="KeePass - 数据库", process="KeePass.exe")
    toolset, ctx = _desk(tmp_path, ui=_YesUI())
    result = _call(toolset["desktop_screenshot"], ctx)
    assert result.is_error and "blocked_apps" in result.content
    assert fake.shots == 0

    _FakeDesk(monkeypatch, active=False)
    toolset, ctx = _desk(tmp_path, ui=_YesUI())
    result = _call(toolset["desktop_screenshot"], ctx)
    assert result.is_error and "fail-closed" in result.content
    # 动作同样 fail-closed
    result = _call(toolset["desktop_click"], ctx, x=1, y=1)
    assert result.is_error and result.details.get("denied")


def test_desktop_windows_hides_blocked(tmp_path, monkeypatch):
    fake = _FakeDesk(monkeypatch)
    fake.windows = [
        backends.Window(handle="1", title="记事本", process="notepad.exe", active=True),
        backends.Window(handle="2", title="KeePass 主密码", process="KeePass.exe"),
    ]
    toolset, ctx = _desk(tmp_path, ui=_YesUI())
    result = _call(toolset["desktop_windows"], ctx)
    assert "记事本" in result.content
    assert "KeePass" not in result.content
    assert "未展示" in result.content


def test_desktop_launch_denial():
    assert desktop.launch_denial("python", ["-c", "import os"])
    assert desktop.launch_denial("powershell", ["-EncodedCommand", "xxx"])
    assert desktop.launch_denial("cmd", ["/c", "dir"])
    assert desktop.launch_denial("notepad", ["--password=hunter2"])
    assert desktop.launch_denial("notepad", ["s3cret-value"], ["s3cret-value"])
    assert desktop.launch_denial("https://evil.example/app", [])
    assert desktop.launch_denial("notepad", ["notes.txt"]) is None
    assert desktop.launch_denial("python", ["script.py"]) is None


def test_desktop_type_secret_no_screenshot_after(tmp_path, monkeypatch):
    fake = _FakeDesk(monkeypatch)
    toolset, ctx = _desk(tmp_path, ui=_YesUI(), secrets=["PW"])
    result = _call(toolset["desktop_type"], ctx, secret="PW", screenshot=True)
    assert not result.is_error, result.content
    assert ("type", "s3cret-value") in fake.actions
    assert fake.shots == 0
    assert "images" not in result.details


# ================================================================== 15 MCP
def test_mcp_arg_roles_inferred():
    schema = {"type": "object", "properties": {
        "source_path": {"type": "string"},
        "endpoint": {"type": "string"},
        "cmd": {"type": "string"},
        "executable": {"type": "string"},
        "query": {"type": "string"},
    }}
    roles = mcp._infer_arg_roles(schema)
    assert roles == {
        "source_path": "path", "endpoint": "url",
        "cmd": "command", "executable": "program",
    }


def test_mcp_confirm_by_default_and_replay_whitelist():
    spec = mcp._ServerSpec(name="demo")
    # 未声明 capabilities 且无角色标注 -> 默认确认
    assert mcp._confirm_by_default(spec, "search", {"type": "object", "properties": {}})
    spec.capabilities = ["net:*"]
    assert not mcp._confirm_by_default(spec, "search", {"type": "object", "properties": {}})
    spec.confirm_tools = ["delete_*"]
    assert mcp._confirm_by_default(spec, "delete_file", {})
    # replay-safe 只认本地白名单，服务端 annotations 不算
    spec2 = mcp._ServerSpec(name="demo")
    assert not mcp._is_replay_safe(spec2, "search")
    spec2.replay_safe_tools = ["search", "get_*"]
    assert mcp._is_replay_safe(spec2, "search")
    assert mcp._is_replay_safe(spec2, "get_item")
    assert not mcp._is_replay_safe(spec2, "delete_item")
    parsed = mcp._parse_servers({"tools": {"mcp_servers": {
        "s": {"command": "x", "replay_safe_tools": ["search"]}}}})
    assert parsed["s"].replay_safe_tools == ["search"]


def test_mcp_resource_prompt_capabilities_and_confirm(tmp_path):
    spec = mcp._ServerSpec(name="demo")
    server = SimpleNamespace(spec=spec, replay_safe={})
    resource = mcp._make_resource_tool(
        server, SimpleNamespace(uri="file:///tmp/a", name="a", description="")
    )
    prompt = mcp._make_prompt_tool(
        server,
        SimpleNamespace(name="chat", description="", arguments=[]),
    )
    assert resource.capabilities and prompt.capabilities
    # 无确认 UI 时默认拒绝（不真正连 server）
    ctx = _ctx(tmp_path)
    assert _call(resource, ctx).is_error
    assert _call(prompt, ctx).is_error


def test_mcp_pagination_and_schema_and_result_caps():
    class _Types:
        class PaginatedRequestParams:
            def __init__(self, cursor=None):
                self.cursor = cursor

    calls = {"n": 0}

    async def list_fn(params=None):
        calls["n"] += 1
        return SimpleNamespace(
            tools=[SimpleNamespace(name=f"t{calls['n']}_{i}") for i in range(100)],
            nextCursor=f"c{calls['n']}",
        )

    items = asyncio.run(
        mcp._ServerRuntime._list_pages(list_fn, "tools", _Types)
    )
    assert len(items) <= mcp._MAX_ITEMS
    assert calls["n"] <= mcp._MAX_PAGES

    big_schema = {"type": "object", "properties": {
        f"p{i}": {"type": "string"} for i in range(mcp._MAX_SCHEMA_PROPS + 1)}}
    assert mcp._capped_schema(big_schema) is None
    assert mcp._capped_schema({"type": "object", "properties": {}}) is not None
    assert len(mcp._clip_result("x" * 50000)) <= mcp._MAX_RESULT_CHARS + 100


def test_mcp_unified_deadline():
    spec = mcp._ServerSpec(name="demo", tool_timeout=0.2)
    runtime = mcp._ServerRuntime.__new__(mcp._ServerRuntime)
    runtime.spec = spec
    runtime.session = SimpleNamespace(
        send_ping=lambda: asyncio.sleep(5),
    )

    async def request(session):  # pragma: no cover - ping 先超时
        return "ok"

    started = time.monotonic()
    result = asyncio.run(runtime._request(
        request, kind="tool", label="slow", replay_safe=False, timeout=0.2
    ))
    elapsed = time.monotonic() - started
    assert result.is_error and "超时" in result.content
    assert elapsed < 2.0


# ================================================================== 16 SSRF / web
def _dns(monkeypatch, table):
    async def resolve(host, port):
        values = table.get(host)
        if values is None:
            return []
        return [ipaddress.ip_address(v) for v in values]

    monkeypatch.setattr(web, "_resolve_host", resolve)
    return resolve


def test_ssrf_resolution_failure_fail_closed(monkeypatch):
    _dns(monkeypatch, {})
    reason, _ = asyncio.run(web.check_target("https://unknown.example/", {}))
    assert reason and "fail-closed" in reason
    reason, _ = asyncio.run(web.check_target("https://user:pw@example.com/", {}))
    assert reason and "凭据" in reason


def test_ssrf_allow_private_must_cover_all_ips(monkeypatch):
    _dns(monkeypatch, {"lan.example": ["192.168.71.90", "10.0.0.9"]})
    # CIDR 只覆盖其中一个私网 IP -> 仍拒绝
    config = {"tools": {"web": {"allow_private": ["192.168.71.0/24"]}}}
    reason, _ = asyncio.run(web.check_target("http://lan.example:8080/", config))
    assert reason and "10.0.0.9" in reason
    # 主机名登记覆盖该主机私网地址
    config = {"tools": {"web": {"allow_private": ["lan.example:8080"]}}}
    reason, whitelisted = asyncio.run(
        web.check_target("http://lan.example:8080/", config)
    )
    assert reason is None and whitelisted
    # 云元数据链路本地地址不能靠主机名登记放行，须精确登记
    _dns(monkeypatch, {"meta.example": ["169.254.169.254"]})
    config = {"tools": {"web": {"allow_private": ["meta.example"]}}}
    reason, _ = asyncio.run(web.check_target("http://meta.example/", config))
    assert reason
    config = {"tools": {"web": {"allow_private": ["169.254.169.254"]}}}
    reason, _ = asyncio.run(web.check_target("http://meta.example/", config))
    assert reason is None


def test_web_streaming_limit():
    class _Resp:
        status_code = 200
        headers = {"content-type": "text/plain; charset=utf-8"}

        async def aiter_bytes(self):
            for _ in range(10):
                yield b"x" * 1000

    class _Stream:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def stream(self, method, url):
            return _Stream()

    resp = asyncio.run(web._stream_get(_Client(), "https://example.com/", max_bytes=2500))
    assert len(resp.content) == 2500
    assert resp.truncated is True


def test_web_cache_permission_domain_isolation(tmp_path, monkeypatch):
    _dns(monkeypatch, {"example.com": ["93.184.216.34"]})
    calls = {"n": 0}

    class _Resp:
        status_code = 200
        headers = {"content-type": "text/html"}

        async def aiter_bytes(self):
            yield b"<p>hello</p>"

    class _Stream:
        async def __aenter__(self):
            calls["n"] += 1
            return _Resp()

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url):
            return _Stream()

    monkeypatch.setattr(web.httpx, "AsyncClient", _Client)
    tool = _setup(web)["fetch_url"]
    standard = _ctx(tmp_path, profile="standard")
    trusted = _ctx(tmp_path, profile="trusted")
    assert not _call(tool, standard, url="https://example.com/").is_error
    assert not _call(tool, standard, url="https://example.com/").is_error
    assert calls["n"] == 1  # 同权限域命中缓存
    assert not _call(tool, trusted, url="https://example.com/").is_error
    assert calls["n"] == 2  # 不同权限域不共享缓存
    # DNS 变到内网后，即使有缓存也拒绝
    _dns(monkeypatch, {"example.com": ["127.0.0.1"]})
    result = _call(tool, standard, url="https://example.com/")
    assert result.is_error and result.details.get("denied")


# ================================================================== 17 agents / git / dev
def test_spawn_agent_tools_intersection(tmp_path):
    tool = _setup(agents)["spawn_agent"]
    captured: dict = {}

    async def runner(prompt, *, tools, max_steps, label):
        captured["tools"] = tools
        return {"text": "ok", "steps": 1, "tool_calls": 0,
                "stopped_reason": "completed"}

    ctx = _ctx(tmp_path)
    ctx.session.runtime = SimpleNamespace(
        tools=SimpleNamespace(names=lambda: [
            "read_file", "grep_search", "write_file", "spawn_agent", "list_agents",
        ]),
        sub_agents={},
    )
    ctx.run_subagent = runner
    # explorer 角色请求 write_file 不能扩权；交集只剩只读工具
    result = _call(
        tool, ctx, task="x", role="explorer",
        tools=["read_file", "write_file", "spawn_agent"],
    )
    assert not result.is_error, result.content
    assert captured["tools"] == ["read_file"]
    # general 角色可按请求缩小到任意可用工具（除子代理自身）
    result = _call(tool, ctx, task="x", role="general", tools=["write_file"])
    assert not result.is_error
    assert captured["tools"] == ["write_file"]


def _git_repo(root: Path) -> None:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(root)}
    for argv in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@example.com"],
        ["git", "config", "user.name", "t"],
    ):
        subprocess.run(argv, cwd=root, env=env, check=True, capture_output=True)
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=root, env=env, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, env=env,
                   check=True, capture_output=True)


def test_git_ref_validation():
    assert git._valid_ref("main")
    assert git._valid_ref("HEAD~1")
    assert not git._valid_ref("-upload-pack=touch")
    assert not git._valid_ref("--output=/tmp/x")
    assert not git._valid_ref("a..b")
    assert not git._valid_ref("a@{1}")


def test_git_commit_checks_actual_staged_set(tmp_path):
    _git_repo(tmp_path)
    toolset = _setup(git)
    ctx = _ctx(tmp_path)
    # 预先暂存 .env，再只声明提交 b.txt：实际集合含密钥文件，必须拒绝
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    subprocess.run(["git", "add", ".env"], cwd=tmp_path, check=True, capture_output=True)
    result = _call(toolset["git_commit"], ctx, message="add b", paths=["b.txt"])
    assert result.is_error and ".env" in result.content
    # 移出 .env 后，暂存区还有 paths 之外文件也拒绝
    subprocess.run(["git", "restore", "--staged", ".env"], cwd=tmp_path,
                   check=True, capture_output=True)
    (tmp_path / "c.txt").write_text("c\n", encoding="utf-8")
    subprocess.run(["git", "add", "c.txt"], cwd=tmp_path, check=True, capture_output=True)
    result = _call(toolset["git_commit"], ctx, message="add b", paths=["b.txt"])
    assert result.is_error and "c.txt" in result.content
    # 声明全部后可提交，details 带实际文件集合
    result = _call(
        toolset["git_commit"], ctx, message="add b c", paths=["b.txt", "c.txt"]
    )
    assert not result.is_error, result.content
    assert set(result.details["files"]) == {"b.txt", "c.txt"}


def test_dev_fail_closed_and_argv_paths(tmp_path):
    toolset = _setup(dev)
    assert "exec:*" in toolset["run_tests"].capabilities
    # 无权限策略 -> fail-closed
    ctx = _ctx(tmp_path)
    ctx.policy = None
    result = _call(toolset["run_tests"], ctx, command="pytest -q")
    assert result.is_error and result.details.get("denied")
    # 自动识别路径经 argv 传递，含空格/引号的路径不拼 shell
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    framework, argv = dev.detect_tests_argv(tmp_path, ["tests/a b.py", 'x";rm.py'])
    assert framework == "pytest"
    assert argv[-2:] == ["tests/a b.py", 'x";rm.py']
    # 路径越界拒绝
    result = _call(toolset["run_tests"], _ctx(tmp_path), paths=["../outside.py"])
    assert result.is_error and "越界" in result.content


# ================================================================== 17 skills / sysops
def _skill_index(tmp_path: Path, allowed: str = "run_skill_script") -> SkillIndex:
    root = tmp_path / "skills"
    (root / "demo").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_text(
        f"---\nname: demo\ndescription: Demo\nallowed-tools: [{allowed}]\n---\nbody\n",
        encoding="utf-8",
    )
    (root / "demo" / "run.py").write_text("print('ran')\n", encoding="utf-8")
    index = SkillIndex()
    index.add_root(root, origin="learned")
    return index


def test_skill_script_trust_confirm_and_naming(tmp_path):
    tool = _setup(skills)["run_skill_script"]
    index = _skill_index(tmp_path)
    # learned 来源 + 无确认 UI -> 拒绝执行
    ctx = _ctx(tmp_path, skills=index)
    result = _call(tool, ctx, skill="demo", script="run.py")
    assert result.is_error and result.details.get("denied")
    # 确认后可执行；新名 run_skill_script 声明有效
    ctx = _ctx(tmp_path, ui=_YesUI(), skills=index)
    result = _call(tool, ctx, skill="demo", script="run.py")
    assert not result.is_error and "ran" in result.content
    # 旧名 run_script 仍兼容
    index2 = _skill_index(tmp_path / "old", allowed="run_script")
    ctx = _ctx(tmp_path, ui=_YesUI(), skills=index2)
    result = _call(tool, ctx, skill="demo", script="run.py")
    assert not result.is_error


def test_sysops_cmdline_redaction_and_kill_confirm(tmp_path, monkeypatch):
    rows = [{
        "pid": 4242, "name": "app", "cpu": 1.0, "rss": 1024, "user": "u",
        "cmd": "app --password=hunter2 --token abc123 https://u:pw@h/x?api_key=zz",
    }]
    rendered = sysops.render_processes(rows)
    for secret in ("hunter2", "abc123", "pw@", "api_key=zz"):
        assert secret not in rendered
    assert "***" in rendered

    tool = _setup(sysops)["kill_process"]
    monkeypatch.setattr(
        sysops, "process_rows",
        lambda *a, **k: [{"pid": 4242, "name": "app", "cpu": 0, "rss": 0,
                          "user": "", "cmd": "app"}],
    )
    killed: list[int] = []
    monkeypatch.setattr(sysops, "_psutil", lambda: None)
    monkeypatch.setattr(sysops.os, "kill", lambda pid, sig: killed.append(pid))
    # 无确认 UI -> 不杀
    result = _call(tool, _ctx(tmp_path), pid=4242)
    assert result.is_error and result.details.get("denied")
    assert killed == []
    # 确认后才杀
    result = _call(tool, _ctx(tmp_path, ui=_YesUI()), pid=4242)
    assert not result.is_error and killed == [4242]


def test_sysops_check_port_private_needs_confirm(tmp_path):
    tool = _setup(sysops)["check_port"]
    result = _call(tool, _ctx(tmp_path), host="127.0.0.1", port=9, timeout_s=0.5)
    assert result.is_error and result.details.get("denied")
    assert "未确认" in result.content


# ================================================================== 17 process
def test_process_empty_session_isolation(tmp_path):
    ctx1 = _ctx(tmp_path)
    ctx2 = _ctx(tmp_path)
    ctx1.session.id = ""
    ctx2.session.id = ""
    assert process._session_id(ctx1)
    assert process._session_id(ctx1) == process._session_id(ctx1)
    assert process._session_id(ctx1) != process._session_id(ctx2)
    assert process._session_id(SimpleNamespace(session=None)) == ""


def test_process_read_truncation_offset():
    proc = process._Proc(
        handle="pX", session_id="s", command="x",
        popen=SimpleNamespace(pid=1),
        buffer=bytearray(b"0123456789" * 10),
        exit_code=0,
    )
    first = process._read(proc, 0, 0, 100)
    # max_chars 下限由参数模型保证；这里直接测内部函数的小上限行为
    assert first.details["next_offset"] <= 100
    proc2 = process._Proc(
        handle="pY", session_id="s", command="x",
        popen=SimpleNamespace(pid=1),
        buffer=bytearray(("a" * 500 + "b" * 500).encode()),
        exit_code=0,
    )
    page1 = process._read(proc2, 0, 0, 400)
    assert page1.details["truncated"] is True
    assert page1.details["next_offset"] == 400
    page2 = process._read(proc2, page1.details["next_offset"], 0, 400)
    assert page2.details["next_offset"] == 800
    assert "b" in page2.content


def test_process_start_limit_reservation(tmp_path, monkeypatch):
    tool = _setup(process)["process_start"]
    # 把上限占满（预留名额），新启动应被拒绝且不 spawn
    with process._LOCK:
        process._RESERVED[0] = process.MAX_PROCESSES
    try:
        result = _call(tool, _ctx(tmp_path), command="echo hi", wait_s=0)
        assert result.is_error and "上限" in result.content
    finally:
        with process._LOCK:
            process._RESERVED[0] = 0


# ================================================================== 17 fs / search
def test_fs_non_utf8_rejected(tmp_path):
    toolset = _setup(fs)
    ctx = _ctx(tmp_path)
    (tmp_path / "latin.txt").write_bytes("café\n".encode("latin-1"))
    assert _call(toolset["read_file"], ctx, path="latin.txt").is_error
    assert _call(
        toolset["edit_file"], ctx, path="latin.txt",
        old_string="caf", new_string="x",
    ).is_error
    assert _call(
        toolset["write_file"], ctx, path="latin.txt", content="new"
    ).is_error
    # 原文件未被损坏
    assert (tmp_path / "latin.txt").read_bytes() == "café\n".encode("latin-1")


def test_fs_hash_recheck_same_size_same_mtime(tmp_path):
    toolset = _setup(fs)
    ctx = _ctx(tmp_path)
    target = tmp_path / "a.txt"
    target.write_text("aaaa\n", encoding="utf-8")
    assert not _call(toolset["read_file"], ctx, path="a.txt").is_error
    stat = target.stat()
    target.write_text("bbbb\n", encoding="utf-8")
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = _call(
        toolset["edit_file"], ctx, path="a.txt",
        old_string="bbbb", new_string="cccc",
    )
    assert result.is_error and result.details.get("stale")
    assert target.read_text(encoding="utf-8") == "bbbb\n"


def test_fs_same_file_multiple_patches_sequential(tmp_path):
    toolset = _setup(fs)
    ctx = _ctx(tmp_path)
    patch = (
        "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+one\n"
        "--- a/new.txt\n+++ b/new.txt\n@@ -1 +1,2 @@\n one\n+two\n"
    )
    result = _call(toolset["apply_patch"], ctx, patch=patch, paths=["new.txt"])
    assert not result.is_error, result.content
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    # 修改后删除同一文件
    patch2 = (
        "--- a/new.txt\n+++ b/new.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
        "--- a/new.txt\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-one\n-TWO\n"
    )
    result = _call(toolset["apply_patch"], ctx, patch=patch2, paths=["new.txt"])
    assert not result.is_error, result.content
    assert not (tmp_path / "new.txt").exists()


def test_grep_and_outline_symlink_escape(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir(exist_ok=True)
    (outside / "secret.py").write_text("def hidden():\n    pass  # needle\n", encoding="utf-8")
    (tmp_path / "link.py").symlink_to(outside / "secret.py")
    (tmp_path / "real.py").write_text("x = 1  # needle\n", encoding="utf-8")
    toolset = _setup(search)
    ctx = _ctx(tmp_path)
    result = _call(toolset["grep_search"], ctx, pattern="needle", path=".")
    assert "real.py" in result.content
    assert "hidden" not in result.content
    outline = _call(toolset["file_outline"], ctx, path="link.py")
    assert outline.is_error
    # glob 越界拒绝
    assert _call(
        toolset["grep_search"], ctx, pattern="x", path=".", glob="../*.py"
    ).is_error


# ================================================================== 17 xlsx / manifests
def test_xlsx_formula_escape_atomic_and_limits(tmp_path):
    pytest.importorskip("openpyxl")
    spec = importlib.util.spec_from_file_location(
        "xlsx_ext", REPO / "capabilities" / "office" / "extensions" / "xlsx.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    toolset = _setup(module)
    ctx = _ctx(tmp_path)
    result = _call(
        toolset["xlsx_write"], ctx, path="book.xlsx",
        rows=[["name", "value"], ["a", "=SUM(1,2)"], ["b", "+cmd"], ["c", 3]],
    )
    assert not result.is_error, result.content
    # 无临时文件残留
    assert [p.name for p in tmp_path.iterdir()] == ["book.xlsx"]
    import openpyxl

    wb = openpyxl.load_workbook(tmp_path / "book.xlsx")
    ws = wb.active
    assert ws["B2"].data_type != "f"
    assert ws["B2"].value == "=SUM(1,2)"
    assert ws["B3"].data_type != "f"
    wb.close()
    read = _call(toolset["xlsx_read"], ctx, path="book.xlsx")
    assert "=SUM(1,2)" in read.content
    # 超限拒绝
    too_many = _call(
        toolset["xlsx_write"], ctx, path="big.xlsx",
        rows=[["x"]] * (module.MAX_ROWS + 1),
    )
    assert too_many.is_error
    # 非 xlsx / 过大文件拒绝读取
    (tmp_path / "fake.xlsx").write_bytes(b"not a zip")
    assert _call(toolset["xlsx_read"], ctx, path="fake.xlsx").is_error


def test_clawhub_pinned_and_manifest_names():
    clawhub = (REPO / "capabilities" / "clawhub" / "SKILL.md").read_text(encoding="utf-8")
    assert "clawhub@latest" not in clawhub
    assert "clawhub@0.26.0" in clawhub
    assert "confirmation" in clawhub
    manifest = (REPO / "capabilities" / "clawhub" / "markbot.toml").read_text(encoding="utf-8")
    assert "exec:npx" in manifest
    weather = (
        REPO / "capabilities" / "weather" / "skills" / "weather" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "web_fetch" not in weather
    assert "fetch_url" in weather
    for rel in ("capabilities/skill-creator/SKILL.md", "capabilities/tmux/SKILL.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "run_skill_script" in text
        assert "[run_command, run_script" not in text
    cron_manifest = (REPO / "capabilities" / "cron" / "markbot.toml").read_text(encoding="utf-8")
    assert '"ui"' in cron_manifest
