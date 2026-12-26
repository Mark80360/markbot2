"""v2 B 线：固定开销降档 / 缓存正确性 / 工具学习 / 溢出识别。"""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

from pydantic import BaseModel

from markbot.api.tool import Tool, ToolResult
from markbot.kernel import efficiency as eff
from markbot.kernel.context import _append_todos_tail
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.tools import SessionToolCatalog


class _Args(BaseModel):
    path: str = ""
    pattern: str = ""


def make_tool(name="read_file", caps=frozenset({"fs.read:./**"}), readonly=True, expose="direct"):
    return Tool(
        name=name, description="", params=_Args,
        handler=lambda ctx, args: ToolResult(content="ok"),
        capabilities=caps, safe_readonly=readonly, expose=expose,
    )


# ---------------------------------------------------------- 工具集不随分类裁剪
def test_question_turn_sends_all_direct_tools(make_kernel):
    """问句不再触发按分类裁剪工具集：direct 工具（含 run_command）始终可见。"""
    provider = ScriptedProvider(["好的"])
    kernel = make_kernel(provider=provider)
    result = asyncio.run(kernel.run("浦建路的巴黎春天有啥好吃的？", archive=False))
    assert result.stopped_reason == "completed"
    registry_names = {tool.name for tool in kernel.runtime.tools.all()}
    sent = {tool["name"] for tool in provider.calls[0]["tools"]}
    assert "load_tools" in sent
    assert "run_command" in sent and "write_file" in sent
    assert sent == {
        name for name in registry_names
        if kernel.runtime.tools.get(name).expose == "direct"
    }


def test_deferred_tool_success_retained_without_load_tools(make_kernel):
    """模型绕过 load_tools 直接调用 deferred 工具成功，后续回合也必须继续下发。"""

    class EmptyIn(BaseModel):
        pass

    async def handler(ctx, args):
        return ToolResult(content="ok")

    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(id="c1", name="late_tool", args={})]),
        ModelReply(tool_calls=[ToolCall(id="c2", name="late_tool", args={})]),
        "完成",
    ])
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(Tool(
        name="late_tool", description="", params=EmptyIn, handler=handler,
        expose="deferred", safe_readonly=True,
    ))
    result = asyncio.run(kernel.run("直接调用未加载工具", archive=False))
    assert result.stopped_reason == "completed"
    assert "late_tool" not in {t["name"] for t in provider.calls[0]["tools"]}
    assert "late_tool" in {t["name"] for t in provider.calls[1]["tools"]}
    assert "late_tool" in kernel.session.metadata[SessionToolCatalog.ACTIVE_KEY]


def test_deferred_tool_failure_not_retained(make_kernel):
    class EmptyIn(BaseModel):
        pass

    async def handler(ctx, args):
        return ToolResult.error("boom")

    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(id="c1", name="bad_tool", args={})]),
        "完成",
    ])
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(Tool(
        name="bad_tool", description="", params=EmptyIn, handler=handler,
        expose="deferred", safe_readonly=True,
    ))
    result = asyncio.run(kernel.run("调用会失败的工具", archive=False))
    assert result.stopped_reason == "completed"
    assert "bad_tool" not in {t["name"] for t in provider.calls[1]["tools"]}
    assert "bad_tool" not in (kernel.session.metadata.get(
        SessionToolCatalog.ACTIVE_KEY) or [])


def test_deferred_activation_retained_across_turns(make_kernel):
    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(
            id="c1", name="load_tools", args={"names": ["git_diff"]})]),
        "第一轮",
        "第二轮",
    ])
    kernel = make_kernel(provider=provider)
    asyncio.run(kernel.run("帮我看看代码改动并修复测试失败的问题", archive=False))
    asyncio.run(kernel.run("继续刚才的编码任务，把测试跑完", archive=False))
    last_tools = {tool["name"] for tool in provider.calls[-1]["tools"]}
    assert "git_diff" in last_tools  # 跨回合保留，不清零


