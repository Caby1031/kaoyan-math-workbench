/**
 * 前端主逻辑：状态管理、五大视图交互、番茄钟计时器、粘贴传图与键盘快捷键。
 * 所有用户文本经 escapeHtml / renderMathHtml 转义后才进入 innerHTML。
 */

import { api, guarded, withBusy, errorMessage } from "./api.js";
import { renderMathHtml, escapeHtml, MATH_SNIPPETS } from "./math-render.js";

const $ = (id) => document.getElementById(id);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

// V2 扩展通过 window 钩子订阅 V1 事件（不依赖 DOM Event，兼容无浏览器复验 harness）
if (typeof window !== "undefined") window.__v2Hooks = window.__v2Hooks || [];
function emitV2(type, detail) {
  const hooks = (typeof window !== "undefined" && window.__v2Hooks) || [];
  hooks.forEach((fn) => { try { fn(type, detail); } catch (err) { /* V2 未就绪时忽略 */ } });
}

const state = {
  meta: null,
  settings: {},
  view: "overview",
  trendRange: 7,
  dashboard: null,
  mistakes: {
    filters: { subject: "", chapter: "", q: "", sort: "updated_desc", mastery_status: "", due: "", question_type: "", difficulty: "", error_tag: "", starred: "" },
    page: 1,
    pageSize: 10,
    total: 0,
    items: [],
  },
  review: { subject: "", queue: [], index: 0, revealed: false, session: { done: 0, again: 0, hard: 0, good: 0, easy: 0, minutes: 0 } },
  clock: { seconds: 0, running: false, handle: null },
  daily: { date: todayISO(), plans: [], logs: [], logFilters: { subject: "", activity_type: "" } },
  timer: { mode: "pomodoro", total: 25 * 60, remaining: 25 * 60, elapsed: 0, running: false, handle: null, planId: "" },
  syllabus: { showAll: false, items: [], summary: null },
  editor: null,
  modal: null,
  confirmResolve: null,
  lastFocus: null,
};

/* ============================ 通用工具 ============================ */

function todayISO() {
  const now = new Date();
  const offset = now.getTimezoneOffset();
  return new Date(now.getTime() - offset * 60000).toISOString().slice(0, 10);
}

function shiftDate(iso, days) {
  const base = new Date(`${iso}T00:00:00`);
  base.setDate(base.getDate() + days);
  const offset = base.getTimezoneOffset();
  return new Date(base.getTime() - offset * 60000).toISOString().slice(0, 10);
}

function weekdayLabel(iso) {
  const names = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
  const day = new Date(`${iso}T00:00:00`);
  return Number.isNaN(day.getTime()) ? "" : names[day.getDay()];
}

function debounce(fn, wait) {
  let handle = null;
  return (...args) => {
    if (handle) clearTimeout(handle);
    handle = setTimeout(() => fn(...args), wait);
  };
}

function clampText(text, max) {
  const value = String(text || "");
  return value.length > max ? `${value.slice(0, max)}…` : value;
}

function minutesText(minutes) {
  const total = Number(minutes) || 0;
  if (total < 60) return `${total} 分钟`;
  const hours = Math.floor(total / 60);
  const rest = total % 60;
  return rest ? `${hours} 小时 ${rest} 分` : `${hours} 小时`;
}

function mmss(seconds) {
  const safe = Math.max(0, Math.floor(seconds));
  const m = String(Math.floor(safe / 60)).padStart(2, "0");
  const s = String(safe % 60).padStart(2, "0");
  return `${m}:${s}`;
}

const MASTERY_LABELS = { unmastered: "未掌握", reviewing: "巩固中", mastered: "已掌握" };

function statusLabel(status) {
  return MASTERY_LABELS[status] || status;
}

function statusTag(status) {
  const cls = { unmastered: "tag-danger", reviewing: "tag-warn", mastered: "tag-jade" };
  return `<span class="tag ${cls[status] || "tag-quiet"}">${escapeHtml(statusLabel(status))}</span>`;
}

function difficultyStars(level) {
  const n = Math.max(1, Math.min(5, Number(level) || 3));
  return `<span class="difficulty" title="难度 ${n}/5">${"★".repeat(n)}${"☆".repeat(5 - n)}</span>`;
}

function dueInfo(nextDate) {
  const today = todayISO();
  if (!nextDate) return { cls: "is-future", text: "未安排复习" };
  if (nextDate < today) {
    const days = Math.round((new Date(`${today}T00:00:00`) - new Date(`${nextDate}T00:00:00`)) / 86400000);
    return { cls: "is-overdue", text: `逾期 ${days} 天（${nextDate}）` };
  }
  if (nextDate === today) return { cls: "is-today", text: "今日到期" };
  const days = Math.round((new Date(`${nextDate}T00:00:00`) - new Date(`${today}T00:00:00`)) / 86400000);
  return { cls: "is-future", text: `${days} 天后复习（${nextDate}）` };
}

function toast(message, kind = "info") {
  const stack = $("toast-stack");
  if (!stack) return;
  const icons = { success: "✓", error: "✕", warn: "!", info: "i" };
  const node = document.createElement("div");
  node.className = `toast is-${kind}`;
  node.setAttribute("role", kind === "error" ? "alert" : "status");
  node.innerHTML = `<span class="toast-icon" aria-hidden="true">${icons[kind] || "i"}</span><span>${escapeHtml(message)}</span>`;
  stack.appendChild(node);
  setTimeout(() => {
    node.style.opacity = "0";
    setTimeout(() => node.remove(), 220);
  }, kind === "error" ? 6000 : 3200);
}

function confirmDialog({ title, message, confirmText = "确认", cancelText = "取消", danger = false }) {
  return new Promise((resolve) => {
    const root = $("confirm-root");
    state.confirmResolve = resolve;
    root.innerHTML = `
      <div class="confirm-box" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <h2 id="confirm-title">${escapeHtml(title)}</h2>
        <p>${escapeHtml(message)}</p>
        <div class="btn-row">
          <button type="button" class="btn btn-outline" data-confirm="no">${escapeHtml(cancelText)}</button>
          <button type="button" class="btn ${danger ? "btn-danger" : "btn-primary"}" data-confirm="yes">${escapeHtml(confirmText)}</button>
        </div>
      </div>`;
    root.hidden = false;
    const yes = root.querySelector('[data-confirm="yes"]');
    const no = root.querySelector('[data-confirm="no"]');
    const finish = (value) => {
      root.hidden = true;
      root.innerHTML = "";
      root.onclick = null;
      state.confirmResolve = null;
      resolve(value);
    };
    yes.addEventListener("click", () => finish(true));
    no.addEventListener("click", () => finish(false));
    root.onclick = (event) => { if (event.target === root) finish(false); };
    yes.focus();
  });
}

function openModal(html, { wide = false, onMount } = {}) {
  closeModal();
  const root = $("modal-root");
  state.lastFocus = document.activeElement;
  root.innerHTML = `<div class="modal ${wide ? "modal-wide" : ""}" role="dialog" aria-modal="true">${html}</div>`;
  root.hidden = false;
  document.body.style.overflow = "hidden";
  const modal = root.firstElementChild;
  state.modal = { root, modal, onClose: null };
  root.onclick = (event) => { if (event.target === root) closeModal(); };
  $$("[data-close-modal]", modal).forEach((btn) => btn.addEventListener("click", () => closeModal()));
  if (onMount) onMount(modal);
  const focusTarget = modal.querySelector("input, textarea, select, button");
  if (focusTarget) focusTarget.focus();
  return modal;
}

function closeModal() {
  const root = $("modal-root");
  if (!root || root.hidden) return;
  if (state.modal && state.modal.onClose) state.modal.onClose();
  root.hidden = true;
  root.innerHTML = "";
  root.onclick = null;
  state.modal = null;
  state.editor = null;
  document.body.style.overflow = "";
  if (state.lastFocus && document.contains(state.lastFocus)) state.lastFocus.focus();
}

function openLightbox(url, caption) {
  const box = document.createElement("div");
  box.className = "image-lightbox";
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-label", caption || "查看图片");
  box.innerHTML = `<img src="${escapeHtml(url)}" alt="${escapeHtml(caption || "错题附图")}">`;
  const close = () => box.remove();
  box.addEventListener("click", close);
  document.addEventListener("keydown", function onKey(event) {
    if (event.key === "Escape") { close(); document.removeEventListener("keydown", onKey); }
  });
  document.body.appendChild(box);
}

function mathHtml(text) {
  return renderMathHtml(text == null ? "" : String(text));
}

function plainHtml(text) {
  return escapeHtml(text == null ? "" : String(text)).replace(/\r\n|\r|\n/g, "<br>");
}

function optionList(values, selected, placeholder) {
  const head = placeholder ? `<option value="">${escapeHtml(placeholder)}</option>` : "";
  return head + values.map((value) => `<option value="${escapeHtml(value)}"${value === selected ? " selected" : ""}>${escapeHtml(value)}</option>`).join("");
}

/* ============================ 启动与导航 ============================ */

async function boot() {
  wireGlobalEvents();
  try {
    const meta = await api.meta();
    state.meta = meta;
    state.settings = meta.settings || {};
    applyTheme(state.settings.theme || "light");
    populateStaticOptions();
    $("daily-date").value = state.daily.date;
    await switchView("overview");
  } catch (err) {
    toast(`初始化失败：${errorMessage(err)}`, "error");
  }
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme === "dark" ? "dark" : "light";
  state.settings.theme = theme === "dark" ? "dark" : "light";
  $$("[data-theme-choice]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.themeChoice === state.settings.theme);
  });
  const toggle = $("theme-toggle");
  if (toggle) toggle.textContent = state.settings.theme === "dark" ? "☀" : "◐";
}

function populateStaticOptions() {
  const meta = state.meta;
  const planSubjects = meta.plan_subjects || ["高等数学", "线性代数", "概率论与数理统计", "综合"];
  const activities = meta.activity_types || [];
  $("plan-subject").innerHTML = optionList(planSubjects, "综合");
  $("plan-category").innerHTML = optionList(activities, "刷题");
  $("log-subject").innerHTML = optionList(planSubjects, "高等数学");
  $("log-activity").innerHTML = optionList(activities, "刷题");
  $("log-filter-subject").innerHTML = optionList(planSubjects, "", "全部科目");
  $("log-filter-activity").innerHTML = optionList(activities, "", "全部类型");
  $("filter-tag").innerHTML = optionList(meta.error_tags || [], "", "全部错因");
  $("plan-template").innerHTML = '<option value="">套用日计划模板…</option>'
    + (meta.plan_templates || []).map((tpl) => `<option value="${escapeHtml(tpl.id)}">${escapeHtml(tpl.name)}</option>`).join("");
  const chapters = Object.values(meta.chapters_by_subject || {}).flat();
  $("chapter-options").innerHTML = chapters.map((name) => `<option value="${escapeHtml(name)}"></option>`).join("");
  buildEfficiencyPicker(4);
  syncExamTypeUI();
}

function syncExamTypeUI() {
  const examType = state.settings.exam_type || "math1";
  const labels = state.meta ? state.meta.exam_type_labels : { math1: "数学一", math2: "数学二", math3: "数学三" };
  $("exam-type-badge").textContent = labels[examType] || examType;
  const probTab = $$('.subject-tab[data-subject="概率论与数理统计"]')[0];
  const isMath2 = examType === "math2";
  if (probTab) probTab.hidden = isMath2;
  $("math2-note").hidden = !isMath2;
  if (isMath2 && state.mistakes.filters.subject === "概率论与数理统计") {
    state.mistakes.filters.subject = "";
    syncSubjectTabs();
  }
  const reviewProb = $$('#review-subject option[value="概率论与数理统计"]')[0];
  if (reviewProb) reviewProb.hidden = isMath2;
  $("set-exam-type").value = examType;
  $("set-exam-date").value = state.settings.exam_date || "";
  $("set-target-minutes").value = state.settings.daily_target_minutes || 180;
  $("set-review-limit").value = state.settings.daily_review_limit || 15;
}

const VIEW_TITLES = {
  overview: "今日总览",
  mistakes: "错题本",
  review: "专注复习",
  daily: "日常学习",
  progress: "考纲进度与设置",
  inbox: "错题收件箱",
  "ai-settings": "AI 中转设置与用量",
};

