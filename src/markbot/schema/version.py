"""版本号：``markbot.schema`` 是唯一兼容性判断依据。"""

from __future__ import annotations

SCHEMA_VERSION = "1.2.0"  # 1.2：会话元数据新增 active_tools（按需加载工具跨归档恢复）
API_VERSION = "1.0"
MIN_PYTHON = (3, 12)

__all__ = ["API_VERSION", "MIN_PYTHON", "SCHEMA_VERSION"]
