"""结构化压缩：六段摘要的解析/渲染往返、标识符保真、旧摘要兼容与畸形降级。"""

from __future__ import annotations

import asyncio
from typing import Any

from markbot.kernel.compaction import (
    SUMMARIZATION_PROMPT,
    Compactor,
    StructuredSummary,
    extract_identifiers,
    fallback_summary,
    parse_structured_summary,
    render_structured_summary,
    summarize,
)
from markbot.kernel.providers.base import ModelReply
from markbot.kernel.session import COMPACTION_PREFIX, Session
from markbot.schema.models import Message, ToolCallRecord

HEADINGS = ["目标", "已做决定", "改动文件", "未完成", "验收标准", "风险与关键标识符"]


def _full_summary() -> StructuredSummary:
    return StructuredSummary(
        goal="给压缩摘要加结构化段落",
        decisions="- 不改 loop.py 签名\n- 解析容错，旧摘要不丢",
        changed_files="- src/markbot/kernel/compaction.py\n- tests/test_enhance_compaction.py",
        pending="- 跑全量测试",
        acceptance="- pytest 与 ruff 全绿",
        risks_and_identifiers="- 基线 98171f8，分支 feat/intelligence-efficiency",
    )


# ============================================================ 往返与规范渲染


def test_structured_summary_round_trip():
    summary = _full_summary()
    rendered = summary.render()
    for heading in HEADINGS:
        assert f"## {heading}" in rendered
    assert parse_structured_summary(rendered) == summary
    # 渲染幂等：再解析再渲染不变
    assert render_structured_summary(rendered) == rendered


def test_render_empty_sections_as_none_and_parse_back():
    summary = StructuredSummary(goal="只有目标")
    rendered = summary.render()
    assert rendered.count("(无)") == 5
    assert parse_structured_summary(rendered) == summary


def test_round_trip_with_extra_text():
    summary = _full_summary()
    summary.extra = "段外补充说明，原文保留。"
    assert parse_structured_summary(summary.render()) == summary
    summary.extra = "## 约束与偏好\n- 中文沟通"
    assert parse_structured_summary(summary.render()) == summary


def test_prompt_requires_six_sections_and_verbatim_identifiers():
    for heading in HEADINGS:
        assert f"## {heading}" in SUMMARIZATION_PROMPT
    assert "逐字保留" in SUMMARIZATION_PROMPT
    for kind in ("文件路径", "commit", "ID", "URL", "命令", "错误码"):
        assert kind in SUMMARIZATION_PROMPT


# ============================================================ 容错解析


def test_parse_tolerates_missing_out_of_order_and_extra_text():
    text = """模型多写的前言，不要丢。
## 风险与关键标识符
- 错误码 ERR_5001
## 目标：修复压缩
细节一行
## 未完成
- 写测试
## 附录
未知段内容也要留
"""
    parsed = parse_structured_summary(text)
    assert parsed.structured
    assert parsed.goal == "修复压缩\n细节一行"
    assert parsed.pending == "- 写测试"
    assert parsed.risks_and_identifiers == "- 错误码 ERR_5001"
    assert parsed.decisions == "" and parsed.changed_files == ""
    assert "模型多写的前言" in parsed.extra
    assert "## 附录\n未知段内容也要留" in parsed.extra
    # 规范化渲染后内容全在，且往返稳定
    rendered = parsed.render()
    for fragment in ("修复压缩", "ERR_5001", "未知段内容也要留", "模型多写的前言"):
        assert fragment in rendered
    assert parse_structured_summary(rendered) == parsed


def test_parse_heading_variants_and_duplicate_sections():
    text = """**Goal**: ship it
1. 已做决定
- 决定一
## 已做决定
- 决定二
Changed files:
- src/a.py
验收标准：ruff 全绿
"""
    parsed = parse_structured_summary(text)
    assert parsed.goal == "ship it"
    assert parsed.decisions == "- 决定一\n\n- 决定二"  # 重复段拼接不覆盖
    assert parsed.changed_files == "- src/a.py"
    assert parsed.acceptance == "ruff 全绿"


def test_parse_strips_compaction_marker_wrapper():
    inner = _full_summary().render()
    wrapped = f"{COMPACTION_PREFIX}{inner}\n</summary>"
    assert parse_structured_summary(wrapped) == _full_summary()


# ============================================================ 旧摘要兼容


def test_old_free_text_summary_kept_verbatim_as_goal():
    old = "用户之前问了酒店，助手推荐了沙田的几家，尚未预订。路径 src/x.py 不要改。"
    parsed = parse_structured_summary(old)
    assert not parsed.structured
    assert parsed.goal == old
    assert old in parsed.render()
    assert parse_structured_summary(parsed.render()).goal == old


def test_old_structured_summary_migrates_without_loss():
    old = """## 目标
继续修 MarkBot2

## 约束与偏好
- 中文沟通
- 不要重复造轮子

## 进展
### 已完成
- [x] 批次 0-3

### 进行中
- [ ] 结构化压缩

## 关键决策
- **[保持签名兼容]**：协调者最后整合

## 下一步
1. 跑 `pytest -q tests/test_compaction.py`

## 关键上下文
- 基线 98171f8，https://github.com/Mark80360/markbot2
"""
    parsed = parse_structured_summary(old)
    assert parsed.goal == "继续修 MarkBot2"
    assert "保持签名兼容" in parsed.decisions
    assert "pytest -q tests/test_compaction.py" in parsed.pending
    assert "98171f8" in parsed.risks_and_identifiers
    rendered = parsed.render()
    # 旧段（约束与偏好/进展）原样保留在 extra，不丢
    for fragment in ("中文沟通", "不要重复造轮子", "批次 0-3", "结构化压缩"):
        assert fragment in rendered
    assert parse_structured_summary(rendered) == parsed


