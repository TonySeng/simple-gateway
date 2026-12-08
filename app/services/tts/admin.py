"""TTS 服务专属管理接口：从上游拉取音色列表，供后台配置时选择默认音色。

与 LLM 的 ``fetch-models`` 同构，通过 ``ServiceSpec.admin_routers`` 挂载，
无需在管理后台硬编码任何厂商逻辑。
"""
from __future__ import annotations

import json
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
    # builtin = 厂商内置；custom = 后台手动添加；upstream = 上游接口实时拉取
    source: str = ""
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
                          "model_type", "voice_state", "is_system_voice", "source"}}
    return FetchedVoice(
        id=vid,
        label=label,
        language=str(row.get("language_name") or row.get("language") or ""),
        model_type=str(row.get("model_type") or ""),
        voice_state=str(row.get("voice_state") or ""),
        is_system_voice=bool(row.get("is_system_voice")),
        source=str(row.get("source") or ""),
        extra=extra,
    )


def _custom_voices(settings: dict[str, Any] | None) -> list[dict[str, Any]]:
    """解析后台手动添加的音色：兼容 JSON 数组字符串与 {"voices": [...]} 包装。"""
    raw = (settings or {}).get("voices") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return []
    if isinstance(raw, dict):
        raw = raw.get("voices") or []
    if not isinstance(raw, list):
        return []
    return [v for v in raw if isinstance(v, dict) and (v.get("id") or v.get("voice_id"))]


def _merge_voices(primary: list[FetchedVoice], secondary: list[FetchedVoice]) -> list[FetchedVoice]:
    """按 id 去重；primary 优先，保留其展示名称。"""
    merged: dict[str, FetchedVoice] = {}
    for v in secondary:
        if v.id:
            merged[v.id] = v
    for v in primary:
        if v.id:
            merged[v.id] = v
    return list(merged.values())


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

    voice_field = spec.voice_field if spec else ""
    label = spec.label if spec else type_name
    settings = dict(provider.settings or {}) if not draft else dict(payload.settings or {})

    # 本地音色：内置（厂商官方清单）+ 手动添加（settings.voices），自定义可覆盖同名内置
    local = _merge_voices(
        [_voice_row({**v, "source": "custom"}) for v in _custom_voices(settings)],
        [_voice_row({**v, "source": "builtin"}) for v in (spec.builtin_voices if spec else [])],
    )

    # 上游音色：仅对支持 listVoice 的厂商（如 Coze）实时拉取；失败不影响本地音色展示
    upstream: list[FetchedVoice] = []
    has_more = False
    page_num = payload.page_num
    page_size = payload.page_size
    upstream_err = ""
    cls = PROVIDER_CLASSES.get(type_name)
    if cls and getattr(cls, "supports_voices", False) and hasattr(cls, "list_voices"):
        params: dict[str, Any] = {"page_num": payload.page_num, "page_size": payload.page_size}
        if payload.model_type:
            params["model_type"] = payload.model_type
        if payload.voice_state:
            params["voice_state"] = payload.voice_state
        try:
            # 草稿实例不进全局缓存（避免污染已保存厂商的实例）
            inst = cls(provider) if draft else get_instance(provider)
            result = await inst.list_voices(params)
            upstream = [_voice_row({**v, "source": "upstream"})
                        for v in (result.get("voices") or []) if isinstance(v, dict)]
            has_more = bool(result.get("has_more"))
            page_num = int(result.get("page_num") or payload.page_num)
            page_size = int(result.get("page_size") or payload.page_size)
        except Exception as e:
            upstream_err = f"上游拉取失败：{e}"

    voices = _merge_voices(local, upstream)
    if not voices:
        return FetchVoicesResult(
            ok=False,
            message=upstream_err or f"{label} 暂无内置音色，请通过「手动添加音色」录入",
            voice_field=voice_field,
        )

    counts = {s: sum(1 for v in voices if v.source == s) for s in ("builtin", "custom", "upstream")}
    message = (f"获取到 {len(voices)} 个音色"
               f"（内置 {counts['builtin']} · 手动 {counts['custom']} · 上游 {counts['upstream']}）")
    if upstream_err:
        message += "；" + upstream_err
    return FetchVoicesResult(
        ok=True,
        message=message,
        voices=voices,
        count=len(voices),
        has_more=has_more,
        page_num=page_num,
        page_size=page_size,
        voice_field=voice_field,
    )
