"""扣子 Coze 开放平台音频接口的共用工具。

三接口均使用个人访问令牌（PAT）鉴权：``Authorization: Bearer <token>``。
成功响应的 ``code`` 为 0；失败时携带 ``code`` / ``msg`` / ``detail.logid``。
"""
from __future__ import annotations

from typing import Any

DEFAULT_BASE_URL = "https://api.coze.cn"

# 与音频接口相关的常见错误码（来自 Coze 错误码文档）
ERROR_HINTS: dict[str, str] = {
    "4000": "请求参数错误，检查必填字段与格式",
    "4008": "用户限流，请稍后重试",
    "4011": "Coze Token 余额不足",
    "4028": "个人版积分不足，请增购积分或升级套餐",
    "4100": "个人访问令牌无效，检查 access_token",
    "4101": "令牌无权限访问该资源，检查 PAT 是否勾选 createTranscription / createSpeech / listVoice",
    "4102": "命中风控拦截，请稍后重试并用 logid 反馈",
    "4300": "上传文件为空，检查 multipart 文件字段名",
    "4302": "文件大小超过限制（音频识别上限 10 MB）",
    "4303": "文件类型不支持，检查音频格式",
    "5000": "服务端内部错误，请稍后重试",
    "700012006": "access token invalid，检查 access_token",
}


def get_token(instance: Any) -> str:
    """从提供商实例读取 PAT，兼容几种常见凭证别名。"""
    for key in ("access_token", "api_key", "token", "pat"):
        value = instance._cred(key)
        if value:
            return str(value)
    raise RuntimeError("Coze 缺少个人访问令牌：请在后台填写 access_token（PAT）")


def api_url(settings: dict, path_key: str, default_path: str) -> str:
    """支持用 settings 覆盖完整 URL 或仅覆盖路径。"""
    base = str(settings.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    path = str(settings.get(path_key) or default_path).strip()
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return f"{base}/{path.lstrip('/')}"


def auth_headers(token: str, content_type: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def logid_of(payload: dict) -> str:
    detail = payload.get("detail")
    if isinstance(detail, dict):
        return str(detail.get("logid") or "")
    return ""


def check_response(payload: Any, label: str = "Coze") -> dict:
    """校验 Coze 统一响应包；成功返回原 dict，失败抛带 logid 的异常。"""
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} 返回了非 JSON 对象：{str(payload)[:200]}")
    code = payload.get("code", 0)
    if code not in (0, "0", None, ""):
        msg = payload.get("msg") or payload.get("message") or "未知错误"
        hint = ERROR_HINTS.get(str(code), "")
        logid = logid_of(payload)
        text = f"{label} API 错误 {code}：{msg}"
        if hint:
            text += f"（{hint}）"
        if logid:
            text += f" [logid={logid}]"
        raise RuntimeError(text)
    return payload
