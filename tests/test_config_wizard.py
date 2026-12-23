from __future__ import annotations

import copy
import tomllib
from pathlib import Path

import pytest

from markbot.cli import config_cmd, config_wizard
from markbot.cli.config_wizard import WizardChanges, WizardState, validate_state
from markbot.cli.main import main
from markbot.kernel.config import load_config, read_secrets_file


@pytest.fixture(autouse=True)
def _isolate_restart_probe(monkeypatch):
    # 测试环境不探测真实端口 / 计划任务
    monkeypatch.setattr(config_cmd.gateway_cli, "_health", lambda: None)
    monkeypatch.setattr(config_cmd, "_windows_task_installed", lambda: False)


def _init_home(tmp_path: Path, monkeypatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("MARKBOT_HOME", str(home))
    assert (
        main(
            [
                "init",
                "--model",
                "old-model",
                "--base-url",
                "http://127.0.0.1:3000/v1",
                "--profile",
                "standard",
            ]
        )
        == 0
    )
    return home


def _config_data(home: Path) -> dict:
    return tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))


def test_config_flags_update_preserves_comments_and_writes_secret(tmp_path, monkeypatch, capsys):
    home = _init_home(tmp_path, monkeypatch)
    config_path = home / "config.toml"
    before = config_path.read_text(encoding="utf-8")
    assert "# MarkBot 用户配置" in before

    assert (
        main(
            [
                "config",
                "--provider",
                "openai_compat",
                "--model",
                "new-model",
                "--base-url",
                "http://127.0.0.1:4000/v1",
                "--api-key",
                "sk-test-config",
                "--profile",
                "trusted",
                "--no-restart",
            ]
        )
        == 0
    )

    after = config_path.read_text(encoding="utf-8")
    assert "# MarkBot 用户配置" in after
    assert "[packages]" in after
    assert "sk-test-config" not in after

    cfg = load_config(home=home, project_root=tmp_path)
    assert cfg.agent.provider == "openai_compat"
    assert cfg.agent.model == "new-model"
    assert cfg.agent.base_url == "http://127.0.0.1:4000/v1"
    assert cfg.agent.api_key == "sk-test-config"
    assert cfg.permissions.profile == "trusted"
    secrets = read_secrets_file(home)
    assert secrets["agent"]["api_key"] == "sk-test-config"
    out = capsys.readouterr()
    assert "配置已保存" in out.out
    assert "配置将在服务重启后生效" in out.out or "下一步" in out.out


