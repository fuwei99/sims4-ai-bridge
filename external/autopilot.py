#!/usr/bin/env python3
"""autopilot.py - zero-token routine keeper for The Sims 4 (runs outside the game).

It polls the s4bridge HTTP API for every sim listed in roster.yaml and pushes
basic need-satisfying interactions (eat / toilet / shower / sleep ...) according
to routines.yaml and the action dictionary in tuning_map.json.

Control hand-over (让位锁)
--------------------------
* ``s4cli.py do`` / ``s4cli.py cancel`` write a short-lived yield marker via
  ``control.mark_agent_activity`` -> autopilot skips that sim until it expires.
* If a sim's queue already contains a ``user_directed`` interaction (the player
  or an agent pushed it), autopilot also backs off while it is there.

Autonomy levels (roster.yaml -> sims[].autonomy)
------------------------------------------------
* ``full``   : act whenever a need is below its threshold (queue length capped).
* ``semi``   : only act when the sim's action queue is completely empty.
* ``manual`` : never push anything; still observe and emit events.

Event triggers
--------------
fire / emotional_breakdown / npc_approached / low_funds / critical_need are
written to ``logs/events.jsonl`` as one JSON object per line. Optionally they
are POSTed to ``autopilot.events.webhook`` and/or shown in game.

Examples:
    python external/autopilot.py --once                 # one poll, prints summary
    python external/autopilot.py                        # daemon loop
    python external/autopilot.py --once --dry-run --json
    python external/autopilot.py --sim 1001 --once      # only one sim
"""

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime
from urllib.error import URLError
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import control  # noqa: E402
import s4cli  # noqa: E402
import simple_yaml  # noqa: E402

AUTONOMY_LEVELS = ('full', 'semi', 'manual')
_TOKEN_STOPWORDS = ('quick', 'autonomously', 'sitting', 'use', 'take', 'with', 'from', 'self', 'the', 'and')
_BREAKDOWN_WORDS = ('breakdown', 'crisis', 'enraged', 'mortified', 'hysterical', 'panic', 'furious')
_BREAKDOWN_MOODS = ('enraged', 'hysterical', 'mortified', 'furious')
_FIRE_WORDS = ('fire', 'burning', 'on_fire', 'engulfed')
# Only the six real motives count for critical_need; mod/occult bars (e.g.
# WitchOccult_Charge sitting at 0%) would otherwise spam events forever.
_CORE_NEEDS = ('hunger', 'bladder', 'hygiene', 'energy', 'fun', 'social')


# ---------------------------------------------------------------------- config loading
def load_roster(path):
    data = simple_yaml.load_file(path) or {}
    if not isinstance(data, dict):
        raise ValueError('%s must contain a mapping at the top level' % path)
    defaults = data.get('defaults') or {}
    if not isinstance(defaults, dict):
        raise ValueError('%s: "defaults" must be a mapping' % path)
    sims = []
    seen = set()
    for raw in data.get('sims') or []:
        if not isinstance(raw, dict):
            raise ValueError('%s: every entry in "sims" must be a mapping' % path)
        entry = dict(defaults)
        entry.update(raw)
        entry['sim_id'] = str(entry.get('sim_id') or '').strip()
        entry['name'] = str(entry.get('name') or '').strip()
        if not entry['sim_id'] and not entry['name']:
            raise ValueError('%s: a sim entry needs "sim_id" or "name"' % path)
        key = entry['sim_id'] or entry['name'].lower()
        if key in seen:
            raise ValueError('%s: duplicate sim entry %r' % (path, key))
        seen.add(key)
        autonomy = str(entry.get('autonomy') or 'semi').strip().lower()
        if autonomy not in AUTONOMY_LEVELS:
            raise ValueError('%s: autonomy for %s must be one of %s'
                             % (path, key, ', '.join(AUTONOMY_LEVELS)))
        entry['autonomy'] = autonomy
        entry['needs'] = dict(entry.get('needs') or {})
        entry['yield_seconds'] = float(entry.get('yield_seconds') or 45)
        sims.append(entry)
    bridge = data.get('bridge') or {}
    autopilot = data.get('autopilot') or {}
    if not isinstance(bridge, dict) or not isinstance(autopilot, dict):
        raise ValueError('%s: "bridge" and "autopilot" must be mappings' % path)
    return {'bridge': bridge, 'autopilot': autopilot, 'sims': sims, 'path': os.path.abspath(path)}


