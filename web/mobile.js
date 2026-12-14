/**
 * 考研数学学习工作台 V2.0 —— 手机采集页（真接入独立局域网 /mobile-api/*）。
 *
 * 契约：V2-CONTRACT.md 第六节 / 第九节 B + 追加审计指令。
 * - 选择图片时只在手机本地压缩生成预览，不上传；
 * - 旋转 / 裁剪用画布对“当前预览”真正 bake，替换实际图片并刷新缩略图；多次操作基于当前图片坐标；
 * - 点击「全部发送到电脑」才上传最终版并提交；删除的图不上传；
 * - 上传并发受限防重复；上传失败可重试（已上传的不重复上传）；
 * - 裁剪面板实时显示选区；
 * - 配对脱敏、Bearer 会话、图片 Bearer + Blob（不写 URL）、长边 2048 / JPEG / ≤5MB；
 * - 仅引用 /mobile.css 与 /math-render.js；零远程 CDN；兼容 HTTP 非安全上下文。
 */

import { renderMathHtml, escapeHtml } from "./math-render.js";

export const LIMITS = {
  maxLongEdge: 2048,
  maxBytes: 5 * 1024 * 1024,
  compressThresholdBytes: 2.5 * 1024 * 1024,
  defaultQuality: 0.85,
  qualityLadder: [0.85, 0.78, 0.7, 0.62, 0.55, 0.48, 0.4],
  maxImagesPerQuestion: 9,
  maxQuestionsPerBatch: 20,
  uploadConcurrency: 2,
};

export const SOURCE_TYPES = ["paper", "screenshot", "handwritten", "draft", "other"];
export const SOURCE_LABELS = { paper: "纸质题", screenshot: "电子截图", handwritten: "手写题", draft: "草稿", other: "其他" };
export const IMAGE_ROLES = ["question", "attempt", "solution", "draft", "other"];
export const ROLE_LABELS = { question: "题干图", attempt: "我的作答/草稿", solution: "参考答案图", draft: "草稿纸", other: "其他" };
export const MODES = { multi: "同题多图", single: "每图一题" };

const SESSION_KEY = "mathwb.mobile.v2.session";

/* ============================ 纯几何 / 压缩规划 ============================ */

export function scaledSize(width, height, maxLongEdge = LIMITS.maxLongEdge) {
  const w = Math.max(1, Math.round(Number(width) || 1));
  const h = Math.max(1, Math.round(Number(height) || 1));
  const long = Math.max(w, h);
  if (long <= maxLongEdge) return { width: w, height: h };
  const ratio = maxLongEdge / long;
  return { width: Math.max(1, Math.round(w * ratio)), height: Math.max(1, Math.round(h * ratio)) };
}

export function rotateDims(width, height, degrees) {
  const turn = ((Number(degrees) || 0) % 360 + 360) % 360;
  if (turn === 90 || turn === 270) return { width: height, height: width };
  return { width, height };
}

export function clampCrop(crop, width, height) {
  const w = Math.max(1, Math.round(Number(width) || 1));
  const h = Math.max(1, Math.round(Number(height) || 1));
  if (!crop || typeof crop !== "object") return { x: 0, y: 0, w, h };
  let cw = Math.round(Number(crop.w) || 0);
  let ch = Math.round(Number(crop.h) || 0);
  cw = Math.min(Math.max(1, cw), w);
  ch = Math.min(Math.max(1, ch), h);
  let x = Math.round(Number(crop.x) || 0);
  let y = Math.round(Number(crop.y) || 0);
  x = Math.min(Math.max(0, x), w - cw);
  y = Math.min(Math.max(0, y), h - ch);
  return { x, y, w: cw, h: ch };
}

export function nextQuality(current) {
  const ladder = LIMITS.qualityLadder;
  const idx = ladder.indexOf(current);
  if (idx === -1) return ladder[0];
  return idx + 1 < ladder.length ? ladder[idx + 1] : null;
}

export function fitsBytes(bytes) {
  return Number(bytes) > 0 && Number(bytes) <= LIMITS.maxBytes;
}

