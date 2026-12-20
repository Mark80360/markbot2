"""技能工具：索引之外按需读取正文，脚本执行走双重关卡。

脚本信任模型：技能 frontmatter 必须声明 ``run_skill_script``（兼容旧名
``run_script``）才允许执行其脚本；非 builtin 来源（learned/project/package，
含 ClawHub 等外部安装）的脚本每次执行前还要用户确认（展示来源、脚本与
参数），unrestricted 档位除外。脚本经执行环境 argv 形式运行，超时由
执行环境杀掉整个进程组；工具外层超时大于脚本超时上限，避免外层先取消
留下孤儿进程。
"""

from __future__ import annotations

import sys

from pydantic import BaseModel, Field

from markbot.api import ExtensionAPI, Tool, ToolResult
from markbot.api.sandbox import run_sandboxed


class ReadSkillIn(BaseModel):
    name: str = Field(description="技能名称")


class ReadSkillFileIn(BaseModel):
    skill: str = Field(description="技能名称")
    path: str = Field(description="技能目录内的相对路径，例如 references/api.md")


class RunScriptIn(BaseModel):
    skill: str = Field(description="技能名称")
    script: str = Field(description="技能目录内的脚本相对路径")
    args: list[str] = Field(default_factory=list, description="脚本参数")
    timeout_s: float = Field(default=30.0, ge=1, le=300)


class ListSkillsIn(BaseModel):
    query: str = Field(
        default="", description="按名称/描述关键词过滤；留空列出全部技能"
    )


def _index(ctx):
    skills = getattr(ctx.session, "skills", None)
    if skills is None:
        raise RuntimeError("当前会话没有技能索引")
    return skills


def _skipped_warning(skills, name: str) -> str | None:
    """技能被跳过时的 warning 文本（frontmatter 不合规等）；不存在返回 ``None``。"""
    marker = f"/{name}/SKILL.md"
    for warning in getattr(skills, "warnings", []) or []:
        if marker in str(warning).replace("\\", "/"):
            return str(warning)
    return None


def _unknown_skill(skills, name: str) -> ToolResult:
    """未知技能时给出可操作的原因：被跳过（frontmatter 不合规）还是根本不存在。"""
    skipped = _skipped_warning(skills, name)
    if skipped:
        return ToolResult.error(f"技能 {name} 存在但未进入索引：{skipped}")
    names = list(skills.names())[:30]
    return ToolResult.error(
        f"未知技能: {name}。当前可用技能：{'、'.join(names) or '（无）'}"
    )


