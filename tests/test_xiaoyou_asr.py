"""小友本地 ASR（xiaoyou-asr-service）接入测试（模拟上游，无需真实服务）。

运行：.venv\\Scripts\\python.exe -m tests.test_xiaoyou_asr
"""
from __future__ import annotations

import base64
import io
import os
import struct
import sys
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_xiaoyou_asr.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except FileNotFoundError:
        pass
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

os.environ["SG_DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
os.environ["SG_ADMIN_USERNAME"] = "admin"
os.environ["SG_ADMIN_PASSWORD"] = "Test-Admin-2026!"
os.environ["SG_JWT_SECRET"] = "xiaoyou-test-secret-0123456789-0123456"
os.environ["SG_FERNET_KEY"] = "8coHn0mS0Xk8mS3m1oQ0K3xH0k1m4r2y6V8b9N1c2Z0="

sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.asr import providers as asr_providers  # noqa: E402

PASSED: list[str] = []
STATE: dict = {"health_calls": 0, "transcribe_calls": [], "mode": "ok"}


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


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    authed = request.headers.get("x-api-key") == "xy-secret-test"
    if path.endswith("/asr/health"):
        STATE["health_calls"] += 1
        if not authed:
            return httpx.Response(401, json={"code": 401, "message": "无效的内部调用密钥", "data": None})
        return httpx.Response(200, json={
            "code": 0, "message": "ok",
            "data": {"service": "asr-service", "version": "1.0.0", "model_size": "small",
                     "device": "cpu", "compute_type": "int8", "model_loaded": True, "port": 51002},
        })
    if path.endswith("/asr/transcribe"):
        STATE["transcribe_calls"].append(request)
        if not authed:
            return httpx.Response(401, json={"code": 401, "message": "无效的内部调用密钥", "data": None})
        if STATE["mode"] == "error":
            return httpx.Response(200, json={"code": 400, "message": "转写失败：未识别到语音内容", "data": None})
        if STATE["mode"] == "nonjson":
            return httpx.Response(200, text="not json")
        return httpx.Response(200, json={
            "code": 0, "message": "ok",
            "data": {
                "text": "你好欢迎使用本地语音识别",
                "segments": [{"start": 0.0, "end": 2.5, "text": "你好欢迎使用本地语音识别"}],
                "language": "zh", "duration_sec": 2.5, "model": "small",
            },
        })
    return httpx.Response(404, json={"detail": "Not Found"})


client = TestClient(app)
with client:
    asr_providers._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    print("\n== 元数据与鉴权 ==")
    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    expect(r.status_code == 200, "管理员登录成功", r.text)
    H = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.get("/api/admin/services", headers=H)
    types = [t["type"] for s in r.json()["services"] if s["key"] == "asr" for t in s["provider_types"]]
    expect("xiaoyou" in types, "ASR 厂商元数据含 xiaoyou", str(types))
    xy_spec = next(t for s in r.json()["services"] if s["key"] == "asr"
                   for t in s["provider_types"] if t["type"] == "xiaoyou")
    expect([f["name"] for f in xy_spec["fields"]] == ["api_key"], "xiaoyou 凭证字段为 api_key")

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "asr", "type": "xiaoyou", "name": "local-whisper",
        "credentials": {"api_key": "xy-secret-test"},
        "settings": {"base_url": "http://asr-service:51002", "timeout_sec": 300},
        "is_default": True,
    })
    expect(r.status_code == 201, "创建 xiaoyou ASR 厂商成功", r.text)
    pid = r.json()["id"]

    r = client.post("/api/admin/keys", headers=H, json={
        "name": "xy-key", "allowed_services": ["asr"],
    })
    expect(r.status_code == 201, "创建授权 Key 成功", r.text)
    K = {"Authorization": f"Bearer {r.json()['key']}"}

    print("\n== 配置即测（health） ==")
    before = STATE["health_calls"]
    r = client.post(f"/api/admin/providers/{pid}/test", headers=H)
    expect(r.status_code == 200 and r.json()["ok"], "配置即测通过", r.text)
    expect(STATE["health_calls"] == before + 1, "配置即测调用 /asr/health", r.text)
    expect("small" in r.json()["message"], "健康检查回显模型信息", r.text)
    expect(len(STATE["transcribe_calls"]) == 0, "配置即测不消耗转写", r.text)

    print("\n== 统一转写接口 ==")
    audio_b64 = base64.b64encode(tiny_wav()).decode()
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": audio_b64, "filename": "hello.wav", "wait": True,
    })
    expect(r.status_code == 200 and r.json()["status"] == "completed", "同步转写映射为 completed", r.text)
    expect(r.json()["text"] == "你好欢迎使用本地语音识别", "data.text 映射为统一全文", r.text)
    order_id = r.json()["order_id"]
    expect(order_id.startswith("xyasr-"), "生成 xyasr- 前缀 order_id", order_id)
    expect(len(r.json().get("segments") or []) == 1, "分句结果透传", r.text)
    seg = r.json()["segments"][0]
    expect(seg["start_ms"] == 0 and seg["end_ms"] == 2500, "秒级时间戳转换为毫秒", str(seg))

    req = STATE["transcribe_calls"][-1]
    expect(req.headers.get("x-api-key") == "xy-secret-test", "上游携带 x-api-key", str(req.headers))
    expect(b'name="file"' in req.content, "multipart 使用 file 字段", str(req.headers))
    expect(req.url.path == "/asr/transcribe", "上游路径为 /asr/transcribe", str(req.url))

    r = client.post("/v1/asr/result", headers=K, json={"order_id": order_id})
    expect(r.status_code == 200 and r.json()["text"] == "你好欢迎使用本地语音识别",
           "按 order_id 查询结果可用", r.text)

    r = client.post("/v1/audio/transcriptions", headers=K, files={"file": ("hello.wav", tiny_wav(), "audio/wav")})
    expect(r.status_code == 200 and r.json()["status"] == "completed",
           "Coze 风格路径 /v1/audio/transcriptions 可用", r.text)

    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": audio_b64, "wait": False,
    })
    expect(r.status_code == 200 and r.json()["status"] == "processing",
           "wait=false 返回 processing 与 order_id", r.text)
    r2 = client.post("/v1/asr/result", headers=K, json={"order_id": r.json()["order_id"]})
    expect(r2.status_code == 200 and r2.json()["text"] == "你好欢迎使用本地语音识别",
           "wait=false 后查询结果一致", r2.text)

    print("\n== 异常路径 ==")
    STATE["mode"] = "error"
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": audio_b64, "wait": True,
    })
    expect(r.status_code == 502, "上游 code!=0 映射为 502", r.text)
    expect("未识别到语音内容" in r.text, "上游错误消息透传", r.text)

    STATE["mode"] = "nonjson"
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": audio_b64, "wait": True,
    })
    expect(r.status_code == 502 and "非 JSON" in r.text, "非 JSON 响应有明确报错", r.text)
    STATE["mode"] = "ok"

    print(f"\n✅ 全部通过：{len(PASSED)} 项")
