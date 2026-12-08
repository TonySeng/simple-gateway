"""Coze 音频能力接入测试（模拟上游，无需真实 PAT）。

运行：.venv\\Scripts\\python.exe -m tests.test_coze_audio
"""
from __future__ import annotations

import base64
import io
import json
import os
import struct
import sys
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_coze_audio.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except FileNotFoundError:
        pass
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

os.environ["SG_DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
os.environ["SG_ADMIN_USERNAME"] = "admin"
os.environ["SG_ADMIN_PASSWORD"] = "Test-Admin-2026!"
os.environ["SG_JWT_SECRET"] = "coze-test-secret-0123456789-0123456789"
os.environ["SG_FERNET_KEY"] = "8coHn0mS0Xk8mS3m1oQ0K3xH0k1m4r2y6V8b9N1c2Z0="

sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services import coze  # noqa: E402
from app.services.asr import providers as asr_providers  # noqa: E402
from app.services.tts import providers as tts_providers  # noqa: E402

PASSED: list[str] = []
STATE: dict = {"asr_calls": [], "tts_calls": [], "voice_calls": [], "error": False}


def ok(label: str) -> None:
    PASSED.append(label)
    print(f"  [PASS] {label}")


def expect(cond: bool, label: str, detail="") -> None:
    if not cond:
        print(f"  [FAIL] {label} {detail}")
        raise SystemExit(1)
    ok(label)


def tiny_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(struct.pack("<h", 500) for _ in range(1600)))
    return buf.getvalue()


def coze_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    expect_auth = request.headers.get("authorization") == "Bearer coze-pat-test"
    if path.endswith("/audio/transcriptions"):
        STATE["asr_calls"].append(request)
        if not expect_auth:
            return httpx.Response(401, json={"code": 4100, "msg": "invalid token"})
        return httpx.Response(200, json={
            "code": 0, "msg": "", "data": {"text": "扣子识别成功"},
            "detail": {"logid": "log-asr-1"},
        })
    if path.endswith("/audio/speech"):
        STATE["tts_calls"].append(request)
        if STATE["error"]:
            return httpx.Response(200, json={
                "code": 4101, "msg": "no permission", "detail": {"logid": "log-tts-err"},
            })
        return httpx.Response(
            200, content=b"FAKE-MP3", headers={"content-type": "audio/mpeg", "X-Tt-Logid": "log-tts-1"},
        )
    if path.endswith("/audio/voices"):
        STATE["voice_calls"].append(request)
        if request.headers.get("authorization") != "Bearer coze-pat-test":
            return httpx.Response(200, json={"code": 4100, "msg": "invalid token"})
        if STATE["error"]:
            return httpx.Response(200, json={"code": 4100, "msg": "invalid token"})
        return httpx.Response(200, json={
            "code": 0, "msg": "",
            "data": {
                "has_more": True,
                "voice_list": [{
                    "voice_id": "7426720361733046281", "name": "柔美女友",
                    "model_type": "big", "is_system_voice": True,
                    "language_code": "zh", "language_name": "中文",
                    "support_emotions": [{"emotion": "happy", "display_name": "开心"}],
                }],
            },
            "detail": {"logid": "log-voice-1"},
        })
    return httpx.Response(404, json={"code": 4200, "msg": "not found"})


# ---------- 纯函数 ----------
print("\n== Coze 工具函数 ==")
expect(coze.api_url({}, "speech_path", "/v1/audio/speech") == "https://api.coze.cn/v1/audio/speech",
       "默认 API 根地址正确")
expect(coze.api_url({"base_url": "https://example.test/v1", "speech_path": "/speech"},
                    "speech_path", "/v1/audio/speech") == "https://example.test/v1/speech",
       "自定义根地址与路径拼接正确")
expect(coze.auth_headers("pat-x")["Authorization"] == "Bearer pat-x", "PAT 使用 Bearer 鉴权")
try:
    coze.check_response({"code": 4101, "msg": "no permission", "detail": {"logid": "log-x"}}, "测试")
except RuntimeError as e:
    expect("4101" in str(e) and "log-x" in str(e) and "listVoice" in str(e),
           "Coze 错误映射含错误码、logid 与修复提示", str(e))
else:
    expect(False, "Coze 错误映射应抛异常")

