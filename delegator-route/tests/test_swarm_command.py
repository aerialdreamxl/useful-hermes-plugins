"""Swarm-mode unit tests for delegator-route (stdlib unittest, no network/API).

Run from the plugin directory with the Hermes source on PYTHONPATH:

    PYTHONPATH=D:/01-AI/Hermes-Agent/Data/hermes-agent \\
        <venv>/Scripts/python.exe -B -m unittest tests.test_swarm_command -v

Host contracts exercised here (source-verified against v0.23.5):
* command handlers are fed declared context keywords by signature
  (hermes_cli/plugin_command_dispatch.py);
* llm_request middleware returns {'request': ...} or None
  (hermes_cli/middleware.py::_apply_request_chain);
* tool_execution middleware may short-circuit by returning without calling
  next_call (hermes_cli/middleware.py::_run_execution_chain);
* child exemption uses agent.delegation_context.delegated_child_context().
"""

from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location('delegator_route_swarm_test', PLUGIN_DIR / 'swarm.py')
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


EXPECTED_WHITELIST = {
    'delegate_task', 'list_delegation_routes', 'read_file', 'search_files',
    'skill_view', 'skills_list', 'web_search', 'web_extract',
    'lcm_grep', 'lcm_recall', 'lcm_expand', 'lcm_recent', 'lcm_describe', 'lcm_expand_query',
    'clarify', 'tool_search', 'tool_describe', 'tool_call',
    'todo_list', 'session_search', 'minimem_recall', 'minimem_stats',
}


class FakeCtx:
    """Records register_command / register_middleware calls, like the fakes in
    test_delegator_route.py; optionally raises to exercise guarded registration."""

    def __init__(self, fail_command=False, fail_middleware=False):
        self.commands = []
        self.middleware = []
        self.fail_command = fail_command
        self.fail_middleware = fail_middleware

    def register_command(self, name, handler, description='', args_hint='', argument_mode=None):
        if self.fail_command:
            raise RuntimeError('command registration refused')
        self.commands.append({'name': name, 'handler': handler, 'description': description,
                              'args_hint': args_hint, 'argument_mode': argument_mode})

    def register_middleware(self, kind, callback):
        if self.fail_middleware:
            raise RuntimeError('middleware registration refused')
        self.middleware.append((kind, callback))


def chat_tool(name):
    return {'type': 'function', 'function': {'name': name, 'description': 'd', 'parameters': {}}}


def make_request(names):
    return {'model': 'm', 'messages': [], 'tools': [chat_tool(n) for n in names]}


class RecordingNextCall:
    """Single-use next_call stand-in mirroring _run_execution_chain semantics."""

    def __init__(self, result='tool-result'):
        self.calls = []
        self.result = result

    def __call__(self, args=None):
        if self.calls:
            raise RuntimeError('next_call is single-use')
        self.calls.append(args)
        return self.result


class SwarmTestBase(unittest.TestCase):
    SID = 'parent-session-1'

    def setUp(self):
        saved = dict(mod._swarm_sessions)
        mod._swarm_sessions.clear()
        self.addCleanup(lambda: (mod._swarm_sessions.clear(), mod._swarm_sessions.update(saved)))
        self.ctx = FakeCtx()
        mod.register_swarm(self.ctx)
        self.handler = self.ctx.commands[0]['handler']
        self.llm_cb = dict(self.ctx.middleware)['llm_request']
        self.exec_cb = dict(self.ctx.middleware)['tool_execution']

    def arm(self, sid=None):
        return self.handler('', session_id=sid or self.SID)


