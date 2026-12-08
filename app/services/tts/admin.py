"""TTS 服务专属管理接口：从上游拉取音色列表，供后台配置时选择默认音色。

与 LLM 的 ``fetch-models`` 同构，通过 ``ServiceSpec.admin_routers`` 挂载，
无需在管理后台硬编码任何厂商逻辑。
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import get_current_admin
from app.core.models import Provider
from app.core.providers import set_credentials
from app.services.tts.routing import PROVIDER_CLASSES, get_instance, provider_type_spec

fetch_router = APIRouter(prefix="/api/admin/providers", tags=["TTS 音色"])


class FetchedVoice(BaseModel):
    model_config = {"protected_namespaces": ()}

    id: str
    label: str = ""
    language: str = ""
    model_type: str = ""
    voice_state: str = ""
    is_system_voice: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class FetchVoicesResult(BaseModel):
    ok: bool
    message: str = ""
    voices: list[FetchedVoice] = Field(default_factory=list)
    count: int = 0
    has_more: bool = False
    page_num: int = 1
    page_size: int = 100
    voice_field: str = ""


class FetchVoicesRequest(BaseModel):
    """草稿配置（新建、尚未保存）时可直接带凭证拉取，避免先保存才能选音色。"""

    model_config = {"protected_namespaces": ()}

    type: Optional[str] = None
    credentials: Optional[dict[str, Any]] = None
    settings: Optional[dict[str, Any]] = None
    page_num: int = Field(1, ge=1)
    page_size: int = Field(100, ge=1, le=200)
    model_type: Optional[str] = None
    voice_state: Optional[str] = None


def _voice_row(item: dict) -> FetchedVoice:
    """统一不同厂商的音色字段：id 取 voice_id/id，展示名取 name/label。"""
    row = dict(item)
    vid = str(row.get("voice_id") or row.get("id") or "")
    label = str(row.get("name") or row.get("label") or vid)
    extra = {k: v for k, v in row.items()
             if k not in {"voice_id", "id", "name", "label", "language", "language_name",
                          "model_type", "voice_state", "is_system_voice"}}
    return FetchedVoice(
        id=vid,
        label=label,
        language=str(row.get("language_name") or row.get("language") or ""),
        model_type=str(row.get("model_type") or ""),
        voice_state=str(row.get("voice_state") or ""),
        is_system_voice=bool(row.get("is_system_voice")),
        extra=extra,
    )


@fetch_router.post("/{provider_id}/fetch-voices", response_model=FetchVoicesResult,
                   summary="从上游拉取音色列表（支持草稿配置）")
async def fetch_voices(
    provider_id: str,
    payload: FetchVoicesRequest | None = None,
    db: Session = Depends(get_db),
    admin: str = Depends(get_current_admin),
):
    payload = payload or FetchVoicesRequest()
    provider = db.query(Provider).filter(Provider.id == provider_id).first()
    draft = provider is None or provider_id.lower() in ("draft", "new", "_draft")

    if draft:
        type_name = str(payload.type or "")
        spec = provider_type_spec(type_name)
        if not spec:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"未知的 TTS 厂商类型：{type_name}")
        provider = Provider(
            id="draft-" + type_name,
            service="tts",
            type=type_name,
            name="draft",
            settings=dict(payload.settings or {}),
        )
        if payload.credentials:
            set_credentials(provider, payload.credentials)
    else:
        if provider.service != "tts":
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="TTS 供应商不存在")
        type_name = provider.type
        spec = provider_type_spec(type_name)

    cls = PROVIDER_CLASSES.get(type_name)
    if not cls or not getattr(cls, "supports_voices", False) or not hasattr(cls, "list_voices"):
        return FetchVoicesResult(
            ok=False,
            message=f"{spec.label if spec else type_name} 不支持从上游拉取音色列表，请手动填写默认音色",
            voice_field=spec.voice_field if spec else "",
        )

    params: dict[str, Any] = {
        "page_num": payload.page_num,
        "page_size": payload.page_size,
    }
    if payload.model_type:
        params["model_type"] = payload.model_type
    if payload.voice_state:
        params["voice_state"] = payload.voice_state

    try:
        # 草稿实例不进全局缓存（避免污染已保存厂商的实例）
        inst = provider if not draft else cls(provider)
        if draft:
            result = await inst.list_voices(params)
        else:
            result = await get_instance(provider).list_voices(params)
    except Exception as e:
        return FetchVoicesResult(
            ok=False, message=f"拉取音色失败：{e}",
            voice_field=spec.voice_field if spec else "",
        )

    voices = [_voice_row(v) for v in (result.get("voices") or []) if isinstance(v, dict)]
    return FetchVoicesResult(
        ok=True,
        message=f"获取到 {len(voices)} 个音色",
        voices=voices,
        count=len(voices),
        has_more=bool(result.get("has_more")),
        page_num=int(result.get("page_num") or payload.page_num),
        page_size=int(result.get("page_size") or payload.page_size),
        voice_field=spec.voice_field if spec else "",
    )
