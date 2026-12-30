"""运维命令：数据目录 VERSION 戳、backup / restore。

- VERSION 戳：``<home>/VERSION`` 记录写入数据的 markbot / schema 版本，
  升级或恢复时能判断数据新旧；init / serve / backup 时刷新。
- backup：把 home 关键目录打包为 tar.gz，内含 manifest（逐文件
  sha256 + 版本戳）。默认**不含** ``secrets.toml`` 与 ``auth.token``
  （密钥不进备份包；需要时 ``--include-secrets`` 显式带上并自行保管）。
  logs/cache/gateway 等可再生目录不打包。
- restore：先校验 manifest 逐文件哈希与路径安全，再解包；目标 home
  非空时需 ``--force``，serve 正在运行时拒绝（除非 ``--force``）。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

from markbot import __version__
from markbot.cli.ui import CliUI
from markbot.kernel.config import markbot_home
from markbot.schema.version import SCHEMA_VERSION

VERSION_FILE = "VERSION"
MANIFEST_NAME = "markbot-backup-manifest.json"
# 关键目录/文件：配置、信任、学习层、记忆、定时任务、承诺、会话、工作区、包
BACKUP_ENTRIES = (
    "config.toml",
    "trust.json",
    "projects.json",
    VERSION_FILE,
    "learned",
    "memory",
    "cron",
    "commitments.db",
    "notify.db",
    "sessions",
    "workspace",
    "packages",
    "snapshots",
    "media",
    "channels",
)
SECRET_ENTRIES = ("secrets.toml", "auth.token")
_SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache"}
_SKIP_SUFFIXES = (".tmp", ".lock", "-wal", "-shm", "-journal")


_SQLITE_HEADER = b"SQLite format 3\x00"


def _snapshot_sqlite_bytes(path: Path) -> bytes:
    """用 SQLite 在线 backup API 取一致快照（包含 WAL 中尚未 checkpoint 的内容）。"""
    with tempfile.TemporaryDirectory(prefix="markbot-backup-") as tmp:
        dest = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(str(path), timeout=5.0)
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        return dest.read_bytes()


def _read_backup_bytes(path: Path) -> bytes:
    """备份读取入口：SQLite 用 backup API 取一致快照，普通文件只读一次。

    manifest 的 sha256/size 与写入 tar 的内容来自同一份 bytes，运行中写入不会
    导致 manifest 与归档内容不一致；SQLite 的 -wal/-shm 内容由 backup API 合并。
    """
    if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        return path.read_bytes()
    with path.open("rb") as fh:
        header = fh.read(len(_SQLITE_HEADER))
    if header != _SQLITE_HEADER:
        return header + path.read_bytes()[len(_SQLITE_HEADER):]
    try:
        return _snapshot_sqlite_bytes(path)
    except sqlite3.Error as exc:
        raise ValueError(f"SQLite 数据库备份失败: {path.name} -> {exc}") from exc


def ensure_version_stamp(home: Path | str) -> Path:
    """写入/刷新数据目录版本戳，返回戳文件路径（原子替换，失败不破坏旧戳）。"""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    path = home / VERSION_FILE
    created = ""
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("created_at="):
                created = line.split("=", 1)[1].strip()
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    text = (
        f"markbot={__version__}\n"
        f"schema={SCHEMA_VERSION}\n"
        f"created_at={created or now}\n"
        f"updated_at={now}\n"
    )
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def read_version_stamp(home: Path | str) -> dict[str, str]:
    path = Path(home) / VERSION_FILE
    stamp: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                stamp[key.strip()] = value.strip()
    return stamp


def _iter_backup_files(home: Path, include_secrets: bool) -> list[Path]:
    entries = list(BACKUP_ENTRIES) + (list(SECRET_ENTRIES) if include_secrets else [])
    files: list[Path] = []
    for entry in entries:
        target = home / entry
        if target.is_file() and not target.is_symlink():
            files.append(target)
        elif target.is_dir():
            for path in sorted(target.rglob("*")):
                if path.is_symlink() or not path.is_file():
                    continue
                rel_parts = path.relative_to(home).parts
                if any(part in _SKIP_DIRS for part in rel_parts):
                    continue
                if path.name.endswith(_SKIP_SUFFIXES):
                    continue
                files.append(path)
    return sorted(set(files))


def create_backup(
    home: Path | str, out: Path | str, *, include_secrets: bool = False
) -> dict:
    home = Path(home)
    out = Path(out)
    if not home.is_dir():
        raise FileNotFoundError(f"home 不存在: {home}")
    ensure_version_stamp(home)
    files = _iter_backup_files(home, include_secrets)
    manifest = {
        "markbot": __version__,
        "schema": SCHEMA_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "include_secrets": include_secrets,
        "files": {},
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.tmp")
    try:
        with tarfile.open(tmp, "w:gz") as tar:
            for path in files:
                rel = path.relative_to(home).as_posix()
                data = _read_backup_bytes(path)
                manifest["files"][rel] = {
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                }
                try:
                    stat = path.stat()
                    mtime = int(stat.st_mtime)
                    mode = stat.st_mode & 0o777
                except OSError:
                    mtime = int(time.time())
                    mode = 0o600 if rel in SECRET_ENTRIES else 0o644
                info = tarfile.TarInfo(rel)
                info.size = len(data)
                info.mtime = mtime
                info.mode = mode
                tar.addfile(info, io.BytesIO(data))
            payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            info = tarfile.TarInfo(MANIFEST_NAME)
            info.size = len(payload)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(payload))
        os.replace(tmp, out)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if include_secrets and os.name == "posix":
        out.chmod(0o600)
    return manifest


def _safe_member(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not Path(name).is_absolute() and ".." not in parts


def restore_backup(
    archive: Path | str, home: Path | str, *, force: bool = False
) -> dict:
    """校验 manifest 后恢复到 home；返回 manifest。"""
    archive = Path(archive)
    home = Path(home)
    if not archive.is_file():
        raise FileNotFoundError(f"备份文件不存在: {archive}")
    existing = (
        [p for p in home.iterdir() if p.name != ".serve.lock"] if home.is_dir() else []
    )
    if existing and not force:
        raise FileExistsError(
            f"目标 home 非空: {home}；确认覆盖请加 --force（建议先 markbot backup）"
        )
    with tarfile.open(archive, "r:gz") as tar:
        members = {m.name: m for m in tar.getmembers() if m.isfile()}
        manifest_member = members.get(MANIFEST_NAME)
        if manifest_member is None:
            raise ValueError(f"备份缺少 {MANIFEST_NAME}，不是 markbot backup 产物")
        handle = tar.extractfile(manifest_member)
        if handle is None:
            raise ValueError("备份 manifest 不可读")
        manifest = json.loads(handle.read().decode("utf-8"))
        expected: dict = manifest.get("files") or {}
        # 先全量校验再写任何文件：哈希不对说明备份损坏/被篡改，整包拒绝
        contents: dict[str, bytes] = {}
        for rel, meta in expected.items():
            if not _safe_member(rel):
                raise ValueError(f"备份含不安全路径: {rel}")
            member = members.get(rel)
            if member is None:
                raise ValueError(f"备份缺少 manifest 中的文件: {rel}")
            stream = tar.extractfile(member)
            data = stream.read() if stream else b""
            if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
                raise ValueError(f"备份文件校验失败（sha256 不一致）: {rel}")
            contents[rel] = data
        extra = set(members) - set(expected) - {MANIFEST_NAME}
        if extra:
            raise ValueError(f"备份含 manifest 之外的文件，已拒绝: {sorted(extra)[:5]}")
    home.mkdir(parents=True, exist_ok=True)
    for rel, data in contents.items():
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if rel in SECRET_ENTRIES and os.name == "posix":
            target.chmod(0o600)
    ensure_version_stamp(home)
    return manifest


# ---------------------------------------------------------------------- CLI
def backup_command(argv: list[str]) -> int:
    ui = CliUI()
    include_secrets = "--include-secrets" in argv
    rest = [a for a in argv if a != "--include-secrets"]
    home = markbot_home()
    out: Path | None = None
    index = 0
    while index < len(rest):
        if rest[index] == "--out" and index + 1 < len(rest):
            out = Path(rest[index + 1]).expanduser()
            index += 2
        elif rest[index] == "--home" and index + 1 < len(rest):
            home = Path(rest[index + 1]).expanduser()
            index += 2
        else:
            ui.line(f"未知参数: {rest[index]}", tone="error", err=True)
            ui.line(
                "用法: markbot backup [--out FILE] [--home DIR] [--include-secrets]",
                err=True,
            )
            return 2
    if out is None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = Path.cwd() / f"markbot-backup-{stamp}.tar.gz"
    try:
        manifest = create_backup(home, out, include_secrets=include_secrets)
    except (OSError, ValueError) as exc:
        ui.error(f"备份失败: {exc}")
        return 1
    ui.ok(f"已备份 {len(manifest['files'])} 个文件 -> {out}")
    if include_secrets:
        ui.line(
            "警告: 备份含 secrets.toml/auth.token，请按密钥文件保管（已设 0600）",
            tone="warn",
        )
    else:
        ui.line("未包含 secrets.toml/auth.token（需要时加 --include-secrets）", tone="muted")
    return 0


def restore_command(argv: list[str]) -> int:
    ui = CliUI()
    force = "--force" in argv
    rest = [a for a in argv if a != "--force"]
    home = markbot_home()
    archive: Path | None = None
    index = 0
    while index < len(rest):
        if rest[index] == "--home" and index + 1 < len(rest):
            home = Path(rest[index + 1]).expanduser()
            index += 2
        elif archive is None:
            archive = Path(rest[index]).expanduser()
            index += 1
        else:
            ui.line(f"未知参数: {rest[index]}", tone="error", err=True)
            return 2
    if archive is None:
        ui.line("用法: markbot restore <备份文件> [--home DIR] [--force]", err=True)
        return 2
    if not force:
        from markbot.server.lock import serve_lock_held

        if serve_lock_held(home):
            ui.error(
                f"{home} 正被 markbot serve 使用，先停止服务再恢复"
                "（或 --force 强行恢复，风险自担）"
            )
            return 1
    try:
        manifest = restore_backup(archive, home, force=force)
    except (OSError, ValueError) as exc:
        ui.error(f"恢复失败: {exc}")
        return 1
    ui.ok(
        f"已恢复 {len(manifest.get('files') or {})} 个文件 -> {home}"
        f"（备份版本 markbot={manifest.get('markbot')} schema={manifest.get('schema')}）"
    )
    if not manifest.get("include_secrets"):
        ui.line(
            "提示: 备份未含密钥，恢复后需重新配置 secrets.toml 或用环境变量注入",
            tone="muted",
        )
    return 0


__all__ = [
    "BACKUP_ENTRIES",
    "MANIFEST_NAME",
    "backup_command",
    "create_backup",
    "ensure_version_stamp",
    "read_version_stamp",
    "restore_backup",
    "restore_command",
]
