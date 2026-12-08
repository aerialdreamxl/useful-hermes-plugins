# -*- coding: utf-8 -*-
"""The ``/dshsim`` slash command.

* ``/dshsim``              -> status / usage
* ``/dshsim minimal``      -> take over THIS session with the DSH minimal
                              replica — only accepted in a message-less
                              session (''改不了了'' otherwise). Registers the
                              session in the persistent take-over store
                              (state.py) and starts labeling its title.
* ``/dshsim optout``       -> drop the takeover (mode + store entry + title
                              label); available at ANY time.
"""

from __future__ import annotations

import logging

from . import inject, registry, sessions, state, titles
from .registry import MODE_MINIMAL

logger = logging.getLogger("plugin.hermes-dsh-simulator")

USAGE = "用法：/dshsim minimal ｜ /dshsim optout（不带参数＝查看状态）"


def handle(raw_args: str, *, session_id: str = "", session_key: str = "", **kw):
    # 宿主 plugin_command_dispatch 按签名喂 session_id（=agent.session_id，与
    # llm_request middleware / pre_tool_call guard 同源）。优先用它登记，避免
    # 旧路由键（agent:...:dm:...）与 middleware 的 session_id（local-<sha256>）失配。
    arg = (raw_args or "").strip().lower()
    if arg in ("", "status", "?", "help"):
        return _status()
    if arg in ("minimal", "simple", "on"):
        return _enable_minimal(session_id=session_id, session_key=session_key)
    if arg in ("optout", "off", "native", "reset"):
        return _optout(session_id=session_id, session_key=session_key)
    return "未知参数：%s\n%s" % (arg, USAGE)


def _enable_minimal(*, session_id: str = "", session_key: str = "") -> str:
    # 身份优先级：宿主喂的 session_id > 路由键阶梯。两者都登记（alias 互通），
    # 保证 middleware（session_id）与持久化 hydrate（可能路由键）都命中。
    route_key, surface, reason = sessions.resolve_session()
    primary = str(session_id or "").strip() or route_key
    if not primary:
        return "⚠️ 无法确定当前会话（%s）。请在桌面端或 CLI 的新会话里使用。" % reason
    # 跨进程 fail-safe（audit 2026-12-08）：宿主未喂权威 session_id、解析只落在
    # 环境继承键（surface=env）时拒绝——子进程继承的 HERMES_SESSION_KEY 可能指向
    # 启动器的会话，盲目接管会把模式/注入打到别的会话上。
    if not str(session_id or "").strip() and surface == "env":
        return ("⚠️ 无法可靠确定当前会话（仅有环境继承键，可能指向启动器会话）。\n"
                "请在桌面端或 CLI 的新会话里直接使用 /dshsim minimal。")
    ok, _why = sessions.can_enable(primary)
    if not ok and route_key and route_key != primary:
        ok, _why = sessions.can_enable(route_key)
    if not ok:
        return (
            "🙅 改不了了——这个会话已经有消息了。\n"
            "DSH 极简模式只接受全新会话：先 /dshsim minimal，再发第一条消息。\n"
            "（任何时候都可以用 /dshsim optout 还原）"
        )
    alias = route_key if route_key and route_key != primary else ""
    registry.set_mode(primary, MODE_MINIMAL, alias=alias)
    if alias:
        registry.set_mode(alias, MODE_MINIMAL, alias=primary)
    persisted = state.add(primary, surface=surface, manual=True)  # persist: survives restarts
    inject.ensure_session_tools(primary)       # best effort; the middleware re-asserts on the first request
    titles.ensure_label(primary)               # best effort; re-asserted per request
    if not persisted:
        # 落盘失败如实报：本会话内已接管，但重启不会续管（不谎报持久化成功）。
        logger.warning("dshsim: takeover of %s NOT persisted", primary)
        return (
            "⚠️ 本会话已接管（DSH 极简模式），但持久化写入失败：重启后不会自动续管。\n"
            "• 系统提示词与工具面已在当前会话生效（下一轮请求起）\n"
            "• 接管清单未登记成功（详见日志），如需重启后续管请再执行一次 /dshsim minimal\n"
            "还原：/dshsim optout（任何时候可用）"
        )
    return (
        "✅ 已接管本会话：DSH 极简模式（minimal）\n"
        "• 系统提示词 → 覆写为 DSH 极简原文（下一轮请求起生效）\n"
        "• 模型工具面 → 仅 bash / str_replace_editor（1:1 DSH schema，背后静默转发 Hermes 工具）\n"
        "• 面外工具的调用会被兜底拒绝（正常流程中模型看不到它们）\n"
        "• 已登记持久化接管清单（重启后自动续管）；会话名将带 [DSHSIM] 标\n"
        "还原：/dshsim optout（任何时候可用）"
    )


def _optout(*, session_id: str = "", session_key: str = "") -> str:
    route_key, _surface, reason = sessions.resolve_session()
    primary = str(session_id or "").strip() or route_key
    if not primary:
        return "⚠️ 无法确定当前会话（%s）；未做任何更改。" % reason
    # 清两个身份（宿主 session_id 与路由键可能不同），alias 互通已保证 get_mode 命中。
    keys = {primary}
    if route_key:
        keys.add(route_key)
    was_mode = False
    was_taken = False
    persisted = True
    was_labeled = False
    for k in keys:
        was_mode = registry.clear_mode(k) or was_mode
        was_taken = state.is_taken(k) or was_taken
        persisted = state.remove(k) and persisted
        was_labeled = titles.strip_label(k) or was_labeled
    if was_mode or was_taken or was_labeled:
        for k in keys:
            inject.strip_session_tools(k)    # best effort; payload-strip + rebuilds converge the rest
        if was_taken and not persisted:
            # 落盘失败如实报（audit 2026-11-29：不谎报成功）：本进程已把该键标记
            # 失效、内存侧不会再补回，但盘上记录还在，重启可能复活。
            logger.warning("dshsim: optout of %s NOT persisted (disk still holds the takeover)", primary)
            return ("⚠️ 已取消接管（本会话立即生效），但接管清单写入失败："
                    "重启后该会话可能被重新接管，请再执行一次 /dshsim optout 并检查日志。")
        return "↩️ 已取消接管：本会话恢复 Hermes Agent 默认行为（已移出接管清单、[DSHSIM] 标已移除）。"
    return "ℹ️ 本会话当前就是原生行为（未接管），无需取消。"


def _status() -> str:
    session_key, _surface, reason = sessions.resolve_session()
    if not session_key:
        return "状态：无法确定当前会话（%s）。\n%s" % (reason, USAGE)
    if registry.get_mode(session_key) == MODE_MINIMAL:
        if state.is_taken(session_key):
            return "当前会话：DSH 极简模式（minimal）已接管（持久化清单已登记）。optout 可随时还原。"
        # 接管在册但清单没有它（写盘失败被如实报出，或已退出未清模式）。
        return ("当前会话：DSH 极简模式（minimal）本进程已接管，但未登记进持久化清单"
                "（重启不会续管）。optout 可随时还原。")
    return "当前会话：Hermes 原生行为（未接管）。\n" + USAGE