#!/usr/bin/env python3
"""Snapshot tests: YAML emitter + state collection (external/snapshot.py).

Run:
    python tests/test_snapshot.py -v
    python -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import simple_yaml  # noqa: E402
import snapshot  # noqa: E402

HH = '299439735963665'
OTHER_HH = '999'


def make_state(sid, name, needs=None, career=None, relationships=None):
    return {
        'sim': {'sim_id': sid, 'name': name, 'gender': 'MALE', 'age': 'YOUNGADULT',
                'species': 'HUMAN', 'occult': None, 'household_id': HH,
                'household_name': '吃藕男孩', 'is_household': True, 'is_selectable': True,
                'current_interaction': 'sim-stand'},
        'needs': needs if needs is not None else [
            {'name': 'Hunger', 'value': 80}, {'name': 'Bladder', 'value': 55},
            {'name': 'Energy', 'value': 12}, {'name': 'Hygiene', 'value': -100},
            {'name': 'WitchOccult_Charge', 'value': 0},
        ],
        'mood': {'id': 'Mood_Happy', 'name': 'Happy', 'intensity': 0},
        'funds': {'household_id': HH, 'money': 9999999},
        'interaction_queue': [{'name': 'sim-stand', 'target': None, 'is_running': True}],
        'career': career if career is not None else [{'name': 'career_Adult_TechGuru', 'level': 3}],
        'traits': ['Cheerful', 'Lazy'],
        'relationships': relationships if relationships is not None else [],
        'aspiration': {'primary': 'Track_Food_B', 'satisfaction_points': 490},
        'skills': [{'name': 'HomestyleCooking', 'level': 4}, {'name': 'Dancing', 'level': 2}],
        'preferences': {'orientation': 'BISEXUAL',
                        'attracted_to': {'male': True, 'female': True},
                        'woohoo_interests': {'male': True, 'female': False},
                        'exploring_sexuality': True,
                        'wickedwhims_traits': ['TURBODRIVER:WickedWhims_Trait_Nudity_Core_HasPenis']},
    }


class StubClient(object):
    """Just enough of s4cli.Client for snapshot.collect()."""

    def __init__(self, sims, states, exec_payload=None, fail_exec=False):
        self.base_url = 'http://stub'
        self.sims = sims
        self.states = states
        self.exec_payload = exec_payload or {}
        self.fail_exec = fail_exec
        self.calls = []

    def request(self, method, path, body=None, params=None):
        self.calls.append((method, path))
        if path == '/health':
            return 200, {'ok': True, 'data': {'version': '0.1.0', 'game': {'ready': True}}}
        if path == '/sims':
            return 200, {'ok': True, 'data': {'zone_id': 'z1', 'count': len(self.sims), 'sims': self.sims}}
        if path == '/dialogs':
            return 200, {'ok': True, 'data': {'count': 0, 'dialogs': [],
                                              'status': {'settings': {'auto': 'all'}}}}
        if path.startswith('/sim/') and path.endswith('/state'):
            sid = path.split('/')[2]
            return 200, {'ok': True, 'data': self.states[sid]}
        if path == '/exec':
            if self.fail_exec:
                raise RuntimeError('no exec')
            return 200, {'ok': True, 'data': {'stdout': json.dumps(self.exec_payload),
                                              'stderr': '', 'error': None}}
        return 404, {'ok': False, 'error': {'code': 'not_found'}}


def two_sim_world():
    sims = [
        {'sim_id': '1', 'name': '甲', 'household_id': HH, 'household_name': '吃藕男孩',
         'gender': 'MALE', 'age': 'YOUNGADULT', 'current_interaction': 'sim-stand'},
        {'sim_id': '2', 'name': '乙', 'household_id': HH, 'household_name': '吃藕男孩',
         'gender': 'FEMALE', 'age': 'ADULT', 'current_interaction': 'bed_sleep'},
        {'sim_id': '9', 'name': '路人', 'household_id': OTHER_HH, 'household_name': '别家',
         'gender': 'MALE', 'age': 'ADULT', 'current_interaction': None},
    ]
    rels = [
        {'sim_id': '2', 'name': '乙', 'friendship': 40.0, 'romance': 12.5, 'depth': 30.0,
         'is_household': True,
         'bits': ['romantic-HaveDoneWooHoo', 'bit_NoLongerFriends', 'has_met', 'b1', 'b2', 'b3', 'b4', 'b5']},
        {'sim_id': '9', 'name': '路人', 'friendship': -5.0, 'romance': 0.0, 'is_household': False,
         'bits': ['friendship-ok']},
    ]
    states = {
        '1': make_state('1', '甲', relationships=rels),
        '2': make_state('2', '乙', career=[]),
    }
    return sims, states


class YamlDumpCase(unittest.TestCase):
    def test_roundtrip_with_simple_yaml(self):
        data = {
            'meta': {'generated_at': '2026-12-31T19:40:00+08:00', 'funds': 9999999,
                     'ready': True, 'ratio': 0.5, 'nothing': None, 'sim_id': '720875380115243027',
                     'empty_list': [], 'empty_map': {}, 'text': '吃 小', 'weird': 'a: b, c#d'},
            'rows': [
                {'name': '吃 小', 'friendship': -55.9, 'labels': {'milestones': ['woohoo', 'no_longer_friends'],
                                                                 'friendship': 'friend'}},
                {'name': 'PATRICIO leonardo', 'friendship': 100, 'household': True},
            ],
            'tags': ['a', 'b'],
            'matrix': [[1, 2], [3, 4]],
        }
        text = snapshot.dump_yaml(data)
        parsed = simple_yaml.parse(text)
        self.assertEqual(parsed, data)

    def test_multiline_string_uses_block_scalar(self):
        text = snapshot.dump_yaml({'persona': '# 标题\n\n第一行\n- 条目', 'x': 1})
        self.assertIn('persona: |', text)
        self.assertIn('\n  # 标题\n', text)
        self.assertIn('\n  - 条目\n', text)
        self.assertIn('\nx: 1\n', text)

    def test_multiline_string_in_list_item(self):
        text = snapshot.dump_yaml({'items': [{'name': 'a', 'body': 'l1\nl2'}]})
        self.assertIn('- name: a', text)
        self.assertIn('body: |', text)
        self.assertIn('      l1', text)

    def test_long_collection_falls_back_to_block_style(self):
        long_map = dict(('key_%02d' % i, 'value_%02d' % i) for i in range(20))
        text = snapshot.dump_yaml({'m': long_map})
        self.assertNotIn('{key_00', text)
        self.assertIn('  key_00: value_00', text)

    def test_special_strings_are_quoted(self):
        text = snapshot.dump_yaml({'a': 'true', 'b': '123', 'c': '- dash', 'd': '', 'e': ' lead'})
        parsed = simple_yaml.parse(text)
        self.assertEqual(parsed, {'a': 'true', 'b': '123', 'c': '- dash', 'd': '', 'e': ' lead'})


class CollectCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='s4snap_')
        self.persona = os.path.join(self.tmp, 'p1.md')
        with open(self.persona, 'w', encoding='utf-8') as fh:
            fh.write('# 人设：甲\n\n- 懒散\n')
        self.roster = os.path.join(self.tmp, 'roster.yaml')
        with open(self.roster, 'w', encoding='utf-8') as fh:
            fh.write('defaults:\n  autonomy: semi\nsims:\n'
                     '  - sim_id: "1"\n    name: 甲\n    operator: agent-x\n'
                     '    persona: p1.md\n    autonomy: full\n'
                     '  - sim_id: "404"\n    name: 缺席\n    operator: agent-y\n    persona: missing.md\n')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_client(self, **kw):
        sims, states = two_sim_world()
        payload = kw.pop('payload', {
            'game_time': '08:00:00.000 day:1 week:2', 'clock_speed': 'NORMAL', 'ww_available': True,
            'sims': {
                '1': {'ww_stats': {'times_had_sex': 5, 'unique_sex_partners': 3},
                      'ww_partners': [{'sim_id': '2', 'name': '乙', 'bits': ['romantic-HaveDoneWooHoo']}],
                      'family': {'parents': [{'sim_id': '77', 'name': 'Sim 77', 'relation': 'parent'}]}},
            },
            'active': [{'actors': [{'sim_id': '1', 'name': '甲'}],
                        'animation': {'name': 'Jack Off Alone', 'author': 'ANARCIS',
                                      'category': 'HANDJOB', 'locations': ['FLOOR'], 'actors': 1},
                        'location': [10.0, 20.0, 30.0, 0], 'state': 'ACTIVE'}],
            'recent_animations': [{'name': 'solo 1', 'author': 'x', 'category': 'HANDJOB'}],
            'top_animations': [{'name': 'Jack Off Alone', 'count': 9}],
        })
        return StubClient(sims, states, exec_payload=payload, **kw)

    def test_collect_builds_full_snapshot(self):
        client = self.make_client()
        snap = snapshot.collect(client, roster_path=self.roster)
        meta = snap['meta']
        self.assertEqual(meta['funds'], 9999999)
        self.assertEqual(meta['household'], '吃藕男孩')
        self.assertEqual(meta['game_time'], '08:00:00.000 day:1 week:2')
        self.assertEqual(meta['clock_speed'], 'NORMAL')
        self.assertTrue(meta['wickedwhims'])
        self.assertEqual(len(snap['sims']), 2)
        self.assertEqual([o['name'] for o in snap['zone_others']], ['路人'])

        sim = snap['sims'][0]
        self.assertEqual(sim['name'], '甲')
        self.assertEqual(sim['operator'], 'agent-x')
        self.assertEqual(sim['autonomy'], 'full')
        self.assertIn('人设：甲', sim['persona'])
        self.assertEqual(sim['career'], [{'name': 'Adult_TechGuru', 'level': 3}])
        self.assertEqual(sim['skills'], {'HomestyleCooking': 4, 'Dancing': 2})
        self.assertEqual(sim['needs_low'], ['Energy', 'Hygiene'])
        self.assertEqual(sim['preferences']['woohoo_interests'], ['male'])
        self.assertEqual(sim['preferences']['ww_traits'], ['Nudity_Core_HasPenis'])
        self.assertEqual(sim['current'], {'interaction': 'sim-stand',
                                          'queue': [{'name': 'sim-stand', 'target': None, 'running': True}]})
        # exec enrichment
        self.assertEqual(sim['family']['parents'][0]['relation'], 'parent')
        self.assertEqual(sim['ww']['times_had_sex'], 5)
        self.assertEqual(sim['ww']['partners'][0]['name'], '乙')
        # relationship decoding
        rel = sim['relationships'][0]
        self.assertEqual(rel['zh'], '发生过关系、已绝交')
        self.assertEqual(rel['labels'], {'milestones': ['woohoo', 'no_longer_friends']})
        self.assertEqual(len(rel['bits']), snapshot.REL_BITS)
        # ww section
        self.assertEqual(snap['ww']['active'][0]['animation']['name'], 'Jack Off Alone')
        self.assertEqual(snap['ww']['recent_animations'][0]['name'], 'solo 1')
        self.assertEqual(snap['ww']['top_animations'][0]['count'], 9)
        # roster
        roster = dict((r['sim_id'], r) for r in snap['roster'])
        self.assertTrue(roster['1']['present'])
        self.assertFalse(roster['404']['present'])
        self.assertIsNone(roster['404']['persona'])

    def test_alerts_only_cover_core_motives(self):
        client = self.make_client()
        snap = snapshot.collect(client, roster_path=self.roster)
        alerts = snap['meta']['alerts']
        self.assertEqual(len(alerts), 2)  # 甲 and 乙 share the default needs
        self.assertTrue(all(a.startswith('甲：') or a.startswith('乙：') for a in alerts))
        self.assertIn('Energy 12', alerts[0])
        self.assertIn('Hygiene -100', alerts[0])
        self.assertNotIn('WitchOccult_Charge', alerts[0])
        self.assertNotIn('WitchOccult_Charge', ' '.join(alerts))

    def test_relationship_trimming_and_full_flag(self):
        sims, states = two_sim_world()
        rels = [{'sim_id': str(100 + i), 'name': 'R%d' % i, 'friendship': i, 'romance': 0.0,
                 'is_household': False, 'bits': ['b%d' % j for j in range(12)]} for i in range(12)]
        states['1'] = make_state('1', '甲', relationships=rels)
        client = StubClient(sims, states, exec_payload={'sims': {}})
        snap = snapshot.collect(client, roster_path=self.roster, with_ww=False)
        self.assertEqual(len(snap['sims'][0]['relationships']), snapshot.REL_LIMIT)
        self.assertEqual(len(snap['sims'][0]['relationships'][0]['bits']), snapshot.REL_BITS)
        snap_full = snapshot.collect(client, roster_path=self.roster, with_ww=False, full=True)
        self.assertEqual(len(snap_full['sims'][0]['relationships']), 12)
        self.assertEqual(len(snap_full['sims'][0]['relationships'][0]['bits']), 12)

    def test_no_ww_skips_exec(self):
        client = self.make_client(fail_exec=True)
        snap = snapshot.collect(client, roster_path=self.roster, with_ww=False)
        self.assertNotIn(('POST', '/exec'), client.calls)
        self.assertNotIn('ww', snap['sims'][0])
        self.assertNotIn('family', snap['sims'][0])
        self.assertEqual(snap['ww'], {})
        self.assertNotIn('wickedwhims', snap['meta'])

    def test_exec_failure_degrades_gracefully(self):
        client = self.make_client(fail_exec=True)
        snap = snapshot.collect(client, roster_path=self.roster, with_ww=True)
        self.assertEqual(len(snap['sims']), 2)
        self.assertNotIn('ww', snap['sims'][0])
        self.assertEqual(snap['ww'], {})

    def test_write_snapshot_creates_both_files(self):
        client = self.make_client()
        snap = snapshot.collect(client, roster_path=self.roster)
        out = os.path.join(self.tmp, 'state')
        yaml_path, json_path = snapshot.write_snapshot(snap, out)
        self.assertTrue(os.path.exists(yaml_path))
        self.assertTrue(os.path.exists(json_path))
        with open(json_path, 'r', encoding='utf-8') as fh:
            self.assertEqual(json.load(fh), snap)
        with open(yaml_path, 'r', encoding='utf-8') as fh:
            text = fh.read()
        self.assertTrue(text.startswith('# generated by external/snapshot.py'))
        self.assertIn('\nmeta:\n', text)
        self.assertIn('  household: 吃藕男孩\n', text)

    def test_main_returns_2_when_bridge_unreachable(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = snapshot.main(['--url', 'http://127.0.0.1:1', '--timeout', '1',
                                  '--out', os.path.join(self.tmp, 'nowhere')])
        self.assertEqual(code, 2)
        self.assertIn('snapshot:', err.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
