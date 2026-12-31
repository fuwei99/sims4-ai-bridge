#!/usr/bin/env python3
"""Phase 3 tests: simple_yaml, yield lock (control.py), autopilot.py, roster/personas, agent_env.py.

Run:
    python tests/test_phase3.py -v
    python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'agents'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import agent_env  # noqa: E402
import autopilot  # noqa: E402
import control  # noqa: E402
import mock_server  # noqa: E402
import s4cli  # noqa: E402
import simple_yaml  # noqa: E402
import test_phase1 as p1  # noqa: E402

http = p1.http
EXTERNAL = os.path.join(ROOT, 'external')
ROSTER_PATH = os.path.join(EXTERNAL, 'roster.yaml')
ROUTINES_PATH = os.path.join(EXTERNAL, 'routines.yaml')


def capture(fn, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*args, **kwargs)
    return result, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------- simple_yaml
class TestSimpleYaml(unittest.TestCase):
    def test_nested_maps_lists_and_scalars(self):
        text = """
        # comment
        title: "hello # not a comment"
        flag: yes
        off_flag: false
        nothing: ~
        count: 12
        ratio: 0.5
        neg: -3
        list_inline: [a, "b, c", 3, true]
        map_inline: {x: 1, y: two}
        nested:
          deep:
            key: 'it''s fine'
        items:
          - plain
          - 42
          - name: first
            tags: [a, b]
            sub:
              k: v
          - name: second
            sub:
              k: w
            tail: end
        """
        data = simple_yaml.parse(text)
        self.assertEqual(data['title'], 'hello # not a comment')
        self.assertIs(data['flag'], True)
        self.assertIs(data['off_flag'], False)
        self.assertIsNone(data['nothing'])
        self.assertEqual(data['count'], 12)
        self.assertEqual(data['ratio'], 0.5)
        self.assertEqual(data['neg'], -3)
        self.assertEqual(data['list_inline'], ['a', 'b, c', 3, True])
        self.assertEqual(data['map_inline'], {'x': 1, 'y': 'two'})
        self.assertEqual(data['nested'], {'deep': {'key': "it's fine"}})
        self.assertEqual(data['items'][0], 'plain')
        self.assertEqual(data['items'][1], 42)
        self.assertEqual(data['items'][2], {'name': 'first', 'tags': ['a', 'b'], 'sub': {'k': 'v'}})
        self.assertEqual(data['items'][3], {'name': 'second', 'sub': {'k': 'w'}, 'tail': 'end'})

    def test_json_passthrough_and_empty(self):
        self.assertEqual(simple_yaml.parse('{"a": [1, 2]}'), {'a': [1, 2]})
        self.assertIsNone(simple_yaml.parse('# only a comment\n\n'))
        self.assertEqual(simple_yaml.parse('---\na: 1\n'), {'a': 1})

    def test_errors_carry_line_numbers(self):
        with self.assertRaises(simple_yaml.YamlError) as ctx:
            simple_yaml.parse('a: 1\n  b: 2\n')
        self.assertIn('line 2', str(ctx.exception))
        with self.assertRaises(simple_yaml.YamlError):
            simple_yaml.parse('a: "unterminated\n')
        with self.assertRaises(simple_yaml.YamlError):
            simple_yaml.parse('a: &anchor 1\n')
        with self.assertRaises(simple_yaml.YamlError):
            simple_yaml.parse('a: [1, 2\n')
        with self.assertRaises(simple_yaml.YamlError):
            simple_yaml.parse('just a bare line\n')

    def test_project_files_parse(self):
        roster = simple_yaml.load_file(ROSTER_PATH)
        self.assertGreaterEqual(len(roster['sims']), 3)
        self.assertEqual(roster['sims'][0]['sim_id'], '1001')
        self.assertEqual(roster['sims'][0]['operator'], 'agent-a')
        routines = simple_yaml.load_file(ROUTINES_PATH)
        self.assertIn('hunger', routines['thresholds'])
        self.assertEqual(routines['actions']['energy'], 'sleep')
        self.assertEqual(routines['schedule'][0]['action'], 'sleep')


# ---------------------------------------------------------------------- yield lock
class TestControlLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='s4-yield-')
        self.path = os.path.join(self.tmp, 'yield.json')
        self._saved = os.environ.get('S4BRIDGE_YIELD_FILE')
        os.environ['S4BRIDGE_YIELD_FILE'] = self.path

    def tearDown(self):
        if self._saved is None:
            os.environ.pop('S4BRIDGE_YIELD_FILE', None)
        else:
            os.environ['S4BRIDGE_YIELD_FILE'] = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mark_is_yielded_expire_and_clear(self):
        now = 1000.0
        self.assertFalse(control.is_yielded('1001', now=now)[0])
        entry = control.mark_agent_activity('1001', 30, reason='test', now=now)
        self.assertEqual(entry['until'], 1030.0)
        yielded, info = control.is_yielded('1001', now=now + 10)
        self.assertTrue(yielded)
        self.assertEqual(info['reason'], 'test')
        self.assertTrue(control.is_yielded('1001', now=1029.9)[0])
        self.assertFalse(control.is_yielded('1001', now=1030.1)[0])
        self.assertFalse(control.is_yielded('1002', now=now + 1)[0])

        # another key (name) is independent
        control.mark_agent_activity('林小满', 20, now=now)
        self.assertTrue(control.is_yielded('林小满', now=now + 5)[0])
        self.assertFalse(control.is_yielded('林小满', now=now + 25)[0])
        self.assertTrue(control.is_yielded('1001', now=now + 5)[0])

        # stored file is valid JSON and prunes expired entries on write
        # 1001 until 1030, 林小满 until 1020; at now+20 林小满 is pruned, 1001 stays
        control.mark_agent_activity('1003', 5, now=now + 20)
        with open(self.path, 'r', encoding='utf-8') as fh:
            stored = json.load(fh)
        self.assertIn('1001', stored['sims'])
        self.assertNotIn('林小满', stored['sims'])
        self.assertIn('1003', stored['sims'])
        control.mark_agent_activity('1004', 5, now=now + 100)
        with open(self.path, 'r', encoding='utf-8') as fh:
            stored = json.load(fh)
        self.assertNotIn('1001', stored['sims'])
        self.assertNotIn('1003', stored['sims'])  # until now+45, pruned at now+100
        self.assertEqual(set(stored['sims']), {'1004'})

        control.clear_yield('1004')
        self.assertFalse(control.is_yielded('1004', now=now + 100)[0])
        control.mark_agent_activity('1001', 50, now=now + 200)
        control.mark_agent_activity('1002', 50, now=now + 200)
        control.clear_yield()
        self.assertEqual(control._load(self.path)['sims'], {})

    def test_zero_seconds_and_default_from_env(self):
        self.assertIsNone(control.mark_agent_activity('1001', 0))
        self.assertFalse(os.path.exists(self.path))
        os.environ['S4BRIDGE_YIELD_SECONDS'] = '12'
        try:
            entry = control.mark_agent_activity('1001', now=500.0)
            self.assertEqual(entry['until'], 512.0)
        finally:
            os.environ.pop('S4BRIDGE_YIELD_SECONDS', None)

    def test_corrupt_file_is_treated_as_empty(self):
        with open(self.path, 'w', encoding='utf-8') as fh:
            fh.write('{not json')
        self.assertFalse(control.is_yielded('1001')[0])
        control.mark_agent_activity('1001', 10)
        self.assertTrue(control.is_yielded('1001')[0])


# ---------------------------------------------------------------------- autopilot
class AutopilotCase(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.tmp = tempfile.mkdtemp(prefix='s4-pilot-')
        self.log_dir = os.path.join(self.tmp, 'logs')
        self.yield_file = os.path.join(self.tmp, 'yield.json')
        self.clock = [1000000.0]
        self._saved_env = dict((k, os.environ.get(k)) for k in
                               ('S4BRIDGE_YIELD_FILE', 'S4BRIDGE_EVENT_WEBHOOK', 'S4BRIDGE_YIELD_SECONDS'))
        os.environ['S4BRIDGE_YIELD_FILE'] = self.yield_file
        os.environ.pop('S4BRIDGE_EVENT_WEBHOOK', None)

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def make_roster(self, sims, events=None, autopilot_cfg=None):
        roster = {
            'bridge': {'url': self.base, 'token': ''},
            'autopilot': dict({'poll_seconds': 1, 'log_dir': self.log_dir, 'events': events or {}},
                              **(autopilot_cfg or {})),
            'sims': [],
            'path': os.path.join(self.tmp, 'roster.yaml'),
        }
        for raw in sims:
            entry = {'autonomy': 'semi', 'operator': 'agent-x', 'persona': None,
                     'yield_seconds': 45, 'needs': {}, 'routines': 'routines.yaml', 'sim_id': '', 'name': ''}
            entry.update(raw)
            roster['sims'].append(entry)
        return roster

    def make_routines(self, **overrides):
        routines = {
            'thresholds': {'hunger': 35.0, 'bladder': 30.0, 'hygiene': 30.0, 'energy': 25.0,
                           'fun': 15.0, 'social': 15.0},
            'actions': {'hunger': 'eat', 'bladder': 'toilet', 'hygiene': 'shower',
                        'energy': 'sleep', 'fun': 'watch_tv', 'social': 'chat'},
            'cooldowns': {'default': 60.0, 'eat': 120.0, 'sleep': 300.0},
            'busy_keywords': {},
            'max_queue': 2,
            'schedule': [],
            'path': os.path.join(self.tmp, 'routines.yaml'),
        }
        routines.update(overrides)
        return routines

    def make_pilot(self, roster, routines=None, dry_run=False, events_enabled=True, webhook=None):
        client = s4cli.Client(self.base, timeout=3.0)
        return autopilot.Autopilot(roster, routines or self.make_routines(), client,
                                   yield_path=self.yield_file, now_fn=lambda: self.clock[0],
                                   dry_run=dry_run, log_dir=self.log_dir, webhook=webhook,
                                   events_enabled=events_enabled)

    def set_needs(self, sim_id, **needs):
        for key, value in needs.items():
            self.game.sims[sim_id]['needs'][key] = value

    def queue(self, sim_id):
        return [dict(i) for i in self.game.sims[sim_id]['interaction_queue']]

    def read_jsonl(self, name):
        path = os.path.join(self.log_dir, name)
        if not os.path.exists(path):
            return []
        with open(path, 'r', encoding='utf-8') as fh:
            return [json.loads(line) for line in fh if line.strip()]


class TestAutopilotActions(AutopilotCase):
    def test_full_autonomy_feeds_a_hungry_sim(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertTrue(summary['ready'])
        info = summary['sims']['1001']
        self.assertEqual(len(info['actions']), 1)
        record = info['actions'][0]
        self.assertTrue(record['ok'])
        self.assertEqual(record['action'], 'eat')
        self.assertEqual(record['need'], 'hunger')
        self.assertEqual(record['affordance'], 'eat')       # mock only knows the short name
        self.assertEqual(record['target_id'], '201')         # fridge from tuning_map
        self.assertEqual(record['via'], 'mock')
        queue = self.queue('1001')
        self.assertEqual([q['name'] for q in queue], ['eat'])
        self.assertTrue(queue[0]['user_directed'] is True)  # bridge marks API pushes as user directed
        actions_log = self.read_jsonl('autopilot_actions.jsonl')
        self.assertEqual(len(actions_log), 1)
        self.assertEqual(actions_log[0]['sim_id'], '1001')

    def test_semi_autonomy_only_acts_when_idle(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'semi'}])
        pilot = self.make_pilot(roster)
        # mock sim 1002 starts with a running (non user-directed) interaction; use 1001 with an injected queue item
        self.game.sims['1001']['interaction_queue'].append(
            {'id': 'ix-busy', 'name': 'use_computer', 'target': 'Computer', 'target_id': '205',
             'is_running': True, 'user_directed': False})
        summary = pilot.poll()
        self.assertEqual(summary['sims']['1001']['skipped'], 'busy')
        self.assertEqual(summary['actions'], [])

        # once the queue is empty the semi autopilot steps in
        self.game.sims['1001']['interaction_queue'] = []
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)
        self.assertTrue(summary['actions'][0]['ok'])
        self.assertEqual(self.queue('1001')[0]['name'], 'eat')

    def test_manual_autonomy_never_pushes_but_reports_events(self):
        self.set_needs('1003', hunger=5.0)
        roster = self.make_roster([{'sim_id': '1003', 'name': '王阿姨', 'autonomy': 'manual', 'operator': 'human'}])
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        info = summary['sims']['1003']
        self.assertEqual(info['skipped'], 'manual')
        self.assertEqual(self.queue('1003'), [])
        self.assertIn('critical_need', info['events'])
        events = self.read_jsonl('events.jsonl')
        self.assertEqual(events[0]['type'], 'critical_need')
        self.assertEqual(events[0]['operator'], 'human')
        self.assertEqual(events[0]['details']['need'], 'hunger')

    def test_yield_lock_pauses_and_expires(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        control.mark_agent_activity('1001', 30, reason='agent test', path=self.yield_file, now=self.clock[0])
        summary = pilot.poll()
        self.assertTrue(summary['sims']['1001']['yielded'])
        self.assertEqual(summary['sims']['1001']['yield_reason'], 'agent_lock')
        self.assertEqual(summary['actions'], [])
        self.assertEqual(self.queue('1001'), [])

        self.clock[0] += 31  # lock expired
        summary = pilot.poll()
        self.assertFalse(summary['sims']['1001']['yielded'])
        self.assertEqual(len(summary['actions']), 1)
        self.assertEqual(self.queue('1001')[0]['name'], 'eat')

    def test_user_directed_queue_makes_autopilot_back_off(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        # agent pushes something unrelated directly through the API (user_directed=True)
        http('POST', self.base + '/sim/1001/interact', {'affordance': 'chat', 'target_id': '1002'})
        summary = pilot.poll()
        self.assertTrue(summary['sims']['1001']['yielded'])
        self.assertEqual(summary['sims']['1001']['yield_reason'], 'user_directed_queue')
        self.assertEqual(summary['actions'], [])

        http('POST', self.base + '/sim/1001/cancel', {})
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)

    def test_busy_keywords_and_cooldowns(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        self.game.sims['1001']['interaction_queue'] = [
            {'id': 'ix-cook', 'name': 'fridge_CookAutonomously', 'target': 'Fridge', 'target_id': '201',
             'is_running': True, 'user_directed': False}]
        summary = pilot.poll()
        self.assertEqual(summary['actions'], [])
        self.assertEqual(summary['sims']['1001']['skipped'], 'no_need')

        # queue drained -> push, then cooldown blocks a second push even after clearing the queue
        self.game.sims['1001']['interaction_queue'] = []
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)
        self.game.sims['1001']['interaction_queue'] = []
        summary = pilot.poll()
        self.assertEqual(summary['actions'], [])
        self.clock[0] += 121  # eat cooldown is 120s
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)

    def test_max_queue_and_most_urgent_first(self):
        self.set_needs('1001', hunger=30.0, bladder=5.0, hygiene=20.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)
        self.assertEqual(summary['actions'][0]['action'], 'toilet')  # bladder 5% is the most urgent
        self.assertEqual(summary['actions'][0]['need'], 'bladder')

        # max_queue reached -> no more automatic pushes
        self.game.sims['1001']['interaction_queue'] = [
            {'id': 'a', 'name': 'eat', 'target': 'Fridge', 'target_id': '201', 'is_running': True, 'user_directed': False},
            {'id': 'b', 'name': 'nap', 'target': 'Bed', 'target_id': '204', 'is_running': False, 'user_directed': False},
        ]
        summary = pilot.poll()
        self.assertEqual(summary['actions'], [])
        self.assertEqual(summary['sims']['1001']['skipped'], 'no_need')

    def test_roster_needs_override_thresholds(self):
        self.set_needs('1001', hunger=38.0)  # above the default 35 threshold
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full',
                                    'needs': {'hunger': 40}}])
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)
        self.assertEqual(summary['actions'][0]['action'], 'eat')

    def test_schedule_window(self):
        self.set_needs('1001', hunger=80.0, energy=80.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        routines = self.make_routines(schedule=[{'after': '22:30', 'before': '06:30', 'action': 'sleep',
                                                  'only_if_below': 85}])
        pilot = self.make_pilot(roster, routines=routines)
        # 23:30 local time -> inside the window, energy 80 <= 85 -> sleep
        from datetime import datetime as _dt
        night = _dt(2026, 12, 30, 23, 30).timestamp()
        self.clock[0] = night
        summary = pilot.poll()
        self.assertEqual(len(summary['actions']), 1)
        self.assertEqual(summary['actions'][0]['action'], 'sleep')
        self.assertEqual(summary['actions'][0]['source'], 'schedule')

        # 12:00 -> outside the window, no need below threshold
        self.game.sims['1001']['interaction_queue'] = []
        noon = _dt(2026, 12, 30, 12, 0).timestamp()
        self.clock[0] = noon
        summary = pilot.poll()
        self.assertEqual(summary['actions'], [])
        self.assertTrue(autopilot._in_window(23 * 60, '22:30', '06:30'))
        self.assertTrue(autopilot._in_window(5 * 60, '22:30', '06:30'))
        self.assertFalse(autopilot._in_window(6 * 60 + 30, '22:30', '06:30'))
        self.assertTrue(autopilot._in_window(10 * 60, '09:00', '17:00'))
        self.assertFalse(autopilot._in_window(8 * 60, '09:00', '17:00'))

    def test_dry_run_changes_nothing(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster, dry_run=True)
        summary = pilot.poll()
        record = summary['actions'][0]
        self.assertTrue(record['dry_run'])
        self.assertEqual(record['affordance'], 'fridge_CookAutonomously')
        self.assertEqual(self.queue('1001'), [])
        self.assertFalse(os.path.exists(self.log_dir))

    def test_not_ready_and_connection_error(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        http('POST', self.base + '/mock/mode', {'ready': False})
        summary = pilot.poll()
        self.assertFalse(summary['ready'])
        self.assertEqual(summary['error'], 'game_not_ready')

        pilot.client = s4cli.Client('http://127.0.0.1:1', timeout=0.5)
        summary = pilot.poll()
        self.assertFalse(summary['ready'])
        self.assertIn('cannot reach the bridge', summary['error'])

    def test_missing_sim_is_reported_not_fatal(self):
        roster = self.make_roster([{'sim_id': '9999', 'name': '不存在', 'autonomy': 'full'},
                                   {'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        self.set_needs('1001', hunger=10.0)
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertFalse(summary['sims']['9999']['present'])
        self.assertEqual(len(summary['actions']), 1)
        self.assertEqual(summary['actions'][0]['sim_id'], '1001')

    def test_resolution_by_name_when_sim_id_changed(self):
        roster = self.make_roster([{'sim_id': '8888', 'name': '林小满', 'autonomy': 'full'}])
        self.set_needs('1001', hunger=10.0)
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertTrue(summary['sims']['8888']['present'])
        self.assertEqual(summary['actions'][0]['sim_id'], '1001')

    def test_failed_action_is_logged(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        routines = self.make_routines(actions={'hunger': 'never_heard_of_this'})
        pilot = self.make_pilot(roster, routines=routines)
        summary = pilot.poll()
        record = summary['actions'][0]
        self.assertFalse(record['ok'])
        self.assertIn('affordance_not_found', record['error'])
        log = self.read_jsonl('autopilot_actions.jsonl')
        self.assertEqual(log[0]['ok'], False)


class TestAutopilotEvents(AutopilotCase):
    def test_all_event_types_and_cooldown(self):
        self.set_needs('1001', hunger=5.0)
        self.game.sims['1001']['funds']['money'] = 100
        self.game.sims['1001']['buffs'] = [{'id': 'buff_on_fire', 'name': 'on_fire', 'time_left': 30.0, 'count': 1}]
        self.game.sims['1001']['mood'] = {'id': 'mood_enraged', 'name': 'enraged'}
        self.game.sims['1003']['position'] = [4.2, 6.0, 0.0]  # NPC 王阿姨 walks up (0.2m)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full',
                                    'operator': 'agent-a', 'persona': 'personas/lin_xiaoman.md'}],
                                  events={'cooldown_seconds': 120, 'npc_distance': 2.5,
                                          'low_funds_below': 500, 'critical_need_percent': 10})
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        types = [e['type'] for e in summary['events']]
        self.assertIn('fire', types)
        self.assertIn('emotional_breakdown', types)
        self.assertIn('npc_approached', types)
        self.assertIn('low_funds', types)
        self.assertIn('critical_need', types)
        fire = [e for e in summary['events'] if e['type'] == 'fire'][0]
        self.assertEqual(fire['severity'], 'critical')
        self.assertEqual(fire['operator'], 'agent-a')
        self.assertEqual(fire['persona'], 'personas/lin_xiaoman.md')
        npc = [e for e in summary['events'] if e['type'] == 'npc_approached'][0]
        self.assertEqual(npc['details']['npc_id'], '1003')

        # every event was written to logs/events.jsonl
        logged = self.read_jsonl('events.jsonl')
        self.assertEqual(set(e['type'] for e in logged), set(types))

        # same poll again inside the cooldown -> no duplicate events
        summary = pilot.poll()
        self.assertEqual(summary['events'], [])

        # household member nearby is NOT reported as an NPC
        self.clock[0] += 200
        self.game.sims['1001']['buffs'] = []
        self.game.sims['1001']['mood'] = {'id': 'mood_fine', 'name': 'fine'}
        self.game.sims['1001']['funds']['money'] = 9999
        self.set_needs('1001', hunger=80.0)
        self.game.sims['1003']['position'] = [7.0, 3.0, 0.0]
        self.game.sims['1002']['position'] = [4.1, 6.0, 0.0]  # 陈阿野 is household
        summary = pilot.poll()
        self.assertEqual(summary['events'], [])

    def test_webhook_receives_event_json(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(length).decode('utf-8')
                received.append(json.loads(body))
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                payload = b'{"ok": true}'
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        hook = HTTPServer(('127.0.0.1', 0), Handler)
        hook_thread = threading.Thread(target=hook.serve_forever, kwargs={'poll_interval': 0.05})
        hook_thread.daemon = True
        hook_thread.start()
        try:
            self.set_needs('1001', hunger=5.0)
            roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full',
                                        'operator': 'agent-a'}],
                                      events={'webhook': 'http://127.0.0.1:%d/hook' % hook.server_address[1]})
            pilot = self.make_pilot(roster)
            summary = pilot.poll()
            self.assertTrue(any(e['type'] == 'critical_need' for e in summary['events']))
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]['type'], 'critical_need')
            self.assertEqual(received[0]['operator'], 'agent-a')
            logged = self.read_jsonl('events.jsonl')
            self.assertTrue(any(e.get('type') == 'webhook_delivered' for e in logged))
        finally:
            hook.shutdown()
            hook.server_close()

    def test_broken_webhook_is_logged_not_fatal(self):
        self.set_needs('1001', hunger=5.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}],
                                  events={'webhook': 'http://127.0.0.1:1/nope', 'webhook_timeout': 0.5})
        pilot = self.make_pilot(roster)
        summary = pilot.poll()
        self.assertTrue(any(e['type'] == 'critical_need' for e in summary['events']))
        logged = self.read_jsonl('events.jsonl')
        self.assertTrue(any(e.get('type') == 'webhook_failed' for e in logged))

    def test_events_disabled(self):
        self.set_needs('1001', hunger=5.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster, events_enabled=False)
        summary = pilot.poll()
        self.assertEqual(summary['events'], [])


class TestAutopilotCli(AutopilotCase):
    def write_routines_file(self):
        path = os.path.join(self.tmp, 'routines.yaml')
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write("""
thresholds:
  hunger: 35
  bladder: 30
  hygiene: 30
  energy: 25
  fun: 15
  social: 15
