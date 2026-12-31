"""飞书 / 微信渠道共享逻辑：出站媒体白名单、限长读写、下载域名校验、
日志预览开关、飞书 webhook 签名、收件箱入队与 SQLite 存储基类。

两个渠道是独立进程、各自把本目录的父目录（channels/）加进 sys.path 后
``from _shared import ...``。这里不 import 任何渠道模块，也不 import markbot
（home 由调用方传入），避免循环依赖。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 限额
MAX_OUTBOUND_BYTES = 30 * 1024 * 1024
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024
MAX_API_BYTES = 8 * 1024 * 1024
MAX_MARKBOT_BYTES = 16 * 1024 * 1024
MAX_WEBHOOK_BYTES = 1024 * 1024
MEDIA_DIR_QUOTA_BYTES = 512 * 1024 * 1024
MEDIA_DIR_MAX_AGE_S = 30 * 86400
_CHUNK = 64 * 1024

IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tiff", ".tif", ".svg",
}
AUDIO_EXTS = {".opus", ".ogg", ".oga", ".mp3", ".wav", ".amr", ".silk", ".m4a", ".aac", ".flac"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv"}
FILE_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".md", ".csv", ".json", ".zip",
}
ALLOWED_MEDIA_EXTS = IMAGE_EXTS | AUDIO_EXTS | VIDEO_EXTS | FILE_EXTS


# ---------------------------------------------------------------- 配置小工具
def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def secret_ref(value: Any) -> str:
    """``env:NAME`` 从环境变量读取，其余原样返回。"""
    text = "" if value is None else str(value)
    if text.startswith("env:"):
        return os.environ.get(text[4:].strip(), "")
    return text


def string_list(value: Any) -> tuple[str, ...]:
    """allow_from 既支持 TOML 数组，也支持逗号分隔字符串。"""
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        return ()
    return tuple(item.strip() for item in items if item.strip())


def is_allowed(allow_from: Sequence[str], *ids: str) -> bool:
    """严格白名单：allow_from 为空一律拒绝（调用方决定是否另行放宽）。"""
    if not allow_from:
        return False
    return any(bool(item) and item in allow_from for item in ids)


# ---------------------------------------------------------------- 通知门控
# 与 markbot.cron.notify 同口径（渠道是独立进程、不能 import markbot）：
# NO_REPLY 不投递、内容指纹去重、免打扰时段延迟（outbox next_at）、
# urgent 穿透免打扰。发送侧（cron/server）已先过一道门控，这里是
# 渠道侧第二道防线；普通回复（proactive=False）只受 NO_REPLY 约定，
# 不被去重/免打扰误伤。
_NO_REPLY_TOKENS = frozenset(
    {"NO_REPLY", "NO_REPLY.", "<NO_REPLY>", "[NO_REPLY]", "[[NO_REPLY]]"}
)


def is_no_reply(text: str) -> bool:
    stripped = str(text or "").strip()
    return not stripped or stripped.upper() in _NO_REPLY_TOKENS


def notify_fingerprint(chat_id: str, text: str) -> str:
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    return hashlib.sha256(f"{chat_id}\0{normalized}".encode()).hexdigest()


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(value or "").strip())
    return (int(match.group(1)), int(match.group(2))) if match else None


def quiet_until_ts(
    quiet_start: str, quiet_end: str, now: float | None = None
) -> float | None:
    """当前在免打扰时段内时返回时段结束的 epoch 秒，否则 None（可跨夜）。"""
    start, end = _parse_hhmm(quiet_start), _parse_hhmm(quiet_end)
    if start is None or end is None or start == end:
        return None
    current = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
    minutes = current.hour * 60 + current.minute
    start_m, end_m = start[0] * 60 + start[1], end[0] * 60 + end[1]
    inside = (
        start_m <= minutes < end_m
        if start_m < end_m
        else minutes >= start_m or minutes < end_m
    )
    if not inside:
        return None
    until = current.replace(hour=end[0], minute=end[1], second=0, microsecond=0)
    if until <= current:
        until += timedelta(days=1)
    return until.timestamp()


def notify_gate_settings() -> tuple[str, str, float]:
    """渠道侧门控配置经环境变量注入（gateway 启动时从 [notify] 透传）。

    MARKBOT_NOTIFY_QUIET_START / _QUIET_END（HH:MM）、
    MARKBOT_NOTIFY_DEDUPE_WINDOW_S（秒，默认 3600，0 关闭）。
    """
    try:
        window = float(os.environ.get("MARKBOT_NOTIFY_DEDUPE_WINDOW_S") or 3600)
    except ValueError:
        window = 3600.0
    return (
        os.environ.get("MARKBOT_NOTIFY_QUIET_START", "").strip(),
        os.environ.get("MARKBOT_NOTIFY_QUIET_END", "").strip(),
        max(0.0, window),
    )


# ---------------------------------------------------------------- 日志预览
def log_content_enabled() -> bool:
    return os.environ.get("MARKBOT_LOG_CONTENT_PREVIEW", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def content_preview(text: str, limit: int = 60) -> str:
    """默认不把消息/回复/响应体内容写进日志，只记长度。

    需要排查时显式设置 ``MARKBOT_LOG_CONTENT_PREVIEW=1`` 才输出预览。
    """
    flat = re.sub(r"\s+", " ", text or "").strip()
    if not log_content_enabled():
        return f"<已隐藏 {len(flat)}字>"
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}…(共{len(flat)}字)"


def failure_text(exc: Exception, elapsed: float) -> str:
    detail = str(exc).strip()
    if isinstance(exc, TimeoutError) or "timed out" in detail.lower():
        return (
            f"处理失败：模型服务响应超时（已等待 {elapsed:.0f} 秒）。\n"
            "请检查模型服务是否可用，详情见服务端日志。"
        )
    if not detail:
        return f"处理失败：{type(exc).__name__}"
    return f"处理失败：{type(exc).__name__}: {detail}"


# ---------------------------------------------------------------- 出站媒体白名单
def project_roots(home: Path, config_projects: Any = None) -> list[Path]:
    """已登记项目目录：``<home>/projects.json`` + config 的 ``[projects]``。"""
    raw: dict[str, Any] = {}
    registry = Path(home) / "projects.json"
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
        for name, entry in (data.get("projects") or {}).items():
            raw[str(name)] = entry.get("path") if isinstance(entry, dict) else entry
    except (OSError, ValueError, AttributeError):
        pass
    if isinstance(config_projects, Mapping):
        raw.update({str(k): v for k, v in config_projects.items()})
    roots: list[Path] = []
    for value in raw.values():
        if isinstance(value, str) and value.strip():
            roots.append(Path(value).expanduser())
    return roots


def session_scratch_root(home: Path, session_id: str | None) -> Path | None:
    """单个会话可出站的 scratch 目录：``<home>/sessions/<sid>/scratch``。

    只接受合法目录名且解析后仍位于 ``<home>/sessions/<sid>/scratch`` 的目录，
    符号链接逃逸或路径穿越一律拒绝；不整体放开 ``sessions/``。
    """
    text = str(session_id or "")
    if (
        not text.strip()
        or text != text.strip()
        or ".." in text
        or "/" in text
        or "\\" in text
        or "\x00" in text
        or text in {".", ".."}
    ):
        return None
    sessions = Path(home) / "sessions"
    candidate = sessions / text / "scratch"
    try:
        if not candidate.is_dir():
            return None
        sessions_resolved = sessions.resolve()
        resolved = candidate.resolve()
        rel = resolved.relative_to(sessions_resolved)
    except (OSError, ValueError):
        return None
    if len(rel.parts) != 2 or rel.parts[0] != text or rel.parts[1] != "scratch":
        return None
    return resolved


def default_media_roots(
    home: Path,
    media_dir: Path | None = None,
    *,
    config_projects: Any = None,
    extra: Iterable[Any] = (),
    session_id: str | None = None,
) -> tuple[Path, ...]:
    """出站媒体允许目录：media_dir + workspace + media + 项目 + 本会话 scratch。"""
    candidates: list[Path] = []
    if media_dir is not None:
        candidates.append(Path(media_dir).expanduser())
    candidates += [Path(home) / "workspace", Path(home) / "media"]
    candidates += project_roots(Path(home), config_projects)
    scratch = session_scratch_root(Path(home), session_id)
    if scratch is not None:
        candidates.append(scratch)
    candidates += [Path(str(item)).expanduser() for item in extra if str(item).strip()]
    roots: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def media_roots_for(
    settings: Any, home: Path, *, session_id: str | None = None
) -> tuple[Path, ...]:
    configured = getattr(settings, "media_roots", ()) or ()
    if configured:
        return default_media_roots(
            home,
            getattr(settings, "media_dir", None),
            extra=configured,
            session_id=session_id,
        )
    return default_media_roots(
        home, getattr(settings, "media_dir", None), session_id=session_id
    )


def outbound_limit(path: Path) -> int:
    return MAX_IMAGE_BYTES if path.suffix.lower() in IMAGE_EXTS else MAX_OUTBOUND_BYTES


def validate_outbound_media(
    raw: str | Path, roots: Sequence[Path], *, max_bytes: int | None = None
) -> Path | None:
    """校验一个待发送的本地文件：扩展名白名单 + 大小上限 + 必须落在允许目录内。

    路径先 ``resolve()`` 再比对，符号链接指向允许目录之外会被拒绝。
    """
    try:
        path = Path(str(raw)).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if path.suffix.lower() not in ALLOWED_MEDIA_EXTS:
        return None
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0 or size > (max_bytes if max_bytes is not None else outbound_limit(path)):
        return None
    for root in roots:
        try:
            if path.is_relative_to(Path(root).expanduser().resolve()):
                return path
        except (OSError, RuntimeError):
            continue
    return None


def filter_outbound_media(paths: Iterable[str], roots: Sequence[Path]) -> list[str]:
    out: list[str] = []
    for raw in paths:
        path = validate_outbound_media(raw, roots)
        if path is not None and str(path) not in out:
            out.append(str(path))
    return out


_LOCAL_MEDIA_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
_CODE_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]*`")


def resolve_local_media(
    raw: str, roots: Sequence[Path] | None, *, home: Path
) -> Path | None:
    """Markdown 链接目标 -> 本地文件。

    ``roots`` 给定时按出站白名单校验（提取发送用）；``roots=None`` 时只要求
    文件存在（剥离 Markdown 引用用，避免把本地路径原样发给用户）。
    """
    raw = raw.strip().strip("<>")
    if raw.startswith(("http://", "https://", "data:")):
        return None
    raw = urllib.parse.unquote(raw[len("file://"):] if raw.startswith("file://") else raw)
    candidate = Path(raw).expanduser()
    candidates = [candidate]
    if not candidate.is_absolute():
        candidates = [Path.cwd() / candidate, Path(home) / candidate]
        candidates += [Path(root) / candidate for root in (roots or ())]
    for path in candidates:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if roots is None:
            try:
                return path.resolve()
            except OSError:
                continue
        validated = validate_outbound_media(path, roots)
        if validated is not None:
            return validated
    return None


def iter_local_media_refs(text: str, roots: Sequence[Path] | None, *, home: Path):
    if not text:
        return
    code_spans = [(m.start(), m.end()) for m in _CODE_SPAN_RE.finditer(text)]
    for match in _LOCAL_MEDIA_RE.finditer(text):
        if any(start <= match.start() < end for start, end in code_spans):
            continue
        path = resolve_local_media(match.group(1), roots, home=home)
        if path is not None:
            yield match, path


def extract_local_media(
    text: str, roots: Sequence[Path] | None = None, *, home: Path
) -> list[str]:
    """从回复 Markdown 里提取允许发送的本地媒体（默认根目录见 default_media_roots）。"""
    effective = default_media_roots(home) if roots is None else roots
    found: list[str] = []
    for _match, path in iter_local_media_refs(text, effective, home=home):
        if str(path) not in found:
            found.append(str(path))
    return found


def strip_local_media_markdown(
    text: str, *, only: Iterable[str] | None = None, home: Path
) -> str:
    """删除已作为媒体单独发送的本地引用；``only`` 限定只删这些路径。"""
    if not text:
        return text
    keep = None if only is None else {str(Path(item).resolve()) for item in only}
    targets = [
        match
        for match, path in iter_local_media_refs(text, None, home=home)
        if keep is None or str(path) in keep
    ]
    for match in reversed(targets):
        start, end = match.start(), match.end()
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", end)
        if line_end == -1:
            line_end = len(text)
        before, after = text[line_start:start], text[end:line_end]
        if not before.strip() and not after.strip():
            cut_end = line_end + 1 if line_end < len(text) else line_end
            prefix, suffix = text[:line_start], text[cut_end:]
            if prefix.endswith("\n") and suffix.startswith("\n"):
                suffix = suffix[1:]
            text = prefix + suffix
        else:
            text = text[:start] + text[end:]
    return text


# ---------------------------------------------------------------- 限长读写 / 下载
class PayloadTooLarge(ValueError):
    pass


def read_limited(stream: Any, limit: int) -> bytes:
    """流式限长读：超过 limit 立即放弃，不把整个响应读进内存。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(min(_CHUNK, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise PayloadTooLarge(f"响应超过上限 {limit} 字节")
        chunks.append(chunk)
    return b"".join(chunks)


def read_file_limited(path: Path, limit: int) -> bytes:
    with open(path, "rb") as handle:
        return read_limited(handle, limit)


def host_matches(host: str, allowed: Iterable[str]) -> bool:
    """allowed 条目：精确主机名，或 ``.example.com`` 形式的后缀。"""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False
    for entry in allowed:
        rule = str(entry).strip().lower().rstrip(".")
        if not rule:
            continue
        if rule.startswith("."):
            if host == rule[1:] or host.endswith(rule):
                return True
        elif host == rule:
            return True
    return False


def download_url_allowed(url: str, allowed_hosts: Iterable[str]) -> bool:
    """媒体下载只允许 https（回环 http 除外）+ 域名白名单，防 SSRF。"""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return host_matches(host, allowed_hosts)
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return True
    return False


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: Iterable[str]) -> None:
        self._allowed = tuple(allowed_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not download_url_allowed(newurl, self._allowed):
            raise urllib.error.URLError(f"重定向到未允许的域名: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urlopen_limited(
    request: str | urllib.request.Request,
    *,
    timeout: float,
    limit: int,
    allowed_hosts: Iterable[str] | None = None,
) -> tuple[bytes, Any, str]:
    """打开 URL 并限长读完；allowed_hosts 给定时校验初始 URL 与每次重定向。"""
    url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
    opener = None
    if allowed_hosts is not None:
        if not download_url_allowed(url, allowed_hosts):
            raise urllib.error.URLError(f"未允许的下载域名: {urllib.parse.urlparse(url).hostname}")
        opener = urllib.request.build_opener(_CheckedRedirect(allowed_hosts))
    open_fn = opener.open if opener is not None else urllib.request.urlopen
    with open_fn(request, timeout=timeout) as response:
        return read_limited(response, limit), response.headers, response.geturl()


def prune_media_dir(
    directory: Path,
    *,
    max_total_bytes: int = MEDIA_DIR_QUOTA_BYTES,
    max_age_s: float = MEDIA_DIR_MAX_AGE_S,
    min_age_s: float = 3600,
    now: float | None = None,
) -> int:
    """媒体目录配额清理：先删超龄文件，总量仍超配额时按最旧优先删。

    只动普通文件（不跟随符号链接），且不删最近 ``min_age_s`` 内的文件，
    避免把刚下载、agent 还没读的入站媒体删掉。
    """
    directory = Path(directory)
    if not directory.is_dir():
        return 0
    current = time.time() if now is None else now
    entries: list[tuple[float, int, Path]] = []
    for path in directory.rglob("*"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, path))
    removed = 0
    total = sum(size for _mtime, size, _path in entries)
    entries.sort()
    for mtime, size, path in entries:
        age = current - mtime
        if age < min_age_s:
            continue
        if age <= max_age_s and total <= max_total_bytes:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed += 1
        total -= size
    return removed


def multipart_body(
    fields: Mapping[str, str],
    file_field: str,
    file_path: Path,
    *,
    max_bytes: int = MAX_OUTBOUND_BYTES,
    guess_mime: bool = True,
) -> tuple[bytes, str]:
    """multipart/form-data；文件部分限长流式读入，超限抛 PayloadTooLarge。"""
    boundary = f"----markbot{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        if not value:
            continue
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )
    mime = (
        (mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")
        if guess_mime
        else "application/octet-stream"
    )
    filename = file_path.name.replace('"', "_")
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
    )
    chunks.append(read_file_limited(file_path, max_bytes))
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------- 飞书 webhook 签名
def verify_feishu_signature(
    encrypt_key: str,
    timestamp: str,
    nonce: str,
    body: bytes,
    signature: str,
    *,
    now: float | None = None,
    max_skew_s: float = 300,
) -> bool:
    """X-Lark-Signature = sha256(timestamp + nonce + encrypt_key + raw_body)。"""
    if not encrypt_key or not timestamp or not nonce or not signature:
        return False
    try:
        stamp = float(timestamp)
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - stamp) > max_skew_s:
        return False
    digest = hashlib.sha256(
        timestamp.encode() + nonce.encode() + encrypt_key.encode() + body
    ).hexdigest()
    return hmac.compare_digest(digest, signature.strip().lower())