class RegistrationTests(SwarmTestBase):
    def test_register_registers_command_and_both_middleware(self):
        self.assertEqual([c['name'] for c in self.ctx.commands], ['swarm'])
        self.assertEqual(self.ctx.commands[0]['args_hint'], '[task | off]')
        self.assertTrue(self.ctx.commands[0]['description'])
        self.assertEqual(sorted(k for k, _ in self.ctx.middleware),
                         ['llm_request', 'tool_execution'])

    def test_registration_failures_are_guarded(self):
        for kwargs in ({'fail_command': True}, {'fail_middleware': True},
                       {'fail_command': True, 'fail_middleware': True}):
            with self.subTest(**kwargs):
                ctx = FakeCtx(**kwargs)
                with self.assertLogs(mod.logger, level='WARNING'):
                    mod.register_swarm(ctx)  # must not raise
                if not kwargs.get('fail_command'):
                    self.assertEqual(len(ctx.commands), 1)
                if not kwargs.get('fail_middleware'):
                    self.assertEqual(len(ctx.middleware), 2)

    def test_arm_refused_when_middleware_registration_failed(self):
        """Enforcement not fully registered -> the command must NOT claim armed."""
        ctx = FakeCtx(fail_middleware=True)
        with self.assertLogs(mod.logger, level='WARNING'):
            mod.register_swarm(ctx)
        handler = ctx.commands[0]['handler']
        reply = handler('do work', session_id='sid-broken')
        self.assertIn('NOT armed', reply)
        self.assertNotIn('sid-broken', mod._swarm_sessions)
        # /swarm off stays graceful while enforcement is broken.
        self.assertIn('not armed', handler('off', session_id='sid-broken').lower())
        # A later healthy registration re-enables arming.
        good = FakeCtx()
        mod.register_swarm(good)
        reply = good.commands[0]['handler']('', session_id='sid-broken')
        self.assertIn('armed', reply.lower())
        self.assertIn('sid-broken', mod._swarm_sessions)

    def test_whitelist_constant_matches_plan(self):
        self.assertIsInstance(mod.SWARM_PARENT_ALLOWED_TOOLS, frozenset)
        self.assertEqual(set(mod.SWARM_PARENT_ALLOWED_TOOLS), EXPECTED_WHITELIST)
        self.assertTrue(mod.SWARM_RULES_TEXT)


class CommandTests(SwarmTestBase):
    def test_arm_registers_session_and_returns_rules(self):
        reply = self.handler('', session_id=self.SID)
        self.assertIn(self.SID, mod._swarm_sessions)
        entry = mod._swarm_sessions[self.SID]
        self.assertEqual(entry['parent_session_id'], self.SID)
        self.assertIsInstance(entry['armed_at'], float)
        self.assertIn(mod.SWARM_RULES_TEXT, reply)
        self.assertIn('delegate_task', reply)

    def test_arm_with_task_quotes_task_and_prompts_user_to_send(self):
        reply = self.handler('  refactor the parser  ', session_id=self.SID)
        self.assertIn('refactor the parser', reply)
        self.assertIn('send', reply.lower())
        self.assertIn(self.SID, mod._swarm_sessions)

    def test_off_disarms_and_confirms(self):
        self.arm()
        reply = self.handler(' OFF ', session_id=self.SID)
        self.assertNotIn(self.SID, mod._swarm_sessions)
        self.assertIn('disarmed', reply.lower())

    def test_off_when_not_armed_is_graceful(self):
        reply = self.handler('off', session_id=self.SID)
        self.assertNotIn(self.SID, mod._swarm_sessions)
        self.assertIn('not armed', reply.lower())

    def test_missing_session_id_refuses_and_does_not_arm(self):
        for sid in (None, '', '   '):
            with self.subTest(sid=sid):
                reply = self.handler('do work', session_id=sid)
                self.assertIn('session_id', reply)
                self.assertEqual(mod._swarm_sessions, {})

    def test_host_command_dispatch_feeds_session_id(self):
        from hermes_cli.plugin_command_dispatch import invoke_plugin_command
        reply = invoke_plugin_command(self.handler, '', session_id=self.SID,
                                      source='cli', session_key='k', platform='cli')
        self.assertIn(self.SID, mod._swarm_sessions)
        self.assertIn(mod.SWARM_RULES_TEXT, reply)
        invoke_plugin_command(self.handler, 'off', session_id=self.SID)
        self.assertNotIn(self.SID, mod._swarm_sessions)


