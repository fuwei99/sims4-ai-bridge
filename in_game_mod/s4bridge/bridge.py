"""Bridge lifecycle: HTTP server thread + main-thread pump driven by a game alarm.

Threading model
---------------
* ``s4bridge-http``  : daemon thread running the HTTP server. Blocks on each
                       queued command until the pump answers or the timeout
                       expires.
* game main thread   : the alarm callback calls :meth:`Bridge.tick` which pumps
                       the dispatcher queue and refreshes the health snapshot.
"""

import os
import threading
import time

from . import config as config_mod
from . import dialogs as dialogs_mod
from .dispatch import BridgeError, Dispatcher
from .game_api import LiveGameAdapter
from .http_server import ENDPOINTS, BridgeHTTPServer
from .protocol import API_VERSION, SERVICE_NAME, VERSION, ErrorCode
from .shell import PythonShell
from .util import get_logger, log_exception, to_jsonable

log = get_logger()

# AFK helpers run once when the zone is ready: the game's own dialog
# auto-responder (closes every popup without pausing the simulation) and
# automatic household bill payment. Override with S4BRIDGE_AFK_CHEATS
# ('cmd1;cmd2', or 'off' to disable).
DEFAULT_AFK_CHEATS = 'ui.dialog.auto_respond;Household.autopay_bills true'


def _afk_cheat_commands():
    raw = os.environ.get('S4BRIDGE_AFK_CHEATS')
    if raw is None:
        raw = DEFAULT_AFK_CHEATS
    text = str(raw).strip()
    if not text or text.lower() in ('0', 'off', 'false', 'no', 'none'):
        return []
    return [part.strip() for part in text.split(';') if part.strip()]

_TICK_HOOK = None      # wrapper we installed on game_services.on_tick
_tick_target = None    # Bridge whose tick() the wrapper calls
_last_pump_at = 0.0    # wall-clock time of the last pump (throttles to tick_seconds)


def _install_tick_hook(bridge):
    """Pump on ``game_services.on_tick`` (main thread, every server tick).

    This hook exists from the moment script mods are imported (main menu and
    loading screens included), unlike alarms which need
    ``services.time_service()`` to be running already. Returns True when the
    hook is in place.
    """
    global _TICK_HOOK, _tick_target
    try:
        import game_services
    except Exception:
        return False
    try:
        current = getattr(game_services, 'on_tick', None)
        if current is None:
            return False
        if getattr(current, '_s4bridge_wrapped', False):
            # Already wrapped (bridge restarted or hot reloaded): reuse the hook.
            _tick_target = bridge
            return True
        original = current

        def _on_tick_wrapper(*args, **kwargs):
            global _last_pump_at
            result = original(*args, **kwargs)
            target = _tick_target
            if target is not None:
                now = time.time()
                if now - _last_pump_at >= target.config.tick_seconds:
                    _last_pump_at = now
                    try:
                        target.tick()
                    except Exception:
                        pass
            return result

        _on_tick_wrapper._s4bridge_wrapped = True
        _on_tick_wrapper._s4bridge_original = original
        game_services.on_tick = _on_tick_wrapper
        _TICK_HOOK = _on_tick_wrapper
        _tick_target = bridge
        return True
    except Exception:
        log_exception('could not hook game_services.on_tick')
        return False


def _remove_tick_hook(bridge):
    global _TICK_HOOK, _tick_target
    if _tick_target is bridge:
        _tick_target = None
    hook = _TICK_HOOK
    if hook is None:
        return
    try:
        import game_services
        if getattr(game_services, 'on_tick', None) is hook:
            game_services.on_tick = getattr(hook, '_s4bridge_original', hook)
    except Exception:
        log_exception('could not restore game_services.on_tick')
    _TICK_HOOK = None


def _coerce_float(raw, default, minimum, maximum):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(minimum, min(maximum, value))


def _coerce_int(raw, default, minimum, maximum):
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


