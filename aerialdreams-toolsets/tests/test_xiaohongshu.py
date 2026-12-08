"""Offline tests for the read-only Xiaohongshu group (all mocked: no deps, no
real Cookie, no network)."""

import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
config = importlib.import_module("aerialdreams-toolsets.common.config")
sideenv = importlib.import_module("aerialdreams-toolsets.common.sideenv")
worker = importlib.import_module("aerialdreams-toolsets.common.xhs_worker")

SCRATCH = r"D:\01-AI\Hermes-Agent\Data\cache\scratch"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, response, cookies=None):
        self.response = response
        self.calls = []
        # real httpx.Client keeps the jar on .cookies; the worker signs with dict(cli.cookies)
        self.cookies = dict(cookies or {})


    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return self.response

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return self.response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeXhshow:
    def __init__(self):
        self.signed = []

    def sign_headers_get(self, uri, cookies=None, params=None):
        self.signed.append(("GET", uri, cookies, params))
        return {"x-s": "fake-signature"}

    def sign_headers_post(self, uri, cookies=None, payload=None):
        self.signed.append(("POST", uri, cookies, payload))
        return {"x-s": "fake-signature"}

    def get_search_id(self):
        return "fake-search-id"


_CLIENT_KW = {}


def _run_worker(payload, response, httpx_error=None):
    """Drive xhs_worker.main() with a fake httpx/xhshow; return (result, calls)."""
    if isinstance(response, dict):
        response = FakeResponse(response)
    client = FakeClient(response)
    _CLIENT_KW.clear()

    def client_factory(**kw):
        _CLIENT_KW.update(kw)
        return client
    fake_httpx = SimpleNamespace(
        Client=client_factory,
        HTTPStatusError=type("HTTPStatusError", (Exception,), {}),
        HTTPError=type("HTTPError", (Exception,), {}),
        TimeoutException=type("TimeoutException", (Exception,), {}),
    )
    fake_xhshow = SimpleNamespace(Xhshow=FakeXhshow)
    stdout = io.StringIO()
    result = {}
    with patch.dict(sys.modules, {"httpx": fake_httpx, "xhshow": fake_xhshow}), \
            patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
            patch.object(sys, "stdout", stdout):
        if httpx_error is not None:
            with patch.object(client, "post", side_effect=httpx_error), \
                    patch.object(client, "get", side_effect=httpx_error):
                result = worker.main()
        else:
            result = worker.main()
    # main() returns the dict; the __main__ entry point is what emits the JSON line.
    assert isinstance(result, dict), result
    return result, client.calls


class _RateLimitCase(unittest.TestCase):
    def setUp(self):
        self._sleeps = []
        self._p = patch.object(worker.time, "sleep", side_effect=self._sleeps.append)
        self._p.start()
        self.addCleanup(self._p.stop)


