"""``desktop-utils`` group: on-demand full-desktop screen recording (Windows).

ffmpeg ``gdigrab`` captures the whole desktop into an MP4 under scratch. The
tool is strictly on-demand: there is no window/face tracking and no resident
watcher. Every recording carries a hard ``-t`` ceiling so an abandoned session
still ends on its own; a daemon reaper thread is only a bookkeeping backstop.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
import uuid

from ..common import config
from ..common import ffmpeg as ff
from ..common.util import err, ok, safe_output_path

TOOLSET = "desktop-utils"

DEFAULT_FPS = 10
MIN_FPS = 1
MAX_FPS = 30
DEFAULT_SECONDS = 60
MIN_SECONDS = 1
MAX_SECONDS = 300
STOP_TIMEOUT = 5        # terminate() 后的有界等待（秒）
MAX_TASKS = 8          # 任务表上限：防止僵尸条目无限堆积
_ALLOWED_EXT = ".mp4"

_lock = threading.RLock()
_TASKS: dict = {}      # id -> task dict
_LAST: dict = {}      # 最近一次结束的任务摘要（status 用）


def _clamp_int(value, default: int, low: int, high: int) -> int:
    """Strict int coercion: bool/float/non-numeric strings raise."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("not an integer")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        n = int(value.strip())
    else:
        raise ValueError("not an integer")
    return max(low, min(high, n))


def _build_cmd(ffmpeg: str, out: str, fps: int, seconds: int) -> list:
    return [ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1",
            "-i", "desktop",
            "-t", str(seconds),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", "-y", out]


def _remove_quietly(path: str) -> None:
    try:
        if path and os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass


def _spawn(cmd: list):
    """Never shell=True; stdout/stderr go to DEVNULL so nothing blocks."""
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)


def _mp4_has_moov(path: str) -> bool:
    """MP4 完整性粗校验：非空且文件里找得到 moov box。

    ffmpeg 被 kill/提前退出时往往只留下 ftyp+mdat（没有 moov），文件非空
    但不可播放——这种产物必须标 truncated，不能冒充成品。读失败按不完整处理。
    """
    try:
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return False
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1048576)
                if not chunk:
                    return False
                if b"moov" in chunk:
                    return True
    except OSError:
        return False


def _finish(task: dict, reason: str) -> dict:
    """Mark a task finished under the lock and drop it from the table."""
    with _lock:
        if task.get("running"):
            task["running"] = False
            task["ended"] = time.time()
            task["reason"] = reason
        _TASKS.pop(task.get("id"), None)
        _LAST.clear()
        _LAST.update({k: task.get(k) for k in
                      ("id", "pid", "path", "fps", "seconds", "started",
                       "ended", "reason", "truncated")})
    return dict(_LAST)


def _reap(proc, task_id: str) -> None:
    """Reaper thread body: block until ffmpeg exits (``-t`` is the hard stop),
    then drop the task from the table so the slot is free again."""
    with _lock:
        task = _TASKS.get(task_id)
    if task is None:
        return
    try:
        proc.wait()
    except Exception:
        pass
    code = proc.poll()
    if code is None:          # wait() returned but process still alive: keep it
        return
    if code != 0:
        # 提前退出（非 -t 到点）：非空但没有 moov 的 MP4 是半文件，标 truncated
        task["truncated"] = not _mp4_has_moov(task.get("path") or "")
    _finish(task, "finished" if code == 0 else "exit_%s" % code)


def _status_of(task: dict) -> dict:
    now = time.time()
    return {"id": task["id"], "pid": task["pid"], "running": bool(task.get("running")),
            "path": task["path"], "fps": task["fps"], "seconds": task["seconds"],
            "elapsed": round(now - task["started"], 1) if task.get("running")
            else round((task.get("ended") or now) - task["started"], 1)}


def _stop_locked(task: dict) -> dict:
    """stop 只在确认进程已退出后才报 completed；确认不了保留任务报 unknown。

    旧缺陷：force-kill 后无论 kill 异常还是第二次 wait 超时都删任务报
    running=false——进程可能还活着，文件还在写，属假 stopped。现在确认不了
    就保留任务（下次 stop 重试），绝不冒充已停止。
    """
    proc = task["proc"]
    exited = False
    try:
        if proc.poll() is not None:
            exited = True
        else:
            proc.terminate()
            try:
                proc.wait(timeout=STOP_TIMEOUT)
                exited = proc.poll() is not None
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=STOP_TIMEOUT)
                    exited = proc.poll() is not None
                except subprocess.TimeoutExpired:
                    exited = False
    except Exception:
        # terminate/kill/wait 任一异常：退出状态不可确认，按未退出处理
        exited = False
    if not exited:
        with _lock:
            task["stop_attempted"] = time.time()
        return {"id": task["id"], "pid": task["pid"], "path": task["path"],
                "running": True, "status": "unknown",
                "warning": "无法确认 ffmpeg 已退出（kill 后仍无退出回执）；任务保留，"
                           "请稍后重试 stop；当前文件可能仍在写入，不是成品",
                "elapsed": round(time.time() - task["started"], 1)}
    # 用户主动 stop 或 -t 到点：保留已录制内容；只有空文件（ffmpeg 没来得及写出
    # 任何帧）才视为半文件清掉，避免留下 0 字节的坏 MP4。
    try:
        if os.path.exists(task["path"]) and os.path.getsize(task["path"]) == 0:
            _remove_quietly(task["path"])
    except OSError:
        pass
    # 非空但不完整（无 moov）的 MP4 标 truncated，不冒充成品
    task["truncated"] = not _mp4_has_moov(task["path"])
    summary = _finish(task, "stopped")
    return {"id": summary.get("id"), "pid": summary.get("pid"),
            "path": summary.get("path"), "running": False, "status": "completed",
            "truncated": bool(summary.get("truncated")),
            "elapsed": round((summary.get("ended") or time.time())
                            - (summary.get("started") or time.time()), 1)}


