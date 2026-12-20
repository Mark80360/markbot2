"""确定性目录哈希：信任表、快照与优化器门禁共用。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from pathlib import Path

EMPTY_TREE = "sha256:" + hashlib.sha256(b"").hexdigest()
_SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".git"}


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entries(root: Path) -> list[tuple[str, str, bool, bytes]]:
    """(相对路径, 类型, 可执行, 内容/链接目标)；不跟随符号链接目录。

    符号链接本身是包内容的一部分：指向包外文件的链接若不进哈希，批准后
    改指向不会被信任表发现。执行位同理（脚本被 chmod +x 是行为变化）。
    """
    root = Path(root)
    if not root.exists() and not root.is_symlink():
        return []
    found: list[tuple[str, str, bool, bytes]] = []

    def walk(directory: Path) -> None:
        try:
            children = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in children:
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            if any(part in _SKIP_DIRS for part in rel.split("/")):
                continue
            if entry.is_symlink():
                target = os.readlink(path)
                found.append((rel, "link", False, target.encode("utf-8", "surrogateescape")))
            elif entry.is_dir(follow_symlinks=False):
                walk(path)
            elif entry.is_file(follow_symlinks=False):
                executable = bool(entry.stat(follow_symlinks=False).st_mode & 0o111)
                found.append((rel, "file", executable, path.read_bytes()))
            else:
                found.append((rel, "other", False, b""))

    if root.is_dir():
        # 根目录本身是链接时仍哈希其内容（包目录常以链接形式放置）
        walk(root)
    elif root.is_symlink():
        found.append((".", "link", False, os.readlink(root).encode("utf-8", "surrogateescape")))
    elif root.is_file():
        executable = bool(root.stat().st_mode & 0o111)
        found.append((root.name, "file", executable, root.read_bytes()))
    return sorted(found, key=lambda item: item[0])


def iter_files(root: Path) -> Iterator[tuple[str, bytes]]:
    """按相对路径排序产出普通文件；忽略隐藏缓存与符号链接（链接只进 tree_hash）。"""
    for rel, kind, _executable, data in _entries(Path(root)):
        if kind == "file":
            yield rel, data


def tree_hash(root: Path) -> str:
    """对目录内容做稳定哈希，返回 ``sha256:<hex>``。

    含相对路径、类型、执行位、文件内容与符号链接目标（行为变化：旧信任表
    里的 hash 与新算法不一致，包需重新 `markbot trust` 批准一次）。
    """
    digest = hashlib.sha256()
    for rel, kind, executable, data in _entries(Path(root)):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(kind.encode("ascii"))
        digest.update(b"x\0" if executable else b"-\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def short_hash(value: str) -> str:
    return value.split(":", 1)[-1][:12]


__all__ = ["EMPTY_TREE", "hash_bytes", "iter_files", "short_hash", "tree_hash"]
