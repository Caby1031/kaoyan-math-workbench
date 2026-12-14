"""考研数学学习工作台 —— CLI 入口、ThreadingHTTPServer、静态文件与 REST API 路由。

零第三方依赖，仅使用 Python 3.13 标准库（严禁 cgi / imghdr 等已移除模块）。
Windows 工程要点：
- 静态 .js/.css/.html 使用显式 MIME 映射，避免注册表污染导致 ES Module 加载失败；
- ThreadingHTTPServer 开启 daemon_threads（Windows 下独占绑定防止端口串台），Ctrl+C 可优雅退出；
- 启动日志仅使用中文与 ASCII，避免 GBK 控制台编码异常。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import socket
import sys
import threading
import traceback
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import ai_relay  # noqa: E402
import db  # noqa: E402
import dpapi_store  # noqa: E402
import lan_bridge  # noqa: E402

APP_VERSION = db.APP_VERSION
V2_VERSION = db.V2_VERSION
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18650
PORT_ENV_KEY = "MATH_WORKBENCH_PORT"
DB_ENV_KEY = "MATH_WORKBENCH_DB"
STATIC_SUBPATH_ALLOWLIST = frozenset({"vendor/qrcode.js"})

JSON_BODY_LIMIT = 1 * 1024 * 1024          # 普通 JSON 接口 1 MB
UPLOAD_BODY_LIMIT = 8 * 1024 * 1024        # 上传与备份导入 8 MB
UPLOAD_IMAGE_LIMIT = 5 * 1024 * 1024       # 解码后单张图片 5 MB
DRAIN_LIMIT = 16 * 1024 * 1024             # 超限请求体的最大排空字节数

# 显式 MIME 映射：绕开 Windows 注册表对 mimetypes 的污染
STATIC_MIME: Dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
JSON_MIME = "application/json; charset=utf-8"

# 上传白名单：MIME -> (魔数校验函数, 扩展名)
def _is_png(data: bytes) -> bool:
    return data.startswith(b"\x89PNG\r\n\x1a\n")


def _is_jpeg(data: bytes) -> bool:
    return data.startswith(b"\xff\xd8\xff")


def _is_webp(data: bytes) -> bool:
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


UPLOAD_TYPES: Dict[str, Tuple[Callable[[bytes], bool], str]] = {
    "image/png": (_is_png, "png"),
    "image/jpeg": (_is_jpeg, "jpg"),
    "image/webp": (_is_webp, "webp"),
}

UPLOAD_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(png|jpg|webp)$")
ID_RE = r"(\d+)"


class AppContext:
    """运行时路径上下文：数据库、静态目录、上传目录、备份目录、DPAPI 密钥与局域网通道。"""

    def __init__(
        self,
        db_path: Any,
        web_dir: Any = None,
        data_dir: Any = None,
        *,
        allow_loopback_lan_for_test: bool = False,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else self.db_path.parent
        self.web_dir = Path(web_dir).resolve() if web_dir else (BASE_DIR / "web")
        self.uploads_dir = self.data_dir / "uploads"
        self.backups_dir = self.data_dir / "backups"
        self.secret_path = self.data_dir / "ai_secret.dpapi"
        for folder in (self.data_dir, self.uploads_dir, self.backups_dir):
            folder.mkdir(parents=True, exist_ok=True)
        self.lan_bridge = lan_bridge.LanBridgeManager(
            self,
            allow_loopback_for_test=allow_loopback_lan_for_test,
            upload_saver=save_uploaded_image,
        )

    def ensure_database(self, today: Any = None) -> Dict[str, Any]:
        return db.init_db(self.db_path, today=today)

    def close(self) -> None:
        self.lan_bridge.stop()


class ApiError(Exception):
    """带 HTTP 状态码与业务错误码的接口异常。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _query_one(query: Dict[str, list], key: str, default: Optional[str] = None) -> Optional[str]:
    values = query.get(key)
    if not values:
        return default
    value = values[-1]
    if value is None:
        return default
    value = value.strip()
    return value or default


