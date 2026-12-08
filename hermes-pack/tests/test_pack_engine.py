# -*- coding: utf-8 -*-
"""hermes-pack 回归测试（2026-11-29 审计）：隔离假树对照预演输出、ZIP 内容、清单。

只用 stdlib unittest（宿主 venv 无 pytest）。假树与输出 ZIP 全部写在 scratch
（默认 D:\\01-AI\\Hermes-Agent\\Data\\cache\\scratch，可用 HERMES_PACK_TEST_SCRATCH
覆盖），绝不碰真实 Data 内容。
"""
import io
import json
import os
import shutil
import sys
import sqlite3
import unittest
import uuid
import zipfile
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

# 插件目录直接进 sys.path：pack_engine 是独立模块（无包依赖）
_PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))
import pack_engine  # noqa: E402

SCRATCH = Path(os.environ.get("HERMES_PACK_TEST_SCRATCH")
               or r"D:\01-AI\Hermes-Agent\Data\cache\scratch")


def _mk(home: Path, rel: str, text: str = "x"):
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _args(home: Path, out: Path, **kw):
    a = SimpleNamespace(home=str(home), output=str(out), dry_run=False,
                        store=True, force=False,
                        no_default_excludes=False, include_secrets=False,
                        include_private=False,
                        exclude_file=None)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


class FakeHome(unittest.TestCase):
    """每个用例一棵全新假树：假记忆、假凭据、假可再生目录、普通件。"""

    def setUp(self):
        self.root = SCRATCH / f"hermes-pack-test-{uuid.uuid4().hex[:8]}"
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        # 假记忆（默认不排除——审计核心事实）
        _mk(self.home, "memories/MEMORY.md", "fake memory")
        _mk(self.home, "memories/USER.md", "fake user")
        # 假可再生环境（默认不排除）
        _mk(self.home, "environments/gateway-ui-qt/env.json", "{}")
        # 普通件
        _mk(self.home, "skills/demo/SKILL.md", "demo skill")
        _mk(self.home, "plugins/other/plugin.yaml", "name: other")
        _mk(self.home, "notes/keyboard.txt", "keyboard is not a key")
        # 假凭据/数据库（默认必须排除）
        _mk(self.home, ".env", "API_KEY=***")
        _mk(self.home, "auth.json", "{}")
        _mk(self.home, "config.yaml", "provider: fake")
        _mk(self.home, "state.db", "fake db")
        _mk(self.home, "state.db-wal", "fake wal")
        _mk(self.home, "cache/scratch_token.json", "cached")
        _mk(self.home, "cache/documents/native-inputs/test.jpg", "fake media")
        _mk(self.home, "profiles/demo/sessions/demo.jsonl", "fake profile")
        # 会话正文与尘封插件副本（2026-12-08 审计：默认必须排除）
        _mk(self.home, "sessions/sess-001.jsonl", '{"role":"user","content":"fake chat"}')
        _mk(self.home, "sessions/sessions.json", "{}")
        _mk(self.home, "plugins/custom-plugins/_archived-plugins-dont-use/oldplug/__init__.py", "# old")
        _mk(self.home, "plugins/custom-plugins/_backup/oldcopy/plugin.py", "# bak")
        _mk(self.home, "_attic/plugin-bak-20261102/x.py", "# attic")
        self.out = self.root / "out.zip"
        self.addCleanup(shutil.rmtree, self.root, True)

    def _run(self, **kw):
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = pack_engine.package_main(_args(self.home, self.out, **kw))
        finally:
            self._last_out = buf.getvalue()
        return rc, self._last_out


