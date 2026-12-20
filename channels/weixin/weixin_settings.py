"""微信渠道配置：读取 config.toml + secrets.toml 的 [channels.weixin] 等小节。

扫码登录拿到的 bot token 由渠道自己写入 ``state_dir/account.json``（0600），
不需要用户手填；也可以在 ``[channels.weixin].token`` 或 ``[secrets].WEIXIN_TOKEN``
里指定，便于把凭据与状态目录分开管理。
"""

from __future__ import annotations  # _shared 须在 *_common 之后导入（sys.path 引导）

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

# channels/_shared.py 在父目录：独立进程启动时 sys.path 未必含它，先补齐再导入
import sys as _sys
from pathlib import Path as _Path

_CHANNELS_DIR = str(_Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in _sys.path:
    _sys.path.insert(0, _CHANNELS_DIR)

from _shared import default_media_roots
from weixin_common import (
    BASE_URL,
    CDN_BASE_URL,
    DEFAULT_LONG_POLL_TIMEOUT_S,
    TEXT_LIMIT,
    _deep_merge,
    _register_channel_secrets,
    _secret_ref,
    _string_list,
    default_config_path,
    markbot_home,
)


@dataclass(frozen=True)
class Settings:
    # 手动指定的 bot token；留空则用 state_dir/account.json 里扫码登录得到的
    token: str
    base_url: str
    cdn_base_url: str
    route_tag: str
    state_dir: Path
    session_db: Path
    media_dir: Path
    allow_from: tuple[str, ...]
    markbot_url: str
    markbot_timeout_s: float
    poll_timeout_s: int
    host: str
    port: int
    workers: int
    async_tasks: bool
    task_wait_s: float
    send_typing: bool
    max_message_len: int
    transcribe_enabled: bool = False
    transcribe_provider: str = "groq"
    transcribe_model: str = ""
    transcribe_api_base: str = ""
    transcribe_api_key: str = ""
    transcribe_language: str = ""
    transcribe_max_upload_mb: int = 25
    # 实际加载的 config.toml：allow_from 热更新与 --check 诊断都要用它
    config_path: Path | None = None
    # 出站媒体允许目录（media_dir + workspace + 已登记项目，见 _shared）
    media_roots: tuple[Path, ...] = ()


def _transcription_settings(
    data: dict[str, object], secrets: dict[str, str]
) -> dict[str, object]:
    """入站语音转写：与飞书渠道共用顶层 [transcription]。"""
    section = data.get("transcription")
    if not isinstance(section, dict):
        section = {}
    provider = str(section.get("provider") or "groq").strip().lower()
    api_base = str(
        section.get("api_base")
        or {
            "groq": "https://api.groq.com/openai/v1",
            "openai": "https://api.openai.com/v1",
        }.get(provider, "")
    ).rstrip("/")
    model = str(
        section.get("model")
        or {"groq": "whisper-large-v3", "openai": "whisper-1"}.get(provider, "whisper-1")
    ).strip()
    api_key = str(
        _secret_ref(section.get("api_key"))
        or secrets.get("TRANSCRIPTION_API_KEY")
        or os.environ.get("TRANSCRIPTION_API_KEY")
        or os.environ.get("GROQ_API_KEY" if provider == "groq" else "OPENAI_API_KEY")
        or ""
    ).strip()
    return {
        "transcribe_enabled": bool(section.get("enabled", True))
        and bool(api_key)
        and bool(api_base),
        "transcribe_provider": provider,
        "transcribe_model": model,
        "transcribe_api_base": api_base,
        "transcribe_api_key": api_key,
        "transcribe_language": str(section.get("language") or "").strip(),
        "transcribe_max_upload_mb": int(section.get("max_upload_mb") or 25),
    }


def load_settings(config_path: Path | None = None) -> Settings:
    path = Path(config_path) if config_path else default_config_path()
    if not path.exists():
        raise SystemExit(f"配置文件不存在: {path}\n请先运行 `markbot init`，或添加 [channels.weixin]。")
    data: dict[str, object] = tomllib.loads(path.read_text(encoding="utf-8"))
    # 密钥文件与 config.toml 同目录，叠加在其上（与 markbot 内核的加载顺序一致）
    secrets_file = path.parent / "secrets.toml"
    if secrets_file.exists():
        data = _deep_merge(data, tomllib.loads(secrets_file.read_text(encoding="utf-8")))

    channels = data.get("channels") or {}
    if not isinstance(channels, dict):
        channels = {}
    section = channels.get("weixin") or {}
    if not isinstance(section, dict):
        raise SystemExit(f"{path}: [channels.weixin] 必须是表（table）")
    secrets_table = data.get("secrets")
    if not isinstance(secrets_table, dict):
        secrets_table = {}
    secrets = {str(key): _secret_ref(value) for key, value in secrets_table.items()}

    token = str(
        _secret_ref(section.get("token")) or secrets.get("WEIXIN_TOKEN") or ""
    ).strip()
    state_dir = Path(
        str(section.get("state_dir") or markbot_home() / "channels/weixin")
    ).expanduser()
    session_db = Path(
        str(section.get("session_db") or state_dir / "weixin.db")
    ).expanduser()
    media_dir = Path(
        str(section.get("media_dir") or markbot_home() / "media/weixin")
    ).expanduser()
    base_url = str(section.get("base_url") or BASE_URL).rstrip("/")
    cdn_base_url = str(section.get("cdn_base_url") or CDN_BASE_URL).rstrip("/")
    route_tag = str(section.get("route_tag") or "").strip()

    transcription = _transcription_settings(data, secrets)
    _register_channel_secrets(
        token,
        str(transcription["transcribe_api_key"]),
        *secrets.values(),
    )
    return Settings(
        token=token,
        base_url=base_url,
        cdn_base_url=cdn_base_url,
        route_tag=route_tag,
        state_dir=state_dir,
        session_db=session_db,
        media_dir=media_dir,
        allow_from=_string_list(section.get("allow_from")),
        markbot_url=str(section.get("markbot_url") or "http://127.0.0.1:8787").rstrip("/"),
        markbot_timeout_s=float(section.get("markbot_timeout_s") or 300),
        poll_timeout_s=max(
            5, int(section.get("poll_timeout") or DEFAULT_LONG_POLL_TIMEOUT_S)
        ),
        # 确认/通知回调只监听回环，不对外暴露
        host="127.0.0.1",
        port=int(section.get("port") or 8791),
        workers=max(1, min(16, int(section.get("workers") or 4))),
        async_tasks=bool(section.get("async_tasks", True)),
        task_wait_s=float(section.get("task_wait_s", 120) or 0),
        send_typing=bool(section.get("send_typing", True)),
        max_message_len=max(200, min(TEXT_LIMIT, int(section.get("max_message_len") or TEXT_LIMIT))),
        config_path=path,
        media_roots=default_media_roots(
            markbot_home(),
            media_dir,
            config_projects=data.get("projects"),
            extra=_string_list(section.get("media_roots")),
        ),
        **transcription,
    )
