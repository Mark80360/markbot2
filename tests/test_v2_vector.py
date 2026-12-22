"""C 线向量混合检索：opt-in、弱命中触发、RRF、降级、forget 同步删。

隐私：开启后记忆正文与查询文本会发往 embedding endpoint；本文件用
注入的假 client，不发真实请求。索引只存向量+哈希 id+路径，不存原文。
"""

from __future__ import annotations

import json

from markbot.memory.store import MemoryStore


class FakeEmbedder:
    """关键词语义向量：猫/喵/宠物同向，狗另一向，其余正交弱向量。"""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embedding endpoint down")
        vectors = []
        for text in texts:
            if any(word in text for word in ("猫", "喵", "宠物")):
                vectors.append([1.0, 0.0, 0.0])
            elif "狗" in text:
                vectors.append([0.0, 1.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return vectors


def _config(**overrides):
    memory = {
        "embedding_enabled": True,
        "embedding_endpoint": "https://example.invalid/v1",
        "embedding_model": "fake-embed",
        "vector_weak_threshold": 1.0,
    }
    memory.update(overrides)
    return {"memory": memory}


def test_vector_default_off_no_files_no_calls(tmp_path):
    learned = tmp_path / "learned"
    embedder = FakeEmbedder()
    store = MemoryStore(learned, embedding_client=embedder)  # 无配置
    store.remember("家里养了一只猫，名字叫团团", target="wiki", topic="宠物")
    hits = store.search("喵星人")
    assert embedder.calls == []
    assert not (tmp_path / "vector_index").exists()
    assert hits == []  # 与纯 FTS 行为一致


def test_vector_weak_hit_triggers_and_finds_semantic_match(tmp_path):
    learned = tmp_path / "learned"
    embedder = FakeEmbedder()
    store = MemoryStore(learned, config=_config(), embedding_client=embedder)
    store.remember("家里养了一只猫，名字叫团团", target="wiki", topic="宠物")
    store.remember("邻居家的狗很吵", target="wiki", topic="邻居")
    hits = store.search("喵星人")  # FTS 零命中，触发向量
    assert hits and "团团" in hits[0]["text"]
    assert hits[0].get("vector") is True
    assert embedder.calls  # 建索引 + 查询各调过


def test_vector_strong_fts_hit_skips_embedding(tmp_path):
    learned = tmp_path / "learned"
    embedder = FakeEmbedder()
    store = MemoryStore(
        learned,
        config=_config(vector_weak_threshold=0.1),
        embedding_client=embedder,
    )
    store.remember("部署流程：蓝绿发布，失败自动回滚", target="wiki", topic="部署指南")
    hits = store.search("部署指南 蓝绿发布 回滚")
    assert hits and hits[0]["title"] == "部署指南"
    assert embedder.calls == []  # 强命中省成本


def test_vector_failure_degrades_to_fts(tmp_path):
    learned = tmp_path / "learned"
    embedder = FakeEmbedder(fail=True)
    store = MemoryStore(learned, config=_config(), embedding_client=embedder)
    store.remember("部署时顺带检查日志", target="wiki", topic="杂记")
    hits = store.search("部署")  # 弱命中触发向量但失败，不报错
    assert hits and "部署" in hits[0]["text"]


def test_vector_index_stores_no_plaintext_and_forget_deletes(tmp_path):
    learned = tmp_path / "learned"
    embedder = FakeEmbedder()
    store = MemoryStore(learned, config=_config(), embedding_client=embedder)
    store.remember("紫色河马是家里猫的玩具", target="wiki", topic="宠物玩具")
    assert store.search("喵星人")
    index_path = tmp_path / "vector_index" / "index.json"
    raw = index_path.read_text(encoding="utf-8")
    assert "紫色河马" not in raw and "玩具" not in raw  # 无原文，靠构造免疫
    entries = json.loads(raw)["entries"]
    assert entries
    for entry in entries.values():
        assert set(entry) <= {"path", "line", "kind", "hash", "vector"}

    receipt = store.forget(text="紫色河马")
    assert receipt.ok and receipt.verified
    assert "vector_index/index.json" in receipt.removed
    assert json.loads(index_path.read_text(encoding="utf-8"))["entries"] == {}
    assert store.search("喵星人") == []


def test_embedding_api_key_env_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("MB2_EMBED_KEY", "test-key-value")
    store = MemoryStore(
        tmp_path / "learned",
        config=_config(embedding_api_key="env:MB2_EMBED_KEY"),
        embedding_client=FakeEmbedder(),
    )
    assert store._embedding_settings()["api_key"] == "test-key-value"


def test_vector_nested_embedding_config(tmp_path):
    """A 线嵌套表 memory.embedding.* 同样可启用。"""
    embedder = FakeEmbedder()
    store = MemoryStore(
        tmp_path / "learned",
        config={"memory": {"embedding": {
            "enabled": True, "endpoint": "https://example.invalid/v1",
            "model": "fake-embed", "api_key": "", "batch_size": 2,
        }}},
        embedding_client=embedder,
    )
    store.remember("家里养了一只猫，名字叫团团", target="wiki", topic="宠物")
    hits = store.search("喵星人")
    assert hits and "团团" in hits[0]["text"]
