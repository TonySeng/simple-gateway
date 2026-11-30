"""从上游 ``/v1/models`` 的异构元数据自动推断模型能力类型。

上游没有统一的 capability 字段，但常见中转站会通过以下方式暴露线索：
- tokenbom：``capabilities.mode = "image_generation"`` + ``architecture.output_modalities``
- Openrouter：``architecture.output_modalities`` / ``architecture.modality = "text->image"``
- DeepSeek 等：顶层 ``output_modalities``
- 部分厂商只有模型名（gpt-image-2 / sora / kling / bge-m3…）

推断为单值能力（chat/image/video/audio/embedding）。注意 chat 路径的选模型
不校验 capability，因此把多模态模型标成 image 不会破坏它的对话调用；只有
生成类端点按 capability 过滤。
"""
from __future__ import annotations

from typing import Any

CAP_CHAT = "chat"
CAP_IMAGE = "image"
CAP_VIDEO = "video"
CAP_AUDIO = "audio"
CAP_EMBEDDING = "embedding"

VALID_CAPABILITIES = (CAP_CHAT, CAP_IMAGE, CAP_VIDEO, CAP_AUDIO, CAP_EMBEDDING)

# 上游 mode 字段的常见取值 → 本网关能力
_MODE_MAP: dict[str, str] = {
    "image_generation": CAP_IMAGE,
    "image": CAP_IMAGE,
    "text_to_image": CAP_IMAGE,
    "text2image": CAP_IMAGE,
    "video_generation": CAP_VIDEO,
    "video": CAP_VIDEO,
    "text_to_video": CAP_VIDEO,
    "text2video": CAP_VIDEO,
    "audio_generation": CAP_AUDIO,
    "text_to_speech": CAP_AUDIO,
    "tts": CAP_AUDIO,
    "speech": CAP_AUDIO,
    "audio": CAP_AUDIO,
    "embedding": CAP_EMBEDDING,
    "embeddings": CAP_EMBEDDING,
    "text_embedding": CAP_EMBEDDING,
    "chat": CAP_CHAT,
    "language": CAP_CHAT,
    "text": CAP_CHAT,
}

# 输出模态 → 生成类能力。仅当输出「不含 text」时才判为生成专用，
# 避免把 text+image 的多模态对话模型（如 Gemini）误判成文生图。
_OUTPUT_MODALITY_MAP: dict[str, str] = {
    "image": CAP_IMAGE,
    "video": CAP_VIDEO,
    "audio": CAP_AUDIO,
}

# 模型名关键词（按优先级从高到低，先 video 后 image，避免 image-to-video 误判）
_NAME_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (CAP_VIDEO, ("sora", "kling", "veo-", "runway", "seedance", "hunyuan-video",
                 "wan2", "text-to-video", "t2v-", "video")),
    (CAP_IMAGE, ("gpt-image", "dall-e", "imagen", "flux", "midjourney",
                 "stable-diffusion", "sd-xl", "text-to-image", "t2i-", "image")),
    (CAP_AUDIO, ("whisper", "tts", "speech", "voice", "audio")),
    (CAP_EMBEDDING, ("embedding", "text-embed", "bge-", "gte-", "向量")),
]


def _dig(item: dict[str, Any], *path: str) -> Any:
    cur: Any = item
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _from_output_modalities(value: Any) -> str | None:
    """从输出模态列表推断生成类能力；输出含 text 时视为对话模型。"""
    if isinstance(value, str):
        parts = [p.strip().lower() for p in value.replace("->", "+").split("+")]
    elif isinstance(value, (list, tuple, set)):
        parts = [str(p).strip().lower() for p in value]
    else:
        return None
    parts = [p for p in parts if p]
    if not parts or "text" in parts:
        return None
    for part in parts:
        cap = _OUTPUT_MODALITY_MAP.get(part)
        if cap:
            return cap
    return None


def _from_name(name: str) -> str | None:
    low = name.lower()
    for cap, keywords in _NAME_KEYWORDS:
        if any(kw in low for kw in keywords):
            return cap
    return None


def guess_capability(item: dict[str, Any]) -> tuple[str, str]:
    """推断单个上游模型的能力类型。

    返回 ``(capability, reason)``，reason 为中文依据说明，便于后台展示与人工复核。
    """
    if not isinstance(item, dict):
        return CAP_CHAT, "默认"

    # 1) 显式 mode 字段（tokenbom 的 capabilities.mode）
    mode = _dig(item, "capabilities", "mode") or item.get("mode")
    if mode:
        norm = str(mode).strip().lower()
        cap = _MODE_MAP.get(norm)
        if cap:
            return cap, f"上游标记 mode={mode}"
        # 未知 mode 不据此判断，继续看其它线索

    # 2) 输出模态（architecture 内优先，其次顶层）
    out = _dig(item, "architecture", "output_modalities") or item.get("output_modalities")
    cap = _from_output_modalities(out)
    if cap:
        return cap, f"输出模态 {out}"

    # 3) architecture.modality，形如 "text->image" / "text+image->text+image"
    modality = _dig(item, "architecture", "modality")
    if modality and "->" in str(modality):
        rhs = str(modality).split("->", 1)[1]
        cap = _from_output_modalities(rhs)
        if cap:
            return cap, f"模态 {modality}"

    # 4) 模型名关键词兜底
    name = str(item.get("id") or item.get("name") or "")
    cap = _from_name(name)
    if cap:
        return cap, "模型名推断"

    return CAP_CHAT, "默认"
