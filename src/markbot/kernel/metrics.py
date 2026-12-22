"""运行指标：结构化事件的内存聚合，供 ``/metrics``、``markbot stats`` 与每日 token 上限使用（ADR 0011）。

事件来源是 :class:`markbot.kernel.daily_log.DailyLog.event`：每条事件同时追加到
``logs/events/YYYY-MM-DD.jsonl``（可用 jq / duckdb 分析），并交给这里聚合。

事件类型：

- ``turn``：一个回合结束（``stopped_reason``、``steps``、``tool_calls``、``duration_ms``、
  ``tokens_in``、``tokens_out``、``kind``=chat|cron|eval、``error_class``）；
- ``tool``：一次工具调用（``tool``、``ok``、``latency_ms``、``error_class``）；
- ``provider``：一次模型调用（``model``、``ok``、``latency_ms``、``tokens_in``、``tokens_out``、``error_class``）；
- ``routing``：一次模型路由决策（``route`` 为分布键，容错别名 ``tier``/``model``/
  ``selected_model``/``provider``/``decision``；或路由决策的
  ``routing_role``（None=主模型记 primary）+ ``routing_category``）；
- ``cache_hit``：一次缓存查询（``cache`` 为缓存名，容错别名 ``source``/``tool``；
  ``hit`` 缺省为真，``hit=false`` 记未命中；也接受 ``kind="cache_miss"``）；
- ``stagnation``：一次停滞检测命中（``reasons`` 列表或 ``reason`` 为类别，
  容错别名 ``type``/``detector``/``level``）；
- ``retry``：一次重试（可选 ``source``/``provider``/``tool``）。重试也可写在
  turn/tool/provider 事件的 ``retries``（或 ``retry_count``，或 ``attempts``-1）字段上，
  二者只选一种写法，避免重复计数；停滞同理（``stagnation`` 事件或 turn 的
  ``stagnation_count`` 字段，只选一种）。

以上新事件类型尚未写入时聚合容错为 0。token 字段在各家 provider 里名字不同，
统一由 :func:`normalize_usage` 归一化。
"""

from __future__ import annotations

import json
import threading
from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

EVENTS_DIR = "logs/events"
_IN_KEYS = ("input_tokens", "prompt_tokens")
_OUT_KEYS = ("output_tokens", "completion_tokens")
_CACHE_KEYS = ("cache_read_input_tokens", "cached_tokens")
DURATION_WINDOW = 1000


