"""微信 iLink 客户端：HTTP 长轮询收发、扫码登录、媒体上传下载、语音转写。

协议对齐 ``@tencent-weixin/openclaw-weixin`` v2.4.6（与 markbot 的 weixin 渠道一致）：

- 登录：``ilink/bot/get_bot_qrcode`` + ``ilink/bot/get_qrcode_status`` 轮询扫码状态；
- 收消息：``ilink/bot/getupdates`` 长轮询，返回 ``msgs`` 与新的 ``get_updates_buf``；
- 发消息：``ilink/bot/sendmessage``，必须带该用户最近一次消息里的 ``context_token``；
- 输入中：``ilink/bot/getconfig`` 取 ``typing_ticket``，再 ``ilink/bot/sendtyping``；
- 媒体：``ilink/bot/getuploadurl`` + CDN（AES-128-ECB），下载同样先解密。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
    download_url_allowed,
    media_roots_for,
    multipart_body,
    outbound_limit,
    prune_media_dir,
    read_file_limited,
    read_limited,
    urlopen_limited,
    validate_outbound_media,
)
from weixin_common import (
    APP_CLIENT_VERSION,
    ERRCODE_STALE_TOKEN,
    ILINK_APP_ID,
    IMAGE_EXTS,
    ITEM_FILE,
    ITEM_IMAGE,
    ITEM_TEXT,
    ITEM_VIDEO,
    ITEM_VOICE,
    MESSAGE_STATE_FINISH,
    MESSAGE_TYPE_BOT,
    QR_POLL_TIMEOUT_S,
    TEXT_LIMIT,
    TYPING_STATUS_CANCEL,
    TYPING_STATUS_TYPING,
    VIDEO_EXTS,
    VOICE_EXTS,
    _preview,
    _register_channel_secrets,
    base_info,
    log,
    markbot_home,
    split_weixin_message,
    strip_local_media_markdown,
)
from weixin_settings import Settings

# 媒体下载/上传只允许微信域名与配置的 base/cdn 域名（防 SSRF）
_MEDIA_HOST_SUFFIXES = (".cdn.weixin.qq.com", ".weixin.qq.com")

# 上传媒体类型：1 图片、2 视频、3 文件、4 语音
UPLOAD_MEDIA_IMAGE = 1
UPLOAD_MEDIA_VIDEO = 2
UPLOAD_MEDIA_FILE = 3
UPLOAD_MEDIA_VOICE = 4

# context_token 在服务端约 90-160 秒无人说话就失效；发送前超过这个年龄就主动刷新
CONTEXT_TOKEN_MAX_AGE_S = 60
TYPING_TICKET_TTL_S = 24 * 60 * 60

_RETRYABLE_HTTP_STATUS = {408, 425, 429}


class WeixinAPIError(RuntimeError):
    """一次带重试语义的微信接口失败。"""

    def __init__(
        self,
        endpoint: str,
        *,
        ret: int = 0,
        errcode: int = 0,
        errmsg: str = "",
        retryable: bool = False,
    ) -> None:
        self.endpoint = endpoint
        self.ret = ret
        self.errcode = errcode
        self.errmsg = errmsg
        self.retryable = retryable
        code = errcode or ret
        super().__init__(
            f"WeChat {endpoint} failed (code={code}, ret={ret}, errcode={errcode}): "
            f"{errmsg or 'no error message'}"
        )


class WeixinQuotaError(WeixinAPIError):
    """当前 context_token 暂时不能再发消息（配额/限制）。"""


class WeixinAuthError(WeixinAPIError):
    """bot token 已失效，需要重新扫码登录。"""


class WeixinClient:
    """iLink HTTP 客户端；线程安全，供多个工作线程共用。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._base_url = settings.base_url
        self._token = settings.token
        self._poll_timeout_s = settings.poll_timeout_s
        self._get_updates_buf = ""
        self._context_tokens: dict[str, str] = {}
        self._context_token_at: dict[str, float] = {}
        self._typing_tickets: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state_path = settings.state_dir / "account.json"
        self._load_state()

    # ---------------------------------------------------------------- 账号状态
    @property
    def token(self) -> str:
        return self._token

    def _adopt_token(self, token: str) -> None:
        """记下新 token 并登记脱敏：扫码登录与读取 account.json 得到的 token 都不在配置里，
        不登记的话 gateway_log 里按值遮蔽对它们无效。"""
        self._token = token
        _register_channel_secrets(token)

    @property
    def poll_timeout_s(self) -> int:
        return self._poll_timeout_s

    def _load_state(self) -> bool:
        """读取扫码登录留下的 token、轮询游标与各用户的 context_token。"""
        path = self._state_path
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log(f"账号状态读取失败，忽略: {path}")
            return False
        if not isinstance(data, dict):
            return False
        stored_token = str(data.get("token") or "").strip()
        if stored_token and not self._settings.token:
            self._adopt_token(stored_token)
        base_url = str(data.get("base_url") or "").strip().rstrip("/")
        if base_url and download_url_allowed(
            base_url, (*_MEDIA_HOST_SUFFIXES, urllib.parse.urlparse(self._settings.base_url).hostname or "")
        ):
            self._base_url = base_url
        self._get_updates_buf = str(data.get("get_updates_buf") or "")
        tokens = data.get("context_tokens")
        if isinstance(tokens, dict):
            self._context_tokens = {
                str(user): str(token)
                for user, token in tokens.items()
                if str(user).strip() and str(token).strip()
            }
        return bool(self._token)

    def _save_state(self) -> None:
        """token 是凭据：文件权限固定 0600。轮询线程与工作线程都会写，串行化。"""
        data = {
            "token": self._token,
            "base_url": self._base_url,
            "get_updates_buf": self._get_updates_buf,
            "context_tokens": dict(self._context_tokens),
        }
        with self._state_lock:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.chmod(tmp, 0o600)
                tmp.replace(self._state_path)
            except OSError as exc:
                log(f"账号状态写入失败: {exc}")

    def reload_token(self) -> bool:
        """服务端说 token 失效时，尝试载入别的进程刚写入的新 token。"""
        previous = (self._token, self._base_url)
        self._load_state()
        return (self._token, self._base_url) != previous

    # ---------------------------------------------------------------- HTTP
    @staticmethod
    def _random_wechat_uin() -> str:
        """X-WECHAT-UIN：随机 uint32 → 十进制字符串 → base64（每个请求新生成）。"""
        value = int.from_bytes(os.urandom(4), "big")
        return base64.b64encode(str(value).encode()).decode()

    def _headers(self, *, auth: bool = True) -> dict[str, str]:
        headers = {
            "X-WECHAT-UIN": self._random_wechat_uin(),
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": str(APP_CLIENT_VERSION),
        }
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if self._settings.route_tag:
            headers["SKRouteTag"] = self._settings.route_tag
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        endpoint: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        base_url: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{(base_url or self._base_url).rstrip('/')}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, headers=self._headers(auth=auth), method=method
        )
        if timeout is None:
            timeout = self._timeout_for(endpoint)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = read_limited(response, MAX_API_BYTES).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read(65536).decode("utf-8", "replace")
            retryable = exc.code in _RETRYABLE_HTTP_STATUS or exc.code >= 500
            raise WeixinAPIError(
                endpoint, errmsg=f"HTTP {exc.code}: {_preview(detail, 200)}", retryable=retryable
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise WeixinAPIError(
                endpoint, errmsg=f"network: {exc}", retryable=True
            ) from exc
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError as exc:
            raise WeixinAPIError(
                endpoint, errmsg=f"invalid json: {_preview(raw, 200)}", retryable=True
            ) from exc
        if not isinstance(parsed, dict):
            raise WeixinAPIError(endpoint, errmsg="unexpected response shape")
        self._raise_for_api_error(endpoint, parsed)
        return parsed

    def _timeout_for(self, endpoint: str) -> float:
        if endpoint.endswith("getupdates"):
            return self._poll_timeout_s + 15
        if endpoint.endswith("get_qrcode_status"):
            return QR_POLL_TIMEOUT_S
        return 20.0

    @staticmethod
    def _response_int(data: dict[str, Any], key: str) -> int:
        value = data.get(key, 0)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        try:
            return int(str(value or "0"))
        except ValueError:
            return 0

    @classmethod
    def _raise_for_api_error(cls, endpoint: str, data: dict[str, Any]) -> None:
        ret = cls._response_int(data, "ret")
        errcode = cls._response_int(data, "errcode")
        if ret == 0 and errcode == 0:
            return
        errmsg = str(data.get("errmsg", "") or "")
        if -2 in {ret, errcode}:
            raise WeixinQuotaError(
                endpoint, ret=ret, errcode=errcode, errmsg=errmsg or "context restricted"
            )
        if ERRCODE_STALE_TOKEN in {ret, errcode}:
            raise WeixinAuthError(
                endpoint, ret=ret, errcode=errcode, errmsg=errmsg or "bot token is stale"
            )
        raise WeixinAPIError(endpoint, ret=ret, errcode=errcode, errmsg=errmsg)

    def _post(self, endpoint: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(body or {})
        payload.setdefault("base_info", base_info())
        return self._request("POST", endpoint, endpoint=endpoint, body=payload)

    # ---------------------------------------------------------------- 扫码登录
    def fetch_qr_code(self) -> tuple[str, str]:
        data = self._request(
            "POST",
            "ilink/bot/get_bot_qrcode",
            endpoint="get_bot_qrcode",
            params={"bot_type": 3},
            body={"local_token_list": []},
            auth=False,
        )
        qrcode_id = str(data.get("qrcode") or "")
        qr_content = str(data.get("qrcode_img_content") or "")
        if not qrcode_id:
            raise RuntimeError(
                f"微信没有返回二维码: {_preview(json.dumps(data, ensure_ascii=False))}"
            )
        return qrcode_id, (qr_content or qrcode_id)

    def qr_status(self, *, base_url: str, qrcode_id: str, verify_code: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {"qrcode": qrcode_id}
        if verify_code:
            params["verify_code"] = verify_code
        return self._request(
            "GET",
            "ilink/bot/get_qrcode_status",
            endpoint="get_qrcode_status",
            params=params,
            auth=False,
            base_url=base_url,
        )

    @staticmethod
    def print_qr_code(url: str) -> None:
        """终端里打印二维码；没装 qrcode 包时退回打印链接。"""
        try:
            import qrcode as qr_lib  # pyright: ignore[reportMissingModuleSource]

            qr = qr_lib.QRCode(border=1)
            qr.add_data(url)
            qr.make(fit=True)
            qr.print_ascii(invert=True)
        except ImportError:
            print(f"\n微信登录链接（用微信扫码）: {url}\n", flush=True)

    def login(self, *, force: bool = False) -> bool:
        """扫码登录并把 token 写进 account.json；已登录且非 force 时直接返回 True。"""
        if not force and self._token:
            return True
        qrcode_id, qr_url = self.fetch_qr_code()
        self.print_qr_code(qr_url)
        log(f"等待微信扫码登录 qrcode={qrcode_id[:8]}…")
        current_base = self._base_url
        verify_code = ""
        refresh_count = 0
        while True:
            try:
                data = self.qr_status(
                    base_url=current_base, qrcode_id=qrcode_id, verify_code=verify_code
                )
            except WeixinAPIError as exc:
                if not exc.retryable:
                    raise
                time.sleep(1)
                continue
            status = str(data.get("status") or "")
            if status == "confirmed":
                token = str(data.get("bot_token") or "")
                if not token:
                    log("微信确认扫码但没有返回 bot_token")
                    return False
                self._adopt_token(token)
                base_url = str(data.get("baseurl") or "").strip().rstrip("/")
                if base_url and download_url_allowed(base_url, _MEDIA_HOST_SUFFIXES):
                    self._base_url = base_url
                self._save_state()
                log(f"微信登录成功 bot={data.get('ilink_bot_id') or '-'}")
                return True
            if status == "scaned_but_redirect":
                host = str(data.get("redirect_host") or "").strip()
                candidate = host if host.startswith("http") else f"https://{host}"
                if host and download_url_allowed(candidate, _MEDIA_HOST_SUFFIXES):
                    current_base = candidate
            elif status == "need_verifycode":
                prompt = "输入微信上显示的数字验证码: "
                try:
                    verify_code = input(prompt).strip()
                except EOFError:
                    log("需要验证码但当前没有交互终端，请手动运行 channels/weixin/channel.py --login")
                    return False
            elif status == "verify_code_blocked":
                verify_code = ""
                refresh_count += 1
                if refresh_count > 3:
                    log("微信验证失败次数过多，稍后再试")
                    return False
                qrcode_id, qr_url = self.fetch_qr_code()
                self.print_qr_code(qr_url)
                current_base = self._base_url
            elif status == "expired":
                refresh_count += 1
                if refresh_count > 3:
                    log("微信二维码多次过期，已放弃")
                    return False
                qrcode_id, qr_url = self.fetch_qr_code()
                self.print_qr_code(qr_url)
                current_base = self._base_url
            elif status == "binded_redirect":
                if force:
                    log("强制重新登录仍返回已绑定账号且没有新凭据，请换微信号重试")
                    return False
                if self._load_state():
                    return True
                log("微信说已绑定，但本地没有凭据")
                return False
            time.sleep(1)

    # ---------------------------------------------------------------- 收消息
    def get_updates(self) -> dict[str, Any]:
        """长轮询一批消息。注意：这里不推进/持久化游标。

        调用方必须在整批消息都落入收件箱（或被确认/控制命令处理）后调用
        :meth:`commit_get_updates_buf`，否则进程在落库前崩溃会丢消息；
        未提交时下次轮询仍用旧游标，服务端会重投，靠收件箱去重。
        """
        data = self._post(
            "ilink/bot/getupdates",
            {"get_updates_buf": self._get_updates_buf, "base_info": base_info()},
        )
        server_timeout_ms = self._response_int(data, "longpolling_timeout_ms")
        if server_timeout_ms > 0:
            self._poll_timeout_s = max(server_timeout_ms // 1000, 5)
        return data

    def commit_get_updates_buf(self, new_buf: str) -> None:
        """整批消息落库后才推进并持久化游标。"""
        new_buf = str(new_buf or "")
        if new_buf and new_buf != self._get_updates_buf:
            self._get_updates_buf = new_buf
            self._save_state()

    @property
    def get_updates_buf(self) -> str:
        return self._get_updates_buf

    def notify_lifecycle(self, action: str) -> None:
        """告诉服务端机器人上线/下线；失败只记录。"""
        if not self._token:
            return
        try:
            self._post(f"ilink/bot/msg/notify{action}", {})
        except Exception as exc:  # noqa: BLE001 - 生命周期通知不影响收发
            log(f"生命周期通知 notify{action} 失败（忽略）: {exc}")

    # ---------------------------------------------------------------- 发送文本
    def remember_context_token(self, user_id: str, context_token: str) -> None:
        if not context_token:
            return
        with self._lock:
            changed = self._context_tokens.get(user_id) != context_token
            self._context_tokens[user_id] = context_token
            self._context_token_at[user_id] = time.time()
        if changed:
            self._save_state()

    def context_token(self, user_id: str) -> str:
        with self._lock:
            return self._context_tokens.get(user_id, "")

    def _refresh_context_token(self, user_id: str, context_token: str) -> str:
        """context_token 缺失或太旧时用 getconfig 换一个，避免长回合后静默丢消息。"""
        age = time.time() - self._context_token_at.get(user_id, 0.0)
        if context_token and age < CONTEXT_TOKEN_MAX_AGE_S:
            return context_token
        try:
            data = self._post(
                "ilink/bot/getconfig",
                {"ilink_user_id": user_id, "context_token": context_token or None},
            )
        except WeixinAPIError as exc:
            log(f"刷新 context_token 失败 user={user_id}: {exc}")
            return context_token
        new_token = str(data.get("context_token") or "")
        if new_token and new_token != context_token:
            self.remember_context_token(user_id, new_token)
            age_text = f"age={age:.0f}s" if context_token else "此前没有缓存"
            log(f"已刷新 context_token user={user_id} {age_text}")
            return new_token
        return context_token

    def send_text(
        self, user_id: str, text: str, *, progress: int = 0, on_progress=None
    ) -> bool:
        """按 1800 字分片发送纯文本；没有 context_token 时失败退出。

        progress 语义与 send_answer 一致：1=媒体阶段完成，>1 已送达
        progress-1 个文本分片；重试跳过已送达分片。
        """
        chunks = split_weixin_message(text, self._settings.max_message_len or TEXT_LIMIT)
        if not chunks:
            return True
        start = max(0, progress - 1)
        if start >= len(chunks):
            return True
        context_token = self._refresh_context_token(user_id, self.context_token(user_id))
        if not context_token:
            raise WeixinQuotaError(
                "sendmessage", errmsg=f"缺少 context_token，无法给 {user_id} 发消息"
            )
        for index in range(start, len(chunks)):
            self._send_message_item(
                user_id,
                {"type": ITEM_TEXT, "text_item": {"text": chunks[index]}},
                context_token,
            )
            if on_progress is not None:
                on_progress(index + 2)
            if index + 1 < len(chunks):
                time.sleep(0.2)
        log(f"微信消息已发送 user={user_id} 分片={len(chunks)} 长度={len(text)}")
        return True

    def _send_message_item(
        self, user_id: str, item: dict[str, Any], context_token: str
    ) -> None:
        message = {
            "from_user_id": "",
            "to_user_id": user_id,
            "client_id": f"markbot-{uuid.uuid4().hex[:12]}",
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": [item],
        }
        if context_token:
            message["context_token"] = context_token
        self._post("ilink/bot/sendmessage", {"msg": message})

    # ---------------------------------------------------------------- 输入中
    def _typing_ticket(self, user_id: str, context_token: str) -> str:
        now = time.time()
        with self._lock:
            entry = self._typing_tickets.get(user_id)
        if entry and now < entry[1]:
            return entry[0]
        try:
            data = self._post(
                "ilink/bot/getconfig",
                {"ilink_user_id": user_id, "context_token": context_token or None},
            )
        except WeixinAPIError as exc:
            log(f"获取 typing_ticket 失败 user={user_id}: {exc}")
            with self._lock:
                self._typing_tickets[user_id] = ("", now + 60)
            return ""
        ticket = str(data.get("typing_ticket") or "")
        with self._lock:
            self._typing_tickets[user_id] = (ticket, now + TYPING_TICKET_TTL_S)
        return ticket

    def set_typing(self, user_id: str, typing: bool) -> None:
        if not self._settings.send_typing:
            return
        ticket = self._typing_ticket(user_id, self.context_token(user_id))
        if not ticket:
            return
        try:
            self._post(
                "ilink/bot/sendtyping",
                {
                    "ilink_user_id": user_id,
                    "typing_ticket": ticket,
                    "status": TYPING_STATUS_TYPING if typing else TYPING_STATUS_CANCEL,
                },
            )
        except WeixinAPIError as exc:
            log(f"发送输入状态失败 user={user_id}: {exc}")

    # ---------------------------------------------------------------- 媒体下载
    def _allowed_media_hosts(self) -> tuple[str, ...]:
        hosts = list(_MEDIA_HOST_SUFFIXES)
        for url in (self._settings.cdn_base_url, self._settings.base_url, self._base_url):
            host = urllib.parse.urlparse(url).hostname
            if host:
                hosts.append(host)
        return tuple(hosts)

    def download_media(
        self, typed_item: dict[str, Any], media_type: str, filename: str | None = None
    ) -> Path | None:
        media = typed_item.get("media")
        if not isinstance(media, dict):
            return None
        encrypt_query_param = str(media.get("encrypt_query_param") or "")
        full_url = str(media.get("full_url") or "").strip()
        if not encrypt_query_param and not full_url:
            return None
        aes_key = self._download_aes_key(typed_item, media, media_type)
        if media_type != "image" and not aes_key:
            log(f"微信 {media_type} 缺少 aes_key，跳过下载")
            return None
        candidates = [full_url] if full_url else []
        if encrypt_query_param:
            cdn_url = (
                f"{self._settings.cdn_base_url}/download"
                f"?encrypted_query_param={urllib.parse.quote(encrypt_query_param)}"
            )
            if cdn_url != full_url:
                candidates.append(cdn_url)
        data: bytes | None = None
        for url in candidates:
            # full_url 来自消息内容：只允许微信域名，防 SSRF；重定向同样校验
            if not download_url_allowed(url, self._allowed_media_hosts()):
                log(f"拒绝下载未允许域名的微信媒体: {urllib.parse.urlparse(url).hostname}")
                continue
            try:
                data, _headers, _final = urlopen_limited(
                    url,
                    timeout=60,
                    limit=MAX_DOWNLOAD_BYTES,
                    allowed_hosts=self._allowed_media_hosts(),
                )
                break
            except (OSError, urllib.error.URLError, PayloadTooLarge) as exc:
                log(f"下载微信媒体失败（尝试下一个地址）: {exc}")
        if not data:
            return None
        if aes_key:
            data = _decrypt_aes_ecb(data, aes_key)
        if len(data) > MAX_DOWNLOAD_BYTES:
            log(f"微信 {media_type} 解密后超过上限，放弃保存")
            return None
        target = self._media_path(media_type, filename)
        try:
            target.write_bytes(data)
        except OSError as exc:
            log(f"写入微信媒体失败 {target}: {exc}")
            return None
        prune_media_dir(self._settings.media_dir)
        log(f"已下载微信 {media_type} -> {target} ({len(data)} 字节)")
        return target

    @staticmethod
    def _download_aes_key(
        typed_item: dict[str, Any], media: dict[str, Any], media_type: str
    ) -> bytes | None:
        """图片的 aeskey 是 hex；其余类型的 media.aes_key 是 base64。"""
        raw_hex = str(typed_item.get("aeskey") or "")
        if raw_hex:
            try:
                return bytes.fromhex(raw_hex)
            except ValueError:
                return None
        encoded = str(media.get("aes_key") or "")
        if not encoded:
            return None
        try:
            return _parse_aes_key(encoded)
        except ValueError:
            log(f"微信 {media_type} 的 aes_key 无法解析")
            return None

    def _media_path(self, media_type: str, filename: str | None) -> Path:
        directory = self._settings.media_dir
        directory.mkdir(parents=True, exist_ok=True)
        suffix = {
            "image": ".jpg",
            "voice": ".silk",
            "video": ".mp4",
            "file": "",
        }.get(media_type, "")
        if filename:
            safe = re.sub(r"[^\w.\-()\u4e00-\u9fff]", "_", filename).strip("._") or "file"
            candidate = directory / safe
        else:
            candidate = directory / f"weixin-{media_type}-{uuid.uuid4().hex[:8]}{suffix}"
        if candidate.exists():
            candidate = candidate.with_name(
                f"{candidate.stem}-{uuid.uuid4().hex[:6]}{candidate.suffix}"
            )
        return candidate

    # ---------------------------------------------------------------- 媒体上传
    def send_media(self, user_id: str, path: Path, context_token: str) -> bool:
        """把本地文件加密上传到微信 CDN，再以图片/视频/语音/文件消息发出。"""
        validated = validate_outbound_media(
            path, media_roots_for(self._settings, markbot_home())
        )
        if validated is None:
            log(f"媒体不在出站白名单内或超限，跳过: {path}")
            return False
        path = validated
        raw = read_file_limited(path, outbound_limit(path))
        ext = path.suffix.lower()
        if ext in IMAGE_EXTS:
            upload_type, item_type, item_key = UPLOAD_MEDIA_IMAGE, ITEM_IMAGE, "image_item"
        elif ext in VIDEO_EXTS:
            upload_type, item_type, item_key = UPLOAD_MEDIA_VIDEO, ITEM_VIDEO, "video_item"
        elif ext in VOICE_EXTS:
            upload_type, item_type, item_key = UPLOAD_MEDIA_VOICE, ITEM_VOICE, "voice_item"
        else:
            upload_type, item_type, item_key = UPLOAD_MEDIA_FILE, ITEM_FILE, "file_item"

        aes_key_raw = os.urandom(16)
        aes_key_hex = aes_key_raw.hex()
        file_key = os.urandom(16).hex()
        padded_size = ((len(raw) + 1 + 15) // 16) * 16
        upload = self._post(
            "ilink/bot/getuploadurl",
            {
                "filekey": file_key,
                "media_type": upload_type,
                "to_user_id": user_id,
                "rawsize": len(raw),
                "rawfilemd5": hashlib.md5(raw).hexdigest(),
                "filesize": padded_size,
                "no_need_thumb": True,
                "aeskey": aes_key_hex,
            },
        )
        upload_full_url = str(upload.get("upload_full_url") or "").strip()
        upload_param = str(upload.get("upload_param") or "")
        if upload_full_url and download_url_allowed(
            upload_full_url, self._allowed_media_hosts()
        ):
            cdn_url = upload_full_url
        elif upload_param:
            cdn_url = (
                f"{self._settings.cdn_base_url}/upload"
                f"?encrypted_query_param={urllib.parse.quote(upload_param)}"
                f"&filekey={urllib.parse.quote(file_key)}"
            )
        else:
            raise RuntimeError("getuploadurl 没有返回上传地址")

        encrypted = _encrypt_aes_ecb(raw, aes_key_raw)
        request = urllib.request.Request(
            cdn_url,
            data=encrypted,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            read_limited(response, MAX_API_BYTES)
            download_param = response.headers.get("x-encrypted-param") or ""
        if not download_param:
            raise RuntimeError("CDN 上传响应缺少 x-encrypted-param")

        media_item: dict[str, Any] = {
            "media": {
                "encrypt_query_param": download_param,
                # 协议要求：aes_key 是 hex 字符串再 base64
                "aes_key": base64.b64encode(aes_key_hex.encode()).decode(),
                "encrypt_type": 1,
            }
        }
        if item_type == ITEM_IMAGE:
            media_item["mid_size"] = padded_size
        elif item_type == ITEM_VIDEO:
            media_item["video_size"] = padded_size
        elif item_type == ITEM_FILE:
            media_item["file_name"] = path.name
            media_item["len"] = str(len(raw))

        self._send_message_item(
            user_id, {"type": item_type, item_key: media_item}, context_token
        )
        log(f"微信媒体已发送 user={user_id} type={item_type} path={path}")
        return True

    def send_answer(
        self,
        user_id: str,
        text: str,
        media: list[str] | None = None,
        *,
        progress: int = 0,
        on_progress=None,
        session_id: str | None = None,
    ) -> bool:
        """先逐条发媒体（失败不拖累文本），再发去掉本地路径 Markdown 的文本。

        progress：0=未发送，1=媒体阶段完成，>1 已送达 progress-1 个文本
        分片；发件箱重试时从进度续发，不重发已送达分片。
        """
        roots = media_roots_for(self._settings, markbot_home(), session_id=session_id)
        valid_media = [
            str(path)
            for raw in (media or [])
            if (path := validate_outbound_media(raw, roots)) is not None
        ]
        sent: list[str] = []
        if progress >= 1:
            sent = valid_media
        else:
            context_token = self._refresh_context_token(
                user_id, self.context_token(user_id)
            )
            for raw in valid_media:
                path = Path(raw)
                try:
                    if context_token and self.send_media(user_id, path, context_token):
                        sent.append(str(path.resolve()))
                except Exception as exc:  # noqa: BLE001 - 单个媒体失败不影响文本
                    log(f"发送微信媒体失败 path={path}: {exc}")
            if on_progress is not None:
                on_progress(1)
        text = (text or "").strip()
        if sent:
            stripped = strip_local_media_markdown(text, only=sent)
            if stripped != text:
                log(f"文本已剔除已发送的媒体引用 user={user_id} 数量={len(sent)}")
            text = stripped
        if not text:
            return True
        return self.send_text(
            user_id, text, progress=max(progress, 1), on_progress=on_progress
        )

    # ---------------------------------------------------------------- 语音转写
    def transcribe(self, path: Path) -> str:
        """调用 OpenAI 兼容的 /audio/transcriptions；未启用或失败返回空串。"""
        settings = self._settings
        if not settings.transcribe_enabled or not settings.transcribe_api_base:
            return ""
        try:
            if path.stat().st_size > max(1, settings.transcribe_max_upload_mb) * 1024 * 1024:
                log(f"语音超过转写上限，跳过: {path}")
                return ""
        except OSError:
            return ""
        endpoint = settings.transcribe_api_base
        if not endpoint.endswith("/audio/transcriptions"):
            endpoint = endpoint.rstrip("/") + "/audio/transcriptions"
        fields = {"model": settings.transcribe_model}
        if settings.transcribe_language:
            fields["language"] = settings.transcribe_language
        body, content_type = _multipart_body(fields, "file", path)
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Authorization": f"Bearer {settings.transcribe_api_key}",
                "Content-Type": content_type,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = read_limited(response, MAX_API_BYTES).decode("utf-8", "replace")
        except (OSError, urllib.error.URLError) as exc:
            log(f"微信语音转写失败: {exc}")
            return ""
        try:
            payload = json.loads(raw)
        except ValueError:
            log(f"语音转写响应不是合法 JSON: {_preview(raw, 200)}")
            return ""
        text = payload.get("text") if isinstance(payload, dict) else ""
        return text.strip() if isinstance(text, str) else ""


# ---------------------------------------------------------------- AES-128-ECB
def _parse_aes_key(aes_key_b64: str) -> bytes:
    """支持两种编码：base64(16 字节原文) 与 base64(32 位 hex 字符串)。"""
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32 and re.fullmatch(rb"[0-9a-fA-F]{32}", decoded):
        return bytes.fromhex(decoded.decode("ascii"))
    raise ValueError(f"aes_key 解码后应为 16 字节或 32 位 hex，实际 {len(decoded)} 字节")


def _cipher():
    """返回 (encrypt, decrypt) 两个函数；没装加密库时返回 None。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        def _run(key: bytes, data: bytes, *, encrypt: bool) -> bytes:
            cipher = Cipher(algorithms.AES(key), modes.ECB())
            worker = cipher.encryptor() if encrypt else cipher.decryptor()
            return worker.update(data) + worker.finalize()

        return _run
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # pyright: ignore[reportMissingModuleSource]

        def _run_legacy(key: bytes, data: bytes, *, encrypt: bool) -> bytes:
            cipher = AES.new(key, AES.MODE_ECB)
            return cipher.encrypt(data) if encrypt else cipher.decrypt(data)

        return _run_legacy
    except ImportError:
        return None


def _pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
    if not data or len(data) % block_size != 0:
        return data
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_size:
        return data
    if data[-pad_len:] != bytes([pad_len]) * pad_len:
        return data
    return data[:-pad_len]


def _encrypt_aes_ecb(data: bytes, key: bytes) -> bytes:
    runner = _cipher()
    if runner is None:
        raise RuntimeError("缺少加密库：pip install cryptography（或 pycryptodome）")
    pad_len = 16 - len(data) % 16
    padded = data + bytes([pad_len]) * pad_len
    return runner(key, padded, encrypt=True)


def _decrypt_aes_ecb(data: bytes, key: bytes) -> bytes:
    runner = _cipher()
    if runner is None:
        log("缺少加密库，微信媒体按原始字节保存：pip install cryptography")
        return data
    return _pkcs7_unpad(runner(key, data, encrypt=False))


# ---------------------------------------------------------------- multipart
def _multipart_body(
    fields: dict[str, str], file_field: str, path: Path
) -> tuple[bytes, str]:
    """multipart/form-data（实现见 _shared，文件限长读入）。"""
    return multipart_body(
        fields, file_field, path, max_bytes=outbound_limit(path), guess_mime=False
    )
