#!/usr/bin/env python3
"""snapshot.py - dump the live game state + personas into one readable file.

Agents should not have to fire ten HTTP calls (and a handful of /exec probes)
just to learn what is going on in the save.  This script pulls everything once
and writes it to ``external/state/snapshot.yaml`` (human / LLM friendly) and
``external/state/snapshot.json`` (exact same data, for tooling).

What goes in:

* ``meta``          - game clock, funds, household, dialogs, alerts
* ``roster``        - roster.yaml entries + persona cards (the "who is who")
* ``sims``          - one block per household member: basics, needs, mood,
                      career, aspiration, skills, traits, preferences,
                      relationships (with decoded labels), family (genealogy),
                      current queue and WickedWhims statistics / partners
* ``zone_others``   - the other sims currently loaded in the zone (not ours)
* ``ww``            - active WickedWhims instances + recently used / most
                      played animations (only when WickedWhims is installed)

Only the Python standard library is used (no pyyaml / requests).

Usage:
    python external/snapshot.py                  # write state/snapshot.{yaml,json}
    python external/snapshot.py --watch 30       # refresh every 30 seconds
    python external/snapshot.py --no-ww          # skip the in-game /exec probe
    python external/snapshot.py --out DIR        # write somewhere else
    python external/snapshot.py --print          # also print the YAML to stdout
    python external/snapshot.py --url http://127.0.0.1:8765
"""

import argparse
import datetime
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simple_yaml  # noqa: E402
from s4cli import CliError, Client, DEFAULT_URL  # noqa: E402

ROOT = os.path.dirname(HERE)
DEFAULT_OUT = os.path.join(HERE, 'state')
DEFAULT_ROSTER = os.path.join(HERE, 'roster.yaml')

# Optional local helpers: decoded relationship labels (game_api) and Chinese
# label tables (decision).  Both are optional so the snapshot still works if
# those modules change or disappear.
_REL_LABELS = None
_DECISION = None
try:
    if os.path.join(ROOT, 'in_game_mod') not in sys.path:
        sys.path.insert(0, os.path.join(ROOT, 'in_game_mod'))
    from s4bridge.game_api import _relationship_labels as _REL_LABELS  # noqa: E402
except Exception:  # pragma: no cover - optional
    _REL_LABELS = None
try:
    import decision as _DECISION  # noqa: E402
except Exception:  # pragma: no cover - optional
    _DECISION = None

NEED_WARN = 25
REL_LIMIT = 8
REL_BITS = 6
SKILL_LIMIT = 14
# Only these six are real motives; the rest (Werewolf_Fury, WitchOccult_Charge,
# ...) are occult meters and must not raise "needs attention" alerts.
CORE_NEEDS = ('Hunger', 'Bladder', 'Energy', 'Hygiene', 'Social', 'Fun')


