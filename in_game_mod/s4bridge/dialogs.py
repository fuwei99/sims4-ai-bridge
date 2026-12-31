"""UI dialog capture and auto-answer (Python 3.7).

The Sims 4 pauses the simulation while a modal dialog is waiting for a click:
incoming phone calls / invitations, story prompts, pickers, "are you sure?"
boxes. Script mods can answer those dialogs exactly like the player's UI does:
``UiDialogService`` keeps every open dialog in ``_active_dialogs`` and
``dialog_respond(dialog_id, response_id, client)`` runs the chosen button and
closes the window on screen.

We wrap three methods of ``UiDialogService`` (``dialog_show``,
``dialog_respond`` and ``_dialog_cancel_internal``) to keep a small journal of
what was shown/answered, and the main-thread :func:`tick` (called from
``Bridge.tick``) answers the dialogs that match the auto policy after a short
delay:

* ``auto = 'off'``   - only capture, never answer
* ``auto = 'all'``   - answer every non-picker dialog (default, AFK friendly:
  the game pauses on every modal popup, so leaving them open stops time)
* ``auto = 'calls'`` - answer phone-call dialogs only; decline when the
  dialog offers a decline button, otherwise close it the way the game's own
  "silence phone" option does

Phone calls normally arrive as a ringing phone (not a dialog) until the player
picks it up. While the bridge runs with ``calls_as_popups`` the ring hook
delivers them as their pop-up dialog instead, so answering them also clears
the call on screen (same trick as TS4-MCP's ``ops/dialogs.py``).

Localized strings are protobuf ``LocalizedString`` messages: the client's
string table resolves them, the script layer cannot. We return
``{'hash': int, 'tokens': [...]}`` and fill in sim names where a token points
at a sim, which is what the external tools print.
"""

import os
import time

from .util import get_logger, log_exception, safe_get

log = get_logger()

_DEFAULT_SETTINGS = {
    'auto': 'all',
    'calls_as_popups': True,
    'delay': 0.8,
}

_DECLINE_REQUESTS = ('DECLINE', 'CANCEL', 'CLOSE', 'NO', 'REJECT', 'LEAVE',
                     'DISAGREE', 'REFUSE', 'DISMISS', 'IGNORE')
_ACCEPT_REQUESTS = ('OK', 'ACCEPT', 'YES', 'CONTINUE', 'CONFIRM', 'JOIN',
                    'AGREE', 'PROCEED')

_RESPONSE_ALIASES = {
    'ok': 'DIALOG_RESPONSE_OK',
    'cancel': 'DIALOG_RESPONSE_CANCEL',
    'close': 'DIALOG_RESPONSE_CLOSED',
    'accept': 'DIALOG_RESPONSE_ACCEPT',
    'decline': 'DIALOG_RESPONSE_DECLINE',
}

_MAX_EVENTS = 30


def _env_settings():
    settings = dict(_DEFAULT_SETTINGS)
    auto = (os.environ.get('S4BRIDGE_AUTO_DIALOGS') or 'all').strip().lower()
    if auto not in ('off', 'calls', 'all'):
        auto = 'all'
    settings['auto'] = auto
    raw = (os.environ.get('S4BRIDGE_CALLS_AS_POPUPS') or '1').strip().lower()
    settings['calls_as_popups'] = raw not in ('0', 'false', 'no', 'off')
    raw = os.environ.get('S4BRIDGE_DIALOG_DELAY')
    if raw:
        try:
            settings['delay'] = max(0.0, min(10.0, float(raw)))
        except Exception:
            pass
    return settings


_state = {
    'hooked': False,
    'unsupported': False,
    'ring_hooked': False,
    'hook_attempts': 0,
    'settings': _env_settings(),
    'first_seen': {},     # dialog id -> wall clock time when first observed
    'answered': {},       # dialog id -> wall clock time when we answered it
    'events': [],         # recent dialog lifecycle records
    'stats': {'shown': 0, 'auto_answered': 0, 'manual_answered': 0,
              'closed': 0, 'errors': 0},
}


