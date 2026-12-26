"""ESP32 语音渠道配置：读取 config.toml + secrets.toml。

顶层 ``[transcription]`` 与飞书/微信渠道共用（OpenAI 兼容
``/audio/transcriptions``）；TTS 新增顶层 ``[tts]``（OpenAI 兼容
``/audio/speech``，固定输出 WAV，供 ESP32 直接播放）。
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in sys.path:
    sys.path.insert(0, _CHANNELS_DIR)
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from esp32_common import (  # noqa: E402
    _deep_merge,
    _secret_ref,
    _string_list,
    default_config_path,
    markbot_home,
    resolve_secret,
)

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MIN_DEVICE_TOKEN_CHARS = 16


@dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8792
    markbot_url: str = "http://127.0.0.1:8787"
    allow_from: tuple[str, ...] = ()
    devices: dict[str, str] = field(default_factory=dict)
    state_dir: Path = field(default_factory=lambda: markbot_home() / "channels/esp32")
    session_db: Path = field(default_factory=lambda: markbot_home() / "channels/esp32/esp32.db")
    media_dir: Path = field(default_factory=lambda: markbot_home() / "media/esp32")
    retention_days: float = 7.0
    max_audio_bytes: int = 8 * 1024 * 1024
    keep_audio: bool = False
    asr_enabled: bool = False
    asr_provider: str = "groq"
    asr_model: str = ""
    asr_api_base: str = ""
    asr_api_key: str = ""
    asr_language: str = ""
    asr_timeout_s: float = 120.0
    tts_enabled: bool = False
    tts_provider: str = "openai"
    tts_model: str = "tts-1"
    tts_api_base: str = "https://api.openai.com/v1"
    tts_api_key: str = ""
    tts_voice: str = "alloy"
    tts_format: str = "wav"
    tts_timeout_s: float = 60.0
    tts_max_chars: int = 180
    config_path: Path | None = None

    @property
    def callback_base(self) -> str:
        """MarkBot 回调本渠道用的地址（必须是本机地址）。"""
        host = self.host
        if host in ("", "0.0.0.0", "::", "localhost"):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    def secret_values(self) -> tuple[str, ...]:
        return (
            *self.devices.values(),
            self.asr_api_key,
            self.tts_api_key,
        )


def _provider_defaults(provider: str, api_base: str, model: str) -> tuple[str, str]:
    defaults = {
        "groq": ("https://api.groq.com/openai/v1", "whisper-large-v3"),
        "openai": ("https://api.openai.com/v1", "whisper-1"),
    }
    base, default_model = defaults.get(provider, ("", "whisper-1"))
    return (api_base or base).rstrip("/"), model or default_model


def _load_transcription(data: dict[str, object], secrets: dict[str, str]) -> dict[str, object]:
    section = data.get("transcription")
    if not isinstance(section, dict):
        section = {}
    provider = str(section.get("provider") or "groq").strip().lower()
    api_base, model = _provider_defaults(
        provider,
        str(section.get("api_base") or ""),
        str(section.get("model") or ""),
    )
    api_key = (
        resolve_secret(section.get("api_key"), secrets)
        or secrets.get("TRANSCRIPTION_API_KEY", "")
        or os.environ.get("TRANSCRIPTION_API_KEY", "")
        or os.environ.get(
            "GROQ_API_KEY" if provider == "groq" else "OPENAI_API_KEY", ""
        )
    ).strip()
    enabled = bool(section.get("enabled", True)) and bool(api_key) and bool(api_base)
    return {
        "asr_enabled": enabled,
        "asr_provider": provider,
        "asr_api_base": api_base,
        "asr_model": model,
        "asr_api_key": api_key,
        "asr_language": str(section.get("language") or "").strip(),
    }


def _load_tts(data: dict[str, object], secrets: dict[str, str]) -> dict[str, object]:
    section = data.get("tts")
    if not isinstance(section, dict):
        section = {}
    provider = str(section.get("provider") or "openai").strip().lower()
    api_base = str(
        section.get("api_base")
        or {
            "openai": "https://api.openai.com/v1",
        }.get(provider, "")
    ).rstrip("/")
    api_key = (
        resolve_secret(section.get("api_key"), secrets)
        or secrets.get("TTS_API_KEY", "")
        or os.environ.get("TTS_API_KEY", "")
        or os.environ.get("OPENAI_API_KEY", "")
    ).strip()
    explicit = bool(section.get("enabled", True))
    enabled = explicit and bool(api_key) and bool(api_base)
    return {
        "tts_enabled": enabled,
        "tts_provider": provider,
        "tts_api_base": api_base,
        "tts_model": str(section.get("model") or "tts-1").strip(),
        "tts_api_key": api_key,
        "tts_voice": str(section.get("voice") or "alloy").strip(),
        "tts_format": str(section.get("format") or "wav").strip().lower(),
        "tts_timeout_s": float(section.get("timeout_s") or 60),
        "tts_max_chars": max(24, min(600, int(section.get("max_chars") or 180))),
    }


def load_settings(config_path: Path | None = None) -> Settings:
    path = Path(config_path) if config_path else default_config_path()
    if not path.exists():
        raise SystemExit(
            f"配置文件不存在: {path}\n"
            "请先运行 `markbot init`，或在 config.toml 中添加 [channels.esp32]。"
        )
    data: dict[str, object] = tomllib.loads(path.read_text(encoding="utf-8"))
    secrets_file = path.parent / "secrets.toml"
    if secrets_file.exists():
        data = _deep_merge(data, tomllib.loads(secrets_file.read_text(encoding="utf-8")))
    channels = data.get("channels")
    if not isinstance(channels, dict):
        channels = {}
    section = channels.get("esp32")
    if not isinstance(section, dict):
        raise SystemExit(f"{path}: 缺少 [channels.esp32] 配置")
    secrets_table = data.get("secrets")
    if not isinstance(secrets_table, dict):
        secrets_table = {}
    secrets = {str(key): _secret_ref(value) for key, value in secrets_table.items()}

    allow_from = _string_list(section.get("allow_from"))
    if not allow_from:
        raise SystemExit(
            f"{path}: [channels.esp32].allow_from 为空，会拒绝所有设备；"
            "请填入允许的设备 ID（与 [channels.esp32.devices] 的键一致）。"
        )
    raw_devices = section.get("devices")
    if not isinstance(raw_devices, dict):
        raw_devices = {}
    devices: dict[str, str] = {}
    for device_id in allow_from:
        if not DEVICE_ID_RE.match(device_id):
            raise SystemExit(
                f"{path}: 设备 ID {device_id!r} 非法（只能含字母、数字、_ . -，"
                "以字母或数字开头，最长 64）。"
            )
        entry = raw_devices.get(device_id)
        raw_token = entry.get("token") if isinstance(entry, dict) else entry
        token = resolve_secret(raw_token, secrets).strip()
        if len(token) < MIN_DEVICE_TOKEN_CHARS:
            raise SystemExit(
                f"{path}: 设备 {device_id!r} 缺少令牌或令牌过短（至少 "
                f"{MIN_DEVICE_TOKEN_CHARS} 字符）。请在 [channels.esp32.devices] 中配置，"
                "值可用 `env:NAME` 或 `secret:NAME` 引用密钥。"
            )
        devices[device_id] = token

    transcription = _load_transcription(data, secrets)
    if not transcription["asr_enabled"]:
        raise SystemExit(
            f"{path}: 未配置可用的语音转写。请设置顶层 [transcription]"
            "（provider/api_key，或 [secrets].TRANSCRIPTION_API_KEY / 环境变量）。"
        )
    tts_section = data.get("tts") if isinstance(data.get("tts"), dict) else {}
    tts = _load_tts(data, secrets)
    if not tts["tts_enabled"] and bool(tts_section.get("enabled", True)):
        raise SystemExit(
            f"{path}: 未配置可用的 TTS。请设置顶层 [tts]（provider/api_key，"
            "固定输出 WAV），或显式设置 [tts].enabled = false 仅做文字输出。"
        )
    if tts["tts_format"] != "wav":
        raise SystemExit(f"{path}: [tts].format 目前只支持 wav（ESP32 直接播放）")

    state_dir = Path(
        str(section.get("state_dir") or markbot_home() / "channels/esp32")
    ).expanduser()
    session_db = Path(
        str(section.get("session_db") or state_dir / "esp32.db")
    ).expanduser()
    media_dir = Path(
        str(section.get("media_dir") or markbot_home() / "media/esp32")
    ).expanduser()
    return Settings(
        host=str(section.get("host") or "0.0.0.0").strip(),
        port=int(section.get("port") or 8792),
        markbot_url=str(section.get("markbot_url") or "http://127.0.0.1:8787").rstrip("/"),
        allow_from=tuple(allow_from),
        devices=devices,
        state_dir=state_dir,
        session_db=session_db,
        media_dir=media_dir,
        retention_days=max(1.0, float(section.get("retention_days") or 7)),
        max_audio_bytes=max(64 * 1024, int(section.get("max_audio_mb") or 8) * 1024 * 1024),
        keep_audio=bool(section.get("keep_audio", False)),
        config_path=path,
        **transcription,
        **tts,
    )
