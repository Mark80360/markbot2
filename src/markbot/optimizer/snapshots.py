"""学习层快照、晋升与回滚。

命名与记忆快照对齐：这里的快照是整棵 ``learned/``（``*_learned_snapshot`` /
``rollback_learned``），记忆整理器的快照只覆盖记忆文件
（``memory.consolidator.*_memory_snapshot``）。旧名保留为别名。

晋升/回滚都是整树原子切换（临时目录 + 目录重命名，见 ``schema.trees``），
不再「先清空 learned/ 再逐个写」——中途崩溃不会留下半棵树。
"""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from markbot.schema.hashing import hash_bytes, short_hash, tree_hash
from markbot.schema.locking import learned_write_lock
from markbot.schema.models import LearnedManifest, SnapshotEntry
from markbot.schema.trees import read_tree_text, validate_rel_path, write_tree_atomic


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def read_tree(root: Path) -> dict[str, str]:
    """整树读为文本；非 UTF-8 文件直接报错（替换字符会让回滚写回损坏内容）。"""
    return read_tree_text(Path(root))


def write_tree(root: Path, tree: dict[str, str], *, clear: bool = True) -> None:
    """整树原子写入（先落临时目录再切换），路径逃逸与非 UTF-8 内容拒绝。"""
    write_tree_atomic(Path(root), tree, clear=clear)


def _tree_digest(tree: dict[str, str]) -> str:
    """内存中树的哈希：落临时目录后用 ``tree_hash``，与磁盘口径永远一致。"""
    with tempfile.TemporaryDirectory(prefix="markbot-tree-") as tmp:
        root = Path(tmp) / "tree"
        write_tree_atomic(root, tree)
        return tree_hash(root)


def create_learned_snapshot(learned_dir: Path, snapshots_root: Path) -> str:
    learned_dir = Path(learned_dir)
    tree = read_tree(learned_dir)  # 非 UTF-8 在这里就拒绝，不产生损坏快照
    # 以可恢复内容的哈希为准：执行位/符号链接不进文本树，回滚后必须能对上
    digest = _tree_digest(tree)
    name = short_hash(digest)
    target = Path(snapshots_root) / name
    meta_path = target / "meta.json"
    if meta_path.exists():
        # 快照按内容哈希命名：同一内容已存在就不再重复复制整棵树
        try:
            if json.loads(meta_path.read_text(encoding="utf-8")).get("hash") == digest:
                return digest
        except ValueError:
            pass
    payload = dict(tree)
    payload["tree.json"] = json.dumps(tree, ensure_ascii=False, indent=2)
    payload["meta.json"] = json.dumps(
        {"hash": digest, "created_at": _now()}, ensure_ascii=False, indent=2
    )
    write_tree_atomic(target, payload)
    return digest


create_snapshot = create_learned_snapshot


