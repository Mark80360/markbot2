"""v2 provider 参数补齐 / 角色回退 / 参数剥离 / 事件与成本估算回归。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from markbot.kernel.config import Config, StatsConfig
from markbot.kernel.providers import (
    build_provider,
    build_role_providers,
    estimate_turn_cost,
    provider_event_fields,
    reserve_turn_budget,
    select_routed_provider,
    wrap_role_provider,
)
from markbot.kernel.providers.anthropic import AnthropicProvider
from markbot.kernel.providers.anthropic import _parse as anthropic_parse
from markbot.kernel.providers.base import (
    ContextOverflowError,
    ModelReply,
    ProviderError,
    is_context_overflow,
    unsupported_param,
)
from markbot.kernel.providers.fallback import FallbackProvider
from markbot.kernel.providers.http import usage_items
from markbot.kernel.providers.openai_compat import OpenAICompatProvider
from markbot.kernel.routing import route


def _cfg() -> Config:
    cfg = Config()
    cfg.agent.provider = "anthropic"
    cfg.agent.model = "claude-main"
    cfg.agent.api_key = "main-key"
    cfg.agent.thinking = "adaptive"
    cfg.agent.parallel_tool_calls = False
    cfg.agent.prompt_cache = "true"
    return cfg


def test_role_and_fallback_providers_get_profile_params():
    cfg = _cfg()
    cfg.agent.roles = {
        "fast": {"model": "claude-fast"},
        "coder": {
            "model": "gpt-x", "provider": "openai_compat",
            "base_url": "https://example.test/v1", "api_key": "k2",
            "reasoning_effort": "high",
        },
    }
    cfg.agent.fallbacks = [{"model": "claude-backup", "api_key": "k3"}]
    primary = build_provider(cfg)
    assert isinstance(primary, FallbackProvider)
    backup = primary._providers[1][1]
    assert isinstance(backup, AnthropicProvider)
    assert backup.thinking == "adaptive"
    assert backup.prompt_cache is True
    assert backup.parallel_tool_calls is False

    roles = build_role_providers(cfg)
    fast = roles["fast"]
    assert isinstance(fast, AnthropicProvider)
    assert fast.thinking == "adaptive"
    assert fast.prompt_cache is True
    assert fast.parallel_tool_calls is False
    coder = roles["coder"]
    assert isinstance(coder, OpenAICompatProvider)
    assert coder.reasoning_effort == "high"  # raw 显式值优先于 profile
    assert coder.parallel_tool_calls is False  # profile 继承


def test_role_different_endpoint_does_not_inherit_main_key():
    cfg = _cfg()
    cfg.agent.roles = {
        "coder": {
            "model": "gpt-x", "provider": "openai_compat",
            "base_url": "https://example.test/v1",
        },
    }
    # 改端点又没给 key：角色被跳过，不把主密钥发往别处
    assert build_role_providers(cfg) == {}


class _Stub:
    def __init__(self, name, model, *, fail=False):
        self.name = name
        self.model = model
        self.fail = fail
        self.calls = 0

    async def complete(self, payload, on_delta=None):
        self.calls += 1
        if self.fail:
            raise ProviderError("boom")
        return ModelReply(text="ok", model=self.model, provider=self.name,
                          usage={"input_tokens": 10, "output_tokens": 2})


def test_role_provider_wrapped_falls_back_to_primary():
    cfg = _cfg()
    cfg.agent.roles = {"fast": {"model": "claude-fast"}}
    primary = _Stub("anthropic", "claude-main")
    roles = build_role_providers(cfg, primary=primary)
    wrapped = roles["fast"]
    assert isinstance(wrapped, FallbackProvider)
    # 角色成功时不碰 primary
    # （真实 AnthropicProvider 无网络，这里换成 stub 验证包裹语义）
    stub_role = _Stub("anthropic", "claude-fast", fail=True)
    wrapped = wrap_role_provider("fast", stub_role, primary)
    events = []
    wrapped.on_fallback = events.append
    reply = asyncio.run(wrapped.complete({"messages": []}))
    assert reply.text == "ok"
    assert reply.model == "claude-main"
    assert reply.retries >= 1
    assert wrapped.last_model == "claude-main"
    assert wrapped.fallback_events and events
    assert events[0]["to_label"].startswith("primary:")


def test_select_routed_provider():
    primary = _Stub("anthropic", "main")
    fast = _Stub("anthropic", "fast", fail=True)
    decision = route("翻译：hello world", available_roles=("fast", "coder"))
    provider = select_routed_provider(decision, {"fast": fast}, primary)
    assert isinstance(provider, FallbackProvider)
    assert asyncio.run(provider.complete({"messages": []})).model == "main"
    # 未命中角色直接 primary
    decision = route("帮我写一首诗", available_roles=("fast",))
    assert select_routed_provider(decision, {"fast": fast}, primary) is primary


def test_unsupported_param_detection():
    assert unsupported_param(
        "provider HTTP 400: unknown parameter: reasoning_effort") == "reasoning_effort"
    assert unsupported_param(
        "provider HTTP 400: thinking: unsupported") == "thinking"
    assert unsupported_param("provider HTTP 500: reasoning_effort") is None
    assert unsupported_param("provider HTTP 400: invalid api key") is None


def test_openai_param_400_stripped_and_retried_once(monkeypatch):
    bodies = []

    async def fake_post(self, url, **kwargs):
        bodies.append(kwargs["json"])
        if "reasoning_effort" in kwargs["json"]:
            return httpx.Response(
                400, text='{"error":{"message":"unknown parameter: reasoning_effort"}}')
        return httpx.Response(200, json={
            "model": "gpt-real",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1,
                      "prompt_tokens_details": {"cached_tokens": 2,
                                                "cache_write_tokens": 3}},
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    provider = OpenAICompatProvider(
        api_key="k", model="gpt-x", reasoning_effort="high", retry_backoff_s=0)
    reply = asyncio.run(provider.complete({"messages": [{"role": "user", "content": "hi"}]}))
    assert reply.text == "ok"
    assert reply.model == "gpt-real"  # 真实模型名而非 provider 名
    assert reply.provider == "openai_compat"
    assert reply.retries == 1
    assert len(bodies) == 2 and "reasoning_effort" not in bodies[1]
    # cache_write 透传到 usage（归一口径 + 别名）
    assert reply.usage["cache_creation_input_tokens"] == 3
    assert reply.usage["cache_write_tokens"] == 3
    assert reply.usage["cached_tokens"] == 2
    # 记住禁用项：下一次请求不再带
    asyncio.run(provider.complete({"messages": []}))
    assert "reasoning_effort" not in bodies[-1]


def test_anthropic_cache_control_400_stripped(monkeypatch):
    bodies = []

    async def fake_post(self, url, **kwargs):
        bodies.append(kwargs["json"])
        if "cache_control" in str(kwargs["json"]):
            return httpx.Response(
                400, text='{"error":{"message":"cache_control: extra inputs not permitted"}}')
        return httpx.Response(200, json={
            "model": "claude-real",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 5, "output_tokens": 1,
                      "cache_creation_input_tokens": 7,
                      "cache_read_input_tokens": 2},
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    provider = AnthropicProvider(
        api_key="k", model="claude-x", prompt_cache=True, retry_backoff_s=0)
    reply = asyncio.run(provider.complete(
        {"system": "sys", "messages": [{"role": "user", "content": "hi"}]}))
    assert reply.text == "ok"
    assert reply.model == "claude-real"
    assert reply.usage["cache_creation_input_tokens"] == 7
    assert len(bodies) == 2 and "cache_control" not in str(bodies[1])


def test_retries_real_count_on_server_error(monkeypatch):
    calls = {"n": 0}

    async def fake_post(self, url, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(500, text="temporary")
        return httpx.Response(200, json={
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    provider = AnthropicProvider(
        api_key="k", model="claude-x", max_retries=2, retry_backoff_s=0)
    reply = asyncio.run(provider.complete({"messages": []}))
    assert reply.retries == 2
    assert reply.attempts == 3


def test_context_overflow_classification():
    assert is_context_overflow(ContextOverflowError("x"))
    assert is_context_overflow("provider HTTP 400: prompt is too long: 300000 tokens")
    assert is_context_overflow("context_length_exceeded")
    assert not is_context_overflow("provider HTTP 429: instance tpm exhausted")
    assert not is_context_overflow("provider HTTP 400: max_tokens too large")
    assert not is_context_overflow(None)


def test_provider_event_fields_real_model_and_cache_write():
    reply = ModelReply(
        text="ok", model="claude-real", provider="anthropic", retries=2, attempts=3,
        usage={"input_tokens": 10, "cache_creation_input_tokens": 4},
    )
    fields = provider_event_fields(reply)
    assert fields["model"] == "claude-real"
    assert fields["provider"] == "anthropic"
    assert fields["retries"] == 2
    assert fields["tokens_cache_write"] == 4


def test_usage_items_cache_write_nested():
    usage = usage_items({"prompt_tokens": 10, "prompt_tokens_details": {
        "cached_tokens": 2, "cache_write_tokens": 3}})
    assert usage["cached_tokens"] == 2
    assert usage["cache_creation_input_tokens"] == 3


def test_anthropic_parse_model_and_usage():
    reply = anthropic_parse({
        "model": "claude-real",
        "content": [{"type": "text", "text": "hi"}],
        "usage": {"input_tokens": 3, "cache_creation_input_tokens": 5},
    })
    assert reply.model == "claude-real"
    assert reply.usage["cache_write_tokens"] == 5


def test_estimate_turn_cost_includes_fixed_overhead():
    stats = StatsConfig(currency="CNY", input_per_1k=0.01, output_per_1k=0.03)
    stats.models = {"cheap": {"input_per_1k": 0.001, "output_per_1k": 0.002}}
    estimate = estimate_turn_cost(
        model="cheap", prices=stats, fixed_overhead_chars=16_831,
        history_chars=3_000, prompt_chars=169, expected_output_tokens=100,
    )
    # (16831+3000+169)/3 = 6667 输入 token，固定开销占大头不能漏
    assert estimate.tokens_in == 6667
    assert estimate.cost == pytest.approx(6667 / 1000 * 0.001 + 100 / 1000 * 0.002)
    assert estimate.currency == "CNY"
    # 未配置单价不编造
    assert estimate_turn_cost(model="x", prompt_chars=300).cost is None
    # 预算预留
    assert reserve_turn_budget(estimate, token_budget=100)["allowed"] is False
    assert reserve_turn_budget(estimate, cost_budget=0.001)["reason"] == "cost_budget"
    assert reserve_turn_budget(estimate)["allowed"] is True


# ------------------------------------------------------- P1-4 密钥选择 / P2-1 构造健壮性
def _secret_cfg(provider: str, model: str, secrets: dict[str, str]) -> Config:
    cfg = Config()
    cfg.agent.provider = provider
    cfg.agent.model = model
    cfg.agent.base_url = "https://gw.example.test/v1"
    cfg.secrets = dict(secrets)
    return cfg


def test_role_same_endpoint_picks_key_by_target_provider_kind():
    both = {
        "OPENAI_API_KEY": "sk-openai",
        "ANTHROPIC_API_KEY": "sk-anthropic",
        "MARKBOT_API_KEY": "sk-generic",
    }
    openai_cfg = _secret_cfg("openai_compat", "gpt-main", both)
    openai_cfg.agent.roles = {"fast": {"model": "gpt-fast"}}
    fast = build_role_providers(openai_cfg)["fast"]
    assert isinstance(fast, OpenAICompatProvider)
    assert fast.api_key == "sk-openai"

    claude_cfg = _secret_cfg("anthropic", "claude-main", both)
    claude_cfg.agent.base_url = ""
    claude_cfg.agent.roles = {"fast": {"model": "claude-fast"}}
    fast = build_role_providers(claude_cfg)["fast"]
    assert isinstance(fast, AnthropicProvider)
    assert fast.api_key == "sk-anthropic"


def test_role_cross_endpoint_without_explicit_key_is_skipped(caplog):
    cfg = _secret_cfg("openai_compat", "gpt-main", {"ANTHROPIC_API_KEY": "sk-anthropic"})
    cfg.agent.api_key = "sk-main"
    cfg.agent.roles = {
        "fast": {"model": "claude-fast", "provider": "anthropic"},
    }
    assert build_role_providers(cfg) == {}
    assert any("模型角色 fast 配置无效" in r.getMessage() for r in caplog.records)
    assert "sk-main" not in caplog.text and "sk-anthropic" not in caplog.text


def test_api_key_secret_takes_precedence_over_api_key(caplog):
    cfg = _secret_cfg("anthropic", "claude-main", {"FAST_KEY": "sk-explicit-secret"})
    cfg.agent.api_key = "sk-main"
    cfg.agent.roles = {"fast": {"model": "claude-fast", "api_key_secret": "FAST_KEY"}}
    cfg.agent.fallbacks = [{
        "model": "claude-backup",
        "api_key": "sk-inline",
        "api_key_secret": "FAST_KEY",
    }]
    roles = build_role_providers(cfg)
    assert roles["fast"].api_key == "sk-explicit-secret"
    primary = build_provider(cfg)
    assert isinstance(primary, FallbackProvider)
    backup = primary._providers[1][1]
    assert backup.api_key == "sk-explicit-secret"
    assert "sk-explicit-secret" not in caplog.text


def test_invalid_fallback_numeric_fields_are_skipped_with_warning(caplog):
    cfg = _secret_cfg("anthropic", "claude-main", {})
    cfg.agent.api_key = "sk-main"
    cfg.agent.fallbacks = [
        {"model": "claude-a", "api_key": "k", "max_tokens": "bad"},
        {"model": "claude-b", "api_key": "k", "request_timeout_s": "oops"},
        {"model": "claude-c", "api_key": "k", "max_retries": "many"},
        {"model": "claude-d", "api_key": "k", "retry_backoff_s": "soon"},
        {"model": "claude-e", "api_key": "k", "thinking_budget_tokens": "big"},
        {"model": "claude-ok", "api_key": "k", "max_tokens": 2048},
    ]
    chain = build_provider(cfg)
    assert isinstance(chain, FallbackProvider)
    backups = [child for label, child in chain._providers[1:]]
    assert len(backups) == 1
    assert backups[0].model == "claude-ok" and backups[0].max_tokens == 2048
    warnings = [r.getMessage() for r in caplog.records if "配置无效" in r.getMessage()]
    assert len(warnings) == 5


def test_invalid_role_numeric_fields_are_skipped_with_warning(caplog):
    cfg = _secret_cfg("anthropic", "claude-main", {})
    cfg.agent.api_key = "sk-main"
    cfg.agent.roles = {
        "fast": {"model": "claude-fast", "max_tokens": "bad"},
        "coder": {"model": "claude-coder", "thinking_budget_tokens": "bad"},
        "vision": {"model": "claude-vision", "max_tokens": 2048},
    }
    roles = build_role_providers(cfg)
    assert set(roles) == {"vision"}
    assert any("模型角色 fast 配置无效" in r.getMessage() for r in caplog.records)
    assert any("模型角色 coder 配置无效" in r.getMessage() for r in caplog.records)


def test_cross_protocol_role_does_not_inherit_vendor_profile_params():
    cfg = _secret_cfg("anthropic", "claude-main", {})
    cfg.agent.api_key = "sk-main"
    cfg.agent.thinking = "adaptive"
    cfg.agent.reasoning_effort = "high"
    cfg.agent.roles = {
        "coder": {
            "model": "gpt-x", "provider": "openai_compat",
            "base_url": "https://other.example.test/v1", "api_key": "sk-role",
        },
    }
    coder = build_role_providers(cfg)["coder"]
    assert isinstance(coder, OpenAICompatProvider)
    assert coder.reasoning_effort == ""

    cfg2 = _secret_cfg("openai_compat", "gpt-main", {})
    cfg2.agent.api_key = "sk-main"
    cfg2.agent.reasoning_effort = "high"
    cfg2.agent.fallbacks = [{
        "model": "claude-backup", "provider": "anthropic",
        "base_url": "https://api.anthropic.com", "api_key": "sk-backup",
    }]
    backup = build_provider(cfg2)._providers[1][1]
    assert isinstance(backup, AnthropicProvider)
    assert backup.thinking == "off"
    assert not hasattr(backup, "reasoning_effort")


def test_anthropic_thinking_omits_temperature_but_keeps_zero_when_off():
    messages = [{"role": "user", "content": "hi"}]
    thinking = AnthropicProvider(
        api_key="k", model="claude", max_tokens=4096,
        thinking="adaptive", temperature=0.6,
    )
    body = thinking._build_body({"messages": messages, "temperature": 0})
    assert body["thinking"] == {"type": "adaptive"}
    assert "temperature" not in body

    enabled = AnthropicProvider(
        api_key="k", model="claude", max_tokens=4096,
        thinking="enabled", thinking_budget_tokens=2048, temperature=0.6,
    )
    assert enabled._build_body({"messages": messages})["thinking"] == {
        "type": "enabled", "budget_tokens": 2048,
    }
    assert "temperature" not in enabled._build_body({"messages": messages})

    plain = AnthropicProvider(
        api_key="k", model="claude", max_tokens=4096, temperature=0,
    )
    assert plain._build_body({"messages": messages})["temperature"] == 0.0
    assert plain._build_body({"messages": messages, "temperature": 0})["temperature"] == 0.0
