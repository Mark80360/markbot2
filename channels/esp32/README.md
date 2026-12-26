# ESP32 语音终端渠道（局域网桥接）

ESP32 不能直接安全地作为 MarkBot 的“外部客户端”：MarkBot 的确认/主动回调只允许
本机地址、只有一把管理令牌、服务本身没有 TLS。本渠道是主机上的桥接进程：

```text
ESP32（语音/屏幕/按键）
   │  局域网 HTTP（设备级令牌，WAV 上传/下载）
   ▼
channels/esp32/channel.py
   ├─ 固定流水线：ASR → MarkBot /tasks → 事件 → TTS
   ├─ SQLite：轮次、设备会话映射、有序事件流（断线续读）
   └─ 本机回调 /notify、/confirm-request（本机地址 + X-MarkBot-Token）
           │  本机 HTTP（X-MarkBot-Token）
           ▼
   markbot serve（127.0.0.1:8787）
```

音频不会进入 MarkBot：桥接先做语音转写，只把文本提交给 `/tasks`；MarkBot 返回文本后，
桥接再按句切分做 TTS，同时把文字和音频地址发回设备。**是否处理声音、如何切句、怎么朗读
都由程序固定决定，不经过模型判断。** MarkBot Kernel/HTTP 接口无需改动。

## 配置

在 `~/.markbot/config.toml` 中加入：

```toml
[channels.esp32]
host = "0.0.0.0"              # 设备需要局域网访问；建议配合防火墙限制来源
port = 8792
markbot_url = "http://127.0.0.1:8787"
allow_from = ["kitchen"]      # 允许的设备 ID；必须与 devices 的键对应，留空拒绝启动

[channels.esp32.devices]
kitchen = "env:ESP32_KITCHEN_TOKEN"   # 可用 env:NAME 或 secret:NAME（见下）

# 入站语音转写，与飞书/微信渠道共用（OpenAI 兼容 /audio/transcriptions）
[transcription]
enabled = true
provider = "groq"             # groq | openai（也可自建兼容服务）
# api_base = "https://api.groq.com/openai/v1"
# model = "whisper-large-v3"
# language = "zh"

# 出站 TTS（OpenAI 兼容 /audio/speech），固定要求返回 wav
[tts]
provider = "openai"
model = "tts-1"
voice = "alloy"
format = "wav"                # 只支持 wav（ESP32 直接播放）
# api_base = "https://api.openai.com/v1"
# api_key = "env:TTS_API_KEY"
# max_chars = 180             # 每句最长字符，控制单段音频大小
```

密钥只放在 `<home>/secrets.toml`（0600）或环境变量引用里：

- 转写：`[transcription].api_key` 可用 `env:NAME` / `secret:NAME`；也认
  `[secrets].TRANSCRIPTION_API_KEY`、环境变量 `TRANSCRIPTION_API_KEY` 或对应供应商的 key。
- TTS：`[tts].api_key` 可用 `env:NAME` / `secret:NAME`；也认 `[secrets].TTS_API_KEY`、
  环境变量 `TTS_API_KEY` / `OPENAI_API_KEY`。
- 设备令牌：`[channels.esp32.devices]` 的值可用 `env:NAME` 或 `secret:NAME`
  （`secret:NAME` 指向 `[secrets].NAME`），每个令牌至少 16 个字符。
- 想让设备只显示文字而不朗读，可显式写 `[tts].enabled = false`。

## 启动

```bash
python channels/esp32/channel.py --check   # 校验配置、MarkBot 连通性（不启动服务）
python channels/esp32/channel.py           # 前台常驻
markbot gateway start                      # 有 [channels.esp32] 时自动托管
```

`--check` 只检查 MarkBot `/health`，不会调用外部 ASR/TTS。日志写入
`~/.markbot/gateway/YYYY-MM-DD.log`（与其它渠道共用）。

## 设备侧协议

所有设备请求需带 `X-Device-Id` + `X-Device-Token`；音频格式为 WAV。
`GET /health` 免鉴权且只返回状态。

