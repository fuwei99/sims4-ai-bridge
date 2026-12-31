"""In-game console commands (Ctrl+Shift+C): s4bridge.start / stop / status.

Registered only when the game's ``sims4.commands`` module is importable.
"""

from .util import get_logger, log_exception

log = get_logger()


def _say(text, connection):
    try:
        from sims4.commands import output
        output(text, connection)
    except Exception:
        log.info('%s', text)


def register(get_bridge):
    try:
        from sims4.commands import Command, CommandType
    except Exception:
        log.info('sims4.commands not available; console commands are skipped')
        return
    command_type = getattr(CommandType, 'Any', CommandType.Live)

    @Command('s4bridge.status', command_type=command_type)
    def _status(_connection=None):
        try:
            bridge = get_bridge()
            h = bridge.health()
            game = h['game']
            queue_info = h['queue']
            _say('s4bridge %s | %s:%s | ready=%s zone=%s sims=%s | ticks=%s stalled=%s | queue depth=%s %s'
                 % (h['version'], h['listening']['host'], h['listening']['port'],
                    game['ready'], game['zone_id'], game['sim_count'], game['ticks'],
                    game['stalled'], queue_info['depth'], queue_info['stats']), _connection)
        except Exception as exc:
            _say('s4bridge.status failed: %s: %s' % (type(exc).__name__, exc), _connection)

    @Command('s4bridge.start', command_type=command_type)
    def _start(_connection=None):
        try:
            import s4bridge
            bridge = s4bridge.start_bridge()
            _say('s4bridge started on %s:%s' % (bridge.config.host, bridge.port), _connection)
        except Exception as exc:
            log_exception('s4bridge.start failed')
            _say('s4bridge.start failed: %s: %s' % (type(exc).__name__, exc), _connection)

    @Command('s4bridge.stop', command_type=command_type)
    def _stop(_connection=None):
        try:
            import s4bridge
            s4bridge.stop_bridge()
            _say('s4bridge stopped', _connection)
        except Exception as exc:
            log_exception('s4bridge.stop failed')
            _say('s4bridge.stop failed: %s: %s' % (type(exc).__name__, exc), _connection)
