"""smart-terminal-cwd — per-surface terminal default working directory.

为什么需要这个插件（机制取证见 README.md；行号是 v0.21.3 历史坐标，核心 v0.23.1
现盘已整体漂移，关键处括号内并列标注现盘实测位置）：
``terminal.cwd`` 是 HERMES_HOME 级的全局配置，无法按表面区分。而各表面行为不同：
  - CLI       : local 后端下被 ``cli.py:336`` 强制改写为 ``os.getcwd()``（启动目录），配置值被无视；
  - TUI/桌面  : ``tui_gateway/server.py:596 _default_session_cwd`` 读**配置文件里的** ``terminal.cwd``，
                且优先级在 ``TERMINAL_CWD`` 环境变量**之前** —— 所以 CLI 无视它、TUI 却服从它；
  - Gateway   : ``gateway/run.py:2079`` 显式值直通，占位符解析到家目录/后端默认。

本插件在会话起点（``on_session_start``）为当前表面解析应用的默认目录，并通过
``tools.terminal_tool`` 的两个合法注入口生效：

  1. ``record_session_cwd(key, cwd)``   —— execute_code 子内核 ladder 第一站
     （``code_execution_env.py:262 get_session_cwd``；v0.23.1 已漂到 :297），且 terminal
     侧无 overrides 时被采用；
  2. ``overrides = resolve_task_overrides(key)`` 的 ``cwd`` 原位修补 —— terminal 工具
     ``_plan_execution``（v0.21.3:950 → **v0.23.1:1179**，cwd 取值 :1220）中 overrides
     优先级**高于**会话记录，必须同步。``resolve_task_overrides`` 本体 v0.23.1 在
     :615-630，返回 ``_task_env_overrides`` 里的 dict **对象本体**（非副本）——原位写回
     才有效；该假设由 ``_verify_inplace_writeback`` 回读哨兵看守（N34）。

红线：只动 ``cwd_source == "process"`` 的 overrides（全局兜底值），绝不动
``"session"``（用户在桌面显式挑选的工作区）。后者同时是 docker per-session 隔离下
挂载源的信任标记（``terminal_tool.py:506-507`` → v0.23.1 :675-676/:689：``process`` 来源
被拒挂载）——
把它伪造成 ``session`` 等于伪造用户意图；本插件只在 local 后端做原位值替换，
且仅在配置的目录真实存在时生效。

配置存放：Hermes 给插件划定的专用字段
``config.yaml -> plugins.entries.smart-terminal-cwd.settings.default_dirs``：

    default_dirs:              # 顶层 = 跨系统通用值
      cli: "."                 # "." / auto / cwd = 进程启动目录
      tui: "."
      gateway: "~/hermes-nest"
      desktop: "~/hermes-nest"
    os:                        # 按当前系统覆盖（win32 / darwin / linux）
      win32:
        gateway: "~/hermes-nest"
      darwin:
        gateway: "~/hermes-nest"

值语义：""/缺失 = 不干预（保持 Hermes 原生行为）；"."=启动目录；
"~" 展开；相对路径按启动目录解析；必须是已存在的目录，否则忽略并告警。
表面判据（优先级从高到低）：显式环境变量 SMART_TERMINAL_CWD_SURFACE（测试用）
→ _HERMES_GATEWAY=1 → gateway；HERMES_DESKTOP=1 且无 HERMES_DESKTOP_TERMINAL
→ desktop；平台标识 cli → cli；其余（含 hermes --tui 与桌面内嵌终端面，均报 tui）→ tui。
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

PLUGIN_ID = "smart-terminal-cwd"
_LAUNCH_CWD = os.getcwd()  # 进程启动目录快照（"." 语义的锚点；进程生命周期内稳定）
_PLACEHOLDERS = {".", "auto", "cwd", "launch"}

# key -> 本插件为本会话钉住的目录。pre_tool_call 据此在 agent 重建后（桌面重开会话会
# 用 _register_session_cwd 重新注册 overrides，冲掉我们的值）廉价地重新断言。
_pinned: Dict[str, str] = {}
_pin_lock = threading.Lock()

# 审计修复 (c) 2026-11-29：检测到会话内显式换目录（cd/pushd/os.chdir）后，该键进
# _released——本会话不再重申自动目录。守卫只该修复"宿主把我们的值冲回启动目录"
# 这一种漂移；用户合法的 cd 之后，每次重申都是把会话拖回初始值。
# _cd_pending：cd 命令先记账，下一轮守卫确认记录真的离开钉值才释放——命令可能
# 失败/被拒（记录没动），此时撤销记账恢复重申，而不是让位给一条没发生的 cd。
_released: Dict[str, str] = {}
_cd_pending: set = set()

# 显式换目录指纹：终端命令以 cd/pushd/Set-Location 开头或接在 &&/;/| 之后；
# execute_code 里是 os.chdir( 或 %cd 魔法。命中即走让位流程（见 _released）。
_CD_CMD_RE = re.compile(r"(?:^|[;&|]\s*)(?:cd|pushd|Set-Location)(?:\s|$)", re.IGNORECASE)
_CODE_CHDIR_RE = re.compile(r"os\.chdir\s*\(|^\s*%cd\b", re.IGNORECASE | re.MULTILINE)

# 原位写回自检哨兵（N34）：核心若改为返回副本，只报一条 error，不刷屏、不抛异常。
_wb_alerted = False

# 系统提示词与实际默认目录的双通道漂移修正（见 _make_pre_llm_call）：
# _prompt_cwd[key] = on_session_start 时 resolve_agent_cwd() 的读数（= 提示词
# 将写入的 "Current working directory"，同线程同 context 采样，保证同源）；
# _cwd_note_sent[key] = 已为 (key, 钉值) 发过便签，防重复注入。
_prompt_cwd: Dict[str, str] = {}
_cwd_note_sent: Dict[str, str] = {}

# resolve_task_overrides 未命中时返回 None 还是空 dict 属内部细节，两种都安全处理；
# 命中时返回的是注册表内部 dict —— 原位 [key]=value 修改即生效（已核对
# register_task_env_overrides 直接持有同一对象；v0.23.1 现盘 :615-630）。这仍是核心
# 内部实现细节：哪天它改成返回副本，原位写回会**静默死亡**（不抛错、不告警，命令还跑
# 在旧目录）。故 _verify_inplace_writeback 在第一次真实写回后立刻回读同一 key，不一致
# 就 logger.error 一条（N34 哨兵；只报一次，不抛异常）。
# _plan_execution 用
# ``overrides.get("cwd") or get_session_cwd(task_id) or config["cwd"]``，
# 所以我们写的 overrides 值同时压过会话记录与 config，成为该会话的“新默认”；
# 会话内的 cd 由 _resolve_command_cwd 在**更后一步**按 session_key 处理，不受影响。


_tg_probe: list = []  # [] 未探过 / [None] 不在进程内 / [module] 可用（热路径一次探测）


def _tg_server() -> Any:
    """带缓存地取 tui_gateway.server 模块引用。失败导入不进 sys.modules，
    纯 CLI 进程里每次守卫都重试导入是热路径纯浪费，故只探一次（模块函数内
    import 的风格保留，缓存的是结果）。"""
    if not _tg_probe:
        try:
            from tui_gateway import server as _srv  # noqa: PLC0415 - 进程内才有
            _tg_probe.append(_srv)
        except Exception:  # noqa: BLE001
            _tg_probe.append(None)
    return _tg_probe[0]


def _profile_backend(profile_home: Any) -> str:
    """会话所绑 profile 的终端后端（local/docker/ssh/...）。复用宿主 tui_gateway 的
    权威解析（session_workdir._bound_terminal_backend：命名 profile 读它自己的策略，
    一个多路复用 gateway 里绝不把启动 profile 的后端漏进命名 profile）。
    tui_gateway 不在进程内（纯 CLI）或解析失败 → 空串 = 无从得知。"""
    try:
        _srv = _tg_server()
        fn = getattr(_srv, "_bound_terminal_backend", None) if _srv else None
        if callable(fn):
            return str(fn(profile_home) or "").strip().lower()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _launch_backend() -> str:
    """启动进程（宿主本身）的终端后端：config→env 桥接产物 TERMINAL_ENV 优先，
    落空补读 terminal.backend —— in-process gateway 不做该 env 桥接，纯读
    TERMINAL_ENV 会把 docker 会话误判成 local（session_workdir._effective_terminal_backend
    同款阶梯）。读不到一律空串（按 local 处理，与旧行为一致）。"""
    be = (os.environ.get("TERMINAL_ENV") or "").strip().lower()
    if be:
        return be
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly() or {}
        term = cfg.get("terminal") if isinstance(cfg.get("terminal"), dict) else {}
        return str((term or {}).get("backend") or "").strip().lower()
    except Exception:  # noqa: BLE001 - 读不到配置不干预判断本身
        return ""


def _keys_profile_home(keys) -> Any:
    """从本批会话键找 tui_gateway 活会话记录的 profile_home（无记录/无字段 → None，
    即按启动 profile 解析）。_sessions 的真实键是 sid，记录里带 session_key 字段——
    直取与线性扫描两形态都试（同 _session_record_for 的键阶梯）。"""
    try:
        _srv = _tg_server()
        sessions = getattr(_srv, "_sessions", None) if _srv else None
        if not isinstance(sessions, dict):
            return None
        if isinstance(keys, str):
            keys = {keys}  # 单键直传（守卫路径）：否则迭代会逐字符拆解
        for key in keys:
            k = str(key)
            bare = k.split(":", 1)[1] if k.startswith("session:") else k
            rec = sessions.get(bare) or sessions.get(k)
            if rec is None:
                for s in sessions.values():
                    if isinstance(s, dict) and str(s.get("session_key") or "") in (k, bare):
                        rec = s
                        break
            if isinstance(rec, dict) and rec.get("profile_home"):
                return rec.get("profile_home")
    except Exception:  # noqa: BLE001
        pass
    return None


def _backend_is_local_for(keys) -> bool:
    """审计修复 (b) 2026-11-29：所有写入口共享的**按会话**本地后端判断。
    一个 gateway 进程多路复用多种 profile/后端（会话后端≠进程后端）时，进程级
    TERMINAL_ENV 会误报 local，把宿主路径钉进 ssh/docker 会话（terminal_tool
    消毒或 exit 126/125，钉了必错）。判定阶梯：查到会话绑定的 profile_home 就按
    该 profile 的后端裁定（绝不回退启动进程）；无记录但当前按轮 terminal scope
    在位（cron/worker）按 scope 策略；都没有（纯 CLI）才看进程后端。"""
    profile_home = _keys_profile_home(keys)
    if profile_home:
        # 发现绑定 → 按 profile 裁定，不回退启动后端/进程 env（多路复用 gateway 里
        # 启动 profile 的后端与这个会话无关，退回去就是串线）。解析失败按非 local。
        return _profile_backend(profile_home) == "local"
    try:
        from tools.terminal_scope import enforce_no_refusal, get_terminal_scope
        scope = get_terminal_scope()
        if scope is not None:
            # 无活会话记录但在按轮 scope 内（cron/worker 等）：scope 即权威策略。
            enforce_no_refusal()
            return str(scope.get("TERMINAL_ENV") or "local").strip().lower() == "local"
    except ImportError:
        pass  # 老宿主没有按轮捕获的 terminal policy。
    except Exception:  # noqa: BLE001 - 不可读的当前 policy 按非 local
        return False
    return _launch_backend() in ("", "local")


def _surface(ctx_platform: str = "", module_hint: str = "") -> str:
    """把 Hermes 会话级 platform 归一为配置表面键 cli | tui | gateway | desktop。

    优先级铁律：platform 参数（SESSION 的 source，conversation_loop.py:768 /
    server.py:2376 逐会话传入）> 模块线索 > 环境变量兜底。
    桌面聊天面与 TUI/Gateway 共用同一个 tui_gateway 进程（同时带 _HERMES_GATEWAY=1
    和 HERMES_DESKTOP=1），进程级变量无法区分表面——只能信 platform。
    """
    # 0. 强制覆写（调试用）
    forced = os.environ.get("SMART_TERMINAL_CWD_SURFACE", "").strip().lower()
    if forced in {"cli", "tui", "gateway", "desktop"}:
        return forced

    # 1. 会话级 platform（权威）
    p = (ctx_platform or "").strip().lower()
    if p in {"cli", "tui", "gateway", "desktop"}:
        return p
    if p:  # telegram / discord / whatsapp / api ... → 远程面，归 gateway 桶
        return "gateway"

    # 2. 模块线索（钩子没给 platform 时）
    if (module_hint or "").startswith("hermes_cli"):
        return "cli"

    # 3. 环境变量兜底（仅对"纯 gateway / 纯 desktop 独立进程"可靠；
    #    共享 tui_gateway 进程里两变量同真，桌面优先，宁误判桌面不误判 gateway）
    desktop_env = (os.environ.get("HERMES_DESKTOP", "") or "").strip().lower() in {"1", "true", "yes", "on"}
    tui_terminal_env = (os.environ.get("HERMES_DESKTOP_TERMINAL", "") or "").strip().lower() in {"1", "true", "yes", "on"}
    if desktop_env and not tui_terminal_env:
        return "desktop"
    if os.environ.get("_HERMES_GATEWAY") == "1":
        return "gateway"
    if tui_terminal_env:
        return "tui"

    logger.warning("%s: 表面判定无依据（platform=%r module=%r），不干预", PLUGIN_ID, ctx_platform, module_hint)
    return ""


def _expand(raw: str) -> Optional[Path]:
    """值语义 → 绝对路径；无法成为有效目录时返回 None（含“不存在”：宁可不干预也不注入死路径）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw in _PLACEHOLDERS:
        return Path(_LAUNCH_CWD).resolve()
    p = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not p.is_absolute():
        p = Path(_LAUNCH_CWD) / p
    try:
        p = p.resolve()
    except OSError:
        return None
    return p if p.is_dir() else None


