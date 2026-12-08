"""ASR 服务定义：对外接口、厂商表单元信息、配置即测。"""
from __future__ import annotations

import io
import math
import time
import wave

from sqlalchemy.orm import Session

from app.core.models import Provider
from app.core.registry import ServiceSpec, register_service
from app.services.asr.providers import close_client, wav_duration_seconds
from app.services.asr.routing import PROVIDER_TYPE_SPECS, get_instance, invalidate, missing_credentials
from app.services.asr.router import audio_router, router


def _test_wav(seconds: int = 3) -> bytes:
    """生成 3 秒 16k/16bit 单声道正弦波，避免静音音频被判为空音频。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        frames = bytearray()
        for i in range(16000 * seconds):
            sample = int(8000 * math.sin(2 * math.pi * 220 * i / 16000))
            frames += sample.to_bytes(2, "little", signed=True)
        w.writeframes(bytes(frames))
    return buf.getvalue()


async def test_provider(
    db: Session,
    provider: Provider,
    file_bytes: bytes | None = None,
    mime: str | None = None,
    params: dict | None = None,
) -> dict:
    """用真实凭证创建一次转写订单，验证签名、鉴权与网络连通性。"""
    params = params or {}
    audio = file_bytes or _test_wav()
    filename = params.get("filename") or "gateway-test.wav"
    t0 = time.monotonic()
    try:
        inst = get_instance(provider)
        # 部分本地 ASR（如 faster-whisper）会拒绝无语音的测试音频，
        # 这类厂商可用 check() 提供轻量健康检验证明连通性与凭证有效性。
        checker = getattr(inst, "check", None)
        if callable(checker):
            info = await checker()
            return {
                "ok": True,
                "message": f"连接成功：{info}",
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "detail": {"health": info, "audio_bytes": len(audio)},
            }
        result = await inst.submit(
            audio, filename, params.get("language") or "cn",
            int(params.get("duration") or wav_duration_seconds(audio) or 3), {},
        )
        return {
            "ok": True,
            "message": f"订单创建成功：{result['order_id']}（预计 {result.get('estimate_ms', 0)} ms）",
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "detail": {
                "order_id": result["order_id"],
                "estimate_ms": result.get("estimate_ms", 0),
                "audio_bytes": len(audio),
                "hint": "如需查看转写全文，请用该 orderId 调用 /v1/asr/result",
            },
        }
    except Exception as e:
        return {
            "ok": False,
            "message": str(e),
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "detail": {},
        }


register_service(
    ServiceSpec(
        key="asr",
        label="语音识别 ASR",
        description="对接讯飞录音文件转写（标准版）、讯飞语音听写（流式版，60 秒内短音频）、扣子 Coze "
                    "语音识别与服务端本地部署的 xiaoyou-asr-service（faster-whisper）："
                    "上传音频创建订单，支持网关内轮询返回全文与分句时间戳，"
                    "也可只提交订单后用 orderId 单独查询。",
        endpoints=[
            {"method": "POST", "path": "/v1/audio/transcriptions", "summary": "音频转写（Coze 风格，multipart，默认推荐）"},
            {"method": "POST", "path": "/v1/audio/transcriptions/json", "summary": "音频转写（Coze 风格，JSON base64）"},
            {"method": "POST", "path": "/v1/asr/transcribe", "summary": "音频转写（base64 / URL，兼容旧路径）"},
            {"method": "POST", "path": "/v1/asr/transcribe/file", "summary": "音频转写（文件上传，兼容旧路径）"},
            {"method": "POST", "path": "/v1/asr/result", "summary": "按 orderId 查询转写结果"},
            {"method": "GET", "path": "/v1/asr/result/{order_id}", "summary": "按 orderId 查询转写结果（GET）"},
            {"method": "GET", "path": "/v1/asr/types", "summary": "支持的 ASR 厂商类型"},
        ],
        provider_types=PROVIDER_TYPE_SPECS,
        router=router,
        extra_routers=[audio_router],
        test_provider=test_provider,
        invalidate=invalidate,
        usage_units="字符",
        order=20,
        on_shutdown=close_client,
    )
)

asr_missing_credentials = missing_credentials
