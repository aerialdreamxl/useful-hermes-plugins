"""Offline spill tests; use an isolated temp directory when running locally."""
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import result_spill  # noqa: E402
from result_spill import write_spill  # noqa: E402


class TestResultSpill(unittest.TestCase):
    def stored(self, root, text):
        path = write_spill(root, text)
        if path is None:
            self.fail("expected a successfully published spill")
        return Path(path)

    def test_original_utf8_bytes_and_unique_content_hash_name(self):
        text = "\ufeffstart\n\r\n\r\u4e2d\U0001f41f\x00\n"
        expected = text.encode("utf-8")
        digest = hashlib.sha256(expected).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "private-spill"
            first = self.stored(root, text)
            second = self.stored(root, text)
            self.assertEqual(first.parent, root)
            self.assertEqual(second.parent, root)
            self.assertNotEqual(first, second)
            self.assertRegex(first.name, rf"^ph-result-{digest}-[0-9a-f]{{32}}\.txt$")
            self.assertEqual(first.read_bytes(), expected)
            self.assertEqual(second.read_bytes(), expected)
            self.assertCountEqual(root.iterdir(), [first, second])

    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_windows_payload_is_created_with_protected_owner_only_acl(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "private-spill"
            path = self.stored(root, "private result")
            import ctypes
            from ctypes import wintypes

            # Independently ask Win32 for the file's on-disk owner and protected DACL.
            advapi = ctypes.WinDLL("advapi32", winmode=0x800)
            get_sd = advapi.GetNamedSecurityInfoW
            get_sd.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            get_sd.restype = wintypes.DWORD
            convert = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
            convert.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
            convert.restype = wintypes.BOOL
            free = ctypes.WinDLL("kernel32", winmode=0x800).LocalFree
            free.argtypes = [ctypes.c_void_p]
            free.restype = ctypes.c_void_p
            for target, flags in ((root, "OICI"), (path, "")):
                with self.subTest(target=target):
                    sd, value = ctypes.c_void_p(), ctypes.c_void_p()
                    self.assertEqual(get_sd(str(target), 1, 5, None, None, None, None,
                                            ctypes.byref(sd)), 0)
                    try:
                        self.assertTrue(convert(sd, 1, 5, ctypes.byref(value), None))
                        self.assertRegex(ctypes.wstring_at(value), rf"^O:(.+)D:P\(A;{flags};FA;;;\1\)$")
                    finally:
                        free(value)
                        free(sd)
            with patch.object(result_spill._WindowsSecurity, "private", return_value=False):
                with patch.object(result_spill.os, "fdopen") as open_stream:
                    self.assertIsNone(write_spill(root, "must not be written"))
                    open_stream.assert_not_called()
            self.assertEqual(list(root.iterdir()), [path])

    @unittest.skipUnless(os.name == "nt", "Windows ACLs")
    def test_windows_acl_verification_failure_at_staging_writes_no_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "private-spill"
            existing = self.stored(root, "keep")
            check = result_spill._WindowsSecurity.private

            def cannot_verify_file(self, handle, *, directory):
                return check(self, handle, directory=True) if directory else False

            with patch.object(result_spill._WindowsSecurity, "private", cannot_verify_file):
                with patch.object(result_spill.os, "fdopen") as open_stream:
                    self.assertIsNone(write_spill(root, "must not be written"))
                    open_stream.assert_not_called()
            self.assertEqual(list(root.iterdir()), [existing])

    @unittest.skipUnless(os.name == "nt", "NTFS junctions")
    def test_windows_junction_at_root_or_ancestor_is_rejected(self):
        import _winapi
        with tempfile.TemporaryDirectory() as temp:
            real = Path(temp) / "owned-target"
            real.mkdir()
            linked = Path(temp) / "junction"
            _winapi.CreateJunction(str(real), str(linked))
            try:
                self.assertTrue(linked.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                self.assertIsNone(write_spill(linked, "test fixture"))
                self.assertIsNone(write_spill(linked / "private-spill", "test fixture"))
                self.assertEqual(list(real.iterdir()), [])
            finally:
                linked.rmdir()

    @unittest.skipUnless(os.name == "posix", "POSIX modes")
    def test_posix_owned_0600_file_in_owned_0700_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "private-spill"
            path = self.stored(root, "private result")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.stat().st_uid, os.geteuid())
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(root.stat().st_uid, os.geteuid())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_posix_symlink_at_root_or_ancestor_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            real = base / "owned-target"
            real.mkdir(0o700)
            linked = base / "linked"
            linked.symlink_to(real, target_is_directory=True)
            self.assertIsNone(write_spill(linked, "keep inline"))
            self.assertIsNone(write_spill(linked / "private-spill", "keep inline"))
            self.assertEqual(list(real.iterdir()), [])

    def test_unencodable_text_is_not_replaced_or_written(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "private-spill"
            self.assertIsNone(write_spill(root, "\ud800"))
            self.assertFalse(root.exists())

    def test_existing_public_directory_is_not_changed_or_used(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "ordinary"
            root.mkdir()
            if os.name == "posix":
                root.chmod(0o755)
            self.assertIsNone(write_spill(root, "keep inline"))
            self.assertEqual(list(root.iterdir()), [])
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o755)

    def test_destination_collision_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "private-spill"
            nonce = result_spill.uuid.uuid4()
            with patch.object(result_spill.uuid, "uuid4", return_value=nonce):
                stored = self.stored(root, "result")
                stored.write_bytes(b"existing output")
                self.assertIsNone(write_spill(root, "result"))
            self.assertEqual(stored.read_bytes(), b"existing output")
            self.assertEqual(list(root.iterdir()), [stored])

    def test_flush_failure_leaves_no_staging_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "private-spill"
            with patch.object(result_spill.os, "fsync", side_effect=OSError("fsync unavailable")):
                self.assertIsNone(write_spill(root, "keep inline"))
            self.assertEqual(list(root.iterdir()), [])

    def test_publish_failure_leaves_no_staging_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / "private-spill"
            with patch.object(result_spill.os, "rename" if os.name == "nt" else "link",
                              side_effect=PermissionError("publication unavailable")):
                self.assertIsNone(write_spill(root, "keep inline"))
            self.assertEqual(list(root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
