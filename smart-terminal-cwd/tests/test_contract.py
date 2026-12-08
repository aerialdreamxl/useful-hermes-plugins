"""Behavioral contracts at the registered plugin boundary, without a live host.

Run with ``python -B -m unittest discover -s tests -p test_contract.py -v``.
Set STC_PLUGIN_UNDER_TEST to a plugin directory to run against a snapshot.
"""

from contextvars import ContextVar
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve()
BARE_NAME = "smart-terminal-cwd"
RUNTIME_ENVS = (
    "SMART_TERMINAL_CWD_SURFACE", "TERMINAL_ENV", "TERMINAL_CWD",
    "HERMES_DESKTOP", "HERMES_DESKTOP_TERMINAL", "_HERMES_GATEWAY",
)


class PluginContext:
    plugin_id = f"custom-plugins/{BARE_NAME}"
    manifest = SimpleNamespace(name=BARE_NAME)

    def __init__(self, settings: dict[str, Any]):
        self.settings: dict[str, Any] = settings
        self.hooks = {}
        self.commands = {}
        self.tools = {}
        self._manager = SimpleNamespace(_cli_ref=None)

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, handler):
        self.hooks[name] = handler

    def register_command(self, name, *, handler, **metadata):
        self.commands[name] = handler

    def register_tool(self, *, name, handler, **metadata):
        self.tools[name] = handler


class PolicyRefusal(dict):
    """Like the host marker: an empty but authoritative mapping."""


class Host:
    def __init__(self):
        self.bound = {}
        self.active_policy: SimpleNamespace | None = None
        self.profile: str | None = None
        self.hosted = False
        self.child = False
        self.cwd_lock = threading.Lock()
        self.sessions_lock = threading.RLock()
        self.qualify = lambda key: f"{self.profile}:{key}" if self.profile else key
        self.approval = ContextVar("approval_key", default="")
        self.scope: ContextVar[dict[str, str] | None] = ContextVar("terminal_policy", default=None)
        self.records = {}
        self.overrides = {}
        self.collapsed = {}
        self.sessions = {}
        self.profile_backends = {}
        self.config = {}
        self.prompt_cwd = ""

    def approval_key(self, default="default"):
        return self.approval.get() or default

    def collapse(self, key):
        return self.collapsed.get(key, key)

    def resolve(self, key):
        key = key or "default"
        return self.overrides.get(self.qualify(key)) or self.overrides.get(self.collapse(key)) or {}

    def register_overrides(self, key, overrides):
        self.overrides[self.qualify(key)] = overrides
        if overrides.get("cwd"):
            self.record(key, overrides["cwd"])

    def record(self, key, cwd):
        self.records[self.qualify(key or "default")] = cwd

    def get_record(self, key):
        return self.records.get(self.qualify(key or "default"))

    def enforce_no_refusal(self):
        if isinstance(self.scope.get(), PolicyRefusal):
            raise RuntimeError("terminal policy unavailable for active profile")

    def modules(self):
        modules = {}

        def stub(module_name, **attrs):
            module = modules.setdefault(module_name, ModuleType(module_name))
            vars(module).update(attrs)
            if "." in module_name:
                package, leaf = module_name.rsplit(".", 1)
                setattr(stub(package, __path__=[]), leaf, module)
            return module

        terminal = stub(
            "tools.terminal_tool", record_session_cwd=self.record,
            get_session_cwd=self.get_record, resolve_task_overrides=self.resolve,
            register_task_env_overrides=self.register_overrides,
            _resolve_container_task_id=self.collapse, _qualify_task_key=self.qualify,
            _task_env_overrides=self.overrides, _session_cwd=self.records,
            _session_cwd_lock=self.cwd_lock, _terminal_config_bridge_attempted=False,
            _get_env_config=lambda: {"cwd": self.prompt_cwd},
        )
        approval = stub("tools.approval", get_current_session_key=self.approval_key)
        policy = stub(
            "tools.terminal_scope", get_terminal_scope=self.scope.get,
            enforce_no_refusal=self.enforce_no_refusal, TerminalPolicyRefusal=PolicyRefusal,
        )
        stub("approval", __path__=[], context=approval)
        modules["approval.context"] = approval
        stub("terminal_backends", __path__=[], terminal_scope=policy, terminal_tool=terminal)
        modules.update({"terminal_backends.terminal_scope": policy, "terminal_backends.terminal_tool": terminal})
        server = stub(
            "tui_gateway.server", _sessions=self.sessions, _sessions_lock=self.sessions_lock,
            _bound_terminal_backend=lambda home: self.profile_backends.get(home, "local"),
        )
        stub("tui_gateway.session_workdir", _bound_terminal_backend=server._bound_terminal_backend)
        stub("hermes_cli.config", load_config_readonly=lambda: self.config, read_raw_config=lambda: self.config)
        stub("agent.runtime_cwd", resolve_agent_cwd=lambda: self.prompt_cwd)
        stub("agent.delegation_context", is_delegated_child_context=lambda: self.child)
        stub("agent.plugin_session_fork", current_turn_origin=lambda: None)
        stub("terminal_backends.hosted_scope", hosted_scope=lambda: object() if self.hosted else None)
        stub("gateway.session_context", bound_session_env=lambda key: self.bound.get(key, ""))
        stub("gateway.session_policy", active_policy=lambda: self.active_policy)
        stub("hermes_constants", get_hermes_home_override=lambda: self.profile,
             get_hermes_home=lambda: self.profile or "default", hermes_home_key=str)
        stub("tools.code_execution_tool", _get_execution_mode=lambda: "project")
        stub("tools.code_execution_env", _resolve_child_cwd=lambda mode, staging, task_id: self.get_record(task_id))
        return modules