async function switchView(name) {
  if (!VIEW_TITLES[name]) return;
  if (state.view === "review" && name !== "review") pauseClock();
  state.view = name;
  $$(".view").forEach((section) => section.classList.toggle("is-active", section.id === `view-${name}`));
  $$(".nav-item").forEach((btn) => {
    const active = btn.dataset.view === name;
    btn.classList.toggle("is-active", active);
    if (active) btn.setAttribute("aria-current", "page"); else btn.removeAttribute("aria-current");
  });
  $$(".tab-item").forEach((btn) => btn.classList.toggle("is-active", btn.dataset.view === name));
  $("view-title").textContent = VIEW_TITLES[name];
  window.scrollTo({ top: 0, behavior: "auto" });
  emitV2("view", { name });
  try {
    if (name === "overview") await loadOverview();
    else if (name === "mistakes") await loadMistakes();
    else if (name === "review") await loadReviewQueue();
    else if (name === "daily") await loadDaily();
    else if (name === "progress") await loadProgress();
  } catch (err) {
    toast(errorMessage(err), "error");
  }
}

function wireGlobalEvents() {
  $$(".nav-item, .tab-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  $("quick-add-mistake").addEventListener("click", () => openMistakeEditor(null));
  $("quick-start-review").addEventListener("click", () => switchView("review"));
  $("quick-timer").addEventListener("click", async () => {
    await switchView("daily");
    const panel = document.querySelector(".timer-panel");
    if (panel) panel.scrollIntoView({ behavior: "smooth", block: "center" });
    startTimer();
  });
  $("theme-toggle").addEventListener("click", toggleTheme);
  $$("[data-theme-choice]").forEach((btn) => btn.addEventListener("click", () => setTheme(btn.dataset.themeChoice)));

  $("demo-clear-btn").addEventListener("click", clearDemoData);
  $("progress-demo-clear").addEventListener("click", clearDemoData);
  $("kpi-review-card").addEventListener("click", () => switchView("review"));
  $("kpi-review-card").addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); switchView("review"); }
  });
  $("overview-go-review").addEventListener("click", () => switchView("review"));
  $("overview-go-daily").addEventListener("click", () => switchView("daily"));

  $$(".seg-btn[data-range]").forEach((btn) => btn.addEventListener("click", async () => {
    state.trendRange = Number(btn.dataset.range);
    $$(".seg-btn[data-range]").forEach((item) => item.classList.toggle("is-active", item === btn));
    await loadOverview();
  }));

  document.addEventListener("keydown", onGlobalKeydown);

  wireMistakeFilters();
  wireReviewControls();
  wireDailyControls();
  wireTimer();
  wireLogForm();
  wireProgressControls();
}

async function toggleTheme() {
  await setTheme(state.settings.theme === "dark" ? "light" : "dark");
}

async function setTheme(theme) {
  try {
    const result = await api.updateSettings({ theme });
    state.settings = result.settings;
    applyTheme(state.settings.theme);
  } catch (err) {
    toast(errorMessage(err), "error");
  }
}

function onGlobalKeydown(event) {
  if (event.key === "Escape") {
    const lightbox = document.querySelector(".image-lightbox");
    if (lightbox) { lightbox.remove(); return; }
    if (!$("confirm-root").hidden) {
      const no = $("confirm-root").querySelector('[data-confirm="no"]');
      if (no) no.click();
      return;
    }
    if (!$("modal-root").hidden) { closeModal(); return; }
  }
  if (state.view !== "review") return;
  if (!$("modal-root").hidden || !$("confirm-root").hidden) return;
  const tag = (event.target.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select" || event.target.isContentEditable) return;
  if (event.key === " " || event.code === "Space") {
    event.preventDefault();
    toggleReveal();
    return;
  }
  const map = { 1: "again", 2: "hard", 3: "good", 4: "easy" };
  if (map[event.key]) {
    event.preventDefault();
    submitScore(map[event.key]);
  }
}

/* ============================ 今日总览 ============================ */

async function loadOverview() {
  const data = await api.dashboard({ range: state.trendRange });
  state.dashboard = data;
  renderOverview(data);
  updateNavBadges(data);
  syncExamTypeUI();
}

function updateNavBadges(data) {
  const due = data && data.mistakes_summary ? data.mistakes_summary.due : 0;
  const total = data && data.mistakes_summary ? data.mistakes_summary.total : 0;
  const reviewBadge = $("nav-review-count");
  reviewBadge.textContent = String(due || 0);
  reviewBadge.hidden = !due;
  const mistakeBadge = $("nav-mistake-count");
  mistakeBadge.textContent = String(total || 0);
  mistakeBadge.hidden = !total;
  const countdown = data ? data.countdown_days : null;
  const countdownText = countdown === null || countdown === undefined
    ? "未设置考研日期"
    : countdown >= 0 ? `距考研 ${countdown} 天` : `考研日期已过 ${Math.abs(countdown)} 天`;
  $("countdown-badge").textContent = countdownText;
  $("sidebar-countdown-num").textContent = countdown === null || countdown === undefined ? "--" : String(Math.max(0, countdown));
  emitV2("badges", { data });
}

function renderOverview(data) {
  const summary = data.mistakes_summary || {};

  $("kpi-minutes").textContent = String(data.today_study_minutes || 0);
  $("kpi-target").textContent = String(data.daily_target_minutes || 0);
  $("kpi-percent").textContent = String(Math.min(999, data.target_percent || 0));
  $("kpi-minutes-bar").style.width = `${Math.min(100, data.target_percent || 0)}%`;
  $("kpi-problems").textContent = String(data.today_problem_count || 0);

  $("kpi-due").textContent = String(summary.due || 0);
  $("kpi-due-today").textContent = String(summary.due_today || 0);
  $("kpi-overdue").textContent = String(summary.overdue || 0);
  $("kpi-overdue-tag").hidden = !summary.overdue;
  $("kpi-total").textContent = String(summary.total || 0);
  $("kpi-mastered").textContent = String(summary.mastered || 0);

  $("kpi-plan-done").textContent = String(data.today_plan_done || 0);
  $("kpi-plan-total").textContent = String(data.today_plan_total || 0);
  $("kpi-plan-bar").style.width = `${Math.min(100, data.today_plan_percent || 0)}%`;
  $("kpi-plan-minutes").textContent = String(data.today_planned_minutes || 0);
  $("kpi-yesterday").textContent = String(data.yesterday_unfinished_count || 0);

  $("kpi-streak").textContent = String(data.streak_days || 0);
  $("kpi-reviewed").textContent = String(data.today_review_count || 0);
  const dots = $("streak-dots");
  const streak = Math.min(14, data.streak_days || 0);
  dots.innerHTML = Array.from({ length: 14 }, (_, i) => `<span class="streak-dot${i < streak ? " is-on" : ""}"></span>`).join("");

  $("demo-banner").hidden = !state.meta || !state.meta.has_demo_data;

  renderOverviewReviewList(data.review_queue_preview || [], data.review_queue_total || 0);
  renderOverviewPlanList(data.today_plans || []);
  renderTrend(data.daily_trend || []);
  renderBreakdown(data.subject_breakdown || []);
  renderWeakChapters(data.weak_chapters || []);
  renderErrorTags(data.error_tag_stats || []);
}

function renderOverviewReviewList(items, totalDue) {
  const host = $("overview-review-list");
  $("overview-review-empty").hidden = items.length > 0;
  host.innerHTML = items.slice(0, 5).map((item) => {
    const due = dueInfo(item.next_review_date);
    return `<li class="mini-item" data-mistake-id="${item.id}" tabindex="0" role="button">
      <div class="mini-main">
        <p class="mini-title">${escapeHtml(clampText(item.title, 46))}</p>
        <p class="mini-meta"><span>${escapeHtml(item.subject)}</span><span>${escapeHtml(item.chapter)}</span>
          <span class="due-label ${due.cls}">${escapeHtml(due.text)}</span></p>
      </div>
      <div class="mini-tags">${statusTag(item.mastery_status)}</div>
    </li>`;
  }).join("");
  $$("li", host).forEach((node) => {
    const open = () => {
      state.review.subject = "";
      $("review-subject").value = "";
      switchView("review").then(() => focusReviewItem(Number(node.dataset.mistakeId)));
    };
    node.addEventListener("click", open);
    node.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
  });
  if (totalDue > items.length) {
    host.insertAdjacentHTML("beforeend", `<li class="mini-meta">还有 ${totalDue - items.length} 题在队列中，点击「全部复习」继续。</li>`);
  }
}

function renderOverviewPlanList(items) {
  const host = $("overview-plan-list");
  $("overview-plan-empty").hidden = items.length > 0;
  host.innerHTML = items.slice(0, 6).map((plan) => `
    <li class="mini-item ${plan.status === "done" ? "is-done" : ""}" data-plan-id="${plan.id}">
      <input type="checkbox" class="plan-check" data-plan-check="${plan.id}" ${plan.status === "done" ? "checked" : ""}
        aria-label="标记完成：${escapeHtml(plan.title)}">
      <div class="mini-main">
        <p class="mini-title">${escapeHtml(clampText(plan.title, 44))}</p>
        <p class="mini-meta"><span class="priority-pill priority-${plan.priority}">${escapeHtml(plan.priority_label || "")}</span>
          <span>${escapeHtml(plan.subject)}</span><span>${escapeHtml(plan.category)}</span>
          <span>${plan.planned_minutes} 分钟</span></p>
      </div>
    </li>`).join("");
  $$("[data-plan-check]", host).forEach((box) => {
    box.addEventListener("click", (event) => event.stopPropagation());
    box.addEventListener("change", async () => {
      const id = Number(box.dataset.planCheck);
      const plan = items.find((item) => item.id === id);
      try {
        await api.updatePlan(id, { status: box.checked ? "done" : "todo" });
        toast(box.checked ? "已完成 1 项计划" : "已恢复为待办", "success");
        await loadOverview();
      } catch (err) {
        toast(errorMessage(err), "error");
        box.checked = plan ? plan.status === "done" : !box.checked;
      }
    });
  });
}

function renderTrend(trend) {
  const svg = $("trend-chart");
  if (!trend.length) { svg.innerHTML = ""; return; }
  const W = 720, H = 230, padL = 38, padR = 12, padT = 16, padB = 30;
  const innerW = W - padL - padR;
  const innerH = H - padT - padB;
  const maxMinutes = Math.max(60, ...trend.map((d) => d.study_minutes || 0));
  const maxReviews = Math.max(4, ...trend.map((d) => d.review_count || 0));
  const step = innerW / trend.length;
  const barW = Math.max(3, Math.min(28, step * 0.56));
  const labelEvery = Math.ceil(trend.length / 10);

  let grid = "";
  for (let i = 0; i <= 4; i += 1) {
    const y = padT + innerH - (innerH * i) / 4;
    const value = Math.round((maxMinutes * i) / 4);
    grid += `<line class="trend-grid" x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}"></line>`;
    grid += `<text class="trend-label" x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${value}</text>`;
  }

  let bars = "";
  let points = [];
  let labels = "";
  trend.forEach((day, index) => {
    const cx = padL + index * step + step / 2;
    const minutes = day.study_minutes || 0;
    const height = (minutes / maxMinutes) * innerH;
    const y = padT + innerH - height;
    const cls = minutes === 0 ? "trend-bar is-zero" : day.is_today ? "trend-bar is-today" : "trend-bar";
    bars += `<rect class="${cls}" x="${(cx - barW / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(minutes === 0 ? 2 : 1, height).toFixed(1)}" rx="2"><title>${escapeHtml(day.date)}：学习 ${minutes} 分钟，复习 ${day.review_count || 0} 题</title></rect>`;
    const ry = padT + innerH - ((day.review_count || 0) / maxReviews) * innerH;
    points.push([cx, ry]);
    if (trend.length <= 14 && minutes > 0) {
      bars += `<text class="trend-value" x="${cx.toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle">${minutes}</text>`;
    }
    if (index % labelEvery === 0 || day.is_today) {
      labels += `<text class="trend-label" x="${cx.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(day.label || day.date.slice(5))}</text>`;
    }
  });

  const linePath = points.map((point, index) => `${index === 0 ? "M" : "L"}${point[0].toFixed(1)},${point[1].toFixed(1)}`).join(" ");
  const dots = points.filter((_, index) => (trend[index].review_count || 0) > 0)
    .map((point) => `<circle class="trend-point" cx="${point[0].toFixed(1)}" cy="${point[1].toFixed(1)}" r="2.6"></circle>`).join("");

  svg.innerHTML = `${grid}<path class="trend-line" d="${linePath}"></path>${bars}${dots}${labels}`;
}

function renderBreakdown(rows) {
  const host = $("subject-breakdown");
  if (!rows.length) { host.innerHTML = '<p class="empty-hint">所选区间内还没有学习记录。</p>'; return; }
  host.innerHTML = rows.map((row) => `
    <div class="breakdown-row">
      <span class="breakdown-name">${escapeHtml(row.subject)}</span>
      <span class="progress-track"><span class="progress-fill" style="width:${Math.min(100, row.percent || 0)}%"></span></span>
      <span class="breakdown-num">${row.minutes} 分 · ${row.problems} 题 · ${row.percent || 0}%</span>
    </div>`).join("");
}

function renderWeakChapters(rows) {
  const host = $("weak-chapter-list");
  $("weak-chapter-empty").hidden = rows.length > 0;
  host.innerHTML = rows.map((row) => `
    <li class="mini-item" data-subject="${escapeHtml(row.subject)}" data-chapter="${escapeHtml(row.chapter)}" tabindex="0" role="button">
      <div class="mini-main">
        <p class="mini-title">${escapeHtml(row.chapter)}</p>
        <p class="mini-meta"><span>${escapeHtml(row.subject)}</span><span>共 ${row.total} 题</span>
          <span>平均难度 ${row.avg_difficulty}</span></p>
      </div>
      <div class="mini-tags">${row.unmastered_count ? `<span class="tag tag-danger">未掌握 ${row.unmastered_count}</span>` : '<span class="tag tag-jade">已全部掌握</span>'}</div>
    </li>`).join("");
  $$("li[data-chapter]", host).forEach((node) => {
    const go = () => jumpToMistakes({ subject: node.dataset.subject, chapter: node.dataset.chapter });
    node.addEventListener("click", go);
    node.addEventListener("keydown", (event) => { if (event.key === "Enter") go(); });
  });
}

function renderErrorTags(rows) {
  const host = $("error-tag-cloud");
  $("error-tag-empty").hidden = rows.length > 0;
  host.innerHTML = rows.map((row) => `<button type="button" class="tag-chip" data-tag="${escapeHtml(row.tag)}">${escapeHtml(row.tag)} <strong>${row.count}</strong></button>`).join("");
  $$("[data-tag]", host).forEach((btn) => btn.addEventListener("click", () => jumpToMistakes({ error_tag: btn.dataset.tag })));
}

async function jumpToMistakes(patch) {
  Object.assign(state.mistakes.filters, { subject: "", chapter: "", q: "", mastery_status: "", due: "", question_type: "", difficulty: "", error_tag: "", starred: "" }, patch);
  state.mistakes.page = 1;
  syncFilterControls();
  await switchView("mistakes");
}

/* ============================ 错题本 ============================ */

function wireMistakeFilters() {
  $("filter-toggle").addEventListener("click", () => {
    const body = $("filter-body");
    const collapsed = body.hidden;
    body.hidden = !collapsed;
    $("filter-toggle").textContent = collapsed ? "收起筛选" : "展开筛选";
    $("filter-toggle").setAttribute("aria-expanded", String(collapsed));
  });
  $("mistake-new-btn").addEventListener("click", () => openMistakeEditor(null));
  $("filter-q").addEventListener("input", debounce(() => {
    state.mistakes.filters.q = $("filter-q").value.trim();
    state.mistakes.page = 1;
    loadMistakes().catch((err) => toast(errorMessage(err), "error"));
  }, 300));
  ["filter-sort", "filter-chapter", "filter-status", "filter-due", "filter-type", "filter-difficulty", "filter-tag"].forEach((id) => {
    $(id).addEventListener("change", () => {
      const key = { "filter-sort": "sort", "filter-chapter": "chapter", "filter-status": "mastery_status", "filter-due": "due", "filter-type": "question_type", "filter-difficulty": "difficulty", "filter-tag": "error_tag" }[id];
      state.mistakes.filters[key] = $(id).value;
      state.mistakes.page = 1;
      loadMistakes().catch((err) => toast(errorMessage(err), "error"));
    });
  });
  $("filter-starred").addEventListener("change", () => {
    state.mistakes.filters.starred = $("filter-starred").checked ? "1" : "";
    state.mistakes.page = 1;
    loadMistakes().catch((err) => toast(errorMessage(err), "error"));
  });
  $$(".subject-tab").forEach((btn) => btn.addEventListener("click", () => {
    state.mistakes.filters.subject = btn.dataset.subject;
    state.mistakes.filters.chapter = "";
    state.mistakes.page = 1;
    syncSubjectTabs();
    loadMistakes().catch((err) => toast(errorMessage(err), "error"));
  }));
  $("filter-reset").addEventListener("click", () => {
    state.mistakes.filters = { subject: "", chapter: "", q: "", sort: "updated_desc", mastery_status: "", due: "", question_type: "", difficulty: "", error_tag: "", starred: "" };
    state.mistakes.page = 1;
    syncFilterControls();
    loadMistakes().catch((err) => toast(errorMessage(err), "error"));
  });
}

function syncSubjectTabs() {
  $$(".subject-tab").forEach((btn) => btn.classList.toggle("is-active", btn.dataset.subject === state.mistakes.filters.subject));
  const subject = state.mistakes.filters.subject;
  const chapters = subject && state.meta ? (state.meta.chapters_by_subject[subject] || []) : Object.values(state.meta ? state.meta.chapters_by_subject : {}).flat();
  $("filter-chapter").innerHTML = optionList(chapters, state.mistakes.filters.chapter, "全部章节");
}

function syncFilterControls() {
  const f = state.mistakes.filters;
  $("filter-q").value = f.q;
  $("filter-sort").value = f.sort;
  $("filter-status").value = f.mastery_status;
  $("filter-due").value = f.due;
  $("filter-type").value = f.question_type;
  $("filter-difficulty").value = f.difficulty;
  $("filter-tag").value = f.error_tag;
  $("filter-starred").checked = f.starred === "1";
  syncSubjectTabs();
}

async function loadMistakes() {
  syncFilterControls();
  const f = state.mistakes.filters;
  const data = await api.listMistakes({ ...f, page: state.mistakes.page, page_size: state.mistakes.pageSize });
  state.mistakes.items = data.items || [];
  state.mistakes.total = data.total || 0;
  renderMistakeList(data);
}

function renderMistakeList(data) {
  const host = $("mistake-list");
  const items = data.items || [];
  $("mistake-empty").hidden = items.length > 0;
  const counts = data.counts || {};
  const byStatus = counts.by_status || {};
  $("filter-summary").textContent = `共 ${data.total} 题 · 未掌握 ${byStatus.unmastered || 0} · 巩固中 ${byStatus.reviewing || 0} · 已掌握 ${byStatus.mastered || 0} · 逾期 ${counts.overdue || 0}`;

  host.innerHTML = items.map((item) => {
    const due = dueInfo(item.next_review_date);
    const cardCls = due.cls === "is-overdue" ? "is-overdue" : due.cls === "is-today" ? "is-due-today" : "";
    const tags = (item.error_tags || []).map((tag) => `<span class="tag tag-quiet">${escapeHtml(tag)}</span>`).join("");
    const thumbs = (item.images || []).slice(0, 4).map((img) => `<img class="mistake-thumb" src="${escapeHtml(img.url)}" alt="${escapeHtml(img.caption || "错题附图")}" loading="lazy">`).join("");
    return `<article class="mistake-card ${cardCls}" data-id="${item.id}">
      <div class="mistake-head">
        <h3 class="mistake-title">${escapeHtml(item.title)}</h3>
        <button type="button" class="star-btn ${item.is_starred ? "is-on" : ""}" data-star="${item.id}"
          aria-pressed="${item.is_starred}" aria-label="${item.is_starred ? "取消标星" : "标为重点"}">${item.is_starred ? "★" : "☆"}</button>
      </div>
      <div class="mistake-meta">
        <span class="tag tag-accent">${escapeHtml(item.subject)}</span>
        <span>${escapeHtml(item.chapter)}</span><span class="meta-sep">|</span>
        <span>${escapeHtml(item.question_type)}</span>${difficultyStars(item.difficulty)}
        ${item.source ? `<span class="meta-sep">|</span><span>来源：${escapeHtml(item.source)}</span>` : ""}
        ${statusTag(item.mastery_status)}
        <span class="tag tag-quiet">复习 ${item.review_count} 次</span>
      </div>
      ${tags ? `<div class="mistake-meta">${tags}</div>` : ""}
      <div class="mistake-stem is-clamped">${mathHtml(item.stem)}</div>
      ${thumbs ? `<div class="mistake-thumbs">${thumbs}</div>` : ""}
      <div class="mistake-foot">
        <span class="due-label ${due.cls}">${escapeHtml(due.text)}</span>
        <div class="mistake-actions">
          <button type="button" class="btn btn-small btn-primary" data-detail="${item.id}">详情 / 复习</button>
          <button type="button" class="btn btn-small btn-outline" data-edit="${item.id}">编辑</button>
          <button type="button" class="btn btn-small btn-danger-outline" data-delete="${item.id}">删除</button>
        </div>
      </div>
    </article>`;
  }).join("");

  $$("[data-star]", host).forEach((btn) => btn.addEventListener("click", async () => {
    const id = Number(btn.dataset.star);
    const item = items.find((entry) => entry.id === id);
    try {
      await api.updateMistake(id, { is_starred: !item.is_starred });
      await loadMistakes();
    } catch (err) { toast(errorMessage(err), "error"); }
  }));
  $$("[data-detail]", host).forEach((btn) => btn.addEventListener("click", () => openMistakeDetail(Number(btn.dataset.detail))));
  $$("[data-edit]", host).forEach((btn) => btn.addEventListener("click", () => openMistakeEditor(Number(btn.dataset.edit))));
  $$("[data-delete]", host).forEach((btn) => btn.addEventListener("click", () => deleteMistake(Number(btn.dataset.delete))));
  $$(".mistake-thumb", host).forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));

  renderPager(data);
}

