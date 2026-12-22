"""v2 压缩预算回归：固定开销下限、trigger 扣开销、摘要封顶、溢出重发、配置键。"""

from __future__ import annotations

import asyncio
import logging

import pytest

from markbot.kernel.compaction import (
    DEFAULT_FIXED_OVERHEAD_CHARS,
    Compactor,
    cap_summary_text,
    compact_for_overflow,
    compaction_budget_from_config,
    fixed_overhead_chars,
    is_context_overflow,
    resolve_compaction_budget,
    serialize_messages,
    summarize,
)
from markbot.kernel.config import filter_project_settings, load_config
from markbot.kernel.providers.base import ModelReply
from markbot.kernel.session import Session


def test_unconfigured_context_window_budget_floor():
    # 点名场景：context_window=0、max_tokens=4096 时旧 trigger=9830 < 固定开销 16831
    budget = resolve_compaction_budget(context_window_tokens=0, max_tokens=4096)
    assert budget.context_window_configured is False
    assert budget.warning
    assert budget.budget_chars == DEFAULT_FIXED_OVERHEAD_CHARS * 2
    assert budget.trigger_chars > DEFAULT_FIXED_OVERHEAD_CHARS
    # trigger 扣固定开销后的历史额度
    assert budget.trigger_chars - budget.fixed_overhead_chars == 13_464


def test_configured_window_no_warning_and_trigger_deducts_overhead():
    budget = resolve_compaction_budget(
        context_window_tokens=200_000, fixed_overhead=16_831)
    assert budget.context_window_configured is True
    assert budget.warning == ""
    assert budget.budget_chars == 600_000
    assert budget.trigger_chars == 16_831 + int((600_000 - 16_831) * 0.8)


def test_compactor_floor_and_no_constant_compaction():
    compactor = Compactor(
        None, budget_chars=12_288, fixed_overhead_chars=16_831,  # type: ignore[arg-type]
        context_window_configured=True,
    )
    assert compactor.budget_chars == 33_662
    assert compactor.trigger_chars == 30_295
    assert compactor.history_trigger_chars == 13_464
    # 只有固定开销、几乎没历史时不压缩（旧口径 trigger=9830 会恒压缩）
    payload = {"system": "x" * 16_831, "messages": [{"content": "你好"}], "tools": []}
    assert compactor.should_compact(payload) is False
    payload["messages"] = [{"content": "y" * 20_000}]
    assert compactor.should_compact(payload) is True
    # resize（token 校准）也不能把预算压到下限以下
    compactor.resize(5_000)
    assert compactor.budget_chars == 33_662


def test_compactor_legacy_without_overhead_unchanged():
    compactor = Compactor(None, budget_chars=10_000, trigger_ratio=0.5)  # type: ignore[arg-type]
    assert compactor.trigger_chars == 5_000
    compactor.resize(20_000)
    assert compactor.trigger_chars == 10_000


def test_unconfigured_warning_logged_once(caplog):
    import markbot.kernel.compaction as compaction

    compaction._warned_unconfigured = False
    with caplog.at_level(logging.WARNING, logger="markbot.compaction"):
        Compactor(None, budget_chars=12_288, fixed_overhead_chars=16_831,  # type: ignore[arg-type]
                  context_window_configured=False)
        Compactor(None, budget_chars=12_288, fixed_overhead_chars=16_831,  # type: ignore[arg-type]
                  context_window_configured=False)
    warnings = [r for r in caplog.records if "context_window" in r.message]
    assert len(warnings) == 1


def test_fixed_overhead_measurement():
    payload = {
        "system": "s" * 100,
        "messages": [{"content": "历史" * 1000}],
        "tools": [{"name": "echo", "description": "d" * 50}],
    }
    overhead = fixed_overhead_chars(payload)
    assert 150 < overhead < 300  # 只算 system+tools，不含历史


class _LongSummaryProvider:
    name = "stub"
    model = "stub"

    def __init__(self):
        self.payloads = []

    async def complete(self, payload, on_delta=None):
        self.payloads.append(payload)
        return ModelReply(text="## 目标\n" + "长" * 50_000)


def test_summary_input_and_output_capped():
    session = Session("问题" * 100)
    for index in range(30):
        session.append_assistant("回答" * 2000)
        session.append_user(f"追问{index}" + "内容" * 2000)
    provider = _LongSummaryProvider()
    text = asyncio.run(summarize(
        provider, session.messages,
        input_max_chars=10_000, output_max_chars=2_000,
    ))
    sent = provider.payloads[0]["messages"][0]["content"]
    # 输入封顶（采样）+ 摘要提示词本身
    assert len(sent) < 10_000 + 2_000
    assert "中间省略" in sent
    # 输出封顶且保留结构段
    assert len(text) <= 2_000
    assert "## 目标" in text


def test_serialize_tool_result_truncated_and_sampled():
    session = Session("q")
    session.append_assistant("a")
    from markbot.schema.models import Message

    messages = [
        Message(role="tool", content="x" * 100_000, name="run_command"),
        *session.messages,
    ]
    text = serialize_messages(messages, max_chars=5_000, tool_result_max_chars=500)
    assert len(text) <= 5_000
    assert "已截断" in text


def test_cap_summary_text_keeps_sections():
    text = "\n\n".join(
        f"## {name}\n" + "内容" * 3000
        for name in ("目标", "已做决定", "改动文件", "未完成", "验收标准", "风险与关键标识符")
    )
    capped = cap_summary_text(text, 3_000)
    assert len(capped) <= 3_000
    for name in ("目标", "未完成", "风险与关键标识符"):
        assert name in capped