def test_deferred_activation_survives_archive_restore(make_kernel, home):
    """gateway 重启后会话从归档恢复，load_tools 激活记录不能丢。"""
    import json

    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(
            id="c1", name="load_tools", args={"names": ["git_diff"]})]),
        "第一轮",
    ])
    first = make_kernel(provider=provider)
    result = asyncio.run(first.run("帮我看看代码改动并修复测试失败的问题"))
    sid = result.session_id
    meta = json.loads((home / "sessions" / sid / "meta.json").read_text(encoding="utf-8"))
    assert "git_diff" in meta["active_tools"]

    restarted_provider = ScriptedProvider(["第二轮"])
    restarted = make_kernel(provider=restarted_provider)
    asyncio.run(restarted.run("继续刚才的编码任务，把测试跑完", session_id=sid))
    last_tools = {tool["name"] for tool in restarted_provider.calls[-1]["tools"]}
    assert "git_diff" in last_tools


def test_schema_cache_identity_and_invalidation(make_kernel):
    kernel = make_kernel(["hi"])
    registry = kernel.runtime.tools
    first = registry.schemas()
    second = registry.schemas()
    assert first is not second  # 列表副本
    assert first[0] is second[0]  # schema dict 本体走缓存
    registry.register(make_tool(name="brand_new_tool"))
    names = {schema["name"] for schema in registry.schemas()}
    assert "brand_new_tool" in names  # 注册即失效


def test_catalog_ranks_by_learning():
    from markbot.kernel.tools import ToolRegistry

    registry = ToolRegistry()
    registry.register(make_tool(name="aaa_tool", expose="deferred"))
    registry.register(make_tool(name="zzz_tool", expose="deferred"))
    learning = eff.ToolLearning()
    for _ in range(5):
        learning.record("zzz_tool", ok=True, latency_ms=10)
        learning.record("aaa_tool", ok=False, latency_ms=5000)
    session = SimpleNamespace(metadata={})
    catalog = SessionToolCatalog(registry, session, ranker=learning.rank)
    assert [row["name"] for row in catalog.catalog()] == ["zzz_tool", "aaa_tool"]
    # 确定性：同历史同顺序；无历史中性分
    assert learning.rank(["b", "a"]) == ["a", "b"]
    assert learning.score("never_seen") == 0.5


# ---------------------------------------------------------- todos 前缀稳定
def test_todos_tail_keeps_prefix_stable():
    history = [
        {"role": "user", "content": "做任务"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "结果"},
    ]
    a = _append_todos_tail(history, "1. [~] 第一步")
    b = _append_todos_tail(history, "1. [x] 第一步\n2. [~] 第二步")
    assert a[:-1] == b[:-1] == history  # 历史前缀逐字不变
    assert a[-1]["role"] == "user" and "第一步" in a[-1]["content"]
    # 末条 user 时并入副本，不改原消息
    merged = _append_todos_tail([{"role": "user", "content": "hi"}], "1. [ ] x")
    assert merged[0]["content"].startswith("hi") and "任务清单" in merged[0]["content"]


def test_todos_not_in_system_prompt(make_kernel):
    provider = ScriptedProvider(["好"])
    kernel = make_kernel(provider=provider)
    asyncio.run(kernel.run("你好", archive=False))
    session = kernel.session
    session.todos = [{"content": "秘密任务项", "status": "in_progress"}]
    payload = asyncio.run(
        kernel.loop._context.build(session, kernel.loop._tool_schemas(session))
    )
    assert "秘密任务项" not in payload["system"]
    assert "秘密任务项" in payload["messages"][-1]["content"]


# ---------------------------------------------------------- 缓存正确性复现
def test_todo_read_not_cacheable_no_cross_session_leak():
    todo_read = make_tool(name="todo_read", caps=frozenset({"ui"}), readonly=True)
    assert not eff.is_cacheable(todo_read)
    cache = eff.ReadonlyCache()
    assert cache.put(todo_read, {}, ToolResult(content="A 的清单")) is False
    assert cache.get(todo_read, {}) is None


def test_glob_invalidation_uses_static_prefix(tmp_path):
    assert eff.glob_static_prefix("src/**/*.py") == "src"
    assert eff.glob_static_prefix("**/*.py") == "."
    glob_tool = make_tool(name="glob_files")
    cache = eff.ReadonlyCache()
    cache.put(glob_tool, {"pattern": "src/**/*.py"}, ToolResult(content="src/a.py"))
    cache.put(make_tool(), {"path": "other/b.py"}, ToolResult(content="b"))
    removed = cache.invalidate([str(tmp_path / "src" / "a.py")], root=tmp_path)
    assert removed == 1  # glob 条目失效，无关 read 保留
    assert cache.get(make_tool(), {"path": "other/b.py"}) is not None


