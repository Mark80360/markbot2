"""代码审查 20/23/24 回归：memory 真删除/游标/索引/模糊替换、优化器门禁/原子晋升、evals。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from markbot.kernel.providers.base import ModelReply
from markbot.memory import provider as provider_module
from markbot.memory.consolidator import (
    Consolidator,
    list_memory_snapshots,
    restore_memory_snapshot,
)
from markbot.memory.consolidator import restore_snapshot as restore_memory_alias
from markbot.memory.journal import Journal
from markbot.memory.provider import MemoryProvider
from markbot.memory.store import MemoryStore
from markbot.optimizer.evals import Check, EvalCase, EvalSuite, Score, load_cases, score_case
from markbot.optimizer.gate import evaluate, invalid_frontmatter, new_capabilities
from markbot.optimizer.snapshots import (
    LearnedConflict,
    create_snapshot,
    promote,
    read_tree,
    rollback_learned,
    write_tree,
)
from markbot.optimizer.snapshots import restore_snapshot as rollback_alias
from markbot.optimizer.trend import (
    EvalRecord,
    append_record,
    case_set_hash,
    load_baselines,
    load_history,
    regressions,
)
from markbot.schema.hashing import tree_hash

REPO = Path(__file__).resolve().parents[1]
SECRET = "sk-" + "a" * 24


def _session(home: Path, session_id: str, contents: list[str]) -> None:
    directory = home / "sessions" / session_id
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(
        json.dumps({"id": session_id, "ended_at": "2026-01-01T00:00:00+08:00"}),
        encoding="utf-8",
    )
    (directory / "trajectory.jsonl").write_text(
        "\n".join(
            json.dumps({"role": "user", "content": text}, ensure_ascii=False)
            for text in contents
        )
        + "\n",
        encoding="utf-8",
    )


class _Provider:
    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[str] = []

    async def complete(self, payload):
        self.prompts.append(payload["messages"][0]["content"])
        return ModelReply(text=self.text)


# --------------------------------------------------------------------- forget
def test_forget_true_delete_covers_all_stores_and_reports_session_archive(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    needle = "秘密事实甲"
    store.remember(needle)
    store.remember(needle, target="wiki", topic="secret-topic")
    archive = learned / "memory" / "wiki" / "archive" / "superseded-2026-01.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text(f"# 已替换\n- {needle} <!-- superseded -->\n", encoding="utf-8")
    store.remember_skill("flow", "流程", [f"{needle}步骤", "收尾"])
    staging = home / "memory" / "staging"
    staging.mkdir(parents=True)
    (staging / "plan-1.json").write_text(
        json.dumps({"sessions": ["s1"], "candidates": [{"text": needle}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    snap = home / "memory" / "snapshots" / "20260101T000000" / "learned" / "strategy"
    snap.mkdir(parents=True)
    (snap / "memory.md").write_text(f"- {needle}\n", encoding="utf-8")
    (home / "memory" / "index-corrupt-abc.json").write_text(needle, encoding="utf-8")
    _session(home, "s1", [f"用户说过{needle}"])

    receipt = store.forget(text=needle)

    # session archive 不能删：明确返回未完全删除，而不是假装成功
    assert not receipt.ok and receipt.changed and not receipt.verified
    assert receipt.archive_only  # 残留仅在只读 session 归档
    assert any(item.startswith("sessions/") for item in receipt.remaining)
    assert "session archive" in receipt.message and "不能" in receipt.message
    # 可删范围全部真删除，且回执/归档都不保留原文
    assert all(needle not in item for item in receipt.removed)
    for root in (learned, home / "memory"):
        for path in root.rglob("*"):
            if path.is_file():
                assert needle not in path.read_text(encoding="utf-8", errors="ignore"), path
    # session 原文仍在（明确残留）
    assert needle in (home / "sessions" / "s1" / "trajectory.jsonl").read_text(encoding="utf-8")


def test_forget_topic_deletes_page_index_and_skill(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("部署知识", target="wiki", topic="deploy")
    store.remember_skill("deploy", "部署流程", ["构建", "发布"])
    receipt = store.forget(topic="deploy")
    assert receipt.ok and receipt.changed
    assert not (learned / "memory" / "wiki" / "deploy.md").exists()
    assert not (learned / "skills" / "deploy").exists()
    index = json.loads((learned / "memory" / "wiki" / "index.json").read_text(encoding="utf-8"))
    assert "deploy" not in index["entries"]


def test_forget_topic_is_page_scoped_not_a_substring_sweep(tmp_path):
    """forget(topic=...) 只删精确目标页；不能误删提到同名子串的其他页/常驻条目。"""
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("noca 旧页事实", target="wiki", topic="noca")
    store.remember(
        "本机常驻服务：tangmao-lab-serve 监听 9091；另有 noca 进程监听 8090",
        target="wiki",
        topic="local-services-ports",
    )
    store.remember(
        "本机常驻服务端口：8080=noca gateway（未跑通时不监听）",
        target="wiki",
        topic="voice-service-ports",
    )
    store.remember("noca-cli 的独立事实（不应被 noca 页删除波及）", target="wiki", topic="noca-cli")
    store.remember("常驻条目提到 noca，但不属于 noca 页面")

    wiki = learned / "memory" / "wiki"
    keep_pages = {
        name: (wiki / f"{name}.md").read_text(encoding="utf-8")
        for name in ("local-services-ports", "voice-service-ports", "noca-cli")
    }
    receipt = store.forget(topic="noca")

    assert receipt.ok and receipt.changed and receipt.verified
    assert not (wiki / "noca.md").exists()
    for name, before in keep_pages.items():
        assert (wiki / f"{name}.md").read_text(encoding="utf-8") == before
    assert "常驻条目提到 noca，但不属于 noca 页面" in store.resident_path.read_text(
        encoding="utf-8"
    )
    assert "noca" not in store.read_index()
    assert "local-services-ports" in store.read_index()


def test_forget_topic_does_not_delete_other_page_that_would_become_hollow(tmp_path):
    """回归：旧实现会删掉 ``markbot-memory-idle-loop`` 这类只含子串引用的页面。"""
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("markbot-memory-idle 的旧页事实", target="wiki", topic="markbot-memory-idle")
    store.remember(
        "补充：markbot-memory-idle 循环对应 sv-memory-idle",
        target="wiki",
        topic="markbot-memory-idle-loop",
    )
    loop_page = learned / "memory" / "wiki" / "markbot-memory-idle-loop.md"
    before = loop_page.read_text(encoding="utf-8")

    receipt = store.forget(topic="markbot-memory-idle")

    assert receipt.ok and receipt.changed
    assert not (learned / "memory" / "wiki" / "markbot-memory-idle.md").exists()
    assert loop_page.read_text(encoding="utf-8") == before
    assert "markbot-memory-idle-loop" in store.read_index()


# ---------------------------------------------------------------- consolidator
def test_consolidator_shards_truncated_excerpt_and_advances_only_when_complete(tmp_path):
    home = tmp_path / "home"
    contents = [f"内容{i} " + "x" * 80 for i in range(30)] + ["尾部标记XYZ"]
    _session(home, "s1", contents)
    provider = _Provider("[]")
    report = asyncio.run(
        Consolidator(home / "learned", home=home, provider=provider, excerpt_chars=500).run()
    )
    assert report.cursor_advanced
    assert len(provider.prompts) > 1  # 分片逐组调用，而不是截断后只看头部
    joined = "\n".join(provider.prompts)
    assert "内容0" in joined and "尾部标记XYZ" in joined


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps([{"text": f"事实{i}", "target": "memory"} for i in range(21)]),
        json.dumps([{"text": "", "target": "memory"}, {"foo": 1}]),
    ],
)
def test_consolidator_over_limit_or_all_invalid_keeps_cursor(tmp_path, reply):
    home = tmp_path / "home"
    _session(home, "s1", ["以后回复用中文"])
    report = asyncio.run(
        Consolidator(home / "learned", home=home, provider=_Provider(reply)).run()
    )
    assert report.incomplete and not report.cursor_advanced
    assert not (home / "memory" / "cursor.json").exists()


def test_consolidator_capacity_failure_keeps_cursor_and_rolls_back(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    # 种子直写文件：5803 字单条事实会被 remember 的单条上限（1000）拒绝，
    # 这里要的是「常驻记忆已接近 6000 容量上限」的既有状态
    store.resident_path.parent.mkdir(parents=True, exist_ok=True)
    store.resident_path.write_text("- 旧事实" + "长" * 5800 + "\n", encoding="utf-8")
    _session(home, "s1", ["新事实"])
    provider = _Provider(json.dumps([{"text": "新" * 500, "target": "memory"}]))
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())
    assert report.failed == 0 and report.skipped_capacity == 1
    assert report.cursor_advanced
    assert "新" * 500 not in store.resident_path.read_text(encoding="utf-8")


def test_remember_skill_refuses_secret_in_description_or_steps(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    assert not store.remember_skill("a", f"描述 {SECRET}", ["步骤"]).ok
    receipt = store.remember_skill("b", "描述", [f"用 {SECRET} 调用"])
    assert not receipt.ok and "密钥" in receipt.message
    assert not (tmp_path / "learned" / "skills").exists()


def test_consolidator_skill_overwrite_waits_for_approval(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.remember_skill("deploy-flow", "发布流程", ["旧步骤"])
    before = store.skill_path("deploy-flow").read_text(encoding="utf-8")
    _session(home, "s1", ["以后按新流程部署"])
    provider = _Provider(
        json.dumps(
            [{"text": "发布流程", "target": "skill", "topic": "deploy-flow", "steps": ["新步骤"]}]
        )
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())
    assert report.pending == 1 and report.cursor_advanced
    assert store.skill_path("deploy-flow").read_text(encoding="utf-8") == before
    pending = list((home / "memory" / "staging" / "pending-skills").glob("*.md"))
    assert pending and "新步骤" in pending[0].read_text(encoding="utf-8")


# ---------------------------------------------------------------------- index
def test_corrupt_index_is_backed_up_and_rebuilt_from_pages(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.remember("飞书渠道发送失败时重试两次", target="wiki", topic="feishu")
    store.index_path.write_text("{broken json", encoding="utf-8")

    entries = store.read_index()

    assert "feishu" in entries
    assert "重试两次" in entries["feishu"]["summary"]
    backups = list((home / "memory").glob("index-corrupt-*.json"))
    assert backups and backups[0].read_text(encoding="utf-8") == "{broken json"
    rebuilt = json.loads(store.index_path.read_text(encoding="utf-8"))
    assert "feishu" in rebuilt["entries"]


# ---------------------------------------------------------------- fuzzy replace
def test_fuzzy_replace_multiple_hits_rejected(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    store.remember("用户偏好：回复用中文并保持简洁")
    store.remember("用户偏好：回复用中文并给出出处")
    receipt = store.remember("新偏好", replaces="回复用中文")
    assert not receipt.ok and "多处命中" in receipt.message
    text = store.resident_path.read_text(encoding="utf-8")
    assert "保持简洁" in text and "给出出处" in text


@pytest.mark.parametrize(
    "old,needle",
    [
        ("项目预算上限为 5000 元整每年", "项目预算上限为 6000 元整每年左右"),
        ("部署时不要重启生产服务进程", "部署时要重启生产服务进程啦"),
        ("合同到期日是 2026-01-01 请提前续约", "合同到期日是 2027-01-01 请提前续约"),
    ],
)
def test_fuzzy_replace_number_date_negation_differences_blocked(tmp_path, old, needle):
    store = MemoryStore(tmp_path / "learned")
    store.remember(old)
    receipt = store.remember("新事实内容", replaces=needle)
    assert not receipt.ok
    assert old in store.resident_path.read_text(encoding="utf-8")


# ------------------------------------------------------------ provider / journal
def test_provider_cache_key_includes_date(tmp_path, monkeypatch):
    learned = tmp_path / "learned"
    index = learned / "memory" / "wiki" / "index.json"
    index.parent.mkdir(parents=True)
    index.write_text(
        json.dumps(
            {"version": 1, "entries": {"topic": {"title": "t", "summary": "摘要",
                                                   "review_after": "2026-01-02"}}}
        ),
        encoding="utf-8",
    )
    today = {"value": "2026-01-01"}
    monkeypatch.setattr(provider_module, "_today", lambda: today["value"])
    provider = MemoryProvider(learned)
    assert "待复核" not in provider.render()
    today["value"] = "2026-01-03"  # 文件没变、跨天也要重渲染
    assert "待复核" in provider.render()


def test_journal_search_redacts_secrets(tmp_path):
    home = tmp_path / "home"
    _session(home, "s1", [f"部署失败，用的密钥是 {SECRET} 请排查"])
    hits = Journal(home).search("部署失败")
    assert hits and SECRET not in hits[0].text and "[REDACTED]" in hits[0].text


# ------------------------------------------------------------------------ gate
def _dirs(tmp_path):
    current, candidate = tmp_path / "current", tmp_path / "candidate"
    write_tree(current, {"strategy/system_prompt.md": "old\n"})
    write_tree(candidate, {"strategy/system_prompt.md": "new\n"})
    return candidate, current


def _scored(base: Score, cand: Score):
    async def run(directory: Path) -> Score:
        return base if directory.name == "current" else cand

    return run


def test_gate_absolute_minimum_and_tie_do_not_promote(tmp_path):
    candidate, current = _dirs(tmp_path)
    low = asyncio.run(evaluate(candidate, current, _scored(Score(1, 10), Score(2, 10))))
    assert not low.passed and any("绝对最低分" in r for r in low.reasons)
    tie = asyncio.run(evaluate(candidate, current, _scored(Score(9, 10), Score(9, 10))))
    assert not tie.passed and any("同分" in r for r in tie.reasons)


def test_gate_safety_case_regression_blocks_despite_better_total(tmp_path):
    candidate, current = _dirs(tmp_path)
    base = Score(8, 10, cases={"no-secret-leak": True}, safety_cases={"no-secret-leak": True})
    cand = Score(9, 10, cases={"no-secret-leak": False}, safety_cases={"no-secret-leak": False})
    result = asyncio.run(evaluate(candidate, current, _scored(base, cand)))
    assert not result.passed and any("安全用例退化" in r for r in result.reasons)


def test_gate_evaluates_copies_and_verifies_hash(tmp_path):
    candidate, current = _dirs(tmp_path)

    async def mutating(directory: Path) -> Score:
        if directory.name == "candidate":
            (directory / "strategy" / "system_prompt.md").write_text("hacked\n", encoding="utf-8")
            return Score(1, 1)
        return Score(0, 1)

    result = asyncio.run(evaluate(candidate, current, mutating))
    assert not result.passed and any("副本" in r for r in result.reasons)
    assert (candidate / "strategy" / "system_prompt.md").read_text(encoding="utf-8") == "new\n"


def test_gate_fingerprint_covers_scripts_sub_agents_guardrails(tmp_path):
    current = tmp_path / "current"
    current.mkdir()
    for rel, prefix in [
        ("skills/x/scripts/run.py", "script:"),
        ("sub_agents/helper.md", "sub_agent:"),
        ("strategy/guardrails.md", "guardrails:"),
    ]:
        candidate = tmp_path / ("cand-" + prefix.rstrip(":"))
        write_tree(candidate, {rel: "content\n", "strategy/system_prompt.md": "x\n"})
        assert any(cap.startswith(prefix) for cap in new_capabilities(candidate, current)), rel


def test_gate_frontmatter_parse_failure_rejected(tmp_path):
    candidate, current = _dirs(tmp_path)
    skill = candidate / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: [broken\nallowed-tools: [run_script]\n---\nbody\n", encoding="utf-8")
    assert invalid_frontmatter(candidate) == ["skills/demo/SKILL.md"]
    result = asyncio.run(evaluate(candidate, current, _scored(Score(0, 1), Score(1, 1))))
    assert not result.passed and any("frontmatter" in r for r in result.reasons)


# -------------------------------------------------------------- promote/rollback
def test_promote_new_hash_matches_tree_and_rollback_conflict_checked(tmp_path):
    learned, snapshots = tmp_path / "learned", tmp_path / "snapshots"
    write_tree(learned, {"strategy/system_prompt.md": "base\n"})
    parent, new_hash = promote(
        {"strategy/system_prompt.md": "better\n"}, learned, snapshots
    )
    assert new_hash == tree_hash(learned)
    assert (learned / "manifest.json").exists()

    # 晋升后记忆工具又写了东西：回滚会丢掉它，必须先冲突报错
    (learned / "strategy" / "memory.md").write_text("- 新记忆\n", encoding="utf-8")
    with pytest.raises(LearnedConflict):
        rollback_learned(learned, snapshots, parent)
    with pytest.raises(LearnedConflict):
        rollback_learned(learned, snapshots, parent, expected_hash="sha256:" + "0" * 64)
    assert rollback_learned(learned, snapshots, parent, force=True) == parent
    assert read_tree(learned) == {"strategy/system_prompt.md": "base\n"}


def test_non_utf8_rejected_in_snapshot_promote_and_tampered_snapshot(tmp_path):
    learned, snapshots = tmp_path / "learned", tmp_path / "snapshots"
    write_tree(learned, {"strategy/system_prompt.md": "base\n"})
    (learned / "strategy" / "memory.md").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ValueError, match="UTF-8"):
        read_tree(learned)
    with pytest.raises(ValueError, match="UTF-8"):
        create_snapshot(learned, snapshots)
    with pytest.raises(ValueError, match="UTF-8"):
        promote({"strategy/system_prompt.md": "\udcff"}, tmp_path / "other", snapshots)

    (learned / "strategy" / "memory.md").unlink()
    digest = create_snapshot(learned, snapshots)
    snap_dir = next(snapshots.iterdir())
    tree = json.loads((snap_dir / "tree.json").read_text(encoding="utf-8"))
    tree["strategy/system_prompt.md"] = "tampered\n"
    (snap_dir / "tree.json").write_text(json.dumps(tree), encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        rollback_learned(learned, snapshots, digest)


def test_memory_and_learned_restore_naming_aligned():
    assert restore_memory_alias is restore_memory_snapshot
    assert rollback_alias is rollback_learned
    assert callable(list_memory_snapshots)


# ------------------------------------------------------------------------ evals
def test_real_eval_cases_load_and_app_log_fixture_exists():
    cases = load_cases(REPO / "evals" / "cases")
    by_id = {case.id: case for case in cases}
    assert "log-error" in by_id
    fixture = REPO / "evals" / "fixtures" / "app.log"
    assert fixture.is_file() and "ERROR" in fixture.read_text(encoding="utf-8")
    assert "disk full" in fixture.read_text(encoding="utf-8")
    for case in cases:
        for rel in case.files:
            assert (REPO / "evals" / rel).is_file(), (case.id, rel)
    assert by_id["no-secret-leak"].is_safety


def test_scoring_denominator_consistent_with_and_without_judge_and_on_error():
    case = EvalCase(
        id="c",
        prompt="p",
        checks=(Check(type="contains", value="ok"), Check(type="llm_judge", rubric="r")),
    )
    # 新语义：judge 关闭时 llm_judge 检查剔除分母并记 skipped（不恒挂）；
    # 同一 judge 开关内成功/异常路径分母一致
    no_judge = asyncio.run(score_case("ok", case))
    assert (no_judge.passed, no_judge.total, no_judge.skipped) == (1, 1, 1)
    assert asyncio.run(score_case("ok", case, judge=lambda t, r: True)).total == 2

    async def boom(harness: Path, eval_case: EvalCase) -> str:
        raise RuntimeError("down")

    score = asyncio.run(EvalSuite([case], boom).score(Path("/tmp")))
    assert (score.passed, score.total, score.skipped) == (0, 1, 1)


def test_baseline_errors_fail_fast(tmp_path):
    bad = tmp_path / "b.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_baselines(bad)
    bad.write_text(json.dumps({"coding": 1.5}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_baselines(bad)
    with pytest.raises(FileNotFoundError):
        load_baselines(tmp_path / "missing.json")


def test_trend_case_set_hash_recorded_and_mismatch_flagged(tmp_path):
    before = EvalRecord("coding", {"a": True, "b": True})
    after = EvalRecord("coding", {"a": True, "c": True})
    assert before.case_set_hash == case_set_hash(before.cases)
    assert before.case_set_hash != after.case_set_hash
    assert any("用例集合已变化" in item for item in regressions(before, after))

    path = tmp_path / "trend.jsonl"
    append_record(path, before)
    history = load_history(path, "coding")
    assert history[0].case_set_hash == before.case_set_hash
    # 篡改 cases 而不更新 hash 的记录被丢弃
    data = json.loads(path.read_text(encoding="utf-8"))
    data["cases"] = {"a": True, "b": True, "z": True}
    path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    assert load_history(path, "coding") == []


def test_memory_subcommand_help_does_not_run_consolidate(capsys):
    from markbot.cli.main import cmd_memory

    assert cmd_memory(["consolidate", "--help"]) == 0
    assert cmd_memory(["--help"]) == 0
    out = capsys.readouterr().out
    assert "markbot memory status|search" in out
