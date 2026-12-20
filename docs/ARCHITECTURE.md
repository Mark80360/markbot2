# MarkBot2 架构

本文是结构总览；协作约束（依赖方向、回合不变量、并发与门禁）以仓库根目录
`AGENTS.md` 为准，用户向说明见 `README.md`，历史决策编号见
[`decisions/README.md`](decisions/README.md)。

## 分层与依赖方向

```text
schema  <-  api  <-  kernel  <-  server / cron  <-  cli
                \           (memory 库层：extensions / server / cli 可用，kernel 不可用)
                 <-  extensions (+ memory)
optimizer -> schema          channels -> HTTP（+ kernel.gateway_log / local_auth）
```

- `src/markbot/schema/`：纯数据模型与纯规则（白名单、哈希、学习层写锁、会话日志
  `SessionLog`），不 import 任何其他层。
- `src/markbot/api/`：冻结契约（工具、执行环境、媒体等），只能依赖 `schema`；
  新增字段要兼容旧值。
- `src/markbot/kernel/`：极薄 Kernel——模型调用、工具执行、会话持久化、权限策略
  （`PermissionPolicy.check`）、运行时视图合成（`registry`）、配置与信任表。
  不依赖 `memory`：常驻记忆由 memory 扩展经
  `api.append_entry("context_providers", factory)` 注入。
- `src/markbot/extensions/`：内置扩展（fs、shell、git、search、web、browser、
  desktop、mcp、memory、skills、agents、plan、process、report、sysops、
  vision、dev 等），只依赖 `api` 与库层
  `memory`；子进程一律走 `ctx.env`。
- `src/markbot/server/`：HTTP 入口与后台线程（应用服务层），不依赖 `cli`；
  负责装配并启动 cron 调度器（只允许 `server -> cron`，`tests/test_dependencies.py`
  守这条边）。
- `src/markbot/cron/`：定时任务定义、调度与执行；不得反向 import `server`。
- `src/markbot/cli/`：只解析参数（chat / serve / gateway / eval / optimize /
  trust / doctor 等子命令）。
- `src/markbot/optimizer/`：离线优化器，读已完成会话产出提示词与技能候选；
  候选通过回归评测门禁才晋升到学习层，晋升有快照、可回滚（`markbot rollback`）。
- `src/markbot/memory/`：长期记忆库层（存储、检索、整理）。

删掉仓库顶层 `capabilities/` 后 `markbot selftest` 仍然通过——Kernel 不依赖
任何分发包。

## 仓库顶层目录

| 目录 | 内容 |
|---|---|
| `channels/feishu/`、`channels/weixin/` | 独立进程的渠道网关，只经本机 HTTP（带 `X-MarkBot-Token`）调用 `markbot serve`；例外是日志复用 `markbot.kernel.gateway_log`。收件箱/发件箱落库，重启不丢消息。 |
| `capabilities/` | 随仓库分发的能力包（clawhub、cron、github、office、skill-creator、tmux、weather），每个含 `markbot.toml` manifest；加载受能力上限与信任表约束。 |
| `evals/` | 评测集：`cases/`（优化器回归集）、`coding/`、`browser/`、`fixtures/`、`baselines.json`（各套件最低通过率）。 |
| `scripts/` | `lint_strict.sh`（严格 lint 棘轮）、`bootstrap_git.sh`（git 初始化与提交前门禁）。 |
| `tests/` | pytest 全量测试；`test_dependencies.py` 守依赖方向，`test_loop_guard.py` 守回合不变量。 |
| `docs/` | 本文档、决策索引、试运行手册。 |

## 运行时形态

- 终端：`markbot "<prompt>"` 一次性执行，`markbot chat` 多轮会话。
- 常驻：`markbot gateway start|run` 托管 `markbot serve`（默认
  `http://127.0.0.1:8787`）与已配置的飞书/微信渠道子进程；`run` 为前台守护
  模式（systemd / Windows 计划任务，子进程指数退避拉起）。`markbot service`
  管理开机自启。
- 定时任务调度器随 `serve`/`gateway` 启动；无人值守时需要确认的操作一律拒绝，
  创建任务时会预先提示这类风险。
- 状态都在 `~/.markbot/`（可用 `MARKBOT_HOME` 覆盖）：`config.toml`、
  `secrets.toml`（0600）、`trust.json`、`workspace/`、`media/`、`channels/`、
  `packages/`、`learned/`、`snapshots/`、`sessions/`、`cron/`、`memory/`、
  `gateway/`、`optimizer/`、`logs/`、`cache/`。项目级覆盖在
  `<project>/.markbot/`（`settings.toml`、扩展、技能、信任表）。