# --------------------------------------------------------------------------- helpers
def _services():
    import services
    return services


def _active_dialogs():
    try:
        svc = _services().ui_dialog_service()
        if svc is None:
            return {}
        return dict(getattr(svc, '_active_dialogs', None) or {})
    except Exception:
        return {}


def _dialog_id(dialog):
    value = safe_get(dialog, 'dialog_id', 'id')
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return value


def _sim_name(sim_id):
    try:
        info = _services().sim_info_manager().get(int(sim_id))
    except Exception:
        info = None
    if info is None:
        return None
    name = safe_get(info, 'full_name')
    if isinstance(name, str) and name.strip():
        return name.strip()
    first = safe_get(info, 'first_name') or ''
    last = safe_get(info, 'last_name') or ''
    return ('%s %s' % (first, last)).strip() or None


def _loc(value):
    """Compact, JSON-safe description of a localized string."""
    if value is None:
        return None
    if isinstance(value, str):
        return {'text': value}
    sid = getattr(value, '_string_id', None)
    if sid is not None:
        try:
            return {'hash': int(sid)} if int(sid) else None
        except Exception:
            return None
    raw_hash = getattr(value, 'hash', None)
    if raw_hash is None:
        return None
    try:
        out = {'hash': int(raw_hash)}
    except Exception:
        return None
    if not out['hash']:
        return None
    try:
        tokens = []
        for token in getattr(value, 'tokens', None) or ():
            sim_id = 0
            try:
                sim_id = int(getattr(token, 'sim_id', 0) or 0)
            except Exception:
                sim_id = 0
            if sim_id:
                entry = {'sim_id': sim_id}
                name = _sim_name(sim_id)
                if name:
                    entry['name'] = name
                tokens.append(entry)
                continue
            handled = False
            for field in ('text_string', 'raw_text'):
                try:
                    if token.HasField(field):
                        text = getattr(token, field)
                        tokens.append(_loc(text) if not isinstance(text, str) else {'text': text})
                        handled = True
                        break
                except Exception:
                    continue
            if handled:
                continue
            try:
                if token.HasField('number'):
                    tokens.append({'number': token.number})
            except Exception:
                pass
        if tokens:
            out['tokens'] = tokens
    except Exception:
        pass
    return out


def _enum_name(value):
    if value is None:
        return None
    name = getattr(value, 'name', None)
    if isinstance(name, str):
        return name
    text = str(value)
    return text.split('.')[-1] if '.' in text else text


def _is_phone_call(dialog):
    if getattr(dialog, '_ts4_was_call', False) or getattr(dialog, '_s4bridge_was_call', False):
        return True
    try:
        from ui.ui_dialog import PhoneRingType
        fn = getattr(dialog, 'get_phone_ring_type', None)
        if callable(fn):
            return fn() != PhoneRingType.NO_RING
    except Exception:
        pass
    name = type(dialog).__name__.lower()
    return 'phone' in name or 'phonecall' in name


def dialog_brief(dialog, include_responses=True):
    """JSON-safe description of one dialog: type, title/text, buttons, owner."""
    brief = {'dialog_id': _dialog_id(dialog), 'type': type(dialog).__name__}
    if _is_phone_call(dialog):
        brief['phone_call'] = True
    for attr in ('title', 'text'):
        try:
            value = getattr(dialog, attr, None)
            if value is None:
                continue
            getter = getattr(dialog, '_get_%s' % attr, None)
            if callable(getter):
                brief[attr] = _loc(getter())
            elif callable(value):
                try:
                    extra = getattr(dialog, '_additional_tokens', ()) or ()
                    brief[attr] = _loc(value(*extra))
                except Exception:
                    brief[attr] = _loc(value())
            else:
                brief[attr] = _loc(value)
        except Exception:
            continue
    try:
        owner = getattr(dialog, 'owner', None)
        if owner is not None:
            brief['owner_sim_id'] = safe_get(owner, 'sim_id')
            brief['owner'] = safe_get(owner, 'full_name')
    except Exception:
        pass
    if include_responses:
        responses = []
        try:
            extra = tuple(getattr(dialog, '_additional_responses', None) or ())
            declared = tuple(getattr(dialog, 'responses', None) or ())
            for response in declared + extra:
                entry = {}
                rid = safe_get(response, 'dialog_response_id', 'response_id')
                try:
                    entry['response_id'] = int(rid)
                except Exception:
                    continue
                try:
                    text = getattr(response, 'text', None)
                    if callable(text):
                        text = text()
                    entry['text'] = _loc(text)
                except Exception:
                    pass
                try:
                    entry['ui_request'] = _enum_name(getattr(response, 'ui_request', None))
                except Exception:
                    pass
                responses.append(entry)
        except Exception:
            pass
        brief['responses'] = responses
        brief['is_picker'] = hasattr(dialog, 'picker_rows')
        brief['text_input'] = bool(getattr(dialog, 'text_input_responses', None))
    return brief


