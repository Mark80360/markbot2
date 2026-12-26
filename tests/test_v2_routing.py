"""v2 路由质量回归：误路由样本、轻任务降档、长历史、失败计数、角色硬约束。

标注样本集 SAMPLES：(prompt, 期望 category, 期望 role)，available_roles
固定为 fast+coder。普通问答走主模型；轻任务走 fast；编码/审查走 coder。
"""

from __future__ import annotations

import asyncio

import pytest

from markbot.kernel.config import RoutingConfig, filter_project_settings, load_config
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.routing import (
    assess_complexity,
    count_history_failures,
    role_ineligibility,
    route,
    route_for_config,
)

ROLES = ("fast", "coder")

SAMPLES: list[tuple[str, str, str | None]] = [
    # ---- 通用与轻任务
    ("审查合同", "general", None),
    ("请把下面这段长文翻译成英文：" + "这是一个句子。" * 300, "light_task", "fast"),
    # ---- 含两个以上弱编码信号的问句按现有规则归 coding
    ("Python 函数和类有什么区别", "coding", "coder"),
    ("Java 和 Python 有什么区别？", "coding", "coder"),
    ("这个 API 接口怎么用？", "coding", "coder"),
    ("What is a class in Python?", "coding", "coder"),
    # ---- 普通问答走主模型
    ("什么是光合作用？", "general", None),
    ("什么是 Python？", "general", None),
    ("解释一下什么是递归函数", "general", None),
    ("为什么天空是蓝色的？", "general", None),
    ("字符编码是什么", "general", None),
    ("你好，谢谢", "general", None),
    # ---- 轻任务降档
    ("翻译：hello world", "light_task", "fast"),
    ("把这段话翻译成中文：" + "Hello world. " * 200, "light_task", "fast"),
    ("总结一下这篇文章的主要观点", "light_task", "fast"),
    ("帮我总结这份合同", "light_task", "fast"),
    ("帮我改写这句话，使它更礼貌", "light_task", "fast"),
    ("起草一封请假邮件", "light_task", "fast"),
    ("润色一下这段文字", "light_task", "fast"),
    ("翻译这段代码注释", "light_task", "fast"),
    ("Summarize this article", "light_task", "fast"),
    # ---- 编码（正常）
    ("用 Python 写一个函数实现快速排序，并写单元测试", "coding", "coder"),
    ("看看 src/app.py 里的函数为什么报错", "coding", "coder"),
    ("写一个脚本批量处理文件", "coding", "coder"),
    ("这个函数为什么报错？\n```python\ndef f():\n    return 1/0\n```", "coding", "coder"),
    ("帮我重构这个模块", "coding", "coder"),
    # ---- 审查（需代码语境）
    ("审查这段代码有没有安全漏洞", "review", "coder"),
    ("检查一下这段代码", "review", "coder"),
    ("review the code in src/app.py", "review", "coder"),
    ("请审查这份合同的风险条款", "general", None),
    ("review this contract", "general", None),
    ("评审一下这个方案", "general", None),
    # ---- 长/复杂/多步
    ("请详细分析这个行业的发展趋势。" + "背景材料。" * 900, "long_task", None),
    ("第一步梳理现状，第二步制定迁移计划，第三步部署上线。" + "细节说明。" * 300,
     "multi_step", None),
    # ---- 通用
    ("帮我写一首诗", "general", None),
]


@pytest.mark.parametrize("prompt,category,role", SAMPLES)
def test_labeled_samples(prompt, category, role):
    decision = route(prompt, available_roles=ROLES)
    assert decision.category == category, prompt[:40]
    assert decision.role == role, prompt[:40]


def test_sample_set_size():
    assert len(SAMPLES) >= 30


def test_greeting_with_history_failures_not_escalated():
    # 「你好」+ 历史失败曾误升 high：寒暄不升档，普通问答走主模型且不覆盖档位
    decision = route("你好", available_roles=ROLES, history_failures=5)
    assert decision.category == "general"
    assert decision.role is None
    assert decision.reasoning_effort is None
    assert "trivial_greeting" in decision.signals


def test_long_translation_not_high_effort():
    decision = route(
        "请把下面这段长文翻译成英文：" + "这是一个句子。" * 300,
        available_roles=ROLES,
    )
    assert decision.reasoning_effort == "low"
    assert decision.thinking == "off"


def test_very_long_light_task_primary_low():
    # 超过 light_task_max_chars：主模型但仍降推理档，不升 high
    decision = route("翻译：" + "你好世界。" * 4000, available_roles=ROLES)
    assert decision.role is None
    assert decision.reasoning_effort == "low"
    assert decision.reason == "light_task_long_input->primary"


def test_long_history_short_followup_not_fast():
    decision = route(
        "总结一下", available_roles=ROLES, history_chars=50_000,
    )
    assert decision.role is None
    assert decision.reason == "light_task_long_history->primary"
    assert "long_history" in decision.signals
    # 历史不长时轻任务照常 fast
    assert route("总结一下", available_roles=ROLES,
                 history_chars=1_000).role == "fast"
    # 普通问答始终走主模型
    question = route("什么是光合作用？", available_roles=ROLES,
                     history_chars=1_000)
    assert question.role is None
    assert question.reason == "general->primary"


