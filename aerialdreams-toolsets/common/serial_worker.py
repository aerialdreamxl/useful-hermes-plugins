"""Serial worker: runs inside the PM side-env ``aerialdreams-serial`` (pyserial).

Invoked by ``common.sideenv.run_worker`` as ``python -I -X utf8=1 serial_worker.py``
with a JSON payload on stdin. The parent plugin process never imports pyserial;
this worker is the only place the dependency lives. Every call opens the port,
does one bounded operation and closes it again — no persistent handle.

Payload:
    {"op": "ports"}                       -> {"ok": true, "ports": [{port, desc}]}
    {"op": "read",  "port", "baud", "timeout", "max_bytes"}
                                            -> {"ok": true, "port", "baud", "bytes", "data",
                                                "truncated", "read_seconds"}
    {"op": "write", ...same..., "command", "terminator": "\r"} -> same shape

Errors come back as ``{"ok": false, "error": "<class name>"}`` only; the
exception text is dropped because it can embed device paths or host details.
"""
from __future__ import annotations

import json
import sys
import time

MAX_BYTES = 64 * 1024
MAX_TIMEOUT = 30
MAX_COMMAND = 1024
TERMINATOR = "\r"


def _fail(code: str) -> dict:
    return {"ok": False, "error": code}


def _int(value, lo: int, hi: int, default):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if n < lo or n > hi:
        return None
    return n


def _list_ports(serial):
    from serial.tools import list_ports
    rows = []
    for p in list_ports.comports():
        rows.append({"port": p.device, "desc": (p.description or "")[:120]})
    return {"ok": True, "ports": rows}


def _transact(serial, payload: dict) -> dict:
    port = str(payload.get("port") or "")
    if not port or any(c in port for c in "\r\n") or port.startswith("-"):
        return _fail("InvalidPort")
    baud = payload.get("baud")
    if type(baud) is not int or not 300 <= baud <= 4000000:
        return _fail("InvalidBaud")
    timeout = _int(payload.get("timeout"), 1, MAX_TIMEOUT, 5)
    if timeout is None:
        return _fail("InvalidTimeout")
    max_bytes = _int(payload.get("max_bytes"), 1, MAX_BYTES, MAX_BYTES) or MAX_BYTES
    op = payload.get("op")
    command = payload.get("command") if op == "write" else None
    if op == "write":
        if (not isinstance(command, str) or not command.strip(" ") or len(command) > MAX_COMMAND
                or any(not 32 <= ord(c) <= 126 for c in command)):
            return _fail("InvalidCommand")
        terminator = payload.get("terminator", TERMINATOR)
        if terminator != TERMINATOR:
            return _fail("InvalidCommand")
        wire = (command + terminator).encode("ascii")

    try:
        ser = serial.Serial(port=None, baudrate=baud, timeout=0.2, write_timeout=timeout)
        ser.port = port
        ser.open()  # open once per call; closed in ``finally`` below
    except Exception as e:
        return _fail(type(e).__name__)
    try:
        if op == "write":
            ser.reset_input_buffer()
            ser.write(wire)
            ser.flush()
        deadline = time.monotonic() + timeout
        buf = bytearray()
        idle_ok = False
        while time.monotonic() < deadline and len(buf) < max_bytes:
            chunk = ser.read(min(4096, max_bytes - len(buf)))
            if chunk:
                buf.extend(chunk)
                idle_ok = False
            else:
                if command is not None and idle_ok:
                    break  # response went quiet after first data
                idle_ok = True
        truncated = ser.in_waiting > 0 or len(buf) >= max_bytes
        return {"ok": True, "port": port, "baud": baud, "op": op,
                "bytes": len(buf), "truncated": bool(truncated),
                "data": buf.decode("utf-8", "replace")}
    except Exception as e:
        return _fail(type(e).__name__)
    finally:
        try:
            ser.close()
        except Exception:
            pass


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        import serial  # pyserial, pinned in the side-env
    except ImportError:
        return _emit(_fail("ImportError"))
    op = payload.get("op")
    if op == "ports":
        return _emit(_list_ports(serial))
    if op in ("read", "write"):
        return _emit(_transact(serial, payload))
    return _emit(_fail("InvalidOp"))


def _emit(data: dict) -> int:
    sys.stdout.buffer.write((json.dumps(data, ensure_ascii=True) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
