"""browser-switcher — 会话作用域的浏览器后端转换插头。

三档后端（全部收敛到 Chromium CDP，刻意不管 Camofox / 扩展控制 / 云厂商）：
  default  不干预，走 Hermes 打包的 Headless Chromium（agent-browser 路径）
  shardx   本机 ShardX 指纹浏览器，经其本地 HTTP API 启动 profile 拿 CDP ws URL
  cdp      任意 Chromium CDP 端点（ws://…/devtools/browser/… 或 http://host:port）

机制：使用宿主 profile 级 live-CDP 接口。切换与 browser_* 执行共用一把锁，
核对后端后持锁直到工具返回；状态按宿主 profile 分开。旧宿主缺接缝时拒绝切换，完全不写进程 env。
独立宿主命令 /browser connect 不受插件锁控制，不应在浏览器调用中途混用。

ShardX 配置全部来自环境（$HERMES_HOME/.env 或进程环境）：
  SHARDX_BASE_URL（默认 http://127.0.0.1:40325）/ SHARDX_API_KEY（Bearer JWT）
  / SHARDX_BROWSER_NAME（默认 profile 名）。密钥经 agent.secret_scope.get_secret 解析，
  绝不打印值；日志只出现 profile 名与 URL（脱敏后）。

"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PLUGIN_ID = "browser-switcher"
_PROVIDERS = ("default", "shardx", "cdp")

# ── 会话作用域状态（纯内存）─────────────────────────────────────────────
_lock = threading.RLock()
_profile_states = {}


def _has_execution_middleware():
    try:
        from hermes_cli.middleware import TOOL_EXECUTION_MIDDLEWARE, run_tool_execution_middleware
        return TOOL_EXECUTION_MIDDLEWARE == "tool_execution" and callable(run_tool_execution_middleware)
    except ImportError:
        return False


def _profile_state():
    from hermes_constants import hermes_home_key
    return _profile_states.setdefault(hermes_home_key(), {
        "desired": {}, "attached": None, "owned_cdp": "", "last_fail": {},
        "started_pids": set(),  # 本插件亲手 start 的 ShardX profile id —— 只有这些才允许 stop
    })


def _now() -> float:
    import time
    return time.monotonic()


# ── 会话键解析阶梯（借鉴 session-hold / smart-terminal-cwd 实证）──────────
def _session_keys(*, task_id: str = "", session_id: str = "") -> list[str]:
    """收集当前可见的全部会话别名（写入时互为别名，middleware 侧查任一即中）。"""
    keys: list[str] = []
    for v in (session_id, task_id):
        if v and v not in keys:
            keys.append(str(v))
    try:
        from gateway.session_context import get_session_env
        for name in ("HERMES_SESSION_KEY", "HERMES_SESSION_ID", "HERMES_UI_SESSION_ID"):
            v = get_session_env(name, "")
            if v and v not in keys:
                keys.append(v)
    except Exception:
        pass
    try:
        from tools.approval import get_current_session_key
        v = get_current_session_key(default="")
        if v and v not in keys:
            keys.append(str(v))
    except Exception:
        pass
    return keys


def _lookup(mapping: Dict[str, Any], keys: list[str]) -> Optional[Any]:
    for k in keys:
        if k in mapping:
            return mapping[k]
    return None


# ── ShardX 本地 API ────────────────────────────────────────────────────
def _shardx_base() -> str:
    try:
        from agent.secret_scope import get_secret
        v = get_secret("SHARDX_BASE_URL") or ""
    except Exception:
        v = os.environ.get("SHARDX_BASE_URL", "")
    return (v.strip() or "http://127.0.0.1:40325").rstrip("/")


def _shardx_token() -> str:
    try:
        from agent.secret_scope import get_secret
        v = get_secret("SHARDX_API_KEY") or ""
    except Exception:
        v = os.environ.get("SHARDX_API_KEY", "")
    return v.strip()


def _shardx_default_name() -> str:
    try:
        from agent.secret_scope import get_secret
        v = get_secret("SHARDX_BROWSER_NAME") or ""
    except Exception:
        v = os.environ.get("SHARDX_BROWSER_NAME", "")
    return v.strip()


def _shardx_call(method: str, path: str, body: Any = None, timeout: float = 35.0) -> Any:
    """ShardX API 一次调用；HTTP 层错误抛 RuntimeError（401 空 body = 令牌错/已轮换）。"""
    url = _shardx_base() + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    token = _shardx_token()
    if token:
        req.add_header("Authorization", "Bearer " + token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        with contextlib.suppress(Exception):
            detail = e.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"ShardX API {method} {path} -> HTTP {e.code} {detail}".strip()) from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"ShardX API {method} {path} 不可达: {e}") from e
    if not raw:
        return {}
    try:
        return json.loads(raw, strict=False)
    except ValueError:
        raise RuntimeError(f"ShardX API {method} {path} 返回非 JSON") from None


def _shardx_health() -> bool:
    try:
        h = _shardx_call("GET", "/health", timeout=4.0)
        return bool(h.get("ok"))
    except Exception:
        return False


def _shardx_find_profile(name: str) -> Optional[dict]:
    try:
        profiles = _shardx_call("GET", "/profiles", timeout=6.0)
    except Exception as e:
        raise RuntimeError(f"ShardX 列举 profile 失败: {e}") from None
    if isinstance(profiles, dict):
        profiles = profiles.get("data") or profiles.get("profiles") or []
    for p in profiles or []:
        if isinstance(p, dict) and str(p.get("name", "")) == name:
            return p
    return None


def _shardx_start(name: str, headless: bool = True) -> dict:
    """按名称启动 profile，返回 {profile_id, cdp}。已在 UI 打开的实例归属用户/其它使用方：
    拒绝切换而不是先 stop 再 start（UI 启动的窗口 cdp 恒 null，这是 ShardX 防反检测设计；
    掐掉它等于破坏不属于本插件的浏览器）。请先在 ShardX UI 关闭该 profile 再切换。"""
    prof = _shardx_find_profile(name)
    if prof is None:
        avail = []
        with contextlib.suppress(Exception):
            lst = _shardx_call("GET", "/profiles", timeout=6.0)
            if isinstance(lst, dict):
                lst = lst.get("data") or lst.get("profiles") or []
            avail = [str(p.get("name")) for p in lst if isinstance(p, dict)][:12]
        raise RuntimeError(f"ShardX 没有名为 '{name}' 的 profile。可用: {', '.join(avail) or '(列举失败)'}")
    pid = str(prof.get("id") or prof.get("profileId") or "")
    if not pid:
        raise RuntimeError(f"ShardX profile '{name}' 无 id 字段")
    if prof.get("running"):
        raise RuntimeError(f"ShardX profile '{name}' 已在运行（UI 或其它使用方启动，非本插件所有）。"
                           "请先在 ShardX UI 关闭它再切换；本插件不会停掉不属于自己的实例。")
    started = _shardx_call("POST", f"/profiles/{pid}/start", {"headless": bool(headless)}, timeout=35.0)
    # 实测（launcher 2.0.3）：start 响应的 cdp 是对象 {port, http_url, web_socket_debugger_url}；
    # 兼容老式字符串形态。优先 ws URL（playwright/browser 面直连），退化用 http 端点让上游发现。
    cdp_obj = (started or {}).get("cdp")
    if isinstance(cdp_obj, dict):
        cdp = str(cdp_obj.get("web_socket_debugger_url") or cdp_obj.get("http_url") or "")
    else:
        cdp = str(cdp_obj or "")
    if not cdp:
        # start 已把实例拉起但拿不到可用 CDP：这个新实例归本插件所有，失败即清理，不留孤儿。
        _shardx_stop(pid)
        reason = (started or {}).get("cdp_error") or "start 响应无 cdp 字段"
        raise RuntimeError(f"ShardX profile '{name}' 启动后拿不到 CDP: {reason}")
    return {"profile_id": pid, "cdp": cdp, "name": name}


def _shardx_stop(profile_id: str) -> None:
    with contextlib.suppress(Exception):
        _shardx_call("POST", f"/profiles/{profile_id}/stop", {}, timeout=10.0)


# ── CDP 端点发现（http 端点 -> ws URL；ws 原样）─────────────────────────
# F3 白名单只认 RFC1918 + IPv6 ULA；loopback / link-local 用 ipaddress 自带判定
_LOCAL_V4 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_LOCAL_V6 = (ipaddress.ip_network("fc00::/7"),)


def _cdp_host_is_local(host: str) -> bool:
    """只看字面：localhost / loopback / RFC1918 / ULA / link-local。"""
    h = (host or "").strip().rstrip(".").lower()
    if not h:
        return False
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(h.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_link_local:
        return True
    for n in (_LOCAL_V4 if ip.version == 4 else _LOCAL_V6):
        if ip in n:
            return True
    return False


def _check_cdp_endpoint(url: str) -> None:
    """F3：先验 scheme，再验 CDP 主机白名单；远程需显式开关。"""
    allow = (os.environ.get("BROWSER_SWITCHER_ALLOW_REMOTE_CDP") or "").strip().lower()
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
        scheme = (parts.scheme or "").lower()
        host = parts.hostname or ""
        if scheme not in ("ws", "wss", "http", "https") or not host:
            raise RuntimeError("CDP URL 需以 ws://、wss://、http:// 或 https:// 开头并包含主机")
        port = parts.port
    except ValueError as e:
        raise RuntimeError("CDP URL 端口无效") from e
    if allow in ("1", "true", "yes"):
        return
    if _cdp_host_is_local(host):
        return
    raise RuntimeError(
        f"CDP 端点主机 '{host or '?'}' 不在本地白名单（只允许 127.0.0.0/8、::1、localhost、"
        "RFC1918 私网、IPv6 ULA fc00::/7、link-local）。若确需连远程端点，先设 "
        "BROWSER_SWITCHER_ALLOW_REMOTE_CDP=1。"
    )


def _redact_cdp_url(url: str) -> str:
    """status/返回文案只保留 scheme、host、port，不暴露 path 中的 GUID。"""
    try:
        parts = urllib.parse.urlsplit(str(url or ""))
        host = parts.hostname or "?"
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}"
    except Exception:
        return "<invalid-cdp>"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """发现请求禁自动跟随重定向：3xx 直接抛，绝不先访问重定向目标再判。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _discover_cdp_ws(url: str) -> str:
    url = url.strip()
    if not url:
        raise RuntimeError("CDP URL 为空")
    if not re.match(r"^(wss?|https?)://", url):
        raise RuntimeError(f"CDP URL 需以 ws:// wss:// http:// https:// 开头，收到: {url!r}")
    _check_cdp_endpoint(url)
    if url.startswith(("ws://", "wss://")):
        return url
    version_url = url.rstrip("/") + "/json/version"
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(version_url, timeout=6.0) as resp:
            if str(resp.geturl()) != version_url:
                raise RuntimeError("CDP 发现请求被重定向（已拒绝）")
            info = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            raise RuntimeError(f"CDP 端点 {url} /json/version 返回重定向（已拒绝跟随）") from e
        raise RuntimeError(f"CDP 端点 {url} /json/version 发现失败: {e}") from e
    except Exception as e:
        raise RuntimeError(f"CDP 端点 {url} /json/version 发现失败: {e}") from e
    ws = str(info.get("webSocketDebuggerUrl") or "")
    if not ws:
        raise RuntimeError(f"CDP 端点 {url} 未返回 webSocketDebuggerUrl（Chromium 136+ 需带 --remote-allow-origins 重启浏览器）")
    _check_cdp_endpoint(ws)
    if urllib.parse.urlsplit(ws).scheme.lower() not in ("ws", "wss"):
        raise RuntimeError("CDP discovery returned a non-websocket URL")
    return ws


