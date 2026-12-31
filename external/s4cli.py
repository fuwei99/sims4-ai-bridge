#!/usr/bin/env python3
"""s4cli - command line client for the s4bridge HTTP API.

Works against the real in-game bridge and against mock/mock_server.py.
Only the Python standard library is used (no pyyaml / requests).

Configuration (flags win over environment variables):
    --base-url / S4BRIDGE_URL     default http://127.0.0.1:8765
    --token    / S4BRIDGE_TOKEN   bearer token (only needed when the bridge sets one)
    --sim      / S4_ACTIVE_SIM    default sim for state / do / cancel / say
    --json                        print the raw {"ok", "data", "error"} envelope
    --timeout                     HTTP timeout in seconds (default 15)

Examples:
    s4cli.py health
    s4cli.py sims
    s4cli.py state 1001
    s4cli.py objects --near 1001 --radius 8
    s4cli.py do 1001 eat                 # action resolved through tuning_map.json
    s4cli.py do 1001 chat 1002           # push "chat" at sim 1002
    s4cli.py do 1001 eat --dry-run       # show the request without sending it
    S4_ACTIVE_SIM=1001 s4cli.py do sleep # default sim comes from the environment
    s4cli.py cancel 1001
    s4cli.py cheat "motherlode"
    s4cli.py say 1001 "今晚吃什么都行"
    s4cli.py actions                     # list tuning_map.json entries

Exit codes: 0 ok, 1 the bridge answered ok=false, 2 usage / connection error.
"""

import argparse
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
TUNING_MAP_PATH = os.path.join(HERE, 'tuning_map.json')
LOG_DIR = os.path.join(HERE, 'logs')
LOG_PATH = os.path.join(LOG_DIR, 's4cli.log')

DEFAULT_URL = 'http://127.0.0.1:8765'
RETRY_CODES = ('affordance_not_found', 'interact_failed')


class CliError(Exception):
    """Connection / usage problem (not an ok=false answer from the bridge)."""


# ---------------------------------------------------------------------- HTTP
class Client(object):
    def __init__(self, base_url, token=None, timeout=15.0):
        self.base_url = (base_url or DEFAULT_URL).rstrip('/')
        self.token = token or ''
        self.timeout = float(timeout)

    def request(self, method, path, body=None, params=None):
        url = self.base_url + path
        if params:
            clean = dict((k, v) for k, v in params.items() if v not in (None, ''))
            if clean:
                url += '?' + urlencode(clean)
        data = None
        headers = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json; charset=utf-8'
        req = Request(url, data=data, headers=headers, method=method)
        try:
            resp = urlopen(req, timeout=self.timeout)
            raw = resp.read()
            status = resp.getcode()
        except HTTPError as exc:
            status = exc.code
            raw = exc.read() if hasattr(exc, 'read') else b''
        except URLError as exc:
            raise CliError('cannot reach the bridge at %s (%s). Is the game running with s4bridge, '
                           'or is mock/mock_server.py started?' % (self.base_url, getattr(exc, 'reason', exc)))
        except OSError as exc:
            raise CliError('connection to %s failed: %s' % (self.base_url, exc))
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except Exception:
            raise CliError('bridge returned a non-JSON response (HTTP %s): %r' % (status, raw[:200]))
        return status, payload


# ---------------------------------------------------------------------- tuning map
def load_tuning_map(path=TUNING_MAP_PATH):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {'version': 0, 'actions': {}}
    except Exception as exc:
        raise CliError('cannot read %s: %s' % (path, exc))
    if not isinstance(data, dict) or not isinstance(data.get('actions'), dict):
        raise CliError('%s must be a JSON object with an "actions" object' % path)
    return data


def build_alias_index(tuning_map):
    index = {}
    for name, entry in tuning_map.get('actions', {}).items():
        if not isinstance(entry, dict):
            continue
        index[name.lower()] = (name, entry)
        for alias in entry.get('aliases') or []:
            index.setdefault(str(alias).lower(), (name, entry))
    return index


def resolve_action(tuning_map, action):
    """Return (canonical_name, entry, attempts) where attempts is the ordered affordance list."""
    index = build_alias_index(tuning_map)
    hit = index.get(str(action).lower())
    if hit is None:
        return str(action), {'affordance': str(action)}, [str(action)]
    name, entry = hit
    attempts = []
    for aff in [entry.get('affordance')] + list(entry.get('fallbacks') or []):
        if aff and aff not in attempts:
            attempts.append(aff)
    return name, entry, attempts or [str(action)]


