#!/usr/bin/env node
/**
 * ASR 语音识别中转服务 · Node.js 调用示例（无第三方依赖，Node 18+）
 *
 * 用法：
 *   export SG_BASE_URL=http://127.0.0.1:8020
 *   export SG_API_KEY=sk_xxxxxxxxxxxxxxxx
 *   node demo_asr.js ./speech.wav
 *
 * 可选： export SG_ASR_PROVIDER=iflytek_dictation
 */
const fs = require("fs");
const path = require("path");

const BASE_URL = (process.env.SG_BASE_URL || "http://127.0.0.1:8020").replace(/\/$/, "");
const API_KEY = process.env.SG_API_KEY || "";
const PROVIDER = process.env.SG_ASR_PROVIDER || "";
const HEADERS = { Authorization: `Bearer ${API_KEY}` };

async function request(url, options = {}) {
  const res = await fetch(url, { ...options, headers: { ...HEADERS, ...(options.headers || {}) } });
  const text = await res.text();
  let body;
  try { body = JSON.parse(text); } catch { body = text; }
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${typeof body === "string" ? body : JSON.stringify(body.detail || body)}`);
  return body;
}

function providerForm(form) {
  if (PROVIDER) form.append("provider", PROVIDER);
}

const show = (d) => console.log(JSON.stringify({
  provider_name: d.provider_name, provider: d.provider, status: d.status,
  order_id: d.order_id, char_count: d.char_count, cost_ms: d.cost_ms, text: d.text,
}, null, 2));

async function transcribeFile(file) {
  const form = new FormData();
  form.append("file", new Blob([fs.readFileSync(file)]), path.basename(file));
  form.append("wait", "true");
  form.append("poll_interval", "2");
  providerForm(form);
  return request(`${BASE_URL}/v1/audio/transcriptions`, { method: "POST", body: form });
}

async function submitOnly(file) {
  const form = new FormData();
  form.append("file", new Blob([fs.readFileSync(file)]), path.basename(file));
  form.append("wait", "false");
  providerForm(form);
  return request(`${BASE_URL}/v1/audio/transcriptions`, { method: "POST", body: form });
}

async function query(orderId) {
  return request(`${BASE_URL}/v1/asr/result`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order_id: orderId }),
  });
}

async function waitOrder(orderId, interval = 2000, maxWait = 180000) {
  const deadline = Date.now() + maxWait;
  while (Date.now() < deadline) {
    const r = await query(orderId);
    if (r.status !== "processing") return r;
    await new Promise((resolve) => setTimeout(resolve, interval));
  }
  throw new Error(`订单 ${orderId} 超时`);
}

async function transcribeBase64(file) {
  const b64 = fs.readFileSync(file).toString("base64");
  const payload = { audio_base64: b64, filename: path.basename(file), wait: true };
  if (PROVIDER) payload.provider = PROVIDER;
  return request(`${BASE_URL}/v1/audio/transcriptions/json`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

async function main() {
  if (!API_KEY) {
    console.error("请先设置 SG_API_KEY（在管理后台创建并勾选 asr）");
    process.exit(1);
  }
  const file = process.argv[2];
  if (!file) {
    console.log("用法： node demo_asr.js <音频文件>");
    return;
  }
  console.log("== 文件上传 + 网关内轮询 ==");
  show(await transcribeFile(file));

  console.log("\n== 只建单 + 之后查询 ==");
  const pending = await submitOnly(file);
  console.log("提交：", pending.status, pending.order_id);
  if (pending.status === "processing") {
    await new Promise((resolve) => setTimeout(resolve, 3000));
    show(await waitOrder(pending.order_id));
  }

  console.log("\n== base64 JSON ==");
  show(await transcribeBase64(file));
}

main().catch((e) => { console.error(e); process.exit(1); });