class LlmRequestTests(SwarmTestBase):
    def test_trims_tools_for_armed_parent(self):
        self.arm()
        request = make_request(['read_file', 'terminal', 'delegate_task', 'write_file'])
        original = json.loads(json.dumps(request))
        result = self.llm_cb(request, session_id=self.SID)
        self.assertIsInstance(result, dict)
        kept = [t['function']['name'] for t in result['request']['tools']]
        self.assertEqual(kept, ['read_file', 'delegate_task'])
        self.assertEqual(request, original)  # input payload never mutated
        self.assertEqual(result['request']['model'], 'm')

    def test_passthrough_when_session_not_armed(self):
        request = make_request(['terminal', 'read_file'])
        self.assertIsNone(self.llm_cb(request, session_id=self.SID))

    def test_passthrough_for_other_session(self):
        self.arm()
        request = make_request(['terminal'])
        self.assertIsNone(self.llm_cb(request, session_id='some-other-session'))

    def test_child_context_exempt_even_with_armed_parent_sid(self):
        from agent.delegation_context import delegated_child_context, is_delegated_child_context
        self.arm()
        request = make_request(['terminal', 'read_file'])
        with delegated_child_context('child-session'):
            self.assertTrue(is_delegated_child_context())
            self.assertIsNone(self.llm_cb(request, session_id=self.SID))
        # ContextVar restored: the same call is trimmed again outside the child scope.
        self.assertIsNotNone(self.llm_cb(request, session_id=self.SID))

    def test_no_trim_needed_returns_none(self):
        self.arm()
        request = make_request(['read_file', 'delegate_task'])
        self.assertIsNone(self.llm_cb(request, session_id=self.SID))

    def test_responses_and_bedrock_shapes(self):
        self.arm()
        responses = {'tools': [{'type': 'function', 'name': 'terminal'},
                               {'type': 'function', 'name': 'read_file'}]}
        result = self.llm_cb(responses, session_id=self.SID)
        self.assertEqual([t['name'] for t in result['request']['tools']], ['read_file'])
        bedrock = {'toolConfig': {'tools': [{'toolSpec': {'name': 'terminal'}},
                                            {'toolSpec': {'name': 'delegate_task'}}]}}
        result = self.llm_cb(bedrock, session_id=self.SID)
        self.assertEqual([t['toolSpec']['name'] for t in result['request']['toolConfig']['tools']],
                         ['delegate_task'])

    def test_decision_error_fails_closed_for_armed_session(self):
        self.arm()
        request = make_request(['terminal', 'read_file'])
        with patch.object(mod, '_session_is_armed_parent', side_effect=RuntimeError('boom')):
            result = self.llm_cb(request, session_id=self.SID)
        self.assertEqual([t['function']['name'] for t in result['request']['tools']], ['read_file'])

    def test_decision_error_passes_through_when_not_armed(self):
        request = make_request(['terminal'])
        with patch.object(mod, '_session_is_armed_parent', side_effect=RuntimeError('boom')):
            self.assertIsNone(self.llm_cb(request, session_id=self.SID))

    def test_non_dict_request_passthrough(self):
        self.arm()
        self.assertIsNone(self.llm_cb(None, session_id=self.SID))
        self.assertIsNone(self.llm_cb('not-a-dict', session_id=self.SID))