# ---------------------------------------------------------------------- logging
def log_line(text):
    if os.environ.get('S4BRIDGE_NO_LOG'):
        return
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        with open(LOG_PATH, 'a', encoding='utf-8') as fh:
            fh.write('%s %s\n' % (stamp, text))
    except Exception:
        pass


# ---------------------------------------------------------------------- formatting helpers
def _fmt_pos(pos):
    if not pos:
        return '?'
    try:
        return '(%.1f, %.1f)' % (float(pos[0]), float(pos[1]))
    except Exception:
        return str(pos)


def _bar(percent, width=16):
    try:
        pct = max(0.0, min(100.0, float(percent)))
    except (TypeError, ValueError):
        return ' ' * width
    filled = int(round(pct / 100.0 * width))
    return '#' * filled + '.' * (width - filled)


def _print_table(rows, headers):
    if not rows:
        print('(none)')
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    fmt = '  '.join('%-' + str(w) + 's' for w in widths)
    print(fmt % tuple(headers))
    print(fmt % tuple('-' * w for w in widths))
    for row in rows:
        print(fmt % tuple(str(c) for c in row))


def _pick_sim(explicit, args, required=True):
    sim = explicit or getattr(args, 'sim', None) or os.environ.get('S4_ACTIVE_SIM') or ''
    sim = str(sim).strip()
    if not sim and required:
        raise CliError('no sim specified: pass it on the command line, use --sim, or set S4_ACTIVE_SIM')
    return sim


def _sim_path(sim, suffix):
    return '/sim/%s/%s' % (quote(str(sim), safe=''), suffix)


def _touch_yield(sim, args, reason):
    """Tell autopilot.py to yield control of *sim* for a while (see control.py)."""
    if getattr(args, 'no_yield', False):
        return
    seconds = getattr(args, 'yield_seconds', None)
    if seconds is None:
        try:
            seconds = float(os.environ.get('S4BRIDGE_YIELD_SECONDS', '45'))
        except (TypeError, ValueError):
            seconds = 45.0
    if seconds <= 0:
        return
    try:
        import control
        control.mark_agent_activity(sim, seconds, reason=reason, source='s4cli')
    except Exception:
        pass


# ---------------------------------------------------------------------- commands
def cmd_health(client, args):
    status, env = client.request('GET', '/health')
    data = env.get('data') or {}
    game = data.get('game') or {}

    def render():
        print('bridge   : %s %s (api %s)' % (data.get('service'), data.get('version'), data.get('api')))
        print('listening: %s:%s' % ((data.get('listening') or {}).get('host'),
                                     (data.get('listening') or {}).get('port')))
        print('game     : ready=%s  zone=%s  lot=%s  sims=%s  ticks=%s  last_tick_age=%ss  stalled=%s'
              % (game.get('ready'), game.get('zone_id'), game.get('lot_id'), game.get('sim_count'),
                 game.get('ticks'), game.get('last_tick_age_s'), game.get('stalled')))
        print('auth     : required=%s' % data.get('auth_required'))
    return env, render


def cmd_sims(client, args):
    status, env = client.request('GET', '/sims')
    data = env.get('data') or {}

    def render():
        rows = []
        for sim in data.get('sims') or []:
            rows.append([sim.get('sim_id'), sim.get('name'), 'yes' if sim.get('is_household') else 'no',
                         'yes' if sim.get('is_selectable') else 'no', _fmt_pos(sim.get('position')),
                         sim.get('current_interaction') or '-'])
        print('zone %s, %s sim(s)' % (data.get('zone_id'), data.get('count')))
        _print_table(rows, ['sim_id', 'name', 'household', 'selectable', 'position', 'current'])
    return env, render


