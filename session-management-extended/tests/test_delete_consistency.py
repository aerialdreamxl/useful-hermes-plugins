# Regression (remediation-9QJbLS D18): 删除/留底一致性。纯假宿主动词（绝不 live
# SQLite、不 monkeypatch 被测模块——观察/注竞全部落在假 store 自己的调用边界）+
# scratch 目录, 锁死:
# A. 删除事务双围栏 expected_ids+expected_display: 每笔实删绑定已保存内容;
#    宿主动词不吃 expected_display（inspect 签名探测）→ 自动删除整条拒绝, 不落假留底;
# B. 留底索引先登记（pending-delete）; 内容/资格/集簇漂移拒绝（retry）; 闭包成员
#    pin/hidden/excluded 整簇不碰; 部分删除保护: 只清实际 removed 的 transcript,
#    pending/retry 件禁止轮换;
# C. 缓存留底复用闸: v2 格式 + 逐 ID 现读内容全等 + 预览集一致 + 资格未变才复用,
#    任一过期全路重导;
# D. 空会话收割走同一带围栏事务（无围栏 delete_if_empty 零调用）, 候选核验
#    pin/hidden/标题/开放/独立单行簇;
# E. 用户留底: USER-KEEP 与非本插件/损坏 export.json 不被覆盖、不发起删除;
# F. 慢段 _dust_refresh_summary: 用户改过的 summary.md 不覆盖、不销账; 正常补全
#    同步 sha256_of_export;
# G. 被动钩子: 既有文件不覆盖（标 partial+skipped_existing）, 新留底正常登记,
#    archive 事件不写文件。
# Run: python tests/test_delete_consistency.py   (纯 stdlib, 无需宿主模块/网络)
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

SCRATCH = Path(os.environ.get("SME_TEST_SCRATCH") or r"D:\01-AI\Hermes-Agent\Data\cache\scratch")
DAY = 86400.0


def wire(mid, sid, content):
    return {"id": mid, "session_id": sid, "role": "user", "content": content,
            "timestamp": 1.0, "observed": 0, "active": 1, "compacted": 0}


class FakeStore:
    """假宿主, 语义对齐 v0.23.3 delete_session: 同一写事务内重算删除集,
    expected_ids 集合不符或 expected_display 逐 ID 内容不符 → 返回空 (整笔拒绝)。
    export_session(include_compacted=True) 的 wire 行 == 事务内 display 读数
    （与真宿主 delete-after-verified 的配对同款）。"""

    def __init__(self, fence_display=True):
        self.rows = {}
        self.msgs = {}
        self.children = {}      # parent -> [child sid]（委派级联）
        self.deletes = []       # 调用与裁决记录
        self.empty_calls = []   # delete_if_empty 调用记录（修复后必须恒空）
        self._fence_display = fence_display
        self.sessions = SimpleNamespace(get=self.get, delete_targets=self.delete_targets,
                                        delete=self.delete, delete_if_empty=self.delete_if_empty)
        self.maintenance = SimpleNamespace(export_session=self.export_session,
                                           export_session_lineage=self.export_session_lineage)

    def seed(self, sid, *, title=None, archived=True, pinned=False, hidden=False,
             source="tui", empty=False, parent=None, ended=True):
        self.rows[sid] = SimpleNamespace(session_id=sid, archived=archived, pinned=pinned,
                                         hidden=hidden, title=title, source=source,
                                         ended_at=1.0 if ended else None,
                                         message_count=0 if empty else 2)
        self.msgs[sid] = [] if empty else [wire(1, sid, f"body of {sid}")]
        if parent:
            self.children.setdefault(parent, []).append(sid)

    def flip(self, sid, **kw):  # 并发资格翻转（测试注竞用）
        for k, v in kw.items():
            setattr(self.rows[sid], k, v)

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

    # 宿主公开 delete 的现盘签名 (persistence/conversation/sessions.py:1030-1049)
    def delete(self, sid, *, media_root, refuse_guarded=True, expected_ids=None,
               expected_display=None, expected_state=None, include_compression_chain=False):
        assert refuse_guarded and not include_compression_chain
        if "race" in str(media_root):  # fixture 钩: 事务窗口内混入新委派子
            self.seed(sid + "-racechild", archived=False, source="subagent")
            self.children.setdefault(sid, []).append(sid + "-racechild")
        targets = self.closure(sid)
        if expected_ids is not None and set(expected_ids) != set(targets):
            self.deletes.append({"sid": sid, "ok": False, "drift": "ids"})
            return ()
        exp = dict(expected_display or {})
        if self._fence_display:
            if set(exp) != set(targets):
                self.deletes.append({"sid": sid, "ok": False, "drift": "keys"})
                return ()
            for rid in targets:
                if self.display(rid) != exp[rid]:
                    self.deletes.append({"sid": sid, "ok": False, "drift": "display"})
                    return ()
        elif exp:
            self.deletes.append({"sid": sid, "ok": False, "drift": "no-fence"})
            return ()
        if expected_state != {rid: sme._session_state(self, rid) for rid in targets}:
            self.deletes.append({"sid": sid, "ok": False, "drift": "state"})
            return ()
        self.deletes.append({"sid": sid, "ok": True, "ids": sorted(targets),
                             "display": sorted(exp)})
        for rid in targets:
            self.rows.pop(rid, None)
        for lst in self.children.values():
            if sid in lst:
                lst.remove(sid)
        self.children.pop(sid, None)
        return tuple(targets)

    def delete_if_empty(self, sid, *, media_root):
        self.empty_calls.append(sid)
        raise AssertionError("带围栏方案不得再调用无围栏的 delete_if_empty")

    def export_session(self, sid, **kw):
        if sid not in self.rows:
            return None
        return SimpleNamespace(
            session=SimpleNamespace(as_dict=lambda: dict(id=sid, title=self.rows[sid].title)),
            messages=[SimpleNamespace(as_wire_row=lambda m=m: dict(m))
                      for m in self.msgs[sid]])

    def export_session_lineage(self, sid, **kw):
        e = self.export_session(sid)
        if e is None:
            return None
        return SimpleNamespace(segments=[e], lineage_session_ids=[sid],
                               message_count=len(e.messages))