# --------------------------------------------------------------------- /exec
_EXEC_CODE = r'''
import json, io, re
mgr = adapter._sim_info_manager()
IDS = __IDS__
out = {'sims': {}, 'active': [], 'recent_animations': [], 'top_animations': []}

def _name(sid):
    try:
        si = mgr.get(int(sid))
    except Exception:
        si = None
    if si is None:
        return None
    name = ((getattr(si, 'first_name', '') or '') + ' ' + (getattr(si, 'last_name', '') or '')).strip()
    return name or None

def _anim(ai):
    info = {}
    s = ''
    try:
        s = str(ai.get_display_name())
    except Exception:
        s = ''
    if (not s) or 'object at 0x' in s:
        try:
            s = str(ai.get_original_string_display_name())
        except Exception:
            s = ''
    if 'object at 0x' in s:
        s = ''
    info['name'] = s or None
    try:
        info['author'] = str(ai.get_author())
    except Exception:
        pass
    try:
        info['category'] = str(ai.get_sex_category()).split('.')[-1]
    except Exception:
        pass
    try:
        info['locations'] = [str(l).split('.')[-1] for l in (ai.get_locations() or ())]
    except Exception:
        pass
    try:
        info['actors'] = len(ai.get_actors() or ())
    except Exception:
        pass
    try:
        info['id'] = str(ai.get_identifier())[:8]
    except Exception:
        pass
    return info

try:
    gc = services.game_clock_service()
    out['game_time'] = str(gc.now())
    out['clock_speed'] = str(gc.clock_speed).split('.')[-1]
except Exception as exc:
    out['clock_error'] = repr(exc)

ww_ok = False
try:
    from turbolib2.wrappers.sim.sim import TurboSim
    import wickedwhims.main.game_handlers.sim_statistics as WWStats
    ww_ok = True
except Exception:
    ww_ok = False
out['ww_available'] = ww_ok

def _family(si):
    g = getattr(si, 'genealogy', None)
    if g is None:
        return None
    def ids(*names):
        for n in names:
            fn = getattr(g, n, None)
            if callable(fn):
                try:
                    return [int(x) for x in fn()]
                except Exception:
                    pass
        return []
    parents = ids('get_parent_sim_ids', 'get_parent_sim_ids_gen')
    siblings = ids('get_siblings_sim_ids_gen')
    children = ids('get_children_sim_ids_gen')
    grandparents = ids('get_grandparent_sim_ids_gen')
    family = ids('get_family_sim_ids_gen')
    mine = int(getattr(si, 'sim_id', 0))
    used = set(parents) | set(siblings) | set(children) | set(grandparents) | {mine}
    other = [x for x in family if x not in used]
    def entry(tid):
        rel = None
        try:
            b = g.get_family_relationship_bit(tid)
            rel = getattr(b, '__name__', None) or (str(b) if b is not None else None)
        except Exception:
            pass
        return {'sim_id': str(tid), 'name': _name(tid) or ('Sim %s' % tid), 'relation': rel}
    res = {}
    for key, lst in (('parents', parents), ('siblings', siblings), ('children', children),
                     ('grandparents', grandparents), ('other', other)):
        if lst:
            res[key] = [entry(x) for x in lst]
    return res

for sid in IDS:
    si = mgr.get(int(sid))
    if si is None:
        continue
    rec = {}
    if ww_ok:
        try:
            ts = TurboSim(si)
            stats = {}
            for key, d in WWStats.SIM_STATISTICS.items():
                if d.category == WWStats.SimStatisticCategory.SEX:
                    v = WWStats.get_sim_statistic(ts, key)
                    if v:
                        stats[key] = v
            rec['ww_stats'] = stats
        except Exception as exc:
            rec['ww_error'] = repr(exc)
    try:
        rt = si.relationship_tracker
        partners = []
        for rel in list(rt):
            tid = None
            try:
                tid = rel.get_other_sim_id(si.sim_id)
            except Exception:
                tid = getattr(rel, 'target_sim_id', None) or getattr(rel, 'sim_id', None)
            if tid is None or int(tid) == int(si.sim_id):
                continue
            bits = []
            try:
                for b in (rt.get_all_bits(int(tid)) or ()):
                    bits.append(b if isinstance(b, str) else (getattr(b, '__name__', None) or str(b)))
            except Exception:
                pass
            hit = [b for b in bits if 'woohoo' in b.lower() or 'woo_hoo' in b.lower()]
            if hit:
                partners.append({'sim_id': str(tid), 'name': _name(tid) or ('Sim %s' % tid), 'bits': hit[:4]})
        if partners:
            rec['ww_partners'] = partners
    except Exception as exc:
        rec['partners_error'] = repr(exc)
    try:
        fam = _family(si)
        if fam:
            rec['family'] = fam
    except Exception as exc:
        rec['family_error'] = repr(exc)
    out['sims'][str(sid)] = rec

# active WickedWhims sex instances
try:
    import importlib
    H = importlib.import_module('wickedwhims.sex.integral.sex_handlers.active_sex.active_sex_handlers')
    for inst in (H.get_active_sex_instances() or ()):
        item = {}
        try:
            sids = inst.get_actors_as_sim_id()
            item['actors'] = [{'sim_id': str(s), 'name': _name(s) or ('Sim %s' % s)} for s in (sids or [])]
        except Exception:
            pass
        try:
            ai = inst.get_animation_instance()
            if ai is not None:
                item['animation'] = _anim(ai)
        except Exception:
            pass
        try:
            loc = inst.get_location()
            item['location'] = [round(float(getattr(loc, 'x', 0.0)), 1),
                                round(float(getattr(loc, 'y', 0.0)), 1),
                                round(float(getattr(loc, 'z', 0.0)), 1),
                                int(getattr(loc, 'level', 0))]
        except Exception:
            pass
        try:
            item['state'] = str(inst.get_state()).split('.')[-1]
        except Exception:
            pass
        try:
            item['initiation_reason'] = str(inst.get_initiation_reason()).split('.')[-1]
        except Exception:
            pass
        out['active'].append(item)
except Exception as exc:
    out['active_error'] = repr(exc)

# recently used / most played animations (WW keeps these in saves/WickedWhimsMod)
try:
    import importlib
    AH = importlib.import_module('wickedwhims.sex.animations.animations_handler')
    AC = importlib.import_module('wickedwhims.sex.animations.utils.animations_count')
    AR = importlib.import_module('wickedwhims.sex.animations.utils.animations_recency')

    def _resolve(ident, count=None):
        try:
            ai = AH.get_available_sex_animation_from_identifier(ident)
        except Exception:
            ai = None
        if ai is None:
            return None
        d = _anim(ai)
        if count is not None:
            d['count'] = int(count) if float(count).is_integer() else round(float(count), 1)
        return d

    rows = []
    try:
        with io.open(AC._get_use_count_file_path(), 'r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if '=' in line:
                    k, v = line.strip().split('=', 1)
                    try:
                        rows.append((float(v), k))
                    except Exception:
                        pass
    except Exception:
        rows = []
    rows.sort(reverse=True)
    for c, ident in rows[:8]:
        d = _resolve(ident, c)
        if d:
            out['top_animations'].append(d)
    rids = []
    try:
        raw = io.open(AR._get_recently_used_animations_file_path(), 'r', encoding='utf-8', errors='replace').read()
        rids = re.findall(r'[0-9a-f]{40}', raw)
    except Exception:
        rids = []
    for ident in rids[:8]:
        d = _resolve(ident)
        if d:
            out['recent_animations'].append(d)
except Exception as exc:
    out['animations_error'] = repr(exc)

print(json.dumps(out, ensure_ascii=False, separators=(',', ':')))
'''


