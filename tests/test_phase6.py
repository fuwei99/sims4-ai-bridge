#!/usr/bin/env python3
"""Phase 6 tests: decision-scoring layer (traits + relationships + memory -> model choice).

Run:
    python tests/test_phase6.py -v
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
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import autopilot  # noqa: E402
import decision  # noqa: E402
import mock_server  # noqa: E402
import s4cli  # noqa: E402
import test_phase1 as p1  # noqa: E402
import test_phase3 as p3  # noqa: E402
from s4bridge.game_api import LiveGameAdapter, _relationship_labels  # noqa: E402


# ---------------------------------------------------------------------- fake decision endpoint
def answers_for(body, choice=None, confidence=0.9, should_act=0.9, urgency=0.8):
    questions = body.get('questions') or {}
    answers = {}
    for qid, question in questions.items():
        qtype = question.get('type')
        if qtype == 'choice':
            options = list((question.get('criteria') or {}).keys())
            pick = choice if choice in options else options[0]
            rest = max(0.0, 1.0 - confidence)
            probs = dict((opt, confidence if opt == pick else round(rest / max(1, len(options) - 1), 4))
                         for opt in options)
            answers[qid] = {'type': 'choice', 'choice': pick, 'confidence': confidence,
                            'probabilities': probs}
        elif qtype == 'score':
            answers[qid] = {'type': 'score', 'score': urgency, 'confidence': 0.8,
                            'probabilities': {'0': 0.2, '1': 0.2, '2': 0.6},
                            'legend': {'0': '低', '1': '中', '2': '高'}}
        else:
            answers[qid] = {'type': 'noul', 'noul': should_act, 'confidence': 0.85}
    return {'answers': answers, 'usage': {'total_tokens': 100, 'total_input_tokens': 100}}


class DecisionHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode('utf-8'))
        except Exception:
            body = None
        self.server.requests.append({'path': self.path, 'headers': dict(self.headers), 'body': body})
        if self.server.script:
            status, payload = self.server.script.pop(0)
        else:
            status, payload = self.server.responder(body or {})
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


class DecisionServerCase(unittest.TestCase):
    def setUp(self):
        self.decision_server = HTTPServer(('127.0.0.1', 0), DecisionHandler)
        self.decision_server.requests = []
        self.decision_server.script = []
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='eat'))
        self._thread = threading.Thread(target=self.decision_server.serve_forever, kwargs={'poll_interval': 0.02})
        self._thread.daemon = True
        self._thread.start()
        self.decision_url = 'http://127.0.0.1:%d/v1beta/decisions' % self.decision_server.server_address[1]

    def tearDown(self):
        self.decision_server.shutdown()
        self.decision_server.server_close()


# ---------------------------------------------------------------------- client
class TestDecisionClient(DecisionServerCase):
    def test_build_body_validation(self):
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        with self.assertRaises(ValueError):
            client.build_body('', {})
        with self.assertRaises(ValueError):
            client.build_body('hi', {})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q': {'type': 'bogus', 'instructions': 'x'}})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q': {'type': 'choice', 'instructions': 'x', 'criteria': {'only': ''}}})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q': {'type': 'score', 'instructions': 'x', 'criteria': ['one']}})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q': {'type': 'noul', 'instructions': 'x', 'criteria': ['a', 'b']}})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q' * 65: {'type': 'noul', 'instructions': 'x'}})
        with self.assertRaises(ValueError):
            client.build_body('hi', {'q': {'type': 'noul', 'instructions': '   '}})
        body = client.build_body('hi', {'q': {'type': 'noul', 'instructions': 'ok?'}})
        self.assertEqual(body['model'], 'gemini-decision-1')
        self.assertEqual(body['input'], {'type': 'text', 'text': 'hi'})
        multi = client.build_body('hi', {'q': {'type': 'noul', 'instructions': 'ok?'}},
                                  images=[{'data': 'AAAA', 'mime_type': 'image/png'}])
        self.assertEqual([b['type'] for b in multi['input']], ['text', 'image'])

    def test_ask_sends_key_and_returns_answers(self):
        client = decision.DecisionClient(url=self.decision_url, api_key='secret-key')
        answers = client.ask('brief', {'q': {'type': 'noul', 'instructions': 'ok?'}})
        self.assertIn('q', answers)
        request = self.decision_server.requests[-1]
        headers = dict((k.lower(), v) for k, v in request['headers'].items())
        self.assertEqual(request['path'], '/v1beta/decisions')
        self.assertEqual(headers.get('x-goog-api-key'), 'secret-key')
        self.assertNotIn('Python-urllib', headers.get('user-agent', ''))
        self.assertEqual(request['body']['questions']['q']['type'], 'noul')

    def test_retry_on_429_then_success(self):
        self.decision_server.script = [
            (429, {'error': {'code': 429, 'message': 'rate limited'}}),
        ]
        sleeps = []
        client = decision.DecisionClient(url=self.decision_url, api_key='k', retries=2, backoff=1.5,
                                         sleep=sleeps.append)
        answers = client.ask('brief', {'q': {'type': 'noul', 'instructions': 'ok?'}})
        self.assertIn('q', answers)
        self.assertEqual(sleeps, [1.5])
        self.assertEqual(len(self.decision_server.requests), 2)

    def test_persistent_429_raises_with_status_and_code(self):
        self.decision_server.script = [
            (429, {'error': {'code': 429, 'message': 'slow down'}}),
            (429, {'error': {'code': 429, 'message': 'slow down'}}),
        ]
        client = decision.DecisionClient(url=self.decision_url, api_key='k', retries=1, backoff=0.01,
                                         sleep=lambda s: None)
        with self.assertRaises(decision.DecisionError) as ctx:
            client.ask('brief', {'q': {'type': 'noul', 'instructions': 'ok?'}})
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, 429)
        self.assertIn('slow down', ctx.exception.message)
        self.assertEqual(len(self.decision_server.requests), 2)

    def test_bad_request_is_not_retried(self):
        self.decision_server.script = [(400, {'error': {'code': 400, 'message': 'bad input'}})]
        client = decision.DecisionClient(url=self.decision_url, api_key='k', retries=2, backoff=0.01,
                                         sleep=lambda s: None)
        with self.assertRaises(decision.DecisionError) as ctx:
            client.ask('brief', {'q': {'type': 'noul', 'instructions': 'ok?'}})
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(len(self.decision_server.requests), 1)


class TestDecisionUrlConfig(unittest.TestCase):
    """The endpoint must come from env / args / local file, never from source."""

    ENV_NAMES = ('S4_DECISION_URL', 'GEMINI_DECISION_CUSTOM_URL', 'gemini-decision-custom-url')

    def setUp(self):
        self._saved_env = dict((k, os.environ.get(k)) for k in self.ENV_NAMES)
        self._orig_file = decision._read_url_file
        for key in self.ENV_NAMES:
            os.environ.pop(key, None)
        decision._read_url_file = lambda: ''

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        decision._read_url_file = self._orig_file

    def test_no_hardcoded_endpoint(self):
        self.assertFalse(hasattr(decision, 'DEFAULT_URL'))
        self.assertEqual(decision.resolve_url(), '')
        with self.assertRaises(decision.DecisionError) as ctx:
            decision.DecisionClient()
        self.assertIn('S4_DECISION_URL', str(ctx.exception))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(decision.main(['--text', 'x', '--question', 'q']), 2)
        self.assertIn('S4_DECISION_URL', err.getvalue())

    def test_resolve_url_sources(self):
        self.assertEqual(decision.resolve_url('http://arg/decisions'), 'http://arg/decisions')
        os.environ['S4_DECISION_URL'] = 'http://env-a/decisions'
        self.assertEqual(decision.DecisionClient().url, 'http://env-a/decisions')
        self.assertEqual(decision.DecisionClient(url='http://arg/decisions').url, 'http://arg/decisions')
        del os.environ['S4_DECISION_URL']
        os.environ['GEMINI_DECISION_CUSTOM_URL'] = 'http://env-b/decisions'
        self.assertEqual(decision.DecisionClient().url, 'http://env-b/decisions')
        del os.environ['GEMINI_DECISION_CUSTOM_URL']
        os.environ['gemini-decision-custom-url'] = 'http://env-c/decisions'
        self.assertEqual(decision.DecisionClient().url, 'http://env-c/decisions')
        del os.environ['gemini-decision-custom-url']
        decision._read_url_file = lambda: 'http://file/decisions'
        self.assertEqual(decision.DecisionClient().url, 'http://file/decisions')
        os.environ['S4_DECISION_URL'] = 'http://env-a/decisions'
        self.assertEqual(decision.DecisionClient().url, 'http://env-a/decisions')


# ---------------------------------------------------------------------- context + choice
def sample_state():
    return {
        'sim': {'sim_id': '1001', 'name': '林小满'},
        'age': 'ADULT', 'gender': 'FEMALE',
        'traits': ['Creative', 'GenderOptions_AttractedTo_Male', 'TURBODRIVER:WickedWhims_Trait_X',
                   'Hidden_FirstSnow', 'Lazy', 'roBurky_LingeringEmotionsRemake_Trait_X', 'youngAdult'],
        'needs': [{'name': 'hunger', 'percent': 22.0}, {'name': 'energy', 'percent': 80.0},
                  {'name': 'witchoccult_charge', 'percent': 0.0}],
        'mood': {'name': 'Tense', 'intensity': 2},
        'buffs': [{'name': 'Tense'}, {'name': 'Hidden_SkillLocks'}, {'name': 'Trait_YoungAdult'}],
        'interaction_queue': [],
        'funds': {'money': 2500},
        'relationships': [
            {'sim_id': '1002', 'name': '陈阿野', 'gender': 'MALE', 'age': 'ADULT', 'species': 'HUMAN',
             'friendship': 62.0, 'romance': 10.0, 'is_household': True,
             'labels': {'family': ['brother_sister'], 'friendship': 'good_friends',
                        'romance': ['romantic_interest'], 'attraction': 'high',
                        'milestones': ['woohoo']}},
            {'sim_id': '1003', 'name': '王阿姨', 'friendship': -30.0, 'romance': 0.0, 'is_household': False,
             'labels': {'family': [], 'friendship': 'disliked', 'romance': [],
                        'attraction': None, 'milestones': []}},
        ],
        'family': {
            'parents': [{'sim_id': '1004', 'name': '林大山', 'relation': 'parent'}],
            'siblings': [{'sim_id': '1005', 'name': '林小野', 'relation': 'halfsibling'}],
            'other': [{'sim_id': '1006', 'name': '林小宝', 'relation': 'niece_nephew'}],
        },
        'nearby_sims': [{'sim_id': '1002', 'name': '陈阿野', 'distance': 1.5, 'friendship': 62.0, 'romance': 10.0}],
        'nearby_objects': [{'name': 'fridge'}, {'name': 'fridge'}, {'name': 'bed'}],
    }


class TestDecisionContext(DecisionServerCase):
    def test_meaningful_traits_filters_plumbing(self):
        traits = decision.meaningful_traits(sample_state()['traits'])
        self.assertEqual(traits, ['Creative', 'Lazy'])

    def test_render_context(self):
        text = decision.render_context(sample_state(), persona='林小满是个爱做饭的社畜。',
                                       memory=['让林小满做了 eat（成功）'])
        self.assertIn('林小满', text)
        self.assertIn('性格特征：Creative、Lazy', text)
        self.assertIn('饥饿 22', text)
        self.assertIn('精力 80', text)
        self.assertNotIn('witchoccult', text)
        self.assertNotIn('GenderOptions', text)
        self.assertNotIn('Hidden_SkillLocks', text)
        self.assertIn('情绪：Tense', text)
        self.assertIn('陈阿野（同住）：友谊 62，浪漫 10，兄弟姐妹、好朋友、暧昧/有好感、发生过关系、吸引力高', text)
        self.assertIn('王阿姨：友谊 -30，浪漫 0，不喜欢', text)
        self.assertIn('亲属：父母：林大山；兄弟姐妹：林小野（同父异母/同母异父的兄弟姐妹）；其他亲属：林小宝（侄/甥）', text)
        self.assertIn('林小满是个爱做饭的社畜', text)
        self.assertIn('让林小满做了 eat（成功）', text)

    def test_decide_next_action_uses_top_choice(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='sleep', confidence=0.8))
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        result = decision.decide_next_action(client, sample_state(), ['eat', 'sleep', 'toilet'],
                                             persona='p', memory=['m'])
        self.assertEqual(result['action'], 'sleep')
        self.assertAlmostEqual(result['confidence'], 0.8)
        self.assertTrue(result['usable'])
        request_text = self.decision_server.requests[-1]['body']['input']['text']
        self.assertIn('性格特征：Creative、Lazy', request_text)
        self.assertIn('可选动作：eat、sleep、toilet、idle', request_text)

    def test_low_confidence_picks_highest_probability(self):
        def responder(body):
            payload = answers_for(body, choice='sleep', confidence=0.2)
            payload['answers']['next_action']['probabilities'] = {'eat': 0.15, 'sleep': 0.25, 'idle': 0.6}
            return 200, payload
        self.decision_server.responder = responder
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        result = decision.decide_next_action(client, sample_state(), ['eat', 'sleep'], min_confidence=0.5)
        self.assertEqual(result['action'], 'sleep')
        self.assertEqual(result['raw_action'], 'sleep')
        self.assertTrue(result['low_confidence'])
        self.assertFalse(result['usable'])

    def test_low_confidence_ignores_idle_and_takes_argmax(self):
        def responder(body):
            payload = answers_for(body, choice='eat', confidence=0.1)
            payload['answers']['next_action']['probabilities'] = {'eat': 0.1, 'sleep': 0.3, 'idle': 0.6}
            return 200, payload
        self.decision_server.responder = responder
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        result = decision.decide_next_action(client, sample_state(), ['eat', 'sleep'], min_confidence=0.4)
        self.assertEqual(result['action'], 'sleep')
        self.assertEqual(result['top_action'], 'sleep')
        self.assertTrue(result['low_confidence'])

    def test_idle_choice(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='idle', confidence=0.7))
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        result = decision.decide_next_action(client, sample_state(), ['eat', 'sleep'])
        self.assertEqual(result['action'], 'idle')
        self.assertTrue(result['usable'])

    def test_should_act_false(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='eat', confidence=0.9,
                                                                        should_act=0.1))
        client = decision.DecisionClient(url=self.decision_url, api_key='k')
        result = decision.decide_next_action(client, sample_state(), ['eat', 'sleep'])
        self.assertEqual(result['action'], 'eat')
        self.assertFalse(result['should_act'])

    def test_summarize_score_and_noul(self):
        summary = decision.summarize({
            'q1': {'type': 'choice', 'choice': 'eat', 'confidence': 0.9, 'probabilities': {'eat': 0.9, 'sleep': 0.1}},
            'q2': {'type': 'score', 'score': 1.8, 'confidence': 0.8,
                   'probabilities': {'0': 0.1, '1': 0.1, '2': 0.8}, 'legend': {'0': '低', '1': '中', '2': '高'}},
            'q3': {'type': 'noul', 'noul': 0.7, 'confidence': 0.7},
        })
        self.assertEqual(summary['q1']['conclusion'], 'eat')
        self.assertAlmostEqual(summary['q2']['conclusion'], 1.8)
        self.assertTrue(summary['q3']['conclusion'])
        self.assertEqual(summary['q2']['legend']['2'], '高')


# ---------------------------------------------------------------------- autopilot integration
class TestAutopilotDecision(p3.AutopilotCase, DecisionServerCase):
    def setUp(self):
        p3.AutopilotCase.setUp(self)
        DecisionServerCase.setUp(self)
        self.set_needs('1001', hunger=10.0, energy=5.0)

    def tearDown(self):
        DecisionServerCase.tearDown(self)
        p3.AutopilotCase.tearDown(self)

    def make_decision_pilot(self, **decision_overrides):
        cfg = {'enabled': True, 'url': self.decision_url, 'api_key': 'test-key', 'model': 'gemini-decision-1',
               'timeout': 5, 'retries': 0, 'min_confidence': 0.4, 'memory_lines': 8, 'allow_idle': True}
        cfg.update(decision_overrides)
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        routines = self.make_routines(decision=cfg)
        return self.make_pilot(roster, routines)

    def test_decision_picks_between_due_actions(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='sleep', confidence=0.85))
        pilot = self.make_decision_pilot()
        summary = pilot.poll()
        actions = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'action']
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]['action'], 'sleep')
        self.assertEqual(actions[0]['decision']['action'], 'sleep')
        self.assertAlmostEqual(actions[0]['decision']['confidence'], 0.85)
        self.assertEqual(len(self.decision_server.requests), 1)
        text = self.decision_server.requests[0]['body']['input']['text']
        self.assertIn('性格特征：Creative、Foodie、Cheerful', text)
        self.assertIn('陈阿野', text)
        self.assertIn('可选动作：', text)
        self.assertIn('sleep', text.split('可选动作：', 1)[1])
        self.assertIn('eat', text.split('可选动作：', 1)[1])
        self.assertTrue(summary.get('ready'))

    def test_decision_idle_skips_the_action(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='idle', confidence=0.8))
        pilot = self.make_decision_pilot()
        pilot.poll()
        actions = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'action']
        self.assertEqual(actions, [])
        decisions = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'decision']
        self.assertEqual(decisions[-1]['choice'], 'idle')

    def test_should_act_false_skips_the_action(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='sleep', confidence=0.9,
                                                                        should_act=0.2))
        pilot = self.make_decision_pilot()
        pilot.poll()
        actions = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'action']
        self.assertEqual(actions, [])

    def test_low_confidence_takes_highest_probability(self):
        self.set_needs('1001', hunger=5.0, energy=20.0)

        def responder(body):
            payload = answers_for(body, choice='eat', confidence=0.1)
            payload['answers']['next_action']['probabilities'] = {'eat': 0.15, 'sleep': 0.3, 'idle': 0.55}
            return 200, payload
        self.decision_server.responder = responder
        pilot = self.make_decision_pilot(min_confidence=0.5)
        pilot.poll()
        records = self.read_jsonl('autopilot_actions.jsonl')
        actions = [r for r in records if r.get('type') == 'action']
        self.assertEqual(actions[0]['action'], 'sleep')
        self.assertTrue(actions[0]['decision']['low_confidence'])
        decisions = [r for r in records if r.get('type') == 'decision']
        self.assertTrue(decisions[-1]['low_confidence'])

    def test_api_failure_picks_random_and_logs(self):
        self.decision_server.responder = lambda body: (400, {'error': {'code': 400, 'message': 'bad brief'}})
        self.set_needs('1001', hunger=5.0, energy=20.0)
        pilot = self.make_decision_pilot()
        summary = pilot.poll()
        records = self.read_jsonl('autopilot_actions.jsonl')
        actions = [r for r in records if r.get('type') == 'action']
        errors = [r for r in records if r.get('type') == 'decision_error']
        self.assertEqual(len(actions), 1)
        self.assertIn(actions[0]['action'], ('eat', 'sleep'))
        self.assertEqual(actions[0]['decision']['fallback'], 'random')
        self.assertEqual(actions[0]['decision']['reason'], 'request_failed')
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]['fallback'], 'random')
        self.assertEqual(errors[0]['action'], actions[0]['action'])
        self.assertIn('bad brief', errors[0]['error'])
        self.assertTrue(summary.get('ready'))

    def test_repeated_failures_open_circuit_breaker(self):
        self.decision_server.responder = lambda body: (400, {'error': {'code': 400, 'message': 'down'}})
        pilot = self.make_decision_pilot(max_failures=2, failure_cooldown=60)

        def reset():
            self.set_needs('1001', hunger=5.0, energy=20.0)
            self.game.sims['1001']['interaction_queue'] = []
            pilot.action_cooldowns = {}

        reset()
        pilot.poll()
        self.assertEqual(len(self.decision_server.requests), 1)
        reset()
        pilot.poll()
        self.assertEqual(len(self.decision_server.requests), 2)
        reset()
        self.clock[0] += 30
        pilot.poll()
        self.assertEqual(len(self.decision_server.requests), 2)
        errors = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'decision_error']
        self.assertEqual(errors[-1]['reason'], 'circuit_open')
        self.assertEqual(errors[-1]['fallback'], 'random')
        reset()
        self.clock[0] += 40
        pilot.poll()
        self.assertEqual(len(self.decision_server.requests), 3)

    def test_poll_survives_due_actions_crash(self):
        pilot = self.make_decision_pilot()

        def boom(*args, **kwargs):
            raise RuntimeError('boom')
        pilot._due_actions = boom
        summary = pilot.poll()
        self.assertTrue(summary.get('ready'))
        self.assertIn('boom', summary['sims']['1001']['error'])

    def test_single_candidate_never_calls_the_api(self):
        self.set_needs('1001', hunger=10.0, energy=90.0)
        pilot = self.make_decision_pilot()
        pilot.poll()
        self.assertEqual(self.decision_server.requests, [])
        actions = [r for r in self.read_jsonl('autopilot_actions.jsonl') if r.get('type') == 'action']
        self.assertEqual(actions[0]['action'], 'eat')

    def test_decision_disabled_by_default(self):
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full'}])
        pilot = self.make_pilot(roster, self.make_routines())
        pilot.poll()
        self.assertEqual(self.decision_server.requests, [])

    def test_memory_and_persona_reach_the_brief(self):
        self.decision_server.responder = lambda body: (200, answers_for(body, choice='sleep', confidence=0.9))
        persona_path = os.path.join(self.tmp, 'persona.md')
        with open(persona_path, 'w', encoding='utf-8') as fh:
            fh.write('林小满是个爱做饭的社畜，最讨厌半夜被吵醒。')
        os.makedirs(self.log_dir, exist_ok=True)
        with open(os.path.join(self.log_dir, 'events.jsonl'), 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'type': 'action', 'sim_name': '林小满', 'action': 'eat', 'ok': True,
                                 'ts': 1.0}, ensure_ascii=False) + '\n')
        roster = self.make_roster([{'sim_id': '1001', 'name': '林小满', 'autonomy': 'full',
                                    'persona': persona_path}])
        routines = self.make_routines(decision={'enabled': True, 'url': self.decision_url,
                                                'api_key': 'test-key', 'timeout': 5, 'retries': 0})
        pilot = self.make_pilot(roster, routines)
        pilot.poll()
        text = self.decision_server.requests[-1]['body']['input']['text']
        self.assertIn('最讨厌半夜被吵醒', text)
        self.assertIn('让林小满做了 eat（成功）', text)


# ---------------------------------------------------------------------- in-game relationships / traits
class TestGameApiRelationships(unittest.TestCase):
    def make_world(self):
        household = types.SimpleNamespace(id=77, funds=types.SimpleNamespace(money=25000))
        sim = p1.make_sim_info(1001, '林小满', '', household, (4.0, 6.0, 0.0))
        other = p1.make_sim_info(1002, '陈阿野', '', household, (5.0, 6.0, 0.0))
        far = p1.make_sim_info(1003, '王阿姨', '', household, (30.0, 6.0, 0.0), zone_id=9001)
        # trait tracker with a mix of personality and plumbing traits
        class Trait(object):
            pass
        names = ['trait_Creative', 'trait_Lazy', 'GenderOptions_AttractedTo_Male', 'TURBODRIVER:WickedWhims_Trait_X',
                 'Hidden_FirstSnow', 'youngAdult', 'roBurky_SomeModTrait', 'trait_Cheerful']
        traits = []
        for name in names:
            traits.append(type(name, (object,), {}))
        sim.trait_tracker = types.SimpleNamespace(equipped_traits=traits)
        scores = {1002: (62.0, 10.0), 1003: (-30.0, 0.0)}
        relations = [types.SimpleNamespace(target_sim_id=sid) for sid in scores]
        sim.relationship_tracker = types.SimpleNamespace(
            __iter__=lambda self=None: iter(relations),
            get_relationship_score=lambda tid, kind: scores[int(tid)][kind])
        # make the tracker iterable
        class Tracker(object):
            def __iter__(self_inner):
                return iter(relations)
            def get_relationship_score(self_inner, tid, kind):
                return scores[int(tid)][kind]
            def get_relationship_depth(self_inner, tid):
                return 42.0
            def get_all_bits(self_inner, tid):
                return []
            def get_compatibility_level(self_inner, tid):
                return types.SimpleNamespace(name='GOOD')
            def get_compatibility_score(self_inner, tid):
                return 12.5
        sim.relationship_tracker = Tracker()
        sims = [sim, other, far]
        manager = types.SimpleNamespace(values=lambda: list(sims),
                                        get=lambda sid: next((s for s in sims if s.sim_id == int(sid)), None))
        record = {'cheats': [], 'notifications': []}
        mods = p1.make_fake_sims4(record)
        services = p1.make_fake_services(sims, household)
        services.sim_info_manager = lambda: manager
        mods['services'] = services
        return sim, mods

    def test_state_has_filtered_traits_and_relationships(self):
        sim, mods = self.make_world()
        saved = dict((name, sys.modules.get(name)) for name in mods)
        sys.modules.update(mods)
        try:
            adapter = LiveGameAdapter()
            state = adapter.get_sim_state('1001')
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.assertEqual(state['traits'], ['Creative', 'Lazy', 'Cheerful'])
        self.assertEqual([r['sim_id'] for r in state['relationships']], ['1002', '1003'])
        first = state['relationships'][0]
        self.assertEqual(first['name'], '陈阿野')
        self.assertEqual(first['friendship'], 62.0)
        self.assertEqual(first['romance'], 10.0)
        self.assertTrue(first['is_household'])
        self.assertEqual(state['relationships'][1]['friendship'], -30.0)
        # nearby_sims carry the relationship scores too
        self.assertEqual(state['nearby_sims'][0]['sim_id'], '1002')
        self.assertEqual(state['nearby_sims'][0]['friendship'], 62.0)

    def test_relationship_labels_and_compatibility(self):
        # raw bit names as returned by get_all_bits() in a real game
        bits = ['family_Target_IsBrotherSisterOf_Actor', 'friendship-disliked',
                'RomanticCombo_ItsAwkward', 'romantic-HaveDoneWooHoo',
                'TURBODRIVER:WickedWhims_RelBit_Attractiveness_Visual_VeryLow',
                'bit_NoLongerFriends', 'lifeMilestoneBit_FellInLove', 'has_met',
                'shortTermBits_healedNegativeSentiment']
        labels = _relationship_labels(bits)
        self.assertEqual(labels['family'], ['brother_sister'])
        self.assertEqual(labels['friendship'], 'disliked')
        self.assertEqual(labels['romance'], ['its_awkward'])
        self.assertEqual(labels['milestones'], ['woohoo', 'no_longer_friends', 'fell_in_love'])
        self.assertEqual(labels['attraction'], 'very_low')
        self.assertEqual(
            _relationship_labels(['romantic-Married', 'friendship-good_friends', 'friendship-friend']),
            {'family': [], 'friendship': 'good_friends', 'romance': [],
             'attraction': None, 'milestones': ['married']})
        self.assertEqual(
            _relationship_labels(['TURBODRIVER:WickedWhims_RelBit_Attractiveness_Noticed_NotHot'])['attraction'],
            'noticed_not_hot')
        self.assertEqual(
            _relationship_labels(['family_Target_IsSonOrDaughterOf_Actor', 'family_Target_IsHalfsiblingOf_Actor',
                                  'romantic_FirstKiss', 'RomanticCombo_RomanticInterest', 'HasBeenFriends']),
            {'family': ['son_or_daughter', 'halfsibling'], 'friendship': None,
             'romance': ['romantic_interest'], 'attraction': None,
             'milestones': ['first_kiss', 'have_been_friends']})
        self.assertEqual(_relationship_labels([]),
                         {'family': [], 'friendship': None, 'romance': [],
                          'attraction': None, 'milestones': []})
        # romantic_Target_CheatedWith_Actor -> milestone token (both spellings)
        self.assertEqual(
            _relationship_labels(['romantic_Target_CheatedWith_Actor'])['milestones'],
            ['target_cheated_with_actor'])
        self.assertEqual(
            _relationship_labels(['relationshipBit_TargetCheatedWithActor'])['milestones'],
            ['target_cheated_with_actor'])
        self.assertEqual(decision.MILESTONE_LABELS['target_cheated_with_actor'], '对方与本人出轨')

        sim, mods = self.make_world()
        sim.relationship_tracker.get_all_bits = lambda tid: list(bits)
        saved = dict((name, sys.modules.get(name)) for name in mods)
        sys.modules.update(mods)
        try:
            adapter = LiveGameAdapter()
            state = adapter.get_sim_state('1001')
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        first = state['relationships'][0]
        self.assertEqual(first['labels'], labels)
        self.assertEqual(first['bits'], bits)
        self.assertEqual(first['compatibility'], {'level': 'GOOD', 'score': 12.5})
        self.assertEqual(first['depth'], 42.0)
        self.assertEqual(first['gender'], 'FEMALE')
        self.assertEqual(first['age'], 'ADULT')
        self.assertIsNone(first['species'])

    def test_family_from_genealogy(self):
        sim, mods = self.make_world()
        household = sim.household
        extra = [p1.make_sim_info(1004, '小儿子', '', household, (4.0, 6.0, 0.0)),
                 p1.make_sim_info(1005, '爷爷', '', household, (4.0, 6.0, 0.0)),
                 p1.make_sim_info(1006, '侄女', '', household, (4.0, 6.0, 0.0))]
        manager = mods['services'].sim_info_manager()
        original_get = manager.get
        extra_map = dict((s.sim_id, s) for s in extra)
        manager.get = lambda sid: original_get(sid) or extra_map.get(int(sid))

        class Genealogy(object):
            def get_parent_sim_ids(self):
                return [1003, 1007]  # 1007 has no sim_info any more
            def get_children_sim_ids_gen(self):
                return [1004]
            def get_siblings_sim_ids_gen(self):
                return [1002]
            def get_grandparent_sim_ids_gen(self):
                return [1005]
            def get_family_sim_ids_gen(self):
                return [1001, 1002, 1003, 1004, 1005, 1006, 1007]
            def get_family_relationship_bit(self, sid):
                names = {1002: 'family_Target_IsBrotherSisterOf_Actor',
                         1003: 'family_Target_IsParentOf_Actor',
                         1004: 'family_Target_IsSonOrDaughterOf_Actor',
                         1005: 'family_Target_IsGrandparentOf_Actor',
                         1006: 'family_Target_IsNieceNephewOf_Actor'}
                name = names.get(int(sid))
                return type(name, (object,), {}) if name else None

        sim.genealogy = Genealogy()
        saved = dict((name, sys.modules.get(name)) for name in mods)
        sys.modules.update(mods)
        try:
            adapter = LiveGameAdapter()
            state = adapter.get_sim_state('1001')
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        family = state['family']
        self.assertEqual([(m['sim_id'], m['name'], m['relation']) for m in family['parents']],
                         [('1003', '王阿姨', 'parent'), ('1007', None, 'parent')])
        self.assertEqual([(m['sim_id'], m['name'], m['relation']) for m in family['siblings']],
                         [('1002', '陈阿野', 'brother_sister')])
        self.assertEqual([(m['sim_id'], m['name'], m['relation']) for m in family['children']],
                         [('1004', '小儿子', 'son_or_daughter')])
        self.assertEqual([(m['sim_id'], m['name'], m['relation']) for m in family['grandparents']],
                         [('1005', '爷爷', 'grandparent')])
        self.assertEqual([(m['sim_id'], m['name'], m['relation']) for m in family['other']],
                         [('1006', '侄女', 'niece_nephew')])
        # self is never listed
        listed = [m['sim_id'] for group in family.values() for m in group]
        self.assertNotIn('1001', listed)


if __name__ == '__main__':
    unittest.main(verbosity=2)
