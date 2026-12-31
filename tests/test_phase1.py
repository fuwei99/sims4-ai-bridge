#!/usr/bin/env python3
"""Phase 1 tests: HTTP bridge (real code) + mock server + build script.

Run:
    python tests/test_phase1.py -v
    python -m unittest discover -s tests -v
"""

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'in_game_mod'))
sys.path.insert(0, os.path.join(ROOT, 'mock'))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

import build_mod  # noqa: E402
import mock_server  # noqa: E402
import s4bridge  # noqa: E402
from s4bridge import config as s4config  # noqa: E402
from s4bridge.bridge import Bridge  # noqa: E402
from s4bridge.dispatch import BridgeError, Dispatcher  # noqa: E402
from s4bridge.game_api import LiveGameAdapter  # noqa: E402
from s4bridge.protocol import ErrorCode  # noqa: E402

_MISSING = object()


# ---------------------------------------------------------------------- helpers
def http(method, url, body=None, headers=None, timeout=5.0):
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            data = body.encode('utf-8')
        else:
            data = json.dumps(body).encode('utf-8')
        hdrs.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8')
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8')
        try:
            payload = json.loads(raw)
        except Exception:
            payload = None
        return exc.code, payload


class RecordingAdapter(object):
    """Wraps a MockGame as a game adapter and records which thread called it."""

    def __init__(self, inner=None):
        self.inner = inner if inner is not None else mock_server.MockGame(decay_per_second=0.0)
        self.lock = threading.Lock()
        self.calls = []

    def _record(self, op):
        with self.lock:
            self.calls.append({'op': op, 'thread': threading.current_thread().name,
                               'ident': threading.get_ident()})

    def _call(self, fn, *args):
        try:
            return fn(*args)
        except mock_server.MockError as exc:
            raise BridgeError(exc.code, exc.message, exc.status, exc.details)

    def health(self):
        self._record('health')
        return self.inner.health()

    def list_sims(self):
        self._record('list_sims')
        return self._call(self.inner.list_sims)

    def get_sim_state(self, sim_id):
        self._record('get_sim_state')
        return self._call(self.inner.get_sim_state, sim_id)

    def list_objects(self, query=None, near_sim_id=None, radius=10.0, limit=80):
        self._record('list_objects')
        return self._call(self.inner.list_objects, query, near_sim_id, radius, limit)

    def push_interaction(self, sim_id, affordance_spec, target_id=None, priority='high', insert='next'):
        self._record('push_interaction')
        return self._call(self.inner.push_interaction, sim_id, affordance_spec, target_id, priority, insert)

    def cancel_queue(self, sim_id, interaction_id=None, reason='s4bridge cancel'):
        self._record('cancel_queue')
        return self._call(self.inner.cancel_queue, sim_id, interaction_id, reason)

    def run_cheat(self, command):
        self._record('run_cheat')
        return self._call(self.inner.cheat, command)

    def notify(self, text, title=None):
        self._record('notify')
        return self._call(self.inner.notify, text, title)

    def calls_for(self, op):
        with self.lock:
            return [c for c in self.calls if c['op'] == op]


