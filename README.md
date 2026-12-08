# Simple Gateway · 统一 AI 能力中转网关

把 **OCR / ASR / TTS / LLM 中转** 合并成一个应用：一个进程、一套管理后台、一套 API Key、
一套用量统计。对内共用同一套厂商配置、鉴权、配额与日志，对外各自提供简洁的统一接口。

设计目标是**可插拔**：新增一个中转服务（ASR、翻译、向量化、图像生成……）不需要改数据库、
不需要改管理后台，只需要新增一个服务包并注册 `ServiceSpec`。

```
                       ┌──────────────────────────── Simple Gateway ────────────────────────────┐
  客户端 ── Bearer ──▶ │  统一鉴权（服务范围 / 厂商白名单 / 配额 / 限流）                        │
                       │        │                                                                │
                       │        ├── OCR 服务   /v1/ocr/*        ──▶ 腾讯/阿里/百度/讯飞/华为/火山  │
                       │        │                                  PaddleOCR / 通用 HTTP           │
                       │        ├── ASR 服务   /v1/asr/*        ──▶ 讯飞录音文件转写 / 语音听写  │
                       │        │   /v1/audio/transcriptions        Coze / 本地 faster-whisper     │
                       │        ├── TTS 服务   /v1/tts/*        ──▶ 讯飞在线语音合成（WebSocket） │
                       │        ├── LLM 服务   /v1/chat/completions                        │
                       │        │              /v1/messages           ──▶ OpenAI 兼容 / Anthropic │
                       │        │              /v1/images/generations                       │
                       │        │              /v1/videos/generations ──▶ 文生图 / 文生视频       │
                       │        └── 未来服务    /v1/...               ──▶ 任意上游                 │
                       │                                                                          │
                       │   统一存储：providers · models · api_keys · request_logs                 │
                       │   统一后台：仪表盘 · 服务与提供商 · Key · 用量日志 · 接入说明            │
                       └──────────────────────────────────────────────────────────────────────────┘
```

## 功能特性

**统一层**

- 一套 `providers` 表承载所有服务的上游接入配置：凭证 Fernet 加密入库、settings 明文、
  权重/优先级/默认标记驱动路由与降级。
- 一套 `api_keys`：一个 Key 可同时授权 OCR 与 LLM，也可只授权其一；可分别限定每个服务下
  允许调用的厂商；配额支持 **请求次数 / tokens / 费用** 三种维度，另有每分钟速率限制
  与**并发限制**（按 Key 统计正在等待上游的请求数，达到上限直接返回 429、不调用上游；
  全局 `SG_API_KEY_MAX_CONCURRENCY`，单 Key 可覆盖）。
- 一套 `request_logs`：带 `service` 维度，仪表盘、趋势、按模型/厂商/Key 聚合、错误详情一屏看全。
- 统一的「配置即测」：任意服务的任意厂商，用已保存的真实凭证实际打一次上游，回显耗时、
  识别文本或模型列表、以及可读的失败原因。

**OCR 服务**

- 8 类适配器：腾讯云、阿里云、百度智能云、讯飞、华为云、火山引擎、私有化 PaddleOCR、通用 HTTP。
- 统一返回：全文 + 结构化区块（文本/bbox/polygon/置信度）+ 页数 + 字符数 + 耗时。
- 自动降级：默认标记 → 权重大 → 优先级小，依次尝试；指定 `provider` 时失败不降级。

**ASR 服务（讯飞录音文件转写 / 语音听写 / Coze / 本地 faster-whisper）**

四种厂商类型共用 `/v1/asr/*`（及 `/v1/audio/transcriptions`）接口，按 `provider` 或默认路由选择：

- `iflytek` 录音文件转写（标准版）：上传音频建单（`signa = base64(HmacSHA1(MD5(appId+ts), SecretKey))`），
  支持文件流/外链。`wait=true` 时网关内轮询 `getResult` 返回全文 + 分句时间戳 + 角色；`wait=false`
  只返回 `order_id`，之后用 `/v1/asr/result` 查询（订单保留 72 小时、最多查 100 次）。
  标准 WAV 自动推算时长；`options` 可透传 `hotWord` / `roleType` / `pd` / `transLanguage`。
- `iflytek_dictation` 语音听写（流式版）：WebSocket 一次性会话，凭证与在线 TTS 相同
  （`app_id + api_key + api_secret`，需控制台开通「语音听写（流式版）」）。音频按 8000B/帧、
  间隔 40ms 发送，末帧 `status=2`；响应从 `ws[].cw[].w` 拼接，可选 `dwa=wpgs` 动态修正。
  单次最长 60 秒、8k/16k 16bit 单声道（WAV 自动归一化），适合短音频即时识别；超长请用录音文件转写。
  网关同样生成 `iflydict-` 前缀 `order_id` 供 `/v1/asr/result` 查询（结果进程内短期缓存）。
