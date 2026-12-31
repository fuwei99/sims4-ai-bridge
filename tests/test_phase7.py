#!/usr/bin/env python3
"""Phase 7 tests: long-term memory store (episodes, profile, digests, recall).

Run:
    python tests/test_phase7.py -v
    python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server', 'agents'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import agent_env  # noqa: E402
import autopilot  # noqa: E402
import decision  # noqa: E402
import memory  # noqa: E402
import test_phase3 as p3  # noqa: E402
import test_phase6 as p6  # noqa: E402

DAY = 86400.0
T0 = 1798700000.0  # 2026-12-31 local-ish


def capture(fn, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        result = fn(*args, **kwargs)
    return result, out.getvalue(), err.getvalue()


def sample_state(name='林小满', traits=None, relationships=None):
    return {
        'sim': {'sim_id': '1001', 'name': name},
        'traits': traits if traits is not None else ['Creative', 'Lazy'],
        'relationships': relationships if relationships is not None else [
            {'sim_id': '1002', 'name': '陈阿野', 'friendship': 62.0, 'romance': 10.0, 'is_household': True},
        ],
    }


class MemoryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='s4-mem-')
        self.root = os.path.join(self.tmp, 'memory')
        self.store = memory.MemoryStore(self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestMemoryStore(MemoryCase):
    def test_observe_state_builds_profile_facts(self):
        self.store.observe_state(sample_state(), ts=T0)
        self.store.observe_state(sample_state(), ts=T0 + 1)
        self.store.record_action('1001', 'eat', ok=True, need='hunger', ts=T0 + 2)
        self.store.record_action('1001', 'eat', ok=True, need='hunger', ts=T0 + 3)
        self.store.record_action('1001', 'sleep', ok=False, need='energy', ts=T0 + 4)
        facts = self.store.facts('1001')
        joined = '\n'.join(facts)
        self.assertIn('性格特征：Creative、Lazy', joined)
        self.assertIn('陈阿野·家人（友谊 62，浪漫 10）', joined)
        self.assertIn('习惯：eat×2', joined)
        profile = self.store._load_profile('1001')
        self.assertEqual(profile['action_counts'], {'eat': 2, 'sleep': 1})
        self.assertEqual(profile['name'], '林小满')

    def test_new_relationship_and_delta_episodes(self):
        self.store.observe_state(sample_state(relationships=[
            {'sim_id': '1002', 'name': '陈阿野', 'friendship': 40.0, 'romance': 0.0, 'is_household': False}]), ts=T0)
        episodes = [e['text'] for e in self.store._read_episodes('1001') if e['kind'] == 'relationship']
        self.assertEqual(episodes, ['认识了陈阿野（友谊 40，浪漫 0）'])
        # small change: no new episode
        self.store.observe_state(sample_state(relationships=[
            {'sim_id': '1002', 'name': '陈阿野', 'friendship': 43.0, 'romance': 0.0, 'is_household': False}]), ts=T0 + 10)
        episodes = [e['text'] for e in self.store._read_episodes('1001') if e['kind'] == 'relationship']
        self.assertEqual(len(episodes), 1)
        # big change: +7 friendship, +10 romance
        self.store.observe_state(sample_state(relationships=[
            {'sim_id': '1002', 'name': '陈阿野', 'friendship': 50.0, 'romance': 10.0, 'is_household': False}]), ts=T0 + 20)
        episodes = [e['text'] for e in self.store._read_episodes('1001') if e['kind'] == 'relationship']
        self.assertEqual(len(episodes), 3)
        self.assertIn('陈阿野 的友谊从 43 变到 50（+7）', episodes)
        self.assertIn('陈阿野 的浪漫从 0 变到 10（+10）', episodes)

    def test_event_importance_by_severity(self):
        self.store.record_event('1001', 'fire', '林小满 is on fire!', severity='critical', ts=T0)
        self.store.record_event('1001', 'npc_approached', '王阿姨 walked up', severity='info', ts=T0 + 1)
        episodes = self.store._read_episodes('1001')
        self.assertEqual(episodes[0]['importance'], 0.95)
        self.assertEqual(episodes[1]['importance'], 0.25)
        self.assertIn('fire', episodes[0]['tags'])

    def test_digest_compresses_finished_days_once(self):
        day1 = T0
        day2 = T0 + DAY
        self.store.observe_state(sample_state(), ts=day1)
        self.store.record_action('1001', 'eat', ok=True, need='hunger', ts=day1 + 10)
        self.store.record_action('1001', 'eat', ok=True, need='hunger', ts=day1 + 20)
        self.store.record_action('1001', 'sleep', ok=True, need='energy', ts=day1 + 30)
        self.store.record_event('1001', 'critical_need', '林小满 hunger is critical', severity='high', ts=day1 + 40)
        self.store.record_action('1001', 'toilet', ok=True, need='bladder', ts=day2 + 10)
        made = self.store.digest('1001', ts=day2 + 100)
        self.assertEqual(len(made), 1)
        self.assertIn('做了 3 件事（eat×2、sleep×1）', made[0])
        self.assertIn('critical_need×1', made[0])
        # second call does not duplicate the finished day
        self.assertEqual(self.store.digest('1001', ts=day2 + 200), [])
        # today is only summarised when forced
        self.assertEqual(self.store.digest('1001', ts=day2 + 300), [])
        forced = self.store.digest('1001', ts=day2 + 400, force=True)
        self.assertEqual(len(forced), 1)
        self.assertIn('toilet×1', forced[0])
        digests = self.store.digests('1001')
        self.assertTrue(any('eat×2' in d for d in digests))

    def test_maybe_digest_respects_interval(self):
        self.store.observe_state(sample_state(), ts=T0)
        self.store.record_action('1001', 'eat', ts=T0 + 1)
        made = self.store.maybe_digest('1001', ts=T0 + 10, interval=60)
        self.assertEqual(len(made), 1)
        self.assertEqual(self.store.maybe_digest('1001', ts=T0 + 30, interval=60), [])
        self.assertEqual(len(self.store.maybe_digest('1001', ts=T0 + 200, interval=60)), 1)

    def test_recall_salience_relevance_and_recency_cutoff(self):
        old = T0 - 30 * DAY
        self.store.remember('1001', '家里着火了，林小满吓坏了', kind='event', importance=0.95,
                            tags=['fire'], ts=old)
        self.store.remember('1001', '认识了王阿姨（友谊 20，浪漫 0）', kind='relationship', importance=0.6,
                            tags=['relationship', '王阿姨'], ts=old + 10)
        self.store.remember('1001', '让林小满做了 eat（成功）', kind='action', importance=0.35,
                            tags=['eat', 'hunger'], ts=old + 20)
        self.store.remember('1001', '刚刚发生的事', kind='action', importance=0.35, tags=['eat'], ts=T0 - 60)
        now = T0
        lines = self.store.recall('1001', limit=3, now=now)
        self.assertEqual(lines[0], '家里着火了，林小满吓坏了')
        self.assertNotIn('刚刚发生的事', lines)  # within 24h -> goes to recent log lines
        # keyword relevance lifts the relationship memory to the top
        lines = self.store.recall('1001', limit=2, query='王阿姨', now=now)
        self.assertEqual(lines[0], '认识了王阿姨（友谊 20，浪漫 0）')
        # include_recent surfaces fresh episodes too
        lines = self.store.recall('1001', limit=10, include_recent=True, now=now)
        self.assertIn('刚刚发生的事', lines)

    def test_corrupt_files_are_tolerated(self):
        os.makedirs(self.root, exist_ok=True)
        with open(self.store.episodes_path('1001'), 'w', encoding='utf-8') as fh:
            fh.write('not json\n{"ts": %f, "day": "2026-12-30", "kind": "note", "text": "旧事", "importance": 0.8, "tags": []}\n' % (T0 - 5 * DAY))
        with open(self.store.profile_path('1001'), 'w', encoding='utf-8') as fh:
            fh.write('{broken')
        lines = self.store.recall('1001', limit=5, now=T0)
        self.assertIn('旧事', lines)
        self.store.observe_state(sample_state(), ts=T0)
        self.assertEqual(self.store.facts('1001')[0], '性格特征：Creative、Lazy')

    def test_episode_pruning_keeps_newest(self):
        store = memory.MemoryStore(self.root, max_episodes=50)
        for i in range(120):
            store.remember('1001', '事件 %d' % i, ts=T0 + i)
        episodes = store._read_episodes('1001')
        self.assertLessEqual(len(episodes), int(50 * 1.5))
        self.assertGreaterEqual(len(episodes), 50)
        self.assertEqual(episodes[-1]['text'], '事件 119')
        self.assertEqual(episodes[0]['text'], '事件 %d' % (120 - len(episodes)))

    def test_clear_and_stats(self):
        self.store.observe_state(sample_state(), ts=T0)
        self.store.record_action('1001', 'eat', ts=T0 + 1)
        info = self.store.stats('1001')
        self.assertEqual(info['episodes'], 2)  # 认识了陈阿野 + eat
        self.assertEqual(info['actions'], 1)
        self.assertEqual(len(self.store.clear('1001')), 2)
        self.assertEqual(self.store.stats('1001')['episodes'], 0)


class TestMemoryRender(unittest.TestCase):
    def test_render_context_accepts_long_term_and_recent(self):
        text = decision.render_context(
            p6.sample_state(),
            memory={'long_term': ['性格特征：Creative、Lazy', '2026-12-31：做了 3 件事（eat×2、sleep×1）'],
                    'recent': ['让林小满做了 eat（成功）']})
        self.assertIn('长期记忆', text)
        self.assertIn('性格特征：Creative、Lazy', text)
        self.assertIn('2026-12-31：做了 3 件事', text)
        self.assertIn('最近的经历', text)
        self.assertIn('让林小满做了 eat（成功）', text)


class TestMemoryCli(MemoryCase):
    def test_add_show_recall_stats_digest_clear(self):
        code, out, _ = capture(memory.main, ['add', '--sim', '1001', '--text', '第一次自己做了饭',
                                             '--root', self.root])
        self.assertEqual(code, 0)
        self.assertIn('第一次自己做了饭', out)
        code, out, _ = capture(memory.main, ['show', '--sim', '1001', '--root', self.root])
        self.assertEqual(code, 0)
        self.assertIn('第一次自己做了饭', out)
        code, out, _ = capture(memory.main, ['recall', '--sim', '1001', '--query', '做饭', '--root', self.root])
        self.assertEqual(code, 0)
        self.assertIn('第一次自己做了饭', out)
        code, out, _ = capture(memory.main, ['stats', '--sim', '1001', '--root', self.root, '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['episodes'], 1)
        code, _, err = capture(memory.main, ['clear', '--sim', '1001', '--root', self.root])
        self.assertEqual(code, 2)
        self.assertIn('--yes', err)
        code, out, _ = capture(memory.main, ['clear', '--sim', '1001', '--root', self.root, '--yes'])
        self.assertEqual(code, 0)


class TestAutopilotMemory(p3.AutopilotCase):
    def make_decision_pilot(self, **decision_overrides):
        cfg = {'enabled': True, 'url': self.decision_url, 'api_key': 'test-key', 'model': 'gemini-decision-1',
               'timeout': 5, 'retries': 0, 'min_confidence': 0.4, 'memory_lines': 8, 'allow_idle': True}
        cfg.update(decision_overrides)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        routines = self.make_routines(decision=cfg, memory={'enabled': True, 'recall_lines': 8,
                                                            'digest_interval': 3600, 'max_episodes': 1000})
        return self.make_pilot(roster, routines)

    def test_actions_and_profile_are_persisted(self):
        self.set_needs('1001', hunger=10.0)
        pilot = self.make_pilot(self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}]))
        pilot.poll()
        store = memory.MemoryStore(os.path.join(self.log_dir, 'memory'))
        episodes = store._read_episodes('1001')
        self.assertTrue(any(e['kind'] == 'action' and 'eat' in e['text'] for e in episodes))
        profile = store._load_profile('1001')
        self.assertEqual(profile['name'], '林小满')
        self.assertIn('Creative', profile['traits'])
        self.assertGreaterEqual(profile['action_counts'].get('eat', 0), 1)
        facts = '\n'.join(store.facts('1001'))
        self.assertIn('性格特征：Creative、Foodie、Cheerful', facts)
        self.assertIn('陈阿野', facts)

    def test_relationship_change_is_remembered(self):
        pilot = self.make_pilot(self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'manual'}]))
        pilot.poll()
        self.game.sims['1001']['relationships'][0]['friendship'] = 70.0  # 62 -> 70
        self.clock[0] += 1
        pilot.poll()
        store = memory.MemoryStore(os.path.join(self.log_dir, 'memory'))
        texts = [e['text'] for e in store._read_episodes('1001') if e['kind'] == 'relationship']
        self.assertTrue(any('陈阿野' in t and '62' in t and '70' in t and '+8' in t for t in texts), texts)

    def test_long_term_memory_reaches_decision_brief(self):
        p6.DecisionServerCase.setUp(self)
        try:
            self.decision_server.responder = lambda body: (200, p6.answers_for(body, choice='sleep', confidence=0.9))
            self.set_needs('1001', hunger=10.0, energy=5.0)
            pilot = self.make_decision_pilot()
            store = pilot._memory_store()
            store.observe_state(pilot.client.request('GET', '/sim/1001/state')[1]['data'], ts=self.clock[0] - 40 * 86400)
            store.remember('1001', '去年今天认识了王阿姨（友谊 20）', kind='relationship', importance=0.8,
                           tags=['relationship', '王阿姨'], ts=self.clock[0] - 40 * 86400)
            store.record_action('1001', 'eat', ts=self.clock[0] - 40 * 86400)
            pilot.poll()
            text = self.decision_server.requests[-1]['body']['input']['text']
            self.assertIn('长期记忆', text)
            self.assertIn('性格特征：Creative、Foodie、Cheerful', text)
            self.assertIn('王阿姨', text)
            self.assertIn('最近的经历', text)
            # this poll's own action was written to long-term memory as well
            kinds = [e['kind'] for e in store._read_episodes('1001')]
            self.assertIn('action', kinds)
        finally:
            p6.DecisionServerCase.tearDown(self)

    def test_dry_run_writes_no_memory(self):
        pilot = self.make_pilot(self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}]),
                                dry_run=True)
        self.set_needs('1001', hunger=5.0)
        pilot.poll()
        self.assertFalse(os.path.exists(self.log_dir))


class TestBriefingMemory(unittest.TestCase):
    def test_briefing_includes_long_term_memory_when_present(self):
        tmp = tempfile.mkdtemp(prefix='s4-brief-')
        try:
            store = memory.MemoryStore(os.path.join(tmp, 'logs', 'memory'))
            store.observe_state(sample_state(), ts=T0)
            store.remember('1001', '去年今天认识了王阿姨（友谊 20）', kind='relationship', importance=0.8,
                           tags=['relationship', '王阿姨'], ts=T0 - 40 * DAY)
            roster = {
                'bridge': {'url': 'http://127.0.0.1:1', 'token': ''},
                'autopilot': {'log_dir': os.path.join(tmp, 'logs')},
                'sims': [{'sim_id': '1001', 'name': '林小满', 'operator': 'agent-a', 'autonomy': 'full',
                          'persona': None}],
                'path': os.path.join(tmp, 'roster.yaml'),
            }
            entry = roster['sims'][0]
            env = {'S4_AGENT_NAME': 'agent-a', 'S4_ACTIVE_SIM': '1001', 'S4BRIDGE_URL': 'http://127.0.0.1:1',
                   'S4BRIDGE_YIELD_SECONDS': '45'}
            text = agent_env.build_briefing(roster, entry, env, state=sample_state(), state_error=None)
            self.assertIn('## 长期记忆', text)
            self.assertIn('性格特征：Creative、Lazy', text)
            self.assertIn('认识了王阿姨', text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
