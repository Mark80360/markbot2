"""MarkBot2：跑在本机的自托管个人 AI 助手。

Kernel 只认识 ``markbot.api`` / ``markbot.schema``，不 import 任何具体扩展；
能力经代码扩展、技能、分发包与学习层四条车道挂载。
"""

from markbot.schema.version import API_VERSION, SCHEMA_VERSION

__version__ = "0.1.3"

__all__ = ["API_VERSION", "SCHEMA_VERSION", "__version__"]
