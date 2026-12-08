# -*- coding: utf-8 -*-
"""screen_record（desktop-utils）离线回归：fake Popen/Thread/ffmpeg，不开始真实录屏。

覆盖：路径越界、覆盖拒绝、fps/seconds 钳制、重复 start 拒绝、stop 幂等、
超时回收、命令 argv 无 shell 注入面、非法 action 拒绝、任务表上限。
"""

import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if os.path.dirname(_ROOT) not in sys.path:
    sys.path.insert(0, os.path.dirname(_ROOT))

rec = importlib.import_module("aerialdreams-toolsets.groups.desktop_record")


class FakeProc:
    """ffmpeg 替身：记录 argv，terminate/kill 可控，可选模拟自行退出。"""

    def __init__(self, cmd, **kw):
        self.cmd = list(cmd)
        self.kwargs = kw
        self.pid = 4242
        self.returncode = None
        self.terminated = 0
        self.killed = 0
        self.waits = []

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.returncode = 1

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.returncode


class ImmediateThread:
    """threading.Thread 替身：start() 立刻在当前线程执行 target。"""

    def __init__(self, target=None, args=(), daemon=False, name=None):
        self.target = target
        self.args = tuple(args)
        self.daemon = daemon
        self.name = name
        self.started = False

    def start(self):
        self.started = True
        self.target(*self.args)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="srr_")
        self.home = os.path.join(self.tmp, "home")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.home)
        os.makedirs(self.outside)
        cfg = rec.config
        cfg.set_home(self.home)
        self.scratch = cfg.scratch_dir()
        self.patches = [
            patch.object(rec.config, "set_home", lambda *_a, **_k: None),
            patch.object(rec, "_lock", threading.RLock(), create=True),
            patch.object(rec, "_TASKS", {}, create=True),
            patch.object(rec, "_LAST", {}, create=True),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])
        self.proc = FakeProc([])
        self.popen_calls = []
        self.threads = []

        def popen(cmd, **kw):
            self.proc = FakeProc(cmd, **kw)
            self.popen_calls.append(self.proc)
            return self.proc

        def thread(*, target=None, args=(), daemon=False, name=None):
            t = ImmediateThread(target=target, args=args, daemon=daemon, name=name)
            self.threads.append(t)
            return t

        p1 = patch.object(rec.subprocess, "Popen", side_effect=popen)
        p2 = patch.object(rec.threading, "Thread", side_effect=thread)
        p3 = patch.object(rec.ff, "ffmpeg_bin", return_value="ffmpeg")
        self.mock_popen = p1.start()
        self.mock_thread = p2.start()
        p3.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        self.addCleanup(p3.stop)

    def call(self, **args):
        return json.loads(rec._screen_record(args))

    def start_ok(self, **args):
        r = self.call(action="start", **args)
        self.assertTrue(r["ok"], r)
        return r

    def tmp_path(self, name="clip.mp4"):
        return os.path.join(self.scratch, name)


class ActionGate(Base):
    def test_missing_or_invalid_action_rejected_without_popen(self):
        for action in (None, "", "strt", "pause", "resume", 3, ["start"], {"a": 1}):
            with self.subTest(action=action):
                self.assertFalse(self.call(action=action)["ok"])
        self.assertEqual(self.popen_calls, [])

    def test_action_is_case_insensitive_and_trimmed(self):
        self.assertTrue(self.call(action=" START ")["ok"])
        self.assertTrue(self.call(action="Status")["running"])


