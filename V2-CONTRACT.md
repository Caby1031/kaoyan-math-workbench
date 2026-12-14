# 考研数学学习工作台 V2.0 接口与前端实现契约（V2-CONTRACT.md）

> 状态：已定稿，供千问同步实现前端与 Gemini 实现后端严格对齐。  
> 核心原则：**零第三方 Python/Node 运行时依赖**、**保持 V1 全量兼容（默认端口 `18650`，不破坏任何 V1 DOM ID 与回归测试）**、**安全隔离（主站仅本机，临时局域网通道仅私有 IPv4，密钥永不出后端且由 Windows DPAPI 加密，禁止自动调用付费 AI）**。

---

## 一、模块分工与文件边界

| 角色         | 负责文件                                                                                                                         | 禁止改动范围                               |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------ |
| 主理人（Codex） | 已放置 `web/vendor/qrcode.js`（经典 UMD 脚本，导出全局 `qrcode(0, 'M')`）                                                                  | —                                    |
| 后端（Gemini） | `dpapi_store.py`、`ai_relay.py`、`lan_bridge.py`、`db.py`、`server.py`、`tests/test_v2*.py`                                       | 禁止改 `web/`、`data/`                   |
| 前端（千问）     | `web/v2.js`、`web/v2.css`、`web/mobile.html`、`web/mobile.css`、`web/mobile.js`，最小化接入 `web/index.html`、`web/api.js`、`web/app.js` | 禁止改 `server.py` / `db.py` / `tests/` |

---

## 二、前端必守 V1 防回归红线（千问必读）

1. **`web/index.html` 绝对禁止出现 `https://` 或 `cdn.` 字样**（包括 `<input placeholder="https://...">`、注释、`data-*` 属性）：
   - `tests/test_api.py::test_no_external_cdn_references` 会直接断言 `GET /` 返回 HTML 中不含 `"cdn."` 与 `"https://"`。
   - 若 AI 接口地址输入框需要带协议的示例占位符（如 `https://api.openai.com/v1`），**必须在 `web/v2.js` 中通过 JS 赋值 `input.placeholder`（或在 JS 字符串拼接）**，绝不能写进 `index.html` 源码。
2. **保留全部 V1 DOM ID、导航项、弹窗结构与 `app.js` 状态逻辑**：
   - `tests/reverify/verify_frontend_state.mjs` 会在无 V2 扩展交互时直接测 `#quick-add-mistake`、`#timer-mode-seg`、`#log-plan`、`#modal-root`、`#confirm-root`、`#set-exam-date`、`#mistake-list` 等全部 V1 元素。
   - 不要改现有 `data-view="overview|mistakes|review|daily|progress"` 逻辑与按钮 ID。
   - V2 建议新增两个左侧导航与移动端底部 Tab（或入口按钮）：
     - `data-view="inbox"`：**错题收件箱**（带待处理红点角标，以及「手机扫码传题」抽屉/弹窗与「桌面多图批量录入」）
     - `data-view="ai-settings"` 或在 `考纲与设置`（`view-progress`）中扩展 **AI 中转配置与用量** 面板（两种方式均可；若放在独立子面板/区块中，严禁改变 `#settings-form` 内任何已有 ID）。
3. **二维码库加载与调用方式**：
   - 后端仅将 `/vendor/qrcode.js` 加入单路径白名单；桌面端在 `web/index.html` 中使用**普通 `<script src="/vendor/qrcode.js"></script>`**（**不要加 `type="module"`**），随后在 `<script type="module" src="/app.js"></script>` 后引入 `<script type="module" src="/v2.js"></script>`。
   - 调用方式：
     
     ```js
     const qr = window.qrcode(0, "M");
     qr.addData(pairUrl);
     qr.make();
     container.innerHTML = qr.createSvgTag({ cellSize: 5, margin: 16, scalable: true });
     ```
4. **安全与 XSS 防护**：
   - 所有后端返回或 AI 草稿文本（含题干、错因、推导、疑点、来源、备注、设备名、错误信息）注入 DOM 前必须经 `escapeHtml` 或 `renderMathHtml`（来自 `/math-render.js`，`import { escapeHtml, renderMathHtml } from "/math-render.js"`）。
   - **禁止将 API Key 存入 `localStorage` / `sessionStorage` / URL / 前端日志**；输入框默认留空，`has_api_key === true` 时仅显示后端返回的 `api_key_masked`（如 `sk-••••1234`），`key_bound_origin` 标识当前密钥所属的来源主机（`scheme://host[:port]`），用户不输入新 Key 提交 `PUT /api/v2/ai/config` 且不更换来源主机时才可不传 `api_key`（保留原加密密钥）；**一旦更换 `base_url` 的来源主机（或备份恢复后 `key_matches_base_url === false`），前端必须提示并要求重新输入对应来源的 `api_key`**，否则后端会返回 `400 KEY_REENTRY_REQUIRED`。
   - **禁止自动外发 AI 请求**：绝不在手机上传完成、收到新提交、页面打开/刷新、切换视图或保存 AI 配置时自动调用 `/ai-analyze` 或 `/ai/test`。必须由用户点击明确按钮（「AI 整理解析」「批量 AI 解析」「测试连接」）触发。
