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


class CodexRuntimePreflightTests(unittest.TestCase):
    def test_both_preflights_refuse_unverifiable_codex_runtime(self):
        from collections import namedtuple
        from types import MappingProxyType
        from unittest.mock import patch
        from agent import delegation_provider

        subject = make_provider()
        payload = {'route': {'provider': 'alpha', 'model': 'fixture-model', 'effort': 'high'}}
        config = {'provider': 'openai', 'model': 'default-model'}
        endpoint = 'https://alpha.invalid/v1'
        metadata = {'provider': 'custom', 'base_url': endpoint,
                    'api_mode': 'codex_app_server', 'has_command': False}
        real_check = mod._validate_runtime_identity
        # Recreate the optional patch's metadata-only contract, not a child or credential lookup.
        with patch.object(mod, '_provider_identity', return_value=('custom:alpha', 'custom:alpha', endpoint)), patch.object(
            delegation_provider, 'RuntimeRoutePlan', namedtuple('RuntimeRoutePlan', 'identity validate'), create=True,
        ):
            # Legacy preflight calls the resolver itself; use only its fixture result.
            from hermes_cli import runtime_provider
            from contextlib import nullcontext

            with patch.object(mod, '_check_runtime_identity', _real_check_runtime_identity), patch.object(
                runtime_provider, 'resolve_runtime_provider', return_value={**metadata, 'api_key': 'fixture-only'},
            ), patch.object(runtime_provider, 'deferred_token_mint', nullcontext), patch(
                'hermes_cli.left_core_migration.installs_held', nullcontext,
            ):
                with self.subTest(preflight='legacy'), self.assertRaisesRegex(DelegationRouteError, 'codex_app_server'):
                    subject.route_task(payload, config)
                self.assertEqual(subject.route_task({}, config), config)
                self.assertEqual(subject.route_task({'route': None}, config), config)

            _, validator = subject.runtime_route_plan(payload, config)
            with self.subTest(preflight='checked'), self.assertRaisesRegex(DelegationRouteError, 'codex_app_server'):
                validator.validate(MappingProxyType(metadata))
            self.assertEqual(subject.runtime_route_plan({}, config), (config, None))
            self.assertEqual(subject.runtime_route_plan({'route': None}, config), (config, None))
            real_check('custom:alpha', 'custom:alpha', endpoint, {**metadata, 'api_mode': 'chat_completions'})


_real_check_runtime_identity = mod._check_runtime_identity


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


class RoleBackendFixture:
    ROLES = {
        'scout': {'provider': 'openrouter', 'model': 'Model/Scout', 'effort': 'low'},
        'review': {'provider': 'openrouter', 'model': 'Model/Review', 'effort': 'high'},
    }
    DELEGATION = {'model': 'Model/Delegation'}

    def backend(self, selector, default_role='review'):
        return mod.DelegatorRouteProvider(roles=self.ROLES, default_role=default_role, role_selector=selector)


class RoleSelectorTests(RoleBackendFixture, unittest.TestCase):
    def test_malformed_first_line_markers_refuse_in_both_selectors(self):
        for selector in ('parameter', 'goal_prefix'):
            backend = self.backend(selector)
            for first_line in (
                '[swarm-role=scout]',
                '[ swarm-role:scout]',
                '[swarm-role = scout]',
                '[swarm-role :scout]',
                '[swarm-role：scout]',
                '[SWARM-ROLE:scout]',
                '[swarm-role: scout]',
                '[swarm-role:scout',
            ):
                with self.subTest(selector=selector, first_line=first_line), self.assertRaises(DelegationRouteError):
                    backend.route_task({'goal': first_line + '\nRead this file'}, self.DELEGATION)

    def test_normal_markdown_first_line_does_not_select_a_role(self):
        for selector in ('parameter', 'goal_prefix'):
            backend = self.backend(selector)
            for first_line in ('[swarm-role notes]', '[swarm-role notes: scout]',
                               '[swarm-role-notes: scout]', '[swarm-role notes](./notes.md)'):
                with self.subTest(selector=selector, first_line=first_line):
                    task = {'goal': first_line + '\nRead this file'}
                    self.assertEqual(backend.route_task(task, self.DELEGATION)['model'], 'Model/Review')

    def test_marker_mentions_outside_first_line_or_in_context_are_inert(self):
        for selector in ('parameter', 'goal_prefix'):
            backend = self.backend(selector)
            for task in (
                {'goal': 'Explain [swarm-role:scout] in the docs'},
                {'goal': 'Read this file\n[swarm-role:scout]'},
                {'goal': 'Read this file\n[swarm-role=scout]'},
                {'goal': 'Read this file', 'context': '[swarm-role:scout]'},
                {'goal': 'Read this file', 'context': '[ swarm-role:scout]'},
            ):
                with self.subTest(selector=selector, task=task):
                    self.assertEqual(backend.route_task(task, self.DELEGATION)['model'], 'Model/Review')

    def test_exact_first_line_marker_is_only_a_selector_in_goal_prefix_mode(self):
        for newline in ('\n', '\r\n'):
            task = {'goal': '[swarm-role:scout]' + newline + 'Read this file'}
            with self.subTest(newline=newline):
                self.assertEqual(self.backend('goal_prefix').route_task(task, self.DELEGATION)['model'], 'Model/Scout')
                with self.assertRaisesRegex(DelegationRouteError, 'requires goal_prefix'):
                    self.backend('parameter').route_task(task, self.DELEGATION)


