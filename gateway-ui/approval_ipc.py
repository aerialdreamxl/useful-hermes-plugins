# -*- coding: utf-8 -*-
"""gateway-ui approval response IPC.

审批请求展示仍走总线；审批决定不落共享文件。Windows 使用命名管道，
宿主读取客户端 PID；Unix 使用权限收紧的本地 socket，并尽力读取 peer PID。
worker 的握手密钥只经宿主已有的 stdin 管道传递，不写入 tray_meta.json。
"""
from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import struct
import tempfile
import threading
import time
import uuid
from pathlib import Path

_MAX_FRAME = 16 * 1024
_PIPE_PREFIX = r"\\.\pipe\hermes-gateway-ui-approval-"


def new_endpoint(bus_dir) -> str:
    if os.name == "nt":
        return _PIPE_PREFIX + uuid.uuid4().hex
    base = Path(bus_dir)
    name = f".approval-resp-{uuid.uuid4().hex}.sock"
    path = base / name
    if len(os.fsencode(str(path))) < 100:
        return str(path)
    return str(Path(tempfile.gettempdir()) / name)


def new_handshake() -> str:
    return secrets.token_urlsafe(48)


def _json_frame(payload: dict) -> bytes:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > _MAX_FRAME:
        raise ValueError("approval response is too large")
    return raw + b"\n"


def _decode_frame(raw: bytes) -> dict:
    if len(raw) > _MAX_FRAME:
        raise ValueError("approval response is too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("approval response must be an object")
    return data


def _close_handle(handle) -> None:
    if handle is not None and handle not in (0, -1):
        _KERNEL32.CloseHandle(handle)


if os.name == "nt":
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _ERROR_PIPE_CONNECTED = 535
    _PIPE_ACCESS_DUPLEX = 0x00000003
    _PIPE_TYPE_MESSAGE = 0x00000004
    _PIPE_READMODE_MESSAGE = 0x00000002
    _PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
    _FILE_FLAG_OVERLAPPED = 0x40000000
    _SECURITY_IDENTIFICATION = 0x00110000
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _ERROR_IO_PENDING = 997

    class _Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                    ("offset", ctypes.c_uint32), ("offset_high", ctypes.c_uint32),
                    ("event", ctypes.c_void_p)]


    _KERNEL32.CreateNamedPipeW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    _KERNEL32.CreateNamedPipeW.restype = ctypes.c_void_p
    _KERNEL32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _KERNEL32.ConnectNamedPipe.restype = ctypes.c_int
    _KERNEL32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
    _KERNEL32.DisconnectNamedPipe.restype = ctypes.c_int
    _KERNEL32.GetNamedPipeClientProcessId.argtypes = [ctypes.c_void_p,
                                                       ctypes.POINTER(ctypes.c_uint32)]
    _KERNEL32.GetNamedPipeClientProcessId.restype = ctypes.c_int
    _KERNEL32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                   ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    _KERNEL32.ReadFile.restype = ctypes.c_int
    _KERNEL32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                    ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    _KERNEL32.WriteFile.restype = ctypes.c_int
    _KERNEL32.GetNamedPipeServerProcessId.argtypes = _KERNEL32.GetNamedPipeClientProcessId.argtypes
    _KERNEL32.GetNamedPipeServerProcessId.restype = ctypes.c_int
    _KERNEL32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    _KERNEL32.CreateEventW.restype = ctypes.c_void_p
    _KERNEL32.CloseHandle.argtypes = [ctypes.c_void_p]
    _KERNEL32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _KERNEL32.WaitForSingleObject.restype = ctypes.c_uint32
    _KERNEL32.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Overlapped),
                                              ctypes.POINTER(ctypes.c_uint32), ctypes.c_int]
    _KERNEL32.GetOverlappedResult.restype = ctypes.c_int
    _KERNEL32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Overlapped)]
    _KERNEL32.CancelIoEx.restype = ctypes.c_int
    _KERNEL32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    _KERNEL32.CreateFileW.restype = ctypes.c_void_p
    _KERNEL32.SetNamedPipeHandleState.argtypes = [ctypes.c_void_p,
                                                   ctypes.POINTER(ctypes.c_uint32),
                                                   ctypes.c_void_p, ctypes.c_void_p]
    _KERNEL32.SetNamedPipeHandleState.restype = ctypes.c_int


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("approval IPC deadline")
    return seconds


