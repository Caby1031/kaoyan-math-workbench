"""Windows DPAPI 密钥加密存储（零第三方依赖）。

仅在本机当前 Windows 用户上下文加解密，密钥文件存放于 ``data/ai_secret.dpapi``，
并与创建/保存时所在的 ``base_url`` 归一化来源主机（``scheme://host[:port]``）强绑定：
- 更换中转来源主机（或备份导入改变了 ``base_url``）时，绝不把旧来源密钥自动转带到新来源；
- 密钥绝不写入 SQLite 数据库、备份 JSON、普通日志文件或错误响应。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

_ENTROPY = b"math-study-workbench-v2-ai-key"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class SecretStoreError(RuntimeError):
    """Windows DPAPI 加解密或文件访问失败。"""


class SecretOriginMismatchError(SecretStoreError):
    """当前请求的目标来源主机与已存密钥绑定来源不一致，禁止跨来源转带密钥。"""


class _DATA_BLOB(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def is_dpapi_available() -> bool:
    return (
        os.name == "nt"
        and hasattr(ctypes, "windll")
        and hasattr(ctypes.windll, "crypt32")
        and hasattr(ctypes.windll, "kernel32")
    )


def normalize_origin(base_url: Optional[str]) -> str:
    """将 URL 归一化为 scheme://host[:port]，忽略路径/查询/默认端口。"""
    text = str(base_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("中转接口地址必须为合法的 http:// 或 https:// 地址")
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("中转接口地址端口非法") from exc
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _make_blob(raw: bytes) -> tuple[_DATA_BLOB, Optional[ctypes.Array]]:
    if not raw:
        return _DATA_BLOB(0, None), None
    buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
    return _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def protect_bytes(data: bytes) -> bytes:
    """使用当前 Windows 用户凭据通过 DPAPI 加密字节流。"""
    if not isinstance(data, (bytes, bytearray)):
        raise SecretStoreError("待加密数据必须是字节串")
    if not is_dpapi_available():
        raise SecretStoreError("当前系统不支持 Windows DPAPI 密钥保护")

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _in_buf = _make_blob(bytes(data))
    ent_blob, _ent_buf = _make_blob(_ENTROPY)
    out_blob = _DATA_BLOB()

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "math-study-workbench-v2",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.GetLastError()
        raise SecretStoreError(f"DPAPI 加密密钥失败（系统错误码 {err}）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(blob: bytes) -> bytes:
    """解密由 protect_bytes 生成的 DPAPI 密文。"""
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        raise SecretStoreError("密文文件为空或损坏")
    if not is_dpapi_available():
        raise SecretStoreError("当前系统不支持 Windows DPAPI 密钥保护")

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob, _in_buf = _make_blob(bytes(blob))
    ent_blob, _ent_buf = _make_blob(_ENTROPY)
    out_blob = _DATA_BLOB()

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.GetLastError()
        raise SecretStoreError(f"DPAPI 解密密钥失败，可能不是原 Windows 账户或密文已损坏（错误码 {err}）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def save_secret(path: Path | str, secret: str, *, bound_origin: str = "") -> str:
    text = (secret or "").strip()
    if not text:
        raise SecretStoreError("API 密钥不能为空")
    norm_origin = normalize_origin(bound_origin) if str(bound_origin or "").strip() else ""
    payload = json.dumps(
        {"v": 2, "api_key": text, "bound_origin": norm_origin},
        ensure_ascii=False,
    ).encode("utf-8")
    encrypted = protect_bytes(payload)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(encrypted)
        os.replace(str(tmp), str(target))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return norm_origin


def load_secret_record(path: Path | str) -> Optional[Dict[str, str]]:
    target = Path(path)
    if not target.is_file():
        return None
    raw = target.read_bytes()
    if not raw:
        return None
    plain = unprotect_bytes(raw).decode("utf-8").strip()
    if not plain:
        return None
    if plain.startswith("{"):
        try:
            obj = json.loads(plain)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("api_key"), str):
            key = obj["api_key"].strip()
            if not key:
                return None
            return {
                "api_key": key,
                "bound_origin": str(obj.get("bound_origin") or "").strip(),
            }
    return {"api_key": plain, "bound_origin": ""}


def load_secret(path: Path | str) -> Optional[str]:
    rec = load_secret_record(path)
    return rec["api_key"] if rec else None


def load_secret_for_url(path: Path | str, target_url: str) -> Optional[str]:
    """仅当已存密钥与 target_url 所属来源完全一致时才返回明文密钥。"""
    rec = load_secret_record(path)
    if rec is None:
        return None
    target_origin = normalize_origin(target_url)
    bound_origin = rec.get("bound_origin") or ""
    if not bound_origin or not target_origin or bound_origin != target_origin:
        raise SecretOriginMismatchError(
            "当前中转接口来源与已存密钥所属来源不一致，请重新填写该来源的 API 密钥"
        )
    return rec["api_key"]


def delete_secret(path: Path | str) -> bool:
    target = Path(path)
    if target.exists():
        target.unlink()
        return True
    return False


def has_secret(path: Path | str) -> bool:
    target = Path(path)
    return target.is_file() and target.stat().st_size > 0


def mask_secret(secret: Optional[str]) -> str:
    text = (secret or "").strip()
    if not text:
        return ""
    if len(text) <= 6:
        return "*" * len(text)
    if len(text) <= 10:
        return text[:2] + "••••" + text[-2:]
    return text[:3] + "••••" + text[-4:]


def scrub_secret(message: str, secret: Optional[str]) -> str:
    """从异常/日志字符串中彻底抹除 API 密钥及脱敏子串。"""
    text = str(message or "")
    key = (secret or "").strip()
    if key and key in text:
        text = text.replace(key, "[已隐藏密钥]")
    return text