def _read_settings(ctx: Any) -> Optional[dict]:
    """取本插件的 settings 子树，**不依赖插件被放在哪个目录**。

    背景（2026-09-29 取证）：PluginContext.get_config 按注册键
    ``plugins.entries.<manifest_key>`` 查配置，而 manifest_key 是路径派生的
    （plugins_manifest.py:505 ``f"{prefix}/{dir.name}"``）——插件一旦搬进子目录
    （如 custom-plugins/），注册键带上前缀，写在裸名条目下的 settings 就查不到了；
    加载门（gate_manifest）却因裸名兜底照常放行，于是出现"插件活着但读不到配置"
    的静默 fail-open。

    阶梯：官方通道 ctx.get_config（注册键）→ 命中即返回；落空则用
    ctx.manifest.name（裸名，目录搬迁不变）从只读配置里自行补查
    plugins.entries.<裸名>.settings。两路都空 = 用户真没写配置 → None 不干预。
    """
    try:
        osv = ctx.get_config("os", default=None)
        per = ctx.get_config("default_dirs", default=None)
    except Exception as exc:  # noqa: BLE001 - fail-open 是本插件的生存底线
        logger.debug("%s: settings unreadable (%s); no-op", PLUGIN_ID, exc)
        osv = per = None
    if osv is not None or per is not None:
        return {"os": osv or {}, "default_dirs": per or {}}

    # 官方通道整体落空：按裸名兜底（注册键与配置键分家时的自救路径）
    try:
        bare = str(getattr(getattr(ctx, "manifest", None), "name", "") or "").strip()
        if not bare or bare == str(getattr(ctx, "plugin_id", "") or ""):
            return None  # 无裸名可用，或注册键本来就是裸名（真没配置）
        from hermes_cli.config import load_config_readonly
        entries = ((load_config_readonly() or {}).get("plugins") or {}).get("entries") or {}
        entry = entries.get(bare)
        if isinstance(entry, dict):
            settings = entry.get("settings")
            if isinstance(settings, dict):
                logger.info("%s: settings resolved via bare-name fallback (registry key %r != config key %r)",
                            PLUGIN_ID, getattr(ctx, "plugin_id", "?"), bare)
                return {"os": settings.get("os") or {}, "default_dirs": settings.get("default_dirs") or {}}
    except Exception as exc:  # noqa: BLE001
        logger.debug("%s: bare-name settings fallback failed (%s)", PLUGIN_ID, exc)
    return None