5. **移动端离线兼容**：
   - 独立局域网 HTTP 服务只允许访问静态白名单：`/`、`/mobile`、`/mobile.html`、`/mobile.css`、`/mobile.js`、`/math-render.js`。**`mobile.html` 不要引用 `/vendor/qrcode.js`、`/style.css`、`/app.js`、`/api.js` 或任何 `/api/*` 桌面接口**。

---

## 三、通用约定与错误码

- JSON 请求/响应统一 UTF-8，无缓存（`Cache-Control: no-store`）。
- 标准错误格式：`{"error": {"code": "<CODE>", "message": "<简体中文可读提示>"}}`

| HTTP 状态码 | Error Code                                                | 含义与前端处理建议                                                                                                            |
| -------- | --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `400`    | `INVALID_INPUT` / `KEY_REENTRY_REQUIRED`                  | 参数缺失、枚举非法、图片超数量/大小/格式、未配好 AI 模型；`KEY_REENTRY_REQUIRED` 表示更换了中转来源主机（或备份恢复改变了 `base_url`），必须重填对应来源的新 API 密钥，禁止跨来源转带旧密钥 |
| `401`    | `PAIR_INVALID` / `PAIR_EXPIRED` / `SESSION_INVALID`       | 手机配对码无效/已使用/已过期，或设备会话已被电脑端断开/吊销；手机端应清除本地会话并提示重新扫码                                                                    |
| `404`    | `NOT_FOUND`                                               | 收件箱条目、设备或接口不存在（或手机查询他人提交时按不存在返回 404）                                                                                 |
| `409`    | `AI_IN_PROGRESS` / `CONFLICT`                             | 同一收件箱条目正在 AI 解析中（`status="processing"`），防止并发重复发起付费请求                                                                 |
| `413`    | `PAYLOAD_TOO_LARGE`                                       | JSON > 1MB 或上传包 > 8MB / 解码后单图 > 5MB                                                                                  |
| `429`    | `AI_RATE_LIMIT` / `AI_UPSTREAM_RATE_LIMIT`                | 超出本地配置的 `daily_call_limit`（每日上限）或上游中转返回 429 限流                                                                       |
| `502`    | `AI_UPSTREAM_ERROR` / `AI_INVALID_JSON` / `AI_AUTH_ERROR` | 上游 HTTP 错误 / 密钥无效(上游 401/403) / 返回无法解析的草稿                                                                            |
| `504`    | `AI_TIMEOUT`                                              | 请求中转 API 超时（可按配置的 `timeout_sec` + `max_retries` 重试后失败）                                                               |

---

## 四、V1 兼容接口增量字段（`server.py` & `db.py`）

1. **`GET /api/health`**：保留原有全部字段（包括 `"version": "1.0.0"` 以通过 V1 测试），新增：
   
   ```json
   {
     "status": "ok",
     "db_ok": true,
     "version": "1.0.0",
     "v2_version": "2.0.0",
     "v2_enabled": true,
     "lan_running": false,
     "today": "2026-12-14",
     "db_path": "..."
   }
   ```
2. **`GET /api/meta`**：保留全部 V1 字段，新增：
   - `"v2_version": "2.0.0"`
   - `"v2_enabled": true`
   - `"inbox_source_types": ["paper", "screenshot", "handwritten", "draft", "other"]`
   - `"inbox_source_type_labels": {"paper": "纸质题", "screenshot": "电子截图", "handwritten": "手写题", "draft": "草稿", "other": "其他"}`
   - `"inbox_statuses": ["pending", "processing", "ready", "failed", "imported"]`
   - `"inbox_status_labels": {"pending": "待整理", "processing": "AI 解析中", "ready": "草稿待确认", "failed": "解析失败", "imported": "已入错题本"}`
   - `"inbox_image_roles": ["question", "attempt", "solution", "draft", "other"]`
   - `"inbox_image_role_labels": {"question": "题干图", "attempt": "我的作答/草稿", "solution": "参考答案图", "draft": "草稿纸", "other": "其他"}`

---

## 五、桌面端局域网扫码通道接口（仅主站 `127.0.0.1` 可访问）

主站继续只监听 `127.0.0.1:18650`（或 `--host`/`--port` 指定）。点击「开启手机传题」时，后端启动一个**独立的临时局域网 HTTP 服务**，严格只绑定**用户选定的私有 IPv4 网卡**（仅允许 RFC 1918：`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`，过滤 `127.x`、`169.254.x`、`198.18.x` 代理 TUN 虚拟网卡及公网 IP）。

1. **`GET /api/v2/lan/interfaces`**
   - 响应 `200`：
     
     ```json
     {
       "interfaces": [
         {"name": "WLAN", "ip": "192.168.1.215", "recommended": true}
       ],
       "recommended_ip": "192.168.1.215"
     }
     ```