def load_routines(path):
    data = simple_yaml.load_file(path) or {}
    if not isinstance(data, dict):
        raise ValueError('%s must contain a mapping at the top level' % path)
    thresholds = {}
    for key, value in (data.get('thresholds') or {}).items():
        thresholds[str(key).lower()] = float(value)
    actions = {}
    for key, value in (data.get('actions') or {}).items():
        actions[str(key).lower()] = str(value)
    cooldowns = {}
    for key, value in (data.get('cooldowns') or {}).items():
        cooldowns[str(key).lower()] = float(value)
    busy = {}
    for key, value in (data.get('busy_keywords') or {}).items():
        if isinstance(value, str):
            value = [value]
        busy[str(key).lower()] = [str(v).lower() for v in (value or [])]
    schedule = []
    for item in data.get('schedule') or []:
        if isinstance(item, dict) and item.get('action'):
            schedule.append(item)
    decision = data.get('decision') or {}
    if not isinstance(decision, dict):
        raise ValueError('%s: "decision" must be a mapping' % path)
    return {
        'thresholds': thresholds,
        'actions': actions,
        'cooldowns': cooldowns,
        'busy_keywords': busy,
        'max_queue': int(data.get('max_queue') or 2),
        'schedule': schedule,
        'decision': decision,
        'raw': data,
        'path': os.path.abspath(path),
    }


def _parse_hhmm(text):
    try:
        hour, minute = str(text).strip().split(':')[:2]
        return int(hour) * 60 + int(minute)
    except Exception:
        return None


def _in_window(minutes, after, before):
    start = _parse_hhmm(after)
    end = _parse_hhmm(before)
    if start is None or end is None:
        return False
    if start <= end:
        return start <= minutes < end
    return minutes >= start or minutes < end  # wraps midnight