# ── env 装载 / daemon 撕除 ──────────────────────────────────────────────
def _seam_fns() -> Optional[tuple]:
    """要求 profile 接口；老宿主没有时拒绝切换。"""
    try:
        from tools.browser_session_cdp import live_cdp_override, set_live_cdp_override
        from agent.secret_scope import is_multiplex_active
        from hermes_constants import get_hermes_home_override
        if is_multiplex_active() and get_hermes_home_override() is None:
            return None
        from tools.browser_session_lifecycle import cleanup_profile_browsers
    except Exception:
        return None

    def _reap() -> None:
        from hermes_constants import hermes_home_key
        cleanup_profile_browsers(hermes_home_key())

    return (set_live_cdp_override, _reap, live_cdp_override)


def _mount(new_cdp: Optional[str], owned_cdp: str, detaching: bool) -> str:
    """只写宿主 profile 接口，摘除时保留外部 /browser connect 发布值。

    并发防护：reap 与 publish 之间若有别的执行者（新挂载 / 外部 connect）发布了值，
    让位而不是覆盖；失败回滚只恢复本插件自己的发布值，绝不把别人的新挂载抹掉。
    """
    seam = _seam_fns()
    if seam is not None:
        publish, reap, live = seam
        if detaching:
            current = ""
            try:
                current = (live() or "").strip()
            except Exception:
                pass
            if not owned_cdp and current:
                return "skipped"  # 本插件从未挂载，lane 上是外部值 —— 零动作
            if owned_cdp and current and current != owned_cdp:
                return "skipped"  # 外部值已接管（用户 connect），不践踏
        reap()
        current = live() or None
        if current and current != (owned_cdp or None):
            # reap 期间别的执行者已发布新值（并发新挂载 / 外部 connect）—— 让位，不覆盖。
            raise RuntimeError("浏览器通道刚被其它挂载或外部连接更新，本次切换中止以免覆盖。")
        publish(new_cdp or None)
        try:
            reap()
        except Exception:
            after = live() or None
            if after == (new_cdp or None):
                publish(current)  # lane 还是我们刚发布的值，恢复原值
            elif after != (current or None):
                # 失败 reap 期间别人又发布了新值：保留它；我们的值已不在 lane 上，无需回滚。
                logger.info("browser-switcher: rollback skipped, lane re-published by another actor")
            raise
        return "mounted"
    raise RuntimeError("宿主没有 profile live-CDP 接口，拒绝切换浏览器。")


