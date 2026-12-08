#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ASR 语音识别中转服务 · Python 调用示例

依赖： pip install requests

用法：
    export SG_BASE_URL=http://127.0.0.1:8020
    export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
    python demo_asr.py ./speech.wav

说明：
    - API Key 在管理后台「API Key 管理」中创建，需勾选 asr 服务权限。
    - provider 留空则按「默认标记 → 降级权重 → 优先级」自动路由并自动降级。
      生产可用类型：iflytek（录音文件转写，5 小时内）、
      iflytek_dictation（语音听写，60 秒内短音频）、coze（同步识别，≤10MB）。
    - 默认 wait=true：网关内轮询到完成后一次性返回全文与分句时间戳。
      wait=false 只建单，返回 order_id，之后用 query_result() 查询。
    - 语音听写 / Coze 是同步识别，结果在网关进程内短期缓存；
      录音文件转写的讯飞订单保留 72 小时、最多查 100 次。
"""
import base64
import os
import sys
import time

try:
    import requests
except ImportError:
    print("缺少依赖，请先执行： pip install requests")
    sys.exit(1)

BASE_URL = os.getenv("SG_BASE_URL", "http://127.0.0.1:8020").rstrip("/")
API_KEY = os.getenv("SG_API_KEY", "").strip()
HEADERS = {"Authorization": f"Bearer {API_KEY}"}


def _handle(r):
    """统一处理返回：非 2xx 时抛出可读错误。"""
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except Exception:
            detail = r.text
        raise RuntimeError(f"调用失败 HTTP {r.status_code}: {detail}")
    return r.json()


def transcribe_file(path, provider=None, language=None, wait=True,
                    poll_interval=2.0, timeout=120, with_raw=False):
    """方式一（推荐）：文件上传。适合本地音频文件。"""
    with open(path, "rb") as f:
        files = {"file": (os.path.basename(path), f.read(), "application/octet-stream")}
    data = {
        "wait": str(wait).lower(),
        "poll_interval": str(poll_interval),
        "with_raw": str(with_raw).lower(),
    }
    if provider:
        data["provider"] = provider
    if language:
        data["language"] = language
    if timeout:
        data["timeout"] = str(timeout)
    r = requests.post(
        f"{BASE_URL}/v1/audio/transcriptions",
        headers=HEADERS, files=files, data=data, timeout=timeout or 180,
    )
    return _handle(r)


def transcribe_base64(path, provider=None, wait=True, timeout=120):
    """方式二：base64 JSON。适合音频已在内存/数据库中的场景。"""
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    payload = {
        "audio_base64": b64,
        "filename": os.path.basename(path),
        "wait": wait,
        "timeout": timeout,
    }
    if provider:
        payload["provider"] = provider
    r = requests.post(
        f"{BASE_URL}/v1/audio/transcriptions/json",
        headers={**HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=timeout or 180,
    )
    return _handle(r)


def transcribe_url(url, provider=None, wait=True, timeout=120):
    """方式三：外链音频 URL（需网关可公开访问）。"""
    payload = {"audio_url": url, "wait": wait, "timeout": timeout}
    if provider:
        payload["provider"] = provider
    r = requests.post(
        f"{BASE_URL}/v1/audio/transcriptions/json",
        headers={**HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=timeout or 180,
    )
    return _handle(r)


def query_result(order_id):
    """wait=false 建单后查询；processing 表示还在转写，隔几秒再查。"""
    r = requests.post(
        f"{BASE_URL}/v1/asr/result",
        headers={**HEADERS, "Content-Type": "application/json"},
        json={"order_id": order_id}, timeout=60,
    )
    return _handle(r)


def wait_order(order_id, interval=2, max_wait=180):
    """轮询直到 completed / failed。"""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        result = query_result(order_id)
        if result.get("status") != "processing":
            return result
        time.sleep(interval)
    raise TimeoutError(f"订单 {order_id} 超过 {max_wait}s 仍未完成")


def list_types():
    """查看当前启用的 ASR 厂商类型。"""
    r = requests.get(f"{BASE_URL}/v1/asr/types", headers=HEADERS, timeout=30)
    return _handle(r)


def _show(result):
    print(f"provider : {result.get('provider_name')} ({result.get('provider')})")
    print(f"status   : {result.get('status')}")
    print(f"order_id : {result.get('order_id')}")
    print(f"chars    : {result.get('char_count')}  cost_ms={result.get('cost_ms')}")
    print("text     :", result.get("text"))
    for seg in result.get("segments") or []:
        print(f"  [{seg.get('start_ms')}-{seg.get('end_ms')}] "
              f"spk={seg.get('speaker')}  {seg.get('text')}")


def main():
    if not API_KEY:
        print("请先设置环境变量 SG_API_KEY（在管理后台「API Key 管理」中创建并勾选 asr）")
        sys.exit(1)
    audio = sys.argv[1] if len(sys.argv) > 1 else None
    provider = os.getenv("SG_ASR_PROVIDER") or None

    print("== 支持的厂商类型 ==")
    try:
        print([t["type"] for t in list_types().get("types", [])])
    except Exception as e:
        print("（跳过：", e, "）")

    if not audio:
        print("\n用法： python demo_asr.py <音频文件>")
        print("      SG_ASR_PROVIDER=iflytek_dictation python demo_asr.py short.wav")
        return

    print("\n== 方式一：文件上传 + 网关内轮询（默认 wait=true）==")
    _show(transcribe_file(audio, provider=provider))

    print("\n== 方式二：只建单（wait=false）+ 之后查询 ==")
    pending = transcribe_file(audio, provider=provider, wait=False)
    print("提交返回：", {k: pending.get(k) for k in ("status", "order_id")})
    if pending.get("status") == "processing":
        time.sleep(2)
        _show(wait_order(pending["order_id"]))


if __name__ == "__main__":
    main()
