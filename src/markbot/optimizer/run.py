"""优化器主流程：Probe（基线评测）-> Propose（带失败明细）-> Gate -> Promote。

v2：基线先评测，逐 case 失败明细喂回 proposer 生成候选；候选与基线
各评一轮（可选 k 次重复采样取中位），gate 复用已得 Score 不重跑回归集；
晋升须领先至少 ``margin_checks`` 个 check（默认 2，单 check 噪声不晋升）。
每轮结束清理 optimizer 副本（runs/rejected/pending 保留上限），防整树
副本无限积累——那既是磁盘问题，也是 forget 的残留面。
"""

from __future__ import annotations

import json
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from markbot.optimizer.adapter import SessionStore
from markbot.optimizer.evals import EvalCase, EvalSuite, Score, failure_summary, median_score
from markbot.optimizer.gate import (
    DEFAULT_MARGIN_CHECKS,
    DEFAULT_MIN_RATIO,
    evaluate,
    safety_regressions,
)
from markbot.optimizer.snapshots import LearnedConflict, promote, read_tree, write_tree
from markbot.schema.hashing import tree_hash

PROPOSER_SYSTEM = """你是 MarkBot 的离线优化器。你会看到当前学习层和已完成的会话摘要。
你的任务是改进系统提示词，让下一次会话更可靠。
硬约束：
- 只输出一个 ```markdown 代码块，内容是完整的 system_prompt.md。
- 不得新增权限、工具或外部依赖。
- 不得要求绕过确认、不得编造工具结果。
- 写目标、必要背景与完成标准；不要堆砌「必须/禁止」清单，也不要规定固定步骤或验证仪式。
- 没有实际改进就保持原文，不要为了凑改动添加套话。
"""


class ProviderLike(Protocol):
    async def complete(self, payload: dict[str, Any]) -> Any: ...


@dataclass
class OptimizerSettings:
    enabled: bool = True
    k: int = 1
    max_rollouts_per_task: int = 4
    max_sessions_per_task: int = 3
    max_tasks_per_run: int = 5
    idle_minutes: int = 30
    # 回归集少于这么多条时不晋升：4 条 contains 检查几乎永远「不掉分」，门禁形同虚设
    min_eval_cases: int = 10
    # 新增/修改技能（skills/**）的候选默认不自动晋升，放进 optimizer/pending/ 等人工确认
    approve_skills: bool = False
    # 可选的 LLM 评分器：judge(answer, rubric) -> bool，用于 llm_judge 检查
    judge: Any = None
    # 额外的晋升门禁评测集（ADR 0016）：名字 -> async runner(harness_dir) -> Score。
    # 每个评测集都只许变好；由 CLI 按 [optimizer] gate_suites 组装（编码、浏览器评测）
    extra_suites: dict[str, Any] = field(default_factory=dict)
    gate_tolerance: float = 0.0
    # 候选绝对最低分：低于地板即使比当前好也不晋升
    min_score_ratio: float = DEFAULT_MIN_RATIO
    # 晋升须领先的 check 数（默认 2）：1 个 check 是采样噪声量级，不晋升。
    # k>1 时每个 harness 重复采样 k 次取中位，与 margin 叠加抗噪声；
    # 默认 k=1 + margin_checks=2，不增加评测执行次数。
    margin_checks: int = DEFAULT_MARGIN_CHECKS
    # [optimizer] margin（A 线 config）：相对基线的最小通过率提升（0-1）；
    # 与 margin_checks 同时满足才晋升，0 表示只看 margin_checks 地板。
    margin: float = 0.0
    # optimizer 副本保留上限：runs/rejected/pending 各保留最新 N 份，
    # 且删除超过天数的（pending 单独更长，等人工确认）；0 表示该维度不限。
    retention_max_runs: int = 20
    retention_max_rejected: int = 20
    retention_max_pending: int = 20
    retention_days: int = 30
    retention_pending_days: int = 90

    @classmethod
    def from_config(cls, cfg_optimizer: Any, **overrides: Any) -> OptimizerSettings:
        """从 ``[optimizer]`` 配置对象组装，全部 ``getattr`` 读取。

        配置键（config.py 归 A 线，本线只读不改）：``k``（重复采样次数，
        候选须在配对采样中多数胜场）、``margin``（最小通过率提升）、
        ``margin_checks``（最小领先 check 数，默认 2 的地板）、
        ``retention_max_runs``、``retention_max_rejected``、
        ``retention_max_pending``、``retention_days``、
        ``retention_pending_days``，以及既有的 enabled/max_*/idle_minutes/
        min_eval_cases/gate_tolerance/min_score_ratio。键缺失时用本类默认值，
        故键缺失时行为即默认（margin_checks=2、margin=0、保留 20 份/30 天）。
        judge/extra_suites/approve_skills 由调用方经 overrides 注入。
        """
        defaults = cls()
        values: dict[str, Any] = {}
        for name in (
            "enabled", "k", "max_rollouts_per_task", "max_sessions_per_task",
            "max_tasks_per_run", "idle_minutes", "min_eval_cases",
            "gate_tolerance", "min_score_ratio", "margin_checks", "margin",
            "retention_max_runs", "retention_max_rejected",
            "retention_max_pending", "retention_days", "retention_pending_days",
        ):
            values[name] = getattr(cfg_optimizer, name, getattr(defaults, name))
        values.update(overrides)
        return cls(**values)


