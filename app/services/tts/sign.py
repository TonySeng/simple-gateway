"""讯飞在线语音合成（流式版）WebSocket 握手鉴权。

参考：https://www.xfyun.cn/doc/tts/online_tts/API.html

signature_origin = "host: {host}\\ndate: {date}\\nGET {path} HTTP/1.1"
signature        = base64(HmacSHA256(signature_origin, APISecret))
authorization    = base64('api_key="{key}",algorithm="hmac-sha256",'
                          'headers="host date request-line",signature="{sig}"')
date 必须是 GMT（RFC1123），与服务端时间偏差不超过 300 秒。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from email.utils import formatdate
from urllib.parse import urlencode, urlsplit

DEFAULT_WS_URL = "wss://tts-api.xfyun.cn/v2/tts"

ERROR_HINTS = {
    10005: "appid 授权失败：确认 appid 正确并已开通语音合成服务",
    10006: "请求缺失必要参数，检查报错信息中的参数",
    10007: "参数值无效，检查取值是否在允许范围内",
    10010: "引擎授权不足，请在控制台提交工单",
    10019: "会话超时：数据发送完毕后未及时关闭连接",
    10101: "引擎会话已结束：收到 status=2 后仍在发送数据",
    10109: "请求文本长度非法（单次不超过 8000 字节）",
    10110: "引擎授权不足，请在控制台提交工单",
    10043: "音频解码失败：确认音频编码格式与请求参数一致",
    10221: "服务端没有可用连接，请在控制台提交工单",
    10313: "appid 不能为空或与 api_key 不匹配",
    10317: "版本非法，请在控制台提交工单",
    11200: "功能未授权或授权到期：确认发音人已在控制台添加试用/购买",
    11201: "业务会话总量超限或日流控超限",
    11202: "秒级流控超限",
    11203: "并发流控超限",
    11204: "组鉴权未通过",
    10160: "请求数据不是合法 JSON",
    10161: "文本 base64 解码失败：data.text 必须是 base64 编码",
    10163: "参数校验失败，按错误信息修正参数",
    10200: "读取数据超时：累计 10 秒未发送数据",
    11502: "服务配置错误，请在控制台提交工单",
    11503: "服务内部响应数据错误，请在控制台提交工单",
    10118: "服务端无法解析后端响应数据",
    12001: "客户端没有正常发送完数据",
    99999: "客户端异常断开连接或会话超时",
}


def error_hint(code) -> str:
    try:
        return ERROR_HINTS.get(int(code), "")
    except (TypeError, ValueError):
        return ""


def build_auth_url(
    ws_url: str,
    api_key: str,
    api_secret: str,
    date: str | None = None,
) -> str:
    """生成带 host / date / authorization 查询串的握手 URL。"""
    parts = urlsplit((ws_url or DEFAULT_WS_URL).strip())
    host = parts.netloc or "tts-api.xfyun.cn"
    path = parts.path or "/v2/tts"
    scheme = parts.scheme or "wss"
    date = date or formatdate(usegmt=True)

    request_line = f"GET {path} HTTP/1.1"
    signature_origin = f"host: {host}\ndate: {date}\n{request_line}"
    signature = base64.b64encode(
        hmac.new(api_secret.encode("utf-8"), signature_origin.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")
    authorization_origin = (
        f'api_key="{api_key}",algorithm="hmac-sha256",'
        f'headers="host date request-line",signature="{signature}"'
    )
    authorization = base64.b64encode(authorization_origin.encode("utf-8")).decode("ascii")
    query = urlencode({"host": host, "date": date, "authorization": authorization})
    return f"{scheme}://{host}{path}?{query}"