# ── 核心：把 desired 落到进程实际状态 ──────────────────────────────────
def _apply(desired: Dict[str, Any]) -> str:
    """解析并挂载 desired；成功返回描述行，失败抛 RuntimeError（不改进程状态）。

    N1：解析端点（ShardX start 最长 35s、CDP 发现 6s）与停旧 profile（10s）全部在 _lock
    外做 —— _middleware 每次 browser_* 派发前抢同一把锁，持锁等网络会把其它线程全排住。
    """
    provider = desired["provider"]
    # 1) 先解析新端点（解析失败 = 进程状态原样，调用方回滚 desired）
    fresh_pid = ""
    if provider == "default":
        new_cdp, shard_pid = "", ""
    elif provider == "shardx":
        started = _shardx_start(desired["extra"] or _shardx_default_name() or "", headless=desired.get("headless", True))
        fresh_pid = started["profile_id"]
        with _lock:
            _profile_state()["started_pids"].add(fresh_pid)  # 亲手启动 = 本插件所有，失败可清理
        try:
            _check_cdp_endpoint(started["cdp"])
        except Exception:
            _shardx_stop(fresh_pid)  # 新实例归本插件所有，端点不合格即清理
            with _lock:
                _profile_state()["started_pids"].discard(fresh_pid)
            raise
        new_cdp, shard_pid = started["cdp"], started["profile_id"]
    elif provider == "cdp":
        _check_cdp_endpoint(desired["extra"] or "")
        new_cdp, shard_pid = _discover_cdp_ws(desired["extra"]), ""
    else:
        raise RuntimeError(f"未知后端 '{provider}'")
    to_stop = ""
    with _lock:
        st = _profile_state()
        old = st["attached"]
        # 并发：解析期间别的线程已把同一 ShardX profile 挂上 → 复用它解析出的 cdp；
        # 我们多启动的实例若无人认领，出锁后清理（只动本插件 start 过的 id）。
        if provider == "shardx" and old and old.get("provider") == "shardx" \
                and old.get("shardx_profile_id") == shard_pid and old.get("cdp"):
            new_cdp = old["cdp"]
        # 2) 拆旧挂载的 ShardX profile —— 只认所有权账本：本插件 start 过才允许 stop；
        #    UI / 其它使用方的实例（含无账本的老状态）一律不碰。
        if old and old.get("provider") == "shardx" and old.get("shardx_profile_id") \
                and old["shardx_profile_id"] != shard_pid \
                and old["shardx_profile_id"] in st["started_pids"]:
            to_stop = old["shardx_profile_id"]
        # 3) 装载新 env + 撕两类 daemon + 清 CDP supervisor 缓存判定（下条工具调用自然重建）
        try:
            mounted = _mount(new_cdp or None, st["owned_cdp"], detaching=(provider == "default"))
        except Exception:
            if fresh_pid:
                # 挂载失败：新实例尚未被任何 attached 认领，符合所有权 → 清理，不留孤儿。
                claimed = bool(st["attached"] and st["attached"].get("shardx_profile_id") == fresh_pid)
                if not claimed:
                    _shardx_stop(fresh_pid)
                    st["started_pids"].discard(fresh_pid)
            raise
        st["owned_cdp"] = new_cdp if mounted == "mounted" else ""
        if provider == "default":
            st["attached"] = None  # skipped 也算摘除：lane 上的外部值不归属本插件
        else:
            holders = set((old or {}).get("for_keys") or ()) if (
                old and old.get("provider") == provider and old.get("cdp") == new_cdp) else set()
            st["attached"] = {"provider": provider, "cdp": new_cdp, "shardx_profile_id": shard_pid,
                              "extra": desired.get("extra", ""), "headless": desired.get("headless"),
                              "for_keys": holders}
        logger.info("browser-switcher: attached provider=%s", provider)
        # 停旧决定与摘除在锁内一次完成：出锁后再查会让并发重挂误判“已复用”而漏停。
        if to_stop:
            st["started_pids"].discard(to_stop)
    if to_stop:
        _shardx_stop(to_stop)
    if provider == "default":
        return "已切回内建 Headless Chromium（default）。"
    if provider == "shardx":
        return f"已挂载 ShardX 指纹浏览器（profile: {desired['extra'] or _shardx_default_name()}，headless={desired.get('headless', True)}），CDP 握手正常。"
    return f"已挂载外部 CDP 端点（{_redact_cdp_url(new_cdp)}）。"


