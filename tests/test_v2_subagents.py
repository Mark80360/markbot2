"""v2 B 线：子代理排队 / 共享缓存 / 黑板 / 角色模型 / 改动回写。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from markbot.api.ui import NullUI
from markbot.extensions import agents
from markbot.kernel import efficiency as eff
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.registry import SourceSet, StagedExtensionAPI
from markbot.kernel.session import Session


def _spawn_tool(config=None):
    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("test", source=source, ui=NullUI(), config=config or {})
    agents.setup(api)
    api.commit()
    return {tool.name: tool for tool in source.tools}["spawn_agent"]


def _ctx(runner, session_id="s-queue"):
    session = SimpleNamespace(
        id=session_id, metadata={},
        runtime=SimpleNamespace(
            tools=SimpleNamespace(names=lambda: ["read_file", "write_file"]),
            sub_agents={},
        ),
    )
    return SimpleNamespace(session=session, run_subagent=runner)


def test_parallel_over_limit_queues_instead_of_error():
    tool = _spawn_tool({"subagents": {"max_parallel": 1}})
    order: list[str] = []
    running = 0
    peak = 0

    async def runner(prompt, *, tools, max_steps, label, role=""):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        order.append(label)
        await asyncio.sleep(0.05)
        running -= 1
        return {"text": "【结论】\nok", "steps": 1, "tool_calls": 0,
                "stopped_reason": "completed", "changed_files": []}

    async def main():
        ctx = _ctx(runner)
        return await asyncio.gather(
            tool.handler(ctx, tool.params(task="a", role="explorer")),
            tool.handler(ctx, tool.params(task="b", role="explorer")),
            tool.handler(ctx, tool.params(task="c", role="explorer")),
        )

    results = asyncio.run(main())
    assert all(not result.is_error for result in results)
    assert peak == 1  # 信号量排队：同时只跑一个，其余等待而非报错
    assert len(order) == 3


def test_blackboard_build_from_confirmed_facts():
    parent = SimpleNamespace(
        metadata={"confirmed_facts": ["入口在 src/app.py", {"fact": "用 pytest"}]},
        todos=[{"content": "读代码", "status": "completed"},
               {"content": "改代码", "status": "in_progress"}],
        file_changes={"src/a.py": {"at": 1.0}},
    )
    board = eff.build_blackboard(parent)
    assert "入口在 src/app.py" in board and "用 pytest" in board
    assert "已完成：读代码" in board and "改代码" not in board
    assert "src/a.py" in board
    assert eff.build_blackboard(SimpleNamespace(metadata={}, todos=[], file_changes={})) == ""


def test_kernel_shared_cache_and_explorer_fast_role(make_kernel):
    provider = ScriptedProvider(["子结论", "父结论"])
    kernel = make_kernel(provider=provider)
    assert kernel._shared_cache is kernel.loop._cache
    assert kernel._tool_learning is kernel.loop._tool_learning
    parent = Session("父任务", session_id="parent1", skills=kernel.runtime.skills,
                     runtime=kernel.runtime, events_dir=None)
    parent.metadata["confirmed_facts"] = ["已确认：入口在 app.py"]
    outcome = asyncio.run(kernel.run_subagent(
        parent, "探索入口", tools=["read_file"], label="explorer", role="explorer"))
    assert outcome["provider_role"] == "fast"  # explorer 不用 coder 档
    assert outcome["blackboard_injected"] is True
    # 黑板进了子代理请求消息
    child_payload = provider.calls[0]
    assert any("已确认：入口在 app.py" in str(m.get("content") or "")
               for m in child_payload["messages"])


def test_subagent_file_changes_writeback_to_parent(make_kernel, project):
    provider = ScriptedProvider([
        ModelReply(tool_calls=[ToolCall(
            id="c1", name="write_file",
            args={"path": "sub_out.py", "content": "x = 1\n"})]),
        "【结论】\n已写文件",
    ])
    kernel = make_kernel(provider=provider)

    class _YesUI(NullUI):
        async def confirm(self, title, message):
            return True

    kernel.ui = _YesUI()
    parent = Session("父任务", session_id="parent2", skills=kernel.runtime.skills,
                     runtime=kernel.runtime, events_dir=None)
    outcome = asyncio.run(kernel.run_subagent(
        parent, "写一个文件", tools=["write_file", "read_file"],
        label="general", role="general"))
    assert outcome["changed_files"]
    # 回写父 file_changes + code_changed_at，触发父验证闭环
    assert any("sub_out.py" in path for path in parent.file_changes)
    assert getattr(parent, "code_changed_at", 0) > 0
    assert (project / "sub_out.py").exists()
