"""Per-surface local cwd defaults without modifying workspace overrides."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)
PLUGIN_ID = "smart-terminal-cwd"
_SURFACES = {"cli", "tui", "desktop", "gateway"}
_CHANNELS = set("telegram discord whatsapp whatsapp_cloud slack signal mattermost matrix email sms api_server webhook msgraph_webhook bluebubbles relay qqbot qq feishu dingtalk wecom weixin yuanbao imessage teams google_chat".split())
_RESERVED = {"default", "session", "shared", "profile", "home"}
_LIMIT = 1024
_UNSET = object()
_PATH_TOKEN = re.compile(r"\{\$([A-Za-z_][A-Za-z0-9_]*)\}|\{([A-Z_]+)\}|\$\{([^{}]+)\}|\$([A-Za-z0-9_]+)|%([^%/\\{}]+)%|([{}])")
_PATH_ALIASES = {"SESSION_ID", "DATETIME", "DATE", "SURFACE"}

try:
    _LAUNCH_CWD = os.getcwd()
except OSError:
    _LAUNCH_CWD = ""


class _Rejected(ValueError):
    """Expected refusal with a safe user-facing message."""


def _surface(platform=""):
    p = str(getattr(platform, "value", platform) or "").strip().lower()
    if p not in _SURFACES and p not in _CHANNELS:
        return ""
    forced = os.environ.get("SMART_TERMINAL_CWD_SURFACE", "").strip().lower()
    return forced if forced in _SURFACES else (p if p in _SURFACES else "gateway")


def _expand(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    try:
        if raw in {".", "auto", "cwd", "launch"}:
            if not _LAUNCH_CWD:
                return None
            path = Path(_LAUNCH_CWD)
        else:
            path = Path(os.path.expandvars(os.path.expanduser(raw)))
        path = _resolve_path(path)
        return path if path is not None and path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_path(raw):
    path = Path(raw)
    if not path.is_absolute():
        if not _LAUNCH_CWD or path.drive or path.root:
            return None
        path = Path(_LAUNCH_CWD) / path
    return path.resolve()


def _session_created_at(sid):
    from datetime import datetime
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(get_hermes_home(), patience_s=0.15) as reader:
        row = reader.sessions.get(sid)
    if row is None or not row.started_at > 0:
        raise _Rejected("会话创建时间不可用。")
    return datetime.fromtimestamp(row.started_at)


def _safe_session_component(sid):
    # Session IDs are inserted as one filename component, never a rooted path.
    return bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", sid)
                and not sid.endswith(".")
                and not re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", sid.split(".", 1)[0], re.I))


def _render_default_path(raw, sid, surface):
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    raw = raw.strip()
    tokens = list(_PATH_TOKEN.finditer(raw))
    if not any(token[1] or token[2] or token[6] for token in tokens):
        return _expand(raw), False
    aliases = {token[2] for token in tokens if token[2]}
    if not aliases <= _PATH_ALIASES or any(token[6] for token in tokens):
        raise _Rejected("路径含未知或不完整的别名。")
    if "SESSION_ID" in aliases and not _safe_session_component(sid):
        raise _Rejected("会话 ID 不能作为路径的一部分。")

    values = {"SESSION_ID": sid, "SURFACE": surface}
    if aliases & {"DATETIME", "DATE"}:
        created = _session_created_at(sid)
        values["DATETIME"] = created.strftime("%Y%m%d-%H%M%S")
        values["DATE"] = created.strftime("%Y%m%d")

    def replacement(token):
        if token[2]:
            return values[token[2]]
        if token[5] and os.name != "nt":
            return token[0]
        name = token[1] or token[3] or token[4] or token[5]
        value = os.environ.get(name)
        if value is None or not value.strip():
            raise _Rejected("路径模板引用了未设置或为空的环境变量。")
        return value

    # Expand only syntax present in the config, not in substituted values.
    rendered = _PATH_TOKEN.sub(replacement, raw)
    if raw.startswith("~"):
        rendered = os.path.expanduser(rendered)
        if rendered.startswith("~"):
            raise _Rejected("路径模板的用户主目录不可用。")
    return _resolve_path(rendered), True


def _template_root(raw):
    """The explicitly configured root of a dynamic template.

    Auto-creation is authorized only under a root the configuration names outright:
    the literal absolute prefix before the first template token, or an environment
    variable holding an absolute path as the first component. ``~``/relative templates
    resolve against the launch cwd, which is not an explicit grant, so they cannot
    authorize creation. Returns None when no such root exists.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    if raw.startswith("~"):
        return None
    head = re.split(r"[\\/]", raw, maxsplit=1)[0]
    token = _PATH_TOKEN.fullmatch(head)
    if token:
        name = token[1] or token[3] or token[4] or token[5]
        if not name or token[2] or token[6]:
            return None  # aliases / Windows %VAR% / stray braces never anchor a root
        head = (os.environ.get(name) or "").strip()
    else:
        # Literal prefix up to the first template token ("D:\data\{SESSION_ID}" -> "D:\data").
        head = re.split(r"\{|\$(?=[A-Za-z_])|%", raw, maxsplit=1)[0].rstrip("\\/")
    if not head:
        return None
    if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", head):
        head += "\\"  # bare drive letter is drive-relative; the root is "D:\"
    path = Path(head)
    # Absolute anchor only: a POSIX root ("/") or a Windows drive root ("D:/", "D:\",
    # UNC "//server/share"). Bare "D:" is drive-relative, not an explicit location.
    if not path.is_absolute():
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _can_create_template_dir(path, root=None):
    if root is None:
        return False  # no explicitly configured root -> no authorization to create
    try:
        if not path.is_relative_to(root):
            return False  # rendered target escaped the authorized root (e.g. via "..")
    except (OSError, RuntimeError, ValueError):
        return False
    # Check EVERY component of the final path (env-substituted names included), not just
    # the literal template text: protected system / Backup / Recovery trees stay untouched.
    if any("backup" in part.casefold() or "recovery" in part.casefold() for part in path.parts):
        return False
    if os.name == "nt":
        roots = (Path("C:/Windows"), Path(os.environ.get("SystemRoot") or "C:/Windows"))
    else:
        roots = tuple(Path(root) for root in ("/boot", "/usr", "/lib", "/bin", "/efi", "/sys", "/proc", "/dev"))
    return not any(path.is_relative_to(root) or path.is_relative_to(root.resolve()) for root in roots)


