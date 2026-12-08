"""TTS 提供商适配器。

当前实现：讯飞在线语音合成（WebSocket 流式版，v2/tts）。
一句话限制：单次文本 base64 前不超过 8000 字节；网关按语义边界自动切块并拼接音频。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from abc import ABC, abstractmethod
from typing import Any

import httpx

from app.core.models import Provider
from app.core.providers import get_credentials, httpx_timeout, provider_settings
from app.services.coze import api_url as coze_api_url
from app.services.coze import auth_headers as coze_auth_headers
from app.services.coze import check_response as coze_check
from app.services.coze import get_token as coze_token
from app.services.tts.sign import DEFAULT_WS_URL, build_auth_url, error_hint

# tte 参数值 -> (讯飞请求值, Python codec)
_TTE_CODECS: dict[str, tuple[str, str]] = {
    "utf8": ("utf8", "utf-8"),
    "utf-8": ("utf8", "utf-8"),
    "gbk": ("GBK", "gbk"),
    "gb2312": ("GB2312", "gb2312"),
    "big5": ("BIG5", "big5"),
    "gb18030": ("GB18030", "gb18030"),
    "unicode": ("UNICODE", "utf-16-le"),
}

_AUE_CONTENT_TYPES = {
    "raw": "audio/pcm",
    "lame": "audio/mpeg",
    "opus": "audio/opus",
    "opus-wb": "audio/opus",
    "speex": "audio/speex",
    "speex-wb": "audio/speex",
    "speex-org-wb": "audio/speex",
    "speex-org-nb": "audio/speex",
}


class MissingCredentials(RuntimeError):
    """提供商缺少必填凭证。"""


def ws_connect(url: str, headers: dict[str, str] | None = None):
    """兼容 websockets 12（extra_headers）与 14+（additional_headers）。"""
    try:
        from websockets.asyncio.client import connect  # websockets >= 14
        return connect(url, additional_headers=headers or None, max_size=None, open_timeout=15)
    except ImportError:
        from websockets.client import connect  # websockets 12/13
        return connect(url, extra_headers=headers or None, max_size=None, open_timeout=15)


def tte_codec(tte: str | None) -> tuple[str, str]:
    raw = (tte or "utf8").strip()
    return _TTE_CODECS.get(raw.lower(), ("utf8", "utf-8"))


def content_type_for(aue: str) -> str:
    key = (aue or "raw").split(";")[0].lower()
    return _AUE_CONTENT_TYPES.get(key, "application/octet-stream")


def sample_rate_for(auf: str | None) -> int:
    try:
        return int((auf or "").split("rate=")[1].split(";")[0]) if "rate=" in (auf or "") else 16000
    except (IndexError, ValueError):
        return 16000


def split_text(text: str, codec: str, limit: int = 7800) -> list[str]:
    """按语义边界切分文本，保证每块编码后不超过 limit 字节。"""
    chunks: list[str] = []
    buf = ""
    size = 0
    boundaries = ("\n", "。", "！", "？", "!", "?", "；", ";", "，", ",", "、", " ")
    for ch in text:
        n = len(ch.encode(codec, errors="strict"))
        if size + n > limit and buf:
            cut = max(buf.rfind(b) for b in boundaries)
            if cut >= max(1, min(2000, limit // 4)):
                chunks.append(buf[:cut + 1])
                buf = buf[cut + 1:]
                size = sum(len(c.encode(codec, errors="strict")) for c in buf)
            else:
                chunks.append(buf)
                buf, size = "", 0
        buf += ch
        size += n
    if buf:
        chunks.append(buf)
    return chunks


class TTSProvider(ABC):
    type = "base"
    label = "Base"
    required_credentials: tuple[str, ...] = ()
    supports_voices = False

    def __init__(self, provider: Provider):
        self.provider = provider
        self.config = provider
        self.name = provider.name
        self.credentials = get_credentials(provider)
        self.settings = provider_settings(provider)
        self._validate_credentials()

    def _cred(self, key: str):
        val = self.credentials.get(key)
        if val:
            return val
        norm = key.lower().replace("_", "")
        for k, v in (self.credentials or {}).items():
            if v and str(k).lower().replace("_", "") == norm:
                return v
        return None

    def _validate_credentials(self) -> None:
        missing = [k for k in self.required_credentials if not self._cred(k)]
        if missing:
            raise MissingCredentials(
                f"{self.label} 未配置凭证：缺少 {'、'.join(missing)}。"
                "请到管理后台「服务与提供商 → 编辑」中填写后重新测试。"
            )

    @abstractmethod
    async def synthesize(self, text: str, params: dict[str, Any]) -> dict:
        """返回 {audio: bytes, sid: str, chunks: int, content_type: str, sample_rate: int}。"""


class IflytekTTSProvider(TTSProvider):
    """讯飞在线语音合成（流式版）。

    app_id 必填；鉴权二选一：
      * x-api-key 模式：api_password
      * 签名模式：api_key + api_secret
    """

    type = "iflytek"
    label = "讯飞在线语音合成"
    required_credentials = ("app_id",)

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.app_id = str(self._cred("app_id"))
        self.api_key = str(self._cred("api_key") or "")
        self.api_secret = str(self._cred("api_secret") or "")
        self.api_password = str(self._cred("api_password") or "")
        if not self.api_password and not (self.api_key and self.api_secret):
            raise MissingCredentials(
                "讯飞 TTS 鉴权不完整：请填写 api_password（x-api-key 模式），"
                "或同时填写 api_key + api_secret（签名模式）。"
            )
        self.ws_url = self.settings.get("ws_url") or DEFAULT_WS_URL
        self.max_chunks = int(self.settings.get("max_chunks") or 50)
        self.read_timeout = float(self.settings.get("read_timeout") or 60)

    def _business(self, params: dict[str, Any], tte: str) -> dict[str, Any]:
        s = self.settings
        business: dict[str, Any] = {
            "aue": params.get("aue") or s.get("aue") or "raw",
            "vcn": params.get("voice") or params.get("vcn") or s.get("voice") or s.get("vcn") or "xiaoyan",
            "tte": tte,
        }
        for key in ("auf", "sfl", "speed", "volume", "pitch", "bgs", "reg", "rdn", "ttp"):
            value = params.get(key, s.get(key))
            if value not in (None, ""):
                business[key] = value
        if business["aue"] == "lame":
            business.setdefault("sfl", 1)
        return business

    def _connect_target(self) -> tuple[str, dict[str, str]]:
        if self.api_password:
            # x-api-key 模式：控制台 APIPassword 直接放请求头
            return self.ws_url, {"x-api-key": self.api_password}
        return build_auth_url(self.ws_url, self.api_key, self.api_secret), {}

    async def _one_chunk(self, text_bytes: bytes, business: dict[str, Any]) -> tuple[bytes, str]:
        url, headers = self._connect_target()
        payload = {
            "common": {"app_id": self.app_id},
            "business": business,
            # 流式合成文本一次性发送，status 固定为 2
            "data": {"status": 2, "text": base64.b64encode(text_bytes).decode("ascii")},
        }
        audio = bytearray()
        sid = ""
        frames = 0
        async with ws_connect(url, headers) as ws:
            await asyncio.wait_for(
                ws.send(json.dumps(payload, ensure_ascii=False)), timeout=self.read_timeout
            )
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=self.read_timeout)
                frames += 1
                if frames > 10000:
                    raise RuntimeError("讯飞 TTS 响应帧数异常（>10000），已中止")
                if isinstance(raw, bytes) or not raw:
                    continue  # 未开启 output_proto=binary，忽略异常二进制帧
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                code = msg.get("code", 0)
                if str(code) not in ("0", "", "None"):
                    hint = error_hint(code)
                    raise RuntimeError(
                        f"讯飞 TTS 错误 {code}：{msg.get('message') or '未知错误'}"
                        + (f"（{hint}）" if hint else "")
                    )
                sid = msg.get("sid") or sid
                data = msg.get("data") or {}
                chunk = data.get("audio")
                if chunk:
                    audio.extend(base64.b64decode(chunk))
                if data.get("status") == 2:
                    break
            try:
                await ws.close(code=1000, reason="")
            except Exception:
                pass
        return bytes(audio), sid

    async def synthesize(self, text: str, params: dict[str, Any]) -> dict:
        params = params or {}
        if not text or not text.strip():
            raise ValueError("合成文本不能为空")
        tte_value, codec = tte_codec(params.get("tte") or self.settings.get("tte"))
        try:
            chunks = split_text(text, codec, int(params.get("chunk_bytes") or 7800))
        except UnicodeEncodeError as e:
            raise ValueError(f"文本编码 {tte_value} 失败：{e}") from e
        if not chunks:
            raise ValueError("合成文本为空")
        if len(chunks) > self.max_chunks:
            raise ValueError(
                f"文本过长，将切为 {len(chunks)} 段（上限 {self.max_chunks}）；"
                "请缩短文本或调大厂商配置中的 max_chunks"
            )
        business = self._business(params, tte_value)
        audio = bytearray()
        sid = ""
        for chunk in chunks:
            data, one_sid = await self._one_chunk(chunk.encode(codec), business)
            audio.extend(data)
            sid = one_sid or sid
        aue = str(business["aue"])
        return {
            "audio": bytes(audio),
            "sid": sid,
            "chunks": len(chunks),
            "content_type": content_type_for(aue),
            "sample_rate": sample_rate_for(str(business.get("auf") or "")),
            "voice": str(business["vcn"]),
            "aue": aue,
        }


_coze_client: httpx.AsyncClient | None = None


def _coze_http() -> httpx.AsyncClient:
    global _coze_client
    if _coze_client is None or _coze_client.is_closed:
        _coze_client = httpx.AsyncClient(follow_redirects=True)
    return _coze_client


async def close_coze_client() -> None:
    global _coze_client
    if _coze_client is not None:
        await _coze_client.aclose()
        _coze_client = None


class CozeTTSProvider(TTSProvider):
    """扣子 Coze 在线语音合成 + 音色列表。

    与讯飞适配器的差异：Coze 用 PAT（Bearer）鉴权、JSON 请求、同步返回音频二进制，
    且单次文本上限 1024 字节。网关沿用既有长文本切分逻辑，返回统一 TTSResult。
    """

    type = "coze"
    label = "扣子 Coze 语音合成"
    required_credentials = ("access_token",)
    supports_voices = True
    DEFAULT_VOICE_ID = "7426720361733046281"  # 柔美女友
    FORMATS = {
        "wav": "audio/wav",
        "pcm": "audio/pcm",
        "mp3": "audio/mpeg",
        "ogg_opus": "audio/ogg",
    }
    LEGACY_AUE = {
        "raw": "pcm", "lame": "mp3", "mp3": "mp3", "wav": "wav",
        "opus": "ogg_opus", "opus-wb": "ogg_opus", "ogg_opus": "ogg_opus",
    }

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.token = coze_token(self)
        self.speech_url = coze_api_url(self.settings, "speech_path", "/v1/audio/speech")
        self.voices_url = coze_api_url(self.settings, "voices_path", "/v1/audio/voices")
        self.max_chunks = int(self.settings.get("max_chunks") or 20)

    def _format(self, params: dict) -> str:
        legacy = self.LEGACY_AUE.get(str(params.get("aue") or "").lower())
        fmt = (params.get("audio_format") or self.settings.get("audio_format")
               or self.settings.get("response_format") or legacy or "mp3")
        fmt = str(fmt).lower()
        return fmt if fmt in self.FORMATS else "mp3"

    def _voice(self, params: dict) -> str:
        return str(params.get("voice_id") or params.get("voice") or params.get("vcn")
                   or self.settings.get("voice_id") or self.settings.get("voice")
                   or self.DEFAULT_VOICE_ID)

    def _speed(self, params: dict):
        value = params.get("speed_ratio")
        if value is None and params.get("speed") is not None:
            raw = float(params["speed"])
            # 兼容旧 speed：0~3 视为倍率，0~100 映射到 0.5~2
            value = raw if raw <= 3 else round(0.5 + min(max(raw, 0), 100) / 100 * 1.5, 2)
        return float(value) if value not in (None, "") else None

    def _body(self, text: str, fmt: str, params: dict) -> dict:
        body: dict[str, Any] = {"input": text, "voice_id": self._voice(params), "response_format": fmt}
        speed = self._speed(params)
        if speed is not None:
            body["speed"] = speed
        for key in ("sample_rate", "loudness_rate", "emotion", "emotion_scale", "context_texts"):
            value = params.get(key, self.settings.get(key))
            if value not in (None, ""):
                body[key] = value
        return body

    async def _request_audio(self, text: str, fmt: str, params: dict) -> tuple[bytes, str]:
        resp = await _coze_http().post(
            self.speech_url,
            headers=coze_auth_headers(self.token),
            json=self._body(text, fmt, params),
            timeout=httpx_timeout(self.provider),
        )
        if resp.status_code >= 400:
            try:
                js = resp.json()
            except Exception:
                snippet = " ".join((resp.text or "").split())[:300]
                raise RuntimeError(f"Coze 语音合成 HTTP {resp.status_code}：{snippet}")
            coze_check(js, "Coze 语音合成")
            raise RuntimeError(f"Coze 语音合成 HTTP {resp.status_code}")
        if "json" in resp.headers.get("content-type", "").lower():
            coze_check(resp.json(), "Coze 语音合成")
            raise RuntimeError("Coze 语音合成未返回音频数据")
        if not resp.content:
            raise RuntimeError("Coze 语音合成返回空音频")
        logid = resp.headers.get("X-Tt-Logid", "")
        return resp.content, logid

    @staticmethod
    def _merge(blobs: list[bytes], fmt: str, default_rate: int) -> tuple[bytes, str, int]:
        content_type = CozeTTSProvider.FORMATS[fmt]
        if len(blobs) == 1:
            rate = default_rate
            if fmt == "wav":
                try:
                    with wave.open(io.BytesIO(blobs[0]), "rb") as w:
                        rate = w.getframerate()
                except Exception:
                    pass
            return blobs[0], content_type, rate
        if fmt == "wav":
            # 多段 WAV 不能简单拼接：解出 PCM 后重建单一 WAV 头
            frames = bytearray()
            channels = sampwidth = rate = None
            for blob in blobs:
                with wave.open(io.BytesIO(blob), "rb") as w:
                    channels, sampwidth, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
                    frames.extend(w.readframes(w.getnframes()))
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(channels or 1)
                w.setsampwidth(sampwidth or 2)
                w.setframerate(rate or default_rate)
                w.writeframes(bytes(frames))
            return buf.getvalue(), content_type, rate or default_rate
        return b"".join(blobs), content_type, default_rate

    async def synthesize(self, text: str, params: dict[str, Any]) -> dict:
        params = params or {}
        if not text or not text.strip():
            raise ValueError("合成文本不能为空")
        limit = min(1000, max(100, int(params.get("chunk_bytes") or 1000)))
        chunks = split_text(text, "utf-8", limit)
        if not chunks:
            raise ValueError("合成文本为空")
        if len(chunks) > self.max_chunks:
            raise ValueError(
                f"文本过长，将切为 {len(chunks)} 段（Coze 单次上限 1024 字节，网关上限 {self.max_chunks} 段）"
            )
        fmt = self._format(params)
        results = [await self._request_audio(chunk, fmt, params) for chunk in chunks]
        blobs = [item[0] for item in results]
        sid = next((item[1] for item in results if item[1]), "")
        audio, content_type, rate = self._merge(blobs, fmt, int(params.get("sample_rate") or 24000))
        return {
            "audio": audio,
            "sid": sid,
            "chunks": len(chunks),
            "content_type": content_type,
            "sample_rate": rate,
            "voice": self._voice(params),
            "aue": fmt,
        }

    async def list_voices(self, params: dict[str, Any] | None = None) -> dict:
        params = params or {}
        query: dict[str, Any] = {}
        for key in ("filter_system_voice", "model_type", "voice_state", "page_num", "page_size"):
            value = params.get(key, self.settings.get(key))
            if value not in (None, ""):
                query[key] = value
        resp = await _coze_http().get(
            self.voices_url,
            headers=coze_auth_headers(self.token, "application/json"),
            params=query,
            timeout=httpx_timeout(self.provider),
        )
        if resp.status_code >= 400:
            try:
                js = resp.json()
            except Exception:
                snippet = " ".join((resp.text or "").split())[:300]
                raise RuntimeError(f"Coze 音色列表 HTTP {resp.status_code}：{snippet}")
            coze_check(js, "Coze 音色列表")
            raise RuntimeError(f"Coze 音色列表 HTTP {resp.status_code}")
        js = coze_check(resp.json(), "Coze 音色列表")
        data = js.get("data") or {}
        voices = []
        for item in data.get("voice_list") or []:
            row = dict(item)
            row.setdefault("id", item.get("voice_id"))
            row.setdefault("label", item.get("name"))
            voices.append(row)
        return {
            "voices": voices,
            "has_more": bool(data.get("has_more")),
            "page_num": int(params.get("page_num") or 1),
            "page_size": int(params.get("page_size") or 100),
            "raw": js if params.get("with_raw") else None,
        }
