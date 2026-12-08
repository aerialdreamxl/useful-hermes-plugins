# -*- coding: utf-8 -*-
"""转写结果下载凭证隔离回归（2026-11-29 审计批次 1，全 mock，不发真实请求）。

覆盖：结果下载请求头不含 Authorization；白名单外域拒绝；重定向逐跳校验仍在；
任务 API 与 getPolicy 仍带密钥；upload host 目的地校验。
"""

import importlib
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from email.message import Message
from types import SimpleNamespace
from unittest import mock

# 插件目录带连字符，只能走 importlib（父目录进 sys.path）
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if os.path.dirname(_ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(_ROOT))
pkg = importlib.import_module("aerialdreams-toolsets")
mm = importlib.import_module("aerialdreams-toolsets.groups.multimedia")


class FakeResp:
    """假 HTTP 响应（urlopen / opener.open 返回体的替身）。"""

    def __init__(self, payload, url="https://example.test/"):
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
    def __init__(self, resp):
        self.resp = resp
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        return self.resp


def _auth_of(req):
    return (req.get_header("Authorization")
            or dict(req.header_items()).get("Authorization", ""))


class WhitelistTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(mm.config._settings)
        mm.config.set_settings({})

    def tearDown(self):
        mm.config.set_settings(self._old)

    def test_https_aliyuncs_allowed(self):
        self.assertTrue(mm._host_allowed(
            "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/a.json?sig=1"))

    def test_plain_http_rejected(self):
        self.assertFalse(mm._host_allowed(
            "http://dashscope-result.oss.aliyuncs.com/a.json"))

    def test_foreign_host_rejected(self):
        self.assertFalse(mm._host_allowed("https://evil.example.com/x.json"))

    def test_suffix_lookalike_rejected(self):
        # evil-aliyuncs.com 不是 .aliyuncs.com 的子域
        self.assertFalse(mm._host_allowed("https://evil-aliyuncs.com/x.json"))

    def test_nonstandard_port_rejected(self):
        self.assertFalse(mm._host_allowed("https://x.aliyuncs.com:8443/a.json"))

    def test_settings_configurable_hosts(self):
        mm.config.set_settings({"asr_result_hosts": "aliyuncs.com, cdn-partner.net"})
        self.assertTrue(mm._host_allowed("https://f.cdn-partner.net/a.json"))
        self.assertFalse(mm._host_allowed("https://evil.com/a.json"))

    def test_base_url_host_auto_included(self):
        mm.config.set_settings({"multimedia_base_url": "https://ws-123.cn-beijing.maas.aliyuncs2.top"})
        # 主端点域名即使不在白名单后缀里，也自动计入（任务 API 同域结果可下载）
        self.assertTrue(mm._host_allowed("https://ws-123.cn-beijing.maas.aliyuncs2.top/r.json"))


class DownloadNoAuthTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(mm.config._settings)
        mm.config.set_settings({})

    def tearDown(self):
        mm.config.set_settings(self._old)

    def test_download_result_json_no_authorization(self):
        url = "https://dashscope-result.oss-cn-beijing.aliyuncs.com/t.json?Signature=x"
        opener = FakeOpener(FakeResp({"transcripts": []}, url=url))
        built = []
        with mock.patch("urllib.request.build_opener",
                        side_effect=lambda *h: (built.append(h), opener)[1]):
            body = mm._download_result_json(url)
        self.assertEqual(body, {"transcripts": []})
        req = opener.requests[0]
        self.assertNotIn("authorization",
                         [k.lower() for k, _ in req.header_items()])
        self.assertFalse(_auth_of(req))
        # 逐跳校验处理器必须挂在 opener 上
        self.assertTrue(any(isinstance(h, mm._CheckedRedirect) for h in built[0]))

    def test_download_rejects_foreign_host_before_network(self):
        with mock.patch("urllib.request.build_opener") as bo:
            with self.assertRaises(RuntimeError):
                mm._download_result_json("https://evil.example.com/t.json")
            bo.assert_not_called()

    def test_asr_result_end_to_end(self):
        turl = "https://dashscope-result.oss-cn-beijing.aliyuncs.com/a.json?sig=1"
        task_payload = {"output": {"task_status": "SUCCEEDED", "results": [
            {"subtask_status": "SUCCEEDED", "transcription_url": turl}]}}
        result_payload = {"transcripts": [
            {"text": "你好", "sentences": [{"text": "你好", "begin_time": 0}]}]}
        auth_reqs, plain_reqs = [], []

        def fake_urlopen(req, timeout=None):
            auth_reqs.append(req)
            return FakeResp(task_payload)

        opener = FakeOpener(FakeResp(result_payload, url=turl))

        def fake_build_opener(*handlers):
            plain_reqs.append(handlers)
            return opener

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("urllib.request.build_opener", side_effect=fake_build_opener):
            res = mm._asr_result("task-1")
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["text"], "你好")
        # 任务轮询 API 仍带密钥
        self.assertTrue(any(_auth_of(r).startswith("Bearer ") for r in auth_reqs))
        # 结果下载不带密钥
        self.assertFalse(any(_auth_of(r) for r in opener.requests))


class RedirectGateTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(mm.config._settings)
        mm.config.set_settings({})
        self.h = mm._CheckedRedirect()

    def tearDown(self):
        mm.config.set_settings(self._old)

    def test_redirect_to_foreign_host_refused(self):
        req = urllib.request.Request(
            "https://dashscope-result.oss.aliyuncs.com/a.json",
            headers={"Authorization": "Bearer secret"})
        with self.assertRaises(urllib.error.HTTPError):
            self.h.redirect_request(req, None, 302, "Found", Message(),
                                    "https://evil.example.com/steal")

    def test_redirect_to_allowed_host_followed(self):
        req = urllib.request.Request(
            "https://dashscope-result.oss.aliyuncs.com/a.json")
        new = self.h.redirect_request(
            req, None, 302, "Found", Message(),
            "https://other-bucket.oss-cn-hangzhou.aliyuncs.com/b.json")
        self.assertIsNotNone(new)
        self.assertIn("other-bucket.oss-cn-hangzhou.aliyuncs.com", new.full_url)

    def test_redirect_to_http_downgrade_refused(self):
        req = urllib.request.Request(
            "https://dashscope-result.oss.aliyuncs.com/a.json")
        with self.assertRaises(urllib.error.HTTPError):
            self.h.redirect_request(req, None, 302, "Found", Message(),
                                    "http://dashscope-result.oss.aliyuncs.com/a.json")