- `coze` 语音识别：PAT 鉴权、同步 multipart，`data.text` 映射为全文，详见「Coze 音频兼容」。
- `xiaoyou` 本地 ASR：对接服务端本地 `xiaoyou-asr-service`（faster-whisper small/int8），
  `x-api-key` 内部密钥鉴权、`POST /asr/transcribe` 同步返回全文与分句。网关生成 `xyasr-`
  前缀 `order_id`，配置即测走 `/asr/health`（不消耗转写）。需与网关容器处于同一 Docker 网络
  （生产为 `xiaoyou-net`，目标地址 `http://asr-service:51002`）。

**TTS 服务（讯飞在线语音合成）**

- WebSocket 握手支持两种鉴权：`app_id + api_password`（x-api-key 头）或 `app_id + api_key + api_secret`
  （HMAC-SHA256 签名）；`date` 为 RFC1123 GMT，与服务端偏差需小于 5 分钟。
- 支持发音人 `vcn`、语速/音量/音高、背景音、`aue`（raw/lame/opus/speex）、`tte` 文本编码。
- 单次文本不超过 8000 字节；超长文本按语义边界自动分段合成并拼接音频，返回 JSON（base64）
  或 `response_format=binary` 的音频字节流。

**LLM 服务**

- 入站同时兼容 **OpenAI**（`/v1/chat/completions`）与 **Anthropic**（`/v1/messages`），支持 SSE 流式。
- 出站自动做协议转换：OpenAI 入 → Anthropic 上游、Anthropic 入 → OpenAI 上游均可。
- **生成类接口**（OpenAI 风格，原样透传上游 JSON）：
  - `POST /v1/images/generations` 文生图
  - `POST /v1/videos/generations` 文生视频
  - `GET /v1/videos/{task_id}` 查询视频生成任务（query 参数带 `model`）
  - 各能力路由到 `capability` 匹配的模型（chat / image / video），互不串用；存量模型默认 chat。
  - 生成类按 `unit_price`（每张/每次）计费；上游路径可在厂商高级设置里覆盖
    （`image_path` / `video_path` / `video_query_path`，`{task_id}` 为占位符）。
- 模型管理：对外模型名 → 上游真实模型 ID；对话模型按 1K tokens 配置输入/输出单价，
  生成模型按次/张配置 `unit_price`，自动计费。

## 目录结构

```
simple gateway/
├── app/
│   ├── main.py                 应用入口：装配服务路由 + 管理接口 + 静态后台
│   ├── core/                   统一核心层
│   │   ├── config.py           SG_ 前缀环境变量、密钥自动生成与持久化
│   │   ├── db.py               引擎/会话/声明基类
│   │   ├── models.py           Provider / Model / ApiKey / RequestLog
│   │   ├── crypto.py           Fernet 字段级加密
│   │   ├── security.py         Key 生成与哈希、JWT、常量时间口令比较
│   │   ├── deps.py             管理员鉴权、服务级 API Key 鉴权（配额/限流）
│   │   ├── providers.py        凭证读写、厂商选择（权重/优先级）
│   │   ├── usage.py            统一记账
│   │   ├── registry.py         服务注册表（可插拔核心）
│   │   └── schemas.py          管理端契约
│   ├── services/               各中转服务（每个子包 = 一个服务）
│   │   ├── ocr/
│   │   │   ├── service.py      ServiceSpec 注册 + 配置即测
│   │   │   ├── routing.py      厂商注册表 + 降级路由
│   │   │   ├── router.py       /v1/ocr/*
│   │   │   └── providers/      8 个适配器 + 签名/归一化
│   │   ├── asr/
│   │   │   ├── service.py      ServiceSpec 注册 + 配置即测
│   │   │   ├── routing.py      厂商注册表 + 降级路由
│   │   │   ├── router.py       /v1/asr/*
│   │   │   ├── providers.py    讯飞 LFASR 建单/查询适配器
│   │   │   └── sign.py         signa 签名 + 错误码
│   │   ├── tts/
│   │   │   ├── service.py      ServiceSpec 注册 + 配置即测
│   │   │   ├── routing.py      厂商注册表 + 降级路由
│   │   │   ├── router.py       /v1/tts/*
│   │   │   ├── providers.py    讯飞 WebSocket 合成适配器 + 长文本切分
│   │   │   └── sign.py         握手鉴权 URL + 错误码
│   │   └── llm/
│   │       ├── service.py      ServiceSpec 注册 + 模型管理接口
│   │       ├── router.py       /v1/chat/completions、/v1/messages、/v1/models
│   │       ├── proxy.py        转发、流式、计费
│   │       ├── dispatch.py     出站请求构造
│   │       └── translators.py  OpenAI ↔ Anthropic 转换
│   ├── admin/                  管理接口（服务无关，全泛化）
│   └── static/                 原生 JS 单页后台（无 CDN，可离线）
├── tools/migrate_legacy.py     旧 OCR Relay / LLM Gateway 数据迁移
├── tools/migrate_to_pg.py       SQLite → PostgreSQL 迁移（切换数据库时用）
├── tests/smoke.py              端到端冒烟测试（52 项断言）
├── tests/test_asr_tts.py       ASR/TTS 接入测试（签名、建单/轮询、WS 合成、统一日志）
├── Dockerfile · docker-compose.yml · requirements.txt · .env.example
```