def test_config_clears_plaintext_api_key_when_writing_secret(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    config_path = home / "config.toml"
    text = config_path.read_text(encoding="utf-8").replace(
        'provider = "openai_compat"',
        'provider = "openai_compat"\napi_key = "sk-legacy-plaintext"',
    )
    config_path.write_text(text, encoding="utf-8")
    assert main(["config", "--api-key", "sk-new-secret", "--no-restart"]) == 0
    new_text = config_path.read_text(encoding="utf-8")
    assert "sk-legacy-plaintext" not in new_text
    cfg = load_config(home=home, project_root=tmp_path)
    assert cfg.agent.api_key == "sk-new-secret"
    assert not cfg.plaintext_secrets


def test_config_toml_helpers_handle_comments_multiline_and_sections():
    text = (
        "# header\n"
        "[agent]\n"
        'model = "old"  # keep me\n'
        "max_tokens = 1024\n"
        "\n"
        "[channels.weixin]\n"
        "allow_from = [\n"
        '  "a",\n'
        '  "b",\n'
        "]\n"
        "\n"
        "[packages]\n"
        'trust_repo_from_git = false\n'
    )
    updated = config_cmd._apply_config_text(
        text,
        {
            "agent.model": "new",
            "channels.weixin.allow_from": ["c"],
            "permissions.profile": "trusted",
        },
        set(),
    )
    data = tomllib.loads(updated)
    assert data["agent"]["model"] == "new"
    assert data["channels"]["weixin"]["allow_from"] == ["c"]
    assert data["permissions"]["profile"] == "trusted"
    assert "keep me" in updated
    assert "trust_repo_from_git = false" in updated
    assert "max_tokens = 1024" in updated

    removed = config_cmd._apply_config_text(updated, {}, {"channels.weixin"})
    assert "channels" not in tomllib.loads(removed)
    assert "trust_repo_from_git" in removed


def test_wizard_state_diff_model_profile_and_weixin(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    original = WizardState.from_config(cfg)
    state = copy.deepcopy(original)
    state.provider = "echo"
    state.model = "echo"
    state.base_url = ""
    state.profile = "trusted"
    state.weixin_enabled = True
    state.weixin_allow_from = ["wxid_1", "wxid_2"]
    state.weixin_send_typing = False
    state.weixin_markbot_url = "http://127.0.0.1:9000"

    changes = state.diff(original, config_data)
    assert changes.updates["agent.provider"] == "echo"
    assert changes.updates["agent.model"] == "echo"
    assert changes.updates["agent.base_url"] == ""
    assert changes.updates["permissions.profile"] == "trusted"
    assert changes.updates["channels.weixin.allow_from"] == ["wxid_1", "wxid_2"]
    assert changes.updates["channels.weixin.send_typing"] is False
    assert changes.updates["channels.weixin.markbot_url"] == "http://127.0.0.1:9000"
    assert not changes.removals

    disabled = copy.deepcopy(original)
    disabled.weixin_enabled = True
    disabled_changes = disabled.diff(original, config_data)
    assert disabled_changes.updates["channels.weixin.allow_from"] == []


def test_wizard_state_diff_feishu_migrates_plaintext_and_disables(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    config_path = home / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[channels.feishu]\nmode = "longconn"\napp_id = "cli_1"\n'
        + 'app_secret = "plaintext-secret"\nallow_from = ["ou_1"]\n',
        encoding="utf-8",
    )
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    original = WizardState.from_config(cfg)
    assert original.feishu_enabled
    assert original.feishu_app_secret == "plaintext-secret"

    state = copy.deepcopy(original)
    state.feishu_allow_from = ["ou_1", "ou_2"]
    changes = state.diff(original, config_data)
    assert changes.updates["channels.feishu.allow_from"] == ["ou_1", "ou_2"]
    assert changes.updates["channels.feishu.app_secret"] == ""
    assert changes.secret_updates["secrets.FEISHU_APP_SECRET"] == "plaintext-secret"
    assert changes.secret_updates["channels.feishu.app_secret"] is None

    disabled = copy.deepcopy(original)
    disabled.feishu_enabled = False
    disabled_changes = disabled.diff(original, config_data)
    assert disabled_changes.removals == {"channels.feishu"}
    assert not disabled_changes.secret_updates


def test_wizard_validation_errors():
    state = WizardState(model="", profile="bogus")
    errors = validate_state(state)
    assert any("model" in item for item in errors)
    assert any("profile" in item for item in errors)

    state = WizardState(
        model="m",
        feishu_enabled=True,
        feishu_mode="webhook",
        feishu_app_id="",
        feishu_app_secret="",
        feishu_verification_token="",
    )
    errors = validate_state(state)
    assert any("app_id" in item for item in errors)
    assert any("app_secret" in item for item in errors)
    assert any("verification_token" in item for item in errors)


def test_input_secret_masks_and_supports_keep_clear_and_update(monkeypatch):
    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda *args, **kwargs: "保持不变",
    )
    assert config_wizard._input_secret_value("API Key", "sk-123456") == "sk-123456"

    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda *args, **kwargs: "清除",
    )
    assert config_wizard._input_secret_value("API Key", "sk-123456") == ""

    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda *args, **kwargs: "输入新值",
    )
    monkeypatch.setattr(config_wizard, "_input_text", lambda *args, **kwargs: "sk-new")
    assert config_wizard._input_secret_value("API Key", "sk-123456") == "sk-new"

    assert config_wizard._mask("sk-123456") == "*****3456"
    assert "sk-123456" not in config_wizard._format_field(
        WizardState(api_key="sk-123456"),
        config_wizard._FIELD_API_KEY,
    )


