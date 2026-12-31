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
  `SessionLog`、上下文分节预算 `sections`），不 import 任何其他层。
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
- `src/markbot/cli/`：解析参数与交互终端（chat / serve / gateway / eval / optimize /
  trust / doctor / config 等子命令；`config` 是 rich+questionary 配置向导，
  `chat` 使用 prompt_toolkit 输入与 rich 渲染，非 TTY 时退回纯文本）。
- `src/markbot/optimizer/`：离线优化器，读已完成会话产出提示词与技能候选；
  候选通过回归评测门禁才晋升到学习层，晋升有快照、可回滚（`markbot rollback`）。
- `src/markbot/memory/`：长期记忆库层（存储、检索、整理）。

删掉仓库顶层 `capabilities/` 后 `markbot selftest` 仍然通过——Kernel 不依赖
任何分发包。

## 仓库顶层目录

| 目录 | 内容 |
|---|---|
| `channels/feishu/`、`channels/weixin/`、`channels/esp32/` | 独立进程的渠道网关，只经本机 HTTP（带 `X-MarkBot-Token`）调用 `markbot serve`；例外是日志复用 `markbot.kernel.gateway_log`。收件箱/发件箱落库，重启不丢消息。每个渠道目录含 `channel.py` 入口与 `channel.toml` 清单（`label` / `note` / `requires`）；复制进仓库 `channels/` 或用户级 `<home>/channels/` 即可被发现、启动并注入渠道说明，无需改主程序。`channels/esp32` 额外在局域网提供设备 HTTP 接口，转写/合成在桥接层完成，MarkBot 只收发文本。 |
| `firmware/esp32/` | 独立 PlatformIO 工程（不属于 Python 包）：按键说话、WAV 上传、事件长轮询、TTS 播放、屏幕与确认按键；只持有桥接地址和每设备令牌。 |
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
  `gateway/`、`optimizer/`、`logs/`、`cache/`，以及 `VERSION` 版本戳、
  `commitments.db`、`notify.db`（通知门控去重/延迟队列）、`.serve.lock`。
  项目级覆盖在
  `<project>/.markbot/`（`settings.toml`、扩展、技能、信任表）。
- 会话归档以 `events.jsonl` 为唯一事实来源；`messages` 是其投影缓存，
  读归档一律经 `schema.session_log.SessionLog`（ADR 0007）。按需加载工具
  （`load_tools`）激活或本会话成功调用过的 deferred 工具名单写入 `meta.json` 的
  `SessionMeta.active_tools`，`Session.load()` 恢复会话时一并读回，重启后不会丢失
  已下发过的工具 schema。
- 密钥只放 `secrets.toml` 或 `env:NAME` 引用，只在工具边界经 `ctx.secret()`
  获取，不进模型上下文；归档与日志写入前统一 `redact_secrets`。

## 权限与信任（摘要）

- 四档 `profile`：`strict` / `standard`（默认）/ `trusted` / `unrestricted`。
  档位只决定「问不问」，能力清单（`fs.read:<glob>`、`exec:<program>` 等）、
  工作区与受保护目录边界始终生效。`unrestricted` 下 `PermissionPolicy`
  与工具内 `ctx.confirm` 都不再询问（长期记忆覆盖/删除、技能脚本、
  浏览器/桌面/MCP 动作等；无人值守定时任务同样适用），但硬性拒绝照旧。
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

### 运行时定位

`src/markbot/_resources.py::bundled_path` 统一资源定位：仓库布局优先，
其次包内 `markbot/_bundled/`。渠道脚本（`cli/gateway.py::_channel_script`）、
内置能力包（`kernel/registry.py::_package_sources`，随包分发默认信任、
用户/项目包仍走 hash trust）、evals（`cli/main.py::_evals_root`）都经它
回退；`server/http.py` 的运行时指纹同时监视实际使用的目录。

CI 的 `package` job 验证：构建 wheel/sdist、检查 `_bundled` 与 sdist
内的 `docs/` 内容、在空目录用新 venv 装 wheel 后 `markbot --help` 与
`markbot selftest` 通过、安装后 `_bundled` 资源齐全。

## 可靠性与工程地基