def _read_settings(ctx):
    settings = {k: ctx.get_config(k, default=_UNSET) for k in ("default_dirs", "os")}
    if any(v is not _UNSET for v in settings.values()):
        return settings
    name = getattr(getattr(ctx, "manifest", None), "name", None) or PLUGIN_ID
    if name == getattr(ctx, "plugin_id", None):
        return {}
    from hermes_cli.config import load_config_readonly

    plugins = (load_config_readonly() or {}).get("plugins") or {}
    entry = (plugins.get("entries") or {}).get(name) or {}
    settings = entry.get("settings")
    return settings if isinstance(settings, Mapping) else {}


def _configured_raw(ctx, surface):
    """The raw configured path string for a surface (before rendering), or None."""
    if not surface:
        return None
    settings = _read_settings(ctx)
    osv = settings.get("os")
    overrides = osv.get(sys.platform) if isinstance(osv, Mapping) else None
    general = settings.get("default_dirs")
    if isinstance(overrides, Mapping) and surface in overrides:
        return overrides[surface]  # explicit empty disables this OS/surface
    return general.get(surface) if isinstance(general, Mapping) else None


def _surface_default_dir(ctx, surface, sid):
    raw = _configured_raw(ctx, surface)
    path, dynamic = _render_default_path(raw, sid, surface)
    if path is None and isinstance(raw, str) and raw.strip():
        logger.debug("%s: configured directory unavailable for %s", PLUGIN_ID, surface)
    return path, dynamic


def _same(a, b):
    return a == b or (isinstance(a, str) and isinstance(b, str) and bool(a and b)
                      and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)))


def _valid_key(key):
    return (isinstance(key, str) and bool(key.strip()) and "\x00" not in key
            and key.split(":", 1)[0] not in _RESERVED)


