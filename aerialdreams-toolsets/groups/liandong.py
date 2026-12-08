"""Read-only public storefront reads for 链动小铺 (ldxp.cn / wzyp.cn).

Only anonymous POSTs to the platform's public ``shopApi``, each scoped to one
shop token. No login, no cookies, no redirects, no ordering or payment
endpoints. Every text field returned by the platform is untrusted and fenced.

The platform's edge escalates from per-request 403 to an IP-level 520 block
when hit in bursts (2026-11-28 incident), so requests are serialised behind
a minimum gap and the first block answer starts a cooldown during which no
request is sent at all.
"""

from __future__ import annotations

import json
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

from ..common.text import untrusted
from ..common.util import err, ok

HOST = "https://wzyp.cn"
TIMEOUT = 12
MAX_BYTES = 2000000
MIN_GAP = 1.0
JITTER = 1.0
COOLDOWN_SECONDS = 1800
GOODS_TYPES = ("card", "article", "resource", "equity")
MAX_PAGE = 50
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_KEYWORDS = 64

_API = "/shopApi/Shop/%s"
_TOKEN = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_AMBIGUOUS_MSG = "店铺链接不存在"

_now = time.monotonic
_sleep = time.sleep
_uniform = random.uniform
_lock = threading.Lock()
_state = {"last": 0.0, "blocked_until": 0.0}


class _Cooldown(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _reserve_slot() -> None:
    """Serialise calls behind MIN_GAP plus jitter; refuse during cooldown."""
    with _lock:
        now = _now()
        if now < _state["blocked_until"]:
            raise _Cooldown(_state["blocked_until"] - now)
        gap = _state["last"] + MIN_GAP + _uniform(0.0, JITTER) - now
        if gap > 0:
            _sleep(gap)
        _state["last"] = _now()


def _block() -> None:
    with _lock:
        _state["blocked_until"] = _now() + COOLDOWN_SECONDS


def _cooldown_error(seconds: float) -> str:
    until = datetime.now().timestamp() + seconds
    return ("链动小铺已触发限流，冷却至 %s（约 %d 分钟），期间不发送任何请求；"
            "不要改用其他方式重试" % (datetime.fromtimestamp(until).strftime("%H:%M:%S"),
                                   max(1, round(seconds / 60))))


def _request(path: str, body: dict):
    """One anonymous POST. Returns the raw bytes or an error string."""
    try:
        _reserve_slot()
    except _Cooldown as e:
        return None, err(_cooldown_error(float(e.args[0])))
    req = urllib.request.Request(
        HOST + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"User-Agent": _UA, "Content-Type": "application/json",
                 "Accept": "application/json",
                 "Referer": "%s/shop/%s" % (HOST, body.get("token", "")),
                 "Origin": HOST})
    try:
        response = _opener.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (403, 429) or e.code >= 500:
            _block()
            return None, err("链动小铺返回 HTTP %d，按平台限流处理：%s"
                          % (e.code, _cooldown_error(COOLDOWN_SECONDS)))
        return None, err("链动小铺返回 HTTP %d，未跟随重定向" % e.code)
    except socket.timeout:
        return None, err("链动小铺请求超时（%d 秒）" % TIMEOUT)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, err("链动小铺请求失败：%s" % type(e).__name__)
    try:
        if response.status != 200:
            return None, err("链动小铺返回 HTTP %d" % response.status)
        raw = response.read(MAX_BYTES + 1)
    finally:
        response.close()
    if len(raw) > MAX_BYTES:
        return None, err("链动小铺响应超过 %d 字节上限，已拒绝" % MAX_BYTES)
    return raw, None


def _call(path: str, body: dict):
    """POST and unwrap ``{code,msg,data}``; returns (data, error)."""
    raw, error = _request(path, body)
    if error is not None:
        return None, error
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None, err("链动小铺返回的不是 JSON（可能是拦截页）")
    if not isinstance(payload, dict) or isinstance(payload.get("code"), bool) \
            or not isinstance(payload.get("code"), int):
        return None, err("链动小铺返回缺少数字 code 字段")
    code = payload["code"]
    if code != 1:
        msg = untrusted(str(payload.get("msg") or "")[:80])
        hint = ""
        if _AMBIGUOUS_MSG in str(payload.get("msg") or "") and body.get("keywords"):
            hint = ("；该提示同样会在 keywords 命中平台敏感词黑名单时出现，"
                    "不能据此判断店铺已失效，去掉 keywords 再查一次可区分")
        return None, err("链动小铺业务错误（code=%d）：%s%s" % (code, msg, hint))
    return payload.get("data"), None