export function needsCompression(width, height, bytes) {
  return Math.max(Number(width) || 0, Number(height) || 0) > LIMITS.maxLongEdge
    || Number(bytes) > LIMITS.compressThresholdBytes;
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${n} B`;
}

export function backoffMs(attempt) {
  const n = Math.max(0, Number(attempt) || 0);
  return Math.min(30000, 1000 * Math.pow(2, n));
}

export function moveItem(list, from, to) {
  const arr = Array.isArray(list) ? list.slice() : [];
  if (from < 0 || from >= arr.length) return arr;
  const target = Math.min(Math.max(0, to), arr.length - 1);
  const [picked] = arr.splice(from, 1);
  arr.splice(target, 0, picked);
  return arr;
}

export function connectionLabel(state) {
  if (state && state.paired) return "已连接电脑";
  if (state && state.pairing) return "配对中…";
  return "未配对 · 请扫电脑二维码";
}

export function extractPairToken(locationLike) {
  const hash = String((locationLike && locationLike.hash) || "");
  const search = String((locationLike && locationLike.search) || "");
  const fromHash = hash.match(/[#&]pair=([^&]+)/);
  if (fromHash) return decodeURIComponent(fromHash[1]);
  const fromSearch = search.match(/[?&]pair=([^&]+)/);
  if (fromSearch) return decodeURIComponent(fromSearch[1]);
  return "";
}

/* ============================ 画布 bake（浏览器默认实现） ============================ */

async function loadPreview(dataUrl) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("预览图解码失败"));
    img.src = dataUrl;
  });
}

async function encodeCanvas(canvas, quality) {
  let q = quality;
  let blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", q));
  while (blob && !fitsBytes(blob.size)) {
    const next = nextQuality(q);
    if (next === null) break;
    q = next;
    blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", q));
  }
  if (!blob) throw new Error("当前浏览器不支持 JPEG 压缩");
  if (!fitsBytes(blob.size)) throw new Error("处理后仍超过 5MB，请缩小裁剪范围");
  const dataUrl = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error("图片读取失败"));
    reader.readAsDataURL(blob);
  });
  return { dataUrl, bytes: blob.size, mime: "image/jpeg" };
}

/** 对当前预览应用旋转或裁剪，返回替换后的实际图片。 */
export async function canvasTransform(dataUrl, { rotation = 0, crop = null } = {}) {
  const img = await loadPreview(dataUrl);
  const sw = img.naturalWidth || img.width;
  const sh = img.naturalHeight || img.height;
  const region = clampCrop(crop, sw, sh);
  const turn = ((rotation % 360) + 360) % 360;
  const rw = turn === 90 || turn === 270 ? region.h : region.w;
  const rh = turn === 90 || turn === 270 ? region.w : region.h;
  const canvas = document.createElement("canvas");
  canvas.width = rw;
  canvas.height = rh;
  const ctx = canvas.getContext("2d");
  ctx.save();
  ctx.translate(canvas.width / 2, canvas.height / 2);
  ctx.rotate((turn * Math.PI) / 180);
  const dw = turn === 90 || turn === 270 ? canvas.height : canvas.width;
  const dh = turn === 90 || turn === 270 ? canvas.width : canvas.height;
  ctx.drawImage(img, region.x, region.y, region.w, region.h, -dw / 2, -dh / 2, dw, dh);
  ctx.restore();
  const encoded = await encodeCanvas(canvas, LIMITS.defaultQuality);
  return { width: canvas.width, height: canvas.height, ...encoded };
}

async function compressFile(file) {
  const url = URL.createObjectURL(file);
  try {
    const img = await loadPreview(url);
    const sw = img.naturalWidth || img.width;
    const sh = img.naturalHeight || img.height;
    if (!needsCompression(sw, sh, file.size)) {
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(new Error("图片读取失败"));
        reader.readAsDataURL(file);
      });
      return { width: sw, height: sh, bytes: file.size, dataUrl, mime: file.type || "image/jpeg" };
    }
    const target = scaledSize(sw, sh);
    const canvas = document.createElement("canvas");
    canvas.width = target.width;
    canvas.height = target.height;
    canvas.getContext("2d").drawImage(img, 0, 0, target.width, target.height);
    const encoded = await encodeCanvas(canvas, LIMITS.defaultQuality);
    return { width: canvas.width, height: canvas.height, ...encoded };
  } finally {
    URL.revokeObjectURL(url);
  }
}

/* ============================ 采集 store（无 DOM） ============================ */

export function createCaptureStore({ transport, idGen, now, transformImage } = {}) {
  const genId = idGen || (() => `img-${Math.random().toString(36).slice(2, 10)}`);
  const clock = now || (() => Date.now());
  const transform = transformImage || canvasTransform;
  const uploading = new Set();
  const state = {
    chunks: [{ id: "c1", images: [] }],
    mode: "multi",
    sourceType: "paper",
    note: "",
    subjectHint: "",
    rawText: "",
    submitting: false,
    lastFailed: null,
    lastError: "",
    progress: 0,
    submissions: [],
    session: null,
    paired: false,
    pairing: false,
  };

  function currentChunk() { return state.chunks[state.chunks.length - 1]; }
  function allImages() { return state.chunks.flatMap((chunk) => chunk.images); }
  function findImage(id) {
    for (const chunk of state.chunks) {
      const item = chunk.images.find((it) => it.id === id);
      if (item) return { chunk, item };
    }
    return null;
  }

  const store = {
    state,
    addImages(metas) {
      const chunk = currentChunk();
      const room = LIMITS.maxImagesPerQuestion - chunk.images.length;
      const accepted = (Array.isArray(metas) ? metas : []).slice(0, Math.max(0, room));
      accepted.forEach((meta) => {
        chunk.images.push({
          id: meta.id || genId(),
          name: meta.name || "未命名图片",
          source_type: SOURCE_TYPES.includes(meta.source_type) ? meta.source_type : "paper",
          role: IMAGE_ROLES.includes(meta.role) ? meta.role : "question",
          caption: meta.caption || "",
          width: meta.width || 0,
          height: meta.height || 0,
          bytes: meta.bytes || 0,
          dataUrl: meta.dataUrl || meta.previewUrl || "",
          previewUrl: meta.previewUrl || meta.dataUrl || "",
          mime: meta.mime || "image/jpeg",
          url: "",
          mobileUrl: "",
          status: "ready",
          addedAt: clock(),
        });
      });
      return accepted.length;
    },
    stageCurrent() {
      const chunk = currentChunk();
      if (!chunk.images.length) return false;
      if (state.chunks.length >= LIMITS.maxQuestionsPerBatch) return false;
      state.chunks.push({ id: `c${state.chunks.length + 1}`, images: [] });
      return true;
    },
    setRole(id, role) {
      const found = findImage(id);
      const valid = Boolean(found) && IMAGE_ROLES.includes(role);
      if (valid) found.item.role = role;
      return valid;
    },
    setSourceType(id, sourceType) {
      const found = findImage(id);
      const valid = Boolean(found) && SOURCE_TYPES.includes(sourceType);
      if (valid) found.item.source_type = sourceType;
      return valid;
    },
    setCaption(id, caption) {
      const found = findImage(id);
      if (!found) return false;
      found.item.caption = String(caption == null ? "" : caption).slice(0, 120);
      return true;
    },
    /** 旋转真正 bake 到当前预览，替换实际图片；坐标随之更新。 */
    async rotate(id) {
      const found = findImage(id);
      if (!found || !found.item.dataUrl) return false;
      const result = await transform(found.item.dataUrl, { rotation: 90 });
      found.item.dataUrl = result.dataUrl;
      found.item.previewUrl = result.dataUrl;
      found.item.width = result.width;
      found.item.height = result.height;
      found.item.bytes = result.bytes;
      found.item.mime = result.mime || "image/jpeg";
      found.item.url = "";
      found.item.mobileUrl = "";
      found.item.status = "ready";
      return true;
    },
    /** 裁剪按当前图片坐标 bake，替换实际图片。 */
    async setCrop(id, crop) {
      const found = findImage(id);
      if (!found || !found.item.dataUrl) return false;
      const region = clampCrop(crop, found.item.width, found.item.height);
      const result = await transform(found.item.dataUrl, { crop: region });
      found.item.dataUrl = result.dataUrl;
      found.item.previewUrl = result.dataUrl;
      found.item.width = result.width;
      found.item.height = result.height;
      found.item.bytes = result.bytes;
      found.item.mime = result.mime || "image/jpeg";
      found.item.url = "";
      found.item.mobileUrl = "";
      found.item.status = "ready";
      return true;
    },
    remove(id) {
      const found = findImage(id);
      if (!found) return false;
      found.chunk.images = found.chunk.images.filter((it) => it.id !== id);
      state.chunks = state.chunks.filter((chunk, index) => chunk.images.length || index === state.chunks.length - 1);
      if (!state.chunks.length) state.chunks = [{ id: "c1", images: [] }];
      return true;
    },
    move(id, direction) {
      const found = findImage(id);
      if (!found) return false;
      const from = found.chunk.images.findIndex((it) => it.id === id);
      const to = from + (direction === "up" ? -1 : 1);
      if (to < 0 || to >= found.chunk.images.length) return false;
      found.chunk.images = moveItem(found.chunk.images, from, to);
      return true;
    },
    setMode(mode) { if (mode === "multi" || mode === "single") state.mode = mode; return state.mode; },
    setNote(text) { state.note = String(text == null ? "" : text).slice(0, 2000); return state.note; },
    setSubjectHint(text) { state.subjectHint = String(text == null ? "" : text).slice(0, 40); return state.subjectHint; },
    setRawText(text) { state.rawText = String(text == null ? "" : text).slice(0, 8000); return state.rawText; },
    groups() {
      const nonEmpty = state.chunks.filter((chunk) => chunk.images.length);
      if (!nonEmpty.length && state.rawText.trim()) return [{ key: "text", label: "文字题", items: [] }];
      if (state.mode === "single") {
        return nonEmpty.flatMap((chunk) => chunk.images.map((item, index) => ({ key: `${chunk.id}-${index}`, label: `第 ${index + 1} 图`, items: [item] })));
      }
      return nonEmpty.map((chunk, index) => ({ key: chunk.id, label: `第 ${index + 1} 题（${chunk.images.length} 图）`, items: chunk.images }));
    },
    canSubmit() {
      const count = store.groups().length;
      return !state.submitting && state.paired && count > 0 && count <= LIMITS.maxQuestionsPerBatch
        && allImages().every((item) => item.dataUrl);
    },
    /** 并发受限地把最终版图片上传；已上传 / 在途 / 已删除的不重复上传。 */
    async ensureUploaded() {
      const pending = allImages().filter((item) => !item.url && item.dataUrl);
      let cursor = 0;
      let firstError = null;
      const worker = async () => {
        while (cursor < pending.length && !firstError) {
          const item = pending[cursor++];
          if (!item || item.url || uploading.has(item.id)) continue;
          uploading.add(item.id);
          item.status = "uploading";
          try {
            const base64 = String(item.dataUrl).split(",")[1] || "";
            const uploaded = await transport.upload(item.mime || "image/jpeg", base64);
            item.url = uploaded.url;
            item.mobileUrl = uploaded.mobile_url || "";
            item.status = "uploaded";
          } catch (err) {
            item.status = "failed";
            if (!firstError) firstError = err;
          } finally {
            uploading.delete(item.id);
          }
        }
      };
      const workers = Array.from({ length: Math.min(LIMITS.uploadConcurrency, pending.length) }, worker);
      await Promise.all(workers);
      if (firstError) throw firstError;
    },
    buildPayload() {
      return {
        items: store.groups().map((group) => ({
          title: "",
          source_type: group.items[0]?.source_type || state.sourceType,
          subject_hint: state.subjectHint || "",
          note: state.note,
          raw_text: state.rawText,
          images: group.items.map((item) => ({ url: item.url, caption: item.caption || item.name, role: item.role })),
        })),
      };
    },
    async runPipeline() {
      state.submitting = true;
      state.lastError = "";
      state.progress = 5;
      try {
        await store.ensureUploaded();
        state.progress = 60;
        const payload = store.buildPayload();
        const result = await transport.submit(payload, {
          onProgress: (value) => { state.progress = Math.min(100, 60 + Math.round((Number(value) || 0) * 0.4)); },
        });
        state.lastFailed = null;
        state.chunks = [{ id: "c1", images: [] }];
        state.rawText = "";
        state.note = "";
        state.progress = 100;
        // A failed history refresh must not prompt resubmission of a delivered batch.
        try { await store.refreshSubmissions(); } catch { /* Refresh independently in the UI. */ }
        return { ok: true, submission: result };
      } catch (err) {
        state.lastFailed = { at: clock() };
        state.lastError = err && err.message ? err.message : "发送失败";
        allImages().forEach((item) => { if (!item.url) item.status = "failed"; });
        return { ok: false, reason: "error", message: state.lastError, status: err && err.status };
      } finally {
        state.submitting = false;
      }
    },
    async submit() {
      if (state.submitting) return { ok: false, reason: "busy" };
      if (!store.canSubmit()) return { ok: false, reason: "not-ready" };
      return store.runPipeline();
    },
    async retry() {
      if (state.submitting) return { ok: false, reason: "busy" };
      if (!state.lastFailed) return { ok: false, reason: "nothing" };
      if (!store.canSubmit()) return { ok: false, reason: "not-ready" };
      return store.runPipeline();
    },
    async refreshSubmissions() {
      const result = await transport.list();
      state.submissions = Array.isArray(result) ? result : (result && result.items) || [];
      return state.submissions;
    },
    async analysis(id) {
      const result = await transport.getAnalysis(id);
      return (result && result.item) || result;
    },
  };
  return store;
}

/* ============================ 真接入 transport（Bearer + Blob） ============================ */

export function createMobileTransport({ fetchImpl, getToken, baseUrl = "" } = {}) {
  const doFetch = fetchImpl || ((...args) => fetch(...args));
  async function toError(response) {
    let data = {};
    try { data = JSON.parse(await response.text()); } catch (err) { data = {}; }
    const info = data && data.error ? data.error : null;
    const error = new Error((info && info.message) || `请求失败（HTTP ${response.status}）`);
    error.status = response.status;
    error.code = info ? info.code : "HTTP_ERROR";
    return error;
  }
  async function call(method, path, { body, blob } = {}) {
    const headers = { Accept: "application/json" };
    const token = getToken ? getToken() : "";
    if (token) headers.Authorization = `Bearer ${token}`;
    let payload;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json; charset=utf-8";
      payload = JSON.stringify(body);
    }
    const response = await doFetch(baseUrl + path, { method, headers, body: payload });
    if (blob) {
      if (!response.ok) throw await toError(response);
      return response.blob();
    }
    const text = await response.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (err) { data = {}; }
    if (!response.ok) throw await toError(response);
    return data;
  }
  return {
    kind: "mobile-api",
    pair: (pairToken, deviceName) => call("POST", "/mobile-api/pair", { body: { pair_token: pairToken, device_name: deviceName } }),
    session: () => call("GET", "/mobile-api/session"),
    upload: (mimeType, base64) => call("POST", "/mobile-api/uploads", { body: { mime_type: mimeType, data_base64: base64 } }),
    imageObjectUrl: async (mobileUrl) => {
      const blob = await call("GET", mobileUrl, { blob: true });
      return URL.createObjectURL(blob);
    },
    submit: async (payload, { onProgress } = {}) => {
      if (onProgress) onProgress(20);
      const result = await call("POST", "/mobile-api/submissions", { body: payload });
      if (onProgress) onProgress(100);
      return result;
    },
    list: (limit = 50) => call("GET", `/mobile-api/submissions?limit=${limit}`),
    getAnalysis: (id) => call("GET", `/mobile-api/submissions/${id}`),
  };
}

/* ============================ 视图绑定（仅浏览器） ============================ */

function mathHtml(text) { return renderMathHtml(text == null ? "" : String(text)); }

export function bootMobile(env = {}) {
  const doc = env.document || (typeof document !== "undefined" ? document : null);
  if (!doc) return null;
  const win = env.window || (typeof window !== "undefined" ? window : null);
  const storage = env.sessionStorage || (win && win.sessionStorage) || null;
  const locationLike = env.location || (win && win.location) || null;
  const historyLike = env.history || (win && win.history) || null;
  const $ = (id) => doc.getElementById(id);

  let sessionToken = "";
  try { sessionToken = (storage && storage.getItem(SESSION_KEY)) || ""; } catch (err) { sessionToken = ""; }

  const transport = env.transport || createMobileTransport({ fetchImpl: env.fetchImpl, getToken: () => sessionToken });
  const store = createCaptureStore({ transport });

  function toast(message, kind = "info") {
    const host = $("mobile-toast");
    if (!host) return;
    const node = doc.createElement("div");
    node.className = `m-toast is-${kind}`;
    node.setAttribute("role", kind === "error" ? "alert" : "status");
    node.textContent = message;
    host.appendChild(node);
    setTimeout(() => node.remove(), kind === "error" ? 6000 : 3200);
  }

  function setSession(token, session) {
    sessionToken = token || "";
    store.state.session = session || null;
    store.state.paired = Boolean(token);
    try {
      if (storage) { if (token) storage.setItem(SESSION_KEY, token); else storage.removeItem(SESSION_KEY); }
    } catch (err) { /* 仅内存持有 */ }
    renderConnection();
    renderGate();
  }

  function renderConnection() {
    const node = $("conn-status");
    if (node) node.textContent = connectionLabel(store.state);
  }

  function renderGate() {
    const gate = $("pair-gate");
    const main = $("capture-main");
    if (gate) gate.hidden = store.state.paired;
    if (main) main.hidden = !store.state.paired;
  }

  function statusText(item) {
    if (item.status === "failed") return "上传失败，可重试";
    if (item.status === "uploading") return "上传中…";
    if (item.status === "uploaded") return "已上传待发送";
    return "本地预览待发送";
  }

  function renderQueue() {
    const host = $("queue-list");
    if (!host) return;
    const groups = store.groups();
    const groupOf = new Map();
    groups.forEach((group) => group.items.forEach((item) => groupOf.set(item.id, group.label)));
    const images = store.state.chunks.flatMap((chunk) => chunk.images);
    host.innerHTML = images.map((item) => `
      <li class="m-card" data-id="${escapeHtml(item.id)}">
        <div class="m-card-top">
          <img class="m-thumb" src="${escapeHtml(item.previewUrl || item.dataUrl || "")}" alt="${escapeHtml(item.name)}">
          <div class="m-card-meta">
            <p class="m-name">${escapeHtml(item.name)}</p>
            <p class="m-sub">${escapeHtml(groupOf.get(item.id) || "")} · ${escapeHtml(SOURCE_LABELS[item.source_type] || item.source_type)} · ${escapeHtml(ROLE_LABELS[item.role] || item.role)} · ${item.width}×${item.height} · ${formatBytes(item.bytes)}</p>
            <p class="m-sub m-status-${escapeHtml(item.status)}">${escapeHtml(statusText(item))}</p>
          </div>
        </div>
        <div class="m-card-actions">
          <label class="m-field-inline">来源
            <select data-act="source" data-id="${escapeHtml(item.id)}">${SOURCE_TYPES.map((s) => `<option value="${s}"${s === item.source_type ? " selected" : ""}>${escapeHtml(SOURCE_LABELS[s])}</option>`).join("")}</select>
          </label>
          <label class="m-field-inline">角色
            <select data-act="role" data-id="${escapeHtml(item.id)}">${IMAGE_ROLES.map((r) => `<option value="${r}"${r === item.role ? " selected" : ""}>${escapeHtml(ROLE_LABELS[r])}</option>`).join("")}</select>
          </label>
          <button type="button" class="m-icon-btn" data-act="rotate" data-id="${escapeHtml(item.id)}" aria-label="旋转"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.4-5.7"/><path d="M20 4v4h-4"/></svg></button>
          <button type="button" class="m-icon-btn" data-act="crop" data-id="${escapeHtml(item.id)}" aria-label="裁剪"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M7 3v14h14"/><path d="M3 7h14v14"/></svg></button>
          <button type="button" class="m-icon-btn" data-act="up" data-id="${escapeHtml(item.id)}" aria-label="上移"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V6"/><path d="M6 12l6-6 6 6"/></svg></button>
          <button type="button" class="m-icon-btn" data-act="down" data-id="${escapeHtml(item.id)}" aria-label="下移"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v13"/><path d="M6 12l6 6 6-6"/></svg></button>
          <button type="button" class="m-icon-btn m-danger" data-act="remove" data-id="${escapeHtml(item.id)}" aria-label="删除"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16"/><path d="M9 7V5h6v2"/><path d="M6 7l1 13h10l1-13"/></svg></button>
        </div>
      </li>`).join("");
    const empty = $("queue-empty");
    if (empty) empty.hidden = groups.length > 0;
    const count = $("queue-count");
    if (count) count.textContent = `${images.length} 张 / ${groups.length} 题` +
      (groups.length > LIMITS.maxQuestionsPerBatch ? " · 一次最多发送 20 题，请分批发送" : "");
    const submitBtn = $("btn-submit");
    if (submitBtn) submitBtn.disabled = !store.canSubmit();
    const stageBtn = $("btn-stage");
    if (stageBtn) stageBtn.disabled = !currentHasImages();
    const retryBtn = $("btn-retry");
    if (retryBtn) retryBtn.hidden = !store.state.lastFailed;
    const progress = $("submit-progress");
    if (progress) {
      progress.value = store.state.progress;
      progress.hidden = !store.state.submitting && store.state.progress === 0;
    }
    const err = $("submit-error");
    if (err) { err.hidden = !store.state.lastError; err.textContent = store.state.lastError; }
  }

  function currentHasImages() {
    return store.state.chunks[store.state.chunks.length - 1].images.length > 0;
  }

  function renderAnalysisBlock(item) {
    const draft = item.ai_draft;
    const imported = item.imported_mistakes_analysis || [];
    const questions = (draft && draft.questions) || [];
    if (item.status === "imported" && imported.length) {
      return imported.map((q) => `
        <div class="m-detail-q">
          <p class="m-name">${escapeHtml(q.title || "已入库错题")}</p>
          <p class="m-sub">${escapeHtml(q.subject || "")} · ${escapeHtml(q.chapter || "")} · ${escapeHtml(q.question_type || "")}</p>
          <div class="m-math">${mathHtml(q.stem)}</div>
          ${q.solution ? `<div class="m-math">${mathHtml(q.solution)}</div>` : ""}
          ${q.key_takeaway ? `<div class="m-math m-takeaway">${mathHtml(q.key_takeaway)}</div>` : ""}
        </div>`).join("");
    }
    if (questions.length) {
      return questions.map((q) => `
        <div class="m-detail-q">
          <p class="m-name">${escapeHtml(q.title || "草稿题目")}</p>
          <p class="m-sub">${escapeHtml(q.subject || "")} · ${escapeHtml(q.chapter || "")} · 置信度 ${escapeHtml(q.confidence || "未知")}</p>
          <div class="m-math">${mathHtml(q.stem)}</div>
          ${q.derivation ? `<p class="m-label">推导</p><div class="m-math">${mathHtml(q.derivation)}</div>` : ""}
          ${q.final_answer ? `<p class="m-label">答案</p><div class="m-math">${mathHtml(q.final_answer)}</div>` : ""}
          ${q.error_analysis ? `<p class="m-label">错因</p><div class="m-math">${mathHtml(q.error_analysis)}</div>` : ""}
          ${q.key_takeaway ? `<div class="m-math m-takeaway">${mathHtml(q.key_takeaway)}</div>` : ""}
          ${(q.variants || []).length ? `<p class="m-label">变式</p><div class="m-math">${mathHtml((q.variants || []).join("\n"))}</div>` : ""}
          ${(q.doubts || []).length ? `<p class="m-label m-uncertain">疑点（需人工核对）</p><div class="m-math m-uncertain">${mathHtml((q.doubts || []).join("\n"))}</div>` : ""}
        </div>`).join("");
    }
    return `<p class="m-sub m-uncertain">${escapeHtml(item.ai_error || "暂无解析：请在电脑端人工触发 AI 整理或确认入库后查看")}</p>`;
  }

  async function renderSubmissions() {
    const host = $("submission-list");
    if (!host) return;
    try {
      await store.refreshSubmissions();
    } catch (err) {
      if (err && err.status === 401) { setSession("", null); toast("会话已失效，请重新扫码", "error"); }
      else toast(err.message || "刷新失败", "error");
      return;
    }
    const list = store.state.submissions;
    const empty = $("submission-empty");
    if (empty) empty.hidden = list.length > 0;
    host.innerHTML = list.map((record) => `
      <li class="m-card" data-sub="${record.id}">
        <p class="m-name">${escapeHtml(record.title || record.source_type_label || "提交")} · ${escapeHtml(record.status_label || record.status)}</p>
        <p class="m-sub">${escapeHtml(record.created_at || "")} · ${(record.images || []).length} 图${record.note ? ` · 备注：${escapeHtml(record.note)}` : ""}</p>
        <div class="m-card-actions">
          <button type="button" class="m-btn m-btn-small" data-act="view" data-sub="${record.id}">查看题目与解析</button>
        </div>
        <div class="m-detail" data-detail="${record.id}" hidden></div>
      </li>`).join("");
  }

  async function handleFiles(fileList, sourceLabel) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const room = LIMITS.maxImagesPerQuestion - store.state.chunks[store.state.chunks.length - 1].images.length;
    if (room <= 0) { toast(`单题最多 ${LIMITS.maxImagesPerQuestion} 张，请先「暂存这题」`, "warn"); return; }
    const picked = files.slice(0, room);
    if (files.length > room) toast(`仅导入前 ${room} 张（单题上限 ${LIMITS.maxImagesPerQuestion}）`, "warn");
    const sourceType = ($("sel-source") || {}).value || "paper";
    const role = ($("sel-role") || {}).value || "question";
    let added = 0;
    for (const file of picked) {
      if (!/^image\//.test(file.type)) { toast(`跳过非图片文件：${file.name}`, "warn"); continue; }
      try {
        const processed = await compressFile(file);
        store.addImages([{
          name: file.name || `${sourceLabel}-${added + 1}.jpg`,
          source_type: sourceType, role,
          width: processed.width, height: processed.height, bytes: processed.bytes,
          dataUrl: processed.dataUrl, previewUrl: processed.dataUrl, mime: processed.mime,
        }]);
        added += 1;
      } catch (err) {
        toast(`${file.name}：${err.message}`, "error");
      }
    }
    if (added) toast(`已本地压缩 ${added} 张（长边 ≤ ${LIMITS.maxLongEdge}px），点发送才上传`, "success");
    renderQueue();
  }

  /* ---- 裁剪面板：实时显示选区 ---- */
  function openCrop(id) {
    const found = store.state.chunks.flatMap((c) => c.images).find((it) => it.id === id);
    const panel = $("crop-panel");
    if (!found || !panel) return;
    panel.hidden = false;
    panel.dataset.id = id;
    const set = (name, value, max) => {
      const input = panel.querySelector(`[data-crop="${name}"]`);
      if (input) { input.max = String(max); input.value = String(value); }
    };
    set("x", 0, found.width);
    set("y", 0, found.height);
    set("w", found.width, found.width);
    set("h", found.height, found.height);
    const preview = panel.querySelector("img");
    if (preview) {
      preview.src = found.previewUrl || found.dataUrl;
      preview.onload = updateCropSelection;
    }
    updateCropSelection();
  }

  function updateCropSelection() {
    const panel = $("crop-panel");
    if (!panel || panel.hidden) return;
    const id = panel.dataset.id;
    const found = store.state.chunks.flatMap((c) => c.images).find((it) => it.id === id);
    const preview = panel.querySelector("img");
    const box = panel.querySelector("[data-crop-select]");
    const hint = panel.querySelector("[data-crop-hint]");
    if (!found || !preview || !box) return;
    const read = (name) => Number(panel.querySelector(`[data-crop="${name}"]`).value) || 0;
    const c = clampCrop({ x: read("x"), y: read("y"), w: read("w"), h: read("h") }, found.width, found.height);
    const naturalW = found.width || 1;
    const naturalH = found.height || 1;
    const dispW = preview.clientWidth || naturalW;
    const dispH = preview.clientHeight || naturalH;
    const scaleX = dispW / naturalW;
    const scaleY = dispH / naturalH;
    box.style.left = `${Math.round(c.x * scaleX)}px`;
    box.style.top = `${Math.round(c.y * scaleY)}px`;
    box.style.width = `${Math.round(c.w * scaleX)}px`;
    box.style.height = `${Math.round(c.h * scaleY)}px`;
    if (hint) hint.textContent = `选区 ${c.w}×${c.h} @ (${c.x},${c.y})，应用后替换原图`;
  }

  async function applyCrop() {
    const panel = $("crop-panel");
    if (!panel || panel.hidden) return;
    const read = (name) => Number(panel.querySelector(`[data-crop="${name}"]`).value) || 0;
    const ok = await store.setCrop(panel.dataset.id, { x: read("x"), y: read("y"), w: read("w"), h: read("h") });
    panel.hidden = true;
    if (ok) toast("裁剪已应用到图片", "success");
    renderQueue();
  }

  async function doPair(token) {
    store.state.pairing = true;
    renderConnection();
    const gateMsg = $("pair-message");
    try {
      const deviceName = (navigator.userAgent || "手机浏览器").slice(0, 60);
      const result = await transport.pair(token, deviceName);
      setSession(result.session_token, result);
      if (gateMsg) gateMsg.textContent = "";
      toast("配对成功，可以开始拍题", "success");
      await loadSessionMeta();
      await renderSubmissions();
    } catch (err) {
      store.state.pairing = false;
      renderConnection();
      if (gateMsg) {
        gateMsg.textContent = err.code === "PAIR_EXPIRED" ? "配对码已过期，请在电脑端刷新二维码后重扫"
          : err.code === "PAIR_INVALID" ? "配对码无效或已被使用，请在电脑端刷新二维码后重扫"
          : `配对失败：${err.message}`;
      }
      toast("配对失败，请重新扫码", "error");
    }
  }

  async function loadSessionMeta() {
    try {
      const session = await transport.session();
      store.state.session = session;
      const subjectSel = $("sel-subject");
      if (subjectSel && session.subjects) {
        subjectSel.innerHTML = '<option value="">自动</option>' + session.subjects.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
      }
    } catch (err) {
      if (err && err.status === 401) { setSession("", null); toast("会话已失效，请重新扫码", "error"); }
    }
  }

  function wire() {
    renderConnection();
    renderGate();
    const cameraInput = $("input-camera");
    const albumInput = $("input-album");
    const cameraBtn = $("btn-camera");
    const albumBtn = $("btn-album");
    if (cameraBtn && cameraInput) cameraBtn.addEventListener("click", () => cameraInput.click());
    if (albumBtn && albumInput) albumBtn.addEventListener("click", () => albumInput.click());
    if (cameraInput) cameraInput.addEventListener("change", (event) => { handleFiles(event.target.files, "拍照"); event.target.value = ""; });
    if (albumInput) albumInput.addEventListener("change", (event) => { handleFiles(event.target.files, "相册"); event.target.value = ""; });

    const modeMulti = $("mode-multi");
    const modeSingle = $("mode-single");
    if (modeMulti) modeMulti.addEventListener("change", () => { if (modeMulti.checked) { store.setMode("multi"); renderQueue(); } });
    if (modeSingle) modeSingle.addEventListener("change", () => { if (modeSingle.checked) { store.setMode("single"); renderQueue(); } });
    const note = $("note");
    if (note) note.addEventListener("input", () => store.setNote(note.value));
    const subject = $("sel-subject");
    if (subject) subject.addEventListener("change", () => store.setSubjectHint(subject.value));
    const rawText = $("raw-text");
    if (rawText) rawText.addEventListener("input", () => {
      store.setRawText(rawText.value);
      if (!store.state.chunks.some(chunk => chunk.images.length)) renderQueue();
    });
    const source = $("sel-source");
    if (source) source.addEventListener("change", () => { store.state.sourceType = source.value; });
    const stageBtn = $("btn-stage");
    if (stageBtn) stageBtn.addEventListener("click", () => {
      if (store.stageCurrent()) { toast("已暂存本题，继续拍下一题", "success"); renderQueue(); }
      else toast("当前题还没有图片，或已达批量上限", "warn");
    });

    const queue = $("queue-list");
    if (queue) queue.addEventListener("click", async (event) => {
      const btn = event.target.closest("[data-act]");
      if (!btn || !btn.dataset.id) return;
      const id = btn.dataset.id;
      const act = btn.dataset.act;
      if (act === "rotate") { await store.rotate(id); renderQueue(); }
      else if (act === "up") { store.move(id, "up"); renderQueue(); }
      else if (act === "down") { store.move(id, "down"); renderQueue(); }
      else if (act === "remove") { store.remove(id); renderQueue(); }
      else if (act === "crop") { openCrop(id); }
    });
    if (queue) queue.addEventListener("change", (event) => {
      const sel = event.target.closest("select[data-act]");
      if (!sel) return;
      if (sel.dataset.act === "role") store.setRole(sel.dataset.id, sel.value);
      else if (sel.dataset.act === "source") store.setSourceType(sel.dataset.id, sel.value);
      renderQueue();
    });

    const cropPanel = $("crop-panel");
    if (cropPanel) {
      cropPanel.addEventListener("input", (event) => { if (event.target.matches("[data-crop]")) updateCropSelection(); });
      const apply = $("crop-apply");
      const cancel = $("crop-cancel");
      if (apply) apply.addEventListener("click", applyCrop);
      if (cancel) cancel.addEventListener("click", () => { cropPanel.hidden = true; });
    }

    const submitBtn = $("btn-submit");
    if (submitBtn) submitBtn.addEventListener("click", async () => {
      if (!store.canSubmit()) return;
      submitBtn.disabled = true;
      const result = await store.submit();
      if (result.ok) { rawText.value = ""; note.value = ""; }
      if (result.ok) toast(`已发送 ${result.submission.count || ""} 题到电脑`, "success");
      else if (result.reason === "error") {
        if (result.status === 401) { setSession("", null); toast("会话已失效，请重新扫码", "error"); }
        else toast(result.message, "error");
      }
      renderQueue();
      await renderSubmissions();
    });
    const retryBtn = $("btn-retry");
    if (retryBtn) retryBtn.addEventListener("click", async () => {
      retryBtn.disabled = true;
      const result = await store.retry();
      if (result.ok) { rawText.value = ""; note.value = ""; }
      retryBtn.disabled = false;
      if (result.ok) toast("重试成功", "success");
      else if (result.reason === "error") toast(result.message, "error");
      renderQueue();
      await renderSubmissions();
    });

    const refreshBtn = $("btn-refresh-subs");
    if (refreshBtn) refreshBtn.addEventListener("click", () => renderSubmissions());

    const subs = $("submission-list");
    if (subs) subs.addEventListener("click", async (event) => {
      const btn = event.target.closest('[data-act="view"]');
      if (!btn) return;
      const id = Number(btn.dataset.sub);
      const detail = subs.querySelector(`[data-detail="${id}"]`);
      if (!detail) return;
      if (!detail.hidden) { detail.hidden = true; return; }
      try {
        const item = await store.analysis(id);
        detail.hidden = false;
        detail.innerHTML = renderAnalysisBlock(item);
      } catch (err) {
        if (err && err.status === 401) { setSession("", null); toast("会话已失效，请重新扫码", "error"); }
        else toast(err.message || "加载解析失败", "error");
      }
    });

    const pairRetry = $("btn-pair-retry");
    if (pairRetry) pairRetry.addEventListener("click", () => {
      const token = extractPairToken(locationLike);
      if (token) doPair(token);
      else toast("未检测到配对码，请扫描电脑端二维码", "warn");
    });

    renderQueue();
    bootstrapSession();
  }

  async function bootstrapSession() {
    const token = extractPairToken(locationLike);
    if (token) {
      if (historyLike && historyLike.replaceState) historyLike.replaceState(null, "", "/mobile.html");
      await doPair(token);
      return;
    }
    if (sessionToken) {
      store.state.paired = true;
      renderConnection();
      renderGate();
      await loadSessionMeta();
      if (store.state.paired) await renderSubmissions();
      renderQueue();
      return;
    }
    renderGate();
  }

  wire();
  return { store, transport, renderQueue, renderSubmissions, toast };
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => bootMobile());
  else bootMobile();
}
