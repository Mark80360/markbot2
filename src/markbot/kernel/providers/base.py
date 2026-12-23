"""Provider 抽象：只负责一次模型调用。"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

# 流式回调：模型每产出一段文本就调用一次，用于渠道侧渐进展示。
DeltaCallback = Callable[[str], None]


class ProviderError(RuntimeError):
    pass


def parse_int_option(value: Any, name: str, *, minimum: int | None = None) -> int:
    """解析 provider 配置里的整数项；非法值抛 ProviderError，避免整进程构建崩溃。"""
    if isinstance(value, bool):
        raise ProviderError(f"{name} 必须是整数，收到布尔值 {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{name} 必须是整数，收到 {value!r}") from exc
    if minimum is not None and parsed < minimum:
        raise ProviderError(f"{name} 不能小于 {minimum}，收到 {parsed}")
    return parsed


def parse_float_option(value: Any, name: str, *, minimum: float | None = None) -> float:
    """解析 provider 配置里的数值项；非法/非有限值抛 ProviderError。"""
    if isinstance(value, bool):
        raise ProviderError(f"{name} 必须是数字，收到布尔值 {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"{name} 必须是数字，收到 {value!r}") from exc
    if not math.isfinite(parsed):
        raise ProviderError(f"{name} 必须是有限数字，收到 {value!r}")
    if minimum is not None and parsed < minimum:
        raise ProviderError(f"{name} 不能小于 {minimum}，收到 {parsed}")
    return parsed


class ContextOverflowError(ProviderError):
    """请求超过模型上下文窗口（context-too-long）。

    与参数错误/审核拒绝不同：压缩历史后重发同一请求有机会成功，
    loop 应据此触发强制压缩再重发一次（见 compaction.compact_for_overflow），
    而不是把整回合判失败。识别逻辑见 is_context_overflow。
    """


class ContentRejectedError(ProviderError):
    """上游内容安全策略拒绝了请求。

    这类 4xx 与参数错误不同：请求内容不变时重试必然同样被拒，因此不重试，
    交由上层决定是否从上下文中剔除触发内容后重发。
    """


# 各家网关的拒绝文案不统一，按已知特征匹配；只在 4xx 分支使用，避免误伤。
_MODERATION_MARKERS = (
    "inappropriate input/output",
    "security reasons",
    '"code":"18"',
    '"code": "18"',
    "content policy",
    "content_policy",
    "content moderation",
    # 网关把审核拒绝包装成 "safety check failed" + gRPC code 9（failed_precondition_error）：
    # 不识别时会被当成普通 4xx，既不剔除触发内容也不重试，整回合直接失败
    "safety check failed",
    "failed_precondition_error",
    "内容安全",
    "内容审核",
    "敏感内容",
)


_EXTRA_MARKERS: tuple[str, ...] = ()


def register_moderation_markers(markers: list[str] | tuple[str, ...]) -> None:
    """追加网关特有的审核拒绝特征（``[agent] moderation_markers``，ADR 0011）。"""
    global _EXTRA_MARKERS
    _EXTRA_MARKERS = tuple(
        dict.fromkeys(str(item).strip().lower() for item in markers if str(item).strip())
    )


def is_moderation_rejection(body: str) -> bool:
    text = (body or "").lower()
    return any(marker in text for marker in (*_MODERATION_MARKERS, *_EXTRA_MARKERS))


# context-too-long 的已知文案（各家网关不统一）。只认明确指向「输入太长/窗口」
# 的特征；429 限流（tpm exhausted）和 max_tokens 参数错误不是溢出，压缩救不了。
_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "context length exceeded",
    "maximum context length",
    "context window",
    "prompt is too long",
    "prompt too long",
    "input is too long",
    "input too long",
    "too many tokens",
    "token limit exceeded",
    "exceeds the maximum number of tokens",
    "exceeds the token limit",
    "request too large",
    "上下文过长",
    "上下文超出",
    "超出上下文",
    "输入过长",
    "超过最大长度",
)
_OVERFLOW_EXCLUSIONS = (
    "tpm", "rate limit", "rate_limit", "too many requests",
    "max_tokens", "max_completion_tokens",
)


def is_context_overflow(exc: BaseException | str | None) -> bool:
    """判断异常/错误文本是否为 context-too-long（压缩后重发可恢复）。

    loop 用法：``except ProviderError as exc: if is_context_overflow(exc):
    await compactor.compact(session, force=True); 重发一次``。
    HTTP 层已把命中的 4xx 抛成 ContextOverflowError，这里也认裸文本，
    方便 FallbackProvider 包裹后的复合错误信息仍可识别。
    """
    if isinstance(exc, ContextOverflowError):
        return True
    if exc is None:
        return False
    text = str(exc).lower()
    if any(marker in text for marker in _OVERFLOW_EXCLUSIONS):
        # max_tokens 出现在「prompt is too long: ... max_tokens」里时仍是溢出
        if "prompt is too long" not in text and "context" not in text:
            return False
    return any(marker in text for marker in _OVERFLOW_MARKERS)


# 可剥离重试的请求参数：网关不支持 thinking/reasoning/cache 等参数时回 400，
# 剥掉该参数重试一次即可，不必整回合失败或换模型。
_STRIPPABLE_PARAMS = (
    "thinking", "reasoning_effort", "cache_control", "prompt_cache",
    "parallel_tool_calls", "tool_choice", "stream_options",
)
_UNSUPPORTED_HINTS = (
    "unknown", "unrecognized", "unsupported", "not supported", "invalid",
    "extra inputs", "unexpected", "not allowed", "does not support",
    "不支持", "未知参数",
)


def unsupported_param(exc: BaseException | str | None) -> str | None:
    """参数类 400/422 里被点名的可剥离参数；不是这类错误返回 None。"""
    if exc is None or isinstance(exc, (ContentRejectedError, ContextOverflowError)):
        return None
    text = str(exc).lower()
    if not re.search(r"\b(400|422)\b", text):
        return None
    if not any(hint in text for hint in _UNSUPPORTED_HINTS):
        return None
    for param in _STRIPPABLE_PARAMS:
        if param in text:
            return param
    return None


def describe_error(exc: BaseException | None) -> str:
    """异常的可读描述。

    ``httpx.ReadTimeout`` 这类异常的 ``str()`` 是空串，直接记录会得到
    空白的错误信息（日志里就成了 ``"error": ""``），因此这里始终带上异常类型。
    """
    if exc is None:
        return "未知错误"
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    # 参数无法解析为 JSON 对象时的原因；非空时 Agent Loop 直接返回错误，不执行工具
    parse_error: str | None = None
    raw_arguments: str = ""


def parse_tool_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    """把 provider 返回的工具参数解析成 dict；失败返回 ``({}, 原因)``，不静默吞掉。

    常见失败：流式输出被截断（``max_tokens`` 用尽）导致 JSON 不完整，或模型给出
    非对象 JSON。空串/``None`` 视为无参数调用。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    value: Any = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            return {}, f"参数不是合法 JSON（{exc}）；可能是输出被截断"
    if not isinstance(value, dict):
        return {}, f"参数必须是 JSON 对象，实际是 {type(value).__name__}"
    return value, None