actions:
  hunger: eat
  bladder: toilet
  hygiene: shower
  energy: sleep
  fun: watch_tv
  social: chat
cooldowns:
  default: 60
  eat: 120
max_queue: 2
""")
        return path

    def write_roster_file(self, sims):
        roster = self.make_roster(sims)
        routines_path = self.write_routines_file()
        lines = ['bridge:', '  url: %s' % self.base, '  token: ""', 'autopilot:',
                 '  poll_seconds: 1', '  log_dir: %s' % self.log_dir.replace('\\', '/'), 'defaults:',
                 '  autonomy: semi', '  routines: %s' % routines_path.replace('\\', '/'), 'sims:']
        for sim in sims:
            lines.append('  - sim_id: "%s"' % sim['sim_id'])
            lines.append('    name: %s' % sim['name'])
            lines.append('    operator: %s' % sim.get('operator', 'agent-x'))
            lines.append('    autonomy: %s' % sim.get('autonomy', 'semi'))
        path = os.path.join(self.tmp, 'roster.yaml')
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        return path, roster

    def test_main_once_json_and_dry_run(self):
        self.set_needs('1001', hunger=10.0)
        roster_path, _roster = self.write_roster_file([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        code, out, err = capture(autopilot.main, ['--roster', roster_path, '--once', '--json', '--dry-run'])
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(summary['ready'])
        self.assertEqual(summary['actions'][0]['action'], 'eat')
        self.assertTrue(summary['actions'][0]['dry_run'])
        self.assertEqual(self.queue('1001'), [])

    def test_main_human_output_and_sim_filter(self):
        self.set_needs('1001', hunger=10.0)
        self.set_needs('1002', hunger=10.0)
        roster_path, _roster = self.write_roster_file([
            {'sim_id': '1001', 'name': '林小满', 'autonomy': 'full', 'operator': 'agent-a'},
            {'sim_id': '1002', 'name': '陈阿野', 'autonomy': 'full', 'operator': 'agent-b'},
        ])
        code, out, err = capture(autopilot.main, ['--roster', roster_path, '--once', '--sim', '1002', '--dry-run'])
        self.assertEqual(code, 0, msg=err)
        self.assertIn('陈阿野(1002)', out)
        self.assertNotIn('林小满', out)
        self.assertIn('eat', out)

        code, out, err = capture(autopilot.main, ['--roster', roster_path, '--once', '--sim', 'nobody'])
        self.assertEqual(code, 2)
        self.assertIn('--sim', err)

    def test_real_project_roster_is_consistent(self):
        roster = autopilot.load_roster(ROSTER_PATH)
        routines = autopilot.load_routines(ROUTINES_PATH)
        tuning_map = s4cli.load_tuning_map()
        index = s4cli.build_alias_index(tuning_map)
        self.assertEqual([s['sim_id'] for s in roster['sims']][:3], ['1001', '1002', '1003'])
        self.assertIn('720875380115243027', [s['sim_id'] for s in roster['sims']])
        operators = [s['operator'] for s in roster['sims']]
        self.assertEqual(len(operators), len(set(operators)))
        for entry in roster['sims']:
            self.assertTrue(entry['operator'])
            self.assertTrue(entry['persona'])
            persona_path = os.path.join(EXTERNAL, entry['persona'])
            self.assertTrue(os.path.exists(persona_path), msg=persona_path)
            with open(persona_path, 'r', encoding='utf-8') as fh:
                text = fh.read()
            self.assertIn(entry['name'], text)
            self.assertIn(entry['sim_id'], text)
        for need, action in routines['actions'].items():
            self.assertIn(action.lower(), index, msg='%s -> %s missing from tuning_map' % (need, action))
        for rule in routines['schedule']:
            self.assertIn(rule['action'].lower(), index)

    def test_invalid_roster_rejected(self):
        path = os.path.join(self.tmp, 'bad.yaml')
        cases = [
            ('sims:\n  - sim_id: "1"\n    autonomy: godmode\n', 'autonomy'),
            ('sims:\n  - sim_id: "1"\n  - sim_id: "1"\n', 'duplicate'),
            ('sims:\n  - name: ""\n', 'sim_id'),
            ('- just\n- a list\n', 'mapping'),
        ]
        for text, needle in cases:
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(text)
            with self.assertRaises(ValueError) as ctx:
                autopilot.load_roster(path)
            self.assertIn(needle, str(ctx.exception).lower(), msg=text)


# ---------------------------------------------------------------------- CLI yield integration
class TestCliYieldIntegration(AutopilotCase):
    def run_cli(self, argv, env=None):
        saved = {}
        for key, value in (env or {}).items():
            saved[key] = os.environ.get(key)
            os.environ[key] = value
        os.environ['S4BRIDGE_NO_LOG'] = '1'
        try:
            return capture(s4cli.main, list(argv))
        finally:
            for key, old in saved.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

    def test_do_and_cancel_write_yield_lock(self):
        now = time.time()
        code, out, err = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'chat', '1002'])
        self.assertEqual(code, 0, msg=err)
        yielded, info = control.is_yielded('1001', path=self.yield_file)
        self.assertTrue(yielded)
        self.assertAlmostEqual(info['until'] - now, 45, delta=3)
        self.assertIn('s4cli do', info['reason'])

        # --yield overrides the duration; cancel refreshes the lock
        control.clear_yield(path=self.yield_file)
        self.run_cli(['--base-url', self.base, '--json', 'cancel', '1001', '--yield', '10'])
        yielded, info = control.is_yielded('1001', path=self.yield_file)
        self.assertTrue(yielded)
        self.assertAlmostEqual(info['until'] - now, 10, delta=3)
        self.assertIn('s4cli cancel', info['reason'])

        # --no-yield leaves the lock untouched
        control.clear_yield(path=self.yield_file)
        self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'chat', '1002', '--no-yield'])
        self.assertFalse(control.is_yielded('1001', path=self.yield_file)[0])

        # dry-run and read-only commands do not write a lock
        self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'eat', '--dry-run'])
        self.run_cli(['--base-url', self.base, '--json', 'state', '1001'])
        self.assertFalse(control.is_yielded('1001', path=self.yield_file)[0])

    def test_agent_command_pauses_autopilot(self):
        self.set_needs('1001', hunger=10.0)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster)
        self.clock[0] = time.time()
        self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'chat', '1002', '--yield', '30'])
        summary = pilot.poll()
        self.assertTrue(summary['sims']['1001']['yielded'])
        self.assertEqual(summary['actions'], [])


# ---------------------------------------------------------------------- agent_env
class TestAgentEnv(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.tmp = tempfile.mkdtemp(prefix='s4-agent-')
        self.roster_path = os.path.join(self.tmp, 'roster.yaml')
        personas = os.path.join(EXTERNAL, 'personas').replace('\\', '/')
        with open(self.roster_path, 'w', encoding='utf-8') as fh:
            fh.write("""
