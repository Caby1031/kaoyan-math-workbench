/**
 * 考研数学学习工作台 V2.0 —— 桌面端扩展（错题收件箱 / 局域网扫码 / AI 中转设置与用量）。
 *
 * 契约：V2-CONTRACT.md 第五~九节。
 * - 通过 web/api.js 的 V2 方法真接入后端 /api/v2/*；
 * - 二维码使用本地 /vendor/qrcode.js 全局 qrcode(0,'M')，不联网；
 * - 所有后端 / AI 文本经 escapeHtml / renderMathHtml 后才进入 DOM；
 * - 绝不自动外发 AI：仅用户点击「AI 整理 / 批量 AI / 测试连接」触发；
 * - API Key 不存 localStorage / URL / 日志；留空提交保留后端加密密钥；
 * - 自有弹层 / 确认 / 灯箱挂载在 body 下独立容器，不占用 V1 #modal-root / #confirm-root。
 */

import { api, errorMessage } from "./api.js";
import { renderMathHtml, escapeHtml, MATH_SNIPPETS } from "./math-render.js";

const h = escapeHtml;
const math = (text) => renderMathHtml(text == null ? "" : String(text));
const $ = (id) => document.getElementById(id);

const STATUS_TABS = [
  { key: "", label: "全部" },
  { key: "pending", label: "待整理" },
  { key: "ready", label: "草稿待确认" },
  { key: "failed", label: "解析失败" },
  { key: "imported", label: "已入错题本" },
];

const state = {
  view: "overview",
  inbox: { status: "", origin: "", source_type: "", q: "", page: 1, page_size: 10, items: [], total: 0, counts: null, selection: new Set() },
  lan: { status: null, interfaces: [], drawerOpen: false, timer: null },
  ai: { config: null, usage: null },
  detail: { id: null, item: null, questions: [], dirty: false, busy: false, token: 0 },
  aiBusy: new Set(),
  batchBusy: false,
  modalOpen: 0,
  refreshTimer: null,
};

/* ============================ 通用 UI（独立于 V1 弹层） ============================ */

function toast(message, kind = "info") {
  const stack = $("toast-stack");
  if (!stack) return;
  const node = document.createElement("div");
  node.className = `toast is-${kind}`;
  node.setAttribute("role", kind === "error" ? "alert" : "status");
  node.innerHTML = `<span class="toast-icon" aria-hidden="true">${kind === "error" ? "✕" : kind === "success" ? "✓" : "i"}</span><span>${h(message)}</span>`;
  stack.appendChild(node);
  setTimeout(() => node.remove(), kind === "error" ? 6000 : 3200);
}

function openOverlay(html, { wide = false } = {}) {
  closeOverlay();
  const root = document.createElement("div");
  root.className = "v2-overlay";
  root.innerHTML = `<div class="v2-modal ${wide ? "v2-modal-wide" : ""}" role="dialog" aria-modal="true">${html}</div>`;
  document.body.appendChild(root);
  document.body.style.overflow = "hidden";
  state.modalOpen += 1;
  root.addEventListener("click", (event) => { if (event.target === root) closeOverlay(); });
  root.querySelectorAll("[data-v2-close]").forEach((btn) => btn.addEventListener("click", closeOverlay));
  const focusTarget = root.querySelector("input, textarea, select, button");
  if (focusTarget) focusTarget.focus();
  return root;
}

function closeOverlay() {
  const overlays = document.querySelectorAll(".v2-overlay");
  const root = overlays[overlays.length - 1];
  if (root) {
    // 关闭详情时清除详情 id 并使旧异步回包失效；关闭扫码抽屉时停掉刷新定时器
    if (root.dataset.token) {
      state.detail.id = null;
      state.detail.token += 1;
    }
    if (root.querySelector("#v2-lan-body")) {
      if (state.lan.timer) clearInterval(state.lan.timer);
      state.lan.timer = null;
      state.lan.drawerOpen = false;
    }
    root.remove();
  }
  if (state.modalOpen > 0) state.modalOpen -= 1;
  if (state.modalOpen === 0) document.body.style.overflow = "";
}

function confirmDialog({ title, message, confirmText = "确认", danger = false }) {
  return new Promise((resolve) => {
    const root = document.createElement("div");
    root.className = "v2-overlay v2-overlay-confirm";
    root.innerHTML = `
      <div class="v2-confirm" role="alertdialog" aria-modal="true">
        <h2>${h(title)}</h2>
        <p>${h(message)}</p>
        <div class="btn-row">
          <button type="button" class="btn btn-outline" data-no>取消</button>
          <button type="button" class="btn ${danger ? "btn-danger" : "btn-primary"}" data-yes>${h(confirmText)}</button>
        </div>
      </div>`;
    document.body.appendChild(root);
    const finish = (value) => { root.remove(); resolve(value); };
    root.querySelector("[data-yes]").addEventListener("click", () => finish(true));
    root.querySelector("[data-no]").addEventListener("click", () => finish(false));
    root.addEventListener("click", (event) => { if (event.target === root) finish(false); });
    root.querySelector("[data-yes]").focus();
  });
}

function openLightbox(url, caption) {
  const box = document.createElement("div");
  box.className = "v2-lightbox";
  box.innerHTML = `<img src="${h(url)}" alt="${h(caption || "原图")}">`;
  box.addEventListener("click", () => box.remove());
  document.body.appendChild(box);
}

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const previews = document.querySelectorAll(".v2-preview");
  if (previews.length) { previews[previews.length - 1].querySelector("[data-no]").click(); return; }
  const lightbox = document.querySelector(".v2-lightbox");
  if (lightbox) { lightbox.remove(); return; }
  const confirm = document.querySelector(".v2-overlay-confirm");
  if (confirm) { confirm.querySelector("[data-no]").click(); return; }
  if (document.querySelector(".v2-overlay")) closeOverlay();
});

function statusBadge(item) {
  const cls = { pending: "tag-warn", processing: "tag-accent", ready: "tag-jade", failed: "tag-danger", imported: "tag-quiet" }[item.status] || "tag-quiet";
  return `<span class="tag ${cls}">${h(item.status_label || item.status)}</span>`;
}

/* ============================ 收件箱列表 ============================ */

function inboxShell() {
  return `
    <section class="panel">
      <div class="panel-head v2-toolbar">
        <h3>错题收件箱</h3>
        <div class="v2-toolbar-actions">
          <span class="badge badge-quiet" id="v2-lan-capsule">局域网未开启</span>
          <button type="button" class="btn btn-small btn-outline" id="v2-lan-open">开启手机传题 / 查看二维码</button>
          <button type="button" class="btn btn-small btn-primary" id="v2-inbox-add">+ 桌面新增 / 批量传题</button>
          <button type="button" class="btn btn-small btn-outline" id="v2-inbox-batch-ai">批量 AI 整理解析</button>
        </div>
      </div>
      <div class="filter-row v2-filters">
        <div class="subject-tabs" id="v2-status-tabs">
          ${STATUS_TABS.map((tab) => `<button type="button" class="subject-tab ${tab.key === state.inbox.status ? "is-active" : ""}" data-status="${tab.key}">${tab.label}</button>`).join("")}
        </div>
        <label class="field"><span class="field-label">来源</span>
          <select id="v2-filter-origin"><option value="">全部来源</option><option value="mobile">手机</option><option value="desktop">桌面</option></select>
        </label>
        <label class="field"><span class="field-label">类型</span>
          <select id="v2-filter-source"><option value="">全部类型</option></select>
        </label>
        <label class="field field-grow"><span class="field-label">关键词</span>
          <input type="search" id="v2-filter-q" placeholder="搜索标题 / 备注 / 原文">
        </label>
      </div>
      <p class="filter-summary" id="v2-inbox-summary"></p>
      <div class="mistake-list" id="v2-inbox-list"></div>
      <p class="empty-hint empty-block" id="v2-inbox-empty" hidden>收件箱为空。用手机扫码传题，或点「桌面新增」录入素材。</p>
      <nav class="pager" id="v2-inbox-pager"></nav>
    </section>`;
}