## 快速开始

### 方式一：Docker（推荐）

```bash
cp .env.example .env         # 至少改掉 SG_ADMIN_PASSWORD
docker compose up -d --build
```

打开 <http://localhost:8020/admin/>，用 `SG_ADMIN_USERNAME / SG_ADMIN_PASSWORD` 登录（默认 `admin / admin123`）。

- 数据持久化：PostgreSQL 数据卷 `postgres-data`（库本身）+ `gateway-data`（运行密钥 `.secrets.json` 与静态资源），重建容器不丢配置与已加密凭证。
- 宿主端口在 `docker-compose.yml` 的 `ports` 中调整（默认 **8020**，避开常见 8000/8010 占用）。
- 默认已用内置 PostgreSQL（`postgres` 服务，数据卷 `postgres-data`，仅 compose 网络内可达）。如需回退 SQLite，把 `SG_DATABASE_URL` 改成 `sqlite:////app/data/gateway.db` 即可；外部独立 PG 则填对应连接串。

### 方式二：本地运行

```bash
pip install -r requirements.txt
python run.py                # 默认 http://0.0.0.0:8000
```

## 管理后台

| 页面 | 内容 |
|------|------|
| 仪表盘 | 总请求/成功率/tokens/费用、按天趋势、分服务概览、最近调用 |
| 服务与提供商 | 按服务分标签页；厂商卡片支持启停、权重/优先级、默认标记、配置即测；LLM 额外有模型与单价管理 |
| API Key | 跨服务授权、服务级厂商白名单、三种配额、速率限制、并发限制、过期时间；明文仅创建时展示一次 |
| 用量与日志 | 按服务/状态/Key/模型/时间筛选，展开可见错误原因 |
| 接入说明 | 每个服务的接口清单与调用示例、OCR / ASR / TTS Demo 下载、扩展新服务的步骤 |

厂商表单是**动态渲染**的：字段全部来自服务注册表里的 `ProviderTypeSpec`，所以新增厂商类型
（或新增服务）后，后台自动出现对应输入框，不需要写前端代码。

## 对外接口

Base URL：`http://<host>:<port>`，鉴权：`Authorization: Bearer <网关 Key>`。

**可下载调用示例**（管理后台「接入说明」页底部，或 `app/static/demo/`）：

| 服务 | Python | curl | Node.js | 说明 |
|---|---|---|---|---|
| OCR | `demo_python.py` | `demo_curl.sh` | `demo_node.js` | `USAGE.md` |
| ASR | `demo_asr.py` | `demo_asr.sh` | `demo_asr.js` | `AUDIO_USAGE.md` |
| TTS | `demo_tts.py` | `demo_tts.sh` | `demo_tts.js` | `AUDIO_USAGE.md` |

运行前设置 `SG_BASE_URL` 与 `SG_API_KEY`；语音服务 Key 需勾选 `asr` / `tts` 权限。

### OCR

```bash
# base64 / URL
curl -X POST http://localhost:8020/v1/ocr/recognize \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"image_base64":"<BASE64>","provider":"tencent","engine":"idcard"}'

# 文件上传
curl -X POST http://localhost:8020/v1/ocr/recognize/file \
  -H "Authorization: Bearer $SG_KEY" \
  -F "file=@idcard.jpg" -F "provider=baidu"
```

```json
{
  "request_id": "…", "service": "ocr", "provider": "tencent", "provider_name": "腾讯云OCR",
  "text": "识别全文…",
  "blocks": [{"type":"text","text":"…","bbox":[23,78,536,119],"confidence":100}],
  "pages": 1, "char_count": 123, "cost_ms": 412
}
```

`engine` 与 `provider` 说明：