def _exec_probe(client, sim_ids, timeout=15.0):
    """Run the enrichment probe in the game and return its JSON (or {})."""
    code = _EXEC_CODE.replace('__IDS__', json.dumps([str(s) for s in sim_ids]))
    status, payload = client.request('POST', '/exec', {'code': code, 'timeout': timeout})
    if status != 200 or not payload.get('ok'):
        return {}
    data = payload.get('data') or {}
    if data.get('error'):
        return {}
    text = (data.get('stdout') or '').strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except Exception:
        # stdout may be truncated by the bridge; try the last {...} line
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith('{') and line.endswith('}'):
                try:
                    return json.loads(line)
                except Exception:
                    continue
        return {}


# ------------------------------------------------------------------- helpers
def _load_roster(path):
    try:
        data = simple_yaml.load_file(path)
    except Exception:
        return [], {}
    base = os.path.dirname(os.path.abspath(path))
    entries = []
    for item in (data.get('sims') or []):
        if not isinstance(item, dict):
            continue
        persona_file = item.get('persona') or ''
        persona_text = None
        if persona_file:
            full = persona_file if os.path.isabs(persona_file) else os.path.join(base, persona_file)
            try:
                with open(full, 'r', encoding='utf-8') as fh:
                    persona_text = fh.read().strip()
            except OSError:
                persona_text = None
        entries.append({
            'sim_id': str(item.get('sim_id') or ''),
            'name': item.get('name'),
            'operator': item.get('operator'),
            'autonomy': item.get('autonomy'),
            'persona_file': persona_file or None,
            'persona': persona_text,
        })
    defaults = data.get('defaults') if isinstance(data.get('defaults'), dict) else {}
    return entries, defaults


