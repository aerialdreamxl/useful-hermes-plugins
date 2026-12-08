"""paperhermes — 外发载荷瘦身插件（PROMPT.md v0.5 接线层）。

register(ctx) 全部 fail-open：任何异常只 WARN，不影响会话。行为由
plugins.entries.paperhermes.settings 开关门控（D8 v0.5 逐键补齐）：每次启动只补
settings 里不存在的键，显式 false/0/空字符串/空列表永不覆盖。

分层：engine.py = 纯字符串/字典/快照逻辑（离线可测）；本文件 = Hermes 接缝、
配置读取、快照持久化（$HERMES_HOME/paperhermes/session_freezes.json）。

v0.5.1 冻结契约（13.2）：首请求生成 pending 快照并先落盘，宿主首次 post_api_request
提交为 frozen；此后 apply 只读快照。冻结键只有 session_id——换协议、热重载、
进程重启都不重冻；**模型切换视作新会话**（前缀缓存本已失效，替换该键的快照并
按当前配置重定型）。会话中途例外：用户命令 /paperhermes meltdown（急停，
回到原始形态，本会话不可撤销，跨模型切换仍粘滞）与 rearm（连续两次）。
盘外落点：observe.log / session_hints.json / session_freezes.json / spill/。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from typing import Any, Optional

from . import engine, result_spill
from .freeze_store import FreezeStore

logger = logging.getLogger("paperhermes")

PLUGIN_ID = "paperhermes"
VERSION = "0.5.8"
DEFAULTS: dict[str, Any] = {
    "observe": True,                    # 只读观测项默认 true（D11/裁定#6）
    "observe_composition": False,       # M0.5 请求构成账（只读但量大，默认关）
    "fold_tool_desc": False,            # M1
    "fold_tool_param_desc": False,      # M3
    "fold_skills_index": False,         # M2
    "fold_skills_dynamic": False,       # M2 增强（依赖 fold_skills_index）
    "fold_skills_trigger_only": False,  # M7（依赖 fold_skills_index）
    "keep_eager": [],
    "keep_param_desc": [],
    "fold_first_sentence_max_chars": 120,
    "min_savings_chars": 2048,
    "audit_defer": False,                       # M4 只读审计
    "minify_json_tool_results": False,          # M5a
    "strip_terminal_progress_noise": False,     # M5b
    "spill_large_tool_results": False,          # M6
    "spill_search_hint": False,                  # 只附在成功外置的回执上
    # M6 阈值按非 terminal 工具结果的字符数计算。
    "spill_min_chars": 20000,
    "spill_head_chars": 4000,
    "spill_tail_chars": 4000,
    "spill_exclude_tools": [],
    "use_compact_store": False,         # M8：用辅助模型生成的忠实摘要替换工具描述
    "harvest_tool_originals": False,    # 显式开启才把会话工具定义写到磁盘
    "inject_skill_search_hint": False,  # v0.5.4：介入时注入技能主动发现指令（不改任何折叠）
}
# 修改类开关：任一为 true 才需要真实定型快照；audit/observe 是只读项不算。
MOD_SWITCHES = ("fold_tool_desc", "fold_tool_param_desc", "fold_skills_index",
                "minify_json_tool_results", "strip_terminal_progress_noise",
                "spill_large_tool_results", "use_compact_store")
AUX_TASK_KEY = "paperhermes_compact"
REARM_WINDOW_SECONDS = 120
FOLDABLE_MODES = frozenset({"anthropic_messages", "chat_completions"})
SIGNAL_TTL_DAYS = 30
# v0.5.5 #1：spill 惰性清理（13.7「24 小时后台清理」）。不带独立开关——
# 这是资源卫生而非修改类行为；文件超龄即删，删不掉只 debug 记一笔。
SPILL_TTL_HOURS = 24
_spill_cleanup_at = 0.0
ERROR_BREAKER_THRESHOLD = 5
# 小型 JSON 状态文件的写锁等待上限；超时放弃写入。
FREEZE_LOCK_TIMEOUT = 2.0
_TRUTHY = {"true", "1", "yes", "on"}
_FALSY = {"false", "0", "no", "off", ""}

_observer: Optional[engine.Observer] = None
_freezes = None                      # 只缓存存储对象，磁盘才是会话状态的来源
_attempts: dict[str, tuple] = {}      # sid -> (api_request_id, snapshot, read_file 可用, 搜索提示可用)
_errored: dict[str, int] = {}
_seen_shapes: dict[str, tuple] = {}
_SAFE_POLICY = 1
_SPILL_DIR = "spill-private"
_session_signals: dict[str, set] = {}
_seen_tool_names: set = set()        # M4：本进程观测到的载荷工具名
_last_payload_tools: list = []       # M4：最近一次载荷 tools 引用（审计重工具用）
_tool_originals: dict = {}           # 田间收割：name -> 原文（description + schema）
_compact_store: Optional[dict] = None  # M8 精简库（懒加载，盘上 tool_compact.json）
_compact_loaded = False
_compact_signature = None
_rearm_pending: dict = {}            # sid -> 首次 rearm 的时间戳（连续两次才执行）


def _home() -> str:
    try:
        from hermes_constants import get_hermes_home
        return str(get_hermes_home())
    except Exception:
        return os.environ.get("HERMES_HOME", "")


def _dir() -> str:
    base = _home()
    d = os.path.join(base, "paperhermes") if base else os.path.join(tempfile.gettempdir(),
                                                                    "paperhermes")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = os.path.join(tempfile.gettempdir(), "paperhermes")
        os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- 设置（D8 v0.5 逐键补齐）
def _settings_keys_present(plugin_key=None):
    """读 settings 现有键集合；探测失败→None（保守不写）。"""
    try:
        from hermes_cli.config import load_config_readonly
        conf = load_config_readonly() or {}
        entries = (conf.get("plugins") or {}).get("entries") or {}
        if plugin_key:
            val = entries.get(plugin_key)
        else:
            matches = [v for k, v in entries.items() if k == PLUGIN_ID or str(k).endswith("/" + PLUGIN_ID)]
            val = matches[0] if len(matches) == 1 else None
        st = val.get("settings") if isinstance(val, dict) else None
        return set(st) if isinstance(st, dict) else set()
    except Exception as exc:
        logger.debug("paperhermes: settings probe failed (%s)", exc)
        return None


def _backfill_defaults(ctx) -> None:
    """逐键补齐：只写不存在的键；显式 false/0/空字符串/空列表永不覆盖。"""
    try:
        key = getattr(ctx, "plugin_id", None)
        present = _settings_keys_present(key) if isinstance(key, str) and key else _settings_keys_present()
        if present is None:
            return
        missing = [k for k in DEFAULTS if k not in present]
        for k in missing:
            ctx.set_config(k, DEFAULTS[k])
        if missing:
            _ctx_log(ctx, "INFO", "paperhermes: backfilled %d default setting key(s): %s"
                    % (len(missing), ", ".join(missing)))
    except Exception as exc:
        logger.warning("paperhermes: backfill failed (%s) — running on code defaults", exc)


def _get(ctx, key: str):
    try:
        val = ctx.get_config(key, DEFAULTS[key])
    except Exception:
        return DEFAULTS[key]
    ref = DEFAULTS[key]
    if isinstance(ref, bool):
        if isinstance(val, bool):
            return val
        s = str(val).strip().lower()
        if s in _TRUTHY:
            return True
        if s in _FALSY:
            return False
        return ref
    if isinstance(ref, int):
        try:
            minimum = 0 if key in ("spill_head_chars", "spill_tail_chars") else 16
            return max(minimum, int(val))
        except (TypeError, ValueError):
            return ref
    if isinstance(ref, list):
        return tuple(str(x) for x in val) if isinstance(val, (list, tuple)) else ()
    return val


def _ctx_log(ctx, level: str, msg: str) -> None:
    """写一行宿主日志。v0.23.0 的 PluginContext 没有 .log 方法，直接调用会让
    register() 抛 AttributeError 被记成 "registration degraded"；缺失时退回 logger。"""
    fn = getattr(ctx, "log", None)
    if callable(fn):
        try:
            fn(level, msg)
            return
        except Exception:
            pass
    lv = {"WARN": logging.WARNING, "ERROR": logging.ERROR}.get(str(level).upper(), logging.INFO)
    try:
        logger.log(lv, msg)
    except Exception:
        pass


def _read_settings(ctx) -> dict:
    return {k: _get(ctx, k) for k in DEFAULTS}


# ---------------------------------------------------------------- 冻结快照持久化（13.2）
def _freeze_store():
    global _freezes
    base = _home()
    if not base or not os.path.isabs(base):
        raise OSError("cannot resolve profile store")
    root = os.path.normpath(os.path.join(base, "paperhermes"))
    if _freezes is None or _freezes[0] != root:
        # 不能改用临时目录：那样会绕过原 profile 的永久急停状态。
        _freezes = (root, FreezeStore(root))
    return _freezes[1]


def _atomic_json(path: str, data: dict) -> bool:
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=_dir(), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        tmp = None
        return True
    except Exception as exc:
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass
        logger.warning("paperhermes: atomic json write failed for %s (%s)", path, exc)
        return False


def _originals_path() -> str:
    return os.path.join(_dir(), "tool_originals.json")


def _compact_path() -> str:
    return os.path.join(_dir(), "tool_compact.json")


def _harvest_originals(request: dict, api_mode: str) -> None:
    """每次请求都在折叠之前收割工具原文（宿主组装的原始载荷），供 CLI 生成精简库。
    只在内容变化时落盘，避免每请求一次写。"""
    global _tool_originals
    try:
        fresh = engine.extract_tool_originals(request, api_mode)
    except Exception:
        return
    if not any(_tool_originals.get(name) != val for name, val in fresh.items()):
        return
    lock = _freezes_lock(name="tool_originals.lock")
    if lock is None:
        return
    try:
        try:
            with open(_originals_path(), encoding="utf-8") as f:
                disk = json.load(f)
        except FileNotFoundError:
            disk = {}
        except (OSError, ValueError):
            logger.warning("paperhermes: tool originals unreadable; not replacing existing data")
            return
        tools = _originals_map(disk)
        tools.update(fresh)
        if _atomic_json(_originals_path(), {"version": 1, "tools": tools}):
            _tool_originals.update(fresh)
    finally:
        _freezes_unlock(lock)


def _originals_map(data: Any) -> dict:
    """把盘上 originals 解成 {tool_name: {description, schema}}。

    旧版合并逻辑写坏过：`disk.update(fresh)` 之后又整体塞进 "tools"，产生
    {"tools": {"tools": {...}, ...}} 的嵌套。这里把嵌套层展开，坏文件下次收割即自愈。"""
    if not isinstance(data, dict):
        return {}
    tools = data.get("tools")
    if not isinstance(tools, dict):
        return {}
    out = {k: v for k, v in tools.items() if isinstance(v, dict)}
    inner = out.pop("tools", None)
    if isinstance(inner, dict):
        for k, v in inner.items():
            if isinstance(v, dict):
                out.setdefault(k, v)
    return out


def _load_originals() -> dict:
    global _tool_originals
    try:
        with open(_originals_path(), encoding="utf-8") as f:
            data = json.load(f)
        tools = _originals_map(data)
        if tools:
            _tool_originals = tools
    except Exception:
        pass
    return _tool_originals


def _load_compact_store(reload: bool = False) -> Optional[dict]:
    global _compact_store, _compact_loaded, _compact_signature
    path = _compact_path()
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = (path,)
    if _compact_loaded and not reload and sig == _compact_signature:
        return _compact_store
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        _compact_store = (data if isinstance(data, dict)
                          and data.get("version") == engine.COMPACT_VERSION
                          and isinstance(data.get("tools"), dict) else None)
    except (OSError, ValueError):
        _compact_store = None
    _compact_loaded, _compact_signature = True, sig
    return _compact_store


def _registry_originals() -> dict:
    """CLI 侧的兜底来源：公开 tools.registry 接口（覆盖注册在册的工具；
    payload 收割不到的内置/桥接工具可在此补齐）。"""
    out = {}
    try:
        from tools.registry import registry
        names = registry.get_all_tool_names()
        defs = registry.get_definitions(set(names), quiet=True)
        for td in defs:
            fn = td.get("function") if isinstance(td.get("function"), dict) else td
            name = str(fn.get("name") or "")
            if not name:
                continue
            out[name] = {"description": str(fn.get("description") or ""),
                         "schema": fn.get("parameters") or td.get("input_schema") or {}}
    except Exception as exc:
        logger.debug("paperhermes: registry scan skipped (%s)", exc)
    return out


def _freezes_lock(timeout: float = FREEZE_LOCK_TIMEOUT, name="session_freezes.lock"):
    """小型 JSON 文件跨进程写锁；拿不到锁的调用者放弃写入。"""
    fh = None
    try:
        fh = open(os.path.join(_dir(), name), "a+b")
        if fh.seek(0, os.SEEK_END) == 0:
            fh.write(b"\0")
            fh.flush()
    except OSError as exc:
        if fh is not None:
            fh.close()
        logger.warning("paperhermes: cannot open state lock %s (%s)", name, exc)
        return None
    backend = None
    try:
        import msvcrt
        backend = msvcrt
    except ImportError:
        try:
            import fcntl
            backend = fcntl
        except ImportError:
            pass
    if backend is None:
        try:
            fh.close()
        except Exception:
            pass
        logger.warning("paperhermes: 平台没有可用文件锁，跳过 %s 写入", name)
        return None
    deadline = time.monotonic() + timeout
    while True:
        try:
            fh.seek(0)
            if hasattr(backend, "locking"):
                backend.locking(fh.fileno(), backend.LK_NBLCK, 1)
            else:
                backend.flock(fh.fileno(), backend.LOCK_EX | backend.LOCK_NB)
            return fh
        except OSError:
            if time.monotonic() >= deadline:
                logger.warning("paperhermes: state lock %s busy >%.1fs; write skipped", name, timeout)
                try:
                    fh.close()
                except Exception:
                    pass
                return None
            time.sleep(0.05)
        except Exception:
            try:
                fh.close()
            except Exception:
                pass
            return None


def _freezes_unlock(fh) -> None:
    if fh is None:
        return
    try:
        try:
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except ImportError:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def _hints_path() -> str:
    return os.path.join(_dir(), "session_hints.json")


def _load_hints() -> dict:
    try:
        with open(_hints_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_hints(hints: dict) -> None:
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=_dir(), suffix=".hints")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(hints, f, ensure_ascii=False)
        os.replace(tmp, _hints_path())
        tmp = None
    except Exception as exc:
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass
        logger.debug("paperhermes: hints save failed: %s", exc)


def _update_hints(names, now):
    if not names and not os.path.isfile(_hints_path()):
        return
    lock = _freezes_lock(name="session_hints.lock")
    if lock is None:
        return
    try:
        hints = _load_hints()
        cutoff = now - SIGNAL_TTL_DAYS * 86400
        fresh = {n: ts for n, ts in hints.items() if isinstance(ts, (int, float)) and ts >= cutoff}
        for n in names:
            fresh[n] = max(now, fresh.get(n, now))
        if fresh != hints:
            _save_hints(fresh)
    finally:
        _freezes_unlock(lock)


def _hint_names() -> set:
    cutoff = time.time() - SIGNAL_TTL_DAYS * 86400
    return {n for n, ts in _load_hints().items()
            if isinstance(ts, (int, float)) and ts >= cutoff}


# ---------------------------------------------------------------- 技能 keep-full 集（5.2 静态规则）
# 镜像 agent/coding_context._NON_CODING_SKILL_CATEGORIES（v0.23.0 抄录）。
# 不 import 的原因：该模块不在 plugin_validate_private_imports._PUBLIC 允许面。
MIRROR_NON_CODING_ROOTS = frozenset({
    "apple", "communication", "cooking", "creative", "email", "finance", "gaming", "gifs",
    "health", "media", "music", "note-taking", "productivity", "shopping", "smart-home",
    "social-media", "travel", "yuanbao",
})


def _keep_full_skill_names(text: str, dynamic_on: bool) -> frozenset:
    """编码类目全保留；dynamic_on=true 才读 hints。名字永不删，只有描述可折。
    v0.5 修复：不再并入其他会话的 signal 集（跨会话串扰缺陷）。"""
    keep: set = set(_hint_names()) if dynamic_on else set()
    start = text.find("## Skills")
    if start < 0:
        return frozenset(keep)
    cur_demote = False
    for line in text[start:].split("\n"):
        stripped = line.strip()
        if line.startswith("  ") and (stripped.endswith(":") or "[names only]:" in stripped) \
                and not stripped.startswith("- "):
            root = stripped.split("[")[0].strip().rstrip(":").strip()
            cur_demote = root in MIRROR_NON_CODING_ROOTS
        elif stripped.startswith("- "):
            name = stripped[2:].split(":")[0].strip()
            if not name:
                continue
            if line.startswith("    "):
                if not cur_demote:
                    keep.add(name)          # 多条目行：跟随所属类目
            else:
                keep.add(name)              # 2-空格行=单技能类目，类目名不可见 → 保守全量
    return frozenset(keep)


# ---------------------------------------------------------------- 请求处理（13.2 冻结流转）
def _compact_for_plan(ctx, st: dict):
    """M8：决定本次定型用不用精简库。
    返回 None=用旧 M1 首句折果；dict=精简库（空 dict 表示库缺失/损坏 → 精简路径不启用，
    有 fold_tool_desc 的工具仍退回 M1 首句折叠（13.12「不许一刀不砍」），
    不会静默回到会砍规则的正则版）。"""
    if not bool(st.get("use_compact_store")):
        return None
    store = _load_compact_store()
    if store is None:
        logger.warning("paperhermes: use_compact_store=true but %s is missing/broken — "
                       "only eligible rule-preserving fallback can fold; run "
                       "'hermes paperhermes compact-tools'", _compact_path())
        return {}
    return store


def _record_error(session_id: str, exc: Exception) -> None:
    if not session_id:
        return
    count = _errored.get(session_id, 0) + 1
    _errored[session_id] = count
    if count == ERROR_BREAKER_THRESHOLD:
        logger.warning("paperhermes: session %s 连续 %d 次异常，建议后续会话关闭修改类开关：%s",
                       session_id, count, type(exc).__name__)


def _readback_candidates(request):
    """用宿主当前 bridge 的准入判据，失败就不折；不把共享文件路径放进提示词。"""
    tools = [td for td in (request.get("tools") or []) if isinstance(td, dict)]
    if not any(engine._fn_of(td).get("name") == "tool_describe" for td in tools):
        return frozenset()
    try:
        from tools.tool_search import scoped_deferrable_names
        # 宿主 catalog 按 function.name 取名，Anthropic 线上是扁平 name。
        normalized = [{"function": engine._fn_of(td)} for td in tools]
        return scoped_deferrable_names(normalized)
    except Exception:
        return frozenset()


def _tool_source_hashes(request, mode, names):
    hashes = {}
    duplicates = set()
    for td in request.get("tools") or []:
        fn = engine._fn_of(td)
        name = fn.get("name")
        if not isinstance(name, str) or name not in names:
            continue
        if name in hashes:
            duplicates.add(name)
            continue
        original = [fn.get("description"), engine._schema_of(td, mode)]
        hashes[name] = engine.field_sha256(engine.canonical_schema(original))
    return {name: digest for name, digest in hashes.items() if name not in duplicates}


def _same_generation(store, sid, snap):
    status, current = store.lookup(sid)
    return status == "ok" and current.get("generation") == snap.get("generation")


def _route_key(meta):
    provider = str(meta.get("provider") or "")
    base = str(meta.get("base_url") or "")
    return engine.field_sha256(json.dumps([provider, base])) if provider or base else ""


def _handle_request(request: dict, ctx, api_mode: str, session_id: str, model: str, request_meta=None):
    """先读/保存本会话持久状态，再应用本轮有实际读取路径的安全折叠。"""
    if not session_id:
        return None, {}, "bypass-no-session"
    # 宿主重试可能复用 request ID；旁路不能继承上一次的结果准入。
    _attempts.pop(session_id, None)
    if api_mode not in FOLDABLE_MODES:
        return None, {}, "bypass-mode"
    meta = request_meta or {}
    arid = str(meta.get("api_request_id") or "")
    route = _route_key(meta)
    store = _freeze_store()
    status, snap = store.lookup(session_id)
    created = status == "missing"
    if created:
        st = _read_settings(ctx)
        if not any(st[k] for k in MOD_SWITCHES):
            candidate = engine.inert_snapshot(session_id, api_mode, st, model)
        else:
            cstore = _compact_for_plan(ctx, st)
            keep_full = _keep_full_skill_names(
                engine._system_text_of(request, api_mode),
                bool(st.get("fold_skills_dynamic"))) if st.get("fold_skills_index") else frozenset()
            verified_sources = _tool_source_hashes(request, api_mode, _readback_candidates(request))
            plan = engine.plan_session(request, api_mode, {**st, "_readback_names": list(verified_sources)},
                                       model, keep_full, cstore)
            candidate = engine.snapshot_from_plan(session_id, api_mode, st, plan, model)
            folded = set(candidate["folded_tools"]) | set(candidate["folded_params"])
            candidate["tool_sources"] = {name: verified_sources[name] for name in folded}
            if plan.get("compact_stale"):
                logger.warning("paperhermes: compact store stale/missing for %d eligible tools",
                               len(plan["compact_stale"]))
        from uuid import uuid4
        candidate.update(safe_policy=_SAFE_POLICY, route=route, generation=uuid4().hex)
        status, snap = store.save_if_missing(session_id, candidate)
    if status != "ok":
        return None, {}, {"melted": "melted", "bad": "snapshot-corrupt"}.get(
            status, "persist-failed-failopen" if created else "freezes-bypass")
    if not engine.sanitize_snapshot(snap):
        return None, {}, "snapshot-corrupt"
    if snap.get("safe_policy") != _SAFE_POLICY:
        return None, {}, "legacy-snapshot-bypass"
    if snap.get("api_mode") != api_mode:
        return None, {"protocol_mismatch": True}, "protocol-mismatch"
    if snap.get("model") != model or snap.get("route") != route:
        # 仅靠有效线路无法判断是主动切换还是备用重试；不覆盖原快照。
        return None, {}, "model-route-mismatch"
    if _get(ctx, "harvest_tool_originals"):
        _harvest_originals(request, api_mode)
    active = any(snap["settings"].get(k) for k in MOD_SWITCHES)
    direct_tools = {name for td in (request.get("tools") or [])
                    if isinstance((name := engine._fn_of(td).get("name")), str)}
    read_file = "read_file" in direct_tools
    spill_search = (read_file and snap["settings"].get("spill_large_tool_results") is True
                    and snap["settings"].get("spill_search_hint") is True and "search_files" in direct_tools)
    sources = snap.get("tool_sources") or {}
    readback = frozenset()
    if sources and snap.get("decision", {}).get("act"):
        current = _tool_source_hashes(request, api_mode, sources.keys() & _readback_candidates(request))
        readback = frozenset(name for name, digest in current.items() if sources.get(name) == digest)
    new_req, counts, _saved = engine.apply_snapshot(request, {**snap, "_readback_names": readback}, api_mode)
    if new_req is not None and _same_generation(store, session_id, snap):
        action = "fold"
    elif new_req is not None:
        return None, {}, "freeze-changed-bypass"
    else:
        action = "pass" if snap.get("decision", {}).get("act") else ("gate-closed" if active else "switches-off")
    # CAS 使用本次真实请求的快照，不会提交并发 rearm 后的另一个定型。
    if arid:
        _attempts[session_id] = (arid, snap, read_file, spill_search)
    if created and not active:
        _ctx_log(ctx, "WARN", "[PAPERHERMES] session=%s frozen OFF；修改设置后需新会话或确认 rearm。" % session_id)
    shape = (model, route, api_mode)
    if new_req is not None and _seen_shapes.get(session_id) != shape:
        _seen_shapes[session_id] = shape
        _ctx_log(ctx, "INFO", "[PAPERHERMES] session=%s committed=%s tools↓%d params↓%d skills↓%d"
                 % (session_id, snap.get("committed"), counts.get("tools", 0),
                    counts.get("params", 0), counts.get("skills", 0)))
    return new_req, counts, action


# ---------------------------------------------------------------- M5/M6 结果安全检查
_SPILL_NEVER = frozenset({"terminal", "read_file", "tool_describe", "tool_search", "tool_call",
                          "skill_view", "process_manage", "write_file", "patch", "execute_code",
                          "browser_vault", "browser_exec", "manage_connections"})


def _result_has_shape(result):
    # 看不懂也不把疑似机器信封变成纯文本，例如截断 JSON 可能还包含错误状态或回执。
    text = result.lstrip()
    if not text or text.startswith(("{", "[", '"', "<persisted-output>")):
        return True
    if text[0] in "-0123456789" or text in {"true", "false", "null"}:
        try:
            json.loads(text)
            return True
        except ValueError:
            pass
    return False


def _progress_only(result, name, args):
    """仅识别 process_manage 观测动作里 output 的明确回车重绘，不删普通行。"""
    if name != "process_manage" or not isinstance(args, dict) or args.get("action") not in {"poll", "wait", "log"}:
        return result
    try:
        data = json.loads(result)
    except ValueError:
        return result
    if not isinstance(data, dict) or not isinstance(data.get("output"), str):
        return result
    # process_manage 用这一固定编码生成信封；形态不同就不重新序列化。
    if json.dumps(data, ensure_ascii=False) != result:
        return result
    old = data["output"]
    if "\r" not in old:
        return result
    out = []
    for line in old.split("\n"):
        # CRLF 是换行，内容中的 CR 只有前面的每一帧均为明确进度时才消掉。
        suffix = "\r" if line.endswith("\r") else ""
        body = line[:-1] if suffix else line
        frames = body.split("\r")
        previous = [f.strip() for f in frames[:-1] if f.strip()]
        if previous and frames[-1].strip() and all(engine._is_bare_progress_frame(f) for f in previous):
            body = frames[-1]
        out.append(body + suffix)
    new = "\n".join(out)
    if new == old:
        return result
    data["output"] = new
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _other_transform_callbacks(ours):
    try:
        from hermes_cli.plugins import iter_hook_callbacks
        callbacks = iter_hook_callbacks("transform_tool_result")
        return tuple(getattr(cb, "__module__", type(cb).__module__) for cb in callbacks if cb is not ours)
    except Exception:
        return ("无法核验宿主转换钩子",)


def _local_spill_allowed(task_id, text):
    """只用能读宿主路径的本地执行域；无法证明时交给宿主原生结果存储。"""
    try:
        from hermes_scope import current_scope
        from agent.file_safety import get_read_block_error
        from tools.terminal_tool import _get_env_config, resolve_task_overrides
        from tools.terminal_tool_lifecycle import get_active_env
        from tools.tool_output_limits import get_max_line_length
        scope = current_scope()
        if scope is not None and not scope.is_local:
            return False
        active = get_active_env(task_id or "default")
        if active is not None and getattr(active, "uses_host_filesystem", False) is not True:
            return False
        if _get_env_config()["env_type"] != "local" or resolve_task_overrides(task_id).get("env_type", "local") != "local":
            return False
        root = os.path.join(_freeze_store().root, _SPILL_DIR)
        cap = get_max_line_length()
        # read_file 的超长单行会截断，不能把这类原文指向不可分页取回的路径。
        return (not get_read_block_error(os.path.join(root, "probe.txt"))
                and "\0" not in text and all(len(line) <= cap for line in text.split("\n")))
    except Exception:
        return False


# ---------------------------------------------------------------- M6 外置（spill）
def _spill_receipt(prefix, suffix, omitted, path, hint):
    receipt = engine.spill_render(prefix, suffix, omitted, path)
    if not hint:
        return (receipt)
    # 尾部逐字保留；提示是额外一行，不从原预览扣字符。
    return (receipt[:len(receipt) - len(suffix)] + hint + "\n" + suffix)


def _spill(snap: dict, sid: str, tool_name: str, text: str, *, search_hint=False) -> str:
    st = snap.get("settings") or {}
    if tool_name in _SPILL_NEVER or tool_name in (st.get("spill_exclude_tools") or ()) or _result_has_shape(text):
        return text
    head = max(0, int(st.get("spill_head_chars", DEFAULTS["spill_head_chars"])))
    tail = max(0, int(st.get("spill_tail_chars", DEFAULTS["spill_tail_chars"])))
    omitted = len(text) - head - tail
    if omitted <= 0:
        return text
    root = os.path.join(_freeze_store().root, _SPILL_DIR)
    prefix, suffix = text[:head], text[-tail:] if tail else ""
    # 告知与固定长度的文件名也占字符；没有净收益就不写磁盘。
    sample = os.path.join(root, result_spill.sample_filename())
    if len(engine.spill_render(prefix, suffix, omitted, sample)) >= len(text):
        return text
    hint = ""
    if search_hint:
        hint = ("用 search_files 搜上面这个单文件（path），按命中行号用 read_file；无命中、结果不全或要全文时分页。"
                if snap.get("lang") == "zh" else
                "Use search_files on the single file above (path), then read_file by line; page for no hits, incomplete hits, or full text.")
        probe = _spill_receipt(prefix, suffix, omitted, sample, hint)
        if len(probe) >= len(text) or len(probe.encode("utf-8")) >= len(text.encode("utf-8")):
            hint = ""
    path = result_spill.write_spill(root, text)
    return (_spill_receipt(prefix, suffix, omitted, path, hint) if path else text)


# ---------------------------------------------------------------- M4 defer 只读审计
def _read_defer_config() -> list:
    try:
        from hermes_cli.config import load_config_readonly
        conf = load_config_readonly() or {}
        dl = ((conf.get("tools") or {}).get("tool_search") or {}).get("defer")
        return [str(x) for x in dl] if isinstance(dl, (list, tuple)) else []
    except Exception:
        return []


# ---------------------------------------------------------------- 命令：面板 / stats / meltdown
def _norm(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


def _meltdown(ctx, sid: str) -> str:
    if not sid:
        return "paperhermes: meltdown 需要在会话内使用（拿不到 session_id）。"
    store = _freeze_store()
    if store.lookup(sid)[0] == "melted":
        return "paperhermes: 本会话已处于 meltdown 熔断态（急停不可撤销）。"
    if not store.melt(sid):
        return "paperhermes: 急停未能持久化；未确认生效。请先停止该会话并检查存储日志。"
    _attempts.pop(sid, None)
    _seen_shapes.pop(sid, None)
    _rearm_pending.pop(sid, None)
    _ctx_log(ctx, "INFO", "[PAPERHERMES] meltdown engaged (session=%s)" % sid)
    return "paperhermes: 本会话已急停。后续请求和工具结果原样通过；其他会话按配置运行。"


def _stats() -> str:
    path = os.path.join(_dir(), "observe.log")
    paths = [x for x in (path + ".1", path) if os.path.exists(x)]
    if not paths:
        return "paperhermes: observe.log 还不存在（observe=%s 时才记账）。" % (
            _observer is not None)
    n = folds = saved_total = usage_lines = 0
    saved_list = []
    try:
        for current in paths:
            with open(current, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("kind") == "usage":
                        usage_lines += 1
                        continue
                    n += 1
                    if rec.get("action") == "fold":
                        folds += 1
                    sc = rec.get("saved_chars")
                    if isinstance(sc, int):
                        saved_total += sc
                        saved_list.append(sc)
    except Exception as exc:
        return "paperhermes: stats read failed: %s" % exc
    from statistics import median
    med = median(saved_list) if saved_list else 0
    return ("paperhermes 账本（observe.log 及保留的一份 .1）\n"
            "  请求行=%d（fold=%d） usage 回执行=%d\n"
            "  累计回收=%d chars 中位单次=%s chars（仅统计有 pre/post 的记录）"
            % (n, folds, usage_lines, saved_total, med))


def _panel(ctx, sid: str) -> str:
    st = _read_settings(ctx)
    store = _freeze_store()
    lines = ["paperhermes v%s —— 状态面板（stats 看账本；compact-tools 刷新摘要库；"
             "meltdown 急停；rearm 连续两次恢复）" % VERSION]
    lines.append("  observe=%s composition=%s audit_defer=%s use_compact_store=%s"
                 % (st["observe"], st["observe_composition"], st["audit_defer"],
                    st["use_compact_store"]))
    lines.append("  fold_tool_desc=%s fold_tool_param_desc=%s fold_skills_index=%s "
                 "dynamic=%s trigger_only=%s"
                 % (st["fold_tool_desc"], st["fold_tool_param_desc"], st["fold_skills_index"],
                    st["fold_skills_dynamic"], st["fold_skills_trigger_only"]))
    lines.append("  minify_json=%s strip_noise=%s spill=%s(>%s chars) "
                 "max_chars=%s min_savings=%s"
                 % (st["minify_json_tool_results"], st["strip_terminal_progress_noise"],
                    st["spill_large_tool_results"], st["spill_min_chars"],
                    st["fold_first_sentence_max_chars"], st["min_savings_chars"]))
    lines.append("  spill_search_hint=%s（需 M6 与本轮两个读取工具）" % st["spill_search_hint"])
    lines.append("  keep_eager=%s keep_param_desc=%s spill_exclude=%s"
                 % (list(st["keep_eager"]), list(st["keep_param_desc"]),
                    list(st["spill_exclude_tools"])))
    totals = store.summary()
    lines.append("  冻结快照=%d（committed=%d melted=%d 损坏旁路=%d） 信号会话=%d；存储=%s"
                 % (totals["frozen"], totals["committed"], totals["melted"], totals["bad"],
                    len(_session_signals), totals["status"]))
    status, snap = store.lookup(sid) if sid else ("missing", None)
    if status == "melted":
        lines.append("  本会话：已永久急停；rearm 无法恢复。")
    elif status in ("bad", "bypass"):
        lines.append("  本会话：状态存储不可用，载荷旁路；不要删除状态库。")
    elif snap is not None:
        lines.append("  本会话：act=%s committed=%s compact_used=%s model=%s"
                     % (snap["decision"].get("act"), snap.get("committed"),
                        snap.get("compact_used", 0), snap.get("model") or "?"))
        if snap.get("safe_policy") != _SAFE_POLICY or not snap["decision"].get("act"):
            lines.append("  本会话未启用折叠；可开新会话，或确认 /paperhermes rearm 重新定型。")
        frozen_st = snap.get("settings") or {}
        diff = sorted(k for k in DEFAULTS
                      if _norm(st[k]) != _norm(frozen_st.get(k, DEFAULTS[k])))
        if diff:
            lines.append("  pending_next_session（本会话已冻结，以下改动只在新会话生效）: %s"
                         % ", ".join(diff))
    lf = getattr(_observer, "last_folded", None)
    if lf:
        lines.append("  最近请求 pre=%s chars action=%s (tools↓%s params↓%s skills↓%s)"
                     % (lf.get("pre_chars"), lf.get("action"), lf.get("tools_folded"),
                        lf.get("params_folded", 0), lf.get("skills_folded")))
    cstore = _load_compact_store()
    lines.append("  精简库=%s 条目=%s 原文收割=%d" %
                 ("已加载" if cstore else "缺失/未生成",
                  len((cstore or {}).get("tools") or {}), len(_tool_originals)))
    if sid in _rearm_pending:
        lines.append("  ⏳ rearm 待确认：%d 秒内再输入一次 /paperhermes rearm" %
                     REARM_WINDOW_SECONDS)
    if st["audit_defer"]:
        candidates = [td for td in _last_payload_tools if not engine.keep_name(
            str(engine._fn_of(td).get("name") or ""), st["keep_eager"])]
        rep = engine.audit_defer(_read_defer_config(), candidates)
        lines.append("  defer 审计：疑似失效/延迟项=%s"
                     % (", ".join(rep["stale_or_deferred"]) or "无"))
        lines.append("  defer 候选（描述最重未 defer）=%s"
                     % (", ".join("%s(%d)" % (h["name"], h["desc_chars"])
                                  for h in rep["heavy_candidates"][:5]) or "无"))
    lines.append("  状态目录=%s" % _dir())
    return "\n".join(lines)


# ---------------------------------------------------------------- M8 CLI：辅助模型生成忠实摘要库
COMPACT_BATCH = 5


def _compact_prompt(items: list) -> list:
    """items: [(name, original_desc, canonical_schema)]。要求严格 JSON 输出。"""
    payload = {name: {"description": desc, "schema": schema}
               for name, desc, schema in items}
    system = (
        "你是工具描述压缩器。把每个工具的 description 压缩成简短但忠实的中文（或原文语言）摘要，"
        "同时把 parameters schema 压成一行参数摘要。\n"
        "硬性规则：\n"
        "1. 所有含 never/always/must/do not/禁止/必须/不得/不要/切勿/一律 的句子必须保留语义，"
        "逐句原样保留，不改写，不补充新的规则；安全铁律、调用纪律、格式约定、数量限制一律不许丢。\n"
        "2. description 摘要必须明显短于原文，但须说明工具做什么、何时用、关键约束。\n"
        "3. schema 摘要保留参数名、类型、必填/默认值/枚举上限等关键信息，一行内。\n"
        "4. 只输出严格 JSON 对象，键=工具名，值={\"description\": \"...\", \"schema\": \"...\"}。"
        "不要输出解释、Markdown 或代码块。"
    )
    return [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]


def _parse_compact_json(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
        t = t.strip()
    try:
        data = json.loads(t)
    except Exception:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            data = json.loads(t[start:end + 1])
        except Exception:
            return {}
    return data if isinstance(data, dict) else {}


def _compact_one_batch(ctx, items: list) -> dict:
    llm = getattr(ctx, "llm", None)
    if llm is None:
        return {}
    messages = _compact_prompt(items)
    try:
        res = llm.complete(messages=messages, task=AUX_TASK_KEY,
                           max_tokens=1600, timeout=180,
                           purpose="paperhermes compact-tools")
    except Exception as exc:
        # 不另选模型重发工具定义；调用失败保留旧库。
        logger.warning("paperhermes: auxiliary LLM call failed (%s)", type(exc).__name__)
        return {}
    return _parse_compact_json(getattr(res, "text", ""))


def _decode_schema(text: str) -> dict:
    try:
        obj = json.loads(text) if text else {}
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _live_tool_originals() -> dict:
    """现场构建当前工具面，再抽 name/description/schema。

    与宿主组装载荷同源（`model_tools.get_tool_definitions`，含 toolset 选择与
    tool_search 折叠），所以拿到的就是这一版实际会发出去的描述与 schema，
    不依赖上一次会话有没有收割过文件。"""
    out: dict = {}
    try:
        # 2026-12-05：优先新家 tools.schemas（宿主声明 model_tools 兼容层 v0.27.0 移除）；
        # 旧宿主无 tools.schemas 时回落 model_tools。两路签名一致。
        try:
            from tools import schemas as _tool_schemas
        except Exception:
            import model_tools as _tool_schemas
        # 默认工具面只是「当前平台默认选中的一小撮」（实测 CLI 进程仅 12 个），
        # 会漏掉桌面会话里的插件工具。要的是全目录：把所有已知 toolset 打开、
        # 且跳过 tool_search 折叠，才能覆盖任意会话可能发出去的每个工具。
        try:
            avail = list(_tool_schemas.get_available_toolsets() or {})
        except Exception:
            avail = []
        defs = _tool_schemas.get_tool_definitions(enabled_toolsets=avail or None,
                                                quiet_mode=True,
                                                skip_tool_search_assembly=True)
    except Exception as exc:
        logger.debug("paperhermes: live tool list unavailable (%s)", exc)
        return out
    for td in defs or []:
        try:
            if not isinstance(td, dict):
                continue
            fn = td.get("function") if isinstance(td.get("function"), dict) else td
            name = str(fn.get("name") or "")
            if not name:
                continue
            out[name] = {"description": str(fn.get("description") or ""),
                         "schema": fn.get("parameters") or td.get("input_schema") or {}}
        except Exception:
            continue
    return out


def _local_compact_preview(items: list, source: str) -> str:
    """P1（audit 2026-12-08）：零网络本地 dry-run 预览。

    只用规则保留折叠 + 确定性 schema 摘要，不调用辅助模型、不写盘；逐工具打印
    预览文本，让用户在离线状态下就能核对将要入库的形态。"""
    lines = ["paperhermes compact-tools [dry-run] 本地预览: %d 个工具（来源=%s），"
             "零网络、不调用辅助模型、不写盘。" % (len(items), source)]
    for name, desc, schema_o in items:
        folded = engine.fold_description_keep_rules(desc, 120)
        digest = engine.schema_digest(_decode_schema(schema_o))
        lines.append("  [%s] 描述 %d→%d chars" % (name, len(desc), len(folded)))
        lines.append("    预览: %s" % folded)
        if digest:
            lines.append("    参数: %s" % digest)
    lines.append("如需远端辅助模型生成忠实摘要，请显式授权：compact-tools --yes")
    msg = "\n".join(lines)
    print(msg, flush=True)
    return msg


def _run_compact_tools(ctx, dry_run: bool = False, only: str = "") -> str:
    live = _live_tool_originals()
    harvested = _load_originals()
    if live and harvested:
        # 现场目录 + 会话收割互补：lcm_*/minimem_* 这类由 agent 运行时追加的工具
        # 不在 get_tool_definitions 里，只能从真实载荷收割补齐；同名以现场为准。
        merged = dict(harvested)
        merged.update(live)
        source = "live+harvested"
    elif live:
        merged, source = live, "live"
    elif harvested:
        merged, source = dict(harvested), "harvested"
    else:
        merged, source = dict(_registry_originals()), "registry"
    wanted = {x.strip() for x in (only or "").split(",") if x.strip()}
    items = []
    for name, val in sorted(merged.items()):
        if not isinstance(val, dict) or name in engine.BUILTIN_KEEP:
            continue
        if wanted and name not in wanted:
            continue
        desc = str(val.get("description") or "")
        if len(desc) < engine._DESC_MIN:
            continue
        items.append((name, desc, engine.canonical_schema(val.get("schema") or {})))
    if not items:
        msg = ("paperhermes compact-tools: 没有可处理的工具原文（来源=%s）。"
               "确认 --only 名字正确，或先跑一次会话。" % source)
        print(msg, flush=True)
        return msg
    if dry_run:
        # P1：dry-run 改为零网络本地预览，不再调用辅助模型（远端生成须显式 --yes）。
        return _local_compact_preview(items, source)
    batches = (len(items) + COMPACT_BATCH - 1) // COMPACT_BATCH
    print("[paperhermes] 工具清单 %d 个（来源=%s），分 %d 批、每批 %d 个调用 %s"
          % (len(items), source, batches, COMPACT_BATCH, AUX_TASK_KEY), flush=True)
    entries, rejected = {}, []
    for bi, i in enumerate(range(0, len(items), COMPACT_BATCH), start=1):
        batch = items[i:i + COMPACT_BATCH]
        print("[paperhermes] 进度 %d/%d 批：%s" % (bi, batches, ", ".join(b[0] for b in batch)),
              flush=True)
        got = _compact_one_batch(ctx, batch)
        for name, desc, schema_o in batch:
            cand = got.get(name) if isinstance(got, dict) else None
            if not isinstance(cand, dict) or not isinstance(cand.get("description"), str):
                rejected.append("%s(invalid entry)" % name)
                continue
            cd = cand["description"].strip()
            raw_schema = cand.get("schema")
            cs = raw_schema.strip() if isinstance(raw_schema, str) else ""
            ok, why = engine.validate_compact(cd, desc)
            if not ok:
                rejected.append("%s(%s)" % (name, why))
                continue
            if not cs or len(cs) >= len(schema_o):
                cs = engine.schema_digest(_decode_schema(schema_o))
            entries[name] = engine.make_compact_entry(desc, _decode_schema(schema_o), cd, cs)
        print("[paperhermes] 进度 %d/%d 批完成，合格 %d 条、拒绝 %d 条"
              % (bi, batches, len(entries), len(rejected)), flush=True)
    if not entries:
        msg = ("paperhermes compact-tools: 辅助模型没有产出任何合格摘要（全部被安全闸门拒绝）。\n"
               "拒绝明细: " + ", ".join(rejected[:12]))
        print(msg, flush=True)
        return msg
    store = {"version": engine.COMPACT_VERSION, "generated_at": engine._now(),
             "aux_task": AUX_TASK_KEY, "source": source, "tools": entries}
    if dry_run:
        msg = ("paperhermes compact-tools [dry-run]: 合格 %d/%d 条，未写盘。\n"
               "拒绝: %s" % (len(entries), len(items), ", ".join(rejected[:12]) or "无"))
        print(msg, flush=True)
        return msg
    if not _publish_compact_store(store):
        msg = "paperhermes compact-tools: 写盘失败（见日志），精简库未更新。"
        print(msg, flush=True)
        return msg
    msg = ("paperhermes compact-tools: 已写入 %s\n"
           "  来源=%s 合格 %d/%d 条；被安全闸门拒绝 %d 条（原文保留）"
           % (_compact_path(), source, len(entries), len(items), len(rejected)))
    print(msg, flush=True)
    return msg


def _publish_compact_store(store: dict) -> bool:
    lock = _freezes_lock(name="tool_compact.lock")
    if lock is None:
        return False
    try:
        path = _compact_path()
        old = _load_compact_store(reload=True)
        if old is None and os.path.exists(path):
            logger.warning("paperhermes: compact store unreadable or incompatible; refusing to overwrite")
            return False
        # 全量与 --only 都只替换合格条目；未选中/失败的条目保留，各自仍须匹配最新原文哈希。
        tool_map = dict((old or {}).get("tools") or {})
        tool_map.update(store["tools"])
        return _atomic_json(path, {**store, "tools": tool_map})
    finally:
        _freezes_unlock(lock)


# ---------------------------------------------------------------- 恢复命令（连续两次）
def _rearm(ctx, sid: str) -> str:
    if not sid:
        return "paperhermes: rearm 需要在会话内使用（拿不到 session_id）。"
    store = _freeze_store()
    status, _ = store.lookup(sid)
    if status in ("melted", "bypass", "bad"):
        _rearm_pending.pop(sid, None)
        return "paperhermes: 已急停或存储不可用，拒绝 rearm。"
    now = time.monotonic()
    prev = _rearm_pending.get(sid)
    if prev is None or now - float(prev) > REARM_WINDOW_SECONDS:
        _rearm_pending[sid] = now
        return ("⚠ /paperhermes rearm 需要【连续输入两次】才会执行（%d 秒内有效）。\n"
                "它会删掉本会话的冻结快照，下一次请求按当前配置重新定型——会断一次缓存前缀，"
                "且中途 ON→OFF / OFF→ON 都允许。再输入一次 /paperhermes rearm 确认。"
                % REARM_WINDOW_SECONDS)
    _rearm_pending.pop(sid, None)
    if not store.rearm(sid):
        return "paperhermes: 重新定型未生效（存储不可用或会话已急停）。"
    _attempts.pop(sid, None)
    _seen_shapes.pop(sid, None)
    _errored.pop(sid, None)
    _ctx_log(ctx, "INFO", "[PAPERHERMES] rearm engaged (session=%s)" % sid)
    return "paperhermes: 本会话冻结快照已删除，下一次请求按当前配置重新定型。"


# ---------------------------------------------------------------- register
def _lazy_cleanup() -> None:
    """v0.5.5：spill/hints 惰性清理，节流 1 小时。绝不删活跃 spill——只按文件 mtime
    判断超龄（24h TTL，13.7）；清理失败仅 debug 记录。"""
    global _spill_cleanup_at
    now = time.time()
    if now - _spill_cleanup_at < 3600:
        return
    _spill_cleanup_at = now
    _update_hints((), now)
    root = os.path.join(_freeze_store().root, _SPILL_DIR)
    result_spill.cleanup_spills(root, now - SPILL_TTL_HOURS * 3600)


def register(ctx) -> None:
    try:
        _backfill_defaults(ctx)
        # v0.5.5 #6：依赖键缺前置开关时 WARN 一次（4.0）。读的是补齐后的 settings，
        # 只在真开了依赖键而前置没开时提醒，一次性、不阻塞注册。
        try:
            st_all = _read_settings(ctx)
            if not st_all["fold_skills_index"]:
                for dep in ("fold_skills_dynamic", "fold_skills_trigger_only"):
                    if st_all[dep]:
                        logger.warning("paperhermes: %s=true 依赖 fold_skills_index=true，"
                                       "当前不生效——开 fold_skills_index 或关掉该键。", dep)
        except Exception:
            pass
        global _observer
        _observer = engine.Observer(os.path.join(_dir(), "observe.log")) if _get(ctx, "observe") else None

        # M8：注册自己的辅助模型槽（继承 compression = 主人说的 "compact 辅助模型"）
        try:
            if hasattr(ctx, "register_auxiliary_task"):
                ctx.register_auxiliary_task(
                    AUX_TASK_KEY, display_name="PaperHermes 工具摘要",
                    description="把工具 description 与参数 schema 压成忠实摘要（规则句必须保留）",
                    inherit_from="compression")
        except Exception as exc:
            logger.debug("paperhermes: auxiliary task registration skipped (%s)", exc)

        def _cli_handler(args=None):
            a = args
            # v0.5.5 事故修复（2026-11-11）：无子参数时宿主仍会调 handler_fn，原先
            # 直落 _run_compact_tools —— 一次手滑的 `hermes paperhermes` 白跑 21 批
            # 辅助模型调用并整库重写了 tool_compact.json。显式子命令之外一律只给用法。
            if str(getattr(a, "ph_cmd", "") or "") != "compact-tools":
                print("paperhermes: 需要子命令。用法:\n"
                      "  hermes paperhermes compact-tools [--dry-run] [--only a,b] [--yes]\n"
                      "                                    本地预览/生成摘要库（远端生成须 --yes）\n"
                      "  hermes paperhermes stats                                    读 observe.log 账本")
                return 0
            dry = bool(getattr(a, "dry_run", False))
            only = str(getattr(a, "only", "") or "")
            # P2（audit 2026-12-08）：远端辅助模型生成是花钱/外发工具定义的动作，
            # 必须显式 --yes 授权；未授权一律拒绝，dry-run 本地预览不受影响。
            if not dry and not bool(getattr(a, "yes", False)):
                print("paperhermes compact-tools: 远端辅助模型生成需显式授权。\n"
                      "  本地零网络预览：hermes paperhermes compact-tools --dry-run\n"
                      "  确认调用辅助模型并写库：追加 --yes（会外发工具定义、消耗 token）")
                return 1
            summary = _run_compact_tools(ctx, dry_run=dry, only=only)
            return 0 if ("已写入 " in summary or "[dry-run]" in summary) else 1

        def _cli_setup(p):
            sub = p.add_subparsers(dest="ph_cmd")
            c = sub.add_parser("compact-tools",
                               help="生成/刷新忠实摘要库（--dry-run 本地零网络预览；远端生成须 --yes）")
            c.add_argument("--dry-run", action="store_true",
                           help="零网络本地预览：规则保留折叠，不调用辅助模型、不写库")
            c.add_argument("--only", default="",
                           help="逗号分隔的工具名，只处理这些（默认全部）")
            c.add_argument("--yes", action="store_true",
                           help="显式授权调用远端辅助模型生成摘要（外发工具定义、消耗 token）")
            c.set_defaults(func=_cli_handler)
            # v0.5.5 #3：13.9.3 的第二个 CLI 面——stats 直接复用聊天命令的 _stats()。
            # 宿主只把返回值当退出码（main.py:3443 rc=args.func(args)），字符串会被
            # 静默丢弃——compact-tools 是自己 print 的，这里也必须自己 print。
            s = sub.add_parser("stats", help="读 observe.log 账本（请求/回收统计）")
            s.set_defaults(func=lambda args=None: print(_stats()) and 0)

        try:
            ctx.register_cli_command(
                "paperhermes", help="PaperHermes 工具摘要库管理",
                setup_fn=_cli_setup, handler_fn=_cli_handler,
                description="hermes paperhermes compact-tools")
        except Exception as exc:
            logger.debug("paperhermes: CLI command registration skipped (%s)", exc)

        def _llm_middleware(kind=None, **kw):
            try:
                request = kw.get("request")
                if not isinstance(request, dict):
                    return None
                api_mode = str(kw.get("api_mode") or "")
                session_id = str(kw.get("session_id") or "")
                model = str(kw.get("model") or "")
                provider = str(kw.get("provider") or "")
                arid = str(kw.get("api_request_id") or "")
                composition = None
                if _observer is not None and bool(_get(ctx, "observe_composition")):
                    composition = engine.payload_composition(request, api_mode)
                if bool(_get(ctx, "audit_defer")):
                    tools = list(request.get("tools") or [])
                    _last_payload_tools[:] = tools
                    for td in tools:
                        n = str(engine._fn_of(td).get("name") or "")
                        if n:
                            _seen_tool_names.add(n)
                new_req, counts, action = _handle_request(request, ctx, api_mode,
                                                          session_id, model, request_meta=kw)
                if action in ("fold", "pass", "gate-closed", "switches-off"):
                    _errored.pop(session_id, None)
                if _observer is not None:
                    _observer.record_request(
                        request, provider=provider, model=model, api_mode=api_mode,
                        session_id=session_id, action=action,
                        tools_folded=counts.get("tools", 0),
                        skills_folded=counts.get("skills", 0),
                        params_folded=counts.get("params", 0),
                        notice_chars=counts.get("notice_chars", 0),
                        api_request_id=arid, composition=composition,
                        post=(new_req if new_req is not None else None))
                if new_req is None:
                    return None
                return {"request": new_req}
            except Exception as exc:
                _record_error(str(kw.get("session_id") or ""), exc)
                logger.warning("paperhermes: middleware error (%s) — request untouched",
                               exc, exc_info=True)
                return None

        ctx.register_middleware("llm_request", _llm_middleware)

        def _on_post_api(_hook=None, **kw):
            """提交点（13.2 步骤3）：首次 post_api_request = 首次 LLM 调用结束。
            只翻 committed 标志，不重算任何折叠内容。M0.5 顺带记 usage 回执。"""
            try:
                sid = str(kw.get("session_id") or "")
                arid = str(kw.get("api_request_id") or "")
                attempt = _attempts.get(sid)
                if arid and attempt and attempt[0] == arid:
                    snap = attempt[1]
                    same_route = all(k not in kw or str(kw[k] or "") == snap.get(sk)
                                     for k, sk in (("model", "model"), ("api_mode", "api_mode")))
                    if any(k in kw for k in ("provider", "base_url")):
                        same_route = same_route and _route_key(kw) == snap.get("route")
                    if same_route and not snap.get("committed"):
                        _freeze_store().compare_and_set(sid, snap, {**snap, "committed": True})
                if _observer is not None and bool(_get(ctx, "observe_composition")):
                    _observer.record_usage(str(kw.get("api_request_id") or ""), sid,
                                           str(kw.get("model") or ""), kw.get("usage"))
            except Exception:
                pass

        def _on_transform_result(_hook=None, **kw):
            """M5/M6：按快照里冻结的规则处理新工具结果（13.2 第 8 点）。
            terminal 内建排除（不二次处理终端输出）；melted/无快照→原样。"""
            try:
                result = kw.get("result")
                if not isinstance(result, str) or not result or kw.get("status") not in (None, "ok"):
                    return None
                sid = str(kw.get("session_id") or "")
                name = str(kw.get("tool_name") or "")
                if not sid or not name:
                    return None
                store = _freeze_store()
                status, snap = store.lookup(sid)
                if status != "ok" or snap.get("safe_policy") != _SAFE_POLICY:
                    return None
                arid = str(kw.get("api_request_id") or "")
                attempt = _attempts.get(sid)
                if not arid or not attempt or attempt[0] != arid:
                    return None
                # 同一次请求提交会改 committed；除此之外冻结身份必须仍一致。
                if snap.get("generation") != attempt[1].get("generation"):
                    return None
                # 注意：这里**不**看 decision.act。act 只反映折叠面的净益门，
                # M5/M6 有自己的开关（minify/strip/spill_*）；把结果处理挂到 act 上
                # 会让"折叠不划算"连带关掉用户明确打开的结果清理，那是更糟的耦合。
                st = snap.get("settings") or {}
                if name == "terminal":
                    return None
                if not any(st.get(key) for key in ("strip_terminal_progress_noise", "minify_json_tool_results",
                                                  "spill_large_tool_results")):
                    return None
                conflicts = _other_transform_callbacks(_on_transform_result)
                if conflicts:
                    logger.warning("paperhermes: competing transform_tool_result (%s); result untouched",
                                   ", ".join(conflicts))
                    return None
                spill_min = st.get("spill_min_chars", DEFAULTS["spill_min_chars"])
                if (st.get("spill_large_tool_results") and name not in _SPILL_NEVER
                    and name not in (st.get("spill_exclude_tools") or ()) and not _result_has_shape(result)
                    and engine.should_spill(result, spill_min) and attempt[2]
                    and _local_spill_allowed(kw.get("task_id"), result)
                    and _same_generation(store, sid, snap)):
                    spilled = _spill(snap, sid, name, result, search_hint=attempt[3])
                    if spilled != result:
                        return spilled if _same_generation(store, sid, snap) else None
                txt = _progress_only(result, name, kw.get("args")) if st.get("strip_terminal_progress_noise") else result
                if st.get("minify_json_tool_results"):
                    txt = engine.minify_json_result(txt) or txt
                return txt if txt != result and _same_generation(store, sid, snap) else None
            except Exception as exc:
                logger.warning("paperhermes: transform_tool_result error (%s) — result "
                               "untouched", exc)
                return None

        def _on_tool(_hook=None, **kw):
            try:
                if str(kw.get("tool_name")) != "skill_view" or kw.get("status") not in (None, "ok"):
                    return
                sid = str(kw.get("session_id") or "")
                if not sid:
                    return
                status, snap = _freeze_store().lookup(sid)
                if status != "ok" or snap.get("safe_policy") != _SAFE_POLICY or not all(
                    snap.get("settings", {}).get(key) for key in ("fold_skills_index", "fold_skills_dynamic")
                ):
                    return
                args = kw.get("args") or {}
                name = str(args.get("name") or "").strip()
                if name:
                    _session_signals.setdefault(sid, set()).add(name)
            except Exception:
                pass  # 信号观测 fail-open

        def _on_end(_hook=None, **kw):
            """信号会话末合并进 hints 供新会话使用；冻结快照不在此删除（13.2 第 12 点）。
            v0.5.5：顺带做两件惰性清理（节流 1 小时一次）：超龄 spill 文件删除（13.7）、
            超龄 hints 清除。observe.log 的轮转在 Observer._write 内联做，不在这。"""
            try:
                _lazy_cleanup()
            except Exception:
                pass
            try:
                sid = str(kw.get("session_id") or "")
                _attempts.pop(sid, None)
                _seen_shapes.pop(sid, None)
                _errored.pop(sid, None)
                _rearm_pending.pop(sid, None)
                sig = _session_signals.pop(sid, set())
                if not sig:
                    return
                _update_hints(sig, time.time())
            except Exception:
                pass

        ctx.register_hook("post_tool_call", _on_tool)
        ctx.register_hook("on_session_end", _on_end)
        ctx.register_hook("post_api_request", _on_post_api)
        ctx.register_hook("transform_tool_result", _on_transform_result)

        def _cmd(raw_args="", session_id="", **kw):
            sid = str(session_id or "")
            arg = (raw_args or "").strip().lower()
            if arg != "rearm":
                _rearm_pending.pop(sid, None)  # 只有连续两次 rearm 才有效
            try:
                if arg == "rearm":
                    return _rearm(ctx, sid)
                if arg == "meltdown":
                    return _meltdown(ctx, sid)
                if arg.startswith("stats"):
                    return _stats()
                return _panel(ctx, sid)
            except Exception as exc:
                return "paperhermes command error: %s" % exc

        try:
            ctx.register_command("paperhermes", handler=_cmd,
                                 description="paperhermes 面板/账本/急停/恢复（stats|meltdown|rearm）",
                                 args_hint="[stats|meltdown|rearm]")
        except Exception as exc:
            logger.debug("paperhermes: register_command skipped (%s)", exc)
        _ctx_log(ctx, "INFO", "paperhermes v%s registered (observe=%s)"
                 % (VERSION, _observer is not None))
    except Exception as exc:
        logger.warning("paperhermes: registration degraded: %s", exc)