def cmd_state(client, args):
    sim = _pick_sim(args.sim_arg, args)
    status, env = client.request('GET', _sim_path(sim, 'state'))
    data = env.get('data') or {}

    def render():
        info = data.get('sim') or {}
        print('%s (%s)  household=%s  position=%s  age=%s  gender=%s'
              % (info.get('name'), info.get('sim_id'), info.get('household_id'),
                 _fmt_pos(info.get('position')), data.get('age'), data.get('gender')))
        funds = data.get('funds') or {}
        mood = data.get('mood') or {}
        print('funds: %s   mood: %s (intensity %s)' % (funds.get('money'), mood.get('name'), mood.get('intensity')))
        print('\nneeds:')
        for need in data.get('needs') or []:
            print('  %-10s %5s%%  [%s]  raw=%s' % (need.get('name'), need.get('percent'),
                                                   _bar(need.get('percent')), need.get('value')))
        buffs = data.get('buffs') or []
        print('\nbuffs: %s' % (', '.join('%s(%s)' % (b.get('name'), b.get('time_left')) for b in buffs) or '-'))
        queue = data.get('interaction_queue') or []
        print('queue:')
        if not queue:
            print('  (empty)')
        for item in queue:
            print('  %s %-24s -> %s%s' % ('>' if item.get('is_running') else ' ', item.get('name'),
                                           item.get('target') or '-',
                                           ' [user]' if item.get('user_directed') else ''))
        careers = data.get('career') or []
        if careers:
            print('career: %s' % '; '.join('%s L%s%s' % (c.get('name'), c.get('level'),
                                                         ' (at work)' if c.get('at_work') else '') for c in careers))
        print('traits: %s' % (', '.join(data.get('traits') or []) or '-'))
        objs = data.get('nearby_objects') or []
        print('\nnearby objects (top %d):' % min(len(objs), 10))
        _print_table([[o.get('object_id'), o.get('name'), o.get('distance'), _fmt_pos(o.get('position'))]
                      for o in objs[:10]], ['object_id', 'name', 'distance', 'position'])
        others = data.get('nearby_sims') or []
        if others:
            print('\nnearby sims: %s' % ', '.join('%s(%s, %sm)' % (s.get('name'), s.get('sim_id'), s.get('distance'))
                                                  for s in others))
    return env, render


def cmd_objects(client, args):
    params = {'query': args.query, 'near_sim_id': args.near, 'radius': args.radius, 'limit': args.limit}
    status, env = client.request('GET', '/objects', params=params)
    data = env.get('data') or {}

    def render():
        rows = []
        for obj in data.get('objects') or []:
            affs = obj.get('super_affordances') or []
            rows.append([obj.get('object_id'), obj.get('name'), obj.get('type'), obj.get('distance'),
                         obj.get('room'), obj.get('level'), ','.join(affs[:4]) or '-'])
        print('%s shown, %s matching' % (data.get('count'), data.get('total_matching')))
        _print_table(rows, ['object_id', 'name', 'type', 'distance', 'room', 'level', 'affordances'])
    return env, render


def cmd_do(client, args):
    tuning_map = load_tuning_map()
    index = build_alias_index(tuning_map)
    tokens = list(args.words or [])
    sim = ''
    target = None
    # Accepted forms:
    #   do <sim> <action> [target]
    #   do <action> [target]          (when --sim / S4_ACTIVE_SIM is set)
    #   do <action> [target] --sim <sim>
    default_sim = getattr(args, 'sim', None) or os.environ.get('S4_ACTIVE_SIM') or ''
    if not tokens:
        raise CliError('usage: s4cli.py do <sim> <action> [target]  (or set S4_ACTIVE_SIM)')
    if len(tokens) == 1:
        action_word = tokens[0]
        sim = _pick_sim(default_sim, args)
    elif tokens[0].lower() in index and default_sim:
        action_word = tokens[0]
        target = tokens[1]
        if len(tokens) > 2:
            raise CliError('too many arguments for do: %r' % (tokens,))
        sim = _pick_sim(default_sim, args)
    else:
        sim = tokens[0]
        action_word = tokens[1]
        if len(tokens) > 2:
            target = tokens[2]
        if len(tokens) > 3:
            raise CliError('too many arguments for do: %r' % (tokens,))
    canonical, entry, attempts = resolve_action(tuning_map, action_word)
    if target is None:
        target = entry.get('target')
    body_base = {'target_id': target, 'priority': args.priority, 'insert': args.insert}
    if args.dry_run:
        data = {'dry_run': True, 'sim': sim, 'action': canonical, 'attempts': attempts,
                'target_id': target, 'method': 'POST', 'path': _sim_path(sim, 'interact'),
                'body': body_base}

        def render_dry():
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return {'ok': True, 'data': data, 'error': None}, render_dry
    _touch_yield(sim, args, 's4cli do %s' % canonical)
    tried = []
    last_env = None
    for affordance in attempts:
        body = dict(body_base)
        body['affordance'] = affordance
        status, env = client.request('POST', _sim_path(sim, 'interact'), body)
        tried.append({'affordance': affordance, 'ok': bool(env.get('ok')),
                      'code': (env.get('error') or {}).get('code')})
        last_env = env
        if env.get('ok'):
            data = env.get('data') or {}
            data['action'] = canonical
            data['tried'] = tried
            env['data'] = data

            def render():
                print('queued %s on sim %s -> target %s (via %s, match %s)'
                      % (data.get('affordance'), sim, data.get('target_id'), data.get('via'), data.get('match')))
                for item in data.get('queue') or []:
                    print('  %s %-24s -> %s' % ('>' if item.get('is_running') else ' ', item.get('name'),
                                                 item.get('target') or '-'))
            return env, render
        code = (env.get('error') or {}).get('code')
        if code not in RETRY_CODES or args.no_fallback:
            break
    if last_env is None:
        raise CliError('no affordance attempts were made')
    err = dict(last_env.get('error') or {})
    details = dict(err.get('details') or {})
    details['tried'] = tried
    err['details'] = details
    last_env['error'] = err
    return last_env, None


