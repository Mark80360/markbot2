"""模型能力档案：把模型差异收敛到一处，Kernel 其余部分只读 profile。

配置里显式写着的能力优先；``auto`` 只做保守推断：
- 离线 Provider（echo / scripted）保留 ``guided`` 提示词（测试与弱模型演示用）；
- 真实模型默认 ``minimal``：不注入教学式工作规则与反复提醒，给模型留出空间；
- 具体模型/网关的特殊行为（thinking、reasoning_effort、缓存、并行调用）必须显式配置，
  不按模型名猜，避免网关差异导致静默错误。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from markbot.kernel.config import Config, resolve_provider_kind

PROMPT_STYLES = ("guided", "minimal")
THINKING_MODES = ("off", "enabled", "adaptive")


@dataclass(frozen=True)
class ModelProfile:
    provider: str
    model: str
    offline: bool
    context_window: int
    max_output_tokens: int
    prompt_style: str
    thinking: str
    thinking_budget_tokens: int
    reasoning_effort: str
    parallel_tool_calls: bool
    history_dedupe: bool
    debug_tools: bool

    def summary(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "offline": self.offline,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "prompt_style": self.prompt_style,
            "thinking": self.thinking,
            "thinking_budget_tokens": self.thinking_budget_tokens,
            "reasoning_effort": self.reasoning_effort,
            "parallel_tool_calls": self.parallel_tool_calls,
            "history_dedupe": self.history_dedupe,
            "debug_tools": self.debug_tools,
        }


def resolve_model_profile(cfg: Config, provider: Any = None) -> ModelProfile:
    """解析当前主模型的能力档案；非法配置直接报错，不静默降级。"""
    agent = cfg.agent
    kind = resolve_provider_kind(cfg)
    if provider is not None:
        name = str(getattr(provider, "name", "") or "")
        if name:
            kind = name
    offline = kind in {"echo", "scripted"}

    style = str(getattr(agent, "prompt_style", "auto") or "auto").strip().lower()
    if style == "auto":
        # 只对已知的真实 LLM Provider 默认 minimal；测试/自定义 Provider 保持 guided
        style = "minimal" if kind in {"anthropic", "openai_compat", "openai"} else "guided"
    if style not in PROMPT_STYLES:
        raise ValueError(
            f"非法 prompt_style: {style!r}（可选 auto | guided | minimal）"
        )

    thinking = str(getattr(agent, "thinking", "off") or "off").strip().lower()
    if thinking not in THINKING_MODES:
        raise ValueError(
            f"非法 thinking: {thinking!r}（可选 off | enabled | adaptive）"
        )
    try:
        budget = int(getattr(agent, "thinking_budget_tokens", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("thinking_budget_tokens 必须是整数") from exc
    if budget < 0:
        raise ValueError("thinking_budget_tokens 不能为负数")

    window = int(getattr(agent, "context_window", 0) or 0)
    max_output = int(getattr(agent, "max_tokens", 0) or 0)
    if window <= 0:
        window = max_output

    debug_raw = getattr(agent, "expose_debug_tools", None)
    debug_tools = offline if debug_raw is None else bool(debug_raw)

    return ModelProfile(
        provider=kind,
        model=str(getattr(agent, "model", "") or ""),
        offline=offline,
        context_window=window,
        max_output_tokens=max_output,
        prompt_style=style,
        thinking=thinking,
        thinking_budget_tokens=budget,
        reasoning_effort=str(getattr(agent, "reasoning_effort", "") or "").strip(),
        parallel_tool_calls=bool(getattr(agent, "parallel_tool_calls", True)),
        history_dedupe=bool(getattr(agent, "history_dedupe", False)),
        debug_tools=debug_tools,
    )


__all__ = ["ModelProfile", "PROMPT_STYLES", "THINKING_MODES", "resolve_model_profile"]
