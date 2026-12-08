"""ASR / TTS 服务接入测试（无需真实讯飞凭证）。

运行：.venv\\Scripts\\python.exe -m tests.test_asr_tts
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
DB_PATH = os.path.join(ROOT, "data", "test_asr_tts.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except FileNotFoundError:
        pass
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

os.environ["SG_DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
os.environ["SG_ADMIN_USERNAME"] = "admin"
os.environ["SG_ADMIN_PASSWORD"] = "Test-Admin-2026!"
os.environ["SG_JWT_SECRET"] = "test-secret-0123456789-0123456789-0123"
os.environ["SG_FERNET_KEY"] = "8coHn0mS0Xk8mS3m1oQ0K3xH0k1m4r2y6V8b9N1c2Z0="

sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.models import RequestLog  # noqa: E402
from app.main import app  # noqa: E402
from app.services.asr import providers as asr_providers  # noqa: E402
from app.services.asr.sign import signa as asr_signa  # noqa: E402
from app.services.tts import providers as tts_providers  # noqa: E402
from app.services.tts.sign import build_auth_url  # noqa: E402

PASSED: list[str] = []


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
        w.writeframes(b"".join(struct.pack("<h", 500) for _ in range(16000)))
    return buf.getvalue()


ORDER_RESULT = json.dumps({
    "lattice": [{
        "json_1best": json.dumps({
            "st": {
                "bg": "0", "ed": "1200", "rl": "0",
                "rt": [
                    {"ws": [{"cw": [{"w": "你好"}]}, {"cw": [{"w": "，"}]}]},
                    {"ws": [{"cw": [{"w": "世界"}]}]},
                ],
            }
        })
    }]
})


def asr_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/upload"):
        expect(request.headers.get("content-type") == "application/octet-stream",
               "ASR 上传使用 application/octet-stream", request.headers.get("content-type"))
        return httpx.Response(200, json={
            "code": "000000", "descInfo": "success",
            "content": {"orderId": "ORDER-TEST-1", "taskEstimateTime": 100},
        })
    if request.url.path.endswith("/getResult"):
        params = request.url.params
        expect(params.get("orderId") == "ORDER-TEST-1", "getResult 携带 orderId", str(params))
        return httpx.Response(200, json={
            "code": "000000", "descInfo": "success",
            "content": {
                "orderInfo": {"status": 4, "failType": 0, "orderId": "ORDER-TEST-1"},
                "orderResult": ORDER_RESULT,
                "taskEstimateTime": 0,
            },
        })
    return httpx.Response(404, json={"error": "unexpected"})


class FakeWS:
    def __init__(self, sink: dict):
        self.sink = sink
        self.frames = iter([
            json.dumps({"code": 0, "message": "success", "sid": "tts-sid-1",
                        "data": {"audio": base64.b64encode(b"\x01\x02\x03").decode(),
                                 "ced": "1", "status": 1}}),
            json.dumps({"code": 0, "message": "success", "sid": "tts-sid-1",
                        "data": {"audio": base64.b64encode(b"\x04\x05\x06").decode(),
                                 "ced": "2", "status": 2}}),
        ])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, msg):
        self.sink["payloads"].append(json.loads(msg))

    async def recv(self):
        return next(self.frames)

    async def close(self, code=1000, reason=""):
        self.sink["closed"].append(code)


WS_SINK: dict = {"payloads": [], "closed": [], "urls": []}


def fake_ws_connect(url, headers=None):
    WS_SINK["urls"].append((url, headers))
    return FakeWS(WS_SINK)


# ---------- 纯函数签名 ----------
print("\n== 签名 ==")
expect(
    asr_signa("595f23df", "d9f4aa7ea6d94faca62cd88a28fd5234", "1512041814")
    == "IrrzsJeOFk1NGfJHW6SkHUoN9CU=",
    "ASR signa 与讯飞文档示例一致",
)
auth_url = build_auth_url(
    "wss://tts-api.xfyun.cn/v2/tts", "keyxxxxxxxx8ee279348519exxxxxxxx",
    "secretxxxxxxxx2df7900c09xxxxxxxx", "Thu, 01 Aug 2019 01:53:21 GMT",
)
expect("authorization=" in auth_url and "host=tts-api.xfyun.cn" in auth_url,
       "TTS 握手 URL 含 host/date/authorization", auth_url[:120])
decoded_auth = base64.b64decode(auth_url.split("authorization=")[1].split("&")[0]).decode()
expect('headers="host date request-line"' in decoded_auth and "hmac-sha256" in decoded_auth,
       "TTS authorization 参与签名头正确", decoded_auth)
expect(
    len(s := tts_providers.split_text("你好，这是一段用于测试切分的文本。" * 2000, "utf-8", 120)) > 1
    and all(len(c.encode("utf-8")) <= 120 for c in s),
    "TTS 长文本按字节上限切分",
)
expect(asr_providers.wav_duration_seconds(tiny_wav()) == 1, "ASR WAV 时长推算正确")

# ---------- 端到端 ----------
client = TestClient(app)
with client:
    asr_providers._client = httpx.AsyncClient(transport=httpx.MockTransport(asr_handler))
    tts_providers.ws_connect = fake_ws_connect

    print("\n== 服务注册 ==")
    r = client.get("/health")
    expect(r.status_code == 200 and {"asr", "tts"}.issubset(set(r.json()["services"])),
           "health 暴露 asr/tts", r.text)
    r = client.get("/api/admin/config")
    keys = [s["key"] for s in r.json()["services"]]
    expect("asr" in keys and "tts" in keys, "管理端服务元信息含 asr/tts", str(keys))

    print("\n== 管理员与厂商配置 ==")
    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    expect(r.status_code == 200, "管理员登录成功", r.text)
    H = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "asr", "type": "iflytek", "name": "xfyun-asr",
        "credentials": {"app_id": "asr-app", "secret_key": "asr-secret"},
        "is_default": True,
    })
    expect(r.status_code == 201, "新建讯飞 ASR 厂商成功", r.text)
    asr_pid = r.json()["id"]

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "tts", "type": "iflytek", "name": "xfyun-tts",
        "credentials": {"app_id": "tts-app", "api_password": "pw"},
        "is_default": True,
    })
    expect(r.status_code == 201, "新建讯飞 TTS 厂商成功", r.text)
    tts_pid = r.json()["id"]

    r = client.post("/api/admin/keys", headers=H, json={
        "name": "asr-tts-key", "allowed_services": ["asr", "tts"],
    })
    expect(r.status_code == 201, "创建授权 ASR/TTS 的 Key 成功", r.text)
    K = {"Authorization": f"Bearer {r.json()['key']}"}

    print("\n== 配置即测 ==")
    r = client.post(f"/api/admin/providers/{asr_pid}/test", headers=H)
    expect(r.status_code == 200 and r.json()["ok"], "ASR 配置即测通过", r.text)
    r = client.post(f"/api/admin/providers/{tts_pid}/test", headers=H)
    expect(r.status_code == 200 and r.json()["ok"], "TTS 配置即测通过", r.text)

    print("\n== ASR 接口 ==")
    r = client.get("/v1/asr/types", headers=K)
    expect(r.status_code == 200 and r.json()["types"][0]["type"] == "iflytek",
           "ASR 类型列表可用", r.text)
    audio_b64 = base64.b64encode(tiny_wav()).decode()
    r = client.post("/v1/asr/transcribe", headers=K, json={
        "audio_base64": audio_b64, "filename": "test.wav",
        "wait": True, "poll_interval": 0.01, "timeout": 5,
    })
    expect(r.status_code == 200 and r.json()["status"] == "completed",
           "ASR 转写轮询到完成", r.text)
    expect(r.json()["text"] == "你好，世界" and r.json()["char_count"] == 5,
           "ASR 全文与字数解析正确", r.text)
    expect(r.json()["segments"][0]["start_ms"] == 0 and r.json()["segments"][0]["speaker"] == "0",
           "ASR 分句时间戳/角色解析正确", r.text)
    order_id = r.json()["order_id"]

    r = client.post("/v1/asr/result", headers=K, json={"order_id": order_id})
    expect(r.status_code == 200 and r.json()["text"] == "你好，世界",
           "ASR 按 orderId 查询结果可用", r.text)
    r = client.get(f"/v1/asr/result/{order_id}", headers=K)
    expect(r.status_code == 200, "ASR GET 结果接口可用", r.text)

    print("\n== TTS 接口 ==")
    r = client.get("/v1/tts/types", headers=K)
    expect(r.status_code == 200 and r.json()["types"][0]["type"] == "iflytek",
           "TTS 类型列表可用", r.text)
    r = client.post("/v1/tts/synthesize", headers=K, json={"text": "你好世界"})
    expect(r.status_code == 200, "TTS 合成接口返回 200", r.text)
    expect(base64.b64decode(r.json()["audio_base64"]) == b"\x01\x02\x03\x04\x05\x06",
           "TTS 音频分片按序拼接", r.text[:200])
    expect(r.json()["bytes"] == 6 and r.json()["chunks"] == 1 and r.json()["sid"] == "tts-sid-1",
           "TTS 元信息正确", r.text[:200])
    payload = WS_SINK["payloads"][-1]
    expect(payload["data"]["status"] == 2 and payload["common"]["app_id"] == "tts-app",
           "TTS 请求 status=2 且携带 app_id", str(payload)[:200])
    expect(payload["business"]["vcn"] == "xiaoyan" and payload["business"]["aue"] == "raw",
           "TTS business 默认参数正确", str(payload["business"]))
    expect(WS_SINK["urls"][-1][1] == {"x-api-key": "pw"},
           "x-api-key 模式使用请求头鉴权", str(WS_SINK["urls"][-1][1]))

    r = client.post("/v1/tts/synthesize", headers=K, json={
        "text": "二进制测试", "response_format": "binary",
    })
    expect(r.status_code == 200 and r.content == b"\x01\x02\x03\x04\x05\x06",
           "TTS binary 模式直接返回音频字节", str(r.status_code))
    expect(r.headers.get("content-type", "").startswith("audio/pcm"),
           "TTS binary 响应 Content-Type 正确", r.headers.get("content-type", ""))

    r = client.post("/v1/tts/synthesize", headers=K, json={"text": "   "})
    expect(r.status_code == 400, "空文本被 400 拦截", r.text)

    print("\n== 统一日志 ==")
    from app.core.db import SessionLocal
    with SessionLocal() as db:
        counts = {
            svc: db.query(RequestLog).filter(RequestLog.service == svc).count()
            for svc in ("asr", "tts")
        }
    expect(counts["asr"] >= 3 and counts["tts"] >= 3,
           "ASR/TTS 调用均写入统一日志", str(counts))

print(f"\n✅ 全部通过：{len(PASSED)} 项")