def list_learned_snapshots(snapshots_root: Path) -> list[dict[str, Any]]:
    root = Path(snapshots_root)
    if not root.exists():
        return []
    items: list[dict[str, Any]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        meta: dict[str, Any] = {}
        meta_path = child / "meta.json"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except ValueError:
                meta = {}
        items.append(
            {
                "name": child.name,
                "hash": meta.get("hash", ""),
                "created_at": meta.get("created_at", ""),
                "path": str(child),
            }
        )
    return sorted(items, key=lambda item: item.get("created_at", ""))


list_snapshots = list_learned_snapshots


def _find_snapshot(snapshots_root: Path, target: str | None) -> Path:
    items = list_learned_snapshots(snapshots_root)
    if not items:
        raise FileNotFoundError("没有可回滚的快照")
    if not target:
        return Path(items[-1]["path"])
    for item in items:
        if item["name"] == target or item["hash"] == target or item["hash"].endswith(target):
            return Path(item["path"])
    raise FileNotFoundError(f"找不到快照: {target}")


class LearnedConflict(RuntimeError):
    """候选基于的学习层版本已过期（评估期间有其它写入方修改了 learned/）。"""


def _load_snapshot_tree(snapshot: Path) -> tuple[dict[str, str], str]:
    """读取并校验快照：tree.json 结构、路径、meta hash 与内容必须一致。"""
    try:
        data = json.loads((snapshot / "tree.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"快照损坏（tree.json 不可读）: {snapshot.name}") from exc
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError(f"快照损坏（tree.json 结构错误）: {snapshot.name}")
    tree = {validate_rel_path(k): v for k, v in data.items()}
    meta_hash = ""
    meta_path = snapshot / "meta.json"
    if meta_path.exists():
        try:
            meta_hash = str(json.loads(meta_path.read_text(encoding="utf-8")).get("hash", ""))
        except ValueError as exc:
            raise ValueError(f"快照损坏（meta.json 不可读）: {snapshot.name}") from exc
    digest = _tree_digest(tree)
    if meta_hash and meta_hash != digest:
        raise ValueError(
            f"快照内容与 meta hash 不一致，拒绝回滚: {snapshot.name}"
        )
    return tree, meta_hash or digest


def _unsnapshotted_changes(learned_dir: Path) -> list[str]:
    """当前 learned/ 相对 manifest 的未快照改动（回滚会把它们丢掉）。"""
    manifest = read_manifest(learned_dir)
    if manifest is None:
        return []
    try:
        current = read_tree(learned_dir)
    except (OSError, ValueError):
        return ["<unreadable>"]
    expected = {entry.path: entry.sha256 for entry in manifest.entries}
    changed: list[str] = []
    for rel, text in current.items():
        if rel == "manifest.json":
            continue
        if expected.get(rel) != hash_bytes(text.encode("utf-8")):
            changed.append(rel)
    changed.extend(rel for rel in expected if rel not in current)
    return sorted(changed)


def rollback_learned(
    learned_dir: Path,
    snapshots_root: Path,
    target: str | None = None,
    *,
    expected_hash: str | None = None,
    force: bool = False,
) -> str:
    """整树原子回滚到快照，返回快照 hash。

    冲突检查：``expected_hash`` 与当前不一致、或当前 learned/ 有 manifest
    之外的未快照改动（记忆工具在晋升后写过）时拒绝，除非 ``force=True``。
    """
    learned_dir = Path(learned_dir)
    snapshot = _find_snapshot(snapshots_root, target)
    tree, digest = _load_snapshot_tree(snapshot)
    with learned_write_lock(learned_dir):
        current_hash = _current_hash(learned_dir)
        if expected_hash is not None and current_hash != expected_hash:
            raise LearnedConflict(
                "learned/ 已被修改（与 expected_hash 不一致），放弃回滚"
            )
        if not force and current_hash != digest:
            changed = _unsnapshotted_changes(learned_dir)
            if changed:
                raise LearnedConflict(
                    "learned/ 有未快照的改动，回滚会丢失："
                    + ", ".join(changed[:10])
                    + "（确认丢弃时用 force=True）"
                )
        write_tree_atomic(learned_dir, tree)
        if tree_hash(learned_dir) != digest:
            raise ValueError("回滚后 learned/ hash 与快照不一致")
    return digest


restore_snapshot = rollback_learned


def _current_hash(learned_dir: Path) -> str:
    return tree_hash(Path(learned_dir))


def promote(
    candidate_tree: dict[str, str],
    learned_dir: Path,
    snapshots_root: Path,
    *,
    origin_task: str | None = None,
    expected_hash: str | None = None,
) -> tuple[str, str]:
    """晋升前先快照当前学习层；返回 (parent_hash, new_hash)。

    ``expected_hash`` 是候选生成时读到的学习层哈希。晋升会整体替换 ``learned/``，
    若这期间记忆工具/整理器写入过（哈希变化），直接覆盖会丢掉这些写入，因此拒绝晋升。
    ``new_hash`` 是晋升完成后 ``tree_hash(learned_dir)`` 的实际值。
    """
    learned_dir = Path(learned_dir)
    payload = {
        validate_rel_path(rel): text
        for rel, text in candidate_tree.items()
        if rel != "manifest.json"
    }
    for rel, text in payload.items():
        if not isinstance(text, str):
            raise ValueError(f"候选文件内容必须是文本: {rel}")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"候选文件不是合法 UTF-8: {rel}") from exc
    with learned_write_lock(learned_dir):
        if expected_hash is not None and _current_hash(learned_dir) != expected_hash:
            raise LearnedConflict("learned/ 在评估期间被修改，放弃本次晋升")
        return _promote_locked(payload, learned_dir, snapshots_root, origin_task)


def _promote_locked(
    payload: dict[str, str],
    learned_dir: Path,
    snapshots_root: Path,
    origin_task: str | None,
) -> tuple[str, str]:
    parent = create_learned_snapshot(learned_dir, snapshots_root)
    # manifest.snapshot 记录不含 manifest 自身的内容哈希（自引用无法成立）；
    # 返回的 new_hash 则是含 manifest 的整树哈希，与 tree_hash(learned) 一致。
    content_hash = _tree_digest(payload)
    entries = [
        SnapshotEntry(
            path=rel,
            source="learned",
            origin_task=origin_task,
            sha256=hash_bytes(text.encode("utf-8")),
        )
        for rel, text in sorted(payload.items())
    ]
    manifest = LearnedManifest(
        snapshot=content_hash,
        parent=parent,
        created_at=_now(),
        entries=entries,
    )
    final_tree = {**payload, "manifest.json": manifest.model_dump_json(indent=2)}
    write_tree_atomic(learned_dir, final_tree)
    new_hash = tree_hash(learned_dir)
    if new_hash != _tree_digest(final_tree):
        raise ValueError("晋升后 learned/ hash 与候选不一致")
    return parent, new_hash


def read_manifest(learned_dir: Path) -> LearnedManifest | None:
    path = Path(learned_dir) / "manifest.json"
    if not path.exists():
        return None
    try:
        return LearnedManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


__all__ = [
    "LearnedConflict",
    "create_learned_snapshot",
    "create_snapshot",
    "list_learned_snapshots",
    "list_snapshots",
    "promote",
    "read_manifest",
    "read_tree",
    "restore_snapshot",
    "rollback_learned",
    "write_tree",
]