function renderPager(data) {
  const host = $("mistake-pager");
  const pageSize = data.page_size || state.mistakes.pageSize;
  const pages = Math.max(1, Math.ceil((data.total || 0) / pageSize));
  const current = data.page || 1;
  if (pages <= 1) { host.innerHTML = data.total ? `<span class="pager-info">共 ${data.total} 题</span>` : ""; return; }
  const buttons = [];
  buttons.push(`<button type="button" class="pager-btn" data-page="${current - 1}" ${current === 1 ? "disabled" : ""}>上一页</button>`);
  const windowSize = 5;
  let start = Math.max(1, current - Math.floor(windowSize / 2));
  const end = Math.min(pages, start + windowSize - 1);
  start = Math.max(1, end - windowSize + 1);
  if (start > 1) buttons.push(`<button type="button" class="pager-btn" data-page="1">1</button>`);
  if (start > 2) buttons.push('<span class="pager-info">…</span>');
  for (let page = start; page <= end; page += 1) {
    buttons.push(`<button type="button" class="pager-btn ${page === current ? "is-active" : ""}" data-page="${page}">${page}</button>`);
  }
  if (end < pages - 1) buttons.push('<span class="pager-info">…</span>');
  if (end < pages) buttons.push(`<button type="button" class="pager-btn" data-page="${pages}">${pages}</button>`);
  buttons.push(`<button type="button" class="pager-btn" data-page="${current + 1}" ${current === pages ? "disabled" : ""}>下一页</button>`);
  buttons.push(`<span class="pager-info">共 ${data.total} 题 / ${pages} 页</span>`);
  host.innerHTML = buttons.join("");
  $$("[data-page]", host).forEach((btn) => btn.addEventListener("click", async () => {
    state.mistakes.page = Number(btn.dataset.page);
    await loadMistakes();
    $("view-mistakes").scrollIntoView({ behavior: "smooth", block: "start" });
  }));
}

async function deleteMistake(id) {
  const ok = await confirmDialog({
    title: "删除这道错题？",
    message: "删除后该题的全部复习记录也会一并移除，且无法撤销。建议先导出 JSON 备份。",
    confirmText: "确认删除",
    danger: true,
  });
  if (!ok) return;
  try {
    await api.deleteMistake(id);
    toast("错题已删除", "success");
    closeModal();
    await loadMistakes();
    await refreshBadges();
  } catch (err) { toast(errorMessage(err), "error"); }
}

async function refreshBadges() {
  try {
    const data = await api.dashboard({ range: state.trendRange });
    state.dashboard = data;
    updateNavBadges(data);
    if (state.meta) state.meta.has_demo_data = data.has_demo_data === undefined ? state.meta.has_demo_data : data.has_demo_data;
  } catch (err) { /* 徽标刷新失败不打断主流程 */ }
}

/* ---------- 错题录入 / 编辑弹窗 ---------- */

