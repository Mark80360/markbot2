"""``markbot config`` 的交互式配置向导（rich + questionary）。

交互方式参考 nanobot 的 onboard 向导：

- 主菜单：快速配置 / 高级配置 / 查看摘要 / 保存并退出 / 放弃更改；
- 每一步都支持 ``←`` 或 ``Esc`` 返回上一层，``Ctrl+C`` 退出并询问未保存更改；
- 所有修改都在内存草稿里，只有显式保存才写回 ``config.toml`` / ``secrets.toml``；
- 模型、权限、渠道等按分组提供表格预览、字段级编辑与最终摘要；
- 密钥输入不回显，界面只展示掩码。
"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

try:
    import questionary
except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时给出可读错误
    questionary = None

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.layout.containers import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from markbot import __version__
from markbot.cli import ui as cli_ui
from markbot.kernel.config import (
    Config,
    is_plain_secret,
    normalize_list,
    resolve_provider_kind,
)

_UI_ACCENT = cli_ui.ACCENT
_UI_BORDER = cli_ui.BORDER
_UI_TEXT = cli_ui.TEXT
_UI_MUTED = cli_ui.MUTED
_UI_SUCCESS = cli_ui.SUCCESS
_UI_WARN = cli_ui.WARN
_UI_ERROR = cli_ui.ERROR

PROVIDERS = ("openai_compat", "anthropic", "echo")
PROFILES = ("strict", "standard", "trusted", "unrestricted")
PROMPT_STYLES = ("auto", "guided", "minimal")
DEFAULT_MARKBOT_URL = "http://127.0.0.1:8787"

_PROMPT_ESCAPE_TIMEOUT_SECONDS = 0.05

console = Console()
_BACK_PRESSED = object()
_INVALID = object()

MODEL_SUGGESTIONS: dict[str, list[str]] = {
    "openai_compat": [
        "deepseek-4.1-flash",
        "deepseek-chat",
        "deepseek-reasoner",
        "gpt-4.1",
        "gpt-4o",
        "qwen-max",
        "qwen-plus",
        "glm-4.5",
    ],
    "anthropic": [
        "claude-sonnet-4-5",
        "claude-opus-4-1",
        "claude-haiku-4-5",
        "claude-3-7-sonnet",
    ],
    "echo": ["echo"],
}


# ------------------------------------------------------------------ 数据模型
@dataclass
class WizardChanges:
    """向导草稿相对磁盘配置的差异。"""

    updates: dict[str, Any] = field(default_factory=dict)
    secret_updates: dict[str, str | None] = field(default_factory=dict)
    removals: set[str] = field(default_factory=set)

    def is_empty(self) -> bool:
        return not (self.updates or self.secret_updates or self.removals)


@dataclass
class WizardState:
    """配置向导的草稿状态（只覆盖向导可编辑的常用字段）。"""

    provider: str = ""
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    context_window: int = 0
    max_tokens: int = 4096
    max_steps: int = 30
    max_turn_seconds: float = 7200.0
    prompt_style: str = "auto"

    profile: str = "standard"
    allow_exec: list[str] = field(default_factory=list)

    show_progress: bool = True
    logging_enabled: bool = True
    logging_runtime: bool = True
    logging_interaction: bool = False

    feishu_enabled: bool = False
    feishu_mode: str = "longconn"
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_verification_token: str = ""
    feishu_allow_from: list[str] = field(default_factory=list)

    weixin_enabled: bool = False
    weixin_allow_from: list[str] = field(default_factory=list)
    weixin_send_typing: bool = True
    weixin_markbot_url: str = DEFAULT_MARKBOT_URL

    @classmethod
    def from_config(cls, cfg: Config) -> WizardState:
        raw = cfg.raw if isinstance(cfg.raw, dict) else {}
        raw_channels = raw.get("channels")
        channels: dict[str, Any] = raw_channels if isinstance(raw_channels, dict) else {}
        raw_secrets = raw.get("secrets")
        secrets_table: dict[str, Any] = raw_secrets if isinstance(raw_secrets, dict) else {}
        raw_feishu = channels.get("feishu")
        feishu: dict[str, Any] = raw_feishu if isinstance(raw_feishu, dict) else {}
        raw_weixin = channels.get("weixin")
        weixin: dict[str, Any] = raw_weixin if isinstance(raw_weixin, dict) else {}

        feishu_app_id = str(feishu.get("app_id") or "").strip()
        feishu_secret = str(
            feishu.get("app_secret") or secrets_table.get("FEISHU_APP_SECRET") or ""
        ).strip()
        mode = str(feishu.get("mode") or ("webhook" if feishu else "longconn")).strip().lower()
        if mode != "webhook":
            mode = "longconn"

        base_url = str(cfg.agent.base_url or "").strip()
        return cls(
            provider=str(cfg.agent.provider or "").strip(),
            model=str(cfg.agent.model or ""),
            base_url=base_url,
            api_key=str(cfg.agent.api_key or ""),
            context_window=int(cfg.agent.context_window or 0),
            max_tokens=int(cfg.agent.max_tokens or 4096),
            max_steps=int(cfg.agent.max_steps or 30),
            max_turn_seconds=float(cfg.agent.max_turn_seconds or 0),
            prompt_style=str(cfg.agent.prompt_style or "auto"),
            profile=str(cfg.permissions.profile or "standard"),
            allow_exec=normalize_list(cfg.permissions.allow_exec),
            show_progress=bool(cfg.ui.show_progress),
            logging_enabled=bool(cfg.logging.enabled),
            logging_runtime=bool(cfg.logging.runtime),
            logging_interaction=bool(cfg.logging.interaction),
            feishu_enabled=bool(feishu_app_id),
            feishu_mode=mode,
            feishu_app_id=feishu_app_id,
            feishu_app_secret=feishu_secret,
            feishu_verification_token=str(
                feishu.get("verification_token") or ""
            ).strip(),
            feishu_allow_from=normalize_list(feishu.get("allow_from")),
            weixin_enabled="weixin" in channels and isinstance(channels.get("weixin"), dict),
            weixin_allow_from=normalize_list(weixin.get("allow_from")),
            weixin_send_typing=bool(weixin.get("send_typing", True)),
            weixin_markbot_url=str(
                weixin.get("markbot_url") or DEFAULT_MARKBOT_URL
            ).strip(),
        )

    def diff(
        self,
        original: WizardState,
        config_data: dict[str, Any],
    ) -> WizardChanges:
        changes = WizardChanges()
        for attr, dotted in _SCALAR_FIELDS:
            new = getattr(self, attr)
            old = getattr(original, attr)
            if new != old:
                changes.updates[dotted] = new

        config_agent = _config_section(config_data, "agent")
        plaintext_api_key = _is_config_secret(config_agent.get("api_key"))
        if self.api_key != original.api_key or (self.api_key and plaintext_api_key):
            if self.api_key:
                changes.secret_updates["agent.api_key"] = self.api_key
                if "api_key" in config_agent:
                    changes.updates["agent.api_key"] = ""
            else:
                changes.secret_updates["agent.api_key"] = None
                if "api_key" in config_agent:
                    changes.updates["agent.api_key"] = ""

        self._diff_feishu(original, config_data, changes)
        self._diff_weixin(original, changes)
        return changes

    def _diff_feishu(
        self,
        original: WizardState,
        config_data: dict[str, Any],
        changes: WizardChanges,
    ) -> None:
        if original.feishu_enabled and not self.feishu_enabled:
            changes.removals.add("channels.feishu")
            return
        if not self.feishu_enabled:
            return
        newly = not original.feishu_enabled
        for attr, key in (
            ("feishu_mode", "mode"),
            ("feishu_app_id", "app_id"),
            ("feishu_allow_from", "allow_from"),
        ):
            new = getattr(self, attr)
            old = getattr(original, attr)
            if newly or new != old:
                changes.updates[f"channels.feishu.{key}"] = new

        config_feishu = _config_section(config_data, "channels", "feishu")
        plaintext_secret = _is_config_secret(config_feishu.get("app_secret"))
        if self.feishu_app_secret != original.feishu_app_secret or plaintext_secret:
            if self.feishu_app_secret:
                changes.secret_updates["secrets.FEISHU_APP_SECRET"] = self.feishu_app_secret
                changes.secret_updates["channels.feishu.app_secret"] = None
                if "app_secret" in config_feishu:
                    changes.updates["channels.feishu.app_secret"] = ""
            else:
                changes.secret_updates["secrets.FEISHU_APP_SECRET"] = None
                changes.secret_updates["channels.feishu.app_secret"] = None
                if "app_secret" in config_feishu:
                    changes.updates["channels.feishu.app_secret"] = ""

        plaintext_token = _is_config_secret(config_feishu.get("verification_token"))
        if self.feishu_verification_token != original.feishu_verification_token or plaintext_token:
            if self.feishu_verification_token:
                changes.secret_updates["channels.feishu.verification_token"] = (
                    self.feishu_verification_token
                )
                if "verification_token" in config_feishu:
                    changes.updates["channels.feishu.verification_token"] = ""
            else:
                changes.secret_updates["channels.feishu.verification_token"] = None
                if "verification_token" in config_feishu:
                    changes.updates["channels.feishu.verification_token"] = ""

    def _diff_weixin(self, original: WizardState, changes: WizardChanges) -> None:
        if original.weixin_enabled and not self.weixin_enabled:
            changes.removals.add("channels.weixin")
            return
        if not self.weixin_enabled:
            return
        newly = not original.weixin_enabled
        for attr, key in (
            ("weixin_allow_from", "allow_from"),
            ("weixin_send_typing", "send_typing"),
            ("weixin_markbot_url", "markbot_url"),
        ):
            new = getattr(self, attr)
            old = getattr(original, attr)
            if newly or new != old:
                changes.updates[f"channels.weixin.{key}"] = new


_SCALAR_FIELDS: tuple[tuple[str, str], ...] = (
    ("provider", "agent.provider"),
    ("model", "agent.model"),
    ("base_url", "agent.base_url"),
    ("context_window", "agent.context_window"),
    ("max_tokens", "agent.max_tokens"),
    ("max_steps", "agent.max_steps"),
    ("max_turn_seconds", "agent.max_turn_seconds"),
    ("prompt_style", "agent.prompt_style"),
    ("profile", "permissions.profile"),
    ("allow_exec", "permissions.allow_exec"),
    ("show_progress", "ui.show_progress"),
    ("logging_enabled", "logging.enabled"),
    ("logging_runtime", "logging.runtime"),
    ("logging_interaction", "logging.interaction"),
)


def _config_section(data: dict[str, Any], *path: str) -> dict[str, Any]:
    node: Any = data
    for part in path:
        if not isinstance(node, dict):
            return {}
        node = node.get(part)
    return node if isinstance(node, dict) else {}


def _is_config_secret(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and is_plain_secret(value)


def validate_state(state: WizardState) -> list[str]:
    errors: list[str] = []
    if state.provider not in {"", *PROVIDERS}:
        errors.append(f"provider 不合法：{state.provider!r}")
    if not str(state.model).strip():
        errors.append("模型 model 不能为空")
    if state.profile not in PROFILES:
        errors.append(f"权限档位 profile 不合法：{state.profile!r}")
    if state.prompt_style not in PROMPT_STYLES:
        errors.append(f"prompt_style 不合法：{state.prompt_style!r}")
    if state.context_window < 0:
        errors.append("context_window 不能为负")
    if state.max_tokens < 1:
        errors.append("max_tokens 必须 >= 1")
    if state.max_steps < 1:
        errors.append("max_steps 必须 >= 1")
    if state.max_turn_seconds < 0:
        errors.append("max_turn_seconds 不能为负")
    if state.feishu_enabled:
        if state.feishu_mode not in {"longconn", "webhook"}:
            errors.append(f"飞书 mode 只能是 longconn 或 webhook：{state.feishu_mode!r}")
        if not state.feishu_app_id.strip():
            errors.append("已启用飞书渠道，但 app_id 为空")
        if not state.feishu_app_secret.strip():
            errors.append("已启用飞书渠道，但 app_secret 为空")
        if state.feishu_mode == "webhook" and not state.feishu_verification_token.strip():
            errors.append("飞书 webhook 模式需要 verification_token")
    if state.weixin_enabled and not state.weixin_markbot_url.strip():
        errors.append("已启用微信渠道，但 markbot_url 为空")
    return errors


# ------------------------------------------------------------------ 交互基础
def _get_questionary() -> Any:
    if questionary is None:
        raise RuntimeError(
            "交互式配置向导需要 rich / questionary / prompt-toolkit；"
            "请重新安装依赖后再运行 markbot config。"
        )
    return questionary


def _style() -> Any:
    q = _get_questionary()
    return q.Style([
        ("qmark", f"fg:{_UI_ACCENT} bold"),
        ("question", f"fg:{_UI_TEXT} nobold"),
        ("pointer", f"fg:{_UI_ACCENT} bold"),
        ("highlighted", f"fg:{_UI_ACCENT} bold noreverse"),
        ("selected", f"fg:{_UI_ACCENT} bold noreverse"),
        ("answer", f"fg:{_UI_ACCENT} bold"),
        ("invalid", f"fg:{_UI_ERROR}"),
    ])


def _clear() -> None:
    if sys.stdout.isatty():
        console.clear()


def _input_back_bindings() -> KeyBindings:
    bindings = KeyBindings()

    @bindings.add("escape")
    def _escape(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.app.exit(result=_BACK_PRESSED)

    @bindings.add("c-c", eager=True)
    def _cancel(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.app.exit(result=None)

    return bindings


def _select_back_bindings() -> KeyBindings:
    bindings = _input_back_bindings()

    @bindings.add("left")
    def _left(event: KeyPressEvent) -> None:  # pyright: ignore[reportUnusedFunction]
        event.app.exit(result=_BACK_PRESSED)

    return bindings


def _ask_prompt(prompt: Any) -> Any:
    app = getattr(prompt, "application", None)
    if app is not None:
        if hasattr(app, "ttimeoutlen"):
            app.ttimeoutlen = _PROMPT_ESCAPE_TIMEOUT_SECONDS
        if hasattr(app, "timeoutlen"):
            app.timeoutlen = _PROMPT_ESCAPE_TIMEOUT_SECONDS
    try:
        return prompt.ask()
    except KeyboardInterrupt:
        return None


def _select_with_back(
    prompt: str,
    choices: list[str],
    default: str | None = None,
) -> Any:
    q = _get_questionary()
    if not choices:
        return None
    choice_list = list(choices)
    default_choice = default if default in choice_list else choice_list[0]
    question = q.select(
        prompt,
        choices=choice_list,
        default=default_choice,
        qmark="",
        pointer=">",
        instruction="↑↓ 选择  Enter 确认  ←/Esc 返回  Ctrl+C 取消",
        use_jk_keys=False,
        use_emacs_keys=False,
        style=_style(),
    )
    app = getattr(question, "application", None)
    if app is not None:
        try:
            from questionary.prompts.common import InquirerControl

            control = next(
                c for c in app.layout.find_all_controls() if isinstance(c, InquirerControl)
            )
            app.layout.container.children.insert(
                1,
                Window(
                    FormattedTextControl(
                        lambda: f"({control.pointed_at + 1}/{len(choice_list)})"
                    ),
                    height=1,
                    style=f"fg:{_UI_TEXT}",
                ),
            )
            app.key_bindings = merge_key_bindings(
                [app.key_bindings, _select_back_bindings()]
            )
        except Exception:  # noqa: BLE001 - 仅用于展示序号，失败不影响选择
            pass
    return _ask_prompt(question)


def _input_text(
    prompt: str,
    default: str = "",
    *,
    password: bool = False,
    validate: Any = None,
    instruction: str = "",
) -> Any:
    q = _get_questionary()
    if password:
        question = q.password(
            prompt,
            style=_style(),
            key_bindings=_input_back_bindings(),
            instruction=instruction or None,
        )
    else:
        question = q.text(
            prompt,
            default=default,
            validate=validate,
            style=_style(),
            key_bindings=_input_back_bindings(),
            instruction=instruction or None,
        )
    value = _ask_prompt(question)
    if value is None:
        return _BACK_PRESSED
    return value


def _input_int(prompt: str, current: int, *, minimum: int | None = None) -> Any:
    def validate(text: str) -> Any:
        try:
            value = int(str(text).strip())
        except ValueError:
            return "请输入整数"
        if minimum is not None and value < minimum:
            return f"数值必须 >= {minimum}"
        return True

    raw = _input_text(f"{prompt}", str(current), validate=validate)
    if raw is _BACK_PRESSED:
        return _BACK_PRESSED
    try:
        return int(str(raw).strip())
    except ValueError:
        return current


def _input_float(prompt: str, current: float, *, minimum: float | None = None) -> Any:
    def validate(text: str) -> Any:
        try:
            value = float(str(text).strip())
        except ValueError:
            return "请输入数字"
        if minimum is not None and value < minimum:
            return f"数值必须 >= {minimum}"
        return True

    raw = _input_text(prompt, str(current), validate=validate)
    if raw is _BACK_PRESSED:
        return _BACK_PRESSED
    try:
        return float(str(raw).strip())
    except ValueError:
        return current


def _input_bool(prompt: str, current: bool) -> Any:
    q = _get_questionary()
    value = _ask_prompt(
        q.confirm(prompt, default=bool(current), qmark="?", style=_style())
    )
    if value is None:
        return _BACK_PRESSED
    return bool(value)


def _input_list(prompt: str, current: list[str]) -> Any:
    raw = _input_text(
        f"{prompt}（逗号分隔，输入 - 清空）",
        ", ".join(current),
    )
    if raw is _BACK_PRESSED:
        return _BACK_PRESSED
    text = str(raw).strip()
    if text == "-":
        return []
    parts = text.replace("，", ",").split(",")
    return [part.strip() for part in parts if part.strip()]


def _input_secret_value(label: str, current: str) -> Any:
    if current:
        choice = _select_with_back(
            f"{label}（当前 {_mask(current)}）",
            ["输入新值", "保持不变", "清除"],
            default="保持不变",
        )
        if choice is _BACK_PRESSED or choice is None:
            return _BACK_PRESSED
        if choice == "保持不变":
            return current
        if choice == "清除":
            return ""
    raw = _input_text(
        f"{label}（输入不回显，留空取消）",
        password=True,
        instruction="输入完成后 Enter；Esc 返回",
    )
    if raw is _BACK_PRESSED:
        return _BACK_PRESSED
    text = str(raw).strip()
    return text if text else current


class _ModelCompleter(Completer):
    def __init__(self, models: list[str]) -> None:
        self._models = models

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        _ = complete_event
        text = document.text_before_cursor
        lowered = text.lower()
        for model in self._models:
            if lowered in model.lower():
                yield Completion(model, start_position=-len(text), display=model)


def _model_suggestions(provider: str, base_url: str = "") -> list[str]:
    kind = provider or "openai_compat"
    _ = base_url
    return list(MODEL_SUGGESTIONS.get(kind, MODEL_SUGGESTIONS["openai_compat"]))


def _input_model(label: str, current: str, provider: str, base_url: str = "") -> Any:
    q = _get_questionary()
    suggestions = _model_suggestions(provider, base_url)
    if current and current not in suggestions:
        suggestions = [current, *suggestions]
    question = q.autocomplete(
        f"{label}（输入或 Tab 补全，Esc 返回）",
        choices=[""],
        default=current,
        qmark=">",
        completer=_ModelCompleter(suggestions),
        style=_style(),
        key_bindings=_input_back_bindings(),
    )
    value = _ask_prompt(question)
    if value is None:
        return _BACK_PRESSED
    return str(value).strip()


def _input_choice(
    label: str,
    current: str,
    options: tuple[tuple[str, str], ...],
) -> Any:
    labels = [display for _value, display in options]
    values = {display: value for value, display in options}
    default_label = next(
        (display for value, display in options if value == current),
        labels[0],
    )
    picked = _select_with_back(label, labels, default=default_label)
    if picked is _BACK_PRESSED or picked is None:
        return _BACK_PRESSED
    return values[picked]


def _mask(value: str) -> str:
    if len(value) <= 4:
        return "****"
    return "*" * (len(value) - 4) + value[-4:]


# ------------------------------------------------------------------ 渲染辅助
def _show_header(title: str, subtitle: str = "") -> None:
    console.print()
    if subtitle:
        console.print(
            Panel(
                f"[{_UI_MUTED}]{escape(subtitle)}[/]",
                title=f"[bold {_UI_TEXT}]{escape(title)}[/]",
                border_style=_UI_BORDER,
                padding=(1, 2),
            )
        )
    else:
        console.print(
            Panel(
                "",
                title=f"[bold {_UI_TEXT}]{escape(title)}[/]",
                border_style=_UI_BORDER,
            )
        )


def _show_banner() -> None:
    console.print()
    body = Table.grid(expand=True)
    body.add_column(ratio=1)
    body.add_row(f"[bold {_UI_TEXT}]MarkBot[/] [{_UI_MUTED}]v{__version__}[/]")
    body.add_row(
        f"[{_UI_ACCENT}]快速配置：选择模型服务、填写凭据和模型，再设置权限档位。[/]"
    )
    body.add_row(
        f"[{_UI_MUTED}]高级配置可调整渠道、界面与日志等更多选项。[/]"
    )
    console.print(
        Panel(
            body,
            title=f"[bold {_UI_TEXT}]Setup Wizard[/]",
            border_style=_UI_BORDER,
            padding=(1, 2),
        )
    )
    console.print()


def _show_progress(active_step: int) -> None:
    labels = ("模型服务", "权限档位", "确认保存")
    parts: list[str] = []
    for index, label in enumerate(labels, 1):
        if index < active_step:
            parts.append(f"[{_UI_SUCCESS}]{index}. {label}[/]")
        elif index == active_step:
            parts.append(f"[bold {_UI_ACCENT}]{index}. {label}[/]")
        else:
            parts.append(f"[{_UI_MUTED}]{index}. {label}[/]")
    console.print("  " + "  →  ".join(parts))
    console.print()


def _pause(message: str = "按 Enter 继续...") -> None:
    q = _get_questionary()
    with suppress(Exception):
        _ask_prompt(q.text(message, default="", qmark="", style=_style()))


def _print_table(rows: list[tuple[str, str]], title: str) -> None:
    if not rows:
        return
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("配置项", style=_UI_ACCENT)
    table.add_column("当前值")
    for name, value in rows:
        table.add_row(name, value)
    console.print(
        Panel(
            table,
            title=f"[bold {_UI_TEXT}]{escape(title)}[/]",
            border_style=_UI_BORDER,
        )
    )


def _provider_label(provider: str) -> str:
    if not provider:
        return "自动（按 model 推断）"
    return provider


def _resolved_provider_kind(state: WizardState) -> str:
    if state.provider:
        return state.provider
    return resolve_provider_kind(
        Config(agent=_AgentStub(model=state.model, provider=state.provider))  # type: ignore[arg-type]
    )


def _default_base_url(state: WizardState) -> str:
    kind = _resolved_provider_kind(state)
    if kind == "anthropic":
        return "https://api.anthropic.com"
    if kind == "echo":
        return ""
    return "https://api.openai.com/v1"


class _AgentStub:
    """仅用于调用 resolve_provider_kind 的轻量对象。"""

    def __init__(self, *, model: str, provider: str) -> None:
        self.model = model
        self.provider = provider


def _profile_label(profile: str) -> str:
    labels = {
        "strict": "strict — 只读；拒绝写/执行/网络/密钥",
        "standard": "standard — 写与执行逐次确认（推荐）",
        "trusted": "trusted — 名单内命令免确认，仍受边界约束",
        "unrestricted": "unrestricted — 完全不询问（仅完全信任环境）",
    }
    return labels.get(profile, profile)


def _prompt_style_label(style: str) -> str:
    labels = {
        "auto": "auto — 按 provider 自动选择",
        "guided": "guided — 教学式规则（弱模型）",
        "minimal": "minimal — 精简规则（真实模型）",
    }
    return labels.get(style, style)


def _format_summary(state: WizardState) -> None:
    if state.base_url:
        base = state.base_url
    elif _resolved_provider_kind(state) == "echo":
        base = "（离线回显不需要地址）"
    else:
        base = f"（默认：{_default_base_url(state)}）"
    model_rows = [
        ("Provider", escape(_provider_label(state.provider))),
        ("Model", escape(state.model) if state.model else f"[{_UI_MUTED}]未配置[/]"),
        ("Base URL", escape(base)),
        ("API Key", _secret_status(state.api_key)),
        (
            "上下文窗口",
            f"{state.context_window} tokens"
            if state.context_window
            else f"[{_UI_MUTED}]未配置（自动兜底）[/]",
        ),
        ("输出上限 max_tokens", str(state.max_tokens)),
        ("单回合最大步数", str(state.max_steps)),
        (
            "单回合时间上限",
            f"{state.max_turn_seconds:g} 秒"
            if state.max_turn_seconds
            else "不限",
        ),
        ("prompt_style", escape(_prompt_style_label(state.prompt_style))),
    ]
    _print_table(model_rows, "模型服务")

    allow_exec = ", ".join(state.allow_exec) if state.allow_exec else "（空）"
    permission_rows = [
        ("权限档位", escape(_profile_label(state.profile))),
        ("免确认命令", escape(allow_exec)),
    ]
    _print_table(permission_rows, "权限与安全")

    feishu_status = (
        f"[{_UI_SUCCESS}]已启用[/]" if state.feishu_enabled
        else f"[{_UI_MUTED}]未启用[/]"
    )
    channel_rows = [("飞书渠道", feishu_status)]
    if state.feishu_enabled:
        channel_rows.extend([
            ("飞书 mode", escape(state.feishu_mode)),
            ("飞书 app_id", escape(state.feishu_app_id or "（空）")),
            ("飞书 app_secret", _secret_status(state.feishu_app_secret)),
            (
                "飞书 verification_token",
                _secret_status(state.feishu_verification_token)
                if state.feishu_mode == "webhook"
                else f"[{_UI_MUTED}]longconn 不需要[/]",
            ),
            (
                "飞书 allow_from",
                escape(", ".join(state.feishu_allow_from) or "（空）"),
            ),
        ])
    weixin_status = (
        f"[{_UI_SUCCESS}]已启用[/]" if state.weixin_enabled
        else f"[{_UI_MUTED}]未启用[/]"
    )
    channel_rows.append(("微信渠道", weixin_status))
    if state.weixin_enabled:
        channel_rows.extend([
            (
                "微信 allow_from",
                escape(", ".join(state.weixin_allow_from) or "（空）"),
            ),
            ("微信 send_typing", "开启" if state.weixin_send_typing else "关闭"),
            ("微信 markbot_url", escape(state.weixin_markbot_url)),
        ])
    _print_table(channel_rows, "聊天渠道")

    ui_rows = [
        ("显示过程提示", "开启" if state.show_progress else "关闭"),
        ("日志总开关", "开启" if state.logging_enabled else "关闭"),
        ("运行日志", "开启" if state.logging_runtime else "关闭"),
        ("交互日志", "开启" if state.logging_interaction else "关闭"),
    ]
    _print_table(ui_rows, "界面与日志")


def _secret_status(value: str) -> str:
    if not value:
        return f"[{_UI_MUTED}]未配置[/]"
    return f"[{_UI_ACCENT}]{escape(_mask(value))}[/]"


def _show_summary_screen(state: WizardState) -> None:
    _clear()
    _show_header("配置摘要", "以下为当前草稿将写入的配置（密钥只显示掩码）")
    _format_summary(state)
    _pause("按 Enter 返回主菜单...")


# ------------------------------------------------------------------ 字段配置
@dataclass(frozen=True)
class FieldSpec:
    attr: str
    label: str
    kind: str = "str"
    choices: tuple[tuple[str, str], ...] = ()
    minimum: float | None = None
    help: str = ""


_FIELD_PROVIDER = FieldSpec(
    "provider",
    "Provider",
    "choice",
    choices=(
        ("", "自动（按 model 推断）"),
        ("openai_compat", "openai_compat — OpenAI 兼容接口"),
        ("anthropic", "anthropic — Anthropic Claude"),
        ("echo", "echo — 离线回显（不需要密钥）"),
    ),
    help="留空时按 model 名称推断",
)
_FIELD_MODEL = FieldSpec("model", "Model", "model", help="支持手动输入任意模型名")
_FIELD_BASE_URL = FieldSpec("base_url", "Base URL", help="留空使用 provider 默认地址")
_FIELD_API_KEY = FieldSpec("api_key", "API Key", "secret", help="保存到 secrets.toml（0600）")
_FIELD_CONTEXT_WINDOW = FieldSpec(
    "context_window", "上下文窗口（token）", "int", minimum=0, help="0 表示未配置（自动兜底）"
)
_FIELD_MAX_TOKENS = FieldSpec("max_tokens", "输出上限 max_tokens", "int", minimum=1)
_FIELD_MAX_STEPS = FieldSpec("max_steps", "单回合最大步数", "int", minimum=1)
_FIELD_MAX_TURN = FieldSpec(
    "max_turn_seconds", "单回合时间上限（秒）", "float", minimum=0, help="0 表示不限"
)
_FIELD_PROMPT_STYLE = FieldSpec(
    "prompt_style",
    "提示词风格 prompt_style",
    "choice",
    choices=(
        ("auto", "auto — 按 provider 自动选择"),
        ("guided", "guided — 教学式规则（弱模型）"),
        ("minimal", "minimal — 精简规则（真实模型）"),
    ),
)
_FIELD_PROFILE = FieldSpec(
    "profile",
    "权限档位 profile",
    "choice",
    choices=(
        ("strict", "strict — 只读；拒绝写/执行/网络/密钥"),
        ("standard", "standard — 写与执行逐次确认（推荐）"),
        ("trusted", "trusted — 名单内命令免确认，仍受边界约束"),
        ("unrestricted", "unrestricted — 完全不询问（仅完全信任环境）"),
    ),
)
_FIELD_ALLOW_EXEC = FieldSpec(
    "allow_exec",
    "免确认命令 allow_exec",
    "list",
    help="standard 档位下这些程序名免逐次确认；逗号分隔",
)
_FIELD_SHOW_PROGRESS = FieldSpec("show_progress", "显示过程提示", "bool")
_FIELD_LOGGING_ENABLED = FieldSpec("logging_enabled", "日志总开关", "bool")
_FIELD_LOGGING_RUNTIME = FieldSpec("logging_runtime", "运行日志", "bool")
_FIELD_LOGGING_INTERACTION = FieldSpec("logging_interaction", "交互日志（含模型报文）", "bool")
_FIELD_FEISHU_ENABLED = FieldSpec(
    "feishu_enabled", "启用飞书渠道", "bool", help="关闭保存时会移除 [channels.feishu]"
)
_FIELD_FEISHU_MODE = FieldSpec(
    "feishu_mode",
    "连接模式 mode",
    "choice",
    choices=(
        ("longconn", "longconn — 长连接，无需公网（推荐）"),
        ("webhook", "webhook — 回调地址，需要公网端口"),
    ),
)
_FIELD_FEISHU_APP_ID = FieldSpec("feishu_app_id", "飞书 app_id")
_FIELD_FEISHU_APP_SECRET = FieldSpec(
    "feishu_app_secret", "飞书 app_secret", "secret", help="保存到 secrets.toml（0600）"
)
_FIELD_FEISHU_TOKEN = FieldSpec(
    "feishu_verification_token",
    "飞书 verification_token",
    "secret",
    help="仅 webhook 模式需要",
)
_FIELD_FEISHU_ALLOW = FieldSpec(
    "feishu_allow_from", "飞书 allow_from", "list", help="允许的发送者 open_id，逗号分隔"
)
_FIELD_WEIXIN_ENABLED = FieldSpec(
    "weixin_enabled", "启用微信渠道", "bool", help="关闭保存时会移除 [channels.weixin]"
)
_FIELD_WEIXIN_ALLOW = FieldSpec(
    "weixin_allow_from", "微信 allow_from", "list", help="允许的微信 id，逗号分隔"
)
_FIELD_WEIXIN_TYPING = FieldSpec("weixin_send_typing", "显示“正在输入”", "bool")
_FIELD_WEIXIN_URL = FieldSpec("weixin_markbot_url", "markbot_url")

MODEL_FIELDS = (
    _FIELD_PROVIDER,
    _FIELD_MODEL,
    _FIELD_BASE_URL,
    _FIELD_API_KEY,
    _FIELD_CONTEXT_WINDOW,
    _FIELD_MAX_TOKENS,
    _FIELD_MAX_STEPS,
    _FIELD_MAX_TURN,
    _FIELD_PROMPT_STYLE,
)
PERMISSION_FIELDS = (_FIELD_PROFILE, _FIELD_ALLOW_EXEC)
UI_FIELDS = (
    _FIELD_SHOW_PROGRESS,
    _FIELD_LOGGING_ENABLED,
    _FIELD_LOGGING_RUNTIME,
    _FIELD_LOGGING_INTERACTION,
)
FEISHU_FIELDS = (
    _FIELD_FEISHU_ENABLED,
    _FIELD_FEISHU_MODE,
    _FIELD_FEISHU_APP_ID,
    _FIELD_FEISHU_APP_SECRET,
    _FIELD_FEISHU_TOKEN,
    _FIELD_FEISHU_ALLOW,
)
WEIXIN_FIELDS = (
    _FIELD_WEIXIN_ENABLED,
    _FIELD_WEIXIN_ALLOW,
    _FIELD_WEIXIN_TYPING,
    _FIELD_WEIXIN_URL,
)


def _field_visible(state: WizardState, spec: FieldSpec) -> bool:
    if spec.attr == "feishu_enabled":
        return True
    if spec.attr.startswith("feishu_"):
        if not state.feishu_enabled:
            return False
        if spec.attr == "feishu_verification_token":
            return state.feishu_mode == "webhook" or bool(state.feishu_verification_token)
        return True
    if spec.attr == "weixin_enabled":
        return True
    if spec.attr.startswith("weixin_"):
        return state.weixin_enabled
    return True


def _format_field(state: WizardState, spec: FieldSpec, *, rich: bool = True) -> str:
    value = getattr(state, spec.attr)
    if spec.kind == "secret":
        if not value:
            return f"[{_UI_MUTED}]未配置[/]" if rich else "未配置"
        masked = _mask(str(value))
        return f"[{_UI_ACCENT}]{masked}[/]" if rich else masked
    if spec.kind == "bool":
        text = "开启" if value else "关闭"
        if not rich:
            return text
        return f"[{_UI_SUCCESS}]{text}[/]" if value else f"[{_UI_MUTED}]{text}[/]"
    if spec.kind == "list":
        text = ", ".join(str(item) for item in value) if value else "（空）"
        return escape(text) if rich else text
    if spec.kind == "choice":
        for option_value, display in spec.choices:
            if option_value == value:
                return escape(display) if rich else display
        return escape(str(value)) if rich else str(value)
    if spec.attr == "context_window" and not value:
        text = "未配置（自动兜底）"
        return f"[{_UI_MUTED}]{text}[/]" if rich else text
    if spec.attr == "base_url" and not value:
        if _resolved_provider_kind(state) == "echo":
            text = "（离线回显不需要地址）"
        else:
            text = f"（默认：{_default_base_url(state)}）"
        return f"[{_UI_MUTED}]{escape(text)}[/]" if rich else text
    if spec.kind in {"int", "float"}:
        return str(value)
    text = str(value)
    if not text:
        text = "（空）"
        return f"[{_UI_MUTED}]{text}[/]" if rich else text
    return escape(text) if rich else text


def _edit_field(state: WizardState, spec: FieldSpec) -> bool:
    current = getattr(state, spec.attr)
    if spec.kind == "secret":
        result = _input_secret_value(spec.label, str(current))
    elif spec.kind == "model":
        kind = _resolved_provider_kind(state)
        result = _input_model(spec.label, str(current), kind, state.base_url)
    elif spec.kind == "int":
        minimum = None if spec.minimum is None else int(spec.minimum)
        result = _input_int(spec.label, int(current), minimum=minimum)
    elif spec.kind == "float":
        result = _input_float(spec.label, float(current), minimum=spec.minimum)
    elif spec.kind == "bool":
        result = _input_bool(spec.label, bool(current))
    elif spec.kind == "list":
        result = _input_list(spec.label, list(current))
    elif spec.kind == "choice":
        result = _input_choice(spec.label, str(current), spec.choices)
    else:
        prompt = f"{spec.label}（{spec.help}）" if spec.help else spec.label
        result = _input_text(prompt, str(current))
    if result is _BACK_PRESSED:
        return False
    if isinstance(result, str):
        result = result.strip()
    if (
        spec.kind == "bool"
        and spec.attr == "feishu_enabled"
        and result
        and state.feishu_mode not in {"longconn", "webhook"}
    ):
        # 新启用飞书时给一个推荐默认模式；已有配置保持原值
        state.feishu_mode = "longconn"
    if result != current:
        setattr(state, spec.attr, result)
        return True
    return False


def _show_field_table(state: WizardState, specs: list[FieldSpec], title: str) -> None:
    rows = [(spec.label, _format_field(state, spec, rich=True)) for spec in specs]
    _print_table(rows, title)


def _configure_section(
    state: WizardState,
    fields: tuple[FieldSpec, ...],
    title: str,
    subtitle: str = "",
) -> None:
    last_attr: str | None = None
    while True:
        _clear()
        _show_header(title, subtitle)
        visible = [spec for spec in fields if _field_visible(state, spec)]
        _show_field_table(state, visible, title)
        choices = [
            f"{spec.label}: {_format_field(state, spec, rich=False)}" for spec in visible
        ]
        choices.append("← 完成返回")
        default = None
        if last_attr:
            for spec, choice in zip(visible, choices[:-1], strict=True):
                if spec.attr == last_attr:
                    default = choice
                    break
        answer = _select_with_back("选择要修改的配置项：", choices, default=default)
        if answer is _BACK_PRESSED or answer is None or answer == "← 完成返回":
            return
        try:
            index = choices.index(answer)
        except ValueError:
            continue
        if index >= len(visible):
            return
        spec = visible[index]
        last_attr = spec.attr
        try:
            changed = _edit_field(state, spec)
        except KeyboardInterrupt:
            continue
        if changed:
            console.print(f"[{_UI_SUCCESS}]✓[/] 已更新 {escape(spec.label)}")


# ------------------------------------------------------------------ 快速配置
@dataclass(frozen=True)
class _QuickProvider:
    label: str
    provider: str
    base_url: str
    suggested_model: str
    custom: bool = False


_QUICK_PROVIDERS: tuple[_QuickProvider, ...] = (
    _QuickProvider(
        "DeepSeek（OpenAI 兼容 · 推荐）",
        "openai_compat",
        "https://api.deepseek.com/v1",
        "deepseek-4.1-flash",
    ),
    _QuickProvider(
        "Anthropic（Claude）",
        "anthropic",
        "https://api.anthropic.com",
        "claude-sonnet-4-5",
    ),
    _QuickProvider(
        "OpenAI（GPT）",
        "openai_compat",
        "https://api.openai.com/v1",
        "gpt-4.1",
    ),
    _QuickProvider(
        "OpenAI 兼容网关（自定义地址）",
        "openai_compat",
        "",
        "",
        custom=True,
    ),
    _QuickProvider("离线 echo（无需密钥）", "echo", "", "echo"),
)


def _quick_provider_default(state: WizardState) -> str:
    kind = _resolved_provider_kind(state)
    if kind == "echo":
        return _QUICK_PROVIDERS[4].label
    if kind == "anthropic":
        return _QUICK_PROVIDERS[1].label
    base = state.base_url.lower()
    if "deepseek" in base or "deepseek" in state.model.lower() or (
        not base and kind == "openai_compat"
    ):
        return _QUICK_PROVIDERS[0].label
    if "openai.com" in base:
        return _QUICK_PROVIDERS[2].label
    return _QUICK_PROVIDERS[3].label


def _quick_model_default(state: WizardState, preset: _QuickProvider) -> str:
    same_provider = (
        _resolved_provider_kind(state)
        == preset.provider
    )
    if same_provider and state.model and preset.provider != "echo":
        return state.model
    if preset.suggested_model:
        return preset.suggested_model
    return state.model if same_provider else ""


def _require_nonempty(text: str) -> Any:
    return True if str(text).strip() else "不能为空"


def _configure_quick_start(state: WizardState) -> str:
    """快速配置；返回 save/back/discard，成功时把草稿写回 state。"""
    draft = copy.deepcopy(state)
    provider_labels = [preset.label for preset in _QUICK_PROVIDERS] + ["← 返回主菜单"]
    preset_by_label = {preset.label: preset for preset in _QUICK_PROVIDERS}

    while True:
        _clear()
        _show_header(
            "快速配置",
            "选择模型服务、填写凭据和模型，再设置权限档位；3 步完成。",
        )
        _show_progress(1)
        selected = _select_with_back(
            "选择模型服务：",
            provider_labels,
            default=_quick_provider_default(draft),
        )
        if selected is _BACK_PRESSED or selected is None or selected == "← 返回主菜单":
            return "back"
        preset = preset_by_label.get(selected)
        if preset is None:
            continue

        if preset.custom:
            default_base = draft.base_url if draft.base_url else "https://api.openai.com/v1"
            raw_base = _input_text("Base URL", default_base, validate=_require_nonempty)
            if raw_base is _BACK_PRESSED:
                continue
            base_url = str(raw_base).strip()
        else:
            base_url = preset.base_url

        same_provider = (
            _resolved_provider_kind(draft) == preset.provider
        )
        if preset.provider == "echo":
            api_key = draft.api_key
        else:
            current_key = draft.api_key if same_provider else ""
            secret = _input_secret_value(f"{preset.label} API Key", current_key)
            if secret is _BACK_PRESSED:
                continue
            api_key = str(secret)

        model = _input_model(
            "Model ID",
            _quick_model_default(draft, preset),
            preset.provider,
            base_url,
        )
        if model is _BACK_PRESSED:
            continue
        if not model.strip():
            console.print(f"[{_UI_ERROR}]! Model ID 不能为空[/]")
            _pause()
            continue

        draft.provider = preset.provider
        draft.base_url = "" if preset.provider == "echo" else base_url
        draft.api_key = api_key
        draft.model = model.strip()
        break

    profile_labels = [
        _profile_label("strict"),
        _profile_label("standard"),
        _profile_label("trusted"),
        _profile_label("unrestricted"),
    ]
    profile_by_label = {
        _profile_label(profile): profile for profile in PROFILES
    }
    while True:
        _clear()
        _show_header(
            "快速配置",
            "选择权限档位。之后可以在高级配置里细调命令放行名单与渠道。",
        )
        _show_progress(2)
        current_label = _profile_label(draft.profile)
        picked = _select_with_back(
            "选择权限档位：",
            profile_labels,
            default=current_label if current_label in profile_labels else profile_labels[1],
        )
        if picked is _BACK_PRESSED or picked is None:
            return "back"
        profile = profile_by_label.get(picked, "standard")
        if profile == "unrestricted":
            console.print(
                f"[{_UI_ERROR}]警告：unrestricted 档位完全不询问确认，"
                "模型可无确认执行任意命令。只应在完全信任的本机环境使用。[/]"
            )
            if not _confirm_plain("确认使用 unrestricted 档位？", default=False):
                continue
        draft.profile = profile
        break

    while True:
        _clear()
        _show_progress(3)
        _show_header("确认保存", "检查以下配置，确认无误后保存并退出。")
        _format_summary(draft)
        errors = validate_state(draft)
        if errors:
            console.print(
                Panel(
                    "\n".join(f"[{_UI_ERROR}]✗[/] {escape(error)}" for error in errors),
                    title=f"[bold {_UI_ERROR}]配置校验未通过[/]",
                    border_style=_UI_ERROR,
                )
            )
        choices = ["保存并退出", "返回修改", "放弃更改"]
        if errors:
            choices = ["返回修改", "放弃更改"]
        action = _select_with_back("接下来怎么做？", choices, default=choices[0])
        if action is _BACK_PRESSED or action is None:
            return "back"
        if action == "放弃更改":
            return "discard"
        if action == "返回修改":
            return "back"
        if errors:
            continue
        state.__dict__.update(copy.deepcopy(draft.__dict__))
        return "save"


def _confirm_plain(prompt: str, *, default: bool = False) -> bool:
    q = _get_questionary()
    value = _ask_prompt(q.confirm(prompt, default=default, style=_style()))
    return bool(default if value is None else value)


# ------------------------------------------------------------------ 高级配置
def _configure_channels(state: WizardState) -> None:
    last: str | None = None
    while True:
        _clear()
        _show_header(
            "聊天渠道",
            "飞书 / 微信渠道均为外置进程，保存后由 gateway 托管启动。",
        )
        choices = ["飞书渠道", "微信渠道", "← 返回"]
        answer = _select_with_back("选择渠道：", choices, default=last)
        if answer is _BACK_PRESSED or answer is None or answer == "← 返回":
            return
        last = answer
        if answer == "飞书渠道":
            _configure_section(
                state,
                FEISHU_FIELDS,
                "飞书渠道",
                "longconn 无需公网；webhook 需要公网回调与 verification_token。",
            )
        elif answer == "微信渠道":
            _configure_weixin(state)


def _configure_weixin(state: WizardState) -> None:
    while True:
        _clear()
        _show_header(
            "微信渠道",
            "个人微信通过 iLink 长轮询收发消息；首次使用需扫码登录。",
        )
        stat = (
            f"[{_UI_SUCCESS}]已启用[/]" if state.weixin_enabled
            else f"[{_UI_MUTED}]未启用[/]"
        )
        _print_table(
            [
                ("状态", stat),
                ("allow_from", escape(", ".join(state.weixin_allow_from) or "（空）")),
                ("markbot_url", escape(state.weixin_markbot_url)),
            ],
            "微信渠道",
        )
        choices = ["编辑配置", "扫码登录（运行 channel.py --login）", "← 返回"]
        answer = _select_with_back("微信渠道：", choices, default=choices[0])
        if answer is _BACK_PRESSED or answer is None or answer == "← 返回":
            return
        if answer == "编辑配置":
            _configure_section(
                state,
                WEIXIN_FIELDS,
                "微信渠道设置",
                "关闭并保存会移除 [channels.weixin]；allow_from 为空将拒绝所有发送者。",
            )
        elif answer == "扫码登录（运行 channel.py --login）":
            _run_weixin_login()


def _run_weixin_login() -> None:
    from markbot._resources import bundled_path
    from markbot.kernel.config import markbot_home

    script = bundled_path("channels", "weixin", "channel.py")
    if not script.is_file():
        console.print(f"[{_UI_ERROR}]找不到微信渠道脚本：{escape(str(script))}[/]")
        _pause()
        return
    console.print(
        Panel(
            f"运行：{escape(str(script))} --login\n"
            "按提示扫码；完成后返回本向导继续保存配置。",
            title=f"[bold {_UI_TEXT}]微信扫码登录[/]",
            border_style=_UI_BORDER,
        )
    )
    env = dict(os.environ)
    env.setdefault("MARKBOT_HOME", str(markbot_home()))
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--login"],
            env=env,
            check=False,
        )
    except OSError as exc:
        console.print(f"[{_UI_ERROR}]启动登录失败：{escape(str(exc))}[/]")
        _pause()
        return
    if result.returncode == 0:
        console.print(f"[{_UI_SUCCESS}]✓ 扫码登录完成[/]")
    else:
        console.print(
            f"[{_UI_WARN}]! 登录未完成（退出码 {result.returncode}），可稍后重试[/]"
        )
    _pause()


def _configure_advanced(state: WizardState) -> None:
    last: str | None = None
    choices = [
        "[M] 模型服务",
        "[P] 权限与安全",
        "[C] 聊天渠道",
        "[U] 界面与日志",
        "[V] 查看配置摘要",
        "← 返回主菜单",
    ]
    while True:
        _clear()
        _show_header(
            "高级配置",
            "逐项调整模型、权限、渠道与界面/日志设置；随时可以 ← 返回上一级。",
        )
        answer = _select_with_back(
            "选择要配置的项目：",
            choices,
            default=last,
        )
        if answer is _BACK_PRESSED or answer is None or answer == "← 返回主菜单":
            return
        last = answer
        if answer == "[M] 模型服务":
            _configure_section(
                state,
                MODEL_FIELDS,
                "模型服务",
                "修改 provider / model / base_url 等；API Key 只写入 secrets.toml。",
            )
        elif answer == "[P] 权限与安全":
            _configure_section(
                state,
                PERMISSION_FIELDS,
                "权限与安全",
                "档位只决定询问策略；能力边界与受保护目录始终生效。",
            )
        elif answer == "[C] 聊天渠道":
            _configure_channels(state)
        elif answer == "[U] 界面与日志":
            _configure_section(state, UI_FIELDS, "界面与日志")
        elif answer == "[V] 查看配置摘要":
            _show_summary_screen(state)


# ------------------------------------------------------------------ 主流程
def _prompt_exit(has_changes: bool) -> str:
    if not has_changes:
        return "discard"
    answer = _select_with_back(
        "有未保存的更改，如何处理？",
        ["[S] 保存并退出", "[X] 放弃更改", "[R] 继续编辑"],
        default="[R] 继续编辑",
    )
    if answer == "[S] 保存并退出":
        return "save"
    if answer == "[X] 放弃更改":
        return "discard"
    return "resume"


def _build_changes(
    state: WizardState,
    original: WizardState,
    config_data: dict[str, Any],
) -> Any:
    errors = validate_state(state)
    if errors:
        _clear()
        _show_header("无法保存配置", "请先修正以下问题：")
        for error in errors:
            console.print(f"[{_UI_ERROR}]✗[/] {escape(error)}")
        _pause("按 Enter 返回...")
        return _INVALID
    return state.diff(original, config_data)


def run_config_wizard(cfg: Config, config_data: dict[str, Any]) -> WizardChanges | None:
    """运行交互式配置向导；返回待写入差异，放弃或取消返回 None。"""
    _get_questionary()  # 依赖缺失时尽早抛出可读错误
    state = WizardState.from_config(cfg)
    original = copy.deepcopy(state)

    while True:
        _clear()
        _show_banner()
        dirty = state != original
        choices = [
            "[Q] 快速配置（推荐）",
            "[A] 高级配置",
            "[V] 查看配置摘要",
        ]
        if dirty:
            choices.extend(["[S] 保存并退出", "[X] 放弃更改"])
        else:
            choices.append("[X] 退出")
        answer = _select_with_back(
            "你想做什么？",
            choices,
            default=choices[0],
        )
        if answer is _BACK_PRESSED or answer is None:
            action = _prompt_exit(dirty)
            if action == "save":
                changes = _build_changes(state, original, config_data)
                if changes is _INVALID:
                    continue
                return changes
            if action == "discard":
                return None
            continue

        if answer == "[Q] 快速配置（推荐）":
            outcome = _configure_quick_start(state)
            if outcome == "save":
                changes = _build_changes(state, original, config_data)
                if changes is _INVALID:
                    continue
                return changes
            if outcome == "discard":
                return None
            continue
        if answer == "[A] 高级配置":
            _configure_advanced(state)
            continue
        if answer == "[V] 查看配置摘要":
            _show_summary_screen(state)
            continue
        if answer == "[S] 保存并退出":
            changes = _build_changes(state, original, config_data)
            if changes is _INVALID:
                continue
            return changes
        if answer in {"[X] 退出", "[X] 放弃更改"}:
            return None


__all__ = [
    "WizardChanges",
    "WizardState",
    "run_config_wizard",
    "validate_state",
]
