# -*- coding: utf-8 -*-
"""Per-session injection that makes the DSH pair *really* callable in a taken-over session.

Two host-side gates sit OUTSIDE the llm_request payload, so a payload-only
rewrite is not enough (observed live 2026-09-29: direct ``bash`` calls were
rejected with "Tool 'bash' does not exist" while the payload showed the pair):

* **Tool-call intake validation** judges every incoming call name against
  ``agent.valid_tool_names`` (``agent/turn_tool_round.py``), a set derived from
  the agent's OWN snapshot (``agent.tools``) — not from the outbound payload
  the middleware rewrote.
* **tool_search** classifies plugin tools as deferrable, so registering the
  pair under a granted toolset (e.g. ``terminal``) also leaks them into every
  session's deferred catalog + ``tool_call`` bridge.

The fix mirrors the host's own post-build injection (memory / context-engine
tools, ``agent/agent_init.py::_inject_context_engine_tools``): append the two
wire defs to the LIVE agent and add both names to ``agent.valid_tool_names``.
On the registration side the pair lives under a toolset no session grants
(``dshsim``) with ``check_fn`` returning False — the host contract is
explicit that check_fn "gates exposure, never invocation"
(``tools/mcp_tool_agent.py``) — so in every non-minimal session the pair is
absent from defs, catalogs, bridges, payloads and validation lists, while
dispatch by name still works once injected.

Publishing is action-granular (audit 2026-11-30, 逐子动作授权): the live
surface picks host tools, each editor action rides ONLY its own host tools
(``EDITOR_HOST_TOOLS``), and the wire schema the model sees lists exactly the
granted actions (enum + fields trimmed). Having ``read_file`` grants ``view``
only — never ``create``/``insert``/``str_replace``. The registered handlers
re-check ``capability_hosts`` at every dispatch so a grant revoked after the
last request cannot run, and forwarded sub-actions go through
``forward.scoped`` (ungranted host tool -> refusal JSON, never invoked).
Nothing is declared that the live surface cannot execute: an empty or
unresolvable grant publishes no simulated tool and the middleware sends no
DSH tool list at all (payload-only capability claims were the audit finding).
Injection is idempotent and re-asserted on every llm_request build of a
minimal-mode session (agent rebuilds / pin restores therefore self-heal).
An unknown/unreadable surface refuses injection outright (fail-closed,
audit 2026-11-29). The desktop agent is
reached the same way session-hold does it: the live
``tui_gateway.server._sessions`` record's ``agent``; CLI via
``get_plugin_manager()._cli_ref.agent``. Lookup failures stay fail-open.
"""

from __future__ import annotations

import logging
import sys
from threading import Lock

from . import constants as C
from . import registry
from .registry import MODE_MINIMAL

logger = logging.getLogger("plugin.hermes-dsh-simulator")

OUR_TOOL_NAMES = ("bash", "str_replace_editor")

# 逐子动作授权（audit 2026-11-30）：每个 DSH 动作只骑它真正需要的宿主工具。
# 拥有 read_file 只解锁 view；不把"有读权限"扩成 write/patch——insert 骑
# read_file+write_file（整读基线+重写），str_replace 骑 read_file+patch，
# create 骑 write_file；write_file/patch 未获授权时对应动作既不声明也不执行。
EDITOR_HOST_TOOLS = {
    "view": frozenset({"read_file"}),
    "create": frozenset({"write_file"}),
    "str_replace": frozenset({"read_file", "patch"}),
    "insert": frozenset({"read_file", "write_file"}),
}
BASH_HOST_TOOLS = frozenset({"terminal"})
_ALL_EDITOR_COMMANDS = tuple(EDITOR_HOST_TOOLS)

_ctx_ref = [None]
_fallback_lock = Lock()
_warned: set = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning("hermes-dsh-simulator: " + message)


def bind_ctx(ctx) -> None:
    """Remember the plugin ctx so the CLI path can reach ``_cli_ref.agent``."""
    _ctx_ref[0] = ctx


def never_exposed() -> bool:
    """check_fn for the pair: gates *exposure* only (defs/catalogs).

    The host never consults check_fn at invocation time, so a False here keeps
    the pair invisible everywhere while leaving dispatch by name intact."""
    return False


# ---------------------------------------------------------------------------
# matching: find the live agent(s) serving a session key
# ---------------------------------------------------------------------------

def _norm_key(value) -> str:
    text = str(value or "").strip()
    prefix = "session:"
    return text[len(prefix):] if text.startswith(prefix) else text