# ---------------------------------------------------------------- 收件箱入队
def fallback_inbox_key(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return f"hash:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"


def enqueue_inbox(
    *,
    store: Any,
    queues: Sequence[queue.Queue],
    shard: int,
    key: str,
    item: dict[str, Any],
    queued: set[str],
    queued_lock: threading.Lock,
) -> str:
    """先落库再入队；返回 queued / deferred（队列满，保持 received）/ duplicate。

    重复投递时若旧记录仍是 received 且不在内存队列里，重新尝试入队。
    ``queued`` 在落库前先占位，避免 outbox 重试线程把刚落库的行当成滞留项重复入队。
    """
    with queued_lock:
        if key in queued:
            return "duplicate"
        queued.add(key)
    try:
        if not store.inbox_add(key, json.dumps(item, ensure_ascii=False)):
            existing = store.inbox_get(key) if hasattr(store, "inbox_get") else None
            if not existing or existing.get("state") != "received":
                with queued_lock:
                    queued.discard(key)
                return "duplicate"
        item = {**item, "_inbox": key}
        try:
            queues[shard].put_nowait(item)
        except queue.Full:
            with queued_lock:
                queued.discard(key)
            return "deferred"
    except BaseException:
        with queued_lock:
            queued.discard(key)
        raise
    return "queued"


def retry_received(
    *,
    store: Any,
    queues: Sequence[queue.Queue],
    shard_of: Callable[[dict[str, Any]], int],
    queued: set[str],
    queued_lock: threading.Lock,
    limit: int = 100,
) -> int:
    """把队列满时滞留在 received 的消息重新入队；返回本次入队数。"""
    moved = 0
    for row in store.inbox_received(limit=limit):
        key = row["key"]
        with queued_lock:
            if key in queued:
                continue
            queued.add(key)
        try:
            item = json.loads(row["payload"])
        except ValueError:
            with queued_lock:
                queued.discard(key)
            store.inbox_mark(key, "failed", "payload 不可解析")
            continue
        if not isinstance(item, dict):
            with queued_lock:
                queued.discard(key)
            store.inbox_mark(key, "failed", "payload 不是对象")
            continue
        item["_inbox"] = key
        item["_replay"] = True
        try:
            queues[shard_of(item)].put_nowait(item)
        except queue.Full:
            with queued_lock:
                queued.discard(key)
            break
        moved += 1
    return moved


# ---------------------------------------------------------------- SQLite 存储基类
class ChannelStore:
    """两渠道共用的 SQLite 存储：去重、会话、授权、项目、收件箱、发件箱。

    发件箱带 ``progress``（分片进度）：0=未发送，1=媒体阶段完成，
    >1 表示已成功发送 progress-1 个文本分片；重试时从进度处续发，
    不重发已送达的分片。``topic_reply`` 为真时额外保存飞书的话题回复位。
    """

    def __init__(self, path: Path, *, topic_reply: bool = False) -> None:
        self._topic_reply = topic_reply
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        for statement in (
            "CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, seen_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS sessions ("
            "chat_key TEXT PRIMARY KEY, session_id TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS grants ("
            "chat_key TEXT NOT NULL, program TEXT NOT NULL, created_at TEXT NOT NULL, "
            "PRIMARY KEY (chat_key, program))",
            "CREATE TABLE IF NOT EXISTS chat_projects ("
            "chat_key TEXT PRIMARY KEY, project TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS inbox ("
            "key TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, task_id TEXT, error TEXT, "
            "created_at REAL NOT NULL, updated_at REAL NOT NULL)",
            "CREATE TABLE IF NOT EXISTS outbox ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, text TEXT NOT NULL, "
            "state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL, "
            "error TEXT, created_at REAL NOT NULL, reply_to TEXT, "
            "reply_in_thread INTEGER NOT NULL DEFAULT 0, "
            "progress INTEGER NOT NULL DEFAULT 0, session_id TEXT)",
        ):
            self._conn.execute(statement)
        self._migrate_outbox()
        self._conn.commit()

    def _migrate_outbox(self) -> None:
        columns = {
            str(row[1]) for row in self._conn.execute("PRAGMA table_info(outbox)").fetchall()
        }
        for column, ddl in (
            ("reply_to", "ALTER TABLE outbox ADD COLUMN reply_to TEXT"),
            ("reply_in_thread",
             "ALTER TABLE outbox ADD COLUMN reply_in_thread INTEGER NOT NULL DEFAULT 0"),
            ("progress", "ALTER TABLE outbox ADD COLUMN progress INTEGER NOT NULL DEFAULT 0"),
            ("priority", "ALTER TABLE outbox ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'"),
            ("fingerprint", "ALTER TABLE outbox ADD COLUMN fingerprint TEXT"),
            ("session_id", "ALTER TABLE outbox ADD COLUMN session_id TEXT"),
        ):
            if column not in columns:
                self._conn.execute(ddl)

    # ------------------------------------------------------------ 去重
    def first_seen(self, key: str) -> bool:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO seen(key, seen_at) VALUES (?, ?)", (key, now)
            )
            self._conn.commit()
            return cursor.rowcount == 1

    # ------------------------------------------------------------ 会话 / 项目 / 授权
    def get_session(self, chat_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM sessions WHERE chat_key = ?", (chat_key,)
            ).fetchone()
        return row[0] if row else None

    def set_session(self, chat_key: str, session_id: str) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions(chat_key, session_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_key) DO UPDATE SET session_id = excluded.session_id, "
                "updated_at = excluded.updated_at",
                (chat_key, session_id, now),
            )
            self._conn.commit()

    def clear_session(self, chat_key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE chat_key = ?", (chat_key,))
            self._conn.commit()

    def get_project(self, chat_key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT project FROM chat_projects WHERE chat_key = ?", (chat_key,)
            ).fetchone()
        return row[0] if row else None

    def set_project(self, chat_key: str, project: str | None) -> None:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self._lock:
            if project:
                self._conn.execute(
                    "INSERT INTO chat_projects(chat_key, project, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(chat_key) DO UPDATE SET project = excluded.project, "
                    "updated_at = excluded.updated_at",
                    (chat_key, project, now),
                )
            else:
                self._conn.execute(
                    "DELETE FROM chat_projects WHERE chat_key = ?", (chat_key,)
                )
            self._conn.commit()

    def add_grants(self, chat_key: str, programs: list[str]) -> list[str]:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        added: list[str] = []
        with self._lock:
            for program in programs:
                name = program.strip().lower()
                if not name:
                    continue
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO grants(chat_key, program, created_at) VALUES (?, ?, ?)",
                    (chat_key, name, now),
                )
                if cursor.rowcount == 1:
                    added.append(name)
            self._conn.commit()
        return added

    def list_grants(self, chat_key: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT program FROM grants WHERE chat_key = ? ORDER BY program", (chat_key,)
            ).fetchall()
        return [row[0] for row in rows]

    def remove_grants(self, chat_key: str, programs: list[str] | None = None) -> None:
        with self._lock:
            if programs:
                for program in programs:
                    self._conn.execute(
                        "DELETE FROM grants WHERE chat_key = ? AND program = ?",
                        (chat_key, program.strip().lower()),
                    )
            else:
                self._conn.execute("DELETE FROM grants WHERE chat_key = ?", (chat_key,))
            self._conn.commit()

    # ------------------------------------------------------------ 收件箱
    def inbox_add(self, key: str, payload: str) -> bool:
        now = time.time()
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO inbox(key, payload, state, attempts, created_at, updated_at) "
                "VALUES (?, ?, 'received', 0, ?, ?)",
                (key, payload, now, now),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def inbox_mark(self, key: str, state: str, error: str | None = None) -> None:
        bump = 1 if state == "processing" else 0
        with self._lock:
            self._conn.execute(
                "UPDATE inbox SET state = ?, error = ?, attempts = attempts + ?, updated_at = ? "
                "WHERE key = ?",
                (state, error, bump, time.time(), key),
            )
            self._conn.commit()

    def inbox_claim(self, key: str) -> bool:
        """原子领取一条 received 消息（received -> processing 并计数）。

        同一条目即使被重复塞进内存队列，也只有一个工作线程能领取成功；
        已处理完（done/failed/handed_off）或仍由别的线程处理时返回 False。
        """
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE inbox SET state = 'processing', attempts = attempts + 1, updated_at = ? "
                "WHERE key = ? AND state = 'received'",
                (time.time(), key),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def inbox_set_task(self, key: str, task_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE inbox SET task_id = ?, updated_at = ? WHERE key = ?",
                (task_id, time.time(), key),
            )
            self._conn.commit()

    def inbox_get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key, payload, state, attempts, task_id, error FROM inbox WHERE key = ?",
                (key,),
            ).fetchone()
        return _inbox_row(row) if row else None

    def _inbox_rows(self, states: tuple[str, ...], max_age_s: float, limit: int) -> list[dict[str, Any]]:
        cutoff = time.time() - max_age_s
        marks = ",".join("?" for _ in states)
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, payload, state, attempts, task_id, error FROM inbox "
                f"WHERE state IN ({marks}) AND created_at >= ? ORDER BY created_at LIMIT ?",
                (*states, cutoff, limit),
            ).fetchall()
        return [_inbox_row(row) for row in rows]

    def inbox_pending(self, max_age_s: float = 86400) -> list[dict[str, Any]]:
        return self._inbox_rows(("received", "processing"), max_age_s, 10000)

    def inbox_received(self, *, limit: int = 100, max_age_s: float = 7 * 86400) -> list[dict[str, Any]]:
        """仍停在 received（尚未被工作线程领取）的条目，队列满重试用。"""
        return self._inbox_rows(("received",), max_age_s, limit)

    # ------------------------------------------------------------ 发件箱
    def outbox_add(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        reply_in_thread: bool = False,
        lease_s: float = 60,
        proactive: bool = False,
        priority: str = "normal",
        quiet_start: str | None = None,
        quiet_end: str | None = None,
        dedupe_window_s: float | None = None,
        now: float | None = None,
        session_id: str | None = None,
    ) -> int:
        """登记一条待发送消息；返回 outbox id，0 表示被通知门控抑制。

        普通回复（proactive=False）状态 sending（带租约：调用方马上尝试
        发送），只受 NO_REPLY 约定。主动消息（proactive=True）额外过
        门控：窗口内相同内容指纹去重（返回 0）、免打扰时段延迟
        （state=pending，next_at=时段结束，outbox_worker 到点刷出），
        priority=urgent 穿透免打扰。调用方拿到 0 或 pending 时不应
        立即直发（见模块头门控说明）。
        """
        if is_no_reply(text):
            return 0
        moment = time.time() if now is None else now
        priority = priority if priority in ("low", "normal", "urgent") else "normal"
        digest = notify_fingerprint(chat_id, text)
        state, next_at = "sending", moment + lease_s
        if proactive:
            env_start, env_end, env_window = notify_gate_settings()
            window = env_window if dedupe_window_s is None else dedupe_window_s
            with self._lock:
                if window > 0:
                    row = self._conn.execute(
                        "SELECT created_at FROM outbox WHERE fingerprint = ? "
                        "AND state IN ('pending', 'sending', 'sent') "
                        "ORDER BY created_at DESC LIMIT 1",
                        (digest,),
                    ).fetchone()
                    if row and moment - float(row[0]) < window:
                        return 0
            if priority != "urgent":
                until = quiet_until_ts(
                    env_start if quiet_start is None else quiet_start,
                    env_end if quiet_end is None else quiet_end,
                    moment,
                )
                if until is not None:
                    state, next_at = "pending", until
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO outbox(chat_id, text, state, attempts, next_at, created_at, "
                "reply_to, reply_in_thread, progress, priority, fingerprint, session_id) "
                "VALUES (?, ?, ?, 0, ?, ?, ?, ?, 0, ?, ?, ?)",
                (
                    chat_id, text, state, next_at, moment, reply_to,
                    int(reply_in_thread), priority, digest, session_id or None,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def outbox_due(self, *, limit: int = 20, lease_s: float = 60) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, chat_id, text, attempts, reply_to, reply_in_thread, progress, "
                "session_id FROM outbox WHERE state IN ('pending', 'sending') AND next_at <= ? "
                "ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "UPDATE outbox SET state = 'sending', next_at = ? WHERE id = ?",
                    (now + lease_s, row[0]),
                )
            self._conn.commit()
        return [
            {
                "id": row[0], "chat_id": row[1], "text": row[2], "attempts": row[3],
                "reply_to": row[4] or None, "reply_in_thread": bool(row[5]),
                "progress": int(row[6] or 0), "session_id": row[7] or None,
            }
            for row in rows
        ]

    def outbox_progress(self, item_id: int, progress: int) -> None:
        """记录分片进度（只增不减），重试时跳过已送达的分片。"""
        with self._lock:
            self._conn.execute(
                "UPDATE outbox SET progress = MAX(progress, ?) WHERE id = ?",
                (int(progress), item_id),
            )
            self._conn.commit()

    def outbox_get(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, chat_id, text, state, attempts, reply_to, reply_in_thread, "
                "progress, error, session_id FROM outbox WHERE id = ?",
                (item_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row[0], "chat_id": row[1], "text": row[2], "state": row[3],
            "attempts": row[4], "reply_to": row[5] or None,
            "reply_in_thread": bool(row[6]), "progress": int(row[7] or 0), "error": row[8],
            "session_id": row[9] or None,
        }

    def outbox_result(
        self, item_id: int, ok: bool, *, error: str = "", max_attempts: int = 8,
        base_backoff_s: float = 5.0,
    ) -> str:
        """记录一次发送结果；返回新状态（sent / pending / dead）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts FROM outbox WHERE id = ?", (item_id,)
            ).fetchone()
            attempts = (int(row[0]) if row else 0) + 1
            if ok:
                state, next_at = "sent", time.time()
            elif attempts >= max_attempts:
                state, next_at = "dead", time.time()
            else:
                state = "pending"
                next_at = time.time() + min(1800.0, base_backoff_s * (2 ** (attempts - 1)))
            self._conn.execute(
                "UPDATE outbox SET state = ?, attempts = ?, next_at = ?, error = ? WHERE id = ?",
                (state, attempts, next_at, error[:500] or None, item_id),
            )
            self._conn.commit()
        return state

    def outbox_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) FROM outbox GROUP BY state"
            ).fetchall()
        return {str(state): int(count) for state, count in rows}

    def prune_seen(self, days: int = 7) -> None:
        cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat(
            timespec="seconds"
        )
        old = time.time() - days * 86400
        with self._lock:
            self._conn.execute("DELETE FROM seen WHERE seen_at < ?", (cutoff,))
            self._conn.execute(
                "DELETE FROM inbox WHERE updated_at < ? AND state NOT IN ('received', 'processing')",
                (old,),
            )
            self._conn.execute(
                "DELETE FROM outbox WHERE created_at < ? AND state IN ('sent', 'dead')", (old,)
            )
            self._conn.commit()


def _inbox_row(row: Any) -> dict[str, Any]:
    return {
        "key": row[0], "payload": row[1], "state": row[2],
        "attempts": int(row[3] or 0), "task_id": row[4], "error": row[5],
    }


def call_send_answer(send_answer: Callable[..., bool], *args: Any, progress: int = 0,
                     on_progress: Callable[[int], None] | None = None,
                     session_id: str | None = None, **kwargs: Any) -> bool:
    """调用渠道客户端 send_answer；旧签名（无 progress/session_id）时降级为普通调用。"""
    import inspect

    try:
        params = inspect.signature(send_answer).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_any = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if "progress" in params or accepts_any:
        kwargs["progress"] = progress
        kwargs["on_progress"] = on_progress
    if session_id is not None and ("session_id" in params or accepts_any):
        kwargs["session_id"] = session_id
    return bool(send_answer(*args, **kwargs))