async function loadInbox() {
  const root = $("v2-inbox-root");
  if (!root) return;
  if (!root.dataset.built) {
    root.innerHTML = inboxShell();
    root.dataset.built = "1";
    wireInboxShell(root);
  }
  const f = state.inbox;
  try {
    const data = await api.listInbox({
      status: f.status || undefined, origin: f.origin || undefined,
      source_type: f.source_type || undefined, q: f.q || undefined,
      page: f.page, page_size: f.page_size,
    });
    f.items = data.items || [];
    f.total = data.total || 0;
    f.counts = data.counts || null;
    renderInboxList();
    updateInboxBadge();
  } catch (err) {
    toast(errorMessage(err), "error");
  }
  loadLanStatus();
}

function updateInboxBadge() {
  const badge = $("nav-inbox-count");
  if (!badge) return;
  const n = state.inbox.counts ? state.inbox.counts.pending_badge : 0;
  badge.textContent = String(n || 0);
  badge.hidden = !n;
}

function renderInboxList() {
  const host = $("v2-inbox-list");
  if (!host) return;
  const items = state.inbox.items;
  $("v2-inbox-empty").hidden = items.length > 0;
  const counts = state.inbox.counts || {};
  const by = counts.by_status || {};
  $("v2-inbox-summary").textContent = `共 ${state.inbox.total} 条 · 待整理 ${by.pending || 0} · 草稿待确认 ${by.ready || 0} · 失败 ${by.failed || 0} · 已入库 ${by.imported || 0}`;
  host.innerHTML = items.map((item) => {
    const locked = item.status === "imported" || item.status === "processing";
    const busy = state.aiBusy.has(item.id);
    return `
    <article class="mistake-card" data-inbox="${item.id}">
      <div class="mistake-head">
        <label class="check v2-select"><input type="checkbox" data-select="${item.id}" ${state.inbox.selection.has(item.id) ? "checked" : ""} ${locked ? "disabled" : ""} aria-label="选择该素材"><span></span></label>
        <h3 class="mistake-title">${h(item.title || item.source_type_label || "未命名素材")}</h3>
        ${statusBadge(item)}
      </div>
      <div class="mistake-meta">
        <span class="tag tag-accent">${h(item.source_type_label || item.source_type)}</span>
        <span>${item.origin === "mobile" ? `手机 · ${h(item.origin_device_name || item.origin_device_id || "")}` : "桌面录入"}</span>
        <span>${(item.images || []).length} 张图</span>
        ${item.subject_hint ? `<span>${h(item.subject_hint)}</span>` : ""}
        ${item.ai_model_used ? `<span>模型 ${h(item.ai_model_used)}</span>` : ""}
      </div>
      ${item.note ? `<p class="mini-meta">备注：${h(item.note)}</p>` : ""}
      ${item.ai_error ? `<p class="mini-meta due-label is-overdue">AI 错误：${h(item.ai_error)}</p>` : ""}
      <div class="mistake-thumbs">${(item.images || []).slice(0, 4).map((img) => `<img class="mistake-thumb" src="${h(img.url)}" alt="${h(img.caption || "素材图")}">`).join("")}</div>
      <div class="mistake-foot">
        <span class="mini-meta">${h(item.created_at || "")}</span>
        <div class="mistake-actions">
          <button type="button" class="btn btn-small btn-outline" data-ai="${item.id}" ${locked || busy ? "disabled" : ""}>${busy ? "整理中…" : "AI 整理"}</button>
          <button type="button" class="btn btn-small btn-primary" data-open="${item.id}">查看 / 核对入库</button>
          <button type="button" class="btn btn-small btn-danger-outline" data-del="${item.id}">删除</button>
        </div>
      </div>
    </article>`;
  }).join("");
  renderInboxPager();
}

function renderInboxPager() {
  const host = $("v2-inbox-pager");
  if (!host) return;
  const pages = Math.max(1, Math.ceil(state.inbox.total / state.inbox.page_size));
  const current = state.inbox.page;
  if (pages <= 1) { host.innerHTML = ""; return; }
  host.innerHTML = `
    <button type="button" class="pager-btn" data-page="${current - 1}" ${current === 1 ? "disabled" : ""}>上一页</button>
    <span class="pager-info">第 ${current} / ${pages} 页</span>
    <button type="button" class="pager-btn" data-page="${current + 1}" ${current === pages ? "disabled" : ""}>下一页</button>`;
  host.querySelectorAll("[data-page]").forEach((btn) => btn.addEventListener("click", async () => {
    state.inbox.page = Number(btn.dataset.page);
    await loadInbox();
  }));
}

function wireInboxShell(root) {
  root.querySelector("#v2-status-tabs").addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-status]");
    if (!btn) return;
    state.inbox.status = btn.dataset.status;
    state.inbox.page = 1;
    root.querySelectorAll("#v2-status-tabs .subject-tab").forEach((b) => b.classList.toggle("is-active", b === btn));
    await loadInbox();
  });
  root.querySelector("#v2-filter-origin").addEventListener("change", async (event) => { state.inbox.origin = event.target.value; state.inbox.page = 1; await loadInbox(); });
  root.querySelector("#v2-filter-source").addEventListener("change", async (event) => { state.inbox.source_type = event.target.value; state.inbox.page = 1; await loadInbox(); });
  let debounceHandle = null;
  root.querySelector("#v2-filter-q").addEventListener("input", (event) => {
    clearTimeout(debounceHandle);
    debounceHandle = setTimeout(async () => { state.inbox.q = event.target.value.trim(); state.inbox.page = 1; await loadInbox(); }, 300);
  });
  root.querySelector("#v2-lan-open").addEventListener("click", openLanDrawer);
  root.querySelector("#v2-inbox-add").addEventListener("click", openDesktopAdd);
  root.querySelector("#v2-inbox-batch-ai").addEventListener("click", batchAi);
  root.querySelector("#v2-inbox-list").addEventListener("click", async (event) => {
    const aiBtn = event.target.closest("[data-ai]");
    const openBtn = event.target.closest("[data-open]");
    const delBtn = event.target.closest("[data-del]");
    const thumb = event.target.closest(".mistake-thumb");
    if (thumb) { openLightbox(thumb.src, thumb.alt); return; }
    if (aiBtn) { await analyzeSingle(Number(aiBtn.dataset.ai)); return; }
    if (openBtn) { await openDetail(Number(openBtn.dataset.open)); return; }
    if (delBtn) { await deleteInbox(Number(delBtn.dataset.del)); return; }
  });
  root.querySelector("#v2-inbox-list").addEventListener("change", (event) => {
    const box = event.target.closest("[data-select]");
    if (!box) return;
    const id = Number(box.dataset.select);
    if (box.checked) state.inbox.selection.add(id); else state.inbox.selection.delete(id);
  });
  // 来源类型选项来自 meta
  api.meta().then((meta) => {
    const sel = root.querySelector("#v2-filter-source");
    const labels = meta.inbox_source_type_labels || {};
    sel.innerHTML = '<option value="">全部类型</option>' + Object.keys(labels).map((key) => `<option value="${h(key)}">${h(labels[key])}</option>`).join("");
  }).catch(() => {});
}

async function deleteInbox(id) {
  const ok = await confirmDialog({ title: "删除该收件箱素材？", message: "不会删除已入错题本的错题，也不会删除物理图片文件。", confirmText: "确认删除", danger: true });
  if (!ok) return;
  try {
    await api.deleteInbox(id);
    state.inbox.selection.delete(id);
    toast("已删除", "success");
    await loadInbox();
  } catch (err) { toast(errorMessage(err), "error"); }
}

/* ---- AI 发送前预览：展示实际将送出的素材 + 已保存中转配置 + 条目数，用户确认才发 ---- */

