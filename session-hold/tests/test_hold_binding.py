# Regression (remediation B1/B2/B3): 会话绑定 / 删除连带清快照 / 回放代次。
# 纯离线 + 隔离临时 HERMES_HOME，绝不触碰线上 state.json。
# B1: 回注只认完整 session 标识相等; 无可靠宿主信号宁缺毋滥拒绝跨会话回注。
# B2: 删会话连带清它的 hold 状态与冻结快照 (on_session_delete 钩子 + 惰性兜底)。
# B3: 回放按暂停代次; 旧结案剧集不得被新暂停复用; 重挂丢弃旧快照。
# Run: python -B tests/test_hold_binding.py
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def _load_plugin(tmp_home):
    if str(PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGIN_DIR))
    import freeze as fz
    spec = importlib.util.spec_from_file_location(
        "session_hold_plugin", PLUGIN_DIR / "__init__.py")
    sh = importlib.util.module_from_spec(spec)
    sys.modules["session_hold_plugin"] = sh
    sys.modules["session_hold_plugin.freeze"] = fz
    spec.loader.exec_module(sh)
    sh._tui_server = lambda: None
    sh._cli_ref = lambda: None
    sh._home = lambda: Path(tmp_home)
    sh._state.clear()
    sh._loaded = False
    fz.PARKS._parks.clear()
    return sh, fz


class BindingBase(unittest.TestCase):
    _TMP_ROOT = (os.environ.get("BH_AGENT_WORKSPACE")
                 or os.environ.get("TMPDIR")) or None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="hold-bind-", dir=self._TMP_ROOT)
        self.home = Path(self._tmp.name)
        (self.home / "session-hold").mkdir(parents=True, exist_ok=True)
        self.sh, self.fz = _load_plugin(str(self.home))
        self.sh._approval_key = lambda: ""   # 隔离: 屏蔽宿主环境残留的路由 contextvar
        self.store = self.fz.SnapshotStore(lambda: self.home / "session-hold")
        self._sid_fn = getattr(self.sh, "_ctx_session_id",
                               lambda ctx: str((ctx or {}).get("session_id") or ""))

    def tearDown(self):
        self.fz.PARKS._parks.clear()
        self._tmp.cleanup()

    def seed(self, key, entry):
        self.sh._state[key] = dict(entry)
        with self.sh._lock:
            self.sh._persist_locked()

    def replay_mw(self):
        kw = {}
        if "session_id_fn" in self.fz.make_request_replay_middleware.__code__.co_varnames:
            kw["session_id_fn"] = self._sid_fn
        return self.fz.make_request_replay_middleware(
            self.sh._state, self.sh._lock, self.store,
            self.sh._mw_keys, lambda: self.sh._persist_locked(), **kw)


