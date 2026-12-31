"""In-game Python shell behind ``POST /exec``.

Runs Python source on the game's main thread inside the bridge's tick pump,
capturing stdout/stderr and returning a JSON-safe summary. The namespace
persists between calls so helpers can be defined once and reused; send
``reset: true`` (or ``:reset`` in ``external/s4shell.py``) to start fresh.

Only the embedded Python 3.7 standard library is used here. Snippets run
synchronously on the main thread and block the simulation while they execute;
there is no safe way to interrupt them, so keep them short.
"""

import io
import sys
import time
import traceback

MAX_TEXT = 20000
_TRUNCATED = '\n...[truncated]'


def _clip(text):
    if text is None:
        return None
    text = str(text)
    if len(text) <= MAX_TEXT:
        return text
    return text[:MAX_TEXT] + _TRUNCATED


def _safe_repr(value):
    try:
        return repr(value)
    except Exception as exc:
        try:
            return '<unreprable %s: %s>' % (type(value).__name__, exc)
        except Exception:
            return '<unreprable>'


class PythonShell(object):
    """Persistent, main-thread Python execution context for the game."""

    def __init__(self, adapter=None):
        self.adapter = adapter
        self.namespace = {}
        self.executions = 0
        self._reset_namespace()

    def _reset_namespace(self):
        ns = {
            '__name__': '__s4shell__',
            '__doc__': 's4bridge in-game Python shell namespace (persistent).',
            'shell': self,
        }
        if self.adapter is not None:
            ns['adapter'] = self.adapter
        for name in ('services', 'sims4'):
            try:
                ns[name] = __import__(name)
            except Exception:
                pass
        try:
            import sims4.commands as commands_mod
            ns['commands'] = commands_mod
        except Exception:
            pass
        self.namespace = ns

    def reset(self):
        self._reset_namespace()

    def execute(self, code, reset=False):
        """Compile and run *code*; errors in the snippet are reported, not raised."""
        if reset or not self.namespace:
            self._reset_namespace()
        text = code if isinstance(code, str) else ('' if code is None else str(code))
        started = time.time()
        out = io.StringIO()
        err = io.StringIO()
        old_out, old_err = sys.stdout, sys.stderr
        result = None
        has_result = False
        error = None
        try:
            sys.stdout, sys.stderr = out, err
            mode = 'eval'
            try:
                compiled = compile(text, '<s4shell>', 'eval')
            except SyntaxError:
                mode = 'exec'
                compiled = compile(text, '<s4shell>', 'exec')
            if mode == 'eval':
                result = eval(compiled, self.namespace)
                # Like a REPL: do not report None for statements such as print().
                if result is not None:
                    has_result = True
            else:
                exec(compiled, self.namespace)
        except BaseException as exc:
            error = traceback.format_exc()
            if not error or error.strip() == 'NoneType: None':
                error = '%s: %s' % (type(exc).__name__, exc)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        self.executions += 1
        duration_ms = round((time.time() - started) * 1000.0, 2)
        return {
            'ok': error is None,
            'result': _clip(_safe_repr(result)) if has_result else None,
            'stdout': _clip(out.getvalue()),
            'stderr': _clip(err.getvalue()),
            'error': _clip(error),
            'duration_ms': duration_ms,
        }
