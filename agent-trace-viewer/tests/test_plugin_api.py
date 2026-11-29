"""agent-trace-viewer 回归测试（2026-11 审计修复）。

全部离线：假库建在系统临时目录，绝不触碰真实 state.db；宿主核心模块
（hermes_cli.web_server）以 mock 顶替，不需要 Dashboard 服务在跑。

覆盖：
1. 无令牌回环来源 /export → 403（loopback 不再豁免）
2. 带令牌 /export → 从假库导出 OpenAI messages[]
3. 外层已认证主体（token_authenticated / native_http_principal）→ 放行
4. _connect() 是真只读连接（file: URI + mode=ro，无 immutable）
5. 列表/消息只读接口不受影响

运行：python -m unittest discover -s tests -v （在插件根目录）
"""

from __future__ import annotations

import asyncio
import gc
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from fastapi import HTTPException  # noqa: E402

from dashboard import plugin_api  # noqa: E402

FAKE_TOKEN = "audit2026-fake-session-token"


class _State:
    """request.state 的最小替身（属性袋）。"""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Client:
    def __init__(self, host):
        self.host = host


class _FakeRequest:
    """Request 替身：headers/query/client/state/app 形状与 starlette 一致。"""

    def __init__(self, host="127.0.0.1", headers=None, token=None, state=None,
                 auth_required=False):
        self.headers = headers or {}
        self.query_params = {"token": token} if token else {}
        self.client = _Client(host)
        self.state = state or _State()
        self.app = _FakeApp(auth_required)


class _FakeApp:
    def __init__(self, auth_required=False):
        self.state = _State(auth_required=auth_required)


def _make_fake_db(path: Path) -> None:
    """scratch 假库（WAL，模拟宿主在写的形态）——不是、也永远不会是真实 state.db。"""
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, display_name TEXT, title TEXT,"
        " model TEXT, source TEXT, profile_name TEXT, message_count INTEGER,"
        " tool_call_count INTEGER, started_at REAL, last_activity_at REAL,"
        " archived INTEGER, system_prompt TEXT)"
    )
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,"
        " content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,"
        " timestamp REAL, reasoning TEXT, reasoning_content TEXT, compacted INTEGER,"
        " active INTEGER)"
    )
    con.execute(
        "INSERT INTO sessions VALUES ('s1','演示会话','演示会话','m1','cli','default',"
        " 3, 1, 1700000000, 1700000100, 0, '你是助手。')"
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls,"
        " tool_name, timestamp, reasoning, reasoning_content, compacted, active)"
        " VALUES ('s1','user','你好',NULL,NULL,NULL,1700000001,NULL,NULL,0,1)"
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls,"
        " tool_name, timestamp, reasoning, reasoning_content, compacted, active)"
        " VALUES ('s1','assistant','正在查',NULL,"
        " '[{\"id\":\"call_1\",\"function\":{\"name\":\"lookup\","
        "\"arguments\":\"{\\\"q\\\":\\\"x\\\"}\"}}]',NULL,1700000002,'先想一下',NULL,0,1)"
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls,"
        " tool_name, timestamp, reasoning, reasoning_content, compacted, active)"
        " VALUES ('s1','tool','42','call_1',NULL,'lookup',1700000003,NULL,NULL,0,1)"
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls,"
        " tool_name, timestamp, reasoning, reasoning_content, compacted, active)"
        " VALUES ('s1','session_meta','internal',NULL,NULL,NULL,1700000004,NULL,NULL,0,1)"
    )
    con.commit()
    con.close()


