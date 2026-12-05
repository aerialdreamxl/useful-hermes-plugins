# Audit2026 regression: delete/backup scope binding, dry_run zero-write, rotation fence.
# Run: python tests/test_sweep_audit2026.py <empty_scratch_home> (Hermes Python environment)
# 覆盖审计三大缺陷: ①导出集合==将删集合(压缩链+委派子会话级联, 漂移/置顶整笔拒绝)
# ②dry_run 一律零写入(含被动钩子) ③轮换只触达登记且验证过的自有文件, 宿主库永不触碰。
import json, os, sys, time
from pathlib import Path

def empty_scratch_home():
    if len(sys.argv) != 2:
        raise SystemExit("Pass an existing empty scratch directory; never use a live profile.")
    scratch = Path(sys.argv[1]).resolve()
    if not scratch.is_dir() or any(scratch.iterdir()):
        raise SystemExit("Scratch directory must exist and be empty.")
    return scratch


SCRATCH = empty_scratch_home()
os.environ["HERMES_HOME"] = str(SCRATCH)
(SCRATCH / "sessions").mkdir(parents=True, exist_ok=True)

import hermes_cli.lifecycle as lc
lc.invoke_hook = lambda hook, **kw: None  # probe: no real dispatch

PLUGIN_DIR = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, PLUGIN_DIR)
import importlib.util
spec = importlib.util.spec_from_file_location("sme_plugin", Path(PLUGIN_DIR) / "__init__.py",
                                             submodule_search_locations=[PLUGIN_DIR])
sme = importlib.util.module_from_spec(spec); spec.loader.exec_module(sme)

from persistence_assembly import open_persistence, profile_scope
from persistence.conversation.sessions import NewSession, SessionLineageKind
from persistence.conversation.messages import NewMessage

p = open_persistence(profile_scope(), eager=True)
now = time.time()
PASSED, FAILED = [], []

def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name)
    if not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False, default=str)
    print(f"[{'OK' if ok else 'FAIL'}] {name} {detail}")

def seed(sid, *, title=None, n_msgs=2, ended=True, pinned=False, source="tui",
         started_ago_days=1, parent=None, lineage_kind=None, end_reason="user_ended"):
    p.sessions.create(NewSession(session_id=sid, source=source, parent_session_id=parent,
                                 lineage_kind=lineage_kind or SessionLineageKind.NONE))
    if title:
        assert p.sessions.set_title(sid, title), f"title failed {sid}"
    for i in range(n_msgs):
        p.messages.append(sid, NewMessage.from_live(
            {"role": "user", "content": f"[USER] {sid} line {i}",
             "timestamp": now - started_ago_days * 86400 - i}))
        p.messages.append(sid, NewMessage.from_live(
            {"role": "assistant", "content": f"[ASSISTANT] reply about {sid}: decided X, TODO Y.",
             "timestamp": now - started_ago_days * 86400 - i + 30}))
    if ended:
        p.sessions.end(sid, end_reason)  # 首 end 生效: 压缩母会话须一步到位
    if pinned:
        p.sessions.set_pinned(sid, True)
    (SCRATCH / "sessions" / f"{sid}.jsonl").write_text(
        json.dumps({"role": "user", "content": f"transcript {sid}"}) + "\n", encoding="utf-8")

class FakeState:
    def __init__(self):
        self.data_dir = str(SCRATCH / "plugin-data" / "sme")
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)

class FakeCtx:
    def __init__(self, settings): self._s = dict(settings); self.state = FakeState()
    def get_config(self, key, default=None): return self._s.get(key, default)
    def register_hook(self, *a, **k): pass
    def register_idle_task(self, *a, **k): pass
    def register_tool(self, *a, **k): pass
    class _Llm:
        class _R:
            text = ""
        def complete(self, messages, **kw): return self._R()
    llm = _Llm()

def rows(archived=None):
    return {str(e.session.session_id): e for e in sme._iter_rows(p, archived=archived)}

def alive_all():
    return set(rows(archived=None)) | set(rows(archived=True))

def row_exists(sid):
    """listing 看不见委派子/压缩根: 物理行存在性用公开 get 判。"""
    return p.sessions.get(sid) is not None

BASE = {"dry_run": False, "idle_archive_days": -1, "keep_last_n": -1, "dust_days": -1,
        "reap_empty_enabled": False, "dust_ttl_days": -1, "dust_copy_transcript": False,
        "dust_reuse_summary": True, "restore_grace_days": 3, "exclude_platforms": ""}

files = sme._Files(FakeCtx(BASE))
dust_dir = Path(files.dust)

