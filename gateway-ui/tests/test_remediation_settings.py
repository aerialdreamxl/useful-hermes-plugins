"""Deterministic settings-bus regressions: queue no-loss, read-back, token fail closed."""
import json
import os
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "worker"))

from _env import scratch  # noqa: E402
from _loader import load_plugin  # noqa: E402

gui = load_plugin()


class FakeCtx:
    def __init__(self, store=None, break_at=None):
        self.store = dict(store or {})
        self.writes = []
        self.break_at = break_at       # key whose persisted value lies
    def get_config(self, key, default=None):
        return self.store.get(key, default)
    def set_config(self, key, value):
        self.writes.append((key, value))
        if key == self.break_at:       # simulate writer silently losing the value
            self.store[key] = {"scale": 0.7}
        else:
            self.store[key] = value


class Watcher(unittest.TestCase):
    def setUp(self):
        self.home = scratch("remediation-settings-host")
        self.bus = self.home / "cache" / "gateway-ui"
        self.bus.mkdir(parents=True, exist_ok=True)
        for f in ("settings_req.json", "settings_ack.json", ".bus_token"):
            (self.bus / f).unlink(missing_ok=True)
        self.ctx = FakeCtx({"pet": {"slug": "jue", "scale": 0.7}})
        self.stop = threading.Event()
        for p in (patch.object(gui, "_home", lambda: self.home),
                  patch.object(gui, "_CTX", self.ctx),
                  patch.object(gui, "_BUS_TOKEN", {"v": ""}),
                  patch.object(gui, "_REQ_DONE", [])):
            p.start()
            self.addCleanup(p.stop)
        gui._STOP = self.stop
        self.token = gui._write_bus_token(self.bus)
        gui._BUS_TOKEN["v"] = self.token
        self.thread = threading.Thread(target=gui._settings_watcher,
                                       args=(self.stop,), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.stop.set()
        self.thread.join(2)

    def send(self, rid, key, value, token=None, wait=True):
        body = {"id": rid, "ts": time.time(), "key": key, "value": value,
                "token": self.token if token is None else token}
        gui.write_json(self.bus / "settings_req.json", body)
        if wait:
            deadline = time.time() + 3
            while time.time() < deadline:
                ack = gui.read_json(self.bus / "settings_ack.json", None)
                if isinstance(ack, dict) and ack.get("id") == rid:
                    return ack
                time.sleep(0.05)
            self.fail("ack timeout for " + rid)

    def test_rapid_different_keys_all_settled(self):
        # 真实协议连发（worker outbox 单飞握手）：不同设置连发必须逐条结算零丢单。
        import main as wk
        wk.META = {"bus_dir": str(self.bus), "gateway_pid": os.getpid(),
                   "spawn_token": "t", "pet": {"slug": "jue", "scale": 0.7}}
        wk.PET["cfg"] = dict(wk.META["pet"])
        wk.SETTINGS["pending"].clear()
        wk.SETTINGS["outbox"].clear()
        wk.SETTINGS["inflight"] = None
        (self.bus / ".bus_token").write_text(self.token, encoding="utf-8")
        wanted = (("tray_enabled", False), ("verbose_log", True),
                  ("pet.topmost", False), ("bus_enabled", False),
                  ("degrade_window_s", 600))
        for k, v in wanted:
            wk.request_setting(k, v, source="settings")
        deadline = time.time() + 8
        while time.time() < deadline and wk.SETTINGS["outbox"]:
            wk.read_ack()
            wk.retry_inflight()
            time.sleep(0.05)
        wk.read_ack()
        self.assertEqual(wk.SETTINGS["outbox"], [])
        st = self.ctx.store
        for k, v in wanted:
            got = st["pet"].get("topmost") if k.startswith("pet.") else st.get(k)
            self.assertEqual(got, v, f"lost setting {k}")
        self.assertEqual(list(wk.SETTINGS["pending"]), [])

    def test_duplicate_id_resends_previous_ack_without_rewrit(self):
        a = self.send("dup1", "tray_enabled", True)
        self.assertTrue(a["ok"])
        n = len(self.ctx.writes)
        b = self.send("dup1", "tray_enabled", True)
        self.assertEqual((b["ok"], b["id"], len(self.ctx.writes)), (True, "dup1", n))

    def test_readback_mismatch_reports_failure(self):
        self.ctx.break_at = "pet"
        a = self.send("rb1", "pet.scale", 2.0)
        self.assertFalse(a["ok"])
        self.assertIn("read-back", a["error"])

    def test_missing_host_token_writes_are_refused(self):
        gui._BUS_TOKEN["v"] = ""
        a = self.send("nc1", "tray_enabled", False, token="anything")
        self.assertFalse(a["ok"])
        self.assertIn("token", a["error"])
        self.assertNotIn("tray_enabled", self.ctx.store)


class Worker(unittest.TestCase):
    def setUp(self):
        import main as wk
        self.wk = wk
        self.bus = scratch("remediation-settings-worker")
        for f in self.bus.glob("settings_*"):
            f.unlink(missing_ok=True)
        wk.META = {"bus_dir": str(self.bus), "gateway_pid": os.getpid(),
                   "spawn_token": "t", "pet": {"slug": "jue", "scale": 0.7}}
        wk.PET["cfg"] = dict(wk.META["pet"])
        wk.SETTINGS["pending"].clear()
        wk.SETTINGS["outbox"].clear()
        wk.SETTINGS["inflight"] = None
        (self.bus / ".bus_token").write_text("tok", encoding="utf-8")

    def file(self):
        return gui.read_json(self.bus / "settings_req.json", None) or {}

    def test_queue_survives_no_ack_and_drains_in_order(self):
        wk = self.wk
        ids = [wk.request_setting(k, v, source="settings")
               for k, v in (("pet.scale", 1.0), ("pet.roam", False),
                            ("pet.topmost", False))]
        self.assertEqual(self.file().get("id"), ids[0])
        self.assertEqual(len(wk.SETTINGS["outbox"]), 3)
        # stray ack（非队头 id，宿主不会先结算它）：不得吞队列、不得推进
        gui.write_json(self.bus / "settings_ack.json",
                       {"id": ids[2], "ok": True, "key": "pet.topmost", "value": False})
        wk.read_ack()
        self.assertEqual(self.file().get("id"), ids[0])
        self.assertEqual(len(wk.SETTINGS["outbox"]), 3)
        self.assertEqual(wk.SETTINGS["inflight"], ids[0])
        for rid, (k, v) in zip(ids, (("pet.scale", 1.0), ("pet.roam", False),
                                     ("pet.topmost", False))):
            gui.write_json(self.bus / "settings_ack.json",
                           {"id": rid, "ok": True, "key": k, "value": v})
            wk.read_ack()
        self.assertEqual(list(wk.SETTINGS["pending"]), [])
        self.assertEqual(wk.SETTINGS["outbox"], [])
        self.assertIsNone(wk.SETTINGS["inflight"])

    def test_worker_forwards_each_ack_to_open_window_and_timeout_settles(self):
        wk = self.wk
        received = []
        wk.SETTINGS_WIN["win"] = SimpleNamespace(accept_ack=received.append)
        self.addCleanup(wk.SETTINGS_WIN.update, win=None)
        first = wk.request_setting("pet.scale", 2.0, source="settings")
        second = wk.request_setting("pet.scale", 1.2, source="settings")
        third = wk.request_setting("pet.scale", 0.7, source="settings")
        for rid in (first, second):
            gui.write_json(self.bus / "settings_ack.json", {"id": rid, "ok": True})
            wk.read_ack()
        self.assertEqual([row["id"] for row in received], [first, second])
        wk.retry_inflight(now=time.time() + 60)
        self.assertEqual(received[-1]["id"], third)
        self.assertFalse(received[-1]["ok"])
        self.assertEqual(wk.SETTINGS["pending"], {})

    def test_full_queue_rejects_without_evicting_head(self):
        wk = self.wk
        for i in range(wk.REQ_OUTBOX_MAX):
            wk.request_setting("pet.scale", i)
        head = self.file()["id"]
        with self.assertRaisesRegex(RuntimeError, "队列已满"):
            wk.request_setting("pet.scale", 1.5)
        self.assertEqual(wk.SETTINGS["outbox"][0]["id"], head)

    def test_head_write_failure_retried_and_eventually_settles(self):
        wk = self.wk
        rid = wk.request_setting("pet.scale", 2.0, source="settings")
        self.assertEqual(self.file().get("id"), rid)
        (self.bus / "settings_req.json").unlink()   # simulated lost delivery
        wk.SETTINGS["inflight_ts"] = time.time() - 10
        wk.retry_inflight()
        self.assertEqual(self.file().get("id"), rid)
        gui.write_json(self.bus / "settings_ack.json",
                       {"id": rid, "ok": True, "key": "pet.scale", "value": 2.0})
        wk.read_ack()
        self.assertEqual(list(wk.SETTINGS["pending"]), [])
        self.assertIsNone(wk.SETTINGS["inflight"])

    def test_token_is_read_fresh_per_request(self):
        wk = self.wk
        rid = wk.request_setting("pet.slug", "fairy", source="settings")
        self.assertEqual(self.file()["token"], "tok")
        (self.bus / ".bus_token").write_text("rotated", encoding="utf-8")
        # rotate token mid-flight; ack arrives, next flush must carry the new token
        gui.write_json(self.bus / "settings_ack.json",
                       {"id": rid, "ok": True, "key": "pet.slug", "value": "fairy"})
        wk.read_ack()
        rid2 = wk.request_setting("pet.slug", "jue", source="settings")
        self.assertEqual(self.file()["token"], "rotated")
        self.assertEqual(rid2, self.file()["id"])


if __name__ == "__main__":
    unittest.main()
