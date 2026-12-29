<div align="center">
  <img src="docs/markbot_logo.png" alt="MarkBot2" width="420">
</div>

<div align="center">

**自托管 · 能动手 · 记得住 · 有边界 · 会自己变好**

[![CI](https://github.com/Mark80360/markbot2/actions/workflows/ci.yml/badge.svg)](https://github.com/Mark80360/markbot2/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows-0078D6)](#环境要求)
[![Self-hosted](https://img.shields.io/badge/Deploy-self--hosted-2ea44f)](#安装)
[![Tools](https://img.shields.io/badge/Tools-File%20%C2%B7%20Shell%20%C2%B7%20Git%20%C2%B7%20MCP%20%C2%B7%20Browser-orange)](#编码工具adr-0012)
[![Channels](https://img.shields.io/badge/Channels-CLI%20%C2%B7%20Feishu%20%C2%B7%20WeChat%20%C2%B7%20ESP32-9cf)](#常驻运行与可靠性adr-0010)
[![Memory](https://img.shields.io/badge/Memory-long--term%20%2B%20learning%20layer-purple)](#开发扩展)
[![Permissions](https://img.shields.io/badge/Permissions-4%20profiles-critical)](#权限档位)

</div>

**一个跑在自己机器上的自托管个人 AI 助手。** 你把一台电脑的权限交给它，它替你干活：读写文件、
执行命令、跑测试、提交代码、查资料、看图、定时执行。既可以在终端里直接使唤，也可以在飞书或
微信里像给人发消息一样找它。

- **真的能动手**：文件读写与精确编辑、Shell 与后台进程、Git、测试与静态检查、网页搜索与抓取；
  按需接入 MCP server、内置浏览器、桌面控制与 xlsx 表格。
- **记得住**：会话按事件流归档，上下文超限时压缩并保留原文；长期记忆记录你的偏好与项目约定，
  重启后还能接着聊。
- **有边界**：能力清单 + 四档权限（strict / standard / trusted / unrestricted）+ 包信任表 +
  受保护目录；密钥只在工具边界取用，不进入模型上下文，归档与日志统一脱敏。
- **会自己变好**：离线优化器读已完成会话，产出提示词与技能候选；候选要通过回归评测门禁才会
  晋升到学习层，每次晋升都有快照，可审计、可回滚。
- **能常驻**：HTTP 入口、飞书与微信渠道、定时任务、开机自启；消息先落库再处理，进程重启不丢。
- **可扩展**：代码扩展、技能、分发包、学习层四条车道，增删能力不需要改 Kernel。

> 结构上只有 1 个极薄 Kernel（模型调用、工具执行、会话持久化、权限策略、运行时视图）和
> 4 条扩展车道；Kernel 只依赖 `markbot.api` / `markbot.schema`，删掉 `capabilities/` 后
> `markbot selftest` 仍然通过。

**目录**

- **入门**：[环境要求](#环境要求) · [安装](#安装) · [配置模型服务](#配置模型服务) · [快速开始](#快速开始)
- **使用**：[命令一览](#命令一览) · [配置](#配置) · [MCP 工具](#mcp-工具) · [编码工具](#编码工具adr-0012) · [常驻运行与可靠性](#常驻运行与可靠性adr-0010)
- **安全与运维**：[运行环境与启动检查](#运行环境网络与启动检查adr-0009) · [权限与信任](#权限与信任) · [目录布局](#目录布局) · [日志与排查](#日志与排查)
- **开发与参考**：[开发扩展](#开发扩展) · [优化与回滚](#优化与回滚) · [HTTP 入口](#http-入口) · [测试与质量门禁](#测试与质量门禁) · [安全说明](#安全说明)

**文档**：[架构设计](docs/ARCHITECTURE.md) · [决策记录](docs/decisions/) · [7 天试用清单](docs/runbook-7day-trial.md)

---

## 环境要求

- Python **3.12+**
- 可选：联网模型服务（Anthropic / OpenAI 兼容接口）
- 可选：Node.js 20+（Playwright MCP）；`playwright install chromium`（内置浏览器）
- 其余能力按需安装可选依赖，见下方「安装」。

## 安装

```bash
# 在仓库根目录
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate

pip install -e ".[dev]"          # 开发 + 测试
pip install -e ".[office]"       # 需要 xlsx 能力时
pip install -e ".[mcp]"          # 需要接入 MCP server 时
pip install -e ".[channels]"     # 飞书渠道（lark-oapi）
pip install -e ".[weixin]"       # 微信渠道的媒体加解密（cryptography）
pip install -e ".[cron]"         # cron 表达式（croniter）
pip install -e ".[browser]"      # 内置 Playwright 浏览器
pip install -e ".[pdf]"          # fetch_url 解析 PDF
pip install -e ".[desktop]"      # 桌面控制（mss / pillow / pyautogui）
pip install -e ".[sysops]"       # 更完整的系统与进程信息（psutil）
pip install -e ".[all]"          # 全部运行时可选依赖（不含 dev）
```

不做开发时也可以装构建产物（wheel/sdist 含 `channels/`、`capabilities/`、
`evals/` 运行时资源，位于包内 `markbot/_bundled/` 下）：

```bash
pip install build && python -m build     # 生成 dist/*.whl 与 dist/*.tar.gz
pip install dist/markbot-*.whl           # 或直接 pip install .（非 editable）
pip install ".[all]"                     # 从源码装全部可选依赖（非 editable）
```

安装后可用的入口：

```bash
markbot --help
python -m markbot --help          # 等价
```

## 配置模型服务

普通配置在 `~/.markbot/config.toml`，**密钥单独放在 `~/.markbot/secrets.toml`（0600）**，
两者结构相同、加载时叠加（先运行 `markbot init`）：

```toml
# ~/.markbot/config.toml
[agent]
provider = "openai_compat"     # openai_compat | anthropic | echo
model = "sensenova-6.8-flash"
base_url = "http://127.0.0.1:3000/v1"   # 你的 OpenAI 兼容网关
```

```toml
# ~/.markbot/secrets.toml（chmod 600，不要提交/同步）
[agent]
api_key = "sk-..."             # 也可以写 "env:OPENAI_API_KEY" 从环境变量读取

# 供技能/扩展通过 secret:<name> 读取的密钥，不进模型上下文
[secrets]
EXAMPLE_KEY = "..."
FEISHU_APP_SECRET = "..."
```

已有部署把明文密钥写在 `config.toml` 时，`chat` / 一次性执行 / `serve` / `gateway start`
会**拒绝启动**；运行 `markbot secrets migrate` 无损迁移（`--dry-run` 先预览），
迁移后请到对应平台**轮换**这些密钥。临时放行见下文「运行环境、网络与启动检查」。

- `provider` 留空时按 `model` 推断：`claude*` / `anthropic*` 走 Anthropic，其余走 OpenAI 兼容接口。
- 默认地址：Anthropic 为 `https://api.anthropic.com`，OpenAI 兼容为 `https://api.openai.com/v1`。
- 离线体验无需密钥：把 `provider` 改成 `echo`。

原生 agent 模型相关的配置（都在 `[agent]`）：

```toml
prompt_style = "auto"        # auto | guided | minimal；真实模型默认 minimal（少教学、少提醒）
max_tool_calls = 200         # 单回合工具调用总数上限；超限时只执行预算内的调用，其余跳过并收尾
max_turn_seconds = 600       # 单回合墙钟上限（秒）；0 = 不限；>0 时向模型说明本回合时间上限
thinking = "off"             # Anthropic：off | enabled | adaptive
thinking_budget_tokens = 0   # enabled 时的思考预算；0 = 自动（至少 1024，且小于 max_tokens）
reasoning_effort = ""        # OpenAI 兼容网关：low | medium | high 等；留空不发送
parallel_tool_calls = true   # false 时显式要求 provider 不要并行调用工具
history_dedupe = false       # 改写历史去重会破坏 prompt cache，默认关闭
# expose_debug_tools = false  # 是否暴露 echo 等测试工具；默认真实模型隐藏、离线/测试保留
```

`prompt_style = "guided"` 保留面向较弱模型的教学规则与验证/探索提醒；
`"minimal"` 只保留环境/工具事实与安全硬契约（使用精简版 guardrails），不注入教学式工作规则和重复提醒，
模型工具循环中的推理状态会在当前进程内原样回传，但不会写入会话归档或交互日志；
模型只输出推理导致空回复时，会把推理摘要记入运行日志便于排查。

真实模型默认隐藏 `echo` 等测试工具；激活 deferred 工具时新 schema 追加在列表末尾，
不重排已缓存的常驻工具前缀。

```toml
[agent]
provider = "echo"
```

## 快速开始

```bash
markbot init                               # 初始化 ~/.markbot（默认 standard 档位 + 终端里向导填模型服务）
markbot "把 hello.txt 的内容总结成一句话"   # 一次性执行
markbot chat                               # 交互式多轮会话（/new、/session、/skills、/skill:<name>、/exit）
markbot selftest                           # 自检：依赖方向、运行时视图、Agent Loop
markbot doctor                             # 运行时诊断
```

`markbot init` 在终端里会依次询问 provider / model / base_url / api_key（回车接受默认值），
也可以用参数一条命令完成：

```bash
markbot init --model sensenova-6.8-flash --base-url http://127.0.0.1:3000/v1 --api-key sk-...
markbot init --force --profile unrestricted # 显式换到最宽松档位（不再逐次确认）
```

生成的 `config.toml` 默认是 **`standard` 档位**（`profile = "standard"`：写文件、执行命令
逐次确认），并预置了只读类命令的 `allow_exec`。确认自己完全信任这台机器与模型时，
再用 `--profile trusted` / `--profile unrestricted` 放宽；受保护目录与能力上限这类
硬性拒绝在任何档位都生效。

初始化后要调整模型服务、权限档位或飞书/微信渠道，运行 `markbot config` 打开终端向导：
支持方向键选择、Enter 确认、←/Esc 返回；所有改动先留在草稿里，确认摘要后再保存或放弃。
提供“快速配置”（模型服务 + 权限档位）与“高级配置”（模型参数、权限与命令放行、飞书/微信
渠道、界面与日志），密钥输入不回显，只写入 `secrets.toml`（0600）；更新时保留
`config.toml` 里的其它配置与注释。保存后会检查 gateway / 服务状态，询问是否立即重启让配置
生效（`--restart` / `--no-restart` 可跳过询问；带
`--provider/--model/--base-url/--api-key/--profile` 参数时非交互直接更新）：

```bash
markbot config                                  # 交互式配置向导
markbot config --model deepseek-chat --profile standard
```

首次使用建议：

```bash
markbot doctor                 # 查看 provider、工具数、技能数、包状态
markbot skills                 # 查看技能索引
markbot packages               # 查看分发包与信任状态
```

## 命令一览

| 命令 | 作用 |
|---|---|
| `markbot init [--force] [--home DIR] [--provider P] [--model M] [--base-url URL] [--api-key KEY] [--profile 档位]` | 初始化 `~/.markbot`：生成配置（默认 `standard` 档位）、密钥文件、信任表与目录；终端里向导填模型服务 |
| `markbot config [--home DIR] [--restart\|--no-restart] [--provider P] [--model M] [--base-url URL] [--api-key KEY] [--profile 档位]` | 配置向导：交互更新模型服务、权限档位与渠道；保存后引导/自动重启 gateway 或 systemd 服务让配置生效 |
| `markbot "<prompt>"` | 一次性执行请求 |
| `markbot chat` | 交互式会话；同一 session 保留多轮上下文，`/new` 开新会话；支持输入历史、Tab 补全命令/技能、Alt+Enter/Shift+Enter 换行、Markdown 渲染与底部状态栏 |
| `markbot selftest [--inject-failure <pkg>]` | 自检与故障注入隔离验证 |
| `markbot doctor [--validate] [--learned-paths]` | 诊断、manifest/能力校验、学习层越界检查 |
| `markbot skills` | 列出技能索引 |
| `markbot skills import <目录\|SKILL.md> [--force] [--source S] [--slug S] [--version V]` | 导入外部技能到 `learned/` 并记录来源/版本/hash |
| `markbot packages` | 列出分发包与信任状态 |
| `markbot trust <name> [--project] [--revoke] [--diff]` | 信任 / 撤销信任一个包；`--diff` 只查看文件级变更不批准 |
| `markbot reload` | 重新合成运行时视图 |
| `markbot optimize [--dry-run] [--k N] [--approve-skills] [--gate-suites coding,browser]` | 运行离线优化器（技能改动需 `--approve-skills`） |
| `markbot rollback [--list] [--to HASH]` | 回滚学习层快照 |
| `markbot memory {status,search,consolidate,restore}` | 查看、检索、整理与回滚长期记忆（`restore --list` / `--to NAME`） |
| `markbot project {add <名称> <路径>,list,remove <名称>}` | 登记 / 查看 / 删除可绑定的项目 |
| `markbot eval {--suite coding\|browser,--trend}` | 运行编码 / 浏览器评测，或查看评测趋势 |
| `markbot stats [--days N] [--json]` | 按天统计回合、失败、工具失败率、token 与定时任务 |
| `markbot service {install,uninstall,status} [--dry-run]` | 开机自启与守护（systemd 用户服务 / Windows 计划任务） |
| `markbot serve [--host H] [--port P] [--allow-remote]` | 启动 HTTP 入口（实现位于 `markbot/server/`） |
| `markbot gateway {start,run,stop,restart,status}` | 后台托管 HTTP 入口与已配置的渠道（飞书 / 微信），日志写入 `~/.markbot/gateway/YYYY-MM-DD.log`；`run` 为前台守护模式 |
| `markbot sessions {status,migrate [--dry-run]}` | 会话归档存储统计；清理可从 `events.jsonl` 重建的旧派生文件 |
| `markbot secrets {status,migrate [--dry-run]}` | 检查 / 迁移 `config.toml` 里的明文密钥到 `secrets.toml` |
| `markbot backup [--out FILE] [--home DIR] [--include-secrets]` | 打包 home 关键数据（默认不含 `secrets.toml`/`auth.token`，内含逐文件 sha256 manifest） |
| `markbot restore <备份文件> [--home DIR] [--force]` | 校验 manifest 后恢复；目标非空或 `serve` 运行中需 `--force` |
| `markbot cron {list,add,run,history}` | 管理定时任务；调度器随 `serve`/`gateway` 启动，聊天内使用需先 `markbot trust cron` |

> cron 表达式（`--cron "0 9 * * *"`）需要额外安装：`pip install -e ".[cron]"`；固定间隔与一次性任务不依赖 croniter。

## 配置

配置优先级：**项目 `.markbot/settings.toml` > 用户 `~/.markbot/config.toml` > 内置默认值**。

`~/.markbot/config.toml` 完整示例：

```toml
[agent]
provider = ""                  # 留空则按 model 推断
model = "claude-sonnet-4-5"
base_url = ""                  # 覆盖默认接口地址
api_key = ""                   # 模型服务密钥
max_tokens = 4096
context_window = 131072        # 模型上下文窗口（token），与输出上限 max_tokens 是两回事
max_steps = 30
max_tool_calls = 200          # 单回合工具调用总数上限；超限时只执行预算内的调用，其余跳过并收尾
tool_timeout_s = 60
parallel_tools = true
max_concurrent_turns = 4       # serve/gateway 同时执行的回合数；同一会话始终串行
context_budget_ratio = 0.8     # 用量达到 context_window 的 80% 时触发上下文压缩

[permissions]
# init 生成的配置默认就是 standard（写/执行逐次确认）；完全可信任时再改 unrestricted。
profile = "standard"           # strict | standard | trusted | unrestricted（完全不询问）
confirm_on_write = true
confirm_on_exec = true
# 免逐次确认的命令：按程序名（allow_exec）或整条命令前缀（allow_commands，* 结尾）
# allow_exec = ["curl", "git"]
# allow_commands = ["curl -s http://127.0.0.1:11235/*"]

# 允许以环境变量注入命令的密钥 -> 允许使用它的程序（["*"] 不限）。
# 值写在 [secrets]；模型调用 run_command 时只写 secrets=["NAME"]，命令里用 "$NAME" 引用，
# 执行时才注入，模型、会话归档与日志里都只出现名称。
# [permissions.secret_env]
# CRAWL4AI_API_TOKEN = ["curl"]

# MarkBot home（~/.markbot）整体受保护：文件工具与命令都不能读写学习层、配置、信任表、
# 日志与会话归档（与档位无关）。默认开放 ~/.markbot/workspace（读写）与 ~/.markbot/media
# （只读，渠道收到的图片/文件）；需要更多目录时在 [permissions] 下追加：
# extra_writable_dirs = ["~/scratch"]
# extra_readable_dirs = ["~/Downloads"]
# extra_protected_dirs = ["~/.markbot_old"]   # 旧版数据目录等，同样禁止工具访问

[packages]
allow_project_packages = false # 开启后才加载 <project>/.markbot/

# MCP server（需要安装可选依赖：pip install -e ".[mcp]"）
# [tools.mcp_servers.filesystem]
# type = "stdio"               # stdio | sse | streamableHttp；留空按 command/url 推断
# command = "npx"
# args = ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
# enabled_tools = ["*"]        # ["*"] = 全部能力；指定名单时只注册这些工具，不注册资源/提示
# expose = "deferred"          # 默认按需加载（load_tools）；"direct" 常驻上下文
# tool_timeout = 30
#
# [tools.mcp_servers.remote]
# url = "https://example.com/mcp"
# headers = { Authorization = "Bearer ${MCP_TOKEN}" }  # ${VAR} 从进程环境变量展开

# 供工具通过 secret:<name> 读取的密钥，不进入模型上下文；
# 值请写在 secrets.toml（0600），config.toml 里只写 env:NAME 引用
[secrets]
# EXAMPLE_KEY = "env:EXAMPLE_KEY"

[ui]
show_progress = true           # 显示过程提示（CLI 交互/渠道进度），false 则只看最终答案

[logging]
enabled = true                 # 总开关
runtime = true                 # logs/runtime/YYYY-MM-DD.md
interaction = true             # logs/interaction/YYYY-MM-DD.md（含完整模型报文；init 模板默认 false）
retention_days = 30            # runtime / gateway 按日文件保留天数
interaction_retention_days = 7 # 交互日志保留天数
max_total_mb = 500             # logs/ + gateway/ 总量上限，超出从最旧的交互日志开始删

[optimizer]
enabled = true
k = 1
max_rollouts_per_task = 4
max_sessions_per_task = 3
max_tasks_per_run = 5
idle_minutes = 30
```

- 配置读取：`MARKBOT_HOME` 覆盖数据目录（默认 `~/.markbot`）；业务配置全部走 TOML。
- 密钥放 `~/.markbot/secrets.toml`（0600）或写成 `env:NAME` 引用，**不要**写进 `config.toml`
  （`chat` / `serve` / `gateway` 启动时会拒绝）；其他环境变量见「运行环境、网络与启动检查」。
- `config.toml` 语法错误会**直接报错退出**，避免带着错误配置运行。
- 未配置 `context_window` 时启动会给出警告：压缩预算暂按 `max_tokens` 估算并以固定开销下限兜底，建议填写模型的真实上下文窗口。
- 其它所有加载失败（扩展、技能、包）只降级并记录警告。

### 项目级覆盖

```toml
# <project>/.markbot/settings.toml
[agent]
model = "claude-sonnet-4-5"

[permissions]
profile = "strict"
```

## MCP 工具

内置扩展 `src/markbot/extensions/mcp/` 会把 MCP server 的能力映射成普通工具，模型看到的名字是
`mcp_<server>_<tool>`。需要先安装可选依赖：

```bash
pip install -e ".[mcp]"
```

```toml
[tools.mcp_servers.filesystem]          # stdio：本地进程
command = "npx"
args = ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"]
enabled_tools = ["*"]                   # ["*"] = 工具 + 资源 + 提示；指定名单时只注册这些工具
expose = "deferred"                     # 默认按需加载；"direct" 则开局常驻上下文
tool_timeout = 30                       # 单次调用超时（秒）
connect_timeout = 20

[tools.mcp_servers.remote]              # 远端：type 留空时按 URL 推断 sse / streamableHttp
url = "https://example.com/mcp"
headers = { Authorization = "Bearer ${MCP_TOKEN}" }   # ${VAR} 从进程环境变量展开
```

行为约定：

- `type` 支持 `stdio` / `sse` / `streamableHttp`，留空按 `command` / `url` 推断。
- 工具默认 `deferred`：模型先用 `load_tools` 按名字、关键词或 `mcp_<server>` 前缀发现并加载，
  再调用；某个 server 需要常驻时写 `expose = "direct"`。
- 工具名只保留 `[A-Za-z0-9_-]`，超过 64 字符追加哈希后缀；重名时先注册者生效并记录冲突。
- 参数契约使用服务端下发的 JSON Schema，客户端只做 provider 兼容化（本地 `$ref` 提升、`nullable` 归一）。
- 声明了 `readOnlyHint` / `idempotentHint` 的工具在瞬态错误后最多重试一次；有副作用的调用
  发出后若连接中断或超时，返回「结果未知」且**不会重放**，避免重复副作用。
- 会话中断会按 server 粒度自动重连；单个 server 连不上只记 warning 并跳过，不影响其它能力。
- MCP 连接由扩展私有的事件循环线程持有，跨回合复用，并在 `markbot` 退出时关闭。
- 服务端 URL 写入日志前会去掉凭据、路径细节与查询串。
- MCP 返回的图片/二进制资源只给出占位说明，不会把 base64 塞进模型上下文。
- `capabilities`（可选）给该 server 的全部工具声明能力，走统一权限策略（例如 `["net:*", "ui"]`
  在 strict 档位下会被拒绝）；`confirm_tools`（可选）列出需要逐次确认的工具名（支持 `*` 通配），
  无人值守的定时任务里这些工具一律被拒绝。

### 浏览器（Playwright MCP，快速接入）

内置的 `fetch_url` 不执行 JavaScript，遇到登录、JS 渲染、反爬页面会失败（结果里带 `blocked=true`
提示）。需要真正的浏览器时，先通过 MCP 接入微软的 [Playwright MCP](https://github.com/microsoft/playwright-mcp)
（需要 Node.js 20+；首次运行 `npx` 会下载浏览器）：

```toml
[tools.mcp_servers.playwright]
command = "npx"
args = [
  "-y", "@playwright/mcp@latest",
  "--user-data-dir", "~/.markbot/browser-profile",   # 持久化登录态；不要指向你日常用的浏览器配置
  # "--headless",                                    # 无界面运行（服务器上建议打开）
  # "--isolated",                                    # 配置只放内存，不保留登录态
  # "--proxy-server", "http://192.168.71.90:7891",   # 需要代理时
]
tool_timeout = 60                 # 页面加载与等待可能较慢
connect_timeout = 60              # 首次启动要下载/拉起浏览器
capabilities = ["net:*", "ui"]    # strict 档位下整体禁用
# 有副作用的动作逐次确认（点击、输入、提交表单、上传文件、执行脚本）
confirm_tools = [
  "browser_click", "browser_type", "browser_fill_form", "browser_select_option",
  "browser_press_key", "browser_drag", "browser_file_upload", "browser_handle_dialog",
  "browser_evaluate", "browser_run_code",
]
```

工具在模型侧显示为 `mcp_playwright_browser_navigate`、`mcp_playwright_browser_snapshot` 等。

安全注意：

- 浏览器能访问的范围不受 `[tools.web] allow_private` 约束（它是独立进程）。Playwright MCP 的
  `--allowed-origins` / `--blocked-origins` 可以收窄范围，但官方说明它们**不是安全边界**（不影响重定向）；
  对内网有顾虑时请在网络层隔离。
- 同一个 `--user-data-dir` 同时只能被一个浏览器实例使用；并发会冲突。
- `confirm_tools` 按工具名匹配，Playwright MCP 版本升级后工具名可能变化，连接后可在
  `~/.markbot/cache/runtime_view.json` 的 `sources` 里核对实际注册的工具名。
- `--user-data-dir` 里会保存登录 cookie，权限等同于你的账号；请放在 MarkBot home 内并只给本人读写。
- 网页内容可能包含提示注入，`confirm_tools` 里的动作执行前请核对确认消息里的参数。
- 定时任务里没有确认对象，`confirm_tools` 中的工具会被直接拒绝；只读动作（打开、快照、截图）仍可用。

## 编码工具（ADR 0012）

| 工具 | 作用 |
|---|---|
| `edit_file` | 把唯一出现的 `old_string` 替换为 `new_string`，保留换行风格，返回 diff；`old_string` 为空表示新建 |
| `apply_patch` | 应用 unified diff，可多文件/新建/删除；全部对上才落盘。`paths` 必须列出涉及的文件 |
| `grep_search` | 搜索代码（有 ripgrep 用 rg，否则 Python 兜底），返回 `路径:行号:内容` |
| `file_outline` | 列出类、函数、方法与行号 |
| `process_start` / `process_read` / `process_write` / `process_kill` / `process_list` | 后台运行 dev server、watch、长构建，增量读取输出 |
| `run_tests` | 自动识别 pytest / npm test / go test / cargo test，返回通过/失败数与失败用例 |
| `run_checks` | 运行 ruff / mypy / pyright / eslint / tsc 等检查 |
| `todo_write` / `todo_read` | 多步骤任务的计划清单（每轮注入上下文，聊天里 `/status` 可见） |

```toml
[dev]
verify_reminder = true            # 改了代码却没跑测试/检查时，结束前提醒模型验证一次
test_command = ""                 # run_tests 默认命令；留空自动识别
checks = ["ruff check src tests"] # run_checks 默认命令；留空自动识别
```

- 文件在本会话读取后被外部修改（例如你在编辑器里改了），`edit_file` / `apply_patch` / `write_file` 会拒绝并要求重新读取。
- 写文件都是原子的；每个会话有可读写的临时目录 `~/.markbot/sessions/<id>/scratch/`。
- 超限工具结果落到 `~/.markbot/sessions/<id>/files/`，同目录 `index.txt` 是索引；上下文只留
  路径与预览，`<env>` 会给出结果目录，模型按需用 `read_file` / `grep_search` 回读。
- `run_tests` / `run_checks` 的命令按 `run_command` 的规则检查权限：要免确认，把 `python`、`npm`、`ruff` 等加进
  `[permissions].allow_exec`。

### 项目、子代理、Git 与交付（ADR 0013）

```bash
markbot project add markbot2 D:/Source/markbot2   # 登记项目（只能在已登记的项目之间切换）
markbot project list
markbot project remove markbot2
markbot --project markbot2 "跑一下测试并修复失败的用例"
markbot eval --suite coding                       # 在 evals/coding/ 的小仓库上评测编码能力
```

- 飞书里 `/project` 查看、`/project <名称>` 切换、`/project off` 回到默认工作区。绑定项目后文件读写与命令都在项目目录里执行，
  并自动带上项目的 AGENTS.md / CLAUDE.md 与 README 开头。
- `spawn_agent`：把独立子任务交给子代理（explorer / reviewer / tester / researcher / general，或 `sub_agents/*.md`
  自定义角色），只返回结果摘要；一次回复里的多个调用并行执行。
- Git：`git_status`、`git_diff`、`git_log`、`git_commit`（默认只提交列出的文件，拒绝密钥文件）、`git_branch`、`git_worktree`。
  把 `git` 加入 `[permissions].allow_exec` 后 standard 档位也免确认；`run_command` 里的 force push、`reset --hard`、
  `clean -f`、`rebase` 等危险操作总是需要确认。
- `write_report`：生成带改动文件与测试结果的交付报告（Markdown），飞书会把文件一起发出。

```toml
[agent]
prompt_cache = "auto"           # Anthropic 提示缓存：auto 仅官方接口开启

[subagents]
max_steps = 20
max_parallel = 3
result_max_chars = 8000

[projects]                      # 也可以在这里登记项目
# markbot2 = "D:/Source/markbot2"
```

## 常驻运行与可靠性（ADR 0010）

### 开机自启与守护

```bash
markbot service install --dry-run   # 预览将写入的文件与执行的命令
markbot service install             # Linux：systemd 用户服务；Windows：计划任务「MarkBot」
markbot service status
markbot service uninstall
```

- 服务运行的是 `markbot gateway run`（前台守护模式）：serve 与飞书渠道退出后自动拉起（指数退避）。
- Linux 下未登录也要运行：`loginctl enable-linger $USER`；日志：`journalctl --user -u markbot -f`
  或 `~/.markbot/gateway/`。由 systemd 管理时请用 `systemctl --user stop|restart markbot`。
- serve 内的后台组件（定时任务、记忆整理、空闲归档、热重载、日志清理）崩溃后自动重启，并向最近一次
  对话的聊天发告警；`GET /health` 返回 `status`（ok / degraded / down）与各组件状态。
- `SIGTERM` 时优雅停机：等在途回合最多 60 秒，超时取消（中断的工具会补齐结果并归档）。

### 长任务：异步执行、停止与进度

飞书渠道默认用异步任务（`[channels.feishu] async_tasks = true`）：提交后流式显示当前动作进度（思考中、网上找资料中、执行命令中等）；工作线程
内联等待 `task_wait_s`（默认 120 秒），到点后把事件泵交给后台 tail 继续更新同一条流式消息，
工作线程立即处理后续消息，最终结果只投递一次。聊天里可用：

| 命令 | 作用 |
|---|---|
| `/status`（或「状态」）、`/tasks` | 当前动作（思考中 / 搜索资料 / 调用工具等）、步数、已用时长、最近任务 |
| `/stop`（或「停止」） | 停止当前任务，已完成的部分保留在会话里 |
| `/btw <补充要求>`（或「插话」） | 给**正在执行**的任务补一句话，模型在下一个安全点看到并调整，不新起一轮 |
| `/retry`（或「重试」） | 重新执行上一条请求 |
| `/help`（或「帮助」） | 列出会话控制命令 |

`/status`、`/stop`、`/btw`、`/help` 由 MarkBot 的统一命令层实现，各渠道只负责转发；`/retry`
等依赖渠道本地状态的命令留给渠道自己处理。`/btw` 是软插话：不会打断当前正在执行的工具或
模型调用，要立即停请用 `/stop`；任务还在排队（尚未开始执行）时不能用 `/btw`。

服务重启时被中断的任务会通知原聊天。HTTP 接口（都需 `X-MarkBot-Token`）：

| 接口 | 说明 |
|---|---|
| `POST /tasks` | 请求体同 `/chat`，立即返回 `202 {task_id, session_id, state}` |
| `GET /tasks/<id>/events?after=N&wait=25` | 长轮询事件（`status`/`delta`/`tool`/`done`），用返回的 `next` 续读 |
| `GET /tasks/<id>`、`GET /tasks?session_id=&active=1` | 任务状态 |
| `POST /tasks/<id>/cancel`、`POST /tasks/<id>/detach` | 取消；不再等待（结束后主动推送） |
| `POST /sessions/<id>/cancel`、`GET /sessions/<id>/status` | 按会话停止 / 查询进度 |
| `POST /commands` | 统一会话命令：`{"command": "btw", "args": "...", "session_id": "..."}` 或 `{"text": "/btw ...", "session_id": "..."}`；没有 `session_id` 时可带 `chat_id`，按该聊天唯一活跃任务定位会话（用于话题隔离下的顶层控制命令） |

### 定时任务

```toml
[cron]
max_concurrent = 2          # 同时执行的任务数
job_timeout_s = 1800        # 单次超时，超时取消；0 不限
max_retries = 1             # 失败重试次数
retry_backoff_s = 300
misfire_policy = "run_once" # 停机期间错过的触发：run_once（宽限期内补跑一次）| skip
misfire_grace_s = 21600
alert_after_failures = 2    # 连续失败几次通知聊天；0 关闭
```

注意：崩溃恢复是「至少一次」语义，执行到一半崩溃的任务重启后会再跑一次，有副作用的任务请写成幂等。

`commitments` 工具（默认 deferred，随 cron 扩展加载）记录与管理用户的承诺/待办：`add` / `list` /
`complete` / `cancel`。它只做到期提醒（复用定时任务 tick 与上面的通知门控），不像 cron 那样在到点
驱动 Agent 执行任务；`[commitments]` 可调整提取、提前量与提醒开关（默认开启）。

### 备用模型

```toml
[[agent.fallbacks]]
provider = "openai_compat"
model = "deepseek-chat"
base_url = "https://api.deepseek.com/v1"
api_key = "env:DEEPSEEK_API_KEY"      # 或 api_key_secret = "DEEPSEEK_API_KEY"（[secrets] 里的名字）

[agent]
circuit_failures = 3        # 连续失败几次熔断该模型
circuit_cooldown_s = 300
```

主模型重试耗尽仍失败时按顺序切换；流式已经输出了内容时不会换模型重放。备用模型的密钥不要以明文写在
`config.toml`（会被启动检查拦截），`secrets.toml` 里的 `[[agent.fallbacks]]` 会整体覆盖 config.toml 的列表，
建议用 `env:` 或 `api_key_secret`。

### 消息不丢（ADR 0011）

飞书与微信渠道的收件箱/发件箱分别存在 `~/.markbot/channels/feishu/feishu.db` 与
`~/.markbot/channels/weixin/weixin.db`：收到的消息先落库再处理，渠道重启后
没处理完的消息会重新处理（已提交为后台任务的不会重复提交，结果由服务端推送）；主动通知（定时任务结果、
后台任务结果、告警、承诺到期）发送失败会退避重试，最多 8 次。

主动通知统一经过门控：回复为 `NO_REPLY` 时不投递、相同内容在窗口内去重、免打扰时段
延迟（urgent 穿透）、按小时限流：

```toml
[notify]
enabled = true
# quiet_hours_enabled = true
# quiet_hours_start = "23:00"
# quiet_hours_end = "08:00"
# dedupe_window_s = 3600       # 0 关闭去重
# urgent_bypasses_quiet_hours = true
# max_per_hour = 0             # 每聊天每小时上限，0 不限（urgent 豁免）
```

### 用量、统计与监控（ADR 0011）

```bash
markbot stats --days 7          # 按天：回合、失败、工具失败率、token、定时任务
markbot stats --days 1 --json
curl -s -H "X-MarkBot-Token: $(cat ~/.markbot/gateway/auth.token)" \
  http://127.0.0.1:8787/metrics    # Prometheus 文本格式（只有计数；/metrics 与其它接口一样需要令牌）
```

- 结构化事件写在 `~/.markbot/logs/events/YYYY-MM-DD.jsonl`（回合 / 工具 / 模型调用的耗时、结果、token），
  不含对话正文，可以用 `jq` / `duckdb` 分析；保留期同 `[logging] retention_days`。
- 每日 token 上限：`[agent] daily_token_budget = 2000000`（0 不限），超过后拒绝新回合直到次日；
  单回合/每日成本预算可用 `[agent] turn_token_budget` / `turn_cost_budget` / `daily_cost_budget`（0 不限）。

### 模型分工与内容审核（ADR 0011）

```toml
[agent.roles.fast]          # 上下文压缩、记忆整理与路由 fast 档用更便宜的模型
model = "<同一网关上更便宜的模型名>"   # 只写 model 时沿用主模型的网关与密钥
# provider / base_url / api_key = "env:NAME" / api_key_secret（[secrets] 里的名字） 也可以单独指定
# context_window = 32000  # 可选：装不下当前历史+本轮的请求不会路由到该角色
# vision = false          # 可选：带图片的请求不会路由到该角色

[agent]
moderation_markers = ["risk control"]   # 追加网关特有的审核拒绝文案
moderation_new_session = true           # 审核拒绝且无法恢复时自动换到带摘要的新会话
```

### 智能与效率（路由 / 验证 / 记忆检索 / 度量）

模型分级路由按任务复杂度确定性选已配置的角色模型（不额外调模型）：总结/改写/
起草/翻译等轻任务走 `fast`、编码/审查走 `coder`、长/复杂任务走主模型并提高推理
档位；普通问答及其余任务走主模型且不覆盖推理档位；没配对应角色时行为不变。长
历史里的短追问不会降到 `fast`；角色下声明了 `context_window` / `vision` 时，装不
下当前上下文或带图片的请求不会路由到该角色。注意 fast 会承接轻任务的完整工具
循环，若 fast 是不支持工具调用的小模型，把 `fast_role` 设为 `""` 关闭该档。项目
`.markbot/settings.toml` 不能改本节。

```toml
[agent.routing]
enabled = true
complex_min_score = 60
long_history_chars = 20000     # 历史达到该字符数时短追问不降 fast；0 关闭
light_task_max_chars = 12000   # 轻任务降 fast 的 prompt 上限；0 关闭
# fast_role = "fast"   # "" 禁用该档
# coder_role = "coder"
```

验证闭环：本回合改了代码又声称完成时，系统先要求跑测试/检查，失败信息注入
继续修复，最多 `verify_max_attempts` 次，用尽后答复标注未验证；文档/配置改动
至多提醒回读。旧 `verify_reminder = false` 等价 `verify_mode = "off"`。

```toml
[dev]
verify_mode = "enforce"   # off | remind | enforce
verify_max_attempts = 2
```

停滞检测（同工具同参数重复、连续失败、无进展）、只读工具短 TTL 缓存、相同
工具结果去重都在 `[efficiency]` 配置（默认开，阈值 0 或 `enabled = false`
关闭对应项）。所有 direct 工具始终下发，deferred 工具经 `load_tools` 按需激活；
本会话成功调用过的 deferred 工具会自动保留，后续回合继续下发。

记忆检索为 FTS5 BM25 + 中文二元组 + 标题/时效/重要性加权的统一排序（常驻与 wiki
同池），索引内存现建、不落盘，`forget` 后立即可见。可选开启向量混合检索（默认关闭）：

```toml
[memory.embedding]
enabled = true
endpoint = "https://api.openai.com/v1"   # OpenAI 兼容 /embeddings 服务
model = "text-embedding-3-small"
api_key = "env:EMBEDDING_API_KEY"        # 或 api_key_secret / secrets.toml
# weight = 1.0
```

开启后记忆正文与查询文本会发往该 endpoint（项目配置不能改本节），只应在信任该服务
时启用；索引只存向量与哈希，`forget` 会同步删除。

上下文压缩摘要为六段结构（目标/已做决定/改动文件/未完成/验收标准/风险与
关键标识符），标识符确定性补回不丢失。

`markbot stats` 另含任务成功率、平均步数、每任务 token、延迟 p50/p95、重试/
停滞/缓存命中/路由分布；成本仅在配置单价时计算：

```toml
[stats]
input_per_1k = 0.0
output_per_1k = 0.0
# cached_input_per_1k = 0.0
# cache_write_per_1k = 0.0
# currency = "CNY"

# [stats.models."deepseek-chat"]   # 按模型覆盖单价，未写字段回退全局
# input_per_1k = 0.5
# output_per_1k = 2.0
```

### 定时任务的权限提示

创建定时任务时会检查无人值守执行可能被拒绝的操作（命令不在 `allow_exec`、写文件需要确认、用到的密钥没有在
`[permissions.secret_env]` 登记），并在回复里提示；运行中真的有操作被拒时，会向任务的聊天发一次提示
（原因不变不重复提示）。

试运行检查清单见 [docs/runbook-7day-trial.md](docs/runbook-7day-trial.md)。

### 微信个人号渠道

`channels/weixin` 是一个外置网关：用 iLink HTTP 长轮询收发个人微信消息，再通过本机 HTTP 调用
`markbot serve`。不需要公网地址，也不需要本地微信客户端。

```toml
[channels.weixin]
markbot_url = "http://127.0.0.1:8787"
allow_from = ["wxid_xxx"]     # 必须填写：留空拒绝所有发送者；修改后自动生效，无需重启
send_typing = true            # 处理期间显示「对方正在输入」
# port = 8791                 # 授权确认/后台通知只监听 127.0.0.1
# state_dir = "~/.markbot/channels/weixin"   # account.json 与 weixin.db
# media_dir = "~/.markbot/media/weixin"
```

首次使用先扫码登录（二维码打印在终端；`pip install qrcode` 可在终端直接显示二维码，否则打印链接）：

```bash
python channels/weixin/channel.py --login
python channels/weixin/channel.py --check     # 配置、登录状态与 MarkBot 连通性
markbot gateway start                         # 配置了 [channels.weixin] 后自动一起托管
```

行为要点：

- token 保存在 `~/.markbot/channels/weixin/account.json`（0600），过期后重新 `--login --force`；
- 支持文本、图片、语音、文件、视频；媒体下载并解密后把本地路径写进提示词，语音优先用微信自带转写，
  否则调用 `[transcription]` 配置的 `/audio/transcriptions`；
- 回复按 1800 字分片；微信会把普通文本里的尖括号当标记并吞掉后续内容，渠道会自动换成全角；
- 回复里的 `![说明](本地绝对路径)` / `[文件名](本地绝对路径)` 会加密上传到微信 CDN 后作为媒体发出；
- 支持 `/new`、`/session`、`/allow`、`/deny`、`/project`、`/retry`，以及 MarkBot 统一实现的
  `/stop`、`/status`、`/btw`；授权确认回复 `1` / `2` / `3`；
- 与飞书一样用收件箱/发件箱保证重启不丢消息，主动通知失败按指数退避重试。

细节与限制见 [channels/weixin/README.md](channels/weixin/README.md)。

### ESP32 语音终端渠道

`channels/esp32` 是局域网 ESP32 语音设备的桥接进程：设备上传 WAV → 固定流程转写
（顶层 `[transcription]`）→ MarkBot `/tasks` → 按句切分调用顶层 `[tts]`（OpenAI 兼容
`/audio/speech`，返回 WAV）→ 设备同时上屏文字并播放音频。设备只通过本渠道访问，
MarkBot 本身不对局域网暴露；工具确认与主动通知走本机回调进入设备事件流。

```toml
[channels.esp32]
host = "0.0.0.0"
port = 8792
allow_from = ["kitchen"]

[channels.esp32.devices]
kitchen = "env:ESP32_KITCHEN_TOKEN"   # 设备令牌，至少 16 字符
```

固件是独立工程，不在 `src/markbot` 内：[firmware/esp32/README.md](firmware/esp32/README.md)。
配置示例、设备协议、安全约定与限制见 [channels/esp32/README.md](channels/esp32/README.md)。

## 运行环境、网络与启动检查（ADR 0009）

```toml
[shell]
program = "auto"          # auto | bash | sh | pwsh | powershell | cmd | <可执行文件路径>
                          # auto：Linux/macOS 用 bash（没有则 /bin/sh），Windows 用 pwsh（没有则 powershell，再 cmd）
passthrough_env = []      # 额外透传给子进程的环境变量名；代理变量（HTTP(S)_PROXY/NO_PROXY）默认透传

[tools.web]
# fetch_url 默认禁止访问私网/回环/链路本地等非公网地址（防 SSRF），每一跳重定向都会检查。
# 确需访问的内网服务在这里登记：主机、主机:端口，或 CIDR
allow_private = ["192.168.71.90:11235"]
proxy = ""                # 例如 "http://192.168.71.90:7891"；留空时读取环境变量 HTTPS_PROXY 等
user_agent = ""           # 留空使用内置的浏览器 UA

[security]
allow_plaintext_secrets = false   # config.toml 含明文密钥时拒绝启动 chat/serve/gateway

[packages]
trust_repo_from_git = false       # 默认关；设 true 后仓库内置包已提交且无未提交改动时自动信任（开发模式）
```

- 每轮请求的系统提示里会注入 `<env>` 块：当前时间与时区、操作系统、命令 shell、工作目录，
  模型不需要再调用工具查时间，也会按正确的 shell 语法写命令；`max_turn_seconds > 0` 时还会在
  易变分节注入 `<budget>` 块说明本回合时间上限，模型可据此规划节奏。
- `fetch_url` 省略协议头时先试 `https://`，失败再退回 `http://`；二进制内容（PDF、图片等）
  不再按文本解码；`verify_tls = false` 只对 `allow_private` 里的主机生效。
- 明文密钥：`config.toml` 里有明文 `api_key` / `[secrets]` 时，`markbot chat`、一次性执行、
  `markbot serve` 与 `markbot gateway start` 会拒绝启动。先 `markbot secrets migrate --dry-run`
  预览，再 `markbot secrets migrate`，然后到对应平台轮换密钥。临时放行：命令行加
  `--allow-plaintext-secrets`，或环境变量 `MARKBOT_ALLOW_PLAINTEXT_SECRETS=1`。
- 记忆索引写满时不再拒绝写入：先缩短最旧条目的摘要，仍超出再把最旧的非永久页面移出索引
  （页面正文保留，`memory_search` 仍能检索）。内容相同、或新旧一方完整包含另一方的事实不会重复追加。
- 能力包因未信任被跳过时，第一次对话的回复末尾会提示一次如何启用；`markbot doctor` 会单独列出被跳过的包。

## 权限与信任

### 权限档位

| profile | 读文件 | 写文件 | 执行命令 | 网络 | 密钥 |
|---|---|---|---|---|---|
| `strict` | 允许能力内 | 拒绝 | 拒绝 | 拒绝 | 拒绝 |
| `standard` | 允许能力内 | 需确认 | 需确认 | 允许能力内 | 允许 |
| `trusted` | 允许能力内 | 允许能力内 | 允许能力内 | 允许能力内 | 允许 |
| `unrestricted` | 允许能力内 | 直接执行 | 直接执行 | 允许能力内 | 允许 |

`strict` 拒绝写/执行/网络/密钥；`standard` 对写与执行逐次确认；`trusted` 跳过写入确认，执行命令时默认只有放行名单内的命令免确认（`trusted_exec = "listed"`；设为 `"all"` 恢复全部免确认），仍受能力清单与路径边界约束。

`unrestricted`（完全可信任）连下面「总是需要确认」的那些命令也不再询问，任何「需要授权」的动作都直接执行。
工具自身发起的确认（例如长期记忆的覆盖/删除、非内置技能脚本、浏览器/桌面/MCP 动作、结束进程等）
在该档位下也一律跳过；无人值守的定时任务在 `unrestricted` 下同样不会被确认拦下。
它只关掉**询问**，不关掉**拒绝**：能力清单（`exec:*` 能跑什么）、工作区与受保护目录边界
（MarkBot home、学习层、配置、密钥）依旧生效，越界的调用仍然返回 `permission denied`。

无论档位与名单如何，以下命令**总是**需要确认（`unrestricted` 除外）：内联解释器（`python -c`、`node -e`…）、
shell 与提权（`sh`/`bash`/`eval`/`sudo`…）、命令替换（`$()`、反引号）、解码管道（`base64 -d`…）。
放行名单会检查命令中的**每一个**程序，`allow_commands` 只匹配不含 `; | & > <` 的单条命令。

命令扫描只能识别字面路径。需要内核级保证时开启（仅 macOS）：

```toml
[permissions]
os_sandbox = "macos"   # 命令经 sandbox-exec 执行，受保护目录（home、学习层、配置）禁止读写
路径越界一律拒绝；能力声明语法：

```text
fs.read:<glob>   fs.write:<glob>   net:<host|*>   exec:<program|*>   secret:<name>   ui
```

要免掉逐次确认，可以按程序名或整条命令前缀放行：

```toml
[permissions]
allow_exec = ["curl", "git"]                              # 这些程序免确认
allow_commands = ["curl -s http://127.0.0.1:11235/*"]     # 或只放行某条命令（* 结尾为前缀匹配）
```

在飞书会话里也可以临时授权：发送 `/allow curl` 让该会话免确认执行 curl，`/deny curl` 撤销，`/allow` 查看当前授权。没有放行时，机器人会在会话里询问，回复 `1` 允许、`2` 拒绝、`3` 本轮不再重复确认（3 分钟内有效；`3` 仅在当前这次问答内生效，回合结束即失效）。

飞书渠道除了文本，还会解析富文本、卡片和分享卡片；图片、文件、语音会下载到 `~/.markbot/media/feishu` 并把路径写进提示词。收到消息先加 `react_emoji` 表情，处理完成后移除并换成 `done_emoji`。回复按内容复杂度自动选择纯文本、富文本或 Markdown 卡片发送，卡片失败会回退纯文本。`group_policy` 控制群聊是否需要 @ 机器人，`topic_isolation` 让群内每个话题使用独立会话，`reply_to_message` 开启引用回复，`allow_from` 限制发送者（留空时普通消息兼容旧配置放行但会警告，确认操作一律拒绝；强烈建议显式填写，微信则留空拒绝所有发送者）。

### 信任表

第三方包首次加载时 hash 不在信任表中，默认**拒绝加载**：

```bash
markbot trust office          # 信任用户目录包
markbot trust project --project
markbot trust office --revoke
```

包内容变化（hash 变化）会重新变为未信任，需要再次确认。`learned/` 由门禁自动信任，但会写入审计日志。
`markbot trust <name> --diff` 只展示与已批准版本的文件级变更清单，不批准。

## 目录布局

```text
~/.markbot/
├── config.toml        # 用户配置
├── secrets.toml       # 密钥（0600）
├── trust.json         # 信任表
├── VERSION            # 数据目录版本戳（markbot / schema 版本）
├── commitments.db     # 承诺/待办
├── notify.db          # 通知去重与延迟队列（免打扰时段）
├── workspace/         # 默认可读写工作区
├── media/             # 渠道收到的图片/文件（工具只读）
├── channels/          # 渠道状态（feishu/feishu.db、weixin/weixin.db、esp32/esp32.db）
├── packages/          # 用户安装的包
├── learned/           # 学习层（仅写入方持锁修改）
├── snapshots/         # 学习层快照
├── sessions/          # 会话归档
├── cron/              # 定时任务定义
├── memory/            # 记忆整理游标等运行状态
├── gateway/           # gateway 后台进程状态与日志
├── optimizer/         # runs / rejected
├── logs/              # runtime/、interaction/、events/ 按日期分文件 + optimizer.jsonl
└── cache/             # runtime_view.json

<project>/.markbot/
├── settings.toml      # 项目覆盖配置
├── extensions/        # 项目扩展（需项目信任）
├── skills/
└── trust.json
```

会话归档的目录结构：

```text
sessions/<session_id>/
├── meta.json          # 时间、领域、状态、步数、工具调用数
├── request.md         # 原始请求（已脱敏）
├── files/             # 输入附件与超限工具结果
├── scratch/           # 会话可读写的临时目录（按需创建）
├── events.jsonl       # 唯一事实来源：append-only 事件日志（已脱敏，含压缩移除的原文）
├── deliverable/       # 最终产出 final.md
└── feedback.json      # 可选：用户反馈
```

「轨迹」（当前上下文投影）与「压缩段」（每次压缩移除的原文）都从 `events.jsonl` 派生，
代码里统一用 `markbot.schema.session_log.SessionLog(dir).trajectory()` / `.compacted()` 读取。
旧版本额外写的 `trajectory.jsonl` / `compacted.jsonl` 默认不再生成（ADR 0007）；
外部脚本还要读它们时，在 `config.toml` 里打开：

```toml
[sessions]
legacy_views = true
```

升级后运行 `markbot sessions status` 查看占用，`markbot sessions migrate --dry-run` 预览清理。
迁移会逐条比对事件投影与旧文件，一致才删除；老归档里只存在于 `compacted.jsonl` 的压缩原文会保留。

### 备份与恢复

```bash
markbot backup --out ~/markbot-backup.tar.gz   # 默认不含 secrets.toml / auth.token
markbot restore ~/markbot-backup.tar.gz        # 校验 manifest 后恢复；目标非空或 serve 运行中需 --force
```

备份包含配置、信任表、学习层、记忆、会话、定时任务、承诺/通知库等关键数据，内含逐文件 sha256
清单；`logs/`、`cache/`、`gateway/` 等可再生目录不打包。需要连密钥一起备份时显式加
`--include-secrets` 并自行保管。

## 日志与排查

运行日志按自然日写入两个目录，当天所有会话追加到同一个 Markdown 文件：

```text
~/.markbot/logs/
├── runtime/
│   └── 2026-11-19.md      # 会话生命周期、工具调用、权限拒绝、压缩、错误与警告
├── interaction/
│   └── 2026-11-19.md      # 用户输入、发给模型的完整报文、模型回复、工具调用、返回给用户
└── optimizer.jsonl        # 优化器审计（仅 markbot optimize 写入）
```

交互日志包含完整请求报文，便于复现问题；其中密钥形状的字符串会被自动脱敏。不需要时可在 `config.toml` 关闭：

```toml
[logging]
enabled = true
runtime = true
interaction = false   # 只记录运行事件，不落盘模型报文
```

## 开发扩展

### A. 代码扩展

在 `extensions/` 下放一个 `.py` 或含 `__init__.py` 的目录，实现 `setup(api)`：

```python
from pydantic import BaseModel
from markbot.api import Tool, ToolResult


class GreetIn(BaseModel):
    name: str


def setup(api):
    async def greet(ctx, args: GreetIn):
        return ToolResult(content=f"hello {args.name}")

    api.register_tool(
        Tool(
            name="greet",
            description="向指定用户问好",
            params=GreetIn,
            handler=greet,
        )
    )

    # 事件钩子：tool_call 可返回 {"block": True, "reason": "..."} 拦截危险操作
    api.on("tool_call", lambda **kw: None)
```

注册先写入暂存区，`setup` 成功后一次性提交；失败只丢弃该扩展。

声明了 `fs.*` / `net:<host>` 能力的工具，要标注哪个参数是路径/URL，权限检查才不会落空
（未标注且参数名不在兜底名单里时，加载会给出警告）：

```python
class CopyIn(BaseModel):
    source: str = Field(json_schema_extra={"x-markbot-role": "path"})
    endpoint: str = Field(json_schema_extra={"x-markbot-role": "url"})

# 或者：Tool(..., arg_roles={"source": "path", "endpoint": "url"})
```

角色有 `path` / `url` / `command` / `program`；发给模型的 schema 会去掉这个标注。

### B. 技能

```text
skills/<name>/SKILL.md
```

```markdown
---
name: weekly-report
description: 根据销售数据生成周报。
allowed-tools: [read_file, xlsx_read]
---

# 步骤
1. 读取源数据，确认字段。
2. 生成结构化汇总并落盘。
3. 回读校验后给出路径。
```

启动时只加载索引，正文由 `read_skill` 按需读取；技能脚本执行需要双重授权。
`markbot skills import <目录|SKILL.md> [--source S] [--slug S] [--version V]` 可把外部技能导入
`learned/skills/` 并记录来源/版本/hash（同名需 `--force`）。

### C. 分发包

显式 manifest（`capabilities` 是包级上限，包内工具声明必须被覆盖）：

```toml
[package]
name = "office"
version = "0.1.0"
description = "Office 文档能力包"
priority = 100

[permissions]
capabilities = ["fs.read:./**", "fs.write:./**"]

[resources]
extensions = ["./extensions"]
skills = ["./skills"]
prompts = ["./prompts/*.md"]
```

也可以**不写 manifest**：只要目录含 `extensions/` 或 `skills/`，即按约定目录发现，并应用保守默认能力（`fs.read:./**`、`fs.write:./**`）。显式 manifest 优先。

#### 用 packages 定义一个常驻角色

如果只是想让 agent 始终按某个角色工作，不需要写扩展，利用包里的 `prompts` 资源即可。
在 MarkBot home 下建一个只含提示词的包，例如 `~/.markbot/packages/role/`：

```toml
# ~/.markbot/packages/role/markbot.toml
[package]
name = "role"
version = "0.1.0"
description = "常驻角色设定"

[resources]
extensions = []
skills = []
prompts = ["./prompts/ROLE.md"]
```

```markdown
<!-- ~/.markbot/packages/role/prompts/ROLE.md -->
你是……

（写清角色、职责、语气与边界即可，不需要工具或技能）
```

然后信任并加载：

```bash
markbot trust role
```

`prompts` 会作为系统提示的附加段，在每个会话、每轮模型请求里注入；它不替换默认
`system_prompt`，也不改变工具、长期记忆或学习层，仍受安全与权限规则约束。适合定义
“角色”，不是“技能”：操作流程放技能，项目规范放 `AGENTS.md`，长期事实放记忆。

修改 `ROLE.md` 后包 hash 会变化，需要重新执行 `markbot trust role`，否则该包会按未信任
跳过。新启动的进程会直接加载；正在运行的 serve / gateway 会监测 `packages/` 并重载。

### D. 学习层

`learned/` 的写入方：优化器（晋升/回滚）、记忆整理（Dream）、记忆工具（remember/forget）、
`markbot memory restore`。它们共用一把跨进程学习层写锁（`<home>/.learned.lock`）；优化器晋升时
若 `learned/` 在评估期间被写过，会放弃本次晋升而不是覆盖新记忆。快照按内容去重。结构：

```text
learned/
├── strategy/
│   ├── system_prompt.md
│   ├── guardrails.md
│   ├── memory.md
│   └── tool_notes/
├── skills/
├── sub_agents/
└── manifest.json
```

## 优化与回滚

```bash
markbot optimize --dry-run     # 只评分与门禁，不晋升
markbot optimize               # 通过门禁后晋升到 learned/
markbot rollback --list        # 查看快照
markbot rollback --to <hash>   # 回滚到指定快照
markbot rollback               # 回滚到最新快照
```

门禁条件（任一不满足即拒绝）：

1. 回归集至少 `min_eval_cases` 条（默认 10，`evals/cases/` 现有 31 条）；
2. 候选必须真的发生变化；
3. 只允许写 `learned/` 白名单路径；
4. 不得引入新的能力声明；
5. 回归集不得掉分，且通过的 check 数须至少领先基线 `margin_checks` 个（默认 2，
   `[optimizer] margin_checks` 可调，避免单 check 噪声误晋升）；检查用 `contains` /
   `not_contains` / `regex`，`[optimizer] llm_judge = true` 时 `llm_judge` 检查由当前模型按 rubric 判 PASS/FAIL；
6. 新增或修改技能（`skills/**`）的候选不自动晋升，保存到 `~/.markbot/optimizer/pending/`，
   确认后用 `markbot optimize --approve-skills`；
7. 评估期间 `learned/` 被其它写入方修改过则放弃晋升（ADR 0005）。

候选里不会写入会话原文（用户请求只用于生成候选，不进入系统提示或技能正文）。
未定制系统提示时，优化器不会写入 `learned/strategy/system_prompt.md`（默认提示由代码提供，真实模型自动走 `minimal`）；
候选没有实际改进时保持原文，不会追加合成约束。

候选被拒绝时保存在 `~/.markbot/optimizer/rejected/`，每轮审计写入 `~/.markbot/logs/optimizer.jsonl`。

## HTTP 入口

```bash
markbot serve --host 127.0.0.1 --port 8787
```

除 `GET /health` 外，所有接口（含所有 `POST` 与 `GET /metrics` 等）都必须带 `X-MarkBot-Token` 头，令牌在 `~/.markbot/gateway/auth.token`（0600，首次启动生成，
渠道与定时任务自动读取）。`confirm_hook` / `notify_hook` 只接受回环地址；`grants` 只接受程序名。
监听非回环地址需要显式加 `--allow-remote`（请放在反向代理/防火墙之后）。

```bash
curl -s -H "X-MarkBot-Token: $(cat ~/.markbot/gateway/auth.token)" \
  -d '{"prompt":"你好"}' http://127.0.0.1:8787/chat
```

| 接口 | 说明 |
|---|---|
| `GET /health` | 健康检查，返回工具数/技能数 |
| `POST /chat` | `{"prompt": "...", "session_id": "可选"}` → `{"text", "stopped_reason", "error", "session_id"}`；带同一 `session_id` 即延续上下文；服务重启后会从 `sessions/<id>/` 归档恢复 |

会话分两类：

- **渠道会话**（飞书等，显式传 `session_id`）：上下文落盘到 `sessions/<id>/`，进程重启后仍能接上之前的对话。
- **本地会话**（CLI 等，不传 `session_id`）：只在当前进程内保留多轮上下文，重启即结束。

同一 Kernel 可同时服务 CLI 与 HTTP 入口。

并发：不同会话的请求并发执行（上限 `[agent] max_concurrent_turns`），同一会话串行；
运行时重载、记忆整理、空闲归档以独占方式执行（等在途回合结束）。确认 UI 与 `/allow`
授权只对本回合生效，并发会话之间互不影响（ADR 0005）。`GET /health` 返回 `turns` 统计。

## 测试与质量门禁

```bash
pytest                       # 单元测试
ruff check src tests         # 代码检查（阻断）
bash scripts/lint_strict.sh  # 更严格的 ruff B/UP/SIM/RUF + pyright（棘轮：只许减少）
markbot selftest             # 依赖方向 + 运行时视图 + Agent Loop
markbot selftest --inject-failure office
markbot doctor --validate
markbot doctor --learned-paths
```

强制依赖方向：

```text
schema <- api <- kernel <- server / cron <- cli
extensions 只依赖 api（以及库层 memory）
memory 依赖 api + schema，不被 kernel 依赖
optimizer 只依赖 schema
cli 依赖 kernel + optimizer
```

删除 `capabilities/` 下所有内容后，`markbot selftest` 仍应通过。

## 安全说明

- 密钥通过 `ctx.secret(name)` 在工具边界使用，不进入模型上下文；归档前对密钥形状字符串做脱敏。
- 写文件、执行命令遵循确认策略；命令在受限环境变量与工作目录中执行，并带超时强杀。
- 第三方扩展与包必须通过能力清单与信任校验；加载或执行失败只影响自身。
- 命令执行是「进程隔离 + 路径约定 + 静态扫描」，不是完整沙箱；macOS 可开 `os_sandbox = "macos"`
  获得受保护目录的内核级隔离。不可信代码仍建议放进容器或低权限用户运行。
- 内部 HTTP（serve ↔ 渠道 ↔ 定时任务）用本机令牌鉴权，回调地址限制为回环地址（ADR 0004）。