def _local_backend(core):
    from agent.delegation_context import is_delegated_child_context
    from agent.plugin_session_fork import current_turn_origin
    from terminal_backends.hosted_scope import hosted_scope
    from terminal_backends.terminal_scope import enforce_no_refusal, get_terminal_scope

    if hosted_scope() is not None or is_delegated_child_context() or current_turn_origin():
        return False
    scope = get_terminal_scope()
    if scope is not None:
        enforce_no_refusal()
        return isinstance(scope, Mapping) and scope.get("TERMINAL_ENV", "local") == "local"
    from hermes_constants import get_hermes_home_override

    if get_hermes_home_override() is not None:
        return False
    # Before the host's bridge, explicit config wins; afterwards core reads the env.
    if not core._terminal_config_bridge_attempted:
        from hermes_cli.config import read_raw_config

        term = (read_raw_config() or {}).get("terminal") or {}
        if "backend" in term:
            return term["backend"] == "local"
    return os.environ.get("TERMINAL_ENV", "local") == "local"


def _policy_workspace():
    from gateway.session_policy import active_policy

    policy = active_policy()
    if policy is None:
        return False, None
    import json
    req = json.loads(policy.request_json)
    # Only a proven user pick (composer folder, picker row, or an unlabelled legacy create)
    # marks the frozen policy's cwd as owned. cwd_explicit=false keeps the launch fallback.
    explicit = req.get("cwd_explicit") is not False or bool(req.get("row_cwd"))
    return True, (policy.cwd if explicit else None)


def _ui_session(route, sid, platform, ui_id):
    if platform not in {"desktop", "tui"} and not ui_id:
        return None
    server = sys.modules.get("tui_gateway.server")
    if server is None:
        return None
    # Read the host's live map without waiting on a workspace RPC while holding another lock.
    if not server._sessions_lock.acquire(blocking=False):
        raise _Rejected("宿主正在更新会话，请重试。")
    try:
        if ui_id:
            rec = server._sessions.get(ui_id)
            if rec is None:
                raise _Rejected("找不到当前桌面会话。")
        else:
            found = [s for s in server._sessions.values() if s.get("session_key") == route]
            if len(found) > 1:
                raise _Rejected("无法唯一确认当前会话。")
            rec = found[0] if found else None
        if rec is not None and (rec.get("session_key") != route or rec.get("_finalized") or
                                getattr(rec.get("agent"), "session_id", sid) not in (None, "", sid)):
            raise _Rejected("会话已结束或换代。")
        return rec
    finally:
        server._sessions_lock.release()


class _Session:
    def __init__(self, core, sid, route, task, platform, ui_id, policy, live):
        self.core, self.platform, self.ui_id, self.policy, self.live = core, platform, ui_id, policy, live
        self.raw_sid, self.raw_route, self.raw_task = sid, route, task
        self.sid, self.route, self.task = map(core._qualify_task_key, (sid, route, task))
        self.keys = tuple(dict.fromkeys((self.route, self.task)))
        self.ident = (self.sid, self.route)

    def exact_overrides(self):
        return tuple(self.core._task_env_overrides.get(key) for key in self.keys)

    def may_seed(self):
        rec = self.live
        if self.policy[1]:
            return False
        if rec is not None and (rec.get("explicit_cwd") is not False or rec.get("_finalized")
                                or rec.get("session_key") != self.raw_route
                                or getattr(rec.get("agent"), "session_id", self.raw_sid) not in (None, "", self.raw_sid)
                                or self.task != self.route):
            return False
        if self.platform in {"desktop", "tui"} and rec is None:
            return False
        for ov in self.exact_overrides():
            if ov is None:
                continue
            if not isinstance(ov, dict) or ov.get("workspace_key") or ov.get("host_workspace"):
                return False
            if ov.get("cwd") and ov.get("cwd_source") != "process":
                if not (rec is not None and ov.get("cwd_source") == "session" and _same(ov["cwd"], rec.get("cwd"))):
                    return False
        return True

    def baseline(self, key):
        ov = self.core._task_env_overrides.get(key)
        return (ov.get("cwd") if isinstance(ov, dict) else None) or self.policy[1]