def make_tool_call(call_id: str, name: str, raw_arguments: Any) -> ToolCall:
    args, error = parse_tool_arguments(raw_arguments)
    raw_text = raw_arguments if isinstance(raw_arguments, str) else ""
    if error and not raw_text:
        try:
            raw_text = json.dumps(raw_arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            raw_text = str(raw_arguments)
    return ToolCall(
        id=call_id, name=name, args=args, parse_error=error, raw_arguments=raw_text if error else ""
    )


_FINISH_REASONS = {
    "stop": "end_turn",
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "tool_use": "tool_use",
    "length": "length",
    "max_tokens": "length",
    "content_filter": "content_filter",
    "refusal": "refusal",
    "pause_turn": "pause_turn",
}


def normalize_finish_reason(value: Any) -> str:
    """把各家的结束原因归一化；未知值原样返回（不吞掉新协议值）。"""
    if value is None:
        return ""
    raw = str(value).strip().lower()
    if not raw:
        return ""
    return _FINISH_REASONS.get(raw, raw)


@dataclass
class ModelReply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    # 归一化结束原因：end_turn / tool_use / length / content_filter / refusal / pause_turn
    finish_reason: str = ""
    # provider 原生推理块（如 Anthropic 的 thinking / redacted_thinking）。工具循环内
    # 必须原样回传；会话归档不保存（见 schema.models.Message.native_blocks）。
    native_blocks: list[dict[str, Any]] = field(default_factory=list)
    raw: Any = None
    # 真实模型名（响应体 model 字段优先，缺失时 provider 用配置的 model 补齐）
    # 与 provider 名分开记：provider 事件/成本统计按模型聚合，不能只记 provider 名
    model: str = ""
    provider: str = ""
    # 本次调用真实重试次数（HTTP 层 attempt-1；Fallback 切换再叠加）与总尝试数
    retries: int = 0
    attempts: int = 1


def provider_event_fields(
    reply: ModelReply | None,
    provider: Any = None,
    *,
    ok: bool = True,
    latency_ms: int = 0,
    error_class: str | None = None,
) -> dict[str, Any]:
    """provider 事件字段（供 loop 写 DailyLog.event("provider", **fields)）。

    model 记真实模型名而非 provider 名；retries 是真实重试计数；
    usage 原样透传（含 cache_creation_input_tokens 等 cache_write 字段，
    归一化由 metrics.normalize_usage/usage_extras 做）。
    """
    usage = dict(getattr(reply, "usage", None) or {})
    model = str(getattr(reply, "model", "") or "")
    provider_name = str(getattr(reply, "provider", "") or "")
    if provider is not None:
        model = model or str(getattr(provider, "last_model", "") or "") \
            or str(getattr(provider, "model", "") or "")
        provider_name = provider_name or str(getattr(provider, "name", "") or "")
    return {
        "model": model or provider_name or "-",
        "provider": provider_name or "-",
        "ok": ok,
        "latency_ms": int(latency_ms),
        "error_class": error_class,
        "retries": int(getattr(reply, "retries", 0) or 0),
        "attempts": int(getattr(reply, "attempts", 1) or 1),
        "usage": usage,
        # cache_write 单独透传一份，事件聚合不必再钻 usage 嵌套
        "tokens_cache_write": int(
            usage.get("cache_creation_input_tokens")
            or usage.get("cache_write_tokens")
            or usage.get("tokens_cache_write")
            or 0
        ),
    }


@dataclass(frozen=True)
class TurnCostEstimate:
    """一回合（或一步）的 token/成本估算。cost=None 表示未配置单价，不编造。"""

    model: str
    tokens_in: int
    tokens_out: int
    tokens_cached: int = 0
    tokens_cache_write: int = 0
    cost: float | None = None
    currency: str = ""
    partial: bool = False  # 只配了一侧单价时 cost 只是已知部分

    @property
    def tokens_total(self) -> int:
        return self.tokens_in + self.tokens_out

    def event_fields(self) -> dict[str, Any]:
        return {
            "estimate_model": self.model,
            "estimate_tokens_in": self.tokens_in,
            "estimate_tokens_out": self.tokens_out,
            "estimate_tokens_cached": self.tokens_cached,
            "estimate_tokens_cache_write": self.tokens_cache_write,
            "estimate_cost": self.cost,
            "estimate_currency": self.currency,
            "estimate_partial": self.partial,
        }


def _resolve_prices(prices: Any, model: str) -> dict[str, Any] | None:
    """单价来源统一解析：StatsConfig（price_for）/ dict / 带 models 的 dict。"""
    if prices is None:
        return None
    price_for = getattr(prices, "price_for", None)
    if callable(price_for):
        return price_for(model)
    if isinstance(prices, Mapping):
        merged = {
            key: float(value) for key, value in prices.items()
            if key in ("input_per_1k", "output_per_1k",
                       "cached_input_per_1k", "cache_write_per_1k")
            and isinstance(value, (int, float)) and not isinstance(value, bool)
            and value >= 0
        }
        models = prices.get("models")
        per_model = models.get(model) if isinstance(models, Mapping) and model else None
        if isinstance(per_model, Mapping):
            for key, value in per_model.items():
                if key in ("input_per_1k", "output_per_1k",
                           "cached_input_per_1k", "cache_write_per_1k") \
                        and isinstance(value, (int, float)) \
                        and not isinstance(value, bool) and value >= 0:
                    merged[key] = float(value)
        if not merged:
            return None
        currency = prices.get("currency")
        if currency:
            merged["currency"] = str(currency)
        return merged
    return None


def estimate_turn_cost(
    *,
    model: str = "",
    prices: Any = None,
    input_chars: int = 0,
    history_chars: int = 0,
    fixed_overhead_chars: int = 0,
    prompt_chars: int = 0,
    expected_output_tokens: int = 0,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    chars_per_token: float = 3.0,
    steps: int = 1,
) -> TurnCostEstimate:
    """估算一回合成本，供 loop 在调用前做预算预留/硬停判断。

    输入 token 按 (固定开销 + 历史 + 本轮 prompt) / chars_per_token 估算——
    固定开销（系统提示+工具定义）每步都重复发送，漏算它会系统性低估。
    steps>1 时按每步都带全量输入粗估（工具循环的保守上界）。
    prices 传 cfg.stats 或单价 dict；未配置单价时 cost=None（不编造）。
    """
    total_chars = max(0, int(input_chars or 0)) or (
        max(0, int(fixed_overhead_chars or 0))
        + max(0, int(history_chars or 0))
        + max(0, int(prompt_chars or 0))
    )
    per_step_in = math.ceil(total_chars / max(0.5, float(chars_per_token or 3.0)))
    steps = max(1, int(steps or 1))
    tokens_in = per_step_in * steps
    tokens_out = max(0, int(expected_output_tokens or 0)) * steps
    cached = min(tokens_in, max(0, int(cached_tokens or 0)))
    cache_write = max(0, int(cache_write_tokens or 0))
    resolved = _resolve_prices(prices, model)
    cost: float | None = None
    partial = False
    currency = ""
    if resolved:
        currency = str(resolved.get("currency") or "")
        parts = 0.0
        priced = False
        uncached = max(0, tokens_in - cached - cache_write)
        if "input_per_1k" in resolved:
            parts += uncached / 1000 * resolved["input_per_1k"]
            priced = True
            if "cached_input_per_1k" not in resolved:
                parts += cached / 1000 * resolved["input_per_1k"]
            if "cache_write_per_1k" not in resolved:
                parts += cache_write / 1000 * resolved["input_per_1k"]
        if "cached_input_per_1k" in resolved:
            parts += cached / 1000 * resolved["cached_input_per_1k"]
            priced = True
        if "cache_write_per_1k" in resolved:
            parts += cache_write / 1000 * resolved["cache_write_per_1k"]
            priced = True
        if "output_per_1k" in resolved:
            parts += tokens_out / 1000 * resolved["output_per_1k"]
            priced = True
        if priced:
            cost = round(parts, 6)
            partial = not ("input_per_1k" in resolved
                           and "output_per_1k" in resolved)
    return TurnCostEstimate(
        model=model, tokens_in=tokens_in, tokens_out=tokens_out,
        tokens_cached=cached, tokens_cache_write=cache_write,
        cost=cost, currency=currency, partial=partial,
    )


def reserve_turn_budget(
    estimate: TurnCostEstimate,
    *,
    spent_tokens: int = 0,
    spent_cost: float = 0.0,
    token_budget: int = 0,
    cost_budget: float = 0.0,
) -> dict[str, Any]:
    """预算预留判断：已花费 + 本回合估算是否超预算（0 = 不限）。

    返回 {allowed, reason, estimate...}；loop 据 allowed=False 硬停，
    reason 区分 token/cost。cost 未配置单价（None）时成本预算不拦截。
    """
    if token_budget and spent_tokens + estimate.tokens_total > token_budget:
        return {"allowed": False, "reason": "token_budget",
                **estimate.event_fields()}
    if cost_budget and estimate.cost is not None \
            and spent_cost + estimate.cost > cost_budget:
        return {"allowed": False, "reason": "cost_budget",
                **estimate.event_fields()}
    return {"allowed": True, "reason": "", **estimate.event_fields()}


class Provider(Protocol):
    name: str
    model: str

    async def complete(
        self, payload: dict[str, Any], on_delta: DeltaCallback | None = None
    ) -> ModelReply: ...


__all__ = [
    "ContentRejectedError",
    "ContextOverflowError",
    "DeltaCallback",
    "ModelReply",
    "Provider",
    "ProviderError",
    "ToolCall",
    "TurnCostEstimate",
    "describe_error",
    "estimate_turn_cost",
    "is_context_overflow",
    "is_moderation_rejection",
    "make_tool_call",
    "normalize_finish_reason",
    "parse_float_option",
    "parse_int_option",
    "parse_tool_arguments",
    "provider_event_fields",
    "register_moderation_markers",
    "reserve_turn_budget",
    "unsupported_param",
]
