"""TTS 服务定义：对外接口、厂商表单元信息、配置即测。"""
from __future__ import annotations

import time

from sqlalchemy.orm import Session

from app.core.models import Provider
from app.core.registry import ServiceSpec, register_service
from app.services.tts.admin import fetch_router
from app.services.tts.providers import close_coze_client
from app.services.tts.routing import PROVIDER_TYPE_SPECS, get_instance, invalidate, missing_credentials
from app.services.tts.router import audio_router, router

_TEST_TEXT = "您好，这是语音合成连通性测试。"


async def test_provider(
    db: Session,
    provider: Provider,
    file_bytes: bytes | None = None,
    mime: str | None = None,
    params: dict | None = None,
) -> dict:
    """用已保存的真实凭证合成一小段音频，验证握手鉴权与网络连通性。"""
    params = params or {}
    text = str(params.get("text") or _TEST_TEXT)[:2000]
    t0 = time.monotonic()
    try:
        inst = get_instance(provider)  # 必填凭证校验放在 try 内
        result = await inst.synthesize(text, {
            "voice": params.get("voice"), "aue": params.get("aue"),
        })
        audio = result["audio"]
        return {
            "ok": True,
            "message": f"合成成功，{len(audio)} 字节 / {result.get('chunks', 1)} 段",
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "detail": {
                "audio_bytes": len(audio),
                "content_type": result.get("content_type", ""),
                "voice": result.get("voice", ""),
                "sid": result.get("sid", ""),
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
        key="tts",
        label="语音合成 TTS",
        description="对接讯飞在线语音合成（流式版）与扣子 Coze 语音合成：支持发音人、语速音量音高、"
                    "情感与超长文本自动分段；Coze 额外支持音色列表查询。",
        endpoints=[
            {"method": "POST", "path": "/v1/audio/speech", "summary": "文本转语音（Coze 风格，默认推荐）"},
            {"method": "GET", "path": "/v1/audio/voices", "summary": "查询可用音色列表（Coze，默认推荐）"},
            {"method": "POST", "path": "/v1/tts/synthesize", "summary": "文本转语音（兼容旧路径）"},
            {"method": "GET", "path": "/v1/tts/voices", "summary": "查询可用音色列表（兼容旧路径）"},
            {"method": "GET", "path": "/v1/tts/types", "summary": "支持的 TTS 厂商类型"},
        ],
        provider_types=PROVIDER_TYPE_SPECS,
        router=router,
        extra_routers=[audio_router],
        admin_routers=[fetch_router],
        test_provider=test_provider,
        invalidate=invalidate,
        usage_units="字符",
        order=30,
        on_shutdown=close_coze_client,
    )
)

tts_missing_credentials = missing_credentials