async function openMistakeEditor(id) {
  let mistake = null;
  if (id) {
    try {
      const detail = await api.getMistake(id);
      mistake = detail.mistake;
    } catch (err) { toast(errorMessage(err), "error"); return; }
  }
  const meta = state.meta;
  const subjects = meta.subjects;
  const editing = Boolean(mistake);
  const value = mistake || {
    title: "", subject: subjects[0], chapter: (meta.chapters_by_subject[subjects[0]] || [""])[0],
    question_type: "解答题", source: "", difficulty: 3, stem: "", wrong_attempt: "", solution: "",
    key_takeaway: "", error_tags: [], images: [], is_starred: false, mastery_status: "unmastered",
    next_review_date: "",
  };

  const html = `
    <div class="modal-head">
      <h2 id="editor-title">${editing ? "编辑错题" : "录入新错题"}</h2>
      <button type="button" class="modal-close" data-close-modal aria-label="关闭">✕</button>
    </div>
    <form class="modal-body" id="mistake-form" autocomplete="off">
      <div class="form-grid">
        <label class="field" for="ed-title" style="grid-column:1/-1">
          <span class="field-label">标题 / 考点摘要（必填，1~120 字）</span>
          <input type="text" id="ed-title" maxlength="120" required value="${escapeHtml(value.title)}" placeholder="例如：变限积分 0/0 型极限">
        </label>
        <label class="field" for="ed-subject">
          <span class="field-label">科目</span>
          <select id="ed-subject">${optionList(subjects, value.subject)}</select>
        </label>
        <label class="field" for="ed-chapter">
          <span class="field-label">章节知识点（可选可填）</span>
          <input type="text" id="ed-chapter" list="ed-chapter-options" maxlength="80" required value="${escapeHtml(value.chapter)}">
          <datalist id="ed-chapter-options"></datalist>
        </label>
        <label class="field" for="ed-type">
          <span class="field-label">题型</span>
          <select id="ed-type">${optionList(meta.question_types, value.question_type)}</select>
        </label>
        <label class="field" for="ed-difficulty">
          <span class="field-label">难度</span>
          <select id="ed-difficulty">${[1, 2, 3, 4, 5].map((n) => `<option value="${n}"${Number(value.difficulty) === n ? " selected" : ""}>${n} 星</option>`).join("")}</select>
        </label>
        <label class="field" for="ed-source" style="grid-column:1/-1">
          <span class="field-label">题目来源（可选）</span>
          <input type="text" id="ed-source" maxlength="120" value="${escapeHtml(value.source)}" placeholder="例如：2023数一真题 第15题 / 660题 第88题">
        </label>
      </div>

      <div class="modal-section">
        <p class="modal-section-title">数学公式快捷符号栏（点击插入到当前光标处）</p>
        <div class="math-toolbar" id="ed-toolbar" role="group" aria-label="公式快捷符号"></div>
        <div class="math-preview" id="ed-preview" aria-live="polite"><span class="math-preview-empty">公式预览：在下方任一输入框中输入 $...$ 或 $$...$$ 即可实时预览。</span></div>
      </div>

      <label class="field" for="ed-stem">
        <span class="field-label">题干（必填，支持 $...$ 行内与 $$...$$ 块级公式）</span>
        <textarea id="ed-stem" rows="4" required data-math-field placeholder="求极限 $\\lim_{x \\to 0} \\frac{\\sin x}{x}$">${escapeHtml(value.stem)}</textarea>
      </label>
      <label class="field" for="ed-wrong">
        <span class="field-label">我的错解 / 卡点分析</span>
        <textarea id="ed-wrong" rows="3" data-math-field placeholder="当时是怎么想的、卡在哪一步">${escapeHtml(value.wrong_attempt)}</textarea>
      </label>
      <label class="field" for="ed-solution">
        <span class="field-label">正确思路与详细解析</span>
        <textarea id="ed-solution" rows="5" data-math-field placeholder="完整推导过程，公式用 $...$ 包裹">${escapeHtml(value.solution)}</textarea>
      </label>
      <label class="field" for="ed-takeaway">
        <span class="field-label">核心结论 / 避坑提醒</span>
        <textarea id="ed-takeaway" rows="2" data-math-field placeholder="一句话记住这道题的关键">${escapeHtml(value.key_takeaway)}</textarea>
      </label>

      <div class="modal-section">
        <p class="modal-section-title">错因标签（点击切换，可输入新标签后回车添加）</p>
        <div class="tag-picker" id="ed-tags"></div>
        <div class="tag-add-row">
          <input type="text" id="ed-new-tag" maxlength="20" placeholder="自定义错因标签，回车添加">
          <button type="button" class="btn btn-small btn-outline" id="ed-add-tag">添加标签</button>
        </div>
      </div>

      <div class="modal-section">
        <p class="modal-section-title">图片附件（支持选择文件，或在本弹窗内直接 Ctrl+V 粘贴截图）</p>
        <div class="upload-zone" id="ed-upload-zone">
          <div class="btn-row" style="margin-top:0">
            <button type="button" class="btn btn-small btn-outline" id="ed-pick-image">选择图片</button>
            <span class="upload-hint">仅支持 PNG / JPEG / WebP，单张不超过 5 MB，最多 9 张。</span>
          </div>
          <input type="file" id="ed-image-input" accept="image/png,image/jpeg,image/webp" multiple hidden>
          <div class="upload-list" id="ed-images"></div>
        </div>
      </div>

      <div class="modal-section">
        <div class="filter-row">
          <label class="check" for="ed-starred"><input type="checkbox" id="ed-starred" ${value.is_starred ? "checked" : ""}><span>标为重点题（★）</span></label>
          ${editing ? `
          <label class="field" for="ed-status">
            <span class="field-label">掌握状态</span>
            <select id="ed-status">
              <option value="unmastered"${value.mastery_status === "unmastered" ? " selected" : ""}>未掌握</option>
              <option value="reviewing"${value.mastery_status === "reviewing" ? " selected" : ""}>巩固中</option>
              <option value="mastered"${value.mastery_status === "mastered" ? " selected" : ""}>已掌握</option>
            </select>
          </label>
          <label class="field" for="ed-next-date">
            <span class="field-label">下次复习日期（留空按状态自动推算）</span>
            <input type="date" id="ed-next-date" value="${escapeHtml(value.next_review_date || "")}">
          </label>` : `
          <label class="check" for="ed-immediate"><input type="checkbox" id="ed-immediate"><span>今天立即加入待复习队列（默认次日复习）</span></label>`}
        </div>
      </div>

      <div class="modal-foot">
        <span class="form-hint" id="ed-hint"></span>
        <button type="button" class="btn btn-outline" data-close-modal>取消</button>
        <button type="submit" class="btn btn-primary" id="ed-save">${editing ? "保存修改" : "保存错题"}</button>
      </div>
    </form>`;

  const modal = openModal(html, { wide: true });
  const editor = {
    id: editing ? mistake.id : null,
    tags: [...(value.error_tags || [])],
    images: (value.images || []).map((img) => ({ ...img })),
    lastField: $("ed-stem"),
  };
  state.editor = editor;

  const chapterList = () => {
    const subject = $("ed-subject").value;
    const chapters = (meta.chapters_by_subject || {})[subject] || [];
    $("ed-chapter-options").innerHTML = chapters.map((name) => `<option value="${escapeHtml(name)}"></option>`).join("");
  };
  chapterList();
  $("ed-subject").addEventListener("change", chapterList);

  const toolbar = $("ed-toolbar");
  toolbar.innerHTML = MATH_SNIPPETS.map((snippet, index) => `<button type="button" class="math-tool" data-snippet="${index}" title="${escapeHtml(snippet.hint || snippet.insert)}">${escapeHtml(snippet.label)}</button>`).join("");
  $$("[data-snippet]", toolbar).forEach((btn) => btn.addEventListener("click", () => {
    const snippet = MATH_SNIPPETS[Number(btn.dataset.snippet)];
    insertSnippet(snippet);
  }));

  $$("[data-math-field]", modal).forEach((field) => {
    field.addEventListener("focus", () => { editor.lastField = field; updatePreview(field.value); });
    field.addEventListener("input", () => { editor.lastField = field; updatePreview(field.value); });
    field.addEventListener("keyup", () => { editor.lastField = field; });
    field.addEventListener("click", () => { editor.lastField = field; });
  });

  renderTagPicker();
  $("ed-add-tag").addEventListener("click", addCustomTag);
  $("ed-new-tag").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); addCustomTag(); }
  });

  renderImages();
  $("ed-pick-image").addEventListener("click", () => $("ed-image-input").click());
  $("ed-image-input").addEventListener("change", async (event) => {
    const files = Array.from(event.target.files || []);
    event.target.value = "";
    for (const file of files) await uploadFile(file);
  });
  const zone = $("ed-upload-zone");
  ["dragenter", "dragover"].forEach((name) => zone.addEventListener(name, (event) => { event.preventDefault(); zone.classList.add("is-dragover"); }));
  ["dragleave", "drop"].forEach((name) => zone.addEventListener(name, (event) => { event.preventDefault(); zone.classList.remove("is-dragover"); }));
  zone.addEventListener("drop", async (event) => {
    const files = Array.from((event.dataTransfer && event.dataTransfer.files) || []);
    for (const file of files) await uploadFile(file);
  });
  modal.addEventListener("paste", async (event) => {
    const items = Array.from((event.clipboardData && event.clipboardData.items) || []);
    const imageItem = items.find((item) => item.kind === "file" && /^image\//.test(item.type));
    if (!imageItem) return;
    const file = imageItem.getAsFile();
    if (file) { event.preventDefault(); await uploadFile(file); }
  });

  $("mistake-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await saveMistake();
  });

  function updatePreview(text) {
    const host = $("ed-preview");
    if (!String(text || "").trim()) {
      host.innerHTML = '<span class="math-preview-empty">公式预览：输入 $...$ 或 $$...$$ 后在此实时显示排版效果。</span>';
      return;
    }
    host.innerHTML = mathHtml(text);
  }

  function insertSnippet(snippet) {
    const field = editor.lastField || $("ed-stem");
    const start = field.selectionStart || 0;
    const end = field.selectionEnd || 0;
    const before = field.value.slice(0, start);
    const after = field.value.slice(end);
    const needsDollar = !isInsideMath(before);
    const insert = needsDollar ? `$${snippet.insert}$` : snippet.insert;
    field.value = before + insert + after;
    const caretBase = start + (needsDollar ? 1 : 0) + (snippet.caret || insert.length);
    field.focus();
    field.setSelectionRange(caretBase, caretBase);
    editor.lastField = field;
    updatePreview(field.value);
  }

  function isInsideMath(before) {
    // $$ 作为块级定界符单独切换状态，避免在块级公式内再插一层 $...$
    let block = false;
    let inline = false;
    for (let i = 0; i < before.length; i += 1) {
      const ch = before[i];
      if (ch === "\\" && before[i + 1] === "$") { i += 1; continue; }
      if (ch !== "$") continue;
      if (before[i + 1] === "$") { block = !block; i += 1; }
      else inline = !inline;
    }
    return block || inline;
  }

  function renderTagPicker() {
    const preset = meta.error_tags || [];
    const all = [...new Set([...preset, ...editor.tags])];
    $("ed-tags").innerHTML = all.map((tag) => `<button type="button" class="tag-toggle ${editor.tags.includes(tag) ? "is-on" : ""}" data-tag-toggle="${escapeHtml(tag)}" aria-pressed="${editor.tags.includes(tag)}">${escapeHtml(tag)}</button>`).join("");
    $$("[data-tag-toggle]").forEach((btn) => btn.addEventListener("click", () => {
      const tag = btn.dataset.tagToggle;
      if (editor.tags.includes(tag)) editor.tags = editor.tags.filter((item) => item !== tag);
      else editor.tags.push(tag);
      renderTagPicker();
    }));
  }

  function addCustomTag() {
    const input = $("ed-new-tag");
    const tag = input.value.trim();
    if (!tag) return;
    if (tag.length > 20) { toast("单个错因标签最多 20 字", "warn"); return; }
    if (!editor.tags.includes(tag)) editor.tags.push(tag);
    input.value = "";
    renderTagPicker();
  }

  function renderImages() {
    const host = $("ed-images");
    host.innerHTML = editor.images.map((img, index) => `
      <div class="upload-item">
        <img src="${escapeHtml(img.url)}" alt="${escapeHtml(img.caption || "错题附图")}">
        <input type="text" data-caption="${index}" maxlength="120" value="${escapeHtml(img.caption || "")}" placeholder="图注（可选）" aria-label="图注">
        <button type="button" class="btn btn-small btn-danger-outline upload-remove" data-remove-image="${index}">移除</button>
      </div>`).join("");
    $$("[data-caption]", host).forEach((input) => input.addEventListener("input", () => {
      editor.images[Number(input.dataset.caption)].caption = input.value;
    }));
    $$("[data-remove-image]", host).forEach((btn) => btn.addEventListener("click", () => {
      editor.images.splice(Number(btn.dataset.removeImage), 1);
      renderImages();
    }));
    $$("img", host).forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));
  }

  async function uploadFile(file) {
    if (!file) return;
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
      toast("仅支持 PNG / JPEG / WebP 图片", "warn");
      return;
    }
    if (file.size > 5 * 1024 * 1024) { toast("图片超过 5 MB，请压缩后再上传", "warn"); return; }
    if (editor.images.length >= 9) { toast("单题最多上传 9 张图片", "warn"); return; }
    $("ed-hint").textContent = "正在上传图片…";
    try {
      const base64 = await fileToBase64(file);
      const result = await api.uploadImage({ filename: file.name || "paste.png", mime_type: file.type, data_base64: base64 });
      editor.images.push({ url: result.url, caption: "" });
      renderImages();
      $("ed-hint").textContent = "";
      toast("图片已上传", "success");
    } catch (err) {
      $("ed-hint").textContent = "";
      toast(errorMessage(err), "error");
    }
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const text = String(reader.result || "");
        resolve(text.includes(",") ? text.split(",")[1] : text);
      };
      reader.onerror = () => reject(new Error("图片读取失败"));
      reader.readAsDataURL(file);
    });
  }

  async function saveMistake() {
    const payload = {
      title: $("ed-title").value.trim(),
      subject: $("ed-subject").value,
      chapter: $("ed-chapter").value.trim(),
      question_type: $("ed-type").value,
      source: $("ed-source").value.trim(),
      difficulty: Number($("ed-difficulty").value),
      stem: $("ed-stem").value.trim(),
      wrong_attempt: $("ed-wrong").value.trim(),
      solution: $("ed-solution").value.trim(),
      key_takeaway: $("ed-takeaway").value.trim(),
      error_tags: editor.tags,
      images: editor.images,
      is_starred: $("ed-starred").checked,
    };
    if (editing) {
      payload.mastery_status = $("ed-status").value;
      const nextDate = $("ed-next-date").value;
      if (nextDate) payload.next_review_date = nextDate;
    } else {
      payload.review_immediately = $("ed-immediate").checked;
    }
    if (!payload.title || !payload.chapter || !payload.stem) {
      toast("标题、章节与题干为必填项", "warn");
      return;
    }
    const saveBtn = $("ed-save");
    await withBusy([saveBtn], () => guarded(`mistake-save-${editor.id || "new"}`, async () => {
      try {
        $("ed-hint").textContent = "正在保存…";
        if (editing) {
          await api.updateMistake(editor.id, payload);
          toast("错题已更新", "success");
        } else {
          await api.createMistake(payload);
          toast("错题已录入", "success");
        }
        closeModal();
        if (state.view === "mistakes") await loadMistakes();
        else await switchView("mistakes");
        await refreshBadges();
      } catch (err) {
        $("ed-hint").textContent = "";
        toast(errorMessage(err), "error");
      }
    }));
  }

  updatePreview($("ed-stem").value);
}

