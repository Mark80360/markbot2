"""离线优化器：只写 learned/，可审计、可回滚。"""

from markbot.optimizer.adapter import AssistantAdapter, BenchSpec, SessionStore
from markbot.optimizer.evals import (
    Check,
    EvalCase,
    EvalSuite,
    Score,
    failure_summary,
    load_cases,
    median_score,
    score_text,
)
from markbot.optimizer.gate import DEFAULT_MARGIN_CHECKS, GateResult, evaluate, illegal_paths
from markbot.optimizer.run import (
    OptimizationReport,
    OptimizerSettings,
    optimize,
    prune_optimizer_copies,
)
from markbot.optimizer.snapshots import (
    create_learned_snapshot,
    create_snapshot,
    list_learned_snapshots,
    list_snapshots,
    promote,
    read_manifest,
    read_tree,
    restore_snapshot,
    rollback_learned,
    write_tree,
)

__all__ = [
    "DEFAULT_MARGIN_CHECKS",
    "AssistantAdapter",
    "BenchSpec",
    "Check",
    "EvalCase",
    "EvalSuite",
    "GateResult",
    "OptimizationReport",
    "OptimizerSettings",
    "Score",
    "SessionStore",
    "create_learned_snapshot",
    "create_snapshot",
    "evaluate",
    "failure_summary",
    "illegal_paths",
    "list_learned_snapshots",
    "list_snapshots",
    "load_cases",
    "median_score",
    "optimize",
    "prune_optimizer_copies",
    "promote",
    "read_manifest",
    "read_tree",
    "restore_snapshot",
    "rollback_learned",
    "score_text",
    "write_tree",
]
