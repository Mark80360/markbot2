"""模型分级路由：按任务复杂度在已配置的模型角色之间选档，不调用模型做判断。

分工（配置见 [agent.routing] / config.RoutingConfig，角色见 [agent.roles]）：

- 简单问答 / 轻任务（总结、改写、起草、翻译）-> fast 角色 + 低推理档位；
- 编码 / 代码审查 -> coder 角色（若已配置，否则主模型）；
- 长 / 复杂 / 多步 / 历史多次有效失败 -> 主模型（编码类仍走 coder）+ 高推理档位；
- 其余 -> 主模型，不覆盖用户已配置的 reasoning_effort / thinking。

分类优先级（v2，针对实测误路由）：
问答信号优先于弱编码信号（「Python 函数和类有什么区别」是问答不是编码）；
审查类动词必须带代码语境（文件路径/代码词/仓库语境）才走 coder，
「审查合同」是通用任务；轻任务即使文本较长也降档，不因「长文」升到高档；
纯寒暄不因历史失败升档。历史很长时短追问至少用主模型（fast 要重读长历史）；
上轮是编码/审查且本轮是短追问时继承上轮类别。

安全边界：路由只返回「已配置角色名」或 None（主模型），从不构造 endpoint /
api_key。角色的密钥继承规则（改端点不继承主密钥等）仍完全由
providers.build_role_providers 决定；调用方只能把 role 映射到它构建好的
role_providers 里取 provider，取不到就回退主模型。available_roles 应传实际
构建成功的角色集合（Kernel.role_providers 的键），而不是配置里写了但构建
失败被跳过的角色。角色硬约束：role_capabilities 声明的 context_window
装不下历史+本轮、或任务需要 vision 而角色明确不支持时，不选该角色。

评估是确定性的纯函数：任务类型关键词（中英）、长度、代码块、附件、历史
长度/上轮类别/有效失败次数。同一输入永远同一输出，便于测试与事件日志复盘。
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from markbot.kernel.config import Config, RoutingConfig

CATEGORIES = (
    "simple_qa", "light_task", "coding", "review",
    "long_task", "multi_step", "general",
)

# 强编码信号：出现即归类 coding（问答信号也压不过它，如「这个函数为什么报错」）。
_CODING_STRONG = (
    "写代码", "改代码", "修改代码", "优化代码", "写一个函数", "写个函数", "写函数",
    "写脚本", "写一个脚本", "写个脚本",
    "写程序", "实现一个", "实现这个", "实现功能", "修复 bug", "修复bug", "修 bug",
    "调试", "重构", "编程", "报错", "堆栈", "单元测试", "写测试", "源代码",
    "debug", "debugging", "refactor", "implement", "fix the bug", "fix this bug",
    "write code", "write a function", "write a script", "stack trace", "traceback",
    "compile error", "unit test", "source code",
)
# 弱编码信号：要两个以上、或伴随代码块/文件路径才算编码，且问答信号优先于它。
# 注意「编码」已从强信号移除：它在「字符编码是什么」里是问答名词。
_CODING_WEAK = (
    "python", "javascript", "typescript", "java", "rust", "golang", "sql", "regex",
    "正则", "函数", "function", "class", "api", "接口", "变量", "算法", "algorithm",
    "bug", "代码", "code", "script", "脚本", "程序", "compiler", "编译", "编码",
)
# 明确的代码审查短语：自带代码语境
_REVIEW_CODE = (
    "代码审查", "审查代码", "代码评审", "评审代码", "安全审计", "审计代码", "找漏洞",
    "漏洞扫描", "检查这段代码", "检查代码", "看一下这段代码", "看看这段代码",
    "code review", "review the code", "security review", "vulnerability",
)
# 通用审查动词：必须另有代码语境才算代码审查，否则是通用任务（审查合同/方案/简历）
_REVIEW_GENERIC = ("审查", "评审", "审阅", "检查一下", "review", "audit")
# 代码语境词：文件路径/代码块之外，出现这些词说明审查对象是代码/仓库
_CODE_CONTEXT = (
    "代码", "源码", "仓库", "repo", "repository", "commit", "pull request", "diff",
    "函数", "function", "class", "bug", "漏洞", "接口", "api", "脚本", "程序",
    "python", "javascript", "typescript", "java", "rust", "golang", "sql",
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
# 轻任务：低推理的文本变换。即使输入较长也不升到高档（长翻译不是复杂任务）
_LIGHT_TASK = (
    "总结", "概括", "归纳", "改写", "润色", "起草", "拟稿", "翻译", "译成", "译为",
    "summarize", "summarise", "rewrite", "polish", "draft", "translate",
    "proofread",
)
_SIMPLE_QA = (
    "什么是", "是什么", "为什么", "什么意思", "怎么读", "怎么用", "如何理解", "区别是什么",
    "有什么区别", "有何区别", "区别", "哪个好", "有哪些", "介绍一下", "简单说",
    "解释一下", "说明一下", "讲讲", "说说",
    "what is", "what's", "why is", "why does", "how does", "who is", "when is",
    "where is", "difference between",
)
_GREETINGS = ("你好", "您好", "谢谢", "hi", "hello", "hey", "thanks", "thank you")
# 短追问标记：本轮本身没有足够信号时继承上轮类别
_FOLLOWUP = (
    "继续", "接着", "然后呢", "那这个", "这个呢", "改一下", "再改", "换个", "不对",
    "还是不行", "没用", "报错了", "continue", "go on",
)
_FILE_REF = re.compile(
    r"[\w./\\-]+\.(?:py|js|ts|tsx|jsx|java|go|rs|c|cpp|h|rb|php|sql|sh|toml|yaml|yml|json|md)\b"
)
_NUMBERED_LINE = re.compile(r"(?m)^\s*(?:\d+[.、)]|[-*])\s+\S")
_SIMPLE_MAX_CHARS = 600
_FOLLOWUP_MAX_CHARS = 80

# 不算「历史失败」的原因：用户取消与预算硬停不是模型搞不定，升档只会更贵/更慢
_NON_FAILURE_REASONS = frozenset({
    "completed", "success", "ok", "cancelled", "canceled", "user_cancelled",
    "user_canceled", "interrupted", "budget", "budget_exceeded", "token_budget",
    "cost_budget", "daily_budget", "daily_token_budget", "turn_budget",
    "budget_exhausted",
})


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


def count_history_failures(reasons: Iterable[Any] | None) -> int:
    """从历史回合的 stopped_reason 序列数有效失败（排除取消/预算/成功）。

    元素可以是字符串，或带 stopped_reason/reason/error_class 的 dict/对象。
    loop 应以此替代「非 completed 就 +1」的 consecutive_failures 计数：
    取消和预算硬停不说明当前档位搞不定，不该触发升档。
    """
    count = 0
    for item in reasons or ():
        if isinstance(item, Mapping):
            raw = item.get("stopped_reason") or item.get("reason") \
                or item.get("error_class") or ""
        elif isinstance(item, str):
            raw = item
        else:
            raw = getattr(item, "stopped_reason", "") or ""
        reason = str(raw or "").strip().lower()
        if reason and reason not in _NON_FAILURE_REASONS \
                and "cancel" not in reason and "budget" not in reason:
            count += 1
    return count


def _failure_count(
    history_failures: int | Iterable[Any],
    failure_reasons: Iterable[Any] | None,
) -> int:
    if failure_reasons is not None:
        return count_history_failures(failure_reasons)
    if isinstance(history_failures, Iterable) \
            and not isinstance(history_failures, (str, bytes)):
        return count_history_failures(history_failures)
    try:
        return max(0, int(history_failures or 0))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class ComplexityAssessment:
    """一次确定性复杂度评估。signals 是固定代码（不含 prompt 正文），可进事件日志。"""

    score: int  # 0-100，越高越复杂
    category: str  # CATEGORIES 之一
    signals: tuple[str, ...] = ()
    prompt_chars: int = 0
    history_chars: int = 0
    previous_category: str = ""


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
    history_chars: int = 0

    def event_fields(self) -> dict[str, Any]:
        """给 DailyLog.event / metrics 的字段（不含对话正文，可直接 ** 展开）。"""
        return {
            "routing_role": self.role,
            "routing_category": self.category,
            "routing_score": self.score,
            "routing_reason": self.reason,
            "routing_signals": list(self.signals),
            "routing_history_chars": self.history_chars,
            "reasoning_effort": self.reasoning_effort,
            "thinking": self.thinking,
        }


def assess_complexity(
    prompt: str,
    *,
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int | Iterable[Any] = 0,
    failure_reasons: Iterable[Any] | None = None,
    history_chars: int = 0,
    previous_category: str = "",
    routing: RoutingConfig | None = None,
) -> ComplexityAssessment:
    """确定性评估 prompt 复杂度：类型关键词 + 长度 + 代码块 + 附件 + 历史。

    history_failures 是同一任务/会话此前的有效失败回合数（int），也可以直接
    传 stopped_reason 序列（或用 failure_reasons 传），取消/预算类不计数。
    history_chars 是本轮之前历史的字符数，previous_category 是上轮路由类别：
    两者用于防长历史短追问被降档到 fast、以及短追问继承上轮编码语境。
    附件只看有无与个数，不看内容。
    """
    cfg = routing or RoutingConfig()
    text = str(prompt or "")
    stripped = text.strip()
    chars = len(stripped)
    hist_chars = max(0, int(history_chars or 0))
    prev = str(previous_category or "").strip()
    if not stripped:
        return ComplexityAssessment(
            score=0, category="general", prompt_chars=0,
            history_chars=hist_chars, previous_category=prev,
        )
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
    failures = _failure_count(history_failures, failure_reasons)
    if failures:
        signals.append("history_failures")
    long_prompt = bool(cfg.long_prompt_chars) and chars >= cfg.long_prompt_chars
    if long_prompt:
        signals.append("long_prompt")
    long_history = bool(cfg.long_history_chars) and hist_chars >= cfg.long_history_chars
    if long_history:
        signals.append("long_history")

    strong_coding = _hits(low, _CODING_STRONG)
    weak_coding = _hits(low, _CODING_WEAK)
    qa = _hits(low, _SIMPLE_QA)
    greeting = _hits(low, _GREETINGS)
    light = _hits(low, _LIGHT_TASK)
    code_context = has_code_block or has_file_ref or bool(_hits(low, _CODE_CONTEXT))
    review_code = _hits(low, _REVIEW_CODE)
    review_generic = _hits(low, _REVIEW_GENERIC)
    # 纯寒暄：短且只有问候信号。历史失败再多也不该把「你好」升到高档
    trivial = chars <= 20 and bool(greeting) and not (
        strong_coding or light or review_code or review_generic
    )
    if trivial:
        signals.append("trivial_greeting")
    if qa:
        signals.append("qa_signal")
    if light:
        signals.append("light_task_signal")
    if review_generic and not code_context and not review_code:
        signals.append("review_without_code_context")

    # ---- 类别判定（顺序即优先级，见模块 docstring）
    if review_code or (review_generic and code_context):
        category = "review"
    elif strong_coding or has_code_block:
        category = "coding"
    elif light and not (numbered >= 3 or _hits(low, _MULTI_STEP) >= 2):
        # 轻任务优先于长任务/弱编码：长翻译、总结合同、翻译代码注释都降档
        category = "light_task"
    elif _hits(low, _MULTI_STEP) or numbered >= 3:
        category = "multi_step"
    elif qa or trivial:
        # 问答信号优先于弱编码信号：弱信号再多也是在「问」而不是「做」
        category = "simple_qa" if chars <= _SIMPLE_MAX_CHARS or trivial else "general"
        if category == "general" and weak_coding >= 2 and not has_file_ref:
            category = "simple_qa"  # 长问句仍是问答，不送 coder
    elif weak_coding >= 2 or (weak_coding >= 1 and has_file_ref):
        category = "coding"
    elif _hits(low, _LONG_TASK) or long_prompt:
        category = "long_task"
    elif chars <= _SIMPLE_MAX_CHARS and (questions >= 1 or greeting):
        category = "simple_qa"
    else:
        category = "general"

    # 短追问继承上轮编码/审查语境：「继续」「改一下」本身无信号，但任务没变。
    # 只认显式追问词：寒暄和普通短问句（「谢谢」「今天天气怎么样」）不继承，
    # 否则上一轮写过代码后随口一句话都会被送进 coder。
    if (
        category in ("general", "simple_qa")
        and prev in ("coding", "review")
        and chars <= _FOLLOWUP_MAX_CHARS
        and not trivial
        and _hits(low, _FOLLOWUP)
    ):
        category = prev
        signals.append("previous_category")
    signals.append(f"category:{category}")

    # ---- 评分：长度档 + 类别 + 附加信号，封顶 100
    score = 5
    for limit, points in ((10_000, 65), (4_000, 50), (1_500, 35), (500, 20), (120, 10)):
        if chars >= limit:
            score += points
            break
    score += {
        "review": 35, "coding": 30, "multi_step": 25, "long_task": 25,
        "general": 10, "light_task": 0, "simple_qa": 0,
    }[category]
    if category == "light_task":
        # 轻任务的长度只反映输入量，不反映推理难度：封顶在复杂阈值之下，
        # 除非长到离谱（>3 万字）才让长度分把它推回主模型正常档
        score = min(score, 45 if chars <= 30_000 else 70)
    if has_code_block:
        score += 15
    if has_file_ref:
        score += 10
    if numbered >= 3:
        score += 10
    if questions >= 3:
        score += 10
    if long_prompt and category not in ("light_task", "simple_qa"):
        score += 20
    if attachments:
        score += 15 + 5 * min(attachments - 1, 2)
    if long_history:
        score += 10
    if not trivial:
        score += 15 * min(failures, 2)
    return ComplexityAssessment(
        score=min(100, score), category=category, signals=tuple(signals),
        prompt_chars=chars, history_chars=hist_chars, previous_category=prev,
    )


def _override(value: str) -> str | None:
    """配置里留空 = 不覆盖用户已配置的档位。"""
    text = str(value or "").strip().lower()
    return text or None


def _capability_value(cap: Any, *names: str) -> Any:
    for name in names:
        if isinstance(cap, Mapping):
            if name in cap:
                return cap[name]
        elif cap is not None and hasattr(cap, name):
            return getattr(cap, name)
    return None


def role_ineligibility(
    role: str,
    *,
    role_capabilities: Mapping[str, Any] | None,
    required_chars: int,
    needs_vision: bool,
    chars_per_token: float = 3.0,
) -> str | None:
    """角色硬约束检查：返回不选该角色的原因代码，None 表示可选。

    能力未声明（None）时不拦截（向后兼容）；只有明确声明了
    context_window/context_chars 且装不下、或 vision/supports_vision
    明确为 False 且任务需要 vision 时才排除。
    """
    cap = (role_capabilities or {}).get(role)
    if cap is None:
        return None
    if needs_vision:
        vision = _capability_value(cap, "supports_vision", "vision")
        if vision is False:
            return "vision_unsupported"
    window_chars = _capability_value(cap, "context_chars", "max_input_chars")
    if isinstance(window_chars, (int, float)) and not isinstance(window_chars, bool) \
            and window_chars > 0 and required_chars > window_chars:
        return "context_window"
    window_tokens = _capability_value(cap, "context_window")
    if isinstance(window_tokens, (int, float)) \
            and not isinstance(window_tokens, bool) and window_tokens > 0:
        required_tokens = math.ceil(required_chars / max(0.5, chars_per_token))
        if required_tokens > window_tokens:
            return "context_window"
    return None


def route(
    prompt: str,
    *,
    routing: RoutingConfig | None = None,
    available_roles: Collection[str] = (),
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int | Iterable[Any] = 0,
    failure_reasons: Iterable[Any] | None = None,
    history_chars: int = 0,
    previous_category: str = "",
    role_capabilities: Mapping[str, Any] | None = None,
    needs_vision: bool | None = None,
    fixed_overhead_chars: int = 0,
) -> RoutingDecision:
    """按复杂度选档。available_roles 是实际构建成功的角色集合（见模块 docstring）。

    没有配置 fast/coder 时对应档位回退主模型（role=None），不报错、不构造新
    endpoint；复杂任务的高推理档位与角色无关，照常给出。enabled=False 时
    一律 role=None 且不覆盖档位（与未启用路由行为完全一致）。
    role_capabilities 是角色能力声明（context_window/vision 等，见
    role_ineligibility）；needs_vision 缺省按有无附件判断。
    """
    cfg = routing or RoutingConfig()
    assessment = assess_complexity(
        prompt, has_attachments=has_attachments, attachment_count=attachment_count,
        history_failures=history_failures, failure_reasons=failure_reasons,
        history_chars=history_chars, previous_category=previous_category, routing=cfg,
    )
    base = dict(score=assessment.score, category=assessment.category,
                signals=assessment.signals, history_chars=assessment.history_chars)
    if not cfg.enabled:
        return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                               reason="disabled", **base)
    available = {str(role) for role in available_roles}
    failures = _failure_count(history_failures, failure_reasons)
    trivial = "trivial_greeting" in assessment.signals
    long_history = "long_history" in assessment.signals
    category = assessment.category
    required_chars = (
        assessment.history_chars + assessment.prompt_chars
        + max(0, int(fixed_overhead_chars or 0))
    )
    vision_needed = bool(has_attachments or attachment_count) \
        if needs_vision is None else bool(needs_vision)

    def pick(role: str) -> tuple[str | None, str | None]:
        """角色可用且满足硬约束才选；返回 (role 或 None, 排除原因或 None)。"""
        if not role or role not in available:
            return None, None
        blocked = role_ineligibility(
            role, role_capabilities=role_capabilities,
            required_chars=required_chars, needs_vision=vision_needed,
            chars_per_token=cfg.chars_per_token,
        )
        return (None, blocked) if blocked else (role, None)

    def with_blocked(reason: str, blocked: str | None) -> dict[str, Any]:
        if not blocked:
            return base
        return {**base, "signals": (*base["signals"], f"role_ineligible:{blocked}")}

    # 历史多次有效失败直接升到高档：同一档位已经证明搞不定，别再原地重试。
    # 纯寒暄与轻任务除外——它们失败多半不是推理深度问题，升档只会更贵。
    complex_task = (
        assessment.score >= cfg.complex_min_score
        or (failures >= cfg.failure_high_threshold
            and category not in ("light_task",) and not trivial)
    )
    high = dict(
        reasoning_effort=_override(cfg.complex_reasoning_effort),
        thinking=_override(cfg.complex_thinking),
    )
    if category in ("coding", "review"):
        role, blocked = pick(cfg.coder_role)
        if complex_task:
            reason = f"{category}_complex->{role or 'primary'}_high"
            return RoutingDecision(role=role, reason=reason, **high,
                                   **with_blocked(reason, blocked))
        reason = f"{category}->{role}" if role else f"{category}_no_coder_role->primary"
        if blocked:
            reason = f"{category}_role_ineligible:{blocked}->primary"
        return RoutingDecision(role=role, reasoning_effort=None, thinking=None,
                               reason=reason, **with_blocked(reason, blocked))
    if category == "light_task":
        light = dict(
            reasoning_effort=_override(cfg.light_reasoning_effort),
            thinking=_override(cfg.light_thinking),
        )
        if failures >= cfg.failure_high_threshold:
            # 轻任务反复失败：换主模型但不升推理档（问题不在深度）
            return RoutingDecision(role=None, reason="light_task_history_failure->primary",
                                   **light, **base)
        if long_history:
            return RoutingDecision(role=None, reason="light_task_long_history->primary",
                                   **light, **base)
        if cfg.light_task_max_chars and assessment.prompt_chars > cfg.light_task_max_chars:
            return RoutingDecision(role=None, reason="light_task_long_input->primary",
                                   **light, **base)
        role, blocked = pick(cfg.fast_role)
        if role:
            return RoutingDecision(role=role, reason=f"light_task->{role}",
                                   **light, **base)
        reason = f"light_task_role_ineligible:{blocked}->primary" if blocked \
            else "light_task_no_fast_role->primary"
        return RoutingDecision(role=None, reason=reason, **light,
                               **with_blocked(reason, blocked))
    if complex_task and not trivial:
        return RoutingDecision(role=None, reason="complex->primary_high", **high, **base)
    if category == "simple_qa" and assessment.score <= cfg.simple_max_score:
        if vision_needed and not trivial:
            # fast 角色未必能看附件（图片走 vision/主模型），带附件不降级
            return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                                   reason="simple_qa_attachments->primary", **base)
        if failures and not trivial:
            return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                                   reason="simple_qa_history_failure->primary", **base)
        if long_history and not trivial:
            # 长历史短追问：fast 要重读整段历史，至少用主模型
            return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                                   reason="simple_qa_long_history->primary", **base)
        role, blocked = pick(cfg.fast_role)
        if role:
            return RoutingDecision(
                role=role,
                reasoning_effort=_override(cfg.simple_reasoning_effort),
                thinking=_override(cfg.simple_thinking),
                reason=f"simple_qa->{role}", **base,
            )
        reason = f"simple_qa_role_ineligible:{blocked}->primary" if blocked \
            else "simple_qa_no_fast_role->primary"
        return RoutingDecision(
            role=None,
            reasoning_effort=_override(cfg.simple_reasoning_effort) if trivial else None,
            thinking=_override(cfg.simple_thinking) if trivial else None,
            reason=reason, **with_blocked(reason, blocked),
        )
    return RoutingDecision(role=None, reasoning_effort=None, thinking=None,
                           reason=f"{category}->primary", **base)


def route_for_config(
    cfg: Config,
    prompt: str,
    *,
    available_roles: Collection[str] | None = None,
    has_attachments: bool = False,
    attachment_count: int = 0,
    history_failures: int | Iterable[Any] = 0,
    failure_reasons: Iterable[Any] | None = None,
    history_chars: int = 0,
    previous_category: str = "",
    role_capabilities: Mapping[str, Any] | None = None,
    needs_vision: bool | None = None,
    fixed_overhead_chars: int = 0,
) -> RoutingDecision:
    """从完整 Config 路由。available_roles 缺省取配置里登记的角色名——但构建
    失败被跳过的角色也在其中，接线时应显式传 Kernel.role_providers 的键。
    role_capabilities 缺省取 [agent.roles] 各角色表本身（context_window /
    vision 键即硬约束声明）。"""
    roles = getattr(cfg.agent, "roles", None) or {}
    if available_roles is None:
        available_roles = list(roles)
    if role_capabilities is None:
        role_capabilities = roles
    return route(
        prompt, routing=cfg.agent.routing, available_roles=available_roles,
        has_attachments=has_attachments, attachment_count=attachment_count,
        history_failures=history_failures, failure_reasons=failure_reasons,
        history_chars=history_chars, previous_category=previous_category,
        role_capabilities=role_capabilities, needs_vision=needs_vision,
        fixed_overhead_chars=fixed_overhead_chars,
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
    "count_history_failures",
    "role_ineligibility",
    "route",
    "route_for_config",
]
