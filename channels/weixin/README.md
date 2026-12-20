# 微信个人号渠道

把个人微信的消息转发给 MarkBot，并把回复发回微信。协议对齐
`@tencent-weixin/openclaw-weixin` v2.4.6（与 markbot 的 weixin 渠道一致）：
iLink HTTP 长轮询，不需要公网地址，也不需要本地微信客户端。

```text
微信 ──iLink getupdates 长轮询──▶ channel.py ──POST /chat|/tasks──▶ markbot serve
                                      │
                                      └──sendmessage / CDN 上传──▶ 微信
```

## 1. 配置

统一放在 `~/.markbot/config.toml`：

```toml
[channels.weixin]
markbot_url = "http://127.0.0.1:8787"   # markbot serve 地址
allow_from = ["wxid_xxx"]               # 必填：留空拒绝所有（首次消息回复引导）；修改后自动生效
send_typing = true                      # 处理期间显示「对方正在输入」
# 下面都有默认值，一般不用写
# token = ""                            # 手动指定；默认用扫码登录保存的凭据
# base_url = "https://ilinkai.weixin.qq.com"
# cdn_base_url = "https://novac2c.cdn.weixin.qq.com/c2c"
# state_dir = "~/.markbot/channels/weixin"
# session_db = "~/.markbot/channels/weixin/weixin.db"
# media_dir = "~/.markbot/media/weixin"
# port = 8791                           # 授权确认/后台通知，只监听 127.0.0.1
# workers = 4                           # 同一用户串行，不同用户并行
# async_tasks = true                    # 用 /tasks 异步执行，超时转后台
# task_wait_s = 120                     # 工作线程最多等多久就放手
# poll_timeout = 35                     # 长轮询超时（服务端会下发建议值）
# max_message_len = 1800                # 单条消息上限

# 入站语音转写（可选，与飞书渠道共用）
[transcription]
enabled = true
provider = "groq"                       # groq | openai
```

密钥：`[secrets] WEIXIN_TOKEN = "..."` 或环境变量 `WEIXIN_TOKEN` 只在不想用扫码登录时使用。
扫码登录得到的 token 由渠道写入 `state_dir/account.json`（权限 0600）。

## 2. 登录与启动

```bash
python channels/weixin/channel.py --login     # 终端打印二维码，用微信扫码
python channels/weixin/channel.py --force     # 与 --login 一起：强制换号
python channels/weixin/channel.py --check     # 校验配置、登录状态与 MarkBot 连通性
python channels/weixin/channel.py             # 启动（没有凭据时会先扫码）
```

`pip install qrcode` 可在终端直接渲染二维码；没装时打印登录链接。

也可以交给 CLI 后台托管（`[channels.weixin]` 存在就会一起启动）：

```bash
markbot gateway start
markbot gateway status
markbot gateway stop
```

注意：后台托管的子进程没有交互终端。首次登录请先在前台执行 `--login`（或在日志里扫码）；
若微信要求输入数字验证码，后台进程无法输入，会提示改为手动登录。

## 3. 行为说明

- token 失效（`errcode=-14`）时渠道会退出并提示重新登录；另一个进程写入新凭据后会自动载入；
- `context_token` 约 90-160 秒失效：发送前超过 60 秒会先 `getconfig` 刷新，避免长回合后静默丢消息；
- 入站：文本、图片、语音、文件、视频；引用消息里的文字会以 `[引用: …]` 前缀带入提示词；
- 媒体下载到 `media_dir` 并解密（AES-128-ECB，需要 `cryptography` 或 `pycryptodome`；
  未安装时只能收发文本）；
- 语音优先使用微信自带的转写文字，否则下载后调用 `/audio/transcriptions`；
- 出站：回复按 1800 字分片；普通文本里的 `<`、`>` 换成全角（微信会吞掉其后内容）；
  回复里的 `![说明](本地绝对路径)` / `[文件名](本地绝对路径)` 会上传到微信 CDN 后发送；
- 命令：`/new`、`/session`、`/allow`、`/deny`、`/project`、`/retry`，以及 MarkBot 统一实现的
  `/stop`、`/status`、`/btw`、`/help`；授权确认回复 `1` 允许、`2` 拒绝、`3` 本轮不再确认；
- 启动时先恢复收件箱里未处理完的消息；主动通知（定时任务、后台任务、告警）先落发件箱再发送，
  失败按指数退避重试，最多 8 次。

## 4. 已知限制

- 微信 iLink 对每个 `context_token` 有未公开的发送配额（大约 5 分钟 7 条），所以不做流式/进度推送，
  也不发送「工具调用中」这类额外消息；
- 群聊（`@chatroom`）只能按群 id 回复，无法区分群内具体发送者，会话也按群共享；
- 不支持 Markdown 卡片、表情回应、话题回复；
- 单个文件过大会被微信 CDN 拒绝；语音转写对 `.silk` 格式的支持取决于转写服务；
- 扫码登录属于第三方协议，接口变化时可能需要同步升级。

## 代码结构

| 文件 | 职责 |
|---|---|
| `channel.py` | 入口：本地回调 HTTP 服务、长轮询主循环、`--check` / `--login` |
| `weixin_common.py` | 常量、日志、home、本机令牌、文本分片与媒体引用 |
| `weixin_settings.py` | 读取 `config.toml` + `secrets.toml` |
| `weixin_store.py` | SQLite：去重、会话映射、`/allow` 授权、收件箱/发件箱 |
| `weixin_client.py` | iLink API 客户端：登录、收发、媒体加解密、语音转写 |
| `weixin_gateway.py` | 消息处理、聊天内确认、命令、MarkBot 调用、主动通知 |

## 安全建议

- `account.json` 与 `secrets.toml` 都是凭据，注意文件权限，不要提交到仓库；
- `allow_from` 限制只有自己的微信 id 可用；留空拒绝所有，未授权用户首次发消息时回复一条引导；
- 出站媒体只允许 `media_dir`、`~/.markbot/workspace` 与已登记项目目录内的文件（扩展名白名单 + 大小上限，符号链接逃逸拒绝）；可用 `media_roots` 追加目录；
- 确认回调只监听 `127.0.0.1`，并要求 `X-MarkBot-Token`，不会把「允许执行」暴露给外网。
