from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from markbot.kernel.compaction import spill_tool_result
from markbot.kernel.context import Section, compose_sections
from markbot.kernel.providers.base import ModelReply, ToolCall
from markbot.kernel.providers.echo import ScriptedProvider
from markbot.kernel.runtime_view import SkillIndex
from markbot.memory.consolidator import Consolidator, _parse_candidates, restore_snapshot
from markbot.memory.journal import Journal, SessionBatch, load_cursor, save_cursor
from markbot.memory.lifespan import annotate, inject_line, split_meta, status
from markbot.memory.provider import MemoryProvider
from markbot.memory.store import MemoryStore
from markbot.optimizer.gate import allowed_path
from markbot.schema.session_log import trajectory_text

SECRET = "api_key=sk-abcdefghijklmnopqrstuvwxyz012345"


def test_remember_writes_and_verifies(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)

    receipt = store.remember("用户偏好：回复用中文")
    assert receipt.ok and receipt.changed and receipt.verified
    text = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "- 用户偏好：回复用中文" in text

    again = store.remember("用户偏好：回复用中文")
    assert again.ok and not again.changed

    replaced = store.remember("用户偏好：回复用英文", replaces="回复用中文")
    assert replaced.ok and replaced.verified and replaced.removed
    text = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "回复用英文" in text and "回复用中文" not in text