def _record_event(kind, payload):
    entry = {'event': kind, 'ts': round(time.time(), 3)}
    try:
        entry.update(payload)
    except Exception:
        pass
    events = _state['events']
    events.append(entry)
    if len(events) > _MAX_EVENTS:
        del events[:len(events) - _MAX_EVENTS]


# --------------------------------------------------------------------------- hooks
def install_hooks():
    """Patch UiDialogService so open dialogs are captured. Safe to call often."""
    if _state['hooked']:
        return True
    if _state['unsupported']:
        return False
    try:
        from ui.ui_dialog_service import UiDialogService
    except Exception as exc:
        _state['hook_attempts'] += 1
        attempts = _state['hook_attempts']
        if attempts in (1, 40, 200) or attempts % 800 == 0:
            log.info('dialog hooks: ui_dialog_service not importable yet (%r)', exc)
        return False
    if not (hasattr(UiDialogService, 'dialog_show') and hasattr(UiDialogService, 'dialog_respond')):
        _state['unsupported'] = True
        log.warning('dialog hooks: UiDialogService has no dialog_show/dialog_respond; dialogs will not be captured')
        return False
    try:
        original_show = UiDialogService.dialog_show
        original_respond = UiDialogService.dialog_respond
        original_cancel = getattr(UiDialogService, '_dialog_cancel_internal', None)

        def dialog_show(self, dialog, *args, **kwargs):
            result = original_show(self, dialog, *args, **kwargs)
            try:
                did = _dialog_id(dialog)
                brief = dialog_brief(dialog, include_responses=False)
                _state['stats']['shown'] += 1
                if did is not None and did not in _state['first_seen']:
                    _state['first_seen'][did] = time.time()
                _record_event('shown', {'dialog_id': did, 'type': brief.get('type'),
                                        'phone_call': bool(brief.get('phone_call'))})
            except Exception:
                log_exception('dialog_show hook failed')
            return result

        def dialog_respond(self, dialog_id, response, *args, **kwargs):
            result = original_respond(self, dialog_id, response, *args, **kwargs)
            try:
                _state['stats']['closed'] += 1
                _record_event('closed', {'dialog_id': dialog_id, 'response_id': response})
            except Exception:
                pass
            return result

        def dialog_cancel_internal(self, dialog, *args, **kwargs):
            result = original_cancel(self, dialog, *args, **kwargs)
            try:
                _state['stats']['closed'] += 1
                _record_event('closed', {'dialog_id': _dialog_id(dialog), 'cancelled': True})
            except Exception:
                pass
            return result

        dialog_show._s4bridge_wrapped = True
        dialog_respond._s4bridge_wrapped = True
        dialog_show._s4bridge_original = original_show
        dialog_respond._s4bridge_original = original_respond
        UiDialogService.dialog_show = dialog_show
        UiDialogService.dialog_respond = dialog_respond
        if original_cancel is not None:
            dialog_cancel_internal._s4bridge_wrapped = True
            UiDialogService._dialog_cancel_internal = dialog_cancel_internal
        _state['hooked'] = True
        log.info('dialog hooks installed')
        return True
    except Exception:
        log_exception('could not install dialog hooks')
        _state['unsupported'] = True
        return False


