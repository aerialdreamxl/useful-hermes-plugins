# Regression (remediation A1/A2/A3): 被动留底默认关 / 同代次内容绑定 / 部分失败不覆盖旧留底。
# 纯假宿主动词 + scratch 目录, 绝不 live SQLite / 不 monkeypatch 被测模块。
# A1: 被动删除留底默认关——新增 passive_backup_enabled 位 (默认 false), 关时钩子只记
#     ledger 不落盘; 显式打开才留底。
# A2: 比较用正文快照与实际删除提交同代次——留底 export 的正文与 expected_display
#     内容围栏必须出自同一代次读数; 导出后正文被改写 → 重绑或拒绝, 绝不拿旧代次
#     快照配新代次围栏去删。
# A3: 部分失败 (留底已落、DB 删除被拒) 不得覆盖旧留底——重试轮拒绝时旧 export.json
#     字节不变; 发布文件名等 ZIP/留底完整写出并校验后再定。
# Run: python -B tests/test_passive_dust.py
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

_PLUGIN_DIR = os.environ.get("SME_PLUGIN_DIR") or str(Path(__file__).resolve().parent.parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)
_spec = importlib.util.spec_from_file_location("sme_plugin", Path(_PLUGIN_DIR) / "__init__.py",
                                               submodule_search_locations=[_PLUGIN_DIR])
sme = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sme)

SCRATCH = Path(os.environ.get("SME_TEST_SCRATCH") or tempfile.gettempdir())


def wire(mid, sid, content):
    return {"id": mid, "session_id": sid, "role": "user", "content": content,
            "timestamp": 1.0, "observed": 0, "active": 1, "compacted": 0}


class FakeStore:
    """假宿主: 同一写事务内重算删除集, expected_ids/expected_display 不符整笔拒。"""

    def __init__(self):
        self.rows = {}
        self.msgs = {}
        self.children = {}
        self.deletes = []
        self.sessions = SimpleNamespace(get=self.get, delete_targets=self.delete_targets,
                                        delete=self.delete)
        self.maintenance = SimpleNamespace(export_session=self.export_session,
                                           export_session_lineage=self.export_session_lineage)

    def seed(self, sid, *, title=None, archived=True, pinned=False, hidden=False,
             source="tui", empty=False, parent=None, ended=True):
        self.rows[sid] = SimpleNamespace(session_id=sid, archived=archived, pinned=pinned,
                                         hidden=hidden, title=title, source=source,
                                         ended_at=1.0 if ended else None,
                                         message_count=0 if empty else 2)
        self.msgs[sid] = [] if empty else [wire(1, sid, "body of " + sid)]
        if parent:
            self.children.setdefault(parent, []).append(sid)

    def get(self, sid):
        return self.rows.get(sid)

    def closure(self, sid):
        ids, frontier, seen = {sid}, {sid}, set()
        while frontier - seen:
            nxt = set()
            for x in frontier - seen:
                nxt |= set(self.children.get(x, []))
            seen |= frontier
            ids |= nxt
            frontier = nxt
        return sorted(i for i in ids if i in self.rows)

    def delete_targets(self, sid):
        return self.closure(sid) if sid in self.rows else []

    def display(self, rid):
        return None if rid not in self.rows else [dict(m) for m in self.msgs[rid]]

    def delete(self, sid, *, media_root, refuse_guarded=True, expected_ids=None,
               expected_display=None, expected_state=None, include_compression_chain=False):
        targets = self.closure(sid)
        if expected_ids is not None and set(expected_ids) != set(targets):
            self.deletes.append({"sid": sid, "ok": False, "drift": "ids"})
            return ()
        exp = dict(expected_display or {})
        if set(exp) != set(targets):
            self.deletes.append({"sid": sid, "ok": False, "drift": "keys"})
            return ()
        for rid in targets:
            if self.display(rid) != exp[rid]:
                self.deletes.append({"sid": sid, "ok": False, "drift": "display"})
                return ()
        if expected_state != {rid: sme._session_state(self, rid) for rid in targets}:
            self.deletes.append({"sid": sid, "ok": False, "drift": "state"})
            return ()
        self.deletes.append({"sid": sid, "ok": True, "ids": sorted(targets)})
        for rid in targets:
            self.rows.pop(rid, None)
        self.children.pop(sid, None)
        return tuple(targets)

    def export_session(self, sid, **kw):
        if sid not in self.rows:
            return None
        return SimpleNamespace(
            session=SimpleNamespace(as_dict=lambda: dict(id=sid, title=self.rows[sid].title)),
            messages=[SimpleNamespace(as_wire_row=lambda m=m: dict(m)) for m in self.msgs[sid]])

    def export_session_lineage(self, sid, **kw):
        e = self.export_session(sid)
        if e is None:
            return None
        return SimpleNamespace(segments=[e], lineage_session_ids=[sid],
                               message_count=len(e.messages))