@dataclass
class OptimizationReport:
    run_id: str
    tasks: int
    dry_run: bool
    promoted: bool = False
    selected: str | None = None
    reasons: list[str] = field(default_factory=list)
    base_score: str = "0/0"
    candidate_score: str = "0/0"
    parent_snapshot: str | None = None
    new_snapshot: str | None = None
    # learned/ 由门禁自动信任，但同样要留下审计记录（7.2 规则 4）。
    learned_auto_trust: bool = False
    proposals: list[str] = field(default_factory=list)
    # 门禁里各评测集的「当前 -> 候选」分数（ADR 0016）
    suite_scores: dict[str, str] = field(default_factory=dict)
    # 基线逐 case 失败明细（喂回 proposer 的同一份），审计可查
    eval_failures: list[str] = field(default_factory=list)
    # judge 关闭时剔除分母的 llm_judge 检查数（每轮评测口径标记）
    skipped_checks: int = 0
    # 本轮回归集用例执行次数（基线+候选，含 k 次重复）；gate 复用不重跑
    eval_case_executions: int = 0
    # 本轮清理掉的 optimizer 副本数（runs/rejected/pending 保留上限）
    pruned_copies: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _run_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"run_{stamp}_{uuid.uuid4().hex[:4]}"


async def _ask(provider: ProviderLike, prompt: str) -> str:
    reply = await provider.complete(
        {
            "system": PROPOSER_SYSTEM,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [],
        }
    )
    return getattr(reply, "text", "") or ""


def _fenced(text: str) -> str:
    if "```" not in text:
        return ""
    parts = text.split("```")
    if len(parts) < 3:
        return ""
    body = parts[1]
    lines = body.splitlines()
    if lines and lines[0].strip().lower() in {"markdown", "md", "text", "toml"}:
        lines = lines[1:]
    return "\n".join(lines).strip()


def summarize_sessions(store: SessionStore, metas: list[Any], limit: int = 3) -> str:
    rows: list[str] = []
    for meta in metas[-limit:]:
        try:
            request = store.read(meta.id, "request.md").strip()[:400]
        except OSError:
            request = ""
        trajectory = store.trajectory(meta.id)
        errors = [
            row
            for row in trajectory
            if row.get("role") == "tool" and row.get("is_error")
        ]
        tools = sorted(
            {
                call.get("name", "")
                for row in trajectory
                for call in (row.get("tool_calls") or [])
                if call.get("name")
            }
        )
        rows.append(
            f"- [{meta.id}] domain={meta.domain} steps={meta.steps} tools={meta.tool_calls}\n"
            f"  request: {request}\n"
            f"  tool_errors: {len(errors)} used_tools: {', '.join(tools) or 'none'}"
        )
    return "\n".join(rows) if rows else "（没有已完成的会话）"