def _status_line() -> str:
    with _lock:
        provider = (_profile_state()["attached"] or {}).get("provider", "default")
        extra = ""
        if provider == "shardx":
            extra = f" profile={_shardx_default_name() or '?'}"
        elif provider == "cdp":
            cdp = (_profile_state()["attached"] or {}).get("cdp", "")
            extra = f" url={_redact_cdp_url(cdp)}"
    # 健康探测是 4s 的网络调用，放锁外（否则 /browserswitch 与 middleware 互堵）
    health = ""
    if provider == "shardx":
        health = "（launcher 在线）" if _shardx_health() else "（⚠ launcher 不在线）"
    lane = "profile live-CDP 接缝" if _seam_fns() is not None else "此宿主不支持切换"
    return (f"当前会话后端: {provider or 'default'}{extra}{health}；"
            f"装载通道={lane}，本会话意图在每次 browser 调用前自动核对，重启进程后回到 default。")


def _register_keys(keys: list[str], desired: Optional[Dict[str, Any]] = None) -> None:
    """登记会话别名；desired 非空 = 本批键拥有当前 attached。"""
    with _lock:
        for k in keys:
            if desired is not None:
                _profile_state()["desired"][k] = desired
        if desired is not None and _profile_state()["attached"] is not None:
            holders: set = set(_profile_state()["attached"].get("for_keys") or ())
            holders.update(keys)
            _profile_state()["attached"]["for_keys"] = holders


