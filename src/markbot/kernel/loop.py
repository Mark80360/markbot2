"""Agent Loop：唯一负责「模型 -> 工具 -> 模型」推进的地方。"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from markbot.api.events import EventName
from markbot.api.execution import ExecutionEnvironment
from markbot.api.tool import ToolResult
from markbot.api.ui import UI, NullUI
from markbot.kernel.compaction import Compactor, spill_tool_result
from markbot.kernel.context import ContextBuilder
from markbot.kernel.daily_log import DailyLog
from markbot.kernel.efficiency import (
    ReadonlyCache,
    StagnationTracker,
    ToolLearning,
    budget_exceeded,
    budget_stop_text,
    decide_verification,
    dedupe_results,
    invalidation_scope,
    is_cacheable,
    is_context_overflow_error,
    path_hints,
    tool_may_mutate,
    workspace_fingerprint,
)
from markbot.kernel.events import EventBus
from markbot.kernel.execution import LocalExecution
from markbot.kernel.metrics import (
    add_usage,
    classify_provider_error,
    classify_tool_error,
    normalize_usage,
    usage_extras,
)
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.progress import activity_label
from markbot.kernel.providers.base import (
    ContentRejectedError,
    ModelReply,
    Provider,
    describe_error,
    provider_event_fields,
)
from markbot.kernel.routing import (
    apply_decision,
    assess_complexity,
    count_history_failures,
    route,
)
from markbot.kernel.session import redact_known
from markbot.kernel.tools import (
    KernelToolContext,
    SessionToolCatalog,
    ToolRegistry,
)
from markbot.kernel.turn import turn_ui

_TURN_USAGE_KEYS = (
    "tokens_in",
    "tokens_out",
    "tokens_cached",
    "tokens_cache_write",
    "tokens_reasoning",
    "tokens_input_total",
)


_TURN_PROVIDER: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "markbot_turn_provider", default=None
)


def add_turn_usage(usage: dict[str, Any] | None) -> None:
    """把一次模型调用的 usage 计入当前回合（统一计量入口）。

    同时接受 provider 原始字段（``input_tokens`` / ``prompt_tokens`` 等，
    经 ``add_usage`` 归一化）与已归一化字段（子代理 ``total_usage``）：
    此前视觉/压缩等路径传原始字段进来会被静默丢弃，预算计量因此漏算。
    """
    total = _TURN_USAGE.get()
    if total is None or not usage:
        return
    if any(key in usage for key in _TURN_USAGE_KEYS) and not any(
        key in usage for key in ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens")
    ):
        for key in _TURN_USAGE_KEYS:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value
        return
    add_usage(total, usage)

_logger = logging.getLogger("markbot.loop")
# 本回合累计 usage：AgentLoop 被并发回合共享，不能放实例属性
_TURN_USAGE: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar(
    "markbot_turn_usage", default=None
)
# 当前回合的进度回调（渠道/任务层拿它更新卡片与 /status），同样按 contextvar 隔离并发
_TURN_PROGRESS: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "markbot_turn_progress", default=None
)

# 被上游内容安全策略拒绝的上下文用这条占位替换，保留消息结构（工具调用配对不破坏）。
_MODERATION_PLACEHOLDER = "[该条内容触发上游内容安全策略，已从上下文中移除]"
_PROBE_CHARS = 20_000  # 单条消息参与探测的最大字符数
_PROBE_BATCH_CHARS = 30_000  # 一次探测合并内容的上限，超出先拆分再探测
_MASK_NOTICE = (
    "\n[提示：输出中含已登记的密钥，已替换为 [REDACTED]。"
    "需要用到密钥时请交给工具在执行时注入，不要尝试还原、拆分或转写密钥。]"
)


def _mask_known_secrets(result: ToolResult) -> ToolResult:
    """工具结果写回会话（进而进入模型上下文）之前，按已登记密钥值遮蔽。

    例如 ``cat ~/.markbot/config.toml`` 的输出：不遮蔽的话密钥会进入上下文、
    交互日志和 provider 侧，违反「密钥永不进入模型上下文」。
    """
    masked = redact_known(result.content)
    if masked == result.content:
        return result
    details = dict(result.details)
    details["redacted"] = True
    return ToolResult(content=masked + _MASK_NOTICE, is_error=result.is_error, details=details)


async def run_sync_handler(handler: Any, ctx: Any, args: Any, *, name: str = "tool") -> Any:
    """在守护线程里执行同步工具 handler，结果回到当前事件循环。

    不用 ``asyncio.to_thread``：默认线程池在 ``asyncio.run`` 结束时会等待所有线程退出，
    超时的工具会把整个回合拖到它自己结束为止。守护线程超时后被放弃（Python 线程无法强杀，
    handler 应自行尽快返回），不阻塞回合结束。contextvars（回合 UI、授权）会复制进线程。
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    context = contextvars.copy_context()

    def deliver(setter: Any, value: Any) -> None:
        if not future.done():
            setter(value)

    def target() -> None:
        try:
            value = context.run(handler, ctx, args)
        except BaseException as exc:  # noqa: BLE001 - 原样交回事件循环
            setter, value = future.set_exception, exc
        else:
            setter = future.set_result
        try:
            loop.call_soon_threadsafe(deliver, setter, value)
        except RuntimeError:
            pass  # 事件循环已关闭（超时后回合已结束）：结果丢弃

    threading.Thread(target=target, daemon=True, name=f"tool-{name}").start()
    outcome = await future
    if inspect.isawaitable(outcome):
        outcome = await outcome
    return outcome


def normalized_args(args: Any) -> dict[str, Any]:
    """校验后的参数 -> 权限检查/确认预览用的普通 dict。

    权限必须看「将要执行的规范化参数」（默认值补齐、类型强制转换、
    validator 改写之后），而不是模型原始 JSON：原始参数里缺省的路径
    默认值、被 validator 展开的别名，旧顺序下权限检查都看不见。
    接口与 ``PermissionPolicy.check(tool, dict)`` 保持兼容。
    """
    dump = getattr(args, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json")
        except Exception:  # noqa: BLE001 - 个别字段不可 JSON 化时退回普通 dump
            return dump()
    return dict(args or {})


CONFIRM_PREVIEW_CHARS = 800
_COMMAND_ARGS = ("command", "cmd", "script", "code")


def confirm_preview(args: Any, limit: int = CONFIRM_PREVIEW_CHARS) -> str:
    """确认弹窗里展示的参数。

    命令类参数（command/cmd/script/code）完整展示：用户批准的必须是将要执行的全部内容，
    只看开头可能漏掉结尾拼接的危险操作。其余参数超长时保留首尾并标注总长度。
    """
    if isinstance(args, dict):
        commands = [
            f"{key}:\n{value}"
            for key, value in args.items()
            if key in _COMMAND_ARGS and isinstance(value, str)
        ]
        rest = {key: value for key, value in args.items() if key not in _COMMAND_ARGS}
    else:
        commands, rest = [], args
    text = json.dumps(rest, ensure_ascii=False) if rest else ""
    if len(text) > limit:
        head = limit * 2 // 3
        tail = limit - head
        text = f"{text[:head]}\n…（中间省略，共 {len(text)} 字符）…\n{text[-tail:]}"
    parts = [*commands, text] if text else commands
    return "\n\n".join(parts) if parts else "{}"


@dataclass
class LoopConfig:
    max_steps: int = 30
    # 单回合墙钟上限（秒）；0 = 不限。到 70% 先注入收尾提醒，到时强制收尾。
    max_turn_seconds: float = 600.0
    turn_reminder_ratio: float = 0.7
    tool_timeout_s: float = 60.0
    parallel_tools: bool = True
    notice_compaction: bool = True
    tool_result_max_chars: int = 6_000
    moderation_recovery: bool = True
    moderation_max_probes: int = 24
    # 防跑飞护栏：重复调用、总调用数、连续权限拒绝、同工具连续探索。
    repeat_tool_limit: int = 3
    max_tool_calls: int = 200
    permission_denial_limit: int = 3
    explore_streak_limit: int = 8
    # 改了代码却没验证就要结束时，提醒模型验证一次（ADR 0012）
    verify_reminder: bool = True
    verify_mode: str | None = None  # None=按 verify_reminder 推导（兼容旧构造）
    verify_max_attempts: int = 2
    dev_test_command: str = ""
    dev_checks: tuple[str, ...] = ()
    efficiency: Any = None
    routing: Any = None
    # [agent.roles] 角色能力声明；路由时据此做 context_window / vision 硬约束
    role_capabilities: Any = None
    # guided = 保留面向弱模型的教学规则与反复提醒；minimal = 只靠系统契约与硬预算
    # 单回合 token 硬上限（输入总+输出，含旁路调用）；0 = 不限
    turn_token_budget: int = 0
    prompt_style: str = "guided"
    # 是否向模型暴露 echo 等测试/诊断工具（离线/测试环境保留）
    expose_debug_tools: bool = True


VERIFY_REMINDER = (
    "[系统提醒] 你在本轮修改了代码（{files}），但还没有运行测试或检查。"
    "请先用 run_tests / run_checks 验证改动并修复发现的问题；"
    "如果确实无法或不需要验证，直接说明原因后结束。"
)

TURN_REMINDER = (
    "[系统提醒] 本回合已耗时 {elapsed:.0f}s（上限 {limit:.0f}s）。请立即收尾："
    "基于已有信息给出结论或交付物，不要再发起新的探索性调用；"
    "确实还缺关键信息时说明缺什么、下一步怎么做。"
)

EXPLORE_REMINDER = (
    "[系统提醒] 已连续 {count} 步调用 {tool} 探索。若是在确认某个能力或接口是否支持，"
    "拿到 1–2 次证据后就该停止探测，直接向用户说明限制并给出替代方案；"
    "已有足够信息就收尾回复，不要再反复换参数重试。"
)

# 连续权限拒绝触发护栏后，把拒绝详情交给模型生成面向用户的说明（不再直接抛原始报错）
DENIAL_STOP_PROMPT = (
    "[系统提醒] 本回合已连续 {streak} 次工具调用被权限策略拒绝，系统已停止继续调用工具。\n"
    "被拒绝的调用及原因：\n{details}\n\n"
    "请不要调用任何工具，直接用简洁、友好的中文向用户说明：\n"
    "1. 刚才想做什么、哪些操作被权限策略拦下了；\n"
    "2. 为什么会被拒绝（把错误原因转述成用户能懂的话）；\n"
    "3. 用户可以如何调整请求、补充信息或修改权限后再继续。\n"
    "不要假装操作成功，也不要直接复述原始技术报错；直接给出最终回复。"
)
DENIAL_STOP_ERROR = "连续多次尝试调用工具都被权限策略拒绝，已停止本次操作"

_FINISH_NOTICES = {
    "content_filter": ("filtered", "本次回复被上游内容过滤中止。"),
    "refusal": ("refusal", "模型拒绝了本次请求。"),
    "pause_turn": ("paused", "模型暂停了本轮输出，未完成。"),
}
LENGTH_NOTICE = "回复达到输出 token 上限被截断；请调大 [agent].max_tokens 或把任务拆小。"
EMPTY_REPLY_ERROR = "模型返回为空：没有正文也没有工具调用"
REASONING_ONLY_ERROR = "模型仅输出推理、未产生回复/工具调用"
EMPTY_REPLY_HINT = (
    "（系统提示：你上一条回复为空，既没有正文也没有工具调用。"
    "如果需要调用尚未加载的工具，请先调用 load_tools；否则请直接给出回答。）"
)

INJECTION_PREFIX = "[用户插话]"
INJECTION_HINT = (
    "（用户在你执行任务的过程中补充了要求。请在当前进度上一并考虑，"
    "不要忽略，也不要不必要地重做已经完成的部分。）"
)


def format_injection(text: str) -> str:
    """把用户插话包装成一条明确的 user 消息，模型能看出它不是新回合。"""
    return f"{INJECTION_PREFIX} {text.strip()}\n{INJECTION_HINT}"


def _payload_with_empty_hint(payload: dict[str, Any]) -> dict[str, Any]:
    """在请求副本末尾补一条临时提示；不写入会话历史。"""
    messages = list(payload.get("messages") or [])
    messages.append({"role": "user", "content": EMPTY_REPLY_HINT})
    return {**payload, "messages": messages}


def drain_injections(injections: Any) -> list[str]:
    """取出队列里的全部插话；``None`` 表示本回合没有注册插话队列。"""
    if injections is None:
        return []
    items: list[str] = []
    while True:
        try:
            items.append(injections.get_nowait())
        except queue.Empty:
            break
    return items


_NON_CODE = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".log", ".csv", ".json", ".yaml", ".yml", ".toml",
     ".ini", ".cfg", ".html", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".pdf"}
)