def install_ring_hook():
    """Deliver ringing phone calls as pop-up dialogs so they can be answered."""
    if _state['ring_hooked']:
        return True
    if _state['unsupported']:
        return False
    try:
        from ui.ui_dialog_service import UiDialogService
        from ui.ui_dialog import PhoneRingType
    except Exception:
        return False
    current = UiDialogService.dialog_show
    if getattr(current, '_s4bridge_ring_wrapped', False):
        _state['ring_hooked'] = True
        return True
    try:
        def dialog_show(self, dialog, *args, **kwargs):
            try:
                ring = args[0] if args else kwargs.get('phone_ring_type')
                if (ring is not None and ring != PhoneRingType.NO_RING
                        and _state['settings'].get('calls_as_popups')):
                    dialog._s4bridge_was_call = True
                    return current(self, dialog, PhoneRingType.NO_RING, *args[1:], **kwargs)
            except Exception:
                log_exception('ring hook failed')
            return current(self, dialog, *args, **kwargs)

        dialog_show._s4bridge_ring_wrapped = True
        dialog_show._s4bridge_wrapped = True
        dialog_show._s4bridge_original = getattr(current, '_s4bridge_original', current)
        UiDialogService.dialog_show = dialog_show
        _state['ring_hooked'] = True
        log.info('phone calls will be delivered as pop-up dialogs while the bridge runs')
        return True
    except Exception:
        log_exception('could not install the phone ring hook')
        return False


# --------------------------------------------------------------------------- answering
def _first_client():
    try:
        return _services().client_manager().get_first_client()
    except Exception:
        return None


def _button_value(attr_name):
    try:
        from ui.ui_dialog import ButtonType
    except Exception:
        return None
    value = getattr(ButtonType, attr_name, None)
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return value


def choose_response(brief):
    """Pick a response id for a dialog without the player: decline first, then the only button."""
    responses = brief.get('responses') or []
    if not responses:
        return None
    for response in responses:
        request = str(response.get('ui_request') or '').upper()
        if any(tag in request for tag in _DECLINE_REQUESTS):
            return response.get('response_id')
    if len(responses) == 1:
        return responses[0].get('response_id')
    for response in responses:
        request = str(response.get('ui_request') or '').upper()
        if any(tag in request for tag in _ACCEPT_REQUESTS):
            return response.get('response_id')
    return None


def _should_auto(brief):
    mode = _state['settings'].get('auto')
    if mode == 'off' or brief.get('is_picker'):
        return False
    if mode == 'all':
        return True
    return bool(brief.get('phone_call'))


def _call_respond(svc, dialog_id, response_id, client):
    fn = getattr(svc, 'dialog_respond', None)
    if not callable(fn):
        raise RuntimeError('ui dialog service has no dialog_respond')
    try:
        return fn(dialog_id, response_id, client)
    except TypeError:
        try:
            return fn(dialog_id, response_id)
        except TypeError:
            return fn(dialog_id, response_id, client=client)


def _resolve_picks(dialog, picked):
    rows = list(getattr(dialog, 'picker_rows', None) or ())
    by_option = {}
    for row in rows:
        by_option[getattr(row, 'option_id', None)] = row
    chosen = []
    unknown = []
    for pick in picked:
        match = None
        try:
            number = int(pick)
            if number in by_option:
                match = number
            else:
                for row in rows:
                    sim_id = getattr(row, 'sim_id', None)
                    if sim_id is not None and int(sim_id) == number:
                        match = getattr(row, 'option_id', None)
                        break
        except (TypeError, ValueError):
            text = str(pick).strip().lower()
            for row in rows:
                name = None
                sim_id = getattr(row, 'sim_id', None)
                if sim_id is not None:
                    name = _sim_name(sim_id)
                if name and (text == name.lower() or text in name.lower()):
                    match = getattr(row, 'option_id', None)
                    break
        if match is None:
            unknown.append(pick)
        elif match not in chosen:
            chosen.append(match)
    return chosen, unknown


