"""P2-8 backup/SQLite snapshot/version stamp and secrets migration rollback."""

from __future__ import annotations

import hashlib
import sqlite3
import tarfile
from pathlib import Path

import pytest

from markbot.cli import ops, secrets_cmd


def test_backup_sqlite_snapshot_includes_wal_data(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db_path = home / "notify.db"
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE entries (value TEXT)")
        writer.commit()
        writer.execute("INSERT INTO entries VALUES ('committed-in-wal')")
        writer.commit()
        assert (home / "notify.db-wal").exists()

        archive = tmp_path / "backup.tar.gz"
        manifest = ops.create_backup(home, archive)
        assert "notify.db" in manifest["files"]
        assert not any(name.endswith(("-wal", "-shm")) for name in manifest["files"])

        restored = tmp_path / "restored"
        ops.restore_backup(archive, restored)
        reader = sqlite3.connect(restored / "notify.db")
        try:
            rows = reader.execute("SELECT value FROM entries").fetchall()
        finally:
            reader.close()
        assert rows == [("committed-in-wal",)]
    finally:
        writer.close()


def test_backup_hashes_exact_bytes_written_to_tar(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "learned").mkdir(parents=True)
    path = home / "learned" / "data.md"
    path.write_text("original-content", encoding="utf-8")

    original = ops._read_backup_bytes

    def mutate_after_read(target):
        data = original(target)
        if Path(target) == path:
            path.write_text("changed-after-read", encoding="utf-8")
        return data

    monkeypatch.setattr(ops, "_read_backup_bytes", mutate_after_read)
    archive = tmp_path / "backup.tar.gz"
    manifest = ops.create_backup(home, archive)
    rel = "learned/data.md"
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.getmember(rel)
        stream = tar.extractfile(member)
        assert stream is not None
        data = stream.read()
    assert data == b"original-content"
    assert manifest["files"][rel]["sha256"] == hashlib.sha256(data).hexdigest()
    assert manifest["files"][rel]["size"] == len(data)

    restored = tmp_path / "restored"
    ops.restore_backup(archive, restored)
    assert (restored / rel).read_text(encoding="utf-8") == "original-content"


def test_ensure_version_stamp_atomic_failure_keeps_old(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ops.ensure_version_stamp(home)
    path = home / ops.VERSION_FILE
    before = path.read_text(encoding="utf-8")

    def fail_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(ops.os, "replace", fail_replace)
    with pytest.raises(OSError):
        ops.ensure_version_stamp(home)
    assert path.read_text(encoding="utf-8") == before
    assert not list(home.glob(".VERSION.*"))


def test_secrets_migrate_rolls_back_when_config_write_fails(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('[agent]\nmodel = "m"\napi_key = "sk-abc-123456"\n', encoding="utf-8")
    secrets = home / "secrets.toml"
    secrets.write_text('[secrets]\nOLD = "old-value"\n', encoding="utf-8")
    before_config = config.read_bytes()
    before_secrets = secrets.read_bytes()

    original = secrets_cmd._atomic_write_bytes

    def fail_config(target, data, mode=0o600):
        if Path(target) == config:
            raise OSError("disk full")
        return original(target, data, mode)

    monkeypatch.setattr(secrets_cmd, "_atomic_write_bytes", fail_config)
    messages: list[str] = []
    assert secrets_cmd.migrate(home, emit=messages.append) == 1
    assert config.read_bytes() == before_config
    assert secrets.read_bytes() == before_secrets
    assert any("回滚" in item or "恢复" in item for item in messages)


def test_secrets_migrate_rolls_back_new_secrets_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.toml"
    config.write_text('[agent]\napi_key = "sk-abc-123456"\n', encoding="utf-8")
    original_config = config.read_bytes()
    original = secrets_cmd._atomic_write_bytes

    def fail_config(target, data, mode=0o600):
        if Path(target) == config:
            raise OSError("disk full")
        return original(target, data, mode)

    monkeypatch.setattr(secrets_cmd, "_atomic_write_bytes", fail_config)
    assert secrets_cmd.migrate(home, emit=lambda *_: None) == 1
    assert not (home / "secrets.toml").exists()
    assert config.read_bytes() == original_config
