"""上游模型能力类型自动推断测试（用真实上游字段形态）。"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_capability_infer.db")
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

from app.services.llm.capability import guess_capability

ok = 0
fail = 0


def expect(cond, label, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  [PASS] {label}")
    else:
        fail += 1
        print(f"  [FAIL] {label} {extra}")


print("== 1. tokenbom: capabilities.mode 显式标记 ==")
cap, hint = guess_capability({
    "id": "gpt-image-2",
    "capabilities": {"mode": "image_generation", "supports_vision": False},
    "architecture": {"input_modalities": ["text"], "output_modalities": ["image"],
                     "modality": "text->image"},
})
expect(cap == "image", "image_generation 推断为 image", cap)
expect("mode" in hint, "hint 标记来源 mode", hint)

cap, _ = guess_capability({"id": "kling-2", "capabilities": {"mode": "video_generation"}})
expect(cap == "video", "video_generation 推断为 video", cap)
cap, _ = guess_capability({"id": "tts-1", "capabilities": {"mode": "tts"}})
expect(cap == "audio", "tts 推断为 audio", cap)
cap, _ = guess_capability({"id": "bge-m3", "capabilities": {"mode": "embedding"}})
expect(cap == "embedding", "embedding 推断为 embedding", cap)
cap, _ = guess_capability({"id": "claude-4.6", "capabilities": {"mode": "chat",
                                                             "supports_vision": True}})
expect(cap == "chat", "chat 标记推断为 chat（即使 supports_vision）", cap)

print("== 2. 输出模态（Openrouter / deepseek 形态）==")
cap, _ = guess_capability({
    "id": "sora-2",
    "architecture": {"output_modalities": ["video"], "modality": "text->video"},
})
expect(cap == "video", "output_modalities=[video] 推断为 video", cap)
cap, _ = guess_capability({"id": "flux-1", "output_modalities": ["image"],
                           "input_modalities": ["text"]})
expect(cap == "image", "顶层 output_modalities=[image] 推断为 image", cap)
cap, hint = guess_capability({
    "id": "deepseek-flash", "input_modalities": ["text", "image"],
    "output_modalities": ["text"],
})
expect(cap == "chat", "视觉输入+文本输出仍是 chat（不能误判为 image）", cap)
cap, _ = guess_capability({
    "id": "gemini-3.1-pro",
    "architecture": {"modality": "text+image->text+image",
                     "output_modalities": ["image", "text"]},
})
expect(cap == "chat", "多模态对话 text+image->text+image 保持 chat", cap)
cap, _ = guess_capability({"id": "whisper-1", "architecture": {"modality": "audio->text"}})
expect(cap == "audio", "audio->text 语音识别归为 audio 能力", cap)
cap, _ = guess_capability({
    "id": "gemini-multimodal",
    "architecture": {"input_modalities": ["text", "image", "audio", "video"],
                     "output_modalities": ["text"]},
})
expect(cap == "chat", "多模态输入含 audio/video 但输出 text，仍是 chat（防误伤）", cap)

print("== 3. 模型名兜底 ==")
for name, want in [
    ("google/gemini-3.1-flash-lite-image", "image"),
    ("dall-e-4", "image"), ("gpt-image-2", "image"),
    ("sora-2-pro", "video"), ("kling-v3", "video"),
    ("whisper-large-v4", "audio"), ("text-embedding-3-large", "embedding"),
    ("glm-5.4", "chat"), ("deepseek-v4-pro", "chat"),
]:
    cap, _ = guess_capability({"id": name})
    expect(cap == want, f"模型名 {name} → {want}", cap)

print("== 4. 边界与兼容 ==")
cap, hint = guess_capability({"id": "plain-model", "owned_by": "vllm"})
expect(cap == "chat" and hint == "默认", "无线索时默认 chat", f"{cap}/{hint}")
cap, _ = guess_capability({"id": "image-to-video-1"})
expect(cap == "video", "image-to-video 优先判为 video（避免误判 image）", cap)
cap, _ = guess_capability(None)
expect(cap == "chat", "非 dict 输入安全降级为 chat", cap)
cap, _ = guess_capability({"name": "named-only-image"})
expect(cap == "image", "只有 name 字段时也能推断", cap)

print("== 5. fetch-models 接口返回推断结果（集成）==")
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services.llm import proxy  # noqa: E402

UPSTREAM = {"data": [
    {"id": "gpt-image-2", "capabilities": {"mode": "image_generation"},
     "architecture": {"output_modalities": ["image"]}},
    {"id": "kling-v3", "architecture": {"output_modalities": ["video"]}},
    {"id": "deepseek-v4", "output_modalities": ["text"], "input_modalities": ["text", "image"]},
    {"id": "plain-chat", "owned_by": "vllm", "max_model_len": 131072},
]}


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json=UPSTREAM)
    return httpx.Response(404, json={"error": {"message": "no route"}})


client = TestClient(app)
with client:
    proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    H = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = client.post("/api/admin/providers", headers=H, json={
        "service": "llm", "type": "openai", "name": "infer-provider",
        "base_url": "http://mock.local/v1", "credentials": {"api_key": "sk-infer"},
    })
    pid = r.json()["id"]
    r = client.post(f"/api/admin/providers/{pid}/fetch-models", headers=H)
    expect(r.status_code == 200, "fetch-models 返回 200", r.text)
    data = r.json()
    expect(data.get("ok") is True, "拉取成功", str(data)[:200])
    got = {m["id"]: m for m in data["models"]}
    expect(got.get("gpt-image-2", {}).get("suggested_capability") == "image",
           "gpt-image-2 建议 image", str(got.get("gpt-image-2")))
    expect(got.get("kling-v3", {}).get("suggested_capability") == "video",
           "kling-v3 建议 video", str(got.get("kling-v3")))
    expect(got.get("deepseek-v4", {}).get("suggested_capability") == "chat",
           "deepseek-v4（视觉输入文本输出）建议 chat")
    expect(got.get("plain-chat", {}).get("suggested_capability") == "chat",
           "无线索模型建议 chat")
    expect("mode" in got.get("gpt-image-2", {}).get("capability_hint", ""),
           "附带推断依据（含 mode 来源）", str(got.get("gpt-image-2")))
    expect(got.get("plain-chat", {}).get("context_window") == 131072,
           "兼容 max_model_len 作为上下文长度")

print(f"\n通过 {ok} / 失败 {fail}")
if fail:
    raise SystemExit(1)
