# -*- coding: utf-8 -*-
"""B 站字幕下载凭证隔离回归（审计 F1，全 mock，不发真实请求、不读真实 Cookie）。

覆盖：subtitle_url 非白名单域拒绝、重定向拒绝、http/非标准端口/仿冒后缀拒绝；
匿名字幕路下载不带 Cookie；AI 字幕路仅上游 player API 带 Cookie，字幕 CDN 下载不带。
"""

import importlib
import json
import os
import sys
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if os.path.dirname(_ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(_ROOT))
normal = importlib.import_module("aerialdreams-toolsets.groups.bilibili")
unsafe = importlib.import_module("aerialdreams-toolsets.groups.bilibili_unsafe")


class FakeResp:
    def __init__(self, payload, url="https://i0.hdslb.com/bfs/subtitle/x.json"):
        self._data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self._url = url
        self.headers = Message()
        self.status = 200

    def read(self):
        return self._data

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, resp=None, error=None):
        self.resp = resp
        self.error = error
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if self.error is not None:
            raise self.error
        return self.resp


def _cookie_of(req):
    return req.get_header("Cookie") or dict(req.header_items()).get("Cookie", "")


def _player(subtitle_url):
    return {"code": 0, "data": {"subtitle": {"subtitles": [
        {"lan": "ai-zh", "lan_doc": "中文（AI）", "ai_type": 1,
         "subtitle_url": subtitle_url}]}}}


def _route(routes):
    def fake(req, timeout=None):
        url = req.full_url
        for substr, payload in routes:
            if substr in url:
                return FakeResp(payload, url=url)
        raise AssertionError("unexpected urlopen: " + url)
    return fake