# ── 切换入口共享引擎（slash 与 tool 共用一条路，报告式返回）────────────
def _switch(provider: str, extra: str = "", headless: bool = True,
            keys_extra: Optional[list] = None) -> str:
    with _lock:
        return _switch_locked(provider, extra, headless, keys_extra)


def _switch_locked(provider, extra, headless, keys_extra):
    provider = (provider or "").strip().lower()
    extra = (extra or "").strip()
    if provider not in _PROVIDERS:
        return f"未知后端 '{provider}'。可选: default / shardx <profile名> / cdp <ws或http URL>。"
    if _seam_fns() is None or not _has_execution_middleware():
        return "宿主没有 profile live-CDP 接口，拒绝切换浏览器。"
    if provider == "shardx" and not extra:
        extra = _shardx_default_name()
        if not extra:
            return "shardx 需要 profile 名：SHARDX_BROWSER_NAME 未设置，命令行也没给。"
    if provider == "cdp" and not extra:
        return "cdp 需要端点 URL：/browserswitch cdp ws://127.0.0.1:9222/devtools/browser/<id> 或 http://host:port"
    if provider == "shardx":
        if not _shardx_token():
            return "SHARDX_API_KEY 未设置（应写在 $HERMES_HOME/.env，程序化读取）。"
        if not _shardx_health():
            return f"ShardX launcher 不在线（{_shardx_base()}/health 无响应）。请先启动 ShardX Launcher。"
    keys = _session_keys()
    for k in (keys_extra or []):
        # 斜杠/工具调用的显式会话 kwargs（CLI 轮外 contextvar 未绑定时的认会话通道）。
        if k and str(k) not in keys:
            keys.append(str(k))
    if not keys:
        return "无法确认当前会话，拒绝切换浏览器。"
    desired = {"provider": provider, "extra": extra, "headless": headless}
    try:
        line = _apply(desired)
    except Exception as e:
        _profile_state()["last_fail"]["err"] = (str(e), _now())
        logger.warning("browser-switcher: switch to %s failed: %s", provider, e)
        return f"切换失败，保持原后端：{e}\n{_status_line()}"
    if provider == "default":
        _prune_desired(keys)
        _register_keys(keys)  # 只刷时间戳，不认领 attached（已 None）
    else:
        _register_keys(keys, desired)
    _profile_state()["last_fail"].clear()
    return f"{line}\n{_status_line()}"


