"""模型分级路由（kernel.routing + [agent.routing] 配置）。

覆盖：简单问答走 fast、编码/审查走 coder、长/复杂走主模型高档、无角色配置
行为不变、disabled 不变、阈值可调、配置类型/取值错误报错、项目配置不能改
routing、apply_decision 不改共享 provider。
"""

from __future__ import annotations

import pytest

from markbot.kernel.config import RoutingConfig, filter_project_settings, load_config
from markbot.kernel.routing import (
    apply_decision,
    assess_complexity,
    route,
    route_for_config,
)

ROLES = ("fast", "coder", "vision")
SIMPLE = "什么是光合作用？"
CODING = "用 Python 写一个函数实现快速排序，并写单元测试"
REVIEW = "审查这段代码有没有安全漏洞"
LONG = "请详细分析这个行业的发展趋势。" + "背景材料。" * 900  # >4000 字


def test_simple_qa_routes_to_fast_with_low_effort():
    decision = route(SIMPLE, available_roles=ROLES)
    assert decision.role == "fast"
    assert decision.category == "simple_qa"
    assert decision.reasoning_effort == "low"
    assert decision.thinking == "off"
    assert decision.score <= RoutingConfig().simple_max_score


def test_simple_qa_english_and_translation():
    assert route("What is photosynthesis?", available_roles=ROLES).role == "fast"
    assert route("翻译：hello world", available_roles=ROLES).role == "fast"
    # 弱编码信号单个出现不算编码任务
    assert route("什么是 Python？", available_roles=ROLES).role == "fast"


def test_coding_and_review_route_to_coder():
    for prompt, category in ((CODING, "coding"), (REVIEW, "review")):
        decision = route(prompt, available_roles=ROLES)
        assert decision.role == "coder", prompt
        assert decision.category == category
        # 中等复杂度不覆盖用户已配置的推理档位
        assert decision.reasoning_effort is None
        assert decision.thinking is None


def test_coding_with_code_block_and_file_ref():
    prompt = "这个函数为什么报错？\n```python\ndef f():\n    return 1/0\n```"
    assert route(prompt, available_roles=ROLES).role == "coder"
    assert assess_complexity("看看 src/app.py 里的函数").category == "coding"


def test_long_complex_task_uses_primary_with_high_effort():
    decision = route(LONG, available_roles=ROLES)
    assert decision.role is None
    assert decision.category == "long_task"
    assert decision.score >= RoutingConfig().complex_min_score
    assert decision.reasoning_effort == "high"
    assert decision.thinking == "adaptive"


def test_multi_step_long_task_is_complex():
    prompt = "第一步梳理现状，第二步制定迁移计划，第三步部署上线。" + "细节说明。" * 300
    decision = route(prompt, available_roles=ROLES)
    assert decision.category == "multi_step"
    assert decision.role is None
    assert decision.reasoning_effort == "high"


def test_complex_coding_stays_on_coder_with_high_effort():
    prompt = "重构整个仓库的代码：" + "```python\nx = 1\n```\n" * 200
    decision = route(prompt, available_roles=ROLES)
    assert decision.role == "coder"
    assert decision.reasoning_effort == "high"


def test_no_roles_configured_behavior_unchanged():
    # 无角色：简单/编码都回退主模型且不覆盖档位；复杂任务仍升推理档位
    for prompt in (SIMPLE, CODING, REVIEW):
        decision = route(prompt, available_roles=())
        assert decision.role is None
        assert decision.reasoning_effort is None
        assert decision.thinking is None
    assert route(LONG, available_roles=()).reasoning_effort == "high"
    # 只配了 fast 时编码回退主模型，反之亦然
    assert route(CODING, available_roles=("fast",)).role is None
    assert route(SIMPLE, available_roles=("coder",)).role is None


def test_disabled_routing_is_noop():
    cfg = RoutingConfig(enabled=False)
    for prompt in (SIMPLE, CODING, LONG):
        decision = route(prompt, routing=cfg, available_roles=ROLES)
        assert decision.role is None
        assert decision.reasoning_effort is None
        assert decision.thinking is None
        assert decision.reason == "disabled"


def test_thresholds_are_tunable():
    # simple_max_score 调到 0：简单问答也不再降级到 fast
    strict = RoutingConfig(simple_max_score=0)
    assert route(SIMPLE, routing=strict, available_roles=ROLES).role is None
    # complex_min_score 调低：普通任务也升到高档
    eager = RoutingConfig(complex_min_score=30)
    decision = route("帮我写一封请假邮件，说明下周三家里有事需要请假一天。" * 20,
                     routing=eager, available_roles=ROLES)
    assert decision.reasoning_effort == "high"
    # long_prompt_chars 调小：较短的 prompt 也按长任务计
    short_long = RoutingConfig(long_prompt_chars=100)
    assert assess_complexity("介绍这个方案。" * 20, routing=short_long).category == "long_task"


def test_role_names_configurable_and_empty_disables_tier():
    cfg = RoutingConfig(fast_role="vision", coder_role="")
    assert route(SIMPLE, routing=cfg, available_roles=ROLES).role == "vision"
    assert route(CODING, routing=cfg, available_roles=ROLES).role is None
    # 配置的角色名不在已构建集合里时不选它（不构造新 endpoint）
    assert route(SIMPLE, routing=cfg, available_roles=("fast",)).role is None