# ---------- 端到端 ----------
client = TestClient(app)
with client:
    transport = httpx.MockTransport(coze_handler)
    asr_providers._client = httpx.AsyncClient(transport=transport)
    tts_providers._coze_client = httpx.AsyncClient(transport=transport)

    print("\n== 厂商配置 ==")
    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    expect(r.status_code == 200, "管理员登录成功", r.text)
    H = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "asr", "type": "coze", "name": "coze-asr",
        "credentials": {"access_token": "coze-pat-test"}, "is_default": True,
    })
    expect(r.status_code == 201, "创建 Coze ASR 厂商成功", r.text)
    asr_pid = r.json()["id"]

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "tts", "type": "coze", "name": "coze-tts",
        "credentials": {"access_token": "coze-pat-test"},
        "settings": {"voice_id": "7426720361733046281", "audio_format": "mp3"},
        "is_default": True,
    })
    expect(r.status_code == 201, "创建 Coze TTS 厂商成功", r.text)
    tts_pid = r.json()["id"]

    r = client.post("/api/admin/keys", headers=H, json={
        "name": "coze-key", "allowed_services": ["asr", "tts"],
    })
    expect(r.status_code == 201, "创建授权 Key 成功", r.text)
    K = {"Authorization": f"Bearer {r.json()['key']}"}

    for service in ("asr", "tts"):
        r = client.get(f"/api/admin/providers", headers=H, params={"service": service})
        expect(any(p["type"] == "coze" for p in r.json()), f"{service.upper()} 厂商类型列表含 coze", r.text)

    print("\n== Coze ASR ==")
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": base64.b64encode(tiny_wav()).decode(),
        "filename": "hello.wav", "wait": True,
    })
    expect(r.status_code == 200 and r.json()["status"] == "completed", "Coze 同步识别映射为 completed", r.text)
    expect(r.json()["text"] == "扣子识别成功" and r.json()["char_count"] == 6,
           "Coze data.text 映射为统一全文与字数", r.text)
    order_id = r.json()["order_id"]
    expect(order_id.startswith("coze-"), "Coze 生成兼容 order_id", order_id)
    req = STATE["asr_calls"][-1]
    expect(b'name="file"' in req.content, "识别请求使用 multipart 文件字段 file", str(req.headers))
    expect(req.headers.get("content-type", "").startswith("multipart/form-data"),
           "识别请求 Content-Type 为 multipart", str(req.headers))

    r = client.post("/v1/asr/result", headers=K, json={"order_id": order_id})
    expect(r.status_code == 200 and r.json()["text"] == "扣子识别成功",
           "按 order_id 查询 Coze 结果可用", r.text)

    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": base64.b64encode(tiny_wav()).decode(), "wait": False,
    })
    expect(r.status_code == 200 and r.json()["status"] == "processing",
           "wait=false 返回 processing 与 order_id", r.text)
    expect(client.post("/v1/asr/result", headers=K,
                       json={"order_id": r.json()["order_id"]}).json()["text"] == "扣子识别成功",
           "wait=false 后查询结果一致")

    print("\n== Coze TTS ==")
    r = client.post("/v1/tts/synthesize", headers=K, json={
        "text": "你好扣子", "voice_id": "7426720361733046281", "audio_format": "mp3",
        "speed_ratio": 1.2, "emotion": "happy", "emotion_scale": 3, "sample_rate": 24000,
    })
    expect(r.status_code == 200, "Coze 合成返回 200", r.text)
    expect(base64.b64decode(r.json()["audio_base64"]) == b"FAKE-MP3", "Coze 音频正确透传", r.text[:200])
    expect(r.json()["content_type"] == "audio/mpeg" and r.json()["chunks"] == 1,
           "Coze 编码与分段元信息正确", r.text[:200])
    expect(r.json()["sid"] == "log-tts-1", "Coze X-Tt-Logid 映射为 sid", r.text[:200])
    body = json.loads(STATE["tts_calls"][-1].content)
    expect(body["voice_id"] == "7426720361733046281" and body["response_format"] == "mp3",
           "Coze 请求使用 voice_id 与 response_format", str(body))
    expect(body["speed"] == 1.2 and body["emotion"] == "happy" and body["sample_rate"] == 24000,
           "Coze 扩展参数透传", str(body))

    before = len(STATE["tts_calls"])
    r = client.post("/v1/tts/synthesize", headers=K, json={"text": "长文本" * 400})
    expect(r.status_code == 200 and r.json()["chunks"] > 1,
           "超过 1024 字节文本自动分段", r.text[:200])
    expect(len(STATE["tts_calls"]) - before == r.json()["chunks"],
           "每段分别调用 Coze 上游", str(len(STATE["tts_calls"]) - before))

    print("\n== Coze 音色列表 ==")
    r = client.get("/v1/tts/voices", headers=K, params={"model_type": "big", "page_size": 50})
    expect(r.status_code == 200, "音色列表接口返回 200", r.text)
    expect(r.json()["count"] == 1 and r.json()["has_more"] is True,
           "音色列表分页元信息正确", r.text[:200])
    voice = r.json()["voices"][0]
    expect(voice["voice_id"] == "7426720361733046281" and voice["label"] == "柔美女友",
           "音色字段映射保留原字段并补充 label", str(voice))
    expect(voice["support_emotions"][0]["emotion"] == "happy",
           "音色情感信息原样保留", str(voice))
    query = STATE["voice_calls"][-1].url.params
    expect(query.get("model_type") == "big" and query.get("page_size") == "50",
           "音色列表查询参数透传", str(query))

    print("\n== 错误处理 ==")
    STATE["error"] = True
    r = client.post("/v1/tts/synthesize", headers=K, json={"text": "错误测试"})
    expect(r.status_code == 502 and "4101" in r.text and "log-tts-err" in r.text,
           "Coze code!=0 映射为 502 且带 logid", r.text)
    r = client.get("/v1/tts/voices", headers=K)
    expect(r.status_code == 502 and "4100" in r.text,
           "音色列表错误映射为 502", r.text)
    STATE["error"] = False

    print("\n== 配置即测 ==")
    r = client.post(f"/api/admin/providers/{asr_pid}/test", headers=H)
    expect(r.status_code == 200 and r.json()["ok"], "Coze ASR 配置即测通过", r.text)
    r = client.post(f"/api/admin/providers/{tts_pid}/test", headers=H)
    expect(r.status_code == 200 and r.json()["ok"], "Coze TTS 配置即测通过", r.text)
    preview = r.json().get("detail") or {}
    expect(preview.get("audio_mime") == "audio/mpeg"
           and base64.b64decode(preview.get("audio_base64", "")) == b"FAKE-MP3",
           "配置即测返回可试听音频（base64 + MIME）", str(preview)[:200])
    expect(preview.get("audio_filename") == "tts-test.mp3", "试听音频带下载文件名", str(preview)[:200])

    print("\n== Coze 风格对外路径（/v1/audio/*）==")
    # 路由确实注册（OpenAPI 里可见）
    paths = client.get("/openapi.json").json()["paths"]
    for p in ("/v1/audio/speech", "/v1/audio/voices", "/v1/audio/transcriptions",
              "/v1/audio/transcriptions/json"):
        expect(p in paths, f"对外路径 {p} 已注册", str(sorted(paths)))

    # /v1/audio/speech：Coze 字段名 input + response_format=mp3 自动转二进制响应
    r = client.post("/v1/audio/speech", headers=K, json={
        "input": "你好扣子", "response_format": "mp3", "voice_id": "7426720361733046281",
    })
    expect(r.status_code == 200 and r.content == b"FAKE-MP3",
           "/v1/audio/speech 返回二进制音频", r.text[:200])
    expect(r.headers.get("content-type", "").startswith("audio/"),
           "/v1/audio/speech Content-Type 为音频类型", str(r.headers))
    coze_body = json.loads(STATE["tts_calls"][-1].content)
    expect(coze_body["input"] == "你好扣子" and coze_body["response_format"] == "mp3",
           "Coze input 字段与 response_format=mp3 正确透传上游", str(coze_body))

    # /v1/audio/voices
    r = client.get("/v1/audio/voices", headers=K, params={"page_size": 10})
    expect(r.status_code == 200 and r.json()["count"] == 1,
           "/v1/audio/voices 返回音色列表", r.text[:200])

    # /v1/audio/transcriptions（multipart 文件上传，与 Coze 官方一致）
    r = client.post("/v1/audio/transcriptions", headers=K,
                    files={"file": ("hello.wav", tiny_wav(), "audio/wav")})
    expect(r.status_code == 200 and r.json()["text"] == "扣子识别成功",
           "/v1/audio/transcriptions 文件上传识别成功", r.text[:200])

    # /v1/audio/transcriptions/json（JSON base64）
    r = client.post("/v1/audio/transcriptions/json", headers=K, json={
        "audio_base64": base64.b64encode(tiny_wav()).decode(), "filename": "hello.wav",
    })
    expect(r.status_code == 200 and r.json()["status"] == "completed",
           "/v1/audio/transcriptions/json 识别成功", r.text[:200])

    # 旧路径仍可用（向后兼容）
    r = client.post("/v1/tts/synthesize", headers=K, json={"text": "旧路径"})
    expect(r.status_code == 200, "旧路径 /v1/tts/synthesize 仍可用", r.text[:200])
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": base64.b64encode(tiny_wav()).decode(),
    })
    expect(r.status_code == 200 and r.json()["status"] == "completed",
           "旧路径 /v1/asr/transcribe 仍可用", r.text[:200])

    # 调用日志 endpoint 记录真实请求路径
    r = client.get("/api/admin/logs", headers=H, params={"limit": 100})
    endpoints = [row.get("endpoint") for row in r.json().get("items", [])]
    expect("/v1/audio/speech" in endpoints, "调用日志记录 Coze 风格路径", str(endpoints[:20]))

    print("\n== 后台管理端音色列表 ==")
    # 元数据标记能力，前端据此显示「获取音色列表」按钮
    r = client.get("/api/admin/services", headers=H)
    tts_specs = {t["type"]: t for s in r.json()["services"] if s["key"] == "tts"
                 for t in s["provider_types"]}
    expect(tts_specs.get("coze", {}).get("supports_voices") is True,
           "TTS 元数据标记 Coze 支持音色列表", str(tts_specs.get("coze")))
    expect(tts_specs.get("coze", {}).get("voice_field") == "voice_id",
           "TTS 元数据标记默认音色字段为 voice_id")
    expect(tts_specs.get("iflytek", {}).get("supports_voices") is False,
           "讯飞未标记上游音色列表能力")
    expect(tts_specs.get("iflytek", {}).get("voice_field") == "voice",
           "讯飞默认音色字段为 voice")
    expect(len(tts_specs.get("iflytek", {}).get("builtin_voices", [])) == 5,
           "讯飞 5 个内置发音人随元数据下发")

    # 已保存厂商：用库内凭证拉取
    r = client.post(f"/api/admin/providers/{tts_pid}/fetch-voices", headers=H, json={})
    expect(r.status_code == 200 and r.json()["ok"] and r.json()["count"] == 1,
           "管理端从已保存厂商拉取音色成功", r.text[:200])
    expect(r.json()["voices"][0]["id"] == "7426720361733046281"
           and r.json()["voices"][0]["label"] == "柔美女友",
           "音色 id/名称归一映射正确", r.text[:200])
    expect(r.json()["voices"][0]["source"] == "upstream", "Coze 音色标记为上游来源", r.text[:200])
    expect(r.json()["voice_field"] == "voice_id", "返回默认音色字段名", r.text[:200])

    # 草稿配置：带表单里的凭证/设置直接拉取
    r = client.post("/api/admin/providers/draft/fetch-voices", headers=H, json={
        "type": "coze",
        "credentials": {"access_token": "coze-pat-test"},
        "settings": {"base_url": "https://api.coze.cn"},
    })
    expect(r.status_code == 200 and r.json()["ok"] and r.json()["count"] == 1,
           "草稿配置可直接拉取音色（无需先保存）", r.text[:200])

    # 无上游列表接口的厂商：返回内置音色而非报错
    r = client.post("/api/admin/providers/draft/fetch-voices", headers=H, json={
        "type": "iflytek", "credentials": {"app_id": "x", "api_password": "y"},
    })
    expect(r.status_code == 200 and r.json()["ok"] and r.json()["count"] == 5,
           "讯飞草稿返回 5 个内置发音人", r.text[:200])
    expect({v["id"] for v in r.json()["voices"]} == {
        "x4_xiaoyan", "x4_yezi", "aisjiuxu", "aisjinger", "aisbabyxu"},
        "内置发音人 vcn 清单正确", r.text[:200])
    expect(all(v["source"] == "builtin" for v in r.json()["voices"]),
           "内置音色来源标记正确", r.text[:200])

    # 手动添加的音色：合并进列表，且可覆盖同名内置音色
    r = client.post("/api/admin/providers/draft/fetch-voices", headers=H, json={
        "type": "iflytek",
        "settings": {"voices": [
            {"id": "custom_voice_1", "name": "我的音色", "language": "方言"},
            {"id": "x4_xiaoyan", "name": "自定义小燕", "language": "普通话"},
        ]},
    })
    expect(r.status_code == 200 and r.json()["ok"] and r.json()["count"] == 6,
           "手动添加音色合并进列表且按 id 去重", r.text[:200])
    by_id = {v["id"]: v for v in r.json()["voices"]}
    expect(by_id.get("custom_voice_1", {}).get("source") == "custom"
           and by_id.get("custom_voice_1", {}).get("label") == "我的音色",
           "手动音色保留名称与来源", r.text[:200])
    expect(by_id.get("x4_xiaoyan", {}).get("label") == "自定义小燕",
           "手动音色覆盖同名内置音色", r.text[:200])

    # 凭证错误：向上透传上游错误
    r = client.post("/api/admin/providers/draft/fetch-voices", headers=H, json={
        "type": "coze", "credentials": {"access_token": "bad-pat"},
    })
    expect(r.status_code == 200 and r.json()["ok"] is False,
           "草稿凭证错误时返回 ok=false", r.text[:200])

print(f"\n✅ 全部通过：{len(PASSED)} 项")