def _prune_desired(keys: list[str]) -> None:
    """本会话切回 default：撤掉其 desired（attached 属别的会话时防误删——desired
    按别名表整体重写，同 provider 覆盖即可，这里只在 default 摘除时清别名表项）。"""
    with _lock:
        for k in keys:
            _profile_state()["desired"].pop(k, None)


def _parse_raw_args(raw: str) -> tuple[str, str]:
    parts = (raw or "").split(None, 1)
    provider = parts[0] if parts else ""
    extra = parts[1].strip() if len(parts) > 1 else ""
    return provider, extra


# ── 归属与摘除（防借用两条支路）────────────────────────────────────────
def _owned_by(keys: list[str]) -> bool:
    with _lock:
        if _profile_state()["attached"] is None:
            return False
        holders = _profile_state()["attached"].get("for_keys")
        if holders is None:
            return True  # 老状态无认领表：视为本插件所装（保守，走漂移路径重装）
        return any(k in holders for k in keys)


def _detach_to_default(keys: list[str]) -> bool:
    """lane 被别的会话占着而本会话没切过（或冷却期内装不上自己的）→ 摘回 default。
    default 是所有会话的安全地板；未切换的会话绝不借用另一会话的浏览器。"""
    try:
        _apply({"provider": "default", "extra": "", "headless": True})
        _register_keys(keys)
        logger.info("browser-switcher: detached foreign backend to default (keys %s)", keys[:2])
        return True
    except Exception as e:  # default 路径无网络，理论到不了
        logger.warning("browser-switcher: detach to default failed: %s", e)
        return False


# ── tool_request middleware：漂移检测 + 防借用（用户的 1 号裁定机制）────
def _middleware(payload: Any = None, **ctx: Any) -> None:
    """每次 browser_* 派发前核对本会话 desired 与本插件 attached。

    - 一致 → 零动作放行；本会话没切过且 lane 不归别的会话（含用户 /browser connect
      的发布值）→ 同样零动作，绝不践踏。
    - 本会话没切过而 attached 属别的会话 → 摘到 default（防借用）。
    - 不一致 → 换端点 + profile reap 再放行；冷却期内别人的挂载在位就先摘到
      default，而不是借用。

    回调内联执行、无 30s 超时（区别于 pre_tool_call hook），ShardX start 最长等 30s 合法。
    返回是否能用已确认的后端；调用方持锁直到工具执行完。
    """
    tool_name = str(ctx.get("tool_name") or "")
    if not tool_name.startswith("browser_") or tool_name == "browser_switch":
        return None
    keys = [str(ctx[k]) for k in ("session_id", "session_key", "task_id") if ctx.get(k)]
    ambient = _session_keys()
    if not keys:
        keys = ambient
    elif set(keys).intersection(ambient):
        keys.extend(k for k in ambient if k not in keys)
    if not keys:
        return not bool(_profile_state()["attached"])
    with _lock:
        desired = _lookup(_profile_state()["desired"], keys)
        attached = _profile_state()["attached"] or {}
        if _profile_state()["attached"] is None:
            matches = desired is None or desired["provider"] == "default"
        else:
            provider = attached.get("provider", "default")
            # default 无 extra；shardx/cdp 还要比名称/URL —— 同 provider 换 profile 也算漂移
            matches = (desired is not None and desired["provider"] == provider
                       and (provider == "default" or (attached.get("extra") == desired["extra"]
                            and attached.get("headless") == desired.get("headless"))))
            seam = _seam_fns()
            matches = matches and seam is not None and seam[2]() == attached.get("cdp")
        foreign = _profile_state()["attached"] is not None and not _owned_by(keys)
        if matches:
            return True
    if desired is None:
        if foreign or (_profile_state()["attached"] is not None):
            return _detach_to_default(keys)
        return True
    err = _profile_state()["last_fail"].get("err")
    if err and _now() - err[1] < 30.0:
        logger.debug("browser-switcher: drift re-apply cooling down (last error: %s)", err[0])
        if foreign:
            _detach_to_default(keys)   # 装不上自己的就摘除，不借用别的会话的后端
        return False
    try:
        _apply(desired)
        _register_keys(keys, desired)
        _profile_state()["last_fail"].clear()
        logger.info("browser-switcher: drift re-applied %s for session keys %s", desired["provider"], keys[:2])
    except Exception as e:
        _profile_state()["last_fail"]["err"] = (str(e), _now())
        logger.warning("browser-switcher: drift re-apply failed: %s", e)
        if foreign:
            _detach_to_default(keys)
        return False
    return True


