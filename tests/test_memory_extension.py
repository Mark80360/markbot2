from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from markbot.api.ui import NullUI
from markbot.extensions import memory
from markbot.kernel.config import PermissionConfig
from markbot.kernel.permissions import PermissionPolicy
from markbot.kernel.registry import StagedExtensionAPI
from markbot.kernel.runtime_view import SourceSet
from markbot.kernel.session import Session
from markbot.kernel.tools import KernelToolContext


class YesUI(NullUI):
    async def confirm(self, title: str, message: str) -> bool:
        return True


def _tools():
    source = SourceSet(name="builtin", origin="builtin")
    api = StagedExtensionAPI("memory", source=source, ui=NullUI())
    memory.setup(api)
    api.commit()
    return {tool.name: tool for tool in source.tools}


def _ctx(
    tmp_path: Path,
    *,
    learned: Path | None = None,
    ui=None,
    profile: str = "trusted",
) -> KernelToolContext:
    runtime = SimpleNamespace(learned_dir=learned)
    return KernelToolContext(
        session=Session("记忆测试", runtime=runtime if learned else None),
        policy=PermissionPolicy(PermissionConfig(profile=profile), root=tmp_path),
        ui=ui,
    )


def _call(tool, ctx, **kwargs):
    return asyncio.run(tool.handler(ctx, tool.params(**kwargs)))


def test_memory_tools_require_learned_dir(tmp_path):
    tools = _tools()
    ctx = _ctx(tmp_path)
    calls = {
        "memory_remember": {"text": "x"},
        "memory_search": {"query": "x"},
        "memory_forget": {"text": "x"},
        "memory_status": {},
        "memory_read": {"topic": "x"},
    }
    for name, kwargs in calls.items():
        result = _call(tools[name], ctx, **kwargs)
        assert result.is_error
        assert "没有长期记忆目录" in result.content


def test_memory_off_blocks_reads_and_writes(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned)
    ctx.session.metadata["memory"] = "off"

    assert _call(tools["memory_remember"], ctx, text="x").is_error
    assert _call(tools["memory_search"], ctx, query="x").is_error
    assert _call(tools["memory_forget"], ctx, text="x").is_error


def test_remember_search_status_and_duplicates(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned)

    written = _call(tools["memory_remember"], ctx, text="用户喜欢简洁回答")
    assert not written.is_error
    assert "已写入" in written.content
    assert (learned / written.details["path"]).exists()

    duplicate = _call(tools["memory_remember"], ctx, text="用户喜欢简洁回答")
    assert not duplicate.is_error
    assert "无变化" in duplicate.content

    wiki = _call(
        tools["memory_remember"], ctx, text="部署使用蓝绿发布", target="wiki", topic="发布"
    )
    assert not wiki.is_error
    assert (learned / wiki.details["path"]).exists()

    skill = _call(
        tools["memory_remember"],
        ctx,
        text="部署流程",
        target="skill",
        topic="deploy",
        steps=["构建", "发布"],
    )
    assert not skill.is_error

    found = _call(tools["memory_search"], ctx, query="简洁")
    assert "用户喜欢简洁回答" in found.content
    assert found.details["hits"][0]["source"] == "memory"

    empty = _call(tools["memory_search"], ctx, query="不存在的关键词")
    assert "未找到匹配" in empty.content

    status = _call(tools["memory_status"], ctx)
    assert "常驻记忆" in status.content
    assert status.details["resident"]["chars"] > 0

    # 整页读取：memory_search 只给片段，memory_read 才能拿到全文
    page = _call(tools["memory_read"], ctx, topic="发布")
    assert not page.is_error
    assert "蓝绿发布" in page.content
    resident = _call(tools["memory_read"], ctx, topic="")
    assert "用户喜欢简洁回答" in resident.content
    assert _call(tools["memory_read"], ctx, topic="没有这一页").is_error


def test_remember_skill_requires_topic_and_steps(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned)

    no_topic = _call(tools["memory_remember"], ctx, text="x", target="skill")
    assert no_topic.is_error
    assert "需要 topic" in no_topic.content

    no_steps = _call(tools["memory_remember"], ctx, text="x", target="skill", topic="demo")
    assert no_steps.is_error
    assert "需要 steps" in no_steps.content


