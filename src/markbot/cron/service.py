"""定时任务服务：持久化、到点触发与运行历史。

只负责“什么时候跑”，不关心“怎么跑”：到点后调用 ``on_job`` 回调，由
``markbot.cron.runner`` 复用 ``Kernel.run`` 执行。调度器、HTTP 请求与 CLI
是不同进程却共享同一个 job 文件：所有改写都在进程内锁 + 跨进程文件锁内
完成（读-改-写合并、fsync 后原子替换），执行用 per-job claim 文件防重入。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from markbot.api.redaction import redact_secrets
from markbot.cron.types import (
    TIPS_MAX_CHARS,
    CronJob,
    CronJobState,
    CronPayload,
    CronRun,
    CronSchedule,
    new_job_id,
    new_run_id,
    now_ms,
)
from markbot.schema.locking import learned_write_lock

logger = logging.getLogger("markbot.cron")

CronCallback = Callable[[CronJob], Awaitable[str]]

# 连续读失败达到这个次数就认为调度已停摆，健康检查标 degraded
LOAD_FAILURE_THRESHOLD = 3
# 上限：防止模型/注入把调度器变成刷屏或资源耗尽工具
MAX_JOBS = 100
MAX_MESSAGE_CHARS = 8000
MIN_EVERY_MS = 60_000
MAX_EVERY_MS = 366 * 24 * 3600 * 1000
MAX_CRON_EXPR_CHARS = 128
MAX_AT_HORIZON_MS = 5 * 366 * 24 * 3600 * 1000
# runs/<job_id>/ 明细保留：与 jobs.json 里的 history 分开清理，避免无限膨胀
RUNS_KEEP = 20
RUNS_MAX_AGE_S = 30 * 24 * 3600
# 同 job 已在另一进程执行时，本进程多久后再试（避免每轮 tick 空转）
CLAIM_RETRY_S = 30.0
# 同步 tick 钩子最多占用调度线程这么久；超时后转入后台继续，不再阻塞调度
TICK_HOOK_TIMEOUT_S = 0.25
# 满载/无到期任务时的最小调度间隔（秒）：避免 20Hz 空转与重复日志
SCHEDULER_MIN_IDLE_S = 1.0
# 后台 tick 钩子的最小触发间隔（秒），避免热路径反复重跑
BACKGROUND_TICK_HOOK_MIN_INTERVAL_S = 1.0
# 停机时等待取消任务收尾的最长时间（秒）
SHUTDOWN_CANCEL_S = 1.0
_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NOTIFY_KEYS = ("url", "chat_id", "reply_to", "reply_in_thread")


def _record_history(history: list[Any], record: Any) -> None:
    """把新记录并入倒序历史；同一毫秒内本次运行视为最新，排在旧记录前。

    历史本身保持最新在前，稳定排序无法区分同时间戳的先后，因此排序后把本次记录
    移到它时间组的最前面。
    """
    history.append(record)
    history.sort(key=lambda item: item.started_at_ms, reverse=True)
    current = next(
        (index for index, item in enumerate(history) if item.run_id == record.run_id),
        None,
    )
    if current is None:
        return
    target = current
    while target > 0 and history[target - 1].started_at_ms == record.started_at_ms:
        target -= 1
    if target != current:
        history.pop(current)
        history.insert(target, record)


def _clean_notify(notify: dict[str, str] | None) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key in _NOTIFY_KEYS:
        value = str((notify or {}).get(key) or "").strip()
        if value:
            if len(value) > 512:
                raise CronError(f"notify.{key} 过长")
            cleaned[key] = value
    return cleaned


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)

_SERVICE: CronService | None = None


def set_service(service: CronService | None) -> None:
    """登记进程内唯一的调度服务，供 cron 工具和关闭流程使用。"""
    global _SERVICE
    _SERVICE = service


def get_service() -> CronService | None:
    return _SERVICE


class CronError(ValueError):
    """调度参数或任务状态不合法。"""


class CronStoreError(CronError):
    """任务文件不可读。"""


class _TickHookWorker:
    """后台 tick 钩子：触发立即返回，重叠触发合并为至多一次补跑。"""

    def __init__(self, hook: Callable[[], None], name: str) -> None:
        self.hook = hook
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def trigger(self) -> None:
        self._wake.set()

    def stop(self, *, timeout: float = 0.5) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._wake.wait(timeout=1.0):
                continue
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.hook()
            except Exception:  # 钩子失败不拖垮 worker，也不影响后续 tick
                logger.exception("cron tick 后台钩子执行失败")


def resolve_timezone(name: str | None):
    if not name:
        return datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CronError(f"未知时区: {name}") from exc


def cron_next_ms(expr: str, tz_name: str | None, base_ms: int) -> int:
    try:
        from croniter import croniter
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise CronError(
            "cron 表达式需要 croniter：pip install 'markbot[cron]'"
        ) from exc
    tz = resolve_timezone(tz_name)
    base = datetime.fromtimestamp(base_ms / 1000, tz=tz)
    try:
        nxt = croniter(expr, base).get_next(datetime)
    except Exception as exc:
        raise CronError(f"cron 表达式不合法: {expr} -> {exc}") from exc
    return int(nxt.timestamp() * 1000)


class CronService:
    def __init__(
        self,
        store_path: Path | str,
        *,
        on_job: CronCallback | None = None,
        default_delivery: str = "auto",
        default_timezone: str | None = None,
        max_history: int = 3,
        max_delay_s: float = 60.0,
        max_concurrent: int = 2,
        job_timeout_s: float = 1800.0,
        max_retries: int = 1,
        retry_backoff_s: float = 300.0,
        misfire_policy: str = "run_once",
        misfire_grace_s: float = 6 * 3600.0,
        alert_after_failures: int = 2,
        on_failure: Callable[[CronJob, int, str], None] | None = None,
        max_jobs: int = MAX_JOBS,
        lock_timeout_s: float = 10.0,
    ) -> None:
        self.store_path = Path(store_path)
        self.on_job = on_job
        self.default_delivery = (
            default_delivery if default_delivery in ("auto", "none", "channel") else "auto"
        )
        self.default_timezone = default_timezone or None
        self.max_history = max(1, int(max_history))
        self.max_delay_s = max(0.05, float(max_delay_s))
        # 可靠性（ADR 0010）：并发执行、单次超时、失败重试、错过触发的补跑策略、连续失败告警
        self.max_concurrent = max(1, int(max_concurrent))
        self.job_timeout_s = max(0.0, float(job_timeout_s or 0))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(1.0, float(retry_backoff_s))
        self.misfire_policy = misfire_policy if misfire_policy in ("skip", "run_once") else "run_once"
        self.misfire_grace_s = max(0.0, float(misfire_grace_s))
        self.alert_after_failures = max(0, int(alert_after_failures))
        self.on_failure = on_failure
        self.max_jobs = max(1, int(max_jobs))
        self.lock_timeout_s = max(0.05, float(lock_timeout_s))
        self._inflight: dict[str, asyncio.Task[CronRun]] = {}
        self._executing: set[str] = set()
        # 超时取消后仍在收尾的旧执行：槽位立即释放，但同一 job 不重叠重入
        self._abandoned: dict[str, asyncio.Task[Any]] = {}
        # 跨进程 claim 冲突后的短期退避（内存策略：重启/改期/启停/手动触发时重置）
        self._blocked_until: dict[str, float] = {}
        self._full_logged = False
        self._last_background_hook_at = 0.0

        self._lock = threading.RLock()
        self._running = False
        self._stop_requested = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        # 任务文件持续读不出来时线程还活着，但业务已经停摆：健康检查要能看见
        self._tick_hooks: list[Callable[[], None]] = []
        self._background_hooks: dict[Callable[[], None], _TickHookWorker | None] = {}
        self._hook_threads: dict[Callable[[], None], threading.Thread] = {}
        self._hook_lock = threading.Lock()
        self._load_failures = 0
        self._last_load_error = ""
        self._last_scan_ok: float | None = None

    # ------------------------------------------------------------- persistence
    @property
    def store_dir(self):
        return self.store_path.parent

    @contextlib.contextmanager
    def _store_lock(self):
        """进程内锁 + 跨进程文件锁：CLI 与 serve 同时改 jobs.json 不互相覆盖。

        复用 schema 的跨进程锁实现（可重入）；锁文件为同目录 ``.jobs.lock``。
        只包短临界区（读-改-写），执行本身不持锁。
        """
        with self._lock:
            try:
                with learned_write_lock(
                    self.store_path.with_suffix(""), timeout_s=self.lock_timeout_s
                ):
                    yield
            except TimeoutError as exc:
                raise CronError("定时任务文件正被其它进程写入，请稍后重试") from exc

    def _load(self) -> list[CronJob]:
        if not self.store_path.exists():
            return []
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CronStoreError(f"读取定时任务失败: {self.store_path} -> {exc}") from exc
        if isinstance(raw, dict):
            items = raw.get("jobs") or []
        elif isinstance(raw, list):
            items = raw
        else:
            items = []
        jobs: list[CronJob] = []
        for item in items:
            if isinstance(item, dict):
                jobs.append(CronJob.from_dict(item))
        return jobs

    def _save(self, jobs: list[CronJob]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "jobs": [job.to_dict() for job in jobs]}
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = self.store_path.with_name(
            f".{self.store_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.store_path)
        _fsync_dir(self.store_path.parent)

    def _write_run(self, job: CronJob, run: CronRun) -> None:
        if not _JOB_ID.match(job.id):
            logger.warning("job id 不合法，跳过运行记录写入 id=%r", job.id[:40])
            return
        target = self.store_dir / "runs" / job.id
        try:
            target.mkdir(parents=True, exist_ok=True)
            data = {"job_id": job.id, "job_name": job.name, "run": run.to_dict()}
            path = target / f"{run.run_id}.json"
            with path.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            _fsync_dir(target)
        except OSError:
            logger.warning("写入运行记录失败 job=%s run=%s", job.id, run.run_id)
            return
        self._prune_runs(job.id)

    def _prune_runs(self, job_id: str | None = None) -> None:
        """清理 runs 明细：每任务保留最近 RUNS_KEEP 条且不超 RUNS_MAX_AGE_S。

        job_id 为空时扫全部目录（含已删除任务的孤儿目录，过期后整目录移除）。
        """
        root = self.store_dir / "runs"
        if not root.is_dir():
            return
        keep = max(RUNS_KEEP, self.max_history)
        cutoff = time.time() - RUNS_MAX_AGE_S
        dirs = [root / job_id] if job_id else [d for d in root.iterdir() if d.is_dir()]
        for directory in dirs:
            try:
                files = sorted(
                    (f for f in directory.glob("*.json") if f.is_file()),
                    key=lambda f: f.stat().st_mtime,
                    reverse=True,
                )
            except OSError:
                continue
            for index, path in enumerate(files):
                try:
                    if index >= keep or path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass
            if job_id is None:
                with contextlib.suppress(OSError):
                    directory.rmdir()  # 只在已空时成功

    # ----------------------------------------------------------------- queries
    def list_jobs(self, *, include_disabled: bool = True) -> list[CronJob]:
        with self._lock:
            jobs = self._load()
        return sorted(
            (job for job in jobs if include_disabled or job.enabled),
            key=lambda job: (job.state.next_run_at_ms or 0, job.created_at_ms),
        )

    def get_job(self, job_id: str) -> CronJob | None:
        with self._lock:
            for job in self._load():
                if job.id == job_id:
                    return job
        return None

    # -------------------------------------------------------------------- CRUD
    @staticmethod
    def _validate_message(message: str) -> str:
        text = (message or "").strip()
        if not text:
            raise CronError("任务内容不能为空")
        if len(text) > MAX_MESSAGE_CHARS:
            raise CronError(f"任务内容过长（{len(text)} 字符，上限 {MAX_MESSAGE_CHARS}）")
        return text

    def _validate_schedule(self, schedule: CronSchedule, now: int) -> None:
        """新建/改期时的周期与长度上限（存量任务不回溯校验，避免升级后被停用）。"""
        if schedule.kind == "every":
            if not schedule.every_ms or schedule.every_ms < MIN_EVERY_MS:
                raise CronError(f"every_seconds 不能小于 {MIN_EVERY_MS // 1000} 秒")
            if schedule.every_ms > MAX_EVERY_MS:
                raise CronError("every_seconds 过大（上限 366 天）")
        elif schedule.kind == "cron":
            expr = (schedule.expr or "").strip()
            if not expr:
                raise CronError("cron 表达式不能为空")
            if len(expr) > MAX_CRON_EXPR_CHARS:
                raise CronError(f"cron 表达式过长（上限 {MAX_CRON_EXPR_CHARS} 字符）")
            first = cron_next_ms(expr, schedule.tz, now)
            second = cron_next_ms(expr, schedule.tz, first)
            if second - first < MIN_EVERY_MS:
                raise CronError(f"cron 周期不能小于 {MIN_EVERY_MS // 1000} 秒")
        elif schedule.kind == "at":
            if schedule.at_ms is not None and schedule.at_ms - now > MAX_AT_HORIZON_MS:
                raise CronError("at 时间过远（上限 5 年）")
        else:
            raise CronError(f"未知的调度类型: {schedule.kind}")

    def add_job(
        self,
        *,
        name: str,
        message: str,
        schedule: CronSchedule,
        session_id: str | None = None,
        delivery: str = "none",
        notify: dict[str, str] | None = None,
        priority: str = "normal",
        delete_after_run: bool | None = None,
    ) -> CronJob:
        message = self._validate_message(message)
        now = now_ms()
        self._validate_schedule(schedule, now)
        next_run = self._initial_next(schedule, now)
        if schedule.kind == "at" and (next_run is None or next_run <= now):
            raise CronError("at 时间已经过去")
        if delivery not in ("none", "channel"):
            raise CronError("delivery 只能是 none 或 channel")
        if session_id and (len(session_id) > 160 or ".." in session_id):
            raise CronError("session_id 不合法")
        clean_notify = _clean_notify(notify)
        job = CronJob(
            id=new_job_id(),
            name=(name or message).strip()[:60],
            enabled=True,
            schedule=schedule,
            payload=CronPayload(
                message=message,
                session_id=session_id,
                delivery=delivery,  # type: ignore[arg-type]
                notify=clean_notify,
                priority=priority if priority in ("low", "normal", "urgent") else "normal",
            ),
            state=CronJobState(next_run_at_ms=next_run),
            created_at_ms=now,
            updated_at_ms=now,
            delete_after_run=(
                schedule.kind == "at" if delete_after_run is None else delete_after_run
            ),
        )
        with self._store_lock():
            jobs = self._load()
            if len(jobs) >= self.max_jobs:
                raise CronError(f"定时任务数量已达上限（{self.max_jobs}），请先删除旧任务")
            jobs.append(job)
            self._save(jobs)
        self.wake()
        logger.info(
            "新增定时任务 id=%s schedule=%s delivery=%s",
            job.id,
            schedule.describe(),
            delivery,
        )
        return job

    def update_job(
        self,
        job_id: str,
        *,
        name: str | None = None,
        message: str | None = None,
        schedule: CronSchedule | None = None,
        delivery: str | None = None,
        notify: dict[str, str] | None = None,
        priority: str | None = None,
    ) -> CronJob:
        now = now_ms()
        if message is not None:
            message = self._validate_message(message)
        if schedule is not None:
            self._validate_schedule(schedule, now)
        if delivery is not None and delivery not in ("none", "channel"):
            raise CronError("delivery 只能是 none 或 channel")
        clean_notify = _clean_notify(notify) if notify is not None else None
        with self._store_lock():
            jobs = self._load()
            job = next((item for item in jobs if item.id == job_id), None)
            if job is None:
                raise CronError(f"找不到定时任务: {job_id}")
            if name is not None:
                job.name = name.strip()[:60] or job.name
            if message is not None:
                job.payload.message = message
            if delivery is not None:
                job.payload.delivery = delivery  # type: ignore[assignment]
                if clean_notify is not None:
                    job.payload.notify = clean_notify
            if priority is not None:
                job.payload.priority = (
                    priority if priority in ("low", "normal", "urgent") else "normal"
                )
            if schedule is not None:
                next_run = self._initial_next(schedule, now)
                if schedule.kind == "at" and (next_run is None or next_run <= now):
                    raise CronError("at 时间已经过去")
                job.schedule = schedule
                job.state.next_run_at_ms = next_run
                job.enabled = next_run is not None
            job.updated_at_ms = now
            job.state.retry_count = 0
            self._save(jobs)
        self._blocked_until.pop(job_id, None)
        self.wake()
        logger.info("更新定时任务 id=%s", job_id)
        return job

    def set_tips(self, job_id: str, tips: str) -> CronJob:
        """整体替换任务的 tips。由执行者（Agent）根据本次执行经验重写，不追加。"""
        text = redact_secrets(str(tips or "")).strip()
        # 来源隔离标记由 runner 注入，tips 本身不能伪造标记逃逸隔离区
        text = text.replace("<<<CRON_TIPS", "").replace("CRON_TIPS>>>", "")
        if len(text) > TIPS_MAX_CHARS:
            raise CronError(
                f"tips 过长（{len(text)} 字符，上限 {TIPS_MAX_CHARS}）："
                "请精简为可复用的操作经验后再写入"
            )
        now = now_ms()
        with self._store_lock():
            jobs = self._load()
            job = next((item for item in jobs if item.id == job_id), None)
            if job is None:
                raise CronError(f"找不到定时任务: {job_id}")
            job.tips = text
            job.updated_at_ms = now
            self._save(jobs)
        logger.info("更新定时任务 tips id=%s chars=%d", job_id, len(text))
        return job

    def remove_job(self, job_id: str) -> bool:
        with self._store_lock():
            jobs = self._load()
            kept = [job for job in jobs if job.id != job_id]
            if len(kept) == len(jobs):
                return False
            self._save(kept)
        self._blocked_until.pop(job_id, None)
        self.wake()
        logger.info("删除定时任务 id=%s", job_id)
        return True

    def set_enabled(self, job_id: str, enabled: bool) -> CronJob:
        now = now_ms()
        with self._store_lock():
            jobs = self._load()
            job = next((item for item in jobs if item.id == job_id), None)
            if job is None:
                raise CronError(f"找不到定时任务: {job_id}")
            job.enabled = bool(enabled)
            job.updated_at_ms = now
            job.state.retry_count = 0
            if job.enabled:
                if job.schedule.kind == "at":
                    # 重新启用时按原定时刻重算：已过期的 at 任务明确拒绝，
                    # 不能留着过去的 next_run 被当成到期任务反复触发。
                    next_run = self._initial_next(job.schedule, now)
                    if next_run is None or next_run <= now:
                        raise CronError("at 时间已经过去")
                    job.state.next_run_at_ms = next_run
                elif job.state.next_run_at_ms is None:
                    job.state.next_run_at_ms = self._initial_next(job.schedule, now)
            self._save(jobs)
        self._blocked_until.pop(job_id, None)
        self.wake()
        logger.info("%s定时任务 id=%s", "启用" if enabled else "停用", job_id)
        return job

    def trigger_now(self, job_id: str) -> CronJob:
        """把下次执行时间提前到现在，由调度线程串行执行（不阻塞当前回合）。"""
        now = now_ms()
        with self._store_lock():
            jobs = self._load()
            job = next((item for item in jobs if item.id == job_id), None)
            if job is None:
                raise CronError(f"找不到定时任务: {job_id}")
            job.enabled = True
            job.state.next_run_at_ms = now
            job.state.retry_count = 0
            job.updated_at_ms = now
            self._save(jobs)
        self._blocked_until.pop(job_id, None)
        self.wake()
        return job

    async def run_job_once(self, job_id: str) -> CronRun:
        """立即执行一次（CLI 手动触发），不走调度线程。"""
        job = self.get_job(job_id)
        if job is None:
            raise CronError(f"找不到定时任务: {job_id}")
        record = await self._execute(job)
        if record.status == "skipped":
            raise CronError(record.error or "任务正在执行中")
        return record

    # -------------------------------------------------------------- scheduling
    def start_in_thread(self, *, name: str = "cron-scheduler") -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_requested = False
        self._thread = threading.Thread(
            target=self._thread_main, daemon=True, name=name
        )
        self._thread.start()
        return self._thread

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stop_requested

    def health(self) -> dict[str, Any]:
        """调度器健康：线程活着不代表还能读任务，持续读取失败要标成 degraded。"""
        with self._lock:
            degraded = self._load_failures >= LOAD_FAILURE_THRESHOLD
            return {
                "state": "degraded" if degraded else ("ok" if self.is_running() else "down"),
                "load_failures": self._load_failures,
                "last_load_error": self._last_load_error,
                "last_scan_ok": self._last_scan_ok,
            }

    def _note_load_ok(self) -> None:
        with self._lock:
            self._load_failures = 0
            self._last_load_error = ""
            self._last_scan_ok = time.time()

    def _note_load_failure(self, exc: Exception) -> None:
        with self._lock:
            self._load_failures += 1
            self._last_load_error = f"{type(exc).__name__}: {exc}"

    def running_jobs(self) -> list[str]:
        return sorted(set(self._inflight) | self._executing)

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run_forever())
        except Exception:
            logger.exception("定时任务调度线程异常退出")

    def stop(self, *, timeout: float = 5.0) -> None:
        self._stop_requested = True
        self._running = False
        self._notify_loop()
        with self._hook_lock:
            workers = [w for w in self._background_hooks.values() if w is not None]
        for worker in workers:
            worker.stop()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():
                logger.warning(
                    "定时任务调度线程停机超时（%.1fs），仍有任务未收尾", timeout
                )
        self._thread = None

    def wake(self) -> None:
        self._notify_loop()

    def register_tick_hook(
        self, hook: Callable[[], None], *, background: bool = False
    ) -> None:
        """登记调度 tick 钩子（commitments 到期检查、延迟通知刷出）。

        复用 cron 调度循环，不另起调度器。同步钩子最多占用调度线程
        ``TICK_HOOK_TIMEOUT_S``，异常只记日志不拖垮调度；带外部 HTTP/IO 的
        钩子声明 ``background=True``，由独立 worker 合并触发执行，调度
        循环只做非阻塞唤醒。
        """
        if background:
            if hook not in self._background_hooks:
                self._background_hooks[hook] = None
            if hook in self._tick_hooks:
                self._tick_hooks.remove(hook)
            return
        with self._hook_lock:
            worker = self._background_hooks.pop(hook, None)
        if worker is not None:
            worker.stop()
        if hook not in self._tick_hooks:
            self._tick_hooks.append(hook)

    def _call_tick_hook(self, hook: Callable[[], None]) -> None:
        try:
            hook()
        except Exception:  # 钩子失败不拖垮调度
            logger.exception("cron tick 钩子执行失败")
        finally:
            with self._hook_lock:
                if self._hook_threads.get(hook) is threading.current_thread():
                    self._hook_threads.pop(hook, None)

    def _run_sync_tick_hook(self, hook: Callable[[], None]) -> None:
        with self._hook_lock:
            previous = self._hook_threads.get(hook)
            if previous is not None and previous.is_alive():
                logger.warning("cron tick 钩子上次执行尚未结束，跳过本轮")
                return
            thread = threading.Thread(
                target=self._call_tick_hook,
                args=(hook,),
                name="cron-tick-hook",
                daemon=True,
            )
            self._hook_threads[hook] = thread
            thread.start()
        thread.join(timeout=TICK_HOOK_TIMEOUT_S)
        if thread.is_alive():
            logger.warning(
                "cron tick 钩子执行超过 %.2fs，已转入后台继续", TICK_HOOK_TIMEOUT_S
            )

    def _run_tick_hooks(self) -> None:
        for hook in list(self._tick_hooks):
            self._run_sync_tick_hook(hook)
        now = time.monotonic()
        if now - self._last_background_hook_at < BACKGROUND_TICK_HOOK_MIN_INTERVAL_S:
            return
        self._last_background_hook_at = now
        for hook in list(self._background_hooks):
            with self._hook_lock:
                worker = self._background_hooks.get(hook)
                if worker is None or not worker.alive:
                    worker = _TickHookWorker(hook, "cron-tick-worker")
                    self._background_hooks[hook] = worker
            worker.trigger()

    def _notify_loop(self) -> None:
        loop = self._loop
        event = self._wake
        if loop is None or event is None:
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # 事件循环已关闭
            pass

    async def _run_forever(self) -> None:
        if self._stop_requested:
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._running = True
        try:
            self._resume_jobs()
        except CronStoreError as exc:
            self._note_load_failure(exc)
            logger.exception("定时任务文件读取失败，调度器未启动")
            self._running = False
            return
        logger.info("定时任务调度器已启动")
        try:
            while self._running and not self._stop_requested:
                try:
                    delay = self._next_delay_s()
                except CronStoreError as exc:
                    self._note_load_failure(exc)
                    logger.exception("定时任务文件读取失败，稍后重试")
                    delay = self.max_delay_s
                else:
                    self._note_load_ok()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
                else:
                    self._wake.clear()
                if not self._running or self._stop_requested:
                    break
                try:
                    await self._tick()
                except Exception:
                    logger.exception("定时任务执行异常")
        finally:
            pending = [
                task
                for task in [*self._inflight.values(), *self._abandoned.values()]
                if not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending, return_exceptions=True),
                        timeout=SHUTDOWN_CANCEL_S,
                    )
                except TimeoutError:
                    logger.warning(
                        "停机时仍有 %d 个定时任务未收尾",
                        sum(1 for task in pending if not task.done()),
                    )
                except asyncio.CancelledError:
                    pass
            logger.info("定时任务调度器已停止")
            self._loop = None
            self._wake = None

    def _resume_jobs(self) -> None:
        now = now_ms()
        # 跨进程 claim 退避是进程内策略：重启后按持久化的 next_run/retry_count 恢复，
        # 不保留旧进程里的 blocked 状态。
        self._blocked_until.clear()
        self._prune_runs()
        with self._store_lock():
            jobs = self._load()
            changed = False
            for job in jobs:
                if job.enabled and job.state.next_run_at_ms is not None:
                    changed |= self._apply_misfire(job, now)
                    continue
                if not job.enabled or job.state.next_run_at_ms is not None:
                    continue
                try:
                    job.state.next_run_at_ms = self._initial_next(job.schedule, now)
                except CronError as exc:
                    job.state.last_error = str(exc)
                    job.enabled = False
                if job.schedule.kind == "at" and job.state.next_run_at_ms is None:
                    job.enabled = False
                changed = True
            if changed:
                self._save(jobs)

    def _apply_misfire(self, job: CronJob, now: int) -> bool:
        """启动时处理停机期间错过的触发：在宽限期内补跑一次，否则跳到下一个周期。"""
        due = job.state.next_run_at_ms
        if due is None or due >= now:
            return False
        overdue_s = (now - due) / 1000
        if self.misfire_policy == "run_once" and overdue_s <= self.misfire_grace_s:
            logger.info("定时任务错过触发，将补跑一次 id=%s 逾期=%ds", job.id, int(overdue_s))
            return False
        try:
            job.state.next_run_at_ms = (
                None if job.schedule.kind == "at" else self._initial_next(job.schedule, now)
            )
        except CronError as exc:
            job.state.next_run_at_ms = None
            job.state.last_error = str(exc)
        if job.state.next_run_at_ms is None:
            job.enabled = False
        job.state.retry_count = 0
        job.state.last_run_at_ms = now
        job.state.last_status = "skipped"
        job.state.last_error = f"停机期间错过触发（逾期 {int(overdue_s)}s），已按 {self.misfire_policy} 策略跳过"
        record = CronRun(
            run_id=new_run_id(),
            started_at_ms=now,
            finished_at_ms=now,
            status="skipped",
            error=job.state.last_error,
        )
        _record_history(job.state.history, record)
        del job.state.history[max(self.max_history, self.alert_after_failures) :]
        logger.warning("定时任务错过触发已跳过 id=%s 逾期=%ds", job.id, int(overdue_s))
        return True

    def _next_delay_s(self) -> float:
        now = now_ms()
        with self._lock:
            jobs = self._load()
        now_s = time.time()
        idle_floor = max(0.05, min(self.max_delay_s, SCHEDULER_MIN_IDLE_S))
        if len(self._inflight) >= self.max_concurrent:
            # 满载：等槽位释放（_job_done 会 wake）或秒级退避，不能 20Hz 空转
            return idle_floor
        upcoming = [
            job.state.next_run_at_ms
            for job in jobs
            if job.enabled
            and job.state.next_run_at_ms is not None
            and job.id not in self._inflight
            and self._blocked_until.get(job.id, 0.0) <= now_s
        ]
        if not upcoming:
            waits = [until - now_s for until in self._blocked_until.values() if until > now_s]
            if waits:
                return max(0.05, min(self.max_delay_s, min(waits)))
            return self.max_delay_s
        remaining = min(upcoming) - now
        if remaining <= 0:
            # 有可执行到期任务：执行后若仍满载，下一轮按秒级退避
            return idle_floor
        return max(0.05, min(self.max_delay_s, remaining / 1000))

    async def _tick(self) -> None:
        """把到点的任务各自放进后台任务并发执行（不再串行 await，长任务不阻塞其它任务）。

        执行期间不清空 ``next_run_at_ms``：进程在执行中崩溃时，重启后按补跑策略处理
        （宽限期内补跑一次），而不是像旧实现那样静默丢失这次执行。
        """
        now = now_ms()
        with self._lock:
            due = [
                job
                for job in self._load()
                if job.enabled
                and job.state.next_run_at_ms is not None
                and job.state.next_run_at_ms <= now
                and job.id not in self._inflight
                and self._blocked_until.get(job.id, 0.0) <= time.time()
            ]
        self._run_tick_hooks()
        if due and len(self._inflight) >= self.max_concurrent:
            if not self._full_logged:
                logger.info("定时任务并发已满，稍后执行")
                self._full_logged = True
        else:
            if not due:
                self._full_logged = False
        for job in sorted(due, key=lambda item: item.state.next_run_at_ms or 0):
            if len(self._inflight) >= self.max_concurrent:
                break
            task = asyncio.create_task(self._execute(job), name=f"cron-{job.id}")
            self._inflight[job.id] = task
            task.add_done_callback(lambda _t, job_id=job.id: self._job_done(job_id))

    def _job_done(self, job_id: str) -> None:
        self._inflight.pop(job_id, None)
        self._full_logged = False
        wake = self._wake
        if wake is not None:
            wake.set()

    def _claim_job(self, job_id: str) -> int | None:
        """per-job 跨进程执行 claim（flock/msvcrt 非阻塞）：拿到返回 fd，被占返回 None。

        超时取消后 claim 仍持有到执行真正结束（runner 等线程收尾），
        同 job 不会与上一轮未收尾的副作用重叠；进程崩溃时锁自动释放。
        """
        if not _JOB_ID.match(job_id):
            raise CronError(f"job id 不合法: {job_id!r}")
        claim_dir = self.store_dir / ".claims"
        claim_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(claim_dir / f"{job_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return None
        return fd

    @staticmethod
    def _release_claim(fd: int) -> None:
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                import msvcrt

                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)

    def _track_abandoned(self, job_id: str, task: asyncio.Future[Any]) -> None:
        """登记超时取消后仍在收尾的旧执行：槽位/claim 已释放，同 job 暂不重入。"""
        self._abandoned[job_id] = task
        self._blocked_until[job_id] = time.time() + CLAIM_RETRY_S

        def done(fut: asyncio.Future[Any]) -> None:
            try:
                if not fut.cancelled():
                    exc = fut.exception()
                    if exc is not None:
                        logger.warning(
                            "超时取消的定时任务收尾异常 id=%s error=%s",
                            job_id,
                            redact_secrets(f"{type(exc).__name__}: {exc}")[:300],
                        )
            except BaseException:  # noqa: BLE001 - 回调不能抛出
                pass
            if self._abandoned.get(job_id) is fut:
                self._abandoned.pop(job_id, None)
                self._blocked_until.pop(job_id, None)
                wake = self._wake
                if wake is not None:
                    wake.set()

        task.add_done_callback(done)

    async def _execute(self, job: CronJob) -> CronRun:
        prior = self._abandoned.get(job.id)
        if prior is not None and not prior.done():
            self._blocked_until[job.id] = time.time() + CLAIM_RETRY_S
            logger.info("定时任务上一轮超时执行仍在收尾，稍后重试 id=%s", job.id)
            now = now_ms()
            return CronRun(
                run_id=new_run_id(), started_at_ms=now, finished_at_ms=now,
                status="skipped", error="上一轮超时任务仍在收尾，未重复触发",
            )
        claim = self._claim_job(job.id)
        if claim is None:
            self._blocked_until[job.id] = time.time() + CLAIM_RETRY_S
            logger.info("定时任务已在执行（本进程或其它进程），跳过 id=%s", job.id)
            now = now_ms()
            return CronRun(
                run_id=new_run_id(), started_at_ms=now, finished_at_ms=now,
                status="skipped", error="任务正在执行中，未重复触发",
            )
        self._blocked_until.pop(job.id, None)
        self._executing.add(job.id)
        try:
            return await self._execute_claimed(job)
        finally:
            self._executing.discard(job.id)
            self._release_claim(claim)

    async def _execute_claimed(self, job: CronJob) -> CronRun:
        if self.on_job is None:
            raise CronError("没有配置任务执行器")
        started = now_ms()
        status = "ok"
        error = ""
        response: str = ""
        delivery_error = ""
        job_task: asyncio.Future[Any] | None = None
        try:
            if self.job_timeout_s > 0:
                job_task = asyncio.ensure_future(self.on_job(job))
                try:
                    # shield：超时由这里显式 cancel 并登记收尾，不让 wait_for 无限
                    # 等待 runner 的线程收尾而占住并发槽/claim。
                    raw = await asyncio.wait_for(
                        asyncio.shield(job_task), timeout=self.job_timeout_s
                    )
                except TimeoutError:
                    job_task.cancel()
                    self._track_abandoned(job.id, job_task)
                    status = "error"
                    error = f"执行超时（超过 {int(self.job_timeout_s)}s），已取消"
                    logger.warning("定时任务超时 id=%s", job.id)
                else:
                    response = str(raw or "")
                    delivery_error = str(getattr(raw, "delivery_error", "") or "")
            else:
                raw = await self.on_job(job)
                response = str(raw or "")
                delivery_error = str(getattr(raw, "delivery_error", "") or "")
        except asyncio.CancelledError:
            if job_task is not None and not job_task.done():
                job_task.cancel()
                self._track_abandoned(job.id, job_task)
            raise
        except Exception as exc:
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            logger.warning("定时任务失败 id=%s", job.id, exc_info=True)
        finished = now_ms()
        record = CronRun(
            run_id=new_run_id(),
            started_at_ms=started,
            finished_at_ms=finished,
            status=status,
            error=error,
            response=response,
        )
        failures = 0
        with self._store_lock():
            jobs = self._load()
            fresh = next((item for item in jobs if item.id == job.id), None)
            if fresh is not None:
                # 写回合并：执行期间的改动（tips/改期/触发/另一进程的运行记录）
                # 以磁盘上的 fresh 为准，本次只合并自己的运行结果，不整表覆盖。
                superseded = (fresh.state.last_run_at_ms or 0) > started
                rescheduled = (
                    fresh.updated_at_ms >= started
                    and fresh.state.next_run_at_ms is not None
                    and fresh.state.next_run_at_ms <= finished
                    and fresh.state.next_run_at_ms != job.state.next_run_at_ms
                )
                if not superseded:
                    fresh.state.last_run_at_ms = started
                    fresh.state.last_status = status
                    fresh.state.last_error = error
                    fresh.state.last_delivery_error = delivery_error
                if all(item.run_id != record.run_id for item in fresh.state.history):
                    _record_history(fresh.state.history, record)
                del fresh.state.history[max(self.max_history, self.alert_after_failures) :]
                retry = (
                    status == "error"
                    and int(getattr(fresh.state, "retry_count", 0) or 0) < self.max_retries
                )
                if status == "ok":
                    fresh.state.retry_count = 0
                if superseded or rescheduled:
                    fresh.state.retry_count = 0
                    # 下次时间已被更新的决定接管，不回退
                elif retry:
                    # 失败重试：退避后再跑一次，不等下一个周期（计数持久化，重启不忘）
                    fresh.state.retry_count = int(fresh.state.retry_count or 0) + 1
                    fresh.state.next_run_at_ms = finished + int(self.retry_backoff_s * 1000)
                    logger.info(
                        "定时任务将重试 id=%s 第 %d/%d 次 %ds 后",
                        job.id, fresh.state.retry_count, self.max_retries,
                        int(self.retry_backoff_s),
                    )
                elif fresh.delete_after_run:
                    jobs.remove(fresh)
                    fresh = None
                else:
                    fresh.state.retry_count = 0
                    try:
                        next_run = self._next_after_run(fresh.schedule, finished)
                    except CronError as exc:
                        # 例如 croniter 被卸载：保留任务但停用，避免每轮空转
                        next_run = None
                        fresh.state.last_error = str(exc)
                    fresh.state.next_run_at_ms = next_run
                    if next_run is None:
                        fresh.enabled = False
                if fresh is not None:
                    fresh.updated_at_ms = max(fresh.updated_at_ms, finished)
                    for item in fresh.state.history:
                        if item.status != "error":
                            break
                        failures += 1
                self._save(jobs)
        self._write_run(job, record)
        n = self.alert_after_failures
        if status == "error" and n > 0 and failures >= n and failures % n == 0 and self.on_failure:
            try:
                await asyncio.to_thread(self.on_failure, job, failures, error)
            except Exception:
                logger.exception("定时任务失败告警发送失败 id=%s", job.id)
        logger.info(
            "定时任务完成 id=%s status=%s 耗时=%dms", job.id, status, finished - started
        )
        return record

    # ------------------------------------------------------------- time helpers
    def _initial_next(self, schedule: CronSchedule, now: int) -> int | None:
        if schedule.kind == "at":
            return schedule.at_ms
        if schedule.kind == "every":
            if not schedule.every_ms or schedule.every_ms <= 0:
                raise CronError("every_seconds 必须大于 0")
            return now + schedule.every_ms
        if schedule.kind == "cron":
            if not schedule.expr:
                raise CronError("cron 表达式不能为空")
            return cron_next_ms(schedule.expr, schedule.tz, now)
        raise CronError(f"未知的调度类型: {schedule.kind}")

    def _next_after_run(self, schedule: CronSchedule, now: int) -> int | None:
        if schedule.kind == "at":
            return None
        return self._initial_next(schedule, now)


__all__ = [
    "MAX_JOBS",
    "MAX_MESSAGE_CHARS",
    "MIN_EVERY_MS",
    "CronCallback",
    "CronError",
    "CronService",
    "CronStoreError",
    "cron_next_ms",
    "get_service",
    "resolve_timezone",
    "set_service",
]
