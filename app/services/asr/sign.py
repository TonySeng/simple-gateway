"""讯飞录音文件转写（LFASR v2）鉴权与错误码。

参考：https://www.xfyun.cn/doc/asr/ifasr_new/API.html

signa = base64( HmacSHA1( key=secret_key, msg=MD5(appId + ts) 的 32 位十六进制串 ) )
注意 msg 是 MD5 的**十六进制文本**参与 HMAC，不是 MD5 的原始 16 字节。
用文档示例 appid=595f23df / ts=1512041814 / secret=d9f4aa7e... 可复现
"IrrzsJeOFk1NGfJHW6SkHUoN9CU="。
"""
from __future__ import annotations

import base64
import hashlib
import hmac

DEFAULT_HOST = "raasr.xfyun.cn"
DEFAULT_UPLOAD_URL = f"https://{DEFAULT_HOST}/v2/api/upload"
DEFAULT_RESULT_URL = f"https://{DEFAULT_HOST}/v2/api/getResult"

# upload 接口允许透传的业务参数（白名单，避免把无关字段送给上游）
UPLOAD_OPTION_KEYS = (
    "language", "audioMode", "audioUrl", "callbackUrl", "hotWord", "candidate",
    "roleType", "roleNum", "pd", "standardWav", "languageType", "trackMode",
    "transLanguage", "transMode", "eng_seg_max", "eng_seg_min", "eng_seg_weight",
    "eng_smoothproc", "eng_colloqproc", "eng_vad_mdn", "eng_vad_margin", "eng_rlang",
)

ERROR_HINTS = {
    26600: "转写业务通用错误，检查请求参数是否正确",
    26601: "非法应用信息，检查 appId 是否正确",
    26602: "任务 ID 不存在",
    26603: "接口访问频率受限（同一 appId 建议低于 20 次/秒）",
    26604: "获取结果次数超过限制（最多 100 次）",
    26605: "任务正在处理中，请稍后重试",
    26606: "空音频，请检查文件内容",
    26607: "转写语种未授权或已过有效期，请在控制台开通对应语种",
    26610: "请求参数错误",
    26621: "预处理文件大小受限（500M）",
    26622: "预处理音频时长受限（5 小时）",
    26623: "预处理音频格式受限",
    26625: "预处理服务时长不足，请在控制台购买或领取时长包",
    26631: "音频文件大小受限（500M）",
    26632: "音频时长受限（5 小时）",
    26633: "音频服务时长不足，请在控制台购买或领取时长包",
    26634: "文件下载失败（外链模式检查 audioUrl 是否可访问）",
    26635: "文件长度校验失败（fileSize 与真实大小不一致）",
    26640: "文件上传失败",
    26641: "上传分片超过限制",
    26642: "分片合并失败",
    26643: "计算音频时长失败，请检查音频是否加密或损坏",
    26650: "音频格式转换失败，请检查音频是否加密或损坏",
    26660: "计费计量失败",
    26670: "转写结果集解析失败",
    26671: "下载转写结果失败",
    26680: "引擎错误",
    26681: "引擎获取订单异常",
    26682: "引擎订单处理中",
    26689: "引擎网络异常",
}

FAIL_TYPE_HINTS = {
    0: "音频正常执行",
    1: "音频上传失败",
    2: "音频转码失败",
    3: "音频识别失败",
    4: "音频时长超限（最大 5 小时）",
    5: "音频校验失败（duration 与真实时长不符）",
    6: "静音文件",
    7: "翻译失败",
    8: "账号无翻译权限",
    9: "转写质检失败",
    10: "转写质检未匹配出关键词",
    11: "创建任务时未开启质检或翻译能力",
    99: "其他",
}


def signa(app_id: str, secret_key: str, ts: str) -> str:
    """生成讯飞录音转写接口鉴权参数 signa。"""
    base = f"{app_id}{ts}".encode("utf-8")
    md5_hex = hashlib.md5(base).hexdigest().encode("ascii")
    digest = hmac.new(secret_key.encode("utf-8"), md5_hex, hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def error_hint(code) -> str:
    try:
        return ERROR_HINTS.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def fail_type_hint(code) -> str:
    try:
        return FAIL_TYPE_HINTS.get(int(code), "")
    except (TypeError, ValueError):
        return ""
