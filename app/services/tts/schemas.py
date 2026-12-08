"""TTS 对外接口契约。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, model_validator

# Coze 原生 response_format 表示音频编码；网关原生语义是 json/binary。
# 命中这些值时自动转成 binary 响应 + audio_format，方便 Coze 客户端直连。
COZE_AUDIO_FORMATS = {"mp3", "wav", "pcm", "ogg_opus", "opus", "flac", "aac", "m4a"}


class TTSRequest(BaseModel):
    text: str
    # Coze /v1/audio/speech 用 input 表示文本；model 仅兼容忽略
    input: str | None = None
    model: str | None = None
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

    @model_validator(mode="before")
    @classmethod
    def _coze_compat(cls, values):
        """兼容 Coze /v1/audio/speech 的字段名与 response_format 语义。"""
        if not isinstance(values, dict):
            return values
        values = dict(values)
        if not values.get("text") and values.get("input"):
            values["text"] = values["input"]
        rf = values.get("response_format")
        if isinstance(rf, str) and rf.lower() in COZE_AUDIO_FORMATS:
            values.setdefault("audio_format", "ogg_opus" if rf.lower() == "opus" else rf.lower())
            values["response_format"] = "binary"
        return values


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
