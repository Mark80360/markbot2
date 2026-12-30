"""后台托管 MarkBot HTTP 入口与已配置的渠道。

命令：

    markbot gateway start      后台启动（脱离终端）
    markbot gateway run        前台运行并守护子进程（systemd / 计划任务用，ADR 0010）
    markbot gateway stop
    markbot gateway restart
    markbot gateway status

进程输出追加写入 ~/.markbot/gateway/YYYY-MM-DD.log。
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import tomllib
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from markbot._channels import (
    channel_label,
    channel_requires,
    channel_script,
    discover_channels,
)
from markbot.cli.ui import CliUI
from markbot.kernel import gateway_log
from markbot.kernel.config import (
    PlaintextSecretsError,
    enforce_secret_policy,
    load_config,
    markbot_home,
)
from markbot.schema.locking import learned_write_lock

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
START_TIMEOUT_S = 45
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _now() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def gateway_dir(home: Path) -> Path:
    return gateway_log.gateway_dir(home)


def log_path(home: Path) -> Path:
    return gateway_log.gateway_log_path(home)


def state_path(home: Path) -> Path:
    return gateway_dir(home) / "state.json"


def log_line(home: Path, message: str) -> None:
    gateway_log.write(home, message)


def _read_state(home: Path) -> dict[str, Any]:
    path = state_path(home)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(home: Path, state: dict[str, Any]) -> None:
    path = state_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps(state, ensure_ascii=False, indent=2))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _clear_state(home: Path) -> None:
    try:
        state_path(home).unlink()
    except FileNotFoundError:
        pass


def _is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_cmdline(pid: int) -> list[str] | None:
    """尽力读取进程命令行（Linux /proc、其它 POSIX ps、Windows 映像名）。"""
    if pid <= 0:
        return None
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        raw = proc_cmdline.read_bytes()
    except OSError:
        raw = b""
    if raw:
        return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                size = ctypes.c_ulong(1024)
                buffer = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)
                ):
                    return [buffer.value]
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - 身份核验失败按不可验证处理
            return None
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return text.split() if text else None


def _process_started(pid: int) -> str | None:
    """进程启动时刻标识（与 pid 一起才能防 PID 复用）。"""
    if pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # comm 可能含空格/括号：从最后一个 ) 之后数，starttime 是第 22 字段
        fields = stat.rsplit(")", 1)[1].split()
        return f"proc:{fields[19]}"
    except (OSError, IndexError):
        pass
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                creation = ctypes.c_ulonglong()
                exit_t = ctypes.c_ulonglong()
                kernel_t = ctypes.c_ulonglong()
                user_t = ctypes.c_ulonglong()
                if kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation), ctypes.byref(exit_t),
                    ctypes.byref(kernel_t), ctypes.byref(user_t),
                ):
                    return f"win:{creation.value}"
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return None
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    return f"ps:{text}" if text else None


def _cmdline_hash(cmdline: list[str]) -> str:
    return hashlib.sha256("\0".join(cmdline).encode("utf-8")).hexdigest()


def _process_identity(pid: int) -> dict[str, str]:
    """state 里与 pid 一起保存的身份指纹：启动时刻 + 命令行哈希。"""
    identity: dict[str, str] = {}
    started = _process_started(pid)
    if started:
        identity["proc_started"] = started
    cmdline = _process_cmdline(pid)
    if cmdline:
        identity["cmdline_hash"] = _cmdline_hash(cmdline)
    return identity


def _entry_alive(entry: dict[str, Any]) -> bool:
    """pid 存活且身份指纹吻合才算 gateway 进程（防 PID 复用误杀/误报）。

    旧版 state 没有指纹：退化为命令行特征核验（markbot serve/gateway 或
    登记的渠道脚本）；命令行也读不到时不认，避免 stop 误杀无辜进程。
    """
    try:
        pid = int(entry.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if not _is_alive(pid):
        return False
    expected_started = str(entry.get("proc_started") or "")
    expected_hash = str(entry.get("cmdline_hash") or "")
    if expected_started or expected_hash:
        if expected_started and _process_started(pid) != expected_started:
            return False
        if expected_hash:
            cmdline = _process_cmdline(pid)
            if not cmdline or _cmdline_hash(cmdline) != expected_hash:
                return False
        return True
    cmdline = _process_cmdline(pid)
    if not cmdline:
        return False
    joined = " ".join(cmdline)
    script = str(entry.get("script") or "")
    if script and script in joined:
        return True
    return "markbot" in joined and ("serve" in cmdline or "gateway" in cmdline)


SERVER_STOP_TIMEOUT_S = 75.0


def _parse_home(argv: list[str]) -> tuple[Path, list[str]]:
    """解析可选的 ``--home DIR`` / ``--home=DIR``，返回 (home, 其余参数)。"""
    home = markbot_home()
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--home":
            if index + 1 >= len(argv):
                raise ValueError("--home 需要一个目录")
            home = Path(argv[index + 1]).expanduser()
            index += 2
            continue
        if token.startswith("--home="):
            value = token.split("=", 1)[1].strip()
            if not value:
                raise ValueError("--home 需要一个目录")
            home = Path(value).expanduser()
            index += 1
            continue
        rest.append(token)
        index += 1
    return home, rest


def _home_or_error(argv: list[str]) -> tuple[Path, list[str]] | None:
    try:
        return _parse_home(argv)
    except ValueError as exc:
        CliUI().error(str(exc))
        return None


def _kill_tree(pid: int, timeout_s: float = 5.0) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        # 先尝试不带 /F 的关闭并等待；超时才强制结束进程树，避免直接 /F
        # 把 supervisor/serve 的优雅停机（等在途回合收尾）也绕过。
        def _taskkill(*, force: bool) -> None:
            cmd = ["taskkill", "/PID", str(pid), "/T"] + (["/F"] if force else [])
            try:
                subprocess.run(
                    cmd,
                    capture_output=True,
                    creationflags=CREATE_NO_WINDOW,
                )
            except OSError:
                pass

        if not _is_alive(pid):
            return
        _taskkill(force=False)
        deadline = time.time() + max(0.0, timeout_s)
        while time.time() < deadline:
            if not _is_alive(pid):
                return
            time.sleep(0.25)
        if _is_alive(pid):
            _taskkill(force=True)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    # serve 停机时要等在途回合收尾（最长 60s），等待时间必须覆盖它，否则 SIGKILL
    # 会把正在回复的回合直接杀掉（2026-12-23 早报追问消息就是这样丢的）。
    deadline = time.time() + max(0.0, timeout_s)
    while time.time() < deadline:
        if not _is_alive(pid):
            return
        time.sleep(0.25)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_LAUNCHER = r"""
