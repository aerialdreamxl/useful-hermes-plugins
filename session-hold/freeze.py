"""session-hold v2 — park middleware and the durable freeze/replay layer.

Two seamless mechanisms behind the same /hold + /unhold commands:

1. PARK (default; the model never learns a pause happened):
   `llm_execution` middleware fires with the FINAL provider request assembled,
   and its caller has no per-callback timeout (hermes_cli/plugins_dispatch.py::
   invoke_middleware runs callbacks inline on the turn thread). On an armed
   hold the middleware durably snapshots the request payload, then blocks the
   turn thread in small polls until /unhold, then hands the SAME request to
   next_call(): the agent loop simply sees one slow API call. No fake
   messages, no prompt notes, no model awareness. Park polls the agent's
   interrupt flag so /stop, /new and steering still reach the turn (an
   interrupt drains the hold to idle; the downstream interruptible call then
   raises through core's normal path). Park has a TTL: on expiry the request
   is passed through and the hold degrades to tool-block (v1) semantics.
   After a process restart the NEXT API call of the held session RE-PARKS
   (held + park-mode + no live parked thread), so the invisible pause keeps
   working post-restart too — /unhold from any window releases it. Aging
   bound: a held record older than HELD_MAX_AGE_SECS is EXPIRED — it never
   re-parks, re-blocks or replays a returning session, and is safe to reap.

2. FREEZE/REPLAY (/unhold after a restart, before the session sends anything
   new): the frozen payload is the complete model-visible context at the pause
   point. /unhold marks the entry replay="pending" and kicks a continuation
   turn; the `llm_request` middleware reconstructs this session's outgoing
   requests as a pure-APPEND continuation of the frozen payload:

     frame 1 := frozen rows (the model's exact pause point; the synthetic
                kickoff user row falls on the discarded side of the swap)
     frame N := frozen rows + live[l1:] — rows the loop appended after frame 1
                (assistant + real tool results + steers), sliced from the live
                payload. len(live) >= l1 gates continuity; a shrunk/rebuilt
                list (compaction, takeover) ends the episode fail-open.

   The episode self-closes when the model delivers a final answer without
   tool calls (post_api_request observer in __init__.py: hold released), when
   a real user message arrives mid-episode, or when the frame budget is
   spent (then the hold degrades to tool-block so pausing still works,
   visibly, per v1).

Why not diff live[:l1] against the snapshot: Hermes re-renders the system row
and prompt-cache markers per attempt/turn, so byte comparisons would break
constantly. Replacing the prefix wholesale keeps the model's view a
monotonically growing chain (prefix caches stay warm) and swallows every
resume artifact (kickoff note, per-turn pre_llm_call context ride inside the
discarded slice).

Known limit: rounds that lived only inside the parked turn never reached the
transcript DB (mid-turn rows flush only at turn end), so the session viewer
may show a gap while the model's view stays continuous.

All code fails open: any internal error returns the request/next_call
untouched rather than breaking a turn.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("hermes.plugins.session-hold")

KICK_PREFIX = "[System note: session-hold resume]"
# Core's own crash auto-continue note is also a synthetic user row a resumed
# replay episode may legitimately see (tui_gateway/session_history.py).
_CORE_AUTOCONT_PREFIX = "[System note: Your previous turn"
REPLAY_HEADER = "X-Session-Hold-Replay"
_SNAP_MAX_BYTES = 4_000_000      # skip absurd payloads
_SNAP_MAX_AGE_SECS = 24 * 3600   # a day-old frozen request is stale; normal flow resumes
_SWEEP_MIN_INTERVAL_SECS = 300.0  # opportunistic frozen/ sweep: at most once per 5 min
REPLAY_FRAME_CAP = 48            # per episode: appended assistant rows beyond this end it
POLL_SECS = 0.4
DEFAULT_PARK_TTL_SECS = 8 * 3600
ARM_TTL_SECS = 8 * 3600          # an armed-but-never-fired hold expires so a stale
                                 # /hold can't booby-trap tomorrow's new work
HELD_MAX_AGE_SECS = 24 * 3600    # a held record past this age is EXPIRED: it must
                                 # never re-park/re-block a returning session and is
                                 # safe to clean up (matches _SNAP_MAX_AGE_SECS)


# ------------------------------------------------------------- payload utils

def _json_copy(obj: Any) -> Any:
    """Deep JSON-safe copy; raises TypeError on callbacks/handles/odd keys."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if not isinstance(k, (str, int, float, bool)):
                raise TypeError(f"unserializable dict key {k!r}")
            out[str(k)] = _json_copy(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_json_copy(i) for i in obj]
    raise TypeError(f"unserializable {type(obj).__name__}")


