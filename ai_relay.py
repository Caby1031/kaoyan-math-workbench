"""OpenAI 兼容中转 API 接入层（仅使用 Python 标准库）。

核心安全与工程约束：
1. 仅由用户点击「测试连接」「AI 整理解析」或「批量 AI 解析」明确触发，绝不自动外发；
2. 密钥通过 ``dpapi_store`` 经 Windows DPAPI 读取，并强绑定来源主机（scheme://host[:port]），
   禁止向不同来源自动转带旧密钥；日志、错误和数据库绝不保存明文密钥；
3. 原生支持视觉模型直出，或「视觉识别 → 推理模型（如 DeepSeek-R1）深化推导」两段流水线；
4. 保留 LaTeX 公式（含自动修复未转义反斜杠 JSON）、错因、分步推导、答案、变式拓展与人工疑点。
"""

from __future__ import annotations

import base64
import json
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import db
import dpapi_store

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)
_BACKSLASH_ESCAPE_RE = re.compile(r'\\(.)')
_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_VALID_JSON_SINGLE_ESCAPES = frozenset(('"', "\\", "/"))
_LATEX_WORD_AFTER_JSON_SHORT = re.compile(
    r'^(?:'
    r'(?:frac|forall|floor|flat|frown)'
    r'|(?:begin|beta|bar|binom|bmod|bot|big[lr]?|Big[lr]?|bigg[lr]?|Bigg[lr]?|boldsymbol|bf|bullet|bowtie)'
    r'|(?:rightarrow|Rightarrow|right|rho|rangle|rceil|rfloor|rvert|rVert|rm|ref)'
    r'|(?:textbf|textit|textrm|text|theta|Theta|times|tilde|tau|tanh|tan|therefore|tfrac|triangle|top|to)'
    r'|(?:nabla|neq|ne|nu|notin|natural|neg|nmid|newline)'
    r')(?![A-Za-z])'
    r'|^not(?=[=\\<>\s])'
)

_SYSTEM_PROMPT_VISION = """你是考研数学错题整理专家。请仔细识别用户上传的考研数学题目图片（可能含纸质题、电子截图、手写笔记或演算草稿）和备注文字。
要求：
1. 严格输出合法 JSON 对象，不要包含 JSON 之外的任何说明文字或 Markdown 解释；所有数学公式使用 $...$ 或 $$...$$，且 JSON 字符串内部反斜杠请规范写成 \\\\（例如 \\\\frac{1}{2}）。
2. 如果图片是「一题多图」（题干 + 草稿/答案），请合并为 1 个错题对象，并在 image_indices 标明关联图片序号（从 0 开始）。如果是「一图多题」，请按题拆分为多个对象，并在 image_indices 标明所属图片序号。
3. 科目 subject 仅限：高等数学、线性代数、概率论与数理统计；question_type 仅限：选择题、填空题、解答题、证明题；difficulty 为 1~5 整数。
4. 尽量填写完整的错因标签 error_tags（可选如：概念不清、计算失误、思路卡壳、公式记错、审题遗漏、方法不熟、时间不够）。
5. 必须完整给出：题干 stem、用户错解/卡点 wrong_attempt、错因分析 error_analysis、分步推导 derivation、最终答案 final_answer、核心结论 key_takeaway、变式拓展 variants（字符串数组）、待人工核对疑点 doubts（看不清或待核对之处请如实列出，字符串数组）。

输出 JSON 结构：
{
  "version": 2,
  "mode": "single",
  "summary": "一句话总结识别与拆题结果",
  "questions": [
    {
      "title": "不超过40字的题目标题",
      "subject": "高等数学",
      "chapter": "对应考纲章节名",
      "question_type": "解答题",
      "source": "来源（无则留空）",
      "difficulty": 3,
      "stem": "完整题干（含 LaTeX）",
      "wrong_attempt": "草稿/错解还原",
      "error_analysis": "错因剖析",
      "error_tags": ["计算失误"],
      "derivation": "清晰分步推导（含 LaTeX）",
      "final_answer": "最终答案（含 LaTeX）",
      "key_takeaway": "一句话考前复盘核心结论",
      "variants": ["变式思考 1"],
      "doubts": ["待人工核对之处（无则空数组）"],
      "confidence": "high",
      "image_indices": [0]
    }
  ]
}"""