# ---------------------------------------------------------------------- autopilot
class Autopilot(object):
    def __init__(self, roster, routines, client, tuning_map=None, yield_path=None,
                 now_fn=time.time, dry_run=False, log_dir=None, webhook=None,
                 events_enabled=True):
        self.roster = roster
        self.routines = routines
        self.client = client
        self.tuning_map = tuning_map if tuning_map is not None else s4cli.load_tuning_map()
        self.yield_path = yield_path
        self.now_fn = now_fn or time.time
        self.dry_run = bool(dry_run)
        self.events_enabled = bool(events_enabled)
        cfg = roster.get('autopilot') or {}
        self.events_cfg = dict(cfg.get('events') or {})
        self.log_dir = log_dir or os.path.join(HERE, 'logs')
        self.webhook = (webhook if webhook is not None
                        else self.events_cfg.get('webhook')
                        or os.environ.get('S4BRIDGE_EVENT_WEBHOOK') or '')
        self.action_cooldowns = {}
        self.event_cooldowns = {}
        self.decision_cfg = dict(routines.get('decision') or {})
        self.decision_client = None
        self._decision_failures = 0
        self._decision_skip_until = 0.0
        self.memory_cfg = dict(routines.get('memory') or {})
        self.memory_store = None
        self._alias_index = s4cli.build_alias_index(self.tuning_map)
        self._need_by_action = {}
        for need, action in (routines.get('actions') or {}).items():
            self._need_by_action.setdefault(action.lower(), need)

    # ------------------------------------------------------------------ logging
    def _append_jsonl(self, name, record):
        if self.dry_run:
            return
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            with open(os.path.join(self.log_dir, name), 'a', encoding='utf-8') as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')
        except Exception:
            pass

    # ------------------------------------------------------------------ keyword helpers
    def _keywords_for(self, action):
        keywords = set()
        configured = self.routines.get('busy_keywords', {}).get(str(action).lower())
        if configured:
            keywords.update(configured)
        keywords.add(str(action).lower())
        hit = self._alias_index.get(str(action).lower())
        if hit is not None:
            name, entry = hit
            keywords.add(name.lower())
            for alias in entry.get('aliases') or []:
                keywords.add(str(alias).lower())
            for aff in [entry.get('affordance')] + list(entry.get('fallbacks') or []):
                if not aff:
                    continue
                for token in str(aff).replace('-', '_').split('_'):
                    token = token.lower()
                    if len(token) >= 4 and token not in _TOKEN_STOPWORDS:
                        keywords.add(token)
        return set(k for k in keywords if k)

    def _queue_is_busy(self, queue, action):
        keywords = self._keywords_for(action)
        for item in queue or []:
            qname = str(item.get('name') or '').lower()
            for kw in keywords:
                if kw and kw in qname:
                    return True
        return False

    def _cooldown_for(self, action):
        cooldowns = self.routines.get('cooldowns') or {}
        try:
            return float(cooldowns.get(str(action).lower(), cooldowns.get('default', 60)))
        except (TypeError, ValueError):
            return 60.0

    # ------------------------------------------------------------------ events
    def _detect_events(self, entry, state, by_id, now):
        if not self.events_enabled:
            return []
        cfg = self.events_cfg
        cooldown = float(cfg.get('cooldown_seconds', 120))
        npc_distance = float(cfg.get('npc_distance', 2.5))
        low_funds = float(cfg.get('low_funds_below', 500))
        critical = float(cfg.get('critical_need_percent', 10))
        sim_id = str(state['sim']['sim_id'])
        name = state['sim'].get('name') or entry.get('name') or sim_id
        events = []

        def add(etype, key, message, severity='warning', details=None):
            ck = (sim_id, etype, str(key))
            if self.event_cooldowns.get(ck, 0) > now:
                return
            self.event_cooldowns[ck] = now + cooldown
            events.append({
                'type': etype, 'sim_id': sim_id, 'sim_name': name,
                'operator': entry.get('operator'), 'persona': entry.get('persona'),
                'severity': severity, 'message': message, 'ts': round(now, 3),
                'details': details or {},
            })

        buffs = state.get('buffs') or []
        buff_text = ' '.join('%s %s' % (b.get('id', ''), b.get('name', '')) for b in buffs).lower()
        mood = state.get('mood') or {}
        mood_id = str(mood.get('id') or mood.get('name') or '').lower()

        if any(word in buff_text for word in _FIRE_WORDS) or 'fire' in mood_id:
            add('fire', 'fire', '%s is on fire!' % name, 'critical')
        if any(word in buff_text for word in _BREAKDOWN_WORDS) or any(m in mood_id for m in _BREAKDOWN_MOODS):
            add('emotional_breakdown', 'breakdown',
                '%s is having an emotional breakdown (mood=%s)' % (name, mood_id or '?'), 'high',
                {'mood': mood_id, 'buffs': [b.get('name') for b in buffs][:10]})

        for other in state.get('nearby_sims') or []:
            dist = other.get('distance')
            if dist is None or dist > npc_distance:
                continue
            oid = str(other.get('sim_id'))
            info = by_id.get(oid)
            if info is not None and info.get('is_household'):
                continue
            add('npc_approached', oid, '%s (%s) walked up to %s' % (other.get('name'), oid, name), 'info',
                {'npc_id': oid, 'npc_name': other.get('name'), 'distance': dist})

        money = (state.get('funds') or {}).get('money')
        if money is not None:
            try:
                if float(money) < low_funds:
                    add('low_funds', 'funds', '%s household funds are low: %s' % (name, money), 'warning',
                        {'money': money, 'threshold': low_funds})
            except (TypeError, ValueError):
                pass

        for need in state.get('needs') or []:
            pct = need.get('percent')
            if pct is None:
                continue
            if str(need.get('name') or '').lower() not in _CORE_NEEDS:
                continue
            try:
                if float(pct) <= critical:
                    add('critical_need', str(need.get('name')),
                        '%s %s is critical (%s%%)' % (name, need.get('name'), pct), 'high',
                        {'need': need.get('name'), 'percent': pct})
            except (TypeError, ValueError):
                continue
        return events

    def _emit_event(self, event, state):
        self._append_jsonl('events.jsonl', event)
        self._remember_event(event, state)
        if self.dry_run:
            return
        if self.webhook:
            data = json.dumps(event, ensure_ascii=False).encode('utf-8')
            req = Request(self.webhook, data=data, method='POST',
                          headers={'Content-Type': 'application/json; charset=utf-8'})
            try:
                timeout = float(self.events_cfg.get('webhook_timeout', 3))
                urlopen(req, timeout=timeout).read()
                self._append_jsonl('events.jsonl', {'type': 'webhook_delivered', 'event': event.get('type'),
                                                    'sim_id': event.get('sim_id'), 'ts': event.get('ts')})
            except Exception as exc:
                self._append_jsonl('events.jsonl', {'type': 'webhook_failed', 'event': event.get('type'),
                                                    'sim_id': event.get('sim_id'), 'error': str(exc),
                                                    'ts': event.get('ts')})
        if self.events_cfg.get('notify_in_game'):
            try:
                self.client.request('POST', '/notify', {
                    'title': 'S4 Autopilot: %s' % event.get('type'),
                    'text': str(event.get('message') or '')[:300],
                })
            except Exception:
                pass

    # ------------------------------------------------------------------ actions
    def _due_actions(self, entry, state, queue, now):
        """Return the ordered list of need-actions that should fire right now."""
        routines = self.routines
        thresholds = dict(routines.get('thresholds') or {})
        for need, value in (entry.get('needs') or {}).items():
            try:
                thresholds[str(need).lower()] = float(value)
            except (TypeError, ValueError):
                pass
        actions_map = routines.get('actions') or {}
        max_queue = int(routines.get('max_queue') or 2)
        if len(queue) >= max_queue:
            return []
        need_pct = {}
        for need in state.get('needs') or []:
            name = str(need.get('name') or '').lower()
            if name and need.get('percent') is not None:
                need_pct[name] = float(need['percent'])
        sim_key = str(state['sim']['sim_id'])
        candidates = []

        # scheduled routines (host local clock) come first when their window is active
        now_dt = datetime.fromtimestamp(now)
        minutes = now_dt.hour * 60 + now_dt.minute
        for rule in routines.get('schedule') or []:
            if not _in_window(minutes, rule.get('after'), rule.get('before')):
                continue
            action = str(rule.get('action'))
            only_if_below = rule.get('only_if_below')
            need = self._need_by_action.get(action.lower())
            pct = need_pct.get(need) if need else None
            if only_if_below is not None and pct is not None and pct > float(only_if_below):
                continue
            candidates.append((-1.0, need or action, action, 'schedule'))

        for need, threshold in thresholds.items():
            action = actions_map.get(need)
            if not action:
                continue
            pct = need_pct.get(need)
            if pct is None or pct > threshold:
                continue
            candidates.append((pct, need, action, 'threshold'))

        candidates.sort(key=lambda item: item[0])
        due = []
        seen_actions = set()
        for pct, need, action, source in candidates:
            if action in seen_actions:
                continue
            if self.action_cooldowns.get((sim_key, action), 0) > now:
                continue
            if self._queue_is_busy(queue, action):
                continue
            seen_actions.add(action)
            due.append({'need': need, 'action': action, 'percent': pct if pct >= 0 else None, 'source': source})
        if due and self.decision_cfg.get('enabled'):
            due = self._apply_decision(entry, state, due, now)
        return due

    # ------------------------------------------------------------------ decision layer
    def _persona_text(self, entry):
        path = entry.get('persona')
        if not path:
            return None
        if not os.path.isabs(path):
            base = os.path.dirname(self.roster.get('path') or '')
            path = os.path.join(base, path)
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                return fh.read()
        except OSError:
            return None

    # ------------------------------------------------------------------ long-term memory
    def _memory_enabled(self):
        return bool(self.memory_cfg.get('enabled', True)) and not self.dry_run

    def _memory_store(self):
        if self.memory_store is None:
            import memory as memory_mod
            root = self.memory_cfg.get('dir')
            if root and not os.path.isabs(root):
                base = os.path.dirname(self.roster.get('path') or '') or HERE
                root = os.path.join(base, root)
            self.memory_store = memory_mod.MemoryStore(
                root or os.path.join(self.log_dir, 'memory'),
                max_episodes=int(self.memory_cfg.get('max_episodes') or 1000))
        return self.memory_store

    def _memory_context(self, state):
        bits = []
        for rel in (state.get('relationships') or [])[:8]:
            if isinstance(rel, dict) and rel.get('name'):
                bits.append(rel['name'])
        for other in (state.get('nearby_sims') or [])[:6]:
            if isinstance(other, dict) and other.get('name'):
                bits.append(other['name'])
        for need in state.get('needs') or []:
            try:
                if float(need.get('percent') or 100) < 40:
                    bits.append(str(need.get('name') or ''))
            except (TypeError, ValueError):
                pass
        return bits

    def _remember_event(self, event, state):
        if not self._memory_enabled():
            return
        try:
            sim_id = str(event.get('sim_id') or (state.get('sim') or {}).get('sim_id') or '')
            if not sim_id:
                return
            store = self._memory_store()
            store.observe_state(state, ts=event.get('ts'))
            store.record_event(sim_id, event.get('type'), event.get('message') or '',
                               severity=event.get('severity'), ts=event.get('ts'))
        except Exception:
            pass

    def _remember_action(self, record, state):
        if not self._memory_enabled():
            return
        try:
            sim_id = str((state.get('sim') or {}).get('sim_id') or record.get('sim_id') or '')
            if not sim_id:
                return
            store = self._memory_store()
            store.observe_state(state, ts=record.get('ts'))
            store.record_action(sim_id, record.get('action'), ok=bool(record.get('ok')),
                                need=record.get('need'), ts=record.get('ts'))
        except Exception:
            pass

    def _observe_memory(self, state, now):
        if not self._memory_enabled():
            return
        try:
            store = self._memory_store()
            sim_id = str((state.get('sim') or {}).get('sim_id') or '')
            if not sim_id:
                return
            store.observe_state(state, ts=now)
            store.maybe_digest(sim_id, ts=now,
                               interval=float(self.memory_cfg.get('digest_interval') or 21600))
        except Exception:
            pass

    def _recent_memory(self, limit, state=None):
        """Long-term memory (facts/digests/salient episodes) + raw recent log lines."""
        recent = []
        for name in ('events.jsonl', 'autopilot_actions.jsonl'):
            path = os.path.join(self.log_dir, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, 'r', encoding='utf-8') as fh:
                    raw = fh.readlines()[-limit:]
            except OSError:
                continue
            for line in raw:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get('type') == 'action':
                    recent.append('让%s做了 %s（%s）' % (record.get('sim_name') or record.get('sim_id'),
                                                      record.get('action'),
                                                      '成功' if record.get('ok') else '失败'))
                elif record.get('type'):
                    recent.append('%s %s' % (record.get('type'),
                                             record.get('message') or record.get('sim_name') or ''))
        recent = recent[-limit:]
        long_term = []
        sim_id = str((state.get('sim') or {}).get('sim_id') or '') if state else ''
        if sim_id and self._memory_enabled():
            try:
                long_term = self._memory_store().recall(
                    sim_id, limit=int(self.memory_cfg.get('recall_lines') or limit),
                    context=self._memory_context(state))
            except Exception:
                long_term = []
        if long_term:
            return {'long_term': long_term, 'recent': recent}
        return recent

    def _order_due(self, due, chosen, info):
        ordered = [item for item in due if item['action'] == chosen]
        ordered += [item for item in due if item['action'] != chosen]
        if ordered:
            ordered[0] = dict(ordered[0])
            ordered[0]['decision'] = info
        return ordered

    def _fallback_random(self, due, candidates, sim_id, now, reason, error=None):
        """Never stall the loop: pick a random candidate and keep the sim going."""
        chosen = random.choice(candidates)
        info = {'action': chosen, 'fallback': 'random', 'reason': reason, 'confidence': None}
        record = {'type': 'decision_error', 'sim_id': sim_id, 'reason': reason,
                  'fallback': 'random', 'action': chosen, 'ts': round(now, 3)}
        if error is not None:
            info['error'] = error
            record['error'] = error
        self._append_jsonl('autopilot_actions.jsonl', record)
        return self._order_due(due, chosen, info)

    def _decision_key(self, cfg):
        key_env = cfg.get('api_key_env') or 'S4_DECISION_KEY'
        key = os.environ.get(key_env) or cfg.get('api_key')
        if key:
            return key
        path = cfg.get('api_key_file')
        if not path:
            return ''
        if not os.path.isabs(path):
            base = os.path.dirname(self.roster.get('path') or '') or HERE
            path = os.path.join(base, path)
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                return fh.read().strip()
        except OSError:
            return ''

    def _apply_decision(self, entry, state, due, now):
        """Let the decision API pick between the actions that crossed a threshold.

        The loop must never stall while the player is away:
        * low confidence  -> take the candidate with the highest probability
        * request failed  -> log ``decision_error`` and pick a random candidate
        * repeated errors -> open a short circuit breaker (``failure_cooldown``)
          so a dead endpoint cannot slow every poll down with timeouts
        """
        try:
            import decision as decision_mod
        except Exception:
            return due
        candidates = []
        for item in due:
            if item['action'] not in candidates:
                candidates.append(item['action'])
        if len(candidates) < 2:
            return due
        cfg = self.decision_cfg
        sim_id = str((state.get('sim') or {}).get('sim_id'))
        max_failures = max(1, int(cfg.get('max_failures') or 2))
        cooldown = float(cfg.get('failure_cooldown') or 60)
        if now < self._decision_skip_until:
            return self._fallback_random(due, candidates, sim_id, now, 'circuit_open')
        try:
            if self.decision_client is None:
                retries = cfg.get('retries')
                self.decision_client = decision_mod.DecisionClient(
                    url=cfg.get('url'), api_key=self._decision_key(cfg),
                    model=cfg.get('model'), timeout=float(cfg.get('timeout') or 12),
                    retries=1 if retries is None else int(retries))
            persona = self._persona_text(entry)
            memory = self._recent_memory(int(cfg.get('memory_lines') or 8), state=state)
            result = decision_mod.decide_next_action(
                self.decision_client, state, candidates, persona=persona, memory=memory,
                allow_idle=bool(cfg.get('allow_idle', True)),
                min_confidence=float(cfg.get('min_confidence') or 0.4))
        except Exception as exc:
            self._decision_failures += 1
            if self._decision_failures >= max_failures:
                self._decision_skip_until = now + cooldown
            return self._fallback_random(due, candidates, sim_id, now, 'request_failed', error=str(exc))
        self._decision_failures = 0
        chosen = result.get('action')
        low_confidence = bool(result.get('low_confidence'))
        info = {'action': chosen, 'raw_action': result.get('raw_action'),
                'confidence': result.get('confidence'), 'urgency': result.get('urgency'),
                'should_act': result.get('should_act'), 'low_confidence': low_confidence}
        if chosen is None:
            return self._fallback_random(due, candidates, sim_id, now, 'no_choice')
        if chosen == 'idle' or result.get('should_act') is False:
            self._append_jsonl('autopilot_actions.jsonl', {
                'type': 'decision', 'sim_id': sim_id, 'choice': chosen or 'skip',
                'confidence': result.get('confidence'), 'low_confidence': low_confidence,
                'ts': round(now, 3)})
            return []
        if chosen not in candidates:
            return self._fallback_random(due, candidates, sim_id, now, 'unknown_choice')
        if low_confidence:
            self._append_jsonl('autopilot_actions.jsonl', {
                'type': 'decision', 'sim_id': sim_id, 'choice': chosen,
                'confidence': result.get('confidence'), 'low_confidence': True,
                'probabilities': result.get('probabilities') or {}, 'ts': round(now, 3)})
        return self._order_due(due, chosen, info)

    def _execute_action(self, entry, state, due, now):
        sim_id = str(state['sim']['sim_id'])
        sim_key = sim_id
        canonical, action_entry, attempts = s4cli.resolve_action(self.tuning_map, due['action'])
        target = action_entry.get('target')
        record = {
            'type': 'action', 'sim_id': sim_id, 'sim_name': state['sim'].get('name'),
            'operator': entry.get('operator'), 'need': due.get('need'), 'action': canonical,
            'source': due.get('source'), 'ts': round(now, 3),
        }
        if due.get('decision'):
            record['decision'] = due.get('decision')
        if self.dry_run:
            record.update({'dry_run': True, 'affordance': attempts[0] if attempts else None,
                           'target_id': target, 'ok': True})
            return record
        last_error = None
        for affordance in attempts:
            body = {'affordance': affordance, 'priority': 'high', 'insert': 'next'}
            if target:
                body['target_id'] = target
            try:
                _status, env = self.client.request('POST', '/sim/%s/interact' % sim_id, body)
            except s4cli.CliError as exc:
                last_error = str(exc)
                break
            if env.get('ok'):
                data = env.get('data') or {}
                self.action_cooldowns[(sim_key, due['action'])] = now + self._cooldown_for(due['action'])
                record.update({'ok': True, 'affordance': data.get('affordance'), 'match': data.get('match'),
                               'target_id': data.get('target_id'), 'via': data.get('via')})
                self._append_jsonl('autopilot_actions.jsonl', record)
                self._remember_action(record, state)
                return record
            err = env.get('error') or {}
            last_error = '%s: %s' % (err.get('code'), err.get('message'))
            if err.get('code') not in s4cli.RETRY_CODES:
                break
        record.update({'ok': False, 'error': last_error})
        self._append_jsonl('autopilot_actions.jsonl', record)
        self._remember_action(record, state)
        return record

    # ------------------------------------------------------------------ poll
    def poll(self):
        now = float(self.now_fn())
        summary = {'ready': False, 'ts': round(now, 3), 'sims': {}, 'actions': [], 'events': []}
        try:
            _status, health_env = self.client.request('GET', '/health')
        except s4cli.CliError as exc:
            summary['error'] = str(exc)
            self._append_jsonl('autopilot_polls.jsonl', summary)
            return summary
        health = (health_env.get('data') or {}) if health_env.get('ok') else {}
        game = health.get('game') or {}
        if not game.get('ready'):
            summary['error'] = 'game_not_ready'
            self._append_jsonl('autopilot_polls.jsonl', summary)
            return summary
        summary['ready'] = True
        try:
            _status, sims_env = self.client.request('GET', '/sims')
        except s4cli.CliError as exc:
            summary['error'] = str(exc)
            self._append_jsonl('autopilot_polls.jsonl', summary)
            return summary
        sims = (sims_env.get('data') or {}).get('sims') or []
        by_id = dict((str(s.get('sim_id')), s) for s in sims)
        by_name = dict((str(s.get('name') or '').lower(), s) for s in sims)

        for entry in self.roster.get('sims') or []:
            sim_key = entry['sim_id'] or entry['name']
            resolved = None
            if entry['sim_id']:
                resolved = by_id.get(entry['sim_id'])
            if resolved is None and entry['name']:
                resolved = by_name.get(entry['name'].lower())
            if resolved is None:
                summary['sims'][sim_key] = {'present': False, 'name': entry.get('name'),
                                            'autonomy': entry['autonomy']}
                continue
            sim_id = str(resolved.get('sim_id'))
            try:
                _status, state_env = self.client.request('GET', '/sim/%s/state' % sim_id)
            except s4cli.CliError as exc:
                summary['sims'][sim_key] = {'present': True, 'error': str(exc)}
                continue
            if not state_env.get('ok'):
                err = state_env.get('error') or {}
                summary['sims'][sim_key] = {'present': True, 'error': '%s: %s' % (err.get('code'), err.get('message'))}
                continue
            state = state_env.get('data') or {}
            self._observe_memory(state, now)
            info = {
                'present': True, 'sim_id': sim_id, 'name': state.get('sim', {}).get('name'),
                'operator': entry.get('operator'), 'autonomy': entry['autonomy'],
                'yielded': False, 'actions': [], 'events': [],
            }
            # events are observed for every sim, even manual ones
            for event in self._detect_events(entry, state, by_id, now):
                self._emit_event(event, state)
                info['events'].append(event['type'])
                summary['events'].append(event)

            yielded, yinfo = control.is_yielded(sim_id, path=self.yield_path, now=now)
            if not yielded and entry.get('name'):
                yielded, yinfo = control.is_yielded(entry['name'], path=self.yield_path, now=now)
            queue = state.get('interaction_queue') or []
            agent_directed = any(item.get('user_directed') for item in queue)
            if yielded:
                info['yielded'] = True
                info['yield_reason'] = 'agent_lock'
                info['yield_until'] = yinfo.get('until')
            elif agent_directed:
                info['yielded'] = True
                info['yield_reason'] = 'user_directed_queue'

            if entry['autonomy'] == 'manual':
                info['skipped'] = 'manual'
                summary['sims'][sim_key] = info
                continue
            if info['yielded']:
                info['skipped'] = 'yielded'
                summary['sims'][sim_key] = info
                continue
            if entry['autonomy'] == 'semi' and queue:
                info['skipped'] = 'busy'
                summary['sims'][sim_key] = info
                continue
            try:
                due_actions = self._due_actions(entry, state, queue, now)
            except Exception as exc:
                info['error'] = 'due_actions: %s' % exc
                self._append_jsonl('autopilot_polls.jsonl', {
                    'type': 'poll_error', 'sim_id': sim_id, 'where': 'due_actions',
                    'error': str(exc), 'ts': round(now, 3)})
                summary['sims'][sim_key] = info
                continue
            if not due_actions:
                info['skipped'] = 'no_need'
                summary['sims'][sim_key] = info
                continue
            # one automatic interaction per sim per poll keeps the queue clean
            try:
                record = self._execute_action(entry, state, due_actions[0], now)
            except Exception as exc:
                record = {'type': 'action', 'sim_id': sim_id, 'action': due_actions[0].get('action'),
                          'need': due_actions[0].get('need'), 'ok': False, 'error': str(exc),
                          'ts': round(now, 3)}
                self._append_jsonl('autopilot_actions.jsonl', record)
            info['actions'].append(record)
            summary['actions'].append(record)
            if not record.get('ok'):
                info['skipped'] = 'action_failed'
            summary['sims'][sim_key] = info

        self._append_jsonl('autopilot_polls.jsonl', summary)
        return summary

    def run(self, interval=None, max_polls=None):
        cfg = self.roster.get('autopilot') or {}
        if interval is None:
            interval = float(cfg.get('poll_seconds', 5))
        polls = 0
        last = None
        while True:
            started = time.time()
            try:
                last = self.poll()
            except Exception as exc:  # a single bad poll must never kill the daemon
                last = {'ready': False, 'ts': round(time.time(), 3), 'error': 'poll crashed: %s' % exc}
                self._append_jsonl('autopilot_polls.jsonl', last)
            polls += 1
            if max_polls is not None and polls >= max_polls:
                return last
            delay = max(0.0, float(interval) - (time.time() - started))
            time.sleep(delay)