class WorkerMainTest(_RateLimitCase):
    PAYLOAD = {"action": "me", "cookies": {"a1": "fake-a1", "webId": "fake-web",
                                           "web_session": "fake-session"}}

    def test_me_is_one_get_request_with_signed_headers(self):
        result, calls = _run_worker(self.PAYLOAD, {"code": 0, "data": {"nickname": "n"}})
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 1)
        method, url, kw = calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://edith.xiaohongshu.com/api/sns/web/v2/user/me")
        self.assertEqual(kw["headers"]["x-s"], "fake-signature")
        # UA is a client-level default header in httpx, not per request
        self.assertEqual(_CLIENT_KW["headers"], {"user-agent": UA})
        self.assertEqual(_CLIENT_KW["cookies"]["web_session"], "fake-session")

    def test_platform_error_code_is_reported_not_retried(self):
        result, calls = _run_worker(self.PAYLOAD, {"code": 300012, "msg": "网络存在风险"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["platform_code"], 300012)
        self.assertIn("300012", result["error"])
        self.assertEqual(len(calls), 1)

    def test_network_exception_is_redacted_and_single_attempt(self):
        result, calls = _run_worker(
            self.PAYLOAD, None,
            httpx_error=RuntimeError("boom web_session=fake-session a1=fake-a1"))
        self.assertFalse(result["ok"])
        self.assertNotIn("fake-session", result["error"])
        self.assertNotIn("fake-a1", result["error"])
        self.assertEqual(calls, [])

    def test_unknown_action_refused_before_any_request(self):
        result, calls = _run_worker(dict(self.PAYLOAD, action="comment"), {"code": 0})
        self.assertFalse(result["ok"])
        self.assertEqual(calls, [])

    def test_missing_cookie_refused_before_any_request(self):
        result, calls = _run_worker(dict(self.PAYLOAD, cookies={"a1": "x"}), {"code": 0})
        self.assertFalse(result["ok"])
        self.assertIn("web_session", result["error"])
        self.assertEqual(calls, [])


class WorkerSearchTest(_RateLimitCase):
    PAYLOAD = {"action": "search", "keyword": "fixture", "page": 1, "page_size": 20,
               "sort": "general",
               "cookies": {"a1": "fake-a1", "webId": "fake-web", "web_session": "fake-session"}}

    def test_search_is_one_post_with_signed_payload(self):
        result, calls = _run_worker(self.PAYLOAD, {"code": 0, "data": {"items": [
            {"id": "note1", "xsec_token": "tok1", "note_card": {
                "display_title": "T", "user": {"nickname": "U", "user_id": "uid"},
                "interact_info": {"liked_count": "1.2万"}}}]}})
        self.assertTrue(result["ok"])
        method, url, kw = calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes")
        body = json.loads(kw["content"])
        self.assertEqual(body["keyword"], "fixture")
        self.assertEqual(body["page"], 1)
        self.assertEqual(body["page_size"], 20)
        self.assertEqual(body["sort"], "general")
        self.assertEqual(body["search_id"], "fake-search-id")
        self.assertEqual(kw["headers"]["content-type"], "application/json;charset=UTF-8")
        self.assertEqual(len(calls), 1)
        # worker returns raw platform items; fencing happens in the group handler
        item = result["data"]["items"][0]
        self.assertEqual(item["id"], "note1")
        self.assertEqual(item["xsec_token"], "tok1")
        self.assertEqual(item["note_card"]["interact_info"]["liked_count"], "1.2万")

    def test_detail_needs_both_note_id_and_token(self):
        base = dict(self.PAYLOAD, action="detail", note_id="note1")
        result, calls = _run_worker(base, {"code": 0})
        self.assertFalse(result["ok"])
        self.assertIn("xsec_token", result["error"])
        self.assertEqual(calls, [])
        result, calls = _run_worker(dict(base, xsec_token="tok1"), {"code": 0, "data": {"items": []}})
        self.assertTrue(result["ok"])
        method, url, kw = calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://edith.xiaohongshu.com/api/sns/web/v1/feed")
        self.assertEqual(kw["params"]["source_note_id"], "note1")
        self.assertEqual(kw["params"]["xsec_token"], "tok1")
        self.assertEqual(kw["params"]["xsec_source"], "pc_search")


class RateLimitTest(_RateLimitCase):
    PAYLOAD = {"action": "me", "cookies": {"a1": "a", "webId": "w", "web_session": "s"}}

    def test_sleeps_random_4_to_9_seconds_between_requests(self):
        with patch.object(worker.random, "uniform", side_effect=[4.0, 9.0]) as uniform:
            _run_worker(self.PAYLOAD, {"code": 0})
            _run_worker(self.PAYLOAD, {"code": 0})
        self.assertEqual(uniform.call_count, 2)
        self.assertEqual(uniform.call_args_list[0].args, (4, 9))
        self.assertEqual(self._sleeps, [4.0, 9.0])


class GroupTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(config._settings)
        self._old_home = config._home
        config.set_home(r"D:\fixture-home")
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.cookie_file = Path(self.tmp.name) / "cookies.json"

    def tearDown(self):
        config.set_settings(self._old)
        config.set_home(self._old_home)

    def _write(self, data):
        self.cookie_file.write_text(json.dumps(data), encoding="utf-8")
        return str(self.cookie_file)

    def _cookie(self, **extra):
        rows = [{"name": "a1", "value": "fake-a1", "domain": ".xiaohongshu.com"},
                {"name": "webId", "value": "fake-web", "domain": ".xiaohongshu.com"},
                {"name": "web_session", "value": "fake-session", "domain": ".xiaohongshu.com"},
                {"name": "other", "value": "drop-me", "domain": "example.com"}]
        return self._write(rows + [extra] if extra else rows)

    def test_group_registers_single_xhs_tool(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        registered = []
        ctx = SimpleNamespace(register_tool=lambda **kw: registered.append(kw))
        xhs.register(ctx)
        self.assertEqual(len(registered), 1)
        tool = registered[0]
        self.assertEqual(tool["name"], "xhs")
        self.assertEqual(tool["toolset"], "xiaohongshu")
        self.assertEqual(tool["schema"]["parameters"]["properties"]["action"]["enum"],
                         ["me", "search", "detail"])

    def test_relative_cookie_path_anchored_to_hermes_home(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        config.set_settings({"xiaohongshu.cookie_json_path": "cookies/xhs.json"})
        self.assertEqual(xhs.cookie_json_path(), r"D:\fixture-home\cookies\xhs.json")
        absolute = self._cookie()
        config.set_settings({"xiaohongshu.cookie_json_path": absolute})
        self.assertEqual(xhs.cookie_json_path(), absolute)

    def test_cookie_formats_filtered_to_xiaohongshu_domain(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        samples = [
            [{"name": "a1", "value": "fake-a1", "domain": ".xiaohongshu.com"},
             {"name": "webId", "value": "fake-web", "domain": "xiaohongshu.com"},
             {"name": "web_session", "value": "fake-session", "domain": ".xiaohongshu.com"},
             {"name": "other", "value": "drop-me", "domain": "example.com"}],
            {"cookies": [{"name": "a1", "value": "fake-a1", "domain": ".xiaohongshu.com"},
                         {"name": "webId", "value": "fake-web", "domain": ".xiaohongshu.com"},
                         {"name": "web_session", "value": "fake-session", "domain": ".xiaohongshu.com"}]},
            {"a1": "fake-a1", "webId": "fake-web", "web_session": "fake-session"},
            {"cookie": "a1=fake-a1; webId=fake-web; web_session=fake-session"},
        ]
        for sample in samples:
            with self.subTest(sample=type(sample).__name__):
                path = self._write(sample)
                with patch.object(xhs, "cookie_json_path", return_value=path):
                    cookies, error = xhs.load_cookies()
                self.assertEqual(error, "")
                self.assertEqual(cookies, {"a1": "fake-a1", "webId": "fake-web",
                                           "web_session": "fake-session"})

    def test_cookie_editor_rows_from_other_domains_are_dropped(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._cookie()
        with patch.object(xhs, "cookie_json_path", return_value=path):
            cookies, error = xhs.load_cookies()
        self.assertEqual(error, "")
        self.assertNotIn("other", cookies)
        self.assertNotIn("drop-me", json.dumps(cookies))

    def test_missing_required_cookie_names_is_an_error(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._write([{"name": "a1", "value": "x", "domain": ".xiaohongshu.com"}])
        with patch.object(xhs, "cookie_json_path", return_value=path):
            cookies, error = xhs.load_cookies()
        self.assertIsNone(cookies)
        self.assertIn("webId", error)
        self.assertIn("web_session", error)

    def test_invalid_explicit_path_never_falls_back(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        with patch.object(xhs, "cookie_json_path", return_value=r"D:\missing\xhs.json"):
            cookies, error = xhs.load_cookies()
        self.assertIsNone(cookies)
        self.assertIn("xiaohongshu.cookie_json_path", error)

    def test_handler_requires_cookie_before_touching_side_env(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        with patch.object(config, "cfg", return_value="") as cfg, \
                patch.object(sideenv, "environment_interpreter") as env:
            result = json.loads(xhs.handler({"action": "me"}))
        self.assertFalse(result["ok"])
        self.assertIn("xiaohongshu.cookie_json_path", result["error"])
        env.assert_not_called()

    def test_handler_rejects_unknown_action(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        for action in (None, "", "comment", "ME", "like"):
            with self.subTest(action=action):
                result = json.loads(xhs.handler({"action": action}))
                self.assertFalse(result["ok"])

    def test_handler_rejects_out_of_range_search_params(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        cases = [{"action": "search", "keyword": "k", "page": 0},
                 {"action": "search", "keyword": "k", "page": 3},
                 {"action": "search", "keyword": "k", "page_size": 0},
                 {"action": "search", "keyword": "k", "page_size": 21},
                 {"action": "search", "keyword": "k", "sort": "hot"},
                 {"action": "search", "keyword": "   "}]
        with patch.object(sideenv, "environment_interpreter") as env:
            for args in cases:
                with self.subTest(args=args):
                    result = json.loads(xhs.handler(args))
                    self.assertFalse(result["ok"])
            env.assert_not_called()

    def test_handler_detail_requires_token_not_bare_id(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        with patch.object(sideenv, "environment_interpreter") as env:
            result = json.loads(xhs.handler({"action": "detail", "note_id": "abc"}))
        self.assertFalse(result["ok"])
        self.assertIn("xsec_token", result["error"])
        env.assert_not_called()

    def test_handler_missing_side_env_is_explicit_error(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._cookie()
        with patch.object(xhs, "cookie_json_path", return_value=path), \
                patch.object(sideenv, "environment_interpreter", return_value=None) as env:
            result = json.loads(xhs.handler({"action": "me"}))
        self.assertFalse(result["ok"])
        self.assertIn("aerialdreams-xhs", result["error"])
        env.assert_called_once()
        self.assertEqual(env.call_args.args[0], "aerialdreams-xhs")
        self.assertEqual(env.call_args.args[1], ["xhshow==0.2.0", "httpx>=0.28,<1"])
        self.assertIs(env.call_args.kwargs["allow_install"], True)

    def test_handler_passes_cookie_only_via_stdin_payload(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._cookie()
        with patch.object(xhs, "cookie_json_path", return_value=path), \
                patch.object(sideenv, "environment_interpreter", return_value="py-side") as env, \
                patch.object(sideenv, "run_worker", return_value={"ok": True, "data": {"nickname": "n"}}) as run:
            result = json.loads(xhs.handler({"action": "me"}))
        self.assertTrue(result["ok"])
        self.assertEqual(run.call_args.args[0], "py-side")
        self.assertTrue(run.call_args.args[1].endswith("xhs_worker.py"))
        payload = run.call_args.args[2]
        self.assertEqual(payload["cookies"]["web_session"], "fake-session")
        self.assertEqual(payload["action"], "me")
        self.assertNotIn("fake-session", json.dumps(result))

    def test_handler_redacts_platform_error(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._cookie()
        with patch.object(xhs, "cookie_json_path", return_value=path), \
                patch.object(sideenv, "environment_interpreter", return_value="py-side"), \
                patch.object(sideenv, "run_worker", return_value={
                    "ok": False, "error": "平台拒绝 code=300012 web_session=fake-session"}) as run:
            result = json.loads(xhs.handler({"action": "me"}))
        self.assertFalse(result["ok"])
        self.assertIn("300012", result["error"])
        self.assertNotIn("fake-session", result["error"])

    def test_handler_worker_exception_is_redacted(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        path = self._cookie()
        with patch.object(xhs, "cookie_json_path", return_value=path), \
                patch.object(sideenv, "environment_interpreter", return_value="py-side"), \
                patch.object(sideenv, "run_worker",
                             side_effect=RuntimeError("side-env worker failed: a1=fake-a1")):
            result = json.loads(xhs.handler({"action": "me"}))
        self.assertFalse(result["ok"])
        self.assertIn("side-env", result["error"])
        self.assertNotIn("fake-a1", result["error"])

    def test_search_result_fences_titles_but_not_ids_or_numbers(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        raw = {"items": [
            {"id": "n1", "xsec_token": "tok1", "note_card": {"display_title": "T",
                                                             "user": {"nickname": "U"},
                                                             "interact_info": {"liked_count": "5"}}},
            {"id": "n2", "xsec_token": "tok2", "note_card": {"display_title": "T2",
                                                             "user": {}, "interact_info": {}}}
        ]}
        data = xhs._shape(raw)
        self.assertEqual(data["notes"][0]["note_id"], "n1")
        self.assertEqual(data["notes"][0]["xsec_token"], "tok1")
        self.assertIn("```untrusted\nT\n```", data["notes"][0]["title"])
        self.assertIn("```untrusted\nU\n```", data["notes"][0]["nickname"])
        self.assertEqual(data["notes"][0]["liked_count"], "5")
        self.assertNotIn("untrusted", data["notes"][0]["liked_count"])
        self.assertIsNone(data["notes"][1]["liked_count"])
        self.assertIn("untrusted", data["notes"][1]["nickname"])

    def test_me_nickname_is_fenced_user_id_raw(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        data = xhs._shape({"nickname": "Nick```x", "user_id": "u123", "red_id": "red1",
                           "cookies": "leak"}, action="me")
        self.assertIn("```untrusted\nNick'''x\n```", data["nickname"])
        self.assertEqual(data["user_id"], "u123")
        self.assertEqual(data["red_id"], "red1")
        self.assertNotIn("cookies", data)

    def test_detail_fences_title_desc_nickname_keeps_ids_numbers_time(self):
        xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
        raw = {"items": [{"note_id": "n1", "title": "T```", "desc": "D" * 5000, "time": 1700000000000,
                          "ip_location": "上海", "user": {"nickname": "U", "user_id": "uid"},
                          "interact_info": {"liked_count": "3", "collected_count": "1", "comment_count": "2"}}],
               "comments": [{"content": "must not leak"}]}
        data = xhs._shape(raw, action="detail")
        note = data["note"]
        self.assertEqual(note["note_id"], "n1")
        self.assertIn("```untrusted\nT'''\n```", note["title"])
        self.assertIn("```untrusted", note["desc"])
        self.assertLessEqual(len(note["desc"]), 2100)
        self.assertEqual(note["time"], 1700000000000)
        self.assertEqual(note["ip_location"], "上海")
        self.assertIn("```untrusted", note["nickname"])
        self.assertEqual(note["user_id"], "uid")
        self.assertEqual(note["liked_count"], "3")
        self.assertNotIn("comments", data)
        self.assertNotIn("must not leak", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
