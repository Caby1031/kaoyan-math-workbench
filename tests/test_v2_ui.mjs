/**
 * V2.0 前端回归测试（Node 内置 node:test，零浏览器、零真实网络）。
 * 覆盖：手机纯逻辑 / store 防重与重试 / 真接入 transport（Bearer + Blob）/ 配对脱敏 /
 *       桌面与手机结构红线（零远程、vendor 非 module、V1 ID 保留、placeholder 不进 index.html）。
 * 运行：node --test tests/test_v2_ui.mjs
 */

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const WEB_DIR = path.resolve(TEST_DIR, "..", "web");
const MOBILE_JS_URL = pathToFileURL(path.join(WEB_DIR, "mobile.js")).href;

const {
  LIMITS, SOURCE_TYPES, IMAGE_ROLES, MODES,
  scaledSize, rotateDims, clampCrop, nextQuality, fitsBytes, needsCompression, formatBytes, backoffMs,
  moveItem, connectionLabel, extractPairToken,
  createCaptureStore, createMobileTransport,
} = await import(MOBILE_JS_URL);

function meta(n, extra = {}) {
  return { name: `img-${n}.jpg`, width: 4000, height: 3000, bytes: 1024, dataUrl: `data:image/jpeg;base64,ORIG${n}`, url: `/uploads/${"a".repeat(32)}.jpg`, mobileUrl: `/mobile-api/uploads/${"a".repeat(32)}.jpg`, previewUrl: `data:image/jpeg;base64,ORIG${n}`, ...extra };
}

function fakeTransform() {
  const calls = [];
  const fn = async (dataUrl, { rotation = 0, crop = null } = {}) => {
    calls.push({ dataUrl, rotation, crop });
    const width = crop ? crop.w : (rotation ? 3000 : 4000);
    const height = crop ? crop.h : (rotation ? 4000 : 3000);
    return { dataUrl: `data:image/jpeg;base64,BAKED${calls.length}`, width, height, bytes: 50, mime: "image/jpeg" };
  };
  fn.calls = calls;
  return fn;
}

function okTransport() {
  return {
    kind: "mock",
    async upload(mime, base64) { return { url: "/uploads/mock.jpg", mobile_url: "/mobile-api/uploads/mock.jpg" }; },
    async submit(payload, { onProgress } = {}) { onProgress && onProgress(100); return { batch_id: "bat", count: payload.items.length, items: payload.items }; },
    async list() { return { items: [{ id: 1, status: "ready", status_label: "草稿待确认" }], count: 1 }; },
    async getAnalysis(id) { return { item: { id, status: "ready", ai_draft: { questions: [] } } }; },
  };
}

function makeStore(transport, transform) {
  let seq = 0;
  const store = createCaptureStore({ transport, idGen: () => `img-${++seq}`, transformImage: transform || fakeTransform() });
  store.state.paired = true;
  return store;
}

/* ---------------- 纯几何 / 压缩（长边 2048） ---------------- */

test("LIMITS 长边 2048 与 5MB / 2.5MB 阈值", () => {
  assert.equal(LIMITS.maxLongEdge, 2048);
  assert.equal(LIMITS.maxBytes, 5 * 1024 * 1024);
  assert.equal(LIMITS.compressThresholdBytes, 2.5 * 1024 * 1024);
  assert.equal(LIMITS.defaultQuality, 0.85);
});

test("scaledSize 长边封顶 2048 保持比例", () => {
  assert.deepEqual(scaledSize(4000, 3000), { width: 2048, height: 1536 });
  assert.deepEqual(scaledSize(3000, 4000), { width: 1536, height: 2048 });
  assert.deepEqual(scaledSize(1000, 800), { width: 1000, height: 800 });
});

test("needsCompression 超 2048 或超 2.5MB 触发", () => {
  assert.equal(needsCompression(4000, 3000, 1000), true);
  assert.equal(needsCompression(1000, 800, 3 * 1024 * 1024), true);
  assert.equal(needsCompression(1000, 800, 1000), false);
});

