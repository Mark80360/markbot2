"""学习层文件树的共用遍历、快照与原子切换。

记忆整理、优化器快照/晋升/回滚与门禁此前各写了一份 ``rglob`` 遍历和
「先清空再逐个写」的替换逻辑，口径不一致（有的跳过符号链接、有的用
``errors="replace"`` 静默损坏非 UTF-8 文件、有的写一半崩溃就留下半棵树）。
这里收敛为唯一实现：

- 遍历按相对 POSIX 路径排序，跳过缓存目录；符号链接默认不跟随；
- 文本读取严格 UTF-8，非 UTF-8 直接报错而不是替换字符；
- 整树写入先落到同级临时目录，再用目录重命名原子切换，失败恢复旧树。
"""

from __future__ import annotations

import os
import shutil
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath

_SKIP_PARTS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".git"}


def validate_rel_path(rel: str) -> str:
    """校验树内相对路径，拒绝绝对路径与 ``..`` 逃逸，返回规范化 POSIX 路径。"""
    text = str(rel or "").replace("\\", "/")
    pure = PurePosixPath(text)
    if not text or pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise ValueError(f"非法树内路径: {rel!r}")
    return pure.as_posix()


def iter_tree_files(
    root: Path, *, include_symlinks: bool = False
) -> Iterator[tuple[str, Path]]:
    """按相对路径排序产出 ``(rel, path)``；不跟随符号链接目录。"""
    root = Path(root)
    if not root.exists():
        return
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        # 符号链接目录不进入：否则树外文件会被当成学习层内容读/删
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _SKIP_PARTS and not (base / name).is_symlink()
        )
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            if any(part in _SKIP_PARTS for part in rel.split("/")):
                continue
            if path.is_symlink() and not include_symlinks:
                continue
            if path.is_file() or path.is_symlink():
                found.append((rel, path))
    yield from sorted(found, key=lambda item: item[0])


def tree_rels(root: Path, *, include_symlinks: bool = False) -> list[str]:
    return [rel for rel, _ in iter_tree_files(root, include_symlinks=include_symlinks)]


def read_tree_text(root: Path) -> dict[str, str]:
    """整树读为文本字典；非 UTF-8 文件报错（静默替换会让回滚写回损坏内容）。"""
    root = Path(root)
    tree: dict[str, str] = {}
    for rel, path in iter_tree_files(root):
        try:
            tree[rel] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"文件不是合法 UTF-8，拒绝按文本树处理: {rel}") from exc
    return tree


def atomic_write_text(path: Path, text: str) -> None:
    """单文件原子写：临时文件 + ``os.replace``，临时名带 pid/线程避免撞名。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _swap_dir(staged: Path, root: Path) -> None:
    """把已写好的 ``staged`` 原子切换为 ``root``；失败时恢复旧目录。"""
    if root.is_symlink():
        root = root.resolve()
    if not root.exists():
        os.replace(staged, root)
        return
    if not root.is_dir():
        raise ValueError(f"目标不是目录: {root}")
    backup = root.parent / f".{root.name}.old-{uuid.uuid4().hex[:12]}"
    os.replace(root, backup)
    try:
        os.replace(staged, root)
    except BaseException:
        os.replace(backup, root)
        raise
    shutil.rmtree(backup, ignore_errors=True)


def write_tree_atomic(
    root: Path, tree: Mapping[str, str], *, clear: bool = True
) -> None:
    """整树原子写入。``clear=False`` 时先复制现有树再覆盖给定文件。"""
    root = Path(root)
    payload = {validate_rel_path(rel): str(text) for rel, text in tree.items()}
    for rel, text in payload.items():
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"文件内容不是合法 UTF-8: {rel}") from exc
    root.parent.mkdir(parents=True, exist_ok=True)
    staged = root.parent / f".{root.name}.tmp-{uuid.uuid4().hex[:12]}"
    try:
        staged.mkdir(parents=True)
        if not clear and root.is_dir():
            for rel, path in iter_tree_files(root):
                dest = staged / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
        for rel, text in payload.items():
            dest = staged / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        _swap_dir(staged, root)
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def copy_tree_atomic(source: Path, dest: Path) -> None:
    """按字节复制整棵树（评测副本用：不经文本解码，不改变内容）。"""
    source, dest = Path(source), Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged = dest.parent / f".{dest.name}.tmp-{uuid.uuid4().hex[:12]}"
    try:
        staged.mkdir(parents=True)
        for rel, path in iter_tree_files(source):
            target = staged / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        _swap_dir(staged, dest)
    finally:
        if staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def capture_files(root: Path, rels: Iterable[str]) -> dict[str, str | None]:
    """快照指定相对路径；不存在记 ``None``，读失败/非 UTF-8 向上抛。"""
    root = Path(root)
    files: dict[str, str | None] = {}
    for rel in rels:
        rel = validate_rel_path(rel)
        path = root / rel
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            files[rel] = None
        except UnicodeDecodeError as exc:
            raise ValueError(f"文件不是合法 UTF-8，拒绝快照: {rel}") from exc
    return files


def restore_files(
    root: Path,
    files: Mapping[str, str | None],
    *,
    extra_rels: Iterable[str] = (),
    on_error: Callable[[str, OSError], None] | None = None,
) -> list[str]:
    """把 ``capture_files`` 的快照写回，并删除快照外的新增文件（``extra_rels``）。

    返回实际改动的相对路径。单个文件失败时调用 ``on_error`` 并继续（回滚
    场景宁可多恢复几个文件）；没有 ``on_error`` 时向上抛。
    """
    root = Path(root)
    changed: list[str] = []

    def apply(rel: str, text: str | None) -> None:
        path = root / rel
        try:
            current = path.read_text(encoding="utf-8") if path.is_file() else None
        except (OSError, UnicodeDecodeError):
            current = "\0unreadable"
        if current == text:
            return
        try:
            if text is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_text(path, text)
        except OSError as exc:
            if on_error is None:
                raise
            on_error(rel, exc)
            return
        changed.append(rel)

    for rel, text in files.items():
        apply(validate_rel_path(rel), text)
    for rel in extra_rels:
        rel = validate_rel_path(rel)
        if rel not in files:
            apply(rel, None)
    return changed


__all__ = [
    "atomic_write_text",
    "capture_files",
    "copy_tree_atomic",
    "iter_tree_files",
    "read_tree_text",
    "restore_files",
    "tree_rels",
    "validate_rel_path",
    "write_tree_atomic",
]
