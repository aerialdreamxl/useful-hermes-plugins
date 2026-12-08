"""Ownership and concurrency regressions — fake ctx + monkeypatched network/daemon seams.

Same offline contract as test_standalone.py: no ShardX, no real browser, no network.
Reproduces (red before the fix, green after):
  A. _shardx_start must not stop a profile the plugin never started (UI / other user).
  B. _mount must not tear down or roll back over a lane value another actor published
     between reap and publish (concurrent new mount / external /browser connect).
  C. A failed switch must clean up the instance IT started — and only that instance.
  D. Detach-to-default must not stop a ShardX profile the plugin does not own.

Run with the Hermes runtime interpreter: python -B tests/test_ownership_concurrency.py
"""
import importlib.util
import os
import sys
import types

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("bsw_own_pkg", os.path.join(SRC, "__init__.py"),
                                              submodule_search_locations=[SRC])
bsw = importlib.util.module_from_spec(spec)
sys.modules["bsw_own_pkg"] = bsw
spec.loader.exec_module(bsw)

# ── fake hermes modules (same seam shapes as test_standalone.py) ─────────
scope_mod = types.ModuleType("agent.secret_scope")
scope_mod.is_multiplex_active = lambda: False
scope_mod.get_secret = lambda name, default=None: {"SHARDX_API_KEY": "jwt",
                                                  "SHARDX_BROWSER_NAME": "FeatherBrowser"}.get(name, default)
agent_pkg = types.ModuleType("agent"); agent_pkg.__path__ = []
agent_pkg.secret_scope = scope_mod
sys.modules.setdefault("agent", agent_pkg)
sys.modules["agent.secret_scope"] = scope_mod

seam = {"live": "", "publishes": [], "reaps": 0, "race_url": "", "race_on": "reap", "race_at": 1, "reap_fail_at": 0}
cdp_mod = types.ModuleType("tools.browser_session_cdp")
def _seam_set(url):
    seam["publishes"].append(url if url else None)
    seam["live"] = str(url or "")
    if seam["race_url"] and seam["race_on"] == "publish":
        # Another actor publishes right after our publish (before the second reap).
        seam["live"] = seam["race_url"]
        seam["race_url"] = ""
cdp_mod.set_live_cdp_override = _seam_set
cdp_mod.live_cdp_override = lambda: seam["live"]
tools_pkg = types.ModuleType("tools"); tools_pkg.__path__ = []
sys.modules.setdefault("tools", tools_pkg)
sys.modules["tools.browser_session_cdp"] = cdp_mod
life2 = types.ModuleType("tools.browser_session_lifecycle")
def _reap(home_key):
    assert home_key, "reap must be profile-scoped (a home key)"
    seam["reaps"] += 1
    failed = seam["reap_fail_at"] == seam["reaps"]
    if seam["race_url"] and seam["race_on"] == "reap" and seam["reaps"] == seam["race_at"]:
        # Right after the targeted reap, another actor (new mount / external connect) publishes.
        seam["live"] = seam["race_url"]
        seam["race_url"] = ""
    if failed:
        raise RuntimeError("模拟 reap 失败")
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
bsw._has_execution_middleware = lambda: True

state = {"running": {}, "started": [], "stopped": [], "next_port": 56900,
         "start_cdp_missing": False, "fail_endpoint_check": False}
def _fake_shardx(method, path, body=None, timeout=35.0):
    if path == "/health":
        return {"ok": True}
    if path == "/profiles":
        return {"data": [{"id": "p1", "name": "FeatherBrowser", "running": state["running"].get("p1", False)}]}
    if path.endswith("/start"):
        pid = path.split("/")[2]
        state["started"].append(path)
        state["running"][pid] = True
        state["next_port"] += 1
        if state["start_cdp_missing"]:
            return {"cdp_error": "模拟无 cdp"}
        return {"cdp": {"port": state["next_port"],
                        "web_socket_debugger_url": f"ws://127.0.0.1:{state['next_port']}/devtools/browser/{pid}"}}
    if path.endswith("/stop"):
        pid = path.split("/")[2]
        state["stopped"].append(path)
        state["running"][pid] = False
        return {"ok": True}
    raise AssertionError("unexpected path " + path)
bsw._shardx_call = _fake_shardx
bsw._discover_cdp_ws = lambda url: url if url.startswith("ws") else "ws://127.0.0.1:9222/devtools/browser/x"

failures = []
def check(name, cond, detail=None):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  <- " + str(detail)))
    if not cond:
        failures.append(name)