def _win_io(handle, operation, deadline, *args):
    """One cancellable kernel operation; keep the OVERLAPPED/buffer alive until drained."""
    _remaining(deadline)
    ov = _Overlapped()
    ov.event = _KERNEL32.CreateEventW(None, True, False, None)
    if not ov.event:
        raise OSError(ctypes.get_last_error(), "CreateEventW failed")
    count = ctypes.c_uint32()
    try:
        if operation == "connect":
            ok = _KERNEL32.ConnectNamedPipe(handle, ctypes.byref(ov))
        else:
            api = _KERNEL32.ReadFile if operation == "read" else _KERNEL32.WriteFile
            ok = api(handle, *args, ctypes.byref(count), ctypes.byref(ov))
        err = 0 if ok else ctypes.get_last_error()
        if err == _ERROR_IO_PENDING:
            wait_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if _KERNEL32.WaitForSingleObject(ov.event, wait_ms) != 0:
                _KERNEL32.CancelIoEx(handle, ctypes.byref(ov))
                _KERNEL32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(count), True)
                raise TimeoutError("approval IPC deadline")
            ok = _KERNEL32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(count), False)
            err = 0 if ok else ctypes.get_last_error()
        if err and not (operation == "connect" and err == _ERROR_PIPE_CONNECTED):
            # Pipe buffers and messages are deliberately bounded; do not accept fragments.
            raise OSError(err, f"approval named pipe {operation} failed")
        return count.value
    finally:
        _close_handle(ov.event)


def _win_read(handle, deadline) -> bytes:
    buf = ctypes.create_string_buffer(_MAX_FRAME + 1)
    got = _win_io(handle, "read", deadline, buf, len(buf))
    raw = buf.raw[:got]
    if not raw.endswith(b"\n") or b"\n" in raw[:-1]:
        raise ValueError("approval frame incomplete")
    return raw[:-1]


def _win_write(handle, raw: bytes, deadline) -> None:
    if _win_io(handle, "write", deadline, ctypes.create_string_buffer(raw), len(raw)) != len(raw):
        raise OSError("approval response write incomplete")


def _win_peer_pid(handle, server=False) -> int:
    pid = ctypes.c_uint32(0)
    api = (_KERNEL32.GetNamedPipeServerProcessId if server else
           _KERNEL32.GetNamedPipeClientProcessId)
    return int(pid.value) if api(handle, ctypes.byref(pid)) else 0


def _unix_peer_pid(conn) -> int:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return 0
    try:
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, option, 12))[0]
    except OSError:
        return 0


class ApprovalResponseServer:
    """本地审批响应服务；callback(payload, peer_pid) 返回 dict。"""

    def __init__(self, endpoint, callback, logger=None):
        self.endpoint = str(endpoint)
        self.callback = callback
        self.logger = logger
        self.stop_event = threading.Event()
        self.ready_event = threading.Event()
        self.thread = None
        self._sock = None

    def _log(self, msg):
        try:
            if self.logger is not None:
                self.logger.info("gateway-ui: approval IPC %s", msg)
        except Exception:
            pass

    def start(self):
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._run, name="approval-ipc", daemon=True)
        self.thread.start()
        self.ready_event.wait(1.0)

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)
        self.thread = None
        if os.name != "nt":
            Path(self.endpoint).unlink(missing_ok=True)

    def _dispatch(self, raw, peer_pid):
        try:
            payload = _decode_frame(raw)
            result = self.callback(payload, int(peer_pid or 0))
            return result if isinstance(result, dict) else {"ok": bool(result)}
        except Exception as exc:
            self._log(f"request rejected: {type(exc).__name__}")
            return {"ok": False}

    def _run(self):
        if os.name == "nt":
            self._run_windows()
        else:
            self._run_unix()

    def _run_windows(self):
        handle = _KERNEL32.CreateNamedPipeW(
            self.endpoint, _PIPE_ACCESS_DUPLEX | _FILE_FLAG_OVERLAPPED,
            _PIPE_TYPE_MESSAGE | _PIPE_READMODE_MESSAGE | _PIPE_REJECT_REMOTE_CLIENTS,
            1, _MAX_FRAME + 1, _MAX_FRAME + 1, 1000, None)
        self.ready_event.set()
        if handle in (None, _INVALID_HANDLE_VALUE):
            self._log("CreateNamedPipeW failed")
            return
        try:
            while not self.stop_event.is_set():
                try:
                    _win_io(handle, "connect", time.monotonic() + 0.25)
                    if self.stop_event.is_set():
                        return
                    deadline = time.monotonic() + 1.0
                    result = self._dispatch(_win_read(handle, deadline), _win_peer_pid(handle))
                    _win_write(handle, _json_frame(result), deadline)
                    # DisconnectNamedPipe discards unread data. Wait for client close, not a
                    # blocking FlushFileBuffers, and do not consume/dispatch another frame.
                    _win_io(handle, "read", deadline, ctypes.create_string_buffer(1), 1)
                except (OSError, ValueError):
                    pass
                finally:
                    _KERNEL32.DisconnectNamedPipe(handle)
        finally:
            _close_handle(handle)

    def _run_unix(self):
        path = Path(self.endpoint)
        path.unlink(missing_ok=True)
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            self._log("local sockets unavailable")
            return
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        self._sock = sock
        try:
            sock.bind(self.endpoint)
            os.chmod(self.endpoint, 0o600)
            sock.listen(4)
            self.ready_event.set()
            sock.settimeout(0.5)
            while not self.stop_event.is_set():
                try:
                    conn, _ = sock.accept()
                except socket.timeout:
                    continue
                with conn:
                    deadline = time.monotonic() + 1.0
                    try:
                        result = self._dispatch(_recv_unix_frame(conn, deadline), _unix_peer_pid(conn))
                        conn.settimeout(_remaining(deadline))
                        conn.sendall(_json_frame(result))
                    except (OSError, ValueError):
                        pass
        finally:
            self.ready_event.set()
            sock.close()
            self._sock = None


