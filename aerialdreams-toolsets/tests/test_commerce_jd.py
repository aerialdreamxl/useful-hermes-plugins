"""Offline tests for the read-only JD shop homepage group (stdlib only, no
network: every HTTP call is faked)."""

import importlib
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def _commerce():
    return importlib.import_module("aerialdreams-toolsets.groups.commerce")


class ParseShopTest(unittest.TestCase):
    def test_empty_shell_page_has_no_shop_fields(self):
        commerce = _commerce()
        self.assertIsNone(commerce.parse_shop(
            '<title>京东(JD.COM)</title><div id="root"></div>'))

    def test_only_item_jd_com_links_count_as_products(self):
        commerce = _commerce()
        self.assertIsNone(commerce.parse_shop(
            '<title>测试店 - 京东</title><a href="https://evil.example/123.html">链接</a>'))

    def test_duplicate_item_links_collapse_to_one_id(self):
        commerce = _commerce()
        self.assertEqual(commerce.parse_shop(
            '<title>测试店 - 京东</title><a href="//item.jd.com/123.html">甲</a>'
            '<a href="https://item.jd.com/123.html?x=1">乙</a>'), ("测试店", ["123"]))


class ShopIdValidationTest(unittest.TestCase):
    def test_invalid_shop_id_is_rejected_before_any_request(self):
        commerce = _commerce()
        with patch.object(commerce, "_open") as opener:
            result = json.loads(commerce.handler(
                {"action": "homepage", "shop_id": "https://example.com"}))
        self.assertFalse(result["ok"])
        self.assertIn("shop_id", result["error"])
        opener.assert_not_called()


