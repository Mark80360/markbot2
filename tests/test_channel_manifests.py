"""渠道目录自描述（channel.toml）：复制进来的新渠道无需改主程序。"""

from __future__ import annotations

from pathlib import Path

from markbot import _channels
from markbot.cli import gateway
from markbot.kernel.context import channel_line, environment_block
from markbot.kernel.execution import LocalExecution
from markbot.kernel.paths import PathGuard
from markbot.kernel.session import Session


def _write_channel(directory: Path, *, manifest: str | None = None) -> Path:
    directory.mkdir(parents=True)
    script = directory / "channel.py"
    script.write_text("print('channel')\n", encoding="utf-8")
    if manifest is not None:
        (directory / "channel.toml").write_text(manifest, encoding="utf-8")
    return script


def test_bundled_channel_manifests_replace_hardcoded_tables():
    labels = {name: _channels.channel_label(name) for name in ("feishu", "weixin", "esp32")}
    assert labels == {
        "feishu": "飞书渠道",
        "weixin": "微信渠道",
        "esp32": "ESP32 语音渠道",
    }
    assert "![说明](本地绝对路径)" in _channels.channel_note("feishu")
    assert "1800 字" in _channels.channel_note("weixin")
    assert "语音" in _channels.channel_note("esp32")
    assert _channels.channel_requires("feishu") == ("app_id",)
    assert _channels.channel_requires("weixin") == ()
    assert not hasattr(gateway, "CHANNEL_LABELS")


def test_copied_channel_works_without_main_program_changes(tmp_path):
    home = tmp_path / "home"
    script = _write_channel(
        home / "channels" / "demo",
        manifest='label = "演示渠道"\nrequires = ["token"]\nnote = "演示渠道。支持发图片。"\n',
    )
    config = home / "config.toml"
    config.write_text('[channels.demo]\ntoken = "ok"\n', encoding="utf-8")

    assert gateway._enabled_channels(home) == ["demo"]
    assert gateway._channel_script("demo", home) == script
    assert gateway._channel_label("demo", home) == "演示渠道"

    session = Session("s", append_request=False)
    session.metadata["channel"] = "demo"
    assert channel_line(session, home) == "对话渠道: 演示渠道。支持发图片。"
    env = LocalExecution(tmp_path, guard=PathGuard.build(tmp_path, home=home))
    assert "对话渠道: 演示渠道。支持发图片。" in environment_block(env, session)

    # requires 字段缺失时不启用
    config.write_text("[channels.demo]\n", encoding="utf-8")
    assert gateway._enabled_channels(home) == []


def test_channel_without_manifest_falls_back_and_rejects_traversal(tmp_path):
    home = tmp_path / "home"
    script = _write_channel(home / "channels" / "plain")
    (home / "config.toml").write_text("[channels.plain]\n", encoding="utf-8")

    assert gateway._enabled_channels(home) == ["plain"]
    assert gateway._channel_script("plain", home) == script
    assert gateway._channel_label("plain", home) == "plain 渠道"
    assert gateway._channel_script("../../etc", home) is None

    session = Session("s", append_request=False)
    session.metadata["channel"] = "plain"
    assert channel_line(session, home) == "对话渠道: plain"


def test_feishu_requires_app_id_from_manifest(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.toml"
    config.write_text("[channels.feishu]\n", encoding="utf-8")
    assert "feishu" not in gateway._enabled_channels(home)
    config.write_text('[channels.feishu]\napp_id = "cli_x"\n', encoding="utf-8")
    assert "feishu" in gateway._enabled_channels(home)
