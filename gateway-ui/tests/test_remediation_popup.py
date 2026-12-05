"""Approval popup-manager race regressions (scratch bus, fake IPC, offscreen Qt)."""
import json
import os
import sys
import time
import unittest
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "worker"))
sys.path.insert(0, str(HERE.parent))   # approval_ipc（宿主侧包根）
sys.path.insert(0, str(HERE))

from PySide6.QtWidgets import QApplication  # noqa: E402
app = QApplication.instance() or QApplication([])

import approval_popup as ap  # noqa: E402
from _env import scratch  # noqa: E402


def req(rid):
    return {"request_id": rid, "digest": "d-" + rid, "command": "c", "description": "",
            "surface": "local", "session_key": rid, "pattern_key": "p",
            "allowed_choices": ["once", "deny"], "timeout_seconds": 300,
            "expires_ts": time.time() + 300}


class PopupRace(unittest.TestCase):
    def setUp(self):
        self.bus = scratch("remediation-popup")
        for f in self.bus.glob("approval_*"):
            f.unlink(missing_ok=True)
        self.sent = []
        ap.ApprovalResponseClient.send = staticmethod(
            lambda endpoint, payload, timeout=3.0: self.sent.append(payload)
            or {"ok": True, "status": "delivered"})
        self.mgr = ap.ApprovalPopupManager({"approval_endpoint": "ipc://fake"}, self.bus,
                                           get_cfg=lambda: {"popup_enabled": True},
                                           get_screen_rect=lambda: None, animate=False)

    def write_req(self, reqs):
        # 原子写（tmp+os.replace）：旧测试裸 write_text 在 mtime tick 内被双判签名
        # 吞掉，且宿主 write_json 也是 tmp+replace——测试须镜像生产写形。
        p = self.bus / "approval_req.json"
        tmp = self.bus / "approval_req.json.test.tmp"
        tmp.write_text(json.dumps({"seq": 1, "ts": time.time(), "requests": reqs}),
                       encoding="utf-8")
        os.replace(tmp, p)
        time.sleep(0.01)

    def test_delivered_but_not_consumed_survives_multiple_syncs(self):
        self.write_req([req("r1")])
        self.mgr.sync()
        self.mgr.popups["r1"].buttons["once"].click()
        app.processEvents()
        self.assertEqual(len(self.sent), 1)
        # 回执语义：ok=已送达暂存（status=delivered），不是结案
        self.assertEqual(self.mgr.last_resp["status"], "delivered")
        # 宿主尚未消费（req 快照仍有 r1）：连续多拍 sync 绝不重建/重发
        for _ in range(3):
            self.write_req([req("r1")])
            self.mgr.sync()
            app.processEvents()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("r1", self.mgr.popups)
        # 宿主撤回回执到达 → answered 标记释放（不随陈旧 rid 攒垃圾）
        with (self.bus / "approval_withdrawn.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"request_id": "r1", "reason": "completed",
                                "ts": time.time()}) + "\n")
        self.mgr.sync()
        self.assertNotIn("r1", self.mgr._answered)

    def test_rejected_send_allows_single_retry(self):
        # 宿主拒收（迟到/已封存 → ok=False）：窗维持可重试，重发恰好一次成功即闭
        ap.ApprovalResponseClient.send = staticmethod(
            lambda endpoint, payload, timeout=3.0: self.sent.append(payload)
            or {"ok": len(self.sent) > 1})
        self.write_req([req("r2")])
        self.mgr.sync()
        win = self.mgr.popups["r2"]
        win.buttons["once"].click()
        app.processEvents()
        self.assertIn("r2", self.mgr.popups)       # 拒收不收窗
        self.assertNotIn("r2", self.mgr._answered)
        self.assertEqual(len(self.sent), 1)
        win.buttons["once"].click()
        app.processEvents()
        self.assertNotIn("r2", self.mgr.popups)    # 送达即收窗（结案归宿主）
        self.assertIn("r2", self.mgr._answered)
        self.assertEqual(len(self.sent), 2)
        # 宿主消费（离开 req）→ answered 剪除；同 id 若被陈旧快照复活不再重发
        self.write_req([])
        self.mgr.sync()
        self.assertNotIn("r2", self.mgr._answered)

    def test_sample_click_writes_nothing(self):
        s = self.mgr.show_sample()
        s.buttons["once"].click()
        app.processEvents()
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.mgr._sample)


if __name__ == "__main__":
    unittest.main()