/* ---------- 错题详情弹窗 ---------- */

async function openMistakeDetail(id, { masked = false } = {}) {
  let detail;
  try {
    detail = await api.getMistake(id);
  } catch (err) { toast(errorMessage(err), "error"); return; }
  const item = detail.mistake;
  const due = dueInfo(item.next_review_date);
  const preview = detail.review_preview || {};
  let maskedMode = masked;

  const html = `
    <div class="modal-head">
      <h2>${escapeHtml(item.title)}</h2>
      <button type="button" class="modal-close" data-close-modal aria-label="关闭">✕</button>
    </div>
    <div class="modal-body">
      <div class="mistake-meta">
        <span class="tag tag-accent">${escapeHtml(item.subject)}</span>
        <span>${escapeHtml(item.chapter)}</span><span class="meta-sep">|</span>
        <span>${escapeHtml(item.question_type)}</span>${difficultyStars(item.difficulty)}
        ${item.source ? `<span class="meta-sep">|</span><span>${escapeHtml(item.source)}</span>` : ""}
        ${statusTag(item.mastery_status)}
        <span class="tag tag-quiet">复习 ${item.review_count} 次 · 阶梯 ${item.review_stage}/6</span>
        <span class="due-label ${due.cls}">${escapeHtml(due.text)}</span>
      </div>
      ${(item.error_tags || []).length ? `<div class="mistake-meta">${item.error_tags.map((tag) => `<span class="tag tag-quiet">${escapeHtml(tag)}</span>`).join("")}</div>` : ""}

      <div class="detail-section">
        <p class="detail-label">题干</p>
        <div class="detail-body math-body">${mathHtml(item.stem)}</div>
      </div>
      ${(item.images || []).length ? `<div class="detail-images">${item.images.map((img) => `<figure><img src="${escapeHtml(img.url)}" alt="${escapeHtml(img.caption || "错题附图")}"><figcaption>${escapeHtml(img.caption || "")}</figcaption></figure>`).join("")}</div>` : ""}

      <div class="detail-section">
        <div class="panel-head" style="margin-bottom:0">
          <p class="detail-label">答案与复盘</p>
          <label class="check" for="detail-mask"><input type="checkbox" id="detail-mask" ${maskedMode ? "checked" : ""}><span>遮盖答案自测模式</span></label>
        </div>
        <div id="detail-answer-host"></div>
      </div>

      <div class="detail-section">
        <p class="detail-label">历史复习记录（${(detail.reviews || []).length} 次）</p>
        <div class="review-timeline" id="detail-timeline"></div>
      </div>

      <div class="detail-section">
        <p class="detail-label">本次复习打分</p>
        <div class="score-grid" id="detail-scores"></div>
      </div>
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-outline" id="detail-edit">编辑本题</button>
      <button type="button" class="btn btn-danger-outline" id="detail-delete">删除本题</button>
      <button type="button" class="btn btn-primary" data-close-modal>关闭</button>
    </div>`;

  const modal = openModal(html, { wide: true });

  function renderAnswer() {
    const host = $("detail-answer-host");
    if (maskedMode) {
      host.innerHTML = `<div class="masked-block" id="detail-reveal" role="button" tabindex="0">答案已遮盖，先自己独立做一遍。点击此处展开解析与核心结论。</div>`;
      const reveal = $("detail-reveal");
      const doReveal = () => { maskedMode = false; $("detail-mask").checked = false; renderAnswer(); };
      reveal.addEventListener("click", doReveal);
      reveal.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); doReveal(); } });
      return;
    }
    host.innerHTML = `
      ${item.wrong_attempt ? `<div class="detail-section"><p class="detail-label">我的错解 / 卡点</p><div class="detail-body math-body">${mathHtml(item.wrong_attempt)}</div></div>` : ""}
      ${item.solution ? `<div class="detail-section"><p class="detail-label">正确思路与解析</p><div class="detail-body math-body">${mathHtml(item.solution)}</div></div>` : '<p class="empty-hint">还没有填写解析。</p>'}
      ${item.key_takeaway ? `<div class="takeaway-card">${mathHtml(item.key_takeaway)}</div>` : ""}`;
    $$("#detail-answer-host img").forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));
  }

  function renderTimeline() {
    const host = $("detail-timeline");
    const reviews = detail.reviews || [];
    if (!reviews.length) { host.innerHTML = '<p class="empty-hint">还没有复习记录，完成一次打分后这里会形成时间线。</p>'; return; }
    host.innerHTML = reviews.map((review) => `
      <div class="timeline-item">
        <span class="timeline-time">${escapeHtml(review.reviewed_at)}</span>
        <span class="tag ${review.result === "again" ? "tag-danger" : review.result === "hard" ? "tag-warn" : review.result === "easy" ? "tag-jade" : "tag-accent"}">${escapeHtml(review.result_label || review.result)}</span>
        <span>阶梯 ${review.prev_stage} → ${review.new_stage}</span>
        <span>${escapeHtml(statusLabel(review.prev_status))} → ${escapeHtml(statusLabel(review.new_status))}</span>
        ${review.spent_minutes ? `<span>${review.spent_minutes} 分钟</span>` : ""}
        ${review.note ? `<span>${escapeHtml(review.note)}</span>` : ""}
      </div>`).join("");
  }

  function renderScores() {
    const host = $("detail-scores");
    const defs = [
      { key: "again", name: "仍不会", cls: "score-again" },
      { key: "hard", name: "模糊", cls: "score-hard" },
      { key: "good", name: "独立做出", cls: "score-good" },
      { key: "easy", name: "秒杀", cls: "score-easy" },
    ];
    host.innerHTML = defs.map((def, index) => {
      const info = preview[def.key] || {};
      return `<button type="button" class="score-btn ${def.cls}" data-score="${def.key}">
        <span class="score-key">${index + 1}</span>
        <span class="score-name">${escapeHtml(def.name)}</span>
        <span class="score-interval">${info.interval_days ? `${info.interval_days} 天后` : ""}</span>
      </button>`;
    }).join("");
    $$("[data-score]", host).forEach((btn) => btn.addEventListener("click", async () => {
      await withBusy($$("[data-score]", host), () => guarded(`detail-review-${id}`, async () => {
        try {
          const result = await api.submitReview(id, { result: btn.dataset.score, spent_minutes: 0, note: "", log_study: false });
          toast(`已记录：${result.review.result_label}，下次复习 ${result.mistake.next_review_date}`, "success");
          await openMistakeDetail(id, { masked: false });
          if (state.view === "mistakes") await loadMistakes();
          await refreshBadges();
        } catch (err) { toast(errorMessage(err), "error"); }
      }));
    }));
  }

  $("detail-mask").addEventListener("change", (event) => { maskedMode = event.target.checked; renderAnswer(); });
  $("detail-edit").addEventListener("click", () => openMistakeEditor(id));
  $("detail-delete").addEventListener("click", () => deleteMistake(id));
  $$(".detail-images img", modal).forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));

  renderAnswer();
  renderTimeline();
  renderScores();
}

/* ============================ 专注复习 ============================ */

function wireReviewControls() {
  $("review-subject").addEventListener("change", async () => {
    state.review.subject = $("review-subject").value;
    await loadReviewQueue();
  });
  $("review-clock-toggle").addEventListener("click", () => {
    if (state.clock.running) pauseClock(); else startClock();
  });
  $("review-clock-reset").addEventListener("click", () => { resetClock(); });
  $("review-empty-add").addEventListener("click", () => openMistakeEditor(null));
  $("review-empty-home").addEventListener("click", () => switchView("overview"));
}

async function loadReviewQueue() {
  const limit = Number(state.settings.daily_review_limit) || 20;
  const data = await api.reviewQueue({ subject: state.review.subject, limit: Math.max(limit, 20) });
  state.review.queue = data.items || [];
  state.review.index = 0;
  state.review.revealed = false;
  state.review.session = { done: 0, again: 0, hard: 0, good: 0, easy: 0, minutes: 0 };
  $("review-subject").value = state.review.subject;
  resetClock();
  startClock();
  renderReviewCard(data);
}

function focusReviewItem(id) {
  const index = state.review.queue.findIndex((item) => item.id === id);
  if (index >= 0) {
    // 选中项移到队首，保持 index=0，避免打分 splice 后索引越界误判“本轮完成”
    const [picked] = state.review.queue.splice(index, 1);
    state.review.queue.unshift(picked);
    state.review.index = 0;
    state.review.revealed = false;
    resetClock();
    startClock();
    renderReviewCard({ total_due: state.review.queue.length, overdue_count: 0, reviewed_today: 0 });
  }
}

