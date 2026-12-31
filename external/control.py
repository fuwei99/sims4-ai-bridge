#!/usr/bin/env python3
"""Control-handover lock shared by s4cli.py and autopilot.py.

When an AI agent sends a fine-grained command (``s4cli do`` / ``s4cli cancel``)
it calls :func:`mark_agent_activity`. The autopilot checks
:func:`is_yielded` before pushing any automatic interaction, so the script
temporarily yields the action queue to the agent (with a cooldown) instead of
fighting over it.

The lock is a small JSON file (``external/logs/yield.json`` by default, override
with ``S4BRIDGE_YIELD_FILE``)::

    {"sims": {"1001": {"until": 1799999999.0, "at": 1799999954.0,
                       "reason": "s4cli do", "source": "s4cli"}}}

Writes are atomic (temp file + os.replace) so the autopilot never reads a
half-written file.
"""

import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_YIELD_FILE = os.path.join(HERE, 'logs', 'yield.json')
DEFAULT_YIELD_SECONDS = 45.0


def yield_file(path=None):
    return path or os.environ.get('S4BRIDGE_YIELD_FILE') or DEFAULT_YIELD_FILE


def _load(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError, OSError):
        return {'sims': {}}
    if not isinstance(data, dict) or not isinstance(data.get('sims'), dict):
        return {'sims': {}}
    return data


def _save(path, data):
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _key(sim):
    return str(sim).strip()


def mark_agent_activity(sim, seconds=None, reason='agent command', source='s4cli', path=None, now=None):
    """Reserve *sim* for agent control for *seconds* (0/None -> default)."""
    if sim in (None, ''):
        return None
    if seconds is None:
        try:
            seconds = float(os.environ.get('S4BRIDGE_YIELD_SECONDS', DEFAULT_YIELD_SECONDS))
        except (TypeError, ValueError):
            seconds = DEFAULT_YIELD_SECONDS
    seconds = float(seconds)
    if seconds <= 0:
        return None
    now = time.time() if now is None else float(now)
    target = yield_file(path)
    data = _load(target)
    entry = {'until': round(now + seconds, 3), 'at': round(now, 3), 'reason': str(reason), 'source': str(source)}
    data['sims'][_key(sim)] = entry
    # opportunistic prune of expired entries
    for key in [k for k, v in data['sims'].items() if not isinstance(v, dict) or float(v.get('until', 0)) <= now]:
        data['sims'].pop(key, None)
    _save(target, data)
    return entry


def is_yielded(sim, path=None, now=None):
    """Return ``(yielded, entry)`` for *sim* (id or name)."""
    if sim in (None, ''):
        return False, None
    now = time.time() if now is None else float(now)
    data = _load(yield_file(path))
    entry = data['sims'].get(_key(sim))
    if not isinstance(entry, dict):
        return False, None
    try:
        until = float(entry.get('until', 0))
    except (TypeError, ValueError):
        return False, None
    if until > now:
        return True, entry
    return False, None


def clear_yield(sim=None, path=None):
    target = yield_file(path)
    data = _load(target)
    if sim in (None, ''):
        data['sims'] = {}
    else:
        data['sims'].pop(_key(sim), None)
    try:
        _save(target, data)
    except OSError:
        pass
    return data


def prune(path=None, now=None):
    now = time.time() if now is None else float(now)
    target = yield_file(path)
    data = _load(target)
    expired = [k for k, v in data['sims'].items() if not isinstance(v, dict) or float(v.get('until', 0)) <= now]
    for key in expired:
        data['sims'].pop(key, None)
    if expired:
        try:
            _save(target, data)
        except OSError:
            pass
    return expired


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Inspect or clear the autopilot yield lock')
    parser.add_argument('action', nargs='?', default='show', choices=('show', 'clear', 'prune'))
    parser.add_argument('--sim', help='sim id or name (for clear)')
    parser.add_argument('--file', help='yield file path (default logs/yield.json)')
    args = parser.parse_args()
    if args.action == 'show':
        print(json.dumps(_load(yield_file(args.file)), ensure_ascii=False, indent=2))
    elif args.action == 'clear':
        clear_yield(args.sim, path=args.file)
        print('cleared')
    else:
        print('pruned %d expired entries' % len(prune(path=args.file)))
