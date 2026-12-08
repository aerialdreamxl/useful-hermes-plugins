"""``remotes`` group: bounded serial shell + gated SFTP (system sftp, no shell)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess

from ..common import config, sideenv
from ..common.approval import WriteNotApproved, require_write_approval
from ..common.text import untrusted
from ..common.util import err, ok, safe_input_path, safe_output_path

TOOLSET = "remotes"

# --------------------------------------------------------------------------- #
# remote_shell: bounded serial only (plain SSH belongs to the terminal tool)
# --------------------------------------------------------------------------- #

_SERIAL_ENV = "aerialdreams-serial"
_SERIAL_REQS = ["pyserial==3.5"]
_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common", "serial_worker.py")
_MAX_RESPONSE = 64 * 1024
_MAX_COMMAND = 1024
_PORT_RE = re.compile(r"[A-Za-z0-9_./:-]{1,64}")
_COMMAND_RE = re.compile(r"[ -~]{1,%d}" % _MAX_COMMAND)
_SERIAL_TERMINATOR = "\r"


def _int_in(value, lo: int, hi: int, default):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None if value not in (None, "") else default
    return n if lo <= n <= hi else None


def _serial_payload(action: str, args: dict):
    """Validate serial args; return (payload, error_message)."""
    timeout = _int_in(args.get("timeout"), 1, 30, 5)
    if timeout is None:
        return None, "timeout 必须是 1..30 的整数秒"
    if action == "ports":
        return {"op": "ports", "timeout": timeout}, ""
    baud = args.get("baud")
    if type(baud) is not int or not 300 <= baud <= 4000000:
        return None, "read/write 必须显式提供 baud（300..4000000 的整数）"
    port = str(args.get("port") or "").strip()
    if not port or not _PORT_RE.fullmatch(port) or port.startswith("-"):
        return None, "串口操作必须明确指定合法 port（如 COM3 或 /dev/ttyUSB0）"
    payload = {"op": action, "port": port, "baud": baud, "timeout": timeout,
               "max_bytes": _MAX_RESPONSE}
    if action == "write":
        command = args.get("command")
        if not isinstance(command, str) or not _COMMAND_RE.fullmatch(command) or not command.strip(" "):
            return None, "command 必须是非空的单行可打印 ASCII 文本（≤1024 字符）"
        payload["command"] = command.strip(" ")
        payload["terminator"] = _SERIAL_TERMINATOR
    return payload, ""


def _run_serial(payload: dict, timeout: int):
    interpreter = sideenv.environment_interpreter(
        _SERIAL_ENV, _SERIAL_REQS, allow_install=True)
    if not interpreter:
        return None, "串口 side-env 'aerialdreams-serial' 不可用（未安装 pyserial==3.5 且自动创建失败）"
    try:
        data = sideenv.run_worker(interpreter, os.path.abspath(_WORKER), payload,
                                  timeout=timeout + 30)
    except Exception as e:
        # worker 的 stderr/异常文本可能含设备路径或主机细节，只回类型名。
        return None, "串口 worker 失败（%s）" % type(e).__name__
    if not isinstance(data, dict) or not data.get("ok"):
        code = (data or {}).get("error") if isinstance(data, dict) else None
        return None, "串口操作失败（%s）" % (code if isinstance(code, str) and re.fullmatch(r"[A-Za-z]{1,40}", code) else "WorkerError")
    return data, ""


def _remote_shell(args: dict) -> str:
    action = args.get("action")
    if not isinstance(action, str) or action not in ("ports", "read", "write"):
        return err("action 不支持（仅 ports/read/write）")
    payload, error = _serial_payload(action, args)
    if error or payload is None:
        return err(error or "参数无效")
    if action == "write":
        try:
            require_write_approval("remote_shell.write",
                                   port=payload["port"], baud=payload["baud"],
                                   text=payload["command"], terminator=payload["terminator"],
                                   timeout=payload["timeout"], max_bytes=payload["max_bytes"])
        except WriteNotApproved as e:
            return err(str(e))
    data, error = _run_serial(payload, payload["timeout"])
    if error or data is None:
        return err(error or "串口操作失败")
    if action == "ports":
        return ok({"action": "ports", "count": len(data.get("ports") or []),
                   "ports": data.get("ports") or []})
    text = data.get("data") or ""
    limit = _MAX_RESPONSE
    if len(text.encode("utf-8", "replace")) > limit:
        text = text.encode("utf-8", "replace")[:limit].decode("utf-8", "replace")
    return ok({"action": action, "port": data.get("port"), "baud": data.get("baud"),
               "bytes": min(int(data.get("bytes") or 0), limit),
               "truncated": bool(data.get("truncated")) or len(text) >= limit,
               "response": untrusted(text, limit=limit)})


# --------------------------------------------------------------------------- #
# remote_files: system sftp in batch mode, stdin-fed, never shell=True
# --------------------------------------------------------------------------- #

_TARGET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}@[A-Za-z0-9][A-Za-z0-9.-]{0,253}")
_SFTP_TIMEOUT_DEFAULT = 30
_SFTP_TIMEOUT_MAX = 300
_CONNECT_TIMEOUT = 15
_SFTP_MAX_OUT = 64 * 1024
# Batch quoting alone does not suppress OpenSSH's later glob expansion.
_SFTP_PATH_RE = re.compile(r"[A-Za-z0-9._/ +@,()=-]+")
_WIN_RESERVED_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", re.I)


def _sftp_bin() -> str:
    name = os.environ.get("AERIALDREAMS_SFTP") or "sftp"
    path = name if os.path.isabs(name) else shutil.which(name)
    return os.path.realpath(path) if path and os.path.isfile(path) else ""


def _sftp_operand(path, label: str, *, local: bool = False) -> str:
    """Encode the supported literal subset for OpenSSH's batch parser."""
    if not isinstance(path, str):
        raise ValueError("%s 路径必须是字符串" % label)
    if local and not os.path.isabs(path):
        raise ValueError("%s 必须是本地绝对路径" % label)
    token = path
    if local and os.name == "nt":
        token = path.replace("\\", "/")
        if not re.match(r"[A-Za-z]:/", token):
            raise ValueError("%s 必须使用本地盘符绝对路径（不支持 UNC 或设备路径）" % label)
        path = token[3:]
        if any(part in (".", "..") or part.endswith((".", " "))
               or _WIN_RESERVED_NAME.fullmatch(part.split(".", 1)[0].rstrip(" "))
               for part in path.split("/")):
            raise ValueError("%s 不支持 Windows 保留名称或路径别名" % label)
    if not path.strip(" ") or path.lstrip(" ").startswith("-") or not _SFTP_PATH_RE.fullmatch(path):
        raise ValueError("%s 仅支持字母、数字、空格与 ._/+@,()=-，且不能以 - 开头" % label)
    return '"%s"' % token if " " in token else token


