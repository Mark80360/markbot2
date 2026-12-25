from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import BaseModel

from markbot.api import Tool, ToolResult
from markbot.kernel.config import load_config
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider


class _Empty(BaseModel):
    pass


def test_streamed_text_survives_provider_failure(make_kernel):
    class StreamThenFail:
        name = "failing"

        async def complete(self, payload, on_delta=None):
            if on_delta is not None:
                on_delta("已经发给用户的部分")
            raise RuntimeError("upstream down")

    chunks: list[str] = []
    kernel = make_kernel(provider=StreamThenFail())
    result = asyncio.run(kernel.run("hi", on_delta=chunks.append))

    assert result.stopped_reason == "error"
    assert result.text == "已经发给用户的部分"
    assert chunks == ["已经发给用户的部分"]


def test_cancelled_tool_batch_still_pairs_results(make_kernel):
    started = asyncio.Event()

    async def slow(ctx, args: _Empty) -> ToolResult:
        started.set()
        await asyncio.sleep(30)
        return ToolResult("done")

    provider = ScriptedProvider(
        [ModelReply(tool_calls=[ToolCall(id="c1", name="slow", args={})])]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="slow", description="slow", params=_Empty, handler=slow, safe_readonly=True),
        origin="test",
    )

    async def main() -> None:
        task = asyncio.create_task(kernel.run("go", archive=False))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())

    messages = kernel.session.messages
    assert [message.role for message in messages] == ["user", "assistant", "tool"]
    assert messages[1].tool_calls[0].id == "c1"
    assert messages[2].tool_call_id == "c1"
    assert messages[2].content.startswith("回合被中断")


def test_repeated_identical_calls_are_guarded(make_kernel):
    replies = [
        ModelReply(tool_calls=[ToolCall(id=f"c{index}", name="echo", args={"text": "x"})])
        for index in range(5)
    ] + ["结束"]
    kernel = make_kernel(provider=ScriptedProvider(replies))

    result = asyncio.run(kernel.run("go", archive=False))

    # 停滞检测接管：相同调用重复达上限以 stagnation 停止并报告已尝试路径
    assert result.stopped_reason == "stagnation"
    results = [message for message in kernel.session.messages if message.role == "tool"]
    assert len(results) == 5
    assert all(message.tool_call_id for message in results)


def test_consecutive_permission_denials_stop_turn(make_kernel):
    summary = "抱歉，刚才连续三次调用工具都被权限策略拦截，所以我没法继续查询；可以换个说法再试。"
    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[
                    ToolCall(id=f"c{index}", name="echo", args={"text": f"x{index}"})
                    for index in range(3)
                ]
            ),
            summary,
        ]
    )
    kernel = make_kernel(provider=provider)
    kernel.events.subscribe(
        "tool_call", "test", lambda **kwargs: {"block": True, "reason": "no"}
    )
    chunks: list[str] = []

    result = asyncio.run(kernel.run("go", archive=False, on_delta=chunks.append))

    assert result.stopped_reason == "guarded"
    assert result.text == summary
    assert result.error and "连续" in result.error and result.error != "连续 3 次工具调用被拒绝，已停止"
    assert len(provider.calls) == 2
    summary_payload = provider.calls[1]
    assert summary_payload["tools"] == []
    reminder = [
        str(message.get("content") or "")
        for message in summary_payload["messages"]
        if message.get("role") == "user"
    ][-1]
    assert "连续 3 次工具调用被权限策略拒绝" in reminder
    assert "no" in reminder
    assert summary in "".join(chunks)
    tools = [message for message in kernel.session.messages if message.role == "tool"]
    assert len(tools) == 3
    assert all(message.is_error for message in tools)
    assert all(message.tool_call_id for message in tools)
    assert kernel.session.messages[-1].role == "assistant"
    assert kernel.session.messages[-1].content == summary