function renderReviewCard(meta) {
  const host = $("review-card-host");
  const queue = state.review.queue;
  const total = queue.length + state.review.session.done;
  const done = state.review.session.done;
  $("review-progress-text").textContent = `已完成 ${done} / 共 ${total} 题`;
  $("review-progress-bar").style.width = `${total ? Math.round((done / total) * 100) : 0}%`;

  if (!queue.length || state.review.index >= queue.length) {
    host.innerHTML = "";
    $("review-empty").hidden = false;
    pauseClock();
    const session = state.review.session;
    $("review-empty-title").textContent = session.done ? "本轮复习完成" : "当前没有到期错题";
    $("review-empty-text").textContent = session.done
      ? `本次共复习 ${session.done} 题，累计约 ${session.minutes} 分钟。保持节奏，明天继续。`
      : "队列已清空。可以去错题本录入新题，或回总览查看今日计划。";
    $("review-session-summary").innerHTML = session.done ? `
      <span class="tag tag-danger">仍不会 ${session.again}</span>
      <span class="tag tag-warn">模糊 ${session.hard}</span>
      <span class="tag tag-accent">独立做出 ${session.good}</span>
      <span class="tag tag-jade">秒杀 ${session.easy}</span>` : "";
    return;
  }

  $("review-empty").hidden = true;
  const item = queue[state.review.index];
  const preview = item.review_preview || {};
  const due = dueInfo(item.next_review_date);
  const defs = [
    { key: "again", name: "仍不会", cls: "score-again" },
    { key: "hard", name: "模糊", cls: "score-hard" },
    { key: "good", name: "独立做出", cls: "score-good" },
    { key: "easy", name: "秒杀", cls: "score-easy" },
  ];

  host.innerHTML = `<section class="panel review-card">
    <div class="review-card-head">
      <h3 class="review-card-title">${escapeHtml(item.title)}</h3>
      <div class="mistake-meta">
        <span class="tag tag-accent">${escapeHtml(item.subject)}</span>
        <span>${escapeHtml(item.chapter)}</span>${difficultyStars(item.difficulty)}
        ${statusTag(item.mastery_status)}
        <span class="due-label ${due.cls}">${escapeHtml(due.text)}</span>
      </div>
    </div>
    ${item.source ? `<p class="mini-meta">来源：${escapeHtml(item.source)}</p>` : ""}
    <div class="review-stem">${mathHtml(item.stem)}</div>
    ${(item.images || []).length ? `<div class="review-images">${item.images.map((img) => `<img src="${escapeHtml(img.url)}" alt="${escapeHtml(img.caption || "错题附图")}">`).join("")}</div>` : ""}
    <button type="button" class="btn btn-outline review-reveal-btn" id="review-reveal">${state.review.revealed ? "收起解析" : "查看解析与复盘（Space）"}</button>
    <div class="review-back" id="review-back" ${state.review.revealed ? "" : "hidden"}>
      ${item.wrong_attempt ? `<div class="review-block"><p class="review-block-label">我的历史错解</p><div class="review-block-body math-body">${mathHtml(item.wrong_attempt)}</div></div>` : ""}
      <div class="review-block"><p class="review-block-label">正确思路与解析</p><div class="review-block-body math-body">${item.solution ? mathHtml(item.solution) : '<span class="empty-hint">未填写解析</span>'}</div></div>
      ${item.key_takeaway ? `<div class="takeaway-card">${mathHtml(item.key_takeaway)}</div>` : ""}
      <div class="review-note-row">
        <label class="field" for="review-note">
          <span class="field-label">本次复习简记</span>
          <input type="text" id="review-note" maxlength="2000" placeholder="这次卡在哪、下次注意什么">
        </label>
        <label class="check" for="review-log-study"><input type="checkbox" id="review-log-study" checked><span>自动记入今日学习记录（若耗时 ≥ 1 分钟）</span></label>
      </div>
    </div>
    <div class="score-grid" id="review-scores">
      ${defs.map((def, index) => {
        const info = preview[def.key] || {};
        return `<button type="button" class="score-btn ${def.cls}" data-score="${def.key}">
          <span class="score-key">${index + 1}</span>
          <span class="score-name">${escapeHtml(def.name)}</span>
          <span class="score-interval">${info.interval_days ? `${info.interval_days} 天后` : ""}</span>
        </button>`;
      }).join("")}
    </div>
  </section>`;

  $("review-reveal").addEventListener("click", toggleReveal);
  $$(".review-images img", host).forEach((img) => img.addEventListener("click", () => openLightbox(img.src, img.alt)));
  $$("[data-score]", host).forEach((btn) => btn.addEventListener("click", () => submitScore(btn.dataset.score)));
}

function toggleReveal() {
  if (!state.review.queue.length) return;
  state.review.revealed = !state.review.revealed;
  const back = $("review-back");
  const btn = $("review-reveal");
  if (back) back.hidden = !state.review.revealed;
  if (btn) btn.textContent = state.review.revealed ? "收起解析" : "查看解析与复盘（Space）";
}

async function submitScore(result) {
  const queue = state.review.queue;
  if (!queue.length || state.review.index >= queue.length) return;
  const item = queue[state.review.index];
  const seconds = state.clock.seconds;
  const minutes = Math.max(0, Math.round(seconds / 60));
  const noteInput = $("review-note");
  const logCheckbox = $("review-log-study");
  const payload = {
    result,
    spent_minutes: minutes,
    note: noteInput ? noteInput.value.trim() : "",
    log_study: logCheckbox ? logCheckbox.checked : false,
  };
  const buttons = $$("[data-score]");
  await withBusy(buttons, () => guarded(`review-${item.id}`, async () => {
    try {
      const outcome = await api.submitReview(item.id, payload);
      state.review.session.done += 1;
      state.review.session[result] += 1;
      state.review.session.minutes += minutes;
      queue.splice(state.review.index, 1);
      if (state.review.index >= queue.length) state.review.index = 0;
      state.review.revealed = false;
      resetClock();
      startClock();
      toast(`${outcome.review.result_label} · 下次复习 ${outcome.mistake.next_review_date}${outcome.study_log ? " · 已记入学习记录" : ""}`, "success");
      renderReviewCard({});
      await refreshBadges();
      if (state.view === "daily") await loadDaily();
    } catch (err) { toast(errorMessage(err), "error"); }
  }));
}

function startClock() {
  if (state.clock.running) return;
  state.clock.running = true;
  $("review-clock-toggle").textContent = "暂停";
  state.clock.handle = setInterval(() => {
    state.clock.seconds += 1;
    $("review-clock").textContent = mmss(state.clock.seconds);
  }, 1000);
}

function pauseClock() {
  state.clock.running = false;
  if (state.clock.handle) clearInterval(state.clock.handle);
  state.clock.handle = null;
  $("review-clock-toggle").textContent = "继续";
}

function resetClock() {
  pauseClock();
  state.clock.seconds = 0;
  $("review-clock").textContent = "00:00";
  $("review-clock-toggle").textContent = "开始";
}

/* ============================ 日常学习 ============================ */

