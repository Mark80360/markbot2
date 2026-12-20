"""按需工具加载：把浏览器、表格、Git 进阶、进程、系统诊断等不常用工具按需注入。

工具列表里常驻工具越少，每轮请求的固定 token 越少、模型选型越稳定。
本扩展只注册一个元工具 ``load_tools``，真正的注册表与激活状态由 Kernel 提供
（``ctx.tool_catalog``），扩展只依赖 ``markbot.api``。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from markbot.api import ExtensionAPI, Tool, ToolResult


class LoadToolsIn(BaseModel):
    names: list[str] = Field(
        default_factory=list,
        description=(
            "要加载的工具名（也可写工具组前缀，如 browser、xlsx、git、process、sysops、"
            "或 MCP 服务前缀 mcp_<server>）"
        ),
    )
    query: str = Field(
        default="",
        description=(
            "按关键词、工具组或 MCP 服务名搜索并加载未常驻工具；"
            "留空且 names 为空时只列出目录"
        ),
    )


def setup(api: ExtensionAPI) -> None:
    async def load_tools(ctx, args: LoadToolsIn) -> ToolResult:
        catalog = getattr(ctx, "tool_catalog", None)
        if catalog is None:
            return ToolResult.error("当前环境不支持按需加载工具")
        outcome = catalog.activate(names=list(args.names), query=args.query)
        lines: list[str] = []
        activated = outcome.get("activated") or []
        already = outcome.get("already") or []
        unknown = outcome.get("unknown") or []
        if activated:
            lines.append(
                "已加载工具（后续步骤可直接调用）：" + "、".join(activated)
            )
        if already:
            lines.append("已在可用列表中：" + "、".join(already))
        if unknown:
            lines.append("未找到匹配的未加载工具：" + "、".join(unknown))
        rows = outcome.get("catalog") or []
        if rows:
            lines.append("可用但尚未加载的工具：")
            for row in rows[:40]:
                lines.append(f"- {row['name']}: {row['summary']}")
            if len(rows) > 40:
                lines.append(f"…还有 {len(rows) - 40} 个")
            lines.append("确定要用的工具后用 load_tools(names=[...]) 一次加载。")
        elif not activated and not already:
            lines.append(
                "没有匹配的工具。可调用 load_tools() 不带参数查看全部未加载工具。"
            )
        details = {
            "activated": list(activated),
            "already": list(already),
            "unknown": list(unknown),
        }
        return ToolResult(content="\n".join(lines), details=details)

    api.register_tool(
        Tool(
            name="load_tools",
            description=(
                "加载未常驻的工具定义（浏览器 browser_*、表格 xlsx_*、Git 进阶 git_*、"
                "后台进程 process_*、系统诊断 sysops_*、桌面 desktop_*、cron，"
                "以及已接入的 MCP 服务工具 mcp_*）。按名字、关键词或 MCP 服务前缀搜索并加载。"
            ),
            params=LoadToolsIn,
            handler=load_tools,
            # 只激活工具定义；被激活工具各自仍走权限策略
            capabilities=frozenset({"ui"}),
        )
    )


__all__ = ["setup"]
