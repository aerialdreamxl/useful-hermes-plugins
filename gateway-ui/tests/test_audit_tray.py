"""Tray lifecycle regression with fake Qt and detached commands."""
import importlib
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import main as worker


def fake_module(name, members):
    mod = ModuleType(name)
    for key, value in members.items():
        setattr(mod, key, value)
    return mod


class TrayLifecycle(unittest.TestCase):
    def test_commands_arm_the_deadline_read_by_tick(self):
        qti = SimpleNamespace(Information=1, Warning=2)
        modules = {"PySide6.QtCore": fake_module("PySide6.QtCore", dict.fromkeys(
                       ("Qt", "QPoint", "QTimer"), object)),
                   "PySide6.QtGui": fake_module("PySide6.QtGui", dict.fromkeys(
                       ("QAction", "QColor", "QIcon", "QPainter", "QPixmap", "QCursor"), Mock())),
                   "PySide6.QtWidgets": fake_module("PySide6.QtWidgets", {
                       "QApplication": object, "QSystemTrayIcon": qti}),
                   "qfluentwidgets": fake_module("qfluentwidgets", {"RoundMenu": object})}
        with patch.dict(sys.modules, modules):
            tray = importlib.import_module("tray")
            self.addCleanup(sys.modules.pop, "tray", None)
            with patch.object(tray, "META", {"restart_cmd": ["fake"], "stop_cmd": ["fake"]}), \
                 patch.object(tray, "_detached") as detached, \
                 patch.object(tray, "tray_pixmap"), patch.object(worker, "tray", tray), \
                 patch.object(worker, "reload_settings"), patch.object(worker, "read_ack"), \
                 patch.object(worker, "retry_inflight"), patch.object(worker, "read_state"), \
                 patch.object(worker, "touch_lease"), patch.object(worker, "sync_pet"), \
                 patch.object(worker, "_sync_bubble"), patch.object(worker, "_sync_approval"):
                for action in (tray.act_restart, tray.act_stop):
                    with self.subTest(action=action.__name__):
                        pending = getattr(tray, "LIFECYCLE_PENDING")
                        pending["until"] = 0.0
                        app, icon = Mock(), Mock()
                        with patch.object(tray.time, "monotonic", return_value=100), \
                             patch.object(tray.time, "time", return_value=100):
                            action(icon)
                            worker.tick(app, icon, None)
                        app.quit.assert_not_called()
                        with patch.object(tray.time, "monotonic", return_value=108), \
                             patch.object(tray.time, "time", return_value=109):
                            worker.tick(app, icon, None)
                        app.quit.assert_called_once()
                detached.side_effect = OSError("not started")
                pending["until"] = 0.0
                tray.act_stop(Mock())
                self.assertEqual(pending["until"], 0.0)


if __name__ == "__main__":
    unittest.main()