class Start(Base):
    def test_start_builds_gdigrab_argv_without_shell(self):
        r = self.start_ok(fps=5, seconds=7)
        cmd = self.popen_calls[0].cmd
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertEqual(cmd[1], "-hide_banner")
        self.assertIn("gdigrab", cmd)
        self.assertIn("desktop", cmd)
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "5")
        self.assertEqual(cmd[cmd.index("-t") + 1], "7")
        self.assertEqual(cmd[-1], r["path"])
        self.assertIs(self.popen_calls[0].kwargs.get("shell"), None)
        self.assertEqual(self.popen_calls[0].pid, r["pid"])
        self.assertTrue(r["running"])
        self.assertEqual(r["fps"], 5)
        self.assertEqual(r["seconds"], 7)

    def test_start_default_is_10fps_60s_in_scratch(self):
        r = self.start_ok()
        cmd = self.popen_calls[0].cmd
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "10")
        self.assertEqual(cmd[cmd.index("-t") + 1], "60")
        self.assertEqual(os.path.commonpath([r["path"], os.path.realpath(self.scratch)]),
                         os.path.realpath(self.scratch))
        self.assertTrue(r["path"].endswith(".mp4"))
        self.assertEqual(r["fps"], 10)
        self.assertEqual(r["seconds"], 60)

    def test_fps_and_seconds_clamped_to_ceiling_floor(self):
        r = self.start_ok(fps=999, seconds=9999)
        self.assertEqual(r["fps"], 30)
        self.assertEqual(r["seconds"], 300)
        self.assertTrue(self.call(action="stop")["ok"])  # 单任务：先 stop 再 start
        r = self.start_ok(fps=0, seconds=-5)
        self.assertEqual(r["fps"], 1)
        self.assertEqual(r["seconds"], 1)

    def test_start_rejects_path_outside_scratch(self):
        for bad in (os.path.join(self.outside, "x.mp4"), self.home, self.scratch,
                    os.path.join(self.scratch, "..", "..", "escape.mp4")):
            with self.subTest(bad=bad):
                self.assertFalse(self.call(action="start", path=bad)["ok"])
        self.assertEqual(self.popen_calls, [])

    def test_start_refuses_to_overwrite_existing_file(self):
        target = self.tmp_path()
        with open(target, "wb") as f:
            f.write(b"keep")
        r = self.call(action="start", path=target)
        self.assertFalse(r["ok"])
        self.assertIn("覆盖", r["error"])
        self.assertEqual(self.popen_calls, [])
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"keep")

    def test_start_forces_mp4_extension(self):
        target = self.tmp_path("clip.txt")
        r = self.call(action="start", path=target)
        self.assertFalse(r["ok"])
        self.assertEqual(self.popen_calls, [])

    def test_second_start_while_running_is_refused(self):
        self.start_ok()
        r = self.call(action="start")
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.popen_calls), 1)
        self.assertEqual(self.proc.terminated, 0)


class StopStatus(Base):
    def test_status_reports_pid_running_path_elapsed(self):
        r = self.start_ok(seconds=30)
        s = self.call(action="status")
        self.assertTrue(s["ok"])
        self.assertEqual(s["pid"], 4242)
        self.assertTrue(s["running"])
        self.assertEqual(s["path"], r["path"])
        self.assertGreaterEqual(s["elapsed"], 0)
        self.assertLess(s["elapsed"], 30)
        self.assertEqual(s["id"], r["id"])

    def test_status_when_idle(self):
        s = self.call(action="status")
        self.assertTrue(s["ok"])
        self.assertFalse(s["running"])
        self.assertIsNone(s["pid"])

    def test_stop_terminates_then_waits_then_cleans_table(self):
        r = self.start_ok()
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertFalse(s["running"])
        self.assertEqual(self.proc.terminated, 1)
        self.assertEqual(self.proc.killed, 0)
        # reaper 线程的 wait() 不带 timeout（None）；stop 自身必须是有界等待
        bounded = [w for w in self.proc.waits if w is not None]
        self.assertEqual(bounded, [rec.STOP_TIMEOUT])
        self.assertEqual(rec._TASKS, {})
        self.assertEqual(s["path"], r["path"])
        self.assertIn("elapsed", s)
        self.assertGreaterEqual(s["elapsed"], 0)

    def test_stop_is_idempotent(self):
        self.start_ok()
        self.assertTrue(self.call(action="stop")["ok"])
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertFalse(s["running"])
        self.assertEqual(self.proc.terminated, 1)
        s2 = self.call(action="stop")
        self.assertTrue(s2["ok"])
        self.assertFalse(s2["running"])

    def test_stop_removes_zero_byte_half_file(self):
        """ffmpeg 一帧都没写出就被 stop：0 字节坏 MP4 视为半文件清掉。"""
        r = self.start_ok()
        open(r["path"], "wb").close()  # 0 字节
        self.assertTrue(self.call(action="stop")["ok"])
        self.assertFalse(os.path.exists(r["path"]))

    def test_stop_keeps_the_recorded_file(self):
        """stop 是用户主动结束：必须保留已录制内容，绝不能删文件。"""
        r = self.start_ok()
        with open(r["path"], "wb") as f:
            f.write(b"video-data")
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertTrue(os.path.exists(r["path"]), "stop 删除了录制文件")
        with open(r["path"], "rb") as f:
            self.assertEqual(f.read(), b"video-data")

    def test_stop_kills_after_bounded_wait(self):
        self.start_ok()
        real = self.proc
        real.terminate = lambda: None  # 模拟卡死的 ffmpeg

        def stuck(timeout=None):
            real.waits.append(timeout)
            raise rec.subprocess.TimeoutExpired("ffmpeg", timeout)

        real.wait = stuck
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        bounded = [w for w in real.waits if w is not None]
        self.assertEqual(bounded, [rec.STOP_TIMEOUT, rec.STOP_TIMEOUT])  # terminate 后 kill 再 wait
        self.assertEqual(real.killed, 1)
        # F2 修复后的契约：kill 后仍无退出回执＝确认不了退出，任务必须保留
        # （旧契约是照删任务报 stopped，属假状态；见 StopHonesty 套件）
        self.assertEqual(len(rec._TASKS), 1)
        self.assertEqual(s.get("status"), "unknown")
        self.assertTrue(s.get("running"))


