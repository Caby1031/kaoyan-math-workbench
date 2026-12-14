/**
 * 统一 fetch 封装：状态码 / 错误消息解析、查询串构造与提交防重辅助。
 * 纯 ES Module，无第三方依赖，全部请求指向同源本地服务。
 */

export class ApiError extends Error {
  constructor(status, code, message) {
    super(message || "请求失败");
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

export function buildQuery(params) {
  if (!params) return "";
  const search = new URLSearchParams();
  Object.keys(params).forEach((key) => {
    const value = params[key];
    if (value === undefined || value === null || value === "" || value === "all") return;
    search.set(key, String(value));
  });
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function parseBody(response) {
  const text = await response.text();
  if (!text) return {};
  try {
    return JSON.parse(text);
  } catch (err) {
    return { error: { code: "BAD_RESPONSE", message: `服务端返回了无法解析的内容（HTTP ${response.status}）` } };
  }
}

async function request(method, path, { body, query, signal, bodyLimit } = {}) {
  const url = path + buildQuery(query);
  const init = { method, headers: { Accept: "application/json" }, signal };
  if (body !== undefined && body !== null) {
    init.headers["Content-Type"] = "application/json; charset=utf-8";
    init.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(url, init);
  } catch (err) {
    if (err && err.name === "AbortError") throw err;
    throw new ApiError(0, "NETWORK_ERROR", "无法连接本地服务，请确认 server.py 是否仍在运行");
  }
  const payload = await parseBody(response);
  if (!response.ok) {
    const info = payload && payload.error ? payload.error : null;
    let message = info && info.message ? info.message : `请求失败（HTTP ${response.status}）`;
    if (response.status === 413) {
      message = bodyLimit
        ? `内容超过 ${bodyLimit} 上限，请精简后重试`
        : message;
    }
    throw new ApiError(response.status, info ? info.code : "HTTP_ERROR", message);
  }
  return payload;
}

const inFlight = new Set();

/**
 * 提交防重：同一 key 的异步操作进行中时，后续调用直接返回 null，
 * 避免用户连点造成重复录入。
 */
export async function guarded(key, task) {
  if (inFlight.has(key)) return null;
  inFlight.add(key);
  try {
    return await task();
  } finally {
    inFlight.delete(key);
  }
}

/** 在异步操作期间禁用一组按钮，结束后恢复，防止重复点击。 */
export async function withBusy(elements, task) {
  const targets = (Array.isArray(elements) ? elements : [elements]).filter(Boolean);
  const saved = targets.map((el) => el.disabled);
  targets.forEach((el) => { el.disabled = true; });
  try {
    return await task();
  } finally {
    targets.forEach((el, index) => { el.disabled = saved[index]; });
  }
}

export const api = {
  health: () => request("GET", "/api/health"),
  meta: () => request("GET", "/api/meta"),
  updateSettings: (patch) => request("PATCH", "/api/settings", { body: patch }),
  dashboard: (params) => request("GET", "/api/dashboard", { query: params }),

  listMistakes: (params) => request("GET", "/api/mistakes", { query: params }),
  createMistake: (payload) => request("POST", "/api/mistakes", { body: payload }),
  getMistake: (id) => request("GET", `/api/mistakes/${id}`),
  updateMistake: (id, patch) => request("PUT", `/api/mistakes/${id}`, { body: patch }),
  deleteMistake: (id) => request("DELETE", `/api/mistakes/${id}`),
  submitReview: (id, payload) => request("POST", `/api/mistakes/${id}/review`, { body: payload }),
  reviewQueue: (params) => request("GET", "/api/reviews/queue", { query: params }),

  uploadImage: (payload) => request("POST", "/api/uploads", { body: payload, bodyLimit: "5 MB" }),

  listPlans: (params) => request("GET", "/api/plans", { query: params }),
  createPlan: (payload) => request("POST", "/api/plans", { body: payload }),
  updatePlan: (id, patch) => request("PATCH", `/api/plans/${id}`, { body: patch }),
  deletePlan: (id) => request("DELETE", `/api/plans/${id}`),
  carryOver: (payload) => request("POST", "/api/plans/carry-over", { body: payload }),
  applyTemplate: (payload) => request("POST", "/api/plans/apply-template", { body: payload }),

  listStudyLogs: (params) => request("GET", "/api/study-logs", { query: params }),
  createStudyLog: (payload) => request("POST", "/api/study-logs", { body: payload }),
  updateStudyLog: (id, patch) => request("PUT", `/api/study-logs/${id}`, { body: patch }),
  deleteStudyLog: (id) => request("DELETE", `/api/study-logs/${id}`),

  listSyllabus: (params) => request("GET", "/api/syllabus", { query: params }),
  updateSyllabus: (id, patch) => request("PATCH", `/api/syllabus/${id}`, { body: patch }),

  clearDemo: () => request("POST", "/api/demo/clear", { body: {} }),
  backupExportUrl: () => "/api/backup/export",
  importBackup: (payload) => request("POST", "/api/backup/import", { body: payload, bodyLimit: "8 MB" }),

  // ---- V2.0（契约 V2-CONTRACT.md）：局域网扫码通道 / 收件箱 / AI 中转 ----
  lanInterfaces: () => request("GET", "/api/v2/lan/interfaces"),
  lanStatus: () => request("GET", "/api/v2/lan/status"),
  lanStart: (payload) => request("POST", "/api/v2/lan/start", { body: payload || {} }),
  lanRefreshPair: (payload) => request("POST", "/api/v2/lan/refresh-pair", { body: payload || {} }),
  lanStop: () => request("POST", "/api/v2/lan/stop", { body: {} }),
  lanRevokeDevice: (deviceId) => request("POST", `/api/v2/lan/devices/${deviceId}/revoke`, { body: {} }),

  listInbox: (params) => request("GET", "/api/v2/inbox", { query: params }),
  createInbox: (payload) => request("POST", "/api/v2/inbox", { body: payload }),
  batchInbox: (payload) => request("POST", "/api/v2/inbox/batch", { body: payload }),
  getInbox: (id) => request("GET", `/api/v2/inbox/${id}`),
  updateInbox: (id, patch) => request("PATCH", `/api/v2/inbox/${id}`, { body: patch }),
  deleteInbox: (id) => request("DELETE", `/api/v2/inbox/${id}`),
  aiAnalyzeInbox: (id, payload) => request("POST", `/api/v2/inbox/${id}/ai-analyze`, { body: payload || {} }),
  aiAnalyzeInboxBatch: (payload) => request("POST", "/api/v2/inbox/ai-analyze-batch", { body: payload }),
  confirmInbox: (id, payload) => request("POST", `/api/v2/inbox/${id}/confirm`, { body: payload || {} }),

  getAiConfig: () => request("GET", "/api/v2/ai/config"),
  updateAiConfig: (payload) => request("PUT", "/api/v2/ai/config", { body: payload }),
  testAiConfig: (payload) => request("POST", "/api/v2/ai/test", { body: payload || {} }),
  getAiUsage: (params) => request("GET", "/api/v2/ai/usage", { query: params }),
};

export function errorMessage(err) {
  if (err instanceof ApiError) return err.message;
  if (err && err.message) return err.message;
  return "操作失败，请稍后重试";
}