test("rotateDims / clampCrop / nextQuality / fitsBytes / formatBytes / backoffMs", () => {
  assert.deepEqual(rotateDims(100, 200, 90), { width: 200, height: 100 });
  assert.deepEqual(clampCrop(null, 100, 80), { x: 0, y: 0, w: 100, h: 80 });
  assert.deepEqual(clampCrop({ x: -5, y: -5, w: 500, h: 500 }, 100, 80), { x: 0, y: 0, w: 100, h: 80 });
  assert.deepEqual(clampCrop({ x: 0, y: 0, w: 0, h: 0 }, 100, 80), { x: 0, y: 0, w: 1, h: 1 });
  assert.equal(nextQuality(LIMITS.qualityLadder[0]), LIMITS.qualityLadder[1]);
  assert.equal(nextQuality(LIMITS.qualityLadder[LIMITS.qualityLadder.length - 1]), null);
  assert.equal(fitsBytes(5 * 1024 * 1024), true);
  assert.equal(fitsBytes(5 * 1024 * 1024 + 1), false);
  assert.equal(formatBytes(2 * 1024 * 1024), "2.00 MB");
  assert.equal(backoffMs(3), 8000);
  assert.deepEqual(moveItem(["a", "b", "c"], 2, 0), ["c", "a", "b"]);
});

test("枚举与连接状态文案", () => {
  assert.deepEqual(SOURCE_TYPES, ["paper", "screenshot", "handwritten", "draft", "other"]);
  assert.deepEqual(IMAGE_ROLES, ["question", "attempt", "solution", "draft", "other"]);
  assert.equal(MODES.multi, "同题多图");
  assert.equal(connectionLabel({ paired: true }), "已连接电脑");
  assert.equal(connectionLabel({}), "未配对 · 请扫电脑二维码");
});

test("extractPairToken 支持 hash 与 query 且解码", () => {
  assert.equal(extractPairToken({ hash: "#pair=abc%20def", search: "" }), "abc def");
  assert.equal(extractPairToken({ hash: "", search: "?pair=xyz" }), "xyz");
  assert.equal(extractPairToken({ hash: "", search: "" }), "");
});

/* ---------------- store：暂存 / 分组 / 防重 / 重试 ---------------- */

test("store 单题多图与暂存下一题（批量多题）", () => {
  const store = makeStore(okTransport());
  store.addImages([meta(1), meta(2)]);
  assert.equal(store.groups().length, 1);
  assert.equal(store.groups()[0].items.length, 2);
  assert.equal(store.stageCurrent(), true);
  store.addImages([meta(3)]);
  assert.equal(store.groups().length, 2);
  const payload = store.buildPayload();
  assert.equal(payload.items.length, 2);
  assert.equal(payload.items[0].images.length, 2);
  assert.equal(payload.items[1].images.length, 1);
});

test("store 每图一题模式", () => {
  const store = makeStore(okTransport());
  store.addImages([meta(1), meta(2)]);
  store.setMode("single");
  assert.equal(store.groups().length, 2);
  assert.equal(store.buildPayload().items.length, 2);
});

test("store 单题图片上限 9 张", () => {
  const store = makeStore(okTransport());
  const added = store.addImages(Array.from({ length: 12 }, (_, i) => meta(i)));
  assert.equal(added, 9);
});

test("store 角色 / 来源 / 排序 / 删除", () => {
  const store = makeStore(okTransport());
  store.addImages([meta(1), meta(2)]);
  const [a, b] = store.state.chunks[0].images;
  assert.equal(store.setRole(a.id, "draft"), true);
  assert.equal(store.setRole(a.id, "bogus"), false);
  assert.equal(store.setSourceType(b.id, "screenshot"), true);
  store.move(b.id, "up");
  assert.equal(store.state.chunks[0].images[0].id, b.id);
  store.remove(a.id);
  assert.equal(store.state.chunks[0].images.length, 1);
});

