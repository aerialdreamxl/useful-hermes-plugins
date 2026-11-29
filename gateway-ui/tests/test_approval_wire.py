# -*- coding: utf-8 -*-
"""test_approval_wire.py — 审批弹窗 main 收口接缝（PROMPT §12.4 断言 6/7，side-env offscreen）。

reload_settings 收 approval 块；_approval_enabled 门控；_ensure_approval_mgr 单例；
_sync_approval req 驱动；_show_sample_approval 样例；真窗点击经 IPC 送达而非
写共享 approval_resp / settings_req（A2）。全部 scratch 总线，绝不碰真实总线/config。
"""
import json
import os
import sys
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "worker"))
sys.path.insert(0, str(HERE))
from _env import scratch  # noqa: E402
BUS = scratch("gui28-approval-wire")
BUS.mkdir(parents=True, exist_ok=True)

# IPC 替身：approval_popup 里的 from approval_ipc import ... 命中此处（main 测试专用，
# 真 IPC 往返由 test_approval_host 覆盖）。记录每次点击载荷。
# audit2026-3：替身校验端点——弹窗必须把 supervisor 写进 tray_meta 的端点原样送达
# （approval 子块优先、顶层回退，见 CONTRACT §3/§11.2），空端点=发不出=缺陷复发。
SENT = []
class _FakeClient:
    @staticmethod
    def send(endpoint, payload, timeout=1.5):
        assert endpoint, "approval endpoint must be resolved before send"
        SENT.append({"endpoint": endpoint, "payload": payload})
        return {"ok": True}
import types as _types
_fake_mod = _types.ModuleType("approval_ipc")
_fake_mod.ApprovalResponseClient = _FakeClient
sys.modules["approval_ipc"] = _fake_mod

import main as m  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtCore import QRect  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

R = []
def ck(name, ok):
    R.append((name, bool(ok)))


def reset(approval_cfg=None):
    # audit2026-3：META 带 approval 子块端点（supervisor 现行写法）+ 顶层镜像键，
    # 点击用例必须验证真实端点随请求送达（层级统一，见 CONTRACT §3/§11.2）。
    m.META = {"bus_dir": str(BUS), "hermes_home": str(BUS),
              "approval": {"approval_endpoint": "ipc://fake-ep"},
              "approval_endpoint": "ipc://fake-ep"}
    m.PET["approval_mgr"] = None
    m.PET["approval_cfg"] = {} if approval_cfg is None else dict(approval_cfg)
    m.SETTINGS["view_mtime"] = 0.0
    m.SETTINGS["view_sig"] = None
    for f in BUS.glob("approval_*"):
        f.unlink(missing_ok=True)
    for f in BUS.glob("settings_req.json*"):
        f.unlink(missing_ok=True)
    SENT.clear()


def write_view(approval):
    (BUS / "settings_view.json").write_text(
        json.dumps({"top": {}, "pet": {}, "balance": {}, "approval": approval,
                    "explicit": {"approval": list(approval.keys())}}), encoding="utf-8")


def write_req(rid="r1"):
    (BUS / "approval_req.json").write_text(json.dumps(
        {"seq": 1, "ts": time.time(), "requests": [
            {"request_id": rid, "digest": "d-" + rid, "command": "rm -rf /x",
             "description": "样例", "surface": "transport:gateway-ui",
             "session_key": "agent:ns:desktop:dm:1", "pattern_key": "rm",
             "allowed_choices": ["once", "session", "always", "deny"],
             "timeout_seconds": 300, "expires_ts": time.time() + 300}]}),
        encoding="utf-8")


# ==================================== reload_settings 收 approval 块 ====
reset()
write_view({"popup_enabled": True, "popup_sounds": False, "transport_selected": True})
m.reload_settings()
ck("reload: approval_cfg populated", m.PET["approval_cfg"].get("popup_enabled") is True)
ck("reload: popup_sounds carried", m.PET["approval_cfg"].get("popup_sounds") is False)
ck("reload: transport_selected carried", m.PET["approval_cfg"].get("transport_selected") is True)
# 缺块 → 空（门控关）
reset()
(BUS / "settings_view.json").write_text(json.dumps({"top": {}, "pet": {}}), encoding="utf-8")
m.reload_settings()
ck("reload: absent approval block -> empty", m.PET["approval_cfg"] == {})

# ==================================== 门控 ====
reset({"popup_enabled": False})
ck("gate: disabled false", m._approval_enabled() is False)
reset({"popup_enabled": True})
ck("gate: enabled true", m._approval_enabled() is True)
reset()
ck("gate: missing key default false", m._approval_enabled() is False)

# ==================================== 管理器单例 + sync ====
reset({"popup_enabled": True})
mgr1 = m._ensure_approval_mgr()
mgr2 = m._ensure_approval_mgr()
ck("mgr: singleton", mgr1 is mgr2)
ck("mgr: stored in PET", m.PET["approval_mgr"] is mgr1)
write_req("r1")
m._sync_approval()
ck("sync: req creates popup via main", "r1" in mgr1.popups)
# 门控关 sync 收窗
m.PET["approval_cfg"] = {"popup_enabled": False}
m._sync_approval()
ck("sync: gating off clears", len(mgr1.popups) == 0)

