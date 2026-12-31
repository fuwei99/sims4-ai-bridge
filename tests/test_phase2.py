#!/usr/bin/env python3
"""Phase 2 tests: objects / interact / cancel, live adapter interactions, s4cli + tuning_map.

Run:
    python tests/test_phase2.py -v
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
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import mock_server  # noqa: E402
import s4cli  # noqa: E402
import test_phase1 as p1  # noqa: E402
from s4bridge import config as s4config  # noqa: E402
from s4bridge.bridge import Bridge  # noqa: E402
from s4bridge.dispatch import BridgeError  # noqa: E402
from s4bridge.game_api import LiveGameAdapter  # noqa: E402
from s4bridge.protocol import ErrorCode  # noqa: E402

http = p1.http
FakeVector = p1.FakeVector


# ---------------------------------------------------------------------- fake TS4 for interactions
def make_aff(name, guid):
    return type(name, (object,), {'guid64': guid})


AFF_EAT = make_aff('fridge_CookAutonomously', 10001)
AFF_SLEEP = make_aff('bed_sleep', 10002)
AFF_TOILET = make_aff('toilet-use-sitting', 10003)
AFF_CHAT = make_aff('chat', 10004)
AFF_EAT_QUICK = make_aff('eat_quick_meal', 10005)


class FakeSimInstance(object):
    def __init__(self, sim_info, position):
        self.sim_info = sim_info
        self.id = 5000 + int(sim_info.sim_id)
        self.position = FakeVector(*position)
        self.level = 0
        self.is_sim = True
        self.is_terrain = False
        self.routing_surface = None
        self.queue = []
        self.si_state = []
        self.push_calls = []
        self.push_result = True
        self.potential = []
        self.potential_calls = []

    def push_super_affordance(self, affordance, target, context):
        self.push_calls.append((affordance, target, context))
        return self.push_result

    def potential_interactions(self, context):
        self.potential_calls.append(context)
        return list(self.potential)


class FakeObject(object):
    def __init__(self, obj_id, def_name, position, super_affordances=(), potential=()):
        self.id = obj_id
        self.definition = types.SimpleNamespace(id=obj_id * 100, name=def_name)
        self.position = FakeVector(*position)
        self.level = 0
        self.room = None
        self.is_sim = False
        self.is_terrain = False
        self.routing_surface = None
        self._super_affordances = list(super_affordances)
        self.potential = list(potential)
        self.potential_calls = []

    def is_on_active_lot(self):
        return True

    def potential_interactions(self, context):
        self.potential_calls.append(context)
        return list(self.potential)


class FakeInteraction(object):
    def __init__(self, iid, name, running=True, target=None):
        self.id = iid
        self.affordance = make_aff(name, 20000)
        self.target = target
        self.running = running
        self.is_running = running
        self.is_user_directed = True
        self.cancel_calls = []
        self.cancel_result = True
        self.queue_ref = None

    def cancel(self, *args):
        self.cancel_calls.append(args)
        if self.cancel_result and self.queue_ref is not None and self in self.queue_ref:
            self.queue_ref.remove(self)
        return self.cancel_result


def make_interaction_modules():
    """Build fake ``interactions.*`` / ``server.pick_info`` / ``sims4.resources`` modules."""
    ctx_mod = types.ModuleType('interactions.context')

    class InteractionContext(object):
        SOURCE_SCRIPT_WITH_USER_INTENT = 10

        def __init__(self, sim, source=None, priority=None, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    class QueueInsertStrategy(object):
        LAST = 0
        NEXT = 1
        FIRST = 2

    ctx_mod.InteractionContext = InteractionContext
    ctx_mod.QueueInsertStrategy = QueueInsertStrategy

    prio_mod = types.ModuleType('interactions.priority')

    class Priority(object):
        Low = 1
        High = 2
        Critical = 3

    prio_mod.Priority = Priority

    aop_mod = types.ModuleType('interactions.aop')

    class AffordanceObjectPair(object):
        default_test = True
        default_execute = True
        created = []

        def __init__(self, affordance, target, *args):
            self.affordance = affordance
            self.target = target
            self.args = args
            self.test_result = AffordanceObjectPair.default_test
            self.execute_result = AffordanceObjectPair.default_execute
            self.test_calls = []
            self.execute_calls = []
            AffordanceObjectPair.created.append(self)

        def test(self, context):
            self.test_calls.append(context)
            return self.test_result

        def test_and_execute(self, context):
            self.execute_calls.append(context)
            return self.execute_result

    aop_mod.AffordanceObjectPair = AffordanceObjectPair

    fin_mod = types.ModuleType('interactions.interaction_finisher')

    class FinishingType(object):
        USER_CANCEL = 7

    fin_mod.FinishingType = FinishingType

    interactions_pkg = types.ModuleType('interactions')
    interactions_pkg.__path__ = []
    interactions_pkg.context = ctx_mod
    interactions_pkg.priority = prio_mod
    interactions_pkg.aop = aop_mod
    interactions_pkg.interaction_finisher = fin_mod

    pick_mod = types.ModuleType('server.pick_info')

    class PickType(object):
        PICK_OBJECT = 1
        PICK_SIM = 2
        PICK_TERRAIN = 3

    class PickInfo(object):
        def __init__(self, pick_type=None, target=None, location=None, routing_surface=None):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface

    pick_mod.PickInfo = PickInfo
    pick_mod.PickType = PickType
    server_pkg = types.ModuleType('server')
    server_pkg.__path__ = []
    server_pkg.pick_info = pick_mod

    resources_mod = types.ModuleType('sims4.resources')

    class Types(object):
        INTERACTION = 'INTERACTION'

    resources_mod.Types = Types

    return {
        'interactions': interactions_pkg,
        'interactions.context': ctx_mod,
        'interactions.priority': prio_mod,
        'interactions.aop': aop_mod,
        'interactions.interaction_finisher': fin_mod,
        'server': server_pkg,
        'server.pick_info': pick_mod,
        'sims4.resources': resources_mod,
    }


class P2World(object):
    """A tiny fake Sims 4 world wired to the real LiveGameAdapter."""

    def __init__(self, instanced=True):
        self.record = {'cheats': [], 'notifications': []}
        household = types.SimpleNamespace(id=77, funds=types.SimpleNamespace(money=25000))
        needs = {'commodity_motive_hunger': 40.0}
        self.sim1_info = p1.make_sim_info(1001, '林小满', '', household, (4.0, 6.0, 0.0), needs=needs)
        self.sim2_info = p1.make_sim_info(1002, '陈阿野', '', household, (5.2, 7.4, 0.0), needs=needs)
        self.sim1 = FakeSimInstance(self.sim1_info, (4.0, 6.0, 0.0))
        self.sim2 = FakeSimInstance(self.sim2_info, (5.2, 7.4, 0.0))
        for info, inst in ((self.sim1_info, self.sim1), (self.sim2_info, self.sim2)):
            if instanced:
                info.sim_instance = inst
                info.get_sim_instance = lambda inst=inst: inst
            else:
                info.sim_instance = None
                info.get_sim_instance = lambda: None
        self.fridge = FakeObject(201, 'object_fridge', (4.5, 6.5), [AFF_EAT])
        self.bed = FakeObject(204, 'object_bed', (5.0, 8.0), [AFF_SLEEP])
        self.objects = [self.fridge, self.bed]
        self.affordances = {10001: AFF_EAT, 10002: AFF_SLEEP, 10003: AFF_TOILET,
                            10004: AFF_CHAT, 10005: AFF_EAT_QUICK}
        manager = types.SimpleNamespace(
            get=lambda guid: self.affordances.get(guid),
            types=dict((aff.__name__, aff) for aff in self.affordances.values()),
        )
        self.manager = manager
        mods = p1.make_fake_sims4(self.record)
        services = p1.make_fake_services([self.sim1_info, self.sim2_info], household)
        objects_by_id = {201: self.fridge, 204: self.bed, self.sim1.id: self.sim1, self.sim2.id: self.sim2}
        services.object_manager = lambda: types.SimpleNamespace(
            values=lambda: list(self.objects), get=lambda oid: objects_by_id.get(oid))
        info_by_id = {1001: self.sim1_info, 1002: self.sim2_info}
        sim_manager = types.SimpleNamespace(values=lambda: list(info_by_id.values()),
                                            get=lambda sid: info_by_id.get(sid))
        services.sim_info_manager = lambda: sim_manager
        services.client_manager = lambda: types.SimpleNamespace(
            get_first_client=lambda: types.SimpleNamespace(id=1))
        services.get_instance_manager = lambda kind: manager
        mods['services'] = services
        mods.update(make_interaction_modules())
        mods['sims4'].resources = mods['sims4.resources']
        self.mods = mods
        self.AOP = mods['interactions.aop'].AffordanceObjectPair

    @contextlib.contextmanager
    def adapter(self):
        with p1.patched_modules(self.mods):
            yield LiveGameAdapter()


# ---------------------------------------------------------------------- mock server tests
class TestMockPhase2(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()

    def test_objects_query_radius_limit(self):
        status, payload = http('GET', self.base + '/objects')
        self.assertEqual(status, 200)
        data = payload['data']
        self.assertEqual(data['count'], 6)
        self.assertEqual(data['total_matching'], 6)
        obj = data['objects'][0]
        self.assertEqual(set(obj), {'object_id', 'name', 'type', 'def_id', 'position', 'level',
                                    'room', 'distance', 'super_affordances'})
        self.assertIn('eat', obj['super_affordances'])

        _, payload = http('GET', self.base + '/objects?query=fridge')
        self.assertEqual([o['name'] for o in payload['data']['objects']], ['fridge'])

        _, payload = http('GET', self.base + '/objects?near_sim_id=1001&radius=2.5')
        names = [o['name'] for o in payload['data']['objects']]
        self.assertEqual(names, ['fridge', 'stove', 'computer', 'bed'])
        self.assertLessEqual(payload['data']['objects'][0]['distance'], 2.5)

        _, payload = http('GET', self.base + '/objects?limit=2')
        self.assertEqual(payload['data']['count'], 2)
        self.assertEqual(payload['data']['total_matching'], 6)

        status, payload = http('GET', self.base + '/objects?near_sim_id=nobody')
        self.assertEqual(status, 404)
        self.assertEqual(payload['error']['code'], 'sim_not_found')

    def test_interact_queue_semantics_and_cancel(self):
        status, payload = http('POST', self.base + '/sim/1001/interact', {'affordance': 'eat'})
        self.assertEqual(status, 200, payload)
        data = payload['data']
        self.assertTrue(data['queued'])
        self.assertEqual(data['affordance'], 'eat')
        self.assertEqual(data['target_id'], '201')
        self.assertEqual([q['name'] for q in data['queue']], ['eat'])
        self.assertTrue(data['queue'][0]['is_running'])

        _, payload = http('POST', self.base + '/sim/1001/interact',
                          {'action': 'chat', 'target_id': '1002', 'insert': 'last'})
        queue = payload['data']['queue']
        self.assertEqual([q['name'] for q in queue], ['eat', 'chat'])
        self.assertEqual(queue[0]['is_running'], True)
        self.assertEqual(queue[1]['is_running'], False)
        self.assertEqual(queue[1]['target'], '陈阿野')

        # insert=first puts the new action at the front of the queue, but the
        # already-running interaction keeps running until it finishes.
        _, payload = http('POST', self.base + '/sim/1001/interact',
                          {'name': 'sleep', 'target_id': 'bed', 'insert': 'first'})
        queue = payload['data']['queue']
        self.assertEqual([q['name'] for q in queue], ['sleep', 'eat', 'chat'])
        self.assertEqual([q['is_running'] for q in queue], [False, True, False])
        eat_id = queue[1]['id']

        # cancel one interaction; the running one is untouched
        status, payload = http('POST', self.base + '/sim/1001/cancel', {'interaction_id': eat_id})
        self.assertEqual(status, 200)
        self.assertEqual([c['name'] for c in payload['data']['cancelled']], ['eat'])
        self.assertEqual([q['name'] for q in payload['data']['queue']], ['sleep', 'chat'])
        # with the running interaction gone, the next queued one starts running
        self.assertEqual([q['is_running'] for q in payload['data']['queue']], [True, False])

        sleep_id = payload['data']['queue'][0]['id']
        _, payload = http('POST', self.base + '/sim/1001/cancel', {'interaction_id': sleep_id})
        self.assertEqual([c['name'] for c in payload['data']['cancelled']], ['sleep'])
        self.assertEqual([q['name'] for q in payload['data']['queue']], ['chat'])
        self.assertTrue(payload['data']['queue'][0]['is_running'])

        # cancel everything
        _, payload = http('POST', self.base + '/sim/1001/cancel', {})
        self.assertEqual([c['name'] for c in payload['data']['cancelled']], ['chat'])
        self.assertEqual(payload['data']['queue'], [])

        # state reflects the queue
        http('POST', self.base + '/sim/1001/interact', {'affordance': 'nap', 'target_id': '204'})
        _, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['interaction_queue'][0]['name'], 'nap')
        self.assertEqual(state['data']['sim']['current_interaction'], 'nap')

    def test_interact_and_cancel_errors(self):
        cases = [
            ('/sim/9999/interact', {'affordance': 'eat'}, 404, 'sim_not_found'),
            ('/sim/1001/interact', {'affordance': 'fly_to_moon'}, 404, 'affordance_not_found'),
            ('/sim/1001/interact', {'affordance': 'eat', 'target_id': 'no-such-thing'}, 404, 'target_not_found'),
            ('/sim/1001/interact', {}, 400, 'bad_request'),
            ('/sim/1001/interact', {'affordance': '  '}, 400, 'bad_request'),
            ('/sim/1001/interact', {'affordance': 'eat', 'priority': 'urgent'}, 400, 'bad_request'),
            ('/sim/1001/interact', {'affordance': 'eat', 'insert': 'middle'}, 400, 'bad_request'),
            ('/sim/1001/interact', {'affordance': 'eat', 'target_id': ['x']}, 400, 'bad_request'),
            ('/sim/9999/cancel', {}, 404, 'sim_not_found'),
            ('/sim/1001/cancel', {'interaction_id': 'nope'}, 404, 'interaction_not_found'),
            ('/sim/1001/cancel', {'interaction_id': True}, 400, 'bad_request'),
            ('/sim/1001/cancel', {'reason': 5}, 400, 'bad_request'),
        ]
        for path, body, status, code in cases:
            got_status, payload = http('POST', self.base + path, body)
            self.assertEqual(got_status, status, msg='%s %s' % (path, body))
            self.assertEqual(payload['error']['code'], code, msg='%s %s' % (path, body))

        status, payload = http('GET', self.base + '/sim/1001/interact')
        self.assertEqual(status, 405)
        self.assertIn('POST', payload['error']['details']['allow'])

        http('POST', self.base + '/mock/mode', {'ready': False})
        status, payload = http('GET', self.base + '/objects')
        self.assertEqual(status, 503)
        self.assertEqual(payload['error']['code'], 'game_not_ready')
        status, payload = http('POST', self.base + '/sim/1001/interact', {'affordance': 'eat'})
        self.assertEqual(status, 503)
        self.assertEqual(payload['error']['code'], 'game_not_ready')


# ---------------------------------------------------------------------- contract parity
class TestContractPhase2(unittest.TestCase):
    """Mock server and real bridge code must return the same shapes for the new endpoints."""

    def test_objects_interact_cancel_parity(self):
        game = mock_server.MockGame(decay_per_second=0.0)
        server = mock_server.build_server('127.0.0.1', 0, game=game, quiet=True)
        stop_mock = mock_server.start_in_thread(server)
        mock_base = 'http://127.0.0.1:%d' % server.server_address[1]

        adapter = p1.RecordingAdapter(mock_server.MockGame(decay_per_second=0.0))
        cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05, timeout_seconds=0.5)
        bridge = Bridge(adapter=adapter, config=cfg).start(install_alarm=False)
        stop_tick = threading.Event()

        def ticker():
            while not stop_tick.is_set():
                bridge.tick()
                time.sleep(0.01)

        t = threading.Thread(target=ticker, name='p2-parity-ticker')
        t.daemon = True
        t.start()
        real_base = 'http://127.0.0.1:%d' % bridge.port
        try:
            deadline = time.time() + 3
            while time.time() < deadline:
                _, h = http('GET', real_base + '/health')
                if h['data']['game']['ticks'] > 0:
                    break
                time.sleep(0.01)
            pairs = [
                ('GET', '/', None),
                ('GET', '/objects', None),
                ('GET', '/objects?query=bed', None),
                ('GET', '/objects?near_sim_id=1001&radius=3', None),
                ('POST', '/sim/1001/interact', {'affordance': 'eat'}),
                ('GET', '/sim/1001/state', None),
                ('POST', '/sim/1001/interact', {'name': 'chat', 'target_id': '1002', 'insert': 'last'}),
                ('POST', '/sim/1001/cancel', {'interaction_id': 'missing'}),
                ('POST', '/sim/1001/cancel', {}),
                ('POST', '/sim/1001/interact', {'affordance': 'nope'}),
            ]
            for method, path, body in pairs:
                s1, p1_ = http(method, mock_base + path, body)
                s2, p2_ = http(method, real_base + path, body)
                self.assertEqual(s1, s2, msg='%s %s' % (method, path))
                self.assertEqual(set(p1_), set(p2_), msg='envelope %s %s' % (method, path))
                if p1_.get('ok'):
                    self.assertEqual(set(p1_['data']), set(p2_['data']), msg='data %s %s' % (method, path))
                else:
                    self.assertEqual(set(p1_['error']), set(p2_['error']), msg='error %s %s' % (method, path))
                    self.assertEqual(p1_['error']['code'], p2_['error']['code'], msg='code %s %s' % (method, path))
            # queue item shape after an interaction
            http('POST', mock_base + '/sim/1001/interact', {'affordance': 'eat'})
            http('POST', real_base + '/sim/1001/interact', {'affordance': 'eat'})
            _, mock_state = http('GET', mock_base + '/sim/1001/state')
            _, real_state = http('GET', real_base + '/sim/1001/state')
            self.assertEqual(set(mock_state['data']['interaction_queue'][0]),
                             set(real_state['data']['interaction_queue'][0]))
            _, mock_objs = http('GET', mock_base + '/objects')
            _, real_objs = http('GET', real_base + '/objects')
            self.assertEqual(set(mock_objs['data']['objects'][0]), set(real_objs['data']['objects'][0]))
        finally:
            stop_tick.set()
            t.join(2)
            bridge.stop()
            stop_mock.set()
            server.shutdown()
            server.server_close()


# ---------------------------------------------------------------------- live adapter interactions
class TestLiveAdapterPhase2(unittest.TestCase):
    def setUp(self):
        self.world = P2World()

    def test_resolve_affordance_guid_exact_fuzzy(self):
        with self.world.adapter() as adapter:
            aff, how = adapter.resolve_affordance(10001)
            self.assertIs(aff, AFF_EAT)
            self.assertEqual(how, 'guid')
            aff, how = adapter.resolve_affordance('10002')
            self.assertIs(aff, AFF_SLEEP)
            self.assertEqual(how, 'guid')
            aff, how = adapter.resolve_affordance('toilet-use-sitting')
            self.assertIs(aff, AFF_TOILET)
            self.assertEqual(how, 'exact')
            aff, how = adapter.resolve_affordance('BED_SLEEP')
            self.assertIs(aff, AFF_SLEEP)
            self.assertEqual(how, 'exact_ci')
            aff, how = adapter.resolve_affordance('fridge')
            self.assertIs(aff, AFF_EAT)
            self.assertEqual(how, 'fuzzy')
            with self.assertRaises(BridgeError) as ctx:
                adapter.resolve_affordance('does_not_exist')
            self.assertEqual(ctx.exception.code, ErrorCode.AFFORDANCE_NOT_FOUND)
            self.assertEqual(ctx.exception.http_status, 404)
            with self.assertRaises(BridgeError) as ctx:
                adapter.resolve_affordance('   ')
            self.assertEqual(ctx.exception.http_status, 400)

    def test_push_via_push_super_affordance(self):
        with self.world.adapter() as adapter:
            result = adapter.push_interaction('1001', 'fridge_CookAutonomously', target_id='fridge',
                                              priority='critical', insert='last')
            self.assertTrue(result['queued'])
            self.assertEqual(result['via'], 'push_super_affordance')
            self.assertEqual(result['affordance'], 'fridge_CookAutonomously')
            self.assertEqual(result['affordance_id'], 10001)
            self.assertEqual(result['match'], 'exact')
            self.assertEqual(result['target_id'], 201)
            self.assertEqual(len(self.world.sim1.push_calls), 1)
            aff, target, ctx = self.world.sim1.push_calls[0]
            self.assertIs(aff, AFF_EAT)
            self.assertIs(target, self.world.fridge)
            self.assertEqual(ctx.sim, self.world.sim1)
            self.assertEqual(ctx.source, 10)
            self.assertEqual(ctx.priority, 3)
            self.assertEqual(ctx.insert_strategy, 0)  # LAST
            self.assertIsNotNone(ctx.pick)
            self.assertEqual(ctx.pick.target, self.world.fridge)
            self.assertEqual(ctx.pick.pick_type, 1)  # PICK_OBJECT

            # no target -> nearest object that offers the affordance (fridge), pick type PICK_OBJECT
            result = adapter.push_interaction('1001', 'fridge_CookAutonomously')
            aff, target, ctx = self.world.sim1.push_calls[-1]
            self.assertIs(target, self.world.fridge)
            self.assertEqual(result['target_id'], 201)
            self.assertEqual(ctx.pick.pick_type, 1)

            # target resolved by sim id -> pick type PICK_SIM
            result = adapter.push_interaction('1001', 'chat', target_id='1002')
            aff, target, ctx = self.world.sim1.push_calls[-1]
            self.assertIs(target, self.world.sim2)
            self.assertEqual(ctx.pick.pick_type, 2)
            self.assertEqual(result['target_id'], self.world.sim2.id)

            # a self/social affordance that no object offers falls back to the sim itself
            result = adapter.push_interaction('1001', 'chat')
            aff, target, ctx = self.world.sim1.push_calls[-1]
            self.assertIs(target, self.world.sim1)
            self.assertEqual(ctx.insert_strategy, 1)  # NEXT default
            self.assertEqual(ctx.priority, 2)  # HIGH default
            self.assertEqual(result['target_id'], self.world.sim1.id)

    def test_push_falls_back_to_aop_then_mixer(self):
        AOP = self.world.AOP
        with self.world.adapter() as adapter:
            # 1) push_super_affordance refuses, AOP test+execute succeeds
            self.world.sim1.push_result = False
            AOP.default_test = True
            AOP.default_execute = True
            result = adapter.push_interaction('1001', 'fridge_CookAutonomously', target_id='201')
            self.assertEqual(result['via'], 'aop.test_and_execute')
            self.assertEqual(len(AOP.created), 1)
            self.assertTrue(AOP.created[0].test_calls)
            self.assertTrue(AOP.created[0].execute_calls)

            # 2) AOP test fails -> mixer enumeration on the target finds the affordance
            AOP.created[:] = []
            AOP.default_test = False
            mixer_aop = AOP(AFF_EAT_QUICK, self.world.fridge)
            mixer_aop.execute_result = True
            self.world.fridge.potential = [mixer_aop]
            result = adapter.push_interaction('1001', 'eat', target_id='201')
            self.assertEqual(result['via'], 'mixer_aop')
            self.assertTrue(self.world.fridge.potential_calls)
            self.assertTrue(mixer_aop.execute_calls)
            AOP.default_test = True

    def test_push_refused_reports_reasons(self):
        AOP = self.world.AOP
        with self.world.adapter() as adapter:
            self.world.sim1.push_result = False
            AOP.default_test = False
            AOP.default_execute = False
            try:
                with self.assertRaises(BridgeError) as ctx:
                    adapter.push_interaction('1001', 'eat', target_id='201')
                exc = ctx.exception
                self.assertEqual(exc.code, ErrorCode.INTERACT_FAILED)
                self.assertEqual(exc.http_status, 422)
                self.assertEqual(exc.details['affordance'], 'eat_quick_meal')
                self.assertTrue(exc.details['reasons'])
                self.assertTrue(any('push_super_affordance' in r for r in exc.details['reasons']))
            finally:
                AOP.default_test = True
                AOP.default_execute = True

    def test_push_validation_and_errors(self):
        with self.world.adapter() as adapter:
            for kwargs in ({'priority': 'urgent'}, {'insert': 'middle'}):
                with self.assertRaises(BridgeError) as ctx:
                    adapter.push_interaction('1001', 'eat', **kwargs)
                self.assertEqual(ctx.exception.http_status, 400)

            with self.assertRaises(BridgeError) as ctx:
                adapter.push_interaction('9999', 'eat')
            self.assertEqual(ctx.exception.code, ErrorCode.SIM_NOT_FOUND)

            with self.assertRaises(BridgeError) as ctx:
                adapter.push_interaction('1001', 'eat', target_id='9999')
            self.assertEqual(ctx.exception.code, ErrorCode.TARGET_NOT_FOUND)

            with self.assertRaises(BridgeError) as ctx:
                adapter.push_interaction('1001', 'no_such_affordance')
            self.assertEqual(ctx.exception.code, ErrorCode.AFFORDANCE_NOT_FOUND)

        uninstanced = P2World(instanced=False)
        with uninstanced.adapter() as adapter:
            with self.assertRaises(BridgeError) as ctx:
                adapter.push_interaction('1001', 'eat')
            self.assertEqual(ctx.exception.code, ErrorCode.SIM_NOT_INSTANCED)
            self.assertEqual(ctx.exception.http_status, 409)
            with self.assertRaises(BridgeError) as ctx:
                adapter.cancel_queue('1001')
            self.assertEqual(ctx.exception.code, ErrorCode.SIM_NOT_INSTANCED)

    def test_cancel_queue(self):
        with self.world.adapter() as adapter:
            first = FakeInteraction('ix-1', 'eat_quick_meal', running=True, target=self.world.fridge)
            second = FakeInteraction('ix-2', 'chat_friendly', running=False, target=self.world.sim2)
            third = FakeInteraction('ix-3', 'bed_sleep', running=False, target=self.world.bed)
            self.world.sim1.queue = [first, second, third]
            for item in (first, second, third):
                item.queue_ref = self.world.sim1.queue

            result = adapter.cancel_queue('1001', interaction_id='ix-2', reason='agent override')
            self.assertEqual([c['id'] for c in result['cancelled']], ['ix-2'])
            self.assertEqual(first.cancel_calls, [])
            self.assertEqual(second.cancel_calls, [(7, 'agent override')])
            self.assertEqual(third.cancel_calls, [])
            self.assertEqual([q['id'] for q in result['queue']], ['ix-1', 'ix-3'])

            with self.assertRaises(BridgeError) as ctx:
                adapter.cancel_queue('1001', interaction_id='ix-404')
            self.assertEqual(ctx.exception.code, ErrorCode.INTERACTION_NOT_FOUND)
            self.assertEqual(ctx.exception.http_status, 404)

            result = adapter.cancel_queue('1001')
            self.assertEqual([c['id'] for c in result['cancelled']], ['ix-1', 'ix-3'])
            self.assertEqual(first.cancel_calls, [(7, 's4bridge cancel')])
            self.assertEqual(third.cancel_calls, [(7, 's4bridge cancel')])
            self.assertEqual(result['queue'], [])

            # an interaction that refuses to cancel is not reported as cancelled
            stubborn = FakeInteraction('ix-4', 'nap', running=True)
            stubborn.cancel_result = False
            self.world.sim1.queue = [stubborn]
            with self.assertRaises(BridgeError) as ctx:
                adapter.cancel_queue('1001', interaction_id='ix-4')
            self.assertEqual(ctx.exception.code, ErrorCode.INTERACTION_NOT_FOUND)


# ---------------------------------------------------------------------- CLI tests
class CliCase(unittest.TestCase):
    def setUp(self):
        self.game = mock_server.MockGame(decay_per_second=0.0)
        self.server = mock_server.build_server('127.0.0.1', 0, game=self.game, quiet=True)
        self.stop = mock_server.start_in_thread(self.server)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.tmp = tempfile.mkdtemp(prefix='s4-cli-')
        self._env_backup = {}
        os.environ['S4BRIDGE_NO_LOG'] = '1'
        os.environ['S4BRIDGE_YIELD_FILE'] = os.path.join(self.tmp, 'yield.json')
        os.environ.pop('S4_ACTIVE_SIM', None)
        os.environ.pop('S4BRIDGE_URL', None)
        os.environ.pop('S4BRIDGE_TOKEN', None)

    def tearDown(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for key in ('S4BRIDGE_NO_LOG', 'S4_ACTIVE_SIM', 'S4BRIDGE_URL', 'S4BRIDGE_TOKEN',
                    'S4BRIDGE_YIELD_FILE', 'S4BRIDGE_YIELD_SECONDS'):
            os.environ.pop(key, None)

    def run_cli(self, argv, env=None):
        saved = {}
        for key, value in (env or {}).items():
            saved[key] = os.environ.get(key)
            os.environ[key] = value
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = s4cli.main(list(argv))
        finally:
            for key, old in saved.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old
        return code, out.getvalue(), err.getvalue()


class TestCliPhase2(CliCase):
    def test_health_sims_state(self):
        code, out, _ = self.run_cli(['--base-url', self.base, 'health'])
        self.assertEqual(code, 0)
        self.assertIn('ready=True', out)

        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'sims'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['data']['count'], 3)
        self.assertEqual(payload['data']['sims'][0]['name'], '林小满')

        code, out, _ = self.run_cli(['--base-url', self.base, 'state', '1001'])
        self.assertEqual(code, 0)
        self.assertIn('林小满', out)
        self.assertIn('hunger', out)
        self.assertIn('fridge', out)

        code, out, err = self.run_cli(['--base-url', self.base, 'state', 'nobody'])
        self.assertEqual(code, 1)
        self.assertIn('sim_not_found', err)

        # default sim from environment
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'state'], env={'S4_ACTIVE_SIM': '1002'})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['data']['sim']['name'], '陈阿野')

        # no sim anywhere -> usage error (exit 2)
        code, _out, err = self.run_cli(['--base-url', self.base, 'state'])
        self.assertEqual(code, 2)
        self.assertIn('S4_ACTIVE_SIM', err)

    def test_objects(self):
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'objects', 'fridge'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual([o['name'] for o in data['objects']], ['fridge'])

        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'objects',
                                     '--near', '1001', '--radius', '2.5'])
        self.assertEqual(code, 0)
        names = [o['name'] for o in json.loads(out)['data']['objects']]
        self.assertEqual(names, ['fridge', 'stove', 'computer', 'bed'])

        code, out, _ = self.run_cli(['--base-url', self.base, 'objects'])
        self.assertEqual(code, 0)
        self.assertIn('affordances', out)

    def test_do_uses_tuning_map_and_fallbacks(self):
        # eat -> map affordances are not known to the mock, so the CLI walks the fallback chain
        # and finally lands on "eat" which the mock fridge offers.
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'eat'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual(data['affordance'], 'eat')
        self.assertEqual(data['target_id'], '201')
        self.assertEqual(data['action'], 'eat')
        self.assertEqual([t['affordance'] for t in data['tried']],
                         ['fridge_CookAutonomously', 'fridge_CookAutonomously_Vegetarian',
                          'fridge_QuickMeal', 'eat_quick_meal', 'eat'])
        self.assertTrue(all(not t['ok'] for t in data['tried'][:-1]))
        self.assertTrue(data['tried'][-1]['ok'])

        # --no-fallback stops at the first affordance_not_found
        code, out, err = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'eat', '--no-fallback'])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload['error']['code'], 'affordance_not_found')
        self.assertEqual(payload['error']['details']['tried'],
                         [{'affordance': 'fridge_CookAutonomously', 'ok': False, 'code': 'affordance_not_found'}])

        # explicit target sim
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'chat', '1002'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual(data['affordance'], 'chat')
        self.assertEqual(data['target_id'], '1002')

        # action + target with the sim coming from S4_ACTIVE_SIM
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'do', 'sleep', 'bed'],
                                    env={'S4_ACTIVE_SIM': '1001'})
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual(data['target_id'], '204')
        self.assertIn(data['affordance'], ('nap', 'sleep'))

        # single action token with --sim: default target from tuning_map (bed)
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', '--sim', '1001', 'do', 'sleep'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual(data['target_id'], '204')
        self.assertIn('nap', [q['name'] for q in data['queue']])

        # alias resolution
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', '吃饭'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['data']['action'], 'eat')

        # unknown action is sent verbatim and reported as affordance_not_found
        code, out, err = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'fly_to_moon'])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload['error']['code'], 'affordance_not_found')
        self.assertEqual(len(payload['error']['details']['tried']), 1)

        # dry run does not touch the queue
        http('POST', self.base + '/sim/1001/cancel', {})
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'do', '1001', 'eat', '--dry-run'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertTrue(data['dry_run'])
        self.assertEqual(data['attempts'][0], 'fridge_CookAutonomously')
        _, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['interaction_queue'], [])

    def test_cancel_cheat_say_actions(self):
        self.run_cli(['--base-url', self.base, '--json', 'do', '1002', 'chat', '1001'])
        code, out, _ = self.run_cli(['--base-url', self.base, '--json', 'cancel', '1002'])
        self.assertEqual(code, 0)
        data = json.loads(out)['data']
        self.assertEqual(set(c['name'] for c in data['cancelled']), {'use_computer', 'chat'})
        self.assertEqual(data['queue'], [])

        code, out, _ = self.run_cli(['--base-url', self.base, 'cheat', 'motherlode'])
        self.assertEqual(code, 0)
        self.assertIn('accepted=True', out)
        _, state = http('GET', self.base + '/sim/1001/state')
        self.assertEqual(state['data']['funds']['money'], 75000)

        code, out, _ = self.run_cli(['--base-url', self.base, 'say', '1001', '今晚吃火锅'])
        self.assertEqual(code, 0)
        self.assertIn('said as 林小满', out)
        _, notes = http('GET', self.base + '/mock/notifications')
        self.assertEqual(notes['data']['notifications'][-1]['text'], '今晚吃火锅')

        code, out, _ = self.run_cli(['--base-url', self.base, 'actions'])
        self.assertEqual(code, 0)
        self.assertIn('fridge_CookAutonomously', out)
        self.assertIn('吃饭', out)

    def test_connection_error_and_token(self):
        code, _out, err = self.run_cli(['--base-url', 'http://127.0.0.1:1', 'health', '--timeout', '1'])
        self.assertEqual(code, 2)
        self.assertIn('cannot reach the bridge', err)

        # real bridge with a token: without token -> unauthorized, with token -> ok
        adapter = p1.RecordingAdapter(mock_server.MockGame(decay_per_second=0.0))
        cfg = s4config.Config(host='127.0.0.1', port=0, tick_seconds=0.05, timeout_seconds=0.5, token='s3cret')
        bridge = Bridge(adapter=adapter, config=cfg).start(install_alarm=False)
        stop = threading.Event()

        def ticker():
            while not stop.is_set():
                bridge.tick()
                time.sleep(0.01)

        t = threading.Thread(target=ticker)
        t.daemon = True
        t.start()
        url = 'http://127.0.0.1:%d' % bridge.port
        try:
            code, out, err = self.run_cli(['--base-url', url, '--json', 'sims'])
            self.assertEqual(code, 1)
            self.assertIn('unauthorized', out + err)
            code, out, _ = self.run_cli(['--base-url', url, '--json', 'sims'], env={'S4BRIDGE_TOKEN': 's3cret'})
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)['data']['count'], 3)
            code, out, _ = self.run_cli(['--base-url', url, '--token', 's3cret', '--json', 'sims'])
            self.assertEqual(code, 0)
        finally:
            stop.set()
            t.join(2)
            bridge.stop()

    def test_tuning_map_file(self):
        tuning_map = s4cli.load_tuning_map()
        actions = tuning_map['actions']
        for required in ('eat', 'sleep', 'toilet', 'shower', 'chat', 'flirt'):
            self.assertIn(required, actions)
        seen_aliases = {}
        for name, entry in actions.items():
            self.assertTrue(entry.get('affordance'), msg=name)
            self.assertIsInstance(entry.get('aliases', []), list, msg=name)
            for alias in [name] + list(entry.get('aliases') or []):
                low = alias.lower()
                self.assertNotIn(low, seen_aliases, msg='alias %r in both %s and %s' % (alias, name, seen_aliases.get(low)))
                seen_aliases[low] = name
        canonical, entry, attempts = s4cli.resolve_action(tuning_map, '吃饭')
        self.assertEqual(canonical, 'eat')
        self.assertEqual(attempts[0], 'fridge_CookAutonomously')
        self.assertEqual(len(attempts), len(set(attempts)))
        canonical, entry, attempts = s4cli.resolve_action(tuning_map, 'never_heard_of_it')
        self.assertEqual(canonical, 'never_heard_of_it')
        self.assertEqual(attempts, ['never_heard_of_it'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