def test_real_prompt_arrows_enter_and_back():
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b[B\r")
        assert config_wizard._select_with_back("pick", ["a", "b"], default="a") == "b"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b")
        assert (
            config_wizard._select_with_back("pick", ["a", "b"])
            is config_wizard._BACK_PRESSED
        )
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("typed\r")
        assert config_wizard._input_text("value", "") == "typed"
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b")
        assert (
            config_wizard._input_text("value", "") is config_wizard._BACK_PRESSED
        )


def test_run_config_wizard_quick_start_echo(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    monkeypatch.setattr(config_wizard, "_clear", lambda: None)
    monkeypatch.setattr(config_wizard, "_pause", lambda *args, **kwargs: None)

    echo_label = next(
        preset.label for preset in config_wizard._QUICK_PROVIDERS
        if preset.provider == "echo"
    )
    profile_label = config_wizard._profile_label("standard")
    answers = iter([
        "[Q] 快速配置（推荐）",
        echo_label,
        profile_label,
        "保存并退出",
    ])
    prompts: list[str] = []

    def fake_select(prompt, choices, default=None):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(config_wizard, "_select_with_back", fake_select)
    monkeypatch.setattr(
        config_wizard, "_input_model",
        lambda label, current, provider, base_url="": "echo",
    )

    changes = config_wizard.run_config_wizard(cfg, config_data)
    assert changes is not None
    assert changes.updates["agent.provider"] == "echo"
    assert changes.updates["agent.model"] == "echo"
    assert changes.updates["agent.base_url"] == ""
    assert "选择模型服务：" in prompts
    assert "选择权限档位：" in prompts
    assert "接下来怎么做？" in prompts


def test_run_config_wizard_quick_start_with_api_key(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    monkeypatch.setattr(config_wizard, "_clear", lambda: None)
    monkeypatch.setattr(config_wizard, "_pause", lambda *args, **kwargs: None)

    deepseek = config_wizard._QUICK_PROVIDERS[0].label
    trusted = config_wizard._profile_label("trusted")
    answers = iter([
        "[Q] 快速配置（推荐）",
        deepseek,
        trusted,
        "保存并退出",
    ])
    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda prompt, choices, default=None: next(answers),
    )
    monkeypatch.setattr(
        config_wizard, "_input_secret_value",
        lambda label, current: "sk-new-key",
    )
    monkeypatch.setattr(
        config_wizard, "_input_model",
        lambda label, current, provider, base_url="": "deepseek-chat",
    )

    changes = config_wizard.run_config_wizard(cfg, config_data)
    assert changes is not None
    assert "agent.provider" not in changes.updates
    assert changes.updates["agent.model"] == "deepseek-chat"
    assert changes.updates["agent.base_url"] == "https://api.deepseek.com/v1"
    assert changes.updates["permissions.profile"] == "trusted"
    assert changes.secret_updates["agent.api_key"] == "sk-new-key"


def test_run_config_wizard_advanced_edit_model(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    monkeypatch.setattr(config_wizard, "_clear", lambda: None)
    monkeypatch.setattr(config_wizard, "_pause", lambda *args, **kwargs: None)

    state = WizardState.from_config(cfg)
    model_choice = (
        f"{config_wizard._FIELD_MODEL.label}: "
        f"{config_wizard._format_field(state, config_wizard._FIELD_MODEL, rich=False)}"
    )
    answers = iter([
        "[A] 高级配置",
        "[M] 模型服务",
        model_choice,
        "← 完成返回",
        "← 返回主菜单",
        "[S] 保存并退出",
    ])
    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda prompt, choices, default=None: next(answers),
    )
    monkeypatch.setattr(
        config_wizard, "_input_model",
        lambda label, current, provider, base_url="": "new-model",
    )

    changes = config_wizard.run_config_wizard(cfg, config_data)
    assert changes is not None
    assert changes.updates == {"agent.model": "new-model"}


def test_run_config_wizard_discard_and_back(tmp_path, monkeypatch):
    home = _init_home(tmp_path, monkeypatch)
    cfg = load_config(home=home, project_root=tmp_path)
    config_data = _config_data(home)
    monkeypatch.setattr(config_wizard, "_clear", lambda: None)
    monkeypatch.setattr(config_wizard, "_pause", lambda *args, **kwargs: None)

    # Ctrl+C / 返回且没有更改：直接退出，返回 None
    monkeypatch.setattr(config_wizard, "_select_with_back", lambda *a, **k: None)
    assert config_wizard.run_config_wizard(cfg, config_data) is None

    # 主菜单显式放弃更改
    monkeypatch.setattr(
        config_wizard, "_select_with_back",
        lambda *args, **kwargs: "[X] 退出",
    )
    assert config_wizard.run_config_wizard(cfg, config_data) is None


def test_config_command_wizard_integration_and_discard(tmp_path, monkeypatch, capsys):
    home = _init_home(tmp_path, monkeypatch)
    monkeypatch.setattr(config_cmd, "_interactive", lambda: True)

    changes = WizardChanges(
        updates={
            "agent.model": "wiz-model",
            "channels.feishu.mode": "longconn",
            "channels.feishu.app_id": "cli_1",
            "channels.feishu.allow_from": [],
        },
        secret_updates={"secrets.FEISHU_APP_SECRET": "sec_1"},
        removals=set(),
    )
    monkeypatch.setattr(
        config_wizard, "run_config_wizard", lambda cfg, config_data: changes
    )
    assert main(["config", "--no-restart"]) == 0
    cfg = load_config(home=home, project_root=tmp_path)
    assert cfg.agent.model == "wiz-model"
    assert cfg.raw["channels"]["feishu"]["app_id"] == "cli_1"
    assert read_secrets_file(home)["secrets"]["FEISHU_APP_SECRET"] == "sec_1"
    assert "sec_1" not in (home / "config.toml").read_text(encoding="utf-8")

    before = (home / "config.toml").read_text(encoding="utf-8")
    monkeypatch.setattr(
        config_wizard, "run_config_wizard", lambda cfg, config_data: None
    )
    assert main(["config"]) == 0
    assert (home / "config.toml").read_text(encoding="utf-8") == before
    assert "已放弃更改" in capsys.readouterr().out


def test_config_restart_guidance_for_running_gateway(tmp_path, monkeypatch, capsys):
    _init_home(tmp_path, monkeypatch)
    monkeypatch.setattr(
        config_cmd.gateway_cli, "_read_state", lambda home: {"managed_by": "systemd"}
    )
    monkeypatch.setattr(config_cmd.gateway_cli, "_alive_pids", lambda state: [123])
    monkeypatch.setattr(config_cmd.gateway_cli, "_entry_alive", lambda entry: True)
    calls: list[dict] = []
    monkeypatch.setattr(
        config_cmd,
        "_execute_restart",
        lambda plan: calls.append(plan) or 0,
    )
    assert main(["config", "--model", "restarted-model", "--restart"]) == 0
    assert calls and calls[0]["kind"] == "systemd"
    out = capsys.readouterr().out
    assert "systemctl --user restart markbot.service" in out
    assert "服务已重启" in out

    calls.clear()
    assert main(["config", "--model", "later-model", "--no-restart"]) == 0
    assert not calls
    assert "systemctl --user restart markbot.service" in capsys.readouterr().out


def test_config_restart_plan_external_and_gateway(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(config_cmd.gateway_cli, "_read_state", lambda home: {})
    monkeypatch.setattr(config_cmd.gateway_cli, "_alive_pids", lambda state: [])
    monkeypatch.setattr(config_cmd.gateway_cli, "_entry_alive", lambda entry: False)
    monkeypatch.setattr(
        config_cmd.gateway_cli, "_health", lambda: {"status": "ok"}
    )
    plan = config_cmd._restart_plan(home)
    assert plan["kind"] == "external"
    assert "非 gateway" in plan["hint"]

    monkeypatch.setattr(
        config_cmd.gateway_cli, "_read_state",
        lambda home: {"supervisor": {"pid": 1}, "server": {"pid": 2}},
    )
    monkeypatch.setattr(config_cmd.gateway_cli, "_alive_pids", lambda state: [2])
    plan = config_cmd._restart_plan(home)
    assert plan["kind"] == "gateway"
    called: list[list[str]] = []
    monkeypatch.setattr(
        config_cmd.gateway_cli, "restart", lambda argv: called.append(argv) or 0
    )
    assert config_cmd._finish_restart(home, force=True, no_restart=False) == 0
    assert called == [["--home", str(home)]]


def test_config_errors_and_non_interactive(tmp_path, monkeypatch, capsys):
    home = tmp_path / "missing-home"
    monkeypatch.setenv("MARKBOT_HOME", str(home))
    assert main(["config", "--model", "x"]) == 2
    assert "markbot init" in capsys.readouterr().err

    home = _init_home(tmp_path, monkeypatch)
    monkeypatch.setattr(config_cmd, "_interactive", lambda: False)
    assert main(["config"]) == 2
    assert "交互式终端" in capsys.readouterr().err

    assert main(["config", "--profile", "loose"]) == 2
    assert "profile" in capsys.readouterr().err
    assert main(["config", "--provider", "bogus"]) == 2
    assert "provider" in capsys.readouterr().err
    assert main(["config", "--restart", "--no-restart"]) == 2
    assert "不能同时" in capsys.readouterr().err
    assert main(["config", "--unknown"]) == 2
    assert "未知参数" in capsys.readouterr().err
    assert "old-model" in (home / "config.toml").read_text(encoding="utf-8")
