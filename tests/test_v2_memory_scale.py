"""C 线检索规模：stamp 缓存、分词一遍、journal 限窗、异步入口。

500 页合成语料实测（本机 4 核 x86_64 / Python 3.12，页均 ~2.9k 字符，
5 查询 × 3 轮）：改前中位 2617ms/查，改后中位 40ms/查（约 65 倍）。
本文件用较小语料做行为断言，避免 CI 耗时与抖动。
"""

from __future__ import annotations

import asyncio
import json
import os
import time

from markbot.memory import store as store_module
from markbot.memory.journal import Journal
from markbot.memory.store import MemoryStore


def _seed_pages(learned, count=60):
    wiki = learned / "memory" / "wiki"
    wiki.mkdir(parents=True)
    for index in range(count):
        lines = [f"# 主题{index}", ""]
        for row in range(20):
            lines.append(f"- 记录{index}-{row}：部署与缓存的中文说明文字，关键词 alpha{index}")
        (wiki / f"page-{index:03d}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_corpus_cache_reused_across_store_instances(tmp_path, monkeypatch):
    learned = tmp_path / "learned"
    _seed_pages(learned)
    assert MemoryStore(learned).search("部署缓存")

    # handler 每次新建 MemoryStore：模块级 stamp 缓存命中时不再读盘建 docs
    def boom(self, scope):  # noqa: ARG001
        raise AssertionError("缓存未命中，重复建语料")

    monkeypatch.setattr(MemoryStore, "_search_docs", boom)
    hits = MemoryStore(learned).search("部署缓存")
    assert hits

    # 分词只做查询侧：缓存命中时不对全语料重新分词
    calls = []
    original = store_module._search_tokens

    def counting(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(store_module, "_search_tokens", counting)
    MemoryStore(learned).search("部署缓存")
    assert len(calls) <= 3


def test_cache_invalidates_on_file_change_and_forget(tmp_path):
    learned = tmp_path / "learned"
    _seed_pages(learned, count=5)
    store = MemoryStore(learned)
    assert store.search("部署")
    assert store.search("紫色河马") == []

    page = learned / "memory" / "wiki" / "page-000.md"
    page.write_text(page.read_text(encoding="utf-8") + "- 紫色河马是吉祥物\n", encoding="utf-8")
    assert store.search("紫色河马")  # stamp 变化自动失效

    receipt = store.forget(text="紫色河马")
    assert receipt.ok and receipt.verified
    assert store.search("紫色河马") == []  # 内存缓存不残留原文


def test_cached_search_is_much_faster_than_cold(tmp_path):
    learned = tmp_path / "learned"
    _seed_pages(learned, count=120)
    store = MemoryStore(learned)
    start = time.perf_counter()
    store.search("部署缓存 alpha7")
    cold = time.perf_counter() - start
    start = time.perf_counter()
    for _ in range(5):
        store.search("部署缓存 alpha7")
    warm = (time.perf_counter() - start) / 5
    assert warm < cold / 3


def _write_session(home, session_id, text, *, age_days=0):
    directory = home / "sessions" / session_id
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text("{}", encoding="utf-8")
    (directory / "trajectory.jsonl").write_text(
        json.dumps({"role": "user", "content": text}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    stamp = time.time() - age_days * 86400
    os.utime(directory, (stamp, stamp))


def test_journal_search_window_by_sessions_and_days(tmp_path):
    home = tmp_path / "home"
    _write_session(home, "sess_new", "部署失败需要重试", age_days=0)
    _write_session(home, "sess_mid", "部署失败需要重试", age_days=1)
    _write_session(home, "sess_old", "部署失败需要重试", age_days=400)

    journal = Journal(home, config={"memory": {"journal_max_sessions": 1,
                                                "journal_max_days": 30}})
    hits = journal.search("重试", limit=10)
    assert [hit.session_id for hit in hits] == ["sess_new"]

    # 调用参数可覆盖；0 表示不限
    hits = journal.search("重试", limit=10, max_sessions=0, max_days=0)
    assert {hit.session_id for hit in hits} == {"sess_new", "sess_mid", "sess_old"}

    # 整理器 scan_since 不受搜索窗口影响
    from markbot.memory.journal import Cursor

    batches = journal.scan_since(Cursor(), max_sessions=10)
    assert {batch.session_id for batch in batches} == {"sess_new", "sess_mid", "sess_old"}


def test_search_async_entrypoints(tmp_path):
    learned = tmp_path / "learned"
    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文")
    hits = asyncio.run(store.search_async("中文回复"))
    assert hits and hits[0]["kind"] == "resident"

    home = tmp_path / "home"
    _write_session(home, "sess_A", "部署飞书渠道失败")
    journal_hits = asyncio.run(Journal(home).search_async("飞书"))
    assert journal_hits and journal_hits[0].session_id == "sess_A"
