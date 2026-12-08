"""``xiaohongshu`` group: read-only me/search/detail via an isolated side-env.

Default off (``group_xiaohongshu_enabled``); requires ``xiaohongshu.cookie_json_path``
pointing at a read-only Cookie export.  All platform traffic runs inside the PM
side-env ``aerialdreams-xhs`` (xhshow + httpx); this module only loads the
Cookie, validates arguments and shapes the JSON answer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from typing import Optional

from ..common import config
from ..common import sideenv
from ..common.text import untrusted
from ..common.util import err, ok

TOOLSET = "xiaohongshu"
SIDENV = "aerialdreams-xhs"
REQUIREMENTS = ["xhshow==0.2.0", "httpx>=0.28,<1"]
WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common", "xhs_worker.py")
SORTS = ("general", "time", "popularity_descending")
REQUIRED_COOKIES = ("a1", "webId", "web_session")
_COOKIE_NAME = re.compile(r"^[A-Za-z0-9_!#$%&'*+.^`|~-]+$")
_BAD_CHARS = ("\r", "\n", ";", " ", "\t")
_DOMAIN = "xiaohongshu.com"
_TITLE_LIMIT = 200
_DESC_LIMIT = 2000

# ---------------------------------------------------------------------------
# 同账号跨 worker 有界串行（内存 + 磁盘双层节流，stdlib，无新依赖）
# 内存层：进程内按账号互斥；磁盘层：plugin-data 下按账号指纹的锁文件，
# 跨进程（多个 Hermes 实例/worker）同样串行。锁超时响亮拒绝，不静默排队。
# ---------------------------------------------------------------------------
LOCK_TIMEOUT = 30.0      # 等锁上限（秒）：超过即拒绝，绝不无限排队
_LOCK_POLL = 0.2         # 抢锁轮询间隔
_LOCK_STALE = 180.0      # 锁文件超过此时长视为陈旧（worker 硬超时 90s + 余量）
_MEM_LOCKS: dict = {}    # account_id -> threading.Lock
_MEM_GUARD = threading.Lock()


def _account_id(cookies: dict) -> str:
    """账号指纹：web_session+a1 的 sha256 前 16 位（不落 Cookie 原文）。"""
    material = "%s|%s" % (cookies.get("web_session", ""), cookies.get("a1", ""))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _mem_lock(account_id: str):
    with _MEM_GUARD:
        lock = _MEM_LOCKS.get(account_id)
        if lock is None:
            lock = threading.Lock()
            _MEM_LOCKS[account_id] = lock
        return lock


def _lock_path(account_id: str) -> str:
    return os.path.join(config.plugin_data_dir(), "xhs_lock_%s.json" % account_id)


def _read_lock(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _take_file_lock(path: str) -> bool:
    """O_EXCL 原子创建锁文件；已存在时只回收陈旧锁（持有者可能已崩溃）。"""
    payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        info = _read_lock(path)
        ts = float((info or {}).get("ts") or 0)
        if info is not None and time.time() - ts <= _LOCK_STALE:
            return False
        try:
            os.remove(path)   # 陈旧锁：清理后重试一次原子创建
        except OSError:
            return False
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            return False
    except OSError:
        return False
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
    except OSError:
        return False
    return True


def _acquire_account(cookies: dict) -> tuple:
    """同账号双层抢锁；超时返回 (None, 错误文案)，绝不静默排队过久。"""
    account_id = _account_id(cookies)
    deadline = time.time() + LOCK_TIMEOUT
    mem = _mem_lock(account_id)
    if not mem.acquire(timeout=max(0.0, deadline - time.time())):
        return None, ("同账号已有小红书请求在进行，等锁超过 %.0f 秒，拒绝本次调用；"
                      "请稍后重试（同账号跨 worker 串行）" % LOCK_TIMEOUT)
    path = _lock_path(account_id)
    while not _take_file_lock(path):
        if time.time() >= deadline:
            mem.release()
            return None, ("同账号已有小红书请求在进行（跨进程锁），等锁超过 %.0f 秒，"
                          "拒绝本次调用；请稍后重试（同账号跨 worker 串行）" % LOCK_TIMEOUT)
        time.sleep(_LOCK_POLL)
    return (mem, path), ""


def _release_account(held) -> None:
    mem, path = held
    try:
        os.remove(path)
    except OSError:
        pass
    mem.release()


def cookie_json_path() -> str:
    """Read-only export path; ``~``/env expanded, relative anchored at HERMES_HOME."""
    value = str(config.cfg("xiaohongshu.cookie_json_path", "") or "").strip()
    if not value:
        return ""
    expanded = os.path.expandvars(os.path.expanduser(value))
    if not os.path.isabs(expanded):
        expanded = os.path.join(config.home() or os.getcwd(), expanded)
    return os.path.abspath(expanded)


def _domain_ok(domain) -> bool:
    host = str(domain or "").lower().strip().lstrip(".")
    return host == _DOMAIN or host.endswith("." + _DOMAIN)


def _pairs_from(data) -> list:
    """Normalize Cookie-Editor list / {cookies:[...]} / name-value map / Cookie string.

    Cookie-Editor rows are kept only when their ``domain`` is xiaohongshu.com.
    The map / Cookie-string formats carry no domain, so a malformed row is
    dropped silently (never echoed: values are credentials).
    """
    source = data.get("cookies") if isinstance(data, dict) and isinstance(data.get("cookies"), list) else data
    pairs = []
    if isinstance(source, list):
        for row in source:
            if not isinstance(row, dict) or row.get("name") is None or row.get("value") is None:
                continue
            if not _domain_ok(row.get("domain")):
                continue
            pairs.append((str(row["name"]), str(row["value"])))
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
    return pairs


def load_cookies() -> tuple:
    """Return (cookie_dict, error).  An explicit-but-unusable path never falls back."""
    path = cookie_json_path()
    if not path:
        return None, ("未配置登录态：请设置 xiaohongshu.cookie_json_path 指向只读 Cookie 导出文件"
                      "（需 a1/webId/web_session）")
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return None, "Cookie JSON 不可用：%s（%s）；请检查 xiaohongshu.cookie_json_path" % (path, type(e).__name__)
    pairs = _pairs_from(data)
    clean = {}
    for name, value in pairs:
        name = name.strip()
        if not _COOKIE_NAME.fullmatch(name):
            continue
        if any(ch in value for ch in _BAD_CHARS) or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            continue
        clean[name] = value
    missing = [name for name in REQUIRED_COOKIES if not clean.get(name)]
    if missing:
        return None, "Cookie 文件缺少必需字段：%s（%s）" % ("、".join(missing), path)
    return clean, ""


def _int_in(args: dict, key: str, low: int, high: int, default: int) -> tuple:
    raw = args.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        return None, "%s 必须是 %d..%d" % (key, low, high)
    return raw, ""


def _validate(args: dict) -> tuple:
    """Return (worker_payload, error) without touching Cookie or side-env."""
    action = args.get("action")
    if not isinstance(action, str) or action not in ("me", "search", "detail"):
        return None, "action 必须是 me|search|detail（只读）"
    payload = {"action": action}
    if action == "search":
        keyword = args.get("keyword")
        if not isinstance(keyword, str) or not keyword.strip():
            return None, "search 需要 keyword"
        page, e1 = _int_in(args, "page", 1, 2, 1)
        size, e2 = _int_in(args, "page_size", 1, 20, 20)
        sort = args.get("sort", "general")
        if sort is None:
            sort = "general"
        error = e1 or e2
        if not error and (not isinstance(sort, str) or sort not in SORTS):
            error = "sort 必须是 general|time|popularity_descending"
        if error:
            return None, error
        payload.update(keyword=keyword.strip(), page=page, page_size=size, sort=sort)
    elif action == "detail":
        note_id = args.get("note_id")
        token = args.get("xsec_token")
        if not isinstance(note_id, str) or not note_id.strip():
            return None, "detail 需要 note_id"
        if not isinstance(token, str) or not token.strip():
            return None, ("detail 必须同时提供搜索下发的 xsec_token（拒绝裸 note_id；"
                          "先 xhs search 再把返回的 note_id+xsec_token 一起传入）")
        payload.update(note_id=note_id.strip(), xsec_token=token.strip())
    return payload, ""


def _shape(data: dict, action: str = "search") -> dict:
    """Fence UGC text (title/nickname/desc/ip); IDs, numbers, times stay raw.

    Only the listed fields survive, so raw platform payloads (and any comment
    bodies in a feed response) never reach the model unshaped.
    """
    data = data if isinstance(data, dict) else {}
    if action == "me":
        return {
            "nickname": untrusted(data.get("nickname")),
            "user_id": data.get("user_id"),
            "red_id": data.get("red_id"),
        }
    if action == "detail":
        items = data.get("items")
        item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
        user = item.get("user") or {}
        interact = item.get("interact_info") or {}
        return {"note": {
            "note_id": item.get("note_id"),
            "title": untrusted(item.get("title"), limit=_TITLE_LIMIT),
            "desc": untrusted(item.get("desc"), limit=_DESC_LIMIT),
            "time": item.get("time"),
            "ip_location": item.get("ip_location"),
            "nickname": untrusted(user.get("nickname")),
            "user_id": user.get("user_id"),
            "liked_count": interact.get("liked_count"),
            "collected_count": interact.get("collected_count"),
            "comment_count": interact.get("comment_count"),
        }}
    notes = []
    items = data.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        card = item.get("note_card") or {}
        user = card.get("user") or {}
        notes.append({
            "note_id": item.get("id"),
            "xsec_token": item.get("xsec_token"),
            "title": untrusted(card.get("display_title"), limit=_TITLE_LIMIT),
            "nickname": untrusted(user.get("nickname")),
            "liked_count": (card.get("interact_info") or {}).get("liked_count"),
        })
    return {"notes": notes}


def handler(args: dict, **kwargs) -> str:
    args = args if isinstance(args, dict) else {}
    payload, error = _validate(args)
    if error:
        return err(error)
    cookies, error = load_cookies()
    if error:
        return err(error)
    # 同账号跨 worker 有界串行：抢不到锁（超时）响亮拒绝，不并发起 worker
    held, error = _acquire_account(cookies)
    if error:
        return err(error)
    try:
        interpreter = sideenv.environment_interpreter(SIDENV, REQUIREMENTS, allow_install=True)
        if not interpreter:
            return err("隔离环境 %s 不可用（需 %s；自动创建失败）" % (SIDENV, ", ".join(REQUIREMENTS)))
        try:
            result = sideenv.run_worker(interpreter, WORKER, dict(payload, cookies=cookies), timeout=90)
        except Exception as e:
            return err("side-env worker 失败：%s" % _redact(str(e), cookies))
    finally:
        _release_account(held)
    if not isinstance(result, dict) or not result.get("ok"):
        message = _redact(str((result or {}).get("error") if isinstance(result, dict)
                              else "worker 无返回") or "worker 无返回", cookies)
        code = result.get("platform_code") if isinstance(result, dict) else None
        if code is not None:
            return err("%s；platform_code=%s（不自动重试）" % (message, code))
        return err(message)
    data = result.get("data") or {}
    return ok({"action": payload["action"], "data": _shape(data, payload["action"])})




def _redact(text: str, cookies: dict) -> str:
    out = str(text or "")
    for name, value in (cookies or {}).items():
        if value:
            out = out.replace(str(value), "<%s>" % name)
    return out


_TOOLS = [
    ("xhs", handler, {
        "action": {"type": "string", "enum": ["me", "search", "detail"],
                   "description": "me=登录态自检；search=关键词搜笔记；detail=单篇笔记正文"},
        "keyword": {"type": "string", "description": "search 必填：关键词"},
        "page": {"type": "integer", "description": "search：页码 1..2（默认 1）"},
        "page_size": {"type": "integer", "description": "search：每页 1..20（默认 20）"},
        "sort": {"type": "string", "enum": ["general", "time", "popularity_descending"],
                 "description": "search：排序（默认 general；时间线用 time）"},
        "note_id": {"type": "string", "description": "detail：搜索结果下发的 note_id"},
        "xsec_token": {"type": "string", "description": "detail：与 note_id 配对的 xsec_token（拒绝裸 ID）"},
    }, ["action"],
     "小红书只读：me（登录态自检）/search（关键词搜笔记，page 1..2、page_size 1..20、sort general|time|popularity_descending）"
     "/detail（note_id+xsec_token，拒绝裸 ID）。需配置 xiaohongshu.cookie_json_path；不提供评论、创作者页或任何写操作。"),
]


def register(ctx) -> None:
    for name, handler_fn, props, required, desc in _TOOLS:
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=handler_fn, description=desc, emoji="📕")
