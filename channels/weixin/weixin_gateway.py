"""微信渠道核心：消息队列与处理、聊天内确认、命令、调用 MarkBot、主动通知。

微信没有飞书那样的卡片/流式/话题能力：一条回复按 1800 字分片发送，模型增量文本不
单独推送（iLink 对每个 context 有未公开的发送配额）。其余语义与飞书渠道保持一致：
同一用户串行、异步任务 + 超时转后台、收件箱/发件箱、`/allow`、`/project` 等。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import json
import queue
import threading
import time
import traceback
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Any

# channels/_shared.py 在父目录：独立进程启动时 sys.path 未必含它，先补齐再导入
import sys as _sys
from pathlib import Path as _Path

_CHANNELS_DIR = str(_Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in _sys.path:
    _sys.path.insert(0, _CHANNELS_DIR)

from _shared import (
    MAX_MARKBOT_BYTES,
    call_send_answer,
    enqueue_inbox,
    fallback_inbox_key,
    filter_outbound_media,
    is_allowed,
    media_roots_for,
    read_limited,
    retry_received,
)
from weixin_client import (
    ITEM_FILE,
    ITEM_IMAGE,
    ITEM_TEXT,
    ITEM_VIDEO,
    ITEM_VOICE,
    MESSAGE_TYPE_BOT,
    WeixinClient,
)
from weixin_common import (
    _ALL_WORDS,
    _NO_WORDS,
    _YES_WORDS,
    AUTH_HEADER,
    CONFIRM_TTL_S,
    TYPING_KEEPALIVE_INTERVAL_S,
    _auth_token,
    _preview,
    default_config_path,
    extract_local_media,
    failure_text,
    log,
    markbot_home,
)
from weixin_settings import Settings, load_settings
from weixin_store import Store


def _inbox_key(msg: dict[str, Any]) -> str:
    message_id = str(msg.get("message_id") or msg.get("seq") or "")
    if message_id:
        return f"msg:{message_id}"
    user = str(msg.get("from_user_id") or "")
    created = str(msg.get("create_time_ms") or "")
    return f"msg:{user}_{created}" if user and created else ""


def _message_id(msg: dict[str, Any]) -> str:
    message_id = str(msg.get("message_id") or msg.get("seq") or "")
    if message_id:
        return message_id
    return f"{msg.get('from_user_id', '')}_{msg.get('create_time_ms', '')}"


def _format_status(data: dict[str, Any]) -> str:
    lines: list[str] = []
    tasks = data.get("tasks") or []
    queued = sum(1 for item in tasks if item.get("state") == "queued")
    if data.get("running"):
        tool = data.get("current_tool")
        activity = str(data.get("activity") or "").strip()
        if not activity:
            activity = "使用工具中…" if tool else "思考中…"
        lines.append(
            f"▶️ 正在执行：{activity} · 第 {data.get('steps', 0)} 步，已调用工具 "
            f"{data.get('tool_calls', 0)} 次，已用 {data.get('elapsed_s', 0)}s"
        )
        if tool:
            lines.append(f"当前工具：{tool}")
    else:
        lines.append("当前没有正在执行的回合。" + (f"（{queued} 个任务排队中）" if queued else ""))
    todos = data.get("todos") or []
    if todos:
        marks = {"pending": "⬜", "in_progress": "🔄", "completed": "✅", "cancelled": "➖"}
        done = sum(1 for item in todos if item.get("status") == "completed")
        lines.append(f"任务清单（{done}/{len(todos)}）:")
        lines.extend(
            f"{marks.get(item.get('status'), '⬜')} {item.get('content', '')}"
            for item in todos[:15]
        )
    for task in tasks[:5]:
        state = "排队中" if task.get("state") == "queued" else task.get("state")
        lines.append(
            f"- {state} · {task.get('prompt_preview', '')} · {task.get('elapsed_s', 0)}s"
        )
    lines.append("发送 /stop 停止当前任务，/retry 重新执行上一条请求。")
    return "\n".join(lines)


# 与 markbot.server.commands.ALIASES 对应；渠道只做转发。
_CORE_COMMAND_ALIASES = {
    "/stop": "stop",
    "/cancel": "stop",
    "停止": "stop",
    "/status": "status",
    "/tasks": "status",
    "状态": "status",
    "/btw": "btw",
    "插话": "btw",
    "/help": "help",
    "帮助": "help",
}


def _parse_core_command(text: str) -> tuple[str, str] | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    parts = stripped.split(None, 1)
    name = _CORE_COMMAND_ALIASES.get(parts[0].lower())
    if name is None:
        return None
    return name, parts[1].strip() if len(parts) > 1 else ""


def _text_of(msg: dict[str, Any]) -> str:
    """取消息里第一段文本（确认/控制命令只需这一层）。"""
    for item in msg.get("item_list") or []:
        if not isinstance(item, dict) or item.get("type") != ITEM_TEXT:
            continue
        text_item = item.get("text_item")
        if isinstance(text_item, dict):
            return str(text_item.get("text") or "")
    return ""


class Gateway:
    def __init__(self, settings: Settings, store: Store, client: WeixinClient) -> None:
        self._settings = settings
        self._store = store
        self._client = client
        shards = max(1, int(getattr(settings, "workers", 1) or 1))
        self.queues: list[queue.Queue[dict[str, Any]]] = [
            queue.Queue(maxsize=max(1, 1000 // shards)) for _ in range(shards)
        ]
        self.queue = self.queues[0]
        # user_id -> (token, 过期时间)
        self._pending: dict[str, tuple[str, float]] = {}
        self._auto_approve: set[str] = set()
        self._pending_lock = threading.Lock()
        self._typing: dict[str, tuple[threading.Thread, threading.Event]] = {}
        self.auth_token = _auth_token()
        self._last_prompts: dict[str, str] = {}
        self._tasks_supported = True
        self._local = threading.local()
        self._outbox_wake = threading.Event()
        # allow_from 支持热更新：进程启动后改配置不用重启
        self._config_path = settings.config_path or default_config_path()
        self._allow_from = settings.allow_from
        self._allow_from_mtime = self._config_mtime()
        self._queued_inbox: set[str] = set()
        self._queued_lock = threading.Lock()
        if not self._allow_from:
            log("警告：[channels.weixin].allow_from 未配置，将拒绝所有用户"
                "（首次消息会回复引导，填入 id 保存后自动生效）")

    # ------------------------------------------------------------ 回调地址
    @property
    def confirm_hook(self) -> str:
        return f"http://{self._settings.host}:{self._settings.port}/confirm-request"

    @property
    def notify_hook(self) -> str:
        return f"http://{self._settings.host}:{self._settings.port}/notify"

    def request_confirmation(self, payload: dict[str, Any]) -> bool:
        """服务端要求用户在聊天里确认时调用：发消息并登记 token。"""
        chat_id = str(payload.get("chat_id") or "")
        if chat_id and not self._is_allowed(chat_id):
            log(f"拒绝为未授权用户请求确认 user={chat_id}")
            return False
        token = str(payload.get("token") or "")
        if not chat_id or not token:
            return False
        now = time.monotonic()
        with self._pending_lock:
            auto = chat_id in self._auto_approve
            if not auto:
                for key, (_, expire_at) in list(self._pending.items()):
                    if expire_at < now:
                        self._pending.pop(key, None)
                self._pending[chat_id] = (token, now + CONFIRM_TTL_S)
        if auto:
            log(f"本轮已选择不再确认，自动放行 user={chat_id} token={token[:8]}")
            self._send_confirm(token, True)
            return True
        log(f"请求用户确认 user={chat_id} token={token[:8]}")
        self._reply(
            chat_id,
            f"【需要授权】{payload.get('title') or '执行命令'}\n"
            f"{payload.get('message') or ''}\n\n"
            f"回复 1 允许，回复 2 拒绝，回复 3 本轮不再确认"
            f"（{int(CONFIRM_TTL_S // 60)} 分钟内有效）",
            durable=False,
        )
        return True

    def intercept_confirmation(self, msg: dict[str, Any]) -> bool:
        """在收消息线程里直接处理「1/2/3」确认回复，不占用工作线程。"""
        if msg.get("message_type") == MESSAGE_TYPE_BOT:
            return False
        user = str(msg.get("from_user_id") or "")
        if not user:
            return False
        with self._pending_lock:
            entry = self._pending.get(user)
        if not entry:
            return False
        text = _text_of(msg).strip().lower()
        approve_all = text in _ALL_WORDS
        approved = approve_all or text in _YES_WORDS
        if not approved and text not in _NO_WORDS:
            return False
        # 确认必须来自 allow_from 内的发起人本人（pending 按 user 登记），
        # 且同一条确认消息只处理一次（按 message_id 去重）
        if not self._is_allowed(user):
            log(f"拒绝未授权用户的确认回复 user={user}")
            return True
        if not self._store.first_seen(f"msg:{_message_id(msg)}"):
            log(f"忽略重复确认消息 {_message_id(msg)}")
            return True
        token, expire_at = entry
        with self._pending_lock:
            self._pending.pop(user, None)
        if time.monotonic() > expire_at:
            self._reply(user, "确认已过期，请重新发起请求。", durable=False)
            return True
        if approve_all:
            with self._pending_lock:
                self._auto_approve.add(user)
        self._send_confirm(token, approved)
        if approve_all:
            self._reply(user, "已允许，本轮后续操作不再询问。", durable=False)
        else:
            self._reply(user, "已允许，继续执行…" if approved else "已拒绝执行。", durable=False)
        return True

    def intercept_control(self, msg: dict[str, Any]) -> bool:
        """/stop、/status、/btw 另起线程处理，不排在正在等待任务的工作线程后面。"""
        if msg.get("message_type") == MESSAGE_TYPE_BOT:
            return False
        user = str(msg.get("from_user_id") or "")
        text = _text_of(msg).strip()
        if not user or _parse_core_command(text) is None:
            return False
        if not self._is_allowed(user):
            return False
        if not self._store.first_seen(f"msg:{_message_id(msg)}"):
            return True
        log(f"控制命令 {text} user={user}")
        threading.Thread(
            target=self._handle_command,
            args=(self._chat_key(user), user, text),
            daemon=True,
            name="weixin-control",
        ).start()
        return True

    def _send_confirm(self, token: str, approved: bool) -> None:
        url = self._settings.markbot_url.rstrip("/") + "/confirm"
        body = json.dumps({"token": token, "approved": approved}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", AUTH_HEADER: self.auth_token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10):
                pass
        except Exception as exc:  # noqa: BLE001 - 失败只记录，不能影响收消息
            log(f"提交确认结果失败 token={token[:8]}: {type(exc).__name__}: {exc}")

    def _clear_auto_approve(self, user: str) -> None:
        with self._pending_lock:
            self._auto_approve.discard(user)

    # ------------------------------------------------------------ 队列
    def enqueue(self, msg: dict[str, Any]) -> bool:
        key = _inbox_key(msg) or fallback_inbox_key(msg)
        user = str(msg.get("from_user_id") or "")
        log(f"收到消息 user={user or '-'} key={key}")
        status = enqueue_inbox(
            store=self._store,
            queues=self.queues,
            shard=self._shard_of(msg),
            key=key,
            item=msg,
            queued=self._queued_inbox,
            queued_lock=self._queued_lock,
        )
        if status == "deferred":
            # 队列满：保持 received，由 outbox_worker 周期重试入队，不丢消息
            log(f"队列已满，消息保持 received 等待重试 {key}")
            return True
        if status == "duplicate":
            log(f"忽略重复消息 {key}")
            return False
        return True

    def _shard_of(self, msg: dict[str, Any]) -> int:
        """同一用户总是映射到同一分片（crc32 稳定，不受 PYTHONHASHSEED 影响）。"""
        if len(self.queues) == 1:
            return 0
        key = str(msg.get("from_user_id") or "") or _inbox_key(msg)
        return zlib.crc32(key.encode("utf-8")) % len(self.queues)

    def queue_size(self) -> int:
        return sum(q.qsize() for q in self.queues)

    def worker(self, index: int = 0) -> None:
        source = self.queues[index % len(self.queues)]
        while True:
            msg = source.get()
            key = str(msg.get("_inbox") or "")
            self._local.inbox_key = key
            try:
                # 原子领取：重复塞进队列的同一收件箱条目只允许处理一次
                if key and not self._store.inbox_claim(key):
                    log(f"跳过重复收件箱条目 {key}")
                    continue
                try:
                    self.process(msg)
                    if key:
                        self._store.inbox_mark(key, "done")
                except Exception as exc:  # noqa: BLE001 - 单条消息失败不退出
                    log(
                        f"处理消息失败 user={msg.get('from_user_id') or '-'}:\n"
                        f"{traceback.format_exc()}"
                    )
                    if key:
                        self._store.inbox_mark(key, "failed", f"{type(exc).__name__}: {exc}"[:300])
            finally:
                # 整个处理期间保留 queued 占位，避免 outbox 重试线程误判为滞留项
                if key:
                    with self._queued_lock:
                        self._queued_inbox.discard(key)
                self._local.inbox_key = ""
                source.task_done()

    def recover_inbox(self, *, max_attempts: int = 2) -> dict[str, int]:
        """启动时处理上次没处理完的消息（ADR 0011）；队列满保持 received 重试。"""
        counts = {"replayed": 0, "handed_off": 0, "abandoned": 0}
        for row in self._store.inbox_pending():
            key = row["key"]
            try:
                msg = json.loads(row["payload"])
            except ValueError:
                self._store.inbox_mark(key, "failed", "payload 不可解析")
                continue
            user = str(msg.get("from_user_id") or "")
            if row.get("task_id"):
                self._store.inbox_mark(key, "handed_off")
                counts["handed_off"] += 1
                log(f"收件箱恢复：{key} 已提交为任务 {row['task_id']}，等待服务端推送结果")
                continue
            if row["attempts"] >= max_attempts:
                self._store.inbox_mark(key, "failed", "多次处理中断，已放弃")
                counts["abandoned"] += 1
                if user:
                    # 用户正在等回复的消息丢失提示：urgent 穿透免打扰
                    self.notify(user, "⚠️ 渠道重启，有一条消息没处理完，请重新发送。", priority="urgent")
                continue
            msg["_inbox"] = key
            msg["_replay"] = True
            if row.get("state") != "received":
                # 上次崩溃停在 processing：退回 received，交由工作线程原子 claim
                self._store.inbox_mark(key, "received", "中断后恢复重放")
            with self._queued_lock:
                self._queued_inbox.add(key)
            try:
                self.queues[self._shard_of(msg)].put_nowait(msg)
            except queue.Full:
                # 不标 failed：保持 received，outbox_worker 会周期重试入队
                with self._queued_lock:
                    self._queued_inbox.discard(key)
                counts["deferred"] = counts.get("deferred", 0) + 1
                continue
            counts["replayed"] += 1
        if any(counts.values()):
            log(f"收件箱恢复完成 {counts}")
        return counts

    # ------------------------------------------------------------ 发件箱
    def _media_roots(self, session_id: str | None = None):
        return media_roots_for(self._settings, markbot_home(), session_id=session_id)

    def _send(
        self,
        chat_id: str,
        text: str,
        *,
        progress: int = 0,
        on_progress=None,
        session_id: str | None = None,
    ) -> tuple[bool, str]:
        media = extract_local_media(text, self._media_roots(session_id))
        try:
            ok = call_send_answer(
                self._client.send_answer,
                chat_id,
                text,
                media=media or None,
                progress=progress,
                on_progress=on_progress,
                session_id=session_id or None,
            )
            return bool(ok), ""
        except Exception as exc:  # noqa: BLE001 - 由发件箱重试
            return False, f"{type(exc).__name__}: {exc}"

    def outbox_worker(self, interval_s: float = 5.0) -> None:
        """后台重试：队列满滞留的 received 入队 + 发件箱退避重试（最多 8 次）。"""
        while True:
            self._outbox_wake.wait(interval_s)
            self._outbox_wake.clear()
            try:
                retry_received(
                    store=self._store,
                    queues=self.queues,
                    shard_of=self._shard_of,
                    queued=self._queued_inbox,
                    queued_lock=self._queued_lock,
                )
                for item in self._store.outbox_due():
                    ok, error = self._send(
                        item["chat_id"],
                        item["text"],
                        progress=int(item.get("progress") or 0),
                        on_progress=lambda n, item_id=item["id"]: self._store.outbox_progress(item_id, n),
                        session_id=item.get("session_id"),
                    )
                    state = self._store.outbox_result(item["id"], ok, error=error)
                    log(
                        f"发件箱重试 id={item['id']} user={item['chat_id']} "
                        f"第 {item['attempts'] + 1} 次 -> {state}"
                    )
            except Exception:  # noqa: BLE001 - 后台线程不能退出
                log(f"发件箱处理异常:\n{traceback.format_exc()}")

    # ------------------------------------------------------------ 处理
    def process(self, msg: dict[str, Any]) -> None:
        if msg.get("message_type") == MESSAGE_TYPE_BOT:
            return
        user = str(msg.get("from_user_id") or "")
        if not user:
            log("消息缺少 from_user_id，跳过")
            return
        message_id = _message_id(msg)
        if not _inbox_key(msg) and not message_id:
            log("消息缺少标识，跳过")
            return
        if not self._store.first_seen(f"msg:{message_id}") and not msg.get("_replay"):
            log(f"忽略重复消息 {message_id}")
            return

        context_token = str(msg.get("context_token") or "")
        if context_token:
            self._client.remember_context_token(user, context_token)

        if not self._is_allowed(user):
            log(
                f"发送者不在 allow_from，忽略 user={user} 配置={self._config_path} "
                f"当前允许={'、'.join(self._allow_from) or '（空，拒绝所有）'}"
            )
            # 首次引导：同一用户只回复一次，避免未授权消息刷屏/耗配额
            if self._store.first_seen(f"allow-guidance:{user}"):
                self._reply(
                    user,
                    f"未授权：你的微信 id 是 {user}\n"
                    f"当前生效的配置：{self._config_path}\n"
                    "请把该 id 加入 [channels.weixin].allow_from（保存后自动生效，无需重启）。",
                    durable=False,
                )
            return

        content, media = self._collect_content(msg)
        if not content and not media:
            log(f"消息内容为空，跳过 user={user}")
            return

        chat_key = self._chat_key(user)
        if content.strip() in ("/retry", "重试"):
            previous = self._last_prompts.get(chat_key)
            if not previous:
                self._reply(user, "没有可以重试的请求。")
                return
            log(f"重试上一条请求 user={user}")
            content = previous
        elif self._handle_command(chat_key, user, content.strip()):
            return
        self._last_prompts[chat_key] = content

        log(f"处理消息 user={user} 长度={len(content)} 内容={_preview(content)}")
        self._start_typing(user)
        started = time.monotonic()
        try:
            result = self._ask_markbot(
                content,
                self._store.get_session(chat_key),
                chat_key=chat_key,
                user_id=user,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要落日志并告知用户，不能静默
            elapsed = time.monotonic() - started
            log(
                f"处理失败 user={user} 耗时={elapsed:.1f}s "
                f"错误={type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            )
            self._reply(user, failure_text(exc, elapsed))
            return
        finally:
            self._clear_auto_approve(user)
            self._stop_typing(user)

        elapsed = time.monotonic() - started
        result_session = str(result.get("session_id") or "")
        if result_session:
            self._store.set_session(chat_key, result_session)
            log(f"更新会话映射 {chat_key} -> {result_session}")
        answer = str(result.get("text") or "").strip()
        error = result.get("error")
        if not answer:
            answer = f"处理失败：{error or result.get('stopped_reason') or '未返回内容'}"
        elif error:
            answer += f"\n\n[错误] {error}"
        log(
            f"MarkBot 返回 user={user} 耗时={elapsed:.2f}s "
            f"长度={len(answer)} 错误={error or '无'} 内容={_preview(answer)}"
        )
        session_id = result_session or self._store.get_session(chat_key) or None
        roots = self._media_roots(session_id)
        media_out = filter_outbound_media(
            [str(item) for item in (result.get("media") or []) if str(item).strip()],
            roots,
        )
        for path in extract_local_media(answer, roots):
            if path not in media_out:
                media_out.append(path)
        self._reply(user, answer, media=media_out, session_id=session_id)

    @property
    def config_path(self) -> Path:
        return self._config_path

    def _config_mtime(self) -> int:
        try:
            return self._config_path.stat().st_mtime_ns
        except OSError:
            return 0

    def _reload_allow_from(self) -> bool:
        """配置文件改过就重新读取 allow_from；返回是否发生了重读。"""
        current = self._config_mtime()
        if current == self._allow_from_mtime:
            return False
        self._allow_from_mtime = current
        try:
            fresh = load_settings(self._config_path)
        except SystemExit as exc:
            log(f"重新读取配置失败（保留旧的 allow_from）: {exc}")
            return True
        except Exception as exc:  # noqa: BLE001 - 配置写坏时不能影响收消息
            log(f"重新读取配置失败（保留旧的 allow_from）: {type(exc).__name__}: {exc}")
            return True
        if fresh.allow_from != self._allow_from:
            self._allow_from = fresh.allow_from
            log(f"allow_from 已更新: {'、'.join(fresh.allow_from) or '（空，拒绝所有）'}")
        return True

    def _is_allowed(self, user_id: str) -> bool:
        # 每次都查 mtime 热更新，不因当前命中/为空而短路：
        # 配置里删掉某人或清空名单必须立即生效
        self._reload_allow_from()
        return is_allowed(self._allow_from, user_id)

    @staticmethod
    def _chat_key(user_id: str) -> str:
        return f"weixin:{user_id}"

    def _collect_content(self, msg: dict[str, Any]) -> tuple[str, list[str]]:
        """把 item_list 转成提示词文本与已下载的媒体路径（与 markbot 的写法对齐）。"""
        parts: list[str] = []
        media: list[str] = []
        for item in msg.get("item_list") or []:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type", 0)
            if item_type == ITEM_TEXT:
                text_item = item.get("text_item") or {}
                text = str(text_item.get("text") or "")
                if not text:
                    continue
                ref = item.get("ref_msg")
                quoted = self._quoted_text(ref)
                parts.append(f"{quoted}{text}" if quoted else text)
            elif item_type == ITEM_IMAGE:
                path = self._client.download_media(item.get("image_item") or {}, "image")
                if path:
                    media.append(str(path))
                    # `[image: 路径]` 是 markbot 识别渠道图片的约定（kernel/api/media.py）
                    parts.append(f"[image: {path}]")
                else:
                    parts.append("[image]")
            elif item_type == ITEM_VOICE:
                voice_item = item.get("voice_item") or {}
                voice_text = str(voice_item.get("text") or "").strip()
                if voice_text:
                    parts.append(f"[voice] {voice_text}")
                    continue
                path = self._client.download_media(voice_item, "voice")
                if path:
                    media.append(str(path))
                    transcript = self._client.transcribe(path)
                    note = f"[audio: {path}]"
                    if transcript:
                        log(f"语音转写完成 {path.name}: {_preview(transcript, 80)}")
                        note += f"\n[transcription: {transcript}]"
                    parts.append(note)
                else:
                    parts.append("[voice]")
            elif item_type == ITEM_FILE:
                file_item = item.get("file_item") or {}
                file_name = str(file_item.get("file_name") or "unknown")
                path = self._client.download_media(file_item, "file", file_name)
                if path:
                    media.append(str(path))
                    parts.append(f"[file: {path}]")
                else:
                    parts.append(f"[file: {file_name}]")
            elif item_type == ITEM_VIDEO:
                path = self._client.download_media(item.get("video_item") or {}, "video")
                if path:
                    media.append(str(path))
                    parts.append(f"[video: {path}]")
                else:
                    parts.append("[video]")
        return "\n".join(part for part in parts if part), media

    @staticmethod
    def _quoted_text(ref: Any) -> str:
        """引用消息：只把被引用的文字/标题带进提示词，媒体仍按普通附件处理。"""
        if not isinstance(ref, dict):
            return ""
        ref_item = ref.get("message_item")
        if isinstance(ref_item, dict) and ref_item.get("type", 0) in (
            ITEM_IMAGE,
            ITEM_VOICE,
            ITEM_FILE,
            ITEM_VIDEO,
        ):
            return ""
        pieces: list[str] = []
        if ref.get("title"):
            pieces.append(str(ref["title"]))
        if isinstance(ref_item, dict):
            text_item = ref_item.get("text_item") or {}
            text = str(text_item.get("text") or "")
            if text:
                pieces.append(text)
        return f"[引用: {' | '.join(pieces)}]\n" if pieces else ""

    # ------------------------------------------------------------ 输入状态
    def _start_typing(self, user: str) -> None:
        if not self._settings.send_typing:
            return
        self._client.set_typing(user, True)
        stop = threading.Event()

        def keepalive() -> None:
            while not stop.wait(TYPING_KEEPALIVE_INTERVAL_S):
                self._client.set_typing(user, True)

        thread = threading.Thread(target=keepalive, daemon=True, name=f"weixin-typing-{user}")
        thread.start()
        self._typing[user] = (thread, stop)

    def _stop_typing(self, user: str) -> None:
        entry = self._typing.pop(user, None)
        if entry is None:
            return
        _thread, stop = entry
        stop.set()
        self._client.set_typing(user, False)

    # ------------------------------------------------------------ 命令
    def _handle_command(self, chat_key: str, chat_id: str, text: str) -> bool:
        stripped = text.strip()
        if self._handle_core_command(chat_key, chat_id, stripped):
            return True
        if stripped in ("/new", "新会话"):
            self._store.clear_session(chat_key)
            log(f"已清除会话映射 {chat_key}")
            self._reply(chat_id, "已开始新会话。")
            return True
        if stripped == "/session":
            session_id = self._store.get_session(chat_key)
            self._reply(chat_id, session_id or "当前没有进行中的会话。")
            return True

        parts = stripped.split()
        if parts and parts[0].lower() in ("/allow", "/grants"):
            programs = parts[1:]
            if not programs or programs[0].lower() in ("list", "列表"):
                current = self._store.list_grants(chat_key)
                self._reply(
                    chat_id,
                    "本会话已授权命令: " + "、".join(current)
                    if current
                    else "本会话还没有授权任何命令。发送 /allow curl 允许执行 curl。",
                )
                return True
            added = self._store.add_grants(chat_key, programs)
            current = self._store.list_grants(chat_key)
            log(f"新增命令授权 {chat_key} -> {added}")
            self._reply(
                chat_id,
                f"已授权: {'、'.join(added) if added else '（原本已授权）'}\n"
                f"当前授权: {'、'.join(current)}",
            )
            return True
        if parts and parts[0].lower() == "/project":
            self._project_command(chat_key, chat_id, parts[1:])
            return True
        if parts and parts[0].lower() == "/deny":
            programs = parts[1:]
            self._store.remove_grants(chat_key, programs or None)
            current = self._store.list_grants(chat_key)
            log(f"撤销命令授权 {chat_key} -> {programs or '全部'} 剩余={current}")
            self._reply(
                chat_id,
                "已撤销。" + ("当前授权: " + "、".join(current) if current else "本会话已无授权。"),
            )
            return True
        return False

    def _handle_core_command(self, chat_key: str, chat_id: str, text: str) -> bool:
        parsed = _parse_core_command(text)
        if parsed is None:
            return False
        name, args = parsed
        session_id = self._store.get_session(chat_key)
        needs_session = name in {"stop", "status", "btw"}
        if needs_session and not session_id and not chat_id:
            self._reply(chat_id, "当前没有进行中的会话。")
            return True
        payload: dict[str, Any] = {"command": name, "args": args}
        if session_id:
            payload["session_id"] = session_id
        if chat_id:
            # 本地没有会话映射时交给服务端按 chat_id 在活跃任务里定位（ADR 0021）。
            payload["chat_id"] = chat_id
        status, data = self._markbot_call("POST", "/commands", payload)
        if needs_session and not session_id and status in {0, 404}:
            # 服务端不可达或版本不支持按 chat_id 定位：保留原有本地提示。
            self._reply(chat_id, "当前没有进行中的会话。")
            return True
        if status == 404 and name in {"stop", "status"}:
            return self._legacy_core_command(name, session_id or "", chat_id)
        reply = str(data.get("text") or "") or f"命令执行失败（HTTP {status}）"
        if name == "help":
            reply = f"{reply}\n\n微信渠道命令：/new、/session、/allow、/deny、/project、/retry"
        log(f"核心命令 {name} user={chat_id} session={session_id or '-'} -> {status}")
        self._reply(chat_id, reply)
        return True

    def _legacy_core_command(self, name: str, session_id: str, chat_id: str) -> bool:
        if name == "stop":
            status, data = self._markbot_call("POST", f"/sessions/{session_id}/cancel", {})
            ok = status == 200 and bool(data.get("cancelled"))
            text = "已请求停止当前任务，已完成的部分会保留。" if ok else "当前没有正在执行的任务。"
        else:
            status, data = self._markbot_call("GET", f"/sessions/{session_id}/status")
            text = _format_status(data) if status == 200 else f"查询失败（HTTP {status}）"
        log(f"核心命令（旧服务端）{name} user={chat_id} session={session_id} -> {status}")
        self._reply(chat_id, text)
        return True

    def _project_command(self, chat_key: str, chat_id: str, args: list[str]) -> None:
        """/project 查看与切换；/project <名称> 绑定；/project off 解除（ADR 0013）。"""
        status, data = self._markbot_call("GET", "/projects")
        projects = data.get("projects") if status == 200 else None
        current = self._store.get_project(chat_key)
        if not args:
            if projects is None:
                text = f"查询项目失败（HTTP {status}）"
            else:
                listing = "\n".join(
                    f"{'👉' if name == current else '-'} {name}: {path}"
                    for name, path in projects.items()
                ) or "（还没有登记项目：在终端运行 markbot project add <名称> <路径>）"
                text = (
                    f"当前项目：{current or '默认工作区'}\n已登记的项目：\n{listing}\n"
                    "发送 /project <名称> 切换，/project off 回到默认工作区。"
                )
        elif args[0].lower() in ("off", "none", "default", "关闭"):
            self._store.set_project(chat_key, None)
            text = "已回到默认工作区。"
        elif projects is not None and args[0] not in projects:
            text = f"没有登记项目 {args[0]}。已登记：{'、'.join(projects) or '（无）'}"
        else:
            self._store.set_project(chat_key, args[0])
            text = (
                f"已切换到项目 {args[0]}，之后的文件读写与命令都在该项目目录里执行。"
                "建议发送 /new 开一个新会话，避免沿用上一个项目的上下文。"
            )
        log(f"项目命令 user={chat_id} args={args} -> {text[:60]}")
        self._reply(chat_id, text)

    # ------------------------------------------------------------ MarkBot
    def _ask_markbot(
        self,
        prompt: str,
        session_id: str | None,
        *,
        chat_key: str = "",
        user_id: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"prompt": prompt}
        if session_id:
            payload["session_id"] = session_id
        grants = self._store.list_grants(chat_key) if chat_key else []
        if grants:
            payload["grants"] = grants
        project = self._store.get_project(chat_key) if chat_key else None
        if project:
            payload["project"] = project
        payload["confirm_hook"] = {
            "url": self.confirm_hook,
            "chat_id": user_id,
            "user_id": user_id,
        }
        if user_id:
            payload["notify_hook"] = {"url": self.notify_hook, "chat_id": user_id}
        # 告诉服务端回复发往微信：模型据此知道可以嵌入本地图片/文件
        payload["channel"] = "weixin"
        # 幂等键 = 收件箱 key：渠道重试/重投时服务端可据此去重
        # （服务端幂等实现不在渠道侧；payload 与 Idempotency-Key 头都带上）
        inbox_key = getattr(getattr(self, "_local", None), "inbox_key", "")
        if inbox_key:
            payload["idempotency_key"] = inbox_key
        if getattr(self._settings, "async_tasks", True) and self._tasks_supported:
            try:
                return self._run_task(payload, chat_key=chat_key)
            except _TasksUnsupported:
                self._tasks_supported = False
                log("服务端不支持 /tasks，回退同步 /chat")
        return self._sync_chat(payload, session_id)

    def _sync_chat(
        self, payload: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        url = self._settings.markbot_url + "/chat"
        log(
            f"请求 MarkBot {url} 长度={len(payload['prompt'])} "
            f"session_id={session_id or '新建'} 超时={self._settings.markbot_timeout_s}s"
        )
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                AUTH_HEADER: self.auth_token,
                **({"Idempotency-Key": str(payload["idempotency_key"])}
                   if payload.get("idempotency_key") else {}),
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(
                request, timeout=self._settings.markbot_timeout_s
            ) as response:
                body = read_limited(response, MAX_MARKBOT_BYTES).decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read(65536).decode("utf-8", "replace")
            log(
                f"请求 MarkBot 失败 HTTP {exc.code} 耗时={time.monotonic() - started:.1f}s "
                f"body={_preview(raw, 300)}"
            )
            raise RuntimeError(f"MarkBot HTTP {exc.code}: {_preview(raw, 200)}") from exc
        except Exception as exc:
            log(
                f"请求 MarkBot 失败 耗时={time.monotonic() - started:.1f}s "
                f"错误={type(exc).__name__}: {exc}"
            )
            raise
        log(f"MarkBot 响应 {len(body)} 字节 耗时={time.monotonic() - started:.1f}s")
        try:
            return json.loads(body)
        except ValueError as exc:
            log(f"MarkBot 响应不是合法 JSON: {_preview(body, 300)}")
            raise RuntimeError(f"MarkBot 响应不是合法 JSON: {_preview(body, 200)}") from exc

    def _markbot_call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 15,
    ) -> tuple[int, dict[str, Any]]:
        """调用 MarkBot 的 JSON 接口；返回 (HTTP 状态, 响应体)。网络错误返回 (0, {})。"""
        url = self._settings.markbot_url + path
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {AUTH_HEADER: self.auth_token}
        if payload and payload.get("idempotency_key"):
            headers["Idempotency-Key"] = str(payload["idempotency_key"])
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = read_limited(response, MAX_MARKBOT_BYTES).decode("utf-8", "replace")
                status = response.status
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", "replace")
            status = exc.code
        except Exception as exc:  # noqa: BLE001 - 由调用方决定是否重试
            log(f"调用 MarkBot 失败 {method} {path}: {type(exc).__name__}: {exc}")
            return 0, {}
        try:
            parsed = json.loads(body) if body else {}
        except ValueError:
            parsed = {"raw": body[:300]}
        return status, parsed if isinstance(parsed, dict) else {"data": parsed}

    def _run_task(self, payload: dict[str, Any], *, chat_key: str) -> dict[str, Any]:
        """提交异步任务并长轮询事件；等待超过预算后放手，由服务端推送结果。"""
        submitted = time.monotonic()
        status, task = self._markbot_call("POST", "/tasks", payload, timeout=30)
        if status == 404:
            raise _TasksUnsupported()
        if status != 202 or not task.get("task_id"):
            raise RuntimeError(
                f"提交任务失败（HTTP {status}）: "
                f"{_preview(json.dumps(task, ensure_ascii=False), 200)}"
            )
        task_id = str(task["task_id"])
        session_id = str(task.get("session_id") or "")
        inbox_key = getattr(getattr(self, "_local", None), "inbox_key", "")
        if inbox_key:
            self._store.inbox_set_task(inbox_key, task_id)
        if chat_key and session_id:
            self._store.set_session(chat_key, session_id)
        log(f"已提交任务 {task_id} session={session_id} 软超时={self._settings.markbot_timeout_s}s")
        ahead = int(task.get("queued_ahead") or 0)
        if ahead > 0:
            status, record = self._markbot_call("POST", f"/tasks/{task_id}/detach", {})
            if status == 200 and record.get("state") in {
                "completed",
                "failed",
                "cancelled",
                "interrupted",
            }:
                return _task_result(record, session_id)
            log(f"任务 {task_id} 排队中（前面 {ahead} 个），已转后台推送")
            return {
                "text": (
                    f"⏳ 当前任务还在执行，你的消息已排队（前面还有 {ahead} 个任务）。"
                    "轮到它后会直接回复你；发送 /status 查看进度，/stop 停止。"
                ),
                "stopped_reason": "detached",
                "error": None,
                "session_id": session_id,
            }
        after = 0
        failures = 0
        soft_limit = max(30.0, float(self._settings.markbot_timeout_s))
        task_wait = float(getattr(self._settings, "task_wait_s", 0) or 0)
        if task_wait > 0:
            soft_limit = min(soft_limit, max(30.0, task_wait))
        queue_limit = max(soft_limit, float(self._settings.markbot_timeout_s))
        run_started: float | None = None
        while True:
            now = time.monotonic()
            remaining = (
                soft_limit - (now - run_started)
                if run_started is not None
                else queue_limit - (now - submitted)
            )
            if remaining <= 0:
                return self._detach_task(task_id, session_id)
            wait = min(25.0, max(1.0, remaining))
            status, data = self._markbot_call(
                "GET",
                f"/tasks/{task_id}/events?after={after}&wait={wait:.0f}",
                timeout=wait + 15,
            )
            if status != 200:
                failures += 1
                if status == 404 and failures > 3:
                    raise RuntimeError("任务已不存在（服务可能重启过），请重试")
                time.sleep(min(10.0, 1.0 * failures))
                continue
            failures = 0
            if run_started is None and (data.get("task") or {}).get("state") == "running":
                run_started = time.monotonic()
            for event in data.get("events") or []:
                kind = event.get("type")
                if kind == "status" and event.get("state") == "running" and run_started is None:
                    run_started = time.monotonic()
                elif kind == "done":
                    log(
                        f"任务完成 {task_id} 耗时={time.monotonic() - submitted:.1f}s "
                        f"state={event.get('state')}"
                    )
                    try:
                        self._markbot_call("POST", f"/tasks/{task_id}/ack", {})
                    except Exception:  # noqa: BLE001 - ack 失败只会导致补投，不丢结果
                        pass
                    return _task_result(event, session_id)
            after = int(data.get("next") or after)

    def _detach_task(self, task_id: str, session_id: str) -> dict[str, Any]:
        status, record = self._markbot_call("POST", f"/tasks/{task_id}/detach", {})
        if status == 200 and record.get("state") in {
            "completed",
            "failed",
            "cancelled",
            "interrupted",
        }:
            return _task_result(record, session_id)
        log(f"任务 {task_id} 超过等待时间，转为后台执行")
        return {
            "text": (
                "⏳ 任务比较耗时，已转到后台继续执行，完成后会把结果发到这里。\n"
                "发送 /status 查看进度，/stop 停止。"
            ),
            "stopped_reason": "detached",
            "error": None,
            "session_id": session_id,
        }

    # ------------------------------------------------------------ 发送
    def _reply(
        self, chat_id: str, text: str, *, media: list[str] | None = None,
        durable: bool = True,
        session_id: str | None = None,
    ) -> bool:
        """普通回复也走发件箱：先落库再发送，失败退避重试且按分片进度续发。

        ``durable=False`` 用于未授权引导等一次性提示，直接发送不重试。
        媒体路径以 Markdown 引用形式并入落库文本，重试时重新提取发送。
        """
        stored = (text or "").strip()
        for raw in filter_outbound_media(media or [], self._media_roots(session_id)):
            if raw not in stored:
                stored = f"{stored}\n![媒体]({raw})".strip()
        if not stored:
            return False
        if not durable:
            ok, error = self._send(chat_id, stored, session_id=session_id)
            if not ok:
                log(f"发送微信消息失败 user={chat_id}: {error}")
            return ok
        result = self._enqueue_and_send(chat_id, stored, session_id=session_id)
        return bool(result["stored"] or result["delivered"])

    def _enqueue_and_send(
        self, chat_id: str, text: str, *,
        proactive: bool = False, priority: str = "normal",
        session_id: str | None = None,
    ) -> dict:
        """落库与送达分开报告：stored=已进发件箱，delivered=本次已送达。

        proactive=True 过通知门控（去重/免打扰，priority=urgent 穿透）：
        outbox 返回 0 = 被抑制、pending = 免打扰延迟，两者都不直发。
        """
        try:
            item_id = self._store.outbox_add(
                chat_id, text, proactive=proactive, priority=priority, session_id=session_id
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败时至少尝试直接发送
            log(f"发件箱写入失败，直接发送 user={chat_id}: {exc}")
            ok, _error = self._send(chat_id, text, session_id=session_id)
            return {"stored": False, "delivered": ok, "state": "sent" if ok else "failed",
                    "id": None}
        if not item_id:  # 门控抑制（去重/NO_REPLY）：不直发
            return {"stored": False, "delivered": False,
                    "state": "suppressed", "id": None}
        row = self._store.outbox_get(item_id)
        if row and row["state"] == "pending":  # 免打扰延迟：到点由 worker 刷出
            self._outbox_wake.set()
            return {"stored": True, "delivered": False,
                    "state": "pending", "id": item_id}
        ok, error = self._send(
            chat_id, text,
            on_progress=lambda n: self._store.outbox_progress(item_id, n),
            session_id=session_id,
        )
        state = self._store.outbox_result(item_id, ok, error=error)
        if not ok:
            log(f"发送失败，已进入发件箱重试 id={item_id} state={state}: {error or '-'}")
            self._outbox_wake.set()
        return {"stored": True, "delivered": ok, "state": state, "id": item_id}

    def notify_result(
        self, chat_id: str, text: str, *, priority: str = "normal"
    ) -> dict:
        """主动通知，区分落库（stored）与送达（delivered）；过通知门控。"""
        chat_id = str(chat_id or "").strip()
        text = str(text or "").strip()
        if not chat_id or not text:
            return {"stored": False, "delivered": False, "state": "rejected", "id": None}
        log(f"主动通知 user={chat_id} 长度={len(text)}")
        return self._enqueue_and_send(chat_id, text, proactive=True, priority=priority)

    def notify(self, chat_id: str, text: str, *, priority: str = "normal") -> bool:
        """兼容旧接口：返回 True 表示已落库（将重试送达），不代表已送达。"""
        result = self.notify_result(chat_id, text, priority=priority)
        return bool(result["stored"] or result["delivered"])


class _TasksUnsupported(Exception):
    """服务端没有 /tasks 接口（旧版本）。"""


def _task_result(record: dict[str, Any], session_id: str) -> dict[str, Any]:
    return {
        "text": record.get("text") or "",
        "stopped_reason": record.get("stopped_reason"),
        "error": record.get("error"),
        "session_id": record.get("session_id") or session_id,
    }
