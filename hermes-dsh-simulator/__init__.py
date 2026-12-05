# -*- coding: utf-8 -*-
"""hermes-dsh-simulator — DSH four-mode replica for Hermes Agent (minimal first).

``/dshsim minimal`` mirrors DeepSeek Harness's minimal mode for one
message-less session: the model sees exactly DSH's fixed system prompt plus the
``bash`` / ``str_replace_editor`` schemas (copied 1:1 from the DSH reference
source), silently forwarded onto Hermes' ``terminal`` and file tools.
``/dshsim optout`` restores native behavior at any time.

Take-overs are **persistent**: the session id is recorded in
``$HERMES_HOME/dshsim-sessions.json`` (see ``dsh_modes/state.py``), the plugin
re-arms every stored session at registration (so a backend restart no longer
drops the mode), taken-over session titles carry a ``[DSHSIM] `` label
(``dsh_modes/titles.py``, re-asserted per request), and optout removes both.
With no mode set the plugin never interferes: the pair is registered invisibly
(private toolset + exposure-gating check_fn) and injected per-session only
into taken-over sessions, where direct calls must pass the host's tool-call
intake validation.

All registration flows through ``register(ctx)``. Heavy imports stay inside
call time; the package root only wires modules together.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("plugin.hermes-dsh-simulator")


def register(ctx) -> None:
    from .dsh_modes import commands as commands_mod
    from .dsh_modes import constants as C
    from .dsh_modes import forward
    from .dsh_modes import guard
    from .dsh_modes import inject
    from .dsh_modes import middleware
    from .dsh_modes import state as state_mod
    from .dsh_modes import translate

    forwarders = None  # lazily built on first simulated call (heavy host imports)
    inject.bind_ctx(ctx)

    def _bash_tool(args, **kw):
        nonlocal forwarders
        if forwarders is None:
            forwarders = forward.make_forwarders()
        hosts = inject.capability_hosts(str(kw.get("session_id") or ""), "bash")
        if hosts is None:
            return ("hermes-dsh-simulator: `bash` is not callable in this session — the "
                    "host terminal tool is not live on the agent surface (or minimal mode "
                    "is no longer active). Re-issue /dshsim minimal in a new session.")
        return translate.handle_bash(args if isinstance(args, dict) else {}, kw,
                                     forward.scoped(forwarders, hosts))

    def _editor_tool(args, **kw):
        nonlocal forwarders
        if forwarders is None:
            forwarders = forward.make_forwarders()
        args = args if isinstance(args, dict) else {}
        command = str(args.get("command") or "")
        hosts = inject.capability_hosts(str(kw.get("session_id") or ""),
                                        "str_replace_editor", command)
        if hosts is None:
            if command not in ("view", "create", "str_replace", "insert"):
                # DSH answers unknown commands itself, without any host call.
                return translate.handle_editor(args, kw, forward.scoped(forwarders, frozenset()))
            return ("hermes-dsh-simulator: `%s` is not callable in this session — the host "
                    "tools it rides are not live on the agent surface (or minimal mode is no "
                    "longer active)." % command)
        return translate.handle_editor(args, kw, forward.scoped(forwarders, hosts))

    # The pair is registered under a toolset no session grants (``dshsim``)
    # with a check_fn that always returns False: that combination removes them
    # from every session's tool defs, deferred catalog, tool_call bridge,
    # payloads and validation lists (check_fn gates EXPOSURE, never
    # invocation). They become really-callable only via the per-session
    # injection in dsh_modes/inject.py — never via visible registration.
    ctx.register_tool(
        name="bash",
        toolset="dshsim",
        schema=C.active_bash_schema(),
        handler=_bash_tool,
        check_fn=inject.never_exposed,
        description=(
            "DSH minimal-mode replica of DSH's bash tool (managed by /dshsim; "
            "hidden outside minimal mode)"
        ),
        emoji="🐚",
    )
    ctx.register_tool(
        name="str_replace_editor",
        toolset="dshsim",
        schema=C.editor_schema(),
        handler=_editor_tool,
        check_fn=inject.never_exposed,
        description=(
            "DSH minimal-mode replica of DSH's str_replace_editor tool (managed by "
            "/dshsim; hidden outside minimal mode)"
        ),
        emoji="✏️",
    )
    ctx.register_command(
        "dshsim",
        commands_mod.handle,
        description="Enter/leave the DSH simulator's minimal mode for this session (message-less sessions only; optout any time)",
        args_hint="[minimal|optout]",
    )
    ctx.register_middleware("llm_request", middleware.on_llm_request)
    ctx.register_hook("pre_tool_call", guard.on_pre_tool_call)

    # Re-arm persisted take-overs: the store is the source of truth for
    # sessions under the simulator, so a backend restart keeps them taken
    # over — the middleware re-asserts mode + [DSHSIM] label per request.
    try:
        armed = state_mod.hydrate()
        if armed:
            logger.info("hermes-dsh-simulator: re-armed %d persisted take-over(s)", armed)
    except Exception:
        pass

    logger.info("hermes-dsh-simulator registered (flavor=%s)", C.active_flavor())