_SYSTEM_PROMPT_REASONING = """你是考研数学推理与审校专家。下面是视觉模型从图片中初步提取的错题 JSON 草稿以及用户原始备注。
请在保留原题目识别信息、全部 LaTeX 公式和 image_indices 的前提下：
1. 仔细复核数学推导每一步是否严谨、结论与计算结果是否准确；
2. 补强 error_analysis（错因剖析）、derivation（分步推导）、final_answer（参考答案）、key_takeaway（核心结论）、variants（1~2条举一反三变式）和 doubts（若题干条件可能有歧义/字迹存疑则保留或补充，无误可精简）；
3. 严格输出与输入相同格式的合法 JSON 对象，禁止输出思考过程以外的非 JSON 前后缀文本。"""


class RelayError(Exception):
    """中转 API 调用或解析失败。"""

    def __init__(self, code: str, message: str, http_status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def normalize_chat_url(base_url: str) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        raise RelayError("INVALID_INPUT", "请先填写中转接口地址（base_url）", 400)
    try:
        dpapi_store.normalize_origin(raw)
    except ValueError as exc:
        raise RelayError("INVALID_INPUT", str(exc), 400) from exc
    trimmed = raw.rstrip("/")
    if trimmed.endswith("/chat/completions"):
        return trimmed
    return f"{trimmed}/chat/completions"


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _open_request(req: urllib.request.Request, timeout_sec: float):
    # 本地 mock 回环请求绕过系统代理，避免被 Clash/Mihomo 等本地代理拦截
    if _is_loopback_url(req.full_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout_sec)
    return urllib.request.urlopen(req, timeout=timeout_sec)


def _extract_http_error_detail(raw_bytes: bytes, api_key: str) -> str:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                return dpapi_store.scrub_secret(str(err["message"])[:240], api_key)
            if parsed.get("message"):
                return dpapi_store.scrub_secret(str(parsed["message"])[:240], api_key)
    except ValueError:
        pass
    return dpapi_store.scrub_secret(text[:240], api_key)


def _post_chat_completions(
    url: str,
    api_key: str,
    payload: Dict[str, Any],
    *,
    timeout_sec: int,
    max_retries: int,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = max(0, min(int(max_retries), 3)) + 1
    last_err: Optional[RelayError] = None

    for attempt in range(attempts):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
        )
        t0 = time.monotonic()
        try:
            with _open_request(req, timeout_sec=float(timeout_sec)) as resp:
                resp_bytes = resp.read()
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                try:
                    data = json.loads(resp_bytes.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise RelayError("AI_INVALID_JSON", "中转服务返回的响应不是合法 JSON", 502) from exc
                if not isinstance(data, dict):
                    raise RelayError("AI_INVALID_JSON", "中转服务返回结构异常（应为 JSON 对象）", 502)
                return {"data": data, "latency_ms": elapsed_ms}
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            err_body = exc.read() if hasattr(exc, "read") else b""
            detail = _extract_http_error_detail(err_body, api_key)
            suffix = f"：{detail}" if detail else ""
            if code in (401, 403):
                raise RelayError("AI_AUTH_ERROR", f"中转接口鉴权失败（HTTP {code}），请检查 API 密钥是否有效{suffix}", 502) from exc
            if code == 429:
                last_err = RelayError("AI_UPSTREAM_RATE_LIMIT", f"中转接口限流（HTTP 429）{suffix}", 429)
            elif code in _TRANSIENT_HTTP_CODES:
                last_err = RelayError("AI_UPSTREAM_ERROR", f"中转服务暂时不可用（HTTP {code}）{suffix}", 502)
            elif code == 404:
                raise RelayError("AI_UPSTREAM_ERROR", f"中转接口地址或模型不存在（HTTP 404）{suffix}", 502) from exc
            else:
                raise RelayError("AI_UPSTREAM_ERROR", f"中转接口请求被拒绝（HTTP {code}）{suffix}", 502) from exc
        except (socket.timeout, TimeoutError) as exc:
            last_err = RelayError("AI_TIMEOUT", f"请求中转服务超时（超过 {timeout_sec} 秒）", 504)
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                last_err = RelayError("AI_TIMEOUT", f"请求中转服务超时（超过 {timeout_sec} 秒）", 504)
            else:
                clean_reason = dpapi_store.scrub_secret(str(reason), api_key)
                last_err = RelayError("AI_UPSTREAM_ERROR", f"无法连接到中转服务：{clean_reason}", 502)
        except OSError as exc:
            clean_msg = dpapi_store.scrub_secret(str(exc), api_key)
            last_err = RelayError("AI_UPSTREAM_ERROR", f"中转网络通信异常：{clean_msg}", 502)

        if attempt + 1 < attempts:
            try:
                sleep_fn(min(1.0 * (attempt + 1), 2.0))
            except Exception:
                pass
        else:
            assert last_err is not None
            raise last_err

    assert last_err is not None
    raise last_err


def _extract_choice_text(data: Dict[str, Any]) -> Tuple[str, Dict[str, int]]:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RelayError("AI_INVALID_JSON", "中转服务未返回 choices 结果", 502)
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        text_parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text_parts.append(str(part.get("text") or ""))
        content = "\n".join(text_parts)
    text = str(content or "").strip()
    if not text and msg.get("reasoning_content"):
        text = str(msg.get("reasoning_content") or "").strip()
    usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    prompt_t = max(0, int(usage_raw.get("prompt_tokens") or 0))
    comp_t = max(0, int(usage_raw.get("completion_tokens") or 0))
    total_t = max(0, int(usage_raw.get("total_tokens") or (prompt_t + comp_t)))
    return text, {
        "prompt_tokens": prompt_t,
        "completion_tokens": comp_t,
        "total_tokens": total_t,
    }


def _extract_json_object_slice(text: str) -> str:
    cleaned = _THINK_RE.sub("", str(text or "")).strip()
    fence = _FENCE_RE.search(cleaned)
    if fence:
        return fence.group(1).strip()
    start = cleaned.find("{")
    if start < 0:
        raise RelayError("AI_INVALID_JSON", "模型返回中未找到 JSON 对象", 502)
    in_str = False
    escaped = False
    depth = 0
    for idx in range(start, len(cleaned)):
        ch = cleaned[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return cleaned[start : idx + 1]
    return cleaned[start:]


def _repair_latex_backslashes_in_json(candidate: str) -> str:
    """在 JSON 字符串字面量内修复未双写转义的 LaTeX 反斜杠，如 \\frac/\\theta/\\text。"""
    out: List[str] = []
    i = 0
    n = len(candidate)
    in_str = False
    while i < n:
        ch = candidate[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue

        if ch == '"':
            out.append(ch)
            in_str = False
            i += 1
            continue

        if ch != "\\":
            out.append(ch)
            i += 1
            continue

        # 处于字符串内且遇到反斜杠
        if i + 1 >= n:
            out.append("\\\\")
            i += 1
            continue

        nxt = candidate[i + 1]
        if nxt == "\\":
            # 已经是双反斜杠，保留并前移两位；但注意 \\\alpha 等奇数反斜杠会自动进入下轮
            out.append("\\\\")
            i += 2
            continue
        if nxt in _VALID_JSON_SINGLE_ESCAPES:
            out.append("\\" + nxt)
            i += 2
            continue
        if nxt == "u":
            hex_part = candidate[i + 2 : i + 6]
            if len(hex_part) == 4 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                out.append("\\u" + hex_part)
                i += 6
            else:
                out.append("\\\\u")
                i += 2
            continue
        if nxt in ("n", "r", "t", "f", "b"):
            # 检查是否是 \frac / \theta / \text / \times / \to / \tau / \bar / \begin / \beta / \rightarrow / \rho 等 LaTeX 词
            tail = candidate[i + 1 : i + 20]
            if nxt in ("f", "t", "b", "r", "n") and _LATEX_WORD_AFTER_JSON_SHORT.match(tail):
                out.append("\\\\" + nxt)
            else:
                out.append("\\" + nxt)
            i += 2
            continue
        # 其余任意非标准 JSON 转义字符（如 \a \c \d \l \p \s \x \S \{ \}）全部补全为双反斜杠
        out.append("\\\\" + nxt)
        i += 2

    return "".join(out)


def parse_json_with_latex_repair(raw_text: str) -> Dict[str, Any]:
    snippet = _extract_json_object_slice(raw_text)
    repaired = _repair_latex_backslashes_in_json(snippet)
    try:
        parsed = json.loads(repaired)
    except ValueError:
        try:
            parsed = json.loads(snippet)
        except ValueError as exc:
            raise RelayError("AI_INVALID_JSON", f"模型返回的 JSON 无法解析：{exc}", 502) from exc
    if not isinstance(parsed, dict):
        raise RelayError("AI_INVALID_JSON", "模型返回最外层必须是 JSON 对象", 502)
    return parsed


def _encode_image_data_url(ctx: Any, img_entry: Dict[str, Any]) -> str:
    url = str(img_entry.get("url") or "").strip()
    if not db.UPLOAD_URL_RE.match(url):
        raise RelayError("INVALID_INPUT", "收件箱包含非法图片路径", 400)
    filename = url.split("/")[-1]
    uploads_dir = Path(ctx.uploads_dir).resolve()
    target = (uploads_dir / filename).resolve()
    try:
        target.relative_to(uploads_dir)
    except ValueError as exc:
        raise RelayError("INVALID_INPUT", "图片路径越界", 400) from exc
    if not target.is_file():
        raise RelayError("NOT_FOUND", f"找不到原图文件 {filename}，无法发送给视觉模型", 404)
    ext = target.suffix.lower().lstrip(".")
    mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(ext, "image/png")
    encoded = base64.b64encode(target.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _build_vision_messages(
    ctx: Any,
    item: Dict[str, Any],
    *,
    mode: str,
    extra_instruction: str,
    custom_prompt: str,
) -> List[Dict[str, Any]]:
    meta = db.get_meta(ctx.db_path)
    syllabus_hint = "；".join(
        f"{subj}：{'、'.join(chaps)}" for subj, chaps in (meta.get("chapters_by_subject") or {}).items()
    )
    sys_parts = [_SYSTEM_PROMPT_VISION, f"可选章节目录参考：{syllabus_hint}"]
    if custom_prompt:
        sys_parts.append(f"用户自定义整理偏好：{custom_prompt}")

    mode_desc = {
        "auto": "自动判断：单题多图则合并为一题，若一张或多张图含明显分开的多道题则拆分为多个对象。",
        "single": "强制按单题处理：把全部图片与文本整理合并为 1 道错题。",
        "split": "多题拆分模式：仔细找出每道独立错题并拆分成多个对象，标明各自 image_indices。",
    }.get(mode, "自动判断单题或多题拆分。")

    user_content: List[Dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"解析模式：{mode_desc}\n"
                f"素材来源类型：{item.get('source_type_label') or item.get('source_type')}\n"
                f"用户科目提示：{item.get('subject_hint') or '未指定'}\n"
                f"素材标题：{item.get('title') or ''}\n"
                f"用户备注：{item.get('note') or '无'}\n"
                f"补充文本：{item.get('raw_text') or '无'}\n"
                f"附加要求：{extra_instruction or '无'}"
            ),
        }
    ]
    for idx, img in enumerate(item.get("images") or []):
        role_label = db.INBOX_IMAGE_ROLE_LABELS.get(str(img.get("role") or ""), "图片")
        cap = str(img.get("caption") or "").strip()
        user_content.append({
            "type": "text",
            "text": f"[图片 #{idx}] 角色：{role_label}" + (f"，图注：{cap}" if cap else ""),
        })
        user_content.append({
            "type": "image_url",
            "image_url": {"url": _encode_image_data_url(ctx, img)},
        })

    return [
        {"role": "system", "content": "\n\n".join(sys_parts)},
        {"role": "user", "content": user_content},
    ]


def _resolve_api_key_for_url(ctx: Any, base_url: str, override_key: Optional[str] = None) -> str:
    explicit = str(override_key or "").strip()
    if explicit:
        return explicit
    try:
        saved = dpapi_store.load_secret_for_url(ctx.secret_path, base_url)
    except dpapi_store.SecretOriginMismatchError as exc:
        raise RelayError("KEY_REENTRY_REQUIRED", str(exc), 400) from exc
    except dpapi_store.SecretStoreError as exc:
        raise RelayError("SECRET_STORE_ERROR", str(exc), 500) from exc
    if not saved:
        raise RelayError("INVALID_INPUT", "尚未配置当前来源的 API 密钥，请先填写并保存或传入密钥", 400)
    return saved


def test_connection(
    ctx: Any,
    overrides: Optional[Dict[str, Any]] = None,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """显式测试中转连通性，必计入 ai_usage_logs（action='test'）。"""
    ov = overrides if isinstance(overrides, dict) else {}
    saved = db.get_ai_settings(ctx.db_path)

    base_url = str(ov.get("base_url") if "base_url" in ov else saved["base_url"] or "").strip()
    vision_model = str(ov.get("vision_model") if "vision_model" in ov else saved["vision_model"] or "").strip()
    reasoning_model = str(ov.get("reasoning_model") if "reasoning_model" in ov else saved["reasoning_model"] or "").strip()
    timeout_sec = db._clean_int(
        ov.get("timeout_sec") if ov.get("timeout_sec") is not None else saved["timeout_sec"],
        "请求超时秒数", 5, 300,
    )
    max_retries = db._clean_int(
        ov.get("max_retries") if ov.get("max_retries") is not None else saved["max_retries"],
        "最大重试次数", 0, 3,
    )
    test_reasoning = bool(ov.get("test_reasoning"))

    chat_url = normalize_chat_url(base_url)
    if not vision_model:
        raise RelayError("INVALID_INPUT", "请先填写视觉模型名称（vision_model）", 400)
    api_key = _resolve_api_key_for_url(ctx, base_url, ov.get("api_key"))

    def ping_one(model_name: str) -> Dict[str, Any]:
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": "请仅回复 OK"}],
            "max_tokens": 16,
            "temperature": 0,
        }
        try:
            res = _post_chat_completions(
                chat_url, api_key, payload,
                timeout_sec=timeout_sec, max_retries=0 if max_retries == 0 else min(1, max_retries),
                sleep_fn=sleep_fn,
            )
            text, tokens = _extract_choice_text(res["data"])
            db.record_ai_usage(
                ctx.db_path,
                action="test",
                model=model_name,
                status="success",
                latency_ms=res["latency_ms"],
                prompt_tokens=tokens["prompt_tokens"],
                completion_tokens=tokens["completion_tokens"],
                total_tokens=tokens["total_tokens"],
            )
            return {
                "ok": True,
                "model": model_name,
                "latency_ms": res["latency_ms"],
                "reply_preview": text[:80] or "OK",
                "tokens": tokens["total_tokens"],
            }
        except RelayError as exc:
            db.record_ai_usage(
                ctx.db_path,
                action="test",
                model=model_name,
                status="failed",
                error_code=exc.code,
                error_message=dpapi_store.scrub_secret(exc.message, api_key),
            )
            raise

    primary = ping_one(vision_model)
    reasoning_result: Optional[Dict[str, Any]] = None
    if test_reasoning:
        if not reasoning_model:
            raise RelayError("INVALID_INPUT", "已勾选测试推理模型，请先填写推理模型名称", 400)
        reasoning_result = ping_one(reasoning_model)

    return {
        "ok": True,
        "latency_ms": primary["latency_ms"],
        "model": primary["model"],
        "reply_preview": primary["reply_preview"],
        "reasoning_test": reasoning_result,
        "usage": db.get_ai_usage_summary(ctx.db_path)["summary"],
    }


def analyze_inbox_item(
    ctx: Any,
    item_id: Any,
    *,
    mode: str = "auto",
    use_reasoning: Optional[bool] = None,
    extra_instruction: str = "",
    today: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """显式触发对单条收件箱素材的 AI 识别/拆题/解析，写入 ai_draft，不入错题本。"""
    clean_mode = str(mode or "auto").strip().lower()
    if clean_mode not in ("auto", "single", "split"):
        raise RelayError("INVALID_INPUT", "解析模式非法，仅支持 auto / single / split", 400)
    extra = str(extra_instruction or "").strip()[:1000]

    cfg = db.get_ai_settings(ctx.db_path)
    if not cfg["enabled"]:
        raise RelayError("INVALID_INPUT", "AI 中转辅助尚未开启，请先在设置中启用「允许人工触发 AI 中转整理」", 400)
    chat_url = normalize_chat_url(cfg["base_url"])
    if not cfg["vision_model"]:
        raise RelayError("INVALID_INPUT", "请先配置视觉模型名称（vision_model）", 400)

    api_key = _resolve_api_key_for_url(ctx, cfg["base_url"])

    limit_val = int(cfg["daily_call_limit"])
    if limit_val > 0 and db.count_today_ai_analyze_calls(ctx.db_path, today=today) >= limit_val:
        raise RelayError("AI_RATE_LIMIT", f"已达到今日 AI 解析上限（{limit_val} 次），请明日再试或在设置中调高上限", 429)

    existing = db.get_inbox_item(ctx.db_path, item_id)
    if existing["status"] == "imported":
        raise RelayError("INVALID_INPUT", "该收件箱条目已入错题本，无需重复解析", 400)
    if existing["status"] == "processing":
        raise RelayError("AI_IN_PROGRESS", "该素材正在 AI 解析中，请勿重复提交", 409)

    want_reasoning = cfg["use_reasoning_model"] if use_reasoning is None else bool(use_reasoning)
    reasoning_model = str(cfg.get("reasoning_model") or "").strip()
    if want_reasoning and not reasoning_model:
        raise RelayError("INVALID_INPUT", "已启用推理模型深化，但尚未填写推理模型名称", 400)

    try:
        item = db.set_inbox_ai_processing(ctx.db_path, existing["id"])
    except db.ConflictError as exc:
        raise RelayError("AI_IN_PROGRESS", str(exc), 409) from exc
    except db.ValidationError as exc:
        raise RelayError("INVALID_INPUT", str(exc), 400) from exc
    models_used = [cfg["vision_model"]]
    total_latency = 0
    sum_prompt = 0
    sum_comp = 0
    sum_total = 0

    try:
        messages = _build_vision_messages(
            ctx,
            item,
            mode=clean_mode,
            extra_instruction=extra,
            custom_prompt=cfg.get("custom_prompt") or "",
        )
        v_payload = {
            "model": cfg["vision_model"],
            "messages": messages,
            "temperature": 0.2,
        }
        v_res = _post_chat_completions(
            chat_url,
            api_key,
            v_payload,
            timeout_sec=cfg["timeout_sec"],
            max_retries=cfg["max_retries"],
            sleep_fn=sleep_fn,
        )
        total_latency += v_res["latency_ms"]
        v_text, v_tokens = _extract_choice_text(v_res["data"])
        sum_prompt += v_tokens["prompt_tokens"]
        sum_comp += v_tokens["completion_tokens"]
        sum_total += v_tokens["total_tokens"]
        parsed = parse_json_with_latex_repair(v_text)

        if want_reasoning:
            models_used.append(reasoning_model)
            r_payload = {
                "model": reasoning_model,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT_REASONING},
                    {
                        "role": "user",
                        "content": (
                            f"用户备注：{item.get('note') or '无'}\n"
                            f"补充文本：{item.get('raw_text') or '无'}\n"
                            f"附加要求：{extra or '无'}\n\n"
                            f"视觉初步草稿 JSON：\n{json.dumps(parsed, ensure_ascii=False)}"
                        ),
                    },
                ],
                "temperature": 0.2,
            }
            r_res = _post_chat_completions(
                chat_url,
                api_key,
                r_payload,
                timeout_sec=cfg["timeout_sec"],
                max_retries=cfg["max_retries"],
                sleep_fn=sleep_fn,
            )
            total_latency += r_res["latency_ms"]
            r_text, r_tokens = _extract_choice_text(r_res["data"])
            sum_prompt += r_tokens["prompt_tokens"]
            sum_comp += r_tokens["completion_tokens"]
            sum_total += r_tokens["total_tokens"]
            parsed = parse_json_with_latex_repair(r_text)

        questions = parsed.get("questions")
        if not isinstance(questions, list) or not questions:
            raise RelayError("AI_INVALID_JSON", "模型返回草稿中 questions 为空，未能整理出有效题目", 502)

        parsed.setdefault("mode", clean_mode)
        model_label = " + ".join(models_used)
        updated_item = db.save_inbox_ai_result(ctx.db_path, item["id"], parsed, model_label)
        usage_entry = db.record_ai_usage(
            ctx.db_path,
            action="analyze",
            inbox_item_id=item["id"],
            model=model_label,
            status="success",
            latency_ms=total_latency,
            prompt_tokens=sum_prompt,
            completion_tokens=sum_comp,
            total_tokens=sum_total,
            created_at=db.now_str() if today is None else f"{db.today_str(today)} 12:00:00",
        )
        return {"item": updated_item, "usage": usage_entry}
    except RelayError as exc:
        clean_err = dpapi_store.scrub_secret(exc.message, api_key)
        model_label = " + ".join(models_used)
        db.save_inbox_ai_error(ctx.db_path, item["id"], clean_err, model_label)
        db.record_ai_usage(
            ctx.db_path,
            action="analyze",
            inbox_item_id=item["id"],
            model=model_label,
            status="failed",
            latency_ms=total_latency,
            prompt_tokens=sum_prompt,
            completion_tokens=sum_comp,
            total_tokens=sum_total,
            error_code=exc.code,
            error_message=clean_err,
            created_at=db.now_str() if today is None else f"{db.today_str(today)} 12:00:00",
        )
        raise RelayError(exc.code, clean_err, exc.http_status) from exc
    except db.ValidationError as exc:
        clean_err = dpapi_store.scrub_secret(str(exc), api_key)
        model_label = " + ".join(models_used)
        db.save_inbox_ai_error(ctx.db_path, item["id"], clean_err, model_label)
        db.record_ai_usage(
            ctx.db_path,
            action="analyze",
            inbox_item_id=item["id"],
            model=model_label,
            status="failed",
            latency_ms=total_latency,
            error_code="AI_INVALID_JSON",
            error_message=clean_err,
            created_at=db.now_str() if today is None else f"{db.today_str(today)} 12:00:00",
        )
        raise RelayError("AI_INVALID_JSON", f"模型输出格式不满足规范：{clean_err}", 502) from exc


def analyze_inbox_batch(
    ctx: Any,
    ids: Any,
    *,
    mode: str = "auto",
    use_reasoning: Optional[bool] = None,
    extra_instruction: str = "",
    today: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    if not isinstance(ids, list) or not ids:
        raise RelayError("INVALID_INPUT", "ids 应为非空数组", 400)
    unique_ids: List[int] = []
    for raw in ids:
        if isinstance(raw, bool):
            raise RelayError("INVALID_INPUT", "ids 必须为正整数数组", 400)
        try:
            num = int(raw)
        except (TypeError, ValueError) as exc:
            raise RelayError("INVALID_INPUT", "ids 必须为正整数数组", 400) from exc
        if num <= 0:
            raise RelayError("INVALID_INPUT", "ids 必须为正整数数组", 400)
        if num not in unique_ids:
            unique_ids.append(num)
    if len(unique_ids) > 20:
        raise RelayError("INVALID_INPUT", "单次最多批量解析 20 条素材", 400)

    # 先检查全局配置和密钥可用性（避免逐条重复报错前就明确拦截）
    cfg = db.get_ai_settings(ctx.db_path)
    if not cfg["enabled"]:
        raise RelayError("INVALID_INPUT", "AI 中转辅助尚未开启，请先启用「允许人工触发 AI 中转整理」", 400)
    normalize_chat_url(cfg["base_url"])
    if not cfg["vision_model"]:
        raise RelayError("INVALID_INPUT", "请先配置视觉模型名称（vision_model）", 400)
    _resolve_api_key_for_url(ctx, cfg["base_url"])

    results: List[Dict[str, Any]] = []
    succeeded = 0
    failed = 0
    skipped_limit = 0
    limit_reached = False

    for item_id in unique_ids:
        if limit_reached:
            skipped_limit += 1
            results.append({
                "id": item_id,
                "ok": False,
                "error_code": "AI_RATE_LIMIT",
                "error_message": "已触及今日调用上限，本条未发起请求",
                "skipped_limit": True,
            })
            continue
        try:
            out = analyze_inbox_item(
                ctx,
                item_id,
                mode=mode,
                use_reasoning=use_reasoning,
                extra_instruction=extra_instruction,
                today=today,
                sleep_fn=sleep_fn,
            )
            succeeded += 1
            results.append({"id": item_id, "ok": True, "item": out["item"]})
        except RelayError as exc:
            if exc.code == "AI_RATE_LIMIT":
                limit_reached = True
                skipped_limit += 1
                results.append({
                    "id": item_id,
                    "ok": False,
                    "error_code": exc.code,
                    "error_message": exc.message,
                    "skipped_limit": True,
                })
            else:
                failed += 1
                item_snap = None
                try:
                    item_snap = db.get_inbox_item(ctx.db_path, item_id)
                except db.NotFoundError:
                    pass
                entry: Dict[str, Any] = {
                    "id": item_id,
                    "ok": False,
                    "error_code": exc.code,
                    "error_message": exc.message,
                }
                if item_snap is not None:
                    entry["item"] = item_snap
                results.append(entry)
        except db.NotFoundError as exc:
            failed += 1
            results.append({
                "id": item_id,
                "ok": False,
                "error_code": "NOT_FOUND",
                "error_message": str(exc),
            })

    return {
        "results": results,
        "succeeded": succeeded,
        "failed": failed,
        "skipped_limit": skipped_limit,
    }