class UnfencedStore(FakeStore):
    """宿主退化: delete() 签名里没有 expected_display（旧版动词）——内容绑定不可能,
    插件的签名探测必须识破并拒绝一切自动删除。"""

    def __init__(self):
        super().__init__(fence_display=False)
        def delete_unfenced(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                            include_compression_chain=False):
            # 旧动词真被调起 = 签名探测没拦住; 让它直接删以证明「没拦住就会丢数据」
            self.deletes.append({"sid": sid, "ok": True, "unfenced": True})
            targets = self.closure(sid)
            for rid in targets:
                self.rows.pop(rid, None)
            return tuple(targets)
        self.sessions.delete = delete_unfenced


def cacheable_export(p, sid, *, version=None, display=None):
    rows = [dict(m) for m in p.msgs[sid]]
    return {
        "plugin": sme.PLUGIN_ID,
        "export_version": sme.EXPORT_VERSION if version is None else version,
        "requested_session_id": sid,
        "segments": [{"session": {"id": sid}, "messages": rows}],
        "lineage_session_ids": [sid],
        "covered_ids": [sid],
        "previews": {sid: [sid]},
        "expected_display": {sid: rows if display is None else display},
        "message_count": len(rows),
    }


class Harness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sme-delcons-", dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sd = self.root / "sessions"
        self.sd.mkdir()
        self._cfg = {}
        self.ctx = SimpleNamespace(state=SimpleNamespace(data_dir=str(self.root)),
                                   get_config=lambda k, d=None: self._cfg.get(k, d), llm=None)
        self._saved_ctx = sme._CTX_HOLDER.get("ctx")
        sme._CTX_HOLDER["ctx"] = self.ctx
        self.addCleanup(self._restore_ctx)
        self.files = sme._Files(self.ctx, self.sd)

    def _restore_ctx(self):
        if self._saved_ctx is None:
            sme._CTX_HOLDER.pop("ctx", None)
        else:
            sme._CTX_HOLDER["ctx"] = self._saved_ctx

    def seed_rows(self, *sids):
        for s in sids:
            (self.sd / f"{s}.jsonl").write_text(json.dumps({"role": "user"}), encoding="utf-8")

    def idx(self):
        return self.files.load("dust-index.json", {})

    def export_doc(self, sid):
        return json.loads((self.files.dust / sid / "export.json").read_text(encoding="utf-8"))

    def dust(self, p, sid, reason="auto"):
        return sme._dust_delete(p, self.files, sid, "mr", copy_transcript=False,
                                reuse_summary=False, reason=reason)

    def cache(self, p, sid, exp):
        d = self.files.dust / sid
        d.mkdir(parents=True)
        (d / "export.json").write_text(json.dumps(exp), encoding="utf-8")
        (d / "summary.md").write_text("# dust", encoding="utf-8")
        self.files.save("dust-index.json",
                        {sid: {"reason": "auto", "covered_ids": exp.get("covered_ids"),
                               "files": ["export.json", "summary.md"],
                               "state": sme._session_state(p, sid)}})


