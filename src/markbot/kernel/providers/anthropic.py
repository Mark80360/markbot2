"""Anthropic Messages Provider。"""

from __future__ import annotations

import logging
from typing import Any

from markbot.api.media import image_block
from markbot.kernel.providers.base import (
    DeltaCallback,
    ModelReply,
    ProviderError,
    ToolCall,
    make_tool_call,
    normalize_finish_reason,
    parse_float_option,
    parse_int_option,
    unsupported_param,
)
from markbot.kernel.providers.http import (
    post_json,
    sse_event,
    stream_error,
    stream_sse,
    usage_items,
)

logger = logging.getLogger("markbot.provider")


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com",
        max_tokens: int = 4096,
        timeout_s: float = 120.0,
        max_retries: int = 2,
        retry_backoff_s: float = 2.0,
        version: str = "2023-06-01",
        prompt_cache: bool = False,
        thinking: str = "off",
        thinking_budget_tokens: int = 0,
        parallel_tool_calls: bool = True,
        temperature: float | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_tokens = parse_int_option(max_tokens, "max_tokens", minimum=1)
        self.timeout_s = parse_float_option(timeout_s, "request_timeout_s", minimum=0.0)
        self.max_retries = parse_int_option(max_retries, "max_retries", minimum=0)
        self.retry_backoff_s = parse_float_option(
            retry_backoff_s, "retry_backoff_s", minimum=0.0
        )
        self.version = version
        self.temperature = (
            None if temperature is None
            else parse_float_option(temperature, "temperature")
        )
        # 提示缓存（ADR 0013）：工具定义与系统提示加 cache_control 断点。第三方兼容网关可能
        # 不认这个字段，所以默认关闭，由工厂在官方接口时打开
        self.prompt_cache = prompt_cache
        self.thinking = str(thinking or "off").strip().lower()
        if self.thinking not in {"off", "enabled", "adaptive"}:
            raise ProviderError(
                f"未知 thinking 配置: {thinking!r}（可选 off | enabled | adaptive）"
            )
        budget = parse_int_option(
            thinking_budget_tokens or 0, "thinking_budget_tokens", minimum=0
        )
        if self.thinking == "enabled":
            if budget and budget < 1024:
                raise ProviderError("thinking_budget_tokens 不能小于 1024")
            if budget and budget >= self.max_tokens:
                raise ProviderError(
                    f"thinking_budget_tokens（{budget}）必须小于 max_tokens（{self.max_tokens}）"
                )
            if not budget and self.max_tokens <= 1024:
                raise ProviderError("启用 thinking 需要 max_tokens > 1024（为思考预算留空间）")
        self.thinking_budget_tokens = budget
        self.parallel_tool_calls = bool(parallel_tool_calls)
        # 网关不支持的参数（400 点名后剥离并记住）：set 经浅拷贝共享，
        # 路由 apply_decision 拷贝 provider 后学到的禁用项仍回写到共享实例
        self._disabled_params: set[str] = set()

    @property
    def _cache_on(self) -> bool:
        return self.prompt_cache and not (
            {"cache_control", "prompt_cache"} & self._disabled_params
        )

    def _build_body(self, payload: dict[str, Any]) -> dict[str, Any]:
        max_tokens = int(payload.get("max_tokens") or self.max_tokens)
        body: dict[str, Any] = {
            "model": self.model,
            # 探测请求会显式传小 max_tokens，避免为定位被拒内容而生成大段回复
            "max_tokens": max_tokens,
            "messages": _messages(payload.get("messages", [])),
        }
        thinking_field: dict[str, Any] | None = None
        if "thinking" not in self._disabled_params:
            thinking_field = self._thinking_field(max_tokens)
            if thinking_field is not None:
                body["thinking"] = thinking_field
        # Anthropic 不接受 thinking 与 temperature 同时出现（400）：实际发出 thinking 时省略温度
        if thinking_field is None and "temperature" not in self._disabled_params:
            temperature = payload.get("temperature", self.temperature)
            if temperature is not None:
                body["temperature"] = parse_float_option(temperature, "temperature")
        if payload.get("system"):
            blocks = payload.get("system_blocks")
            if self._cache_on and blocks:
                body["system"] = _system_blocks(blocks)
            elif self._cache_on:
                body["system"] = [
                    {
                        "type": "text",
                        "text": payload["system"],
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
            else:
                body["system"] = payload["system"]
        tools = payload.get("tools") or []
        if tools:
            body["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("input_schema", {"type": "object"}),
                }
                for tool in tools
            ]
            if self._cache_on:
                # 工具定义在请求最前面且很少变化：缓存断点放在最后一个工具上
                body["tools"][-1] = {**body["tools"][-1],
                                     "cache_control": {"type": "ephemeral"}}
            if not self.parallel_tool_calls and not (
                {"parallel_tool_calls", "tool_choice"} & self._disabled_params
            ):
                body["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        if self._cache_on and body["messages"]:
            # 把缓存断点推进到最近一条消息，长工具循环的下一轮可直接复用整个前缀
            _mark_last_message_cache(body["messages"])
        return body

    async def complete(
        self, payload: dict[str, Any], on_delta: DeltaCallback | None = None
    ) -> ModelReply:
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.version,
            "Content-Type": "application/json",
        }
        url = self.base_url + "/v1/messages"
        emitted = False

        def tracking(chunk: str) -> None:
            nonlocal emitted
            if chunk:
                emitted = True
            if on_delta is not None:
                on_delta(chunk)

        # 参数类 400（网关不支持 thinking/cache_control/tool_choice）：
        # 剥离被点名的参数重试一次，并记住禁用项，后续请求不再带它
        for attempt in range(2):
            body = self._build_body(payload)
            try:
                if on_delta is None:
                    reply = await post_json(
                        url, body, headers, parse=_parse,
                        timeout_s=self.timeout_s, max_retries=self.max_retries,
                        backoff_s=self.retry_backoff_s,
                    )
                else:
                    body["stream"] = True
                    reply = await stream_sse(
                        url, body, headers, new_accumulator=_AnthropicStream,
                        on_delta=tracking, timeout_s=self.timeout_s,
                        max_retries=self.max_retries,
                        backoff_s=self.retry_backoff_s,
                    )
            except ProviderError as exc:
                param = unsupported_param(exc)
                if attempt or emitted or not param or param in self._disabled_params:
                    raise
                self._disabled_params.add(param)
                logger.warning(
                    "provider %s 不支持参数 %s，剥离后重试一次: %s",
                    self.name, param, str(exc)[:200],
                )
                continue
            reply.model = reply.model or self.model
            reply.provider = reply.provider or self.name
            if attempt:
                reply.retries += 1
                reply.attempts += 1
            return reply
        raise ProviderError("provider 调用失败")  # pragma: no cover - 循环必返回或抛出

    def _thinking_field(self, max_tokens: int) -> dict[str, Any] | None:
        if self.thinking == "off":
            return None
        if self.thinking == "adaptive":
            return {"type": "adaptive"} if max_tokens > 1024 else None
        budget = self.thinking_budget_tokens or min(8192, max_tokens - 1024)
        if max_tokens <= 1024 or budget < 1024 or budget >= max_tokens:
            # 探测等极小 max_tokens 请求不可能容纳思考预算；仅此时省略
            return None
        return {"type": "enabled", "budget_tokens": budget}


def _system_blocks(blocks: list[Any]) -> list[dict[str, Any]]:
    """把 ContextBuilder 的分节转成 Anthropic system blocks（缓存断点随分节迁移）。"""
    out: list[dict[str, Any]] = []
    for part in blocks:
        if not isinstance(part, dict):
            continue
        text = str(part.get("text") or "").strip()
        if not text:
            continue
        block: dict[str, Any] = {"type": "text", "text": text}
        if part.get("cache"):
            block["cache_control"] = {"type": "ephemeral"}
        out.append(block)
    return out


def _mark_last_message_cache(messages: list[dict[str, Any]]) -> None:
    """给最近一条消息的最后一个块加缓存断点（调用方负责新增对象可安全修改）。"""
    if not messages:
        return
    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str) and content:
        last["content"] = [
            {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
        ]
    elif isinstance(content, list) and content and isinstance(content[-1], dict):
        content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}