def _iso(value) -> str:
    try:
        return datetime.fromtimestamp(int(value)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _int_or_none(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _goods_type(args: dict):
    goods_type = args.get("goods_type")
    if goods_type not in GOODS_TYPES:
        return None, err("goods_type 必须为 card|article|resource|equity（见 info 的 counts）")
    return goods_type, None


def _shop_info(token: str, data):
    if not isinstance(data, dict) or not isinstance(data.get("nickname"), str):
        return err("链动小铺店铺信息缺少 nickname 字段（店铺不存在或接口变化）")
    custom = data.get("custom_status_msg")
    return ok({
        "platform": "链动小铺",
        "token": token,
        "shop_url": "%s/shop/%s" % (HOST, token),
        "nickname": untrusted(data["nickname"], 80),
        "description": untrusted(data.get("description"), 2000),
        "status": {
            "custom_status": _int_or_none(data.get("custom_status")),
            "custom_status_msg": untrusted(custom, 200) if custom else "",
        },
        "sell_count": _int_or_none(data.get("sell_count")),
        "deposit_money": _int_or_none(data.get("deposit_money")),
        "counts": {kind: _int_or_none(data.get("%s_count" % kind))
                   for kind in GOODS_TYPES},
        "counts_note": "各类型数量取自店铺档案；goods_total 为平台汇总值",
        "goods_total": _int_or_none(data.get("goods_count")),
        "created_at": _iso(data.get("create_time")),
        "auth_status": _int_or_none(data.get("auth_status")),
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "coverage_note": "只读公开店铺档案；不含联系方式，不涉及下单、支付或库存锁定。",
    })


def _categories(token: str, goods_type: str, data):
    if not isinstance(data, list):
        return err("链动小铺分类返回不是列表（接口变化）")
    items = []
    for row in data:
        if not isinstance(row, dict):
            continue
        items.append({"id": _int_or_none(row.get("id")),
                      "name": untrusted(row.get("name"), 80),
                      "goods_count": _int_or_none(row.get("goods_count"))})
    return ok({
        "token": token, "goods_type": goods_type, "categories": items,
        "next": "goods 需要 categories 返回的真实 category_id；category_id=-1 返回空列表",
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    })


def _goods(token: str, args: dict, data):
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        return err("链动小铺商品列表缺少 list 字段（接口变化）")
    items = []
    for row in data["list"][:MAX_PAGE_SIZE]:
        if not isinstance(row, dict):
            continue
        extend = row.get("extend") if isinstance(row.get("extend"), dict) else {}
        category = row.get("category") if isinstance(row.get("category"), dict) else {}
        items.append({
            "goods_key": row.get("goods_key") if isinstance(row.get("goods_key"), str) else "",
            "name": untrusted(row.get("name"), 200),
            "price": row.get("price") if isinstance(row.get("price"), (int, float))
            and not isinstance(row.get("price"), bool) else None,
            "market_price": _int_or_none(row.get("market_price")),
            "stock_count": _int_or_none(extend.get("stock_count")),
            "category": untrusted(category.get("name"), 80) if category.get("name") else "",
            "created_at": _iso(row.get("create_time")),
        })
    return ok({
        "token": token,
        "goods_type": args.get("goods_type"),
        "category_id": args["category_id"],
        "keywords": args.get("keywords") or "",
        "page": args.get("page"),
        "page_size": args.get("page_size"),
        "total": _int_or_none(data.get("total")),
        "returned": len(items),
        "items": items,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "coverage_note": "仅该分类该页的在售列表；单品无销量字段，销量只有店铺级。",
    })


def handler(args: dict, **kwargs) -> str:
    action = args.get("action")
    if action not in ("info", "categories", "goods"):
        return err("action 必须为 info|categories|goods")
    token = args.get("token")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return err("token 必须是 1..32 位字母、数字或下划线（取自 wzyp.cn/shop/<token>）")
    goods_type = None
    if action in ("categories", "goods"):
        goods_type, error = _goods_type(args)
        if error:
            return error
    body = {"token": token}
    if action == "goods":
        category_id = args.get("category_id")
        if not isinstance(category_id, int) or isinstance(category_id, bool) \
                or not 1 <= category_id <= 10 ** 12:
            return err("category_id 必须是 categories 返回的正整数分类 ID")
        page = args.get("page", 1)
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= MAX_PAGE:
            return err("page 必须是 1..%d 的整数" % MAX_PAGE)
        page_size = args.get("page_size", DEFAULT_PAGE_SIZE)
        if isinstance(page_size, bool) or not isinstance(page_size, int) \
                or not 1 <= page_size <= MAX_PAGE_SIZE:
            return err("page_size 必须是 1..%d 的整数" % MAX_PAGE_SIZE)
        keywords = args.get("keywords") or ""
        if not isinstance(keywords, str) or len(keywords) > MAX_KEYWORDS:
            return err("keywords 必须是不超过 %d 字符的字符串" % MAX_KEYWORDS)
        args = dict(args, page=page, page_size=page_size)
        body.update({"keywords": keywords, "category_id": category_id,
                     "goods_type": goods_type, "current": page, "pageSize": page_size})
    elif action == "categories":
        body["goods_type"] = goods_type
    data, error = _call(_API % ("info" if action == "info" else
                                "categoryList" if action == "categories" else "goodsList"), body)
    if error is not None:
        return error
    if action == "info":
        return _shop_info(token, data)
    if action == "categories":
        return _categories(token, goods_type, data)
    return _goods(token, args, data)


TOOL = (
    "liandong_shop", handler, {
        "action": {"type": "string", "enum": ["info", "categories", "goods"],
                   "description": "info=店铺档案；categories=某货架类型的分类；goods=某分类一页商品"},
        "token": {"type": "string",
                  "description": "链动小铺店铺 token，取自 wzyp.cn/shop/<token>"},
        "goods_type": {"type": "string", "enum": list(GOODS_TYPES),
                       "description": "categories/goods 必填：货架类型；info 的 counts 给出各类型数量"},
        "category_id": {"type": "integer",
                        "description": "goods 必填：categories 返回的分类 ID（-1 或缺失会得到空列表）"},
        "keywords": {"type": "string",
                     "description": "goods 可选：店内在售筛选词，≤64 字符；命中平台敏感词黑名单时返回「店铺链接不存在」而非空结果"},
        "page": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE,
                 "description": "goods 可选：页码，默认 1"},
        "page_size": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE,
                      "description": "goods 可选：每页条数，默认 20，上限 100"},
    }, ["action", "token"],
    "链动小铺公开店铺只读：按店铺 token 读取店铺档案（info）、某货架类型的分类（categories）"
    "和某分类的一页在售商品（goods）。匿名请求，不带 Cookie、不跟随重定向；"
    "不含联系方式，不涉及搜索店铺、下单、支付或库存锁定。调用之间至少间隔 1 秒；"
    "收到限流后进入 30 分钟冷却。"
)