class BridgeCase(unittest.TestCase):
    """Starts a real Bridge with a fake adapter and a simulated game main loop."""
    token = None

    def setUp(self):
        self.adapter = RecordingAdapter()
        self.cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05,
                                   timeout_seconds=0.4, token=self.token)
        self.bridge = Bridge(adapter=self.adapter, config=self.cfg)
        self.bridge.start(install_alarm=False)
        self.base = 'http://127.0.0.1:%d' % self.bridge.port
        self._stop = threading.Event()
        self._ticker = threading.Thread(target=self._tick_loop, name='s4bridge-ticker')
        self._ticker.daemon = True
        self._ticker.start()
        self._wait_ticks(1)

    def _auth_headers(self):
        return {'Authorization': 'Bearer ' + self.token} if self.token else {}

    def _tick_loop(self):
        while not self._stop.is_set():
            self.bridge.tick()
            time.sleep(0.01)

    def _wait_ticks(self, minimum, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload = http('GET', self.base + '/health', headers=self._auth_headers())
            if status == 200 and payload['data']['game']['ticks'] >= minimum:
                return payload['data']
            time.sleep(0.01)
        self.fail('bridge did not tick')

    def _wait_ready(self, expected, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, payload = http('GET', self.base + '/health', headers=self._auth_headers())
            if status == 200 and payload['data']['game']['ready'] is expected:
                return
            time.sleep(0.01)
        self.fail('game.ready did not become %r' % expected)

    def tearDown(self):
        self._stop.set()
        self._ticker.join(timeout=2)
        self.bridge.stop()


# ---------------------------------------------------------------------- endpoints
class TestEndpoints(BridgeCase):
    def test_health(self):
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        self.assertIsNone(payload['error'])
        data = payload['data']
        self.assertEqual(data['service'], 's4bridge')
        self.assertEqual(data['version'], s4bridge.__version__)
        self.assertEqual(data['listening']['port'], self.bridge.port)
        self.assertTrue(data['game']['ready'])
        self.assertEqual(data['game']['zone_id'], 9001)
        self.assertEqual(data['game']['lot_id'], 4001)
        self.assertEqual(data['game']['sim_count'], 3)
        self.assertGreaterEqual(data['game']['ticks'], 1)
        self.assertFalse(data['game']['stalled'])
        self.assertIn('stats', data['queue'])
        self.assertFalse(data['auth_required'])

    def test_index(self):
        status, payload = http('GET', self.base + '/')
        self.assertEqual(status, 200)
        paths = [e['path'] for e in payload['data']['endpoints']]
        for expected in ('/health', '/sims', '/sim/{sim_id}/state', '/cheat', '/notify'):
            self.assertIn(expected, paths)

    def test_sims(self):
        status, payload = http('GET', self.base + '/sims')
        self.assertEqual(status, 200)
        data = payload['data']
        self.assertEqual(data['zone_id'], 9001)
        self.assertEqual(data['count'], 3)
        sims = data['sims']
        self.assertEqual([s['sim_id'] for s in sims], ['1001', '1002', '1003'])
        first = sims[0]
        for key in ('sim_id', 'name', 'first_name', 'last_name', 'is_household',
                    'is_selectable', 'household_id', 'position', 'level', 'current_interaction'):
            self.assertIn(key, first)
        self.assertEqual(first['name'], '林小满')
        self.assertTrue(first['is_household'])
        self.assertEqual(sims[2]['sim_id'], '1003')
        self.assertFalse(sims[2]['is_household'])
        self.assertEqual(sims[1]['current_interaction'], 'use_computer')

    def test_sim_state(self):
        status, payload = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(status, 200)
        data = payload['data']
        for key in ('sim', 'needs', 'buffs', 'mood', 'funds', 'interaction_queue', 'career',
                    'traits', 'nearby_objects', 'nearby_sims', 'age', 'gender', 'zone_id', 'timestamp'):
            self.assertIn(key, data)
        self.assertEqual(len(data['needs']), 6)
        names = [n['name'] for n in data['needs']]
        self.assertEqual(names, ['hunger', 'bladder', 'hygiene', 'energy', 'social', 'fun'])
        hunger = data['needs'][0]
        self.assertEqual(hunger['id'], 'statistic_need_hunger')
        self.assertEqual(hunger['value'], 62.0)
        self.assertEqual(hunger['percent'], 62.0)
        self.assertEqual(data['funds']['money'], 25000)
        self.assertEqual(data['career'][0]['name'], 'tech_guru')
        self.assertEqual(data['career'][0]['level'], 3)
        self.assertEqual(data['buffs'][0]['id'], 'buff_happy')
        self.assertEqual(len(data['nearby_objects']), 6)
        self.assertLessEqual(data['nearby_objects'][0]['distance'], data['nearby_objects'][-1]['distance'])
        self.assertEqual([s['sim_id'] for s in data['nearby_sims']], ['1002', '1003'])

    def test_sim_state_by_name(self):
        quoted = urllib.parse.quote('陈阿野')
        status, payload = http('GET', self.base + '/sim/%s/state' % quoted)
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['sim']['sim_id'], '1002')
        self.assertEqual(len(payload['data']['interaction_queue']), 1)
        self.assertTrue(payload['data']['interaction_queue'][0]['is_running'])

    def test_cheat_changes_state(self):
        status, payload = http('POST', self.base + '/cheat', {'command': 'motherlode'})
        self.assertEqual(status, 200)
        self.assertTrue(payload['data']['accepted'])
        self.assertEqual(payload['data']['command'], 'motherlode')
        self.assertIn('Motherlode', payload['data']['output'])
        self.assertEqual(self.adapter.inner.sims['1001']['funds']['money'], 75000)
        status, payload = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(payload['data']['funds']['money'], 75000)

    def test_notify(self):
        status, payload = http('POST', self.base + '/notify', {'text': '我饿了', 'title': '小满'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data'], {'shown': True, 'title': '小满', 'text': '我饿了'})
        self.assertEqual(self.adapter.inner.notifications[-1]['text'], '我饿了')
        self.assertEqual(self.adapter.inner.notifications[-1]['title'], '小满')

    def test_writes_run_on_main_thread_not_http_thread(self):
        http('POST', self.base + '/cheat', {'command': 'kaching'})
        http('POST', self.base + '/notify', {'text': 'hi'})
        cheat_calls = self.adapter.calls_for('run_cheat')
        notify_calls = self.adapter.calls_for('notify')
        self.assertEqual(len(cheat_calls), 1)
        self.assertEqual(len(notify_calls), 1)
        for call in (cheat_calls[0], notify_calls[0]):
            self.assertEqual(call['thread'], 's4bridge-ticker')
            self.assertNotEqual(call['thread'], 's4bridge-http')

    def test_unknown_sim(self):
        status, payload = http('GET', self.base + '/sim/424242/state')
        self.assertEqual(status, 404)
        self.assertFalse(payload['ok'])
        self.assertIsNone(payload['data'])
        self.assertEqual(payload['error']['code'], ErrorCode.SIM_NOT_FOUND)

    def test_unknown_route_and_wrong_method(self):
        status, payload = http('GET', self.base + '/nope')
        self.assertEqual(status, 404)
        self.assertEqual(payload['error']['code'], ErrorCode.NOT_FOUND)
        status, payload = http('POST', self.base + '/sims', {'x': 1})
        self.assertEqual(status, 405)
        self.assertEqual(payload['error']['code'], ErrorCode.METHOD_NOT_ALLOWED)
        self.assertIn('GET', payload['error']['details']['allow'])
        status, payload = http('GET', self.base + '/cheat')
        self.assertEqual(status, 405)


class TestValidation(BridgeCase):
    def test_cheat_body_validation(self):
        for body in ({}, {'command': ''}, {'command': '   '}, {'command': 123}, {'cmd': 'motherlode'}):
            status, payload = http('POST', self.base + '/cheat', body)
            self.assertEqual(status, 400, msg='body=%r' % (body,))
            self.assertEqual(payload['error']['code'], ErrorCode.BAD_REQUEST)

    def test_notify_body_validation(self):
        for body in ({}, {'text': ''}, {'text': 5}, {'text': 'ok', 'title': 9}):
            status, payload = http('POST', self.base + '/notify', body)
            self.assertEqual(status, 400, msg='body=%r' % (body,))
            self.assertEqual(payload['error']['code'], ErrorCode.BAD_REQUEST)

    def test_malformed_json(self):
        status, payload = http('POST', self.base + '/cheat', b'{not json')
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], ErrorCode.BAD_REQUEST)
        status, payload = http('POST', self.base + '/cheat', b'[1, 2, 3]')
        self.assertEqual(status, 400)
        self.assertEqual(payload['error']['code'], ErrorCode.BAD_REQUEST)

    def test_body_too_large(self):
        big = {'command': 'x' * (self.cfg.max_body_bytes + 10)}
        status, payload = http('POST', self.base + '/cheat', big)
        self.assertEqual(status, 413)
        self.assertEqual(payload['error']['code'], ErrorCode.PAYLOAD_TOO_LARGE)

    def test_empty_body_is_bad_request_for_cheat(self):
        status, payload = http('POST', self.base + '/cheat', None)
        self.assertEqual(status, 400)


class TestGameNotReady(BridgeCase):
    def test_sims_and_state_return_503_when_not_ready(self):
        self.adapter.inner.ready = False
        self._wait_ready(False)
        status, payload = http('GET', self.base + '/sims')
        self.assertEqual(status, 503)
        self.assertEqual(payload['error']['code'], ErrorCode.GAME_NOT_READY)
        status, payload = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(status, 503)
        self.assertEqual(payload['error']['code'], ErrorCode.GAME_NOT_READY)
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 200)
        self.assertFalse(payload['data']['game']['ready'])
        self.assertEqual(payload['data']['game']['sim_count'], 0)


