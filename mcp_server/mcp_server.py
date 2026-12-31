#!/usr/bin/env python3
"""mcp_server.py - stdio MCP server exposing the s4bridge HTTP API as MCP tools.

Implements the Model Context Protocol over the standard stdio transport
(newline-delimited JSON-RPC 2.0 on stdin/stdout) using only the Python standard
library, so it works even when the official ``mcp`` package is not installed.
If you prefer FastMCP, the same tool functions can be imported from here.

Tools:
    get_health, list_sims, get_sim_state, list_objects,
    push_sim_action, cancel_sim_actions, run_cheat, say,
    list_actions, get_routine_script, update_routine_script,
    upsert_tuning_action, get_roster, get_recent_events

Safety:
    * ``run_cheat`` refuses money cheats (motherlode / kaching / rosebud /
      freerealestate) unless ``confirm=true`` is passed.
    * ``update_routine_script`` only writes inside the allowed directory
      (default: the project's ``external/`` folder), validates the YAML before
      replacing the file and keeps a timestamped backup under ``logs/backups``.
    * ``push_sim_action`` / ``cancel_sim_actions`` write the autopilot yield
      lock (same as s4cli.py) so the routine keeper backs off.

Run:
    python mcp_server/mcp_server.py --base-url http://127.0.0.1:8765
    python mcp_server/mcp_server.py --selftest          # tools/list + health against the bridge

MCP client config (e.g. Claude Desktop / Claude Code style):
    {"mcpServers": {"sims4": {"command": "python",
                              "args": ["<path>/mcp_server/mcp_server.py"],
                              "env": {"S4BRIDGE_URL": "http://127.0.0.1:8765"}}}}
"""

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXTERNAL = os.path.join(ROOT, 'external')
if EXTERNAL not in sys.path:
    sys.path.insert(0, EXTERNAL)

import autopilot  # noqa: E402
import control  # noqa: E402
import s4cli  # noqa: E402
import simple_yaml  # noqa: E402

VERSION = '0.1.0'
SERVER_NAME = 's4bridge-mcp'
DEFAULT_PROTOCOL = '2024-11-05'
MONEY_CHEATS = ('motherlode', 'kaching', 'rosebud', 'freerealestate', 'sims.give_simoleons')
PRIORITIES = ('low', 'high', 'critical')
INSERTS = ('next', 'first', 'last')


