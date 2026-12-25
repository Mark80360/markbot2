# 飞书渠道样例

把飞书机器人的消息转发给 MarkBot，并把回复发回飞书。

这是一个**外置网关**：独立进程，只通过 HTTP 调用 `markbot serve`，不依赖 `markbot` 包，也不需要修改 Kernel。

```text
飞书事件回调 ──POST──▶ channel.py ──POST /chat──▶ markbot serve
                          │
                          └──飞书发送消息 API──▶ 用户
```

## 1. 配置放在哪里

统一放在 `~/.markbot/config.toml`（与模型、权限、日志配置同一个文件）：

```toml
[channels.feishu]
mode = "longconn"                        # longconn（推荐，无需公网）| webhook
app_id = "cli_xxxxxxxx"
verification_token = "xxxxxxxx"          # 仅 webhook 模式需要，可留空
port = 8790                              # 仅 webhook 模式使用
host = "127.0.0.1"                       # 默认回环；webhook 经反向代理转发
path = "/feishu/event"
markbot_url = "http://127.0.0.1:8787"    # markbot serve 地址
markbot_timeout_s = 300
group_policy = "mention"                 # mention（群聊必须 @）| open（群聊全部响应）
streaming = true                         # 用 CardKit 流式卡片展示模型输出
async_tasks = true                       # 用 /tasks 异步执行（服务端不支持时回退 /chat）
task_wait_s = 120                        # 工作线程内联等待多久；到点交给 tail 继续流式输出
# session_db = "~/.markbot/channels/feishu/feishu.db"
# media_dir = "~/.markbot/media/feishu"

# 入站语音转写（可选）：默认追随 Groq/OpenAI 的 OpenAI 兼容接口
[transcription]
enabled = true
provider = "groq"                        # groq | openai
# model = "whisper-large-v3"             # 留空按 provider 选默认
# api_base = "https://api.groq.com/openai/v1"
# language = "zh"
# max_upload_mb = 25

[secrets]
FEISHU_APP_SECRET = "xxxxxxxx"
TRANSCRIPTION_API_KEY = "xxxxxxxx"       # 也可用环境变量 GROQ_API_KEY / OPENAI_API_KEY
```

说明：

- `app_id`、回调地址等**非敏感配置**在 `[channels.feishu]`
- `app_secret` 放在 `[secrets]`，不会进入模型上下文
- 渠道配置只读用户级 `~/.markbot/config.toml`；`MARKBOT_HOME` 可覆盖目录
- 会话映射与消息去重默认落在 `~/.markbot/channels/feishu/feishu.db`

## 2. 飞书后台配置

