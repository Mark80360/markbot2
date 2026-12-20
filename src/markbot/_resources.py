"""随包分发的运行时资源定位（channels / capabilities / evals）。

源码仓库里资源在仓库根目录；wheel 安装后在 ``markbot/_bundled/`` 下
（pyproject 的 hatchling force-include）。所有定位都走这里，避免各处
用 ``parents[N]`` 猜布局——那正是安装版找不到渠道脚本的原因。
"""

from __future__ import annotations

from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parent
# 源码布局: <repo>/src/markbot/_resources.py -> <repo>
_REPO_ROOT = _PACKAGE_DIR.parents[1]


def bundled_path(*parts: str) -> Path:
    """返回资源路径：仓库布局优先，其次包内 ``_bundled``；都不存在时返回仓库路径。"""
    repo_candidate = _REPO_ROOT.joinpath(*parts)
    if repo_candidate.exists():
        return repo_candidate
    bundled_candidate = _PACKAGE_DIR.joinpath("_bundled", *parts)
    if bundled_candidate.exists():
        return bundled_candidate
    return repo_candidate


def is_bundled_path(path: Path) -> bool:
    """path 是否为随包分发的资源目录（仓库内置或 wheel 的 _bundled）。"""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for root in (_REPO_ROOT, _PACKAGE_DIR / "_bundled"):
        for name in ("channels", "capabilities", "evals"):
            candidate = root / name
            if candidate.exists() and resolved == candidate.resolve():
                return True
    return False


__all__ = ["bundled_path", "is_bundled_path"]
