import sys
import threading
from unittest.mock import patch
import unittest

import test_contract as contract


class CwdObservations(contract.ContractFixture):
    def test_registry_has_no_blocking_hook_or_path_context(self):
        self.assertNotIn('pre_tool_call', self.ctx.hooks)
        self.assertIn('post_tool_call', self.ctx.hooks)
        self.assertIsNone(self.note('one', platform='cli'))
        self.assertEqual(self.host.get_record('one'), self.auto)

    def test_completed_terminal_cwd_syncs_execution_record_and_survives_rebind(self):
        self.bind('route:one')
        self.seed('route:one', 'one')
        self.note('one')
        self.host.record('route:one', self.editor)
        self.post('one', result={'cwd': self.editor, 'exit_code': 1, 'error': None})
        self.assertEqual(self.host.get_record('one'), self.editor)
        self.seed('route:one')
        self.note('one')
        self.assertEqual(self.host.get_record('route:one'), self.editor)
        self.assertEqual(self.host.get_record('one'), self.editor)

    def test_exec_python_change_does_not_change_host_records(self):
        self.note('one', platform='cli')
        self.post('one', tool='execute_code', result={'cwd': self.editor})
        self.assertEqual(self.host.get_record('one'), self.auto)

    def test_terminal_transient_and_missing_results_do_not_adopt_cwd(self):
        self.bind('route:one')
        self.note('one')
        for args, result, status in (
            ({'workdir': self.editor}, {'cwd': self.editor}, 'ok'),
            ({'background': True}, {'cwd': self.editor}, 'ok'),
            ({}, {'cwd': self.editor, 'cwd_fallback': 'fallback'}, 'ok'),
            ({}, {'cwd': self.editor, 'session_id': 'background-task'}, 'ok'),
            ({}, {'cwd': self.editor, 'error': 'refused'}, 'error'),
            ({}, {'cwd': self.editor}, 'blocked'),
            ({}, {'cwd': self.manual}, 'ok'),
            ({'command': 'cd ignored'}, {'exit_code': 1}, 'ok'),
        ):
            with self.subTest(args=args, result=result, status=status):
                self.host.record('route:one', self.editor)
                self.post('one', args=args, result=result, status=status)
                self.assertEqual(self.host.get_record('one'), self.auto)

    def test_late_probe_cannot_resurrect_reset(self):
        entered, release = threading.Event(), threading.Event()
        expand = self.mod._expand

        def slow(raw):
            entered.set()
            self.assertTrue(release.wait(3))
            return expand(raw)

        with patch.object(self.mod, '_expand', slow):
            t = threading.Thread(target=lambda: self.note('one', platform='cli'))
            t.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(self.tool('one', action='reset', platform='cli')['ok'])
            finally:
                release.set()
                t.join(3)
        self.assertIsNone(self.host.get_record('one'))

    def test_workdir_move_during_write_keeps_explicit_ownership(self):
        live = {'session_key': 'one', 'explicit_cwd': False, 'cwd': self.launch}
        self.host.sessions['ui-id'] = live
        self.seed('one')
        first = True

        class RaceRecord(dict):
            def __setitem__(inner, k, v):
                nonlocal first
                super().__setitem__(k, v)
                if first:
                    first = False
                    live['explicit_cwd'] = True
                    live['cwd'] = self.editor

        new = RaceRecord(self.host.records)
        self.host.records = new
        setattr(sys.modules['tools.terminal_tool'], '_session_cwd', new)
        self.note('one', platform='desktop')
        self.assertEqual(self.host.get_record('one'), self.launch)
        self.assertEqual(self.host.resolve('one')['cwd'], self.launch)

    def test_failed_second_slot_rolls_back_first(self):
        self.bind('route:one')
        self.seed('route:one', 'one')
        launch = self.launch

        class RejectSecond(dict):
            def __setitem__(inner, k, v):
                if k == 'one' and v != launch:
                    raise OSError('simulated write failure')
                super().__setitem__(k, v)

        self.host.records = RejectSecond(self.host.records)
        setattr(sys.modules['tools.terminal_tool'], '_session_cwd', self.host.records)
        out = self.tool('one', path=self.manual)
        self.assertFalse(out['ok'], out)
        self.assertEqual(self.host.get_record('route:one'), self.launch)
        self.assertEqual(self.host.get_record('one'), self.launch)

    def test_compaction_keeps_state_with_same_chat(self):
        self.bind('route:one')
        self.note('one')
        self.assertTrue(self.tool('one', path=self.manual)['ok'])
        self.ctx.hooks['post_compaction'](old_session_id='one', session_id='two')
        self.note('two')
        self.assertEqual(self.host.get_record('route:one'), self.manual)
        self.assertEqual(self.host.get_record('two'), self.manual)

    def test_report_uses_terminal_record_and_explains_strict(self):
        self.bind('route:one')
        self.seed('route:one', 'one')
        self.note('one')
        out = self.tool('one')
        self.assertTrue(out['ok'], out)
        self.assertIn(repr(self.auto), out['detail'].splitlines()[0])
        setattr(sys.modules['tools.code_execution_tool'], '_get_execution_mode', lambda: 'strict')
        self.assertIn('strict', self.tool('one')['detail'])

    def test_desktop_same_id_rebuild_is_not_a_new_session(self):
        self.host.sessions['ui-id'] = {'session_key': 'one', 'explicit_cwd': False, 'cwd': self.launch}
        self.seed('one')
        self.ctx.hooks['on_session_reset'](session_id='one', platform='desktop')
        self.note('one', platform='desktop')
        self.assertEqual(self.host.get_record('one'), self.auto)
        self.assertTrue(self.tool('one', path=self.manual)['ok'])
        self.ctx.hooks['on_session_reset'](session_id='one', platform='desktop')
        self.seed('one')
        self.note('one', platform='desktop')
        self.assertEqual(self.host.get_record('one'), self.manual)

    def test_unified_gateway_frozen_policy_without_workspace_provenance_is_left_alone(self):
        from types import SimpleNamespace

        self.host.active_policy = SimpleNamespace(request_json='{"cwd_explicit": false}', cwd=self.editor)
        self.note('one', platform='desktop')
        self.assertIsNone(self.host.get_record('one'))
        self.assertFalse(self.tool('one', path=self.manual)['ok'])

    def test_early_tool_cleanup_does_not_cross_to_another_profile(self):
        self.host.scope.set({'TERMINAL_ENV': 'local'})
        self.host.profile = 'first'
        self.note('one', platform='cli')
        self.host.profile = 'other'
        self.ctx.hooks['on_session_finalize'](session_id='one', platform='cli')
        self.assertEqual(self.host.records['first:one'], self.auto)
        self.host.profile = 'first'
        self.ctx.hooks['on_session_delete'](session_id='one', platform='cli')
        self.assertIsNone(self.host.get_record('one'))

    def test_hosted_and_delegated_context_never_seed(self):
        self.host.hosted = True
        self.note('one', platform='cli')
        self.host.hosted = False
        self.host.child = True
        self.note('one', platform='cli')
        self.assertIsNone(self.host.get_record('one'))

    def test_existing_native_cwd_is_not_replaced_by_auto_default(self):
        self.host.record('one', self.editor)
        self.note('one', platform='cli')
        self.assertEqual(self.host.get_record('one'), self.editor)

    def test_missing_directory_remains_unmanaged(self):
        self.ctx.settings['default_dirs']['cli'] = self.auto + '-missing'
        self.note('one', platform='cli')
        self.assertIsNone(self.host.get_record('one'))
        self.assertFalse(self.tool('one', path=self.auto + '-missing')['ok'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
