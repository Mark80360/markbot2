from __future__ import annotations

from pydantic import BaseModel, Field

from markbot.api import Tool, ToolResult
from markbot.schema.models import SessionEvent


class _Params(BaseModel):
    text: str = Field(description="要回显的文本")


def test_tool_schema_is_stable():
    tool = Tool(
        name="echo",
        description="回显文本",
        params=_Params,
        handler=lambda ctx, args: ToolResult(content=args.text),
    )

    assert tool.schema() == {
        "name": "echo",
        "description": "回显文本",
        "input_schema": {
            "properties": {
                "text": {"description": "要回显的文本", "title": "Text", "type": "string"}
            },
            "required": ["text"],
            "title": "_Params",
            "type": "object",
        },
    }


def test_tool_result_error_shape():
    result = ToolResult.error("boom", denied=True)
    assert result.is_error
    assert result.content == "boom"
    assert result.details == {"denied": True}


def test_session_event_schema_is_stable():
    event = SessionEvent(
        seq=3,
        ts="2026-01-01T00:00:00+08:00",
        type="tool_result",
        data={"content": "ok", "tool_call_id": "c1", "name": "echo", "is_error": False},
    )

    assert event.model_dump() == {
        "schema_version": 1,
        "seq": 3,
        "ts": "2026-01-01T00:00:00+08:00",
        "type": "tool_result",
        "data": {
            "content": "ok",
            "tool_call_id": "c1",
            "name": "echo",
            "is_error": False,
        },
    }


def test_channel_manifest_contract(tmp_path):
    from markbot import _channels

    directory = tmp_path / "channels" / "demo"
    directory.mkdir(parents=True)
    script = directory / "channel.py"
    script.write_text("", encoding="utf-8")

    assert _channels.channel_script("demo", tmp_path) == script
    assert _channels.channel_label("demo", tmp_path) == "demo 渠道"
    assert _channels.channel_note("demo", tmp_path) == ""
    assert _channels.channel_requires("demo", tmp_path) == ()

    (directory / "channel.toml").write_text(
        'label = "演示渠道"\nnote = "说明"\nrequires = ["token"]\n', encoding="utf-8"
    )
    assert _channels.channel_label("demo", tmp_path) == "演示渠道"
    assert _channels.channel_note("demo", tmp_path) == "说明"
    assert _channels.channel_requires("demo", tmp_path) == ("token",)
    assert _channels.channel_script("../escape", tmp_path) is None