function aiPreviewHtml(items, { extra, mode, useReasoning, config }) {
  const c = (config && config.config) || {};
  const rows = items.map((item) => `
    <li class="v2-preview-item">
      <div class="mistake-thumbs v2-preview-thumbs">${(item.images || []).map((img) => `<img class="mistake-thumb" src="${h(img.url)}" alt="${h(img.caption || "素材图")}">`).join("")}</div>
      <div class="v2-preview-meta">
        <p class="mini-title">${h(item.title || item.source_type_label || "未命名素材")}</p>
        <p class="mini-meta">${h(item.source_type_label || item.source_type || "")} · ${(item.images || []).length} 图${item.subject_hint ? ` · ${h(item.subject_hint)}` : ""}</p>
        ${item.note ? `<p class="mini-meta">备注：${h(item.note)}</p>` : ""}
        ${item.raw_text ? `<div class="v2-preview-raw"><p class="mini-meta">原文：</p><p class="mini-meta">${h(String(item.raw_text))}</p></div>` : ""}
      </div>
    </li>`).join("");
  return `
    <p class="modal-section-title">将送出的素材（${items.length} 条）</p>
    <ul class="v2-preview-list">${rows}</ul>
    <div class="v2-preview-config">
      <p class="mini-meta">中转地址：${h(c.base_url || "未配置")}</p>
      <p class="mini-meta">视觉模型：${h(c.vision_model || "未配置")}${c.reasoning_model ? ` · 推理模型：${h(c.reasoning_model)}` : ""}</p>
      <p class="mini-meta">密钥：${config && config.has_api_key ? h(config.api_key_masked || "已加密保存") : "未配置"}</p>
      <p class="mini-meta">模式：${h({ auto: "自动判断", single: "单题合并", split: "多题拆分" }[mode] || mode)} · 本次推理：${useReasoning === null ? "跟随配置" : useReasoning ? "启用" : "禁用"}</p>
      ${extra ? `<p class="mini-meta">附加要求：${h(extra)}</p>` : ""}
    </div>
    <p class="mini-meta m-uncertain">发送后会调用上述模型并消耗今日调用额度；取消则不会发送任何请求。</p>`;
}

function openAiPreview({ items, extra = "", mode = "auto", useReasoning = null, config }) {
  return new Promise((resolve) => {
    const root = document.createElement("div");
    root.className = "v2-preview";
    root.innerHTML = `
      <div class="v2-preview-box" role="dialog" aria-modal="true">
        <h2>确认发送 AI 整理？</h2>
        ${aiPreviewHtml(items, { extra, mode, useReasoning, config })}
        <div class="btn-row">
          <button type="button" class="btn btn-outline" data-no>取消，不发送</button>
          <button type="button" class="btn btn-primary" data-yes>确认发送</button>
        </div>
      </div>`;
    document.body.appendChild(root);
    state.modalOpen += 1;
    const finish = (value) => { root.remove(); state.modalOpen = Math.max(0, state.modalOpen - 1); resolve(value); };
    root.querySelector("[data-yes]").addEventListener("click", () => finish(true));
    root.querySelector("[data-no]").addEventListener("click", () => finish(false));
    root.addEventListener("click", (event) => { if (event.target === root) finish(false); });
    root.querySelector("[data-no]").focus();
  });
}

async function fetchAiConfigSafe() {
  try { return await api.getAiConfig(); } catch (err) { return null; }
}

async function analyzeSingle(id, opts = {}) {
  if (state.aiBusy.has(id)) return;
  const item = state.inbox.items.find((it) => it.id === id);
  if (item && (item.status === "imported" || item.status === "processing")) { toast("已入库或正在整理的素材不能再次发送", "warn"); return; }
  const config = await fetchAiConfigSafe();
  const ok = await openAiPreview({
    items: item ? [item] : [{ id, title: `素材 #${id}`, images: [] }],
    extra: opts.extra_instruction || "", mode: opts.mode || "auto", useReasoning: opts.use_reasoning ?? null, config,
  });
  if (!ok) return;
  state.aiBusy.add(id);
  renderInboxList();
  try {
    await api.aiAnalyzeInbox(id, { mode: opts.mode || "auto", use_reasoning: opts.use_reasoning ?? null, extra_instruction: opts.extra_instruction || "" });
    toast("AI 整理完成，请核对草稿", "success");
    await loadInbox();
    if (state.detail.id === id) await openDetail(id);
  } catch (err) {
    toast(errorMessage(err), "error");
    await loadInbox();
  } finally {
    state.aiBusy.delete(id);
    renderInboxList();
  }
}

async function batchAi() {
  if (state.batchBusy) return;
  const eligible = state.inbox.items.filter((it) => state.inbox.selection.has(it.id) && it.status !== "imported" && it.status !== "processing");
  const ids = eligible.map((it) => it.id);
  if (!ids.length) { toast("请先勾选要整理的素材（已入库 / 整理中的不可选）", "warn"); return; }
  const config = await fetchAiConfigSafe();
  const ok = await openAiPreview({ items: eligible, extra: "", mode: "auto", useReasoning: null, config });
  if (!ok) return;
  state.batchBusy = true;
  const btn = $("v2-inbox-batch-ai");
  if (btn) btn.disabled = true;
  try {
    const result = await api.aiAnalyzeInboxBatch({ ids, mode: "auto", use_reasoning: null, extra_instruction: "" });
    toast(`批量完成：成功 ${result.succeeded} / 失败 ${result.failed} / 限额跳过 ${result.skipped_limit}`, result.failed ? "warn" : "success");
    state.inbox.selection.clear();
    await loadInbox();
  } catch (err) { toast(errorMessage(err), "error"); }
  finally {
    state.batchBusy = false;
    if (btn) btn.disabled = false;
  }
}

/* ============================ 局域网扫码抽屉 ============================ */

async function loadLanStatus() {
  try {
    state.lan.status = await api.lanStatus();
    renderLanCapsule();
    if (state.lan.drawerOpen) renderLanDynamic();
  } catch (err) { /* 后端 V2 未就绪时静默 */ }
}

function renderLanCapsule() {
  const capsule = $("v2-lan-capsule");
  if (!capsule) return;
  const s = state.lan.status;
  capsule.textContent = s && s.running ? `局域网已开启 · ${s.host}:${s.port} · ${ (s.active_devices || []).length } 台设备` : "局域网未开启";
}

async function openLanDrawer() {
  state.lan.drawerOpen = true;
  try { state.lan.interfaces = (await api.lanInterfaces()).interfaces || []; } catch (err) { state.lan.interfaces = []; }
  await loadLanStatus();
  const s = state.lan.status || {};
  const defaultHost = s.host || (state.lan.interfaces.find((i) => i.recommended) || {}).ip || (state.lan.interfaces[0] || {}).ip || "";
  // 表单只构建一次，5 秒刷新只更新二维码 / 倒计时 / 设备，保留网卡与 TTL 选择
  const root = openOverlay(`
    <div class="modal-head"><h2>手机扫码传题</h2><button type="button" class="modal-close" data-v2-close aria-label="关闭">✕</button></div>
    <div class="modal-body" id="v2-lan-body">
      <div class="form-grid">
        <label class="field"><span class="field-label">绑定网卡（仅私有 IPv4）</span>
          <select id="v2-lan-host">${(state.lan.interfaces || []).map((i) => `<option value="${h(i.ip)}"${i.ip === defaultHost ? " selected" : ""}>${h(i.name)} · ${h(i.ip)}${i.recommended ? "（推荐）" : ""}</option>`).join("")}</select>
        </label>
        <label class="field"><span class="field-label">配对码有效期（秒，60~600）</span>
          <input type="number" id="v2-lan-ttl" min="60" max="600" value="180">
        </label>
      </div>
      <div class="btn-row">
        <button type="button" class="btn btn-primary" id="v2-lan-start">开启手机传题</button>
        <button type="button" class="btn btn-outline" id="v2-lan-refresh" disabled>刷新配对二维码</button>
        <button type="button" class="btn btn-danger-outline" id="v2-lan-stop" disabled>全部断开并关闭通道</button>
      </div>
      <div class="v2-qr-wrap">
        <div id="v2-qr-box" class="v2-qr-box"></div>
        <div class="v2-qr-meta">
          <p class="mini-meta" id="v2-pair-url"></p>
          <p class="mini-meta" id="v2-pair-countdown"></p>
          <p class="mini-meta m-uncertain" id="v2-pair-hint"></p>
        </div>
      </div>
      <h3 class="modal-section-title">已配对设备</h3>
      <ul class="mini-list" id="v2-lan-devices"></ul>
    </div>`, { wide: true });
  wireLanForm(root);
  renderLanDynamic();
  state.lan.timer = setInterval(() => { if (state.lan.drawerOpen) loadLanStatus(); }, 5000);
}

