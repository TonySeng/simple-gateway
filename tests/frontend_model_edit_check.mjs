/**
 * 前端「模型能力类型编辑入口」验证
 *
 * 背景：后端 PUT /api/admin/models/{id} 早已支持改 capability/unit_price，
 * 但前端模型列表只有「删除」，从上游拉取的模型一律默认 chat 且无法修改。
 *
 * 关键点：不从测试里重写实现，而是从 app/static/app.js 抽取真实的
 * openModelsModal() 原文，用最小 DOM stub 执行，验证：
 *   1) 每行渲染出「编辑」按钮；
 *   2) 点编辑后表单预填该模型的 capability / unit_price 等；
 *   3) 保存走 PUT 且 body 携带修改后的 capability；
 *   4) 取消编辑恢复新增态；
 *   5) 从上游拉取时可预设 capability / unit_price。
 *
 * 用法：node tests/frontend_model_edit_check.mjs
 */
import fs from "node:fs";
import path from "node:path";

const APP_PATH = path.resolve(process.cwd(), "app/static/app.js");
const SRC = fs.readFileSync(APP_PATH, "utf8");

let passed = 0, failed = 0;
function expect(cond, label, extra) {
  if (cond) { passed++; console.log(`  [PASS] ${label}`); }
  else { failed++; console.log(`  [FAIL] ${label}${extra ? " :: " + extra : ""}`); }
}

/** 按大括号配平抽取一个顶层 async function 的源码 */
function extractFn(name) {
  const start = SRC.indexOf("async function " + name + "(");
  if (start < 0) throw new Error("未在 app.js 中找到 async function " + name);
  let i = SRC.indexOf("{", start), depth = 0;
  for (; i < SRC.length; i++) {
    if (SRC[i] === "{") depth++;
    else if (SRC[i] === "}") { depth--; if (depth === 0) { i++; break; } }
  }
  return SRC.slice(start, i);
}

const MODAL_SRC = extractFn("openModelsModal");

const MODELS = [
  { id: "m1", name: "chat-model", provider_model: "chat-model", capability: "chat",
    unit_price: 0, input_price: 0.01, output_price: 0.02, context_window: 8192 },
  { id: "m2", name: "image-model", provider_model: "up-image", capability: "image",
    unit_price: 0.3, input_price: 0, output_price: 0, context_window: 0 },
];
const PROVIDER = { id: "p1", name: "测试供应商" };
const calls = [];
const toasts = [];

function makeEl(key) {
  return {
    key, value: "", textContent: "", innerHTML: "", style: {},
    dataset: {}, onclick: null,
    focus() {}, scrollIntoView() {},
  };
}

const editBtns = MODELS.map((m) => ({ dataset: { edit: m.id }, onclick: null }));
const delBtns = MODELS.map((m) => ({ dataset: { del: m.id }, onclick: null }));
const FETCHED = [
  { id: "fetched-chat-1", suggested_capability: "chat", capability_hint: "上游标记 mode=chat" },
  { id: "fetched-img-1", suggested_capability: "image", capability_hint: "输出模态 ['image']" },
  { id: "fetched-vid-1", suggested_capability: "video", capability_hint: "模型名推断" },
];
const addBtns = FETCHED.map((m) => ({
  dataset: { add: m.id, cap: m.suggested_capability }, onclick: null,
}));

const els = {};
function $(sel) {
  if (!els[sel]) els[sel] = makeEl(sel);
  return els[sel];
}
function $$(sel) {
  if (sel.includes("[data-edit]")) return editBtns;
  if (sel.includes("[data-del]")) return delBtns;
  if (sel.includes("[data-add]")) return addBtns;
  return [];
}

const htmlSink = { html: "" };
function modal(html) { htmlSink.html = html; }
function closeModal() {}
function toast(msg, type) { toasts.push({ msg, type }); }
function esc(s) { return String(s ?? ""); }
function num(s) { return Number(s) || 0; }
function confirm() { return true; }

async function api(apiPath, method = "GET", body) {
  calls.push({ path: apiPath, method, body });
  if (method === "GET" && apiPath.startsWith("/api/admin/models")) return MODELS;
  if (method === "POST" && apiPath.includes("/fetch-models")) {
    return { ok: true, models: FETCHED };
  }
  return {};
}

const factory = new Function(
  "api", "$", "$$", "modal", "closeModal", "toast", "esc", "num", "confirm",
  `${MODAL_SRC}\nreturn { openModelsModal };`
);
const { openModelsModal } = factory(api, $, $$, modal, closeModal, toast, esc, num, confirm);

