#!/usr/bin/env node
/**
 * TTS 语音合成中转服务 · Node.js 调用示例（无第三方依赖，Node 18+）
 *
 * 用法：
 *   export SG_BASE_URL=http://127.0.0.1:8020
 *   export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
 *   node demo_tts.js "你好，欢迎使用语音网关"
 *
 * 可选： export SG_TTS_PROVIDER=coze
 */
const fs = require("fs");

const BASE_URL = (process.env.SG_BASE_URL || "http://127.0.0.1:8020").replace(/\/$/, "");
const API_KEY = process.env.SG_API_KEY || "";
const PROVIDER = process.env.SG_TTS_PROVIDER || "";
const HEADERS = { Authorization: `Bearer ${API_KEY}` };

async function requestJson(url, options = {}) {
  const res = await fetch(url, { ...options, headers: { ...HEADERS, ...(options.headers || {}) } });
  const text = await res.text();
  let body;
  try { body = JSON.parse(text); } catch { body = text; }
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${typeof body === "string" ? body : JSON.stringify(body.detail || body)}`);
  return body;
}

function withProvider(payload) {
  if (PROVIDER) payload.provider = PROVIDER;
  return payload;
}

async function synthesizeJson(text) {
  return requestJson(`${BASE_URL}/v1/tts/synthesize`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(withProvider({ text, aue: "raw" })),
  });
}

async function synthesizeBinary(text, outFile) {
  const res = await fetch(`${BASE_URL}/v1/tts/synthesize`, {
    method: "POST",
    headers: { ...HEADERS, "Content-Type": "application/json" },
    body: JSON.stringify(withProvider({ text, aue: "lame", response_format: "binary" })),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  const buf = Buffer.from(await res.arrayBuffer());
  fs.writeFileSync(outFile, buf);
  return { bytes: buf.length, content_type: res.headers.get("content-type") };
}

async function listVoices() {
  const q = new URLSearchParams({ page_size: "10" });
  if (PROVIDER) q.set("provider", PROVIDER);
  return requestJson(`${BASE_URL}/v1/tts/voices?${q}`);
}

async function main() {
  if (!API_KEY) {
    console.error("请先设置 SG_API_KEY（在管理后台创建并勾选 tts）");
    process.exit(1);
  }
  const text = process.argv[2] || "你好，欢迎使用语音网关";

  console.log("== 返回 JSON（audio_base64）==");
  const r = await synthesizeJson(text);
  console.log(JSON.stringify({
    provider_name: r.provider_name, provider: r.provider, content_type: r.content_type,
    bytes: r.bytes, voice: r.voice, chunks: r.chunks, cost_ms: r.cost_ms,
  }, null, 2));
  if (r.audio_base64) {
    fs.writeFileSync("out.wav", Buffer.from(r.audio_base64, "base64"));
    console.log("已保存 out.wav");
  }

  console.log("\n== 直接下载字节流（mp3）==");
  console.log(await synthesizeBinary(text, "out.mp3"));

  console.log("\n== 音色列表 ==");
  try {
    const v = await listVoices();
    console.log(JSON.stringify({ provider: v.provider, count: v.count, has_more: v.has_more }, null, 2));
    for (const item of (v.voices || []).slice(0, 5)) {
      console.log(" ", item.voice_id, item.voice_name || item.name);
    }
  } catch (e) {
    console.log("（跳过：", e.message, "）");
  }
}

main().catch((e) => { console.error(e); process.exit(1); });
