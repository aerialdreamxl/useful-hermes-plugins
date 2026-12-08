"""Isolated approval transport tests; only inert request/response data."""
import os
import time
import unittest
from unittest.mock import patch

from _env import scratch
from _loader import load_plugin

ipc = load_plugin().approval_host.approval_ipc


class ApprovalIpc(unittest.TestCase):
    def test_reply_deadline_and_server_recovers_after_late_peer(self):
        endpoint = ipc.new_endpoint(scratch("audit-ipc"))

        def receipt(data, _pid):
            if data.get("kind") == "slow":
                time.sleep(0.65)
            return {"ok": False, "status": "test"}

        server = ipc.ApprovalResponseServer(endpoint, receipt)
        server.start()
        self.addCleanup(server.close)
        start = time.monotonic()
        try:
            ipc.ApprovalResponseClient.send(endpoint, {"kind": "slow"}, timeout=0.2)
        except OSError:
            pass
        self.assertLess(time.monotonic() - start, 0.55, "client read must obey the deadline")
        self.assertEqual(ipc.ApprovalResponseClient.send(endpoint, {"kind": "fast"}, timeout=1.5),
                         {"ok": False, "status": "test"})

    @unittest.skipUnless(os.name == "nt", "Windows named-pipe server PID")
    def test_rejects_unexpected_server_before_sending(self):
        endpoint = ipc.new_endpoint(scratch("audit-ipc"))
        received = []
        server = ipc.ApprovalResponseServer(endpoint, lambda data, pid: received.append(data) or {})
        server.start()
        self.addCleanup(server.close)
        with self.assertRaises(OSError):
            ipc.ApprovalResponseClient.send(endpoint, {"kind": "inert"}, timeout=0.2,
                                            expected_pid=os.getpid() + 1)
        self.assertFalse(received)


if __name__ == "__main__":
    unittest.main()