def _tui_sessions():
    """Live desktop session table — uses the module ONLY when it is already
    loaded. The process that owns the records has imported it by definition;
    importing it here would drag the whole server into innocent processes."""
    for key in ("tui_gateway.server", "tui_gateway"):
        module = sys.modules.get(key)
        sessions = getattr(module, "_sessions", None) if module is not None else None
        if isinstance(sessions, dict):
            return sessions
    return None


def _find_agents(session_id: str):
    """Live agent objects serving *session_id* (desktop record / CLI ref / gateway runner)."""
    target = _norm_key(session_id)
    if not target:
        return []
    agents = []
    sessions = _tui_sessions()
    if isinstance(sessions, dict):
        for record in list(sessions.values()):
            if not isinstance(record, dict):
                continue
            agent = record.get("agent")
            if agent is None:
                continue
            keys = {_norm_key(record.get("session_key")), _norm_key(getattr(agent, "session_id", ""))}
            if target in keys:
                agents.append(agent)
    # authority/serve 路径：tui_gateway.server._sessions 不再被填充（会话动词归
    # session authority），live agent 挂在 gateway runner 的 _running_agents /
    # _agent_cache（按 route session_key 键控）。经 _gateway_runner_ref 取 runner，
    # 用 _resident_agent_for 解析；同时扫两个表按 agent.session_id 匹配 target。
    try:
        from gateway.run import _gateway_runner_ref
        runner = _gateway_runner_ref()
        if runner is not None:
            resident = getattr(runner, "_resident_agent_for", None)
            if callable(resident):
                a = resident(target)
                if a is not None and a not in agents:
                    agents.append(a)
            for table in ("_running_agents", "_agent_cache"):
                cache = getattr(runner, table, None)
                if not isinstance(cache, dict):
                    continue
                for entry in list(cache.values()):
                    a = entry[0] if isinstance(entry, (tuple, list)) and entry else entry
                    if a is None or a in agents:
                        continue
                    if _norm_key(getattr(a, "session_id", "")) == target:
                        agents.append(a)
    except Exception:
        pass
    try:
        ctx = _ctx_ref[0]
        cli = getattr(getattr(ctx, "_manager", None), "_cli_ref", None) if ctx is not None else None
        agent = getattr(cli, "agent", None) if cli is not None else None
        if agent is not None:
            keys = {_norm_key(getattr(cli, "session_id", "")), _norm_key(getattr(agent, "session_id", ""))}
            if target in keys:
                agents.append(agent)
    except Exception:
        pass
    return agents


def _tools_lock():
    """The host's own serialization lock for in-place tools/valid-names swaps."""
    try:
        from tools.mcp_tool_agent import _agent_tools_lock

        return _agent_tools_lock
    except Exception:
        return _fallback_lock


def _def_name(entry) -> str:
    schema = entry.get("function") if isinstance(entry, dict) else None
    if isinstance(schema, dict) and isinstance(schema.get("name"), str):
        return schema["name"]
    return ""


# ---------------------------------------------------------------------------
# the mutations
# ---------------------------------------------------------------------------

def granted_schemas(hosts) -> list:
    """The simulated pair restricted to fully host-granted actions."""
    schemas = [C.active_bash_schema()] if BASH_HOST_TOOLS <= hosts else []
    commands = [cmd for cmd, required in EDITOR_HOST_TOOLS.items() if required <= hosts]
    if commands:
        schema = C.editor_schema()
        if len(commands) != len(EDITOR_HOST_TOOLS):
            schema["description"] = "File tool limited to these commands: %s." % ", ".join(commands)
            props = schema["parameters"]["properties"]
            props["command"]["enum"] = commands
            props["command"]["description"] = schema["description"]
            fields = {"view": ("view_range",), "create": ("file_text",),
                      "str_replace": ("old_str", "new_str"), "insert": ("insert_line", "new_str")}
            keep = {"command", "path"}.union(*(fields[cmd] for cmd in commands))
            schema["parameters"]["properties"] = {key: val for key, val in props.items() if key in keep}
        schemas.append(schema)
    return schemas


def _sync_tools(agent, request_hosts: set | None = None) -> tuple[bool, list]:
    """Publish only request-granted capabilities; drop aliases and actions that went stale."""
    with _tools_lock():
        tools = getattr(agent, "tools", None)
        names = getattr(agent, "valid_tool_names", None)
        have = ({_def_name(t) for t in tools} & names
                if isinstance(tools, list) and isinstance(names, set) else set())
        if request_hosts is not None:
            have &= request_hosts
        schemas = granted_schemas(have)
        if not schemas:
            _warn_once("empty:%s" % (getattr(agent, "session_id", "") or "unknown"),
                       "minimal mode: no simulated capability is granted by the live "
                       "tool surface — declaring nothing")
        changed = False
        if isinstance(tools, list):
            updated = [t for t in tools if _def_name(t) not in OUR_TOOL_NAMES]
            updated += [{"type": "function", "function": schema} for schema in schemas]
            if tools != updated:
                agent.tools = updated
                changed = True
        if isinstance(names, set):
            updated_names = (names - set(OUR_TOOL_NAMES)) | {s["name"] for s in schemas}
            if names != updated_names:
                agent.valid_tool_names = updated_names
                changed = True
        return changed, schemas


