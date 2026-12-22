"""v2 B 线：预算预留/硬停/旁路计量 / 成本单价 / context 溢出恢复。"""

from __future__ import annotations

import asyncio

import pytest

from markbot.kernel import efficiency as eff
from markbot.kernel.metrics import aggregate_events, extract_prices, render_summary
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider


def test_reservation_estimate_includes_history_schema_overhead():
    base = eff.estimate_reservation_tokens(request_chars=300, max_output_tokens=100)
    full = eff.estimate_reservation_tokens(
        request_chars=300, history_chars=30_000, tool_schema_chars=15_000,
        fixed_overhead_chars=6_000, max_output_tokens=100,
    )
    assert base == 200
    assert full > base + 10_000


def test_budget_exceeded_semantics():
    assert not eff.budget_exceeded(used_tokens=0, next_estimate_tokens=9999, budget_tokens=100)
    assert eff.budget_exceeded(used_tokens=100, budget_tokens=100)
    assert eff.budget_exceeded(used_tokens=90, next_estimate_tokens=20, budget_tokens=100)
    assert not eff.budget_exceeded(used_tokens=90, next_estimate_tokens=5, budget_tokens=100)
    assert not eff.budget_exceeded(used_tokens=9999, budget_tokens=0)  # 0=不限


def test_turn_budget_hard_stop_graceful(make_kernel):
    # 每步 usage 600 输入+100 输出；预算 1000：第一步后累计 700，
    # 第二步预估（payload 字符/3）会超限 -> 优雅收尾而非再发请求
    usage = {"input_tokens": 600, "output_tokens": 100}
    provider = ScriptedProvider([
        ModelReply(
            tool_calls=[ToolCall(id="c1", name="echo", args={"text": "hi"})],
            usage=usage,
        ),
        ModelReply(text="不该被调用", usage=usage),
    ])
    kernel = make_kernel(provider=provider)
    kernel.loop._cfg.turn_token_budget = 1000
    session_todos = [{"content": "第一步", "status": "completed"},
                     {"content": "第二步", "status": "in_progress"}]
    result = asyncio.run(kernel.run("调用 echo 工具完成任务并汇报结果", archive=False))
    assert result.stopped_reason == "budget"
    assert "预算上限" in result.text and "已完成" in result.text and "未完成" in result.text
    assert len(provider.calls) == 1  # 硬停：没有发出第二步请求
    assert result.total_usage["tokens_input_total"] >= 600
    _ = session_todos


def test_aux_usage_counts_toward_turn_total(make_kernel):
    provider = ScriptedProvider([
        ModelReply(text="好", usage={"input_tokens": 10, "output_tokens": 5}),
    ])
    kernel = make_kernel(provider=provider)
    kernel.loop._record_aux_usage({"input_tokens": 100, "output_tokens": 20})
    # 无回合上下文时 add_turn_usage 无处入账；回合内验证见预算硬停测试。
    # 这里验证回合内旁路计量：压缩/探测走同一入口
    from markbot.kernel.loop import _TURN_USAGE, add_turn_usage

    total = {"tokens_input_total": 0, "tokens_out": 0}
    token = _TURN_USAGE.set(total)
    try:
        kernel.loop._record_aux_usage({"input_tokens": 100, "output_tokens": 20})
        add_turn_usage({"tokens_input_total": 7, "tokens_out": 3})
    finally:
        _TURN_USAGE.reset(token)
    assert total["tokens_input_total"] == 107 and total["tokens_out"] == 23


def test_cost_per_model_and_cache_write():
    events = [
        {"kind": "provider", "model": "m1", "ok": True, "tokens_in": 1000,
         "tokens_out": 500, "tokens_cached": 200, "tokens_cache_write": 300,
         "tokens_input_total": 1500, "latency_ms": 10},
        {"kind": "tool", "tool": "read_file", "ok": True, "latency_ms": 5},
        {"kind": "tool", "tool": "read_file", "ok": False, "latency_ms": 15,
         "error_class": "failed"},
    ]
    prices = {
        "input_per_1k": 1, "output_per_1k": 2, "currency": "USD",
        "models": {"m1": {"input_per_1k": 3, "output_per_1k": 6,
                          "cached_input_per_1k": 0.3, "cache_write_per_1k": 3.75}},
    }
    report = aggregate_events(events, prices=prices)
    summary = report["summary"]
    assert summary["tokens_cache_write"] == 300
    # 未缓存 1000*3/1000 + 缓存读 200*0.3/1000 + 缓存写 300*3.75/1000 + 输出 500*6/1000
    assert summary["cost"]["total"] == pytest.approx(3 + 0.06 + 1.125 + 3)
    assert summary["cost"]["cache_write"] == 1.125
    assert summary["models"]["m1"]["cost"]["total"] == summary["cost"]["total"]
    assert summary["tool_stats"]["read_file"]["success_rate"] == 0.5
    assert summary["tool_stats"]["read_file"]["avg_latency_ms"] == 10.0
    assert "工具成功率/延迟" in render_summary(report)
    # 无单价不编造
    assert aggregate_events(events)["summary"]["cost"] is None
    assert extract_prices(None) is None
    assert extract_prices({"stats": {"cache_write_per_1m": 3750}})["cache_write_per_1k"] == 3.75


def test_context_overflow_compacts_and_retries_once(make_kernel):
    kernel = make_kernel(["初始回复"])
    asyncio.run(kernel.run("开始", archive=False))
    session = kernel.session
    for index in range(8):
        session.append_user(f"历史问题 {index} " + "x" * 1500)
        session.append_assistant(f"历史回答 {index} " + "y" * 1500)
    kernel.loop._compactor.resize(4000)
    kernel.loop._compactor.trigger_chars = 10**9  # 只测溢出触发，不测阈值压缩
    calls = {"n": 0}

    class OverflowOnceProvider(ScriptedProvider):
        async def complete(self, payload, on_delta=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError(
                    "HTTP 400 context_length_exceeded: prompt is too long")
            if calls["n"] == 2:
                return ModelReply(text="历史摘要")  # 压缩摘要调用
            return ModelReply(text="压缩后成功")

    provider = OverflowOnceProvider([])
    kernel.loop._provider = provider
    kernel.loop._compactor.provider = provider
    result = asyncio.run(kernel.run("继续刚才的任务", archive=False))
    assert result.stopped_reason == "completed"
    assert "压缩后成功" in result.text
    assert calls["n"] == 3  # 溢出 -> 摘要 -> 重发，只重试一次
