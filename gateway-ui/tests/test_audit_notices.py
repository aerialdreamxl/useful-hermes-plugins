"""Host-to-worker bounded notice stream regressions, no Qt or live transport."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _loader import load_plugin

host = load_plugin()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import main as worker
from notices import NoticeTracker


def snapshot(sm):
    return json.loads(json.dumps({"notice": sm.notice, **getattr(sm, "notice_view", lambda: {})()}))


class NoticeQueue(unittest.TestCase):
    def test_burst_survives_one_snapshot_and_plays_in_order(self):
        sm = host.StateMachine()
        fake_flash = SimpleNamespace(active=False, start_flash=Mock())
        tracker = NoticeTracker(now_fn=lambda: 100)
        with patch.object(worker, "NOTICE_TRACKER", tracker), \
             patch.object(worker, "TRAY_FLASH", fake_flash), \
             patch.object(worker, "STATE", {"data": snapshot(sm)}):
            worker._notice_reactions()
            sm._emit_notice("done", 100, "desktop")
            sm._emit_notice("failed", 100, "desktop")
            worker.STATE["data"] = snapshot(sm)
            worker._notice_reactions()
            fake_flash.active = True
            worker._notice_reactions()
            self.assertEqual([c.args[0] for c in fake_flash.start_flash.call_args_list], ["done"])
            fake_flash.active = False
            worker._notice_reactions()
            worker._notice_reactions()
            self.assertEqual([c.args[0] for c in fake_flash.start_flash.call_args_list],
                             ["done", "failed"])

    def test_no_startup_replay_bounded_tail_and_restart_epoch(self):
        sm = host.StateMachine()
        sm._emit_notice("done", 100, "desktop")
        tracker = NoticeTracker(now_fn=lambda: 100)
        self.assertIsNone(tracker.feed(snapshot(sm)))
        for _ in range(100):
            sm._emit_notice("done", 100, "desktop")
        current = snapshot(sm)
        self.assertEqual(len(current.get("notices", [])), 16)
        self.assertEqual(tracker.feed(current)["seq"], 86)
        restarted = host.StateMachine()
        restarted._emit_notice("failed", 100, "desktop")
        event = tracker.feed(snapshot(restarted))
        self.assertIsNotNone(event)
        self.assertEqual((event["seq"], event["kind"]), (1, "failed"))

    def test_disabled_and_expired_notices_are_not_replayed(self):
        sm = host.StateMachine()
        tracker = NoticeTracker(now_fn=lambda: 1000)
        tracker.feed(snapshot(sm))
        sm._emit_notice("done", 1000, "desktop")
        current = snapshot(sm)
        fake_flash = SimpleNamespace(active=False, start_flash=Mock())
        with patch.object(worker, "NOTICE_TRACKER", tracker), \
             patch.object(worker, "TRAY_FLASH", fake_flash), \
             patch.object(worker, "STATE", {"data": current}), \
             patch.dict(worker.PET, {"cfg": {"event_reactions": False}}):
            worker._notice_reactions()
        sm._emit_notice("failed", 1000, "desktop")
        next_notice = tracker.feed(snapshot(sm))
        self.assertIsNotNone(next_notice)
        self.assertEqual(next_notice["kind"], "failed")
        sm._emit_notice("done", 100, "desktop")
        sm._emit_notice("failed", 1000, "desktop")
        self.assertEqual(tracker.feed(snapshot(sm))["kind"], "failed")


if __name__ == "__main__":
    unittest.main()
