"""delegator-route unit tests (stdlib only, no new deps).

Run with the Hermes install-tree venv interpreter so `agent.delegation_provider`
imports cleanly. Set PYTHONPATH to the Hermes source root if it is not
already importable:

    <installs>/.../venv/Scripts/python.exe tests/test_delegator_route.py
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location("delegator_route_plugin", PLUGIN_DIR / "__init__.py")
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

DelegationRouteError = mod.DelegationRouteError


def make_provider(providers=mod._UNSET):
    return mod.DelegatorRouteProvider(providers)


def setUpModule():
    from unittest.mock import patch
    with_config = patch('hermes_cli.runtime_provider.load_config', return_value={})
    route_identity = patch.object(mod, '_check_runtime_identity')
    unittest.addModuleCleanup(with_config.stop)
    unittest.addModuleCleanup(route_identity.stop)
    with_config.start()
    route_identity.start()


def route_task(provider, route_value, config=None):
    task = {"goal": "g", "context": "c", "index": 0}
    if route_value is not mod._UNSET:
        task["route"] = route_value
    return provider.route_task(task, config or {})


class SchemaTests(unittest.TestCase):
    def test_task_parameters_shape(self):
        params = make_provider().task_parameters({})
        self.assertEqual(set(params), {"route"})
        schema = params["route"]
        self.assertEqual(schema["type"], ["object", "null"])
        self.assertEqual(sorted(schema["required"]), ["effort", "model", "provider"])
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(schema["properties"]["effort"]["enum"],
                         ["none", "low", "medium", "high", "xhigh", "max", "ultra"])
        for field in ("provider", "model"):
            self.assertEqual(schema["properties"][field]["type"], "string")
            self.assertEqual(schema["properties"][field]["minLength"], 1)

    def test_no_reserved_parameter_names(self):
        from agent.delegation_provider import RESERVED_TASK_PARAMETERS
        params = make_provider().task_parameters({})
        self.assertFalse(set(params) & RESERVED_TASK_PARAMETERS)


class RouteTests(unittest.TestCase):
    def test_absent_route_returns_default_route(self):
        config = {"provider": "parent-pin", "model": "m0", "service_tier": "fast",
                  "reasoning_effort": "low", "max_iterations": 250}
        route = route_task(make_provider(), mod._UNSET, config)
        self.assertEqual(route["provider"], "parent-pin")
        self.assertEqual(route["model"], "m0")
        self.assertNotIn("service_tier", route)  # default-backend semantics
        self.assertIn("max_iterations", route)   # dict(config) pass-through; core filters route keys

    def test_valid_route(self):
        route = route_task(make_provider(), {"provider": "openrouter", "model": "x/y", "effort": "high"})
        self.assertEqual(route["provider"], "openrouter")
        self.assertEqual(route["model"], "x/y")
        self.assertEqual(route["reasoning_effort"], "high")
        self.assertEqual(route["label"], "openrouter/x/y")

    def test_every_effort_choice(self):
        for effort in ("none", "low", "medium", "high", "xhigh", "max", "ultra"):
            route = route_task(make_provider(), {"provider": "openrouter", "model": "m", "effort": effort})
            self.assertEqual(route["reasoning_effort"], effort)

    def test_rejections(self):
        cases = [
            "not-an-object",
            {"provider": "p", "model": "m"},                                   # missing effort
            {"provider": "p", "model": "m", "effort": "high", "extra": 1},     # extra key
            {"provider": "", "model": "m", "effort": "high"},                  # empty provider
            {"provider": "p", "model": "  ", "effort": "high"},                # blank model
            {"provider": "p", "model": "m", "effort": "turbo"},                # bad effort
            {"provider": "p", "model": "m", "effort": None},                   # explicit null
        ]
        for bad in cases:
            with self.subTest(bad=bad):
                with self.assertRaises(DelegationRouteError):
                    route_task(make_provider(), bad)

    def test_null_route_means_default(self):
        # Explicit JSON null route is treated as "no route" by core param plumbing
        # (declared params pass through only when not None); plugin mirrors that.
        task = {"goal": "g", "context": "c", "index": 0, "route": None}
        route = make_provider().route_task(task, {"provider": "pin"})
        self.assertEqual(route["provider"], "pin")


class LimitsTests(unittest.TestCase):
    def test_valid_limits(self):
        p = make_provider({"openrouter": {"max_batch": 4}, "anthropic": {"max_batch": 0}, "zai": {}})
        self.assertEqual(p.provider_limits(), {"openrouter": 4})
        self.assertEqual(p.invalid_provider_settings(), {})

    def test_bool_rejected_before_int(self):
        for value in (True, False):
            p = make_provider({"p": {"max_batch": value}})
            self.assertIn("p", p.invalid_provider_settings())
            self.assertEqual(p.provider_limits(), {})

    def test_invalid_values(self):
        for value in (2.5, -1, "4", [4], None):
            p = make_provider({"p": {"max_batch": value}})
            self.assertIn("p", p.invalid_provider_settings(), value)

    def test_unknown_entry_key(self):
        p = make_provider({"p": {"max_batch": 2, "typo_field": 1}})
        self.assertIn("p", p.invalid_provider_settings())

    def test_non_mapping_entry(self):
        p = make_provider({"p": 4})
        self.assertIn("p", p.invalid_provider_settings())

    def test_global_error_non_mapping_providers(self):
        p = make_provider("nope")
        self.assertEqual(p.provider_limits(), {})
        with self.assertRaises(DelegationRouteError) as ctx:
            route_task(p, {"provider": "any", "model": "m", "effort": "high"})
        self.assertIn("settings are invalid", str(ctx.exception))
        # tasks without explicit route are unaffected
        self.assertEqual(route_task(p, mod._UNSET, {"model": "m0"})["model"], "m0")

    def test_invalid_provider_refuses_route_but_siblings_ok(self):
        p = make_provider({"zai": {"max_batch": 2.5}, "openrouter": {"max_batch": 1}})
        with self.assertRaises(DelegationRouteError) as ctx:
            route_task(p, {"provider": "glm", "model": "m", "effort": "high"})
        self.assertIn("invalid settings entry", str(ctx.exception))
        route = route_task(p, {"provider": "openrouter", "model": "m", "effort": "low"})
        self.assertEqual(route["provider"], "openrouter")


class RegisterTests(unittest.TestCase):
    class FakeCtx:
        def __init__(self, settings):
            self.settings = settings
            self.registered = []

        def get_config(self, key, default=None):
            return self.settings.get(key, default)

        def set_config(self, key, value):
            self.settings[key] = value

        def register_delegation_provider(self, provider):
            self.registered.append(provider)

    def test_backfill_only_when_missing(self):
        ctx = self.FakeCtx({})
        mod.register(ctx)
        self.assertEqual(ctx.settings, {"providers": {}})
        self.assertEqual(len(ctx.registered), 1)

    def test_explicit_empty_dict_not_overwritten(self):
        ctx = self.FakeCtx({"providers": {}})
        mod.register(ctx)
        self.assertEqual(ctx.settings["providers"], {})

    def test_explicit_values_kept(self):
        ctx = self.FakeCtx({"providers": {"openrouter": {"max_batch": 3}}})
        mod.register(ctx)
        provider = ctx.registered[0]
        self.assertEqual(provider.provider_limits(), {"openrouter": 3})
        self.assertEqual(provider.name, "delegator-route")


if __name__ == "__main__":
    unittest.main(verbosity=2)
