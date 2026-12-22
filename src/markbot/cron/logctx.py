"""日志关联字段：turn_id + session_id 经 contextvars 传播到每条日志。

放在 cron 层是因为 server / cli / cron 三方都要用，而依赖方向只允许
``server -> cron``、``cli -> cron``（kernel 不归 E 线，且不应为日志
关联新增 kernel 依赖）。回合入口（server execute_chat、cron runner、
cli 一次性执行）用 :func:`bind_log_context` 绑定，日志 handler 经
:class:`LogContextFilter` 把字段写进 LogRecord，formatter 引用
``%(turn_id)s`` / ``%(session_id)s`` 即可。
"""

from __future__ import annotations

import contextvars
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

_TURN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("markbot_turn_id", default="-")
_SESSION_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "markbot_session_id", default="-"
)

LOG_FORMAT = (
    "[%(threadName)s] %(levelname)s %(name)s "
    "turn=%(turn_id)s session=%(session_id)s: %(message)s"
)


def new_turn_id() -> str:
    return uuid.uuid4().hex[:12]


@contextmanager
def bind_log_context(
    *, session_id: str = "", turn_id: str = ""
) -> Iterator[str]:
    """绑定本回合的关联字段；返回实际使用的 turn_id。"""
    turn_token = _TURN_ID.set(turn_id or new_turn_id())
    session_token = _SESSION_ID.set(session_id or "-")
    try:
        yield _TURN_ID.get()
    finally:
        _TURN_ID.reset(turn_token)
        _SESSION_ID.reset(session_token)


def current_turn_id() -> str:
    return _TURN_ID.get()


def current_session_id() -> str:
    return _SESSION_ID.get()


class LogContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "turn_id"):
            record.turn_id = _TURN_ID.get()  # type: ignore[attr-defined]
        if not hasattr(record, "session_id"):
            record.session_id = _SESSION_ID.get()  # type: ignore[attr-defined]
        return True


def install_log_context() -> None:
    """给 root logger 的 handler 装过滤器与带关联字段的 formatter（幂等）。"""
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, LogContextFilter) for f in handler.filters):
            handler.addFilter(LogContextFilter())
        formatter = handler.formatter
        fmt = getattr(formatter, "_fmt", "") or ""
        if "turn_id" not in fmt:
            handler.setFormatter(logging.Formatter(LOG_FORMAT))


__all__ = [
    "LOG_FORMAT",
    "LogContextFilter",
    "bind_log_context",
    "current_session_id",
    "current_turn_id",
    "install_log_context",
    "new_turn_id",
]