# ── A. 围栏能力裁定 + 事务绑定已保存内容 ────────────────────────────────────
class TestFenceCapability(Harness):
    def test_a1_delete_binds_saved_ids_and_display(self):
        p = FakeStore()
        p.seed("t1")
        self.seed_rows("t1")
        body = p.display("t1")  # 删除先行, 留底绑定内容须留档比对
        removed, err = self.dust(p, "t1")
        self.assertEqual(removed, ["t1"], err)
        self.assertTrue(p.deletes and p.deletes[0]["ok"])
        self.assertEqual(p.deletes[0]["display"], ["t1"])   # 事务真的收到内容围栏
        exp = self.export_doc("t1")
        self.assertEqual(sorted(exp["covered_ids"]), ["t1"])
        self.assertEqual(exp["expected_display"]["t1"], body)
        self.assertFalse(p.empty_calls)
        self.assertNotIn("t1", p.rows)
        self.assertFalse((self.sd / "t1.jsonl").exists())   # 实删才清 transcript
        self.assertEqual(self.idx()["t1"]["status"], "dusted")

    def test_a2_delegate_child_bound_without_own_lineage(self):
        p = FakeStore()
        p.seed("t2")
        p.seed("t2-dlv", archived=False, source="subagent", parent="t2")
        self.seed_rows("t2", "t2-dlv")
        removed, err = self.dust(p, "t2")
        self.assertEqual(set(removed or []), {"t2", "t2-dlv"}, err)
        exp = self.export_doc("t2")
        self.assertEqual(sorted(exp["expected_display"]), ["t2", "t2-dlv"])
        self.assertEqual(sorted(p.deletes[0]["display"]), ["t2", "t2-dlv"])
        self.assertFalse(any(x in p.rows for x in ("t2", "t2-dlv")))

    def test_a3_host_without_display_fence_refuses_all_writes(self):
        p = UnfencedStore()
        p.seed("t3")
        self.seed_rows("t3")
        removed, err = self.dust(p, "t3")
        self.assertFalse(removed)
        self.assertIn("host", err)
        self.assertFalse(self.files.dust.exists())   # 不落假留底
        self.assertEqual(self.idx(), {})             # 不登记
        self.assertEqual(p.deletes, [])              # 不发起删除
        self.assertEqual(p.empty_calls, [])
        self.assertIn("t3", p.rows)
        self.assertTrue((self.sd / "t3.jsonl").exists())

    def test_host_with_only_message_fence_refuses_both_automatic_paths(self):
        p = FakeStore()
        def content_only(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                         expected_display=None, include_compression_chain=False):
            self.fail("host without transactional eligibility must never be called")
        p.sessions.delete = content_only
        p.seed("dust-me")
        p.seed("reap-me", archived=False, empty=True)
        dusted, dust_reason = self.dust(p, "dust-me")
        reaped, reap_reason = sme._reap_delete(p, self.files, "reap-me", "", copy_transcript=False)
        self.assertFalse(dusted or reaped)
        self.assertIn("expected_state", dust_reason)
        self.assertIn("expected_state", reap_reason)
        self.assertFalse(self.files.dust.exists())

    def test_a6_kwargs_swallowing_verb_not_trusted_as_fenced(self):
        """动词用 **kwargs 吞参数 (签名里没有 expected_display): 宿主根本没承诺会
        核验内容——探测必须当它无围栏, 拒绝自动删除。"""
        p = FakeStore()
        orig_bound_delete = p.sessions.delete
        def loose(sid, **kw):
            return orig_bound_delete(sid, **{k: v for k, v in kw.items()
                                             if k != "expected_display"})
        p.sessions.delete = loose
        p.seed("t6")
        self.seed_rows("t6")
        removed, err = self.dust(p, "t6")
        self.assertFalse(removed)
        self.assertIn("host", err)
        self.assertIn("t6", p.rows)

    def test_a7_delete_receives_exact_saved_bytes(self):
        """事务收到的 expected_display 必须逐字节等于留底里保存的内容。"""
        p = FakeStore()
        p.seed("t7")
        self.seed_rows("t7")
        captured = {}
        orig = p.sessions.delete
        def spy(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                expected_display=None, expected_state=None, include_compression_chain=False):
            captured["expected_display"] = expected_display
            return orig(sid, media_root=media_root, refuse_guarded=refuse_guarded,
                        expected_ids=expected_ids, expected_display=expected_display, expected_state=expected_state,
                        include_compression_chain=include_compression_chain)
        p.sessions.delete = spy
        removed, err = self.dust(p, "t7")
        self.assertTrue(removed, err)
        exp = self.export_doc("t7")
        self.assertEqual(captured["expected_display"], exp["expected_display"])

    def test_a4_index_registration_precedes_delete_transaction(self):
        p = FakeStore()
        p.seed("t4")
        self.seed_rows("t4")
        seen = []
        orig = p.sessions.delete
        def spy(sid, *, media_root, refuse_guarded=True, expected_ids=None,  # noqa: ANN001
                expected_display=None, expected_state=None, include_compression_chain=False):
            # 观察点=假宿主边界: 进删除事务前留底索引必须已登记。
            # 签名显式铺开 (不能用 **kw): 插件靠 inspect.signature 探测围栏能力。
            seen.append(self.idx().get("t4", {}).get("status"))
            return orig(sid, media_root=media_root, refuse_guarded=refuse_guarded,
                        expected_ids=expected_ids, expected_display=expected_display, expected_state=expected_state,
                        include_compression_chain=include_compression_chain)
        p.sessions.delete = spy
        removed, err = self.dust(p, "t4")
        self.assertTrue(removed, err)
        self.assertEqual(seen, ["pending-delete"])

    def test_a5_stale_v1_cache_not_trusted_then_full_reexport(self):
        p = FakeStore()
        p.seed("t5")
        self.seed_rows("t5")
        old = cacheable_export(p, "t5", version=1)
        old.pop("expected_display")                  # 旧格式: 无内容绑定 → 不作数
        self.cache(p, "t5", old)
        body = p.display("t5")
        removed, err = self.dust(p, "t5")
        self.assertTrue(removed, err)
        self.assertEqual(self.export_doc("t5")["expected_display"]["t5"], body)
        self.assertEqual(self.idx()["t5"]["status"], "dusted")