def _inject(agent) -> bool:
    changed, _ = _sync_tools(agent)
    return changed


def _strip(agent) -> bool:
    changed, _ = _sync_tools(agent, set())
    return changed


def _session_agents(session_id: str) -> list:
    # The same object can be found through both desktop and CLI. Distinct
    # objects for a key do not establish which one owns this request/call.
    return list({id(agent): agent for agent in _find_agents(session_id)}.values())


def live_hosts(session_id: str) -> set | None:
    """Read-only view of the session agent's live host-tool surface.

    ``None`` when it cannot be resolved unambiguously (no agent / several
    distinct agents for the key) — callers then refuse to grant anything.
    """
    try:
        agents = _session_agents(session_id)
        if len(agents) != 1:
            return None
        with _tools_lock():
            tools = getattr(agents[0], "tools", None)
            names = getattr(agents[0], "valid_tool_names", None)
            if not isinstance(tools, list) or not isinstance(names, set):
                return None
            return {_def_name(t) for t in tools} & names - set(OUR_TOOL_NAMES)
    except Exception:
        return None


def _session_state(session_id: str, capability: str):
    """(live host names, live editor schema) for the session's single agent.

    The handlers consult this before every forwarded action so a grant revoked
    after the last request (or never present) cannot run: empty surface, an
    ambiguous multi-agent match, and absent minimal mode all answer ``(None,
    None)``
    (fail-closed, audit 2026-11-30).
    """
    try:
        if registry.get_mode(session_id) != MODE_MINIMAL:
            return None, None
        agents = _session_agents(session_id)
        if len(agents) != 1:
            return None, None
        with _tools_lock():
            tools = getattr(agents[0], "tools", None)
            names = getattr(agents[0], "valid_tool_names", None)
            if not isinstance(tools, list) or not isinstance(names, set) \
                    or capability not in names or capability not in {_def_name(t) for t in tools}:
                return None, None
            hosts = {_def_name(t) for t in tools} & names - set(OUR_TOOL_NAMES)
            schema = None
            if capability == "str_replace_editor":
                schema = next((t.get("function") for t in tools
                               if _def_name(t) == capability), None)
                if not isinstance(schema, dict):
                    return None, None
            return hosts, schema
    except Exception:
        pass
    return None, None


def capability_hosts(session_id: str, capability: str, action: str = ""):
    """Host-tool names live-granted for one simulated call, or None to refuse.

    Two layers, both fail-closed: the host tools the action rides must still be
    on the agent surface, AND the injected editor schema must still advertise
    the action (a narrower grant from the last request never widens without a
    new request). Unknown editor commands return None; ``handle_editor`` itself
    answers them with DSH's unknown-command text without touching any host tool.
    """
    hosts, schema = _session_state(session_id, capability)
    if hosts is None:
        return None
    if capability == "bash":
        return hosts if BASH_HOST_TOOLS <= hosts else None
    required = EDITOR_HOST_TOOLS.get(action)
    if not required or not required <= hosts:
        return None
    props = ((schema.get("parameters") or {}).get("properties") or {})
    enum = (props.get("command") or {}).get("enum")
    declared = list(enum) if isinstance(enum, list) and enum else list(_ALL_EDITOR_COMMANDS)
    return hosts if action in declared else None


# ---------------------------------------------------------------------------
# public entry points (fail-open)
# ---------------------------------------------------------------------------

def ensure_session_tools(session_id: str, request_hosts: set | None = None) -> list:
    """Return exactly the schemas made callable on the live session agent."""
    try:
        agents = _session_agents(session_id)
        if len(agents) == 1:
            _, schemas = _sync_tools(agents[0], request_hosts)
            return schemas
        for agent in agents:
            _strip(agent)
    except Exception as exc:
        logger.debug("dshsim inject failed: %s", exc)
    return []


def strip_session_tools(session_id: str) -> bool:
    """Remove the pair from a session's live agent (best effort).

    After optout the outbound payload is already scrubbed by the middleware's
    default strip; this converges the agent-side state immediately instead of
    waiting for the next rebuild."""
    try:
        removed = False
        for agent in _find_agents(session_id):
            try:
                removed = _strip(agent) or removed
            except Exception as exc:
                logger.debug("dshsim strip failed for one agent: %s", exc)
        return removed
    except Exception:
        return False