def _find_roster_entry(roster, sim):
    for entry in roster:
        if entry.get('sim_id') and entry['sim_id'] == str(sim.get('sim_id')):
            return entry
    for entry in roster:
        if entry.get('name') and entry['name'] == sim.get('name'):
            return entry
    return None


def _zh_labels(labels):
    if not labels or _DECISION is None:
        return ''
    parts = []
    for key, table in (('family', 'FAMILY_LABELS'), ('romance', 'ROMANCE_LABELS'), ('milestones', 'MILESTONE_LABELS')):
        mapping = getattr(_DECISION, table, {})
        for token in (labels.get(key) or []):
            parts.append(mapping.get(token, token))
    for key, table in (('friendship', 'FRIENDSHIP_LABELS'), ('attraction', 'ATTRACTION_LABELS')):
        mapping = getattr(_DECISION, table, {})
        token = labels.get(key)
        if token:
            parts.append(mapping.get(token, token))
    seen = []
    for part in parts:
        if part not in seen:
            seen.append(part)
    return '、'.join(seen)


def _needs_list(state):
    out = {}
    for item in (state.get('needs') or []):
        if isinstance(item, dict) and item.get('name') is not None:
            try:
                out[item['name']] = round(float(item.get('value')))
            except (TypeError, ValueError):
                out[item['name']] = item.get('value')
    return out


def _skills_map(state, limit=SKILL_LIMIT):
    rows = []
    for item in (state.get('skills') or []):
        if isinstance(item, dict) and item.get('name'):
            rows.append((item.get('level') or 0, item['name']))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            rows.append((item[1] or 0, item[0]))
    rows.sort(reverse=True)
    return dict((name, level) for level, name in rows[:limit])


def _career_list(state):
    out = []
    for item in (state.get('career') or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '')
        if name.startswith('career_'):
            name = name[len('career_'):]
        row = {'name': name, 'level': item.get('level')}
        if item.get('level_name'):
            row['level_name'] = item['level_name']
        if item.get('at_work'):
            row['at_work'] = item['at_work']
        out.append(row)
    return out


def _preferences(pref):
    if not isinstance(pref, dict):
        return None
    out = {}
    if pref.get('orientation'):
        out['orientation'] = pref['orientation']
    attracted = pref.get('attracted_to') or {}
    if isinstance(attracted, dict):
        out['attracted_to'] = [k for k, v in attracted.items() if v]
    woohoo = pref.get('woohoo_interests') or {}
    if isinstance(woohoo, dict):
        out['woohoo_interests'] = [k for k, v in woohoo.items() if v]
    if pref.get('exploring_sexuality') is not None:
        out['exploring_sexuality'] = bool(pref['exploring_sexuality'])
    traits = pref.get('wickedwhims_traits') or []
    if traits:
        short = []
        for t in traits:
            t = str(t)
            if ':' in t:
                t = t.rsplit(':', 1)[-1]
            t = t.replace('WickedWhims_Trait_', '')
            if t and t not in short:
                short.append(t)
        out['ww_traits'] = short
    return out or None


def _relationships(state, limit=REL_LIMIT, bits_limit=REL_BITS):
    rows = []
    for rel in (state.get('relationships') or [])[:limit]:
        if not isinstance(rel, dict):
            continue
        bits = rel.get('bits') or []
        labels = rel.get('labels')
        if labels is None and _REL_LABELS is not None:
            try:
                labels = _REL_LABELS(bits)
            except Exception:
                labels = None
        row = {
            'sim_id': str(rel.get('sim_id')),
            'name': rel.get('name'),
            'friendship': rel.get('friendship'),
            'romance': rel.get('romance'),
            'household': bool(rel.get('is_household')),
        }
        if rel.get('depth') is not None:
            row['depth'] = rel.get('depth')
        if labels:
            trimmed = dict((k, v) for k, v in labels.items() if v not in (None, '', []))
            if trimmed:
                row['labels'] = trimmed
            zh = _zh_labels(labels)
            if zh:
                row['zh'] = zh
        if bits:
            row['bits'] = bits[:bits_limit]
        rows.append(row)
    return rows


