"""模型分级路由：按任务复杂度在已配置的模型角色之间选档，不调用模型做判断。

分工（配置见 [agent.routing] / config.RoutingConfig，角色见 [agent.roles]）：

- 简单问答 -> fast 角色（若已配置）+ 低推理档位；
- 编码 / 审查 -> coder 角色（若已配置，否则主模型）；
- 长 / 复杂 / 多步 / 历史多次失败 -> 主模型（编码类仍走 coder）+ 高推理档位；
- 其余 -> 主模型，不覆盖用户已配置的 reasoning_effort / thinking。

安全边界：路由只返回「已配置角色名」或 None（主模型），从不构造 endpoint /
api_key。角色的密钥继承规则（改端点不继承主密钥等）仍完全由
providers.build_role_providers 决定；调用方只能把 role 映射到它构建好的
role_providers 里取 provider，取不到就回退主模型。available_roles 应传实际
构建成功的角色集合（Kernel.role_providers 的键），而不是配置里写了但构建
失败被跳过的角色。

评估是确定性的纯函数：任务类型关键词（中英）、长度、代码块、附件、历史
失败次数。同一输入永远同一输出，便于测试与事后用事件日志复盘。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from markbot.kernel.config import Config, RoutingConfig

CATEGORIES = ("simple_qa", "coding", "review", "long_task", "multi_step", "general")

# 强编码信号：出现即归类 coding。弱信号要两个以上、或伴随代码块/文件路径才算，
# 避免「什么是 Python？」这类问答被误判成编码任务送去 coder。
_CODING_STRONG = (
    "写代码", "改代码", "修改代码", "优化代码", "写一个函数", "写个函数", "写脚本",
    "写程序", "实现一个", "实现这个", "实现功能", "修复 bug", "修复bug", "修 bug",
    "调试", "重构", "编程", "编码", "报错", "堆栈", "单元测试", "写测试", "源代码",
    "debug", "debugging", "refactor", "implement", "fix the bug", "fix this bug",
    "write code", "write a function", "write a script", "stack trace", "traceback",
    "compile error", "unit test", "source code",
)
_CODING_WEAK = (
    "python", "javascript", "typescript", "java", "rust", "golang", "sql", "regex",
    "正则", "函数", "function", "class", "api", "接口", "变量", "算法", "algorithm",
    "bug", "代码", "code", "script", "脚本", "程序", "compiler", "编译",
)
_REVIEW = (
    "代码审查", "审查代码", "代码评审", "评审代码", "安全审计", "审计代码", "找漏洞",
    "漏洞扫描", "检查这段代码", "审查", "评审",
    "code review", "review the code", "review this", "security review", "audit",
    "vulnerability",
)
_MULTI_STEP = (
    "第一步", "第二步", "一步步", "逐步", "分步骤", "步骤如下", "制定计划", "执行计划",
    "迁移", "部署上线", "端到端", "全流程", "完整流程", "从零开始", "路线图",
    "依次", "逐个", "批量处理", "全部文件", "所有文件", "整个项目", "整个仓库",
    "step by step", "step-by-step", "migration", "migrate", "deploy", "end-to-end",
    "roadmap", "entire codebase", "whole repo", "all files",
)
_LONG_TASK = (
    "详细分析", "深入分析", "全面分析", "系统分析", "调研", "研究报告", "写报告",
    "长文", "论文", "方案设计", "架构设计", "详细方案", "深入", "详尽",
    "comprehensive", "in depth", "in-depth", "detailed analysis", "research report",
    "white paper",
)
_SIMPLE_QA = (
    "什么是", "为什么", "什么意思", "怎么读", "区别是什么", "有哪些", "介绍一下",
    "简单说", "解释一下", "说明一下", "翻译", "translate",
    "what is", "what's", "why is", "why does", "how does", "who is", "when is",
    "where is",
)
_GREETINGS = ("你好", "您好", "谢谢", "hi", "hello", "hey", "thanks", "thank you")
_FILE_REF = re.compile(
    r"[\w./\\-]+\.(?:py|js|ts|tsx|jsx|java|go|rs|c|cpp|h|rb|php|sql|sh|toml|yaml|yml|json|md)\b"
)
_NUMBERED_LINE = re.compile(r"(?m)^\s*(?:\d+[.、)]|[-*])\s+\S")
_SIMPLE_MAX_CHARS = 600


def _hits(low: str, phrases: tuple[str, ...]) -> int:
    """命中几个短语。ASCII 短语按词边界匹配（api 不命中 capital），中文按子串。"""
    count = 0
    for phrase in phrases:
        if phrase.isascii():
            if re.search(rf"(?<![a-z0-9_]){re.escape(phrase)}(?![a-z0-9_])", low):
                count += 1
        elif phrase in low:
            count += 1
    return count


@dataclass(frozen=True)
class ComplexityAssessment:
    """一次确定性复杂度评估。signals 是固定代码（不含 prompt 正文），可进事件日志。"""

    score: int  # 0-100，越高越复杂
    category: str  # CATEGORIES 之一
    signals: tuple[str, ...] = ()
    prompt_chars: int = 0


@dataclass(frozen=True)
class RoutingDecision:
    """路由结果。role=None 表示用主模型；reasoning_effort/thinking=None 表示不覆盖配置。

    reasoning_effort（OpenAI 兼容网关）与 thinking（Anthropic）同时给出，
    接线时只应用目标 provider 实际支持的那个（见 apply_decision）。
    """

    role: str | None
    reasoning_effort: str | None
    thinking: str | None
    reason: str  # 稳定代码，如 "simple_qa->fast" / "complex->primary_high" / "disabled"
    score: int
    category: str
    signals: tuple[str, ...] = ()

    def event_fields(self) -> dict[str, Any]:
        """给 DailyLog.event / metrics 的字段（不含对话正文，可直接 ** 展开）。"""
        return {
            "routing_role": self.role,
            "routing_category": self.category,
            "routing_score": self.score,
            "routing_reason": self.reason,
            "routing_signals": list(self.signals),
            "reasoning_effort": self.reasoning_effort,
            "thinking": self.thinking,
        }


def assess_complexity(
    prompt: str,
    *,
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int = 0,
    routing: RoutingConfig | None = None,
) -> ComplexityAssessment:
    """确定性评估 prompt 复杂度：类型关键词 + 长度 + 代码块 + 附件 + 历史失败。

    history_failures 是同一任务/会话此前失败的回合数（调用方统计，如连续
    stopped_reason != completed 的次数）；附件只看有无与个数，不看内容。
    """
    cfg = routing or RoutingConfig()
    text = str(prompt or "")
    stripped = text.strip()
    chars = len(stripped)
    if not stripped:
        return ComplexityAssessment(score=0, category="general", prompt_chars=0)
    low = stripped.lower()
    signals: list[str] = []

    has_code_block = "```" in stripped
    if has_code_block:
        signals.append("code_block")
    has_file_ref = bool(_FILE_REF.search(low))
    if has_file_ref:
        signals.append("file_ref")
    numbered = len(_NUMBERED_LINE.findall(stripped))
    if numbered >= 3:
        signals.append("step_list")
    questions = stripped.count("?") + stripped.count("？")
    if questions >= 3:
        signals.append("multiple_questions")
    attachments = max(int(attachment_count or 0), 1 if has_attachments else 0)
    if attachments:
        signals.append("attachments")
    failures = max(0, int(history_failures or 0))
    if failures:
        signals.append("history_failures")
    long_prompt = bool(cfg.long_prompt_chars) and chars >= cfg.long_prompt_chars
    if long_prompt:
        signals.append("long_prompt")

    # ---- 类别：审查 > 编码 > 多步 > 长任务 > 简单问答 > 通用
    if _hits(low, _REVIEW):
        category = "review"
    elif (
        _hits(low, _CODING_STRONG)
        or has_code_block
        or _hits(low, _CODING_WEAK) >= 2
        or (_hits(low, _CODING_WEAK) >= 1 and has_file_ref)
    ):
        category = "coding"
    elif _hits(low, _MULTI_STEP) or numbered >= 3:
        category = "multi_step"
    elif _hits(low, _LONG_TASK) or long_prompt:
        category = "long_task"
    elif chars <= _SIMPLE_MAX_CHARS and (
        questions >= 1 or _hits(low, _SIMPLE_QA) or _hits(low, _GREETINGS)
    ):
        category = "simple_qa"
    else:
        category = "general"
    signals.append(f"category:{category}")

    # ---- 评分：长度档 + 类别 + 附加信号，封顶 100
    score = 5
    for limit, points in ((10_000, 65), (4_000, 50), (1_500, 35), (500, 20), (120, 10)):
        if chars >= limit:
            score += points
            break
    score += {
        "review": 35, "coding": 30, "multi_step": 25,
        "long_task": 25, "general": 10, "simple_qa": 0,
    }[category]
    if has_code_block:
        score += 15
    if has_file_ref:
        score += 10
    if numbered >= 3:
        score += 10
    if questions >= 3:
        score += 10
    if long_prompt:
        score += 20
    if attachments:
        score += 15 + 5 * min(attachments - 1, 2)
    score += 15 * min(failures, 2)
    return ComplexityAssessment(
        score=min(100, score), category=category,
        signals=tuple(signals), prompt_chars=chars,
    )


def _override(value: str) -> str | None:
    """配置里留空 = 不覆盖用户已配置的档位。"""
    text = str(value or "").strip().lower()
    return text or None


def route(
    prompt: str,
    *,
    routing: RoutingConfig | None = None,
    available_roles: Collection[str] = (),
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int = 0,
) -> RoutingDecision:
    """按复杂度选档。available_roles 是实际构建成功的角色集合（见模块 docstring）。

    没有配置 fast/coder 时对应档位回退主模型（role=None），不报错、不构造新
    endpoint；复杂任务的高推理档位与角色无关，照常给出。enabled=False 时
    一律 role=None 且不覆盖档位（与未启用路由行为完全一致）。
    """
    cfg = routing or RoutingConfig()
    assessment = assess_complexity(
        prompt, has_attachments=has_attachments, attachment_count=attachment_count,
        history_failures=history_failures, routing=cfg,
    )
    base = dict(score=assessment.score, category=assessment.category,
                signals=assessment.signals)
    if not cfg.enabled:
        return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                               reason="disabled", **base)
    available = {str(role) for role in available_roles}
    failures = max(0, int(history_failures or 0))
    # 历史多次失败直接升到高档：同一档位已经证明搞不定，别再原地重试
    complex_task = assessment.score >= cfg.complex_min_score or failures >= 2
    high = dict(
        reasoning_effort=_override(cfg.complex_reasoning_effort),
        thinking=_override(cfg.complex_thinking),
    )
    category = assessment.category
    if category in ("coding", "review"):
        role = cfg.coder_role if cfg.coder_role and cfg.coder_role in available else None
        if complex_task:
            reason = f"{category}_complex->{role or 'primary'}_high"
            return RoutingDecision(role=role, reason=reason, **high, **base)
        reason = f"{category}->{role}" if role else f"{category}_no_coder_role->primary"
        return RoutingDecision(role=role, reasoning_effort=None, thinking=None,
                               reason=reason, **base)
    if complex_task:
        return RoutingDecision(role=None, reason="complex->primary_high", **high, **base)
    if category == "simple_qa" and assessment.score <= cfg.simple_max_score:
        if has_attachments or attachment_count:
            # fast 角色未必能看附件（图片走 vision/主模型），带附件不降级
            return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                                   reason="simple_qa_attachments->primary", **base)
        if failures:
            return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                                   reason="simple_qa_history_failure->primary", **base)
        if cfg.fast_role and cfg.fast_role in available:
            return RoutingDecision(
                role=cfg.fast_role,
                reasoning_effort=_override(cfg.simple_reasoning_effort),
                thinking=_override(cfg.simple_thinking),
                reason=f"simple_qa->{cfg.fast_role}", **base,
            )
        return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                               reason="simple_qa_no_fast_role->primary", **base)
    return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                           reason=f"{category}->primary", **base)


def route_for_config(
    cfg: Config,
    prompt: str,
    *,
    available_roles: Collection[str] | None = None,
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int = 0,
) -> RoutingDecision:
    """从完整 Config 路由。available_roles 缺省取配置里登记的角色名——但构建
    失败被跳过的角色也在其中，接线时应显式传 Kernel.role_providers 的键。"""
    if available_roles is None:
        available_roles = list(getattr(cfg.agent, "roles", None) or {})
    return route(
        prompt, routing=cfg.agent.routing, available_roles=available_roles,
        has_attachments=has_attachments, attachment_count=attachment_count,
        history_failures=history_failures,
    )


def apply_decision(provider: Any, decision: RoutingDecision) -> Any:
    """把决策的推理档位应用到 provider，返回本回合专用的浅拷贝（原对象不动）。

    reasoning_effort / thinking 是 provider 实例属性、每次 complete 时读取，
    直接改共享实例会串到并发回合，所以拷贝后再改。只设置 provider 实际有
    的属性（OpenAI 兼容只有 reasoning_effort，Anthropic 只有 thinking，
    echo/脚本 provider 两者都没有则原样返回）。FallbackProvider 递归处理
    其链上每个 provider，熔断状态（锁与计数 dict）经浅拷贝共享。
    """
    if decision.reasoning_effort is None and decision.thinking is None:
        return provider
    chain = getattr(provider, "_providers", None)
    if isinstance(chain, list) and chain and all(
        isinstance(item, tuple) and len(item) == 2 for item in chain
    ):
        routed = copy.copy(provider)
        routed._providers = [(label, apply_decision(child, decision)) for label, child in chain]
        return routed
    if not (hasattr(provider, "reasoning_effort") or hasattr(provider, "thinking")):
        return provider
    routed = copy.copy(provider)
    if decision.reasoning_effort is not None and hasattr(routed, "reasoning_effort"):
        routed.reasoning_effort = decision.reasoning_effort
    if decision.thinking is not None and hasattr(routed, "thinking"):
        routed.thinking = decision.thinking
    return routed


__all__ = [
    "CATEGORIES",
    "ComplexityAssessment",
    "RoutingDecision",
    "apply_decision",
    "assess_complexity",
    "route",
    "route_for_config",
]
