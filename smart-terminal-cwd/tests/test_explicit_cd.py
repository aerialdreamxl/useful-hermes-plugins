# -*- coding: utf-8 -*-
"""smart-terminal-cwd 审计修复回归（2026-11-29）：显式 cd 不再被重申改写。

假会话/假后端全部走 sys.modules 桩（tools.terminal_tool / tools.approval /
tui_gateway.server / hermes_cli.config / agent.runtime_cwd），不依赖宿主在盘。
覆盖四项验收：新会话默认生效、显式 cd 后下一条命令不被改回、远端会话后端
不误用本地自动值、无效目录/宿主拒绝时如实报错不静默。

stdlib unittest（本机无 pytest）：python -m unittest discover -s tests -v
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CURRENT = {"key": "", "config": {}, "prompt_cwd": ""}


# ----------------------------------------------------------- 宿主桩

def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


class _FakeCore:
    """tools.terminal_tool + tui_gateway.server 的进程内替身。

    sessions 是**活 dict**（server._sessions 同款语义，模块属性与 core 同一对象）：
    测试直接增删会话记录即可生效。"""

    def __init__(self):
        self.session_cwd = {}          # key -> recorded cwd（命令后核心回写）
        self.overrides = {}            # key -> 注册 dict 本体（原位写回语义）
        self.sessions = {}             # sid -> 会话记录（profile_home/explicit_cwd）
        self.backend_fn = lambda ph: "local"  # profile_home -> 后端名（测试用 _set_backend 替换）

    def _set_backend(self, fn):
        setattr(self, "backend_fn", fn)

    # -- tools.terminal_tool 面 ----------------------------------------
    def record_session_cwd(self, key, cwd):
        if isinstance(cwd, str) and cwd.strip():
            self.session_cwd[str(key or "default")] = cwd

    def get_session_cwd(self, key):
        return self.session_cwd.get(str(key or "default"))

    def resolve_task_overrides(self, key):
        return self.overrides.get(str(key or "default")) or {}

    def _resolve_container_task_id(self, key):
        return key

    # -- tui_gateway.server 面 ------------------------------------------
    def bound_terminal_backend(self, profile_home):
        return self.backend_fn(profile_home) if profile_home else "local"

    def add_session(self, key, *, explicit=False, profile_home=None):
        rec = self.sessions.setdefault(key, {"session_key": key})
        if explicit:
            rec["explicit_cwd"] = True
        if profile_home:
            rec["profile_home"] = profile_home
        return rec


def _load_plugin(core):
    approval = _mod("tools.approval",
                    get_current_session_key=lambda default="default": CURRENT["key"] or default)
    terminal_tool = _mod("tools.terminal_tool",
                         record_session_cwd=core.record_session_cwd,
                         get_session_cwd=core.get_session_cwd,
                         resolve_task_overrides=core.resolve_task_overrides,
                         _resolve_container_task_id=core._resolve_container_task_id)
    _mod("tools", approval=approval, terminal_tool=terminal_tool)
    _mod("tui_gateway.server",
         _sessions=core.sessions,  # 活 dict
         _bound_terminal_backend=core.bound_terminal_backend)
    _mod("tui_gateway", server=sys.modules["tui_gateway.server"])
    cfg = _mod("hermes_cli.config", load_config_readonly=lambda: dict(CURRENT["config"]))
    _mod("hermes_cli", config=cfg)
    runtime_cwd = _mod("agent.runtime_cwd", resolve_agent_cwd=lambda: CURRENT["prompt_cwd"])
    _mod("agent", runtime_cwd=runtime_cwd)

    spec = importlib.util.spec_from_file_location(
        "smart_terminal_cwd_under_test", os.path.join(PLUGIN_DIR, "__init__.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["smart_terminal_cwd_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Ctx:
    """PluginContext 替身：get_config 只回 settings 子树。"""

    def __init__(self, settings):
        self._s = settings
        self.plugin_id = "smart-terminal-cwd"

    def get_config(self, key, default=None):
        return self._s.get(key, default)


class _Base(unittest.TestCase):
    def setUp(self):
        # resolve() 展开 Windows 8.3 短路径（tempfile 落在 C:\Users\AERIAL~1 下），
        # 与插件内部 Path.resolve() 的长路径保持同一字面量。
        self.tmp = str(Path(tempfile.mkdtemp(prefix="stc-test-")).resolve())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.pin = os.path.join(self.tmp, "pinned")
        self.other = os.path.join(self.tmp, "elsewhere")
        self.launch = os.path.join(self.tmp, "launch")
        for d in (self.pin, self.other, self.launch):
            os.makedirs(d, exist_ok=True)
        os.environ["SMART_TERMINAL_CWD_SURFACE"] = "cli"
        os.environ.pop("TERMINAL_ENV", None)
        CURRENT["key"] = "sess-1"
        CURRENT["config"] = {}
        CURRENT["prompt_cwd"] = ""
        self.core = _FakeCore()
        self.mod = _load_plugin(self.core)
        self.ctx = _Ctx({"default_dirs": {"cli": self.pin}, "os": {}})

    def tearDown(self):
        os.environ.pop("SMART_TERMINAL_CWD_SURFACE", None)
        self.mod._tg_probe.clear()
        for name in ("tools", "tools.approval", "tools.terminal_tool", "tui_gateway",
                     "tui_gateway.server", "hermes_cli", "hermes_cli.config",
                     "agent", "agent.runtime_cwd", "smart_terminal_cwd_under_test"):
            sys.modules.pop(name, None)

    def _register(self, key, cwd, source="process"):
        self.core.overrides[key] = {"cwd": cwd, "cwd_source": source}

    def _start(self):
        hook = self.mod._make_on_session_start(self.ctx)
        hook(session_id="sess-1", platform="cli", task_id="sess-1")

    def _guard(self, command=None, code=None, tool="terminal"):
        guard = self.mod._make_pre_tool_call(self.ctx)
        args = {"command": command} if tool == "terminal" else {"code": code}
        guard(tool_name=tool, task_id="sess-1", args=args)


class TestDefaultPin(_Base):
    """验收 1：新会话默认生效。"""

    def test_new_session_pin_applied(self):
        self._register("sess-1", self.launch)
        self._start()
        self.assertEqual(self.mod._pinned.get("sess-1"), self.pin)
        self.assertEqual(self.core.get_session_cwd("sess-1"), self.pin)
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.pin)

    def test_host_wipe_still_repaired(self):
        # 宿主 _register_session_cwd 冲值：overrides 回启动目录、记录还在钉值 → 守卫补写
        self._register("sess-1", self.launch)
        self._start()
        self.core.overrides["sess-1"]["cwd"] = self.launch  # 宿主冲值
        self._guard(command="ls -la")
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.pin)
        self.assertNotIn("sess-1", self.mod._released)

    def test_explicit_workspace_never_pinned(self):
        # 修复 (a)：会话已有宿主显式工作区 → 起点默认值不生效
        self.core.add_session("sess-1", explicit=True)
        self._register("sess-1", self.other, source="session")
        self._start()
        self.assertNotIn("sess-1", self.mod._pinned)
        self.assertIsNone(self.core.get_session_cwd("sess-1"))
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.other)


class TestExplicitCd(_Base):
    """验收 2：显式 cd 后下一条命令不被改回。"""

    def test_cd_command_releases_next_call(self):
        # 守卫看见 cd 命令 → 记账；命令真实挪走记录 → 下一轮让位且不再改回
        self._register("sess-1", self.launch)
        self._start()
        self._guard(command=f"cd {self.other} && ls")
        self.assertIn("sess-1", self.mod._cd_pending)
        self.assertNotIn("sess-1", self.mod._released)
        self.core.record_session_cwd("sess-1", self.other)  # cd 真实生效
        self._guard(command="ls")
        self.assertIn("sess-1", self.mod._released)
        # 再下一条：守卫静默，记录/overrides 都不回钉值
        self.core.overrides["sess-1"]["cwd"] = self.launch  # 即便宿主此刻冲值也不拖回
        self._guard(command="pwd")
        self.assertEqual(self.core.get_session_cwd("sess-1"), self.other)

    def test_carrier_evidence_release_without_fingerprint(self):
        # 漂移发生在守卫没看见的命令上（子进程里换目录等）：记录离开钉值、
        # overrides 仍==钉值——宿主冲值必经 register_task_env_overrides 同写
        # 两载体，造不出这种组合 → 判定为显式换目录，直接让位。
        self._register("sess-1", self.launch)
        self._start()
        self.core.record_session_cwd("sess-1", self.other)
        self._guard(command="ls")
        self.assertIn("sess-1", self.mod._released)
        self.assertEqual(self.core.get_session_cwd("sess-1"), self.other)

    def test_failed_cd_does_not_release(self):
        # cd 记账后记录没挪（命令失败/被拒）：撤销记账，恢复守护，照常补写宿主冲值
        self._register("sess-1", self.launch)
        self._start()
        self._guard(command=f"cd {self.tmp}/nonexistent")
        self.assertIn("sess-1", self.mod._cd_pending)
        self.core.overrides["sess-1"]["cwd"] = self.launch  # 模拟宿主冲值
        self._guard(command="ls")
        self.assertNotIn("sess-1", self.mod._released)   # 未兑现 → 让位未发生
        self.assertNotIn("sess-1", self.mod._cd_pending)  # 记账已撤销
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.pin)

    def test_execute_code_chdir_released(self):
        self._register("sess-1", self.launch)
        self._start()
        self.core.record_session_cwd("sess-1", self.other)
        self._guard(code=f"import os\nos.chdir(r'{self.other}')\nprint(os.getcwd())", tool="execute_code")
        self.assertIn("sess-1", self.mod._released)

    def test_explicit_switch_reclaims_session(self):
        # force 通道：/terminal-cwd <路径> 按用户意图重新接管并清除让位状态
        self._register("sess-1", self.launch)
        self._start()
        self.core.record_session_cwd("sess-1", self.other)
        self._guard(command="ls")
        self.assertIn("sess-1", self.mod._released)
        msg = self.mod._set_session_cwd(self.pin, task_id="sess-1")
        self.assertIn("已切换", msg)
        self.assertNotIn("sess-1", self.mod._released)
        self.assertNotIn("sess-1", self.mod._cd_pending)
        self.assertEqual(self.core.get_session_cwd("sess-1"), self.pin)

    def test_clear_removes_release_state(self):
        self._register("sess-1", self.launch)
        self._start()
        self.core.record_session_cwd("sess-1", self.other)
        self._guard(command="ls")
        self.assertIn("sess-1", self.mod._released)
        msg = self.mod._clear_session_cwd(task_id="sess-1")
        self.assertIn("已停止接管", msg)
        self.assertNotIn("sess-1", self.mod._released)
        self.assertNotIn("sess-1", self.mod._pinned)


class TestRemoteBackend(_Base):
    """验收 3：远端会话后端不误用本地自动值。"""

    def test_session_ssh_profile_not_pinned(self):
        # 进程是 local（TERMINAL_ENV 空、config 空），但会话绑的 profile 是 ssh
        self.core.add_session("sess-1", profile_home="D:/profiles/sshbox")
        self.core._set_backend(lambda ph: "ssh" if ph == "D:/profiles/sshbox" else "local")
        self._register("sess-1", self.launch)
        self._start()
        self.assertNotIn("sess-1", self.mod._pinned)
        self.assertIsNone(self.core.get_session_cwd("sess-1"))
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.launch)

    def test_process_docker_config_backend_blocks(self):
        # in-process gateway 不做 TERMINAL_ENV 桥接：后端只写在 config 里
        CURRENT["config"] = {"terminal": {"backend": "docker"}}
        self._register("sess-1", self.launch)
        self._start()
        self.assertNotIn("sess-1", self.mod._pinned)

    def test_process_env_docker_blocks(self):
        os.environ["TERMINAL_ENV"] = "docker"
        try:
            self._register("sess-1", self.launch)
            self._start()
            self.assertNotIn("sess-1", self.mod._pinned)
        finally:
            os.environ.pop("TERMINAL_ENV", None)

    def test_bound_local_session_can_pin_under_docker_launch(self):
        self.core.sessions["ui-1"] = {"session_key": "sess-1", "profile_home": "profile-local"}
        self._register("sess-1", self.launch)
        CURRENT["config"] = {"terminal": {"backend": "docker"}}
        self._start()
        self.assertEqual(self.core.get_session_cwd("sess-1"), self.pin)
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.pin)

    def test_start_does_not_probe_remote_cwd(self):
        self.core.add_session("sess-1", profile_home="profile-ssh")
        self.core._set_backend(lambda ph: "ssh")
        self.ctx._s["default_dirs"]["cli"] = "//fake-remote/workspace"
        calls = []
        orig = self.mod._expand
        self.mod._expand = lambda raw: (calls.append(raw), orig(raw))[1]
        self.addCleanup(setattr, self.mod, "_expand", orig)
        self._start()
        self.assertEqual(calls, [])  # 远端会话：先拒再解析，不本地 stat 远端路径

    def test_guard_skips_when_session_becomes_remote(self):
        self._register("sess-1", self.launch)
        self._start()
        self.assertIn("sess-1", self.mod._pinned)
        # 会话中途绑到远端 profile：守卫重申必须让位（自动值不再适用）
        self.core.add_session("sess-1", profile_home="D:/profiles/sshbox")
        self.core._set_backend(lambda ph: "ssh" if ph == "D:/profiles/sshbox" else "local")
        self.core.overrides["sess-1"]["cwd"] = self.launch
        self._guard(command="ls")
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.launch)


class TestHonestFailure(_Base):
    """验收 4：无效目录/宿主拒绝如实报错，不静默。"""

    def test_set_missing_dir_rejected(self):
        msg = self.mod._set_session_cwd(os.path.join(self.tmp, "ghost"), task_id="sess-1")
        self.assertIn("拒绝", msg)

    def test_tool_handler_reports_failure(self):
        import json
        out = json.loads(self.mod._tool_handler({"path": os.path.join(self.tmp, "ghost")}, task_id="sess-1"))
        self.assertFalse(out["ok"])
        self.assertIn("拒绝", out["detail"])

    def test_explicit_switch_on_explicit_workspace_reports(self):
        # 宿主显式工作区红线：force 切换也如实告知未写入，不假报成功
        self.core.add_session("sess-1", explicit=True)
        self._register("sess-1", self.other, source="session")
        msg = self.mod._set_session_cwd(self.pin, task_id="sess-1")
        self.assertIn("切换失败", msg)
        self.assertEqual(self.core.resolve_task_overrides("sess-1")["cwd"], self.other)
        self.assertNotIn("sess-1", self.mod._pinned)

    def test_remote_switch_reports_failure(self):
        self.core.add_session("sess-1", profile_home="D:/profiles/sshbox")
        self.core._set_backend(lambda ph: "ssh")
        import json
        out = json.loads(self.mod._tool_handler({"path": self.pin}, task_id="sess-1"))
        self.assertFalse(out["ok"])
        self.assertIn("切换失败", out["detail"])
        self.assertNotIn("sess-1", self.mod._pinned)

    def test_stale_pin_dir_logged_not_silent(self):
        # 钉值目录被删：守卫重申失败必须留下日志（不静默假装在管）
        import shutil
        self._register("sess-1", self.launch)
        self._start()
        shutil.rmtree(self.pin)
        self.core.overrides["sess-1"]["cwd"] = self.launch
        with self.assertLogs("smart_terminal_cwd_under_test", level="INFO") as cm:
            self._guard(command="ls")
        self.assertTrue(any("re-assert skipped" in line for line in cm.output))


class TestPreLlmNoteStandsDown(_Base):
    """便签通道同步让位（修复 c 的提示词侧）。"""

    def test_note_not_sent_after_cd(self):
        self._register("sess-1", self.launch)
        self._start()
        CURRENT["prompt_cwd"] = self.launch  # 双通道漂移：提示词还在启动目录
        self.core.record_session_cwd("sess-1", self.other)
        self._guard(command=f"cd {self.other}")
        self.assertIn("sess-1", self.mod._released)
        note = self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1", conversation_history=[])
        self.assertIsNone(note)

    def test_note_still_sent_when_pinned(self):
        # 未让位时漂移便签照常（旧行为不回归）
        self._register("sess-1", self.launch)
        self._start()
        CURRENT["prompt_cwd"] = self.launch
        note = self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1", conversation_history=[])
        self.assertIsInstance(note, dict)
        self.assertIn("context", note)


    def test_note_checks_recorded_cwd_before_next_tool_call(self):
        self._register("sess-1", self.launch)
        self._start()
        CURRENT["prompt_cwd"] = self.launch
        self.core.record_session_cwd("sess-1", self.other)
        self.assertIsNone(self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1"))

    def test_note_checks_overrides_carrier(self):
        self._register("sess-1", self.launch)
        self._start()
        CURRENT["prompt_cwd"] = self.launch
        self.core.overrides["sess-1"]["cwd"] = self.other
        self.assertIsNone(self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1"))

    def test_note_does_not_probe_remote_paths(self):
        self._start()
        CURRENT["prompt_cwd"] = "//fake-remote/workspace"
        self.core.add_session("sess-1", profile_home="profile-ssh")
        self.core._set_backend(lambda ph: "ssh")
        calls = []
        orig = self.mod._same_cwd
        self.mod._same_cwd = lambda a, b: (calls.append((a, b)), orig(a, b))[1]
        self.addCleanup(setattr, self.mod, "_same_cwd", orig)
        self.assertIsNone(self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1"))
        self.assertEqual(calls, [])  # 远端判定先于任何路径比较/宣称

    def test_note_does_not_claim_deleted_directory(self):
        self._start()
        CURRENT["prompt_cwd"] = self.launch
        shutil.rmtree(self.pin)
        self.assertIsNone(self.mod._make_pre_llm_call(self.ctx)(task_id="sess-1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
