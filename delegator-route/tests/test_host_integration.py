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
            for name in ('plugin.yaml', '__init__.py'):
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

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
    if not result.wasSuccessful():
        raise SystemExit(1)
    print('offline host suite complete', result.testsRun)


if __name__ == '__main__':
    if sys.argv[1:] == ['--isolated']:
        isolated_suite()
    else:
        unittest.main()