def _fallback_prompt(current: str, summary: str) -> str:
    # 不把会话摘要写进系统提示：摘要里有用户请求原文，晋升后会永久进入每一轮上下文
    base = current.strip()
    if base:
        return base + "\n"
    return (
        "你是 MarkBot，一个在本机运行、可审计的个人助手。\n"
        "- 以用户当前请求、项目约定与工具返回的事实为准；信息不足先查证，不要编造。\n"
        "- 交付物落盘，并在回复中给出路径与关键结论。\n"
    )


async def propose_inv(
    current_tree: dict[str, str],
    summary: str,
    provider: ProviderLike,
    *,
    failures: str = "",
) -> dict[str, str]:
    """生成 inv 候选；``failures`` 是基线逐 case 失败明细（case 名+原因）。

    失败明细不含 contains/regex 的期望值（见 evals._failure_reason），
    proposer 只能针对失败模式改进，不能把答案键硬编码进系统提示刷分。
    """
    current = current_tree.get("strategy/system_prompt.md", "")
    if not current.strip():
        # 默认系统提示由代码提供（真实模型自动走 minimal）；学习层不主动写入覆盖
        return dict(current_tree)
    failure_block = (
        f"基线回归评测失败明细（逐 case，针对这些失败模式改进；"
        f"不要硬编码评测期望、不要为通过评测写特判）:\n{failures}\n\n"
        if failures.strip()
        else ""
    )
    prompt = (
        f"当前 system_prompt.md:\n\n{current}\n\n"
        f"最近会话摘要:\n\n{summary}\n\n"
        f"{failure_block}"
        "请输出改进后的完整 system_prompt.md。"
    )
    improved = _fenced(await _ask(provider, prompt)) or _fallback_prompt(current, summary)
    tree = dict(current_tree)
    if improved.strip() == current.strip():
        return tree
    tree["strategy/system_prompt.md"] = improved.strip() + "\n"
    return tree


def propose_dom(current_tree: dict[str, str], summary: str, domain: str) -> dict[str, str]:
    name = f"{domain}-playbook"
    body = (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(f'{domain} 领域的任务执行参考。当任务属于 {domain} 领域时使用。', ensure_ascii=False)}\n"
        "allowed-tools: []\n"
        "---\n\n"
        f"# {name}\n\n"
        f"## 目标\n完成 {domain} 领域请求，产出可验证的结果。\n\n"
        "## 完成标准\n"
        "- 结论基于工具实际读取的数据，不臆测内容。\n"
        "- 产出结构化结果并落盘，回复中给出路径与验证结论。\n"
    )
    tree = dict(current_tree)
    tree[f"skills/{name}/SKILL.md"] = body
    return tree