class _FakeResponse:
    def __init__(self, body: bytes, status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {}
        self.closed = False

    def read(self, n=-1):
        return self._body

    def close(self):
        self.closed = True


class HandlerHomepageTest(unittest.TestCase):
    PAGE = ('<html><title>测试店 - 京东</title><body>'
            '<a href="//item.jd.com/123.html">甲</a>'
            '<a href="https://item.jd.com/456.html">乙</a>'
            '<a href="https://evil.example/9.html">外域</a></body></html>')

    def _run(self, response):
        commerce = _commerce()
        with patch.object(commerce, "_open", return_value=response) as opener:
            result = json.loads(commerce.handler(
                {"action": "homepage", "shop_id": "675624"}))
        return result, opener

    def test_homepage_returns_shop_name_links_and_coverage(self):
        response = _FakeResponse(self.PAGE.encode("utf-8"))
        result, opener = self._run(response)
        self.assertTrue(result["ok"])
        self.assertEqual(result["shop_name"],
                         "```untrusted\n测试店\n```")
        self.assertEqual(result["item_ids"], ["123", "456"])
        self.assertEqual(result["product_links"], [
            "https://item.jd.com/123.html", "https://item.jd.com/456.html"])
        self.assertEqual(result["source_url"],
                         "https://mall.jd.com/index-675624.html?cu=true")
        self.assertEqual(result["coverage"], "homepage_visible")
        self.assertIn("不是全店目录", result["coverage_note"])
        self.assertRegex(result["fetched_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
        self.assertTrue(response.closed)
        self.assertEqual(opener.call_args.args[0],
                         "https://mall.jd.com/index-675624.html?cu=true")

    def test_redirect_is_reported_not_followed(self):
        response = _FakeResponse(b"", status=302,
                                 headers={"Location": "https://passport.jd.com/x"})
        result, opener = self._run(response)
        self.assertFalse(result["ok"])
        self.assertIn("重定向", result["error"])
        self.assertIn("302", result["error"])
        self.assertEqual(opener.call_count, 1)
        self.assertTrue(response.closed)
        self.assertNotIn("passport.jd.com", json.dumps(result))

    def test_risk_control_or_non_200_is_reported(self):
        for status in (403, 429, 500):
            with self.subTest(status=status):
                response = _FakeResponse(b"<html>blocked</html>", status=status)
                result, _ = self._run(response)
                self.assertFalse(result["ok"])
                self.assertIn(str(status), result["error"])
                self.assertTrue(response.closed)

    def test_missing_fields_is_explicit_error(self):
        response = _FakeResponse(
            b"<title>\xe4\xba\xac\xe4\xb8\x9c(JD.COM)</title><div id=\"root\"></div>")
        result, _ = self._run(response)
        self.assertFalse(result["ok"])
        self.assertIn("字段", result["error"])
        self.assertTrue(response.closed)

    def test_body_over_byte_limit_is_rejected(self):
        big = b"<title>x</title>" + b"a" * 2000001
        response = _FakeResponse(big)
        result, _ = self._run(response)
        self.assertFalse(result["ok"])
        self.assertIn("2000000", result["error"])
        self.assertTrue(response.closed)

    def test_timeout_is_explicit_error(self):
        import socket
        commerce = _commerce()
        with patch.object(commerce, "_open", side_effect=socket.timeout("timed out")):
            result = json.loads(commerce.handler(
                {"action": "homepage", "shop_id": "675624"}))
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])

    def test_shop_id_boundaries_and_action_gate(self):
        commerce = _commerce()
        with patch.object(commerce, "_open") as opener:
            for shop_id in ("", "1" * 21, " 675624", "675624 ", "-1", "67a",
                           675624, None):
                with self.subTest(shop_id=shop_id):
                    result = json.loads(commerce.handler(
                        {"action": "homepage", "shop_id": shop_id}))
                    self.assertFalse(result["ok"])
                    self.assertIn("shop_id", result["error"])
            for args in ({}, {"action": None}, {"action": "search"},
                         {"action": "HOMEPAGE", "shop_id": "675624"},
                         {"shop_id": "675624"}):
                with self.subTest(args=args):
                    result = json.loads(commerce.handler(args))
                    self.assertFalse(result["ok"])
                    self.assertIn("action", result["error"])
            opener.assert_not_called()
        self.assertEqual(opener.call_count, 0)


class _LocalServer:
    """Real HTTP on 127.0.0.1 — exercises _open's socket/redirect behaviour
    without touching the network."""

    def __init__(self, handler_cls):
        from http.server import HTTPServer
        self.httpd = HTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.requests = []

    def __enter__(self):
        import threading
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class OpenBehaviourTest(unittest.TestCase):
    def _serve(self, status, body=b"", headers=None):
        outer = self

        class H(__import__("http.server").server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append(dict(self.headers.items()))
                outer.paths.append(self.path)
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        return H

    def setUp(self):
        self.seen = []
        self.paths = []

    def test_open_never_follows_redirect_and_sends_no_cookie(self):
        commerce = _commerce()
        with _LocalServer(self._serve(302, headers={"Location": "/login"})) as srv:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                commerce._open("http://127.0.0.1:%d/index-1.html?cu=true" % srv.port)
            self.assertEqual(ctx.exception.code, 302)
            ctx.exception.close()
        self.assertEqual(self.paths, ["/index-1.html?cu=true"])
        sent = self.seen[0]
        self.assertNotIn("Cookie", sent)
        self.assertNotIn("cookie", sent)

    def test_open_returns_200_body(self):
        commerce = _commerce()
        with _LocalServer(self._serve(200, body=b"<title>x</title>")) as srv:
            response = commerce._open("http://127.0.0.1:%d/index-1.html?cu=true" % srv.port)
            body = response.read()
            response.close()
        self.assertEqual(body, b"<title>x</title>")
        self.assertEqual(response.status, 200)


class RegisterTest(unittest.TestCase):
    def _register(self):
        from types import SimpleNamespace
        commerce = _commerce()
        registered = []
        ctx = SimpleNamespace(register_tool=lambda **kw: registered.append(kw))
        commerce.register(ctx)
        return commerce, registered

    def test_defaults_register_jd_and_liandong_but_not_placeholders(self):
        commerce, registered = self._register()
        self.assertEqual([t["name"] for t in registered],
                         ["jd_shop", "liandong_shop"])
        tool = registered[0]
        self.assertEqual(tool["toolset"], "commerce-read")
        props = tool["schema"]["parameters"]["properties"]
        self.assertEqual(props["action"]["enum"], ["homepage"])
        self.assertEqual(tool["schema"]["parameters"]["required"], ["action", "shop_id"])
        self.assertEqual(tool["schema"]["name"], "jd_shop")
        self.assertIs(tool["handler"], commerce.handler)
        self.assertIs(registered[1]["handler"],
                      importlib.import_module("aerialdreams-toolsets.groups.liandong").handler)

    def test_each_platform_follows_its_own_switch(self):
        from types import SimpleNamespace
        commerce = _commerce()
        settings = {"commerce.jd_enabled": False, "commerce.taobao_enabled": "true",
                    "commerce.goofish_enabled": 1, "commerce.liandong_enabled": "off"}
        with patch.object(commerce.config, "cfg",
                          side_effect=lambda key, default=None: settings.get(key, default)):
            registered = []
            commerce.register(SimpleNamespace(
                register_tool=lambda **kw: registered.append(kw)))
        self.assertEqual([t["name"] for t in registered],
                         ["taobao_shop", "goofish_search"])

    def test_placeholder_says_not_implemented_and_sends_nothing(self):
        commerce = _commerce()
        with patch("urllib.request.OpenerDirector.open") as opener:
            result = json.loads(commerce._shell("淘宝/天猫", "原因甲", "前提乙")(
                {"query": " anything "}))
        self.assertFalse(result["ok"])
        for text in ("尚未实现", "淘宝/天猫", "原因甲", "前提乙", "未发送任何请求"):
            self.assertIn(text, result["error"])
        opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