def test_remember_replaces_multiple_entries_atomically_and_archives(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("偏好：喜欢红茶")
    store.remember("偏好：每天喝咖啡")
    before = store.resident_path.read_text(encoding="utf-8")

    # 数组里任一条找不到就整体拒绝，不能只删一半
    missing = store.remember(
        "偏好：只喝无咖啡因茶", replaces=["喜欢红茶", "根本不存在的条目"]
    )
    assert not missing.ok and "未找到要替换的旧内容" in missing.message
    assert store.resident_path.read_text(encoding="utf-8") == before

    ambiguous = store.remember("偏好：只喝无咖啡因茶", replaces=["喜欢红茶", "偏好"])
    assert not ambiguous.ok and "多处命中" in ambiguous.message
    assert store.resident_path.read_text(encoding="utf-8") == before

    merged = store.remember(
        "偏好：只喝无咖啡因茶", replaces=["喜欢红茶", "每天喝咖啡"]
    )
    assert merged.ok and merged.changed and merged.verified
    assert len(merged.removed) == 2
    text = store.resident_path.read_text(encoding="utf-8")
    assert "偏好：只喝无咖啡因茶" in text
    assert "喜欢红茶" not in text and "每天喝咖啡" not in text
    archived = list((learned / "memory" / "wiki" / "archive").glob("superseded-*.md"))
    assert len(archived) == 1
    archive_text = archived[0].read_text(encoding="utf-8")
    assert "喜欢红茶" in archive_text and "每天喝咖啡" in archive_text


def test_remember_replaces_multiple_wiki_entries(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("知识甲：蓝绿发布", target="wiki", topic="deploy")
    store.remember("知识乙：回滚用快照", target="wiki", topic="deploy")
    merged = store.remember(
        "知识：蓝绿发布并保留回滚快照",
        target="wiki",
        topic="deploy",
        replaces=["蓝绿发布", "回滚用快照"],
    )
    assert merged.ok and merged.changed and merged.verified and len(merged.removed) == 2
    page = (learned / "memory" / "wiki" / "deploy.md").read_text(encoding="utf-8")
    assert "蓝绿发布并保留回滚快照" in page
    assert "知识甲" not in page and "知识乙" not in page
    archived = list((learned / "memory" / "wiki" / "archive").glob("superseded-*.md"))
    assert len(archived) == 1
    archive_text = archived[0].read_text(encoding="utf-8")
    assert "知识甲：蓝绿发布" in archive_text and "知识乙：回滚用快照" in archive_text


def test_compact_resident_reuses_unchanged_entries_and_archives_removed(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember(
        "偏好：喜欢红茶", lifespan="permanent", key="tea", verified_by="user"
    )
    store.remember("偏好：每天喝咖啡", lifespan="durable")
    store.remember("偏好：周末喝咖啡", lifespan="durable")

    receipt = store.compact_resident(
        [
            {"text": "偏好：喜欢红茶", "lifespan": "permanent", "key": "tea"},
            {"text": "偏好：每天和周末喝咖啡", "lifespan": "durable"},
        ],
        limit=400,
    )
    assert receipt.ok and receipt.changed and receipt.verified
    assert receipt.chars <= 400
    text = store.resident_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) == 2
    assert "偏好：喜欢红茶" in text and "k=tea" in text and "v=user" in text
    assert "偏好：每天和周末喝咖啡" in text
    archived = list((learned / "memory" / "wiki" / "archive").glob("superseded-*.md"))
    assert len(archived) == 1
    archive_text = archived[0].read_text(encoding="utf-8")
    assert "每天喝咖啡" in archive_text and "周末喝咖啡" in archive_text

    before = store.resident_path.read_text(encoding="utf-8")
    refused = store.compact_resident(
        [{"text": "偏" * 900, "lifespan": "durable"}], limit=100
    )
    assert not refused.ok and "超出容量" in refused.message
    assert store.resident_path.read_text(encoding="utf-8") == before
    secret = store.compact_resident(
        [{"text": SECRET, "lifespan": "durable"}], limit=400
    )
    assert not secret.ok and "密钥" in secret.message
    assert store.resident_path.read_text(encoding="utf-8") == before


def test_kernel_context_shares_schema_sections():
    from markbot.kernel import context
    from markbot.schema import sections

    assert context.Section is sections.Section
    assert context.compose_sections is sections.compose_sections


def test_remember_refuses_secret_and_oversize(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)

    secret = store.remember(SECRET)
    assert not secret.ok and "密钥" in secret.message

    oversize = store.remember("长" * 7000)
    assert not oversize.ok and "容量" in oversize.message
    assert not (learned / "strategy" / "memory.md").exists()


def test_forget_removes_only_matching_bullets(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文")
    store.remember("项目目录：D:/Source/markbot2")

    receipt = store.forget(text="回复用中文")
    assert receipt.ok and receipt.changed
    text = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "回复用中文" not in text
    assert "D:/Source/markbot2" in text

    missing = store.forget(text="不存在的条目")
    assert missing.ok and not missing.changed


def test_wiki_page_and_index(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)

    receipt = store.remember(
        "飞书渠道发送失败时重试两次", target="wiki", topic="feishu-channel"
    )
    assert receipt.ok and receipt.verified
    page = learned / "memory" / "wiki" / "feishu-channel.md"
    assert page.exists()
    assert allowed_path("memory/wiki/feishu-channel.md")

    index = json.loads(
        (learned / "memory" / "wiki" / "index.json").read_text(encoding="utf-8")
    )
    assert "feishu-channel" in index["entries"]

    hits = store.search("重试")
    assert any(hit["path"] == "memory/wiki/feishu-channel.md" for hit in hits)


def test_provider_renders_and_refreshes(tmp_path):
    learned = tmp_path / "learned"
    provider = MemoryProvider(learned)
    assert provider.render() == ""

    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文")
    block = provider.render()
    assert "<long_term_memory>" in block and "回复用中文" in block

    store.remember("用户住在杭州")
    assert "杭州" in provider.render()


def test_provider_truncates_oversized_resident(tmp_path):
    learned = tmp_path / "learned"
    path = learned / "strategy" / "memory.md"
    path.parent.mkdir(parents=True)
    path.write_text("- " + "长" * 7000, encoding="utf-8")

    block = MemoryProvider(learned).render()
    assert "已截断" in block
    assert len(block) < 6300


def test_written_memory_enters_next_turn_system_prompt(make_kernel, home):
    learned = home / "learned"
    kernel = make_kernel(provider=ScriptedProvider(["第一轮", "第二轮"]), learned_dir=learned)

    asyncio.run(kernel.run("第一问", archive=False))
    MemoryStore(learned).remember("用户偏好：回复用中文")
    asyncio.run(kernel.run("第二问", archive=False))

    first_system = kernel.provider.calls[0]["system"]
    second_system = kernel.provider.calls[1]["system"]
    assert "回复用中文" not in first_system
    assert "回复用中文" in second_system


def test_memory_tool_roundtrip_records_receipt(make_kernel, home):
    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="memory_remember",
                        args={"text": "用户偏好：回复用中文"},
                    )
                ]
            ),
            "已记住",
        ]
    )
    kernel = make_kernel(provider=provider, learned_dir=home / "learned")
    result = asyncio.run(kernel.run("记住我的偏好"))
    assert result.text == "已记住"

    text = (home / "learned" / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "回复用中文" in text
    trajectory = trajectory_text(home / "sessions" / result.session_id)
    assert "校验通过" in trajectory
    assert "memory_remember" in trajectory

    runtime_log = next((home / "logs" / "runtime").glob("*.md")).read_text(encoding="utf-8")
    assert "记忆写入" in runtime_log
    assert "回复用中文" not in runtime_log  # 日志只记路径与结果，不记正文


def test_memory_tool_refuses_secret_and_off_session(make_kernel, home):
    provider = ScriptedProvider(
        [
            ModelReply(
                tool_calls=[
                    ToolCall(id="c1", name="memory_remember", args={"text": SECRET})
                ]
            ),
            "未写入",
            ModelReply(
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="memory_remember",
                        args={"text": "用户偏好：回复用中文"},
                    )
                ]
            ),
            "完成",
        ]
    )
    kernel = make_kernel(provider=provider, learned_dir=home / "learned")
    asyncio.run(kernel.run("记住密钥", archive=False))
    asyncio.run(kernel.run("记住偏好", archive=False, metadata={"memory": "off"}))

    assert not (home / "learned" / "strategy" / "memory.md").exists()
    tool_messages = [msg.content for msg in kernel.session.messages if msg.role == "tool"]
    assert any("疑似包含密钥" in text for text in tool_messages)
    assert any("关闭记忆读写" in text for text in tool_messages)


