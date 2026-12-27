"""统一命令层与任务中插话（``/btw``）的回归测试。

覆盖：
- 命令解析、状态渲染、``/stop`` / ``/btw`` 的委托；
- 插话只在安全点生效：工具结果写回之后、模型准备结束之前；
- 任务不存在 / 未开始 / 已结束时拒绝插话；
- ``/stop`` 丢弃尚未消费的插话。
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from pydantic import BaseModel

from markbot.api import Tool, ToolResult
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.schema.session_log import SessionLog
from markbot.server.commands import (
    CommandResult,
    SessionCommands,
    format_status,
    parse_command,
)


class _Empty(BaseModel):
    pass


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _run_in_thread(kernel, prompt: str, session_id: str, **kwargs):
    box: dict = {}

    def target() -> None:
        box["result"] = asyncio.run(kernel.run(prompt, session_id=session_id, **kwargs))

    thread = threading.Thread(target=target)
    thread.start()
    return thread, box


# ===================================================================== 命令层


def test_parse_command_aliases_and_args():
    assert parse_command("/stop") == ("stop", "")
    assert parse_command("/cancel") == ("stop", "")
    assert parse_command("停止") == ("stop", "")
    assert parse_command("/status") == ("status", "")
    assert parse_command("状态") == ("status", "")
    assert parse_command("/btw 先别删旧数据") == ("btw", "先别删旧数据")
    assert parse_command("插话 改一下标题") == ("btw", "改一下标题")
    assert parse_command("/help") == ("help", "")
    # 普通聊天和渠道私有命令不归核心命令层
    assert parse_command("你好") is None
    assert parse_command("/new") is None
    assert parse_command("/btw") == ("btw", "")


def test_format_status_running_and_idle():
    text = format_status(
        {
            "running": True,
            "steps": 3,
            "tool_calls": 5,
            "elapsed_s": 12.5,
            "current_tool": "fetch_url",
            "tasks": [{"state": "running", "prompt_preview": "早报", "elapsed_s": 12.5}],
        }
    )
    assert "第 3 步" in text and "fetch_url" in text and "早报" in text
    # 旧字段没有 activity 时按工具名补出可读动作
    assert "网上找资料中…" in text
    assert "没有正在执行" in format_status({"running": False})
    assert "1 个任务排队中" in format_status(
        {"running": False, "tasks": [{"state": "queued", "prompt_preview": "x"}]}
    )
    assert "思考中…" in format_status(
        {"running": True, "steps": 1, "activity": "思考中…", "elapsed_s": 1.0}
    )


def test_session_commands_stop_and_btw_delegate():
    calls: list[tuple[str, str, str]] = []

    class FakeKernel:
        def cancel(self, session_id: str) -> bool:
            calls.append(("cancel", session_id, ""))
            return True

        def turn_status(self, session_id: str) -> dict:
            return {"session_id": session_id, "running": False}

        def inject(self, session_id: str, text: str) -> tuple[bool, str]:
            calls.append(("inject", session_id, text))
            return True, "queued"

    class FakeTasks:
        def cancel_session(self, session_id: str) -> list[str]:
            return ["task_1"]

        def list(self, *, session_id: str | None = None, limit: int = 20):
            return []

    service = SessionCommands(FakeKernel(), FakeTasks())

    assert service.execute_line("/stop", session_id="sess_1").ok is True
    assert ("cancel", "sess_1", "") in calls

    result = service.execute_line("/btw 顺便备份旧数据", session_id="sess_1")
    assert isinstance(result, CommandResult) and result.ok is True
    assert ("inject", "sess_1", "顺便备份旧数据") in calls

    assert service.execute_line("你好", session_id="sess_1") is None


class _ChatTasks:
    """按 chat_id / 活跃状态过滤的 TaskManager 桩。"""

    def __init__(self, tasks):
        self.tasks = list(tasks)
        self.cancelled: list[str] = []

    def list(self, *, session_id=None, active=False, limit=20):
        items = list(self.tasks)
        if session_id:
            items = [item for item in items if item.session_id == session_id]
        if active:
            items = [item for item in items if item.state in {"queued", "running"}]
        return items[:limit]

    def cancel_session(self, session_id: str) -> list[str]:
        self.cancelled.append(session_id)
        return [f"task_{session_id}"]


def _task(state: str, session_id: str, chat_id: str):
    return SimpleNamespace(
        state=state,
        session_id=session_id,
        notify={"chat_id": chat_id},
        as_dict=lambda: {"state": state, "session_id": session_id},
    )


def test_session_commands_resolve_unique_active_session_by_chat_id():
    calls: list[tuple[str, str, str]] = []

    class FakeKernel:
        def cancel(self, session_id: str) -> bool:
            calls.append(("cancel", session_id, ""))
            return True

        def turn_status(self, session_id: str) -> dict:
            return {"session_id": session_id, "running": True, "steps": 1, "elapsed_s": 1.0}

        def inject(self, session_id: str, text: str) -> tuple[bool, str]:
            calls.append(("inject", session_id, text))
            return True, "queued"

    tasks = _ChatTasks(
        [
            _task("running", "sess_a", "oc_1"),
            _task("running", "sess_other", "oc_2"),
            _task("completed", "sess_old", "oc_1"),
        ]
    )
    service = SessionCommands(FakeKernel(), tasks)

    stopped = service.execute_line("/stop", chat_id="oc_1")
    assert stopped is not None and stopped.ok is True
    assert tasks.cancelled == ["sess_a"]
    assert ("cancel", "sess_a", "") in calls

    status = service.execute_line("/status", chat_id="oc_1")
    assert status is not None and status.ok is True
    assert status.data["status"]["session_id"] == "sess_a"

    btw = service.execute_line("/btw 先备份", chat_id="oc_1")
    assert btw is not None and btw.ok is True
    assert ("inject", "sess_a", "先备份") in calls


def test_session_commands_chat_id_ambiguity_and_explicit_session_precedence():
    cancelled: list[str] = []

    class FakeKernel:
        def cancel(self, session_id: str) -> bool:
            cancelled.append(session_id)
            return True

        def turn_status(self, session_id: str) -> dict:
            return {"session_id": session_id, "running": False}

    tasks = _ChatTasks(
        [
            _task("running", "sess_a", "oc_1"),
            _task("queued", "sess_b", "oc_1"),
        ]
    )
    service = SessionCommands(FakeKernel(), tasks)

    ambiguous = service.execute_line("/stop", chat_id="oc_1")
    assert ambiguous is not None and ambiguous.ok is False and ambiguous.status == 409
    assert "2 个进行中的会话" in ambiguous.text
    assert cancelled == [] and tasks.cancelled == []

    # 显式 session_id（话题内/引用原消息）优先，不因同 chat 有多个活跃会话而拒绝
    explicit = service.execute_line("/stop", session_id="sess_b", chat_id="oc_1")
    assert explicit is not None and explicit.ok is True
    assert cancelled == ["sess_b"] and tasks.cancelled == ["sess_b"]

    none = SessionCommands(FakeKernel(), _ChatTasks([])).execute_line(
        "/stop", chat_id="oc_missing"
    )
    assert none is not None and none.status == 409
    assert "当前没有进行中的会话" in none.text


def test_session_commands_reject_btw_without_running_turn():
    class FakeKernel:
        def inject(self, session_id: str, text: str) -> tuple[bool, str]:
            return False, "not_running"

    class QueuedTasks:
        def list(self, *, session_id: str | None = None, active: bool = False, limit: int = 20):
            return [SimpleNamespace(state="queued")]

    service = SessionCommands(FakeKernel())
    result = service.execute_line("/btw 补充", session_id="sess_1")
    assert result is not None
    assert result.ok is False and result.status == 409
    assert "没有正在执行" in result.text
    queued = SessionCommands(FakeKernel(), QueuedTasks()).execute_line(
        "/btw 补充", session_id="sess_1"
    )
    assert queued is not None and "还在排队" in queued.text
    assert service.execute_line("/btw", session_id="sess_1").status == 400
    assert service.execute_line("/btw 补充").status == 409


# ===================================================================== 插话时机


def test_inject_is_seen_after_tool_result(make_kernel):
    gate = threading.Event()

    async def block(ctx, args):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return ToolResult(content="工具完成")

    provider = ScriptedProvider(
        [
            ModelReply(tool_calls=[ToolCall(id="c1", name="block_tool", args={})]),
            "已按补充要求完成",
        ]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="block_tool", description="阻塞", params=_Empty, handler=block, timeout_s=30, safe_readonly=True)
    )

    thread, box = _run_in_thread(kernel, "先做任务", "sess_inject_1")
    assert _wait_for(
        lambda: kernel.turn_status("sess_inject_1").get("current_tool") == "block_tool"
    )
    assert kernel.inject("sess_inject_1", "顺便把旧数据备份一下") == (True, "queued")
    gate.set()
    thread.join(timeout=5)
    assert not thread.is_alive()

    result = box["result"]
    assert result.text == "已按补充要求完成"
    rows = SessionLog(kernel.home / "sessions" / "sess_inject_1").trajectory()
    assert [row["role"] for row in rows] == ["user", "assistant", "tool", "user", "assistant"]
    assert "顺便把旧数据备份一下" in rows[3]["content"]
    # 模型第二次请求确实看到了这条插话
    assert any(
        msg.get("role") == "user" and "顺便把旧数据备份一下" in str(msg.get("content"))
        for msg in provider.calls[1]["messages"]
    )
    assert kernel.turn_status("sess_inject_1")["running"] is False


def test_inject_during_final_answer_continues_turn(make_kernel):
    provider = ScriptedProvider(["初稿", "已调整"])
    kernel = make_kernel(provider=provider)
    injected = {"done": False}

    def on_delta(text: str) -> None:
        if text == "初稿" and not injected["done"]:
            injected["done"] = True
            assert kernel.inject("sess_inject_2", "标题再简短一点") == (True, "queued")

    result = asyncio.run(kernel.run("写个初稿", session_id="sess_inject_2", on_delta=on_delta))
    assert result.text == "已调整"
    rows = SessionLog(kernel.home / "sessions" / "sess_inject_2").trajectory()
    assert [row["role"] for row in rows] == ["user", "assistant", "user", "assistant"]
    assert rows[1]["content"] == "初稿"
    assert "标题再简短一点" in rows[2]["content"]


def test_inject_without_running_turn_is_rejected(make_kernel):
    kernel = make_kernel(["hi"])
    assert kernel.inject("not_running", "补充") == (False, "not_running")
    assert kernel.inject("not_running", "  ") == (False, "empty")
    assert kernel.inject("not_running", "x" * 5000) == (False, "too_long")


def test_cancel_discards_pending_injection(make_kernel):
    gate = threading.Event()

    async def block(ctx, args):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return ToolResult(content="工具完成")

    provider = ScriptedProvider(
        [
            ModelReply(tool_calls=[ToolCall(id="c1", name="block_tool", args={})]),
            "不应继续",
        ]
    )
    kernel = make_kernel(provider=provider)
    kernel.runtime.tools.register(
        Tool(name="block_tool", description="阻塞", params=_Empty, handler=block, timeout_s=30, safe_readonly=True)
    )
    thread, box = _run_in_thread(kernel, "先做任务", "sess_inject_3")
    assert _wait_for(
        lambda: kernel.turn_status("sess_inject_3").get("current_tool") == "block_tool"
    )
    assert kernel.inject("sess_inject_3", "这条会在取消时丢弃")[0] is True
    assert kernel.cancel("sess_inject_3") is True
    gate.set()
    thread.join(timeout=5)
    assert box["result"].stopped_reason == "cancelled"
    rows = SessionLog(kernel.home / "sessions" / "sess_inject_3").trajectory()
    assert not any("这条会在取消时丢弃" in str(row.get("content")) for row in rows)
