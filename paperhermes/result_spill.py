"""Private, lossless storage for plugin result spills. No host imports."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import stat
import uuid


def _posix_directory(stack, root):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root.anchor, flags)
    stack.callback(os.close, fd)
    uid = os.geteuid()
    for i, piece in enumerate(root.parts[1:], 1):
        info = os.fstat(fd)
        # A trusted sticky parent (e.g. /tmp) protects other users' entries.
        if info.st_uid not in (0, uid) or (info.st_mode & 0o022
                                           and not info.st_mode & stat.S_ISVTX):
            raise PermissionError("untrusted spill ancestor")
        if i == len(root.parts) - 1:
            try:
                os.mkdir(piece, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
        fd = os.open(piece, flags, dir_fd=fd)
        stack.callback(os.close, fd)
    info = os.fstat(fd)
    if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("spill directory is not private")
    return fd


class _WindowsSecurity:
    """Create with a protected token-user-only DACL and verify by handle."""

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        self.c = c
        self.invalid = c.c_void_p(-1).value
        # LOAD_LIBRARY_SEARCH_SYSTEM32; never use an external executable.
        kernel = c.WinDLL("kernel32", use_last_error=True, winmode=0x800)
        advapi = c.WinDLL("advapi32", use_last_error=True, winmode=0x800)
        p = c.c_void_p
        pp = c.POINTER(p)
        d = w.DWORD
        h = w.HANDLE
        s = w.LPCWSTR
        b = w.BOOL

        def bind(dll, name, result, *args):
            fn = getattr(dll, name)
            fn.argtypes = args
            fn.restype = result
            return fn

        self.close = bind(kernel, "CloseHandle", b, h)
        self.free = bind(kernel, "LocalFree", p, p)
        self.create_file = bind(kernel, "CreateFileW", h, s, d, d, p, d, d, h)
        self.create_dir = bind(kernel, "CreateDirectoryW", b, s, p)
        self.drive_type = bind(kernel, "GetDriveTypeW", w.UINT, s)
        self.get_attrs = bind(kernel, "GetFileInformationByHandleEx", b, h, c.c_int, p, d)
        self.get_sd = bind(advapi, "GetSecurityInfo", d, h, c.c_int, d, pp, pp, pp, pp, pp)
        self.sd_from_sddl = bind(advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                                 b, s, d, pp, p)
        self.sddl_from_sd = bind(advapi, "ConvertSecurityDescriptorToStringSecurityDescriptorW",
                                 b, p, d, d, pp, p)
        get_process = bind(kernel, "GetCurrentProcess", h)
        open_token = bind(advapi, "OpenProcessToken", b, h, d, pp)
        get_token = bind(advapi, "GetTokenInformation", b, h, c.c_int, p, d, c.POINTER(d))
        sid_to_string = bind(advapi, "ConvertSidToStringSidW", b, p, pp)

        class Attributes(c.Structure):
            _fields_ = [("length", d), ("descriptor", p), ("inheritable", b)]

        self.attributes = Attributes
        token, size, sid = p(), d(), p()
        if not open_token(get_process(), 8, c.byref(token)):  # TOKEN_QUERY
            raise c.WinError(c.get_last_error())
        try:
            get_token(token, 1, None, 0, c.byref(size))  # TokenUser buffer size
            buf = c.create_string_buffer(size.value)
            if not get_token(token, 1, buf, size, c.byref(size)):
                raise c.WinError(c.get_last_error())
            # TOKEN_USER starts with the SID pointer of SID_AND_ATTRIBUTES.
            if not sid_to_string(c.cast(buf, pp)[0], c.byref(sid)):
                raise c.WinError(c.get_last_error())
            self.sid = c.wstring_at(sid)
        finally:
            self.free(sid)
            self.close(token)

    @contextmanager
    def descriptor(self, directory):
        c = self.c
        flags = "OICI" if directory else ""
        sddl = f"O:{self.sid}D:P(A;{flags};FA;;;{self.sid})"
        sd = c.c_void_p()
        if not self.sd_from_sddl(sddl, 1, c.byref(sd), None):
            raise c.WinError(c.get_last_error())
        try:
            yield self.attributes(c.sizeof(self.attributes), sd, False)
        finally:
            self.free(sd)

    def _sddl(self, sd):
        c = self.c
        text = c.c_void_p()
        if not self.sddl_from_sd(sd, 1, 5, c.byref(text), None):  # owner + DACL
            raise c.WinError(c.get_last_error())
        try:
            return c.wstring_at(text)
        finally:
            self.free(text)

    def private(self, handle, *, directory):
        c = self.c
        sd = c.c_void_p()
        error = self.get_sd(handle, 1, 5, None, None, None, None, c.byref(sd))  # SE_FILE_OBJECT
        if error:
            raise c.WinError(error)
        try:
            with self.descriptor(directory) as expected:
                return self._sddl(sd) == self._sddl(expected.descriptor)
        finally:
            self.free(sd)

    def file_attributes(self, handle):
        c = self.c
        info = (c.c_ulong * 2)()  # FILE_ATTRIBUTE_TAG_INFO
        if not self.get_attrs(handle, 9, info, c.sizeof(info)):
            raise c.WinError(c.get_last_error())
        return info[0]

    def directory(self, stack, root):
        c = self.c
        if len(root.drive) != 2 or self.drive_type(root.anchor) != 3:  # fixed local drive
            raise PermissionError("unsupported spill volume")
        for path in (*reversed(root.parents), root):
            if path == root:
                with self.descriptor(directory=True) as attrs:
                    if not self.create_dir(str(root), c.byref(attrs)) and c.get_last_error() != 183:
                        raise c.WinError(c.get_last_error())
            # Pin directory identities without FILE_SHARE_DELETE; open reparse points themselves.
            # Publication needs write sharing on the private leaf, not its ancestors.
            leaf = path == root
            access = 0x81 | (0x20000 if leaf else 0)  # FILE_LIST_DIRECTORY/READ_ATTRIBUTES/READ_CONTROL
            handle = self.create_file(str(path), access, 3 if leaf else 1, None, 3, 0x02200000, None)
            if handle == self.invalid:
                raise c.WinError(c.get_last_error())
            stack.callback(self.close, handle)
            flags = self.file_attributes(handle)
            if not flags & stat.FILE_ATTRIBUTE_DIRECTORY or flags & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PermissionError("spill directory path contains a reparse point or non-directory")
            if leaf and not self.private(handle, directory=True):
                raise PermissionError("spill directory DACL is not private")

    def staging(self, path):
        import msvcrt

        c = self.c
        with self.descriptor(directory=False) as attrs:
            # GENERIC_READ | GENERIC_WRITE, no sharing, CREATE_NEW, OPEN_REPARSE_POINT.
            handle = self.create_file(str(path), 0xC0000000, 0, c.byref(attrs), 1, 0x00200080, None)
        if handle == self.invalid:
            raise c.WinError(c.get_last_error())
        try:
            if self.file_attributes(handle) & (stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise PermissionError("spill staging path is not a regular file")
            if not self.private(handle, directory=False):
                raise PermissionError("spill file DACL is not private")
            return msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            self.close(handle)
            path.unlink()
            raise


def _write_verified(fd, data):
    try:
        stream = os.fdopen(fd, "w+b")  # fdopen does not reopen or truncate the descriptor.
    except BaseException:
        os.close(fd)
        raise
    with stream:
        if stream.write(data) != len(data):
            raise OSError("short spill write")
        stream.flush()
        os.fsync(stream.fileno())
        stream.seek(0)
        if stream.read() != data:
            raise OSError("spill readback mismatch")


def write_spill(root: str | os.PathLike[str], text: str) -> str | None:
    """Store *text* verbatim, returning an absolute path or None on failure.

    *root* is a dedicated plugin-owned directory. Its parent must already exist.
    Never relax or modify permissions on a pre-existing directory. No payload is
    written until the actual staging file's permissions are verified.
    """
    try:
        root = Path(root)
        if not root.is_absolute() or len(root.parts) < 2 or ".." in root.parts:
            return None
        if os.name == "nt" and any(":" in p or p.endswith((" ", ".")) for p in root.parts[1:]):
            return None
        data = text.encode("utf-8")
        name = f"ph-result-{hashlib.sha256(data).hexdigest()}-{uuid.uuid4().hex}"
        stage = f".{name}.tmp"
        dest = f"{name}.txt"
        with ExitStack() as stack:
            if os.name == "nt":
                security = _WindowsSecurity()
                security.directory(stack, root)
                staging = root / stage
                fd = security.staging(staging)
                try:
                    _write_verified(fd, data)
                    os.rename(staging, root / dest)  # Windows: atomic, refuses existing destination.
                except BaseException:
                    staging.unlink(missing_ok=True)
                    raise
            elif os.name == "posix":
                directory = _posix_directory(stack, root)
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(stage, flags, 0o600, dir_fd=directory)
                try:
                    try:
                        os.fchmod(fd, 0o600)
                        info = os.fstat(fd)
                        if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
                                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                            raise PermissionError("spill file is not private")
                    except BaseException:
                        os.close(fd)
                        raise
                    _write_verified(fd, data)
                    # Link publishes the complete inode atomically without replacing any entry.
                    os.link(stage, dest, src_dir_fd=directory, dst_dir_fd=directory,
                            follow_symlinks=False)
                finally:
                    os.unlink(stage, dir_fd=directory)
            else:
                return None
        return str(root / dest)
    except (OSError, ValueError, NotImplementedError):
        return None


def sample_filename():
    """Exact filename width for the caller's net-savings gate."""
    return "ph-result-" + "0" * 64 + "-" + "0" * 32 + ".txt"


def cleanup_spills(root, cutoff):
    """Only unlink expired files created by this helper in its verified private root."""
    import re

    try:
        root = Path(root)
        if not root.is_absolute() or not root.exists():
            return
        with ExitStack() as stack:
            if os.name == "nt":
                _WindowsSecurity().directory(stack, root)
                folder = root
            elif os.name == "posix":
                folder = _posix_directory(stack, root)
            else:
                return
            with os.scandir(folder) as files:
                for entry in files:
                    if not re.fullmatch(r"ph-result-[0-9a-f]{64}-[0-9a-f]{32}\.txt", entry.name):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if (stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff
                                and not getattr(st, "st_file_attributes", 0) & getattr(
                                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                            if isinstance(folder, int):
                                os.unlink(entry.name, dir_fd=folder)
                            else:
                                os.unlink(entry.path)
                    except OSError:
                        continue
    except (OSError, ValueError, NotImplementedError):
        return