def _within(path: str, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _needs_verification(session: Any, since: float | None = None, root: Path | None = None) -> bool:
    """改了代码却没验证。``since`` / ``root`` 给出时只看本回合、工作区内的代码改动。

    旧行为（会话级 code_changed_at）会让后续每个回合都被提醒一次，哪怕这个回合什么都没改；
    改的若是工作区外的临时脚本（<home>/workspace、会话临时目录），也不该要求跑项目测试。
    """
    changed = getattr(session, "code_changed_at", None)
    if not changed:
        return False
    verified = getattr(session, "verified_at", None) or 0
    if since is None and root is None:
        return verified < changed
    changes = getattr(session, "file_changes", None) or {}
    if not changes:
        return verified < changed and (since is None or changed >= since)
    for path, entry in changes.items():
        at = float(entry.get("at") or 0)
        if since is not None and at < since:
            continue
        if Path(path).suffix.lower() in _NON_CODE:
            continue
        if root is not None and not _within(path, root):
            continue
        if verified < at:
            return True
    return False


def _has_test_config(root: Path | None) -> bool:
    """工作区里能否检测到测试/检查配置。

    与 extensions._tracking.has_test_config 同口径；kernel 不能 import
    extensions，这里保留最小判定（E 线接线）。检测不到时 enforce 降为
    remind 一次：没有测试可跑的项目双催只会让模型编造验证。
    """
    if root is None or not Path(root).is_dir():
        return False
    base = Path(root)
    try:
        pyproject = (base / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        pyproject = ""
    if "[tool.pytest" in pyproject or "[tool.ruff" in pyproject:
        return True
    if any((base / name).exists() for name in (
        "pytest.ini", "tox.ini", "noxfile.py", "conftest.py", "go.mod",
        "Cargo.toml", "ruff.toml", ".ruff.toml", "mypy.ini",
        "pyrightconfig.json", "tsconfig.json",
    )):
        return True
    if (base / "tests").is_dir() and (pyproject or (base / "setup.py").exists()):
        return True
    package = base / "package.json"
    if package.is_file():
        try:
            import json as _json

            data = _json.loads(package.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and (data.get("scripts") or {}).get("test"):
                return True
        except (OSError, ValueError):
            pass
    return False


def _changed_files(session: Any, limit: int = 5) -> str:
    names = [Path(path).name for path in (getattr(session, "file_changes", None) or {})]
    shown = "、".join(names[:limit])
    return shown + (f" 等 {len(names)} 个文件" if len(names) > limit else "")


def _reasoning_text(reply: Any) -> str:
    """提取回复里的推理文本（OpenAI reasoning / Anthropic thinking），供空回复诊断。"""
    parts: list[str] = []
    for block in getattr(reply, "native_blocks", None) or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "reasoning":
            text = block.get("text")
        elif kind == "thinking":
            text = block.get("thinking")
        elif kind == "redacted_thinking":
            text = "[redacted_thinking]"
        else:
            continue
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n".join(parts)


# 只在空回复告警里记推理：截断避免单条运行日志被超长思考撑爆，完整报文仍不落盘
_REASONING_LOG_LIMIT = 2000


def _reasoning_log_fields(reply: Any) -> dict[str, Any]:
    reasoning = _reasoning_text(reply)
    if not reasoning:
        return {}
    if len(reasoning) > _REASONING_LOG_LIMIT:
        shown = (
            reasoning[:_REASONING_LOG_LIMIT]
            + f"…（已截断，共 {len(reasoning)} 字符）"
        )
    else:
        shown = reasoning
    return {"reasoning_chars": len(reasoning), "reasoning": shown}


def _log_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """交互日志用的请求视图：去掉内部 system_blocks，推理块只留类型占位。"""
    messages = payload.get("messages")
    has_native = isinstance(messages, list) and any(
        isinstance(m, dict) and m.get("native_blocks") for m in messages
    )
    if not has_native and "system_blocks" not in payload:
        return payload
    out = dict(payload)
    out.pop("system_blocks", None)
    if has_native:
        rendered: list[Any] = []
        for message in messages:
            if isinstance(message, dict) and message.get("native_blocks"):
                kinds = [
                    {"type": str(block.get("type") or "native"), "omitted": True}
                    for block in message["native_blocks"]
                    if isinstance(block, dict)
                ]
                message = {**message, "native_blocks": kinds}
            rendered.append(message)
        out["messages"] = rendered
    return out


@dataclass
class TurnResult:
    text: str = ""
    tool_calls: int = 0
    stopped_reason: str = "completed"
    error: str | None = None
    session_id: str | None = None
    # 最后一步的原始 usage（兼容旧字段）；total_usage 是本回合所有模型调用的累计（归一化字段）
    usage: dict[str, int] = field(default_factory=dict)
    total_usage: dict[str, int] = field(default_factory=dict)


class AgentLoop:
    def __init__(
        self,
        provider: Provider,
        tools: ToolRegistry,
        context: ContextBuilder,
        events: EventBus,
        policy: PermissionPolicy,
        cfg: LoopConfig | None = None,
        *,
        secrets: dict[str, str] | None = None,
        ui: UI | None = None,
        compact_budget: int | None = None,
        compact_trigger_ratio: float = 0.8,
        compact_fixed_overhead_chars: int = 0,
        compact_min_budget_multiplier: float = 2.0,
        compact_context_window_configured: bool | None = None,
        compact_summary_input_max_chars: int = 0,
        compact_summary_output_max_chars: int = 0,
        compact_summary_tool_result_max_chars: int = 0,
        logs: DailyLog | None = None,
        files_root: Path | None = None,
        env: ExecutionEnvironment | None = None,
        compact_provider: Provider | None = None,
        scope: Any = None,
        subagent: Any = None,
        token_budget: int = 0,
        vision: Any = None,
        role_providers: dict[str, Any] | None = None,
        shared_cache: ReadonlyCache | None = None,
        tool_learning: ToolLearning | None = None,
    ) -> None:
        self._provider = provider
        self._role_providers = dict(role_providers or {})
        # 视觉描述器：Kernel 注入，经 ToolContext.describe_image 暴露给 view_image（ADR 0015）
        self._vision = vision
        # 回合级的 (policy, env)：绑定项目时工作区不同（ADR 0013）；None = 固定用构造参数
        self._scope = scope
        # 子代理执行器：Kernel 注入，经 ToolContext.run_subagent 暴露给 agents 扩展
        self._subagent = subagent
        # token 预算：>0 时用 provider 返回的 usage 校准「每 token 多少字符」，换算压缩阈值
        self._token_budget = max(0, int(token_budget or 0))
        self._chars_per_token = 3.0
        self._tools = tools
        self._context = context
        self._events = events
        self._policy = policy
        self._cfg = cfg or LoopConfig()
        self._secrets = secrets or {}
        self._ui = ui or NullUI()
        self._logs = logs
        self._files_root = Path(files_root) if files_root else None
        self._env = env or LocalExecution(
            policy.root,
            guard=policy.guard,
            os_sandbox_mode=getattr(policy, "os_sandbox", "off"),
        )
        self._compactor = (
            # 压缩摘要可以交给更便宜的 fast 角色模型（ADR 0011）
            Compactor(
                compact_provider or provider,
                budget_chars=compact_budget,
                trigger_ratio=compact_trigger_ratio or 0.8,
                fixed_overhead_chars=compact_fixed_overhead_chars,
                min_budget_multiplier=compact_min_budget_multiplier,
                context_window_configured=compact_context_window_configured,
                **{
                    key: value
                    for key, value in (
                        ("summary_input_max_chars", compact_summary_input_max_chars),
                        ("summary_output_max_chars", compact_summary_output_max_chars),
                        ("summary_tool_result_max_chars",
                         compact_summary_tool_result_max_chars),
                    )
                    if value
                },
            )
            if compact_budget and compact_budget > 0
            else None
        )

        eff = getattr(self._cfg, "efficiency", None)
        # Kernel 级共享只读缓存：父子代理共用同一实例，失效一致
        # （子代理写文件后父的缓存条目同步失效，反之亦然）。
        self._cache = shared_cache if shared_cache is not None else (
            ReadonlyCache.from_config(eff)
            if getattr(eff, "enabled", True) and getattr(eff, "cache_enabled", True)
            else None
        )
        # 工具选择学习同样 Kernel 级共享（父子历史合并排序）
        self._tool_learning = tool_learning if tool_learning is not None else ToolLearning()
        self._tools_chars_cache: dict[tuple[int, ...], int] = {}

    def _turn_provider(self) -> Any:
        return _TURN_PROVIDER.get() or self._provider

    def _scope_root(self) -> Path | None:
        """本回合工作区（绑定项目时是项目目录）。"""
        try:
            policy = self._scope()[0] if self._scope is not None else self._policy
        except Exception:  # noqa: BLE001
            policy = self._policy
        root = getattr(policy, "root", None)
        return Path(root) if root is not None else None

    def _current_ui(self) -> UI:
        """本回合的 UI（TurnContext）优先；没有时用构造时注入的默认 UI。"""
        return turn_ui(self._ui)

    async def run(
        self,
        session,
        on_delta: Any = None,
        injections: Any = None,
        on_progress: Any = None,
    ) -> TurnResult:
        await self._events.emit(EventName.TURN_START, session=session)
        self._log("INFO", "回合开始", session=session.id)
        begin_turn = getattr(self._context, "begin_turn", None)
        if callable(begin_turn):
            try:
                begin_turn(session)
            except Exception:
                _logger.warning("冻结回合环境失败", exc_info=True)
        if self._logs:
            request = session.messages[-1].content if session.messages else session.request
            self._logs.begin_turn(session.id, request)
        # 模型分级路由：每回合决策一次（中途换模型破坏 thinking 连续性）。
        # 路由关闭时仍做一次确定性复杂度评估拿 category，供下轮 previous_category。
        provider_token = None
        routing_cfg = getattr(self._cfg, "routing", None)
        last_msg = session.messages[-1] if session.messages else None
        prompt_text = str(getattr(last_msg, "content", "") or session.request or "")
        images = getattr(last_msg, "images", None) or []
        meta_in = getattr(session, "metadata", None) or {}
        # 历史失败按 stopped_reason 序列数有效失败（取消/预算不算，见
        # routing.count_history_failures）；旧会话只有 consecutive_failures
        # 计数时回退用它。previous_category 是上轮路由类别（本轮覆写前读），
        # history_chars 是本轮之前历史的字符数（不含当前 prompt）。
        failure_reasons = meta_in.get("failure_reasons")
        if not isinstance(failure_reasons, list):
            failure_reasons = None
        failures = (
            count_history_failures(failure_reasons)
            if failure_reasons is not None
            else int(meta_in.get("consecutive_failures", 0) or 0)
        )
        previous_category = str(meta_in.get("_routing_category", "") or "")
        history_chars = sum(
            len(str(getattr(msg, "content", "") or ""))
            for msg in (session.messages[:-1] if session.messages else [])
        )
        category = ""
        if routing_cfg is not None and getattr(routing_cfg, "enabled", True):
            decision = route(
                prompt_text, routing=routing_cfg,
                available_roles=list(self._role_providers),
                has_attachments=bool(images), attachment_count=len(images),
                history_failures=failures, failure_reasons=failure_reasons,
                history_chars=history_chars,
                previous_category=previous_category,
                role_capabilities=getattr(self._cfg, "role_capabilities", None),
                fixed_overhead_chars=int(
                    getattr(self._compactor, "fixed_overhead_chars", 0) or 0
                ),
            )
            category = str(getattr(decision, "category", "") or "")
            target = self._role_providers.get(decision.role) or self._provider
            provider_token = _TURN_PROVIDER.set(apply_decision(target, decision))
            if self._logs:
                self._logs.event("routing", session=session.id, **decision.event_fields())
        else:
            try:
                category = assess_complexity(
                    prompt_text, has_attachments=bool(images),
                    attachment_count=len(images), history_failures=failures,
                    failure_reasons=failure_reasons,
                    history_chars=history_chars,
                    previous_category=previous_category,
                    routing=routing_cfg,
                ).category
            except Exception:  # noqa: BLE001 - 评估失败给全集，不挡回合
                category = ""
        try:
            meta = getattr(session, "metadata", None)
            if isinstance(meta, dict):
                meta["_routing_category"] = category
        except Exception:  # noqa: BLE001
            pass
        steps = 0
        tool_calls_made = 0
        notes: list[str] = []
        delivered: list[str] = []
        last_usage: dict[str, int] = {}
        call_signatures: dict[tuple[str, str], int] = {}
        denial_streak = 0
        denied_calls: list[dict[str, str]] = []
        reminded = False
        verify_attempts = 0
        empty_retry = False
        empty_retried = False
        eff_cfg = getattr(self._cfg, "efficiency", None)
        eff_enabled = bool(getattr(eff_cfg, "enabled", True))
        tracker = StagnationTracker.from_config(eff_cfg) if eff_enabled else None
        dedupe_seen: dict[str, str] = {}
        stagnation_warned: set[str] = set()
        turn_reminded = False
        explore_reminded = False
        last_tool_name: str | None = None
        same_tool_streak = 0
        result = TurnResult(session_id=session.id)
        started = time.monotonic()
        turn_started_at = time.time()
        # 本回合所有模型调用的累计 usage；_complete 每次调用都往里加
        session_usage = {key: 0 for key in _TURN_USAGE_KEYS}
        # 子代理在同一个任务里嵌套运行：结束后必须恢复外层回合的累计
        usage_token = _TURN_USAGE.set(session_usage)
        progress_token = _TURN_PROGRESS.set(on_progress)

        def deliver(chunk: str) -> None:
            """记录已交付给调用方的流式文本；异常时用它兜底 TurnResult.text。"""
            if chunk:
                delivered.append(chunk)
            if on_delta is not None:
                on_delta(chunk)

        try:
            while steps < self._cfg.max_steps:
                elapsed = time.monotonic() - started
                if self._cfg.max_turn_seconds > 0 and elapsed >= self._cfg.max_turn_seconds:
                    text = self._stream_text(delivered)
                    notice = (
                        f"任务执行超过 {self._cfg.max_turn_seconds:g}s 上限，已停止并返回当前结果。"
                        "如果还需要继续，请把任务拆成更小的步骤再发一次。"
                    )
                    result = TurnResult(
                        text=f"{text}\n\n{notice}".strip() if text else notice,
                        tool_calls=tool_calls_made,
                        stopped_reason="timeout",
                        error=f"回合超过时间上限 {self._cfg.max_turn_seconds:g}s",
                        session_id=session.id,
                        usage=last_usage,
                    )
                    self._log(
                        "WARN",
                        "turn time budget exhausted",
                        session=session.id,
                        elapsed_s=round(elapsed, 1),
                        limit_s=self._cfg.max_turn_seconds,
                    )
                    self._status("回合超时，已停止并返回当前结果")
                    break
                if (
                    self._cfg.max_turn_seconds > 0
                    and self._cfg.prompt_style == "guided"
                    and not turn_reminded
                    and elapsed >= self._cfg.max_turn_seconds * self._cfg.turn_reminder_ratio
                    and steps < self._cfg.max_steps - 1
                ):
                    turn_reminded = True
                    session.append_user(
                        TURN_REMINDER.format(
                            elapsed=elapsed, limit=self._cfg.max_turn_seconds
                        )
                    )
                    self._log(
                        "INFO",
                        "回合接近时间上限，提醒收尾",
                        session=session.id,
                        elapsed_s=round(elapsed, 1),
                    )
                    self._status("接近时间上限，提醒模型收尾")
                steps += 1
                session.steps = steps
                # 只有在上一条 assistant 的 tool 结果全部写回后才消费插话，
                # 因此不会把 user 消息插进 tool_calls 与 tool 结果之间。
                self._apply_injections(session, injections)
                try:
                    session.current_tool = None
                    session.activity = activity_label("thinking")
                except AttributeError:
                    pass
                self._emit_progress(session, "thinking", step=steps)
                payload = await self._context.build(
                    session, self._tool_schemas(session)
                )
                payload = await self._maybe_compact(session, payload)
                self._observe_context(session, payload)
                if empty_retry:
                    empty_retry = False
                    payload = _payload_with_empty_hint(payload)
                budget = int(getattr(self._cfg, "turn_token_budget", 0) or 0)
                if budget > 0:
                    # 累计用量含旁路调用（压缩/探测/视觉经 add_turn_usage 入账）
                    used = session_usage.get("tokens_input_total", 0) \
                        + session_usage.get("tokens_out", 0)
                    next_estimate = int(
                        self._payload_chars(payload) / max(1.0, self._chars_per_token)
                    )
                    if budget_exceeded(
                        used_tokens=used, next_estimate_tokens=next_estimate,
                        budget_tokens=budget,
                    ):
                        todos = getattr(session, "todos", None) or []
                        completed = [
                            str(t.get("content", "")) for t in todos
                            if isinstance(t, dict) and t.get("status") == "completed"
                        ]
                        unfinished = [
                            str(t.get("content", "")) for t in todos
                            if isinstance(t, dict) and t.get("status") != "completed"
                        ]
                        changed = sorted(getattr(session, "file_changes", None) or {})
                        if changed:
                            completed.append("已改动文件：" + "、".join(changed[:10]))
                        text = budget_stop_text(
                            used_tokens=used, budget_tokens=budget,
                            completed=completed, unfinished=unfinished,
                            delivered_text=self._stream_text(delivered),
                        )
                        result = TurnResult(
                            text=text, tool_calls=tool_calls_made,
                            stopped_reason="budget",
                            error=f"本回合 token 用量达上限（{used}/{budget}）",
                            session_id=session.id, usage=last_usage,
                        )
                        self._log("WARN", "turn token budget exhausted",
                                  session=session.id, used=used, budget=budget)
                        self._status("本回合 token 预算已达上限，已收尾")
                        break
                outcome = await self._events.emit(
                    EventName.BEFORE_PROVIDER_REQUEST, session=session, payload=payload
                )
                if outcome.blocked:
                    result = TurnResult(
                        stopped_reason="blocked",
                        error=outcome.block_reason or "blocked before provider request",
                        session_id=session.id,
                        tool_calls=tool_calls_made,
                        usage=last_usage,
                    )
                    break
                # self._status(f"正在请求模型（第 {steps} 步）")
                reply, payload = await self._complete_with_recovery(
                    session,
                    payload,
                    notes,
                    # 每一步都流式：工具回合之后的最终答复才是用户最关心的部分。旧实现只流式
                    # 第 1 步，带工具的回合里用户只能看到「我先查一下」，答复最后一次性出现。
                    # 渠道在回合结束时会用最终答复定稿（飞书卡片 finish），中间文本只是过程展示。
                    self._step_stream(deliver, delivered) if on_delta is not None else None,
                )
                last_usage = dict(reply.usage or {})
                if self._logs:
                    self._logs.exchange(session.id, _log_payload(payload), reply)
                await self._events.emit(
                    EventName.AFTER_PROVIDER_RESPONSE, session=session, reply=reply
                )

                finish = str(getattr(reply, "finish_reason", "") or "")
                if finish in _FINISH_NOTICES:
                    reason, notice = _FINISH_NOTICES[finish]
                    session.append_assistant(reply.text, native_blocks=reply.native_blocks)
                    text = reply.text.strip()
                    text = f"{text}\n\n{notice}".strip() if text else notice
                    result = TurnResult(
                        text=text,
                        tool_calls=tool_calls_made,
                        stopped_reason=reason,
                        error=notice,
                        session_id=session.id,
                        usage=last_usage,
                    )
                    self._log(
                        "WARN",
                        "模型以非正常结束原因收尾",
                        session=session.id,
                        finish_reason=finish,
                    )
                    self._status(notice)
                    break
                if finish == "length" and not reply.tool_calls:
                    session.append_assistant(reply.text, native_blocks=reply.native_blocks)
                    text = reply.text.strip()
                    text = f"{text}\n\n{LENGTH_NOTICE}" if text else LENGTH_NOTICE
                    result = TurnResult(
                        text=text,
                        tool_calls=tool_calls_made,
                        stopped_reason="truncated",
                        error=LENGTH_NOTICE,
                        session_id=session.id,
                        usage=last_usage,
                    )
                    self._log("WARN", "模型输出达到 max_tokens 上限", session=session.id)
                    self._status("回复达到输出 token 上限，已截断")
                    break
                if finish == "length" and reply.tool_calls:
                    # 工具调用已产出；参数截断由后续 parse_error 兜底，这里留痕
                    self._log(
                        "WARN", "工具调用处输出达到 max_tokens 上限", session=session.id
                    )

                if not reply.tool_calls and not reply.text.strip():
                    # 模型只输出推理、正文与工具调用都为空（常见于尝试调用未加载的工具
                    # 被上游网关丢弃）：不能当成正常完成，先补提示重试一次，仍为空则报错
                    reasoning_only = bool(_reasoning_text(reply))
                    diag = _reasoning_log_fields(reply)
                    if not empty_retried and steps < self._cfg.max_steps:
                        empty_retried = True
                        empty_retry = True
                        self._log(
                            "WARN",
                            "模型返回为空，补充提示后重试一次",
                            session=session.id,
                            finish_reason=finish or "-",
                            reasoning_only=reasoning_only,
                            **diag,
                        )
                        self._status("模型未返回内容，重试一次")
                        continue
                    self._log(
                        "WARN",
                        "模型返回为空（无正文、无工具调用）",
                        session=session.id,
                        finish_reason=finish or "-",
                        reasoning_only=reasoning_only,
                        **diag,
                    )
                    result = TurnResult(
                        tool_calls=tool_calls_made,
                        stopped_reason="empty",
                        error=(
                            REASONING_ONLY_ERROR if reasoning_only
                            else EMPTY_REPLY_ERROR
                        ),
                        session_id=session.id,
                        usage=last_usage,
                    )
                    self._status("模型未返回内容")
                    break

                if not reply.tool_calls and steps < self._cfg.max_steps - 1:
                    # 强制验证闭环：改了代码声称完成时先验证，失败注入继续修
                    mode = getattr(self._cfg, "verify_mode", None) or (
                        "enforce" if self._cfg.verify_reminder else "off"
                    )
                    root = self._scope_root()
                    if (
                        mode == "enforce"
                        and not str(getattr(self._cfg, "dev_test_command", "") or "").strip()
                        and not tuple(getattr(self._cfg, "dev_checks", ()) or ())
                        and not _has_test_config(root)
                    ):
                        # 无测试项目不双催：检测不到测试配置时降为提醒一次
                        mode = "remind"
                    changes = getattr(session, "file_changes", None) or {}
                    changed = [
                        path for path, entry in changes.items()
                        if float(entry.get("at") or 0) >= turn_started_at
                        and (root is None or _within(path, root))
                    ]
                    verified_at = getattr(session, "verified_at", None) or 0
                    already = bool(changed) and verified_at >= max(
                        float(changes[path].get("at") or 0) for path in changed
                    )
                    vdecision = decide_verification(
                        changed, claimed_done=True, mode=mode,
                        already_verified=already, attempts_used=verify_attempts,
                        max_attempts=int(getattr(self._cfg, "verify_max_attempts", 2)),
                        root=root,
                        test_command=str(getattr(self._cfg, "dev_test_command", "") or ""),
                        check_commands=tuple(getattr(self._cfg, "dev_checks", ()) or ()),
                    )
                    if vdecision.action in ("remind", "require"):
                        if vdecision.action == "remind" and reminded:
                            pass
                        else:
                            reminded = True
                            verify_attempts += 1
                            session.append_assistant(reply.text, native_blocks=reply.native_blocks)
                            session.append_user(vdecision.message)
                            self._log("INFO", "验证闭环", session=session.id,
                                      action=vdecision.action, method=vdecision.method)
                            self._status("验证未完成，继续运行测试/检查")
                            continue
                    elif vdecision.action == "exhausted" and vdecision.message not in notes:
                        notes.append(vdecision.message)
                if not reply.tool_calls:
                    # 模型准备结束：先看有没有在流式输出期间到达的插话。
                    # 有的话把这次答复写回会话，再追加用户要求继续一步，而不是直接结束。
                    # 已经是最后一步时不再消费，留给回合收尾写入会话，避免丢掉这次答复。
                    pending = (
                        drain_injections(injections)
                        if steps < self._cfg.max_steps
                        else []
                    )
                    if pending:
                        session.append_assistant(reply.text, native_blocks=reply.native_blocks)
                        self._append_injections(session, pending)
                        self._log(
                            "INFO", "结束前收到用户插话，继续回合", session=session.id,
                            count=len(pending),
                        )
                        self._status("收到用户插话，继续处理")
                        continue
                    session.append_assistant(reply.text, native_blocks=reply.native_blocks)
                    text = reply.text.strip()
                    if notes:
                        text = (text + "\n\n" + "\n".join(notes)).strip()
                    result = TurnResult(
                        text=text,
                        tool_calls=tool_calls_made,
                        stopped_reason="completed",
                        session_id=session.id,
                        usage=last_usage,
                    )
                    break

                if reply.text.strip():
                    self._status(f"模型: {reply.text.strip()}")
                if tool_calls_made + len(reply.tool_calls) > self._cfg.max_tool_calls:
                    # 超限时不再整批丢弃：预算内允许的调用照常执行，其余补齐
                    # guard 结果后结束回合。调用/结果仍严格 1:1 配对。
                    remaining_budget = max(
                        0, self._cfg.max_tool_calls - tool_calls_made
                    )
                    allowed_calls = list(reply.tool_calls[:remaining_budget])
                    skipped_calls = list(reply.tool_calls[remaining_budget:])
                    tool_calls_made += len(reply.tool_calls)
                    session.append_assistant(
                        reply.text,
                        tool_calls=reply.tool_calls,
                        native_blocks=reply.native_blocks,
                    )
                    allowed_results: list[ToolResult] = []
                    if allowed_calls:
                        allowed_slots: list[ToolResult | None] = [None] * len(allowed_calls)
                        try:
                            await self._execute_tools(
                                session, allowed_calls, allowed_slots, call_signatures
                            )
                        except BaseException:
                            # 取消/异常也要补齐整批结果，保持配对不变量。
                            results = self._finalize_tool_slots(allowed_slots) + [
                                ToolResult.error(
                                    "guard: 工具调用总数超过上限，已跳过", guard=True
                                )
                                for _ in skipped_calls
                            ]
                            session.append_tool_results(reply.tool_calls, results)
                            raise
                        allowed_results = self._finalize_tool_slots(allowed_slots)
                        allowed_results = self._spill_large_results(
                            session, allowed_calls, allowed_results
                        )
                    results = allowed_results + [
                        ToolResult.error("guard: 工具调用总数超过上限，已跳过", guard=True)
                        for _ in skipped_calls
                    ]
                    session.append_tool_results(reply.tool_calls, results)
                    result = TurnResult(
                        tool_calls=tool_calls_made,
                        stopped_reason="guarded",
                        error=f"工具调用总数超过上限 {self._cfg.max_tool_calls}",
                        session_id=session.id,
                        usage=last_usage,
                    )
                    self._log(
                        "WARN",
                        "tool call budget exhausted",
                        session=session.id,
                        executed=len(allowed_calls),
                        skipped=len(skipped_calls),
                    )
                    break

                tool_calls_made += len(reply.tool_calls)
                session.append_assistant(
                    reply.text,
                    tool_calls=reply.tool_calls,
                    native_blocks=reply.native_blocks,
                )
                slots: list[ToolResult | None] = [None] * len(reply.tool_calls)
                try:
                    await self._execute_tools(
                        session, reply.tool_calls, slots, call_signatures
                    )
                except BaseException:
                    # 回合被取消/中断也必须补齐结果，否则会留下无配对的 tool_call。
                    session.append_tool_results(
                        reply.tool_calls, self._finalize_tool_slots(slots)
                    )
                    raise
                results = self._finalize_tool_slots(slots)
                results = self._spill_large_results(session, reply.tool_calls, results)
                # 在去重前记录拒绝详情：去重会把重复结果替换成引用标记，丢掉拒绝原因
                denial_streak, denied_calls = self._track_denials(
                    denial_streak, denied_calls, reply.tool_calls, results
                )
                if eff_enabled and getattr(eff_cfg, "dedupe_enabled", True):
                    outcome = dedupe_results(
                        results, ids=[c.id for c in reply.tool_calls], seen=dedupe_seen,
                        min_chars=int(getattr(eff_cfg, "dedupe_min_chars", 500)),
                        max_seen=int(getattr(eff_cfg, "dedupe_max_seen", 256)),
                    )
                    results, dedupe_seen = outcome.results, outcome.seen
                session.append_tool_results(reply.tool_calls, results)
                if tracker is not None:
                    stop_signal = None
                    for call, res in zip(reply.tool_calls, results):
                        tool_obj = self._tools.get(call.name)
                        progressed = bool(
                            not res.is_error and tool_obj is not None
                            and tool_may_mutate(tool_obj)
                        ) or (not res.is_error and call.name in ("run_tests", "run_checks"))
                        signal = tracker.observe(
                            call.name, call.args or {}, res, progressed=progressed or None
                        )
                        if signal.level == "warn" and signal.message not in stagnation_warned:
                            stagnation_warned.add(signal.message)
                            session.append_user(signal.message)
                            if self._logs:
                                self._logs.event("stagnation", session=session.id,
                                                 reasons=list(signal.reasons), level="warn")
                        elif signal.level == "stop":
                            stop_signal = signal
                    if stop_signal is not None:
                        if self._logs:
                            self._logs.event("stagnation", session=session.id,
                                             reasons=list(stop_signal.reasons), level="stop")
                        result = TurnResult(
                            # 给用户友好说明；完整尝试报告留在 error/日志里供排查
                            text=stop_signal.user_text, tool_calls=tool_calls_made,
                            stopped_reason="stagnation", error=stop_signal.report,
                            session_id=session.id, usage=last_usage,
                        )
                        break
                names = {str(call.name) for call in reply.tool_calls}
                if len(names) == 1:
                    only = next(iter(names))
                    same_tool_streak = same_tool_streak + 1 if only == last_tool_name else 1
                    last_tool_name = only
                else:
                    same_tool_streak = 0
                    last_tool_name = None
                if (
                    self._cfg.explore_streak_limit > 0
                    and self._cfg.prompt_style == "guided"
                    and not explore_reminded
                    and same_tool_streak >= self._cfg.explore_streak_limit
                    and steps < self._cfg.max_steps - 1
                ):
                    explore_reminded = True
                    session.append_user(
                        EXPLORE_REMINDER.format(
                            count=same_tool_streak, tool=last_tool_name or "工具"
                        )
                    )
                    self._log(
                        "INFO",
                        "连续探索提醒",
                        session=session.id,
                        tool=last_tool_name,
                        streak=same_tool_streak,
                    )
                    self._status(
                        f"提醒：已连续 {same_tool_streak} 步调用 {last_tool_name}，注意及时收尾"
                    )
                if denial_streak >= self._cfg.permission_denial_limit:
                    self._log(
                        "WARN",
                        "连续权限拒绝达到上限",
                        session=session.id,
                        streak=denial_streak,
                    )
                    self._status("连续权限拒绝达到上限，正在向用户说明原因")
                    text, last_usage = await self._summarize_denial_stop(
                        session,
                        streak=denial_streak,
                        denied=list(denied_calls),
                        last_usage=last_usage,
                        deliver=deliver if on_delta is not None else None,
                        delivered=delivered,
                    )
                    result = TurnResult(
                        text=text,
                        tool_calls=tool_calls_made,
                        stopped_reason="guarded",
                        error=DENIAL_STOP_ERROR,
                        session_id=session.id,
                        usage=last_usage,
                    )
                    break
            else:
                result = TurnResult(
                    tool_calls=tool_calls_made,
                    stopped_reason="max_steps",
                    error=f"达到最大步数 {self._cfg.max_steps}",
                    session_id=session.id,
                    usage=last_usage,
                )
                self._log("WARN", "max steps reached", session=session.id)
        except asyncio.CancelledError:
            # 只吞掉 Kernel.cancel() 发起的取消；进程退出、Ctrl-C 等外部取消照常向上抛
            if not getattr(session, "cancel_requested", False):
                raise
            session.cancel_requested = False
            task = asyncio.current_task()
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()
            result = TurnResult(
                text=self._stream_text(delivered),
                tool_calls=tool_calls_made,
                stopped_reason="cancelled",
                error="已被用户取消",
                session_id=session.id,
                usage=last_usage,
            )
            self._log("WARN", "回合被取消", session=session.id, steps=steps)
        except Exception as exc:
            result = TurnResult(
                # 流式阶段已经交付给用户的文本不能因为随后报错而丢掉。
                text=self._stream_text(delivered),
                tool_calls=tool_calls_made,
                # 内容审核拒绝且恢复失败：单独标出，Kernel 会换新会话避免该会话永久不可用
                stopped_reason="moderation" if isinstance(exc, ContentRejectedError) else "error",
                error=describe_error(exc),
                session_id=session.id,
                usage=last_usage,
            )
            self._log("ERROR", "turn failed", session=session.id, error=describe_error(exc))
            _logger.exception(
                "turn failed session=%s provider=%s",
                session.id,
                getattr(self._provider, "name", "-"),
            )
        finally:
            end_turn = getattr(self._context, "end_turn", None)
            if callable(end_turn):
                try:
                    end_turn(session)
                except Exception:
                    _logger.warning("清理回合环境失败", exc_info=True)
            _TURN_PROGRESS.reset(progress_token)
            _TURN_USAGE.reset(usage_token)
            if provider_token is not None:
                _TURN_PROVIDER.reset(provider_token)
            try:
                meta = getattr(session, "metadata", None)
                if isinstance(meta, dict):
                    reasons = meta.get("failure_reasons")
                    if not isinstance(reasons, list):
                        reasons = []
                    reasons = [*reasons, result.stopped_reason][-20:]
                    meta["failure_reasons"] = reasons
                    # 自上次 completed 以来的有效失败数（取消/预算不计数，
                    # 也不清零——它们不说明档位已恢复）
                    tail = reasons
                    for index in range(len(reasons) - 1, -1, -1):
                        if reasons[index] == "completed":
                            tail = reasons[index + 1:]
                            break
                    meta["consecutive_failures"] = count_history_failures(tail)
            except Exception:  # noqa: BLE001
                pass
            result.total_usage = dict(session_usage)
            await self._events.emit(EventName.TURN_END, session=session, result=result)
            if self._logs:
                self._logs.end_turn(session.id, result.text, error=result.error)
                cron = (getattr(session, "metadata", None) or {}).get("cron") or {}
                self._logs.event(
                    "turn",
                    session=session.id,
                    turn_kind="cron" if cron else ("chat" if session.persists_events else "local"),
                    job=cron.get("job_id") if cron else None,
                    stopped_reason=result.stopped_reason,
                    steps=steps,
                    tool_calls=tool_calls_made,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    error_class=(
                        result.stopped_reason if result.stopped_reason != "completed" else None
                    ),
                    **session_usage,
                )
        return result

    @staticmethod
    def _step_stream(deliver: Any, delivered: list[str]) -> Any:
        """本步的流式回调：前面已有输出时，本步第一段文本前补一个空行分隔。"""
        text = "".join(delivered)
        # 上一步正文常常本来就以换行结尾，再硬补 "\n\n" 会叠成 3~7 个连续空行
        # （2026-12-13 14:44 飞书那条回复就是这样）。已有分隔就不再补。
        if not text.strip() or text.endswith("\n\n"):
            separator = ""
        elif text.endswith("\n"):
            separator = "\n"
        else:
            separator = "\n\n"
        pending_separator: list[str | None] = [separator]

        def on_step_delta(chunk: str) -> None:
            if chunk and pending_separator[0] is not None:
                separator, pending_separator[0] = pending_separator[0], None
                if separator:
                    deliver(separator)
            deliver(chunk)

        return on_step_delta

    @staticmethod
    def _stream_text(delivered: list[str]) -> str:
        """流式累计文本收敛成最终答复：连续空行压成一个，去掉首尾空白。"""
        text = "".join(delivered)
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        return text.strip()

    @staticmethod
    def _finalize_tool_slots(slots: list[ToolResult | None]) -> list[ToolResult]:
        return [
            result
            if result is not None
            else ToolResult.error("回合被中断，工具未完成", interrupted=True)
            for result in slots
        ]

    @staticmethod
    def _mark_tool_abandoned(session: Any, tool_name: str, reason: str) -> None:
        """在会话上标记被放弃的工具调用（超时/取消，副作用未知）。"""
        metadata = getattr(session, "metadata", None)
        if isinstance(metadata, dict):
            abandoned = metadata.setdefault("_abandoned_tools", [])
            if isinstance(abandoned, list):
                abandoned.append({"tool": tool_name, "reason": reason, "at": time.time()})

    @staticmethod
    def _track_denials(
        streak: int,
        denied: list[dict[str, str]],
        calls: list[Any],
        results: list[ToolResult],
    ) -> tuple[int, list[dict[str, str]]]:
        """更新连续拒绝计数，并保留最近连续被拒调用的工具名/参数/原因。"""
        for call, result in zip(calls, results):
            if not result.details.get("denied"):
                streak = 0
                denied.clear()
                continue
            streak += 1
            args = json.dumps(call.args or {}, ensure_ascii=False)
            if len(args) > 200:
                args = args[:200] + "…"
            reason = str(result.content or "").strip()
            if len(reason) > 400:
                reason = reason[:400] + "…"
            denied.append({
                "tool": str(call.name),
                "args": redact_known(args),
                "reason": redact_known(reason),
            })
        return streak, denied

    @staticmethod
    def _denial_fallback_text(streak: int, denied: list[dict[str, str]]) -> str:
        """模型侧说明生成失败时的确定性兜底文案（仍比原始报错友好）。"""
        lines = [
            f"抱歉，我连续 {streak} 次尝试调用工具都被权限策略拒绝了，所以这次没法继续完成。"
        ]
        names = list(dict.fromkeys(
            str(item.get("tool") or "").strip()
            for item in denied
            if str(item.get("tool") or "").strip()
        ))
        if names:
            lines.append("被拒绝的工具调用：" + "、".join(names[:8]) + "。")
        lines.append(
            "可能是请求的操作超出了当前工作区或权限策略允许的范围"
            "（例如访问受保护目录、执行未授权命令），或需要确认/授权后才能进行。"
            "可以缩小范围、换一种方式，或在配置中调整权限后再试。"
        )
        return "\n".join(lines)

    async def _summarize_denial_stop(
        self,
        session: Any,
        *,
        streak: int,
        denied: list[dict[str, str]],
        last_usage: dict[str, Any],
        deliver: Any = None,
        delivered: list[str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """连续权限拒绝后，让模型基于拒绝详情向用户解释发生了什么。"""
        details = "\n".join(
            f"- {item.get('tool') or '工具'}"
            + (f"({item['args']})" if item.get("args") else "")
            + f"：{item.get('reason') or '被权限策略拒绝'}"
            for item in denied[-10:]
        ) or "- 被权限策略拒绝"
        prompt = DENIAL_STOP_PROMPT.format(streak=streak, details=details)
        stream = (
            self._step_stream(deliver, delivered)
            if deliver is not None and delivered is not None
            else None
        )
        try:
            session.append_user(prompt)
            # 不再下发工具 schema：只用一次不调用工具的模型请求生成最终说明
            payload = await self._context.build(session, [])
            reply = await self._complete(payload, session.id, stream)
        except Exception as exc:  # noqa: BLE001 - 说明生成失败时退回友好兜底文案
            self._log(
                "WARN",
                "连续权限拒绝后生成用户说明失败",
                session=session.id,
                error=describe_error(exc)[:200],
            )
            text = self._denial_fallback_text(streak, denied)
            session.append_assistant(text)
            return text, last_usage
        if self._logs:
            self._logs.exchange(session.id, _log_payload(payload), reply)
        text = reply.text.strip()
        if not text:
            text = self._denial_fallback_text(streak, denied)
        # 不带 native_blocks：万一模型仍返回 tool_use 块，也不会在下轮留下无配对的调用
        session.append_assistant(text)
        return text, dict(reply.usage or {})

    def _log(self, level: str, message: str, **fields: Any) -> None:
        if self._logs:
            self._logs.runtime_log(level, message, **fields)

    def _status(self, message: str) -> None:
        status = getattr(self._current_ui(), "status", None)
        if callable(status):
            status(message)

    @staticmethod
    def _emit_progress(session: Any, kind: str, **fields: Any) -> None:
        """向调用方（任务/渠道）发过程进度；失败不影响回合。"""
        callback = _TURN_PROGRESS.get()
        if callback is None:
            return
        payload = {
            "session_id": getattr(session, "id", ""),
            "kind": kind,
            "step": int(getattr(session, "steps", 0) or 0),
            **fields,
        }
        payload.setdefault(
            "activity", activity_label(kind, str(fields.get("tool") or ""))
        )
        try:
            callback(payload)
        except Exception:
            _logger.debug("进度回调失败", exc_info=True)

    def _tool_schemas(self, session: Any) -> list[dict[str, Any]]:
        metadata = getattr(session, "metadata", None)
        active = ()
        if isinstance(metadata, dict):
            active = metadata.get(SessionToolCatalog.ACTIVE_KEY) or ()
        schemas = self._tools.schemas(active=active)
        if not self._cfg.expose_debug_tools:
            schemas = [schema for schema in schemas if schema.get("name") != "echo"]
        return schemas

    def _payload_chars(self, payload: dict[str, Any]) -> int:
        """payload 字符估算；工具 schema 部分按 dict 身份缓存（注册表
        schema 缓存保证同一工具同一 dict 对象），避免每步 json 序列化
        全部 schema。消息/系统部分是 len 求和，本就便宜。"""
        total = len(payload.get("system") or "")
        for message in payload.get("messages") or []:
            if isinstance(message, dict):
                total += len(str(message.get("content") or ""))
                for call in message.get("tool_calls") or []:
                    if isinstance(call, dict):
                        total += len(json.dumps(
                            call.get("arguments") or {}, ensure_ascii=False)) + 32
                if message.get("native_blocks"):
                    total += len(json.dumps(message["native_blocks"], ensure_ascii=False))
        tools = payload.get("tools") or []
        key = tuple(id(tool) for tool in tools)
        cached = self._tools_chars_cache.get(key)
        if cached is None:
            cached = len(json.dumps(tools, ensure_ascii=False))
            if len(self._tools_chars_cache) > 32:
                self._tools_chars_cache.clear()
            self._tools_chars_cache[key] = cached
        return total + cached

    def _apply_injections(self, session: Any, injections: Any) -> int:
        """安全点消费插话：返回本次写入会话的条数。"""
        items = drain_injections(injections)
        if not items:
            return 0
        self._append_injections(session, items)
        self._log("INFO", "应用用户插话", session=session.id, count=len(items))
        self._status("收到用户插话，继续处理")
        return len(items)

    @staticmethod
    def _append_injections(session: Any, items: list[str]) -> None:
        for text in items:
            session.append_user(format_injection(text))

    async def _maybe_compact(
        self, session: Any, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if self._compactor is None or not self._compactor.should_compact(payload):
            return payload
        outcome = await self._events.emit(
            EventName.BEFORE_COMPACTION,
            session=session,
            chars=self._payload_chars(payload),
            messages=len(session.messages),
        )
        if outcome.blocked:
            return payload
        compacted = await self._compactor.compact(session, on_usage=self._record_aux_usage)
        if compacted is None:
            return payload
        self._log(
            "INFO",
            "context compacted",
            session=session.id,
            removed=compacted.removed,
            kept=compacted.kept,
            summary_chars=compacted.summary_chars,
        )
        if self._cfg.notice_compaction:
            self._status(
                f"上下文已压缩：移除 {compacted.removed} 条，保留 {compacted.kept} 条"
            )
        return await self._context.build(session, self._tool_schemas(session))

    def _observe_context(self, session: Any, payload: dict[str, Any]) -> None:
        """上下文用量观测：只记字符数与比例，不记正文。"""
        chars = self._payload_chars(payload)
        budget = getattr(self._context, "budget_chars", 0) or 0
        _logger.debug("context usage session=%s chars=%d budget=%d", session.id, chars, budget)
        trigger = (
            int(budget * self._compactor.trigger_ratio)
            if self._compactor is not None
            else int(budget * 0.8)
        )
        if budget and chars > budget * 0.95:
            self._log(
                "WARN", "上下文超预算，强制压缩", session=session.id, chars=chars, budget=budget
            )
        elif trigger and chars > trigger:
            self._log(
                "WARN", "上下文接近预算", session=session.id, chars=chars, budget=budget
            )

    @staticmethod
    def _truncate_result(result: ToolResult, cap: int) -> ToolResult:
        """落盘不可用时的截断兜底：超限内容绝不整段进上下文。"""
        content = result.content
        if len(content) <= cap:
            return result
        head = max(100, cap * 2 // 3)
        tail = max(50, cap - head)
        details = dict(result.details)
        details["truncated"] = True
        return ToolResult(
            content=(
                f"{content[:head]}\n[... 结果过长已截断：总长 {len(content)} 字符 ...]\n"
                f"{content[-tail:]}"
            ),
            is_error=result.is_error,
            details=details,
        )

    def _spill_large_results(self, session, calls, results: list[ToolResult]) -> list[ToolResult]:
        """超限工具结果落盘（错误结果同样处理）；落盘失败则截断。

        ``read_file`` 已是分页读取，保持原样。落盘目录绑死本会话：
        session_id 含 ``..`` 等或解析后逃出 files_root 时不落盘、只截断。
        """
        cap = self._cfg.tool_result_max_chars
        files_dir: Path | None = None
        if self._files_root is not None:
            session_id = str(getattr(session, "id", "") or "")
            if session_id and ".." not in session_id and "/" not in session_id and "\\" not in session_id:
                candidate = self._files_root / session_id / "files"
                try:
                    candidate.resolve().relative_to(self._files_root.resolve())
                    files_dir = candidate
                except (ValueError, OSError):
                    files_dir = None
        out: list[ToolResult] = []
        for call, result in zip(calls, results):
            if call.name == "read_file" or len(result.content) <= cap:
                out.append(result)
                continue
            if files_dir is None:
                out.append(self._truncate_result(result, cap))
                continue
            try:
                preview, path = spill_tool_result(
                    result.content,
                    files_dir,
                    cap=cap,
                    tool=call.name,
                    session_id=str(session.id),
                )
            except (OSError, ValueError) as exc:
                self._log(
                    "WARN", "工具结果落盘失败", session=session.id, tool=call.name, error=str(exc)
                )
                out.append(self._truncate_result(result, cap))
                continue
            self._log(
                "INFO",
                "工具结果落盘",
                session=session.id,
                tool=call.name,
                chars=len(result.content),
                path=str(path),
            )
            details = dict(result.details)
            details["spilled"] = str(path)
            out.append(
                ToolResult(content=preview, is_error=result.is_error, details=details)
            )
        return out

    async def _complete_with_recovery(
        self,
        session: Any,
        payload: dict[str, Any],
        notes: list[str],
        on_delta: Any = None,
    ) -> tuple[ModelReply, dict[str, Any]]:
        """模型调用；被上游内容安全策略拒绝时，剔除触发内容后重发。

        内容审核拒绝是确定性的：同一段历史每次都会命中，单靠重试无法恢复，
        而且会让该会话永久不可用。这里按“探测定位 -> 占位替换 -> 重发”降级，
        最多两轮，避免漏掉的触发源需要再次人工干预。
        """
        rounds = 2 if self._cfg.moderation_recovery else 1
        overflow_retried = False
        for round_no in range(1, rounds + 1):
            try:
                return await self._complete(payload, session.id, on_delta), payload
            except Exception as exc:
                # 上下文溢出：压缩后重发一次（识别见 efficiency.
                # is_context_overflow_error，待 A 线 is_context_overflow 对接）。
                if (
                    not overflow_retried
                    and not isinstance(exc, ContentRejectedError)
                    and is_context_overflow_error(exc)
                    and self._compactor is not None
                ):
                    overflow_retried = True
                    self._log("WARN", "上下文溢出，压缩后重发一次",
                              session=session.id, error=describe_error(exc)[:200])
                    try:
                        compacted = await self._compactor.compact(
                            session, on_usage=self._record_aux_usage, force=True
                        )
                    except TypeError:  # 旧 Compactor 无 force 参数
                        compacted = await self._compactor.compact(
                            session, on_usage=self._record_aux_usage
                        )
                    if compacted is None:
                        raise
                    notes.append("（提示：上下文超出模型窗口，已压缩后重试，早期细节可能不完整。）")
                    payload = await self._context.build(
                        session, self._tool_schemas(session)
                    )
                    return await self._complete(payload, session.id, on_delta), payload
                if not isinstance(exc, ContentRejectedError):
                    raise
                # 以下为内容审核恢复（原逻辑）
                if round_no >= rounds:
                    raise
                self._log(
                    "WARN",
                    "上游内容审核拒绝，尝试定位并移除触发内容",
                    session=session.id,
                    error=describe_error(exc)[:200],
                )
                removed = await self._remove_rejected_messages(session)
                if not removed:
                    # 仍归为审核拒绝：Kernel 据此换新会话，否则这条触发内容留在历史里，
                    # 该会话之后的每一轮都会被拒（ADR 0011）
                    raise ContentRejectedError(
                        "上游内容安全策略拒绝了请求，且未在历史消息中定位到触发内容；"
                        "可能是本轮输入本身被拦截，请修改后重试。原错误：" + describe_error(exc)
                    ) from exc
                self._log(
                    "WARN", "已移除触发内容审核的上下文", session=session.id, removed=removed
                )
                notes.append(
                    f"（提示：有 {len(removed)} 条上下文触发上游内容安全策略，已移除后重试，"
                    "相关细节可能不完整；需要时可重新提供。）"
                )
                payload = await self._context.build(
                    session, self._tool_schemas(session)
                )

    async def _remove_rejected_messages(self, session: Any) -> list[dict[str, Any]]:
        """定位并占位替换触发审核的消息（当前这条用户输入不参与，避免吞掉请求）。"""
        last = len(session.messages) - 1
        candidates = [
            index
            for index, msg in enumerate(session.messages)
            if not (index == last and msg.role == "user")
            and (
                (msg.content.strip() and msg.content != _MODERATION_PLACEHOLDER)
                or any(call.arguments for call in msg.tool_calls)
            )
        ]
        if not candidates:
            return []
        flagged = await self._find_flagged(session, candidates)
        if not flagged:
            return []
        # 经事件落盘：直接改 messages 的话，重启后从 events.jsonl 恢复，触发内容会回来，
        # 该会话会再次被拒绝。工具调用参数一并清空，调用结构保留以维持配对。
        # 真删除而非遮蔽：触发审核的内容不应继续留在事件日志原文里
        return session.redact_messages(
            flagged, _MODERATION_PLACEHOLDER, reason="moderation", delete=True
        )

    async def _find_flagged(self, session: Any, candidates: list[int]) -> list[int]:
        """按整批探测 + 二分拆分定位被拒消息；探测调用有上限，避免拖垮回合。"""
        flagged: list[int] = []
        queue: list[list[int]] = [candidates]
        probes = 0
        while queue and probes < self._cfg.moderation_max_probes:
            group = queue.pop(0)
            text = self._probe_text(session, group)
            if len(group) > 1 and len(text) > _PROBE_BATCH_CHARS:
                mid = len(group) // 2
                queue[0:0] = [group[:mid], group[mid:]]
                continue
            probes += 1
            if await self._probe(text):
                continue
            if len(group) == 1:
                flagged.append(group[0])
                continue
            mid = len(group) // 2
            queue[0:0] = [group[:mid], group[mid:]]
        if queue:
            self._log(
                "WARN",
                "内容审核探测达到上限，可能有未定位的触发内容",
                session=session.id,
                remaining=len(queue),
            )
        return flagged

    def _probe_text(self, session: Any, indexes: list[int]) -> str:
        parts: list[str] = []
        for index in indexes:
            msg = session.messages[index]
            parts.append(msg.content[:_PROBE_CHARS])
            for call in msg.tool_calls:
                parts.append(json.dumps(call.arguments, ensure_ascii=False)[:_PROBE_CHARS])
        return "\n\n".join(parts)

    async def _probe(self, text: str) -> bool:
        """返回 True 表示该内容能被上游接受；探测本身出错时不误删。"""
        # 主备切换时只用主模型探测：备用模型接受不代表主模型接受
        turn_provider = self._turn_provider()
        provider = getattr(turn_provider, "primary", None) or turn_provider
        try:
            reply = await provider.complete(
                {"messages": [{"role": "user", "content": text}], "max_tokens": 8}
            )
            self._record_aux_usage(dict(getattr(reply, "usage", None) or {}))
            return True
        except ContentRejectedError:
            return False
        except Exception as exc:  # noqa: BLE001 - 探测失败只记日志，不据此删内容
            self._log("WARN", "内容审核探测失败", error=describe_error(exc)[:200])
            return True

    async def _complete(
        self, payload: dict[str, Any], session_id: str, on_delta: Any = None
    ) -> ModelReply:
        """单次调用；重试由 provider 按 [agent].max_retries 控制，避免层层翻倍。"""
        started = time.monotonic()
        try:
            provider = self._turn_provider()
            if on_delta is None:
                reply = await provider.complete(payload)
            else:
                reply = await provider.complete(payload, on_delta=on_delta)
        except Exception as exc:
            self._provider_event(started, None, exc)
            error = describe_error(exc)
            self._log(
                "ERROR",
                "provider 调用失败（重试已耗尽）",
                provider=getattr(self._turn_provider(), "name", "-"),
                error=error,
                elapsed_s=round(time.monotonic() - started, 1),
            )
            if self._logs:
                # 失败的请求也要留档，否则交互日志里只剩一个空回合
                self._logs.exchange(session_id, payload, None, error=error)
            raise
        add_turn_usage(reply.usage)
        self._calibrate(payload, reply)
        self._provider_event(started, reply, None)
        return reply

    @property
    def chars_per_token(self) -> float:
        return self._chars_per_token

    def _calibrate(self, payload: dict[str, Any], reply: Any) -> None:
        """用真实的输入 token 数校准字符/token 比例，并据此调整压缩阈值（ADR 0013）。"""
        if not self._token_budget:
            return
        # 缓存命中也占用输入窗口；Anthropic 的 input_tokens 不含缓存读，必须用总输入
        tokens = usage_extras(getattr(reply, "usage", None))["tokens_input_total"]
        chars = self._payload_chars(payload)
        if tokens < 200 or chars < 500:
            return
        ratio = max(1.0, min(6.0, chars / tokens))
        self._chars_per_token = 0.7 * self._chars_per_token + 0.3 * ratio
        budget = int(self._token_budget * self._chars_per_token)
        if self._compactor is not None:
            if abs(budget - self._compactor.budget_chars) > 1000:
                self._compactor.resize(budget)
            if hasattr(self._context, "budget_chars"):
                # 与压缩器解析后的预算保持同口径（含固定开销下限）
                self._context.budget_chars = self._compactor.budget_chars

    def _scoped(self) -> tuple[Any, Any]:
        if self._scope is not None:
            try:
                return self._scope()
            except Exception:
                _logger.exception("回合工作区解析失败，使用默认工作区")
        return self._policy, self._env

    def _record_aux_usage(self, usage: dict[str, Any] | None) -> None:
        """压缩摘要、审核探测等辅助模型调用的统一计量：回合累计 + provider 事件。

        每日 token 预算按 provider 事件聚合，只记主调用会让辅助调用
        成为预算盲区。
        """
        if not usage:
            return
        add_turn_usage(usage)
        if self._logs:
            # provider_event_fields 记真实模型名/retries/cache_write；
            # 归一化 usage 字段（tokens_in 等）一并展开，metrics 口径不变
            fields = provider_event_fields(
                ModelReply(usage=dict(usage)), self._turn_provider(), ok=True
            )
            fields.pop("usage", None)
            merged = {**fields, **normalize_usage(usage), **usage_extras(usage)}
            self._logs.event("provider", **merged)

    def _provider_event(self, started: float, reply: Any, exc: BaseException | None) -> None:
        if not self._logs:
            return
        raw_usage = getattr(reply, "usage", None) if reply is not None else None
        fields = provider_event_fields(
            reply if isinstance(reply, ModelReply) else None,
            self._turn_provider(),
            ok=exc is None,
            latency_ms=int((time.monotonic() - started) * 1000),
            error_class=classify_provider_error(exc) or None,
        )
        fields.pop("usage", None)
        # tokens_cache_write 以 usage_extras 口径为准（与 fields 同源），
        # 归一化字段覆盖同名键，保证 metrics 聚合口径不变
        usage = {**normalize_usage(raw_usage), **usage_extras(raw_usage)}
        self._logs.event("provider", **{**fields, **usage})

    async def _execute_tools(
        self,
        session,
        calls,
        slots: list[ToolResult | None],
        signatures: dict[tuple[str, str], int],
    ) -> None:
        """并发/顺序执行工具，结果写入定长 ``slots``。

        写入而不是直接返回，是为了在取消/异常时仍能拿到已完成部分，
        由调用方补齐剩余结果，保证 tool_call 与 tool_result 一一配对。
        """

        async def one(index: int, call) -> None:
            slots[index] = await self._execute_one(session, call, signatures)

        if not self._cfg.parallel_tools:
            for index, call in enumerate(calls):
                slots[index] = await self._execute_one(session, call, signatures)
            return
        # 按序分段：连续的并发安全调用成段并发，串行调用（写文件、执行
        # 命令）是屏障——它之前的段先完成、之后的段等它完成。旧实现把
        # 全部安全调用与串行链同时跑，模型排的先后顺序（如先写后读）
        # 会被打乱，读到写之前的状态。
        index = 0
        while index < len(calls):
            if not self._concurrency_safe(calls[index]):
                await one(index, calls[index])
                index += 1
                continue
            segment: list[int] = []
            while index < len(calls) and self._concurrency_safe(calls[index]):
                segment.append(index)
                index += 1
            tasks = [asyncio.create_task(one(i, calls[i])) for i in segment]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

    def _concurrency_safe(self, call: Any) -> bool:
        tool = self._tools.get(call.name)
        if tool is None:
            return False
        check = getattr(tool, "is_concurrency_safe", None)
        return bool(check()) if callable(check) else False

    async def _execute_one(self, session, call, signatures: dict[tuple[str, str], int]) -> ToolResult:
        started = time.monotonic()
        result = await self._execute_one_inner(session, call, signatures)
        if not result.is_error:
            tool = self._tools.get(call.name)
            if (
                tool is not None
                and tool.expose == "deferred"
                and SessionToolCatalog(self._tools, session).retain(call.name)
            ):
                self._log(
                    "INFO",
                    "deferred 工具成功调用，已加入会话激活名单",
                    session=session.id,
                    tool=call.name,
                )
        # 工具选择学习：成功/失败/延迟入账（deferred 排序与推荐据此加权）
        self._tool_learning.record(
            call.name, ok=not result.is_error,
            latency_ms=(time.monotonic() - started) * 1000,
        )
        if self._logs:
            self._logs.event(
                "tool",
                session=session.id,
                tool=call.name,
                ok=not result.is_error,
                latency_ms=int((time.monotonic() - started) * 1000),
                error_class=classify_tool_error(result) if result.is_error else None,
            )
        return result

    async def _execute_one_inner(
        self, session, call, signatures: dict[tuple[str, str], int]
    ) -> ToolResult:
        try:
            # 供 /status 查询「正在调用哪个工具」
            session.current_tool = call.name
            session.activity = activity_label("tool", call.name)
        except AttributeError:
            pass
        self._log("INFO", "tool call", session=session.id, tool=call.name)
        self._status(f"调用工具 {call.name} · {activity_label('tool', call.name)}")

        signature = (call.name, json.dumps(call.args or {}, ensure_ascii=False, sort_keys=True))
        seen = signatures.get(signature, 0) + 1
        signatures[signature] = seen
        eff_cfg = getattr(self._cfg, "efficiency", None)
        repeat_limit = self._cfg.repeat_tool_limit
        if getattr(eff_cfg, "enabled", True):
            repeat_limit = max(
                repeat_limit, int(getattr(eff_cfg, "stagnation_repeat_stop", 5) or 0)
            )
        if seen > repeat_limit:
            self._log(
                "WARN", "重复工具调用被拦截", session=session.id, tool=call.name, count=seen
            )
            self._status(f"重复工具调用 {call.name}，已跳过")
            return ToolResult.error(
                f"guard: 相同工具调用已重复 {seen} 次，已跳过；请更换参数或结束任务",
                guard=True,
            )

        tool = self._tools.get(call.name)
        if tool is None:
            self._log("WARN", "unknown tool", session=session.id, tool=call.name)
            self._status(f"未知工具 {call.name}")
            return ToolResult.error(f"unknown tool: {call.name}")

        parse_error = getattr(call, "parse_error", None)
        if parse_error:
            # 参数 JSON 解析失败：绝不能当成 {} 继续——默认值会被执行，权限检查也因为
            # 看不到路径/命令而直接放行。在任何事件、权限、确认之前就返回错误。
            self._log(
                "WARN", "tool arguments unparseable", session=session.id, tool=call.name
            )
            preview = redact_known(str(getattr(call, "raw_arguments", "") or ""))[:300]
            return ToolResult.error(
                f"invalid arguments for {call.name}: {parse_error}。"
                f"原始参数开头：{preview!r}。请重新生成完整、合法的 JSON 对象参数后再调用。",
                parse_error=True,
            )

        event = await self._events.emit(
            EventName.TOOL_CALL, session=session, call=call, tool=tool
        )
        if event.blocked:
            self._status(f"工具被拦截 {call.name}")
            return ToolResult.error(event.block_reason or "blocked by extension", denied=True)

        # 先校验参数，再用规范化参数做权限检查与确认预览（见 normalized_args）
        try:
            args = tool.parse_args(call.args)
        except ValidationError as exc:
            return ToolResult.error(f"invalid arguments for {tool.name}: {exc}")
        checked_args = normalized_args(args)

        policy, env = self._scoped()
        decision = policy.check(tool, checked_args)
        if not decision.allowed:
            self._log(
                "WARN",
                "permission denied",
                session=session.id,
                tool=call.name,
                reason=decision.reason,
            )
            self._status(f"权限拒绝: {call.name}（{decision.reason}）")
            return ToolResult.error(f"permission denied: {decision.reason}", denied=True)

        self._emit_progress(session, "tool", tool=call.name)
        ctx = KernelToolContext(
            session=session,
            policy=policy,
            secrets=self._secrets,
            ui=self._current_ui(),
            env=env,
            subagent=self._subagent,
            vision=self._vision,
            tool_catalog=SessionToolCatalog(
                self._tools, session, ranker=self._tool_learning.rank,
            ),
        )
        ctx.main_vision = bool(getattr(self._context, "vision", False))
        if decision.requires_confirmation:
            approved = await ctx.confirm(
                f"确认执行工具 {tool.name}",
                confirm_preview(checked_args),
            )
            if not approved:
                return ToolResult.error(
                    f"permission denied: 未获确认，{tool.name} 没有执行（{decision.reason}）。\n"
                    "这通常是因为当前会话没有人可以点确认（渠道消息、定时任务、后台运行）。"
                    "改为可静态检查的写法：把代码写成工作区里的脚本文件再执行，"
                    "不要用 python -c / node -e / sh -c / $(...) 这类看不透的命令；"
                    "确需长期放行时请管理员把程序加入 config.toml 的 [permissions].allow_exec，"
                    "交互会话里也可发送 /allow <程序名>。\n"
                    "换一种写法重试同一件事不会通过，同一命令重复提交只会被再次拒绝。",
                    denied=True,
                )

        cache_key_args = checked_args
        fingerprint = ""
        if self._cache is not None and is_cacheable(tool):
            fingerprint = workspace_fingerprint(
                self._scope_root() or policy.root, path_hints(tool, checked_args)
            )
            cached = self._cache.get(tool, cache_key_args, fingerprint=fingerprint)
            if self._logs:
                self._logs.event("cache_hit", session=session.id, cache=tool.name,
                                 hit=cached is not None)
            if cached is not None:
                result = _mask_known_secrets(cached)
                await self._events.emit(
                    EventName.TOOL_RESULT, session=session, call=call, result=result
                )
                self._status(f"工具完成 {call.name}（缓存）")
                return result
        try:
            if inspect.iscoroutinefunction(tool.handler):
                result = await asyncio.wait_for(tool.handler(ctx, args), timeout=tool.timeout_s)
            else:
                # 同步 handler 放进独立线程：直接调用会阻塞事件循环，超时也无从生效
                result = await asyncio.wait_for(
                    run_sync_handler(tool.handler, ctx, args, name=tool.name),
                    timeout=tool.timeout_s,
                )
            if not isinstance(result, ToolResult):
                result = ToolResult(content=str(result))
        except TimeoutError:
            # 同步 handler 在守护线程里无法强杀：标记取消让它在副作用前
            # 自行停手，并在会话上留痕——它的副作用可能仍在发生或已发生，
            # 结果按「未知」处置，绝不能假设没执行就原样重试。
            ctx.cancel()
            self._mark_tool_abandoned(session, tool.name, "timeout")
            result = ToolResult.error(
                f"tool timeout: {tool.name} 超过 {tool.timeout_s:g}s 未返回。"
                "该调用已被标记取消，但同步工具的后台线程可能仍在运行、"
                "副作用状态未知：不要原样重试同一调用，先核查它可能改动的状态；"
                "缩小样本或范围、补上超时/非交互参数，或改成后台运行后再查结果。",
                timed_out=True,
                side_effects_unknown=True,
            )
        except asyncio.CancelledError:
            ctx.cancel()
            self._mark_tool_abandoned(session, tool.name, "cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - 单个工具失败不影响循环
            result = ToolResult.error(f"tool failed: {exc}")
        result = _mask_known_secrets(result)
        if self._cache is not None:
            if is_cacheable(tool) and not result.is_error:
                self._cache.put(tool, cache_key_args, result, fingerprint=fingerprint)
            else:
                # 写失败/超时也失效：部分写入可能已落盘。范围按
                # invalidation_scope：只读/ui 不失效，有路径只失效相关
                # 路径，定位不了（命令执行）才全清。
                scope = invalidation_scope(
                    tool, checked_args, self._scope_root() or policy.root
                )
                if scope is None:
                    self._cache.invalidate(None)
                elif scope:
                    self._cache.invalidate(
                        scope, root=self._scope_root() or policy.root
                    )

        await self._events.emit(
            EventName.TOOL_RESULT, session=session, call=call, result=result
        )
        if result.is_error:
            self._log(
                "WARN",
                "tool failed",
                session=session.id,
                tool=call.name,
                error=result.content[:500],
            )
            self._status(f"工具失败 {call.name}: {result.content[:160]}")
        else:
            self._status(f"工具完成 {call.name}")
        return result


__all__ = [
    "INJECTION_HINT",
    "INJECTION_PREFIX",
    "AgentLoop",
    "LoopConfig",
    "TurnResult",
    "add_turn_usage",
    "confirm_preview",
    "drain_injections",
    "format_injection",
    "normalized_args",
    "run_sync_handler",
]
