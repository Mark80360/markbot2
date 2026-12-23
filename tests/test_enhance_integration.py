"""智能与效率增强的接线整合测试：路由/缓存/停滞/验证/前缀稳定。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic import BaseModel

from markbot.api import Tool, ToolResult
from markbot.kernel.context import ContextBuilder
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.runtime_view import SkillIndex, Strategy
from markbot.kernel.session import Session


class _PathIn(BaseModel):
    path: str


def test_routing_simple_question_uses_fast_role(make_kernel):
    main = ScriptedProvider(["主模型回答"])
    fast = ScriptedProvider(["fast 回答"])
    kernel = make_kernel(provider=main)
    kernel.loop._role_providers = {"fast": fast}
    result = asyncio.run(kernel.run("什么是 Python？", archive=False))
    assert result.text == "fast 回答"


def test_readonly_cache_hit_avoids_second_handler_call(make_kernel, project):
    (project / "a.txt").write_text("hello", encoding="utf-8")
    calls = {"n": 0}

    def handler(ctx, args: _PathIn) -> ToolResult:
        calls["n"] += 1
        return ToolResult(content="hello")

    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(id="c1", name="read_thing", args={"path": "a.txt"})]),
        ModelReply(tool_calls=[ToolCall(id="c2", name="read_thing", args={"path": "a.txt"})]),
        "完成",
    ])
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="read_thing", description="read", params=_PathIn, handler=handler,
             capabilities=["fs.read:./**"], safe_readonly=True,
             arg_roles={"path": "path"}),
        origin="test",
    )
    result = asyncio.run(kernel.run("读两次", archive=False))
    assert result.stopped_reason == "completed"
    assert calls["n"] == 1  # 第二次命中只读缓存


def test_stagnation_stop_after_repeated_identical_calls(make_kernel):
    replies = [
        ModelReply(tool_calls=[ToolCall(id=f"c{i}", name="echo", args={"text": "x"})])
        for i in range(6)
    ] + ["结束"]
    kernel = make_kernel(provider=ScriptedProvider(replies))
    result = asyncio.run(kernel.run("go", archive=False))
    assert result.stopped_reason == "stagnation"
    # 用户看到友好说明；完整尝试报告仍保留在 error/日志里
    assert "echo" in result.text
    assert "抱歉，这次没能完成" in result.text
    assert "已尝试路径" not in result.text
    assert "已尝试路径" in result.error


def test_verify_enforce_injects_verification_before_completion(make_kernel, home, project):
    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(
            id="c1", name="write_file",
            args={"path": "mod.py", "content": "x = 1\n"},
        )]),
        "已完成",
        "已验证，确实完成",
    ])
    from markbot.kernel.config import load_config
    cfg = load_config(home=home, project_root=project)
    cfg.permissions.profile = "trusted"
    kernel = make_kernel(provider=provider, config=cfg)
    result = asyncio.run(kernel.run("写个模块", archive=False))
    assert result.stopped_reason == "completed"
    user_texts = [m.content for m in kernel.session.messages if m.role == "user"]
    assert any("验证" in text for text in user_texts)


def test_stable_prefix_and_tool_order_across_builds():
    runtime = SimpleNamespace(
        learned_dir=None, entries={},
        strategy=Strategy(system_prompt="sys", guardrails="guard"),
        skills=SkillIndex(),
    )
    builder = ContextBuilder(runtime, budget_chars=10_000,
                             environment=lambda session=None: "<env>固定</env>")
    session = Session("x", append_request=False)
    tools = [{"name": "b_tool"}, {"name": "a_tool"}]
    builder.begin_turn(session)
    first = asyncio.run(builder.build(session, tools))
    second = asyncio.run(builder.build(session, tools))
    builder.end_turn(session)
    def stable(p):
        return [b["text"] for b in p["system_blocks"] if b.get("cache")]
    assert stable(first) == stable(second) and stable(first)
    assert [t["name"] for t in first["tools"]] == ["b_tool", "a_tool"]
    assert first["tools"] == second["tools"]