def test_denial_summary_failure_falls_back_to_friendly_text(make_kernel):
    def broken_summary(payload):
        raise RuntimeError("provider down")

    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[
                    ToolCall(id=f"c{index}", name="echo", args={"text": f"x{index}"})
                    for index in range(3)
                ]
            ),
            broken_summary,
        ]
    )
    kernel = make_kernel(provider=provider)
    kernel.events.subscribe(
        "tool_call", "test", lambda **kwargs: {"block": True, "reason": "extension denied"}
    )

    result = asyncio.run(kernel.run("go", archive=False))

    assert result.stopped_reason == "guarded"
    assert "抱歉" in result.text
    assert "权限策略拒绝" in result.text
    assert "处理失败" not in result.text
    assert result.error and "连续" in result.error
    tools = [message for message in kernel.session.messages if message.role == "tool"]
    assert len(tools) == 3
    assert all(message.tool_call_id for message in tools)


def test_over_budget_batch_executes_allowed_calls_then_guards_rest(
    tmp_path, home, project, make_kernel
):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        '[agent]\nprovider = "echo"\nmodel = "echo"\nmax_tool_calls = 2\n',
        encoding="utf-8",
    )
    cfg = load_config(home=home, project_root=project)
    assert cfg.agent.max_tool_calls == 2
    replies = [
        ModelReply(
            tool_calls=[
                ToolCall(id=f"c{index}", name="echo", args={"text": f"v{index}"})
                for index in range(4)
            ]
        ),
        "不应再被调用",
    ]
    kernel = make_kernel(provider=ScriptedProvider(replies), config=cfg)
    assert kernel.loop._cfg.max_tool_calls == 2

    result = asyncio.run(kernel.run("go", archive=False))

    assert result.stopped_reason == "guarded"
    assert result.tool_calls == 4
    tools = [message for message in kernel.session.messages if message.role == "tool"]
    assert [message.tool_call_id for message in tools] == [
        "c0", "c1", "c2", "c3"
    ]
    # 预算内前 2 个正常执行，其余补齐 guard 结果；整批不再全部丢弃
    assert not tools[0].is_error and not tools[1].is_error
    assert tools[2].is_error and tools[3].is_error
    assert all("超过上限" in message.content for message in tools[2:])


def test_archive_only_memory_forget_does_not_trip_stagnation(make_kernel, home):
    """连续多次 memory_forget 仅剩只读归档命中时，应作为成功进展而非连败。"""
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        '[agent]\nprovider = "echo"\nmodel = "echo"\n'
        '[permissions]\nprofile = "unrestricted"\n',
        encoding="utf-8",
    )
    wiki = home / "learned" / "memory" / "wiki"
    wiki.mkdir(parents=True)
    topics = [f"archive-topic-{index}" for index in range(10)]
    for topic in topics:
        (wiki / f"{topic}.md").write_text(f"# {topic}\n\n内容\n", encoding="utf-8")
    archive = home / "sessions" / "sess_old" / "events.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text(
        "\n".join(
            json.dumps({"content": f"之前讨论过 {topic}"}, ensure_ascii=False)
            for topic in topics
        )
        + "\n",
        encoding="utf-8",
    )
    replies = [
        ModelReply(
            tool_calls=[ToolCall(id=f"f{index}", name="memory_forget", args={"topic": topic})]
        )
        for index, topic in enumerate(topics)
    ] + ["整理完成"]
    kernel = make_kernel(provider=ScriptedProvider(replies))

    result = asyncio.run(kernel.run("go", archive=False))

    assert result.stopped_reason == "completed", result.error
    assert result.text == "整理完成"
    assert all(not (wiki / f"{topic}.md").exists() for topic in topics)
    tools = [message for message in kernel.session.messages if message.role == "tool"]
    assert len(tools) == len(topics)
    assert all(not message.is_error for message in tools)
    assert all("无需重试" in message.content for message in tools)
    reminders = [
        str(message.content)
        for message in kernel.session.messages
        if message.role == "user"
    ]
    assert not any("检测到停滞迹象" in text for text in reminders)
