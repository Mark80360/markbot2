"""子代理结构化结果：结论/证据/改动文件/风险/未完成，及纯文本兼容。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from markbot.api.ui import NullUI
from markbot.extensions import agents
from markbot.extensions.agents import format_subagent_result, parse_subagent_result
from markbot.kernel.registry import SourceSet, StagedExtensionAPI

STRUCTURED = (
    "【结论】\n入口在 src/app.py。\n"
    "【证据】\n- src/app.py:12 定义 main\n- pytest 3 passed\n"
    "【改动文件】\n- src/app.py\n- tests/test_app.py\n"
    "【风险】\n未跑全量测试\n"
    "【未完成】\n无\n"
)
LABELS = ("【结论】", "【证据】", "【改动文件】", "【风险】", "【未完成】")


def test_parse_canonical_structure():
    parsed = parse_subagent_result(STRUCTURED)
    assert parsed["structured"] is True
    assert parsed["conclusion"] == "入口在 src/app.py。"
    assert "src/app.py:12" in parsed["evidence"]
    assert parsed["changed_files"] == ["src/app.py", "tests/test_app.py"]
    assert parsed["risks"] == "未跑全量测试"
    assert parsed["unfinished"] == "无"


def test_parse_heading_variants_and_preamble():
    parsed = parse_subagent_result(
        "先说一句前言。\n"
        "## 结论：已修复\n"
        "**证据**\n日志见 a.log\n"
        "修改文件: src/a.py、src/b.py\n"
        "风险：可能影响旧配置\n"
        "## 未完成\n文档未更新\n"
    )
    assert parsed["structured"] is True
    assert parsed["conclusion"] == "先说一句前言。\n\n已修复"
    assert parsed["evidence"] == "日志见 a.log"
    assert parsed["changed_files"] == ["src/a.py", "src/b.py"]
    assert parsed["risks"] == "可能影响旧配置"
    assert parsed["unfinished"] == "文档未更新"

    english = parse_subagent_result(
        "Conclusion: done\nEvidence: tests pass\nChanged files:\n- a.py\n"
        "Risks: none known\nTODO: docs\n"
    )
    assert english["conclusion"] == "done"
    assert english["changed_files"] == ["a.py"]
    assert english["unfinished"] == "docs"


def test_parse_plain_text_compatibility():
    parsed = parse_subagent_result("旧角色的自由文本。\n结论是这样，但没有段标题结构。")
    assert parsed["structured"] is False
    assert parsed["conclusion"].startswith("旧角色的自由文本。")
    assert parsed["evidence"] == "" and parsed["changed_files"] == []
    assert parsed["risks"] == "" and parsed["unfinished"] == ""

    empty = parse_subagent_result("")
    assert empty["conclusion"] == "" and empty["structured"] is False
    assert parse_subagent_result(None)["conclusion"] == ""


def test_parse_changed_files_forms_and_authoritative_merge():
    parsed = parse_subagent_result(
        "【结论】ok\n【改动文件】\n1. `src/a.py`：新增解析\n- src/b.py - 修复\n",
        changed_files=["src/real.py", "src/a.py"],
    )
    # 运行器上报的实际文件优先，模型自述的补齐并去重
    assert parsed["changed_files"] == ["src/real.py", "src/a.py", "src/b.py"]
    none = parse_subagent_result("【结论】ok\n【改动文件】无\n")
    assert none["changed_files"] == []


def test_format_roundtrip():
    parsed = parse_subagent_result(STRUCTURED)
    assert parse_subagent_result(format_subagent_result(parsed)) == parsed
    plain = parse_subagent_result("只有结论")
    rendered = format_subagent_result(plain)
    for label in LABELS:
        assert label in rendered
    assert parse_subagent_result(rendered)["conclusion"] == "只有结论"


def _spawn_tool(config=None):
    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("test", source=source, ui=NullUI(), config=config or {})
    agents.setup(api)
    api.commit()
    return {tool.name: tool for tool in source.tools}["spawn_agent"]


def _ctx(runner):
    session = SimpleNamespace(
        id="s1", metadata={},
        runtime=SimpleNamespace(
            tools=SimpleNamespace(names=lambda: ["read_file", "write_file"]),
            sub_agents={},
        ),
    )
    return SimpleNamespace(session=session, run_subagent=runner)


def _run(tool, ctx, **kwargs):
    return asyncio.run(tool.handler(ctx, tool.params(**kwargs)))


def test_spawn_agent_returns_structured_result_and_details():
    captured = {}

    async def runner(prompt, *, tools, max_steps, label):
        captured["prompt"] = prompt
        return {"text": STRUCTURED, "steps": 3, "tool_calls": 2,
                "stopped_reason": "completed", "changed_files": ["src/real.py"]}

    result = _run(_spawn_tool(), _ctx(runner), task="找入口", role="explorer")
    assert not result.is_error
    assert "【结论】" in captured["prompt"] and "【未完成】" in captured["prompt"]
    for label in LABELS:
        assert label in result.content
    assert result.details["result"]["conclusion"] == "入口在 src/app.py。"
    assert result.details["changed_files"] == [
        "src/real.py", "src/app.py", "tests/test_app.py"]
    # content 本身可被主代理侧解析回同一结构
    body = result.content.split("\n", 1)[1]
    assert parse_subagent_result(body)["risks"] == "未跑全量测试"


def test_spawn_agent_plain_text_and_error_compatibility():
    async def runner(prompt, *, tools, max_steps, label):
        return {"text": "自由文本结论", "steps": 1, "tool_calls": 0,
                "stopped_reason": "error", "error": "模型超时"}

    result = _run(_spawn_tool(), _ctx(runner), task="x", role="general",
                  tools=["read_file"])
    assert not result.is_error  # 有文本时沿用旧语义
    parsed = result.details["result"]
    assert parsed["structured"] is False
    assert parsed["conclusion"] == "自由文本结论"
    assert parsed["unfinished"] == "子代理错误：模型超时"
    assert "【结论】\n自由文本结论" in result.content


def test_spawn_agent_truncation_preserves_tail_sections():
    long_evidence = "证据行。\n" * 800

    async def runner(prompt, *, tools, max_steps, label):
        return {"text": "【结论】完成\n【证据】\n" + long_evidence
                        + "【改动文件】\n- src/a.py\n【风险】有风险\n【未完成】还差文档\n",
                "steps": 2, "tool_calls": 1, "stopped_reason": "completed"}

    tool = _spawn_tool({"subagents": {"result_max_chars": 1000}})
    result = _run(tool, _ctx(runner), task="x", role="general", tools=["read_file"])
    body = result.content.split("\n", 1)[1]
    assert len(body) <= 1000
    parsed = parse_subagent_result(body)
    assert parsed["changed_files"] == ["src/a.py"]
    assert parsed["risks"] == "有风险" and parsed["unfinished"] == "还差文档"
    assert "已截断" in parsed["evidence"]