def respond(dialog_id, response_id=None, picked=None, text=None):
    """Answer an open dialog the way the player's UI would. Main thread only."""
    from .dispatch import BridgeError
    from .protocol import ErrorCode
    try:
        services = _services()
        svc = services.ui_dialog_service()
    except Exception as exc:
        raise BridgeError(ErrorCode.DIALOGS_UNAVAILABLE, 'ui dialog service unavailable: %s' % exc, 503)
    if svc is None:
        raise BridgeError(ErrorCode.DIALOGS_UNAVAILABLE, 'ui dialog service is not running', 503)
    dialogs = _active_dialogs()
    try:
        numeric = int(dialog_id)
    except (TypeError, ValueError):
        raise BridgeError(ErrorCode.BAD_REQUEST, 'dialog_id must be an integer id', 400)
    key = numeric
    dialog = dialogs.get(numeric)
    if dialog is None:
        dialog = dialogs.get(str(dialog_id))
        if dialog is not None:
            key = str(dialog_id)
    if dialog is None:
        raise BridgeError(ErrorCode.DIALOG_NOT_FOUND, 'dialog %s is not open' % (dialog_id,), 404,
                          details={'open': [str(k) for k in dialogs.keys()]})
    brief = dialog_brief(dialog)
    if picked:
        options, unknown = _resolve_picks(dialog, picked)
        if unknown or not options:
            raise BridgeError(ErrorCode.BAD_REQUEST,
                              'could not match picks %r to picker rows' % (unknown or picked,), 400,
                              details={'picker_rows': [getattr(r, 'option_id', None)
                                                       for r in (getattr(dialog, 'picker_rows', None) or ())]})
        fn = getattr(svc, 'dialog_pick_result', None)
        if callable(fn):
            try:
                fn(key, picked_results=options)
            except Exception as exc:
                raise BridgeError(ErrorCode.DIALOG_RESPOND_FAILED, 'the game rejected the picks: %s' % exc, 422)
        if response_id is None:
            response_id = 'ok'
    if text is not None:
        try:
            inputs = getattr(dialog, 'text_input_responses', None)
            if inputs:
                name = next(iter(inputs))
                fn = getattr(svc, 'dialog_text_input', None)
                if callable(fn):
                    fn(key, name, str(text))
                else:
                    inputs[name] = str(text)
        except Exception:
            pass
    candidates = []
    if response_id is None or (isinstance(response_id, str) and response_id.strip().lower() == 'auto'):
        chosen = choose_response(brief)
        if chosen is not None:
            candidates.append(chosen)
        for attr in ('DIALOG_RESPONSE_CANCEL', 'DIALOG_RESPONSE_CLOSED'):
            value = _button_value(attr)
            if value is not None and value not in candidates:
                candidates.append(value)
    elif isinstance(response_id, str) and response_id.strip().lower() in _RESPONSE_ALIASES:
        value = _button_value(_RESPONSE_ALIASES[response_id.strip().lower()])
        if value is None:
            raise BridgeError(ErrorCode.BAD_REQUEST,
                              'unknown response alias %r (use ok, cancel, close, accept, decline or a response id)'
                              % (response_id,), 400)
        candidates.append(value)
    elif isinstance(response_id, bool):
        raise BridgeError(ErrorCode.BAD_REQUEST, 'response_id must be an id or an alias', 400)
    else:
        try:
            candidates.append(int(response_id))
        except (TypeError, ValueError):
            raise BridgeError(ErrorCode.BAD_REQUEST, 'response_id must be an id or an alias', 400)
    client = _first_client()
    last_error = None
    for rid in candidates:
        try:
            accepted = _call_respond(svc, key, rid, client)
        except Exception as exc:
            last_error = exc
            continue
        if accepted:
            _state['answered'][key] = time.time()
            _record_event('answered', {'dialog_id': key, 'response_id': rid})
            return {
                'dialog_id': key,
                'type': brief.get('type'),
                'response_id': rid,
                'ok': True,
                'still_open': key in _active_dialogs(),
                'responses': brief.get('responses') or [],
            }
        last_error = 'the game rejected response %r' % (rid,)
    raise BridgeError(ErrorCode.DIALOG_RESPOND_FAILED,
                      'could not answer dialog %s: %s' % (dialog_id, last_error), 422,
                      details={'responses': brief.get('responses') or []})


