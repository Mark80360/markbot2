"""微信个人号渠道公共部分：常量、日志、MarkBot home、本机令牌与文本处理。

协议参考 markbot 的 weixin 渠道（iLink HTTP 长轮询，``@tencent-weixin/openclaw-weixin``
v2.4.6）。渠道是独立进程，不 import markbot 的 kernel，只复用日志与本机令牌。
"""

from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from pathlib import Path

# 日志直接复用主 agent 的 gateway_log，不另起一套
try:
    from markbot.kernel import gateway_log
except ImportError:  # 未 `pip install -e .` 时回退到仓库源码
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from markbot.kernel import gateway_log

# 共享逻辑在 channels/_shared.py（两渠道共用，避免各写一份）
_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in sys.path:
    sys.path.insert(0, _CHANNELS_DIR)

from _shared import content_preview as _preview
from _shared import deep_merge as _deep_merge
from _shared import failure_text
from _shared import secret_ref as _secret_ref
from _shared import string_list as _string_list

__all__ = ["_preview", "_deep_merge", "failure_text", "_secret_ref", "_string_list"]

# 配置/预览小工具实现在 _shared（去重），这里 re-export 供同渠道模块按旧名导入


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


# ---------------------------------------------------------------- 配置小工具


# ---------------------------------------------------------------- 出站文本
def sanitize_weixin_markdown(content: str) -> str:
    """去掉微信客户端渲染很差的写法（与 markbot 的 sanitize 对齐）。

    微信把普通文本里的裸尖括号当标记，可能把它后面的内容整段吞掉，所以代码块之外
    一律换成全角；代码块与行内代码保持原样，避免破坏内容。
    """
    if not content:
        return content
    code_pattern = re.compile(r"(```[\s\S]*?```|`[^`\n]*`)")
    parts = code_pattern.split(content)
    for index in range(0, len(parts), 2):
        text = parts[index]

        def _drop_local_image(match: re.Match[str]) -> str:
            target = match.group(1).strip()
            if target.startswith(("http://", "https://", "data:")):
                return match.group(0)
            # 本地图片引用已由发件箱/客户端按白名单单独发送；落在这里说明
            # 未发送或已剥离，不要向用户暴露原始绝对路径。
            return ""

        text = re.sub(r"!\[[^\]]*\]\(([^)]*)\)", _drop_local_image, text)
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
# 实现在 channels/_shared.py（出站白名单：media_dir + workspace + 已登记项目，
# 扩展名/大小上限、符号链接逃逸拒绝），这里只绑定 markbot_home。
from _shared import extract_local_media as _shared_extract
from _shared import strip_local_media_markdown as _shared_strip


def extract_local_media(text: str, roots=None) -> list[str]:
    """从回复 Markdown 里提取允许发送的本地文件（白名单校验见 _shared）。"""
    return _shared_extract(text, roots, home=markbot_home())


def strip_local_media_markdown(text: str, *, only=None) -> str:
    return _shared_strip(text, only=only, home=markbot_home())