class ContractFixture(unittest.TestCase):
    auto: str
    launch: str
    editor: str
    manual: str

    def setUp(self):
        # Use the Hermes scratch dir in the live checkout; allow an explicit root
        # elsewhere (e.g. a standalone checkout or a different OS).
        scratch = HERE.parents[4] / "cache" / "scratch" if len(HERE.parents) > 4 else None
        root = os.environ.get("STC_TEST_SCRATCH") or (scratch if scratch and scratch.is_dir() else None)
        tmp = tempfile.TemporaryDirectory(prefix="stc-contract-", dir=root)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        for name in ("auto", "launch", "editor", "manual"):
            path = base / name
            path.mkdir()
            setattr(self, name, str(path))
        self.host = Host()
        self.ctx = PluginContext({"default_dirs": dict.fromkeys(("cli", "gateway", "desktop"), self.auto)})
        self.enterContext(patch.dict(os.environ, {"HERMES_HOME": str(base)}))
        for name in RUNTIME_ENVS:
            os.environ.pop(name, None)
        plugin_dir = Path(os.environ.get("STC_PLUGIN_UNDER_TEST", HERE.parents[1])).resolve()
        source = plugin_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location("stc_contract_under_test", source)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        self.enterContext(patch.dict(sys.modules, {**self.host.modules(), spec.name: mod}))
        # Read source directly: no stale snapshot .pyc is used or written.
        exec(compile(source.read_bytes(), str(source), "exec"), mod.__dict__)
        self.mod = mod
        mod.register(self.ctx)

    def bind(self, key):
        self.host.approval.set(key)

    def start(self, sid, platform="cli"):
        # conversation_loop passes the durable id, model and platform, NOT task_id.
        # The approval route (if any) is ambient context, not a hook kwarg.
        self.host.bound.update(HERMES_SESSION_ID=sid, HERMES_SESSION_SOURCE=platform)
        if "on_session_start" in self.ctx.hooks:
            self.ctx.hooks["on_session_start"](session_id=sid, model="test-model", platform=platform)
        self.note(sid, platform)

    def guard(self, sid, task=None, command="pwd"):
        guard = self.ctx.hooks.get("pre_tool_call")
        if guard is None:
            return self.note(sid, self.host.bound.get("HERMES_SESSION_SOURCE", "cli"))
        guard(
            tool_name="terminal", args={"command": command}, session_id=sid,
            task_id=task or sid, tool_call_id="call", turn_id="turn",
            api_request_id="", conversation_id="", middleware_trace=[],
        )

    def note(self, sid, platform="telegram"):
        self.host.bound.update(HERMES_SESSION_ID=sid, HERMES_SESSION_SOURCE=platform)
        return self.ctx.hooks["pre_llm_call"](
            session_id=sid, task_id=sid, turn_id="turn", user_message="pwd",
            conversation_history=[], is_first_turn=True, model="test-model",
            platform=platform, parent_session_id="", sender_id="",
        )

    def tool(self, task, *, platform=None, **args):
        meta = {"platform": platform} if platform else {}
        return json.loads(self.ctx.tools["terminal_cwd"](args, task_id=task, **meta))

    def post(self, sid, *, result, args=None, status="ok", tool="terminal"):
        self.ctx.hooks["post_tool_call"](tool_name=tool, tool_call_id="call-one",
            session_id=sid, task_id=sid, platform="telegram",
            args={} if args is None else args, result=json.dumps(result), status=status)

    def seed(self, *keys, cwd=None):
        for key in keys:
            self.host.register_overrides(key, {"cwd": cwd or self.launch, "cwd_source": "process"})

    def assert_carriers(self, key, cwd):
        self.assertEqual(self.host.get_record(key), cwd, f"session cwd for {key!r}")
        if "pre_tool_call" not in self.ctx.hooks and key in self.host.overrides:
            original = self.editor if key == "editor-session" else self.launch
            self.assertEqual(self.host.overrides[key].get("cwd"), original, f"untouched override for {key!r}")