1. 在[飞书开放平台](https://open.feishu.cn/)创建企业自建应用
2. 开启「机器人」能力
3. 权限：至少 `im:message`（接收消息）、`im:message:send_as_bot`（发送消息）、
   `im:resource`（下载入站图片/文件、上传出站媒体）、`cardkit:card:write`（流式卡片）
4. 事件订阅：
   - `mode = "longconn"`：订阅方式选「**使用长连接接收事件**」，无需请求地址
   - `mode = "webhook"`：订阅方式选「将事件发送至开发者服务器」，请求地址填 `https://你的域名/feishu/event`
   - 两种模式都要订阅 `im.message.receive_v1`
5. 复制 App ID / App Secret（/ Verification Token）填入上面的配置
6. 发布应用版本，并把机器人拉进群

本地开发没有公网地址时用 `longconn`；坚持 webhook 则可用 ngrok、frp 等把 `8790` 暴露为 HTTPS 地址。

webhook 模式的两点限制：

- 事件来源只靠请求体里的 `verification_token` 校验，**没有**实现飞书的 `encrypt_key`
  加密与 `X-Lark-Signature` 签名校验（收到加密事件会直接返回 400）。需要签名校验时用 `longconn`。
- `host = "127.0.0.1"                       # 默认回环；webhook 经反向代理转发` 会让端口对局域网可见，但 `/confirm-request` 与 `/notify`
  只接受来自回环地址且带 `X-MarkBot-Token` 的请求，其余一律 401。

## 3. 启动

长连接模式需要安装飞书 SDK：

```bash
pip install lark-oapi          # 或 pip install -e ".[channels]"
```

先启动 MarkBot：

```bash
markbot serve --port 8787
```

再启动渠道：

```bash
python channels/feishu/channel.py
python channels/feishu/channel.py --check   # 只校验配置与 MarkBot 连通性
```

也可以交给 CLI 后台托管（同时启动 `markbot serve` 与渠道）：

```bash
markbot gateway start      # 启动
markbot gateway status     # 查看 pid / 健康检查
markbot gateway restart    # 重启
markbot gateway stop       # 停止
```

托管进程的日志追加写入 `~/.markbot/gateway/YYYY-MM-DD.log`。

## 4. 行为说明

- 每个飞书群对应一个 MarkBot 会话，私聊按 chat 独立；重启后通过 SQLite 恢复映射
- 群聊默认只处理 @ 机器人的消息，可把 `group_policy` 改为 `open`
- 支持 `/new`（开始新会话）与 `/session`（查看当前会话 id）
- 支持 `/stop`（停止任务）、`/status`（查看进度）、`/btw <补充要求>`（任务执行中插话，不新起一轮），
  命令语义由 MarkBot 的 `POST /commands` 统一提供
- 支持 `/allow`、`/deny`、`/project`、`/retry` 等渠道侧命令
- 按 `header.event_id` 去重，飞书重试不会重复触发
- 支持文本、富文本（post）、卡片（interactive）与分享卡片；入站图片/文件/音视频下载后把路径写进提示词
- 入站语音会调用 `/audio/transcriptions` 转写，转写结果随提示词一起交给 agent（需配置 `[transcription]`）
- 回复按 3500 字分片发送；Markdown 较复杂时改发卡片，卡片失败回退纯文本
- 模型输出默认通过 CardKit 流式卡片渐进展示；失败自动回退普通消息
- 出站媒体：`/chat` 结果里的 `media` 列表，以及回复 Markdown 中指向本地已存在文件的图片/链接，
  会按扩展名以图片、语音、视频或文件消息发送；语音（`.opus`/`.ogg`/`.oga`）按 opus 上传，
  视频仅 `.mp4` 按 media 发送，其余视频按文件发送；语音/视频首选类型发送失败时自动降级为
  文件消息，仍失败会在回复里明确提示附件未送达（不暴露本地路径）
- 模型处理放后台单工作线程，webhook 立即返回 200，避免飞书 3 秒超时重试

## 5. 已知限制

- 流式展示只覆盖模型第一轮文本；工具调用后的最终答复会替换卡片内容
- 出站媒体只允许 `media_dir`、`~/.markbot/workspace` 与已登记项目目录内的文件（扩展名白名单 + 大小上限，符号链接逃逸拒绝）；可用 `media_roots` 追加目录
- webhook 模式未实现事件加密（AES）；若后台开启了 Encrypt Key，请关闭或改用 `longconn`（加密由飞书 SDK 处理）
- 单工作线程串行处理：MarkBot 的 `/chat` 本身是串行的，多群高并发时建议先限制入口速率
- 渠道自身日志输出到 stdout；MarkBot 侧日志仍在 `~/.markbot/logs/`

## 6. 安全建议

- `config.toml` 含密钥，注意文件权限，不要提交到仓库
- 生产环境建议只监听内网/回环，由反向代理负责 HTTPS 与限流
- 不用的权限不要勾选；`app_secret` 定期轮换

## 代码结构

入口仍是 `channel.py`（`markbot gateway start` 会启动它）；其余为同级模块，部署时整个目录一起拷贝：

| 文件 | 职责 |
|---|---|
| `channel.py` | 入口：回调 HTTP 服务、长连接、`--check`、`main` |
| `feishu_common.py` | 常量、日志、MarkBot home、本机令牌 |
| `feishu_settings.py` | 读取 `config.toml` + `secrets.toml` |
| `feishu_store.py` | SQLite：消息去重、会话映射、`/allow` 授权 |
| `feishu_client.py` | 飞书开放平台 API 客户端 |
| `feishu_parse.py` | 入站消息解析（纯函数） |
| `feishu_render.py` | 出站 Markdown / 卡片渲染（纯函数） |
| `feishu_gateway.py` | 消息处理、聊天内确认、调用 MarkBot |

## 并发

`[channels.feishu] workers = 4`（默认，上限 16）：消息按 `chat_id` 分到多个处理线程，不同聊天并行，
同一聊天严格按顺序处理。服务端的总并发仍由 `[agent] max_concurrent_turns` 控制。
