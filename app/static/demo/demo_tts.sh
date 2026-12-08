#!/usr/bin/env bash
# TTS 语音合成中转服务 · curl 调用示例
#
# 用法：
#   export SG_BASE_URL=http://127.0.0.1:8020
#   export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
#   bash demo_tts.sh "你好，欢迎使用语音网关"
#
# 可选： export SG_TTS_PROVIDER=coze   # 指定厂商（留空自动路由）
set -euo pipefail

BASE_URL="${SG_BASE_URL:-http://127.0.0.1:8020}"
API_KEY="${SG_API_KEY:-}"
TEXT="${1:-你好，欢迎使用语音网关}"
PROVIDER="${SG_TTS_PROVIDER:-}"

if [ -z "$API_KEY" ]; then
  echo "请先设置环境变量 SG_API_KEY（在管理后台创建并勾选 tts）" >&2
  exit 1
fi

AUTH="Authorization: Bearer ${API_KEY}"
PROVIDER_JSON=""
[ -n "$PROVIDER" ] && PROVIDER_JSON=",\"provider\":\"${PROVIDER}\""

echo "== 方式一：返回 JSON（audio_base64，pcm）=="
curl -sS -X POST "${BASE_URL}/v1/tts/synthesize" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"text\":\"${TEXT}\",\"aue\":\"raw\"${PROVIDER_JSON}}" \
  | python -c "import sys,json;d=json.load(sys.stdin);print(json.dumps({k:d.get(k) for k in ('provider_name','provider','content_type','bytes','voice','chunks','cost_ms','sid')},ensure_ascii=False,indent=2))"

echo
echo "== 方式二：直接下载音频字节流（mp3）=="
curl -sS -X POST "${BASE_URL}/v1/tts/synthesize" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"text\":\"${TEXT}\",\"aue\":\"lame\",\"response_format\":\"binary\"${PROVIDER_JSON}}" \
  -o out.mp3
ls -lh out.mp3

echo
echo "== 方式三：Coze 指定音色 + 情感（JSON）=="
curl -sS -X POST "${BASE_URL}/v1/tts/synthesize" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d "{\"text\":\"${TEXT}\",\"voice_id\":\"7426720361733046281\",\"audio_format\":\"mp3\",\"emotion\":\"happy\"${PROVIDER_JSON}}" \
  | python -c "import sys,json;d=json.load(sys.stdin);print(json.dumps({k:d.get(k) for k in ('provider_name','content_type','bytes','aue','cost_ms')},ensure_ascii=False,indent=2))"

echo
echo "== 附：查询音色列表（Coze）=="
curl -sS "${BASE_URL}/v1/tts/voices?page_size=10" -H "$AUTH" \
  | python -c "import sys,json;d=json.load(sys.stdin);print(json.dumps({'provider':d.get('provider'),'count':d.get('count'),'has_more':d.get('has_more'),'sample':[{'id':v.get('voice_id'),'name':v.get('voice_name') or v.get('name')} for v in (d.get('voices') or [])[:5]]},ensure_ascii=False,indent=2))" || true
echo
