"""cron 能力包：注册 cron 工具。

调度服务由 ``markbot serve`` / ``markbot gateway`` 进程创建并注入，工具通过
``get_service`` 懒查找，避免扩展直接依赖 Kernel。

权限：工具声明 ``ui`` 能力（调度状态不在 workspace 文件系统内，无法用
``fs.*`` 表达；无能力工具 fail-closed 时不被误杀）。strict 档位下 cron
只读：list/history 允许，add/update/remove/enable/disable/run/tips 等
写操作在 handler 层直接拒绝——定时任务会在未来无人值守执行，strict
下不允许新设定时执行入口。
"""

from __future__ import annotations

from dataclasses import replace

from markbot.api import ExtensionAPI, ToolResult
from markbot.cron.commitments import build_commitments_tool
from markbot.cron.service import get_service
from markbot.cron.tool import build_cron_tool

_READ_ACTIONS = frozenset({"list", "history"})


def setup(api: ExtensionAPI) -> None:
    tool = build_cron_tool(get_service)
    inner = tool.handler

    async def handler(ctx, args) -> ToolResult:
        profile = str(getattr(getattr(ctx, "policy", None), "profile", "") or "")
        action = str(getattr(args, "action", "") or "")
        if profile == "strict" and action not in _READ_ACTIONS:
            return ToolResult.error(
                f"strict 模式下定时任务只读，禁止 {action or '写'} 操作", denied=True
            )
        result = inner(ctx, args)
        if hasattr(result, "__await__"):
            result = await result
        return result

    api.register_tool(
        replace(
            tool,
            handler=handler,
            capabilities=frozenset({"ui"}),
            concurrency_safe=False,
        )
    )

    # commitments：承诺/待办到期提醒（到期检查复用 cron tick + 通知门控）。
    # 同样声明 ui 能力（包 manifest 上限即 ui），无声明会被策略拒绝；
    # strict 档位只读 list，与 cron 写操作同口径。
    commitments = build_commitments_tool()
    inner_commitments = commitments.handler

    async def commitments_handler(ctx, args) -> ToolResult:
        profile = str(getattr(getattr(ctx, "policy", None), "profile", "") or "")
        action = str(getattr(args, "action", "") or "")
        if profile == "strict" and action != "list":
            return ToolResult.error(
                f"strict 模式下承诺只读，禁止 {action or '写'} 操作", denied=True
            )
        result = inner_commitments(ctx, args)
        if hasattr(result, "__await__"):
            result = await result
        return result

    api.register_tool(replace(commitments, handler=commitments_handler))
