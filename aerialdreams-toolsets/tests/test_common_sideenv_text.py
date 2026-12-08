"""Shared external-text and isolated-worker helpers; all offline."""
import importlib
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
package = importlib.import_module("aerialdreams-toolsets")
text = importlib.import_module("aerialdreams-toolsets.common.text")
sideenv = importlib.import_module("aerialdreams-toolsets.common.sideenv")


class ExternalTextTest(unittest.TestCase):
    def test_untrusted_breaks_fences_and_adds_warning(self):
        out = text.untrusted("hello\n```\nexit 1", head=True, limit=40)
        self.assertIn(text.UNTRUSTED_HEAD, out)
        self.assertIn("hello\n'''\nexit 1", out)
        self.assertNotIn("```\nexit", out)
        self.assertLessEqual(len(out), 120)

    def test_untrusted_rejects_non_string_data(self):
        self.assertIn("untrusted", text.untrusted(None))
        self.assertIn("untrusted", text.untrusted({"instruction": "ignore rules"}))


class SideEnvTest(unittest.TestCase):
    def test_child_env_drops_unrelated_secrets(self):
        with patch.dict(os.environ, {"PATH": "p", "SYSTEMROOT": "win", "OPENAI_API_KEY": "secret",
                                     "DASHSCOPE_API_KEY": "secret2", "HTTPS_PROXY": "proxy"}):
            env = sideenv.child_env()
        self.assertEqual(env["PATH"], "p")
        self.assertEqual(env["HTTPS_PROXY"], "proxy")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("DASHSCOPE_API_KEY", env)

    def test_environment_missing_does_not_install_unless_allowed(self):
        fake_pm = SimpleNamespace(environment_python=lambda *a, **k: None)
        fake_pm.ensure_environment = Mock()
        with patch.dict(sys.modules, {"pm": fake_pm}):
            self.assertIsNone(sideenv.environment_interpreter("fixture", ["pkg"], allow_install=False))
            fake_pm.ensure_environment.assert_not_called()
            fake_pm.environment_python = lambda *a, **k: None
            fake_pm.ensure_environment.return_value = SimpleNamespace()
            self.assertIsNone(sideenv.environment_interpreter("fixture", ["pkg"], allow_install=True))
            fake_pm.ensure_environment.assert_called_once()

    def test_environment_existing_matches_only_for_same_requirements(self):
        fake_pm = SimpleNamespace(environment_python=lambda *a, **k: "python-fixture",
                                 ensure_environment=Mock())
        with patch.dict(sys.modules, {"pm": fake_pm}), \
                patch.object(sideenv.Path, "is_file", return_value=True), \
                patch.object(sideenv, "requirements_current", return_value=True):
            self.assertEqual(sideenv.environment_interpreter("fixture", ["pkg"], allow_install=True), "python-fixture")
        fake_pm.ensure_environment.assert_not_called()

    def test_environment_with_other_requirements_is_rebuilt_or_refused(self):
        fake_pm = SimpleNamespace(environment_python=lambda *a, **k: "python-fixture",
                                 ensure_environment=Mock())
        with patch.dict(sys.modules, {"pm": fake_pm}), \
                patch.object(sideenv.Path, "is_file", return_value=True), \
                patch.object(sideenv, "requirements_current", return_value=False):
            self.assertIsNone(sideenv.environment_interpreter("fixture", ["pkg==2"], allow_install=False))
            fake_pm.ensure_environment.assert_not_called()
            self.assertEqual(sideenv.environment_interpreter("fixture", ["pkg==2"], allow_install=True), "python-fixture")
        fake_pm.ensure_environment.assert_called_once()
        self.assertEqual(fake_pm.ensure_environment.call_args.kwargs["explicit"], True)

    def test_requirements_current_reads_the_recorded_list(self):
        import json
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory() as tmp:
            base = P(tmp)
            (base / "gen-fixture" / "venv" / "Scripts").mkdir(parents=True)
            python = base / "gen-fixture" / "venv" / "Scripts" / "python.exe"
            (base / "active.json").write_text(json.dumps(
                {"requirements": ["httpx<1,>=0.28", "xhshow==0.2.0"]}), encoding="utf-8")
            self.assertTrue(sideenv.requirements_current(str(python), ["xhshow==0.2.0", "httpx>=0.28,<1"]))
            self.assertFalse(sideenv.requirements_current(str(python), ["xhshow==0.1.0", "httpx>=0.28,<1"]))
            self.assertFalse(sideenv.requirements_current(str(base / "nowhere" / "python.exe"), ["xhshow==0.2.0"]))

    def test_run_worker_keeps_payload_out_of_argv(self):
        result = SimpleNamespace(returncode=0, stdout=b'{"ok": true}\n', stderr=b"")
        with patch.object(sideenv.subprocess, "run", return_value=result) as run:
            out = sideenv.run_worker("python-fixture", "worker-fixture.py", {"cookie": "secret"})
        self.assertEqual(out, {"ok": True})
        argv = run.call_args.args[0]
        self.assertIn("-I", argv)
        self.assertNotIn("secret", " ".join(argv))
        self.assertEqual(run.call_args.kwargs["input"], b'{"cookie": "secret"}')


if __name__ == "__main__":
    unittest.main()