def _num(value: Any) -> float | None:
    """容错数值解析：bool/非数值/NaN/inf 返回 None（坏事件不拖垮报表）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if number == number and abs(number) != float("inf") else None


def _int(value: Any) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


def _rate(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def quantile(values: Iterable[float], q: float) -> float:
    """分位数（线性插值，numpy 默认口径）；空样本为 0.0。"""
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = min(1.0, max(0.0, q)) * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _latency(values: list[float]) -> dict[str, Any]:
    """延迟样本（毫秒）汇总：count/avg/p50/p95/max，空样本全 0。"""
    return {
        "count": len(values),
        "avg_ms": round(sum(values) / len(values), 1) if values else 0.0,
        "p50_ms": round(quantile(values, 0.5), 1),
        "p95_ms": round(quantile(values, 0.95), 1),
        "max_ms": round(max(values), 1) if values else 0.0,
    }


def _retries_of(event: dict[str, Any]) -> int:
    """单条事件声明的重试次数：retries > retry_count > attempts-1；retry 事件缺省 1。"""
    for key in ("retries", "retry_count"):
        value = _num(event.get(key))
        if value is not None:
            return max(0, int(value))
    attempts = _num(event.get("attempts"))
    if attempts is not None:
        return max(0, int(attempts) - 1)
    return 1 if event.get("kind") == "retry" else 0


def _first_str(event: dict[str, Any], *keys: str, default: str = "unknown") -> str:
    for key in keys:
        value = event.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return default


def _routing_key(event: dict[str, Any]) -> str:
    """路由分布键：route 优先；routing_role 为 None 表示走主模型，记 primary。"""
    if event.get("route"):
        return str(event["route"])
    if "routing_role" in event:
        return str(event["routing_role"] or "primary")
    return _first_str(event, "tier", "role", "model", "selected_model", "provider", "decision")


def _stagnation_reasons(event: dict[str, Any]) -> list[str]:
    """停滞类别：reasons 列表（repeat/failures/no_progress）优先，其次单值字段。"""
    reasons = event.get("reasons")
    if isinstance(reasons, (list, tuple)):
        cleaned = [str(item) for item in reasons if str(item).strip()]
        if cleaned:
            return cleaned
    return [_first_str(event, "reason", "type", "detector", "level")]


def normalize_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """把 provider 的 usage 归一化为 ``{tokens_in, tokens_out, tokens_cached}``。"""
    usage = usage or {}

    def pick(keys: tuple[str, ...]) -> int:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return 0

    return {
        "tokens_in": pick(_IN_KEYS),
        "tokens_out": pick(_OUT_KEYS),
        "tokens_cached": pick(_CACHE_KEYS),
    }


def _nested_int(usage: dict[str, Any], *path: str) -> int:
    node: Any = usage
    for key in path:
        if not isinstance(node, dict):
            return 0
        node = node.get(key)
    return node if isinstance(node, int) and not isinstance(node, bool) else 0


def usage_extras(usage: dict[str, Any] | None) -> dict[str, int]:
    """``normalize_usage`` 之外的用量：缓存写入、推理 token、含缓存的总输入。

    ``tokens_in`` 保留各家原义（OpenAI 的 prompt_tokens 含缓存命中，Anthropic 的
    input_tokens 不含），做预算/比例换算时应使用这里的 ``tokens_input_total``。
    """
    if not isinstance(usage, dict):
        return {"tokens_cache_write": 0, "tokens_reasoning": 0, "tokens_input_total": 0}
    normalized = normalize_usage(usage)
    cached = normalized["tokens_cached"]
    cache_write = _nested_int(usage, "cache_creation_input_tokens")
    reasoning = _first_int(
        _nested_int(usage, "reasoning_tokens"),
        _nested_int(usage, "completion_tokens_details", "reasoning_tokens"),
        _nested_int(usage, "output_tokens_details", "reasoning_tokens"),
        _nested_int(usage, "output_tokens_details", "thinking_tokens"),
    )
    if "prompt_tokens" in usage:
        total = normalized["tokens_in"]
    elif "input_tokens" in usage:
        total = normalized["tokens_in"] + cached + cache_write
    else:
        total = normalized["tokens_in"]
    return {
        "tokens_cache_write": cache_write,
        "tokens_reasoning": reasoning,
        "tokens_input_total": total,
    }


def _first_int(*values: int) -> int:
    for value in values:
        if value:
            return value
    return 0


def add_usage(total: dict[str, int], usage: dict[str, Any] | None) -> dict[str, int]:
    """把一次调用的 usage 累加进 ``total``（归一化后的字段）。"""
    merged = {**normalize_usage(usage), **usage_extras(usage)}
    for key, value in merged.items():
        total[key] = total.get(key, 0) + value
    return total


def events_path(home: Path, day: date | None = None) -> Path:
    day = day or datetime.now().astimezone().date()
    return Path(home) / EVENTS_DIR / f"{day.isoformat()}.jsonl"


def read_events(home: Path, days: int = 7, *, today: date | None = None) -> Iterable[dict[str, Any]]:
    """按时间顺序读取最近 ``days`` 天的事件；坏行跳过。"""
    today = today or datetime.now().astimezone().date()
    for offset in range(max(1, days) - 1, -1, -1):
        path = events_path(home, today - timedelta(days=offset))
        if not path.exists():
            continue
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        yield event
        except OSError:
            continue


class Metrics:
    """线程安全的计数器；进程启动时从当天事件文件恢复「今日 token」，其余计数从零开始。"""

    def __init__(self, home: Path | None = None) -> None:
        self._lock = threading.Lock()
        self.turns: Counter[str] = Counter()
        self.turn_kinds: Counter[str] = Counter()
        self.tool_calls: Counter[str] = Counter()
        self.tool_failures: Counter[str] = Counter()
        self.tool_errors: Counter[str] = Counter()
        self.provider_calls: Counter[str] = Counter()
        self.provider_failures: Counter[str] = Counter()
        self.tokens: Counter[str] = Counter()
        self.routing: Counter[str] = Counter()
        self.cache_hits: Counter[str] = Counter()
        self.cache_misses: Counter[str] = Counter()
        self.stagnation: Counter[str] = Counter()
        self.retries = 0
        self.durations: deque[float] = deque(maxlen=DURATION_WINDOW)
        self.tool_latencies: deque[float] = deque(maxlen=DURATION_WINDOW)
        # 每工具延迟（工具选择学习的 stats 侧数据源；有界窗口）
        self.tool_latency_by_tool: dict[str, deque[float]] = {}
        self.provider_latencies: deque[float] = deque(maxlen=DURATION_WINDOW)
        self._day = datetime.now().astimezone().date()
        self.today_tokens = 0
        if home is not None:
            for event in read_events(home, days=1):
                if event.get("kind") == "provider":
                    self.today_tokens += (
                        _int(event.get("tokens_input_total")) or _int(event.get("tokens_in"))
                    ) + _int(event.get("tokens_out"))

    def observe(self, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        with self._lock:
            today = datetime.now().astimezone().date()
            if today != self._day:
                self._day = today
                self.today_tokens = 0
            self.retries += _retries_of(event)
            if kind == "turn":
                self.turns[str(event.get("stopped_reason") or "unknown")] += 1
                self.turn_kinds[str(event.get("turn_kind") or "chat")] += 1
                duration = _num(event.get("duration_ms"))
                if duration is not None:
                    self.durations.append(duration / 1000)
                stagnations = _int(event.get("stagnation_count"))
                if stagnations > 0:
                    self.stagnation["turn"] += stagnations
            elif kind == "tool":
                name = str(event.get("tool") or "unknown")
                self.tool_calls[name] += 1
                latency = _num(event.get("latency_ms"))
                if latency is not None:
                    self.tool_latencies.append(latency)
                    self.tool_latency_by_tool.setdefault(
                        name, deque(maxlen=DURATION_WINDOW)
                    ).append(latency)
                if not event.get("ok"):
                    self.tool_failures[name] += 1
                    self.tool_errors[str(event.get("error_class") or "failed")] += 1
            elif kind == "routing":
                self.routing[_routing_key(event)] += 1
            elif kind in ("cache_hit", "cache_miss"):
                name = _first_str(event, "cache", "source", "tool")
                if kind == "cache_miss" or event.get("hit") is False:
                    self.cache_misses[name] += 1
                else:
                    self.cache_hits[name] += 1
            elif kind == "stagnation":
                for reason in _stagnation_reasons(event):
                    self.stagnation[reason] += max(1, _int(event.get("count")))
            elif kind == "provider":
                model = str(event.get("model") or "unknown")
                self.provider_calls[model] += 1
                if not event.get("ok"):
                    self.provider_failures[str(event.get("error_class") or "error")] += 1
                latency = _num(event.get("latency_ms"))
                if latency is not None:
                    self.provider_latencies.append(latency)
                tokens_in = _int(event.get("tokens_in"))
                tokens_out = _int(event.get("tokens_out"))
                input_total = _int(event.get("tokens_input_total")) or tokens_in
                self.tokens["in"] += tokens_in
                self.tokens["out"] += tokens_out
                self.tokens["cached"] += _int(event.get("tokens_cached"))
                self.tokens["input_total"] += input_total
                self.tokens["cache_write"] += _int(event.get("tokens_cache_write"))
                self.tokens["reasoning"] += _int(event.get("tokens_reasoning"))
                self.today_tokens += input_total + tokens_out

    def tokens_today(self) -> int:
        with self._lock:
            if datetime.now().astimezone().date() != self._day:
                return 0
            return self.today_tokens

    @staticmethod
    def _quantile(values: list[float], q: float) -> float:
        return quantile(values, q)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            durations = list(self.durations)
            cache_hits = sum(self.cache_hits.values())
            cache_misses = sum(self.cache_misses.values())
            return {
                "turns": dict(self.turns),
                "turn_kinds": dict(self.turn_kinds),
                "tool_calls": dict(self.tool_calls),
                "tool_failures": dict(self.tool_failures),
                "tool_stats": {
                    name: {
                        "calls": calls,
                        "failures": self.tool_failures.get(name, 0),
                        "success_rate": _rate(
                            calls - self.tool_failures.get(name, 0), calls
                        ),
                        "avg_latency_ms": round(
                            sum(self.tool_latency_by_tool.get(name, ()))
                            / max(1, len(self.tool_latency_by_tool.get(name, ()))),
                            1,
                        ) if self.tool_latency_by_tool.get(name) else 0.0,
                        "p50_latency_ms": round(
                            quantile(self.tool_latency_by_tool.get(name, ()), 0.5), 1
                        ),
                    }
                    for name, calls in sorted(self.tool_calls.items())
                },
                "tool_errors": dict(self.tool_errors),
                "provider_calls": dict(self.provider_calls),
                "provider_failures": dict(self.provider_failures),
                "tokens": dict(self.tokens),
                "prompt_cache_hit_ratio": (
                    round(self.tokens["cached"] / self.tokens["input_total"], 4)
                    if self.tokens["input_total"]
                    else 0.0
                ),
                "tokens_today": self.today_tokens,
                "turn_p50_s": self._quantile(durations, 0.5),
                "turn_p95_s": self._quantile(durations, 0.95),
                "tool_p50_ms": round(quantile(self.tool_latencies, 0.5), 1),
                "tool_p95_ms": round(quantile(self.tool_latencies, 0.95), 1),
                "provider_p50_ms": round(quantile(self.provider_latencies, 0.5), 1),
                "provider_p95_ms": round(quantile(self.provider_latencies, 0.95), 1),
                "routing": dict(self.routing),
                "cache_hits": dict(self.cache_hits),
                "cache_misses": dict(self.cache_misses),
                "cache_hit_rate": _rate(cache_hits, cache_hits + cache_misses),
                "stagnation": dict(self.stagnation),
                "stagnation_total": sum(self.stagnation.values()),
                "retries": self.retries,
            }

    def prometheus(self, extra: dict[str, float] | None = None) -> str:
        """Prometheus 文本格式（0.0.4）。不含任何对话内容，只有计数。"""
        snap = self.snapshot()
        lines: list[str] = []

        def metric(name: str, kind: str, help_text: str, rows: list[tuple[dict[str, str], float]]) -> None:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, value in rows or [({}, 0)]:
                rendered = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
                lines.append(f"{name}{{{rendered}}} {value}" if rendered else f"{name} {value}")

        metric("markbot_turns_total", "counter", "Finished turns by stop reason",
               [({"reason": k}, v) for k, v in sorted(snap["turns"].items())])
        metric("markbot_turn_kinds_total", "counter", "Finished turns by kind",
               [({"kind": k}, v) for k, v in sorted(snap["turn_kinds"].items())])
        metric("markbot_turn_duration_seconds", "gauge", "Turn duration quantiles (recent window)",
               [({"quantile": "0.5"}, snap["turn_p50_s"]), ({"quantile": "0.95"}, snap["turn_p95_s"])])
        metric("markbot_tool_calls_total", "counter", "Tool calls by tool",
               [({"tool": k}, v) for k, v in sorted(snap["tool_calls"].items())])
        metric("markbot_tool_failures_total", "counter", "Failed tool calls by tool",
               [({"tool": k}, v) for k, v in sorted(snap["tool_failures"].items())])
        metric("markbot_tool_errors_total", "counter", "Failed tool calls by error class",
               [({"class": k}, v) for k, v in sorted(snap["tool_errors"].items())])
        metric("markbot_provider_calls_total", "counter", "Model calls by model",
               [({"model": k}, v) for k, v in sorted(snap["provider_calls"].items())])
        metric("markbot_provider_failures_total", "counter", "Failed model calls by error class",
               [({"class": k}, v) for k, v in sorted(snap["provider_failures"].items())])
        metric("markbot_tokens_total", "counter", "Model tokens since process start",
               [({"direction": k}, v) for k, v in sorted(snap["tokens"].items())])
        metric("markbot_tokens_today", "gauge", "Model tokens used today (input+output)",
               [({}, snap["tokens_today"])])
        metric("markbot_prompt_cache_hit_ratio", "gauge",
               "Cached input tokens / total input tokens since process start",
               [({}, snap["prompt_cache_hit_ratio"])])
        metric("markbot_tool_latency_ms", "gauge", "Tool latency quantiles (recent window)",
               [({"quantile": "0.5"}, snap["tool_p50_ms"]),
                ({"quantile": "0.95"}, snap["tool_p95_ms"])])
        metric("markbot_provider_latency_ms", "gauge", "Model latency quantiles (recent window)",
               [({"quantile": "0.5"}, snap["provider_p50_ms"]),
                ({"quantile": "0.95"}, snap["provider_p95_ms"])])
        metric("markbot_routing_total", "counter", "Routing decisions by route",
               [({"route": k}, v) for k, v in sorted(snap["routing"].items())])
        metric("markbot_cache_hits_total", "counter", "Cache hits by cache",
               [({"cache": k}, v) for k, v in sorted(snap["cache_hits"].items())])
        metric("markbot_cache_misses_total", "counter", "Cache misses by cache",
               [({"cache": k}, v) for k, v in sorted(snap["cache_misses"].items())])
        metric("markbot_stagnation_total", "counter", "Stagnation detections by reason",
               [({"reason": k}, v) for k, v in sorted(snap["stagnation"].items())])
        metric("markbot_retries_total", "counter", "Retries since process start",
               [({}, snap["retries"])])
        for name, value in sorted((extra or {}).items()):
            metric(name, "gauge", name, [({}, value)])
        return "\n".join(lines) + "\n"


def _escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


# ---------------------------------------------------------------- 统计报表
_PRICE_ALIASES: dict[str, tuple[str, ...]] = {
    "input_per_1k": ("input_per_1k", "input_price_per_1k", "price_input_per_1k",
                     "input_per_1000", "prompt_per_1k"),
    "output_per_1k": ("output_per_1k", "output_price_per_1k", "price_output_per_1k",
                      "output_per_1000", "completion_per_1k"),
    "cached_input_per_1k": ("cached_input_per_1k", "cache_read_per_1k",
                            "cached_price_per_1k", "price_cached_input_per_1k"),
    "cache_write_per_1k": ("cache_write_per_1k", "cache_creation_per_1k",
                           "cached_write_per_1k", "price_cache_write_per_1k"),
}
_PRICE_PER_1M: dict[str, tuple[str, ...]] = {
    "input_per_1k": ("input_per_1m", "input_price_per_1m", "price_input_per_1m",
                     "input_per_million"),
    "output_per_1k": ("output_per_1m", "output_price_per_1m", "price_output_per_1m",
                      "output_per_million"),
    "cached_input_per_1k": ("cached_input_per_1m", "cache_read_per_1m",
                            "cached_price_per_1m"),
    "cache_write_per_1k": ("cache_write_per_1m", "cache_creation_per_1m",
                           "cached_write_per_1m"),
}


def extract_prices(config: Any = None) -> dict[str, Any] | None:
    """从可选 ``[stats]`` 单价配置提取价格；无配置/无有效单价返回 None（不编造）。

    容错读取（不依赖 config.py 是否已声明该段）：接受价格 dict 本身、
    ``{"stats": {...}}``、带 ``raw`` dict 的配置对象、或带 ``stats`` 属性
    （dict 或对象）的配置对象。单价字段（每 1k token）：
    ``input_per_1k`` / ``output_per_1k`` / ``cached_input_per_1k``，
    也接受 ``*_per_1m``（每百万）写法与 ``currency``。
    """
    section: Any = None
    if isinstance(config, dict):
        section = config.get("stats") if isinstance(config.get("stats"), dict) else config
    elif config is not None:
        raw = getattr(config, "raw", None)
        if isinstance(raw, dict) and isinstance(raw.get("stats"), dict):
            section = raw["stats"]
        else:
            stats = getattr(config, "stats", None)
            section = stats if stats is not None else config
    if section is None:
        return None

    def pick(aliases: tuple[str, ...]) -> float | None:
        for key in aliases:
            value = section.get(key) if isinstance(section, dict) else getattr(section, key, None)
            number = _num(value)
            if number is not None and number >= 0:
                return number
        return None

    prices: dict[str, Any] = {}
    for field, aliases in _PRICE_ALIASES.items():
        value = pick(aliases)
        if value is None:
            per_1m = pick(_PRICE_PER_1M[field])
            value = per_1m / 1000 if per_1m is not None else None
        if value is not None:
            prices[field] = value
    # 按模型单价：[stats.models.<model>] 或 prices_by_model / models 键，
    # 值是与全局同字段的单价 dict/对象。缺失不编造，该模型回退全局单价。
    models_raw: Any = None
    for key in ("models", "prices_by_model", "model_prices"):
        candidate = (
            section.get(key) if isinstance(section, dict) else getattr(section, key, None)
        )
        if isinstance(candidate, dict) and candidate:
            models_raw = candidate
            break
    model_prices: dict[str, Any] = {}
    if models_raw:
        for model_name, model_section in models_raw.items():
            extracted = extract_prices(model_section)
            if extracted:
                model_prices[str(model_name)] = extracted
    if model_prices:
        prices["models"] = model_prices
    if not prices:
        return None
    currency = (
        section.get("currency") if isinstance(section, dict)
        else getattr(section, "currency", None)
    )
    if currency:
        prices["currency"] = str(currency)
    return prices


def _cost(tokens: dict[str, int], prices: dict[str, Any] | None) -> dict[str, Any] | None:
    """按配置单价估算成本；无单价返回 None，只配一侧时标记 partial。"""
    if not prices:
        return None
    cached = max(0, tokens.get("tokens_cached", 0))
    cache_write = max(0, tokens.get("tokens_cache_write", 0))
    input_total = max(tokens.get("tokens_input_total", 0), cached + cache_write)
    uncached = input_total - cached - cache_write
    parts: dict[str, float] = {}
    if "input_per_1k" in prices:
        parts["input"] = uncached / 1000 * float(prices["input_per_1k"])
        if "cached_input_per_1k" not in prices:
            parts["input"] += cached / 1000 * float(prices["input_per_1k"])
        if "cache_write_per_1k" not in prices:
            # 未配 cache_write 单价时按普通输入价计（写入本就是输入 token），
            # 并在 partial 里标注口径不完整，不假装精确。
            parts["input"] += cache_write / 1000 * float(prices["input_per_1k"])
    if "cached_input_per_1k" in prices:
        parts["cached_input"] = cached / 1000 * float(prices["cached_input_per_1k"])
    if "cache_write_per_1k" in prices:
        parts["cache_write"] = cache_write / 1000 * float(prices["cache_write_per_1k"])
    if "output_per_1k" in prices:
        parts["output"] = tokens.get("tokens_out", 0) / 1000 * float(prices["output_per_1k"])
    if not parts:
        return None
    return {
        "total": round(sum(parts.values()), 6),
        "input": round(parts.get("input", 0.0) + parts.get("cached_input", 0.0), 6),
        "output": round(parts.get("output", 0.0), 6),
        "currency": str(prices.get("currency") or ""),
        # 只配了输入或输出一侧单价时 total 只是已知部分
        "cache_write": round(parts.get("cache_write", 0.0), 6),
        "partial": not (
            "input_per_1k" in prices and "output_per_1k" in prices
            and (cache_write == 0 or "cache_write_per_1k" in prices)
        ),
        "prices_per_1k": {
            k: v for k, v in prices.items() if k not in ("currency", "models")
        },
    }


def _models_with_cost(
    models: dict[str, dict[str, int]], prices: dict[str, Any] | None
) -> dict[str, Any]:
    """每模型用量 + 成本（该模型单价优先，缺失回退全局；都缺失 cost=None）。"""
    out: dict[str, Any] = {}
    model_prices = (prices or {}).get("models") or {}
    global_prices = {k: v for k, v in (prices or {}).items() if k != "models"}
    for name, entry in models.items():
        row: dict[str, Any] = dict(entry)
        # 按模型单价字段级覆盖，未写字段回退全局（与 config.StatsConfig.price_for 同口径）
        merged = {**global_prices, **(model_prices.get(name) or {})} or None
        row["cost"] = _cost(dict(entry), merged)
        out[name] = row
    return out


def _total_cost(
    models: dict[str, dict[str, int]],
    tokens: dict[str, int],
    prices: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """总成本：配了按模型单价且有 provider 模型明细时逐模型汇总，否则全局口径。"""
    if not prices:
        return None
    model_prices = prices.get("models") or {}
    if model_prices and models:
        global_prices = {k: v for k, v in prices.items() if k != "models"}
        parts = [
            _cost(dict(entry), {**global_prices, **(model_prices.get(name) or {})} or None)
            for name, entry in models.items()
        ]
        known = [part for part in parts if part]
        if known:
            return {
                "total": round(sum(part["total"] for part in known), 6),
                "input": round(sum(part["input"] for part in known), 6),
                "output": round(sum(part["output"] for part in known), 6),
                "cache_write": round(sum(part.get("cache_write", 0.0) for part in known), 6),
                "currency": str(prices.get("currency") or known[0].get("currency") or ""),
                "partial": len(known) < len(parts) or any(part["partial"] for part in known),
                "by_model": True,
            }
    return _cost(tokens, prices)



def aggregate_events(
    events: Iterable[dict[str, Any]], *, prices: dict[str, Any] | None = None
) -> dict[str, Any]:
    """把事件序列聚合成 stats 报表（纯函数，事件样本可直接构造测试）。

    口径：任务=turn 事件，成功=``stopped_reason == "completed"``；
    token 以 provider 事件为准，无 provider 用量时回退 turn 事件的用量
    （``summary.tokens_source`` 标明来源，避免两处相加重复计数）；
    平均步数只对上报了 ``steps`` 的回合求平均。routing/cache_hit/
    stagnation/retry 事件不存在时对应计数为 0。
    """
    per_day: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"turns": 0, "completed": 0, "failed": 0, "cancelled": 0,
                 "tool_calls": 0, "tool_failures": 0, "tokens_in": 0, "tokens_out": 0,
                 "cron_turns": 0, "steps": 0, "steps_reported": 0, "retries": 0,
                 "stagnation": 0, "cache_hits": 0, "cache_misses": 0}
    )
    tools: Counter[str] = Counter()
    tool_failures: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    jobs: dict[str, dict[str, int]] = defaultdict(lambda: {"runs": 0, "failed": 0, "tokens": 0})
    models: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "failures": 0, "tokens_in": 0, "tokens_out": 0,
                 "tokens_cached": 0, "tokens_cache_write": 0, "tokens_input_total": 0}
    )
    tool_latency_by_tool: dict[str, list[float]] = defaultdict(list)
    routing: Counter[str] = Counter()
    routing_categories: Counter[str] = Counter()
    cache_hits: Counter[str] = Counter()
    cache_misses: Counter[str] = Counter()
    stagnation_reasons: Counter[str] = Counter()
    retry_sources: Counter[str] = Counter()
    turn_durations: list[float] = []
    tool_latencies: list[float] = []
    provider_latencies: list[float] = []
    totals = Counter()
    provider_tokens = Counter()
    turn_tokens = Counter()

    for event in events:
        if not isinstance(event, dict):
            continue
        day = str(event.get("ts") or "")[:10] or "?"
        row = per_day[day]
        kind = event.get("kind")
        retries = _retries_of(event)
        if retries:
            totals["retries"] += retries
            row["retries"] += retries
            retry_sources[_first_str(event, "source", "provider", "tool", default=str(kind))] += retries
        if kind == "turn":
            row["turns"] += 1
            totals["turns"] += 1
            reason = event.get("stopped_reason")
            if reason == "completed":
                row["completed"] += 1
                totals["completed"] += 1
            elif reason == "cancelled":
                row["cancelled"] += 1
                totals["cancelled"] += 1
            else:
                row["failed"] += 1
                totals["failed"] += 1
            steps = _num(event.get("steps"))
            if steps is not None:
                row["steps"] += int(steps)
                row["steps_reported"] += 1
                totals["steps"] += int(steps)
                totals["steps_reported"] += 1
            totals["turn_tool_calls"] += _int(event.get("tool_calls"))
            duration = _num(event.get("duration_ms"))
            if duration is not None:
                turn_durations.append(duration)
            stagnations = _int(event.get("stagnation_count"))
            if stagnations > 0:
                totals["stagnation"] += stagnations
                row["stagnation"] += stagnations
                stagnation_reasons["turn"] += stagnations
            turn_tokens["tokens_in"] += _int(event.get("tokens_in"))
            turn_tokens["tokens_out"] += _int(event.get("tokens_out"))
            turn_tokens["tokens_cached"] += _int(event.get("tokens_cached"))
            turn_tokens["tokens_cache_write"] += _int(event.get("tokens_cache_write"))
            turn_tokens["tokens_input_total"] += (
                _int(event.get("tokens_input_total")) or _int(event.get("tokens_in"))
            )
            if event.get("turn_kind") == "cron":
                row["cron_turns"] += 1
                job = str(event.get("job") or "?")
                jobs[job]["runs"] += 1
                jobs[job]["failed"] += int(reason != "completed")
                jobs[job]["tokens"] += _int(event.get("tokens_in")) + _int(
                    event.get("tokens_out")
                )
        elif kind == "tool":
            row["tool_calls"] += 1
            totals["tool_calls"] += 1
            name = str(event.get("tool") or "?")
            tools[name] += 1
            latency = _num(event.get("latency_ms"))
            if latency is not None:
                tool_latencies.append(latency)
                tool_latency_by_tool[name].append(latency)
            if not event.get("ok"):
                row["tool_failures"] += 1
                totals["tool_failures"] += 1
                tool_failures[name] += 1
                errors[str(event.get("error_class") or "failed")] += 1
        elif kind == "provider":
            totals["provider_calls"] += 1
            model = str(event.get("model") or "unknown")
            entry = models[model]
            entry["calls"] += 1
            if not event.get("ok"):
                totals["provider_failures"] += 1
                entry["failures"] += 1
            latency = _num(event.get("latency_ms"))
            if latency is not None:
                provider_latencies.append(latency)
            tokens_in = _int(event.get("tokens_in"))
            tokens_out = _int(event.get("tokens_out"))
            row["tokens_in"] += tokens_in
            row["tokens_out"] += tokens_out
            entry["tokens_in"] += tokens_in
            entry["tokens_out"] += tokens_out
            entry["tokens_cached"] += _int(event.get("tokens_cached"))
            entry["tokens_cache_write"] += _int(event.get("tokens_cache_write"))
            entry["tokens_input_total"] += (
                _int(event.get("tokens_input_total")) or tokens_in
            )
            provider_tokens["tokens_in"] += tokens_in
            provider_tokens["tokens_out"] += tokens_out
            provider_tokens["tokens_cached"] += _int(event.get("tokens_cached"))
            provider_tokens["tokens_cache_write"] += _int(event.get("tokens_cache_write"))
            provider_tokens["tokens_input_total"] += (
                _int(event.get("tokens_input_total")) or tokens_in
            )
        elif kind == "routing":
            routing[_routing_key(event)] += 1
            category = event.get("routing_category") or event.get("category")
            if category:
                routing_categories[str(category)] += 1
        elif kind in ("cache_hit", "cache_miss"):
            name = _first_str(event, "cache", "source", "tool")
            if kind == "cache_miss" or event.get("hit") is False:
                cache_misses[name] += 1
                row["cache_misses"] += 1
            else:
                cache_hits[name] += 1
                row["cache_hits"] += 1
        elif kind == "stagnation":
            count = max(1, _int(event.get("count")))
            totals["stagnation"] += count
            row["stagnation"] += count
            for reason in _stagnation_reasons(event):
                stagnation_reasons[reason] += count

    # token 来源二选一，避免 provider 与 turn 两处用量重复相加
    if provider_tokens["tokens_input_total"] or provider_tokens["tokens_out"]:
        tokens, tokens_source = provider_tokens, "provider"
    elif turn_tokens["tokens_input_total"] or turn_tokens["tokens_out"]:
        tokens, tokens_source = turn_tokens, "turn"
    else:
        tokens, tokens_source = provider_tokens, "none"
    tokens_total = tokens["tokens_input_total"] + tokens["tokens_out"]
    turns = totals["turns"]
    routing_total = sum(routing.values())
    hits, misses = sum(cache_hits.values()), sum(cache_misses.values())

    days: dict[str, dict[str, Any]] = {}
    for day, row in sorted(per_day.items()):
        days[day] = {
            **row,
            "success_rate": _rate(row["completed"], row["turns"]),
            "avg_steps": round(row["steps"] / row["steps_reported"], 2)
            if row["steps_reported"] else 0.0,
            "tool_failure_rate": _rate(row["tool_failures"], row["tool_calls"]),
            "tokens_total": row["tokens_in"] + row["tokens_out"],
            "tokens_per_turn": round(
                (row["tokens_in"] + row["tokens_out"]) / row["turns"], 1
            ) if row["turns"] else 0.0,
        }

    summary = {
        "turns": turns,
        "completed": totals["completed"],
        "failed": totals["failed"],
        "cancelled": totals["cancelled"],
        "success_rate": _rate(totals["completed"], turns),
        "success_rate_excluding_cancelled": _rate(
            totals["completed"], turns - totals["cancelled"]
        ),
        "total_steps": totals["steps"],
        "steps_reported": totals["steps_reported"],
        "avg_steps": round(totals["steps"] / totals["steps_reported"], 2)
        if totals["steps_reported"] else 0.0,
        "tool_calls": totals["tool_calls"],
        "tool_failures": totals["tool_failures"],
        "tool_failure_rate": _rate(totals["tool_failures"], totals["tool_calls"]),
        "avg_tool_calls_per_turn": round(totals["tool_calls"] / turns, 2) if turns else 0.0,
        "provider_calls": totals["provider_calls"],
        "provider_failures": totals["provider_failures"],
        "provider_failure_rate": _rate(totals["provider_failures"], totals["provider_calls"]),
        "tokens_in": tokens["tokens_in"],
        "tokens_out": tokens["tokens_out"],
        "tokens_cached": tokens["tokens_cached"],
        "tokens_cache_write": tokens["tokens_cache_write"],
        "tokens_input_total": tokens["tokens_input_total"],
        "tokens_total": tokens_total,
        "tokens_source": tokens_source,
        "tokens_per_turn": round(tokens_total / turns, 1) if turns else 0.0,
        "tokens_in_per_turn": round(tokens["tokens_input_total"] / turns, 1) if turns else 0.0,
        "tokens_out_per_turn": round(tokens["tokens_out"] / turns, 1) if turns else 0.0,
        "prompt_cache_hit_ratio": _rate(tokens["tokens_cached"], tokens["tokens_input_total"]),
        "latency": {
            "turn": _latency(turn_durations),
            "tool": _latency(tool_latencies),
            "provider": _latency(provider_latencies),
        },
        "retries": totals["retries"],
        "retries_per_turn": round(totals["retries"] / turns, 2) if turns else 0.0,
        "retry_sources": dict(retry_sources.most_common()),
        "stagnation": totals["stagnation"],
        "stagnation_per_turn": round(totals["stagnation"] / turns, 2) if turns else 0.0,
        "stagnation_reasons": dict(stagnation_reasons.most_common()),
        "cache_hits": hits,
        "cache_misses": misses,
        "cache_hit_rate": _rate(hits, hits + misses),
        "cache_hits_by_cache": dict(cache_hits.most_common()),
        "cache_misses_by_cache": dict(cache_misses.most_common()),
        "routing_total": routing_total,
        "routing": dict(routing.most_common()),
        "routing_categories": dict(routing_categories.most_common()),
        "routing_shares": {
            name: _rate(count, routing_total) for name, count in routing.most_common()
        },
        "models": _models_with_cost(models, extract_prices(prices) if prices else None),
        "tool_stats": {
            name: {
                "calls": calls,
                "failures": tool_failures.get(name, 0),
                "success_rate": _rate(calls - tool_failures.get(name, 0), calls),
                "avg_latency_ms": round(
                    sum(tool_latency_by_tool.get(name, ()))
                    / max(1, len(tool_latency_by_tool.get(name, ()))),
                    1,
                ) if tool_latency_by_tool.get(name) else 0.0,
                "p50_latency_ms": round(quantile(tool_latency_by_tool.get(name, ()), 0.5), 1),
            }
            for name, calls in tools.most_common()
        },
        # 无单价配置时为 None，不编造成本；按模型单价优先于全局单价汇总
        "cost": _total_cost(models, dict(tokens), extract_prices(prices) if prices else None),
    }
    return {
        "days": days,
        "summary": summary,
        "tools": dict(tools.most_common()),
        "tool_failures": dict(tool_failures.most_common()),
        "error_classes": dict(errors.most_common()),
        "cron_jobs": dict(jobs),
    }


def summarize(
    home: Path,
    days: int = 7,
    *,
    today: date | None = None,
    prices: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按天汇总事件文件：成功率、步数、工具失败率、token、延迟、重试/停滞/缓存/路由。

    ``prices`` 为可选单价（见 :func:`extract_prices`）；不传则不计算成本。
    """
    return aggregate_events(read_events(home, days, today=today), prices=prices)


