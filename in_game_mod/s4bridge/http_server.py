"""Tiny JSON-over-HTTP server built on raw sockets.

Runs on its own daemon thread; it never touches game state directly. Every
game operation is delegated to ``bridge.handle(...)`` which routes through the
dispatcher onto the game's main thread (except ``/health`` and ``/`` which are
answered from a snapshot so they work even while the game is paused).

``http.server`` / ``socketserver`` / ``urllib.parse`` are intentionally not
used: the game's embedded Python does not ship every stdlib module, and the
``http.server`` import chain pulls in ``email`` -> ``hashlib`` which can fail
inside the game. Everything here only needs ``socket``, ``threading``,
``json`` and ``re``.
"""

import json
import re
import socket
import threading

from .dispatch import BridgeError
from .protocol import ErrorCode, VERSION, error, ok
from .util import get_logger, to_jsonable

log = get_logger()


class Route(object):
    __slots__ = ('method', 'pattern', 'name')

    def __init__(self, method, pattern, name):
        self.method = method
        self.pattern = re.compile(pattern)
        self.name = name


ROUTES = [
    Route('GET', r'^/$', 'index'),
    Route('GET', r'^/health$', 'health'),
    Route('GET', r'^/sims$', 'sims'),
    Route('GET', r'^/sim/(?P<sim_id>[^/]+)/state$', 'sim_state'),
    Route('GET', r'^/objects$', 'objects'),
    Route('POST', r'^/sim/(?P<sim_id>[^/]+)/interact$', 'interact'),
    Route('POST', r'^/sim/(?P<sim_id>[^/]+)/cancel$', 'cancel'),
    Route('POST', r'^/cheat$', 'cheat'),
    Route('POST', r'^/exec$', 'exec'),
    Route('POST', r'^/notify$', 'notify'),
    Route('GET', r'^/dialogs$', 'dialogs'),
    Route('POST', r'^/dialogs/settings$', 'dialog_settings'),
    Route('POST', r'^/dialogs/(?P<dialog_id>[^/]+)/respond$', 'dialog_respond'),
]

ENDPOINTS = [
    {'method': 'GET', 'path': '/health', 'description': 'bridge and game readiness'},
    {'method': 'GET', 'path': '/sims', 'description': 'sims currently in the loaded zone'},
    {'method': 'GET', 'path': '/sim/{sim_id}/state', 'description': 'needs, buffs, funds, queue, career, surroundings'},
    {'method': 'GET', 'path': '/objects', 'description': 'interactive objects on the lot (?query=&near_sim_id=&radius=&limit=)'},
    {'method': 'POST', 'path': '/sim/{sim_id}/interact', 'description': 'queue an interaction: {"affordance"|"tuning_id"|"name", "target_id", "priority", "insert"}'},
    {'method': 'POST', 'path': '/sim/{sim_id}/cancel', 'description': 'cancel the queue or one interaction: {"interaction_id"}'},
    {'method': 'POST', 'path': '/cheat', 'description': 'run a cheat or console command'},
    {'method': 'POST', 'path': '/exec', 'description': 'run Python inside the game (main thread): {"code": "...", "reset": false, "timeout": 8}'},
    {'method': 'POST', 'path': '/notify', 'description': 'show an in-game notification'},
    {'method': 'GET', 'path': '/dialogs', 'description': 'open modal dialogs waiting for a click, plus the auto-answer policy'},
    {'method': 'POST', 'path': '/dialogs/{dialog_id}/respond', 'description': 'answer a dialog: {"response_id": "auto"|"ok"|"cancel"|<id>, "picked": [...], "text": "..."}'},
    {'method': 'POST', 'path': '/dialogs/settings', 'description': 'change the auto-answer policy: {"auto": "off"|"calls"|"all", "calls_as_popups": true, "delay": 0.8}'},
]

_REASONS = {
    200: 'OK',
    201: 'Created',
    204: 'No Content',
    400: 'Bad Request',
    401: 'Unauthorized',
    403: 'Forbidden',
    404: 'Not Found',
    405: 'Method Not Allowed',
    408: 'Request Timeout',
    409: 'Conflict',
    413: 'Payload Too Large',
    422: 'Unprocessable Entity',
    429: 'Too Many Requests',
    500: 'Internal Server Error',
    503: 'Service Unavailable',
    504: 'Gateway Timeout',
}