# ── B. 漂移拒绝 + 部分删除保护 + 只清实际 removed ──────────────────────────
class TestDriftRefusal(Harness):
    def test_b1_content_drift_fenced_refused(self):
        p = FakeStore()
        p.seed("c1")
        self.seed_rows("c1")
        orig = p.sessions.delete
        def racy(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                expected_display=None, expected_state=None, include_compression_chain=False):
            # 事务窗口内的写者改了正文 → 内容围栏整笔拒 (显式签名保围栏可探测)
            if not p.deletes:
                p.msgs["c1"] = [wire(9, "c1", "mutated after backup")]
            return orig(sid, media_root=media_root, refuse_guarded=refuse_guarded,
                        expected_ids=expected_ids, expected_display=expected_display, expected_state=expected_state,
                        include_compression_chain=include_compression_chain)
        p.sessions.delete = racy
        removed, err = self.dust(p, "c1")
        self.assertFalse(removed)
        self.assertEqual(p.deletes[-1]["drift"], "display")
        self.assertIn("c1", p.rows)
        self.assertEqual(self.idx()["c1"]["status"], "retry")
        self.assertTrue((self.sd / "c1.jsonl").exists())

    def test_pin_change_at_transaction_boundary_refuses_delete(self):
        p = FakeStore()
        p.seed("pin-race")
        orig = p.sessions.delete
        def racy(sid, *, media_root, refuse_guarded=True, expected_ids=None,
                 expected_display=None, expected_state=None):
            p.flip(sid, pinned=True)
            return orig(sid, media_root=media_root, refuse_guarded=refuse_guarded,
                        expected_ids=expected_ids, expected_display=expected_display,
                        expected_state=expected_state)
        p.sessions.delete = racy
        removed, _ = self.dust(p, "pin-race")
        self.assertFalse(removed)
        self.assertEqual(p.deletes[-1]["drift"], "state")
        self.assertTrue(p.rows["pin-race"].pinned)

    def test_b2_seed_eligibility_flip_in_recheck_window_refused(self):
        p = FakeStore()
        p.seed("c2")
        self.seed_rows("c2")
        bound = sme._ensure_dust_backup(p, self.files, "c2", "auto", False,
                                        reuse_summary=False)
        self.assertIsNotNone(bound)
        p.flip("c2", archived=False)  # 留底落件后、事务前: 用户撤销归档
        removed, err = sme._execute_dust(p, self.files, "c2", bound, "mr")
        self.assertFalse(removed)
        self.assertIn("drift", err.lower())
        self.assertIn("c2", p.rows)
        self.assertEqual(self.idx()["c2"]["status"], "retry")
        self.assertEqual(p.deletes, [])               # 资格复核在事务之前
        self.assertTrue((self.sd / "c2.jsonl").exists())

    def test_b3_pinned_or_hidden_member_keeps_whole_cluster(self):
        for flag in ("pinned", "hidden"):
            with self.subTest(flag=flag):
                p = FakeStore()
                root, leaf = f"h-{flag}-root", f"h-{flag}-leaf"
                p.seed(root)
                p.seed(leaf, archived=False, parent=root, **{flag: True})
                self.seed_rows(root, leaf)
                removed, err = self.dust(p, root)
                self.assertFalse(removed)
                self.assertIn(flag, err.lower())
                self.assertEqual(p.deletes, [])        # 整族不碰: 零删除调用
                self.assertEqual(self.idx()[root]["status"], "retry")
                self.assertTrue(all(x in p.rows for x in (root, leaf)))
                self.assertTrue((self.sd / f"{root}.jsonl").exists())

    def test_b4_member_ghost_in_recheck_window_fenced_refused(self):
        p = FakeStore()
        p.seed("g1")
        p.seed("g1-dlv", archived=False, source="subagent", parent="g1")
        self.seed_rows("g1", "g1-dlv")
        bound = sme._ensure_dust_backup(p, self.files, "g1", "auto", False,
                                        reuse_summary=False)
        self.assertIsNotNone(bound)
        p.rows.pop("g1-dlv"); p.msgs.pop("g1-dlv")    # 成员被外部删走: 集簇漂移
        removed, err = sme._execute_dust(p, self.files, "g1", bound, "mr")
        self.assertFalse(removed)
        self.assertIn("g1", p.rows)
        self.assertEqual(self.idx()["g1"]["status"], "retry")

    def test_b5_excluded_platform_member_keeps_whole_cluster(self):
        p = FakeStore()
        p.seed("x1")
        p.seed("x1-cron", archived=False, source="cron", parent="x1")
        self.seed_rows("x1", "x1-cron")
        removed, err = sme._dust_delete(p, self.files, "x1", "mr", copy_transcript=False,
                                        reuse_summary=False, reason="auto",
                                        excluded={"cron"})
        self.assertFalse(removed)
        self.assertIn("cron", err)
        self.assertEqual(p.deletes, [])

    def test_b6_partial_progress_registers_and_rotation_protects(self):
        p = FakeStore()
        p.seed("m1")
        p.seed("m2")
        self.seed_rows("m1", "m2")
        display = {"m1": p.display("m1"), "m2": p.display("m2")}
        got = sme._fenced_delete(p, "m1", {"m1"}, "mr", display,
                                 {"m1": sme._session_state(p, "m1")})
        self.assertEqual(got, ["m1"])
        p.msgs["m2"] = [wire(8, "m2", "changed mid-closure")]
        got = sme._fenced_delete(p, "m2", {"m2"}, "mr", display,
                                 {"m2": sme._session_state(p, "m2")})
        self.assertEqual(got, [])
        self.assertIn("m2", p.rows)
        sme._purge_transcripts(self.files, ["m1"])     # 只清实际 removed
        self.assertFalse((self.sd / "m1.jsonl").exists())
        self.assertTrue((self.sd / "m2.jsonl").exists())
        # 部分删除: pending 登记受保护, 轮换不得整目录删
        self.cache(p, "m1", cacheable_export(p, "m1"))
        sme._mark_status(self.files, "m1", "pending-delete", removed=["m1"])
        why = sme._rotate_dust_dir(self.files, "m1", self.idx()["m1"])
        self.assertTrue(why)
        self.assertTrue((self.files.dust / "m1" / "export.json").exists())
        self.assertEqual(self.idx()["m1"]["removed_ids"], ["m1"])
        self.assertEqual(self.idx()["m1"]["status"], "pending-delete")


