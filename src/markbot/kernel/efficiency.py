"""效率核心逻辑：停滞检测、只读缓存、工具结果去重、验证闭环决策。

本模块只做纯逻辑与有界内存状态，不执行工具、不读配置、不改会话；
由 Agent Loop（协调者接线）决定何时调用、如何把信号写回会话。

依赖方向：kernel 不能 import extensions，因此验证命令的自动识别不在这里
重写——``decide_verification`` 接受注入的识别函数（签名与
``markbot.extensions.dev.detect_tests`` / ``detect_checks`` 一致，由能接触
扩展的一方注入）；未注入时决策只给出工具名（``run_checks`` / ``run_tests``），
由 dev 扩展自己的识别逻辑在工具执行时完成识别。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from markbot.api.redaction import redact_secrets
from markbot.api.tool import Tool, ToolResult

# 与 config.py 中 [efficiency] / [dev] 的默认值保持一致（测试守漂移）。
DEFAULT_REPEAT_WARN = 3
DEFAULT_REPEAT_STOP = 5
DEFAULT_FAILURE_WARN = 4
DEFAULT_FAILURE_STOP = 8
DEFAULT_NO_PROGRESS_WARN = 6
DEFAULT_NO_PROGRESS_STOP = 12
DEFAULT_CACHE_TTL_S = 30.0
DEFAULT_CACHE_MAX_ENTRIES = 128
DEFAULT_CACHE_MAX_CHARS = 2_000_000
DEFAULT_CACHE_MAX_ENTRY_CHARS = 200_000
DEFAULT_DEDUPE_MIN_CHARS = 500
DEFAULT_DEDUPE_MAX_SEEN = 256
DEFAULT_VERIFY_MAX_ATTEMPTS = 2

VERIFY_MODES = ("off", "remind", "enforce")

# 改了这些后缀不算代码改动（与 loop._NON_CODE / extensions._tracking 同口径；
# 接线时 loop 应改 import 这里的常量，消掉一份拷贝）。
NON_CODE_SUFFIXES = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".log", ".csv", ".json", ".yaml", ".yml", ".toml",
     ".ini", ".cfg", ".html", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".pdf"}
)

_TEST_NAME = re.compile(r"(^|[/\\])(test_[^/\\]+|[^/\\]+_test\.[^/\\]+|[^/\\]+\.(test|spec)\.[^/\\]+)$")


# ------------------------------------------------------------------ 规范化
def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(v) for v in value), key=repr)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return _canonical(dump(mode="json"))
        except Exception:  # noqa: BLE001 - 规范化失败退回 repr，不能让检测本身崩掉
            pass
    return repr(value)


def canonical_args(args: Any) -> str:
    """工具参数的规范化字符串：键序无关，1 与 1.0 等价，列表顺序保留。"""
    if args is None:
        args = {}
    return json.dumps(_canonical(args), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def result_hash(content: str, is_error: bool = False) -> str:
    return _sha(("error\0" if is_error else "ok\0") + (content or ""))


def _args_summary(tool: str, args: Any, limit: int = 120) -> str:
    text = redact_secrets(canonical_args(args))
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"{tool}({text})"


# ------------------------------------------------------------------ 停滞检测
StagnationLevel = Literal["none", "warn", "stop"]


@dataclass(frozen=True)
class StagnationSignal:
    level: StagnationLevel = "none"
    reasons: tuple[str, ...] = ()  # repeat | failures | no_progress
    message: str = ""              # warn 时的换策略提示；stop 时为停止说明
    report: str = ""               # stop 时的已尝试路径报告（内部/日志用）
    counts: Mapping[str, int] = field(default_factory=dict)
    last_attempt: str = ""         # 最近一次工具调用摘要（已脱敏）

    @property
    def stagnant(self) -> bool:
        return self.level != "none"

    @property
    def user_text(self) -> str:
        """给用户看的停止说明：只讲结论与下一步，不甩内部尝试报告。"""
        reasons = {
            "repeat": "反复执行相同的操作且结果没有变化",
            "failures": "连续多次工具调用失败",
            "no_progress": "多步操作没有取得新进展",
        }
        parts = [reasons[reason] for reason in self.reasons if reason in reasons]
        summary = "；".join(parts) or "多次尝试没有取得进展"
        detail = f"（最近一次：{self.last_attempt}）" if self.last_attempt else ""
        return (
            f"抱歉，这次没能完成：{summary}{detail}，为避免继续空转已停止。\n"
            f"本次共执行 {self.counts.get('steps', 0)} 步工具调用，详细尝试记录已留在日志中。\n"
            "你可以换个说法、缩小范围，或让我从某一步重新开始。"
        )


@dataclass
class _Attempt:
    summary: str
    count: int = 0
    failures: int = 0
    last_error: str = ""


def _check_thresholds(name: str, warn: int, stop: int) -> None:
    if warn < 0 or stop < 0:
        raise ValueError(f"{name} 阈值不能为负（0 表示关闭该检测）")
    if warn and stop and warn >= stop:
        raise ValueError(f"{name} 提示阈值必须小于停止阈值（{warn} >= {stop}）")


class StagnationTracker:
    """回合级停滞跟踪：同调用同结果重复、连续失败、无进展步数。

    进展的判定（不误伤正常重试/轮询/探索）：

    - 成功且 (工具, 参数, 结果) 签名此前没见过 → 有进展（新信息）；
    - 同工具同参数但结果变化（轮询状态变了、修好后重试成功）→ 有进展；
    - 协调者明确知道发生了状态改变（写文件成功、验证通过）时传
      ``progressed=True``，除重置连续失败/无进展外还清空重复计数
      （改完再读同一文件不算重复）；``progressed=False`` 强制记无进展。
    - 失败一律不算进展（哪怕错误信息变了），但只累计「连续失败」，
      中间任何一次有进展的成功都会清零——正常调试的 改→测→改 不触发。

    warn 对同一签名/同一连续段只发一次；stop 每次观察都返回，
    由协调者决定是否结束回合。阈值 0 = 关闭对应检测。
    """

    def __init__(
        self,
        *,
        repeat_warn: int = DEFAULT_REPEAT_WARN,
        repeat_stop: int = DEFAULT_REPEAT_STOP,
        failure_warn: int = DEFAULT_FAILURE_WARN,
        failure_stop: int = DEFAULT_FAILURE_STOP,
        no_progress_warn: int = DEFAULT_NO_PROGRESS_WARN,
        no_progress_stop: int = DEFAULT_NO_PROGRESS_STOP,
        history_limit: int = 50,
    ) -> None:
        _check_thresholds("repeat", repeat_warn, repeat_stop)
        _check_thresholds("failures", failure_warn, failure_stop)
        _check_thresholds("no_progress", no_progress_warn, no_progress_stop)
        self._repeat_warn, self._repeat_stop = repeat_warn, repeat_stop
        self._failure_warn, self._failure_stop = failure_warn, failure_stop
        self._np_warn, self._np_stop = no_progress_warn, no_progress_stop
        self._history_limit = max(1, history_limit)
        self._lock = threading.Lock()
        self.reset()

    @classmethod
    def from_config(cls, cfg: Any) -> StagnationTracker:
        """从 [efficiency] 配置对象构造（鸭子类型，不 import config 防环）。"""
        def get(name: str, default: int) -> int:
            value = getattr(cfg, name, default)
            return default if value is None else int(value)

        return cls(
            repeat_warn=get("stagnation_repeat_warn", DEFAULT_REPEAT_WARN),
            repeat_stop=get("stagnation_repeat_stop", DEFAULT_REPEAT_STOP),
            failure_warn=get("stagnation_failure_warn", DEFAULT_FAILURE_WARN),
            failure_stop=get("stagnation_failure_stop", DEFAULT_FAILURE_STOP),
            no_progress_warn=get("stagnation_no_progress_warn", DEFAULT_NO_PROGRESS_WARN),
            no_progress_stop=get("stagnation_no_progress_stop", DEFAULT_NO_PROGRESS_STOP),
        )

    def reset(self) -> None:
        with self._lock:
            self._seen_signatures: set[str] = set()
            self._repeat_counts: dict[str, int] = {}
            self._warned_signatures: set[str] = set()
            self._failure_streak = 0
            self._failure_warned_at = 0  # 本连续段已警告时的 streak 值
            self._no_progress = 0
            self._np_warned_at = 0
            self._steps = 0
            self._attempts: OrderedDict[str, _Attempt] = OrderedDict()
            self._last_attempt = ""

    @property
    def steps(self) -> int:
        return self._steps

    def observe(
        self,
        tool: str,
        args: Any,
        result: ToolResult | str,
        *,
        is_error: bool | None = None,
        progressed: bool | None = None,
    ) -> StagnationSignal:
        """记录一次工具调用结果，返回停滞信号。"""
        if isinstance(result, ToolResult):
            content, error = result.content, result.is_error
        else:
            content, error = str(result or ""), bool(is_error)
        if is_error is not None:
            error = is_error
        canonical = canonical_args(args)
        signature = _sha(f"{tool}\0{canonical}\0{result_hash(content, error)}")
        with self._lock:
            self._steps += 1
            repeat = self._repeat_counts.get(signature, 0) + 1
            self._repeat_counts[signature] = repeat
            new_signature = signature not in self._seen_signatures
            self._seen_signatures.add(signature)
            self._record_attempt(tool, args, error, content)
            self._last_attempt = _args_summary(tool, args)

            explicit_progress = progressed is True
            if progressed is None:
                progressed = not error and new_signature
            if explicit_progress:
                # 明确的状态改变：之前的重复计数作废（改完重读不是停滞）。
                # 仅靠「新签名」推断的探索进展不清重复表，A/B 交替仍会被抓。
                self._repeat_counts.clear()
                self._warned_signatures.clear()
                self._repeat_counts[signature] = 1
                repeat = 1
            if progressed:
                self._no_progress = 0
                self._np_warned_at = 0
                self._failure_streak = 0
                self._failure_warned_at = 0
            else:
                self._no_progress += 1
                if not error:
                    # 成功但无新信息（重复结果）：证明工具能跑通，清失败连续段
                    self._failure_streak = 0
                    self._failure_warned_at = 0
            if error:
                self._failure_streak += 1

            return self._signal(tool, signature, repeat)

    def note_progress(self) -> None:
        """协调者确认发生了状态改变（写成功/验证通过）：清重复表与各连续段。"""
        with self._lock:
            self._repeat_counts.clear()
            self._warned_signatures.clear()
            self._failure_streak = 0
            self._failure_warned_at = 0
            self._no_progress = 0
            self._np_warned_at = 0

    def record_step(self, *, progressed: bool) -> StagnationSignal:
        """无工具调用的模型步（如只输出文本）：只影响无进展计数。"""
        with self._lock:
            self._steps += 1
            if progressed:
                self._no_progress = 0
                self._np_warned_at = 0
            else:
                self._no_progress += 1
            return self._signal("", "", 0)

    def _record_attempt(self, tool: str, args: Any, error: bool, content: str) -> None:
        key = _sha(f"{tool}\0{canonical_args(args)}")
        attempt = self._attempts.get(key)
        if attempt is None:
            attempt = _Attempt(summary=_args_summary(tool, args))
            self._attempts[key] = attempt
            while len(self._attempts) > self._history_limit:
                self._attempts.popitem(last=False)
        else:
            self._attempts.move_to_end(key)
        attempt.count += 1
        if error:
            attempt.failures += 1
            attempt.last_error = redact_secrets((content or "").strip())[:200]

    def _signal(self, tool: str, signature: str, repeat: int) -> StagnationSignal:
        counts = {
            "steps": self._steps,
            "repeat": repeat,
            "failure_streak": self._failure_streak,
            "no_progress": self._no_progress,
        }
        stop_reasons: list[str] = []
        warn_reasons: list[str] = []
        if self._repeat_stop and repeat >= self._repeat_stop:
            stop_reasons.append("repeat")
        elif (
            self._repeat_warn
            and repeat >= self._repeat_warn
            and signature not in self._warned_signatures
        ):
            warn_reasons.append("repeat")
            self._warned_signatures.add(signature)
        if self._failure_stop and self._failure_streak >= self._failure_stop:
            stop_reasons.append("failures")
        elif (
            self._failure_warn
            and self._failure_streak >= self._failure_warn
            and self._failure_warned_at < self._failure_warn
        ):
            warn_reasons.append("failures")
            self._failure_warned_at = self._failure_streak
        if self._np_stop and self._no_progress >= self._np_stop:
            stop_reasons.append("no_progress")
        elif (
            self._np_warn
            and self._no_progress >= self._np_warn
            and self._np_warned_at < self._np_warn
        ):
            warn_reasons.append("no_progress")
            self._np_warned_at = self._no_progress

        if stop_reasons:
            report = self._stop_report(stop_reasons)
            return StagnationSignal(
                level="stop",
                reasons=tuple(stop_reasons),
                message=f"[停滞检测] 已达到停止阈值（{', '.join(stop_reasons)}），停止继续试探。\n{report}",
                report=report,
                counts=counts,
                last_attempt=self._last_attempt,
            )
        if warn_reasons:
            return StagnationSignal(
                level="warn",
                reasons=tuple(warn_reasons),
                message=self._warn_message(tool, warn_reasons, counts),
                counts=counts,
            )
        return StagnationSignal(counts=counts)

    def _warn_message(self, tool: str, reasons: list[str], counts: Mapping[str, int]) -> str:
        hints = {
            "repeat": (
                f"同一调用 {tool} 已得到相同结果 {counts['repeat']} 次，原样重试不会改变结果。"
                "请换策略：改变参数、换工具、先验证前提假设，或说明阻塞点后收尾。"
            ),
            "failures": (
                f"已连续失败 {counts['failure_streak']} 次。先停下来读最近一次错误，"
                "缩小复现范围、检查前提（路径/权限/环境），不要继续盲试同类命令。"
            ),
            "no_progress": (
                f"已 {counts['no_progress']} 步没有新进展。总结已知信息，换一条路径，"
                "或向用户说明卡在哪里、还缺什么，不要重复已有尝试。"
            ),
        }
        body = " ".join(hints[r] for r in reasons)
        return f"[系统提醒] 检测到停滞迹象：{body}"

    def _stop_report(self, reasons: list[str]) -> str:
        lines = [f"停止原因：{', '.join(reasons)}；本回合共 {self._steps} 步工具调用。", "已尝试路径："]
        for attempt in self._attempts.values():
            line = f"- {attempt.summary} ×{attempt.count}"
            if attempt.failures:
                line += f"（失败 {attempt.failures} 次"
                if attempt.last_error:
                    line += f"，最近错误：{attempt.last_error}"
                line += "）"
            lines.append(line)
        lines.append("建议：向用户汇报以上尝试与阻塞点，等待指示或换完全不同的方案。")
        return "\n".join(lines)

    def stop_report(self) -> str:
        with self._lock:
            return self._stop_report(["manual"])


# ------------------------------------------------------------------ 只读缓存
# 只有声明 safe_readonly 且能力全部落在文件只读范围内的工具可缓存（fail-closed）：
# browser_snapshot / process_list / git status 等虽标 safe_readonly，但状态
# 由外部世界决定，写失效覆盖不到，默认不缓存。ui 能力工具（todo_read /
# list_agents 等）读的是会话级状态，跨会话共享缓存会串话（A 会话的任务清单
# 被 B 会话读到），因此 ui 一律移出 cacheable——这是二选一里选的方案，
# 不给缓存键加 session 维度（那样同会话内 todo_write 后仍可能读到旧清单，
# 且 ui 工具结果本就便宜，缓存收益为零）。
_CACHEABLE_CAP_PREFIXES = ("fs.read",)


def is_cacheable(tool: Tool | None) -> bool:
    if tool is None or not getattr(tool, "safe_readonly", False):
        return False
    caps = tuple(tool.capabilities or ())
    # 无能力声明的 safe_readonly 工具状态来源不明（如测试/外部状态），不缓存
    return bool(caps) and all(
        str(cap).startswith(_CACHEABLE_CAP_PREFIXES) for cap in caps
    )


def tool_may_mutate(tool: Tool | None) -> bool:
    """该工具执行后是否可能改变世界状态（协调者据此失效缓存）。

    safe_readonly 是工具作者的无副作用声明：这类工具永不触发失效——旧实现
    把 safe_readonly 但能力不在 cacheable 范围的工具（browser_snapshot 等）
    也算作会改状态，于是每次只读调用都把整个缓存清掉，缓存形同虚设。
    """
    if tool is None:
        return True
    return not getattr(tool, "safe_readonly", False)


_PATH_ARG_KEYS = ("path", "paths", "file", "files", "dir", "directory", "root", "cwd")


_GLOB_MAGIC = ("*", "?", "[")


def glob_static_prefix(pattern: str) -> str:
    """glob 模式的静态前缀目录：``src/**/*.py`` -> ``src``，``**/*.py`` -> ``.``。

    缓存依赖/失效只能按真实路径比对，模式本身与被写文件永远不重叠，
    旧实现因此让 glob_files 的缓存条目在写文件后不失效（陈旧读）。
    取第一个含通配符的路径段之前的部分作为依赖目录。
    """
    text = str(pattern or "").strip()
    if not any(magic in text for magic in _GLOB_MAGIC):
        return text
    parts = text.replace("\\", "/").split("/")
    static: list[str] = []
    for part in parts:
        if any(magic in part for magic in _GLOB_MAGIC):
            break
        static.append(part)
    prefix = "/".join(static).strip()
    if prefix in ("", "~"):
        return prefix or "."
    return prefix


def _hint_value(value: str) -> str:
    text = value.strip()
    if any(magic in text for magic in _GLOB_MAGIC):
        return glob_static_prefix(text)
    return text


def path_hints(tool: Tool | None, args: Any) -> tuple[str, ...]:
    """从参数里提取路径依赖：优先 arg_roles 声明的 path 角色，其次常见键名。

    glob 模式参数（角色同为 path）收敛为静态前缀目录，见 glob_static_prefix。
    """
    if not isinstance(args, Mapping):
        return ()
    keys: list[str] = []
    if tool is not None:
        try:
            keys.extend(k for k, role in tool.roles().items() if role == "path")
        except Exception:  # noqa: BLE001 - 角色读取失败退回常见键名
            pass
    keys.extend(k for k in _PATH_ARG_KEYS if k not in keys)
    hints: list[str] = []
    for key in keys:
        value = args.get(key)
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            if isinstance(item, str) and item.strip():
                hints.append(_hint_value(item))
    return tuple(dict.fromkeys(hints))


def normalize_path(raw: str | Path, root: str | Path | None = None) -> str:
    """失效比对用的绝对路径规范化：展开 ~、相对路径按 root 拼、消掉 ./ ../。

    不要求路径存在（被删文件也要能失效），因此不用 resolve() 的严格语义；
    abspath 只做词法规范化。相对 hint 与绝对写路径旧实现互不重叠，
    写 ``/proj/a.py`` 失效不了读 ``a.py`` 的缓存条目。
    """
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        base = Path(root).expanduser() if root is not None else Path.cwd()
        path = base / path
    return os.path.abspath(str(path))


def invalidation_scope(
    tool: Tool | None, args: Any, root: str | Path | None = None
) -> tuple[str, ...] | None:
    """一次工具执行后应失效的缓存范围。

    返回 ``None`` = 全部失效（命令执行等无法定位改动范围的写操作）；
    ``()`` = 不失效（safe_readonly，或 todo_write 这类纯会话 ui 状态——
    ui 结果本就不进缓存，清缓存纯属误伤）；非空元组 = 只失效与这些
    绝对路径重叠的条目。写失败/超时也应按此失效：部分写入可能已落盘。
    """
    if tool is not None and getattr(tool, "safe_readonly", False):
        return ()
    caps = tuple(str(cap) for cap in (getattr(tool, "capabilities", None) or ()))
    if caps and all(cap == "ui" or cap.startswith("ui:") or cap.startswith("ui.") for cap in caps):
        return ()
    hints = path_hints(tool, args)
    if hints:
        return tuple(normalize_path(hint, root) for hint in hints)
    return None


def workspace_fingerprint(root: str | Path, paths: Iterable[str | Path] = ()) -> str:
    """工作区指纹：根目录 + 给定路径的 (mtime_ns, size)。只 stat，不读内容。

    路径是目录时额外纳入目录项的 (名称, mtime_ns, size, 是否目录)：只 stat
    目录本身时，外部编辑器改目录内文件不改变目录 mtime，list_dir/glob 的
    缓存会陈旧读到旧大小/旧清单。目录项上限 512，超出时纳入总数兜底。
    paths 为空时指纹只区分工作区，状态变化靠 ReadonlyCache.invalidate 兜底。
    """
    parts = [str(Path(root).expanduser())]
    for raw in paths:
        path = Path(_hint_value(str(raw))).expanduser()
        if not path.is_absolute():
            path = Path(root) / path
        try:
            stat = path.stat()
        except OSError:
            parts.append(f"{path}:missing")
            continue
        parts.append(f"{path}:{stat.st_mtime_ns}:{stat.st_size}")
        if path.is_dir():
            try:
                children = sorted(path.iterdir(), key=lambda child: child.name)
            except OSError:
                children = []
            parts.append(f"entries:{len(children)}")
            for child in children[:512]:
                try:
                    child_stat = child.stat()
                    parts.append(
                        f"{child.name}:{child_stat.st_mtime_ns}:{child_stat.st_size}"
                        f":{int(child.is_dir())}"
                    )
                except OSError:
                    parts.append(f"{child.name}:missing")
    return _sha("\0".join(parts))[:32]


@dataclass
class _CacheEntry:
    tool: str
    result: ToolResult
    stored_at: float
    chars: int
    hints: tuple[str, ...]


class ReadonlyCache:
    """safe_readonly 工具结果的短 TTL、大小有界 LRU 缓存。

    键 = 工具名 + 规范化参数 + 工作区指纹（整体哈希，原始参数不留存）。
    错误结果不缓存；超大单条不缓存；写操作后由协调者调 ``invalidate``
    （可按路径缩小范围，无路径依赖的条目在按路径失效时保守一并清除）。
    """

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_CACHE_TTL_S,
        max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
        max_chars: int = DEFAULT_CACHE_MAX_CHARS,
        max_entry_chars: int = DEFAULT_CACHE_MAX_ENTRY_CHARS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_s < 0 or max_entries < 0 or max_chars < 0 or max_entry_chars < 0:
            raise ValueError("缓存 TTL/容量不能为负（0 表示禁用对应维度）")
        self._ttl = float(ttl_s)
        self._max_entries = int(max_entries)
        self._max_chars = int(max_chars)
        self._max_entry_chars = int(max_entry_chars)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._total_chars = 0
        self._hits = self._misses = self._puts = 0
        self._evictions = self._expirations = self._invalidations = 0

    @classmethod
    def from_config(cls, cfg: Any) -> ReadonlyCache:
        return cls(
            ttl_s=float(getattr(cfg, "cache_ttl_s", DEFAULT_CACHE_TTL_S)),
            max_entries=int(getattr(cfg, "cache_max_entries", DEFAULT_CACHE_MAX_ENTRIES)),
            max_chars=int(getattr(cfg, "cache_max_chars", DEFAULT_CACHE_MAX_CHARS)),
            max_entry_chars=int(
                getattr(cfg, "cache_max_entry_chars", DEFAULT_CACHE_MAX_ENTRY_CHARS)
            ),
        )

    @property
    def enabled(self) -> bool:
        return self._ttl > 0 and self._max_entries > 0 and self._max_chars > 0

    @staticmethod
    def _key(tool_name: str, args: Any, fingerprint: str) -> str:
        return _sha(f"{tool_name}\0{canonical_args(args)}\0{fingerprint or ''}")

    def get(
        self,
        tool: Tool | str,
        args: Any,
        *,
        fingerprint: str = "",
    ) -> ToolResult | None:
        """命中返回结果副本（details 带 cached=True 与 cache_age_s），否则 None。"""
        name = tool.name if isinstance(tool, Tool) else str(tool)
        if not self.enabled or (isinstance(tool, Tool) and not is_cacheable(tool)):
            return None
        key = self._key(name, args, fingerprint)
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            age = now - entry.stored_at
            if age > self._ttl:
                self._drop(key)
                self._expirations += 1
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            details = dict(entry.result.details)
            details["cached"] = True
            details["cache_age_s"] = round(age, 3)
            return ToolResult(content=entry.result.content, is_error=False, details=details)

    def put(
        self,
        tool: Tool | str,
        args: Any,
        result: ToolResult,
        *,
        fingerprint: str = "",
    ) -> bool:
        """存入成功结果；不可缓存/错误/超大时返回 False。"""
        name = tool.name if isinstance(tool, Tool) else str(tool)
        if not self.enabled or result.is_error:
            return False
        if isinstance(tool, Tool) and not is_cacheable(tool):
            return False
        chars = len(result.content or "")
        if self._max_entry_chars and chars > self._max_entry_chars:
            return False
        if chars > self._max_chars:
            return False
        key = self._key(name, args, fingerprint)
        hints = path_hints(tool if isinstance(tool, Tool) else None, args)
        with self._lock:
            if key in self._entries:
                self._drop(key)
            self._entries[key] = _CacheEntry(
                tool=name,
                result=ToolResult(
                    content=result.content, is_error=False, details=dict(result.details)
                ),
                stored_at=self._clock(),
                chars=chars,
                hints=hints,
            )
            self._total_chars += chars
            self._puts += 1
            while len(self._entries) > self._max_entries or self._total_chars > self._max_chars:
                self._drop(next(iter(self._entries)))
                self._evictions += 1
            return key in self._entries

    def invalidate(
        self,
        paths: Iterable[str | Path] | None = None,
        *,
        tool: str | None = None,
        root: str | Path | None = None,
    ) -> int:
        """写操作后失效，返回清除条数。

        无参数清全部；给 paths 只清路径依赖相交的条目（无依赖信息的条目
        保守一并清除）；给 tool 只清该工具的条目；两者可叠加。
        paths 与条目 hint 都先规范化为绝对路径（相对按 root）再比对，
        相对读 / 绝对写（或反之）也能正确失效。
        """
        targets = (
            [normalize_path(p, root) for p in paths] if paths is not None else None
        )
        with self._lock:
            removed = 0
            for key, entry in list(self._entries.items()):
                if tool is not None and entry.tool != tool:
                    continue
                if targets is not None and entry.hints and not any(
                    _paths_overlap(normalize_path(hint, root), target)
                    for hint in entry.hints
                    for target in targets
                ):
                    continue
                self._drop(key)
                removed += 1
            self._invalidations += removed
            return removed

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._total_chars -= entry.chars

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "puts": self._puts,
                "evictions": self._evictions,
                "expirations": self._expirations,
                "invalidations": self._invalidations,
                "entries": len(self._entries),
                "chars": self._total_chars,
            }


def _paths_overlap(a: str, b: str) -> bool:
    pa, pb = Path(a), Path(b)
    try:
        return pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa)
    except (ValueError, RuntimeError):
        return a == b


# ------------------------------------------------------------------ 结果去重
@dataclass(frozen=True)
class DedupeOutcome:
    results: list[ToolResult]
    seen: dict[str, str]  # 内容哈希 -> 首次出现的引用标记；跨批次回传给下一次调用
    replaced: int = 0
    saved_chars: int = 0


def dedupe_results(
    results: Sequence[ToolResult],
    *,
    ids: Sequence[str] | None = None,
    seen: Mapping[str, str] | None = None,
    min_chars: int = DEFAULT_DEDUPE_MIN_CHARS,
    max_seen: int = DEFAULT_DEDUPE_MAX_SEEN,
) -> DedupeOutcome:
    """相同内容的工具结果只留一份，后续替换为引用标记（纯函数，不改入参）。

    与 context.dedupe_tool_results 的分工：那是发请求前对历史副本的占位
    （保留最后一份）；这里在结果写回会话前去重（保留第一份），引用标记
    指向首次出现处。ids 应传 tool_call id 使引用可定位；不传则用序号。
    seen 跨步回传可去重整个回合；超过 max_seen 时淘汰最旧的哈希。
    小于 min_chars 的结果不去重（标记本身不比原文短多少）。
    """
    known: dict[str, str] = dict(seen or {})
    out: list[ToolResult] = []
    replaced = saved = 0
    for index, result in enumerate(results):
        content = result.content or ""
        if len(content) < max(0, min_chars) or result.details.get("deduped_from"):
            out.append(result)
            continue
        digest = result_hash(content, result.is_error)
        ref = known.get(digest)
        if ref is None:
            known[digest] = str(ids[index]) if ids and index < len(ids) else f"#{index}"
            out.append(result)
            continue
        marker = (
            f"[工具结果与 {ref} 相同（sha256:{digest[:12]}，{len(content)} 字符），"
            f"已去重；完整内容见 {ref} 的结果]"
        )
        details = dict(result.details)
        details["deduped_from"] = ref
        details["deduped_sha256"] = digest
        out.append(ToolResult(content=marker, is_error=result.is_error, details=details))
        replaced += 1
        saved += len(content) - len(marker)
    if max_seen > 0 and len(known) > max_seen:
        for digest in list(known)[: len(known) - max_seen]:
            del known[digest]
    return DedupeOutcome(results=out, seen=known, replaced=replaced, saved_chars=saved)


# ------------------------------------------------------------------ 验证闭环
@dataclass(frozen=True)
class VerificationDecision:
    needed: bool
    action: Literal["none", "pending", "remind", "require", "exhausted"]
    method: Literal["none", "tests", "checks", "tests+checks", "reread"]
    commands: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()       # 建议调用的工具（run_checks / run_tests）
    framework: str = ""
    code_files: tuple[str, ...] = ()
    other_files: tuple[str, ...] = ()
    attempts_remaining: int = 0
    reason: str = ""
    message: str = ""                 # 给模型的提示文本（action 为 remind/require 时）


def is_code_file(path: str | Path) -> bool:
    name = Path(str(path)).name
    if name in {"Makefile", "Dockerfile", "CMakeLists.txt"}:
        return True
    suffix = Path(name).suffix.lower()
    return suffix not in NON_CODE_SUFFIXES


def is_test_file(path: str | Path) -> bool:
    return bool(_TEST_NAME.search(str(path)))


def classify_changed_files(
    changed_files: Iterable[str | Path],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    code: list[str] = []
    other: list[str] = []
    for raw in changed_files:
        text = str(raw)
        (code if is_code_file(text) else other).append(text)
    return tuple(dict.fromkeys(code)), tuple(dict.fromkeys(other))


_COMPLETION = re.compile(
    r"(已(经)?(完成|修复|实现|解决|搞定)|任务完成|全部完成|done\b|fixed\b|completed\b)",
    re.IGNORECASE,
)
_COMPLETION_NEGATION = re.compile(r"(未|尚未|还没|没有|无法|不能|not\s|n't\s).{0,6}(完成|修复|实现|done|fixed)", re.IGNORECASE)


def claims_completion(text: str) -> bool:
    """最终答复是否声称完成（保守判定；协调者也可直接以「无 tool_calls」为准）。"""
    body = (text or "").strip()
    if not body or _COMPLETION_NEGATION.search(body):
        return False
    return bool(_COMPLETION.search(body))


DetectTests = Callable[[Path, list[str]], "tuple[str, str] | None"]
DetectChecks = Callable[[Path], list[str]]


def resolve_verify_mode(dev_cfg: Any) -> str:
    """从 [dev] 配置对象解析验证模式，兼容旧 verify_reminder=False。"""
    mode = str(getattr(dev_cfg, "verify_mode", "") or "").strip().lower()
    if mode in VERIFY_MODES:
        return mode
    return "enforce" if getattr(dev_cfg, "verify_reminder", True) else "off"


def decide_verification(
    changed_files: Iterable[str | Path],
    *,
    claimed_done: bool,
    mode: str = "enforce",
    already_verified: bool = False,
    attempts_used: int = 0,
    max_attempts: int = DEFAULT_VERIFY_MAX_ATTEMPTS,
    root: str | Path | None = None,
    test_command: str = "",
    check_commands: Sequence[str] = (),
    detect_tests: DetectTests | None = None,
    detect_checks: DetectChecks | None = None,
) -> VerificationDecision:
    """根据本回合改动与完成声称，决定是否需要验证、用什么方式、还能催几次。

    - 代码改动 + 声称完成：remind 提醒一次，enforce 强制（最多 max_attempts 次，
      用尽后 action=exhausted，协调者应放行结束但在答复中标注未验证）；
    - 代码改动但未声称完成：action=pending，不打扰正在干活的模型；
    - 只有文档/配置等非代码改动：至多 remind 回读，不强制跑测试；
    - 验证方式：配置命令优先；其次注入的 dev 识别函数；都未注入时给出
      run_checks/run_tests 工具名，由 dev 扩展执行时自行识别；
      识别明确无可用命令时退回回读（reread）改动文件。
    """
    mode = (mode or "enforce").strip().lower()
    if mode not in VERIFY_MODES:
        raise ValueError(f"verify_mode 必须是 {'|'.join(VERIFY_MODES)}，收到 {mode!r}")
    code, other = classify_changed_files(changed_files)
    base = {"code_files": code, "other_files": other}
    if mode == "off":
        return VerificationDecision(False, "none", "none", reason="verify_mode=off", **base)
    if not code and not other:
        return VerificationDecision(False, "none", "none", reason="本回合无文件改动", **base)
    if already_verified:
        return VerificationDecision(False, "none", "none", reason="改动后已验证", **base)
    if not claimed_done:
        return VerificationDecision(
            bool(code), "pending" if code else "none", "none",
            reason="尚未声称完成，验证待定" if code else "仅非代码改动",
            **base,
        )
    if not code:
        return VerificationDecision(
            True, "remind", "reread", **base,
            reason="仅非代码改动，回读确认即可",
            message=(
                f"[系统提醒] 你修改了 {', '.join(other[:5])} 并声称完成。"
                "请回读改动内容确认无误（格式、链接、配置语法），再结束。"
            ),
        )

    # 代码改动 + 声称完成：选验证方式
    root_path = Path(root) if root is not None else Path.cwd()
    commands: list[str] = []
    tools: list[str] = []
    framework = ""
    checks_known = bool(check_commands) or detect_checks is not None
    tests_known = bool(test_command.strip()) or detect_tests is not None
    check_cmds = [c for c in check_commands if str(c).strip()]
    if not check_cmds and detect_checks is not None:
        check_cmds = list(detect_checks(root_path) or [])
    test_cmd = test_command.strip()
    if not test_cmd and detect_tests is not None:
        test_paths = [p for p in code if is_test_file(p)]
        detected = detect_tests(root_path, test_paths)
        if detected:
            framework, test_cmd = detected
    if check_cmds:
        commands.extend(check_cmds)
        tools.append("run_checks")
    elif not checks_known:
        tools.append("run_checks")  # 交给 dev 工具执行时识别
    if test_cmd:
        commands.append(test_cmd)
        tools.append("run_tests")
    elif not tests_known:
        tools.append("run_tests")
    if "run_checks" in tools and "run_tests" in tools:
        method: Literal["tests", "checks", "tests+checks", "reread"] = "tests+checks"
    elif "run_tests" in tools:
        method = "tests"
    elif "run_checks" in tools:
        method = "checks"
    else:
        method = "reread"

    remaining = max(0, max_attempts - attempts_used)
    files_text = ", ".join(Path(p).name for p in code[:5])
    if len(code) > 5:
        files_text += f" 等 {len(code)} 个文件"
    how = (
        "、".join(tools)
        + (f"（命令：{'; '.join(commands)}）" if commands else "")
        if tools
        else f"回读改动文件（{files_text}）逐一确认"
    )
    common = {
        **base,
        "method": method,
        "commands": tuple(commands),
        "tools": tuple(tools),
        "framework": framework,
        "attempts_remaining": remaining,
    }
    if mode == "remind":
        if attempts_used >= 1:
            return VerificationDecision(
                True, "exhausted", **common,
                reason="remind 模式已提醒过一次",
                message="",
            )
        return VerificationDecision(
            True, "remind", **{**common, "attempts_remaining": 1},
            reason="代码改动未验证（remind）",
            message=(
                f"[系统提醒] 你在本轮修改了代码（{files_text}），但还没有运行测试或检查。"
                f"请先用 {how} 验证改动并修复发现的问题；"
                "如果确实无法或不需要验证，直接说明原因后结束。"
            ),
        )
    # enforce
    if remaining <= 0:
        return VerificationDecision(
            True, "exhausted", **common,
            reason=f"enforce 验证已达上限 {max_attempts} 次仍未通过/未执行",
            message=(
                f"[系统提醒] 验证已尝试 {attempts_used} 次仍未完成。"
                "请结束回合，并在最终答复中明确标注改动未经验证及原因，不要声称已验证通过。"
            ),
        )
    return VerificationDecision(
        True, "require", **common,
        reason="代码改动未验证（enforce）",
        message=(
            f"[系统要求] 你修改了代码（{files_text}）并声称完成，但改动尚未验证。"
            f"必须先用 {how} 验证（第 {attempts_used + 1}/{max_attempts} 次）；"
            "验证失败就修复后重新验证，全部通过后才能给出完成结论。"
            "确实无法验证时说明具体原因，不要声称已完成且已验证。"
        ),
    )



# ------------------------------------------------------------------ 工具选择学习
@dataclass
class _ToolStat:
    calls: int = 0
    successes: int = 0
    failures: int = 0
    total_latency_ms: float = 0.0


class ToolLearning:
    """轻量工具选择学习：按历史成功率 + 延迟给 deferred 工具排序/推荐。

    确定性、可解释（不是黑盒模型）：score = 0.7 * 成功率 + 0.3 * 延迟分，
    成功率用 Laplace 平滑 (成功+1)/(调用+2)（无历史 = 0.5，不奖不罚），
    延迟分 = 1 / (1 + 平均延迟秒)（无历史 = 0.5）。同分按工具名排序，
    同一历史永远得到同一顺序。只影响目录排序与推荐顺序，不隐藏任何工具。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: dict[str, _ToolStat] = {}

    def record(self, tool: str, *, ok: bool, latency_ms: float = 0.0) -> None:
        name = str(tool or "").strip()
        if not name:
            return
        with self._lock:
            stat = self._stats.setdefault(name, _ToolStat())
            stat.calls += 1
            if ok:
                stat.successes += 1
            else:
                stat.failures += 1
            if latency_ms and latency_ms > 0:
                stat.total_latency_ms += float(latency_ms)

    def score(self, tool: str) -> float:
        with self._lock:
            stat = self._stats.get(str(tool))
            if stat is None or stat.calls == 0:
                return 0.5
            success_rate = (stat.successes + 1) / (stat.calls + 2)
            avg_s = (stat.total_latency_ms / stat.calls) / 1000.0
            latency_score = 1.0 / (1.0 + avg_s) if stat.total_latency_ms > 0 else 0.5
            return round(0.7 * success_rate + 0.3 * latency_score, 6)

    def rank(self, names: Iterable[str]) -> list[str]:
        """按 score 降序、同分按名升序的确定性排序。"""
        return sorted((str(n) for n in names), key=lambda n: (-self.score(n), n))

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            items = sorted(self._stats.items())
            return {
                name: {
                    "calls": stat.calls,
                    "successes": stat.successes,
                    "failures": stat.failures,
                    "success_rate": round(stat.successes / stat.calls, 4) if stat.calls else 0.0,
                    "avg_latency_ms": round(stat.total_latency_ms / stat.calls, 1)
                    if stat.calls else 0.0,
                    "score": self.score(name),
                }
                for name, stat in items
            }


# ------------------------------------------------------------------ 预算
def estimate_reservation_tokens(
    *,
    request_chars: int = 0,
    history_chars: int = 0,
    tool_schema_chars: int = 0,
    fixed_overhead_chars: int = 0,
    max_output_tokens: int = 0,
    chars_per_token: float = 3.0,
) -> int:
    """回合开始的预算预留估算：请求 + 历史 + 工具 schema + 固定开销 + 输出上限。

    旧估算只算 请求/3 + max_tokens，长历史/31 个工具 schema/系统提示
    全部漏算，并发回合能一起冲过每日预算。chars_per_token 非法时退回 3。
    """
    ratio = chars_per_token if chars_per_token and chars_per_token > 0 else 3.0
    chars = max(0, request_chars) + max(0, history_chars) + max(0, tool_schema_chars) \
        + max(0, fixed_overhead_chars)
    return int(chars / ratio) + max(0, int(max_output_tokens or 0))


def budget_exceeded(*, used_tokens: int, next_estimate_tokens: int = 0, budget_tokens: int) -> bool:
    """预算硬停判定：已用达到上限，或（已用>0 且 已用+下一步预估超限）。

    第一步 used=0 时不因预估超限直接拒绝——预估可能高估，先真跑一步
    拿到真实 usage 再判；之后每步都把下一步的预留算进去，避免刚好
    卡在上限前再发一次大请求把预算冲爆。
    """
    if budget_tokens <= 0:
        return False
    if used_tokens >= budget_tokens:
        return True
    return used_tokens > 0 and used_tokens + max(0, next_estimate_tokens) > budget_tokens


def budget_stop_text(
    *,
    used_tokens: int,
    budget_tokens: int,
    completed: Sequence[str] = (),
    unfinished: Sequence[str] = (),
    delivered_text: str = "",
) -> str:
    """预算硬停的优雅收尾文本：说明已完成/未完成，而不是硬崩或静默截断。"""
    lines = []
    if delivered_text.strip():
        lines.append(delivered_text.strip())
    lines.append(
        f"[预算上限] 本回合 token 用量已达上限（已用 {used_tokens} / 上限 {budget_tokens}），"
        "已停止继续调用模型。"
    )
    done = [str(item) for item in completed if str(item).strip()]
    pending = [str(item) for item in unfinished if str(item).strip()]
    lines.append("已完成：" + ("；".join(done) if done else "（无已确认完成的事项）"))
    lines.append("未完成：" + ("；".join(pending) if pending else "（无记录的未完成事项）"))
    lines.append("如需继续，请调大预算或把任务拆小后重新发送。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 上下文溢出识别
_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "context length exceeded",
    "maximum context length",
    "prompt is too long",
    "context too long",
    "too many tokens",
    "input is too long",
    "request too large for model",
    "上下文过长",
    "上下文超出",
    "超出上下文",
)


def is_context_overflow_error(exc: BaseException | None) -> bool:
    """provider 上下文溢出错误识别（loop 压缩后重发一次的触发条件）。

    对接点：优先委托 A 线 ``providers.base.is_context_overflow``
    （compaction 同名亦可）；尚不存在时用本地字符串/状态码识别（413，或
    400 且文案含 context/token 溢出标记）。限流/鉴权错误不误判。
    """
    if exc is None:
        return False
    is_context_overflow = None
    for module_name in ("markbot.kernel.providers.base", "markbot.kernel.compaction"):
        try:
            module = __import__(module_name, fromlist=["is_context_overflow"])
            is_context_overflow = getattr(module, "is_context_overflow", None)
        except Exception:  # noqa: BLE001 - 接口未落地时走本地识别
            is_context_overflow = None
        if callable(is_context_overflow):
            break
    if callable(is_context_overflow):
        try:
            return bool(is_context_overflow(exc))
        except Exception:  # noqa: BLE001 - 委托失败退回本地识别
            pass
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    text = str(exc).lower()
    if status == 413 or "http 413" in text:
        return True
    if any(marker in text for marker in _OVERFLOW_MARKERS):
        return True
    return bool(
        (status == 400 or "http 400" in text)
        and "context" in text
        and ("token" in text or "length" in text or "long" in text)
    )


# ------------------------------------------------------------------ 子代理黑板
def build_blackboard(parent: Any, *, max_facts: int = 20) -> str:
    """父会话已确认事实的只读黑板（spawn 时注入子代理 prompt）。

    来源（只取已确认、不取猜测）：``metadata['confirmed_facts']``
    （字符串或 {fact/text} dict 列表）、已完成 todo、父会话已改动文件。
    无内容返回空串。子代理只读这份黑板，结果经五段结构汇总回父。
    """
    facts: list[str] = []
    metadata = getattr(parent, "metadata", None) or {}
    raw_facts = metadata.get("confirmed_facts") if isinstance(metadata, dict) else None
    for item in raw_facts or []:
        if isinstance(item, Mapping):
            text = str(item.get("fact") or item.get("text") or "").strip()
        else:
            text = str(item or "").strip()
        if text and text not in facts:
            facts.append(text)
    for todo in getattr(parent, "todos", None) or []:
        if isinstance(todo, Mapping) and todo.get("status") == "completed":
            text = f"已完成：{todo.get('content', '')}".strip()
            if text not in facts:
                facts.append(text)
    changed = sorted((getattr(parent, "file_changes", None) or {}).keys())
    lines: list[str] = []
    if facts:
        lines.append("父会话已确认事实（只读黑板，不要重复验证、不要推翻；与实测冲突时在【风险】里指出）：")
        lines.extend(f"- {fact}" for fact in facts[:max_facts])
    if changed:
        lines.append("父会话已改动文件：" + "、".join(changed[:20]))
    return "\n".join(lines)



__all__ = [
    "NON_CODE_SUFFIXES",
    "VERIFY_MODES",
    "DedupeOutcome",
    "ReadonlyCache",
    "ToolLearning",
    "StagnationSignal",
    "StagnationTracker",
    "VerificationDecision",
    "budget_exceeded",
    "budget_stop_text",
    "build_blackboard",
    "canonical_args",
    "claims_completion",
    "classify_changed_files",
    "decide_verification",
    "dedupe_results",
    "estimate_reservation_tokens",
    "glob_static_prefix",
    "invalidation_scope",
    "is_cacheable",
    "is_context_overflow_error",
    "is_code_file",
    "is_test_file",
    "normalize_path",
    "path_hints",
    "resolve_verify_mode",
    "result_hash",
    "tool_may_mutate",
    "workspace_fingerprint",
]
