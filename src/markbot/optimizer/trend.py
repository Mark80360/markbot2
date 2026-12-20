"""评测趋势（ADR 0016）：把每次评测的通过情况追加到 ``<home>/logs/optimizer.jsonl``，并与上一次比较。

``optimizer.jsonl`` 原来只记录优化器运行（``OptimizationReport``，没有 ``kind`` 字段）；
评测记录带 ``"kind": "eval"``，两类记录可以共存，读取时按 ``kind`` 过滤。

回归判定（``regressions``）：
- 通过率比上一次同套件记录下降超过 ``tolerance``；
- ``strict_cases=True`` 时，上一次通过、这一次失败的用例也算回归（``flipped_cases``）。
  模型输出有随机性，夜间评测通常给一点容忍度并把翻转用例只作为警告。
基线（``baseline_failures``）：``evals/baselines.json`` 里每个套件的最低通过率。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVAL_KIND = "eval"


def case_set_hash(cases: Mapping[str, bool]) -> str:
    digest = hashlib.sha256()
    for name in sorted(cases):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


@dataclass
class EvalRecord:
    suite: str
    cases: dict[str, bool] = field(default_factory=dict)
    ts: str = ""
    model: str = ""
    revision: str = ""
    seconds: float = 0.0
    tokens: int = 0
    reasons: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> int:
        return sum(1 for ok in self.cases.values() if ok)

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def ratio(self) -> float:
        return self.passed / self.total if self.total else 0.0

    @property
    def case_set_hash(self) -> str:
        """用例集合指纹：集合变了，两次通过率就不可直接比较。"""
        return case_set_hash(self.cases)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": EVAL_KIND,
            "ts": self.ts or _now(),
            "suite": self.suite,
            "passed": self.passed,
            "total": self.total,
            "ratio": round(self.ratio, 4),
            "cases": dict(self.cases),
            "case_set_hash": self.case_set_hash,
            "reasons": {name: text[:200] for name, text in self.reasons.items()},
            "model": self.model,
            "revision": self.revision,
            "seconds": round(self.seconds, 1),
            "tokens": self.tokens,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvalRecord:
        cases = data.get("cases") if isinstance(data.get("cases"), dict) else {}
        stored = str(data.get("case_set_hash") or "")
        if stored and stored != case_set_hash({str(k): bool(v) for k, v in cases.items()}):
            raise ValueError("评测记录 case_set_hash 与 cases 不一致")
        reasons = data.get("reasons") if isinstance(data.get("reasons"), dict) else {}
        return cls(
            suite=str(data.get("suite") or ""),
            cases={str(name): bool(ok) for name, ok in cases.items()},
            ts=str(data.get("ts") or ""),
            model=str(data.get("model") or ""),
            revision=str(data.get("revision") or ""),
            seconds=float(data.get("seconds") or 0),
            tokens=int(data.get("tokens") or 0),
            reasons={str(name): str(text) for name, text in reasons.items()},
        )


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def record_from_results(suite: str, results: Iterable[Any], **meta: Any) -> EvalRecord:
    """``CaseResult`` 列表（有 name / passed / reason / seconds / tokens）-> 记录。"""
    record = EvalRecord(suite=suite, **meta)
    for item in results:
        name = str(getattr(item, "name", ""))
        record.cases[name] = bool(getattr(item, "passed", False))
        if not record.cases[name]:
            record.reasons[name] = str(getattr(item, "reason", ""))
        record.seconds += float(getattr(item, "seconds", 0) or 0)
        record.tokens += int(getattr(item, "tokens", 0) or 0)
    return record


def append_record(path: Path, record: EvalRecord) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record.as_dict(), ensure_ascii=False) + "\n")


def load_history(path: Path, suite: str | None = None) -> list[EvalRecord]:
    """读取评测记录（按文件顺序）；坏行与非评测记录跳过。"""
    path = Path(path)
    if not path.is_file():
        return []
    records: list[EvalRecord] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("kind") != EVAL_KIND:
            continue
        if suite is not None and data.get("suite") != suite:
            continue
        try:
            records.append(EvalRecord.from_dict(data))
        except ValueError:
            continue
    return records


def flipped_cases(previous: EvalRecord | None, current: EvalRecord) -> list[str]:
    """上一次通过、这一次失败的用例。"""
    if previous is None:
        return []
    return sorted(name for name, ok in current.cases.items() if not ok and previous.cases.get(name) is True)


def describe_flips(current: EvalRecord, names: list[str]) -> str:
    detail = "；".join(f"{name}（{current.reasons.get(name, '失败')}）" for name in names[:10])
    return f"{current.suite} 由通过变为失败：{detail}"


def regressions(
    previous: EvalRecord | None,
    current: EvalRecord,
    *,
    tolerance: float = 0.0,
    strict_cases: bool = True,
) -> list[str]:
    if previous is None or not previous.total:
        return []
    problems: list[str] = []
    if previous.case_set_hash != current.case_set_hash:
        problems.append(
            f"{current.suite} 用例集合已变化"
            f"（{previous.total} -> {current.total} 条，case_set_hash 不同），"
            "通过率不可直接比较"
        )
    if current.ratio < previous.ratio - max(0.0, tolerance) - 1e-9:
        problems.append(
            f"{current.suite} 通过率下降：{previous.passed}/{previous.total}（{previous.ratio:.0%}）"
            f" -> {current.passed}/{current.total}（{current.ratio:.0%}）"
        )
    flipped = flipped_cases(previous, current)
    if flipped and strict_cases:
        problems.append(describe_flips(current, flipped))
    return problems


def load_baselines(path: Path) -> dict[str, float]:
    """读取基线；文件缺失/损坏/数值不合法直接报错（fail-fast）。

    旧实现把坏基线当成空基线，``--baseline`` 门禁会静默失效。
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"基线文件不存在: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"基线文件不可读 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"基线文件格式错误 {path}: 顶层必须是映射")
    suites = data.get("suites", data)
    if not isinstance(suites, dict) or not suites:
        raise ValueError(f"基线文件格式错误 {path}: suites 必须是非空映射")
    out: dict[str, float] = {}
    for name, value in suites.items():
        if str(name).startswith("_"):
            continue
        if isinstance(value, dict):
            value = value.get("min_ratio")
        try:
            ratio = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"基线数值不合法 {path}: {name}={value!r}") from exc
        if not 0.0 <= ratio <= 1.0:
            raise ValueError(f"基线数值超出 [0,1] {path}: {name}={ratio}")
        out[str(name)] = ratio
    if not out:
        raise ValueError(f"基线文件没有有效套件 {path}")
    return out


def baseline_failures(record: EvalRecord, baselines: Mapping[str, float]) -> list[str]:
    floor = baselines.get(record.suite)
    if floor is None or record.ratio >= floor - 1e-9:
        return []
    return [f"{record.suite} 通过率 {record.ratio:.0%} 低于基线 {floor:.0%}"]


def trend_table(history: list[EvalRecord], limit: int = 10) -> str:
    """最近几次记录的 Markdown 表（CI 摘要与 ``markbot eval --trend`` 用）。"""
    rows = ["| 时间 | 套件 | 通过 | 通过率 | 模型 | 版本 |", "|---|---|---|---|---|---|"]
    for record in history[-limit:]:
        rows.append(
            f"| {record.ts[:16].replace('T', ' ')} | {record.suite} | {record.passed}/{record.total} | "
            f"{record.ratio:.0%} | {record.model or '-'} | {record.revision[:8] or '-'} |"
        )
    return "\n".join(rows)


__all__ = [
    "EVAL_KIND",
    "EvalRecord",
    "append_record",
    "baseline_failures",
    "case_set_hash",
    "describe_flips",
    "flipped_cases",
    "load_baselines",
    "load_history",
    "record_from_results",
    "regressions",
    "trend_table",
]
