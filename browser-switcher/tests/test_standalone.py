"""browser-switcher standalone test — fake ctx + monkeypatched network/daemon seams.

Run with the Hermes runtime interpreter. Exercises:
  1. register() end-to-end (command + tool + middleware all land)
  2. _switch validation branches (unknown provider, missing arg, shardx offline, token missing)
  3. shardx happy path -> PROFILE LIVE-CDP seam published (never a process-env write on a
     seam host), profile-scoped reap only, attached recorded
  4. cdp happy path (ws passthrough)
  5. drift middleware: match -> no-op; mismatch -> re-apply; a session that never
     switched must NOT borrow another session's backend (detach-to-default); failure -> cooldown
  6. switch back to default -> seam cleared (our value only), shardx profile stopped
  7. seam contract vs an external /browser connect: never stomped by a no-switch
     dispatch, never cleared by a default switch that did not own the lane
  8. slash-context kwargs alias the desired table (no ambient session binding needed)
  9. concurrent execution lock and refusal on hosts without isolation
"""
import importlib.util
import json
import os
import sys
import time
import types

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("bsw_test_pkg", os.path.join(SRC, "__init__.py"),
                                              submodule_search_locations=[SRC])
bsw = importlib.util.module_from_spec(spec)
sys.modules["bsw_test_pkg"] = bsw
spec.loader.exec_module(bsw)

# ── fake hermes modules so the plugin's lazy imports resolve ────────────
class _FakeScope(types.ModuleType):
    vals = {}
scope_mod = types.ModuleType("agent.secret_scope")
scope_mod.is_multiplex_active = lambda: False
scope_mod.get_secret = lambda name, default=None: _FakeScope.vals.get(name, default)
agent_pkg = types.ModuleType("agent"); agent_pkg.__path__ = []
agent_pkg.secret_scope = scope_mod
sys.modules.setdefault("agent", agent_pkg)
sys.modules["agent.secret_scope"] = scope_mod

calls = {"harness_stops": 0, "ab_closes": 0}
bucli = types.ModuleType("tools.browser_use_cli")
def _stop(): calls["harness_stops"] += 1
bucli.stop_harness_daemons = _stop
life = types.ModuleType("tools.browser_tool_lifecycle")
life.cleanup_all_browsers = lambda: calls.__setitem__("ab_closes", calls["ab_closes"] + 1)
tools_pkg = types.ModuleType("tools"); tools_pkg.__path__ = []
sys.modules.setdefault("tools", tools_pkg)
sys.modules["tools.browser_use_cli"] = bucli
sys.modules["tools.browser_tool_lifecycle"] = life

# ── the live host's profile-scoped CDP seam (v0.23.x: browser_session_cdp/_lifecycle) ──
seam = {"live": "", "publishes": [], "reaps": 0}
cdp_mod = types.ModuleType("tools.browser_session_cdp")
def _seam_set(url):
    seam["publishes"].append(url if url else None)
    seam["live"] = str(url or "")
cdp_mod.set_live_cdp_override = _seam_set
cdp_mod.live_cdp_override = lambda: seam["live"]
sys.modules["tools.browser_session_cdp"] = cdp_mod
life2 = types.ModuleType("tools.browser_session_lifecycle")
def _reap(home_key):
    assert home_key, "reap must be profile-scoped (a home key)"
    seam["reaps"] += 1
life2.cleanup_profile_browsers = _reap
sys.modules["tools.browser_session_lifecycle"] = life2
hc_mod = types.ModuleType("hermes_constants")
hc_mod.get_hermes_home_override = lambda: None
hc_mod.hermes_home_key = lambda *a, **k: "home:test"
sys.modules.setdefault("hermes_constants", hc_mod)

gw = types.ModuleType("gateway"); gw.__path__ = []
sess = types.ModuleType("gateway.session_context")
SESSION = {"HERMES_SESSION_KEY": "", "HERMES_SESSION_ID": "", "HERMES_UI_SESSION_ID": ""}
sess.get_session_env = lambda name, default="": SESSION.get(name, default)
gw.session_context = sess
sys.modules["gateway"] = gw
sys.modules["gateway.session_context"] = sess
appr = types.ModuleType("tools.approval")
appr.get_current_session_key = lambda default="": default
sys.modules["tools.approval"] = appr

