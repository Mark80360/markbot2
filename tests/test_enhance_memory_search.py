"""记忆混合检索：resident+wiki 同池排序、中文二元组、FTS5 BM25 与降级。

索引在内存现建、不落盘（learned/ 白名单不允许 .db，落盘索引还会含
forget 应真删除的原文），因此 forget 后搜不到即证明索引无残留。
"""

from __future__ import annotations

import json
import sqlite3

from markbot.memory import store as store_module
from markbot.memory.store import MemoryStore


def _store(tmp_path) -> MemoryStore:
    return MemoryStore(tmp_path / "learned")


def test_chinese_query_hits_resident_and_wiki_with_scores(tmp_path):
    store = _store(tmp_path)
    store.remember("用户偏好：回复用中文，简洁直接")
    store.remember("飞书渠道发送失败时重试两次，仍失败则告警", target="wiki", topic="飞书渠道")

    hits = store.search("中文回复")
    assert hits and hits[0]["kind"] == "resident"
    assert hits[0]["source"] == "memory"  # 旧返回结构兼容
    assert hits[0]["path"] == "strategy/memory.md"
    assert hits[0]["line"] >= 1
    assert "中文" in hits[0]["text"]
    assert hits[0]["score"] > 0

    wiki_hits = store.search("飞书重试")
    assert wiki_hits and wiki_hits[0]["kind"] == "wiki"
    assert wiki_hits[0]["source"] == "wiki"
    assert wiki_hits[0]["path"].startswith("memory/wiki/")
    assert wiki_hits[0]["title"] == "飞书渠道"
    assert wiki_hits[0]["score"] > 0

    # 只命中单个常用字不算命中，避免噪声
    assert store.search("不存在的关键词") == []
    # 单字查询仍有召回
    assert store.search("飞")
    # scope 过滤仍生效
    assert store.search("重试", scope="memory") == []
    assert all(hit["kind"] == "wiki" for hit in store.search("飞书", scope="wiki"))


def test_strong_wiki_match_not_crowded_out_by_weak_resident(tmp_path):
    store = _store(tmp_path)
    # 8 条弱常驻命中：旧实现常驻先占满 limit，wiki 根本进不来
    for index in range(8):
        store.remember(f"日常事项{index}：部署时顺带检查一下日志")
    store.remember(
        "部署流程：蓝绿发布，部署前备份数据库，部署后验证健康检查，部署失败自动回滚",
        target="wiki",
        topic="部署",
    )

    hits = store.search("部署", limit=5)
    assert len(hits) == 5
    assert hits[0]["kind"] == "wiki"
    assert hits[0]["score"] > hits[1]["score"]
    assert [hit["score"] for hit in hits] == sorted(
        (hit["score"] for hit in hits), reverse=True
    )
    # limit=1 时强 wiki 也不被弱常驻挤掉
    assert store.search("部署", limit=1)[0]["kind"] == "wiki"


def test_title_and_lifespan_weighting(tmp_path):
    store = _store(tmp_path)
    store.remember("先备份再发布，失败回滚", target="wiki", topic="部署指南")
    store.remember("部署指南里提到过这件事，仅此一句", target="wiki", topic="杂记")
    hits = store.search("部署指南")
    assert hits[0]["title"] == "部署指南"  # 标题命中权重高于正文提及

    # 同正文：permanent+新鲜 应排在 ephemeral+待复核 之前
    store.remember("缓存失效策略：写后删缓存", target="wiki", topic="缓存甲",
                   lifespan="permanent")
    store.remember("缓存失效策略：写后删缓存", target="wiki", topic="缓存乙",
                   lifespan="ephemeral")
    index_path = store.index_path
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for entry in index["entries"].values():
        if entry["title"] == "缓存乙":
            entry["review_after"] = "2020-01-01"
            entry["updated_at"] = "2020-01-01"
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    hits = store.search("缓存失效")
    titles = [hit["title"] for hit in hits]
    assert titles.index("缓存甲") < titles.index("缓存乙")


def test_forget_removes_from_search_and_leaves_no_index(tmp_path):
    store = _store(tmp_path)
    store.remember("秘密口令是紫色河马")
    store.remember("紫色河马的饲养方法：每天喂胡萝卜", target="wiki", topic="河马饲养")
    assert len(store.search("紫色河马")) == 2  # 先建一次索引

    assert store.forget(text="紫色河马").ok
    assert store.search("紫色河马") == []
    assert store.search("河马饲养") == []
    assert store.search("胡萝卜") == []

    # 索引不落盘：learned/ 下没有任何数据库文件，也没有原文残留
    learned = tmp_path / "learned"
    leftovers = [
        path
        for path in learned.rglob("*")
        if path.is_file() and path.suffix in {".db", ".sqlite", ".sqlite3"}
    ]
    assert leftovers == []
    for path in learned.rglob("*"):
        if path.is_file():
            assert "紫色河马" not in path.read_text(encoding="utf-8", errors="ignore")

    # forget 后重新写入立即可检索（索引以文件为真相，无过期缓存）
    store.remember("紫色河马是吉祥物")
    assert store.search("紫色河马")


def test_fallback_when_fts5_disabled(tmp_path, monkeypatch):
    store = _store(tmp_path)
    for index in range(8):
        store.remember(f"日常事项{index}：部署时顺带检查一下日志")
    store.remember(
        "部署流程：蓝绿发布，部署前备份，部署后验证，部署失败自动回滚",
        target="wiki",
        topic="部署",
    )
    store.remember("用户偏好：回复用中文")

    monkeypatch.setattr(store_module, "_FTS5_ENABLED", False)
    hits = store.search("部署", limit=5)
    assert hits[0]["kind"] == "wiki"  # 降级词频同池排序，强 wiki 仍居首
    assert store.search("中文回复")[0]["kind"] == "resident"
    assert store.search("不存在的关键词") == []


def test_fallback_when_fts5_unavailable(tmp_path, monkeypatch):
    store = _store(tmp_path)
    store.remember("飞书渠道发送失败时重试两次", target="wiki", topic="飞书渠道")

    def no_fts5(*args, **kwargs):
        raise sqlite3.OperationalError("no such module: fts5")

    monkeypatch.setattr(store_module.sqlite3, "connect", no_fts5)
    hits = store.search("飞书重试")
    assert hits and hits[0]["kind"] == "wiki"
    assert hits[0]["score"] > 0