- 防跑飞护栏（ADR 0019）：连续权限拒绝达到上限（默认 3 次）时停止工具调用，并把被拒调用与原因
  交给模型生成面向用户的友好说明（不再下发工具 schema，只产出最终回复）；
  说明生成失败时退回确定性兜底文案，不把原始 `permission denied` 报错直接抛给用户。
  单回合工具调用总数上限由 `[agent].max_tool_calls` 配置（默认 200）：超限时先执行预算内的调用，
  其余补齐 guard 结果后收尾（保持 tool_call/result 1:1 配对），不再整批拒绝。`memory_forget`
  的可写面删除成功但仅剩只读 session 归档命中时返回正常结果并说明“无需重试”，不再计为失败；
  只有存在非归档残留（如 cron 任务正文、可写面删除失败）时才返回 `is_error`。
  `memory_forget(topic=...)` 是页面级删除（精确 slug 的 wiki 页 + 索引项 + 同名 skill），
  不扫其他页面/常驻记忆里的子串提及；`memory_forget(text=...)` 才走全副本内容清理。
- 验证闭环（ADR 0012）：验证失败不写 `verified_at`（只记失败记录）；
  shell 工具按命令段识别真实验证命令（pytest/ruff/npm test 等），
  `echo pytest`、`pytest || true` 不算；shell 改文件用命令前后
  `git status` 差分补记 `file_changes`，防绕过 enforce；检测不到
  测试配置的项目 enforce 降为 remind 一次，不双催。
- 技能安装链：ClawHub 只下载到 workspace 暂存目录，审查后经
  `markbot skills import --source clawhub --slug … --version …` 进
  learned 并记录 provenance（slug/版本/内容 hash，代码计算）。
  workspace 绝不注册为技能根（registry 拒绝）。`markbot trust <name>
  --diff` 展示与已批准版本的文件级变更清单（批准时逐文件记哈希）。
- 通知门控（`cron/notify.py` + `channels/_shared.py` 同口径）：
  回复 `NO_REPLY`/空标记不投递；内容指纹窗口去重；`[notify]`
  免打扰时段内 normal/low 延迟投递（延迟队列由 cron tick 刷出，
  渠道侧复用 outbox `next_at`），`urgent` 穿透。cron 结果、失败
  告警、异步任务主动推送、commitments 提醒统一过门控。
- 通知/异步任务可靠性（2026-12-23）：`NotifyGate` SQLite 连接配置
  `busy_timeout` 与 WAL，`admit` 用 `BEGIN IMMEDIATE` 短事务原子占位；
  配置布尔严格解析（`"false"/"0"/"no"` 为假）；门控不可用时 fail-closed
  拒绝直投；延迟队列单条失败按指数退避，达到上限进入死信。`TaskManager`
  幂等指纹覆盖会话/项目/授权/渠道/回复目标并随记录持久化（保留期重启后
  仍可识别）；轮询/游标越过 done 不隐式 ack，仅 `POST /tasks/<id>/ack`
  或推送成功置 `delivered`；补投窗口可配置、每任务单 Timer 去重，失败走
  异步退避重试。
- 配置热重载与请求入口（2026-12-23）：运行时监视 `<home>/config.toml` 与
  `secrets.toml`；`Kernel.reload_from_disk()` 先完整构建新配置/provider/
  运行时再提交，非法配置保持旧运行时；测试/评测注入 provider 或服务装配期
  固定的配置项（cron/notify/logging/ui/并发上限/记忆空闲循环）变化时在
  `/health` 与运行日志标记 `restart_required`。`POST /confirm` 严格解析
  `approved`（布尔、0/1、`"true"/"false"`）；空/超长 prompt 在请求入口拒绝。
- 调度/整理/备份/扩展加固（2026-12-23 复核）：cron 满载/空闲按秒级退避且
  并发满日志只打一次，超时显式取消并释放槽位/claim（旧执行收尾前同 job 不重入），
  重试计数随 job 持久化，misfire skip 写 history/last_run，启停重算 `at` 时间，
  停机取消剩余任务并记录超时。consolidator 逐候选隔离失败、候选带来源会话过滤、
  prompt 扣除附加块并预留输出、毒丸/诊断写失败不崩整轮。backup 用 SQLite 在线
  backup API 含 WAL 快照、单次读取同一 bytes 写 tar 与 manifest、VERSION 原子写；
  `secrets migrate` 两阶段失败回滚。shell 验证分段尊重引号/转义并覆盖单个 `&`、
  `|&`，git 跟踪快照走 `ctx.env.exec_argv/exec`；agents 只在绑定阶段按签名决定是否
  传 `role`、semaphore 引用计数清理、researcher 加 `web_search`；MCP 关停取消
  pending tasks 并在超时记日志、配置数值非法回落默认；web `_get` 去重目标校验；
  systemd unit 字段引号化且缺 `systemctl` 时 `--dry-run` 仍成功；`config` 支持
  `--flag=value` 并把 `--home` 传给重启；Windows 停机先优雅关闭再兜底 `/F`；
  kernel 未知工具默认串行、摘要按段安全截断且失败记日志、redact delete 后重建内存投影。