test("旋转 / 裁剪真正 bake 替换实际图片并清空待上传 url", async () => {
  const transform = fakeTransform();
  const store = makeStore(okTransport(), transform);
  store.addImages([meta(1, { url: "" })]);
  const item = store.state.chunks[0].images[0];
  const orig = item.dataUrl;
  assert.equal(await store.rotate(item.id), true);
  assert.notEqual(item.dataUrl, orig, "旋转后必须替换实际图片");
  assert.equal(item.width, 3000);
  assert.equal(item.height, 4000);
  assert.equal(item.url, "", "bake 后需重新上传");
  const afterRot = item.dataUrl;
  assert.equal(await store.setCrop(item.id, { x: 1, y: 2, w: 30, h: 40 }), true);
  assert.notEqual(item.dataUrl, afterRot, "裁剪后必须再次替换实际图片");
  assert.equal(item.width, 30);
  assert.equal(item.height, 40);
  assert.equal(transform.calls.length, 2);
  assert.equal(transform.calls[1].crop.w, 30, "裁剪基于当前图片坐标");
});

test("加入队列不上传；发送时才上传最终版并提交新图", async () => {
  const uploads = [];
  const submitted = [];
  const transport = {
    async upload(mime, base64) { uploads.push(base64); return { url: `/uploads/new${uploads.length}.jpg`, mobile_url: `/mobile-api/uploads/new${uploads.length}.jpg` }; },
    async submit(payload) { submitted.push(payload); return { count: payload.items.length }; },
    async list() { return { items: [] }; },
    async getAnalysis() { return { item: {} }; },
  };
  const transform = fakeTransform();
  const store = makeStore(transport, transform);
  store.addImages([meta(1, { url: "" })]);
  assert.equal(uploads.length, 0, "选择时只本地预览不上传");
  await store.rotate(store.state.chunks[0].images[0].id);
  assert.equal(uploads.length, 0, "旋转也不上传");
  const result = await store.submit();
  assert.equal(result.ok, true);
  assert.equal(uploads.length, 1, "发送时上传最终版");
  assert.ok(uploads[0].startsWith("BAKED"), "上传的是 bake 后的新图而非原图");
  assert.equal(submitted[0].items[0].images[0].url, "/uploads/new1.jpg", "提交引用新上传 url");
});

test("删除的图不上传；并发受限防重复", async () => {
  const uploads = [];
  let active = 0;
  let maxActive = 0;
  const transport = {
    async upload(mime, base64) {
      active += 1; maxActive = Math.max(maxActive, active);
      await new Promise((r) => setTimeout(r, 5));
      active -= 1;
      uploads.push(base64);
      return { url: `/uploads/u${uploads.length}.jpg`, mobile_url: `/mobile-api/uploads/u${uploads.length}.jpg` };
    },
    async submit(payload) { return { count: payload.items.length }; },
    async list() { return { items: [] }; },
    async getAnalysis() { return { item: {} }; },
  };
  const store = makeStore(transport);
  store.addImages([meta(1, { url: "" }), meta(2, { url: "" }), meta(3, { url: "" })]);
  store.remove(store.state.chunks[0].images[1].id);
  await store.submit();
  assert.equal(uploads.length, 2, "删除的图不上传");
  assert.ok(maxActive <= LIMITS.uploadConcurrency, "并发受限");
});

test("上传失败可重试且已上传的不重复上传", async () => {
  let failFirst = true;
  const uploads = [];
  const transport = {
    async upload(mime, base64) {
      if (failFirst && uploads.length === 0) { failFirst = false; throw new Error("模拟上传失败"); }
      uploads.push(base64);
      return { url: `/uploads/u${uploads.length}.jpg`, mobile_url: `/mobile-api/uploads/u${uploads.length}.jpg` };
    },
    async submit(payload) { return { count: payload.items.length }; },
    async list() { return { items: [] }; },
    async getAnalysis() { return { item: {} }; },
  };
  const store = makeStore(transport);
  store.addImages([meta(1, { url: "" }), meta(2, { url: "" })]);
  const bad = await store.submit();
  assert.equal(bad.ok, false);
  const uploadedBefore = uploads.length;
  const good = await store.retry();
  assert.equal(good.ok, true);
  assert.equal(uploads.length, uploadedBefore + 1, "重试只补传失败的那张");
});

