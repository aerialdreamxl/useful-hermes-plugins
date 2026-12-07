"""Regression: the LLM-only rename must not leak into other registries."""
import importlib
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_v05 import FakeCtx, load_plugin, names


class ProviderNameScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pkg = load_plugin()
        cls.ctx = FakeCtx()
        cls.pkg.register(cls.ctx)

    def test_non_chat_registries_keep_dashscope_names(self):
        expected = {
            "tts": ["dashscope", "dashscope-tp"],
            "stt": ["dashscope", "dashscope-tp"],
            "image": ["dashscope", "dashscope-tp"],
            "web": ["dashscope"],
        }
        for kind, wanted in expected.items():
            with self.subTest(registry=kind):
                self.assertEqual(names(self.ctx, kind), wanted)

    def test_chat_transport_and_profile_keep_aliyun_name(self):
        ds_profile = importlib.import_module("dashscope_native.ds_profile")
        ds_transport = importlib.import_module("dashscope_native.ds_transport")

        self.assertEqual(ds_transport.API_MODE, "aliyun-maas-models")
        self.assertEqual(ds_profile.PROFILE_NAME, "aliyun-maas-models")
        self.assertEqual(ds_profile.DashScopeNativeProfile.api_mode, "aliyun-maas-models")


if __name__ == "__main__":
    unittest.main()
