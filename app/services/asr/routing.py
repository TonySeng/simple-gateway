"""ASR 厂商注册表与路由降级。"""
from __future__ import annotations

import logging

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.models import Provider
from app.core.providers import missing_required, select_providers
from app.core.registry import ProviderTypeSpec
from app.services.asr.providers import (
    ASRProvider,
    CozeASRProvider,
    IflytekASRProvider,
    IflytekDictationASRProvider,
    XiaoyouASRProvider,
)

logger = logging.getLogger("gateway.asr")

PROVIDER_CLASSES: dict[str, type[ASRProvider]] = {
    "iflytek": IflytekASRProvider,
    "iflytek_dictation": IflytekDictationASRProvider,
    "coze": CozeASRProvider,
    "xiaoyou": XiaoyouASRProvider,
}

PROVIDER_TYPE_SPECS: list[ProviderTypeSpec] = [
    ProviderTypeSpec(
        type="iflytek",
        label="讯飞语音转写（录音文件）",
        description="讯飞开放平台录音文件转写标准版：文件上传创建订单 + getResult 轮询/回调。"
                    "支持 5 小时内音频、8k/16k 采样、多语种与角色分离。",
        fields=[
            {"name": "app_id", "label": "APPID", "secret": False, "required": True},
            {"name": "secret_key", "label": "转写服务 SecretKey", "secret": True, "required": True,
             "placeholder": "控制台「语音转写」服务页的密钥，不是 APISecret"},
        ],
        setting_fields=[
            {"name": "upload_url", "label": "上传接口地址（留空用官方域名）",
             "placeholder": "https://raasr.xfyun.cn/v2/api/upload"},
            {"name": "result_url", "label": "结果接口地址（留空用官方域名）",
             "placeholder": "https://raasr.xfyun.cn/v2/api/getResult"},
            {"name": "language", "label": "默认语种", "placeholder": "cn"},
            {"name": "upload_mode", "label": "上传方式（stream/multipart）", "placeholder": "stream"},
            {"name": "result_type", "label": "默认结果类型", "placeholder": "transfer"},
            {"name": "extra_params", "label": "附加上传参数（JSON 对象）", "json": True,
             "placeholder": "{\"hotWord\":\"讯飞|网关\",\"roleType\":1}"},
        ],
        hint="鉴权：signa = base64(HmacSHA1(MD5(appId+ts), SecretKey))。"
             "SecretKey 请从讯飞控制台「语音转写」服务页面获取；"
             "外链音频传 audio_url（写入 audioUrl + audioMode=urlLink）。",
    ),
    ProviderTypeSpec(
        type="iflytek_dictation",
        label="讯飞语音听写（流式版）",
        description="讯飞语音听写 WebSocket 接口：一次性会话、边传边识别，适用 60 秒内短音频。"
                    "签名与在线 TTS 相同，凭证为同一应用的 APPID + APIKey + APISecret。",
        fields=[
            {"name": "app_id", "label": "APPID", "secret": False, "required": True},
            {"name": "api_key", "label": "APIKey", "secret": True, "required": True},
            {"name": "api_secret", "label": "APISecret", "secret": True, "required": True},
        ],
        setting_fields=[
            {"name": "ws_url", "label": "WebSocket 地址（留空用官方域名）",
             "placeholder": "wss://iat-api.xfyun.cn/v2/iat"},
            {"name": "language", "label": "语种", "placeholder": "zh_cn（en_us / 方言需在控制台开通）"},
            {"name": "domain", "label": "领域", "placeholder": "iat"},
            {"name": "accent", "label": "方言", "placeholder": "mandarin"},
            {"name": "sample_rate", "label": "采样率（裸 pcm 时生效）", "placeholder": "16000"},
            {"name": "encoding", "label": "音频编码", "placeholder": "raw（pcm）/ lame（mp3）"},
            {"name": "frame_bytes", "label": "每帧字节数", "placeholder": "8000"},
            {"name": "frame_interval", "label": "发帧间隔（秒）", "placeholder": "0.04"},
            {"name": "dwa", "label": "动态修正", "placeholder": "留空关闭；填 wpgs 开启（仅中文）"},
            {"name": "ptt", "label": "标点符号 1/0", "placeholder": "1"},
            {"name": "read_timeout", "label": "单帧读取超时（秒）", "placeholder": "60"},
        ],
        hint="凭证与讯飞在线 TTS 相同（APPID + APIKey + APISecret）；需在控制台开通「语音听写（流式版）」。"
             "单次音频最长 60 秒，超出请改用「录音文件转写」。WAV 会自动转为 16bit 单声道 pcm；"
             "方言或小语种需在控制台添加授权，domain/accent 组合错误会返回 10404/11200。",
    ),
    ProviderTypeSpec(
        type="coze",
        label="扣子 Coze 语音识别",
        description="扣子 /v1/audio/transcriptions：multipart 上传音频，同步返回全文。"
                    "网关包装成与讯飞一致的订单语义，支持 wait=false 后用 order_id 查询。",
        fields=[
            {"name": "access_token", "label": "个人访问令牌 PAT", "secret": True, "required": True,
             "placeholder": "需开通 createTranscription 权限"},
        ],
        setting_fields=[
            {"name": "base_url", "label": "API 根地址（留空用官方域名）",
             "placeholder": "https://api.coze.cn"},
            {"name": "transcription_path", "label": "识别接口路径",
             "placeholder": "/v1/audio/transcriptions"},
            {"name": "file_field", "label": "multipart 文件字段名",
             "placeholder": "file（文档正文写 body，curl 示例写 file）"},
            {"name": "max_audio_mb", "label": "音频大小上限（MB）", "placeholder": "10"},
        ],
        hint="PAT 需勾选 createTranscription 权限；音频 ≤10MB、时长 <30 分钟。"
             "官方正文与 curl 示例对文件字段名描述不一致，默认 file，可用 file_field 改为 body。",
    ),
    ProviderTypeSpec(
        type="xiaoyou",
        label="小友本地 ASR（faster-whisper）",
        description="对接服务端本地部署的 xiaoyou-asr-service（faster-whisper small/int8）："
                    "x-api-key 鉴权、multipart 同步转写，返回全文与分句时间戳。"
                    "网关包装成订单语义，支持 wait=false 后用 order_id 查询。",
        fields=[
            {"name": "api_key", "label": "内部调用密钥（x-api-key）", "secret": True,
             "required": True, "placeholder": "服务容器 ASR_API_KEY 环境变量"},
        ],
        setting_fields=[
            {"name": "base_url", "label": "服务根地址",
             "placeholder": "http://asr-service:51002（与网关同 Docker 网络）"},
            {"name": "transcribe_path", "label": "转写接口路径", "placeholder": "/asr/transcribe"},
            {"name": "health_path", "label": "健康检查路径", "placeholder": "/asr/health"},
            {"name": "file_field", "label": "multipart 文件字段名", "placeholder": "file"},
            {"name": "max_audio_mb", "label": "音频大小上限（MB）", "placeholder": "600"},
            {"name": "timeout_sec", "label": "转写超时（秒，CPU 推理建议 300）", "placeholder": "300"},
        ],
        hint="网关容器需与 ASR 容器处于同一 Docker 网络（本生产为 xiaoyou-net），"
             "否则请用双方可达的地址。配置即测走 /asr/health，不消耗转写额度。",
    ),
]

