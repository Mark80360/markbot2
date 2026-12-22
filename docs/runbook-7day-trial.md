# 7 天试运行手册

把 MarkBot 常驻跑一周的最小检查清单：每天花几分钟确认它还活着、没有越界、
成本可控；第 7 天做一次复盘再决定是否长期托管。命令均来自 `README.md`
命令一览，细节以 README 为准。

## 第 0 天：上线前

```bash
markbot init                 # 生成 ~/.markbot（默认 standard 档位，写/执行需确认）
markbot secrets status       # 密钥应在 secrets.toml（0600），config.toml 无明文密钥
markbot doctor               # provider、工具数、技能数、包状态；留意被跳过的未信任包
markbot selftest             # 依赖方向、运行时视图、Agent Loop 自检
markbot packages             # 分发包与信任状态；只 trust 你确认过的包
markbot backup               # 试运行前先备份 home（默认不含密钥）
```

- 渠道（飞书/微信）：`allow_from` 必须显式填写允许的发送者 id，
  **留空表示拒绝所有发送者**，不是不限制。微信先
  `python channels/weixin/channel.py --login` 扫码，再 `--check`。
- `[packages] trust_repo_from_git` 默认关闭；试运行期间保持关闭，
  需要的能力包逐个 `markbot trust <name>`。
- 建议先设每日 token 上限：`[agent] daily_token_budget`（0 为不限），
  超限后拒绝新回合直到次日。
- 定时任务：创建时留意无人值守权限提示（命令不在 `allow_exec`、写文件需
  确认、密钥未登记都会在运行中被拒）；聊天内使用 cron 需先 `markbot trust cron`。
- 通知门控：`[notify] quiet_start/quiet_end` 设免打扰时段（如
  `"23:00"`/`"07:00"`），普通主动消息延迟到时段结束，`urgent` 穿透；
  模型回复 `NO_REPLY` 表示无需打扰、不会投递。包内容变更时用
  `markbot trust <name> --diff` 看文件级变更再决定是否重新批准。

启动常驻（二选一）：

```bash
markbot gateway start        # 后台托管 serve + 已配置渠道
markbot gateway status
# 或前台守护（systemd / 计划任务托管）：markbot gateway run
# 开机自启：markbot service install（先 --dry-run 看将写入什么）
```

## 第 1–6 天：每日检查（约 5 分钟）

```bash
markbot gateway status       # serve 与渠道进程都在
markbot stats --days 1       # 回合、失败、工具失败率、token、定时任务
markbot cron history         # 定时任务是否按时跑、有没有被权限拒绝
```

- 看日志：`~/.markbot/gateway/YYYY-MM-DD.log`（gateway 与渠道输出），
  `~/.markbot/logs/runtime/` 当天文件（生命周期、权限拒绝、压缩、错误）。
  需要用量分析时看 `~/.markbot/logs/events/` 的结构化事件（不含对话正文）。
- 渠道抽查：从飞书/微信各发一条消息，确认回复正常、确认流程（回复
  `1`/`2`/`3`）可用；不在 `allow_from` 的账号应被忽略。
- 权限抽查：让它执行一条未放行命令，应先询问再执行；受保护目录
  （`~/.markbot` 本体）读写应被拒绝。
- 异常处理：渠道或 serve 挂了先看 gateway 日志尾巴，再
  `markbot gateway restart`；配置改错导致拒绝启动时，错误信息会指出
  是明文密钥、渠道配置还是端口占用，不要用
  `--allow-plaintext-secrets` 长期绕过，先 `markbot secrets migrate`。

## 第 7 天：复盘

```bash
markbot stats --days 7
markbot doctor --validate    # manifest/能力校验、学习层越界检查
markbot memory status        # 长期记忆规模与状态
markbot optimize --dry-run   # 学习层候选与回归分（dry-run 不晋升）
```

复盘问题：

1. 失败回合主要是什么原因（模型、权限拒绝、工具错误、渠道）？看
   `stats` 与 `logs/events/`，不要凭印象。
2. 确认询问的频率是否可接受？太频繁时优先把常用命令加进 `allow_exec` /
   `allow_commands`，而不是直接升到 `unrestricted`；确要升档，
   `markbot init --force --profile trusted|unrestricted` 并记录理由。
3. token 用量与每日上限是否匹配？调整 `daily_token_budget` 或
   `[agent.roles.fast]` 的便宜模型分工。
4. 学习层有没有晋升？`markbot rollback --list` 看快照；晋升结果不理想
   时 `markbot rollback --to HASH` 回滚，不要手改 `learned/`。
5. 决定去留：长期托管则确认 `markbot service status` 与开机自启正常；
   停用则 `markbot gateway stop`，必要时 `markbot service uninstall`。
6. 备份与恢复演练：`markbot backup --out /path/backup.tar.gz` 后，
   在临时目录 `markbot restore /path/backup.tar.gz --home /tmp/mb-home`
   验证能恢复（manifest 校验失败会整包拒绝）；确认 `VERSION` 戳存在。
   同一 home 不要跑两个 serve，第二个实例会被 `.serve.lock` 明确拒绝。

## 红线

- 不要把 `secrets.toml`、`auth.token` 提交或同步到任何仓库/网盘。
- 不要为了「方便」把 `allow_from` 清空或打开 `trust_repo_from_git`
  后忘记关；这两项的默认都是拒绝侧。
- 试运行期间改提示词/工具描述/回合逻辑后，跑一次
  `markbot eval --suite coding --record --fail-on-regression` 再继续观察。