def _sftp_base(sftp: str, port: int) -> list:
    return [sftp,
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=%d" % _CONNECT_TIMEOUT,
            "-o", "ServerAliveInterval=15",
            "-P", str(port),
            "-b", "-"]


def _remote_files(args: dict) -> str:
    action = args.get("action")
    if not isinstance(action, str) or action not in ("list", "get", "put", "mkdir", "rm"):
        return err("action 不支持（仅 list/get/put/mkdir/rm）")
    target = args.get("target")
    if not isinstance(target, str) or not _TARGET_RE.fullmatch(target):
        return err("target 必须是严格的 user@host 形式（无选项、无空白）")
    port_in = args.get("port")
    if isinstance(port_in, bool) or port_in not in (None, "") and not isinstance(port_in, int):
        return err("port 必须是 1..65535 的整数")
    port = 22 if port_in in (None, "") else port_in
    if not 1 <= port <= 65535:
        return err("port 必须是 1..65535 的整数")
    timeout_in = args.get("timeout")
    if isinstance(timeout_in, bool) or timeout_in not in (None, "") and not isinstance(timeout_in, int):
        return err("timeout 必须是整数秒")
    timeout = _SFTP_TIMEOUT_DEFAULT if timeout_in in (None, "") else timeout_in
    if not 1 <= timeout <= _SFTP_TIMEOUT_MAX:
        return err("timeout 必须在 1..%d 秒内" % _SFTP_TIMEOUT_MAX)

    try:
        remote_in = args.get("remote")
        remote = _sftp_operand("." if action == "list" and remote_in is None else remote_in, "remote")
    except ValueError as e:
        return err(str(e))

    writes = ("put", "mkdir", "rm")
    local = ""
    local_arg = ""
    if action in ("get", "put"):
        local_in = args.get("local")
        label = action + " local"
        try:
            _sftp_operand(local_in, label, local=True)
            if action == "get":
                local, path_error = safe_output_path(local_in, config.scratch_dir(), label)
            else:
                local, path_error = safe_input_path(local_in,
                                                    [config.scratch_dir(), config.plugin_data_dir()], label)
            if path_error:
                return err(path_error)
            local_arg = _sftp_operand(local, label, local=True)
        except ValueError as e:
            return err(str(e))
        except OSError as e:
            return err("SFTP 本地路径无效（%s）" % type(e).__name__)

    if action == "list":
        batch = "ls -l %s\n" % remote
    elif action == "get":
        batch = "get %s %s\n" % (remote, local_arg)
    elif action == "put":
        batch = "put %s %s\n" % (local_arg, remote)
    elif action == "mkdir":
        batch = "mkdir %s\n" % remote
    else:  # rm — never recursive: no -r/-R flag is ever emitted
        batch = "rm %s\n" % remote

    sftp = _sftp_bin()
    if not sftp:
        return err("未找到 sftp（PATH，或用 AERIALDREAMS_SFTP 指向可执行文件）")
    argv = _sftp_base(sftp, port) + [target]
    batch_bytes = batch.encode("ascii")
    if action in writes:
        try:
            require_write_approval("remote_files." + action, argv=list(argv), batch=batch)
        except WriteNotApproved as e:
            return err(str(e))

    try:
        if action == "get":
            os.makedirs(os.path.dirname(local), exist_ok=True)
        r = subprocess.run(argv, input=batch_bytes, capture_output=True,
                           timeout=timeout + _CONNECT_TIMEOUT,
                           shell=False)
    except subprocess.TimeoutExpired:
        return err("sftp %s 超时（%ss）" % (action, timeout))
    except Exception as e:
        return err("sftp %s: %s: %s" % (action, type(e).__name__, str(e)[:300]))
    out = (r.stdout or b"").decode("utf-8", "replace")
    errb = (r.stderr or b"").decode("utf-8", "replace")
    if r.returncode != 0:
        return err("sftp %s 失败：%s" % (action, (errb.strip() or out.strip())[-300:]))
    data = {"action": action, "target": target, "port": port, "exit_code": r.returncode}
    if action == "list":
        data["entries"] = untrusted(out, limit=_SFTP_MAX_OUT)
    elif action == "get":
        data["local"] = local
        data["bytes"] = os.path.getsize(local) if os.path.exists(local) else 0
    elif action == "put":
        data["local"] = local
    else:
        data["output"] = untrusted((out + errb).strip(), limit=2000)
    return ok(data)