def forge_stamp(sid):
    aa = files.load("archived-at.json", {})
    aa[sid] = {"ts": now - 3 * 86400, "approx": False}
    files.save("archived-at.json", aa)

def ledger_rows(action=None):
    out = []
    try:
        for line in (files.root / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if action is None or r.get("action") == action:
                out.append(r)
    except (OSError, ValueError):
        pass
    return out

# ============================================================================
# A1: 导出集合==将删集合 —— 压缩链 + 委派子会话级联, 删除的每一行都在留底里
# root --(end_reason=compression)--> tip --(DELEGATE)--> dlv; 列表上只有 tip 是归档行
seed("a1-root", title="chain root", started_ago_days=30, end_reason="compression")
seed("a1-tip", title="chain tip", started_ago_days=2, parent="a1-root")
seed("a1-dlv", n_msgs=1, source="subagent", parent="a1-tip",
     lineage_kind=SessionLineageKind.DELEGATE)
p.sessions.set_archived("a1-tip", True)
forge_stamp("a1-tip")
out = sme.sweep(FakeCtx({**BASE, "dust_days": 1}))
alive = alive_all()
if sme._display_fenced(p):
    exp = json.loads((dust_dir / "a1-tip" / "export.json").read_text(encoding="utf-8"))
    dust_led = [r for r in ledger_rows("dust") if r.get("session_id") == "a1-tip"]
    removed = set(map(str, dust_led[-1]["removed"])) if dust_led else set()
    covered = set(exp.get("covered_ids") or [])
    exported_ids = {str((s.get("session") or {}).get("id")) for s in exp.get("segments") or []}
    check("A1 dusted", "dusted 1" in out, out)
    check("A1 chain+delegate rows gone", not any(row_exists(x) for x in ("a1-root", "a1-tip", "a1-dlv")))
    check("A1 removed ⊆ covered(留底)", bool(removed) and removed <= covered, [sorted(removed), sorted(covered)])
    check("A1 covered == exported segments", covered == exported_ids, sorted(covered ^ exported_ids))
    check("A1 delegate covered", {"a1-tip", "a1-root", "a1-dlv"} <= covered, sorted(covered))
    check("A1 transcripts purged", not any((SCRATCH / "sessions" / f"{x}.jsonl").exists()
                                           for x in ("a1-tip", "a1-root", "a1-dlv")))
    check("A1 ledger covered field", set(map(str, dust_led[-1].get("covered") or [])) == covered)

    # ============================================================================
    # A2: 资格状态在删除前复核 —— 备份落件后的复核窗口翻置顶 → 拒绝删除, 留底保留
    seed("a2-1", title="drift me", started_ago_days=40)
    p.sessions.set_archived("a2-1", True)
    forge_stamp("a2-1")
    orig_state = sme._session_state
    hits = {"n": 0}
    def patched(pp, s):
        st = orig_state(pp, s)
        if s == "a2-1" and st is not None:
            hits["n"] += 1
            if hits["n"] >= 2:      # 第2次起 = 备份之后的复核窗口: 模拟并发改了置顶
                st = dict(st, pinned=True)
        return st
    sme._session_state = patched
    try:
        out = sme.sweep(FakeCtx({**BASE, "dust_days": 1}))
    finally:
        sme._session_state = orig_state
    check("A2 drifted row NOT deleted", "a2-1" in rows(archived=True), out)
    check("A2 drift skip logged", any(r.get("session_id") == "a2-1" and "drifted" in str(r.get("detail"))
                                     for r in ledger_rows("skip")))
    check("A2 artifact kept", (dust_dir / "a2-1" / "export.json").exists())
    p.sessions.set_archived("a2-1", False)  # 清场: 后续轮次不再拿它做尘封候选

    # ============================================================================
    # A3: 删除闭包内有置顶成员 —— 整族不碰（委派子被置顶: 父链保留, 宁可不删）
    seed("a3-parent", title="keep fam", started_ago_days=50, end_reason="compression")
    seed("a3-tip", title="keep fam tip", started_ago_days=3, parent="a3-parent")
    seed("a3-dlv", source="subagent", parent="a3-tip",
         lineage_kind=SessionLineageKind.DELEGATE, pinned=True)
    p.sessions.set_archived("a3-tip", True)
    forge_stamp("a3-tip")
    out = sme.sweep(FakeCtx({**BASE, "dust_days": 1}))
    alive3 = alive_all()
    check("A3 whole lineage kept", all(row_exists(x) for x in ("a3-tip", "a3-parent", "a3-dlv")), out)
    check("A3 pinned-member skip logged",
          any(r.get("session_id") == "a3-tip" and "pinned/hidden" in str(r.get("detail"))
              for r in ledger_rows("skip")))
    p.sessions.set_archived("a3-tip", False)  # 清场

else:
    check("A1 host requires transactional eligibility before any delete", "expected_state" in out, out)
    check("A1 entire real SQLite cluster kept", all(row_exists(x) for x in ("a1-root", "a1-tip", "a1-dlv")))
    check("A1 no false backup and no transcript purge", not (dust_dir / "a1-tip").exists()
          and (SCRATCH / "sessions" / "a1-tip.jsonl").is_file())
    p.sessions.set_archived("a1-tip", False)

# ============================================================================
# B1: dry_run 零写入 —— sweep 与被动钩子都只许写 ledger 日志
seed("b-1", title="dry keep", started_ago_days=70)
seed("b-2", title="dry dust", started_ago_days=80)
p.sessions.set_archived("b-2", True)
forge_stamp("b-2")
seed("b-empty", n_msgs=0, title="dry empty")  # 有标题: 收割豁免, 不污染 D1 计数
before = {f.name for f in Path(files.root).iterdir()}
st_dry = {**BASE, "dry_run": True, "keep_last_n": 1, "dust_days": 1, "reap_empty_enabled": True,
          "dust_ttl_days": 1}
out = sme.sweep(FakeCtx(st_dry))
after = {f.name for f in Path(files.root).iterdir()}
check("B1 sweep wrote no state files", after <= before, sorted(after - before))
check("B1 no dust dirs for dry candidates", not (dust_dir / "b-2").exists())
check("B1 dust-index untouched by dry", "b-2" not in files.load("dust-index.json", {}))
check("B1 dry rows still alive", "b-2" in rows(archived=True) and "b-1" in rows(archived=False))
sme._CTX_HOLDER["ctx"] = FakeCtx(st_dry)
(SCRATCH / "sessions" / "b-pv.jsonl").write_text("{}", encoding="utf-8")
sme._on_session_delete(session_id="b-pv", reason="delete", deleted_ids=["b-pv"],
                       sessions_dir=str(SCRATCH / "sessions"))
check("B1 passive dry: no artifact dir", not (dust_dir / "b-pv").exists())
check("B1 passive dry: index untouched", "b-pv" not in files.load("dust-index.json", {}))
sme._on_session_delete(session_id="b-arch", reason="archive", deleted_ids=["b-arch"])
check("B1 passive archive dry: no stamp", "b-arch" not in files.load("archived-at.json", {}))
check("B1 dry ledger rows exist", any(r.get("dry_run") is True for r in ledger_rows()))
p.sessions.set_archived("b-2", False)  # 清场

# ============================================================================
# C1: 轮换收窄 —— 陌生文件在场整目录不碰; 越白名单登记名拒绝; 宿主库哨兵毫发无损
seed("c-1", title="rotate me", started_ago_days=60)
p.sessions.set_archived("c-1", True)
forge_stamp("c-1")
out = sme.sweep(FakeCtx({**BASE, "dust_days": 1}))
if not sme._display_fenced(p):
    check("C1 current host skips real deletion", row_exists("c-1") and "expected_state" in out, out)
    # Seed a fixture representing a prior successful dust, to test rotation independently.
    sme._ensure_dust_backup(p, files, "c-1", "fixture", False)
    sme._mark_status(files, "c-1", "dusted")
idx = files.load("dust-index.json", {})
check("C1 dusted for rotation", "c-1" in idx, out)
(dust_dir / "c-1" / "state.db").write_text("HOST-DB-LOOKALIKE", encoding="utf-8")  # 陌生文件
host_db = Path(files.root) / "state.db"
host_db.write_text("DO-NOT-TOUCH", encoding="utf-8")   # 宿主库哨兵（dust 之外）
idx["c-1"]["dusted_at"] = now - 10 * 86400             # 过期
idx["c-1"]["files"] = ["export.json", "summary.md"]
files.save("dust-index.json", idx)
# 注: dust_ttl_days 按 v0.5 语义搭其他策略的便车 (active 列表不含它), 用 keep_last_n 大额度触发轮次
out = sme.sweep(FakeCtx({**BASE, "dust_ttl_days": 1, "keep_last_n": 9999}))
check("C1 stranger dir kept whole", (dust_dir / "c-1" / "export.json").exists()
      and (dust_dir / "c-1" / "state.db").read_text(encoding="utf-8") == "HOST-DB-LOOKALIKE", out)
check("C1 stranger keeps registration", "c-1" in files.load("dust-index.json", {}))
check("C1 stranger skip logged", any(r.get("policy") == "rotate" for r in ledger_rows("skip")))
idx = files.load("dust-index.json", {})
idx["c-1"]["files"] = ["../../outside.json"]           # 越白名单登记名: 拒绝且不删
files.save("dust-index.json", idx)
out = sme.sweep(FakeCtx({**BASE, "dust_ttl_days": 1, "keep_last_n": 9999}))
check("C1 non-whitelist name refused", (dust_dir / "c-1").exists()
      and "c-1" in files.load("dust-index.json", {}), out)
(dust_dir / "c-1" / "state.db").unlink()               # 清掉陌生文件与坏登记 → 正常轮换
idx = files.load("dust-index.json", {})
idx["c-1"]["files"] = ["export.json", "summary.md"]
files.save("dust-index.json", idx)
out = sme.sweep(FakeCtx({**BASE, "dust_ttl_days": 1, "keep_last_n": 9999}))
check("C1 clean rotation removes dir", not (dust_dir / "c-1").exists()
      and "c-1" not in files.load("dust-index.json", {}), out)
check("C1 host sentinel untouched", host_db.read_text(encoding="utf-8") == "DO-NOT-TOUCH")

# ============================================================================
# D1: 收割路径也走留底闸门 —— 删了必有回执
seed("d-empty", n_msgs=0)
(SCRATCH / "sessions" / "d-empty.jsonl").write_text("{}", encoding="utf-8")
out = sme.sweep(FakeCtx({**BASE, "reap_empty_enabled": True}))
idx = files.load("dust-index.json", {})
alive = alive_all()
if sme._display_fenced(p):
    check("D1 empty reaped", "d-empty" not in alive and "reaped 1" in out, out)
    check("D1 titled empty spared", "b-empty" in alive)
    check("D1 reap left receipt", idx.get("d-empty", {}).get("reason") == "reap"
          and "d-empty" in (idx.get("d-empty", {}).get("covered_ids") or []))
    check("D1 reap artifact readable", json.loads((dust_dir / "d-empty" / "export.json")
          .read_text(encoding="utf-8"))["covered_ids"] == ["d-empty"])

    # ============================================================================
    # E1: 备份与删除之间混入新委派子 —— delete_targets 漂移 → 宿主 expected_ids 围栏整笔拒绝
    seed("e-2", title="fence race", started_ago_days=46)
    p.sessions.set_archived("e-2", True)
    forge_stamp("e-2")
    orig_state = sme._session_state
    calls = {"n": 0}
    def inject_after_backup(pp, s):
        st = orig_state(pp, s)
        if s == "e-2" and st is not None:
            calls["n"] += 1
            if calls["n"] == 2 and st.get("archived"):  # 复核窗口: 并发插入一个委派子
                seed("e-2-dlv", source="subagent", parent="e-2", n_msgs=1,
                     lineage_kind=SessionLineageKind.DELEGATE)
        return st
    sme._session_state = inject_after_backup
    try:
        out = sme.sweep(FakeCtx({**BASE, "dust_days": 1}))
    finally:
        sme._session_state = orig_state
    alive_e = alive_all()
    check("E1 racing delegate NOT deleted", row_exists("e-2-dlv"), sorted(alive_e))
    check("E1 drifted tip kept (fence held)", row_exists("e-2"))
    check("E1 dust count zero", "dusted 0" in out, out)
    check("E1 refusal logged", any(r.get("session_id") == "e-2"
                                  and ("refused" in str(r.get("detail")) or "partial" in str(r.get("detail")))
                                  for r in ledger_rows("skip")), out)
    check("E1 artifact kept for retry", (dust_dir / "e-2" / "export.json").exists())
    led_e = [r for r in ledger_rows("dust") if r.get("session_id") == "e-2"]
    check("E1 nothing recorded as removed", not any(r.get("removed") for r in led_e))
else:
    check("D1 empty row survives on the host without the state fence", "d-empty" in alive and "expected_state" in out, out)
    check("D1 titled empty still spared", "b-empty" in alive)
    check("D1 no false receipt or original transcript removal", "d-empty" not in idx
          and not (dust_dir / "d-empty").exists() and (SCRATCH / "sessions" / "d-empty.jsonl").is_file())

print(f"=== audit2026: {len(PASSED)} passed, {len(FAILED)} failed ===")
if FAILED:
    print("FAILED:", FAILED); sys.exit(1)
