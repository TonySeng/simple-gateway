"""TTS 厂商注册表与路由降级。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.models import Provider
from app.core.providers import missing_required, select_providers
from app.core.registry import ProviderTypeSpec
from app.services.tts.providers import CozeTTSProvider, IflytekTTSProvider, TTSProvider

logger = logging.getLogger("gateway.tts")

PROVIDER_CLASSES: dict[str, type[TTSProvider]] = {
    "iflytek": IflytekTTSProvider,
    "coze": CozeTTSProvider,
}

# 讯飞官方基础发音人（截图来源：讯飞控制台「发音人列表 / 基础发音人」）。
# 更多音色需要在讯飞控制台开通后手动添加到配置的「自定义音色」里。
IFLYTEK_BUILTIN_VOICES: list[dict[str, str]] = [
    {"id": "x4_xiaoyan", "name": "讯飞小燕", "language": "普通话"},
    {"id": "x4_yezi", "name": "讯飞小露", "language": "普通话"},
    {"id": "aisjiuxu", "name": "讯飞许久", "language": "普通话"},
    {"id": "aisjinger", "name": "讯飞小婧", "language": "普通话"},
    {"id": "aisbabyxu", "name": "讯飞许小宝", "language": "普通话"},
]

PROVIDER_TYPE_SPECS: list[ProviderTypeSpec] = [
    ProviderTypeSpec(
        type="iflytek",
        label="讯飞在线语音合成",
        description="讯飞流式语音合成（v2/tts）：WebSocket 握手鉴权，文本一次成帧，"
                    "返回 PCM/MP3/Opus/Speex 音频；超长文本按语义边界自动分段合成后拼接。",
        fields=[
            {"name": "app_id", "label": "APPID", "secret": False, "required": True},
            {"name": "api_password", "label": "APIPassword（x-api-key 模式）", "secret": True,
             "required": False, "placeholder": "与 api_key/api_secret 二选一"},
            {"name": "api_key", "label": "APIKey（签名模式）", "secret": True, "required": False},
            {"name": "api_secret", "label": "APISecret（签名模式）", "secret": True, "required": False},
        ],
        setting_fields=[
            {"name": "ws_url", "label": "WebSocket 地址（留空用官方域名）",
             "placeholder": "wss://tts-api.xfyun.cn/v2/tts"},
            {"name": "voice", "label": "默认发音人（显示名称，保存 vcn）", "placeholder": "x4_xiaoyan"},
            {"name": "voices", "label": "自定义音色（JSON 数组，可手动添加）", "json": True, "array": True,
             "placeholder": '[{"id":"x4_xiaoyan","name":"讯飞小燕","language":"普通话"}]'},
            {"name": "aue", "label": "音频编码（raw/lame/opus/...）", "placeholder": "raw"},
            {"name": "auf", "label": "采样率", "placeholder": "audio/L16;rate=16000"},
            {"name": "speed", "label": "语速 0-100", "placeholder": "50"},
            {"name": "volume", "label": "音量 0-100", "placeholder": "50"},
            {"name": "pitch", "label": "音高 0-100", "placeholder": "50"},
            {"name": "bgs", "label": "背景音 0/1", "placeholder": "0"},
            {"name": "tte", "label": "文本编码", "placeholder": "utf8"},
            {"name": "reg", "label": "英文发音方式", "placeholder": "0"},
            {"name": "rdn", "label": "数字发音方式", "placeholder": "0"},
            {"name": "max_chunks", "label": "单次请求最多分段数", "placeholder": "50"},
            {"name": "read_timeout", "label": "单段读取超时（秒）", "placeholder": "60"},
        ],
        hint="鉴权二选一：① app_id + api_password（x-api-key 请求头）；"
             "② app_id + api_key + api_secret（HMAC-SHA256 握手签名）。"
             "已内置讯飞基础发音人，可在「默认发音人」直接点选；其它音色需在讯飞控制台开通后用「手动添加音色」录入。"
             "aue=lame 时自动带 sfl=1。",
        voice_field="voice",
        builtin_voices=IFLYTEK_BUILTIN_VOICES,
    ),
    ProviderTypeSpec(
        type="coze",
        label="扣子 Coze 语音合成",
        description="扣子 /v1/audio/speech：PAT 鉴权、JSON 请求、同步返回音频二进制；"
                    "支持音色列表查询、情感与上下文指令，长文本按 1024 字节自动切分。",
        fields=[
            {"name": "access_token", "label": "个人访问令牌 PAT", "secret": True, "required": True,
             "placeholder": "需开通 createSpeech 与 listVoice 权限"},
        ],
        setting_fields=[
            {"name": "base_url", "label": "API 根地址（留空用官方域名）",
             "placeholder": "https://api.coze.cn"},
            {"name": "speech_path", "label": "合成接口路径", "placeholder": "/v1/audio/speech"},
            {"name": "voices_path", "label": "音色列表路径", "placeholder": "/v1/audio/voices"},
            {"name": "voice_id", "label": "默认音色（显示名称，保存 ID）",
             "placeholder": "柔美女友（7426720361733046281）"},
            {"name": "voices", "label": "自定义音色（JSON 数组，可手动添加）", "json": True, "array": True,
             "placeholder": '[{"id":"7426720361733046281","name":"柔美女友","language":"中文"}]'},
            {"name": "audio_format", "label": "默认编码 wav/pcm/mp3/ogg_opus", "placeholder": "mp3"},
            {"name": "sample_rate", "label": "默认采样率", "placeholder": "24000"},
            {"name": "loudness_rate", "label": "默认音量增益 -50~100", "placeholder": "0"},
            {"name": "emotion", "label": "默认情感", "placeholder": "happy"},
            {"name": "emotion_scale", "label": "情感强度 1.0~5.0", "placeholder": "4"},
            {"name": "context_texts", "label": "默认语音指令", "placeholder": "用低沉沙哑的语气说"},
            {"name": "max_chunks", "label": "长文本最多分段数", "placeholder": "20"},
        ],
        hint="PAT 需勾选 createSpeech、listVoice；input ≤1024 字节。"
             "请求中的 voice_id / audio_format / speed_ratio / sample_rate / loudness_rate / "
             "emotion / emotion_scale / context_texts 会覆盖这里的值。",
        supports_voices=True,
        voice_field="voice_id",
    ),
]

_cache: dict[str, TTSProvider] = {}


def invalidate() -> None:
    _cache.clear()


def get_instance(provider: Provider) -> TTSProvider:
    inst = _cache.get(provider.id)
    if inst is None:
        cls = PROVIDER_CLASSES.get(provider.type)
        if not cls:
            raise ValueError(f"未知的 TTS 厂商类型：{provider.type}")
        inst = cls(provider)
        _cache[provider.id] = inst
    return inst


def provider_type_spec(type_name: str) -> ProviderTypeSpec | None:
    return next((t for t in PROVIDER_TYPE_SPECS if t.type == type_name), None)


def missing_credentials(provider: Provider) -> list[str]:
    spec = provider_type_spec(provider.type)
    return missing_required(provider, spec.fields) if spec else []


def _tts_error(detail: str, error_type: str) -> HTTPException:
    exc = HTTPException(status.HTTP_502_BAD_GATEWAY, detail=detail)
    exc.error_type = error_type  # type: ignore[attr-defined]
    return exc


async def route_synthesize(
    db: Session,
    text: str,
    params: dict,
    provider_hint: str | None,
    allowed_types: list[str] | None,
    channel: str | None = None,
) -> tuple[dict, Provider]:
    candidates = select_providers(db, "tts", provider_hint, allowed_types)
    if channel:
        candidates = [p for p in candidates if p.id == channel]
        if not candidates:
            raise _tts_error("该 Key 指定的渠道不可用或不属于 TTS 服务", "channel_unavailable")
    if not candidates:
        raise _tts_error(
            "没有可用且被当前 API Key 允许的 TTS 厂商，请到管理后台检查配置",
            "provider_unavailable",
        )
    explicit = bool(provider_hint or channel)
    last_err: str | None = None
    for provider in candidates:
        try:
            return await get_instance(provider).synthesize(text, params), provider
        except ValueError as e:
            # 参数/文本错误属于客户端问题，不降级
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(e))
        except HTTPException:
            raise
        except Exception as e:
            last_err = str(e)
            logger.warning("TTS 厂商 %s(%s) 合成失败：%s", provider.name, provider.type, e)
            # WebSocket 鉴权错误是配置问题，降级到其它配置也不会更好，但保持与 OCR/ASR 一致的降级语义
            if explicit:
                raise _tts_error(
                    f"指定厂商 {provider.type}/{provider.name} 调用失败：{last_err}", "upstream_error"
                )
    raise _tts_error(f"所有可用厂商均调用失败，最后错误：{last_err}", "upstream_error")


async def route_voices(
    db: Session,
    provider_hint: str | None,
    allowed_types: list[str] | None,
    channel: str | None,
    params: dict,
) -> tuple[dict, Provider]:
    """查询音色列表：跳过不支持该能力的厂商（如讯飞），保持兼容降级语义。"""
    candidates = select_providers(db, "tts", provider_hint, allowed_types)
    if channel:
        candidates = [p for p in candidates if p.id == channel]
        if not candidates:
            raise _tts_error("该 Key 指定的渠道不可用或不属于 TTS 服务", "channel_unavailable")
    supported = [
        p for p in candidates
        if getattr(PROVIDER_CLASSES.get(p.type), "supports_voices", False)
    ]
    if not supported:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="当前可用 TTS 厂商不支持音色列表查询，请配置 Coze 提供商并为其开通 listVoice 权限",
        )
    explicit = bool(provider_hint or channel)
    last_err: str | None = None
    for provider in supported:
        try:
            inst = get_instance(provider)
            if not hasattr(inst, "list_voices"):
                continue
            return await inst.list_voices(params), provider
        except HTTPException:
            raise
        except Exception as e:
            last_err = str(e)
            logger.warning("TTS 厂商 %s(%s) 查询音色失败：%s", provider.name, provider.type, e)
            if explicit:
                raise _tts_error(
                    f"指定厂商 {provider.type}/{provider.name} 查询音色失败：{last_err}", "upstream_error"
                )
    raise _tts_error(f"所有支持音色列表的厂商均调用失败，最后错误：{last_err}", "upstream_error")