def setup(api: ExtensionAPI) -> None:
    async def list_skills(ctx, args: ListSkillsIn) -> ToolResult:
        skills = _index(ctx)
        finder = getattr(skills, "search", None)
        metas = finder(args.query) if callable(finder) else skills.all()
        if args.query and not metas:
            return ToolResult(content=f"没有匹配「{args.query}」的技能")
        lines = []
        for meta in metas:
            missing = skills.missing_requirements(meta)
            suffix = f"（不可用：{'、'.join(missing)}）" if missing else ""
            lines.append(f"- {meta.name}: {meta.description}{suffix}（{meta.source}）")
        return ToolResult(content="\n".join(lines) or "（无技能）")

    async def read_skill(ctx, args: ReadSkillIn) -> ToolResult:
        skills = _index(ctx)
        try:
            meta, body = skills.read_body(args.name)
        except KeyError:
            skipped = _skipped_warning(skills, args.name)
            reader = getattr(skills, "read_skipped", None)
            raw = reader(args.name) if (skipped and reader is not None) else None
            if raw is not None:
                # 技能进不了索引时把原文交给模型（只读）：否则 read_file 被学习层
                # 保护挡住，模型只能凭猜测重写 frontmatter，越改越坏。
                path, text = raw
                return ToolResult(
                    content=(
                        f"技能 {args.name} 未进入索引：{skipped}\n"
                        "以下是 SKILL.md 原文（只读）。修好后用 "
                        f'memory_remember(target="skill", name="{args.name}", '
                        "description=..., steps=[...]) 整篇重写。\n\n"
                        f"{text}"
                    ),
                    # 仍然标成失败：技能确实没进索引，事件日志与统计不能因此变绿
                    is_error=True,
                    details={"path": str(path), "skipped": skipped, "raw": True},
                )
            return _unknown_skill(skills, args.name)
        return ToolResult(
            content=f"# {meta.name}\n\n{body}",
            details={"path": str(meta.path), "source": meta.source},
        )

    async def read_skill_file(ctx, args: ReadSkillFileIn) -> ToolResult:
        skills = _index(ctx)
        try:
            meta, target, text = skills.read_asset(args.skill, args.path)
        except KeyError:
            return _unknown_skill(skills, args.skill)
        except PermissionError as exc:
            return ToolResult.error(str(exc))
        except FileNotFoundError:
            return ToolResult.error(f"技能内文件不存在: {args.path}")
        return ToolResult(
            content=text or "（空文件）",
            details={"skill": meta.name, "path": str(target)},
        )

    async def run_skill_script(ctx, args: RunScriptIn) -> ToolResult:
        skills = _index(ctx)
        meta = skills.get(args.skill)
        if meta is None:
            return ToolResult.error(f"未知技能: {args.skill}")
        allowed = set(meta.allowed_tools or ())
        if not ({"run_skill_script", "run_script", "*"} & allowed):
            return ToolResult.error(
                f"技能 {args.skill} 未声明 run_skill_script 权限"
            )
        if len(args.args) > 32 or any(len(item) > 4096 for item in args.args):
            return ToolResult.error("脚本参数过多或过长（上限 32 个、每个 4096 字符）")
        skill_dir = meta.path.parent.resolve()
        script = (skill_dir / args.script).resolve()
        try:
            script.relative_to(skill_dir)
        except ValueError:
            return ToolResult.error(f"脚本越界: {args.script}")
        if not script.is_file():
            return ToolResult.error(f"脚本不存在: {args.script}")
        if script.stat().st_size > 1024 * 1024:
            return ToolResult.error("脚本过大（上限 1 MB），已拒绝执行")
        # 非 builtin 来源的脚本逐次确认：外部安装/学习层技能的代码
        # 不应因为 frontmatter 自行声明了权限就静默执行
        source = str(getattr(meta, "source", "") or "")
        profile = str(getattr(getattr(ctx, "policy", None), "profile", "") or "")
        if source != "builtin" and profile != "unrestricted":
            confirm = getattr(ctx, "confirm", None)
            approved = bool(
                confirm
                and await confirm(
                    "确认执行技能脚本",
                    f"技能 {args.skill}（来源：{source or '未知'}）的脚本 "
                    f"{args.script}，参数：{args.args}",
                )
            )
            if not approved:
                return ToolResult.error(
                    "permission denied: 用户未确认执行技能脚本"
                    "（非 builtin 来源的脚本需要逐次确认；无人值守的任务无法确认）",
                    denied=True,
                )
        if script.suffix == ".py":
            cmd = [sys.executable, str(script), *args.args]
        elif script.suffix in {".sh", ".bash"}:
            cmd = ["bash", str(script), *args.args]
        else:
            return ToolResult.error(f"不支持的脚本类型: {script.suffix}")
        timeout_s = min(args.timeout_s, 300.0)
        # 优先走执行环境（OS 级隔离、统一超时策略）；旧执行环境没有 exec_argv 时退回
        exec_argv = getattr(getattr(ctx, "env", None), "exec_argv", None)
        if callable(exec_argv):
            # 学习层技能目录位于受保护的 MarkBot home 内：只读开放本技能目录，其余仍受保护
            try:
                result = await exec_argv(
                    cmd, cwd=skill_dir, timeout_s=timeout_s, readable=(skill_dir,)
                )
            except TypeError:  # 旧执行环境的 exec_argv 不接受 readable
                result = await exec_argv(cmd, cwd=skill_dir, timeout_s=timeout_s)
        else:
            result = await run_sandboxed(cmd, cwd=skill_dir, timeout_s=timeout_s)
        content = result.combined()
        if getattr(result, "timed_out", False):
            return ToolResult(
                content=f"脚本超时（{timeout_s:g}s）已被终止（含子进程组）\n{content}",
                is_error=True,
                details={"returncode": result.returncode, "timed_out": True},
            )
        if not result.ok:
            return ToolResult(
                content=content or f"脚本失败，退出码 {result.returncode}",
                is_error=True,
                details={"returncode": result.returncode},
            )
        return ToolResult(content=content or "（无输出）")

    api.register_tool(
        Tool(
            name="list_skills",
            description="列出可用技能；可用 query 按名称/描述关键词检索",
            params=ListSkillsIn,
            handler=list_skills,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )
    api.register_tool(
        Tool(
            name="read_skill",
            description="读取技能正文；技能索引里只有名称与描述",
            params=ReadSkillIn,
            handler=read_skill,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )
    api.register_tool(
        Tool(
            name="read_skill_file",
            description="读取技能目录内的附带文件（references/assets 等）",
            params=ReadSkillFileIn,
            handler=read_skill_file,
            capabilities=frozenset({"ui"}),
            safe_readonly=True,
        )
    )
    api.register_tool(
        Tool(
            name="run_skill_script",
            description="执行技能目录内声明的脚本",
            params=RunScriptIn,
            handler=run_skill_script,
            # 后缀白名单（见 handler）只允许 .py / .sh / .bash：声明必须覆盖两个解释器，
            # 只写 exec:python 会让策略对实际会跑的 bash 视而不见
            capabilities=frozenset({"exec:python", "exec:bash"}),
            # 外层超时必须大于脚本超时上限（300s），否则外层先取消、
            # 内层进程组来不及被杀干净
            timeout_s=330.0,
        )
    )


__all__ = ["setup"]