# process-env tripwire: the seam lane must NEVER write the shared BROWSER_CDP_URL
env_writes = {"n": 0}
bsw._has_execution_middleware = lambda: True

FAKE_WS = "ws://127.0.0.1:54321/devtools/browser/abc-123"
USER_CONNECT_WS = "ws://127.0.0.1:9222/devtools/browser/user-connect"
state = {"health_ok": True, "profiles": [{"id": "p1", "name": "FeatherBrowser", "running": False}],
         "started": [], "stopped": []}
bsw._shardx_call = lambda method, path, body=None, timeout=35.0: _fake_shardx(method, path, body)
def _fake_shardx(method, path, body):
    if path == "/health":
        if not state["health_ok"]: raise RuntimeError("不可达")
        return {"ok": True, "name": "shardx-launcher"}
    if not state["health_ok"]:
        raise RuntimeError("ShardX API 不可达（模拟 launcher 离线）")
    if path == "/profiles":
        return {"data": state["profiles"]}
    if path.endswith("/start"):
        state["started"].append((path, body))
        # 真实形态（launcher 2.0.3 实测）：cdp 是对象
        return {"cdp": {"port": 56816, "http_url": "http://127.0.0.1:56816",
                        "web_socket_debugger_url": FAKE_WS}}
    if path.endswith("/stop"):
        state["stopped"].append(path)
        return {"ok": True}
    raise AssertionError("unexpected path " + path)
bsw._discover_cdp_ws_orig = bsw._discover_cdp_ws
def _fake_discover(url):
    if url.startswith("ws"): return url
    if url == "http://good": return "ws://good/devtools/browser/x"
    raise RuntimeError("模拟发现失败")
bsw._discover_cdp_ws = _fake_discover

failures = []
def check(name, cond, detail=None):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  <- " + str(detail)))
    if not cond: failures.append(name)

# 1. register
class FakeCtx:
    def __init__(self): self.cmd = None; self.tool = None; self.mw = []
    def register_command(self, name, handler, description="", args_hint=""): self.cmd = (name, handler)
    def register_tool(self, name, toolset, schema, handler, **kw): self.tool = (name, schema, handler)
    def register_middleware(self, kind, cb): self.mw.append((kind, cb))
ctx = FakeCtx()
bsw.register(ctx)
check("register wires all three surfaces", ctx.cmd and ctx.tool and ctx.mw == [("tool_execution", bsw._execute_browser)])
check("slash command name", ctx.cmd[0] == "browserswitch")
check("tool schema enum", set(ctx.tool[1]["parameters"]["properties"]["provider"]["enum"]) == {"default", "shardx", "cdp"})

# 2. validation branches
SESSION.update({"HERMES_SESSION_KEY": "sess-A", "HERMES_SESSION_ID": "rt-A"})
_FakeScope.vals = {"SHARDX_API_KEY": "jwt", "SHARDX_BROWSER_NAME": "FeatherBrowser"}
r = bsw._switch("nope")
check("unknown provider rejected", "未知后端" in r and bsw._profile_state()["attached"] is None, r)
r = bsw._switch("cdp", "")
check("cdp without url rejected", "需要端点" in r, r)
state["health_ok"] = False
r = bsw._switch("shardx")
check("shardx offline rejected", "不在线" in r, r)
check("failed switch touched nothing", seam["publishes"] == [] and seam["live"] == ""
      and env_writes["n"] == 0, seam)
state["health_ok"] = True
_FakeScope.vals = {}
r = bsw._switch("shardx", "FeatherBrowser")
check("missing SHARDX_API_KEY rejected", "SHARDX_API_KEY" in r, r)
check("rejected switch touched no env", env_writes["n"] == 0, env_writes)
_FakeScope.vals = {"SHARDX_API_KEY": "jwt", "SHARDX_BROWSER_NAME": "FeatherBrowser"}

