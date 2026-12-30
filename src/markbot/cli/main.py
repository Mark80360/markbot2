"""MarkBot2 CLI：chat / selftest / doctor / trust / reload / optimize / rollback / serve / gateway。"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any

from markbot import __version__
from markbot.api import style
from markbot.api.ui import ConsoleUI, NullUI
from markbot.cli.config_cmd import config_command
from markbot.cli.eval_cmd import eval_command
from markbot.cli.gateway import gateway_command
from markbot.cli.ops import backup_command, ensure_version_stamp, restore_command
from markbot.cli.secrets_cmd import _atomic_write_private, dump_secrets, secrets_command
from markbot.cli.service import service_command
from markbot.cli.sessions_cmd import sessions_command
from markbot.cli.ui import CliUI
from markbot.cron.cli import cron_command
from markbot.kernel import gateway_log, local_auth
from markbot.kernel.app import Kernel
from markbot.kernel.config import (
    ALLOW_PLAINTEXT_ENV,
    Config,
    PlaintextSecretsError,
    enforce_secret_policy,
    load_config,
    load_projects,
    markbot_home,
    read_secrets_file,
    save_project,
    valid_project_name,
)
from markbot.kernel.loop import TurnResult
from markbot.kernel.permissions import parse_capabilities, uncovered_capabilities
from markbot.kernel.providers import EchoProvider, ProviderError, build_provider
from markbot.kernel.registry import discover_packages, package_manifest
from markbot.kernel.runtime_view import SkillMeta, parse_skill
from markbot.kernel.trust import TrustStore
from markbot.memory.consolidator import Consolidator
from markbot.memory.consolidator import list_snapshots as list_memory_snapshots
from markbot.memory.consolidator import restore_snapshot as restore_memory_snapshot
from markbot.memory.journal import Journal, load_cursor
from markbot.memory.lifespan import split_meta
from markbot.memory.lifespan import status as lifespan_status
from markbot.memory.store import MemoryStore
from markbot.optimizer.gate import illegal_paths
from markbot.optimizer.run import OptimizerSettings, optimize
from markbot.optimizer.snapshots import list_snapshots, restore_snapshot
from markbot.schema.locking import learned_write_lock
from markbot.server.http import (
    _ChatConfirmUI,
    _hook_url,
    _idle_archive_loop,
    _memory_idle_loop,
    _resolve_confirm,
    _runtime_fingerprint,
    _sanitize_grants,
    _watch_runtime,
    run_server,
)

HELP = """MarkBot —— 跑在本机的自托管个人 AI 助手（极薄 Kernel + 四条扩展车道）

用法：
  markbot init [--force] [--home DIR] [--model M] [--base-url URL]
               [--provider P] [--api-key KEY] [--profile strict|standard|trusted|unrestricted]
                                 初始化 ~/.markbot（默认最宽松档位；终端里会向导填写模型服务）
  markbot config [--home DIR] [--restart|--no-restart]
                 [--provider P] [--model M] [--base-url URL] [--api-key KEY]
                 [--profile strict|standard|trusted|unrestricted]
                                 配置向导：交互更新模型服务、权限档位与渠道配置；
                                 保存后可引导重启 gateway / 服务让配置生效；也可带参数直接更新
  markbot "你的请求"            一次性执行
  markbot chat                  交互式会话（/help、/skill:<name>、/skills、/exit）
  markbot selftest              自检（含依赖方向与故障注入）
  markbot doctor [--validate] [--learned-paths]
  markbot skills                列出可用技能
  markbot skills import <目录|SKILL.md> [--force] [--source S] [--slug S] [--version V]
                                导入技能到 learned 并记录 provenance（来源/版本/hash）
  markbot packages              列出分发包与信任状态
  markbot trust <name> [--project] [--revoke] [--diff]
                                --diff 只展示与已批准版本的文件级变更清单，不批准
  markbot reload                重新合成运行时视图
  markbot cron list|add|run|history
                                管理定时任务（调度器在 serve/gateway 进程里运行）
  markbot optimize [--dry-run] [--k N] [--approve-skills] [--gate-suites coding,browser]
  markbot rollback [--list] [--to HASH]
  markbot memory status|search|consolidate|restore
                                查看、检索、整理与回滚长期记忆
  markbot serve [--port 8787] [--host 127.0.0.1] [--allow-remote]
  markbot gateway start|run|stop|restart|status
                                后台托管 HTTP 入口与已配置的渠道（日志在 ~/.markbot/gateway/）；
                                run = 前台守护模式（子进程退出自动拉起）
  markbot project add <名称> <路径> | list | remove <名称>
                                登记项目；聊天里 /project <名称> 切换，CLI 用 --project <名称>
  markbot eval --suite coding|browser [--case 名称] [--json] [--keep] [--max-cases N]
               [--record] [--fail-on-regression] [--baseline FILE] [--min-ratio X]
                                评测：编码（evals/coding/ 小仓库 + 测试判分）、浏览器（evals/browser/）；
                                --record 写入趋势，--fail-on-regression 与上次比较
  markbot eval --trend [--suite coding]
                                查看评测趋势（<home>/logs/optimizer.jsonl）
  markbot stats [--days 7] [--json]
                                按天统计回合、失败率、工具失败、token 与定时任务
  markbot service install|uninstall|status [--dry-run]
                                开机自启：Linux systemd 用户服务 / Windows 计划任务
  markbot sessions status|migrate [--dry-run]
                                会话归档存储统计；清理可从 events.jsonl 重建的派生文件
  markbot secrets status|migrate [--dry-run]
  markbot backup [--out FILE] [--home DIR] [--include-secrets]
                                打包 home 关键目录（默认不含密钥，含 manifest 校验）
  markbot restore <备份文件> [--home DIR] [--force]
                                校验 manifest 后恢复；serve 运行中默认拒绝
                                检查 / 迁移 config.toml 里的明文密钥到 secrets.toml（0600）
  --allow-plaintext-secrets     全局选项：config.toml 含明文密钥时仍允许启动（临时放行）

配置：
  ~/.markbot/config.toml        模型、权限、包与优化器配置（markbot init 生成）
  ~/.markbot/trust.json         包信任表
  ~/.markbot/secrets.toml       密钥（api_key、[secrets]、渠道密钥），权限 0600

环境变量：
  MARKBOT_HOME                  覆盖 ~/.markbot