| 接口 | 说明 |
|---|---|
| `GET /v1/hello` | `{head, active_turn}`；首次启动用于取事件游标 |
| `POST /v1/utterances` | 请求体为 audio/wav；`X-Utterance-Id` 可选（重试幂等）；返回 `202 {turn_id, state}` |
| `GET /v1/events?after=N&wait=25` | 长轮询设备事件；`events[].seq` 作为下一次 `after`，单次最多 30 秒 |
| `POST /v1/turns/<id>/cancel` | 取消轮次并停止后续 TTS |
| `POST /v1/confirm` | `{"confirm_id": "...", "approved": true}` 回应授权确认 |
| `GET /v1/turns/<id>/audio/<name>.wav` | 下载 TTS 音频 |

事件类型：

| type | 字段 | 说明 |
|---|---|---|
| `turn.status` | `turn_id`, `state` | `transcribing` / `thinking` / `speaking` |
| `turn.transcript` | `turn_id`, `text` | ASR 结果 |
| `turn.delta` | `turn_id`, `text` | 模型输出增量，屏幕用 |
| `turn.progress` | `turn_id`, `text` | 工具/步骤进度，只上屏 |
| `turn.audio` | `turn_id`, `index`, `text`, `format`, `url` | 一句 TTS 音频，`url` 是相对路径 |
| `turn.done` | `turn_id`, `state`, `text`, `error` | 终态：`done` / `error` / `cancelled` |
| `confirm` | `confirm_id`, `turn_id`, `title`, `message` | 工具执行前的确认请求 |
| `notification` | `text`, `priority` | cron/异步任务等主动通知（`low/normal/urgent`） |

内部回调（只接受本机地址来源 + `X-MarkBot-Token`）：MarkBot 调用 `POST /notify` 投递主动通知，
调用 `POST /confirm-request` 请求设备确认。设备端没有确认令牌，只有桥接转发。

## 行为与安全约定

- 每个设备一个稳定的 MarkBot `session_id`（`esp32.<device>.<随机后缀>`），连续对话上下文
  保存在 MarkBot 会话归档里；设备重启不影响后续上下文。
- 同一设备同一时间只接受一个进行中的轮次（重复提交会返回 `409` 和当前 `active_turn`）；
  设备按 `turn_id` 忽略上一轮迟到的音频/文字。
- 提交给 MarkBot 的请求固定 `channel="esp32"`，`notify_hook` / `confirm_hook` 指向桥接
  回环地址；`grants`、`project` 等字段由桥接固定，不透传设备输入。
- 发送 MarkBot 的任务带稳定的 `idempotency_key`；设备重试同一 utterance 不会重复执行。
- 在 MarkBot 侧，未配置/过期的确认请求按拒绝处理；桥接如果发现设备当前没有进行中轮次，
  会直接向 MarkBot 回拒绝，避免悬挂。确认请求由设备屏幕 + 按键回应，不依赖语音。
- 主动通知只落事件队列，由设备决定如何展示；桥接不主动朗读通知。
- `keep_audio = false`（默认）时 ASR 完成后删除原始录音（`media_dir/<turn_id>/input.wav`）；
  TTS 音频按 `retention_days`（默认 7 天）随事件/轮次一起清理。
- 桥接监听局域网端口，但数据接口都要求设备令牌；管理令牌不离开主机。仍建议：
  放防火墙后、只允许设备网段访问，生产环境再在桥接前加 TLS 反向代理。
- 确认默认拒绝高风险操作；设备模式不应把 MarkBot 权限档位设为 `unrestricted`。
  需要免确认的常用命令请用 `[permissions].allow_exec` 精确放行。

## 已知限制 / 下一阶段

- 当前是整段 WAV 上传 + 整段转写（OpenAI 兼容 `/audio/transcriptions`），不是流式 ASR；
  设备支持按键说话（PTT），未实现唤醒词与全双工打断。
- TTS 按句生成和播放；模型输出文字可能先于音频到达，两者在设备上按事件顺序消费。
- MarkBot 的 `/tasks` 一条 prompt 对应一轮；处理中新语音返回 409，需要设备先取消或等待。
- 桥接是单机进程；若要接 MQTT/多设备/Home Assistant，可在本渠道前面加一层 MQTT 适配，
  事件和会话模型无需改动。
