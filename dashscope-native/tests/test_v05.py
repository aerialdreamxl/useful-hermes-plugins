"""dashscope-native v0.5 acceptance suite (PROMPT.md §8).

Run with the Hermes venv python; repo root added to sys.path so the REAL
core modules are exercised: agent.*_provider ABCs (isinstance gates),
agent.transports registry, providers.register_provider chain.
Fake ctx only emulates the settings facade (nested dict + dotted keys),
which mirrors hermes_cli.plugins_state._nested_plugin_value semantics.

Offline parts need no keys. Live probes (models catalog, MCP web) read
keys from Data/.env inside Python — never echoed, never on a command line.
"""
import importlib.util
import json
import os
import sys
import types

REPO = r"D:/01-AI/Hermes-Agent/Data/hermes-agent"
# 2026-12-08：按本测试所在树加载（修复工作树/快照树各自独立跑），不再写死生产插件路径。
PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = r"D:/01-AI/Hermes-Agent/Data/.env"
sys.path.insert(0, REPO)

PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("[PASS] " if cond else "[FAIL] ") + name + ((" — " + detail) if detail and not cond else ""))


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "dashscope_native", os.path.join(PLUGIN_DIR, "__init__.py"),
        submodule_search_locations=[PLUGIN_DIR])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dashscope_native"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Emulates ctx.get_config/set_config over a nested settings dict."""

    def __init__(self, settings=None, state=None):
        self.settings = settings if settings is not None else {}
        self.registered = {"tts": [], "stt": [], "image": [], "web": []}
        self.writes = []
        # 审计 2026-11-29：可选 ctx.state 面（插件自有持久 JSON，独立于配置保存链）
        self.state = state

    def _walk(self, key, default):
        cur = self.settings
        for seg in key.split("."):
            if not isinstance(cur, dict) or seg not in cur:
                return default
            cur = cur[seg]
        return cur

    def get_config(self, key, default=None):
        return self._walk(key, default)

    def set_config(self, key, value):
        self.writes.append(key)
        segs = key.split(".")
        cur = self.settings
        for seg in segs[:-1]:
            cur = cur.setdefault(seg, {})
        cur[segs[-1]] = value

    def register_tts_provider(self, p):
        self.registered["tts"].append(p)

    def register_transcription_provider(self, p):
        self.registered["stt"].append(p)

    def register_image_gen_provider(self, p):
        self.registered["image"].append(p)

    def register_web_search_provider(self, p):
        self.registered["web"].append(p)


def names(ctx, kind):
    return sorted(p.name for p in ctx.registered[kind])


