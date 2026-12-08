# -*- coding: utf-8 -*-
"""小红书同账号跨 worker 有界串行回归（审计 F4，全 mock，无真实 Cookie/网络）。

覆盖：同账号并发第二个调用在锁超时后响亮拒绝（不静默排队、不起第二个 worker）；
不同账号互不阻塞；worker 异常后锁必须释放；正常串行完成后锁释放。
"""

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if os.path.dirname(_ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(_ROOT))
xhs = importlib.import_module("aerialdreams-toolsets.groups.xiaohongshu")
config = importlib.import_module("aerialdreams-toolsets.common.config")
sideenv = importlib.import_module("aerialdreams-toolsets.common.sideenv")


def _cookie_rows(tag):
    return [{"name": "a1", "value": "fake-a1-" + tag, "domain": ".xiaohongshu.com"},
            {"name": "webId", "value": "fake-web-" + tag, "domain": ".xiaohongshu.com"},
            {"name": "web_session", "value": "fake-session-" + tag, "domain": ".xiaohongshu.com"}]


class QueueBase(unittest.TestCase):
    def setUp(self):
        self._old_settings = dict(config._settings)
        self._old_home = config._home
        self.tmp = tempfile.TemporaryDirectory(prefix="xhsq_")
        self.addCleanup(self.tmp.cleanup)
        config.set_home(self.tmp.name)
        self.cookie_file = os.path.join(self.tmp.name, "cookies.json")
        with open(self.cookie_file, "w", encoding="utf-8") as f:
            json.dump(_cookie_rows("acctA"), f)
        config.set_settings({"xiaohongshu.cookie_json_path": self.cookie_file})
        # 锁超时压到测试可用的量级；真实默认值远大于此
        self._old_timeout = getattr(xhs, "LOCK_TIMEOUT", None)
        if hasattr(xhs, "LOCK_TIMEOUT"):
            self._p = patch.object(xhs, "LOCK_TIMEOUT", 0.5)
            self._p.start()
            self.addCleanup(self._p.stop)
        self.env = patch.object(sideenv, "environment_interpreter", return_value="py-side")
        self.env.start()
        self.addCleanup(self.env.stop)

    def tearDown(self):
        config.set_settings(self._old_settings)
        config.set_home(self._old_home)

    def _set_account(self, tag):
        with open(self.cookie_file, "w", encoding="utf-8") as f:
            json.dump(_cookie_rows(tag), f)


class SameAccountSerializationTest(QueueBase):
    def test_second_call_refused_loudly_while_first_runs(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_worker(interpreter, script, payload, timeout=90):
            calls.append(payload)
            entered.set()
            release.wait(60)
            return {"ok": True, "data": {"nickname": "n"}}

        results = {}

        def first():
            results["first"] = json.loads(xhs.handler({"action": "me"}))

        with patch.object(sideenv, "run_worker", side_effect=slow_worker):
            t = threading.Thread(target=first, daemon=True)
            t.start()
            self.assertTrue(entered.wait(5), "第一个调用没有进入 worker")
            # 同账号第二个调用：必须在锁超时后响亮拒绝，而不是排队到第一个结束
            started = time.time()
            second = json.loads(xhs.handler({"action": "me"}))
            waited = time.time() - started
            release.set()
            t.join(10)

        self.assertFalse(second["ok"], second)
        self.assertTrue(second.get("error"))
        self.assertLess(waited, 8.0, "第二个调用疑似静默排队而非有界拒绝")
        self.assertEqual(len(calls), 1, "同账号并发起跑了第二个 worker")
        self.assertTrue(results["first"]["ok"])

    def test_lock_released_after_success(self):
        with patch.object(sideenv, "run_worker", return_value={"ok": True, "data": {}}) as run:
            r1 = json.loads(xhs.handler({"action": "me"}))
            r2 = json.loads(xhs.handler({"action": "me"}))
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(run.call_count, 2)

    def test_lock_released_after_worker_exception(self):
        with patch.object(sideenv, "run_worker", side_effect=RuntimeError("boom")):
            r1 = json.loads(xhs.handler({"action": "me"}))
        self.assertFalse(r1["ok"])
        with patch.object(sideenv, "run_worker", return_value={"ok": True, "data": {}}) as run:
            r2 = json.loads(xhs.handler({"action": "me"}))
        self.assertTrue(r2["ok"], "worker 异常后锁没有释放")
        self.assertEqual(run.call_count, 1)

    def test_different_accounts_do_not_block_each_other(self):
        entered = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()

        def slow_worker(interpreter, script, payload, timeout=90):
            if payload["cookies"]["web_session"].endswith("acctA"):
                entered.set()
                release.wait(60)
            else:
                second_entered.set()
            return {"ok": True, "data": {}}

        results = {}

        def first():
            results["first"] = json.loads(xhs.handler({"action": "me"}))

        with patch.object(sideenv, "run_worker", side_effect=slow_worker):
            t = threading.Thread(target=first, daemon=True)
            t.start()
            self.assertTrue(entered.wait(5))
            self._set_account("acctB")
            results["second"] = json.loads(xhs.handler({"action": "me"}))
            # 不同账号必须能立刻进 worker，而不是等 acctA 的 60 秒占位结束
            self.assertTrue(second_entered.wait(0.5),
                            "不同账号被同账号锁误伤（第二个 worker 迟迟未启动）")
            release.set()
            t.join(10)
        self.assertTrue(results["second"]["ok"], results["second"])
        self.assertTrue(results["first"]["ok"])

    def test_validation_errors_do_not_take_the_lock(self):
        # 参数错误在锁之前拒绝：不能因为一个坏请求把账号锁占住
        with patch.object(sideenv, "run_worker", return_value={"ok": True, "data": {}}) as run:
            bad = json.loads(xhs.handler({"action": "search", "keyword": "k", "page": 9}))
            self.assertFalse(bad["ok"])
            good = json.loads(xhs.handler({"action": "me"}))
            self.assertTrue(good["ok"])
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)