class Recycle(Base):
    def test_reaper_thread_started_daemonic(self):
        self.start_ok(seconds=3)
        self.assertEqual(len(self.threads), 1)
        self.assertTrue(self.threads[0].daemon)
        self.assertTrue(self.threads[0].started)

    def test_process_exit_by_timeout_is_reaped(self):
        r = self.start_ok(seconds=1)
        self.proc.returncode = 0
        rec._reap(self.proc, list(rec._TASKS)[0])  # 后台线程的真实入口
        self.assertEqual(rec._TASKS, {})
        s = self.call(action="status")
        self.assertFalse(s["running"])
        self.assertEqual(s["last"]["reason"], "finished")
        self.assertEqual(s["path"], None)
        self.assertEqual(s["last"]["path"], r["path"])

    def test_spawn_failure_cleans_task_and_half_file(self):
        target = self.tmp_path()
        self.mock_popen.side_effect = OSError("no ffmpeg")

        def leak(*_a, **_k):
            with open(target, "wb") as f:
                f.write(b"half")
            raise OSError("no ffmpeg")

        self.mock_popen.side_effect = leak
        r = self.call(action="start", path=target)
        self.assertFalse(r["ok"])
        self.assertFalse(os.path.exists(target))
        self.assertEqual(rec._TASKS, {})
        self.assertEqual(self.call(action="stop")["running"], False)

    def test_task_table_cap_refuses_new_start(self):
        # 僵尸任务堆满（模拟后台线程尚未清理）
        for i in range(rec.MAX_TASKS):
            rec._TASKS["zombie%d" % i] = {"pid": 1000 + i, "running": True}
        r = self.call(action="start")
        self.assertFalse(r["ok"])
        self.assertIn("上限", r["error"])
        self.assertEqual(self.popen_calls, [])


class Registration(Base):
    def test_register_exposes_screen_record_under_desktop_utils(self):
        tools = {}

        class Ctx:
            def register_tool(self, **kw):
                tools[kw["name"]] = kw

        rec.register(Ctx())
        self.assertEqual(list(tools), ["screen_record"])
        t = tools["screen_record"]
        self.assertEqual(t["toolset"], "desktop-utils")
        s = t["schema"]
        self.assertEqual(s["name"], "screen_record")
        self.assertTrue(s["description"])
        for key in ("type", "properties", "required"):
            self.assertIn(key, s["parameters"])
        self.assertEqual(s["parameters"]["type"], "object")
        self.assertEqual(s["parameters"]["required"], ["action"])
        self.assertEqual(s["parameters"]["properties"]["action"]["enum"],
                         ["start", "stop", "status"])
        self.assertIs(t["handler"], rec._screen_record)


class Injection(Base):
    def test_path_and_numbers_never_reach_a_shell(self):
        r = self.call(action="start", path=self.tmp_path("a; calc & b.mp4"), fps="5; calc")
        self.assertFalse(r["ok"])  # fps 非法 -> 拒绝
        r = self.start_ok(path=self.tmp_path("a; calc & b.mp4"), fps="5")
        cmd = self.popen_calls[0].cmd
        # safe_output_path 返回 realpath（可能把 8.3 短路径展开）；按 realpath 比
        self.assertEqual(cmd[-1], os.path.realpath(self.tmp_path("a; calc & b.mp4")))
        self.assertEqual(r["path"], cmd[-1])
        # ';' 与 '&' 只留在路径这一个 argv 元素里，没有被拆成命令
        self.assertEqual(sum("calc" in c for c in cmd), 1)
        self.assertEqual(cmd.count("-framerate"), 1)
        self.assertEqual(cmd[cmd.index("-framerate") + 1], "5")
        # 禁止 shell=True / shell 字串：必须以 list 传 argv，且 kwargs 不含 shell
        self.assertIsInstance(self.popen_calls[0].cmd, list)
        self.assertNotIn("shell", self.popen_calls[0].kwargs)
        self.assertTrue(all(isinstance(c, str) for c in cmd))
        self.assertIn("stdin", self.popen_calls[0].kwargs)


