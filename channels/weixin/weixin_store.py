"""微信渠道本地存储：实现见 channels/_shared.py 的 ChannelStore（两渠道共用）。"""

from __future__ import annotations

import sys
from pathlib import Path

_CHANNELS_DIR = str(Path(__file__).resolve().parents[1])
if _CHANNELS_DIR not in sys.path:
    sys.path.insert(0, _CHANNELS_DIR)
from _shared import ChannelStore


class Store(ChannelStore):
    def __init__(self, path: Path) -> None:
        super().__init__(path, topic_reply=False)