_HEX = '0123456789abcdefABCDEF'


def resolve(method, path):
    """Return ``(route, params, allowed_methods)`` for a request."""
    matched = None
    params = None
    allowed = []
    for route in ROUTES:
        m = route.pattern.match(path)
        if not m:
            continue
        if route.method not in allowed:
            allowed.append(route.method)
        if route.method == method and matched is None:
            matched = route
            params = m.groupdict()
    return matched, params, allowed


def _unquote(text, plus=False):
    """Percent-decode *text* (UTF-8). ``plus=True`` also turns '+' into a space."""
    if not text:
        return ''
    if '%' not in text and not (plus and '+' in text):
        return text
    out = bytearray()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '%' and i + 2 < n and text[i + 1] in _HEX and text[i + 2] in _HEX:
            out.append(int(text[i + 1:i + 3], 16))
            i += 3
        elif plus and ch == '+':
            out.append(0x20)
            i += 1
        else:
            out.extend(ch.encode('utf-8', 'replace'))
            i += 1
    try:
        return bytes(out).decode('utf-8', 'replace')
    except Exception:
        return text


def _parse_query(query):
    """Equivalent of ``parse_qsl(query, keep_blank_values=False)`` as a dict."""
    merged = {}
    if not query:
        return merged
    for pair in query.split('&'):
        if not pair:
            continue
        key, _sep, value = pair.partition('=')
        key = _unquote(key, plus=True)
        value = _unquote(value, plus=True)
        if key and value != '':
            merged[key] = value
    return merged


