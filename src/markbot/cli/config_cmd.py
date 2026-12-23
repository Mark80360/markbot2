"""``markbot config``：交互式配置向导（模型服务 / 权限档位 / 渠道）。

在已有 ``config.toml`` 上做局部更新，保留其它配置与注释；密钥只写入
``secrets.toml``（0600）。保存并校验通过后，如果 gateway 正在运行（或已安装
systemd 服务），可以按用户确认重启服务让配置生效。
"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from markbot.cli import gateway as gateway_cli
from markbot.cli.secrets_cmd import _atomic_write_private, dump_secrets
from markbot.cli.service import TASK_NAME, _unit_path
from markbot.kernel.config import (
    load_config,
    markbot_home,
    read_secrets_file,
    secrets_path,
)

PROVIDERS = ("openai_compat", "anthropic", "echo")
PROFILES = ("strict", "standard", "trusted", "unrestricted")
CONFIG_USAGE = (
    "用法: markbot config [--home DIR] [--restart|--no-restart]\n"
    "                    [--provider P] [--model M] [--base-url URL] [--api-key KEY]\n"
    "                    [--profile strict|standard|trusted|unrestricted]\n"
    "  无参数：启动交互式配置向导（方向键选择 / Enter 确认 / ← 或 Esc 返回）\n"
    "  带参数：直接更新指定配置项（适合脚本/非交互环境）"
)


class _Cancelled(Exception):
    """用户中断或 EOF：不写入任何配置。"""


class _UsageError(_Cancelled):
    """命令行参数不合法。"""


# ----------------------------------------------------------------- TOML 更新
_SECTION_HEADER = re.compile(r"^\s*\[(?!\[)([^\]]+)\]\s*(?:#.*)?$")
_KEY_ASSIGN = re.compile(
    r'^\s*("(?:[^"\\]|\\.)*"|\'[^\']*\'|[A-Za-z0-9_\-]+)\s*='
)


def _section_name(line: str) -> str | None:
    match = _SECTION_HEADER.match(line)
    if not match:
        return None
    parts = [part.strip().strip("\"'") for part in match.group(1).split(".")]
    return ".".join(parts)


def _assignment_key(line: str) -> str | None:
    if line.lstrip().startswith("#"):
        return None
    match = _KEY_ASSIGN.match(line)
    if not match:
        return None
    return match.group(1).strip("\"'")


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise TypeError(f"不支持的 TOML 配置值: {type(value).__name__}")


def _inline_comment(line: str) -> str:
    """取出单行值后面的行内注释（忽略字符串里的 #）。"""
    in_basic = in_literal = escaped = False
    for index, ch in enumerate(line):
        if in_basic:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_basic = False
        elif in_literal:
            if ch == "'":
                in_literal = False
        elif ch == '"':
            in_basic = True
        elif ch == "'":
            in_literal = True
        elif ch == "#":
            return line[index:].rstrip("\r\n")
    return ""


def _assignment_end(lines: list[str], start: int) -> int:
    """返回 key 赋值的结束行（含多行数组/字符串），用 tomllib 试解析判断。"""
    equals = lines[start].find("=")
    if equals < 0:
        raise ValueError(f"无法解析配置行: {lines[start].strip()!r}")
    value = lines[start][equals + 1 :]
    for index in range(start, len(lines)):
        if index > start:
            value += lines[index]
        try:
            tomllib.loads("x =" + value)
        except tomllib.TOMLDecodeError:
            continue
        return index + 1
    raise ValueError(f"配置项赋值不完整: {lines[start].strip()!r}")


def _same_value(left: Any, right: Any) -> bool:
    return type(left) is type(right) and left == right


def _dotted_get(data: dict[str, Any], dotted: str) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(dotted)
        node = node[part]
    return node


