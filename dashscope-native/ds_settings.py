"""Shared settings tree + endpoint/key derivation for dashscope-native v0.5.

Authoritative layout = PROMPT.md §2 (owner's exp.yaml template):
  top level: base_url / key_env (metered) + tp_base_url / tp_key_env (Token Plan)
  per block: enabled = metered variant, enabled_tp = Token Plan variant
  per-block params: bare name = metered lane; ``tp_``-prefixed twin = TP lane,
  TP value precedence tp_X -> bare X (fallback when tp_X absent).

DIY rules kept: per-key auto-fill only seeds bare keys (a seeded tp_* key
would lock metered defaults into the TP lane and kill the fallback); values
written through the official ctx.set_config; key_env stores a VARIABLE NAME,
never the secret itself.
"""
from __future__ import annotations

from typing import Any, Callable, Dict

SettingGetter = Callable[[str, Any], Any]


def scoped_secret(env_name: str) -> str:
    """Read a credential by env-var name through the host profile scope.

    2026-11-30 修复：插件不再直接读进程环境（os.environ）。宿主语义：
    单 profile 部署无作用域时回落进程 env（systemd / ``op run`` 注入的合法
    路径保留）；路由态/绑定作用域时只读本 profile 的值，miss 绝不回落到
    其它 profile 的环境变量；多 profile 未绑定作用域时宿主直接 raise——
    这里不吞异常，由调用方的 error 分支如实上报。"""
    name = str(env_name or "").strip()
    if not name:
        return ""
    from agent.secret_scope import get_secret

    return str(get_secret(name, "") or "")


def credential_bucket(env_name: str) -> str:
    """Stable non-secret identity for one credential: (profile home, key hash).

    用于按凭证/profile 隔离的会话缓存。绝不返回 key 本身，也不把 key
    写进任何返回值/日志。"""
    import hashlib

    from agent import secret_scope

    value = scoped_secret(env_name)
    home = secret_scope.current_secret_scope_home() or ""
    digest = hashlib.sha256(("%s|%s" % (home, value)).encode("utf-8")).hexdigest()
    return digest[:32]

DEFAULTS: Dict[str, Any] = {
    # top-level shared pairs (PROMPT.md §2/§5)
    "base_url": "dashscope://cn-beijing",
    "key_env": "DASHSCOPE_API_KEY",
    "tp_base_url": "https://token-plan.cn-beijing.maas.aliyuncs.com",
    "tp_key_env": "DASHSCOPE_TOKEN_PLAN_API_KEY",
    # chat native wire (§3)
    "model_api_mode.enabled": True,
    # web MCP (§6.2) — metered only, no documented TP web endpoint
    "web.enabled": True,
    # voice (§4) — bare keys = metered lane, tp_ twins = TP lane
    "voice.tts.enabled": True,
    "voice.tts.enabled_tp": True,
    "voice.tts.model": "qwen3-tts-flash",
    "voice.tts.voice": "Cherry",
    "voice.tts.sample_rate": 24000,
    "voice.tts.stream_pcm": True,
    "voice.tts.tp_model": "qwen-audio-3.0-tts-plus",
    "voice.tts.tp_voice": "longanxiaoxin",
    "voice.tts.tp_sample_rate": 22050,
    "voice.stt.enabled": True,
    "voice.stt.enabled_tp": True,
    "voice.stt.model": "qwen3-asr-flash",
    "voice.stt.tp_model": "qwen-audio-3.0-asr-flash",
    # TP 音频下载加固（2026-11-29 审计）：可信 HTTPS 下载域白名单（后缀匹配，
    # 覆盖 dashscope/dashscope-intl/*.maas/token-plan 等 aliyuncs 实际返回域；
    # 自建 OSS 域须显式追加，清空=全部拒绝，勿留空列表）+ 流式字节上限
    # （超限立即断连，不整包缓冲）。
    "voice.tp.download_hosts": ["aliyuncs.com"],
    "voice.tp.download_max_bytes": 100_000_000,
    # t2i (§6.1) — one provider class, two construction parameter sets.
    # models = the METERED upstream's full image-model catalog, shared by both
    # variants (owner ruling: TP users pick what their plan covers themselves).
    # NO t2i.model key (owner ruling 2026-11-17 BUG4): the model choice lives in
    # the system-level image_gen.model, written by `hermes setup tools` and
    # injected per-call by tools/image_generation_tool.py.
    "t2i.enabled": True,
    "t2i.enabled_tp": True,
    "t2i.discover_models": True,
    "t2i.models_ttl_s": 3600,
    "t2i.models": [],
}

_MISSING = object()


def seed(ctx: Any) -> None:
    """Per-key auto-fill: only keys ABSENT from settings are written.

    Explicitly stored ""/false/0 are user intent and never overwritten
    (DIY 规范, 2026-11-09). tp_* keys here are part of the owner's template
    defaults; an absent tp_* key later means "fall back to bare value".
    """
    for key, default in DEFAULTS.items():
        if ctx.get_config(key, _MISSING) is _MISSING:
            ctx.set_config(key, default)


def lane_value(get_setting: SettingGetter, key: str, default: Any,
               *, tp: bool = False) -> Any:
    """Read one block parameter for the requested lane.

    TP lane: tp_<last segment> -> bare key -> default (PROMPT.md §4 ruling:
    tp_ prefix = per-lane override, missing = share the metered value).
    """
    if tp:
        head, _, last = key.rpartition(".")
        tp_key = (head + ".tp_" + last) if head else ("tp_" + last)
        value = get_setting(tp_key, _MISSING)
        if value is not _MISSING and value is not None and value != "":
            return value
    value = get_setting(key, _MISSING)
    if value is _MISSING or value is None or value == "":
        return default
    return value


def rest_host(get_setting: SettingGetter) -> str:
    """Derive the metered REST host from the shared base_url (§5.2 rule 3).

    dashscope://<region>[@<workspace>] -> workspace gateway if present,
    else the region's public host. A plain https:// base_url passes through.
    """
    from .ds_uri import parse_dashscope_uri

    base = str(get_setting("base_url", DEFAULTS["base_url"]) or "").strip()
    ref = parse_dashscope_uri(base)  # malformed dashscope:// raises loudly
    if ref is None:
        return base.rstrip("/")
    if ref.workspace:
        return f"https://{ref.gateway_host}"
    if ref.region == "cn-beijing":
        return "https://dashscope.aliyuncs.com"
    # intl regions share the intl public gateway (SDK _config parity)
    return "https://dashscope-intl.aliyuncs.com"


def tp_host(get_setting: SettingGetter) -> str:
    return str(get_setting("tp_base_url", DEFAULTS["tp_base_url"]) or "").rstrip("/")