test("store 未配对 / 未上传不可提交", async () => {
  const store = createCaptureStore({ transport: okTransport() });
  store.addImages([meta(1, { url: "" })]);
  assert.equal(store.canSubmit(), false);
  assert.deepEqual(await store.submit(), { ok: false, reason: "not-ready" });
});

test("store 双重防提交并发返回 busy", async () => {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const transport = { async upload() { return { url: "/uploads/m.jpg", mobile_url: "/mobile-api/uploads/m.jpg" }; }, async submit() { await gate; return { count: 1 }; }, async list() { return { items: [] }; }, async getAnalysis() { return { item: {} }; } };
  const store = makeStore(transport);
  store.addImages([meta(1)]);
  const first = store.submit();
  const second = await store.submit();
  assert.deepEqual(second, { ok: false, reason: "busy" });
  release();
  assert.equal((await first).ok, true);
});

test("store 提交成功清空队列并刷新提交", async () => {
  const store = makeStore(okTransport());
  store.addImages([meta(1)]);
  store.setNote("备注");
  const result = await store.submit();
  assert.equal(result.ok, true);
  assert.equal(store.state.chunks[0].images.length, 0);
  assert.equal(store.state.submissions.length, 1);
});

test("store 失败标记 + 重试", async () => {
  let failUpload = true;
  const transport = {
    async upload() {
      if (failUpload) { failUpload = false; throw Object.assign(new Error("模拟上传失败"), { status: 502 }); }
      return { url: "/uploads/u.jpg", mobile_url: "/mobile-api/uploads/u.jpg" };
    },
    async submit(payload) { return { count: payload.items.length }; },
    async list() { return { items: [] }; },
    async getAnalysis() { return { item: {} }; },
  };
  const store = makeStore(transport);
  store.addImages([meta(1, { url: "" })]);
  const bad = await store.submit();
  assert.equal(bad.ok, false);
  assert.equal(store.state.chunks[0].images[0].status, "failed");
  assert.ok(store.state.lastFailed);
  assert.equal((await store.retry()).ok, true);
});

/* ---------------- 真接入 transport：Bearer + Blob ---------------- */

test("transport 携带 Bearer 且图片用 Blob 不写 URL", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    if (url.endsWith("/mobile-api/uploads/abc.jpg")) {
      return { ok: true, blob: async () => new Blob(["x"], { type: "image/jpeg" }) };
    }
    return { ok: true, text: async () => JSON.stringify({ ok: true }) };
  };
  const transport = createMobileTransport({ fetchImpl, getToken: () => "tok-123" });
  await transport.session();
  assert.equal(calls[0].init.headers.Authorization, "Bearer tok-123");
  const objectUrl = await transport.imageObjectUrl("/mobile-api/uploads/abc.jpg");
  assert.ok(String(objectUrl).startsWith("blob:"));
  assert.ok(!calls[1].url.includes("token="), "不得把会话写入 URL");
  assert.equal(calls[1].init.headers.Authorization, "Bearer tok-123");
});

test("transport 错误解析中文 message 与 code", async () => {
  const fetchImpl = async () => ({ ok: false, status: 401, text: async () => JSON.stringify({ error: { code: "PAIR_EXPIRED", message: "配对码已过期" } }) });
  const transport = createMobileTransport({ fetchImpl, getToken: () => "" });
  await assert.rejects(() => transport.pair("t", "dev"), (err) => err.code === "PAIR_EXPIRED" && err.status === 401 && /过期/.test(err.message));
});

test("transport submit 走 /mobile-api/submissions 批量", async () => {
  let seen = null;
  const fetchImpl = async (url, init) => { seen = { url, body: JSON.parse(init.body) }; return { ok: true, text: async () => JSON.stringify({ batch_id: "b", count: 2 }) }; };
  const transport = createMobileTransport({ fetchImpl, getToken: () => "t" });
  const result = await transport.submit({ items: [{ images: [] }, { images: [] }] });
  assert.equal(seen.url, "/mobile-api/submissions");
  assert.equal(seen.body.items.length, 2);
  assert.equal(result.count, 2);
});

/* ---------------- 结构 / 红线 ---------------- */