import os, runpy, sys

log_path = sys.argv[1]
fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
os.dup2(fd, 1)
os.dup2(fd, 2)
if fd > 2:
    os.close(fd)
sys.stdout = os.fdopen(1, "w", encoding="utf-8", errors="replace", buffering=1)
sys.stderr = os.fdopen(2, "w", encoding="utf-8", errors="replace", buffering=1)

target = sys.argv[2:]
if target[0] == "-m":
    module = target[1]
    sys.argv = [module, *target[2:]]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
else:
    sys.argv = [*target]
    runpy.run_path(target[0], run_name="__main__")
"""


def _spawn(
    target: list[str], log_file: Path, *, home: Path | None = None
) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if home is not None:
        env["MARKBOT_HOME"] = str(home)
    else:
        env.setdefault("MARKBOT_HOME", str(markbot_home()))
    args = [sys.executable, "-c", _LAUNCHER, str(log_file), *target]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
        return subprocess.Popen(args, **kwargs)

    flags = (
        subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    )
    try:
        # 脱离调用方所在的 Job Object，父进程退出后仍能继续运行
        return subprocess.Popen(
            args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs
        )
    except OSError:
        return subprocess.Popen(args, creationflags=flags, **kwargs)


def _health(port: int = DEFAULT_PORT) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(
            f"http://{DEFAULT_HOST}:{port}/health", timeout=2
        ) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None


def _tail(home: Path, lines: int = 15) -> list[str]:
    try:
        content = log_path(home).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return content.splitlines()[-lines:]


def _start_error(home: Path, offset: int) -> str:
    """从本次启动新增的日志里取子进程自己报的 `error:` 行，避免把缺配置误报成端口占用。"""
    try:
        data = log_path(home).read_bytes()[offset:]
    except OSError:
        return ""
    for line in reversed(data.decode("utf-8", errors="replace").splitlines()):
        stripped = line.strip()
        if stripped.startswith("error:"):
            return stripped[len("error:"):].strip()
    return ""


def _channel_sections(home: Path) -> dict[str, Any]:
    path = home / "config.toml"
    if not path.exists():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    channels = data.get("channels")
    return channels if isinstance(channels, dict) else {}


def _nonempty(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _enabled_channels(home: Path) -> list[str]:
    """按渠道目录的 channel.toml 与 [channels.<name>] 配置决定启动哪些渠道。

    渠道目录可以随时复制进仓库 channels/ 或用户级 <home>/channels/：只要存在
    [channels.<name>] 且清单 requires 声明的字段非空就启用，不在主程序维护名单。
    """
    sections = _channel_sections(home)
    names: list[str] = []
    for name in discover_channels(home):
        section = sections.get(name)
        if not isinstance(section, dict):
            continue
        if all(_nonempty(section.get(key)) for key in channel_requires(name, home)):
            names.append(name)
    return names


def _channel_script(name: str, home: Path | None = None) -> Path | None:
    # 只认渠道目录里的入口：不回退 cwd，避免执行当前目录里被植入的脚本
    return channel_script(name, home)


def _channel_label(name: str, home: Path | None = None) -> str:
    return channel_label(name, home)


def _alive_pids(state: dict[str, Any]) -> list[int]:
    entries = [state.get("server") or {}]
    channels = state.get("channels")
    if isinstance(channels, dict):
        entries.extend(entry for entry in channels.values() if isinstance(entry, dict))
    if state.get("channel"):
        entries.append(state["channel"])
    return [int(entry["pid"]) for entry in entries if _entry_alive(entry)]


def _wait_health(proc: subprocess.Popen) -> dict[str, Any] | None:
    deadline = time.time() + START_TIMEOUT_S
    while time.time() < deadline:
        if proc.poll() is not None:
            return None
        health = _health()
        if health:
            # 端口可能被其它进程占用：确认子进程仍然存活
            time.sleep(1.0)
            return health if proc.poll() is None else None
        time.sleep(0.5)
    return None


def _fail(home: Path, message: str) -> int:
    ui = CliUI()
    ui.error(message)
    ui.log_tail(_tail(home))
    return 1


def _secret_policy_error(home: Path | None = None) -> str | None:
    """serve 子进程启动前先做明文密钥检查，直接给出可读的错误而不是只留日志尾巴。"""
    try:
        cfg = load_config(home=home) if home is not None else load_config()
        enforce_secret_policy(cfg)
    except PlaintextSecretsError as exc:
        return str(exc)
    except (OSError, ValueError):
        return None  # 配置读取问题交给 serve 自己报告
    return None


@contextlib.contextmanager
def _start_lock(home: Path):
    """start/run 互斥文件锁（非阻塞）：并发 start 不能各起一套进程。

    借用 schema 跨进程锁，锁文件为 gateway/.start.lock；拿不到抛 TimeoutError。
    """
    gateway_dir(home).mkdir(parents=True, exist_ok=True)
    with learned_write_lock(gateway_dir(home) / "start", timeout_s=0.2):
        yield


def start(argv: list[str]) -> int:
    parsed = _home_or_error(argv)
    if parsed is None:
        return 2
    home, rest = parsed
    try:
        with _start_lock(home):
            return _start_locked(rest, home)
    except TimeoutError:
        CliUI().error("另一个 gateway start/run 正在进行。")
        return 1


def _start_locked(argv: list[str], home: Path) -> int:
    ui = CliUI()
    blocked = _secret_policy_error(home)
    if blocked:
        ui.error(blocked)
        return 2
    state = _read_state(home)
    if _alive_pids(state):
        ui.line(
            "gateway 已在运行，可用 `markbot gateway status` 查看或 "
            "`markbot gateway restart` 重启。",
            tone="warn",
        )
        return 1

    scripts: dict[str, Path] = {}
    for name in _enabled_channels(home):
        script = _channel_script(name, home)
        if script is None:
            label = _channel_label(name, home)
            ui.error(f"未找到 channels/{name}/channel.py，无法启动{label}。")
            return 1
        scripts[name] = script

    gateway_dir(home).mkdir(parents=True, exist_ok=True)
    log_file = log_path(home)
    log_line(home, "=== gateway start ===")
    try:
        log_offset = log_file.stat().st_size
    except OSError:
        log_offset = 0

    server = _spawn(
        ["-m", "markbot", "serve", "--host", DEFAULT_HOST, "--port", str(DEFAULT_PORT)],
        log_file,
        home=home,
    )
    health = _wait_health(server)
    if health is None:
        _kill_tree(server.pid)
        error = _start_error(home, log_offset)
        return _fail(
            home,
            f"markbot serve 启动失败：{error}"
            if error
            else f"markbot serve 启动失败（端口 {DEFAULT_PORT} 可能被占用）。",
        )

    channels: dict[str, subprocess.Popen] = {}
    for name, script in scripts.items():
        channel = _spawn([str(script)], log_file, home=home)
        time.sleep(1.0)
        if channel.poll() is not None:
            for started in channels.values():
                _kill_tree(started.pid)
            _kill_tree(server.pid)
            label = _channel_label(name, home)
            return _fail(home, f"{label}启动失败，请检查 config.toml 的 [channels.{name}]。")
        channels[name] = channel

    state = {
        "started_at": _now(),
        "log": str(log_file),
        "server": {
            "pid": server.pid, "host": DEFAULT_HOST, "port": DEFAULT_PORT,
            **_process_identity(server.pid),
        },
        "channels": {
            name: {
                "pid": channel.pid, "script": str(scripts[name]),
                **_process_identity(channel.pid),
            }
            for name, channel in channels.items()
        },
    }
    _write_state(home, state)

    rows: list[tuple[str, Any]] = [
        (
            "markbot serve",
            f"pid {server.pid}  http://{DEFAULT_HOST}:{DEFAULT_PORT}",
        )
    ]
    for name, channel in channels.items():
        label = _channel_label(name, home)
        rows.append((label, f"pid {channel.pid}  {scripts[name]}"))
    if not channels:
        rows.append(("渠道", "未配置（仅启动 HTTP 入口）"))
    rows.append(("日志", str(log_file)))
    ui.panel(
        "gateway 已启动",
        rows,
        footer="查看状态: markbot gateway status · 停止: markbot gateway stop",
    )
    log_line(
        home,
        f"started server={server.pid} "
        f"channels={','.join(f'{name}:{proc.pid}' for name, proc in channels.items()) or '-'}",
    )
    return 0


# ------------------------------------------------------------------ 前台守护
RESTART_BACKOFF_S = 5.0
MAX_RESTART_BACKOFF_S = 300.0
STABLE_AFTER_S = 600.0


def _spawn_child(
    target: list[str], log_file: Path, *, home: Path | None = None
) -> subprocess.Popen:
    """前台守护模式的子进程：不脱离父进程（父进程被 systemd/计划任务停止时一起结束）。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if home is not None:
        env["MARKBOT_HOME"] = str(home)
    else:
        env.setdefault("MARKBOT_HOME", str(markbot_home()))
    args = [sys.executable, "-c", _LAUNCHER, str(log_file), *target]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    return subprocess.Popen(args, **kwargs)