def _blocks(text: str, paths: list[str]) -> list[dict[str, Any]]:
    """文本 + 图片 -> Messages API 内容块；读取失败的图片改为文字说明。"""
    blocks: list[dict[str, Any]] = []
    notes: list[str] = []
    for path in paths:
        block = image_block(path)
        if block is None:
            notes.append(f"[图片 {path} 无法读取]")
            continue
        kind, data = block
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}})
    text = "\n".join(part for part in (text, *notes) if part)
    return [{"type": "text", "text": text or "（图片）"}, *blocks]


def _messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "system":
            continue
        if role == "assistant" and (msg.get("tool_calls") or _thinking_blocks(msg)):
            blocks: list[dict[str, Any]] = [*_thinking_blocks(msg)]
            if msg.get("content"):
                blocks.append({"type": "text", "text": msg["content"]})
            for call in msg.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call.get("arguments") or {},
                    }
                )
            out.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": msg.get("tool_call_id"),
                "content": (
                    _blocks(str(msg.get("content") or ""), list(msg["images"]))
                    if msg.get("images")
                    else msg.get("content", "")
                ),
                "is_error": bool(msg.get("is_error")),
            }
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif role == "user" and msg.get("images"):
            out.append({"role": "user", "content": _blocks(str(msg.get("content") or ""), list(msg["images"]))})
        else:
            out.append({"role": role, "content": msg.get("content", "")})
    return out