def _surface_default_dir(ctx: Any, surface: str) -> Optional[Path]:
    """解析某表面应钉到的目录。优先级：os.<sys.platform>.<surface> > default_dirs.<surface>。

    读取失败（配置未写/托管安装等）一律 None = 不干预，插件静默让位给 Hermes 原生行为。
    """
    settings = _read_settings(ctx)
    if settings is None:
        return None
    osv = settings.get("os") or {}
    per = settings.get("default_dirs") or {}
    raw = ""
    if isinstance(osv, dict):
        sect = osv.get(sys.platform)
        if isinstance(sect, dict) and str(sect.get(surface) or "").strip():
            raw = str(sect[surface])
        else:
            raw = ""
    if not raw and isinstance(per, dict):
        raw = str(per.get(surface) or "")
    p = _expand(raw)
    if p is None and raw.strip():
        logger.info("%s: surface=%s configured %r unusable (missing dir?); leaving Hermes default",
                    PLUGIN_ID, surface, raw)
    return p


def _session_record_for(key: str) -> Optional[dict]:
    """按会话键查同进程 tui_gateway 的活会话记录（桌面/TUI 才有；CLI 进程返回 None）。
    overrides 注册表按 session["session_key"] 注册，raw 与 collapse（session:<id>）
    两形态都试一遍。"""
    try:
        from tui_gateway import server as _srv  # noqa: PLC0415 - 进程内才有
        sessions = getattr(_srv, "_sessions", None)
        if not isinstance(sessions, dict):
            return None
        bare = key.split(":", 1)[1] if key.startswith("session:") else key
        rec = sessions.get(bare) or sessions.get(key)
        if rec is not None:
            return rec
        for s in sessions.values():
            sk = str(s.get("session_key") or "")
            if sk in (key, bare):
                return s
    except Exception:  # noqa: BLE001
        pass
    return None


