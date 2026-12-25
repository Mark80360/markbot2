"""C 线 forget 补清：全部副本面种入后断言全清或 remaining 如实。"""

from __future__ import annotations

import json

from markbot.memory.store import MemoryStore

NEEDLE = "紫色河马"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed_copies(home, store):
    store.remember(f"秘密口令是{NEEDLE}")
    store.remember(f"{NEEDLE}的饲养方法：每天喂胡萝卜", target="wiki", topic="河马饲养")
    store.remember("无关的正常记忆：回复用中文")
    _write(home / "learned" / "memory" / "wiki" / "archive" / "superseded-2026-01.md",
           f"- 旧条目提到{NEEDLE}\n- 保留行\n")
    _write(home / "learned" / "skills" / "feed-hippo" / "SKILL.md",
           f"---\nname: feed-hippo\ndescription: 喂{NEEDLE}\n---\n\n# 喂养\n\n1. 喂胡萝卜\n")
    _write(home / "learned" / "tool_notes" / "misc.md", f"- 工具备注提到{NEEDLE}\n- 保留备注\n")
    _write(home / "learned" / "strategy" / "guardrails.md", f"不要提{NEEDLE}\n保留规则\n")
    _write(home / "optimizer" / "runs" / "run1" / "candidate.md", f"候选含{NEEDLE}\n")
    _write(home / "optimizer" / "rejected" / "run0-memory" / "strategy" / "memory.md",
           f"- {NEEDLE}副本\n")
    _write(home / "optimizer" / "pending" / "run2-skills" / "skills" / "x" / "SKILL.md",
           f"# {NEEDLE}技能\n")
    _write(home / "optimizer" / "runs" / "run1" / "report.json",
           json.dumps({"note": f"含{NEEDLE}", "keep": 1}, ensure_ascii=False))
    _write(home / "logs" / "interaction" / "2026-12-22.md",
           f"用户说{NEEDLE}\n正常日志行\n")
    _write(home / "logs" / "runtime" / "2026-12-22.md", f"运行时提到{NEEDLE}\n")
    _write(home / "cron" / "runs" / "job1" / "run1.json",
           json.dumps({"response": f"结果含{NEEDLE}", "ok": True}, ensure_ascii=False))
    _write(home / "memory" / "staging" / "plan-1.json",
           json.dumps({"candidates": [{"text": f"候选{NEEDLE}"}]}, ensure_ascii=False))
    _write(home / "memory" / "snapshots" / "snap1" / "learned" / "strategy" / "memory.md",
           f"- {NEEDLE}快照\n")
    _write(home / "snapshots" / "snap2" / "learned" / "strategy" / "memory.md",
           f"- {NEEDLE}优化器快照\n")
    jobs = {"jobs": [{
        "id": "job1",
        "prompt": "每天汇总新闻",
        "tips": f"上次提到{NEEDLE}要小心\n保留的经验行",
    }]}
    _write(home / "cron" / "jobs.json", json.dumps(jobs, ensure_ascii=False))


def test_forget_clears_all_copy_surfaces(tmp_path):
    home = tmp_path / "home"
    store = MemoryStore(home / "learned")
    _seed_copies(home, store)
    assert store.search(NEEDLE)  # 先建缓存与 usage

    receipt = store.forget(text=NEEDLE)
    assert receipt.ok and receipt.verified and receipt.remaining == [], receipt
    assert receipt.changed and len(receipt.removed) >= 10

    leftovers = [
        str(path.relative_to(home))
        for path in home.rglob("*")
        if path.is_file() and NEEDLE in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert leftovers == []
    # 无关内容保留
    assert "回复用中文" in store.resident_path.read_text(encoding="utf-8")
    jobs = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    assert jobs["jobs"][0]["prompt"] == "每天汇总新闻"
    assert jobs["jobs"][0]["tips"] == "保留的经验行"
    assert store.search(NEEDLE) == []


def test_forget_remaining_honest_for_sessions_and_job_prompt(tmp_path):
    home = tmp_path / "home"
    store = MemoryStore(home / "learned")
    _seed_copies(home, store)
    _write(home / "sessions" / "sess_A" / "events.jsonl",
           json.dumps({"role": "user", "content": f"记住{NEEDLE}"}, ensure_ascii=False) + "\n")
    jobs = {"jobs": [{"id": "job1", "prompt": f"每天汇报{NEEDLE}情况", "tips": ""}]}
    _write(home / "cron" / "jobs.json", json.dumps(jobs, ensure_ascii=False))

    receipt = store.forget(text=NEEDLE)
    assert not receipt.ok and not receipt.verified
    assert not receipt.archive_only  # 还有 cron 任务正文残留，不只是归档
    assert any(item.startswith("sessions/") for item in receipt.remaining)
    assert any("cron/jobs.json" in item for item in receipt.remaining)
    # 可删面仍然真删了
    assert NEEDLE not in store.resident_path.read_text(encoding="utf-8")
    assert store.search(NEEDLE) == []
