# Regression: session-management-extended sweep against a scratch-HOME store.
# Run: python tests/test_sweep.py <empty_scratch_home> (Hermes Python environment)
import json, os, sys, time, types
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
import importlib
sme = importlib.import_module("__init__") if "__init__" in sys.modules else None
import importlib.util
spec = importlib.util.spec_from_file_location("sme_plugin", Path(PLUGIN_DIR) / "__init__.py",
                                             submodule_search_locations=[PLUGIN_DIR])
sme = importlib.util.module_from_spec(spec); spec.loader.exec_module(sme)

from persistence_assembly import open_persistence, profile_scope
from persistence.conversation.sessions import NewSession, SessionOrder, SessionQuery, SessionWindow
from persistence.conversation.messages import NewMessage

p = open_persistence(profile_scope(), eager=True)
now = time.time()
PASSED, FAILED = [], []

def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name)
    print(f"[{'OK' if ok else 'FAIL'}] {name} {detail}")

def seed(sid, *, title=None, n_msgs=2, ended=True, pinned=False, source="tui",
         started_ago_days=1, msg_ago_days=None, compressed_summary=None):
    p.sessions.create(NewSession(session_id=sid, source=source))
    if title:
        assert p.sessions.set_title(sid, title), f"title failed {sid}"
    ago = msg_ago_days if msg_ago_days is not None else started_ago_days
    for i in range(n_msgs):
        p.messages.append(sid, NewMessage.from_live(
            {"role": "user", "content": f"[USER] {sid} line {i}", "timestamp": now - ago * 86400 - i}))
        p.messages.append(sid, NewMessage.from_live(
            {"role": "assistant", "content": f"[ASSISTANT] reply {i} about {sid}: decided to split parser into two passes, TODO migrate cache.", "timestamp": now - ago * 86400 - i + 30}))
    if compressed_summary is not None:
        p.messages.append(sid, NewMessage.from_live(
            {"role": "assistant", "content": compressed_summary, "timestamp": now - 10,
             "_compressed_summary": True}))
    if ended:
        p.sessions.end(sid, "user_ended")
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
        class _R:  # text="" -> _llm_summary returns None -> stays pending (retry lane)
            text = ""
        def complete(self, messages, **kw): return self._R()
    llm = _Llm()

def rows(archived=None):
    return {str(e.session.session_id): e for e in sme._iter_rows(p, archived=archived)}

BASE = {"dry_run": False, "idle_archive_days": -1, "keep_last_n": -1, "dust_days": -1,
        "reap_empty_enabled": False, "dust_ttl_days": -1, "dust_copy_transcript": False,
        "dust_reuse_summary": True, "restore_grace_days": 3, "exclude_platforms": ""}

# ---- T1: no policy ----
out = sme.sweep(FakeCtx(BASE))
check("T1 no policy", out == "no policy enabled", out)

# ---- T2: keep_last_n archives oldest ended, caps quota; pinned+open spared ----
for i in range(6):
    seed(f"k-{i}", title=f"keep {i}", started_ago_days=10 + i)
seed("k-open", title="still open", ended=False, started_ago_days=40)
seed("k-pin", title="pinned old", started_ago_days=45, pinned=True)
st = {**BASE, "keep_last_n": 3}
out = sme.sweep(FakeCtx(st))
arch = set(rows(archived=True))
check("T2 keep_last_n count", out and "archived 0+3" in out, out)
check("T2 archived set", arch == {"k-5", "k-4", "k-3"}, arch)
check("T2 open spared", "k-open" not in arch and "k-open" in rows(archived=False))
check("T2 pinned spared", "k-pin" not in arch)

# ---- T3: dust never fires without exact archive stamp — fresh install observes, no delete ----
st = {**BASE, "keep_last_n": 2, "dust_days": 1, "dust_reuse_summary": True}
ctx = FakeCtx(st)
out = sme.sweep(ctx)  # this pass records archived-at (approx for the 2 we missed? no—T2 archived via plugin path? no ctx) 
arch2 = set(rows(archived=True))
# k-3/k-4/k-5 were archived by T2's plugin set_archived with its own ledger... that ctx is gone; fresh observation marks approx
check("T3 zero dusted (approx gate)", "dusted 0" in out, out)
dust_dir = Path(SCRATCH) / "plugin-data" / "sme" / "dust"
check("T3 no dust dirs yet", not any(dust_dir.glob("k-*")) if dust_dir.exists() else True)

