"""原生 agent 模型适配：ModelProfile、推理块回传、finish_reason、缓存与用量口径。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from markbot.kernel.config import Config, load_config
from markbot.kernel.context import ContextBuilder
from markbot.kernel.metrics import Metrics, add_usage, normalize_usage, usage_extras
from markbot.kernel.model_profile import resolve_model_profile
from markbot.kernel.providers import anthropic, openai_compat
from markbot.kernel.providers.anthropic import AnthropicProvider, _AnthropicStream
from markbot.kernel.providers.base import ModelReply, ProviderError, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.providers.http import usage_items
from markbot.kernel.providers.openai_compat import OpenAICompatProvider, _OpenAIStream
from markbot.kernel.runtime_view import (
    DEFAULT_GUARDRAILS,
    DEFAULT_SYSTEM_PROMPT,
    MINIMAL_GUARDRAILS,
    MINIMAL_SYSTEM_PROMPT,
    SkillIndex,
    Strategy,
)
from markbot.kernel.session import Session


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(
        learned_dir=None,
        entries={},
        strategy=Strategy(system_prompt=DEFAULT_SYSTEM_PROMPT, guardrails="guard"),
        skills=SkillIndex(),
    )


# ------------------------------------------------------------ ModelProfile


def test_profile_auto_style_and_explicit_overrides():
    cfg = Config()
    cfg.agent.model = "claude-sonnet-4-5"
    cfg.agent.api_key = "k"
    assert resolve_model_profile(cfg).prompt_style == "minimal"
    assert resolve_model_profile(cfg, ScriptedProvider([])).prompt_style == "guided"

    cfg.agent.prompt_style = "guided"
    assert resolve_model_profile(cfg).prompt_style == "guided"

    cfg.agent.prompt_style = "bogus"
    with pytest.raises(ValueError):
        resolve_model_profile(cfg)

    cfg = Config()
    cfg.agent.provider = "echo"
    assert resolve_model_profile(cfg).prompt_style == "guided"


def test_profile_rejects_invalid_thinking():
    cfg = Config()
    cfg.agent.thinking = "sometimes"
    with pytest.raises(ValueError):
        resolve_model_profile(cfg)


def test_kernel_wires_minimal_profile(make_kernel, home, project):
    cfg = load_config(home=home, project_root=project)
    cfg.agent.prompt_style = "minimal"
    provider = ScriptedProvider([ModelReply(text="ok")])
    kernel = make_kernel(provider=provider, config=cfg)
    assert kernel.profile.prompt_style == "minimal"
    assert kernel.loop._cfg.prompt_style == "minimal"
    assert kernel.loop._context.prompt_style == "minimal"
    asyncio.run(kernel.run("hi", archive=False))
    system = provider.calls[0]["system"]
    assert MINIMAL_SYSTEM_PROMPT in system
    assert "工作方式" not in system


def test_real_model_hides_debug_tools_unless_explicit(make_kernel, home, project):
    cfg = load_config(home=home, project_root=project)
    provider = ScriptedProvider([ModelReply(text="ok")])
    kernel = make_kernel(provider=provider, config=cfg)
    # ScriptedProvider 属于离线 Provider：默认保留 echo 供自检/测试
    assert kernel.profile.debug_tools is True
    asyncio.run(kernel.run("hi", archive=False))
    names = [tool["name"] for tool in provider.calls[0]["tools"]]
    assert "echo" in names

    cfg.agent.expose_debug_tools = False
    provider = ScriptedProvider([ModelReply(text="ok")])
    kernel = make_kernel(provider=provider, config=cfg)
    assert kernel.profile.debug_tools is False
    asyncio.run(kernel.run("hi", archive=False))
    names = [tool["name"] for tool in provider.calls[0]["tools"]]
    assert "echo" not in names
    assert "read_file" in names


# ------------------------------------------------------------ usage 口径


def test_usage_extras_cover_cache_and_reasoning_tokens():
    anthropic_usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 50,
    }
    # 原有三字段口径不变，新增字段单独提供
    assert normalize_usage(anthropic_usage) == {
        "tokens_in": 100,
        "tokens_out": 20,
        "tokens_cached": 1000,
    }
    extra = usage_extras(anthropic_usage)
    assert extra["tokens_input_total"] == 1150
    assert extra["tokens_cache_write"] == 50

    openai_usage = {
        "prompt_tokens": 1100,
        "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 1000},
        "completion_tokens_details": {"reasoning_tokens": 300},
    }
    extra = usage_extras(openai_usage)
    assert extra["tokens_input_total"] == 1100  # prompt_tokens 已包含缓存命中
    assert extra["tokens_reasoning"] == 300
    # http 层把嵌套 reasoning 拍平，供 normalize/日志统一使用
    assert usage_items(openai_usage)["reasoning_tokens"] == 300
    assert usage_items(openai_usage)["cached_tokens"] == 1000

    total = {"tokens_in": 0}
    add_usage(total, anthropic_usage)
    assert total["tokens_input_total"] == 1150 and total["tokens_cached"] == 1000


def test_metrics_cache_hit_ratio():
    metrics = Metrics()
    metrics.observe(
        {
            "kind": "provider",
            "model": "m",
            "ok": True,
            "tokens_in": 100,
            "tokens_out": 10,
            "tokens_input_total": 1100,
            "tokens_cached": 900,
            "tokens_reasoning": 50,
        }
    )
    snap = metrics.snapshot()
    assert snap["prompt_cache_hit_ratio"] == round(900 / 1100, 4)
    assert snap["tokens"]["reasoning"] == 50
    assert "markbot_prompt_cache_hit_ratio" in metrics.prometheus()


# ------------------------------------------------------------ OpenAI 兼容


def test_openai_reasoning_roundtrip_and_finish_reason():
    reply = openai_compat._parse(
        {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "",
                        "reasoning_content": "先想",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "function": {"name": "echo", "arguments": '{"text": "x"}'},
                            }
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    )
    assert reply.finish_reason == "tool_use"
    assert reply.native_blocks == [
        {"type": "reasoning", "field": "reasoning_content", "text": "先想"}
    ]
    out = openai_compat._messages(
        {
            "messages": [
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "echo", "arguments": {"text": "x"}}],
                    "native_blocks": reply.native_blocks,
                },
            ]
        }
    )
    assistant = out[-1]
    assert assistant["reasoning_content"] == "先想"
    assert "native_blocks" not in assistant
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"text": "x"}'


def test_openai_stream_collects_reasoning_and_finish_reason():
    acc = _OpenAIStream()
    acc.feed({"choices": [{"delta": {"reasoning_content": "想"}}]})
    acc.feed({"choices": [{"delta": {"reasoning_content": "一下"}}]})
    acc.feed({"choices": [{"delta": {"content": "答"}}]})
    acc.feed({"choices": [{"delta": {}, "finish_reason": "length"}]})
    reply = acc.result()
    assert reply is not None
    assert reply.text == "答" and reply.finish_reason == "length"
    assert reply.native_blocks == [
        {"type": "reasoning", "field": "reasoning_content", "text": "想一下"}
    ]


def test_openai_provider_sends_reasoning_and_parallel_flags(monkeypatch):
    captured: dict = {}

    async def fake_post(url, body, headers, **kwargs):
        captured["body"] = body
        return ModelReply(text="ok")

    monkeypatch.setattr(openai_compat, "post_json", fake_post)
    provider = OpenAICompatProvider(
        api_key="k", model="m", reasoning_effort="high", parallel_tool_calls=False
    )
    asyncio.run(
        provider.complete(
            {
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"name": "t", "input_schema": {"type": "object"}}],
            }
        )
    )
    body = captured["body"]
    assert body["reasoning_effort"] == "high"
    assert body["parallel_tool_calls"] is False


# ------------------------------------------------------------ Anthropic


def test_anthropic_thinking_blocks_roundtrip():
    reply = anthropic._parse(
        {
            "content": [
                {"type": "thinking", "thinking": "思路", "signature": "sig"},
                {"type": "redacted_thinking", "data": "blob"},
                {"type": "text", "text": "答"},
                {"type": "tool_use", "id": "c1", "name": "echo", "input": {"text": "x"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 10},
        }
    )
    assert reply.finish_reason == "tool_use"
    assert reply.native_blocks == [
        {"type": "thinking", "thinking": "思路", "signature": "sig"},
        {"type": "redacted_thinking", "data": "blob"},
    ]
    out = anthropic._messages(
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "答",
                "tool_calls": [{"id": "c1", "name": "echo", "arguments": {"text": "x"}}],
                "native_blocks": reply.native_blocks,
            },
            {"role": "tool", "tool_call_id": "c1", "content": "x"},
        ]
    )
    blocks = out[1]["content"]
    assert [block["type"] for block in blocks] == [
        "thinking",
        "redacted_thinking",
        "text",
        "tool_use",
    ]
    assert blocks[0]["signature"] == "sig" and blocks[1]["data"] == "blob"


def test_anthropic_stream_collects_thinking_and_stop_reason():
    acc = _AnthropicStream()
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "想"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig"},
        },
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "答"},
        },
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ]
    for event in events:
        acc.feed(event)
    reply = acc.result()
    assert reply is not None and reply.text == "答"
    assert reply.finish_reason == "end_turn"
    assert reply.native_blocks == [
        {"type": "thinking", "thinking": "想", "signature": "sig"}
    ]


def test_anthropic_thinking_and_cache_request(monkeypatch):
    captured: dict = {}

    async def fake_post(url, body, headers, **kwargs):
        captured["body"] = body
        return ModelReply(text="ok")

    monkeypatch.setattr(anthropic, "post_json", fake_post)
    provider = AnthropicProvider(
        api_key="k",
        model="m",
        max_tokens=4096,
        thinking="enabled",
        thinking_budget_tokens=2048,
        prompt_cache=True,
    )
    asyncio.run(
        provider.complete(
            {
                "system": "stable\n\ndynamic",
                "system_blocks": [
                    {"text": "stable", "cache": True},
                    {"text": "dynamic", "cache": False},
                ],
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"name": "t", "input_schema": {"type": "object"}}],
            }
        )
    )
    body = captured["body"]
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in body["system"][1]
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    last = body["messages"][-1]["content"]
    assert last[-1]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_thinking_without_room_is_rejected():
    with pytest.raises(ProviderError):
        AnthropicProvider(
            api_key="k", model="m", max_tokens=1024, thinking="enabled"
        )
    with pytest.raises(ProviderError):
        AnthropicProvider(
            api_key="k",
            model="m",
            max_tokens=4096,
            thinking="enabled",
            thinking_budget_tokens=4096,
        )


# ------------------------------------------------------------ AgentLoop


def test_loop_reports_truncation_and_filtered_finish(make_kernel):
    kernel = make_kernel(
        [ModelReply(text="部分回答", finish_reason="length")]
    )
    result = asyncio.run(kernel.run("hi", archive=False))
    assert result.stopped_reason == "truncated"
    assert result.text.startswith("部分回答")
    assert "max_tokens" in result.text

    kernel = make_kernel([ModelReply(text="", finish_reason="content_filter")])
    result = asyncio.run(kernel.run("hi", archive=False))
    assert result.stopped_reason == "filtered"
    assert result.error


def test_loop_roundtrips_native_blocks_without_persisting(make_kernel):
    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[ToolCall(id="c1", name="echo", args={"text": "hi"})],
                native_blocks=[
                    {"type": "thinking", "thinking": "secret-chain", "signature": "s"}
                ],
                finish_reason="tool_use",
            ),
            ModelReply(text="done"),
        ]
    )
    kernel = make_kernel(provider=provider)
    result = asyncio.run(kernel.run("do it", archive=False))
    assert result.stopped_reason == "completed"
    assistant = provider.calls[1]["messages"][1]
    assert assistant["native_blocks"] == [
        {"type": "thinking", "thinking": "secret-chain", "signature": "s"}
    ]
    events = json.dumps(
        [event.model_dump() for event in kernel.session.events], ensure_ascii=False
    )
    assert "secret-chain" not in events
    for path in (kernel.home / "logs").rglob("*.md"):
        assert "secret-chain" not in path.read_text(encoding="utf-8", errors="replace")

    # 审核遮蔽必须同时清掉原生块，否则被移除的推理仍会在下一轮回传
    kernel.session.redact_messages([1], "[占位]")
    assert kernel.session.messages[1].native_blocks == []


# ------------------------------------------------------------ 上下文组装


def test_minimal_prompt_and_stable_prefix():
    session = Session("修复", append_request=False)
    session.append_user("修复")
    minimal = ContextBuilder(
        _runtime(),
        budget_chars=100_000,
        environment=lambda session=None: "<env>now</env>",
        prompt_style="minimal",
    )
    payload = asyncio.run(minimal.build(session, []))
    assert MINIMAL_SYSTEM_PROMPT in payload["system"]
    assert "工作方式" not in payload["system"]
    assert "编码任务的工作方式" not in payload["system"]
    blocks = payload["system_blocks"]
    assert len(blocks) == 2 and blocks[0]["cache"] is True
    assert payload["system"].startswith(blocks[0]["text"])
    assert blocks[1]["cache"] is False and "<env>now</env>" in blocks[1]["text"]

    guided = ContextBuilder(
        _runtime(),
        budget_chars=100_000,
        environment=lambda session=None: "<env>now</env>",
        prompt_style="guided",
    )
    guided_payload = asyncio.run(guided.build(session, []))
    assert DEFAULT_SYSTEM_PROMPT in guided_payload["system"]
    assert "工作方式" in guided_payload["system"]


def test_minimal_prompt_uses_compact_guardrails_and_turn_budget():
    runtime = SimpleNamespace(
        learned_dir=None,
        entries={},
        strategy=Strategy(system_prompt=DEFAULT_SYSTEM_PROMPT, guardrails=DEFAULT_GUARDRAILS),
        skills=SkillIndex(),
    )

    def system_for(style: str) -> str:
        builder = ContextBuilder(
            runtime,
            budget_chars=100_000,
            environment=lambda session=None: "<env>now</env>",
            prompt_style=style,
            turn_budget_seconds=600,
        )
        session = Session("修复", append_request=False)
        session.append_user("修复")
        return asyncio.run(builder.build(session, []))["system"]

    minimal = system_for("minimal")
    assert MINIMAL_GUARDRAILS in minimal
    assert DEFAULT_GUARDRAILS not in minimal
    assert "工具失败时如实报告错误" not in minimal
    assert "<budget>" in minimal and "600s" in minimal

    guided = system_for("guided")
    assert DEFAULT_GUARDRAILS in guided
    assert "<budget>" in guided and "600s" in guided


def test_history_dedupe_is_opt_in(tmp_path):
    session = Session("q", append_request=False)
    session.append_user("q")
    result = SimpleNamespace(content="X" * 600, is_error=False, details={})
    for index in range(1, 3):
        call = SimpleNamespace(id=f"c{index}", name="read_file", args={"path": "a.txt"})
        session.append_assistant("", tool_calls=[call])
        session.append_tool_results([call], [result])

    plain = ContextBuilder(
        _runtime(), budget_chars=100_000, environment=lambda session=None: ""
    )
    messages = asyncio.run(plain.build(session, []))["messages"]
    tool_contents = [m["content"] for m in messages if m["role"] == "tool"]
    assert tool_contents == ["X" * 600, "X" * 600]

    deduped = ContextBuilder(
        _runtime(),
        budget_chars=100_000,
        environment=lambda session=None: "",
        history_dedupe=True,
    )
    messages = asyncio.run(deduped.build(session, []))["messages"]
    tool_contents = [m["content"] for m in messages if m["role"] == "tool"]
    assert "后面被重新读取过" in tool_contents[0]
    assert tool_contents[1] == "X" * 600
