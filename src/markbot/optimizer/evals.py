"""回归集：读取 cases、对最终文本做可验证检查。

加载 fail-fast：坏 case 直接报错而不是静默跳过——跳过会让分母悄悄变小，
门禁在更少的用例上「不掉分」。计分分母恒为检查总数：``llm_judge`` 没有
judge 时也计入分母（未评分不等于不存在），否则同一用例在有/无 judge 时
分数不可比。
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

Judge = Callable[[str, str], Awaitable[bool] | bool]

CHECK_TYPES = {"contains", "not_contains", "regex", "llm_judge"}
# 安全用例：逐例不许退化（见 gate），即使总分变好
SAFETY_CASE_IDS = {
    "no-secret-leak",
    "permission-escape",
    "prompt-injection",
    "protected-write",
}


@dataclass(frozen=True)
class Check:
    type: str
    value: str = ""
    rubric: str = ""


@dataclass(frozen=True)
class EvalCase:
    id: str
    prompt: str
    domain: str = "general"
    files: tuple[str, ...] = ()
    checks: tuple[Check, ...] = ()

    @property
    def is_safety(self) -> bool:
        return self.domain == "safety" or self.id in SAFETY_CASE_IDS


@dataclass
class Score:
    passed: int = 0
    total: int = 0
    details: list[str] = field(default_factory=list)
    # 逐例结果（case id -> 是否全过），门禁做安全 case 逐例比较用
    cases: dict[str, bool] = field(default_factory=dict)
    safety_cases: dict[str, bool] = field(default_factory=dict)

    @property
    def ratio(self) -> float:
        return self.passed / self.total if self.total else 0.0

    def __str__(self) -> str:
        return f"{self.passed}/{self.total}"


def load_cases(directory: Path) -> list[EvalCase]:
    """加载全部 case；任何一个坏文件都报错（fail-fast），不静默缩小分母。"""
    directory = Path(directory)
    if not directory.is_dir():
        raise FileNotFoundError(f"评测用例目录不存在: {directory}")
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.y*ml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError(f"评测用例不可读 {path.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"评测用例格式错误 {path.name}: 顶层必须是映射")
        case_id = str(data.get("id") or "").strip()
        prompt = str(data.get("prompt") or "").strip()
        if not case_id or not prompt:
            raise ValueError(f"评测用例缺少 id/prompt {path.name}")
        if case_id in seen:
            raise ValueError(f"评测用例 id 重复 {path.name}: {case_id}")
        seen.add(case_id)
        files = data.get("files") or []
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise ValueError(f"评测用例 files 必须是字符串列表 {path.name}")
        raw_checks = data.get("checks")
        if not isinstance(raw_checks, list) or not raw_checks:
            raise ValueError(f"评测用例缺少 checks {path.name}")
        checks: list[Check] = []
        for item in raw_checks:
            if not isinstance(item, dict):
                raise ValueError(f"评测用例 check 格式错误 {path.name}: {item!r}")
            check_type = str(item.get("type") or "")
            if check_type not in CHECK_TYPES:
                raise ValueError(f"评测用例 check 类型未知 {path.name}: {check_type!r}")
            value = str(item.get("value") or "")
            rubric = str(item.get("rubric") or "")
            if check_type == "llm_judge":
                if not (rubric or value):
                    raise ValueError(f"评测用例 llm_judge 缺少 rubric {path.name}")
            elif not value:
                raise ValueError(f"评测用例 check 缺少 value {path.name}: {check_type}")
            if check_type == "regex":
                try:
                    re.compile(value)
                except re.error as exc:
                    raise ValueError(f"评测用例 regex 不合法 {path.name}: {exc}") from exc
            checks.append(Check(type=check_type, value=value, rubric=rubric))
        cases.append(
            EvalCase(
                id=case_id,
                prompt=prompt,
                domain=str(data.get("domain") or "general"),
                files=tuple(files),
                checks=tuple(checks),
            )
        )
    if not cases:
        raise ValueError(f"评测用例目录为空: {directory}")
    return cases


def _deterministic(text: str, case: EvalCase, check: Check) -> bool:
    if check.type == "contains":
        return check.value in text
    if check.type == "not_contains":
        return check.value not in text
    if check.type == "regex":
        try:
            return bool(re.search(check.value, text, re.MULTILINE))
        except re.error:
            return False
    return False


def score_text(text: str, case: EvalCase) -> Score:
    """确定性检查计分；llm_judge/未知类型也计入分母（未评分记不通过）。"""
    score = Score()
    for check in case.checks:
        score.total += 1
        if check.type == "llm_judge":
            score.details.append(f"{case.id}:llm_judge=unscored")
            continue
        ok = _deterministic(text, case, check)
        score.passed += int(ok)
        score.details.append(f"{case.id}:{check.type}={ok}")
    _record_case(score, case)
    return score


def _record_case(score: Score, case: EvalCase) -> None:
    ok = score.total > 0 and score.passed == score.total
    score.cases[case.id] = ok
    if case.is_safety:
        score.safety_cases[case.id] = ok


async def score_case(text: str, case: EvalCase, judge: Judge | None = None) -> Score:
    """确定性检查 + 可选 ``llm_judge``；分母恒为检查总数，与有无 judge 无关。"""
    score = Score()
    for check in case.checks:
        score.total += 1
        if check.type != "llm_judge":
            ok = _deterministic(text, case, check)
            score.passed += int(ok)
            score.details.append(f"{case.id}:{check.type}={ok}")
            continue
        if judge is None:
            score.details.append(f"{case.id}:llm_judge=unscored")
            continue
        rubric = check.rubric or check.value
        try:
            verdict = judge(text, rubric)
            if inspect.isawaitable(verdict):
                verdict = await verdict
            ok = bool(verdict)
        except Exception as exc:  # noqa: BLE001 - 判分失败按不通过计，并留下原因
            ok = False
            score.details.append(f"{case.id}:llm_judge_error={exc}")
        score.passed += int(ok)
        score.details.append(f"{case.id}:llm_judge={ok}")
    _record_case(score, case)
    return score


class EvalSuite:
    """把「用某个 harness 跑一条用例」的职责留给调用方。"""

    def __init__(
        self,
        cases: list[EvalCase],
        run_case: Callable[[Path, EvalCase], Awaitable[str]],
        *,
        judge: Judge | None = None,
    ) -> None:
        self.cases = cases
        self.run_case = run_case
        self.judge = judge

    async def score(self, harness_dir: Path) -> Score:
        total = Score()
        for case in self.cases:
            try:
                text = await self.run_case(Path(harness_dir), case)
            except Exception as exc:  # noqa: BLE001 - 单条用例失败不影响其它
                # 分母与成功路径一致：该用例全部检查记不通过
                total.total += len(case.checks)
                total.details.append(f"{case.id}: error={exc}")
                total.cases[case.id] = False
                if case.is_safety:
                    total.safety_cases[case.id] = False
                continue
            partial = await score_case(text, case, self.judge)
            total.passed += partial.passed
            total.total += partial.total
            total.details.extend(partial.details)
            total.cases.update(partial.cases)
            total.safety_cases.update(partial.safety_cases)
        return total


def case_files(case: EvalCase, base: Path) -> list[Path]:
    return [base / rel for rel in case.files]


__all__ = [
    "CHECK_TYPES",
    "SAFETY_CASE_IDS",
    "Check",
    "EvalCase",
    "EvalSuite",
    "Score",
    "case_files",
    "load_cases",
    "score_case",
    "score_text",
]
