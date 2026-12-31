#!/usr/bin/env python3
"""Mock implementation of the s4bridge HTTP contract.

Lets you exercise curl / CLI / autopilot / MCP code without launching the game.
It is deliberately an independent implementation of the same contract that
``in_game_mod/s4bridge`` exposes (see docs/API.md), so contract drift shows up
in tests.

Run:
    python mock/mock_server.py --port 8765
    python mock/mock_server.py --port 8765 --not-ready     # simulate main menu
    python mock/mock_server.py --port 8765 --decay 0.0     # frozen needs

Mock-only debug endpoints (not part of the game contract):
    GET  /mock/notifications   -> everything passed to POST /notify
    POST /mock/mode            -> {"ready": false} toggles readiness
"""

import argparse
import json
import math
import re
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, unquote, urlparse

SERVICE_NAME = 's4bridge'
VERSION = '0.1.0-mock'
API_VERSION = 1

NEED_ORDER = [
    ('statistic_need_hunger', 'hunger', 0.40),
    ('statistic_need_bladder', 'bladder', 0.30),
    ('statistic_need_hygiene', 'hygiene', 0.25),
    ('statistic_need_energy', 'energy', 0.20),
    ('statistic_need_social', 'social', 0.30),
    ('statistic_need_fun', 'fun', 0.35),
]


def ok(data):
    return {'ok': True, 'data': data, 'error': None}


def error(code, message, details=None):
    err = {'code': code, 'message': message}
    if details is not None:
        err['details'] = details
    return {'ok': False, 'data': None, 'error': err}