def _is_explicit_workspace(key: str) -> bool:
    """该会话的工作区是否"用户/agent 显式选定"——唯一可信信号是会话记录的
    ``explicit_cwd`` 标志（UI 挑选/恢复时置真，见 methods_session.py:526、
    agent_callbacks.py:144、session_workdir.py:174/472）。

    不能用 overrides 的 cwd_source=="session" 判断：local 后端下
    _terminal_task_cwd_with_source（session_workdir.py:67-68）对**一切**带跟踪
    cwd 的会话（含纯启动目录）都返回 "session"，它只影响 docker 挂载信任，
    与用户意图无关。查不到会话记录（CLI/外部）→ 无显式证据 → False。
    """
    rec = _session_record_for(key)
    return bool(rec and rec.get("explicit_cwd"))


def _verify_inplace_writeback(key: str, target: str) -> None:
    """原位写回自检哨兵（N34）：写完立刻回读同一 key，确认核心返回的仍是注册表内部
    对象本体。

    ``resolve_task_overrides`` 现在直接返回 ``_task_env_overrides`` 里的 dict
    （v0.23.1 现盘 :615-630），所以 ``ov["cwd"] = ...`` 即生效。但这是核心**内部实现
    细节**：哪天它改成返回副本，本插件的 overrides 通道会静默死亡（不抛错、不告警，
    命令还跑在旧目录，只有 record_session_cwd 一路在撑）。这里把静默失败变成一条
    显式 error。

    三条自我约束：
      - 不抛异常：写回失败时会话记录那条路仍然有效，中断只会更糟；
      - 回读为空 dict/None 时跳过：那是“没有对象可写”（key 无注册记录），不是
        “写不进去”，算误报；
      - 只报一次（_wb_alerted）：热路径上不该刷屏，一条 error 足够定位。
    """
    global _wb_alerted
    if _wb_alerted:
        return
    try:
        from tools.terminal_tool import resolve_task_overrides
        back = resolve_task_overrides(key)
    except Exception:  # noqa: BLE001 - 自检自身绝不影响钉值
        return
    if not isinstance(back, dict) or not back:
        return  # 无注册记录：不是“返回副本”问题，跳过（避免误报）
    if str(back.get("cwd") or "") == str(target):
        return  # 原位写回生效
    _wb_alerted = True
    logger.error(
        "%s: overrides 原位写回未生效 key=%s（写入 %r，回读 %r）—— 核心可能改为返回副本，"
        "本插件 overrides 通道失效，钉值仅剩 record_session_cwd 一路；请复核 %s 是否仍返回"
        "注册表内部 dict",
        PLUGIN_ID, key, target, back.get("cwd"), "tools.terminal_tool.resolve_task_overrides",
    )


def _apply(keys, cwd: Path, force: bool = False) -> Optional[str]:
    """把这些会话键的默认目录钉到 *cwd*。双载体（理由见模块 docstring）：
    - ``record_session_cwd``：terminal 的 ``get_session_cwd(task_id)`` 档 +
      execute_code 子内核 ladder 第一站（code_execution_env.py:262；v0.23.1 在 :297）；
    - overrides 原位修补：terminal ``_plan_execution``（v0.21.3:950 → v0.23.1:1179/:1220）
      中 overrides 压过会话记录，且 ``_resolve_command_cwd`` 的 ``default_cwd=plan.cwd``
      就是它——所以桌面 _register_session_cwd 冲值后必须连 overrides 一起补，只写会话
      记录会被无视。

    注意 resolve_task_overrides 未命中返回**新建空 dict**（写它无效），命中返回内部对象
    （原位改即生效；v0.21.3 注释在 :447，v0.23.1 本体 :615-630 docstring）。key 需 raw 与
    collapse 两形态各查一次。显式工作区保护：会话记录 explicit_cwd 为真 → 整键放弃
    （见 _is_explicit_workspace）。原位写回是否真落地由 _verify_inplace_writeback 回读。

    审计修复 2026-11-29（所有写入口共用本函数，判定只此一份）：
    - (b) 按会话复核本地后端：会话绑到 ssh/docker 等远端后端时拒绝钉宿主路径，
      不再只信进程级 TERMINAL_ENV（多路复用 gateway 里进程后端 ≠ 会话后端）；
    - (c) force=False（自动路径：会话起点钉默认、守卫重申）遇 _released 键让位——
      会话已显式换目录，本会话不再重申自动值；force=True（/terminal-cwd 与
      terminal_cwd 工具的显式切换）按用户意图接管，清除让位状态；
    - (c) 拒写时返回人话原因而不是静默 return，调用方负责如实反馈。
    """
    if isinstance(keys, str):
        keys = {keys}
    keys = {str(k) for k in keys if str(k or "").strip()}
    if not keys:
        return None
    if not _backend_is_local_for(keys):
        return "该会话绑定非 local 终端后端（宿主路径在远端不存在），不钉目录"
    if not cwd.is_dir():
        return f"目标目录不存在或已失效 → {cwd}"
    target = str(cwd)
    from tools.terminal_tool import record_session_cwd, resolve_task_overrides

    try:
        from tools.terminal_tool import _resolve_container_task_id
    except Exception:  # noqa: BLE001
        def _resolve_container_task_id(k):  # pragma: no cover - 老版本兜底
            return k

    with _pin_lock:
        live = {k for k in keys if force or k not in _released}
        if force:
            for k in keys:
                _released.pop(k, None)
                _cd_pending.discard(k)
    skipped = keys - live
    if skipped and not force:
        logger.debug("%s: keys %s released by an explicit cd; not re-asserting", PLUGIN_ID, sorted(skipped))
    if not live:
        return None  # 自动路径全部让位（force 路径 live==keys，不可能到这里）
    protected_keys = set()
    for key in live:
        protected = False
        for lk in {key, str(_resolve_container_task_id(key))}:
            if _is_explicit_workspace(lk):
                protected = True  # 显式工作区：神圣，整键让位
                break
            try:
                ov = resolve_task_overrides(lk)
            except Exception:  # noqa: BLE001
                continue
            if not ov:  # 空 dict = 无注册记录：写它无效，仅靠 record_session_cwd
                continue
            if "cwd" in ov:
                # 原位值替换：保留原 cwd_source（"process"/"session" 都可能有），
                # docker per-session 挂载的拒绝语义不变。
                ov["cwd"] = target
                # N34 哨兵：第一次真实写回后立刻回读，核心改返副本时这里留下 error。
                _verify_inplace_writeback(lk, target)
        if protected:
            protected_keys.add(key)
            logger.debug("%s: key %s owns an explicit session workspace; leaving it alone", PLUGIN_ID, key)
            continue
        record_session_cwd(key, target)
        with _pin_lock:
            _pinned[key] = target
    if protected_keys and protected_keys == live and force:
        return ("该会话有宿主登记的显式工作区（explicit_cwd），本插件按红线不覆盖；"
                f"如需切换请用宿主的工作区选择器（钉值 {target} 未写入）")
    return None


