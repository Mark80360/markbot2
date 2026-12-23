"""Provider 工厂：按 config.toml 选择实现。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from markbot.kernel.config import Config, resolve_provider_kind, resolve_secret_ref
from markbot.kernel.model_profile import ModelProfile, resolve_model_profile
from markbot.kernel.providers.anthropic import AnthropicProvider
from markbot.kernel.providers.base import (
    ContentRejectedError,
    ContextOverflowError,
    ModelReply,
    Provider,
    ProviderError,
    ToolCall,
    TurnCostEstimate,
    estimate_turn_cost,
    is_context_overflow,
    parse_float_option,
    parse_int_option,
    provider_event_fields,
    register_moderation_markers,
    reserve_turn_budget,
)
from markbot.kernel.providers.echo import EchoProvider, ScriptedProvider
from markbot.kernel.providers.fallback import FallbackProvider
from markbot.kernel.providers.openai_compat import OpenAICompatProvider

logger = logging.getLogger("markbot.provider")

# 同一端点缺 key 时按目标 provider 选择环境变量/密钥名；不跨厂商回退
_PROVIDER_SECRET_ORDER: dict[str, tuple[str, ...]] = {
    "anthropic": ("ANTHROPIC_API_KEY", "MARKBOT_API_KEY"),
    "openai_compat": ("OPENAI_API_KEY", "MARKBOT_API_KEY"),
}


def _safe_int_option(value: Any, name: str, default: int, *, minimum: int) -> int:
    try:
        return parse_int_option(value, name, minimum=minimum)
    except ProviderError as exc:
        logger.warning("%s 配置无效，使用默认值 %s: %s", name, default, exc)
        return default


def _safe_float_option(
    value: Any, name: str, default: float, *, minimum: float
) -> float:
    try:
        return parse_float_option(value, name, minimum=minimum)
    except ProviderError as exc:
        logger.warning("%s 配置无效，使用默认值 %s: %s", name, default, exc)
        return default


def _circuit_settings(cfg: Config) -> tuple[int, float]:
    agent = getattr(cfg, "agent", None)
    failures = _safe_int_option(
        getattr(agent, "circuit_failures", 3) or 3,
        "circuit_failures", 3, minimum=1,
    )
    cooldown = _safe_float_option(
        getattr(agent, "circuit_cooldown_s", 300) or 300,
        "circuit_cooldown_s", 300.0, minimum=0.0,
    )
    return failures, cooldown


def _secret_for_kind(kind: str, secrets: Mapping[str, str]) -> str:
    for name in _PROVIDER_SECRET_ORDER.get(_provider_alias(kind), ()):
        value = secrets.get(name)
        if value:
            return str(value)
    return ""


def _profile_for_kind(cfg: Config, kind: str) -> ModelProfile:
    """解析目标 provider 的模型能力档案；跨协议角色不继承主模型厂商特有参数。"""
    try:
        profile = resolve_model_profile(cfg)
    except (TypeError, ValueError) as exc:
        raise ProviderError(f"模型配置无效: {exc}") from exc
    target = _provider_alias(kind)
    if _provider_alias(profile.provider) == target:
        return profile
    return replace(
        profile,
        provider=target,
        thinking="off",
        thinking_budget_tokens=0,
        reasoning_effort="",
    )


def build_provider(cfg: Config, secrets: dict[str, str] | None = None) -> Provider:
    """主模型 + 可选的 ``[[agent.fallbacks]]`` 备用模型（ADR 0010）。"""
    register_moderation_markers(list(getattr(cfg.agent, "moderation_markers", None) or []))
    primary = _build_primary(cfg, secrets)
    fallbacks = getattr(cfg.agent, "fallbacks", None) or []
    if not fallbacks or isinstance(primary, EchoProvider):
        return primary
    chain: list[tuple[str, Provider]] = [(f"{primary.name}:{cfg.agent.model}", primary)]
    for index, raw in enumerate(fallbacks):
        if not isinstance(raw, dict):
            continue
        try:
            provider, label = _build_fallback(cfg, secrets or cfg.secrets, raw)
        except ProviderError as exc:
            # 备用模型配置错误不影响主模型
            logger.warning(
                "备用模型 #%d 配置无效，已忽略: %s", index + 1, exc
            )
            continue
        chain.append((label, provider))
    if len(chain) == 1:
        return primary
    failure_threshold, cooldown_s = _circuit_settings(cfg)
    return FallbackProvider(
        chain,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
    )


ROLES = ("fast", "vision", "coder")


def _provider_alias(kind: str) -> str:
    kind = str(kind or "").strip().lower()
    return "openai_compat" if kind in {"openai", "openai_compat"} else kind


def build_role_providers(
    cfg: Config,
    secrets: dict[str, str] | None = None,
    *,
    primary: Provider | None = None,
) -> dict[str, Provider]:
    """``[agent.roles.<role>]`` -> provider（ADR 0011）。配置无效的角色记警告并跳过（回退主模型）。

    只写 ``model`` 时沿用主模型的 provider / base_url / api_key。一旦角色
    改了 provider 或 base_url（指向另一个端点），就不再继承主密钥——主
    密钥发给别的端点等于泄漏；此时必须显式写 ``api_key`` /
    ``api_key_secret``，否则该角色跳过并回退主模型。改 provider 时
    base_url 也不沿用主模型的（那是另一个协议的端点）。

    primary 给出时，fast/coder 等路由角色用 FallbackProvider 包裹：
    角色调用失败才回退 primary（事件记在 fallback_events / on_fallback），
    路由选中的便宜模型挂掉不再整回合失败。vision 不包裹——主模型未必能看图，
    静默回退会把图片任务变成无图回答。primary 缺省不包裹（旧行为），
    接线层应传 build_provider 的结果。
    """
    secrets = secrets or cfg.secrets
    out: dict[str, Provider] = {}
    roles = getattr(cfg.agent, "roles", None) or {}
    if resolve_provider_kind(cfg) in {"echo", "scripted"}:
        return out
    main_kind = _provider_alias(resolve_provider_kind(cfg))
    _defaults = {
        "anthropic": "https://api.anthropic.com",
        "openai_compat": "https://api.openai.com/v1",
    }
    main_base = str(cfg.agent.base_url or "").strip().rstrip("/") or _defaults.get(main_kind, "")
    for role, raw in roles.items():
        if not isinstance(raw, dict) or not raw.get("model"):
            continue
        role_kind = _provider_alias(str(raw.get("provider") or "")) or main_kind
        role_base = str(raw.get("base_url") or "").strip().rstrip("/")
        endpoint_changed = role_kind != main_kind or bool(role_base and role_base != main_base)
        merged = {
            # 主模型 provider 留空（按模型名自动推断）时，角色沿用主模型协议而不是按角色模型名再猜
            "provider": cfg.agent.provider or main_kind,
            "base_url": cfg.agent.base_url,
            "api_key": "" if endpoint_changed else cfg.agent.api_key,
        }
        if role_kind != main_kind and not role_base:
            merged["base_url"] = ""  # 用新 provider 的默认端点
        merged.update({key: value for key, value in raw.items() if value not in (None, "")})
        if endpoint_changed and not raw.get("api_key") and not raw.get("api_key_secret"):
            merged["api_key"] = ""
        if not endpoint_changed and not merged.get("api_key") and not merged.get("api_key_secret"):
            # 主模型 key 可能来自 [secrets]：按目标 provider 选同名密钥，不跨厂商借用
            found = _secret_for_kind(role_kind, secrets)
            if found:
                merged["api_key"] = found
        try:
            provider, _ = _build_fallback(cfg, secrets, merged)
        except ProviderError as exc:
            logger.warning("模型角色 %s 配置无效，回退主模型: %s", role, exc)
            continue
        if primary is not None and str(role) != "vision":
            provider = wrap_role_provider(str(role), provider, primary, cfg=cfg)
        out[str(role)] = provider
    return out


def _label(provider: Provider) -> str:
    name = str(getattr(provider, "name", "") or "provider")
    model = str(getattr(provider, "model", "") or "")
    return f"{name}:{model}" if model else name


def wrap_role_provider(
    role: str,
    provider: Provider,
    primary: Provider,
    *,
    cfg: Config | None = None,
    failure_threshold: int | None = None,
    cooldown_s: float | None = None,
) -> Provider:
    """把路由角色 provider 包成「角色失败 -> 回退 primary」的 FallbackProvider。

    已是 FallbackProvider 且链里已有 primary 时原样返回（不重复包裹）。
    回退事件在返回对象的 fallback_events 里，也可挂 on_fallback 回调写日志。
    """
    if provider is primary:
        return provider
    chain = getattr(provider, "_providers", None)
    if isinstance(chain, list) and any(child is primary for _, child in chain):
        return provider
    agent = getattr(cfg, "agent", None)
    threshold_default = getattr(agent, "circuit_failures", 3) or 3
    cooldown_default = getattr(agent, "circuit_cooldown_s", 300) or 300
    threshold = _safe_int_option(
        failure_threshold or threshold_default,
        "circuit_failures", 3, minimum=1,
    )
    cooldown = _safe_float_option(
        cooldown_s if cooldown_s is not None else cooldown_default,
        "circuit_cooldown_s", 300.0, minimum=0.0,
    )
    return FallbackProvider(
        [(f"role:{role}:{_label(provider)}", provider),
         (f"primary:{_label(primary)}", primary)],
        failure_threshold=threshold,
        cooldown_s=cooldown,
    )


def select_routed_provider(
    decision: Any,
    role_providers: Mapping[str, Provider],
    primary: Provider,
    *,
    cfg: Config | None = None,
) -> Provider:
    """按路由决策选 provider：角色命中则包裹回退 primary，未命中用 primary。

    loop 接线一行：``provider = select_routed_provider(decision,
    self._role_providers, self._provider, cfg=...)``，再 apply_decision。
    注意每回合新建 FallbackProvider 会丢熔断状态；长驻接线优先在
    build_role_providers(primary=...) 时包裹一次，本函数适合临时/测试路径。
    """
    role = getattr(decision, "role", None)
    provider = role_providers.get(role) if role else None
    if provider is None:
        return primary
    return wrap_role_provider(str(role), provider, primary, cfg=cfg)


def _build_fallback(
    cfg: Config, secrets: dict[str, str], raw: dict
) -> tuple[Provider, str]:
    model = str(raw.get("model") or "").strip()
    if not model:
        raise ProviderError("备用模型缺少 model")
    kind = str(raw.get("provider") or "").strip() or (
        "anthropic" if model.lower().startswith(("claude", "anthropic")) else "openai_compat"
    )
    key = resolve_secret_ref(raw.get("api_key") or "")
    # 显式 api_key_secret 优先且具有权威性：指定的 secret 缺失时不回落到继承/内联 key
    secret_name = str(raw.get("api_key_secret") or "").strip()
    if secret_name:
        key = resolve_secret_ref(secrets.get(secret_name, "") or "")
    agent = cfg.agent
    raw_temperature = raw.get("temperature")
    common = dict(
        api_key=key,
        model=model,
        max_tokens=parse_int_option(
            raw.get("max_tokens") or agent.max_tokens, "max_tokens", minimum=1
        ),
        timeout_s=parse_float_option(
            raw.get("request_timeout_s") or agent.request_timeout_s,
            "request_timeout_s", minimum=0.0,
        ),
        max_retries=parse_int_option(
            raw.get("max_retries", agent.max_retries), "max_retries", minimum=0
        ),
        retry_backoff_s=parse_float_option(
            raw.get("retry_backoff_s") or agent.retry_backoff_s,
            "retry_backoff_s", minimum=0.0,
        ),
        temperature=agent.temperature if raw_temperature is None else raw_temperature,
    )
    if not key:
        raise ProviderError(f"备用模型 {model} 缺少 api_key（api_key = \"env:NAME\" 或 api_key_secret）")
    # 与 primary 同口径注入 model_profile 参数（prompt_cache/thinking/
    # reasoning/parallel）：此前 role/fallback 构造不传这些，路由升降档
    # 对角色模型不生效、缓存也白白丢掉。raw 里显式写的同名字段优先于 profile。
    # 跨协议角色只继承对目标 provider 有效的参数（见 _profile_for_kind）。
    profile = _profile_for_kind(cfg, kind)
    parallel = raw.get("parallel_tool_calls", raw.get("parallel_tools"))
    parallel = profile.parallel_tool_calls if parallel is None else bool(parallel)
    if kind == "anthropic":
        base_url = str(raw.get("base_url") or "https://api.anthropic.com")
        cache_raw = raw.get("prompt_cache", getattr(agent, "prompt_cache", "auto"))
        if isinstance(cache_raw, bool):
            prompt_cache = cache_raw
        else:
            cache = str(cache_raw or "auto").strip().lower()
            prompt_cache = cache in {"true", "1", "yes", "on"} or (
                cache == "auto" and "api.anthropic.com" in base_url
            )
        thinking = str(raw.get("thinking") or profile.thinking or "off").strip().lower()
        budget = parse_int_option(
            raw.get("thinking_budget_tokens") or profile.thinking_budget_tokens or 0,
            "thinking_budget_tokens", minimum=0,
        )
        max_tokens = int(common["max_tokens"])
        if thinking == "enabled":
            # 角色 max_tokens 可能比主模型小：预算装不下时钳制/关闭，
            # 不让整个角色因 profile 继承被跳过
            if max_tokens <= 1024:
                thinking = "off"
            elif budget >= max_tokens or (budget and budget < 1024):
                budget = max(1024, max_tokens // 2)
        provider: Provider = AnthropicProvider(
            base_url=base_url,
            prompt_cache=prompt_cache,
            thinking=thinking,
            thinking_budget_tokens=budget,
            parallel_tool_calls=parallel,
            **common,
        )
    elif kind in {"openai", "openai_compat"}:
        provider = OpenAICompatProvider(
            base_url=str(raw.get("base_url") or "https://api.openai.com/v1"),
            reasoning_effort=str(
                raw.get("reasoning_effort") or profile.reasoning_effort or ""),
            parallel_tool_calls=parallel,
            **common,
        )
    else:
        raise ProviderError(f"未知 provider: {kind}")
    return provider, f"{kind}:{model}"


def _build_primary(cfg: Config, secrets: dict[str, str] | None = None) -> Provider:
    secrets = secrets or cfg.secrets
    model = cfg.agent.model
    kind = resolve_provider_kind(cfg)
    if kind in {"echo", "scripted"}:
        return EchoProvider()
    if kind == "anthropic":
        key = (
            cfg.agent.api_key
            or secrets.get("ANTHROPIC_API_KEY")
            or secrets.get("MARKBOT_API_KEY")
            or ""
        )
        if not key:
            raise ProviderError("缺少 api_key（[agent] api_key 或 [secrets] ANTHROPIC_API_KEY）")
        base = cfg.agent.base_url or "https://api.anthropic.com"
        cache = str(getattr(cfg.agent, "prompt_cache", "auto") or "auto").strip().lower()
        prompt_cache = cache in {"true", "1", "yes", "on"} or (
            cache == "auto" and "api.anthropic.com" in base
        )
        profile = _profile_for_kind(cfg, kind)
        return AnthropicProvider(
            prompt_cache=prompt_cache,
            thinking=profile.thinking,
            thinking_budget_tokens=profile.thinking_budget_tokens,
            parallel_tool_calls=profile.parallel_tool_calls,
            api_key=key,
            model=model,
            base_url=base,
            max_tokens=cfg.agent.max_tokens,
            timeout_s=cfg.agent.request_timeout_s,
            max_retries=cfg.agent.max_retries,
            retry_backoff_s=cfg.agent.retry_backoff_s,
            temperature=cfg.agent.temperature,
        )
    if kind in {"openai", "openai_compat"}:
        key = (
            cfg.agent.api_key
            or secrets.get("OPENAI_API_KEY")
            or secrets.get("MARKBOT_API_KEY")
            or ""
        )
        if not key:
            raise ProviderError("缺少 api_key（[agent] api_key 或 [secrets] OPENAI_API_KEY）")
        base = cfg.agent.base_url or "https://api.openai.com/v1"
        profile = _profile_for_kind(cfg, kind)
        return OpenAICompatProvider(
            api_key=key,
            model=model,
            base_url=base,
            max_tokens=cfg.agent.max_tokens,
            timeout_s=cfg.agent.request_timeout_s,
            max_retries=cfg.agent.max_retries,
            retry_backoff_s=cfg.agent.retry_backoff_s,
            reasoning_effort=profile.reasoning_effort,
            parallel_tool_calls=profile.parallel_tool_calls,
            temperature=cfg.agent.temperature,
        )
    raise ProviderError(f"未知 provider: {kind}")


__all__ = [
    "AnthropicProvider",
    "ContentRejectedError",
    "ContextOverflowError",
    "EchoProvider",
    "FallbackProvider",
    "ModelReply",
    "OpenAICompatProvider",
    "Provider",
    "ProviderError",
    "ScriptedProvider",
    "ToolCall",
    "TurnCostEstimate",
    "build_provider",
    "build_role_providers",
    "estimate_turn_cost",
    "is_context_overflow",
    "provider_event_fields",
    "reserve_turn_budget",
    "select_routed_provider",
    "wrap_role_provider",
]