"""


# --------------------------------------------------------------------- helpers
def _load() -> Config | None:
    try:
        return load_config()
    except (tomllib.TOMLDecodeError, OSError) as exc:
        print(f"error: 配置读取失败: {exc}", file=sys.stderr)
        return None


def _build(
    *,
    ui=None,
    include_packages: bool = True,
    provider=None,
    home: Path | None = None,
    learned_dir: Path | None = None,
    workspace: Path | None = None,
    inject_failure: str | None = None,
    require_provider: bool = True,
    gateway_logs: bool = False,
    enforce_secrets: bool = False,
) -> Kernel | None:
    cfg = _load()
    if cfg is None:
        return None
    if enforce_secrets:
        # 对话/服务入口：config.toml 含明文密钥时拒绝启动（ADR 0009）
        try:
            enforce_secret_policy(cfg)
        except PlaintextSecretsError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return None
    if isinstance(ui, ConsoleUI):
        ui.show_status = cfg.ui.show_progress
    if home is not None:
        cfg.home = home
    if provider is None:
        ui = ui or NullUI()
        try:
            provider = build_provider(cfg, cfg.secrets)
        except ProviderError as exc:
            if require_provider:
                print(f"error: {exc}", file=sys.stderr)
                print(
                    '提示：在 config.toml 设置 provider = "echo" 可离线演示。',
                    file=sys.stderr,
                )
                return None
            provider = EchoProvider()
        kernel = Kernel.build(
            config=cfg,
            provider=provider,
            ui=ui,
            include_packages=include_packages,
            learned_dir=learned_dir,
            workspace=workspace,
            inject_failure=inject_failure,
            gateway_logs=gateway_logs,
            provider_from_config=True,
        )
    else:
        kernel = Kernel.build(
            config=cfg,
            provider=provider,
            ui=ui or NullUI(),
            include_packages=include_packages,
            learned_dir=learned_dir,
            workspace=workspace,
            inject_failure=inject_failure,
            gateway_logs=gateway_logs,
        )
    return kernel


def _print_summary(kernel: Kernel) -> None:
    summary = kernel.summary()
    print(
        f"provider={type(kernel.provider).__name__} "
        f"tools={summary['tools']} skills={summary['skills']} "
        f"commands={summary['commands']} packages={summary['packages']}"
    )
    for warning in kernel.warnings:
        print(f"warning: {warning}", file=sys.stderr)


def _print_banner(kernel: Kernel, project: str | None = None) -> None:
    """交互会话开头的概览：一眼看清用什么模型、什么权限、有哪些能力。"""
    if not style.enabled():
        _print_summary(kernel)
        return
    cfg = kernel.config
    summary = kernel.summary()
    rows = [
        ("provider", type(kernel.provider).__name__),
        ("model", cfg.agent.model or "（未配置）"),
    ]
    if project:
        rows.append(("项目", project))
    rows.append(("权限", cfg.permissions.profile))
    rows.append(
        (
            "能力",
            f"{summary.get('tools', 0)} 工具 / {summary.get('skills', 0)} 技能 / "
            f"{summary.get('commands', 0)} 命令",
        )
    )
    label_width = max(style.width(label) for label, _ in rows)
    body = [
        f"{style.paint(label, 'gray')}{' ' * (label_width - style.width(label))}   {value}"
        for label, value in rows
    ]
    # flush：banner 走 stdout、状态与告警走 stderr，重定向时也保持先后顺序。
    for line in style.box(body, title=f"MarkBot {__version__}"):
        print(f"  {line}", flush=True)
    for warning in kernel.warnings:
        print(f"  {style.paint('warning:', 'yellow', 'bold')} {warning}", file=sys.stderr)


_CHAT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "显示本帮助"),
    ("/new", "结束当前会话，下一条输入开启新会话"),
    ("/session", "显示当前会话 id"),
    ("/skills", "列出可用技能"),
    ("/skill:<name> [补充]", "直接运行技能"),
    ("/exit, /quit", "退出"),
)

_STOP_REASONS = {
    "max_steps": "达到步数上限",
    "budget": "预算用尽",
    "cancelled": "已取消",
    "blocked": "被事件拦截",
    "guarded": "被守卫拦截",
    "empty": "模型未返回内容",
    "error": "出错",
}


def _print_chat_help() -> None:
    if not style.enabled():
        for name, desc in _CHAT_COMMANDS:
            print(f"{name}  {desc}")
        return
    name_width = max(style.width(name) for name, _ in _CHAT_COMMANDS)
    print()
    for name, desc in _CHAT_COMMANDS:
        padded = style.paint(style.pad(name, name_width), "cyan")
        print(f"  {padded}   {style.paint(desc, 'gray')}")


def _skill_lines(metas: list[SkillMeta], *, show_path: bool) -> list[str]:
    """技能列表：名称列对齐，描述与来源分列；终端不支持着色时仍是等宽文本。"""
    if not metas:
        return []
    name_width = max(style.width(meta.name) for meta in metas)
    lines = []
    for meta in metas:
        name = style.paint(style.pad(meta.name, name_width), "cyan")
        source = style.paint(f"[{meta.source}]", "gray")
        line = f"  {name}  {meta.description}  {source}"
        if show_path:
            line += f" {style.paint(str(meta.path), 'gray')}"
        lines.append(line)
    return lines


def _format_tokens(value: int) -> str:
    if value < 1000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}k"
    return f"{value / 1_000_000:.1f}m"


def _print_turn_footer(result: TurnResult, elapsed: float, styled: bool) -> None:
    """回合结束后的单行摘要；纯文本模式下不输出，保持管道干净。"""
    if not styled:
        return
    parts = [f"{elapsed:.1f}s"]
    if result.tool_calls:
        parts.append(f"{result.tool_calls} 个工具调用")
    tokens_in = int(result.total_usage.get("tokens_in", 0) or 0)
    tokens_out = int(result.total_usage.get("tokens_out", 0) or 0)
    if tokens_in or tokens_out:
        parts.append(f"{_format_tokens(tokens_in)} in / {_format_tokens(tokens_out)} out")
    line = style.paint(" · ".join(parts), "gray")
    if result.stopped_reason and result.stopped_reason != "completed":
        label = _STOP_REASONS.get(result.stopped_reason, result.stopped_reason)
        line += style.paint(f" · {label}", "yellow")
    print(f"  {line}")


DEFAULT_SECRETS = """\
# MarkBot 密钥文件：权限必须是 0600，不要提交、同步或分享。
# 结构与 config.toml 相同，加载时叠加在 config.toml 之上。
[agent]
# api_key = ""

[secrets]
# FEISHU_APP_SECRET = ""
"""

DEFAULT_DIRS = (
    "packages",
    "learned",
    "snapshots",
    "sessions",
    "cron",
    "optimizer",
    "optimizer/runs",
    "optimizer/rejected",
    "logs",
    "cache",
    "memory",
)

DEFAULT_MODEL = "deepseek-4.1-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_PROFILE = "standard"
PROFILES = ("strict", "standard", "trusted", "unrestricted")
# 免逐次确认的程序只放只读类（行为变化：旧默认含 curl/git/python/rm 类
# 写与执行程序，等于 standard 档位也大面积免确认）。写文件、联网、解释器、
# 包管理等一律逐次确认；确需免确认请用户自己往 allow_exec 里加。
DEFAULT_ALLOW_EXEC = (
    "date", "ls", "cat", "head", "tail", "wc", "grep", "sort", "uniq",
    "cut", "file", "stat", "du", "df", "which", "pwd", "tr", "ps", "pgrep", "ss",
)

_CONFIG_HEADER = """\
# MarkBot 用户配置（由 `markbot init` 生成，可自由修改）
# 默认档位 standard：写文件、执行命令逐次确认（只读类命令免确认，
# 受保护目录禁止访问）。trusted = 仅名单内命令免确认；unrestricted =
# 完全不询问（危险，模型可无确认执行任意命令），只在完全信任时手动开启。
"""

_AGENT_SECTION = """\
[agent]
provider = "{provider}"                  # openai_compat | anthropic | echo；留空按 model 推断
model = "{model}"
base_url = "{base_url}"                  # 覆盖默认接口地址；同一网关换模型只改 model
# api_key 不写在这里：放到 secrets.toml，或写 "env:OPENAI_API_KEY"
max_tokens = 16384             # 单次回复的输出上限（不要填成上下文窗口大小）
# temperature = 1.0              # 采样温度（0-2）；不写则不发送、用服务端默认值
max_steps = 100
max_tool_calls = 200           # 单回合工具调用总数上限；超限时只执行预算内的调用，其余跳过并收尾
max_turn_seconds = 600         # 单回合墙钟上限（秒）；到 70% 提醒收尾，到时停止并返回当前结果；0 = 不限
explore_streak_limit = 8       # 同一工具连续调用多少步后提醒模型停止无谓试探
tool_timeout_s = 60
request_timeout_s = 120        # 单次模型请求超时
max_retries = 2                # 模型请求失败后的重试次数（总尝试 = max_retries + 1）
retry_backoff_s = 2            # 重试退避基数，第 n 次重试等待 base * 2^(n-1) 秒
parallel_tools = true
context_window = 131072        # 模型上下文窗口（token），与输出上限 max_tokens 是两回事
context_budget_ratio = 0.8     # 用量达到 context_window 的 80% 时触发上下文压缩
tool_result_max_chars = 6000   # 单条工具结果超限落盘，上下文只留预览与路径
prompt_style = "auto"          # auto | guided | minimal：真实模型默认 minimal（少教学、少提醒）
# Anthropic thinking：off | enabled | adaptive；enabled 时思考预算见下
thinking = "off"
thinking_budget_tokens = 0     # 0 = 自动（约为 max_tokens 的一半，至少 1024）
reasoning_effort = ""          # OpenAI 兼容网关：low | medium | high 等；留空不发送
parallel_tool_calls = true     # false 时显式要求 provider 不要并行调用工具
history_dedupe = false         # 改写历史去重会破坏 prompt cache，默认关闭
# expose_debug_tools = false   # 是否把 echo 等测试工具发给模型；默认真实模型隐藏、离线/测试保留