def _family(exec_rec):
    fam = (exec_rec or {}).get('family')
    if not isinstance(fam, dict):
        return None
    out = {}
    for key in ('parents', 'siblings', 'children', 'grandparents', 'other'):
        if fam.get(key):
            out[key] = [{'name': e.get('name'), 'sim_id': e.get('sim_id'), 'relation': e.get('relation')}
                        for e in fam[key]]
    return out or None


def _ww_block(exec_rec):
    rec = exec_rec or {}
    stats = rec.get('ww_stats')
    partners = rec.get('ww_partners')
    if not stats and not partners:
        return None
    block = {}
    if stats:
        block.update(stats)
    if partners:
        block['partners'] = [{'name': p.get('name'), 'sim_id': p.get('sim_id'), 'bits': p.get('bits')}
                             for p in partners]
    return block


def _queue(state, zone_entry):
    items = []
    for q in (state.get('interaction_queue') or []):
        if not isinstance(q, dict):
            continue
        items.append({
            'name': q.get('name'),
            'target': q.get('target'),
            'running': bool(q.get('is_running')),
        })
    current = (zone_entry or {}).get('current_interaction') or state.get('sim', {}).get('current_interaction')
    return {'interaction': current, 'queue': items[:6]}


def _alerts(sims):
    alerts = []
    for sim in sims:
        low = ['%s %s' % (k, v) for k, v in (sim.get('needs') or {}).items()
               if k in CORE_NEEDS and isinstance(v, (int, float)) and v < NEED_WARN]
        if low:
            alerts.append('%s：%s' % (sim.get('name'), '、'.join(low)))
    return alerts