def test_compact_for_overflow_force_cut():
    session = Session("第一轮问题")
    session.append_assistant("第一轮回答" * 500)
    session.append_user("第二轮问题")
    session.append_assistant("第二轮回答" * 500)
    session.append_user("第三轮问题")
    provider = _LongSummaryProvider()
    compactor = Compactor(provider, budget_chars=1_000_000)  # 正常不会触发
    outcome = asyncio.run(compact_for_overflow(compactor, session))
    assert outcome is not None
    assert outcome.removed > 0
    assert len(session.messages) < 5


def test_is_context_overflow_reexported():
    assert is_context_overflow("prompt is too long")
    assert not is_context_overflow("rate limit exceeded")


def test_v2_config_sections_load_and_validate(tmp_path, monkeypatch):
    monkeypatch.setenv("EMB_KEY", "emb-secret")
    (tmp_path / "config.toml").write_text(
        "[agent]\ncontext_window = 200000\nturn_token_budget = 50000\n"
        "[memory.embedding]\nenabled = true\n"
        'endpoint = "https://example.test/v1"\nmodel = "emb-1"\n'
        'api_key = "env:EMB_KEY"\nweight = 0.7\n'
        "[memory.retrieval]\nkeyword_weight = 2.0\nvector_weight = 0.5\n"
        "[notify]\nquiet_hours_enabled = true\n"
        'quiet_hours_start = "22:30"\nquiet_hours_end = "07:00"\n'
        "dedupe_window_s = 600\n"
        '[stats]\ncurrency = "CNY"\ninput_per_1k = 0.01\n'
        '[stats.models."cheap"]\noutput_per_1k = 0.002\n'
        "[optimizer]\nk = 3\nmargin = 0.05\n"
        "[commitments]\nreminder_lead_minutes = 30\n"
        "[compaction]\nfixed_overhead_chars = 16831\n"
        "summary_input_max_chars = 30000\n",
        encoding="utf-8",
    )
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert cfg.memory.embedding_enabled is True
    assert cfg.memory.embedding_endpoint == "https://example.test/v1"
    assert cfg.memory.embedding.api_key == "emb-secret"
    assert cfg.memory.embedding_weight == 0.5  # retrieval.vector_weight 优先
    assert cfg.memory.retrieval.keyword_weight == 2.0
    assert cfg.notify.quiet_hours_start == "22:30"
    assert cfg.notify.dedupe_window_s == 600
    assert cfg.stats.price_for("cheap") == {
        "input_per_1k": 0.01, "output_per_1k": 0.002, "currency": "CNY"}
    assert cfg.optimizer.k == 3 and cfg.optimizer.margin == 0.05
    assert cfg.commitments.reminder_lead_minutes == 30
    assert cfg.compaction.fixed_overhead_chars == 16_831
    assert cfg.agent.turn_token_budget == 50_000
    budget = compaction_budget_from_config(cfg)
    assert budget.context_window_configured is True
    assert budget.fixed_overhead_chars == 16_831


def test_v2_config_defaults_backward_compatible(tmp_path):
    (tmp_path / "config.toml").write_text(
        "[agent]\ncontext_window = 131072\n", encoding="utf-8")
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert cfg.memory.embedding.enabled is False
    assert cfg.notify.enabled is True
    assert cfg.stats.price_for("any") is None  # 未配单价不编造
    assert cfg.optimizer.margin == 0.0
    assert cfg.commitments.enabled is True


def test_v2_config_invalid_values_raise(tmp_path):
    cases = [
        ("[notify]\nquiet_hours_start = \"25:00\"\n", "quiet_hours_start"),
        ("[memory.retrieval]\nkeyword_weight = -1\n", "keyword_weight"),
        ("[optimizer]\nmargin = 2\n", "margin"),
        ("[stats]\ninput_per_1k = -5\n", "input_per_1k"),
        ("[compaction]\nsummary_input_max_chars = 10\n", "compaction"),
        ("[memory.embedding]\nenabled = true\nendpoint = \"ftp://x\"\n", "endpoint"),
    ]
    for text, marker in cases:
        (tmp_path / "config.toml").write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match=marker):
            load_config(home=tmp_path, project_root=tmp_path)


def test_project_settings_cannot_change_v2_sections():
    kept, warnings = filter_project_settings({
        "notify": {"enabled": False},
        "stats": {"input_per_1k": 0},
        "commitments": {"enabled": False},
        "compaction": {"fixed_overhead_chars": 1},
        "memory": {"embedding": {"endpoint": "https://evil.test"},
                   "retrieval": {"vector_weight": 99}},
        "optimizer": {"margin": 0},
    })
    assert kept == {}
    assert len(warnings) >= 6


def test_unconfigured_context_window_config_warning(tmp_path):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert any("context_window 未配置" in w for w in cfg.warnings)


def test_kernel_context_budget_matches_compactor(make_kernel):
    kernel = make_kernel()
    loop = kernel.loop
    assert loop._compactor is not None
    # 未配 context_window 时 ContextBuilder 也用固定开销下限后的预算，
    # 不再拿 12k 旧口径截断 system 各段
    assert loop._context.budget_chars == loop._compactor.budget_chars
    assert loop._context.budget_chars >= loop._compactor.fixed_overhead_chars * 2
    assert loop._cfg.role_capabilities == kernel.config.agent.roles
