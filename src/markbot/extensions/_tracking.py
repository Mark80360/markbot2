"""会话内的文件读写跟踪（扩展间共享的库模块，加载器会跳过 ``_`` 开头的文件；ADR 0012）。

- 读文件时记下文件状态（mtime + 大小 + 内容哈希），写/改之前检查文件是否在读取后被外部改过，
  避免覆盖用户在编辑器里的改动；
- 记录本会话改过哪些文件、增删多少行（交付报告用）；
- 记录「改了代码之后有没有验证过」，供 Agent Loop 的验证提醒使用。

状态挂在会话对象的属性上，只在进程内有效；不写入会话事件（会话事实仍以 events.jsonl 为准）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 改了这些后缀的文件才需要「验证提醒」；文档、配置以外的都算代码
NON_CODE_SUFFIXES = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".log", ".csv", ".json", ".yaml", ".yml", ".toml",
     ".ini", ".cfg", ".html", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".pdf"}
)


# 同文件写锁：并行工具调用/多会话同时改同一文件时串行化「读-改-写」，
# 避免后写覆盖先写。锁表只增不减（路径数有界于工作区文件数）。
_FILE_LOCKS: dict[str, threading.Lock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


@contextmanager
def file_locks(paths: Any) -> Iterator[None]:
    """按排序后的路径依次加锁（防死锁），退出时逆序释放。"""
    keys = sorted({str(Path(path)) for path in paths})
    locks: list[threading.Lock] = []
    with _FILE_LOCKS_GUARD:
        for key in keys:
            locks.append(_FILE_LOCKS.setdefault(key, threading.Lock()))
    for lock in locks:
        lock.acquire()
    try:
        yield
    finally:
        for lock in reversed(locks):
            lock.release()


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def file_state(path: Path, data: bytes | None = None) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    state: dict[str, Any] = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
    if data is not None:
        state["sha1"] = _digest(data)
    return state


def _reads(session: Any) -> dict[str, dict[str, Any]]:
    reads = getattr(session, "file_reads", None)
    if reads is None:
        reads = {}
        try:
            session.file_reads = reads
        except AttributeError:
            pass
    return reads


def record_read(session: Any, path: Path, data: bytes | None = None) -> None:
    state = file_state(path, data)
    if state is not None:
        _reads(session)[str(path)] = state


def stale_reason(session: Any, path: Path) -> str | None:
    """文件在本会话读取之后被外部修改过时返回原因；没读过或没变化返回 None。"""
    known = _reads(session).get(str(path))
    if not known:
        return None
    current = file_state(path)
    if current is None:
        return f"{path} 在读取之后被删除了"
    if "sha1" in known:
        # 有哈希时以内容为准复检：mtime/size 相同也可能被同尺寸改写
        # 并恢复时间戳，不能只看元数据就放行
        try:
            if _digest(path.read_bytes()) == known["sha1"]:
                return None
        except OSError:
            pass
    elif current["mtime_ns"] == known["mtime_ns"] and current["size"] == known["size"]:
        return None
    return (
        f"{path} 在你上次读取之后被修改过（可能是用户在编辑器里改的）。"
        "请先重新读取文件，确认最新内容后再修改，避免覆盖别人的改动"
    )


def record_change(
    session: Any, path: Path, *, added: int = 0, removed: int = 0, action: str = "edit",
    data: bytes | None = None,
) -> None:
    """记录一次改动，并把新状态记为「已读」（自己的改动不算外部修改）。"""
    changes = getattr(session, "file_changes", None)
    if changes is None:
        changes = {}
        try:
            session.file_changes = changes
        except AttributeError:
            return
    key = str(path)
    entry = changes.setdefault(key, {"added": 0, "removed": 0, "actions": []})
    entry["added"] += added
    entry["removed"] += removed
    if action not in entry["actions"]:
        entry["actions"].append(action)
    entry["at"] = time.time()
    if action == "delete":
        _reads(session).pop(key, None)
    else:
        record_read(session, path, data)
    if Path(key).suffix.lower() not in NON_CODE_SUFFIXES:
        try:
            session.code_changed_at = time.time()
        except AttributeError:
            pass


def mark_verified(session: Any, *, ok: bool, kind: str, summary: str = "") -> None:
    """记录一次验证（测试 / 静态检查 / 构建）。

    只有验证**通过**才写 ``verified_at``：失败的验证若也刷新该时间戳，
    验证闭环会把「跑了但没过」误判为「已验证」，放行未修复的改动。
    失败只进 ``verifications`` 记录并记 ``verification_failed_at``。
    """
    if session is None:
        return
    try:
        now = time.time()
        if ok:
            session.verified_at = now
        else:
            session.verification_failed_at = now
        records = getattr(session, "verifications", None)
        if records is None:
            records = []
            session.verifications = records
        records.append({"kind": kind, "ok": bool(ok), "summary": summary[:300], "at": now})
        del records[:-20]
    except AttributeError:
        pass


# ------------------------------------------------------------------ git 差分
# shell 命令改文件不经 fs 工具，file_changes 里没有记录，验证闭环会被绕过
# （sed -i / 重定向 / 脚本写文件后声称完成）。命令前后各取一次 git status
# 快照做差分，把变化补记进 file_changes。快照含脏文件的内容指纹：已脏文件
# 被再次修改时 status 码不变（`` M`` -> `` M``），只看状态码会漏。
_GIT_SNAPSHOT_MAX_FILES = 500
_GIT_HASH_MAX_BYTES = 2 * 1024 * 1024


def _git_sync(root: Path, *args: str) -> str | None:
    """同步/测试路径直接调用 git（扩展工具路径必须走异步 ``_git(env=...)``）。"""
    git = shutil.which("git")
    if git is None or not Path(root).is_dir():
        return None
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            [git, "-C", str(root), *args],
            capture_output=True, timeout=10, creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="surrogateescape")


async def _git(root: Path, *args: str, env: Any = None) -> str | None:
    """经 ``ctx.env.exec_argv``/``exec`` 调 git；兼容旧环境/无 env 的同步回退。"""
    if not Path(root).is_dir():
        return None
    if env is None:
        return await asyncio.to_thread(_git_sync, Path(root), *args)
    argv = ["git", "-C", str(root), *args]
    try:
        exec_argv = getattr(env, "exec_argv", None)
        if callable(exec_argv):
            result = await exec_argv(argv, cwd=Path(root), timeout_s=10.0)
        else:
            command = " ".join(
                f'"{part}"' if (" " in part or "\t" in part) else part for part in argv
            )
            result = await env.exec(command, timeout_s=10.0)
    except Exception:  # noqa: BLE001 - git 不可用/策略拒绝都按快照不可用处理
        return None
    if getattr(result, "timed_out", False) or int(getattr(result, "returncode", 1) or 0) != 0:
        return None
    stdout = getattr(result, "stdout", None)
    if isinstance(stdout, bytes):
        return stdout.decode("utf-8", errors="surrogateescape")
    if not isinstance(stdout, str):
        return None
    return stdout


def _snapshot_from_status(repo: Path, raw: str) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    entries = raw.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if code[0] in "RC" or code[1] in "RC":
            index += 1  # -z 模式下重命名/复制多带一个源路径字段
        if len(snapshot) >= _GIT_SNAPSHOT_MAX_FILES:
            break
        fingerprint = code
        target = repo / rel
        try:
            stat = target.stat()
        except OSError:
            fingerprint += ":missing"
        else:
            fingerprint += f":{stat.st_size}:{stat.st_mtime_ns}"
            if stat.st_size <= _GIT_HASH_MAX_BYTES and target.is_file():
                try:
                    fingerprint += ":" + _digest(target.read_bytes())
                except OSError:
                    pass
        snapshot[rel] = fingerprint
    snapshot["\0repo"] = str(repo)
    return snapshot


async def git_status_snapshot_async(
    root: Path | str | None, env: Any = None
) -> dict[str, str] | None:
    """异步版：经 ``ctx.env`` 取 git 快照，供 shell 等扩展工具使用。"""
    if root is None:
        return None
    base = Path(root)
    top = await _git(base, "rev-parse", "--show-toplevel", env=env)
    if top is None or not top.strip():
        return None
    repo = Path(top.strip())
    raw = await _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", env=env)
    if raw is None:
        return None
    return _snapshot_from_status(repo, raw)


def git_status_snapshot(root: Path | str | None) -> dict[str, str] | None:
    """``{相对路径: 状态码+内容指纹}``；不是 git 仓库 / git 不可用返回 None。"""
    if root is None:
        return None
    base = Path(root)
    top = _git_sync(base, "rev-parse", "--show-toplevel")
    if top is None or not top.strip():
        return None
    repo = Path(top.strip())
    raw = _git_sync(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if raw is None:
        return None
    return _snapshot_from_status(repo, raw)


def record_git_diff(
    session: Any, before: dict[str, str] | None, after: dict[str, str] | None
) -> list[str]:
    """把两次 git 快照之间的变化补记进 ``file_changes``，返回变化路径。"""
    if session is None or before is None or after is None:
        return []
    repo = Path(after.get("\0repo") or before.get("\0repo") or ".")
    changed: list[str] = []
    for rel in sorted(set(before) | set(after)):
        if rel.startswith("\0") or before.get(rel) == after.get(rel):
            continue
        path = repo / rel
        action = "shell"
        if rel not in after:
            # 命令把文件改回与 HEAD 一致（或删掉未跟踪文件）：仍算本回合动过
            action = "shell"
        elif not path.exists():
            action = "delete"
        record_change(session, path, action=action)
        changed.append(str(path))
    return changed


def has_test_config(root: Path | str | None) -> bool:
    """工作区里能否检测到测试/检查配置（检测不到时验证闭环降为提醒一次）。"""
    if root is None:
        return False
    base = Path(root)
    if not base.is_dir():
        return False
    pyproject = ""
    try:
        pyproject = (base / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    if "[tool.pytest" in pyproject or "[tool.ruff" in pyproject:
        return True
    for name in ("pytest.ini", "tox.ini", "noxfile.py", "conftest.py", "go.mod",
                 "Cargo.toml", "ruff.toml", ".ruff.toml", "mypy.ini",
                 "pyrightconfig.json", "tsconfig.json"):
        if (base / name).exists():
            return True
    if (base / "tests").is_dir() and (pyproject or (base / "setup.py").exists()):
        return True
    try:
        setup_cfg = (base / "setup.cfg").read_text(encoding="utf-8", errors="replace")
    except OSError:
        setup_cfg = ""
    if "[tool:pytest]" in setup_cfg:
        return True
    package = base / "package.json"
    if package.is_file():
        try:
            scripts = json.loads(package.read_text(encoding="utf-8", errors="replace"))
            if isinstance(scripts, dict) and (scripts.get("scripts") or {}).get("test"):
                return True
        except (OSError, ValueError):
            pass
    makefile = base / "Makefile"
    if makefile.is_file():
        try:
            text = makefile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if any(line.startswith(("test:", "check:", "lint:")) for line in text.splitlines()):
            return True
    return False


def needs_verification(session: Any) -> bool:
    changed = getattr(session, "code_changed_at", None)
    if not changed:
        return False
    verified = getattr(session, "verified_at", None) or 0
    return verified < changed


def changes_summary(session: Any, limit: int = 20) -> str:
    changes = getattr(session, "file_changes", None) or {}
    if not changes:
        return ""
    lines = [
        f"- {path}（+{entry['added']} -{entry['removed']}，{'/'.join(entry['actions'])}）"
        for path, entry in list(changes.items())[:limit]
    ]
    if len(changes) > limit:
        lines.append(f"- …另有 {len(changes) - limit} 个文件")
    return "\n".join(lines)


__all__ = [
    "changes_summary",
    "file_locks",
    "file_state",
    "git_status_snapshot",
    "git_status_snapshot_async",
    "has_test_config",
    "mark_verified",
    "needs_verification",
    "record_change",
    "record_git_diff",
    "record_read",
    "stale_reason",
]