def _set_toml_value(text: str, dotted: str, value: Any) -> str:
    """更新 ``config.toml`` 里的一个点分键值；保留文件其它内容与注释。"""
    parts = dotted.split(".")
    section, key = ".".join(parts[:-1]), parts[-1]
    try:
        if _same_value(_dotted_get(tomllib.loads(text), dotted), value):
            return text
    except (tomllib.TOMLDecodeError, KeyError):
        pass

    lines = text.splitlines(keepends=True)
    section_start = -1
    section_end = len(lines)
    for index, line in enumerate(lines):
        name = _section_name(line)
        if name is None:
            continue
        if section_start >= 0:
            section_end = index
            break
        if name == section:
            section_start = index

    if section_start >= 0:
        for index in range(section_start + 1, section_end):
            if _assignment_key(lines[index]) != key:
                continue
            end = _assignment_end(lines, index)
            indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
            comment = _inline_comment(lines[index]) if end == index + 1 else ""
            rebuilt = f"{indent}{key} = {_toml_value(value)}"
            if comment:
                rebuilt += f"  {comment}"
            if lines[index].endswith("\n"):
                rebuilt += "\n"
            lines[index:end] = [rebuilt]
            return "".join(lines)
        header = lines[section_start]
        if not header.endswith("\n"):
            lines[section_start] = header + "\n"
        lines.insert(section_start + 1, f"{key} = {_toml_value(value)}\n")
        return "".join(lines)

    if text and not text.endswith("\n"):
        text += "\n"
    if text and not text.endswith("\n\n"):
        text += "\n"
    if section:
        return text + f"[{section}]\n{key} = {_toml_value(value)}\n"
    return text + f"{key} = {_toml_value(value)}\n"