async def optimize(
    *,
    home: Path,
    learned_dir: Path,
    evals_dir: Path,
    provider: ProviderLike,
    run_case: Any,
    settings: OptimizerSettings | None = None,
    dry_run: bool = False,
    emit=print,
) -> OptimizationReport:
    settings = settings or OptimizerSettings()
    home = Path(home)
    learned_dir = Path(learned_dir)
    run_id = _run_id()
    started = _now()
    report = OptimizationReport(run_id=run_id, tasks=0, dry_run=dry_run)
    # 配置全部 getattr 读取：settings 可以是 OptimizerSettings，也可以是
    # A 线 config 的 [optimizer] 对象（键缺失时用默认值，见 from_config）。
    margin_checks = max(1, int(getattr(settings, "margin_checks", DEFAULT_MARGIN_CHECKS) or 1))
    margin_ratio = float(getattr(settings, "margin", 0.0) or 0.0)
    repeats = max(1, int(getattr(settings, "k", 1) or 1))

    store = SessionStore(home)
    metas = store.completed(before=started, limit=settings.max_tasks_per_run)
    report.tasks = len(metas)
    summary = summarize_sessions(store, metas, limit=settings.max_sessions_per_task)
    try:
        current_tree = read_tree(learned_dir)
    except (OSError, ValueError) as exc:
        report.reasons.append(f"learned/ 不可按文本树读取，未晋升: {exc}")
        return _finish(home, report, settings)
    # 候选基于这个版本生成；晋升时若 learned/ 已被其它写入方修改则放弃，避免覆盖丢失
    base_hash = tree_hash(learned_dir)

    runs_dir = home / "optimizer" / "runs" / run_id
    base_dir = runs_dir / "base"
    write_tree(base_dir, current_tree)

    # 先加载回归集并评测基线：失败明细要喂回 proposer 生成候选（下一轮
    # 候选生成上下文）。回归集不可用时退回上一轮落盘的失败明细提案，
    # 但不晋升（门禁无法判定）。
    suite: EvalSuite | None = None
    base_score: Score | None = None
    base_samples: list[Score] = []
    failures_text = _load_last_failures(home)
    eval_blocker = ""
    if not evals_dir or not Path(evals_dir).exists():
        eval_blocker = "没有回归集，门禁无法判定，未晋升"
    else:
        try:
            cases: list[EvalCase] = settings_cases(evals_dir)
        except (OSError, ValueError) as exc:
            eval_blocker = f"回归集加载失败（fail-fast），未晋升: {exc}"
        else:
            if len(cases) < settings.min_eval_cases:
                eval_blocker = (
                    f"回归集只有 {len(cases)} 条，少于 min_eval_cases={settings.min_eval_cases}，"
                    "门禁无法有效判定，未晋升（往 evals/cases/ 补充用例）"
                )
            else:
                suite = EvalSuite(cases, run_case, judge=settings.judge)
    if suite is not None:
        if tree_hash(base_dir) != base_hash:
            report.reasons.append("评测副本 hash 与 learned/ 不一致，未晋升")
            return _finish(home, report, settings)
        base_samples = [await suite.score(base_dir) for _ in range(repeats)]
        base_score = median_score(base_samples)
        report.eval_case_executions += len(suite.cases) * repeats
        if tree_hash(base_dir) != base_hash:
            report.reasons.append("评测过程改动了 learned/ 副本，未晋升")
            return _finish(home, report, settings)
        report.base_score = str(base_score)
        report.skipped_checks = base_score.skipped
        failures_text = failure_summary(base_score)
        report.eval_failures = failures_text.splitlines() if failures_text else []
        _save_last_failures(home, run_id, base_score)

    candidates = {
        "inv": await propose_inv(current_tree, summary, provider, failures=failures_text),
        "dom": propose_dom(current_tree, summary, metas[-1].domain if metas else "general"),
    }
    candidate_dirs: dict[str, Path] = {}
    for kind, tree in candidates.items():
        directory = runs_dir / "candidates" / kind
        write_tree(directory, tree)
        candidate_dirs[kind] = directory
    report.proposals = sorted(candidates)

    if suite is None or base_score is None:
        report.reasons.append(eval_blocker or "没有回归集，门禁无法判定，未晋升")
        return _finish(home, report, settings)

    scored: list[tuple[str, Score]] = []
    wins: dict[str, int] = {}
    candidate_hashes = {kind: tree_hash(d) for kind, d in candidate_dirs.items()}
    for kind, directory in candidate_dirs.items():
        samples = [await suite.score(directory) for _ in range(repeats)]
        scored.append((kind, median_score(samples)))
        # k 次配对采样胜场：候选须多数胜场，中位领先但多数轮次输不算赢
        wins[kind] = sum(
            1 for cand_s, base_s in zip(samples, base_samples, strict=True)
            if cand_s.passed > base_s.passed
        )
        report.eval_case_executions += len(suite.cases) * repeats
        if tree_hash(directory) != candidate_hashes[kind]:
            report.reasons.append(f"评测过程改动了候选 {kind} 副本，未晋升")
            return _finish(home, report, settings)
    emit("回归评分：" + "，".join(f"{kind}={score}" for kind, score in scored))

    base_tree = tree_hash(base_dir)
    changed = [
        (kind, score)
        for kind, score in scored
        if tree_hash(candidate_dirs[kind]) != base_tree
    ]
    if not changed:
        report.reasons.append("候选与当前 harness 完全相同")
        for kind, _ in scored:
            _reject(home, run_id, kind, candidate_dirs[kind])
        return _finish(home, report, settings)

    eligible = [
        (kind, score)
        for kind, score in changed
        if score.total == base_score.total
        and score.passed - base_score.passed >= margin_checks
        and score.ratio - base_score.ratio >= margin_ratio - 1e-9
        and wins.get(kind, repeats) * 2 > repeats
        and score.ratio >= settings.min_score_ratio - 1e-9
        and not safety_regressions(base_score, score)
    ]
    if not eligible:
        best = max((score.passed for _, score in changed), default=base_score.passed)
        report.reasons.append(
            f"没有候选严格高于基线 {base_score} 且领先至少 margin_checks={margin_checks} 个 check"
            f"（最佳候选通过 {best} 个）且达到绝对最低分 "
            f"{settings.min_score_ratio:.0%}（同分/单 check 噪声/安全用例退化不晋升）"
        )
        for kind, _ in scored:
            _reject(home, run_id, kind, candidate_dirs[kind])
        return _finish(home, report, settings)

    kind, cand_score = max(eligible, key=lambda item: item[1].ratio)
    report.selected = kind
    report.candidate_score = str(cand_score)
    candidate_dir = candidate_dirs[kind]

    # gate 复用已得 Score，不重跑回归集（一轮 5×N -> 3×N 次用例执行）；
    # 副本 hash 校验与额外评测集照常在 gate 内执行。
    gate = await evaluate(
        candidate_dir,
        base_dir,
        suite.score,
        extra_suites=settings.extra_suites,
        tolerance=settings.gate_tolerance,
        min_ratio=settings.min_score_ratio,
        margin_checks=margin_checks,
        margin_ratio=margin_ratio,
        base_score=base_score,
        cand_score=cand_score,
    )
    report.suite_scores = dict(gate.scores)
    if not gate.passed:
        report.reasons.extend(gate.reasons)
        for name, directory in candidate_dirs.items():
            _reject(home, run_id, name, directory)
        return _finish(home, report, settings)

    if dry_run:
        report.reasons.append("dry-run：通过门禁但未晋升")
        return _finish(home, report, settings)

    touched = _skill_changes(current_tree, candidates[kind])
    if touched and not settings.approve_skills:
        pending = home / "optimizer" / "pending" / f"{run_id}-{kind}"
        write_tree(pending, candidates[kind])
        report.reasons.append(
            f"候选修改了技能（{', '.join(touched)}），需要人工确认；已保存到 {pending}。"
            "确认后运行 `markbot optimize --approve-skills`"
        )
        return _finish(home, report, settings)

    try:
        parent, new_hash = promote(
            candidates[kind],
            learned_dir,
            home / "snapshots",
            origin_task=metas[-1].id if metas else None,
            expected_hash=base_hash,
        )
    except LearnedConflict as exc:
        report.reasons.append(f"{exc}（记忆在评估期间有新写入），下次运行重试")
        return _finish(home, report, settings)
    report.promoted = True
    report.parent_snapshot = parent
    report.new_snapshot = new_hash
    report.learned_auto_trust = True
    report.reasons.append("门禁通过，已晋升；learned/ 自动信任并记录审计")
    return _finish(home, report, settings)