# ---------------------------------------------------------------------- CLI
def _print_summary(summary, stream=None):
    stream = stream or sys.stdout
    if not summary.get('ready'):
        print('[autopilot] not ready: %s' % summary.get('error'), file=stream)
        return
    for event in summary.get('events') or []:
        print('[autopilot] EVENT %s %s: %s' % (event.get('severity'), event.get('type'), event.get('message')),
              file=stream)
    for sim_key, info in (summary.get('sims') or {}).items():
        if not info.get('present'):
            print('[autopilot] %s: not in the current zone' % sim_key, file=stream)
            continue
        label = '%s(%s)' % (info.get('name'), sim_key)
        if info.get('yielded'):
            print('[autopilot] %s: yielded (%s)' % (label, info.get('yield_reason')), file=stream)
            continue
        if info.get('skipped') == 'manual':
            print('[autopilot] %s: manual (observe only)' % label, file=stream)
            continue
        if info.get('skipped') in ('busy', 'no_need'):
            print('[autopilot] %s: %s' % (label, info.get('skipped')), file=stream)
            continue
        for record in info.get('actions') or []:
            if record.get('ok'):
                print('[autopilot] %s: %s -> %s (need %s, %s)'
                      % (label, record.get('action'), record.get('affordance'),
                         record.get('need'), 'dry-run' if record.get('dry_run') else record.get('via')),
                      file=stream)
            else:
                print('[autopilot] %s: %s FAILED: %s' % (label, record.get('action'), record.get('error')),
                      file=stream)