def _remove_toml_section(text: str, section: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for line in lines:
        name = _section_name(line)
        if name is not None:
            skipping = name == section or name.startswith(section + ".")
        if not skipping:
            out.append(line)
    return "".join(out)


def _apply_config_text(
    old_text: str,
    updates: dict[str, Any],
    removals: set[str],
) -> str:
    text = old_text
    for section in sorted(removals):
        text = _remove_toml_section(text, section)
    for dotted, value in updates.items():
        text = _set_toml_value(text, dotted, value)
    tomllib.loads(text)  # 写盘前校验 TOML 语法
    return text


def _set_nested(data: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = data
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _delete_nested(data: dict[str, Any], dotted: str) -> None:
    parts = dotted.split(".")
    node: Any = data
    for part in parts[:-1]:
        if not isinstance(node, dict):
            return
        node = node.get(part)
    if isinstance(node, dict):
        node.pop(parts[-1], None)


def _atomic_write(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------ 交互提示
def _interactive() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _confirm_restart(prompt: str, default: bool = True) -> bool:
    try:
        import questionary
    except ModuleNotFoundError:
        return default
    try:
        answer = questionary.confirm(prompt, default=default).ask()
    except (EOFError, KeyboardInterrupt):
        return False
    return bool(default if answer is None else answer)


# --------------------------------------------------------------- 服务重启
def _restart_plan(home: Path) -> dict[str, Any]:
    state = gateway_cli._read_state(home)
    alive = bool(gateway_cli._alive_pids(state)) or gateway_cli._entry_alive(
        state.get("supervisor") or {}
    )
    managed = str(state.get("managed_by") or "")
    systemd_unit = sys.platform.startswith("linux") and _unit_path().is_file()

    if alive:
        if managed == "systemd":
            cmd = ["systemctl", "--user", "restart", "markbot.service"]
            return {"kind": "systemd", "steps": [cmd], "hint": " ".join(cmd), "home": home}
        if os.name == "nt" and _windows_task_installed():
            steps = [
                ["schtasks", "/End", "/TN", TASK_NAME],
                ["schtasks", "/Run", "/TN", TASK_NAME],
            ]
            return {
                "kind": "task",
                "steps": steps,
                "hint": f"schtasks /End /TN {TASK_NAME} && schtasks /Run /TN {TASK_NAME}",
                "home": home,
            }
        suffix = "" if str(home) == str(markbot_home()) else f" --home {home}"
        return {
            "kind": "gateway",
            "steps": [],
            "hint": f"markbot gateway restart{suffix}",
            "home": home,
        }
    if gateway_cli._health() is not None:
        return {
            "kind": "external",
            "steps": [],
            "hint": "检测到 8787 端口有非 gateway 托管的 markbot serve 在运行，"
            "请手动重启该进程",
            "home": home,
        }
    if systemd_unit:
        cmd = ["systemctl", "--user", "restart", "markbot.service"]
        return {"kind": "systemd", "steps": [cmd], "hint": " ".join(cmd), "home": home}
    return {
        "kind": "none",
        "steps": [],
        "hint": "markbot gateway start（或 markbot serve / markbot chat 使用新配置）",
        "home": home,
    }


def _windows_task_installed() -> bool:
    if os.name != "nt":
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            timeout=5,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _execute_restart(plan: dict[str, Any]) -> int:
    if plan["kind"] == "gateway":
        argv = ["--home", str(plan["home"])] if plan.get("home") else []
        return gateway_cli.restart(argv)
    for command in plan["steps"]:
        print("$ " + " ".join(command))
        try:
            result = subprocess.run(command, check=False)
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        # 计划任务未在运行时 /End 会失败，继续执行 /Run
        if plan["kind"] == "task" and "/End" in command:
            continue
        if result.returncode != 0:
            return result.returncode
    return 0


def _finish_restart(
    home: Path,
    *,
    force: bool,
    no_restart: bool,
) -> int:
    plan = _restart_plan(home)
    kind = plan["kind"]
    if kind in {"none", "external"}:
        print(f"下一步：{plan['hint']}")
        return 0
    if no_restart:
        print(f"配置将在服务重启后生效：{plan['hint']}")
        return 0

    should_restart = force
    if not force:
        if _interactive():
            should_restart = _confirm_restart(
                f"是否立即重启服务让配置生效？（{plan['hint']}）", True
            )
        else:
            should_restart = False
    if not should_restart:
        print(f"稍后生效：运行 `{plan['hint']}` 重启服务。")
        return 0

    print(f"正在重启服务：{plan['hint']}")
    code = _execute_restart(plan)
    if code != 0:
        print(
            f"error: 自动重启失败，请手动运行 `{plan['hint']}` 让配置生效。",
            file=sys.stderr,
        )
        return code
    print("服务已重启，配置已生效。")
    return 0


# ------------------------------------------------------------------ 命令入口
def _parse_argv(argv: list[str]) -> tuple[Path, dict[str, str], bool, bool]:
    home = markbot_home()
    values: dict[str, str] = {}
    flag_names = ("--provider", "--model", "--base-url", "--api-key", "--profile")
    value_flags = {"--home", *flag_names}
    normalized: list[str] = []
    for item in argv:
        if item.startswith("--") and "=" in item:
            name, value = item.split("=", 1)
            if name in value_flags:
                normalized.extend([name, value])
                continue
        normalized.append(item)
    argv = normalized
    force = "--restart" in argv
    no_restart = "--no-restart" in argv
    if force and no_restart:
        raise _UsageError("--restart 与 --no-restart 不能同时使用")
    rest = list(argv)
    for name in rest[:]:
        if name in flag_names:
            index = rest.index(name)
            if index + 1 >= len(rest):
                raise _UsageError(f"{name} 需要一个值")
            values[name[2:].replace("-", "_")] = rest[index + 1]
            rest = rest[:index] + rest[index + 2 :]
    while "--home" in rest:
        index = rest.index("--home")
        if index + 1 >= len(rest):
            raise _UsageError("--home 需要一个值")
        home = Path(rest[index + 1]).expanduser()
        rest = rest[:index] + rest[index + 2 :]
    rest = [item for item in rest if item not in {"--restart", "--no-restart"}]
    if rest:
        raise _UsageError(f"未知参数: {' '.join(rest)}")
    return home, values, force, no_restart


def _apply_flag_updates(
    config_data: dict[str, Any],
    values: dict[str, str],
    updates: dict[str, Any],
    secret_updates: dict[str, str | None],
) -> None:
    if "provider" in values:
        provider = values["provider"].strip().lower()
        if provider not in PROVIDERS:
            raise _UsageError(f"--provider 只能是 {' | '.join(PROVIDERS)}")
        updates["agent.provider"] = provider
    if "model" in values:
        model = values["model"].strip()
        if not model:
            raise _UsageError("--model 不能为空")
        updates["agent.model"] = model
    if "base_url" in values:
        updates["agent.base_url"] = values["base_url"].strip()
    if "api_key" in values:
        api_key = values["api_key"].strip()
        if api_key:
            secret_updates["agent.api_key"] = api_key
            config_agent = config_data.get("agent")
            if isinstance(config_agent, dict) and "api_key" in config_agent:
                updates["agent.api_key"] = ""
    if "profile" in values:
        profile = values["profile"].strip().lower()
        if profile not in PROFILES:
            raise _UsageError(f"--profile 只能是 {' | '.join(PROFILES)}")
        if profile == "unrestricted":
            print(
                "警告: unrestricted 档位完全不询问确认，模型可无确认执行任意命令；"
                "只应在完全信任的本机环境使用。",
                file=sys.stderr,
            )
        updates["permissions.profile"] = profile


def _rollback(
    config_path: Path,
    old_config_text: str,
    secret_path: Path,
    old_secret_text: str | None,
    config_changed: bool,
    secrets_changed: bool,
) -> None:
    if config_changed:
        _atomic_write(config_path, old_config_text)
    if secrets_changed:
        if old_secret_text is None:
            secret_path.unlink(missing_ok=True)
        else:
            _atomic_write_private(secret_path, old_secret_text)


def config_command(argv: list[str]) -> int:
    home_explicit = any(
        item == "--home" or item.startswith("--home=") for item in argv
    )
    try:
        home, values, force, no_restart = _parse_argv(argv)
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(CONFIG_USAGE, file=sys.stderr)
        return 2

    config_path = home / "config.toml"
    if not config_path.exists():
        print(
            f"error: 未找到 {config_path}；请先运行 markbot init 初始化。",
            file=sys.stderr,
        )
        return 2
    try:
        old_config_text = config_path.read_text(encoding="utf-8")
        config_data = tomllib.loads(old_config_text)
        cfg = load_config(home=home, project_root=Path.cwd())
    except Exception as exc:  # noqa: BLE001 - 配置错误直接给出可读提示
        print(f"error: 配置读取失败: {exc}", file=sys.stderr)
        return 2

    updates: dict[str, Any] = {}
    secret_updates: dict[str, str | None] = {}
    removals: set[str] = set()
    explicit = bool(values) or home_explicit
    try:
        if explicit:
            _apply_flag_updates(config_data, values, updates, secret_updates)
        else:
            if not _interactive():
                print(
                    "error: 配置向导需要交互式终端；非交互请用 --provider/--model/"
                    "--base-url/--api-key/--profile 直接更新配置。",
                    file=sys.stderr,
                )
                return 2
            try:
                from markbot.cli.config_wizard import run_config_wizard
            except ModuleNotFoundError as exc:
                print(
                    "error: 交互式配置向导需要 rich / questionary / prompt-toolkit "
                    f"（缺少 {exc.name}）；请重新安装 markbot 依赖。",
                    file=sys.stderr,
                )
                return 2
            changes = run_config_wizard(cfg, config_data)
            if changes is None:
                print("已放弃更改，未写入任何配置。")
                return 0
            updates.update(changes.updates)
            secret_updates.update(changes.secret_updates)
            removals.update(changes.removals)
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except _Cancelled as exc:
        message = str(exc) or "已取消"
        print(f"\n{message}，未修改配置。", file=sys.stderr)
        return 1

    # 写入 api_key 到 secrets 时，清掉 config.toml 里原有的同名明文/引用，
    # 避免明文密钥继续触发启动拦截。
    if "agent.api_key" in secret_updates:
        config_agent = config_data.get("agent")
        if isinstance(config_agent, dict) and "api_key" in config_agent:
            updates.setdefault("agent.api_key", "")

    try:
        new_config_text = _apply_config_text(old_config_text, updates, removals)
    except (ValueError, TypeError, tomllib.TOMLDecodeError) as exc:
        print(f"error: 生成新配置失败: {exc}", file=sys.stderr)
        return 1

    secret_path = secrets_path(home)
    try:
        old_secret_text = (
            secret_path.read_text(encoding="utf-8") if secret_path.exists() else None
        )
        secrets_data = copy.deepcopy(read_secrets_file(home))
    except Exception as exc:  # noqa: BLE001 - 密钥文件损坏时不继续
        print(f"error: 密钥文件读取失败: {exc}", file=sys.stderr)
        return 2
    for dotted, value in secret_updates.items():
        if value is None:
            _delete_nested(secrets_data, dotted)
        else:
            _set_nested(secrets_data, dotted, value)

    new_secret_text = (
        dump_secrets(secrets_data) if secret_updates else old_secret_text
    )
    config_changed = new_config_text != old_config_text
    secrets_changed = new_secret_text != old_secret_text
    if not config_changed and not secrets_changed:
        print("配置未变更。")
        return 0

    try:
        if config_changed:
            _atomic_write(config_path, new_config_text)
        if secrets_changed:
            _atomic_write_private(secret_path, new_secret_text or "")
        new_cfg = load_config(home=home, project_root=Path.cwd())
    except Exception as exc:  # noqa: BLE001 - 校验失败回滚
        _rollback(
            config_path,
            old_config_text,
            secret_path,
            old_secret_text,
            config_changed,
            secrets_changed,
        )
        print(f"error: 写入后配置校验失败，已回滚: {exc}", file=sys.stderr)
        return 1

    print("配置已保存：")
    print(f"  配置文件: {config_path}")
    if secrets_changed:
        print(f"  密钥文件: {secret_path}（0600）")
    print(
        f"  模型: provider={new_cfg.agent.provider or '(按模型推断)'} "
        f"model={new_cfg.agent.model} "
        f"base_url={new_cfg.agent.base_url or '(默认)'}"
    )
    print(f"  权限档位: {new_cfg.permissions.profile}")
    for warning in new_cfg.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return _finish_restart(home, force=force, no_restart=no_restart)


__all__ = ["config_command"]