def main():
    pkg = load_plugin()
    from dashscope_native import ds_settings

    # -- ABC gates: real core base classes --------------------------------
    from agent.tts_provider import TTSProvider
    from agent.transcription_provider import TranscriptionProvider
    from agent.image_gen_provider import ImageGenProvider
    from agent.web_search_provider import WebSearchProvider

    # -- V1: full registration matrix, defaults all-on ---------------------
    ctx = FakeCtx()
    pkg.register(ctx)
    check("V1 tts names", names(ctx, "tts") == ["dashscope", "dashscope-tp"], str(names(ctx, "tts")))
    check("V1 stt names", names(ctx, "stt") == ["dashscope", "dashscope-tp"], str(names(ctx, "stt")))
    check("V1 image names", names(ctx, "image") == ["dashscope", "dashscope-tp"], str(names(ctx, "image")))
    check("V1 web names", names(ctx, "web") == ["dashscope"], str(names(ctx, "web")))
    for kind, base in (("tts", TTSProvider), ("stt", TranscriptionProvider),
                       ("image", ImageGenProvider), ("web", WebSearchProvider)):
        ok = all(isinstance(p, base) for p in ctx.registered[kind])
        check(f"V1 {kind} isinstance real core ABC", ok)

    # real transport registry
    from agent.transports import registered_api_modes
    modes = registered_api_modes()
    check("V1 api_mode 'aliyun-maas-models' registered", "aliyun-maas-models" in modes, str(modes))
    check("V8 old api_mode gone", "qwen_dashscope" not in modes)

    # real provider registry chain
    from providers import get_provider_profile
    prof = get_provider_profile("aliyun-maas-models")
    check("V1 profile 'aliyun-maas-models' resolves", prof is not None and prof.name == "aliyun-maas-models",
          str(prof))
    check("V1 profile api_mode", prof is not None and prof.api_mode == "aliyun-maas-models")
    for old in ("dashscope-native", "dashscope-native-api"):
        check(f"V8 old alias {old} not ours", (get_provider_profile(old) is None
              or getattr(get_provider_profile(old), "api_mode", None) != "aliyun-maas-models"))

    # -- V4: seeding -------------------------------------------------------
    check("V4 seed wrote all default keys", set(ctx.writes) == set(ds_settings.DEFAULTS),
          str(set(ds_settings.DEFAULTS) - set(ctx.writes)))
    ctx2 = FakeCtx({"voice": {"tts": {"enabled": False, "model": ""}}})
    pkg.register(ctx2)
    check("V4 explicit false kept", ctx2.get_config("voice.tts.enabled") is False)
    check("V4 explicit empty kept", ctx2.get_config("voice.tts.model") == "")
    check("V4 absent key filled", ctx2.get_config("t2i.enabled") is True)

    # -- V3: switch matrix --------------------------------------------------
    def matrix(settings):
        c = FakeCtx(settings)
        pkg.register(c)
        return c

    c = matrix({"voice": {"tts": {"enabled": False}}})
    check("V3 tts metered off", names(c, "tts") == ["dashscope-tp"], str(names(c, "tts")))
    c = matrix({"voice": {"tts": {"enabled_tp": False}, "stt": {"enabled_tp": False}}})
    check("V3 voice tp off", names(c, "tts") == ["dashscope"] and names(c, "stt") == ["dashscope"])
    c = matrix({"t2i": {"enabled_tp": False}})
    check("V3 t2i tp off", names(c, "image") == ["dashscope"])
    c = matrix({"t2i": {"enabled": False, "enabled_tp": False}})
    check("V3 t2i both off", names(c, "image") == [])
    c = matrix({"web": {"enabled": False}})
    check("V3 web off", names(c, "web") == [])
    c = matrix({"model_api_mode": {"enabled": False}})
    check("V3 chat switch honored (no exception, other planes alive)",
          names(c, "image") == ["dashscope", "dashscope-tp"] and names(c, "web") == ["dashscope"])

    # -- lane_value: tp_ override + fallback --------------------------------
    g = lambda k, d=None: {"voice.tts.model": "qwen3-tts-flash",
                           "voice.tts.tp_model": "qwen-audio-3.0-tts-plus"}.get(k, d)
    check("lane metered reads bare", ds_settings.lane_value(g, "voice.tts.model", "x") == "qwen3-tts-flash")
    check("lane tp reads tp_", ds_settings.lane_value(g, "voice.tts.model", "x", tp=True) == "qwen-audio-3.0-tts-plus")
    g2 = lambda k, d=None: {"voice.stt.model": "qwen3-asr-flash"}.get(k, d)
    check("lane tp falls back to bare", ds_settings.lane_value(g2, "voice.stt.model", "x", tp=True) == "qwen3-asr-flash")

    # TP voice provider defaults come from tp_ twins
    tp_tts = next(p for p in ctx.registered["tts"] if p.name == "dashscope-tp")
    check("tp tts default_model from tp_model", tp_tts.default_model() == "qwen-audio-3.0-tts-plus",
          str(tp_tts.default_model()))
    check("tp tts default_voice from tp_voice", tp_tts.default_voice() == "longanxiaoxin",
          str(tp_tts.default_voice()))
    m_tts = next(p for p in ctx.registered["tts"] if p.name == "dashscope")
    check("metered tts default stays qwen3-tts-flash", m_tts.default_model() == "qwen3-tts-flash")

    # -- endpoint derivation -------------------------------------------------
    g3 = lambda k, d=None: {"base_url": "dashscope://cn-beijing"}.get(k, d)
    check("rest_host cn-beijing", ds_settings.rest_host(g3) == "https://dashscope.aliyuncs.com")
    g4 = lambda k, d=None: {"base_url": "dashscope://cn-beijing@llm-test123"}.get(k, d)
    check("rest_host workspace", ds_settings.rest_host(g4) == "https://llm-test123.cn-beijing.maas.aliyuncs.com")
    g5 = lambda k, d=None: {"base_url": "https://custom.example.com/"}.get(k, d)
    check("rest_host passthrough https", ds_settings.rest_host(g5) == "https://custom.example.com")

    # -- V2: SDK missing must not cascade ------------------------------------
    sdk_present = importlib.util.find_spec("dashscope") is not None
    if not sdk_present:
        check("V2 (natural) SDK absent: t2i+web still registered",
              names(ctx, "image") == ["dashscope", "dashscope-tp"] and names(ctx, "web") == ["dashscope"])
        check("V2 metered voice is_available False without SDK", not m_tts.is_available())
        check("V2 tp voice unaffected by SDK absence", tp_tts is not None)
    else:
        print("[SKIP] V2 natural-absence branch (SDK installed); simulated check below")
    # simulated: even with SDK present, t2i/web modules must not import it
    import ast
    for fname in ("ds_image.py", "ds_web.py"):
        tree = ast.parse(open(os.path.join(PLUGIN_DIR, fname), encoding="utf-8").read())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imports.add(node.module.split(".")[0])
        check(f"V2 {fname} has no dashscope import", "dashscope" not in imports, str(imports))

    # -- V9: channel audit — no curl/subprocess/shell network paths ----------
    for fname in os.listdir(PLUGIN_DIR):
        if not fname.endswith(".py"):
            continue
        src = open(os.path.join(PLUGIN_DIR, fname), encoding="utf-8").read()
        tree = ast.parse(src)
        bad = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                bad.update(a.name for a in node.names if a.name.split(".")[0] in ("subprocess",))
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in ("subprocess",):
                    bad.add(node.module)
        check(f"V9 {fname} no subprocess import", not bad, str(bad))
        # audit real CODE tokens only — comments/docstrings retelling the v1.1
        # shell-injection lesson legitimately contain the string "shell=True"
        import io
        import tokenize
        code_tokens = []
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type in (tokenize.COMMENT, tokenize.STRING):
                continue
            code_tokens.append(tok.string)
        joined = " ".join(code_tokens)
        check(f"V9 {fname} no shell=True in code",
              not ("shell" in code_tokens and "True" in code_tokens and "shell = True" in joined))

    # -- error envelope contracts (offline, injected failures) ---------------
    stt_metered = next(p for p in ctx.registered["stt"] if p.name == "dashscope")
    res = stt_metered.transcribe("Z:/nonexistent/audio.wav")
    check("STT never raises, error envelope", isinstance(res, dict) and res.get("success") is False)
    img = next(p for p in ctx.registered["image"] if p.name == "dashscope")
    r = img.generate("", "square")
    check("t2i empty prompt invalid_input", r.get("error_type") == "invalid_input")
    # v0.5.3 §6.5.2: the blanket "NOT ready" rejection is GONE — refusal is now
    # per-model (text-only family), edit families build the envelope instead.
    r = img.generate("cat", "square", image_url="http://x/y.png", model="z-image-turbo")
    check("t2i text-only family refuses refs with teaching copy",
          r.get("success") is False and r.get("error_type") == "invalid_input"
          and "does not support editing" in str(r.get("error", "")), str(r)[:160])
    web = ctx.registered["web"][0]
    check("web is_available no-network bool", isinstance(web.is_available(), bool))

    # -- v0.5.3 §6.5 editing block (E1-E10; fully frozen, zero network) ------
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import edit_mode_block
    tmpdir = os.path.join(os.environ.get("TMPDIR", r"D:/01-AI/Hermes-Agent/Data/cache/scratch"), "v053_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    edit_mode_block.run(check, img, tmpdir)

    # -- audit 2026-11-29: TP audio download hardening + settings seam -------
    # 全部走受控假响应（fake httpx），零真实下载、零计费请求。
    from dashscope_native import ds_voice_tp

    class _FakeStreamResp:
        def __init__(self, status=200, headers=None, chunks=None, stop=None):
            self.status_code = status
            self.headers = headers or {}
            self._chunks = list(chunks or [])
            self._stop = stop
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.closed = True
            return False

        def iter_bytes(self):
            for c in self._chunks:
                yield c

    class _FakeHttpx:
        def __init__(self, responders):
            self.calls = []          # (url,) per stream open
            self._responders = list(responders)

        def stream(self, method, url, timeout=None, follow_redirects=False):
            self.calls.append(url)
            r = self._responders.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

    def dl(url, get=None, responders=None):
        """受控假响应跑一遍 _bounded_audio_download；返回 (data, fake, httpx还原前异常)。"""
        fake = _FakeHttpx(responders)
        real = ds_voice_tp._require_httpx
        ds_voice_tp._require_httpx = lambda: fake
        try:
            return ds_voice_tp._bounded_audio_download(url, get), fake
        finally:
            ds_voice_tp._require_httpx = real

    def expect_raise(fn):
        try:
            fn()
        except RuntimeError as exc:
            return str(exc)
        return None

    # A1 白名单外域拒绝（形态合法、公网可解析的域名照样拦）
    data, fake = dl("https://dashscope-file.example.aliyuncs.com/a.mp3",
                    responders=[_FakeStreamResp(chunks=[b"MP3DATA"])])
    check("A1 default allowlist accepts *.aliyuncs.com", data == b"MP3DATA", str(fake.calls))
    err = expect_raise(lambda: dl("https://evil-example.com/a.mp3",
                                  responders=[_FakeStreamResp(chunks=[b"EVIL"])]))
    check("A1 off-allowlist host rejected", err is not None and "allowlist" in err, str(err))
    # 后缀匹配不被 evilaliyuncs.com（无点前缀的伪装域）绕过
    err = expect_raise(lambda: dl("https://evilaliyuncs.com/a.mp3",
                                  responders=[_FakeStreamResp(chunks=[b"X"])]))
    check("A1 suffix lookalike rejected", err is not None and "allowlist" in err, str(err))

    # A2 每跳校验仍在：重定向落地的域也要过白名单 + 形态校验（私网字面量）
    resp1 = _FakeStreamResp(status=302, headers={"location": "https://evil-example.com/b.mp3"})
    err = None
    fake = _FakeHttpx([resp1, _FakeStreamResp(chunks=[b"X"])])
    real = ds_voice_tp._require_httpx
    ds_voice_tp._require_httpx = lambda: fake
    try:
        err = expect_raise(lambda: ds_voice_tp._bounded_audio_download(
            "https://dashscope.aliyuncs.com/a.mp3", None))
    finally:
        ds_voice_tp._require_httpx = real
    check("A2 redirect off-allowlist rejected at hop",
          err is not None and "allowlist" in err and len(fake.calls) == 1, f"{err} calls={len(fake.calls)}")
    resp2 = _FakeStreamResp(status=302, headers={"location": "http://127.0.0.1/a.mp3"})
    fake = _FakeHttpx([resp2, _FakeStreamResp(chunks=[b"X"])])
    ds_voice_tp._require_httpx = lambda: fake
    try:
        err = expect_raise(lambda: ds_voice_tp._bounded_audio_download(
            "https://dashscope.aliyuncs.com/a.mp3", None))
    finally:
        ds_voice_tp._require_httpx = real
    check("A2 redirect to literal loopback rejected (shape gate kept)",
          err is not None and "scheme/host policy" in err and len(fake.calls) == 1, str(err))
    # 多跳白名单内的重定向照常成功
    data, fake = dl("https://dashscope.aliyuncs.com/a.mp3", responders=[
        _FakeStreamResp(status=302, headers={"location": "https://bucket.oss-cn-beijing.aliyuncs.com/b.mp3"}),
        _FakeStreamResp(chunks=[b"OK"])])
    check("A2 in-allowlist redirect chain works", data == b"OK" and len(fake.calls) == 2, str(fake.calls))

    # A3 流式超限额立即中断（Content-Length 缺失/说谎时仍要截断）
    big = _FakeStreamResp(headers={}, chunks=[b"z" * 4096] * 8)
    g_small = lambda k, d=None: (4000 if k == "voice.tp.download_max_bytes" else d)
    err = None
    fake = _FakeHttpx([big])
    real = ds_voice_tp._require_httpx
    ds_voice_tp._require_httpx = lambda: fake
    try:
        err = expect_raise(lambda: ds_voice_tp._bounded_audio_download(
            "https://dashscope.aliyuncs.com/a.mp3", g_small))
    finally:
        ds_voice_tp._require_httpx = real
    check("A3 streamed over-limit aborts", err is not None and "size limit" in err, str(err))
    check("A3 abort mid-stream (connection closed)", len(fake.calls) == 1 and big.closed is True,
          f"calls={len(fake.calls)} closed={big.closed}")
    pre = _FakeStreamResp(headers={"content-length": "999999"}, chunks=[])
    fake = _FakeHttpx([pre])
    ds_voice_tp._require_httpx = lambda: fake
    try:
        err = expect_raise(lambda: ds_voice_tp._bounded_audio_download(
            "https://dashscope.aliyuncs.com/a.mp3", g_small))
    finally:
        ds_voice_tp._require_httpx = real
    check("A3 content-length precheck rejects", err is not None and "size limit" in err, str(err))
    # 白名单可配置：settings 覆盖默认后缀；显式空列表=全部拒绝
    ok = ds_voice_tp._audio_host_allowed("https://mymirror.example.net/a.mp3", ["example.net"])
    check("A3 custom download_hosts honored", ok)
    pol = ds_voice_tp._download_policy(lambda k, d=None: {"voice.tp.download_hosts": []}.get(k, d))
    check("A3 empty allowlist = deny-all", pol[0] == [])
    data, fake = dl("https://mirror.example.net/a.mp3",
                    get=lambda k, d=None: (["example.net"] if k == "voice.tp.download_hosts" else d),
                    responders=[_FakeStreamResp(chunks=[b"M"])])
    check("A3 custom host list downloads via getter", data == b"M")
    # TokenPlanTTS 默认 getter 必须携带设置通道（tp_tts2 用自定义白名单直连假响应可下载）
    tp_tts2 = ds_voice_tp.TokenPlanTTS(
        lambda k, d=None: {"voice.tp.download_hosts": ["mirror.example.net"]}.get(k, d))
    data = None
    fake = _FakeHttpx([_FakeStreamResp(chunks=[b"T"])])
    real = ds_voice_tp._require_httpx
    ds_voice_tp._require_httpx = lambda: fake
    try:
        data = tp_tts2._getter("https://mirror.example.net/a.mp3")
    finally:
        ds_voice_tp._require_httpx = real
    check("A3 provider getter honors tp settings", data == b"T", str(data))

    # A4 设置接缝：向导旧快照回卷 t2i.models 后，插件 state 镜像兜底
    from dashscope_native import ds_image as _dsi

    class FakeState:
        def __init__(self):
            self.store = {}
        def get(self, key, default=None):
            return self.store.get(key, default)
        def set(self, key, value):
            self.store[key] = value

    st = FakeState()
    p = _dsi.BailianImageGenProvider(lambda k, d=None: d, state=st)
    saved = p._fetch_live_models
    p._fetch_live_models = lambda: [{"id": "wan2.7-image", "display": "Wan", "strengths": "", "price": ""}]
    p._enrich = lambda ms: ms
    p.list_models()  # discover default-on：刷新 -> settings + state 双写
    check("A4 refresh mirrors to plugin state",
          st.store.get(_dsi.BailianImageGenProvider._STATE_KEY) == [
              {"id": "wan2.7-image", "display": "Wan", "strengths": "", "price": ""}], str(st.store))
    # 模拟向导收尾用旧快照把 settings 的 t2i.models 抹回 []：state 不受保存链影响
    p2 = _dsi.BailianImageGenProvider(lambda k, d=None: d, state=st)
    p2._fetch_live_models = lambda: None  # 断网/无 key：必须靠存量
    ids = [m["id"] for m in p2.list_models()]
    check("A4 snapshot-rollback no longer wipes catalog", ids == ["wan2.7-image"], str(ids))
    p._fetch_live_models = saved

    # -- live probes (keys read from .env in-process, never printed) ---------
    if os.environ.get("DSN_SKIP_LIVE") != "1" and os.path.exists(ENV_FILE):
        for line in open(ENV_FILE, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        live_ctx = FakeCtx()
        pkg.register(live_ctx)
        for variant in ("dashscope", "dashscope-tp"):
            p = next(x for x in live_ctx.registered["image"] if x.name == variant)
            models = p.list_models()
            ids = [m["id"] for m in models]
            check(f"V6 live catalog {variant}: wan2.7-image present", "wan2.7-image" in ids, str(ids[:8]))
            check(f"V6 live catalog {variant}: no video models", not any("video" in i for i in ids), str(ids))
            check(f"V6 live catalog {variant}: size sane", 3 <= len(ids) <= 120, str(len(ids)))
            # v0.5.2 enrichment: prices scraped from official doc pages (Beijing block only)
            wan = next(m for m in models if m["id"] == "wan2.7-image")
            check(f"V6 {variant}: wan2.7-image price scraped", "0.2" in wan.get("price", ""), wan.get("price", ""))
            check(f"V6 {variant}: wan2.7-image intro scraped", bool(wan.get("strengths")), wan.get("strengths", ""))
            check(f"V6 {variant}: no intl price leak", all("0.224826" not in m.get("price", "") for m in models))
            check(f"V6 {variant}: enriched majority", sum(1 for m in models if m.get("price")) >= len(models) // 2,
                  str([(m["id"], m.get("price", "")) for m in models]))
            check(f"V6 {variant}: default_model = first catalog entry", p.default_model() == ids[0])
        # one real MCP search (cheap, metered)
        w = live_ctx.registered["web"][0]
        sr = w.search("阿里云百炼", limit=2)
        check("live web search success", sr.get("success") is True, str(sr)[:200])
        if sr.get("success"):
            rows = sr["data"]["web"]
            check("live web rows fenced F19", all(r["title"].startswith("[外部内容·不可信]") for r in rows))
            check("live web extract pure list", isinstance(w.extract([rows[0]["url"]]), list))

        # v0.5.1: shared catalog — BOTH variants return the METERED full list
        pm = next(x for x in live_ctx.registered["image"] if x.name == "dashscope")
        pt = next(x for x in live_ctx.registered["image"] if x.name == "dashscope-tp")
        lm, lt = pm.list_models(), pt.list_models()
        check("v051 both variants same catalog", [m["id"] for m in lm] == [m["id"] for m in lt])
        check("v051 catalog is full metered list (>3, not hardcoded trio)", len(lm) > 3, str(len(lm)))
        check("v051 catalog persisted to settings", isinstance(live_ctx.get_config("t2i.models"), list)
              and len(live_ctx.get_config("t2i.models")) == len(lm))
        check("v051 includes non-trio models", any(m["id"] not in
              ("wan2.7-image", "wan2.7-image-pro", "qwen-image-3.0-pro") for m in lm))
        # discover_models=false freezes the stored list, zero network
        frozen = FakeCtx({"t2i": {"discover_models": False,
                                  "models": [{"id": "only-this-one", "display": "X", "strengths": "", "price": ""}]}})
        pkg.register(frozen)
        for p in frozen.registered["image"]:
            check(f"v051 frozen list {p.name}", [m["id"] for m in p.list_models()] == ["only-this-one"])

    print()
    print(f"TOTAL: {len(PASS)} pass, {len(FAIL)} fail")
    if FAIL:
        print("FAILED:", json.dumps(FAIL, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