def _messages_field(request: Dict[str, Any]) -> Optional[str]:
    if isinstance(request.get("messages"), list):
        return "messages"
    if isinstance(request.get("input"), list):
        return "input"
    return None


def _content_text(msg: Any) -> str:
    if not isinstance(msg, dict):
        return ""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        for part in c:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                return part["text"]
    return ""


def _is_synth_kickoff(msg: Any) -> bool:
    """A user row synthesized to start a continuation turn (ours, or core's
    crash auto-continue note) — invisible to the model during a replay."""
    return (isinstance(msg, dict) and msg.get("role") == "user"
            and _content_text(msg).startswith((KICK_PREFIX, _CORE_AUTOCONT_PREFIX)))


def _is_replay(request: Dict[str, Any]) -> bool:
    headers = request.get("extra_headers")
    return isinstance(headers, dict) and headers.get(REPLAY_HEADER) == "1"


def _stamp_replay(request: Dict[str, Any]) -> Dict[str, Any]:
    """Marker rides in extra_headers (never top-level: unknown api_kwargs keys
    crash client.create())."""
    headers = dict(request.get("extra_headers") or {})
    headers[REPLAY_HEADER] = "1"
    request["extra_headers"] = headers
    return request


def assistant_has_tool_calls(msg: Any) -> bool:
    """dict OR SDK-object aware."""
    if isinstance(msg, dict):
        return bool(msg.get("tool_calls"))
    return bool(getattr(msg, "tool_calls", None))


# ------------------------------------------------------------- snapshot store