# ------------------------------------------------------------------- collect
def collect(client, roster_path=DEFAULT_ROSTER, with_ww=True, timeout=15.0, full=False):
    status, health = client.request('GET', '/health')
    health_data = health.get('data') if isinstance(health, dict) else {}
    if not (health.get('ok') if isinstance(health, dict) else False):
        raise CliError('bridge answered HTTP %s: %s' % (status, health.get('error') if isinstance(health, dict) else health))

    status, sims_resp = client.request('GET', '/sims')
    zone_sims = (sims_resp.get('data') or {}).get('sims') or []

    roster, defaults = _load_roster(roster_path)

    # Which household is "ours"?  Prefer the one a roster entry points at,
    # otherwise the household with the most sims in the zone.
    hh_counts = {}
    hh_names = {}
    for s in zone_sims:
        hid = str(s.get('household_id'))
        hh_counts[hid] = hh_counts.get(hid, 0) + 1
        hh_names[hid] = s.get('household_name')
    roster_ids = set(e['sim_id'] for e in roster if e.get('sim_id'))
    roster_names = set(e['name'] for e in roster if e.get('name'))
    household_id = None
    for s in zone_sims:
        if str(s.get('sim_id')) in roster_ids or s.get('name') in roster_names:
            household_id = str(s.get('household_id'))
            break
    if household_id is None and hh_counts:
        household_id = max(hh_counts.items(), key=lambda kv: kv[1])[0]

    household_sims = [s for s in zone_sims if str(s.get('household_id')) == household_id]
    other_sims = [s for s in zone_sims if str(s.get('household_id')) != household_id]
    by_id = dict((str(s.get('sim_id')), s) for s in zone_sims)

    # Full state for household members
    states = {}
    for s in household_sims:
        sid = str(s.get('sim_id'))
        try:
            st, payload = client.request('GET', '/sim/%s/state' % sid)
            if payload.get('ok'):
                states[sid] = payload.get('data') or {}
        except CliError:
            raise
        except Exception:
            pass

    probe = {}
    if with_ww and states:
        try:
            probe = _exec_probe(client, list(states.keys()), timeout=timeout)
        except Exception:
            probe = {}
    probe_sims = probe.get('sims') or {}

    # dialogs
    dialogs_open = 0
    dialog_auto = None
    try:
        st, dlg = client.request('GET', '/dialogs')
        if dlg.get('ok'):
            d = dlg.get('data') or {}
            dialogs_open = int(d.get('count') or 0)
            dialog_auto = (d.get('status') or {}).get('settings', {}).get('auto')
    except Exception:
        pass

    funds = None
    for s in household_sims:
        st = states.get(str(s.get('sim_id'))) or {}
        f = st.get('funds')
        if isinstance(f, dict) and f.get('money') is not None:
            funds = f.get('money')
            break

    sims_out = []
    for s in household_sims:
        sid = str(s.get('sim_id'))
        st = states.get(sid) or {}
        base = st.get('sim') or s
        entry = _find_roster_entry(roster, base)
        needs = _needs_list(st)
        rec = {
            'sim_id': sid,
            'name': base.get('name'),
            'operator': entry.get('operator') if entry else None,
            'autonomy': entry.get('autonomy') if entry else defaults.get('autonomy'),
            'persona_file': entry.get('persona_file') if entry else None,
            'persona': entry.get('persona') if entry else None,
            'gender': base.get('gender'),
            'age': base.get('age'),
            'species': base.get('species'),
            'occult': base.get('occult'),
            'selectable': base.get('is_selectable'),
            'mood': (st.get('mood') or {}).get('name') if isinstance(st.get('mood'), dict) else st.get('mood'),
            'needs': needs,
            'needs_low': [k for k, v in needs.items() if k in CORE_NEEDS and isinstance(v, (int, float)) and v < NEED_WARN],
            'career': _career_list(st),
            'aspiration': st.get('aspiration'),
            'skills': _skills_map(st),
            'traits': [t for t in (st.get('traits') or [])][:12],
            'preferences': _preferences(st.get('preferences')),
            'current': _queue(st, by_id.get(sid)),
            'relationships': _relationships(st, limit=99 if full else REL_LIMIT,
                                            bits_limit=99 if full else REL_BITS),
        }
        fam = _family(probe_sims.get(sid))
        if fam:
            rec['family'] = fam
        ww = _ww_block(probe_sims.get(sid))
        if ww:
            rec['ww'] = ww
        sims_out.append(rec)

    roster_out = []
    for entry in roster:
        item = dict(entry)
        item['present'] = bool(entry.get('sim_id') in by_id or
                               any(e.get('name') == entry.get('name') for e in zone_sims))
        roster_out.append(item)

    ww_out = {}
    if probe:
        if probe.get('active'):
            ww_out['active'] = probe['active']
        if probe.get('recent_animations'):
            ww_out['recent_animations'] = probe['recent_animations']
        if probe.get('top_animations'):
            ww_out['top_animations'] = probe['top_animations']

    meta = {
        'generated_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'source': '%s (bridge + /exec)' % client.base_url,
        'bridge_version': health_data.get('version'),
        'game_ready': (health_data.get('game') or {}).get('ready'),
        'game_time': probe.get('game_time'),
        'clock_speed': probe.get('clock_speed'),
        'zone_id': str((sims_resp.get('data') or {}).get('zone_id') or ''),
        'zone_sims': len(zone_sims),
        'household': hh_names.get(household_id),
        'household_id': household_id,
        'funds': funds,
        'dialogs_open': dialogs_open,
        'dialog_auto': dialog_auto,
    }
    if ww_out:
        meta['wickedwhims'] = True

    snapshot = {
        'meta': meta,
        'roster': roster_out,
        'sims': sims_out,
        'zone_others': [{'sim_id': str(s.get('sim_id')), 'name': s.get('name'),
                         'household': s.get('household_name'), 'current': s.get('current_interaction')}
                        for s in other_sims],
        'ww': ww_out,
    }
    snapshot['meta']['alerts'] = _alerts(sims_out)
    return snapshot