class UploadHostGateTest(unittest.TestCase):
    def setUp(self):
        self._old = dict(mm.config._settings)
        mm.config.set_settings({})
        fd, self.path = tempfile.mkstemp(suffix=".mp3")
        with os.fdopen(fd, "wb") as f:
            f.write(b"ID3fakeaudio")
        self.addCleanup(os.unlink, self.path)

    def tearDown(self):
        mm.config.set_settings(self._old)

    def test_upload_host_outside_whitelist_refused(self):
        policy = {"data": {"upload_host": "https://evil.example.com",
                           "upload_dir": "x", "oss_access_key_id": "k",
                           "signature": "s", "policy": "p"}}
        with mock.patch.object(mm, "_get_auth", return_value=policy):
            with mock.patch("urllib.request.urlopen") as urlopen:
                with self.assertRaises(RuntimeError):
                    mm._upload_temp(self.path, "model")
                urlopen.assert_not_called()

    def test_upload_host_https_required(self):
        policy = {"data": {"upload_host": "http://dashscope.oss.aliyuncs.com",
                           "upload_dir": "x"}}
        with mock.patch.object(mm, "_get_auth", return_value=policy):
            with self.assertRaises(RuntimeError):
                mm._upload_temp(self.path, "model")

    def test_upload_allowed_host_no_authorization(self):
        policy = {"data": {"upload_host": "https://dashscope-file-acc.oss.aliyuncs.com",
                           "upload_dir": "d1", "oss_access_key_id": "k",
                           "signature": "s", "policy": "p"}}
        captured = []

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return FakeResp(b"", url=policy["data"]["upload_host"])

        with mock.patch.object(mm, "_get_auth", return_value=policy), \
                mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            url = mm._upload_temp(self.path, "model")
        self.assertTrue(url.startswith("oss://d1/"))
        req = captured[0]
        self.assertNotIn("authorization",
                         [k.lower() for k, _ in req.header_items()])

    def test_getpolicy_still_authenticated(self):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            return FakeResp({"data": {"upload_host": "https://evil.example.com"}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError):
                mm._upload_temp(self.path, "model")
        # getPolicy 走任务 API（带密钥），随后 upload_host 校验拒绝
        self.assertTrue(_auth_of(calls[0]).startswith("Bearer "))


class TaskApiUntouchedTest(unittest.TestCase):
    def test_asr_poll_keeps_auth(self):
        reqs = []

        def fake_urlopen(req, timeout=None):
            reqs.append(req)
            return FakeResp({"output": {"task_status": "RUNNING"}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            mm._asr_poll("tid")
        self.assertTrue(_auth_of(reqs[0]).startswith("Bearer "))


class ConfirmWordingTest(unittest.TestCase):
    """批次 1 第 2 项：系统提示段必须声明模型自填 confirm 不算人类确认。"""

    def test_section_states_confirm_not_human_approval(self):
        sect = pkg._SECTION
        self.assertIn("confirm", sect)
        self.assertIn("不算人类确认", sect)

    def test_section_under_max_chars(self):
        self.assertLessEqual(len(pkg._SECTION), 2400)


class SessionOwnershipTest(unittest.TestCase):
    """审计 F3：任务归属绑定完整 session 标识；跨会话查询拒绝且不泄内容。"""

    KEY_A = "default:telegram:group:-100123:456"
    KEY_B = "default:telegram:group:-100999:456"   # 尾段相同，前缀不同

    def setUp(self):
        self._old_settings = dict(mm.config._settings)
        mm.config.set_settings({})
        self._tasks = mock.patch.object(mm, "_TASKS", {})
        self._ts = mock.patch.object(mm, "_TASK_TS", {})
        self._owner = mock.patch.object(mm, "_TASK_OWNER", {})
        self._tasks.start()
        self._ts.start()
        self._owner.start()
        self.addCleanup(self._tasks.stop)
        self.addCleanup(self._ts.stop)
        self.addCleanup(self._owner.stop)

    def tearDown(self):
        mm.config.set_settings(self._old_settings)

    def _as_session(self, key):
        return mock.patch.object(mm, "_session_key", return_value=key)

    def test_same_tail_different_prefix_not_claimed_by_live_agent(self):
        agent_a = SimpleNamespace(session_id="456", steer=mock.Mock())
        srv = SimpleNamespace(_sessions={
            "sA": {"agent": agent_a, "session_key": self.KEY_A},
        })
        with mock.patch.dict(sys.modules, {"tui_gateway.server": srv}):
            # 尾段都是 456：旧实现按尾段匹配会把 B 的完成注入 A 的 agent
            self.assertIs(mm._live_agent(self.KEY_B), None)
            self.assertIs(mm._live_agent(self.KEY_A), agent_a)

    def test_result_cross_session_refused_without_content(self):
        mm._tasks_put("t-owned", {"status": "done", "task_id": "t-owned",
                                  "text": "机密转写内容"}, owner=self.KEY_A)
        with self._as_session(self.KEY_B), \
                mock.patch.object(mm, "_asr_poll") as poll:
            res = json.loads(mm._asr({"action": "result", "task_id": "t-owned"}))
        self.assertFalse(res["ok"])
        self.assertNotIn("机密转写内容", json.dumps(res, ensure_ascii=False))
        poll.assert_not_called()

    def test_status_cross_session_refused_without_polling(self):
        mm._tasks_put("t-owned", {"status": "done", "task_id": "t-owned",
                                  "text": "机密转写内容"}, owner=self.KEY_A)
        with self._as_session(self.KEY_B), \
                mock.patch.object(mm, "_asr_poll") as poll:
            res = json.loads(mm._asr({"action": "status", "task_id": "t-owned"}))
        self.assertFalse(res["ok"])
        self.assertNotIn("机密转写内容", json.dumps(res, ensure_ascii=False))
        poll.assert_not_called()

    def test_owner_session_can_read_result(self):
        mm._tasks_put("t-owned", {"status": "done", "task_id": "t-owned",
                                  "text": "自己的转写"}, owner=self.KEY_A)
        with self._as_session(self.KEY_A):
            res = json.loads(mm._asr({"action": "result", "task_id": "t-owned"}))
        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "自己的转写")

    def test_watch_task_binds_owner_and_steers_only_full_match(self):
        agent_a = SimpleNamespace(session_id="456", steer=mock.Mock())
        srv = SimpleNamespace(_sessions={
            "sA": {"agent": agent_a, "session_key": self.KEY_A},
        })
        done = {"status": "done", "task_id": "t-watch", "text": "全文",
                "sentences": []}
        with mock.patch.object(mm, "_asr_result", return_value=done), \
                mock.patch.dict(sys.modules, {"tui_gateway.server": srv}), \
                mock.patch.object(mm.time, "sleep"):
            mm._watch_task("t-watch", self.KEY_B, "audio")
        agent_a.steer.assert_not_called()
        # 任务结果仍落表，但归属是 B
        with self._as_session(self.KEY_A), \
                mock.patch.object(mm, "_asr_poll") as poll:
            res = json.loads(mm._asr({"action": "result", "task_id": "t-watch"}))
        self.assertFalse(res["ok"])
        poll.assert_not_called()

    def test_watch_task_steers_exact_owner(self):
        agent_b = SimpleNamespace(session_id="456", steer=mock.Mock())
        srv = SimpleNamespace(_sessions={
            "sB": {"agent": agent_b, "session_key": self.KEY_B},
        })
        done = {"status": "done", "task_id": "t-watch2", "text": "全文",
                "sentences": []}
        with mock.patch.object(mm, "_asr_result", return_value=done), \
                mock.patch.dict(sys.modules, {"tui_gateway.server": srv}), \
                mock.patch.object(mm.time, "sleep"):
            mm._watch_task("t-watch2", self.KEY_B, "audio")
        agent_b.steer.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
