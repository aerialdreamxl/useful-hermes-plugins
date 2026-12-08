"""Offline gates for the aggregated androiduse tool; fake device, no real adb."""
import importlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
android = importlib.import_module("aerialdreams-toolsets.groups.android")
android_use = importlib.import_module("aerialdreams-toolsets.groups.android_use")


class FakeCtx:
    """Records toolset and refuses a duplicate tool name (registration must be unique)."""

    def __init__(self):
        self.tools = {}
        self.toolsets = {}

    def register_tool(self, **tool):
        if tool["name"] in self.tools:
            raise ValueError("duplicate tool name: %s" % tool["name"])
        self.tools[tool["name"]] = tool["handler"]
        self.toolsets[tool["name"]] = tool["toolset"]


class RegistrationTest(unittest.TestCase):
    def test_androiduse_registers_once_under_android_utils(self):
        ctx = FakeCtx()
        android.register(ctx)
        android_use.register(ctx)
        self.assertEqual(ctx.toolsets["androiduse"], "android-utils")
        self.assertEqual(len(ctx.tools), 3)
        schema_tool = android_use._TOOLS[0]
        self.assertEqual(schema_tool[0], "androiduse")
        props = schema_tool[2]
        self.assertEqual(props["action"]["enum"], ["tap", "swipe", "text", "key", "dump"])
        self.assertEqual(schema_tool[3], ["action", "serial"])
        self.assertNotIn("confirm", props)


