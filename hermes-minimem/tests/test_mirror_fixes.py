"""Regression tests for the 2026-11 audit fixes (mirror privacy + queue reliability).

Self-contained unittest, stdlib only, NO network: the embedder is always a mock.
Run from the plugin directory:  python -m unittest discover -s tests -v
Scratch databases live under MINIMEM_TEST_SCRATCH (default: system temp), never the real store.
"""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().with_name
PLUGIN_DIR = Path(__file__).resolve().parent.parent
HOST_ROOT = os.environ.get(
    "HERMES_AGENT_ROOT", r"D:\01-AI\Hermes-Agent\Data\hermes-agent"
)

# Host modules (agent.redact / agent.memory_provider) are needed by provider.py's imports.
if HOST_ROOT not in sys.path and Path(HOST_ROOT).is_dir():
    sys.path.insert(0, HOST_ROOT)

# The plugin lives in a hyphenated directory: load it as an aliased package so the
# relative imports (``from .store import ...``) resolve without renaming anything.
if "minimem_pkg_under_test" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "minimem_pkg_under_test",
        str(PLUGIN_DIR / "__init__.py"),
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert _spec is not None and _spec.loader is not None
    _module = importlib.util.module_from_spec(_spec)
    sys.modules["minimem_pkg_under_test"] = _module
    _spec.loader.exec_module(_module)

provider = sys.modules["minimem_pkg_under_test"].provider
sidecar_worker = importlib.import_module("minimem_pkg_under_test.sidecar_worker")
Settings = provider.Settings

SECRET = "sk-abcdefghijklmnop1234567"


class _FakeResult:
    dense = [0.1, 0.2, 0.3, 0.4]
    sparse = None


class _FakeStore:
    """Records what would be written; no SQLite involved (real db never touched)."""

    def __init__(self):
        self.added = []
        self.path = "<fake>"

    def find_by_text(self, text, **kw):
        return None

    def add(self, text, kind, vec, model, dim, **kw):
        self.added.append(text)
        return f"mm_test_{len(self.added)}"


def _make_provider(tmpdir):
    p = provider.MinimemProvider()
    p._ready = True
    p._agent_context = "primary"
    p._hermes_home = str(tmpdir)
    p._settings = Settings(
        base_url="https://invalid.invalid/v1", model="mock-model", dim=4,
        sparse_mode="bm25", api_key=SECRET, backend="dashscope",
    )
    p._store = _FakeStore()
    p._failure_path = str(Path(tmpdir) / "mirror_failures.jsonl")
    p._pending_path = str(Path(tmpdir) / "mirror_pending.jsonl")
    p._index_new = lambda *a, **k: None  # no live indexes in a unit test
    p._embed_document = lambda text: _FakeResult()
    return p


class ScrubTest(unittest.TestCase):
    """镜像隐私：入库与嵌入发送的文本必须是脱敏版。"""

    def setUp(self):
        self._cached = provider._host_egress_redactor

    def tearDown(self):
        provider._host_egress_redactor = self._cached

    def test_host_redactor_used_when_available(self):
        try:
            from agent.redact import redact_for_egress  # noqa: F401
        except Exception:
            self.skipTest("host agent.redact not importable in this environment")
        provider._host_egress_redactor = None
        out = provider.scrub_mirror_text(f"my key is {SECRET}")
        self.assertNotIn(SECRET, out)
        # host path chosen => marker style of the host (sk-abc...XXXX), value gone
        self.assertIsNot(provider._host_egress_redactor, False)

    def test_local_ruleset_masks_all_required_shapes(self):
        provider._host_egress_redactor = False  # force the built-in fallback
        out = provider.scrub_mirror_text(
            f"key {SECRET}; phone 13812345678; mail bob@example.com; "
            f"token: ghp_abcdefghijklmnop1234; Bearer abcdef123456; password=Sup3rS3cretValue"
        )
        for needle in (SECRET, "ghp_abcdefghijklmnop1234", "13812345678",
                       "bob@example.com", "Sup3rS3cretValue", "Bearer abcdef123456"):
            self.assertNotIn(needle, out, f"not masked: {needle} in {out!r}")
        for marker in ("[redacted:key]", "[redacted:phone]", "[redacted:email]"):
            self.assertIn(marker, out)

    def test_scrub_is_deterministic(self):
        provider._host_egress_redactor = False
        text = f"deploy with {SECRET}"
        self.assertEqual(provider.scrub_mirror_text(text),
                         provider.scrub_mirror_text(text))

    def test_host_fail_closed_marker_falls_back_to_local(self):
        provider._host_egress_redactor = lambda text, **kw: "[redaction-unavailable]"
        out = provider.scrub_mirror_text(f"{SECRET} here")
        self.assertNotIn(SECRET, out)
        self.assertIn("[redacted:key]", out)


