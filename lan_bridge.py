"""独立临时局域网传题通道（仅在电脑端显式开启时启动，关闭即全部断开）。

安全边界：
1. 仅允许绑定 RFC 1918 私有 IPv4（10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16），
   自动屏蔽 198.18.x TUN 虚拟代理网卡、169.254.x 链路本地、127.x 回环与公网地址
   （仅单元测试显式传入 allow_loopback_for_test=True 时允许 127.0.0.1）；
2. 静态文件严格限制白名单（/, /mobile, /mobile.html, /mobile.css, /mobile.js, /math-render.js），
   绝不暴露桌面主站 /api/*、/index.html 或 /vendor/qrcode.js；
3. 短期一次性扫码配对码，成功后即作废；关闭通道时立即清零全部配对码与已配对设备会话；
4. 手机端仅能上传图片、提交素材到收件箱，并查看本设备自己的提交状态与对应题解析，
   严禁横向越权查看他人提交、桌面错题本或任何 AI 密钥。
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import db

PRIVATE_V4_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

# 仅允许暴露给手机端的静态文件白名单
MOBILE_STATIC_ALLOWLIST: Dict[str, Tuple[str, str]] = {
    "/": ("mobile.html", "text/html; charset=utf-8"),
    "/mobile": ("mobile.html", "text/html; charset=utf-8"),
    "/mobile.html": ("mobile.html", "text/html; charset=utf-8"),
    "/mobile.css": ("mobile.css", "text/css; charset=utf-8"),
    "/mobile.js": ("mobile.js", "application/javascript; charset=utf-8"),
    "/math-render.js": ("math-render.js", "application/javascript; charset=utf-8"),
}

_VIRTUAL_ADAPTER_HINTS = (
    "hyper-v", "vethernet", "vmware", "virtualbox", "vbox", "wsl",
    "loopback", "tunnel", "teredo", "bluetooth", "mihomo", "clash",
    "meta", "sing-box", "wireguard", "tailscale", "zerotier", "npcap", "docker",
)
_WIFI_ADAPTER_HINTS = ("wi-fi", "wlan", "wireless", "无线")
_ID_PATH_RE = re.compile(r"^/mobile-api/submissions/(\d+)$")
_UPLOAD_GET_RE = re.compile(r"^/mobile-api/uploads/([a-f0-9]{32}\.(?:png|jpg|webp))$")
_DEFAULT_PAIR_TTL = 180
_DEFAULT_SESSION_TTL = 12 * 3600
_JSON_LIMIT = 2 * 1024 * 1024
_UPLOAD_LIMIT = 8 * 1024 * 1024


def is_rfc1918_private_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip_str or "").strip())
    except ValueError:
        return False
    return isinstance(addr, ipaddress.IPv4Address) and any(addr in net for net in PRIVATE_V4_NETS)


def _adapter_rank(name: str, ip: str) -> Tuple[int, str, str]:
    low = (name or "").lower()
    is_virtual = any(hint in low for hint in _VIRTUAL_ADAPTER_HINTS)
    is_wifi = any(hint in low for hint in _WIFI_ADAPTER_HINTS)
    is_192 = ip.startswith("192.168.")
    # 分数越低越靠前
    score = 0
    if is_virtual:
        score += 100
    if is_wifi:
        score -= 20
    elif is_192:
        score -= 10
    elif ip.startswith("10."):
        score -= 5
    return (score, low, ip)


def list_private_ipv4_interfaces() -> List[Dict[str, Any]]:
    """枚举本机 RFC 1918 私有 IPv4 网卡列表，按局域网物理网卡优先级排序。"""
    found: Dict[str, str] = {}

    if os.name == "nt":
        try:
            raw = subprocess.check_output(["ipconfig"], stderr=subprocess.DEVNULL, timeout=5)
            text = ""
            for enc in ("mbcs", "utf-8", "gbk"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            cur_name = ""
            for line in text.splitlines():
                if line and not line.startswith((" ", "\t")) and line.rstrip().endswith(":"):
                    cur_name = line.rstrip().rstrip(":")
                elif cur_name and ("IPv4" in line or "IP 地址" in line):
                    match = re.search(r"(\d+\.\d+\.\d+\.\d+)", line)
                    if match:
                        ip = match.group(1)
                        if is_rfc1918_private_ipv4(ip):
                            found.setdefault(ip, cur_name)
        except Exception:  # noqa: BLE001
            pass

    if not found:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if is_rfc1918_private_ipv4(ip):
                    found.setdefault(ip, "本机局域网卡")
        except OSError:
            pass

    ranked = sorted(found.items(), key=lambda pair: _adapter_rank(pair[1], pair[0]))
    return [
        {"name": name, "ip": ip, "recommended": idx == 0}
        for idx, (ip, name) in enumerate(ranked)
    ]


class LanHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: Tuple[str, int], manager: "LanBridgeManager") -> None:
        self.manager = manager
        super().__init__(address, MobileLanHandler)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address) -> None:
        exc = self._exc_value()
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)

    @staticmethod
    def _exc_value():
        import sys
        return sys.exc_info()[1]


class LanBridgeManager:
    """管理独立临时局域网传题 HTTP 服务的启停、短期一次性配对码与设备会话。"""

    def __init__(
        self,
        ctx: Any,
        *,
        allow_loopback_for_test: bool = False,
        clock_fn: Callable[[], float] = time.time,
        upload_saver: Optional[Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self.ctx = ctx
        self.allow_loopback_for_test = allow_loopback_for_test
        self._clock = clock_fn
        self._upload_saver = upload_saver
        self._lock = threading.RLock()

        self._server: Optional[LanHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._host: Optional[str] = None
        self._port: Optional[int] = None

        # token -> {"expires_mono": float, "expires_at": str}
        self._pair_tokens: Dict[str, Dict[str, Any]] = {}
        self._current_pair_token: Optional[str] = None
        # session_token -> {"device_id", "device_name", "paired_at", "last_seen_at", "expires_mono", "expires_at", "submission_count"}
        self._sessions: Dict[str, Dict[str, Any]] = {}
        # device_id -> set of filenames
        self._device_uploads: Dict[str, set] = {}

    def _is_allowed_host(self, ip_str: str) -> bool:
        if is_rfc1918_private_ipv4(ip_str):
            return True
        return self.allow_loopback_for_test and ip_str == "127.0.0.1"

    def _mint_pair_token_locked(self, pair_ttl: int) -> str:
        ttl = max(60, min(int(pair_ttl), 600))
        token = secrets.token_urlsafe(24)
        exp_epoch = self._clock() + ttl
        exp_str = (datetime.now() + timedelta(seconds=ttl)).strftime("%Y-%m-%d %H:%M:%S")
        self._pair_tokens.clear()
        self._pair_tokens[token] = {"expires_epoch": exp_epoch, "expires_at": exp_str}
        self._current_pair_token = token
        return token

    def _build_status_locked(self, *, include_interfaces: bool = True) -> Dict[str, Any]:
        now_ep = self._clock()
        running = self._server is not None and self._host is not None and self._port is not None
        pair_url: Optional[str] = None
        pair_expires_at: Optional[str] = None
        pair_expires_in = 0
        if running and self._current_pair_token and self._current_pair_token in self._pair_tokens:
            info = self._pair_tokens[self._current_pair_token]
            rem = int(info["expires_epoch"] - now_ep)
            if rem > 0:
                pair_url = f"http://{self._host}:{self._port}/mobile.html#pair={self._current_pair_token}"
                pair_expires_at = info["expires_at"]
                pair_expires_in = rem
            else:
                self._pair_tokens.pop(self._current_pair_token, None)
                self._current_pair_token = None

        # 清理过期设备会话
        expired_keys = [k for k, v in self._sessions.items() if v["expires_epoch"] <= now_ep]
        for k in expired_keys:
            self._sessions.pop(k, None)

        active_devices = [
            {
                "device_id": dev["device_id"],
                "device_name": dev["device_name"],
                "paired_at": dev["paired_at"],
                "last_seen_at": dev["last_seen_at"],
                "submission_count": dev["submission_count"],
            }
            for dev in self._sessions.values()
        ]
        result: Dict[str, Any] = {
            "running": running,
            "host": self._host if running else None,
            "port": self._port if running else None,
            "base_url": f"http://{self._host}:{self._port}" if running else None,
            "pair_url": pair_url,
            "pair_expires_at": pair_expires_at,
            "pair_expires_in": pair_expires_in,
            "active_devices": active_devices,
        }
        if include_interfaces:
            result["interfaces"] = list_private_ipv4_interfaces()
        return result

    def is_running(self) -> bool:
        with self._lock:
            return self._server is not None

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._build_status_locked(include_interfaces=True)

    def start(self, host: Optional[str] = None, port: int = 0, pair_ttl: int = _DEFAULT_PAIR_TTL) -> Dict[str, Any]:
        ttl = db._clean_int(pair_ttl, "配对码有效期秒数", 60, 600, default=_DEFAULT_PAIR_TTL)
        port_num = db._clean_int(port, "局域网端口", 0, 65535, default=0)
        interfaces = list_private_ipv4_interfaces()
        chosen_host = str(host or "").strip()
        if not chosen_host:
            if interfaces:
                chosen_host = interfaces[0]["ip"]
            elif self.allow_loopback_for_test:
                chosen_host = "127.0.0.1"
            else:
                raise db.ValidationError("未检测到可用的私有局域网 IPv4 网卡，请先连接同一 Wi-Fi 后重试")

        if not self._is_allowed_host(chosen_host):
            raise db.ValidationError("局域网通道仅允许绑定私有 IPv4 地址（10.x / 172.16-31.x / 192.168.x）")

        with self._lock:
            if self._server is not None and self._host == chosen_host and (port_num in (0, self._port)):
                self._mint_pair_token_locked(ttl)
                return self._build_status_locked(include_interfaces=True)

            if self._server is not None:
                self._stop_locked()

            try:
                srv = LanHTTPServer((chosen_host, port_num), self)
            except OSError as exc:
                raise db.ValidationError(f"无法开启局域网传题服务（{chosen_host}:{port_num}）：{exc}") from exc

            bound_host, bound_port = srv.server_address[0], int(srv.server_address[1])
            thread = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.1},
                daemon=True,
                name=f"lan-bridge-{bound_port}",
            )
            self._server = srv
            self._thread = thread
            self._host = bound_host
            self._port = bound_port
            self._mint_pair_token_locked(ttl)
            thread.start()
            st = self._build_status_locked(include_interfaces=False)
            st["interfaces"] = interfaces
            return st

    def refresh_pair(self, pair_ttl: int = _DEFAULT_PAIR_TTL) -> Dict[str, Any]:
        ttl = db._clean_int(pair_ttl, "配对码有效期秒数", 60, 600, default=_DEFAULT_PAIR_TTL)
        with self._lock:
            if self._server is None:
                raise db.ValidationError("请先开启手机扫码传题通道")
            self._mint_pair_token_locked(ttl)
            return self._build_status_locked(include_interfaces=True)

    def _stop_locked(self) -> None:
        srv = self._server
        thr = self._thread
        self._server = None
        self._thread = None
        self._host = None
        self._port = None
        self._pair_tokens.clear()
        self._current_pair_token = None
        self._sessions.clear()
        self._device_uploads.clear()
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                srv.server_close()
            except Exception:  # noqa: BLE001
                pass
        if thr is not None and thr.is_alive():
            thr.join(timeout=2.0)

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._stop_locked()
            return self._build_status_locked(include_interfaces=True)

    def revoke_device(self, device_id: str) -> Dict[str, Any]:
        target = str(device_id or "").strip()
        with self._lock:
            removed = False
            for tok in [k for k, v in self._sessions.items() if v["device_id"] == target]:
                self._sessions.pop(tok, None)
                removed = True
            self._device_uploads.pop(target, None)
            if not removed:
                raise db.NotFoundError("指定手机设备不存在或已断开")
            return {"revoked": True, "device_id": target, "status": self._build_status_locked(include_interfaces=True)}

    def consume_pair_token(self, pair_token: str, device_name: str = "") -> Dict[str, Any]:
        token = str(pair_token or "").strip()
        if not token:
            raise LanAuthError("PAIR_INVALID", "配对二维码参数缺失，请重新扫码")
        name = db._clean_text(device_name, "设备名称", 80, default="手机浏览器")
        with self._lock:
            if self._server is None:
                raise LanAuthError("PAIR_INVALID", "电脑端已关闭扫码传题通道")
            info = self._pair_tokens.pop(token, None)
            if token == self._current_pair_token:
                self._current_pair_token = None
            if info is None:
                raise LanAuthError("PAIR_INVALID", "配对二维码无效或已被使用，请在电脑端刷新二维码")
            if info["expires_epoch"] <= self._clock():
                raise LanAuthError("PAIR_EXPIRED", "配对二维码已过期，请在电脑端刷新二维码")

            device_id = f"dev_{secrets.token_hex(6)}"
            session_token = secrets.token_urlsafe(32)
            now_text = db.now_str()
            exp_epoch = self._clock() + _DEFAULT_SESSION_TTL
            exp_at = (datetime.now() + timedelta(seconds=_DEFAULT_SESSION_TTL)).strftime("%Y-%m-%d %H:%M:%S")
            self._sessions[session_token] = {
                "device_id": device_id,
                "device_name": name,
                "paired_at": now_text,
                "last_seen_at": now_text,
                "expires_epoch": exp_epoch,
                "expires_at": exp_at,
                "submission_count": 0,
            }
            self._device_uploads.setdefault(device_id, set())
            return {
                "device_id": device_id,
                "device_name": name,
                "session_token": session_token,
                "expires_at": exp_at,
            }

    def authenticate(self, token: str) -> Dict[str, Any]:
        tok = str(token or "").strip()
        if not tok:
            raise LanAuthError("SESSION_INVALID", "未登录或连接已断开，请重新扫描电脑端二维码")
        with self._lock:
            if self._server is None:
                raise LanAuthError("SESSION_INVALID", "电脑端已关闭传题通道，请重新配对")
            sess = self._sessions.get(tok)
            if sess is None:
                raise LanAuthError("SESSION_INVALID", "手机连接已失效或被电脑端断开，请重新扫码")
            if sess["expires_epoch"] <= self._clock():
                self._sessions.pop(tok, None)
                raise LanAuthError("SESSION_INVALID", "手机配对会话已过期，请重新扫码")
            sess["last_seen_at"] = db.now_str()
            return dict(sess)

    def register_device_upload(self, device_id: str, filename: str) -> None:
        with self._lock:
            self._device_uploads.setdefault(device_id, set()).add(filename)

    def record_device_submissions(self, session_token: str, count: int) -> None:
        with self._lock:
            sess = self._sessions.get(session_token)
            if sess is not None:
                sess["submission_count"] += int(count)
                sess["last_seen_at"] = db.now_str()

    def allowed_urls_for_device(self, device_id: str) -> set:
        with self._lock:
            names = set(self._device_uploads.get(device_id) or ())
        return {f"/uploads/{name}" for name in names}

    def device_owns_file(self, device_id: str, filename: str) -> bool:
        with self._lock:
            if filename in (self._device_uploads.get(device_id) or ()):
                return True
        return db.device_owns_upload_filename(self.ctx.db_path, device_id, filename)


class LanAuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class MobileLanHandler(BaseHTTPRequestHandler):
    server_version = "MathWorkbenchLanBridge/2.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D102
        return

    @property
    def manager(self) -> LanBridgeManager:
        return self.server.manager  # type: ignore[attr-defined]

    def _send(self, status: int, body: bytes, content_type: str, extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: int, code: str, message: str) -> None:
        self._json(status, {"error": {"code": code, "message": message}})

    def _read_json(self, limit: int = _JSON_LIMIT) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise db.ValidationError("Content-Length 非法") from exc
        if length < 0:
            raise db.ValidationError("Content-Length 非法")
        if length > limit:
            remaining = min(length, 16 * 1024 * 1024)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            raise _PayloadTooLargeError("上传内容超过大小限制，请压缩图片或分批提交")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise db.ValidationError("请求体不是合法的 UTF-8 JSON") from exc
        if not isinstance(parsed, dict):
            raise db.ValidationError("请求体应为 JSON 对象")
        return parsed

    def _bearer_token(self, query: Dict[str, list], *, allow_query: bool = False) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        if allow_query:
            vals = query.get("token")
            if vals:
                return str(vals[-1] or "").strip()
        return ""

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._error(404, "NOT_FOUND", "接口不存在")

    def do_PATCH(self) -> None:  # noqa: N802
        self._error(404, "NOT_FOUND", "接口不存在")

    def do_DELETE(self) -> None:  # noqa: N802
        self._error(404, "NOT_FOUND", "接口不存在")

    def _dispatch(self, method: str) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if path.startswith("/mobile-api/"):
                self._handle_mobile_api(method, path, query)
            elif method in ("GET", "HEAD"):
                self._handle_mobile_static(path)
            else:
                self._error(404, "NOT_FOUND", "资源不存在")
        except LanAuthError as exc:
            self._error(401, exc.code, exc.message)
        except _PayloadTooLargeError as exc:
            self._error(413, "PAYLOAD_TOO_LARGE", str(exc))
        except db.ValidationError as exc:
            self._error(400, "INVALID_INPUT", str(exc))
        except db.NotFoundError as exc:
            self._error(404, "NOT_FOUND", str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            self._error(500, "INTERNAL_ERROR", f"局域网服务异常：{type(exc).__name__}")

    def _handle_mobile_static(self, path: str) -> None:
        entry = MOBILE_STATIC_ALLOWLIST.get(path)
        if entry is None:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        rel_name, mime = entry
        web_dir = Path(self.manager.ctx.web_dir).resolve()
        target = (web_dir / rel_name).resolve()
        try:
            target.relative_to(web_dir)
        except ValueError:
            self._error(404, "NOT_FOUND", "资源不存在")
            return
        if not target.is_file():
            self._error(404, "NOT_FOUND", "手机端页面尚未就绪")
            return
        self._send(200, target.read_bytes(), mime)

    def _handle_mobile_api(self, method: str, path: str, query: Dict[str, list]) -> None:
        if path == "/mobile-api/pair" and method == "POST":
            body = self._read_json()
            res = self.manager.consume_pair_token(
                str(body.get("pair_token") or ""),
                str(body.get("device_name") or ""),
            )
            self._json(200, res)
            return

        if path == "/mobile-api/session" and method == "GET":
            sess = self.manager.authenticate(self._bearer_token(query))
            meta = db.get_meta(self.manager.ctx.db_path)
            self._json(200, {
                "device_id": sess["device_id"],
                "device_name": sess["device_name"],
                "paired_at": sess["paired_at"],
                "expires_at": sess["expires_at"],
                "subjects": meta["subjects"],
                "question_types": meta["question_types"],
                "source_types": meta["inbox_source_types"],
                "source_type_labels": meta["inbox_source_type_labels"],
                "image_roles": meta["inbox_image_roles"],
                "image_role_labels": meta["inbox_image_role_labels"],
            })
            return

        if path == "/mobile-api/uploads" and method == "POST":
            sess = self.manager.authenticate(self._bearer_token(query))
            body = self._read_json(limit=_UPLOAD_LIMIT)
            saver = self.manager._upload_saver
            if saver is None:
                import server as srv_mod
                saver = srv_mod.save_uploaded_image
            saved = saver(self.manager.ctx, body)
            filename = saved["url"].split("/")[-1]
            self.manager.register_device_upload(sess["device_id"], filename)
            self._json(201, {
                "url": saved["url"],
                "mobile_url": f"/mobile-api/uploads/{filename}",
                "filename": filename,
                "size": saved["size"],
                "mime_type": saved["mime_type"],
            })
            return

        upload_match = _UPLOAD_GET_RE.match(path)
        if upload_match and method in ("GET", "HEAD"):
            sess = self.manager.authenticate(self._bearer_token(query, allow_query=True))
            fname = upload_match.group(1)
            if not self.manager.device_owns_file(sess["device_id"], fname):
                self._error(404, "NOT_FOUND", "图片不存在或无权访问")
                return
            uploads_dir = Path(self.manager.ctx.uploads_dir).resolve()
            target = (uploads_dir / fname).resolve()
            try:
                target.relative_to(uploads_dir)
            except ValueError:
                self._error(404, "NOT_FOUND", "图片不存在")
                return
            if not target.is_file():
                self._error(404, "NOT_FOUND", "图片不存在或已被清理")
                return
            ext = target.suffix.lower().lstrip(".")
            mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(ext, "application/octet-stream")
            self._send(200, target.read_bytes(), mime, {"Cache-Control": "private, no-store"})
            return

        if path == "/mobile-api/submissions":
            tok = self._bearer_token(query)
            sess = self.manager.authenticate(tok)
            if method == "POST":
                body = self._read_json()
                allowed = self.manager.allowed_urls_for_device(sess["device_id"])
                if "items" in body:
                    batch = db.create_inbox_batch(
                        self.manager.ctx.db_path,
                        body.get("items"),
                        origin="mobile",
                        origin_device_id=sess["device_id"],
                        origin_device_name=sess["device_name"],
                        allowed_urls=allowed,
                    )
                    self.manager.record_device_submissions(tok, batch["count"])
                    views = [db._to_mobile_submission_view(it, []) for it in batch["items"]]
                    self._json(201, {"batch_id": batch["batch_id"], "count": len(views), "items": views})
                else:
                    created = db.create_inbox_item(
                        self.manager.ctx.db_path,
                        body,
                        origin="mobile",
                        origin_device_id=sess["device_id"],
                        origin_device_name=sess["device_name"],
                        allowed_urls=allowed,
                    )
                    self.manager.record_device_submissions(tok, 1)
                    self._json(201, {
                        "batch_id": "",
                        "count": 1,
                        "items": [db._to_mobile_submission_view(created, [])],
                    })
                return
            if method == "GET":
                lim_vals = query.get("limit")
                lim = db._clean_int(lim_vals[-1], "条数上限", 1, 100, default=50) if lim_vals else 50
                data = db.list_device_submissions(self.manager.ctx.db_path, sess["device_id"], limit=lim)
                self._json(200, data)
                return

        sub_match = _ID_PATH_RE.match(path)
        if sub_match and method == "GET":
            sess = self.manager.authenticate(self._bearer_token(query))
            data = db.get_device_submission(self.manager.ctx.db_path, sess["device_id"], int(sub_match.group(1)))
            self._json(200, data)
            return

        self._error(404, "NOT_FOUND", "接口不存在")


class _PayloadTooLargeError(Exception):
    pass
