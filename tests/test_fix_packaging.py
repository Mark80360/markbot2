"""打包 / CI / 文档修复的静态校验（修复 25）。

只做静态断言，不真正构建：构建与空目录安装验证在 CI 的 package job 里跑，
本地可用 `python -m build` 复现。运行时资源定位（_bundled 回退）不在本文件
覆盖范围，见 docs/ARCHITECTURE.md「打包」。
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))


def _workflow() -> dict:
    path = REPO / ".github" / "workflows" / "ci.yml"
    if not path.is_file():
        pytest.skip("工作区里没有 .github/workflows/ci.yml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["on"] = data.pop(True, data.get("on"))
    return data


# ================================================================== 打包配置


def test_build_backend_supports_force_include():
    # setuptools 没有 force-include，package-data 的 ../../ 会被静默丢弃，
    # 运行时资源进不了 wheel；必须用支持 force-include 的后端。
    build = PYPROJECT["build-system"]
    assert build["build-backend"] == "hatchling.build"
    assert any(req.startswith("hatchling") for req in build["requires"])


def test_wheel_bundles_runtime_resources():
    wheel = PYPROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["src/markbot"]
    assert wheel["force-include"] == {
        "channels": "markbot/_bundled/channels",
        "capabilities": "markbot/_bundled/capabilities",
        "evals": "markbot/_bundled/evals",
    }
    # force-include 的源目录与关键文件必须真实存在，否则构建静默缺资源
    for rel in (
        "channels/feishu/channel.py",
        "channels/weixin/channel.py",
        "capabilities/office/markbot.toml",
        "evals/baselines.json",
        "evals/cases",
    ):
        assert (REPO / rel).exists(), rel


def test_sdist_carries_resource_dirs():
    # 从 sdist 构建 wheel 时 force-include 的源目录必须在 sdist 里
    sdist = PYPROJECT["tool"]["hatch"]["build"]["targets"]["sdist"]["force-include"]
    for name in ("channels", "capabilities", "evals", "docs", "scripts", "tests"):
        assert sdist[name] == name


def test_all_dependencies_have_upper_bounds():
    reqs = list(PYPROJECT["build-system"]["requires"])
    reqs += PYPROJECT["project"]["dependencies"]
    for extra, deps in PYPROJECT["project"]["optional-dependencies"].items():
        if extra == "all":
            continue  # 自引用 extra，版本由各子 extra 约束
        reqs += deps
    unbounded = [r for r in reqs if "<" not in r]
    assert unbounded == [], f"依赖缺少上限: {unbounded}"


def test_all_extra_covers_runtime_extras():
    extras = PYPROJECT["project"]["optional-dependencies"]
    assert "all" in extras
    joined = ",".join(extras["all"])
    for name in extras:
        if name in ("all", "dev"):
            continue
        assert name in joined, f"all extra 未包含 {name}"


# ================================================================== CI


def test_ci_keeps_original_test_matrix():
    ci = _workflow()
    assert set(ci["jobs"]["test"]["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "windows-latest",
    }
    # lint 棘轮阻断回退：不再 continue-on-error
    assert not ci["jobs"]["lint-strict"].get("continue-on-error")


def test_ci_compat_covers_py313_and_macos():
    ci = _workflow()
    include = ci["jobs"]["test-compat"]["strategy"]["matrix"]["include"]
    combos = {(entry["os"], str(entry["python"])) for entry in include}
    assert ("ubuntu-latest", "3.13") in combos
    assert any(os.startswith("macos") for os, _ in combos)


def test_ci_package_job_builds_and_installs_into_empty_dir():
    ci = _workflow()
    job = ci["jobs"]["package"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m build" in script
    assert "markbot/_bundled/channels/feishu/channel.py" in script
    assert "pkg-venv" in script and "empty" in script
    assert "selftest" in script


def test_ci_extras_matrix_covers_every_extra():
    ci = _workflow()
    matrix = set(ci["jobs"]["extras"]["strategy"]["matrix"]["extra"])
    declared = set(PYPROJECT["project"]["optional-dependencies"]) - {"dev"}
    assert declared <= matrix


def test_ci_lint_strict_does_not_mask_missing_tools():
    raw = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "command -v pyright || true" not in raw


# ================================================================== lint_strict


def test_lint_strict_fails_when_tools_missing(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("没有 bash")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(REPO / "scripts" / "lint_strict.sh", scripts / "lint_strict.sh")
    # tmp_path 下没有 .venv/bin/ruff 与 pyright，脚本必须 fail 而不是报 0 处
    proc = subprocess.run(
        ["bash", str(scripts / "lint_strict.sh")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "ruff" in proc.stderr and "pyright" in proc.stderr


# ================================================================== 文档与 README 同步


def test_docs_exist_with_real_content():
    arch = (REPO / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "markbot/_bundled" in arch and "_channel_script" in arch
    decisions = (REPO / "docs" / "decisions" / "README.md").read_text(encoding="utf-8")
    assert "0016" in decisions and "0018" in decisions
    runbook = (REPO / "docs" / "runbook-7day-trial.md").read_text(encoding="utf-8")
    assert "gateway status" in runbook and "allow_from" in runbook


def test_readme_synced_behavior_changes():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    # 默认 standard，不再宣称 init 默认 unrestricted
    assert "默认 `standard` 档位" in readme
    assert "默认 `unrestricted` 档位" not in readme
    # trust_repo_from_git 默认关
    assert "trust_repo_from_git = false" in readme
    # allow_from 空 = 拒绝所有发送者
    assert "留空不限制" not in readme
    assert "留空拒绝所有发送者" in readme
    # 打包安装方式
    assert "markbot/_bundled/" in readme
    assert "python -m build" in readme
