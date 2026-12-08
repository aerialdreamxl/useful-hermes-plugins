"""Path template behavior through the registered pre-LLM hook."""
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from test_contract import ContractFixture


class PathTemplates(ContractFixture):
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

    def test_dynamic_defaults_create_parents_and_expand_all_aliases(self):
        self.ctx.settings["default_dirs"]["cli"] = "{$STC_SESSIONS_ROOT}/new/{SURFACE}/{DATE}/{DATETIME}-{SESSION_ID}"
        self.bind("reusable-route")
        self.note("one", "cli")
        expected = self.root / "new" / "cli" / "20260412" / "20260412-131415-one"
        self.assertTrue(expected.is_dir())
        self.assertEqual(self.host.get_record("reusable-route"), str(expected))
        self.assertEqual(self.host.get_record("one"), str(expected))
        self.assertEqual(len(self.reads), 1)

    def test_creation_time_is_read_once_per_allocation_and_stable_on_reload(self):
        self.ctx.settings["os"] = {sys.platform: {"cli": "${STC_SESSIONS_ROOT}/{DATETIME}-{SESSION_ID}"}}
        self.note("one", "cli")
        original = self.host.get_record("one")
        self.assertEqual(original, str(self.root / "20260412-131415-one"))
        self.note("one", "cli")
        self.assertEqual(len(self.reads), 1)
        self.mod.register(self.ctx)
        self.host.records.clear()
        self.note("one", "cli")
        self.note("two", "cli")
        self.assertEqual(self.host.get_record("one"), original)
        self.assertEqual(self.host.get_record("two"), str(self.root / "20260412-131415-two"))
        self.assertEqual(len(self.reads), 3)

    def test_missing_data_or_invalid_template_does_not_create_parents(self):
        os.environ.pop("STC_UNDEFINED", None)
        os.environ["STC_EMPTY"] = " "
        for raw in ("{$STC_UNDEFINED}", "{$STC_EMPTY}", "${STC_UNDEFINED}/{SESSION_ID}",
                    "{UNKNOWN}", "{SESSION_ID}/{", "{DATETIME}"):
            with self.subTest(raw=raw):
                self.ctx.settings["default_dirs"]["cli"] = str(self.root / "not-created") + "/" + raw
                self.note("no-persisted-time", "cli")
                self.assertIsNone(self.host.get_record("no-persisted-time"))
                self.assertFalse((self.root / "not-created").exists())

    def test_invalid_session_id_cannot_change_the_target_tree(self):
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "sessions") + "/{SESSION_ID}"
        self.note("../escaped", "cli")
        self.note("COM1.txt", "cli")
        self.assertFalse((self.root / "escaped").exists())
        self.assertFalse((self.root / "sessions").exists())

    def test_host_workspace_blocks_creation(self):
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "must-not-exist") + "/{SESSION_ID}"
        self.host.register_overrides("one", {"cwd": self.editor})
        self.note("one", "cli")
        self.assertEqual(self.host.get_record("one"), self.editor)
        self.assertFalse((self.root / "must-not-exist").exists())

    def test_unowned_existing_record_blocks_creation(self):
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "must-not-exist") + "/{SESSION_ID}"
        self.host.record("one", self.editor)
        self.note("one", "cli")
        self.assertEqual(self.host.get_record("one"), self.editor)
        self.assertFalse((self.root / "must-not-exist").exists())

    def test_static_and_manual_paths_do_not_create_directories(self):
        missing = self.root / "static-missing"
        self.ctx.settings["default_dirs"]["cli"] = str(missing)
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.assertFalse(self.tool("one", path=str(self.root / "{SESSION_ID}"))["ok"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_templates_skip_file_targets_and_protected_creation(self):
        (self.root / "one").touch()
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "{SESSION_ID}")
        self.note("one", "cli")
        self.assertIsNone(self.host.get_record("one"))
        self.ctx.settings["default_dirs"]["cli"] = str(self.root / "DailyRecovery" / "{SESSION_ID}")
        self.note("two", "cli")
        self.assertIsNone(self.host.get_record("two"))
        self.assertFalse((self.root / "DailyRecovery").exists())

    def test_resolved_env_values_are_not_interpreted_as_template_code(self):
        os.environ["STC_PATH_COMPONENT"] = "{DATE}-$STC_SESSIONS_ROOT"
        self.ctx.settings["default_dirs"]["cli"] = "{$STC_SESSIONS_ROOT}/{$STC_PATH_COMPONENT}/{SESSION_ID}"
        self.note("one", "cli")
        expected = self.root / "{DATE}-$STC_SESSIONS_ROOT" / "one"
        self.assertTrue(expected.is_dir())
        self.assertEqual(self.host.get_record("one"), str(expected))
        self.assertEqual(self.reads, [])