2. **`GET /api/v2/lan/status`**
   - 响应 `200`：
     
     ```json
     {
       "running": true,
       "host": "192.168.1.215",
       "port": 51234,
       "base_url": "http://192.168.1.215:51234",
       "pair_url": "http://192.168.1.215:51234/mobile.html#pair=...",
       "pair_expires_at": "2026-12-14 20:18:00",
       "pair_expires_in": 175,
       "active_devices": [
         {
           "device_id": "dev_a1b2c3d4",
           "device_name": "iPhone / Safari",
           "paired_at": "2026-12-14 20:15:30",
           "last_seen_at": "2026-12-14 20:16:10",
           "submission_count": 2
         }
       ],
       "interfaces": [{"name": "WLAN", "ip": "192.168.1.215", "recommended": true}]
     }
     ```
   - 未启动时：`running: false, host: null, port: null, base_url: null, pair_url: null, pair_expires_at: null, pair_expires_in: 0, active_devices: []`。
   - 注：若当前尚未有有效未使用配对码（已被手机扫码消耗或过期），`pair_url` 为 `null`、`pair_expires_in` 为 `0`，前端提示点击「刷新配对二维码」。
3. **`POST /api/v2/lan/start`**
   - 请求体（可选）：`{"host": "192.168.1.215", "port": 0, "pair_ttl": 180}`（`host` 默认 `recommended_ip`；`port` 默认 `0` 自动分配空闲端口；`pair_ttl` 范围 `60..600` 秒）。
   - 若传入非私有 IPv4（如公网 IP、`198.18.0.1`、`127.0.0.1`）或端口不可绑定，返回 `400 INVALID_INPUT`。
   - 响应 `200`：同 `GET /api/v2/lan/status`（保证含全新一次性 `pair_url`）。若已在同一 `host` 运行，直接刷新配对码并返回；若切换了 `host`，先关闭旧通道再启动新通道。
4. **`POST /api/v2/lan/refresh-pair`**
   - 请求体（可选）：`{"pair_ttl": 180}`。
   - 使上一张未使用的旧二维码立即失效，生成新的一次性配对码与 `pair_url`。通道未开启时返回 `400 INVALID_INPUT`。
   - 响应 `200`：同 `GET /api/v2/lan/status`。
5. **`POST /api/v2/lan/stop`**
   - 请求体：`{}`（可空）。
   - **关闭临时局域网 HTTP 监听端口，并立即作废全部配对码与所有已配对手机会话**。
   - 响应 `200`：同 `GET /api/v2/lan/status`（`running: false`）。
6. **`POST /api/v2/lan/devices/<device_id>/revoke`**
   - 请求体：`{}`（可空）。
   - 仅断开指定 `device_id` 的手机会话（不存在返回 `404 NOT_FOUND`）。
   - 响应 `200`：`{"revoked": true, "device_id": "...", "status": <最新 lan status>}`。

---

## 六、手机端独立局域网接口（仅临时 LAN 通道提供）

安全边界：

- LAN 通道**仅暴露**以下静态文件（其余全部 404，绝不暴露桌面主站与 `/api/*`）：
  `/`, `/mobile`, `/mobile.html`, `/mobile.css`, `/mobile.js`, `/math-render.js`
- 配对 URL 形如：`http://<ip>:<port>/mobile.html#pair=<pair_token>`（亦兼容 `?pair=` 查询参数）。
- 手机页面加载后：
  1. 优先从 `location.hash` 提取 `#pair=...`，**立刻调用 `history.replaceState(null, "", "/mobile.html")` 清空地址栏**，避免刷新重放导致误报失效。
  2. 将 `session_token` 缓存在当前页内存或临时 `sessionStorage`（供同标签页刷新恢复）；**不得访问桌面任何接口或存储任何密钥**。
  3. 后续所有 `/mobile-api/*` 请求携带 Header：`Authorization: Bearer <session_token>`（`<img src>` 加载上传图可用 `/mobile-api/uploads/<filename>?token=<session_token>`）。

### 接口清单

1. **`POST /mobile-api/pair`**
   - 请求体：`{"pair_token": "<token>", "device_name": "小米浏览器"}`
   - 一次性校验：成功即消耗 `pair_token`（二次使用同一码报 `401 PAIR_INVALID`；超时报 `401 PAIR_EXPIRED`）。
   - 响应 `200`：
     
     ```json
     {
       "device_id": "dev_a1b2c3d4",
       "device_name": "小米浏览器",
       "session_token": "<随机高熵令牌>",
       "expires_at": "2026-12-15 08:15:30"
     }
     ```
2. **`GET /mobile-api/session`**（需 Bearer）
   - 响应 `200`：
     
     ```json
     {
       "device_id": "dev_a1b2c3d4",
       "device_name": "小米浏览器",
       "paired_at": "...",
       "expires_at": "...",
       "subjects": ["高等数学", "线性代数", "概率论与数理统计"],
       "question_types": ["选择题", "填空题", "解答题", "证明题"],
       "source_types": ["paper", "screenshot", "handwritten", "draft", "other"],
       "source_type_labels": {"paper": "纸质题", "screenshot": "电子截图", "handwritten": "手写题", "draft": "草稿", "other": "其他"},
       "image_roles": ["question", "attempt", "solution", "draft", "other"],
       "image_role_labels": {"question": "题干图", "attempt": "我的作答/草稿", "solution": "参考答案图", "draft": "草稿纸", "other": "其他"}
     }
     ```