def test_attachments_and_history_failures_escalate():
    # 带附件的简单问答不降级到 fast（fast 未必能看图）
    decision = route(SIMPLE, available_roles=ROLES, has_attachments=True)
    assert decision.role is None
    assert "attachments" in decision.signals
    # 历史失败一次：简单问答不再走 fast；两次：直接高档
    assert route(SIMPLE, available_roles=ROLES, history_failures=1).role is None
    failed = route(CODING, available_roles=ROLES, history_failures=2)
    assert failed.role == "coder"
    assert failed.reasoning_effort == "high"
    assert route(SIMPLE, available_roles=ROLES, history_failures=2).reasoning_effort == "high"


def test_assessment_is_deterministic_and_signals_have_no_prompt_text():
    first = assess_complexity(CODING)
    second = assess_complexity(CODING)
    assert first == second
    assert 0 <= first.score <= 100
    assert all("Python" not in signal for signal in first.signals)
    decision = route(CODING, available_roles=ROLES)
    fields = decision.event_fields()
    assert fields["routing_role"] == "coder"
    assert fields["routing_category"] == "coding"
    assert fields["routing_score"] == decision.score


def test_apply_decision_copies_provider_and_only_sets_supported_attrs():
    class OpenAIish:
        reasoning_effort = "medium"

    class Anthropicish:
        thinking = "off"

    class Echoish:
        name = "echo"

    high = route(LONG, available_roles=ROLES)
    original = OpenAIish()
    routed = apply_decision(original, high)
    assert routed is not original
    assert routed.reasoning_effort == "high"
    assert original.reasoning_effort == "medium"  # 共享实例不被改，并发回合不串档
    assert apply_decision(Anthropicish(), high).thinking == "adaptive"
    echo = Echoish()
    assert apply_decision(echo, high) is echo
    # 无覆盖的决策原样返回
    plain = route(CODING, available_roles=ROLES)
    assert apply_decision(original, plain) is original


def test_apply_decision_recurses_into_fallback_chain():
    class Child:
        reasoning_effort = ""

    class Fallback:
        def __init__(self):
            self._providers = [("a", Child()), ("b", Child())]
            self._failures = {}

    fallback = Fallback()
    routed = apply_decision(fallback, route(LONG, available_roles=ROLES))
    assert routed is not fallback
    assert all(child.reasoning_effort == "high" for _, child in routed._providers)
    assert all(child.reasoning_effort == "" for _, child in fallback._providers)
    assert routed._failures is fallback._failures  # 熔断状态共享


# ---------------------------------------------------------------- 配置加载

def _load(tmp_path, text: str):
    (tmp_path / "config.toml").write_text(text, encoding="utf-8")
    return load_config(home=tmp_path, project_root=tmp_path)


def test_routing_config_defaults_and_override(tmp_path):
    cfg = _load(tmp_path, "")
    assert cfg.agent.routing.enabled is True
    assert cfg.agent.routing.fast_role == "fast"
    cfg = _load(tmp_path, "[agent.routing]\nenabled = false\nsimple_max_score = 10\n"
                          "complex_min_score = 70\nfast_role = \"cheap\"\n")
    assert cfg.agent.routing.enabled is False
    assert cfg.agent.routing.simple_max_score == 10
    assert cfg.agent.routing.complex_min_score == 70
    assert cfg.agent.routing.fast_role == "cheap"
    # 原始树保留 routing（扩展读 raw 时不丢）
    assert cfg.raw["agent"]["routing"]["fast_role"] == "cheap"


def test_route_for_config_uses_configured_roles(tmp_path):
    cfg = _load(tmp_path, '[agent.roles.fast]\nmodel = "cheap-model"\n')
    assert route_for_config(cfg, SIMPLE).role == "fast"
    # 显式传实际构建成功的集合时以它为准
    assert route_for_config(cfg, SIMPLE, available_roles=()).role is None


@pytest.mark.parametrize("text", [
    "[agent.routing]\nenabled = \"yes\"\n",
    "[agent.routing]\nsimple_max_score = \"low\"\n",
    "[agent.routing]\nfast_role = 3\n",
    "[agent]\nrouting = true\n",
    "[agent.routing]\nsimple_max_score = 101\n",
    "[agent.routing]\nsimple_max_score = 60\ncomplex_min_score = 60\n",
    "[agent.routing]\nlong_prompt_chars = -1\n",
    "[agent.routing]\ncomplex_reasoning_effort = \"max\"\n",
    "[agent.routing]\ncomplex_thinking = \"deep\"\n",
])
def test_routing_config_type_and_value_errors(tmp_path, text):
    with pytest.raises(ValueError, match="routing"):
        _load(tmp_path, text)


def test_routing_unknown_key_warns_not_fails(tmp_path):
    cfg = _load(tmp_path, "[agent.routing]\nsimple_max_scor = 10\n")
    assert any("[agent.routing].simple_max_scor" in w for w in cfg.warnings)


def test_project_settings_cannot_change_routing(tmp_path):
    kept, warnings = filter_project_settings(
        {"agent": {"model": "m", "routing": {"enabled": False, "fast_role": "vision"}}}
    )
    assert kept == {"agent": {"model": "m"}}
    assert any("agent.routing" in w for w in warnings)

    home = tmp_path / "home"
    project = tmp_path / "project"
    (project / ".markbot").mkdir(parents=True)
    home.mkdir()
    (home / "config.toml").write_text("[agent.routing]\nsimple_max_score = 15\n", encoding="utf-8")
    (project / ".markbot" / "settings.toml").write_text(
        "[agent.routing]\nenabled = false\nsimple_max_score = 99\n", encoding="utf-8"
    )
    cfg = load_config(home=home, project_root=project)
    assert cfg.agent.routing.enabled is True
    assert cfg.agent.routing.simple_max_score == 15
    assert any("agent.routing" in w for w in cfg.warnings)
