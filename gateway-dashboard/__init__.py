"""gateway-dashboard —— 单插件一体（宿主半 + 胶水半）。

胶水半：register(ctx) 订阅 pre_gateway_dispatch / on_session_start（VALID_HOOKS 内），
首个事件触发一次 kick——gateway:startup 不在插件白名单（plugins.py:111 实查），懒起是
唯一插件级合法路径，语义=有人用才养进程。
递归防线：spawn 时注入 HERMES_GATEWAY_DASHBOARD_CHILD=1；子进程再跑 register 见标即
return（web_server_dashboard._plugin_host 会惰性 discover_and_load，实查会跑到这里）。
宿主半：dashboard/plugin_api.py 供 /api/plugins/gateway-dashboard/* 挂载接缝 import。

状态文件单写者铁律：本插件只写 <HERMES_HOME>/cache/gateway-dashboard/dashboard_state.json，
绝不与 gateway-ui 共写 <HERMES_HOME>/cache/gateway-ui/state.json —— 那是 gateway-ui 宿主
bus.py 的单写者文件（§5 姊妹契约），dashboard 只消费不写（F22）。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger("gateway-dashboard")

__all__ = ["register"]

_PLUGIN_ID = "gateway-dashboard"
_CHILD_ENV = "HERMES_GATEWAY_DASHBOARD_CHILD"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_DEFAULTS = {"dashboard_port": 9120, "host": "127.0.0.1", "skip_build": True,
             "isolated": True, "open_profile": "", "auto_restart": False}
_HANDSHAKE_TIMEOUT_S = 30.0
_HANDSHAKE_INTERVAL_S = 0.5
# 自己的总线命名空间：<HERMES_HOME>/cache/<_PLUGIN_ID>/（不再硬编码已退役目录名）。
_BUS_ROOT = "cache"
_STATE_FILENAME = "dashboard_state.json"

_kicked = threading.Event()  # 进程内 once-flag（懒起只踢一次）


def _s(ctx, key):
    """settings 读取，缺失键按 _DEFAULTS 补（DIY 规范②逐键语义的读侧等价）。"""
    try:
        val = ctx.get_config(key, None)
        return _DEFAULTS[key] if val is None else val
    except Exception:
        return _DEFAULTS[key]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """3xx 不跟随：响应本身已证明服务器在，跟丢反而误判（F23）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 — urllib 回调签名
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _already_serving(host: str, port: int) -> bool:
    """端口上已有 HTTP 服务 → 该端口上“有东西在应答”。只判存在性，身份由
    _responder_is_hermes 另判（审计2026-11：任何 HTTP 应答 ≠ Hermes，占端口方
    可能是别的服务，单靠本函数复用会把别人的实例当自家）。

    鉴权门开启时根路径回 401/403/302，旧实现要求 HTML 含 __HERMES_SESSION_TOKEN__
    才认，于是探针恒假：每个 gateway 事件都踢一个注定失败的子进程（F23）。
    现在任何 HTTP 状态码（含 401/403/302）都算已在服务；只有连接拒绝/超时/非 HTTP
    应答（URLError 一族）才算没起。

    §5 硬闸前置到探测函数本身：非 loopback 地址一律不发包（假 host 不再漏探测）。
    """
    if host not in _LOOPBACK:  # §5 硬闸：探测前先过本地地址约束，非本地直接 False
        return False
    try:
        with _NO_REDIRECT_OPENER.open(f"http://{host}:{port}/", timeout=2.0):
            return True
    except urllib.error.HTTPError:
        return True  # 401/403/302…：服务器在，只是拒了匿名访问
    except Exception:
        return False  # 连接拒绝/超时/非 HTTP：真的没起