class Bridge(object):
    def __init__(self, adapter=None, config=None):
        self.config = config or config_mod.Config.from_env()
        self.adapter = adapter if adapter is not None else LiveGameAdapter()
        self.shell = PythonShell(adapter=self.adapter)
        self.dispatcher = Dispatcher(self._execute, max_queue=self.config.max_queue)
        self.server = None
        self.port = self.config.port
        self.thread = None
        self._alarm = None
        self._pump_kind = None
        self._started_at = time.time()
        self._state_lock = threading.Lock()
        self._snapshot = {
            'ready': False,
            'zone_id': None,
            'lot_id': None,
            'sim_count': 0,
            'last_tick_at': None,
            'ticks': 0,
        }
        self._running = False
        self._afk_cheats = _afk_cheat_commands()
        self._afk_applied = False

    # ------------------------------------------------------------------ lifecycle
    def start(self, install_alarm=True):
        if self._running:
            return self
        self.server = BridgeHTTPServer((self.config.host, self.config.port), self)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={'poll_interval': 0.1},
                                       name='s4bridge-http')
        self.thread.daemon = True
        self.dispatcher.start()
        self._running = True
        self.thread.start()
        if install_alarm:
            self._install_alarm()
        log.info('bridge listening on %s:%s (tick=%.2fs)', self.config.host, self.port, self.config.tick_seconds)
        return self

    def stop(self):
        if not self._running and self.server is None:
            return
        self._running = False
        self._remove_alarm()
        self.dispatcher.stop()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                log_exception('error while stopping the HTTP server')
            self.server = None
        log.info('bridge stopped')

    # ------------------------------------------------------------------ alarm
    def _install_alarm(self):
        if _install_tick_hook(self):
            self._pump_kind = 'tick_hook'
            log.info('tick pump installed on game_services.on_tick (every %.2fs)', self.config.tick_seconds)
            return
        self._pump_kind = None
        try:
            import alarms
            import clock
        except Exception:
            log_exception('game_services.on_tick, alarms and clock modules unavailable; cannot install the main-loop pump')
            return
        try:
            interval = clock.interval_in_real_seconds(self.config.tick_seconds)
            try:
                self._alarm = alarms.add_alarm_real_time(self, interval, self._on_alarm, repeating=True)
            except TypeError:
                self._alarm = alarms.add_alarm_real_time(self, interval, self._on_alarm, True)
            self._pump_kind = 'alarm'
            log.info('alarm installed (tick=%.2fs)', self.config.tick_seconds)
        except Exception:
            log_exception('failed to install the main-loop alarm; commands will time out')
            self._alarm = None

    def _remove_alarm(self):
        if getattr(self, '_pump_kind', None) == 'tick_hook':
            _remove_tick_hook(self)
            self._pump_kind = None
            return
        if self._alarm is None:
            return
        try:
            import alarms
            try:
                alarms.cancel_alarm(self._alarm)
            except TypeError:
                alarms.cancel_alarm(self._alarm, self)
        except Exception:
            log_exception('failed to cancel the alarm')
        self._alarm = None

    def _on_alarm(self, *args, **kwargs):
        self.tick()

    # ------------------------------------------------------------------ main thread
    def tick(self):
        """Pump queued commands and refresh the snapshot. Main thread only."""
        processed = 0
        try:
            processed = self.dispatcher.pump(budget=16)
        except Exception:
            log_exception('dispatcher pump failed')
        try:
            dialogs_mod.tick()
        except Exception:
            log_exception('dialog tick failed')
        try:
            health = self.adapter.health()
        except Exception:
            health = {'ready': False, 'zone_id': None, 'lot_id': None, 'sim_count': 0}
        if health.get('ready') and self._afk_cheats and not self._afk_applied:
            self._afk_applied = True
            self._apply_afk_cheats()
        now = time.time()
        with self._state_lock:
            self._snapshot = {
                'ready': bool(health.get('ready')),
                'zone_id': to_jsonable(health.get('zone_id')),
                'lot_id': to_jsonable(health.get('lot_id')),
                'sim_count': health.get('sim_count') or 0,
                'last_tick_at': now,
                'ticks': self._snapshot.get('ticks', 0) + 1,
            }
        return processed

    def _apply_afk_cheats(self):
        """Run the one-shot AFK cheats on the main thread (live game only)."""
        if getattr(self.adapter, 'name', None) != 'live':
            return
        for command in self._afk_cheats:
            try:
                result = self.adapter.run_cheat(command)
                output = result.get('output') if isinstance(result, dict) else result
                log.info('afk cheat %r -> %s', command, output)
            except Exception:
                log_exception('afk cheat %r failed' % (command,))

    def _execute(self, op, payload):
        if op == 'sims':
            return self.adapter.list_sims()
        if op == 'sim_state':
            return self.adapter.get_sim_state(payload.get('sim_id'))
        if op == 'objects':
            return self.adapter.list_objects(payload.get('query'),
                                             near_sim_id=payload.get('near_sim_id'),
                                             radius=payload.get('radius', 10.0),
                                             limit=payload.get('limit', 80))
        if op == 'interact':
            return self.adapter.push_interaction(payload.get('sim_id'),
                                                 payload.get('affordance'),
                                                 target_id=payload.get('target_id'),
                                                 priority=payload.get('priority', 'high'),
                                                 insert=payload.get('insert', 'next'))
        if op == 'cancel':
            return self.adapter.cancel_queue(payload.get('sim_id'),
                                             interaction_id=payload.get('interaction_id'),
                                             reason=payload.get('reason') or 's4bridge cancel')
        if op == 'cheat':
            return self.adapter.run_cheat(payload.get('command'))
        if op == 'exec':
            return self.shell.execute(payload.get('code'), reset=payload.get('reset'))
        if op == 'notify':
            return self.adapter.notify(payload.get('text'), payload.get('title'))
        if op == 'dialogs':
            return dialogs_mod.list_dialogs()
        if op == 'dialog_respond':
            return dialogs_mod.respond(payload.get('dialog_id'),
                                       payload.get('response_id'),
                                       picked=payload.get('picked'),
                                       text=payload.get('text'))
        if op == 'dialog_settings':
            return dialogs_mod.update_settings(payload)
        raise BridgeError(ErrorCode.NOT_FOUND, 'unknown operation: %s' % (op,), 404)

    # ------------------------------------------------------------------ routing
    def handle(self, name, params, body):
        """Dispatch one logical request. Called on the HTTP thread."""
        if name == 'index':
            return {
                'service': SERVICE_NAME,
                'version': VERSION,
                'api': API_VERSION,
                'endpoints': ENDPOINTS,
            }
        if name == 'health':
            return self.health()
        timeout = self.config.timeout_seconds
        if name == 'sims':
            sims = self.dispatcher.submit('sims', {}, timeout)
            with self._state_lock:
                zone_id = self._snapshot.get('zone_id')
            return {'zone_id': zone_id, 'count': len(sims), 'sims': sims}
        if name == 'sim_state':
            sim_id = params.get('sim_id') or ''
            return self.dispatcher.submit('sim_state', {'sim_id': sim_id}, timeout)
        if name == 'objects':
            query = params.get('query')
            if query is not None and not isinstance(query, str):
                query = str(query)
            near_sim_id = params.get('near_sim_id')
            if near_sim_id in ('', None):
                near_sim_id = None
            radius = _coerce_float(params.get('radius'), 10.0, 0.0, 1000.0)
            limit = _coerce_int(params.get('limit'), 80, 1, 500)
            payload = {'query': query, 'near_sim_id': near_sim_id, 'radius': radius, 'limit': limit}
            return self.dispatcher.submit('objects', payload, timeout)
        if name == 'interact':
            sim_id = params.get('sim_id') or ''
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
                raise BridgeError(ErrorCode.BAD_REQUEST,
                                  'body must include one of "affordance", "tuning_id", "name" or "action"', 400)
            target_id = body.get('target_id', params.get('target_id'))
            if isinstance(target_id, bool):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"target_id" must be an object id, sim id or name', 400)
            if target_id is not None and not isinstance(target_id, (int, str)):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"target_id" must be an object id, sim id or name', 400)
            priority = str(body.get('priority', 'high')).lower()
            insert = str(body.get('insert', 'next')).lower()
            if priority not in ('low', 'high', 'critical'):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"priority" must be low, high or critical', 400)
            if insert not in ('next', 'first', 'last'):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"insert" must be next, first or last', 400)
            payload = {'sim_id': sim_id, 'affordance': spec, 'target_id': target_id,
                       'priority': priority, 'insert': insert}
            return self.dispatcher.submit('interact', payload, timeout)
        if name == 'cancel':
            sim_id = params.get('sim_id') or ''
            interaction_id = body.get('interaction_id')
            if interaction_id in ('', None):
                interaction_id = None
            elif isinstance(interaction_id, bool) or not isinstance(interaction_id, (int, str)):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"interaction_id" must be an id or omitted', 400)
            reason = body.get('reason')
            if reason is not None and not isinstance(reason, str):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"reason" must be a string', 400)
            payload = {'sim_id': sim_id, 'interaction_id': interaction_id, 'reason': reason}
            return self.dispatcher.submit('cancel', payload, timeout)
        if name == 'cheat':
            command = body.get('command')
            if not isinstance(command, str) or not command.strip():
                raise BridgeError(ErrorCode.BAD_REQUEST,
                                  'body must be {"command": "<cheat or console command>"}', 400)
            return self.dispatcher.submit('cheat', {'command': command.strip()}, timeout)
        if name == 'exec':
            code = body.get('code')
            if code is None:
                code = params.get('code')
            if not isinstance(code, str) or not code.strip():
                raise BridgeError(ErrorCode.BAD_REQUEST,
                                  'body must be {"code": "<python source>"}', 400)
            reset = body.get('reset', params.get('reset'))
            if isinstance(reset, str):
                reset = reset.strip().lower() not in ('', '0', 'false', 'no', 'off')
            exec_timeout = _coerce_float(body.get('timeout', params.get('timeout')),
                                         timeout, 1.0, 25.0)
            return self.dispatcher.submit('exec', {'code': code, 'reset': bool(reset)}, exec_timeout)
        if name == 'notify':
            text = body.get('text')
            title = body.get('title')
            if not isinstance(text, str) or not text.strip():
                raise BridgeError(ErrorCode.BAD_REQUEST,
                                  'body must be {"text": "...", "title": "..."}', 400)
            if title is not None and not isinstance(title, str):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"title" must be a string', 400)
            return self.dispatcher.submit('notify', {'text': text, 'title': title}, timeout)
        if name == 'dialogs':
            items = self.dispatcher.submit('dialogs', {}, timeout)
            return {'count': len(items), 'dialogs': items, 'status': dialogs_mod.status()}
        if name == 'dialog_respond':
            dialog_id = params.get('dialog_id')
            if dialog_id in ('', None):
                raise BridgeError(ErrorCode.BAD_REQUEST, 'dialog_id is required', 400)
            response_id = body.get('response_id', params.get('response_id'))
            if response_id in ('', None):
                response_id = None
            if isinstance(response_id, bool) or (response_id is not None
                                                 and not isinstance(response_id, (int, str))):
                raise BridgeError(ErrorCode.BAD_REQUEST,
                                  '"response_id" must be a response id or one of auto/ok/cancel/close', 400)
            picked = body.get('picked')
            if picked is not None and not isinstance(picked, list):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"picked" must be a list of option ids or sim ids', 400)
            text = body.get('text')
            if text is not None and not isinstance(text, str):
                raise BridgeError(ErrorCode.BAD_REQUEST, '"text" must be a string', 400)
            payload = {'dialog_id': dialog_id, 'response_id': response_id, 'picked': picked, 'text': text}
            return self.dispatcher.submit('dialog_respond', payload, timeout)
        if name == 'dialog_settings':
            payload = {}
            for key in ('auto', 'calls_as_popups', 'delay'):
                if key in body:
                    payload[key] = body.get(key)
                elif key in params:
                    payload[key] = params.get(key)
            return self.dispatcher.submit('dialog_settings', payload, timeout)
        raise BridgeError(ErrorCode.NOT_FOUND, 'unknown endpoint', 404)

    # ------------------------------------------------------------------ health
    def health(self):
        with self._state_lock:
            snap = dict(self._snapshot)
        now = time.time()
        last = snap.get('last_tick_at')
        age = round(now - last, 3) if last else None
        stall_limit = max(self.config.tick_seconds * 4.0, 2.0)
        return {
            'service': SERVICE_NAME,
            'version': VERSION,
            'api': API_VERSION,
            'started_at': round(self._started_at, 3),
            'uptime_s': round(now - self._started_at, 3),
            'listening': {'host': self.config.host, 'port': self.port},
            'game': {
                'ready': bool(snap.get('ready')),
                'zone_id': snap.get('zone_id'),
                'lot_id': snap.get('lot_id'),
                'sim_count': snap.get('sim_count') or 0,
                'ticks': snap.get('ticks') or 0,
                'last_tick_at': last,
                'last_tick_age_s': age,
                'tick_seconds': self.config.tick_seconds,
                'stalled': bool(age is None or age > stall_limit),
            },
            'queue': {
                'depth': self.dispatcher.depth(),
                'stats': self.dispatcher.stats(),
            },
            'dialogs': dialogs_mod.status(),
            'auth_required': bool(self.config.token),
        }