class TestDefaults(FakeHome):
    def test_dry_run_lists_items_and_sensitive(self):
        """预演输出：具体收录项清单 + 敏感命中告警（memories/、environments/、密钥字样）。"""
        rc, out = self._run(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.out.exists(), "dry-run 不得写任何文件")
        # 收录清单里要有具体条目，不只计数
        self.assertIn("+ memories/MEMORY.md", out)
        self.assertIn("+ environments/gateway-ui-qt/env.json", out)
        self.assertIn("+ skills/demo/SKILL.md", out)
        # 敏感告警：记忆/环境命中逐条列出
        self.assertIn("敏感命中告警", out)
        # keyboard 不是 key：单词边界不该把它列进告警（进全量清单是正常的）
        warn_block = out.split("预演收录清单")[0]
        self.assertNotIn("notes/keyboard.txt", warn_block)
        # 排除掉的敏感件不会出现在清单里
        self.assertNotIn("+ .env", out)
        self.assertNotIn("+ auth.json", out)
        self.assertNotIn("+ config.yaml", out)
        self.assertNotIn("+ state.db", out)

    def test_db_hint_via_negation_rules(self):
        """SQLite 旁车即使被 ! 规则放行，也不能出现在预演收录清单里。"""
        ex = self.root / "mine.txt"
        ex.write_text("!*.db\n!*.db-wal\n", encoding="utf-8")
        rc, out = self._run(dry_run=True, exclude_file=str(ex))
        self.assertEqual(rc, 0)
        self.assertIn("+ state.db", out)
        self.assertNotIn("+ state.db-wal", out)
        self.assertIn("一致性快照", out)

    def test_package_zip_and_manifest(self):
        """实际 ZIP 内容与清单：清单来自已成功写入条目，memories 进包、凭据不进。"""
        rc, out = self._run()
        self.assertEqual(rc, 0, out)
        self.assertIn("部分导出", out)
        for omitted in ("state.db", "profiles/", "媒体"):
            self.assertIn(omitted, out)
        self.assertTrue(self.out.exists())
        with zipfile.ZipFile(self.out) as zf:
            names = set(zf.namelist())
            self.assertIn("memories/MEMORY.md", names)
            self.assertIn("memories/USER.md", names)
            self.assertIn("environments/gateway-ui-qt/env.json", names)
            self.assertIn("skills/demo/SKILL.md", names)
            for secret in (".env", "auth.json", "config.yaml",
                           "state.db", "state.db-wal", "cache/scratch_token.json",
                           "cache/documents/native-inputs/test.jpg", "profiles/demo/sessions/demo.jsonl"):
                self.assertNotIn(secret, names, f"{secret} 不应进包")
            m = json.loads(zf.read("_hermes-pack-manifest.json").decode("utf-8"))
            # 清单=实写集合（含 manifest 自身以外的全部）
            self.assertEqual(set(m["entries"]), names - {"_hermes-pack-manifest.json"})
            self.assertEqual(m["file_count"], len(m["entries"]))
            self.assertEqual(m["missing_count"], 0)
            self.assertEqual(m["missing_sample"], [])

    def test_write_path_sensitive_warning(self):
        rc, out = self._run()
        self.assertIn("敏感命中告警", out)
        self.assertIn("memories/MEMORY.md", out)


class TestMissingExitCode(FakeHome):
    def test_unreadable_returns_4_and_manifest_excludes(self):
        """扫描期读失败（模拟占用/蒸发）：退出码非 0，清单不含缺项、missing_sample 含之。"""
        real_lstat = os.lstat

        def flaky_lstat(path, *a, **kw):
            if Path(str(path)).name == "SKILL.md":
                raise OSError(13, "Permission denied (simulated)")
            return real_lstat(path, *a, **kw)

        pack_engine.os.lstat = flaky_lstat
        try:
            rc, out = self._run()
        finally:
            pack_engine.os.lstat = real_lstat
        self.assertEqual(rc, 4)
        self.assertIn("[缺项] skills/demo/SKILL.md", out)
        self.assertTrue(self.out.exists(), "包本身应完整可解")
        with zipfile.ZipFile(self.out) as zf:
            names = set(zf.namelist())
            self.assertNotIn("skills/demo/SKILL.md", names)
            m = json.loads(zf.read("_hermes-pack-manifest.json").decode("utf-8"))
            self.assertIn("skills/demo/SKILL.md", m["missing_sample"])
            self.assertEqual(m["missing_count"], 1)
            self.assertNotIn("skills/demo/SKILL.md", m["entries"])
            self.assertEqual(m["file_count"], len(m["entries"]))

    def test_clean_run_still_zero(self):
        rc, out = self._run()
        self.assertEqual(rc, 0, out)


