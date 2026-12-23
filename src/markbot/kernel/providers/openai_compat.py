"""OpenAI 兼容 Chat Completions Provider。"""

from __future__ import annotations

import json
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


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        max_tokens: int = 4096,
        timeout_s: float = 120.0,
        max_retries: int = 2,
        retry_backoff_s: float = 2.0,
        reasoning_effort: str = "",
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
        self.reasoning_effort = str(reasoning_effort or "").strip()
        self.parallel_tool_calls = bool(parallel_tool_calls)
        self.temperature = (
            None if temperature is None
            else parse_float_option(temperature, "temperature")
        )
        # 部分第三方兼容网关不认 stream_options；400 提到它时自动降级并记住
        self._stream_usage = True
        # 网关不支持的参数（400 点名后剥离并记住）：set 经浅拷贝共享，
        # 路由 apply_decision 拷贝 provider 后学到的禁用项仍回写到共享实例
        self._disabled_params: set[str] = set()

    def _build_body(self, payload: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": _messages(payload),
            # 探测请求会显式传小 max_tokens，避免为定位被拒内容而生成大段回复
            "max_tokens": payload.get("max_tokens") or self.max_tokens,
        }
        tools = payload.get("tools") or []
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("input_schema", {"type": "object"}),
                    },
                }
                for tool in tools
            ]
            if not self.parallel_tool_calls \
                    and "parallel_tool_calls" not in self._disabled_params:
                body["parallel_tool_calls"] = False
        if self.reasoning_effort and "reasoning_effort" not in self._disabled_params:
            body["reasoning_effort"] = self.reasoning_effort
        if "temperature" not in self._disabled_params:
            # payload 里可显式覆盖（整理/压缩等结构化任务固定温度），否则用实例配置
            temperature = payload.get("temperature", self.temperature)
            if temperature is not None:
                body["temperature"] = parse_float_option(temperature, "temperature")
        return body

    async def complete(
        self, payload: dict[str, Any], on_delta: DeltaCallback | None = None
    ) -> ModelReply:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        url = self.base_url + "/chat/completions"
        emitted = False

        def tracking(chunk: str) -> None:
            nonlocal emitted
            if chunk:
                emitted = True
            if on_delta is not None:
                on_delta(chunk)

        # 参数类 400（网关不支持 reasoning_effort/parallel_tool_calls/
        # stream_options 等）：剥离被点名的参数重试一次，并记住禁用项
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
                    # 标准 OpenAI 兼容端点只有显式要求才会在流尾带 usage；
                    # 没有它缓存命中与成本都看不见
                    if self._stream_usage and "stream_options" not in self._disabled_params:
                        body["stream_options"] = {"include_usage": True}
                    reply = await stream_sse(
                        url, body, headers, new_accumulator=_OpenAIStream,
                        on_delta=tracking, timeout_s=self.timeout_s,
                        max_retries=self.max_retries,
                        backoff_s=self.retry_backoff_s,
                    )
            except ProviderError as exc:
                param = unsupported_param(exc)
                if param is None and self._stream_usage \
                        and "stream_options" in str(exc).lower():
                    param = "stream_options"  # 旧降级路径：文案未必带不支持提示词
                if attempt or emitted or not param or param in self._disabled_params:
                    raise
                self._disabled_params.add(param)
                if param == "stream_options":
                    self._stream_usage = False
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


def _image_parts(paths: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """图片 -> Chat Completions 的 image_url 片段；读取失败的路径单独返回，改用文字说明。"""
    parts: list[dict[str, Any]] = []
    failed: list[str] = []
    for path in paths:
        block = image_block(path)
        if block is None:
            failed.append(path)
            continue
        kind, data = block
        parts.append({"type": "image_url", "image_url": {"url": f"data:{kind};base64,{data}"}})
    return parts, failed


def _with_images(text: str, paths: list[str]) -> Any:
    parts, failed = _image_parts(paths)
    if failed:
        text = (text + "\n" + "\n".join(f"[图片 {path} 无法读取]" for path in failed)).strip()
    if not parts:
        return text
    return [{"type": "text", "text": text or "（图片）"}, *parts]


_REASONING_FIELDS = ("reasoning_content", "reasoning")


def _reasoning_blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    """从回复消息里提取推理文本；记录来源字段名，下一轮原样写回同一字段。"""
    blocks: list[dict[str, Any]] = []
    for field in _REASONING_FIELDS:
        value = message.get(field)
        if isinstance(value, str) and value:
            blocks.append({"type": "reasoning", "field": field, "text": value})
    return blocks


def _assistant_reasoning(message: dict[str, Any]) -> dict[str, str]:
    """把 native_blocks 里的推理块还原成 OpenAI 兼容消息字段（只认已知字段）。"""
    out: dict[str, str] = {}
    for block in message.get("native_blocks") or []:
        if not isinstance(block, dict) or block.get("type") != "reasoning":
            continue
        field = block.get("field")
        text = block.get("text")
        if field in _REASONING_FIELDS and isinstance(text, str) and text:
            out[field] = out.get(field, "") + text
    return out


def _messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    system = payload.get("system")
    if system:
        out.append({"role": "system", "content": system})
    # Chat Completions 的 tool 消息只能是文本：工具返回的图片在这一串 tool 消息之后
    # 以一条 user 消息补上（必须紧跟全部 tool 结果，否则调用/结果配对会被打断）
    pending: list[tuple[str, list[str]]] = []

    def flush() -> None:
        if not pending:
            return
        names = "、".join(dict.fromkeys(name for name, _ in pending))
        paths = [path for _, images in pending for path in images]
        content = _with_images(f"[工具 {names} 返回的图片]", paths)
        out.append({"role": "user", "content": content})
        pending.clear()

    for msg in payload.get("messages", []):
        role = msg.get("role")
        if role != "tool":
            flush()
        if role == "assistant":
            if msg.get("tool_calls"):
                assistant_content = msg.get("content") or None
            else:
                assistant_content = msg.get("content", "")
            assistant: dict[str, Any] = {
                "role": "assistant",
                "content": assistant_content,
            }
            if msg.get("tool_calls"):
                assistant["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for call in msg["tool_calls"]
                ]
            assistant.update(_assistant_reasoning(msg))
            out.append(assistant)
        elif role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.get("tool_call_id"),
                    "content": msg.get("content", ""),
                }
            )
            if msg.get("images"):
                pending.append((str(msg.get("name") or "tool"), list(msg["images"])))
        elif role == "user" and msg.get("images"):
            out.append({"role": "user", "content": _with_images(msg.get("content", ""), list(msg["images"]))})
        else:
            out.append({"role": role, "content": msg.get("content", "")})
    flush()
    return out


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # 部分兼容网关把正文拆成 parts
        parts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text")
        ]
        if parts:
            return "".join(parts)
    raise ProviderError(f"provider 响应畸形: message.content 类型 {type(content).__name__}")