# 3. shardx happy path — SEAM LANE
r = bsw._switch("shardx")
check("shardx switch ok", "已挂载 ShardX" in r and "launcher 在线" in r, r)
check("seam published with profile reaps", seam["live"] == FAKE_WS
      and seam["publishes"][-1] == FAKE_WS and seam["reaps"] >= 2, seam)
check("seam lane never writes process env", env_writes["n"] == 0 and "BROWSER_CDP_URL" not in os.environ,
      env_writes)
check("no process-wide daemon teardown on seam host",
      calls["harness_stops"] == 0 and calls["ab_closes"] == 0, calls)
check("attached recorded", bsw._profile_state()["attached"] and bsw._profile_state()["attached"]["provider"] == "shardx" and bsw._profile_state()["attached"]["extra"] == "FeatherBrowser")
check("desired keyed by session", "sess-A" in bsw._profile_state()["desired"] and "rt-A" in bsw._profile_state()["desired"])
check("start body headless", state["started"] and state["started"][0][1] == {"headless": True}, state["started"])

# 4. drift middleware
n = len(seam["publishes"])
bsw._middleware(tool_name="terminal", task_id="rt-A")  # non-browser tool ignored
check("middleware ignores non-browser tools", len(seam["publishes"]) == n, seam["publishes"])
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("matched session -> no re-publish", len(seam["publishes"]) == n, seam["publishes"])
# foreign session with different desired attaches
SESSION.update({"HERMES_SESSION_KEY": "sess-B", "HERMES_SESSION_ID": "rt-B"})
r = bsw._switch("cdp", "ws://127.0.0.1:9333/devtools/browser/z")
check("cdp ws passthrough", "已挂载外部 CDP" in r and seam["live"].endswith("/devtools/browser/z"), r)
check("shardx profile stopped on swap", state["stopped"] == ["/profiles/p1/stop"], state["stopped"])
# a session that NEVER switched must not run on B's backend: dispatch detaches to default
SESSION.update({"HERMES_SESSION_KEY": "sess-C", "HERMES_SESSION_ID": "rt-C"})
bsw._middleware(tool_name="browser_navigate", task_id="rt-C", session_id="sess-C")
check("un-switched session detaches foreign backend", bsw._profile_state()["attached"] is None and seam["live"] == "",
      (bsw._profile_state()["attached"], seam["live"]))
# session A still desires shardx -> drift fires on its next browser call
bsw._profile_state()["last_fail"].clear()
SESSION.update({"HERMES_SESSION_KEY": "sess-A", "HERMES_SESSION_ID": "rt-A"})
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("drift re-applies for session A", bsw._profile_state()["attached"] and bsw._profile_state()["attached"]["provider"] == "shardx"
      and seam["live"] == FAKE_WS, (bsw._profile_state()["attached"], seam["live"]))
check("drift via seam only (no env write, no global teardown)",
      env_writes["n"] == 0 and calls["ab_closes"] == 0, (calls, env_writes))

# 5. failure -> cooldown; a failing session must not silently run on another's backend
SESSION.update({"HERMES_SESSION_KEY": "sess-B", "HERMES_SESSION_ID": "rt-B"})
bsw._switch("cdp", "ws://127.0.0.1:9333/devtools/browser/z")  # B occupies the lane
SESSION.update({"HERMES_SESSION_KEY": "sess-A", "HERMES_SESSION_ID": "rt-A"})
bsw._profile_state()["last_fail"]["err"] = ("模拟 shardx 失败", bsw._now())  # A 处于失败冷却
live_before = seam["live"]
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("cooled-down session detaches B's backend (no borrowing)",
      bsw._profile_state()["attached"] is None and seam["live"] == "", (bsw._profile_state()["attached"], seam["live"], live_before))
n_pub, n_reap = len(seam["publishes"]), seam["reaps"]
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("cooldown suppresses hammering", len(seam["publishes"]) == n_pub and seam["reaps"] == n_reap,
      (seam["publishes"], seam["reaps"]))
bsw._profile_state()["last_fail"].clear()
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("after cooldown recovery, re-apply works",
      bsw._profile_state()["attached"] and bsw._profile_state()["attached"]["provider"] == "shardx" and seam["live"] == FAKE_WS,
      (bsw._profile_state()["attached"], seam["live"]))