3. **`POST /mobile-api/uploads`**（需 Bearer）
   - 请求体与校验规则同桌面 `/api/uploads`：`{"mime_type": "image/jpeg|image/png|image/webp", "data_base64": "..."}`（最大 5MB，真实文件魔数校验）。
   - **移动端前置压缩建议（千问注意）**：手机拍照原图常为 4~12MB，超过 5MB 上限。请千问在 `mobile.js` 中对超过 2048px 或超过 2.5MB 的图片用 `<canvas>` 等比缩放到最长边 `<= 2048px`、转 `image/jpeg`（quality `0.85`）后再转 base64 上传，并在文件无法压缩或超 5MB 时给出清晰中文提示。
   - 响应 `201`：
     
     ```json
     {
       "url": "/uploads/3f2a...c9.jpg",
       "mobile_url": "/mobile-api/uploads/3f2a...c9.jpg",
       "filename": "3f2a...c9.jpg",
       "size": 182400,
       "mime_type": "image/jpeg"
     }
     ```
   - 后端会将 `filename` 绑定到当前 `device_id` 名下。
4. **`GET /mobile-api/uploads/<filename>`**（需 Bearer 或 `?token=<session_token>`）
   - 严格校验该 `<filename>` 必须由当前 `device_id` 上传（或属于当前 `device_id` 的某条收件箱提交记录），否则返回 `404 NOT_FOUND`，禁止横向越权查看他人或桌面原错题图片。
5. **`POST /mobile-api/submissions`**（需 Bearer）
   - 支持**单题多图**或**一次批量多题**：
     - 单题写法：`{"title": "可选标题", "source_type": "paper", "subject_hint": "高等数学", "note": "第3题不会辅助线", "raw_text": "", "images": [{"url": "/uploads/xxx.jpg", "caption": "正面", "role": "question"}]}`
     - 批量多题写法：`{"items": [ <单题对象1>, <单题对象2>, ... ]}`（每次 `1..20` 题；每题最多 `9` 张图；每题至少有 1 张图片或非空 `raw_text`）。
   - 安全校验：每张图片的 `url` 必须属于本 `device_id` 在本通道内上传的图片（防止枚举他人 `/uploads/...`）。
   - 响应 `201`：
     
     ```json
     {
       "batch_id": "bat_...",
       "count": 2,
       "items": [ <手机视图精简提交对象> ]
     }
     ```
6. **`GET /mobile-api/submissions`**（需 Bearer）
   - **仅返回 `origin_device_id == 当前 device_id` 的提交记录**，按 `created_at DESC, id DESC` 排序（支持 `?limit=50`）。
   - 返回对象字段（不暴露桌面对外无关数据，不返回密钥，图片额外附带 `mobile_url: "/mobile-api/uploads/<file>"`）：
     
     ```json
     {
       "items": [
         {
           "id": 12,
           "status": "ready",
           "status_label": "草稿待确认",
           "source_type": "paper",
           "source_type_label": "纸质题",
           "title": "...",
           "subject_hint": "高等数学",
           "note": "...",
           "raw_text": "...",
           "images": [{"url": "/uploads/...", "mobile_url": "/mobile-api/uploads/...", "caption": "", "role": "question"}],
           "ai_error": "",
           "ai_model_used": "gpt-4o",
           "ai_updated_at": "...",
           "ai_draft": { ... },
           "imported_mistake_ids": [23],
           "imported_mistakes_analysis": [
             {
               "id": 23,
               "title": "...",
               "subject": "高等数学",
               "chapter": "一元函数积分学",
               "question_type": "解答题",
               "stem": "...",
               "wrong_attempt": "...",
               "solution": "...",
               "key_takeaway": "...",
               "error_tags": ["概念不清"]
             }
           ],
           "created_at": "...",
           "updated_at": "..."
         }
       ],
       "count": 1
     }
     ```
   - 说明：手机端可在「我的提交」中直观看到状态流转（待整理 → AI 解析中 → 草稿待确认 / 解析失败 → 已入错题本），并在状态为 `ready` 或 `imported` 时直接查看题目、推导解析、答案、关键结论与变式/疑点（调用 `/math-render.js` 的 `renderMathHtml` 安全渲染 LaTeX 公式）。
7. **`GET /mobile-api/submissions/<id>`**（需 Bearer）
   - 仅当该提交属于当前 `device_id` 时返回 `200 {"item": <同上完整手机提交对象>}`；他人提交一律返回 `404 NOT_FOUND`。

---

## 七、桌面端收件箱接口（`/api/v2/inbox*`，仅本机可访问）

### 1. 收件箱核心数据结构（`InboxItem`）

