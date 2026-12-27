"""会话控制命令的统一实现（``/stop``、``/status``、``/btw``）。

渠道（飞书、Web UI、脚本）只负责把用户输入转发到 ``POST /commands``，命令语义与
formatting 都留在这里，避免每个渠道各写一套。命令处理器只操作 Kernel / TaskManager，
不依赖任何具体渠道。

核心命令：

- ``/stop``（``/cancel``、``停止``）：取消该会话正在执行和排队中的任务；
- ``/status``（``/tasks``、``状态``）：回合进度 + 最近任务；
- ``/btw <text>``（``插话``）：把补充要求插入**正在执行**的回合，不新起一轮；
- ``/help``（``帮助``）：列出核心命令。

渠道私有命令（如飞书的 ``/new``、``/allow``、``/project``）仍留在渠道里，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from markbot.kernel.app import MAX_INJECT_CHARS
from markbot.kernel.progress import WORKING_LABEL, tool_activity

# 规范名 <- 用户输入的第一个词（不区分大小写）
ALIASES: dict[str, str] = {
    "/stop": "stop",
    "/cancel": "stop",
    "停止": "stop",
    "/status": "status",
    "/tasks": "status",
    "状态": "status",
    "/btw": "btw",
    "插话": "btw",
    "/help": "help",
    "帮助": "help",
}

HELP_TEXT = (
    "可用命令：\n"
    "/stop — 停止当前任务（排队中的同会话任务也会取消）\n"
    "/status — 查看当前回合进度与最近任务\n"
    "/btw <补充要求> — 在任务执行中插入补充要求，不新起一轮\n"
    "/help — 显示本帮助"
)


@dataclass(slots=True)
class CommandResult:
    """命令执行结果；``status`` 直接作为 HTTP 状态码返回。"""

    ok: bool
    text: str
    status: int = 200
    data: dict[str, Any] = field(default_factory=dict)


def parse_command(text: str) -> tuple[str, str] | None:
    """把一行文本解析成 ``(规范命令名, 参数)``；不是核心命令时返回 None。

    只按第一个空白切分：``/btw 先别删旧数据`` -> ``("btw", "先别删旧数据")``。
    中文命令后面直接跟内容（没有空格）时不识别，避免误吞普通聊天。
    """
    stripped = (text or "").strip()
    if not stripped:
        return None
    parts = stripped.split(None, 1)
    head = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    name = ALIASES.get(head.lower())
    if name is None:
        return None
    return name, rest


def format_status(data: dict[str, Any]) -> str:
    """把 ``Kernel.turn_status`` + 任务列表渲染成纯文本（渠道只负责发送）。"""
    lines: list[str] = []
    tasks = data.get("tasks") or []
    queued = sum(1 for item in tasks if item.get("state") == "queued")
    if data.get("running"):
        tool = data.get("current_tool")
        activity = str(data.get("activity") or "").strip()
        if not activity:
            activity = tool_activity(str(tool)) if tool else WORKING_LABEL
        lines.append(
            f"▶️ 正在执行：{activity} · 第 {data.get('steps', 0)} 步，已调用工具 "
            f"{data.get('tool_calls', 0)} 次，已用 {data.get('elapsed_s', 0)}s"
        )
        if tool:
            lines.append(f"当前工具：{tool}")
    else:
        lines.append(
            "当前没有正在执行的回合。" + (f"（{queued} 个任务排队中）" if queued else "")
        )
    todos = data.get("todos") or []
    if todos:
        marks = {"pending": "⬜", "in_progress": "🔄", "completed": "✅", "cancelled": "➖"}
        done = sum(1 for item in todos if item.get("status") == "completed")
        lines.append(f"任务清单（{done}/{len(todos)}）:")
        lines.extend(
            f"{marks.get(item.get('status'), '⬜')} {item.get('content', '')}"
            for item in todos[:15]
        )
    for task in tasks[:5]:
        state = "排队中" if task.get("state") == "queued" else task.get("state")
        lines.append(
            f"- {state} · {task.get('prompt_preview', '')} · {task.get('elapsed_s', 0)}s"
        )
    lines.append("发送 /stop 停止当前任务，/btw <要求> 在任务执行中补充要求。")
    return "\n".join(lines)


_SESSION_COMMANDS = frozenset({"stop", "status", "btw"})


class SessionCommands:
    """核心命令注册表；Kernel/TaskManager 由服务端注入。"""

    def __init__(self, kernel: Any, tasks: Any = None) -> None:
        self.kernel = kernel
        self.tasks = tasks

    # ------------------------------------------------------------------ 入口
    def execute_line(
        self,
        text: str,
        *,
        session_id: str | None = None,
        chat_id: str | None = None,
    ) -> CommandResult | None:
        parsed = parse_command(text)
        if parsed is None:
            return None
        name, args = parsed
        return self.execute(name, args, session_id=session_id, chat_id=chat_id)

    def execute(
        self,
        name: str,
        args: str = "",
        *,
        session_id: str | None = None,
        chat_id: str | None = None,
    ) -> CommandResult | None:
        canonical = ALIASES.get(str(name or "").strip().lower(), str(name or "").strip().lower())
        handler = getattr(self, f"_cmd_{canonical}", None)
        if handler is None:
            return None
        if canonical in _SESSION_COMMANDS and not session_id and chat_id:
            session_id, error = self._resolve_session_for_chat(chat_id)
            if error is not None:
                return error
        return handler(args, session_id)

    def _resolve_session_for_chat(
        self, chat_id: str
    ) -> tuple[str | None, CommandResult | None]:
        """没有本地会话映射时，按 chat_id 在活跃任务里定位会话。

        话题隔离下同一聊天的不同话题/顶层消息各自是独立 chat_key；控制命令
        另发顶层消息时本地查不到映射，但任务记录里仍带着 notify.chat_id。
        只在唯一活跃会话时自动定位，多个会话要求用户指明，避免误取消。
        """
        if self.tasks is None:
            return None, None
        try:
            tasks = self.tasks.list(active=True, limit=100)
        except TypeError:
            # 兼容只实现 session_id/limit 参数的测试桩或旧实现
            tasks = self.tasks.list(limit=100)
        sessions: list[str] = []
        for task in tasks:
            if isinstance(task, dict):
                notify = task.get("notify") or {}
                state = task.get("state")
                session_id = task.get("session_id")
            else:
                notify = getattr(task, "notify", None) or {}
                state = getattr(task, "state", None)
                session_id = getattr(task, "session_id", None)
            if state is not None and state not in {"queued", "running"}:
                continue
            if not isinstance(notify, dict):
                continue
            if str(notify.get("chat_id") or "") != chat_id:
                continue
            sid = str(session_id or "")
            if sid and sid not in sessions:
                sessions.append(sid)
        if len(sessions) == 1:
            return sessions[0], None
        if len(sessions) > 1:
            return None, CommandResult(
                False,
                f"这个聊天里有 {len(sessions)} 个进行中的会话，无法确定要操作哪一个。"
                "请引用原任务消息或在对应话题内发送这条命令。",
                409,
            )
        return None, None

    def names(self) -> list[str]:
        return sorted({name for name in ALIASES.values()})

    # ------------------------------------------------------------------ 命令
    def _cmd_stop(self, args: str, session_id: str | None) -> CommandResult:
        if not session_id:
            return CommandResult(False, "当前没有进行中的会话。", 409)
        cancelled: list[str] = []
        if self.tasks is not None:
            cancelled = self.tasks.cancel_session(session_id)
        direct = bool(self.kernel.cancel(session_id))
        if cancelled or direct:
            return CommandResult(True, "已请求停止当前任务，已完成的部分会保留。")
        return CommandResult(True, "当前没有正在执行的任务。")

    def _cmd_status(self, args: str, session_id: str | None) -> CommandResult:
        if not session_id:
            return CommandResult(False, "当前没有进行中的会话。", 409)
        info = self.kernel.turn_status(session_id)
        if self.tasks is not None:
            info["tasks"] = [
                item.as_dict() for item in self.tasks.list(session_id=session_id, limit=5)
            ]
        return CommandResult(True, format_status(info), data={"status": info})

    def _cmd_btw(self, args: str, session_id: str | None) -> CommandResult:
        if not session_id:
            return CommandResult(False, "当前没有进行中的会话。", 409)
        text = (args or "").strip()
        if not text:
            return CommandResult(False, "用法：/btw <要补充的要求>", 400)
        if len(text) > MAX_INJECT_CHARS:
            return CommandResult(
                False, f"插话太长（上限 {MAX_INJECT_CHARS} 字），请精简后重发。", 400
            )
        accepted, reason = self.kernel.inject(session_id, text)
        if accepted:
            return CommandResult(True, "已插入当前任务，模型会在下一步看到并调整。")
        if reason == "not_running":
            queued = False
            if self.tasks is not None:
                queued = any(
                    item.state == "queued"
                    for item in self.tasks.list(session_id=session_id, active=True, limit=5)
                )
            if queued:
                return CommandResult(
                    False,
                    "任务还在排队，尚未开始执行；等它开始后再用 /btw，或发送 /status 查看进度。",
                    409,
                )
            return CommandResult(
                False,
                "当前没有正在执行的任务。/btw 只能补充正在执行的任务；"
                "如果任务已结束，请直接发送新消息。",
                409,
            )
        return CommandResult(False, "插话没有生效，请稍后重试。", 409)

    def _cmd_help(self, args: str, session_id: str | None) -> CommandResult:
        return CommandResult(True, HELP_TEXT)


__all__ = [
    "ALIASES",
    "HELP_TEXT",
    "MAX_INJECT_CHARS",
    "CommandResult",
    "SessionCommands",
    "format_status",
    "parse_command",
]