class TestAuth(BridgeCase):
    token = 's3cret-token'

    def test_requires_bearer_token(self):
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 401)
        self.assertEqual(payload['error']['code'], ErrorCode.UNAUTHORIZED)
        status, payload = http('GET', self.base + '/health', headers={'Authorization': 'Bearer wrong'})
        self.assertEqual(status, 401)
        status, payload = http('GET', self.base + '/health', headers={'Authorization': 'Bearer ' + self.token})
        self.assertEqual(status, 200)
        self.assertTrue(payload['data']['auth_required'])


class TestNoTicker(unittest.TestCase):
    """Without the main loop ticking, /health still answers from the snapshot."""

    def setUp(self):
        self.adapter = RecordingAdapter()
        self.cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05, timeout_seconds=0.3)
        self.bridge = Bridge(adapter=self.adapter, config=self.cfg).start(install_alarm=False)
        self.base = 'http://127.0.0.1:%d' % self.bridge.port

    def tearDown(self):
        self.bridge.stop()

    def test_timeout_and_snapshot_health(self):
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 200)
        self.assertFalse(payload['data']['game']['ready'])
        self.assertTrue(payload['data']['game']['stalled'])
        self.assertIsNone(payload['data']['game']['last_tick_at'])

        started = time.time()
        status, payload = http('POST', self.base + '/cheat', {'command': 'motherlode'})
        elapsed = time.time() - started
        self.assertEqual(status, 504)
        self.assertEqual(payload['error']['code'], ErrorCode.TIMEOUT)
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertEqual(self.adapter.calls_for('run_cheat'), [])

        self.assertEqual(self.bridge.tick(), 1)  # the timed-out command was still queued
        self.assertEqual(self.adapter.calls_for('run_cheat')[0]['thread'], 'MainThread')

        status, payload = http('GET', self.base + '/health')
        self.assertTrue(payload['data']['game']['ready'])
        self.assertFalse(payload['data']['game']['stalled'])
        self.assertEqual(payload['data']['game']['ticks'], 1)
        self.assertEqual(payload['data']['queue']['stats']['timeouts'], 1)
        self.assertEqual(payload['data']['queue']['stats']['completed'], 1)


# ---------------------------------------------------------------------- dispatcher
class TestDispatcher(unittest.TestCase):
    def test_queue_full(self):
        d = Dispatcher(lambda op, payload: 'done', max_queue=1)
        d.start()
        errors = []

        def first():
            try:
                d.submit('a', {}, timeout=0.4)
            except BridgeError as exc:
                errors.append(exc)

        t = threading.Thread(target=first)
        t.start()
        time.sleep(0.05)
        with self.assertRaises(BridgeError) as ctx:
            d.submit('b', {}, timeout=0.1)
        self.assertEqual(ctx.exception.code, ErrorCode.QUEUE_FULL)
        t.join(2)
        self.assertEqual(errors[0].code, ErrorCode.TIMEOUT)
        d.stop()

    def test_stop_fails_pending(self):
        d = Dispatcher(lambda op, payload: 'done')
        d.start()
        errors = []

        def first():
            try:
                d.submit('a', {}, timeout=2.0)
            except BridgeError as exc:
                errors.append(exc)

        t = threading.Thread(target=first)
        t.start()
        time.sleep(0.05)
        d.stop()
        t.join(2)
        self.assertEqual(errors[0].code, ErrorCode.UNAVAILABLE)

    def test_executor_exception_becomes_error_envelope(self):
        def boom(op, payload):
            raise ValueError('kaboom')

        d = Dispatcher(boom)
        d.start()
        errors = []

        def first():
            try:
                d.submit('a', {}, timeout=1.0)
            except BridgeError as exc:
                errors.append(exc)

        t = threading.Thread(target=first)
        t.start()
        time.sleep(0.05)
        d.pump()
        t.join(2)
        self.assertEqual(errors[0].code, ErrorCode.INTERNAL_ERROR)
        self.assertEqual(errors[0].http_status, 500)
        d.stop()


