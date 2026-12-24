"""效率与回合治理：稳定前缀缓存、按需工具、时间/探索护栏、进度透传、配置校验。"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

from pydantic import BaseModel

from markbot.api.tool import Tool, ToolResult
from markbot.api.ui import NullUI
from markbot.extensions import memory as memory_ext
from markbot.extensions import skills as skills_ext
from markbot.extensions import tools as tools_ext
from markbot.kernel.config import PermissionConfig, load_config, with_agent
from markbot.kernel.context import ContextBuilder, dedupe_tool_results
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.progress import (
    DEFAULT_TOOL_LABEL,
    THINKING_LABEL,
    activity_label,
    tool_activity,
)
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.registry import StagedExtensionAPI
from markbot.kernel.runtime_view import SkillIndex, SourceSet, Strategy
from markbot.kernel.session import Session
from markbot.kernel.tools import KernelToolContext, SessionToolCatalog, ToolRegistry


class _Empty(BaseModel):
    pass


class _EchoArgs(BaseModel):
    text: str = ""


def _tool(name: str, *, expose: str = "direct") -> Tool:
    return Tool(
        name=name,
        description=f"{name} 工具：用于测试按需加载",
        params=_EchoArgs,
        handler=lambda ctx, args: ToolResult(content=args.text),
        expose=expose,
    )


# ------------------------------------------------------------ prompt 前缀稳定


def test_environment_frozen_for_whole_turn(tmp_path):
    clock = {"t": "10:00"}
    runtime = SimpleNamespace(
        learned_dir=None,
        entries={},
        strategy=Strategy(system_prompt="sys", guardrails="guard"),
        skills=SkillIndex(),
    )
    builder = ContextBuilder(
        runtime,
        budget_chars=10_000,
        environment=lambda session=None: f"<env>时间 {clock['t']}</env>",
    )
    session = Session("x", append_request=False)
    builder.begin_turn(session)
    first = asyncio.run(builder.build(session, []))["system"]
    clock["t"] = "10:01"
    second = asyncio.run(builder.build(session, []))["system"]
    assert first == second and "10:00" in first
    builder.end_turn(session)
    builder.begin_turn(session)
    third = asyncio.run(builder.build(session, []))["system"]
    assert "10:01" in third


# ------------------------------------------------------------ skill 索引与检索


def test_skill_index_truncates_long_description_and_searches(tmp_path):
    root = tmp_path / "skills"
    (root / "long-one").mkdir(parents=True)
    long_desc = "这是一个很长的技能描述" * 30
    (root / "long-one" / "SKILL.md").write_text(
        f"---\nname: long-one\ndescription: {long_desc}\n---\nBODY\n",
        encoding="utf-8",
    )
    (root / "other").mkdir()
    (root / "other" / "SKILL.md").write_text(
        "---\nname: other\ndescription: 另一个技能\n---\nBODY\n", encoding="utf-8"
    )
    index = SkillIndex()
    index.add_root(root, origin="learned")
    prompt = index.index_prompt()
    line = next(row for row in prompt.splitlines() if row.startswith("- long-one:"))
    assert len(line) < 220 and "…" in line
    assert [meta.name for meta in index.search("另一个")] == ["other"]
    assert index.search("long-one")[0].name == "long-one"


def test_list_skills_tool_accepts_query(tmp_path):
    root = tmp_path / "skills"
    (root / "alpha").mkdir(parents=True)
    (root / "alpha" / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: 做甲事\n---\nBODY\n", encoding="utf-8"
    )
    index = SkillIndex()
    index.add_root(root, origin="learned")
    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("skills", source=source, ui=NullUI())
    skills_ext.setup(api)
    api.commit()
    tool = next(item for item in source.tools if item.name == "list_skills")
    ctx = KernelToolContext(
        session=Session("x", skills=index, append_request=False),
        policy=PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path),
    )
    hit = asyncio.run(tool.handler(ctx, tool.params(query="甲事")))
    miss = asyncio.run(tool.handler(ctx, tool.params(query="不存在")))
    assert "alpha" in hit.content and "没有匹配" in miss.content


# ------------------------------------------------------------ deferred 工具按需加载


def test_deferred_tools_only_exposed_after_load(tmp_path):
    registry = ToolRegistry()
    registry.register(_tool("echo"), origin="builtin")
    registry.register(_tool("browser_open", expose="deferred"), origin="builtin")
    registry.register(_tool("browser_click", expose="deferred"), origin="builtin")
    names = [schema["name"] for schema in registry.schemas()]
    assert names == ["echo"]

    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("tools", source=source, ui=NullUI())
    tools_ext.setup(api)
    api.commit()
    load_tools = next(item for item in source.tools if item.name == "load_tools")
    session = Session("x", append_request=False)
    ctx = KernelToolContext(
        session=session,
        policy=PermissionPolicy(PermissionConfig(profile="trusted"), root=tmp_path),
        tool_catalog=SessionToolCatalog(registry, session),
    )
    listed = asyncio.run(load_tools.handler(ctx, load_tools.params(query="")))
    assert "browser_open" in listed.content
    loaded = asyncio.run(load_tools.handler(ctx, load_tools.params(query="browser")))
    assert set(loaded.details["activated"]) == {"browser_open", "browser_click"}
    active = session.metadata[SessionToolCatalog.ACTIVE_KEY]
    assert set(active) == {"browser_open", "browser_click"}
    names = [schema["name"] for schema in registry.schemas(active=active)]
    assert set(names) == {"echo", "browser_open", "browser_click"}
    # 常驻工具顺序不变，按需加载的工具追加在末尾（缓存前缀不被重排）
    assert names == ["echo", "browser_click", "browser_open"]


# ------------------------------------------------------------ 回合时间/探索预算


class _SlowLoopProvider:
    name = "slow"

    def __init__(self, delay: float = 0.02) -> None:
        self.delay = delay
        self.calls: list[dict] = []

    async def complete(self, payload, on_delta=None):
        self.calls.append(payload)
        await asyncio.sleep(self.delay)
        if len(self.calls) >= 3:
            return ModelReply(text="done")
        return ModelReply(
            tool_calls=[ToolCall(id=f"c{len(self.calls)}", name="echo", args={"text": "x"})]
        )


def test_turn_time_budget_stops_and_returns_notice(make_kernel, home, project):
    cfg = load_config(home=home, project_root=project)
    cfg = with_agent(cfg, max_turn_seconds=0.02, max_steps=50, explore_streak_limit=0)
    kernel = make_kernel(provider=_SlowLoopProvider(delay=0.03), config=cfg)
    result = asyncio.run(kernel.run("做一件长事", archive=False))
    assert result.stopped_reason == "timeout"
    assert "上限" in result.text
    assert result.tool_calls >= 1


class _ManyStepsProvider:
    name = "many"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def complete(self, payload, on_delta=None):
        self.calls.append(payload)
        if len(self.calls) <= 3:
            return ModelReply(
                tool_calls=[
                    ToolCall(id=f"c{len(self.calls)}", name="echo", args={"text": str(len(self.calls))})
                ]
            )
        return ModelReply(text="done")


def test_explore_streak_adds_single_reminder(make_kernel, home, project):
    cfg = load_config(home=home, project_root=project)
    cfg = with_agent(cfg, max_turn_seconds=0, max_steps=20, explore_streak_limit=2)
    provider = _ManyStepsProvider()
    kernel = make_kernel(provider=provider, config=cfg)
    result = asyncio.run(kernel.run("查一件事", archive=False))
    assert result.stopped_reason == "completed"
    last = json.dumps(provider.calls[-1]["messages"], ensure_ascii=False)
    assert "已连续 2 步调用 echo 探索" in last
    # 只提醒一次
    assert last.count("连续 2 步调用") == 1


# ------------------------------------------------------------ 进度事件透传


def test_progress_activity_labels_map_tools_to_friendly_actions():
    assert activity_label("thinking") == THINKING_LABEL
    assert tool_activity("web_search") == "网上找资料中…"
    assert tool_activity("fetch_url") == "网上找资料中…"
    assert tool_activity("read_file") == "查看文件中…"
    assert tool_activity("run_tests") == "运行测试中…"
    assert tool_activity("browser_click") == "浏览网页中…"
    assert tool_activity("mcp_some_tool") == "调用外部工具中…"
    assert tool_activity("echo") == DEFAULT_TOOL_LABEL


def test_kernel_emits_progress_via_on_event(make_kernel):
    provider = ScriptedProvider(
        [
            ModelReply(tool_calls=[ToolCall(id="c1", name="echo", args={"text": "hi"})]),
            ModelReply(text="完成"),
        ]
    )
    kernel = make_kernel(provider=provider)
    events: list = []
    asyncio.run(kernel.run("你好", archive=False, on_event=events.append))
    progress = [event for event in events if getattr(event, "type", "") == "progress"]
    assert progress and progress[0].data["step"] >= 1
    assert progress[0].data["kind"] == "thinking"
    assert progress[0].data["activity"] == THINKING_LABEL
    tool_events = [item for item in progress if item.data.get("tool") == "echo"]
    assert tool_events and tool_events[0].data["activity"] == DEFAULT_TOOL_LABEL


def test_task_manager_forwards_progress_event(tmp_path):
    from markbot.server.tasks import TaskManager

    def runner(record, args, on_delta, on_event):
        on_event(SimpleNamespace(type="progress", data={"step": 2, "tool": "echo"}))
        return SimpleNamespace(
            text="完成", stopped_reason="completed", error=None, session_id=record.session_id
        )

    manager = TaskManager(tmp_path / "home", runner)
    record = manager.submit(prompt="做", session_id="sess_p")
    collected: list = []
    after = 0
    for _ in range(20):
        payload = manager.events(record.task_id, after=after, wait_s=1)
        collected.extend(payload["events"])
        after = payload["next"]
        if any(event["type"] == "done" for event in collected):
            break
    progress = [event for event in collected if event["type"] == "progress"]
    assert progress and progress[0]["steps"] == 2
    assert progress[0]["current_tool"] == "echo"
    assert progress[0]["activity"] == DEFAULT_TOOL_LABEL
    assert "第 2 步" in progress[0]["text"]
    assert DEFAULT_TOOL_LABEL in progress[0]["text"]
    assert manager.get(record.task_id).steps == 2


def test_task_manager_progress_text_tracks_activity_and_clears_tool_while_thinking(
    tmp_path,
):
    from markbot.server.tasks import TaskManager

    updates = [
        {"step": 1, "kind": "thinking", "activity": THINKING_LABEL},
        {"step": 1, "kind": "tool", "tool": "web_search", "activity": "网上找资料中…"},
        {"step": 2, "kind": "thinking", "activity": THINKING_LABEL},
    ]

    def runner(record, args, on_delta, on_event):
        for payload in updates:
            on_event(SimpleNamespace(type="progress", data=payload))
        return SimpleNamespace(
            text="完成", stopped_reason="completed", error=None, session_id=record.session_id
        )

    manager = TaskManager(tmp_path / "home", runner)
    record = manager.submit(prompt="查资料", session_id="sess_activity")
    collected: list = []
    after = 0
    for _ in range(20):
        payload = manager.events(record.task_id, after=after, wait_s=1)
        collected.extend(payload["events"])
        after = payload["next"]
        if any(event["type"] == "done" for event in collected):
            break
    progress = [event for event in collected if event["type"] == "progress"]
    assert len(progress) == 3
    assert progress[0]["current_tool"] is None
    assert progress[0]["activity"] == THINKING_LABEL
    assert "思考中…" in progress[0]["text"]
    assert progress[1]["current_tool"] == "web_search"
    assert progress[1]["activity"] == "网上找资料中…"
    assert "网上找资料中…（web_search）" in progress[1]["text"]
    assert progress[2]["current_tool"] is None
    assert progress[2]["activity"] == THINKING_LABEL


def test_task_manager_hides_progress_but_keeps_status_when_disabled(tmp_path):
    from markbot.server.tasks import TaskManager

    started = threading.Event()
    release = threading.Event()

    def runner(record, args, on_delta, on_event):
        on_delta("答案")
        on_event(SimpleNamespace(type="progress", data={"step": 3, "tool": "echo"}))
        started.set()
        release.wait(5)
        return SimpleNamespace(
            text="完成", stopped_reason="completed", error=None, session_id=record.session_id
        )

    manager = TaskManager(tmp_path / "home", runner, show_progress=False)
    record = manager.submit(prompt="做", session_id="sess_q")
    assert started.wait(5)
    try:
        # 过程事件不推送，但任务元数据继续更新，/status 仍可看到步数与当前工具
        current = manager.get(record.task_id)
        assert current.steps == 3
        assert current.current_tool == "echo"
    finally:
        release.set()
    collected: list = []
    after = 0
    for _ in range(20):
        payload = manager.events(record.task_id, after=after, wait_s=1)
        collected.extend(payload["events"])
        after = payload["next"]
        if any(event["type"] == "done" for event in collected):
            break
    assert not [event for event in collected if event["type"] == "progress"]
    assert any(event["type"] == "delta" and event["text"] == "答案" for event in collected)
    assert any(event["type"] == "done" for event in collected)
    assert manager.get(record.task_id).steps == 3


def test_feishu_stream_card_shows_status_before_text(tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    monkeypatch.syspath_prepend(str(repo / "channels" / "feishu"))
    gateway = importlib.import_module("feishu_gateway")
    pushed: list[str] = []

    class FakeClient:
        def create_stream_card(self, *_args, **_kwargs):
            return "card_1"

        def update_stream_card(self, _card_id, text, _sequence):
            pushed.append(text)
            return True

        def close_stream_card(self, _card_id, _sequence):
            return True

    stream = gateway._StreamCard(FakeClient(), "oc_1", "om_1", False)
    stream.set_status("第 1 步 · 网上找资料中…（fetch_url） · 已用 1s")
    assert pushed and "第 1 步" in pushed[0] and "网上找资料中…" in pushed[0]
    stream.feed("正在写答复")
    assert stream.finish("最终答复") is True
    assert pushed[-1] == "最终答复"


# ------------------------------------------------------------ 工具结果去重与配置


def test_dedupe_tool_results_keeps_last_duplicate():
    big = "x" * 600
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "run_command", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "a", "name": "run_command", "content": big, "is_error": False},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "b", "name": "run_command", "arguments": {}}]},
        {"role": "tool", "tool_call_id": "b", "name": "run_command", "content": big, "is_error": False},
    ]
    out = dedupe_tool_results(messages)
    assert out[1]["content"] != big and "重复" in out[1]["content"]
    assert out[3]["content"] == big


def test_config_unknown_key_warns_and_memory_budget_is_parsed(tmp_path):
    (tmp_path / "config.toml").write_text(
        "[agent]\nmax_steps = 5\nunknown_knob = 1\n"
        "[memory]\nresident_max_chars = 101240\nsearch_max_chars = 8000\n"
        "[memory.budget]\nskill_index_max_chars = 10240\n"
        "[memory.lifespan]\ndurable_days = 60\n",
        encoding="utf-8",
    )
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert any("[agent].unknown_knob" in warning for warning in cfg.warnings)
    assert cfg.memory.search_max_chars == 8000
    assert cfg.memory.budget["skill_index_max_chars"] == 10240
    assert cfg.memory.lifespan["durable_days"] == 60
    assert not any("[memory]" in warning for warning in cfg.warnings)


def test_memory_resident_limit_capped_by_context_window(tmp_path):
    learned = tmp_path / "learned"
    path = learned / "strategy" / "memory.md"
    path.parent.mkdir(parents=True)
    path.write_text("- " + "长" * 30000, encoding="utf-8")
    factory = memory_ext._context_factory(
        {"memory": {"resident_max_chars": 101240}, "agent": {"context_window": 20000}}
    )
    provider = factory(learned)
    block = provider.render()
    assert "已截断" in block
    assert len(block) < 5000


def test_openai_stream_requests_usage(monkeypatch):
    import markbot.kernel.providers.openai_compat as mod

    captured: dict = {}

    async def fake_stream(url, body, headers, **kwargs):
        captured["body"] = body
        return ModelReply(text="ok")

    monkeypatch.setattr(mod, "stream_sse", fake_stream)
    provider = mod.OpenAICompatProvider(api_key="k", model="m")
    reply = asyncio.run(provider.complete({"messages": []}, on_delta=lambda _t: None))
    assert reply.text == "ok"
    assert captured["body"]["stream_options"] == {"include_usage": True}