# ── C. 缓存留底复用闸 (旧缺陷: __init__ 缓存直接作数) ──────────────────────
class TestCacheReuseGate(Harness):
    def test_c1_valid_v2_cache_reused(self):
        p = FakeStore()
        p.seed("d1")
        self.seed_rows("d1")
        self.cache(p, "d1", cacheable_export(p, "d1"))
        bound = sme._ensure_dust_backup(p, self.files, "d1", "auto", False,
                                        reuse_summary=True)
        self.assertIsNotNone(bound)
        previews, covered, receipt = bound
        self.assertEqual(previews, {"d1": ["d1"]})
        self.assertEqual(receipt["display"], {"d1": p.display("d1")})  # 逐 ID 现读复核
        self.assertEqual(covered, {"d1"})
        self.assertEqual(self.idx()["d1"]["status"], "pending-delete")  # 复用也先登记

    def test_c2_cached_content_must_match_live(self):
        p = FakeStore()
        p.seed("d2")
        self.seed_rows("d2")
        self.cache(p, "d2", cacheable_export(p, "d2", display=[wire(1, "d2", "OLD")]))
        bound = sme._ensure_dust_backup(p, self.files, "d2", "auto", False,
                                        reuse_summary=True)
        self.assertIsNotNone(bound)   # 内容不符 → 不作数: 全路重绑现值
        self.assertEqual(bound[2]["display"], {"d2": p.display("d2")})
        self.assertEqual(self.export_doc("d2")["expected_display"]["d2"], p.display("d2"))

    def test_c3_cluster_drift_invalidates_cache(self):
        p = FakeStore()
        p.seed("d3")
        self.seed_rows("d3")
        self.cache(p, "d3", cacheable_export(p, "d3"))
        p.seed("d3-child", archived=False, source="subagent", parent="d3")  # 新委派子
        bound = sme._ensure_dust_backup(p, self.files, "d3", "auto", False,
                                        reuse_summary=True)
        self.assertIsNotNone(bound)
        self.assertIn("d3-child", bound[0]["d3"])        # 预览重算
        self.assertIn("d3-child", bound[2]["display"])   # 新成员也有内容绑定
        self.assertEqual(self.export_doc("d3")["expected_display"].get("d3-child"),
                         p.display("d3-child"))          # 留底文件已补齐新成员

    def test_c4_state_flip_invalidates_cache_and_executor_blocks_pinned(self):
        p = FakeStore()
        p.seed("d4")
        self.seed_rows("d4")
        self.cache(p, "d4", cacheable_export(p, "d4"))
        p.flip("d4", pinned=True)
        bound = sme._ensure_dust_backup(p, self.files, "d4", "auto", False,
                                        reuse_summary=True)
        self.assertIsNotNone(bound)      # 不走缓存捷径: 全路重导绑定现值
        self.assertEqual(bound[2]["display"], {"d4": p.display("d4")})
        # 但执行体必须拦下置顶件: 闭包成员闸整簇不碰
        removed, err = sme._execute_dust(p, self.files, "d4", bound, "mr")
        self.assertFalse(removed)
        self.assertIn("pinned", err.lower())
        self.assertEqual(p.deletes, [])


