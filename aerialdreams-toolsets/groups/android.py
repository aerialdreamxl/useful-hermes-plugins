"""``android-utils`` group: adb + fastboot wrappers (system tools, no deps)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

from ..common import config
from ..common.approval import WriteNotApproved, require_write_approval
from ..common.util import err, ok, safe_output_path

TOOLSET = "android-utils"


def _adb_bin() -> str:
    return os.environ.get("AERIALDREAMS_ADB") or shutil.which("adb") or "adb"


def _fb_bin() -> str:
    return os.environ.get("AERIALDREAMS_FASTBOOT") or shutil.which("fastboot") or "fastboot"


def _run(cmd: list, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def _tail(r: subprocess.CompletedProcess, n: int = 2000) -> str:
    out = (r.stdout or b"").decode("utf-8", "replace")
    errb = (r.stderr or b"").decode("utf-8", "replace")
    text = (out + ("\n" + errb if errb.strip() else "")).strip()
    return text[-n:]


def _run_write(tool: str, action: str, serial: str, argv: list, timeout: int):
    """设备写统一闸门：固定目标设备 + 参数注入预检 + 宿主逐次人工审批。"""
    if not serial or not re.fullmatch(r"[A-Za-z0-9_.:-]+", serial):
        raise WriteNotApproved("设备写操作必须明确指定合法 serial（不能留空或当选项注入）。")
    operands = argv[5:] if action == "install" else argv[4:]
    for arg in operands:
        if not isinstance(arg, str):
            raise WriteNotApproved("设备写操作参数必须是字符串。")
        if "\r" in arg or "\n" in arg or arg.startswith("-"):
            raise WriteNotApproved("设备写操作目标/参数无效（不能带选项注入）。")
    argv[0] = os.path.realpath(shutil.which(argv[0]) or argv[0])
    require_write_approval(tool + "." + action, argv=argv)
    return _run(argv, timeout=timeout)


def _adb(args: dict) -> str:
    action = (args.get("action") or "devices").strip().lower()
    adb = _adb_bin()
    if not os.path.exists(adb) and not shutil.which(adb):
        return err("未找到 adb（PATH，或用 AERIALDREAMS_ADB 指向可执行文件）")
    serial = (args.get("serial") or "").strip()
    base = [adb] + (["-s", serial] if serial else [])
    timeout = min(max(int(args.get("timeout") or 120), 5), 600)
    try:
        if action == "devices":
            r = _run([adb, "devices", "-l"], timeout=30)
            rows = []
            for line in (r.stdout or b"").decode("utf-8", "replace").splitlines()[1:]:
                line = line.strip()
                if line:
                    parts = line.split()
                    rows.append({"serial": parts[0],
                                 "state": parts[1] if len(parts) > 1 else "",
                                 "detail": " ".join(parts[2:])})
            return ok({"action": "devices", "count": len(rows), "devices": rows})
        if action == "shell":
            cmd = args.get("command") or args.get("args") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            if not cmd:
                return err("shell 需要 'command'")
            r = _run_write("adb", action, serial, base + ["shell", cmd], timeout)
        elif action == "push":
            local, remote = args.get("local"), args.get("remote")
            if not local or not remote:
                return err("push 需要 'local' 与 'remote'")
            r = _run_write("adb", action, serial, base + ["push", os.path.realpath(local), remote], timeout)
        elif action == "pull":
            remote, local = args.get("remote"), args.get("local")
            if not remote or not local:
                return err("pull 需要 'remote' 与 'local'")
            local, path_error = safe_output_path(local, config.scratch_dir(), "pull local")
            if path_error:
                return err(path_error)
            os.makedirs(os.path.dirname(local), exist_ok=True)
            r = _run(base + ["pull", remote, local], timeout=timeout)
        elif action == "logcat":
            n = int(args.get("lines") or 200)
            r = _run(base + ["logcat", "-d", "-t", str(n)], timeout=timeout)
        elif action == "screenshot":
            # 毫秒时间戳：同一秒连拍不再互相覆盖
            out = args.get("path") or os.path.join(
                config.scratch_dir("android"), "adb_shot_%d.png" % int(time.time() * 1000))
            out, path_error = safe_output_path(out, config.scratch_dir(), "screenshot path")
            if path_error:
                return err(path_error)
            os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
            r = _run(base + ["exec-out", "screencap", "-p"], timeout=timeout)
            blob = r.stdout or b""
            if r.returncode != 0 or not blob.startswith(b"\x89PNG"):
                return err("screencap 失败：%s" % _tail(r, 400))
            try:
                with open(out, "xb") as f:
                    f.write(blob)
            except FileExistsError:
                return err("screenshot path 已存在，拒绝覆盖")
            return ok({"action": "screenshot", "path": out,
                       "kb": round(len(blob) / 1024, 1)})
        elif action == "install":
            apk = args.get("apk") or args.get("local")
            if not apk:
                return err("install 需要 'apk'")
            r = _run_write("adb", action, serial, base + ["install", "-r", os.path.realpath(apk)], max(timeout, 300))
        elif action == "uninstall":
            pkg = args.get("package")
            if not pkg:
                return err("uninstall 需要 'package'")
            r = _run_write("adb", action, serial, base + ["uninstall", pkg], timeout)
        elif action == "props":
            r = _run(base + ["shell", "getprop"], timeout=timeout)
        elif action in ("am", "pm"):
            cmd = args.get("command") or args.get("args") or ""
            if isinstance(cmd, list):
                cmd = " ".join(str(x) for x in cmd)
            if not cmd:
                return err("%s 需要 'command'" % action)
            r = _run_write("adb", action, serial, base + ["shell", action, cmd], timeout)
        else:
            return err("action 不支持：" + action)
        return ok({"action": action, "exit_code": r.returncode,
                   "output": _tail(r)})
    except subprocess.TimeoutExpired:
        return err("%s 超时（%ss）" % (action, timeout))
    except Exception as e:
        return err("adb %s: %s: %s" % (action, type(e).__name__, str(e)[:300]))


def _fastboot(args: dict) -> str:
    action = (args.get("action") or "devices").strip().lower()
    fb = _fb_bin()
    if not os.path.exists(fb) and not shutil.which(fb):
        return err("未找到 fastboot（PATH，或用 AERIALDREAMS_FASTBOOT 指向可执行文件）")
    serial = (args.get("serial") or "").strip()
    base = [fb] + (["-s", serial] if serial else [])
    timeout = min(max(int(args.get("timeout") or 120), 5), 900)
    try:
        if action == "devices":
            r = _run([fb, "devices"], timeout=30)
            rows = []
            for line in (r.stdout or b"").decode("utf-8", "replace").splitlines():
                line = line.strip()
                if line:
                    parts = line.split()
                    rows.append({"serial": parts[0],
                                 "state": parts[1] if len(parts) > 1 else ""})
            return ok({"action": "devices", "count": len(rows), "devices": rows})
        if action == "flash":
            partition = (args.get("partition") or "").strip()
            image = (args.get("image") or "").strip()
            if not partition or not image:
                return err("flash 需要 'partition' 与 'image'")
            if not os.path.exists(image):
                return err("镜像不存在：%s" % image)
            r = _run_write("fastboot", action, serial, base + ["flash", partition, os.path.realpath(image)], max(timeout, 600))
        elif action == "reboot":
            target = (args.get("target") or "").strip()
            r = _run_write("fastboot", action, serial, base + (["reboot", target] if target else ["reboot"]), 60)
        elif action == "oem":
            cmd = args.get("command") or ""
            if not cmd:
                return err("oem 需要 'command'（如 unlock / device-info）")
            r = _run_write("fastboot", action, serial, base + ["oem", cmd], timeout)
        else:
            return err("action 不支持：" + action)
        return ok({"action": action, "exit_code": r.returncode, "output": _tail(r)})
    except subprocess.TimeoutExpired:
        return err("fastboot %s 超时（%ss）" % (action, timeout))
    except Exception as e:
        return err("fastboot %s: %s: %s" % (action, type(e).__name__, str(e)[:300]))


_TOOLS = [
    ("androidadb", _adb, {
        "action": {"type": "string",
                   "enum": ["devices", "shell", "push", "pull", "logcat",
                            "screenshot", "install", "uninstall", "props", "am", "pm"],
                   "description": "设备/命令/文件/日志/截图/安装"},
        "serial": {"type": "string", "description": "设备序列号；写操作必填"},
        "command": {"type": "string", "description": "shell/am/pm 的命令"},
        "local": {"type": "string", "description": "push: 本地文件；pull: scratch 目录内本地路径（越界/已存在拒绝）"},
        "remote": {"type": "string", "description": "push/pull 设备路径"},
        "apk": {"type": "string", "description": "install: apk 路径"},
        "package": {"type": "string", "description": "uninstall: 包名"},
        "lines": {"type": "integer", "description": "logcat: 行数，默认 200"},
        "path": {"type": "string", "description": "screenshot: 输出 PNG 路径（限 scratch 目录内，拒绝覆盖）"},

        "timeout": {"type": "integer", "description": "超时秒数（默认 120）"},
    }, ["action"],
     "Android 调试桥：devices/shell/push/pull/logcat/screenshot/install/uninstall/props/am/pm。shell/push/install/uninstall/am/pm 需指定 serial 并由宿主逐次人工审批。"),
    ("androidfb", _fastboot, {
        "action": {"type": "string", "enum": ["devices", "flash", "reboot", "oem"],
                   "description": "fastboot 操作"},
        "serial": {"type": "string", "description": "设备序列号；写操作必填"},
        "partition": {"type": "string", "description": "flash: 分区名，如 boot/system/recovery"},
        "image": {"type": "string", "description": "flash: 镜像绝对路径"},
        "target": {"type": "string", "description": "reboot: bootloader/recovery 等"},
        "command": {"type": "string", "description": "oem: 子命令"},

        "timeout": {"type": "integer", "description": "超时秒数（默认 120）"},
    }, ["action"],
     "FastBoot：devices/flash/reboot/oem。写操作需指定 serial 并由宿主逐次人工审批。flash 另需 partition+image。"),
]


def register(ctx) -> None:
    for name, handler, props, required, desc in _TOOLS:
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=handler, description=desc, emoji="📱")