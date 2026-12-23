"""E 线通知门控 + commitments：NO_REPLY/去重/免打扰/优先级/到期提醒。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "channels"))


def _gate(tmp_path, **overrides):
    from markbot.cron.notify import NotifyGate, NotifySettings

    settings = NotifySettings(**overrides)
    return NotifyGate(tmp_path / "notify.db", settings)


def _at(hour: int, minute: int = 0) -> float:
    now = datetime.now().astimezone().replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    return now.timestamp()


# ------------------------------------------------------------------ 门控判定
def test_no_reply_suppressed(tmp_path):
    from markbot.cron.notify import is_no_reply

    assert is_no_reply("NO_REPLY")
    assert is_no_reply("  no_reply ")
    assert is_no_reply("")
    assert not is_no_reply("NO_REPLY, but actually: 3 new mails")
    gate = _gate(tmp_path)
    decision = gate.admit(chat_id="c1", text="NO_REPLY")
    assert decision.action == "suppress" and decision.reason == "no_reply"


def test_fingerprint_dedupe_window(tmp_path):
    gate = _gate(tmp_path, dedupe_window_s=3600)
    now = time.time()
    first = gate.admit(chat_id="c1", text="日报：一切正常", now=now)
    assert first.action == "deliver"
    second = gate.admit(chat_id="c1", text="日报：一切正常", now=now + 60)
    assert second.action == "suppress" and second.reason == "duplicate"
    # 不同聊天 / 不同内容不受影响
    assert gate.admit(chat_id="c2", text="日报：一切正常", now=now + 60).action == "deliver"
    assert gate.admit(chat_id="c1", text="日报：有异常", now=now + 60).action == "deliver"
    # 窗口外可再发
    assert gate.admit(chat_id="c1", text="日报：一切正常", now=now + 3601).action == "deliver"
    # 投递失败 release 后可重试
    failed = gate.admit(chat_id="c1", text="失败重试", now=now)
    gate.release(failed)
    assert gate.admit(chat_id="c1", text="失败重试", now=now + 1).action == "deliver"


def test_quiet_hours_defer_and_urgent_penetrates(tmp_path):
    gate = _gate(tmp_path, quiet_start="23:00", quiet_end="07:00")
    night = _at(23, 30)
    decision = gate.admit(chat_id="c1", text="夜间消息", now=night)
    assert decision.action == "defer" and decision.reason == "quiet_hours"
    until = datetime.fromtimestamp(decision.until).astimezone()
    assert (until.hour, until.minute) == (7, 0)
    assert decision.until > night
    # urgent 穿透
    urgent = gate.admit(chat_id="c1", text="紧急", priority="urgent", now=night)
    assert urgent.action == "deliver"
    # 白天不延迟
    day = gate.admit(chat_id="c1", text="白天消息", now=_at(12))
    assert day.action == "deliver"
    # 延迟期间同内容重复触发被去重
    again = gate.admit(chat_id="c1", text="夜间消息", now=night + 60)
    assert again.action == "suppress" and again.reason == "duplicate"


def test_delayed_queue_flush(tmp_path):
    gate = _gate(tmp_path, quiet_start="23:00", quiet_end="07:00")
    decision = gate.admit(chat_id="c1", text="延迟消息", now=_at(23, 30))
    gate.enqueue_delayed(
        url="http://127.0.0.1:9/notify", chat_id="c1",
        text="延迟消息", until=decision.until,
    )
    assert gate.due_delayed(_at(23, 45)) == []
    sent = []
    flushed = gate.flush_delayed(
        lambda item: sent.append(item["text"]) or True,
        now=decision.until + 1,
    )
    assert flushed == 1 and sent == ["延迟消息"]
    assert gate.due_delayed(decision.until + 2) == []


def test_notify_settings_from_config_getattr():
    from markbot.cron.notify import NotifySettings

    cfg = SimpleNamespace(
        notify=SimpleNamespace(
            enabled=True, quiet_start="22:00", quiet_end="08:00",
            dedupe_window_s=600, timezone="Asia/Shanghai",
        )
    )
    settings = NotifySettings.from_config(cfg)
    assert settings.quiet_start == "22:00" and settings.dedupe_window_s == 600
    # config 层未声明 [notify] 时走默认值；raw dict 也能读
    assert NotifySettings.from_config(SimpleNamespace()).dedupe_window_s == 3600
    raw = SimpleNamespace(raw={"notify": {"quiet_start": "23:00", "quiet_end": "07:00"}})
    assert NotifySettings.from_config(raw).quiet_end == "07:00"


# ------------------------------------------------------------------ cron 投递
def _job(text_notify=None, priority="normal"):
    from markbot.cron.types import CronJob, CronPayload, CronSchedule

    return CronJob(
        id="job1", name="日报", enabled=True,
        schedule=CronSchedule(kind="every", every_ms=3600_000),
        payload=CronPayload(
            message="m", delivery="channel",
            notify=text_notify or {"url": "http://127.0.0.1:9/notify", "chat_id": "c1"},
            priority=priority,
        ),
    )


def test_cron_deliver_no_reply_and_dedupe(tmp_path, monkeypatch):
    from markbot.cron import runner

    gate = _gate(tmp_path)
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    monkeypatch.setattr(
        runner.urllib.request, "urlopen",
        lambda req, timeout=0: calls.append(req) or FakeResponse(),
    )
    job = _job()
    assert runner._deliver(job, "NO_REPLY", gate=gate) is True
    assert calls == []
    assert runner._deliver(job, "日报内容", gate=gate) is True
    assert len(calls) == 1
    # 窗口内相同内容只发一次，且抑制不算失败
    assert runner._deliver(job, "日报内容", gate=gate) is True
    assert len(calls) == 1


def test_cron_payload_priority_roundtrip():
    from markbot.cron.types import CronPayload

    payload = CronPayload(message="m", priority="urgent")
    assert CronPayload.from_dict(payload.to_dict()).priority == "urgent"
    assert CronPayload.from_dict({"priority": "bogus"}).priority == "normal"
    assert CronPayload.from_dict({}).priority == "normal"


# ------------------------------------------------------------------ 渠道 outbox
def test_channel_outbox_gate(tmp_path):
    from _shared import ChannelStore

    store = ChannelStore(tmp_path / "channel.db")
    # NO_REPLY 不入队
    assert store.outbox_add("c1", "NO_REPLY", proactive=True) == 0
    assert store.outbox_add("c1", "NO_REPLY") == 0
    # 主动消息去重
    first = store.outbox_add("c1", "主动通知", proactive=True)
    assert first > 0
    assert store.outbox_add("c1", "主动通知", proactive=True) == 0
    # 普通回复不受去重影响
    assert store.outbox_add("c1", "主动通知") > 0
    # 免打扰延迟：pending + next_at=时段结束；urgent 穿透
    night = _at(23, 30)
    deferred = store.outbox_add(
        "c1", "夜间主动", proactive=True,
        quiet_start="23:00", quiet_end="07:00", now=night,
    )
    item = store.outbox_get(deferred)
    assert item["state"] == "pending"
    due_ids = [row["id"] for row in store.outbox_due()]
    assert deferred not in due_ids
    urgent = store.outbox_add(
        "c1", "夜间紧急", proactive=True, priority="urgent",
        quiet_start="23:00", quiet_end="07:00", now=night,
    )
    assert store.outbox_get(urgent)["state"] == "sending"


# ------------------------------------------------------------------ commitments
def test_commitment_store_crud(tmp_path):
    from markbot.cron.commitments import CommitmentStore, parse_due

    store = CommitmentStore.for_home(tmp_path)
    due = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
    item = store.add("给客户回邮件", parse_due(due), source="sess-1", priority="urgent")
    assert item["status"] == "open" and item["priority"] == "urgent"
    assert [i["id"] for i in store.list()] == [item["id"]]
    assert store.set_status(item["id"], "done")["status"] == "done"
    assert store.list() == []
    assert store.set_status("nope", "done") is None
    with pytest.raises(ValueError):
        parse_due("not-a-time")


def test_commitment_due_check_via_gate(tmp_path):
    from markbot.cron.commitments import CommitmentStore, check_due_commitments

    store = CommitmentStore.for_home(tmp_path)
    past = time.time() - 60
    store.add(
        "交报告", past, source="sess-1",
        notify={"url": "http://127.0.0.1:9/notify", "chat_id": "c1"},
    )
    store.add("无渠道条目", past)
    store.add("未来条目", time.time() + 3600)
    sent = []
    reminded = check_due_commitments(
        store, lambda item, text: sent.append((item["title"], text)) or True
    )
    assert reminded == 2
    assert [title for title, _ in sent] == ["交报告"]
    assert "承诺到期" in sent[0][1]
    # 已提醒的不重复
    assert check_due_commitments(store, lambda i, t: True) == 0
    # 投递失败不标记，下个 tick 重试
    store.add(
        "会失败", past,
        notify={"url": "http://127.0.0.1:9/notify", "chat_id": "c1"},
    )
    assert check_due_commitments(store, lambda i, t: False) == 0
    assert check_due_commitments(store, lambda i, t: True) == 1


def test_commitments_tool_capability_and_actions(tmp_path):
    from markbot.cron.commitments import (
        CommitmentsIn,
        CommitmentStore,
        build_commitments_tool,
    )

    store = CommitmentStore.for_home(tmp_path)
    tool = build_commitments_tool(lambda: store)
    assert tool.capabilities == frozenset({"ui"}), "无 capability 声明会被策略拒绝"
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            id="sess-1",
            metadata={"notify": {"url": "http://127.0.0.1:9/notify", "chat_id": "c1"}},
        )
    )
    due = (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    result = asyncio.run(
        tool.handler(ctx, CommitmentsIn(action="add", title="订机票", due=due))
    )
    assert not result.is_error and "订机票" in result.content
    listed = asyncio.run(tool.handler(ctx, CommitmentsIn(action="list")))
    assert "订机票" in listed.content
    item_id = store.list()[0]["id"]
    assert store.list()[0]["notify"]["chat_id"] == "c1"
    done = asyncio.run(
        tool.handler(ctx, CommitmentsIn(action="complete", item_id=item_id))
    )
    assert not done.is_error
    assert store.list() == []


def test_cron_tick_hook_reused_for_commitments(tmp_path):
    """到期检查挂 cron tick，不另起调度器。"""
    from markbot.cron.commitments import CommitmentStore, check_due_commitments
    from markbot.cron.service import CronService

    service = CronService(tmp_path / "cron" / "jobs.json")
    store = CommitmentStore.for_home(tmp_path)
    store.add("到期事项", time.time() - 10)
    calls = []
    service.register_tick_hook(
        lambda: calls.append(check_due_commitments(store, lambda i, t: True))
    )
    asyncio.run(service._tick())
    assert calls == [1]


def test_rate_limit_and_urgent_bypass_switch(tmp_path):
    gate = _gate(tmp_path, max_per_hour=2, dedupe_window_s=0)
    now = time.time()
    assert gate.admit(chat_id="c1", text="a", now=now).action == "deliver"
    assert gate.admit(chat_id="c1", text="b", now=now).action == "deliver"
    limited = gate.admit(chat_id="c1", text="c", now=now)
    assert limited.action == "suppress" and limited.reason == "rate_limited"
    assert gate.admit(chat_id="c1", text="d", priority="urgent", now=now).action == "deliver"

    strict = _gate(
        tmp_path / "sub", quiet_start="23:00", quiet_end="07:00",
        urgent_bypasses_quiet_hours=False,
    )
    decision = strict.admit(chat_id="c1", text="紧急但不穿透", priority="urgent", now=_at(23, 30))
    assert decision.action == "defer"


def test_commitment_lead_and_max_reminders(tmp_path):
    from markbot.cron.commitments import CommitmentStore, check_due_commitments

    store = CommitmentStore.for_home(tmp_path)
    now = time.time()
    store.add("提前提醒", now + 1800)  # 30 分钟后到期，lead 60 分钟应提醒
    sent = []
    reminded = check_due_commitments(
        store, lambda i, t: sent.append(t) or True,
        now=now, lead_minutes=60, max_reminders=3,
    )
    assert reminded == 1
    # 逾期后每小时重复，直到上限
    assert check_due_commitments(
        store, lambda i, t: True, now=now + 3600, lead_minutes=60, max_reminders=3
    ) == 1
    assert check_due_commitments(
        store, lambda i, t: True, now=now + 7200, lead_minutes=60, max_reminders=3
    ) == 1
    assert check_due_commitments(
        store, lambda i, t: True, now=now + 10800, lead_minutes=60, max_reminders=3
    ) == 0


# ------------------------------------------------- P1-2/P1-3 投递解耦与延迟队列
def test_cron_delivery_failure_does_not_rerun_and_queues_retry(tmp_path, monkeypatch):
    from markbot.cron import runner
    from markbot.cron.service import CronService
    from markbot.cron.types import CronSchedule

    run_calls: list[str] = []

    class FakeKernel:
        home = tmp_path

        async def run(self, request, **kwargs):
            run_calls.append(request)
            return SimpleNamespace(error="", text="结果正文")

    monkeypatch.setattr(runner, "_deliver", lambda *a, **k: False)
    service = CronService(
        tmp_path / "cron" / "jobs.json",
        on_job=runner.build_job_runner(FakeKernel(), run_lock=threading.Lock()),
        max_retries=1,
    )
    job = service.add_job(
        name="x", message="m",
        schedule=CronSchedule(kind="every", every_ms=3_600_000),
        delivery="channel",
        notify={"url": "http://127.0.0.1:9/notify", "chat_id": "c1"},
    )
    record = asyncio.run(service.run_job_once(job.id))
    # 投递失败不重跑任务，状态仍为 ok，记录 last_delivery_error
    assert record.status == "ok" and record.response == "结果正文"
    assert len(run_calls) == 1
    updated = service.get_job(job.id)
    assert updated is not None
    assert updated.state.last_status == "ok"
    assert "投递" in updated.state.last_delivery_error
    # 消息进入补投队列；补投成功不再执行 on_job
    gate = _gate(tmp_path)
    later = time.time() + 120
    due = gate.due_delayed(later)
    assert [item["text"] for item in due] == ["结果正文"]
    assert gate.flush_delayed(lambda item: True, now=later) == 1
    assert len(run_calls) == 1
    assert service.get_job(job.id).state.next_run_at_ms > now_ms_value()


def now_ms_value() -> int:
    import time as _time

    return int(_time.time() * 1000)


def test_cron_unbound_channel_is_archived_success(tmp_path, caplog):
    from markbot.cron import runner
    from markbot.cron.service import CronService
    from markbot.cron.types import CronSchedule

    class FakeKernel:
        home = tmp_path

        async def run(self, request, **kwargs):
            return SimpleNamespace(error="", text="结果")

    service = CronService(
        tmp_path / "cron" / "jobs.json",
        on_job=runner.build_job_runner(FakeKernel(), run_lock=threading.Lock()),
        max_retries=1,
    )
    job = service.add_job(
        name="无渠道", message="m",
        schedule=CronSchedule(kind="every", every_ms=3_600_000),
        delivery="channel",
    )
    record = asyncio.run(service.run_job_once(job.id))
    updated = service.get_job(job.id)
    assert record.status == "ok"
    assert updated is not None and updated.state.last_status == "ok"
    assert updated.state.last_delivery_error == ""
    assert _gate(tmp_path).due_delayed(time.time() + 120) == []

    unbound = SimpleNamespace(
        id=f"unbound-{time.time_ns()}",
        payload=SimpleNamespace(notify={}),
    )
    with caplog.at_level(logging.WARNING, logger="markbot.cron"):
        assert runner._deliver(unbound, "结果") is True
        assert runner._deliver(unbound, "结果") is True
    warnings = [
        r for r in caplog.records
        if "未绑定渠道回调" in r.getMessage() and unbound.id in r.getMessage()
    ]
    assert len(warnings) == 1


def test_cron_deliver_uses_short_timeout(monkeypatch):
    from markbot.cron import runner

    seen: dict[str, float] = {}

    def fail_urlopen(request, timeout=0):
        seen["timeout"] = timeout
        raise OSError("down")

    monkeypatch.setattr(runner.urllib.request, "urlopen", fail_urlopen)
    job = _job({"url": "http://127.0.0.1:9/notify", "chat_id": "c1"})
    assert runner._deliver(job, "结果", pre_admitted=True) is False
    assert seen["timeout"] == runner.DELIVERY_TIMEOUT_S
    assert seen["timeout"] <= 15


def test_delayed_queue_backoff_and_dead_letter(tmp_path):
    from markbot.cron.notify import MAX_DELAYED_ATTEMPTS

    gate = _gate(tmp_path)
    now = time.time()
    item_id = gate.enqueue_delayed(
        url="http://127.0.0.1:9/notify", chat_id="c1", text="消息", until=now - 1,
    )
    assert [item["id"] for item in gate.due_delayed(now)] == [item_id]
    assert gate.flush_delayed(lambda item: False, now=now) == 0
    # 失败后按退避推迟，不会立刻再被刷出
    assert gate.due_delayed(now) == []
    retried = gate.due_delayed(now + 10_000)
    assert len(retried) == 1 and retried[0]["attempts"] == 1
    moment = now
    for _ in range(MAX_DELAYED_ATTEMPTS - 1):
        moment += 10_000
        assert gate.flush_delayed(lambda item: False, now=moment) == 0
    # 达到最大重试后进入死信，不再占用队列
    assert gate.due_delayed(moment + 10_000_000) == []
    conn = sqlite3.connect(gate.store_path)
    try:
        state, attempts, last_error = conn.execute(
            "SELECT state, attempts, last_error FROM notify_delayed WHERE id = ?",
            (item_id,),
        ).fetchone()
    finally:
        conn.close()
    assert state == "dead" and attempts == MAX_DELAYED_ATTEMPTS
    assert last_error


def test_flush_delayed_isolates_per_item_failure(tmp_path):
    gate = _gate(tmp_path)
    now = 10_000.0
    gate.enqueue_delayed(
        url="http://127.0.0.1:9/notify", chat_id="c1", text="坏", until=now - 1,
    )
    gate.enqueue_delayed(
        url="http://127.0.0.1:9/notify", chat_id="c1", text="好", until=now - 1,
    )
    calls: list[str] = []

    def deliver(item):
        calls.append(item["text"])
        if item["text"] == "坏":
            raise RuntimeError("boom")
        return True

    assert gate.flush_delayed(deliver, now=now) == 1
    assert calls == ["坏", "好"]
    later = gate.due_delayed(now + 1000)
    assert [item["text"] for item in later] == ["坏"]


def test_cron_background_tick_hook_is_nonblocking_and_isolated(tmp_path):
    from markbot.cron.service import CronService

    service = CronService(tmp_path / "cron" / "jobs.json")
    release = threading.Event()
    started = threading.Event()
    calls: list[str] = []

    def slow_hook():
        calls.append("slow")
        started.set()
        release.wait(2)

    def broken_hook():
        raise RuntimeError("hook boom")

    service.register_tick_hook(slow_hook, background=True)
    service.register_tick_hook(broken_hook, background=True)
    try:
        begin = time.monotonic()
        asyncio.run(service._tick())
        elapsed = time.monotonic() - begin
        assert elapsed < 0.25
        assert started.wait(1.0)
        # 慢钩子仍在后台运行时，下一次 tick 仍立即返回
        begin = time.monotonic()
        asyncio.run(service._tick())
        assert time.monotonic() - begin < 0.25
    finally:
        release.set()
        service.stop()
    assert calls and calls[0] == "slow"


def test_cron_sync_tick_hook_has_timeout_guard_and_isolation(tmp_path):
    from markbot.cron.service import TICK_HOOK_TIMEOUT_S, CronService

    service = CronService(tmp_path / "cron" / "jobs.json")
    release = threading.Event()
    calls: list[str] = []

    def slow_hook():
        release.wait(3)

    def broken_hook():
        raise RuntimeError("boom")

    service.register_tick_hook(slow_hook)
    begin = time.monotonic()
    asyncio.run(service._tick())
    elapsed = time.monotonic() - begin
    release.set()
    assert elapsed < TICK_HOOK_TIMEOUT_S + 0.5

    # 异常钩子不影响后面的钩子与后续 tick
    service.register_tick_hook(broken_hook)
    service.register_tick_hook(lambda: calls.append("ok"))
    asyncio.run(service._tick())
    assert calls == ["ok"]
    service.stop()

# ------------------------------------------------- P2-4 concurrency/bool/fail-closed
def test_notify_settings_from_config_strict_string_booleans():
    from markbot.cron.notify import NotifySettings

    disabled = NotifySettings.from_config({
        "notify": {
            "enabled": "false",
            "urgent_bypasses_quiet_hours": "0",
            "quiet_hours_enabled": "no",
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "07:00",
            "max_per_hour": "2",
            "dedupe_window_s": "600",
        }
    })
    assert disabled.enabled is False
    assert disabled.urgent_bypasses_quiet_hours is False
    assert disabled.quiet_start == "" and disabled.quiet_end == ""
    assert disabled.max_per_hour == 2 and disabled.dedupe_window_s == 600

    enabled = NotifySettings.from_config({
        "notify": {
            "enabled": "true",
            "urgent_bypasses_quiet_hours": "yes",
            "quiet_hours_enabled": "on",
            "quiet_hours_start": "22:30",
            "quiet_hours_end": "06:15",
        }
    })
    assert enabled.enabled is True and enabled.urgent_bypasses_quiet_hours is True
    assert enabled.quiet_start == "22:30" and enabled.quiet_end == "06:15"


def test_notify_gate_concurrent_admit_atomic(tmp_path):
    from markbot.cron.notify import NotifyGate, NotifySettings

    db = tmp_path / "notify.db"
    settings = NotifySettings(dedupe_window_s=3600.0)
    gates = [NotifyGate(db, settings) for _ in range(8)]
    now = time.time()
    barrier = threading.Barrier(len(gates))
    actions: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(gate):
        try:
            barrier.wait(5)
            decision = gate.admit(chat_id="c1", text="same notice", now=now)
            with lock:
                actions.append(decision.action)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(gate,)) for gate in gates]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert actions.count("deliver") == 1
    assert actions.count("suppress") == len(gates) - 1


def test_notify_gate_failure_is_fail_closed(tmp_path, monkeypatch):
    from markbot.cron import runner
    from markbot.cron.notify import NotifyGate, gate_for_kernel
    from markbot.server.tasks import TaskManager

    calls = []
    monkeypatch.setattr(
        runner.urllib.request, "urlopen",
        lambda *a, **k: calls.append("runner") or None,
    )
    job = SimpleNamespace(
        id="job-fc", payload=SimpleNamespace(notify={
            "url": "http://127.0.0.1:9/notify", "chat_id": "c1",
        }),
    )
    assert runner._deliver(job, "result", gate=None) is False
    assert calls == []

    def broken_for_home(*a, **k):
        raise RuntimeError("gate db down")

    monkeypatch.setattr(NotifyGate, "for_home", broken_for_home)
    kernel = SimpleNamespace(home=tmp_path, config=None)
    assert gate_for_kernel(kernel) is None

    notify_calls = []
    monkeypatch.setattr(
        "markbot.server.tasks.urllib.request.urlopen",
        lambda *a, **k: notify_calls.append("task"),
    )
    manager = TaskManager(tmp_path / "home", lambda *a: None)
    assert manager._post_notify(
        {"url": "http://127.0.0.1:9/notify", "chat_id": "c1"}, "result"
    ) is False
    assert notify_calls == []