- `provider` 可填厂商 `type`（如 `tencent`）或配置名（如 `腾讯云OCR`）；留空走自动路由。
- 腾讯云 `engine`：`general|general_basic`、`accurate|general_accurate`、`handwriting`、`idcard`、
  `bizlicense`、`bankcard`、`vin`、`plate`、`formula`、`table`、`waybill`。

### ASR（录音文件转写 / 语音听写 / Coze / 本地 faster-whisper）

对外路径默认采用 **Coze 官方风格**（`/v1/audio/transcriptions`、`/v1/audio/speech`、
`/v1/audio/voices`），Coze 风格客户端可直接对接；旧路径 `/v1/asr/*`、`/v1/tts/*` 全部保留兼容。
鉴权仍为网关 Key，厂商凭证在后台配置，路径风格不影响计费与日志。

```bash
# 文件直传（Coze 风格，multipart；网关内轮询到完成，默认 wait=true）
curl -X POST http://localhost:8020/v1/audio/transcriptions \
  -H "Authorization: Bearer $SG_KEY" \
  -F "file=@meeting.wav" -F "language=cn"

# JSON base64（Coze 风格）
curl -X POST http://localhost:8020/v1/audio/transcriptions/json \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"audio_base64":"<BASE64_WAV>","language":"cn","wait":true,"poll_interval":2,"timeout":120}'

# 指定讯飞语音听写（60 秒内短音频，WebSocket 一次性会话）
curl -X POST http://localhost:8020/v1/audio/transcriptions \
  -H "Authorization: Bearer $SG_KEY" \
  -F "file=@short.wav" -F "provider=iflytek_dictation"

# 指定服务端本地 xiaoyou-asr-service（faster-whisper，无时长限制）
curl -X POST http://localhost:8020/v1/audio/transcriptions \
  -H "Authorization: Bearer $SG_KEY" \
  -F "file=@meeting.wav" -F "provider=xiaoyou"

# 只建单，之后按 order_id 查询
curl -X POST http://localhost:8020/v1/asr/result \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"order_id":"<ORDER_ID>"}'
```

```json
{
  "request_id": "…", "provider": "iflytek", "order_id": "…", "status": "completed",
  "text": "你好，世界",
  "segments": [{"text":"你好，世界","start_ms":0,"end_ms":1200,"speaker":"0"}],
  "char_count": 5, "cost_ms": 3800
}
```

> `status` 为 `processing` 时表示订单还没转写完（到达网关 `timeout` 或讯飞 100 次查询上限），
> 用 `order_id` 继续查询即可；上游失败会以 502 返回并带 `failType` 说明。

### TTS（在线语音合成）

```bash
# 返回 base64 JSON（Coze 风格路径；text 与 input 等价）
curl -X POST http://localhost:8020/v1/audio/speech \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"text":"你好，欢迎使用语音合成","voice":"xiaoyan","aue":"raw"}'

# Coze 原生字段：response_format=mp3/wav/pcm 时自动按二进制返回音频
curl -X POST http://localhost:8020/v1/audio/speech \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"input":"你好","voice_id":"7426720361733046281","response_format":"mp3"}' -o out.mp3

# 直接返回音频字节（lame = mp3，自动带 sfl=1）
curl -X POST http://localhost:8020/v1/audio/speech \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"text":"你好","response_format":"binary","aue":"lame"}' -o out.mp3

# 查询音色列表（Coze 风格）
curl "http://localhost:8020/v1/audio/voices?model_type=big&page_size=50" \
  -H "Authorization: Bearer $SG_KEY"
```

```json
{
  "request_id": "…", "provider": "iflytek",
  "audio_base64": "…", "content_type": "audio/pcm", "bytes": 64000,
  "sid": "tts…", "voice": "xiaoyan", "aue": "raw", "sample_rate": 16000,
  "chunks": 1, "cost_ms": 620
}
```

### 扣子 Coze 音频接入（ASR / TTS / 音色列表）

在后台「服务与提供商」分别为 ASR、TTS 新建 `coze` 类型配置；凭证只填 `access_token`
（扣子个人访问令牌 PAT），Header 固定为 `Authorization: Bearer <PAT>`。PAT 需按用途勾选
`createTranscription`、`createSpeech`、`listVoice` 权限。

**配置方式**（高级设置，均可留空用默认值）：

| 设置项 | 默认值 | 说明 |
|---|---|---|
| `base_url` | `https://api.coze.cn` | 可填完整根地址，便于走代理/私有网关 |
| `transcription_path` | `/v1/audio/transcriptions` | 语音识别路径 |
| `speech_path` | `/v1/audio/speech` | 语音合成路径 |
| `voices_path` | `/v1/audio/voices` | 音色列表路径 |
| `file_field` | `file` | 识别接口的 multipart 字段名；Coze 文档正文写 `body`、curl 示例写 `file`，若报 `4300` 可切换为 `body` |
| `voice_id` | `7426720361733046281` | 默认音色（柔美女友） |
| `audio_format` | `mp3` | 编码：`wav` / `pcm` / `mp3` / `ogg_opus` |
| `max_chunks` | `20` | 长文本最多切分段数 |