class ToolExecutionTests(SwarmTestBase):
    def test_blocks_non_whitelist_without_calling_next(self):
        self.arm()
        nxt = RecordingNextCall()
        result = self.exec_cb('terminal', {'command': 'rm -rf /'}, nxt, session_id=self.SID)
        self.assertEqual(nxt.calls, [])  # short-circuit: never executed
        payload = json.loads(result)
        self.assertEqual(payload['error'],
                         'swarm mode: parent session is read-only; dispatch this work via delegate_task')
        self.assertEqual(payload['tool'], 'terminal')

    def test_whitelist_tool_passes_through(self):
        self.arm()
        nxt = RecordingNextCall('delegated!')
        args = {'tasks': [{'goal': 'g'}]}
        result = self.exec_cb('delegate_task', args, nxt, session_id=self.SID)
        self.assertEqual(result, 'delegated!')
        self.assertEqual(nxt.calls, [args])

    def test_child_context_passes_through(self):
        from agent.delegation_context import delegated_child_context
        self.arm()
        nxt = RecordingNextCall('child-write-ok')
        with delegated_child_context('child-session'):
            result = self.exec_cb('terminal', {'command': 'echo hi'}, nxt, session_id=self.SID)
        self.assertEqual(result, 'child-write-ok')
        self.assertEqual(len(nxt.calls), 1)

    def test_child_session_id_not_in_table_passes_through(self):
        self.arm()
        nxt = RecordingNextCall()
        result = self.exec_cb('terminal', {}, nxt, session_id='child-session-9')
        self.assertEqual(result, nxt.result)
        self.assertEqual(len(nxt.calls), 1)

    def test_after_off_passes_through(self):
        self.arm()
        self.handler('off', session_id=self.SID)
        nxt = RecordingNextCall()
        result = self.exec_cb('write_file', {'path': 'x'}, nxt, session_id=self.SID)
        self.assertEqual(result, nxt.result)
        self.assertEqual(len(nxt.calls), 1)

    def test_decision_error_blocks_armed_session_without_next(self):
        self.arm()
        nxt = RecordingNextCall()
        with patch.object(mod, '_session_is_armed_parent', side_effect=RuntimeError('boom')):
            result = self.exec_cb('terminal', {}, nxt, session_id=self.SID)
        self.assertEqual(nxt.calls, [])  # fail-closed: never executed
        self.assertEqual(json.loads(result)['tool'], 'terminal')

    def test_decision_error_allows_whitelist_tool_when_armed(self):
        self.arm()
        nxt = RecordingNextCall('read-ok')
        with patch.object(mod, '_session_is_armed_parent', side_effect=RuntimeError('boom')):
            result = self.exec_cb('read_file', {}, nxt, session_id=self.SID)
        self.assertEqual(result, 'read-ok')
        self.assertEqual(len(nxt.calls), 1)

    def test_decision_error_passes_through_when_not_armed(self):
        nxt = RecordingNextCall()
        with patch.object(mod, '_session_is_armed_parent', side_effect=RuntimeError('boom')):
            result = self.exec_cb('terminal', {}, nxt, session_id='not-armed-session')
        self.assertEqual(result, nxt.result)
        self.assertEqual(len(nxt.calls), 1)

    def test_downstream_exception_propagates_without_retry(self):
        self.arm()

        def exploding_next(args=None):
            raise ValueError('tool blew up')

        with self.assertRaises(ValueError):
            self.exec_cb('read_file', {}, exploding_next, session_id=self.SID)

    def test_missing_session_id_passes_through(self):
        self.arm()
        nxt = RecordingNextCall()
        result = self.exec_cb('terminal', {}, nxt, session_id='')
        self.assertEqual(result, nxt.result)
        self.assertEqual(len(nxt.calls), 1)


class HostSignatureTests(SwarmTestBase):
    def test_host_kwargs_slicing_feeds_declared_names(self):
        from hermes_cli.plugins_dispatch import PluginDispatchMixin
        payload = {'request': make_request(['terminal']), 'original_request': {},
                   'session_id': self.SID, 'platform': 'cli', 'model': 'm',
                   'telemetry_schema_version': 'x'}
        sliced = PluginDispatchMixin._hook_callback_kwargs(self.llm_cb, payload)
        self.assertIn('request', sliced)
        self.assertIn('session_id', sliced)
        exec_payload = {'tool_name': 'terminal', 'args': {}, 'next_call': RecordingNextCall(),
                        'session_id': self.SID, 'task_id': 't', 'turn_id': 'u'}
        sliced = PluginDispatchMixin._hook_callback_kwargs(self.exec_cb, exec_payload)
        self.assertEqual(set(sliced) & {'tool_name', 'args', 'next_call', 'session_id'},
                         {'tool_name', 'args', 'next_call', 'session_id'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
