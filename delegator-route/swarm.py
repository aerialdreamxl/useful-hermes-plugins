"""Swarm mode for delegator-route: ``/swarm`` command + two-layer enforcement.

Design (PLAN-v1.4.md, improvement 1)
-----------------------------------
``/swarm [task | off]`` arms/disarms the CURRENT session in the module-level
``_swarm_sessions`` table (process memory only; a gateway restart forgets it,
which fails open back to normal mode). While a session is armed:

* Layer A -- ``llm_request`` middleware: the outbound API request's tool menu
  is filtered down to ``SWARM_PARENT_ALLOWED_TOOLS`` so the parent model never
  sees write tools. Host contract (``hermes_cli/middleware.py``
  ``_apply_request_chain`` / ``plugins_dispatch.invoke_middleware``): the
  callback returns ``{'request': <rewritten dict>}`` to replace the payload,
  or ``None`` to leave it untouched. Returning the bare request dict is NOT
  the contract -- it would be ignored.
* Layer B -- ``tool_execution`` middleware: even if the model calls a
  non-whitelisted tool (stale history, ``tool_call`` bridge unwrap re-enters
  the execution chain with the real tool name, ``model_tools.py:973-978``),
  the callback refuses WITHOUT calling ``next_call`` and returns a JSON error
  string, which becomes the tool result (``middleware._run_execution_chain``
  allows short-circuiting).

Delegated children are exempt twice over: ``is_delegated_child_context()``
(ContextVar, True during child execution) is checked first, then the
session-id table lookup (a child's session_id differs from the armed
parent's). Child toolsets are derived from the parent's REAL toolset
(``delegate_tool_toolsets.py``), not the API menu, so layer A never shrinks
what children can do.

Callbacks fail open only for sessions that are NOT armed (or cannot possibly
be): any internal exception passes their requests/tools through unchanged
(debug log only). For a session listed in the armed table, an exception in
the armed-parent decision falls back to the raw table lookup and enforcement
continues (fail-closed), because passing through would silently void the
read-only promise.

Wiring (for ``__init__.py::register``)
--------------------------------------
The host loads directory plugins as a real package
(``hermes_plugins.<slug>`` with ``submodule_search_locations``,
``plugins_loader.py:861-867``), so a relative import works::

    from .swarm import register_swarm
    register_swarm(ctx)

When ``__init__.py`` is executed outside that package context (e.g. tests
using ``spec_from_file_location`` without a package), use the file-location
fallback instead::

    import importlib.util
    from pathlib import Path
    _spec = importlib.util.spec_from_file_location(
        'delegator_route_swarm', Path(__file__).resolve().parent / 'swarm.py')
    _swarm = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_swarm)
    _swarm.register_swarm(ctx)

This module itself has no relative imports and no host imports at module
level (host imports are lazy inside functions), so either path is safe.
``register_swarm(ctx)`` registers the command and both middleware callbacks,
each guarded so a registration failure logs a warning instead of breaking
plugin load.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Tools the armed PARENT session may still use: dispatch + read/research only.
SWARM_PARENT_ALLOWED_TOOLS = frozenset({
    'delegate_task', 'list_delegation_routes',
    'read_file', 'search_files', 'skill_view', 'skills_list',
    'web_search', 'web_extract',
    'lcm_grep', 'lcm_recall', 'lcm_expand', 'lcm_recent', 'lcm_describe', 'lcm_expand_query',
    'clarify', 'tool_search', 'tool_describe', 'tool_call',
    'todo_list', 'session_search', 'minimem_recall', 'minimem_stats',
})

SWARM_RULES_TEXT = (
    'Swarm rules: the parent agent is read-only plus dispatch. It may only read, '
    'research, recall and plan; every write/build/execute action must be dispatched '
    'to subagents via delegate_task. Subagents keep their full toolset and do the '
    'work. Non-whitelisted tool calls from the parent are refused at execution time.'
)

# key = armed parent session_id; value = {'parent_session_id': ..., 'armed_at': ...}
_swarm_sessions: dict[str, dict] = {}

# Set by register_swarm: True only when BOTH enforcement middleware callbacks
# registered successfully. /swarm refuses to arm while this is False — arming
# without enforcement would only claim protection that does not exist.
_enforcement_complete = False


def _session_maybe_armed(session_id: Any) -> bool:
    """Raw table lookup only — never raises. Used as the fail-closed fallback
    when the full armed-parent decision itself throws (child exemption cannot
    be verified in that case, and a child's session_id is not in the table)."""
    return (isinstance(session_id, str) and session_id in _swarm_sessions)


def _is_child_context() -> bool:
    """True while executing for a delegate_task child; import failure -> False (skip check)."""
    try:
        from agent.delegation_context import is_delegated_child_context
        return (bool(is_delegated_child_context()))
    except Exception:
        return (False)


def _session_is_armed_parent(session_id: Any) -> bool:
    """Armed-session lookup plus the ContextVar child exemption (double insurance)."""
    if not session_id or not isinstance(session_id, str):
        return (False)
    if session_id not in _swarm_sessions:
        return (False)
    return (not _is_child_context())


def _swarm_command(raw_args: str, session_id: Optional[str] = None, **kwargs: Any) -> str:
    """``/swarm [task | off]`` handler; the host feeds session_id by signature."""
    text = (raw_args or '').strip()
    sid = str(session_id).strip() if session_id else ''
    if not sid:
        return ('Swarm mode NOT armed: this surface did not provide a session_id, '
                'so there is no session to register. Try again from a session-bound '
                'surface (CLI, gateway or Desktop chat).')
    if text.lower() == 'off':
        if _swarm_sessions.pop(sid, None) is not None:
            return ('Swarm mode disarmed for this session. Normal tool access is restored '
                    'from the next request onward.')
        return ('Swarm mode was not armed for this session; nothing to disarm.')
    if not _enforcement_complete:
        return ('Swarm mode NOT armed: the enforcement middleware failed to register in '
                'this process, so arming would promise read-only protection that is not '
                'actually enforced. Check the plugin log and reload the plugin.')
    _swarm_sessions[sid] = {'parent_session_id': sid, 'armed_at': time.time()}
    lines = ['Swarm mode armed for this session.', SWARM_RULES_TEXT]
    if text:
        lines.append(f'Task noted: "{text}" — send it as your next message to start; '
                     'this command cannot inject a turn for you.')
    lines.append('Use /swarm off to disarm.')
    return ('\n'.join(lines))


def _tool_entry_name(entry: Any) -> Optional[str]:
    """Tool name across wire shapes seen in request payloads (source-verified):
    chat-completions {'type':'function','function':{'name':...}}; responses
    {'type':'function','name':...}; anthropic {'name':...,'input_schema':...};
    bedrock converse {'toolSpec':{'name':...}}. Unknown shape -> None."""
    if not isinstance(entry, dict):
        return (None)
    fn = entry.get('function')
    if isinstance(fn, dict) and isinstance(fn.get('name'), str):
        return (fn['name'])
    spec = entry.get('toolSpec')
    if isinstance(spec, dict) and isinstance(spec.get('name'), str):
        return (spec['name'])
    name = entry.get('name')
    if isinstance(name, str) and name:
        return (name)
    return (None)


def _filter_tool_list(tools: list) -> list:
    return ([t for t in tools if _tool_entry_name(t) in SWARM_PARENT_ALLOWED_TOOLS])


def _swarm_llm_request(request: Any, session_id: str = '', **kwargs: Any) -> Optional[dict]:
    """Layer A: trim the outbound tool menu to the whitelist for armed parents.

    Returns {'request': rewritten} when something was removed, else None
    (host keeps the original payload). An armed-session decision that throws
    falls back to the raw table lookup (fail-closed for armed sessions);
    a filter error on a request passes it through (layer B still guards)."""
    try:
        if not isinstance(request, dict):
            return (None)
        armed = _session_is_armed_parent(session_id)
    except Exception:
        logger.debug('swarm llm_request armed check failed; falling back to the raw table', exc_info=True)
        armed = _session_maybe_armed(session_id)
    if not armed:
        return (None)
    try:
        rewritten = dict(request)
        changed = False
        tools = request.get('tools')
        if isinstance(tools, list) and tools:
            kept = _filter_tool_list(tools)
            if len(kept) != len(tools):
                rewritten['tools'] = kept
                changed = True
        # Bedrock Converse carries the menu under toolConfig.tools instead.
        tool_config = request.get('toolConfig')
        if isinstance(tool_config, dict) and isinstance(tool_config.get('tools'), list) and tool_config['tools']:
            kept = _filter_tool_list(tool_config['tools'])
            if len(kept) != len(tool_config['tools']):
                rewritten['toolConfig'] = {**tool_config, 'tools': kept}
                changed = True
        if not changed:
            return (None)
        return ({'request': rewritten})
    except Exception:
        logger.debug('swarm llm_request filter failed; passing the request through', exc_info=True)
        return (None)


def _swarm_tool_execution(tool_name: str, args: dict, next_call: Callable, session_id: str = '', **kwargs: Any) -> Any:
    """Layer B: refuse non-whitelisted tools for armed parents without executing.

    Short-circuit (no next_call) returns the JSON refusal as the tool result.
    An armed-session decision that throws falls back to the raw table lookup
    (fail-closed for armed sessions; child session ids are never in the table,
    so children stay unaffected); downstream exceptions from next_call
    propagate untouched (never re-invoked)."""
    try:
        armed = _session_is_armed_parent(session_id)
    except Exception:
        logger.debug('swarm tool_execution armed check failed; falling back to the raw table', exc_info=True)
        armed = _session_maybe_armed(session_id)
    blocked = (armed and tool_name not in SWARM_PARENT_ALLOWED_TOOLS)
    if blocked:
        return (json.dumps({
            'error': 'swarm mode: parent session is read-only; dispatch this work via delegate_task',
            'tool': tool_name,
        }))
    return (next_call(args))


def register_swarm(ctx: Any) -> None:
    """Register /swarm plus both enforcement middleware; each step is guarded.

    ``_enforcement_complete`` records whether BOTH middleware callbacks are
    live; the /swarm command refuses to arm while it is False, so a partial
    registration never claims enforcement it does not have."""
    global _enforcement_complete
    try:
        ctx.register_command(
            'swarm', _swarm_command,
            description='Arm swarm mode: parent becomes read-only + dispatch; subagents do the work. /swarm off disarms.',
            args_hint='[task | off]',
        )
    except Exception:
        logger.warning('delegator-route: /swarm command registration failed', exc_info=True)
    llm_ok = exec_ok = False
    try:
        ctx.register_middleware('llm_request', _swarm_llm_request)
        llm_ok = True
    except Exception:
        logger.warning('delegator-route: swarm llm_request middleware registration failed', exc_info=True)
    try:
        ctx.register_middleware('tool_execution', _swarm_tool_execution)
        exec_ok = True
    except Exception:
        logger.warning('delegator-route: swarm tool_execution middleware registration failed', exc_info=True)
    _enforcement_complete = llm_ok and exec_ok
    if not _enforcement_complete:
        logger.warning('delegator-route: swarm enforcement incomplete; /swarm will refuse to arm')
