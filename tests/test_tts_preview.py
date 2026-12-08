"""TTS 配置即测试听数据回归：PCM→WAV 封装、容器直传、超限跳过。

运行：.venv\\Scripts\\python.exe -m tests.test_tts_preview
"""
from __future__ import annotations

import asyncio
import base64
import io
import wave

import app.services.tts.service as svc
from app.services.tts.service import _MAX_PREVIEW_BYTES, _playable_audio, test_provider

PASSED: list[str] = []


def expect(cond: bool, label: str, extra: str = "") -> None:
    if cond:
        PASSED.append(label)
        print(f"  [PASS] {label}")
    else:
        raise AssertionError(f"[FAIL] {label} :: {extra}")


print("\n== 音频格式转换 ==")
pcm = (b"\x01\x00" * 1600)  # 1600 帧 16bit 单声道
data, mime, name = _playable_audio(pcm, "audio/L16;rate=16000", 16000)
expect(data[:4] == b"RIFF" and mime == "audio/wav" and name == "tts-test.wav",
       "讯飞裸 PCM 封装为 WAV", f"{mime} {name}")
with wave.open(io.BytesIO(data), "rb") as wav:
    expect(wav.getframerate() == 16000 and wav.getnchannels() == 1 and wav.getsampwidth() == 2,
           "WAV 头参数正确", str((wav.getframerate(), wav.getnchannels(), wav.getsampwidth())))
    expect(wav.readframes(1600) == pcm, "PCM 帧数据无损", str(len(data)))

mp3, mime, name = _playable_audio(b"FAKE-MP3", "audio/mpeg", 24000)
expect(mp3 == b"FAKE-MP3" and mime == "audio/mpeg" and name == "tts-test.mp3",
       "Coze MP3 原样透传", f"{mime} {name}")
ogg, mime, _ = _playable_audio(b"OGGDATA", "audio/ogg;codecs=opus", 24000)
expect(ogg == b"OGGDATA" and mime == "audio/ogg", "Ogg 原样透传并映射 MIME", mime)

print("\n== 配置即测返回 ==")


class FakeInst:
    def __init__(self, audio: bytes, content_type: str, sample_rate: int = 16000):
        self.audio = audio
        self.content_type = content_type
        self.sample_rate = sample_rate

    async def synthesize(self, text: str, params: dict) -> dict:
        return {
            "audio": self.audio, "content_type": self.content_type,
            "sample_rate": self.sample_rate, "voice": "x4_xiaoyan", "sid": "sid-test",
        }


original = svc.get_instance
try:
    svc.get_instance = lambda provider: FakeInst(pcm, "audio/L16;rate=16000", 16000)
    out = asyncio.run(test_provider(None, object(), params={"text": "试听测试"}))
    expect(out["ok"], "小音频配置即测成功", str(out)[:200])
    detail = out["detail"]
    expect(base64.b64decode(detail["audio_base64"])[:4] == b"RIFF"
           and detail["audio_mime"] == "audio/wav",
           "detail 中附带浏览器可播的 WAV", str(detail)[:200])

    svc.get_instance = lambda provider: FakeInst(b"X" * (_MAX_PREVIEW_BYTES + 1), "audio/mpeg", 24000)
    out = asyncio.run(test_provider(None, object(), params={"text": "超长音频"}))
    expect(out["ok"] and "audio_base64" not in out["detail"]
           and "preview_skipped" in out["detail"],
           "超过 2MB 的音频跳过试听数据", str(out["detail"])[:200])
finally:
    svc.get_instance = original

print(f"\n✅ 全部通过：{len(PASSED)} 项")
