"""session-hold 过期机回归（审计 2026-11-29）。

全部离线 + 隔离临时 HERMES_HOME：绝不触碰线上 Data\\session-hold\\state.json。
覆盖：armed 过期、held/park 老化过期（不再重挂/不再回放/不再拦工具）、
缺快照诚实提示、正常放行不误伤、CLI 续跑目标错配拒绝。

跑法（本目录）：python -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent.parent
_FRESH = str(PLUGIN_DIR) not in sys.path


def _load_plugin(tmp_home: str):
    """按 hermes 的加载方式取回插件模块：先顶层 import freeze（目录名带连字符，
    无法按包名导入；__init__.py 的 flat-import 兜底路径正是为此而设），再把同一
    实例登记为包内子模块 —— 否则相对导入会造出第二份 freeze（PARKS/_SNAPSTORE
    双身份，测试与插件各说各话）。"""
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    import freeze as fz
    spec = importlib.util.spec_from_file_location(
        "session_hold_plugin", PLUGIN_DIR / "__init__.py")
    sh = importlib.util.module_from_spec(spec)
    sys.modules["session_hold_plugin"] = sh
    sys.modules["session_hold_plugin.freeze"] = fz  # 单一身份
    spec.loader.exec_module(sh)
    assert sh._freeze is fz, "freeze module identity split"
    # These unit tests never need live TUI/CLI discovery, which can bootstrap a runtime.
    sh._tui_server = lambda: None
    sh._cli_ref = lambda: None
    sh._home = lambda: Path(tmp_home)               # 隔离：state.json/frozen/ 重定向
    sh._state.clear()
    sh._loaded = False
    fz.PARKS._parks.clear()
    return sh, fz


class HoldExpiryBase(unittest.TestCase):
    # Windows 下 Python 不认 TMPDIR：显式指定，绝不在插件目录里留测试残渣
    _TMP_ROOT = (os.environ.get("BH_AGENT_WORKSPACE")
                 or os.environ.get("TMPDIR")) or None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hold-test-",
                                                dir=self._TMP_ROOT)
        self.home = Path(self._tmp.name)
        (self.home / "session-hold").mkdir(parents=True, exist_ok=True)
        self.sh, self.fz = _load_plugin(str(self.home))

    def tearDown(self):
        self.fz.PARKS._parks.clear()
        self._tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def seed(self, key, entry):
        self.sh._state[key] = dict(entry)
        with self.sh._lock:
            self.sh._persist_locked()

    def state_file(self):
        p = self.home / "session-hold" / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def unhold(self, key):
        return self.sh._make_unhold_command()(key)


class TestArmedExpiry(HoldExpiryBase):
    """armed 从未触发：超过 ARM_TTL 即过期清除。"""

    def test_stale_arm_dropped_on_load(self):
        old = time.time() - self.fz.ARM_TTL_SECS - 60
        # 直接写隔离 state.json 副本，模拟重启后加载
        (self.home / "session-hold" / "state.json").write_text(json.dumps({
            "S1": {"phase": "armed", "armed_at": old, "mode": "park"}}),
            encoding="utf-8")
        self.assertIsNone(self.sh._entry("S1"))
        self.assertNotIn("S1", self.state_file())

    def test_fresh_arm_survives(self):
        self.seed("S1", {"phase": "armed", "armed_at": time.time(), "mode": "park"})
        e = self.sh._entry("S1")
        self.assertIsNotNone(e)
        self.assertEqual(e["phase"], "armed")
        self.assertIn("S1", self.state_file())


class TestHeldParkAging(HoldExpiryBase):
    """held/park 老化界限：>24h 不再用于重挂/回放/拦工具，并允许安全清理。"""

    OLD = 24 * 3600 + 3600

    def test_expired_held_does_not_repark(self):
        # 旧 held/park 记录（同会话返回）不得再 park —— 请求直接放行
        st = {"S1": {"phase": "held", "mode": "park", "held_at": time.time() - self.OLD}}
        called = []
        mw = self.fz.make_park_middleware(
            st, threading.RLock(), self.fz.SnapshotStore(lambda: self.home),
            lambda: None, lambda ctx: (ctx.get("session_id", ""),),
            park_ttl_secs=0.05)
        req = {"messages": [{"role": "user", "content": "hi"}]}
        out = mw(request=req, next_call=lambda r: called.append(r) or "SENT",
                 session_id="S1", task_id="")
        self.assertEqual(out, "SENT")
        self.assertEqual(called, [req])
        self.assertFalse(self.fz.PARKS.has_parked("S1"))

    def test_expired_held_purged_by_unhold_and_not_reparked(self):
        self.seed("S1", {"phase": "held", "mode": "park", "parked_at": time.time() - self.OLD})
        msg = self.unhold("S1")
        self.assertIn("no active hold", msg)
        self.assertIn("cleaned up", msg)          # 过期清理有反馈，不是静默
        self.assertNotIn("S1", self.state_file())  # 允许安全清理：落盘也无残留

    def test_expired_replay_episode_ends_not_resumes(self):
        # 老化界限优先于回放：不得把过期记录当「原请求」重放
        store = self.fz.SnapshotStore(lambda: self.home / "session-hold")
        store.save("S1", {"messages": [{"role": "user", "content": "frozen"}]})
        st = {"S1": {"phase": "held", "mode": "park", "replay": "pending",
                     "held_at": time.time() - self.OLD}}
        lock = threading.RLock()
        mw = self.fz.make_request_replay_middleware(
            st, lock, store, lambda ctx: (ctx.get("session_id", ""),), lambda: None)
        out = mw({"messages": [{"role": "user", "content": "anything"}],
                  "model": "m"}, session_id="S1", task_id="")
        self.assertIsNone(out)                       # 帧原样放行，不整段替换
        self.assertEqual(st["S1"]["phase"], "released")
        self.assertFalse(st["S1"].get("replay"))

    def test_expired_toolblock_does_not_block_tools(self):
        # 误伤面：老化记录不再拦任何工具，也不再拦 pre_llm 上下文
        self.seed("S1", {"phase": "held", "mode": "toolblock",
                         "held_at": time.time() - self.OLD})
        pre = self.sh._make_pre_tool_call()
        self.assertIsNone(pre("terminal", {}, session_id="S1", task_id="T"))
        self.assertNotIn("S1", self.sh._state)
        pre_llm = self.sh._make_pre_llm_call()
        self.assertIsNone(pre_llm(session_id="S1", task_id="T2",
                                  user_message="hello"))

    def test_expired_armed_does_not_repark(self):
        # armed 从未触发且已超时：同样不得 park（统一状态机，非两套 TTL）
        st = {"S1": {"phase": "armed", "mode": "park",
                     "armed_at": time.time() - self.fz.ARM_TTL_SECS - 60}}
        mw = self.fz.make_park_middleware(
            st, threading.RLock(), self.fz.SnapshotStore(lambda: self.home),
            lambda: None, lambda ctx: (ctx.get("session_id", ""),),
            park_ttl_secs=0.05)
        req = {"messages": [{"role": "user", "content": "hi"}]}
        out = mw(request=req, next_call=lambda r: "SENT", session_id="S1", task_id="")
        self.assertEqual(out, "SENT")
        self.assertFalse(self.fz.PARKS.has_parked("S1"))

    def test_fresh_held_not_collateral_damaged(self):
        # 正常不误伤（一）：本进程 parked 线程在场的老化键，/unhold 走唤醒路径
        self.seed("S1", {"phase": "held", "mode": "park",
                         "parked_at": time.time() - self.OLD})
        ev = threading.Event()
        self.fz.PARKS.register("S1", ev)     # 老化清理必须跳过活动 parked 键
        msg = self.unhold("S1")
        self.assertIn("parked API call continues", msg)
        self.assertTrue(ev.is_set())
        self.assertIn("S1", self.sh._state)   # 生命周期归 park 循环管，不被 reap
        # 正常不误伤（二）：新鲜 held/park 记录照旧可解，只按上下文降级说明
        self.seed("S2", {"phase": "held", "mode": "park", "held_at": time.time()})
        msg2 = self.unhold("S2")
        self.assertIn("resumes the held work", msg2)
        self.assertNotIn("expired", msg2)      # 没过期就别吓唬用户
        self.assertEqual(self.state_file()["S2"]["phase"], "idle")
        self.assertTrue(self.state_file()["S2"].get("resume_note"))


class TestHonestMissingSnapshot(HoldExpiryBase):
    """缺快照 / 回放文案：诚实提示，不假装逐字恢复。"""

    def test_replay_armed_wording_is_honest(self):
        store = self.fz.SnapshotStore(lambda: self.home / "session-hold")
        store.save("S1", {"messages": [{"role": "user", "content": "frozen"}]})
        self.seed("S1", {"phase": "held", "mode": "park", "held_at": time.time()})
        msg = self.unhold("S1")
        # 明确：回放的是消息行；不是整份请求逐字恢复
        self.assertTrue(("message rows" in msg) or ("message" in msg and "exact" in msg),
                        msg)
        self.assertNotIn("the frozen API call replays", msg)
        e = self.state_file()["S1"]
        self.assertEqual(e.get("replay"), "pending")

    def test_held_park_without_snapshot_degrades_honestly(self):
        # held/park 但快照缺失（从未落盘/已被清扫）：退回续跑回合并说明原因
        self.seed("S1", {"phase": "held", "mode": "park", "held_at": time.time()})
        msg = self.unhold("S1")
        self.assertNotIn("replay armed", msg)          # 没快照就绝不许诺回放
        self.assertTrue("one-shot" in msg or "continuation" in msg, msg)
        self.assertEqual(self.state_file()["S1"]["phase"], "idle")


class TestCommandTargetBinding(HoldExpiryBase):
    """命令绑定：CLI 续跑目标与会话键错配时必须拒绝，不得静默塞错会话。"""

    class _Q(list):
        def put(self, item):
            self.append(item)

    class _CLI:
        def __init__(self, sid):
            self.session_id = sid
            self._pending_input = TestCommandTargetBinding._Q()

    def test_mismatch_refused(self):
        cli = self._CLI("CLI-SESSION")
        self.sh._cli_ref = lambda: cli
        self.assertFalse(self.sh._kick_cli("OTHER-SESSION", "note"))
        self.assertEqual(list(cli._pending_input), [])   # 队列必须干净

    def test_matching_key_accepted(self):
        cli = self._CLI("CLI-SESSION")
        self.sh._cli_ref = lambda: cli
        self.assertTrue(self.sh._kick_cli("CLI-SESSION", "note"))
        self.assertEqual(list(cli._pending_input), ["note"])

    def test_unhold_wrong_key_does_not_kick_cli(self):
        # 端到端：/unhold <别的key> 时 CLI 队列不被污染，回退到按 key 落账
        cli = self._CLI("CLI-SESSION")
        self.sh._cli_ref = lambda: cli
        self.sh._tui_server = lambda: None
        self.seed("OTHER-SESSION", {"phase": "armed",
                                    "armed_at": time.time(), "mode": "park"})
        msg = self.unhold("OTHER-SESSION")
        self.assertEqual(list(cli._pending_input), [])
        self.assertIn("queued", msg)
        self.assertEqual(self.state_file()["OTHER-SESSION"].get("resume_note"),
                         self.sh._resume_note(""))


class TestReArmHygiene(HoldExpiryBase):
    """重挂不继承旧时间戳：否则老化界限会误杀新挂起/旧回放标记冒名复活。"""

    def test_hold_command_clears_stale_timestamps(self):
        self.sh._resolve_key = lambda: ("S1", "approval")
        self.seed("S1", {"phase": "held", "mode": "park",
                         "held_at": time.time() - 3 * 24 * 3600,
                         "parked_at": time.time() - 3 * 24 * 3600,
                         "replay": "pending", "last_tool": "terminal"})
        msg = self.sh._make_hold_command()("")
        self.assertIn("armed", msg)
        e = self.state_file()["S1"]
        self.assertEqual(e["phase"], "armed")
        for k in ("held_at", "parked_at", "replay", "last_tool"):
            self.assertNotIn(k, e)                       # 旧痕迹全部清空
        self.assertGreater(e["armed_at"], time.time() - 60)
        self.assertFalse(self.fz.is_expired(e))          # 新挂起立即可用


class TestParkCancellation(HoldExpiryBase):
    KEY = "FAKE-SESSION"
    REQUEST = {"messages": [{"role": "user", "content": "fake request"}]}

    def setUp(self):
        super().setUp()
        self.sh._tui_server = lambda: None
        self.sh._cli_ref = lambda: None
        self.sh._make_hold_command()(self.KEY)
        self.parked = threading.Event()
        self.middleware = self.fz.make_park_middleware(
            self.sh._state, self.sh._lock, self.sh._SNAPSTORE, self.sh._persist_locked,
            lambda ctx: (self.KEY,), log_fn=self._observe_park)

    def _observe_park(self, message):
        if message.startswith("parked at"):
            self.parked.set()

    def _start_turn(self):
        sent = threading.Event()
        worker = threading.Thread(target=self.middleware, args=(self.REQUEST, lambda req: sent.set()),
                                  daemon=True)
        worker.start()
        return worker, sent

    def test_unhold_while_snapshot_is_being_written(self):
        store = self.sh._SNAPSTORE
        rearm = store.rearm
        writing, finish = threading.Event(), threading.Event()

        def paused_rearm(key, request):
            writing.set()
            return finish.wait(5) and rearm(key, request)

        with patch.object(store, "rearm", paused_rearm):
            worker, sent = self._start_turn()
            try:
                self.assertTrue(writing.wait(5))
                reply = self.unhold(self.KEY)
                finish.set()
                self.assertIn("parked API call continues", reply)
                self.assertTrue(sent.wait(5), "the same turn must continue without a second /unhold")
            finally:
                finish.set()
                # If the old implementation missed /unhold, await registration before releasing.
                self.parked.wait(5)
                self.fz.PARKS.release(self.KEY)
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(store.load(self.KEY))
        self.assertNotIn(self.KEY, self.state_file())

    def test_canceled_snapshot_failure_does_not_degrade_new_hold(self):
        store = self.sh._SNAPSTORE
        writing, finish = threading.Event(), threading.Event()

        def failed_rearm(key, request):
            writing.set()
            finish.wait(5)
            return False

        with patch.object(store, "rearm", failed_rearm):
            worker, sent = self._start_turn()
            try:
                self.assertTrue(writing.wait(5))
                hold = self.sh._make_hold_command()
                self.assertIn("disarmed", hold(f"off {self.KEY}"))
                self.assertIn("armed", hold(self.KEY))
            finally:
                finish.set()
                worker.join(5)
        self.assertTrue(sent.is_set())
        self.assertEqual(self.state_file()[self.KEY]["phase"], "armed")
        self.assertEqual(self.state_file()[self.KEY]["mode"], "park")

        self.parked.clear()
        worker, sent = self._start_turn()
        try:
            self.assertTrue(self.parked.wait(5))
            self.assertFalse(sent.is_set(), "only another /unhold may release the new hold")
            self.assertIsNotNone(store.load(self.KEY))
            self.assertIn("parked API call continues", self.unhold(self.KEY))
            self.assertTrue(sent.wait(5))
        finally:
            self.fz.PARKS.release(self.KEY)
            worker.join(5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
