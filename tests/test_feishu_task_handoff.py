"""飞书异步任务：``task_wait_s`` 到期后交接给 tail，而不是切断正在输出的内容。

覆盖 ADR 0010 的修订：工作线程只负责内联泵事件；预算耗尽且开启流式时，把事件泵
交给 tail 线程继续，结果由 tail 定稿并投递一次。非流式仍然 detach 由服务端推送。
"""

from __future__ import annotations

import dataclasses
import importlib
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def feishu(monkeypatch, tmp_path):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    monkeypatch.syspath_prepend(str(REPO / "channels" / "feishu"))
    gateway_module = importlib.import_module("feishu_gateway")
    settings_module = importlib.import_module("feishu_settings")
    store_module = importlib.import_module("feishu_store")
    settings = settings_module.Settings(
        app_id="a",
        app_secret="s",
        verification_token="",
        host="127.0.0.1",
        port=8790,
        path="/e",
        markbot_url="http://127.0.0.1:8787",
        markbot_timeout_s=600.0,
        group_policy="open",
        reply_to_message=False,
        topic_isolation=True,
        react_emoji="",
        done_emoji="",
        allow_from=(),
        media_dir=tmp_path / "media",
        session_db=tmp_path / "f.db",
        workers=1,
    )
    store = store_module.Store(settings.session_db)
    return gateway_module, settings, gateway_module.Gateway(settings, store)


class FakeStream:
    """只记录 feed/finish，不碰飞书 API。"""

    def __init__(self) -> None:
        self.text = ""
        self.finished: list[str] = []

    def feed(self, delta: str) -> None:
        self.text += delta

    def finish(self, text: str) -> bool:
        self.finished.append(text)
        return True

    def finish_with_note(self, note: str) -> bool:
        self.finished.append(self.text + (f"\n\n{note}" if note else ""))
        return True


def _ctx(module, stream=None, reaction_id=None):
    return module._TurnCtx(
        chat_key="chat",
        chat_id="oc_1",
        reply_to="om_1",
        reply_in_thread=False,
        message_id="om_1",
        reaction_id=reaction_id,
        stream=stream,
        started=0.0,
    )


def test_deliver_turn_empty_text_does_not_show_completed(feishu, monkeypatch):
    """正常结束但正文为空：提示「未返回内容」，不要把 completed 当成失败原因。"""
    module, _settings, gateway = feishu
    replies: list[str] = []
    monkeypatch.setattr(gateway, "_reply", lambda chat_id, text, **kw: replies.append(text))
    gateway._deliver_turn(
        {"text": "", "stopped_reason": "completed", "error": None, "session_id": ""},
        _ctx(module),
    )
    assert replies == ["处理失败：未返回内容"]


def test_task_wait_hands_off_streaming_task(feishu, monkeypatch):
    """流式任务到点：返回 handoff，不调 detach，已输出的增量不丢。"""
    module, settings, gateway = feishu
    gateway._settings = dataclasses.replace(settings, task_wait_s=30.0)
    clock = {"t": 0.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["t"])
    calls: list[tuple[str, str]] = []
    polls: list[int] = []

    def fake_call(method, path, payload=None, timeout=None):
        calls.append((method, path))
        if method == "POST" and path == "/tasks":
            return 202, {"task_id": "task_1", "session_id": "sess_1"}
        if not polls:
            polls.append(1)
            return 200, {"events": [{"seq": 1, "type": "status", "state": "running"}], "next": 1}
        clock["t"] += 31.0  # 一次长轮询之后就超过 30 秒预算
        return 200, {"events": [{"seq": 2, "type": "delta", "text": "最后总结中"}], "next": 2}

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    deltas: list[str] = []
    result = gateway._run_task({"prompt": "x"}, chat_key="", on_delta=deltas.append)

    assert result["text"] == ""
    assert result["handoff"].task_id == "task_1"
    assert deltas == ["最后总结中"]
    assert ("POST", "/tasks/task_1/detach") not in calls


def test_non_streaming_task_still_detaches(feishu, monkeypatch):
    """没有流式卡片可续：保持 detach，由服务端推送结果。"""
    module, settings, gateway = feishu
    gateway._settings = dataclasses.replace(settings, task_wait_s=30.0)
    clock = {"t": 0.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["t"])
    detached: list[str] = []

    def fake_call(method, path, payload=None, timeout=None):
        if method == "POST" and path == "/tasks":
            return 202, {"task_id": "task_1", "session_id": "sess_1"}
        if path.endswith("/detach"):
            detached.append(path)
            return 200, {"state": "running"}
        clock["t"] += 31.0
        return 200, {"events": [], "next": 0}

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    result = gateway._run_task({"prompt": "x"}, chat_key="", on_delta=None)

    assert result["stopped_reason"] == "detached"
    assert detached == ["/tasks/task_1/detach"]


