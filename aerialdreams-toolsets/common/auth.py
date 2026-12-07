"""Bilibili credentials: read-only browser JSON export or QR credential store."""

from __future__ import annotations

import json
import os
import re
from typing import Optional

from . import config

CRED_FILE = "credential.json"

_COOKIE_KEYS = ("sessdata", "bili_jct", "buvid3", "dedeuserid", "dedeuserid_ckmd5")
_COOKIE_NAME = re.compile(r"^[A-Za-z0-9_!#$%&'*+.^`|~-]+$")
# 会打穿 HTTP 协议层的字符：换行/回车/分号（Cookie 分隔符）/空白/控制字符
_BAD_CHARS = ("\r", "\n", ";", " ", "\t")
_LAST = {"warns": []}


def cred_path() -> str:
    return os.path.join(config.plugin_data_dir(), CRED_FILE)


def cookie_json_path() -> str:
    """Read-only export path; relative values are anchored at HERMES_HOME."""
    value = str(config.cfg("bilibili.cookie_json_path", "") or "").strip()
    if not value:
        return ""
    expanded = os.path.expandvars(os.path.expanduser(value))
    if not os.path.isabs(expanded):
        expanded = os.path.join(config.home(), expanded)
    return os.path.abspath(expanded)


def active_cred_path() -> str:
    return cookie_json_path() or cred_path()


def _dirty(value: str) -> bool:
    """凭证值是否脏：含换行/分号/空白/控制字符（会让 urllib 在协议层抛错，像网络坏了）。"""
    for ch in value:
        if ch in _BAD_CHARS or ord(ch) < 32 or ord(ch) == 127:
            return True
    return False


def _clean(cred: dict) -> tuple:
    """丢掉脏 cookie 值；返回 (干净 dict, 警告列表)。"""
    clean = dict(cred)
    warns = []
    for name in _COOKIE_KEYS:
        raw = clean.get(name)
        if raw is None or str(raw) == "":
            continue
        value = str(raw)
        if _dirty(value):
            clean.pop(name, None)
            warns.append("credential.json 里 %s 字段非法（含换行/分号/空白/控制字符），已丢弃该 cookie" % name)
        else:
            clean[name] = value
    return clean, warns


def cred_warnings() -> list:
    """最近一次 load_cred 丢了哪些脏字段（空列表＝凭证干净）。"""
    return list(_LAST["warns"])


def _external_cred(data) -> tuple:
    """Normalize Cookie-Editor/list, {cookies:[...]}, mapping or cookie string."""
    source = data.get("cookies") if isinstance(data, dict) and isinstance(data.get("cookies"), list) else data
    pairs = []
    if isinstance(source, list):
        for row in source:
            if isinstance(row, dict) and row.get("name") and row.get("value") is not None:
                pairs.append((str(row.get("name")), str(row.get("value"))))
    elif isinstance(source, dict):
        cookie_text = source.get("cookie") or source.get("Cookie")
        if isinstance(cookie_text, str):
            for part in cookie_text.split(";"):
                if "=" in part:
                    name, value = part.strip().split("=", 1)
                    pairs.append((name, value))
        else:
            for name, value in source.items():
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    pairs.append((str(name), str(value)))
    warns = []
    clean_pairs = {}
    for name, value in pairs:
        name = name.strip()
        if not _COOKIE_NAME.fullmatch(name) or _dirty(value):
            warns.append("导出的 Cookie 中有非法名或值，已丢弃一条")
            continue
        clean_pairs[name] = value
    lower = {name.lower(): value for name, value in clean_pairs.items()}
    cred = {
        "sessdata": lower.get("sessdata", ""),
        "bili_jct": lower.get("bili_jct", ""),
        "buvid3": lower.get("buvid3", ""),
        "dedeuserid": lower.get("dedeuserid", ""),
        "dedeuserid_ckmd5": lower.get("dedeuserid__ckmd5", ""),
        "_cookie_pairs": list(clean_pairs.items()),
    }
    return cred, warns


def _load_external(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        _LAST["warns"] = ["Cookie JSON 读取失败：%s" % type(e).__name__]
        return None
    cred, warns = _external_cred(data)
    if not cred.get("sessdata"):
        warns.append("文件缺少有效的 SESSDATA")
        _LAST["warns"] = warns
        return None
    _LAST["warns"] = warns
    return cred


def load_cred() -> Optional[dict]:
    external = cookie_json_path()
    if external:
        return _load_external(external)
    path = cred_path()
    if not os.path.exists(path):
        _LAST["warns"] = []
        return None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    clean, warns = _clean(data)
    _LAST["warns"] = warns
    if not clean.get("sessdata"):
        return None
    return clean


def save_cred(data: dict) -> str:
    path = cred_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def cookie_header(cred: Optional[dict] = None) -> str:
    """拼 Cookie 头：脏值一律跳过，绝不把换行/分号塞进请求头（保持返回 str）。"""
    c = cred or load_cred()
    if not c:
        return ""
    clean, _warns = _clean(c)
    external_pairs = clean.get("_cookie_pairs") or []
    if external_pairs:
        return "; ".join("%s=%s" % (name, value) for name, value in external_pairs)
    parts = []
    for name, value in (("SESSDATA", clean.get("sessdata")),
                        ("bili_jct", clean.get("bili_jct")),
                        ("buvid3", clean.get("buvid3")),
                        ("DedeUserID", clean.get("dedeuserid")),
                        ("DedeUserID__ckMd5", clean.get("dedeuserid_ckmd5"))):
        if value:
            parts.append("%s=%s" % (name, value))
    return "; ".join(parts)


def csrf(cred: Optional[dict] = None) -> str:
    c = cred or load_cred() or {}
    value = str(c.get("bili_jct", "") or "")
    return "" if _dirty(value) else value


def headers(cred: Optional[dict] = None) -> dict:
    ck = cookie_header(cred)
    return {"Cookie": ck} if ck else {}


def require_cred() -> tuple:
    """Return (cred, error_string), without ever exposing cookie values."""
    cred = load_cred()
    if not cred:
        warns = cred_warnings()
        external = cookie_json_path()
        if external:
            detail = "；".join(warns) or "文件不可用"
            return None, ("Cookie JSON 不可用：%s（%s）。请检查 bilibili.cookie_json_path；"
                          "文件需含 SESSDATA，导出文件不会被回写" % (external, detail))
        if warns:
            return None, ("凭证文件异常：%s；请重新 bili_login 或手工修 credential.json"
                          % "；".join(warns))
        return None, "未登录：配置 bilibili.cookie_json_path，或先调用 bili_login 扫码登录"
    return cred, ""