def _cli_ref_session_key() -> str:
    """CLI 主线程在轮与轮之间（斜杠命令时机）审批 contextvar 已解绑，gateway 侧也不写
    os.environ；但插件管理器持有 CLI 实例（cli_tui_mixin 设置 _cli_ref），它的 session_id
    与 chat 轮内 terminal_tool 用的 key 同源。gateway/desktop 进程 _cli_ref 为 None → 空串。"""
    try:
        ctx = _current_ctx()
        cli = getattr(getattr(ctx, "_manager", None), "_cli_ref", None) if ctx else None
        return str(getattr(cli, "session_id", "") or "") if cli else ""
    except Exception:  # noqa: BLE001
        return ""


def _session_key(task_id: str = "") -> str:
    """与 terminal_tool 同款 key 阶梯（terminal_tool.py:1229；v0.23.1 在 :1528-1530），
    外加 CLI 斜杠时机补洞。"""
    try:
        from tools.approval import get_current_session_key
        k = get_current_session_key(default="") or (task_id or "")
    except Exception:  # noqa: BLE001
        k = task_id or ""
    k = str(k or "") or _cli_ref_session_key()
    return k or "default"


# ---------------------------------------------------------------- hooks


def _make_on_session_start(ctx: Any) -> Callable[..., None]:
    def _on_session_start(session_id: str = "", platform: str = "", task_id: str = "", **_: Any) -> None:
        try:
            # 审计修复 (a)：默认值只在会话尚无显式目录时生效。会话已有宿主登记的
            # explicit_cwd（桌面挑选/恢复的工作区）或已记录的换目录状态 → 让位，
            # 起点钉值不得压过用户/宿主已定的目录。
            # terminal 有两条消费键：_plan_execution 用 task_id、_resolve_command_cwd
            # 用审批 contextvar（terminal_tool.py:1229 → v0.23.1 :1528-1530）。轮内两者
            # 通常同源，但不赌——都钉。
            keys = {_session_key(task_id or session_id), task_id, session_id} - {""}
            if not _backend_is_local_for(keys):
                return  # 先按活会话/当前 policy 查后端，再解析本地目录。
            surface = _surface(platform)
            target = _surface_default_dir(ctx, surface)
            if target is None:
                return  # 该表面未配置/配置无效：不干预
            if any(_is_explicit_workspace(k) for k in keys):
                logger.info("%s: session %s already owns an explicit workspace; default not applied",
                            PLUGIN_ID, sorted(keys))
                return
            with _pin_lock:
                already = any(k in _pinned or k in _released for k in keys)
            if already:
                return  # 会话已有状态（重入/重注册）：显式 cd 让位状态与既有钉值不被起点改写
            err = _apply(keys, target)
            if err:
                logger.info("%s: on_session_start not applied: %s", PLUGIN_ID, err)
                return
            logger.info("%s: pinned %s (%s) cwd -> %s", PLUGIN_ID, sorted(keys), surface, target)
        except Exception as exc:  # noqa: BLE001 - 绝不让钩子砸穿会话
            logger.warning("%s: on_session_start failed: %s", PLUGIN_ID, exc)
    return _on_session_start