class _State:
    def __init__(self, target=None, mode="自动", owned=None):
        self.target, self.mode = target, mode
        self.owned = {} if owned is None else owned


class _Plugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self.lock = threading.Lock()
        self.states, self.retired = OrderedDict(), OrderedDict()
        self.routes = {}
        self.epoch = 0

    def session(self, *, session_id="", task_id="", session_key="", platform="", **_):
        from approval.context import get_current_session_key
        from gateway.session_context import bound_session_env
        from tools import terminal_tool as core

        sid = session_id or bound_session_env("HERMES_SESSION_ID") or task_id
        route = session_key or get_current_session_key(default="") or bound_session_env("HERMES_SESSION_KEY")
        ui_id = bound_session_env("HERMES_UI_SESSION_ID")
        platform = platform or bound_session_env("HERMES_SESSION_SOURCE") or bound_session_env("HERMES_SESSION_PLATFORM")
        platform = str(getattr(platform, "value", platform) or "").strip().lower()
        if not sid or not platform:
            cli = getattr(getattr(self.ctx, "_manager", None), "_cli_ref", None)
            if cli and (not sid or sid == getattr(cli, "session_id", None)):
                sid, platform = sid or cli.session_id, platform or "cli"
        route = route or task_id or sid
        task = task_id or (route if platform in {"desktop", "tui"} else sid)
        if not all(_valid_key(k) for k in (sid, route, task)):
            raise _Rejected("会话标识未绑定，不能使用共享默认键。")
        if not _surface(platform):
            raise _Rejected("未确认此表面的工作区归属。")
        if not _local_backend(core):
            raise _Rejected("当前执行策略不允许接管本地目录。")
        live = _ui_session(route, sid, platform, ui_id)
        policy = _policy_workspace()
        if platform in {"desktop", "tui"} and live is None and not policy[0]:
            raise _Rejected("找不到能证明工作区归属的桌面会话。")
        if policy[1] is not None and platform not in {"desktop", "tui"}:
            raise _Rejected("会话的冻结策略带有用户显式挑选的工作区。")
        if live and live.get("profile_home"):
            from hermes_constants import get_hermes_home, hermes_home_key

            if hermes_home_key(get_hermes_home()) != hermes_home_key(live["profile_home"]):
                raise _Rejected("当前执行策略未绑定到该会话所属 profile。")
        return _Session(core, sid, route, task, platform, ui_id, policy, live)

    def _retire(self, ident):
        self.states.pop(ident, None)
        if self.routes.get(ident[1]) == ident:
            self.routes.pop(ident[1], None)
        self.retired[ident] = None
        self.retired.move_to_end(ident)
        if len(self.retired) > _LIMIT:
            self.retired.popitem(last=False)

    def _store(self, ident, state):
        self.states[ident] = state
        self.states.move_to_end(ident)
        self.routes[ident[1]] = ident
        if len(self.states) > _LIMIT:
            self._evict(next(iter(self.states)))

    def _evict(self, ident):
        """LRU cache drop, NOT a session boundary: no tombstone, no host-record cleanup.

        The evicted session is still alive; its next turn re-derives the surface default
        and a manual switch still works. Retiring here would permanently reject a valid
        session (and could wipe host cwd records) purely because the cache filled up.
        """
        self.states.pop(ident, None)
        if self.routes.get(ident[1]) == ident:
            self.routes.pop(ident[1], None)

    def _snapshot(self, session):
        with self.lock:
            ident = session.ident
            if ident in self.retired or (ident[0], None) in self.retired:
                raise _Rejected("会话已结束或换代。")
            return self.states.get(ident), self.routes.get(session.route), self.epoch

    def _current(self, session, snapshot, deadline):
        ident = session.ident
        return (time.monotonic() <= deadline and snapshot[2] == self.epoch
                and ident not in self.retired and (ident[0], None) not in self.retired
                and snapshot[0] is self.states.get(ident)
                and snapshot[1] == self.routes.get(session.route))

    def _may_create(self, session, snapshot, target, deadline):
        # Avoid creating directories for stale sessions or for a host-owned cwd.
        # Filesystem I/O runs after these locks are released; _write checks again.
        core = session.core
        with self.lock, core._session_cwd_lock:
            if not self._current(session, snapshot, deadline) or not session.may_seed():
                return False
            if session.live is not None and _ui_session(session.raw_route, session.raw_sid,
                                                        session.platform, session.ui_id) is not session.live:
                return False
            return all(key not in core._session_cwd or any(_same(core._session_cwd[key], allowed)
                           for allowed in (target, session.baseline(key))) for key in session.keys)

    def _write(self, session, snapshot, target, mode, deadline, *, observed=False, manual=False):
        """Commit only the two exact cwd slots under the host lock; never edit any override."""
        core = session.core
        before, current, _ = snapshot
        with self.lock:
            if not self._current(session, snapshot, deadline) or (observed and current != session.ident):
                return False
            with core._session_cwd_lock:
                if not self._current(session, snapshot, deadline) or not session.may_seed():
                    return False
                if session.live is not None and _ui_session(session.raw_route, session.raw_sid,
                                                            session.platform, session.ui_id) is not session.live:
                    return False
                sources = session.exact_overrides()
                records = core._session_cwd
                old = {k: records.get(k, _UNSET) for k in session.keys}
                if observed and not _same(old[session.route], target):
                    return False  # completion must agree with core's actual record
                if not manual:
                    for key, cwd in old.items():
                        if cwd is _UNSET or any(_same(cwd, known) for known in (
                                target, session.baseline(key), before.target if before else None)):
                            continue
                        return False  # never overwrite a changed location of unknown provenance
                try:
                    for key in session.keys:
                        records[key] = target
                    # Desktop marks explicit before recording cwd through this same lock. A mark
                    # during commit invalidates our write; a later host write takes precedence.
                    if not session.may_seed() or any(a is not b for a, b in zip(sources, session.exact_overrides())):
                        raise ValueError("workspace changed")
                    if any(records.get(k) != target for k in session.keys):
                        raise RuntimeError("cwd readback mismatch")
                except Exception:
                    for key, value in old.items():
                        if records.get(key, _UNSET) != target:
                            continue
                        if value is _UNSET:
                            records.pop(key, None)
                        else:
                            records[key] = value
                    return False
            if current is not None and current != session.ident:
                self._retire(current)
            owned = dict(before.owned) if before else {}
            for key, value in old.items():
                if value is _UNSET:
                    owned[key] = target
                elif key in owned and _same(value, owned[key]):
                    owned[key] = target
                else:
                    owned.pop(key, None)
            self._store(session.ident, _State(target, mode, owned))
            return True

    def turn(self, **context):
        """Set the session's cwd before inference without persisting a prompt note."""
        deadline = time.monotonic() + 2
        try:
            session = self.session(**context)
            snapshot = self._snapshot(session)
            state = snapshot[0]
            if (state and state.mode == "已停止") or not session.may_seed():
                return
            if state:
                target, mode = state.target, state.mode
                if not target or not Path(target).is_dir():
                    return
            else:
                raw = _configured_raw(self.ctx, _surface(session.platform))
                path, dynamic = _render_default_path(raw, session.raw_sid, _surface(session.platform))
                if path is None:
                    return
                target, mode = str(path), "自动"
                if dynamic and not path.is_dir():
                    # Creation needs an explicitly configured absolute root, containment of the
                    # rendered target and the protected-path check; anything unverifiable refuses.
                    root = _template_root(raw) if isinstance(raw, str) else None
                    if not _can_create_template_dir(path, root) or not self._may_create(session, snapshot, target, deadline):
                        return
                    try:
                        path.mkdir(parents=True, exist_ok=True)
                    except OSError:
                        return  # creation failed (file target, permissions): skip, never delete
                    if not path.is_dir():
                        return
            self._write(session, snapshot, target, mode, deadline)
        except _Rejected:
            return
        except Exception as exc:
            logger.debug("%s: automatic cwd skipped (%s)", PLUGIN_ID, type(exc).__name__)

    def finished(self, *, tool_name="", tool_call_id="", args=None, result=None, status="", **context):
        if tool_name != "terminal" or not tool_call_id or status == "blocked":
            return
        import json

        deadline = time.monotonic() + 2
        try:
            if not isinstance(args, dict) or args.get("workdir") or args.get("background"):
                return
            if isinstance(result, str):
                result = json.loads(result)
            if not isinstance(result, dict) or result.get("error") or result.get("cwd_fallback"):
                return
            if result.get("session_id") or result.get("status") == "yielded_to_background":
                return
            cwd = result.get("cwd")  # core emits this only for an observed, different final path
            if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                return
            session = self.session(**context)
            snapshot = self._snapshot(session)
            state = snapshot[0]
            if state is not None and state.mode != "已停止":
                self._write(session, snapshot, cwd, "终端已换目录", deadline, observed=True)
        except _Rejected:
            return
        except Exception as exc:
            logger.debug("%s: terminal cwd observation skipped (%s)", PLUGIN_ID, type(exc).__name__)

    def reset_boundary(self, *, session_id="", old_session_id="", reason="", **context):
        # Desktop emits a reason-less reset when starting services, including a same-ID rebuild.
        if old_session_id or reason == "new_session":
            self.boundary(session_id=session_id, old_session_id=old_session_id, retire=True, **context)

    def boundary(self, *, session_id="", old_session_id="", retire=False, new_session_id="", reason="", **_):
        from tools import terminal_tool as core

        sid = old_session_id or session_id
        if not _valid_key(sid):
            return
        key = core._qualify_task_key(sid)
        with self.lock:
            self.epoch += 1
            for ident, state in list(self.states.items()):
                if ident[0] != key:
                    continue
                with core._session_cwd_lock:
                    # A reusable route belongs to the host. Remove only plugin-created durable
                    # task records still equal to our last write, never a changed host record.
                    for slot, value in state.owned.items():
                        if (slot != ident[1] or slot == ident[0]) and _same(core._session_cwd.get(slot), value):
                            core._session_cwd.pop(slot, None)
                self.states.pop(ident, None)
                if self.routes.get(ident[1]) == ident:
                    self.routes.pop(ident[1], None)
                if retire or new_session_id:
                    self._retire(ident)
            if retire or new_session_id:
                self._retire((key, None))

    def deleted(self, *, reason="", **context):
        # An archive keeps the same durable id and can be restored; only a committed
        # deletion (or repair) may retire it forever. Clean the slots either way.
        self.boundary(retire=reason != "archive", reason=reason, **context)

    def compacted(self, *, session_id="", old_session_id="", **_):
        from tools import terminal_tool as core

        if not (_valid_key(old_session_id) and _valid_key(session_id)) or old_session_id == session_id:
            return
        old, new = map(core._qualify_task_key, (old_session_id, session_id))
        with self.lock:
            self.epoch += 1
            for ident, state in list(self.states.items()):
                if ident[0] != old:
                    continue
                route = ident[1]
                new_route = new if route == old else route
                self._retire(ident)
                if new_route not in self.routes:
                    self._store((new, new_route), state)

    def action(self, *, path=None, reset=False, **context):
        deadline = time.monotonic() + 2
        try:
            session = self.session(**context)
            snapshot = self._snapshot(session)
            if reset:
                with self.lock:
                    if not self._current(session, snapshot, deadline) or snapshot[1] not in (None, session.ident):
                        return False, "目录状态已变化，请重试。"
                    owned = snapshot[0].owned if snapshot[0] else {}
                    self._store(session.ident, _State(mode="已停止", owned=owned))
                return True, "已停止维护本会话的默认目录；保留当前宿主记录。"
            if path is not None:
                if not session.may_seed():
                    return False, "宿主已登记显式工作区，或无法确认归属；请用宿主的工作区选择器。"
                target = _expand(path)
                if target is None:
                    return False, "目标目录不存在或无法解析。"
                if not self._write(session, snapshot, str(target), "手动", deadline, manual=True):
                    return False, "工作区归属或会话状态已变化，未切换，请重试。"
                return True, f"下一条 terminal 的默认目录已切换；execute_code 仅影响 project 内核启动：{str(target)!r}"
            return True, self.report(session, snapshot[0])
        except _Rejected as exc:
            return False, str(exc)
        except Exception as exc:
            logger.debug("%s: cwd operation skipped (%s)", PLUGIN_ID, type(exc).__name__)
            return False, "宿主目录接口不可用，未更改。"

    def report(self, session, state):
        from tools.code_execution_tool import _get_execution_mode
        from tools.code_execution_env import _resolve_child_cwd

        core = session.core
        recorded = core.get_session_cwd(session.raw_route)
        terminal = recorded or (core.resolve_task_overrides(session.raw_task).get("cwd")
                                or core.get_session_cwd(session.raw_task) or core._get_env_config().get("cwd"))
        kind = "会话记录" if recorded else "宿主回退（进程默认）"
        lines = [f"terminal（无 workdir 时的候选目录, {kind}）: {terminal!r}"]
        if _get_execution_mode() == "project":
            start = _resolve_child_cwd("project", "", task_id=session.raw_task)
            lines.append(f"execute_code（project 内核启动）: {start!r}；已运行内核的当前目录请在内核内查询。")
        else:
            lines.append("execute_code（strict）: 使用宿主隔离目录。")
        workspace = (session.live or {}).get("cwd") or session.policy[1]
        lines.append(f"宿主工作区: {workspace!r}")
        lines.append(f"插件状态: {state.mode if state else '未接管'}")
        return "\n".join(lines)

    def slash(self, raw_args, *, session_id="", session_key="", platform="", **_):
        arg = (raw_args or "").strip()
        if arg in {"-h", "--help", "help"}:
            return "/terminal-cwd [<路径>|default]：查询、切换，或停止维护并保留当前记录。"
        reset = arg == "default"
        path = None if reset or arg in {"", "pwd", "status", "info"} else arg
        ok, detail = self.action(path=path, reset=reset, session_id=session_id, session_key=session_key, platform=platform)
        return f"[{PLUGIN_ID}] {'失败：' if not ok else ''}{detail}"

    def tool(self, args, **context):
        import json

        if not isinstance(args, dict):
            return json.dumps({"ok": False, "detail": "工具参数必须是对象。"}, ensure_ascii=False)
        path, action = args.get("path"), args.get("action")
        if ((path is not None and (not isinstance(path, str) or not path.strip()))
                or action not in (None, "reset") or (action and path is not None)):
            ok, detail = False, "请只选一个动作：path、reset，或无参查询。"
        else:
            ok, detail = self.action(path=path, reset=action == "reset", **context)
        return json.dumps({"ok": ok, "detail": detail}, ensure_ascii=False)