class TestSQLiteSnapshots(FakeHome):
    def test_wal_commit_is_in_standalone_snapshot(self):
        for rel in ("state.db", "plugins/demo/content.sqlite3", "plugins/demo/content.data"):
            with self.subTest(rel=rel):
                source = self.home / rel
                source.parent.mkdir(parents=True, exist_ok=True)
                source.unlink(missing_ok=True)
                Path(str(source) + "-wal").unlink(missing_ok=True)
                self.out = self.root / (source.name + ".zip")
                ex = _mk(self.root, "allowlist.txt", "!/state.db\n!*.db-wal\n!*.sqlite*\n" if rel == "state.db" else "!*.sqlite*\n")
                with closing(sqlite3.connect(source)) as writer:
                    self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                    writer.execute("PRAGMA wal_autocheckpoint=0")
                    writer.execute("CREATE TABLE demo (value)")
                    writer.commit()
                    writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    writer.execute("INSERT INTO demo VALUES ('committed'), ('kept')")
                    writer.commit()
                    writer.execute("INSERT INTO demo VALUES ('uncommitted')")
                    self.assertGreater(Path(str(source) + "-wal").stat().st_size, 0)
                    rc, out = self._run(exclude_file=str(ex))
                    self.assertEqual(rc, 0, out)
                    with zipfile.ZipFile(self.out) as zf:
                        self.assertIn(rel, zf.namelist())
                        for sidecar in ("-wal", "-shm", "-journal"):
                            self.assertNotIn(rel + sidecar, zf.namelist())
                        standalone = self.root / "restored" / source.name
                        standalone.parent.mkdir(exist_ok=True)
                        standalone.write_bytes(zf.read(rel))
                    with closing(sqlite3.connect(standalone)) as restored:
                        self.assertEqual(restored.execute("SELECT value FROM demo").fetchall(),
                                         [("committed",), ("kept",)])
                        self.assertEqual(restored.execute("PRAGMA journal_mode").fetchone(), ("delete",))

    def test_bad_database_is_reported_not_raw_copied(self):
        rc, out = self._run(include_secrets=True)
        self.assertEqual(rc, 4, out)
        self.assertIn("SQLite 快照失败", out)
        self.assertNotIn("[OK]", out)
        with zipfile.ZipFile(self.out) as zf:
            names = zf.namelist()
            self.assertNotIn("state.db", names)
            self.assertNotIn("state.db-wal", names)
            m = json.loads(zf.read("_hermes-pack-manifest.json"))
            self.assertEqual(m["missing_count"], 1)
            self.assertEqual(m["missing_sample"], ["state.db"])

    def test_existing_output_is_never_overwritten(self):
        self.out.write_bytes(b"user file")
        rc, out = self._run(include_secrets=True)
        self.assertEqual(rc, 2, out)
        self.assertEqual(self.out.read_bytes(), b"user file")


class TestSensitiveUnit(unittest.TestCase):
    def test_word_boundary(self):
        mem_env, keyword, dbs = pack_engine.sensitive_rels([
            "memories/MEMORY.md", "environments/a/b.json",
            "notes/keyboard.txt", "plugins/monkey/run.py",
            "config/api_token.json", "secrets/blob.txt", "vault/state.db",
        ])
        self.assertEqual(mem_env, ["memories/MEMORY.md", "environments/a/b.json"])
        self.assertIn("config/api_token.json", keyword)
        self.assertIn("secrets/blob.txt", keyword)
        self.assertNotIn("notes/keyboard.txt", keyword)
        self.assertNotIn("plugins/monkey/run.py", keyword)
        self.assertEqual(dbs, ["vault/state.db"])