def _write_session(home, session_id: str, messages: list[dict], compacted: list[dict] | None = None):
    directory = home / "sessions" / session_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "trajectory.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in messages) + "\n",
        encoding="utf-8",
    )
    if compacted:
        (directory / "compacted.jsonl").write_text(
            json.dumps({"segment": 1, "messages": compacted}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )


def test_journal_search_and_cursor(tmp_path):
    home = tmp_path / "home"
    _write_session(
        home,
        "sess_A",
        [
            {"role": "user", "content": "部署飞书渠道失败"},
            {"role": "assistant", "content": "需要重试两次"},
        ],
        [{"role": "tool", "content": "compacted 里的重试日志"}],
    )
    journal = Journal(home)

    hits = journal.search("重试")
    assert hits and hits[0].session_id == "sess_A"
    assert any(hit.source == "compacted" for hit in hits)

    cursor = load_cursor(home)
    batches = journal.scan_since(cursor, max_sessions=10)
    assert [batch.session_id for batch in batches] == ["sess_A"]
    assert batches[0].messages == 2 and batches[0].compactions == 1

    cursor.advance(batches)
    save_cursor(home, cursor)
    assert journal.scan_since(load_cursor(home), max_sessions=10) == []


class _StaticProvider:
    def __init__(self, text: str) -> None:
        self.text = text
        self.name = "static"

    async def complete(self, payload):
        return ModelReply(text=self.text)


def test_consolidator_writes_once_and_advances_cursor(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(
        home,
        "sess_A",
        [
            {"role": "user", "content": "以后回复用中文"},
            {"role": "assistant", "content": "好的"},
        ],
    )
    provider = _StaticProvider(
        '[{"text": "用户偏好：回复用中文", "target": "memory", '
        '"lifespan": "permanent", "topic": ""}]'
    )
    consolidator = Consolidator(learned, home=home, provider=provider)

    report = asyncio.run(consolidator.run())
    assert report.written == 1 and report.cursor_advanced
    assert "回复用中文" in (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert (home / "memory" / "cursor.json").exists()

    again = asyncio.run(consolidator.run())
    assert again.no_input and not again.cursor_advanced


def test_consolidator_rolls_back_on_bad_candidate(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    MemoryStore(learned).remember("用户偏好：回复用中文")
    _write_session(
        home, "sess_B", [{"role": "user", "content": "记住这个密钥"}]
    )
    provider = _StaticProvider(
        '[{"text": "' + SECRET + '", "target": "memory", "lifespan": "durable"}]'
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())

    assert report.failed == 0 and report.rejected_invalid == 1
    assert report.cursor_advanced
    text = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "回复用中文" in text and SECRET not in text


def test_lifespan_marks_stale_and_hides_metadata(tmp_path):
    learned = tmp_path / "learned"
    path = learned / "strategy" / "memory.md"
    path.parent.mkdir(parents=True)
    past = date.today() - timedelta(days=200)
    path.write_text(
        "- " + annotate("飞书接口为 v1", "durable", now=past, verified_by="user") + "\n",
        encoding="utf-8",
    )

    block = MemoryProvider(learned).render()
    assert "待复核" in block and "<!--" not in block

    hidden = MemoryProvider(learned, show_stale=False).render()
    assert "飞书接口为 v1" not in hidden

    annotated = annotate("x", "durable", now=past)
    assert annotated.endswith("-->")
    assert status({"review_after": (past + timedelta(days=90)).isoformat()}) == "stale"
    assert inject_line("- 新事实 <!-- m:permanent;u=2026-01-01;v=user -->").startswith("- 新事实")


def test_provider_skips_annotated_entries_without_provenance(tmp_path):
    learned = tmp_path / "learned"
    path = learned / "strategy" / "memory.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "- 无来源条目 <!-- m:durable;u=2026-01-01 -->\n- 旧格式条目\n", encoding="utf-8"
    )
    block = MemoryProvider(learned).render()
    assert "无来源条目" not in block and "旧格式条目" in block


def test_store_labels_entries_and_replaces_old_lines(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    first = store.remember("用户偏好：回复用中文", lifespan="permanent")
    assert first.ok
    text = store.resident_path.read_text(encoding="utf-8")
    assert "m:permanent" in text and "<!--" in text

    replaced = store.remember("用户偏好：回复用英文", replaces="回复用中文")
    assert replaced.ok and replaced.removed
    text = store.resident_path.read_text(encoding="utf-8")
    assert "回复用英文" in text and "回复用中文" not in text


def test_replace_tolerates_punctuation_and_paraphrase(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    store.remember(
        "Daily article 选题已写过：章鱼、Oklo 天然核反应堆",
        target="wiki",
        topic="daily-article-topics",
        lifespan="permanent",
    )
    store.remember("Daily article 音频用 piper 合成", target="wiki", topic="daily-article-topics")
    page = store.wiki_dir / "daily-article-topics.md"

    # 标点/空格写法不同
    relaxed = store.remember(
        "Daily article 选题已写过：章鱼、Oklo 天然核反应堆、鲨鱼比树古老",
        target="wiki",
        topic="daily-article-topics",
        replaces="Daily article 选题已写过章鱼和 Oklo天然核反应堆",
    )
    assert relaxed.ok and relaxed.changed and relaxed.removed
    text = page.read_text(encoding="utf-8")
    assert "鲨鱼比树古老" in text and text.count("Oklo") == 1

    # 用自己的话重述旧条目
    fuzzy = store.remember(
        "Daily article 选题已写过：章鱼、Oklo 天然核反应堆、鲨鱼比树古老、水熊虫",
        target="wiki",
        topic="daily-article-topics",
        replaces="Daily article 选题已写过这几个：章鱼、Oklo 天然核反应堆、鲨鱼比树古老",
    )
    assert fuzzy.ok and fuzzy.changed and fuzzy.removed
    text = page.read_text(encoding="utf-8")
    assert "水熊虫" in text and text.count("鲨鱼比树古老") == 1

    # 完全不相关时仍然拒绝，交互工具才能提示模型改正
    miss = store.remember(
        "另一条事实",
        target="wiki",
        topic="daily-article-topics",
        replaces="这条旧条目在这个页面里根本不存在",
    )
    assert not miss.ok and "未找到要替换的旧内容" in miss.message


def test_consolidator_appends_when_replaces_misses(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(home, "sess_C", [{"role": "user", "content": "文章控制在 500 字以内"}])
    provider = _StaticProvider(
        '[{"text": "冷知识文章正文控制在 500 字以内", "target": "wiki", '
        '"topic": "daily-article-cold-knowledge", "lifespan": "durable", '
        '"replaces": "原文里并不存在的旧条目"}]'
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())

    assert report.written == 1 and report.cursor_advanced and not report.failed
    page = learned / "memory" / "wiki" / "daily-article-cold-knowledge.md"
    assert "500 字以内" in page.read_text(encoding="utf-8")


def test_consolidator_prompt_lists_wiki_entries(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    MemoryStore(learned).remember("已写过：章鱼", target="wiki", topic="daily-article-topics")

    prompt = Consolidator(learned, home=home, provider=_StaticProvider("[]"))._prompt(
        [SessionBatch("sess_A", 2, 0)]
    )
    assert "现有 wiki 条目" in prompt
    assert "daily-article-topics" in prompt and "已写过：章鱼" in prompt


def test_compose_sections_drops_low_priority_with_marker():
    text = compose_sections(
        [
            Section("system", "S" * 100, priority=100, hard=True),
            Section("memory", "M" * 100, priority=70),
            Section("skills", "K" * 100, priority=50, cap=100, allow_partial=True),
        ],
        budget=160,
    )
    assert "S" * 100 in text
    assert "M" * 100 not in text
    assert "已省略" in text and "本轮省略：memory" in text


def test_spill_tool_result_keeps_preview_and_index(tmp_path):
    payload = "x" * 5000
    files_dir = tmp_path / "files"
    preview, path = spill_tool_result(
        payload, files_dir, cap=100, tool="web_search"
    )
    assert path is not None and path.name.startswith("tool-web_search-")
    assert path is not None and path.read_text(encoding="utf-8") == payload
    assert "已落盘" in preview and len(preview) < len(payload)
    index = (files_dir / "index.txt").read_text(encoding="utf-8")
    assert path.name in index and "web_search" in index and "5000 字符" in index

    # 相同内容重复落盘不重复记索引
    again, same_path = spill_tool_result(
        payload, files_dir, cap=100, tool="web_search"
    )
    assert same_path == path and "已落盘" in again
    assert (files_dir / "index.txt").read_text(encoding="utf-8").count(path.name) == 1

    small, none = spill_tool_result("ok", files_dir, cap=100)
    assert small == "ok" and none is None


def test_consolidator_prompt_lists_stale_entries(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.resident_path.parent.mkdir(parents=True, exist_ok=True)
    past = date.today() - timedelta(days=200)
    store.resident_path.write_text(
        "- " + annotate("飞书接口为 v1", "durable", now=past) + "\n", encoding="utf-8"
    )

    prompt = Consolidator(learned, home=home, provider=_StaticProvider("[]"))._prompt(
        [SessionBatch("sess_A", 2, 0)]
    )
    assert "待复核条目" in prompt and "飞书接口为 v1" in prompt


def _seed_large_memory_prompt(store: MemoryStore, learned: Path) -> list[str]:
    past = date.today() - timedelta(days=200)
    resident = [f"- 常驻条目 {index} " + "居" * 60 for index in range(30)]
    stale = [
        "- " + annotate(f"复核条目 {index} 已过期待确认", "durable", now=past)
        for index in range(30)
    ]
    store.resident_path.parent.mkdir(parents=True, exist_ok=True)
    store.resident_path.write_text(
        "\n".join(resident + stale) + "\n", encoding="utf-8"
    )
    for index in range(30):
        skill = learned / "skills" / f"flow-{index}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            f"---\nname: flow-{index}\ndescription: 流程描述{index} " + "技" * 80 + "\n---\n",
            encoding="utf-8",
        )
    for index in range(20):
        store.remember(
            f"wiki 知识 {index} " + "知" * 80,
            target="wiki",
            topic=f"topic-{index}",
            lifespan="durable",
        )
    return [line[2:] for line in resident] + [
        f"复核条目 {index} 已过期待确认" for index in range(30)
    ]


def test_consolidator_aux_prompt_bounds_sections_without_silent_drops(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    _seed_large_memory_prompt(store, learned)
    consolidator = Consolidator(learned, home=home, provider=_StaticProvider("[]"))
    aux = consolidator._aux_prompt_text(1200)
    assert len(aux) <= 1200
    for heading in ("现有常驻记忆", "已有技能", "现有 wiki 条目", "待复核条目"):
        assert heading in aux
    assert "本轮省略" not in aux  # 每个非空区块都要露脸，不能整段消失
    assert "常驻记忆共" in aux and "待复核条目共" in aux and "wiki 条目共" in aux
    assert "未展示" in aux and "另有" in aux


def test_consolidator_prompt_shows_all_resident_and_every_section(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    expected = _seed_large_memory_prompt(store, learned)
    consolidator = Consolidator(learned, home=home, provider=_StaticProvider("[]"))
    prompt = consolidator._prompt([])
    assert len(prompt) <= consolidator._total_prompt_budget()
    for heading in ("现有常驻记忆", "已有技能", "现有 wiki 条目", "待复核条目"):
        assert heading in prompt
    # 常驻与待复核条目在默认预算下应完整展示，不能被静默截掉
    for item in expected:
        assert item in prompt
    assert "常驻记忆共" not in prompt and "待复核条目共" not in prompt
    assert "wiki 知识 0" in prompt and "flow-0" in prompt
    assert "本轮省略" not in prompt

    truncated = consolidator._prompt([], blocks=["甲" * 20_000])
    assert len(truncated) <= consolidator._total_prompt_budget()
    assert "会话摘录超出本次提示词预算，已截断" in truncated


def test_restore_snapshot_previews_before_writing(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文")
    Consolidator(learned, home=home, provider=_StaticProvider("[]"))._snapshot()
    store.remember("用户偏好：回复用英文")

    preview = restore_snapshot(home, learned, dry_run=True)
    assert "strategy/memory.md" in preview
    assert "回复用英文" in store.resident_path.read_text(encoding="utf-8")

    restore_snapshot(home, learned)
    text = store.resident_path.read_text(encoding="utf-8")
    assert "回复用中文" in text and "回复用英文" not in text


def test_snapshot_read_failure_is_not_silently_skipped(tmp_path, monkeypatch):
    """快照读失败必须中止整理：跳过会让回滚把原文件当成「本轮新建」删掉。"""
    home = tmp_path / "home"
    learned = home / "learned"
    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文")
    target = store.resident_path.resolve()
    original = target.read_bytes()

    consolidator = Consolidator(learned, home=home, provider=_StaticProvider("[]"))
    real_read = Path.read_text

    def flaky(self, *args, **kwargs):
        if Path(self).resolve() == target:
            raise OSError("文件被占用")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky)
    with pytest.raises(OSError):
        consolidator._snapshot()
    assert target.read_bytes() == original


def test_provenance_and_key_conflict_replacement(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    first = store.remember(
        "用户偏好：回复用中文",
        key="pref.reply_language",
        verified_by="user",
        sources=("sess_1",),
        project_rev="abc123",
    )
    assert first.ok
    line = store.resident_path.read_text(encoding="utf-8").splitlines()[0]
    _, meta = split_meta(line)
    assert meta["verified_by"] == "user" and meta["key"] == "pref.reply_language"
    assert meta["source_sessions"] == "sess_1" and meta["project_rev"] == "abc123"

    replaced = store.remember("用户偏好：回复用英文", key="pref.reply_language")
    assert replaced.ok and replaced.changed
    text = store.resident_path.read_text(encoding="utf-8")
    assert "回复用英文" in text and "回复用中文" not in text

    archived = list((learned / "memory" / "wiki" / "archive").glob("*.md"))
    assert archived and "回复用中文" in archived[0].read_text(encoding="utf-8")


def test_skill_write_and_dedup(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    receipt = store.remember_skill(
        "deploy-flow", "发布流程", ["跑测试", "构建", "部署"]
    )
    assert receipt.ok and receipt.path == "skills/deploy-flow/SKILL.md"
    text = store.skill_path("deploy-flow").read_text(encoding="utf-8")
    assert 'description: "发布流程"' in text and "1. 跑测试" in text

    again = store.remember_skill("deploy-flow", "发布流程", ["跑测试", "构建", "部署"])
    assert again.ok and not again.changed


def test_skill_description_with_yaml_specials_stays_indexable(tmp_path):
    """描述里的 ``: ``/`` #``/引号必须转义，否则技能整篇进不了索引或被截断。"""
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    description = "拉行情并出图：先看 #1 说明，再按步骤跑"
    receipt = store.remember_skill("quote-skill", description, ["拉数据", "画图"])
    assert receipt.ok

    index = SkillIndex()
    index.add_root(learned / "skills", origin="learned", priority=10)
    meta = index.get("quote-skill")
    assert meta is not None, index.warnings
    assert meta.description == description


def test_consolidator_new_skill_waits_for_approval(tmp_path):
    # 新语义：consolidator 新建技能一律走 pending 审批，不自动落盘晋升
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(home, "sess_S", [{"role": "user", "content": "以后按这个流程部署"}])
    provider = _StaticProvider(
        '[{"text": "发布流程", "target": "skill", "topic": "deploy-flow", '
        '"steps": ["跑测试", "构建", "部署"]}]'
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())
    assert report.pending == 1 and report.written == 0 and report.cursor_advanced
    assert not (learned / "skills" / "deploy-flow" / "SKILL.md").exists()
    pending = list((home / "memory" / "staging" / "pending-skills").glob("*.md"))
    assert pending and "跑测试" in pending[0].read_text(encoding="utf-8")


def test_memory_package_imports_standalone(repo_root):
    env = dict(os.environ, PYTHONPATH=str(repo_root / "src"))
    result = subprocess.run(
        [sys.executable, "-c", "import markbot.memory"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr


def test_load_cursor_tolerates_bad_values(tmp_path):
    home = tmp_path / "home"
    path = home / "memory" / "cursor.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"consumed": {"s": {"messages": "x", "compactions": null}}}', encoding="utf-8"
    )
    assert load_cursor(home).consumed == {"s": {"messages": 0, "compactions": 0}}

    path.write_text("[]", encoding="utf-8")
    assert load_cursor(home).consumed == {}


def test_consolidator_invalid_json_keeps_cursor(tmp_path):
    home = tmp_path / "home"
    _write_session(home, "sess_J", [{"role": "user", "content": "以后回复用中文"}])
    report = asyncio.run(
        Consolidator(home / "learned", home=home, provider=_StaticProvider("not json")).run()
    )

    assert report.incomplete and not report.cursor_advanced
    assert not (home / "memory" / "cursor.json").exists()


def test_parse_candidates_tolerates_prose_brackets():
    cases = [
        '说明[可选]：\n[{"text": "以后用中文", "target": "memory"}]',
        '[{"text": "以后用中文", "target": "memory"}]\n[完成]',
        '```json\n[{"text": "以后用中文", "target": "memory"}]\n```',
        '结果如下：\n```json\n[{"text": "以后用中文", "target": "memory"}]\n```\n以上',
    ]
    for text in cases:
        parsed = _parse_candidates(text)
        assert parsed and parsed[0]["text"] == "以后用中文", text
    assert _parse_candidates("不是 JSON") is None
    assert _parse_candidates('{"candidates": [{"text": "x", "target": "memory"}]}')[0][
        "text"
    ] == "x"


def test_parse_candidates_prefers_candidate_array_over_incidental_brackets():
    cases = [
        '说明[1]：\n[{"text": "以后用中文", "target": "memory"}]',
        '备注 [1] 后 [{"text": "以后用中文", "target": "memory"}]',
        '[] 然后 [{"text": "以后用中文", "target": "memory"}]',
        '说明[1] [{"text": "以后用中文", "target": "memory"}, {"foo": 1}]',
    ]
    for text in cases:
        parsed = _parse_candidates(text)
        assert parsed and parsed[0]["text"] == "以后用中文", text
    # 只有空数组才是"没有候选"
    assert _parse_candidates("[]") == []
    assert _parse_candidates("说明[1] []") == []


def test_parse_candidates_repairs_trailing_comma_and_keeps_string_content():
    text = '[{"text": "看到,]这样的说明", "target": "memory",},]'
    parsed = _parse_candidates(text)
    assert parsed and parsed[0]["text"] == "看到,]这样的说明"


def test_consolidator_parse_failure_poison_after_max_attempts(tmp_path):
    home = tmp_path / "home"
    _write_session(home, "sess_P", [{"role": "user", "content": "以后回复用中文"}])
    provider = _StaticProvider("不是 JSON，密钥 " + SECRET)
    consolidator = Consolidator(
        home / "learned", home=home, provider=provider, max_write_attempts=2
    )

    first = asyncio.run(consolidator.run())
    assert first.incomplete and not first.poisoned and not first.cursor_advanced
    assert not (home / "memory" / "cursor.json").exists()
    assert not list((home / "memory" / "staging").glob("poison-*-parse.json"))

    second = asyncio.run(consolidator.run())
    assert second.poisoned and second.cursor_advanced and second.incomplete
    assert (home / "memory" / "cursor.json").exists()
    poison = list((home / "memory" / "staging").glob("poison-*-parse.json"))
    assert len(poison) == 1
    text = poison[0].read_text(encoding="utf-8")
    assert SECRET not in text
    payload = json.loads(text)
    assert payload["kind"] == "parse" and "不是 JSON" in payload["raw_output"]

    third = asyncio.run(consolidator.run())
    assert third.no_input


class _RoutingProvider:
    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.payloads: list[dict] = []
        self.name = "routing"

    async def complete(self, payload):
        self.payloads.append(payload)
        content = payload["messages"][0]["content"]
        for key, reply in self.replies.items():
            if key in content:
                return ModelReply(text=reply)
        return ModelReply(text="[]")


def test_consolidator_partial_parse_failure_keeps_other_groups(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(
        home, "sess_GOOD", [{"role": "user", "content": "记住：回复用中文 " + "甲" * 120}]
    )
    _write_session(
        home, "sess_BAD", [{"role": "user", "content": "坏会话内容 " + "乙" * 120}]
    )
    provider = _RoutingProvider(
        {
            "sess_GOOD": '[{"text": "用户偏好：回复用中文", "target": "memory"}]',
            "sess_BAD": "不是 JSON",
        }
    )
    consolidator = Consolidator(
        learned,
        home=home,
        provider=provider,
        excerpt_chars=200,
        max_write_attempts=2,
    )

    first = asyncio.run(consolidator.run())
    assert first.written == 1 and first.incomplete and not first.poisoned
    assert "用户偏好：回复用中文" in (learned / "strategy" / "memory.md").read_text(
        encoding="utf-8"
    )
    cursor = load_cursor(home)
    assert "sess_GOOD" in cursor.consumed and "sess_BAD" not in cursor.consumed
    # 原始输出在第一次失败就落盘，便于定位模型到底回了什么
    diagnostics = list((home / "memory" / "staging").glob("parse-error-*.json"))
    assert diagnostics and "不是 JSON" in diagnostics[0].read_text(encoding="utf-8")
    # 整理调用显式固定 temperature=0
    assert provider.payloads and all(p.get("temperature") == 0 for p in provider.payloads)

    # 新会话到来不应把失败计数重置为 1：sess_BAD 第二次失败即达上限落毒丸
    _write_session(home, "sess_NEW", [{"role": "user", "content": "新会话 " + "丙" * 120}])
    second = asyncio.run(consolidator.run())
    assert second.poisoned and second.cursor_advanced
    cursor = load_cursor(home)
    assert {"sess_GOOD", "sess_BAD", "sess_NEW"} <= set(cursor.consumed)
    poison = list((home / "memory" / "staging").glob("poison-*-parse.json"))
    assert len(poison) == 1
    payload = json.loads(poison[0].read_text(encoding="utf-8"))
    assert payload["kind"] == "parse" and "不是 JSON" in payload["raw_output"]

    third = asyncio.run(consolidator.run())
    assert third.no_input


def test_consolidator_rollback_removes_new_skill(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(home, "sess_K", [{"role": "user", "content": "记住流程和密钥"}])
    provider = _StaticProvider(
        '[{"text": "部署流程", "target": "skill", "topic": "deploy", '
        '"steps": ["构建", "发布"]},'
        ' {"text": "' + SECRET + '", "target": "memory", "lifespan": "durable"}]'
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())

    assert report.failed == 0 and report.rejected_invalid == 1
    assert report.written == 0 and report.changed == [] and report.pending == 1
    assert not (learned / "skills" / "deploy" / "SKILL.md").exists()


def test_consolidator_ignores_non_list_steps(tmp_path):
    home = tmp_path / "home"
    learned = home / "learned"
    _write_session(home, "sess_L", [{"role": "user", "content": "记住流程"}])
    provider = _StaticProvider(
        '[{"text": "部署流程", "target": "skill", "topic": "deploy", "steps": "构建; 发布"}]'
    )
    report = asyncio.run(Consolidator(learned, home=home, provider=provider).run())

    assert report.written == 1
    assert not (learned / "skills" / "deploy" / "SKILL.md").exists()
    assert "部署流程" in (learned / "memory" / "wiki" / "deploy.md").read_text(encoding="utf-8")
