"""回合过程提示的语义标签：把内部阶段/工具名转成用户可读的中文动作。"""

from __future__ import annotations

THINKING_LABEL = "思考中…"
DEFAULT_TOOL_LABEL = "使用工具中…"
WORKING_LABEL = "处理中…"

# 前缀匹配；带 ``_`` 的前缀按工具组匹配，其余按完整工具名匹配。
_TOOL_ACTIVITY: tuple[tuple[str, str], ...] = (
    (("web_search", "fetch_url"), "网上找资料中…"),
    (("browser_",), "浏览网页中…"),
    (("read_file", "list_dir"), "查看文件中…"),
    (("glob_files", "grep_search", "file_outline"), "搜索代码中…"),
    (("write_file", "edit_file", "apply_patch"), "修改文件中…"),
    (("run_command",), "执行命令中…"),
    (("run_tests",), "运行测试中…"),
    (("run_checks",), "运行检查中…"),
    (("memory_search", "memory_read", "memory_status"), "查找记忆中…"),
    (("memory_remember", "memory_forget"), "更新记忆中…"),
    (("git_",), "处理 Git 中…"),
    (("process_",), "管理进程中…"),
    (
        ("system_info", "list_processes", "disk_usage", "check_port", "service_status"),
        "检查系统状态中…",
    ),
    (("kill_process",), "管理进程中…"),
    (("desktop_",), "操作桌面中…"),
    (("spawn_agent", "list_agents"), "协调子代理中…"),
    (("todo_write", "todo_read"), "整理任务清单中…"),
    (("view_image",), "查看图片中…"),
    (("list_skills", "read_skill", "read_skill_file", "run_skill_script"), "使用技能中…"),
    (("load_tools",), "加载工具中…"),
    (("mcp_",), "调用外部工具中…"),
    (("write_report",), "撰写报告中…"),
)


def tool_activity(tool: str) -> str:
    """返回工具对应的用户可读动作，未知/第三方工具用通用说法。"""
    name = str(tool or "").strip()
    if not name:
        return DEFAULT_TOOL_LABEL
    for prefixes, label in _TOOL_ACTIVITY:
        for prefix in prefixes:
            if name == prefix or (prefix.endswith("_") and name.startswith(prefix)):
                return label
    return DEFAULT_TOOL_LABEL


def activity_label(kind: str, tool: str = "") -> str:
    """按进度事件类型生成标签：thinking -> 思考中…，tool -> 工具动作。"""
    phase = str(kind or "").strip().lower()
    if phase == "thinking":
        return THINKING_LABEL
    if phase == "tool" or str(tool or "").strip():
        return tool_activity(tool)
    return WORKING_LABEL


__all__ = [
    "DEFAULT_TOOL_LABEL",
    "THINKING_LABEL",
    "WORKING_LABEL",
    "activity_label",
    "tool_activity",
]
