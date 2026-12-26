"""ESP32 语音渠道公共部分：日志、MarkBot home、本机令牌与密钥解析。

渠道是独立进程，不 import markbot 的 Kernel；只复用 gateway_log / local_auth
与 channels/_shared.py 的纯工具函数（与飞书、微信渠道保持同一约定）。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

try:
    from markbot.kernel import gateway_log
except ImportError:  # 未 `pip install -e .` 时回退到仓库源码
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from markbot.kernel import gateway_log

_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in sys.path:
    sys.path.insert(0, _CHANNELS_DIR)

from _shared import deep_merge as _deep_merge
from _shared import secret_ref as _secret_ref
from _shared import string_list as _string_list

AUTH_HEADER = "X-MarkBot-Token"
DEVICE_ID_HEADER = "X-Device-Id"
DEVICE_TOKEN_HEADER = "X-Device-Token"
UTTERANCE_ID_HEADER = "X-Utterance-Id"

__all__ = [
    "AUTH_HEADER",
    "DEVICE_ID_HEADER",
    "DEVICE_TOKEN_HEADER",
    "UTTERANCE_ID_HEADER",
    "_deep_merge",
    "_register_channel_secrets",
    "_secret_ref",
    "_string_list",
    "auth_token",
    "default_config_path",
    "install_log",
    "log",
    "markbot_home",
    "resolve_secret",
]


def markbot_home() -> Path:
    return Path(os.environ.get("MARKBOT_HOME") or Path.home() / ".markbot")


def default_config_path() -> Path:
    return markbot_home() / "config.toml"


def _stdout_is_file(path: Path) -> bool:
    try:
        out = os.fstat(sys.stdout.fileno())
        target = os.stat(path)
        return (out.st_dev, out.st_ino) == (target.st_dev, target.st_ino)
    except (OSError, ValueError, AttributeError):
        return False


def install_log() -> Path:
    """把 stdout/stderr 也收进网关按日日志（被 gateway 托管时由 launcher 重定向）。"""
    return gateway_log.install(markbot_home())


def log(message: str) -> None:
    """经 gateway_log 落盘，同时输出到控制台。"""
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] [esp32] {message}"
    path = gateway_log.gateway_log_path(markbot_home())
    if not _stdout_is_file(path):
        gateway_log.write(markbot_home(), f"[esp32] {message}")
    print(line, flush=True)


def _register_channel_secrets(*values: str) -> None:
    """渠道是独立进程，要自己登记密钥，gateway_log 的脱敏才能按值遮蔽。"""
    try:
        from markbot.api.redaction import register_secrets
    except ImportError:
        return
    register_secrets(values)


def auth_token() -> str:
    """与 markbot serve 共用的本机令牌（<home>/gateway/auth.token）。"""
    from markbot.kernel import local_auth

    return local_auth.load_or_create_token(markbot_home())


def resolve_secret(value: Any, secrets: Mapping[str, str] | None = None) -> str:
    """解析设备/服务密钥引用。

    - ``env:NAME``：读环境变量；
    - ``secret:NAME``：读 config.toml / secrets.toml 合并后的 ``[secrets].NAME``；
    - 其它：原文（仅兼容旧配置，建议改用引用）。
    """
    text = "" if value is None else str(value)
    if text.startswith("env:"):
        return os.environ.get(text[4:].strip(), "")
    if text.startswith("secret:"):
        return str((secrets or {}).get(text[7:].strip()) or "")
    return _secret_ref(text)
