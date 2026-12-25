"""飞书开放平台客户端：鉴权、收发消息、表情、媒体上传下载、流式卡片；以及文本切分等辅助。

从 channel.py 拆出（ADR 0005）；入口仍是 channel.py。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

# channels/_shared.py 在父目录：独立进程启动时 sys.path 未必含它，先补齐再导入
import sys as _sys
from pathlib import Path as _Path

_CHANNELS_DIR = str(_Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in _sys.path:
    _sys.path.insert(0, _CHANNELS_DIR)

from _shared import (
    MAX_API_BYTES,
    MAX_DOWNLOAD_BYTES,
    PayloadTooLarge,
    media_roots_for,
    multipart_body,
    outbound_limit,
    read_limited,
    urlopen_limited,
    validate_outbound_media,
)
from _shared import extract_local_media as _shared_extract
from _shared import failure_text as _failure_text  # gateway 按旧名导入

__all__ = ["_failure_text"]
from _shared import strip_local_media_markdown as _shared_strip
from feishu_common import (
    AUDIO_EXTS,
    CARD_TEXT_LIMIT,
    IMAGE_EXTS,
    STREAM_ELEMENT_ID,
    TEXT_LIMIT,
    _preview,
    log,
    markbot_home,
    media_msg_type,
    media_upload_type,
)
from feishu_parse import (
    _content_text,
)
from feishu_render import (
    _build_card_elements,
    _card_to_text,
    _detect_msg_format,
    _markdown_to_post,
    _split_elements_by_table_limit,
    images_to_links,
)
from feishu_settings import (
    Settings,
)


class FeishuClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._token: str | None = None
        self._expires_at = 0.0
        self._bot_open_id: str | None = None
        self._lock = threading.Lock()

    def _api(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        auth: bool = True,
        retry: int = 1,
    ) -> dict[str, Any]:
        url = self._settings.feishu_base + path
        for attempt in range(retry + 1):
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if auth:
                headers["Authorization"] = f"Bearer {self.token()}"
            body = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if payload is not None
                else None
            )
            request = urllib.request.Request(
                url, data=body, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw_body = read_limited(response, MAX_API_BYTES).decode("utf-8")
                data = json.loads(raw_body) if raw_body.strip() else {"code": 0}
            except urllib.error.HTTPError as exc:
                raw = exc.read(65536).decode("utf-8", "replace")
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {"code": exc.code, "msg": raw}
                log(
                    f"飞书接口 HTTP 异常 {method} {path} "
                    f"status={exc.code} body={_preview(raw, 200)}"
                )
            except OSError as exc:
                if attempt < retry:
                    log(f"飞书接口网络错误 {method} {path}: {exc}，准备重试（第 {attempt + 1} 次）")
                    time.sleep(1 + attempt)
                    continue
                log(f"飞书接口网络错误 {method} {path}: {exc}，放弃")
                raise RuntimeError(f"飞书接口网络错误: {exc}") from exc

            code = data.get("code", 0)
            if code in (99991661, 99991663, 99991668) and auth and attempt < retry:
                log(f"飞书 token 失效（code={code}），刷新后重试 {method} {path}")
                with self._lock:
                    self._token = None
                continue
            if code not in (0, None):
                log(f"飞书接口错误 {method} {path} code={code} msg={data.get('msg')}")
                raise RuntimeError(f"飞书接口错误 {code}: {data.get('msg')}")
            return data
        raise RuntimeError("飞书接口调用失败")

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            data = self._api(
                "POST",
                "/open-apis/auth/v3/tenant_access_token/internal",
                {
                    "app_id": self._settings.app_id,
                    "app_secret": self._settings.app_secret,
                },
                auth=False,
            )
            self._token = str(data["tenant_access_token"])
            self._expires_at = time.time() + int(data.get("expire") or 7200)
            log(f"已获取 tenant_access_token，有效期 {int(data.get('expire') or 7200)} 秒")
            return self._token

    def bot_open_id(self) -> str:
        """机器人自己的 open_id，用于识别并去掉消息里的 @机器人。"""
        with self._lock:
            if self._bot_open_id is not None:
                return self._bot_open_id
        open_id = ""
        try:
            data = self._api("GET", "/open-apis/bot/v3/info")
            bot = (data.get("data") or {}).get("bot") or {}
            open_id = str(bot.get("open_id") or "")
        except RuntimeError as exc:
            log(f"获取机器人 open_id 失败（不影响收发）: {exc}")
        with self._lock:
            self._bot_open_id = open_id
        return open_id

    # ---------------------------------------------------------------- 发送
    def send_message(
        self, receive_id_type: str, receive_id: str, msg_type: str, content: str
    ) -> str | None:
        data = self._api(
            "POST",
            f"/open-apis/im/v1/messages?receive_id_type={receive_id_type}",
            {"receive_id": receive_id, "msg_type": msg_type, "content": content},
        )
        message_id = (data.get("data") or {}).get("message_id")
        return str(message_id) if message_id else None

    def reply_message(
        self,
        parent_message_id: str,
        msg_type: str,
        content: str,
        *,
        reply_in_thread: bool = False,
    ) -> str | None:
        payload: dict[str, Any] = {"msg_type": msg_type, "content": content}
        if reply_in_thread:
            payload["reply_in_thread"] = True
        data = self._api(
            "POST",
            f"/open-apis/im/v1/messages/{parent_message_id}/reply",
            payload,
        )
        message_id = (data.get("data") or {}).get("message_id")
        return str(message_id) if message_id else None

    def send_answer(
        self,
        chat_id: str,
        text: str,
        *,
        media: list[str] | None = None,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        progress: int = 0,
        on_progress=None,
        session_id: str | None = None,
    ) -> bool:
        """先发媒体，再按内容复杂度选择 text / post / 卡片发送。

        媒体发送失败（包括未通过出站校验）会先单独发一条明确的未送达提示
        （不暴露本地路径）；提示送达后媒体失败按终态处理，不再自动重发。

        ``progress`` / ``on_progress`` 是发件箱分片进度：0=未发送，1=媒体阶段
        完成，>1 表示已送达 progress-1 个文本单元；重试时跳过已送达部分。
        失败提示没送达时不推进进度并返回 False，交给发件箱重试。
        """
        roots = media_roots_for(self._settings, markbot_home(), session_id=session_id)
        media_items = [str(item) for item in (media or []) if str(item).strip()]
        valid_media = [
            str(path)
            for raw in media_items
            if (path := validate_outbound_media(raw, roots)) is not None
        ]
        if progress >= 1:
            # 媒体阶段此前已完成（重试续发），只剥离引用不再重发
            if not reply_in_thread:
                reply_to = None
        else:
            media_failures = max(0, len(media_items) - len(valid_media))
            if media_failures:
                log(f"媒体未通过出站校验 chat={chat_id} 数量={media_failures}")
            if valid_media:
                sent_media: list[str] = []
                try:
                    sent_media = self.send_media(
                        chat_id,
                        valid_media,
                        reply_to=reply_to,
                        reply_in_thread=reply_in_thread,
                        roots=roots,
                    ) or []
                except RuntimeError as exc:
                    log(f"发送媒体失败 chat={chat_id}: {exc}")
                sent_set = {str(Path(item).resolve()) for item in sent_media}
                missed = [
                    Path(item)
                    for item in valid_media
                    if str(Path(item).resolve()) not in sent_set
                ]
                if missed:
                    log(f"媒体未能送达 chat={chat_id} 数量={len(missed)}")
                media_failures += len(missed)
            if media_failures:
                # 不能静默吞掉媒体失败：单独发一条不含本地路径的提示
                note = f"⚠️ 有 {media_failures} 个附件未能发送，请重试。"
                delivered = self._deliver(
                    chat_id,
                    "text",
                    json.dumps({"text": note}, ensure_ascii=False),
                    reply_to,
                    reply_in_thread if reply_to else False,
                )
                if not delivered:
                    log(f"媒体失败提示发送失败 chat={chat_id}")
                    return False
                log(f"媒体失败提示已发送 chat={chat_id} 数量={media_failures}")
            # 媒体阶段（含失败提示）到此结束；后续文本分片失败重试时不再重发媒体或提示
            if on_progress is not None:
                on_progress(1)
            if not reply_in_thread:
                reply_to = None
        text = (text or "").strip()
        stripped = strip_local_media_markdown(text)
        if stripped != text:
            log(f"文本已剔除本地媒体引用 chat={chat_id} 数量={len(valid_media)}")
        text = stripped
        if not text:
            return True
        units: list[tuple[str, str]] = []
        fmt = _detect_msg_format(text)
        chunks = (
            _split_text(text) if fmt == "interactive" and len(text) > CARD_TEXT_LIMIT else [text]
        )
        for chunk in chunks:
            if fmt == "interactive":
                for elements in _split_elements_by_table_limit(_build_card_elements(chunk)):
                    units.append((
                        "interactive",
                        json.dumps(
                            {"config": {"wide_screen_mode": True}, "elements": elements},
                            ensure_ascii=False,
                        ),
                    ))
                continue
            for part in _split_text(chunk):
                if fmt == "post":
                    units.append(("post", _markdown_to_post(part)))
                else:
                    units.append(("text", json.dumps({"text": part}, ensure_ascii=False)))
        ok = True
        start_unit = max(0, progress - 1)
        for index, (msg_type, content) in enumerate(units):
            if index < start_unit:
                continue
            target = reply_to if (index == 0 or reply_in_thread) else None
            delivered = self._deliver(
                chat_id, msg_type, content, target, reply_in_thread if target else False
            )
            ok = delivered and ok
            if not delivered:
                # 后面的分片不再发：进度停在这里，发件箱重试时从这一片续发，
                # 避免乱序与已送达分片重复
                return False
            if on_progress is not None:
                on_progress(index + 2)
        return ok

    def _deliver(
        self,
        chat_id: str,
        msg_type: str,
        content: str,
        reply_to: str | None,
        reply_in_thread: bool,
    ) -> bool:
        try:
            if reply_to:
                message_id = self.reply_message(
                    reply_to, msg_type, content, reply_in_thread=reply_in_thread
                )
                log(
                    f"飞书消息已回复 parent={reply_to} type={msg_type} "
                    f"message_id={message_id or '-'} 长度={len(content)}"
                )
            else:
                message_id = self.send_message(
                    _receive_id_type(chat_id), chat_id, msg_type, content
                )
                log(
                    f"飞书消息已发送 chat={chat_id} type={msg_type} "
                    f"message_id={message_id or '-'} 长度={len(content)}"
                )
            return True
        except RuntimeError as exc:
            if msg_type != "interactive":
                log(f"发送失败 chat={chat_id} type={msg_type}: {exc}")
                return False
            log(f"卡片发送失败，回退纯文本 chat={chat_id}: {exc}")
            for chunk in _split_text(_card_to_text(content)):
                try:
                    if reply_to:
                        self.reply_message(
                            reply_to,
                            "text",
                            json.dumps({"text": chunk}, ensure_ascii=False),
                            reply_in_thread=reply_in_thread,
                        )
                        if not reply_in_thread:
                            reply_to = None
                    else:
                        self.send_message(
                            "chat_id",
                            chat_id,
                            "text",
                            json.dumps({"text": chunk}, ensure_ascii=False),
                        )
                except RuntimeError as inner:
                    log(f"回退文本也失败 chat={chat_id}: {inner}")
                    return False
            return True

    # ---------------------------------------------------------------- 表情
    def add_reaction(self, message_id: str, emoji_type: str) -> str | None:
        if not emoji_type:
            return None
        try:
            data = self._api(
                "POST",
                f"/open-apis/im/v1/messages/{message_id}/reactions",
                {"reaction_type": {"emoji_type": emoji_type}},
            )
        except RuntimeError as exc:
            log(f"添加表情失败 message={message_id} emoji={emoji_type}: {exc}")
            return None
        reaction_id = (data.get("data") or {}).get("reaction_id")
        return str(reaction_id) if reaction_id else None

    def remove_reaction(self, message_id: str, reaction_id: str) -> None:
        try:
            self._api(
                "DELETE",
                f"/open-apis/im/v1/messages/{message_id}/reactions/{reaction_id}",
            )
        except RuntimeError as exc:
            log(f"移除表情失败 message={message_id} reaction={reaction_id}: {exc}")

    # ---------------------------------------------------------------- 拉取
    def message_text(self, message_id: str) -> str | None:
        """读取被引用消息的文本，作为回复上下文。"""
        try:
            data = self._api("GET", f"/open-apis/im/v1/messages/{message_id}")
        except RuntimeError as exc:
            log(f"读取引用消息失败 message={message_id}: {exc}")
            return None
        items = (data.get("data") or {}).get("items") or []
        if not items:
            return None
        item = items[0] if isinstance(items[0], dict) else {}
        raw = (item.get("body") or {}).get("content") or ""
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return None
        text = _content_text(str(item.get("msg_type") or ""), payload).strip()
        if not text:
            return None
        if len(text) > 200:
            text = text[:200] + "..."
        return f"[Reply to: {text}]"

    def download_resource(
        self, message_id: str, file_key: str, resource_type: str
    ) -> tuple[bytes | None, str | None]:
        """下载消息里的图片/文件；type 只接受 image 与 file。

        只连配置的飞书域名（及官方域名），重定向也校验；流式限长读，
        超过上限放弃，避免入站大文件打爆内存/磁盘。
        """
        if resource_type not in ("image", "file"):
            resource_type = "file"
        path = (
            f"/open-apis/im/v1/messages/{message_id}/resources/{file_key}"
            f"?type={resource_type}"
        )
        request = urllib.request.Request(
            self._settings.feishu_base + path,
            headers={"Authorization": f"Bearer {self.token()}"},
            method="GET",
        )
        base_host = urllib.parse.urlparse(self._settings.feishu_base).hostname or ""
        allowed = {base_host, "open.feishu.cn", "open.larksuite.com"}
        try:
            payload, headers, _final = urlopen_limited(
                request, timeout=60, limit=MAX_DOWNLOAD_BYTES, allowed_hosts=allowed
            )
            return payload, _filename_from_headers(headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read(65536).decode("utf-8", "replace")
            log(
                f"下载飞书资源失败 status={exc.code} key={file_key} "
                f"body={_preview(raw, 160)}"
            )
        except (OSError, PayloadTooLarge) as exc:
            log(f"下载飞书资源失败 key={file_key}: {exc}")
        return None, None

    # ---------------------------------------------------------------- 媒体上传
    def _upload(
        self, path: str, fields: dict[str, str], file_field: str, file_path: Path
    ) -> dict[str, Any]:
        body, content_type = _multipart_body(fields, file_field, file_path)
        request = urllib.request.Request(
            self._settings.feishu_base + path,
            data=body,
            headers={
                "Authorization": f"Bearer {self.token()}",
                "Content-Type": content_type,
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = read_limited(response, MAX_API_BYTES).decode("utf-8")
        data = json.loads(raw) if raw.strip() else {"code": 0}
        code = data.get("code", 0)
        if code not in (0, None):
            raise RuntimeError(f"飞书接口错误 {code}: {data.get('msg')}")
        return data

    def upload_image(self, file_path: Path) -> str | None:
        try:
            data = self._upload(
                "/open-apis/im/v1/images",
                {"image_type": "message"},
                "image",
                file_path,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            log(f"上传图片失败 {file_path}: {exc}")
            return None
        key = (data.get("data") or {}).get("image_key")
        if not key:
            log(f"上传图片未返回 image_key: {file_path}")
            return None
        log(f"图片已上传 {file_path.name} -> {key}")
        return str(key)

    def upload_file(self, file_path: Path, *, file_type: str | None = None) -> str | None:
        suffix = file_path.suffix.lower()
        kind = file_type or media_upload_type(suffix)
        file_name = file_path.name
        if kind == "opus" and suffix in AUDIO_EXTS and suffix != ".opus":
            # 飞书按 .opus 识别 opus 音频；Ogg/Opus 容器只是换个上传名，内容不变
            file_name = f"{file_path.stem}.opus"
        try:
            data = self._upload(
                "/open-apis/im/v1/files",
                {"file_type": kind, "file_name": file_name},
                "file",
                file_path,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            log(f"上传文件失败 {file_path}: {exc}")
            return None
        key = (data.get("data") or {}).get("file_key")
        if not key:
            log(f"上传文件未返回 file_key: {file_path}")
            return None
        log(f"文件已上传 {file_path.name} -> {key}")
        return str(key)

    def _deliver_media(
        self,
        chat_id: str,
        msg_type: str,
        content: dict[str, Any],
        reply_to: str | None,
        reply_in_thread: bool,
        path: Path,
    ) -> bool:
        ok = self._deliver(
            chat_id,
            msg_type,
            json.dumps(content, ensure_ascii=False),
            reply_to,
            reply_in_thread,
        )
        if not ok:
            log(f"媒体消息未送达 type={msg_type} path={path}")
        return ok

    def send_media(
        self,
        chat_id: str,
        paths: list[str],
        *,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        roots=None,
    ) -> list[str]:
        """按扩展名选择 image / audio / media / file 消息逐条发送，返回发送成功的本地路径。

        飞书对 audio/media 的上传 file_type 与消息 msg_type 做严格匹配；按首选类型
        发送失败时降级为普通文件（stream 上传 + file 消息），避免附件静默丢失。
        """
        sent: list[str] = []
        first = True
        if roots is None:
            roots = media_roots_for(self._settings, markbot_home())
        for raw in paths:
            validated = validate_outbound_media(raw, roots)
            if validated is None:
                log(f"媒体不在出站白名单内或超限，跳过: {raw}")
                continue
            path = validated
            ext = path.suffix.lower()
            target = reply_to if (first or reply_in_thread) else None
            thread = reply_in_thread if target else False
            ok = False
            if ext in IMAGE_EXTS:
                key = self.upload_image(path)
                if key:
                    ok = self._deliver_media(
                        chat_id, "image", {"image_key": key}, target, thread, path
                    )
            else:
                msg_type = media_msg_type(ext)
                key = self.upload_file(path)
                if key:
                    ok = self._deliver_media(
                        chat_id, msg_type, {"file_key": key}, target, thread, path
                    )
                if not ok and msg_type != "file":
                    log(f"媒体按 {msg_type} 发送失败，降级为文件发送 path={path}")
                    key = self.upload_file(path, file_type="stream")
                    if key:
                        ok = self._deliver_media(
                            chat_id, "file", {"file_key": key}, target, thread, path
                        )
            if not ok:
                continue
            sent.append(str(path.resolve()))
            first = False
        return sent

    # ---------------------------------------------------------------- 流式卡片
    def create_stream_card(
        self,
        chat_id: str,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
    ) -> str | None:
        card = {
            "schema": "2.0",
            "config": {
                "wide_screen_mode": True,
                "update_multi": True,
                "streaming_mode": True,
            },
            "body": {
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "",
                        "element_id": STREAM_ELEMENT_ID,
                    }
                ]
            },
        }
        try:
            data = self._api(
                "POST",
                "/open-apis/cardkit/v1/cards",
                {"type": "card_json", "data": json.dumps(card, ensure_ascii=False)},
            )
        except RuntimeError as exc:
            log(f"创建流式卡片失败: {exc}")
            return None
        card_id = (data.get("data") or {}).get("card_id")
        if not card_id:
            log("创建流式卡片未返回 card_id")
            return None
        content = json.dumps(
            {"type": "card", "data": {"card_id": card_id}}, ensure_ascii=False
        )
        try:
            if reply_to:
                self.reply_message(
                    reply_to, "interactive", content, reply_in_thread=reply_in_thread
                )
            else:
                self.send_message(
                    _receive_id_type(chat_id), chat_id, "interactive", content
                )
        except RuntimeError as exc:
            log(f"发送流式卡片失败: {exc}")
            return None
        log(f"流式卡片已创建 card={card_id} chat={chat_id}")
        return str(card_id)

    def update_stream_card(self, card_id: str, text: str, sequence: int) -> bool:
        try:
            self._api(
                "PUT",
                f"/open-apis/cardkit/v1/cards/{card_id}/elements/"
                f"{STREAM_ELEMENT_ID}/content",
                {"content": images_to_links(text), "sequence": sequence},
            )
            return True
        except RuntimeError as exc:
            log(f"更新流式卡片失败 card={card_id}: {exc}")
            return False

    def _set_stream_mode(self, card_id: str, enabled: bool, sequence: int) -> bool:
        settings = json.dumps(
            {"config": {"streaming_mode": enabled}}, ensure_ascii=False
        )
        try:
            self._api(
                "PATCH",
                f"/open-apis/cardkit/v1/cards/{card_id}/settings",
                {"settings": settings, "sequence": sequence, "uuid": uuid.uuid4().hex},
            )
            return True
        except RuntimeError as exc:
            log(f"{'开启' if enabled else '关闭'}流式模式失败 card={card_id}: {exc}")
            return False

    def reopen_stream_card(self, card_id: str, sequence: int) -> bool:
        """重新开启流式更新模式（飞书开启 10 分钟后会自动关闭）。"""
        return self._set_stream_mode(card_id, True, sequence)

    def close_stream_card(self, card_id: str, sequence: int) -> bool:
        return self._set_stream_mode(card_id, False, sequence)


# ---------------------------------------------------------------- 纯文本工具
_YES_WORDS = {"1", "y", "yes", "ok", "允许", "同意", "可以"}
_NO_WORDS = {"2", "n", "no", "拒绝", "不行", "取消"}
# 3：本轮问答内后续确认一律放行，回合结束后失效
_ALL_WORDS = {"3", "all", "全部", "都允许", "不再确认", "本轮不再确认"}

MSG_TYPE_MAP = {
    "image": "[image]",
    "audio": "[audio]",
    "file": "[file]",
    "sticker": "[sticker]",
}


def _split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks or [""]


def _filename_from_headers(headers: Any) -> str | None:
    raw = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    match = re.search(r"filename\*=UTF-8''([^;]+)", raw, re.IGNORECASE)
    if match:
        return urllib.parse.unquote(match.group(1).strip().strip('"'))
    match = re.search(r'filename="?([^";]+)"?', raw, re.IGNORECASE)
    if match:
        return urllib.parse.unquote(match.group(1).strip())
    return None


def _safe_filename(name: str | None, fallback: str) -> str:
    """下载落盘用的安全文件名，避免飞书返回的路径穿越写法。"""
    candidate = os.path.basename((name or fallback).replace("\\", "/"))
    candidate = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", candidate).strip(" .")
    if candidate in ("", ".", ".."):
        candidate = re.sub(r"[^\w.-]", "_", fallback).strip(" .") or "file"
    return candidate


def _receive_id_type(chat_id: str) -> str:
    """飞书 chat_id 以 oc_ 开头；其它情况按 open_id 处理。"""
    return "chat_id" if chat_id.startswith("oc_") else "open_id"


def _multipart_body(
    fields: dict[str, str], file_field: str, file_path: Path
) -> tuple[bytes, str]:
    """multipart/form-data（实现见 _shared，文件限长读入）。"""
    return multipart_body(fields, file_field, file_path, max_bytes=outbound_limit(file_path))


def _extract_local_media(text: str, roots=None) -> list[str]:
    """从回复 Markdown 里提取允许发送的本地媒体（白名单校验见 _shared）。"""
    return _shared_extract(text, roots, home=markbot_home())


def strip_local_media_markdown(text: str, *, only: Iterable[str] | None = None) -> str:
    return _shared_strip(text, only=only, home=markbot_home())


def _transcription_endpoint(settings: Settings) -> str:
    base = settings.transcribe_api_base
    if not base:
        return ""
    if base.endswith("/audio/transcriptions"):
        return base
    return base.rstrip("/") + "/audio/transcriptions"
