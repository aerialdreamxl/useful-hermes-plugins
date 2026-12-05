"""Hermes v0.23.4 integration tests. Child execution is stubbed; no network or live profile.

Run with the host interpreter + PYTHONPATH pointing at the Hermes source tree:
    python -B -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1]
PLUGIN_ID = 'custom-plugins/delegator-route'
BACKEND = 'delegator-route'
ALPHA = 'http://127.0.0.1:10/v1'
BETA = 'http://127.0.0.1:11/v1'


def task(provider, model='routed-model', effort='high'):
    return {'goal': 'Perform the fixture task', 'route': {'provider': provider, 'model': model, 'effort': effort}}


class HostIntegrationTests(unittest.TestCase):
    def test_isolated_host(self):
        # Fresh interpreter: registry/config caches must never leak into the unit tests.
        with TemporaryDirectory(prefix='delegator-route-test-') as home:
            env = {key: os.environ[key] for key in (
                'SystemRoot', 'WINDIR', 'PATH', 'PYTHONPATH', 'PATHEXT', 'TMP', 'TEMP',
            ) if key in os.environ}
            env.update({key: home for key in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'HERMES_HOME')})
            env['PYTHONIOENCODING'] = 'utf-8'
            if os.environ.get('DELEGATOR_ROUTE_CASE'):
                env['DELEGATOR_ROUTE_CASE'] = os.environ['DELEGATOR_ROUTE_CASE']
            if os.environ.get('DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK') == '1':
                env['DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK'] = '1'
            run = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--isolated'], env=env,
                                 capture_output=True, encoding='utf-8', errors='replace', timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn('offline host suite complete', run.stdout)
            print(run.stdout.strip())


def isolated_suite():
    import json
    import shutil
    import tempfile

    home = Path(os.environ['HERMES_HOME']).resolve()
    if home.name.startswith('delegator-route-test-') is False or Path.home().resolve() != home:
        raise SystemExit('Use unittest to start the isolated fixture, not --isolated directly.')

    def no_external_actions(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'subprocess.Popen', 'os.system'}:
            raise AssertionError('Unexpected external action: ' + event)

    sys.addaudithook(no_external_actions)
    import hermes_yaml as yaml
    from agent.delegation_provider import DelegationProvider
    from agent.delegation_registry import get_active_provider
    from hermes_cli import plugins as pm
    from hermes_cli import runtime_provider as rp
    from tools import delegate_tool as dt
    from tools import delegate_tool_routes as dr
    from tools.delegate_tool_continue import _durable_spec
    from tools.delegate_tool_resumable import _spec, endpoint_identity
    from tools.registry import registry

    class Cases(unittest.TestCase):
        def setUp(self):
            home = Path(os.environ['HERMES_HOME'])
            self.temp = tempfile.TemporaryDirectory(dir=home)
            self.addCleanup(self.temp.cleanup)
            scope = Path(self.temp.name)
            self.addCleanup(patch.stopall)
            patch.dict(os.environ, {'HERMES_HOME': str(scope), 'OPENROUTER_API_KEY': 'fixture-only-openrouter'}).start()
            self.config_path = scope / 'config.yaml'
            plugin_dest = scope / 'plugins' / PLUGIN_ID
            plugin_dest.mkdir(parents=True)
            for name in ('plugin.yaml', '__init__.py', 'swarm.py'):
                shutil.copyfile(PLUGIN / name, plugin_dest / name)
            bundled = scope / 'bundled'
            shutil.copytree(Path(pm.__file__).resolve().parents[1] / 'plugins/delegation/default',
                            bundled / 'delegation/default', ignore=shutil.ignore_patterns('__pycache__'))
            patch.object(pm, 'get_bundled_plugins_dir', return_value=bundled).start()
            self.cfg = {'model': {'provider': 'auto', 'base_url': 'http://127.0.0.1:9/v1', 'default': 'main-fixture'},
                        'delegation': {'backend': BACKEND, 'model': 'default-fixture'},
                        'plugins': {'enabled': [PLUGIN_ID], 'entries': {PLUGIN_ID: {'settings': {}}}},
                        'providers': {'alpha': {'name': 'First Lane', 'base_url': ALPHA, 'api_key': 'fixture-only-alpha'},
                                      'beta': {'name': 'Second Lane', 'base_url': BETA, 'api_key': 'fixture-only-beta'}}}
            self.parent = SimpleNamespace(session_id='review-fixture', _session_db=None, model='parent-fixture',
                                          provider='fixture-provider', request_overrides={}, _safe_print=lambda line: None)

        def save(self):
            self.config_path.write_text(yaml.safe_dump(self.cfg), encoding='utf-8')

        def discover(self, settings=None) -> Any:
            if settings is not None:
                self.cfg['plugins']['entries'][PLUGIN_ID]['settings']['providers'] = settings
            self.save()
            pm.discover_plugins(force=True)
            return get_active_provider(self.cfg['delegation'])

        def resolve(self, *tasks):
            routes, error = dr.resolve_task_routes(list(tasks), self.cfg['delegation'], self.parent)
            self.assertIsNone(error)
            self.assertEqual(len(routes), len(tasks))
            return routes

        def set_caps(self, caps):
            self.cfg['plugins']['entries'][PLUGIN_ID]['settings']['providers'] = caps

        def test_route_catalog_registered_for_model_dispatch(self):
            from hermes_cli.tools_config import _get_platform_tools
            from model_tools import get_tool_definitions, handle_function_call

            self.cfg['providers']['alpha']['models'] = {'Model/A': {'description': 'metadata marker'}}
            self.cfg['providers']['alpha']['default_model'] = 'Model/Default'
            self.discover()
            enabled = sorted(_get_platform_tools(self.cfg, 'cli'))
            tools = {item['function']['name']: item['function'] for item in get_tool_definitions(
                enabled_toolsets=enabled, quiet_mode=True, skip_tool_search_assembly=True)}
            self.assertTrue('list_delegation_routes' in tools, 'query tool missing from CLI model schema')
            self.assertIn('list_delegation_routes', tools['delegate_task']['description'])
            self.assertEqual(set(tools['list_delegation_routes']['parameters']['properties']), {'provider'})
            choices = json.loads(handle_function_call('list_delegation_routes', {}))
            self.assertEqual(choices, {'providers': ['custom:alpha', 'custom:beta'],
                                       'default_route': {'provider': None, 'model': 'default-fixture'}})
            self.assertEqual(self.catalog('custom:alpha'), {'provider': 'custom:alpha',
                             'models': ['Model/A', 'Model/Default'], 'default_model': 'Model/Default'})

        def catalog(self, provider=None):
            args = {} if provider is None else {'provider': provider}
            raw = registry.dispatch('list_delegation_routes', args)
            assert isinstance(raw, str)
            return json.loads(raw)

        def test_route_catalog_preserves_named_and_builtin_identities(self):
            self.cfg['providers'].update({
                'moa': {'base_url': ALPHA, 'models': ['named/Model']},
                'beta': {'base_url': ALPHA},
                'Disabled': {'base_url': ALPHA, 'enabled': False},
                'Conflicting Key': {'base_url': ALPHA},
                'conflicting-key': {'base_url': BETA},
                'zai': {'models': ['GLM/Example', {'id': 'GLM/Other'}, 'GLM/Example']},
            })
            self.cfg['custom_providers'] = [
                {'name': 'Legacy Lane', 'url': BETA, 'model': 'legacy/Default',
                 'models': ['Legacy/Case', 'legacy/case', {'name': 'Legacy/Case'}, {'id': 'Legacy/More'}]},
                {'name': 'Legacy Disabled', 'url': BETA, 'enabled': False},
            ]
            self.cfg['model'] = {'provider': 'openrouter', 'default': 'Router/Main'}
            self.cfg['delegation'].update(provider='moa', model='builtin/Model')
            self.discover()
            raw = registry.dispatch('list_delegation_routes', {})
            assert isinstance(raw, str)
            self.assertEqual(json.loads(raw), {
                'providers': ['custom:alpha', 'custom:beta', 'custom:legacy-lane', 'custom:moa', 'moa', 'openrouter', 'zai'],
                'default_route': {'provider': 'moa', 'model': 'builtin/Model'},
            })
            for provider, models, default in (
                ('custom:alpha', [], None), ('custom:beta', [], None),
                ('moa', ['builtin/Model'], None), ('custom:moa', ['named/Model'], None),
                ('openrouter', ['Router/Main'], None), ('zai', ['GLM/Example', 'GLM/Other'], None),
                ('custom:legacy-lane', ['Legacy/Case', 'Legacy/More', 'legacy/Default', 'legacy/case'], 'legacy/Default'),
            ):
                self.assertEqual(self.catalog(provider), {'provider': provider, 'models': models, 'default_model': default})
            unknown = 'not-for-output-https://catalog.invalid/diagnostic-marker'
            error = self.catalog(unknown)
            self.assertIn('error', error)
            self.assertNotIn(unknown, error['error'])
            self.assertIn('error', self.catalog('   '))

        def test_route_catalog_omits_unmatched_direct_models_and_disabled_hints(self):
            self.cfg['custom_providers'] = [{'name': 'Legacy Disabled', 'url': BETA, 'enabled': False}]
            self.cfg['model'] = {'provider': 'custom:alpha', 'default': 'Unrelated/Model', 'base_url': BETA}
            self.cfg['delegation'].update(provider='custom:legacy-disabled', model='Disabled/Model')
            self.discover()
            self.assertEqual(self.catalog('custom:alpha')['models'], [])
            self.assertIn('error', self.catalog('custom:legacy-disabled'))
            self.cfg['model']['base_url'] = ALPHA + '/'
            self.save()
            self.assertEqual(self.catalog('custom:alpha')['models'], ['Unrelated/Model'])

        def test_route_catalog_is_local_safe_and_fresh(self):
            from hermes_cli import config as host_config, models
            from hermes_cli import runtime_provider_custom as rpc
            from agent import credential_pool

            self.cfg['model'] = {'provider': 'openai', 'default': 'Main/Model'}
            self.cfg['providers']['alpha'].update(
                key_env='FIXTURE_CATALOG_SECRET', key_cmd='credential-command-marker',
                models={'First/Case': {'metadata': 'metadata-marker'}},
                extra_headers={'Authorization': 'header-marker'})
            self.discover()
            with patch.object(rp, 'resolve_runtime_provider', side_effect=AssertionError('runtime-lookup')), patch.object(
                credential_pool, 'load_pool', side_effect=AssertionError('credential-pool')), patch.object(
                rpc, 'get_secret_str', side_effect=AssertionError('secret-lookup')), patch.object(
                models, 'provider_model_ids', side_effect=AssertionError('live-catalog')), patch.object(
                host_config, 'save_config', side_effect=AssertionError('config-write')):
                before = self.config_path.read_bytes()
                result = self.catalog('custom:alpha')
                self.assertEqual(result['models'], ['First/Case'])
                self.assertEqual(self.catalog('openai')['models'], ['Main/Model'])
                self.assertEqual(self.config_path.read_bytes(), before)
                for marker in (ALPHA, 'fixture-only-alpha', 'credential-command-marker', 'metadata-marker', 'header-marker'):
                    self.assertNotIn(marker, json.dumps(result))
                self.cfg['providers']['alpha']['models'] = ['New/Case', 'New/Case']
                self.save()
                self.assertEqual(self.catalog('custom:alpha')['models'], ['New/Case'])
                self.config_path.write_text('bad: [sensitive-error-marker', encoding='utf-8')
                error = self.catalog('custom:alpha')
                self.assertIn('error', error)
                self.assertNotIn('sensitive-error-marker', error['error'])

        def test_route_catalog_does_not_expand_templates_or_touch_config_backend(self):
            from hermes_cli import config as host_config, config_backend, config_backups
            import providers as provider_plugins

            managed = self.config_path.parent / 'managed'
            managed.mkdir()
            (managed / 'config.yaml').write_text('providers:\n  alpha:\n    default_model: Managed/Model\n', encoding='utf-8')
            self.cfg['delegation'].update(provider='${env:FIXTURE_ID}', model='prefix/${FIXTURE_ID}')
            self.cfg['providers']['alpha']['models'] = [
                'Local/Model', '${env:FIXTURE_ID}', {'id': 'prefix/${FIXTURE_ID}'},
                'https://fixture.invalid/not-a-model', 'sk-or-v1-' + 'F' * 64,
            ]
            self.discover()
            with patch.dict(os.environ, {'FIXTURE_ID': 'fixture-expanded-private-marker', 'HERMES_MANAGED_DIR': str(managed)}), patch.object(
                config_backups, 'backup_config', wraps=config_backups.backup_config) as backup, patch.object(
                host_config, '_env_ref_lookup', wraps=host_config._env_ref_lookup) as expand, patch.object(
                provider_plugins, 'list_providers', wraps=provider_plugins.list_providers) as probe:
                result = self.catalog('custom:alpha')
                self.assertEqual(result['models'], ['Local/Model', 'Managed/Model'])
                self.assertEqual(self.catalog()['default_route'], {'provider': None, 'model': None})
                self.assertNotIn('fixture-expanded-private-marker', result['models'])
                backup.assert_not_called()
                expand.assert_not_called()
                probe.assert_not_called()

            # The tool must reject a non-file deployment without opening even a cached backend.
            with patch.dict(os.environ, {config_backend.BACKEND_ENV: 'remote'}), patch.object(
                config_backend, 'get_config_backend', side_effect=AssertionError('backend touched')) as get_backend:
                error = self.catalog('custom:alpha')
                self.assertIn('local file', error['error'])
                get_backend.assert_not_called()

        def test_route_catalog_does_not_read_values_from_an_expanded_worker_snapshot(self):
            from agent import safe_worker_policy

            self.cfg['providers']['alpha']['models'] = ['Local/Model', '${env:FIXTURE_ID}', 'New/File']
            self.cfg['delegation'].update(provider='custom:alpha', model='${env:FIXTURE_ID}')
            self.discover()
            frozen = {'providers': {'alpha': {'base_url': ALPHA, 'models': ['Local/Model', 'expanded-private-marker']},
                                    'beta': {'base_url': ALPHA, 'models': ['Wrong/Endpoint']}},
                      'delegation': {'provider': 'custom:alpha', 'model': 'expanded-private-marker'}}
            with patch.object(safe_worker_policy, 'worker_config_snapshot', return_value=frozen):
                self.assertEqual(self.catalog('custom:alpha')['models'], ['Local/Model'])
                result = self.catalog()
                self.assertEqual(result, {'providers': ['custom:alpha'],
                                        'default_route': {'provider': 'custom:alpha', 'model': None}})

        def test_route_catalog_does_not_guess_frozen_state_in_a_plugin_host(self):
            from hermes_cli.config_backend import FileBackend
            from hermes_cli.plugin_isolation import HOST_PROCESS_ENV

            self.discover()
            with patch.dict(os.environ, {HOST_PROCESS_ENV: '1'}), patch.object(
                FileBackend, 'read_path', side_effect=AssertionError('isolated tool read raw config')) as read:
                self.assertIn('in-process', self.catalog()['error'])
                read.assert_not_called()

        def test_route_catalog_omits_the_generic_custom_provider_alias(self):
            self.cfg['model'] = {'provider': 'ollama', 'default': 'Local/Model'}
            self.discover()
            self.assertEqual(self.catalog()['providers'], ['custom:alpha', 'custom:beta'])
            self.assertIn('error', self.catalog('custom'))
            self.assertIn('error', self.catalog('ollama'))
            self.cfg['custom_providers'] = [{'name': 'ollama', 'url': BETA}]
            self.save()
            self.assertEqual(self.catalog('custom:ollama')['models'], ['Local/Model'])

        def test_route_catalog_omits_non_string_model_values(self):
            self.cfg['providers']['alpha']['models'] = ['Local/Model']
            self.cfg['model'] = {'default': {'provider': 'custom:alpha', 'model': ['Not/A/Model'],
                                           'default': 'Shadowed/Nested'}, 'name': 'Shadowed/Outer'}
            self.discover()
            self.save()  # Exercise the raw file, not a config the loader may already have normalized.
            self.assertEqual(self.catalog('custom:alpha')['models'], ['Local/Model'])
            self.cfg['model']['default']['model'] = 'Literal/Nested'
            self.save()
            self.assertEqual(self.catalog('custom:alpha')['models'], ['Literal/Nested', 'Local/Model'])

        def test_route_catalog_counts_disabled_legacy_rows_when_checking_collisions(self):
            enabled = {'name': 'Shared Legacy', 'url': ALPHA, 'models': ['Legacy/Model']}
            disabled = {'name': 'Shared Legacy', 'url': BETA, 'enabled': False}
            self.cfg['custom_providers'] = [enabled, disabled]
            self.discover()
            provider = 'custom:shared-legacy'
            self.assertIn('ambiguous', self.resolve(task(provider))[0].error or '')
            self.assertNotIn(provider, self.catalog()['providers'])
            self.assertIn('error', self.catalog(provider))
            self.cfg['custom_providers'] = [disabled, enabled]
            self.save()
            self.assertIn('error', self.catalog(provider))
            self.cfg['custom_providers'] = [enabled]
            self.save()
            self.assertEqual(self.catalog(provider)['models'], ['Legacy/Model'])

        def test_legacy_duplicate_is_ambiguous_even_when_host_deduplicates_it(self):
            row = {'name': 'Shared Legacy', 'url': ALPHA, 'model': 'Legacy/Model'}
            self.cfg['custom_providers'] = [{**row, 'api_key': 'fixture-only-first'},
                                            {**row, 'api_key': 'fixture-only-second'}]
            self.discover()
            provider = 'custom:shared-legacy'
            good, bad = self.resolve(task('beta'), task(provider))
            self.assertIsNone(good.error)
            self.assertIn('ambiguous', bad.error or '')
            self.assertEqual(bad.creds, {})
            self.assertNotIn(provider, self.catalog()['providers'])

        def test_provider_config_refuses_disabled_legacy_route_and_role(self):
            self.cfg['custom_providers'] = [{'name': 'Paused Lane', 'url': ALPHA, 'enabled': False,
                                             'api_key': 'fixture-only-paused'}]
            self.cfg['plugins']['entries'][PLUGIN_ID]['settings']['roles'] = {
                'scout': task('custom:paused-lane')['route']}
            self.discover()
            named, alias, role, sibling = self.resolve(
                task('custom:paused-lane'), task('Paused Lane'),
                {'goal': 'Read the fixture', 'worker_role': 'scout'}, task('beta'))
            for bad in (named, alias, role):
                self.assertIn('disabled', bad.error or '')
                self.assertEqual(bad.creds, {})
            self.assertNotIn('custom:paused-lane', self.catalog()['providers'])
            self.assertIsNone(sibling.error)

        def test_provider_config_refuses_disabled_builtin_alias(self):
            self.cfg['providers']['zai'] = {'enabled': False}
            self.discover()
            with patch.dict(os.environ, {'GLM_API_KEY': 'fixture-only-zai', 'ZAI_API_KEY': 'fixture-only-zai'}):
                canonical, alias, sibling = self.resolve(task('zai'), task('glm'), task('beta'))
            for bad in (canonical, alias):
                self.assertIn('disabled', bad.error or '')
                self.assertEqual(bad.creds, {})
            self.assertIsNone(sibling.error)

        def test_provider_config_quarantines_nonstr_address_during_registration(self):
            self.cfg['providers']['bad'] = {'api': ['fixture-address-not-a-string']}
            with self.assertLogs(level='WARNING') as logs:
                backend = self.discover({'bad': {'max_batch': 2}, 'beta': {'max_batch': 3}})
            self.assertEqual(backend.provider_limits(), {'custom:beta': 3})
            self.assertNotIn('fixture-address-not-a-string', '\n'.join(logs.output))
            for bad in self.resolve(task('bad'), task('custom:bad')):
                self.assertIn('invalid endpoint', bad.error or '')
                self.assertNotIn('fixture-address-not-a-string', bad.error or '')
            self.assertIsNone(self.resolve(task('beta'))[0].error)
            self.assertNotIn('custom:bad', self.catalog()['providers'])

        def test_route_catalog_quarantines_disabled_conflicting_and_broken_entries(self):
            self.cfg['providers']['alpha']['models'] = ['Alpha/Model']
            self.cfg['providers']['custom:alpha'] = {'enabled': False}
            self.cfg['custom_providers'] = [
                {'name': 'Overlapping Lane', 'url': ALPHA, 'key_env': 'FIXTURE_ONE', 'models': ['First']},
                {'name': 'Overlapping Lane', 'url': ALPHA, 'key_env': 'FIXTURE_TWO', 'models': ['Second']},
                {'name': 'Invalid Legacy', 'url': 'fixture-invalid-private-marker'},
            ]
            self.cfg['model'] = {'provider': 'azure-foundry', 'base_url': BETA, 'default': 'Foundry/Model'}
            self.discover()
            with self.assertNoLogs('hermes_cli.config', 'WARNING'):
                result = self.catalog()
                self.assertEqual(result['providers'], ['azure-foundry', 'custom:beta'])
                self.assertEqual(self.catalog('azure-foundry')['models'], ['Foundry/Model'])
                for identity in ('custom:alpha', 'custom:overlapping-lane', 'custom:invalid-legacy'):
                    self.assertIn('error', self.catalog(identity))
            self.cfg['providers']['broken'] = {'base_url': ['not-a-url']}
            self.cfg['providers']['zai'] = {'models': ['GLM/Listed']}
            self.cfg['model'] = {'provider': 'glm', 'default': 'GLM/Main'}
            self.save()
            self.assertEqual(self.catalog('custom:beta')['models'], [])
            self.assertEqual(self.catalog('zai')['models'], ['GLM/Listed', 'GLM/Main'])
            self.assertEqual(self.catalog()['providers'], ['custom:beta', 'zai'])
            self.cfg['providers']['zai']['enabled'] = False
            self.save()
            self.assertEqual(self.catalog()['providers'], ['custom:beta'])
            self.assertIn('error', self.catalog('glm'))

        def test_default_openrouter_and_named_routes(self):
            self.discover()
            schema = registry.get_definitions({'delegate_task'})[0]['function']['parameters']['properties']
            route_schema = schema['tasks']['items']['properties']['route']
            self.assertEqual(route_schema['type'], ['object', 'null'])
            self.assertEqual(set(route_schema['required']), {'provider', 'model', 'effort'})
            absent, null, alpha, beta, explicit = self.resolve({'goal': 'absent'}, {'goal': 'null', 'route': None},
                                                               task('custom:alpha'), task('custom:beta'), task('openrouter'))
            self.assertEqual(absent.creds, null.creds)
            self.assertEqual(absent.creds['model'], 'default-fixture')
            self.assertEqual([r.error for r in (absent, null, alpha, beta, explicit)], [None] * 5)
            self.assertEqual([r.creds['provider'] for r in (alpha, beta, explicit)], ['custom:alpha', 'custom:beta', 'openrouter'])
            self.assertEqual([r.creds['base_url'] for r in (alpha, beta)], [ALPHA, BETA])

        def test_unknown_or_non_explicit_never_uses_router(self):
            self.discover()
            for provider in ('typo-fixture-provider', 'custom:missing-fixture', 'auto', 'custom'):
                with self.subTest(provider=provider):
                    route, = self.resolve(task(provider))
                    self.assertIsNotNone(route.error)
                    self.assertEqual(route.creds, {})

        def test_reserved_provider_and_explicit_custom_are_distinct(self):
            self.cfg['providers']['moa'] = {'base_url': ALPHA, 'api_key': 'fixture-only-moa'}
            self.discover()
            self.assertEqual(rp.resolve_runtime_provider(requested='moa', target_model='demo')['provider'], 'moa')
            builtin, named = self.resolve(task('moa'), task('custom:moa'))
            self.assertIsNone(builtin.error)
            self.assertIsNone(named.error)
            self.assertEqual((builtin.creds['provider'], builtin.creds['base_url']), ('moa', 'moa://local'))
            self.assertEqual((named.creds['provider'], named.creds['base_url']), ('custom:moa', ALPHA))

        def test_named_endpoint_keeps_host_normalization(self):
            self.cfg['providers']['actual-review'] = {'base_url': 'https://api.actual.inc', 'api_key': 'fixture-only-actual'}
            self.cfg['providers']['alpha']['base_url'] = '  ' + ALPHA + '  '
            self.discover()
            for name, expected in (('custom:actual-review', 'https://api.actual.inc/v1'), ('custom:alpha', ALPHA)):
                with self.subTest(name=name):
                    route, = self.resolve(task(name))
                    self.assertIsNone(route.error)
                    self.assertEqual(route.creds['base_url'], expected)

        def test_malformed_endpoint_is_refused_before_building_its_child(self):
            self.cfg['providers']['bad-port'] = {'base_url': 'https://fixture.invalid:not-a-port/v1',
                                                 'api_key': 'fixture-only-bad'}
            self.discover()
            self.assertNotIn('custom:bad-port', self.catalog()['providers'])
            built = []

            def build(**kwargs):
                built.append(kwargs['task_index'])
                if kwargs['task_index'] == 1:
                    raise RuntimeError('The host SDK could not construct this client')
                return SimpleNamespace(tool_progress_callback=None)

            with patch.object(dt, '_build_child_preserving_parent_tools', side_effect=build), patch.object(
                dt, '_run_single_child', side_effect=lambda task_index, **kw: {
                    'task_index': task_index, 'status': 'completed', 'summary': 'fixture child', 'api_calls': 0, 'duration_seconds': 0,
                },
            ):
                output = json.loads(dt.delegate_task(tasks=[task('alpha'), task('bad-port'), task('beta')],
                                                     parent_agent=self.parent))
            self.assertEqual(built, [0, 2])
            self.assertEqual([(r['task_index'], r['status']) for r in output['results']],
                             [(0, 'completed'), (1, 'error'), (2, 'completed')])
            self.assertNotIn('fixture.invalid', json.dumps(output))

        def test_legacy_named_endpoint_uses_host_field_precedence(self):
            self.cfg['custom_providers'] = [{'name': 'legacy-lane', 'base_url': ALPHA, 'url': BETA, 'api_key': 'fixture-only-legacy'}]
            self.discover()
            native = rp.resolve_runtime_provider(requested='custom:legacy-lane', target_model='demo')
            self.assertEqual(native['base_url'], ALPHA)
            route, = self.resolve(task('custom:legacy-lane'))
            self.assertIsNone(route.error)
            self.assertEqual(route.creds['base_url'], ALPHA)

        def test_named_camel_case_endpoint_is_selectable_from_catalog(self):
            self.cfg['providers']['camel'] = {'baseUrl': BETA, 'api_key': 'fixture-only-camel',
                                               'models': ['Camel/Model']}
            self.discover()
            provider = 'custom:camel'
            self.assertEqual(self.catalog(provider)['models'], ['Camel/Model'])
            route, = self.resolve(task(provider, 'Camel/Model'))
            self.assertIsNone(route.error)
            self.assertEqual((route.creds['provider'], route.creds['base_url']), (provider, BETA))

        def test_catalog_reads_builtin_camel_case_default_model(self):
            self.cfg['providers']['zai'] = {'defaultModel': 'GLM/Default', 'models': ['GLM/Listed']}
            self.discover()
            result = self.catalog('zai')
            self.assertEqual(result['default_model'], 'GLM/Default')
            self.assertEqual(result['models'], ['GLM/Default', 'GLM/Listed'])

        def test_named_opencode_endpoint_can_use_host_detected_messages_path(self):
            self.cfg['providers']['oc-lane'] = {'base_url': 'https://opencode.ai/zen/go/v1', 'api_key': 'fixture-only-oc'}
            self.discover()
            with patch.object(rp, 'load_pool', return_value=None):
                native = rp.resolve_runtime_provider(requested='custom:oc-lane', target_model='qwen-test')
                route, = self.resolve(task('custom:oc-lane', 'qwen-test'))
            self.assertEqual(native['api_mode'], 'anthropic_messages')
            self.assertEqual(native['base_url'], 'https://opencode.ai/zen/go')
            self.assertIsNone(route.error)
            self.assertEqual(route.creds['base_url'], native['base_url'])

        def test_hosted_provider_uses_serializable_legacy_route(self):
            if os.environ.get('DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK') != '1':
                self.skipTest('requires the isolated host extension patch')
            backend = self.discover()
            # Match the host proxy marker and forbid methods that return in-process-only plans.
            with patch.object(type(backend), '__hermes_plugin_host_ref__', object(), create=True), patch.object(
                backend, 'runtime_route_plan', side_effect=AssertionError('plan must not cross the host wire'),
            ):
                wrong, right = self.resolve(task('zai'), task('alpha'))
            self.assertIn('openrouter', wrong.error or '')
            self.assertIsNone(right.error)
            self.assertEqual(right.creds['base_url'], ALPHA)

        def test_checked_host_reuses_runtime_for_identical_routes(self):
            if os.environ.get('DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK') != '1':
                self.skipTest('requires the isolated host extension patch')
            self.assertTrue(hasattr(DelegationProvider, 'runtime_route_plan'))
            self.discover()
            with patch.object(rp, 'resolve_runtime_provider', wraps=rp.resolve_runtime_provider) as resolve:
                routes = self.resolve(*(task('alpha') for _ in range(8)))
            self.assertEqual(resolve.call_count, 1)
            self.assertTrue(all(r.error is None and r.creds['base_url'] == ALPHA for r in routes))

        def test_checked_host_does_not_reuse_result_for_changed_expectation(self):
            if os.environ.get('DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK') != '1':
                self.skipTest('requires the isolated host extension patch')
            backend = self.discover()
            select = backend._route_and_expectation
            real = rp.resolve_runtime_provider(requested='custom:alpha', target_model='routed-model')
            seen = 0

            def changing_config(payload, cfg):
                nonlocal seen
                answer, expected = select(payload, cfg)
                seen += 1
                if seen == 2:
                    identity, requested, _, policy = expected
                    expected = (identity, requested, BETA, policy)
                return answer, expected

            with patch.object(backend, '_route_and_expectation', side_effect=changing_config), patch.object(
                rp, 'resolve_runtime_provider', return_value=real,
            ) as resolve:
                before, changed, after = self.resolve(task('alpha'), task('alpha'), task('alpha'))
            self.assertIsNone(before.error)
            self.assertIn('different endpoint', changed.error or '')
            self.assertEqual(changed.creds, {})
            self.assertIsNone(after.error)
            self.assertEqual(resolve.call_count, 2)

        def test_changed_named_endpoint_is_refused(self):
            self.discover()
            resolved = rp.resolve_runtime_provider(requested='custom:alpha', target_model='routed-model')
            with patch.object(rp, 'resolve_runtime_provider', return_value={**resolved, 'base_url': ALPHA + '/other'}):
                route, = self.resolve(task('custom:alpha'))
            self.assertIn('different endpoint', route.error or '')
            self.assertEqual(route.creds, {})

        def test_resolver_error_is_safe_to_return(self):
            self.discover()
            marker = 'fixture-private-endpoint-fragment'
            with patch.object(rp, 'resolve_runtime_provider', side_effect=ValueError(marker)):
                route, = self.resolve(task('alpha'))
            self.assertIn('resolve', route.error or '')
            self.assertNotIn(marker, route.error or '')
            self.assertEqual(route.creds, {})

        def test_starting_local_server_gets_safe_retry_hint(self):
            from hermes_cli.runtime_provider_custom import LocalRuntimeUnavailableError

            self.discover()
            failure = LocalRuntimeUnavailableError('fixture-private-local-detail', retryable=True)
            with patch.object(rp, 'resolve_runtime_provider', side_effect=failure):
                route, = self.resolve(task('llamacpp'))
            self.assertIn('try again in a moment', route.error or '')
            self.assertNotIn('fixture-private-local-detail', route.error or '')
            self.assertEqual(route.creds, {})

        def test_invalid_cap_value_is_not_logged_or_returned(self):
            marker = 'fixture-should-not-be-echoed'
            with self.assertLogs(level='WARNING') as logs:
                self.discover({'alpha': {'max_batch': [marker]}})
            route, = self.resolve(task('alpha'))
            self.assertIn('max_batch', route.error or '')
            self.assertNotIn(marker, route.error or '')
            self.assertNotIn(marker, '\n'.join(logs.output))

        def test_known_provider_mismatch_is_refused(self):
            self.discover()
            # This is the real local-endpoint bypass with fixture credentials; no child is constructed.
            self.assertEqual(rp.resolve_runtime_provider(requested='zai', target_model='routed-model')['provider'], 'openrouter')
            refused, good = self.resolve(task('zai'), task('custom:alpha'))
            self.assertIn('openrouter', refused.error or '')
            self.assertIsNone(good.error)

        def test_two_named_routes_keep_separate_ids_with_same_endpoint(self):
            self.cfg['providers']['beta']['base_url'] = ALPHA
            backend = self.discover({'First Lane': {'max_batch': 1}, ' Custom:BETA ': {'max_batch': 2}})
            self.assertEqual(backend.provider_limits(), {'custom:alpha': 1, 'custom:beta': 2})
            alpha, beta = self.resolve(task(' First Lane '), task('beta'))
            self.assertIsNone(alpha.error)
            self.assertIsNone(beta.error)
            self.assertEqual([r.creds['provider'] for r in (alpha, beta)], ['custom:alpha', 'custom:beta'])
            self.assertEqual([r.creds['base_url'] for r in (alpha, beta)], [ALPHA, ALPHA])
            self.assertNotEqual(alpha.creds['api_key'], beta.creds['api_key'])

        def test_shared_endpoint_headers_cannot_cross_accounts(self):
            from agent import agent_init
            import httpx
            from openai import OpenAI

            self.cfg['providers']['beta']['base_url'] = ALPHA
            self.cfg['providers']['alpha']['extra_headers'] = {'Authorization': 'Bearer fixture-header-a'}
            self.cfg['providers']['gamma'] = {'base_url': BETA, 'api_key': 'fixture-only-gamma',
                                              'extra_headers': {'Authorization': 'Bearer fixture-header-g'}}
            self.discover()
            beta, gamma, alpha = self.resolve(task('beta'), task('gamma'), task('alpha'))
            for blocked in (beta, alpha):
                self.assertIn('shared endpoint', blocked.error or '')
                self.assertEqual(blocked.creds, {})
                self.assertNotIn('fixture-header-a', blocked.error or '')
            self.assertEqual(self.catalog()['providers'], ['custom:gamma'])
            self.assertIsNone(gamma.error)

            # Follow the healthy sibling through real client init and the SDK's outbound headers.
            wire = []

            def capture(request):
                wire.append(request.headers.get('Authorization'))
                return httpx.Response(200, json={'id': 'fixture', 'object': 'chat.completion',
                                                  'created': 0, 'model': 'routed-model', 'choices': []})

            with httpx.Client(transport=httpx.MockTransport(capture)) as transport:
                creds = gamma.creds
                child = SimpleNamespace(provider=creds['provider'], requested_provider=creds['provider'],
                                        api_mode=creds['api_mode'], base_url=creds['base_url'], model=creds['model'],
                                        quiet_mode=True, _apply_user_default_headers=lambda: None,
                                        _create_openai_client=lambda kwargs, **kw: OpenAI(**kwargs, http_client=transport))
                agent_init._init_openai_client(child, creds['api_key'], creds['base_url'], None, 10)
                child.client.chat.completions.create(model=creds['model'], messages=[{'role': 'user', 'content': 'fixture'}])
            self.assertEqual(wire, ['Bearer fixture-header-g'])

        def test_route_guard_blocks_builtin_from_borrowing_another_lanes_header(self):
            self.cfg['model'].update(provider='openrouter', base_url=ALPHA)
            self.cfg['providers']['alpha']['extra_headers'] = {'Authorization': 'Bearer fixture-foreign-header'}
            self.discover()
            bad, good = self.resolve(task('openrouter'), task('beta'))
            self.assertIn('custom request headers', bad.error or '')
            self.assertEqual(bad.creds, {})
            self.assertNotIn('fixture-foreign-header', bad.error or '')
            self.assertIsNone(good.error)

        def test_route_guard_checks_url_as_rewritten_by_openai_client(self):
            self.cfg['model'].update(provider='openrouter', base_url=ALPHA + '?tenant=fixture')
            self.cfg['providers']['alpha']['extra_headers'] = {'Authorization': 'Bearer fixture-foreign-header'}
            self.discover()
            bad, good = self.resolve(task('openrouter'), task('beta'))
            self.assertIn('custom request headers', bad.error or '')
            self.assertEqual(bad.creds, {})
            self.assertIsNone(good.error)

        def test_route_guard_only_strips_query_for_openai_wire(self):
            self.cfg['providers']['alpha'].update(
                extra_headers={'Authorization': 'Bearer fixture-foreign-header'}, ssl_verify=False)
            self.cfg['providers']['chat'] = {'base_url': ALPHA + '?tenant=fixture',
                                            'api_key': 'fixture-only-chat', 'api_mode': 'chat_completions'}
            self.cfg['providers']['messages'] = {'base_url': ALPHA + '?tenant=fixture',
                                                'api_key': 'fixture-only-messages', 'api_mode': 'anthropic_messages'}
            self.discover()
            chat, messages = self.resolve(task('chat'), task('messages'))
            self.assertIn('custom request headers', chat.error or '')
            self.assertIsNone(messages.error)
            self.assertEqual(messages.creds['api_mode'], 'anthropic_messages')
            self.assertEqual(messages.creds['base_url'], ALPHA + '?tenant=fixture')
            self.assertIn('custom:messages', self.catalog()['providers'])
            self.cfg['providers']['alpha'].pop('extra_headers')
            self.save()
            chat, messages = self.resolve(task('chat'), task('messages'))
            self.assertIn('custom TLS settings', chat.error or '')
            self.assertIsNone(messages.error)

        def test_route_guard_blocks_shared_tls_config_and_keeps_unique_tls_route(self):
            self.cfg['providers']['alpha']['ssl_verify'] = False
            self.cfg['providers']['beta'].update(base_url=ALPHA, ssl_verify=True)
            self.cfg['providers']['gamma'] = {'base_url': BETA, 'api_key': 'fixture-only-gamma',
                                              'ssl_ca_cert': 'fixture-ca.pem'}
            self.discover()
            bad_a, bad_b, good = self.resolve(task('alpha'), task('beta'), task('gamma'))
            for bad in (bad_a, bad_b):
                self.assertIn('TLS settings', bad.error or '')
                self.assertEqual(bad.creds, {})
            self.assertIsNone(good.error)
            self.assertEqual(self.catalog()['providers'], ['custom:gamma'])
            from agent.agent_init import _apply_openai_header_policy
            fake = SimpleNamespace(base_url=good.creds['base_url'], model=good.creds['model'],
                                   _apply_user_default_headers=lambda: None)
            kwargs = {'base_url': good.creds['base_url']}
            _apply_openai_header_policy(fake, kwargs)
            self.assertEqual(kwargs.get('ssl_ca_cert'), 'fixture-ca.pem')

        def test_normalized_runtime_endpoint_cannot_pick_up_another_lanes_headers(self):
            self.cfg['providers']['actual-a'] = {'base_url': 'https://api.actual.inc', 'api_key': 'fixture-only-a'}
            self.cfg['providers']['actual-b'] = {'base_url': 'https://api.actual.inc/v1', 'api_key': 'fixture-only-b',
                                                 'extra_headers': {'Authorization': 'Bearer fixture-header-b'}}
            self.discover()
            native = rp.resolve_runtime_provider(requested='custom:actual-a', target_model='routed-model')
            self.assertEqual(native['base_url'], 'https://api.actual.inc/v1')
            bad, good = self.resolve(task('actual-a'), task('beta'))
            self.assertIn('shared endpoint', bad.error or '')
            self.assertIsNone(good.error)
            self.assertNotIn('custom:actual-a', self.catalog()['providers'])

        def test_shared_header_refusal_does_not_poison_valid_settings(self):
            self.cfg['providers']['beta']['base_url'] = ALPHA
            self.cfg['providers']['alpha']['extra_headers'] = {'Authorization': 'Bearer fixture-header-a'}
            backend = self.discover({'custom:alpha': {'max_batch': 2}})
            blocked, = self.resolve(task('alpha'))
            self.assertIn('shared endpoint', blocked.error or '')
            self.assertEqual(backend.provider_limits(), {'custom:alpha': 2})
            self.cfg['providers']['beta']['base_url'] = BETA
            self.save()
            available, = self.resolve(task('alpha'))
            self.assertIsNone(available.error)

        def test_same_display_name_cannot_hide_another_named_key(self):
            self.cfg['providers']['alpha']['name'] = 'beta'
            self.cfg['providers']['alpha']['base_url'] = BETA
            self.discover()
            wrong, good = self.resolve(task('custom:beta'), task('custom:alpha'))
            self.assertIn('ambiguous', wrong.error or '')
            self.assertIsNone(good.error)

        def test_duplicate_canonical_named_key_is_refused(self):
            self.cfg['providers']['ALPHA'] = {'name': 'Duplicate Lane', 'base_url': BETA}
            self.discover()
            route, = self.resolve(task('custom:alpha'))
            self.assertIn('ambiguous', route.error or '')

        def test_official_settings_backfill_and_legacy_compatibility(self):
            entry = self.cfg['plugins']['entries'][PLUGIN_ID]
            entry['config'] = {'providers': {'alpha': {'max_batch': 3}}}
            self.assertEqual(self.discover().provider_limits(), {'custom:alpha': 3})
            disk = yaml.safe_load(self.config_path.read_text(encoding='utf-8'))
            self.assertNotIn('providers', disk['plugins']['entries'][PLUGIN_ID]['settings'])
            entry.pop('config')
            self.discover()
            disk = yaml.safe_load(self.config_path.read_text(encoding='utf-8'))
            self.assertEqual(disk['plugins']['entries'][PLUGIN_ID]['settings']['providers'], {})

        def test_configured_fallback_is_still_inherited(self):
            self.cfg['delegation']['fallback_providers'] = [{'provider': 'openrouter', 'model': 'fallback-fixture'}]
            self.discover()
            route, = self.resolve(task('custom:alpha'))
            self.assertIsNone(route.error)
            self.assertEqual(route.routing_cfg['fallback_providers'], self.cfg['delegation']['fallback_providers'])

        def test_caps_invalid_or_duplicate_apply_to_aliases_only(self):
            backend = self.discover({'First Lane': {'max_batch': 1.5}, 'custom:alpha': {'max_batch': 2},
                                     ' GLM ': {'max_batch': True}, 'custom:beta': {'max_batch': 3}})
            self.assertEqual(backend.provider_limits(), {'custom:beta': 3})
            for spelling in ('alpha', ' Custom:ALPHA ', 'First Lane', 'zai', 'glm'):
                with self.subTest(spelling=spelling):
                    route, = self.resolve(task(spelling))
                    self.assertIn('settings', route.error or '')
            self.assertIn('duplicate', backend.invalid_provider_settings().get('custom:alpha', ''))
            good, default = self.resolve(task('beta'), {'goal': 'default'})
            self.assertIsNone(good.error)
            self.assertIsNone(default.error)

        def test_null_settings_preserved_but_explicit_routes_refused(self):
            self.set_caps(None)
            self.discover()
            explicit, default = self.resolve(task('custom:alpha'), {'goal': 'default'})
            self.assertIn('settings', explicit.error or '')
            self.assertIsNone(default.error)
            self.assertIsNone(yaml.safe_load(self.config_path.read_text(encoding='utf-8'))['plugins']['entries'][PLUGIN_ID]['settings']['providers'])

        def test_roles_through_registered_backend_and_durable_request(self):
            settings = self.cfg['plugins']['entries'][PLUGIN_ID]['settings']
            settings.update(roles={'scout': task('custom:alpha', 'role-scout', 'low')['route'],
                                    'review': task('custom:beta', 'role-review', 'high')['route'],
                                    'broken': {'model': ['fixture-bad']}}, default_role='scout')
            self.discover()
            schema = registry.get_definitions({'delegate_task'})[0]['function']['parameters']['properties']
            self.assertNotIn('worker_role', schema)
            self.assertIn('worker_role', schema['tasks']['items']['properties'])
            self.assertEqual(schema['tasks']['items']['properties']['worker_role']['enum'], ['review', 'scout', None])
            rows = self.resolve({'goal': 'Read the fixture', 'worker_role': 'review'},
                                {'goal': 'Use the default role', 'route': None, 'worker_role': None},
                                {**task('custom:alpha', 'override'), 'worker_role': 'review'},
                                {**task('custom:alpha', 'must-not-run'), 'worker_role': 'broken'},
                                {'goal': 'Legacy role field stays inert', 'role': 'review'},
                                {'goal': 'Empty route is not omission', 'worker_role': 'review', 'route': {}})
            for result, provider, model, effort in (
                (rows[0], 'custom:beta', 'role-review', 'high'), (rows[1], 'custom:alpha', 'role-scout', 'low'),
                (rows[2], 'custom:alpha', 'override', 'high'), (rows[4], 'custom:alpha', 'role-scout', 'low'),
            ):
                self.assertIsNone(result.error)
                self.assertEqual((result.creds['provider'], result.creds['model'], result.reasoning_effort),
                                 (provider, model, effort))
            self.assertIn('worker_role', rows[3].error or '')
            self.assertIn('missing', rows[5].error or '')
            record = _spec(SimpleNamespace(session_id='fixture-role', model='role-review', _delegate_resume={
                'goal': 'Review the fixture', 'route': rows[0], 'endpoint': endpoint_identity('custom:beta', BETA),
            }))
            assert record is not None
            self.assertEqual(record['route_request'], {'worker_role': 'review'})
            rebuilt, err = _durable_spec('fixture-role', record, self.parent)
            self.assertIsNone(err)
            assert rebuilt is not None
            self.assertEqual(rebuilt['route'].creds['model'], 'role-review')
            settings['roles'].pop('review')
            self.discover()
            rebuilt, err = _durable_spec('fixture-role', record, self.parent)
            self.assertIsNone(rebuilt)
            self.assertIn('worker_role', err or '')

        def test_roles_use_same_endpoint_preflight_as_direct_routes(self):
            self.cfg['providers']['beta']['base_url'] = ALPHA
            self.cfg['providers']['alpha']['extra_headers'] = {'Authorization': 'fixture-only-header'}
            self.cfg['providers']['gamma'] = {'base_url': BETA, 'api_key': 'fixture-only-gamma'}
            settings = self.cfg['plugins']['entries'][PLUGIN_ID]['settings']
            settings['roles'] = {'blocked': task('custom:beta')['route'],
                                 'healthy': task('custom:gamma', 'role-healthy', 'low')['route']}
            self.discover()
            direct, by_role, healthy = self.resolve(task('custom:beta'), {'goal': 'Fixture blocked role', 'worker_role': 'blocked'},
                                                    {'goal': 'Fixture healthy role', 'worker_role': 'healthy'})
            for row in (direct, by_role):
                self.assertIn('shared endpoint', row.error or '')
                self.assertNotIn('fixture-only-header', row.error or '')
                self.assertFalse(row.creds)
            self.assertIsNone(healthy.error)
            self.assertEqual((healthy.creds['provider'], healthy.creds['model'], healthy.reasoning_effort),
                             ('custom:gamma', 'role-healthy', 'low'))

        def test_goal_prefix_preserves_route_schema_and_actual_durable_input(self):
            settings = self.cfg['plugins']['entries'][PLUGIN_ID]['settings']
            self.discover()
            baseline = registry.get_definitions({'delegate_task'})[0]
            settings.update(role_selector='goal_prefix', roles={'scout': task('custom:alpha', 'role-scout')['route']})
            self.discover()
            self.assertEqual(registry.get_definitions({'delegate_task'})[0], baseline)
            marker = '[swarm-role:scout]'
            goal = marker + '\r\nRead the fixture file'
            rows = self.resolve({'goal': goal}, {'goal': 'Read this fixture\n' + marker, 'context': marker},
                                {'goal': marker}, {'goal': '[swarm-role:bad]\nRead the fixture'},
                                {'goal': 'Read the fixture', 'worker_role': 'scout'},
                                {**task('custom:beta', 'override'), 'goal': goal})
            self.assertIsNone(rows[0].error)
            self.assertEqual(rows[0].creds['model'], 'role-scout')
            self.assertIsNone(rows[1].error)
            self.assertEqual(rows[1].creds['model'], 'default-fixture')
            for row in rows[2:5]:
                self.assertIsNotNone(row.error)
            self.assertEqual(rows[5].creds['model'], 'override')
            record = _spec(SimpleNamespace(session_id='fixture-prefix', model='role-scout', _delegate_resume={
                'goal': goal, 'route': rows[0], 'endpoint': endpoint_identity('custom:alpha', ALPHA),
            }))
            assert record is not None
            self.assertEqual(record['route_request'], {})
            rebuilt, err = _durable_spec('fixture-prefix', record, self.parent)
            self.assertIsNone(err)
            assert rebuilt is not None
            self.assertEqual(rebuilt['route'].creds['model'], 'role-scout')
            settings['role_selector'] = 'parameter'
            self.discover()
            rebuilt, err = _durable_spec('fixture-prefix', record, self.parent)
            self.assertIsNone(rebuilt)
            self.assertIn('requires goal_prefix', err or '')

        def test_child_dispatch_and_recovery_preserve_boundaries(self):
            self.discover()
            built = []

            def build(**kwargs):
                built.append((kwargs['task_index'], kwargs['model'], kwargs['override_provider']))
                return SimpleNamespace(tool_progress_callback=None)

            with patch.object(dt, '_build_child_preserving_parent_tools', side_effect=build), patch.object(
                dt, '_run_single_child', side_effect=lambda task_index, **kw: {
                    'task_index': task_index, 'status': 'completed', 'summary': 'fixture child', 'api_calls': 0, 'duration_seconds': 0,
                },
            ):
                output = json.loads(dt.delegate_task(tasks=[task('alpha', 'model-a'), task('alpha', effort='turbo'),
                                                           task('beta', 'model-b')], parent_agent=self.parent))
            self.assertEqual([(r['task_index'], r['status']) for r in output['results']], [(0, 'completed'), (1, 'error'), (2, 'completed')])
            self.assertEqual(built, [(0, 'model-a', 'custom:alpha'), (2, 'model-b', 'custom:beta')])
            alpha, = self.resolve(task('custom:alpha', 'model-a'))
            record = _spec(SimpleNamespace(session_id='fixture-child', model='model-a', _delegate_resume={
                'goal': 'fixture', 'route': alpha, 'endpoint': endpoint_identity(alpha.creds['provider'], alpha.creds['base_url']),
            }))
            assert record is not None
            spec, error = _durable_spec('fixture-child', record, self.parent)
            self.assertIsNone(error)
            assert spec is not None
            self.assertEqual(spec['route'].request, record['route_request'])
            self.cfg['delegation']['backend'] = 'default'
            self.save()
            schema = registry.get_definitions({'delegate_task'})[0]['function']['parameters']['properties']
            self.assertNotIn('route', schema['tasks']['items']['properties'])
            spec, error = _durable_spec('fixture-child', record, self.parent)
            self.assertIsNone(spec)
            self.assertIn('does not take', error or '')

    loader = unittest.TestLoader()
    if pattern := os.environ.get('DELEGATOR_ROUTE_CASE'):
        loader.testNamePatterns = [pattern]
    result = unittest.TextTestRunner(verbosity=2).run(loader.loadTestsFromTestCase(Cases))
    if not result.testsRun:
        raise SystemExit('No matching host integration tests.')
    if not result.wasSuccessful():
        raise SystemExit(1)
    print('offline host suite complete', result.testsRun, 'skipped', len(result.skipped))


if __name__ == '__main__':
    if sys.argv[1:] == ['--isolated']:
        isolated_suite()
    else:
        unittest.main()
