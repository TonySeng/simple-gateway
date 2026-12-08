"""ASR 对外接口：统一格式，屏蔽讯飞两步式（上传 + 轮询）细节。

* ``POST /v1/asr/transcribe``       JSON（base64 / URL），可选择网关内等待完成
* ``POST /v1/asr/transcribe/file``  文件上传，行为同上
* ``POST /v1/asr/result``           按 order_id 单独查询结果
* ``GET  /v1/asr/result/{order_id}`` 同上（query 参数版）
* ``GET  /v1/asr/types``            支持的厂商类型
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.core.concurrency import effective_max_concurrency, key_concurrency
from app.core.db import get_db
from app.core.deps import allowed_provider_types, api_key_auth, get_client_ip
from app.core.live import live
from app.core.logbody import dump_body
from app.core.models import ApiKey, key_channel
from app.core.usage import record
from app.services.asr.providers import get_client, wav_duration_seconds
from app.services.asr.routing import (
    PROVIDER_TYPE_SPECS,
    _audio_error,
    get_instance,
    route_query,
    route_submit,
)
from app.services.asr.schemas import ASRRequest, ASRResult, ASRSegment

router = APIRouter(prefix="/v1/asr", tags=["ASR"])
# Coze 官方路径风格（对外默认推荐）；与 /v1/asr/* 共用处理逻辑，保留旧路径兼容。
audio_router = APIRouter(prefix="/v1/audio", tags=["ASR · Coze 路径"])

MAX_AUDIO_BYTES = 500 * 1024 * 1024  # 讯飞限制 500M


def _decode_base64(s: str) -> bytes:
    s = (s or "").strip()
    if s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    return base64.b64decode(s)


async def _fetch_audio(url: str) -> bytes:
    resp = await get_client().get(url, timeout=20)
    resp.raise_for_status()
    data = resp.content
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError("音频超过 500M 上限")
    return data


def _result(
    request_id: str,
    cfg,
    order_id: str,
    data: dict,
    state: str,
    message: str,
    cost_ms: int,
    with_raw: bool = False,
) -> ASRResult:
    text = data.get("text") or ""
    segments = [ASRSegment(**s) for s in (data.get("segments") or [])]
    return ASRResult(
        request_id=request_id,
        provider=cfg.type,
        provider_name=cfg.name,
        order_id=order_id,
        status=state,
        text=text,
        segments=segments,
        char_count=len(text),
        cost_ms=cost_ms,
        message=message,
        raw=data.get("raw") if with_raw else None,
    )


@router.get("/types", summary="支持的 ASR 厂商类型")
def list_types(key: ApiKey = Depends(api_key_auth("asr"))):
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


@router.post("/transcribe", response_model=ASRResult, summary="音频转写（JSON）")
@audio_router.post("/transcriptions/json", response_model=ASRResult,
                   summary="音频转写（Coze 风格路径，JSON base64）")
async def transcribe(
    body: ASRRequest,
    request: Request,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("asr")),
):
    if not body.audio_base64 and not body.audio_url:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="请提供 audio_base64 或 audio_url")
    req_desc = dump_body({
        "provider": body.provider, "language": body.language, "duration": body.duration,
        "options": body.options, "wait": body.wait, "poll_interval": body.poll_interval,
        "timeout": body.timeout, "filename": body.filename or "",
        "audio_url": body.audio_url or "",
        "audio_base64_chars": len(body.audio_base64 or ""),
    })
    t0 = time.monotonic()
    try:
        if body.audio_url:
            audio = await _fetch_audio(body.audio_url)
        else:
            audio = _decode_base64(body.audio_base64)
            if len(audio) > MAX_AUDIO_BYTES:
                raise ValueError("音频超过 500M 上限")
    except Exception as e:
        record(
            db, service="asr", endpoint=request.url.path, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=f"音频解析失败: {e}", ip=get_client_ip(request),
            error_type="invalid_request", request_body=req_desc,
        )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"音频解析失败：{e}")

    return await _execute(
        db, key, audio, body.filename, body.language, body.duration, body.options,
        body.provider, body.wait, body.poll_interval, body.timeout, body.with_raw,
        request.url.path, get_client_ip(request), t0, req_desc,
        request.headers.get("user-agent", ""),
    )


@router.post("/transcribe/file", response_model=ASRResult, summary="音频转写（文件上传）")
@audio_router.post("/transcriptions", response_model=ASRResult,
                   summary="音频转写（Coze 风格路径，multipart 文件上传）")
async def transcribe_file(
    request: Request,
    file: UploadFile = File(...),
    provider: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    duration: Optional[int] = Form(None),
    options: str = Form("{}"),
    wait: bool = Form(True),
    poll_interval: float = Form(2.0),
    timeout: Optional[float] = Form(None),
    with_raw: bool = Form(False),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("asr")),
):
    try:
        opts = json.loads(options or "{}")
    except Exception:
        opts = {}
    audio = await file.read()
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="音频超过 500M 上限")
    req_desc = dump_body({
        "provider": provider, "language": language, "duration": duration,
        "options": opts, "wait": wait, "poll_interval": poll_interval,
        "timeout": timeout, "filename": file.filename or "", "bytes": len(audio),
    })
    t0 = time.monotonic()
    return await _execute(
        db, key, audio, file.filename, language, duration, opts,
        provider, wait, poll_interval, timeout, with_raw,
        request.url.path, get_client_ip(request), t0, req_desc,
        request.headers.get("user-agent", ""),
    )


async def _execute(
    db, key, audio, filename, language, duration, options, provider_hint,
    wait, poll_interval, timeout_s, with_raw, endpoint, ip, t0, req_desc, user_agent,
) -> ASRResult:
    rid = uuid.uuid4().hex
    interval = min(60.0, max(0.2, float(poll_interval or 2.0)))
    deadline = float(timeout_s) if timeout_s and timeout_s > 0 else 120.0
    deadline = min(3600.0, max(1.0, deadline))
    max_c = effective_max_concurrency(key)
    if not key_concurrency.try_acquire(key.id, rid, max_c):
        record(
            db, service="asr", endpoint=endpoint, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=f"并发请求已达上限（{max_c}）", ip=ip,
            error_type="concurrency_limit", request_body=req_desc,
        )
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"当前 API Key 的并发请求已达上限（{max_c}），请等待部分请求完成后重试",
        )
    live.start(rid, service="asr", endpoint=endpoint, key_id=key.id, key_name=key.name,
               client_ip=ip, user_agent=user_agent)
    try:
        allowed = allowed_provider_types(key, "asr")
        channel = key_channel(key, "asr")
        actual_duration = int(duration or wav_duration_seconds(audio) or 200)
        submit, cfg = await route_submit(
            db, audio, filename or "audio.wav", language or "cn",
            actual_duration, options, provider_hint, allowed, channel,
        )
        order_id = submit["order_id"]
        live.update(rid, provider_name=cfg.name, provider_type=cfg.type, stage="polling" if wait else "submitted")

        if not wait:
            out = _result(rid, cfg, order_id, submit, "processing",
                          "订单已提交，请用 order_id 查询结果", int((time.monotonic() - t0) * 1000), with_raw)
            record(
                db, service="asr", endpoint=endpoint, key=key, provider=cfg,
                status="success", http_status=200, latency_ms=out.cost_ms, ip=ip,
                request_body=req_desc, response_body=dump_body({
                    "order_id": order_id, "status": out.status,
                    "estimate_ms": submit.get("estimate_ms"),
                }),
            )
            return out

        inst = get_instance(cfg)
        polls = 0
        message = ""
        while True:
            data = await inst.query(order_id, "transfer", options)
            if data["status"] == 4:
                out = _result(rid, cfg, order_id, data, "completed", "",
                              int((time.monotonic() - t0) * 1000), with_raw)
                break
            polls += 1
            if polls >= 100:
                message = "查询次数已达讯飞上限（100 次），请用 order_id 稍后重试"
                out = _result(rid, cfg, order_id, data, "processing", message,
                              int((time.monotonic() - t0) * 1000), with_raw)
                break
            if time.monotonic() - t0 >= deadline:
                message = f"等待转写超时（{int(deadline)}s），任务仍在处理中，请用 order_id 查询结果"
                out = _result(rid, cfg, order_id, data, "processing", message,
                              int((time.monotonic() - t0) * 1000), with_raw)
                break
            await asyncio.sleep(interval)

        record(
            db, service="asr", endpoint=endpoint, key=key, provider=cfg,
            status="success", http_status=200, latency_ms=out.cost_ms,
            char_count=out.char_count, ip=ip, request_body=req_desc,
            response_body=dump_body({
                "order_id": order_id, "status": out.status, "polls": polls,
                "text": out.text[:1000], "segments": len(out.segments), "message": out.message,
            }),
        )
        return out
    except HTTPException as e:
        record(
            db, service="asr", endpoint=endpoint, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e.detail), http_status=e.status_code, ip=ip,
            error_type=getattr(e, "error_type", "") or "", request_body=req_desc,
        )
        raise
    except Exception as e:
        record(
            db, service="asr", endpoint=endpoint, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e), ip=ip, error_type="upstream_error", request_body=req_desc,
        )
        raise _audio_error(f"ASR 调用失败：{e}", "upstream_error")
    finally:
        live.finish(rid)
        key_concurrency.release(key.id, rid)


async def _query(
    db, key, order_id: str, result_type: str, provider_hint: str | None,
    endpoint: str, ip: str, t0: float, req_desc: str, user_agent: str,
) -> ASRResult:
    rid = uuid.uuid4().hex
    live.start(rid, service="asr", endpoint=endpoint, key_id=key.id, key_name=key.name,
               client_ip=ip, user_agent=user_agent)
    try:
        data, cfg = await route_query(
            db, order_id, result_type, provider_hint,
            allowed_provider_types(key, "asr"), key_channel(key, "asr"),
        )
        out = _result(rid, cfg, order_id, data,
                      "completed" if data["status"] == 4 else "processing", "",
                      int((time.monotonic() - t0) * 1000))
        record(
            db, service="asr", endpoint=endpoint, key=key, provider=cfg,
            status="success", http_status=200, latency_ms=out.cost_ms,
            char_count=out.char_count, ip=ip, request_body=req_desc,
            response_body=dump_body({"order_id": order_id, "status": out.status,
                                     "text": out.text[:1000]}),
        )
        return out
    except HTTPException as e:
        record(
            db, service="asr", endpoint=endpoint, key=key,
            status="error", latency_ms=int((time.monotonic() - t0) * 1000),
            error_message=str(e.detail), http_status=e.status_code, ip=ip,
            error_type=getattr(e, "error_type", "") or "", request_body=req_desc,
        )
        raise
    finally:
        live.finish(rid)


@router.post("/result", response_model=ASRResult, summary="查询转写订单结果")
async def query_result(
    body: dict,
    request: Request,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("asr")),
):
    order_id = str(body.get("order_id") or "").strip()
    if not order_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="请提供 order_id")
    t0 = time.monotonic()
    return await _query(
        db, key, order_id, body.get("result_type") or "transfer", body.get("provider"),
        "/v1/asr/result", get_client_ip(request), t0,
        dump_body({"order_id": order_id, "result_type": body.get("result_type"),
                   "provider": body.get("provider")}),
        request.headers.get("user-agent", ""),
    )


@router.get("/result/{order_id}", response_model=ASRResult, summary="查询转写订单结果（GET）")
async def query_result_get(
    request: Request,
    order_id: str,
    provider: Optional[str] = Query(None),
    result_type: str = Query("transfer"),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(api_key_auth("asr")),
):
    t0 = time.monotonic()
    return await _query(
        db, key, order_id, result_type, provider,
        "/v1/asr/result/{order_id}", get_client_ip(request), t0,
        dump_body({"order_id": order_id, "result_type": result_type, "provider": provider}),
        request.headers.get("user-agent", ""),
    )