class WriteGateTest(unittest.TestCase):
    """tap/swipe/text/key must route through android._run_write (per-call human approval)."""

    def _env(self, decision="accept"):
        """Fake adb + fake host approval seam around the REAL android._run_write.

        yields (raw_run, consent): raw_run is android._run (the process launch),
        consent is the host approval card. Nothing patches the write gate itself.
        """
        from contextlib import ExitStack
        from tools import approval_context
        from tools import approval_prompt
        done = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        stack = ExitStack()
        raw_run = stack.enter_context(patch.object(android, "_run", return_value=done))
        stack.enter_context(patch.object(android, "_adb_bin", return_value="fixture-adb"))
        stack.enter_context(patch.object(android.shutil, "which", side_effect=lambda n: n))
        stack.enter_context(patch.object(android.os.path, "exists", return_value=True))
        stack.enter_context(patch.object(approval_context, "_no_user_can_answer", return_value=False))
        stack.enter_context(patch.object(approval_context, "_is_gateway_approval_context", return_value=False))
        stack.enter_context(patch.object(approval_context, "_resolve_cli_approval_callback", return_value=lambda: None))
        stack.enter_context(patch.object(approval_context, "_is_interactive_cli", return_value=True))
        consent = stack.enter_context(patch.object(approval_prompt, "request_elicitation_consent", return_value=decision))
        return stack, raw_run, consent

    def test_tap_builds_final_argv_through_write_gate(self):
        handler = FakeCtx()
        android_use.register(handler)
        done = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        with patch.object(android, "_adb_bin", return_value="fixture-adb"), \
                patch.object(android.shutil, "which", side_effect=lambda n: n), \
                patch.object(android, "_run_write", return_value=done) as gate, \
                patch.object(android, "_run") as raw_run:
            result = json.loads(handler.tools["androiduse"](
                {"action": "tap", "serial": "fake-id", "x": 100, "y": 250}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["action"], "tap")
        gate.assert_called_once()
        tool, action, serial, argv = gate.call_args.args[:4]
        self.assertEqual((tool, action, serial), ("androiduse", "tap", "fake-id"))
        self.assertEqual(argv, ["fixture-adb", "-s", "fake-id", "shell", "input", "tap", "100", "250"])
        raw_run.assert_not_called()

    def test_unapproved_input_never_executes_even_with_confirm(self):
        handler = FakeCtx()
        android_use.register(handler)
        cases = (
            ("tap", {"x": 10, "y": 20}),
            ("swipe", {"x1": 10, "y1": 20, "x2": 30, "y2": 40}),
            ("text", {"text": "hello"}),
            ("key", {"key": "BACK"}),
        )
        for action, params in cases:
            for decision in ("decline", "accept"):
                with self.subTest(action=action, decision=decision):
                    stack, raw_run, consent = self._env(decision)
                    with stack:
                        result = json.loads(handler.tools["androiduse"](
                            dict(action=action, serial="fake-id", confirm=True, **params)))
                        # The model's confirm=True never reaches the approval card or the argv;
                        # only the host decision decides whether adb is launched.
                        if decision == "accept":
                            self.assertTrue(result["ok"])
                            raw_run.assert_called_once()
                        else:
                            self.assertFalse(result["ok"])
                            self.assertIn("error", result)
                            raw_run.assert_not_called()
                        consent.assert_called_once()
                        shown = json.loads(consent.call_args.args[0])
                        self.assertEqual(shown["action"], "androiduse." + action)
                        self.assertEqual(shown["argv"][1:4], ["-s", "fake-id", "shell"])
                        self.assertNotIn("confirm", shown)
                        if decision == "accept":
                            self.assertEqual(shown["argv"], raw_run.call_args.args[0])

    def test_unknown_or_missing_action_never_reaches_write_gate(self):
        handler = FakeCtx()
        android_use.register(handler)
        with patch.object(android, "_run_write") as gate, patch.object(android, "_run") as raw_run:
            for action in ("dlete", "", None, 123, ["tap"], "TAP;rm", "shell", "screenshot"):
                with self.subTest(action=action):
                    result = json.loads(handler.tools["androiduse"]({"action": action, "serial": "fake-id"}))
                    self.assertFalse(result["ok"])
                    self.assertIn("error", result)
            gate.assert_not_called()
            raw_run.assert_not_called()

    def test_missing_or_illegal_serial_rejected_for_every_action(self):
        handler = FakeCtx()
        android_use.register(handler)
        with patch.object(android, "_run_write") as gate, patch.object(android, "_run") as raw_run:
            for serial in ("", None, "  ", " id ", "-x", "-s", "--help", "a b", "id;rm", "id\n", "tab\tx", "x" * 65, 123):
                for action in ("tap", "swipe", "text", "key", "dump"):
                    with self.subTest(serial=serial, action=action):
                        result = json.loads(handler.tools["androiduse"](
                            {"action": action, "serial": serial, "x": 1, "y": 1,
                             "x1": 1, "y1": 1, "x2": 2, "y2": 2, "text": "a", "key": "BACK"}))
                        self.assertFalse(result["ok"])
            gate.assert_not_called()
            raw_run.assert_not_called()


class ValidationTest(unittest.TestCase):
    """Invalid coordinates / duration / text / key are refused before any approval or launch."""

    def setUp(self):
        from contextlib import ExitStack
        from tools import approval_context
        from tools import approval_prompt
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.raw_run = self.stack.enter_context(patch.object(android, "_run", return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b"")))
        self.stack.enter_context(patch.object(android, "_adb_bin", return_value="fixture-adb"))
        self.stack.enter_context(patch.object(android.shutil, "which", side_effect=lambda n: n))
        self.stack.enter_context(patch.object(android.os.path, "exists", return_value=True))
        self.stack.enter_context(patch.object(approval_context, "_no_user_can_answer", return_value=False))
        self.stack.enter_context(patch.object(approval_context, "_is_gateway_approval_context", return_value=False))
        self.stack.enter_context(patch.object(approval_context, "_resolve_cli_approval_callback", return_value=lambda: None))
        self.stack.enter_context(patch.object(approval_context, "_is_interactive_cli", return_value=True))
        self.consent = self.stack.enter_context(patch.object(approval_prompt, "request_elicitation_consent", return_value="accept"))
        handler = FakeCtx()
        android_use.register(handler)
        self.call = handler.tools["androiduse"]

    def _rejected(self, params):
        self.raw_run.reset_mock()
        self.consent.reset_mock()
        result = json.loads(self.call(dict(serial="fake-id", **params)))
        self.assertFalse(result["ok"], params)
        self.assertIn("error", result)
        self.raw_run.assert_not_called()
        self.consent.assert_not_called()
        # The error itself must not echo raw control characters.
        self.assertNotIn("\n", result["error"])

    def _argv(self, params):
        self.raw_run.reset_mock()
        result = json.loads(self.call(dict(serial="fake-id", **params)))
        self.assertTrue(result["ok"], result)
        self.raw_run.assert_called_once()
        return self.raw_run.call_args.args[0]

    def test_tap_rejects_non_bounded_coordinates(self):
        for bad in (-1, 10001, None, "abc", 1.5, True, "1;rm", "１２", [1], "0x10", "1e2", "", " 5 "):
            with self.subTest(x=bad):
                self._rejected({"action": "tap", "x": bad, "y": 10})
                self._rejected({"action": "tap", "x": 10, "y": bad})

    def test_tap_accepts_ints_and_digit_strings(self):
        self.assertEqual(self._argv({"action": "tap", "x": 0, "y": 10000})[-2:], ["0", "10000"])
        self.assertEqual(self._argv({"action": "tap", "x": "100", "y": 250})[-2:], ["100", "250"])

    def test_swipe_requires_all_coordinates_and_bounded_duration(self):
        self._rejected({"action": "swipe", "x1": 1, "y1": 1, "x2": 2})
        for bad in (0, -5, 10001, "abc", 1.5, "300;rm", True):
            with self.subTest(duration=bad):
                self._rejected({"action": "swipe", "x1": 1, "y1": 1, "x2": 2, "y2": 2, "duration": bad})
        # An explicit null duration means "use the default", same as omitting it.
        self.assertEqual(self._argv({"action": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration": None})[-1], "300")
        for bad in (-1, "x", 10001):
            with self.subTest(x2=bad):
                self._rejected({"action": "swipe", "x1": 1, "y1": 1, "x2": bad, "y2": 2})

    def test_swipe_builds_default_and_bounded_duration(self):
        self.assertEqual(self._argv({"action": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4})[-5:],
                         ["1", "2", "3", "4", "300"])
        self.assertEqual(self._argv({"action": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration": 10})[-1], "10")
        self.assertEqual(self._argv({"action": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration": 10000})[-1], "10000")

    def test_text_rejects_control_shell_option_and_non_ascii(self):
        bad_texts = (
            "", "   ", None, 123, ["a"], "a\nb", "a\rb", "a\tb", "a\x00b", "a\x1b[31mb",
            "a;b", "a|b", "a&b", "$(id)", "`id`", "a>b", "a<b", "a*b", "a?b", "a~b", "a#b",
            "hello\n", "hello\r", "hello\t",
            "%s", "a'b", 'a"b', "a\\b", "a(b)", "a{b}", "a[b]", "a!b", "a^b",
            "-rf", "--help", "中文", "café", "a" * 201,
        )
        for bad in bad_texts:
            with self.subTest(text=bad):
                self._rejected({"action": "text", "text": bad})

    def test_text_is_safely_quoted_in_argv(self):
        argv = self._argv({"action": "text", "text": "hello world"})
        self.assertEqual(argv[-3:], ["input", "text", "'hello world'"])
        for text in ("user@example.com", "a-b_c.d/e", "1+2=3", "x,y:z"):
            with self.subTest(text=text):
                self.assertEqual(self._argv({"action": "text", "text": text})[-1], "'" + text + "'")
        self.assertEqual(self._argv({"action": "text", "text": "a" * 200})[-1], "'" + "a" * 200 + "'")

    def test_bad_timeout_returns_error_instead_of_raising(self):
        for action, params in (("tap", {"x": 1, "y": 1}), ("dump", {})):
            for bad in ("abc", 1.5, True, [], {}):
                with self.subTest(action=action, timeout=bad):
                    self._rejected(dict(action=action, timeout=bad, **params))

    def test_key_rejects_anything_outside_whitelist(self):
        for bad in ("", "  ", None, 3, "BACK;rm", "rm -rf", "BACK\n", "KEYCODE_BACK", "FOO",
                    "back --longpress", "back;reboot", "-s", "HOME|reboot", ["BACK"]):
            with self.subTest(key=bad):
                self._rejected({"action": "key", "key": bad})

    def test_key_maps_whitelisted_names_to_canonical_uppercase(self):
        for raw, canon in (("BACK", "BACK"), ("back", "BACK"), (" Home ", "HOME"), ("VOLUME_UP", "VOLUME_UP"),
                           ("DPAD_CENTER", "DPAD_CENTER"), ("ENTER", "ENTER"), ("MEDIA_NEXT", "MEDIA_NEXT")):
            with self.subTest(key=raw):
                self.assertEqual(self._argv({"action": "key", "key": raw})[-2:], ["keyevent", canon])
        props = android_use._TOOLS[0][2]
        self.assertEqual(sorted(props["key"]["enum"]), sorted(android_use.KEYS))


HIERARCHY = (b"UI hierchary dumped to: /dev/tty\n"
             b"<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>\n"
             b"<hierarchy rotation=\"0\">\n"
             b"  <node index=\"0\" text=\"\" resource-id=\"com.android.settings:id/title\" class=\"android.widget.TextView\"/>\n"
             b"  <node index=\"1\" text=\"hunter2\" resource-id=\"com.android:id/password\" password=\"true\" "
             b"content-desc=\"OTP 482913\" class=\"android.widget.EditText\"/>\n"
             b"  <node index=\"2\" text=\"Settings\" password=\"false\" class=\"android.widget.TextView\"/>\n"
             b"</hierarchy>\n")


class DumpTest(unittest.TestCase):
    """dump: read-only exec-out path, fenced + bounded + password-masked XML."""

    def setUp(self):
        from contextlib import ExitStack
        from tools import approval_context
        from tools import approval_prompt
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.raw_run = self.stack.enter_context(patch.object(android, "_run", return_value=SimpleNamespace(returncode=0, stdout=HIERARCHY, stderr=b"")))
        self.write_gate = self.stack.enter_context(patch.object(android, "_run_write"))
        self.stack.enter_context(patch.object(android, "_adb_bin", return_value="fixture-adb"))
        self.stack.enter_context(patch.object(android.shutil, "which", side_effect=lambda n: n))
        self.stack.enter_context(patch.object(android.os.path, "exists", return_value=True))
        self.stack.enter_context(patch.object(approval_context, "_no_user_can_answer", return_value=False))
        self.stack.enter_context(patch.object(approval_context, "_is_gateway_approval_context", return_value=False))
        self.stack.enter_context(patch.object(approval_context, "_resolve_cli_approval_callback", return_value=lambda: None))
        self.stack.enter_context(patch.object(approval_context, "_is_interactive_cli", return_value=True))
        self.consent = self.stack.enter_context(patch.object(approval_prompt, "request_elicitation_consent", return_value="accept"))
        handler = FakeCtx()
        android_use.register(handler)
        self.call = handler.tools["androiduse"]

    def test_dump_is_readonly_exec_out_without_approval_or_sdcard_file(self):
        result = json.loads(self.call({"action": "dump", "serial": "fake-id", "confirm": True}))
        self.assertTrue(result["ok"], result)
        self.raw_run.assert_called_once()
        argv = self.raw_run.call_args.args[0]
        self.assertEqual(argv, ["fixture-adb", "-s", "fake-id", "exec-out", "uiautomator", "dump", "/dev/tty"])
        self.assertNotIn("sdcard", " ".join(argv))
        self.write_gate.assert_not_called()
        self.consent.assert_not_called()
        self.assertEqual(result["action"], "dump")
        self.assertEqual(result["serial"], "fake-id")
        self.assertFalse(result["truncated"])

    def test_dump_returns_bounded_fenced_xml_and_masks_passwords(self):
        UNTRUSTED_HEAD = importlib.import_module("aerialdreams-toolsets.common.text").UNTRUSTED_HEAD
        result = json.loads(self.call({"action": "dump", "serial": "fake-id"}))
        xml = result["xml"]
        self.assertTrue(xml.startswith(UNTRUSTED_HEAD + "\n```untrusted\n") and xml.endswith("\n```"))
        self.assertNotIn("xml_head", result)
        self.assertIn("<hierarchy", xml)
        self.assertIn("Settings", xml)
        self.assertIn("com.android.settings:id/title", xml)
        # Password nodes: text and content-desc blanked; the secret never leaves the device.
        self.assertNotIn("hunter2", json.dumps(result))
        self.assertNotIn("482913", json.dumps(result))
        self.assertIn('text="" resource-id="com.android:id/password" password="true" content-desc=""', xml)
        inner = xml[len(UNTRUSTED_HEAD) + 1 + len("```untrusted\n"):-len("\n```")]
        self.assertEqual(result["chars"], len(inner))
        self.assertLessEqual(result["chars"], 20000)

    def test_dump_truncates_to_requested_bound(self):
        for bound, expect_cut in ((300, True), (1000, False)):
            with self.subTest(bound=bound):
                result = json.loads(self.call({"action": "dump", "serial": "fake-id", "max_chars": bound}))
                self.assertEqual(result["truncated"], expect_cut)
                self.assertLessEqual(result["chars"], bound)
                self.assertEqual(result["max_chars"], bound)
        # Oversized / absurd bounds are capped, not honoured blindly.
        result = json.loads(self.call({"action": "dump", "serial": "fake-id", "max_chars": 9999999}))
        self.assertEqual(result["max_chars"], 60000)
        for bad in (-1, 0, "abc", 1.5, True):
            with self.subTest(max_chars=bad):
                result = json.loads(self.call({"action": "dump", "serial": "fake-id", "max_chars": bad}))
                self.assertFalse(result["ok"])

    def test_dump_without_hierarchy_is_an_explicit_error(self):
        self.raw_run.return_value = SimpleNamespace(returncode=0, stdout=b"ERROR: could not get idle state.", stderr=b"")
        result = json.loads(self.call({"action": "dump", "serial": "fake-id"}))
        self.assertFalse(result["ok"])
        self.assertIn("hierarchy", result["error"])
        self.raw_run.return_value = SimpleNamespace(returncode=1, stdout=b"", stderr=b"/system/bin/sh: uiautomator: inaccessible or not found")
        result = json.loads(self.call({"action": "dump", "serial": "fake-id"}))
        self.assertFalse(result["ok"])
        self.assertIn("hierarchy", result["error"])
        self.raw_run.side_effect = subprocess.TimeoutExpired(["adb"], 60)
        result = json.loads(self.call({"action": "dump", "serial": "fake-id"}))
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])


if __name__ == "__main__":
    unittest.main()