```json
{
  "id": 1,
  "batch_id": "",
  "origin": "mobile",
  "origin_device_id": "dev_a1b2c3d4",
  "origin_device_name": "iPhone / Safari",
  "source_type": "paper",
  "source_type_label": "纸质题",
  "title": "极坐标换元积分错题",
  "subject_hint": "高等数学",
  "note": "极角上下限总是定错",
  "raw_text": "",
  "images": [
    {"url": "/uploads/3f2a...c9.jpg", "caption": "题干", "role": "question"},
    {"url": "/uploads/9a10...b1.jpg", "caption": "草稿演算", "role": "draft"}
  ],
  "status": "ready",
  "status_label": "草稿待确认",
  "ai_draft": {
    "version": 2,
    "mode": "single",
    "summary": "共整理出 1 道高等数学解答题",
    "questions": [
      {
        "title": "二重积分极坐标积分限确定",
        "subject": "高等数学",
        "chapter": "二重积分",
        "question_type": "解答题",
        "source": "手机扫码传题",
        "difficulty": 4,
        "stem": "计算二重积分 $$\\iint_D (x^2+y^2)\\,dx\\,dy$$，其中 $D: x^2+y^2 \\le 2x, y \\ge 0$。",
        "wrong_attempt": "草稿中将 $\\theta$ 范围误写为 $[0, \\pi]$。",
        "error_analysis": "圆 $x^2+y^2=2x$ 位于右半平面，结合 $y \\ge 0$ 只在第一象限，极角上界应为 $\\frac{\\pi}{2}$。",
        "error_tags": ["审题遗漏", "概念不清"],
        "derivation": "1. 画出区域 $D$，圆心 $(1,0)$ 半径 $1$；\n2. 由 $r \\le 2\\cos\\theta$ 与 $y \\ge 0$ 得 $0 \\le \\theta \\le \\frac{\\pi}{2}$。",
        "final_answer": "$$\\frac{3\\pi}{4}$$",
        "solution": "化为极坐标得...",
        "key_takeaway": "偏心圆在第一象限时 $0 \\le \\theta \\le \\frac{\\pi}{2}$，$r$ 上限用边界方程反解。",
        "variants": ["若改为 $x^2+y^2 \\le 2y, x \\ge 0$，则角度仍为 $[0, \\frac{\\pi}{2}]$ 但 $r \\le 2\\sin\\theta$。"],
        "doubts": ["草稿右上角系数未辨清是否为 $2$，请人工核对原图。"],
        "confidence": "high",
        "image_indices": [0, 1]
      }
    ]
  },
  "ai_error": "",
  "ai_model_used": "gpt-4o",
  "ai_attempts": 1,
  "ai_updated_at": "2026-12-14 20:20:05",
  "imported_mistake_ids": [],
  "created_at": "2026-12-14 20:16:00",
  "updated_at": "2026-12-14 20:20:05"
}
```

注：

- `variants` 与 `doubts` 在后端存储中支持字符串数组（推荐）或换行字符串，后端统一规范化为数组并在编辑/入库时兼容字符串或数组输入。
- `ai_draft` 中的每道题均对应「拆分后的一道待确认错题草稿」（一张图含多题时可拆为多个 `questions[i]`，单题多图时合并为 1 个 `questions[0]`）。

### 2. 收件箱 API 清单

1. **`GET /api/v2/inbox`**
   - 查询参数：`status`（`pending|processing|ready|failed|imported`）、`origin`（`desktop|mobile`）、`source_type`、`q`、`page`（默认 1）、`page_size`（默认 20，最大 100）。
   - 响应 `200`：
     
     ```json
     {
       "items": [ <InboxItem>, ... ],
       "total": 10,
       "page": 1,
       "page_size": 20,
       "counts": {
         "total": 10,
         "by_status": {"pending": 3, "processing": 0, "ready": 4, "failed": 1, "imported": 2},
         "pending_badge": 8
       }
     }
     ```
   - 说明：`pending_badge = pending + processing + ready + failed`（未归档进错题本的待处理角标数）。
2. **`POST /api/v2/inbox`**（桌面手动直接录入单条待整理素材）
   - 请求体：`{"title": "", "source_type": "screenshot", "subject_hint": "高等数学", "note": "", "raw_text": "", "images": [{"url": "/uploads/...", "caption": "", "role": "question"}], "ai_draft": null}`
   - 校验：至少 1 张图或非空 `raw_text`；最多 9 张图；所有 `images[].url` 必须符合 `/uploads/<32hex>.(png|jpg|webp)`。
   - 响应 `201`：`{"item": <InboxItem>}`（不触发任何 AI）。
3. **`POST /api/v2/inbox/batch`**（桌面一次性多题批量录入）
   - 请求体：`{"items": [ <同单条>, ... ]}`（`1..20` 条）。
   - 原子事务创建，**不触发 AI**。
   - 响应 `201`：`{"batch_id": "bat_...", "count": 3, "items": [ <InboxItem>, ... ]}`。
4. **`GET /api/v2/inbox/<id>`**
   - 响应 `200`：`{"item": <InboxItem>, "imported_mistakes": [ <如已入库则附带对应错题摘要> ]}`。
5. **`PATCH /api/v2/inbox/<id>`**
   - 允许局部编辑：`title`、`source_type`、`subject_hint`、`note`、`raw_text`、`images`、`ai_draft`（前端在确认前对 AI 草稿任意增删题目、修改 LaTeX 题干/错解/解析/标签/推导/答案/变式/疑点后可保存草稿）、`status`（仅允许手动在 `pending` / `ready` 间切换）。
   - 响应 `200`：`{"item": <InboxItem>}`。