class AuditFixTests(unittest.TestCase):
    def setUp(self):
        # 假库建在 scratch 下自建目录（任务约束），不用系统临时目录
        _scratch = Path(r"D:\01-AI\Hermes-Agent\Data\cache\scratch")
        base = _scratch if _scratch.is_dir() else Path(tempfile.gettempdir())
        self.tmpdir = Path(tempfile.mkdtemp(prefix="atv-audit2026-", dir=base))
        self.addCleanup(self._drop_tmpdir)
        self.db = self.tmpdir / "state.db"
        _make_fake_db(self.db)
        self._db_patch = mock.patch.object(
            plugin_api, "_state_db_path", return_value=self.db
        )
        self._db_patch.start()
        self.addCleanup(self._db_patch.stop)
        self._tok_patch = mock.patch.object(
            plugin_api, "_core_session_token", return_value=FAKE_TOKEN
        )
        self._tok_patch.start()
        self.addCleanup(self._tok_patch.stop)

    def _drop_tmpdir(self):
        gc.collect()  # Windows: 先让未显式关闭的 sqlite 连接释放，再删假库目录
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, coro):
        return asyncio.run(coro)

    # ------------------------------------------------------------------
    # 1) 无令牌回环 → 403
    # ------------------------------------------------------------------
    def test_loopback_without_token_is_refused(self):
        for host in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"):
            req = _FakeRequest(host=host)
            with self.assertRaises(HTTPException) as ctx:
                plugin_api._require_export_token(req)
            self.assertEqual(ctx.exception.status_code, 403, f"host={host}")
        # 端点级：同样 403，且不触库
        with self.assertRaises(HTTPException) as ctx:
            self._run(plugin_api.export_messages("s1", _FakeRequest(host="127.0.0.1")))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_nonloopback_without_token_still_refused(self):
        with self.assertRaises(HTTPException) as ctx:
            plugin_api._require_export_token(_FakeRequest(host="10.1.2.3"))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_wrong_token_from_loopback_refused(self):
        req = _FakeRequest(host="127.0.0.1", headers={"X-Hermes-Session-Token": "nope"})
        with self.assertRaises(HTTPException) as ctx:
            plugin_api._require_export_token(req)
        self.assertEqual(ctx.exception.status_code, 403)

    # ------------------------------------------------------------------
    # 2) 带令牌 → 导出假库内容
    # ------------------------------------------------------------------
    def test_export_with_header_token(self):
        req = _FakeRequest(host="127.0.0.1",
                           headers={"X-Hermes-Session-Token": FAKE_TOKEN})
        out = self._run(plugin_api.export_messages("s1", req))
        roles = [m["role"] for m in out["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])
        self.assertNotIn("session_meta", roles)
        self.assertEqual(out["messages"][0]["content"], "你是助手。")
        asst = out["messages"][2]
        self.assertEqual(asst["tool_calls"][0]["function"]["name"], "lookup")
        self.assertEqual(asst["reasoning_content"], "先想一下")
        self.assertEqual(out["meta"]["message_count"], 4)
        self.assertEqual(out["meta"]["schema"], "openai-chat-completions-messages")

    def test_export_with_bearer_and_query_token(self):
        req = _FakeRequest(host="10.9.9.9", headers={"authorization": f"Bearer {FAKE_TOKEN}"})
        self._run(plugin_api.export_messages("s1", req))  # 不抛即通过
        req = _FakeRequest(host="10.9.9.9", token=FAKE_TOKEN)
        out = self._run(plugin_api.export_messages("s1", req))
        self.assertEqual(out["meta"]["session_id"], "s1")

    def test_export_unknown_session_404_after_auth(self):
        req = _FakeRequest(host="127.0.0.1",
                           headers={"X-Hermes-Session-Token": FAKE_TOKEN})
        with self.assertRaises(HTTPException) as ctx:
            self._run(plugin_api.export_messages("nope", req))
        self.assertEqual(ctx.exception.status_code, 404)

    # ------------------------------------------------------------------
    # 3) 外层已认证主体（与核心 _require_token 同口径）
    # ------------------------------------------------------------------
    def test_host_principal_bypasses_token_check(self):
        plugin_api._require_export_token(
            _FakeRequest(host="127.0.0.1", state=_State(token_authenticated=True)))
        plugin_api._require_export_token(
            _FakeRequest(host="127.0.0.1", state=_State(native_http_principal={"uid": "local"})))
        plugin_api._require_export_token(
            _FakeRequest(host="127.0.0.1", state=_State(hosted_http_authenticated=True)))
        plugin_api._require_export_token(  # OAuth 门：cookie 会话即权威
            _FakeRequest(host="10.0.0.1", state=_State(session={"u": 1}),
                         auth_required=True))
        # 门开启但无会话 → 依旧 403
        with self.assertRaises(HTTPException):
            plugin_api._require_export_token(
                _FakeRequest(host="127.0.0.1", auth_required=True))

    # ------------------------------------------------------------------
    # 4) 只读连接属性
    # ------------------------------------------------------------------
    def test_connect_is_read_only_uri(self):
        # 捕获 _connect 实际传给 sqlite3.connect 的 URI，证明 file:+mode=ro+uri=True
        # 且不含 immutable（不加 immutable=1 是为了 WAL 能跟随写入方）。
        real_connect = sqlite3.connect
        seen: list = []

        def spy(*args, **kwargs):
            seen.append((args, kwargs))
            return real_connect(*args, **kwargs)

        with mock.patch.object(plugin_api.sqlite3, "connect", side_effect=spy):
            con = plugin_api._connect()
        try:
            self.assertEqual(len(seen), 1)
            (uri,), kwargs = seen[0][0], seen[0][1]
            self.assertTrue(uri.startswith("file:"), uri)
            self.assertIn("mode=ro", uri)
            self.assertNotIn("immutable", uri)
            self.assertTrue(kwargs.get("uri"), "must open with uri=True")
            self.assertEqual(con.row_factory, sqlite3.Row)
            db_seen = con.execute("PRAGMA database_list").fetchone()[2]
            self.assertEqual(os.path.normcase(db_seen), os.path.normcase(str(self.db)))
            for stmt in ("INSERT INTO sessions (id) VALUES ('evil')",
                         "CREATE TABLE hack(a)",
                         "DELETE FROM messages"):
                with self.assertRaises(sqlite3.OperationalError, msg=stmt):
                    con.execute(stmt)
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 4)
            # WAL 跟随：写入方新提交的行，只读连接要看得见（immutable 做不到）。
            # 先 rollback 结束隐式读事务，否则本连接会停在旧快照上。
            con.rollback()
            writer = sqlite3.connect(str(self.db))
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(
                "INSERT INTO messages (session_id, role, content, timestamp,"
                " compacted, active) VALUES ('s1','user','新行',1700000005,0,1)")
            writer.commit()
            writer.close()
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 5)
        finally:
            con.close()
        src = Path(plugin_api.__file__).read_text(encoding="utf-8")
        self.assertNotIn("PRAGMA query_only", src)

    # ------------------------------------------------------------------
    # 5) 只读列表接口不受影响
    # ------------------------------------------------------------------
    def test_list_and_messages_still_work(self):
        # 直接调用绕过 FastAPI 依赖注入，Query 默认值需显式实参
        out = self._run(plugin_api.list_sessions(limit=100, offset=0, q=""))
        self.assertEqual(out["sessions"][0]["id"], "s1")
        msgs = self._run(plugin_api.session_messages(
            "s1", limit=300, offset=0, order="latest"))
        self.assertEqual(msgs["count"], 4)
        self.assertEqual([m["role"] for m in msgs["messages"]],
                         ["user", "assistant", "tool", "session_meta"])


if __name__ == "__main__":
    unittest.main()