# ── D. 空会话收割: 同一带围栏事务 + 资格核验 ──────────────────────────────
class TestReap(Harness):
    def reap(self, p, sid, mr="mr"):
        return sme._reap_delete(p, self.files, sid, mr, copy_transcript=False)

    def test_d1_reap_uses_fenced_transaction(self):
        p = FakeStore()
        p.seed("z1", empty=True, archived=False)
        self.seed_rows("z1")
        removed, err = self.reap(p, "z1")
        self.assertTrue(removed, err)
        self.assertFalse(p.empty_calls)                     # 无围栏口零调用
        call = p.deletes[-1]
        self.assertTrue(call["ok"])
        self.assertEqual(call["ids"], ["z1"])
        self.assertEqual(call["display"], ["z1"])           # 空内容也逐 ID 绑定
        self.assertEqual(self.export_doc("z1")["expected_display"], {"z1": []})
        self.assertNotIn("z1", p.rows)
        self.assertEqual(self.idx()["z1"]["reason"], "reap")
        self.assertEqual(self.idx()["z1"]["status"], "dusted")

    def test_d2_pin_hidden_title_open_exempt(self):
        p = FakeStore()
        p.seed("z-pin", empty=True, archived=False, pinned=True)
        p.seed("z-hid", empty=True, archived=False, hidden=True)
        p.seed("z-title", empty=True, archived=False, title="t")
        p.seed("z-open", empty=True, archived=False, ended=False)
        self.seed_rows(*p.rows)
        for sid in ("z-pin", "z-hid", "z-title", "z-open"):
            removed, err = self.reap(p, sid)
            self.assertFalse(removed, (sid, err))
        self.assertEqual(p.deletes, [])
        self.assertEqual(p.empty_calls, [])
        self.assertEqual(self.idx(), {})

    def test_d3_children_exempt_via_preview_set(self):
        p = FakeStore()
        p.seed("z-parent", empty=True, archived=False)
        p.seed("z-kid", empty=True, archived=False, parent="z-parent")
        self.seed_rows("z-parent", "z-kid")
        removed, err = self.reap(p, "z-parent")
        self.assertFalse(removed)          # 预览 != {sid}: 不是独立空会话
        self.assertIn("z-parent", p.rows)
        self.assertEqual(p.deletes, [])

    def test_d4_racing_child_inside_txn_fenced_refused(self):
        p = FakeStore()
        p.seed("z2", empty=True, archived=False)
        self.seed_rows("z2")
        removed, err = self.reap(p, "z2", mr="mr-race")  # fixture: 事务内混入新子
        self.assertFalse(removed)
        self.assertEqual(p.deletes[-1]["drift"], "ids")
        self.assertIn("z2", p.rows)
        self.assertEqual(self.idx()["z2"]["status"], "retry")
        self.assertTrue((self.sd / "z2.jsonl").exists())


