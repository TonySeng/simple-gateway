#!/usr/bin/env bash
# ASR 语音识别中转服务 · curl 调用示例
#
# 用法：
#   export SG_BASE_URL=http://127.0.0.1:8020
#   export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
#   bash demo_asr.sh ./speech.wav
#
# 可选： export SG_ASR_PROVIDER=iflytek_dictation   # 60 秒内短音频走语音听写
set -euo pipefail

BASE_URL="${SG_BASE_URL:-http://127.0.0.1:8020}"
API_KEY="${SG_API_KEY:-}"
AUDIO="${1:-./speech.wav}"
PROVIDER="${SG_ASR_PROVIDER:-}"

if [ -z "$API_KEY" ]; then
  echo "请先设置环境变量 SG_API_KEY（在管理后台「API Key 管理」中创建并勾选 asr）" >&2
  exit 1
fi
if [ ! -f "$AUDIO" ]; then
  echo "音频不存在：$AUDIO" >&2
  exit 1
fi

AUTH="Authorization: Bearer ${API_KEY}"
PROVIDER_ARG=()
[ -n "$PROVIDER" ] && PROVIDER_ARG=(-F "provider=${PROVIDER}")

show() {
  python -c "import sys,json;d=json.load(sys.stdin);print(json.dumps({k:d.get(k) for k in ('provider_name','provider','status','order_id','char_count','cost_ms','text')},ensure_ascii=False,indent=2))"
}

echo "== 方式一：文件上传 + 网关内轮询（默认 wait=true）=="
curl -sS -X POST "${BASE_URL}/v1/audio/transcriptions" \
  -H "$AUTH" \
  -F "file=@${AUDIO}" \
  "${PROVIDER_ARG[@]}" \
  -F "wait=true" -F "poll_interval=2" \
  | show

echo
echo "== 方式二：只建单（wait=false）+ 按 order_id 查询 =="
PENDING=$(curl -sS -X POST "${BASE_URL}/v1/audio/transcriptions" \
  -H "$AUTH" \
  -F "file=@${AUDIO}" \
  "${PROVIDER_ARG[@]}" \
  -F "wait=false")
echo "$PENDING" | show
ORDER_ID=$(echo "$PENDING" | python -c "import sys,json;print(json.load(sys.stdin).get('order_id',''))")
if [ -n "$ORDER_ID" ]; then
  echo "等待 3 秒后查询 ..."
  sleep 3
  curl -sS -X POST "${BASE_URL}/v1/asr/result" \
    -H "$AUTH" -H "Content-Type: application/json" \
    -d "{\"order_id\":\"${ORDER_ID}\"}" \
    | show
fi

echo
echo "== 方式三：base64 JSON =="
B64=$(base64 -w0 "$AUDIO" 2>/dev/null || base64 "$AUDIO" | tr -d '\n')
curl -sS -X POST "${BASE_URL}/v1/audio/transcriptions/json" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"audio_base64\":\"${B64}\",\"filename\":\"$(basename "$AUDIO")\",\"wait\":true}" \
  | show

echo
echo "== 附：查看支持的厂商类型 =="
curl -sS "${BASE_URL}/v1/asr/types" -H "$AUTH"
echo