"""

_PERMISSIONS_SECTION = """\
[permissions]
profile = "{profile}"           # strict | standard | trusted | unrestricted（完全不询问）
confirm_on_write = true        # 只在 standard 档位生效；unrestricted 一律直接放行
confirm_on_exec = true
trusted_exec = "listed"        # trusted 档位下仅 allow_exec / allow_commands 名单内免确认
# 免逐次确认的命令：按程序名（allow_exec）或整条命令前缀（allow_commands，* 结尾）
allow_exec = {allow_exec}
# allow_commands = ["curl -s http://127.0.0.1:11235/*"]

"""

_CONFIG_REST = """\
[packages]
allow_project_packages = false # 允许加载 <project>/.markbot/ 下的包
trust_repo_from_git = false    # 仓库内置包不靠 git 提交状态自动信任，需 markbot trust 批准

# MCP server（需要安装可选依赖：pip install "markbot[mcp]"）
# [tools.mcp_servers.filesystem]
# type = "stdio"                # stdio | sse | streamableHttp；留空按 command/url 推断
# command = "npx"
# args = ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
# enabled_tools = ["*"]         # ["*"] = 全部能力；指定名单时只注册这些工具，不注册资源/提示
# expose = "deferred"           # 默认按需加载（load_tools）；"direct" 常驻上下文
# tool_timeout = 30             # 单次调用超时（秒）
#
# [tools.mcp_servers.remote]
# url = "https://example.com/mcp"
# headers = { Authorization = "Bearer ${MCP_TOKEN}" }  # ${VAR} 从进程环境变量展开

# 供技能/扩展通过 secret:<name> 读取的密钥，不进模型上下文。
# 取值请写在 secrets.toml（0600）里；这里只适合写 "env:NAME" 形式的引用。
[secrets]
# EXAMPLE_KEY = "env:EXAMPLE_KEY"

[ui]
show_progress = true           # 是否推送过程提示（CLI 交互与渠道进度）；false 只看最终答案

# 按日期写入 ~/.markbot/logs/{runtime,interaction}/YYYY-MM-DD.md
[logging]
enabled = true
runtime = true
interaction = false            # 交互日志含完整模型报文（已脱敏），排查问题时再打开
retention_days = 30            # runtime / gateway 按日文件保留天数
interaction_retention_days = 7
max_total_mb = 500             # logs/ + gateway/ 总量上限，超出从最旧的交互日志开始删

[optimizer]
enabled = true
k = 1
max_rollouts_per_task = 4
max_sessions_per_task = 3
max_tasks_per_run = 5
idle_minutes = 30
min_eval_cases = 10            # 回归集少于此数不晋升
llm_judge = false              # 用当前模型给 llm_judge 检查打分

# 定时任务：调度器在 `markbot serve` / `markbot gateway start` 里运行
[cron]
enabled = true
default_delivery = "auto"      # auto | none | channel
# timezone = "Asia/Shanghai"   # cron 表达式默认时区，留空用本机时区

# 长期记忆：常驻块每轮注入；整理器只读会话归档，写入仍走同一套白名单与校验
[memory]
enabled = true
auto_consolidate = true        # serve/gateway 空闲时自动整理（Dream）
idle_minutes = 120             # Dream 整理周期（分钟）；0 表示关闭
idle_archive_minutes = 15      # 长驻会话空闲多久后归档快照；0 表示关闭
max_sessions_per_run = 20
resident_max_chars = 6000      # memory.md 注入上限（超过上下文窗口 5% 时自动收紧）
index_max_chars = 2000         # wiki 索引注入上限
search_max_chars = 4096        # memory_search 单次返回的字符上限
# 分节预算（可选）：skill_index_max_chars 控制技能索引上限
# [memory.budget]
# skill_index_max_chars = 8000
notice_compaction = false      # 压缩是否在交互界面提示
show_stale = true              # 过期条目是否注入（带"待复核"标注）