class _Child:
    def __init__(self, name: str, target: list[str]) -> None:
        self.name = name
        self.target = target
        self.proc: subprocess.Popen | None = None
        self.identity: dict[str, str] = {}
        self.started_at = 0.0
        self.backoff = RESTART_BACKOFF_S
        self.next_start = 0.0
        self.restarts = 0


def run(argv: list[str]) -> int:
    """前台运行 serve 与已配置的渠道，子进程退出后按指数退避自动拉起。

    给 systemd（Restart=always）或 Windows 计划任务托管用：本进程是唯一的长期进程，
    收到 SIGTERM / Ctrl-C 时先停渠道再停 serve（serve 会优雅停机）。
    全程持有 start 文件锁，与并发的 gateway start 互斥。
    """
    parsed = _home_or_error(argv)
    if parsed is None:
        return 2
    home, rest = parsed
    try:
        with _start_lock(home):
            return _run_locked(rest, home)
    except TimeoutError:
        CliUI().error("另一个 gateway start/run 正在进行。")
        return 1


def _run_locked(argv: list[str], home: Path) -> int:
    ui = CliUI()
    blocked = _secret_policy_error(home)
    if blocked:
        ui.error(blocked)
        return 2
    state = _read_state(home)
    if _alive_pids(state) or _entry_alive(state.get("supervisor") or {}):
        ui.line(
            "gateway 已在运行（可能由 `gateway start` 或其它守护进程启动）。",
            tone="error",
            err=True,
        )
        return 1
    gateway_dir(home).mkdir(parents=True, exist_ok=True)
    log_file = log_path(home)
    log_line(home, "=== gateway run (foreground supervisor) ===")
    children = [
        _Child(
            "server",
            ["-m", "markbot", "serve", "--host", DEFAULT_HOST, "--port", str(DEFAULT_PORT)],
        )
    ]
    scripts: dict[str, Path] = {}
    for name in _enabled_channels(home):
        script = _channel_script(name, home)
        if script is None:
            log_line(home, f"未找到 channels/{name}/channel.py，跳过该渠道")
            continue
        scripts[name] = script
        children.append(_Child(name, [str(script)]))
    stopping = {"flag": False}

    def request_stop(*_args: Any) -> None:
        stopping["flag"] = True

    for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, request_stop)
            except (OSError, ValueError):
                pass

    def save_state() -> None:
        current: dict[str, Any] = {
            "started_at": _now(),
            "log": str(log_file),
            "mode": "foreground",
            "managed_by": "systemd" if os.environ.get("INVOCATION_ID") else "",
            "supervisor": {"pid": os.getpid(), **_process_identity(os.getpid())},
        }
        for child in children:
            if child.proc is not None:
                entry: dict[str, Any] = {
                    "pid": child.proc.pid, "restarts": child.restarts, **child.identity,
                }
                if child.name == "server":
                    entry.update(host=DEFAULT_HOST, port=DEFAULT_PORT)
                    current["server"] = entry
                else:
                    entry["script"] = str(scripts.get(child.name, ""))
                    current.setdefault("channels", {})[child.name] = entry
        _write_state(home, current)

    try:
        while not stopping["flag"]:
            now = time.time()
            changed = False
            for child in children:
                proc = child.proc
                if proc is not None and proc.poll() is None:
                    if now - child.started_at > STABLE_AFTER_S:
                        child.backoff = RESTART_BACKOFF_S
                    continue
                if proc is not None:
                    log_line(
                        home,
                        f"{child.name} 退出 code={proc.returncode}，{child.backoff:.0f}s 后重启",
                    )
                    child.proc = None
                    child.next_start = now + child.backoff
                    child.backoff = min(MAX_RESTART_BACKOFF_S, child.backoff * 2)
                    child.restarts += 1
                    changed = True
                    continue
                if now < child.next_start:
                    continue
                if child.name != "server" and _health() is None:
                    continue  # 渠道依赖 serve：等 serve 就绪
                child.proc = _spawn_child(child.target, log_file, home=home)
                child.identity = _process_identity(child.proc.pid)
                child.started_at = now
                log_line(home, f"启动 {child.name} pid={child.proc.pid}")
                changed = True
            if changed:
                save_state()
            time.sleep(1.0)
    finally:
        log_line(home, "=== gateway run 停止 ===")
        # 先停 serve（等它把在途回合收尾完，渠道仍在可投递结果），再停渠道
        for child in children:
            if child.proc is not None and child.proc.poll() is None:
                _terminate(child.proc)
        _clear_state(home)
    return 0


