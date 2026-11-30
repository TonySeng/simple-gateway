"""生成类模型接口：文生图 / 文生视频 / 任务查询等（OpenAI 风格）。

与对话接口（proxy.py）共享同一套上游厂商、API Key、鉴权配额、并发限制、
安全审查、用量记账与调用日志；差别只在「请求/响应体不是 chat 结构」——
这里原样透传上游 JSON，不做 OpenAI ↔ Anthropic 协议转换。

设计要点
--------
* **表驱动**：:data:`GENERATION_ENDPOINTS` 声明每个端点的能力类型、默认上游
  路径与可覆盖配置项，新增一种生成接口只需加一行规格 + 一个路由函数。
* **能力隔离**：按 ``Model.capability`` 选模型。``chat`` 模型不会被文生图端点
  选中，反之亦然；存量模型 capability 为空时按 ``chat`` 处理（向后兼容）。
* **路径可配置**：不同厂商的生成路径各异（如 ``images/generations`` /
  ``images/generations:submit``），在厂商「高级设置 JSON」里用对应 key 覆盖。
* **鉴权与计费**：复用 api_key_auth("llm") 的速率/配额限制、key_concurrency 的
  并发槽位、usage.record 的统一日志与计数；生成类按 ``unit_price``（每次/每张）
  计费，不用 token 单价。

运行约束：单进程单 worker（与 live / concurrency 一致）。
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.concurrency import effective_max_concurrency, key_concurrency
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.live import live
from app.core.logbody import dump_body
from app.core.models import ApiKey, Model, Provider, key_channel
from app.core.providers import get_credentials, httpx_timeout, provider_settings
from app.core.usage import record
from app.services.llm import dispatch, proxy, safety

logger = logging.getLogger("gateway.generation")

# ---- 能力类型 ----
CAPABILITY_IMAGE = "image"
CAPABILITY_VIDEO = "video"
CAPABILITY_CHAT = "chat"


@dataclass(frozen=True)
class GenerationEndpoint:
    """一个生成类端点的声明。"""

    key: str                       # 内部标识（日志 mode / 指标）
    capability: str                # 对应的 Model.capability
    method: str                    # 出站 HTTP 方法
    path_setting: str              # 厂商 settings 里覆盖路径的键
    default_path: str              # 默认上游路径（相对 base_url）
    path_template: bool = False    # 路径是否含 {task_id} 占位符


# 每张/每次计费；新增生成接口在此登记，路由见 router.py
IMAGE_GENERATIONS = GenerationEndpoint(
    key="image", capability=CAPABILITY_IMAGE, method="POST",
    path_setting="image_path", default_path="images/generations",
)
VIDEO_GENERATIONS = GenerationEndpoint(
    key="video", capability=CAPABILITY_VIDEO, method="POST",
    path_setting="video_path", default_path="videos/generations",
)
VIDEO_TASK_QUERY = GenerationEndpoint(
    key="video_task", capability=CAPABILITY_VIDEO, method="GET",
    path_setting="video_query_path", default_path="videos/{task_id}",
    path_template=True,
)


def _capability(model: Model | None) -> str:
    return str(getattr(model, "capability", "") or CAPABILITY_CHAT)


def _pick_model(db: Session, model_name: str, capability: str) -> Model | None:
    """按名称 + 能力类型选模型；capability 为空的存量模型视为 chat。"""
    q = db.query(Model).filter(Model.name == model_name, Model.is_active.is_(True))
    rows = q.order_by(Model.id).all()
    for m in rows:
        if _capability(m) == capability:
            return m
    return None


def _build_outbound(
    provider: Provider,
    model: Model,
    spec: GenerationEndpoint,
    body: dict[str, Any],
    task_id: str = "",
) -> tuple[str, dict[str, str], dict[str, Any] | None]:
    """构造出站 (url, headers, body)。GET 查询无 body。"""
    cfg = provider_settings(provider)
    base = (provider.base_url or "").rstrip("/") or str(cfg.get("base_url") or "").rstrip("/")

    path = str(cfg.get(spec.path_setting) or spec.default_path)
    if spec.path_template:
        path = path.replace("{task_id}", task_id)
    url = f"{base}/{path.lstrip('/')}"

    headers: dict[str, str] = {"Content-Type": "application/json"}
    key = str(get_credentials(provider).get("api_key") or "")
    if key:
        scheme = str(cfg.get("auth_scheme") or "Bearer")
        headers["Authorization"] = f"{scheme} {key}"
    extra = cfg.get("headers") or {}
    if isinstance(extra, dict):
        headers.update({k: str(v) for k, v in extra.items()})

    outbound_body: dict[str, Any] | None = None
    if spec.method == "POST":
        outbound_body = dict(body)
        outbound_body["model"] = model.provider_model or model.name
    return url, headers, outbound_body


def _prompt_texts(body: dict[str, Any]) -> list[str]:
    """生成请求的输入文本：prompt / input / image_url 等字段。"""
    out: list[str] = []
    for name in ("prompt", "input", "text", "instruction", "negative_prompt"):
        val = body.get(name)
        if isinstance(val, str) and val:
            out.append(val)
        elif isinstance(val, list):
            out.extend(str(x) for x in val if isinstance(x, (str, int, float)))
    if isinstance(body.get("image"), str) and body["image"].startswith("http"):
        out.append(body["image"])
    return out


async def handle_generation(
    spec: GenerationEndpoint,
    api_key: ApiKey,
    request: Request,
    client_ip: str,
    task_id: str = "",
):
    """生成类接口统一处理入口。错误响应格式与 chat 接口一致（OpenAI error）。"""
    start = time.time()
    rid = uuid.uuid4().hex
    db = SessionLocal()
    provider: Provider | None = None
    model: Model | None = None
    model_name = ""
    req_text = ""
    endpoint = request.url.path

    live.start(
        rid, service="llm", endpoint=endpoint, key_id=api_key.id,
        key_name=api_key.name, client_ip=client_ip,
        user_agent=request.headers.get("user-agent", ""),
    )

    def fail(**kw) -> JSONResponse:
        kw.setdefault("request_body", req_text)
        return _fail_local(
            db, key=api_key, client_ip=client_ip, request_id=rid,
            spec=spec, endpoint=endpoint, **kw,
        )

    try:
        # 1) 解析入参（GET 查询用 query 参数带 model，POST 用 body）
        body: dict[str, Any] = {}
        if spec.method == "POST":
            try:
                raw = await request.json()
            except Exception:
                try:
                    req_text = dump_body(await request.body())
                except Exception:
                    pass
                return fail(error_type=proxy.ERROR_INVALID_REQUEST,
                            message="请求体必须是合法的 JSON", status_code=400,
                            latency_ms=int((time.time() - start) * 1000))
            if not isinstance(raw, dict):
                return fail(error_type=proxy.ERROR_INVALID_REQUEST,
                            message="请求体必须是 JSON 对象", status_code=400,
                            latency_ms=int((time.time() - start) * 1000))
            body = raw
        else:
            qm = request.query_params.get("model")
            if qm:
                body["model"] = qm
        req_text = dump_body(body) if body else ""

        model_name = str(request.query_params.get("model") or body.get("model") or "")
        if not model_name:
            return fail(error_type=proxy.ERROR_INVALID_REQUEST,
                        message="缺少 model 字段", status_code=400,
                        latency_ms=int((time.time() - start) * 1000))

        # 2) 选模型（按能力）+ 厂商：支持 Key 钉定渠道
        channel = key_channel(api_key, "llm")
        if channel:
            provider = (
                db.query(Provider)
                .filter(Provider.id == channel, Provider.service == "llm")
                .first()
            )
            if provider is None or not provider.is_enabled:
                return fail(error_type=proxy.ERROR_CHANNEL_UNAVAILABLE,
                            message="该 Key 指定的渠道不可用或已停用", status_code=502,
                            provider=provider, model_name=model_name,
                            latency_ms=int((time.time() - start) * 1000))
            model = (
                db.query(Model)
                .filter(Model.name == model_name, Model.provider_id == provider.id,
                        Model.is_active.is_(True))
                .order_by(Model.id).all()
            )
            model = next((m for m in model if _capability(m) == spec.capability), None)
            if model is None:
                return fail(error_type=proxy.ERROR_MODEL_NOT_FOUND,
                            message=f"模型 '{model_name}' 不是可用的{_cap_label(spec)}模型"
                                    "（或不在该 Key 指定的渠道中）",
                            status_code=404, provider=provider, model_name=model_name,
                            latency_ms=int((time.time() - start) * 1000))
        else:
            model = _pick_model(db, model_name, spec.capability)
            if model is None:
                # 同名模型存在但能力不匹配，给出更明确的提示
                any_model = db.query(Model).filter(
                    Model.name == model_name, Model.is_active.is_(True)).first()
                hint = ""
                if any_model is not None:
                    hint = f"（该模型的能力是 {_cap_label(_capability(any_model))}，"
                    hint += f"本接口需要{_cap_label(spec)}能力）"
                return fail(error_type=proxy.ERROR_MODEL_NOT_FOUND,
                            message=f"模型 '{model_name}' 不存在或未启用{hint}",
                            status_code=404, model_name=model_name,
                            latency_ms=int((time.time() - start) * 1000))
            provider = db.query(Provider).filter(Provider.id == model.provider_id).first()
            if provider is None or not provider.is_enabled or provider.service != "llm":
                return fail(error_type=proxy.ERROR_PROVIDER_UNAVAILABLE,
                            message=f"模型 '{model_name}' 的上游供应商不可用",
                            status_code=502, provider=provider, model=model,
                            model_name=model_name,
                            latency_ms=int((time.time() - start) * 1000))

        # 3) 输入安全审查（审查 prompt，不放行则直接返回）
        safety_policy = safety.resolve_policy(db, api_key)
        if safety_policy is not None and safety_policy.input_enabled:
            live.update(rid, stage="reviewing")
            try:
                texts = _prompt_texts(body)
                sres = safety.review_texts(texts, safety_policy, safety.DIRECTION_INPUT, db=db)
                if sres.blocked:
                    reply = safety_policy.default_reply or safety.DEFAULT_REPLY
                    safety.record_review(
                        db, request_id=rid, key=api_key, policy=safety_policy,
                        direction=safety.DIRECTION_INPUT, action="blocked",
                        result=sres, model=model.name, endpoint=endpoint,
                    )
                    _log_local(
                        db, key=api_key, provider=provider, model=model, spec=spec,
                        endpoint=endpoint, tokens_in=0, tokens_out=0, cost=0.0,
                        ok=True, error_message="", latency_ms=int((time.time() - start) * 1000),
                        client_ip=client_ip, http_status=200, request_id=rid,
                        request_body=req_text, response_body=reply,
                        safety_result=safety.RESULT_BLOCKED_INPUT,
                        safety_policy=safety_policy.name, safety_detail=sres.detail,
                    )
                    live.finish(rid)
                    return JSONResponse(status_code=400, content={
                        "error": {"message": reply, "type": "content_policy",
                                  "code": "content_policy"},
                    }, headers={"X-Request-Id": rid, "X-Safety-Review": safety.RESULT_BLOCKED_INPUT})
                if sres.action == safety.ACTION_SANITIZE:
                    body = safety.sanitize_obj(body, sres.hit_terms)
                    safety.record_review(
                        db, request_id=rid, key=api_key, policy=safety_policy,
                        direction=safety.DIRECTION_INPUT, action="sanitized",
                        result=sres, model=model.name, endpoint=endpoint,
                    )
            except Exception as e:  # noqa: BLE001
                logger.exception("生成请求输入安全审查异常 rid=%s（已忽略）", rid)
                if safety_policy.fail_closed:
                    return fail(error_type="content_policy",
                                message=f"内容审查异常：{type(e).__name__}", status_code=400,
                                provider=provider, model=model, model_name=model_name,
                                latency_ms=int((time.time() - start) * 1000))

        # 4) 并发限制（与 chat 共用同一 Key 的计数）
        max_conc = effective_max_concurrency(api_key)
        if not key_concurrency.try_acquire(api_key.id, rid, max_conc):
            return fail(error_type=proxy.ERROR_CONCURRENCY_LIMIT,
                        message=(f"当前 API Key 的并发请求已达上限（{max_conc}），"
                                 "请等待部分请求完成后重试"),
                        status_code=429, provider=provider, model=model,
                        model_name=model_name,
                        latency_ms=int((time.time() - start) * 1000))

        try:
            url, headers, outbound_body = _build_outbound(provider, model, spec, body, task_id)
            live.update(rid, model=model.name, provider_name=provider.name,
                        provider_type=provider.type, stage="connecting")

            # 5) 调用上游
            client = proxy.get_client()
            kwargs: dict[str, Any] = {"headers": headers, "timeout": httpx_timeout(provider)}
            if outbound_body is not None:
                kwargs["json"] = outbound_body
            resp = await client.request(spec.method, url, **kwargs)

            latency = int((time.time() - start) * 1000)
            # 成功路径直接沿用上游状态码；client_status() 是给 chat 失败路径用的
            # （它把 2xx 折叠成 502），这里不能复用。
            out_status = resp.status_code
            if resp.status_code < 200 or resp.status_code >= 300:
                return fail(error_type=proxy.ERROR_UPSTREAM_STATUS,
                            message=f"上游返回 HTTP {resp.status_code}：{resp.text[:300]}",
                            status_code=proxy.client_status(resp.status_code),
                            provider=provider, model=model,
                            model_name=model_name, latency_ms=latency,
                            upstream_status=resp.status_code, upstream_body=resp.text[:2000],
                            upstream_url=url, response_body=resp.text[:2000])

            # 6) 响应透传：上游 JSON 原样返回，保持各厂商的生成结果格式
            try:
                result = resp.json()
            except Exception:
                return fail(error_type=proxy.ERROR_UPSTREAM_NON_JSON,
                            message="上游返回了非 JSON 响应，无法透传", status_code=502,
                            provider=provider, model=model, model_name=model_name,
                            latency_ms=latency, upstream_status=resp.status_code,
                            upstream_body=resp.text[:2000], upstream_url=url)

            # 计费：生成类按 unit_price × 张数/次数（查询类默认 0）
            n = _billable_count(spec, body, result)
            cost = round((model.unit_price or 0.0) * n, 8)
            _log_local(
                db, key=api_key, provider=provider, model=model, spec=spec,
                endpoint=endpoint, tokens_in=0, tokens_out=0, cost=cost,
                ok=True, error_message="", latency_ms=latency, client_ip=client_ip,
                http_status=out_status, request_id=rid, request_body=req_text,
                response_body=dump_body(result), upstream_url=url,
            )
            return JSONResponse(status_code=out_status, content=result,
                                headers={"X-Request-Id": rid})
        except Exception as e:  # noqa: BLE001
            err_type, desc = proxy._classify_exc(e)
            return fail(error_type=err_type, message=desc, status_code=502,
                        provider=provider, model=model, model_name=model_name,
                        latency_ms=int((time.time() - start) * 1000), upstream_url="")
    except Exception as e:  # noqa: BLE001
        logger.exception("生成接口未预期异常 rid=%s", rid)
        return fail(error_type=proxy.ERROR_INTERNAL,
                    message=f"网关内部错误: {type(e).__name__}: {e}"[:500], status_code=500,
                    provider=provider, model=model, model_name=model_name,
                    latency_ms=int((time.time() - start) * 1000))
    finally:
        live.finish(rid)
        key_concurrency.release(api_key.id, rid)
        db.close()


def _billable_count(spec: GenerationEndpoint, body: dict, result: Any) -> int:
    """计费单位数：image 按返回张数，video 按提交次数，task 查询不计。"""
    if spec.key == "video_task":
        return 0
    if spec.key == "image" and isinstance(result, dict):
        data = result.get("data")
        if isinstance(data, list) and data:
            return len(data)
    n = body.get("n", 1)
    try:
        return max(1, int(n))
    except (TypeError, ValueError):
        return 1


def _cap_label(cap: str) -> str:
    return {
        CAPABILITY_IMAGE: "文生图",
        CAPABILITY_VIDEO: "文生视频",
        CAPABILITY_CHAT: "对话",
        "audio": "语音",
        "embedding": "向量",
    }.get(cap, cap)


def _log_local(
    db: Session,
    *,
    key: ApiKey,
    provider: Provider | None,
    model: Model | None,
    spec: GenerationEndpoint,
    endpoint: str,
    tokens_in: int,
    tokens_out: int,
    cost: float,
    ok: bool,
    error_message: str,
    latency_ms: int,
    client_ip: str,
    http_status: int | None = None,
    error_type: str = "",
    upstream_status: int | None = None,
    upstream_body: str = "",
    upstream_url: str = "",
    request_id: str = "",
    request_body: str = "",
    response_body: str = "",
    safety_result: str = "",
    safety_policy: str = "",
    safety_detail: str = "",
    model_name: str = "",
) -> None:
    record(
        db, service="llm", endpoint=endpoint, key=key, provider=provider,
        model=(model.name if model else (model_name or "")), mode=spec.key,
        status="success" if ok else "error",
        http_status=http_status if http_status is not None else (200 if ok else 502),
        latency_ms=latency_ms, tokens_in=tokens_in, tokens_out=tokens_out,
        cost=cost, currency=(model.currency if model else settings.default_currency),
        error_message=error_message, ip=client_ip, error_type=error_type,
        upstream_status=upstream_status, upstream_body=upstream_body[:2000],
        upstream_url=upstream_url, request_id=request_id, request_body=request_body,
        response_body=response_body, safety_result=safety_result,
        safety_policy=safety_policy, safety_detail=safety_detail,
    )


def _fail_local(
    db: Session | None,
    *,
    key: ApiKey,
    client_ip: str,
    request_id: str,
    spec: GenerationEndpoint,
    endpoint: str,
    error_type: str,
    message: str,
    status_code: int = 502,
    provider: Provider | None = None,
    model: Model | None = None,
    model_name: str = "",
    latency_ms: int = 0,
    upstream_status: int | None = None,
    upstream_body: str = "",
    upstream_url: str = "",
    request_body: str = "",
    response_body: str = "",
) -> JSONResponse:
    if db is not None:
        try:
            _log_local(
                db, key=key, provider=provider, model=model, spec=spec, endpoint=endpoint,
                tokens_in=0, tokens_out=0, cost=0.0, ok=False, error_message=message,
                latency_ms=latency_ms, client_ip=client_ip, http_status=status_code,
                error_type=error_type, upstream_status=upstream_status,
                upstream_body=upstream_body, upstream_url=upstream_url,
                request_id=request_id, request_body=request_body,
                response_body=response_body or upstream_body, model_name=model_name,
            )
        except Exception:  # noqa: BLE001
            logger.exception("写入生成类失败日志时出错（已忽略）")
    logger.warning("生成请求失败 type=%s status=%s model=%s rid=%s detail=%s",
                   error_type, status_code, model_name or "-", request_id, message[:300])
    return proxy._err("openai", status_code, message, err_type=error_type,
                      request_id=request_id)
