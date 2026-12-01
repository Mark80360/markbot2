"""微信个人号渠道公共部分：常量、日志、MarkBot home、本机令牌与文本处理。

协议参考 nanobot 的 weixin 渠道（iLink HTTP 长轮询，``@tencent-weixin/openclaw-weixin``
v2.4.6）。渠道是独立进程，不 import markbot 的 kernel，只复用日志与本机令牌。
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

# 日志直接复用主 agent 的 gateway_log，不另起一套
try:
    from markbot.kernel import gateway_log
except ImportError:  # 未 `pip install -e .` 时回退到仓库源码
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from markbot.kernel import gateway_log


def _register_channel_secrets(*values: str) -> None:
    """渠道是独立进程，要自己登记密钥，gateway_log 的脱敏才能按值遮蔽。"""
    try:
        from markbot.api.redaction import register_secrets
    except ImportError:
        return
    register_secrets(values)


# ---------------------------------------------------------------- iLink 协议常量
BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_APP_ID = "bot"
CHANNEL_VERSION = "2.4.6"
# 微信 iLink 单条文本上限（超过要分片）
TEXT_LIMIT = 1800

DEFAULT_LONG_POLL_TIMEOUT_S = 35
DEFAULT_API_TIMEOUT_S = 15
QR_POLL_TIMEOUT_S = 60

ITEM_TEXT = 1
ITEM_IMAGE = 2
ITEM_VOICE = 3
ITEM_FILE = 4
ITEM_VIDEO = 5

# message_type：1 用户发来，2 机器人发出
MESSAGE_TYPE_BOT = 2
# message_state：2 表示一条完整消息
MESSAGE_STATE_FINISH = 2

# 业务错误码（公开的 iLink 协议）
ERRCODE_CONTEXT_RESTRICTED = -2
ERRCODE_INVALID_ARGUMENT = -3
ERRCODE_STALE_TOKEN = -14

CONFIRM_TTL_S = 180.0
TYPING_STATUS_TYPING = 1
TYPING_STATUS_CANCEL = 2
TYPING_KEEPALIVE_INTERVAL_S = 5

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".ico", ".svg"}
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv"}
VOICE_EXTS = {".mp3", ".wav", ".amr", ".silk", ".ogg", ".m4a", ".aac", ".flac"}

AUTH_HEADER = "X-MarkBot-Token"

_YES_WORDS = {"1", "y", "yes", "ok", "允许", "同意", "可以"}
_NO_WORDS = {"2", "n", "no", "拒绝", "不行", "取消"}
_ALL_WORDS = {"3", "all", "全部", "都允许", "不再确认", "本轮不再确认"}


def _client_version(version: str = CHANNEL_VERSION) -> int:
    """把 ``2.4.6`` 编码成 iLink 的 X-App-ClientVersion 整数。"""
    parts = version.split(".")

    def _as_int(index: int) -> int:
        try:
            return int(parts[index])
        except (IndexError, ValueError):
            return 0

    return (
        ((_as_int(0) & 0xFF) << 16)
        | ((_as_int(1) & 0xFF) << 8)
        | (_as_int(2) & 0xFF)
    )


APP_CLIENT_VERSION = _client_version()


def base_info() -> dict[str, str]:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": "markbot/weixin (python)"}


# ---------------------------------------------------------------- 日志与路径
def markbot_home() -> Path:
    return Path(os.environ.get("MARKBOT_HOME") or Path.home() / ".markbot")


def default_config_path() -> Path:
    return markbot_home() / "config.toml"


def log_path() -> Path:
    """日志文件与主 agent 相同：~/.markbot/gateway/YYYY-MM-DD.log。"""
    return gateway_log.gateway_log_path(markbot_home())


def _stdout_is_file(path: Path) -> bool:
    """stdout 是否已经指向 path（被外部重定向），用于避免重复落盘。"""
    try:
        out = os.fstat(sys.stdout.fileno())
        target = os.stat(path)
    except (OSError, ValueError, AttributeError):
        return False
    return (out.st_dev, out.st_ino) == (target.st_dev, target.st_ino)


def log(message: str) -> None:
    """经 gateway_log 落盘，同时输出到控制台。"""
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] [weixin] {message}"
    if not _stdout_is_file(log_path()):
        gateway_log.write(markbot_home(), f"[weixin] {message}")
    print(line, flush=True)


def _auth_token() -> str:
    """与 markbot serve 共用的本机令牌（<home>/gateway/auth.token）。"""
    from markbot.kernel import local_auth

    return local_auth.load_or_create_token(markbot_home())


def _preview(text: str, limit: int = 60) -> str:
    flat = re.sub(r"\s+", " ", text or "").strip()
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}…(共{len(flat)}字)"


# ---------------------------------------------------------------- 配置小工具
def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _secret_ref(value: Any) -> str:
    """``env:NAME`` 从环境变量读取，其余原样返回。"""
    text = "" if value is None else str(value)
    if text.startswith("env:"):
        return os.environ.get(text[4:].strip(), "")
    return text


def _string_list(value: Any) -> tuple[str, ...]:
    """allow_from 既支持 TOML 数组，也支持逗号分隔字符串。"""
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, list):
        items = [str(item) for item in value]
    else:
        return ()
    return tuple(item.strip() for item in items if item.strip())


# ---------------------------------------------------------------- 出站文本
def sanitize_weixin_markdown(content: str) -> str:
    """去掉微信客户端渲染很差的写法（与 nanobot 的 sanitize 对齐）。

    微信把普通文本里的裸尖括号当标记，可能把它后面的内容整段吞掉，所以代码块之外
    一律换成全角；代码块与行内代码保持原样，避免破坏内容。
    """
    if not content:
        return content
    code_pattern = re.compile(r"(```[\s\S]*?```|`[^`\n]*`)")
    parts = code_pattern.split(content)
    for index in range(0, len(parts), 2):
        text = parts[index]
        text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
        text = text.replace("<", "＜").replace(">", "＞")
        text = text.replace("~~", "")
        text = re.sub(r"(?m)^#{5,6}\s+", "", text)
        parts[index] = text
    return "".join(parts)


def split_weixin_message(
    content: str,
    max_len: int = TEXT_LIMIT,
) -> list[str]:
    """按长度分片，并在每片内补齐围栏代码块，避免 Markdown 结构被截断。"""
    content = sanitize_weixin_markdown(content).strip()
    if not content:
        return []
    if max_len <= 0 or len(content) <= max_len:
        return [content]

    chunks: list[str] = []
    remaining = content
    in_fence = False
    while remaining:
        prefix = "```\n" if in_fence else ""
        suffix_budget = 4
        available = max_len - len(prefix) - suffix_budget
        if available <= 0:
            return [content]
        if len(remaining) <= available:
            raw_piece = remaining
        else:
            candidate = remaining[:available]
            cut = candidate.rfind("\n\n")
            if cut <= 0:
                cut = candidate.rfind("\n")
            if cut <= 0:
                punctuation = max(candidate.rfind(mark) for mark in "。！？；.!?; ")
                cut = punctuation + 1 if punctuation >= 0 else available
            raw_piece = remaining[:cut]
        remaining = remaining[len(raw_piece) :].lstrip()
        toggles = raw_piece.count("```")
        next_in_fence = in_fence ^ bool(toggles % 2)
        rendered = prefix + raw_piece.rstrip()
        if next_in_fence:
            rendered += "\n```"
        chunks.append(rendered)
        in_fence = next_in_fence
    return chunks


# ---------------------------------------------------------------- 本地媒体引用
_LOCAL_MEDIA_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
# 围栏代码块与行内代码：里面的 ![](路径) 只是示例，不能当真实媒体
_CODE_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]*`")


def _resolve_local_media(raw: str) -> Path | None:
    """把 Markdown 链接目标解析成本地文件；不是已存在的本地文件时返回 None。"""
    raw = raw.strip().strip("<>")
    if raw.startswith(("http://", "https://", "data:")):
        return None
    raw = unquote(raw[len("file://") :]) if raw.startswith("file://") else unquote(raw)
    candidate = Path(raw).expanduser()
    candidates = [candidate]
    if not candidate.is_absolute():
        candidates = [Path.cwd() / candidate, markbot_home() / candidate]
    for path in candidates:
        try:
            if path.is_file():
                return path.resolve()
        except OSError:
            continue
    return None


def _iter_local_media_refs(text: str):
    """遍历文本里指向本地文件的 Markdown 引用，产出 (match, resolved_path)。"""
    if not text:
        return
    code_spans = [(m.start(), m.end()) for m in _CODE_SPAN_RE.finditer(text)]
    for match in _LOCAL_MEDIA_RE.finditer(text):
        if any(start <= match.start() < end for start, end in code_spans):
            continue
        path = _resolve_local_media(match.group(1))
        if path is not None:
            yield match, path


def extract_local_media(text: str) -> list[str]:
    """从回复的 Markdown 图片/链接里提取已存在的本地文件，作为出站媒体。"""
    found: list[str] = []
    for _match, path in _iter_local_media_refs(text):
        resolved = str(path)
        if resolved not in found:
            found.append(resolved)
    return found


def strip_local_media_markdown(text: str, *, only: Iterable[str] | None = None) -> str:
    """删除已作为微信媒体单独发送的本地图片/文件 Markdown 引用。

    只处理指向存在本地文件的引用，http(s)/data 图片与代码块内示例保持原样；
    ``only`` 给定时只删这些路径（通常是发送成功的媒体），其余保留成文本回退。
    """
    if not text:
        return text
    keep = None if only is None else {str(Path(item).resolve()) for item in only}
    targets = [
        match for match, path in _iter_local_media_refs(text) if keep is None or str(path) in keep
    ]
    for match in reversed(targets):
        start, end = match.start(), match.end()
        line_start = text.rfind("\n", 0, start) + 1
        line_end = text.find("\n", end)
        if line_end == -1:
            line_end = len(text)
        before = text[line_start:start]
        after = text[end:line_end]
        if not before.strip() and not after.strip():
            cut_end = line_end + 1 if line_end < len(text) else line_end
            prefix, suffix = text[:line_start], text[cut_end:]
            if prefix.endswith("\n") and suffix.startswith("\n"):
                suffix = suffix[1:]
            text = prefix + suffix
        else:
            text = text[:start] + text[end:]
    return text


def failure_text(exc: Exception, elapsed: float) -> str:
    """失败时给用户的回复：超时单独说明，其余带上异常类型，避免“只显示空白错误”。"""
    detail = str(exc).strip()
    if isinstance(exc, TimeoutError) or "timed out" in detail.lower():
        return (
            f"处理失败：模型服务响应超时（已等待 {elapsed:.0f} 秒）。\n"
            "请检查模型服务是否可用，详情见服务端日志。"
        )
    if not detail:
        return f"处理失败：{type(exc).__name__}"
    return f"处理失败：{type(exc).__name__}: {detail}"
