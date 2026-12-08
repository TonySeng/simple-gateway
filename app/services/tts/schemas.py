"""TTS 对外接口契约。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class TTSRequest(BaseModel):
    text: str
    # voice 与 vcn 等价；其余字段覆盖厂商配置中的默认值
    voice: str | None = None
    vcn: str | None = None
    aue: str | None = None
    auf: str | None = None
    speed: int | None = None
    volume: int | None = None
    pitch: int | None = None
    bgs: int | None = None
    tte: str | None = None
    reg: str | None = None
    rdn: str | None = None
    ttp: str | None = None
    chunk_bytes: int | None = Field(default=None, ge=100, le=7800)
    # Coze 扩展字段（可选，不影响讯飞等既有厂商）
    voice_id: str | None = None
    audio_format: str | None = None       # wav / pcm / mp3 / ogg_opus
    speed_ratio: float | None = None      # Coze 语速倍率 0.2~3
    sample_rate: int | None = None        # 8000/16000/24000/44100/48000 ...
    loudness_rate: int | None = None      # -50~100
    emotion: str | None = None
    emotion_scale: float | None = None
    context_texts: str | None = None
    provider: str | None = None
    # json = 返回 base64；binary = 直接返回音频字节流
    response_format: str = "json"


class TTSResult(BaseModel):
    request_id: str
    provider: str
    provider_name: str
    audio_base64: str = ""
    content_type: str
    bytes: int = 0
    cost_ms: int = 0
    sid: str = ""
    voice: str = ""
    aue: str = ""
    sample_rate: int = 16000
    chunks: int = 1
