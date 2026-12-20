"""能力清单、运行时权限策略与路径匹配。

能力语法：``fs.read:<glob>`` / ``fs.write:<glob>`` / ``net:<host>`` /
``exec:<program>`` / ``secret:<name>`` / ``ui``。
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePath
from typing import Any
from urllib.parse import urlsplit

from markbot.api.sandbox import ENV_ALLOWLIST
from markbot.api.tool import Tool
from markbot.kernel.config import PermissionConfig
from markbot.kernel.paths import PathGuard
from markbot.kernel.turn import turn_grants

FS_READ = "fs.read"
FS_WRITE = "fs.write"
NET = "net"
EXEC = "exec"
SECRET = "secret"
UI = "ui"
# 浏览器与桌面控制（ADR 0014）：browser:<域名|*>、desktop:<应用|*>
BROWSER = "browser"
DESKTOP = "desktop"

_KINDS = {FS_READ, FS_WRITE, NET, EXEC, SECRET, UI, BROWSER, DESKTOP}
_PATH_KEYS = {"path", "paths", "file", "files", "dir", "directory", "target", "src", "dest", "cwd"}
_URL_KEYS = {"url", "urls", "host", "hosts"}
_EXEC_KEYS = {"command", "program", "cmd"}
_DRIVE = re.compile(r"^[A-Za-z]:/")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 命令替换/进程替换里的程序无法静态识别：注入密钥时一律拒绝
_SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(")
_OPERATOR_CHARS = frozenset(";&|()<>")
_PREFIX_TOKENS = frozenset({"!", "{", "}", "time"})
# wrapper 程序：自身不是最终执行者，真实程序在它的参数里。值为「单独占用一个参数」的
# 选项；其余选项按无值处理。放行判断必须把 wrapper 与被包装的程序都算上。
_WRAPPERS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "timeout": frozenset(),
    "nohup": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-p"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "setsid": frozenset(),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-C", "-p", "-h", "-r", "-t", "-T"}),
    "su": frozenset({"-c", "--command", "-g", "-G", "-s", "-u"}),
    "doas": frozenset({"-u", "-C", "-L"}),
    "xargs": frozenset({"-I", "-i", "-n", "-P", "-d", "-s", "-a", "-E", "-L", "-l"}),
    "taskset": frozenset({"-p"}),
    "chrt": frozenset({"-p"}),
}
# 这些 wrapper 在程序之前还有一个裸位置参数（timeout 的时长）
_WRAPPER_POSITIONAL = frozenset({"timeout"})
# find 之类把被执行的程序放在这些标志之后
_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_MAX_WRAPPER_DEPTH = 6
MAX_INJECTED_SECRETS = 8


class CapabilityError(ValueError):
    """扩展声明的能力超出所属包上限。"""


@dataclass(frozen=True, slots=True)
class Capability:
    kind: str
    value: str = ""

    @classmethod
    def parse(cls, raw: str) -> Capability:
        text = str(raw).strip()
        if not text:
            raise CapabilityError("空能力声明")
        kind, sep, value = text.partition(":")
        kind = kind.strip()
        value = value.strip()
        if not sep:
            if kind == UI:
                return cls(UI, "")
            raise CapabilityError(f"能力声明缺少 ':' -> {raw!r}")
        if kind not in _KINDS:
            raise CapabilityError(f"未知能力类型 {kind!r} -> {raw!r}")
        if kind != UI and not value:
            raise CapabilityError(f"能力值不能为空 -> {raw!r}")
        return cls(kind, _normalize(value))

    @property
    def raw(self) -> str:
        return f"{self.kind}:{self.value}" if self.value else self.kind


def _normalize(value: str) -> str:
    value = value.replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value


def parse_capabilities(values: Any) -> list[Capability]:
    return [Capability.parse(v) for v in (values or [])]


@lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if pattern[i : i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(pattern: str, text: str) -> bool:
    return bool(_glob_regex(_normalize(pattern)).match(_normalize(text)))


def _is_absolute_pattern(value: str) -> bool:
    return value.startswith("/") or bool(_DRIVE.match(value))


def capability_covers(parent: Capability, child: Capability) -> bool:
    """包级上限是否覆盖工具声明。"""
    if parent.kind != child.kind:
        return False
    if parent.value == "*":
        return True
    if parent.value == child.value:
        return True
    if parent.kind in {FS_READ, FS_WRITE}:
        if parent.value.endswith("/**"):
            prefix = parent.value[:-3].rstrip("/")
            if not prefix:
                return not _is_absolute_pattern(child.value)
            return _normalize(child.value).startswith(prefix + "/")
        return glob_match(parent.value, child.value)
    if parent.kind in {NET, BROWSER}:
        return child.value == parent.value or child.value.endswith("." + parent.value)
    if parent.kind == DESKTOP:
        return child.value.lower() == parent.value.lower()
    if parent.kind == EXEC:
        return child.value == parent.value or child.value.startswith(parent.value + " ")
    return False


def uncovered_capabilities(
    tool_caps: frozenset[str], ceiling: list[Capability] | frozenset[Capability]
) -> list[str]:
    ceiling_list = list(ceiling)
    missing: list[str] = []
    for raw in tool_caps:
        try:
            cap = Capability.parse(raw)
        except CapabilityError:
            missing.append(raw)
            continue
        if not any(capability_covers(allowed, cap) for allowed in ceiling_list):
            missing.append(raw)
    return missing


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    requires_confirmation: bool = False
    capability: Capability | None = None


_CMD_KEYS = frozenset({"command", "cmd"})


@dataclass(frozen=True)
class _Keys:
    """本次检查要看的参数名：显式角色声明 ∪ 按参数名的兜底规则（只会多查，不会少查）。"""

    path: frozenset[str]
    url: frozenset[str]
    command: frozenset[str]
    program: frozenset[str]


def _keys_for(tool: Tool) -> _Keys:
    roles = tool.roles() if hasattr(tool, "roles") else {}
    by_role: dict[str, set[str]] = {"path": set(), "url": set(), "command": set(), "program": set()}
    for name, role in roles.items():
        by_role.setdefault(role, set()).add(name)
    command = frozenset(_CMD_KEYS | by_role["command"])
    return _Keys(
        path=frozenset(_PATH_KEYS | by_role["path"]),
        url=frozenset(_URL_KEYS | by_role["url"]),
        command=command,
        program=frozenset(_EXEC_KEYS | command | by_role["program"]),
    )


def unchecked_capabilities(tool: Tool) -> list[str]:
    """声明了 fs/net 能力、但参数里没有任何可识别的路径/URL 字段的能力（权限检查会落空）。"""
    caps = parse_capabilities(tool.capabilities)
    if tool.input_schema is not None:
        props = set((tool.input_schema or {}).get("properties") or {})
    else:
        try:
            props = set(tool.params.model_json_schema().get("properties") or {})
        except Exception:  # noqa: BLE001
            return []
    keys = _keys_for(tool)
    missing: list[str] = []
    for cap in caps:
        if (cap.kind in {FS_READ, FS_WRITE} and not (props & keys.path)) or (cap.kind == NET and cap.value != "*" and not (props & keys.url)):
            missing.append(cap.raw)
    return missing


def _values(args: Any, keys: set[str] | frozenset[str]) -> list[str]:
    if not isinstance(args, dict):
        return []
    out: list[str] = []
    for key, value in args.items():
        if key not in keys or value is None:
            continue
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, (list, tuple)):
            out.extend(str(v) for v in value if isinstance(v, (str, Path)))
    return out


class PermissionPolicy:
    def __init__(
        self,
        config: PermissionConfig | None = None,
        root: Path | None = None,
        *,
        home: Path | None = None,
    ) -> None:
        cfg = config or PermissionConfig()
        self.profile = (
            cfg.profile if cfg.profile in {"strict", "standard", "trusted", "unrestricted"} else "standard"
        )
        # 完全信任档位：任何「需要确认」都直接放行（硬性拒绝仍然生效，见 check）
        self.full_trust = self.profile == "unrestricted"
        self.confirm_on_write = cfg.confirm_on_write
        self.confirm_on_exec = cfg.confirm_on_exec
        trusted_exec = str(getattr(cfg, "trusted_exec", "listed") or "listed").lower()
        self.trusted_exec = trusted_exec if trusted_exec in {"listed", "all"} else "listed"
        self.os_sandbox = str(getattr(cfg, "os_sandbox", "off") or "off").lower()
        self.root = Path(root or Path.cwd()).resolve()
        # 受保护目录与例外目录；文件工具、执行环境与命令扫描共用同一份判定
        self.guard = PathGuard.build(
            self.root,
            home=home,
            extra_writable=cfg.extra_writable_dirs,
            extra_readable=cfg.extra_readable_dirs,
            extra_protected=cfg.extra_protected_dirs,
        )
        # config.toml 里的静态放行 + 聊天里 /allow 的运行时授权
        self.allow_exec = {str(p).strip().lower() for p in cfg.allow_exec if str(p).strip()}
        self.allow_commands = [str(c).strip() for c in cfg.allow_commands if str(c).strip()]
        self.secret_env = _normalize_secret_env(cfg.secret_env)

    def injectable_secrets(self) -> list[str]:
        """可注入命令的密钥名（只有名称，没有值）。"""
        return sorted(self.secret_env)

    def check_secret_injection(self, names: Iterable[str], command: str) -> Decision:
        """判断能否把 ``names`` 对应的密钥以环境变量注入 ``command``。

        规则：密钥必须在 ``[permissions.secret_env]`` 登记；命令里出现的每个程序都必须
        在该密钥允许的程序名单内（``*`` 不限）；含命令替换或无法解析的命令一律拒绝，
        因为看不见里面实际执行的程序。
        """
        wanted = list(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
        if not wanted:
            return Decision(True)
        if self.profile == "strict":
            return Decision(False, "strict 模式禁止读取密钥")
        if len(wanted) > MAX_INJECTED_SECRETS:
            return Decision(False, f"单条命令最多注入 {MAX_INJECTED_SECRETS} 个密钥")
        for name in wanted:
            if not _ENV_NAME.match(name):
                return Decision(False, f"密钥名不合法: {name}")
            if name.upper() in ENV_ALLOWLIST:
                return Decision(False, f"不能用密钥覆盖系统环境变量: {name}")
        unknown = [name for name in wanted if name not in self.secret_env]
        if unknown:
            return Decision(
                False,
                f"密钥未允许注入: {', '.join(unknown)}"
                "（在 config.toml 的 [permissions.secret_env] 中登记）",
            )
        programs = command_programs(command)
        if programs is None:
            return Decision(False, "注入密钥的命令不能包含命令替换（$()、反引号）或未闭合的引号")
        if not programs:
            return Decision(False, "注入密钥的命令里没有可识别的程序")
        for name in wanted:
            allowed = self.secret_env[name]
            if not allowed:
                return Decision(
                    False,
                    f"密钥 {name} 在 [permissions.secret_env] 中的程序名单为空或不合法，已拒绝注入",
                )
            if "*" in allowed:
                continue
            outside = sorted({program for program in programs if program not in allowed})
            if outside:
                return Decision(
                    False,
                    f"密钥 {name} 只允许用于 {', '.join(allowed)}，命令中还包含 {', '.join(outside)}",
                )
        return Decision(True, capability=Capability(SECRET, ",".join(wanted)))

    def _program_exempt(self, program: str) -> bool:
        # 静态放行 + 本回合授权（TurnContext，按回合隔离）
        name = self._program_name(program)
        return name in self.allow_exec or name in turn_grants()

    def _exec_exempt(self, args: dict[str, Any], keys: _Keys | None = None) -> bool:
        """命中 allow_exec（程序名）或 allow_commands（命令前缀）时无需逐次确认。

        必须检查命令里的**每一个**程序：只看第一个程序时，``curl x; rm -rf ~`` 会因为
        ``curl`` 在名单里而整条免确认。``allow_commands`` 的前缀匹配只适用于不含
        shell 运算符的单条命令，否则 ``<允许的前缀> ; 任意命令`` 也能蒙混过关。
        """
        command_keys = keys.command if keys is not None else _CMD_KEYS
        commands = _values(args, command_keys)
        if not commands:
            programs = _programs(args, keys.program if keys is not None else _EXEC_KEYS)
            return bool(programs) and all(self._program_exempt(p) for p in programs)
        for command in commands:
            programs = command_programs(command)
            if not programs:
                return False
            if all(self._program_exempt(p) for p in programs):
                continue
            simple = len(programs) == 1 and not _SHELL_META.search(command)
            if simple and any(
                self._command_matches(pattern, command) for pattern in self.allow_commands
            ):
                continue
            return False
        return True

    @staticmethod
    def _program_name(program: str) -> str:
        name = PurePath(program.replace("\\", "/")).name
        if name.lower().endswith(".exe"):
            name = name[:-4]
        return name.lower()

    @staticmethod
    def _command_matches(pattern: str, command: str) -> bool:
        # 统一空白后比较；pattern 以 * 结尾表示前缀匹配
        want = " ".join(pattern.split())
        text = " ".join(command.split())
        if want.endswith("*"):
            return text.startswith(want[:-1])
        return text == want

    def check(self, tool: Tool, args: dict[str, Any]) -> Decision:
        try:
            caps = parse_capabilities(tool.capabilities)
        except CapabilityError as exc:
            return Decision(False, f"工具能力声明不合法，已拒绝: {exc}")
        if not caps:
            # fail-closed：没声明能力不等于无副作用。只读工具须显式声明
            # safe_readonly=True，否则拒绝（旧工具补声明后恢复）。
            if getattr(tool, "safe_readonly", False):
                return Decision(True)
            return Decision(
                False,
                f"工具 {tool.name} 未声明 capabilities 且未声明 safe_readonly，已拒绝"
                "（请补能力声明，或确认只读无副作用后声明 safe_readonly=True）",
            )
        keys = _keys_for(tool)

        fs_caps = [c for c in caps if c.kind in {FS_READ, FS_WRITE}]
        if fs_caps:
            decision = self._check_fs(fs_caps, args, keys)
            if decision is not None:
                return decision

        for cap in caps:
            if cap.kind == NET:
                decision = self._check_net(cap, args, keys)
            elif cap.kind == EXEC:
                decision = self._check_exec(cap, args, keys, tool)
            elif cap.kind == SECRET:
                decision = self._check_secret()
            elif cap.kind in {BROWSER, DESKTOP}:
                decision = self._check_device(cap, args, keys)
            else:
                continue
            if decision is not None:
                return decision
        return Decision(True)

    def _check_fs(
        self, caps: list[Capability], args: dict[str, Any], keys: _Keys
    ) -> Decision | None:
        for raw_path in _values(args, keys.path):
            denials = [self._path_denial(cap, raw_path) for cap in caps]
            if all(reason is not None for reason in denials):
                protected = next((r for r in denials if r and r.startswith("受保护")), None)
                detailed = next((r for r in denials if r), None)
                return Decision(False, protected or detailed or f"越权文件访问: {raw_path}")
        if any(c.kind == FS_WRITE for c in caps):
            if self.profile == "strict":
                return Decision(False, "strict 模式禁止写文件")
            if self.confirm_on_write and self.profile not in {"trusted", "unrestricted"}:
                return Decision(True, "写入需确认", requires_confirmation=True)
        return None

    def _check_net(self, cap: Capability, args: dict[str, Any], keys: _Keys) -> Decision | None:
        if self.profile == "strict":
            return Decision(False, "strict 模式禁止网络访问")
        for raw in _values(args, keys.url):
            host = _host_of(raw)
            # 解析不出 host（file:///x、//host/x、相对路径）不能当作"不在范围内"放行：
            # 那会让 net:<域名> 的工具顺手拿到本机文件或任意协议
            if cap.value != "*" and host != cap.value:
                return Decision(False, f"网络访问不在能力范围内: {host or raw}")
        return None

    def _check_secret(self) -> Decision | None:
        if self.profile == "strict":
            return Decision(False, "strict 模式禁止读取密钥")
        return None

    def _check_device(self, cap: Capability, args: dict[str, Any], keys: _Keys) -> Decision | None:
        # 具体动作（点击、输入、提交）的确认由工具自己按风险判断；这里只按档位总开关
        if self.profile == "strict":
            label = "浏览器" if cap.kind == BROWSER else "桌面"
            return Decision(False, f"strict 模式禁止{label}控制")
        if cap.kind == BROWSER and cap.value != "*":
            for raw in _values(args, keys.url):
                host = _host_of(raw)
                if host != cap.value and not host.endswith("." + cap.value):
                    return Decision(False, f"浏览器访问不在能力范围内: {host or raw}")
        return None

    def _check_exec(
        self, cap: Capability, args: dict[str, Any], keys: _Keys, tool: Tool
    ) -> Decision | None:
        if self.profile == "strict":
            return Decision(False, "strict 模式禁止执行命令")
        # 与档位无关：命令里出现受保护路径（学习层、配置、日志等）直接拒绝
        for command in _values(args, keys.command):
            reason = self.guard.scan_command(command)
            if reason is not None:
                return Decision(False, reason)
        # exec:<program> 钉死程序时，命令里的每个程序都要在能力范围内
        # （command_programs 覆盖 ; | &&、wrapper 与 find -exec 里的程序）；
        # 只看第一个程序会让 `git status; rm -rf ~` 蒙混过关。看不透的命令
        # （命令替换/未闭合引号）对非 exec:* 直接拒绝，exec:* 走下面的强制确认。
        for command in _values(args, keys.command):
            programs = command_programs(command)
            if programs is None:
                if cap.value != "*":
                    return Decision(
                        False,
                        f"命令无法静态解析（命令替换或未闭合引号），"
                        f"超出 {cap.raw} 的可验证范围，已拒绝",
                    )
                continue
            if not programs and command.strip():
                if cap.value != "*":
                    return Decision(False, f"命令里没有可识别的程序，超出 {cap.raw} 范围，已拒绝")
                continue
            for program in programs:
                if not _program_allowed(cap, program):
                    return Decision(False, f"不允许执行: {program}（能力 {cap.raw}）")
        for program in _programs(args, keys.program - keys.command):
            if not _program_allowed(cap, program):
                return Decision(False, f"不允许执行: {program}")
        # 与档位、放行名单无关：看不透的命令（内联解释器、命令替换、提权等）总要确认；
        # 例外只有 unrestricted（完全可信任）档位
        risky = None if self.full_trust else _risky_reason(_values(args, keys.command))
        if risky is not None:
            return Decision(True, f"{risky}，需确认", requires_confirmation=True)
        if self._exec_needs_confirm(cap, args, keys, tool):
            return Decision(True, "执行命令需确认", requires_confirmation=True)
        return None

    def _exec_needs_confirm(
        self, cap: Capability, args: dict[str, Any], keys: _Keys, tool: Tool
    ) -> bool:
        """这次执行要不要用户逐次确认。"""
        if not getattr(tool, "confirm_exec", True) or self.full_trust:
            return False
        # 能力本身钉死了程序（exec:git / exec:python）且参数里没有自由命令：能执行什么由
        # 能力决定而不是模型。程序在放行名单里时任何档位都免确认（ADR 0013）；不在名单里
        # 则只有 trusted 档位免确认（ADR 0008：技能脚本路径已校验在技能目录内）
        pinned = cap.value != "*" and not _values(args, keys.command)
        if (
            pinned
            and not _programs(args, keys.program)
            and self._program_exempt(cap.value.split(" ", 1)[0])
        ):
            return False
        if self.profile == "trusted":
            needs_confirm = self.trusted_exec != "all" and not pinned
        else:
            needs_confirm = self.confirm_on_exec
        return needs_confirm and not self._exec_exempt(args, keys)

    def _path_denial(self, cap: Capability, raw_path: str) -> str | None:
        """在 ``cap`` 范围内访问 ``raw_path`` 的拒绝原因；允许时返回 ``None``。"""
        try:
            resolved = self.guard.expand(raw_path)
        except (OSError, RuntimeError, ValueError):
            return f"路径无法解析: {raw_path}"
        write = cap.kind == FS_WRITE
        pattern = _normalize(cap.value)
        carve = self.guard.carve_out(resolved, write=write)
        if carve is not None:
            # 例外目录只对「整个工作区」级别的能力开放，窄能力（./output/**）不外溢
            return None if pattern == "**" else f"越权文件访问: {raw_path}"
        if self.guard.is_protected(resolved):
            return self.guard.denial(resolved, write=write)
        try:
            rel = resolved.relative_to(self.root).as_posix()
            inside = True
        except ValueError:
            rel = resolved.as_posix()
            inside = False
        if inside and glob_match(pattern, rel):
            return None
        if _is_absolute_pattern(pattern) and glob_match(pattern, resolved.as_posix()):
            return None
        if not inside and pattern == "**":
            # 工作区级能力访问工作区外：说清楚能去哪里，模型才不会反复试 /tmp 之类的路径
            allowed = [str(self.root), *(str(path) for path in self.guard.writable)]
            return (
                f"越权文件访问: {raw_path}（不在工作区内；可访问 {'、'.join(allowed)} 与本会话临时目录，"
                "工作区外的文件请先复制到这些目录）"
            )
        return f"越权文件访问: {raw_path}"


def _normalize_secret_env(raw: Any) -> dict[str, tuple[str, ...]]:
    """``{NAME: [程序...]}``；也接受 ``[NAME, ...]`` 简写（等价于不限程序）。

    单个值还接受 ``NAME = "curl"`` 与 ``NAME = true``（不限程序）/ ``false``（不登记）。
    空值或非法类型 fail-closed（行为变化）：``NAME = []`` / ``""`` / ``123``
    不再等价于不限程序，而是登记为空名单——注入一律拒绝；名字不合法的条目
    直接丢弃。写错类型仍不要让整个进程起不来。
    """
    if isinstance(raw, (list, tuple, set)):
        raw = {str(name): ["*"] for name in raw}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for name, programs in raw.items():
        key = str(name).strip()
        if not key or not _ENV_NAME.match(key):
            continue
        if programs is False:
            continue
        if programs is True:
            programs = ["*"]
        if isinstance(programs, str):
            programs = [programs] if programs.strip() else []
        elif not isinstance(programs, (list, tuple, set)):
            programs = []
        names = tuple(
            "*" if str(p).strip() == "*" else PermissionPolicy._program_name(str(p).strip())
            for p in (programs or [])
            if isinstance(p, str) and str(p).strip()
        )
        # 空/非法 -> 空名单（拒绝注入），绝不回退成 "*"
        out[key] = names
    return out


def command_programs(command: str) -> list[str] | None:
    """列出 shell 命令里每个简单命令的程序名；无法可靠解析时返回 ``None``。

    按 shell 运算符（``; & | && || ( )`` 与换行）切分，每段取第一个非赋值词；
    重定向目标（``> file``）不算程序。引号内的 ``&`` / ``|`` 不会被误切。

    wrapper（``env``、``timeout``、``sudo``、``xargs`` …）自身不是最终执行者，
    真实程序在它的参数里：放行判断必须把两者都算上，否则 ``env sh -c 'rm -rf ~'``
    会因为 ``env`` 在名单里而整条免确认。``find -exec`` 之后的程序同样计入。
    """
    if _SUBSTITUTION.search(command):
        return None
    text = command.replace("\r", " ").replace("\n", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = []
    current: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token and all(char in _OPERATOR_CHARS for char in token):
            if any(char in "<>" for char in token):
                skip_next = True  # 重定向：下一个词是文件或描述符，不开新段
                continue
            if current:
                segments.append(current)
                current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    programs: list[str] = []
    for segment in segments:
        found = _segment_programs(segment)
        if found is None:
            return None
        programs.extend(found)
    return programs


def _segment_programs(words: list[str]) -> list[str] | None:
    """单条简单命令里的全部程序名；看不透时返回 ``None``。"""
    programs: list[str] = []
    index = 0
    total = len(words)
    while index < total and (words[index] in _PREFIX_TOKENS or _ASSIGNMENT.match(words[index])):
        index += 1
    # wrapper 可以嵌套（sudo env sh -c …），限制层数避免异常输入绕圈
    for _ in range(_MAX_WRAPPER_DEPTH):
        if index >= total:
            return programs or None
        name = PermissionPolicy._program_name(words[index])
        programs.append(name)
        index += 1
        if name not in _WRAPPERS:
            break
        value_flags = _WRAPPERS[name]
        positional = 1 if name in _WRAPPER_POSITIONAL else 0
        resolved = False
        while index < total:
            word = words[index]
            if word.startswith("-"):
                index += 2 if word in value_flags else 1
                continue
            if _ASSIGNMENT.match(word):
                index += 1
                continue
            if positional:
                positional -= 1
                index += 1
                continue
            resolved = True
            break
        if not resolved:
            return None  # wrapper 后面没有可识别的程序：按看不透处理
    else:
        return None  # wrapper 嵌套过深：按看不透处理
    # find -exec / -execdir / -ok 之后的词是被执行的程序
    for position, word in enumerate(words):
        if word in _EXEC_FLAGS:
            if position + 1 >= total:
                return None
            programs.append(PermissionPolicy._program_name(words[position + 1]))
    return programs


# 出现即说明不是「单条简单命令」：分隔/管道/后台/重定向/换行/子 shell
_SHELL_META = re.compile(r"[;&|<>`\n()]")
# 这些程序会执行其参数里的任意代码，放行名单无法约束
_RISKY_PROGRAMS = frozenset(
    {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval", "source", ".", "sudo", "su",
     "doas", "osascript"}
)
_INLINE_INTERPRETER = re.compile(
    # 前缀用负向回顾而不是字符类：/usr/bin/python3、./python、"python3" 都要能命中，
    # 而 mypython / foo-python 这类名字不能误判。
    r"(?<![\w-])(?:python[0-9.]*|node|nodejs|perl|ruby|php|deno|bun|lua)[\"']?\s+"
    r"(?:-[A-Za-z]*[ce]\b|--eval\b|-\s|-$)"
)
_DECODE_PIPE = re.compile(r"\b(?:base64|xxd|openssl)\b[^|]*\s(?:-d|-D|--decode|-r)\b")
# 会丢失工作或改写共享历史的 git 操作：与放行名单无关，一律确认（ADR 0013）
_DANGEROUS_GIT = re.compile(
    r"\bgit\b[^;&|]*\s(?:"
    r"push\b[^;&|]*(?:\s--force\b|\s-f\b|\s--force-with-lease\b|\s--delete\b|\s:\S)"
    r"|reset\b[^;&|]*\s--hard\b"
    r"|clean\b[^;&|]*\s-[a-zA-Z]*f"
    r"|checkout\b[^;&|]*\s(?:--\s+\.|\.)(?:\s|$)"
    r"|restore\b[^;&|]*\s\.(?:\s|$)"
    r"|branch\b[^;&|]*\s-D\b"
    r"|rebase\b|filter-branch\b|filter-repo\b|reflog\s+expire\b|gc\b[^;&|]*--prune"
    r"|stash\s+(?:drop|clear)\b"
    r")"
)


def _risky_reason(commands: list[str]) -> str | None:
    """命令内容无法静态判断时返回原因：内联代码、命令替换、提权、解码后执行等。"""
    for command in commands:
        programs = command_programs(command)
        if programs is None:
            return "命令含命令替换（$()、反引号）或无法解析"
        risky = sorted({p for p in programs if p in _RISKY_PROGRAMS})
        if risky:
            return f"命令调用了可执行任意代码的程序（{', '.join(risky)}）"
        if _INLINE_INTERPRETER.search(command):
            return "命令以内联方式执行解释器代码（如 python -c / node -e）"
        if _DECODE_PIPE.search(command):
            return "命令先解码再处理内容（base64/xxd/openssl 解码）"
        if _DANGEROUS_GIT.search(command):
            return "命令包含可能丢失工作或改写历史的 git 操作（force push、reset --hard、clean -f、rebase 等）"
    return None


def _host_of(raw: str) -> str:
    text = raw.strip()
    if "://" not in text:
        return text.split("/", 1)[0].lower()
    try:
        return (urlsplit(text).hostname or "").lower()
    except ValueError:
        return ""


def _programs(args: dict[str, Any], keys: set[str] | frozenset[str] = _EXEC_KEYS) -> list[str]:
    programs = _values(args, keys)
    out: list[str] = []
    for value in programs:
        if " " in value or "/" in value or "\\" in value:
            try:
                parts = shlex.split(value, posix=False)
            except ValueError:
                parts = value.split()
            if parts:
                out.append(parts[0].strip("'\""))
        else:
            out.append(value)
    return out


def _program_allowed(cap: Capability, program: str) -> bool:
    if cap.value == "*":
        return True
    name = PurePath(program.replace("\\", "/")).name
    if name.lower().endswith(".exe"):
        name = name[:-4]
    wanted = cap.value.split(" ", 1)[0].lower()
    return program.lower() in {wanted, wanted + ".exe"} or name.lower() == wanted


__all__ = [
    "BROWSER",
    "DESKTOP",
    "EXEC",
    "FS_READ",
    "FS_WRITE",
    "NET",
    "SECRET",
    "UI",
    "Capability",
    "CapabilityError",
    "Decision",
    "PermissionPolicy",
    "capability_covers",
    "command_programs",
    "glob_match",
    "parse_capabilities",
    "unchecked_capabilities",
    "uncovered_capabilities",
]