class GuardFunctionTest(unittest.TestCase):
    """新增的字幕下载闸函数：HTTPS + 白名单 + 禁重定向 + 不带 Cookie。"""

    def test_foreign_host_rejected_before_network(self):
        with patch("urllib.request.build_opener") as bo, \
                patch("urllib.request.urlopen") as uo:
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("https://evil.example.com/x.json")
            bo.assert_not_called()
            uo.assert_not_called()

    def test_plain_http_rejected(self):
        with patch("urllib.request.build_opener") as bo, \
                patch("urllib.request.urlopen") as uo:
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("http://i0.hdslb.com/x.json")
            bo.assert_not_called()
            uo.assert_not_called()

    def test_nonstandard_port_rejected(self):
        with patch("urllib.request.build_opener") as bo, \
                patch("urllib.request.urlopen") as uo:
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("https://i0.hdslb.com:8443/x.json")
            bo.assert_not_called()
            uo.assert_not_called()

    def test_suffix_lookalike_rejected(self):
        with patch("urllib.request.build_opener") as bo, \
                patch("urllib.request.urlopen") as uo:
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("https://evil-hdslb.com/x.json")
            bo.assert_not_called()
            uo.assert_not_called()

    def test_whitelist_host_parsed_without_cookie(self):
        opener = FakeOpener(FakeResp({"body": [{"from": 1.0, "content": "hi"}]}))
        with patch("urllib.request.build_opener", return_value=opener):
            body = normal._fetch_subtitle_json("https://i0.hdslb.com/bfs/subtitle/x.json")
        self.assertEqual(body["body"][0]["content"], "hi")
        self.assertFalse(_cookie_of(opener.requests[0]))

    def test_redirect_refused(self):
        err = urllib.error.HTTPError("https://i0.hdslb.com/x.json", 302, "Found", Message(), None)
        opener = FakeOpener(error=err)
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("https://i0.hdslb.com/x.json")

    def test_final_url_off_whitelist_refused(self):
        resp = FakeResp({"body": []}, url="https://evil.example.com/steal.json")
        opener = FakeOpener(resp)
        with patch("urllib.request.build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                normal._fetch_subtitle_json("https://i0.hdslb.com/x.json")


class AnonymousSubtitleTest(unittest.TestCase):
    def _run(self, subtitle_url, opener):
        with patch.object(normal, "resolve_bvid", return_value=("BV1", 1, "标题", 2, {})), \
                patch.object(normal, "wbi_sign", side_effect=lambda p, headers=None: dict(p)), \
                patch("urllib.request.urlopen",
                      side_effect=_route([("x/player/wbi/v2", _player(subtitle_url))])) as uo, \
                patch("urllib.request.build_opener", return_value=opener) as bo:
            res = json.loads(normal._subtitle({"bvid": "BV1"}))
        return res, bo, uo

    def test_foreign_subtitle_url_rejected_no_download(self):
        opener = FakeOpener(FakeResp({"body": []}))
        res, bo, uo = self._run("//evil.example.com/x.json", opener)
        self.assertTrue(res["ok"])
        row = res["subtitles"][0]
        self.assertTrue(row.get("error"))
        self.assertEqual(row["lines"], [])
        bo.assert_not_called()
        self.assertEqual(opener.requests, [])
        # 字幕 URL 绝不能经任何通道发出去（urlopen 只许打 player API）
        for c in uo.call_args_list:
            self.assertNotIn("evil.example.com", c.args[0].full_url)

    def test_whitelist_subtitle_download_has_no_cookie(self):
        opener = FakeOpener(FakeResp({"body": [{"from": 0.5, "content": "你好"}]}))
        res, _bo, uo = self._run("//i0.hdslb.com/bfs/subtitle/x.json", opener)
        row = res["subtitles"][0]
        self.assertFalse(row.get("error"), row)
        self.assertIn("你好", row["lines"][0]["text"])   # 匿名路文本带 untrusted 围栏
        self.assertIn("untrusted", row["lines"][0]["text"])
        self.assertEqual(len(opener.requests), 1)
        self.assertFalse(_cookie_of(opener.requests[0]))
        for c in uo.call_args_list:
            self.assertNotIn("hdslb.com", c.args[0].full_url)

    def test_redirect_in_anonymous_path_refused(self):
        err = urllib.error.HTTPError("https://i0.hdslb.com/x.json", 302, "Found", Message(), None)
        opener = FakeOpener(error=err)
        res, _bo, _uo = self._run("//i0.hdslb.com/x.json", opener)
        row = res["subtitles"][0]
        self.assertTrue(row.get("error"))
        self.assertEqual(row["lines"], [])


class AiSubtitleTest(unittest.TestCase):
    def _run(self, subtitle_url, opener):
        cred = {"dedeuserid": "11", "sessdata": "secret-sess"}
        hdrs = {"Cookie": "SESSDATA=secret-sess", "Origin": "https://www.bilibili.com",
                "Referer": "https://www.bilibili.com/"}
        seen = []

        def route(req, timeout=None):
            seen.append(req)
            return _route([("x/player/wbi/v2", _player(subtitle_url))])(req, timeout)

        with patch.object(unsafe, "_ck", return_value=(cred, hdrs)), \
                patch.object(unsafe, "resolve_bvid", return_value=("BV1", 1, "标题", 2, {})), \
                patch.object(unsafe, "wbi_sign", side_effect=lambda p, headers=None: dict(p)), \
                patch("urllib.request.urlopen", side_effect=route), \
                patch("urllib.request.build_opener", return_value=opener):
            res = json.loads(unsafe._subtitle_ai({"bvid": "BV1"}))
        return res, seen

    def test_player_api_keeps_cookie_but_c_download_does_not(self):
        opener = FakeOpener(FakeResp({"body": [{"from": 1.0, "content": "AI 字幕"}]}))
        res, seen = self._run("//i0.hdslb.com/bfs/subtitle/x.json", opener)
        self.assertTrue(res["ok"])
        row = res["subtitles"][0]
        self.assertFalse(row.get("error"), row)
        self.assertEqual(row["lines"][0]["text"], "AI 字幕")
        # 上游 player API（api.bilibili.com）带登录 Cookie
        self.assertTrue(any("x/player/wbi/v2" in r.full_url and _cookie_of(r) for r in seen))
        # 字幕 CDN 下载不带任何 Cookie
        self.assertEqual(len(opener.requests), 1)
        self.assertFalse(_cookie_of(opener.requests[0]))
        self.assertNotIn("secret-sess", json.dumps(res))

    def test_foreign_subtitle_url_rejected_cookie_never_leaves(self):
        opener = FakeOpener(FakeResp({"body": []}))
        res, seen = self._run("//evil.example.com/steal.json", opener)
        row = res["subtitles"][0]
        self.assertTrue(row.get("error"))
        self.assertEqual(opener.requests, [])
        # Cookie 只出现在白名单内的 player API，绝不发往 evil 域
        for r in seen:
            if _cookie_of(r):
                self.assertIn("bilibili.com", r.full_url)

    def test_redirect_in_ai_path_refused(self):
        err = urllib.error.HTTPError("https://i0.hdslb.com/x.json", 302, "Found", Message(), None)
        opener = FakeOpener(error=err)
        res, _seen = self._run("//i0.hdslb.com/x.json", opener)
        row = res["subtitles"][0]
        self.assertTrue(row.get("error"))
        self.assertEqual(row["lines"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)