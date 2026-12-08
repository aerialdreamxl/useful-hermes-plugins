"""Ownership and eviction regressions at the registered plugin boundary.

Run with ``python -B -m unittest discover -s tests -p test_ownership_eviction.py -v``.
Red before the fix, green after:
  - LRU cache eviction must not retire a still-valid session (tombstone or host-record wipe).
  - Template auto-creation only under an explicitly configured absolute root; the rendered
    target must stay inside that root and pass the protected-path check on every component.
  - Unverifiable targets are refused without touching existing files.
"""
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from test_contract import ContractFixture


class EvictionKeepsSessionsAlive(ContractFixture):
    def test_evicted_session_still_seeds_and_manual_switch_works(self):
        # Shrink the in-process state cap; sessions beyond it are evicted, not ended.
        with patch.object(self.mod, "_LIMIT", 2):
            for sid in ("one", "two", "three"):
                self.note(sid, platform="cli")
            # 'one' was evicted by the cap; it is still a live session.
            self.assertEqual(self.host.get_record("one"), self.auto)
            self.note("one", platform="cli")
            self.assertEqual(self.host.get_record("one"), self.auto)
            out = self.tool("one", path=self.manual)
            self.assertTrue(out["ok"], out)
            self.assertEqual(self.host.get_record("one"), self.manual)

    def test_eviction_does_not_wipe_host_cwd_records(self):
        with patch.object(self.mod, "_LIMIT", 1):
            self.bind("route:one")
            self.seed("route:one", "one")
            self.note("one", platform="cli")
            self.assertEqual(self.host.get_record("one"), self.auto)
            self.note("two", platform="cli")  # evicts 'one'
            # Eviction is a cache drop, not a session boundary: host records stay.
            self.assertEqual(self.host.get_record("one"), self.auto)
            self.assertEqual(self.host.get_record("route:one"), self.auto)


class _TemplateFixture(ContractFixture):
    """Same persistence-reader stub as test_path_templates.PathTemplates (setup only)."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.auto)
        self.reads = []
        self.timestamps = {}
        started_at = datetime(2026, 4, 12, 13, 14, 15).timestamp()
        self.timestamps.update(one=started_at, two=started_at)
        self.enterContext(patch.dict(os.environ, {"STC_SESSIONS_ROOT": str(self.root)}))

        @contextmanager
        def reader(home, *, patience_s):
            self.reads.append(home)
            yield SimpleNamespace(sessions=SimpleNamespace(get=self.session_row))

        self.enterContext(patch.dict(sys.modules, {"persistence_assembly": SimpleNamespace(open_persistence_reader=reader)}))

    def session_row(self, sid):
        if sid in self.timestamps:
            return SimpleNamespace(started_at=self.timestamps[sid])
        return None


class TemplateCreationRoot(_TemplateFixture):
    def test_relative_template_root_is_refused(self):
        self.enterContext(patch.object(self.mod, "_LAUNCH_CWD", str(self.root)))
        self.ctx.settings["default_dirs"]["cli"] = "rel-created/{SESSION_ID}"
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertFalse((self.root / "rel-created").exists())

    def test_env_root_variable_still_creates(self):
        os.environ["STC_ANCHOR_ENV"] = str(self.root / "anchored")
        self.ctx.settings["default_dirs"]["cli"] = "{$STC_ANCHOR_ENV}/{SESSION_ID}"
        # An env variable naming an absolute root is an explicit configured root too.
        self.note("one", "cli")
        expected = Path(os.environ["STC_ANCHOR_ENV"]) / "one"
        self.assertTrue(expected.is_dir())
        self.assertEqual(self.host.get_record("one"), str(expected))

    def test_rendered_target_escaping_the_root_is_refused(self):
        os.environ["STC_ESCAPE"] = ".."
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "sub") + "/{$STC_ESCAPE}/escaped-{SESSION_ID}"
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertFalse((self.root / "escaped-one").exists())
        self.assertFalse((self.root / "sub").exists())

    def test_env_component_with_protected_name_is_refused(self):
        os.environ["STC_PROTECTED"] = "DailyRecovery"
        self.ctx.settings["default_dirs"]["cli"] = str(self.root) + "/{$STC_PROTECTED}/{SESSION_ID}"
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertFalse((self.root / "DailyRecovery").exists())

    def test_existing_file_target_is_refused_without_deletion(self):
        target = self.root / "one"
        target.touch()
        target.write_bytes(b"keep me")
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "{SESSION_ID}")
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"keep me")

    def test_target_replaced_by_file_during_creation_is_not_committed(self):
        # TOCTOU: the target passes the pre-checks, mkdir succeeds, then another actor
        # swaps the fresh directory for a file before the commit re-reads it.
        target = self.root / "one"
        real_mkdir = Path.mkdir

        def mkdir_then_swap(path_self, *a, **k):
            real_mkdir(path_self, *a, **k)
            if path_self == target and target.is_dir():
                # After the full parents chain exists, swap the fresh dir for a file.
                target.rmdir()
                target.write_bytes(b"not a directory")

        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "{SESSION_ID}")
        with patch.object(Path, "mkdir", mkdir_then_swap):
            self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"not a directory")


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)