function wireLanForm(root) {
  const ttl = () => Number(root.querySelector("#v2-lan-ttl").value) || 180;
  root.querySelector("#v2-lan-start").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      state.lan.status = await api.lanStart({ host: root.querySelector("#v2-lan-host").value || undefined, port: 0, pair_ttl: ttl() });
      renderLanCapsule(); renderLanDynamic();
      toast("局域网通道已开启，用手机扫码即可传题", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
    finally { btn.disabled = false; }
  });
  root.querySelector("#v2-lan-refresh").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      state.lan.status = await api.lanRefreshPair({ pair_ttl: ttl() });
      renderLanDynamic();
      toast("已生成新配对码，旧码立即失效", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
    finally { renderLanDynamic(); }
  });
  root.querySelector("#v2-lan-stop").addEventListener("click", async () => {
    const ok = await confirmDialog({ title: "关闭通道并断开所有手机？", message: "会关闭临时局域网端口，所有配对码和已连接的手机都会断开。", confirmText: "关闭并断开", danger: true });
    if (!ok) return;
    try {
      state.lan.status = await api.lanStop();
      renderLanCapsule(); renderLanDynamic();
      toast("通道已关闭", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
  });
}

function renderLanDynamic() {
  const body = $("v2-lan-body");
  if (!body) return;
  const s = state.lan.status || {};
  const running = Boolean(s.running);
  const start = body.querySelector("#v2-lan-start");
  const refresh = body.querySelector("#v2-lan-refresh");
  const stop = body.querySelector("#v2-lan-stop");
  if (start) start.textContent = running ? "刷新并重启通道" : "开启手机传题";
  if (refresh) refresh.disabled = !running;
  if (stop) stop.disabled = !running;
  renderQrAndDevices();
}

function renderQrAndDevices() {
  const s = state.lan.status || {};
  const box = $("v2-qr-box");
  const urlNode = $("v2-pair-url");
  const countdown = $("v2-pair-countdown");
  const hint = $("v2-pair-hint");
  if (!box) return;
  if (s.running && s.pair_url) {
    if (typeof window.qrcode === "function") {
      try {
        const qr = window.qrcode(0, "M");
        qr.addData(s.pair_url);
        qr.make();
        box.innerHTML = qr.createSvgTag({ cellSize: 5, margin: 16, scalable: true });
      } catch (err) {
        box.innerHTML = `<p class="mini-meta due-label is-overdue">二维码生成失败：${h(err.message)}</p>`;
      }
    } else {
      box.innerHTML = '<p class="mini-meta due-label is-overdue">未加载本地二维码库 /vendor/qrcode.js</p>';
    }
    if (urlNode) urlNode.textContent = s.pair_url;
    if (countdown) countdown.textContent = `配对码剩余 ${s.pair_expires_in || 0} 秒（${h(s.pair_expires_at || "")} 过期）`;
    if (hint) hint.textContent = "用手机浏览器扫码打开并自动配对；配对码一次性有效。";
  } else if (s.running) {
    box.innerHTML = "";
    if (urlNode) urlNode.textContent = "";
    if (countdown) countdown.textContent = "";
    if (hint) hint.textContent = "当前无有效配对码（已被扫码消耗或过期），请点击「刷新配对二维码」。";
  } else {
    box.innerHTML = "";
    if (urlNode) urlNode.textContent = "";
    if (countdown) countdown.textContent = "";
    if (hint) hint.textContent = "通道未开启。选择网卡后点击「开启手机传题」。";
  }
  const devices = $("v2-lan-devices");
  if (devices) {
    const list = s.active_devices || [];
    devices.innerHTML = list.length ? list.map((d) => `
      <li class="mini-item">
        <div class="mini-main">
          <p class="mini-title">${h(d.device_name || d.device_id)}</p>
          <p class="mini-meta">配对 ${h(d.paired_at || "")} · 最近 ${h(d.last_seen_at || "")} · 提交 ${d.submission_count || 0}</p>
        </div>
        <button type="button" class="btn btn-small btn-danger-outline" data-revoke="${h(d.device_id)}">断开</button>
      </li>`).join("") : '<p class="empty-hint">暂无已配对设备。</p>';
    devices.querySelectorAll("[data-revoke]").forEach((btn) => btn.addEventListener("click", async () => {
      try {
        await api.lanRevokeDevice(btn.dataset.revoke);
        toast("已断开该设备", "success");
        await loadLanStatus();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  }
}

/* ============================ 桌面新增 / 批量传题 ============================ */

function openDesktopAdd() {
  const addState = { images: [], mode: "single" };
  const root = openOverlay(`
    <div class="modal-head"><h2>桌面新增 / 批量传题</h2><button type="button" class="modal-close" data-v2-close aria-label="关闭">✕</button></div>
    <div class="modal-body">
      <div class="seg" role="group" aria-label="录入模式">
        <button type="button" class="seg-btn is-active" data-addmode="single">单条素材（多图）</button>
        <button type="button" class="seg-btn" data-addmode="batch">批量多题（每图一题）</button>
      </div>
      <div class="btn-row">
        <button type="button" class="btn btn-outline" id="v2-add-pick">选择图片</button>
        <span class="mini-meta">支持多选；也可在本弹窗内 Ctrl+V 粘贴多张截图。</span>
      </div>
      <input type="file" id="v2-add-input" accept="image/png,image/jpeg,image/webp" multiple hidden>
      <div class="upload-list" id="v2-add-images"></div>
      <div class="form-grid">
        <label class="field"><span class="field-label">来源类型</span>
          <select id="v2-add-source"><option value="paper">纸质题</option><option value="screenshot">电子截图</option><option value="handwritten">手写题</option><option value="draft">草稿</option><option value="other">其他</option></select>
        </label>
        <label class="field"><span class="field-label">科目提示</span>
          <select id="v2-add-subject"><option value="">自动</option><option>高等数学</option><option>线性代数</option><option>概率论与数理统计</option></select>
        </label>
      </div>
      <label class="field"><span class="field-label">备注</span><textarea id="v2-add-note" rows="2" maxlength="2000"></textarea></label>
      <label class="field"><span class="field-label">题目原文（可选）</span><textarea id="v2-add-raw" rows="2" maxlength="8000"></textarea></label>
      <div class="modal-foot">
        <button type="button" class="btn btn-outline" data-v2-close>取消</button>
        <button type="button" class="btn btn-primary" id="v2-add-submit">提交到收件箱</button>
      </div>
    </div>`, { wide: true });

  const renderImages = () => {
    const host = root.querySelector("#v2-add-images");
    host.innerHTML = addState.images.map((img, index) => `
      <div class="upload-item">
        <img src="${h(img.url)}" alt="${h(img.caption || "素材图")}">
        <select data-role="${index}">${["question", "attempt", "solution", "draft", "other"].map((r) => `<option value="${r}"${r === img.role ? " selected" : ""}>${h({ question: "题干图", attempt: "我的作答/草稿", solution: "参考答案图", draft: "草稿纸", other: "其他" }[r])}</option>`).join("")}</select>
        <input type="text" data-caption="${index}" maxlength="120" value="${h(img.caption || "")}" placeholder="图注">
        <button type="button" class="btn btn-small btn-danger-outline upload-remove" data-remove="${index}">移除</button>
      </div>`).join("");
    host.querySelectorAll("[data-role]").forEach((sel) => sel.addEventListener("change", () => { addState.images[Number(sel.dataset.role)].role = sel.value; }));
    host.querySelectorAll("[data-caption]").forEach((inp) => inp.addEventListener("input", () => { addState.images[Number(inp.dataset.caption)].caption = inp.value; }));
    host.querySelectorAll("[data-remove]").forEach((btn) => btn.addEventListener("click", () => { addState.images.splice(Number(btn.dataset.remove), 1); renderImages(); }));
  };

  const uploadFiles = async (files) => {
    for (const file of Array.from(files || [])) {
      if (!/^image\/(png|jpeg|webp)$/.test(file.type)) { toast(`跳过不支持的格式：${file.name}`, "warn"); continue; }
      if (addState.images.length >= 9) { toast("单条素材最多 9 张图", "warn"); break; }
      try {
        const base64 = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
          reader.onerror = () => reject(new Error("读取失败"));
          reader.readAsDataURL(file);
        });
        const uploaded = await api.uploadImage({ filename: file.name, mime_type: file.type, data_base64: base64 });
        addState.images.push({ url: uploaded.url, caption: "", role: "question" });
      } catch (err) { toast(errorMessage(err), "error"); }
    }
    renderImages();
  };

  root.querySelector("#v2-add-pick").addEventListener("click", () => root.querySelector("#v2-add-input").click());
  root.querySelector("#v2-add-input").addEventListener("change", (event) => { uploadFiles(event.target.files); event.target.value = ""; });
  root.addEventListener("paste", (event) => {
    const items = Array.from((event.clipboardData && event.clipboardData.items) || []);
    const files = items.filter((i) => i.kind === "file" && /^image\//.test(i.type)).map((i) => i.getAsFile()).filter(Boolean);
    if (files.length) { event.preventDefault(); uploadFiles(files); }
  });
  root.querySelectorAll("[data-addmode]").forEach((btn) => btn.addEventListener("click", () => {
    addState.mode = btn.dataset.addmode;
    root.querySelectorAll("[data-addmode]").forEach((b) => b.classList.toggle("is-active", b === btn));
  }));
  root.querySelector("#v2-add-submit").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (btn.disabled) return;
    const raw = root.querySelector("#v2-add-raw").value.trim();
    if (!addState.images.length && !raw) { toast("至少 1 张图或非空原文", "warn"); return; }
    btn.disabled = true;
    const base = {
      title: "", source_type: root.querySelector("#v2-add-source").value,
      subject_hint: root.querySelector("#v2-add-subject").value,
      note: root.querySelector("#v2-add-note").value.trim(), raw_text: raw,
    };
    try {
      if (addState.mode === "batch") {
        const items = addState.images.length
          ? addState.images.map((img) => ({ ...base, images: [{ url: img.url, caption: img.caption, role: img.role }] }))
          : [{ ...base, images: [] }];
        const result = await api.batchInbox({ items });
        toast(`已批量录入 ${result.count} 条`, "success");
      } else {
        await api.createInbox({ ...base, images: addState.images.map((img) => ({ url: img.url, caption: img.caption, role: img.role })), ai_draft: null });
        toast("已录入收件箱", "success");
      }
      closeOverlay();
      await loadInbox();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      btn.disabled = false;
    }
  });
  renderImages();
}

/* ============================ 收件箱详情 / 草稿核对 / 入库 ============================ */

async function openDetail(id) {
  let data;
  try { data = await api.getInbox(id); } catch (err) { toast(errorMessage(err), "error"); return; }
  const token = ++state.detail.token;
  state.detail.id = id;
  state.detail.item = data.item;
  state.detail.questions = ((data.item.ai_draft && data.item.ai_draft.questions) || []).map((q) => ({ ...q }));
  state.detail.dirty = false;
  const locked = data.item.status === "imported" || data.item.status === "processing";
  const imported = data.item.status === "imported";
  const root = openOverlay(`
    <div class="modal-head"><h2>核对与入库 · ${h(data.item.title || data.item.source_type_label || "素材")}</h2><button type="button" class="modal-close" data-v2-close aria-label="关闭">✕</button></div>
    <div class="modal-body v2-detail-grid">
      <div class="v2-detail-left">
        <p class="modal-section-title">原图画廊</p>
        <div class="detail-images" id="v2-detail-gallery"></div>
        <label class="field"><span class="field-label">素材备注</span><textarea id="v2-detail-note" rows="2" maxlength="2000" ${locked ? "disabled" : ""}>${h(data.item.note || "")}</textarea></label>
        <label class="field"><span class="field-label">题目原文</span><textarea id="v2-detail-raw" rows="3" maxlength="8000" ${locked ? "disabled" : ""}>${h(data.item.raw_text || "")}</textarea></label>
        <div class="btn-row"><button type="button" class="btn btn-small btn-outline" id="v2-detail-save-meta" ${locked ? "disabled" : ""}>保存备注 / 原文</button></div>
        <p class="modal-section-title">AI 识别与解析（人工触发）</p>
        <div class="form-grid">
          <label class="field"><span class="field-label">模式</span>
            <select id="v2-ai-mode"><option value="auto">自动判断</option><option value="single">单题合并</option><option value="split">多题拆分</option></select>
          </label>
          <label class="field"><span class="field-label">本次推理模型</span>
            <select id="v2-ai-reasoning"><option value="">跟随配置</option><option value="true">启用</option><option value="false">禁用</option></select>
          </label>
        </div>
        <label class="field"><span class="field-label">附加指令（可选，≤1000 字）</span><textarea id="v2-ai-extra" rows="2" maxlength="1000"></textarea></label>
        <div class="btn-row">
          <button type="button" class="btn btn-primary" id="v2-detail-ai" ${locked ? "disabled" : ""}>触发 AI 识别与解析</button>
          <button type="button" class="btn btn-outline" id="v2-detail-ai-retry" hidden ${locked ? "disabled" : ""}>重试 AI</button>
        </div>
        <p class="mini-meta due-label is-overdue" id="v2-detail-ai-error" hidden></p>
        ${locked ? `<p class="mini-meta m-uncertain">${imported ? "该素材已入错题本，不能重复整理或入库。" : "正在整理中，请稍后再试。"}</p>` : ""}
      </div>
      <div class="v2-detail-right">
        <div class="panel-head">
          <p class="modal-section-title">待确认草稿（可人工编辑 / 增删拆分子题）</p>
          <button type="button" class="btn btn-small btn-outline" id="v2-add-question" ${locked ? "disabled" : ""}>+ 新增拆分子题</button>
        </div>
        <div class="math-toolbar" id="v2-math-toolbar" role="group" aria-label="公式快捷符号"></div>
        <datalist id="v2-chapter-options"></datalist>
        <div id="v2-questions"></div>
        <div class="modal-foot">
          <label class="check"><input type="checkbox" id="v2-confirm-immediate" ${locked ? "disabled" : ""}><span>今天立即加入待复习队列</span></label>
          <button type="button" class="btn btn-outline" id="v2-save-draft" ${locked ? "disabled" : ""}>保存草稿</button>
          <button type="button" class="btn btn-primary" id="v2-confirm" ${locked ? "disabled" : ""}>确认加入错题本</button>
        </div>
      </div>
    </div>`, { wide: true });
  root.dataset.token = String(token);
  renderGallery();
  renderQuestions();
  wireDetail(root, token);
  loadChapterOptions();
  buildMathToolbar(root);
  applyDetailLock(root, locked);
}

/** 已入库 / 整理中：禁用修改、保存、提交；保留查看、放大与关闭。 */
function applyDetailLock(root, locked) {
  if (!locked) return;
  root.querySelectorAll("#v2-questions input, #v2-questions select, #v2-questions textarea, #v2-questions button").forEach((node) => { node.disabled = true; });
  root.querySelectorAll("#v2-math-toolbar button").forEach((node) => { node.disabled = true; });
}

async function loadChapterOptions() {
  const list = document.getElementById("v2-chapter-options");
  if (!list) return;
  try {
    const meta = await api.meta();
    const chapters = Object.values(meta.chapters_by_subject || {}).flat();
    list.innerHTML = chapters.map((c) => `<option value="${h(c)}"></option>`).join("");
  } catch (err) { /* 考纲不可用时留空 */ }
}

function buildMathToolbar(root) {
  const toolbar = root.querySelector("#v2-math-toolbar");
  if (!toolbar) return;
  toolbar.innerHTML = MATH_SNIPPETS.map((s, i) => `<button type="button" class="math-tool" data-snippet="${i}" title="${h(s.hint || s.insert)}">${h(s.label)}</button>`).join("");
  let lastField = null;
  root.querySelector("#v2-questions").addEventListener("focusin", (event) => {
    if (event.target.matches("textarea[data-math]")) lastField = event.target;
  });
  toolbar.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-snippet]");
    if (!btn) return;
    const snippet = MATH_SNIPPETS[Number(btn.dataset.snippet)];
    const field = lastField || root.querySelector("#v2-questions textarea[data-math]");
    if (!field) return;
    const start = field.selectionStart || 0;
    const end = field.selectionEnd || 0;
    const before = field.value.slice(0, start);
    const after = field.value.slice(end);
    field.value = before + snippet.insert + after;
    const caret = start + (snippet.caret || snippet.insert.length);
    field.focus();
    field.setSelectionRange(caret, caret);
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function renderGallery() {
  const host = $("v2-detail-gallery");
  if (!host) return;
  const images = (state.detail.item && state.detail.item.images) || [];
  host.innerHTML = images.map((img, index) => `<figure><img src="${h(img.url)}" alt="${h(img.caption || "原图")}" data-zoom="${index}"><figcaption>${h(img.caption || "")} · ${h({ question: "题干图", attempt: "我的作答/草稿", solution: "参考答案图", draft: "草稿纸", other: "其他" }[img.role] || img.role || "")}</figcaption></figure>`).join("");
  host.querySelectorAll("[data-zoom]").forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));
}

