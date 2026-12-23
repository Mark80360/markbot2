"""E 线可靠性与工程地基：验证闭环、ClawHub 链、trust diff、ops。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ 验证闭环
def test_mark_verified_failure_does_not_set_verified_at():
    from markbot.extensions import _tracking as tracking

    session = SimpleNamespace()
    tracking.mark_verified(session, ok=False, kind="tests", summary="1 failed")
    assert not getattr(session, "verified_at", None)
    assert session.verification_failed_at > 0
    assert session.verifications[-1]["ok"] is False

    session.code_changed_at = session.verification_failed_at - 10
    assert tracking.needs_verification(session)
    tracking.mark_verified(session, ok=True, kind="tests")
    assert session.verified_at >= session.code_changed_at
    assert not tracking.needs_verification(session)


@pytest.mark.parametrize(
    "command,expected",
    [
        ("pytest -q", True),
        ("python -m pytest tests/test_x.py", True),
        ("ruff check src", True),
        ("npm test", True),
        ("npm run build", True),
        ("pnpm lint", True),
        ("go test ./...", True),
        ("cargo test", True),
        ("make check", True),
        ("uv run pytest -q", True),
        ("cd sub && pytest -q", True),
        ("pytest -q && echo ok", True),
        # 假验证：程序名不是验证工具
        ("echo pytest", False),
        ("grep -r pytest .", False),
        ("cat pytest.ini", False),
        ("echo npm test", False),
        ("ls tests", False),
        # 退出码被掩盖
        ("pytest || true", False),
        ("pytest; echo done", False),
        ("pytest | tee log.txt", False),
        # 只看版本/收集不算验证
        ("ruff --version", False),
        ("pytest --collect-only", False),
        ("ruff", False),
    ],
)
def test_is_verification_command(command, expected):
    from markbot.extensions.shell import is_verification_command

    assert is_verification_command(command) is expected


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture()
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


def test_git_diff_records_shell_changes(git_repo):
    from markbot.extensions import _tracking as tracking

    session = SimpleNamespace()
    before = tracking.git_status_snapshot(git_repo)
    (git_repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    (git_repo / "b.py").write_text("y = 3\n", encoding="utf-8")
    changed = tracking.record_git_diff(
        session, before, tracking.git_status_snapshot(git_repo)
    )
    assert {Path(p).name for p in changed} == {"a.py", "b.py"}
    assert session.code_changed_at > 0
    assert tracking.needs_verification(session)
    # 已脏文件再次被改（状态码不变）也要补记
    before = tracking.git_status_snapshot(git_repo)
    (git_repo / "a.py").write_text("x = 4\n", encoding="utf-8")
    changed = tracking.record_git_diff(
        session, before, tracking.git_status_snapshot(git_repo)
    )
    assert [Path(p).name for p in changed] == ["a.py"]
    # 无变化不补记
    before = tracking.git_status_snapshot(git_repo)
    assert tracking.record_git_diff(
        session, before, tracking.git_status_snapshot(git_repo)
    ) == []


def test_has_test_config(tmp_path):
    from markbot.extensions import _tracking as tracking
    from markbot.kernel.loop import _has_test_config

    assert not tracking.has_test_config(tmp_path)
    assert not _has_test_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    assert tracking.has_test_config(tmp_path)
    assert _has_test_config(tmp_path)

    node = tmp_path / "node"
    node.mkdir()
    (node / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
    assert tracking.has_test_config(node)


def test_shell_tool_records_changes_and_only_real_verification(git_repo):
    """run_command 改文件补记 file_changes；echo pytest 不算验证。"""
    from markbot.extensions import shell as shell_ext

    tools = {}

    class FakeAPI:
        def __init__(self):
            self.config = {}

        def register_tool(self, tool):
            tools[tool.name] = tool

    shell_ext.setup(FakeAPI())
    handler = tools["run_command"].handler
    session = SimpleNamespace()

    class FakeEnv:
        root = git_repo

        async def exec(self, command, timeout_s=120):
            if "sed" in command:
                (git_repo / "a.py").write_text("x = 99\n", encoding="utf-8")
            return SimpleNamespace(
                returncode=0, ok=True, timed_out=False,
                combined=lambda: "done",
            )

        async def exec_argv(self, argv, *, cwd=None, timeout_s=10.0):
            proc = subprocess.run(
                argv, cwd=cwd, capture_output=True, timeout=timeout_s,
                encoding="utf-8",
            )
            return SimpleNamespace(
                returncode=proc.returncode, ok=proc.returncode == 0,
                stdout=proc.stdout, stderr=proc.stderr, timed_out=False,
            )

    ctx = SimpleNamespace(session=session, env=FakeEnv(), policy=None)
    result = asyncio.run(handler(ctx, shell_ext.RunIn(command="sed -i s/1/99/ a.py")))
    assert result.details["file_changes"]
    assert session.code_changed_at > 0

    asyncio.run(handler(ctx, shell_ext.RunIn(command="echo pytest")))
    assert not getattr(session, "verified_at", None), "echo pytest 不能算验证通过"

    asyncio.run(handler(ctx, shell_ext.RunIn(command="pytest -q")))
    assert session.verified_at >= session.code_changed_at


# ------------------------------------------------------------------ ClawHub / trust
def test_clawhub_skill_uses_staging_then_import():
    text = (REPO / "capabilities" / "clawhub" / "SKILL.md").read_text(encoding="utf-8")
    assert ".clawhub-staging" in text
    assert "markbot skills import" in text
    assert "--source clawhub" in text
    assert "--workdir ~/.markbot/workspace\n" not in text
    assert "workspace/skills" not in text.replace("`workspace/skills/`, which is deliberately not loaded", "")


def test_registry_refuses_workspace_skill_root(tmp_path):
    from markbot.api.ui import NullUI
    from markbot.kernel.registry import StagedExtensionAPI
    from markbot.kernel.runtime_view import SourceSet

    source = SourceSet(name="test", origin="test")
    api = StagedExtensionAPI("test:x", source=source, ui=NullUI())
    api.register_skill_root(tmp_path / "workspace" / "skills")
    api.register_skill_root(tmp_path / "workspace")
    api.register_skill_root(tmp_path / "learned" / "skills")
    api.commit()
    roots = [str(r) for r in source.skill_roots]
    assert roots == [str(tmp_path / "learned" / "skills")]
    assert any("workspace" in w for w in source.warnings)


def test_trust_diff_lists_changed_files(tmp_path):
    from markbot.kernel.trust import TrustStore

    home = tmp_path / "home"
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("y = 2\n", encoding="utf-8")
    trust = TrustStore(home, tmp_path)
    trust.approve("demo", pkg)
    assert trust.diff("demo", pkg)["trusted"] is True

    (pkg / "a.py").write_text("x = 2\n", encoding="utf-8")
    (pkg / "b.py").unlink()
    (pkg / "c.py").write_text("z = 3\n", encoding="utf-8")
    result = trust.diff("demo", pkg)
    assert result["trusted"] is False
    assert result["changed"] == ["a.py"]
    assert result["removed"] == ["b.py"]
    assert result["added"] == ["c.py"]
    assert trust.diff("unknown", pkg)["approved_hash"] == ""


def test_skills_import_records_provenance(tmp_path, monkeypatch):
    from markbot.cli.main import cmd_skills_import

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MARKBOT_HOME", str(home))
    skill = tmp_path / "staging" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo\n---\n\nDo things.\n",
        encoding="utf-8",
    )
    code = cmd_skills_import(
        [str(skill), "--source", "clawhub", "--slug", "demo-skill", "--version", "1.2.3"]
    )
    assert code == 0
    dest = home / "learned" / "skills" / "demo-skill"
    record = json.loads((dest / ".markbot-provenance.json").read_text(encoding="utf-8"))
    assert record["source"] == "clawhub"
    assert record["slug"] == "demo-skill"
    assert record["version"] == "1.2.3"
    assert record["hash"].startswith("sha256:")
    assert record["files"] == ["SKILL.md"]


# ------------------------------------------------------------------ 工程地基
def test_metrics_requires_auth_health_public():
    from markbot.server.http import _GET_ROUTES, _POST_ROUTES

    public = [r.pattern for r in (*_GET_ROUTES, *_POST_ROUTES) if not r.auth]
    assert public == [("health",)]


def test_serve_lock_second_instance_rejected(tmp_path):
    from markbot.server.lock import ServeLock, ServeLockError, serve_lock_held

    first = ServeLock(tmp_path).acquire()
    try:
        assert serve_lock_held(tmp_path) is True
        with pytest.raises(ServeLockError, match="另一个 markbot serve"):
            ServeLock(tmp_path).acquire()
    finally:
        first.release()
    assert serve_lock_held(tmp_path) is False
    ServeLock(tmp_path).acquire().release()


def test_backup_restore_roundtrip_and_tamper_rejected(tmp_path):
    from markbot.cli.ops import (
        create_backup,
        ensure_version_stamp,
        read_version_stamp,
        restore_backup,
    )

    home = tmp_path / "home"
    (home / "learned" / "skills" / "demo").mkdir(parents=True)
    (home / "config.toml").write_text("[agent]\nmodel = 'x'\n", encoding="utf-8")
    (home / "secrets.toml").write_text("[agent]\napi_key = 'secret'\n", encoding="utf-8")
    (home / "learned" / "skills" / "demo" / "SKILL.md").write_text("hi\n", encoding="utf-8")
    ensure_version_stamp(home)
    stamp = read_version_stamp(home)
    assert stamp["markbot"] and stamp["schema"]

    archive = tmp_path / "backup.tar.gz"
    manifest = create_backup(home, archive)
    assert "config.toml" in manifest["files"]
    assert "secrets.toml" not in manifest["files"], "默认备份不含密钥"
    with tarfile.open(archive) as tar:
        assert "secrets.toml" not in tar.getnames()

    restored = tmp_path / "restored"
    restore_backup(archive, restored)
    assert (restored / "config.toml").read_text(encoding="utf-8").startswith("[agent]")
    assert (restored / "learned" / "skills" / "demo" / "SKILL.md").exists()
    assert read_version_stamp(restored)["markbot"] == stamp["markbot"]

    # 非空目标默认拒绝
    with pytest.raises(FileExistsError):
        restore_backup(archive, restored)

    # 篡改备份内容 -> manifest 校验整包拒绝
    tampered = tmp_path / "tampered.tar.gz"
    with tarfile.open(archive) as src, tarfile.open(tampered, "w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read() if member.isfile() else None
            if member.name == "config.toml":
                data = b"[agent]\nmodel = 'evil'\n"
                member.size = len(data)
            import io

            dst.addfile(member, io.BytesIO(data) if data is not None else None)
    with pytest.raises(ValueError, match="校验失败"):
        restore_backup(tampered, tmp_path / "restored2")


def test_log_context_fields():
    import logging

    from markbot.cron.logctx import LogContextFilter, bind_log_context

    record = logging.LogRecord("x", logging.INFO, __file__, 1, "msg", (), None)
    with bind_log_context(session_id="sess-1", turn_id="turn-9"):
        assert LogContextFilter().filter(record) is True
    assert record.turn_id == "turn-9"
    assert record.session_id == "sess-1"


def test_docs_restored_and_gitignore():
    arch = (REPO / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "markbot/_bundled" in arch and "_channel_script" in arch
    assert "通知门控" in arch and "Commitments" in arch
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "docs/" not in gitignore


def test_pythonpath_sanity():
    assert sys.version_info >= (3, 12)
