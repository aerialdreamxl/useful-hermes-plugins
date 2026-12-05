"""Offline storage tests; do not import the Hermes plugin entry point."""
import json
import multiprocessing as mp
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from freeze_store import FreezeStore


def snapshot(sid, model="a", act=True):
    return {"session_id": sid, "model": model, "decision": {"act": act}}


def _compete(root, ready, start, out, label):
    store = FreezeStore(root)
    ready.put(os.getpid())
    if not start.wait(10):
        raise RuntimeError("test did not release workers")
    status, winner = store.save_if_missing("s", snapshot("s", model=label))
    out.put((status, dict(winner) if winner is not None else None))


class FreezeStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="paperhermes-freeze-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.first = FreezeStore(self.root)
        self.second = FreezeStore(self.root)

    def test_save_keeps_the_first_snapshot_including_off(self):
        off = snapshot("s", act=False)
        self.assertEqual(self.first.lookup("s"), ("missing", None))
        self.assertEqual(self.first.save_if_missing("s", off), ("ok", off))
        self.assertEqual(self.second.save_if_missing("s", snapshot("s")), ("ok", off))
        self.assertEqual(FreezeStore(self.root).lookup("s"), ("ok", off))

    def test_cas_replaces_only_the_loaded_snapshot(self):
        old = self.first.save_if_missing("s", snapshot("s"))[1]
        candidate = snapshot("s", model="b")
        self.assertTrue(self.second.compare_and_set("s", old, candidate))
        self.assertFalse(self.first.compare_and_set("s", old, snapshot("s", act=False)))
        self.assertEqual(self.first.lookup("s"), ("ok", candidate))

    def test_rearm_prevents_stale_cas_even_if_identical_snapshot_wins(self):
        same = snapshot("s")
        old = self.first.save_if_missing("s", same)[1]
        self.second.save_if_missing("another", snapshot("another"))
        self.assertTrue(self.second.rearm("s"))
        self.assertEqual(self.first.lookup("s"), ("missing", None))
        self.assertEqual(self.second.save_if_missing("s", same), ("ok", same))
        self.assertFalse(self.first.compare_and_set("s", old, snapshot("s", model="b")))
        self.assertEqual(self.first.lookup("another"), ("ok", snapshot("another")))

    def test_melt_is_irreversible_for_old_handles_and_across_restart(self):
        old = self.first.save_if_missing("s", snapshot("s"))[1]
        self.assertFalse(self.first.is_melted("s"))
        self.assertTrue(self.second.melt("s"))
        self.assertTrue(self.second.melt("s"))
        self.assertTrue(self.first.is_melted("s"))
        self.assertEqual(self.first.lookup("s"), ("melted", None))
        self.assertFalse(self.first.rearm("s"))
        self.assertFalse(self.first.compare_and_set("s", old, snapshot("s", model="b")))
        self.assertEqual(self.first.save_if_missing("s", snapshot("s")), ("melted", None))
        self.assertEqual(FreezeStore(self.root).lookup("s"), ("melted", None))

    def test_melt_without_a_snapshot(self):
        self.assertTrue(self.first.melt("s"))
        self.assertEqual(self.second.lookup("s"), ("melted", None))
        self.assertEqual(self.second.lookup("other"), ("missing", None))

    def test_legacy_off_frozen_and_melted_import_once(self):
        off = snapshot("off", act=False)
        frozen = snapshot("on")
        bad = snapshot("not-the-key")
        legacy = self.root / "session_freezes.json"
        legacy.write_text(json.dumps({"version": 1, "sessions": {
            "off": off, "on": frozen, "old-melt": {"session_id": "old-melt", "melted": True},
            "bad": bad,
        }}), encoding="utf-8")
        original = legacy.read_bytes()
        self.assertEqual(self.first.lookup("off"), ("ok", off))
        self.assertEqual(self.first.lookup("on"), ("ok", frozen))
        self.assertTrue(self.first.is_melted("old-melt"))
        self.assertFalse(self.second.rearm("old-melt"))
        self.assertEqual(self.second.lookup("bad"), ("bad", None))
        self.assertFalse(self.second.rearm("bad"))
        self.assertTrue(self.second.rearm("off"))
        self.assertEqual(legacy.read_bytes(), original)
        # Once imported, removing the legacy fallback cannot resurrect melted snapshots.
        legacy.unlink()
        reopened = FreezeStore(self.root)
        self.assertEqual(reopened.lookup("old-melt"), ("melted", None))
        self.assertEqual(reopened.lookup("off"), ("missing", None))
        self.assertEqual(reopened.lookup("on"), ("ok", frozen))
        self.assertEqual(reopened.summary(), {"status": "ok", "frozen": 1, "committed": 0,
                                              "melted": 1, "bad": 1})

    def test_corrupt_legacy_never_bootstraps_an_empty_store(self):
        legacy = self.root / "session_freezes.json"
        for raw in (b'{', b'{"sessions":[]}', b'{"sessions":{},"sessions":{}}'):
            with self.subTest(raw=raw):
                legacy.write_bytes(raw)
                with self.assertLogs("freeze_store", level="WARNING"):
                    self.assertEqual(self.first.lookup("s"), ("bypass", None))
                    self.assertTrue(self.first.is_melted("s"))
                    self.assertEqual(self.first.save_if_missing("s", snapshot("s")), ("bypass", None))
                    self.assertFalse(self.first.rearm("s"))
                    self.assertFalse(self.first.melt("s"))
                self.assertEqual(list(self.root.iterdir()), [legacy])
                self.assertEqual(legacy.read_bytes(), raw)

    def test_corrupt_database_is_not_replaced_by_legacy(self):
        db = self.root / "session_freezes.sqlite3"
        legacy = self.root / "session_freezes.json"
        legacy.write_text('{"sessions":{}}', encoding="utf-8")
        for raw in (b"", b"not SQLite"):
            with self.subTest(raw=raw):
                db.write_bytes(raw)
                with self.assertLogs("freeze_store", level="WARNING"):
                    self.assertEqual(self.first.lookup("s"), ("bypass", None))
                    self.assertFalse(self.second.melt("s"))
                    self.assertFalse(self.second.rearm("s"))
                self.assertEqual(db.read_bytes(), raw)

    def test_validates_identity_and_does_not_create_an_invalid_row(self):
        for sid in (None, "", " ", "bad\0key", "bad\ud800key"):
            with self.subTest(sid=sid):
                self.assertEqual(self.first.lookup(sid), ("bad", None))
                self.assertEqual(self.first.save_if_missing(sid, snapshot(sid)), ("bad", None))
                self.assertFalse(self.first.melt(sid))
        self.assertEqual(self.first.save_if_missing("one", snapshot("two")), ("bad", None))
        self.assertEqual(self.first.save_if_missing("one", dict(snapshot("one"), melted=True)), ("bad", None))
        self.assertEqual(self.first.lookup("one"), ("missing", None))

    def test_two_processes_share_one_first_freeze(self):
        ctx = mp.get_context("spawn")
        ready = ctx.Queue()
        out = ctx.Queue()
        start = ctx.Event()
        workers = []
        try:
            for label in ("one", "two"):
                worker = ctx.Process(target=_compete, args=(self.root, ready, start, out, label))
                worker.start()
                workers.append(worker)
            self.assertNotEqual(ready.get(timeout=10), ready.get(timeout=10))
            start.set()
            first = out.get(timeout=10)
            self.assertEqual(first, out.get(timeout=10))
            status, winner = first
            self.assertEqual(status, "ok")
            self.assertIn(winner["model"], ("one", "two"))
            self.assertEqual(FreezeStore(self.root).lookup("s"), first)
        finally:
            for worker in workers:
                worker.join(5)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(5)
            ready.close()
            out.close()
        self.assertEqual([worker.exitcode for worker in workers], [0, 0])

    def test_busy_store_refuses_writes_instead_of_writing_without_lock(self):
        original = snapshot("s")
        expected = self.first.save_if_missing("s", original)[1]
        fast = FreezeStore(self.root, timeout=0.02)
        lock = sqlite3.connect(self.root / "session_freezes.sqlite3", isolation_level=None)
        try:
            lock.execute("BEGIN IMMEDIATE")
            with self.assertLogs("freeze_store", level="WARNING"):
                self.assertEqual(fast.save_if_missing("new", snapshot("new")), ("bypass", None))
                self.assertFalse(fast.compare_and_set("s", expected, snapshot("s", model="blocked")))
                self.assertFalse(fast.rearm("s"))
                self.assertFalse(fast.melt("s"))
        finally:
            lock.close()
        self.assertEqual(fast.lookup("new"), ("missing", None))
        self.assertEqual(fast.lookup("s"), ("ok", original))

    def test_failed_commit_does_not_report_success_or_leave_a_tombstone(self):
        original = snapshot("s")
        self.first.save_if_missing("s", original)
        fast = FreezeStore(self.root, timeout=0.02)
        reader = sqlite3.connect(self.root / "session_freezes.sqlite3", isolation_level=None)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM freezes").fetchone()
            with self.assertLogs("freeze_store", level="WARNING"):
                self.assertFalse(fast.melt("s"))
        finally:
            reader.close()
        self.assertEqual(fast.lookup("s"), ("ok", original))

    def test_bad_snapshot_row_bypasses_only_that_session(self):
        self.first.save_if_missing("s", snapshot("s"))
        db = sqlite3.connect(self.root / "session_freezes.sqlite3", isolation_level=None)
        try:
            db.execute("UPDATE freezes SET snapshot='{' WHERE sid='s'")
        finally:
            db.close()
        self.assertEqual(self.second.lookup("s"), ("bad", None))
        self.assertFalse(self.second.rearm("s"))
        self.assertEqual(self.second.save_if_missing("s", snapshot("s")), ("bad", None))
        self.assertEqual(self.second.save_if_missing("other", snapshot("other")), ("ok", snapshot("other")))
        self.assertTrue(self.first.melt("s"))
        self.assertEqual(self.second.lookup("s"), ("melted", None))


if __name__ == "__main__":
    unittest.main()