6. **`DELETE /api/v2/inbox/<id>`**
   - 删除收件箱记录（不会删除已导入 `mistakes` 的错题本数据，也不删除物理上传文件以免误伤已入库错题）。
   - 响应 `200`：`{"deleted": true, "id": 1}`。
7. **`POST /api/v2/inbox/<id>/ai-analyze`**（单条显式触发 AI 中转识别/拆题/解析）
   - 请求体（可空 `{}`）：
     
     ```json
     {
       "mode": "auto",
       "use_reasoning": null,
       "extra_instruction": ""
     }
     ```
     - `mode`: `"auto"`（默认，由视觉模型自动判断单题或多图单题 vs 多题拆分）、`"single"`（强制按单题合并处理）、`"split"`（多题拆分）。
     - `use_reasoning`: `null` 跟随配置 `use_reasoning_model`；`true`/`false` 可单次覆盖。
     - `extra_instruction`: 可选临时补充要求（如“重点看手写批注”“输出数二范围知识点”），最多 1000 字。
   - 前置检查：未配置 `base_url` / `vision_model` / API 密钥、或 `enabled == false` 时报 `400 INVALID_INPUT`（不计数）；达到 `daily_call_limit` 时报 `429 AI_RATE_LIMIT`。
   - **不会写入 `mistakes`**，仅写 `ai_draft` 并把 `status` 设为 `"ready"`；失败时记录 `ai_error` 并把 `status` 设为 `"failed"`。
   - 响应 `200`：`{"item": <InboxItem>, "usage": <UsageLogEntry>}`。
8. **`POST /api/v2/inbox/ai-analyze-batch`**（勾选批量显式触发 AI）
   - 请求体：`{"ids": [1, 2, 3], "mode": "auto", "use_reasoning": null, "extra_instruction": ""}`（`ids` 去重 `1..20` 个正整数）。
   - 按顺序逐条执行，**单条失败不中断其余**；若中途触及 `daily_call_limit`，剩余条目标记 `skipped_limit` 且不外发请求。
   - 响应 `200`：
     
     ```json
     {
       "results": [
         {"id": 1, "ok": true, "item": <InboxItem>},
         {"id": 2, "ok": false, "error_code": "AI_TIMEOUT", "error_message": "...", "item": <InboxItem>}
       ],
       "succeeded": 1,
       "failed": 1,
       "skipped_limit": 0
     }
     ```
9. **`POST /api/v2/inbox/<id>/confirm`**（**唯一入错题本入口：人工确认入库**）
   - 请求体（全部可选，若不传 `questions` 则使用当前保存的 `ai_draft.questions`；**推荐前端始终把用户在编辑表单里最终核对过的数组作为 `questions` 显式传入**）：
     
     ```json
     {
       "questions": [
         {
           "title": "...",
           "subject": "高等数学",
           "chapter": "二重积分",
           "question_type": "解答题",
           "source": "2024模拟卷 第17题",
           "difficulty": 4,
           "stem": "...",
           "wrong_attempt": "...",
           "error_analysis": "...",
           "derivation": "...",
           "final_answer": "...",
           "solution": "...",
           "key_takeaway": "...",
           "variants": ["..."],
           "doubts": ["..."],
           "error_tags": ["计算失误"],
           "images": [{"url": "/uploads/...", "caption": "..."}],
           "image_indices": [0],
           "is_starred": false,
           "next_review_date": null
         }
       ],
       "review_immediately": false,
       "attach_source_images": true
     }
     ```
   - 后端规则：
     - 支持 1 条素材拆出 1~20 道错题，**单个事务原子插入 V1 `mistakes` 表**，任一道题校验失败整批回滚返回 `400`。
     - 若某道题未显式传 `solution` **或仅传了简短的 `solution`**，后端会按去重合并规则自动将非重复的 `error_analysis`（【错因剖析】）+ `derivation`（【分步推导】）+ `final_answer`（【参考答案】）+ `variants`（【同类变式】）+ `doubts`（【待人工核对疑点】）追加保留进最终入库的 `mistakes.solution`，绝不因已有简短解析而丢弃推导、错因、答案、变式或疑点。
     - 若某道题未显式传 `images` 且 `attach_source_images !== false`：若提供 `image_indices` 则按索引提取收件箱原图，否则继承收件箱全部原图（`role` 自动转为 `caption` 后缀）。
     - 若某道题未传 `error_tags` 但草稿中有 `error_analysis` 推断不出，默认 `[]`。
     - 入库成功后将收件箱 `status` 设为 `"imported"`，记录 `imported_mistake_ids`。允许前端支持从 `ready`/`pending`/`failed`（手动填好 `questions`）确认入库；已 `imported` 状态重复确认时返回 `400 INVALID_INPUT`（避免重复入库）。
   - 响应 `201`：`{"inbox_item": <InboxItem>, "mistakes": [ <V1 Mistake 对象>, ... ]}`。

---

## 八、AI 中转 API 配置、测试与用量接口（`/api/v2/ai/*`，仅本机可访问）