class TestReplaySessionBinding(BindingBase):
    """B1: 回放回注必须完整 session 标识相等, 拒绝跨会话 / 无信号回注。
    走真实 武装→park→/unhold→回放 流程, 不预埋绑定字段。"""

    def _park_then_unhold(self, key, park_session_id):
        # 武装 (显式 key) -> park 落快照 -> 模拟 /unhold (唤醒 parked 线程, 留 held+快照)
        # -> /unhold 命令走重启回放路径置 replay=pending。长 TTL 防降级 toolblock。
        self.sh._make_hold_command()(key)
        kw = {"park_ttl_secs": 3600}
        if "session_id_fn" in self.fz.make_park_middleware.__code__.co_varnames:
            kw["session_id_fn"] = self._sid_fn
        mw = self.fz.make_park_middleware(
            self.sh._state, self.sh._lock, self.store, lambda: self.sh._persist_locked(),
            self.sh._mw_keys, **kw)
        req = {"messages": [{"role": "user", "content": "frozen"}]}
        sent = threading.Event()
        t = threading.Thread(target=mw, kwargs={
            "request": req, "next_call": lambda r: sent.set(),
            "session_id": park_session_id, "task_id": ""}, daemon=True)
        t.start()
        for _ in range(200):
            if self.fz.PARKS.has_parked(key):
                break
            time.sleep(0.01)
        self.assertTrue(self.fz.PARKS.has_parked(key), "park 未落位")
        # register 先于快照 I/O: 等冻结文件真落盘再取死亡瞬间快照
        for _ in range(500):
            if self.store._path(key).exists():
                break
            time.sleep(0.01)
        durable = (self.home / "session-hold" / "state.json").read_bytes()
        snap = self.store.load(key)
        self.assertIsNotNone(snap)
        self.fz.PARKS.release(key)                   # 收掉 park 线程 (正常唤醒会清快照)
        t.join(5)
        self.assertTrue(sent.is_set())
        # 模拟重启: 把死亡瞬间的耐久状态写回, 内存态清空重读
        (self.home / "session-hold" / "state.json").write_bytes(durable)
        self.store.save(key, {"messages": snap["messages"]})
        self.sh._state.clear()
        self.sh._loaded = False
        self.sh._make_unhold_command()(key)          # 重启回放路径
        self.assertEqual(self.sh._state[key].get("replay"), "pending")

    def test_cross_session_replay_refused(self):
        # 在会话 A 里 park, 回放请求却来自会话 B -> 绝不把 A 的冻结上下文回注进 B
        self._park_then_unhold("A", "A")
        self.sh._approval_key = lambda: "A"          # 路由键仍指向 A, durable 会话已是 B
        mw = self.replay_mw()
        req = {"messages": [{"role": "user", "content": "live-B"}]}
        out = mw(req, session_id="B", task_id="")
        self.assertIsNone(out)                       # 不整段替换
        self.assertEqual(req["messages"], [{"role": "user", "content": "live-B"}])

    def test_no_durable_signal_replay_refused(self):
        # 宿主没给可靠 session 信号 (session_id 空) -> 宁缺毋滥, 不回注
        self._park_then_unhold("A", "A")
        self.sh._approval_key = lambda: "A"          # 只有路由键, 无 durable 信号
        mw = self.replay_mw()
        req = {"messages": [{"role": "user", "content": "live"}]}
        out = mw(req, session_id="", task_id="")
        self.assertIsNone(out)

    def test_matching_session_replay_allowed(self):
        # 完整标识相等 -> 正常回放 (不误伤合法路径)
        self._park_then_unhold("A", "A")
        mw = self.replay_mw()
        req = {"messages": [{"role": "user", "content": "kick"}]}
        out = mw(req, session_id="A", task_id="")
        self.assertIsNotNone(out)
        self.assertEqual(out["request"]["messages"][0]["content"], "frozen")


class TestDeleteCleansHold(BindingBase):
    """B2: 删会话连带清它的 hold 状态与冻结快照, 防孤儿快照重放旧对话。"""

    def test_delete_hook_clears_state_and_snapshot(self):
        self.seed("S-del", {"phase": "held", "mode": "park",
                            "held_at": time.time(), "bound_session_id": "S-del"})
        self.store.save("S-del", {"messages": [{"role": "user", "content": "old"}]})
        self.assertIsNotNone(self.store.load("S-del"))
        hook = getattr(self.sh, "_on_session_delete", None)
        self.assertIsNotNone(hook, "session-hold 必须订阅 on_session_delete 清快照")
        hook(session_id="S-del", reason="delete", deleted_ids=["S-del"])
        self.assertNotIn("S-del", self.sh._state)
        self.assertIsNone(self.store.load("S-del"))

    def test_delete_by_bound_id_clears_routing_key_entry(self):
        # 状态键是路由键, 但绑定的 durable id 被删 -> 同样清掉
        self.seed("route-key", {"phase": "held", "mode": "park",
                                "held_at": time.time(), "bound_session_id": "DUR-1"})
        self.store.save("route-key", {"messages": [{"role": "user", "content": "old"}]})
        self.sh._on_session_delete(session_id="DUR-1", reason="delete",
                                   deleted_ids=["DUR-1"])
        self.assertNotIn("route-key", self.sh._state)
        self.assertIsNone(self.store.load("route-key"))

    def test_archive_reason_does_not_clear(self):
        # archive 不是删除: 不清 hold (归档可恢复)
        self.seed("S-arch", {"phase": "held", "mode": "park", "held_at": time.time()})
        self.sh._on_session_delete(session_id="S-arch", reason="archive",
                                   deleted_ids=["S-arch"])
        self.assertIn("S-arch", self.sh._state)


