"""Xiaohongshu side-env worker (runs in PM env ``aerialdreams-xhs`` with xhshow + httpx).

Reads one JSON request from stdin (cookies included, never argv), signs it with
xhshow, performs exactly ONE HTTP request, writes one JSON line to stdout.
Cookies never appear in output, errors or logs.  Module is executed directly by
``sideenv.run_worker`` with ``-I``, so it must not use relative imports.
"""

from __future__ import annotations

import json
import random
import sys
import time

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HOST = "https://edith.xiaohongshu.com"
SORTS = ("general", "time", "popularity_descending")
REQUIRED_COOKIES = ("a1", "webId", "web_session")
RATE_RANGE = (4, 9)
TIMEOUT = 20


def _fail(error: str, **extra) -> dict:
    return {"ok": False, "error": str(error)[:300], **extra}


def _redact(text, cookies: dict) -> str:
    out = str(text or "")
    for name, value in (cookies or {}).items():
        if value:
            out = out.replace(str(value), "<%s>" % name)
    return out


def _validate(payload: dict) -> tuple:
    """Return (cookies, error).  Refuses before any network call."""
    cookies = payload.get("cookies")
    if not isinstance(cookies, dict):
        return None, "缺少登录 Cookie"
    missing = [name for name in REQUIRED_COOKIES if not str(cookies.get(name) or "").strip()]
    if missing:
        return None, "Cookie 缺少必需字段：%s" % "、".join(missing)
    return {str(k): str(v) for k, v in cookies.items()}, ""


def _rate_wait() -> float:
    seconds = random.uniform(*RATE_RANGE)
    time.sleep(seconds)
    return seconds


def _cookie_fingerprint(cookies: dict) -> str:
    """账号指纹（sha256 前 16 位）：只用作节流账本键，绝不落 Cookie 原文。

    同账号的「跨 worker 有界串行 + 等锁超时响亮拒绝」由组层的内存锁 + 磁盘锁
    双层承担（groups/xiaohongshu.py::_acquire_account，stdlib、无新依赖）。
    worker 以 -I 独立进程运行、一次调用一个进程，进程内不再重复造跨进程状态；
    这里只保留账号指纹助手，供节流/诊断按键复用，每次调用仍走 _rate_wait 的
    4–9 秒随机间隔。
    """
    import hashlib
    material = "%s|%s" % (cookies.get("web_session", ""), cookies.get("a1", ""))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _search_notes(payload: dict, xhs) -> tuple:
    keyword = str(payload.get("keyword") or "").strip()
    if not keyword:
        raise ValueError("keyword 必填")
    page = payload.get("page", 1)
    page_size = payload.get("page_size", 20)
    sort = str(payload.get("sort") or "general")
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 2:
        raise ValueError("page 必须是 1..2")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 20:
        raise ValueError("page_size 必须是 1..20")
    if sort not in SORTS:
        raise ValueError("sort 必须是 general|time|popularity_descending")
    uri = "/api/sns/web/v1/search/notes"
    body = {"keyword": keyword, "page": page, "page_size": page_size,
            "search_id": xhs.get_search_id(), "sort": sort, "note_type": 0}
    return uri, body


def main() -> dict:
    cookies: dict = {}
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            raise ValueError("请求必须是 JSON 对象")
        cookies, error = _validate(payload)
        if error:
            raise ValueError(error)
        action = str(payload.get("action") or "")
        # Exactly one signed request; import lazily so a missing dependency
        # fails as a redacted worker error instead of a traceback leak.
        import httpx  # noqa: WPS433
        from xhshow import Xhshow

        _rate_wait()
        xhs = Xhshow()
        with httpx.Client(timeout=TIMEOUT, headers={"user-agent": UA}, cookies=cookies) as cli:
            if action == "me":
                uri = "/api/sns/web/v2/user/me"
                headers = xhs.sign_headers_get(uri, cookies=dict(cli.cookies))
                resp = cli.get(HOST + uri, headers=headers)
            elif action == "search":
                uri, body = _search_notes(payload, xhs)
                headers = xhs.sign_headers_post(uri, cookies=dict(cli.cookies), payload=body)
                headers.update({"content-type": "application/json;charset=UTF-8",
                                "referer": "https://www.xiaohongshu.com/",
                                "origin": "https://www.xiaohongshu.com"})
                resp = cli.post(HOST + uri, content=json.dumps(body, separators=(",", ":"),
                                                               ensure_ascii=False).encode("utf-8"),
                                headers=headers)
            elif action == "detail":
                note_id = str(payload.get("note_id") or "").strip()
                token = str(payload.get("xsec_token") or "").strip()
                if not note_id or not token:
                    raise ValueError("detail 必须同时提供 note_id 与搜索下发的 xsec_token（拒绝裸 ID）")
                params = {"source_note_id": note_id, "xsec_token": token, "xsec_source": "pc_search"}
                uri = "/api/sns/web/v1/feed"
                headers = xhs.sign_headers_get(uri, cookies=dict(cli.cookies), params=params)
                resp = cli.get(HOST + uri, params=params, headers=headers)
            else:
                raise ValueError("不支持的 action（只读：me/search/detail）")
        try:
            body = resp.json()
        except ValueError:
            raise ValueError("平台返回非 JSON（HTTP %s）" % resp.status_code)
        if not isinstance(body, dict):
            raise ValueError("平台返回格式异常")
        code = body.get("code")
        if code != 0:
            return _fail("小红书平台错误 code=%s：%s" % (code, _redact(body.get("msg"), cookies)),
                         platform_code=code)
        return {"ok": True, "data": body.get("data") or {}, "http_status": resp.status_code}
    except Exception as e:  # every failure path must end in a JSON line, never a traceback
        return _fail("%s: %s" % (type(e).__name__, _redact(e, cookies)), kind=type(e).__name__)


def _emit(result: dict) -> None:
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    _emit(main())
