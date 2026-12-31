#!/usr/bin/env python3
"""Phase 4 tests: MCP stdio server (protocol, tools, file-editing safety, subprocess transport).

Run:
    python tests/test_phase4.py -v
    python -m unittest discover -s tests -v
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import control  # noqa: E402
import mcp_server as mcp  # noqa: E402
import mock_server  # noqa: E402
import test_phase1 as p1  # noqa: E402

http = p1.http
EXTERNAL = os.path.join(ROOT, 'external')


class McpCase(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.tmp = tempfile.mkdtemp(prefix='s4-mcp-')
        self.yield_file = os.path.join(self.tmp, 'yield.json')
        self.log_dir = os.path.join(self.tmp, 'logs')
        self._saved = dict((k, os.environ.get(k)) for k in ('S4BRIDGE_YIELD_FILE', 'S4BRIDGE_YIELD_SECONDS'))
        os.environ['S4BRIDGE_YIELD_FILE'] = self.yield_file
        os.environ.pop('S4BRIDGE_YIELD_SECONDS', None)

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def make_server(self, **kwargs):
        kwargs.setdefault('base_url', self.base)
        kwargs.setdefault('token', '')
        kwargs.setdefault('log_dir', self.log_dir)
        return mcp.McpServer(**kwargs)

    def call(self, server, name, arguments=None):
        result = server.call_tool(name, arguments or {})
        payload = json.loads(result['content'][0]['text'])
        return result, payload

    def rpc(self, server, method, params=None, msg_id=1):
        msg = {'jsonrpc': '2.0', 'method': method}
        if msg_id is not None:
            msg['id'] = msg_id
        if params is not None:
            msg['params'] = params
        return server.handle(msg)


class TestMcpProtocol(McpCase):
    def test_initialize_and_notifications(self):
        server = self.make_server()
        response = self.rpc(server, 'initialize', {'protocolVersion': '2025-03-26',
                                                   'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}})
        self.assertEqual(response['jsonrpc'], '2.0')
        self.assertEqual(response['id'], 1)
        result = response['result']
        self.assertEqual(result['protocolVersion'], '2025-03-26')
        self.assertIn('tools', result['capabilities'])
        self.assertEqual(result['serverInfo']['name'], 's4bridge-mcp')
        self.assertIn('instructions', result)
        # default protocol when the client sends none
        self.assertEqual(self.rpc(server, 'initialize', {})['result']['protocolVersion'], '2024-11-05')
        # notifications never get a response
        self.assertIsNone(self.rpc(server, 'notifications/initialized', msg_id=None))
        self.assertIsNone(self.rpc(server, 'notifications/cancelled', {'requestId': 1}, msg_id=None))
        self.assertEqual(self.rpc(server, 'ping')['result'], {})

    def test_tools_list_shape(self):
        server = self.make_server()
        tools = self.rpc(server, 'tools/list')['result']['tools']
        names = [t['name'] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        for required in ('get_health', 'list_sims', 'get_sim_state', 'list_objects', 'push_sim_action',
                         'cancel_sim_actions', 'run_cheat', 'say', 'list_actions', 'get_routine_script',
                         'update_routine_script', 'upsert_tuning_action', 'get_roster', 'get_recent_events'):
            self.assertIn(required, names)
        for tool in tools:
            self.assertTrue(tool['description'])
            schema = tool['inputSchema']
            self.assertEqual(schema['type'], 'object')
            self.assertIsInstance(schema['properties'], dict)
            for req in schema.get('required') or []:
                self.assertIn(req, schema['properties'], msg=tool['name'])

    def test_jsonrpc_errors_and_batches(self):
        server = self.make_server()
        self.assertEqual(self.rpc(server, 'no/such/method')['error']['code'], -32601)
        bad = server.handle('not a dict')
        self.assertEqual(bad['error']['code'], -32600)
        self.assertEqual(server.handle({'jsonrpc': '2.0', 'id': 1})['error']['code'], -32600)
        batch = server.handle([
            {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        ])
        self.assertEqual(len(batch), 2)
        self.assertEqual([r['id'] for r in batch], [1, 2])
        self.assertIsNone(server.handle([{'jsonrpc': '2.0', 'method': 'notifications/initialized'}]))

    def test_tools_call_argument_validation(self):
        server = self.make_server()
        result, payload = self.call(server, 'no_such_tool', {})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'unknown_tool')

        result, payload = self.call(server, 'get_sim_state', {})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'bad_request')
        self.assertIn('sim_id', payload['error']['message'])

        result, payload = self.call(server, 'get_sim_state', {'sim_id': '1001', 'bogus': 1})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'bad_request')
        self.assertIn('bogus', payload['error']['message'])

        result = server.call_tool('get_health', 'not-a-dict')
        self.assertTrue(result['isError'])

    def test_stdio_transport(self):
        server = self.make_server()
        lines = [
            '',
            'not json at all',
            json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}),
            json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                        'params': {'name': 'get_health', 'arguments': {}}}),
        ]
        out = io.StringIO()
        code = server.serve_stdio(stdin=io.StringIO('\n'.join(lines) + '\n'), stdout=out)
        self.assertEqual(code, 0)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0]['error']['code'], -32700)
        self.assertEqual([r['id'] for r in responses[1:]], [1, 2, 3])
        health = json.loads(responses[3]['result']['content'][0]['text'])
        self.assertTrue(health['ok'])
        self.assertTrue(health['data']['game']['ready'])


class TestMcpTools(McpCase):
    def test_read_tools(self):
        server = self.make_server()
        _r, health = self.call(server, 'get_health')
        self.assertTrue(health['ok'])
        self.assertTrue(health['data']['game']['ready'])

        _r, sims = self.call(server, 'list_sims')
        self.assertEqual(sims['data']['count'], 3)

        result, state = self.call(server, 'get_sim_state', {'sim_id': '1001'})
        self.assertFalse(result['isError'])
        self.assertEqual(state['data']['sim']['name'], '林小满')
        self.assertEqual(len(state['data']['needs']), 6)

        _r, objects = self.call(server, 'list_objects', {'query': 'fridge'})
        self.assertEqual([o['name'] for o in objects['data']['objects']], ['fridge'])
        _r, objects = self.call(server, 'list_objects', {'near_sim_id': '1001', 'radius': 2.5})
        self.assertEqual(len(objects['data']['objects']), 4)

        _r, actions = self.call(server, 'list_actions')
        self.assertIn('eat', actions['data']['actions'])
        self.assertEqual(actions['data']['actions']['eat']['affordance'], 'fridge_CookAutonomously')

        _r, roster = self.call(server, 'get_roster')
        self.assertEqual([s['sim_id'] for s in roster['data']['sims']][:3], ['1001', '1002', '1003'])
        self.assertNotIn('token', json.dumps(roster['data']))

        result, state = self.call(server, 'get_sim_state', {'sim_id': 'nobody'})
        self.assertTrue(result['isError'])
        self.assertEqual(state['error']['code'], 'sim_not_found')

    def test_push_action_resolves_tuning_map_and_sets_yield(self):
        server = self.make_server()
        result, payload = self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'eat'})
        self.assertFalse(result['isError'], msg=payload)
        data = payload['data']
        self.assertTrue(data['queued'])
        self.assertEqual(data['action'], 'eat')
        self.assertEqual(data['affordance'], 'eat')  # mock accepts the short fallback name
        self.assertEqual(data['target_id'], '201')
        self.assertEqual(len(data['tried']), 5)
        self.assertEqual([t['affordance'] for t in data['tried']][0], 'fridge_CookAutonomously')
        self.assertEqual([q['name'] for q in data['queue']], ['eat'])

        yielded, info = control.is_yielded('1001', path=self.yield_file)
        self.assertTrue(yielded)
        self.assertIn('mcp tool', info['reason'])

        result, payload = self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'chat', 'target_id': '1002',
                                                               'yield_seconds': 12})
        self.assertFalse(result['isError'], msg=payload)
        self.assertEqual(payload['data']['affordance'], 'chat')
        self.assertEqual(payload['data']['target_id'], '1002')
        self.assertEqual([q['name'] for q in payload['data']['queue']], ['eat', 'chat'])

    def test_push_action_dry_run_and_errors(self):
        server = self.make_server()
        result, payload = self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'sleep', 'dry_run': True})
        self.assertFalse(result['isError'])
        self.assertTrue(payload['data']['dry_run'])
        self.assertEqual(payload['data']['attempts'][0], 'bed_sleep')
        self.assertEqual(payload['data']['target_id'], 'bed')
        _s, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['interaction_queue'], [])
        self.assertFalse(control.is_yielded('1001', path=self.yield_file)[0])

        result, payload = self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'fly_to_moon'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'affordance_not_found')
        self.assertEqual(len(payload['error']['details']['tried']), 1)

        result, payload = self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'eat', 'priority': 'urgent'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'bad_request')

        result, payload = self.call(server, 'push_sim_action', {'sim_id': '9999', 'action': 'eat'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'sim_not_found')

    def test_cancel_actions(self):
        server = self.make_server()
        self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'eat'})
        self.call(server, 'push_sim_action', {'sim_id': '1001', 'action': 'chat', 'target_id': '1002'})
        result, payload = self.call(server, 'cancel_sim_actions', {'sim_id': '1001'})
        self.assertFalse(result['isError'])
        self.assertEqual(set(c['name'] for c in payload['data']['cancelled']), {'eat', 'chat'})
        self.assertEqual(payload['data']['queue'], [])

        result, payload = self.call(server, 'cancel_sim_actions', {'sim_id': '1001', 'interaction_id': 'nope'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'interaction_not_found')

    def test_run_cheat_requires_confirm_for_money(self):
        server = self.make_server()
        result, payload = self.call(server, 'run_cheat', {'command': 'motherlode'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'confirmation_required')
        _s, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['funds']['money'], 25000)

        result, payload = self.call(server, 'run_cheat', {'command': 'motherlode', 'confirm': True})
        self.assertFalse(result['isError'], msg=payload)
        self.assertTrue(payload['data']['accepted'])
        self.assertIn('Motherlode', payload['data']['output'])
        _s, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['funds']['money'], 75000)

        # non-money commands run without confirmation
        result, payload = self.call(server, 'run_cheat', {'command': 'help'})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['command'], 'help')

        result, payload = self.call(server, 'run_cheat', {'command': '   '})
        self.assertTrue(result['isError'])

    def test_say_and_recent_events(self):
        server = self.make_server()
        result, payload = self.call(server, 'say', {'sim_id': '1001', 'text': '今晚吃火锅'})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['title'], '林小满')
        _s, notes = http('GET', self.base + '/mock/notifications')
        self.assertEqual(notes['data']['notifications'][-1]['text'], '今晚吃火锅')

        result, payload = self.call(server, 'say', {'text': 'hello'})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['title'], 'S4 Bridge')

        os.makedirs(self.log_dir, exist_ok=True)
        with open(os.path.join(self.log_dir, 'events.jsonl'), 'w', encoding='utf-8') as fh:
            for i in range(5):
                fh.write(json.dumps({'type': 'critical_need', 'sim_id': '1001', 'seq': i}) + '\n')
            fh.write('garbage line\n')
        _r, events = self.call(server, 'get_recent_events', {'limit': 3})
        self.assertEqual([e['seq'] for e in events['data']['events']], [2, 3, 4])

    def test_bridge_unreachable_becomes_tool_error(self):
        server = self.make_server(base_url='http://127.0.0.1:1')
        result, payload = self.call(server, 'get_health')
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'bridge_unreachable')


class TestMcpFileTools(McpCase):
    def setUp(self):
        McpCase.setUp(self)
        self.allow = os.path.join(self.tmp, 'external')
        os.makedirs(os.path.join(self.allow, 'logs'), exist_ok=True)
        shutil.copy(os.path.join(EXTERNAL, 'routines.yaml'), os.path.join(self.allow, 'routines.yaml'))
        shutil.copy(os.path.join(EXTERNAL, 'tuning_map.json'), os.path.join(self.allow, 'tuning_map.json'))
        self.routines_path = os.path.join(self.allow, 'routines.yaml')
        self.tuning_path = os.path.join(self.allow, 'tuning_map.json')

    def test_get_and_update_routine_script(self):
        server = self.make_server(allow_dir=self.allow, tuning_map_path=self.tuning_path)
        result, payload = self.call(server, 'get_routine_script')
        self.assertFalse(result['isError'])
        self.assertIn('thresholds:', payload['data']['content'])

        new_content = 'thresholds:\n  hunger: 50\n  energy: 20\nactions:\n  hunger: eat\n  energy: sleep\nmax_queue: 1\n'
        result, payload = self.call(server, 'update_routine_script', {'content': new_content})
        self.assertFalse(result['isError'], msg=payload)
        data = payload['data']
        self.assertEqual(data['thresholds'], {'hunger': 50.0, 'energy': 20.0})
        self.assertEqual(data['actions'], {'hunger': 'eat', 'energy': 'sleep'})
        self.assertTrue(data['backup'] and os.path.exists(data['backup']))
        self.assertTrue(os.path.dirname(data['backup']).startswith(self.log_dir))
        with open(self.routines_path, 'r', encoding='utf-8') as fh:
            self.assertEqual(fh.read(), new_content)
        with open(data['backup'], 'r', encoding='utf-8') as fh:
            self.assertIn('thresholds:', fh.read())

        # invalid content is rejected and leaves the file untouched
        bad_cases = [('thresholds: [unterminated\n', 'invalid_routine_script'),
                     ('thresholds:\n  hunger: not-a-number\n', 'invalid_routine_script'),
                     ('   \n', 'bad_request')]
        for bad, code in bad_cases:
            result, payload = self.call(server, 'update_routine_script', {'content': bad})
            self.assertTrue(result['isError'], msg=bad)
            self.assertEqual(payload['error']['code'], code, msg=bad)
        with open(self.routines_path, 'r', encoding='utf-8') as fh:
            self.assertEqual(fh.read(), new_content)

    def test_path_escape_is_refused(self):
        server = self.make_server(allow_dir=self.allow, tuning_map_path=self.tuning_path)
        outside = os.path.join(self.tmp, 'outside.yaml')
        for path in ('../outside.yaml', outside, os.path.join(self.allow, '..', 'outside.yaml')):
            result, payload = self.call(server, 'update_routine_script', {'content': 'thresholds: {}\n', 'path': path})
            self.assertTrue(result['isError'], msg=path)
            self.assertEqual(payload['error']['code'], 'path_not_allowed', msg=path)
            result, payload = self.call(server, 'get_routine_script', {'path': path})
            self.assertTrue(result['isError'], msg=path)
            self.assertEqual(payload['error']['code'], 'path_not_allowed', msg=path)
        self.assertFalse(os.path.exists(outside))

    def test_upsert_tuning_action(self):
        server = self.make_server(allow_dir=self.allow, tuning_map_path=self.tuning_path)
        result, payload = self.call(server, 'upsert_tuning_action', {
            'name': 'Dance', 'affordance': 'dance_party', 'target': 'stereo',
            'aliases': ['boogie', '跳舞'], 'fallbacks': ['dance'], 'note': 'added by test'})
        self.assertFalse(result['isError'], msg=payload)
        self.assertEqual(payload['data']['name'], 'dance')
        self.assertEqual(payload['data']['entry']['affordance'], 'dance_party')
        self.assertEqual(payload['data']['entry']['aliases'], ['boogie', '跳舞'])
        with open(self.tuning_path, 'r', encoding='utf-8') as fh:
            stored = json.load(fh)
        self.assertIn('dance', stored['actions'])
        self.assertEqual(stored['actions']['dance']['target'], 'stereo')
        self.assertIn('eat', stored['actions'])  # existing entries untouched

        # updating keeps unspecified fields
        result, payload = self.call(server, 'upsert_tuning_action', {'name': 'dance', 'affordance': 'dance_new'})
        self.assertFalse(result['isError'])
        self.assertEqual(payload['data']['entry']['affordance'], 'dance_new')
        self.assertEqual(payload['data']['entry']['aliases'], ['boogie', '跳舞'])
        self.assertEqual(payload['data']['entry']['target'], 'stereo')

        # the MCP server can immediately use the new action for resolution
        _r, actions = self.call(server, 'list_actions')
        self.assertEqual(actions['data']['actions']['dance']['affordance'], 'dance_new')

        for bad_args in ({'name': 'has space', 'affordance': 'x'}, {'name': 'ok', 'affordance': '  '},
                         {'name': 'ok', 'affordance': 'x', 'aliases': 'not-a-list'}):
            result, payload = self.call(server, 'upsert_tuning_action', bad_args)
            self.assertTrue(result['isError'], msg=bad_args)
            self.assertEqual(payload['error']['code'], 'bad_request')

    def test_tuning_map_outside_allow_dir_is_refused(self):
        other = os.path.join(self.tmp, 'elsewhere')
        os.makedirs(other, exist_ok=True)
        server = self.make_server(allow_dir=other, tuning_map_path=self.tuning_path)
        result, payload = self.call(server, 'upsert_tuning_action', {'name': 'x', 'affordance': 'y'})
        self.assertTrue(result['isError'])
        self.assertEqual(payload['error']['code'], 'path_not_allowed')
        with open(self.tuning_path, 'r', encoding='utf-8') as fh:
            self.assertNotIn('"x"', fh.read())


class TestMcpSubprocess(McpCase):
    def test_selftest_cli(self):
        script = os.path.join(ROOT, 'mcp_server', 'mcp_server.py')
        proc = subprocess.run([sys.executable, script, '--selftest', '--base-url', self.base],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        tools = json.loads(lines[0])['tools']
        self.assertIn('push_sim_action', tools)
        health = json.loads(lines[1])
        self.assertTrue(health['ok'])
        self.assertTrue(health['data']['game']['ready'])

    def test_stdio_subprocess_roundtrip(self):
        script = os.path.join(ROOT, 'mcp_server', 'mcp_server.py')
        messages = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2024-11-05', 'capabilities': {},
                        'clientInfo': {'name': 'phase4-test', 'version': '1'}}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
             'params': {'name': 'push_sim_action', 'arguments': {'sim_id': '1001', 'action': 'eat'}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'get_sim_state', 'arguments': {'sim_id': '1001'}}},
        ]
        stdin_text = '\n'.join(json.dumps(m) for m in messages) + '\n'
        env = dict(os.environ)
        env['S4BRIDGE_YIELD_FILE'] = self.yield_file
        proc = subprocess.run([sys.executable, script, '--base-url', self.base, '--log-dir', self.log_dir],
                              input=stdin_text, capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual([r['id'] for r in responses], [1, 2, 3, 4])
        self.assertEqual(responses[0]['result']['serverInfo']['name'], 's4bridge-mcp')
        names = [t['name'] for t in responses[1]['result']['tools']]
        self.assertIn('get_sim_state', names)
        pushed = json.loads(responses[2]['result']['content'][0]['text'])
        self.assertFalse(responses[2]['result']['isError'], msg=pushed)
        self.assertTrue(pushed['data']['queued'])
        state = json.loads(responses[3]['result']['content'][0]['text'])
        self.assertEqual(state['data']['interaction_queue'][0]['name'], 'eat')
        self.assertTrue(control.is_yielded('1001', path=self.yield_file)[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
