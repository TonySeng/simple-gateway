"""讯飞语音听写（流式版）适配测试（模拟 WebSocket 上游，无需真实凭证）。

运行：.venv\\Scripts\\python.exe -m tests.test_iflytek_dictation
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import uuid
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_iflytek_dictation.db")
for suffix in ("", "-wal", "-shm"):
    try:
        os.remove(DB_PATH + suffix)
    except FileNotFoundError:
        pass
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

os.environ["SG_DATABASE_URL"] = "sqlite:///" + DB_PATH.replace("\\", "/")
os.environ["SG_ADMIN_USERNAME"] = "admin"
os.environ["SG_ADMIN_PASSWORD"] = "Test-Admin-2026!"
os.environ["SG_JWT_SECRET"] = "dictation-test-secret-0123456789-0123456789"
os.environ["SG_FERNET_KEY"] = "8coHn0mS0Xk8mS3m1oQ0K3xH0k1m4r2y6V8b9N1c2Z0="

sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.db import SessionLocal  # noqa: E402
from app.core.models import Provider  # noqa: E402
from app.main import app  # noqa: E402
from app.services.asr import dictation as dmod  # noqa: E402
from app.services.asr import providers as apro  # noqa: E402
from app.services.asr.routing import PROVIDER_CLASSES, PROVIDER_TYPE_SPECS  # noqa: E402

PASSED: list[str] = []
STATE: dict = {"sent": [], "url": "", "error_code": None, "dynamic": False}


def ok(label: str) -> None:
    PASSED.append(label)
    print(f"  [PASS] {label}")


def expect(cond: bool, label: str, detail="") -> None:
    if not cond:
        print(f"  [FAIL] {label} {detail}")
        raise SystemExit(1)
    ok(label)


def tiny_wav(seconds: int = 1, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * (rate * seconds))
    return buf.getvalue()


class FakeWS:
    """模拟讯飞听写 WebSocket：记录发送帧，回放若干结果帧。"""

    def __init__(self, url: str, headers=None):
        STATE["url"] = url
        self.sent: list[dict] = []
        self.recv_count = 0
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send(self, text: str):
        self.sent.append(json.loads(text))
        STATE["sent"] = self.sent

    async def recv(self):
        self.recv_count += 1
        n = self.recv_count
        if STATE["error_code"] is not None:
            return json.dumps({"code": STATE["error_code"], "message": "mock error", "sid": "iat-mock"})
        if n == 1:
            return json.dumps({"code": 0, "sid": "iat-mock", "data": {
                "status": 0,
                "result": {"ws": [{"cw": [{"w": "你好"}]}]},
            }})
        if n == 2:
            piece = {"cw": [{"w": "世界"}]}
            if STATE["dynamic"]:
                return json.dumps({"code": 0, "sid": "iat-mock", "data": {
                    "status": 1,
                    "result": {"pgs": "rpl", "rg": [1, 1], "ws": [piece]},
                }})
            return json.dumps({"code": 0, "sid": "iat-mock", "data": {
                "status": 1, "result": {"ws": [piece]},
            }})
        return json.dumps({"code": 0, "sid": "iat-mock", "data": {
            "status": 2, "result": {"ws": [{"cw": [{"w": "。"}]}]},
        }})

    async def close(self, code=1000, reason=""):
        self.closed = True


def make_provider(dynamic=False, rate=16000) -> Provider:
    db = SessionLocal()
    try:
        row = Provider(
            service="asr", type="iflytek_dictation", name=f"mock 听写 {uuid.uuid4().hex[:8]}",
            is_enabled=True, is_default=True,
            settings={
                "ws_url": "wss://iat-api.xfyun.cn/v2/iat",
                "sample_rate": rate, "frame_bytes": "4000", "frame_interval": "0",
                "dwa": "wpgs" if dynamic else "",
            },
        )
        from app.core.providers import set_credentials
        set_credentials(row, {"app_id": "mockapp", "api_key": "mockkey", "api_secret": "mocksecret"})
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    finally:
        db.close()


def run_checks():
    from app.core.db import init_db
    init_db()

    print("\n== 签名与认证 ==")
    from app.services.tts.sign import build_auth_url
    url = build_auth_url(
        "wss://iat-api.xfyun.cn/v2/iat", "167261fdf5d2a3efd54b39a7a395578d",
        "OWVmNmVlZWRiMmFjNGU1MWRmODVlZmFm", date="Wed, 10 Jul 2019 07:35:43 GMT",
    )
    expect("authorization=" in url and "host=iat-api.xfyun.cn" in url,
           "听写握手 URL 带 host/date/authorization", url[:160])

    print("\n== 音频归一化 ==")
    wav = tiny_wav(1)
    decoded = dmod.decode_wav_pcm(wav)
    expect(decoded is not None and decoded[1] == 16000, "WAV 解析为 16k pcm")
    expect(len(decoded[0]) == 16000 * 2, "16bit 单声道字节数正确", str(len(decoded[0])))
    expect(dmod.decode_wav_pcm(b"not a wav") is None, "非 WAV 返回 None（按裸 pcm 处理）")
    expect(dmod.decode_wav_pcm(tiny_wav(1, rate=44100))[1] == 16000, "44.1k WAV 重采样到 16k")
    expect(dmod.pcm_seconds(16000 * 2, 16000) == 1.0, "pcm 时长换算正确")
    frames = dmod.frame_audio(b"\x00\x00" * 5000, 4000)
    expect(len(frames) == 3 and len(frames[0]) == 4000, "音频按帧切分正确", str([len(x) for x in frames]))

    print("\n== 结果拼接 ==")
    segs: list[dict] = []
    expect(dmod.result_text({"data": {"result": {"ws": [{"cw": [{"w": "你好"}]}]}}}, False, segs) == "你好",
           "普通模式拼接 cw.w")
    segs2: list[dict] = []
    dmod.result_text({"data": {"result": {"ws": [{"cw": [{"w": "旧"}]}]}}}, True, segs2)
    dmod.result_text({"data": {"result": {"pgs": "rpl", "rg": [1, 1], "ws": [{"cw": [{"w": "新"}]}]}}},
                     True, segs2)
    expect("".join(s["text"] for s in segs2) == "新", "动态修正 rpl 替换历史片段")

    print("\n== Provider 端到端（模拟上游）==")
    apro.ws_connect = FakeWS
    STATE["dynamic"] = False
    STATE["error_code"] = None
    inst = apro.IflytekDictationASRProvider(make_provider())
    result = __import__("asyncio").run(inst.submit(wav, "t.wav", "cn", 1, {}))
    expect(result["status"] == 4 and result["text"] == "你好世界。", "分帧发送与流式文本拼接",
           repr(result["text"]))
    expect(result["order_id"].startswith("iflydict-"), "生成 iflydict- 前缀 order_id")
    expect(STATE["sent"][0]["common"]["app_id"] == "mockapp", "首帧带 common.app_id")
    expect(STATE["sent"][0]["business"]["language"] == "cn", "首帧 business 使用请求语种")
    expect(STATE["sent"][0]["data"]["status"] == 0, "首帧 status=0")
    expect(all(s["data"]["format"] == "audio/L16;rate=16000" for s in STATE["sent"] if "format" in s["data"]),
           "每帧 format 携带采样率")
    expect(STATE["sent"][-1]["data"]["status"] == 2, "末帧 status=2")
    expect("authorization=" in STATE["url"], "握手 URL 带鉴权参数")
    queried = __import__("asyncio").run(inst.query(result["order_id"], "transfer"))
    expect(queried["text"] == result["text"] and queried["status"] == 4, "order_id 查询结果一致")

    print("\n== 动态修正 ==")
    STATE["dynamic"] = True
    inst2 = apro.IflytekDictationASRProvider(make_provider(dynamic=True))
    result2 = __import__("asyncio").run(inst2.submit(wav, "t.wav", "cn", 1, {}))
    expect(STATE["sent"][0]["business"].get("dwa") == "wpgs", "开启动态修正时 business.dwa=wpgs")
    expect(result2["text"] == "世界。", "动态修正应用替换结果", repr(result2["text"]))

    print("\n== 错误映射 ==")
    STATE["dynamic"] = False
    STATE["error_code"] = 11200
    inst3 = apro.IflytekDictationASRProvider(make_provider())
    try:
        __import__("asyncio").run(inst3.submit(wav, "t.wav", "cn", 1, {}))
        expect(False, "上游错误应抛出异常")
    except RuntimeError as e:
        expect("11200" in str(e) and "未授权" in str(e) or "上限" in str(e),
               "错误码映射带修复提示", str(e))

    print("\n== 超时长拒绝 ==")
    STATE["error_code"] = None
    long_wav = tiny_wav(61)
    try:
        __import__("asyncio").run(inst3.submit(long_wav, "long.wav", "cn", 61, {}))
        expect(False, "超过 60 秒应拒绝")
    except ValueError as e:
        expect("60 秒" in str(e), "超长音频给出明确提示", str(e))

    print("\n== 类型注册 ==")
    expect("iflytek_dictation" in PROVIDER_CLASSES, "厂商类已注册")
    expect(any(t.type == "iflytek_dictation" for t in PROVIDER_TYPE_SPECS), "厂商类型元数据已注册")

    print("\n== 对外接口 ==")
    with TestClient(app) as client:
        login = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
        expect(login.status_code == 200, "后台登录成功")
        ah = {"Authorization": f"Bearer {login.json()['access_token']}"}
        key_resp = client.post("/api/admin/keys", headers=ah, json={
            "name": "dictation-key", "allowed_services": ["asr"],
        })
        expect(key_resp.status_code == 201, "创建 API Key", key_resp.text[:200])
        kh = {"Authorization": f"Bearer {key_resp.json()['key']}"}
        types = client.get("/v1/asr/types", headers=kh)
        expect(types.status_code == 200 and "iflytek_dictation" in
               [t["type"] for t in types.json()["types"]], "ASR 类型接口列出语音听写", types.text[:200])
        admin_types = client.get("/api/admin/provider-types", headers=ah, params={"service": "asr"})
        if admin_types.status_code == 200:
            type_names = [t["type"] for t in (admin_types.json().get("types") or admin_types.json())]
            expect("iflytek_dictation" in type_names, "后台厂商类型接口列出语音听写", str(type_names)[:200])

    print(f"\n总计 {len(PASSED)} 项通过")


if __name__ == "__main__":
    run_checks()