const mobileHtml = fs.readFileSync(path.join(WEB_DIR, "mobile.html"), "utf8");
const mobileJs = fs.readFileSync(path.join(WEB_DIR, "mobile.js"), "utf8");
const indexHtml = fs.readFileSync(path.join(WEB_DIR, "index.html"), "utf8");
const v2Js = fs.readFileSync(path.join(WEB_DIR, "v2.js"), "utf8");
const apiJs = fs.readFileSync(path.join(WEB_DIR, "api.js"), "utf8");

test("mobile.html 双入口 / 三类以上来源 / 角色 / 配对门 / 刷新", () => {
  for (const id of ["conn-status", "pair-gate", "pair-message", "btn-pair-retry", "capture-main", "btn-camera", "btn-album",
    "input-camera", "input-album", "sel-source", "sel-role", "sel-subject", "mode-multi", "mode-single", "note", "raw-text",
    "queue-list", "queue-empty", "queue-count", "btn-stage", "btn-submit", "btn-retry", "submit-progress", "submit-error",
    "crop-panel", "crop-apply", "crop-cancel", "submission-list", "submission-empty", "btn-refresh-subs", "mobile-toast"]) {
    assert.ok(mobileHtml.includes(`id="${id}"`), `缺少 id=${id}`);
  }
  assert.ok(/id="input-camera"[^>]*capture="environment"/.test(mobileHtml));
  assert.ok(/id="input-album"[^>]*multiple/.test(mobileHtml));
  assert.ok(mobileHtml.includes('src="/mobile.js"'));
  assert.ok(!mobileHtml.includes("/api.js") && !mobileHtml.includes("/app.js") && !mobileHtml.includes("/style.css") && !mobileHtml.includes("/vendor/"));
});