def build_parser():
    parser = argparse.ArgumentParser(description='Sims 4 autopilot: keeps sims alive without an LLM')
    parser.add_argument('--roster', default=os.path.join(HERE, 'roster.yaml'), help='roster.yaml path')
    parser.add_argument('--routines', default=None,
                        help='routines.yaml path (default: the "routines" value in roster defaults, else routines.yaml)')
    parser.add_argument('--base-url', default=None, help='bridge URL (default: roster bridge.url or env S4BRIDGE_URL)')
    parser.add_argument('--token', default=None, help='bearer token (default: roster bridge.token or env S4BRIDGE_TOKEN)')
    parser.add_argument('--sim', default=None, help='comma separated sim ids or names to manage (default: all)')
    parser.add_argument('--once', action='store_true', help='poll once and exit')
    parser.add_argument('--polls', type=int, default=None, help='poll N times then exit')
    parser.add_argument('--interval', type=float, default=None, help='seconds between polls')
    parser.add_argument('--dry-run', action='store_true', help='log what would be done, send nothing, write no logs')
    parser.add_argument('--no-events', action='store_true', help='do not detect/emit events')
    parser.add_argument('--yield-file', default=None, help='yield lock path (default logs/yield.json)')
    parser.add_argument('--log-dir', default=None, help='directory for events.jsonl / autopilot_*.jsonl')
    parser.add_argument('--webhook', default=None, help='URL to POST events to (overrides roster)')
    parser.add_argument('--json', action='store_true', help='print each poll summary as JSON')
    parser.add_argument('--quiet', action='store_true', help='print nothing in human mode')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    roster = load_roster(args.roster)
    roster_dir = os.path.dirname(roster['path'])
    if args.sim:
        wanted = set(x.strip().lower() for x in args.sim.split(',') if x.strip())
        roster['sims'] = [s for s in roster['sims']
                          if s['sim_id'].lower() in wanted or s['name'].lower() in wanted]
        if not roster['sims']:
            print('error: --sim did not match any roster entry', file=sys.stderr)
            return 2
    routines_path = args.routines
    if not routines_path:
        default_routines = (roster.get('sims') or [{}])[0].get('routines') or 'routines.yaml'
        if os.path.isabs(default_routines):
            routines_path = default_routines
        else:
            candidate = os.path.join(roster_dir, default_routines)
            routines_path = candidate if os.path.exists(candidate) else os.path.join(HERE, default_routines)
    routines = load_routines(routines_path)

    bridge_cfg = roster.get('bridge') or {}
    base_url = args.base_url or bridge_cfg.get('url') or os.environ.get('S4BRIDGE_URL') or s4cli.DEFAULT_URL
    token = args.token if args.token is not None else (bridge_cfg.get('token') or os.environ.get('S4BRIDGE_TOKEN') or '')
    log_dir = args.log_dir
    if not log_dir:
        cfg_log = (roster.get('autopilot') or {}).get('log_dir') or 'logs'
        log_dir = cfg_log if os.path.isabs(cfg_log) else os.path.join(roster_dir, cfg_log)
    client = s4cli.Client(base_url, token=token, timeout=15.0)
    pilot = Autopilot(roster, routines, client, yield_path=args.yield_file, dry_run=args.dry_run,
                      log_dir=log_dir, webhook=args.webhook, events_enabled=not args.no_events)
    max_polls = 1 if args.once else args.polls
    try:
        if max_polls is not None:
            summary = None
            for _ in range(max_polls):
                summary = pilot.poll()
                if args.json:
                    print(json.dumps(summary, ensure_ascii=False, default=str))
                elif not args.quiet:
                    _print_summary(summary)
                if max_polls > 1 and _ < max_polls - 1:
                    time.sleep(float(args.interval if args.interval is not None else 5))
            return 0
        interval = args.interval
        cfg = roster.get('autopilot') or {}
        if interval is None:
            interval = float(cfg.get('poll_seconds', 5))
        while True:
            try:
                summary = pilot.poll()
            except Exception as exc:  # keep the AFK daemon alive no matter what
                summary = {'ready': False, 'ts': round(time.time(), 3), 'error': 'poll crashed: %s' % exc}
                pilot._append_jsonl('autopilot_polls.jsonl', summary)
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, default=str), flush=True)
            elif not args.quiet:
                _print_summary(summary)
                sys.stdout.flush()
            time.sleep(max(0.0, float(interval)))
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