def _recv_unix_frame(conn, deadline) -> bytes:
    raw = bytearray()
    while len(raw) <= _MAX_FRAME:
        conn.settimeout(_remaining(deadline))
        part = conn.recv(min(4096, _MAX_FRAME + 1 - len(raw)))
        if not part:
            break
        raw.extend(part)
        if b"\n" in part:
            if raw.endswith(b"\n") and raw.count(b"\n") == 1:
                return bytes(raw[:-1])
            break
    raise ValueError("approval frame incomplete or too large")


class ApprovalResponseClient:
    """一次送达尝试；仅连接失败可重试，绝不自动重发已写入的决定。"""

    @staticmethod
    def _connect_windows(endpoint):
        handle = _KERNEL32.CreateFileW(endpoint, _GENERIC_READ | _GENERIC_WRITE,
                                       0, None, _OPEN_EXISTING,
                                       _FILE_FLAG_OVERLAPPED | _SECURITY_IDENTIFICATION, None)
        if handle in (None, _INVALID_HANDLE_VALUE):
            raise OSError(ctypes.get_last_error(), "CreateFileW failed")
        mode = ctypes.c_uint32(_PIPE_READMODE_MESSAGE)
        if not _KERNEL32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
            err = ctypes.get_last_error()
            _close_handle(handle)
            raise OSError(err, "SetNamedPipeHandleState failed")
        return handle

    @staticmethod
    def _connect_unix(endpoint, deadline):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(_remaining(deadline))
            conn.connect(endpoint)
        except BaseException:
            conn.close()
            raise
        return conn

    @classmethod
    def send(cls, endpoint, payload, timeout=1.5, *, expected_pid=None):
        raw = _json_frame(payload)
        deadline = time.monotonic() + float(timeout)
        endpoint = str(endpoint)
        while True:
            _remaining(deadline)
            try:
                if os.name == "nt":
                    if not endpoint.startswith(_PIPE_PREFIX):
                        raise ValueError("approval pipe must be local")
                    handle = cls._connect_windows(endpoint)
                else:
                    handle = cls._connect_unix(endpoint, deadline)
                break
            except OSError:
                time.sleep(min(0.05, _remaining(deadline)))
        if os.name == "nt":
            try:
                if expected_pid is not None and _win_peer_pid(handle, server=True) != expected_pid:
                    raise PermissionError("approval server PID mismatch")
                _win_write(handle, raw, deadline)
                return _decode_frame(_win_read(handle, deadline))
            finally:
                _close_handle(handle)
        with handle as sock:
            if expected_pid is not None and _unix_peer_pid(sock) != expected_pid:
                raise PermissionError("approval server PID unavailable or mismatch")
            sock.settimeout(_remaining(deadline))
            sock.sendall(raw)
            return _decode_frame(_recv_unix_frame(sock, deadline))


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = kernel32.OpenProcess(0x1000, False, int(pid))
            if h:
                kernel32.CloseHandle(h)
                return True
            return False
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False
