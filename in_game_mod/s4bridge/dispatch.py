"""Main-thread command dispatcher.

The HTTP server runs on a background thread. It must never touch the game's
API directly, so every request is turned into a :class:`Command`, pushed onto a
thread-safe queue, and executed later by :meth:`Dispatcher.pump` which is only
ever called from the game's main thread (via the alarm installed in bridge.py).

The HTTP thread blocks on ``Command.event`` with a timeout; the pump fills in
``result`` / ``error`` and sets the event.
"""

import itertools
import queue
import threading
import time

from .protocol import ErrorCode


class BridgeError(Exception):
    """An error with an HTTP status and a stable machine-readable code."""

    def __init__(self, code, message, http_status=500, details=None):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details


class Command(object):
    __slots__ = ('id', 'op', 'payload', 'event', 'result', 'error', 'created_at')

    def __init__(self, cmd_id, op, payload):
        self.id = cmd_id
        self.op = op
        self.payload = payload
        self.event = threading.Event()
        self.result = None
        self.error = None
        self.created_at = time.time()


class Dispatcher(object):
    def __init__(self, executor, max_queue=256):
        """*executor* is ``callable(op, payload) -> result`` and runs on the pump thread."""
        self._executor = executor
        self._queue = queue.Queue(maxsize=max_queue)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._stats = {'submitted': 0, 'completed': 0, 'failed': 0, 'timeouts': 0, 'rejected': 0}
        self._running = False

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self._running = True

    def stop(self):
        self._running = False
        self._fail_pending()

    def _fail_pending(self):
        while True:
            try:
                cmd = self._queue.get_nowait()
            except queue.Empty:
                break
            cmd.error = BridgeError(ErrorCode.UNAVAILABLE, 'bridge is shutting down', 503)
            cmd.event.set()

    # -- called from HTTP threads -----------------------------------------
    def submit(self, op, payload=None, timeout=8.0):
        if not self._running:
            raise BridgeError(ErrorCode.UNAVAILABLE, 'bridge is not running', 503)
        cmd = Command(next(self._ids), op, payload or {})
        try:
            self._queue.put_nowait(cmd)
        except queue.Full:
            with self._lock:
                self._stats['rejected'] += 1
            raise BridgeError(ErrorCode.QUEUE_FULL, 'command queue is full, retry shortly', 503)
        with self._lock:
            self._stats['submitted'] += 1
        if not cmd.event.wait(timeout):
            with self._lock:
                self._stats['timeouts'] += 1
            raise BridgeError(
                ErrorCode.TIMEOUT,
                'the game did not answer within %.2fs (paused, loading, or the main-loop alarm is not ticking)' % timeout,
                504,
            )
        if cmd.error is not None:
            raise cmd.error
        return cmd.result

    # -- called from the game's main thread only ---------------------------
    def pump(self, budget=16):
        """Execute at most *budget* queued commands. Returns how many ran."""
        processed = 0
        while processed < budget:
            try:
                cmd = self._queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                cmd.result = self._executor(cmd.op, cmd.payload)
            except BridgeError as exc:
                cmd.error = exc
            except Exception as exc:  # never let a bad command kill the pump
                cmd.error = BridgeError(ErrorCode.INTERNAL_ERROR, '%s: %s' % (type(exc).__name__, exc), 500)
            finally:
                with self._lock:
                    if cmd.error is None:
                        self._stats['completed'] += 1
                    else:
                        self._stats['failed'] += 1
                cmd.event.set()
        return processed

    # -- introspection -----------------------------------------------------
    def depth(self):
        return self._queue.qsize()

    def stats(self):
        with self._lock:
            return dict(self._stats)