def _terminate(proc: subprocess.Popen, timeout_s: float = 75.0) -> None:
    """先礼后兵：POSIX 发 SIGTERM（serve 会优雅停机），超时再杀进程树。"""
    try:
        if os.name == "nt":
            # 无控制台的子进程不一定收得到 CTRL_BREAK：等待时间短一些，再强制结束进程树
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
            timeout_s = min(timeout_s, 20.0)
        else:
            proc.terminate()
        proc.wait(timeout=timeout_s)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if os.name == "nt":
            _kill_tree(proc.pid)
        else:
            try:
                proc.kill()
            except OSError:
                pass


def stop(argv: list[str]) -> int:
    parsed = _home_or_error(argv)
    if parsed is None:
        return 2
    home, _rest = parsed
    ui = CliUI()
    state = _read_state(home)
    if not state:
        ui.line("gateway 未运行。", tone="muted")
        return 1
    if state.get("managed_by") == "systemd":
        ui.line(
            "gateway 由 systemd 管理，请运行：systemctl --user stop markbot",
            tone="warn",
            err=True,
        )
        return 1
    supervisor = int((state.get("supervisor") or {}).get("pid") or 0)
    if supervisor and _entry_alive(state.get("supervisor") or {}):
        # 前台守护模式：通知守护进程退出，由它按顺序停止子进程
        log_line(home, "=== gateway stop (supervisor) ===")
        if os.name == "nt":
            _kill_tree(supervisor, timeout_s=SERVER_STOP_TIMEOUT_S)
        else:
            try:
                os.kill(supervisor, signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(320):
                if not _is_alive(supervisor):
                    break
                time.sleep(0.25)
        _clear_state(home)
        ui.ok("gateway 已停止。")
        return 0

    log_line(home, "=== gateway stop ===")
    # 先停 serve（它要等在途回合收尾，期间渠道仍在线可把结果发出去），再停渠道；
    # 顺序反了会把正在回复的任务结果丢掉。
    targets: list[tuple[dict[str, Any], str, float]] = [
        (state.get("server") or {}, "markbot serve", SERVER_STOP_TIMEOUT_S)
    ]
    channels = state.get("channels")
    if isinstance(channels, dict):
        for name, entry in channels.items():
            if isinstance(entry, dict):
                targets.append(
                    (entry, _channel_label(name, home), 5.0)
                )
    legacy = state.get("channel")
    if isinstance(legacy, dict):
        targets.append((legacy, _channel_label("feishu", home), 5.0))
    for entry, label, timeout_s in targets:
        pid = int(entry.get("pid") or 0)
        if _entry_alive(entry):
            _kill_tree(pid, timeout_s=timeout_s)
            ui.ok(f"已停止 {label} (pid {pid})")
    _clear_state(home)
    ui.ok("gateway 已停止。")
    log_line(home, "stopped")
    return 0


def restart(argv: list[str]) -> int:
    parsed = _home_or_error(argv)
    if parsed is None:
        return 2
    home, rest = parsed
    if _read_state(home):
        stop(["--home", str(home)])
        time.sleep(1.0)
    return start(["--home", str(home), *rest])


def _health_overview(health: dict[str, Any]) -> str:
    """把 /health 的关键字段压成一行摘要，完整 JSON 仍留给 API/日志。"""
    parts: list[str] = []
    if "tools" in health:
        parts.append(f"{health['tools']} 工具")
    if "skills" in health:
        parts.append(f"{health['skills']} 技能")
    cron = health.get("cron")
    if isinstance(cron, dict):
        parts.append(f"定时任务 {cron.get('jobs', 0)} 个（{cron.get('state', '?')}）")
    tasks = health.get("tasks")
    if isinstance(tasks, dict) and tasks.get("active"):
        parts.append(f"活跃任务 {tasks['active']} 个")
    if health.get("tokens_today"):
        parts.append(f"今日 token {health['tokens_today']}")
    required = health.get("restart_required")
    if required:
        parts.append("需要重启: " + ", ".join(str(item) for item in required))
    return " · ".join(parts)


def status(argv: list[str]) -> int:
    parsed = _home_or_error(argv)
    if parsed is None:
        return 2
    home, _rest = parsed
    ui = CliUI()
    state = _read_state(home)
    if not state:
        if ui.rich:
            ui.panel(
                "MarkBot Gateway",
                [
                    ("状态", ui.badge("未运行", tone="muted", symbol="bullet")),
                    ("日志目录", str(gateway_dir(home))),
                ],
            )
        else:
            print("gateway 未运行。")
            print(f"日志目录: {gateway_dir(home)}")
        return 1

    server = state.get("server") or {}
    server_pid = int(server.get("pid") or 0)
    server_alive = _entry_alive(server)
    server_url = f"http://{server.get('host')}:{server.get('port')}"

    entries: list[tuple[str, dict[str, Any]]] = []
    channels = state.get("channels")
    if isinstance(channels, dict):
        entries.extend(
            (_channel_label(name, home), entry)
            for name, entry in channels.items()
            if isinstance(entry, dict)
        )
    legacy = state.get("channel")
    if isinstance(legacy, dict):
        entries.append((_channel_label("feishu", home), legacy))
    channel_states = [
        (label, entry, int(entry.get("pid") or 0), _entry_alive(entry))
        for label, entry in entries
    ]
    all_alive = all(alive for _, _, _, alive in channel_states)
    ok = server_alive and all_alive
    health = _health()

    if not ui.rich:
        print(f"启动时间: {state.get('started_at')}")
        print(f"日志: {state.get('log')}")
        print(
            f"markbot serve: {'运行中' if server_alive else '已停止'}  pid={server_pid}  "
            f"{server_url}"
        )
        for label, _, channel_pid, channel_alive in channel_states:
            print(
                f"{label}: {'运行中' if channel_alive else '已停止'}  pid={channel_pid}"
            )
        if not entries:
            print("渠道: 未配置（仅 HTTP 入口）")
        print(f"健康检查: {'ok' if health else '不可用'}  {health or ''}")
        return 0 if ok else 1

    any_alive = server_alive or any(alive for _, _, _, alive in channel_states)
    if ok:
        overall = ui.badge("运行中", tone="success", symbol="ok")
    elif any_alive:
        overall = ui.badge("部分异常", tone="warn", symbol="warn")
    else:
        overall = ui.badge("已停止", tone="error", symbol="fail")
    if health:
        health_status = str(health.get("status") or "ok")
        health_tone = {
            "ok": "success",
            "degraded": "warn",
        }.get(health_status, "error")
        health_symbol = {
            "success": "ok",
            "warn": "warn",
        }.get(health_tone, "fail")
        health_badge: Any = ui.badge(
            health_status, tone=health_tone, symbol=health_symbol
        )
    else:
        health_badge = ui.badge("不可用", tone="warn", symbol="warn")

    rows: list[tuple[str, Any]] = [
        ("状态", overall),
        ("启动时间", state.get("started_at") or "-"),
        ("日志", state.get("log") or "-"),
        ("健康检查", health_badge),
    ]
    overview = _health_overview(health) if health else ""
    if overview:
        rows.append(("健康概况", overview))
    ui.panel("MarkBot Gateway", rows)

    component_rows: list[tuple[Any, ...]] = [
        (
            "markbot serve",
            ui.badge(
                "运行中" if server_alive else "已停止",
                tone="success" if server_alive else "error",
                symbol="ok" if server_alive else "fail",
            ),
            str(server_pid),
            server_url,
        )
    ]
    for label, entry, channel_pid, channel_alive in channel_states:
        component_rows.append(
            (
                label,
                ui.badge(
                    "运行中" if channel_alive else "已停止",
                    tone="success" if channel_alive else "error",
                    symbol="ok" if channel_alive else "fail",
                ),
                str(channel_pid),
                str(entry.get("script") or "-"),
            )
        )
    ui.table("组件", ["组件", "状态", "PID", "地址 / 脚本"], component_rows)
    if not entries:
        ui.line("渠道: 未配置（仅 HTTP 入口）", tone="muted")
    return 0 if ok else 1


ACTIONS = {
    "start": start,
    "run": run,
    "stop": stop,
    "restart": restart,
    "status": status,
}


def gateway_command(argv: list[str]) -> int:
    action = argv[0] if argv else "status"
    if action not in ACTIONS:
        print("用法: markbot gateway start|run|stop|restart|status", file=sys.stderr)
        return 2
    return ACTIONS[action](argv[1:])