def cmd_cancel(client, args):
    sim = _pick_sim(args.sim_arg, args)
    body = {}
    if args.id is not None:
        body['interaction_id'] = args.id
    if args.reason:
        body['reason'] = args.reason
    _touch_yield(sim, args, 's4cli cancel')
    status, env = client.request('POST', _sim_path(sim, 'cancel'), body)
    data = env.get('data') or {}

    def render():
        cancelled = data.get('cancelled') or []
        print('cancelled %d interaction(s) on sim %s' % (len(cancelled), sim))
        for item in cancelled:
            print('  - %s (%s) -> %s' % (item.get('name'), item.get('id'), item.get('target') or '-'))
        left = data.get('queue') or []
        print('queue now: %s' % (', '.join(i.get('name') or '?' for i in left) or '(empty)'))
    return env, render


def cmd_cheat(client, args):
    command = ' '.join(args.words).strip()
    if not command:
        raise CliError('usage: s4cli.py cheat <command ...>')
    status, env = client.request('POST', '/cheat', {'command': command})
    data = env.get('data') or {}

    def render():
        print('accepted=%s  command=%s' % (data.get('accepted'), data.get('command')))
        if data.get('output'):
            print(data.get('output'))
    return env, render


def cmd_say(client, args):
    sim = _pick_sim(args.sim_arg, args)
    text = ' '.join(args.words).strip()
    if not text:
        raise CliError('usage: s4cli.py say <sim> <text ...>')
    title = args.title
    if not title:
        title = 'Sim %s' % sim
        try:
            _status, sims_env = client.request('GET', '/sims')
            for item in ((sims_env.get('data') or {}).get('sims') or []):
                if str(item.get('sim_id')) == str(sim) or str(item.get('name', '')).lower() == str(sim).lower():
                    title = item.get('name') or title
                    break
        except CliError:
            pass
    status, env = client.request('POST', '/notify', {'text': text, 'title': title})
    data = env.get('data') or {}

    def render():
        print('said as %s: %s' % (data.get('title'), data.get('text')))
    return env, render


def _fmt_loc(value):
    """Render a dialog's localized string: plain text, or #hash (+ token names)."""
    if not value:
        return '-'
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if value.get('text'):
            return str(value['text'])
        if value.get('hash'):
            parts = []
            for token in value.get('tokens') or []:
                if not isinstance(token, dict):
                    continue
                if token.get('name'):
                    parts.append(str(token['name']))
                elif token.get('text'):
                    parts.append(str(token['text']))
                elif token.get('number') is not None:
                    parts.append(str(token['number']))
            suffix = (' (%s)' % ', '.join(parts)) if parts else ''
            return '#%s%s' % (value['hash'], suffix)
    return str(value)


def cmd_dialogs(client, args):
    changed = None
    payload = {}
    if getattr(args, 'auto', None) is not None:
        payload['auto'] = args.auto
    if getattr(args, 'delay', None) is not None:
        payload['delay'] = args.delay
    if getattr(args, 'calls_as_popups', None) is not None:
        payload['calls_as_popups'] = args.calls_as_popups
    if payload:
        _status, changed_env = client.request('POST', '/dialogs/settings', payload)
        changed = changed_env.get('data') or {}
    status, env = client.request('GET', '/dialogs')
    data = env.get('data') or {}
    if changed is not None:
        data = dict(data)
        data['changed'] = changed

    def render():
        policy = ((data.get('status') or {}).get('settings')) or data.get('changed') or {}
        print('%s open dialog(s) | auto=%s calls_as_popups=%s delay=%s'
              % (data.get('count'), policy.get('auto'), policy.get('calls_as_popups'), policy.get('delay')))
        rows = []
        for dialog in data.get('dialogs') or []:
            responses = ', '.join(
                '%s:%s' % (item.get('response_id'), item.get('ui_request') or _fmt_loc(item.get('text')))
                for item in dialog.get('responses') or [])
            rows.append([dialog.get('dialog_id'), dialog.get('type'),
                         'yes' if dialog.get('phone_call') else 'no',
                         dialog.get('owner') or '-', _fmt_loc(dialog.get('title')), responses or '-'])
        _print_table(rows, ['dialog_id', 'type', 'phone', 'owner', 'title', 'responses'])
    return env, render


