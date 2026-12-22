"""Provider 共用的 HTTP 传输：重试、退避、错误分类、SSE 读取。

各家 provider 只负责「请求体怎么拼、响应怎么解析、流式事件怎么累积」，
重试策略与错误语义在这里只有一份：

- 网络错误、超时、429、5xx、响应无法解析：按 ``backoff_s * 2^(n-1)`` 退避重试；
- 其它 4xx：不重试；命中内容安全特征时抛 :class:`ContentRejectedError`；
- 流式已经向用户输出过文本后中断：不重放（会重复输出），直接报错；
- 流式事件里的错误（``StreamAccumulator.feed`` 抛 ``ProviderError``）：不重试。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from markbot.kernel.providers.base import (
    ContentRejectedError,
    ContextOverflowError,
    DeltaCallback,
    ModelReply,
    ProviderError,
    describe_error,
    is_context_overflow,
    is_moderation_rejection,
)

RETRYABLE_EXC = (httpx.TransportError, httpx.TimeoutException)
_logger = logging.getLogger("markbot.provider")

# 单次退避上限：再长就会让用户干等，也不如直接报错让人看到。
MAX_RETRY_DELAY_S = 60.0
# 限流窗口是按分钟算的（如 ``instance tpm exhausted``），2s/4s 的退避必然还在窗口内，
# 所以 429 至少等这么久；服务端给了 Retry-After 时以它为准。
RATE_LIMIT_MIN_DELAY_S = 10.0


class StreamAccumulator(Protocol):
    def feed(self, event: dict[str, Any]) -> str | None:
        """处理一条 SSE 事件，返回本次新增的可见文本（没有则 ``None``）。"""
        ...

    def result(self) -> ModelReply | None:
        """流结束后的完整回复；什么都没收到时返回 ``None``（按「模型返回为空」重试）。"""
        ...

    @property
    def finished(self) -> bool:
        """是否收到了协议级结束事件（finish_reason / message_stop）。

        连接被提前正常关闭时该值为 ``False``，已累积的内容不能当作完整回复。
        """
        ...


def _is_done_line(line: str) -> bool:
    """OpenAI 流式协议的结束标记行（``data: [DONE]``）。"""
    return line.startswith("data:") and line[5:].strip() == "[DONE]"


def sse_event(line: str) -> dict[str, Any] | None:
    """解析一行 SSE：返回事件 JSON；``[DONE]``、空行、非 data 行返回 ``None``。"""
    if not line or not line.startswith("data:"):
        return None
    chunk = line[5:].strip()
    if not chunk or chunk == "[DONE]":
        return None
    try:
        event = json.loads(chunk)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def int_items(value: Any) -> dict[str, int]:
    """usage 字典只保留整数项（各家都会混入嵌套结构）。"""
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, int) and not isinstance(v, bool)}


_CACHE_DETAIL_KEYS = ("prompt_tokens_details", "input_tokens_details")
_REASONING_DETAIL_KEYS = (
    ("completion_tokens_details", "reasoning_tokens"),
    ("output_tokens_details", "reasoning_tokens"),
    ("output_tokens_details", "thinking_tokens"),
)


_CACHE_WRITE_KEYS = (
    "cache_creation_input_tokens", "cache_write_tokens", "cache_creation_tokens",
    "cached_write_tokens", "tokens_cache_write",
)


def usage_items(value: Any) -> dict[str, int]:
    """``int_items`` + 拍平嵌套的缓存命中/写入数。

    OpenAI 兼容网关把缓存命中放在 ``prompt_tokens_details.cached_tokens``，
    缓存写入在同层的 ``cache_write_tokens`` 等字段；只保留顶层整数项会让
    ``tokens_cached`` / cache_write 恒为 0，缓存效果与成本都看不见。
    cache_write 统一归一到 ``cache_creation_input_tokens``（metrics 的口径），
    同时保留 ``cache_write_tokens`` 别名供事件透传。
    """
    items = int_items(value)
    if isinstance(value, dict):
        for key in _CACHE_DETAIL_KEYS:
            detail = value.get(key)
            if not isinstance(detail, dict):
                continue
            cached = detail.get("cached_tokens")
            if isinstance(cached, int) and not isinstance(cached, bool):
                items.setdefault("cached_tokens", cached)
            for write_key in _CACHE_WRITE_KEYS:
                written = detail.get(write_key)
                if isinstance(written, int) and not isinstance(written, bool):
                    items.setdefault("cache_creation_input_tokens", written)
                    items.setdefault("cache_write_tokens", written)
                    break
        # 顶层别名归一（Anthropic 顶层就是 cache_creation_input_tokens，已在 items）
        for write_key in _CACHE_WRITE_KEYS:
            written = items.get(write_key)
            if written:
                items.setdefault("cache_creation_input_tokens", written)
                items.setdefault("cache_write_tokens", written)
                break
        for key, field in _REASONING_DETAIL_KEYS:
            detail = value.get(key)
            if not isinstance(detail, dict):
                continue
            amount = detail.get(field)
            if isinstance(amount, int) and not isinstance(amount, bool):
                items.setdefault("reasoning_tokens", amount)
    return items


def _client_error(url: str, status: int, text: str, started: float | None = None) -> ProviderError:
    if started is None:
        _logger.error(
            "provider 请求被拒绝 url=%s status=%s body=%s", url, status, text[:300]
        )
    else:
        _logger.error(
            "provider 请求被拒绝 url=%s status=%s 耗时=%.1fs body=%s",
            url,
            status,
            time.monotonic() - started,
            text[:300],
        )
    detail = f"provider HTTP {status} url={url}: {text[:300]}"
    if is_moderation_rejection(text):
        return ContentRejectedError(detail)
    if is_context_overflow(text):
        return ContextOverflowError(detail)
    return ProviderError(detail)


def _retryable_status(status: int) -> bool:
    return status == 429 or status >= 500


def _retry_after(resp: httpx.Response) -> float | None:
    """读 ``Retry-After``（只认秒数形式）；没有或不合法时返回 ``None``。"""
    raw = resp.headers.get("retry-after", "").strip()
    if not raw:
        return None
    try:
        return max(0.0, min(float(raw), MAX_RETRY_DELAY_S))
    except ValueError:
        return None


async def _backoff(
    *, label: str, url: str, attempt: int, attempts: int, started: float, backoff_s: float,
    last_error: str, retry_after: float | None = None, min_delay_s: float = 0.0,
) -> bool:
    """记录失败；还有重试机会时等待并返回 True。"""
    elapsed = time.monotonic() - started
    if attempt >= attempts:
        _logger.error(
            "provider %s失败 url=%s 第 %d/%d 次 耗时=%.1fs 已放弃 错误=%s",
            label, url, attempt, attempts, elapsed, last_error,
        )
        return False
    delay = backoff_s * (2 ** (attempt - 1))
    if retry_after is not None:
        # 服务端明确要求等多久时以它为准
        delay = retry_after
    else:
        delay = max(delay, min_delay_s)
    delay = min(delay, MAX_RETRY_DELAY_S)
    _logger.warning(
        "provider %s失败 url=%s 第 %d/%d 次 耗时=%.1fs 将在 %.1fs 后重试 错误=%s",
        label, url, attempt, attempts, elapsed, delay, last_error,
    )
    if delay > 0:
        await asyncio.sleep(delay)
    return True


def _give_up(last_error: str, url: str, timeout_s: float, attempts: int) -> ProviderError:
    return ProviderError(
        f"{last_error} url={url} 超时设置={timeout_s:.0f}s 已尝试 {attempts} 次"
    )


async def post_json(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    parse: Callable[[Any], ModelReply],
    timeout_s: float,
    max_retries: int,
    backoff_s: float,
) -> ModelReply:
    """非流式请求；``parse`` 抛 ``ValueError`` / ``ProviderError`` 视为响应不可解析并重试。"""
    attempts = max(0, max_retries) + 1
    last_error = "provider 请求失败"
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        retry_after: float | None = None
        min_delay_s = 0.0
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
        except RETRYABLE_EXC as exc:
            last_error = describe_error(exc)
        else:
            if _retryable_status(resp.status_code):
                last_error = f"provider HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code == 429:
                    retry_after = _retry_after(resp)
                    min_delay_s = RATE_LIMIT_MIN_DELAY_S
            elif resp.status_code >= 400:
                raise _client_error(url, resp.status_code, resp.text, started)
            else:
                try:
                    reply = parse(resp.json())
                    reply.retries = attempt - 1
                    reply.attempts = attempt
                    return reply
                except ProviderError as exc:
                    # 审核拒绝/上下文溢出等语义明确的错误不重试、原样上抛
                    if isinstance(exc, (ContentRejectedError, ContextOverflowError)):
                        raise
                    last_error = f"provider 响应畸形: {describe_error(exc)}"
                except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
                    # 畸形 JSON / 结构与预期不符：统一成 ProviderError（重试后
                    # 由 _give_up 抛出），不让 AttributeError 等穿出 provider 边界
                    last_error = f"provider 响应畸形: {describe_error(exc)}"
        if not await _backoff(
            label="调用", url=url, attempt=attempt, attempts=attempts, started=started,
            backoff_s=backoff_s, last_error=last_error,
            retry_after=retry_after, min_delay_s=min_delay_s,
        ):
            break
    raise _give_up(last_error, url, timeout_s, attempts)


async def stream_sse(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    new_accumulator: Callable[[], StreamAccumulator],
    on_delta: DeltaCallback,
    timeout_s: float,
    max_retries: int,
    backoff_s: float,
) -> ModelReply:
    """SSE 流式请求：增量文本实时交给 ``on_delta``，结束后返回完整回复。"""
    attempts = max(0, max_retries) + 1
    last_error = "provider 请求失败"
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        acc = new_accumulator()
        emitted = False
        retry_after: float | None = None
        min_delay_s = 0.0
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                async with client.stream("POST", url, json=body, headers=headers) as resp:
                    if resp.status_code >= 400:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        if not _retryable_status(resp.status_code):
                            raise _client_error(url, resp.status_code, raw)
                        last_error = f"provider HTTP {resp.status_code} url={url}: {raw[:300]}"
                        if resp.status_code == 429:
                            retry_after = _retry_after(resp)
                            min_delay_s = RATE_LIMIT_MIN_DELAY_S
                    else:
                        saw_done = False
                        async for line in resp.aiter_lines():
                            if _is_done_line(line):
                                saw_done = True
                                continue
                            event = sse_event(line)
                            if event is None:
                                if line.startswith("data:") and line[5:].strip():
                                    # data 行不是合法 JSON 对象：畸形响应，
                                    # 不能静默跳过后把残缺流当完整回复
                                    raise ProviderError(
                                        "provider 流式响应畸形: data 行不是合法 JSON 对象"
                                    )
                                continue
                            try:
                                text = acc.feed(event)
                            except ProviderError:
                                raise
                            except (
                                TypeError,
                                AttributeError,
                                KeyError,
                                IndexError,
                                ValueError,
                            ) as exc:
                                raise ProviderError(
                                    f"provider 流式响应畸形: {describe_error(exc)}"
                                ) from exc
                            if text:
                                emitted = True
                                on_delta(text)
                        reply = acc.result()
                        if reply is not None:
                            if saw_done or acc.finished:
                                reply.retries = attempt - 1
                                reply.attempts = attempt
                                return reply
                            # 连接正常关闭但没有结束事件：内容可能被服务端截断，
                            # 不能当成完整回复交给用户
                            if emitted:
                                raise ProviderError(
                                    "流式输出不完整：连接在结束事件前关闭，已输出内容无法重放"
                                )
                            last_error = "流式输出不完整：缺少结束事件"
                        else:
                            last_error = "模型返回为空"
        except RETRYABLE_EXC as exc:
            if emitted:
                raise ProviderError(
                    f"流式输出中断：{describe_error(exc)}（已输出内容无法重放）"
                ) from exc
            last_error = describe_error(exc)
        if not await _backoff(
            label="流式调用", url=url, attempt=attempt, attempts=attempts, started=started,
            backoff_s=backoff_s, last_error=last_error,
            retry_after=retry_after, min_delay_s=min_delay_s,
        ):
            break
    raise _give_up(last_error, url, timeout_s, attempts)


def stream_error(error: Any) -> ProviderError:
    message = error.get("message") if isinstance(error, dict) else str(error)
    detail = f"provider 流式错误: {message or error}"
    if is_context_overflow(detail):
        return ContextOverflowError(detail)
    if is_moderation_rejection(detail):
        return ContentRejectedError(detail)
    return ProviderError(detail)


__all__ = [
    "RETRYABLE_EXC",
    "StreamAccumulator",
    "int_items",
    "post_json",
    "sse_event",
    "stream_error",
    "stream_sse",
    "usage_items",
]