class Harness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sme-passive-", dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sd = self.root / "sessions"
        self.sd.mkdir()
        self._cfg = {}
        self.ctx = SimpleNamespace(state=SimpleNamespace(data_dir=str(self.root)),
                                   get_config=lambda k, d=None: self._cfg.get(k, d), llm=None)
        self._saved = sme._CTX_HOLDER.get("ctx")
        sme._CTX_HOLDER["ctx"] = self.ctx
        self.addCleanup(self._restore)
        self.files = sme._Files(self.ctx, self.sd)

    def _restore(self):
        if self._saved is None:
            sme._CTX_HOLDER.pop("ctx", None)
        else:
            sme._CTX_HOLDER["ctx"] = self._saved

    def idx(self):
        return self.files.load("dust-index.json", {})

    def export_bytes(self, sid):
        return (self.files.dust / sid / "export.json").read_bytes()


class TestPassiveDefaultOff(Harness):
    """A1: 被动删除留底默认关。"""

    def test_passive_dust_default_off(self):
        # 默认配置 (无 passive_backup_enabled 键) -> 钩子不落盘, 只记 ledger
        (self.sd / "pv-off.jsonl").write_text('{"x": 1}', encoding="utf-8")
        sme._on_session_delete(session_id="pv-off", reason="delete",
                               deleted_ids=["pv-off"], sessions_dir=str(self.sd))
        self.assertFalse((self.files.dust / "pv-off").exists(),
                         "默认关时被动留底不得落盘")
        self.assertNotIn("pv-off", self.idx())

    def test_passive_dust_explicit_on(self):
        # 显式打开 passive_backup_enabled -> 照常留底
        self._cfg["passive_backup_enabled"] = True
        (self.sd / "pv-on.jsonl").write_text('{"x": 1}', encoding="utf-8")
        sme._on_session_delete(session_id="pv-on", reason="delete",
                               deleted_ids=["pv-on"], sessions_dir=str(self.sd))
        self.assertTrue((self.files.dust / "pv-on" / "transcript.jsonl").exists())
        self.assertIn("pv-on", self.idx())

    def test_passive_setting_in_defaults(self):
        # 新开关必须进 _SETTINGS_DEFAULTS 且默认 False (面板可关)
        self.assertIn("passive_backup_enabled", sme._SETTINGS_DEFAULTS)
        self.assertIs(sme._SETTINGS_DEFAULTS["passive_backup_enabled"], False)