class BridgeHTTPServer(object):
    """Thread-per-connection HTTP server speaking just enough HTTP/1.1."""

    allow_reuse_address = True
    request_timeout = 15.0
    max_header_bytes = 64 * 1024

    def __init__(self, address, bridge):
        self.bridge = bridge
        self._shutdown = threading.Event()
        self._closed = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._sock.bind(address)
            self._sock.listen(64)
            self._sock.settimeout(0.2)
            self.server_address = self._sock.getsockname()
        except Exception:
            try:
                self._sock.close()
            except Exception:
                pass
            raise
        self.server_name = self.server_address[0]
        self.server_port = self.server_address[1]

    # ------------------------------------------------------------------ lifecycle
    def serve_forever(self, poll_interval=0.1):
        """Accept connections until :meth:`shutdown` is called."""
        while not self._shutdown.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._shutdown.is_set():
                    break
                continue
            except Exception:
                if self._shutdown.is_set():
                    break
                continue
            worker = threading.Thread(target=self._serve_client, args=(conn, addr),
                                      name='s4bridge-http-worker')
            worker.daemon = True
            try:
                worker.start()
            except Exception:
                log.exception('could not start HTTP worker thread')
                try:
                    conn.close()
                except Exception:
                    pass

    def shutdown(self):
        self._shutdown.set()

    def server_close(self):
        if self._closed:
            return
        self._closed = True
        self._shutdown.set()
        try:
            self._sock.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ connection
    def _serve_client(self, conn, addr):
        try:
            try:
                conn.settimeout(self.request_timeout)
            except Exception:
                pass
            self._handle_connection(conn, addr)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            log.exception('unhandled error on connection from %s', addr)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _read_request(self, conn):
        """Read request line + headers + body. Returns ``None`` when the peer sent nothing."""
        data = b''
        while b'\r\n\r\n' not in data:
            chunk = conn.recv(4096)
            if not chunk:
                if not data:
                    return None
                break
            data += chunk
            if len(data) > self.max_header_bytes and b'\r\n\r\n' not in data:
                raise BridgeError(ErrorCode.BAD_REQUEST, 'request headers too large', 400)
        head, _sep, rest = data.partition(b'\r\n\r\n')
        lines = head.decode('iso-8859-1', 'replace').split('\r\n')
        request_line = lines[0].strip() if lines else ''
        parts = request_line.split(' ')
        if len(parts) < 2:
            raise BridgeError(ErrorCode.BAD_REQUEST, 'malformed request line', 400)
        method = parts[0].upper()
        target = parts[1]
        headers = {}
        for line in lines[1:]:
            if ':' in line:
                key, value = line.split(':', 1)
                headers[key.strip().lower()] = value.strip()
        raw_len = headers.get('content-length')
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            raise BridgeError(ErrorCode.BAD_REQUEST, 'invalid Content-Length header', 400)
        if length < 0:
            raise BridgeError(ErrorCode.BAD_REQUEST, 'invalid Content-Length header', 400)
        if length > self.bridge.config.max_body_bytes:
            self._drain(conn, rest, length)
            raise BridgeError(ErrorCode.PAYLOAD_TOO_LARGE,
                              'request body too large (max %d bytes)' % self.bridge.config.max_body_bytes, 413)
        body = rest
        while len(body) < length:
            chunk = conn.recv(min(65536, length - len(body)))
            if not chunk:
                break
            body += chunk
        return method, target, headers, body[:length]

    def _drain(self, conn, already, length, cap=8 * 1024 * 1024):
        """Read and discard the rest of an oversized body so the client can read our 413."""
        remaining = min(int(length), cap) - len(already)
        while remaining > 0:
            try:
                chunk = conn.recv(min(65536, remaining))
            except Exception:
                break
            if not chunk:
                break
            remaining -= len(chunk)

    def _handle_connection(self, conn, addr):
        bridge = self.bridge
        try:
            try:
                request = self._read_request(conn)
            except BridgeError as exc:
                self._send(conn, exc.http_status, error(exc.code, exc.message, exc.details))
                return
            if request is None:
                return
            method, target, headers, raw_body = request
            path, _sep, query = target.partition('?')
            path = path or '/'
            if len(path) > 1:
                path = path.rstrip('/') or '/'
            try:
                if bridge.config.token:
                    supplied = headers.get('authorization', '').strip()
                    if supplied != 'Bearer ' + bridge.config.token:
                        raise BridgeError(ErrorCode.UNAUTHORIZED, 'missing or invalid bearer token', 401)
                route, params, allowed = resolve(method, path)
                if route is None:
                    if allowed:
                        raise BridgeError(ErrorCode.METHOD_NOT_ALLOWED,
                                          'method %s is not allowed for %s' % (method, path), 405,
                                          {'allow': allowed})
                    raise BridgeError(ErrorCode.NOT_FOUND, 'no such endpoint: %s %s' % (method, path), 404)
                body = {}
                if method == 'POST' and len(raw_body) > 0:
                    try:
                        payload = json.loads(raw_body.decode('utf-8'))
                    except Exception:
                        raise BridgeError(ErrorCode.BAD_REQUEST, 'request body must be valid JSON', 400)
                    if not isinstance(payload, dict):
                        raise BridgeError(ErrorCode.BAD_REQUEST, 'request body must be a JSON object', 400)
                    body = payload
                merged = _parse_query(query)
                if params:
                    for key, value in params.items():
                        merged[key] = _unquote(value)
                data = bridge.handle(route.name, merged, body)
                self._send(conn, 200, ok(to_jsonable(data)))
            except BridgeError as exc:
                self._send(conn, exc.http_status, error(exc.code, exc.message, exc.details))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as exc:
                log.exception('unhandled error while serving %s %s', method, target)
                try:
                    self._send(conn, 500, error(ErrorCode.INTERNAL_ERROR, '%s: %s' % (type(exc).__name__, exc)))
                except Exception:
                    pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send(self, conn, status, payload):
        try:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode('utf-8')
        except Exception:
            body = json.dumps(error(ErrorCode.INTERNAL_ERROR, 'response is not JSON serializable')).encode('utf-8')
            status = 500
        reason = _REASONS.get(status, 'Error')
        head = ('HTTP/1.1 %d %s\r\n'
                'Content-Type: application/json; charset=utf-8\r\n'
                'Content-Length: %d\r\n'
                'Server: s4bridge/%s\r\n'
                'Connection: close\r\n\r\n') % (status, reason, len(body), VERSION)
        try:
            conn.sendall(head.encode('ascii') + body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