def _query_flag(query: Dict[str, list], key: str) -> Any:
    value = _query_one(query, key)
    if value is None:
        return None
    return value


# ---------------------------------------------------------------------------
# HTTP 处理器
# ---------------------------------------------------------------------------

class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = f"MathStudyWorkbench/{V2_VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # 控制台保持整洁，同时避免 GBK 控制台下访问日志的编码风险
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D102
        return

    @property
    def ctx(self) -> AppContext:
        return self.server.ctx  # type: ignore[attr-defined]

    # -- 响应输出 -----------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, payload: Any, extra: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, JSON_MIME, extra)

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, {"error": {"code": code, "message": message}})

    # -- 请求体读取 ---------------------------------------------------------
    def _content_length(self, limit: int) -> int:
        raw = self.headers.get("Content-Length")
        if raw is None:
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                raise ApiError(411, "LENGTH_REQUIRED", "请使用带 Content-Length 的请求体")
            return 0
        try:
            length = int(raw)
        except ValueError as exc:
            raise ApiError(400, "INVALID_INPUT", "Content-Length 非法") from exc
        if length < 0:
            raise ApiError(400, "INVALID_INPUT", "Content-Length 非法")
        if length > limit:
            # 先排空请求体再响应，否则客户端仍在发送时会收到连接重置而读不到 413；
            # 排空后关闭连接，避免残留字节被当作下一条请求行解析。
            self._drain_body(length)
            self.close_connection = True
            raise ApiError(413, "PAYLOAD_TOO_LARGE",
                           f"请求体超过上限 {limit // (1024 * 1024)} MB，请精简后重试")
        return length

    def _drain_body(self, length: int) -> None:
        remaining = min(length, DRAIN_LIMIT)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _read_body(self, limit: int) -> bytes:
        length = self._content_length(limit)
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _read_json(self, limit: int = JSON_BODY_LIMIT, required: bool = True) -> Dict[str, Any]:
        raw = self._read_body(limit)
        if not raw:
            if required:
                raise ApiError(400, "INVALID_INPUT", "请求体不能为空，应为 JSON 对象")
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, "INVALID_INPUT", "请求体不是合法的 UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_INPUT", "请求体应为 JSON 对象")
        return payload

    # -- 入口 ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if path.startswith("/api/"):
                self._handle_api(method, path, query)
            elif path.startswith("/uploads/"):
                self._handle_upload_download(method, path)
            elif method in ("GET", "HEAD"):
                self._handle_static(path)
            else:
                self._error(405, "METHOD_NOT_ALLOWED", "该路径不支持此请求方法")
        except ApiError as exc:
            self._error(exc.status, exc.code, exc.message)
        except ai_relay.RelayError as exc:
            self._error(exc.http_status, exc.code, exc.message)
        except dpapi_store.SecretOriginMismatchError as exc:
            self._error(400, "KEY_REENTRY_REQUIRED", str(exc))
        except dpapi_store.SecretStoreError as exc:
            self._error(500, "SECRET_STORE_ERROR", str(exc))
        except db.ValidationError as exc:
            self._error(400, "INVALID_INPUT", str(exc))
        except db.NotFoundError as exc:
            self._error(404, "NOT_FOUND", str(exc))
        except db.ConflictError as exc:
            self._error(409, "CONFLICT", str(exc))
        except ValueError as exc:
            self._error(400, "INVALID_INPUT", str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001 - 兜底，避免连接挂起
            sys.stderr.write(f"[workbench] 未预期错误 {type(exc).__name__}: {exc}\n")
            traceback.print_exc()
            try:
                self._error(500, "INTERNAL_ERROR", "服务器内部错误，请查看服务端日志")
            except Exception:  # noqa: BLE001
                pass

    # -- 静态文件 -----------------------------------------------------------
    def _handle_static(self, path: str) -> None:
        name = path.lstrip("/")
        if not name:
            name = "index.html"
        if ".." in name or "\\" in name:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        if name != Path(name).name and name not in STATIC_SUBPATH_ALLOWLIST:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        suffix = Path(name).suffix.lower()
        content_type = STATIC_MIME.get(suffix)
        if content_type is None:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        target = (self.ctx.web_dir / name).resolve()
        try:
            target.relative_to(self.ctx.web_dir)
        except ValueError:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        if not target.is_file():
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        body = target.read_bytes()
        self._send(200, body, content_type)

    # -- 上传文件下载 -------------------------------------------------------
    def _handle_upload_download(self, method: str, path: str) -> None:
        if method not in ("GET", "HEAD"):
            self._error(405, "METHOD_NOT_ALLOWED", "该路径不支持此请求方法")
            return
        name = path[len("/uploads/"):]
        if not UPLOAD_NAME_RE.match(name):
            self._error(400, "INVALID_PATH", "图片名称非法，仅支持本系统上传的文件")
            return
        target = (self.ctx.uploads_dir / name).resolve()
        try:
            target.relative_to(self.ctx.uploads_dir.resolve())
        except ValueError:
            self._error(400, "INVALID_PATH", "图片名称非法")
            return
        if not target.is_file():
            self._error(404, "NOT_FOUND", "图片不存在或已被删除")
            return
        suffix = target.suffix.lower()
        content_type = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(
            suffix.lstrip("."), "application/octet-stream"
        )
        body = target.read_bytes()
        self._send(200, body, content_type, {"Cache-Control": "private, max-age=86400"})

    # -- API 路由 -----------------------------------------------------------
    def _handle_api(self, method: str, path: str, query: Dict[str, list]) -> None:
        if method == "HEAD":
            self._error(405, "METHOD_NOT_ALLOWED", "接口不支持 HEAD 方法")
            return
        route = match_route(method, path)
        if route is None:
            self._error(404, "NOT_FOUND", "接口不存在")
            return
        handler, groups = route
        handler(self, groups, query)


def _id_or_404(value: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise db.NotFoundError("资源 ID 非法") from exc
    if number <= 0:
        raise db.NotFoundError("资源不存在或已被删除")
    return number


class Router:
    def __init__(self) -> None:
        self.routes: Dict[str, list] = {}

    def add(self, method: str, pattern: str, handler: Callable[..., None]) -> None:
        self.routes.setdefault(method.upper(), []).append((re.compile(pattern), handler))

    def match(self, method: str, path: str) -> Optional[Tuple[Callable[..., None], Tuple[str, ...]]]:
        for pattern, handler in self.routes.get(method.upper(), []):
            found = pattern.match(path)
            if found:
                return handler, found.groups()
        return None


ROUTER = Router()


def route(method: str, pattern: str):
    def decorator(func: Callable[..., None]) -> Callable[..., None]:
        ROUTER.add(method, pattern, func)
        return func
    return decorator


def match_route(method: str, path: str) -> Optional[Tuple[Callable[..., None], Tuple[str, ...]]]:
    return ROUTER.match(method, path)


# ---------------------------------------------------------------------------
# API 实现
# ---------------------------------------------------------------------------

@route("GET", r"^/api/health$")
def api_health(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    ctx = self.ctx
    db_ok = True
    try:
        with db.connect(ctx.db_path) as con:
            con.execute("SELECT COUNT(*) FROM sqlite_master")
    except Exception:  # noqa: BLE001
        db_ok = False
    self._json(200, {
        "status": "ok" if db_ok else "degraded",
        "db_ok": db_ok,
        "version": APP_VERSION,
        "v2_version": V2_VERSION,
        "v2_enabled": True,
        "lan_running": ctx.lan_bridge.is_running(),
        "today": db.today_str(),
        "db_path": str(ctx.db_path),
    })


@route("GET", r"^/api/meta$")
def api_meta(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._json(200, db.get_meta(self.ctx.db_path))


@route("PATCH", r"^/api/settings$")
def api_settings_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    settings = db.update_settings(self.ctx.db_path, payload)
    self._json(200, {"settings": settings})


@route("GET", r"^/api/dashboard$")
def api_dashboard(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    view_date = _query_one(query, "date")
    span = _query_one(query, "range", str(db.DEFAULT_TREND_RANGE))
    data = db.get_dashboard(self.ctx.db_path, view_date=view_date, days=span)
    queue = db.review_queue(self.ctx.db_path, limit=5)
    plans = db.list_plans(self.ctx.db_path)
    data["review_queue_preview"] = queue["items"]
    data["review_queue_total"] = queue["total_due"]
    data["today_plans"] = plans["items"]
    data["today_plan_summary"] = plans["summary"]
    data["yesterday_unfinished_count"] = plans["yesterday_unfinished_count"]
    self._json(200, data)


@route("GET", r"^/api/mistakes$")
def api_mistakes_list(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.list_mistakes(
        self.ctx.db_path,
        subject=_query_one(query, "subject"),
        chapter=_query_one(query, "chapter"),
        question_type=_query_one(query, "question_type"),
        mastery_status=_query_one(query, "mastery_status"),
        error_tag=_query_one(query, "error_tag"),
        difficulty=_query_flag(query, "difficulty"),
        starred=_query_flag(query, "starred"),
        due=_query_one(query, "due"),
        q=_query_one(query, "q"),
        sort=_query_one(query, "sort", db.DEFAULT_MISTAKE_SORT),
        page=_query_one(query, "page", "1"),
        page_size=_query_one(query, "page_size", str(db.DEFAULT_PAGE_SIZE)),
    )
    self._json(200, data)


@route("POST", r"^/api/mistakes$")
def api_mistakes_create(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    mistake = db.create_mistake(self.ctx.db_path, payload)
    self._json(201, {"mistake": mistake})


@route("GET", rf"^/api/mistakes/{ID_RE}$")
def api_mistake_detail(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    detail = db.get_mistake_detail(self.ctx.db_path, _id_or_404(groups[0]))
    self._json(200, detail)


@route("PUT", rf"^/api/mistakes/{ID_RE}$")
def api_mistake_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    mistake = db.update_mistake(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(200, {"mistake": mistake})


@route("DELETE", rf"^/api/mistakes/{ID_RE}$")
def api_mistake_delete(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    mid = _id_or_404(groups[0])
    db.delete_mistake(self.ctx.db_path, mid)
    self._json(200, {"deleted": True, "id": mid})


@route("POST", rf"^/api/mistakes/{ID_RE}/review$")
def api_mistake_review(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    result = payload.get("result")
    if not isinstance(result, str) or not result.strip():
        raise db.ValidationError("复习评分 result 不能为空")
    outcome = db.add_review(
        self.ctx.db_path,
        _id_or_404(groups[0]),
        result.strip(),
        spent_minutes=payload.get("spent_minutes", 0),
        note=payload.get("note", ""),
        log_study=bool(payload.get("log_study")),
    )
    self._json(200, outcome)


@route("GET", r"^/api/reviews/queue$")
def api_review_queue(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.review_queue(
        self.ctx.db_path,
        subject=_query_one(query, "subject"),
        limit=_query_one(query, "limit", "20"),
    )
    self._json(200, data)


def save_uploaded_image(ctx: AppContext, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise db.ValidationError("请求体应为 JSON 对象")
    mime = str(payload.get("mime_type") or "").strip().lower().split(";")[0].strip()
    if mime not in UPLOAD_TYPES:
        raise db.ValidationError("仅支持 PNG / JPEG / WebP 图片")
    encoded = payload.get("data_base64")
    if not isinstance(encoded, str) or not encoded.strip():
        raise db.ValidationError("图片数据 data_base64 不能为空")
    text = encoded.strip()
    if "," in text and text.lower().startswith("data:"):
        text = text.split(",", 1)[1]
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise db.ValidationError("图片 base64 数据解码失败") from exc
    if not data:
        raise db.ValidationError("图片内容为空")
    if len(data) > UPLOAD_IMAGE_LIMIT:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", "图片超过 5 MB 上限，请压缩后重试")
    checker, extension = UPLOAD_TYPES[mime]
    if not checker(data):
        raise db.ValidationError("图片内容与声明的类型不匹配，已拒绝保存")

    name = f"{uuid.uuid4().hex}.{extension}"
    target = ctx.uploads_dir / name
    target.write_bytes(data)
    return {"url": f"/uploads/{name}", "size": len(data), "mime_type": mime}


@route("POST", r"^/api/uploads$")
def api_uploads_create(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(limit=UPLOAD_BODY_LIMIT)
    self._json(201, save_uploaded_image(self.ctx, payload))


@route("GET", r"^/api/plans$")
def api_plans_list(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.list_plans(
        self.ctx.db_path,
        plan_date=_query_one(query, "date"),
        start=_query_one(query, "start"),
        end=_query_one(query, "end"),
    )
    self._json(200, data)


@route("POST", r"^/api/plans$")
def api_plans_create(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    plan = db.create_plan(self.ctx.db_path, payload)
    self._json(201, {"plan": plan})


@route("POST", r"^/api/plans/carry-over$")
def api_plans_carry_over(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    if not payload.get("from_date"):
        raise db.ValidationError("from_date 不能为空")
    if not payload.get("to_date"):
        raise db.ValidationError("to_date 不能为空")
    data = db.carry_over_plans(self.ctx.db_path, payload["from_date"], payload["to_date"])
    self._json(200, data)


@route("POST", r"^/api/plans/apply-template$")
def api_plans_apply_template(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    if not payload.get("plan_date"):
        raise db.ValidationError("plan_date 不能为空")
    if not payload.get("template_id"):
        raise db.ValidationError("template_id 不能为空")
    data = db.apply_plan_template(self.ctx.db_path, payload["plan_date"], payload["template_id"])
    self._json(201, data)


@route("PATCH", rf"^/api/plans/{ID_RE}$")
def api_plans_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    plan = db.update_plan(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(200, {"plan": plan})


@route("DELETE", rf"^/api/plans/{ID_RE}$")
def api_plans_delete(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    pid = _id_or_404(groups[0])
    db.delete_plan(self.ctx.db_path, pid)
    self._json(200, {"deleted": True, "id": pid})


@route("GET", r"^/api/study-logs$")
def api_study_logs_list(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.list_study_logs(
        self.ctx.db_path,
        study_date=_query_one(query, "date"),
        start=_query_one(query, "start"),
        end=_query_one(query, "end"),
        subject=_query_one(query, "subject"),
        activity_type=_query_one(query, "activity_type"),
        limit=_query_one(query, "limit", "50"),
    )
    self._json(200, data)


@route("POST", r"^/api/study-logs$")
def api_study_logs_create(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    log = db.create_study_log(self.ctx.db_path, payload)
    self._json(201, {"study_log": log})


@route("PUT", rf"^/api/study-logs/{ID_RE}$")
def api_study_logs_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    log = db.update_study_log(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(200, {"study_log": log})


@route("DELETE", rf"^/api/study-logs/{ID_RE}$")
def api_study_logs_delete(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    lid = _id_or_404(groups[0])
    db.delete_study_log(self.ctx.db_path, lid)
    self._json(200, {"deleted": True, "id": lid})


@route("GET", r"^/api/syllabus$")
def api_syllabus_list(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    show_all = _query_one(query, "all") in ("1", "true", "yes")
    data = db.list_syllabus(self.ctx.db_path, exam_type=_query_one(query, "exam_type"), show_all=show_all)
    self._json(200, data)


@route("PATCH", rf"^/api/syllabus/{ID_RE}$")
def api_syllabus_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    item = db.update_syllabus(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(200, {"item": item})


@route("POST", r"^/api/demo/clear$")
def api_demo_clear(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._read_json(required=False)
    data = db.clear_demo_data(self.ctx.db_path)
    self._json(200, data)


@route("GET", r"^/api/backup/export$")
def api_backup_export(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = db.export_backup(self.ctx.db_path)
    body = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    filename = f"math-study-workbench-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    self._send(200, body, "application/json; charset=utf-8", {
        "Content-Disposition": f'attachment; filename="{filename}"',
    })


@route("POST", r"^/api/backup/import$")
def api_backup_import(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    raw = self._read_body(UPLOAD_BODY_LIMIT)
    if not raw:
        raise db.ValidationError("导入内容不能为空")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise db.ValidationError("备份文件不是合法的 UTF-8 JSON") from exc
    data = db.import_backup(self.ctx.db_path, payload, self.ctx.backups_dir)
    self._json(200, data)


# ---------------------------------------------------------------------------
# V2 API 实现（局域网传题管理 / 收件箱 / AI 中转设置与用量）
# ---------------------------------------------------------------------------

def _build_ai_config_response(ctx: AppContext) -> Dict[str, Any]:
    cfg = db.get_ai_settings(ctx.db_path)
    usage = db.get_ai_usage_summary(ctx.db_path)["summary"]
    rec = dpapi_store.load_secret_record(ctx.secret_path) if dpapi_store.is_dpapi_available() else None
    has_key = rec is not None
    bound_origin = (rec.get("bound_origin") or "") if rec else ""
    base_url = cfg.get("base_url") or ""
    matches = True
    if has_key and base_url:
        try:
            matches = bool(bound_origin) and bound_origin == dpapi_store.normalize_origin(base_url)
        except ValueError:
            matches = False
    elif has_key and not base_url:
        matches = False
    return {
        "config": cfg,
        "has_api_key": has_key,
        "api_key_masked": dpapi_store.mask_secret(rec["api_key"]) if rec else "",
        "key_bound_origin": bound_origin,
        "key_matches_base_url": matches,
        "secret_backend": "windows_dpapi",
        "dpapi_available": dpapi_store.is_dpapi_available(),
        "usage": usage,
    }


@route("GET", r"^/api/v2/lan/interfaces$")
def api_v2_lan_interfaces(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    interfaces = lan_bridge.list_private_ipv4_interfaces()
    self._json(200, {
        "interfaces": interfaces,
        "recommended_ip": interfaces[0]["ip"] if interfaces else None,
    })


@route("GET", r"^/api/v2/lan/status$")
def api_v2_lan_status(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._json(200, self.ctx.lan_bridge.status())


@route("POST", r"^/api/v2/lan/start$")
def api_v2_lan_start(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    data = self.ctx.lan_bridge.start(
        host=payload.get("host"),
        port=payload.get("port", 0),
        pair_ttl=payload.get("pair_ttl", 180),
    )
    self._json(200, data)


@route("POST", r"^/api/v2/lan/refresh-pair$")
def api_v2_lan_refresh_pair(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    data = self.ctx.lan_bridge.refresh_pair(pair_ttl=payload.get("pair_ttl", 180))
    self._json(200, data)


@route("POST", r"^/api/v2/lan/stop$")
def api_v2_lan_stop(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._read_json(required=False)
    self._json(200, self.ctx.lan_bridge.stop())


@route("POST", r"^/api/v2/lan/devices/([A-Za-z0-9_-]+)/revoke$")
def api_v2_lan_revoke(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._read_json(required=False)
    data = self.ctx.lan_bridge.revoke_device(groups[0])
    self._json(200, data)


@route("GET", r"^/api/v2/inbox$")
def api_v2_inbox_list(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.list_inbox_items(
        self.ctx.db_path,
        status=_query_one(query, "status"),
        origin=_query_one(query, "origin"),
        source_type=_query_one(query, "source_type"),
        q=_query_one(query, "q"),
        page=_query_one(query, "page", "1"),
        page_size=_query_one(query, "page_size", str(db.DEFAULT_PAGE_SIZE)),
    )
    self._json(200, data)


@route("POST", r"^/api/v2/inbox$")
def api_v2_inbox_create(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    item = db.create_inbox_item(self.ctx.db_path, payload, origin="desktop")
    self._json(201, {"item": item})


@route("POST", r"^/api/v2/inbox/batch$")
def api_v2_inbox_batch(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    data = db.create_inbox_batch(self.ctx.db_path, payload.get("items"), origin="desktop")
    self._json(201, data)


@route("GET", rf"^/api/v2/inbox/{ID_RE}$")
def api_v2_inbox_detail(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.get_inbox_item(self.ctx.db_path, _id_or_404(groups[0]), include_mistakes=True)
    self._json(200, data)


@route("PATCH", rf"^/api/v2/inbox/{ID_RE}$")
def api_v2_inbox_update(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    item = db.update_inbox_item(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(200, {"item": item})


@route("DELETE", rf"^/api/v2/inbox/{ID_RE}$")
def api_v2_inbox_delete(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    iid = _id_or_404(groups[0])
    db.delete_inbox_item(self.ctx.db_path, iid)
    self._json(200, {"deleted": True, "id": iid})


@route("POST", rf"^/api/v2/inbox/{ID_RE}/ai-analyze$")
def api_v2_inbox_ai_analyze(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    data = ai_relay.analyze_inbox_item(
        self.ctx,
        _id_or_404(groups[0]),
        mode=str(payload.get("mode") or "auto"),
        use_reasoning=payload.get("use_reasoning"),
        extra_instruction=str(payload.get("extra_instruction") or ""),
    )
    self._json(200, data)


@route("POST", r"^/api/v2/inbox/ai-analyze-batch$")
def api_v2_inbox_ai_analyze_batch(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    data = ai_relay.analyze_inbox_batch(
        self.ctx,
        payload.get("ids"),
        mode=str(payload.get("mode") or "auto"),
        use_reasoning=payload.get("use_reasoning"),
        extra_instruction=str(payload.get("extra_instruction") or ""),
    )
    self._json(200, data)


@route("POST", rf"^/api/v2/inbox/{ID_RE}/confirm$")
def api_v2_inbox_confirm(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    data = db.confirm_inbox_item(self.ctx.db_path, _id_or_404(groups[0]), payload)
    self._json(201, data)


@route("GET", r"^/api/v2/ai/config$")
def api_v2_ai_config_get(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    self._json(200, _build_ai_config_response(self.ctx))


@route("PUT", r"^/api/v2/ai/config$")
def api_v2_ai_config_put(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json()
    current_cfg = db.get_ai_settings(self.ctx.db_path)
    target_base_url = (
        str(payload.get("base_url") or "").strip().rstrip("/")
        if "base_url" in payload
        else current_cfg["base_url"]
    )
    clear_key = bool(payload.get("clear_api_key"))
    raw_new_key = payload.get("api_key")
    has_new_key = isinstance(raw_new_key, str) and bool(raw_new_key.strip())

    existing_rec = (
        dpapi_store.load_secret_record(self.ctx.secret_path)
        if dpapi_store.is_dpapi_available()
        else None
    )

    if not clear_key:
        if has_new_key:
            if not target_base_url:
                raise ApiError(400, "INVALID_INPUT", "保存 API 密钥前请先填写中转接口地址（base_url）")
            dpapi_store.normalize_origin(target_base_url)
        elif existing_rec is not None and "base_url" in payload:
            # 禁止将旧来源主机下的密钥跨源自动带入新来源主机
            new_origin = dpapi_store.normalize_origin(target_base_url) if target_base_url else ""
            old_origin = existing_rec.get("bound_origin") or ""
            if new_origin != old_origin:
                raise ApiError(
                    400,
                    "KEY_REENTRY_REQUIRED",
                    "更换中转接口来源主机（或清空地址）时必须重新填写 API 密钥或勾选清空密钥，禁止向不同来源自动转带已存密钥",
                )

    db_patch = {k: v for k, v in payload.items() if k not in ("api_key", "clear_api_key")}
    if db_patch:
        db.update_ai_settings(self.ctx.db_path, db_patch)

    if clear_key:
        dpapi_store.delete_secret(self.ctx.secret_path)
    elif has_new_key:
        dpapi_store.save_secret(self.ctx.secret_path, raw_new_key.strip(), bound_origin=target_base_url)

    self._json(200, _build_ai_config_response(self.ctx))


@route("POST", r"^/api/v2/ai/test$")
def api_v2_ai_test(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    payload = self._read_json(required=False)
    data = ai_relay.test_connection(self.ctx, payload)
    self._json(200, data)


@route("GET", r"^/api/v2/ai/usage$")
def api_v2_ai_usage(self: WorkbenchHandler, groups: Tuple[str, ...], query: Dict[str, list]) -> None:
    data = db.get_ai_usage_summary(
        self.ctx.db_path,
        days=_query_one(query, "days", "7"),
        limit=int(_query_one(query, "limit", "50") or "50"),
    )
    self._json(200, data)


# ---------------------------------------------------------------------------
# 服务器构建与 CLI
# ---------------------------------------------------------------------------

class WorkbenchServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows 上 SO_REUSEADDR 会允许双进程同时绑定同一端口导致串台，仅在非 Windows 启用
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: Tuple[str, int], ctx: AppContext) -> None:
        self.ctx = ctx
        super().__init__(address, WorkbenchHandler)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self) -> None:
        try:
            self.ctx.close()
        finally:
            super().server_close()

    def handle_error(self, request, client_address) -> None:
        """客户端主动断开（刷新页面、取消请求）在 Windows 上属常态，不打印堆栈。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def create_server(ctx: AppContext, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> WorkbenchServer:
    return WorkbenchServer((host, port), ctx)


def resolve_paths(args: argparse.Namespace) -> AppContext:
    db_path = args.db or os.environ.get(DB_ENV_KEY) or str(BASE_DIR / "data" / "workbench.db")
    db_file = Path(db_path)
    if not db_file.is_absolute():
        db_file = (BASE_DIR / db_file).resolve()
    return AppContext(db_file)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="考研数学学习工作台本地服务（零外部依赖，数据保存在本地 SQLite）",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址，默认 {DEFAULT_HOST}")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get(PORT_ENV_KEY) or DEFAULT_PORT),
        help=f"监听端口，默认读取环境变量 {PORT_ENV_KEY}，未设置则为 {DEFAULT_PORT}",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"SQLite 数据库路径，默认读取环境变量 {DB_ENV_KEY}，未设置则为 data/workbench.db",
    )
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开默认浏览器")
    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    ctx = resolve_paths(args)

    try:
        info = ctx.ensure_database()
    except db.ValidationError as exc:
        sys.stderr.write(f"[启动失败] {exc}\n")
        return 2
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[启动失败] 数据库初始化异常：{type(exc).__name__}: {exc}\n")
        return 2

    try:
        httpd = create_server(ctx, args.host, args.port)
    except OSError as exc:
        reason = "端口已被占用" if isinstance(exc, socket.error) else "无法监听该地址"
        sys.stderr.write(
            f"[启动失败] {reason}：{args.host}:{args.port}（{exc}）\n"
            f"  解决办法一：关闭占用该端口的程序后重试。\n"
            f"  解决办法二：换一个端口启动，例如  python server.py --port 18660\n"
            f"  解决办法三：设置环境变量后启动，例如  set {PORT_ENV_KEY}=18660\n"
        )
        return 1

    host, port = httpd.server_address[0], httpd.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = f"http://{display_host}:{port}"
    print("考研数学学习工作台已启动")
    print(f"  访问地址：{url}")
    print(f"  数据库文件：{ctx.db_path}")
    print(f"  上传目录：{ctx.uploads_dir}")
    print(f"  备份目录：{ctx.backups_dir}")
    print(f"  程序版本：{V2_VERSION}    手机传题默认关闭，可在错题收件箱中开启")
    if info.get("seeded"):
        print("  已初始化 19 章考纲与演示数据，可在页面上一键清空示例数据")
    print("  按 Ctrl+C 停止服务")

    if not args.no_browser:
        try:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()
        except Exception:  # noqa: BLE001
            pass

    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n正在停止服务……")
    finally:
        httpd.shutdown()
        httpd.server_close()
        print("服务已停止，数据已保存在本地数据库中")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"[启动失败] {type(exc).__name__}: {exc}\n")
        sys.exit(2)