class PublishedRoleSchemaTests(RoleBackendFixture, unittest.TestCase):
    def tool_definition(self, provider):
        from unittest.mock import patch
        from agent.subagents import config as delegate_tool_config, routes as delegate_tool_routes
        from tools.registry import registry
        import tools.delegate_task_tool  # register the actual delegate_task tool

        # Keep the real host schema builder and plugin methods; replace discovery/config only.
        with patch.object(delegate_tool_routes, '_active_provider', return_value=provider), patch.object(
            delegate_tool_config, '_load_config', return_value={},
        ):
            definition, = registry.get_definitions({'delegate_task'})
        return definition['function']

    @staticmethod
    def task_properties(definition):
        return definition['parameters']['properties']['tasks']['items']['properties']

    def test_structured_role_descriptions_state_route_precedence(self):
        definition = self.tool_definition(self.backend('parameter'))
        properties = self.task_properties(definition)
        self.assertEqual(properties['worker_role']['enum'], ['review', 'scout', None])
        for field, description in (
            ('route', properties['route']['description']), ('delegate_task', definition['description']),
        ):
            with self.subTest(field=field):
                self.assertRegex(description, r'(?is)\broute\b.*\bworker_role\b.*\bdefault_role\b.*\bdelegation\b')

    def test_structured_role_descriptions_do_not_promise_delegation_for_null_route(self):
        definition = self.tool_definition(self.backend('parameter'))
        for field, description in (
            ('route', self.task_properties(definition)['route']['description']),
            ('delegate_task', definition['description']),
        ):
            with self.subTest(field=field):
                self.assertNotRegex(description.replace('`', '').replace("'", '').lower(),
                                    r'omit route or pass null to use the delegation default route')

    def test_goal_prefix_preserves_complete_no_roles_tool_definition(self):
        no_roles = self.tool_definition(make_provider())
        self.assertNotIn('worker_role', self.task_properties(no_roles))
        self.assertEqual(self.task_properties(no_roles)['route']['description'],
                         "Optional per-task model route. Use a specific Hermes provider ID (not 'auto'), "
                         "model name and reasoning effort. Omit 'route' or pass null to use the delegation default route. "
                         "A non-null route that cannot be resolved as requested is refused. "
                         'Example: {"provider":"custom","model":"...","effort":"low"}')
        self.assertTrue(no_roles['description'].endswith(
            'Example: tasks:[{"goal":"...","context":"...","route":{"provider":"custom","model":"<model-id>","effort":"low"}}]\n'
            'Discovery: call list_delegation_routes with no arguments to list provider IDs; pass a provider '
            'ID to list its registered model IDs. Never guess provider or model IDs.'
        ))
        self.assertEqual(self.tool_definition(mod.DelegatorRouteProvider(role_selector='goal_prefix')), no_roles)
        self.assertEqual(self.tool_definition(self.backend('goal_prefix')), no_roles)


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

        def register_tool(self, **tool):
            self.tool = tool

        def register_command(self, name, handler, **kwargs):
            self.command = (name, handler, kwargs)

        def register_middleware(self, kind, callback):
            self.__dict__.setdefault('middleware', []).append((kind, callback))

    def test_backfill_only_when_missing(self):
        ctx = self.FakeCtx({})
        mod.register(ctx)
        self.assertEqual(ctx.settings, {"providers": {}, "roles": {}, "default_role": "", "role_selector": "parameter"})
        self.assertEqual(len(ctx.registered), 1)

    def test_structured_roles_map_models_without_changing_existing_route(self):
        ctx = self.FakeCtx({'roles': {
            'review': {'provider': 'openrouter', 'model': 'Model/Review', 'effort': 'high'},
            'build': {'provider': 'openrouter', 'model': 'Model/Build', 'effort': 'low'},
            'broken': {'provider': 'openrouter', 'model': ['Config-Value-Marker'], 'effort': 'high'},
        }, 'default_role': 'build'})
        with self.assertLogs(mod.logger, level='WARNING') as logs:
            mod.register(ctx)
        self.assertNotIn('Config-Value-Marker', '\n'.join(logs.output))
        provider = ctx.registered[0]
        schema = provider.task_parameters({})
        self.assertEqual(schema['worker_role']['enum'], ['build', 'review', None])
        route = {'provider': 'openrouter', 'model': 'Model/Explicit', 'effort': 'medium'}
        for task, model, effort in (
            ({}, 'Model/Build', 'low'), ({'route': None, 'worker_role': None}, 'Model/Build', 'low'),
            ({'worker_role': 'review'}, 'Model/Review', 'high'),
            ({'worker_role': 'review', 'route': route}, 'Model/Explicit', 'medium'),
        ):
            with self.subTest(task=task):
                result = provider.route_task(task, {'model': 'default'})
                self.assertEqual((result['model'], result['reasoning_effort']), (model, effort))
        for task in ({'worker_role': 'broken', 'route': route}, {'worker_role': [], 'route': route},
                     {'worker_role': 'review', 'route': {}}, {'goal': '[swarm-role:review]\nReview this file'}):
            with self.subTest(task=task), self.assertRaises(DelegationRouteError):
                provider.route_task(task, {})

    def test_goal_role_marker_requires_canonical_first_line_and_task_on_second_line(self):
        ctx = self.FakeCtx({'roles': {'scout': {'provider': 'openrouter', 'model': 'Model/Scout', 'effort': 'low'}},
                            'role_selector': 'goal_prefix'})
        mod.register(ctx)
        backend = ctx.registered[0]
        for goal in ('[swarm-role:scout]\n \nRead this file', '[SWARM-ROLE:scout]\nRead this file'):
            with self.subTest(goal=goal), self.assertRaises(DelegationRouteError):
                backend.route_task({'goal': goal}, {})
        default = {'model': 'default'}
        self.assertEqual(backend.route_task({'goal': '[swarm-role-examples]\nRead this file'}, default), default)

    def test_explicit_empty_dict_not_overwritten(self):
        ctx = self.FakeCtx({"providers": {}})
        mod.register(ctx)
        self.assertEqual(ctx.settings["providers"], {})

    def test_bad_role_settings_are_preserved_and_plain_routing_remains_available(self):
        values = {'roles': None, 'default_role': 'not-a-role', 'role_selector': ['settings-private-marker']}
        ctx = self.FakeCtx(dict(values))
        with self.assertLogs(mod.logger, level='WARNING') as logs:
            mod.register(ctx)
        for key, value in values.items():
            self.assertEqual(ctx.settings[key], value)
        self.assertNotIn('settings-private-marker', '\n'.join(logs.output))
        backend = ctx.registered[0]
        self.assertEqual(set(backend.task_parameters({})), {'route'})
        self.assertEqual(backend.route_task({'goal': 'plain'}, {'model': 'default'}), {'model': 'default'})

    def test_explicit_values_kept(self):
        ctx = self.FakeCtx({"providers": {"openrouter": {"max_batch": 3}}})
        mod.register(ctx)
        provider = ctx.registered[0]
        self.assertEqual(provider.provider_limits(), {"openrouter": 3})
        self.assertEqual(provider.name, "delegator-route")


if __name__ == "__main__":
    unittest.main(verbosity=2)
