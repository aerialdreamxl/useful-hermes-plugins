"""Offline search diagnostic regressions for both sides of the worker envelope."""
import importlib.util
import io
import json
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bing = load("bing_search_fixture", "__init__.py")
worker = load("bing_worker_fixture", "_search_worker.py")


class SearchDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.provider = bing.BingCrawlerWebSearchProvider()
        cfg = dict(bing._DEFAULTS) if hasattr(bing, "_DEFAULTS") else {}
        cfg.update(subprocess_isolation=True, allow_empty=False)
        self.addCleanup(patch.stopall)
        patch.object(bing, "_pluginCtx", SimpleNamespace(get_config=lambda k, d=None: cfg.get(k, d))).start()

    @staticmethod
    def envelope(payload):
        return json.dumps(payload), SimpleNamespace(poll=lambda: 0)

    def test_parallel_queries_do_not_inherit_last_other_worker_debug(self):
        first_finished = threading.Event()

        def run(request, *_):
            if request["queue"] == "first":
                return self.envelope({"ok": True, "results": [], "debug": {"tiers_tried": 2}})
            self.assertTrue(first_finished.wait(3))
            return self.envelope({"ok": True, "results": []})

        def first():
            try:
                return self.provider.search("first")
            finally:
                first_finished.set()

        with patch.object(bing, "_runWorkerBounded", side_effect=run), ThreadPoolExecutor(2) as pool:
            other = pool.submit(self.provider.search, "other")
            self.assertEqual(pool.submit(first).result()["debug"], {"tiers_tried": 2})
            self.assertEqual(other.result()["debug"], {})

    def test_worker_debug_only_admits_numeric_telemetry(self):
        query = "fixture private string"
        payload = {"ok": True, "results": [], "debug": {
            "tiers_tried": 2, "final_query": query, "final_url": "https://test.invalid/?q=fixture",
            "final_html_bytes": 42, "url": query}}
        with patch.object(bing, "_runWorkerBounded", return_value=self.envelope(payload)):
            result = self.provider.search(query)
        self.assertEqual(result["debug"], {"tiers_tried": 2, "final_html_bytes": 42})

    def test_worker_envelope_failure_or_invalid_json_cannot_echo_input(self):
        query = "fixture private string"
        url = "https://test.invalid/?q=fixture"
        for payload in (json.dumps({"ok": False, "error": query + url}), query + url):
            with self.subTest(payload=payload), \
                    patch.object(bing, "_runWorkerBounded", return_value=(payload, SimpleNamespace(poll=lambda: 0))):
                result = self.provider.search(query)
                self.assertFalse(result["success"])
                self.assertNotIn(query, str(result))
                self.assertNotIn(url, str(result))

    def test_worker_never_emits_exception_text(self):
        query = "worker-private-phrase"
        url = "https://test.invalid/?q=worker-private-phrase"
        fake = SimpleNamespace(ladderSearchHtml=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(url)))
        out = io.StringIO()
        with patch.object(worker, "_load_plugin_module", return_value=fake), patch("sys.stdout", out):
            self.assertEqual(worker._run_search({"queue": query}), 1)
        self.assertNotIn(query, out.getvalue())
        self.assertNotIn(url, out.getvalue())


if __name__ == "__main__":
    unittest.main()