def test_safe_readonly_never_invalidates_and_ui_write_scoped(tmp_path):
    cache = eff.ReadonlyCache()
    cache.put(make_tool(), {"path": "a.py"}, ToolResult(content="a"))
    snapshot = make_tool(name="browser_snapshot", caps=frozenset({"browser"}), readonly=True)
    assert eff.invalidation_scope(snapshot, {}, tmp_path) == ()
    todo_write = make_tool(name="todo_write", caps=frozenset({"ui"}), readonly=False)
    assert eff.invalidation_scope(todo_write, {}, tmp_path) == ()
    write = make_tool(name="write_file", caps=frozenset({"fs.write:./**"}), readonly=False)
    assert eff.invalidation_scope(write, {"path": "a.py"}, tmp_path) == (
        str(tmp_path / "a.py"),
    )
    shell = make_tool(name="run_command", caps=frozenset({"exec"}), readonly=False)
    assert eff.invalidation_scope(shell, {"command": "ls"}, tmp_path) is None


def test_invalidate_normalizes_relative_and_absolute(tmp_path):
    cache = eff.ReadonlyCache()
    cache.put(make_tool(), {"path": "src/a.py"}, ToolResult(content="a"))
    cache.put(make_tool(), {"path": "src/b.py"}, ToolResult(content="b"))
    # 绝对写路径失效相对读条目，只失效相关路径
    removed = cache.invalidate([str(tmp_path / "src" / "a.py")], root=tmp_path)
    assert removed == 1
    assert cache.get(make_tool(), {"path": "src/b.py"}) is not None
    # 反向：相对写失效绝对读
    cache.put(make_tool(), {"path": str(tmp_path / "src" / "c.py")},
              ToolResult(content="c"))
    assert cache.invalidate(["src/c.py"], root=tmp_path) == 1


def test_directory_fingerprint_detects_external_edit(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")
    before = eff.workspace_fingerprint(tmp_path, ["."])
    target.write_text("x = 123456789\n", encoding="utf-8")  # 外部编辑改 size
    after = eff.workspace_fingerprint(tmp_path, ["."])
    assert before != after
    # 同 size 外部编辑改 mtime 也能发现
    stat = target.stat()
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert eff.workspace_fingerprint(tmp_path, ["."]) != after


def test_write_failure_still_invalidates_via_loop_scope(tmp_path):
    # loop 侧对写失败也按 scope 失效；这里验证 scope 与缓存联动
    cache = eff.ReadonlyCache()
    cache.put(make_tool(), {"path": "a.py"}, ToolResult(content="old"))
    write = make_tool(name="edit_file", caps=frozenset({"fs.write:./**"}), readonly=False)
    scope = eff.invalidation_scope(write, {"path": "a.py"}, tmp_path)
    cache.invalidate(scope, root=tmp_path)
    assert cache.get(make_tool(), {"path": "a.py"}) is None


# ---------------------------------------------------------- 溢出识别
def test_context_overflow_identification():
    assert eff.is_context_overflow_error(
        RuntimeError("HTTP 400 context_length_exceeded: too many tokens"))
    assert eff.is_context_overflow_error(RuntimeError("prompt is too long"))
    # 裸 413 是否算溢出由 A 线 is_context_overflow 口径决定（委托优先）
    assert not eff.is_context_overflow_error(RuntimeError("HTTP 429 rate limit"))
    assert not eff.is_context_overflow_error(RuntimeError("HTTP 401 unauthorized"))
    assert not eff.is_context_overflow_error(None)


def test_skill_index_prompt_cache_invalidates_on_change(tmp_path):
    from markbot.kernel.runtime_view import SkillIndex

    root = tmp_path / "skills"
    skill_dir = root / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 第一版\n---\n正文\n", encoding="utf-8")
    index = SkillIndex()
    index.add_root(root, origin="test")
    first = index.index_prompt()
    assert "第一版" in first
    assert index.index_prompt() is first  # 命中渲染缓存
    time.sleep(0.01)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: 第二版更长一点\n---\n正文\n", encoding="utf-8")
    assert "第二版" in index.index_prompt()  # 指纹变化即失效