class StartupMirrorPrivacyTest(unittest.TestCase):
    """provider.py 启动镜像：MEMORY.md 含密钥时，嵌入与入库都只拿到脱敏文本。"""

    def setUp(self):
        self._cached = provider._host_egress_redactor
        self.tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        memdir = self.tmp / "memories"
        memdir.mkdir(parents=True, exist_ok=True)
        (memdir / "MEMORY.md").write_text(
            "# Memory\n\n"
            f"prod dashscope key is {SECRET} for the gateway\n"
            "§\n"
            "normal harmless fact about the project layout\n",
            encoding="utf-8",
        )
        (memdir / "USER.md").write_text(
            "# User\n\ncontact me at bob@example.com or 13812345678\n", encoding="utf-8"
        )

    def tearDown(self):
        provider._host_egress_redactor = self._cached

    def test_mirror_stores_and_embeds_scrubbed_text(self):
        provider._host_egress_redactor = False  # deterministic local ruleset
        p = _make_provider(self.tmp)
        embedded = []
        p._embed_document = lambda text: embedded.append(text) or _FakeResult()
        p._sync_builtin_memory()
        self.assertEqual(len(p._store.added), 3, "all three entries must be mirrored")
        joined = "\n".join(p._store.added)
        self.assertNotIn(SECRET, joined)
        self.assertNotIn("bob@example.com", joined)
        self.assertNotIn("13812345678", joined)
        # the exact same scrubbed strings are what the embedder received
        self.assertEqual(embedded, p._store.added)
        self.assertEqual(p._stats_counters.get("mirror_synced"), 3)

    def test_non_primary_context_never_mirrors(self):
        provider._host_egress_redactor = False
        p = _make_provider(self.tmp)
        p._agent_context = "cron"
        p._sync_builtin_memory()
        self.assertEqual(p._store.added, [])

    def test_on_memory_write_queue_is_scrubbed(self):
        provider._host_egress_redactor = False
        p = _make_provider(self.tmp)
        p.on_memory_write("add", "memory", f"rotate {SECRET} tonight",
                          {"session_id": "s1", "tool_name": "memory"})
        self.assertEqual(len(p._pending), 1)
        self.assertNotIn(SECRET, p._pending[0]["text"])
        self.assertIn("[redacted:key]", p._pending[0]["text"])
        # replace: previous must be scrubbed with the same function so text matching works
        p._mirror_dedupe.clear()
        p.on_memory_write("replace", "memory", "new body text here",
                          {"previous_content": f"rotate {SECRET} tonight"})
        item = p._pending[-1]
        self.assertEqual(item["action"], "replace")
        self.assertNotIn(SECRET, item["previous"])
        self.assertEqual(item["previous"],
                         provider.scrub_mirror_text(f"rotate {SECRET} tonight"))