class TestPrivateExclusions(FakeHome):
    """2026-12-08 审计：会话正文与尘封插件副本默认排除，--include-private 单独放行。"""

    DUSTY = ("plugins/custom-plugins/_archived-plugins-dont-use/oldplug/__init__.py",
             "plugins/custom-plugins/_backup/oldcopy/plugin.py",
             "_attic/plugin-bak-20261102/x.py")
    SESSIONS = ("sessions/sess-001.jsonl", "sessions/sessions.json")

    def test_default_excludes_sessions_and_dusty_copies(self):
        rc, out = self._run(dry_run=True)
        self.assertEqual(rc, 0)
        for rel in self.SESSIONS + self.DUSTY:
            self.assertNotIn(f"+ {rel}", out, f"{rel} 默认不得收录")
        rc, out = self._run()
        self.assertEqual(rc, 0, out)
        with zipfile.ZipFile(self.out) as zf:
            names = set(zf.namelist())
        for rel in self.SESSIONS + self.DUSTY:
            self.assertNotIn(rel, names, f"{rel} 默认不得进包")

    def test_include_private_restores_sessions_and_dusty_only(self):
        rc, out = self._run(include_private=True)
        self.assertEqual(rc, 0, out)
        with zipfile.ZipFile(self.out) as zf:
            names = set(zf.namelist())
        for rel in self.SESSIONS + self.DUSTY:
            self.assertIn(rel, names, f"--include-private 应放行 {rel}")
        # 密钥组不受 --include-private 影响，仍然排除
        for secret in (".env", "auth.json", "config.yaml", "state.db"):
            self.assertNotIn(secret, names)
        # 会话正文进包必须触发敏感告警
        self.assertIn("敏感命中告警", out)
        self.assertIn("sessions/sess-001.jsonl", out)

    def test_include_secrets_does_not_restore_private(self):
        rc, out = self._run(dry_run=True, include_secrets=True)
        self.assertEqual(rc, 0)
        self.assertIn("+ state.db", out)          # 密钥组放行
        for rel in self.SESSIONS + self.DUSTY:    # 私有组仍排除
            self.assertNotIn(f"+ {rel}", out)

    def test_private_and_secrets_flags_are_independent(self):
        rc, out = self._run(dry_run=True, include_private=True)
        self.assertEqual(rc, 0)
        self.assertNotIn("+ state.db", out)       # 只放私有，不放密钥
        self.assertIn("+ sessions/sess-001.jsonl", out)


class TestAtomicPublish(FakeHome):
    """未完成 ZIP 可见性：半途而废绝不占用最终名；写完+校验通过才原子落名。"""

    def _partials(self):
        return sorted(self.root.glob("out.zip.hpack-partial-*"))

    def test_success_leaves_no_partial_and_publishes_final(self):
        rc, out = self._run()
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.out.exists())
        self.assertEqual(self._partials(), [], "成功后不得残留 part 文件")
        with zipfile.ZipFile(self.out) as zf:
            self.assertIsNone(zf.testzip())

    def test_interrupt_never_leaves_zip_at_final_name(self):
        real_write_entry = pack_engine._write_entry
        calls = {"n": 0}

        def boom(zf, path, rel):
            calls["n"] += 1
            if calls["n"] == 3:
                raise KeyboardInterrupt
            return real_write_entry(zf, path, rel)

        pack_engine._write_entry = boom
        try:
            with self.assertRaises(KeyboardInterrupt):
                self._run()
        finally:
            pack_engine._write_entry = real_write_entry
        self.assertFalse(self.out.exists(), "中断后最终名不得出现半成品 zip")
        partials = self._partials()
        self.assertEqual(len(partials), 1, "未完成包应以可见 part 文件留存")
        self.assertIn(str(partials[0]), self._last_out or "")

    def test_publish_conflict_keeps_user_file_and_verified_partial(self):
        real_link = pack_engine.os.link

        def racing_link(src, dst):
            # 模拟扫描/写入窗口里别人抢落了同名包
            Path(dst).write_bytes(b"user file")
            return real_link(src, dst)

        pack_engine.os.link = racing_link
        try:
            rc, out = self._run()
        finally:
            pack_engine.os.link = real_link
        self.assertEqual(rc, 2)
        self.assertIn("拒绝覆盖", out)
        self.assertEqual(self.out.read_bytes(), b"user file")
        self.assertEqual(len(self._partials()), 1, "校验过的包应保留为 part 文件供改名")

    def test_corrupt_zip_fails_verification_and_is_not_published(self):
        real_verify = pack_engine._verify_zip
        pack_engine._verify_zip = lambda p: (False, "simulated CRC failure")
        try:
            rc, out = self._run()
        finally:
            pack_engine._verify_zip = real_verify
        self.assertEqual(rc, 4)
        self.assertFalse(self.out.exists(), "校验失败不得落名发布")
        self.assertIn("校验失败", out)
        self.assertEqual(len(self._partials()), 1, "坏包保留 part 供人工核对")

    def test_verify_zip_rejects_truncated_archive(self):
        with zipfile.ZipFile(self.root / "good.zip", "w") as zf:
            zf.writestr("a.txt", "hello")
            zf.writestr("_hermes-pack-manifest.json", "{}")
        ok, _ = pack_engine._verify_zip(self.root / "good.zip")
        self.assertTrue(ok)
        raw = (self.root / "good.zip").read_bytes()
        (self.root / "bad.zip").write_bytes(raw[: len(raw) // 2])
        ok, reason = pack_engine._verify_zip(self.root / "bad.zip")
        self.assertFalse(ok)
        self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