class MockError(Exception):
    def __init__(self, code, message, status=400, details=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


def _distance(a, b):
    if a is None or b is None:
        return None
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    dz = a[2] - b[2]
    return round(math.sqrt(dx * dx + dy * dy + dz * dz), 3)


def _coerce_float(raw, default, minimum, maximum):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:
        return default
    return max(minimum, min(maximum, value))


def _coerce_int(raw, default, minimum, maximum):
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


class MockGame(object):
    """In-memory pretend game world with the same read/write surface as the bridge."""

    TICK_SECONDS = 0.25

    def __init__(self, ready=True, decay_per_second=0.2):
        self.lock = threading.RLock()
        self.host = '127.0.0.1'
        self.port = 8765
        self.ready = bool(ready)
        self.decay_per_second = float(decay_per_second)
        self.started_at = time.time()
        self.ticks = 0
        self.last_tick_at = None
        self.testing_cheats = False
        self.notifications = []
        self.cheat_log = []
        self.zone_id = 9001
        self.lot_id = 4001
        self.dialog_settings = {'auto': 'calls', 'calls_as_popups': True, 'delay': 0.8}
        self.dialog_stats = {'shown': 0, 'auto_answered': 0, 'manual_answered': 0, 'closed': 0, 'errors': 0}
        self.dialog_events = []
        self.dialogs = {
            7001: {
                'dialog_id': 7001, 'type': 'UiDialogPhoneCall', 'phone_call': True,
                'title': {'hash': 1234567},
                'text': {'hash': 2345678, 'tokens': [{'sim_id': 1002, 'name': '陈阿野'}]},
                'owner_sim_id': 1002, 'owner': '陈阿野',
                'responses': [
                    {'response_id': 1, 'text': {'hash': 3456789}, 'ui_request': 'DIALOG_RESPONSE_ACCEPT'},
                    {'response_id': 2, 'text': {'hash': 4567890}, 'ui_request': 'DIALOG_RESPONSE_DECLINE'},
                ],
                'is_picker': False, 'text_input': False,
            },
            7002: {
                'dialog_id': 7002, 'type': 'UiDialogNotification', 'phone_call': False,
                'title': {'hash': 5678901}, 'text': {'hash': 6789012},
                'responses': [
                    {'response_id': 1, 'text': {'hash': 7890123}, 'ui_request': 'DIALOG_RESPONSE_OK'},
                ],
                'is_picker': False, 'text_input': False,
            },
        }
        self.objects = [
            {'object_id': '201', 'name': 'fridge', 'type': 'Fridge', 'def_id': 13000,
             'position': [4.5, 6.5, 0.0], 'level': 0, 'room': 1,
             'super_affordances': ['eat', 'grab_quick_meal', 'cook_meal']},
            {'object_id': '202', 'name': 'toilet', 'type': 'Toilet', 'def_id': 13100,
             'position': [2.0, 2.0, 0.0], 'level': 0, 'room': 2,
             'super_affordances': ['use_toilet', 'flush']},
            {'object_id': '203', 'name': 'shower', 'type': 'Shower', 'def_id': 13200,
             'position': [2.5, 2.0, 0.0], 'level': 0, 'room': 2,
             'super_affordances': ['take_shower', 'take_quick_shower']},
            {'object_id': '204', 'name': 'bed', 'type': 'Bed', 'def_id': 13300,
             'position': [5.0, 8.0, 0.0], 'level': 0, 'room': 3,
             'super_affordances': ['sleep', 'nap', 'relax']},
            {'object_id': '205', 'name': 'computer', 'type': 'Computer', 'def_id': 13400,
             'position': [6.0, 6.0, 0.0], 'level': 0, 'room': 1,
             'super_affordances': ['use_computer', 'play_game', 'browse_web']},
            {'object_id': '206', 'name': 'stove', 'type': 'Stove', 'def_id': 13500,
             'position': [4.0, 7.0, 0.0], 'level': 0, 'room': 1,
             'super_affordances': ['cook_meal', 'grab_quick_meal']},
        ]
        # interactions a sim can always push on itself / another sim
        self.sim_affordances = ['nap', 'chat', 'talk', 'joke', 'hug', 'kiss', 'compliment']
        self._action_seq = 0
        self._build_world()

    # ------------------------------------------------------------------ world
    def _build_world(self):
        self.sims = {}
        self.sims['1001'] = {
            'sim_id': '1001', 'first_name': '林小满', 'last_name': '',
            'is_household': True, 'is_selectable': True, 'household_id': 'h-1',
            'position': [4.0, 6.0, 0.0], 'level': 0, 'age': 'ADULT', 'gender': 'FEMALE',
            'traits': ['Creative', 'Foodie', 'Cheerful'],
            'relationships': [
                {'sim_id': '1002', 'name': '陈阿野', 'friendship': 62.0, 'romance': 10.0, 'is_household': True},
                {'sim_id': '1003', 'name': '王阿姨', 'friendship': 25.0, 'romance': 0.0, 'is_household': False},
            ],
            'needs': {'hunger': 62.0, 'bladder': 81.0, 'hygiene': 55.0,
                      'energy': 70.0, 'social': 48.0, 'fun': 66.0},
            'buffs': [{'id': 'buff_happy', 'name': 'happy', 'time_left': 120.0, 'count': 1}],
            'mood': {'id': 'mood_happy', 'name': 'happy'},
            'funds': {'household_id': 'h-1', 'money': 25000},
            'interaction_queue': [],
            'career': [{'name': 'tech_guru', 'level': 3, 'level_name': 'level_3', 'at_work': False}],
        }
        self.sims['1002'] = {
            'sim_id': '1002', 'first_name': '陈阿野', 'last_name': '',
            'is_household': True, 'is_selectable': True, 'household_id': 'h-1',
            'position': [5.2, 7.4, 0.0], 'level': 0, 'age': 'YOUNGADULT', 'gender': 'MALE',
            'traits': ['Lazy', 'Bookworm'],
            'relationships': [
                {'sim_id': '1001', 'name': '林小满', 'friendship': 62.0, 'romance': 10.0, 'is_household': True},
            ],
            'needs': {'hunger': 40.0, 'bladder': 90.0, 'hygiene': 72.0,
                      'energy': 35.0, 'social': 60.0, 'fun': 52.0},
            'buffs': [{'id': 'buff_tired', 'name': 'tired', 'time_left': 60.0, 'count': 1}],
            'mood': {'id': 'mood_tense', 'name': 'tense'},
            'funds': {'household_id': 'h-1', 'money': 25000},
            'interaction_queue': [
                {'id': 'interaction_use_computer', 'name': 'use_computer', 'target': 'Computer',
                 'target_id': '205', 'is_running': True, 'user_directed': False},
            ],
            'career': [{'name': 'writer', 'level': 1, 'level_name': 'level_1', 'at_work': False}],
        }
        self.sims['1003'] = {
            'sim_id': '1003', 'first_name': '王阿姨', 'last_name': '',
            'is_household': False, 'is_selectable': False, 'household_id': 'h-9',
            'position': [7.0, 3.0, 0.0], 'level': 0, 'age': 'ELDER', 'gender': 'FEMALE',
            'traits': ['Neat', 'Outgoing'],
            'relationships': [
                {'sim_id': '1001', 'name': '林小满', 'friendship': 25.0, 'romance': 0.0, 'is_household': False},
            ],
            'needs': {'hunger': 80.0, 'bladder': 85.0, 'hygiene': 88.0,
                      'energy': 75.0, 'social': 82.0, 'fun': 70.0},
            'buffs': [],
            'mood': {'id': 'mood_fine', 'name': 'fine'},
            'funds': {'household_id': 'h-9', 'money': 8000},
            'interaction_queue': [],
            'career': [],
        }

    # ------------------------------------------------------------------ clock
    def tick(self):
        now = time.time()
        with self.lock:
            self.ticks += 1
            if self.last_tick_at is not None and self.decay_per_second > 0:
                dt = min(now - self.last_tick_at, 5.0)
                for sim in self.sims.values():
                    for _stat_id, name, rate in NEED_ORDER:
                        value = sim['needs'].get(name)
                        if value is None:
                            continue
                        sim['needs'][name] = round(max(0.0, value - rate * self.decay_per_second * dt), 2)
            self.last_tick_at = now

    # ------------------------------------------------------------------ health
    def health(self):
        """Same flat shape as LiveGameAdapter.health() (adapter contract)."""
        with self.lock:
            return {
                'ready': self.ready,
                'zone_id': self.zone_id if self.ready else None,
                'lot_id': self.lot_id if self.ready else None,
                'sim_count': len(self.sims) if self.ready else 0,
            }

    def _require_ready(self):
        if not self.ready:
            raise MockError('game_not_ready', 'the game is not in a loaded zone (main menu or loading screen)', 503)

    # ------------------------------------------------------------------ reads
    def _summary(self, sim):
        running = None
        for item in sim['interaction_queue']:
            if item.get('is_running'):
                running = item.get('name')
                break
        return {
            'sim_id': sim['sim_id'],
            'name': ('%s %s' % (sim['first_name'], sim['last_name'])).strip(),
            'first_name': sim['first_name'],
            'last_name': sim['last_name'],
            'gender': sim.get('gender'),
            'age': sim.get('age'),
            'species': sim.get('species', 'HUMAN'),
            'occult': sim.get('occult'),
            'household_name': sim.get('household_name'),
            'is_household': sim['is_household'],
            'is_selectable': sim['is_selectable'],
            'household_id': sim['household_id'],
            'position': list(sim['position']),
            'level': sim['level'],
            'current_interaction': running,
        }

    def list_sims(self):
        with self.lock:
            self._require_ready()
            sims = [self._summary(sim) for sim in self.sims.values()]
        sims.sort(key=lambda item: (not item.get('is_household'), item.get('name') or ''))
        return sims

    def _find(self, key):
        key = str(key).strip()
        for sim in self.sims.values():
            if sim['sim_id'] == key:
                return sim
        for sim in self.sims.values():
            full = ('%s %s' % (sim['first_name'], sim['last_name'])).strip()
            if full.lower() == key.lower():
                return sim
        return None

    def get_sim_state(self, sim_id):
        with self.lock:
            self._require_ready()
            sim = self._find(sim_id)
            if sim is None:
                raise MockError('sim_not_found', 'no sim with id or name %r in the current zone' % (sim_id,), 404)
            origin = sim['position']
            needs = []
            for stat_id, name, _rate in NEED_ORDER:
                value = sim['needs'].get(name, 0.0)
                needs.append({
                    'id': stat_id,
                    'name': name,
                    'value': round(value, 2),
                    'max': 100.0,
                    'percent': round(max(0.0, min(100.0, value)), 1),
                })
            nearby_objects = []
            for obj in self.objects:
                nearby_objects.append({
                    'object_id': obj['object_id'],
                    'name': obj['name'],
                    'position': list(obj['position']),
                    'distance': _distance(origin, obj['position']),
                })
            nearby_objects.sort(key=lambda item: (item['distance'] is None, item['distance'] or 0.0))
            nearby_sims = []
            for other in self.sims.values():
                if other['sim_id'] == sim['sim_id']:
                    continue
                dist = _distance(origin, other['position'])
                if dist is None or dist > 15.0:
                    continue
                scores = {}
                for relation in sim.get('relationships') or []:
                    if relation['sim_id'] == other['sim_id']:
                        scores = relation
                        break
                nearby_sims.append({
                    'sim_id': other['sim_id'],
                    'name': ('%s %s' % (other['first_name'], other['last_name'])).strip(),
                    'distance': dist,
                    'friendship': scores.get('friendship'),
                    'romance': scores.get('romance'),
                })
            nearby_sims.sort(key=lambda item: item['distance'])
            return {
                'sim': self._summary(sim),
                'needs': needs,
                'buffs': [dict(b) for b in sim['buffs']],
                'mood': dict(sim['mood']),
                'funds': dict(sim['funds']),
                'interaction_queue': [dict(i) for i in sim['interaction_queue']],
                'career': [dict(c) for c in sim['career']],
                'traits': list(sim['traits']),
                'traits_raw': list(sim.get('traits_raw') or sim['traits']),
                'relationships': [dict(r) for r in sim.get('relationships') or []],
                'nearby_objects': nearby_objects[:30],
                'nearby_sims': nearby_sims[:20],
                'age': sim['age'],
                'gender': sim['gender'],
                'species': sim.get('species', 'HUMAN'),
                'occult': sim.get('occult'),
                'aspiration': dict(sim.get('aspiration') or {'primary': None, 'satisfaction_points': None}),
                'skills': [dict(s) for s in sim.get('skills') or []],
                'preferences': dict(sim.get('preferences') or {
                    'orientation': None,
                    'attracted_to': {'male': None, 'female': None},
                    'woohoo_interests': {'male': None, 'female': None},
                    'exploring_sexuality': None,
                    'gender_options': {},
                    'wickedwhims_traits': [],
                    'attraction': {'turn_ons': {}, 'turn_offs': {}},
                    'orientation_traits': [],
                }),
                'outfit': dict(sim.get('outfit') or {'category': None, 'index': None, 'parts': []}),
                'appearance': dict(sim.get('appearance') or {}),
                'pregnancy': sim.get('pregnancy'),
                'zone_id': self.zone_id,
                'timestamp': round(time.time(), 3),
            }

    # ------------------------------------------------------------------ objects
    def _object_entry(self, obj, origin=None, with_affordances=True):
        entry = {
            'object_id': obj['object_id'],
            'name': obj['name'],
            'type': obj['type'],
            'def_id': obj['def_id'],
            'position': list(obj['position']),
            'level': obj['level'],
            'room': obj['room'],
            'distance': _distance(origin, obj['position']),
        }
        if with_affordances:
            entry['super_affordances'] = list(obj.get('super_affordances') or [])
        return entry

    def list_objects(self, query=None, near_sim_id=None, radius=10.0, limit=80):
        with self.lock:
            self._require_ready()
            center = None
            if near_sim_id not in (None, ''):
                near = self._find(near_sim_id)
                if near is None:
                    raise MockError('sim_not_found',
                                    'no sim with id or name %r in the current zone' % (near_sim_id,), 404)
                center = near['position']
            try:
                radius_f = float(radius)
            except (TypeError, ValueError):
                radius_f = 10.0
            try:
                limit_i = max(1, int(limit))
            except (TypeError, ValueError):
                limit_i = 80
            q = str(query).lower() if query else None
            out = []
            total = 0
            for obj in self.objects:
                if q and q not in obj['name'].lower() and q not in obj['type'].lower():
                    continue
                entry = self._object_entry(obj, origin=center)
                if center is not None and entry['distance'] is not None and entry['distance'] > radius_f:
                    continue
                total += 1
                if len(out) < limit_i:
                    out.append(entry)
            if center is not None:
                out.sort(key=lambda item: (item['distance'] is None, item['distance'] or 0.0))
            return {'count': len(out), 'total_matching': total, 'objects': out}

    def _resolve_target(self, sim, target_id):
        if target_id in (None, '', 'self', 'me'):
            return sim, None
        key = str(target_id).strip()
        for obj in self.objects:
            if obj['object_id'] == key:
                return obj, None
        for other in self.sims.values():
            if other['sim_id'] == key:
                return other, None
        low = key.lower()
        for other in self.sims.values():
            full = ('%s %s' % (other['first_name'], other['last_name'])).strip()
            if full.lower() == low:
                return other, None
        for obj in self.objects:
            if low in obj['name'].lower():
                return obj, None
        raise MockError('target_not_found', 'no object or sim named %r on this lot' % (target_id,), 404)

    def _affordance_exists(self, name):
        low = name.lower()
        for obj in self.objects:
            for aff in obj.get('super_affordances') or []:
                if aff.lower() == low:
                    return aff
        for aff in self.sim_affordances:
            if aff.lower() == low:
                return aff
        for obj in self.objects:
            for aff in obj.get('super_affordances') or []:
                if low in aff.lower():
                    return aff
        return None

    def _normalise_running(self, queue):
        running = None
        for item in queue:
            if item.get('is_running'):
                running = item
                break
        if running is None and queue:
            queue[0]['is_running'] = True
        elif running is not None:
            for item in queue:
                if item is not running:
                    item['is_running'] = False

    def push_interaction(self, sim_id, affordance_spec, target_id=None, priority='high', insert='next'):
        if str(priority).lower() not in ('low', 'high', 'critical'):
            raise MockError('bad_request', 'priority must be one of low, high, critical', 400)
        if str(insert).lower() not in ('next', 'first', 'last'):
            raise MockError('bad_request', 'insert must be one of next, first, last', 400)
        if affordance_spec is None or (isinstance(affordance_spec, str) and not affordance_spec.strip()):
            raise MockError('bad_request', 'affordance / tuning_id must be a non-empty string or integer', 400)
        with self.lock:
            self._require_ready()
            sim = self._find(sim_id)
            if sim is None:
                raise MockError('sim_not_found', 'no sim with id or name %r in the current zone' % (sim_id,), 404)
            aff = self._affordance_exists(str(affordance_spec).strip())
            if aff is None:
                raise MockError('affordance_not_found',
                                'no interaction tuning matches %r (try GET /objects to see what the lot offers)'
                                % (affordance_spec,), 404)
            if target_id in (None, '', 'self', 'me'):
                target = None
                for obj in self.objects:
                    if any(a.lower() == aff.lower() for a in (obj.get('super_affordances') or [])):
                        target = obj
                        break
                if target is None:
                    target = sim
            else:
                target, _ = self._resolve_target(sim, target_id)
            if 'sim_id' in target:
                target_name = ('%s %s' % (target['first_name'], target['last_name'])).strip()
                target_obj_id = target['sim_id']
            else:
                target_name = target['type']
                target_obj_id = target['object_id']
            self._action_seq += 1
            item = {
                'id': 'act-%d' % self._action_seq,
                'name': aff,
                'target': target_name,
                'target_id': target_obj_id,
                'is_running': False,
                'user_directed': True,
            }
            queue = sim['interaction_queue']
            strategy = str(insert).lower()
            if strategy == 'first':
                queue.insert(0, item)
            elif strategy == 'last':
                queue.append(item)
            else:  # next: right after the running interaction (or at the front)
                pos = 0
                for idx, existing in enumerate(queue):
                    if existing.get('is_running'):
                        pos = idx + 1
                        break
                queue.insert(pos, item)
            self._normalise_running(queue)
            return {
                'queued': True,
                'affordance': aff,
                'affordance_id': None,
                'match': 'exact' if aff.lower() == str(affordance_spec).strip().lower() else 'fuzzy',
                'target_id': target_obj_id,
                'via': 'mock',
                'queue': [dict(i) for i in queue],
            }

    def cancel_queue(self, sim_id, interaction_id=None, reason='s4bridge cancel'):
        with self.lock:
            self._require_ready()
            sim = self._find(sim_id)
            if sim is None:
                raise MockError('sim_not_found', 'no sim with id or name %r in the current zone' % (sim_id,), 404)
            queue = sim['interaction_queue']
            cancelled = []
            if interaction_id in (None, ''):
                cancelled = [dict(i) for i in queue]
                del queue[:]
            else:
                keep = []
                for item in queue:
                    if str(item.get('id')) == str(interaction_id):
                        cancelled.append(dict(item))
                    else:
                        keep.append(item)
                if not cancelled:
                    raise MockError('interaction_not_found',
                                    'interaction %r is not running or queued on sim %s' % (interaction_id, sim_id), 404)
                queue[:] = keep
                self._normalise_running(queue)
            return {'cancelled': cancelled, 'queue': [dict(i) for i in queue]}

    # ------------------------------------------------------------------ writes
    def cheat(self, command):
        if not isinstance(command, str) or not command.strip():
            raise MockError('bad_request', 'command must be a non-empty string', 400)
        cmd = command.strip()
        low = cmd.lower()
        with self.lock:
            if low == 'motherlode':
                for sim in self.sims.values():
                    if sim['household_id'] == 'h-1':
                        sim['funds']['money'] += 50000
                out = 'Motherlode! 50000 added to household funds.'
            elif low == 'kaching':
                for sim in self.sims.values():
                    if sim['household_id'] == 'h-1':
                        sim['funds']['money'] += 1000
                out = 'Kaching! 1000 added to household funds.'
            elif low.startswith('testingcheats'):
                self.testing_cheats = True
                out = 'testing cheats enabled'
            else:
                out = 'Cheat executed: %s' % cmd
            self.cheat_log.append({'command': cmd, 'output': out, 'ts': round(time.time(), 3)})
        return {'command': cmd, 'accepted': True, 'output': out}

    def notify(self, text, title=None):
        if not isinstance(text, str) or not text.strip():
            raise MockError('bad_request', 'text must be a non-empty string', 400)
        title = title or 'S4 Bridge'
        entry = {'title': title, 'text': text, 'ts': round(time.time(), 3)}
        with self.lock:
            self.notifications.append(entry)
        try:
            print('[notify] %s: %s' % (title, text), flush=True)
        except Exception:
            pass
        return {'shown': True, 'title': title, 'text': text}

    # ------------------------------------------------------------------ dialogs
    _RESPONSE_ALIASES = {
        'ok': 'DIALOG_RESPONSE_OK',
        'cancel': 'DIALOG_RESPONSE_CANCEL',
        'close': 'DIALOG_RESPONSE_CLOSED',
        'accept': 'DIALOG_RESPONSE_ACCEPT',
        'decline': 'DIALOG_RESPONSE_DECLINE',
    }
    _DECLINE_REQUESTS = ('DECLINE', 'CANCEL', 'CLOSE', 'NO', 'REJECT', 'LEAVE',
                         'DISAGREE', 'REFUSE', 'DISMISS', 'IGNORE')
    _ACCEPT_REQUESTS = ('OK', 'ACCEPT', 'YES', 'CONTINUE', 'CONFIRM', 'JOIN', 'AGREE', 'PROCEED')

    def dialogs_status(self):
        with self.lock:
            return {
                'hooked': True,
                'unsupported': False,
                'ring_hooked': True,
                'settings': dict(self.dialog_settings),
                'stats': dict(self.dialog_stats),
                'events': list(self.dialog_events[-10:]),
            }

    def _dialog_brief(self, dialog):
        return json.loads(json.dumps(dialog, ensure_ascii=False))

    def list_dialogs(self):
        with self.lock:
            self._require_ready()
            items = [self._dialog_brief(dialog) for dialog in self.dialogs.values()]
            items.sort(key=lambda item: item['dialog_id'])
            return {'count': len(items), 'dialogs': items, 'status': self.dialogs_status()}

    @staticmethod
    def _choose_response(dialog):
        responses = dialog.get('responses') or []
        if not responses:
            return None
        for response in responses:
            request = str(response.get('ui_request') or '').upper()
            if any(tag in request for tag in MockGame._DECLINE_REQUESTS):
                return response.get('response_id')
        if len(responses) == 1:
            return responses[0].get('response_id')
        for response in responses:
            request = str(response.get('ui_request') or '').upper()
            if any(tag in request for tag in MockGame._ACCEPT_REQUESTS):
                return response.get('response_id')
        return None

    def respond_dialog(self, dialog_id, response_id=None, picked=None, text=None):
        with self.lock:
            self._require_ready()
            try:
                key = int(dialog_id)
            except (TypeError, ValueError):
                raise MockError('bad_request', 'dialog_id must be an integer id', 400)
            dialog = self.dialogs.get(key)
            if dialog is None:
                raise MockError('dialog_not_found', 'dialog %s is not open' % (dialog_id,), 404,
                                {'open': [str(k) for k in self.dialogs.keys()]})
            brief = self._dialog_brief(dialog)
            if picked is not None and dialog.get('is_picker'):
                raise MockError('bad_request', 'mock picker dialogs are not supported', 400)
            if response_id is None or (isinstance(response_id, str) and response_id.strip().lower() == 'auto'):
                chosen = self._choose_response(dialog)
                candidates = [chosen] if chosen is not None else []
                for fallback in (2, 3):
                    if fallback not in candidates:
                        candidates.append(fallback)
            elif isinstance(response_id, str) and response_id.strip().lower() in self._RESPONSE_ALIASES:
                wanted = self._RESPONSE_ALIASES[response_id.strip().lower()]
                match = [r['response_id'] for r in dialog.get('responses') or []
                         if str(r.get('ui_request') or '').upper() == wanted]
                candidates = match or [{'DIALOG_RESPONSE_CANCEL': 2, 'DIALOG_RESPONSE_CLOSED': 3,
                                        'DIALOG_RESPONSE_OK': 1, 'DIALOG_RESPONSE_ACCEPT': 1,
                                        'DIALOG_RESPONSE_DECLINE': 2}[wanted]]
            elif isinstance(response_id, bool):
                raise MockError('bad_request', 'response_id must be an id or an alias', 400)
            else:
                try:
                    candidates = [int(response_id)]
                except (TypeError, ValueError):
                    raise MockError('bad_request', 'response_id must be an id or an alias', 400)
            valid_ids = [r['response_id'] for r in dialog.get('responses') or []]
            rid = None
            for candidate in candidates:
                if candidate in valid_ids or candidate in (2, 3):
                    rid = candidate
                    break
            if rid is None:
                raise MockError('dialog_respond_failed',
                                'could not answer dialog %s: the game rejected response %r' % (dialog_id, candidates),
                                422, {'responses': dialog.get('responses') or []})
            self.dialogs.pop(key, None)
            self.dialog_stats['manual_answered'] += 1
            self.dialog_stats['closed'] += 1
            self.dialog_events.append({'event': 'answered', 'dialog_id': key, 'response_id': rid,
                                       'ts': round(time.time(), 3)})
            return {'dialog_id': key, 'type': brief.get('type'), 'response_id': rid, 'ok': True,
                    'still_open': False, 'responses': dialog.get('responses') or []}

    def update_dialog_settings(self, payload):
        payload = payload or {}
        with self.lock:
            if payload.get('auto') is not None:
                value = str(payload['auto']).strip().lower()
                if value not in ('off', 'calls', 'all'):
                    raise MockError('bad_request', '"auto" must be off, calls or all', 400)
                self.dialog_settings['auto'] = value
            if payload.get('calls_as_popups') is not None:
                raw = payload['calls_as_popups']
                if isinstance(raw, str):
                    self.dialog_settings['calls_as_popups'] = raw.strip().lower() not in ('0', 'false', 'no', 'off', '')
                else:
                    self.dialog_settings['calls_as_popups'] = bool(raw)
            if payload.get('delay') is not None:
                try:
                    self.dialog_settings['delay'] = max(0.0, min(10.0, float(payload['delay'])))
                except (TypeError, ValueError):
                    raise MockError('bad_request', '"delay" must be a number of seconds', 400)
            return dict(self.dialog_settings)


# ---------------------------------------------------------------------- HTTP layer
ROUTES = [
    ('GET', r'^/$', 'index'),
    ('GET', r'^/health$', 'health'),
    ('GET', r'^/sims$', 'sims'),
    ('GET', r'^/sim/(?P<sim_id>[^/]+)/state$', 'sim_state'),
    ('GET', r'^/objects$', 'objects'),
    ('POST', r'^/sim/(?P<sim_id>[^/]+)/interact$', 'interact'),
    ('POST', r'^/sim/(?P<sim_id>[^/]+)/cancel$', 'cancel'),
    ('POST', r'^/cheat$', 'cheat'),
    ('POST', r'^/notify$', 'notify'),
    ('GET', r'^/dialogs$', 'dialogs'),
    ('POST', r'^/dialogs/settings$', 'dialog_settings'),
    ('POST', r'^/dialogs/(?P<dialog_id>[^/]+)/respond$', 'dialog_respond'),
    ('GET', r'^/mock/notifications$', 'mock_notifications'),
    ('POST', r'^/mock/mode$', 'mock_mode'),
]
_COMPILED = [(method, re.compile(pattern), name) for method, pattern, name in ROUTES]

ENDPOINTS = [
    {'method': 'GET', 'path': '/health', 'description': 'bridge and game readiness'},
    {'method': 'GET', 'path': '/sims', 'description': 'sims currently in the loaded zone'},
    {'method': 'GET', 'path': '/sim/{sim_id}/state', 'description': 'needs, buffs, funds, queue, career, surroundings'},
    {'method': 'GET', 'path': '/objects', 'description': 'interactive objects on the lot (?query=&near_sim_id=&radius=&limit=)'},
    {'method': 'POST', 'path': '/sim/{sim_id}/interact', 'description': 'queue an interaction: {"affordance"|"tuning_id"|"name", "target_id", "priority", "insert"}'},
    {'method': 'POST', 'path': '/sim/{sim_id}/cancel', 'description': 'cancel the queue or one interaction: {"interaction_id"}'},
    {'method': 'POST', 'path': '/cheat', 'description': 'run a cheat or console command'},
    {'method': 'POST', 'path': '/notify', 'description': 'show an in-game notification'},
    {'method': 'GET', 'path': '/dialogs', 'description': 'open modal dialogs waiting for a click, plus the auto-answer policy'},
    {'method': 'POST', 'path': '/dialogs/{dialog_id}/respond', 'description': 'answer a dialog: {"response_id": "auto"|"ok"|"cancel"|<id>, "picked": [...], "text": "..."}'},
    {'method': 'POST', 'path': '/dialogs/settings', 'description': 'change the auto-answer policy: {"auto": "off"|"calls"|"all", "calls_as_popups": true, "delay": 0.8}'},
]


def _resolve(method, path):
    matched = None
    params = None
    allowed = []
    for route_method, pattern, name in _COMPILED:
        m = pattern.match(path)
        if not m:
            continue
        if route_method not in allowed:
            allowed.append(route_method)
        if route_method == method and matched is None:
            matched = name
            params = m.groupdict()
    return matched, params, allowed


def _health_payload(game):
    """Full /health payload, same shape as Bridge.health()."""
    with game.lock:
        now = time.time()
        age = round(now - game.last_tick_at, 3) if game.last_tick_at else None
        base = game.health()
        return {
            'service': SERVICE_NAME,
            'version': VERSION,
            'api': API_VERSION,
            'started_at': round(game.started_at, 3),
            'uptime_s': round(now - game.started_at, 3),
            'listening': {'host': game.host, 'port': game.port},
            'game': {
                'ready': base['ready'],
                'zone_id': base['zone_id'],
                'lot_id': base['lot_id'],
                'sim_count': base['sim_count'],
                'ticks': game.ticks,
                'last_tick_at': game.last_tick_at,
                'last_tick_age_s': age,
                'tick_seconds': game.TICK_SECONDS,
                'stalled': bool(age is None or age > 2.0),
            },
            'queue': {
                'depth': 0,
                'stats': {'submitted': 0, 'completed': 0, 'failed': 0, 'timeouts': 0, 'rejected': 0},
            },
            'dialogs': game.dialogs_status(),
            'auth_required': False,
        }


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 's4bridge-mock/' + VERSION
    sys_version = ''

    def log_message(self, fmt, *args):
        if not getattr(self.server, 'quiet', False):
            sys.stderr.write('[mock] %s - %s\n' % (self.address_string(), fmt % args))

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def _handle(self, method):
        game = self.server.game
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip('/') or '/'
            name, params, allowed = _resolve(method, path)
            if name is None:
                if allowed:
                    raise MockError('method_not_allowed', 'method %s is not allowed for %s' % (method, path), 405, {'allow': allowed})
                raise MockError('not_found', 'no such endpoint: %s %s' % (method, path), 404)
            body = self._read_json() if method == 'POST' else {}
            merged = {}
            for key, value in parse_qsl(parsed.query, keep_blank_values=False):
                merged[key] = value
            if params:
                merged.update((k, unquote(v)) for k, v in params.items())
            data = self._dispatch(game, name, merged, body)
            self._send(200, ok(data))
        except MockError as exc:
            self._send(exc.status, error(exc.code, exc.message, exc.details))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self._send(500, error('internal_error', '%s: %s' % (type(exc).__name__, exc)))

    def _dispatch(self, game, name, params, body):
        if name == 'index':
            return {'service': SERVICE_NAME, 'version': VERSION, 'api': API_VERSION, 'endpoints': ENDPOINTS}
        if name == 'health':
            return _health_payload(game)
        if name == 'sims':
            sims = game.list_sims()
            return {'zone_id': game.zone_id, 'count': len(sims), 'sims': sims}
        if name == 'sim_state':
            return game.get_sim_state(params.get('sim_id') or '')
        if name == 'objects':
            query = params.get('query')
            near_sim_id = params.get('near_sim_id')
            if near_sim_id in ('', None):
                near_sim_id = None
            radius = _coerce_float(params.get('radius'), 10.0, 0.0, 1000.0)
            limit = _coerce_int(params.get('limit'), 80, 1, 500)
            return game.list_objects(query=query, near_sim_id=near_sim_id, radius=radius, limit=limit)
        if name == 'interact':
            spec = None
            for key in ('affordance', 'tuning_id', 'name', 'action', 'interaction'):
                value = body.get(key)
                if value is None and key in params:
                    value = params.get(key)
                if value is not None and not isinstance(value, bool):
                    if isinstance(value, str) and not value.strip():
                        continue
                    spec = value
                    break
            if spec is None:
                raise MockError('bad_request',
                                'body must include one of "affordance", "tuning_id", "name" or "action"', 400)
            target_id = body.get('target_id', params.get('target_id'))
            if target_id is not None and not isinstance(target_id, (int, str)):
                raise MockError('bad_request', '"target_id" must be an object id, sim id or name', 400)
            priority = str(body.get('priority', 'high')).lower()
            insert = str(body.get('insert', 'next')).lower()
            if priority not in ('low', 'high', 'critical'):
                raise MockError('bad_request', '"priority" must be low, high or critical', 400)
            if insert not in ('next', 'first', 'last'):
                raise MockError('bad_request', '"insert" must be next, first or last', 400)
            return game.push_interaction(params.get('sim_id') or '', spec, target_id=target_id,
                                         priority=priority, insert=insert)
        if name == 'cancel':
            interaction_id = body.get('interaction_id')
            if interaction_id in ('', None):
                interaction_id = None
            elif isinstance(interaction_id, bool) or not isinstance(interaction_id, (int, str)):
                raise MockError('bad_request', '"interaction_id" must be an id or omitted', 400)
            reason = body.get('reason')
            if reason is not None and not isinstance(reason, str):
                raise MockError('bad_request', '"reason" must be a string', 400)
            return game.cancel_queue(params.get('sim_id') or '', interaction_id=interaction_id,
                                     reason=reason or 's4bridge cancel')
        if name == 'cheat':
            return game.cheat(body.get('command'))
        if name == 'notify':
            title = body.get('title')
            if title is not None and not isinstance(title, str):
                raise MockError('bad_request', '"title" must be a string', 400)
            return game.notify(body.get('text'), title)
        if name == 'dialogs':
            return game.list_dialogs()
        if name == 'dialog_respond':
            dialog_id = params.get('dialog_id')
            if dialog_id in ('', None):
                raise MockError('bad_request', 'dialog_id is required', 400)
            response_id = body.get('response_id', params.get('response_id'))
            if response_id in ('', None):
                response_id = None
            if isinstance(response_id, bool) or (response_id is not None
                                                 and not isinstance(response_id, (int, str))):
                raise MockError('bad_request',
                                '"response_id" must be a response id or one of auto/ok/cancel/close', 400)
            picked = body.get('picked')
            if picked is not None and not isinstance(picked, list):
                raise MockError('bad_request', '"picked" must be a list of option ids or sim ids', 400)
            text = body.get('text')
            if text is not None and not isinstance(text, str):
                raise MockError('bad_request', '"text" must be a string', 400)
            return game.respond_dialog(dialog_id, response_id=response_id, picked=picked, text=text)
        if name == 'dialog_settings':
            payload = {}
            for key in ('auto', 'calls_as_popups', 'delay'):
                if key in body:
                    payload[key] = body.get(key)
                elif key in params:
                    payload[key] = params.get(key)
            return game.update_dialog_settings(payload)
        if name == 'mock_notifications':
            with game.lock:
                return {'count': len(game.notifications), 'notifications': list(game.notifications)}
        if name == 'mock_mode':
            ready = body.get('ready')
            if not isinstance(ready, bool):
                raise MockError('bad_request', 'body must be {"ready": true|false}', 400)
            with game.lock:
                game.ready = ready
            return {'ready': game.ready}
        raise MockError('not_found', 'unknown endpoint', 404)

    def _read_json(self):
        raw_len = self.headers.get('Content-Length')
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            raise MockError('bad_request', 'invalid Content-Length header', 400)
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            remaining = min(length, 8 * 1024 * 1024)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise MockError('payload_too_large', 'request body too large', 413)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode('utf-8'))
        except Exception:
            raise MockError('bad_request', 'request body must be valid JSON', 400)
        if not isinstance(payload, dict):
            raise MockError('bad_request', 'request body must be a JSON object', 400)
        return payload

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.close_connection = True


class MockHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, game, quiet=False):
        self.game = game
        self.quiet = quiet
        HTTPServer.__init__(self, address, MockHandler)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


def build_server(host='127.0.0.1', port=8765, game=None, quiet=True):
    """Create (but do not start) a mock server. Port 0 picks a free port."""
    game = game or MockGame()
    server = MockHTTPServer((host, port), game, quiet=quiet)
    game.host, game.port = server.server_address[0], server.server_address[1]
    return server


def start_in_thread(server):
    """Serve *server* in a daemon thread and start the mock clock thread."""
    stop = threading.Event()

    def _clock():
        while not stop.is_set():
            server.game.tick()
            stop.wait(server.game.TICK_SECONDS)

    ticker = threading.Thread(target=_clock, name='mock-clock')
    ticker.daemon = True
    http_thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, name='mock-http')
    http_thread.daemon = True
    server.game.tick()
    ticker.start()
    http_thread.start()
    return stop


def main(argv=None):
    parser = argparse.ArgumentParser(description='Mock s4bridge server (no game required)')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--not-ready', action='store_true', help='start as if the game were in the main menu')
    parser.add_argument('--decay', type=float, default=0.2, help='need decay multiplier (0 disables decay)')
    parser.add_argument('--quiet', action='store_true', help='suppress per-request log lines')
    args = parser.parse_args(argv)

    game = MockGame(ready=not args.not_ready, decay_per_second=args.decay)
    server = build_server(args.host, args.port, game=game, quiet=args.quiet)
    start_in_thread(server)
    print('mock s4bridge listening on http://%s:%d  (ready=%s, decay=%s)'
          % (server.server_address[0], server.server_address[1], game.ready, game.decay_per_second), flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print('\nbye', flush=True)


if __name__ == '__main__':
    main()
