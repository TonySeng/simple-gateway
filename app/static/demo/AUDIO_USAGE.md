# ASR / TTS 调用示例使用说明

本目录提供语音能力的可下载调用示例，与 OCR 示例放在同一位置：

| 文件 | 说明 |
|---|---|
| `demo_asr.py` / `demo_asr.sh` / `demo_asr.js` | 语音识别：文件上传、base64、只建单+查询、轮询 |
| `demo_tts.py` / `demo_tts.sh` / `demo_tts.js` | 语音合成：JSON(base64)、二进制下载、音色列表 |
| `USAGE.md` | OCR 示例使用说明 |
| `demo_python.py` / `demo_curl.sh` / `demo_node.js` | OCR 示例 |

## 前置准备

1. 在管理后台「API Key 管理」创建 Key，按用途勾选 `asr` / `tts` 服务权限。
2. 在「服务与提供商」确认已配置至少一家厂商：

   | 服务 | 厂商类型 | 凭证 | 说明 |
   |---|---|---|---|
   | ASR | `iflytek` | APPID + 转写服务 SecretKey | 录音文件转写，最长 5 小时；需控制台开通时长包 |
   | ASR | `iflytek_dictation` | APPID + APIKey + APISecret | 语音听写（流式版），单次 ≤60 秒，16k 单声道 |
   | ASR | `coze` | PAT（`access_token`） | 同步识别，音频 ≤10MB，需 `createTranscription` 权限 |
   | TTS | `iflytek` | APPID + APIKey + APISecret | 在线合成，发音人如 `xiaoyan`，需控制台开通 |
   | TTS | `coze` | PAT（`access_token`） | 音色 ID + 情感指令，需 `createSpeech` / `listVoice` 权限 |

3. 设置环境变量：

   ```bash
   export SG_BASE_URL=http://127.0.0.1:8020   # 网关地址
   export SG_API_KEY=sk_xxxxxxxxxxxxxxxx      # 上面创建的 Key
   ```

## Python

依赖 `requests`：

```bash
pip install requests
python demo_asr.py ./speech.wav
python demo_tts.py "你好，欢迎使用语音网关" out.wav

# 指定厂商
SG_ASR_PROVIDER=iflytek_dictation python demo_asr.py ./short.wav
SG_TTS_PROVIDER=coze python demo_tts.py "你好"
```

## curl

依赖 `curl` 与 `python3`（仅用于格式化输出）：

```bash
bash demo_asr.sh ./speech.wav
bash demo_tts.sh "你好，欢迎使用语音网关"

SG_ASR_PROVIDER=coze bash demo_asr.sh ./speech.wav
SG_TTS_PROVIDER=coze bash demo_tts.sh "你好"
```

## Node.js

Node 18+（内置 `fetch` / `FormData` / `Blob`，无需安装包）：

```bash
node demo_asr.js ./speech.wav
node demo_tts.js "你好，欢迎使用语音网关"
```

## 关键字段速查

### ASR

| 字段 | 位置 | 说明 |
|---|---|---|
| `file` | multipart | `/v1/asr/transcribe/file` 的音频文件字段 |
| `audio_base64` / `audio_url` | JSON | `/v1/asr/transcribe` 二选一 |
| `provider` | form/JSON | 厂商 type 或配置名，留空自动路由 |
| `wait` | form/JSON | 默认 `true`，网关内轮询到完成；`false` 只建单 |
| `order_id` | 响应 | 查询凭据；听写/Coze 为进程内短期缓存，讯飞转写保留 72 小时 |
| `status` | 响应 | `completed` / `processing` / `failed` |
| `text` / `segments` | 响应 | 全文与分句时间戳（含 speaker） |

### TTS

| 字段 | 位置 | 说明 |
|---|---|---|
| `text` | JSON | 必填，长文本自动切段拼接 |
| `voice` / `vcn` | JSON | 讯飞发音人，如 `xiaoyan` |
| `aue` | JSON | `raw`=pcm、`lame`=mp3、`opus`=ogg_opus |
| `voice_id` / `audio_format` | JSON | Coze 音色 ID 与编码 |
| `response_format` | JSON | `json`（默认，返回 base64）/ `binary`（直接下载） |
| `audio_base64` / `content_type` / `bytes` | 响应(JSON) | 音频数据与元信息 |
| `GET /v1/tts/voices` | query | `provider` / `model_type` / `page_num` / `page_size` 等 |

## 常见错误

| 现象 | 原因与处理 |
|---|---|
| 401 | Key 无效或未勾选对应服务权限 |
| 400 | 参数缺失、音频超限、空文本、无可用厂商 |
| 502 | 上游失败，响应 detail 含厂商错误码与修复提示 |
| 讯飞 `26625` | 录音文件转写时长包不足；改用 `iflytek_dictation` 或 `coze` |
| 讯飞 `11200` | 语音听写未授权或额度用尽 |
| Coze `4101` / `4100` | PAT 权限不足 / 令牌无效 |
| Coze `4300` | 识别 multipart 字段名不符，厂商高级设置把 `file_field` 改为 `body` |
