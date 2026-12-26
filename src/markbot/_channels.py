"""渠道清单元数据（``channel.toml``）的发现与读取。

渠道是随时可以增减的外置进程：把渠道目录复制进仓库的 ``channels/`` 或
用户级 ``<home>/channels/`` 即可生效，目录内放 ``channel.py`` 入口，可选
``channel.toml`` 声明展示名、模型提示说明与启用条件：

    label = "飞书渠道"
    note = "飞书。你的回复会发到飞书聊天；……"
    requires = ["app_id"]        # [channels.<name>] 中必须非空的字段

没有清单时回退为 ``<name> 渠道`` / 不附加提示说明 / 只要求配置小节存在，
不在主程序里维护渠道名单。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from markbot._resources import bundled_path

CHANNEL_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
MANIFEST_NAME = "channel.toml"
ENTRY_NAME = "channel.py"


def user_channels_root(home: Path | str | None) -> Path | None:
    if home is None:
        return None
    return Path(home).expanduser() / "channels"


def channel_roots(home: Path | str | None = None) -> list[Path]:
    """渠道根目录：用户级优先（可覆盖内置同名渠道），其次随包分发目录。"""
    roots: list[Path] = []
    user = user_channels_root(home)
    if user is not None and user.is_dir():
        roots.append(user)
    bundled = bundled_path("channels")
    if bundled.is_dir():
        roots.append(bundled)
    return roots


def discover_channels(home: Path | str | None = None) -> dict[str, Path]:
    """返回 name -> 渠道目录；只认包含 ``channel.py`` 的合法目录。"""
    found: dict[str, Path] = {}
    for root in channel_roots(home):
        try:
            children = sorted(root.iterdir(), key=lambda path: path.name)
        except OSError:
            continue
        for child in children:
            if not CHANNEL_NAME.match(child.name):
                continue
            if child.name in found:
                continue
            try:
                if not child.is_dir() or not (child / ENTRY_NAME).is_file():
                    continue
            except OSError:
                continue
            found[child.name] = child
    return found


def channel_dir(name: str, home: Path | str | None = None) -> Path | None:
    if not CHANNEL_NAME.match(name):
        return None
    for root in channel_roots(home):
        candidate = root / name
        try:
            if candidate.is_dir() and (candidate / ENTRY_NAME).is_file():
                return candidate
        except OSError:
            continue
    return None


def channel_script(name: str, home: Path | str | None = None) -> Path | None:
    directory = channel_dir(name, home)
    return directory / ENTRY_NAME if directory is not None else None


def _manifest(name: str, home: Path | str | None = None) -> dict[str, Any]:
    directory = channel_dir(name, home)
    if directory is None:
        return {}
    path = directory / MANIFEST_NAME
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def channel_label(name: str, home: Path | str | None = None) -> str:
    label = _manifest(name, home).get("label")
    if isinstance(label, str) and label.strip():
        return label.strip()
    return f"{name} 渠道"


def channel_note(name: str, home: Path | str | None = None) -> str:
    note = _manifest(name, home).get("note")
    return note.strip() if isinstance(note, str) and note.strip() else ""


def channel_requires(name: str, home: Path | str | None = None) -> tuple[str, ...]:
    requires = _manifest(name, home).get("requires")
    if not isinstance(requires, list):
        return ()
    return tuple(
        item.strip() for item in requires if isinstance(item, str) and item.strip()
    )


__all__ = [
    "CHANNEL_NAME",
    "channel_dir",
    "channel_label",
    "channel_note",
    "channel_requires",
    "channel_roots",
    "channel_script",
    "discover_channels",
    "user_channels_root",
]