def cmd_respond(client, args):
    body = {}
    if args.response is not None:
        body['response_id'] = args.response
    if args.pick:
        body['picked'] = args.pick
    if args.text is not None:
        body['text'] = args.text
    status, env = client.request('POST', '/dialogs/%s/respond' % args.dialog_id, body)
    data = env.get('data') or {}

    def render():
        print('answered dialog %s (%s) with response %s (still_open=%s)'
              % (data.get('dialog_id'), data.get('type'), data.get('response_id'), data.get('still_open')))
    return env, render


def cmd_actions(client, args):
    tuning_map = load_tuning_map()
    actions = tuning_map.get('actions') or {}

    def render():
        rows = []
        for name, entry in actions.items():
            rows.append([name, entry.get('affordance'), entry.get('target') or '-',
                         ','.join(entry.get('aliases') or []), entry.get('verified') or ''])
        _print_table(rows, ['action', 'affordance', 'target', 'aliases', 'verified'])
    data = {'version': tuning_map.get('version'), 'count': len(actions), 'actions': actions}
    return {'ok': True, 'data': data, 'error': None}, render


# ---------------------------------------------------------------------- argparse
def _add_common(parser):
    """Add the global options to *parser*.

    Every parser gets its own Action objects with ``default=SUPPRESS`` so a
    subparser never overwrites a value that was given before the subcommand.
    (Sharing one ``parents`` parser would let ``set_defaults`` on the main
    parser leak into the subparsers and silently reset --base-url.)
    """
    parser.add_argument('--base-url', default=argparse.SUPPRESS,
                        help='bridge base URL (env S4BRIDGE_URL, default %s)' % DEFAULT_URL)
    parser.add_argument('--token', default=argparse.SUPPRESS, help='bearer token (env S4BRIDGE_TOKEN)')
    parser.add_argument('--json', action='store_true', default=argparse.SUPPRESS,
                        help='print the raw JSON envelope')
    parser.add_argument('--sim', default=argparse.SUPPRESS,
                        help='default sim id/name (env S4_ACTIVE_SIM)')
    parser.add_argument('--timeout', type=float, default=argparse.SUPPRESS, help='HTTP timeout seconds')
    return parser