# ---------------------------------------------------------------------- mock server
class TestMockServer(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()

    def test_health_and_reads(self):
        status, payload = http('GET', self.base + '/health')
        self.assertEqual(status, 200)
        data = payload['data']
        self.assertEqual(set(data), {'service', 'version', 'api', 'started_at', 'uptime_s',
                                     'listening', 'game', 'queue', 'dialogs', 'auth_required'})
        self.assertTrue(data['game']['ready'])
        self.assertEqual(data['listening']['port'], self.server.server_address[1])

        status, payload = http('GET', self.base + '/sims')
        self.assertEqual(payload['data']['count'], 3)

        status, payload = http('GET', self.base + '/sim/1002/state')
        state = payload['data']
        self.assertEqual(len(state['needs']), 6)
        self.assertEqual(state['funds']['money'], 25000)
        self.assertEqual(state['career'][0]['name'], 'writer')

        status, payload = http('GET', self.base + '/sim/nobody/state')
        self.assertEqual(status, 404)
        self.assertEqual(payload['error']['code'], 'sim_not_found')

    def test_writes_and_mode_toggle(self):
        status, payload = http('POST', self.base + '/cheat', {'command': 'motherlode'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['accepted'], True)
        status, payload = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(payload['data']['funds']['money'], 75000)

        status, payload = http('POST', self.base + '/notify', {'text': 'hello', 'title': 'T'})
        self.assertEqual(status, 200)
        status, payload = http('GET', self.base + '/mock/notifications')
        self.assertEqual(payload['data']['count'], 1)
        self.assertEqual(payload['data']['notifications'][0]['text'], 'hello')

        status, payload = http('POST', self.base + '/mock/mode', {'ready': False})
        self.assertEqual(status, 200)
        status, payload = http('GET', self.base + '/sims')
        self.assertEqual(status, 503)
        self.assertEqual(payload['error']['code'], 'game_not_ready')

    def test_contract_matches_bridge(self):
        """Every key returned by the mock must also be returned by the real bridge code."""
        adapter = RecordingAdapter(mock_server.MockGame(decay_per_second=0.0))
        cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05, timeout_seconds=0.5)
        bridge = Bridge(adapter=adapter, config=cfg).start(install_alarm=False)
        stop = threading.Event()

        def ticker():
            while not stop.is_set():
                bridge.tick()
                time.sleep(0.01)

        t = threading.Thread(target=ticker, name='parity-ticker')
        t.daemon = True
        t.start()
        base = 'http://127.0.0.1:%d' % bridge.port
        try:
            deadline = time.time() + 3
            while time.time() < deadline:
                _, h = http('GET', base + '/health')
                if h['data']['game']['ticks'] > 0:
                    break
                time.sleep(0.01)
            pairs = [
                ('GET', '/health', None),
                ('GET', '/', None),
                ('GET', '/sims', None),
                ('GET', '/sim/1001/state', None),
                ('POST', '/cheat', {'command': 'kaching'}),
                ('POST', '/notify', {'text': 'hi', 'title': 'T'}),
            ]
            for method, path, body in pairs:
                s1, p1 = http(method, self.base + path, body)
                s2, p2 = http(method, base + path, body)
                self.assertEqual(s1, 200, msg=path)
                self.assertEqual(s2, 200, msg=path)
                self.assertEqual(set(p1), set(p2), msg='envelope %s' % path)
                self.assertEqual(set(p1['data']), set(p2['data']), msg='data %s' % path)
            _, mock_state = http('GET', self.base + '/sim/1001/state')
            _, real_state = http('GET', base + '/sim/1001/state')
            for key in ('sim', 'needs', 'buffs', 'mood', 'funds', 'interaction_queue',
                        'career', 'nearby_objects', 'nearby_sims'):
                a = mock_state['data'][key]
                b = real_state['data'][key]
                if isinstance(a, list) and a:
                    self.assertEqual(set(a[0]), set(b[0]), msg='state.%s[0]' % key)
                elif isinstance(a, dict) and a:
                    self.assertEqual(set(a), set(b), msg='state.%s' % key)
            self.assertEqual(set(mock_state['data']['needs'][0]), set(real_state['data']['needs'][0]))
        finally:
            stop.set()
            t.join(2)
            bridge.stop()


# ---------------------------------------------------------------------- live adapter against a fake TS4
class FakeVector(object):
    def __init__(self, x, y, z=0.0):
        self.x, self.y, self.z = x, y, z


def make_need(stat_name, value, minimum=0.0, maximum=100.0):
    """Fake motive commodity (mirrors sim_info.commodity_tracker entries)."""
    need = types.SimpleNamespace()
    need.stat_type = type(stat_name, (object,), {})
    need.get_value = lambda: value
    need.min_value = minimum
    need.max_value = maximum
    need.is_visible = True
    return need


def make_buff(name, time_left=None, count=1):
    buff = types.SimpleNamespace()
    buff.buff_type = type(name, (object,), {})
    buff.get_time_left = lambda: time_left
    buff.count = count
    return buff


def make_sim_info(sim_id, first, last, household, position, zone_id=9001, needs=None,
                  buffs=None, queue=None, career=None, traits=None):
    si = types.SimpleNamespace()
    si.sim_id = sim_id
    si.first_name = first
    si.last_name = last
    si.household = household
    si.zone_id = zone_id
    si.position = FakeVector(*position)
    si.level = 0
    si.is_selectable = True
    commodities = [make_need(name, value) for name, value in (needs or {}).items()]
    si.commodity_tracker = types.SimpleNamespace(get_all_commodities=lambda: list(commodities))
    si.Buffs = list(buffs or [])
    si.get_mood = lambda: type('mood_happy', (object,), {})
    si.get_mood_intensity = lambda: 1.0
    interactions = [types.SimpleNamespace(affordance=None,
                                          interaction_type=type('interaction_%s' % n, (object,), {}),
                                          target=None, running=True, is_running=True,
                                          is_user_directed=False, id='ix-%s' % n) for n in (queue or [])]
    si.sim_instance = types.SimpleNamespace(queue=interactions, si_state=[])
    si.career_tracker = types.SimpleNamespace(careers=dict(
        (c['name'], types.SimpleNamespace(name=c['name'], current_level=c['level'],
                                          is_at_work=c.get('at_work', False))) for c in (career or [])))
    si.get_traits = lambda: [type(t, (object,), {}) for t in (traits or [])]
    si.age = 'ADULT'
    si.gender = 'FEMALE'
    return si


def make_fake_services(sims, household, zone_loaded=True, zone_exists=True):
    services = types.ModuleType('services')
    if zone_exists:
        zone = types.SimpleNamespace(id=9001, lot_id=4001, is_zone_loaded=zone_loaded,
                                     _zone_state=types.SimpleNamespace(name='RUNNING' if zone_loaded else 'LOADING'))
    else:
        zone = None
    manager = types.SimpleNamespace(values=lambda: list(sims))
    objects = [
        types.SimpleNamespace(id=201, position=FakeVector(4.5, 6.5), level=0, room=None,
                              definition=types.SimpleNamespace(id=13000, name='object_fridge'),
                              _super_affordances=()),
        types.SimpleNamespace(id=204, position=FakeVector(5.0, 8.0), level=0, room=None,
                              definition=types.SimpleNamespace(id=13300, name='object_bed'),
                              _super_affordances=()),
        types.SimpleNamespace(id=999, position=FakeVector(4.0, 6.0), sim_info=sims[0],
                              definition=types.SimpleNamespace(name='sim')),
    ]
    services.current_zone = lambda: zone
    services.sim_info_manager = lambda: manager
    services.active_household = lambda: household
    services.active_sim_info = lambda: sims[0] if sims else None
    services.object_manager = lambda: types.SimpleNamespace(values=lambda: list(objects))
    return services


def make_fake_sims4(record):
    sims4 = types.ModuleType('sims4')
    sims4.__path__ = []
    commands = types.ModuleType('sims4.commands')
    commands.output = None
    commands.cheat_output = None

    def execute(command, connection_id=None):
        record['cheats'].append(command)
        out = getattr(commands, 'output', None)
        if callable(out):
            out('executed: %s' % command)
        return True

    commands.execute = execute
    sims4.commands = commands

    localization = types.ModuleType('sims4.localization')

    class LocalizationHelperTuning(object):
        @staticmethod
        def get_raw_text(text):
            return text

    localization.LocalizationHelperTuning = LocalizationHelperTuning
    sims4.localization = localization

    ui = types.ModuleType('ui')
    ui.__path__ = []
    dialog_mod = types.ModuleType('ui.ui_dialog_notification')

    class _Dialog(object):
        def __init__(self, sim_info, text, title):
            self.sim_info = sim_info
            self._text = text
            self._title = title

        def show_dialog(self):
            record['notifications'].append((self._title(None), self._text(None)))

    class UiDialogNotification(object):
        class TunableFactory(object):
            @staticmethod
            def default(sim_info, text=None, title=None):
                return _Dialog(sim_info, text, title)

    dialog_mod.UiDialogNotification = UiDialogNotification
    ui.ui_dialog_notification = dialog_mod

    return {
        'sims4': sims4,
        'sims4.commands': commands,
        'sims4.localization': localization,
        'ui': ui,
        'ui.ui_dialog_notification': dialog_mod,
    }


@contextlib.contextmanager
def patched_modules(mapping):
    saved = dict((name, sys.modules.get(name, _MISSING)) for name in mapping)
    sys.modules.update(mapping)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class TestLiveAdapter(unittest.TestCase):
    def _world(self, zone_loaded=True, zone_exists=True):
        household = types.SimpleNamespace(id=77, funds=types.SimpleNamespace(money=25000))
        needs = {'commodity_motive_hunger': 62.0, 'commodity_motive_bladder': 81.0,
                 'commodity_motive_hygiene': 55.0, 'commodity_motive_energy': 70.0,
                 'commodity_motive_social': 48.0, 'commodity_motive_fun': 66.0}
        sims = [
            make_sim_info(1001, '林小满', '', household, (4.0, 6.0, 0.0), needs=needs,
                          buffs=[make_buff('buff_happy', 120.0)], queue=['chat_friendly'],
                          career=[{'name': 'tech_guru', 'level': 3}],
                          traits=['trait_Creative', 'GenderOptions_AttractedTo_Male']),
            make_sim_info(1002, '陈阿野', '', household, (5.2, 7.4, 0.0), needs=needs),
        ]
        record = {'cheats': [], 'notifications': []}
        mods = make_fake_sims4(record)
        mods['services'] = make_fake_services(sims, household, zone_loaded=zone_loaded, zone_exists=zone_exists)
        return sims, household, record, mods

    def test_reads_and_writes(self):
        _sims, _household, record, mods = self._world()
        with patched_modules(mods):
            adapter = LiveGameAdapter()
            health = adapter.health()
            self.assertTrue(health['ready'])
            self.assertEqual(health['zone_id'], 9001)
            self.assertEqual(health['lot_id'], 4001)
            self.assertEqual(health['sim_count'], 2)

            sims = adapter.list_sims()
            self.assertEqual([s['sim_id'] for s in sims], ['1001', '1002'])
            self.assertEqual(sims[0]['name'], '林小满')
            self.assertTrue(sims[0]['is_household'])
            self.assertEqual(sims[0]['current_interaction'], 'chat_friendly')
            self.assertEqual(sims[0]['position'], [4.0, 6.0, 0.0])

            state = adapter.get_sim_state('1001')
            needs = dict((n['name'], n) for n in state['needs'])
            self.assertEqual(set(needs), {'hunger', 'bladder', 'hygiene', 'energy', 'social', 'fun'})
            self.assertEqual(needs['hunger']['id'], 'commodity_motive_hunger')
            self.assertEqual(needs['hunger']['value'], 62.0)
            self.assertEqual(needs['hunger']['percent'], 62.0)
            self.assertEqual(state['funds'], {'household_id': 77, 'money': 25000})
            self.assertEqual(state['career'][0]['name'], 'tech_guru')
            self.assertEqual(state['career'][0]['level'], 3)
            self.assertEqual(state['buffs'][0]['name'], 'happy')
            self.assertEqual(state['mood'], {'id': 'mood_happy', 'name': 'happy', 'intensity': 1.0})
            self.assertEqual(state['traits'], ['Creative'])
            self.assertEqual(state['relationships'], [])
            self.assertEqual(state['interaction_queue'][0]['name'], 'chat_friendly')
            self.assertTrue(state['interaction_queue'][0]['is_running'])
            self.assertEqual([o['name'] for o in state['nearby_objects']], ['fridge', 'bed'])
            self.assertEqual([s['sim_id'] for s in state['nearby_sims']], ['1002'])
            self.assertEqual(state['age'], 'ADULT')

            cheat = adapter.run_cheat('motherlode')
            self.assertTrue(cheat['accepted'])
            self.assertIn('executed: motherlode', cheat['output'])
            # testing cheats are switched on automatically before the actual command
            self.assertEqual(record['cheats'], ['testingcheats true', 'motherlode'])

            note = adapter.notify('hello', 'title')
            self.assertTrue(note['shown'])
            self.assertEqual(record['notifications'], [('title', 'hello')])

            with self.assertRaises(BridgeError) as ctx:
                adapter.get_sim_state('999999')
            self.assertEqual(ctx.exception.http_status, 404)
            self.assertEqual(ctx.exception.code, ErrorCode.SIM_NOT_FOUND)

            by_name = adapter.get_sim_state('陈阿野')
            self.assertEqual(by_name['sim']['sim_id'], '1002')

    def test_readable_basics_preferences_outfit_and_skills(self):
        household = types.SimpleNamespace(id=77, name='小家庭', funds=types.SimpleNamespace(money=100))
        traits = ['trait_Creative', 'GenderOptions_AttractedToMale',
                  'SexualOrientation_WooHooInterests_Female', 'GenderOptions_Frame_Masculine',
                  'TURBODRIVER:WickedWhims_Trait_X', 'ATTRACTION_HAIR_COLOR_BLACK_TURN_ON',
                  'OccultWerewolf']
        sim = make_sim_info(2001, '吃', '小', household, (4.0, 6.0, 0.0), traits=traits)
        # raw game values: Gender.MALE flag 0x1000, Age.YOUNGADULT flag 16, Species 0
        sim.gender = 4096
        sim.age = 16
        sim.species = 0
        sim.trait_tracker = types.SimpleNamespace(
            equipped_traits=[type(t, (object,), {}) for t in traits])
        skill = types.SimpleNamespace(
            stat_type=type('skill_Charisma', (object,), {'max_level': 10}),
            get_user_value=lambda: 4, get_value=lambda: 40.0)
        hidden_skill = types.SimpleNamespace(
            stat_type=type('Hidden_Skating', (object,), {'max_level': 10}),
            get_user_value=lambda: 9, get_value=lambda: 900.0)
        cooking = types.SimpleNamespace(
            stat_type=type('AdultMajor_HomestyleCooking', (object,), {'max_level': 10}),
            get_user_value=lambda: 2, get_value=lambda: 20.0)
        sim.all_skills = lambda: [hidden_skill, skill, cooking]
        sim.get_current_outfit = lambda: (7, 0)
        part = types.SimpleNamespace(part_ids=[101, 202], body_types=[5, 12])
        sim.get_outfit = lambda category, index: (part, None)
        # sim_info.physique: comma separated body blends (HEAVY, FIT, LEAN, ...)
        sim.physique = '0.4,0,0.6,0,0,0,0,0,0'
        # sim_info.facial_attributes: BlobSimFacialCustomizationData fields
        sim.facial_attributes = types.SimpleNamespace(
            body_modifiers=[types.SimpleNamespace(key=111, amount=0.25),
                            types.SimpleNamespace(key=222, amount=0.0)],
            face_modifiers=[types.SimpleNamespace(key=333, amount=-0.5)],
            aged_body_modifiers=[], aged_face_modifiers=[], sculpts=[1, 2])
        sim.primary_aspiration = type('Aspiration_Adult_Creative', (object,), {})
        sim.get_satisfaction_points = lambda: 120
        sim.is_pregnant = False

        record = {'cheats': [], 'notifications': []}
        mods = make_fake_sims4(record)
        mods['services'] = make_fake_services([sim], household)
        with patched_modules(mods):
            adapter = LiveGameAdapter()
            state = adapter.get_sim_state('2001')
            self.assertEqual(state['gender'], 'MALE')
            self.assertEqual(state['age'], 'YOUNGADULT')
            self.assertEqual(state['sim']['gender'], 'MALE')
            self.assertEqual(state['sim']['age'], 'YOUNGADULT')
            self.assertEqual(state['sim']['species'], 'HUMAN')
            self.assertEqual(state['sim']['household_name'], '小家庭')
            self.assertEqual(state['occult'], 'WEREWOLF')
            self.assertEqual(state['traits'], ['Creative'])
            self.assertIn('GenderOptions_AttractedToMale', state['traits_raw'])
            self.assertEqual(state['preferences']['attracted_to'], {'male': True, 'female': None})
            self.assertEqual(state['preferences']['orientation'], 'HOMOSEXUAL')
            self.assertEqual(state['preferences']['woohoo_interests'], {'male': None, 'female': True})
            self.assertEqual(state['preferences']['gender_options'], {'frame': 'masculine'})
            self.assertEqual(state['preferences']['wickedwhims_traits'], ['TURBODRIVER:WickedWhims_Trait_X'])
            self.assertEqual(state['preferences']['attraction']['turn_ons'], {'hair_color': ['black']})
            self.assertEqual([s['name'] for s in state['skills']], ['Charisma', 'HomestyleCooking'])
            self.assertEqual(state['skills'][0]['level'], 4)
            self.assertEqual(state['aspiration']['primary'], 'Aspiration_Adult_Creative')
            self.assertEqual(state['aspiration']['satisfaction_points'], 120)
            self.assertEqual(state['outfit']['category'], 'SITUATION')
            self.assertEqual(state['outfit']['index'], 0)
            self.assertEqual([p['part_id'] for p in state['outfit']['parts']], [101, 202])
            self.assertEqual([p['name'] for p in state['outfit']['parts']], [None, None])
            # Shipping builds: get_cas_part_name(pid) just returns str(pid) because
            # the namemap lookup is debug-gated; that must not leak out as a name.
            sims_pkg = types.ModuleType('sims')
            sims_pkg.__path__ = []
            outfits_pkg = types.ModuleType('sims.outfits')
            outfits_pkg.__path__ = []
            outfit_utils = types.ModuleType('sims.outfits.outfit_utils')
            outfit_utils.get_cas_part_name = lambda pid: ('TS4_Shirt' if pid == 202 else str(pid))
            with patched_modules({'sims': sims_pkg, 'sims.outfits': outfits_pkg,
                                  'sims.outfits.outfit_utils': outfit_utils}):
                names = [p['name'] for p in adapter.get_sim_state('2001')['outfit']['parts']]
            self.assertEqual(names, [None, 'TS4_Shirt'])
            self.assertEqual(state['appearance']['physique'], {'HEAVY': 0.4, 'LEAN': 0.6})
            self.assertEqual(state['appearance']['body_modifiers'], {'111': 0.25})
            self.assertEqual(state['appearance']['face_modifiers'], {'333': -0.5})
            self.assertEqual(state['appearance']['sculpts'], [1, 2])
            self.assertNotIn('height', state['appearance'])
            self.assertEqual(state['pregnancy'], {'pregnant': False})

            # 0x2000 female flag and adult age flag
            sim.gender = 8192
            sim.age = 32
            state = adapter.get_sim_state('2001')
            self.assertEqual(state['gender'], 'FEMALE')
            self.assertEqual(state['age'], 'ADULT')

            # Occult: current_occult_types flags win; HUMAN(1) alone is no occult,
            # and werewolf temperament traits must not be mistaken for the type.
            sim.current_occult_types = 1
            sim.trait_tracker = types.SimpleNamespace(
                equipped_traits=[type('Occult_NoOccult', (object,), {})])
            self.assertIsNone(adapter.get_sim_state('2001')['occult'])
            sim.current_occult_types = 32
            self.assertEqual(adapter.get_sim_state('2001')['occult'], 'WEREWOLF')
            sim.current_occult_types = 4
            sim.trait_tracker = types.SimpleNamespace(
                equipped_traits=[type('OccultWerewolf_Temperaments_Prideful', (object,), {})])
            self.assertEqual(adapter.get_sim_state('2001')['occult'], 'VAMPIRE')

    def test_not_ready_states(self):
        for kwargs in ({'zone_loaded': False}, {'zone_exists': False}):
            _sims, _household, _record, mods = self._world(**kwargs)
            with patched_modules(mods):
                adapter = LiveGameAdapter()
                self.assertFalse(adapter.health()['ready'], msg=str(kwargs))
                with self.assertRaises(BridgeError) as ctx:
                    adapter.list_sims()
                self.assertEqual(ctx.exception.http_status, 503)
                self.assertEqual(ctx.exception.code, ErrorCode.GAME_NOT_READY)
                with self.assertRaises(BridgeError) as ctx:
                    adapter.get_sim_state('1001')
                self.assertEqual(ctx.exception.http_status, 503)

    def test_survives_incomplete_sim(self):
        household = types.SimpleNamespace(id=77, funds=types.SimpleNamespace(money=1))
        bare = types.SimpleNamespace(sim_id=555, first_name='Bare')
        record = {'cheats': [], 'notifications': []}
        mods = make_fake_sims4(record)
        mods['services'] = make_fake_services([bare], household)
        with patched_modules(mods):
            adapter = LiveGameAdapter()
            sims = adapter.list_sims()
            self.assertEqual(len(sims), 1)
            self.assertEqual(sims[0]['sim_id'], '555')
            self.assertIsNone(sims[0]['position'])
            state = adapter.get_sim_state('555')
            self.assertEqual(state['needs'], [])
            self.assertEqual(state['buffs'], [])
            self.assertEqual(state['career'], [])
            # position is unknown, so objects are still listed but without a distance
            self.assertTrue(all(o['distance'] is None for o in state['nearby_objects']))

    def test_cheat_failure_is_reported(self):
        _sims, _household, record, mods = self.world = self._world()

        def broken_execute(command, output=None):
            raise RuntimeError('console exploded')

        mods['sims4.commands'].execute = broken_execute
        with patched_modules(mods):
            adapter = LiveGameAdapter()
            with self.assertRaises(BridgeError) as ctx:
                adapter.run_cheat('motherlode')
            self.assertEqual(ctx.exception.code, ErrorCode.CHEAT_FAILED)
            with self.assertRaises(BridgeError) as ctx:
                adapter.run_cheat('   ')
            self.assertEqual(ctx.exception.http_status, 400)

    def test_bridge_with_live_adapter_and_fake_game(self):
        """End to end: HTTP -> queue -> main thread -> LiveGameAdapter -> fake TS4."""
        _sims, _household, _record, mods = self._world()
        with patched_modules(mods):
            adapter = LiveGameAdapter()
            cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05, timeout_seconds=0.5)
            bridge = Bridge(adapter=adapter, config=cfg).start(install_alarm=False)
            stop = threading.Event()

            def ticker():
                while not stop.is_set():
                    bridge.tick()
                    time.sleep(0.01)

            t = threading.Thread(target=ticker, name='fake-game-main')
            t.daemon = True
            t.start()
            base = 'http://127.0.0.1:%d' % bridge.port
            try:
                deadline = time.time() + 3
                while time.time() < deadline:
                    _, h = http('GET', base + '/health')
                    if h['data']['game']['ticks'] > 0:
                        break
                    time.sleep(0.01)
                status, payload = http('GET', base + '/sims')
                self.assertEqual(status, 200)
                self.assertEqual(payload['data']['count'], 2)
                status, payload = http('GET', base + '/sim/1001/state')
                self.assertEqual(status, 200)
                self.assertEqual(payload['data']['funds']['money'], 25000)
                status, payload = http('POST', base + '/notify', {'text': 'hi'})
                self.assertEqual(status, 200)
            finally:
                stop.set()
                t.join(2)
                bridge.stop()


