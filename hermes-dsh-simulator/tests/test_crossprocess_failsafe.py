# -*- coding: utf-8 -*-
"""hermes-dsh-simulator 跨进程 fail-safe 回归（standalone，无 pytest，假宿主）。

本轮修复（先红后绿）：跨进程退出/接管后的旧会话状态不得被盲目复用；
宿主缺少可靠信号时 fail-safe 退让。

* D1 中间件 reconcile：内存 mode=minimal 但盘上记录已墓碑/过期时，必须退让
  （clear_mode + 摘标签 + 撤注入），不得继续按 minimal 续管。
* D2 can_enable：既无桌面记录也无 CLI ref（零信号）时拒绝 enable（原放行）。
* D3 /dshsim minimal：宿主未喂 session_id 且解析仅落在环境继承键（surface=env）时拒绝。

运行：python -B tests/test_crossprocess_failsafe.py
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.dirname(PLUGIN_ROOT))

_PKG = os.path.basename(PLUGIN_ROOT)
state = importlib.import_module("%s.dsh_modes.state" % _PKG)
registry = importlib.import_module("%s.dsh_modes.registry" % _PKG)
middleware = importlib.import_module("%s.dsh_modes.middleware" % _PKG)
sessions = importlib.import_module("%s.dsh_modes.sessions" % _PKG)
commands = importlib.import_module("%s.dsh_modes.commands" % _PKG)
inject = importlib.import_module("%s.dsh_modes.inject" % _PKG)
titles = importlib.import_module("%s.dsh_modes.titles" % _PKG)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print("%s %s%s" % ("PASS" if condition else "FAIL", name, (" | " + detail) if detail else ""))


def _iso(days_ago):
    return (datetime.now().astimezone() - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _reset_store(tmp, name):
    store = os.path.join(tmp, name)
    os.environ["HERMES_DSHSIM_STORE"] = store
    state._cache["data"] = None
    state._cache["mtime"] = None
    state._dead_keys.clear()
    registry._modes.clear()
    registry._aliases.clear()
    return store


def _write_payload(store, sessions_map):
    with open(store, "w", encoding="utf-8") as handle:
        json.dump({"version": 1, "updated_at": _iso(0), "sessions": sessions_map}, handle)
    state._cache["data"] = None
    state._cache["mtime"] = None


# ---------------------------------------------------------------------------
# D1 — reconcile 不得盲目复用已退出/过期的盘上接管
# ---------------------------------------------------------------------------

def test_reconcile_yields_to_tombstone(tmp):
    store = _reset_store(tmp, "reconcile-tomb.json")
    sid = "reconcile_tomb"
    # 盘上已是退出墓碑，但内存 mode 仍是 minimal（模拟跨进程退出后的旧内存态）。
    _write_payload(store, {sid: {"enabled_at": _iso(0), "surface": "desktop", "active": False}})
    registry.set_mode(sid, "minimal")
    stripped = []
    real_strip = inject.strip_session_tools
    real_label = titles.strip_label
    inject.strip_session_tools = lambda k: stripped.append(k) or True
    titles.strip_label = lambda k: True
    try:
        middleware._reconcile(sid)
    finally:
        inject.strip_session_tools = real_strip
        titles.strip_label = real_label
    check("D1 tombstone: in-memory minimal mode is cleared",
          registry.get_mode(sid) is None, "mode=%r" % registry.get_mode(sid))
    check("D1 tombstone: session tools stripped", sid in stripped, str(stripped))


def test_reconcile_yields_to_expired(tmp):
    store = _reset_store(tmp, "reconcile-expired.json")
    sid = "reconcile_exp"
    _write_payload(store, {sid: {"enabled_at": _iso(30), "surface": "desktop", "active": True}})
    registry.set_mode(sid, "minimal")
    stripped = []
    real_strip = inject.strip_session_tools
    real_label = titles.strip_label
    inject.strip_session_tools = lambda k: stripped.append(k) or True
    titles.strip_label = lambda k: True
    try:
        middleware._reconcile(sid)
    finally:
        inject.strip_session_tools = real_strip
        titles.strip_label = real_label
    check("D1 expired: in-memory minimal mode is cleared",
          registry.get_mode(sid) is None, "mode=%r" % registry.get_mode(sid))
    check("D1 expired: session tools stripped", sid in stripped, str(stripped))


def test_reconcile_keeps_valid_takeover(tmp):
    store = _reset_store(tmp, "reconcile-valid.json")
    sid = "reconcile_ok"
    _write_payload(store, {sid: {"enabled_at": _iso(0), "surface": "desktop", "active": True}})
    registry.set_mode(sid, "minimal")
    real_label = titles.ensure_label
    titles.ensure_label = lambda k: True
    try:
        middleware._reconcile(sid)
    finally:
        titles.ensure_label = real_label
    check("D1 valid takeover still armed (no false yield)",
          registry.get_mode(sid) == "minimal", "mode=%r" % registry.get_mode(sid))


# ---------------------------------------------------------------------------
# D2 — can_enable 零信号 fail-safe
# ---------------------------------------------------------------------------

def test_can_enable_refuses_without_any_signal(tmp):
    real_tui = sessions._tui_sessions
    real_cli = sessions._cli_ref
    sessions._tui_sessions = lambda: None
    sessions._cli_ref = lambda: None
    registry._turn_seen.discard("no_signal_session")
    try:
        ok, why = sessions.can_enable("no_signal_session")
    finally:
        sessions._tui_sessions = real_tui
        sessions._cli_ref = real_cli
    check("D2 zero-signal enable is refused (fail-safe)", ok is False, "ok=%s why=%s" % (ok, why))


def test_can_enable_allows_with_desktop_record(tmp):
    real_tui = sessions._tui_sessions
    real_cli = sessions._cli_ref
    key = "desktop_ok_session"
    sessions._tui_sessions = lambda: {key: {"session_key": key, "history": [], "running": False}}
    sessions._cli_ref = lambda: None
    registry._turn_seen.discard(key)
    try:
        ok, why = sessions.can_enable(key)
    finally:
        sessions._tui_sessions = real_tui
        sessions._cli_ref = real_cli
    check("D2 message-less desktop session still allowed", ok is True, "ok=%s why=%s" % (ok, why))


# ---------------------------------------------------------------------------
# D3 — env-only 启用拒绝（继承的启动器键不可信）
# ---------------------------------------------------------------------------

def test_enable_refuses_env_only_resolution(tmp):
    store = _reset_store(tmp, "env-only.json")
    key = "env_only_%d" % os.getpid()
    real_resolve = commands.sessions.resolve_session
    real_can = commands.sessions.can_enable
    commands.sessions.resolve_session = lambda: (key, "env", "environment fallback")
    commands.sessions.can_enable = lambda k: (True, "message-less session")
    try:
        text = commands.handle("minimal")  # 宿主未喂 session_id
    finally:
        commands.sessions.resolve_session = real_resolve
        commands.sessions.can_enable = real_can
    check("D3 env-only enable refused (no ✅)", "✅" not in text, text[:80])
    check("D3 env-only did not arm mode", registry.get_mode(key) is None,
          "mode=%r" % registry.get_mode(key))


def test_enable_accepts_host_fed_session_id(tmp):
    store = _reset_store(tmp, "host-fed.json")
    key = "host_fed_%d" % os.getpid()
    real_resolve = commands.sessions.resolve_session
    real_can = commands.sessions.can_enable
    commands.sessions.resolve_session = lambda: (key, "env", "environment fallback")
    commands.sessions.can_enable = lambda k: (True, "message-less session")
    try:
        text = commands.handle("minimal", session_id=key)  # 宿主喂了权威 session_id
    finally:
        commands.sessions.resolve_session = real_resolve
        commands.sessions.can_enable = real_can
    check("D3 host-fed session_id still accepted", "✅" in text, text[:80])


def main():
    with tempfile.TemporaryDirectory(prefix="dshsim-failsafe-") as tmp:
        test_reconcile_yields_to_tombstone(tmp)
        test_reconcile_yields_to_expired(tmp)
        test_reconcile_keeps_valid_takeover(tmp)
        test_can_enable_refuses_without_any_signal(tmp)
        test_can_enable_allows_with_desktop_record(tmp)
        test_enable_refuses_env_only_resolution(tmp)
        test_enable_accepts_host_fed_session_id(tmp)
    failed = [name for name, ok, _ in RESULTS if not ok]
    print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
    if failed:
        print("FAILED: %s" % ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())