def test_replacing_memory_requires_confirmation(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    deny_ctx = _ctx(tmp_path, learned=learned)
    _call(tools["memory_remember"], deny_ctx, text="旧偏好")

    denied = _call(
        tools["memory_remember"], deny_ctx, text="新偏好", replaces="旧偏好"
    )
    assert not denied.is_error
    assert "未确认" in denied.content
    assert denied.details["verified"] is False
    assert denied.details["written"] == []

    yes_ctx = _ctx(tmp_path, learned=learned, ui=YesUI())
    replaced = _call(
        tools["memory_remember"], yes_ctx, text="新偏好", replaces="旧偏好"
    )
    assert not replaced.is_error
    assert "替换 1 条旧内容" in replaced.content


def test_forget_memory_and_wiki_page(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned)

    _call(tools["memory_remember"], ctx, text="临时偏好")
    forgotten = _call(tools["memory_forget"], ctx, text="临时偏好")
    assert not forgotten.is_error
    assert "已从" in forgotten.content

    missing = _call(tools["memory_forget"], ctx, text="临时偏好")
    assert "未找到" in missing.content

    _call(tools["memory_remember"], ctx, text="知识", target="wiki", topic="部署")
    denied = _call(tools["memory_forget"], ctx, topic="部署")
    assert denied.is_error
    assert "用户未确认" in denied.content

    yes_ctx = _ctx(tmp_path, learned=learned, ui=YesUI())
    removed = _call(tools["memory_forget"], yes_ctx, topic="部署")
    assert not removed.is_error


def test_forget_archive_only_is_not_tool_error(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")

    wiki = _call(
        tools["memory_remember"], ctx, text="部署使用蓝绿发布", target="wiki", topic="部署"
    )
    page = learned / wiki.details["path"]
    assert page.exists()
    archive = tmp_path / "sessions" / "sess_old" / "events.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text(
        json.dumps({"content": "之前讨论过部署细节"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    forgotten = _call(tools["memory_forget"], ctx, topic="部署")

    assert not forgotten.is_error, forgotten.content
    assert forgotten.details["archive_only"] is True
    assert forgotten.details["changed"] is True
    assert "已从长期记忆删除" in forgotten.content
    assert "无需重试" in forgotten.content
    assert "session 归档" in forgotten.content
    assert not page.exists()


def test_forget_archive_only_missing_topic_is_not_error(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")
    archive = tmp_path / "sessions" / "sess_old" / "events.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text('{"content":"提到幽灵主题"}\n', encoding="utf-8")

    forgotten = _call(tools["memory_forget"], ctx, topic="幽灵主题")

    assert not forgotten.is_error, forgotten.content
    assert forgotten.details["archive_only"] is True
    assert forgotten.details["changed"] is False
    assert "没有找到可删除" in forgotten.content
    assert "无需重试" in forgotten.content


def test_forget_non_archive_residual_keeps_error(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")
    _call(tools["memory_remember"], ctx, text="部署使用蓝绿发布", target="wiki", topic="部署")
    archive = tmp_path / "sessions" / "sess_old" / "events.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text('{"content":"之前讨论过部署细节"}\n', encoding="utf-8")
    cron = tmp_path / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text(
        json.dumps(
            {"jobs": [{"id": "job1", "prompt": "每天汇报部署情况", "tips": ""}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 这里验证的是 text 清理模式：cron 任务定义不可删，残留应如实报错。
    forgotten = _call(tools["memory_forget"], ctx, text="部署")

    # cron 任务定义不是归档，属于需要用户处理的残留，仍应报错提示。
    assert forgotten.is_error
    assert forgotten.details["archive_only"] is False
    assert "session archive" in forgotten.content
    assert any("cron/jobs.json" in item for item in forgotten.details["remaining"])


def test_unrestricted_profile_skips_memory_confirmation(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")

    _call(tools["memory_remember"], ctx, text="旧偏好")
    replaced = _call(
        tools["memory_remember"], ctx, text="新偏好", replaces="旧偏好"
    )
    assert not replaced.is_error, replaced.content
    assert "替换 1 条旧内容" in replaced.content

    _call(tools["memory_remember"], ctx, text="知识", target="wiki", topic="部署")
    removed = _call(tools["memory_forget"], ctx, topic="部署")
    assert not removed.is_error, removed.content
    assert "已从" in removed.content


def test_memory_remember_merges_multiple_entries_with_replaces_list(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")
    _call(tools["memory_remember"], ctx, text="偏好甲：喜欢红茶")
    _call(tools["memory_remember"], ctx, text="偏好乙：每天喝咖啡")
    merged = _call(
        tools["memory_remember"],
        ctx,
        text="偏好：只喝无咖啡因茶",
        replaces=["喜欢红茶", "每天喝咖啡"],
    )
    assert not merged.is_error, merged.content
    assert "替换 2 条旧内容" in merged.content
    text = (learned / "strategy" / "memory.md").read_text(encoding="utf-8")
    assert "只喝无咖啡因茶" in text
    assert "喜欢红茶" not in text and "每天喝咖啡" not in text


def test_unrestricted_cron_session_skips_memory_confirmation(tmp_path):
    learned = tmp_path / "learned"
    learned.mkdir()
    tools = _tools()
    ctx = _ctx(tmp_path, learned=learned, profile="unrestricted")
    ctx.session.metadata["cron"] = {"job_id": "job1"}

    _call(tools["memory_remember"], ctx, text="旧偏好")
    replaced = _call(
        tools["memory_remember"], ctx, text="新偏好", replaces="旧偏好"
    )
    assert not replaced.is_error, replaced.content