_cache: dict[str, ASRProvider] = {}


def invalidate() -> None:
    _cache.clear()


def get_instance(provider: Provider) -> ASRProvider:
    inst = _cache.get(provider.id)
    if inst is None:
        cls = PROVIDER_CLASSES.get(provider.type)
        if not cls:
            raise ValueError(f"未知的 ASR 厂商类型：{provider.type}")
        inst = cls(provider)
        _cache[provider.id] = inst
    return inst


def provider_type_spec(type_name: str) -> ProviderTypeSpec | None:
    return next((t for t in PROVIDER_TYPE_SPECS if t.type == type_name), None)


def missing_credentials(provider: Provider) -> list[str]:
    spec = provider_type_spec(provider.type)
    return missing_required(provider, spec.fields) if spec else []


def _audio_error(detail: str, error_type: str) -> HTTPException:
    exc = HTTPException(status.HTTP_502_BAD_GATEWAY, detail=detail)
    exc.error_type = error_type  # type: ignore[attr-defined]
    return exc


def _candidates(
    db: Session,
    provider_hint: str | None,
    allowed_types: list[str] | None,
    channel: str | None,
) -> list[Provider]:
    rows = select_providers(db, "asr", provider_hint, allowed_types)
    if channel:
        rows = [p for p in rows if p.id == channel]
        if not rows:
            raise _audio_error("该 Key 指定的渠道不可用或不属于 ASR 服务", "channel_unavailable")
    if not rows:
        raise _audio_error(
            "没有可用且被当前 API Key 允许的 ASR 厂商，请到管理后台检查配置",
            "provider_unavailable",
        )
    return rows


async def route_submit(
    db: Session,
    audio: bytes | None,
    filename: str,
    language: str,
    duration: int,
    options: dict,
    provider_hint: str | None,
    allowed_types: list[str] | None,
    channel: str | None = None,
) -> tuple[dict, Provider]:
    candidates = _candidates(db, provider_hint, allowed_types, channel)
    explicit = bool(provider_hint or channel)
    last_err: str | None = None
    for provider in candidates:
        try:
            return await get_instance(provider).submit(audio, filename, language, duration, options), provider
        except HTTPException:
            raise
        except Exception as e:
            last_err = str(e)
            logger.warning("ASR 厂商 %s(%s) 创建订单失败：%s", provider.name, provider.type, e)
            if explicit:
                raise _audio_error(
                    f"指定厂商 {provider.type}/{provider.name} 调用失败：{last_err}", "upstream_error"
                )
    raise _audio_error(f"所有可用厂商均调用失败，最后错误：{last_err}", "upstream_error")


async def route_query(
    db: Session,
    order_id: str,
    result_type: str,
    provider_hint: str | None,
    allowed_types: list[str] | None,
    channel: str | None = None,
) -> tuple[dict, Provider]:
    """独立查询订单：按同一路由规则选出持有该订单凭证的厂商。"""
    candidates = _candidates(db, provider_hint, allowed_types, channel)
    explicit = bool(provider_hint or channel)
    last_err: str | None = None
    for provider in candidates:
        try:
            return await get_instance(provider).query(order_id, result_type), provider
        except HTTPException:
            raise
        except Exception as e:
            last_err = str(e)
            logger.warning("ASR 厂商 %s(%s) 查询结果失败：%s", provider.name, provider.type, e)
            if explicit:
                raise _audio_error(
                    f"指定厂商 {provider.type}/{provider.name} 查询失败：{last_err}", "upstream_error"
                )
    raise _audio_error(f"所有可用厂商均查询失败，最后错误：{last_err}", "upstream_error")