def _as_ts(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _age_stamp(v: dict) -> float:
    """When this hold first went active: the OLDEST of armed_at/held_at/
    parked_at, so a record that keeps re-parking can't launder its age."""
    cands = [t for t in (_as_ts(v.get("armed_at")), _as_ts(v.get("held_at")),
                         _as_ts(v.get("parked_at"))) if t > 0]
    return min(cands) if cands else 0.0


def is_expired(v: Optional[dict], now: Optional[float] = None) -> bool:
    """Aging bound for a state record (shared by __init__.py's commands/hooks
    and this module's middlewares — one state machine, not two):
      - armed never fired  -> gone after ARM_TTL_SECS (stale /hold trap)
      - held (park/toolblock) -> EXPIRED after HELD_MAX_AGE_SECS: never re-park,
        re-block or replay a returning session again; safe to clean up.
    An entry with no usable timestamp counts as infinitely old (fail-open:
    a garbage record must never pause a live session)."""
    if not v:
        return False
    stamp = time.time() if now is None else _as_ts(now)
    phase = v.get("phase")
    if phase == "armed":
        return stamp - _as_ts(v.get("armed_at")) > ARM_TTL_SECS
    if phase == "held":
        return stamp - _age_stamp(v) > HELD_MAX_AGE_SECS
    return False


def reap_expired(state: Dict[str, dict], store: Optional[SnapshotStore] = None) -> List[str]:
    """Pop armed/held entries past their aging bound from the live state dict
    (caller holds the plugin lock); optionally discard their snapshots too —
    an aged-out hold must not leave a stray frozen/ file behind. Keys with a
    live parked thread in THIS process are skipped (the park loop owns their
    lifecycle; its own TTL ends the park). Never raises on a bad entry."""
    reaped: List[str] = []
    try:
        for k, v in list(state.items()):
            if not is_expired(v):
                continue
            if PARKS.has_parked(k):
                continue
            state.pop(k, None)
            if store is not None:
                try:
                    store.discard(k)
                except Exception:  # noqa: BLE001
                    pass
            reaped.append(k)
    except Exception as exc:  # noqa: BLE001 - housekeeping never breaks a turn
        logger.debug("session-hold: reap_expired failed open: %s", exc)
    return reaped


# Process-wide sweep throttle: the first caller in this process always sweeps
# (_last_sweep starts at 0), later ones ride the 5-minute window.
_sweep_lock = threading.Lock()
_last_sweep = 0.0


class SnapshotStore:
    """Durable frozen payloads: <base>/frozen/<sha1(key)>.json holds the
    messages/input rows only (envelope params stay live so a model or toolset
    switch across the restart is honored; timeout/http_client are never
    JSON-safe and must not be persisted)."""

    def __init__(self, base_getter: Callable[[], Path]):
        self._base_getter = base_getter

    def _path(self, key: str) -> Path:
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return self._base_getter() / "frozen" / f"{h}.json"

    def save(self, key: str, request: Dict[str, Any]) -> bool:
        field = _messages_field(request or {})
        if field is None:
            return False
        try:
            blob = json.dumps({"key": key, "saved_at": time.time(),
                               "payload": {"field": field,
                                           "messages": _json_copy(request[field])}},
                              ensure_ascii=False)
        except (TypeError, ValueError, RecursionError) as exc:
            logger.debug("session-hold: snapshot not JSON-safe (%s): %s", key, exc)
            return False
        if len(blob.encode("utf-8")) > _SNAP_MAX_BYTES:
            return False
        try:
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            from utils import atomic_json_write
            atomic_json_write(path, json.loads(blob), indent=None, mode=0o600)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("session-hold: snapshot write failed: %s", exc)
            return False

    def ensure(self, key: str, request: Dict[str, Any]) -> str:
        """Park-time save with restart awareness: an EXISTING snapshot (from a
        pre-restart park) is kept intact — it holds the mid-turn rounds the
        transcript DB never persisted; re-saving the resumed request would
        clobber it. Returns 'fresh' (saved now), 'preserved' (pre-existing),
        'failed' (nothing durable)."""
        if self.load(key) is not None:
            return "preserved"
        return "fresh" if self.save(key, request) else "failed"

    def rearm(self, key: str, request: Dict[str, Any]) -> bool:
        """A fresh /hold replaces any stale snapshot with THIS request."""
        self.discard(key)
        return self.save(key, request)

    def load(self, key: str) -> Optional[Dict[str, Any]]:
        try:
            self.sweep()   # reap expired orphans before reading this key
        except Exception:  # noqa: BLE001 - housekeeping never breaks a load
            pass
        try:
            data = json.loads(self._path(key).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - FileNotFoundError is the common case
            return None
        try:
            if not isinstance(data, dict) or str(data.get("key") or "") != key:
                return None  # collision or tamper: refuse
            if time.time() - float(data.get("saved_at") or 0) > _SNAP_MAX_AGE_SECS:
                self.discard(key)
                return None
            payload = data.get("payload")
            if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
                return None
            return payload
        except Exception:  # noqa: BLE001
            return None

    def discard(self, key: str) -> None:
        try:
            self._path(key).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def snapshot_keys(self) -> List[str]:
        """枚举 frozen/ 里所有快照的 key（读每个文件的 key 字段）。供惰性孤儿清扫:
        状态里没有对应条目的快照 = 会话已删/已结案但钩子没清到, 加载时兜底丢弃。
        读不出 key 的残件不在此列（由 sweep 按残件清）。Never raises."""
        out: List[str] = []
        try:
            frozen = self._base_getter() / "frozen"
            if not frozen.is_dir():
                return out
            for path in list(frozen.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    k = data.get("key") if isinstance(data, dict) else None
                    if isinstance(k, str) and k:
                        out.append(k)
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return out

    def sweep(self, now: Optional[float] = None, force: bool = False) -> int:
        """Reap expired debris from the whole frozen dir (returns the count).

        load() only ever reaps the key it was asked for, so a snapshot whose
        session never came back kept its bytes forever (a 35-day-old 486KB file
        was still on disk, 2026-11-16). Walks <base>/frozen/*.json and unlinks
        anything past _SNAP_MAX_AGE_SECS, plus remnants that are obviously not
        snapshots (unreadable JSON, no key, no message rows).

        Age is the MAX of the envelope's saved_at and the file mtime: a fresh
        value on either side keeps the file, so a park that just wrote its
        snapshot can never have it reaped from under the blocked turn (atomic
        replace means a *.json is always a complete file; in-flight temps are
        .<stem>_*.tmp and never match). Only mtime-stale files are parsed, so a
        sweep over a healthy directory costs one stat per file. Runs at most
        once per _SWEEP_MIN_INTERVAL_SECS unless force=. Total: never raises."""
        global _last_sweep
        stamp = time.time() if now is None else _as_ts(now)
        try:
            with _sweep_lock:
                if not force and stamp - _last_sweep < _SWEEP_MIN_INTERVAL_SECS:
                    return 0
                _last_sweep = stamp
        except Exception:  # noqa: BLE001
            return 0
        removed = 0
        try:
            frozen = self._base_getter() / "frozen"
            if not frozen.is_dir():
                return 0
            for path in list(frozen.glob("*.json")):
                try:
                    if not path.is_file():
                        continue
                    mtime = path.stat().st_mtime
                    if stamp - mtime <= _SNAP_MAX_AGE_SECS:
                        continue   # fresh mtime is a keep; no need to parse the file
                    snapshot, saved_at = False, 0.0
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001 - torn/foreign remnant
                        data = None
                    if isinstance(data, dict) and isinstance(data.get("key"), str) and data["key"]:
                        payload = data.get("payload")
                        if isinstance(payload, dict) and isinstance(payload.get("messages"), list):
                            snapshot = True
                            saved_at = _as_ts(data.get("saved_at"))
                    if snapshot and stamp - saved_at <= _SNAP_MAX_AGE_SECS:
                        continue   # a fresh stamp vetoes a stale mtime (clock/copy skew)
                    path.unlink()
                    removed += 1
                    logger.debug("session-hold: swept %s (%s, mtime %.1fh old)", path.name,
                                 "snapshot" if snapshot else "remnant",
                                 (stamp - mtime) / 3600.0)
                except Exception:  # noqa: BLE001 - one bad file stops only itself
                    continue
        except Exception as exc:  # noqa: BLE001 - housekeeping never breaks a turn
            logger.debug("session-hold: snapshot sweep failed open: %s", exc)
        return removed


# ------------------------------------------------------------ park registry

class ParkRegistry:
    """In-process handoff between the parking turn thread and /unhold."""

    def __init__(self):
        self._lock = threading.Lock()
        self._parks: Dict[str, dict] = {}

    def register(self, key: str, ev: threading.Event, entry: Optional[dict] = None) -> None:
        with self._lock:
            self._parks[key] = {"event": ev, "entry": entry}

    def release(self, key: str, entry: Optional[dict] = None) -> bool:
        with self._lock:
            park = self._parks.get(key)
            if park is None:
                return False
            owner = park["entry"]
            if entry is not None and owner is not None and owner is not entry:
                return False  # a stale park is still cleaning up an earlier hold
            # Wake the exact registered park while holding the same lock as
            # register().  Setting the event after releasing the lock allowed
            # a new API boundary to replace the entry in that window; /unhold
            # then reported success while the new park remained blocked.
            park["event"].set()
            return True

    def has_parked(self, key: str) -> bool:
        with self._lock:
            return key in self._parks

    def clear(self, key: str, ev: Optional[threading.Event] = None) -> None:
        with self._lock:
            park = self._parks.get(key)
            if park is None or (ev is not None and park.get("event") is not ev):
                return
            self._parks.pop(key, None)

    def parked_keys(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._parks)

PARKS = ParkRegistry()

# live-session agent lookup used by the interrupt poll; injected by
# __init__.py: session_key -> Optional[agent]. None = unobservable, keep polling.
_agent_finder: Callable[[str], Any] = lambda key: None


def set_agent_finder(fn: Callable[[str], Any]) -> None:
    global _agent_finder
    _agent_finder = fn


def _interrupted(key: str) -> bool:
    try:
        agent = _agent_finder(key)
        return bool(agent is not None and getattr(agent, "_interrupt_requested", False))
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------ llm_execution (park)

def make_park_middleware(state: Dict[str, dict], lock: threading.RLock,
                         store: SnapshotStore, persist: Callable[[], None],
                         keys_fn: Callable[[dict], Tuple[str, ...]],
                         park_ttl_secs: float = DEFAULT_PARK_TTL_SECS,
                         log_fn: Callable[[str], None] = lambda m: None,
                         session_id_fn: Callable[[dict], str] = lambda ctx: "",
                         ) -> Callable[..., Any]:
    """The park seam: block the turn thread at the request boundary.

    Fires on park-mode entries in phase armed (fresh /hold -> promote to held)
    or held (post-restart re-park), provided no thread is already parked for
    that key and no replay episode is pending (the llm_request middleware
    owns those frames). Strict key-ladder match only — never parks unrelated
    traffic on a guess."""

    def _fire(k: str) -> bool:
        v = state.get(k)
        return bool(v and v.get("mode", "park") == "park"
                    and not v.get("replay")
                    and v.get("phase") in {"armed", "held"}
                    and not is_expired(v)   # 老化界限：过期记录绝不再重挂
                    and not PARKS.has_parked(k))

    def _claim(ctx: dict):
        with lock:
            key = next((k for k in keys_fn(ctx) if _fire(k)), None)
            if key is None:
                return None
            e = state[key]
            fresh = e.get("phase") == "armed"
            ev = threading.Event()
            # Publish the waiter with the held state, BEFORE snapshot I/O.
            # Commands use this same lock to choose wake vs restart-replay.
            PARKS.register(key, ev, e)
            if fresh:
                e.update(phase="held", held_at=time.time())
            e["parked_at"] = time.time()
            # 绑定完整耐久会话 id（B1）: 回放/删除清理都按它做完整标识相等,
            # 不再靠路由键尾段模糊认领。宿主没给信号时留空（回放宁缺毋滥）。
            sid = str(session_id_fn(ctx) or "")
            if sid:
                e["bound_session_id"] = sid
            persist()
            return key, e, fresh, ev

    def llm_execution(request: Dict[str, Any] = None, next_call: Callable = None,
                      **ctx: Any) -> Any:
        _park_next_called = [False]
        if next_call is not None:
            _park_downstream = next_call
            def _park_marked_next(_req: Any = None) -> Any:
                _park_next_called[0] = True
                return _park_downstream(_req)
            next_call = _park_marked_next
        if request is None or next_call is None or not isinstance(request, dict):
            return next_call(request) if next_call else None
        try:
            if _is_replay(request):
                return next_call(request)  # a swapped frame — never re-park it
            claim = _claim(ctx)
            if claim is None:
                return next_call(request)
            key, e, fresh, ev = claim

            outcome = "interrupt"
            try:
                if ev.is_set():
                    outcome = "unhold"
                elif not _interrupted(key):
                    # Fresh holds replace stale snapshots; restart re-parks preserve
                    # the pre-restart snapshot with otherwise unpersisted rounds.
                    ok = (store.rearm(key, request) if fresh
                          else store.ensure(key, request) != "failed")
                    if ev.is_set():
                        outcome = "unhold"
                    elif not ok:
                        outcome = "snapshot-failed"
                    else:
                        log_fn(f"parked at the API boundary (session {key})")
                        deadline = time.monotonic() + park_ttl_secs
                        outcome = "unhold"
                        while not ev.wait(POLL_SECS):
                            if _interrupted(key):
                                outcome = "interrupt"
                                break
                            if time.monotonic() > deadline:
                                outcome = "ttl"
                                break
            finally:
                with lock:
                    # Keep the registry slot until the shared snapshot path is
                    # clean; otherwise an old turn could delete a new snapshot.
                    try:
                        store.discard(key)
                        if state.get(key) is e and e.get("phase") == "held":
                            if ev.is_set() or outcome == "unhold":
                                e.update(phase="released", mode=None)
                            elif outcome == "interrupt":
                                e.update(phase="idle", mode=None)
                            else:
                                e.update(mode="toolblock")
                                if outcome == "ttl":
                                    e["park_expired"] = True
                            persist()
                    finally:
                        PARKS.clear(key, ev)
            if outcome == "snapshot-failed":
                log_fn(f"request for {key} is not snapshot-safe; fell back to tool-block pause")
            elif outcome == "ttl":
                log_fn(f"park TTL expired for {key}; degrading to tool-block")
            log_fn(f"park released ({outcome}) — handing the request to the provider")
            return next_call(request)
        except Exception as exc:  # noqa: BLE001 - never break a turn from here
            logger.warning("session-hold park failed open: %s", exc)
            if _park_next_called[0]:
                # next_call already ran: this is the provider's own failure,
                # wrapped by the chain's _DownstreamExecutionError. The chain's
                # next_call is single-use — a retry below would mask the true
                # error with a contract RuntimeError (antigravity:// 2026-10-29).
                # Re-raise; the frame unwraps it back to the original exception.
                raise
            try:
                return next_call(request)
            except Exception:  # noqa: BLE001
                raise
    return llm_execution


# ----------------------------------------------- llm_request (restart replay)

def make_request_replay_middleware(state: Dict[str, dict], lock: threading.RLock,
                                   store: SnapshotStore,
                                   keys_fn: Callable[[dict], Tuple[str, ...]],
                                   persist: Callable[[], None] = lambda: None,
                                   log_fn: Callable[[str], None] = lambda m: None,
                                   session_id_fn: Callable[[dict], str] = lambda ctx: "",
                                   ) -> Callable[..., Any]:
    """The replay seam. While an entry is HELD with replay == "pending" (set
    by /unhold after a restart), this session's outgoing requests become pure
    appends onto the frozen payload; the episode self-closes via the
    post_api_request observer (model's final answer -> hold released).
    Synthetic kickoff user rows never reach the model during an episode and
    are stripped from pass-through frames too. Anomaly (missing snapshot,
    wire-shape change, shrunken history, real user message arriving, frame
    budget) ends the episode fail-open — released, never stuck held: /unhold
    already expressed the resume intent, so the worst case degrades to the
    reconstructed-history continuation, not a re-pause."""

    episodes: Dict[str, dict] = {}  # key -> {"count": n, "l1": int}

    def llm_request(request: Dict[str, Any] = None, **ctx: Any) -> Optional[dict]:
        try:
            if not isinstance(request, dict) or _is_replay(request):
                return None
            field = _messages_field(request)
            if field is None:
                return None
            live: List[Any] = request[field]

            def _strip_our_kick() -> Optional[dict]:
                # ONLY our own kickoff rows: core's crash auto-continue note
                # is load-bearing for the model when no hold is in play.
                keep = [m for m in live
                        if not (isinstance(m, dict) and m.get("role") == "user"
                                and _content_text(m).startswith(KICK_PREFIX))]
                if len(keep) == len(live):
                    return None
                out = copy.deepcopy(request)
                out[field] = keep
                return {"request": out}

            with lock:
                keys = list(keys_fn(ctx))
                key = next((k for k in keys
                            if state.get(k) and state[k].get("phase") == "held"
                            and state[k].get("replay") == "pending"), None)
                # B1: 认领回注必须完整会话标识相等。条目在 park 时绑定了耐久
                # session_id（bound_session_id）; 当前请求的耐久 id 与之不符, 或
                # 宿主根本没给耐久信号 → 宁缺毋滥, 绝不把冻结上下文回注进别的会话。
                if key is not None:
                    bound = str(state[key].get("bound_session_id") or "")
                    cur = str(session_id_fn(ctx) or "")
                    if bound and cur != bound:
                        key = None
            if key is None:
                return _strip_our_kick()
            if int(episodes.get(key, {}).get("count", 0)) >= REPLAY_FRAME_CAP:
                return _strip_our_kick()

            def _end(reason: str) -> None:
                store.discard(key)
                episodes.pop(key, None)
                with lock:
                    e = state.get(key)
                    if e is not None:
                        # the pause intent is honored (a /unhold initiated every
                        # episode): end fully released, never stuck held. The
                        # live frame passes through UNtouched — the kickoff row
                        # stays visible so the model retains its resume cue.
                        e.update(replay=None, phase="released", mode=None)
                        persist()
                log_fn(f"replay episode for {key} ended ({reason}); hold released")
                return None

            if is_expired(state.get(key)):
                # 老化界限：过期的 held 记录不再驱动回放，剧集就地收尾
                return _end("hold record expired (aging bound)")

            snap = store.load(key)
            if snap is None:
                return _end("snapshot missing/stale")
            if str(snap.get("field") or "") != field:
                return _end("wire-shape changed")
            frozen: List[Any] = snap["messages"]
            ep = episodes.get(key)
            # B3: 回放按暂停代次。每个剧集记下它所属暂停的 armed_at（代次标识）;
            # 条目被重新武装（新代次）后, 旧剧集不得复用其上下文窗口——就地丢弃,
            # 从帧1重新开始。旧结案会话的残留剧集同样在这里被新代次顶掉。
            gen = _as_ts(state.get(key, {}).get("armed_at"))
            if ep is not None and _as_ts(ep.get("gen")) != gen:
                episodes.pop(key, None)
                ep = None

            if ep is None:
                # ---- frame 1. The live tail row is this turn's prompt: a
                # synthetic kickoff -> replay pure frozen (the resume request
                # is swallowed; the model never sees "please continue"). A
                # REAL user message -> replay frozen + that message, so the
                # pause releases AND the model reads what the user just said.
                tail = live[-1] if live else None
                keep_tail = (isinstance(tail, dict) and tail.get("role") == "user"
                             and not _is_synth_kickoff(tail))
                replay_msgs = list(frozen) + ([tail] if keep_tail else [])
                patched = copy.deepcopy(request)
                patched[field] = replay_msgs
                patched = _stamp_replay(patched)
                episodes[key] = {"count": 1, "l1": len(live), "gen": gen}
                log_fn(f"replayed frozen context (frame 1{', +user message' if keep_tail else ''})"
                       f" into session {key}")
                return {"request": patched}

            # ---- frame N: frozen prefix + the loop's appends after frame 1
            l1 = ep.get("l1")
            if not isinstance(l1, int) or len(live) < l1:
                return _end("history shrank or was rebuilt (compaction/takeover)")
            appended = live[l1:]
            if any(isinstance(m, dict) and m.get("role") == "user"
                   and not _is_synth_kickoff(m) for m in appended):
                return _end("a real user message arrived; replay yielded to it")
            assistants = sum(1 for m in appended
                             if isinstance(m, dict) and m.get("role") == "assistant")
            if assistants > REPLAY_FRAME_CAP:
                return _end("replay frame budget spent")
            replay_msgs = list(frozen) + list(appended)
            patched = copy.deepcopy(request)
            patched[field] = replay_msgs
            patched = _stamp_replay(patched)
            ep["count"] = int(ep.get("count", 0)) + 1
            log_fn(f"replayed frozen context frame {ep['count']} into session {key}")
            return {"request": patched}
        except Exception as exc:  # noqa: BLE001
            logger.debug("session-hold replay failed open: %s", exc)
            return None

    llm_request.episodes = episodes  # exposed for tests
    return llm_request


def close_replay_episode(state: Dict[str, dict], lock: threading.RLock,
                         store: SnapshotStore, keys: Tuple[str, ...],
                         persist: Callable[[], None],
                         log_fn: Callable[[str], None] = lambda m: None) -> bool:
    """post_api_request observer entry: a replayed-pending turn produced a
    final assistant answer (no tool calls) — the held work concluded. Release
    the hold, end the episode, discard the snapshot."""
    with lock:
        for k in keys:
            e = state.get(k)
            if e and e.get("phase") == "held" and e.get("replay") == "pending":
                e.update(phase="released", replay=None, mode=None)
                persist()
                store.discard(k)
                log_fn(f"replay episode for {k} completed; hold released")
                return True
    return False