# ── E. 用户留底保护 ────────────────────────────────────────────────────────
class TestUserKeep(Harness):
    def test_e1_user_keep_blocks_delete(self):
        p = FakeStore()
        p.seed("k1")
        self.seed_rows("k1")
        d = self.files.dust / "k1"
        d.mkdir(parents=True)
        (d / "USER-KEEP").write_text("mine", encoding="utf-8")
        removed, err = self.dust(p, "k1")
        self.assertFalse(removed)
        self.assertIn("USER-KEEP", err)
        self.assertEqual(p.deletes, [])
        self.assertEqual(self.idx(), {})
        self.assertEqual((d / "USER-KEEP").read_text(encoding="utf-8"), "mine")
        why = sme._rotate_dust_dir(self.files, "k1",
                                   {"files": ["export.json", "summary.md", "USER-KEEP"]})
        self.assertTrue(why)          # USER-KEEP 不在白名单: 轮换同样拒绝
        self.assertTrue((d / "USER-KEEP").exists())

    def test_e2_corrupt_or_foreign_export_never_clobbered(self):
        for label, blob in (("corrupt", "{ broken"),
                            ("foreign", json.dumps({"plugin": "other-tool"}))):
            with self.subTest(label=label):
                p = FakeStore()
                sid = f"k2-{label}"
                p.seed(sid)
                self.seed_rows(sid)
                d = self.files.dust / sid
                d.mkdir(parents=True)
                (d / "export.json").write_text(blob, encoding="utf-8")
                (d / "summary.md").write_text("user notes", encoding="utf-8")
                removed, err = self.dust(p, sid)
                self.assertFalse(removed)
                self.assertEqual(p.deletes, [])
                self.assertEqual((d / "export.json").read_text(encoding="utf-8"), blob)
                self.assertEqual((d / "summary.md").read_text(encoding="utf-8"), "user notes")
                self.assertEqual(self.idx(), {})

    def test_e3_unreadable_dust_index_fail_closed(self):
        path = self.files.root / "dust-index.json"
        path.write_text("{ corrupt", encoding="utf-8")
        self.assertFalse(self.files.index_healthy())
        p = FakeStore()
        p.seed("k3")
        self.seed_rows("k3")
        removed, err = self.dust(p, "k3")
        self.assertFalse(removed)
        self.assertIn("index", err.lower())
        self.assertEqual(path.read_text(encoding="utf-8"), "{ corrupt")  # 绝不写回
        self.assertEqual(p.deletes, [])
        self.assertFalse(self.files.dust.exists())

    def test_e4_merge_save_keeps_inflight_registration(self):
        """sweep 收尾的合并写账: 开轮快照里没这条、过程里 _ensure_dust_backup 已
        落盘 pending-delete —— 收尾整表覆盖不得把它冲掉; 用户手工加的条目同样保留。"""
        p = FakeStore()
        p.seed("w1")
        self.seed_rows("w1")
        idx = self.idx()  # 手工条目: 账本里用户自己加的一条
        idx["w-user"] = {"reason": "user-note", "files": []}
        self.files.save("dust-index.json", idx)
        stale = dict(idx)                      # 开轮快照 (无 w1 的过程账)
        bound = sme._ensure_dust_backup(p, self.files, "w1", "auto", False,
                                        reuse_summary=False)   # 过程中直接写盘
        self.assertIsNotNone(bound)
        self.assertEqual(self.idx()["w1"]["status"], "pending-delete")
        sme._merge_save_index(self.files, stale, set())        # 模拟 sweep 收尾
        final = self.idx()
        self.assertEqual(final["w1"]["status"], "pending-delete")  # 过程账不被冲掉
        self.assertEqual(final["w-user"]["reason"], "user-note")   # 用户条目保留
        # gone 集: 轮换销账同步删磁盘
        sme._merge_save_index(self.files, final, {"w-user"})
        self.assertNotIn("w-user", self.idx())
        self.assertIn("w1", self.idx())