def render_summary(report: dict[str, Any]) -> str:
    lines = ["日期        回合  失败  取消  工具调用  工具失败率  输入token  输出token  定时任务"]
    for day, row in report["days"].items():
        rate = row["tool_failures"] / row["tool_calls"] if row["tool_calls"] else 0.0
        lines.append(
            f"{day:<10}  {row['turns']:>4}  {row['failed']:>4}  {row['cancelled']:>4}  "
            f"{row['tool_calls']:>8}  {rate:>9.1%}  {row['tokens_in']:>9}  {row['tokens_out']:>9}  "
            f"{row['cron_turns']:>8}"
        )
    if not report["days"]:
        lines.append("（这段时间没有事件记录；事件从 ADR 0011 升级后开始写入 logs/events/）")
    summary = report.get("summary") or {}
    if summary:
        latency = summary.get("latency") or {}

        def lat(name: str) -> str:
            entry = latency.get(name) or {}
            return f"p50 {entry.get('p50_ms', 0):.0f}ms / p95 {entry.get('p95_ms', 0):.0f}ms"

        lines.append("")
        lines.append(
            f"汇总: 任务 {summary.get('turns', 0)} 个，成功率 {summary.get('success_rate', 0):.1%}"
            f"（完成 {summary.get('completed', 0)} / 失败 {summary.get('failed', 0)}"
            f" / 取消 {summary.get('cancelled', 0)}），平均步数 {summary.get('avg_steps', 0)}"
        )
        lines.append(
            f"工具: 调用 {summary.get('tool_calls', 0)} 次，失败率 "
            f"{summary.get('tool_failure_rate', 0):.1%}，每任务 "
            f"{summary.get('avg_tool_calls_per_turn', 0)} 次；模型调用 "
            f"{summary.get('provider_calls', 0)} 次，失败率 "
            f"{summary.get('provider_failure_rate', 0):.1%}"
        )
        lines.append(
            f"token: 共 {summary.get('tokens_total', 0)}（输入 "
            f"{summary.get('tokens_input_total', 0)} / 输出 {summary.get('tokens_out', 0)}），"
            f"每任务 {summary.get('tokens_per_turn', 0)}，prompt 缓存命中率 "
            f"{summary.get('prompt_cache_hit_ratio', 0):.1%}"
        )
        lines.append(
            f"延迟: 任务 {lat('turn')}；工具 {lat('tool')}；模型 {lat('provider')}"
        )
        lines.append(
            f"重试 {summary.get('retries', 0)} 次，停滞 {summary.get('stagnation', 0)} 次，"
            f"缓存命中 {summary.get('cache_hits', 0)} / 未命中 {summary.get('cache_misses', 0)}"
            f"（命中率 {summary.get('cache_hit_rate', 0):.1%}）"
        )
        routing = summary.get("routing") or {}
        if routing:
            shares = summary.get("routing_shares") or {}
            lines.append("路由分布: " + "、".join(
                f"{name} {count}（{shares.get(name, 0):.1%}）"
                for name, count in routing.items()
            ))
        tool_stats = summary.get("tool_stats") or {}
        if tool_stats:
            ranked = sorted(
                tool_stats.items(),
                key=lambda item: (-item[1].get("success_rate", 0), item[0]),
            )
            lines.append("工具成功率/延迟: " + "、".join(
                f"{name} {row.get('success_rate', 0):.0%}/{row.get('avg_latency_ms', 0):.0f}ms"
                f"（{row.get('calls', 0)} 次）"
                for name, row in ranked[:8]
            ))
        cost = summary.get("cost")
        if cost:
            suffix = "（仅已配置单价部分）" if cost.get("partial") else ""
            write_part = (
                f" / 缓存写入 {cost.get('cache_write', 0)}" if cost.get("cache_write") else ""
            )
            lines.append(
                f"估算成本: {cost.get('total', 0)} {cost.get('currency', '')}".rstrip()
                + f"（输入 {cost.get('input', 0)} / 输出 {cost.get('output', 0)}{write_part}）{suffix}"
            )
    if report["tool_failures"]:
        lines.append("")
        lines.append("失败最多的工具: " + "、".join(
            f"{name} {count}/{report['tools'].get(name, count)}"
            for name, count in list(report["tool_failures"].items())[:8]
        ))
    if report["error_classes"]:
        lines.append("失败类型: " + "、".join(f"{k} {v}" for k, v in report["error_classes"].items()))
    if report["cron_jobs"]:
        lines.append("")
        lines.append("定时任务: " + "；".join(
            f"{job} 运行 {row['runs']} 次、失败 {row['failed']} 次、token {row['tokens']}"
            for job, row in report["cron_jobs"].items()
        ))
    return "\n".join(lines)