def reset():
    bsw._profile_states.clear()
    seam.update(live="", publishes=[], reaps=0, race_url="", race_on="reap", race_at=1, reap_fail_at=0)
    state.update(running={}, started=[], stopped=[], start_cdp_missing=False, fail_endpoint_check=False)
    SESSION.update(HERMES_SESSION_KEY="sess-A", HERMES_SESSION_ID="rt-A")

# A. a profile already running in the ShardX UI belongs to the user, not the plugin
reset()
state["running"]["p1"] = True
r = bsw._switch("shardx")
check("A1 UI-running profile is refused, not stopped",
      "切换失败" in r and state["stopped"] == [] and state["running"]["p1"] is True,
      (r, state["stopped"]))
check("A2 refused start kept lane and state untouched",
      seam["publishes"] == [] and bsw._profile_state()["attached"] is None, seam)
state["running"]["p1"] = False
r = bsw._switch("shardx")
check("A3 non-running profile still starts normally", "已挂载 ShardX" in r and state["started"], r)

# B. concurrent publish between reap and publish must survive both ways
reset()
FOREIGN = "ws://127.0.0.1:9222/devtools/browser/external-connect"
seam["race_url"] = FOREIGN
r = bsw._switch("cdp", "ws://127.0.0.1:9441/devtools/browser/a")
check("B1 mount yields to a concurrent foreign publish",
      "切换失败" in r and seam["live"] == FOREIGN and bsw._profile_state()["attached"] is None,
      (r, seam["live"]))
reset()
bsw._switch("cdp", "ws://127.0.0.1:9441/devtools/browser/a")
n0 = seam["reaps"]
seam["race_url"] = FOREIGN
seam["race_at"] = n0 + 1   # foreign publish lands right after the detach's first reap
r = bsw._switch("default")
check("B1d detach yields to a concurrent foreign publish",
      "切换失败" in r and seam["live"] == FOREIGN, (r, seam["live"]))
reset()
seam["reap_fail_at"] = 1
r = bsw._switch("cdp", "ws://127.0.0.1:9441/devtools/browser/a")
check("B2 failed reap rolls back without clobbering the lane",
      "切换失败" in r and seam["live"] == "" and bsw._profile_state()["attached"] is None,
      (r, seam["live"]))
reset()
bsw._switch("cdp", "ws://127.0.0.1:9441/devtools/browser/a")
n0 = seam["reaps"]
seam["race_url"] = FOREIGN
seam["race_at"] = n0 + 2   # foreign re-publish lands right after our (failed) second reap
seam["reap_fail_at"] = n0 + 2
r = bsw._switch("default")
check("B3 rollback after failed reap keeps the concurrent publish",
      "切换失败" in r and seam["live"] == FOREIGN, (r, seam["live"]))

# C. a failed switch cleans up only the instance it started
reset()
state["start_cdp_missing"] = True
r = bsw._switch("shardx")
check("C1 started-but-unusable instance is stopped on failure",
      "切换失败" in r and state["stopped"] == ["/profiles/p1/stop"], (r, state["stopped"]))
reset()
state["fail_endpoint_check"] = True
_orig_check = bsw._check_cdp_endpoint
def _check_then_fail(url):
    if state["fail_endpoint_check"] and "56" in url:
        state["fail_endpoint_check"] = False
        raise RuntimeError("模拟白名单拒绝")
    return _orig_check(url)
bsw._check_cdp_endpoint = _check_then_fail
r = bsw._switch("shardx")
check("C2 endpoint-check failure also stops the fresh instance",
      "切换失败" in r and state["stopped"] == ["/profiles/p1/stop"], (r, state["stopped"]))
bsw._check_cdp_endpoint = _orig_check
reset()
state["running"]["p1"] = True
r = bsw._switch("shardx")
check("C3 failed switch never stops a pre-existing instance",
      "切换失败" in r and state["stopped"] == [], (r, state["stopped"]))

# D. detach-to-default must not stop a ShardX profile the plugin never started
reset()
bsw._profile_state()["attached"] = {"provider": "shardx", "cdp": "ws://127.0.0.1:56999/devtools/browser/p1",
                                    "shardx_profile_id": "p1", "extra": "FeatherBrowser",
                                    "headless": True, "for_keys": {"sess-B"}}
bsw._profile_state()["owned_cdp"] = ""   # legacy/foreign state: nothing of ours on the lane
SESSION.update(HERMES_SESSION_KEY="sess-C", HERMES_SESSION_ID="rt-C")
ok = bsw._detach_to_default(["sess-C", "rt-C"])
check("D1 detach keeps a foreign shardx instance running",
      ok and state["stopped"] == [] and bsw._profile_state()["attached"] is None,
      (ok, state["stopped"]))

print()
print("RESULT:", "ALL PASS" if not failures else f"{len(failures)} FAILURES: {failures}")
sys.exit(0 if not failures else 1)