def _parse(data: dict[str, Any]) -> ModelReply:
    if not isinstance(data, dict):
        raise ProviderError("provider 响应畸形: 顶层不是 JSON 对象")
    choices = data.get("choices") or []
    if not isinstance(choices, list):
        raise ProviderError("provider 响应畸形: choices 不是数组")
    if not choices:
        raise ProviderError("模型返回为空")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ProviderError("provider 响应畸形: choices[0] 不是对象")
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        raise ProviderError("provider 响应畸形: message 不是对象")
    calls: list[ToolCall] = []
    for raw in message.get("tool_calls") or []:
        if not isinstance(raw, dict):
            raise ProviderError("provider 响应畸形: tool_calls 元素不是对象")
        fn = raw.get("function") or {}
        if not isinstance(fn, dict):
            raise ProviderError("provider 响应畸形: tool_calls.function 不是对象")
        calls.append(
            make_tool_call(
                str(raw.get("id") or ""), str(fn.get("name") or ""), fn.get("arguments")
            )
        )
    usage = data.get("usage") or {}
    return ModelReply(
        text=_content_text(message.get("content")),
        tool_calls=calls,
        usage=usage_items(usage),
        model=str(data.get("model") or ""),
        provider="openai_compat",
        finish_reason=normalize_finish_reason(choice.get("finish_reason")),
        native_blocks=_reasoning_blocks(message),
        raw=data,
    )


class _OpenAIStream:
    """累积 Chat Completions 的流式增量：文本、按 index 拼接的工具调用、usage。"""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.tools: dict[int, dict[str, str]] = {}
        self.usage: dict[str, int] = {}
        self.reasoning: dict[str, list[str]] = {}
        self.finish_reason: str = ""
        self.model: str = ""
        # 收到 finish_reason 才说明这是一条完整的流；连接提前关闭时保持 False
        self.finished = False

    def feed(self, event: dict[str, Any]) -> str | None:
        if event.get("model"):
            self.model = str(event["model"])
        if event.get("error"):
            raise stream_error(event["error"])
        if event.get("usage"):
            self.usage.update(usage_items(event["usage"]))
        choices = event.get("choices") or []
        if not choices:
            return None
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise ProviderError("provider 流式响应畸形: choices 不是对象数组")
        if choices[0].get("finish_reason"):
            self.finished = True
            self.finish_reason = str(choices[0]["finish_reason"])
        delta = choices[0].get("delta") or {}
        if not isinstance(delta, dict):
            raise ProviderError("provider 流式响应畸形: delta 不是对象")
        for field in _REASONING_FIELDS:
            reasoning = delta.get(field)
            if isinstance(reasoning, str) and reasoning:
                self.reasoning.setdefault(field, []).append(reasoning)
        for raw_call in delta.get("tool_calls") or []:
            if not isinstance(raw_call, dict):
                raise ProviderError("provider 流式响应畸形: tool_calls 元素不是对象")
            try:
                index = int(raw_call.get("index") or 0)
            except (TypeError, ValueError):
                index = 0
            slot = self.tools.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if raw_call.get("id"):
                slot["id"] = str(raw_call["id"])
            function = raw_call.get("function") or {}
            if function.get("name"):
                slot["name"] += str(function["name"])
            if function.get("arguments"):
                slot["arguments"] += str(function["arguments"])
        content = delta.get("content")
        if isinstance(content, str) and content:
            self.text.append(content)
            return content
        return None

    def result(self) -> ModelReply | None:
        if not self.text and not self.tools:
            if not self.reasoning:
                return None
        calls = [
            make_tool_call(slot["id"], slot["name"], slot["arguments"])
            for _, slot in sorted(self.tools.items())
        ]
        native: list[dict[str, Any]] = []
        for field in _REASONING_FIELDS:
            text = "".join(self.reasoning.get(field) or [])
            if text:
                native.append({"type": "reasoning", "field": field, "text": text})
        return ModelReply(
            text="".join(self.text),
            tool_calls=calls,
            usage=self.usage,
            model=self.model,
            provider="openai_compat",
            finish_reason=normalize_finish_reason(self.finish_reason),
            native_blocks=native,
        )


# 兼容旧引用
_stream_event = sse_event








__all__ = ["OpenAICompatProvider"]
