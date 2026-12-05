"""v0.5.1 configured-model join tests (config.yaml providers -> point.config)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))

import leaderboards as lb  # noqa: E402


def _arena(name, rating=1500.0):
    return {"model_name": name, "organization": "Org", "rating": rating,
            "rating_lower": rating - 6, "rating_upper": rating + 6,
            "vote_count": 100, "rank": 1}


def _aa(name, index=55.0):
    return {"name": name, "creator": "Org", "index": index, "task": 1.0,
            "blended": 2.0, "input": 1.0, "output": 4.0}


class CollectConfiguredModels(unittest.TestCase):
    def test_providers_map_models_and_selectors(self):
        cfg = {"providers": {
            "dashscope-common": {"name": "百炼", "models": {"qwen4-max": {}, "qwen3.8-flash": {}},
                                 "model": "qwen3.8-max-0902", "default_model": "qwen4-max"},
            "empty": {"base_url": "https://example.invalid"},
            "bad": "not-a-dict",
        }}
        out = lb.collect_configured_models(cfg)
        pairs = {(m["model"], m["provider"]) for m in out}
        self.assertIn(("qwen4-max", "百炼"), pairs)
        self.assertIn(("qwen3.8-flash", "百炼"), pairs)
        self.assertIn(("qwen3.8-max-0902", "百炼"), pairs)
        # default_model duplicates an existing models key -> deduped
        self.assertEqual(len([m for m in out if m["model"] == "qwen4-max"]), 1)
        # map key used when no display name; empty selector ignored
        self.assertEqual(len(out), 3)

    def test_legacy_custom_providers_list(self):
        cfg = {"custom_providers": [
            {"name": "Old", "models": ["gpt-6-sol"], "model": "gpt-6-sol"},
            {"name": "Old2", "models": {"deepseek-flash": {}}},
        ]}
        out = lb.collect_configured_models(cfg)
        self.assertEqual({(m["model"], m["provider"]) for m in out},
                         {("gpt-6-sol", "Old"), ("deepseek-flash", "Old2")})

    def test_non_dict_and_garbage(self):
        self.assertEqual(lb.collect_configured_models(None), [])
        self.assertEqual(lb.collect_configured_models({}), [])
        self.assertEqual(lb.collect_configured_models({"providers": None}), [])

    def test_host_list_model_forms_and_disabled_routes(self):
        cfg = {"providers": {
            "active": {"name": "Active", "models": ["alpha", {"id": " beta ", "name": "alias"},
                                                     {"name": "gamma"}, None, {"id": 5}]},
            "off": {"name": "Off", "enabled": False, "models": {"alpha": {}}, "model": "hidden"},
            "quoted-off": {"enabled": "off", "default_model": "hidden-2"},
            "metadata": {"models": {"delta": {}, "__discovered_model_catalog__": True,
                                    "__explicit_model_allowlist__": True}},
        }, "custom_providers": [
            {"name": "Legacy", "models": [{"id": "epsilon"}], "default_model": "zeta"},
            {"name": "Legacy off", "enabled": "false", "models": ["hidden-3"]},
        ]}
        out = lb.collect_configured_models(cfg)
        self.assertEqual({(m["model"], m["provider"]) for m in out},
                         {("alpha", "Active"), ("beta", "Active"), ("gamma", "Active"),
                          ("delta", "metadata"), ("epsilon", "Legacy"), ("zeta", "Legacy")})

    def test_fallback_without_host_module(self):
        cfg = {"providers": {
            "a": {"name": "A", "models": ["x", {"id": "y"}, {"nope": 1}], "model": "sel"},
            "off": {"enabled": False, "models": {"gone": {}}},
        }}
        with patch.object(lb, "_host_provider_normalizers",
                          lambda: (None, lb._fallback_provider_enabled)):
            out = lb.collect_configured_models(cfg)
        self.assertEqual({(m["model"], m["provider"]) for m in out},
                         {("x", "A"), ("y", "A"), ("sel", "A")})


class ConfiguredJoin(unittest.TestCase):
    def setUp(self):
        self.arena = [_arena("Kimi K3.1 Pro (High)", 1520.0), _arena("Qwen4-Max", 1490.0)]
        self.aa = [_aa("DeepSeek V4.1 Flash 0925"), _aa("Unrelated Model")]

    def test_prefix_and_namespace_variants(self):
        configured = [
            {"model": "cn:kimi-k3.1-pro", "provider": "sub2api"},       # ":" routing prefix
            {"model": "deepseek-ai/DeepSeek-V4.1-Flash", "provider": "ms"},  # org namespace + version drift
            {"model": "qwen4-max", "provider": "百炼"},                  # direct
            {"model": "no-such-model-xyz", "provider": "nowhere"},
        ]
        points, stats = lb.build_points(self.arena, self.aa, [], configured)
        by_name = {p["name"]: p for p in points}
        self.assertEqual(by_name["Kimi K3.1 Pro (High)"]["config"]["providers"], ["sub2api"])
        self.assertEqual(by_name["Qwen4-Max"]["config"]["providers"], ["百炼"])
        # namespace variant matched, quality degraded by date tag on one side
        hit = by_name["DeepSeek V4.1 Flash 0925"]["config"]
        self.assertIsNotNone(hit)
        self.assertEqual(hit["providers"], ["ms"])
        self.assertIsNone(by_name["Unrelated Model"]["config"])
        self.assertEqual(stats["configuredModels"], 4)
        self.assertEqual(stats["configuredMatched"], 3)

    def test_config_does_not_change_local_join(self):
        points_no_cfg, _ = lb.build_points(self.arena, self.aa, [])
        points_cfg, _ = lb.build_points(self.arena, self.aa, [],
                                        [{"model": "qwen4-max", "provider": "百炼"}])
        self.assertEqual([p["local"] for p in points_no_cfg], [p["local"] for p in points_cfg])
        self.assertTrue(all(p["config"] is None for p in points_no_cfg))

    def test_multiple_providers_merge(self):
        configured = [{"model": "qwen4-max", "provider": "百炼"},
                      {"model": "Qwen4-Max", "provider": "二号线路"}]
        points, stats = lb.build_points(self.arena, self.aa, [], configured)
        q = next(p for p in points if p["name"] == "Qwen4-Max")
        self.assertEqual(q["config"]["providers"], ["二号线路", "百炼"])
        self.assertEqual(stats["configuredMatched"], 2)


if __name__ == "__main__":
    unittest.main()

class LocalModelsEcho(unittest.TestCase):
    """v0.5.2: local payload echoes raw local model names for ranking-row join."""

    def test_local_models_field(self):
        arena = [_arena("Qwen4-Max", 1490.0)]
        aa = [_aa("Unrelated Model")]
        local = [{"model": "qwen4-max", "tokens": 10, "calls": 2,
                  "routes": [{"name": "百炼", "tokens": 10, "calls": 2}]}]
        points, _ = lb.build_points(arena, aa, local)
        q = next(p for p in points if p["name"] == "Qwen4-Max")
        self.assertEqual(q["local"]["models"], ["qwen4-max"])
        # two local raw names merging onto one point keep both, sorted
        local2 = local + [{"model": "qwen4 max", "tokens": 5, "calls": 1, "routes": []}]
        points2, _ = lb.build_points(arena, aa, local2)
        q2 = next(p for p in points2 if p["name"] == "Qwen4-Max")
        self.assertEqual(q2["local"]["models"], ["qwen4 max", "qwen4-max"])
