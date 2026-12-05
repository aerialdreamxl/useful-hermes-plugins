"""Offline credential and MCP wire regressions with explicit host scopes."""
import importlib.util
import io
import json
import os
import sys
import unittest
import urllib.error
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from test_v05 import FakeCtx
from agent import secret_scope

# 关键：插件包按本测试所在树加载（RED/GREEN 双跑时备份树与工作树各自独立），
# 不借用 test_v05.load_plugin 里写死的工作树路径。
PLUGIN_DIR = str(Path(__file__).resolve().parents[1])


def load_plugin(here):
    # 规范包名 "dashscope_native"（相对 import 走 __package__，别名包名会断链）；
    # RED/GREEN 双跑本来就是两个进程，树间不会互相钉住。
    spec = importlib.util.spec_from_file_location(
        "dashscope_native", os.path.join(here, "__init__.py"),
        submodule_search_locations=[here])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dashscope_native"] = mod
    spec.loader.exec_module(mod)
    return mod


pkg = load_plugin(PLUGIN_DIR)
from dashscope_native import ds_web, ds_voice_tp


@contextmanager
def scope(profile, **secrets):
    home = str(Path(os.environ["HERMES_HOME"]) / profile)
    token = secret_scope.set_secret_scope(secrets, profile_home=home)
    try:
        yield
    finally:
        secret_scope.reset_secret_scope(token)


class Response(io.BytesIO):
    def __init__(self, data=None, sid=None):
        super().__init__(json.dumps(data).encode() if data is not None else b"")
        self.headers = Message()
        if sid:
            self.headers["mcp-session-id"] = sid


class McpServer:
    def __init__(self):
        self.calls = []
        self.sessions = 0
        self.errors = []

    def __call__(self, req, timeout):
        body = json.loads(req.data)
        method, sid = body["method"], req.get_header("Mcp-session-id")
        self.calls.append((method, sid, req.get_header("Authorization")))
        if method == "initialize":
            self.sessions += 1
            return Response({"jsonrpc": "2.0", "id": 1, "result": {}}, "sid-%s" % self.sessions)
        if method == "notifications/initialized":
            return Response()
        if self.errors:
            error = self.errors.pop(0)
            if isinstance(error, BaseException):
                raise error
            return Response({"jsonrpc": "2.0", "id": 2, "error": error})
        return Response({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": '{"pages": []}'}]}})


class ProfileScopeAndMcpTest(unittest.TestCase):
    def setUp(self):
        ds_web._mcpSessionCache.clear()
        self.ctx = FakeCtx({"model_api_mode": {"enabled": False}})
        pkg.register(self.ctx)
        self.web = self.ctx.registered["web"][0]
        self.server = McpServer()
        self.addCleanup(patch.stopall)
        patch("urllib.request.urlopen", side_effect=self.server).start()

    def test_availability_and_requests_use_only_scoped_secret(self):
        # 路由态（多 profile）红线：绑定作用域时绝不回落进程 env / 别 profile 的值。
        # 单 profile 无作用域时宿主语义保留 env 回落（get_secret overlay，不是盲布）。
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "ambient", "DASHSCOPE_TOKEN_PLAN_API_KEY": "ambient-tp",
                                     "DASHSCOPE_VOICE_ALLOW_ANTHROPIC_TOKEN": "1", "ANTHROPIC_AUTH_TOKEN": "ambient-other"}), \
                patch.object(secret_scope, "is_multiplex_active", return_value=True):
            with patch.object(secret_scope, "current_secret_scope", return_value=None):
                self.assertFalse(self.web.is_available())
                self.assertFalse(self.web.search("test")["success"])
                self.assertEqual(self.server.calls, [])
                self.assertTrue(all(not p.is_available() for p in self.ctx.registered["image"]))
                self.assertTrue(all(not p.is_available() for p in self.ctx.registered["tts"]))
            with scope("p1", DASHSCOPE_API_KEY="local-a", DASHSCOPE_TOKEN_PLAN_API_KEY="local-tp"):
                self.assertTrue(self.web.search("test")["success"])
                self.assertTrue(all(p.is_available() for p in self.ctx.registered["image"]))
                self.assertEqual(ds_voice_tp._resolve_key(self.ctx.get_config)[0], "local-tp")
            with scope("p2", FOREIGN_KEY="unrelated"):
                # p2 自己的作用域里没有 TP key：即便 env 里 DASHSCOPE_VOICE_ALLOW
                # _ANTHROPIC_TOKEN=1 且 ambient 有 ANTHROPIC_AUTH_TOKEN，也绝不把
                # 别 profile / 进程的凭证当本 profile 的 key 用（fail closed）。
                self.assertFalse(self.web.is_available())
                with self.assertRaises(RuntimeError):
                    ds_voice_tp._resolve_key(self.ctx.get_config)
        self.assertEqual({entry[2] for entry in self.server.calls}, {"Bearer local-a"})

    def test_same_key_different_profile_and_rotated_key_get_new_sessions(self):
        for p, k in [("p1", "a"), ("p2", "a"), ("p1", "a"), ("p1", "b"), ("p2", "a")]:
            with scope(p, DASHSCOPE_API_KEY=k):
                self.assertTrue(self.web.search("test")["success"])
        self.assertEqual(self.server.sessions, 3)
        self.assertEqual([x[1] for x in self.server.calls if x[0] == "tools/call"],
                         ["sid-1", "sid-2", "sid-1", "sid-3", "sid-2"])

    def test_explicit_http_expiry_rehandshakes_once(self):
        def gone(code):
            return urllib.error.HTTPError("https://example.invalid/", code, "gone", {}, None)

        with scope("p1", DASHSCOPE_API_KEY="a"):
            self.server.errors = [gone(404)]
            self.assertTrue(self.web.search("test")["success"])
            self.assertEqual(self.server.sessions, 2)
            self.server.errors = [gone(404), gone(404)]
            self.assertFalse(self.web.search("test")["success"])
            self.assertEqual(self.server.sessions, 3)  # 过期只重握手一次
            self.server.errors = [gone(401)]
            self.assertFalse(self.web.search("test")["success"])
            self.assertEqual(self.server.sessions, 3)  # 401 不是会话过期：不重握手

    def test_non_session_http_errors_never_retry(self):
        # 回归锁：修复前的行为是"任何错误都清缓存重握手重试一次"，403 会多烧一次会话。
        import urllib.error

        forbidden = urllib.error.HTTPError("https://example.invalid/", 403, "forbidden", {}, None)
        with scope("p1", DASHSCOPE_API_KEY="a"):
            self.server.errors = [forbidden]
            self.assertFalse(self.web.search("test")["success"])
            self.assertEqual(self.server.sessions, 1)
            tool_calls = [x for x in self.server.calls if x[0] == "tools/call"]
            self.assertEqual(len(tool_calls), 1)

    def test_only_explicit_jsonrpc_expiry_retries(self):
        with scope("p1", DASHSCOPE_API_KEY="a"):
            self.server.errors = [{"code": -32001, "message": "MCP session expired"}]
            self.assertTrue(self.web.search("test")["success"])
            self.assertEqual(self.server.sessions, 2)
            for error in ({"code": -32602, "message": "invalid parameters"},
                          {"code": -32001, "message": "quota exhausted"},
                          TimeoutError("network timeout")):
                with self.subTest(error=error):
                    self.server.errors = [error]
                    self.assertFalse(self.web.search("test")["success"])
                    self.assertEqual(self.server.sessions, 2)


if __name__ == "__main__":
    unittest.main()
