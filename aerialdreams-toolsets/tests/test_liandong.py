"""Offline tests for the read-only 链动小铺 storefront tool (no network: every
HTTP call and every clock/sleep is faked)."""

import importlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _ld():
    return importlib.import_module("aerialdreams-toolsets.groups.liandong")


class _FakeResponse:
    def __init__(self, body: bytes, status=200):
        self._body = body
        self.status = status
        self.closed = False

    def read(self, n=-1):
        return self._body

    def close(self):
        self.closed = True


def _clock():
    """Patch clocks so the rate limiter neither sleeps nor blocks."""
    return (
        patch.object(_ld(), "_now", return_value=1000.0),
        patch.object(_ld(), "_sleep", return_value=None),
        patch.object(_ld(), "_uniform", return_value=0.0),
    )


class _Base(unittest.TestCase):
    def setUp(self):
        self.ld = _ld()
        self.state = {"last": 0.0, "blocked_until": 0.0}
        p = patch.object(self.ld, "_state", self.state)
        p.start()
        self.addCleanup(p.stop)

    def call(self, args, response):
        with patch.object(self.ld, "_opener") as opener:
            opener.open.return_value = response
            clocks = _clock()
            for c in clocks:
                c.start()
                self.addCleanup(c.stop)
            result = json.loads(self.ld.handler(args))
        return result, opener


class ValidationTest(_Base):
    def test_bad_action_token_and_type_are_rejected_before_any_request(self):
        cases = [
            {"action": "search", "token": "mengze"},
            {"action": "info", "token": "https://wzyp.cn/shop/x"},
            {"action": "info", "token": "a b"},
            {"action": "categories", "token": "mengze"},
            {"action": "categories", "token": "mengze", "goods_type": "goods"},
            {"action": "goods", "token": "mengze", "goods_type": "card"},
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": True},
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 1, "page_size": 101},
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 1, "page": 0},
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 1, "keywords": "x" * 65},
        ]
        for args in cases:
            with self.subTest(args=args):
                with patch.object(self.ld, "_opener") as opener:
                    result = json.loads(self.ld.handler(args))
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])
                opener.open.assert_not_called()

    def test_underscore_and_digits_are_valid_tokens(self):
        self.assertIsNotNone(self.ld._TOKEN.fullmatch("echo_dream"))
        self.assertIsNotNone(self.ld._TOKEN.fullmatch("N90HTB7K"))