- 会话归档以 `events.jsonl` 为唯一事实来源；`messages` 是其投影缓存，
  读归档一律经 `schema.session_log.SessionLog`（ADR 0007）。
- 密钥只放 `secrets.toml` 或 `env:NAME` 引用，只在工具边界经 `ctx.secret()`
  获取，不进模型上下文；归档与日志写入前统一 `redact_secrets`。

## 权限与信任（摘要）

- 四档 `profile`：`strict` / `standard`（默认）/ `trusted` / `unrestricted`。
  档位只决定「问不问」，能力清单（`fs.read:<glob>`、`exec:<program>` 等）、
  工作区与受保护目录边界始终生效。
- 分发包首次加载默认拒绝，`markbot trust <name>` 按内容哈希批准；
  内容变化后重新变为未信任。`[packages] trust_repo_from_git` 默认关闭，
  打开后仓库内置包在已提交且无未提交改动时才自动信任（开发模式）。
- 渠道 `allow_from` 为空表示拒绝所有发送者，必须显式填写允许的发送者 id。

## 打包

构建后端是 hatchling（`pyproject.toml` 的 `[build-system]`）：运行时资源在
仓库顶层目录，不在 `src/` 下，需要 `force-include` 映射进 wheel；
setuptools 没有 force-include，`package-data` 写 `../../channels/**/*`
会被静默丢弃（已实测）。

- wheel：`src/markbot` 包 + `channels/`、`capabilities/`、`evals/` 映射为
  `markbot/_bundled/channels|capabilities|evals`。不映射到 site-packages
  顶层：`channels` 等名字太通用会与其它包冲突，且现有相对路径逻辑在
  site-packages 布局下也对不上（见下）。
- sdist：同样的顶层目录原样进包（`docs/`、`scripts/`、`tests/`、`AGENTS.md`
  一并），保证从 sdist 构建 wheel 时 force-include 的源目录存在。
  hatchling 不读 `MANIFEST.in`，不要新增该文件指望它生效。
- editable 安装（`pip install -e .`）时 `_bundled/` 是 site-packages 里的
  一份拷贝，不随源码更新；开发时应优先命中仓库顶层目录。

### 运行时定位（整合待办）

资源已进 wheel/sdist，但代码目前仍按仓库布局定位，装到 site-packages 后
找不到。整合时需给下列位置加「仓库顶层 / cwd 优先，其次
`Path(markbot.__file__).parent / "_bundled"`」的回退（或等价的
`importlib.resources` 定位）：

- `cli/gateway.py::_channel_script`：现用 `Path(__file__).parents[3]`
  （仓库根）与 `cwd` 找 `channels/<name>/channel.py`；安装后
  `parents[3]` 指向 `lib/pythonX.Y`，应回退
  `_bundled/channels/<name>/channel.py`。
- `kernel/registry.py::_package_sources` 与 `cli/main.py::cmd_trust`：
  现用 `project_root / "capabilities"`；应回退 `_bundled/capabilities`
  （注意信任语义：打包内的包与仓库包一样要过信任表，不要因为是
  「随包分发」就默认信任，除非另有决策）。
- `cli/main.py` 的 `_make_run_case` / `cmd_optimize` / `_gate_suites` 与
  `cli/eval_cmd.py`：现用 `project_root / "evals"`、`cwd / "evals"`；
  应回退 `_bundled/evals`（含 `baselines.json` 的默认路径）。
- `server/http.py` 的运行时指纹根目录含 `project_root / "capabilities"`，
  若 registry 改为回退 `_bundled`，这里要同步监视实际使用的目录。

CI 的 `package` job 已验证：构建 wheel/sdist、检查 `_bundled` 内容、
在空目录用新 venv 装 wheel 后 `markbot --help` 与 `markbot selftest` 通过。
运行时回退落地后，应在该 job 里再加渠道脚本/能力包/evals 的定位断言。

## 门禁与 CI

提交前全绿：

```bash
.venv/bin/ruff check src tests
.venv/bin/python -m pytest -q
```

`.github/workflows/ci.yml`：`test`（Linux/Windows × Python 3.12，ruff +
shell 冒烟 + 全量测试 + selftest）、`test-compat`（Python 3.13 与 macOS）、
`package`（构建 + 空目录安装验证）、`extras`（每个可选依赖与 `all` 组合
逐个安装冒烟）、`lint-strict`（棘轮报告，不阻断；工具缺失时脚本 fail）。
夜间评测见 `.github/workflows/eval.yml`（需显式启用变量与密钥）。
