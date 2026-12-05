"""Offline durable continue regression against stock, old-patch, and fixed hosts.

Set PYTHONPATH to the Hermes source tree (or an isolated patched tree), then run
    python -B -m unittest discover -s tests -p test_recovery_drift.py -v
DELEGATOR_ROUTE_RECOVERY_MODE selects stock, old-patch, or fixed (default
with DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK=1; otherwise stock). Both patched
modes use the same expectations, so old-patch is the RED control.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

PLUGIN = Path(__file__).resolve().parents[1]
PLUGIN_ID = 'custom-plugins/delegator-route'
BACKEND = 'delegator-route'
SID = 'sa-fixture'
CHILD_SESSION = 'child-fixture'
BASE_URL = 'https://fixture-user:fixture-password@lane.invalid/v1?token=fixture-url-secret'
API_KEY = 'fixture-key-never-stored'


class RecoveryDriftTests(unittest.TestCase):
    def test_isolated_host(self):
        default = 'fixed' if os.environ.get('DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK') == '1' else 'stock'
        mode = os.environ.get('DELEGATOR_ROUTE_RECOVERY_MODE', default)
        self.assertIn(mode, {'stock', 'old-patch', 'fixed'})
        with TemporaryDirectory(prefix='delegator-recovery-test-') as tmp:
            env = {key: os.environ[key] for key in (
                'SystemRoot', 'WINDIR', 'PATH', 'PYTHONPATH', 'PATHEXT', 'DELEGATOR_ROUTE_HOST_OVERLAY',
            ) if key in os.environ}
            env.update({key: tmp for key in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                             'HERMES_HOME', 'TMP', 'TEMP', 'TMPDIR')})
            env.update(PYTHONIOENCODING='utf-8', HERMES_DISABLE_LAZY_INSTALLS='1',
                       HERMES_INSTALL_STATE_DIR=str(Path(tmp) / 'install-state'))
            run = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--isolated', mode],
                                 cwd=tmp, env=env, capture_output=True, encoding='utf-8', errors='replace', timeout=90)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn('offline recovery suite complete', run.stdout)
            print(run.stdout.strip())


def isolated_suite(mode):
    home = Path(os.environ['HERMES_HOME']).resolve()
    if not home.name.startswith('delegator-recovery-test-') or home != Path.home().resolve() or home != Path.cwd().resolve():
        raise SystemExit('Use unittest to start the isolated recovery fixture.')

    external_actions = []

    def no_external_actions(event, _args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'subprocess.Popen', 'os.system'}:
            external_actions.append(event)
            raise AssertionError('Unexpected external action: ' + event)

    sys.addaudithook(no_external_actions)
    import agent
    import tools
    # Optional sparse overlay: just the paths touched by the patch, no full host copy required.
    if overlay := os.environ.get('DELEGATOR_ROUTE_HOST_OVERLAY'):
        for package in (agent, tools):
            package.__path__.insert(0, str(Path(overlay) / package.__name__))

    import hermes_yaml as yaml
    from agent.delegation_provider import DelegationProvider
    from hermes_cli import plugins
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope
    from tools import delegate_tool as delegate, delegate_tool_config as config, delegate_tool_dispatch as dispatch
    from tools import delegate_tool_resumable as durable
    from tools.delegate_tool_routes import resolve_task_routes
    import run_agent

    if hasattr(DelegationProvider, 'runtime_route_plan') != (mode != 'stock'):
        raise AssertionError('Host patch presence does not match the test mode.')

    class Cases(unittest.TestCase):
        def setUp(self):
            fixture = self.enterContext(TemporaryDirectory(dir=home))
            self.enterContext(patch.dict(os.environ, {'HERMES_HOME': fixture}))
            self.config_path = Path(fixture) / 'config.yaml'
            dest = Path(fixture) / 'plugins' / PLUGIN_ID
            dest.mkdir(parents=True)
            for name in ('plugin.yaml', '__init__.py', 'swarm.py'):
                shutil.copyfile(PLUGIN / name, dest / name)
            bundled = Path(fixture) / 'bundled'
            shutil.copytree(Path(plugins.__file__).resolve().parents[1] / 'plugins/delegation/default',
                            bundled / 'delegation/default', ignore=shutil.ignore_patterns('__pycache__'))
            self.enterContext(patch.object(plugins, 'get_bundled_plugins_dir', return_value=bundled))
            self.role = {'provider': 'custom:lane', 'model': 'fixture-model', 'effort': 'low'}
            self.delegation = {'backend': BACKEND, 'provider': 'custom:lane', 'model': 'fixture-model',
                               'reasoning_effort': 'low'}
            self.settings = {'role_selector': 'goal_prefix', 'roles': {'scout': self.role}}
            self.provider = {'base_url': BASE_URL, 'api_key': API_KEY, 'api_mode': 'chat_completions'}
            self.save()
            self.store = self.enterContext(open_persistence(profile_scope(), eager=True))
            self.parent = SimpleNamespace(session_id='parent-fixture', _session_db=self.store, _delegate_depth=0,
                                          persistence=self.store, model='parent-model', provider='custom:lane',
                                          base_url=BASE_URL,
                                          api_mode='chat_completions', api_key=API_KEY, platform='cli',
                                          reasoning_config={'enabled': True, 'effort': 'low'},
                                          enabled_toolsets=[], disabled_toolsets=[], request_overrides={},
                                          _active_children=[], _safe_print=lambda _: None)
            self.store.sessions.create(NewSession(session_id=self.parent.session_id, source='cli'))
            self.builds = []
            self.enterContext(patch.object(run_agent, 'AIAgent', side_effect=self.build))
            # No child execution: record the real _start path reaching dispatch with a constructed child.
            self.run_batch = self.enterContext(patch.object(dispatch, '_run_batch', return_value='{"dispatched": true}'))
            self.enterContext(patch.object(durable, '_owner_identity', return_value={
                'owner_pid': os.getpid(), 'owner_started_at': 1.0,
            }))

        def save(self):
            self.config_path.write_text(yaml.safe_dump({
                'model': {'provider': 'custom:lane', 'default': 'parent-model'},
                'delegation': self.delegation,
                'plugins': {'enabled': [PLUGIN_ID], 'entries': {PLUGIN_ID: {'settings': self.settings}}},
                'providers': {'lane': self.provider, 'other': {**self.provider, 'api_key': 'fixture-other-key'}},
            }), encoding='utf-8')
            plugins.discover_plugins(force=True)

        def build(self, **kwargs):
            self.builds.append(kwargs)
            db = kwargs['session_db']
            self.addCleanup(db.close)
            return SimpleNamespace(session_id=kwargs['session_id'] or CHILD_SESSION, model=kwargs['model'],
                                   _parent_session_id=self.parent.session_id, _session_db=db, persistence=db,
                                   _persist_disabled=False, tool_progress_callback=None)

        def spawn_record(self, *, goal='[swarm-role:scout]\nRead the fixture.', legacy=False):
            task = {'goal': goal}
            routes, error = resolve_task_routes([task], config._load_config(), self.parent)
            self.assertIsNone(error)
            self.assertIsNone(routes[0].error)
            children, error = delegate._build_children([task], [None], routes, top_role='leaf', max_iterations=1,
                                                       parent_agent=self.parent, live_deleg_id=None, live_writers=[])
            self.assertIsNone(error)
            _, _, child = children[0]
            record = durable._spec(child)
            assert record is not None
            self.assertEqual(record['route_request'], {})  # goal-prefix selectors do not add a request key
            self.store.messages.append(CHILD_SESSION, NewMessage.from_live({'role': 'user', 'content': goal}))
            self.store.messages.append(CHILD_SESSION, NewMessage.from_live({'role': 'assistant', 'content': 'Paused.'}))
            if legacy:
                # Simulate the exact old record: same request and endpoint, no new fingerprint.
                record.pop('route_fingerprint', None)
                self.assertTrue(durable._upsert(self.store.coordination, SID,
                    {**record, 'owners': [self.parent.session_id]}, state='resumable', pinned=True,
                    expires_at=None, expected=None))
            else:
                run = SimpleNamespace(child=child, subagent_id=SID, parent_agent=self.parent, worktree_info=None)
                with patch.object(durable, '_child_cwd', return_value=None):
                    durable.record_start(run)
                    durable.record_stop(run, {'status': 'failed', 'failure_reason': 'rate_limit'})
            stored = self.store.coordination.get_subagent(subagent_id=SID)
            self.assertEqual(stored.state.value, 'resumable')
            return stored.document

        def resume(self):
            return json.loads(delegate.delegate_task(action='continue', subagent_id=SID, message='Go on.',
                                                     parent_agent=self.parent))

        def assert_refused(self, error_hint='route changed'):
            response = self.resume()
            text = response.get('error', '')
            self.assertEqual(len(self.builds), 1, [
                (b['model'], b['reasoning_config'], b['api_mode']) for b in self.builds
            ])
            self.assertIn(error_hint, text)
            self.assertIn('Spawn a new task', text)
            for secret in ('fixture-password', 'fixture-url-secret', API_KEY):
                self.assertNotIn(secret, text)
            self.assertEqual(self.store.coordination.get_subagent(subagent_id=SID).state.value, 'resumable')
            self.run_batch.assert_not_called()

        def test_model_drift(self):
            self.spawn_record()
            self.role['model'] = 'fixture-model-v2'
            self.save()
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
                self.assertEqual(self.builds[-1]['model'], 'fixture-model')
            else:
                self.assert_refused()

        def test_effort_drift(self):
            self.spawn_record()
            self.role['effort'] = 'high'
            self.save()
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
                self.assertEqual(self.builds[-1]['reasoning_config']['effort'], 'high')
            else:
                self.assert_refused()

        def test_protocol_drift(self):
            self.spawn_record()
            self.provider['api_mode'] = 'anthropic_messages'
            self.save()
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
                self.assertEqual(self.builds[-1]['api_mode'], 'anthropic_messages')
            else:
                self.assert_refused()

        def test_goal_prefix_backend_switch_even_when_runtime_matches(self):
            self.spawn_record()
            self.delegation['backend'] = 'default'
            self.save()  # same provider, endpoint, model, and effort; bundled backend ignores the goal marker
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
            else:
                self.assert_refused()

        def test_unchanged_route_after_key_rotation(self):
            record = self.spawn_record()
            encoded = json.dumps(record)
            for secret in ('fixture-password', 'fixture-url-secret', API_KEY, BASE_URL):
                self.assertNotIn(secret, encoded)
            if mode != 'stock':
                self.assertRegex(record.get('route_fingerprint', ''), r'^v1:[0-9a-f]{64}$')
            else:
                self.assertNotIn('route_fingerprint', record)
            self.provider['api_key'] = 'fixture-rotated-key'
            self.save()
            self.assertTrue(self.resume().get('dispatched'))
            self.assertEqual(self.builds[-1]['session_id'], CHILD_SESSION)
            self.assertEqual(self.builds[-1]['api_key'], 'fixture-rotated-key')

        def test_legacy_record_is_refused_without_reresolving(self):
            self.spawn_record(legacy=True)
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
            else:
                with patch('tools.delegate_tool_routes.resolve_task_routes', wraps=resolve_task_routes) as resolve:
                    self.assert_refused('legacy')
                resolve.assert_not_called()

        def test_resolution_exception_releases_claim_without_leaking_details(self):
            self.spawn_record()
            # The route wrapper may fail outside its per-task handling (e.g. in scope loading).
            with patch('tools.delegate_tool_routes.resolve_task_routes', side_effect=RuntimeError(API_KEY)):
                if mode == 'stock':
                    with self.assertRaises(RuntimeError):
                        self.resume()
                    self.assertEqual(self.store.coordination.get_subagent(subagent_id=SID).state.value, 'claimed')
                else:
                    self.assert_refused('could not be re-resolved')

        def test_provider_identity_drift_on_one_endpoint_is_refused(self):
            self.spawn_record()
            self.role['provider'] = 'custom:other'
            self.save()
            self.assert_refused('different endpoint')

        def test_pinned_backend_is_unchanged_by_global_switch(self):
            self.parent._delegation_backend = BACKEND
            self.spawn_record()
            self.delegation['backend'] = 'default'
            self.save()
            self.assertTrue(self.resume().get('dispatched'))

        def use_ordinary_default(self, *, legacy=False):
            self.delegation.clear()
            self.delegation['backend'] = 'default'
            self.save()
            self.spawn_record(goal='Read the fixture without a role or explicit route.', legacy=legacy)

        def test_ordinary_default_without_optional_route_metadata(self):
            # Wrapper agents can expose a non-string placeholder for an optional field.
            self.parent.requested_provider = Mock()
            del self.parent.reasoning_config
            del self.parent.api_mode
            self.use_ordinary_default()
            self.assertTrue(self.resume().get('dispatched'))
            self.assertIsNone(self.builds[-1]['reasoning_config'])
            self.assertIsNone(self.builds[-1]['api_mode'])

        def test_legacy_default_is_also_unverifiable(self):
            self.use_ordinary_default(legacy=True)
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
            else:
                self.assert_refused('legacy')

        def test_ordinary_default_can_continue(self):
            self.use_ordinary_default()
            self.assertTrue(self.resume().get('dispatched'))
            self.assertEqual(self.builds[-1]['model'], 'parent-model')
            self.assertEqual(self.builds[-1]['reasoning_config']['effort'], 'low')

        def test_ordinary_default_does_not_keep_an_old_model(self):
            self.use_ordinary_default()
            self.parent.model = 'parent-model-v2'
            if mode == 'stock':
                self.assertTrue(self.resume().get('dispatched'))
                self.assertEqual(self.builds[-1]['model'], 'parent-model')
            else:
                self.assert_refused()

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
    if external_actions:
        raise AssertionError(f'Unexpected external actions: {external_actions}')
    if not result.wasSuccessful():
        raise SystemExit(1)
    print(f'offline recovery suite complete: {mode}, {result.testsRun} passed')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--isolated':
        isolated_suite(sys.argv[2])
    else:
        unittest.main()
