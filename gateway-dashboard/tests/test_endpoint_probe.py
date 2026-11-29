"""gateway-dashboard 审计修复（2026-11）回归：端点探测时序 + 响应者身份。

全部 mock HTTP，不发真实包、不起真实进程、不依赖 hermes_cli。
运行：在插件目录下  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
import urllib.error
import email.message
from pathlib import Path
from unittest import mock

_PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _load_plugin():
    """按文件路径加载插件包（目录名带连字符，不能常规 import）。"""
    name = "gateway_dashboard_under_test"
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None  # 文件必在，类型收窄给静态检查
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


gd = _load_plugin()

# 宿主 /api/health 特征响应（web_routers/status.py:get_health 的形状，宿主实查）
HERMES_HEALTH = {"ok": True, "version": "2026.11.20", "displayVersion": "2026.11.20+3.gabc",
                 "commit": "abc1234", "auth_required": False}
IMPOSTOR_HEALTH = {"status": "up", "server": "nginx"}


class FakeResp:
    def __init__(self, status: int, body: bytes = b""):
        self.status = status
        self._buf = io.BytesIO(body)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        return self._buf.read(n)


class FakeOpener:
    """替身 _NO_REDIRECT_OPENER：按 URL 路由预制响应，并记录每一次调用。

    routes: [(url子串, 处理函数(url)->FakeResp 或 raise)]，未命中按 404。
    """

    def __init__(self, routes=None, raise_on_request=None):
        self.calls: list[str] = []
        self.routes = routes or []
        self.raise_on_request = raise_on_request  # e.g. ConnectionRefusedError

    def open(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        self.calls.append(url)
        if self.raise_on_request:
            raise self.raise_on_request
        for needle, fn in self.routes:
            if needle in url:
                return fn(url)
        return FakeResp(404, b'{"detail":"Not Found"}')


class TestLoopbackGate(unittest.TestCase):
    """非本地地址一律拒绝，且探测前不建立任何连接。"""

    def setUp(self):
        gd._kicked.clear()
        self.opener = FakeOpener([("/api/health", lambda u: FakeResp(200, json.dumps(HERMES_HEALTH).encode())),
                                  ("/", lambda u: FakeResp(200, b"<html></html>"))])
        self.p = mock.patch.object(gd, "_NO_REDIRECT_OPENER", self.opener)
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_already_serving_nonloopback_no_packet(self):
        for bad in ("10.0.0.5", "evil.example.com", "0.0.0.0", "8.8.8.8"):
            with self.subTest(host=bad):
                self.assertFalse(gd._already_serving(bad, 9120))
        self.assertEqual(self.opener.calls, [])  # 一个包都没发

    def test_responder_is_hermes_nonloopback_no_packet(self):
        self.assertFalse(gd._responder_is_hermes("203.0.113.9", 9120))
        self.assertEqual(self.opener.calls, [])

    def test_run_nonloopback_zero_requests_zero_spawn(self):
        ctx = mock.Mock()
        ctx.get_config.side_effect = lambda k, d=None: {"host": "evil.example.com",
                                                        "dashboard_port": 9120}.get(k, d)
        with mock.patch.object(gd, "_dashboard_root", return_value=Path("C:/fake")), \
             mock.patch.object(gd, "_web_dist_present", return_value=True), \
             mock.patch.object(gd, "_spawn") as spawn:
            gd._run(ctx)
        self.assertEqual(self.opener.calls, [])
        spawn.assert_not_called()


class TestProbeOrdering(unittest.TestCase):
    """校验前置：脏配置在任何 HTTP 连接之前被拒。"""

    def setUp(self):
        gd._kicked.clear()
        self.opener = FakeOpener([("/", lambda u: FakeResp(200, b"<html></html>"))])
        self.p = mock.patch.object(gd, "_NO_REDIRECT_OPENER", self.opener)
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_bad_port_never_probes(self):
        ctx = mock.Mock()
        ctx.get_config.side_effect = lambda k, d=None: "not-a-port" if k == "dashboard_port" else d
        with mock.patch.object(gd, "_dashboard_root", return_value=Path("C:/fake")), \
             mock.patch.object(gd, "_spawn") as spawn:
            gd._run(ctx)
        self.assertEqual(self.opener.calls, [])
        spawn.assert_not_called()

    def test_missing_web_dist_never_probes(self):
        # skip_build=True（默认）但 web_dist 缺失：_launch_cmd 拒启，且发生在探测之前
        ctx = mock.Mock()
        ctx.get_config.side_effect = lambda k, d=None: d
        with mock.patch.object(gd, "_dashboard_root", return_value=Path("C:/fake")), \
             mock.patch.object(gd, "_web_dist_present", return_value=False), \
             mock.patch.object(gd, "_spawn") as spawn:
            gd._run(ctx)
        self.assertEqual(self.opener.calls, [])
        spawn.assert_not_called()


class TestResponderIdentity(unittest.TestCase):
    """复用判断：响应者身份不符（或确认不了）就不复用。"""

    def test_hermes_signature_accepted(self):
        op = FakeOpener([("/api/health", lambda u: FakeResp(200, json.dumps(HERMES_HEALTH).encode()))])
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op):
            self.assertTrue(gd._responder_is_hermes("127.0.0.1", 9120))
        self.assertTrue(any("/api/health" in c for c in op.calls))

    def test_foreign_json_rejected(self):
        for body in (json.dumps(IMPOSTOR_HEALTH).encode(),
                     json.dumps({"ok": True}).encode(),          # 缺 version/auth_required
                     json.dumps({"ok": True, "version": 1, "auth_required": 0}).encode(),
                     b"not json"):
            op = FakeOpener([("/api/health", lambda u, b=body: FakeResp(200, b))])
            with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op), self.subTest(body=body[:24]):
                self.assertFalse(gd._responder_is_hermes("127.0.0.1", 9120))

    def test_non200_or_error_rejected(self):
        op = FakeOpener([("/api/health", lambda u: FakeResp(404, b"{}"))])
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op):
            self.assertFalse(gd._responder_is_hermes("127.0.0.1", 9120))
        op2 = FakeOpener(raise_on_request=ConnectionRefusedError())
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op2):
            self.assertFalse(gd._responder_is_hermes("127.0.0.1", 9120))

    def test_impostor_on_port_not_reused(self):
        """根路径有 HTTP 应答（旧探针会判“已在服务”直接复用），但 /api/health 特征
        不符 → 必须走自起分支，绝不回写 dashboard_url。"""
        gd._kicked.clear()
        op = FakeOpener([("/api/health", lambda u: FakeResp(200, json.dumps(IMPOSTOR_HEALTH).encode())),
                         ("/", lambda u: FakeResp(200, b"<html>other service</html>"))])
        ctx = mock.Mock()
        ctx.get_config.side_effect = lambda k, d=None: d
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op), \
             mock.patch.object(gd, "_dashboard_root", return_value=Path("C:/fake")), \
             mock.patch.object(gd, "_web_dist_present", return_value=True), \
             mock.patch.object(gd, "_spawn") as spawn, \
             mock.patch.object(gd, "_wait_ready", return_value=False), \
             mock.patch.object(gd, "_write_dashboard_url") as write_url:
            spawn.return_value = mock.Mock(pid=4242)
            gd._run(ctx)
        spawn.assert_called_once()                     # 不复用，重新拉起
        write_url.assert_not_called()                  # 没把冒名者写进状态

    def test_confirmed_hermes_reused(self):
        gd._kicked.clear()
        op = FakeOpener([("/api/health", lambda u: FakeResp(200, json.dumps(HERMES_HEALTH).encode())),
                         ("/", lambda u: FakeResp(200, b"<html></html>"))])
        ctx = mock.Mock()
        ctx.get_config.side_effect = lambda k, d=None: d
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op), \
             mock.patch.object(gd, "_dashboard_root", return_value=Path("C:/fake")), \
             mock.patch.object(gd, "_web_dist_present", return_value=True), \
             mock.patch.object(gd, "_spawn") as spawn, \
             mock.patch.object(gd, "_write_dashboard_url") as write_url:
            gd._run(ctx)
        spawn.assert_not_called()                      # 确认是 Hermes → 复用不双起
        write_url.assert_called_once_with("127.0.0.1", 9120)


class TestWaitReadyIdentity(unittest.TestCase):
    """自起后的握手同样必须身份确认，不再把“任何应答”当就绪。"""

    def test_impostor_never_ready(self):
        with mock.patch.object(gd, "_responder_is_hermes", return_value=False), \
             mock.patch.object(gd, "_already_serving", return_value=True), \
             mock.patch.object(gd, "_HANDSHAKE_TIMEOUT_S", 0.1), \
             mock.patch.object(gd, "_HANDSHAKE_INTERVAL_S", 0.01):
            self.assertFalse(gd._wait_ready("127.0.0.1", 9120))

    def test_confirmed_ready(self):
        with mock.patch.object(gd, "_responder_is_hermes", return_value=True):
            self.assertTrue(gd._wait_ready("127.0.0.1", 9120))


class TestAlreadyServingSemantics(unittest.TestCase):
    """F23 语义不回退：loopback 上任何 HTTP 状态码（含 401/302）都算有应答。"""

    def test_http_error_counts_as_serving(self):
        def raise401(url):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", email.message.Message(), io.BytesIO(b""))
        op = FakeOpener([("/api/health", lambda u: FakeResp(404, b"")), ("/", raise401)])
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op):
            self.assertTrue(gd._already_serving("127.0.0.1", 9120))

    def test_refused_not_serving(self):
        op = FakeOpener(raise_on_request=ConnectionRefusedError())
        with mock.patch.object(gd, "_NO_REDIRECT_OPENER", op):
            self.assertFalse(gd._already_serving("127.0.0.1", 9120))


if __name__ == "__main__":
    unittest.main(verbosity=2)
