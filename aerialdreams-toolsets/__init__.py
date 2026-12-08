"""aerialdreams-toolsets — AerialdreamXL's multi-toolset Hermes plugin.

One package, eight toolsets: bilibili (public + optional account reads),
bilibili_unsafe (opt-in account/write), multimedia (ffmpeg/ASR/Omni),
desktop (clipboard/screenshot/screen_record), android (adb/fastboot/androiduse),
remotes (serial/SFTP), xiaohongshu (opt-in account reads),
commerce-read (one read-only tool per commerce platform).
Low-risk groups register by default; unsafe/android/remotes/xiaohongshu are opt-in.
"""

from __future__ import annotations

import importlib
import logging
import os

from .common import config

logger = logging.getLogger(__name__)

_GROUPS = [
    "bilibili", "bilibili_unsafe", "multimedia", "desktop", "desktop_record",
    "android", "android_use", "remotes", "xiaohongshu", "commerce",
]

_SETTING_KEYS = [
    "group_bilibili_enabled", "bilibili.cookie_json_path", "bilibili.unsafe_enabled",
    "group_multimedia_enabled", "group_desktop_enabled", "group_android_enabled",
    "group_remotes_enabled", "group_xiaohongshu_enabled", "xiaohongshu.cookie_json_path",
    "group_commerce_enabled",
    "commerce.jd_enabled", "commerce.taobao_enabled", "commerce.goofish_enabled",
    "commerce.liandong_enabled",
    "multimedia_api_key_env", "multimedia_base_url",
    "asr_sync_model", "asr_async_model", "asr_wait_seconds",
    "asr_poll_interval", "asr_watch_max_seconds", "asr_result_hosts",
    "omni_model", "omni_max_file_mb",
]

_SETTING_DEFAULTS = {
    "group_bilibili_enabled": True,
    "bilibili.cookie_json_path": "",
    "bilibili.unsafe_enabled": False,
    "group_multimedia_enabled": True,
    "group_desktop_enabled": True,
    "group_android_enabled": False,
    "group_remotes_enabled": False,
    "group_xiaohongshu_enabled": False,
    "xiaohongshu.cookie_json_path": "",
    "group_commerce_enabled": True,
    "commerce.jd_enabled": True,
    "commerce.taobao_enabled": False,
    "commerce.goofish_enabled": False,
    "commerce.liandong_enabled": True,
    "multimedia_api_key_env": "DASHSCOPE_API_KEY",
    "multimedia_base_url": "https://dashscope.aliyuncs.com",
    "asr_sync_model": "qwen3-asr-flash",
    "asr_async_model": "qwen-audio-3.1-asr-flash-filetrans",
    "asr_wait_seconds": 300,
    "asr_poll_interval": 5,
    "asr_watch_max_seconds": 7200,
    "asr_result_hosts": "aliyuncs.com",
    "omni_model": "qwen3.8-omni-flash",
    "omni_max_file_mb": 7.4,
}

_SECTION = (
    "## aerialdreams-toolsets\n"
    "Personal toolbox, eight toolsets:\n"
    "- `bilibili`: Bilibili public reads plus optional account reads; cookie_json_path enables personalized feed/dynamics/history/AI subtitles.\n"
    "- `bilibili_unsafe`: opt-in QR login, HD download and account writes; explicit user instruction and host approval are required.\n"
    "- `multimedia-utils`: ffmpeg, DashScope ASR (sync/async) and Qwen-Omni analysis.\n"
    "- `desktop-utils`: clipboard, screenshot and explicit bounded screen_record; recording has a hard duration limit and scratch-only output.\n"
    "- `android-utils`: opt-in adb/fastboot plus androiduse tap/swipe/text/key/dump; every device write needs explicit serial and per-call approval.\n"
    "- `remotes`: opt-in serial remote_shell and SFTP remote_files; serial/remote writes require per-call approval.\n"
    "- `xiaohongshu`: opt-in read-only me/search/detail with exported cookies; no comments or writes.\n"
    "- `commerce-read`: one read-only tool per platform behind its own commerce.<platform>_enabled switch; jd_shop (public JD shop homepage) and liandong_shop (public 链动小铺 storefront by shop token) are on by default; taobao_shop and goofish_search are placeholders that are off by default.\n"
    "- 门槛声明: 账号写、设备写、串口写与远程写逐个走宿主真实人工审批；confirm 这类模型自设参数已废除、不算人类确认；"
    "宿主无人审接口或审批未通过时拒绝执行，宿主不代审批；匿名和常规合法读取不受影响。\n"
)

# 高风险组默认关；共享组模块沿用所属组的开关。
_GROUP_DEFAULTS = {
    "bilibili_unsafe": False, "android": False, "android_use": False,
    "remotes": False, "xiaohongshu": False,
}
_GROUP_SETTING = {
    "bilibili_unsafe": "bilibili.unsafe_enabled",
    "desktop_record": "group_desktop_enabled",
    "android_use": "group_android_enabled",
}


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
        setting = _GROUP_SETTING.get(name, "group_%s_enabled" % name)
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