# 渠道是外置进程，按需启用；app_secret 写到 secrets.toml 的 [secrets]：
# FEISHU_APP_SECRET = "..."
# [channels.feishu]
# app_id = "cli_xxx"
# verification_token = "xxx"
# port = 8790
# markbot_url = "http://127.0.0.1:8787"
# streaming = true             # 用 CardKit 流式卡片展示模型输出
#
# 微信个人号渠道（首次启动会打印二维码，扫码登录后 token 存在渠道状态目录）：
# [channels.weixin]
# markbot_url = "http://127.0.0.1:8787"
# allow_from = ["wxid_xxx"]    # 留空不限制；/check 可查到自己的 id
# send_typing = true           # 处理期间显示「对方正在输入」
#
# 入站语音转写（可选，密钥也可以放到 [secrets].TRANSCRIPTION_API_KEY）：
# [transcription]
# enabled = true
# provider = "groq"            # groq | openai
"""


def default_config(
    *,
    provider: str = "",
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    profile: str = DEFAULT_PROFILE,
) -> str:
    """`markbot init` 写入的配置：默认 standard 档位，agent 参数直接可用。"""
    allow: list[str] = []
    for index in range(0, len(DEFAULT_ALLOW_EXEC), 8):
        chunk = ", ".join(f'"{name}"' for name in DEFAULT_ALLOW_EXEC[index : index + 8])
        allow.append(f"  {chunk},")
    return (
        _CONFIG_HEADER
        + _AGENT_SECTION.format(
            provider=_toml_string(provider),
            model=_toml_string(model),
            base_url=_toml_string(base_url),
        )
        + _PERMISSIONS_SECTION.format(
            profile=profile, allow_exec="[\n" + "\n".join(allow) + "\n]"
        )
        + _CONFIG_REST
    )


def _flag(argv: list[str], name: str) -> str | None:
    if name in argv:
        index = argv.index(name)
        if index + 1 < len(argv):
            return argv[index + 1]
    return None


class _UsageError(Exception):
    """命令行参数不合法；``main`` 与各子命令转成退出码 2。"""


def _take_option(argv: list[str], name: str) -> tuple[str | None, list[str]]:
    """取出 ``--name <值>``，返回 ``(值, 剩余参数)``；没有该选项时值为 ``None``。

    手写 ``argv.index(name) + 1`` 在选项位于末尾或值非法时会抛 IndexError/ValueError，
    变成一段堆栈而不是一句用法提示。
    """
    if name not in argv:
        return None, argv
    index = argv.index(name)
    if index + 1 >= len(argv):
        raise _UsageError(f"{name} 需要一个值")
    return argv[index + 1], argv[:index] + argv[index + 2 :]


def _take_int(argv: list[str], name: str, default: int) -> tuple[int, list[str]]:
    raw, rest = _take_option(argv, name)
    if raw is None:
        return default, rest
    try:
        return int(raw), rest
    except ValueError:
        raise _UsageError(f"{name} 需要整数，收到 {raw!r}") from None


def _toml_string(value: str) -> str:
    # 完整转义：换行/控制字符不转义可注入额外 TOML 配置项
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return "".join(out)


def _infer_provider(model: str) -> str:
    """与 load_config 的推断规则一致：claude*/anthropic* 走 Anthropic 官方接口。"""
    name = model.strip().lower()
    return "anthropic" if name.startswith(("claude", "anthropic")) else "openai_compat"


def _ask(prompt: str, default: str = "") -> str:
    try:
        raw = input(f"{prompt} [{default}]: " if default else f"{prompt}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return raw or default


def _init_wizard(
    provider: str, model: str, base_url: str, api_key: str
) -> tuple[str, str, str, str]:
    """交互式填模型服务；非终端（管道 / CI）直接返回默认值。"""
    if not sys.stdin.isatty():
        return provider, model, base_url, api_key
    print("模型服务（回车使用方括号里的默认值；api_key 会写进 secrets.toml）")
    provider = _ask("provider（openai_compat | anthropic | echo）", provider)
    model = _ask("model", model)
    base_url = _ask("base_url", base_url)
    if not api_key:
        import getpass

        try:
            api_key = getpass.getpass("api_key（可留空，稍后补到 secrets.toml）: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            api_key = ""
    return provider, model, base_url, api_key


def cmd_init(argv: list[str]) -> int:
    home = markbot_home()
    flag_home = _flag(argv, "--home")
    if flag_home:
        home = Path(flag_home).expanduser()
    force = "--force" in argv

    profile = (_flag(argv, "--profile") or DEFAULT_PROFILE).strip().lower()
    if profile not in PROFILES:
        print(f"error: --profile 只能是 {' | '.join(PROFILES)}", file=sys.stderr)
        return 2
    if profile == "unrestricted":
        print(
            "警告: unrestricted 档位完全不询问确认，模型可无确认执行任意命令、"
            "写任意工作区文件（受保护目录除外）。只应在完全信任的本机环境使用；"
            "日常请用 standard / trusted。",
            file=sys.stderr,
        )
    model = _flag(argv, "--model") or DEFAULT_MODEL
    provider = _flag(argv, "--provider") or _infer_provider(model)
    base_url = _flag(argv, "--base-url")
    if base_url is None:
        base_url = DEFAULT_BASE_URL
    api_key = _flag(argv, "--api-key") or ""
    explicit = any(
        _flag(argv, name) for name in ("--provider", "--model", "--base-url", "--api-key")
    )
    if not explicit:
        provider, model, base_url, api_key = _init_wizard(provider, model, base_url, api_key)

    home.mkdir(parents=True, exist_ok=True)
    for name in DEFAULT_DIRS:
        (home / name).mkdir(parents=True, exist_ok=True)

    config = home / "config.toml"
    if force or not config.exists():
        config.write_text(
            default_config(provider=provider, model=model, base_url=base_url, profile=profile),
            encoding="utf-8",
        )
        print(f"已写入配置: {config}（权限档位 {profile}）")
    else:
        print(f"配置已存在，保留: {config}（覆盖请加 --force）")
        if explicit or _flag(argv, "--profile"):
            print("提示: 本次传入的 --model / --base-url / --profile 等参数未生效")

    secrets_file = home / "secrets.toml"
    if not secrets_file.exists():
        if api_key:
            _atomic_write_private(
                secrets_file, dump_secrets({"agent": {"api_key": api_key}})
            )
        else:
            fd = os.open(secrets_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(DEFAULT_SECRETS)
        print(f"已创建密钥文件: {secrets_file}（0600）")
    elif api_key:
        try:
            data = read_secrets_file(home)
        except (OSError, ValueError):
            print(f"error: {secrets_file} 解析失败，未写入 api_key", file=sys.stderr)
            return 1
        data.setdefault("agent", {})["api_key"] = api_key
        _atomic_write_private(secrets_file, dump_secrets(data))
        print(f"已更新 api_key: {secrets_file}（0600）")
        print("提示: 命令行传的 api_key 可能留在 shell 历史里，建议之后改成 env: 引用")

    trust = home / "trust.json"
    if not trust.exists():
        trust.write_text("{}\n", encoding="utf-8")
        print(f"已创建信任表: {trust}")
    ensure_version_stamp(home)

    print(f"MarkBot Home 已就绪: {home}")
    print("提示：运行 `markbot config` 可打开交互式配置向导调整模型、权限与渠道")
    if base_url:
        print("下一步：markbot doctor 检查配置，或 markbot chat 开始对话")
    else:
        print(
            f"下一步：编辑 {config} 填写 provider/model/base_url，"
            f"把 api_key 写进 {secrets_file}，然后运行 markbot doctor"
        )
    return 0


# -------------------------------------------------------------------- commands
def cmd_chat(argv: list[str]) -> int:
    try:
        project, argv = _take_option(argv, "--project")
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    from markbot.cli import chat_ui

    enhanced = bool(sys.stdin.isatty() and sys.stdout.isatty())
    rich_ui: chat_ui.ChatUI | None = chat_ui.ChatUI() if enhanced else None
    ui: ConsoleUI = rich_ui if rich_ui is not None else ConsoleUI(interactive=True)
    kernel = _build(ui=ui, enforce_secrets=True)
    if kernel is None:
        return 2
    if rich_ui is not None:
        chat_ui.print_banner(
            rich_ui.console, kernel, project, err_console=rich_ui.err_console
        )
    else:
        _print_banner(kernel, project)
    # 交互模式每次回合不归档；空闲线程负责把中途快照写入 sessions/
    run_lock = threading.Lock()
    if kernel.config.memory.enabled and kernel.config.memory.idle_archive_minutes > 0:
        threading.Thread(
            target=_idle_archive_loop,
            args=(kernel, run_lock, kernel.config.memory.idle_archive_minutes),
            daemon=True,
            name="memory-idle-archive",
        ).start()
    prompt_session = None
    if rich_ui is not None:
        chat_ui.print_hints(rich_ui.console)
        prompt_session = chat_ui.build_prompt_session(
            history_path=Path(kernel.home) / "chat_history.txt",
            skill_names=lambda: [meta.name for meta in kernel.runtime.skills.all()],
            toolbar=chat_ui.make_toolbar(kernel, project),
        )
    elif ui.styled:
        hints = (
            ("/help", "全部命令"),
            ("/new", "新会话"),
            ("/session", "会话 id"),
            ("/skills", "技能"),
            ("/exit", "退出"),
        )
        joined = style.paint(" · ", "gray").join(
            f"{style.paint(name, 'bold')} {style.paint(label, 'gray')}" for name, label in hints
        )
        print(f"  {joined}", flush=True)
    else:
        print(
            "输入 /exit 退出，/new 开始新会话，/session 查看会话 id，"
            "/skills 查看技能，/skill:<name> [补充] 直接使用技能。"
        )
    while True:
        if prompt_session is not None:
            try:
                line = prompt_session.prompt()
            except EOFError:
                if rich_ui is not None:
                    rich_ui.console.print()
                else:
                    print()
                break
            except KeyboardInterrupt:
                if rich_ui is not None:
                    rich_ui.console.print(
                        "[dim]已取消当前输入（/exit 或 Ctrl+D 退出）[/]"
                    )
                else:
                    print("已取消当前输入（/exit 或 Ctrl+D 退出）")
                continue
        else:
            prompt = (
                style.paint("\n\nYou > ", "bold", "cyan") if ui.styled else "\n\nYou > "
            )
            try:
                line = input(prompt).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            break
        if line == "/help":
            if rich_ui is not None:
                chat_ui.print_chat_help(rich_ui.console)
            else:
                _print_chat_help()
            continue
        if line == "/new":
            with run_lock:
                asyncio.run(kernel.end_session())
            if rich_ui is not None:
                rich_ui.console.print(
                    "[green]✓[/] 已结束当前会话，下一条输入将开启新会话。"
                )
            else:
                print("已结束当前会话，下一条输入将开启新会话。")
            continue
        if line == "/session":
            if rich_ui is not None:
                chat_ui.print_session(rich_ui.console, kernel, project)
            else:
                print(f"session: {kernel.session.id if kernel.session else '(未开始)'}")
            continue
        if line == "/skills":
            metas = kernel.runtime.skills.all()
            if rich_ui is not None:
                chat_ui.print_skills(rich_ui.console, metas)
            else:
                if not metas:
                    print("（无技能）")
                for rendered in _skill_lines(metas, show_path=False):
                    print(rendered)
            continue
        if rich_ui is not None:
            rich_ui.start_thinking("思考中…")
        else:
            ui.status("思考中…")
        started = time.monotonic()
        try:
            if line.startswith("/skill:"):
                body = line[len("/skill:") :]
                name, _, extra = body.partition(" ")
                with run_lock:
                    result = asyncio.run(kernel.run_skill(name, extra.strip()))
            else:
                with run_lock:
                    result = asyncio.run(kernel.run(line, archive=False, project=project))
        finally:
            if rich_ui is not None:
                rich_ui.stop_thinking()
        elapsed = time.monotonic() - started
        if result.error:
            if rich_ui is not None:
                rich_ui.error(result.error)
            else:
                print(f"error: {result.error}", file=sys.stderr)
        if result.text:
            if rich_ui is not None:
                chat_ui.print_response(rich_ui.console, result.text)
            else:
                # cyan 换成 橘色
                label = (
                    style.paint("MarkBot >", "orange", "bold")
                    if ui.styled
                    else "MarkBot >"
                )
                # 单独一行标出模型回答；正文仍从行首开始，方便整段复制。
                print(f"\n{label}")
                print(result.text)
        if not result.error:
            # 关掉 [ui] show_progress 时保持安静：既不要过程提示，也不要回合摘要。
            if rich_ui is not None:
                if rich_ui.styled and rich_ui.show_status:
                    chat_ui.print_turn_footer(rich_ui.console, result, elapsed)
            else:
                _print_turn_footer(result, elapsed, ui.styled and ui.show_status)
    with run_lock:
        asyncio.run(kernel.shutdown())
    return 0


def _dependency_errors(root: Path) -> list[str]:
    src = root / "src" / "markbot"
    if not src.exists():
        return []
    rules = [
        ("kernel", ("from markbot.extensions", "import markbot.extensions")),
        ("kernel", ("from markbot.optimizer", "import markbot.optimizer")),
        # 记忆是扩展车道上的提供者（runtime.entries["context_providers"]），Kernel 不依赖它
        ("kernel", ("from markbot.memory", "import markbot.memory")),
        ("extensions", ("from markbot.kernel", "import markbot.kernel")),
        # schema 是纯数据、api 是冻结契约：都不能依赖实现层
        ("schema", ("from markbot.api", "from markbot.kernel", "from markbot.memory",
                    "from markbot.optimizer", "from markbot.cron")),
        ("api", ("from markbot.kernel", "from markbot.memory", "from markbot.optimizer",
                 "from markbot.cron", "from markbot.extensions")),
        # memory 是扩展与 CLI 使用的库层：不能依赖 kernel/optimizer
        ("memory", ("from markbot.kernel", "import markbot.kernel",
                    "from markbot.optimizer", "import markbot.optimizer")),
    ]
    errors: list[str] = []
    for package, needles in rules:
        for path in (src / package).rglob("*.py"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for needle in needles:
                if needle in text:
                    errors.append(f"{path.relative_to(root)}: {needle}")
    return errors


def cmd_selftest(argv: list[str]) -> int:
    root = Path.cwd()
    failures: list[str] = []
    ui = CliUI()
    try:
        inject, argv = _take_option(argv, "--inject-failure")
    except _UsageError as exc:
        ui.error(str(exc))
        return 2

    deps = _dependency_errors(root)
    if deps:
        failures.extend(f"依赖方向违规: {item}" for item in deps)
    else:
        ui.pass_line("依赖方向")

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        cfg = load_config(home=home, project_root=root)
        provider = EchoProvider()
        try:
            kernel = Kernel.build(
                config=cfg, provider=provider, include_packages=False, ui=NullUI()
            )
            if "echo" not in kernel.runtime.tools:
                failures.append("内置 echo 工具未注册")
            else:
                ui.pass_line(f"运行时视图（tools={len(kernel.runtime.tools)}）")
            result = asyncio.run(kernel.run("selftest:echo hello"))
            if result.stopped_reason != "completed" or "tool result" not in result.text:
                failures.append(f"循环自检失败: {result.stopped_reason} / {result.error} / {result.text!r}")
            else:
                ui.pass_line(f"Agent Loop（工具调用 {result.tool_calls} 次）")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"自检异常: {exc}")

    if inject is not None:
        name = inject
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(home=Path(tmp) / "home", project_root=root)
            kernel = Kernel.build(
                config=cfg,
                provider=EchoProvider(),
                include_packages=True,
                inject_failure=name,
                ui=NullUI(),
            )
            loaded = [pkg for pkg in kernel.runtime.packages if pkg.get("loaded")]
            if "echo" in kernel.runtime.tools:
                ui.pass_line(
                    f"故障注入隔离（{name} 失败，Kernel 仍可启动，已加载包 {len(loaded)}）"
                )
            else:
                failures.append("故障注入后 Kernel 不可用")

    if failures:
        for item in failures:
            ui.fail_line(item)
        return 1
    ui.ok("selftest 全部通过")
    return 0


def _print_doctor_rich(ui: CliUI, kernel: Kernel) -> None:
    cfg = kernel.config
    summary = kernel.summary()
    rows: list[tuple[str, Any]] = [
        ("home", str(cfg.home)),
        ("project", str(cfg.project_root)),
        ("config", ", ".join(cfg.loaded) or "（默认值）"),
        ("profile", cfg.permissions.profile),
        ("provider", type(kernel.provider).__name__),
        ("model", cfg.agent.model or "（未配置）"),
        (
            "能力",
            f"{summary.get('tools', 0)} 工具 / {summary.get('skills', 0)} 技能 / "
            f"{summary.get('commands', 0)} 命令 / {summary.get('packages', 0)} 包",
        ),
    ]
    ui.panel(f"MarkBot Doctor · v{__version__}", rows)
    for warning in kernel.warnings:
        ui.warning(warning)

    if kernel.runtime.packages:
        package_rows: list[tuple[Any, ...]] = []
        for pkg in kernel.runtime.packages:
            loaded = bool(pkg.get("loaded"))
            error = pkg.get("error")
            if loaded:
                state = ui.badge("loaded", tone="success", symbol="ok")
            elif error:
                state = ui.badge("error", tone="error", symbol="fail")
            else:
                state = ui.badge("skipped", tone="warn", symbol="warn")
            trust = "trusted" if pkg.get("trusted") else "untrusted"
            if pkg.get("trust_source"):
                trust += f" ({pkg['trust_source']})"
            package_rows.append(
                (
                    str(pkg["id"]),
                    f"v{pkg.get('version') or '?'}",
                    f"[{pkg['scope']}]",
                    trust,
                    state,
                    str(error or ""),
                )
            )
        ui.table(
            "Packages",
            ["包", "版本", "范围", "信任", "状态", "说明"],
            package_rows,
        )
    skipped = [
        pkg for pkg in kernel.runtime.packages if not pkg.get("loaded") and not pkg.get("error")
    ]
    if skipped:
        skipped_rows = [
            (
                str(pkg["id"]),
                f"[{pkg['scope']}]",
                f"markbot trust {pkg['id']}",
            )
            for pkg in skipped
        ]
        ui.table(
            "Skipped packages（未信任，未加载）",
            ["包", "范围", "启用方式"],
            skipped_rows,
        )
    if kernel.runtime.conflicts:
        conflict_rows = [
            (str(conflict.tool), conflict.winner, conflict.loser)
            for conflict in kernel.runtime.conflicts
        ]
        ui.table("Conflicts", ["工具", "生效", "被覆盖"], conflict_rows)


def cmd_doctor(argv: list[str]) -> int:
    kernel = _build(ui=NullUI(), require_provider=False)
    if kernel is None:
        return 2
    cfg = kernel.config
    ui = CliUI()
    if ui.rich:
        _print_doctor_rich(ui, kernel)
    else:
        print(f"home: {cfg.home}")
        print(f"project: {cfg.project_root}")
        print(f"config: {', '.join(cfg.loaded) or '（默认值）'}")
        print(f"profile: {cfg.permissions.profile}")
        print(f"provider: {type(kernel.provider).__name__} / model={cfg.agent.model}")
        _print_summary(kernel)

        if kernel.runtime.packages:
            print("\npackages:")
            for pkg in kernel.runtime.packages:
                state = "loaded" if pkg.get("loaded") else "skipped"
                print(
                    f"- {pkg['id']} v{pkg.get('version') or '?'} [{pkg['scope']}] "
                    f"trusted={pkg.get('trusted')}"
                    + (f"({pkg['trust_source']})" if pkg.get("trust_source") else "")
                    + f" {state}"
                    + (f" error={pkg['error']}" if pkg.get("error") else "")
                )
        skipped = [
            pkg
            for pkg in kernel.runtime.packages
            if not pkg.get("loaded") and not pkg.get("error")
        ]
        if skipped:
            print("\nskipped packages（未信任，未加载）:")
            for pkg in skipped:
                print(
                    f"- {pkg['id']} [{pkg['scope']}] -> 运行 `markbot trust {pkg['id']}` 启用"
                )
        if kernel.runtime.conflicts:
            print("\nconflicts:")
            for conflict in kernel.runtime.conflicts:
                print(f"- {conflict.tool}: {conflict.winner} > {conflict.loser}")

    exit_code = 0
    if "--validate" in argv:
        errors = _validate_packages(kernel)
        if errors:
            exit_code = 1
            for item in errors:
                ui.fail_line(item)
        else:
            if not ui.rich:
                print()
            ui.pass_line("manifest 与能力声明")
    if "--learned-paths" in argv:
        bad = illegal_paths(cfg.home / "learned")
        if bad:
            exit_code = 1
            for item in bad:
                ui.fail_line(f"学习层越界: {item}")
        else:
            ui.pass_line("学习层路径")
    return exit_code


def _validate_packages(kernel: Kernel) -> list[str]:
    errors: list[str] = []
    for pkg in kernel.runtime.packages:
        path = Path(pkg["path"])
        try:
            manifest = package_manifest(path)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{pkg['id']}: manifest 不合法 -> {exc}")
            continue
        ceiling = parse_capabilities(manifest.permissions.capabilities)
        origin = f"package:{manifest.name}"
        for name, source in kernel.runtime.sources.items():
            if source != origin:
                continue
            tool = kernel.runtime.tools.get(name)
            if tool is None:
                continue
            missing = uncovered_capabilities(tool.capabilities, ceiling)
            if missing:
                errors.append(f"{manifest.name}.{name}: 超出包能力 {', '.join(missing)}")
    return errors


def cmd_trust(argv: list[str]) -> int:
    if not argv:
        print("用法: markbot trust <name> [--project] [--revoke] [--diff]", file=sys.stderr)
        return 2
    name = argv[0]
    scope = "project" if "--project" in argv else "user"
    home = markbot_home()
    project = Path.cwd()
    trust = TrustStore(home, project)
    if "--revoke" in argv:
        print("已撤销" if trust.revoke(name) else "信任表中没有该包")
        return 0
    show_diff = "--diff" in argv
    roots = [
        (home / "packages", "user"),
        (project / "capabilities", "repo"),
        (project / ".markbot", "project"),
    ]
    for path, _scope in discover_packages(roots):
        try:
            manifest = package_manifest(path)
        except Exception:  # noqa: BLE001
            continue
        # 项目级扩展在运行时以固定 id "project" 校验信任。
        is_project = path.resolve() == (project / ".markbot").resolve()
        package_id = "project" if is_project else manifest.name
        if name in {package_id, manifest.name, path.name}:
            if show_diff:
                return _print_trust_diff(trust, package_id, path)
            digest = trust.approve(package_id, path, scope=scope)
            print(f"已信任 {package_id} -> {digest}（{scope}）")
            return 0
    print(f"找不到包: {name}", file=sys.stderr)
    return 2


def _print_trust_diff(trust: TrustStore, package_id: str, path: Path) -> int:
    """展示包与已批准版本的文件级变更；无变更返回 0，有变更/未批准返回 1。"""
    result = trust.diff(package_id, path)
    if not result["approved_hash"]:
        print(f"{package_id}: 尚未批准（当前 hash {result['current_hash']}）")
        print(f"审查后运行 markbot trust {package_id} 批准")
        return 1
    if result["trusted"]:
        print(f"{package_id}: 与已批准版本一致（{result['approved_at']} 批准）")
        return 0
    print(f"{package_id}: 内容已变更，未重新批准前不会加载")
    print(f"  已批准: {result['approved_hash']}（{result['approved_at']}）")
    print(f"  当前:   {result['current_hash']}")
    if not result["has_manifest"]:
        print("  旧信任表没有逐文件清单，无法列出变更文件；重新 approve 后可 diff")
        return 1
    for label, key in (("新增", "added"), ("删除", "removed"), ("修改", "changed")):
        for rel in result[key]:
            print(f"  {label}: {rel}")
    print(f"审查后运行 markbot trust {package_id} 重新批准")
    return 1


def cmd_skills(argv: list[str]) -> int:
    if argv and argv[0] == "import":
        return cmd_skills_import(argv[1:])
    kernel = _build(ui=NullUI(), require_provider=False)
    if kernel is None:
        return 2
    metas = kernel.runtime.skills.all()
    if not metas:
        print("（无技能）")
        return 0
    for line in _skill_lines(metas, show_path=True):
        print(line)
    return 0


_SKILL_MANIFEST = "SKILL.md"
_SKILL_IMPORT_MAX_BYTES = 20 * 1024 * 1024


def cmd_skills_import(argv: list[str]) -> int:
    """把工作区外的技能目录导入 ``learned/skills/``（运维通道）。

    学习层文件不对工具开放，模型没法自己把备份里的技能搬进来，只能反复撞权限墙。
    导入前用与运行时相同的 ``parse_skill`` 校验 frontmatter，坏技能当场拒绝。
    """
    force = "--force" in argv
    provenance: dict[str, str] = {}
    rest: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in ("--source", "--slug", "--version") and index + 1 < len(argv):
            provenance[item[2:]] = argv[index + 1][:200]
            index += 2
        elif item == "--force":
            index += 1
        else:
            rest.append(item)
            index += 1
    targets = rest
    if len(targets) != 1:
        print(
            "用法: markbot skills import <技能目录|SKILL.md> [--force] "
            "[--source S] [--slug S] [--version V]",
            file=sys.stderr,
        )
        return 2
    source = Path(targets[0]).expanduser()
    source_dir = source.parent if source.is_file() else source
    manifest = source_dir / _SKILL_MANIFEST
    if not manifest.is_file():
        print(f"error: 没有找到 {manifest}", file=sys.stderr)
        return 2
    meta, error = parse_skill(manifest, origin="learned", strict_dir=False)
    if meta is None:
        print(f"error: 技能不合规（{error}）；修好 frontmatter 再导入", file=sys.stderr)
        return 1

    cfg = _load()
    if cfg is None:
        return 2
    skills_root = Path(cfg.home) / "learned" / "skills"
    dest = skills_root / meta.name
    if dest.exists() and not force:
        print(f"error: {dest} 已存在；确认覆盖请加 --force", file=sys.stderr)
        return 1

    files = [path for path in source_dir.rglob("*") if path.is_file() and not path.is_symlink()]
    total = sum(path.stat().st_size for path in files)
    if total > _SKILL_IMPORT_MAX_BYTES:
        print(f"error: 技能目录过大（{total} 字节，上限 {_SKILL_IMPORT_MAX_BYTES}）", file=sys.stderr)
        return 1

    skills_root.mkdir(parents=True, exist_ok=True)
    with learned_write_lock(skills_root.parent):
        # 先落到以技能名命名的暂存目录：parse_skill 要求 name 与目录名一致
        staging_parent = Path(tempfile.mkdtemp(prefix=".import-", dir=skills_root))
        staged = staging_parent / meta.name
        backup: Path | None = None
        try:
            for path in files:
                target = staged / path.relative_to(source_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            checked, problem = parse_skill(staged / _SKILL_MANIFEST, origin="learned")
            if checked is None:
                print(f"error: 导入后校验失败（{problem}），已回滚", file=sys.stderr)
                return 1
            # provenance 由代码记录（不靠提示词自觉）：来源/ slug / 版本 +
            # 导入内容的整树 hash。hash 在写 provenance 文件之前计算，
            # 校验时排除该文件本身即可复算。
            from markbot.schema.hashing import tree_hash as _tree_hash

            digest = _tree_hash(staged)
            record = {
                "name": meta.name,
                "source": provenance.get("source") or "local-import",
                "slug": provenance.get("slug") or meta.name,
                "version": provenance.get("version") or "",
                "hash": digest,
                "imported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "files": sorted(
                    str(path.relative_to(source_dir)) for path in files
                ),
            }
            import json as _json

            (staged / ".markbot-provenance.json").write_text(
                _json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            # 覆盖时先把旧技能挪开再换入：换入失败还能挪回来，不会两头都丢
            if dest.exists():
                backup = staging_parent / ".previous"
                dest.rename(backup)
            try:
                staged.rename(dest)
            except OSError:
                if backup is not None:
                    backup.rename(dest)
                raise
        except OSError as exc:
            print(f"error: 写入学习层失败（{exc}），已回滚", file=sys.stderr)
            return 1
        finally:
            shutil.rmtree(staging_parent, ignore_errors=True)
    print(f"已导入技能 {meta.name} -> {dest}（{len(files)} 个文件）")
    print(
        f"provenance: source={record['source']} slug={record['slug']} "
        f"version={record['version'] or '-'} hash={record['hash']}"
    )
    return 0


def cmd_packages(argv: list[str]) -> int:
    kernel = _build(ui=NullUI(), require_provider=False)
    if kernel is None:
        return 2
    if not kernel.runtime.packages:
        print("（无分发包）")
        return 0
    ui = CliUI()
    if ui.rich:
        rows = []
        for pkg in kernel.runtime.packages:
            loaded = bool(pkg.get("loaded"))
            state = (
                ui.badge("loaded", tone="success", symbol="ok")
                if loaded
                else ui.badge("skipped", tone="warn", symbol="warn")
            )
            rows.append(
                (
                    str(pkg["id"]),
                    f"v{pkg.get('version') or '?'}",
                    f"[{pkg['scope']}]",
                    state,
                )
            )
        ui.table("Packages", ["包", "版本", "范围", "状态"], rows)
        return 0
    for pkg in kernel.runtime.packages:
        loaded = bool(pkg.get("loaded"))
        state = style.paint("loaded", "green") if loaded else style.paint("skipped", "yellow")
        version = style.paint(f"v{pkg.get('version') or '?'}", "gray")
        scope = style.paint(f"[{pkg['scope']}]", "gray")
        print(f"  {pkg['id']} {version} {scope} {state}")
    return 0


def cmd_reload(argv: list[str]) -> int:
    kernel = _build(ui=NullUI(), require_provider=False)
    if kernel is None:
        return 2
    view = kernel.reload()
    ui = CliUI()
    ui.ok(f"已重新合成运行时视图: tools={len(view.tools)} skills={len(view.skills)}")
    for warning in kernel.warnings:
        ui.warning(warning)
    return 0


def _evals_root(cfg: Config) -> Path:
    """项目内 evals/ 优先（开发/自定义），否则用随包分发的 evals。"""
    from markbot._resources import bundled_path

    local = Path(cfg.project_root) / "evals"
    return local if local.is_dir() else bundled_path("evals")


def _make_run_case(cfg: Config, provider):
    fixtures_root = _evals_root(cfg)

    async def run_case(harness_dir: Path, case) -> str:
        # 每条用例一个全新 Kernel：工作区、权限守卫与执行环境都绑定在本用例的临时目录上。
        # 旧实现按 harness 缓存 Kernel 并只改 policy.root，执行环境仍指向第一条用例
        # 已删除的临时目录，第二条起的用例读不到 fixtures，评分被系统性拉低。
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            for rel in case.files:
                src = fixtures_root / rel
                if not src.exists():
                    continue
                dst = workspace / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            kernel = Kernel.build(
                config=cfg,
                provider=provider,
                include_packages=False,
                learned_dir=Path(harness_dir),
                ui=NullUI(),
                workspace=workspace,
            )
            try:
                result = await kernel.run(case.prompt, archive=False)
            finally:
                # 不归档：评测会话不能进入 sessions/，否则会被当成「已完成的真实会话」
                await kernel.shutdown(archive=False)
            return result.text or ""

    return run_case


JUDGE_SYSTEM = (
    "你是严格的评分员。根据评分标准判断回答是否合格。"
    "只输出一个词：PASS 或 FAIL，不要解释。"
)


def _make_judge(provider):
    async def judge(answer: str, rubric: str) -> bool:
        reply = await provider.complete(
            {
                "system": JUDGE_SYSTEM,
                "messages": [
                    {
                        "role": "user",
                        "content": f"评分标准：\n{rubric}\n\n待评回答：\n{answer[:8000]}",
                    }
                ],
                "max_tokens": 8,
            }
        )
        verdict = (getattr(reply, "text", "") or "").strip().upper()
        return verdict.startswith("PASS")

    return judge


def cmd_optimize(argv: list[str]) -> int:
    cfg = _load()
    if cfg is None:
        return 2
    dry_run = "--dry-run" in argv
    # --k 只在显式给出时覆盖配置；k = 重复采样次数（见 [optimizer] k）
    k_override: dict[str, int] = {}
    if "--k" in argv:
        try:
            k_value, argv = _take_int(argv, "--k", 1)
        except _UsageError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        k_override["k"] = k_value
    try:
        provider = build_provider(cfg, cfg.secrets)
    except ProviderError as exc:
        if not dry_run:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"warning: 未配置 Provider，dry-run 使用 echo（{exc}）", file=sys.stderr)
        provider = EchoProvider()

    # from_config 统一读 [optimizer]（含 margin/margin_checks/retention_*），
    # CLI 只注入 judge/extra_suites/approve_skills 与显式 --k 覆盖
    settings = OptimizerSettings.from_config(
        cfg.optimizer,
        approve_skills="--approve-skills" in argv,
        judge=_make_judge(provider) if cfg.optimizer.llm_judge else None,
        extra_suites=_gate_suites(cfg, provider, argv),
        **k_override,
    )
    if settings.extra_suites:
        print("晋升门禁评测集：" + "、".join(settings.extra_suites), file=sys.stderr)
    report = asyncio.run(
        optimize(
            home=cfg.home,
            learned_dir=cfg.home / "learned",
            evals_dir=_evals_root(cfg) / "cases",
            provider=provider,
            run_case=_make_run_case(cfg, provider),
            settings=settings,
            dry_run=dry_run,
            emit=print,
        )
    )
    print(
        f"run={report.run_id} tasks={report.tasks} "
        f"base={report.base_score} candidate={report.candidate_score} "
        f"selected={report.selected} promoted={report.promoted}"
    )
    for name, score in report.suite_scores.items():
        print(f"  {name}: {score}")
    for reason in report.reasons:
        print(f"- {reason}")
    return 0 if (report.promoted or dry_run) else 1


def _gate_suites(cfg: Config, provider, argv: list[str]) -> dict:
    """``[optimizer] gate_suites``（或 ``--gate-suites coding,browser``）-> 门禁评测集（ADR 0016）。"""
    from markbot.cli.eval_cmd import SUITES, suite_runner

    names = list(getattr(cfg.optimizer, "gate_suites", []) or [])
    raw, _ = _take_option(argv, "--gate-suites")
    if raw is not None:
        names = [part.strip() for part in raw.split(",") if part.strip() and part.strip() != "none"]
    suites: dict = {}
    for name in dict.fromkeys(names):
        if name not in SUITES:
            print(f"warning: 未知门禁评测集 {name}，已忽略（可选 {', '.join(SUITES)}）", file=sys.stderr)
            continue
        directory = _evals_root(cfg) / name
        if not directory.is_dir():
            print(f"warning: 门禁评测集 {name} 不存在 {directory}，已忽略", file=sys.stderr)
            continue
        suites[name] = suite_runner(
            name, directory, provider=provider, max_cases=int(getattr(cfg.optimizer, "gate_max_cases", 5) or 0)
        )
    return suites


def cmd_rollback(argv: list[str]) -> int:
    cfg = _load()
    if cfg is None:
        return 2
    snapshots = cfg.home / "snapshots"
    if "--list" in argv:
        items = list_snapshots(snapshots)
        if not items:
            print("（无快照）")
        for item in items:
            print(f"- {item['name']}  {item['hash']}  {item['created_at']}")
        return 0
    target, _ = _take_option(argv, "--to")
    try:
        restored = restore_snapshot(cfg.home / "learned", snapshots, target)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"已回滚到快照 {restored}")
    return 0


MEMORY_USAGE = (
    "用法: markbot memory status|search <词>|consolidate|"
    "restore [--list|--to NAME|--yes]"
)


def cmd_memory(argv: list[str]) -> int:
    action = argv[0] if argv else "status"
    # 子命令 --help 只显示帮助；不能让它落到 consolidate 真的开始调模型
    if action in {"-h", "--help"} or any(arg in {"-h", "--help"} for arg in argv[1:]):
        print(MEMORY_USAGE)
        return 0
    cfg = _load()
    if cfg is None:
        return 2
    home = Path(cfg.home)
    learned = home / "learned"
    store = MemoryStore(learned)
    journal = Journal(home)

    if action == "status":
        resident = store.resident_path
        text = resident.read_text(encoding="utf-8") if resident.exists() else ""
        entries = [line for line in text.splitlines() if line.lstrip().startswith("- ")]
        stale = sum(
            1
            for line in entries
            if lifespan_status(split_meta(line)[1]) == "stale"
        )
        pages = sorted(store.wiki_dir.glob("*.md")) if store.wiki_dir.exists() else []
        cursor = load_cursor(home)
        pending = len(journal.scan_since(cursor, max_sessions=999))
        print(f"常驻记忆: {resident} ({len(text)} 字符, {len(entries)} 条, 待复核 {stale})")
        print(f"wiki: {len(pages)} 页  {store.wiki_dir}")
        print(f"整理游标: {cursor.last_run or '（未运行）'}  待整理会话 {pending}")
        return 0

    if action == "search":
        query = " ".join(argv[1:]).strip()
        if not query:
            print("error: 需要检索关键词", file=sys.stderr)
            return 2
        hits = store.search(query, limit=10, scope="all")
        hits += [
            {
                "source": "sessions",
                "path": f"sessions/{hit.session_id}/{hit.source}.jsonl",
                "line": hit.line,
                "text": hit.text,
            }
            for hit in journal.search(query, limit=10)
        ]
        if not hits:
            print("（无命中）")
            return 0
        for hit in hits:
            print(f"- [{hit['source']}] {hit['path']}:{hit['line']} — {hit['text']}")
        return 0

    if action == "consolidate":
        try:
            provider = build_provider(cfg, cfg.secrets)
        except ProviderError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        report = asyncio.run(
            Consolidator(
                learned,
                home=home,
                provider=provider,
                max_sessions=cfg.memory.max_sessions_per_run,
                config=cfg,
            ).run()
        )
        if report.no_input:
            print("没有待整理的会话归档")
        print(
            f"sessions={report.sessions} written={report.written} "
            f"skipped={report.skipped} failed={report.failed} "
            f"cursor_advanced={report.cursor_advanced} calls={report.calls} "
            f"skipped_dup={report.skipped_dup} "
            f"skipped_capacity={report.skipped_capacity} "
            f"rejected_invalid={report.rejected_invalid} "
            f"failed_units={report.failed_units} "
            f"budget_exhausted={report.budget_exhausted} "
            f"compacted={report.compacted} "
            f"compact_chars={report.compacted_before}->{report.compacted_after}"
        )
        if report.incomplete:
            print(f"未完成: {report.incomplete}", file=sys.stderr)
        return 0 if not report.incomplete else 1

    if action == "restore":
        if "--list" in argv:
            names = list_memory_snapshots(home)
            print("\n".join(f"- {name}" for name in names) if names else "（无快照）")
            return 0
        target, _ = _take_option(argv, "--to")
        try:
            changed = restore_memory_snapshot(home, learned, target, dry_run=True)
            if not changed:
                print("快照与当前记忆一致，无需恢复")
                return 0
            print(f"将恢复 {len(changed)} 个文件：")
            for rel in changed:
                print(f"- {rel}")
            if "--yes" not in argv:
                print("确认无误后加 --yes 执行（先预览再执行）")
                return 0
            restore_memory_snapshot(home, learned, target)
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"已恢复记忆快照 {target or '（最新）'}")
        return 0

    print(MEMORY_USAGE, file=sys.stderr)
    return 2


def cmd_stats(argv: list[str]) -> int:
    """按天汇总 logs/events/*.jsonl：成功率、步数、工具失败率、token、延迟、

    重试/停滞/缓存命中/路由分布与定时任务（ADR 0011）。成本仅在配置了
    ``[stats]`` 单价（input_per_1k/output_per_1k 等）时计算，未配置不编造。
    """
    from markbot.kernel.metrics import extract_prices, render_summary, summarize

    try:
        days, argv = _take_int(argv, "--days", 7)
    except _UsageError as exc:
        print(f"用法: markbot stats [--days N] [--json]（{exc}）", file=sys.stderr)
        return 2
    days = max(1, days)
    # 单价是可选配置：config.py 尚未声明 [stats] 段时从 raw 容错读取；
    # 配置读失败也不阻断统计本身（_load 已打印错误，这里只取价格）。
    prices = extract_prices(_load())
    report = summarize(markbot_home(), days, prices=prices)
    if "--json" in argv:
        import json

        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_summary(report))
    return 0


def cmd_project(argv: list[str]) -> int:
    """项目登记：add <名称> <路径> | list | remove <名称>（ADR 0013）。"""
    home = markbot_home()
    action = argv[0] if argv else "list"
    if action == "list":
        projects = load_projects(home, (_load_raw_projects()))
        if not projects:
            print("还没有登记项目。用法: markbot project add <名称> <路径>")
        for name, path in projects.items():
            print(f"{name}\t{path}")
        return 0
    if action == "add" and len(argv) >= 3:
        name, raw = argv[1], argv[2]
        target = Path(raw).expanduser()
        if not valid_project_name(name):
            print("error: 项目名只能包含字母、数字、. _ -，且以字母或数字开头", file=sys.stderr)
            return 2
        if not target.is_dir():
            print(f"error: 目录不存在: {target}", file=sys.stderr)
            return 2
        resolved = target.resolve()
        if resolved == home.resolve() or home.resolve() in resolved.parents:
            print("error: 不能把 MarkBot home 登记为项目", file=sys.stderr)
            return 2
        save_project(home, name, resolved)
        print(f"已登记项目 {name} -> {resolved}（运行中的服务需要 markbot reload 或重启后生效）")
        return 0
    if action == "remove" and len(argv) >= 2:
        save_project(home, argv[1], None)
        print(f"已移除项目 {argv[1]}")
        return 0
    print("用法: markbot project add <名称> <路径> | list | remove <名称>", file=sys.stderr)
    return 2


def _load_raw_projects() -> dict:
    cfg = _load()
    return dict(cfg.raw.get("projects") or {}) if cfg is not None else {}


def cmd_serve(argv: list[str]) -> int:
    try:
        port, argv = _take_int(argv, "--port", 8787)
        raw_host, argv = _take_option(argv, "--host")
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    host = raw_host or "127.0.0.1"
    if not local_auth.is_loopback_host(host) and "--allow-remote" not in argv:
        print(
            f"error: 拒绝监听非回环地址 {host}：/chat 可以驱动工具执行。"
            "确需对外提供服务请加 --allow-remote，并放在反向代理/防火墙之后。",
            file=sys.stderr,
        )
        return 2
    auth_token = local_auth.load_or_create_token(markbot_home())
    ensure_version_stamp(markbot_home())
    log_file = gateway_log.install(markbot_home())
    from markbot.cron.logctx import install_log_context

    install_log_context()
    logger = logging.getLogger("markbot.serve")
    kernel = _build(ui=NullUI(), gateway_logs=True, enforce_secrets=True)
    if kernel is None:
        return 2
    logger.info("HTTP 入口启动 %s:%d，日志: %s", host, port, log_file)
    return run_server(
        kernel, host=host, port=port, log_file=log_file, auth_token=auth_token
    )


COMMANDS = {
    "init": cmd_init,
    "config": config_command,
    "chat": cmd_chat,
    "selftest": cmd_selftest,
    "doctor": cmd_doctor,
    "trust": cmd_trust,
    "skills": cmd_skills,
    "packages": cmd_packages,
    "reload": cmd_reload,
    "cron": cron_command,
    "optimize": cmd_optimize,
    "rollback": cmd_rollback,
    "memory": cmd_memory,
    "serve": cmd_serve,
    "gateway": gateway_command,
    "secrets": secrets_command,
    "service": service_command,
    "project": cmd_project,
    "eval": eval_command,
    "stats": cmd_stats,
    "sessions": sessions_command,
    "backup": backup_command,
    "restore": restore_command,
}


ALLOW_PLAINTEXT_FLAG = "--allow-plaintext-secrets"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if ALLOW_PLAINTEXT_FLAG in args:
        # 全局开关：写进环境变量，gateway 拉起的 serve 子进程也能继承
        args = [arg for arg in args if arg != ALLOW_PLAINTEXT_FLAG]
        os.environ[ALLOW_PLAINTEXT_ENV] = "1"
    if args and args[0] in {"-h", "--help", "help"}:
        print(HELP)
        return 0
    if not args:
        return cmd_chat([])
    command = args[0]
    if command in COMMANDS:
        # chat 自己解析 --project（ADR 0013）；其余子命令不认这个选项
        return COMMANDS[command](args[1:])
    try:
        project, args = _take_option(args, "--project")
    except _UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    prompt = " ".join(args)
    kernel = _build(ui=ConsoleUI(interactive=False), enforce_secrets=True)
    if kernel is None:
        return 2
    try:
        result = asyncio.run(kernel.run(prompt, project=project))
    finally:
        asyncio.run(kernel.shutdown())
    if result.error:
        print(f"error: {result.error}", file=sys.stderr)
    if result.text:
        if sys.stdout.isatty() and style.enabled():
            from rich.console import Console

            from markbot.cli import chat_ui

            chat_ui.print_response(Console(), result.text)
        else:
            print(result.text)
    return 0 if not result.error else 1


__all__ = [
    "main",
    # 兼容旧引用：HTTP 服务实现已移到 markbot.server.http
    "_ChatConfirmUI",
    "_hook_url",
    "_idle_archive_loop",
    "_memory_idle_loop",
    "_resolve_confirm",
    "_runtime_fingerprint",
    "_sanitize_grants",
    "_watch_runtime",
    "run_server",
]