def test_previous_category_inherited_by_short_followup():
    decision = route(
        "继续", available_roles=ROLES, history_chars=50_000,
        previous_category="coding",
    )
    assert decision.category == "coding"
    assert decision.role == "coder"
    # 明确的新问答不继承
    decision = route(
        "什么是光合作用？", available_roles=ROLES, previous_category="coding",
    )
    assert decision.category == "general"
    assert decision.role is None
    # 寒暄与普通短句不继承上一轮编码/审查语境
    for prompt in ("谢谢", "你好", "今天天气怎么样"):
        decision = route(prompt, available_roles=ROLES, previous_category="coding")
        assert decision.category != "coding", prompt
        assert decision.role in (None, "fast"), prompt


def test_kernel_routing_applies_role_capabilities(make_kernel, home, project):
    """路由硬约束必须接到真实回合，而不只在纯函数单测里生效。"""
    cfg = load_config(home=home, project_root=project)
    cfg.agent.roles = {"fast": {"context_window": 10, "vision": False}}
    main = ScriptedProvider(["主模型回答"])
    fast = ScriptedProvider(["fast 回答"])
    kernel = make_kernel(provider=main, config=cfg)
    kernel.loop._role_providers = {"fast": fast}
    result = asyncio.run(kernel.run("总结一下这份材料", archive=False))
    assert result.text == "主模型回答"  # fast 窗口装不下，不选 fast


def test_failure_count_excludes_cancel_and_budget():
    reasons = ["cancelled", "budget_exceeded", "completed", "error", "timeout"]
    assert count_history_failures(reasons) == 2
    assert count_history_failures(
        [{"stopped_reason": "user_cancelled"}, {"stopped_reason": "error"}]
    ) == 1
    # 取消/预算类不触发升档
    decision = route(
        "总结一下这份材料", available_roles=ROLES,
        failure_reasons=["cancelled", "token_budget", "cancelled"],
    )
    assert decision.role == "fast"
    # history_failures 直接传序列也一样
    decision = route(
        "帮我处理一下这个任务", available_roles=ROLES,
        history_failures=["cancelled", "budget_exceeded"],
    )
    assert decision.reasoning_effort is None


def test_role_hard_constraints():
    caps = {
        "fast": {"context_window": 1000, "vision": False},
        "coder": {"context_window": 200_000, "vision": True},
    }
    # 历史装不下 fast 的窗口：不选 fast
    decision = route(
        "总结一下这份材料", available_roles=ROLES,
        history_chars=10_000, role_capabilities=caps,
    )
    assert decision.role is None
    assert "role_ineligible:context_window" in decision.signals
    # 需要 vision 而 coder 明确不支持：不选 coder
    decision = route(
        "审查这段代码", available_roles=ROLES, needs_vision=True,
        role_capabilities={"coder": {"vision": False}},
    )
    assert decision.role is None
    assert "vision" in decision.reason
    # 未声明能力不拦截（向后兼容）
    assert role_ineligibility(
        "fast", role_capabilities={}, required_chars=10**9, needs_vision=True,
    ) is None
    assert route("总结一下这份材料", available_roles=ROLES).role == "fast"


def test_assess_carries_history_and_previous():
    assessment = assess_complexity(
        "继续", history_chars=30_000, previous_category="review",
    )
    assert assessment.history_chars == 30_000
    assert assessment.previous_category == "review"
    assert assessment.category == "review"


def test_routing_config_new_keys_and_validation(tmp_path):
    (tmp_path / "config.toml").write_text(
        "[agent]\ncontext_window = 200000\n[agent.routing]\n"
        "long_history_chars = 5000\nlight_task_max_chars = 3000\n"
        "failure_high_threshold = 3\n",
        encoding="utf-8",
    )
    cfg = load_config(home=tmp_path, project_root=tmp_path)
    assert cfg.agent.routing.long_history_chars == 5000
    assert cfg.agent.routing.light_task_max_chars == 3000
    assert cfg.agent.routing.failure_high_threshold == 3
    # route_for_config 从 [agent.roles] 取硬约束声明
    cfg.agent.roles = {"fast": {"model": "m", "context_window": 10}}
    decision = route_for_config(cfg, "总结一下这份材料", history_chars=100)
    assert decision.role is None
    # 非法阈值报错
    (tmp_path / "config.toml").write_text(
        "[agent.routing]\nfailure_high_threshold = 0\n", encoding="utf-8",
    )
    with pytest.raises(ValueError, match="failure_high_threshold"):
        load_config(home=tmp_path, project_root=tmp_path)


def test_project_settings_cannot_change_routing():
    kept, warnings = filter_project_settings(
        {"agent": {"routing": {"enabled": False, "long_history_chars": 1}}}
    )
    assert kept == {}
    assert warnings


def test_light_task_threshold_configurable():
    cfg = RoutingConfig(light_task_max_chars=10)
    decision = route("总结一下这篇文章的主要观点", routing=cfg, available_roles=ROLES)
    assert decision.role is None
    assert decision.reasoning_effort == "low"