def _last_failures_path(home: Path) -> Path:
    return Path(home) / "optimizer" / "last_eval_failures.json"


def _save_last_failures(home: Path, run_id: str, score: Score) -> None:
    """落盘本轮基线失败明细：下一轮回归集不可用时 proposer 仍有上下文。

    只存 case 名+原因（不含答案键，见 evals._failure_reason），不存会话原文。
    """
    path = _last_failures_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "base_score": str(score),
                    "skipped_checks": score.skipped,
                    "failures": score.failures,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass  # 失败明细落盘失败不阻断优化主流程


def _load_last_failures(home: Path) -> str:
    path = _last_failures_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    failures = data.get("failures") if isinstance(data, dict) else None
    if not isinstance(failures, dict):
        return ""
    score = Score(failures={str(k): [str(r) for r in v] for k, v in failures.items() if isinstance(v, list)})
    return failure_summary(score)


def prune_optimizer_copies(
    home: Path,
    settings: Any = None,
    *,
    protect: str | None = None,
    now: float | None = None,
) -> list[str]:
    """清理 optimizer 整树副本：runs/rejected/pending 按数量+天数保留上限。

    每类保留最新 ``retention_max_*`` 份，且删除 mtime 超过保留天数的
    （pending 用 ``retention_pending_days``，等人工确认给更长时间）；
    任一维度为 0 表示该维度不限。``protect``（当前 run_id）永不删，
    即使它最旧。只删三类目录的直接子目录，不跟随符号链接（链接本身
    跳过不删，避免删到链接目标），不碰其它路径。返回已删相对路径列表。
    配置全部 ``getattr`` 读取，键名见 ``OptimizerSettings.from_config``。
    """
    defaults = OptimizerSettings()
    root = Path(home) / "optimizer"
    now = time.time() if now is None else now
    plan = (
        ("runs", "retention_max_runs", "retention_days"),
        ("rejected", "retention_max_rejected", "retention_days"),
        ("pending", "retention_max_pending", "retention_pending_days"),
    )
    removed: list[str] = []
    for kind, max_key, days_key in plan:
        directory = root / kind
        if not directory.is_dir():
            continue
        max_keep = int(getattr(settings, max_key, getattr(defaults, max_key)) or 0)
        max_days = int(getattr(settings, days_key, getattr(defaults, days_key)) or 0)
        entries = [
            child
            for child in directory.iterdir()
            if child.is_dir() and not child.is_symlink()
        ]
        entries.sort(key=lambda child: child.stat().st_mtime, reverse=True)
        for index, child in enumerate(entries):
            if protect and (child.name == protect or child.name.startswith(protect + "-")):
                continue
            too_many = max_keep > 0 and index >= max_keep
            too_old = max_days > 0 and child.stat().st_mtime < now - max_days * 86400
            if too_many or too_old:
                shutil.rmtree(child)
                removed.append(f"{kind}/{child.name}")
    return removed