bridge:
  url: %s
  token: ""
autopilot:
  log_dir: %s/logs
defaults:
  autonomy: semi
  yield_seconds: 30
sims:
  - sim_id: "1001"
    name: 林小满
    operator: agent-a
    persona: %s/lin_xiaoman.md
    autonomy: full
  - sim_id: "1002"
    name: 陈阿野
    operator: agent-b
    persona: %s/chen_aye.md
  - sim_id: "9999"
    name: 查无此人
    operator: ghost
    autonomy: manual
""" % (self.base, self.tmp.replace('\\', '/'), personas, personas))

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_json_env(self):
        code, out, err = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'agent-a',
                                                  '--format', 'json'])
        self.assertEqual(code, 0, msg=err)
        env = json.loads(out)
        self.assertEqual(env['S4_ACTIVE_SIM'], '1001')
        self.assertEqual(env['S4_AGENT_NAME'], 'agent-a')
        self.assertEqual(env['S4BRIDGE_URL'], self.base)
        self.assertEqual(env['S4BRIDGE_YIELD_SECONDS'], '30')
        self.assertTrue(env['S4_AGENT_PERSONA'].endswith('lin_xiaoman.md'))

    def test_shell_and_cmd_formats(self):
        code, out, _ = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'agent-b',
                                                '--format', 'shell'])
        self.assertEqual(code, 0)
        self.assertIn('export S4_ACTIVE_SIM=1002', out)
        self.assertIn("export S4_AGENT_NAME=agent-b", out)
        code, out, _ = capture(agent_env.main, ['--roster', self.roster_path, '--sim', '1001', '--format', 'cmd'])
        self.assertEqual(code, 0)
        self.assertIn('set S4_ACTIVE_SIM=1001', out)

    def test_briefing_contains_persona_state_and_peers(self):
        out_path = os.path.join(self.tmp, 'brief.md')
        code, out, err = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'agent-a',
                                                  '--out', out_path])
        self.assertEqual(code, 0, msg=err)
        self.assertTrue(os.path.exists(out_path))
        with open(out_path, 'r', encoding='utf-8') as fh:
            text = fh.read()
        self.assertIn('# Agent 简报', text)
        self.assertIn('林小满', text)
        self.assertIn('创意', text)              # from personas/lin_xiaoman.md
        self.assertIn('S4_ACTIVE_SIM=1001', text)
        self.assertIn('hunger', text)            # live state snapshot from the mock
        self.assertIn('陈阿野', text)            # peers
        self.assertIn('agent-b', text)
        self.assertIn('s4cli.py do eat', text)

    def test_check_and_missing_operator(self):
        code, out, _ = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'agent-a', '--check'])
        self.assertEqual(code, 0)
        self.assertIn('ok:', out)
        code, out, err = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'ghost', '--check'])
        self.assertEqual(code, 1)
        self.assertIn('not ready', err)
        code, out, err = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'nobody',
                                                  '--format', 'json'])
        self.assertEqual(code, 2)
        self.assertIn('no roster entry', err)

    def test_exec_runs_command_with_env(self):
        script = os.path.join(self.tmp, 'echo_env.py')
        result_file = os.path.join(self.tmp, 'echo_env.txt')
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('import os, sys\n'
                     'with open(sys.argv[1], "w", encoding="utf-8") as out:\n'
                     '    out.write("%s %s" % (os.environ.get("S4_ACTIVE_SIM"), os.environ.get("S4_AGENT_NAME")))\n')
        code, out, err = capture(agent_env.main, ['--roster', self.roster_path, '--operator', 'agent-a',
                                                  '--format', 'json', '--exec', '--', sys.executable, script,
                                                  result_file])
        self.assertEqual(code, 0, msg=err)
        with open(result_file, 'r', encoding='utf-8') as fh:
            self.assertEqual(fh.read(), '1001 agent-a')


if __name__ == '__main__':
    unittest.main(verbosity=2)
