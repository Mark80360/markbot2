"""受限命令执行工具（默认需要用户确认）。

命令通过 ``ctx.env.exec`` 执行；执行环境决定沙箱、工作目录与超时策略。

密钥注入：模型在 ``secrets`` 里写密钥名，命令里用 ``$NAME`` 引用；值由工具在执行时
以环境变量注入，模型、会话归档与日志里只出现名称。能注入哪些密钥、给哪些程序用，
由 ``[permissions.secret_env]`` 决定（``PermissionPolicy.check_secret_injection``）。
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from pydantic import BaseModel, Field

from markbot.api import ExtensionAPI, Tool, ToolResult
from markbot.extensions import _tracking as tracking

# 命令自身的超时上限。外层工具超时必须比它长：让内层先超时、杀掉进程组并带回已有输出，
# 而不是外层先取消（旧值外层 120s、内层最长 600s，长命令总是被外层打断）。
MAX_COMMAND_TIMEOUT_S = 600.0
_OUTER_MARGIN_S = 15.0


class RunIn(BaseModel):
    command: str = Field(
        description="要执行的 shell 命令；需要密钥时用 \"$NAME\" 引用",
        json_schema_extra={"x-markbot-role": "command"},
    )
    timeout_s: float = Field(
        default=120.0,
        ge=1,
        le=600,
        description="超时秒数；构建/安装/测试类命令请显式调大，或改用 process_start 后台运行",
    )
    secrets: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="需要注入为环境变量的密钥名（只写名称，不写值）",
    )


# 真实测试/检查/构建命令的识别（ADR 0012 验证闭环）。
#
# 旧实现是全文正则：``echo pytest``、``grep -r pytest .``、``cat pytest.ini``
# 都算「验证过」，退出码 0 就放行。现按命令段解析：每段的程序名（剥掉
# 环境赋值、sudo/time/nice、路径与 .exe 后缀）必须是已知验证工具，且
# 退出码必须能代表它——验证段之后跟 ``;`` / ``||`` / 管道时，整体退出码
# 是后面命令的（``pytest; echo done``、``pytest || true``），不算验证。
_VERIFY_PROGRAMS = frozenset({
    "pytest", "py.test", "tox", "nox", "ruff", "flake8", "mypy", "pyright",
    "pylint", "eslint", "tsc", "jest", "vitest", "mocha", "ava",
})
_VERIFY_SUBCOMMANDS = {
    "go": {"test", "vet", "build"},
    "cargo": {"test", "check", "build", "clippy"},
    "mvn": {"test", "verify", "package"},
    "gradle": {"test", "check", "build"},
    "gradlew": {"test", "check", "build"},
    "make": {"test", "check", "lint"},
    "dotnet": {"test", "build"},
    "swift": {"test", "build"},
}
_PACKAGE_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
_PACKAGE_SCRIPTS = {"test", "lint", "build", "typecheck", "check"}
_PYTHON_MODULES = {"pytest", "unittest", "mypy", "ruff", "flake8", "pylint", "pyright"}
_WRAPPERS = {"sudo", "time", "nice", "command", "env", "xargs"}
_INFO_FLAGS = {"--version", "-v", "--help", "-h", "version", "--collect-only", "--co"}
# 分段必须尊重引号/转义；单个 &（后台）与 |& 同样会掩盖验证段退出码
_SEGMENT_SPLIT = re.compile(r"(\|\||&&|\|&|;|\||&|\n)")
_OPERATORS = frozenset({"||", "&&", "|", "|&", ";", "&", "\n"})


def _split_segments(text: str) -> tuple[list[str], list[str]] | None:
    """按 shell 引号/转义规则分段；词法不确定（未闭合引号/尾随转义）返回 None。"""
    segments: list[str] = []
    operators: list[str] = []
    buf: list[str] = []
    quote = ""
    index = 0
    size = len(text)

    def flush() -> None:
        segments.append("".join(buf).strip())
        buf.clear()

    while index < size:
        ch = text[index]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = ""
            index += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and index + 1 < size:
                buf.append(text[index + 1])
                index += 2
                continue
            if ch == '"':
                quote = ""
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            index += 1
            continue
        if ch == "\\":
            if index + 1 >= size:
                return None
            buf.append(ch)
            buf.append(text[index + 1])
            index += 2
            continue
        op = ""
        if ch == "&":
            if index + 1 < size and text[index + 1] == "&":
                op = "&&"
                index += 2
            else:
                op = "&"
                index += 1
        elif ch == "|":
            if index + 1 < size and text[index + 1] == "|":
                op = "||"
                index += 2
            elif index + 1 < size and text[index + 1] == "&":
                op = "|&"
                index += 2
            else:
                op = "|"
                index += 1
        elif ch == ";":
            op = ";"
            index += 1
        elif ch == "\n":
            op = "\n"
            index += 1
        if op:
            flush()
            operators.append(op)
            continue
        buf.append(ch)
        index += 1
    if quote:
        return None
    flush()
    return segments, operators


def _segment_argv(segment: str) -> list[str]:
    segment = segment.strip().strip("()")
    if not segment:
        return []
    try:
        argv = shlex.split(segment, posix=True)
    except ValueError:
        argv = segment.split()
    # 剥掉 VAR=value 环境赋值与包装器（sudo/time/nice/env VAR=value ...）
    while argv:
        head = argv[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", head):
            argv = argv[1:]
            continue
        name = Path(head).name.lower().removesuffix(".exe")
        if name in _WRAPPERS:
            argv = argv[1:]
            # env/nice 可能带选项；只剥明显的 -x 选项，命令本体保留
            while argv and argv[0].startswith("-") and "=" not in argv[0]:
                argv = argv[1:]
            continue
        break
    return argv


def _is_verify_argv(argv: list[str]) -> bool:
    if not argv:
        return False
    program = Path(argv[0]).name.lower().removesuffix(".exe")
    args = [a.lower() for a in argv[1:]]
    if any(a in _INFO_FLAGS for a in args):
        return False
    if program in _VERIFY_PROGRAMS:
        # ruff 只认 check/format --check；裸 ruff 是帮助信息
        if program == "ruff":
            return bool(args) and args[0] in {"check", "format"}
        return True
    if program in {"python", "python3", "py"} or re.fullmatch(r"python3\.\d+", program):
        return len(args) >= 2 and args[0] == "-m" and args[1] in _PYTHON_MODULES
    if program in {"uv", "poetry", "pipenv", "hatch"}:
        # uv run pytest / poetry run ruff check ...
        return len(args) >= 2 and args[0] == "run" and _is_verify_argv(argv[2:])
    if program in {"npx", "pnpm", "yarn", "bunx"} and args and args[0] in _VERIFY_PROGRAMS:
        return _is_verify_argv(argv[1:])
    if program in _PACKAGE_RUNNERS:
        rest = args[1:] if args and args[0] == "run" else args
        return bool(rest) and rest[0] in _PACKAGE_SCRIPTS
    if program == "node":
        return bool(args) and args[0] == "--test"
    subcommands = _VERIFY_SUBCOMMANDS.get(program)
    if subcommands:
        return any(a in subcommands for a in args if not a.startswith("-"))
    return False


def is_verification_command(command: str) -> bool:
    """命令是否真的跑了测试/检查，且整体退出码能代表验证结果。"""
    text = str(command or "").strip()
    if not text:
        return False
    parsed = _split_segments(text)
    if parsed is None:
        return False
    segments, operators = parsed
    pipefail = "pipefail" in text
    for index, segment in enumerate(segments):
        if not _is_verify_argv(_segment_argv(segment)):
            continue
        # 验证段之后的连接方式决定退出码归谁：
        # - 无后续段：退出码就是验证的；
        # - && 后续：整体 0 意味着验证段为 0；
        # - ; / || / |（无 pipefail）/ & / |&：退出码被掩盖或后台化，不算。
        following = operators[index] if index < len(operators) else ""
        if following in ("", "&&"):
            return True
        if following in ("|", "|&") and pipefail:
            return True
        # 本段被掩盖；继续看后面的段是否还有可信的验证
    return False


def _injectable(config) -> list[str]:
    permissions = (config or {}).get("permissions") or {}
    raw = permissions.get("secret_env") or {}
    names = raw if isinstance(raw, (list, tuple)) else list(raw)
    return sorted(str(name) for name in names if str(name).strip())


def _description(names: list[str]) -> str:
    base = "在受限环境中执行 shell 命令并返回输出。"
    if not names:
        return base + "当前没有可注入的密钥；不要读取配置文件或日志去找密钥值。"
    example = names[0]
    return (
        base
        + "需要密钥时把密钥名放进 secrets，命令里用 \"$NAME\" 引用，例如 "
        + f"secrets=[\"{example}\"]、command='curl -H \"Authorization: Bearer ${example}\" …'。"
        + "密钥值由系统在执行时注入，你看不到也不需要知道；不要把密钥值写进命令、文件或回复，"
        + "不要回显、编码、拆分或还原被遮蔽为 [REDACTED] 的内容。"
        + f"可注入的密钥：{'、'.join(names)}。"
    )


def setup(api: ExtensionAPI) -> None:
    async def run_command(ctx, args: RunIn) -> ToolResult:
        env: dict[str, str] = {}
        names = list(dict.fromkeys(name.strip() for name in args.secrets if name.strip()))
        if names:
            check = getattr(ctx.policy, "check_secret_injection", None)
            if check is None:
                return ToolResult.error("当前权限策略不支持密钥注入", denied=True)
            decision = check(names, args.command)
            if not decision.allowed:
                return ToolResult.error(f"permission denied: {decision.reason}", denied=True)
            for name in names:
                try:
                    env[name] = ctx.secret(name)
                except KeyError:
                    return ToolResult.error(
                        f"未配置密钥: {name}（写在 secrets.toml 或 env:NAME 引用中）"
                    )
        timeout_s = min(args.timeout_s, MAX_COMMAND_TIMEOUT_S)
        # shell 改文件不经 fs 工具：命令前后 git status 差分补记 file_changes，
        # 否则 sed -i / 重定向改代码后验证闭环看不到改动（防绕过 enforce）。
        root = getattr(ctx.env, "root", None)
        before = await tracking.git_status_snapshot_async(root, ctx.env)
        if env:
            result = await ctx.env.exec(args.command, timeout_s=timeout_s, env=env)
        else:
            # 不需要注入时保持旧调用形状，兼容未实现 env 参数的执行环境
            result = await ctx.env.exec(args.command, timeout_s=timeout_s)
        content = result.combined()
        details = {"returncode": result.returncode}
        session = getattr(ctx, "session", None)
        changed = tracking.record_git_diff(
            session, before, await tracking.git_status_snapshot_async(root, ctx.env)
        )
        if changed:
            details["file_changes"] = changed[:50]
        if is_verification_command(args.command):
            # 只有真实验证命令 + 退出码 0 才算通过；失败只记录不刷新
            # verified_at（见 _tracking.mark_verified）。
            tracking.mark_verified(
                session,
                ok=bool(result.ok and result.returncode == 0 and not result.timed_out),
                kind="command",
                summary=args.command[:200],
            )
        if names:
            details["secrets"] = names
        if not result.ok:
            details["timed_out"] = result.timed_out
            if result.timed_out:
                # 只说「超时」时模型往往原样重跑；这里给出可执行的降级方向
                hint = (
                    f"命令在 {timeout_s:g}s 内没有结束，已被终止。不要原样重试："
                    "先缩小处理的数据量/输出量，确认程序没有在等待 stdin，"
                    "或拆成更小的步骤；构建/安装这类必然超过这个时长的命令，"
                    f"请调大 timeout_s（上限 {MAX_COMMAND_TIMEOUT_S:g}s）或改用 process_start 后台运行。"
                )
                content = f"{content}\n{hint}" if content else hint
            return ToolResult(
                content=content or f"命令失败，退出码 {result.returncode}",
                is_error=True,
                details=details,
            )
        return ToolResult(content=content or "（无输出）", details=details)

    api.register_tool(
        Tool(
            name="run_command",
            description=_description(_injectable(api.config)),
            params=RunIn,
            handler=run_command,
            capabilities=frozenset({"exec:*"}),
            timeout_s=MAX_COMMAND_TIMEOUT_S + _OUTER_MARGIN_S,
        )
    )


__all__ = ["RunIn", "is_verification_command", "setup"]
