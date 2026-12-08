"""ASR 提供商适配器。

当前实现：讯飞开放平台「录音文件转写（标准版）」LFASR v2、
讯飞「语音听写（流式版）」WebSocket、扣子 Coze 语音识别。
统一约定：``submit`` 创建转写订单，``query`` 查询订单并解析为全文 + 分句。
"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any, Optional

import httpx

from app.core.models import Provider
from app.core.providers import get_credentials, httpx_timeout, provider_settings
from app.services.coze import api_url as coze_api_url
from app.services.coze import auth_headers as coze_auth_headers
from app.services.coze import check_response as coze_check
from app.services.coze import get_token as coze_token
from app.services.coze import logid_of as coze_logid
from app.services.asr.sign import (
    DEFAULT_RESULT_URL,
    DEFAULT_UPLOAD_URL,
    UPLOAD_OPTION_KEYS,
    error_hint,
    fail_type_hint,
    signa as make_signa,
)
from app.services.asr.dictation import (
    DEFAULT_WS_URL as DICTATION_WS_URL,
    MAX_SECONDS as DICTATION_MAX_SECONDS,
    decode_wav_pcm,
    error_hint as dictation_error_hint,
    frame_audio,
    pcm_seconds,
    result_text,
)
from app.services.tts.sign import build_auth_url
from app.services.tts.providers import ws_connect

_client: Optional[httpx.AsyncClient] = None


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(30.0), follow_redirects=True)
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


class MissingCredentials(RuntimeError):
    """提供商缺少必填凭证。"""


class ASRProvider(ABC):
    type: str = "base"
    label: str = "Base"
    required_credentials: tuple[str, ...] = ()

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
    async def submit(
        self,
        audio: bytes | None,
        filename: str,
        language: str,
        duration: int,
        options: dict[str, Any],
    ) -> dict:
        """创建转写订单，返回 {order_id, estimate_ms, raw}。"""

    @abstractmethod
    async def query(
        self,
        order_id: str,
        result_type: str,
        options: dict[str, Any] | None = None,
    ) -> dict:
        """查询订单，返回 {status, text, segments, fail_type, estimate_ms, raw}。"""

    async def _request(self, method: str, url: str, **kwargs):
        headers = kwargs.pop("headers", {}) or {}
        headers.setdefault("User-Agent", "Simple-Gateway/1.0")
        kwargs.setdefault("timeout", httpx_timeout(self.provider))
        resp = await get_client().request(method, url, headers=headers, **kwargs)
        if resp.status_code >= 400:
            snippet = " ".join((resp.text or "").split())[:300]
            raise RuntimeError(f"{self.label} 上游返回 HTTP {resp.status_code}：{snippet}")
        return resp


def _param_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _extra_params(settings: dict) -> dict:
    """读取「高级参数」JSON（后台表单里是字符串）。"""
    raw = settings.get("extra_params") or {}
    if isinstance(raw, str):
        try:
            return json.loads(raw) or {}
        except Exception:
            return {}
    return dict(raw) if isinstance(raw, dict) else {}


def wav_duration_seconds(audio: bytes | None) -> int | None:
    """从标准 WAV 头推算时长（秒）；非 WAV 返回 None，由调用方传入 duration。"""
    if not audio or len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    pos, fmt, data_size = 12, None, None
    while pos + 8 <= len(audio) and pos < 8192:
        chunk_id = audio[pos:pos + 4]
        size = int.from_bytes(audio[pos + 4:pos + 8], "little")
        body = audio[pos + 8:pos + 8 + min(size, 64)]
        if chunk_id == b"fmt " and len(body) >= 16:
            fmt = struct.unpack_from("<HHIIHH", body, 0)
        elif chunk_id == b"data":
            data_size = size
        pos += 8 + size + (size & 1)
    if not fmt or not data_size:
        return None
    channels, rate, bits = fmt[1], fmt[2], fmt[5]
    if not channels or not rate or not bits:
        return None
    seconds = data_size / (rate * channels * bits / 8)
    return max(1, int(round(seconds)))


def parse_order_result(order_result: Any) -> tuple[str, list[dict]]:
    """把讯飞 orderResult（嵌套 JSON 字符串）解析成全文与分句。

    ``lattice`` 是顺滑后的结果；只有 ``lattice2`` 时（未开启顺滑）用它兜底。
    """
    if isinstance(order_result, str):
        try:
            order_result = json.loads(order_result)
        except Exception:
            return "", []
    if not isinstance(order_result, dict):
        return "", []

    lattices = order_result.get("lattice") or []
    if not lattices:
        lattices = order_result.get("lattice2") or []

    segments: list[dict] = []
    for item in lattices:
        best = item.get("json_1best") if isinstance(item, dict) else None
        if isinstance(best, str):
            try:
                best = json.loads(best)
            except Exception:
                continue
        st = (best or {}).get("st") or {}
        parts: list[str] = []
        for group in st.get("rt") or []:
            for word in group.get("ws") or []:
                candidates = word.get("cw") or []
                if candidates:
                    parts.append(str(candidates[0].get("w") or ""))
        text = "".join(parts)
        if not text:
            continue
        try:
            start_ms = int(st.get("bg") or 0)
            end_ms = int(st.get("ed") or 0)
        except (TypeError, ValueError):
            start_ms = end_ms = 0
        segments.append({
            "text": text,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "speaker": str(st.get("rl") or ""),
        })

    return "\n".join(s["text"] for s in segments), segments


class IflytekASRProvider(ASRProvider):
    """讯飞录音文件转写（标准版），上传 + getResult 两步走。"""

    type = "iflytek"
    label = "讯飞录音文件转写"
    required_credentials = ("app_id", "secret_key")

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.app_id = str(self._cred("app_id"))
        self.secret_key = str(self._cred("secret_key"))
        self.upload_url = self.settings.get("upload_url") or DEFAULT_UPLOAD_URL
        self.result_url = self.settings.get("result_url") or DEFAULT_RESULT_URL
        self.upload_mode = self.settings.get("upload_mode") or "stream"
        self.default_language = self.settings.get("language") or "cn"
        self.default_result_type = self.settings.get("result_type") or "transfer"

    def _check(self, js: dict) -> None:
        code = js.get("code")
        if str(code) in ("000000", "0", ""):
            return
        hint = error_hint(code)
        desc = js.get("descInfo") or js.get("message") or "未知错误"
        raise RuntimeError(f"讯飞转写错误 {code}：{desc}" + (f"（{hint}）" if hint else ""))

    def _auth_params(self) -> dict:
        ts = str(int(time.time()))
        return {
            "appId": self.app_id,
            "ts": ts,
            "signa": make_signa(self.app_id, self.secret_key, ts),
        }

    async def submit(self, audio, filename, language, duration, options) -> dict:
        options = options or {}
        params = self._auth_params()
        params["fileName"] = filename or "audio.wav"
        params["language"] = language or self.default_language
        params["duration"] = str(int(duration or 200))
        params["fileSize"] = str(len(audio) if audio is not None else 0)

        extra = _extra_params(self.settings)
        extra.update(options)
        for key in UPLOAD_OPTION_KEYS:
            if key in extra and extra[key] not in (None, ""):
                params[key] = _param_value(extra[key])

        # 外链模式：音频放 audioUrl 而不是 body；fileSize 不校验，可传 0
        if audio is None:
            url = extra.get("audioUrl") or options.get("audio_url")
            if not url:
                raise ValueError("外链转写缺少 audioUrl")
            params["audioMode"] = "urlLink"
            params["audioUrl"] = str(url)
            params["fileSize"] = "0"

        kwargs: dict[str, Any] = {"params": params}
        if audio is not None:
            if self.upload_mode == "multipart":
                kwargs["files"] = {"file": (params["fileName"], bytes(audio), "application/octet-stream")}
            else:
                # 官方文档：音频流放 body，Content-Type: application/octet-stream
                kwargs["content"] = bytes(audio)
                kwargs["headers"] = {"Content-Type": "application/octet-stream"}
        else:
            kwargs["headers"] = {"Content-Type": "application/json"}

        resp = await self._request("POST", self.upload_url, **kwargs)
        js = resp.json()
        self._check(js)
        content = js.get("content") or {}
        order_id = content.get("orderId")
        if not order_id:
            raise RuntimeError(f"讯飞转写上传成功但未返回 orderId：{str(js)[:300]}")
        return {
            "order_id": str(order_id),
            "estimate_ms": int(content.get("taskEstimateTime") or 0),
            "raw": js,
        }

    async def query(self, order_id, result_type, options=None) -> dict:
        params = self._auth_params()
        params["orderId"] = order_id
        params["resultType"] = result_type or self.default_result_type
        # 官方 demo：参数拼在 URL query，POST 空体（文档示例亦如此）
        resp = await self._request(
            "POST", self.result_url, params=params, headers={"Content-Type": "application/json"}
        )
        js = resp.json()
        self._check(js)
        content = js.get("content") or {}
        info = content.get("orderInfo") or {}
        try:
            status = int(info.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        try:
            fail_type = int(info.get("failType") or 0)
        except (TypeError, ValueError):
            fail_type = 0
        if status == -1:
            hint = fail_type_hint(fail_type)
            raise RuntimeError(
                f"讯飞转写任务失败（failType={fail_type}）" + (f"：{hint}" if hint else "")
            )
        text, segments = parse_order_result(content.get("orderResult"))
        return {
            "status": status,
            "text": text if status == 4 else "",
            "segments": segments if status == 4 else [],
            "fail_type": fail_type,
            "estimate_ms": int(content.get("taskEstimateTime") or info.get("taskEstimateTime") or 0),
            "raw": js,
        }


class CozeASRProvider(ASRProvider):
    """扣子 Coze 语音识别（同步 multipart 接口）。

    Coze 的 ``/v1/audio/transcriptions`` 一次请求即返回全文，没有订单概念。
    为保持网关既有 ASR 调用方式不变，这里在提交时同步完成识别并生成 ``order_id``，
    结果短期缓存在进程内；``wait=false`` 或按 order_id 查询均可复用现有语义。
    """

    type = "coze"
    label = "扣子 Coze 语音识别"
    required_credentials = ("access_token",)

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.token = coze_token(self)
        self.url = coze_api_url(self.settings, "transcription_path", "/v1/audio/transcriptions")
        self.file_field = str(self.settings.get("file_field") or "file")
        self.max_bytes = int(self.settings.get("max_audio_mb") or 10) * 1024 * 1024
        self._orders: dict[str, dict] = {}
        self._order_keys: list[str] = []

    def _remember(self, data: dict) -> str:
        order_id = f"coze-{uuid.uuid4().hex}"
        self._orders[order_id] = dict(data)
        self._order_keys.append(order_id)
        while len(self._order_keys) > 500:
            old = self._order_keys.pop(0)
            self._orders.pop(old, None)
        return order_id

    async def submit(
        self,
        audio: bytes | None,
        filename: str,
        language: str,
        duration: int,
        options: dict[str, Any],
    ) -> dict:
        options = options or {}
        if audio is None:
            url = options.get("audio_url") or _extra_params(self.settings).get("audio_url")
            if not url:
                raise ValueError("Coze 转写需要提供音频文件或 audio_url")
            resp = await self._request("GET", str(url))
            audio = resp.content
        if not audio:
            raise ValueError("音频文件为空")
        if len(audio) > self.max_bytes:
            raise ValueError("音频超过 Coze 单文件 10MB 上限")

        name = filename or "audio.wav"
        if "." not in name:
            name += ".wav"
        try:
            resp = await self._request(
                "POST",
                self.url,
                headers=coze_auth_headers(self.token),
                files={self.file_field: (name, bytes(audio), "application/octet-stream")},
            )
            js = resp.json()
        except ValueError as e:
            raise RuntimeError(f"Coze 语音识别返回非 JSON：{e}") from e
        coze_check(js, "Coze 语音识别")
        text = str(((js.get("data") or {}).get("text")) or "")
        payload = {
            "status": 4,
            "text": text,
            "segments": [],
            "fail_type": 0,
            "estimate_ms": 0,
            "raw": js,
            "logid": coze_logid(js),
        }
        order_id = self._remember(payload)
        return {
            "order_id": order_id,
            "estimate_ms": 0,
            "text": text,
            "status": 4,
            "raw": js,
        }

    async def query(
        self,
        order_id: str,
        result_type: str,
        options: dict[str, Any] | None = None,
    ) -> dict:
        data = self._orders.get(str(order_id))
        if data is None:
            raise RuntimeError(
                "Coze 转写为同步接口，结果仅在本次进程内短期保留；"
                "请重新提交音频，或在提交后立即用该 order_id 查询"
            )
        return dict(data)


class XiaoyouASRProvider(ASRProvider):
    """小友本地 ASR 服务（xiaoyou-asr-service / faster-whisper）。

    ``POST /asr/transcribe`` 用 ``x-api-key`` 内部密钥鉴权、multipart 上传音频，
    一次请求即返回全文与分句（秒）。与 Coze 一样没有订单概念，这里在提交时
    同步完成识别并生成 ``xyasr-`` 前缀 order_id，结果进程内短期缓存，
    复用 /v1/asr/transcribe* 与 /v1/asr/result 的统一调用方式。
    """

    type = "xiaoyou"
    label = "小友本地 ASR（faster-whisper）"
    required_credentials = ("api_key",)

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.api_key = str(self._cred("api_key") or "")
        base = str(self.settings.get("base_url") or "http://asr-service:51002").rstrip("/")
        self.transcribe_url = base + "/" + str(
            self.settings.get("transcribe_path") or "/asr/transcribe"
        ).lstrip("/")
        self.health_url = base + "/" + str(
            self.settings.get("health_path") or "/asr/health"
        ).lstrip("/")
        self.file_field = str(self.settings.get("file_field") or "file")
        self.max_bytes = int(self.settings.get("max_audio_mb") or 600) * 1024 * 1024
        self.timeout_sec = float(self.settings.get("timeout_sec") or 300)
        self._orders: dict[str, dict] = {}
        self._order_keys: list[str] = []

    def _timeout(self) -> httpx.Timeout:
        # CPU 推理长音频可能远超默认 120s，但连接阶段仍需快速失败
        return httpx.Timeout(self.timeout_sec, connect=10)

    def _check(self, js: dict) -> None:
        code = str(js.get("code", 0))
        if code in ("0", "", "None"):
            return
        raise RuntimeError(f"小友本地 ASR 返回错误：{js.get('message') or '未知错误'}（code={code}）")

    async def check(self) -> str:
        """配置即测走健康检查：本地服务会拒绝无语音的正弦波测试音频。"""
        resp = await self._request(
            "GET", self.health_url,
            headers={"x-api-key": self.api_key}, timeout=self._timeout(),
        )
        try:
            js = resp.json()
        except ValueError as e:
            raise RuntimeError(f"小友本地 ASR 健康检查返回非 JSON：{e}") from e
        self._check(js)
        data = js.get("data") or {}
        if not data.get("model_loaded"):
            raise RuntimeError("小友本地 ASR 模型尚未加载完成，请稍后重试")
        model = data.get("model_size") or data.get("model") or "unknown"
        version = data.get("version") or "?"
        return f"模型 {model} 已加载（服务版本 {version}）"

    def _remember(self, data: dict) -> str:
        order_id = f"xyasr-{uuid.uuid4().hex}"
        self._orders[order_id] = dict(data)
        self._order_keys.append(order_id)
        while len(self._order_keys) > 500:
            old = self._order_keys.pop(0)
            self._orders.pop(old, None)
        return order_id

    async def submit(
        self,
        audio: bytes | None,
        filename: str,
        language: str,
        duration: int,
        options: dict[str, Any],
    ) -> dict:
        options = options or {}
        if audio is None:
            url = options.get("audio_url") or _extra_params(self.settings).get("audio_url")
            if not url:
                raise ValueError("小友本地 ASR 需要提供音频文件或 audio_url")
            resp = await self._request("GET", str(url), timeout=self._timeout())
            audio = resp.content
        if not audio:
            raise ValueError("音频文件为空")
        if len(audio) > self.max_bytes:
            raise ValueError(f"音频超过小友本地 ASR 单文件 {self.max_bytes // 1024 // 1024}MB 上限")

        name = filename or "audio.wav"
        if "." not in name:
            name += ".wav"
        try:
            resp = await self._request(
                "POST", self.transcribe_url,
                headers={"x-api-key": self.api_key},
                files={self.file_field: (name, bytes(audio), "application/octet-stream")},
                timeout=self._timeout(),
            )
            js = resp.json()
        except ValueError as e:
            raise RuntimeError(f"小友本地 ASR 返回非 JSON：{e}") from e
        self._check(js)
        data = js.get("data") or {}
        text = str(data.get("text") or "")
        segments: list[dict] = []
        for seg in data.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            try:
                start_ms = int(float(seg.get("start") or 0) * 1000)
                end_ms = int(float(seg.get("end") or 0) * 1000)
            except (TypeError, ValueError):
                start_ms = end_ms = 0
            segments.append({
                "text": str(seg.get("text") or ""),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "speaker": str(seg.get("speaker") or ""),
            })
        payload = {
            "status": 4,
            "text": text,
            "segments": segments,
            "fail_type": 0,
            "estimate_ms": 0,
            "raw": js,
        }
        order_id = self._remember(payload)
        return {
            "order_id": order_id,
            "estimate_ms": 0,
            "text": text,
            "status": 4,
            "raw": js,
        }

    async def query(
        self,
        order_id: str,
        result_type: str,
        options: dict[str, Any] | None = None,
    ) -> dict:
        data = self._orders.get(str(order_id))
        if data is None:
            raise RuntimeError(
                "小友本地 ASR 为同步接口，结果仅在本次进程内短期保留；"
                "请重新提交音频，或在提交后立即用该 order_id 查询"
            )
        return dict(data)


class IflytekDictationASRProvider(ASRProvider):
    """讯飞「语音听写（流式版）」WebSocket 适配器。

    听写是一次性同步会话：submit 内完成握手、分帧发送、流式结果拼接，
    然后像 Coze 一样生成 ``iflydict-`` 前缀 order_id 并在进程内短期缓存结果，
    复用 /v1/asr/transcribe* 与 /v1/asr/result 的统一调用方式。

    凭证与在线 TTS 相同：app_id + api_key + api_secret（32 位）。
    音频最长 60 秒、8k/16k 16bit 单声道；WAV 会自动归一化为 pcm。
    """

    type = "iflytek_dictation"
    label = "讯飞语音听写（流式版）"
    required_credentials = ("app_id", "api_key", "api_secret")

    def __init__(self, provider: Provider):
        super().__init__(provider)
        self.app_id = str(self._cred("app_id"))
        self.api_key = str(self._cred("api_key") or self._cred("api_password") or "")
        self.api_secret = str(self._cred("api_secret") or "")
        self.api_password = str(self._cred("api_password") or "")
        self.ws_url = str(self.settings.get("ws_url") or DICTATION_WS_URL)
        self.language = str(self.settings.get("language") or "zh_cn")
        self.domain = str(self.settings.get("domain") or "iat")
        self.accent = str(self.settings.get("accent") or "mandarin")
        self.encoding = str(self.settings.get("encoding") or "raw")
        self.sample_rate = int(self.settings.get("sample_rate") or 16000)
        self.frame_bytes = int(self.settings.get("frame_bytes") or 8000)
        self.frame_interval = float(self.settings.get("frame_interval") or 0.04)
        self.dynamic = bool(self.settings.get("dwa")) or str(self.settings.get("dwa") or "") == "wpgs"
        self.ptt = self.settings.get("ptt")
        self.read_timeout = float(self.settings.get("read_timeout") or 60)
        self._orders: dict[str, dict] = {}
        self._order_keys: list[str] = []

    def _remember(self, data: dict) -> str:
        order_id = f"iflydict-{uuid.uuid4().hex}"
        self._orders[order_id] = dict(data)
        self._order_keys.append(order_id)
        while len(self._order_keys) > 500:
            old = self._order_keys.pop(0)
            self._orders.pop(old, None)
        return order_id

    def _business(self, params: dict) -> dict:
        business: dict[str, Any] = {
            "language": str(params.get("language") or self.language),
            "domain": self.domain,
            "accent": self.accent,
        }
        if self.dynamic:
            business["dwa"] = "wpgs"
        ptt = params.get("ptt", self.ptt)
        if ptt is not None:
            business["ptt"] = int(ptt)
        return business

    async def submit(
        self,
        audio: bytes | None,
        filename: str,
        language: str,
        duration: int,
        options: dict[str, Any],
    ) -> dict:
        options = options or {}
        decoded = decode_wav_pcm(audio or b"") if audio else None
        rate = self.sample_rate
        if audio:
            pcm = decoded[0] if decoded is not None else bytes(audio)
            if decoded is not None:
                rate = decoded[1]
        else:
            pcm = b""
        if not pcm:
            raise ValueError("音频为空，无法进行语音听写")

        seconds = pcm_seconds(len(pcm), rate)
        if seconds > DICTATION_MAX_SECONDS:
            raise ValueError(
                f"语音听写单次最长 {DICTATION_MAX_SECONDS} 秒，当前约 {int(seconds)} 秒；"
                "长音频请改用「录音文件转写」厂商"
            )
        if rate not in (8000, 16000):
            raise ValueError("语音听写仅支持 8k/16k 采样率的音频")

        frames = frame_audio(pcm, self.frame_bytes)
        if not frames:
            raise ValueError("音频分帧后为空")
        sid = ""
        text_parts: list[str] = []
        segments: list[dict] = []

        if self.api_password:
            url, headers = self.ws_url, {"x-api-key": self.api_password}
        else:
            url, headers = build_auth_url(self.ws_url, self.api_key, self.api_secret), {}

        try:
            async with ws_connect(url, headers) as ws:
                # 首帧携带 common + business（status=0）；后续音频帧 status=1；
                # 音频发完后单独发一帧 status=2 作为结束标识（与官方 demo 一致）。
                for idx, chunk in enumerate(frames):
                    payload: dict[str, Any] = {
                        "data": {
                            "status": 0 if idx == 0 else 1,
                            "format": f"audio/L16;rate={rate}",
                            "encoding": self.encoding,
                            "audio": base64.b64encode(chunk).decode("ascii"),
                        }
                    }
                    if idx == 0:
                        payload["common"] = {"app_id": self.app_id}
                        payload["business"] = self._business({"language": language} if language else {})
                    await asyncio.wait_for(
                        ws.send(json.dumps(payload, ensure_ascii=False)), timeout=self.read_timeout
                    )
                    if self.frame_interval > 0:
                        await asyncio.sleep(self.frame_interval)

                await asyncio.wait_for(
                    ws.send(json.dumps({"data": {"status": 2}}, ensure_ascii=False)),
                    timeout=self.read_timeout,
                )
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self.read_timeout)
                    if isinstance(raw, bytes) or not raw:
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    code = msg.get("code", 0)
                    if str(code) not in ("0", "", "None"):
                        hint = dictation_error_hint(code)
                        raise RuntimeError(
                            f"讯飞语音听写错误 {code}：{msg.get('message') or '未知错误'}"
                            + (f"（{hint}）" if hint else "")
                        )
                    sid = msg.get("sid") or sid
                    data = msg.get("data") or {}
                    piece = result_text(msg, self.dynamic, segments)
                    if piece and piece not in text_parts[-1:]:
                        text_parts.append(piece)
                    if data.get("status") == 2:
                        break
                try:
                    await ws.close(code=1000, reason="")
                except Exception:
                    pass
        except asyncio.TimeoutError as e:
            raise RuntimeError(f"讯飞语音听写读取超时（{int(self.read_timeout)}s）") from e

        if self.dynamic:
            text = "".join(str(seg.get("text") or "") for seg in segments)
        else:
            text = "".join(text_parts)
        payload = {
            "status": 4,
            "text": text,
            "segments": [],
            "fail_type": 0,
            "estimate_ms": 0,
            "raw": {"sid": sid, "text": text},
        }
        order_id = self._remember(payload)
        return {
            "order_id": order_id,
            "estimate_ms": 0,
            "text": text,
            "status": 4,
            "raw": payload["raw"],
        }

    async def query(
        self,
        order_id: str,
        result_type: str,
        options: dict[str, Any] | None = None,
    ) -> dict:
        data = self._orders.get(str(order_id))
        if data is None:
            raise RuntimeError(
                "语音听写为一次性会话，结果仅在本次进程内短期保留；"
                "请重新提交音频，或在提交后立即用该 order_id 查询"
            )
        return dict(data)