- Dream/记忆整理优化（2026-12-29，2026-12-30 修正容量与可见性）：摘录只取
  `SessionLog.trajectory()`（旧归档无 trajectory 时才回退 compacted），裁剪工具回显与
  工具参数并按行去重；游标 v2 在 `memory/cursor.json` 按分片内容摘要记录 `done_units`，
  只有失败/未处理分片重试；失败计数按分片维护（不再用全局 streak），达上限只毒丸该分片；
  重复/无效候选（含「单条超出容量上限」）按 skipped 结算并推进游标，容量拒绝（常驻/页面/
  索引满）计入写入失败、不推进对应分片，下轮提示词带当前容量占用警告，模型可用
  `replaces` 数组一次合并多条旧条目（`MemoryStore` 原子替换并归档被替换条目）重试自愈，
  重试达上限才落 staging 毒丸并推进。整理提示词的常驻/技能/wiki/待复核附加块复用
  `schema.sections` 的 `Section`/`compose_sections`，按预算公平分配、按完整条目裁剪，
  任何省略都带「另有 N 条未展示」标记，不允许区块或旧条目静默消失；单轮有调用次数/
  时长预算（`consolidator_max_calls_per_run` 默认 24、`consolidator_max_run_seconds`
  默认 300），到期保留已完成分片；技能提案每轮最多 3 条且 pending 按技能 slug 单文件去重。
  常驻记忆占用达到 80% 时整理器先做整篇压缩轮（`MemoryStore.compact_resident` 复用原
  快照/写锁/归档/写后校验，不改元数据未变的旧条目，`permanent` 条目要求逐字保留），
  提示词目标压到 75% 以内，落盘只要求严格短于当前占用（不超过硬上限）即可接受，避免
  因略超目标而整轮卡死；压缩输出不合格或未变短时最多重写两次（共 3 次调用），仍失败
  则显式中止本轮且不推进游标/不计候选失败次数。本轮写入若仍有常驻容量拒绝，会暂不结算
  该候选，立即压缩后在同轮重试；重试仍失败才按原容量失败语义保留分片待下轮。
- Commitments（`cron/commitments.py`）：承诺/待办 SQLite 表
  （标题/到期/状态/来源/优先级），`commitments` 工具
  add/list/complete/cancel（声明 `ui` 能力）；到期检查复用 cron
  调度 tick，提醒走通知门控，不另起调度器。
- 工程地基：`/metrics` 需本机令牌（只有 `/health` 免鉴权且只回
  status）；数据目录 `VERSION` 戳（markbot/schema 版本）；
  `markbot backup|restore`（manifest 逐文件 sha256 校验，默认不含
  密钥，serve 运行中拒绝恢复）；同 home 双 serve 锁文件
  （`.serve.lock`，第二实例明确报错）；日志带 `turn_id` +
  `session_id` 关联字段（`cron/logctx.py`，contextvars 传播）。

## 门禁与 CI

提交前全绿：

```bash
.venv/bin/ruff check src tests
.venv/bin/python -m pytest -q
```

`.github/workflows/ci.yml`：`test`（Linux/Windows × Python 3.12，ruff +
shell 冒烟 + 全量测试 + selftest）、`test-compat`（Python 3.13 与 macOS）、
`package`（构建 + 空目录安装验证）、`extras`（每个可选依赖与 `all` 组合
逐个安装冒烟）、`lint-strict`（ruff B/UP/SIM/RUF/BLE001 + pyright
棘轮，计数超过 `scripts/.lint_baseline` 即阻断；工具缺失时脚本 fail）。
夜间评测见 `.github/workflows/eval.yml`（需显式启用变量与密钥）。
