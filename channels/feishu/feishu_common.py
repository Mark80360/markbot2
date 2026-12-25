"""飞书渠道公共部分：常量、日志、MarkBot home、本机令牌与配置小工具。

从 channel.py 拆出（ADR 0005）；入口仍是 channel.py。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import os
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


FEISHU_BASE = "https://open.feishu.cn"
LARK_BASE = "https://open.larksuite.com"
TEXT_LIMIT = 3500
# 单张卡片内容过长时先拆成多条，避免超出飞书卡片体积上限。
CARD_TEXT_LIMIT = 12000
CONFIRM_TTL_S = 180.0

# 出站媒体按扩展名决定飞书消息类型（与 markbot 对齐）。
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tiff", ".tif"}
# 飞书语音消息要求上传 file_type=opus；这些后缀都是 Ogg/Opus 容器。
AUDIO_EXTS = {".opus", ".ogg", ".oga"}
# 飞书视频消息（media）只接受 mp4 上传类型；mov/avi 走普通文件（file）。
VIDEO_EXTS = {".mp4", ".mov", ".avi"}
FILE_TYPE_MAP = {
    ".opus": "opus",
    ".mp4": "mp4",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
}
# 音频后缀统一按 opus 上传，避免 .ogg/.oga 回落成 stream 后与 audio 消息类型不匹配。
FILE_TYPE_MAP.update({ext: "opus" for ext in AUDIO_EXTS})


def media_msg_type(ext: str) -> str:
    """扩展名 -> 飞书消息 msg_type；视频消息（media）只支持 mp4。"""
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in VIDEO_EXTS and ext == ".mp4":
        return "media"
    return "file"


def media_upload_type(ext: str) -> str:
    """扩展名 -> 飞书上传 file_type，与 :func:`media_msg_type` 保持匹配。"""
    if ext in AUDIO_EXTS:
        return "opus"
    if ext in VIDEO_EXTS and ext == ".mp4":
        return "mp4"
    return FILE_TYPE_MAP.get(ext, "stream")


# CardKit 流式卡片：元素 id 固定，按增量覆盖内容。
STREAM_ELEMENT_ID = "streaming_md"
STREAM_EDIT_INTERVAL = 0.5
# 飞书流式更新模式在开启 10 分钟后自动关闭；提前重开，避免长回合卡片冻结。
STREAM_REOPEN_INTERVAL = 8 * 60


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
    line = f"[{stamp}] [feishu] {message}"
    if not _stdout_is_file(log_path()):
        gateway_log.write(markbot_home(), f"[feishu] {message}")
    print(line, flush=True)


def markbot_home() -> Path:
    return Path(os.environ.get("MARKBOT_HOME") or Path.home() / ".markbot")


def default_config_path() -> Path:
    return markbot_home() / "config.toml"


AUTH_HEADER = "X-MarkBot-Token"


def _auth_token() -> str:
    """与 markbot serve 共用的本机令牌（<home>/gateway/auth.token）。"""
    from markbot.kernel import local_auth

    return local_auth.load_or_create_token(markbot_home())
