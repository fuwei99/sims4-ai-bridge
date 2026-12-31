"""Small helpers shared by the in-game bridge.

Python 3.7 compatible, standard library only. Nothing in here may raise:
the bridge must never take the game down.

The logger is deliberately hand-rolled: the game's embedded Python does not
ship every stdlib module (``_hashlib`` is missing, for example), so importing
``logging``/``tempfile`` can fail inside the game even though it works in a
normal CPython install.
"""

import os
import sys
import threading
import time
import traceback

_write_lock = threading.Lock()


def _temp_dir():
    for name in ('TEMP', 'TMP', 'TMPDIR'):
        value = os.environ.get(name)
        if value and os.path.isdir(value):
            return value
    try:
        return os.path.expanduser('~')
    except Exception:
        return '.'


def log_path():
    """Where the bridge log lives (``S4BRIDGE_LOG`` overrides the default)."""
    return os.environ.get('S4BRIDGE_LOG') or os.path.join(_temp_dir(), 's4bridge.log')


class BridgeLogger(object):
    """Minimal thread-safe file logger with a ``logging.Logger``-like API."""

    def __init__(self, path=None, echo_stderr=True):
        self.path = path or log_path()
        self.echo_stderr = echo_stderr

    def _write(self, level, message, args=None, with_traceback=False):
        try:
            text = str(message)
            if args:
                try:
                    text = text % args
                except Exception:
                    text = '%s %r' % (text, args)
            if with_traceback:
                try:
                    text = '%s\n%s' % (text, traceback.format_exc())
                except Exception:
                    pass
            now = time.time()
            stamp = '%s,%03d' % (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)),
                                 int((now - int(now)) * 1000))
            try:
                thread_name = threading.current_thread().name
            except Exception:
                thread_name = '?'
            line = '%s %s [%s] %s\n' % (stamp, level, thread_name, text)
            with _write_lock:
                try:
                    with open(self.path, 'a', encoding='utf-8') as fh:
                        fh.write(line)
                except Exception:
                    pass
                if self.echo_stderr and level not in ('DEBUG', 'INFO'):
                    try:
                        sys.stderr.write(line)
                    except Exception:
                        pass
        except Exception:
            pass

    def debug(self, message, *args):
        self._write('DEBUG', message, args)

    def info(self, message, *args):
        self._write('INFO', message, args)

    def warning(self, message, *args):
        self._write('WARNING', message, args)

    def error(self, message, *args):
        self._write('ERROR', message, args)

    def exception(self, message, *args):
        self._write('ERROR', message, args, with_traceback=True)


_logger = None
_logger_lock = threading.Lock()


def get_logger():
    """Return the process-wide bridge logger (created once)."""
    global _logger
    if _logger is None:
        with _logger_lock:
            if _logger is None:
                _logger = BridgeLogger()
    return _logger


def log_exception(message, logger=None):
    logger = logger or get_logger()
    try:
        logger.exception(message)
    except Exception:
        pass


def safe_get(obj, *names, **kwargs):
    """Return the first attribute in *names* that is not None."""
    default = kwargs.get('default')
    if obj is None:
        return default
    for name in names:
        try:
            value = getattr(obj, name, None)
        except Exception:
            value = None
        if value is not None:
            return value
    return default


def safe_call(obj, *names, **kwargs):
    """Call the first callable attribute in *names*, returning default on failure."""
    default = kwargs.get('default')
    args = kwargs.get('args', ())
    if obj is None:
        return default
    for name in names:
        try:
            fn = getattr(obj, name, None)
        except Exception:
            fn = None
        if callable(fn):
            try:
                return fn(*args)
            except Exception:
                continue
    return default


def flag(obj, *names):
    """Read a boolean-ish attribute that may be a property or a method."""
    value = safe_get(obj, *names)
    if callable(value):
        try:
            value = value()
        except Exception:
            value = None
    return bool(value)


def as_float(value, default=None):
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default


def vec3(value):
    """Turn a Vector3-like object into [x, y, z] or None."""
    if value is None:
        return None
    try:
        return [round(float(value.x), 3),
                round(float(value.y), 3),
                round(float(getattr(value, 'z', 0.0)), 3)]
    except Exception:
        return None


def to_jsonable(value, _depth=0):
    """Best-effort conversion of arbitrary game objects into JSON-safe values."""
    if _depth > 4:
        return _short_str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return dict((str(k), to_jsonable(v, _depth + 1)) for k, v in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v, _depth + 1) for v in value]
    # Enums and tuning types: prefer their short name.
    try:
        name = getattr(value, 'name', None)
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    try:
        cls_name = getattr(value, '__name__', None)
        if isinstance(cls_name, str) and cls_name:
            return cls_name
    except Exception:
        pass
    if hasattr(value, 'x') and hasattr(value, 'y'):
        vec = vec3(value)
        if vec is not None:
            return vec
    return _short_str(value)


def _short_str(value):
    try:
        text = str(value)
    except Exception:
        return None
    if len(text) > 200:
        return text[:200] + '...'
    return text