function questionCard(q, index) {
  const subjects = ["高等数学", "线性代数", "概率论与数理统计"];
  const types = ["选择题", "填空题", "解答题", "证明题"];
  const presetTags = ["概念不清", "计算失误", "思路卡壳", "公式记错", "审题遗漏", "方法不熟", "时间不够"];
  const selectedTags = Array.isArray(q.error_tags) ? q.error_tags : [];
  // 预设标签与实际返回 error_tags 合并去重，保留自定义标签
  const tags = Array.from(new Set([...presetTags, ...selectedTags]));
  return `
    <div class="v2-q-card" data-q="${index}">
      <div class="panel-head">
        <p class="mini-title">子题 ${index + 1}</p>
        <button type="button" class="btn btn-small btn-danger-outline" data-qdel="${index}">删除子题</button>
      </div>
      <div class="form-grid">
        <label class="field" style="grid-column:1/-1"><span class="field-label">标题</span><input type="text" data-f="title" value="${h(q.title || "")}" maxlength="120"></label>
        <label class="field"><span class="field-label">科目</span><select data-f="subject">${subjects.map((s) => `<option${s === q.subject ? " selected" : ""}>${s}</option>`).join("")}</select></label>
        <label class="field"><span class="field-label">章节（可选考纲章节）</span><input type="text" data-f="chapter" list="v2-chapter-options" value="${h(q.chapter || "")}" maxlength="80"></label>
        <label class="field"><span class="field-label">题型</span><select data-f="question_type">${types.map((t) => `<option${t === q.question_type ? " selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span class="field-label">难度</span><select data-f="difficulty">${[1, 2, 3, 4, 5].map((n) => `<option value="${n}"${Number(q.difficulty) === n ? " selected" : ""}>${n}</option>`).join("")}</select></label>
        <label class="field" style="grid-column:1/-1"><span class="field-label">来源</span><input type="text" data-f="source" value="${h(q.source || "")}" maxlength="120"></label>
      </div>
      <label class="field"><span class="field-label">题干（LaTeX）</span><textarea data-f="stem" rows="3" data-math>${h(q.stem || "")}</textarea></label>
      <div class="math-preview" data-preview="${index}">${math(q.stem)}</div>
      <label class="field"><span class="field-label">我的错解</span><textarea data-f="wrong_attempt" rows="2" data-math>${h(q.wrong_attempt || "")}</textarea></label>
      <label class="field"><span class="field-label">错因分析</span><textarea data-f="error_analysis" rows="2" data-math>${h(q.error_analysis || "")}</textarea></label>
      <label class="field"><span class="field-label">推导过程</span><textarea data-f="derivation" rows="3" data-math>${h(q.derivation || "")}</textarea></label>
      <label class="field"><span class="field-label">最终答案</span><textarea data-f="final_answer" rows="1" data-math>${h(q.final_answer || "")}</textarea></label>
      <label class="field"><span class="field-label">解析（留空则由后端拼装）</span><textarea data-f="solution" rows="3" data-math>${h(q.solution || "")}</textarea></label>
      <label class="field"><span class="field-label">核心结论</span><textarea data-f="key_takeaway" rows="2" data-math>${h(q.key_takeaway || "")}</textarea></label>
      <label class="field"><span class="field-label">变式（每行一条）</span><textarea data-f="variants" rows="2">${h((Array.isArray(q.variants) ? q.variants : String(q.variants || "").split("\n")).join("\n"))}</textarea></label>
      <label class="field"><span class="field-label">疑点（每行一条，需人工核对）</span><textarea data-f="doubts" rows="2">${h((Array.isArray(q.doubts) ? q.doubts : String(q.doubts || "").split("\n")).join("\n"))}</textarea></label>
      <div class="tag-picker" data-tags="${index}">${tags.map((t) => `<button type="button" class="tag-toggle ${selectedTags.includes(t) ? "is-on" : ""}" data-tag="${h(t)}">${h(t)}</button>`).join("")}</div>
      <label class="field"><span class="field-label">关联原图索引（逗号分隔，留空继承全部）</span><input type="text" data-f="image_indices" value="${h((q.image_indices || []).join(","))}" placeholder="0,1"></label>
    </div>`;
}

function renderQuestions() {
  const host = $("v2-questions");
  if (!host) return;
  host.innerHTML = state.detail.questions.length
    ? state.detail.questions.map((q, index) => questionCard(q, index)).join("")
    : '<p class="empty-hint">暂无草稿。可触发 AI 整理，或点「+ 新增拆分子题」手填后直接入库。</p>';
}

function collectQuestions() {
  const host = $("v2-questions");
  if (!host) return state.detail.questions;
  const cards = Array.from(host.querySelectorAll(".v2-q-card"));
  return cards.map((card, index) => {
    const get = (f) => {
      const node = card.querySelector(`[data-f="${f}"]`);
      return node ? node.value : "";
    };
    const tags = Array.from(card.querySelectorAll(`[data-tags="${index}"] .tag-toggle.is-on`)).map((b) => b.dataset.tag);
    const indices = get("image_indices").split(/[,，\s]+/).filter(Boolean).map(Number).filter((n) => Number.isInteger(n) && n >= 0);
    return {
      title: get("title"), subject: get("subject"), chapter: get("chapter"),
      question_type: get("question_type"), source: get("source"), difficulty: Number(get("difficulty")) || 3,
      stem: get("stem"), wrong_attempt: get("wrong_attempt"), error_analysis: get("error_analysis"),
      derivation: get("derivation"), final_answer: get("final_answer"), solution: get("solution"),
      key_takeaway: get("key_takeaway"),
      variants: get("variants").split("\n").map((s) => s.trim()).filter(Boolean),
      doubts: get("doubts").split("\n").map((s) => s.trim()).filter(Boolean),
      error_tags: tags, image_indices: indices,
    };
  });
}

function wireDetail(root, token) {
  const detailId = state.detail.id;
  const alive = () => state.detail.token === token && state.detail.id === detailId;
  root.querySelector("#v2-detail-save-meta").addEventListener("click", async () => {
    try {
      const result = await api.updateInbox(detailId, {
        note: root.querySelector("#v2-detail-note").value,
        raw_text: root.querySelector("#v2-detail-raw").value,
      });
      if (!alive()) return;
      state.detail.item = result.item;
      toast("备注 / 原文已保存", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
  });
  const showAiError = (message) => {
    const node = root.querySelector("#v2-detail-ai-error");
    const retry = root.querySelector("#v2-detail-ai-retry");
    if (!node || !retry) return;
    node.hidden = !message;
    node.textContent = message;
    retry.hidden = !message;
  };
  const runAi = async () => {
    const btn = root.querySelector("#v2-detail-ai");
    const retryBtn = root.querySelector("#v2-detail-ai-retry");
    if (btn.disabled) return;
    const item = state.detail.item;
    if (item && (item.status === "imported" || item.status === "processing")) { toast("已入库或正在整理的素材不能发送", "warn"); return; }
    btn.disabled = true;
    if (retryBtn) retryBtn.disabled = true;
    const mode = root.querySelector("#v2-ai-mode").value;
    const reasoningSel = root.querySelector("#v2-ai-reasoning").value;
    const useReasoning = reasoningSel === "" ? null : reasoningSel === "true";
    const extra = root.querySelector("#v2-ai-extra").value;
    try {
      // 先保存当前编辑（含备注/原文），再按“已保存内容”预览，确保送出的与看到的一致
      const questions = collectQuestions();
      const prevMode = (item && item.ai_draft && item.ai_draft.mode) || (questions.length > 1 ? "split" : "single");
      const savePatch = {
        note: root.querySelector("#v2-detail-note").value,
        raw_text: root.querySelector("#v2-detail-raw").value,
      };
      // questions 为空不传 ai_draft，避免清空已有草稿
      if (questions.length) savePatch.ai_draft = { version: 2, mode: prevMode, summary: `共 ${questions.length} 道待确认草稿`, questions };
      const saved = await api.updateInbox(detailId, savePatch);
      if (!alive()) return;
      state.detail.item = saved.item;
      state.detail.questions = questions;
      const config = await fetchAiConfigSafe();
      const ok = await openAiPreview({ items: [saved.item], extra, mode, useReasoning, config });
      if (!ok) return;
      const result = await api.aiAnalyzeInbox(detailId, { mode, use_reasoning: useReasoning, extra_instruction: extra });
      if (!alive()) return;
      state.detail.item = result.item;
      state.detail.questions = ((result.item.ai_draft && result.item.ai_draft.questions) || []).map((q) => ({ ...q }));
      renderQuestions();
      showAiError("");
      toast("AI 草稿已生成，请人工核对", "success");
      await loadInbox();
    } catch (err) {
      if (alive()) showAiError(errorMessage(err));
      toast(errorMessage(err), "error");
      await loadInbox();
    } finally {
      if (alive()) {
        btn.disabled = false;
        if (retryBtn) retryBtn.disabled = false;
      }
    }
  };
  root.querySelector("#v2-detail-ai").addEventListener("click", runAi);
  root.querySelector("#v2-detail-ai-retry").addEventListener("click", runAi);
  if (state.detail.item.ai_error) showAiError(state.detail.item.ai_error);

  root.querySelector("#v2-add-question").addEventListener("click", () => {
    // 先收集当前编辑，避免新增子题时丢失已改内容
    state.detail.questions = collectQuestions();
    state.detail.questions.push({ title: "", subject: "高等数学", chapter: "", question_type: "解答题", difficulty: 3, stem: "", error_tags: [] });
    renderQuestions();
  });
  root.querySelector("#v2-questions").addEventListener("click", (event) => {
    const del = event.target.closest("[data-qdel]");
    if (del) {
      state.detail.questions = collectQuestions();
      state.detail.questions.splice(Number(del.dataset.qdel), 1);
      renderQuestions();
      return;
    }
    const tag = event.target.closest("[data-tag]");
    if (tag) tag.classList.toggle("is-on");
  });
  root.querySelector("#v2-questions").addEventListener("input", (event) => {
    const field = event.target.closest("[data-math]");
    if (!field) return;
    const card = field.closest(".v2-q-card");
    const preview = card.querySelector(`[data-preview="${card.dataset.q}"]`);
    if (preview && field.dataset.f === "stem") preview.innerHTML = math(field.value);
  });
  root.querySelector("#v2-save-draft").addEventListener("click", async () => {
    const questions = collectQuestions();
    const prevMode = (state.detail.item && state.detail.item.ai_draft && state.detail.item.ai_draft.mode) || (questions.length > 1 ? "split" : "single");
    const savePatch = {
      note: root.querySelector("#v2-detail-note").value,
      raw_text: root.querySelector("#v2-detail-raw").value,
    };
    if (questions.length) savePatch.ai_draft = { version: 2, mode: prevMode, summary: `共 ${questions.length} 道待确认草稿`, questions };
    try {
      const result = await api.updateInbox(detailId, savePatch);
      if (!alive()) return;
      state.detail.item = result.item;
      state.detail.questions = questions;
      toast("草稿已保存", "success");
      await loadInbox();
    } catch (err) { toast(errorMessage(err), "error"); }
  });
  root.querySelector("#v2-confirm").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (btn.disabled) return;
    const questions = collectQuestions();
    if (!questions.length) { toast("至少需要 1 道待确认题目", "warn"); return; }
    const ok = await confirmDialog({
      title: `确认将 ${questions.length} 道题加入错题本？`,
      message: "确认后这些题会加入你的错题本，之后可在错题本与专注复习中看到。已加入过的素材不能重复加入。请先核对题干与解析是否正确。",
      confirmText: "确认加入错题本",
    });
    if (!ok) return;
    btn.disabled = true;
    try {
      const result = await api.confirmInbox(detailId, {
        questions,
        review_immediately: root.querySelector("#v2-confirm-immediate").checked,
        attach_source_images: true,
      });
      toast(`已加入 ${result.mistakes.length} 道错题`, "success");
      closeOverlay();
      await loadInbox();
      if (typeof window !== "undefined" && window.__v1Refresh) window.__v1Refresh();
    } catch (err) {
      toast(errorMessage(err), "error");
    } finally {
      btn.disabled = false;
    }
  });
}

/* ============================ AI 设置与用量 ============================ */

function aiShell() {
  return `
    <section class="panel">
      <header class="panel-head"><h3>AI 中转配置</h3><span class="badge badge-quiet" id="v2-ai-secret-badge"></span></header>
      <p class="panel-desc">密钥仅由后端 Windows DPAPI 加密保存，绝不进入浏览器存储 / URL / 日志。留空提交表示保留已加密密钥。保存不会触发任何网络请求；AI 仅在你点击「AI 整理 / 批量 / 测试连接」时外发。</p>
      <form id="v2-ai-form" class="settings-form" autocomplete="off">
        <label class="check"><input type="checkbox" id="v2-ai-enabled"><span>允许人工触发 AI 中转整理</span></label>
        <div class="form-grid">
          <label class="field" style="grid-column:1/-1"><span class="field-label">中转接口地址（base_url）</span><input type="text" id="v2-ai-baseurl" placeholder=""></label>
          <label class="field" style="grid-column:1/-1"><span class="field-label">API 密钥（留空保留；输入新值则替换）</span><input type="password" id="v2-ai-key" placeholder="留空表示保留已加密密钥" autocomplete="new-password"></label>
          <label class="field"><span class="field-label">视觉模型名</span><input type="text" id="v2-ai-vision"></label>
          <label class="field"><span class="field-label">推理模型名</span><input type="text" id="v2-ai-reasoning-model"></label>
          <label class="field"><span class="field-label">超时（秒，5~300）</span><input type="number" id="v2-ai-timeout" min="5" max="300"></label>
          <label class="field"><span class="field-label">重试次数（0~3）</span><input type="number" id="v2-ai-retries" min="0" max="3"></label>
          <label class="field"><span class="field-label">每日调用上限（0 不限）</span><input type="number" id="v2-ai-limit" min="0" max="5000"></label>
        </div>
        <label class="check"><input type="checkbox" id="v2-ai-use-reasoning"><span>启用推理模型二段深化</span></label>
        <label class="field"><span class="field-label">自定义附加系统提示词</span><textarea id="v2-ai-prompt" rows="3" maxlength="4000"></textarea></label>
        <div class="btn-row">
          <button type="submit" class="btn btn-primary" id="v2-ai-save">保存设置</button>
          <button type="button" class="btn btn-outline" id="v2-ai-test">测试连接</button>
          <label class="check"><input type="checkbox" id="v2-ai-test-reasoning"><span>同时测推理模型</span></label>
          <button type="button" class="btn btn-danger-outline" id="v2-ai-clearkey">清空密钥</button>
          <button type="button" class="btn btn-outline" id="v2-ai-usage">查看近期调用与 Token 用量</button>
        </div>
        <p class="form-hint" id="v2-ai-hint"></p>
      </form>
    </section>
    <section class="panel" id="v2-ai-usage-panel" hidden>
      <header class="panel-head"><h3>用量与近期调用</h3></header>
      <div class="log-summary" id="v2-ai-usage-summary"></div>
      <div class="v2-usage-table-wrap"><table class="v2-usage-table" id="v2-ai-usage-table"></table></div>
    </section>`;
}

async function loadAi() {
  const root = $("v2-ai-root");
  if (!root) return;
  if (!root.dataset.built) {
    root.innerHTML = aiShell();
    root.dataset.built = "1";
    wireAi(root);
  }
  try {
    const data = await api.getAiConfig();
    state.ai.config = data;
    fillAiForm(data);
  } catch (err) {
    toast(errorMessage(err), "error");
  }
}

function fillAiForm(data) {
  const c = data.config || {};
  $("v2-ai-enabled").checked = Boolean(c.enabled);
  const base = $("v2-ai-baseurl");
  base.value = c.base_url || "";
  base.placeholder = "https://api.example.com/v1"; // 仅 JS 赋值，绝不写进 index.html
  $("v2-ai-key").value = "";
  $("v2-ai-vision").value = c.vision_model || "";
  $("v2-ai-reasoning-model").value = c.reasoning_model || "";
  $("v2-ai-timeout").value = c.timeout_sec ?? 60;
  $("v2-ai-retries").value = c.max_retries ?? 1;
  $("v2-ai-limit").value = c.daily_call_limit ?? 50;
  $("v2-ai-use-reasoning").checked = Boolean(c.use_reasoning_model);
  $("v2-ai-prompt").value = c.custom_prompt || "";
  const badge = $("v2-ai-secret-badge");
  const bound = data.key_bound_origin ? ` · 绑定来源 ${data.key_bound_origin}` : "";
  badge.textContent = data.has_api_key ? `Windows DPAPI 已加密保存 · ${data.api_key_masked || "已掩码"}${bound}` : "未配置密钥";
  if (data.has_api_key && data.key_matches_base_url === false) {
    $("v2-ai-hint").textContent = "已保存的密钥与当前接口地址不匹配：请重新输入该地址对应的密钥后再保存或测试。";
  }
}

function wireAi(root) {
  root.querySelector("#v2-ai-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const btn = root.querySelector("#v2-ai-save");
    if (btn.disabled) return;
    btn.disabled = true;
    const payload = {
      enabled: $("v2-ai-enabled").checked,
      base_url: $("v2-ai-baseurl").value.trim(),
      vision_model: $("v2-ai-vision").value.trim(),
      reasoning_model: $("v2-ai-reasoning-model").value.trim(),
      use_reasoning_model: $("v2-ai-use-reasoning").checked,
      timeout_sec: Number($("v2-ai-timeout").value) || 60,
      max_retries: Number($("v2-ai-retries").value) || 0,
      daily_call_limit: Number($("v2-ai-limit").value) || 0,
      custom_prompt: $("v2-ai-prompt").value,
    };
    const key = $("v2-ai-key").value;
    if (key) payload.api_key = key; // 留空不传，保留后端加密密钥
    try {
      const data = await api.updateAiConfig(payload);
      state.ai.config = data;
      fillAiForm(data);
      $("v2-ai-hint").textContent = "已保存（未触发任何网络请求）。";
      toast("AI 配置已保存", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
    finally { btn.disabled = false; }
  });
  root.querySelector("#v2-ai-test").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const payload = { test_reasoning: $("v2-ai-test-reasoning").checked };
      const key = $("v2-ai-key").value;
      if (key) payload.api_key = key;
      payload.base_url = $("v2-ai-baseurl").value.trim();
      payload.vision_model = $("v2-ai-vision").value.trim();
      payload.reasoning_model = $("v2-ai-reasoning-model").value.trim();
      const result = await api.testAiConfig(payload);
      let text = `连接成功 · ${result.model} · ${result.latency_ms} ms · ${result.reply_preview || ""}`;
      if (result.reasoning_test) {
        const rt = result.reasoning_test;
        text += ` ｜ 推理模型：${rt.ok ? "成功" : "失败"} · ${rt.model || ""} · ${rt.latency_ms ?? "-"} ms${rt.error_message ? ` · ${rt.error_message}` : ""}`;
      }
      $("v2-ai-hint").textContent = text;
      toast("连接测试成功", "success");
    } catch (err) {
      $("v2-ai-hint").textContent = `连接失败：${errorMessage(err)}`;
      toast(errorMessage(err), "error");
    } finally { btn.disabled = false; }
  });
  root.querySelector("#v2-ai-clearkey").addEventListener("click", async () => {
    const ok = await confirmDialog({ title: "清空已加密的 API 密钥？", message: "将删除后端 DPAPI 密钥文件；之后需重新输入密钥才能调用 AI。", confirmText: "清空密钥", danger: true });
    if (!ok) return;
    try {
      const data = await api.updateAiConfig({ clear_api_key: true });
      state.ai.config = data;
      fillAiForm(data);
      toast("密钥已清空", "success");
    } catch (err) { toast(errorMessage(err), "error"); }
  });
  root.querySelector("#v2-ai-usage").addEventListener("click", async () => {
    const panel = root.querySelector("#v2-ai-usage-panel");
    panel.hidden = false;
    try {
      const data = await api.getAiUsage({ days: 7 });
      state.ai.usage = data;
      const s = data.summary || {};
      const limit = Number(s.daily_call_limit) || 0;
      const limitText = limit === 0 ? "不限" : String(limit);
      root.querySelector("#v2-ai-usage-summary").innerHTML = `
        <span class="tag tag-accent">今日整理 ${s.today_analyze_calls || 0} / 上限 ${limitText}</span>
        <span class="tag tag-quiet">今日测试 ${s.today_test_calls || 0}</span>
        <span class="tag tag-accent">今日调用合计 ${s.today_calls || 0}</span>
        <span class="tag tag-jade">今日成功 ${s.today_success || 0}</span>
        <span class="tag tag-danger">今日失败 ${s.today_failed || 0}</span>
        <span class="tag tag-quiet">今日剩余 ${limit === 0 ? "不限" : (s.remaining_today ?? "-")}</span>
        <span class="tag tag-accent">今日 Token ${s.today_tokens || 0}</span>
        <span class="tag tag-quiet">累计调用 ${s.total_calls || 0} · 累计 Token ${s.total_tokens || 0}</span>`;
      const recent = data.recent || [];
      root.querySelector("#v2-ai-usage-table").innerHTML = `
        <thead><tr><th>时间</th><th>动作</th><th>模型</th><th>状态</th><th>耗时ms</th><th>Token</th><th>错误</th></tr></thead>
        <tbody>${recent.map((r) => `<tr><td>${h(r.created_at || "")}</td><td>${h(r.action || "")}</td><td>${h(r.model || "")}</td><td>${h(r.status || "")}</td><td>${r.latency_ms ?? ""}</td><td>${r.total_tokens ?? ""}</td><td>${h(r.error_code || "")}</td></tr>`).join("")}</tbody>`;
    } catch (err) { toast(errorMessage(err), "error"); }
  });
}

/* ============================ 视图接入 / 自动刷新 ============================ */

function onV1Event(type, detail) {
  if (type === "view") {
    const name = detail && detail.name;
    state.view = name;
    if (name === "inbox") loadInbox();
    else if (name === "ai-settings") loadAi();
  } else if (type === "badges") {
    if (state.view === "inbox") return;
    api.listInbox({ page: 1, page_size: 1 }).then((data) => {
      state.inbox.counts = data.counts || null;
      updateInboxBadge();
    }).catch(() => {});
  }
}
if (typeof window !== "undefined") {
  window.__v2Hooks = window.__v2Hooks || [];
  window.__v2Hooks.push(onV1Event);
}

state.refreshTimer = setInterval(() => {
  if (state.view !== "inbox") return;
  if (state.modalOpen > 0) return; // 编辑 / 弹窗期间不覆盖
  loadInbox();
}, 15000);

// 初始角标
api.listInbox({ page: 1, page_size: 1 }).then((data) => {
  state.inbox.counts = data.counts || null;
  updateInboxBadge();
}).catch(() => {});
