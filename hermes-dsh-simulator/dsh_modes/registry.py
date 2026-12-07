# -*- coding: utf-8 -*-
"""Per-session mode state (in-memory) + turn tracker.

The in-memory map is the hot path (the same process that dispatches
``/dshsim`` later builds the LLM requests, so a dict is enough for a
session's lifetime). Persistence lives in ``state.py``: every take-over is
recorded in ``$HERMES_HOME/dshsim-sessions.json``, registration re-arms all
stored sessions (``state.hydrate``), and the llm_request middleware
re-asserts both the mode and the ``[DSHSIM]`` label per request — a backend
restart no longer drops take-overs. ``/dshsim optout`` remains available at
all times regardless.

Modes are keyed by the session's ``session_id`` — the SAME identity the
llm_request middleware and pre_tool_call guard receive (``agent.session_id``).
The ``/dshsim`` command opts into the host-fed ``session_id`` kwarg
(``plugin_command_dispatch.invoke_plugin_command``); the legacy route-key
ladder (``sessions.resolve_session``) is only a fallback for surfaces that
feed no ``session_id``. Keying by the route key (``agent:...:dm:...``) while
the middleware reads ``agent.session_id`` (``local-<sha256>``) never matched
under the authority architecture — both sides must use ``session_id``.
"""

from __future__ import annotations

import threading

MODE_MINIMAL = "minimal"

_lock = threading.RLock()
_modes: dict = {}
_turn_seen: set = set()
# route-key -> session_id alias, so a legacy/hydrate record keyed by the route
# key still resolves to the mode the middleware looks up by session_id.
_aliases: dict = {}


def set_mode(session_key: str, mode: str, *, alias: str = "") -> None:
    if not session_key:
        return
    with _lock:
        _modes[session_key] = mode
        if alias and alias != session_key:
            _aliases[alias] = session_key


def clear_mode(session_key: str) -> bool:
    """Returns True when a mode was previously set for this session.

    Clears the key, every alias pointing at it, and the reverse-alias targets
    (the command registers both identities mutually, so clearing one must drop
    the other too — otherwise get_mode still resolves through the surviving alias).
    """
    with _lock:
        targets = {session_key}
        for a, t in list(_aliases.items()):
            if a == session_key:
                targets.add(t)
            if t == session_key:
                targets.add(a)
        hit = False
        for t in targets:
            if _modes.pop(t, None) is not None:
                hit = True
        for a, t in list(_aliases.items()):
            if a in targets or t in targets:
                _aliases.pop(a, None)
                hit = True
        return hit


def get_mode(session_key: str):
    if not session_key:
        return None
    with _lock:
        mode = _modes.get(session_key)
        if mode is None:
            target = _aliases.get(session_key)
            if target:
                mode = _modes.get(target)
        return mode


def mark_turn_seen(session_key: str) -> None:
    """A real LLM request was built for this session -> it is no longer 'message-less'."""
    if not session_key:
        return
    with _lock:
        _turn_seen.add(session_key)


def turn_seen(session_key: str) -> bool:
    if not session_key:
        return False
    with _lock:
        return session_key in _turn_seen


def snapshot() -> dict:
    with _lock:
        return {"modes": dict(_modes), "turns_seen": sorted(_turn_seen)}