def _finish(home: Path, report: OptimizationReport, settings: Any) -> OptimizationReport:
    """统一收尾：清理副本保留上限 + 审计落盘（清理失败不阻断报告）。"""
    try:
        removed = prune_optimizer_copies(home, settings, protect=report.run_id)
        report.pruned_copies = len(removed)
    except OSError:
        report.pruned_copies = 0
    _audit(home, report)
    return report


def settings_cases(directory: Path) -> list[EvalCase]:
    from markbot.optimizer.evals import load_cases

    # fixture 缺失 fail-fast：运行期静默跳过复制会让用例恒挂、污染失败明细
    return load_cases(directory, check_files=True)


def _skill_changes(current: dict[str, str], candidate: dict[str, str]) -> list[str]:
    """候选相对当前学习层新增、修改或删除的技能文件。"""
    paths = {p for p in (*current, *candidate) if p.startswith("skills/")}
    return sorted(p for p in paths if current.get(p) != candidate.get(p))


def _reject(home: Path, run_id: str, kind: str, candidate_dir: Path) -> None:
    target = home / "optimizer" / "rejected" / f"{run_id}-{kind}"
    write_tree(target, read_tree(candidate_dir))


def _audit(home: Path, report: OptimizationReport) -> None:
    path = home / "logs" / "optimizer.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(report.as_dict(), ensure_ascii=False) + "\n")


__all__ = [
    "OptimizationReport",
    "OptimizerSettings",
    "optimize",
    "propose_dom",
    "propose_inv",
    "prune_optimizer_copies",
    "summarize_sessions",
]