**后台音色配置**：TTS 厂商配置表单里，「默认音色 / 默认发音人」按**音色名称**下拉选择，
保存的仍是音色 ID（Coze）或 vcn（讯飞），也可手动输入任意 ID。音色来源分三类：

- `builtin` 内置：讯飞已内置官方基础发音人 `讯飞小燕(x4_xiaoyan)`、`讯飞小露(x4_yezi)`、
  `讯飞许久(aisjiuxu)`、`讯飞小婧(aisjinger)`、`讯飞许小宝(aisbabyxu)`，无需请求上游即可选择。
- `upstream` 上游：Coze 通过 `listVoice` 实时拉取；打开配置表单时会自动解析已保存 ID 对应的名称。
- `custom` 手动：配置表单点「手动添加音色」录入名称、ID/vcn、语言，随厂商配置保存到
  `settings.voices`（JSON 数组），可与内置/上游音色合并展示，同名 ID 以手动录入为准。

管理端接口 `POST /api/admin/providers/{id}/fetch-voices` 统一返回上述三类音色（含 `source` 标记），
新建配置尚未保存时可传 `draft` + 表单凭证/设置直接预览。

**请求参数映射**（对外默认走 Coze 路径，旧路径同时兼容）：

- ASR：`POST /v1/audio/transcriptions`（multipart 文件上传）或
  `POST /v1/audio/transcriptions/json`（JSON base64/URL），旧路径 `/v1/asr/transcribe*` 照常可用。
  只上传音频即可。Coze 是同步识别，网关在提交时即完成识别并生成 `coze-` 前缀的 `order_id`；
  `wait=false` 与按 `/v1/asr/result` + `order_id` 查询照常可用，结果仅在进程内短期缓存。
  `language` 在 Coze 文件识别接口中不支持，会被忽略。
- TTS：`POST /v1/audio/speech`（旧路径 `/v1/tts/synthesize` 兼容）。`input` 与 `text` 等价；
  `response_format` 填 Coze 编码值（`mp3`/`wav`/`pcm`）时自动按二进制返回，填 `json`/`binary`
  则为网关原生语义。`voice_id` 覆盖 `voice`/`vcn`；`audio_format` 或旧 `aue`
  （`raw→pcm`、`lame→mp3`、`opus→ogg_opus`）映射为 Coze 的 `response_format`；
  新增可选字段 `speed_ratio`、`sample_rate`、`loudness_rate`、`emotion`、`emotion_scale`、
  `context_texts` 原样透传。文本超过 1024 字节自动按语义切段、音频拼接后返回。
- 音色列表：`GET /v1/audio/voices`（旧路径 `/v1/tts/voices` 兼容），支持 `provider`、
  `model_type`、`voice_state`、`filter_system_voice`、`page_num`、`page_size`、`with_raw`；
  不支持该能力的厂商会被自动跳过。

```bash
# 查询 Coze 可用音色
curl "http://localhost:8020/v1/audio/voices?model_type=big&page_size=50" \
  -H "Authorization: Bearer $SG_KEY"

# 指定 Coze 音色合成（二进制，Coze 原生字段）
curl -X POST http://localhost:8020/v1/audio/speech \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"input":"你好","voice_id":"7426720361733046281","response_format":"mp3","emotion":"happy"}' -o out.mp3
```

**响应映射与错误处理**：

- Coze `data.text` → 网关 `text`/`char_count`，`detail.logid` 保留在 `raw`；
  `audio/speech` 返回的二进制音频 → `audio_base64`，`X-Tt-Logid` → `sid`；
  `data.voice_list` → `voices`（保留原字段并补充 `id`/`label`），`has_more` 原样透传。
- Coze JSON `code != 0` 或 HTTP 4xx/5xx → 网关 502，错误文案含 `code`、`msg`、
  常见原因提示与 `logid`（如 `4101` 权限不足、`4100` PAT 无效、`4302` 文件超限、
  `4028` 积分不足）。参数类问题（空文本、音频超过 10MB、无可用 Coze 厂商）返回 400。

### LLM

```bash
# OpenAI 兼容（支持 stream:true）
curl http://localhost:8020/v1/chat/completions \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"你好"}]}'

# Anthropic 兼容
curl http://localhost:8020/v1/messages \
  -H "Authorization: Bearer $SG_KEY" -H "Content-Type: application/json" \
  -d '{"model":"claude-3-5-sonnet","max_tokens":1024,"messages":[{"role":"user","content":"你好"}]}'

# 可用模型
curl http://localhost:8020/v1/models -H "Authorization: Bearer $SG_KEY"
```