def _responder_is_hermes(host: str, port: int) -> bool:
    """确认端口上的应答者就是 Hermes：GET 宿主已知健康路径 /api/health，核对特征响应。

    宿主实查：/api/health 在 dashboard_auth/public_paths.py 的放行名单里（两道鉴权门
    都放过，匿名可读），应答体由 hermes_cli/web_routers/status.py:get_health 生成，形如
    {"ok": true, "version": ..., "displayVersion": ..., "commit": ..., "auth_required": bool}。
    占端口的别的服务（或更老的无此路由的后端）给不出这个形状。判“确认不了”一律按
    不是 Hermes 处理——宁可不复用、重新拉起，绝不为省事复用不明实例（审计2026-11）。
    """
    if host not in _LOOPBACK:
        return False
    try:
        req = urllib.request.Request(f"http://{host}:{port}/api/health",
                                     headers={"Accept": "application/json"})
        with _NO_REDIRECT_OPENER.open(req, timeout=2.0) as resp:
            if resp.status != 200:
                return False  # 非 200：路由缺失/被拒，拿不到特征响应
            data = json.load(resp)
    except Exception:
        return False
    return (isinstance(data, dict) and data.get("ok") is True
            and isinstance(data.get("version"), str)
            and isinstance(data.get("auth_required"), bool))


def _dashboard_root() -> Path | None:
    try:
        import hermes_cli
        return Path(hermes_cli.__file__).resolve().parent.parent
    except Exception:
        return None


def _web_dist_present(root: Path) -> bool:
    return (root / "hermes_cli" / "web_dist" / "index.html").exists()


def _launch_cmd(settings: dict, root: Path) -> list[str] | None:
    host = str(settings["host"])
    try:
        port = int(settings["dashboard_port"])
    except (TypeError, ValueError):  # 面板可把 int 存成字符串脏值——干净拒启，不抛
        logger.warning("gateway-dashboard: port=%r 非整数，拒绝启动", settings["dashboard_port"])
        return None
    if host not in _LOOPBACK:  # §5 硬闸
        logger.warning("gateway-dashboard: host=%r 非 loopback，拒绝启动（§5）", host)
        return None
    if not isinstance(port, int) or port <= 0 or port > 65535:
        logger.warning("gateway-dashboard: port=%r 非法，拒绝启动", port)
        return None
    if settings["skip_build"] and not _web_dist_present(root):
        logger.error("gateway-dashboard: skip_build=true 但 web_dist/index.html 缺失；"
                     "请先手工构建前端，拒绝启动")
        return None
    # 必须用 console 版 python.exe + CREATE_NO_WINDOW（顶层"拥有"隐藏控制台，venv_sync
    # 重生链的 console 孙进程继承它，不闪窗）。pythonw 是反模式：GUI 进程无控制台，
    # 后代每次 spawn 都自配可见窗口——官方 _subprocess_compat.py:163 明说（bug #54220）。
    exe = str(Path(sys.executable))
    if exe.lower().endswith("pythonw.exe"):
        exe = exe[: -len("pythonw.exe")] + "python.exe"
    cmd = [exe, "-m", "hermes_cli.main", "dashboard",
           "--port", str(port), "--host", host, "--no-open"]
    if settings["skip_build"]:
        cmd.append("--skip-build")
    if settings["isolated"]:
        cmd.append("--isolated")
    prof = str(settings.get("open_profile") or "").strip()
    if prof:
        cmd += ["--open-profile", prof]
    return cmd