def _screen_record(args: dict, **kwargs) -> str:
    action = args.get("action")
    if not isinstance(action, str):
        return err("action 必须是字符串")
    action = action.strip().lower()
    if action not in ("start", "stop", "status"):
        return err("action 只能是 start/stop/status")

    if action == "status":
        with _lock:
            task = next(iter(_TASKS.values()), None)
            cur = _status_of(task) if task else None
            last = dict(_LAST)
        return ok({"action": "status", "running": bool(cur and cur["running"]),
                   "pid": cur["pid"] if cur else None,
                   "path": cur["path"] if cur else None,
                   "elapsed": cur["elapsed"] if cur else None,
                   "id": cur["id"] if cur else None,
                   "last": last or None})

    if action == "stop":
        with _lock:
            task = next(iter(_TASKS.values()), None)
            if task is None:
                return ok({"action": "stop", "running": False, "pid": None,
                           "path": None, "elapsed": None})
            return ok({"action": "stop", **_stop_locked(task)})

    # ---- start ----
    try:
        fps = _clamp_int(args.get("fps"), DEFAULT_FPS, MIN_FPS, MAX_FPS)
        seconds = _clamp_int(args.get("seconds"), DEFAULT_SECONDS,
                             MIN_SECONDS, MAX_SECONDS)
    except ValueError:
        return err("fps/seconds 必须是整数")

    raw_path = args.get("path")
    if raw_path is not None and not isinstance(raw_path, str):
        return err("path 必须是字符串")
    if raw_path:
        if os.path.splitext(raw_path)[1].lower() != _ALLOWED_EXT:
            return err("path 必须以 .mp4 结尾")
        out, path_error = safe_output_path(raw_path, config.scratch_dir(), "录制路径")
        if path_error:
            return err(path_error)
    else:
        out = os.path.join(config.scratch_dir("records"),
                           "rec_%s.mp4" % time.strftime("%Y%m%d_%H%M%S"))
        out, path_error = safe_output_path(out, config.scratch_dir(), "录制路径")
        if path_error:
            return err(path_error)

    with _lock:
        if len(_TASKS) >= MAX_TASKS:
            return err("录制任务表已到上限（%d），请先 stop 或等待回收" % MAX_TASKS)
        running = next((t for t in _TASKS.values() if t.get("running")), None)
        if running is not None:
            return err("已有录制任务正在运行（pid %s），同时只允许一个录制任务"
                       % running.get("pid"))
        cmd = _build_cmd(ff.ffmpeg_bin(), out, fps, seconds)
        try:
            proc = _spawn(cmd)
        except Exception as e:
            _remove_quietly(out)
            return err("启动 ffmpeg 失败：%s: %s" % (type(e).__name__, str(e)[:200]))
        task = {"id": uuid.uuid4().hex[:12], "pid": proc.pid, "path": out,
                "fps": fps, "seconds": seconds, "started": time.time(),
                "running": True, "proc": proc}
        _TASKS[task["id"]] = task
        try:
            threading.Thread(target=_reap, args=(proc, task["id"]), daemon=True,
                             name="screen_record_reap").start()
        except Exception as e:
            _finish(task, "reaper_failed")
            _remove_quietly(out)
            try:
                proc.kill()
            except Exception:
                pass
            return err("后台回收线程启动失败，已终止录制（%s）" % type(e).__name__)
    with _lock:
        return ok({"action": "start", "id": task["id"], "pid": task["pid"],
                   "running": bool(task.get("running")), "path": out, "fps": fps,
                   "seconds": seconds, "elapsed": round(time.time() - task["started"], 1),
                   "hard_timeout": seconds})


_TOOLS = [
    ("screen_record", _screen_record, {
        "action": {"type": "string", "enum": ["start", "stop", "status"],
                   "description": "start=开始全桌面录制; stop=停止并落盘; status=查看当前/最近任务"},
        "fps": {"type": "integer", "description": "帧率（默认 10，范围 1-30）"},
        "seconds": {"type": "integer", "description": "最长录制秒数（默认 60，范围 1-300）；-t 硬超时"},
        "path": {"type": "string", "description": "输出 MP4 路径（默认 scratch/records；限 scratch 内，拒绝覆盖）"},
    }, ["action"],
     "按需录制 Windows 全桌面为 MP4（ffmpeg gdigrab），默认 10fps/最长 60 秒，"
     "-t 硬超时保证无人 stop 也会结束；同时只允许一个录制任务。仅显式调用时动作。"),
]


def register(ctx) -> None:
    for name, handler, props, required, desc in _TOOLS:
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=handler, description=desc, emoji="🖥️")