1. **`GET /api/v2/ai/config`**
   - 响应 `200`：
     
     ```json
     {
       "config": {
         "enabled": false,
         "base_url": "",
         "vision_model": "",
         "reasoning_model": "",
         "use_reasoning_model": false,
         "timeout_sec": 60,
         "max_retries": 1,
         "daily_call_limit": 50,
         "custom_prompt": "",
         "updated_at": "2026-12-14 20:10:00"
       },
       "has_api_key": false,
       "api_key_masked": "",
       "key_bound_origin": "",
       "key_matches_base_url": true,
       "secret_backend": "windows_dpapi",
       "dpapi_available": true,
       "usage": {
         "today_calls": 0,
         "today_test_calls": 0,
         "today_analyze_calls": 0,
         "today_success": 0,
         "today_failed": 0,
         "today_tokens": 0,
         "daily_call_limit": 50,
         "remaining_today": 50,
         "total_calls": 0,
         "total_tokens": 0
       }
     }
     ```
2. **`PUT /api/v2/ai/config`**
   - 请求体（均为可选，局部或全量提交）：
     
     ```json
     {
       "enabled": true,
       "base_url": "https://api.example.com/v1",
       "vision_model": "gpt-4o",
       "reasoning_model": "deepseek-reasoner",
       "use_reasoning_model": false,
       "timeout_sec": 60,
       "max_retries": 1,
       "daily_call_limit": 50,
       "custom_prompt": "",
       "api_key": "sk-...",
       "clear_api_key": false
     }
     ```
   - 校验：`base_url` 仅允许空或 `http://` / `https://`；`timeout_sec` `5..300`；`max_retries` `0..3`；`daily_call_limit` `0..5000`（`0` 表示不限制）。
   - `api_key` 非空字符串时写入 Windows DPAPI 加密文件 `data/ai_secret.dpapi`，**并与当前 `base_url` 归一化来源主机（`scheme://host[:port]`）强绑定**（**绝不写入 SQLite、日志或备份 JSON**）；不传或空字符串仅在「新 `base_url` 与已存密钥 `key_bound_origin` 相同」时保留原密钥；**若更换为不同来源主机却未提供新 `api_key`（且未传 `clear_api_key: true`），后端返回 `400 KEY_REENTRY_REQUIRED`，严禁将旧来源密钥转带到新来源**；`clear_api_key: true` 则删除密钥文件。
   - **备份恢复不改变密钥所属来源**：导入备份恢复 `ai_settings.base_url` 后，原 `ai_secret.dpapi` 中的 `key_bound_origin` 保持不变；若恢复后的 `base_url` 来源主机与 `key_bound_origin` 不一致，则 `key_matches_base_url` 为 `false`，测试或解析该来源前必须重填对应 API 密钥（否则返回 `400 KEY_REENTRY_REQUIRED`）。
   - **保存不触发任何网络请求**。
   - 响应 `200`：同 `GET /api/v2/ai/config`。
3. **`POST /api/v2/ai/test`**
   - 请求体（可空 `{}`；允许附带未保存的表单字段 `base_url` / `vision_model` / `reasoning_model` / `use_reasoning_model` / `timeout_sec` / `api_key` / `test_reasoning` 做即时测试）：
     
     ```json
     {
       "test_reasoning": false
     }
     ```
   - 只能由用户点击明确触发。**若请求中覆盖了与已存密钥 `key_bound_origin` 不同的 `base_url` 但未同时提供新 `api_key`，后端直接拒绝并返回 `400 KEY_REENTRY_REQUIRED`，绝不向第三方来源发出已存密钥**。
   - 发送极简文本探活（或当 `test_reasoning` 与推理模型同时提供时依次测视觉模型与推理模型），**每次测试调用必记录 `action="test"` 到 `ai_usage_logs` 并计入用量可见（`usage.today_calls` / `usage.today_test_calls` 与 `recent` 明细）**；`test` 不受 `enabled=false` 阻拦，方便用户启用前先测试连通性，但必须有合法 `base_url`、`vision_model` 和对应来源密钥。
   - 响应 `200`：
     
     ```json
     {
       "ok": true,
       "latency_ms": 420,
       "model": "gpt-4o",
       "reply_preview": "OK",
       "reasoning_test": null,
       "usage": <最新 usage 汇总>
     }
     ```
   - 连接/鉴权/超时/上游错误直接返回对应 `400/401/429/502/504` 与脱敏中文错误提示（绝不含明文 API Key）。
4. **`GET /api/v2/ai/usage?days=7`**（`days` 支持 `1..90`）
   - 响应 `200`：`{"summary": <同上 usage>, "recent": [ <最近 50 条调用明细（id, action, inbox_item_id, model, status, latency_ms, prompt_tokens, completion_tokens, total_tokens, error_code, error_message, created_at）> ]}`。

---

## 九、千问前端实现详细指令

### A. 桌面端新增视图与接入（`web/index.html`、`web/api.js`、`web/app.js`、`web/v2.js`、`web/v2.css`）