def _thinking_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    """还原 Anthropic 思考块（只接受协议定义的字段，避免把任意数据发回上游）。"""
    out: list[dict[str, Any]] = []
    for block in message.get("native_blocks") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "thinking":
            out.append(
                {
                    "type": "thinking",
                    "thinking": str(block.get("thinking") or ""),
                    "signature": str(block.get("signature") or ""),
                }
            )
        elif kind == "redacted_thinking":
            out.append({"type": "redacted_thinking", "data": str(block.get("data") or "")})
    return out


def _parse(data: dict[str, Any]) -> ModelReply:
    if not isinstance(data, dict):
        raise ProviderError("provider 响应畸形: 顶层不是 JSON 对象")
    content = data.get("content") or []
    if not isinstance(content, list):
        raise ProviderError("provider 响应畸形: content 不是数组")
    text_parts: list[str] = []
    calls: list[ToolCall] = []
    native: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            raise ProviderError("provider 响应畸形: content 元素不是对象")
        if block.get("type") == "text":
            text = block.get("text") or ""
            if not isinstance(text, str):
                raise ProviderError("provider 响应畸形: text 块不是字符串")
            text_parts.append(text)
        elif block.get("type") in {"thinking", "redacted_thinking"}:
            native.extend(_thinking_blocks({"native_blocks": [block]}))
        elif block.get("type") == "tool_use":
            calls.append(
                make_tool_call(
                    str(block.get("id") or ""),
                    str(block.get("name") or ""),
                    block.get("input"),
                )
            )
    usage = data.get("usage") or {}
    return ModelReply(
        text="".join(text_parts),
        tool_calls=calls,
        usage=usage_items(usage),
        model=str(data.get("model") or ""),
        provider="anthropic",
        finish_reason=normalize_finish_reason(data.get("stop_reason")),
        native_blocks=native,
        raw=data,
    )


class _AnthropicStream:
    """累积 Messages API 的流式事件：text_delta、tool_use 的 input_json_delta、usage。"""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.tools: dict[int, dict[str, str]] = {}
        self.native: dict[int, dict[str, Any]] = {}
        self.usage: dict[str, int] = {}
        self.stop_reason: str = ""
        self.model: str = ""
        # 收到 message_stop 才说明这是一条完整的流；连接提前关闭时保持 False
        self.finished = False

    @staticmethod
    def _index(event: dict[str, Any]) -> int:
        try:
            return int(event.get("index") or 0)
        except (TypeError, ValueError):
            return 0

    def feed(self, event: dict[str, Any]) -> str | None:
        kind = event.get("type")
        if kind == "error":
            raise stream_error(event.get("error"))
        if kind == "message_start":
            message = event.get("message") or {}
            self.model = str(message.get("model") or self.model)
            self.usage.update(usage_items(message.get("usage")))
        elif kind == "message_stop":
            self.finished = True
        elif kind == "message_delta":
            self.usage.update(usage_items(event.get("usage")))
            stop_reason = (event.get("delta") or {}).get("stop_reason")
            if stop_reason:
                self.stop_reason = str(stop_reason)
        elif kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self.tools[self._index(event)] = {
                    "id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""),
                    "json": "",
                }
            elif block.get("type") == "thinking":
                self.native[self._index(event)] = {
                    "type": "thinking",
                    "thinking": str(block.get("thinking") or ""),
                    "signature": str(block.get("signature") or ""),
                }
            elif block.get("type") == "redacted_thinking":
                self.native[self._index(event)] = {
                    "type": "redacted_thinking",
                    "data": str(block.get("data") or ""),
                }
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text = delta.get("text")
                if isinstance(text, str) and text:
                    self.text.append(text)
                    return text
            elif delta.get("type") == "input_json_delta":
                slot = self.tools.get(self._index(event))
                if slot is not None:
                    slot["json"] += str(delta.get("partial_json") or "")
            elif delta.get("type") == "thinking_delta":
                slot = self.native.get(self._index(event))
                if slot is not None and slot.get("type") == "thinking":
                    slot["thinking"] = str(slot.get("thinking") or "") + str(
                        delta.get("thinking") or ""
                    )
            elif delta.get("type") == "signature_delta":
                slot = self.native.get(self._index(event))
                if slot is not None and slot.get("type") == "thinking":
                    slot["signature"] = str(slot.get("signature") or "") + str(
                        delta.get("signature") or ""
                    )
        return None

    def result(self) -> ModelReply | None:
        if not self.text and not self.tools and not self.native:
            return None
        calls = [
            make_tool_call(slot["id"], slot["name"], slot["json"])
            for _, slot in sorted(self.tools.items())
        ]
        return ModelReply(
            text="".join(self.text),
            tool_calls=calls,
            usage=self.usage,
            model=self.model,
            provider="anthropic",
            finish_reason=normalize_finish_reason(self.stop_reason),
            native_blocks=[self.native[index] for index in sorted(self.native)],
        )


# 兼容旧引用
_sse_payload = sse_event












__all__ = ["AnthropicProvider"]