test("mobile 零远程资源且不用安全上下文受限 API", () => {
  assert.deepEqual(mobileHtml.match(/(?:src|href)\s*=\s*["']https?:\/\/[^"']+/g) || [], []);
  for (const forbidden of ["getUserMedia", "navigator.clipboard", "serviceWorker", "XMLHttpRequest"]) {
    assert.ok(!mobileJs.includes(forbidden), `不应包含 ${forbidden}`);
  }
  assert.ok(mobileJs.includes("Bearer "));
  assert.ok(!mobileJs.includes("?token="));
  assert.ok(mobileJs.includes("history") && mobileJs.includes("replaceState"));
  assert.ok(mobileJs.includes("2048"));
});

test("index.html 无 https:// 与 cdn.（V1 红线）", () => {
  assert.ok(!indexHtml.includes("https://"));
  assert.ok(!indexHtml.includes("cdn."));
});

test("index.html 保留 V1 ID 并新增 V2 视图 / 导航 / vendor 非 module", () => {
  for (const id of ["quick-add-mistake", "timer-mode-seg", "log-plan", "modal-root", "confirm-root", "set-exam-date", "mistake-list",
    "view-overview", "view-mistakes", "view-review", "view-daily", "view-progress"]) {
    assert.ok(indexHtml.includes(`id="${id}"`), `V1 ID 丢失 ${id}`);
  }
  for (const id of ["view-inbox", "view-ai-settings", "v2-inbox-root", "v2-ai-root", "nav-inbox-count"]) {
    assert.ok(indexHtml.includes(`id="${id}"`), `V2 ID 缺少 ${id}`);
  }
  assert.ok(indexHtml.includes('data-view="inbox"') && indexHtml.includes('data-view="ai-settings"'));
  assert.ok(/<script src="\/vendor\/qrcode\.js"><\/script>/.test(indexHtml), "vendor 必须普通 script");
  assert.ok(!/script[^>]*type="module"[^>]*src="\/vendor\/qrcode\.js"/.test(indexHtml));
  assert.ok(indexHtml.includes('src="/v2.js"'));
  assert.ok(indexHtml.includes('href="/v2.css"'));
});

test("api.js 增补全部 V2 方法", () => {
  for (const method of ["lanInterfaces", "lanStatus", "lanStart", "lanRefreshPair", "lanStop", "lanRevokeDevice",
    "listInbox", "createInbox", "batchInbox", "getInbox", "updateInbox", "deleteInbox", "aiAnalyzeInbox",
    "aiAnalyzeInboxBatch", "confirmInbox", "getAiConfig", "updateAiConfig", "testAiConfig", "getAiUsage"]) {
    assert.ok(apiJs.includes(`${method}:`), `api.js 缺少 ${method}`);
  }
});

test("v2.js 真接入 /api/v2 且 AI 仅人工触发、密钥不入前端存储", () => {
  assert.ok(v2Js.includes("/api/v2") || v2Js.includes("api.listInbox"));
  for (const forbidden of ["localStorage.setItem", "sessionStorage.setItem"]) {
    assert.ok(!v2Js.includes(forbidden), `v2.js 不应 ${forbidden}`);
  }
  assert.ok(v2Js.includes("window.qrcode(0, \"M\")"));
  assert.ok(v2Js.includes("renderMathHtml"));
  // placeholder 仅 JS 赋值
  assert.ok(v2Js.includes("base.placeholder ="));
  assert.ok(!indexHtml.includes("api.example.com"));
});

test("裁剪面板含实时选区覆盖层", () => {
  assert.ok(mobileHtml.includes("data-crop-select"));
  assert.ok(mobileJs.includes("updateCropSelection"));
  const css = fs.readFileSync(path.join(WEB_DIR, "mobile.css"), "utf8");
  assert.ok(css.includes(".m-crop-select"));
  assert.ok(css.includes(".m-crop-stage"));
});

test("发送时才上传：mobile.js 选择/旋转/裁剪路径不调用 upload", () => {
  // handleFiles 与 rotate/setCrop 不应直接 transport.upload；上传集中在 ensureUploaded
  const handleFilesBody = mobileJs.slice(mobileJs.indexOf("async function handleFiles"), mobileJs.indexOf("/* ---- 裁剪面板"));
  assert.ok(!handleFilesBody.includes("transport.upload"), "选择时不应上传");
  assert.ok(mobileJs.includes("async ensureUploaded"));
  assert.ok(mobileJs.includes("uploadConcurrency"));
});

test("AI 单条/批量/详情均先预览确认才发送", () => {
  assert.ok(v2Js.includes("function openAiPreview"));
  assert.ok(v2Js.includes("aiPreviewHtml"));
  // analyzeSingle 与 batchAi 与详情 runAi 都经过 openAiPreview
  const single = v2Js.slice(v2Js.indexOf("async function analyzeSingle"), v2Js.indexOf("async function batchAi"));
  assert.ok(single.includes("openAiPreview"), "单条需预览确认");
  const batch = v2Js.slice(v2Js.indexOf("async function batchAi"), v2Js.indexOf("/* ============================ 局域网"));
  assert.ok(batch.includes("openAiPreview"), "批量需预览确认");
  const detail = v2Js.slice(v2Js.indexOf("function wireDetail"), v2Js.indexOf("/* ============================ AI 设置"));
  assert.ok(detail.includes("openAiPreview"), "详情需预览确认");
  assert.ok(detail.includes("先保存当前编辑"), "详情先保存再按已保存内容预览");
});

test("桌面禁用 imported/processing 与请求中、关闭清详情、异步 token 防护", () => {
  assert.ok(v2Js.includes('item.status === "imported" || item.status === "processing"'));
  assert.ok(v2Js.includes("state.aiBusy"));
  assert.ok(v2Js.includes("state.batchBusy"));
  assert.ok(v2Js.includes("const alive = () => state.detail.token === token"));
  assert.ok(v2Js.includes("state.detail.id = null"));
  // 新增子题先收集当前编辑
  const addQ = v2Js.slice(v2Js.indexOf('#v2-add-question").addEventListener'), v2Js.indexOf('#v2-questions").addEventListener("click"'));
  assert.ok(addQ.includes("collectQuestions()"), "新增子题前先收集编辑");
});

test("AI 配置展示绑定来源/不匹配提示/推理测试/整理与测试用量/0 不限", () => {
  assert.ok(v2Js.includes("key_bound_origin"));
  assert.ok(v2Js.includes("key_matches_base_url === false"));
  assert.ok(v2Js.includes("reasoning_test"));
  assert.ok(v2Js.includes("today_analyze_calls"));
  assert.ok(v2Js.includes("today_test_calls"));
  assert.ok(v2Js.includes('limit === 0 ? "不限"'));
});

test("扫码抽屉表单只建一次、刷新保留网卡与 TTL；章节候选与公式快捷栏", () => {
  assert.ok(v2Js.includes("function wireLanForm"));
  assert.ok(v2Js.includes("function renderLanDynamic"));
  assert.ok(!v2Js.includes("function renderLanDrawerBody"), "不应每次刷新重建表单");
  assert.ok(v2Js.includes("v2-chapter-options"));
  assert.ok(v2Js.includes("buildMathToolbar"));
  assert.ok(v2Js.includes("MATH_SNIPPETS"));
});

test("index.html 品牌为 V2.0", () => {
  assert.ok(indexHtml.includes("学习工作台 V2.0"));
  assert.ok(!indexHtml.includes("学习工作台 V1.0"));
});

test("面向用户文案不含原子事务等术语", () => {
  assert.ok(!v2Js.includes("原子事务"));
});

test("详情 runAi / 保存草稿连带备注与原文，空 questions 不传 ai_draft", () => {
  const runAi = v2Js.slice(v2Js.indexOf("const runAi = async"), v2Js.indexOf("root.querySelector(\"#v2-detail-ai\").addEventListener"));
  assert.ok(runAi.includes("#v2-detail-note"), "runAi 保存需连带备注");
  assert.ok(runAi.includes("#v2-detail-raw"), "runAi 保存需连带原文");
  assert.ok(runAi.includes("if (questions.length) savePatch.ai_draft"), "空 questions 不传 ai_draft");
  const saveDraft = v2Js.slice(v2Js.indexOf("#v2-save-draft\").addEventListener"), v2Js.indexOf("#v2-confirm\").addEventListener"));
  assert.ok(saveDraft.includes("#v2-detail-note") && saveDraft.includes("#v2-detail-raw"));
  assert.ok(saveDraft.includes("if (questions.length) savePatch.ai_draft"));
});

test("发送预览不截断：全部缩略图 + 完整原文可滚动", () => {
  const preview = v2Js.slice(v2Js.indexOf("function aiPreviewHtml"), v2Js.indexOf("function openAiPreview"));
  assert.ok(!preview.includes("slice(0, 4)"), "缩略图不应只取前 4");
  assert.ok(!preview.includes("slice(0, 120)"), "原文不应截断 120 字");
  assert.ok(preview.includes("v2-preview-raw"), "原文需可滚动容器");
  const css = fs.readFileSync(path.join(WEB_DIR, "v2.css"), "utf8");
  assert.ok(css.includes(".v2-preview-raw") && css.includes("overflow-y: auto"));
});

test("已入库 / 整理中详情禁用修改保存提交，保留查看放大关闭", () => {
  assert.ok(v2Js.includes("function applyDetailLock"));
  const openDetail = v2Js.slice(v2Js.indexOf("async function openDetail"), v2Js.indexOf("async function loadChapterOptions"));
  assert.ok(openDetail.includes("applyDetailLock(root, locked)"));
  assert.ok(/id="v2-detail-note"[^>]*\$\{locked \? "disabled" : ""\}/.test(openDetail), "备注锁定禁用");
  assert.ok(/id="v2-detail-raw"[^>]*\$\{locked \? "disabled" : ""\}/.test(openDetail), "原文锁定禁用");
  assert.ok(/id="v2-save-draft"[^>]*\$\{locked \? "disabled" : ""\}/.test(openDetail), "保存草稿锁定禁用");
  assert.ok(/id="v2-confirm"[^>]*\$\{locked \? "disabled" : ""\}/.test(openDetail), "提交锁定禁用");
  // 画廊放大不受锁定影响
  const gallery = v2Js.slice(v2Js.indexOf("function renderGallery"), v2Js.indexOf("function questionCard"));
  assert.ok(gallery.includes("openLightbox") && !gallery.includes("locked"), "查看放大保留");
});