class ToolError(Exception):
    def __init__(self, code, message, details=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.details = details

    def envelope(self):
        err = {'code': self.code, 'message': self.message}
        if self.details is not None:
            err['details'] = self.details
        return {'ok': False, 'data': None, 'error': err}


def _env_envelope(code, message, details=None):
    err = {'code': code, 'message': message}
    if details is not None:
        err['details'] = details
    return {'ok': False, 'data': None, 'error': err}


def _inside(path, root):
    path = os.path.realpath(path)
    root = os.path.realpath(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives on Windows
        return False


# ---------------------------------------------------------------------- server
class McpServer(object):
    def __init__(self, base_url=None, token=None, roster_path=None, tuning_map_path=None,
                 allow_dir=None, log_dir=None, yield_seconds=None):
        self.base_url = base_url or os.environ.get('S4BRIDGE_URL') or s4cli.DEFAULT_URL
        self.token = token if token is not None else (os.environ.get('S4BRIDGE_TOKEN') or '')
        self.roster_path = roster_path or os.environ.get('S4_ROSTER_PATH') or os.path.join(EXTERNAL, 'roster.yaml')
        self.tuning_map_path = tuning_map_path or os.environ.get('S4_TUNING_MAP_PATH') or s4cli.TUNING_MAP_PATH
        self.allow_dir = allow_dir or os.environ.get('S4_MCP_ALLOWED_DIR') or EXTERNAL
        self.log_dir = log_dir or os.path.join(EXTERNAL, 'logs')
        self.yield_seconds = yield_seconds
        self.client = s4cli.Client(self.base_url, token=self.token, timeout=20.0)
        self._tools = self._build_tools()

    # ------------------------------------------------------------------ bridge helper
    def _request(self, method, path, body=None, params=None):
        try:
            _status, env = self.client.request(method, path, body, params)
        except s4cli.CliError as exc:
            raise ToolError('bridge_unreachable', str(exc))
        return env

    def _ok(self, env):
        if not env.get('ok'):
            err = env.get('error') or {}
            raise ToolError(err.get('code') or 'bridge_error', err.get('message') or 'bridge returned an error',
                            err.get('details'))
        return env.get('data')

    def _yield(self, sim_id, seconds=None):
        seconds = self.yield_seconds if seconds is None else seconds
        try:
            control.mark_agent_activity(sim_id, seconds, reason='mcp tool', source='mcp_server')
        except Exception:
            pass

    def _load_tuning_map(self):
        try:
            return s4cli.load_tuning_map(self.tuning_map_path)
        except s4cli.CliError as exc:
            raise ToolError('tuning_map_error', str(exc))

    # ------------------------------------------------------------------ tool implementations
    def tool_get_health(self):
        return self._request('GET', '/health')

    def tool_list_sims(self):
        return self._request('GET', '/sims')

    def tool_get_sim_state(self, sim_id):
        if not isinstance(sim_id, str) or not sim_id.strip():
            raise ToolError('bad_request', 'sim_id must be a non-empty string')
        return self._request('GET', '/sim/%s/state' % s4cli.quote(sim_id.strip(), safe=''))

    def tool_list_objects(self, query=None, near_sim_id=None, radius=None, limit=None):
        params = {'query': query, 'near_sim_id': near_sim_id, 'radius': radius, 'limit': limit}
        return self._request('GET', '/objects', params=params)

    def tool_list_actions(self):
        tuning_map = self._load_tuning_map()
        return {'ok': True, 'data': {'version': tuning_map.get('version'),
                                     'actions': tuning_map.get('actions') or {}},
                'error': None}

    def tool_push_sim_action(self, sim_id, action, target_id=None, priority='high', insert='next',
                             dry_run=False, yield_seconds=None):
        if not isinstance(sim_id, str) or not sim_id.strip():
            raise ToolError('bad_request', 'sim_id must be a non-empty string')
        if action is None or (isinstance(action, str) and not action.strip()) or isinstance(action, bool):
            raise ToolError('bad_request', 'action must be a non-empty string')
        if priority not in PRIORITIES:
            raise ToolError('bad_request', 'priority must be one of %s' % ', '.join(PRIORITIES))
        if insert not in INSERTS:
            raise ToolError('bad_request', 'insert must be one of %s' % ', '.join(INSERTS))
        tuning_map = self._load_tuning_map()
        canonical, entry, attempts = s4cli.resolve_action(tuning_map, action)
        if target_id is None:
            target_id = entry.get('target')
        if target_id in ('', 'self', 'me'):
            target_id = None
        body_base = {'target_id': target_id, 'priority': priority, 'insert': insert}
        if dry_run:
            return {'ok': True, 'data': {'dry_run': True, 'sim_id': sim_id, 'action': canonical,
                                         'attempts': attempts, 'target_id': target_id, 'body': body_base},
                    'error': None}
        self._yield(sim_id, yield_seconds)
        tried = []
        last = None
        path = '/sim/%s/interact' % s4cli.quote(sim_id.strip(), safe='')
        for affordance in attempts:
            body = dict(body_base)
            body['affordance'] = affordance
            env = self._request('POST', path, body)
            tried.append({'affordance': affordance, 'ok': bool(env.get('ok')),
                          'code': (env.get('error') or {}).get('code')})
            last = env
            if env.get('ok'):
                data = dict(env.get('data') or {})
                data['action'] = canonical
                data['tried'] = tried
                return {'ok': True, 'data': data, 'error': None}
            code = (env.get('error') or {}).get('code')
            if code not in s4cli.RETRY_CODES:
                break
        err = dict((last or {}).get('error') or {'code': 'interact_failed', 'message': 'no attempt made'})
        details = dict(err.get('details') or {})
        details['tried'] = tried
        err['details'] = details
        return {'ok': False, 'data': None, 'error': err}

    def tool_cancel_sim_actions(self, sim_id, interaction_id=None, reason='mcp cancel', yield_seconds=None):
        if not isinstance(sim_id, str) or not sim_id.strip():
            raise ToolError('bad_request', 'sim_id must be a non-empty string')
        body = {}
        if interaction_id not in (None, ''):
            body['interaction_id'] = interaction_id
        if reason:
            body['reason'] = str(reason)
        self._yield(sim_id, yield_seconds)
        return self._request('POST', '/sim/%s/cancel' % s4cli.quote(sim_id.strip(), safe=''), body)

    def tool_run_cheat(self, command, confirm=False):
        if not isinstance(command, str) or not command.strip():
            raise ToolError('bad_request', 'command must be a non-empty string')
        cmd = command.strip()
        low = cmd.lower()
        if any(low == name or low.startswith(name + ' ') for name in MONEY_CHEATS) and not confirm:
            raise ToolError('confirmation_required',
                            'cheat %r changes household funds or property instantly; pass confirm=true to run it' % cmd)
        return self._request('POST', '/cheat', {'command': cmd})

    def tool_say(self, sim_id=None, text=None, title=None):
        if not isinstance(text, str) or not text.strip():
            raise ToolError('bad_request', 'text must be a non-empty string')
        if title is None and sim_id:
            try:
                sims = (self._request('GET', '/sims').get('data') or {}).get('sims') or []
                for item in sims:
                    if str(item.get('sim_id')) == str(sim_id) or str(item.get('name', '')).lower() == str(sim_id).lower():
                        title = item.get('name')
                        break
            except ToolError:
                pass
        body = {'text': text, 'title': title or ('Sim %s' % sim_id if sim_id else 'S4 Bridge')}
        return self._request('POST', '/notify', body)

    def tool_list_dialogs(self):
        return self._request('GET', '/dialogs')

    def tool_respond_dialog(self, dialog_id, response_id='auto', picked=None, text=None):
        if isinstance(dialog_id, bool) or dialog_id in (None, ''):
            raise ToolError('bad_request', 'dialog_id is required (see list_dialogs)')
        body = {}
        if response_id is not None:
            body['response_id'] = response_id
        if picked is not None:
            if not isinstance(picked, list):
                raise ToolError('bad_request', 'picked must be a list of option ids or sim ids')
            body['picked'] = picked
        if text is not None:
            body['text'] = str(text)
        return self._request('POST', '/dialogs/%s/respond' % s4cli.quote(str(dialog_id), safe=''), body)

    def tool_set_dialog_policy(self, auto=None, calls_as_popups=None, delay=None):
        body = {}
        if auto is not None:
            if auto not in ('off', 'calls', 'all'):
                raise ToolError('bad_request', 'auto must be one of off, calls, all')
            body['auto'] = auto
        if calls_as_popups is not None:
            body['calls_as_popups'] = bool(calls_as_popups)
        if delay is not None:
            try:
                body['delay'] = float(delay)
            except (TypeError, ValueError):
                raise ToolError('bad_request', 'delay must be a number of seconds')
        if not body:
            raise ToolError('bad_request', 'give at least one of auto, calls_as_popups, delay')
        return self._request('POST', '/dialogs/settings', body)

    def _resolve_allowed(self, path, default_name):
        raw = path or default_name
        full = raw if os.path.isabs(raw) else os.path.join(self.allow_dir, raw)
        if not _inside(full, self.allow_dir):
            raise ToolError('path_not_allowed',
                            'refusing to touch %r: only files inside %s may be edited' % (raw, self.allow_dir))
        return os.path.realpath(full)

    def tool_get_routine_script(self, path=None):
        target = self._resolve_allowed(path, 'routines.yaml')
        try:
            with open(target, 'r', encoding='utf-8') as fh:
                content = fh.read()
        except OSError as exc:
            raise ToolError('not_found', 'cannot read %s: %s' % (target, exc))
        return {'ok': True, 'data': {'path': target, 'content': content}, 'error': None}

    def tool_update_routine_script(self, content, path=None):
        if not isinstance(content, str) or not content.strip():
            raise ToolError('bad_request', 'content must be a non-empty YAML string')
        target = self._resolve_allowed(path, 'routines.yaml')
        folder = os.path.dirname(target)
        if not os.path.isdir(folder):
            raise ToolError('bad_request', 'directory does not exist: %s' % folder)
        # validate before replacing anything: parse + schema check through autopilot
        temp = os.path.join(folder, '.%s.%d.tmp.yaml' % (os.path.basename(target), os.getpid()))
        try:
            with open(temp, 'w', encoding='utf-8') as fh:
                fh.write(content)
            try:
                parsed = autopilot.load_routines(temp)
            except Exception as exc:
                raise ToolError('invalid_routine_script', 'routine script rejected: %s' % exc)
        finally:
            if os.path.exists(temp):
                try:
                    os.remove(temp)
                except OSError:
                    pass
        backup = None
        if os.path.exists(target):
            backups = os.path.join(self.log_dir, 'backups')
            os.makedirs(backups, exist_ok=True)
            backup = os.path.join(backups, '%s-%s.bak' % (os.path.basename(target), time.strftime('%Y%m%d-%H%M%S')))
            try:
                with open(target, 'r', encoding='utf-8') as src, open(backup, 'w', encoding='utf-8') as dst:
                    dst.write(src.read())
            except OSError:
                backup = None
        tmp2 = target + '.%d.tmp' % os.getpid()
        with open(tmp2, 'w', encoding='utf-8') as fh:
            fh.write(content)
        os.replace(tmp2, target)
        return {'ok': True, 'data': {'path': target, 'backup': backup,
                                     'thresholds': parsed['thresholds'], 'actions': parsed['actions'],
                                     'schedule_rules': len(parsed['schedule'])}, 'error': None}

    def tool_upsert_tuning_action(self, name, affordance, target=None, aliases=None, fallbacks=None, note=None):
        if not isinstance(name, str) or not name.strip() or any(ch.isspace() for ch in name.strip()):
            raise ToolError('bad_request', 'name must be a non-empty action name without spaces')
        if not isinstance(affordance, str) or not affordance.strip():
            raise ToolError('bad_request', 'affordance must be a non-empty tuning name')
        name = name.strip().lower()
        for label, value in (('aliases', aliases), ('fallbacks', fallbacks)):
            if value is not None and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
                raise ToolError('bad_request', '%s must be a list of strings' % label)
        path = os.path.realpath(self.tuning_map_path)
        if not _inside(path, self.allow_dir):
            raise ToolError('path_not_allowed', 'tuning map path %s is outside %s' % (path, self.allow_dir))
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
        except FileNotFoundError:
            data = {'version': 1, 'actions': {}}
        except Exception as exc:
            raise ToolError('tuning_map_error', 'cannot read %s: %s' % (path, exc))
        actions = data.setdefault('actions', {})
        entry = dict(actions.get(name) or {})
        entry['affordance'] = affordance.strip()
        if target is not None:
            entry['target'] = target if target != '' else None
        else:
            entry.setdefault('target', None)
        if aliases is not None:
            entry['aliases'] = [a.strip() for a in aliases if a.strip()]
        else:
            entry.setdefault('aliases', [])
        if fallbacks is not None:
            entry['fallbacks'] = [f.strip() for f in fallbacks if f.strip()]
        else:
            entry.setdefault('fallbacks', [])
        entry['verified'] = 'agent-added (%s)' % time.strftime('%Y-%m-%d')
        if note:
            entry['note'] = str(note)
        actions[name] = entry
        tmp = path + '.%d.tmp' % os.getpid()
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
        os.replace(tmp, path)
        return {'ok': True, 'data': {'name': name, 'entry': entry, 'path': path}, 'error': None}

    def tool_get_roster(self):
        try:
            roster = autopilot.load_roster(self.roster_path)
        except Exception as exc:
            raise ToolError('roster_error', 'cannot read %s: %s' % (self.roster_path, exc))
        sims = []
        for entry in roster.get('sims') or []:
            sims.append({'sim_id': entry.get('sim_id'), 'name': entry.get('name'),
                         'operator': entry.get('operator'), 'persona': entry.get('persona'),
                         'autonomy': entry.get('autonomy')})
        return {'ok': True, 'data': {'path': roster.get('path'), 'sims': sims,
                                     'autopilot': roster.get('autopilot') or {}}, 'error': None}

    def tool_get_recent_events(self, limit=20):
        try:
            limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            limit = 20
        path = os.path.join(self.log_dir, 'events.jsonl')
        if not os.path.exists(path):
            return {'ok': True, 'data': {'count': 0, 'events': [], 'path': path}, 'error': None}
        events = []
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                lines = fh.readlines()
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
            events = events[-limit:]
        except OSError as exc:
            raise ToolError('events_error', 'cannot read %s: %s' % (path, exc))
        return {'ok': True, 'data': {'count': len(events), 'events': events, 'path': path}, 'error': None}

    # ------------------------------------------------------------------ tool registry
    def _build_tools(self):
        def schema(properties=None, required=None):
            obj = {'type': 'object', 'properties': properties or {}, 'additionalProperties': False}
            if required:
                obj['required'] = required
            return obj

        sim_prop = {'type': 'string', 'description': 'sim_id (numeric id as string) or full name'}
        tools = [
            ('get_health', 'Check whether the bridge and the game (loaded zone) are ready.',
             schema(), self.tool_get_health),
            ('list_sims', 'List sims currently in the loaded zone with basic status.',
             schema(), self.tool_list_sims),
            ('get_sim_state', 'Get a sim\'s needs, buffs, mood, funds, action queue, career, nearby objects and sims.',
             schema({'sim_id': sim_prop}, ['sim_id']), self.tool_get_sim_state),
            ('list_objects', 'List interactive objects on the lot (optionally filtered / near a sim).',
             schema({'query': {'type': 'string', 'description': 'substring of object name/type, e.g. fridge'},
                     'near_sim_id': {'type': 'string'},
                     'radius': {'type': 'number', 'description': 'search radius in tiles (default 10)'},
                     'limit': {'type': 'integer', 'description': 'max objects (default 80)'}}),
             self.tool_list_objects),
            ('push_sim_action', 'Queue an interaction for a sim. The action name is resolved through '
                                'tuning_map.json (aliases + fallback affordances) and the autopilot yield lock is set.',
             schema({'sim_id': sim_prop,
                     'action': {'type': 'string', 'description': 'action name or alias from tuning_map, e.g. eat, sleep, chat'},
                     'target_id': {'type': ['string', 'integer'], 'description': 'object id, sim id or name; defaults to the tuning_map target'},
                     'priority': {'type': 'string', 'enum': list(PRIORITIES)},
                     'insert': {'type': 'string', 'enum': list(INSERTS)},
                     'dry_run': {'type': 'boolean', 'description': 'only resolve and show what would be sent'},
                     'yield_seconds': {'type': 'number', 'description': 'how long autopilot should stay away from this sim'}},
                    ['sim_id', 'action']),
             self.tool_push_sim_action),
            ('cancel_sim_actions', 'Cancel a sim\'s whole action queue or one interaction by id.',
             schema({'sim_id': sim_prop,
                     'interaction_id': {'type': ['string', 'integer']},
                     'reason': {'type': 'string'},
                     'yield_seconds': {'type': 'number'}}, ['sim_id']),
             self.tool_cancel_sim_actions),
            ('run_cheat', 'Run a cheat or console command via sims4.commands.execute (testingcheats is enabled '
                          'automatically). Money cheats require confirm=true.',
             schema({'command': {'type': 'string'}, 'confirm': {'type': 'boolean'}}, ['command']),
             self.tool_run_cheat),
            ('say', 'Show an in-game notification (sim inner monologue / status broadcast).',
             schema({'sim_id': sim_prop, 'text': {'type': 'string'}, 'title': {'type': 'string'}}, ['text']),
             self.tool_say),
            ('list_dialogs', 'List modal dialogs currently waiting for a click (phone calls, invitations, popups) '
                             'plus the auto-answer policy. The bridge already auto-answers phone calls by default.',
             schema(), self.tool_list_dialogs),
            ('respond_dialog', 'Answer an open dialog like the player would. response_id="auto" declines phone calls '
                               '(or presses the only button); "ok"/"cancel"/"close"/"accept"/"decline" or a numeric id '
                               'picks a specific button. Pickers take picked=[option id | sim id | sim name].',
             schema({'dialog_id': {'type': ['string', 'integer']},
                     'response_id': {'type': ['string', 'integer'], 'description': 'auto (default), ok, cancel, close, accept, decline or a response id'},
                     'picked': {'type': 'array', 'items': {'type': ['string', 'integer']}},
                     'text': {'type': 'string'}}, ['dialog_id']),
             self.tool_respond_dialog),
            ('set_dialog_policy', 'Change how the bridge auto-answers dialogs: auto=off|calls|all, '
                                  'calls_as_popups (deliver ringing calls as pop-ups so they can be answered), delay seconds.',
             schema({'auto': {'type': 'string', 'enum': ['off', 'calls', 'all']},
                     'calls_as_popups': {'type': 'boolean'},
                     'delay': {'type': 'number'}}),
             self.tool_set_dialog_policy),
            ('list_actions', 'List the action dictionary (tuning_map.json): affordance, target, aliases, fallbacks.',
             schema(), self.tool_list_actions),
            ('get_routine_script', 'Read the autopilot routine script (routines.yaml).',
             schema({'path': {'type': 'string', 'description': 'relative to the allowed directory'}}),
             self.tool_get_routine_script),
            ('update_routine_script', 'Replace the autopilot routine script (routines.yaml) after validating it. '
                                      'A timestamped backup is kept. Only files inside the allowed directory can be edited.',
             schema({'content': {'type': 'string', 'description': 'full YAML text'},
                     'path': {'type': 'string'}}, ['content']),
             self.tool_update_routine_script),
            ('upsert_tuning_action', 'Add or update one action in tuning_map.json (lets agents extend the dictionary).',
             schema({'name': {'type': 'string'},
                     'affordance': {'type': 'string'},
                     'target': {'type': ['string', 'null']},
                     'aliases': {'type': 'array', 'items': {'type': 'string'}},
                     'fallbacks': {'type': 'array', 'items': {'type': 'string'}},
                     'note': {'type': 'string'}}, ['name', 'affordance']),
             self.tool_upsert_tuning_action),
            ('get_roster', 'Read roster.yaml: which sim is controlled by which operator, persona and autonomy level.',
             schema(), self.tool_get_roster),
            ('get_recent_events', 'Return the most recent structured autopilot events (logs/events.jsonl).',
             schema({'limit': {'type': 'integer'}}), self.tool_get_recent_events),
        ]
        registry = {}
        for name, description, input_schema, fn in tools:
            registry[name] = {'name': name, 'description': description, 'inputSchema': input_schema, 'fn': fn}
        return registry

    def tool_descriptors(self):
        return [{'name': t['name'], 'description': t['description'], 'inputSchema': t['inputSchema']}
                for t in self._tools.values()]

    def call_tool(self, name, arguments):
        tool = self._tools.get(name)
        if tool is None:
            return {'content': [{'type': 'text', 'text': json.dumps(
                _env_envelope('unknown_tool', 'no such tool: %s' % name), ensure_ascii=False)}], 'isError': True}
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return {'content': [{'type': 'text', 'text': json.dumps(
                _env_envelope('bad_request', 'arguments must be an object'), ensure_ascii=False)}], 'isError': True}
        schema = tool['inputSchema']
        allowed = set((schema.get('properties') or {}).keys())
        unknown = [key for key in arguments if key not in allowed]
        if unknown:
            return {'content': [{'type': 'text', 'text': json.dumps(
                _env_envelope('bad_request', 'unknown argument(s): %s' % ', '.join(sorted(unknown))),
                ensure_ascii=False)}], 'isError': True}
        missing = [key for key in schema.get('required') or [] if arguments.get(key) in (None, '')]
        if missing:
            return {'content': [{'type': 'text', 'text': json.dumps(
                _env_envelope('bad_request', 'missing required argument(s): %s' % ', '.join(missing)),
                ensure_ascii=False)}], 'isError': True}
        try:
            env = tool['fn'](**arguments)
        except ToolError as exc:
            env = exc.envelope()
        except TypeError as exc:
            env = _env_envelope('bad_request', 'invalid arguments: %s' % exc)
        except Exception as exc:
            env = _env_envelope('internal_error', '%s: %s' % (type(exc).__name__, exc))
        ok = bool(env.get('ok'))
        return {'content': [{'type': 'text', 'text': json.dumps(env, ensure_ascii=False, default=str)}],
                'isError': not ok}

    # ------------------------------------------------------------------ JSON-RPC / MCP
    def handle(self, message):
        if isinstance(message, list):
            responses = []
            for item in message:
                response = self.handle(item)
                if response is not None:
                    responses.append(response)
            return responses or None
        if not isinstance(message, dict):
            return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid Request'}}
        msg_id = message.get('id')
        method = message.get('method')
        params = message.get('params') or {}
        is_notification = 'id' not in message
        if not isinstance(method, str):
            if is_notification:
                return None
            return {'jsonrpc': '2.0', 'id': msg_id, 'error': {'code': -32600, 'message': 'Invalid Request'}}
        if is_notification:
            # notifications/initialized, notifications/cancelled, ... -> no response
            return None
        try:
            if method == 'initialize':
                requested = params.get('protocolVersion') if isinstance(params, dict) else None
                result = {
                    'protocolVersion': requested if isinstance(requested, str) and requested else DEFAULT_PROTOCOL,
                    'capabilities': {'tools': {'listChanged': False}},
                    'serverInfo': {'name': SERVER_NAME, 'version': VERSION},
                    'instructions': ('Controls The Sims 4 through the local s4bridge HTTP API. '
                                     'Start with get_health, then list_sims / get_sim_state. '
                                     'Use push_sim_action to queue interactions (action names come from list_actions) '
                                     'and say for in-game notifications.'),
                }
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools': self.tool_descriptors()}
            elif method == 'tools/call':
                name = params.get('name') if isinstance(params, dict) else None
                arguments = params.get('arguments') if isinstance(params, dict) else None
                if not isinstance(name, str):
                    return {'jsonrpc': '2.0', 'id': msg_id,
                            'error': {'code': -32602, 'message': 'tools/call needs params.name'}}
                result = self.call_tool(name, arguments)
            elif method == 'resources/list':
                result = {'resources': []}
            elif method == 'prompts/list':
                result = {'prompts': []}
            elif method == 'logging/setLevel':
                result = {}
            else:
                return {'jsonrpc': '2.0', 'id': msg_id,
                        'error': {'code': -32601, 'message': 'Method not found: %s' % method}}
        except Exception as exc:
            return {'jsonrpc': '2.0', 'id': msg_id,
                    'error': {'code': -32603, 'message': '%s: %s' % (type(exc).__name__, exc)}}
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}

    # ------------------------------------------------------------------ stdio transport
    def serve_stdio(self, stdin=None, stdout=None):
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except Exception as exc:
                response = {'jsonrpc': '2.0', 'id': None,
                            'error': {'code': -32700, 'message': 'Parse error: %s' % exc}}
            else:
                response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False, default=str) + '\n')
                stdout.flush()
        return 0