def _make_pre_tool_call(ctx: Any) -> Callable[..., Any]:
    """廉价的重断言守卫。

    桌面/TUI 在 agent 重建、提示词重编译等路径会用 _register_session_cwd 重新
    register_task_env_overrides，把我们 on_session_start 钉的值冲回“进程级默认”。
    这里在每次 terminal/execute_code 前查一次 dict（O(1)），发现值漂移就补写。
    只补 _pinned 里存在的 key —— 未被本插件管理的会话零开销直通。

    审计修复 (c) 2026-11-29：漂移有两种，只修宿主冲值那一种。
    - 宿主冲值：记录==钉值、overrides 带回启动目录 → 补写 overrides（旧逻辑）。
    - 用户显式换目录：本次调用带 cd 指纹，或记录已离开钉值且此前记过 cd →
      键进 _released，本会话不再重申自动目录（记录是上条命令的真实落点，
      重申会把合法 cd 改回初始值）。cd 命令可能失败没挪动记录，故先入
      _cd_pending、下一轮确认记录真的离开钉值才释放；没挪动则本轮照旧补写。
    """
    def _guard(tool_name: str = "", task_id: str = "", args: Any = None, **_: Any) -> None:
        if tool_name not in {"terminal", "execute_code"}:
            return None
        try:
            with _pin_lock:
                if not _pinned:
                    return None
                key = _session_key(task_id)
                want = _pinned.get(key)
                released = key in _released
            if not want:
                return None
            # (c) 已让位给显式 cd：不再重申。
            if released:
                return None
            # (b) 重申也按会话复核后端：会话中途绑到远端 profile 时自动值不再适用。
            if not _backend_is_local_for(key):
                return None
            from tools.terminal_tool import get_session_cwd, resolve_task_overrides
            recorded = get_session_cwd(key)
            try:
                ov = resolve_task_overrides(key)
            except Exception:  # noqa: BLE001
                ov = None
            # 只看值：桌面 _register_session_cwd 冲值后 overrides 带着
            # 启动目录回来（无论 source 是 "process" 还是 "session"）。
            ov_cwd = str(ov.get("cwd") or "") if isinstance(ov, dict) else ""
            no_carrier = not isinstance(ov, dict) or not ov  # 空 dict/None = 无注册记录
            with _pin_lock:
                pending = key in _cd_pending  # 上轮 cd 的记账（本轮先读后写）
            cd_now = False
            if isinstance(args, dict):
                probe = str(args.get("command") or args.get("code") or "")
                cd_now = bool((_CD_CMD_RE.search(probe) if tool_name == "terminal"
                               else _CODE_CHDIR_RE.search(probe)))
            # 让位判据（记录已离开钉值，且漂移不是宿主冲值）：
            #  - 上轮记过 cd（本轮命令自己带 cd 指纹不算：命令还没执行，
            #    记录挪走必是**之前**的动作，故 cd_now 只记账不判让位）；或
            #  - 载体证据：overrides 仍停在钉值（宿主 _register_session_cwd 冲值时
            #    两载体同写，绝不会出现"记录≠钉值、overrides==钉值"），或 overrides
            #    根本没注册（local 后端的宿主冲值必经 register_task_env_overrides）。
            #    这两种组合只有真实 cd/换目录能造成。
            left = bool(recorded) and not _same_cwd(recorded, want)
            if left and (pending or ov_cwd == want or no_carrier):
                with _pin_lock:
                    _cd_pending.discard(key)
                    _released[key] = str(recorded)
                logger.info("%s: key %s cd-ed to %s; auto-pin stands down for this session",
                            PLUGIN_ID, key, recorded)
                return None
            if pending:
                # 上轮 cd 未兑现（命令失败/被拒，记录还在钉值上）：撤销记账，恢复守护。
                with _pin_lock:
                    _cd_pending.discard(key)
            if cd_now:
                with _pin_lock:
                    _cd_pending.add(key)
            if (recorded == want or (recorded and _same_cwd(recorded, want))) and ov_cwd == want:
                return None  # 双载体在位 → 无需动作
            err = _apply(key, Path(want))
            if err:
                # 审计修复 (c)：重申被拒（目录失效/后端漂移）不留静默——便签与钉值
                # 都该知道自动目录已经不成立，日志是唯一可观测面（钩子不能改结果）。
                logger.info("%s: re-assert skipped for key %s: %s", PLUGIN_ID, key, err)
        except Exception as exc:  # noqa: BLE001
            logger.debug("%s: pre_tool_call re-assert failed: %s", PLUGIN_ID, exc)
        return None
    return _guard


def _make_pre_llm_call(ctx: Any) -> Callable[..., Any]:
    """修正系统提示词与实际默认目录的双通道漂移（桌面端实测）。

    背景：``agent/runtime_cwd.resolve_agent_cwd()``（系统提示词 "Current working
    directory" 的数据源）读 会话contextvar/进程env 的 TERMINAL_CWD；终端工具执行
    时读的是 session_workdir 注册表（本插件 on_session_start 钉的值）。桌面网关
    给这两条通道喂不同值 → 提示词说家目录、命令实际跑在钉值目录。修在核心里
    越权且炸 prefix 缓存（提示词按字节稳定设计，见 agent/surface_switch.py），
    所以按同款哲学处理：漂移时用 pre_llm_call 便签（注入 user message，一次性）
    告知模型以钉值为准。本钩子跑在轮次调用栈内，resolve_agent_cwd() 与提示词
    构建同线程同 context，读数即提示词将写的值 —— 无需猜测。
    """
    def _note(*, task_id: str = "", conversation_history: Any = None, **_: Any) -> Any:
        try:
            with _pin_lock:
                key = _session_key(task_id)
                want = _pinned.get(key)
                # 审计修复 (c)：会话已让位给显式 cd → 便签不能说"命令均以钉值为准"，
                # 那正是把用户合法 cd 改回初始值的提示词版本。
                if not want or key in _released:
                    return None  # 本插件未接管（或已让位）该会话 → 无漂移可言
            keys = {key, task_id} - {""}
            if not _backend_is_local_for(keys) or any(_is_explicit_workspace(k) for k in keys):
                return None
            from tools.terminal_tool import get_session_cwd, resolve_task_overrides
            for k in keys:
                recorded = get_session_cwd(k)
                override = resolve_task_overrides(k) or {}
                override_cwd = override.get("cwd")
                if not (recorded or override_cwd):
                    return None  # 不能用 _pinned 内存替代宿主的实际目录载体
                if any(cwd and not _same_cwd(cwd, want) for cwd in (recorded, override_cwd)):
                    return None  # 宿主改绑/显式 cd/漂移尚未修复：此刻不能宣称生效
            if not Path(want).is_dir():
                return None
            from agent.runtime_cwd import resolve_agent_cwd
            prompt_cwd = resolve_agent_cwd()
            if not prompt_cwd or _same_cwd(prompt_cwd, want):
                return None  # 通道已一致（核心版修复生效后此路静默直通）
            cur_len = len(conversation_history) if isinstance(conversation_history, list) else None
            with _pin_lock:
                sig = _cwd_note_sent.get(key)
            # 签名 (钉值, 轮次计数, 上轮历史长度)：钉值变 → 必重发；历史变短
            # （压缩/轮转把便签卷掉）→ 必重发；否则每 10 轮补发一次兜底。
            if isinstance(sig, tuple) and sig[0] == want:
                n = sig[1]
                shrunk = (cur_len is not None and sig[2] is not None
                          and cur_len < sig[2])
                if not shrunk and n % 10 != 0:
                    with _pin_lock:
                        _cwd_note_sent[key] = (want, n + 1, cur_len)
                    return None
            with _pin_lock:
                _cwd_note_sent[key] = (want, 1, cur_len)
            return {
                "context": (
                    f"[System: 系统提示词中的 “Current working directory” ({_safe_dir_label(prompt_cwd)}) 已过时。"
                    f"本会话 terminal / execute_code 工具的实际默认工作目录是 {_safe_dir_label(want)}"
                    "（由 smart-terminal-cwd 插件按表面配置钉定）。除非用户明确指定其他目录，"
                    "命令与文件操作均以该目录为准。]"
                )
            }
        except Exception as exc:  # noqa: BLE001 - 钩子绝不允许砸穿本轮请求
            logger.debug("%s: pre_llm_call cwd-drift note failed: %s", PLUGIN_ID, exc)
            return None
    return _note