> 客户端只需把 Base URL 指向网关、Key 换成网关 Key，即可在不同上游（OpenAI / Anthropic /
> DeepSeek / 硅基流动 / 私有化 vLLM / Ollama）之间无感切换。

#### Claude Code / Anthropic SDK 接入（务必注意 base_url）

Anthropic SDK 会**自己在 base_url 后拼 `/v1/messages`**，所以 base_url 只能是网关根地址，
**不能带 `/v1`**（这是 OpenAI SDK 的习惯，两者不同）：

```jsonc
// ~/.claude/settings.json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://<网关IP>:8020",   // ← 不要写成 .../v1
    "ANTHROPIC_AUTH_TOKEN": "sg_sk_xxx",
    "ANTHROPIC_MODEL": "claude-opus-5"
  }
}
```

写成 `.../v1` 时实际请求会变成 `/v1/v1/messages` 而 404，Claude Code 会把这种 404
**误报成「There's an issue with the selected model (xxx). It may not exist or you may not
have access to it.」** —— 看到这句话先查 base_url，别急着换模型。

网关已做兼容：重复的 `/v1/v1/` 会被自动折叠；同时实现了 Claude Code 会用到的
`POST /v1/messages/count_tokens`。即便如此，仍建议按上面的规范填 base_url。

## 新增一个中转服务（可插拔）

以「语音识别」为例，三步：

1. **建包** `app/services/asr/`，写 `router.py`（对外接口）和 `service.py`。
2. **注册服务**：

```python
from app.core.registry import ServiceSpec, ProviderTypeSpec, register_service

register_service(ServiceSpec(
    key="asr",                      # 唯一 key，会成为日志/Key 授权里的 service
    label="语音识别",
    description="统一对接云端与私有化 ASR",
    order=30,                       # 后台标签排序
    usage_units="秒",
    endpoints=[{"method": "POST", "path": "/v1/asr/transcribe", "summary": "语音转写"}],
    provider_types=[ProviderTypeSpec(
        type="generic", label="通用 HTTP ASR",
        fields=[{"name": "api_key", "label": "API Key", "secret": True, "required": False}],
        setting_fields=[{"name": "url", "label": "服务地址", "placeholder": "http://…"}],
    )],
    router=router,
    test_provider=test_provider,    # async (db, provider, file_bytes, mime, params) -> dict
))
```

3. 启动时 `app.core.registry.load_services()` 会自动发现并装配。

完成即可获得：后台自动出现「语音识别」标签页与动态凭证表单、API Key 可勾选该服务、
调用日志与仪表盘自动带 `asr` 维度、`/v1/asr/transcribe` 自动挂载 —— **零数据库迁移、零前端改动**。

## 切换到 PostgreSQL（SQLite → PostgreSQL）

`docker-compose.yml` 默认已内置 `postgres` 服务（数据卷 `postgres-data`），网关通过
`SG_DATABASE_URL` 连接；**`postgres` 仅在 compose 网络内可达，未暴露宿主机端口**。

若要把已有的 SQLite 数据迁进来（脚本见 `tools/migrate_to_pg.py`）：

```bash
# 在能同时访问 SQLite 文件与 PG 的容器内执行
python tools/migrate_to_pg.py \
  --sqlite /app/data/gateway.db \
  --pg "postgresql+psycopg://sg:sgpass@postgres:5432/sgateway"
# 目标已有数据时清空重导加 --drop
```

要点：

- 所有表主键为短随机串（`new_id()`），脚本按 `providers→models→api_keys→request_logs→meta`
  整行拷贝、保留原 id，**无自增序列冲突**。
- **运行密钥 `.secrets.json` 固定在数据目录、与数据库类型无关**——切换数据库时必须保证这一点，
  否则进程会自生成新 Fernet 密钥，导致既有加密凭证无法解密（见 `app/core/config.py`
  的 `_default_secrets_file`）。`docker-compose.yml` 已显式设置 `SG_SECRETS_FILE=/app/data/.secrets.json`。
- 回退 SQLite 只需把 `SG_DATABASE_URL` 改回 `sqlite:////app/data/gateway.db`，两套库互不影响。

## 数据模型