# ---------------------------------------------------------------------- YAML
_PLAIN_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_.\-]*$')
_NUMERIC = re.compile(r'^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$')
_YAML_WORDS = ('true', 'false', 'yes', 'no', 'on', 'off', 'null', '~', 'y', 'n')
_SPECIAL = set(':#{}[]&*!|>\'"%@`\n\r\t,')


def _needs_quote(text):
    if text == '':
        return True
    if text != text.strip():
        return True
    if text.lower() in _YAML_WORDS:
        return True
    if _NUMERIC.match(text):
        return True
    if text[0] in '-?:,[]{}#&*!|>\'"%@`':
        return True
    if any(ch in _SPECIAL for ch in text):
        return True
    return False


def _scalar(value):
    if value is None:
        return 'null'
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return 'null'
        return repr(value)
    text = str(value)
    if '\n' in text:
        return json.dumps(text, ensure_ascii=False)
    return json.dumps(text, ensure_ascii=False) if _needs_quote(text) else text


def _inline(value):
    """One-line flow rendering of a scalar / list / map (None if not possible)."""
    if isinstance(value, dict):
        if not value:
            return '{}'
        parts = []
        for k, v in value.items():
            inner = _inline(v)
            if inner is None:
                return None
            parts.append('%s: %s' % (_key(k), inner))
        return '{%s}' % ', '.join(parts)
    if isinstance(value, (list, tuple)):
        if not value:
            return '[]'
        parts = []
        for v in value:
            inner = _inline(v)
            if inner is None:
                return None
            parts.append(inner)
        return '[%s]' % ', '.join(parts)
    if isinstance(value, str) and '\n' in value:
        return None
    return _scalar(value)


def _flow(value):
    """Render a small collection as a one-line flow collection (or None)."""
    if not isinstance(value, (dict, list, tuple)):
        return None
    text = _inline(value)
    if text is None:
        return None
    return text if len(text) <= 120 else None


def _key(key):
    text = str(key)
    return text if _PLAIN_KEY.match(text) else json.dumps(text, ensure_ascii=False)


def _emit_mapping(mapping, indent, out):
    pad = ' ' * indent
    for key, value in mapping.items():
        k = _key(key)
        if isinstance(value, dict) and value:
            flow = _flow(value)
            if flow is not None:
                out.append('%s%s: %s' % (pad, k, flow))
            else:
                out.append('%s%s:' % (pad, k))
                _emit_mapping(value, indent + 2, out)
        elif isinstance(value, (list, tuple)) and value:
            flow = _flow(value)
            if flow is not None:
                out.append('%s%s: %s' % (pad, k, flow))
            else:
                out.append('%s%s:' % (pad, k))
                _emit_list(value, indent + 2, out)
        elif isinstance(value, str) and '\n' in value:
            out.append('%s%s: |' % (pad, k))
            for line in value.split('\n'):
                out.append(('%s%s' % (pad + '  ', line)).rstrip())
        else:
            if isinstance(value, dict):
                rendered = '{}'
            elif isinstance(value, (list, tuple)):
                rendered = '[]'
            else:
                rendered = _scalar(value)
            out.append('%s%s: %s' % (pad, k, rendered))


def _emit_list(items, indent, out):
    pad = ' ' * indent
    for item in items:
        if isinstance(item, dict) and item:
            sub = []
            _emit_mapping(item, indent + 2, sub)
            first = sub[0][indent + 2:]
            out.append('%s- %s' % (pad, first))
            out.extend(sub[1:])
        elif isinstance(item, (list, tuple)) and item:
            out.append('%s-' % pad)
            _emit_list(item, indent + 2, out)
        elif isinstance(item, str) and '\n' in item:
            out.append('%s- |' % pad)
            for line in item.split('\n'):
                out.append(('%s%s' % (pad + '  ', line)).rstrip())
        else:
            out.append('%s- %s' % (pad, _scalar(item)))


