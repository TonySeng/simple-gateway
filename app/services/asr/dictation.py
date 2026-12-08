"""讯飞「语音听写（流式版）」WebSocket 适配工具。

参考：https://www.xfyun.cn/doc/asr/voicedictation/API.html

与录音文件转写（LFASR，HTTP 上传 + 轮询）不同，语音听写是一次性 WebSocket 会话：
握手鉴权（与在线 TTS 相同的 HMAC-SHA256）→ 分帧发送音频 → 流式接收结果 → 结束帧。
网关把整个过程封装成一次 submit，对外仍复用 /v1/asr/* 的统一订单语义。

音频要求：8k/16k 采样率、16bit、单声道、pcm（或 speex / mp3）。
单次会话最长 60 秒。
"""
from __future__ import annotations

import array
import io
import json
import wave

DEFAULT_WS_URL = "wss://iat-api.xfyun.cn/v2/iat"
MAX_SECONDS = 60

# 语音听写常见错误码（ transcript of https://www.xfyun.cn/doc/asr/voicedictation/API.html#错误码 ）
ERROR_HINTS = {
    10005: "appid 授权失败：确认 appid 正确且已开通「语音听写（流式版）」服务",
    10006: "采样率参数获取失败，检查请求参数是否完整",
    10007: "采样率非法：仅支持 8000 / 16000",
    10009: "输入数据非法，检查音频编码与分帧是否符合协议",
    10010: "引擎授权不足，请在控制台提交工单",
    10014: "会话超时，请重试",
    10019: "session 超时：音频发完后请正常关闭连接，避免发送空音频",
    10043: "音频解码失败：确认 encoding 与实际音频格式一致（pcm/speex/mp3）",
    10044: "重置采样率失败，检查音频是否为 8k/16k 单声道",
    10101: "引擎会话已结束：收到末帧后不要继续发送数据",
    10109: "无效数据：音频过长或格式错误",
    10114: "会话超时：整个会话不能超过 60 秒",
    10139: "参数错误，检查 business 参数取值",
    10160: "请求数据不是合法 JSON",
    10161: "audio 字段 base64 解码失败",
    10163: "缺少必传参数或参数不合法（app_id/language/domain/accent）",
    10165: "客户端帧乱序或 status 非法：首帧必须为 status=0，末帧 status=2",
    10200: "读取数据超时：累计 10 秒未发送数据",
    10222: "网络异常，请稍后重试",
    10303: "协议解析失败，缺少参数",
    10313: "appid 为空：检查 common.app_id",
    10404: "无效三元组（language/domain/accent 组合不支持），检查参数或控制台授权",
    11200: "调用量超上限、功能未授权或已过期：检查套餐用量与方言/语种授权",
    11201: "日流控超限，可联系商务提高额度",
    11202: "秒级流控超限，请降低调用频率",
    11203: "授权过期，检查套餐有效期",
}


def error_hint(code) -> str:
    try:
        return ERROR_HINTS.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def decode_wav_pcm(audio: bytes) -> tuple[bytes, int] | None:
    """若输入是标准 WAV，返回 (16bit 单声道 pcm, 采样率)；否则返回 None。

    位宽不是 16bit 时转换到 16bit；多声道取平均合并为单声道；
    采样率不是 8k/16k 时线性重采样到 16k（上游仅支持这两档）。
    """
    if not audio or len(audio) < 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    try:
        with wave.open(io.BytesIO(audio), "rb") as w:
            rate = w.getframerate()
            channels = w.getnchannels()
            width = w.getsampwidth()
            frames = w.readframes(w.getnframes())
    except Exception:
        return None
    if not frames:
        return b"", 16000

    # 统一到 16bit 有符号小端样本序列
    samples = _to_int16(frames, width)
    if channels > 1:
        merged = array.array("h")
        for i in range(0, len(samples), channels):
            chunk = samples[i:i + channels]
            merged.append(int(sum(chunk) / len(chunk)))
        samples = merged
    if rate not in (8000, 16000):
        target = 16000
        samples = _resample(samples, rate, target)
        rate = target
    if sys_byteorder() != "little":
        samples.byteswap()
    return samples.tobytes(), rate


def _to_int16(frames: bytes, width: int) -> array.array:
    out = array.array("h")
    if width == 2:
        out.frombytes(frames)
        if sys_byteorder() != "little":
            out.byteswap()
        return out
    if width == 1:  # 8bit 无符号
        for b in frames:
            out.append((b - 128) * 256)
        return out
    if width == 4:  # 32bit 有符号
        raw = array.array("i")
        raw.frombytes(frames)
        if sys_byteorder() != "little":
            raw.byteswap()
        for v in raw:
            out.append(max(-32768, min(32767, int(v / 65536))))
        return out
    # 未知位宽：按 16bit 尽力解析
    out.frombytes(frames[:len(frames) // 2 * 2])
    return out


def _resample(samples: array.array, src: int, dst: int) -> array.array:
    """线性插值重采样（仅用于把非 8k/16k 输入规整到 16k）。"""
    if src == dst or not samples:
        return samples
    n = int(len(samples) * dst / src)
    out = array.array("h", [0]) * n
    ratio = src / dst
    for i in range(n):
        pos = i * ratio
        j = int(pos)
        frac = pos - j
        a = samples[j] if j < len(samples) else (samples[-1] if samples else 0)
        b = samples[j + 1] if j + 1 < len(samples) else a
        out[i] = int(a + (b - a) * frac)
    return out


def sys_byteorder() -> str:
    import sys
    return sys.byteorder


def pcm_seconds(pcm_bytes: int, rate: int) -> float:
    """按 16bit 单声道估算音频时长（秒）。"""
    return pcm_bytes / 2.0 / max(1, rate)


def frame_audio(pcm: bytes, frame_bytes: int) -> list[bytes]:
    """按固定字节数切分音频帧。"""
    size = max(640, int(frame_bytes or 8000))
    size = size - size % 2  # 16bit 对齐
    return [pcm[i:i + size] for i in range(0, len(pcm), size)]


def result_text(payload: dict, dynamic: bool, segments: list[dict]) -> str:
    """从一个识别响应里提取文本；开启动态修正时按 pgs/rg 替换历史片段。

    dynamic=False 时每片是对前片的追加，直接拼即可。
    dynamic=True 时 pgs='rpl' 表示按 rg=[start,end] 替换第 start~end 片（1-based），
    pgs='apd' 表示追加。
    """
    data = payload.get("data") or {}
    result = data.get("result") or {}
    rows = result.get("ws") or []
    if not rows:
        return ""
    words: list[str] = []
    for row in rows:
        for cw in row.get("cw") or []:
            words.append(str(cw.get("w") or ""))
    piece = "".join(words)
    if not piece:
        return ""
    if dynamic and str(result.get("pgs") or "") == "rpl":
        rg = result.get("rg") or []
        try:
            start, end = int(rg[0]), int(rg[1])
        except (IndexError, TypeError, ValueError):
            segments.append({"text": piece})
            return piece
        start = max(1, start)
        end = max(start, end)
        lo, hi = start - 1, end
        while len(segments) < hi:
            segments.append({"text": ""})
        segments[lo:hi] = [{"text": piece}]
        return ""
    segments.append({"text": piece})
    return piece