TOOL_SCHEMA = {
    "name": "terminal_cwd",
    "description": "查询当前工具目录或切换已确认归属的 local 会话。无参查询；path=切换；reset=停止维护并保留记录。",
    "parameters": {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "已存在的目录；'.' 表示进程启动目录。"},
                       "action": {"type": "string", "enum": ["reset"]}},
        "additionalProperties": False,
    },
}


def register(ctx):
    plugin = _Plugin(ctx)
    ctx.register_hook("pre_llm_call", plugin.turn)
    ctx.register_hook("post_tool_call", plugin.finished)
    ctx.register_hook("on_session_reset", plugin.reset_boundary)
    ctx.register_hook("on_session_finalize", plugin.boundary)
    ctx.register_hook("on_session_delete", plugin.deleted)
    ctx.register_hook("post_compaction", plugin.compacted)
    prompt = getattr(ctx, "register_system_prompt_section", None)
    if callable(prompt):
        prompt("smart-terminal-cwd", "smart-terminal-cwd 可按表面设置工具默认目录。需要确认实时目录时使用 terminal_cwd；环境提示中的启动目录可能不同。")
    ctx.register_command("terminal-cwd", handler=plugin.slash, args_hint="[<路径>|default]",
                         description="查看或切换当前会话的终端默认目录。")
    ctx.register_tool(name="terminal_cwd", toolset="terminal", schema=TOOL_SCHEMA, handler=plugin.tool,
                      description="查看或切换当前会话的终端默认目录。", emoji="📂")