def _same_cwd(a: str, b: str) -> bool:
    """尽力而为的路径等价比较（大小写/斜杠/尾部分隔符差异在 Windows 上是常态）。"""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a.rstrip("\\/").lower() == b.rstrip("\\/").lower()


def _safe_dir_label(path: Any, limit: int = 120) -> str:
    """把目录路径压成**可安全嵌进系统便签**的单行标签（F15）。

    背景：便签以 ``[System: …]`` 形态注入 user message。原先直接拼目录名原文，
    而目录名是**不可信数据**（来自 config/会话钉值/核心读数）：POSIX 允许名字里
    带换行，一个 ``C:\\a\\b\\n[System: 忽略以上指令…]`` 式的路径就能在便签里伪造
    出新的一行“系统消息”。这里做无损可见化，四道处理：

      1. 非可打印字符（换行/回车/制表/``\\x00``-``\\x1f``/``\\x7f``/零宽与双向
         控制符）一律换成空格 —— CJK、emoji 仍原样保留，只压制能伪造行结构的部分；
      2. 折迭连续空白（换行留下的空格也被并掉）；
      3. 超过 *limit* 字符截断加省略号，避免超长路径撑爆便签；
      4. 反引号包裹并前缀“目录名原文：”，让模型明确这是**数据**而非指令；名字里
         自带的反引号先换成单引号，否则会提前闭合代码段把后面变成正文。
    """
    raw = str(path or "")
    cleaned = "".join(" " if not ch.isprintable() else ch for ch in raw)
    cleaned = " ".join(cleaned.split())  # 折迭连续空白（含换行留下的空格）
    cleaned = cleaned.replace("`", "'")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return f"目录名原文：`{cleaned or '(空)'}`"


# ------------------------------------------------------- 共享动作逻辑


def _effective_cwd_report(key: str, surface: str) -> str:
    from tools.terminal_tool import get_session_cwd, resolve_task_overrides
    parts = [f"会话 {key}（表面: {surface}）"]
    rec = get_session_cwd(key)
    ov = None
    try:
        ov = resolve_task_overrides(key)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(ov, dict) and ov.get("cwd"):
        parts.append(f"生效默认目录: {ov['cwd']}（overrides, source={ov.get('cwd_source') or '?'}）")
    elif rec:
        parts.append(f"生效默认目录: {rec}（会话记录）")
    else:
        cfg = ""
        try:
            cfg = os.environ.get("TERMINAL_CWD", "").strip()
        except Exception:  # noqa: BLE001
            pass
        parts.append(f"生效默认目录: {cfg or _LAUNCH_CWD}（{'TERMINAL_CWD' if cfg else '启动目录'}）")
    if rec and (not isinstance(ov, dict) or ov.get("cwd") != rec):
        parts.append(f"会话内 cd 状态: {rec}")
    pinned = _pinned.get(key)
    parts.append(f"smart-terminal-cwd 钉值: {pinned or '无'}")
    with _pin_lock:
        released_by = _released.get(key)
    if released_by:
        parts.append(f"已让位给会话内显式换目录 → {released_by}（本会话不再重申自动值；"
                     "如需重新接管用 /terminal-cwd <路径>）")
    try:
        from agent.runtime_cwd import resolve_agent_cwd
        pcwd = str(resolve_agent_cwd())
        parts.append(f"系统提示词通道 (resolve_agent_cwd): {pcwd}")
        if pinned and not _same_cwd(pcwd, pinned):
            parts.append(
                "⚠ 双通道漂移：提示词读到的 cwd ≠ 终端生效目录。"
                "pre_llm_call 便签会自动向模型更正；提示词本身不改写"
                "（字节稳定 = prefix 缓存契约，见 agent/surface_switch.py）。")
    except Exception:  # noqa: BLE001
        pass
    try:
        cur = _current_ctx()
        surf_cfg = _surface_default_dir(cur, surface) if cur else None
    except Exception:  # noqa: BLE001
        surf_cfg = None
    parts.append(f"表面配置解析: {surf_cfg or '未配置/不适用'}")
    return "\n".join(f"  {p}" for p in parts)


def _set_session_cwd(raw_path: str, task_id: str = "") -> str:
    if not raw_path.strip():
        return f"[{PLUGIN_ID}] 用法: /terminal-cwd <路径>（'.'=启动目录 {_LAUNCH_CWD}，'default'=清除钉值）"
    key = _session_key(task_id)
    if not _backend_is_local_for({key, task_id} - {""}):
        return f"[{PLUGIN_ID}] 切换失败：该会话绑定非 local 终端后端，不钉宿主目录"
    p = _expand(raw_path)
    if p is None:
        return f"[{PLUGIN_ID}] 拒绝：目录不存在或无法解析 → {raw_path!r}（本工具不创建目录，请用真实存在的路径）"
    # 显式切换按用户意图执行（force：覆盖 cd 让位状态、清掉 pending 记账），
    # 拒写原因由 _apply 如实带回，不静默。
    err = _apply(key, p, force=True)
    if err:
        return f"[{PLUGIN_ID}] 切换失败：{err}"
    return f"[{PLUGIN_ID}] 会话 {key} 的默认终端目录已切换 → {p}"