# ---- T4: forge exact stamps older than threshold -> dust with reuse summary, fence kept ----
files = sme._Files(FakeCtx(st))
aa = files.load("archived-at.json", {})
for sid in ("k-4", "k-5"):
    aa[sid] = {"ts": now - 2 * 86400, "approx": False}
files.save("archived-at.json", aa)
out = sme.sweep(FakeCtx(st))
if sme._display_fenced(p):
    check("T4 dusted 2", "dusted 2" in out, out)
    check("T4 row gone", "k-5" not in rows(archived=True) and "k-4" not in rows(archived=True))
    d5 = dust_dir / "k-5"
    exp = json.loads((d5 / "export.json").read_text(encoding="utf-8"))
    check("T4 export.json lineage", exp["requested_session_id"] == "k-5" and exp["message_count"] >= 2)
    summ = (d5 / "summary.md").read_text(encoding="utf-8")
    check("T4 summary reuse marker", "待总结" in summ, "no compressed summary exists -> pending")
    idx = files.load("dust-index.json", {})
    check("T4 dust-index entries", "k-5" in idx and idx["k-5"]["summary_done"] is False)
    check("T4 transcripts purged", not (SCRATCH / "sessions" / "k-5.jsonl").exists())
else:
    check("T4 exact age still cannot bypass missing transactional eligibility", "expected_state" in out, out)
    check("T4 archived rows preserved", {"k-4", "k-5"} <= set(rows(archived=True)))
    check("T4 no automatic artifact or transcript purge", not (dust_dir / "k-5").exists()
          and (SCRATCH / "sessions" / "k-5.jsonl").is_file())
    # Seed a pre-existing plugin artifact to exercise readback and rotation independently.
    sme._ensure_dust_backup(p, files, "k-5", "fixture", True)
    sme._mark_status(files, "k-5", "dusted")
check("T4 non-dust untouched", "k-3" in rows(archived=True))

# ---- T5: restore resets: un-archive a survivor's neighbor, grace keeps it out of archive ----
p.sessions.set_archived("k-open", True)   # pretend manual: then restore
p.sessions.set_archived("k-open", False)
files2 = sme._Files(FakeCtx(st))
aa2 = files2.load("archived-at.json", {})
aa2["k-0"] = {"ts": now, "approx": False}  # k-0 archived long ago? forge then restore below
files2.save("archived-at.json", aa2)
p.sessions.set_archived("k-0", True)
p.sessions.set_archived("k-0", False)  # observation: gone from archived -> restored ledger
out = sme.sweep(FakeCtx(st))
check("T5 restored not re-archived", "k-0" not in rows(archived=True), out)
rest = files2.load("restored.json", {})
check("T5 restored ledger", "k-0" in rest and "k-1" not in rest or "k-0" in rest, rest)

# ---- T6: dry_run zero writes ----
seed("d-1", title="dry", started_ago_days=60)
seed("d-2", title="dry2", started_ago_days=61)
st_dry = {**BASE, "keep_last_n": 1, "dust_days": 1, "dry_run": True}
before = {str(e.session.session_id) for e in sme._iter_rows(p, archived=None)}
out = sme.sweep(FakeCtx(st_dry))
after = {str(e.session.session_id) for e in sme._iter_rows(p, archived=None)}
check("T6 dry zero writes", before == after and "dry-run" in out, out)

# ---- T7: reap empty skips pinned/titled/open, deletes plain empty ----
seed("e-plain", n_msgs=0, title=None)
seed("e-titled", n_msgs=0, title="has title")
seed("e-open", n_msgs=0, ended=False)
seed("e-pin", n_msgs=0, title=None, pinned=True)
st_reap = {**BASE, "reap_empty_enabled": True}
out = sme.sweep(FakeCtx(st_reap))
alive = set(rows(archived=None)) | set(rows(archived=True))
if sme._display_fenced(p):
    check("T7 plain empty reaped", "e-plain" not in alive, out)
else:
    check("T7 healthy empty row preserved without transactional eligibility", "e-plain" in alive and "expected_state" in out, out)
check("T7 titled/open/pinned spared", {"e-titled", "e-open", "e-pin"} <= alive)

