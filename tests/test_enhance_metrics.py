"""度量仪表扩展：stats 聚合（成功率/步数/token/延迟/重试/停滞/缓存/路由/成本）。"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

from markbot.kernel.metrics import (
    Metrics,
    aggregate_events,
    extract_prices,
    quantile,
    render_summary,
    summarize,
)

DAY = "2026-12-20T10:00:00+08:00"


def _sample_events() -> list[dict]:
    return [
        {"ts": DAY, "kind": "turn", "stopped_reason": "completed", "steps": 4,
         "tool_calls": 3, "duration_ms": 1000, "tokens_in": 999, "tokens_out": 999},
        {"ts": DAY, "kind": "turn", "stopped_reason": "completed", "steps": 6,
         "duration_ms": 3000},
        {"ts": DAY, "kind": "turn", "stopped_reason": "error", "steps": 2,
         "duration_ms": 2000},
        {"ts": DAY, "kind": "turn", "stopped_reason": "cancelled", "duration_ms": 500},
        {"ts": DAY, "kind": "tool", "tool": "read_file", "ok": True, "latency_ms": 100},
        {"ts": DAY, "kind": "tool", "tool": "read_file", "ok": True, "latency_ms": 300},
        {"ts": DAY, "kind": "tool", "tool": "write_file", "ok": False,
         "latency_ms": 200, "error_class": "timeout"},
        {"ts": DAY, "kind": "tool", "tool": "grep_search", "ok": True, "latency_ms": 400},
        {"ts": DAY, "kind": "provider", "model": "m1", "ok": True, "latency_ms": 1000,
         "tokens_in": 800, "tokens_input_total": 1000, "tokens_cached": 200,
         "tokens_out": 200, "retries": 1},
        {"ts": DAY, "kind": "provider", "model": "m2", "ok": False, "latency_ms": 3000,
         "tokens_in": 500, "tokens_input_total": 500, "tokens_cached": 0,
         "tokens_out": 100, "error_class": "http_500"},
        {"ts": DAY, "kind": "routing", "route": "fast", "reason": "simple"},
        {"ts": DAY, "kind": "routing", "route": "fast"},
        {"ts": DAY, "kind": "routing", "tier": "strong"},
        {"ts": DAY, "kind": "cache_hit", "cache": "prompt_cache"},
        {"ts": DAY, "kind": "cache_hit", "cache": "tool_cache", "hit": True},
        {"ts": DAY, "kind": "cache_hit", "cache": "prompt_cache", "hit": False},
        {"ts": DAY, "kind": "cache_miss", "cache": "tool_cache"},
        {"ts": DAY, "kind": "stagnation", "reason": "repeat_tool"},
        {"ts": DAY, "kind": "stagnation", "detector": "no_progress"},
        {"ts": DAY, "kind": "retry", "source": "provider"},
    ]


def test_quantile_p50_p95_linear_interpolation():
    assert quantile([], 0.5) == 0.0
    assert quantile([42], 0.95) == 42
    assert quantile([100, 200, 300, 400], 0.5) == 250
    assert quantile([100, 200, 300, 400], 0.95) == 385
    assert quantile([400, 100, 300, 200], 0.0) == 100
    assert quantile([400, 100, 300, 200], 1.0) == 400


def test_aggregate_events_full_dashboard():
    report = aggregate_events(_sample_events())
    s = report["summary"]
    assert s["turns"] == 4 and s["completed"] == 2
    assert s["failed"] == 1 and s["cancelled"] == 1
    assert s["success_rate"] == 0.5
    assert s["success_rate_excluding_cancelled"] == round(2 / 3, 4)
    assert s["avg_steps"] == 4.0 and s["steps_reported"] == 3
    assert s["tool_calls"] == 4 and s["tool_failure_rate"] == 0.25
    assert s["avg_tool_calls_per_turn"] == 1.0
    assert s["provider_calls"] == 2 and s["provider_failure_rate"] == 0.5
    # token 以 provider 为准，不与 turn 用量重复相加
    assert s["tokens_source"] == "provider"
    assert s["tokens_in"] == 1300 and s["tokens_input_total"] == 1500
    assert s["tokens_out"] == 300 and s["tokens_total"] == 1800
    assert s["tokens_per_turn"] == 450.0
    assert s["tokens_in_per_turn"] == 375.0 and s["tokens_out_per_turn"] == 75.0
    assert s["prompt_cache_hit_ratio"] == round(200 / 1500, 4)
    assert s["latency"]["turn"]["p50_ms"] == 1500
    assert s["latency"]["turn"]["p95_ms"] == 2850
    assert s["latency"]["tool"]["p50_ms"] == 250
    assert s["latency"]["tool"]["p95_ms"] == 385
    assert s["latency"]["provider"]["p50_ms"] == 2000
    assert s["latency"]["provider"]["p95_ms"] == 2900
    assert s["retries"] == 2 and s["retry_sources"] == {"provider": 2}
    assert s["stagnation"] == 2
    assert s["stagnation_reasons"] == {"repeat_tool": 1, "no_progress": 1}
    assert s["cache_hits"] == 2 and s["cache_misses"] == 2
    assert s["cache_hit_rate"] == 0.5
    assert s["routing_total"] == 3
    assert s["routing"] == {"fast": 2, "strong": 1}
    assert s["routing_shares"] == {"fast": round(2 / 3, 4), "strong": round(1 / 3, 4)}
    assert s["cost"] is None  # 无单价配置不编造成本
    day = report["days"]["2026-12-20"]
    assert day["success_rate"] == 0.5 and day["avg_steps"] == 4.0
    text = render_summary(report)
    assert "成功率 50.0%" in text and "路由分布: fast 2" in text
    assert "估算成本" not in text


def test_aggregate_empty_and_missing_new_event_types():
    empty = aggregate_events([])
    s = empty["summary"]
    assert s["turns"] == 0 and s["success_rate"] == 0.0 and s["avg_steps"] == 0.0
    assert s["tokens_total"] == 0 and s["tokens_per_turn"] == 0.0
    assert s["latency"]["turn"] == {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0,
                                    "p95_ms": 0.0, "max_ms": 0.0}
    assert s["routing"] == {} and s["cache_hit_rate"] == 0.0 and s["cost"] is None
    assert "没有事件记录" in render_summary(empty)

    # 协调者尚未接线 routing/cache_hit/stagnation 时容错为 0
    legacy = aggregate_events([
        {"ts": DAY, "kind": "turn", "stopped_reason": "completed", "steps": 1},
        {"ts": DAY, "kind": "tool", "tool": "echo", "ok": True},
    ])["summary"]
    assert legacy["routing_total"] == 0 and legacy["cache_hits"] == 0
    assert legacy["stagnation"] == 0 and legacy["retries"] == 0


def test_token_fallback_to_turn_and_malformed_fields():
    s = aggregate_events([
        {"ts": DAY, "kind": "turn", "stopped_reason": "completed",
         "tokens_in": 100, "tokens_out": 50, "steps": "bad", "duration_ms": None},
        {"ts": DAY, "kind": "provider", "model": "m", "ok": True,
         "tokens_in": "oops", "tokens_out": None, "latency_ms": "12"},
        "not-a-dict",
    ])["summary"]
    assert s["tokens_source"] == "turn"
    assert s["tokens_total"] == 150 and s["tokens_per_turn"] == 150.0
    assert s["avg_steps"] == 0.0  # 坏 steps 不计入平均
    assert s["latency"]["provider"]["p50_ms"] == 12.0


def test_retry_and_stagnation_field_conventions():
    s = aggregate_events([
        {"ts": DAY, "kind": "turn", "stopped_reason": "completed",
         "stagnation_count": 3, "attempts": 3},
        {"ts": DAY, "kind": "tool", "tool": "x", "ok": True, "retry_count": 2},
    ])["summary"]
    assert s["stagnation"] == 3 and s["stagnation_reasons"] == {"turn": 3}
    assert s["retries"] == 4  # attempts-1=2 加 retry_count=2

    # 路由决策事件字段：routing_role=None 走主模型；停滞 reasons 列表逐个计类别
    s = aggregate_events([
        {"ts": DAY, "kind": "routing", "routing_role": None,
         "routing_category": "complex", "routing_reason": "complex->primary_high"},
        {"ts": DAY, "kind": "routing", "routing_role": "fast",
         "routing_category": "simple"},
        {"ts": DAY, "kind": "stagnation", "level": "warn",
         "reasons": ["repeat", "no_progress"]},
    ])["summary"]
    assert s["routing"] == {"primary": 1, "fast": 1}
    assert s["routing_categories"] == {"complex": 1, "simple": 1}
    assert s["stagnation"] == 1
    assert s["stagnation_reasons"] == {"repeat": 1, "no_progress": 1}


def test_cost_only_with_configured_prices():
    prices = {"input_per_1k": 0.01, "output_per_1k": 0.03,
              "cached_input_per_1k": 0.002, "currency": "CNY"}
    cost = aggregate_events(_sample_events(), prices=prices)["summary"]["cost"]
    # 未缓存输入 1300、缓存 200、输出 300
    assert cost["input"] == 0.0134 and cost["output"] == 0.009
    assert cost["total"] == 0.0224 and cost["currency"] == "CNY"
    assert cost["partial"] is False
    assert "估算成本: 0.0224 CNY" in render_summary(
        aggregate_events(_sample_events(), prices=prices))

    partial = aggregate_events(_sample_events(),
                               prices={"output_per_1m": 30})["summary"]["cost"]
    assert partial["partial"] is True and partial["total"] == 0.009


def test_extract_prices_tolerant_sources():
    assert extract_prices(None) is None
    assert extract_prices({}) is None
    assert extract_prices({"stats": {"currency": "CNY"}}) is None
    assert extract_prices({"stats": {"input_per_1m": 10, "currency": "USD"}}) == {
        "input_per_1k": 0.01, "currency": "USD"}
    cfg = SimpleNamespace(raw={"stats": {"output_price_per_1k": 0.02}})
    assert extract_prices(cfg) == {"output_per_1k": 0.02}
    cfg = SimpleNamespace(stats=SimpleNamespace(input_per_1k=0.01, currency="CNY"))
    assert extract_prices(cfg) == {"input_per_1k": 0.01, "currency": "CNY"}
    assert extract_prices({"input_per_1k": -1}) is None


def test_summarize_reads_event_files(tmp_path):
    path = tmp_path / "logs" / "events" / "2026-12-20.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(e) for e in _sample_events()) + "\n坏行\n",
                    encoding="utf-8")
    report = summarize(tmp_path, days=1, today=date(2026, 12, 20))
    assert report["summary"]["success_rate"] == 0.5
    assert summarize(tmp_path / "empty", days=1)["summary"]["turns"] == 0


def test_cmd_stats_json_and_configured_prices(tmp_path, monkeypatch, capsys):
    from markbot.cli.main import cmd_stats

    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    today = date.today().isoformat()
    path = tmp_path / "logs" / "events" / f"{today}.jsonl"
    path.parent.mkdir(parents=True)
    events = [dict(e, ts=f"{today}T10:00:00+08:00") for e in _sample_events()]
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

    assert cmd_stats(["--days", "1", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["routing"] == {"fast": 2, "strong": 1}
    assert report["summary"]["cost"] is None

    (tmp_path / "config.toml").write_text(
        '[stats]\ninput_per_1k = 0.01\noutput_per_1k = 0.03\ncurrency = "CNY"\n',
        encoding="utf-8")
    assert cmd_stats(["--days", "1"]) == 0
    assert "估算成本" in capsys.readouterr().out


def test_metrics_observe_new_event_types():
    metrics = Metrics()
    for event in _sample_events():
        metrics.observe(event)
    snap = metrics.snapshot()
    assert snap["routing"] == {"fast": 2, "strong": 1}
    assert snap["cache_hit_rate"] == 0.5
    assert snap["stagnation_total"] == 2 and snap["retries"] == 2
    assert snap["tool_p95_ms"] == 385 and snap["provider_p50_ms"] == 2000
    text = metrics.prometheus()
    assert 'markbot_routing_total{route="fast"} 2' in text
    assert "markbot_retries_total 2" in text