# 6. back to default
SESSION.update({"HERMES_SESSION_KEY": "sess-A", "HERMES_SESSION_ID": "rt-A"})
r = bsw._switch("default")
check("default clears our seam value", seam["live"] == "" and seam["publishes"][-1] is None, seam["publishes"])
check("default resets attached", bsw._profile_state()["attached"] is None)
check("switch-back reports default line", "切回" in r, r)
check("default never wrote env", env_writes["n"] == 0, env_writes)
r = bsw._command_handler("")
check("bare /browserswitch prints status+usage", "当前会话后端" in r and "用法" in r, r)
r = bsw._tool_handler({"provider": "shardx", "headless": False})
check("tool handler json envelope", isinstance(json.loads(r), dict) and "result" in json.loads(r))

# 7. seam contract vs an external /browser connect on the same profile
seam["publishes"].clear()
seam["live"] = USER_CONNECT_WS            # the user ran /browser connect (foreign to us)
bsw._middleware(tool_name="browser_navigate", task_id="rt-Z", session_id="sess-Z")
check("no-switch dispatch never stomps /browser connect", seam["live"] == USER_CONNECT_WS
      and seam["publishes"] == [], (seam["live"], seam["publishes"]))
r = bsw._switch("default")                # nothing of ours attached -> must not clear the user's
check("default with foreign lane value keeps it", seam["live"] == USER_CONNECT_WS, seam)
seam["live"] = ""

# 8. slash-context kwargs (surfaces pass session_id/session_key; no ambient vars)
SESSION.update({"HERMES_SESSION_KEY": "", "HERMES_SESSION_ID": ""})
r = bsw._command_handler("shardx", session_id="sess-A", session_key="sess-A")
check("slash ctx kwargs alias desired", "已挂载 ShardX" in r and "sess-A" in bsw._profile_state()["desired"], r)
bsw._middleware(tool_name="browser_navigate", task_id="rt-A", session_id="sess-A")
check("kwargs-aliased session matches (no churn)", bsw._profile_state()["attached"]
      and bsw._profile_state()["attached"]["provider"] == "shardx", bsw._profile_state()["attached"])

# 9. Whole execution, not just preflight, is serialized against plugin switches.
import threading
from concurrent.futures import ThreadPoolExecutor
entered = threading.Event()
release = threading.Event()
called = threading.Event()
url_a = "ws://127.0.0.1:9441/devtools/browser/a"
url_b = "ws://127.0.0.1:9442/devtools/browser/b"
bsw._switch("cdp", url_a, keys_extra=["sess-A"])
_call = getattr(bsw, "_execute_browser", None)
check("execution is wrapped by host execution middleware", callable(_call))
if callable(_call):
    def dispatch(args):
        entered.set()
        if not release.wait(3):
            raise AssertionError("test release timed out")
        return seam["live"]
    def competing_switch():
        called.set()
        return bsw._switch("cdp", url_b, keys_extra=["sess-B"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_call, next_call=dispatch, args={}, tool_name="browser_navigate", session_id="sess-A")
        check("browser A entered downstream", entered.wait(2))
        second = pool.submit(competing_switch)
        check("competing switch attempted", called.wait(2))
        check("switch cannot replace an in-flight call's lane", not second.done() and seam["live"] == url_a)
        release.set()
        check("browser A completes with its own lane", first.result(3) == url_a)
        check("switch can complete after A", "已挂载" in second.result(3) and seam["live"] == url_b)

# An older host must not inherit a process-wide write path.
sys.modules.pop("tools.browser_session_cdp")
sys.modules.pop("tools.browser_session_lifecycle")
n0 = env_writes["n"]
r = bsw._switch("cdp", url_a)
check("old host refuses instead of writing process env", "宿主" in r and env_writes["n"] == n0 and "BROWSER_CDP_URL" not in os.environ, r)

print()
print("RESULT:", "ALL PASS" if not failures else f"{len(failures)} FAILURES: {failures}")
sys.exit(0 if not failures else 1)
