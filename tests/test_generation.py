"""生成类模型接口测试：文生图 / 文生视频 / 任务查询 / 能力隔离 / 计费 / 错误格式。

运行：.venv\\Scripts\\python.exe -m tests.test_generation
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "test_generation.db")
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
os.environ["SG_API_KEY_MAX_CONCURRENCY"] = "0"  # 并发测试单独设 key 级

sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.models import Model  # noqa: E402
from app.core.providers import provider_settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.llm import generation, proxy  # noqa: E402

PASSED: list[str] = []


def expect(cond: bool, label: str, detail="") -> None:
    if not cond:
        print(f"  [FAIL] {label} {detail}")
        raise SystemExit(1)
    PASSED.append(label)
    print(f"  [PASS] {label}")


# =====================================================================
# 1. 纯模块：能力判定 / 出站路径 / 计费
# =====================================================================
print("\n== 纯模块：出站路径与计费 ==")


class FakeProvider:
    def __init__(self, base_url="http://mock.local/v1", settings=None, api_key="sk-test"):
        self.base_url = base_url
        self.settings = settings or {}
        self._api_key = api_key

    # provider_settings / get_credentials 直接读属性，这里用真实函数验证


# 用真实 ORM 对象验证 _build_outbound
p = Model.__new__(Model)  # placeholder，仅用于类型无关的出站构造
from app.core.models import Provider  # noqa: E402

pr = Provider(id="p1", service="llm", type="openai", name="p1",
              base_url="http://mock.local/v1", credentials_enc=None,
              settings={"image_path": "custom/images", "headers": {"X-Org": "abc"}})
from app.core.providers import set_credentials  # noqa: E402

set_credentials(pr, {"api_key": "sk-xyz"})
m_image = Model(id="m1", provider_id="p1", name="img-1", provider_model="upstream-img",
                capability="image", unit_price=0.2)

url, headers, body = generation._build_outbound(
    pr, m_image, generation.IMAGE_GENERATIONS, {"model": "img-1", "prompt": "cat", "n": 2}
)
expect(url == "http://mock.local/v1/custom/images", "厂商自定义 image_path 生效", url)
expect(headers.get("Authorization") == "Bearer sk-xyz", "出站携带 Bearer 鉴权")
expect(headers.get("X-Org") == "abc", "额外请求头透传")
expect(body["model"] == "upstream-img", "出站 model 替换为 provider_model")
expect(body["prompt"] == "cat", "prompt 原样透传")

# 默认路径
pr2 = Provider(id="p2", service="llm", type="openai", name="p2",
               base_url="http://mock.local/v1", settings={})
url2, _, _ = generation._build_outbound(
    pr2, m_image, generation.IMAGE_GENERATIONS, {"model": "img-1", "prompt": "x"}
)
expect(url2 == "http://mock.local/v1/images/generations", "缺省路径为 images/generations", url2)

# 任务查询路径模板
url3, headers3, body3 = generation._build_outbound(
    pr2, m_image, generation.VIDEO_TASK_QUERY, {}, task_id="task-abc"
)
expect(url3 == "http://mock.local/v1/videos/task-abc", "任务查询路径占位符替换", url3)
expect(body3 is None, "GET 查询无请求体")

# 计费数量
expect(generation._billable_count(generation.IMAGE_GENERATIONS, {}, {"data": [{}, {}, {}]}) == 3,
       "文生图按返回张数计费")
expect(generation._billable_count(generation.VIDEO_GENERATIONS, {"n": 2}, {}) == 2,
       "文生视频按 n 计费")
expect(generation._billable_count(generation.VIDEO_TASK_QUERY, {}, {}) == 0,
       "任务查询不计费")
expect(generation._billable_count(generation.IMAGE_GENERATIONS, {"n": "bad"}, {}) == 1,
       "非法 n 回退为 1")

# prompt 提取
texts = generation._prompt_texts({"prompt": "一只猫", "negative_prompt": "模糊", "input": ["a", "b"]})
expect("一只猫" in texts and "模糊" in texts and "a" in texts, "生成请求文本提取")

# =====================================================================
# 2. 全链路：文生图 / 文生视频 / 任务查询
# =====================================================================
print("\n== 全链路准备 ==")
STATE = {"image_status": 200, "video_status": 200, "calls": [], "fail": False}


async def _handler(request: httpx.Request) -> httpx.Response:
    STATE["calls"].append((request.method, str(request.url), dict(request.headers)))
    if STATE["fail"]:
        return httpx.Response(500, json={"error": {"message": "boom"}})
    path = request.url.path
    if path.endswith("images/generations") or path.endswith("custom/images"):
        return httpx.Response(200, json={
            "created": 123, "data": [{"url": "http://img/1.png"}, {"url": "http://img/2.png"}],
        })
    if path.endswith("videos/generations"):
        return httpx.Response(200, json={"id": "task-1", "status": "queued"})
    if "/videos/" in path and path.rstrip("/").split("/")[-1].startswith("task"):
        return httpx.Response(200, json={"id": "task-1", "status": "succeeded",
                                         "video_url": "http://v/1.mp4"})
    return httpx.Response(404, json={"error": {"message": "no route"}})


client = TestClient(app)
with client:
    proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    r = client.post("/api/admin/login", json={"username": "admin", "password": "Test-Admin-2026!"})
    expect(r.status_code == 200, "管理员登录", r.text)
    H = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = client.post("/api/admin/providers", headers=H, json={
        "service": "llm", "type": "openai", "name": "gen-provider",
        "base_url": "http://mock.local/v1", "credentials": {"api_key": "sk-gen"},
    })
    expect(r.status_code == 201, "创建生成类厂商", r.text)
    pid = r.json()["id"]

    # 三个能力各建一个模型
    for name, cap, price in [("img-1", "image", 0.2), ("vid-1", "video", 1.0)]:
        r = client.post("/api/admin/models", headers=H, json={
            "provider_id": pid, "name": name, "provider_model": f"up-{name}",
            "capability": cap, "unit_price": price,
        })
        expect(r.status_code == 201, f"创建 {cap} 模型", r.text)

    # 默认 chat 模型
    client.post("/api/admin/models", headers=H, json={
        "provider_id": pid, "name": "chat-1", "provider_model": "up-chat",
    })

    r = client.post("/api/admin/keys", headers=H, json={
        "name": "gen-key", "allowed_services": ["llm"],
    })
    expect(r.status_code == 201, "创建生成类 Key", r.text)
    KH = {"Authorization": f"Bearer {r.json()['key']}"}

    # ---- 2.1 文生图成功 ----
    print("\n== 文生图 ==")
    r = client.post("/v1/images/generations", headers=KH, json={
        "model": "img-1", "prompt": "a cat", "n": 2, "size": "1024x1024",
    })
    expect(r.status_code == 200, "文生图返回 200", r.text[:200])
    expect(len(r.json()["data"]) == 2, "响应原样透传（2 张图）")
    expect(any("images/generations" in c[1] for c in STATE["calls"]), "打到上游文生图路径")
    last_headers = STATE["calls"][-1][2]
    expect(last_headers.get("authorization") == "Bearer sk-gen", "上游鉴权正确")

    # 计费核对：2 张 × 0.2 = 0.4
    logs = client.get("/api/admin/logs?model=img-1&page_size=3", headers=H).json()
    expect(logs["total"] >= 1, "文生图调用落库", str(logs["total"]))
    expect(abs(logs["items"][0]["cost"] - 0.4) < 1e-8, "按张计费 0.4",
           str(logs["items"][0].get("cost")))
    expect(logs["items"][0]["mode"] == "image", "日志 mode=image")

    # ---- 2.2 文生视频成功 ----
    print("\n== 文生视频 ==")
    r = client.post("/v1/videos/generations", headers=KH, json={
        "model": "vid-1", "prompt": "a dog running", "seconds": 5,
    })
    expect(r.status_code == 200, "文生视频返回 200", r.text[:200])
    expect(r.json().get("status") == "queued", "视频任务响应透传")
    expect(any("videos/generations" in c[1] for c in STATE["calls"]), "打到上游视频路径")

    # ---- 2.3 视频任务查询 ----
    print("\n== 视频任务查询 ==")
    r = client.get("/v1/videos/task-1?model=vid-1", headers=KH)
    expect(r.status_code == 200, "任务查询返回 200", r.text[:200])
    expect(r.json().get("status") == "succeeded", "任务查询结果透传")
    expect(any("/videos/task-1" in c[1] for c in STATE["calls"]), "打到上游任务查询路径")

    # ---- 2.4 能力隔离 ----
    print("\n== 能力隔离 ==")
    r = client.post("/v1/images/generations", headers=KH, json={
        "model": "chat-1", "prompt": "x",
    })
    expect(r.status_code == 404, "文生图端点拒绝 chat 模型", r.text[:200])
    expect("对话" in r.json()["error"]["message"], "错误提示含实际能力类型",
           r.text[:200])
    expect(r.json()["error"]["type"] == "model_not_found", "错误格式与 chat 一致")

    r = client.post("/v1/videos/generations", headers=KH, json={
        "model": "img-1", "prompt": "x",
    })
    expect(r.status_code == 404, "文生视频端点拒绝 image 模型", r.text[:200])

    # ---- 2.5 缺 model / 非 JSON ----
    print("\n== 参数校验 ==")
    r = client.post("/v1/images/generations", headers=KH, json={"prompt": "x"})
    expect(r.status_code == 400, "缺少 model 返回 400", r.text[:200])
    expect(r.json()["error"]["type"] == "invalid_request", "缺参错误类型一致")

    r = client.post("/v1/images/generations", headers={**KH, "Content-Type": "application/json"},
                    content=b"not-json")
    expect(r.status_code == 400, "非法 JSON 返回 400", r.text[:200])

    # ---- 2.6 鉴权 ----
    print("\n== 鉴权 ==")
    r = client.post("/v1/images/generations", json={"model": "img-1", "prompt": "x"})
    expect(r.status_code == 401, "无 Key 返回 401", r.text[:200])

    # ---- 2.7 上游错误透传 ----
    print("\n== 上游错误 ==")
    STATE["fail"] = True
    r = client.post("/v1/images/generations", headers=KH, json={
        "model": "img-1", "prompt": "x",
    })
    STATE["fail"] = False
    expect(r.status_code == 500, "上游 500 透传为 500", r.text[:200])
    expect(r.json()["error"]["type"] == "upstream_status", "上游错误归因正确", r.text[:200])

    # ---- 2.8 模型列表带 capability ----
    print("\n== 模型列表 ==")
    r = client.get("/v1/models", headers=KH)
    expect(r.status_code == 200, "模型列表 200")
    by_name = {m["id"]: m for m in r.json()["data"]}
    expect(by_name.get("img-1", {}).get("capability") == "image", "模型列表含 capability")
    expect(by_name.get("chat-1", {}).get("capability") == "chat", "chat 模型默认 capability")

    # ---- 2.9 管理接口读写新字段 ----
    print("\n== 管理接口 ==")
    r = client.get("/api/admin/models?provider_id=" + pid, headers=H)
    img = [m for m in r.json() if m["name"] == "img-1"][0]
    expect(img["capability"] == "image" and abs(img["unit_price"] - 0.2) < 1e-8,
           "管理接口返回 capability/unit_price", str(img))
    r = client.put("/api/admin/models/" + img["id"], headers=H, json={"unit_price": 0.5})
    expect(abs(r.json()["unit_price"] - 0.5) < 1e-8, "更新 unit_price", r.text[:200])

    # ---- 2.10 并发限制对生成接口生效 ----
    print("\n== 生成接口并发限制 ==")
    r = client.post("/api/admin/keys", headers=H, json={
        "name": "gen-conc-key", "allowed_services": ["llm"], "max_concurrency": 1,
    })
    CKH = {"Authorization": f"Bearer {r.json()['key']}"}

    import threading
    import time

    STATE["delay"] = 0.5
    # 用一个带延迟的 handler 临时替换
    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.6)
        return httpx.Response(200, json={"data": [{"url": "http://img/x.png"}]})

    proxy._client = httpx.AsyncClient(transport=httpx.MockTransport(_slow_handler))
    results: dict[int, object] = {}
    threads = []

    def call(idx):
        try:
            results[idx] = client.post("/v1/images/generations", headers=CKH,
                                       json={"model": "img-1", "prompt": "x"})
        except Exception as e:  # noqa: BLE001
            results[idx] = e

    for i in range(2):
        t = threading.Thread(target=call, args=(i,))
        t.start()
        threads.append(t)
        time.sleep(0.1)
    for t in threads:
        t.join()
    statuses = sorted(r.status_code if hasattr(r, "status_code") else -1 for r in results.values())
    expect(statuses == [200, 429], "生成接口并发 1：1 成功 + 1 限流", str(statuses))
    limited = [r for r in results.values() if hasattr(r, "status_code") and r.status_code == 429]
    expect(limited[0].json()["error"]["type"] == "concurrency_limit", "生成接口限流错误格式一致")

print(f"\n全部通过：{len(PASSED)} 项")
