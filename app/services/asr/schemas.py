"""ASR 对外接口契约。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ASRRequest(BaseModel):
    # 二选一：本地音频 base64（可带 data: 前缀）或可公开访问的外链
    audio_base64: str | None = None
    audio_url: str | None = None
    filename: str | None = None
    language: str | None = None
    # 音频秒数；不传时标准 WAV 会自动从头部推算，其余格式默认 200
    duration: int | None = None
    provider: str | None = None
    # 讯飞 upload 附加参数（hotWord / roleType / pd / transLanguage ...）
    options: dict[str, Any] = Field(default_factory=dict)
    # True = 网关内轮询到完成后返回全文；False = 只提交，返回 order_id
    wait: bool = True
    poll_interval: float = 2.0
    timeout: float | None = None
    with_raw: bool = False


class ASRSegment(BaseModel):
    text: str
    start_ms: int = 0
    end_ms: int = 0
    speaker: str = ""


class ASRResult(BaseModel):
    request_id: str
    provider: str
    provider_name: str
    order_id: str
    # completed / processing / failed
    status: str
    text: str = ""
    segments: list[ASRSegment] = Field(default_factory=list)
    char_count: int = 0
    cost_ms: int = 0
    message: str = ""
    raw: dict | None = None
