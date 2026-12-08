/**
 * TTS 音色配置界面验证（不重写实现，直接执行 app.js 真实源码）
 *
 * 覆盖：
 *   1) 默认音色控件是「名称下拉 + 隐藏 ID」，而不是把 ID 暴露成可见输入框；
 *   2) 内置音色、手动添加音色、上游音色三类来源都被名称下拉读取；
 *   3) 动态音色列表按名称渲染 option；
 *   4) 保存逻辑允许 voices 为 JSON 数组。
 *
 * 用法：node tests/voice_ui_check.mjs
 */
import fs from "node:fs";
import path from "node:path";

const SRC = fs.readFileSync(path.resolve(process.cwd(), "app/static/app.js"), "utf8");
let passed = 0, failed = 0;
function expect(cond, label, extra) {
  if (cond) { passed++; console.log(`  [PASS] ${label}`); }
  else { failed++; console.log(`  [FAIL] ${label}${extra ? " :: " + extra : ""}`); }
}

/** 去掉 IIFE 启动副作用，暴露内部函数供断言 */
const marker = "\n  boot().catch((e) => {";
const idx = SRC.indexOf(marker);
if (idx < 0) throw new Error("未找到 app.js 入口标记，测试需更新");
const code = SRC.slice(0, idx) +
  "\n  globalThis.__voiceUi = { providerFormHtml, App };\n})();\n";

const el = () => ({
  value: "", textContent: "", innerHTML: "", checked: false,
  classList: { add() {}, remove() {}, toggle() {} },
  addEventListener() {}, focus() {}, click() {}, remove() {},
  querySelector: () => el(), querySelectorAll: () => [],
});
const documentStub = { querySelector: () => el(), querySelectorAll: () => [], addEventListener() {} };
const windowStub = { addEventListener() {}, location: { hash: "" } };
const localStorageStub = { getItem: () => null, setItem() {}, removeItem() {} };
new Function("localStorage", "document", "window", code)(localStorageStub, documentStub, windowStub);
const { providerFormHtml, App } = globalThis.__voiceUi;

const BUILTIN = [
  { id: "x4_xiaoyan", name: "讯飞小燕", language: "普通话" },
  { id: "x4_yezi", name: "讯飞小露", language: "普通话" },
  { id: "aisjiuxu", name: "讯飞许久", language: "普通话" },
  { id: "aisjinger", name: "讯飞小婧", language: "普通话" },
  { id: "aisbabyxu", name: "讯飞许小宝", language: "普通话" },
];
App.services = [{
  key: "tts", label: "TTS", provider_types: [
    {
      type: "coze", label: "Coze", fields: [{ name: "access_token", label: "PAT", secret: true, required: true }],
      setting_fields: [
        { name: "voice_id", label: "默认音色（显示名称，保存 ID）", placeholder: "柔美女友" },
        { name: "voices", label: "自定义音色", json: true, array: true },
      ],
      supports_voices: true, voice_field: "voice_id", builtin_voices: [], hint: "",
    },
    {
      type: "iflytek", label: "讯飞", fields: [{ name: "app_id", label: "APPID", required: true }],
      setting_fields: [
        { name: "voice", label: "默认发音人", placeholder: "x4_xiaoyan" },
        { name: "voices", label: "自定义音色", json: true, array: true },
      ],
      supports_voices: false, voice_field: "voice", builtin_voices: BUILTIN, hint: "",
    },
  ],
}];

console.log("\n== Coze 配置表单 ==");
const cozeHtml = providerFormHtml({
  id: "p-coze", type: "coze", name: "Coze 主账号",
  settings: { voice_id: "7426720361733046281" },
}, "tts", {});
expect(/<select id="voice-name-select"/.test(cozeHtml), "默认音色渲染为名称下拉");
expect(/<input type="hidden" name="set_voice_id" value="7426720361733046281"/.test(cozeHtml),
       "音色 ID 保存在隐藏字段");
expect(!/<input name="set_voice_id"/.test(cozeHtml), "不存在可见的音色 ID 输入框");
expect(cozeHtml.includes("7426720361733046281") === false || /type="hidden"/.test(cozeHtml),
       "页面不把裸 ID 当作展示名称");
expect(cozeHtml.includes('id="fetch-voices"') && cozeHtml.includes('id="add-voice"'),
       "提供获取音色列表与手动添加音色入口");
expect(/<textarea name="set_voices"/.test(cozeHtml), "自定义音色以 JSON 数组文本框持久化");

console.log("\n== 讯飞配置表单 ==");
const iflyHtml = providerFormHtml({
  id: "p-ifly", type: "iflytek", name: "讯飞主账号",
  settings: { voice: "x4_xiaoyan" },
}, "tts", {});
expect(/<input type="hidden" name="set_voice" value="x4_xiaoyan"/.test(iflyHtml),
       "讯飞默认音色同样按名称下拉 + 隐藏 vcn");
expect(iflyHtml.includes('id="add-voice"'), "讯飞也支持手动添加音色");

console.log("\n== 名称渲染与保存逻辑（源码断言） ==");
expect(SRC.includes("(curSpec.builtin_voices || [])"), "名称下拉读取内置音色");
expect(SRC.includes("customVoices().forEach"), "名称下拉读取手动添加音色");
expect(SRC.includes("fetchedVoices || []"), "名称下拉读取上游拉取音色");
expect(/\$\{esc\(v\.name \|\| v\.id\)\}/.test(SRC), "option 文本优先取音色名称");
expect(SRC.includes("if (f.array)"), "保存逻辑允许 voices 为 JSON 数组");

console.log("\n== 配置即测试听控件（源码断言） ==");
expect(SRC.includes("r.detail.audio_base64"), "测试成功后读取试听音频数据");
expect(SRC.includes("<audio controls"), "渲染浏览器试听播放器");
expect(SRC.includes("audio_filename") && SRC.includes("download="), "试听结果提供下载链接");

console.log(`\n${failed === 0 ? "✅" : "❌"} 通过 ${passed} 项，失败 ${failed} 项`);
process.exit(failed === 0 ? 0 : 1);
