# -*- coding: utf-8 -*-
"""Regression tests for the dshsim editor/store fixes (standalone, no pytest).

Covers:
* F13 — the editor pre-check must read content through the host ``read_file``
  (a host guard/denial must win; a local file must never be opened directly).
* F14 — a stored takeover older than ``state.SESSION_TTL_DAYS`` is dropped at
  load and skipped by ``hydrate``.
* N35 — a GBK/ANSI file reports "not valid UTF-8" instead of "not a regular
  file or directory".
* N36 — concurrent ``state.add`` from several processes never loses an entry
  and never leaves an invalid JSON store.
* A1 — injection grants each capability separately (单项授权不连带) and refuses
  an unknown/empty live tool surface outright (未知工具列表拒绝注入).
* A2 — a failed persistence write is reported as a failure, never as success;
  an opted-out or expired takeover is never revived after a restart
  (active-tombstone + validity check on every recovery path).
* A3 — the local directory scan in the editor entry refuses NT-namespace and
  protected paths (宿主读守卫未覆盖的自实现路径在插件入口显式拒绝).

Two modes:
    python tests/test_fixes.py              # fake-host unit tests (no Hermes)
    <hermes venv python> tests/test_fixes.py --host
                                            # same tests + real host read_file
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.dirname(PLUGIN_ROOT))

_PKG = os.path.basename(PLUGIN_ROOT)
translate = importlib.import_module("%s.dsh_modes.translate" % _PKG)
state = importlib.import_module("%s.dsh_modes.state" % _PKG)
registry = importlib.import_module("%s.dsh_modes.registry" % _PKG)
inject = importlib.import_module("%s.dsh_modes.inject" % _PKG)
middleware = importlib.import_module("%s.dsh_modes.middleware" % _PKG)
commands = importlib.import_module("%s.dsh_modes.commands" % _PKG)

RESULTS = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(condition), detail))
    print("%s %s%s" % ("PASS" if condition else "FAIL", name, (" | " + detail) if detail else ""))


def _fwd(host, writes=None, patches=None):
    """Bind a Forwarders struct onto a fake (or real) host."""
    return translate.Forwarders(
        terminal=lambda args, kw: json.dumps({"output": "", "exit_code": 0}),
        read_file=host.read_file,
        write_file=host.write_file if hasattr(host, "write_file") else (lambda args, kw: json.dumps({"success": True})),
        patch=host.patch if hasattr(host, "patch") else (lambda args, kw: json.dumps({"success": True})),
    )


def _write_text(path: str, text: str) -> None:
    """Create the real file a fake host will serve (the stat pre-check needs it)."""
    with open(path, "wb") as handle:
        handle.write(text.encode("utf-8"))


class FakeHost:
    """Mimics the real Hermes ``read_file``: ``<n>|`` gutter, paging through
    ``next_offset``, dedup stub on an identical repeated page, host error for
    files it refuses (guards, undecodable bytes)."""

    def __init__(self, files=None, errors=None, sizes=None, block_writes=False):
        self.files = dict(files or {})
        self.errors = dict(errors or {})
        self.sizes = dict(sizes or {})
        self.block_writes = block_writes
        self.calls = []
        self.writes = []
        self.patches = []
        self._seen = set()

    def read_file(self, args, kw):
        path = args["path"]
        offset = max(1, int(args.get("offset") or 1))
        limit = max(1, int(args.get("limit") or 2000))
        self.calls.append((path, offset, limit))
        if path in self.errors:
            return json.dumps(self.errors[path])
        text = self.files.get(path, "")
        lines = text.split("\n")
        page = lines[offset - 1:offset - 1 + limit]
        key = (path, offset, limit)
        if key in self._seen:
            return json.dumps({"status": "unchanged", "dedup": True, "content_returned": False, "path": path})
        self._seen.add(key)
        body = {
            "content": "\n".join("%d|%s" % (offset + index, line) for index, line in enumerate(page)),
            "total_lines": len(lines),
            "file_size": self.sizes.get(path, len(text.encode("utf-8"))),
        }
        end = offset + len(page) - 1
        if page and end < len(lines):
            body["next_offset"] = end + 1
            body["truncated"] = True
        return json.dumps(body)

    def write_file(self, args, kw):
        if self.block_writes:
            return json.dumps({"error": "Refusing to overwrite %s: partial view." % args["path"],
                               "stale_write_blocked": True, "path": args["path"]})
        self.writes.append((args["path"], args["content"]))
        self.files[args["path"]] = args["content"]
        return json.dumps({"success": True})

    def patch(self, args, kw):
        self.patches.append(args)
        return json.dumps({"success": True, "path": args["path"]})


# ---------------------------------------------------------------------------
# F13 — content comes from the host, never from a local open()
# ---------------------------------------------------------------------------

def test_view_obeys_host_guard(tmp: str) -> None:
    path = os.path.join(tmp, "guarded.txt")
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("LOCAL-ONLY-SECRET\nsecond line\n")
    host = FakeHost(errors={path: {"error": "BLOCKED: denied by host read guard"}})
    out = translate.handle_editor({"command": "view", "path": path}, {}, _fwd(host))
    check("F13 view returns the host denial", "BLOCKED" in out, out[:80])
    check("F13 view never reads around the host", "LOCAL-ONLY-SECRET" not in out)


def test_edit_obeys_host_guard(tmp: str) -> None:
    path = os.path.join(tmp, "guarded_edit.txt")
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("LOCAL-ONLY-SECRET = 1\n")
    host = FakeHost(errors={path: {"error": "BLOCKED: denied by host read guard"}})
    out = translate.handle_editor(
        {"command": "str_replace", "path": path, "old_str": "LOCAL-ONLY-SECRET", "new_str": "x"},
        {},
        _fwd(host),
    )
    check("F13 edit returns the host denial", "BLOCKED" in out, out[:80])
    check("F13 edit never patches around the host", not host.patches)


def test_view_pages_large_file(tmp: str) -> None:
    path = os.path.join(tmp, "big.txt")
    text = "\n".join("line %04d" % index for index in range(1, 5001)) + "\n"
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    host = FakeHost({path: text})
    body, exact, error = translate._host_read_all(path, _fwd(host), {})
    check("F13 paged read is lossless", exact and not error, "error=%s" % error)
    check("F13 paged read restores every byte", body == text, "%d vs %d chars" % (len(body or ""), len(text)))
    check("F13 paged read spans pages", len(host.calls) >= 3, "pages=%d" % len(host.calls))


def test_view_dedup_stub_retry(tmp: str) -> None:
    path = os.path.join(tmp, "dedup.txt")
    text = "alpha\nbeta\n"
    _write_text(path, text)
    host = FakeHost({path: text})
    translate._host_read_all(path, _fwd(host), {})          # first read: content served
    body, exact, error = translate._host_read_all(path, _fwd(host), {})
    check("F13 dedup stub is retried", exact and body == text, "error=%s" % error)


def test_insert_round_trip(tmp: str) -> None:
    path = os.path.join(tmp, "insert.txt")
    text = "one\ntwo\nthree\n"
    _write_text(path, text)
    host = FakeHost({path: text})
    out = translate.handle_editor(
        {"command": "insert", "path": path, "insert_line": 2, "new_str": "TWO-POINT-FIVE"},
        {},
        _fwd(host),
    )
    written = host.writes[-1][1] if host.writes else None
    check("F13 insert succeeds", "edited successfully" in out, out[:80])
    check("F13 insert keeps trailing newline + order",
          written == "one\ntwo\nTWO-POINT-FIVE\nthree\n", repr(written))


def test_fit_original_shapes() -> None:
    cases = [
        ("a\nb", 3, "a\nb"),
        ("a\nb", 9, "\ufeffa\r\nb\r\n"),
        ("one\ntwo\nthree\nfour", 23, "one\r\ntwo\r\nthree\r\nfour\r\n"),
        ("", 1, "\n"),
    ]
    for text, size, expected in cases:
        fitted, matched = translate._fit_original(text, size)
        check("F13 fit %r/%d" % (text, size), matched and fitted == expected, repr(fitted))
    fitted, matched = translate._fit_original("a\nb", 99)
    check("F13 fit refuses an impossible size", not matched and fitted == "a\nb")
    # 6 bytes is both "a\r\nb\r\n" and "\ufeffa\nb"; 4 is both "a\nb\n" and
    # "a\r\nb": never guess a byte shape for a caller that may rewrite the file.
    for size in (4, 6):
        fitted, matched = translate._fit_original("a\nb", size)
        check("F13 fit refuses the ambiguous %d-byte shape" % size,
              not matched and fitted == "a\nb", repr(fitted))


def test_insert_ambiguous_uses_patch(tmp: str) -> None:
    path = os.path.join(tmp, "ambiguous_insert.txt")
    with open(path, "wb") as handle:
        handle.write(b"one\r\ntwo\r\n")      # 10 bytes: CRLF text and BOM+LF text weigh the same
    # What the host hands back: CR stripped, no trailing newline, original size.
    host = FakeHost({path: "one\ntwo"}, sizes={path: 10})
    out = translate.handle_editor(
        {"command": "insert", "path": path, "insert_line": 1, "new_str": "one-and-a-half"},
        {},
        _fwd(host),
    )
    check("F13 ambiguous insert still lands", "edited successfully" in out, out[:80])
    check("F13 ambiguous insert splices, never rewrites", not host.writes, str(host.writes))
    check("F13 ambiguous insert anchors on the line above",
          bool(host.patches) and host.patches[-1]["old_string"] == "one"
          and host.patches[-1]["new_string"] == "one\none-and-a-half", str(host.patches[-1:]))


def test_insert_survives_host_baseline_refusal(tmp: str) -> None:
    path = os.path.join(tmp, "blocked_insert.txt")
    text = "alpha\nbeta\ngamma\ndelta\n"
    _write_text(path, text)
    host = FakeHost({path: text}, block_writes=True)
    out = translate.handle_editor(
        {"command": "insert", "path": path, "insert_line": 2, "new_str": "beta-and-a-half"},
        {},
        _fwd(host),
    )
    check("F13 insert falls back to a patch splice", "edited successfully" in out, out[:120])
    check("F13 splice used the host patch", bool(host.patches), str(host.patches[-1:]))
    check("F13 splice anchored on beta",
          bool(host.patches) and host.patches[-1]["old_string"] == "beta", str(host.patches[-1:]))


# ---------------------------------------------------------------------------
# N35 — non-UTF-8 is reported as such
# ---------------------------------------------------------------------------

_GBK_ERROR = {"is_binary": True, "error": "Binary file (unknown binary, 25 bytes) — cannot display as text.",
              "content": "", "total_lines": 0, "file_size": 25}


def test_gbk_messages(tmp: str) -> None:
    path = os.path.join(tmp, "gbk.txt")
    with open(path, "wb") as handle:
        handle.write("中文测试 GBK\n第二行\n".encode("gbk"))
    host = FakeHost(errors={path: _GBK_ERROR})
    out = translate.handle_editor({"command": "view", "path": path}, {}, _fwd(host))
    check("N35 view names the encoding", "not valid UTF-8" in out, out[:120])
    out = translate.handle_editor(
        {"command": "str_replace", "path": path, "old_str": "中文", "new_str": "x"}, {}, _fwd(host))
    check("N35 edit names the encoding", "not valid UTF-8" in out, out[:120])
    out = translate.handle_editor(
        {"command": "insert", "path": path, "insert_line": 0, "new_str": "x"}, {}, _fwd(host))
    check("N35 insert names the encoding", "not valid UTF-8" in out, out[:120])
    check("N35 no misleading 'not a regular file'", "not a regular file" not in out.lower())


def test_mojibake_content(tmp: str) -> None:
    path = os.path.join(tmp, "mojibake.txt")
    _write_text(path, "caf\ufffd\ufffd one\ntwo\n")
    # The host reports the ORIGINAL byte size (a GBK file), which the replacement
    # characters cannot reproduce — that mismatch is the undecodable signal.
    host = FakeHost({path: "caf\ufffd\ufffd one\ntwo\n"}, sizes={path: 17})
    out = translate.handle_editor({"command": "view", "path": path}, {}, _fwd(host))
    check("N35 replacement chars are reported", "not valid UTF-8" in out, out[:120])


# ---------------------------------------------------------------------------
# F14 — TTL on stored takeovers
# ---------------------------------------------------------------------------

def _iso(days_ago: float) -> str:
    return (datetime.now().astimezone() - timedelta(days=days_ago)).isoformat(timespec="seconds")


def test_store_ttl(tmp: str) -> None:
    store = os.path.join(tmp, "dshsim-sessions.json")
    payload = {
        "version": 1,
        "updated_at": _iso(0),
        "sessions": {
            "stale_session": {"enabled_at": _iso(8), "surface": "desktop"},
            "fresh_session": {"enabled_at": _iso(0.5), "surface": "desktop"},
            "created_stale": {"created": _iso(30)},
            "undated_session": {"surface": "cli"},
        },
    }
    with open(store, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.environ["HERMES_DSHSIM_STORE"] = store
    state._cache["data"] = None
    state._cache["mtime"] = None
    keys = state.keys()
    check("F14 8-day entry dropped", "stale_session" not in keys, str(keys))
    check("F14 30-day created entry dropped", "created_stale" not in keys, str(keys))
    check("F14 fresh entry kept", "fresh_session" in keys, str(keys))
    check("F14 undated entry dropped (no timestamp = expired)", "undated_session" not in keys, str(keys))
    armed = state.hydrate()
    check("F14 hydrate arms only live sessions", armed == 1, "armed=%s" % armed)
    check("F14 hydrate skipped the stale mode", registry.get_mode("stale_session") is None)
    check("F14 hydrate armed the fresh mode", registry.get_mode("fresh_session") == "minimal")


# ---------------------------------------------------------------------------
# N36 — concurrent writes
# ---------------------------------------------------------------------------

def _worker(prefix: str, count: int, store: str) -> None:
    os.environ["HERMES_DSHSIM_STORE"] = store
    state._cache["data"] = None
    state._cache["mtime"] = None
    for index in range(count):
        state.add("%s_%03d" % (prefix, index), surface="stress")


def test_store_concurrency(tmp: str) -> None:
    store = os.path.join(tmp, "concurrent.json")
    count = 40
    workers = 4
    env = dict(os.environ)
    env["HERMES_DSHSIM_STORE"] = store
    procs = [
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker", "w%d" % index, str(count), store],
            env=env,
        )
        for index in range(workers)
    ]
    threads = [
        threading.Thread(target=_worker, args=("t%d" % index, count, store)) for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for proc in procs:
        proc.wait(timeout=180)
    for thread in threads:
        thread.join(timeout=180)

    with open(store, "r", encoding="utf-8") as handle:
        raw = handle.read()
    try:
        parsed = json.loads(raw)
        valid = True
    except Exception as exc:
        parsed, valid = {}, exc
    keys = set(parsed.get("sessions", {})) if valid else set()
    expected = {"w%d_%03d" % (index, n) for index in range(workers) for n in range(count)}
    expected |= {"t%d_%03d" % (index, n) for index in range(2) for n in range(count)}
    missing = expected - keys
    check("N36 store stays valid JSON", valid is True, str(valid))
    check("N36 every concurrent write survived", not missing, "missing=%d %s" % (len(missing), sorted(missing)[:5]))
    leftovers = [name for name in os.listdir(tmp) if name.endswith(".tmp")]
    check("N36 no temp leftovers", not leftovers, str(leftovers))


def test_store_lock_abandon(tmp: str) -> None:
    """A held lock makes ``_write`` give up instead of racing (returns False)."""
    store = os.path.join(tmp, "locked.json")
    os.environ["HERMES_DSHSIM_STORE"] = store
    state._cache["data"] = None
    state._cache["mtime"] = None
    holder_ready = threading.Event()
    holder_done = threading.Event()

    def hold() -> None:
        state._acquire()
        holder_ready.set()
        holder_done.wait(30)
        state._release()

    holder = threading.Thread(target=hold)
    holder.start()
    holder_ready.wait(10)
    started = time.time()
    ok = state._write({"version": 1, "updated_at": "", "sessions": {"x": {}}})
    elapsed = time.time() - started
    check("N36 busy lock abandons the write", ok is False, "ok=%s" % ok)
    check("N36 lock wait is bounded", elapsed <= 5.0, "%.2fs" % elapsed)
    holder_done.set()
    holder.join(10)
    check("N36 write succeeds once the lock frees",
          state._write({"version": 1, "updated_at": "", "sessions": {"x": {}}}) is True)


# ---------------------------------------------------------------------------
# A1 — injection: 单项授权不连带 / 未知工具列表拒绝注入
# ---------------------------------------------------------------------------

class FakeAgent:
    """A stand-in for a live agent: tools list + valid_tool_names surface."""

    def __init__(self, tool_names=(), session_id="a1-session", tools_attr="list"):
        if tools_attr == "list":
            self.tools = [{"type": "function", "function": {"name": n}} for n in tool_names]
        elif tools_attr == "empty":
            self.tools = []
        else:  # "broken": unreadable surface
            self.tools = None
        self.valid_tool_names = set(tool_names)
        self.session_id = session_id


def _injected_names(agent) -> set:
    return {name for name in inject.OUR_TOOL_NAMES if name in agent.valid_tool_names}


def test_inject_per_capability(tmp: str) -> None:
    inject._warned.clear()
    # 只有 terminal：bash 获授权，str_replace_editor 不连带（单项授权）。
    agent = FakeAgent(("terminal", "browser_exec"))
    inject._inject(agent)
    names = _injected_names(agent)
    defs = {t["function"]["name"] for t in agent.tools if isinstance(t, dict)}
    check("A1 terminal grants bash only", names == {"bash"} and defs == {"terminal", "browser_exec", "bash"},
          "names=%s defs=%s" % (sorted(names), sorted(defs)))
    check("A1 editor not carried along", "str_replace_editor" not in defs)
    check("A1 editor stays out of valid_tool_names",
          "str_replace_editor" not in agent.valid_tool_names)

    # 只有文件工具：editor 获授权，bash 不连带。
    agent2 = FakeAgent(("read_file", "write_file"))
    inject._inject(agent2)
    names2 = _injected_names(agent2)
    check("A1 file tools grant editor only", names2 == {"str_replace_editor"}, "names=%s" % sorted(names2))
    check("A1 bash not carried along", "bash" not in names2)

    # 两类都有：两项都注入（回归保护）。
    agent3 = FakeAgent(("terminal", "read_file"))
    inject._inject(agent3)
    check("A1 both hosts grant both", _injected_names(agent3) == set(inject.OUR_TOOL_NAMES),
          "names=%s" % sorted(_injected_names(agent3)))

    # 一个底层工具都没有：两项都不注入。
    agent4 = FakeAgent(("web_search",))
    changed4 = inject._inject(agent4)
    check("A1 no host tools grants nothing", _injected_names(agent4) == set() and changed4 is False,
          "changed=%s" % changed4)


def test_inject_unknown_surface_refused(tmp: str) -> None:
    inject._warned.clear()
    # 工具列表为空（未知/半构建）：拒绝注入（audit 2026-11-29：旧版照注）。
    agent = FakeAgent((), tools_attr="empty")
    changed = inject._inject(agent)
    check("A1 unknown empty surface refuses injection",
          changed is False and agent.tools == [] and _injected_names(agent) == set(),
          "changed=%s tools=%s" % (changed, agent.tools))
    # tools 不可读（非 list）：同样拒绝。
    agent2 = FakeAgent((), tools_attr="broken")
    changed2 = inject._inject(agent2)
    check("A1 unreadable tools refuses injection", changed2 is False, "changed=%s" % changed2)


# ---------------------------------------------------------------------------
# A2 — persistence honesty / restart does not revive stale takeovers
# ---------------------------------------------------------------------------

def _reset_store(tmp: str, name: str) -> str:
    store = os.path.join(tmp, name)
    os.environ["HERMES_DSHSIM_STORE"] = store
    state._cache["data"] = None
    state._cache["mtime"] = None
    state._dead_keys.clear()
    registry._modes.clear()
    return store


def test_add_reports_write_failure(tmp: str) -> None:
    """盘写失败（store 路径本身是目录）时 add/remove 返回失败，绝不报成功。"""
    store_dir = os.path.join(tmp, "blocked-store.json")
    os.mkdir(store_dir)                    # 同名目录：os.replace 必然失败
    os.environ["HERMES_DSHSIM_STORE"] = store_dir
    state._cache["data"] = None
    state._cache["mtime"] = None
    state._dead_keys.clear()
    ok = state.add("failing_session", surface="desktop", manual=True)
    check("A2 add returns False when the disk write fails", ok is False, "ok=%s" % ok)
    ok_rm = state.remove("failing_session")
    check("A2 remove False when the disk write fails (or nothing existed)",
          ok_rm is False, "ok=%s" % ok_rm)


def test_optout_tombstone_never_revived(tmp: str) -> None:
    """退出接管后重启（清缓存重新加载）不得复活已退出的接管。"""
    store = _reset_store(tmp, "tombstone.json")
    check("A2 add persists", state.add("opted_out", surface="desktop", manual=True) is True)
    check("A2 taken before optout", state.is_taken("opted_out") is True)
    check("A2 optout remove persists", state.remove("opted_out") is True)
    with open(store, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    entry = (raw.get("sessions") or {}).get("opted_out") or {}
    check("A2 optout wrote an active:false tombstone",
          entry.get("active") is False, json.dumps(entry))
    # 模拟重启：内存缓存与失效标记全部清空，一切从盘恢复。
    state._cache["data"] = None
    state._cache["mtime"] = None
    state._dead_keys.clear()
    registry._modes.clear()
    check("A2 restart: is_taken sees the tombstone as not taken",
          state.is_taken("opted_out") is False)
    armed = state.hydrate()
    check("A2 restart: hydrate does not arm the opted-out session",
          armed == 0 and registry.get_mode("opted_out") is None, "armed=%s" % armed)
    # 中间件自动补登记不得把墓碑补回（内存恢复补回旧记录 = audit 洞）。
    ok_auto = state.add("opted_out", surface="auto")
    check("A2 auto re-register refused for tombstoned key", ok_auto is False, "ok=%s" % ok_auto)
    with open(store, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    still_dead = ((raw.get("sessions") or {}).get("opted_out") or {}).get("active")
    check("A2 tombstone untouched on disk", still_dead is False, json.dumps(still_dead))
    # 用户显式 /dshsim minimal 可以重新接管同一会话。
    check("A2 manual add re-activates", state.add("opted_out", surface="desktop", manual=True) is True)
    check("A2 re-activated is taken again", state.is_taken("opted_out") is True)


def test_expired_not_revivable_end_to_end(tmp: str) -> None:
    store = _reset_store(tmp, "expired-e2e.json")
    stamp = _iso(30)
    payload = {"version": 1, "updated_at": _iso(0), "sessions": {
        "ghost": {"enabled_at": stamp, "surface": "desktop", "active": True},
    }}
    with open(store, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    state._cache["data"] = None
    state._cache["mtime"] = None
    check("A2 expired entry is not taken", state.is_taken("ghost") is False)
    check("A2 hydrate skips expired", state.hydrate() == 0 and registry.get_mode("ghost") is None)
    # 中间件 reconcile 也不能把过期记录补回盘上。
    registry.set_mode("ghost", "minimal")
    middleware._reconcile("ghost")
    with open(store, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    ghost = (raw.get("sessions") or {}).get("ghost") or {}
    check("A2 reconcile refused to refresh the expired record",
          ghost.get("enabled_at") == stamp, "entry=%s" % json.dumps(ghost))
    check("A2 expired key marked dead", "ghost" in state._dead_keys, str(state._dead_keys))


def test_enable_reports_persist_failure(tmp: str) -> None:
    """/dshsim minimal 在落盘失败时返回警告文案，不再谎报“已登记持久化清单”。"""
    store_dir = os.path.join(tmp, "cmd-blocked.json")
    os.mkdir(store_dir)
    os.environ["HERMES_DSHSIM_STORE"] = store_dir
    state._cache["data"] = None
    state._cache["mtime"] = None
    state._dead_keys.clear()
    registry._modes.clear()
    key = "cmd_failing_%d" % int(time.time())
    real_resolve = commands.sessions.resolve_session
    real_can = commands.sessions.can_enable
    commands.sessions.resolve_session = lambda: (key, "desktop", "test")
    commands.sessions.can_enable = lambda k: (True, "message-less session")
    try:
        text = commands.handle("minimal")
    finally:
        commands.sessions.resolve_session = real_resolve
        commands.sessions.can_enable = real_can
    check("A2 enable reports the persistence failure honestly",
          "持久化写入失败" in text and "✅" not in text, text[:80])
    check("A2 in-process takeover still active on failure",
          registry.get_mode(key) == "minimal")


# ---------------------------------------------------------------------------
# A3 — local directory scan guarded at the plugin entry
# ---------------------------------------------------------------------------

def test_dir_scan_guard(tmp: str) -> None:
    host = FakeHost()
    fwd = _fwd(host)
    # NT/设备命名空间前缀：入口拒绝，不触发任何本机 stat/扫描。
    unc = "\\\\?\\UNC\\audit-host\\share"
    out = translate.handle_editor({"command": "view", "path": unc}, {}, fwd)
    check("A3 NT-namespace UNC refused at entry", "does not exist" in out, out[:100])
    check("A3 NT refusal happens without a host read", not host.calls)
    check("A3 local NT detector works",
          translate._local_nt_namespace_error("//?/UNC/host/share")
          and translate._local_nt_namespace_error("\\\\.\\PhysicalDrive0")
          and not translate._local_nt_namespace_error("C:/Users/x"))
    # 设备/proc 路径检测（与宿主 is_blocked_device_path 同款口径）。
    check("A3 device detector blocks /dev/zero", translate._local_device_error("/dev/zero"))
    check("A3 device detector blocks /proc/1/environ", translate._local_device_error("/proc/1/environ"))
    check("A3 device detector passes a normal dir", not translate._local_device_error(tmp.replace("\\", "/")))
    # 凭据/受保护目录检测：HERMES_HOME 下 vault 拒绝，普通目录放行。
    real_home = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = tmp
    try:
        check("A3 credential detector blocks HERMES_HOME/vault",
              translate._local_credential_error(os.path.join(tmp, "vault", "keys")))
        check("A3 credential detector blocks .env anywhere",
              translate._local_credential_error(os.path.join(tmp, "proj", ".env")))
        check("A3 credential detector allows a plain project dir",
              not translate._local_credential_error(os.path.join(tmp, "proj")))
    finally:
        if real_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = real_home
    # 良性目录照常列出（守卫不误伤）。
    plain = os.path.join(tmp, "listme")
    os.mkdir(plain)
    with open(os.path.join(plain, "a.txt"), "w") as handle:
        handle.write("x\n")
    out = translate.handle_editor({"command": "view", "path": plain}, {}, fwd)
    check("A3 benign directory still lists", "a.txt" in out, out[:120])


# ---------------------------------------------------------------------------
# Optional: the same content shapes through the REAL host read_file
# ---------------------------------------------------------------------------

def test_real_host(tmp: str) -> None:
    try:
        from tools.file_tools import _handle_patch, _handle_read_file, _handle_write_file
    except Exception as exc:  # not the Hermes runtime: skip loudly
        print("SKIP real-host integration (%s)" % exc)
        return
    fwd = translate.Forwarders(
        terminal=lambda args, kw: json.dumps({"output": "", "exit_code": 0}),
        read_file=lambda args, kw: _handle_read_file(dict(args), **dict(kw)),
        write_file=lambda args, kw: _handle_write_file(dict(args), **dict(kw)),
        patch=lambda args, kw: _handle_patch(dict(args), **dict(kw)),
    )

    crlf = os.path.join(tmp, "host_crlf.txt")
    with open(crlf, "wb") as handle:
        handle.write(b"line one\r\nline two\r\nline three\r\nline four\r\n")
    body, exact, error = translate._host_read_all(crlf, fwd, {})
    check("HOST CRLF round-trips byte-exactly", exact, "error=%s" % error)
    check("HOST CRLF keeps CR", body == "line one\r\nline two\r\nline three\r\nline four\r\n", repr(body))

    # A 2-line CRLF file weighs exactly as much as a BOM+LF one: the plugin must
    # report "not exact" instead of inventing a byte shape.
    tiny_crlf = os.path.join(tmp, "host_two_line_crlf.txt")
    with open(tiny_crlf, "wb") as handle:
        handle.write(b"one\r\ntwo\r\n")
    body, exact, error = translate._host_read_all(tiny_crlf, fwd, {})
    check("HOST short CRLF is reported ambiguous", exact is False, "exact=%s body=%r" % (exact, body))

    bom = os.path.join(tmp, "host_bom.txt")
    with open(bom, "wb") as handle:
        handle.write(b"\xef\xbb\xbfhello bom\n")
    body, exact, error = translate._host_read_all(bom, fwd, {})
    check("HOST BOM round-trips", exact and body == "\ufeffhello bom\n", repr(body))

    no_tail = os.path.join(tmp, "host_no_tail.txt")
    with open(no_tail, "wb") as handle:
        handle.write(b"a\nb")
    body, exact, error = translate._host_read_all(no_tail, fwd, {})
    check("HOST missing final newline preserved", exact and body == "a\nb", repr(body))

    gbk = os.path.join(tmp, "host_gbk.txt")
    with open(gbk, "wb") as handle:
        handle.write("中文测试 GBK\n第二行\n".encode("gbk"))
    out = translate.handle_editor({"command": "view", "path": gbk}, {}, fwd)
    check("HOST GBK view says not valid UTF-8", "not valid UTF-8" in out, out[:120])

    edit = os.path.join(tmp, "host_edit.txt")
    with open(edit, "wb") as handle:
        handle.write(b"alpha\r\nbeta\r\ngamma\r\ndelta\r\n")
    out = translate.handle_editor(
        {"command": "str_replace", "path": edit, "old_str": "beta", "new_str": "BETA"}, {}, fwd)
    with open(edit, "rb") as handle:
        after = handle.read()
    check("HOST edit lands through the host patch", "edited successfully" in out, out[:120])
    check("HOST edit keeps CRLF", after == b"alpha\r\nBETA\r\ngamma\r\ndelta\r\n", repr(after))

    ins = os.path.join(tmp, "host_insert.txt")
    with open(ins, "wb") as handle:
        handle.write(b"one\r\ntwo\r\nthree\r\nfour\r\n")
    out = translate.handle_editor(
        {"command": "insert", "path": ins, "insert_line": 1, "new_str": "one-and-a-half"}, {}, fwd)
    with open(ins, "rb") as handle:
        after = handle.read()
    check("HOST insert lands", "edited successfully" in out, out[:400])
    check("HOST insert keeps CRLF",
          after == b"one\r\none-and-a-half\r\ntwo\r\nthree\r\nfour\r\n", repr(after))

    # Repeated edits on one file must not trip the host's repeated-read block:
    # each internal pre-check read uses a rotating page key.
    edits = os.path.join(tmp, "host_many_edits.txt")
    with open(edits, "wb") as handle:
        handle.write(b"mark 0\nmark 1\nmark 2\nmark 3\nmark 4\nmark 5\n")
    outcomes = []
    for index in range(6):
        outcomes.append(translate.handle_editor(
            {"command": "str_replace", "path": edits,
             "old_str": "mark %d" % index, "new_str": "MARK %d" % index}, {}, fwd))
    with open(edits, "rb") as handle:
        after = handle.read()
    blocked = [text for text in outcomes if "BLOCKED" in text]
    check("HOST six sequential edits all land", not blocked, str(blocked)[:160])
    check("HOST six edits produced the expected bytes",
          after == b"MARK 0\nMARK 1\nMARK 2\nMARK 3\nMARK 4\nMARK 5\n", repr(after))

    # A 2-line CRLF file is byte-ambiguous with a BOM+LF shape: insert must not
    # rewrite the file; it splices the new line in through the host patch.
    tiny = os.path.join(tmp, "host_tiny_crlf.txt")
    with open(tiny, "wb") as handle:
        handle.write(b"one\r\ntwo\r\n")
    out = translate.handle_editor(
        {"command": "insert", "path": tiny, "insert_line": 1, "new_str": "x"}, {}, fwd)
    with open(tiny, "rb") as handle:
        spliced = handle.read()
    check("HOST ambiguous insert splices instead of rewriting", "edited successfully" in out, out[:160])
    check("HOST ambiguous insert keeps the file's own EOLs",
          spliced == b"one\r\nx\r\ntwo\r\n", repr(spliced))


def main() -> int:
    if "--worker" in sys.argv:
        index = sys.argv.index("--worker")
        _worker(sys.argv[index + 1], int(sys.argv[index + 2]), sys.argv[index + 3])
        return 0
    real_host = "--host" in sys.argv
    with tempfile.TemporaryDirectory(prefix="dshsim-tests-") as tmp:
        test_view_obeys_host_guard(tmp)
        test_edit_obeys_host_guard(tmp)
        test_view_pages_large_file(tmp)
        test_view_dedup_stub_retry(tmp)
        test_insert_round_trip(tmp)
        test_fit_original_shapes()
        test_insert_ambiguous_uses_patch(tmp)
        test_insert_survives_host_baseline_refusal(tmp)
        test_gbk_messages(tmp)
        test_mojibake_content(tmp)
        test_store_ttl(tmp)
        test_store_concurrency(tmp)
        test_store_lock_abandon(tmp)
        test_inject_per_capability(tmp)
        test_inject_unknown_surface_refused(tmp)
        test_add_reports_write_failure(tmp)
        test_optout_tombstone_never_revived(tmp)
        test_expired_not_revivable_end_to_end(tmp)
        test_enable_reports_persist_failure(tmp)
        test_dir_scan_guard(tmp)
        if real_host:
            test_real_host(tmp)
    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
    if failed:
        print("FAILED: %s" % ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
