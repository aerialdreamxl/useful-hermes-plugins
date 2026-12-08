"""Offline tests for nested Bilibili settings and read-only cookie imports."""
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
root = importlib.import_module("aerialdreams-toolsets")
normal = importlib.import_module("aerialdreams-toolsets.groups.bilibili")
unsafe = importlib.import_module("aerialdreams-toolsets.groups.bilibili_unsafe")
auth = importlib.import_module("aerialdreams-toolsets.common.auth")
config = importlib.import_module("aerialdreams-toolsets.common.config")


class PluginCtx:
    def __init__(self, settings):
        self.settings = settings
        self.manifest = SimpleNamespace(name="aerialdreams-toolsets")
        self.hermes_home = r"D:\fixture-home"
        self.set_calls = []

    def get_config(self, key, default=None):
        cur = self.settings
        for part in key.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set_config(self, key, value):
        self.set_calls.append((key, value))
        cur = self.settings
        parts = key.split(".")
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value

    def register_system_prompt_section(self, *args, **kwargs):
        return None


class BilibiliAuthConfigTest(unittest.TestCase):
    def tearDown(self):
        config.set_settings({})

    def test_nested_settings_expand_without_losing_explicit_false(self):
        config.set_settings({"bilibili.cookie_json_path": "", "bilibili.unsafe_enabled": False})
        self.assertEqual(config.cfg("bilibili.cookie_json_path", "bad"), "")
        self.assertIs(config.cfg("bilibili.unsafe_enabled", True), False)

    def test_relative_cookie_path_is_anchored_to_hermes_home(self):
        with tempfile.TemporaryDirectory(dir=r"D:\01-AI\Hermes-Agent\Data\cache\scratch") as home:
            config.set_home(home)
            config.set_settings({"bilibili.cookie_json_path": "cookies/account.json"})
            path = Path(home) / "cookies" / "account.json"
            self.assertEqual(auth.cookie_json_path(), str(path))
            path.parent.mkdir()
            path.write_text(json.dumps({"SESSDATA": "fake-session"}), encoding="utf-8")
            self.assertEqual(auth.load_cred()["sessdata"], "fake-session")
            config.set_settings({"bilibili.cookie_json_path": str(path)})
            self.assertEqual(auth.cookie_json_path(), str(path))

    def test_external_cookie_formats_and_full_header(self):
        samples = [
            [{"name": "SESSDATA", "value": "fake-session"},
             {"name": "bili_jct", "value": "fake-csrf"},
             {"name": "DedeUserID", "value": "25"},
             {"name": "_uuid", "value": "fake-device"}],
            {"cookies": [{"name": "SESSDATA", "value": "fake-session"},
                         {"name": "DedeUserID", "value": "25"}]},
            {"SESSDATA": "fake-session", "DedeUserID__ckMd5": "fake-md5"},
            {"cookie": "SESSDATA=fake-session; bili_jct=fake-csrf; buvid3=fake-device"},
        ]
        with tempfile.TemporaryDirectory(dir=r"D:\01-AI\Hermes-Agent\Data\cache\scratch") as tmp:
            path = Path(tmp) / "cookies.json"
            for sample in samples:
                with self.subTest(type=type(sample).__name__, keys=list(sample) if isinstance(sample, dict) else "list"):
                    path.write_text(json.dumps(sample), encoding="utf-8")
                    with patch.object(auth, "cookie_json_path", return_value=str(path)):
                        cred = auth.load_cred()
                    self.assertEqual(cred["sessdata"], "fake-session")
                    header = auth.cookie_header(cred)
                    self.assertIn("SESSDATA=fake-session", header)
                    self.assertTrue(header)

    def test_invalid_external_path_never_falls_back_to_qr_credential(self):
        with patch.object(auth, "cookie_json_path", return_value=r"D:\missing\cookies.json"), \
                patch.object(auth, "cred_path", side_effect=AssertionError("must not fall back")):
            self.assertIsNone(auth.load_cred())
            _cred, message = auth.require_cred()
        self.assertIn("bilibili.cookie_json_path", message)
        self.assertIn("Cookie JSON", message)

    def test_recommend_uses_account_only_when_cookie_path_is_configured(self):
        item = {"goto": "av", "bvid": "BV1fixture", "id": 25, "title": "fixture",
                "owner": {"name": "owner"}, "stat": {}, "is_followed": 1}
        with patch.object(normal.auth, "cookie_json_path", return_value=r"D:\fixture\cookies.json"), \
                patch.object(normal.auth, "load_cred", return_value={"sessdata": "fake-private"}), \
                patch.object(normal.auth, "headers", return_value={"Cookie": "redacted"}), \
                patch.object(normal, "get_json", return_value={"code": 0, "data": {"item": [item]}}) as get:
            result = json.loads(normal._recommend({"size": 1}))
        self.assertEqual(result["source"], "homepage_web_account")
        self.assertEqual(get.call_args.kwargs["headers"], {"Cookie": "redacted"})
        self.assertEqual(result["recommendations"][0]["is_followed"], 1)

    def test_invalid_configured_cookie_does_not_silently_fetch_anonymous(self):
        with patch.object(normal.auth, "cookie_json_path", return_value=r"D:\missing\cookies.json"), \
                patch.object(normal.auth, "load_cred", return_value=None), \
                patch.object(normal.auth, "require_cred", return_value=(None, "fixture login error")), \
                patch.object(normal, "get_json") as get:
            result = json.loads(normal._recommend({}))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "fixture login error")
        get.assert_not_called()

    def test_read_tools_moved_and_write_tools_stay_unsafe(self):
        normal_names = {row[0] for row in normal._TOOLS}
        unsafe_names = {row[0] for row in unsafe._TOOLS}
        moved = {"bili_dynamic", "bili_history", "bili_subtitle_ai"}
        self.assertEqual(len(normal_names), 16)
        self.assertEqual(len(unsafe_names), 10)
        self.assertTrue(moved <= normal_names)
        self.assertFalse(moved & unsafe_names)
        self.assertTrue({"bili_interact", "bili_comment_write", "bili_follow"} <= unsafe_names)

    def test_unsafe_enabled_is_the_only_unsafe_registration_gate(self):
        base = {"group_bilibili_enabled": False, "group_multimedia_enabled": False,
                "group_desktop_enabled": False, "group_android_enabled": False}
        for flag, expected in ((False, False), (True, True), ("false", False)):
            with self.subTest(flag=flag):
                ctx = PluginCtx(dict(base, bilibili={"unsafe_enabled": flag}))
                loaded = []
                module = SimpleNamespace(register=lambda _ctx: None)
                with patch.object(root, "_config_fallback", side_effect=lambda key, default=None: default), \
                        patch.object(root.importlib, "import_module",
                                     side_effect=lambda name, package: loaded.append(name) or module):
                    root.register(ctx)
                self.assertEqual((".groups.bilibili_unsafe" in loaded), expected)

    def test_new_defaults_seed_once_and_preserve_explicit_values(self):
        base = {"group_bilibili_enabled": False, "group_multimedia_enabled": False,
                "group_desktop_enabled": False, "group_android_enabled": False}
        module = SimpleNamespace(register=lambda _ctx: None)
        with patch.object(root, "_config_fallback", side_effect=lambda key, default=None: default), \
                patch.object(root.importlib, "import_module", return_value=module):
            first = PluginCtx(dict(base))
            root.register(first)
            self.assertEqual(first.settings["bilibili"],
                             {"cookie_json_path": "", "unsafe_enabled": False})
            self.assertIs(first.settings["group_remotes_enabled"], False)
            self.assertIs(first.settings["group_xiaohongshu_enabled"], False)
            self.assertIs(first.settings["group_commerce_enabled"], True)
            self.assertEqual(first.settings["commerce"],
                             {"jd_enabled": True, "taobao_enabled": False,
                              "goofish_enabled": False, "liandong_enabled": True})
            self.assertEqual(first.settings["asr_wait_seconds"], 300)
            saved = {key for key, _value in first.set_calls}
            self.assertIn("group_remotes_enabled", saved)
            self.assertIn("asr_wait_seconds", saved)
            self.assertIn("xiaohongshu.cookie_json_path", saved)
            self.assertIn("commerce.liandong_enabled", saved)

            complete = dict(base, **root._SETTING_DEFAULTS)
            complete["bilibili"] = {"cookie_json_path": "", "unsafe_enabled": False}
            complete["xiaohongshu"] = {"cookie_json_path": ""}
            complete["commerce"] = {
                key.split(".", 1)[1]: value for key, value in root._SETTING_DEFAULTS.items()
                if key.startswith("commerce.")}
            for key in ("bilibili.cookie_json_path", "bilibili.unsafe_enabled",
                        "xiaohongshu.cookie_json_path", "commerce.jd_enabled",
                        "commerce.taobao_enabled", "commerce.goofish_enabled",
                        "commerce.liandong_enabled"):
                complete.pop(key, None)
            second = PluginCtx(complete)
            root.register(second)
            self.assertEqual(second.set_calls, [])

            explicit = dict(complete, group_commerce_enabled=False, asr_wait_seconds=0)
            third = PluginCtx(explicit)
            root.register(third)
            self.assertIs(third.settings["group_commerce_enabled"], False)
            self.assertEqual(third.settings["asr_wait_seconds"], 0)
            self.assertEqual(third.set_calls, [])

    def test_new_modules_share_group_gates(self):
        settings = {"group_bilibili_enabled": False, "group_bilibili_unsafe_enabled": False,
                    "bilibili": {"unsafe_enabled": False}, "group_multimedia_enabled": False,
                    "group_desktop_enabled": True, "group_android_enabled": True,
                    "group_remotes_enabled": False, "group_xiaohongshu_enabled": False,
                    "group_commerce_enabled": True}
        loaded = []
        module = SimpleNamespace(register=lambda _ctx: None)
        with patch.object(root, "_config_fallback", side_effect=lambda key, default=None: default), \
                patch.object(root.importlib, "import_module",
                             side_effect=lambda name, package: loaded.append(name) or module):
            root.register(PluginCtx(settings))
        self.assertTrue({".groups.desktop_record", ".groups.android_use", ".groups.commerce"} <= set(loaded))
        self.assertFalse({".groups.remotes", ".groups.xiaohongshu"} & set(loaded))


if __name__ == "__main__":
    unittest.main()
