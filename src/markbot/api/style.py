"""终端样式：ANSI 着色、宽度对齐与降级。

只负责展示，不参与任何业务判断。着色是否启用按「显式开关 > 环境变量 > tty」
依次判断，Windows 上先尝试打开 VT 处理；任一步失败都退回纯文本，保证管道、
重定向和 `NO_COLOR` 环境下输出干净。
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
from dataclasses import dataclass

__all__ = [
    "Symbols",
    "box",
    "enabled",
    "pad",
    "paint",
    "set_enabled",
    "symbols",
    "width",
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_VT_ENABLE_FLAG = 0x0004

_CODES = {
    "bold": "1",
    "dim": "2",
    "italic": "3",
    "underline": "4",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
    "gray": "90",
    # 基础 8 色没有橙色，用 256 色板里的 #d78700；paint 会把多段参数用 ';' 拼起来。
    "orange": "38;5;208",
}

_enabled: bool | None = None
_vt_ready: bool | None = None


def _enable_vt() -> bool:
    """Windows 控制台需要显式打开 VT 处理才能解析 ANSI。"""
    global _vt_ready
    if os.name != "nt":
        return True
    if _vt_ready is None:
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            ok = bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
            if ok and mode.value & _VT_ENABLE_FLAG:
                _vt_ready = True
            elif ok:
                _vt_ready = bool(kernel32.SetConsoleMode(handle, mode.value | _VT_ENABLE_FLAG))
            else:
                _vt_ready = False
        except Exception:  # noqa: BLE001 - 任何异常都视为不支持
            _vt_ready = False
    return _vt_ready


def _isatty(stream: object) -> bool:
    probe = getattr(stream, "isatty", None)
    if not callable(probe):
        return False
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001 - 关闭的流等
        return False


def _detect() -> bool:
    mode = os.environ.get("MARKBOT_COLOR", "").strip().lower()
    if mode in {"always", "force", "1", "true", "yes"}:
        # 显式要求着色时不再看终端能力：写进文件/CI 日志也照样带转义序列。
        _enable_vt()
        return True
    if mode in {"never", "none", "0", "false", "no"}:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    # 两个流都是终端才上色：stderr 被重定向时日志里不该混进转义序列。
    if not (_isatty(sys.stdout) and _isatty(sys.stderr)):
        return False
    return _enable_vt()


def enabled() -> bool:
    """当前进程是否输出 ANSI 样式（结果缓存一次）。"""
    global _enabled
    if _enabled is None:
        _enabled = _detect()
    return _enabled


def set_enabled(value: bool | None) -> None:
    """显式覆盖（测试与 `MARKBOT_COLOR` 用）；传 None 恢复自动判断。"""
    global _enabled
    _enabled = value


def paint(text: str, *styles: str) -> str:
    """按语义名给文本加样式；未启用着色时原样返回。"""
    if not text or not styles or not enabled():
        return text
    codes = [_CODES[name] for name in styles if name in _CODES]
    if not codes:
        return text
    return f"\x1b[{';'.join(codes)}m{text}\x1b[0m"


def width(text: str) -> int:
    """显示宽度：忽略 ANSI 序列，全角字符按 2 列计。"""
    total = 0
    for char in _ANSI_RE.sub("", text):
        if unicodedata.combining(char):
            continue
        total += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
    return total


def pad(text: str, target: int) -> str:
    """右侧补空格到目标显示宽度。"""
    return text + " " * max(0, target - width(text))


@dataclass(frozen=True)
class Symbols:
    ok: str
    fail: str
    warn: str
    bullet: str
    arrow: str
    vbar: str
    hbar: str
    tl: str
    tr: str
    bl: str
    br: str


_UNICODE = Symbols(
    ok="✓",
    fail="✗",
    warn="!",
    bullet="·",
    arrow="›",
    vbar="│",
    hbar="─",
    tl="╭",
    tr="╮",
    bl="╰",
    br="╯",
)

_ASCII = Symbols(
    ok="+",
    fail="x",
    warn="!",
    bullet="·",
    arrow=">",
    vbar="|",
    hbar="-",
    tl="+",
    tr="+",
    bl="+",
    br="+",
)

_cached: Symbols | None = None


def _encodable(text: str) -> bool:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def symbols() -> Symbols:
    """当前终端能安全显示的符号集（编码不支持时退回 ASCII）。"""
    global _cached
    if _cached is None:
        probe = _UNICODE.ok + _UNICODE.fail + _UNICODE.arrow + _UNICODE.hbar + _UNICODE.tl
        _cached = _UNICODE if _encodable(probe) else _ASCII
    return _cached


def box(lines: list[str], *, title: str | None = None, padding: int = 2) -> list[str]:
    """把若干行（可含 ANSI）包成圆角框；返回可直接逐行打印的字符串。"""
    sym = symbols()
    inner = max((width(line) for line in lines), default=0)
    if title:
        inner = max(inner, width(title) + 2)
    inner = max(inner, 24)
    span = inner + padding * 2

    if title:
        label = f" {title} "
        left = 1
        right = max(0, span - left - width(label))
        top = (
            sym.tl
            + sym.hbar * left
            + paint(label, "bold")
            + sym.hbar * right
            + sym.tr
        )
    else:
        top = sym.tl + sym.hbar * span + sym.tr
    bottom = sym.bl + sym.hbar * span + sym.br
    edge = paint(sym.vbar, "gray")

    body = [
        f"{edge}{' ' * padding}{pad(line, inner)}{' ' * padding}{edge}" for line in lines
    ]
    return [paint(top, "gray"), *body, paint(bottom, "gray")]