| 表 | 说明 |
|----|------|
| `providers` | 所有服务的上游配置：`service` + `type` + 名称唯一；凭证加密、settings 明文、weight/priority/is_default |
| `models` | LLM 模型：对外名称、上游 ID、输入/输出单价（每 1K tokens）、上下文长度 |
| `api_keys` | 统一 Key：`allowed_services`、`allowed_providers`（按服务）、三种配额与用量、速率限制、`safety_policy_id`（审查规则绑定） |
| `request_logs` | 统一日志：`service`、厂商、模型、tokens、费用、字符数、耗时、错误、IP，以及 `safety_result/safety_policy/safety_detail` |
| `safety_libraries` | 敏感词库：名称、说明、多行词条（支持 `re:` 正则）、启用状态 |
| `safety_policies` | 审查规则：引用词库、输入/输出方向、匹配方式、命中阈值、默认回复、异常策略 |
| `safety_reviews` | 独立审查记录：命中词、词库、方向、动作、原文摘录、request_id |
| `app_settings` | 后台可改的运行时配置 |
| `meta` | 键值元信息 |

## 从旧项目迁移

旧 OCR Relay（PostgreSQL/SQLite）与 LLM Gateway（SQLite）的数据可以一条命令并入：

```bash
# 旧 OCR：需要旧 .env 里的 CRYPTO_KEY 才能解密凭证
# 旧 LLM：密钥在数据卷 /app/data/.secrets.json 的 fernet_key（也可直接指向该文件）
python -m tools.migrate_legacy \
  --ocr-url "postgresql+psycopg://ocr:ocr123@127.0.0.1:5432/ocr_relay" \
  --ocr-key "$OLD_CRYPTO_KEY" \
  --llm-sqlite "../LLM Tools/llm-gateway/data/gateway.db" \
  --llm-secrets "../LLM Tools/llm-gateway/data/.secrets.json"

# 需要历史调用日志时加 --with-logs
```

迁移行为：

- 厂商、模型、Key 全部映射到新表；**Key 的 hash 原样保留**，客户端不需要换密钥。
- 凭证用旧密钥解密后用新密钥重新加密，因此迁移后可直接使用。
- 已存在的同名厂商 / 同 hash Key 自动跳过，可安全重复执行。
- 旧的 OCR Key 会映射为 `allowed_services=["ocr"]` 并按原 `allowed_providers` 限定厂商；
  旧的 LLM Key 映射为 `allowed_services=["llm"]`，`tokens/price` 配额映射到 `quota_tokens/quota_cost`。

## 安全与运维

- **凭证加密**：所有厂商密钥 Fernet 加密入库，接口只回显掩码（`****abcd`），转发瞬间内存解密。
- **Key 只存哈希**：对外 Key 仅保存 SHA-256，明文只在创建/重置时展示一次。
- **密钥持久化**：`SG_JWT_SECRET` / `SG_FERNET_KEY` 留空时自动生成并写入数据目录 `.secrets.json`（0600），
  容器重建不失效；**该文件与数据库必须一起备份**，丢失后已加密凭证无法解密。
- **安全审查**：后台「安全审查」页维护多套敏感词库与审查规则；每个 API Key 可单独绑定规则
  （继承默认 / 关闭审查 / 指定规则）。默认按关键词子串匹配，支持 `re:` 正则、全半角/零宽/大小写归一化、
  命中阈值与输入/输出方向。词库支持 `!` 开头的**例外（白名单）行**：命中位置前后 12 字内出现该短语
  就忽略这次命中（只作用于本词库），用于压制「台独」命中「一台独立服务器」这类中文子串误伤；
  后台试审查会显示「例外放过」的词条。输入命中直接返回默认内容且不调用上游；输出命中替换为默认内容；
  流式输出会整段缓冲后再判定，保证命中内容不会已经发给客户端。命中详情写入独立 `safety_reviews` 表，
  请求日志的 `safety_result` 直接标注 `passed / blocked_input / blocked_output / sanitized_input /
  sanitized_output / review_input / review_output / error`。
- **分级处置**：每个词库可声明风险等级（low/medium/high/critical）与命中动作：
  `block`（拦截并返回默认回复）、`sanitize`（把命中片段替换为 `***` 后放行）、`review`（放行并标记待复核）。
  一条规则引用多个词库时按最严动作汇总（`block > sanitize > review`）；输入脱敏在发往上游前改写请求体，
  输出脱敏在返回客户端前改写响应体，流式输出脱敏会以整段脱敏文本重发一个合法 SSE 流。