class TerminalCwdContract(ContractFixture):
    def test_os_empty_string_disables_global_default(self):
        self.ctx.settings["os"] = {sys.platform: {"cli": ""}}
        self.seed("one")
        self.start("one")
        self.assert_carriers("one", self.launch)

    def test_os_section_without_surface_uses_global_default(self):
        self.ctx.settings["os"] = {sys.platform: {"tui": ""}}
        self.seed("one")
        self.start("one")
        self.assert_carriers("one", self.auto)

    def test_nested_registry_uses_bare_name_when_settings_unavailable(self):
        self.ctx.settings.clear()
        self.host.config = {"plugins": {"entries": {BARE_NAME: {"settings": {"default_dirs": {"cli": self.auto}}}}}}
        self.seed("one")
        self.start("one")
        self.assert_carriers("one", self.auto)

    def test_acp_editor_workspace_survives_session_start(self):
        sid = "editor-session"
        # ACP _register_task_cwd sends a CWD-only override, without a TUI
        # explicit_cwd record or even cwd_source. ACP uses platform='acp'.
        self.host.register_overrides(sid, {"cwd": self.editor})
        self.start(sid, platform="acp")
        self.guard(sid)
        self.assert_carriers(sid, self.editor)

    def test_local_pin_leaves_shared_fallback_of_other_session_unchanged(self):
        pool = "shared:local-pool"
        self.host.collapsed.update({"one": pool, "two": pool})
        self.host.register_overrides(pool, {"cwd": self.launch, "cwd_source": "process", "sentinel": "keep"})
        before = dict(self.host.resolve("two"))
        self.seed("one")
        self.start("one")
        self.assert_carriers("one", self.auto)
        self.assertEqual(self.host.resolve("two"), before)
        self.assertIsNone(self.host.get_record("two"))

    def test_guard_with_only_collapsed_override_leaves_other_session_unchanged(self):
        self.host.collapsed.update({"one": "default", "two": "default"})
        self.seed("one", "default")
        self.start("one")
        # Restore the untouched fallback and remove the raw registration, as
        # when the host refreshes its registrations between tool calls.
        self.seed("default")
        self.host.overrides.pop("one")
        self.guard("one")
        self.assertEqual(self.host.resolve("two").get("cwd"), self.launch)
        self.assertIsNone(self.host.get_record("two"))

    def test_reset_disarms_both_approval_route_and_task_without_reverting_cwd(self):
        route, sid = "route:one", "durable-one"
        self.bind(route)
        self.seed(route, sid)
        self.start(sid, platform="telegram")
        for key in (route, sid):
            self.assert_carriers(key, self.auto)
        out = self.tool(sid, action="reset")
        self.assertTrue(out["ok"], out)
        for key in (route, sid):
            self.assert_carriers(key, self.auto)
        # Without an ambient route, the same task ID must not wake its old pin.
        self.seed(route, sid)  # host refreshes both records after reset; they are no longer managed
        self.guard(sid)
        self.assertEqual(self.host.get_record(sid), self.launch)
        self.assertEqual(self.host.get_record(route), self.launch)

    def test_manual_switch_updates_both_approval_route_and_task(self):
        route, sid = "route:one", "durable-one"
        self.bind(route)
        self.seed(route, sid)
        self.start(sid, platform="telegram")
        out = self.tool(sid, path=self.manual)
        self.assertTrue(out["ok"], out)
        for key in (route, sid):
            self.assert_carriers(key, self.manual)

    def test_new_session_on_same_route_gets_fresh_default_not_manual_pin(self):
        route, old_sid, new_sid = "route:one", "durable-old", "durable-new"
        self.bind(route)
        self.seed(route, old_sid)
        self.start(old_sid, platform="telegram")
        out = self.tool(old_sid, path=self.manual)
        self.assertTrue(out["ok"], out)
        self.start(old_sid, platform="telegram")  # a same-ID rebuild is not /new
        self.assert_carriers(route, self.manual)
        self.seed(route, new_sid)  # real /new clears the route cwd record
        self.start(new_sid, platform="telegram")  # /new retains the route but replaces session_id
        self.guard(new_sid)
        for key in (route, new_sid):
            self.assert_carriers(key, self.auto)

    def test_new_session_on_same_route_without_default_does_not_reassert_old_pin(self):
        route, old_sid, new_sid = "route:one", "durable-old", "durable-new"
        self.bind(route)
        self.seed(route, old_sid)
        self.start(old_sid, platform="telegram")
        self.assertTrue(self.tool(old_sid, path=self.manual)["ok"])
        self.ctx.settings.clear()
        self.seed(route, new_sid)  # host resets its own cwd for the new chat
        self.start(new_sid, platform="telegram")
        self.guard(new_sid)
        for key in (route, new_sid):
            self.assert_carriers(key, self.launch)

    def test_frozen_policy_with_launch_fallback_still_seeds_desktop(self):
        from types import SimpleNamespace

        self.bind("one")  # a desktop turn binds its approval key to the session key
        self.host.sessions['ui-id'] = {"session_key": "one", "explicit_cwd": False,
                                       "cwd": self.launch, "agent": SimpleNamespace(session_id="one")}
        self.host.bound["HERMES_UI_SESSION_ID"] = "ui-id"
        import json as _json
        self.host.active_policy = SimpleNamespace(
            request_json=_json.dumps({"cwd": self.launch, "cwd_explicit": False}), cwd=self.launch)
        self.seed('one')
        self.note('one', platform='desktop')
        self.assertEqual(self.host.get_record('one'), self.auto)

    def test_frozen_policy_with_picked_workspace_refuses(self):
        import json as _json
        from types import SimpleNamespace

        self.bind("one")
        self.host.sessions['ui-id'] = {"session_key": "one", "explicit_cwd": True,
                                       "cwd": self.editor, "agent": SimpleNamespace(session_id="one")}
        self.host.bound["HERMES_UI_SESSION_ID"] = "ui-id"
        self.host.active_policy = SimpleNamespace(
            request_json=_json.dumps({"cwd": self.editor, "cwd_explicit": True}), cwd=self.editor)
        self.note('one', platform='desktop')
        self.assertFalse(self.tool('one', path=self.manual, platform='desktop')['ok'])
        self.assertIsNone(self.host.get_record('one'))

    def test_archive_hides_then_restore_can_remanage(self):
        self.note('one', platform='cli')
        self.assertEqual(self.host.get_record('one'), self.auto)
        self.ctx.hooks['on_session_delete'](session_id='one', reason='archive', platform='cli')
        self.assertIsNone(self.host.get_record('one'))
        self.note('one', platform='cli')  # unarchived: same durable id is eligible again
        self.assertEqual(self.host.get_record('one'), self.auto)

    def test_permanent_delete_retires_the_id(self):
        self.note('one', platform='cli')
        self.ctx.hooks['on_session_delete'](session_id='one', reason='delete', platform='cli')
        self.note('one', platform='cli')
        self.assertIsNone(self.host.get_record('one'))
        self.assertFalse(self.tool('one', path=self.manual)['ok'])

    def test_active_ssh_scope_overrides_local_gateway_session_record(self):
        self._assert_active_remote_policy({"TERMINAL_ENV": "ssh"})

    def test_active_refusal_scope_overrides_local_gateway_session_record(self):
        self._assert_active_remote_policy(PolicyRefusal())

    def _assert_active_remote_policy(self, policy):
        route, sid = "route:one", "durable-one"
        self.bind(route)
        self.seed(route, sid)
        self.host.sessions[sid] = {"session_key": route, "profile_home": "local-profile"}
        self.host.scope.set(policy)
        self.start(sid, platform="telegram")
        # Isolate automatic-start effects from the explicit switch.
        with self.subTest(entry="on_session_start"):
            for key in (route, sid):
                self.assert_carriers(key, self.launch)
        self.seed(route, sid)
        with self.subTest(entry="manual switch"):
            out = self.tool(sid, path=self.manual)
            self.assertFalse(out["ok"], out)
            for key in (route, sid):
                self.assert_carriers(key, self.launch)

    def test_bound_ssh_profile_blocks_when_no_terminal_scope_is_active(self):
        sid = "remote-session"
        self.seed(sid)
        self.host.sessions[sid] = {"session_key": sid, "profile_home": "ssh-profile", "explicit_cwd": False}
        self.host.profile_backends["ssh-profile"] = "ssh"
        self.start(sid, platform="desktop")
        out = self.tool(sid, path=self.manual)
        self.assertFalse(out["ok"], out)
        self.assert_carriers(sid, self.launch)

    def test_active_refusal_suppresses_guard_reassertion_and_drift_note(self):
        route, sid = "route:one", "durable-one"
        self.bind(route)
        self.seed(route, sid)
        self.host.sessions[sid] = {"session_key": route, "profile_home": "local-profile"}
        self.start(sid, platform="telegram")
        self.host.prompt_cwd = self.launch
        self.host.scope.set(PolicyRefusal())
        with self.subTest(entry="pre_llm_call"):
            self.assertIsNone(self.note(sid))
        self.host.overrides[route]["cwd"] = self.launch
        self.guard(sid)
        with self.subTest(entry="pre_tool_call"):
            self.assertEqual(self.host.resolve(route).get("cwd"), self.launch)


if __name__ == "__main__":
    unittest.main(verbosity=2)