# ---------------------------------------------------------------------- build script
class TestTickHook(unittest.TestCase):
    """The game-thread pump must hook game_services.on_tick (works at load time)."""

    def test_game_services_on_tick_pumps_bridge(self):
        fake = types.ModuleType('game_services')
        calls = []

        def original(*args, **kwargs):
            calls.append(args)
            return 'orig'

        fake.on_tick = original
        sys.modules['game_services'] = fake
        adapter = RecordingAdapter(mock_server.MockGame(decay_per_second=0.0))
        cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.01)
        bridge = Bridge(adapter=adapter, config=cfg).start(install_alarm=True)
        try:
            self.assertIsNot(fake.on_tick, original)
            for _ in range(5):
                self.assertEqual(fake.on_tick('x'), 'orig')
                time.sleep(0.02)
            self.assertGreaterEqual(bridge.health()['game']['ticks'], 1)
            self.assertEqual(calls[0], ('x',))
            status, payload = http('GET', 'http://127.0.0.1:%d/health' % bridge.port)
            self.assertEqual(status, 200)
            self.assertFalse(payload['data']['game']['stalled'])
        finally:
            bridge.stop()
            sys.modules.pop('game_services', None)
        self.assertIs(fake.on_tick, original)


class TestBuild(unittest.TestCase):
    def test_py37_gate_passes_on_package(self):
        self.assertEqual(build_mod.check_py37(), [])

    def test_py37_gate_flags_newer_syntax(self):
        tmp = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmp, 'bad.py'), 'w', encoding='utf-8') as fh:
                fh.write('def f():\n    if (n := 1):\n        return n\n')
            problems = build_mod.check_py37(tmp)
            self.assertEqual(len(problems), 1)
            self.assertIn('bad.py', problems[0][0])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_build_and_import_from_archive(self):
        tmp = tempfile.mkdtemp()
        try:
            result = build_mod.build(out_dir=tmp, run_check=True)
            archive = result['archive']
            self.assertTrue(os.path.isfile(archive))
            with zipfile.ZipFile(archive) as zf:
                names = set(zf.namelist())
            expected = {'s4bridge/__init__.py', 's4bridge/bridge.py', 's4bridge/config.py',
                        's4bridge/dispatch.py', 's4bridge/game_api.py', 's4bridge/http_server.py',
                        's4bridge/commands.py', 's4bridge/protocol.py', 's4bridge/util.py'}
            self.assertTrue(expected.issubset(names), msg=sorted(names))
            self.assertFalse(any('__pycache__' in n for n in names))
            if build_mod.find_py37():
                # the game loads compiled modules: 3.7 bytecode must sit next to the sources
                expected_pyc = set(n[:-3] + '.pyc' for n in expected)
                self.assertTrue(expected_pyc.issubset(names), msg=sorted(names))
            info = result['info']
            with open(archive, 'rb') as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            self.assertEqual(info['sha256'], digest)
            self.assertEqual(info['version'], s4bridge.__version__)
            self.assertTrue(os.path.isfile(result['info_path']))

            code = ('import sys; sys.path.insert(0, %r); import s4bridge; '
                    'print("IMPORTED", s4bridge.__version__)' % archive)
            out = subprocess.check_output([sys.executable, '-c', code], stderr=subprocess.STDOUT)
            self.assertIn('IMPORTED %s' % s4bridge.__version__, out.decode('utf-8', 'replace'))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_imports_without_hashlib_like_the_game(self):
        # The game's embedded Python has no _hashlib; importing the bridge must
        # not drag in hashlib/ssl/sqlite3 (logging/tempfile/http.server would).
        code = (
            'import sys, importlib.abc\n'
            'BLOCK = {"hashlib", "ssl", "sqlite3", "_hashlib", "_ssl", "_sqlite3"}\n'
            'class Block(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, name, path=None, target=None):\n'
            '        if name.split(".")[0] in BLOCK:\n'
            '            raise ImportError("blocked: " + name)\n'
            'sys.meta_path.insert(0, Block())\n'
            'sys.path.insert(0, %r)\n'
            'import s4bridge, s4bridge.http_server, s4bridge.bridge, s4bridge.game_api\n'
            'print("OK", s4bridge.__version__)\n' % os.path.join(ROOT, 'in_game_mod')
        )
        out = subprocess.check_output([sys.executable, '-c', code], stderr=subprocess.STDOUT)
        self.assertIn('OK %s' % s4bridge.__version__, out.decode('utf-8', 'replace'))

    def test_install_into_temp_mods_dir(self):
        tmp = tempfile.mkdtemp()
        try:
            out_dir = os.path.join(tmp, 'dist')
            mods_dir = os.path.join(tmp, 'Mods')
            os.makedirs(mods_dir)
            result = build_mod.build(out_dir=out_dir, run_check=False)
            target = build_mod.install(result['archive'], mods_dir)
            self.assertTrue(os.path.isfile(target))
            self.assertEqual(os.path.basename(target), 's4bridge.ts4script')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
