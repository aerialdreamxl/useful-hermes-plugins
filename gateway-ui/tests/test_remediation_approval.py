"""Deterministic approval races; fake identity and requests, no IPC listener."""
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from _env import scratch
from _loader import load_plugin

gui = load_plugin()
ah = gui.approval_host


class ApprovalRace(unittest.TestCase):
    def setUp(self):
        self.bus = scratch("remediation-approval")
        (self.bus / "approval_withdrawn.jsonl").unlink(missing_ok=True)
        self.release = threading.Event()
        self.entered = queue.Queue()
        self.threads = []
        self.out = {}
        wait = ah._wait_decision

        def blocked(request, entry):
            self.entered.put(request.request_id)
            self.release.wait(3)
            return wait(request, entry)

        for p in (patch.object(ah, "_BUS_DIR", self.bus),
                  patch.object(ah, "_STOP", threading.Event()),
                  patch.object(ah, "_IPC_TOKEN", "handshake"),
                  patch.object(ah, "_worker_identity", return_value=(101, "spawn")),
                  patch.object(ah, "_worker_alive", return_value=True),
                  patch.object(ah, "_wait_decision", side_effect=blocked),
                  patch.object(gui, "_Q", queue.Queue(1))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(ah._PENDING.clear)
        self.addCleanup(ah._SESSION_HINTS.clear)
        self.addCleanup(ah._RESPONSES.clear)
        self.addCleanup(self.finish)

    def finish(self):
        self.release.set()
        ah._STOP.set()
        for t in self.threads:
            t.join(2)

    @staticmethod
    def req(rid, timeout=20.0):
        return SimpleNamespace(request_id=rid, digest="d-" + rid, command="fake", description="fake",
                               surface="local", timeout_seconds=timeout, pattern_key="test",
                               allowed_choices=("once", "deny"), respond=lambda choice: choice)

    def start(self, r):
        t = threading.Thread(target=lambda: self.out.update({r.request_id: ah.present(r)}), daemon=True)
        self.threads.append(t)
        t.start()
        self.assertEqual(self.entered.get(timeout=2), r.request_id)

    def send(self, r):
        return ah._receive_ipc({"request_id": r.request_id, "digest": r.digest, "choice": "once",
                               "token": "handshake", "spawn_token": "spawn"}, 101)

    def collect(self):
        self.release.set()
        for t in self.threads:
            t.join(2)
        return self.out

    def test_full_session_key_cancellation_despite_full_telemetry_queue(self):
        sk = "agent:main:local:dm:" + "same-prefix" * 5
        a, b = self.req("a"), self.req("b")
        for r in (a, b):
            ah.note_request_session(r.request_id, sk + r.request_id)
            self.start(r)
        self.assertTrue(self.send(a)["ok"])
        gui._put("already_full")
        gui._on_loop_stopped(session_key=sk + "a")
        self.assertFalse(self.send(a)["ok"])
        self.assertTrue(self.send(b)["ok"])
        self.assertEqual(self.collect(), {"a": "no_response", "b": "once"})
        self.assertFalse(ah._RESPONSES)

    def test_cancel_between_hint_and_transport_start(self):
        r = self.req("before")
        ah.note_request_session(r.request_id, "agent:main:local:dm:before")
        gui._on_loop_stopped(session_key="agent:main:local:dm:before")
        self.release.set()
        self.assertEqual(ah.present(r), "no_response")

    def test_ipc_rejects_late_click_even_before_wait_loop_runs(self):
        r = self.req("late", timeout=0.1)
        self.start(r)
        time.sleep(0.15)
        self.assertFalse(self.send(r)["ok"])
        self.assertEqual(self.collect(), {"late": "no_response"})

    def test_staged_choice_not_applied_after_deadline(self):
        r = self.req("staged", timeout=0.5)
        self.start(r)
        self.assertTrue(self.send(r)["ok"])
        time.sleep(0.55)
        self.assertEqual(self.collect(), {"staged": "no_response"})
        self.assertFalse(ah._RESPONSES)

    def test_post_hook_reports_only_correlated_host_transport_result(self):
        r = self.req("hook")
        self.start(r)
        self.assertTrue(self.send(r)["ok"])
        self.assertEqual(self.collect(), {"hook": "once"})
        f = self.bus / "approval_withdrawn.jsonl"
        self.assertNotIn('"choice":"once"', f.read_text(encoding="utf-8"))
        for surface, digest in (("transport:other", r.digest), ("transport:gateway-ui", "bad")):
            gui._on_post_approval(surface=surface, request_id=r.request_id,
                                  request_digest=digest, choice="once")
        self.assertNotIn('"choice":"once"', f.read_text(encoding="utf-8"))
        gui._on_post_approval(surface="transport:gateway-ui", request_id=r.request_id,
                              request_digest=r.digest, choice="transport_interrupted")
        self.assertIn('"choice":"transport_interrupted"', f.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
