"""``commerce-read`` group: one read-only tool per commerce platform.

Each platform sits behind its own ``commerce.<platform>_enabled`` switch.
``jd_shop`` does one anonymous GET of a known shop's mall.jd.com homepage;
``liandong_shop`` reads the public 链动小铺 storefront API by shop token. No
cookies, no redirects, no script execution, no fallback to search engines.
Platforms without a verified anonymous read path register a placeholder that
only explains what is missing.
"""

from __future__ import annotations

import re
import socket
import urllib.error
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ..common import config
from ..common.text import untrusted
from ..common.util import err, ok

TOOLSET = "commerce-read"
TIMEOUT = 12
MAX_BYTES = 2000000

_TITLE_SUFFIX = " - 京东"
_ITEM_PATH = re.compile(r"^/(\d{1,30})\.html$")
_SHOP_ID = re.compile(r"^[0-9]{1,20}$")


class ShopPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title = ""
        self.item_ids = {}

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag == "a":
            href = dict(attrs).get("href") or ""
            url = urlsplit(urljoin("https://mall.jd.com/", href))
            match = _ITEM_PATH.match(url.path)
            if url.scheme in ("http", "https") and url.netloc == "item.jd.com" and match:
                self.item_ids[match.group(1)] = None

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data


def parse_shop(text: str):
    """Return (shop_name, item_ids) or None when required fields are missing."""
    page = ShopPage()
    page.feed(text)
    page.close()
    title = " ".join(page.title.split())
    if not title.endswith(_TITLE_SUFFIX) or not page.item_ids:
        return None
    name = title[: -len(_TITLE_SUFFIX)].strip()
    if not name:
        return None
    return name, list(page.item_ids)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _open(url: str):
    """One anonymous GET: no redirects, no cookies, no script execution."""
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return _opener.open(req, timeout=TIMEOUT)


def handler(args: dict, **kwargs) -> str:
    action = args.get("action")
    if action != "homepage":
        return err("action 必须为 homepage")
    shop_id = args.get("shop_id")
    if not isinstance(shop_id, str) or not _SHOP_ID.fullmatch(shop_id):
        return err("shop_id 必须是 1..20 位数字")
    url = "https://mall.jd.com/index-%s.html?cu=true" % shop_id
    try:
        response = _open(url)
    except socket.timeout:
        return err("京东店铺首页请求超时（%d 秒）" % TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()
        return err("京东返回 HTTP %d（可能是风控或店铺不存在），未跟随重定向" % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return err("京东店铺首页请求失败：%s" % type(e).__name__)
    try:
        if response.status != 200:
            return err("京东返回 HTTP %d（可能是风控或店铺不存在），未跟随重定向"
                       % response.status)
        body = response.read(MAX_BYTES + 1)
    finally:
        response.close()
    if len(body) > MAX_BYTES:
        return err("京东店铺首页响应超过 %d 字节上限，已拒绝" % MAX_BYTES)
    fields = parse_shop(body.decode("utf-8", "replace"))
    if fields is None:
        return err("京东店铺首页缺少店名或商品链接字段（空壳/模板不符）")
    name, ids = fields
    return ok({
        "shop_id": shop_id,
        "shop_name": untrusted(name),
        "product_links": ["https://item.jd.com/%s.html" % i for i in ids],
        "item_ids": ids,
        "item_count": len(ids),
        "source_url": url,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "coverage": "homepage_visible",
        "coverage_note": "仅覆盖店铺首页可见的商品链接，不是全店目录，也不保证在售。",
    })


_JD_TOOL = ("jd_shop", handler, {
    "action": {"type": "string", "enum": ["homepage"],
               "description": "只支持 homepage：读取已知店铺首页"},
    "shop_id": {"type": "string",
                "description": "京东店铺 ID，1..20 位数字（从 mall.jd.com/index-<id>.html 取）"},
}, ["action", "shop_id"],
    "京东店铺首页只读：按已知 shop_id 读取店名和首页可见的 item.jd.com 商品链接。"
    "匿名 GET，不带 Cookie、不跟随重定向、不执行脚本；"
    "仅覆盖首页可见链接，不是全店目录，也不保证在售。")

# Platforms without a verified anonymous read path (2026-11-25 probes):
# (settings key suffix, tool name, label, verified reason, what would unblock).
_SHELLS = [
    ("taobao", "taobao_shop", "淘宝/天猫",
     "匿名站内搜索与商品详情被登录与风控拦截（302 跳转），已知店铺的公开主页也没有稳定的免登录接口",
     "需要登录态或官方开放平台授权，属于要单独裁定并显式开启的能力"),
    ("goofish", "goofish_search", "闲鱼",
     "匿名搜索与详情同样被登录与风控拦截，网页端签名和 Cookie 缺一不可",
     "需要登录态，属于要单独裁定并显式开启的能力"),
]

_PLATFORM_DEFAULTS = {"jd": True, "liandong": True}


def _shell(label: str, reason: str, unblock: str):
    """A registered placeholder: it never touches the network and always
    states what is missing, so it cannot be mistaken for a working lookup."""
    def handler(args: dict, **kwargs) -> str:
        return err("尚未实现：%s读取未接入，未发送任何请求。已核实的原因：%s。接入前提：%s"
                   % (label, reason, unblock))
    return handler


def _tool_defs():
    """(platform key, name, handler, properties, required, description)."""
    from . import liandong
    defs = [("jd",) + _JD_TOOL]
    defs += [(key, name, _shell(label, reason, unblock),
              {"query": {"type": "string",
                         "description": "保留参数：当前任何输入都只返回未实现说明"}},
              [], "%s读取占位：当前未实现，调用只返回未实现的原因与接入前提，不发送请求。" % label)
             for key, name, label, reason, unblock in _SHELLS]
    defs.append(("liandong",) + liandong.TOOL)
    return defs


def platform_enabled(platform: str) -> bool:
    raw = config.cfg("commerce.%s_enabled" % platform,
                     _PLATFORM_DEFAULTS.get(platform, False))
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


def register(ctx) -> None:
    """Register one tool per platform, each behind its own switch."""
    for platform, name, fn, props, required, desc in _tool_defs():
        if not platform_enabled(platform):
            continue
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=fn, description=desc, emoji="🛒")
