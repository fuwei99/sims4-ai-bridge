#!/usr/bin/env python3
"""memory.py - long-term memory for sims (episodes + profile + daily digests).

The decision layer already gets a short rolling window of raw logs; this store
turns that stream into durable, retrievable memory that survives restarts and
log rotation:

* ``<sim_id>.jsonl`` - append-only episodes (actions, events, relationship
  changes, daily digests). Each has ``ts``, ``day``, ``kind``, ``text``,
  ``importance`` (0..1) and ``tags``.
* ``<sim_id>.json``  - consolidated profile: name, traits, relationship
  snapshots (with first_seen / updated_at), action counts, per-day buckets
  with summaries, and digest bookkeeping.

What makes it "long-term" rather than just a log:

* **Salience**: every episode is weighted by importance and decays with a
  7-day half-life, so a fire last month still outranks a boring meal.
* **Consolidation**: ``digest()`` compresses each finished day into one
  summary line ("2026-12-31：做了 14 件事（eat×5…）；发生 fire×1") that stays
  in the profile even after raw episodes are pruned.
* **Relationship tracking**: ``observe_state()`` diffs relationship scores and
  writes an episode when friendship/romance moves by >= 5 points.
* **Retrieval**: ``recall()`` mixes stable facts (traits / important people /
  habits), recent digests and the most salient or context-relevant older
  episodes (mentions of nearby sims, low needs, query words).

Used by ``autopilot.py`` (writes + feeds the decision brief) and
``agents/agent_env.py`` (briefing), and runnable on its own:

    python external/memory.py --sim 720875380115243027 show
    python external/memory.py --sim 720875380115243027 add "第一次自己做了饭"
    python external/memory.py --sim 720875380115243027 digest
    python external/memory.py --sim 720875380115243027 recall --query 陈阿野
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

DEFAULT_ROOT = os.path.join(HERE, 'logs', 'memory')
SEVERITY_IMPORTANCE = {'critical': 0.95, 'high': 0.75, 'warning': 0.5, 'info': 0.25}
RELATIONSHIP_DELTA = 5.0
MAX_DAYS = 30


def _day_of(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d')
    except Exception:
        return '1970-01-01'


def _fmt(value):
    try:
        return '%d' % round(float(value))
    except (TypeError, ValueError):
        return '?'


def _safe_name(sim_id):
    text = str(sim_id or 'unknown')
    return ''.join(ch if ch.isalnum() or ch in '-_.' else '_' for ch in text) or 'unknown'


def _read_jsonl(path):
    out = []
    if not path or not os.path.exists(path):
        return out
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    out.append(record)
    except OSError:
        return out
    return out


class MemoryStore(object):
    def __init__(self, root=None, max_episodes=1000, half_life_days=7.0):
        self.root = root or DEFAULT_ROOT
        self.max_episodes = max(50, int(max_episodes or 1000))
        self.half_life_days = float(half_life_days or 7.0)

    # ------------------------------------------------------------------ paths / io
    def sim_dir(self):
        return self.root

    def episodes_path(self, sim_id):
        return os.path.join(self.root, _safe_name(sim_id) + '.jsonl')

    def profile_path(self, sim_id):
        return os.path.join(self.root, _safe_name(sim_id) + '.json')

    def _default_profile(self, sim_id):
        return {'sim_id': str(sim_id), 'name': None, 'traits': [], 'relationships': {},
                'action_counts': {}, 'days': {}, 'created_at': None, 'updated_at': None,
                'last_digest_ts': None, 'last_digest_day': None}

    def _load_profile(self, sim_id):
        path = self.profile_path(sim_id)
        prof = self._default_profile(sim_id)
        if not os.path.exists(path):
            return prof
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                for key, value in prof.items():
                    data.setdefault(key, value)
                for key in ('relationships', 'action_counts', 'days'):
                    if not isinstance(data.get(key), dict):
                        data[key] = {}
                if not isinstance(data.get('traits'), list):
                    data['traits'] = []
                return data
        except (OSError, ValueError):
            pass
        return prof

    def _save_profile(self, sim_id, prof):
        os.makedirs(self.root, exist_ok=True)
        path = self.profile_path(sim_id)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(prof, fh, ensure_ascii=False, indent=1, sort_keys=True, default=str)
        os.replace(tmp, path)

    def _read_episodes(self, sim_id):
        return _read_jsonl(self.episodes_path(sim_id))

    def _append_episode(self, sim_id, record):
        os.makedirs(self.root, exist_ok=True)
        path = self.episodes_path(sim_id)
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + '\n')
        self._prune_episodes(sim_id)

    def _prune_episodes(self, sim_id):
        path = self.episodes_path(sim_id)
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                lines = [line for line in fh if line.strip()]
        except OSError:
            return
        if len(lines) <= int(self.max_episodes * 1.5):
            return
        keep = lines[-self.max_episodes:]
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as fh:
                fh.writelines(keep)
            os.replace(tmp, path)
        except OSError:
            pass

    # ------------------------------------------------------------------ writes
    def remember(self, sim_id, text, kind='note', importance=0.5, tags=None, ts=None):
        ts = float(ts if ts is not None else time.time())
        record = {'ts': ts, 'day': _day_of(ts), 'kind': kind, 'text': str(text),
                  'importance': max(0.0, min(1.0, float(importance))),
                  'tags': [str(t) for t in (tags or []) if t]}
        self._append_episode(sim_id, record)
        return record

    def _bucket(self, prof, day):
        days = prof.setdefault('days', {})
        bucket = days.get(day)
        if not isinstance(bucket, dict):
            bucket = {}
        bucket.setdefault('actions', {})
        bucket.setdefault('events', {})
        days[day] = bucket
        return bucket

    def record_action(self, sim_id, action, ok=True, need=None, ts=None, note=None):
        ts = float(ts if ts is not None else time.time())
        day = _day_of(ts)
        prof = self._load_profile(sim_id)
        name = prof.get('name') or sim_id
        action = str(action or '?')
        text = '让%s做了 %s（%s）' % (name, action, '成功' if ok else '失败')
        if note:
            text += ' [%s]' % note
        importance = 0.45 if not ok else 0.35
        tags = [action] + ([str(need)] if need else [])
        if not ok:
            tags.append('failed')
        self.remember(sim_id, text, kind='action', importance=importance, tags=tags, ts=ts)
        counts = prof.setdefault('action_counts', {})
        counts[action] = int(counts.get(action) or 0) + 1
        bucket = self._bucket(prof, day)
        bucket['actions'][action] = int(bucket['actions'].get(action) or 0) + 1
        prof['updated_at'] = ts
        self._save_profile(sim_id, prof)
        return text

    def record_event(self, sim_id, event_type, message, severity='info', ts=None):
        ts = float(ts if ts is not None else time.time())
        day = _day_of(ts)
        event_type = str(event_type or 'event')
        prof = self._load_profile(sim_id)
        importance = SEVERITY_IMPORTANCE.get(str(severity or 'info').lower(), 0.3)
        self.remember(sim_id, str(message or event_type), kind='event', importance=importance,
                      tags=[event_type, str(severity or 'info')], ts=ts)
        bucket = self._bucket(prof, day)
        bucket['events'][event_type] = int(bucket['events'].get(event_type) or 0) + 1
        prof['updated_at'] = ts
        self._save_profile(sim_id, prof)
        return event_type

    def observe_state(self, state, ts=None):
        """Update profile facts from a /sim/{id}/state snapshot; log relationship changes."""
        ts = float(ts if ts is not None else time.time())
        state = state or {}
        sim = state.get('sim') or {}
        sim_id = str(sim.get('sim_id') or '')
        if not sim_id:
            return []
        prof = self._load_profile(sim_id)
        changed = False
        created = []
        name = sim.get('name')
        if name and prof.get('name') != name:
            prof['name'] = name
            changed = True
        traits = [str(t) for t in (state.get('traits') or []) if t]
        if traits and prof.get('traits') != traits:
            prof['traits'] = traits[:12]
            changed = True
        if prof.get('created_at') is None:
            prof['created_at'] = ts
            changed = True
        rels = prof.setdefault('relationships', {})
        for rel in state.get('relationships') or []:
            if not isinstance(rel, dict):
                continue
            rid = str(rel.get('sim_id') or '')
            if not rid:
                continue
            cur = rels.get(rid)
            f = rel.get('friendship')
            r = rel.get('romance')
            rname = rel.get('name') or (cur or {}).get('name') or rid
            if not isinstance(cur, dict):
                rels[rid] = {'name': rname, 'friendship': f, 'romance': r,
                             'is_household': bool(rel.get('is_household')),
                             'first_seen': ts, 'updated_at': ts}
                changed = True
                if abs(float(f or 0)) + abs(float(r or 0)) >= 10:
                    text = '认识了%s（友谊 %s，浪漫 %s）' % (rname, _fmt(f), _fmt(r))
                    self.remember(sim_id, text, kind='relationship', importance=0.6,
                                  tags=['relationship', rname], ts=ts)
                    created.append(text)
                continue
            for label, key, prev, value in (('友谊', 'friendship', cur.get('friendship'), f),
                                            ('浪漫', 'romance', cur.get('romance'), r)):
                if prev is None or value is None:
                    continue
                try:
                    delta = float(value) - float(prev)
                except (TypeError, ValueError):
                    continue
                if abs(delta) >= RELATIONSHIP_DELTA:
                    text = '%s 的%s从 %s 变到 %s（%+d）' % (rname, label, _fmt(prev), _fmt(value), round(delta))
                    self.remember(sim_id, text, kind='relationship', importance=0.6,
                                  tags=['relationship', rname], ts=ts)
                    created.append(text)
            if (cur.get('name') != rname or cur.get('friendship') != f
                    or cur.get('romance') != r or cur.get('is_household') != bool(rel.get('is_household'))):
                cur.update({'name': rname, 'friendship': f, 'romance': r,
                            'is_household': bool(rel.get('is_household')), 'updated_at': ts})
                rels[rid] = cur
                changed = True
        if changed:
            prof['updated_at'] = ts
            self._save_profile(sim_id, prof)
        return created

    # ------------------------------------------------------------------ digests
    def _day_summary(self, day, bucket):
        actions = bucket.get('actions') or {}
        events = bucket.get('events') or {}
        parts = []
        if actions:
            total = sum(int(v or 0) for v in actions.values())
            top = sorted(actions.items(), key=lambda kv: -int(kv[1] or 0))[:5]
            parts.append('做了 %d 件事（%s）' % (total, '、'.join('%s×%d' % (a, int(c)) for a, c in top)))
        if events:
            top = sorted(events.items(), key=lambda kv: -int(kv[1] or 0))
            parts.append('发生 %s' % '、'.join('%s×%d' % (e, int(c)) for e, c in top))
        if not parts:
            return None
        return '%s：%s' % (day, '；'.join(parts))

    def digest(self, sim_id, ts=None, force=False):
        """Compress finished days (and today when *force*) into summary lines."""
        ts = float(ts if ts is not None else time.time())
        today = _day_of(ts)
        prof = self._load_profile(sim_id)
        days = prof.setdefault('days', {})
        made = []
        for day in sorted(days.keys()):
            bucket = days.get(day)
            if not isinstance(bucket, dict):
                continue
            if not (bucket.get('actions') or bucket.get('events')):
                continue
            if day >= today and not (force and day == today):
                continue
            if bucket.get('summary') and not (force and day == today):
                continue
            summary = self._day_summary(day, bucket)
            if not summary:
                continue
            bucket['summary'] = summary
            bucket['digested_at'] = ts
            days[day] = bucket
            self.remember(sim_id, summary, kind='digest', importance=0.55, tags=['digest', day], ts=ts)
            made.append(summary)
        prof['last_digest_ts'] = ts
        prof['last_digest_day'] = today
        for day in sorted(days.keys())[:-MAX_DAYS]:
            days.pop(day, None)
        prof['updated_at'] = ts
        self._save_profile(sim_id, prof)
        return made

    def maybe_digest(self, sim_id, ts=None, interval=21600):
        ts = float(ts if ts is not None else time.time())
        prof = self._load_profile(sim_id)
        last = prof.get('last_digest_ts')
        try:
            if last is not None and 0 <= ts - float(last) < float(interval):
                return []
        except (TypeError, ValueError):
            pass
        return self.digest(sim_id, ts=ts, force=True)

    # ------------------------------------------------------------------ retrieval
    def facts(self, sim_id):
        prof = self._load_profile(sim_id)
        lines = []
        traits = prof.get('traits') or []
        if traits:
            lines.append('性格特征：' + '、'.join(str(t) for t in traits[:8]))
        rels = [r for r in (prof.get('relationships') or {}).values() if isinstance(r, dict)]
        rels.sort(key=lambda r: -(abs(float(r.get('friendship') or 0)) + abs(float(r.get('romance') or 0))))
        if rels:
            rows = []
            for rel in rels[:5]:
                bits = []
                if rel.get('friendship') is not None:
                    bits.append('友谊 %s' % _fmt(rel.get('friendship')))
                if rel.get('romance'):
                    bits.append('浪漫 %s' % _fmt(rel.get('romance')))
                rows.append('%s%s（%s）' % (rel.get('name') or '?', '·家人' if rel.get('is_household') else '',
                                          '，'.join(bits) or '无往来'))
            lines.append('重要的人：' + '；'.join(rows))
        counts = prof.get('action_counts') or {}
        top = sorted(((a, int(c or 0)) for a, c in counts.items() if int(c or 0) >= 2),
                     key=lambda kv: -kv[1])[:4]
        if top:
            lines.append('习惯：' + '、'.join('%s×%d' % (a, c) for a, c in top))
        return lines

    def digests(self, sim_id, limit=3):
        prof = self._load_profile(sim_id)
        days = prof.get('days') or {}
        out = []
        for day in sorted(days.keys(), reverse=True):
            bucket = days.get(day)
            if isinstance(bucket, dict) and bucket.get('summary'):
                out.append(bucket['summary'])
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _tokens(query, context):
        raw = []
        if query:
            raw.append(str(query))
        for item in context or []:
            if item:
                raw.append(str(item))
        tokens = set()
        for chunk in raw:
            for piece in chunk.replace('，', ' ').replace('、', ' ').replace(',', ' ').split():
                piece = piece.strip().lower()
                if piece:
                    tokens.add(piece)
        return tokens

    def recall(self, sim_id, limit=10, query=None, context=None, include_recent=False, now=None):
        """Return up to *limit* memory lines: facts, digests, salient older episodes."""
        now = float(now if now is not None else time.time())
        limit = max(0, int(limit))
        if limit == 0:
            return []
        prof = self._load_profile(sim_id)
        lines = []
        for item in self.facts(sim_id):
            if len(lines) < min(3, limit) and item not in lines:
                lines.append(item)
        for item in self.digests(sim_id, limit=3):
            if len(lines) < limit and item not in lines:
                lines.append(item)
        remaining = limit - len(lines)
        if remaining <= 0:
            return lines[:limit]
        tokens = self._tokens(query, context)
        cutoff = now - 86400
        scored = []
        for record in self._read_episodes(sim_id):
            if record.get('kind') == 'digest':
                continue
            ts = float(record.get('ts') or 0)
            if not include_recent and ts >= cutoff:
                continue
            text = str(record.get('text') or '')
            if not text:
                continue
            importance = float(record.get('importance') or 0.3)
            age_days = max(0.0, now - ts) / 86400.0
            score = importance * (0.5 ** (age_days / self.half_life_days))
            if tokens:
                lowered = text.lower()
                tags = set(str(t).lower() for t in (record.get('tags') or []))
                if any(tok in lowered or tok in tags for tok in tokens):
                    score += 0.6
            scored.append((score, ts, text))
        scored.sort(key=lambda item: (-item[0], -item[1]))
        for _score, _ts, text in scored:
            if len(lines) >= limit:
                break
            if text not in lines:
                lines.append(text)
        return lines[:limit]

    # ------------------------------------------------------------------ inspection
    def stats(self, sim_id):
        prof = self._load_profile(sim_id)
        episodes = self._read_episodes(sim_id)
        days = prof.get('days') or {}
        return {
            'sim_id': str(sim_id),
            'name': prof.get('name'),
            'episodes': len(episodes),
            'digests': sum(1 for d in days.values() if isinstance(d, dict) and d.get('summary')),
            'relationships': len(prof.get('relationships') or {}),
            'actions': sum(int(v or 0) for v in (prof.get('action_counts') or {}).values()),
            'traits': list(prof.get('traits') or []),
            'first_ts': min((float(e.get('ts') or 0) for e in episodes), default=None),
            'last_ts': max((float(e.get('ts') or 0) for e in episodes), default=None),
            'profile_path': self.profile_path(sim_id),
            'episodes_path': self.episodes_path(sim_id),
        }

    def clear(self, sim_id=None):
        """Delete memory for one sim (or everything when sim_id is None)."""
        removed = []
        if sim_id is not None:
            for path in (self.profile_path(sim_id), self.episodes_path(sim_id)):
                if os.path.exists(path):
                    os.remove(path)
                    removed.append(path)
            return removed
        if os.path.isdir(self.root):
            for name in os.listdir(self.root):
                if name.endswith(('.json', '.jsonl')):
                    path = os.path.join(self.root, name)
                    try:
                        os.remove(path)
                        removed.append(path)
                    except OSError:
                        pass
        return removed


# ---------------------------------------------------------------------- CLI
def build_parser():
    parser = argparse.ArgumentParser(description='Long-term memory store for sims')
    parser.add_argument('action', nargs='?', default='show',
                        choices=('show', 'add', 'digest', 'recall', 'stats', 'clear'),
                        help='show (default) | add | digest | recall | stats | clear')
    parser.add_argument('--sim', required=True, help='sim id (or name used as the key)')
    parser.add_argument('--text', default=None, help='text for "add"')
    parser.add_argument('--query', default=None, help='query words for "recall"')
    parser.add_argument('--limit', type=int, default=12)
    parser.add_argument('--root', default=None, help='memory directory (default external/logs/memory)')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--yes', action='store_true', help='confirm "clear"')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    store = MemoryStore(args.root)
    sim_id = str(args.sim)
    if args.action == 'add':
        if not args.text:
            print('error: --text is required for add', file=sys.stderr)
            return 2
        record = store.remember(sim_id, args.text, kind='note', importance=0.7, tags=['manual'])
        print(json.dumps(record, ensure_ascii=False) if args.json else 'saved: ' + record['text'])
        return 0
    if args.action == 'digest':
        made = store.digest(sim_id, force=True)
        if args.json:
            print(json.dumps({'digests': made}, ensure_ascii=False, indent=2))
        elif made:
            for line in made:
                print(line)
        else:
            print('（今天还没有可压缩的记录）')
        return 0
    if args.action == 'recall':
        lines = store.recall(sim_id, limit=args.limit, query=args.query, include_recent=True)
        if args.json:
            print(json.dumps({'sim_id': sim_id, 'memory': lines}, ensure_ascii=False, indent=2))
        else:
            for line in lines:
                print('- ' + line)
        return 0
    if args.action == 'stats':
        info = store.stats(sim_id)
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            for key in ('sim_id', 'name', 'episodes', 'digests', 'relationships', 'actions', 'traits'):
                print('%s: %s' % (key, info.get(key)))
            print('profile: %s' % info.get('profile_path'))
            print('episodes: %s' % info.get('episodes_path'))
        return 0
    if args.action == 'clear':
        if not args.yes:
            print('refusing to clear without --yes', file=sys.stderr)
            return 2
        removed = store.clear(sim_id)
        print('removed %d file(s)' % len(removed))
        return 0
    # show
    prof = store._load_profile(sim_id)
    episodes = store._read_episodes(sim_id)
    if args.json:
        print(json.dumps({'profile': prof, 'episodes': episodes[-args.limit:]}, ensure_ascii=False,
                         indent=2, default=str))
        return 0
    print('== %s (%s) ==' % (prof.get('name') or '?', sim_id))
    facts = store.facts(sim_id)
    if facts:
        print('长期记忆：')
        for line in facts:
            print('  - ' + line)
    digests = store.digests(sim_id, limit=5)
    if digests:
        print('每日总结：')
        for line in digests:
            print('  - ' + line)
    print('最近经历（%d 条，显示最后 %d 条）：' % (len(episodes), min(len(episodes), args.limit)))
    for record in episodes[-args.limit:]:
        print('  [%s] %s' % (record.get('day') or _day_of(record.get('ts') or 0), record.get('text')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