- **内置安全模板**：首次启动自动安装 17 套词库 + 8 条规则（`app/core/safety_bootstrap.py`）：
  - `内置·日常安全基线`（默认，输入+输出）：注入越狱、违法违规、恶意代码、凭证泄露，低误伤，所有未绑定 Key 自动继承；
  - `内置·个人隐私防护`（按需绑定）：手机号、身份证、银行卡、邮箱、IPv4；
  - `内置·数据防泄漏`（按需绑定）：涉密标记与内部文档术语，招标/评标场景请勿绑定；
  - `内置·输出合规复核`（按需绑定，仅输出）：模型自称绕过限制等回复；
  - `内置·涉政/国家安全/政治人物`、`内置·涉政深度`（按需，critical）：只收录「违规行为 + 对象」组合；
  - `内置·涉毒`、`内置·涉黄`、`内置·涉未成年色情（零容忍）`、`内置·暴力与自伤`、`内置·犯罪手法`（按需，high）；
  - `内置·隐私脱敏`（按需，medium，动作为脱敏）；
  - 三条组合规则：`内置·深度安全审查（分级处置）`、`内置·涉毒涉黄零容忍`、`内置·隐私脱敏放行`。
  - 深度规则可开启「拆字识别」（`aggressive_normalize`），识别「毒 品」「海-洛-因」「煽 动分 裂国家」等绕过写法。
  - 内置项与自建项一样可直接编辑、停用、删除；启动时只补齐缺失项，**不覆盖用户修改**。
  后台「安全审查」页顶部可手动「补齐缺失」或「恢复出厂」（只覆盖内置项，自建数据不受影响）。
  完整的类别/风险/动作/例外/误伤控制说明见 [`docs/safety-deep-review.md`](docs/safety-deep-review.md)。
- **词库导入导出**：后台「安全审查 → 敏感词库」支持
  - 导出：单库 TXT（带注释头，便于人工编辑）、单库/全部 JSON（含 `risk_level`、`hit_action` 等元数据，可跨环境搬运）；
  - 导入：JSON 可批量，TXT 按「文件名 = 词库名」建一个库；同名冲突可选 `merge`（追加去重，保留原风险与动作）、
    `overwrite`（整体替换）、`copy`（另存「名称（导入）」）；先按名称匹配，再按 `builtin_key` 匹配；
  - 模板：导入弹窗内可直接下载 JSON / TXT 模板，字段与注释都写在文件里；
  - 词条在导入前统一校验（正则语法、条数上限、`!` 例外语法），任一条不合法则整批回滚；
    例外行原样保留在导出文件里，但不计入词条数。
  - 内置词库版本 `2026.12.03-1` 起，涉政库不再收录「台独」等裸政治名词（改为主张/行为组合），
    违法库的「毒品」与防泄漏库的「国家秘密」也改为行为组合，避免正常科普/资质表述被拦。
    老环境启动时只补缺失项、不覆盖已有修改；如需定点同步这三行，可在容器内执行
    `python tools/fix_safety_fp.py --dry-run` 预览后去掉 `--dry-run` 执行（先做 `pg_dump` 备份）。
- **非 root 容器** + `/health` 健康检查 + `restart: unless-stopped`。
- **限流**为进程内实现，多 worker / 多实例部署请替换为 Redis（速率限制改 `app/core/deps.py`
  的 `_rate_limited`，并发限制改 `app/core/concurrency.py` 的 `KeyConcurrencyLimiter` 即可）。
- 公网暴露前：改掉默认管理员口令、固定 JWT/Fernet 密钥、置于 Nginx/Caddy 后启用 HTTPS、
  生产已默认使用内置 PostgreSQL（数据卷 `postgres-data`）；如需独立 PG 实例，把 `SG_DATABASE_URL` 指向外部库即可。

## 测试

```bash
python -m tests.smoke
python -m tests.test_safety_review          # 74 项：审查主流程、日志标注、流式、试审查
python -m tests.test_safety_builtins        # 51 项：内置模板安装/幂等/补齐/恢复出厂
python -m tests.test_safety_deep            # 52 项：六类风险、拆字/谐音/组合、动作分级、阈值
python -m tests.test_safety_sanitize_proxy  # 19 项：输入/输出脱敏、复核放行、拦截回归
python -m tests.test_safety_import_export   # 76 项：导入导出、模板、冲突策略、去重与回滚、增量语义

# 前端下载链路（fetch → blob，需 Node 18+ 与一个运行中的实例）
node tests/frontend_download_check.mjs http://127.0.0.1:8020 admin '<管理员口令>'
# 生产/远端可直接注入令牌：SG_TOKEN=<jwt> node tests/frontend_download_check.mjs http://<host>:8020
```

52 项断言覆盖：启动建表、登录与鉴权、统一厂商 CRUD 与凭证合并语义、模型管理、
跨服务 Key 授权、服务范围拒绝（403）、次数配额（429）、OpenAI/Anthropic 双向转发、
SSE 流式计费、OCR 自动路由与失败降级、配置即测、日志与统计、Key 重置。