function wireDailyControls() {
  $("date-prev").addEventListener("click", () => changeDailyDate(shiftDate(state.daily.date, -1)));
  $("date-next").addEventListener("click", () => changeDailyDate(shiftDate(state.daily.date, 1)));
  $("date-today").addEventListener("click", () => changeDailyDate(todayISO()));
  $("daily-date").addEventListener("change", () => {
    if ($("daily-date").value) changeDailyDate($("daily-date").value);
  });

  $("plan-quick-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const title = $("plan-title").value.trim();
    if (!title) { toast("请填写任务名称", "warn"); return; }
    const payload = {
      plan_date: state.daily.date,
      title,
      subject: $("plan-subject").value,
      category: $("plan-category").value,
      priority: Number($("plan-priority").value),
      planned_minutes: Number($("plan-minutes").value) || 0,
    };
    await withBusy([$("plan-add-btn")], () => guarded("plan-create", async () => {
      try {
        await api.createPlan(payload);
        $("plan-title").value = "";
        toast("计划已添加", "success");
        await loadDaily();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });

  $("carry-btn").addEventListener("click", async () => {
    await withBusy([$("carry-btn")], () => guarded("carry-over", async () => {
      try {
        const result = await api.carryOver({ from_date: shiftDate(state.daily.date, -1), to_date: state.daily.date });
        toast(result.carried_count ? `已顺延 ${result.carried_count} 项任务` : "没有可顺延的任务", result.carried_count ? "success" : "info");
        await loadDaily();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });

  $("plan-template-apply").addEventListener("click", async () => {
    const templateId = $("plan-template").value;
    if (!templateId) { toast("请先选择一个日计划模板", "warn"); return; }
    await withBusy([$("plan-template-apply")], () => guarded("plan-template", async () => {
      try {
        const result = await api.applyTemplate({ plan_date: state.daily.date, template_id: templateId });
        toast(`已套用「${result.template}」，新增 ${result.created_count} 项任务`, "success");
        $("plan-template").value = "";
        await loadDaily();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });

  $("log-filter-subject").addEventListener("change", () => {
    state.daily.logFilters.subject = $("log-filter-subject").value;
    loadStudyLogs().catch((err) => toast(errorMessage(err), "error"));
  });
  $("log-filter-activity").addEventListener("change", () => {
    state.daily.logFilters.activity_type = $("log-filter-activity").value;
    loadStudyLogs().catch((err) => toast(errorMessage(err), "error"));
  });
}

async function changeDailyDate(date) {
  state.daily.date = date;
  $("daily-date").value = date;
  await loadDaily();
}

async function loadDaily() {
  $("daily-date").value = state.daily.date;
  const isToday = state.daily.date === todayISO();
  $("date-hint").textContent = `${state.daily.date} ${weekdayLabel(state.daily.date)}${isToday ? " · 今天" : ""}`;
  const plans = await api.listPlans({ date: state.daily.date });
  state.daily.plans = plans.items || [];
  renderPlans(plans);
  await loadStudyLogs();
}

function renderPlans(data) {
  const items = data.items || [];
  const summary = data.summary || {};
  $("plan-summary").innerHTML = `
    <span class="tag tag-quiet">共 ${summary.total || 0} 项</span>
    <span class="tag tag-jade">已完成 ${summary.done || 0}</span>
    <span class="tag tag-warn">待办 ${summary.todo || 0}</span>
    ${summary.deferred ? `<span class="tag tag-quiet">已顺延 ${summary.deferred}</span>` : ""}
    <span class="tag tag-accent">计划 ${summary.planned_minutes || 0} 分钟</span>
    <span class="tag tag-accent">实际 ${summary.actual_minutes || 0} 分钟</span>`;

  const showCarry = data.yesterday_unfinished_count > 0 && state.daily.date === todayISO();
  $("carry-banner").hidden = !showCarry;
  $("carry-count").textContent = String(data.yesterday_unfinished_count || 0);

  const host = $("plan-list");
  $("plan-empty").hidden = items.length > 0;
  host.innerHTML = items.map((plan) => `
    <li class="plan-item ${plan.status === "done" ? "is-done" : ""} ${plan.status === "deferred" ? "is-deferred" : ""}" data-plan="${plan.id}">
      <input type="checkbox" class="plan-check" data-toggle-plan="${plan.id}" ${plan.status === "done" ? "checked" : ""}
        ${plan.status === "deferred" ? "disabled" : ""} aria-label="标记完成：${escapeHtml(plan.title)}">
      <div class="plan-body">
        <p class="plan-title">${escapeHtml(plan.title)}</p>
        <div class="plan-meta">
          <span class="priority-pill priority-${plan.priority}">${escapeHtml(plan.priority_label || "")}</span>
          <span>${escapeHtml(plan.subject)}</span><span>${escapeHtml(plan.category)}</span>
          <span>计划 ${plan.planned_minutes} 分钟</span>
          <span>实际 ${plan.actual_minutes} 分钟</span>
          ${plan.status === "deferred" ? '<span class="tag tag-quiet">已顺延</span>' : ""}
          ${plan.note ? `<span>${escapeHtml(clampText(plan.note, 40))}</span>` : ""}
        </div>
      </div>
      <div class="plan-actions">
        <button type="button" class="btn btn-small btn-outline" data-edit-plan="${plan.id}">编辑</button>
        <button type="button" class="btn btn-small btn-danger-outline" data-delete-plan="${plan.id}">删除</button>
      </div>
    </li>`).join("");

  $$("[data-toggle-plan]", host).forEach((box) => box.addEventListener("change", async () => {
    const id = Number(box.dataset.togglePlan);
    try {
      await api.updatePlan(id, { status: box.checked ? "done" : "todo" });
      await loadDaily();
      if (state.view === "overview") await loadOverview();
    } catch (err) { toast(errorMessage(err), "error"); await loadDaily(); }
  }));
  $$("[data-edit-plan]", host).forEach((btn) => btn.addEventListener("click", () => openPlanEditor(Number(btn.dataset.editPlan))));
  $$("[data-delete-plan]", host).forEach((btn) => btn.addEventListener("click", () => deletePlan(Number(btn.dataset.deletePlan))));

  const options = '<option value="">不关联计划</option>' + items.filter((plan) => plan.status !== "deferred")
    .map((plan) => `<option value="${plan.id}">${escapeHtml(clampText(plan.title, 30))}</option>`).join("");
  const timerValue = $("timer-plan").value;
  $("timer-plan").innerHTML = options;
  $("timer-plan").value = items.some((plan) => String(plan.id) === timerValue) ? timerValue : "";
  const logValue = $("log-plan").value;
  $("log-plan").innerHTML = '<option value="">不关联</option>' + items.filter((plan) => plan.status !== "deferred")
    .map((plan) => `<option value="${plan.id}">${escapeHtml(clampText(plan.title, 30))}</option>`).join("");
  $("log-plan").value = items.some((plan) => String(plan.id) === logValue) ? logValue : "";
}

async function deletePlan(id) {
  const ok = await confirmDialog({ title: "删除这条计划？", message: "删除后不可恢复，已关联的学习记录会保留但不再关联该计划。", confirmText: "确认删除", danger: true });
  if (!ok) return;
  try {
    await api.deletePlan(id);
    toast("计划已删除", "success");
    closeModal();
    await loadDaily();
  } catch (err) { toast(errorMessage(err), "error"); }
}

function openPlanEditor(id) {
  const plan = state.daily.plans.find((item) => item.id === id);
  if (!plan) return;
  const meta = state.meta;
  const html = `
    <div class="modal-head">
      <h2>编辑计划任务</h2>
      <button type="button" class="modal-close" data-close-modal aria-label="关闭">✕</button>
    </div>
    <form class="modal-body" id="plan-edit-form" autocomplete="off">
      <label class="field" for="pe-title">
        <span class="field-label">任务名称</span>
        <input type="text" id="pe-title" maxlength="120" required value="${escapeHtml(plan.title)}">
      </label>
      <div class="form-grid">
        <label class="field" for="pe-date"><span class="field-label">日期</span><input type="date" id="pe-date" value="${escapeHtml(plan.plan_date)}"></label>
        <label class="field" for="pe-subject"><span class="field-label">科目</span><select id="pe-subject">${optionList(meta.plan_subjects, plan.subject)}</select></label>
        <label class="field" for="pe-category"><span class="field-label">类型</span><select id="pe-category">${optionList(meta.plan_categories, plan.category)}</select></label>
        <label class="field" for="pe-priority"><span class="field-label">优先级</span>
          <select id="pe-priority">${[1, 2, 3].map((n) => `<option value="${n}"${plan.priority === n ? " selected" : ""}>${{ 1: "高", 2: "中", 3: "低" }[n]}</option>`).join("")}</select>
        </label>
        <label class="field" for="pe-planned"><span class="field-label">预计用时（分钟）</span><input type="number" id="pe-planned" min="0" max="1440" value="${plan.planned_minutes}"></label>
        <label class="field" for="pe-actual"><span class="field-label">实际用时（分钟）</span><input type="number" id="pe-actual" min="0" max="100000" value="${plan.actual_minutes}"></label>
        <label class="field" for="pe-status"><span class="field-label">状态</span>
          <select id="pe-status">
            <option value="todo"${plan.status === "todo" ? " selected" : ""}>待办</option>
            <option value="done"${plan.status === "done" ? " selected" : ""}>已完成</option>
            <option value="deferred"${plan.status === "deferred" ? " selected" : ""}>已顺延</option>
          </select>
        </label>
      </div>
      <label class="field" for="pe-note"><span class="field-label">备注</span><textarea id="pe-note" rows="3" maxlength="2000">${escapeHtml(plan.note || "")}</textarea></label>
      <div class="modal-foot">
        <button type="button" class="btn btn-outline" data-close-modal>取消</button>
        <button type="submit" class="btn btn-primary" id="pe-save">保存修改</button>
      </div>
    </form>`;
  openModal(html);
  $("plan-edit-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = {
      title: $("pe-title").value.trim(),
      plan_date: $("pe-date").value,
      subject: $("pe-subject").value,
      category: $("pe-category").value,
      priority: Number($("pe-priority").value),
      planned_minutes: Number($("pe-planned").value) || 0,
      actual_minutes: Number($("pe-actual").value) || 0,
      status: $("pe-status").value,
      note: $("pe-note").value.trim(),
    };
    if (!payload.title) { toast("任务名称不能为空", "warn"); return; }
    if (!payload.plan_date) { toast("计划日期不能为空", "warn"); return; }
    await withBusy([$("pe-save")], () => guarded(`plan-edit-${id}`, async () => {
      try {
        await api.updatePlan(id, payload);
        toast("计划已更新", "success");
        closeModal();
        await loadDaily();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });
}

/* ---------- 番茄钟 / 正计时 ---------- */

function wireTimer() {
  $$("#timer-mode-seg .seg-btn").forEach((btn) => btn.addEventListener("click", () => {
    $$("#timer-mode-seg .seg-btn").forEach((item) => item.classList.toggle("is-active", item === btn));
    setTimerMode(btn.dataset.mode);
  }));
  $("timer-start").addEventListener("click", startTimer);
  $("timer-pause").addEventListener("click", pauseTimer);
  $("timer-reset").addEventListener("click", resetTimer);
  $("timer-finish").addEventListener("click", () => finishTimer(true));
  $("timer-plan").addEventListener("change", () => { state.timer.planId = $("timer-plan").value; });
}

function setTimerMode(mode) {
  state.timer.mode = mode;
  if (mode === "pomodoro") state.timer.total = 25 * 60;
  else if (mode === "exam") state.timer.total = 45 * 60;
  else state.timer.total = 0;
  // 复用 resetTimer 统一恢复按钮禁用态、文案与运行样式，避免运行中切模式锁死「开始」
  resetTimer();
  $("timer-hint").textContent = mode === "stopwatch"
    ? "自由正计时：点击「结束并写入学习记录」把耗时回填到下方表单。"
    : "倒计时结束会自动回填学习记录表单；也可随时提前结束。";
}

function startTimer() {
  if (state.timer.running) return;
  state.timer.running = true;
  state.timer.planId = $("timer-plan").value;
  $("timer-start").disabled = true;
  $("timer-pause").disabled = false;
  $("timer-finish").disabled = false;
  $("timer-display").classList.add("is-running");
  $("timer-display").classList.remove("is-paused");
  state.timer.handle = setInterval(() => {
    state.timer.elapsed += 1;
    if (state.timer.mode === "stopwatch") {
      state.timer.remaining = state.timer.elapsed;
    } else {
      state.timer.remaining = Math.max(0, state.timer.total - state.timer.elapsed);
      if (state.timer.remaining === 0) {
        renderTimer();
        finishTimer(false);
        return;
      }
    }
    renderTimer();
  }, 1000);
  renderTimer();
}

function pauseTimer() {
  if (!state.timer.running) return;
  stopTimerInterval();
  state.timer.running = false;
  $("timer-start").disabled = false;
  $("timer-start").textContent = "继续";
  $("timer-pause").disabled = true;
  $("timer-display").classList.remove("is-running");
  $("timer-display").classList.add("is-paused");
}

function stopTimerInterval() {
  if (state.timer.handle) clearInterval(state.timer.handle);
  state.timer.handle = null;
}

function resetTimer() {
  stopTimerInterval();
  state.timer.running = false;
  state.timer.elapsed = 0;
  state.timer.remaining = state.timer.total;
  $("timer-start").disabled = false;
  $("timer-start").textContent = "开始";
  $("timer-pause").disabled = true;
  $("timer-finish").disabled = true;
  $("timer-display").classList.remove("is-running", "is-paused");
  renderTimer();
}

function renderTimer() {
  const seconds = state.timer.mode === "stopwatch" ? state.timer.elapsed : state.timer.remaining;
  $("timer-display").textContent = mmss(seconds);
}

function finishTimer(manual) {
  stopTimerInterval();
  state.timer.running = false;
  const elapsed = state.timer.elapsed;
  const minutes = Math.max(1, Math.ceil(elapsed / 60));
  $("timer-start").disabled = false;
  $("timer-start").textContent = "开始";
  $("timer-pause").disabled = true;
  $("timer-finish").disabled = true;
  $("timer-display").classList.remove("is-running", "is-paused");

  const planId = state.timer.planId || $("timer-plan").value;
  const plan = state.daily.plans.find((item) => String(item.id) === String(planId));
  $("log-duration").value = String(minutes);
  if (plan) {
    $("log-subject").value = plan.subject;
    $("log-activity").value = plan.category;
    $("log-plan").value = String(plan.id);
    if (!$("log-chapter").value && plan.category === "错题复盘") $("log-chapter").value = "";
  } else {
    $("log-plan").value = "";
  }
  $("log-form-hint").textContent = `计时${manual ? "结束" : "到时"}：已回填 ${minutes} 分钟${plan ? `（关联「${clampText(plan.title, 18)}」）` : ""}，点击保存即可写入学习记录。`;
  $("log-duration").focus();
  $("log-form").scrollIntoView({ behavior: "smooth", block: "center" });
  toast(`计时结束，已回填 ${minutes} 分钟到学习记录表单`, "success");
  state.timer.elapsed = 0;
  state.timer.remaining = state.timer.total;
  renderTimer();
}

/* ---------- 学习记录 ---------- */

function buildEfficiencyPicker(value) {
  const host = $("log-efficiency");
  host.dataset.value = String(value);
  host.innerHTML = [1, 2, 3, 4, 5].map((n) => `<button type="button" class="star-pick ${n <= value ? "is-on" : ""}" data-star-value="${n}" role="radio" aria-checked="${n === value}" aria-label="专注度 ${n} 星">★</button>`).join("");
  $$("[data-star-value]", host).forEach((btn) => btn.addEventListener("click", () => buildEfficiencyPicker(Number(btn.dataset.starValue))));
}

function wireLogForm() {
  $("log-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const editId = $("log-edit-id").value;
    const duration = Number($("log-duration").value);
    if (!duration || duration < 1 || duration > 1440) { toast("学习时长应在 1~1440 分钟之间", "warn"); return; }
    const payload = {
      study_date: state.daily.date,
      subject: $("log-subject").value,
      chapter: $("log-chapter").value.trim(),
      activity_type: $("log-activity").value,
      duration_minutes: duration,
      problem_count: Number($("log-problems").value) || 0,
      efficiency: Number($("log-efficiency").dataset.value) || 4,
      summary: $("log-summary").value.trim(),
    };
    const planId = $("log-plan").value;
    payload.plan_id = planId ? Number(planId) : null;
    await withBusy([$("log-submit")], () => guarded(`log-save-${editId || "new"}`, async () => {
      try {
        if (editId) {
          await api.updateStudyLog(Number(editId), payload);
          toast("学习记录已更新", "success");
        } else {
          await api.createStudyLog(payload);
          toast("学习记录已保存", "success");
        }
        resetLogForm();
        await loadDaily();
        await refreshBadges();
        if (state.view === "overview") await loadOverview();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });
  $("log-cancel-edit").addEventListener("click", () => { resetLogForm(); toast("已取消编辑", "info"); });
}

function resetLogForm() {
  $("log-edit-id").value = "";
  $("log-submit").textContent = "保存学习记录";
  $("log-cancel-edit").hidden = true;
  $("log-summary").value = "";
  $("log-problems").value = "0";
  $("log-chapter").value = "";
  $("log-plan").value = "";
  $("log-form-hint").textContent = "";
  buildEfficiencyPicker(4);
}

async function loadStudyLogs() {
  const filters = state.daily.logFilters;
  const data = await api.listStudyLogs({
    date: state.daily.date,
    subject: filters.subject,
    activity_type: filters.activity_type,
    limit: 100,
  });
  state.daily.logs = data.items || [];
  renderStudyLogs(data);
}

function renderStudyLogs(data) {
  const items = data.items || [];
  $("log-summary-bar").innerHTML = `
    <span class="tag tag-accent">当日合计 ${minutesText(data.total_minutes)}</span>
    <span class="tag tag-jade">完成 ${data.total_problems} 题</span>
    <span class="tag tag-quiet">${data.count} 条记录</span>`;
  const host = $("log-list");
  $("log-empty").hidden = items.length > 0;
  host.innerHTML = items.map((log) => `
    <li class="log-item" data-log="${log.id}">
      <div class="log-duration">${log.duration_minutes}<small>分钟</small></div>
      <div class="log-body">
        <div class="log-meta">
          <span class="tag tag-accent">${escapeHtml(log.subject)}</span>
          <span>${escapeHtml(log.activity_type)}</span>
          ${log.chapter ? `<span>${escapeHtml(log.chapter)}</span>` : ""}
          <span>${log.problem_count} 题</span>
          <span class="stars" title="专注度 ${log.efficiency}/5">${"★".repeat(log.efficiency)}${"☆".repeat(5 - log.efficiency)}</span>
          <span>${escapeHtml(log.created_at || log.study_date)}</span>
        </div>
        ${log.summary ? `<p class="log-summary-text">${plainHtml(log.summary)}</p>` : ""}
      </div>
      <div class="log-actions">
        <button type="button" class="btn btn-small btn-outline" data-edit-log="${log.id}">编辑</button>
        <button type="button" class="btn btn-small btn-danger-outline" data-delete-log="${log.id}">删除</button>
      </div>
    </li>`).join("");
  $$("[data-edit-log]", host).forEach((btn) => btn.addEventListener("click", () => editStudyLog(Number(btn.dataset.editLog))));
  $$("[data-delete-log]", host).forEach((btn) => btn.addEventListener("click", () => deleteStudyLog(Number(btn.dataset.deleteLog))));
}

function editStudyLog(id) {
  const log = state.daily.logs.find((item) => item.id === id);
  if (!log) return;
  $("log-edit-id").value = String(log.id);
  $("log-subject").value = log.subject;
  $("log-activity").value = log.activity_type;
  $("log-chapter").value = log.chapter || "";
  $("log-duration").value = String(log.duration_minutes);
  $("log-problems").value = String(log.problem_count);
  $("log-summary").value = log.summary || "";
  $("log-plan").value = log.plan_id ? String(log.plan_id) : "";
  buildEfficiencyPicker(log.efficiency || 4);
  $("log-submit").textContent = "更新学习记录";
  $("log-cancel-edit").hidden = false;
  $("log-form-hint").textContent = `正在编辑 ${log.study_date} 的记录。`;
  $("log-form").scrollIntoView({ behavior: "smooth", block: "center" });
  $("log-duration").focus();
}

async function deleteStudyLog(id) {
  const ok = await confirmDialog({ title: "删除这条学习记录？", message: "删除后当日学习时长与连续打卡天数会相应变化，且不可恢复。", confirmText: "确认删除", danger: true });
  if (!ok) return;
  try {
    await api.deleteStudyLog(id);
    toast("学习记录已删除", "success");
    await loadDaily();
    await refreshBadges();
  } catch (err) { toast(errorMessage(err), "error"); }
}

/* ============================ 考纲进度与设置 ============================ */

function wireProgressControls() {
  $("syllabus-show-all").addEventListener("change", async () => {
    state.syllabus.showAll = $("syllabus-show-all").checked;
    await loadSyllabus();
  });
  $("settings-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = {
      exam_type: $("set-exam-type").value,
      exam_date: $("set-exam-date").value,
      daily_target_minutes: Number($("set-target-minutes").value),
      daily_review_limit: Number($("set-review-limit").value),
    };
    if (!payload.exam_date) { toast("请选择考研目标日期", "warn"); return; }
    await withBusy([$("settings-save")], () => guarded("settings-save", async () => {
      try {
        const result = await api.updateSettings(payload);
        state.settings = result.settings;
        syncExamTypeUI();
        $("settings-hint").textContent = "已保存。";
        toast("备考目标已更新", "success");
        await loadSyllabus();
        await refreshBadges();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });
  $("backup-import-btn").addEventListener("click", () => $("backup-file-input").click());
  $("backup-file-input").addEventListener("change", async (event) => {
    const file = (event.target.files || [])[0];
    event.target.value = "";
    if (!file) return;
    await importBackupFile(file);
  });
}

async function loadProgress() {
  syncExamTypeUI();
  await loadSyllabus();
  const summary = state.syllabus.summary;
  const items = state.syllabus.items;
  const mistakes = items.reduce((total, item) => total + (item.mistake_total || 0), 0);
  $("data-stat").textContent = `当前卷种适用章节 ${items.length} 章 · 关联错题 ${mistakes} 道 · 平均自评掌握度 ${summary ? summary.avg_mastery : 0}%`;
}

async function loadSyllabus() {
  const data = await api.listSyllabus({ all: state.syllabus.showAll ? 1 : undefined });
  state.syllabus.items = data.items || [];
  state.syllabus.summary = data.summary;
  renderSyllabus(data);
}

function renderSyllabus(data) {
  const summary = data.summary || {};
  const rounds = summary.rounds || {};
  $("round-summary").innerHTML = Object.keys(rounds).map((key) => {
    const round = rounds[key];
    return `<div class="round-card">
      <h4>${escapeHtml(round.label)}</h4>
      <p class="round-num">${round.percent || 0}%<small> （${round.done}/${round.total} 章）</small></p>
      <div class="progress-track"><div class="progress-fill ${key === "round1_status" ? "" : key === "round2_status" ? "progress-fill-amber" : "progress-fill-jade"}" style="width:${round.percent || 0}%"></div></div>
      <p class="mini-meta">进行中 ${round.in_progress || 0} 章</p>
    </div>`;
  }).join("");

  $("subject-rounds").innerHTML = (summary.by_subject || []).map((row) => `
    <div class="subject-round-row">
      <span class="breakdown-name">${escapeHtml(row.subject)}</span>
      <span class="progress-track"><span class="progress-fill" style="width:${row.round1_status_percent || 0}%"></span></span>
      <span class="breakdown-num">基础 ${row.round1_status_percent || 0}% · 强化 ${row.round2_status_percent || 0}% · 冲刺 ${row.round3_status_percent || 0}% · 掌握 ${row.avg_mastery}%</span>
    </div>`).join("");

  const groups = {};
  (data.items || []).forEach((item) => {
    (groups[item.subject] = groups[item.subject] || []).push(item);
  });
  const roundLabels = state.meta ? state.meta.round_labels : { round1_status: "基础轮", round2_status: "强化轮", round3_status: "真题冲刺轮" };
  const shortLabels = { round1_status: "基础", round2_status: "强化", round3_status: "冲刺" };
  const stateLabels = { not_started: "未开始", in_progress: "进行中", done: "已完成" };

  $("syllabus-groups").innerHTML = Object.keys(groups).map((subject) => `
    <div class="syllabus-group">
      <h3 class="syllabus-group-title">${escapeHtml(subject)}<span class="tag tag-quiet">${groups[subject].length} 章</span></h3>
      ${groups[subject].map((item) => `
        <div class="chapter-row" data-chapter-row="${item.id}">
          <div>
            <p class="chapter-name">${escapeHtml(item.chapter)}</p>
            <div class="chapter-sub">
              <button type="button" class="chapter-badge ${item.unmastered_count ? "is-hot" : ""}" data-jump-chapter="${item.id}" data-subject="${escapeHtml(item.subject)}" data-chapter="${escapeHtml(item.chapter)}">错题 ${item.mistake_total || 0}${item.unmastered_count ? ` · 未掌握 ${item.unmastered_count}` : ""}</button>
              <span class="mini-meta">${(item.scope_labels || []).map((label) => escapeHtml(label)).join(" / ")}</span>
            </div>
          </div>
          <div class="round-pills">
            ${Object.keys(roundLabels).map((key) => `<button type="button" class="round-pill" data-round="${key}" data-id="${item.id}" data-state="${escapeHtml(item[key])}" title="${escapeHtml(roundLabels[key])}：点击切换">${escapeHtml(shortLabels[key])}·${escapeHtml(stateLabels[item[key]] || item[key])}</button>`).join("")}
          </div>
          <div class="mastery-cell">
            <div class="mastery-top"><span>自评掌握度</span><span class="mastery-value" data-mastery-value="${item.id}">${item.mastery_percent}%</span></div>
            <input type="range" min="0" max="100" step="5" value="${item.mastery_percent}" data-mastery="${item.id}" aria-label="${escapeHtml(item.chapter)} 自评掌握度">
          </div>
          <button type="button" class="btn btn-small btn-outline chapter-note-btn" data-note="${item.id}">${item.note ? "备注 ✓" : "备注"}</button>
        </div>`).join("")}
    </div>`).join("");

  const host = $("syllabus-groups");
  $$("[data-round]", host).forEach((btn) => btn.addEventListener("click", async () => {
    const cycle = { not_started: "in_progress", in_progress: "done", done: "not_started" };
    const next = cycle[btn.dataset.state] || "in_progress";
    try {
      await api.updateSyllabus(Number(btn.dataset.id), { [btn.dataset.round]: next });
      await loadSyllabus();
    } catch (err) { toast(errorMessage(err), "error"); }
  }));
  $$("[data-mastery]", host).forEach((slider) => {
    const label = host.querySelector(`[data-mastery-value="${slider.dataset.mastery}"]`);
    slider.addEventListener("input", () => { if (label) label.textContent = `${slider.value}%`; });
    slider.addEventListener("change", async () => {
      try {
        await api.updateSyllabus(Number(slider.dataset.mastery), { mastery_percent: Number(slider.value) });
        await loadSyllabus();
      } catch (err) { toast(errorMessage(err), "error"); }
    });
  });
  $$("[data-jump-chapter]", host).forEach((btn) => btn.addEventListener("click", () => jumpToMistakes({ subject: btn.dataset.subject, chapter: btn.dataset.chapter })));
  $$("[data-note]", host).forEach((btn) => btn.addEventListener("click", () => openChapterNote(Number(btn.dataset.note))));
}

function openChapterNote(id) {
  const item = state.syllabus.items.find((entry) => entry.id === id);
  if (!item) return;
  const html = `
    <div class="modal-head">
      <h2>${escapeHtml(item.chapter)} · 章节笔记</h2>
      <button type="button" class="modal-close" data-close-modal aria-label="关闭">✕</button>
    </div>
    <form class="modal-body" id="note-form">
      <label class="field" for="note-text">
        <span class="field-label">笔记（支持 $...$ 公式，最多 2000 字）</span>
        <textarea id="note-text" rows="8" maxlength="2000" data-math-field>${escapeHtml(item.note || "")}</textarea>
      </label>
      <div class="math-preview" id="note-preview"></div>
      <div class="modal-foot">
        <button type="button" class="btn btn-outline" data-close-modal>取消</button>
        <button type="submit" class="btn btn-primary" id="note-save">保存笔记</button>
      </div>
    </form>`;
  openModal(html);
  const preview = () => { $("note-preview").innerHTML = mathHtml($("note-text").value); };
  $("note-text").addEventListener("input", preview);
  preview();
  $("note-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    await withBusy([$("note-save")], () => guarded(`note-${id}`, async () => {
      try {
        await api.updateSyllabus(id, { note: $("note-text").value.trim() });
        toast("章节笔记已保存", "success");
        closeModal();
        await loadSyllabus();
      } catch (err) { toast(errorMessage(err), "error"); }
    }));
  });
}

async function clearDemoData() {
  const ok = await confirmDialog({
    title: "清空初始演示数据？",
    message: "将删除系统预置的 4 道示例错题、示例计划与示例学习记录；你自己录入的数据不会受影响。清空后重启也不会再次注入示例数据。",
    confirmText: "确认清空",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api.clearDemo();
    toast(`已清空示例数据：错题 ${result.cleared_mistakes} 道、计划 ${result.cleared_plans} 条、记录 ${result.cleared_logs} 条`, "success");
    if (state.meta) state.meta.has_demo_data = false;
    $("demo-banner").hidden = true;
    if (state.view === "overview") await loadOverview();
    else if (state.view === "mistakes") await loadMistakes();
    else if (state.view === "daily") await loadDaily();
    else if (state.view === "progress") await loadProgress();
    else if (state.view === "review") await loadReviewQueue();
    await refreshBadges();
  } catch (err) { toast(errorMessage(err), "error"); }
}

async function importBackupFile(file) {
  let payload;
  try {
    const text = await file.text();
    payload = JSON.parse(text);
  } catch (err) {
    toast("备份文件不是合法的 JSON，已取消导入", "error");
    return;
  }
  const ok = await confirmDialog({
    title: "导入备份并覆盖当前数据？",
    message: "导入会用备份文件完整替换当前数据库内容。系统会先把当前数据自动快照到 data/backups/（保留最近 10 份），再在单个事务内原子恢复。",
    confirmText: "确认导入恢复",
    danger: true,
  });
  if (!ok) return;
  try {
    const result = await api.importBackup(payload);
    toast(`恢复完成，已生成快照 ${result.backup_snapshot || "（无）"}`, "success");
    const meta = await api.meta();
    state.meta = meta;
    state.settings = meta.settings;
    applyTheme(state.settings.theme);
    populateStaticOptions();
    await switchView(state.view);
  } catch (err) { toast(errorMessage(err), "error"); }
}

/* ============================ 入口 ============================ */

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}

// V2 入库成功后刷新 V1 角标与当前视图，保持总览 / 错题本实时一致
if (typeof window !== "undefined") {
  window.__v1Refresh = () => {
    refreshBadges();
    if (state.view === "overview") loadOverview().catch(() => {});
    else if (state.view === "mistakes") loadMistakes().catch(() => {});
  };
}