console.log("== 从 app.js 抽取真实 openModelsModal 执行 ==");
await openModelsModal(PROVIDER);

// 1) 每行有编辑按钮
const bodyHtml = $("#models-body").innerHTML;
expect(bodyHtml.includes('data-edit="m1"') && bodyHtml.includes('data-edit="m2"'),
  "每行模型渲染出「编辑」按钮");
expect(bodyHtml.includes("还没有模型") === false, "模型列表非空时正常渲染");

// 2) 点编辑 → 表单预填
editBtns[1].onclick();
expect($("#m-cap").value === "image", "编辑 image 模型时能力类型预填为 image",
  "实际=" + $("#m-cap").value);
expect(Number($("#m-unit").value) === 0.3, "单次价预填为 0.3");
expect($("#m-up").value === "up-image", "上游 ID 预填正确");
expect($("#m-add").textContent === "保存修改", "按钮切换为「保存修改」");
expect($("#m-edit-hint").style.display === "", "显示编辑提示条");

// 3) 改能力为 video 并保存 → PUT
$("#m-cap").value = "video";
$("#m-unit").value = "0.5";
await $("#m-add").onclick();
const putCall = calls.find((c) => c.method === "PUT" && c.path === "/api/admin/models/m2");
expect(!!putCall, "保存走 PUT /api/admin/models/m2");
expect(putCall?.body?.capability === "video", "PUT body 携带修改后的 capability=video",
  "实际=" + putCall?.body?.capability);
expect(putCall?.body?.unit_price === 0.5, "PUT body 携带修改后的 unit_price=0.5");
expect($("#m-add").textContent === "添加模型", "保存后表单恢复新增态");

// 4) 取消编辑
editBtns[0].onclick();
expect($("#m-cap").value === "chat", "编辑 chat 模型时能力预填 chat");
$("#m-cancel-edit").onclick();
expect($("#m-add").textContent === "添加模型", "取消编辑后按钮恢复「添加模型」");
expect($("#m-edit-hint").style.display === "none", "取消编辑后隐藏提示条");

// 5) 新增模式走 POST
calls.length = 0;
$("#m-name").value = "brand-new-model";
await $("#m-add").onclick();
expect(calls.some((c) => c.method === "POST" && c.path === "/api/admin/models"),
  "新增模式仍走 POST /api/admin/models（兼容）");

// 6) 从上游拉取：自动识别能力并标注
calls.length = 0;
$("#modal-root #fetch").onclick && await $("#modal-root #fetch").onclick();
const fetchedHtml = $("#modal-root #fetched").innerHTML;
expect(fetchedHtml.includes("fetch-cap"), "拉取结果区提供能力覆盖下拉");
expect(fetchedHtml.includes("自动识别"), "展示自动识别汇总");
expect(fetchedHtml.includes("文生图") && fetchedHtml.includes("文生视频"), "汇总含识别出的生成类能力");
expect(addBtns[1].dataset.cap === "image" && addBtns[2].dataset.cap === "video",
  "按钮携带上游建议能力（image/video）");

// 6a) 单个添加：默认按各模型建议（不覆盖）
$("#modal-root #fetch-cap").value = "";
$("#modal-root #fetch-unit").value = "1.2";
await addBtns[1].onclick();
const fetchPost = calls.find((c) => c.method === "POST" && c.path === "/api/admin/models");
expect(fetchPost?.body?.capability === "image", "单个添加按该模型建议 capability=image",
  "实际=" + fetchPost?.body?.capability);
expect(fetchPost?.body?.unit_price === 1.2, "拉取添加时携带 unit_price=1.2");

// 6b) 覆盖下拉生效
calls.length = 0;
$("#modal-root #fetch-cap").value = "video";
await addBtns[1].onclick();
const overridePost = calls.find((c) => c.method === "POST" && c.path === "/api/admin/models");
expect(overridePost?.body?.capability === "video", "覆盖下拉可统一改能力为 video",
  "实际=" + overridePost?.body?.capability);

// 6c) 一键按建议批量添加
calls.length = 0;
$("#modal-root #fetch-cap").value = "";
await $("#modal-root #fetch-add-all").onclick();
expect(calls.filter((c) => c.method === "POST" && c.path === "/api/admin/models").length === 3,
  "一键批量添加全部 3 个模型");
expect(calls.some((c) => c.body?.capability === "image") &&
       calls.some((c) => c.body?.capability === "video") &&
       calls.some((c) => c.body?.capability === "chat"),
  "批量添加按各自建议能力分别落库");

console.log(`\n通过 ${passed} / 失败 ${failed}`);
if (failed) process.exit(1);