# ---- T8: passive lane: hook copies transcript into dust ----
# A1 行为反转: 被动留底默认关, 本例测"打开后"语义, 显式启用 passive_backup_enabled。
seed("pv-1", title="passive", started_ago_days=5)
fctx = FakeCtx({**st, "passive_backup_enabled": True})
sme._CTX_HOLDER["ctx"] = fctx
sme._on_session_delete(session_id="pv-1", reason="delete", deleted_ids=["pv-1"],
                       sessions_dir=str(SCRATCH / "sessions"))
d = dust_dir / "pv-1"
check("T8 passive transcript kept", (d / "transcript.jsonl").exists())
check("T8 passive summary placeholder", (d / "summary.md").exists() and
      "passive" in json.dumps(sme._dust_index(fctx).get("pv-1", {}), ensure_ascii=False))

# ---- T9: tools ----
r = json.loads(sme._tool_dust_list({"query": "pv"}, ))
check("T9 dust_list query", r["count"] >= 1 and r["items"][0]["session_id"] == "pv-1", r)
r = json.loads(sme._tool_dust_summary({"session_id": "k-5"}))
check("T9 dust_summary", "尘封会话" in r.get("summary_md", ""))
r = json.loads(sme._tool_dust_content({"session_id": "k-5", "limit": 2}))
check("T9 dust_content paging", r["total"] >= 4 and len(r["items"]) == 2 and r["has_more"])
r = json.loads(sme._tool_dust_content({"session_id": "../evil"}))
check("T9 id fence rejects traversal", "error" in r)

# ---- T10: D7 rotation touches only registered dirs ----
st_rot = {**BASE, "dust_ttl_days": 1, "keep_last_n": 2}
(dust_dir / "stranger").mkdir(exist_ok=True)
(dust_dir / "stranger" / "keep.txt").write_text("mine", encoding="utf-8")
f10 = FakeCtx(st_rot)
files10 = sme._Files(f10)
idx10 = files10.load("dust-index.json", {})
idx10["k-5"]["dusted_at"] = now - 2 * 86400
files10.save("dust-index.json", idx10)
out = sme.sweep(f10)
check("T10 registered dust rotated", not (dust_dir / "k-5").exists(), out)
check("T10 stranger untouched", (dust_dir / "stranger" / "keep.txt").exists())

# ---- T11: reuse compressed summary -> dust with summary_done=True, LLM untouched ----
seed("rs-1", title="reuse", started_ago_days=40, compressed_summary="COMPRESSION REUSE MARKER: decided X, TODO Y")
p.sessions.set_archived("rs-1", True)
f11 = FakeCtx({**BASE, "dust_days": 1})
files11 = sme._Files(f11)
aa11 = files11.load("archived-at.json", {})
aa11["rs-1"] = {"ts": now - 5 * 86400, "approx": False}
files11.save("archived-at.json", aa11)
out = sme.sweep(f11)
if not sme._display_fenced(p):
    check("T11 no automatic delete on current host", "expected_state" in out and "rs-1" in rows(archived=True), out)
    sme._ensure_dust_backup(p, files11, "rs-1", "fixture", True)
idx11 = files11.load("dust-index.json", {})
s11 = (dust_dir / "rs-1" / "summary.md").read_text(encoding="utf-8")
check("T11 dusted with reuse", ("dusted 1" in out or not sme._display_fenced(p)) and idx11.get("rs-1", {}).get("summary_done") is True, out)
check("T11 summary text reused", "COMPRESSION REUSE MARKER" in s11)

# ---- T12: open sessions do not eat the keep_last_n quota ----
seed("q-open1", title="open A", ended=False, started_ago_days=1)
seed("q-open2", title="open B", ended=False, started_ago_days=2)
for i in range(4):
    seed(f"q-{i}", title=f"closed {i}", started_ago_days=30 + i)
out = sme.sweep(FakeCtx({**BASE, "keep_last_n": 3}))
arch12 = set(rows(archived=True))
check("T12 quota counts ended only", {"q-3", "q-2"} <= arch12 and not ({"q-open1", "q-open2"} & arch12), out)

print(f"=== {len(PASSED)} passed, {len(FAILED)} failed ===")
if FAILED:
    print("FAILED:", FAILED); sys.exit(1)