def build_parser():
    parser = argparse.ArgumentParser(description='MCP stdio server for the Sims 4 s4bridge HTTP API')
    parser.add_argument('--base-url', default=None, help='bridge URL (env S4BRIDGE_URL, default http://127.0.0.1:8765)')
    parser.add_argument('--token', default=None, help='bearer token (env S4BRIDGE_TOKEN)')
    parser.add_argument('--roster', default=None, help='roster.yaml path (env S4_ROSTER_PATH)')
    parser.add_argument('--allow-dir', default=None, help='directory MCP tools may edit (env S4_MCP_ALLOWED_DIR)')
    parser.add_argument('--log-dir', default=None, help='directory holding events.jsonl / backups (default external/logs)')
    parser.add_argument('--yield-seconds', type=float, default=None, help='autopilot yield duration for pushed actions')
    parser.add_argument('--selftest', action='store_true', help='print tools/list + get_health and exit')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    server = McpServer(base_url=args.base_url, token=args.token, roster_path=args.roster,
                       allow_dir=args.allow_dir, log_dir=args.log_dir, yield_seconds=args.yield_seconds)
    if args.selftest:
        print(json.dumps({'tools': [t['name'] for t in server.tool_descriptors()]}, ensure_ascii=False))
        result = server.call_tool('get_health', {})
        print(json.dumps(json.loads(result['content'][0]['text']), ensure_ascii=False, default=str))
        return 0
    try:
        return server.serve_stdio()
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
