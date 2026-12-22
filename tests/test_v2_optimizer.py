"""v2 D 线优化器：margin/k 抗噪声、gate 复用 Score、失败明细喂 proposer、副本保留上限。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from markbot.optimizer.evals import Check, EvalCase, EvalSuite, Score, median_score
from markbot.optimizer.gate import evaluate
from markbot.optimizer.run import OptimizerSettings, optimize, prune_optimizer_copies
from markbot.optimizer.snapshots import read_tree, write_tree
from markbot.schema.models import SessionMeta


def _dirs(tmp_path):
    current, candidate = tmp_path / "current", tmp_path / "candidate"
    write_tree(current, {"strategy/system_prompt.md": "old\n"})
    write_tree(candidate, {"strategy/system_prompt.md": "new\n"})
    return candidate, current


def _scored(base: Score, cand: Score, calls: list[str] | None = None):
    async def run(directory: Path) -> Score:
        if calls is not None:
            calls.append(directory.name)
        return base if directory.name == "current" else cand

    return run


# ------------------------------------------------------------------ margin / k
def test_gate_one_check_lead_does_not_promote(tmp_path):
    candidate, current = _dirs(tmp_path)
    # 23-check 回归集上 1 个 check = 4.3pp，采样噪声量级
    result = asyncio.run(evaluate(candidate, current, _scored(Score(20, 23), Score(21, 23))))
    assert not result.passed
    assert any("margin_checks=2" in reason for reason in result.reasons), result.reasons
    # 领先 2 个 check 才过 margin（其余门禁条件满足时）
    ok = asyncio.run(evaluate(candidate, current, _scored(Score(20, 23), Score(22, 23))))
    assert ok.passed, ok.reasons
    # 显式 margin_checks=1 恢复旧口径（调用方自担噪声风险）
    legacy = asyncio.run(
        evaluate(candidate, current, _scored(Score(20, 23), Score(21, 23)), margin_checks=1)
    )
    assert legacy.passed, legacy.reasons


def test_gate_margin_ratio_from_config(tmp_path):
    candidate, current = _dirs(tmp_path)
    # 领先 2 check 满足 margin_checks 地板，但通过率提升 2/60=3.3% < margin=5%
    result = asyncio.run(
        evaluate(candidate, current, _scored(Score(50, 60), Score(52, 60)), margin_ratio=0.05)
    )
    assert not result.passed
    assert any("margin=5.0%" in reason for reason in result.reasons), result.reasons
    ok = asyncio.run(
        evaluate(candidate, current, _scored(Score(50, 60), Score(53, 60)), margin_ratio=0.05)
    )
    assert ok.passed, ok.reasons


def test_median_score_takes_middle_run():
    scores = [Score(1, 3), Score(3, 3), Score(2, 3)]
    assert median_score(scores).passed == 2
    assert median_score([]).total == 0


def test_score_repeated_k_samples_median():
    case = EvalCase(
        id="c",
        prompt="p",
        checks=(Check(type="contains", value="a"), Check(type="contains", value="b")),
    )
    texts = iter(["", "a b", "a"])  # 通过数 0, 2, 1 -> 中位 1
    calls = 0

    async def run_case(harness: Path, eval_case: EvalCase) -> str:
        nonlocal calls
        calls += 1
        return next(texts)

    score = asyncio.run(EvalSuite([case], run_case).score_repeated(Path("/tmp"), 3))
    assert calls == 3
    assert (score.passed, score.total) == (1, 2)
    # k=1 只跑一轮（默认路径不增加执行次数）
    calls = 0
    texts = iter(["a b"])
    asyncio.run(EvalSuite([case], run_case).score_repeated(Path("/tmp"), 1))
    assert calls == 1


# ------------------------------------------------------------------ gate 复用
def test_gate_reuses_precomputed_scores_without_rerunning(tmp_path):
    candidate, current = _dirs(tmp_path)
    calls: list[str] = []
    result = asyncio.run(
        evaluate(
            candidate,
            current,
            _scored(Score(0, 1), Score(0, 1), calls),  # 若被调用会给出错误结论
            base_score=Score(20, 23),
            cand_score=Score(22, 23),
        )
    )
    assert result.passed, result.reasons
    assert calls == []  # 回归集没有重跑
    assert result.scores["regression"] == "20/23 -> 22/23"
    with pytest.raises(ValueError, match="同时提供"):
        asyncio.run(evaluate(candidate, current, _scored(Score(1, 1), Score(1, 1)),
                               base_score=Score(1, 1)))


# ------------------------------------------------------------------ optimize 全流程
class _Provider:
    """记录 proposer 收到的 payload，并返回改进后的系统提示。"""

    def __init__(self):
        self.payloads: list[dict] = []

    async def complete(self, payload):
        self.payloads.append(payload)
        return SimpleNamespace(text="```markdown\n改进后的系统提示\n```")


def _prepare(tmp_path, n_cases: int = 14):
    home, project = tmp_path / "home", tmp_path / "project"
    learned = home / "learned"
    write_tree(learned, {"strategy/system_prompt.md": "base\n"})
    session = home / "sessions" / "sess_1"
    session.mkdir(parents=True)
    meta = SessionMeta(
        id="sess_1",
        started_at="2026-01-01T00:00:00+08:00",
        ended_at="2026-01-01T00:05:00+08:00",
        status="completed",
        domain="general",
        steps=2,
        tool_calls=1,
        request="整理文件",
    )
    (session / "meta.json").write_text(meta.model_dump_json(), encoding="utf-8")
    (session / "request.md").write_text("整理文件", encoding="utf-8")
    cases = project / "evals" / "cases"
    cases.mkdir(parents=True)
    for index in range(n_cases):
        (cases / f"case-{index:02d}.yaml").write_text(
            f"id: case-{index:02d}\nprompt: hi\nchecks:\n"
            f"  - type: contains\n    value: ok-{index}\n",
            encoding="utf-8",
        )
    return home, learned, cases


def _run_optimize(tmp_path, *, base_pass: int, cand_pass: int, settings=None):
    home, learned, cases = _prepare(tmp_path)
    provider = _Provider()
    executions = 0

    async def run_case(harness_dir: Path, case: EvalCase) -> str:
        nonlocal executions
        executions += 1
        index = int(case.id.split("-")[1])
        limit = base_pass if harness_dir.name == "base" else cand_pass
        return f"ok-{index}" if index < limit else "nope"

    report = asyncio.run(
        optimize(
            home=home,
            learned_dir=learned,
            evals_dir=cases,
            provider=provider,
            run_case=run_case,
            settings=settings or OptimizerSettings(min_eval_cases=10, approve_skills=True),
            emit=lambda *_: None,
        )
    )
    return report, provider, executions, home, learned


def test_optimize_margin_two_promotes_and_counts_42_executions(tmp_path):
    # 14 case：基线+inv+dom 各一轮 = 42 次用例执行；gate 复用 Score，
    # 不再重跑基线+候选（旧流程 5x14=70 次）。
    report, provider, executions, home, learned = _run_optimize(
        tmp_path, base_pass=10, cand_pass=12
    )
    assert report.promoted, report.reasons
    assert executions == 42
    assert report.eval_case_executions == 42
    assert report.base_score == "10/14" and report.candidate_score == "12/14"


def test_optimize_one_check_lead_does_not_promote(tmp_path):
    report, provider, executions, home, learned = _run_optimize(
        tmp_path, base_pass=10, cand_pass=11
    )
    assert not report.promoted
    assert any("margin_checks=2" in reason for reason in report.reasons), report.reasons
    assert executions == 42  # 判定在已得分数上完成，没有为确认再重跑
    assert read_tree(learned)["strategy/system_prompt.md"] == "base\n"


def test_proposer_receives_per_case_failure_details(tmp_path):
    report, provider, executions, home, learned = _run_optimize(
        tmp_path, base_pass=10, cand_pass=12
    )
    assert provider.payloads, "proposer 应被调用"
    prompt = provider.payloads[0]["messages"][0]["content"]
    # 基线失败的 case 名 + 原因进了候选生成上下文
    for failed in ("case-10", "case-11", "case-12", "case-13"):
        assert failed in prompt
    assert "contains" in prompt
    assert "失败明细" in prompt
    # 答案键不进 proposer 上下文（防硬编码刷分）
    assert "ok-10" not in prompt
    # 报告与落盘文件带同一份失败明细，下一轮可复用
    assert any("case-10" in line for line in report.eval_failures)
    saved = json.loads(
        (home / "optimizer" / "last_eval_failures.json").read_text(encoding="utf-8")
    )
    assert "case-10" in saved["failures"]


def test_optimize_k_repeats_median_and_counts(tmp_path):
    # k=3：每个 harness 采样 3 次取中位，执行次数 3 harness x 3 次 x 14 case
    report, provider, executions, home, learned = _run_optimize(
        tmp_path,
        base_pass=10,
        cand_pass=12,
        settings=OptimizerSettings(min_eval_cases=10, approve_skills=True, k=3),
    )
    assert report.promoted, report.reasons
    assert executions == 126
    assert report.eval_case_executions == 126


# ------------------------------------------------------------------ 保留上限
def _copies(home: Path, kind: str, names: list[str], *, age_days: float = 0) -> None:
    for index, name in enumerate(names):
        directory = home / "optimizer" / kind / name
        directory.mkdir(parents=True)
        (directory / "strategy").mkdir()
        (directory / "strategy" / "system_prompt.md").write_text("x\n", encoding="utf-8")
        stamp = time.time() - age_days * 86400 + index  # index 越大越新
        os.utime(directory, (stamp, stamp))


def test_prune_copies_by_count_age_and_protect(tmp_path):
    home = tmp_path / "home"
    _copies(home, "runs", [f"run_{i}" for i in range(5)])
    _copies(home, "rejected", [f"run_{i}-inv" for i in range(4)])
    _copies(home, "pending", ["old-pending"], age_days=100)
    _copies(home, "pending", ["fresh-pending"])
    settings = OptimizerSettings(
        retention_max_runs=2,
        retention_max_rejected=2,
        retention_max_pending=10,
        retention_days=30,
        retention_pending_days=90,
    )
    removed = prune_optimizer_copies(home, settings, protect="run_0")
    # runs 保留最新 2 + 受保护的 run_0；rejected 保留最新 2 + 本轮 run_0-inv；
    # pending 超过 90 天的删掉、新鲜的保留
    assert sorted(p.name for p in (home / "optimizer" / "runs").iterdir()) == [
        "run_0", "run_3", "run_4",
    ]
    assert sorted(p.name for p in (home / "optimizer" / "rejected").iterdir()) == [
        "run_0-inv", "run_2-inv", "run_3-inv",
    ]
    assert [p.name for p in (home / "optimizer" / "pending").iterdir()] == ["fresh-pending"]
    assert len(removed) == 2 + 1 + 1


def test_prune_copies_zero_disables_and_skips_symlinks(tmp_path):
    home = tmp_path / "home"
    _copies(home, "runs", ["run_a", "run_b"], age_days=365)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    link = home / "optimizer" / "runs" / "run_link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("当前系统不允许创建符号链接（Windows 需要开发者模式或管理员权限）")
    settings = OptimizerSettings(retention_max_runs=0, retention_days=0)
    assert prune_optimizer_copies(home, settings) == []
    assert (home / "optimizer" / "runs" / "run_a").is_dir()
    # 启用上限时符号链接跳过不删、目标不受影响
    settings = OptimizerSettings(retention_max_runs=1, retention_days=0)
    prune_optimizer_copies(home, settings)
    assert link.is_symlink() and (target / "keep.txt").exists()


def test_settings_from_config_getattr_defaults_and_overrides():
    # A 线 config 未加新键时：全部默认值（margin=2、保留 20/30 天）
    bare = SimpleNamespace(enabled=True, k=1, min_eval_cases=10)
    settings = OptimizerSettings.from_config(bare)
    assert settings.margin_checks == 2
    assert settings.retention_max_runs == 20 and settings.retention_days == 30
    assert settings.min_eval_cases == 10
    # A 线加键后自动读到
    full = SimpleNamespace(margin_checks=3, margin=0.05, k=3,
                           retention_max_pending=5, retention_pending_days=7)
    settings = OptimizerSettings.from_config(full, approve_skills=True)
    assert settings.margin_checks == 3 and settings.margin == 0.05 and settings.k == 3
    assert settings.retention_max_pending == 5 and settings.retention_pending_days == 7
    assert settings.approve_skills is True