# ==================================== 点击零 settings_req（A2）====
reset({"popup_enabled": True})
write_req("r1")
m._sync_approval()
mgr = m.PET["approval_mgr"]
win = mgr.popups["r1"]
win.buttons["once"].click()
app.processEvents()
ck("A2: click never writes approval_resp", not (BUS / "approval_resp.json").exists())
ck("A2: click ZERO settings_req", not (BUS / "settings_req.json").exists())
ck("A2: click sent via IPC", len(SENT) == 1 and SENT[0]["payload"]["choice"] == "once")
# audit2026-3：端点层级回归——弹窗必须解析出 supervisor 写的端点（子块优先、顶层回退）
ck("wire: click carries resolved endpoint", bool(SENT) and SENT[0]["endpoint"] == "ipc://fake-ep")
mgr._write_resp("r1", "d-r1", "once")
ck("wire: approval sub-block takes priority", SENT[-1]["endpoint"] == "ipc://fake-ep")
m.META.pop("approval_endpoint")
mgr._write_resp("r1", "d-r1", "once")
ck("wire: sub-block only still resolves", SENT[-1]["endpoint"] == "ipc://fake-ep")
m.META["approval_endpoint"] = "ipc://top-fallback-ep"
m.META["approval"] = {}
mgr._write_resp("r1", "d-r1", "once")
ck("wire: top-level fallback used", SENT[-1]["endpoint"] == "ipc://top-fallback-ep")
m.META.pop("approval_endpoint")
m.META["approval"] = {}
ok_no_ep = mgr._write_resp("r1", "d-r1", "once")
ck("wire: no endpoint -> send refused, not crash", ok_no_ep is False)
# audit2026-2：发送失败 → 弹窗维持可重试（不标已答、不收窗）
reset({"popup_enabled": True})
write_req("r1")
m._sync_approval()
mgr2 = m.PET["approval_mgr"]
mgr2._write_resp = lambda rid, digest, choice: False   # 模拟 IPC 发送失败
win = mgr2.popups["r1"]
win.buttons["once"].click()
app.processEvents()
ck("retry: failed send keeps popup tracked", "r1" in mgr2.popups)
ck("retry: failed send not marked answered", "r1" not in mgr2._answered)
ck("retry: popup shows retry hint", "重试" in win.lbl_countdown.text())
win.retry_hint(); win._tick_countdown()
ck("retry: hint survives countdown tick", "重试" in win.lbl_countdown.text())
mgr2._write_resp = lambda rid, digest, choice: True    # 宿主恢复
win.buttons["once"].click()
app.processEvents()
ck("retry: success then closes popup", "r1" not in mgr2.popups and "r1" in mgr2._answered)

# ==================================== 样例钩子 ====
reset({"popup_enabled": False})   # 门控关也能弹样例
s = m._show_sample_approval()
ck("sample: hook returns window", s is not None)
ck("sample: sample mode", s.sample is True)
s.buttons["deny"].click()
app.processEvents()
ck("sample: click no approval_resp", not (BUS / "approval_resp.json").exists())
ck("sample: click no settings_req", not (BUS / "settings_req.json").exists())

# ==================================== tick 不炸（审批同步纳入）====
reset({"popup_enabled": True})
write_view({"popup_enabled": True, "popup_sounds": True})   # tick 内 reload 会读快照
write_req("r1")
# 构造最小 tray/menu 替身跑 tick（审批同步段）
class _FakeTrayIcon:
    def setIcon(self, *a): pass
    def setToolTip(self, *a): pass
class _FakeMenu:
    _actions_map = {}
m.STATE["data"] = {"pet_state": "await", "active_sessions": 0, "verbose": False,
                   "tray": {"light": "yellow", "tier": "等待人类批准 1 项"},
                   "pending_approvals": 1, "writer_pid": os.getpid(), "boot_ts": time.time()}
m.STATE["ts"] = time.time()
import tray as tray_mod
tray_mod.STATE = m.STATE
tray_mod.META = m.META
m.tray = tray_mod   # 生产由 _main_inner 赋值；测试装置补齐（tick 用 main.tray）
try:
    m.tick(app, _FakeTrayIcon(), _FakeMenu())
    tick_ok = True
except Exception:
    tick_ok = False
ck("tick: runs with approval sync (no raise)", tick_ok)
_mgr = m.PET["approval_mgr"]
ck("tick: approval popup created during tick", _mgr is not None and "r1" in _mgr.popups)

fails = [n for n, ok in R if not ok]
print(f"\nSUMMARY: {len(R)-len(fails)}/{len(R)} PASS" + ("" if not fails else f"  FAIL({len(fails)})"))
for n, ok in R:
    print((" ok " if ok else " !! ") + n)
print("PASS" if not fails else "FAIL")
sys.exit(1 if fails else 0)