def dump_yaml(data):
    """Render ``data`` as block-style YAML (stdlib only)."""
    lines = ['# generated by external/snapshot.py - do not edit by hand']
    if isinstance(data, dict):
        _emit_mapping(data, 0, lines)
    elif isinstance(data, (list, tuple)):
        _emit_list(data, 0, lines)
    else:
        lines.append(_scalar(data))
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------------- main
def write_snapshot(snapshot, out_dir=DEFAULT_OUT):
    os.makedirs(out_dir, exist_ok=True)
    yaml_path = os.path.join(out_dir, 'snapshot.yaml')
    json_path = os.path.join(out_dir, 'snapshot.json')
    yaml_text = dump_yaml(snapshot)
    with open(yaml_path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(yaml_text)
    with open(json_path, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(snapshot, fh, ensure_ascii=False, indent=1)
        fh.write('\n')
    return yaml_path, json_path


def _summary_line(snapshot):
    meta = snapshot.get('meta') or {}
    alerts = meta.get('alerts') or []
    return '%s | %s | funds %s | %d sims | dialogs %s | alerts %d' % (
        meta.get('generated_at'), meta.get('game_time'), meta.get('funds'),
        len(snapshot.get('sims') or []), meta.get('dialogs_open'), len(alerts))


def build_parser():
    parser = argparse.ArgumentParser(description='Dump live game state + personas to state/snapshot.{yaml,json}')
    parser.add_argument('--url', default=None, help='bridge URL (env S4BRIDGE_URL, default %s)' % DEFAULT_URL)
    parser.add_argument('--token', default=None, help='bearer token (env S4BRIDGE_TOKEN)')
    parser.add_argument('--roster', default=DEFAULT_ROSTER, help='roster.yaml path')
    parser.add_argument('--out', default=DEFAULT_OUT, help='output directory (default external/state)')
    parser.add_argument('--no-ww', action='store_true', help='skip the in-game /exec probe (no WW stats/family)')
    parser.add_argument('--full', action='store_true', help='keep every relationship and every raw bit (bigger file)')
    parser.add_argument('--timeout', type=float, default=15.0, help='HTTP / exec timeout seconds')
    parser.add_argument('--watch', type=float, default=0, metavar='SECONDS',
                        help='keep refreshing every N seconds (0 = run once)')
    parser.add_argument('--print', dest='print_yaml', action='store_true', help='print the YAML to stdout')
    parser.add_argument('--quiet', action='store_true', help='print nothing on success')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    url = args.url or os.environ.get('S4BRIDGE_URL') or DEFAULT_URL
    token = args.token or os.environ.get('S4BRIDGE_TOKEN') or ''
    client = Client(url, token, timeout=args.timeout)
    while True:
        try:
            snapshot = collect(client, roster_path=args.roster, with_ww=not args.no_ww,
                               timeout=args.timeout, full=args.full)
        except CliError as exc:
            sys.stderr.write('snapshot: %s\n' % exc)
            if not args.watch:
                return 2
        except Exception as exc:  # pragma: no cover - defensive
            sys.stderr.write('snapshot: unexpected error: %r\n' % (exc,))
            if not args.watch:
                return 1
        else:
            yaml_path, json_path = write_snapshot(snapshot, args.out)
            if args.print_yaml:
                sys.stdout.write(dump_yaml(snapshot))
            elif not args.quiet:
                sys.stdout.write(_summary_line(snapshot) + '\n')
                sys.stdout.write('wrote %s\nwrote %s\n' % (yaml_path, json_path))
        if not args.watch:
            return 0
        try:
            time.sleep(max(1.0, args.watch))
        except KeyboardInterrupt:
            return 0


if __name__ == '__main__':
    sys.exit(main())