class QueueReliabilityTest(unittest.TestCase):
    """写队列：失败项有界重试，超限入隔离集合并放行后续事件。"""

    def test_bounded_retry_then_quarantine_and_order(self):
        p = _make_provider(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        applied = []

        def flaky(item):
            if item["text"] == "bad":
                raise RuntimeError(f"embedding down, key {SECRET}")
            applied.append(item["text"])

        p._apply_mirror = flaky
        p._pending.extend([
            {"action": "add", "text": "bad", "previous": "", "kind": "fact",
             "origin": "memory_tool", "session_id": None, "tool_name": None},
            {"action": "add", "text": "good-1", "previous": "", "kind": "fact",
             "origin": "memory_tool", "session_id": None, "tool_name": None},
            {"action": "add", "text": "good-2", "previous": "", "kind": "fact",
             "origin": "memory_tool", "session_id": None, "tool_name": None},
        ])
        self.assertEqual(p._mirror_retries, 3)
        # attempts 1..3: item goes back to the head and the pass stops (order preserved)
        for expected_attempts in (1, 2, 3):
            p._flush_pending(force=True)
            self.assertEqual(p._pending[0]["text"], "bad")
            self.assertEqual(p._pending[0]["_attempts"], expected_attempts)
            self.assertEqual(applied, [], "no later event may pass a still-retrying item")
        # attempt 4 > 3: quarantined, and the queue drains instead of being pinned
        p._flush_pending(force=True)
        self.assertEqual(applied, ["good-1", "good-2"])
        self.assertEqual(p._pending, [])
        self.assertEqual(p._stats_counters["mirror_quarantined"], 1)
        self.assertEqual(len(p._mirror_failures), 1)
        record = p._mirror_failures[0]
        self.assertEqual(record["attempts"], 4)
        self.assertIn("RuntimeError", record["reason"])
        self.assertNotIn(SECRET, json.dumps(record, ensure_ascii=False),
                         "failure record must not leak the configured api key")
        # persisted to the isolated sidecar file, never into the store
        with open(p._failure_path, "r", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["id"], record["id"])

    def test_retry_cap_is_env_configurable(self):
        os.environ["MINIMEM_MIRROR_MAX_RETRIES"] = "1"
        try:
            p = _make_provider(tempfile.mkdtemp(prefix="minimem-audit2026-"))
            self.assertEqual(p._mirror_retries, 1)
        finally:
            del os.environ["MINIMEM_MIRROR_MAX_RETRIES"]
        applied = []

        def flaky_once(item):
            if item["text"] == "bad":
                raise RuntimeError("boom")
            applied.append(item["text"])

        p._apply_mirror = flaky_once
        p._pending.append({"action": "add", "text": "bad", "previous": "", "kind": "fact",
                           "origin": "memory_tool", "session_id": None, "tool_name": None})
        p._flush_pending(force=True)          # attempt 1 -> requeue (<= cap 1)
        p._flush_pending(force=True)          # attempt 2 -> over cap -> quarantine, queue empties
        self.assertEqual(p._pending, [])
        self.assertEqual(p._stats_counters["mirror_quarantined"], 1)


class ExitFlushTest(unittest.TestCase):
    """退出路径：未落盘队列尽力 flush 到隔离文件，下次启动接回。"""

    def _item(self, text):
        return {"action": "add", "text": text, "previous": "", "kind": "fact",
                "origin": "memory_tool", "session_id": None, "tool_name": None}

    def test_persist_on_shutdown_and_restore(self):
        tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        p = _make_provider(tmp)

        def backend_down(item):
            raise RuntimeError("embedding backend down")

        # 后端不可用：shutdown 的 force flush 只会消耗第 1 次重试并放回队首，
        # 剩余项必须走 persist 落盘路径，而不是被丢掉。
        p._apply_mirror = backend_down
        p._pending.append(self._item("queued-never-applied"))
        p._embedder = None
        p.shutdown()
        self.assertTrue(Path(p._pending_path).exists(), "pending queue must be flushed at shutdown")
        with open(p._pending_path, "r", encoding="utf-8") as fh:
            raw_lines = [line.rstrip("\n") for line in fh if line.strip()]
            rows = [json.loads(line) for line in raw_lines]
        self.assertEqual([r["text"] for r in rows], ["queued-never-applied"])
        self.assertEqual(p._pending[0]["_puid"], provider._pending_line_uid(raw_lines[0]),
                         "the in-memory handle matches the on-disk row (ack key agreement)")
        # a fresh provider restores them without consuming the disk copy
        p2 = _make_provider(tmp)
        with self.assertRaises(KeyboardInterrupt):
            def interrupted(item):
                self.assertEqual(item["_attempts"], 1, "retry budget survives the round trip")
                raise KeyboardInterrupt

            p2._apply_mirror = interrupted
            p2._restore_pending()
            p2._flush_pending(force=True)
        self.assertTrue(Path(p._pending_path).exists(), "interrupted replay must not consume the file")
        p3 = _make_provider(tmp)
        p3._store = provider.Store(str(tmp / "test.db"))
        self.addCleanup(p3._store.close)
        p3._restore_pending()
        p3._flush_pending(force=True)
        self.assertIsNotNone(p3._store.find_by_text("queued-never-applied"))
        self.assertFalse(Path(p._pending_path).exists())
        # 重写语义：shutdown+atexit 双调用也只落一份快照，内存队列不因落盘而清空
        self.assertEqual([r["text"] for r in rows], ["queued-never-applied"])

    def test_failed_persist_keeps_the_in_memory_queue(self):
        tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        p = _make_provider(tmp)
        p._pending.append(self._item("retain on disk error"))
        target = Path(p._pending_path)
        target.mkdir()  # deterministic I/O failure on all platforms
        p._persist_pending()
        self.assertEqual([item["text"] for item in p._pending], ["retain on disk error"])
        target.rmdir()
        p._persist_pending()
        self.assertEqual([json.loads(line)["text"] for line in target.read_text().splitlines()],
                         ["retain on disk error"])

    def test_replace_without_embedding_stays_pending(self):
        tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        p = _make_provider(tmp)
        p._store = provider.Store(str(tmp / "test.db"))
        self.addCleanup(p._store.close)
        mem_id = p._store.add("original entry", "fact", b"\1", "mock-model", 1)
        p._pending.append(dict(self._item("replacement entry"), action="replace", previous="original entry"))
        p._persist_pending()
        p._pending.clear()
        p2 = _make_provider(tmp)
        p2._store = p._store
        p2._restore_pending()
        p._embed_document = lambda text: None
        p2._embed_document = lambda text: None
        p2._flush_pending(force=True)
        self.assertEqual(p._store.get(mem_id)["text"], "original entry")
        self.assertTrue(Path(p._pending_path).exists())
        p2._embed_document = lambda text: _FakeResult()
        p2._flush_pending(force=True)
        self.assertEqual(p._store.get(mem_id)["text"], "replacement entry")
        self.assertFalse(Path(p._pending_path).exists())

    def test_replay_after_db_commit_does_not_duplicate_add(self):
        tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        p = _make_provider(tmp)
        p._store = provider.Store(str(tmp / "test.db"))
        self.addCleanup(p._store.close)
        p._pending.append(self._item("one committed entry"))
        p._persist_pending()
        apply = p._apply_mirror

        def abort_after_commit(item):
            apply(item)
            raise KeyboardInterrupt

        p._apply_mirror = abort_after_commit
        with self.assertRaises(KeyboardInterrupt):
            p._flush_pending(force=True)
        p2 = _make_provider(tmp)
        p2._store = p._store
        p2._restore_pending()
        p2._flush_pending(force=True)
        self.assertEqual(p2._store.count(), 1)
        self.assertFalse(Path(p._pending_path).exists())

    def test_shutdown_full_path_persists_failing_item(self):
        # exercises the real shutdown() ordering: writer stop -> force flush -> persist
        tmp = Path(tempfile.mkdtemp(prefix="minimem-audit2026-"))
        p = _make_provider(tmp)

        def always_fail(item):
            raise RuntimeError("backend dead")

        p._apply_mirror = always_fail
        p._pending.append(self._item("still-queued"))
        p.shutdown()
        # one pass consumes one retry attempt; the item is persisted, not silently dropped
        self.assertEqual(p._stats_counters.get("mirror_quarantined", 0), 0)
        self.assertEqual([i["text"] for i in p._pending], ["still-queued"],
                         "the in-memory queue survives a failed persist (nothing lost)")
        with open(p._pending_path, "r", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual([r["text"] for r in rows], ["still-queued"])


class SidecarWorkerFlushTest(unittest.TestCase):
    """sidecar_worker.main() 退出路径尽力 flush（不发任何真实网络请求）。"""

    def _run_main(self, stdin_text, boom=False):
        out = io.StringIO()
        calls = {"flushes": 0}
        orig_out, orig_in, orig_loop = sys.stdout, sys.stdin, sidecar_worker._main_loop

        class CountingIO(io.StringIO):
            def flush(self_inner):
                calls["flushes"] += 1
                io.StringIO.flush(self_inner)

        buf = CountingIO()
        sys.stdout = buf
        sys.stdin = io.StringIO(stdin_text)
        if boom:
            def _raise():
                raise KeyboardInterrupt("killed mid-stream")
            sidecar_worker._main_loop = _raise
        try:
            if boom:
                with self.assertRaises(KeyboardInterrupt):
                    sidecar_worker.main()
            else:
                sidecar_worker.main()
            out.write(buf.getvalue())
            return out.getvalue(), calls["flushes"]
        finally:
            sys.stdout, sys.stdin, sidecar_worker._main_loop = orig_out, orig_in, orig_loop

    def test_response_line_is_flushed_and_exit_flushes_again(self):
        # unsupported backend -> deterministic error response, zero network
        req = json.dumps({"id": "r1", "op": "embed", "config": {"backend": "nope"},
                          "texts": ["hello"]}) + "\n"
        text, flushes = self._run_main(req)
        response = json.loads(text.strip())
        self.assertEqual(response["id"], "r1")
        self.assertFalse(response["ok"])
        self.assertIn("unsupported sidecar backend", response["error"])
        self.assertGreaterEqual(flushes, 2, "per-request flush + exit-path flush")

    def test_exit_path_flushes_even_when_loop_aborts(self):
        text, flushes = self._run_main("", boom=True)
        self.assertGreaterEqual(flushes, 1, "finally-flush must run on the abort path")


class V1BackupTest(unittest.TestCase):
    def test_backup_includes_committed_rows_in_pinned_wal(self):
        connect = sqlite3.connect
        with tempfile.TemporaryDirectory(prefix="minimem-v1-") as tmp:
            path = Path(tmp) / "v1.db"
            migrated = None
            writer = connect(path)
            reader = connect(path)
            try:
                writer.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
                    INSERT INTO meta VALUES ('schema_version', '1');
                    CREATE TABLE mem(id TEXT PRIMARY KEY, text TEXT, kind TEXT, imp REAL,
                        created TEXT, updated TEXT, source TEXT, vec BLOB, vec_model TEXT, vec_dim INTEGER);
                    PRAGMA wal_checkpoint(TRUNCATE);
                """)
                reader.execute("BEGIN")   # pins the WAL: a checkpoint cannot truncate now
                self.assertEqual(reader.execute("SELECT count(*) FROM mem").fetchone(), (0,))
                writer.execute("INSERT INTO mem (id, text) VALUES ('test', 'committed in WAL')")
                writer.commit()

                # The old file-copy backup with this reader pinned silently missed
                # the WAL-resident row; the consistency API must not.
                migrated = provider.Store(str(path))
                self.assertEqual(migrated.get_meta("schema_version"), "2")
                (backup,) = path.parent.glob("v1.db.v1-backup-*")
            finally:
                if migrated is not None:
                    migrated.close()
                reader.rollback()
                reader.close()
                writer.close()
            with contextlib.closing(connect(backup)) as snapshot:
                self.assertEqual(snapshot.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(snapshot.execute("SELECT v FROM meta").fetchone(), ("1",))
                self.assertEqual(snapshot.execute("SELECT text FROM mem").fetchall(),
                                 [("committed in WAL",)])
                snapshot.commit()


if __name__ == "__main__":
    unittest.main(verbosity=2)
