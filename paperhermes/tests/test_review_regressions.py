"""Regression checks for the review. All writes and fake auxiliary calls are isolated."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.environ.get('PAPERHERMES_TEST_PACKAGE_PARENT', str(Path(__file__).resolve().parents[2])))
import paperhermes as mod

DESC = 'Classify the request. ' + 'The requested output is a short description. ' * 30


class ReviewRegressions(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))))
        stack.enter_context(patch.object(mod, '_home', return_value=str(self.root)))
        for key, val in {'_compact_store': None, '_compact_loaded': False, '_tool_originals': {},
                         '_attempts': {}, '_errored': {}, '_seen_shapes': {}, '_rearm_pending': {},
                         '_observer': None}.items():
            stack.enter_context(patch.object(mod, key, val))
        stack.enter_context(patch.object(mod, '_settings_keys_present', return_value=set(mod.DEFAULTS)))
        stack.enter_context(patch.object(mod, '_live_tool_originals', return_value={
            name: {'description': DESC, 'schema': {}} for name in ('alpha', 'beta', 'gamma')}))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.cpath = Path(mod._compact_path())

    def _entry(self):
        return mod.engine.make_compact_entry(DESC, {}, 'Classify and describe the request.', 'short')

    def _write_store(self, tools):
        self.cpath.write_text(json.dumps({'version': mod.engine.COMPACT_VERSION, 'tools': tools}), encoding='utf-8')

    def _generate(self, only='', dry=False):
        with patch.object(mod, '_compact_one_batch', return_value={
            'alpha': {'description': 'Classify this request.', 'schema': 'short'},
            'gamma': ['bad entry shape']}):
            return mod._run_compact_tools(None, dry_run=dry, only=only)

    def test_partial_refresh_keeps_unselected(self):
        self._write_store({'beta': self._entry()})
        self._generate(only='alpha')
        self.assertEqual(set(json.loads(self.cpath.read_bytes())['tools']), {'alpha', 'beta'})

    def test_bad_candidate_does_not_abort_or_remove_old_entry(self):
        self._write_store({'gamma': self._entry()})
        try:
            self._generate(only='alpha,gamma')
        except AttributeError as exc:
            self.fail('one invalid candidate stopped the batch: %s' % exc)
        self.assertEqual(set(json.loads(self.cpath.read_bytes())['tools']), {'alpha', 'gamma'})

    def test_new_plan_observes_external_creation_and_removal(self):
        settings = {'use_compact_store': True}
        self.assertEqual(mod._compact_for_plan(None, settings), {})
        self._write_store({'alpha': self._entry()})
        self.assertIn('alpha', (mod._compact_for_plan(None, settings) or {}).get('tools', {}))
        self.cpath.unlink()
        self.assertEqual(mod._compact_for_plan(None, settings), {})

    def test_dry_run_never_replaces_file(self):
        self._write_store({'beta': self._entry()})
        before = self.cpath.read_bytes()
        self._generate(only='alpha', dry=True)
        self.assertEqual(self.cpath.read_bytes(), before)

    def test_all_write_switches_off_no_harvest(self):
        class Ctx:
            def get_config(self, key, default=None):
                return default
        req = {'tools': [{'name': 'alpha', 'description': DESC, 'input_schema': {}}]}
        mod._handle_request(req, Ctx(), 'anthropic_messages', 'sid', 'model')
        self.assertFalse(Path(mod._originals_path()).exists())

    def test_known_fallback_does_not_replan_main_snapshot(self):
        class Ctx:
            def get_config(self, key, default=None):
                return {'fold_tool_desc': True, 'min_savings_chars': 16}.get(key, default)
        req = {'system': 'boot', 'tools': [{'name': 'alpha', 'description': DESC, 'input_schema': {}},
                                           {'name': 'tool_describe', 'description': 'Full tool definitions.', 'input_schema': {}}]}
        with patch.object(mod, '_readback_candidates', return_value=frozenset({'alpha'}), create=True):
            out, _, _ = mod._handle_request(req, Ctx(), 'anthropic_messages', 'sid', 'primary')
            self.assertIsNotNone(out)
            self.assertIsNone(mod._handle_request(req, Ctx(), 'anthropic_messages', 'sid', 'fallback',
                                                  request_meta={'turn_id': 't', 'api_call_count': 1})[0])
            self.assertEqual(mod._freeze_store().lookup('sid')[1]['model'], 'primary')

    def test_terminal_and_ordinary_results_keep_content(self):
        class Ctx:
            def get_config(self, key, default=None):
                return {'observe': False, 'strip_terminal_progress_noise': True}.get(key, default)
            def register_hook(self, name, fn):
                setattr(self, name, fn)
            def register_middleware(self, name, fn):
                pass
        ctx = Ctx()
        self.enterContext(patch.object(mod, "_other_transform_callbacks", return_value=()))
        mod.register(ctx)
        mod._handle_request({'system': 'boot'}, ctx, 'anthropic_messages', 'sid', 'model',
                            request_meta={'api_request_id': 'req'})
        text = 'result:\n---\nA\nA\n\n\nB\n'
        reply = getattr(ctx, 'transform_tool_result')(session_id='sid', tool_name='web_extract', result=text, api_request_id='req')
        self.assertIsNone(reply)

    def test_missing_session_id_does_not_fold(self):
        class Ctx:
            def get_config(self, key, default=None):
                return {'fold_tool_desc': True, 'min_savings_chars': 16}.get(key, default)
        req = {'system': 'boot', 'tools': [{'name': 'alpha', 'description': DESC, 'input_schema': {}}]}
        out, _, _ = mod._handle_request(req, Ctx(), 'anthropic_messages', '', 'model')
        self.assertIsNone(out)


if __name__ == '__main__':
    unittest.main()