def list_dialogs():
    now = time.time()
    out = []
    for key, dialog in _active_dialogs().items():
        try:
            brief = dialog_brief(dialog)
        except Exception:
            brief = {'type': type(dialog).__name__}
        brief['dialog_id'] = key
        seen = _state['first_seen'].get(key)
        brief['age_s'] = round(now - seen, 2) if seen else None
        out.append(brief)
    return out


def status():
    return {
        'hooked': bool(_state['hooked']),
        'unsupported': bool(_state['unsupported']),
        'ring_hooked': bool(_state['ring_hooked']),
        'settings': dict(_state['settings']),
        'stats': dict(_state['stats']),
        'events': list(_state['events'][-10:]),
    }


def update_settings(payload):
    """Change the auto policy at runtime. Returns the new settings."""
    payload = payload or {}
    settings = _state['settings']
    if 'auto' in payload and payload['auto'] is not None:
        value = str(payload['auto']).strip().lower()
        if value not in ('off', 'calls', 'all'):
            from .dispatch import BridgeError
            from .protocol import ErrorCode
            raise BridgeError(ErrorCode.BAD_REQUEST, '"auto" must be off, calls or all', 400)
        settings['auto'] = value
    if 'calls_as_popups' in payload and payload['calls_as_popups'] is not None:
        raw = payload['calls_as_popups']
        if isinstance(raw, str):
            settings['calls_as_popups'] = raw.strip().lower() not in ('0', 'false', 'no', 'off', '')
        else:
            settings['calls_as_popups'] = bool(raw)
    if 'delay' in payload and payload['delay'] is not None:
        try:
            settings['delay'] = max(0.0, min(10.0, float(payload['delay'])))
        except (TypeError, ValueError):
            from .dispatch import BridgeError
            from .protocol import ErrorCode
            raise BridgeError(ErrorCode.BAD_REQUEST, '"delay" must be a number of seconds', 400)
    if settings.get('auto') != 'off' and settings.get('calls_as_popups') and _state['hooked']:
        install_ring_hook()
    return dict(settings)


# --------------------------------------------------------------------------- main thread tick
def tick(now=None):
    """Called from Bridge.tick() on the game's main thread."""
    now = time.time() if now is None else now
    if not _state['hooked'] and not _state['unsupported']:
        install_hooks()
    if not _state['hooked']:
        return
    settings = _state['settings']
    if settings.get('auto') != 'off' and settings.get('calls_as_popups') and not _state['ring_hooked']:
        install_ring_hook()
    dialogs = _active_dialogs()
    for key in list(_state['first_seen'].keys()):
        if key not in dialogs:
            _state['first_seen'].pop(key, None)
    for key in list(_state['answered'].keys()):
        if key not in dialogs and len(_state['answered']) > 100:
            _state['answered'].pop(key, None)
    if settings.get('auto') == 'off':
        return
    delay = settings.get('delay', 0.8)
    for key, dialog in dialogs.items():
        if key in _state['answered']:
            continue
        seen = _state['first_seen'].get(key)
        if seen is None:
            _state['first_seen'][key] = now
            continue
        if now - seen < delay:
            continue
        try:
            brief = dialog_brief(dialog)
        except Exception:
            continue
        if not _should_auto(brief):
            continue
        try:
            result = respond(key, 'auto')
            _state['stats']['auto_answered'] += 1
            log.info('auto-answered dialog %s (%s) with response %s',
                     key, brief.get('type'), result.get('response_id'))
        except Exception as exc:
            _state['stats']['errors'] += 1
            _state['answered'][key] = now
            log.info('auto-answer failed for dialog %s: %s', key, exc)
