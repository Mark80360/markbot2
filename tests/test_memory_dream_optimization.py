"""Dream/整理器优化：摘录选源、分片游标、预算、去重与失败隔离。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from markbot.kernel.providers.base import ModelReply
from markbot.memory.consolidator import Consolidator, _parse_candidates
from markbot.memory.journal import Journal, SessionBatch, load_cursor


def _session(
    home: Path,
    session_id: str,
    contents: list[str],
    *,
    compacted: list[str] | None = None,
    tool_output: str = "",
) -> None:
    directory = home / "sessions" / session_id
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(
        json.dumps({"id": session_id, "ended_at": "2026-01-01T00:00:00+08:00"}),
        encoding="utf-8",
    )
    rows: list[dict] = []
    for text in contents:
        rows.append({"role": "user", "content": text})
    if tool_output:
        rows.append({"role": "tool", "content": tool_output})
    (directory / "trajectory.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    if compacted:
        (directory / "compacted.jsonl").write_text(
            json.dumps(
                {
                    "segment": 1,
                    "messages": [
                        {"role": "user", "content": text} for text in compacted
                    ],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )


class _RoutingProvider:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.prompts: list[str] = []

    async def complete(self, payload):
        content = payload["messages"][0]["content"]
        self.prompts.append(content)
        reply = self.handler(content, len(self.prompts))
        if isinstance(reply, str):
            return ModelReply(text=reply)
        return reply


def _empty_provider() -> _RoutingProvider:
    return _RoutingProvider(lambda _content, _index: "[]")


def test_excerpt_uses_trajectory_only_and_clips_tool_output(tmp_path):
    home = tmp_path / "home"
    huge_tool = "TOOLHUGE " + "z" * 5000
    _session(
        home,
        "sess_A",
        ["用户问题ALPHA", "用户问题ALPHA"],
        compacted=["COMPACTED_RAW_SHOULD_NOT_APPEAR " + "c" * 3000],
        tool_output=huge_tool,
    )
    # 工具调用参数很长时也只保留预览
    directory = home / "sessions" / "sess_A"
    with (directory / "trajectory.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "arguments": {"command": "x" * 1000},
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    journal = Journal(home)
    excerpt = journal.excerpt(SessionBatch("sess_A", 3, 1), chars=20_000)
    assert "用户问题ALPHA" in excerpt
    assert excerpt.count("用户问题ALPHA") == 1  # 行级去重
    assert "COMPACTED_RAW_SHOULD_NOT_APPEAR" not in excerpt
    assert "TOOLHUGE" in excerpt
    assert len(huge_tool) > 5000 and huge_tool not in excerpt
    assert "x" * 1000 not in excerpt


def test_chunk_cursor_resumes_only_failed_shard_and_poisons_only_that_shard(tmp_path):
    home = tmp_path / "home"
    _session(
        home,
        "sess_split",
        [
            "MARK0 " + "a" * 700,
            "MARK1 " + "b" * 700,
            "MARK2 " + "c" * 700,
        ],
    )

    def handler(content: str, _index: int) -> str:
        if "MARK0" in content:
            return json.dumps(
                [{"text": "Fact zero", "target": "memory", "lifespan": "durable"}]
            )
        if "MARK2" in content:
            return json.dumps(
                [{"text": "Fact two", "target": "memory", "lifespan": "durable"}]
            )
        if "MARK1" in content:
            return "not json"
        return "[]"

    provider = _RoutingProvider(handler)
    consolidator = Consolidator(
        home / "learned",
        home=home,
        provider=provider,
        excerpt_chars=1500,
        max_write_attempts=2,
    )
    first = asyncio.run(consolidator.run())
    assert first.written == 2 and first.incomplete and not first.cursor_advanced
    assert first.calls == 3
    resident = (home / "learned" / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "Fact zero" in resident and "Fact two" in resident
    assert len(load_cursor(home).done_units("sess_split")) == 2

    # 第二轮只重跑失败分片，成功分片不再调用模型
    before = len(provider.prompts)
    second = asyncio.run(consolidator.run())
    assert len(provider.prompts) - before == 1
    assert second.calls == 1
    assert second.poisoned and second.cursor_advanced
    assert "sess_split" in load_cursor(home).consumed
    poison = list((home / "memory" / "staging").glob("poison-*-parse.json"))
    assert len(poison) == 1
    payload = json.loads(poison[0].read_text(encoding="utf-8"))
    assert payload["sessions"] == ["sess_split"]
    assert len(payload["failed_groups"]) == 1
    assert asyncio.run(consolidator.run()).no_input


def test_run_call_budget_persists_partial_progress(tmp_path):
    home = tmp_path / "home"
    for index in range(4):
        _session(home, f"sess_{index}", [f"SESSION{index} " + "s" * 340])
    provider = _empty_provider()
    consolidator = Consolidator(
        home / "learned",
        home=home,
        provider=provider,
        excerpt_chars=800,
        config={"memory": {"consolidator_max_calls_per_run": 2}},
    )
    first = asyncio.run(consolidator.run())
    assert first.calls == 2 and first.budget_exhausted
    assert first.incomplete and first.cursor_advanced
    consumed = load_cursor(home).consumed
    assert len(consumed) == 2

    before = len(provider.prompts)
    second = asyncio.run(consolidator.run())
    # 已完成的会话不再调用；预算恢复后把剩余会话补齐
    assert second.calls == 2 and len(provider.prompts) - before == 2
    assert second.cursor_advanced and not second.incomplete
    assert len(load_cursor(home).consumed) == 4
    assert asyncio.run(consolidator.run()).no_input


def test_parse_candidates_accepts_replaces_list():
    single = _parse_candidates(
        '[{"text": "单条替换", "target": "memory", "replaces": " 旧 条目 "}]'
    )
    assert single and single[0]["replaces"] == "旧 条目"
    merged = _parse_candidates(
        json.dumps([
            {
                "text": "合并后的事实",
                "target": "memory",
                "replaces": ["旧条目  一", "旧条目二", "  ", ""],
            }
        ], ensure_ascii=False)
    )
    assert merged and merged[0]["replaces"] == ["旧条目 一", "旧条目二"]
    empty = _parse_candidates(
        '[{"text": "无替换", "target": "memory", "replaces": ["", " "]}]'
    )
    assert empty and empty[0]["replaces"] == ""


def test_truncated_json_salvage_and_repair_call_once(tmp_path):
    salvaged = _parse_candidates(
        '[{"text": "Salvaged fact", "target": "memory"}, {"text": "trunc'
    )
    assert salvaged and salvaged[0]["text"] == "Salvaged fact"

    home = tmp_path / "home"
    _session(home, "sess_repair", ["需要修复的会话内容"])

    def handler(_content: str, index: int) -> str:
        if index == 1:
            return '[{"text": "Broken", "target": "memory"'
        return json.dumps(
            [{"text": "Repaired fact", "target": "memory", "lifespan": "durable"}]
        )

    provider = _RoutingProvider(handler)
    report = asyncio.run(
        Consolidator(home / "learned", home=home, provider=provider).run()
    )
    assert report.calls == 2
    assert report.written == 1 and report.cursor_advanced
    assert "Repaired fact" in (
        home / "learned" / "strategy" / "memory.md"
    ).read_text(encoding="utf-8")


def test_failure_attempts_are_per_shard_not_global_streak(tmp_path):
    home = tmp_path / "home"
    _session(home, "sess_A", ["BAD_A " + "a" * 700])
    provider = _RoutingProvider(lambda _content, _index: "not json")
    consolidator = Consolidator(
        home / "learned",
        home=home,
        provider=provider,
        excerpt_chars=1200,
        max_write_attempts=2,
    )
    first = asyncio.run(consolidator.run())
    assert first.incomplete and not first.poisoned and not first.cursor_advanced

    # 新会话首次失败不能被 sess_A 的历史失败累加成毒丸
    _session(home, "sess_B", ["BAD_B " + "b" * 700])
    second = asyncio.run(consolidator.run())
    assert second.poisoned and second.cursor_advanced  # 只有 A 达到上限
    consumed = load_cursor(home).consumed
    assert "sess_A" in consumed and "sess_B" not in consumed
    poison = list((home / "memory" / "staging").glob("poison-*-parse.json"))
    assert len(poison) == 1
    assert json.loads(poison[0].read_text(encoding="utf-8"))["sessions"] == ["sess_A"]


def test_run_time_budget_stops_between_groups(tmp_path, monkeypatch):
    import markbot.memory.consolidator as module

    home = tmp_path / "home"
    for index in range(2):
        _session(home, f"sess_t{index}", [f"TIME{index} " + "t" * 340])
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def handler(_content: str, _index: int) -> str:
        clock[0] += 2.0
        return "[]"

    provider = _RoutingProvider(handler)
    consolidator = Consolidator(
        home / "learned",
        home=home,
        provider=provider,
        excerpt_chars=800,
        max_calls_per_run=10,
        max_run_seconds=1,
    )
    first = asyncio.run(consolidator.run())
    assert first.calls == 1 and first.budget_exhausted
    assert first.incomplete and first.cursor_advanced
    assert len(load_cursor(home).consumed) == 1


def test_duplicate_candidates_in_same_run_are_skipped_and_deduped(tmp_path):
    home = tmp_path / "home"
    _session(home, "sess_dup", ["同一事实重复提出"])
    candidate = {"text": "同一个事实", "target": "memory", "lifespan": "durable"}
    provider = _RoutingProvider(lambda _content, _index: json.dumps([candidate, candidate]))
    report = asyncio.run(
        Consolidator(home / "learned", home=home, provider=provider).run()
    )
    assert report.written == 1 and report.skipped_dup == 1
    assert report.cursor_advanced and not report.incomplete


def test_skill_proposals_capped_and_pending_is_slug_deduped(tmp_path):
    home = tmp_path / "home"
    _session(home, "sess_skills", ["沉淀技能"])
    candidates = [
        {
            "text": f"流程{index}",
            "target": "skill",
            "topic": f"skill-{index}",
            "steps": ["step"],
        }
        for index in range(5)
    ]
    provider = _RoutingProvider(lambda _content, _index: json.dumps(candidates))
    report = asyncio.run(
        Consolidator(
            home / "learned",
            home=home,
            provider=provider,
            max_calls_per_run=1,
        ).run()
    )
    assert report.pending == 3 and report.cursor_advanced
    pending = list((home / "memory" / "staging" / "pending-skills").glob("*.md"))
    assert len(pending) == 3
    assert {path.name for path in pending} == {
        "skill-0.md",
        "skill-1.md",
        "skill-2.md",
    }