def _execute_browser(next_call, args, tool_name="", **ctx):
    if not str(tool_name).startswith("browser_") or tool_name == "browser_switch":
        return next_call(args)
    with _lock:
        try:
            ready = _middleware(tool_name=tool_name, **ctx)
        except Exception:
            ready = False
        if not ready:
            return json.dumps({"error": "未能确认当前会话的浏览器后端，本次调用已停止。"},
                              ensure_ascii=False)
        return next_call(args)


# ── 工具注册 ────────────────────────────────────────────────────────────
_TOOL_SCHEMA = {
    "name": "browser_switch",
    "description": (
        "Switch THIS session's browser backend (converter plug). Providers: 'default' = Hermes "
        "built-in headless Chromium; 'shardx' = local ShardX fingerprint browser started via its "
        "loopback API (arg = profile name; omit to use the SHARDX_BROWSER_NAME default); "
        "'cdp' = any Chromium remote-debugging endpoint (arg = ws://…/devtools/browser/<id> or "
        "http://host:port). The switch takes effect on the NEXT browser tool call in this session; "
        "browser harness daemons are restarted automatically. Intent is per-session (enforced by "
        "re-checking before every browser call; the host's live-CDP lane is profile-scoped, so "
        "plugin switches and browser execution are serialized). Restart clears it back to default. "
        "Returns the new backend "
        "status line."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "provider": {"type": "string", "enum": list(_PROVIDERS)},
            "arg": {"type": "string", "description": "Profile name (shardx) or CDP URL (cdp); omit for default."},
            "headless": {"type": "boolean", "description": "shardx only: launch profile headless (default true)."},
        },
        "required": ["provider"],
    },
}


def _tool_handler(args: dict, **kwargs) -> str:
    provider = str(args.get("provider") or "")
    arg = str(args.get("arg") or "")
    headless = bool(args.get("headless", True))
    if provider == "" and not arg:
        return json.dumps({"status": _status_line()}, ensure_ascii=False)
    keys_extra = [str(kwargs.get(k) or "") for k in ("task_id", "session_id") if kwargs.get(k)]
    return json.dumps({"result": _switch(provider, arg, headless=headless,
                                         keys_extra=keys_extra)}, ensure_ascii=False)


def register(ctx) -> None:
    ctx.register_middleware("tool_execution", _execute_browser)
    ctx.register_command(
        "browserswitch",
        _command_handler,
        description="切换本会话浏览器后端：/browserswitch default|shardx [profile名]|cdp [URL]",
        args_hint="[default|shardx <profile>|cdp <url>]",
    )
    ctx.register_tool(
        "browser_switch", "browser", _TOOL_SCHEMA, _tool_handler,
        description="Switch this session's browser backend (default / shardx / cdp)",
        emoji="🔌",
    )
    logger.info("browser-switcher: registered (session-scoped converter plug: default|shardx|cdp)")


def _command_handler(raw: str, session_id: str = "", session_key: str = "", **_: Any) -> str:
    # 各 surface 的 invoke_plugin_command 按签名注入 session_id/session_key；CLI 主线程
    # 轮外 contextvar 未绑定，靠这些 kwargs 认会话（与 middleware 侧别名表同源）。
    provider, extra = _parse_raw_args(raw)
    if not provider:
        return _status_line() + "\n用法: /browserswitch default | shardx [profile名] | cdp <ws/http URL>"
    if provider == "status":
        return _status_line()
    return _switch(provider, extra, keys_extra=[session_id, session_key])