class StopHonesty(Base):
    """审计 F2：确认不了进程退出就不得报 stopped；非空但不完整的 MP4 标 truncated。"""

    def _stuck_proc(self):
        real = self.proc
        real.terminate = lambda: None

        def stuck(timeout=None):
            real.waits.append(timeout)
            raise rec.subprocess.TimeoutExpired("ffmpeg", timeout)

        real.wait = stuck
        real.kill = lambda: setattr(real, "killed", real.killed + 1)  # kill 后仍不退出
        return real

    def test_unconfirmable_kill_keeps_task_and_reports_unknown(self):
        self.start_ok()
        self._stuck_proc()
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertNotEqual(s.get("status"), "completed")
        self.assertTrue(s.get("status") == "unknown" or s.get("running") is True, s)
        self.assertTrue(s.get("warning"), "确认不了退出必须带警告")
        self.assertEqual(len(rec._TASKS), 1, "确认不了退出不得删任务")

    def test_stop_retry_after_unconfirmable_then_success(self):
        r = self.start_ok()
        # 先落一个非空无 moov 的半文件（stop 前就在盘上，避免与回收线程竞态）
        with open(r["path"], "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"x" * 64)
        real = self._stuck_proc()
        s1 = self.call(action="stop")
        self.assertNotEqual(s1.get("status"), "completed")
        # 第二次 stop：wait 这次返回退出码，但 poll 在 wait 之后才反映出退出
        # （模拟真实 Popen：退出回执只在 wait 里回收），确保走的是 stop 确认路径
        def wait_then_exit(timeout=None):
            real.waits.append(timeout)
            real.returncode = -9
            return -9
        real.wait = wait_then_exit
        s2 = self.call(action="stop")
        self.assertTrue(s2["ok"])
        self.assertEqual(s2.get("status"), "completed")
        self.assertFalse(s2["running"])
        self.assertEqual(rec._TASKS, {})
        self.assertTrue(os.path.exists(r["path"]))
        self.assertTrue(s2.get("truncated"), "非空但无 moov 的 MP4 必须标 truncated")

    def test_kill_exception_keeps_task(self):
        self.start_ok()
        real = self.proc
        real.terminate = lambda: None

        def stuck(timeout=None):
            real.waits.append(timeout)
            raise rec.subprocess.TimeoutExpired("ffmpeg", timeout)

        real.wait = stuck

        def boom():
            raise OSError("kill failed")

        real.kill = boom
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertNotEqual(s.get("status"), "completed")
        self.assertEqual(len(rec._TASKS), 1, "kill 异常不得删任务")

    def test_confirmed_stop_marks_truncated_when_no_moov(self):
        r = self.start_ok()
        with open(r["path"], "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"x" * 64)  # 有 ftyp 无 moov
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertEqual(s.get("status"), "completed")
        self.assertTrue(s.get("truncated"))
        self.assertTrue(os.path.exists(r["path"]))

    def test_confirmed_stop_with_moov_is_not_truncated(self):
        r = self.start_ok()
        with open(r["path"], "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00\x00\x00\x10moov" + b"x" * 64)
        s = self.call(action="stop")
        self.assertTrue(s["ok"])
        self.assertEqual(s.get("status"), "completed")
        self.assertFalse(s.get("truncated"))

    def test_reaper_marks_truncated_on_nonzero_exit(self):
        r = self.start_ok(seconds=1)
        with open(r["path"], "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"y" * 32)
        self.proc.returncode = 1
        rec._reap(self.proc, list(rec._TASKS)[0])
        self.assertEqual(rec._TASKS, {})
        self.assertTrue(rec._LAST.get("truncated"), "提前退出且无 moov 必须标 truncated")


if __name__ == "__main__":
    unittest.main()