# ── F. 慢段 summary 写口 ───────────────────────────────────────────────────
class TestSummaryRefresh(Harness):
    def _fixture(self, head_marker):
        p = FakeStore()
        p.seed("s1")
        self.seed_rows("s1")
        self.assertTrue(self.dust(p, "s1")[0])
        doc = self.export_doc("s1")
        (self.files.dust / "s1" / "summary.md").write_text(head_marker, encoding="utf-8")
        idx = self.idx()
        idx["s1"]["summary_done"] = False
        idx["s1"]["sha256_of_export"] = "stale-hash"
        self.files.save("dust-index.json", idx)
        return doc

    def test_f1_plugin_placeholder_completed_with_hash_sync(self):
        doc = self._fixture("# 尘封会话 s1\n\n(待总结——慢段将补)\n")
        self.assertTrue(sme._dust_refresh_summary(self.files, "s1", doc, "真总结"))
        ent = self.idx()["s1"]
        self.assertTrue(ent["summary_done"])
        self.assertEqual(ent["sha256_of_export"],
                         hashlib.sha256((self.files.dust / "s1" / "export.json")
                                         .read_bytes()).hexdigest())  # hash 同步
        self.assertIn("真总结", (self.files.dust / "s1" / "summary.md").read_text(encoding="utf-8"))

    def test_f2_user_edited_summary_never_overwritten(self):
        doc = self._fixture("# 我的会话笔记\n\n用户自己写的\n")
        self.assertFalse(sme._dust_refresh_summary(self.files, "s1", doc, "慢段总结"))
        self.assertEqual((self.files.dust / "s1" / "summary.md").read_text(encoding="utf-8"),
                         "# 我的会话笔记\n\n用户自己写的\n")
        self.assertFalse(self.idx()["s1"]["summary_done"])  # 不销账, 保留待办=明账
        self.assertEqual(self.idx()["s1"]["sha256_of_export"], "stale-hash")  # 不动账


# ── G. 被动钩子 ────────────────────────────────────────────────────────────
class TestPassiveHook(Harness):
    def setUp(self):
        super().setUp()
        # A1 行为反转: 被动留底默认关。本组测的是"打开后"的留底语义, 显式启用。
        self._cfg["passive_backup_enabled"] = True

    def test_g1_existing_user_files_kept_flagged_partial(self):
        d = self.files.dust / "h1"
        d.mkdir(parents=True)
        (d / "summary.md").write_text("user summary", encoding="utf-8")
        (self.sd / "h1.jsonl").write_text("{}", encoding="utf-8")
        sme._on_session_delete(session_id="h1", reason="delete", deleted_ids=["h1"],
                               sessions_dir=str(self.sd))
        self.assertEqual((d / "summary.md").read_text(encoding="utf-8"), "user summary")
        ent = self.idx().get("h1")
        self.assertTrue(ent and ent.get("partial"), ent)
        self.assertIn("summary.md", ent.get("skipped_existing") or [])
        self.assertTrue((d / "transcript.jsonl").exists())  # 缺的照补

    def test_g2_fresh_rescue_writes_and_registers(self):
        (self.sd / "h2.jsonl").write_text("{\"x\": 1}", encoding="utf-8")
        sme._on_session_delete(session_id="h2", reason="delete", deleted_ids=["h2"],
                               sessions_dir=str(self.sd))
        ent = self.idx().get("h2")
        self.assertTrue(ent and not ent.get("partial"), ent)
        self.assertTrue((self.files.dust / "h2" / "transcript.jsonl").exists())
        self.assertTrue((self.files.dust / "h2" / "summary.md").exists())

    def test_g3_empty_session_still_rescued(self):
        (self.sd / "h3.jsonl").write_text("{}", encoding="utf-8")
        sme._on_session_delete(session_id="h3", reason="delete", deleted_ids=["h3"],
                               sessions_dir=str(self.sd))
        self.assertTrue((self.files.dust / "h3" / "transcript.jsonl").exists())

    def test_g4_archive_reason_never_touches_files(self):
        d = self.files.dust / "h4"
        d.mkdir(parents=True)
        (d / "summary.md").write_text("mine", encoding="utf-8")
        sme._on_session_delete(session_id="h4", reason="archive", deleted_ids=["h4"],
                               sessions_dir=str(self.sd))
        self.assertIn("h4", self.files.load("archived-at.json", {}))
        self.assertEqual((d / "summary.md").read_text(encoding="utf-8"), "mine")
        self.assertEqual(self.idx(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