class TestReplayGeneration(BindingBase):
    """B3: 回放按暂停代次; 旧结案剧集不得被新暂停复用其上下文窗口。"""

    def test_rearm_discards_stale_snapshot(self):
        # 旧暂停留下的快照, 新 /hold 重挂必须丢弃, 不得让新暂停复用旧上下文
        self.store.save("G1", {"messages": [{"role": "user", "content": "OLD-GEN"}]})
        self.seed("G1", {"phase": "held", "mode": "park", "held_at": time.time(),
                         "replay": "pending"})
        self.sh._resolve_key = lambda: ("G1", "approval")
        self.sh._make_hold_command()("")             # 重挂 = 新代次
        self.assertIsNone(self.store.load("G1"), "重挂必须丢弃旧代次快照")
        e = self.sh._state["G1"]
        self.assertEqual(e["phase"], "armed")
        self.assertNotIn("replay", e)

    def test_new_pause_does_not_reuse_old_episode(self):
        # 旧代次剧集残留 (gen=旧 armed_at), 条目被重新武装成新代次后,
        # 回放必须丢弃旧剧集、从帧1重新开始, 绝不复用旧上下文窗口 (l1/count)。
        old_gen = time.time() - 100
        self.seed("G2", {"phase": "held", "mode": "park", "replay": "pending",
                         "held_at": time.time(), "armed_at": time.time(),
                         "bound_session_id": "G2"})
        self.store.save("G2", {"messages": [{"role": "user", "content": "frozen"}]})
        mw = self.replay_mw()
        # 旧代次剧集: gen 与当前 armed_at 不符, l1 巨大 (若被复用会切片放行而非整换)
        mw.episodes["G2"] = {"count": 40, "l1": 999, "gen": old_gen}
        req = {"messages": [{"role": "user", "content": "kick"}]}
        out = mw(req, session_id="G2", task_id="")
        self.assertIsNotNone(out)
        # 新代次必须整段替换为冻结快照 (帧1), 而不是按旧 l1 切片放行
        self.assertEqual(out["request"]["messages"][0]["content"], "frozen")
        self.assertEqual(mw.episodes["G2"]["count"], 1)   # 剧集从帧1重计


class TestLazyOrphanSweep(BindingBase):
    """B2 惰性兜底: 删除时进程没在跑（钩子派不到）, 加载时扫孤儿快照。"""

    def test_register_drops_orphan_snapshot(self):
        # 快照在盘上, 但状态里已无对应条目 (会话被删, 钩子没清到) -> register 清掉
        self.store.save("ORPHAN", {"messages": [{"role": "user", "content": "old"}]})
        self.assertIsNotNone(self.store.load("ORPHAN"))
        self.assertNotIn("ORPHAN", self.sh._state)
        class _Ctx:
            def register_hook(self, *a, **k): pass
            def register_middleware(self, *a, **k): pass
            def register_command(self, *a, **k): pass
        self.sh.register(_Ctx())
        self.assertIsNone(self.store.load("ORPHAN"), "孤儿快照必须在加载时被清")

    def test_register_keeps_live_snapshot(self):
        # 状态里有条目的快照不是孤儿, 不得误清
        self.seed("LIVE", {"phase": "held", "mode": "park", "held_at": time.time()})
        self.store.save("LIVE", {"messages": [{"role": "user", "content": "keep"}]})
        class _Ctx:
            def register_hook(self, *a, **k): pass
            def register_middleware(self, *a, **k): pass
            def register_command(self, *a, **k): pass
        self.sh.register(_Ctx())
        self.assertIsNotNone(self.store.load("LIVE"), "活动快照不得被孤儿清扫误删")


if __name__ == "__main__":
    unittest.main(verbosity=2)