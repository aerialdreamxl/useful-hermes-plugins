"""防御性修复批次回归（2026-12-08，全部离线、零真实网络、零真实密钥）。

覆盖四组修复（对应 README「2026-12-08 防御性修复」节）：
  D1 Token Plan 凭证 fail-fast：缺 TP key 提前拒绝（零网络、不自动借按量 key）
  D2 响应读取限额：urllib/httpx 各读取点流式边读边计数，超限响亮报错
  D3 TTS 输出不静默覆盖：已存在的目标文件不截断，改道旁路新文件并如实返回
  D4 TTS 写盘符合宿主输出授权：复用 agent.file_safety / utils.path_safety 同一套闸

按本测试所在树加载插件包（RED 跑 before 快照、GREEN 跑 repair 工作树，两树独立）。
FakeCtx 本地自带（不 import test_v05——那份写死了生产插件路径，离线回归不得借用）。
运行：宿主 venv python -B -m unittest tests.test_defensive_hardening -v
（HERMES_HOME/TMPDIR 指向独有 scratch，PYTHONPATH 指向宿主仓只读源码。）
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
REPO = r"D:/01-AI/Hermes-Agent/Data/hermes-agent"
if REPO not in sys.path:
    sys.path.insert(0, REPO)


def load_plugin(here):
    spec = importlib.util.spec_from_file_location(
        "dashscope_native", os.path.join(here, "__init__.py"),
        submodule_search_locations=[here])
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dashscope_native"] = mod
    spec.loader.exec_module(mod)
    return mod


pkg = load_plugin(PLUGIN_DIR)
from dashscope_native import ds_image, ds_settings, ds_voice, ds_voice_tp, ds_web


class FakeCtx:
    """ctx.get_config/set_config 的点分键嵌套字典仿真（同 test_v05，独立副本）。"""

    def __init__(self, settings=None):
        self.settings = settings if settings is not None else {}
        self.registered = {"tts": [], "stt": [], "image": [], "web": []}
        self.writes = []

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


def _tp_image_provider(get_setting):
    """tp=True 的图像 provider（不触发按量目录刷新，纯 generate 路径测试用）。"""
    return ds_image.BailianImageGenProvider(get_setting, tp=True)


class Response(io.BytesIO):
    """urlopen 假响应：read(n) 语义与真 HTTPResponse 一致（io.BytesIO 原生支持）。"""

    def __init__(self, data=b"", headers=None):
        super().__init__(data)
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v


def _scoped(**secrets):
    return patch.object(ds_settings, "scoped_secret", side_effect=lambda n: secrets.get(n, ""))


# ---------------------------------------------------------------------------
# D1: Token Plan 凭证 fail-fast（不自动借按量 key）
# ---------------------------------------------------------------------------
class TokenPlanKeyFailFastTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeCtx({"model_api_mode": {"enabled": False}})
        pkg.register(self.ctx)
        self.tts = next(p for p in self.ctx.registered["tts"] if p.name == "dashscope-tp")
        self.getter = self.ctx.get_config
        self.calls = []

    def _poster(self, url, headers, payload):
        self.calls.append((url, dict(headers), payload))
        return {"output": {"audio": {"url": "https://x.aliyuncs.com/a.mp3"}}}

    def test_missing_tp_key_refused_before_any_network_even_with_metered_key(self):
        # 按量 key 在位也不许借：缺 TP key 必须在发第一包之前响亮拒绝。
        with _scoped(DASHSCOPE_API_KEY="fake-metered"), \
                patch.object(ds_voice_tp, "make_poster", return_value=self._poster):
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
                out = os.path.join(td, "a.mp3")
                with self.assertRaises(RuntimeError) as cm:
                    self.tts.synthesize("hello", out)
        self.assertIn("DASHSCOPE_TOKEN_PLAN_API_KEY", str(cm.exception))
        self.assertEqual(self.calls, [])  # 零网络
        self.assertFalse(os.path.exists(out))

    def test_resolve_key_never_falls_back_to_metered_env(self):
        with _scoped(DASHSCOPE_API_KEY="fake-metered"):
            with self.assertRaises(RuntimeError):
                ds_voice_tp._resolve_key(self.getter)

    def test_is_available_false_when_only_metered_key_present(self):
        with _scoped(DASHSCOPE_API_KEY="fake-metered"):
            self.assertFalse(self.tts.is_available())

    def test_explicit_anthropic_optin_still_honored(self):
        # F20 既有语义回归锁：显式开关打开时 ANTHROPIC_AUTH_TOKEN 兜底照旧生效。
        with _scoped(ANTHROPIC_AUTH_TOKEN="fake-anthropic"), \
                patch.dict(os.environ, {"DASHSCOPE_VOICE_ALLOW_ANTHROPIC_TOKEN": "1"}):
            key, source = ds_voice_tp._resolve_key(self.getter)
        self.assertEqual(key, "fake-anthropic")
        self.assertIn("ANTHROPIC_AUTH_TOKEN", source)


# ---------------------------------------------------------------------------
# D2: 响应读取限额（流式边读边计数；Content-Length 可缺可假）
# ---------------------------------------------------------------------------
class BoundedResponseReadTest(unittest.TestCase):
    def test_web_mcp_body_read_is_bounded(self):
        # MCP 响应体超过上限：必须响亮报错（净化后），不得整包缓冲。
        web = ds_web.DashScopeWebSearchProvider(lambda k, d=None: d)
        big = b"x" * (ds_web.MCP_RESPONSE_MAX_BYTES + 4096)
        with _scoped(DASHSCOPE_API_KEY="fake-metered"), \
                patch("urllib.request.urlopen", return_value=Response(big)):
            with self.assertRaises(RuntimeError) as cm:
                web.mcpPost("https://dashscope.aliyuncs.com/api/v1/mcps/EnhancedSearch/mcp",
                            {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, None, 5)
        self.assertIn("limit", str(cm.exception).lower())

    def test_web_mcp_normal_body_still_parses(self):
        # 回归锁：限额内的正常裸 JSON / SSE 两种形态照常解析。
        web = ds_web.DashScopeWebSearchProvider(lambda k, d=None: d)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode()
        with _scoped(DASHSCOPE_API_KEY="fake-metered"), \
                patch("urllib.request.urlopen", return_value=Response(body, {"mcp-session-id": "s1"})):
            sid, result = web.mcpPost("https://x.invalid/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, None, 5)
        self.assertEqual(sid, "s1")
        self.assertEqual(result, {"jsonrpc": "2.0", "id": 1, "result": {}})

    def test_image_generate_body_read_is_bounded(self):
        img = _tp_image_provider(lambda k, d=None: d)
        img._stored_models = lambda: [{"id": "wan2.7-image", "display": "W", "strengths": "", "price": ""}]
        big = b"y" * (ds_image.GENERATE_RESPONSE_MAX_BYTES + 4096)
        with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"), \
                patch("urllib.request.urlopen", return_value=Response(big)):
            r = img.generate("a cat", "square", model="wan2.7-image")
        self.assertIs(r.get("success"), False)
        self.assertIn("limit", str(r.get("error", "")).lower())

    def test_image_http_error_body_read_is_bounded(self):
        # 错误体同样不可信：exc.read() 必须限额——只许读 limit+1 字节，不许整包缓冲。
        img = _tp_image_provider(lambda k, d=None: d)
        img._stored_models = lambda: [{"id": "wan2.7-image", "display": "W", "strengths": "", "price": ""}]

        class TrackedBody(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.max_read_arg = None

            def read(self, n=-1):
                self.max_read_arg = n if self.max_read_arg is None else max(self.max_read_arg, n)
                return super().read(n)

        body = TrackedBody(b"z" * 10_000_000)
        err = urllib.error.HTTPError("https://x.invalid/", 500, "boom", {}, body)
        with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"), \
                patch("urllib.request.urlopen", side_effect=err):
            r = img.generate("a cat", "square", model="wan2.7-image")
        self.assertIs(r.get("success"), False)
        self.assertIn("HTTP 500", str(r.get("error", "")))
        self.assertLess(len(str(r.get("error", ""))), 2000)  # 净化截断仍在
        # 读操作必须有界（n>0 且不超过错误体上限+1），不得 read() 整包
        self.assertIsNotNone(body.max_read_arg)
        self.assertGreater(body.max_read_arg, 0)
        self.assertLessEqual(body.max_read_arg, ds_image.ERROR_BODY_MAX_BYTES + 1)

    def test_tp_poster_json_body_read_is_bounded(self):
        # httpx 响应体限额：iter_bytes 流式计数，超限异常穿透 with 断连。
        post = ds_voice_tp.make_poster(lambda k, d=None: d)

        class FakeResp:
            status_code = 200
            headers = {}
            encoding = "utf-8"

            def __init__(self):
                self.closed = False
                self.chunks_yielded = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.closed = True
                return False

            def iter_bytes(self):
                for _ in range((ds_voice_tp.RESPONSE_MAX_BYTES // 65536) + 4):
                    self.chunks_yielded += 1
                    yield b"w" * 65536

            @property
            def text(self):
                raise AssertionError("must not buffer whole body via .text")

        fake_resp = FakeResp()

        class FakeHttpx:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                return fake_resp

        with patch.object(ds_voice_tp, "_require_httpx", return_value=FakeHttpx()):
            with self.assertRaises(RuntimeError) as cm:
                post("https://token-plan.invalid/api", {}, {"model": "m"})
        self.assertIn("limit", str(cm.exception).lower())
        self.assertTrue(fake_resp.closed)  # 超限断连

    def test_tp_poster_error_body_read_is_bounded(self):
        post = ds_voice_tp.make_poster(lambda k, d=None: d)

        class FakeResp:
            status_code = 502
            headers = {}
            encoding = "utf-8"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_bytes(self):
                yield b"e" * 65536
                yield b"e" * 65536

            @property
            def text(self):
                raise AssertionError("must not buffer whole error body via .text")

        class FakeHttpx:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                return FakeResp()

        with patch.object(ds_voice_tp, "_require_httpx", return_value=FakeHttpx()):
            with self.assertRaises(RuntimeError) as cm:
                post("https://token-plan.invalid/api", {}, {"model": "m"})
        self.assertIn("502", str(cm.exception))
        self.assertIn("不可信", str(cm.exception))  # F21 净化仍在


# ---------------------------------------------------------------------------
# D3: TTS 输出不静默覆盖
# ---------------------------------------------------------------------------
class TtsNoSilentOverwriteTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeCtx({"model_api_mode": {"enabled": False}})
        pkg.register(self.ctx)
        self.tp = next(p for p in self.ctx.registered["tts"] if p.name == "dashscope-tp")

    def test_existing_file_not_truncated_and_returned_path_is_real(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            target = os.path.join(td, "keep.mp3")
            Path(target).write_bytes(b"ORIGINAL-BYTES")
            poster = lambda url, headers, payload: {"output": {"audio": {"url": "https://x.aliyuncs.com/a.mp3"}}}
            getter = lambda url: b"NEW-AUDIO"
            with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"):
                tts = ds_voice_tp.TokenPlanTTS(self.ctx.get_config, poster=poster, getter=getter)
                written = tts.synthesize("hello", target)
            # 原文件必须原样健在（不截断、不覆盖）
            self.assertEqual(Path(target).read_bytes(), b"ORIGINAL-BYTES")
            # 返回的路径必须真实存在且装着新音频（宿主按返回值投递，改道必须如实）
            self.assertNotEqual(os.path.normcase(written), os.path.normcase(target))
            self.assertTrue(os.path.isfile(written))
            self.assertEqual(Path(written).read_bytes(), b"NEW-AUDIO")
            self.assertEqual(Path(written).suffix, ".mp3")

    def test_absent_target_writes_exact_path(self):
        # 回归锁：目标不存在时行为不变——写调用方给的原路径。
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            target = os.path.join(td, "fresh.mp3")
            poster = lambda url, headers, payload: {"output": {"audio": {"url": "https://x.aliyuncs.com/a.mp3"}}}
            with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"):
                tts = ds_voice_tp.TokenPlanTTS(self.ctx.get_config, poster=poster, getter=lambda u: b"AUDIO")
                written = tts.synthesize("hello", target)
            self.assertEqual(os.path.normcase(written), os.path.normcase(target))
            self.assertEqual(Path(target).read_bytes(), b"AUDIO")

    def test_metered_lane_audio_accumulation_is_bounded(self):
        # SDK 流式音频累积也要有界（镜像 TP 车道 AUDIO_DOWNLOAD_MAX_BYTES 语义）：
        # 超限响亮报错，不无限 join。常量钳小后假 client 吐超限 chunks。
        class FakeTtsHttp:
            def stream(self, text, **kw):
                class Chunk:
                    audio = b"Z" * 1024
                return iter([Chunk() for _ in range(8)])

        class FakeClient:
            class audio:
                class tts:
                    http = FakeTtsHttp()

        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            target = os.path.join(td, "bounded.mp3")
            tts = ds_voice.DashScopeTTS(self.ctx.get_config, client_factory=lambda: FakeClient())
            with patch.object(ds_voice, "AUDIO_MAX_BYTES", 4096):
                with self.assertRaises(RuntimeError) as cm:
                    tts.synthesize("hello", target, model="qwen3-tts-flash")
            self.assertIn("limit", str(cm.exception).lower())
            self.assertFalse(os.path.exists(target))

    def test_metered_lane_same_rule(self):
        # 按量车道（SDK 假 client）同一规则：已存在文件不静默覆盖。
        class FakeTtsHttp:
            def stream(self, text, **kw):
                class Chunk:
                    audio = b"METERED-AUDIO"
                return iter([Chunk()])

        class FakeClient:
            class audio:
                class tts:
                    http = FakeTtsHttp()

        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            target = os.path.join(td, "keep.mp3")
            Path(target).write_bytes(b"ORIGINAL")
            tts = ds_voice.DashScopeTTS(self.ctx.get_config, client_factory=lambda: FakeClient())
            written = tts.synthesize("hello", target, model="qwen3-tts-flash")
            self.assertEqual(Path(target).read_bytes(), b"ORIGINAL")
            self.assertNotEqual(os.path.normcase(written), os.path.normcase(target))
            self.assertEqual(Path(written).read_bytes(), b"METERED-AUDIO")


# ---------------------------------------------------------------------------
# D4: TTS 写盘符合宿主输出授权
# ---------------------------------------------------------------------------
class TtsHostWriteAuthorizationTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeCtx({"model_api_mode": {"enabled": False}})
        pkg.register(self.ctx)
        self.poster_calls = []

    def _tts(self):
        def poster(url, headers, payload):
            self.poster_calls.append(url)
            return {"output": {"audio": {"url": "https://x.aliyuncs.com/a.mp3"}}}
        with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"):
            return ds_voice_tp.TokenPlanTTS(self.ctx.get_config, poster=poster, getter=lambda u: b"A")

    def _expect_refused(self, path):
        tts = self._tts()
        with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"):
            with self.assertRaises((RuntimeError, ValueError)):
                tts.synthesize("hello", path)
        self.assertEqual(self.poster_calls, [])  # 拒绝在发网络请求之前

    def test_traversal_component_refused(self):
        base = os.path.join(os.environ.get("TMPDIR"), "tts_auth")
        self._expect_refused(os.path.join(base, "..", "escape.mp3"))

    def test_control_chars_refused(self):
        base = os.path.join(os.environ.get("TMPDIR"), "tts_auth")
        self._expect_refused(os.path.join(base, "bad\x00name.mp3"))

    def test_media_directive_refused(self):
        base = os.path.join(os.environ.get("TMPDIR"), "tts_auth")
        os.makedirs(base, exist_ok=True)
        # 文件名内嵌 MEDIA: 投递指令（Windows 合法文件名；宿主 _MEDIA_DIRECTIVE_RE 引号形态）
        self._expect_refused(os.path.join(base, "x MEDIA:'evil.mp3' y.mp3"))

    def test_host_denied_credential_path_refused(self):
        # 宿主 write-denied 名单（HERMES_HOME/.env）：与 tts_tool._resolve_output_base 同一把闸。
        home = os.environ.get("HERMES_HOME")
        self.assertTrue(home, "test harness must pin HERMES_HOME to scratch")
        self._expect_refused(os.path.join(home, ".env"))

    def test_normal_scratch_path_allowed(self):
        # 回归锁：正常 scratch 输出照常放行（闸不误伤）。
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as td:
            target = os.path.join(td, "ok.mp3")
            tts = self._tts()
            with _scoped(DASHSCOPE_TOKEN_PLAN_API_KEY="fake-tp"):
                written = tts.synthesize("hello", target)
            self.assertTrue(os.path.isfile(written))
            self.assertEqual(len(self.poster_calls), 1)


if __name__ == "__main__":
    unittest.main()