def test_tail_resumes_cursor_and_delivers_once(feishu, monkeypatch):
    """tail 从交接时的游标续读，不重复喂增量；结果只投递一次。"""
    module, _settings, gateway = feishu
    clock = {"t": 0.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["t"])
    paths: list[str] = []

    def fake_call(method, path, payload=None, timeout=None):
        paths.append(path)
        if "after=0" in path:
            return 200, {"events": [{"seq": 1, "type": "status", "state": "running"}], "next": 1}
        if "after=1" in path:
            clock["t"] += 31.0
            return 200, {"events": [{"seq": 2, "type": "delta", "text": "前半段"}], "next": 2}
        return 200, {
            "events": [
                {"seq": 3, "type": "delta", "text": "后半段"},
                {
                    "seq": 4,
                    "type": "done",
                    "text": "前半段后半段",
                    "stopped_reason": "completed",
                    "session_id": "sess_1",
                },
            ],
            "next": 4,
        }

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    stream = FakeStream()
    pump = module._TaskPump(
        gateway._markbot_call,
        task_id="task_1",
        session_id="sess_1",
        on_delta=stream.feed,
        submitted=0.0,
    )
    # 工作线程：一次长轮询后就超出预算，交接
    assert pump.run(budget_s=30.0, queue_budget_s=600.0) is None
    assert stream.text == "前半段"
    # tail：从 after=2 续读
    assert pump.run() is not None
    assert any("after=2" in p for p in paths)
    assert paths[-1] == "/tasks/task_1/ack"  # done 后 ack，避免服务端补投重复
    assert stream.text == "前半段后半段"

    replies: list[tuple] = []
    monkeypatch.setattr(gateway, "_reply", lambda *a, **kw: replies.append((a, kw)))
    gateway._tail_task(pump, _ctx(module, stream))
    assert stream.finished == ["前半段后半段"]
    assert len(replies) == 1 and replies[0][0][1] == ""


def test_tail_closes_card_when_task_disappeared(feishu, monkeypatch):
    """服务端重启后任务不存在：只定稿卡片，不补重复的失败消息。"""
    module, _settings, gateway = feishu
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)

    def fake_call(method, path, payload=None, timeout=None):
        return 404, {}

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    replies: list[tuple] = []
    monkeypatch.setattr(gateway, "_reply", lambda *a, **kw: replies.append((a, kw)))
    stream = FakeStream()
    stream.feed("已输出的部分")
    pump = module._TaskPump(
        gateway._markbot_call, task_id="task_1", session_id="sess_1", on_delta=stream.feed
    )

    gateway._tail_task(pump, _ctx(module, stream))

    assert stream.finished == ["已输出的部分"]
    assert replies == []


def test_tail_reports_connection_loss(feishu, monkeypatch):
    """tail 连续失败：关闭卡片并提示结果稍后补发。"""
    module, _settings, gateway = feishu
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(module, "MAX_PUMP_FAILURES", 2)

    def fake_call(method, path, payload=None, timeout=None):
        return 0, {}

    monkeypatch.setattr(gateway, "_markbot_call", fake_call)
    replies: list[tuple] = []
    monkeypatch.setattr(gateway, "_reply", lambda *a, **kw: replies.append((a, kw)))
    pump = module._TaskPump(
        gateway._markbot_call, task_id="task_1", session_id="sess_1", on_delta=None
    )

    gateway._tail_task(pump, _ctx(module, None))

    assert len(replies) == 1
    assert "连接中断" in replies[0][0][1]


def test_process_starts_tail_without_reply(feishu, monkeypatch):
    """process() 收到 handoff：起 tail、标记收件箱，工作线程不再回复本回合。"""
    module, _settings, gateway = feishu

    class FakePump:
        task_id = "task_12345678"

    started: list = []
    monkeypatch.setattr(
        gateway,
        "_ask_markbot",
        lambda *a, **kw: {"text": "", "session_id": "sess_1", "handoff": FakePump()},
    )
    monkeypatch.setattr(gateway, "_start_tail", lambda pump, ctx: started.append((pump, ctx)))
    replies: list = []
    monkeypatch.setattr(gateway, "_reply", lambda *a, **kw: replies.append((a, kw)))
    monkeypatch.setattr(gateway._client, "add_reaction", lambda *a, **kw: None)
    monkeypatch.setattr(gateway._client, "remove_reaction", lambda *a, **kw: None)

    gateway.process(
        {
            "header": {"event_type": "im.message.receive_v1", "event_id": "ev_1"},
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
                "message": {
                    "chat_id": "oc_1",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "message_id": "om_1",
                    "content": json.dumps({"text": "hi"}),
                },
            },
        }
    )

    assert len(started) == 1
    assert gateway._local.handed_off is True
    assert replies == []