1. **`web/api.js`**：在 `api` 对象上按同名规范增补 V2 方法（`lanInterfaces`, `lanStatus`, `lanStart`, `lanRefreshPair`, `lanStop`, `lanRevokeDevice`, `listInbox`, `createInbox`, `batchInbox`, `getInbox`, `updateInbox`, `deleteInbox`, `aiAnalyzeInbox`, `aiAnalyzeInboxBatch`, `confirmInbox`, `getAiConfig`, `updateAiConfig`, `testAiConfig`, `getAiUsage`）。
2. **「错题收件箱」视图（`#view-inbox`）**：
   - **顶部工具栏**：
     - 局域网扫码状态胶囊 + 「开启手机传题 / 查看二维码」按钮（弹出/展开扫码卡片：网卡 IP 下拉选择来自 `/api/v2/lan/interfaces`、开启/关闭通道、刷新配对码、用 `window.qrcode(0, 'M')` 生成矢量二维码、显示 `pair_url`、剩余倒计时、当前已配对设备列表与单台「断开」按钮、一键「全部断开并关闭通道」）。
     - 「+ 桌面新增 / 批量传题」按钮：支持多图选择 + `Ctrl+V` 粘贴多张图片、图片角色标注（题干图/作答草稿/参考答案/草稿纸）、来源类型（纸质题/电子截图/手写题/草稿）、题目备注；支持一次切换为「批量多题（多张卡一次提交到 `/api/v2/inbox/batch`）」。
     - 勾选多选框 + 「批量 AI 整理解析」按钮（明确提示将调用配置的视觉/推理模型并消耗今日额度）。
   - **筛选与列表**：状态页签（全部 / 待整理 / 草稿待确认 / 解析失败 / 已入错题本）、来源过滤、关键词搜索、分页；每张卡片展示缩略图张数、来源、设备来源、备注、AI 状态徽章与「AI 整理」「查看/核对入库」「删除」按钮。
   - **收件箱详情与入库核对抽屉/弹窗**：
     - 左侧：原图多图画廊（支持点击放大灯箱与角色显示）+ 素材备注/原文字编辑。
     - 右侧：**「触发 AI 识别与解析」按钮**（可选模式：自动判断 / 单题合并 / 多题拆分、可选本次是否启用双阶段推理模型、附加指令输入）→ 清晰展示错误（含重试按钮）或渲染 **AI 整理草稿列表**（支持 1 题或多题拆分后的标签卡/折叠卡）。
     - 每道草稿题均可**自由人工编辑**全部字段：`title`、`subject`、`chapter`（联动考纲）、`question_type`、`source`、`difficulty`、`stem`（实时公式预览 + 快捷符号）、`wrong_attempt`、`error_analysis`、`error_tags`、`derivation`、`final_answer`、`solution`、`key_takeaway`、`variants`、`doubts`、`image_indices`；也可手动「+ 新增拆分子题」或删除多余拆分子题，无需 AI 时也可手填后直接入库。
     - 底部**唯一主按钮：「确认加入错题本」**（可选勾选「今天立即加入待复习队列」），提交 `POST /api/v2/inbox/:id/confirm`，成功后 Toast 提示并刷新 V1 错题本角标与总览。
3. **「AI 中转设置与用量」面板（放在 `view-progress` 或独立区域）**：
   - 开关「允许人工触发 AI 中转整理」、接口地址（placeholder 通过 `v2.js` 设置，**不可写进 `index.html`**）、API 密钥输入框（留空表示保留已加密密钥；展示 `Windows DPAPI 已加密保存` 与脱敏掩码；提供「清空密钥」按钮）、视觉模型名、推理模型名 + 「启用推理模型二段深化」开关、超时时间、重试次数、每日调用上限、自定义附加系统提示词。
   - 按钮：「保存设置」「测试连接」（可勾测推理模型）、「查看近期调用与 Token 用量」。

### B. 手机端独立网页（`web/mobile.html`、`web/mobile.css`、`web/mobile.js`）

- 移动端竖屏优先，大触控按钮（`>= 44px`），不依赖主站 CSS/JS，仅可按需引入 `/math-render.js` 渲染数学公式解析。
- 流程清晰三步：
  1. **扫码自动配对**：解析 `#pair=<token>` 并立即 `history.replaceState` 脱敏 → 调用 `POST /mobile-api/pair` → 成功进入传题主页；失败（过期/已用/电脑关闭）显示清晰中文提示，禁止静默假成功。
  2. **拍照 / 相册多图 & 批量多题提交**：
     - 支持 `<input type="file" accept="image/*" capture="environment" multiple>` 拍照或相册多选，也支持分图角色（题干/草稿/答案）。
     - 用 `<canvas>` 客户端压缩大图（控制尺寸与 JPEG 质量）后调用 `POST /mobile-api/uploads`。
     - 支持「同一题多图」添加，也支持「+ 暂存这题继续拍下一题」队列，一次「全部发送到电脑」（`POST /mobile-api/submissions` batch）。
  3. **我的提交与解析查看**：
     - 展示**仅本设备提交**的列表与手动刷新/轻量轮询按钮（例如点击刷新，仅查看当前状态和解析结果）；状态为 `草稿待确认` 或 `已入错题本` 时可展开看题干、推导过程、答案、错因、关键结论与变式/疑点（调用 `renderMathHtml` 安全渲染 LaTeX，不调用任何 AI 接口）。
