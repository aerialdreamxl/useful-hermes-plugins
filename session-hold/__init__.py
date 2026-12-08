"""session-hold: /hold pauses the session; /unhold resumes WITHOUT the user
typing "continue" — and the pause survives a restart. v2 makes the pause
invisible to the model wherever possible.

Modes (per session entry; the durable state lives in
$HERMES_HOME/session-hold/state.json + frozen/<sha1>.json):

- PARK (default, live process): the `llm_execution` middleware holds the final
  provider request at the next API boundary and blocks the turn thread; /unhold
  hands the SAME request to the provider. The model sees one slow call — no
  wrap-up message, no resume note, no trace of the pause. If the process dies
  while parked, the durable snapshot lets /unhold after a restart replay frame
  1 with the frozen message rows byte-exactly via the `llm_request` middleware
  (the request envelope/params are rebuilt live — this is a message replay,
  not a verbatim request restore). Records age out: a held/park entry older
  than freeze.HELD_MAX_AGE_SECS is expired and never re-parks/replays again.
- TOOL-BLOCK (v1, fallback): used when park is disabled (config), the request
  is not snapshot-safe, or a replay episode hit an anomaly. `pre_tool_call`
  blocks tools with a wrap-up directive; /unhold kicks a continuation turn whose
  kickoff note the replay layer normally swallows from the model's view.

Commands: /hold [off|status|<key>], /unhold [<key>]. (/pause and /resume are
built-in registry commands; register_command refuses name conflicts.)

Hard rules honored: never touches the gateway's running-agent escape hatches;
fail-open everywhere except the intentional hold blocks; middleware callbacks
run inline (no per-callback timeout, verified plugins_dispatch.py) which is
what makes park legal — and why every park path is wrapped in try/except with
a next_call() escape.
"""
from __future__ import annotations

import importlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

try:  # package import (hermes loads dir plugins as packages); flat-import fallback
    from . import freeze as _freeze
except ImportError:  # pragma: no cover
    import freeze as _freeze  # type: ignore

PLUGIN_ID = "session-hold"
logger = logging.getLogger(f"hermes.plugins.{PLUGIN_ID}")

# 过期机（armed TTL + held 老化界限）单一事实来源在 freeze.is_expired

HOLD_MESSAGE = (
    "\u23f8 SESSION HOLD \u2014 the user paused this session with /hold. This tool call "
    "has been refused. Do NOT call any other tool or take any side-effecting action for "
    "the rest of this turn. Write a short summary (2-4 lines) of what you were doing and "
    "what remains, then end the turn and wait."
)

def _resume_note(task_note: str) -> str:
    tail = f"\nThe task that was interrupted: {task_note}" if task_note else ""
    return (
        "[System note: The user released the /hold pause on this session. If the previous "
        "turn left work unfinished, resume it immediately from where it stopped \u2014 check "
        f"the current state first, then continue WITHOUT asking for confirmation to proceed.{tail}]"
    )

# ---------------------------------------------------------------- state store

_ctx_ref: list = []
_lock = threading.RLock()
_state: Dict[str, dict] = {}   # key -> {phase, turn_id, task_note, armed_at, ...}
_loaded = False


def _home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _state_path() -> Path:
    return _home() / "session-hold" / "state.json"


def _persist_locked() -> None:
    """Write the durable state; caller holds _lock. Never raises. Uses the same
    atomic writer the core turn-marker store uses (Windows-safe)."""
    try:
        from utils import atomic_json_write
        # GC dead entries: released/idle with nothing pending behind them
        for k in [k for k, v in _state.items()
                  if v.get("phase") in {"idle", "released"}
                  and not v.get("resume_note") and not v.get("replay")]:
            _state.pop(k)
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json_write(path, dict(_state), indent=None, mode=0o600)
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s: persist failed: %s", PLUGIN_ID, exc)


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, dict):
                    _state[k] = v
        # 过期机（统一状态机，freeze.is_expired）：armed 从未触发超时 +
        # held/park 老化界限，一并清理（本进程仍有 parked 线程的键跳过）。
        if _freeze.reap_expired(_state):
            _persist_locked()
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s: state load failed: %s", PLUGIN_ID, exc)