# ============================================================ 标识符保真


def test_extract_identifiers_verbatim():
    text = (
        "在 feat/intelligence-efficiency 上改 src/markbot/kernel/compaction.py，"
        "基线 98171f8，见 https://github.com/Mark80360/markbot2，"
        "会话 sess_OLD42，错误 HTTP 429 与 ERR_5001，"
        "命令 `ruff check src tests`，MARKBOT_HOME=/tmp/mb2-home。"
        "普通斜杠词 and/or 与日期 2026/12/20 不算标识符。"
    )
    identifiers = extract_identifiers(text)
    for expected in (
        "feat/intelligence-efficiency",
        "src/markbot/kernel/compaction.py",
        "98171f8",
        "https://github.com/Mark80360/markbot2",
        "sess_OLD42",
        "HTTP 429",
        "ERR_5001",
        "ruff check src tests",
        "/tmp/mb2-home",
    ):
        assert expected in identifiers
    assert "and/or" not in identifiers
    assert "2026/12/20" not in identifiers
    assert len(identifiers) == len(set(identifiers))


class _Provider:
    name = "test"

    def __init__(self, text: str) -> None:
        self.text = text
        self.payload: dict[str, Any] | None = None

    async def complete(self, payload: dict[str, Any]) -> ModelReply:
        self.payload = payload
        return ModelReply(text=self.text)


def _source_messages() -> list[Message]:
    return [
        Message(
            role="user",
            content=(
                "改 src/markbot/kernel/compaction.py，基线 98171f8，"
                "分支 feat/intelligence-efficiency，见 "
                "https://github.com/Mark80360/markbot2"
            ),
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCallRecord(
                    id="c1",
                    name="exec",
                    arguments={"command": "pytest -q tests/test_compaction.py"},
                )
            ],
        ),
        Message(role="tool", content="失败：ERR_5001，会话 sess_OLD42", name="exec"),
    ]


def test_summarize_appends_identifiers_model_omitted():
    provider = _Provider("## 目标\n结构化压缩\n\n## 未完成\n- 写测试")
    result = asyncio.run(summarize(provider, _source_messages()))
    parsed = parse_structured_summary(result)
    assert parsed.goal == "结构化压缩"
    for identifier in (
        "src/markbot/kernel/compaction.py",
        "98171f8",
        "feat/intelligence-efficiency",
        "https://github.com/Mark80360/markbot2",
        "ERR_5001",
        "sess_OLD42",
    ):
        assert identifier in parsed.risks_and_identifiers
    # 提示词确实要求六段结构
    assert provider.payload is not None
    assert "## 风险与关键标识符" in provider.payload["messages"][0]["content"]


def test_summarize_does_not_duplicate_identifiers_already_present():
    provider = _Provider(
        "## 目标\n结构化压缩\n\n## 风险与关键标识符\n- 基线 98171f8"
    )
    result = asyncio.run(summarize(provider, _source_messages()))
    assert result.count("98171f8") == 1


def test_summarize_malformed_model_output_degrades_without_loss():
    raw = "我觉得之前聊的是压缩这件事，细节在 src/markbot/kernel/compaction.py 里，就这样。"
    provider = _Provider(raw)
    result = asyncio.run(summarize(provider, _source_messages()))
    parsed = parse_structured_summary(result)
    assert parsed.goal == raw  # 原文整体保留
    assert "98171f8" in parsed.risks_and_identifiers  # 标识符仍补回


def test_fallback_summary_is_structured_and_keeps_identifiers():
    result = fallback_summary(_source_messages())
    parsed = parse_structured_summary(result)
    assert "改 src/markbot/kernel/compaction.py" in parsed.goal
    assert "模型摘要不可用" in parsed.extra
    assert "98171f8" in parsed.risks_and_identifiers
    assert "ERR_5001" in parsed.risks_and_identifiers
    for heading in HEADINGS:
        assert f"## {heading}" in result


# ============================================================ Compactor 集成


def test_compact_merges_request_and_todos_into_sections():
    session = Session("占位", append_request=False)
    marker = Message(role="user", content=f"{COMPACTION_PREFIX}旧摘要\n</summary>")
    messages = [marker, Message(role="user", content="查一下香港沙田的酒店，基线 98171f8")]
    for index in range(8):
        messages.append(
            Message(
                role="assistant",
                content="",
                tool_calls=[ToolCallRecord(id=f"c{index}", name="fetch", arguments={})],
            )
        )
        messages.append(
            Message(role="tool", content="x" * 6000, tool_call_id=f"c{index}", name="fetch")
        )
    session.messages = messages
    session.todos = [{"status": "pending", "content": "订酒店"}]

    provider = _Provider("## 目标\n查酒店\n\n## 未完成\n- 比价")
    outcome = asyncio.run(Compactor(provider, budget_chars=60_000).compact(session))
    assert outcome is not None

    content = session.messages[0].content
    assert content.startswith(COMPACTION_PREFIX)
    parsed = parse_structured_summary(content)
    assert "当前请求原文" in parsed.goal
    assert "查一下香港沙田的酒店" in parsed.goal
    assert "98171f8" in parsed.risks_and_identifiers
    assert "任务清单" in parsed.pending
    assert "订酒店" in parsed.pending
    assert "比价" in parsed.pending
    # 锚点里只有规范六段标题（无旧的 ## 当前请求原文 / ## 任务清单 段）
    assert "## 当前请求原文" not in content
    assert "## 任务清单" not in content