_TOOLS = [
    ("remote_shell", _remote_shell, {
        "action": {"type": "string", "enum": ["ports", "read", "write"],
                   "description": "ports: 枚举串口；read: 只读；write: 发送一条 AT/ASCII 命令并读有界响应"},
        "port": {"type": "string", "description": "串口名，如 COM3 / /dev/ttyUSB0；read/write 必填"},
        "baud": {"type": "integer", "description": "波特率，read/write 必须显式给出，如 9600/115200"},
        "command": {"type": "string", "description": "write: 单条可打印 ASCII 文本（去掉首尾空格后自动补 CR）"},
        "timeout": {"type": "integer", "description": "读写超时秒数 1..30，默认 5"},
    }, ["action"],
     "串口工具（非 SSH）：ports 枚举串口；read 只读；write 发送一条 AT/ASCII 命令并读取有界响应，"
     "需显式 port+baud 并由宿主逐次人工审批。普通 SSH 命令请用 terminal 工具。"),
    ("remote_files", _remote_files, {
        "action": {"type": "string", "enum": ["list", "get", "put", "mkdir", "rm"],
                   "description": "list/get 为只读；put/mkdir/rm 为远程写，逐次人审"},
        "target": {"type": "string", "description": "严格 user@host"},
        "port": {"type": "integer", "description": "SSH 端口 1..65535，默认 22"},
        "remote": {"type": "string", "description": "远端字面路径，支持空格，不支持通配符；仅 list 可省略（默认 .）"},
        "local": {"type": "string", "description": "get: scratch 内绝对路径（越界/已存在拒绝）；put: scratch/plugin-data 内本地文件绝对路径"},
        "timeout": {"type": "integer", "description": "超时秒数，默认 30"},
    }, ["action"],
     "SFTP 文件工具：list/get/put/mkdir/rm，目标严格 user@host；put/mkdir/rm 需宿主逐次人工审批，rm 不递归。"),
]


def register(ctx) -> None:
    for name, handler, props, required, desc in _TOOLS:
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=handler, description=desc, emoji="🔌")
