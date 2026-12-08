#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TTS 语音合成中转服务 · Python 调用示例

依赖： pip install requests

用法：
    export SG_BASE_URL=http://127.0.0.1:8020
    export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
    python demo_tts.py "你好，欢迎使用语音网关" out.wav

说明：
    - API Key 在管理后台「API Key 管理」中创建，需勾选 tts 服务权限。
    - provider 留空则按「默认标记 → 降级权重 → 优先级」自动路由并自动降级。
      生产可用类型：iflytek（在线合成，发音人如 xiaoyan）、coze（音色 ID + 情感指令）。
    - response_format=json（默认）返回 audio_base64；=binary 直接返回音频字节流。
    - aue：raw=pcm、lame=mp3、opus=ogg_opus；Coze 用 audio_format 同名字段。
    - 长文本自动按语义边界切段合成后拼接，无需自己分段。
"""
import base64
import os
import sys

try:
    import requests
except ImportError:
    print("缺少依赖，请先执行： pip install requests")
    sys.exit(1)

BASE_URL = os.getenv("SG_BASE_URL", "http://127.0.0.1:8020").rstrip("/")
API_KEY = os.getenv("SG_API_KEY", "").strip()
HEADERS = {"Authorization": f"Bearer {API_KEY}"}


def _handle(r):
    if r.status_code != 200:
        try:
            detail = r.json().get("detail", r.text)
        except Exception:
            detail = r.text
        raise RuntimeError(f"调用失败 HTTP {r.status_code}: {detail}")
    return r.json()


def synthesize_json(text, provider=None, voice=None, aue="raw", **extra):
    """返回 JSON（含 audio_base64 与元信息）。"""
    payload = {"text": text, "aue": aue, **extra}
    if provider:
        payload["provider"] = provider
    if voice:
        payload["voice"] = voice
    r = requests.post(
        f"{BASE_URL}/v1/tts/synthesize",
        headers={**HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=180,
    )
    return _handle(r)


def synthesize_binary(text, out_path, provider=None, aue="lame", **extra):
    """直接下载音频字节流到文件。"""
    payload = {"text": text, "aue": aue, "response_format": "binary", **extra}
    if provider:
        payload["provider"] = provider
    r = requests.post(
        f"{BASE_URL}/v1/tts/synthesize",
        headers={**HEADERS, "Content-Type": "application/json"},
        json=payload, timeout=180,
    )
    if r.status_code != 200:
        raise RuntimeError(f"调用失败 HTTP {r.status_code}: {r.text[:400]}")
    with open(out_path, "wb") as f:
        f.write(r.content)
    return {
        "bytes": len(r.content),
        "content_type": r.headers.get("content-type"),
        "sid": r.headers.get("x-tts-sid") or "",
    }


def list_voices(provider=None, model_type=None, page_size=100):
    """查询可用音色列表（仅支持该能力的厂商，如 Coze）。"""
    params = {"page_size": page_size}
    if provider:
        params["provider"] = provider
    if model_type:
        params["model_type"] = model_type
    r = requests.get(f"{BASE_URL}/v1/tts/voices", headers=HEADERS, params=params, timeout=60)
    return _handle(r)


def list_types():
    r = requests.get(f"{BASE_URL}/v1/tts/types", headers=HEADERS, timeout=30)
    return _handle(r)


def main():
    if not API_KEY:
        print("请先设置环境变量 SG_API_KEY（在管理后台创建并勾选 tts）")
        sys.exit(1)
    text = sys.argv[1] if len(sys.argv) > 1 else "你好，欢迎使用语音网关"
    out = sys.argv[2] if len(sys.argv) > 2 else "out.wav"
    provider = os.getenv("SG_TTS_PROVIDER") or None

    print("== 支持的厂商类型 ==")
    try:
        print([t["type"] for t in list_types().get("types", [])])
    except Exception as e:
        print("（跳过：", e, "）")

    print("\n== 返回 JSON（audio_base64）==")
    r = synthesize_json(text, provider=provider, voice="xiaoyan", aue="raw")
    print({k: r.get(k) for k in ("provider_name", "provider", "content_type", "bytes", "voice", "chunks", "cost_ms")})
    if r.get("audio_base64"):
        with open(out, "wb") as f:
            f.write(base64.b64decode(r["audio_base64"]))
        print(f"已保存音频：{out}")

    print("\n== 直接下载字节流（mp3）==")
    print(synthesize_binary(text, "out.mp3", provider=provider, aue="lame"))

    print("\n== 查询音色列表（Coze）==")
    try:
        v = list_voices(provider=provider or "coze")
        print("count:", v.get("count"), "has_more:", v.get("has_more"))
        for item in (v.get("voices") or [])[:5]:
            print(" ", item.get("voice_id"), item.get("voice_name") or item.get("name"))
    except Exception as e:
        print("（该厂商不支持音色列表或查询失败：", e, "）")


if __name__ == "__main__":
    main()
