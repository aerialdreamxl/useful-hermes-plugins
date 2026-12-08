"""Offline report/estimate regressions using an isolated price list and usage DB."""

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent.usage_pricing import CanonicalUsage

spec = importlib.util.spec_from_file_location("bp_pricing_test", Path(__file__).resolve().parents[1] / "__init__.py")
assert spec is not None and spec.loader is not None
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)


class PricingTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="better-pricing-"))
        self.price = Path(tmp) / "fixture.yaml"
        db_path = Path(tmp) / "state.db"
        self.enterContext(patch.dict(os.environ, {"BETTER_PRICING_CONFIG": str(self.price),
                                                 "BETTER_PRICING_STATE_DB": str(db_path)}))
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.executescript("""
                CREATE TABLE sessions (id TEXT, started_at REAL);
                INSERT INTO sessions VALUES ('fixture', 0);
                CREATE TABLE session_model_usage (session_id TEXT, billing_provider TEXT, model TEXT,
                    task TEXT, api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER,
                    cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER);
                INSERT INTO session_model_usage VALUES ('fixture', 'alpha', 'model-1', 'main', 4, 1000000, 0, 0, 0, 0);
            """)
        self.usage = CanonicalUsage(request_count=4, input_tokens=1_000_000)

    def config(self, data):
        self.price.write_text(json.dumps(data), encoding="utf-8")
        bp.load_config(force=True)

    def configure_price(self, value, *, calculates="calls", mode="USD", multiply: Any = 2):
        self.config({"native_report": mode, "price_list": {"alpha": {
            "calculates": calculates, "currency": "CNY", "multiply": multiply, "models": {"model-1": value}}}})

    def estimate(self):
        return bp._pricing_from_config("model-1", "alpha", self.usage)

    def assert_unpriced(self):
        self.assertIn("有价 0 · 无价目 1", bp.build_report())
        self.assertIsNone(self.estimate())

    def test_quoted_calls_rate_matches_number_in_both_consumers(self):
        for value in (1.25, "1.25", {"call": "1.25"}, {"input": 1.25}):
            with self.subTest(value=value):
                self.configure_price(value)
                self.assertIn("小计 [CNY]: 5.00", bp.build_report())
                self.assertEqual(self.estimate().amount_usd, Decimal("2.5"))
                self.assertFalse(bp._cfg_cache["issues"])

    def test_insights_does_not_charge_a_default_request_for_aggregate_usage(self):
        from agent import insights

        self.configure_price(1.25)
        self.addCleanup(bp.uninstall_report_hook)
        self.assertTrue(bp.install_report_hook())
        for args, kwargs in (
            (({"model": "model-1", "billing_provider": "alpha", "api_call_count": 4,
               "input_tokens": 1_000_000},), {}),
            (("model-1", 1_000_000), {"provider": "alpha"}),
        ):
            with self.subTest(args=args):
                self.assertEqual(insights._estimate_cost(*args, **kwargs), (0.0, "unknown"))
        self.assertIn("小计 [CNY]: 5.00", bp.build_report())

    def test_turn_keeps_per_request_price_without_raw_usage_metadata(self):
        from agent import turn_usage

        self.configure_price(1.25)
        original = turn_usage.estimate_usage_cost
        self.addCleanup(bp.uninstall_report_hook)
        self.assertTrue(bp.install_report_hook())
        for count, amount in ((1, "0.625"), (4, "2.5")):
            usage = CanonicalUsage(input_tokens=1_000_000, request_count=count)
            result = turn_usage.estimate_usage_cost("model-1", usage, provider="alpha")
            self.assertEqual(result.amount_usd, Decimal(amount))
        self.assertTrue(bp.uninstall_report_hook())
        self.assertIs(turn_usage.estimate_usage_cost, original)

    def test_insights_token_price_is_unchanged(self):
        from agent import insights

        self.configure_price({"input": 6}, calculates="token")
        self.addCleanup(bp.uninstall_report_hook)
        self.assertTrue(bp.install_report_hook())
        self.assertEqual(insights._estimate_cost("model-1", 1_000_000, provider="alpha"),
                         (3.0, "estimated"))

    def test_generic_estimator_does_not_infer_request_count_provenance(self):
        from agent import usage_pricing

        self.configure_price(1.25)
        self.addCleanup(bp.uninstall_report_hook)
        self.assertTrue(bp.install_report_hook())
        result = usage_pricing.estimate_usage_cost("model-1", CanonicalUsage(), provider="alpha")
        self.assertEqual(result.status, "unknown")
        self.assertIsNone(result.amount_usd)
        self.assertIn("request count", " ".join(result.notes))

    def test_cost_without_request_count_is_unknown(self):
        self.configure_price(1.25)
        for usage in (SimpleNamespace(), SimpleNamespace(request_count=True),
                      SimpleNamespace(request_count=-1)):
            with self.subTest(usage=usage):
                result = bp._pricing_from_config("model-1", "alpha", usage)
                self.assertEqual(result.status, "unknown")
                self.assertIsNone(result.amount_usd)

    def test_bad_calls_rate_is_unpriced(self):
        for value in ("bad", [], {}, {"other": 1}, True, "Infinity", "nan", {"call": False}, -1):
            with self.subTest(value=value):
                self.configure_price(value)
                self.assert_unpriced()

    def test_bad_token_rate_is_unpriced_not_a_partial_charge(self):
        for value in (1, {}, {"other": 1}, {"input": None}, {"input": 1, "output": "nan"},
                      {"input": True}, {"input": "bad"}, {"cache": "Infinity"}):
            with self.subTest(value=value):
                self.configure_price(value, calculates="token")
                self.assert_unpriced()

    def test_explicit_zero_and_free_do_not_become_missing(self):
        for calculates, value in (("token", {"input": "0"}), ("calls", 0), ("free", None)):
            with self.subTest(calculates=calculates):
                self.configure_price(value, calculates=calculates)
                self.assertIn("有价 1 · 无价目 0", bp.build_report())
                self.assertEqual(self.estimate().amount_usd, Decimal("0"))

    def test_invalid_multiplier_keeps_local_price_without_usd_override(self):
        for multiply in (True, "Infinity", "nan", []):
            with self.subTest(multiply=multiply):
                self.configure_price(1.25, multiply=multiply)
                report = bp.build_report()
                self.assertIn("5.00 CNY (独立)", report)
                self.assertNotIn("美元等值", report)
                self.assertIsNone(self.estimate())

    def test_non_mapping_price_list_is_unpriced_and_cli_warns(self):
        for value in (["unused"], "bad", False):
            with self.subTest(value=value):
                self.config({"price_list": value})
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(bp._cli_handler(SimpleNamespace(config_check=True)), 0)
                self.assertIn("price_list 不是 mapping", output.getvalue())
                self.assertIn("提供商 0 个", output.getvalue())
                self.assert_unpriced()

    def test_non_mapping_models_or_bad_calculates_do_not_crash(self):
        for entry in ([], {"models": 3}, {"calculates": ["free"], "models": {"model-1": {"input": 4}}}):
            with self.subTest(entry=entry):
                self.config({"price_list": {"alpha": entry}})
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(bp._cli_handler(SimpleNamespace(config_check=True)), 0)
                if isinstance(entry, dict) and isinstance(entry.get("calculates"), list):
                    # The documented fallback for an unknown calculates value is token.
                    self.assertIn("4.00 ? (独立)", bp.build_report())
                else:
                    self.assert_unpriced()

    def test_raw_remains_native_only_and_warns(self):
        with self.assertLogs(bp.logger, level="WARNING") as logs:
            self.configure_price(1.25, mode="raw")
        self.assertIn("不再回报 Hermes", "\n".join(logs.output))
        report = bp.build_report()
        self.assertIn("小计 [CNY]: 5.00", report)
        self.assertIn("不再回报 Hermes", report)
        self.assertIsNone(self.estimate())
        self.configure_price(1.25, mode="disable")
        self.assertIn("小计 [CNY]: 5.00", bp.build_report())
        self.assertIsNone(self.estimate())

    def test_arithmetic_overflow_does_not_publish_nonfinite_amounts(self):
        self.configure_price(1e308)
        self.assert_unpriced()
        self.configure_price(1.25, multiply=1e-320)
        self.assertIn("5.00 CNY (独立)", bp.build_report())
        self.assertNotIn("美元等值", bp.build_report())
        self.assertIsNone(self.estimate())


if __name__ == "__main__":
    unittest.main()