def classify_tool_error(result: Any) -> str:
    """工具失败的类别，便于统计「该换浏览器了」「权限配置不对」这类问题。"""
    details = getattr(result, "details", None) or {}
    content = str(getattr(result, "content", "") or "")
    if details.get("denied"):
        return "denied"
    if details.get("guard"):
        return "guard"
    if details.get("parse_error"):
        return "parse_error"
    if details.get("interrupted"):
        return "interrupted"
    if details.get("blocked"):
        return "blocked_by_site"
    if details.get("timed_out") or content.startswith("tool timeout"):
        return "timeout"
    if content.startswith("unknown tool"):
        return "unknown_tool"
    if content.startswith("invalid arguments"):
        return "invalid_arguments"
    return "failed"


def classify_provider_error(exc: BaseException | None) -> str:
    if exc is None:
        return ""
    name = type(exc).__name__
    if name == "ContentRejectedError":
        return "moderation"
    text = str(exc)
    for status in ("429", "401", "403", "500", "502", "503", "504"):
        if f"HTTP {status}" in text:
            return f"http_{status}"
    if "Timeout" in name or "超时" in text:
        return "timeout"
    return "error"


__all__ = [
    "EVENTS_DIR",
    "Metrics",
    "add_usage",
    "aggregate_events",
    "classify_provider_error",
    "classify_tool_error",
    "events_path",
    "extract_prices",
    "normalize_usage",
    "quantile",
    "read_events",
    "render_summary",
    "summarize",
    "usage_extras",
]