def _entry(key: str) -> Optional[dict]:
    with _lock:
        _load()
        # 老化界限：过期记录不再用于重挂/状态展示，统一清理（活动 parked 除外）
        if _freeze.reap_expired(_state, _SNAPSTORE):
            _persist_locked()
        return _state.get(key)

# ---------------------------------------------------------- session key resolve

def _approval_key() -> str:
    try:
        from tools.approval import get_current_session_key
        return str(get_current_session_key(default="") or "")
    except Exception:  # noqa: BLE001
        return ""


def _cli_ref():
    try:
        if _ctx_ref:
            ref = getattr(getattr(_ctx_ref[0], "_manager", None), "_cli_ref", None)
            if ref is not None:
                return ref
    except Exception:  # noqa: BLE001
        pass
    # The stored ctx can be a pre-reload one whose manager was torn down (its
    # _cli_ref comes back None or the attribute walk raises): ask the live
    # plugin manager once before giving up.
    try:
        from hermes_cli.plugins import get_plugin_manager
        return getattr(get_plugin_manager(), "_cli_ref", None)
    except Exception:  # noqa: BLE001
        return None


def _tui_server():
    try:
        srv = importlib.import_module("tui_gateway.server")
        sessions = getattr(srv, "_sessions", None)
        return srv if isinstance(sessions, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _resolve_key() -> Tuple[str, str]:
    """Best-effort (key, kind) for the session the user means while running a
    slash command OUTSIDE a turn (RPC/input thread: no approval contextvar).
    kind: explicit|approval|cli|tui-single|tui-idle|tui-recent|tui-busy|none."""
    key = _approval_key()
    if key:
        return key, "approval"
    cli = _cli_ref()
    if cli is not None:
        k = str(getattr(cli, "session_id", "") or "")
        if k:
            return k, "cli"
    srv = _tui_server()
    if srv is not None:
        recs = [s for s in list(srv._sessions.values()) if isinstance(s, dict)]
        running = [str(s.get("session_key") or "") for s in recs if s.get("running")]
        running = [k for k in running if k]
        if len(running) == 1:
            return running[0], "tui-single"
        if len(running) > 1:
            return "", "tui-busy"
        # nothing running: single-window desktop is unambiguous; otherwise the
        # most recently touched chat is the one the user is typing in.
        keyed = [str(s.get("session_key") or "") for s in recs]
        keyed = [k for k in keyed if k]
        if len(keyed) == 1:
            return keyed[0], "tui-idle"
        if len(keyed) > 1:
            best = max(recs, key=lambda s: _as_float(s.get("last_active")))
            return str(best.get("session_key") or ""), "tui-recent"
    return "", "none"


def _as_float(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0

# ------------------------------------------------------------- v2 singletons

_SNAPSTORE = _freeze.SnapshotStore(lambda: _home() / "session-hold")


def _mw_keys(ctx: dict) -> Tuple[str, ...]:
    """Key ladder for middleware ctx (same shape as hooks: routing key first,
    then the ephemeral task uuid, then the durable agent session id)."""
    return _turn_keys(str((ctx or {}).get("task_id") or ""),
                      str((ctx or {}).get("session_id") or ""))


def _ctx_session_id(ctx: dict) -> str:
    """宿主在 middleware/钩子 ctx 里给的耐久会话 id（agent.session_id, 见
    turn_api_call.py / turn_api_request.py 的 session_id= 传参）——这是完整会话
    标识, 不是路由键尾段。查不到返回 ""（调用方宁缺毋滥）。"""
    return str((ctx or {}).get("session_id") or "")


def _mw_log(msg: str) -> None:
    logger.info("%s: %s", PLUGIN_ID, msg)


def _find_agent(key: str):
    """Live agent object for a routing key (park's interrupt poll). None =
    unobservable; the poll keeps waiting rather than guessing."""
    try:
        srv = _tui_server()
        if srv is not None:
            for s in list(srv._sessions.values()):
                if isinstance(s, dict) and s.get("session_key") == key:
                    ag = s.get("agent")
                    if ag is not None:
                        return ag
        cli = _cli_ref()
        if cli is not None and key and key == str(getattr(cli, "session_id", "") or ""):
            return getattr(cli, "agent", None)
    except Exception:  # noqa: BLE001
        pass
    return None


def _park_persist() -> None:
    """persist callback handed to freeze.py (it mutates _state under _lock)."""
    _persist_locked()


# ----------------------------------------------------------------- hooks

def _turn_keys(task_id: str = "", session_id: str = "") -> Tuple[str, ...]:
    """Candidate routing keys for an in-turn hook call, in ladder order (same
    shape smart-terminal-cwd proved on desktop: approval contextvar = routing
    session_key during a turn; task_id may be an ephemeral per-turn uuid;
    session_id = the durable agent session id)."""
    return tuple(dict.fromkeys(k for k in
                               (_approval_key(), str(task_id or ""), str(session_id or "")) if k))


def _lookup_entry(keys: Tuple[str, ...]) -> Optional[dict]:
    with _lock:
        _load()
        # 过期机同样作用于钩子路径：老化记录不再命中（本进程 parked 线程持有的键除外）
        if _freeze.reap_expired(_state, _SNAPSTORE):
            _persist_locked()
        for k in keys:
            if (e := _state.get(k)):
                return e
    return None


def _make_pre_tool_call() -> Callable[..., Optional[dict]]:
    def _pre_tool_call(tool_name: str = "", args: Optional[dict] = None,
                       session_id: str = "", task_id: str = "", turn_id: str = "",
                       **_: Any) -> Optional[dict]:
        try:
            with _lock:
                # 过期机走 _lookup_entry 统一入口：老化记录不再命中钩子
                e = _lookup_entry(_turn_keys(task_id, session_id))
                if not e:
                    return None
                phase = e.get("phase")
                if phase in {"armed", "held"} and e.get("mode", "park") == "park":
                    # PARK mode owns the pause at the API boundary (freeze.py):
                    # tools keep flowing — which is literally "pause AFTER the
                    # next tool call": the tool runs, and the model never gets
                    # to see its result until /unhold.
                    return None
                if phase == "armed":
                    e.update(phase="held", turn_id=turn_id, held_at=time.time(),
                             last_tool=tool_name)
                    _persist_locked()
                    return {"action": "block", "message": HOLD_MESSAGE}
                if phase == "held":
                    # Sticky by design: the pause spans turns AND restarts and is
                    # released only by /unhold (or /hold off). Blocks every tool
                    # in every turn of this session key until then.
                    e["last_tool"] = tool_name
                    return {"action": "block", "message": HOLD_MESSAGE}
            return None
        except Exception as exc:  # noqa: BLE001 - fail-open; hold is advisory safety, not a lock
            logger.warning("%s: pre_tool_call failed: %s", PLUGIN_ID, exc)
            return None
    return _pre_tool_call


def _make_pre_llm_call() -> Callable[..., Optional[dict]]:
    def _pre_llm_call(session_id: str = "", task_id: str = "", user_message: Any = None,
                      **_: Any) -> Optional[dict]:
        try:
            note = ""
            with _lock:
                # 过期机统一入口（老化记录先清再查，不再驱动钩子）
                e = _lookup_entry(_turn_keys(task_id, session_id))
                if e is None:
                    return None
                # remember a compact task anchor for hold/resume messages
                text = user_message if isinstance(user_message, str) else str(
                    (user_message or {}).get("content", "") if isinstance(user_message, dict) else "")
                if text and not text.lstrip().startswith("[System") and not text.lstrip().startswith("/"):
                    e["task_note"] = text[:400]
                if e.get("resume_note"):
                    e.pop("resume_note")
                    note = _resume_note(str(e.get("task_note") or ""))
                    _persist_locked()
            return {"context": note} if note else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s: pre_llm_call failed: %s", PLUGIN_ID, exc)
            return None
    return _pre_llm_call

# ------------------------------------------------------------ kick channels

def _kick_tui(srv, key: str, note: str) -> bool:
    """Synthesize a continuation turn on desktop/TUI, mirroring core's
    session_auto_continue._maybe_schedule_auto_continue kickoff. Thread-guarded,
    best-effort; True when the kick was scheduled."""
    sid, session = None, None
    for cand_sid, s in list(srv._sessions.items()):
        if isinstance(s, dict) and s.get("session_key") == key:
            sid, session = cand_sid, s
            break
    if session is None or session.get("running"):
        return False

    def _run() -> None:
        rid = f"__hold_resume__{int(time.time() * 1000)}"
        claim = None
        # 对齐宿主 session_auto_continue kickoff（v0.23.6）：Stop 取消闸 +
        # _notif_turn_claim 认领协议 + retirement 追踪。旧写法缺这三样：
        # ①用户 Stop 后仍合成续跑轮；②失败路径裸清 running 可砸并发用户轮；
        # kick 线程不被 backend retirement 追踪。
        try:
            from tui_gateway.session_notifications import _notif_release_claim
        except Exception:  # noqa: BLE001
            _notif_release_claim = None
        try:
            try:
                srv._start_agent_build(sid, session)
                err = srv._wait_agent(session, rid, timeout=120.0)
            except Exception:  # noqa: BLE001
                err = {"error": {"message": "agent build failed"}}
            if err:
                _flag_resume_note(key, note)
                return
            with session["history_lock"]:
                if (session.get("running") or session.get("_turn_cancel_requested")
                        or session.get("_finalized")):
                    _flag_resume_note(key, note)
                    return
                session["running"] = True
                session["_notif_turn_claim"] = claim = object()
                session["last_active"] = time.time()
            slot = getattr(srv, "_ensure_active_session_slot", None)
            if callable(slot) and slot(sid, session) is not None:
                if _notif_release_claim is not None:
                    _notif_release_claim(session, claim)
                else:
                    with session["history_lock"]:
                        if session.get("_notif_turn_claim") is claim:
                            session["running"] = False
                            session.pop("_notif_turn_claim", None)
                _flag_resume_note(key, note)
                return
            srv._run_prompt_submit(rid, sid, session, note, display_kind="auto_continue")
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s: tui kick failed: %s", PLUGIN_ID, exc)
            if _notif_release_claim is not None:
                _notif_release_claim(session, claim)
            elif claim is not None:
                with session["history_lock"]:
                    if session.get("_notif_turn_claim") is claim:
                        session["running"] = False
                        session.pop("_notif_turn_claim", None)
            _flag_resume_note(key, note)

    # retirement 追踪：宿主 _start_session_work 先 acquire 再 spawn，worker  unwind
    # 后 release；热重载/退役期不漏。旧宿主无此接缝时回落裸线程。
    starter = getattr(srv, "_start_session_work", None)
    if callable(starter):
        if starter(_run, name="session-hold-resume", session=session) is None:
            return False
    else:
        threading.Thread(target=_run, name="session-hold-resume", daemon=True).start()
    return True


def _flag_resume_note(key: str, note: str) -> None:
    with _lock:
        _load()
        e = _state.setdefault(key, {"phase": "idle"})
        e["resume_note"] = note
        _persist_locked()


def _kick_cli(key: str, note: str) -> bool:
    cli = _cli_ref()
    q = getattr(cli, "_pending_input", None) if cli is not None else None
    try:
        if q is not None:
            # 目标绑定校验：CLI 队列属于 cli.session_id 这个会话。若 /unhold 的
            # 目标键与之不符，绝不把续跑提示静默塞进别的会话——返回 False 让
            # 调用方退回 _flag_resume_note（按正确的 key 落账，等目标会话自己触发）。
            cli_key = str(getattr(cli, "session_id", "") or "")
            if cli_key and key and cli_key != key:
                logger.warning("%s: cli kick refused for %s (cli session is %s)",
                               PLUGIN_ID, key, cli_key)
                return False
            q.put(note)
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s: cli kick failed: %s", PLUGIN_ID, exc)
    return False


def _make_post_api_request() -> Callable[..., None]:
    """Close a park-replay episode: when the replayed-pending turn produces a
    final answer (no tool calls), the held work concluded — release the hold
    and discard the snapshot. Tool-block episodes are released by /unhold
    directly and are not touched here."""
    def _post_api_request(assistant_message: Any = None, session_id: str = "",
                          task_id: str = "", **_: Any) -> None:
        try:
            if _freeze.assistant_has_tool_calls(assistant_message):
                return
            with _lock:
                _load()
                for k in _turn_keys(task_id, session_id):
                    if _state.get(k, {}).get("replay") == "pending":
                        _freeze.close_replay_episode(
                            _state, _lock, _SNAPSTORE, (k,), _persist_locked)
                        return
        except Exception as exc:  # noqa: BLE001 - observer, always fail-open
            logger.debug("%s: post_api_request failed open: %s", PLUGIN_ID, exc)
    return _post_api_request


def _on_session_delete(session_id: str = "", reason: str = "", deleted_ids=None,
                       **_: Any) -> None:
    """删会话连带清它的 hold 状态与冻结快照（防孤儿快照重放旧对话）。
    宿主 VALID_HOOKS 含 on_session_delete（hermes_cli/plugins.py 闭集, 提交后派发）,
    直接订阅即可, 无需改宿主。只认 delete/prune（archive 可恢复, 不清）。
    匹配口径=完整标识相等: 状态键本身, 或条目绑定的耐久会话 id（bound_session_id）。
    本进程仍有 parked 线程的键跳过（其生命周期归 park 循环, 强清会砸阻塞中的回合）。"""
    try:
        if reason not in ("delete", "prune"):
            return
        ids = {str(x) for x in (deleted_ids or [session_id]) if x}
        if session_id:
            ids.add(str(session_id))
        if not ids:
            return
        with _lock:
            _load()
            changed = False
            for k in list(_state):
                e = _state.get(k) or {}
                bound = str(e.get("bound_session_id") or "")
                if k in ids or (bound and bound in ids):
                    if _freeze.PARKS.has_parked(k):
                        continue  # 活动 parked 键归 park 循环管, 不在这里强清
                    _state.pop(k, None)
                    _SNAPSTORE.discard(k)
                    changed = True
            if changed:
                _persist_locked()
    except Exception as exc:  # noqa: BLE001 - housekeeping never breaks a delete
        logger.debug("%s: on_session_delete cleanup failed open: %s", PLUGIN_ID, exc)

# ------------------------------------------------------------ commands

def _status_line(key: str) -> str:
    e = _entry(key) if key else None
    if not e:
        return f"\u25cf {key or '(no session resolved)'}: idle"
    bits = [f"\u25cf {key}: {e.get('phase')}"]
    mode = e.get("mode", "park")
    if mode == "park":
        bits.append("park @ API boundary" if key in _freeze.PARKS.parked_keys()
                    else "park (arms at next API call)")
    else:
        bits.append("tool-block")
    if e.get("replay") == "pending":
        bits.append("restart-replay queued for next turn")
    if e.get("last_tool"):
        bits.append(f"blocked at `{e['last_tool']}`")
    if e.get("resume_note"):
        bits.append("continuation queued for next turn")
    return " \u2014 ".join(bits)


def _arm_locked(key: str, kind: str) -> None:
    # Re-arming replaces the state dict: its identity is the park generation.
    e = _state.get(key, {})
    _freeze.PARKS.release(key, e)
    # 新代次不继承旧快照: 旧结案/旧暂停的冻结上下文不得被新暂停复用（B3）。
    # park 循环自己会在落新快照前 rearm, 这里先清掉磁盘上的旧代次件。
    _SNAPSTORE.discard(key)
    stale = {"resume_note", "held_at", "parked_at", "replay", "last_tool", "park_expired",
             "bound_session_id"}
    _state[key] = {k: v for k, v in e.items() if k not in stale}
    _state[key].update(phase="armed", armed_at=time.time(), armed_kind=kind, mode="park")
    _persist_locked()


def _make_hold_command() -> Callable[[str], str]:
    def _hold(raw_args: str = "") -> str:
        arg = (raw_args or "").strip()
        with _lock:
            _load()
        if arg.lower() in {"off", "cancel", "disarm"} or arg.lower().startswith(
                ("off ", "cancel ", "disarm ")):
            explicit = arg.partition(" ")[2].strip()
            key = explicit or _resolve_key()[0]
            if not key:
                return "\u26a0 could not resolve the session; pass /hold off <session_key>."
            with _lock:  # pop+persist as one critical section (park reads _state too)
                _load()
                e = _state.pop(key, None)
                if not _freeze.PARKS.release(key, e) and not _freeze.PARKS.has_parked(key):
                    _SNAPSTORE.discard(key)  # otherwise the waking turn owns cleanup
                if e:
                    _persist_locked()
                    return f"\u25cf hold disarmed for {key}"
            return "\u25cf no active hold to disarm."
        if arg.lower() == "status" or arg == "":
            key, kind = _resolve_key()
            if kind == "tui-busy":
                return ("\u26a0 multiple sessions are running \u2014 target one explicitly: "
                        "/hold <session_key>")
            if kind == "none":
                return "\u26a0 could not resolve the current session; pass /hold <session_key>."
            if arg.lower() == "status":
                return _status_line(key)
            if not key:
                return "\u26a0 could not resolve the current session; pass /hold <session_key>."
            with _lock:  # arm atomically: park middleware reads/writes _state too
                _load()
                _arm_locked(key, kind)
            return (f"\u23f8 Hold armed on {key}. The session pauses at the next API call "
                    "— the model never learns a pause happened. Release later with /unhold "
                    "(works even after a restart).")
        # explicit session key form
        with _lock:
            _load()
            _arm_locked(arg, "explicit")
        return f"\u23f8 Hold armed on {arg}."
    return _hold


def _make_unhold_command() -> Callable[[str], str]:
    def _unhold(raw_args: str = "") -> str:
        arg = (raw_args or "").strip()
        key = arg or _resolve_key()[0]
        if not key:
            return "\u26a0 could not resolve the session; pass /unhold <session_key>."
        with _lock:
            _load()
            # 过期机统一入口：老化记录先清（含其快照），再判定
            if _freeze.reap_expired(_state, _SNAPSTORE):
                _persist_locked()
            e = _state.get(key)
            if not e or (e.get("phase") not in {"armed", "held"} and not e.get("resume_note")):
                return (f"\u25cf no active hold on {key} (an expired pause, if there was "
                        f"one, was cleaned up — the session runs normally).")
            was = e.get("phase")
            had_note = bool(e.get("resume_note"))
            task_note = str(e.get("task_note") or "")
            # Choose wake, replay or disarm under the same lock as park publication.
            if _freeze.PARKS.release(key, e):
                return (f"\u25b6 {key} resumed — the parked API call continues; "
                        "the model never sees the pause.")
            park_mode = was == "held" and e.get("mode", "park") == "park"
            replayed = bool(park_mode and _SNAPSTORE.load(key))
            if replayed:
                e["replay"] = "pending"
                e.pop("resume_note", None)
                _persist_locked()
            elif not had_note:
                e["phase"] = "idle"
                _persist_locked()
        if replayed:
            tail = f" The task that was in flight: {task_note}" if task_note else ""
            note = (_freeze.KICK_PREFIX + " A /hold pause was released for this session"
                    " and the paused request resumes automatically." + tail)
            srv = _tui_server()
            if srv is not None and _kick_tui(srv, key, note):
                # 诚实措辞：回放的是冻结的会话消息序列（messages/input），
                # 模型/工具等请求参数按当前会话重建——不是原请求逐字恢复。
                return (f"\u25b6 {key} resumed — the frozen conversation replays on the next "
                        "turn (message rows byte-exact; live model/tool params). The model "
                        "should see one continuous run.")
            # no live session: replay still fires when the user opens the chat
            # and sends ANYTHING (frame 1 = frozen + their message).
            return (f"\u25b6 {key}: replay armed. Open the session and send anything — "
                    "the frozen conversation messages resume seamlessly (your message is "
                    "kept). Note: only the message rows are replayed, not the exact request.")
        # 3) v1 tool-block semantics (armed-never-fired, park without a usable
        # snapshot, or an expired record): clear + kick note.
        missing_snap = park_mode
        if missing_snap:
            # 缺快照（从未落盘/已过期被清扫）：诚实提示，不假装能逐字恢复
            logger.info("%s: no usable snapshot for %s; degrading to continuation turn",
                        PLUGIN_ID, key)
        note = _resume_note(task_note)

        srv = _tui_server()
        if srv is not None and _kick_tui(srv, key, note):
            extra = (" Note: no usable snapshot was found, so this resumes as a "
                     "continuation turn, not a byte-exact request restore."
                     if missing_snap else "")
            return f"\u25b6 Hold released \u2014 {key} is resuming now (no typing needed).{extra}"
        if _kick_cli(key, note):
            return (f"\u25b6 Hold released \u2014 continuation queued; CLI will run it as soon as "
                    f"it accepts input." + (" (No snapshot to replay — this is a fresh "
                    "continuation, not an exact restore.)" if missing_snap else ""))
        _flag_resume_note(key, note)
        verb = "was already released" if had_note else f"{was} cleared"
        snap_note = (" No usable snapshot exists for this pause, so the resume is a "
                     "continuation turn with the reconstructed history — not a "
                     "byte-exact request restore." if missing_snap else "")
        return (f"\u25b6 {verb}. No live session found to auto-kick \u2014 the continuation is "
                "queued as a one-shot: the next message in this session resumes the held work "
                f"automatically (open the chat and send anything, e.g. `/unhold` again).{snap_note}")
    return _unhold

# ------------------------------------------------------------------ register

def register(ctx) -> None:
    # In-place replace, never append: a hot reload must repoint the ONE slot,
    # otherwise _cli_ref()/_find_agent() keep reading the first, now-dead ctx.
    _ctx_ref[:] = [ctx]
    ctx.register_hook("pre_tool_call", _make_pre_tool_call())
    ctx.register_hook("pre_llm_call", _make_pre_llm_call())
    ctx.register_hook("post_api_request", _make_post_api_request())
    # 删会话连带清 hold 快照（B2）: 宿主 VALID_HOOKS 闭集已含 on_session_delete,
    # 提交后派发（session_retention.emit_session_deleted）, 直接订阅, 不改宿主。
    ctx.register_hook("on_session_delete", _on_session_delete)
    _freeze.set_agent_finder(_find_agent)
    # load()-time TTL housekeeping: expired orphans in frozen/ (a snapshot
    # whose session never came back) are reaped here, throttled per process;
    # expired armed/held records are dropped from the durable state first so
    # an aged hold can neither re-park nor leave its snapshot behind.
    with _lock:
        _load()
        if _freeze.reap_expired(_state, _SNAPSTORE):
            _persist_locked()
        # B2 惰性兜底: on_session_delete 钩子是主清理路, 但删除发生时本进程可能
        # 没在跑（钩子派不到）。加载时扫一遍 frozen/, 状态里已无对应条目的快照
        # = 孤儿（会话已删/已结案）, 丢弃防重放旧对话。活动 parked 键除外。
        for k in _SNAPSTORE.snapshot_keys():
            if k not in _state and not _freeze.PARKS.has_parked(k):
                _SNAPSTORE.discard(k)
    _SNAPSTORE.sweep()
    ctx.register_middleware(
        "llm_execution",
        _freeze.make_park_middleware(_state, _lock, _SNAPSTORE, _park_persist,
                                     _mw_keys, log_fn=_mw_log,
                                     session_id_fn=_ctx_session_id))
    ctx.register_middleware(
        "llm_request",
        _freeze.make_request_replay_middleware(_state, _lock, _SNAPSTORE,
                                               _mw_keys, _park_persist, log_fn=_mw_log,
                                               session_id_fn=_ctx_session_id))
    ctx.register_command("hold", _make_hold_command(),
                         description="Pause this session at the next API call, invisibly to "
                                     "the model (survives restarts); '/hold off' disarms, "
                                     "'/hold status' shows state",
                         args_hint="[off|status|<session_key>]")
    ctx.register_command("unhold", _make_unhold_command(),
                         description="Release a /hold pause and resume the session automatically "
                                     "\u2014 even after a Hermes restart",
                         args_hint="[<session_key>]")
    logger.info("%s: registered /hold + /unhold (park @ API boundary, durable replay)", PLUGIN_ID)
