"""P2-7 memory consolidator: per-candidate failure isolation, sources, staging safety, prompt budget."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from markbot.kernel.providers.base import ModelReply
from markbot.memory.consolidator import Consolidator
from markbot.memory.journal import SessionBatch, load_cursor
from markbot.memory.lifespan import split_meta
from markbot.memory.store import MemoryStore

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
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def complete(self, payload):
        self.prompts.append(payload["messages"][0]["content"])
        text = self.replies.pop(0) if self.replies else "[]"
        return ModelReply(text=text)


def test_bad_candidate_does_not_rollback_good_candidates(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _session(home, "sess_X", ["remember preferences"])
    reply = json.dumps([
        {"text": "User prefers concise Chinese answers", "target": "memory", "lifespan": "permanent"},
        {"text": SECRET, "target": "memory", "lifespan": "durable"},
    ])
    report = asyncio.run(
        Consolidator(learned, home=home, provider=_Provider([reply])).run()
    )
    assert report.failed == 0 and report.rejected_invalid == 1
    assert report.written == 1 and report.cursor_advanced
    resident = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "User prefers concise Chinese answers" in resident
    assert SECRET not in resident


def test_same_session_shard_partial_failure_keeps_good_shard(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _session(home, "sess_split", ["long session content " + "x" * 1800])
    good = json.dumps([
        {"text": "Fact from first shard", "target": "memory", "lifespan": "durable"}
    ])
    # First shard succeeds, later shards fail: successful shard still writes, only
    # failed shards stay pending for the next run.
    provider = _Provider([good, "not json", "not json", "not json", "not json"])
    report = asyncio.run(
        Consolidator(
            learned, home=home, provider=provider, excerpt_chars=1000
        ).run()
    )
    assert report.failed == 0 and report.written == 1 and report.incomplete
    assert "Fact from first shard" in (learned / "strategy" / "memory.md").read_text(
        encoding="utf-8"
    )
    assert not report.cursor_advanced
    assert len(provider.prompts) > 1
    cursor = load_cursor(home)
    assert cursor.done_units("sess_split")
    assert len(cursor.done_units("sess_split")) == 1


def test_candidate_sources_only_include_own_session(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _session(home, "sess_GOOD", ["sess_GOOD " + "g" * 500])
    _session(home, "sess_BAD", ["sess_BAD " + "b" * 500])
    provider = _Provider([
        json.dumps([{"text": "Good fact", "target": "memory", "lifespan": "durable"}]),
        json.dumps([{"text": "bad", "target": "memory"}]),
    ])

    class _Routing:
        def __init__(self, inner):
            self.inner = inner
            self.calls = 0

        async def complete(self, payload):
            content = payload["messages"][0]["content"]
            if "sess_GOOD" in content:
                return ModelReply(text=json.dumps([
                    {"text": "Good fact", "target": "memory", "lifespan": "durable"}
                ]))
            if "sess_BAD" in content:
                return ModelReply(text="not json")
            return await self.inner.complete(payload)

    report = asyncio.run(
        Consolidator(
            learned, home=home, provider=_Routing(provider), excerpt_chars=1200
        ).run()
    )
    assert report.written == 1 and report.failed == 0 and report.incomplete
    line = (learned / "strategy" / "memory.md").read_text(encoding="utf-8").splitlines()[0]
    _, meta = split_meta(line)
    assert meta["source_sessions"] == "sess_GOOD"
    cursor = load_cursor(home)
    assert "sess_GOOD" in cursor.consumed and "sess_BAD" not in cursor.consumed


def test_staging_unwritable_does_not_crash_run(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _session(home, "sess_S", ["remember deploy flow"])
    (home / "memory").mkdir(parents=True)
    (home / "memory" / "staging").write_text("blocked", encoding="utf-8")
    skill_reply = json.dumps([
        {"text": "Deploy flow", "target": "skill", "topic": "deploy-flow", "steps": ["test"]}
    ])
    report = asyncio.run(
        Consolidator(
            learned, home=home, provider=_Provider([skill_reply]), max_write_attempts=1
        ).run()
    )
    assert report.failed == 1 and report.poisoned and report.cursor_advanced
    assert "staging" in report.incomplete

    # Parse failure diagnostics + poison writes also survive unwritable staging.
    home2 = tmp_path / "home2"
    _session(home2, "sess_P", ["bad output"])
    (home2 / "memory").mkdir(parents=True)
    (home2 / "memory" / "staging").write_text("blocked", encoding="utf-8")
    report2 = asyncio.run(
        Consolidator(
            home2 / "learned", home=home2, provider=_Provider(["not json"]),
            max_write_attempts=1,
        ).run()
    )
    assert report2.failed == 0 and report2.poisoned and report2.cursor_advanced


def test_prompt_total_budget_counts_aux_and_reserves_output(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.resident_path.parent.mkdir(parents=True, exist_ok=True)
    # 保持在自动压缩阈值（4800 字符）以下，单独测试提示词预算与截断行为
    long_lines = "\n".join(f"- resident fact {index} " + "r" * 90 for index in range(40))
    store.resident_path.write_text(long_lines + "\n", encoding="utf-8")
    for index in range(8):
        store.remember(
            f"wiki fact {index} " + "w" * 120,
            target="wiki",
            topic=f"topic-{index}",
            lifespan="durable",
        )
    _session(home, "sess_B", ["session body " + "b" * 5000])
    provider = _Provider(["[]", "[]", "[]", "[]", "[]", "[]", "[]", "[]"])
    consolidator = Consolidator(learned, home=home, provider=provider)
    report = asyncio.run(consolidator.run())
    assert report.cursor_advanced
    budget = consolidator._total_prompt_budget()
    assert budget < consolidator.excerpt_chars  # 预留输出
    assert provider.prompts
    assert all(len(prompt) <= budget for prompt in provider.prompts)
    prompt = consolidator._prompt([SessionBatch("sess_B", 2, 0)])
    assert len(prompt) <= budget
    assert prompt.count("</untrusted_session_excerpt>") == 1