def _spawn(cmd: list[str], root: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env[_CHILD_ENV] = "1"  # 递归标记：子进程里再进 register 时见标即退
    kwargs: dict = dict(cwd=str(root), stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    if os.name == "nt":
        try:
            from hermes_cli._subprocess_compat import windows_detach_flags
            kwargs["creationflags"] = windows_detach_flags()
        except Exception:
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(cmd, **kwargs)


def _dashboard_state_path() -> Path:
    """本插件自己的状态文件：<HERMES_HOME>/cache/<_PLUGIN_ID>/dashboard_state.json。"""
    from hermes_cli.config import get_hermes_home
    return Path(get_hermes_home()) / _BUS_ROOT / _PLUGIN_ID / _STATE_FILENAME


def _write_dashboard_url(host: str, port: int) -> None:
    """就绪后回写自己的 dashboard_state.json（单写者；绝不碰 gateway-ui 的 state.json）。"""
    try:
        state = _dashboard_state_path()
        state.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if state.exists():
            try:
                data = json.loads(state.read_text(encoding="utf-8") or "{}")
            except (ValueError, OSError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        data["dashboard_url"] = f"http://{host}:{port}/"
        data["updated_ts"] = time.time()
        tmp = state.with_name(state.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, state)
    except Exception as exc:
        logger.debug("gateway-dashboard: 状态回写跳过: %s", exc)


def _wait_ready(host: str, port: int) -> bool:
    """自起后握手：必须确认应答者是 Hermes 本身（审计2026-11）。若端口被别的服务
    占着，子进程绑不上口即退出，这里只判存在性会把冒名者当成自家就绪证据。"""
    deadline = time.monotonic() + _HANDSHAKE_TIMEOUT_S
    while time.monotonic() < deadline:
        if _responder_is_hermes(host, port):
            return True
        time.sleep(_HANDSHAKE_INTERVAL_S)
    return False


def _monitor(settings: dict, cmd: list[str], root: Path) -> None:
    """auto_restart=true：60s 后探测，两轮不可用补踢一次（一次即止防振荡，§4.2）。"""
    host, port = str(settings["host"]), int(settings["dashboard_port"])
    time.sleep(60.0)
    for _ in range(2):
        if _already_serving(host, port):
            return
        time.sleep(10.0)
    logger.info("gateway-dashboard: auto_restart 补踢一次")
    try:
        _spawn(cmd, root)
    except Exception:
        return
    for _ in range(3):
        time.sleep(10.0)
        if _already_serving(host, port):
            return


def _run(ctx) -> None:
    try:
        settings = {k: _s(ctx, k) for k in _DEFAULTS}
        try:
            settings["dashboard_port"] = int(settings["dashboard_port"])
        except (TypeError, ValueError):
            logger.warning("gateway-dashboard: port=%r 非整数，本次放弃", settings["dashboard_port"])
            return
        host, port = str(settings["host"]), int(settings["dashboard_port"])
        # 审计2026-11：校验前置——§5 loopback 硬闸、端口合法性、web_dist 存在全部经
        # _launch_cmd 在第一次探测之前定稿；脏配置一个包都不发（旧序先探后验，非本地
        # host 会先把探测包发出去）。_already_serving 自身也带闸，双保险。
        root = _dashboard_root()
        if root is None:
            logger.warning("gateway-dashboard: 无法定位项目根，放弃")
            return
        cmd = _launch_cmd(settings, root)
        if cmd is None:
            return
        if _already_serving(host, port):
            # 复用判断必须确认响应者就是 Hermes（审计2026-11）：端口上有 HTTP 应答
            # ≠ 是我们的 dashboard，占端口的可能是别的服务。确认不了就不复用，
            # 宁可重新拉起（撞口则子进程起不来，握手超时清 flag，安全失败）。
            if _responder_is_hermes(host, port):
                logger.info("gateway-dashboard: %s:%s 已有 Hermes 实例，探测复用不双起", host, port)
                _write_dashboard_url(host, port)
                return
            logger.warning("gateway-dashboard: %s:%s 有应答但身份未确认是 Hermes，"
                           "不复用，改自起", host, port)
        proc = _spawn(cmd, root)
        logger.info("gateway-dashboard: 踢起 dashboard 子进程 pid=%s cmd=%s", proc.pid, " ".join(cmd[1:]))
        if _wait_ready(host, port):
            logger.info("gateway-dashboard: 握手成功 http://%s:%s", host, port)
            _write_dashboard_url(host, port)
            if settings["auto_restart"]:
                threading.Thread(target=_monitor, args=(settings, cmd, root),
                                 daemon=True, name="gd-monitor").start()
        else:
            logger.warning("gateway-dashboard: %.0fs 握手超时（清 flag，下个事件可再踢）",
                           _HANDSHAKE_TIMEOUT_S)
            _kicked.clear()
    except Exception as exc:
        logger.warning("gateway-dashboard kick 异常（不影响 Gateway）: %s", exc, exc_info=True)


def _kick_once(ctx) -> None:
    if os.environ.get(_CHILD_ENV):
        return  # 递归防线：我已是 dashboard 子进程，不装胶水
    if _kicked.is_set():
        return
    _kicked.set()
    threading.Thread(target=_run, args=(ctx,), daemon=True,
                     name="gateway-dashboard-spawn").start()


def register(ctx) -> None:
    if os.environ.get(_CHILD_ENV):
        logger.debug("gateway-dashboard: dashboard 子进程内，拒绝加载（递归防线）")
        return
    ctx.register_hook("pre_gateway_dispatch", lambda **kw: _kick_once(ctx))
    ctx.register_hook("on_session_start", lambda **kw: _kick_once(ctx))
    logger.debug("gateway-dashboard: 胶水已就位（懒起：首个 gateway 事件触发）")