def build_parser():
    parser = _add_common(argparse.ArgumentParser(prog='s4cli.py',
                                                 description='CLI for the Sims 4 s4bridge HTTP API'))
    parser.set_defaults(base_url=os.environ.get('S4BRIDGE_URL') or DEFAULT_URL,
                        token=os.environ.get('S4BRIDGE_TOKEN') or '',
                        json=False, sim=None, timeout=15.0)
    sub = parser.add_subparsers(dest='command')

    _add_common(sub.add_parser('health', help='bridge and game readiness'))

    _add_common(sub.add_parser('sims', help='list sims in the loaded zone'))

    p_state = _add_common(sub.add_parser('state', help='detailed state of one sim'))
    p_state.add_argument('sim_arg', nargs='?', help='sim id or name (defaults to --sim / S4_ACTIVE_SIM)')

    p_objects = _add_common(sub.add_parser('objects', help='list interactive objects on the lot'))
    p_objects.add_argument('query', nargs='?', help='substring filter on object name/type (e.g. fridge)')
    p_objects.add_argument('--near', help='only objects within --radius of this sim id/name')
    p_objects.add_argument('--radius', type=float, default=10.0, help='search radius in tiles (default 10)')
    p_objects.add_argument('--limit', type=int, default=80, help='max objects returned (default 80)')

    p_do = _add_common(sub.add_parser('do', help='push an interaction: do <sim> <action> [target]'))
    p_do.add_argument('words', nargs='+', help='<sim> <action> [target]  (sim may come from S4_ACTIVE_SIM)')
    p_do.add_argument('--priority', default='high', choices=('low', 'high', 'critical'))
    p_do.add_argument('--insert', default='next', choices=('next', 'first', 'last'))
    p_do.add_argument('--no-fallback', action='store_true', help='do not try tuning_map fallbacks')
    p_do.add_argument('--dry-run', action='store_true', help='print the request without sending it')
    p_do.add_argument('--yield', dest='yield_seconds', type=float, default=None,
                      help='seconds autopilot should yield this sim to the agent (env S4BRIDGE_YIELD_SECONDS, default 45)')
    p_do.add_argument('--no-yield', action='store_true', help='do not touch the autopilot yield lock')

    p_cancel = _add_common(sub.add_parser('cancel', help='cancel the queue or one interaction'))
    p_cancel.add_argument('sim_arg', nargs='?', help='sim id or name (defaults to --sim / S4_ACTIVE_SIM)')
    p_cancel.add_argument('--id', help='only cancel this interaction id')
    p_cancel.add_argument('--reason', default='s4cli cancel')
    p_cancel.add_argument('--yield', dest='yield_seconds', type=float, default=None,
                          help='seconds autopilot should yield this sim to the agent')
    p_cancel.add_argument('--no-yield', action='store_true', help='do not touch the autopilot yield lock')

    p_cheat = _add_common(sub.add_parser('cheat', help='run a cheat or console command'))
    p_cheat.add_argument('words', nargs='+', help='command text, e.g. motherlode')

    p_say = _add_common(sub.add_parser('say', help='show an in-game notification as a sim'))
    p_say.add_argument('sim_arg', nargs='?', help='sim id or name (defaults to --sim / S4_ACTIVE_SIM)')
    p_say.add_argument('words', nargs='+', help='notification text')
    p_say.add_argument('--title', help='notification title (default: the sim name)')

    p_dialogs = _add_common(sub.add_parser('dialogs', help='list open modal dialogs (phone calls, popups) and the auto-answer policy'))
    p_dialogs.add_argument('--auto', choices=['off', 'calls', 'all'], default=None,
                           help='change the auto-answer policy before listing')
    p_dialogs.add_argument('--delay', type=float, default=None,
                           help='seconds to wait before auto-answering a new dialog')
    p_dialogs.add_argument('--calls-as-popups', dest='calls_as_popups', default=None,
                           help='true/false: deliver ringing phone calls as pop-up dialogs')

    p_respond = _add_common(sub.add_parser('respond', help='answer an open dialog: respond <dialog_id> [--response auto|ok|cancel|<id>]'))
    p_respond.add_argument('dialog_id', help='dialog id from `s4cli.py dialogs`')
    p_respond.add_argument('--response', default='auto',
                           help='auto (default: decline/only button), ok, cancel, close, accept, decline or a numeric id')
    p_respond.add_argument('--pick', action='append', help='picker dialogs: option id or sim id/name to select (repeatable)')
    p_respond.add_argument('--text', help='text prompt dialogs: answer text')

    _add_common(sub.add_parser('actions', help='list tuning_map.json actions and aliases'))
    return parser


COMMANDS = {
    'health': cmd_health,
    'sims': cmd_sims,
    'state': cmd_state,
    'objects': cmd_objects,
    'do': cmd_do,
    'cancel': cmd_cancel,
    'cheat': cmd_cheat,
    'say': cmd_say,
    'dialogs': cmd_dialogs,
    'respond': cmd_respond,
    'actions': cmd_actions,
}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    client = Client(args.base_url, token=args.token, timeout=args.timeout)
    started = time.time()
    try:
        env, render = COMMANDS[args.command](client, args)
    except CliError as exc:
        print('error: %s' % exc, file=sys.stderr)
        log_line('cmd=%s status=cli_error %s' % (args.command, exc))
        return 2
    status = 200 if env.get('ok') else 1
    if args.json:
        print(json.dumps(env, ensure_ascii=False, indent=2, default=str))
    elif env.get('ok'):
        if render is not None:
            render()
        else:
            print(json.dumps(env.get('data'), ensure_ascii=False, indent=2, default=str))
    else:
        err = env.get('error') or {}
        print('error [%s]: %s' % (err.get('code'), err.get('message')), file=sys.stderr)
        details = err.get('details')
        if details:
            print(json.dumps(details, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
        if err.get('code') == 'unauthorized':
            print('hint: pass --token or set S4BRIDGE_TOKEN', file=sys.stderr)
    ok = bool(env.get('ok'))
    log_line('cmd=%s sim=%s status=%s ok=%s %.0fms' % (
        args.command, getattr(args, 'sim', None) or getattr(args, 'sim_arg', None) or '-',
        status, ok, (time.time() - started) * 1000.0))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
