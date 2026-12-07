"""aerialdreams-toolsets — AerialdreamXL's multi-toolset Hermes plugin.

One package, five toolsets: bilibili (public + optional account reads),
bilibili_unsafe (opt-in account/write), multimedia (ffmpeg/ASR/Omni),
desktop (clipboard/screenshot), android (adb/fastboot). bilibili / multimedia /
desktop register by default; bilibili_unsafe is controlled by
bilibili.unsafe_enabled (default off) and android is independently opt-in.
"""

from __future__ import annotations

import importlib
import logging
import os

from .common import config

logger = logging.getLogger(__name__)

_GROUPS = ["bilibili", "bilibili_unsafe", "multimedia", "desktop", "android"]

_SETTING_KEYS = [
    "group_bilibili_enabled", "bilibili.cookie_json_path", "bilibili.unsafe_enabled",
    "group_multimedia_enabled", "group_desktop_enabled", "group_android_enabled",
    "multimedia_api_key_env", "multimedia_base_url",
    "asr_sync_model", "asr_async_model", "asr_wait_seconds",
    "asr_poll_interval", "asr_watch_max_seconds", "asr_result_hosts",
    "omni_model", "omni_max_file_mb",
]

_SETTING_DEFAULTS = {
    "bilibili.cookie_json_path": "",
    "bilibili.unsafe_enabled": False,
}

_SECTION = (
    "## aerialdreams-toolsets\n"
    "Personal toolbox, five toolsets:\n"
    "- `bilibili`: Bilibili reads (search/info/comments/danmaku/subtitle/download/user/space/hot/recommend/related/collection); optional cookie_json_path enables account-personalized feed, space dynamics, history and AI subtitles.\n"
    "- `bilibili_unsafe`: opt-in via `bilibili.unsafe_enabled` (default false): QR login, HD download, like/coin/fav, DM, comment/danmaku write, favorites, watch-later and follow. "
    "They act AS THE USER: only run them on an explicit user instruction, and show the exact text/action before posting. "
    "Account writes are host-approval gated (see 门槛声明).\n"
    "- `multimedia-utils`: ffmpeg (probe/convert/trim/mux/extract_audio/extract_frames/thumbnail/burn_subtitle/gif), "
    "dashscope_asr (sync short audio; async filetrans with timestamps and a steer-back when done), "
    "dashscope_qwenomni_analysis (audio/video + custom prompt -> Qwen-Omni analysis; >10MB is compressed then trimmed).\n"
    "- `desktop-utils`: clipboard read/write, screenshot (full/region/window).\n"
    "- `android-utils`: adb (devices/shell/push/pull/logcat/screenshot/install/uninstall/props/am/pm), fastboot (devices/flash/reboot/oem).\n"
    "- 门槛声明: 账号写与设备写逐个走宿主真实人工审批（对最终目标参数逐次确认）；"
    "confirm 这类模型自设参数已废除、不算人类确认；宿主无人审接口或审批未通过时拒绝执行，宿主不代审批；"
    "匿名和常规合法读取不受影响。\n"
)

# 高风险组默认关：schema 的 default 只进面板，没写过 settings 时靠这里兜底。
_GROUP_DEFAULTS = {"bilibili_unsafe": False, "android": False}


def _config_fallback(key: str, default=None):
    """Hand-edited config often uses the bare plugin name even when the plugin
    directory is nested (``custom-plugins/<name>``); check both entry keys."""
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly() or {}
        entries = ((cfg.get("plugins") or {}).get("entries") or {})
        for entry_id in ("aerialdreams-toolsets", "custom-plugins/aerialdreams-toolsets"):
            node = entries.get(entry_id) or {}
            cur = node.get("settings") or {}
            found = True
            for part in key.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    found = False
                    break
                cur = cur[part]
            if found:
                return cur
    except Exception:
        pass
    return default


def register(ctx) -> None:
    home = getattr(ctx, "hermes_home", None) or os.environ.get("HERMES_HOME")
    config.set_home(str(home) if home else "")
    manifest = getattr(ctx, "manifest", None)
    plugin_name = (getattr(manifest, "name", "") if manifest is not None else "") \
        or "aerialdreams-toolsets"
    config.set_plugin_id(plugin_name)

    values = {}
    missing = object()
    for key in _SETTING_KEYS:
        try:
            value = ctx.get_config(key, missing)
        except Exception:
            value = missing
        if value is missing:
            value = _config_fallback(key, missing)
        if value is missing and key in _SETTING_DEFAULTS:
            value = _SETTING_DEFAULTS[key]
            try:
                ctx.set_config(key, value)
            except Exception as e:
                logger.warning("aerialdreams-toolsets: default for %s not saved: %s", key, type(e).__name__)
        if value is not missing:
            values[key] = value
    config.set_settings(values)

    for name in _GROUPS:
        default = _GROUP_DEFAULTS.get(name, True)
        setting = "bilibili.unsafe_enabled" if name == "bilibili_unsafe" else "group_%s_enabled" % name
        raw_enabled = config.cfg(setting, default)
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on") \
            if isinstance(raw_enabled, str) else bool(raw_enabled)
        if not enabled:
            logger.info("aerialdreams-toolsets: group %s disabled by settings", name)
            continue
        try:
            module = importlib.import_module(".groups.%s" % name, __package__)
            module.register(ctx)
        except Exception:
            logger.exception("aerialdreams-toolsets: group %s failed to register", name)

    try:
        ctx.register_system_prompt_section("aerialdreams-toolsets", _SECTION, max_chars=2400)
    except Exception:
        logger.debug("aerialdreams-toolsets: system prompt section skipped", exc_info=True)