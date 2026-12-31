"""s4bridge - a tiny HTTP bridge that exposes The Sims 4 to external agents.

Loaded by the game from ``s4bridge.ts4script``. On import inside the game it
starts a loopback HTTP server on 127.0.0.1:8765 and installs a real-time alarm
that pumps queued requests on the main thread.

Importing this package outside the game (tests, build scripts) does nothing:
autostart only happens when the game's ``services`` module is importable.

Environment variables
---------------------
S4BRIDGE_HOST / S4BRIDGE_PORT   listen address (default 127.0.0.1:8765)
S4BRIDGE_TICK                   alarm period in seconds (default 0.25)
S4BRIDGE_TIMEOUT                per-request timeout in seconds (default 8)
S4BRIDGE_TOKEN                  optional bearer token; when set, requests need
                                ``Authorization: Bearer <token>``
S4BRIDGE_DISABLE=1              skip autostart (server can still be started
                                from the console with ``s4bridge.start``)
S4BRIDGE_AUTO_DIALOGS           modal dialog auto-answer policy: off | calls | all
                                (default: all - answer every non-picker popup)
S4BRIDGE_AFK_CHEATS             one-shot cheats run when the zone is ready
                                (default: 'ui.dialog.auto_respond;Household.autopay_bills true';
                                'off' disables them)
S4BRIDGE_CALLS_AS_POPUPS        1 (default) delivers ringing phone calls as
                                pop-up dialogs so they can be answered/closed
S4BRIDGE_DIALOG_DELAY           seconds to wait before auto-answering (0.8)
S4BRIDGE_LOG                    log file path (default %TEMP%/s4bridge.log)
S4BRIDGE_BOOT_LOG               boot marker path (default %TEMP%/s4bridge_boot.log)
"""

import os
import sys
import time


def _temp_dir():
    for name in ('TEMP', 'TMP', 'TMPDIR'):
        value = os.environ.get(name)
        if value and os.path.isdir(value):
            return value
    try:
        return os.path.expanduser('~')
    except Exception:
        return '.'


def _boot_log(message):
    """Append a line to the boot marker file.

    The game silently swallows script-mod import errors, so the first
    statements of this module must only rely on ``os``/``sys``/``time`` and
    record anything that goes wrong where we can read it afterwards.
    """
    try:
        path = os.environ.get('S4BRIDGE_BOOT_LOG') or os.path.join(_temp_dir(), 's4bridge_boot.log')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), message))
    except Exception:
        pass


_boot_log('import start (python %s)' % sys.version.split()[0])

try:
    from . import config as _config
    from . import protocol as _protocol
    from .util import get_logger, log_exception
except Exception:
    try:
        import traceback
        _boot_log('IMPORT FAILED:\n' + traceback.format_exc())
    except Exception:
        pass
    raise

__version__ = _protocol.VERSION

log = get_logger()
_bridge = None


def get_bridge():
    """Return the process-wide Bridge, creating it on first use."""
    global _bridge
    if _bridge is None:
        from .bridge import Bridge
        _bridge = Bridge(adapter=None, config=_config.Config.from_env())
    return _bridge


def start_bridge():
    bridge = get_bridge()
    if bridge.server is None:
        bridge.start(install_alarm=True)
    return bridge


def stop_bridge():
    global _bridge
    if _bridge is not None:
        _bridge.stop()
        _bridge = None


def _in_game():
    try:
        import services  # noqa: F401
        return True
    except Exception:
        pass
    try:
        import game_services  # noqa: F401
        return True
    except Exception:
        return False


def _autostart():
    if os.environ.get('S4BRIDGE_DISABLE') == '1':
        log.info('S4BRIDGE_DISABLE=1, autostart skipped')
        _boot_log('autostart skipped (S4BRIDGE_DISABLE=1)')
        return
    if not _in_game():
        _boot_log('not inside the game (no services module); autostart skipped')
        return
    try:
        bridge = start_bridge()
        _boot_log('bridge started on %s:%s' % (bridge.config.host, bridge.port))
    except Exception:
        try:
            import traceback
            _boot_log('AUTOSTART FAILED:\n' + traceback.format_exc())
        except Exception:
            pass
        log_exception('autostart failed (the game keeps running without the bridge)')


_autostart()

try:
    from . import commands as _commands
    _commands.register(get_bridge)
    _boot_log('console commands registered')
except Exception:
    try:
        import traceback
        _boot_log('COMMAND REGISTRATION FAILED:\n' + traceback.format_exc())
    except Exception:
        pass
    log_exception('console command registration failed')