class TestSameGenerationBinding(Harness):
    """A2: 留底正文与内容围栏同代次。"""

    def test_export_content_matches_fence(self):
        # 正常路径: export.json 里保存的正文 == expected_display 围栏 (同代次)
        p = FakeStore()
        p.seed("sg1")
        (self.sd / "sg1.jsonl").write_text("{}", encoding="utf-8")
        bound = sme._ensure_dust_backup(p, self.files, "sg1", "auto", False,
                                        reuse_summary=False)
        self.assertIsNotNone(bound)
        exp = json.loads(self.export_bytes("sg1"))
        seg_msgs = exp["segments"][0]["messages"]
        self.assertEqual(exp["expected_display"]["sg1"], seg_msgs,
                         "留底正文与内容围栏必须同代次一致")

    def test_content_drift_after_export_rebinds_or_refuses(self):
        # 导出落件后、删除事务前正文被改写 -> 不得拿旧代次留底配新围栏去删;
        # 要么重绑现值, 要么拒绝。删除若发生, 事务收到的围栏必须等于留底正文。
        p = FakeStore()
        p.seed("sg2")
        (self.sd / "sg2.jsonl").write_text("{}", encoding="utf-8")
        orig = p.sessions.delete
        def racy(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                 expected_display=None, expected_state=None, include_compression_chain=False):
            if not p.deletes:
                p.msgs["sg2"] = [wire(9, "sg2", "mutated after export")]
            return orig(sid, media_root=media_root, refuse_guarded=refuse_guarded,
                        expected_ids=expected_ids, expected_display=expected_display,
                        expected_state=expected_state,
                        include_compression_chain=include_compression_chain)
        p.sessions.delete = racy
        removed, err = sme._dust_delete(p, self.files, "sg2", "mr",
                                        copy_transcript=False, reuse_summary=False)
        # 内容已漂 -> 必须拒绝 (旧代次留底不能配新代次正文删)
        self.assertFalse(removed, "正文漂移后不得删除")
        self.assertIn("sg2", p.rows)


class TestPartialFailureKeepsOldBackup(Harness):
    """A3: 部分失败不覆盖旧留底; 发布前完整校验。"""

    def test_refused_retry_does_not_clobber_old_export(self):
        # 第一轮: 留底落件 + 删除被拒 (retry)。第二轮重试再被拒 -> 旧 export 字节不变。
        p = FakeStore()
        p.seed("pf1")
        (self.sd / "pf1.jsonl").write_text("{}", encoding="utf-8")
        orig = p.sessions.delete
        def always_refuse(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                            expected_display=None, expected_state=None,
                            include_compression_chain=False):
            self.deletes_append = True
            p.deletes.append({"sid": sid, "ok": False, "drift": "display"})
            return ()
        p.sessions.delete = always_refuse
        removed1, err1 = sme._dust_delete(p, self.files, "pf1", "mr",
                                          copy_transcript=False, reuse_summary=False)
        self.assertFalse(removed1)
        self.assertTrue((self.files.dust / "pf1" / "export.json").exists())
        old_bytes = self.export_bytes("pf1")
        old_sha = hashlib.sha256(old_bytes).hexdigest()
        # 第二轮重试: 正文变了 (模拟并发写), 删除仍被拒
        p.msgs["pf1"] = [wire(7, "pf1", "changed between retries")]
        removed2, err2 = sme._dust_delete(p, self.files, "pf1", "mr",
                                          copy_transcript=False, reuse_summary=False)
        self.assertFalse(removed2)
        # 旧留底 (唯一已删内容的凭证) 不得被覆盖
        self.assertEqual(self.export_bytes("pf1"), old_bytes,
                         "部分失败重试不得覆盖旧留底")
        self.assertEqual(self.idx()["pf1"]["status"], "retry")

    def test_write_dust_verifies_before_publish(self):
        # 留底落件: export.json 完整写出并校验 (sha 与字节一致) 才返回凭证
        p = FakeStore()
        p.seed("pv1")
        (self.sd / "pv1.jsonl").write_text("{}", encoding="utf-8")
        bound = sme._ensure_dust_backup(p, self.files, "pv1", "auto", False,
                                        reuse_summary=False)
        self.assertIsNotNone(bound)
        receipt = bound[2]
        blob = self.export_bytes("pv1")
        self.assertEqual(receipt["sha256_of_export"], hashlib.sha256(blob).hexdigest(),
                         "凭证 sha 必须等于实际落盘字节")


if __name__ == "__main__":
    unittest.main(verbosity=2)