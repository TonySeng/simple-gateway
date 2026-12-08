"""TTS 对外接口：统一 JSON / 二进制音频两种返回形式。

* ``POST /v1/tts/synthesize`` 语音合成（json 返回 base64，binary 直接返回音频）
* ``GET  /v1/tts/types``     支持的厂商类型
"""
from __future__ import annotations

import base64
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.concurrency import effective_max_concurrency, key_concurrency
from app.core.db import get_db
from app.core.deps import allowed_provider_types, api_key_auth, get_client_ip
from app.core.live import live
from app.core.logbody import dump_body
from app.core.models import ApiKey, key_channel
from app.core.usage import record
from app.services.tts.routing import PROVIDER_TYPE_SPECS, _tts_error, route_synthesize, route_voices
from app.services.tts.schemas import TTSRequest, TTSResult

router = APIRouter(prefix="/v1/tts", tags=["TTS"])
# Coze 官方路径风格（对外默认推荐）；与 /v1/tts/* 共用同一套处理逻辑，保留旧路径兼容。
audio_router = APIRouter(prefix="/v1/audio", tags=["TTS · Coze 路径"])


@router.get("/types", summary="支持的 TTS 厂商类型")
def list_types(key: ApiKey = Depends(api_key_auth("tts"))):
    return {
        "types": [
            {
                "type": t.type,
                "label": t.label,
                "description": t.description,
                "fields": [f["name"] for f in t.fields],
            }
            for t in PROVIDER_TYPE_SPECS
        ]
    }


@router.post("/synthesize", response_model=TTSResult, summary="文本转语音")
@audio_router.post("/speech", response_model=TTSResult, summary="文本转语音（Coze 风格路径）")
async def synthesize(
    body: TTSRequest,
    request: Request,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("tts")),
):
    if body.response_format not in ("json", "binary"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="response_format 只能是 json 或 binary")
    t0 = time.monotonic()
    rid = uuid.uuid4().hex
    req_desc = dump_body({
        "text_chars": len(body.text or ""),
        "text_head": (body.text or "")[:200],
        "voice": body.voice or body.vcn or "",
        "aue": body.aue or "", "tte": body.tte or "",
        "provider": body.provider, "response_format": body.response_format,
    })
    max_c = effective_max_concurrency(key)
    if not key_concurrency.try_acquire(key.id, rid, max_c):
        record(
            db, service="tts", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=f"并发请求已达上限（{max_c}）", ip=get_client_ip(request),
            error_type="concurrency_limit", request_body=req_desc,
        )
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"当前 API Key 的并发请求已达上限（{max_c}），请等待部分请求完成后重试",
        )
    live.start(rid, service="tts", endpoint=request.url.path, key_id=key.id, key_name=key.name,
               client_ip=get_client_ip(request), user_agent=request.headers.get("user-agent", ""))
    try:
        params = body.model_dump(exclude={"provider", "response_format", "text"}, exclude_none=True)
        result, cfg = await route_synthesize(
            db, body.text, params, body.provider,
            allowed_provider_types(key, "tts"), key_channel(key, "tts"),
        )
        live.update(rid, provider_name=cfg.name, provider_type=cfg.type, stage="writing")
        out = TTSResult(
            request_id=rid,
            provider=cfg.type,
            provider_name=cfg.name,
            audio_base64=base64.b64encode(result["audio"]).decode("ascii") if body.response_format == "json" else "",
            content_type=result["content_type"],
            bytes=len(result["audio"]),
            cost_ms=int((time.monotonic() - t0) * 1000),
            sid=result.get("sid", ""),
            voice=result.get("voice", ""),
            aue=result.get("aue", ""),
            sample_rate=result.get("sample_rate", 16000),
            chunks=result.get("chunks", 1),
        )
        record(
            db, service="tts", endpoint=request.url.path, key=key, provider=cfg,
            status="success", http_status=200, latency_ms=out.cost_ms,
            char_count=len(body.text or ""), ip=get_client_ip(request),
            request_body=req_desc,
            response_body=dump_body({
                "bytes": out.bytes, "sid": out.sid, "chunks": out.chunks,
                "content_type": out.content_type, "voice": out.voice,
            }),
        )
        if body.response_format == "binary":
            return Response(
                content=result["audio"],
                media_type=out.content_type,
                headers={
                    "X-Request-Id": rid,
                    "X-Provider": cfg.type,
                    "X-Audio-Sample-Rate": str(out.sample_rate),
                },
            )
        return out
    except HTTPException as e:
        record(
            db, service="tts", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e.detail), http_status=e.status_code,
            ip=get_client_ip(request), error_type=getattr(e, "error_type", "") or "",
            request_body=req_desc,
        )
        raise
    except Exception as e:
        record(
            db, service="tts", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e), ip=get_client_ip(request),
            error_type="upstream_error", request_body=req_desc,
        )
        raise _tts_error(f"TTS 调用失败：{e}", "upstream_error")
    finally:
        live.finish(rid)
        key_concurrency.release(key.id, rid)


@router.get("/voices", summary="查询可用音色列表（Coze）")
@audio_router.get("/voices", summary="查询可用音色列表（Coze 风格路径）")
async def voices(
    request: Request,
    provider: Optional[str] = Query(None),
    filter_system_voice: Optional[bool] = Query(None),
    model_type: Optional[str] = Query(None),
    voice_state: Optional[str] = Query(None),
    page_num: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=100),
    with_raw: bool = Query(False),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("tts")),
):
    """与 /v1/tts/synthesize 共用同一套 API Key 与厂商路由，仅返回支持音色列表的厂商。"""
    t0 = time.monotonic()
    req_desc = dump_body({
        "provider": provider, "filter_system_voice": filter_system_voice,
        "model_type": model_type, "voice_state": voice_state,
        "page_num": page_num, "page_size": page_size, "with_raw": with_raw,
    })
    params = {
        "filter_system_voice": filter_system_voice,
        "model_type": model_type,
        "voice_state": voice_state,
        "page_num": page_num,
        "page_size": page_size,
        "with_raw": with_raw,
    }
    try:
        result, cfg = await route_voices(
            db, provider, allowed_provider_types(key, "tts"), key_channel(key, "tts"), params,
        )
        out = {
            "provider": cfg.type,
            "provider_name": cfg.name,
            "count": len(result["voices"]),
            "voices": result["voices"],
            "has_more": result["has_more"],
            "page_num": result["page_num"],
            "page_size": result["page_size"],
            "cost_ms": int((time.monotonic() - t0) * 1000),
            "raw": result.get("raw"),
        }
        record(
            db, service="tts", endpoint=request.url.path, key=key, provider=cfg,
            status="success", http_status=200, latency_ms=out["cost_ms"],
            ip=get_client_ip(request), request_body=req_desc,
            response_body=dump_body({
                "provider": cfg.type, "count": out["count"], "has_more": out["has_more"],
            }),
        )
        return out
    except HTTPException as e:
        record(
            db, service="tts", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e.detail), http_status=e.status_code,
            error_type=getattr(e, "error_type", "") or "", ip=get_client_ip(request),
            request_body=req_desc,
        )
        raise
    except Exception as e:
        record(
            db, service="tts", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e), ip=get_client_ip(request),
            error_type="upstream_error", request_body=req_desc,
        )
        raise _tts_error(f"音色列表查询失败：{e}", "upstream_error")
