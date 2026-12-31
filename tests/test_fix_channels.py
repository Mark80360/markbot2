"""渠道修复回归：出站媒体白名单、allow_from、确认、游标/队列/发件箱、webhook 签名。

对应修复项 10 / 11 / 12 / 18（渠道部分）/ 22（渠道部分）。
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import queue
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHANNELS = ROOT / "channels"
for _dir in (CHANNELS, CHANNELS / "feishu", CHANNELS / "weixin"):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

shared = importlib.import_module("_shared")


# ---------------------------------------------------------------- 10 出站媒体
def test_outbound_media_allowlist(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inside = workspace / "shot.png"
    inside.write_bytes(b"png")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"png")
    roots = (workspace,)

    assert shared.validate_outbound_media(inside, roots) == inside.resolve()
    assert shared.validate_outbound_media(outside, roots) is None
    # 符号链接逃逸：链接在允许目录内、目标在外面（Windows 无权限时跳过）
    link = workspace / "link.png"
    try:
        link.symlink_to(outside)
    except OSError:
        pass
    else:
        assert shared.validate_outbound_media(link, roots) is None
    # 扩展名白名单
    script = workspace / "run.sh"
    script.write_bytes(b"#!/bin/sh\n")
    assert shared.validate_outbound_media(script, roots) is None
    # 大小上限
    big = workspace / "big.png"
    big.write_bytes(b"x" * 2048)
    assert shared.validate_outbound_media(big, roots, max_bytes=1024) is None
    # 提取只认白名单内文件
    text = f"![a]({inside}) ![b]({outside})"
    assert shared.extract_local_media(text, roots, home=tmp_path) == [str(inside.resolve())]


def test_read_limited_and_multipart_limit(tmp_path):
    import io

    assert shared.read_limited(io.BytesIO(b"abc"), 10) == b"abc"
    with pytest.raises(shared.PayloadTooLarge):
        shared.read_limited(io.BytesIO(b"x" * 100), 10)
    path = tmp_path / "a.png"
    path.write_bytes(b"x" * 100)
    with pytest.raises(shared.PayloadTooLarge):
        shared.multipart_body({}, "file", path, max_bytes=10)


def test_default_media_roots_include_workspace_media_and_projects(tmp_path):
    home = tmp_path / "home"
    project = tmp_path / "proj"
    project.mkdir()
    (home).mkdir()
    (home / "projects.json").write_text(
        json.dumps({"projects": {"p": {"path": str(project)}}}), encoding="utf-8"
    )
    roots = shared.default_media_roots(home, home / "media" / "feishu")
    assert (home / "workspace").resolve() in roots
    assert (home / "media" / "feishu").resolve() in roots
    assert project.resolve() in roots


def test_session_scratch_media_scoped_to_session(tmp_path):
    """会话 scratch 仅允许本会话出站，不能放开整个 sessions 目录或系统路径。"""
    home = tmp_path / "home"
    s1 = home / "sessions" / "s1" / "scratch"
    s2 = home / "sessions" / "s2" / "scratch"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    own = s1 / "shot.png"
    own.write_bytes(b"png")
    other = s2 / "secret.png"
    other.write_bytes(b"png")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")

    roots1 = shared.default_media_roots(home, session_id="s1")
    assert shared.validate_outbound_media(own, roots1) == own.resolve()
    assert shared.validate_outbound_media(other, roots1) is None
    assert shared.validate_outbound_media(outside, roots1) is None
    roots2 = shared.default_media_roots(home, session_id="s2")
    assert shared.validate_outbound_media(other, roots2) == other.resolve()
    assert shared.validate_outbound_media(own, roots2) is None
    assert shared.session_scratch_root(home, "../s2") is None
    assert shared.session_scratch_root(home, "s1/../s2") is None
    assert shared.session_scratch_root(home, "") is None
    # 默认根不会整体包含任意会话 scratch
    assert own.resolve() not in shared.default_media_roots(home)


# ---------------------------------------------------------------- 22 日志/下载/配额
def test_content_preview_hidden_by_default(monkeypatch):
    monkeypatch.delenv("MARKBOT_LOG_CONTENT_PREVIEW", raising=False)
    assert "秘密" not in shared.content_preview("秘密内容")
    monkeypatch.setenv("MARKBOT_LOG_CONTENT_PREVIEW", "1")
    assert "秘密" in shared.content_preview("秘密内容")


def test_download_url_whitelist():
    allowed = (".cdn.weixin.qq.com", ".weixin.qq.com")
    assert shared.download_url_allowed("https://novac2c.cdn.weixin.qq.com/c2c/x", allowed)
    assert not shared.download_url_allowed("https://evil.example.com/x", allowed)
    assert not shared.download_url_allowed("http://novac2c.cdn.weixin.qq.com/x", allowed)
    assert not shared.download_url_allowed("https://weixin.qq.com.evil.com/x", allowed)


def test_prune_media_dir_quota(tmp_path):
    old = tmp_path / "old.bin"
    old.write_bytes(b"x" * 100)
    recent = tmp_path / "recent.bin"
    recent.write_bytes(b"x" * 100)
    now = time.time()
    os.utime(old, (now - 7200, now - 7200))
    removed = shared.prune_media_dir(tmp_path, max_total_bytes=150, now=now)
    assert removed == 1
    assert not old.exists() and recent.exists()


def test_feishu_signature():
    body = b'{"type":"event"}'
    ts = str(int(time.time()))
    sig = hashlib.sha256(ts.encode() + b"nonce" + b"key" + body).hexdigest()
    assert shared.verify_feishu_signature("key", ts, "nonce", body, sig)
    assert not shared.verify_feishu_signature("key", ts, "nonce", body, "0" * 64)
    assert not shared.verify_feishu_signature("key", ts, "nonce", b"tampered", sig)
    stale = str(int(time.time()) - 3600)
    stale_sig = hashlib.sha256(stale.encode() + b"nonce" + b"key" + body).hexdigest()
    assert not shared.verify_feishu_signature("key", stale, "nonce", body, stale_sig)


# ---------------------------------------------------------------- 网关夹具
def _weixin_settings(tmp_path, **overrides):
    module = importlib.import_module("weixin_settings")
    values = dict(
        token="tok", base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://novac2c.cdn.weixin.qq.com/c2c", route_tag="",
        state_dir=tmp_path / "state", session_db=tmp_path / "weixin.db",
        media_dir=tmp_path / "media", allow_from=("u1",),
        markbot_url="http://127.0.0.1:8787", markbot_timeout_s=10.0,
        poll_timeout_s=35, host="127.0.0.1", port=8791, workers=1,
        async_tasks=False, task_wait_s=60.0, send_typing=False,
        max_message_len=1800, media_roots=(tmp_path,),
    )
    values.update(overrides)
    return module.Settings(**values)


class _FakeWeixinClient:
    def __init__(self):
        self.sent = []
        self.fail = False

    def remember_context_token(self, user_id, token):
        pass

    def context_token(self, user_id):
        return "ctx"

    def send_answer(self, user_id, text, media=None, *, progress=0, on_progress=None):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append({"user": user_id, "text": text, "media": media or []})
        if on_progress:
            on_progress(2)
        return True

    def download_media(self, *args, **kwargs):
        return None

    def transcribe(self, path):
        return ""

    def set_typing(self, user_id, typing):
        pass


def _weixin_gateway(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    gateway_module = importlib.import_module("weixin_gateway")
    store_module = importlib.import_module("weixin_store")
    settings = _weixin_settings(tmp_path, **overrides)
    client = _FakeWeixinClient()
    gateway = gateway_module.Gateway(settings, store_module.Store(settings.session_db), client)
    return gateway, client


def _feishu_settings(tmp_path, **overrides):
    module = importlib.import_module("feishu_settings")
    values = dict(
        app_id="cli_test", app_secret="secret", verification_token="vtok",
        host="127.0.0.1", port=8790, path="/feishu/event",
        markbot_url="http://127.0.0.1:8787", markbot_timeout_s=10.0,
        group_policy="open", reply_to_message=False, topic_isolation=True,
        react_emoji="", done_emoji="", allow_from=("ou_1", "ou_2"),
        media_dir=tmp_path / "media", media_roots=(tmp_path,),
        session_db=tmp_path / "feishu.db",
    )
    values.update(overrides)
    return module.Settings(**values)


def _feishu_gateway(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    gateway_module = importlib.import_module("feishu_gateway")
    store_module = importlib.import_module("feishu_store")
    settings = _feishu_settings(tmp_path, **overrides)
    return gateway_module.Gateway(settings, store_module.Store(settings.session_db))


def _feishu_event(text, *, sender="ou_1", message_id="om_1", chat_id="oc_1"):
    return {
        "header": {"event_type": "im.message.receive_v1", "event_id": f"ev_{message_id}"},
        "event": {
            "message": {
                "chat_id": chat_id, "chat_type": "group", "message_type": "text",
                "message_id": message_id, "content": json.dumps({"text": text}),
            },
            "sender": {"sender_id": {"open_id": sender}},
        },
    }


# ---------------------------------------------------------------- 11 allow_from
def test_weixin_empty_allow_from_rejects_with_first_guidance(tmp_path, monkeypatch):
    gateway, client = _weixin_gateway(tmp_path, monkeypatch, allow_from=())
    assert gateway._is_allowed("u1") is False
    for mid in ("m1", "m2"):
        gateway.process({
            "message_id": mid, "from_user_id": "u1", "message_type": 1,
            "item_list": [{"type": 1, "text_item": {"text": "你好"}}],
        })
    guidance = [s for s in client.sent if "未授权" in s["text"]]
    assert len(guidance) == 1  # 首次引导只发一次


def test_weixin_allow_from_hot_reload_removal(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('[channels.weixin]\nallow_from = ["u1"]\n', encoding="utf-8")
    gateway, _client = _weixin_gateway(tmp_path, monkeypatch, config_path=config)
    assert gateway._is_allowed("u1") is True
    # 从名单删除/清空必须立即生效（每次查 mtime，不短路）
    config.write_text('[channels.weixin]\nallow_from = ["u2"]\n', encoding="utf-8")
    stat = config.stat()
    os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert gateway._is_allowed("u1") is False
    assert gateway._is_allowed("u2") is True
    config.write_text("[channels.weixin]\nallow_from = []\n", encoding="utf-8")
    stat = config.stat()
    os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert gateway._is_allowed("u2") is False


def test_feishu_empty_allow_from_warns_but_confirmation_rejected(tmp_path, monkeypatch):
    gateway = _feishu_gateway(tmp_path, monkeypatch, allow_from=())
    assert gateway._is_allowed("ou_9", "") is True  # 普通消息兼容旧配置（已警告）
    assert gateway.request_confirmation(
        {"chat_id": "oc_1", "user_id": "ou_9", "token": "t" * 8, "title": "x"}
    ) is False


def test_feishu_settings_default_loopback_and_encrypt_key(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    config = tmp_path / "config.toml"
    config.write_text(
        '[channels.feishu]\nmode = "webhook"\napp_id = "cli_x"\n'
        'verification_token = "vt"\nencrypt_key = "ek"\n'
        '[secrets]\nFEISHU_APP_SECRET = "s"\n',
        encoding="utf-8",
    )
    settings = importlib.import_module("feishu_settings").load_settings(config)
    assert settings.host == "127.0.0.1"
    assert settings.encrypt_key == "ek"
    assert settings.media_roots  # media_dir + workspace + projects


# ---------------------------------------------------------------- 12 确认
def test_feishu_confirmation_sender_binding_and_dedupe(tmp_path, monkeypatch):
    gateway = _feishu_gateway(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(gateway, "_reply", lambda *a, **k: sent.append(a))
    confirmed = []
    monkeypatch.setattr(gateway, "_send_confirm", lambda token, ok: confirmed.append(ok))
    assert gateway.request_confirmation(
        {"chat_id": "oc_1", "user_id": "ou_1", "token": "t" * 8, "title": "执行"}
    )
    # 群里其他人（也在 allow_from）不能替发起人确认，pending 保留
    assert gateway.intercept_confirmation(_feishu_event("1", sender="ou_2", message_id="om_a"))
    assert confirmed == []
    # 发起人本人确认
    assert gateway.intercept_confirmation(_feishu_event("1", sender="ou_1", message_id="om_b"))
    assert confirmed == [True]
    # 同一 message_id 重投不重复确认（pending 已清，且 first_seen 去重）
    gateway.request_confirmation(
        {"chat_id": "oc_1", "user_id": "ou_1", "token": "u" * 8, "title": "执行"}
    )
    assert gateway.intercept_confirmation(_feishu_event("1", sender="ou_1", message_id="om_b"))
    assert confirmed == [True]


def test_weixin_confirmation_requires_allow_from(tmp_path, monkeypatch):
    gateway, _client = _weixin_gateway(tmp_path, monkeypatch, allow_from=())
    assert gateway.request_confirmation({"chat_id": "u1", "token": "t" * 8}) is False


# ---------------------------------------------------------------- 18 游标/队列/发件箱
def test_weixin_cursor_only_commits_after_batch(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    client_module = importlib.import_module("weixin_client")
    settings = _weixin_settings(tmp_path)
    client = client_module.WeixinClient(settings)
    monkeypatch.setattr(
        client, "_post",
        lambda *a, **k: {"msgs": [{"message_id": "m1"}], "get_updates_buf": "buf2"},
    )
    data = client.get_updates()
    assert data["get_updates_buf"] == "buf2"
    assert client.get_updates_buf == ""  # 未落库前不推进、不持久化
    client.commit_get_updates_buf("buf2")
    assert client.get_updates_buf == "buf2"
    saved = json.loads((settings.state_dir / "account.json").read_text(encoding="utf-8"))
    assert saved["get_updates_buf"] == "buf2"


def test_weixin_poll_loop_commits_only_when_batch_ok(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "weixin_channel_entry_fix", CHANNELS / "weixin" / "channel.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FakeClient:
        def __init__(self, fail):
            self.fail = fail
            self.committed = []
            self.calls = 0

        def notify_lifecycle(self, action):
            pass

        def get_updates(self):
            self.calls += 1
            if self.calls > 1:
                raise module.WeixinAPIError("getupdates", errmsg="stop", retryable=False)
            return {"msgs": [{"message_id": "m1"}], "get_updates_buf": "buf2"}

        def commit_get_updates_buf(self, buf):
            self.committed.append(buf)

    class FakeGateway:
        def __init__(self, fail):
            self.fail = fail

        def intercept_confirmation(self, msg):
            return False

        def intercept_control(self, msg):
            return False

        def enqueue(self, msg):
            if self.fail:
                raise RuntimeError("inbox write failed")
            return True

    import threading

    client = FakeClient(fail=True)
    module.poll_loop(client, FakeGateway(fail=True), threading.Event())
    assert client.committed == []  # 整批未落库不推进游标
    client = FakeClient(fail=False)
    module.poll_loop(client, FakeGateway(fail=False), threading.Event())
    assert client.committed == ["buf2"]


def test_queue_full_keeps_received_and_retries(tmp_path, monkeypatch):
    gateway, _client = _weixin_gateway(tmp_path, monkeypatch)
    gateway.queues = [queue.Queue(maxsize=1)]
    gateway.queue = gateway.queues[0]
    gateway.queues[0].put_nowait({"filler": True})
    msg = {
        "message_id": "m-full", "from_user_id": "u1", "message_type": 1,
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }
    assert gateway.enqueue(msg) is True  # 已落库，等待重试
    row = gateway._store.inbox_get("msg:m-full")
    assert row["state"] == "received"  # 不标 failed
    gateway.queues[0].get_nowait()
    moved = shared.retry_received(
        store=gateway._store, queues=gateway.queues, shard_of=gateway._shard_of,
        queued=gateway._queued_inbox, queued_lock=gateway._queued_lock,
    )
    assert moved == 1
    assert gateway.queues[0].get_nowait()["_inbox"] == "msg:m-full"


def test_weixin_duplicate_queue_entry_processed_once(tmp_path, monkeypatch):
    gateway, _client = _weixin_gateway(tmp_path, monkeypatch)
    calls: list = []
    monkeypatch.setattr(gateway, "process", lambda msg: calls.append(msg.get("_inbox")))
    msg = {
        "message_id": "m-dup", "from_user_id": "u1", "message_type": 1,
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }
    assert gateway.enqueue(msg) is True
    gateway.queues[0].put_nowait({**msg, "_inbox": "msg:m-dup", "_replay": True})
    import threading

    threading.Thread(target=gateway.worker, args=(0,), daemon=True).start()
    gateway.queues[0].join()
    assert calls == ["msg:m-dup"]
    row = gateway._store.inbox_get("msg:m-dup")
    assert row["state"] == "done" and row["attempts"] == 1


def test_notify_distinguishes_stored_and_delivered(tmp_path, monkeypatch):
    gateway, client = _weixin_gateway(tmp_path, monkeypatch)
    client.fail = True
    result = gateway.notify_result("u1", "结果")
    assert result["stored"] is True
    assert result["delivered"] is False
    assert result["state"] == "pending"
    assert gateway.notify("u1", "结果2") is True  # 兼容旧接口：已落库
    client.fail = False
    result = gateway.notify_result("u1", "结果3")
    assert result["delivered"] is True and result["state"] == "sent"


def test_ordinary_reply_failure_goes_to_outbox(tmp_path, monkeypatch):
    gateway, client = _weixin_gateway(tmp_path, monkeypatch)
    client.fail = True
    assert gateway._reply("u1", "普通回复") is True  # 已落发件箱
    counts = gateway._store.outbox_counts()
    assert counts.get("pending") == 1


def test_outbox_chunk_progress_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    client_module = importlib.import_module("weixin_client")
    settings = _weixin_settings(tmp_path, max_message_len=200)
    client = client_module.WeixinClient(settings)
    client.remember_context_token("u1", "ctx")
    monkeypatch.setattr(client, "_refresh_context_token", lambda user, token: "ctx")
    sent = []
    state = {"fail_at": 1}

    def fake_send(user_id, item, token):
        if len(sent) == state["fail_at"]:
            raise RuntimeError("chunk failed")
        sent.append(item["text_item"]["text"])

    monkeypatch.setattr(client, "_send_message_item", fake_send)
    progress = []
    text = "\n\n".join(f"段落{i} " + "字" * 150 for i in range(4))
    with pytest.raises(RuntimeError):
        client.send_answer("u1", text, progress=0, on_progress=progress.append)
    assert progress and progress[-1] >= 2  # 已送达分片进度已记录
    delivered_before = len(sent)
    state["fail_at"] = -1
    assert client.send_answer("u1", text, progress=progress[-1], on_progress=progress.append)
    # 续发只发剩余分片，不重发已送达的
    assert len(sent) > delivered_before
    assert len(sent) == len(set(sent))


def test_idempotency_key_from_inbox(tmp_path, monkeypatch):
    gateway, _client = _weixin_gateway(tmp_path, monkeypatch)
    gateway._local.inbox_key = "msg:m42"
    captured = {}
    monkeypatch.setattr(
        gateway, "_sync_chat",
        lambda payload, session_id: captured.update(payload) or {"text": "ok"},
    )
    gateway._ask_markbot("hi", None, chat_key="weixin:u1", user_id="u1")
    assert captured["idempotency_key"] == "msg:m42"


def test_weixin_download_rejects_foreign_domain(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKBOT_HOME", str(tmp_path / "home"))
    client_module = importlib.import_module("weixin_client")
    client = client_module.WeixinClient(_weixin_settings(tmp_path))
    item = {"media": {"full_url": "https://evil.example.com/x.jpg", "aes_key": ""}}
    assert client.download_media(item, "image") is None


def test_store_outbox_progress_migration(tmp_path):
    store = shared.ChannelStore(tmp_path / "s.db", topic_reply=True)
    item = store.outbox_add("oc_1", "hi", reply_to="om_1", reply_in_thread=True, lease_s=0)
    store.outbox_progress(item, 3)
    store.outbox_progress(item, 2)  # 只增不减
    row = store.outbox_get(item)
    assert row["progress"] == 3 and row["reply_to"] == "om_1"
