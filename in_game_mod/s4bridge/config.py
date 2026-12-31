"""Bridge configuration. Defaults are safe for a single-player machine:
loopback only, fixed port, no authentication unless a token is supplied."""

import os

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8765
DEFAULT_TICK_SECONDS = 0.25
DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_MAX_BODY_BYTES = 1024 * 1024
DEFAULT_MAX_QUEUE = 256


def _env_int(name, default):
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw.strip())
    except Exception:
        return default


def _env_float(name, default):
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw.strip())
    except Exception:
        return default


class Config(object):
    def __init__(self,
                 host=DEFAULT_HOST,
                 port=DEFAULT_PORT,
                 tick_seconds=DEFAULT_TICK_SECONDS,
                 timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
                 token=None,
                 max_body_bytes=DEFAULT_MAX_BODY_BYTES,
                 max_queue=DEFAULT_MAX_QUEUE):
        self.host = host
        self.port = int(port)
        self.tick_seconds = float(tick_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self.token = token or None
        self.max_body_bytes = int(max_body_bytes)
        self.max_queue = int(max_queue)

    @classmethod
    def from_env(cls):
        return cls(
            host=os.environ.get('S4BRIDGE_HOST') or DEFAULT_HOST,
            port=_env_int('S4BRIDGE_PORT', DEFAULT_PORT),
            tick_seconds=_env_float('S4BRIDGE_TICK', DEFAULT_TICK_SECONDS),
            timeout_seconds=_env_float('S4BRIDGE_TIMEOUT', DEFAULT_TIMEOUT_SECONDS),
            token=os.environ.get('S4BRIDGE_TOKEN') or None,
            max_body_bytes=_env_int('S4BRIDGE_MAX_BODY', DEFAULT_MAX_BODY_BYTES),
            max_queue=_env_int('S4BRIDGE_MAX_QUEUE', DEFAULT_MAX_QUEUE),
        )

    def as_dict(self):
        return {
            'host': self.host,
            'port': self.port,
            'tick_seconds': self.tick_seconds,
            'timeout_seconds': self.timeout_seconds,
            'auth_required': bool(self.token),
            'max_body_bytes': self.max_body_bytes,
            'max_queue': self.max_queue,
        }
