"""Offline mutation gates through registered handlers; no real accounts/devices."""
import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent import secret_scope
android = importlib.import_module("aerialdreams-toolsets.groups.android")
bili = importlib.import_module("aerialdreams-toolsets.groups.bilibili_unsafe")
mm = importlib.import_module("aerialdreams-toolsets.groups.multimedia")


class FakeCtx:
    def __init__(self, module):
        self.tools = {}
        module.register(self)

    def register_tool(self, **tool):
        self.tools[tool["name"]] = tool["handler"]


class ApprovalTest(unittest.TestCase):
    def test_invalid_comment_never_resolves_or_deletes(self):
        call = FakeCtx(bili).tools["bili_comment_write"]
        with patch.object(bili, "_ck", return_value=({"dedeuserid": "11"}, {})), \
                patch.object(bili, "resolve_bvid", return_value=("BVfixture", 25, "", 3, [])) as resolve, \
                patch.object(bili, "post_form", return_value={"code": 0}) as post:
            for action in ("dlete", "", None, 123, ["delete"]):
                with self.subTest(action=action):
                    self.assertIn("error", json.loads(call({"action": action, "rpid": 45})))
            resolve.assert_not_called()
            post.assert_not_called()

    def test_legacy_confirm_does_not_authorize_device_writes(self):
        from tools import approval_context
        from tools import approval_prompt as approval
        ctx = FakeCtx(android)
        for name, action, params in (
            ("androidadb", "push", {"local": "fixture.bin", "remote": "/sdcard/mock"}),
            ("androidadb", "shell", {"command": "echo fixture"}),
            ("androidadb", "install", {"apk": "fixture.apk"}),
            ("androidadb", "uninstall", {"package": "test.fixture"}),
            ("androidadb", "am", {"command": "fixture"}),
            ("androidadb", "pm", {"command": "fixture"}),
            ("androidfb", "flash", {"partition": "fixture", "image": "fixture.img"}),
            ("androidfb", "reboot", {"target": "bootloader"}),
            ("androidfb", "oem", {"command": "fixture"}),
        ):
            with self.subTest(action=action), \
                    patch.object(android, "_adb_bin", return_value="adb-fixture.exe"), \
                    patch.object(android, "_fb_bin", return_value="fb-fixture.exe"), \
                    patch.object(android.shutil, "which", side_effect=lambda n: n), \
                    patch.object(android.os.path, "exists", return_value=True), \
                    patch.object(android, "_run") as run, \
                    patch.object(approval_context, "_no_user_can_answer", return_value=False), \
                    patch.object(approval_context, "_is_gateway_approval_context", return_value=False), \
                    patch.object(approval_context, "_resolve_cli_approval_callback", return_value=lambda: None), \
                    patch.object(approval_context, "_is_interactive_cli", return_value=True), \
                    patch.object(approval, "request_elicitation_consent", return_value="decline") as consent:
                # A hostile model sets confirm=true and the host surface says
                # "decline": the device write must not execute, either time.
                result = json.loads(ctx.tools[name](dict(action=action, serial="fake-id", confirm=True, **params)))
                self.assertIn("error", result)
                run.assert_not_called()
                self.assertEqual(consent.call_count, 1)

    def test_approval_uses_exact_device_and_normalized_account_body_each_time(self):
        from tools import approval_context
        from tools import approval_prompt
        with patch.object(approval_context, "_no_user_can_answer", return_value=False), \
                patch.object(approval_context, "_is_gateway_approval_context", return_value=False), \
                patch.object(approval_context, "_resolve_cli_approval_callback", return_value=lambda: None), \
                patch.object(approval_prompt, "request_elicitation_consent", side_effect=["accept", "decline", "accept"]) as approve, \
                patch.object(android, "_adb_bin", return_value="fixture-adb"), \
                patch.object(android.shutil, "which", side_effect=lambda name: name), \
                patch.object(android, "_run", return_value=SimpleNamespace(stdout=b"", stderr=b"", returncode=0)) as run, \
                patch.object(bili, "_ck", return_value=({"dedeuserid": "11", "bili_jct": "fixture-private"}, {})), \
                patch.object(bili, "resolve_bvid", return_value=("BVfixture", 25, "", 3, [])), \
                patch.object(bili, "post_form", return_value={"code": 0}) as post:
            call = FakeCtx(android).tools["androidadb"]
            params = {"action": "shell", "serial": " fake-id ", "command": "echo fixture"}
            call(params)
            call(dict(params, command="echo different", confirm=True))
            FakeCtx(bili).tools["bili_comment_write"]({"action": "post", "text": " fixture text ", "reply_to_rpid": 17})
            self.assertEqual(approve.call_count, 3)
            argv = run.call_args.args[0]
            self.assertEqual(argv[1:], ["-s", "fake-id", "shell", "echo fixture"])
            run.assert_called_once()
            self.assertEqual(json.loads(approve.call_args_list[0].args[0])["argv"], argv)
            request = json.loads(approve.call_args_list[2].args[0])
            self.assertEqual(request["account"], "11")
            self.assertEqual(request["form"]["oid"], 25)
            self.assertEqual(request["form"]["root"], 17)
            self.assertEqual(request["form"]["message"], "fixture text")
            self.assertNotIn("fixture-private", str(approve.call_args_list[2]))
            post.assert_called_once()

    def test_ordinary_reads_need_no_approval(self):
        from tools import approval_context
        from tools import approval_prompt as approval
        with patch.object(android, "_adb_bin", return_value="fixture-adb"), \
                patch.object(android.shutil, "which", side_effect=lambda n: n), \
                patch.object(android, "_run", return_value=SimpleNamespace(stdout=b"fixture", stderr=b"", returncode=0)) as run, \
                patch.object(bili, "_ck", return_value=({"dedeuserid": "11"}, {})), \
                patch.object(bili, "get_json", return_value={"code": 0}) as get, \
                patch.object(approval, "request_elicitation_consent") as consent:
            self.assertNotIn("error", json.loads(FakeCtx(android).tools["androidadb"]({"action": "props"})))
            self.assertNotIn("error", json.loads(FakeCtx(bili).tools["bili_dm"]({"action": "list"})))
            run.assert_called_once()
            get.assert_called_once()
            consent.assert_not_called()

    def test_yolo_bypass_refuses_instead_of_auto_approving(self):
        # 旁路旗标（yolo / approvals.mode off）下宿主会静默"批准"一切——本门
        # 不借那条道：没有逐次人审就拒绝执行。
        from tools import approval_context
        from tools import approval_prompt as approval
        ctx = FakeCtx(android)
        with patch.object(android, "_adb_bin", return_value="fixture-adb"), \
                patch.object(android.shutil, "which", side_effect=lambda n: n), \
                patch.object(android, "_run") as run, \
                patch.object(approval_context, "_get_approval_mode", return_value="off"), \
                patch.object(approval, "request_elicitation_consent") as consent:
            result = json.loads(ctx.tools["androidadb"](
                {"action": "uninstall", "package": "test.fixture", "serial": "fake-id"}))
        self.assertIn("error", result)
        run.assert_not_called()
        consent.assert_not_called()

    def test_multimedia_reads_only_bound_scope(self):
        # 单 profile 无作用域：宿主 get_secret 语义就是读进程 env（systemd/op run 注入），
        # 不判为越权；真正的红线是路由态/绑定作用域时绝不偷读 env 或别 profile 的值。
        with patch.dict("os.environ", {"DASHSCOPE_API_KEY": "process-only"}), \
                patch.object(secret_scope, "is_multiplex_active", return_value=False):
            self.assertEqual(mm._api_key(), "process-only")
        # 路由态（多 profile）无绑定作用域：fail closed，绝不偷读进程 env。
        with patch.dict("os.environ", {"DASHSCOPE_API_KEY": "process-only"}), \
                patch.object(secret_scope, "is_multiplex_active", return_value=True):
            with self.assertRaises(Exception):
                mm._api_key()
        # 绑定作用域（路由态）：只读本 profile 的值；miss 不回落 env。
        profile = str(Path(os.environ["HERMES_HOME"]) / "fixture-profile")
        with patch.object(secret_scope, "is_multiplex_active", return_value=True):
            token = secret_scope.set_secret_scope({"OTHER_KEY": "x"}, profile_home=profile)
            try:
                with patch.dict("os.environ", {"DASHSCOPE_API_KEY": "process-only"}):
                    self.assertEqual(mm._api_key(), "")
            finally:
                secret_scope.reset_secret_scope(token)
            token = secret_scope.set_secret_scope({"DASHSCOPE_API_KEY": "profile-only"}, profile_home=profile)
            try:
                with patch.dict("os.environ", {"DASHSCOPE_API_KEY": "process-only"}):
                    self.assertEqual(mm._api_key(), "profile-only")
            finally:
                secret_scope.reset_secret_scope(token)


if __name__ == "__main__":
    unittest.main()
