"""扩展间共享的文本脱敏（命令行、快照等展示给模型前使用）。

只做展示层遮蔽：识别常见的 ``--password=x`` / ``TOKEN=x`` / URL 凭据 /
``Authorization: Bearer x`` 形状。不能替代「密钥不进 argv / 不进上下文」的
源头约束，但能避免进程列表、页面快照把已存在的敏感值原样带回模型。
"""

from __future__ import annotations

import re

_SENSITIVE_KEY = (
    r"(?:password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key|"
    r"auth|credential|private[-_]?key|otp|cvc|cvv)"
)
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # --password=x / --token x / -password x
    (re.compile(rf"(?i)(--?{_SENSITIVE_KEY}(?:=|\s+))(\S+)"), r"\1***"),
    # TOKEN=x / password: x / "secret": "x"
    (
        re.compile(rf"(?i)(\b{_SENSITIVE_KEY}\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]+)"),
        r"\1***",
    ),
    # Authorization: Bearer x / Basic x
    (re.compile(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+"), r"\1***"),
    # scheme://user:pass@host
    (re.compile(r"(?i)(://[^/\s:@]+:)([^/\s@]+)(@)"), r"\1***\3"),
    # ?token=x&...（URL 查询串里的敏感参数）
    (
        re.compile(rf"(?i)([?&]{_SENSITIVE_KEY}=)([^&\s\"']+)"),
        r"\1***",
    ),
)


def redact_text(text: str) -> str:
    out = str(text or "")
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    return out


__all__ = ["redact_text"]