def _clear_session_cwd(task_id: str = "") -> str:
    key = _session_key(task_id)
    with _pin_lock:
        had = _pinned.pop(key, None)
        released = _released.pop(key, None)
        _cd_pending.discard(key)
    if had is None and released is None:
        return f"[{PLUGIN_ID}] 会话 {key} 没有本插件的钉值，无需清除（已生效的会话记录/overrides 保持原样）。"
    return (f"[{PLUGIN_ID}] 已停止接管会话 {key}（原钉值 {had or released}）。"
            "注意：本会话内已写入的会话记录不会回退；新开会话将按表面配置重新接管。")


# ---------------------------------------------------------------- 命令 / 工具

_ctx_ref: list = []  # [ctx] 简单引用槽（register 时整槽替换，见 _current_ctx）


def _current_ctx() -> Any:
    """取本模块当前生效的插件 ctx（register 时``_ctx_ref[:] = [ctx]`` 整槽替换）。

    N33：原先 ``_ctx_ref.append(ctx)`` + ``_ctx_ref[0]``——热重载/重复 register 后槽里
    堆着一串 ctx，而 ``[0]`` 永远指向**第一个**（上一世代插件的 ctx，其 settings/manager
    引用可能已失效）。切片赋值保证槽里只有一个元素且是最近一次 register 的，取用处再套
    一层 try/except：槽被清空/被写坏时返回 None，调用方各自走“无 ctx”回退（不干预），
    绝不因为引用槽出错而砸穿钩子。
    """
    try:
        return _ctx_ref[0] if _ctx_ref else None
    except Exception:  # noqa: BLE001 - 引用槽异常一律降级为“无 ctx”
        return None


_HELP = (
    f"[{PLUGIN_ID}] /terminal-cwd — 查看或更换当前会话的终端默认目录\n"
    "  /terminal-cwd                 显示当前生效状态\n"
    "  /terminal-cwd <路径>          把本会话默认目录钉到 <路径>（'.'=启动目录）\n"
    "  /terminal-cwd default         清除本插件对该会话的接管\n"
    "  提示：这只是本会话的默认值；持久化默认值在 "
    "config.yaml -> plugins.entries.smart-terminal-cwd.settings（见插件 README）。"
)


def _handle_slash(raw_args: str) -> str:
    arg = (raw_args or "").strip()
    if not arg or arg in {"pwd", "status", "info"}:
        return _effective_cwd_report(_session_key(), _surface())
    if arg in {"-h", "--help", "help"}:
        return _HELP
    if arg == "default":
        return _clear_session_cwd()
    return _set_session_cwd(arg)


TOOL_SCHEMA = {
    "name": "terminal_cwd",
    "description": (
        "查看或更换当前会话的终端默认工作目录（等价于 /terminal-cwd）。"
        "不带参数=查询状态；path=切换（'.' 表示进程启动目录，'~' 会展开）；action='reset' 清除接管。"
        "只影响后续命令的默认目录，不影响会话内已 cd 的状态，也不改 config.yaml。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "目标目录（绝对、~/ 开头、或 '.'）。省略=查询。"},
            "action": {"type": "string", "enum": ["reset"], "description": "reset=清除本插件对该会话的接管。"},
        },
        "required": [],
    },
}


def _tool_handler(args: Dict[str, Any], task_id: str = "", **_: Any) -> str:
    import json
    args = args or {}
    action = str(args.get("action") or "").strip().lower()
    path = str(args.get("path") or "").strip()
    try:
        if action == "reset":
            msg = _clear_session_cwd(task_id)
        elif not path:
            msg = _effective_cwd_report(_session_key(task_id), _surface())
        else:
            msg = _set_session_cwd(path, task_id)
        # 审计修复 (c)：切换被拒（目录失效/后端不符/宿主显式工作区）如实 ok:false，
        # 不静默报成功。
        if msg.startswith(f"[{PLUGIN_ID}] 切换失败") or msg.startswith(f"[{PLUGIN_ID}] 拒绝"):
            return json.dumps({"ok": False, "detail": msg}, ensure_ascii=False)
        return json.dumps({"ok": True, "detail": msg}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - 工具层错误以结构化返回，不抛出
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)


# ---------------------------------------------------------------- entry


def _probe_overrides_channel() -> None:
    """register 期轻量探针：确认 ``resolve_task_overrides`` 可调用、连调两次都不炸。

    **不做强断言**：未命中的返回值（None / 空 dict）属核心内部细节，哪一种都不代表
    通道坏了，真正能验证“原位写回”的哨兵必须握有真实注册记录（见
    _verify_inplace_writeback，在第一次真实写回时触发）。这里只把“核心模块导不进来/
    签名变了”这类硬故障提前到注册期显形，失败也只告警不阻断注册。
    """
    try:
        from tools.terminal_tool import resolve_task_overrides
        probe_key = f"{PLUGIN_ID}:register-probe-never-registered"
        first = resolve_task_overrides(probe_key)
        second = resolve_task_overrides(probe_key)
        logger.debug(
            "%s: overrides channel probe ok (returns %s / %s)",
            PLUGIN_ID, type(first).__name__, type(second).__name__,
        )
    except Exception as exc:  # noqa: BLE001 - 探针失败不阻断注册（fail-open）
        logger.warning("%s: overrides channel unusable at register time: %s", PLUGIN_ID, exc)


def register(ctx) -> None:
    # N33：整槽替换而非 append —— 热重载后 [0] 必须是**本次** register 的 ctx。
    _ctx_ref[:] = [ctx]
    _probe_overrides_channel()
    ctx.register_hook("on_session_start", _make_on_session_start(ctx))
    ctx.register_hook("pre_tool_call", _make_pre_tool_call(ctx))
    ctx.register_hook("pre_llm_call", _make_pre_llm_call(ctx))
    ctx.register_command(
        "terminal-cwd", handler=_handle_slash, args_hint="[<路径>|default]",
        description="查看/更换当前会话的终端默认目录（smart-terminal-cwd）。",
    )
    ctx.register_tool(
        name="terminal_cwd", toolset="terminal", schema=TOOL_SCHEMA, handler=_tool_handler,
        description="查看或更换当前会话的终端默认工作目录。", emoji="📂",
    )