class InfoTest(_Base):
    DATA = {
        "code": 1, "msg": "success", "data": {
            "nickname": "梦泽AI", "description": "```买前看公告```",
            "custom_status": 1, "custom_status_msg": "正常发货",
            "sell_count": 187761, "deposit_money": 100, "create_time": 1783176776,
            "card_count": 12, "article_count": 3, "resource_count": 0,
            "equity_count": 0, "goods_count": 15, "auth_status": 1,
            "contact_qq": "12345", "contact_mobile": "13800000000",
            "contact_wechat": "wxid_x", "avatar": "https://x/a.png", "js": ["a"],
        }}

    def test_info_returns_profile_without_contacts_and_fences_text(self):
        result, opener = self.call({"action": "info", "token": "mengze"},
                                  _FakeResponse(json.dumps(self.DATA).encode()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["nickname"], "```untrusted\n梦泽AI\n```")
        self.assertEqual(result["description"], "```untrusted\n'''买前看公告'''\n```")
        self.assertEqual(result["status"]["custom_status_msg"],
                         "```untrusted\n正常发货\n```")
        self.assertEqual(result["counts"], {"card": 12, "article": 3, "resource": 0,
                                            "equity": 0})
        self.assertEqual(result["goods_total"], 15)
        self.assertEqual(result["sell_count"], 187761)
        self.assertEqual(result["deposit_money"], 100)
        self.assertEqual(result["created_at"], self.ld._iso(1783176776))
        self.assertEqual(result["shop_url"], "https://wzyp.cn/shop/mengze")
        dumped = json.dumps(result)
        for secret in ("12345", "13800000000", "wxid_x", "https://x/a.png"):
            self.assertNotIn(secret, dumped)
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://wzyp.cn/shopApi/Shop/info")
        self.assertEqual(json.loads(req.data), {"token": "mengze"})
        self.assertEqual(req.get_header("Referer"), "https://wzyp.cn/shop/mengze")
        self.assertIsNone(req.get_header("Cookie"))

    def test_info_missing_nickname_is_explicit_error(self):
        body = {"code": 1, "data": {"sell_count": 1}}
        result, _ = self.call({"action": "info", "token": "mengze"},
                               _FakeResponse(json.dumps(body).encode()))
        self.assertFalse(result["ok"])
        self.assertIn("nickname", result["error"])


class CategoriesAndGoodsTest(_Base):
    def test_categories_requires_list_and_fences_names(self):
        body = {"code": 1, "data": [{"id": 129680, "name": "Codex直冲",
                                    "goods_count": 16}]}
        result, opener = self.call(
            {"action": "categories", "token": "mengze", "goods_type": "card"},
            _FakeResponse(json.dumps(body).encode()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["categories"][0]["id"], 129680)
        self.assertEqual(result["categories"][0]["name"], "```untrusted\nCodex直冲\n```")
        self.assertEqual(result["goods_type"], "card")
        req = opener.open.call_args.args[0]
        self.assertEqual(json.loads(req.data),
                         {"token": "mengze", "goods_type": "card"})
        self.assertTrue(req.full_url.endswith("/shopApi/Shop/categoryList"))

    def test_categories_non_list_is_error(self):
        result, _ = self.call(
            {"action": "categories", "token": "mengze", "goods_type": "card"},
            _FakeResponse(json.dumps({"code": 1, "data": {"list": []}}).encode()))
        self.assertFalse(result["ok"])
        self.assertIn("分类", result["error"])

    def test_goods_returns_total_and_whitelisted_item_fields(self):
        item = {
            "goods_key": "yjrw8b", "name": "go 会员 CDK", "price": 34.1,
            "market_price": 0, "create_time": 1795726010, "link": "/goods/yjrw8b",
            "description": "<b>长描述</b>", "image": "https://qn/x.jpg",
            "category": {"id": 129680, "name": "Codex直冲"},
            "user": {"token": "mengze", "nickname": "梦泽AI"},
            "extend": {"stock_count": 9, "limit_count": 1},
            "contact_format": "手机号",
        }
        body = {"code": 1, "data": {"total": 16, "list": [item]}}
        result, opener = self.call(
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 129680, "keywords": "go", "page": 2, "page_size": 3},
            _FakeResponse(json.dumps(body).encode()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["total"], 16)
        self.assertEqual(result["page"], 2)
        self.assertEqual(result["page_size"], 3)
        got = result["items"][0]
        self.assertEqual(got["goods_key"], "yjrw8b")
        self.assertEqual(got["name"], "```untrusted\ngo 会员 CDK\n```")
        self.assertEqual(got["price"], 34.1)
        self.assertEqual(got["stock_count"], 9)
        self.assertEqual(got["category"], "```untrusted\nCodex直冲\n```")
        self.assertNotIn("长描述", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("contact_format", got)
        req = opener.open.call_args.args[0]
        self.assertEqual(json.loads(req.data), {
            "token": "mengze", "keywords": "go", "category_id": 129680,
            "goods_type": "card", "current": 2, "pageSize": 3})

    def test_goods_defaults_page_and_size(self):
        body = {"code": 1, "data": {"total": 0, "list": []}}
        result, opener = self.call(
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 5},
            _FakeResponse(json.dumps(body).encode()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["items"], [])
        self.assertEqual(json.loads(opener.open.call_args.args[0].data)[
            "current"], 1)
        self.assertEqual(json.loads(opener.open.call_args.args[0].data)[
            "pageSize"], 20)


class ErrorPathTest(_Base):
    def test_business_error_is_fenced_and_explains_ambiguity(self):
        body = {"code": 0, "msg": "店铺链接不存在", "data": None}
        result, _ = self.call(
            {"action": "goods", "token": "mengze", "goods_type": "card",
             "category_id": 1, "keywords": "团队"},
            _FakeResponse(json.dumps(body).encode()))
        self.assertFalse(result["ok"])
        self.assertIn("店铺链接不存在", result["error"])
        self.assertIn("敏感词", result["error"])

    def test_other_business_error_has_no_blacklist_hint(self):
        body = {"code": 0, "msg": "系统繁忙"}
        result, _ = self.call({"action": "info", "token": "mengze"},
                              _FakeResponse(json.dumps(body).encode()))
        self.assertFalse(result["ok"])
        self.assertIn("系统繁忙", result["error"])
        self.assertNotIn("敏感词", result["error"])

    def test_not_found_without_keywords_has_no_blacklist_hint(self):
        body = {"code": 0, "msg": "店铺链接不存在", "data": None}
        result, _ = self.call({"action": "info", "token": "NWIPLK8X"},
                              _FakeResponse(json.dumps(body).encode()))
        self.assertFalse(result["ok"])
        self.assertIn("店铺链接不存在", result["error"])
        self.assertNotIn("敏感词", result["error"])

    def test_non_json_and_missing_code_are_errors(self):
        for raw in (b"<html>520</html>", b'{"msg":"x"}', b"[1,2]"):
            with self.subTest(raw=raw):
                result, _ = self.call({"action": "info", "token": "mengze"},
                                      _FakeResponse(raw))
                self.assertFalse(result["ok"])

    def test_oversized_body_is_rejected_and_closed(self):
        response = _FakeResponse(b"x" * (self.ld.MAX_BYTES + 1))
        result, _ = self.call({"action": "info", "token": "mengze"}, response)
        self.assertFalse(result["ok"])
        self.assertIn("上限", result["error"])
        self.assertTrue(response.closed)


class CooldownTest(_Base):
    def _run(self, response=None, exc=None):
        with patch.object(self.ld, "_opener") as opener:
            if exc is not None:
                opener.open.side_effect = exc
            else:
                opener.open.return_value = response
            clocks = _clock()
            for c in clocks:
                c.start()
                self.addCleanup(c.stop)
            return json.loads(self.ld.handler(
                {"action": "info", "token": "mengze"})), opener

    def test_403_starts_cooldown_and_next_call_sends_nothing(self):
        import urllib.error
        exc = urllib.error.HTTPError(
            "https://wzyp.cn/shopApi/Shop/info", 403, "Forbidden", {}, None)
        result, opener = self._run(exc=exc)
        self.assertFalse(result["ok"])
        self.assertIn("403", result["error"])
        self.assertIn("冷却", result["error"])
        self.assertGreater(self.state["blocked_until"], 1000.0)
        result2, _ = self._run()
        self.assertFalse(result2["ok"])
        self.assertIn("冷却", result2["error"])
        self.assertEqual(opener.open.call_count, 1)

    def test_520_and_429_also_start_cooldown(self):
        import urllib.error
        for code in (520, 429):
            with self.subTest(code=code):
                self.state["blocked_until"] = 0.0
                exc = urllib.error.HTTPError("u", code, "x", {}, None)
                result, _ = self._run(exc=exc)
                self.assertFalse(result["ok"])
                self.assertGreater(self.state["blocked_until"], 1000.0)

    def test_404_does_not_start_cooldown(self):
        import urllib.error
        exc = urllib.error.HTTPError("u", 404, "x", {}, None)
        result, _ = self._run(exc=exc)
        self.assertFalse(result["ok"])
        self.assertIn("404", result["error"])
        self.assertEqual(self.state["blocked_until"], 0.0)

    def test_rate_limiter_sleeps_gap_plus_jitter(self):
        self.state["last"] = 1000.0
        with patch.object(self.ld, "_now", return_value=1000.5), \
                patch.object(self.ld, "_sleep") as slept, \
                patch.object(self.ld, "_uniform", return_value=0.25), \
                patch.object(self.ld, "_opener") as opener:
            opener.open.return_value = _FakeResponse(b'{"code":0,"msg":"x"}')
            self.ld.handler({"action": "info", "token": "mengze"})
        slept.assert_called_once_with(0.75)
        self.assertEqual(self.state["last"], 1000.5)


class RegisterShapeTest(_Base):
    def test_tool_definition(self):
        name, fn, props, required, desc = self.ld.TOOL
        self.assertEqual(name, "liandong_shop")
        self.assertEqual(props["action"]["enum"], ["info", "categories", "goods"])
        self.assertEqual(props["goods_type"]["enum"],
                         ["card", "article", "resource", "equity"])
        self.assertEqual(props["page_size"]["maximum"], 100)
        self.assertEqual(required, ["action", "token"])
        self.assertIs(fn, self.ld.handler)
        self.assertIn("只读", desc)


if __name__ == "__main__":
    unittest.main()
