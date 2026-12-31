#!/usr/bin/env python3
"""Phase 8 tests: in-game Python shell (POST /exec + external/s4shell.py).

Run:
    python tests/test_phase8.py -v
    python -m unittest discover -s tests -v
"""

import contextlib
import io
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for sub in ('in_game_mod', 'mock', 'scripts', 'external', 'tests', 'mcp_server'):
    path = os.path.join(ROOT, sub)
    if path not in sys.path:
        sys.path.insert(0, path)

import s4shell  # noqa: E402
import test_phase1 as p1  # noqa: E402
from s4cli import Client  # noqa: E402
from s4bridge.shell import MAX_TEXT, PythonShell  # noqa: E402

http = p1.http


class ShellUnitCase(unittest.TestCase):
    def setUp(self):
        self.shell = PythonShell(adapter=object())

    def test_expression_result_and_stdout(self):
        res = self.shell.execute('40 + 2')
        self.assertTrue(res['ok'])
        self.assertEqual(res['result'], '42')
        self.assertEqual(res['stdout'], '')
        self.assertIsNone(res['error'])
        self.assertIn('duration_ms', res)

        res = self.shell.execute('print("hi")')
        self.assertTrue(res['ok'])
        self.assertIsNone(res['result'])
        self.assertEqual(res['stdout'], 'hi\n')

    def test_namespace_persists_and_reset_clears_it(self):
        self.assertTrue(self.shell.execute('x = 10')['ok'])
        self.assertEqual(self.shell.execute('x * 2')['result'], '20')
        res = self.shell.execute('x', reset=True)
        self.assertFalse(res['ok'])
        self.assertIn('NameError', res['error'])
        # the shell keeps working after an error
        self.assertEqual(self.shell.execute('x = 5\nx + 1')['result'], None)
        self.assertEqual(self.shell.execute('x')['result'], '5')

    def test_syntax_error_and_system_exit_are_reported_not_raised(self):
        res = self.shell.execute('def broken(:')
        self.assertFalse(res['ok'])
        self.assertIn('SyntaxError', res['error'])
        res = self.shell.execute('raise SystemExit(3)')
        self.assertFalse(res['ok'])
        self.assertIn('SystemExit', res['error'])
        self.assertEqual(self.shell.execute('1 + 1')['result'], '2')

    def test_stderr_is_captured_and_stdout_is_restored(self):
        original = sys.stdout
        res = self.shell.execute('import sys; print("oops", file=sys.stderr)')
        self.assertTrue(res['ok'])
        self.assertEqual(res['stderr'], 'oops\n')
        self.assertIs(sys.stdout, original)

    def test_output_is_truncated(self):
        res = self.shell.execute('print("a" * %d)' % (MAX_TEXT + 500))
        self.assertTrue(res['ok'])
        self.assertTrue(res['stdout'].endswith('[truncated]'))
        self.assertLess(len(res['stdout']), MAX_TEXT + 100)

    def test_preloaded_names(self):
        self.assertEqual(self.shell.execute('adapter is not None')['result'], 'True')
        self.assertEqual(self.shell.execute('shell is not None')['result'], 'True')
        self.assertIn('adapter', self.shell.namespace)


class TestExecEndpoint(p1.BridgeCase):
    def test_exec_runs_and_returns_result(self):
        status, payload = http('POST', self.base + '/exec', {'code': '1 + 2'})
        self.assertEqual(status, 200)
        self.assertTrue(payload['ok'])
        data = payload['data']
        self.assertTrue(data['ok'])
        self.assertEqual(data['result'], '3')
        self.assertEqual(data['stdout'], '')
        self.assertIsNone(data['error'])

    def test_namespace_persists_between_requests(self):
        http('POST', self.base + '/exec', {'code': 'v = 7'})
        status, payload = http('POST', self.base + '/exec', {'code': 'v * 6'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['result'], '42')
        status, payload = http('POST', self.base + '/exec', {'code': 'v', 'reset': True})
        self.assertEqual(status, 200)
        self.assertFalse(payload['data']['ok'])
        self.assertIn('NameError', payload['data']['error'])

    def test_stdout_and_errors(self):
        status, payload = http('POST', self.base + '/exec', {'code': 'print("hello")'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['stdout'], 'hello\n')
        status, payload = http('POST', self.base + '/exec', {'code': '1/0'})
        self.assertEqual(status, 200)
        self.assertFalse(payload['data']['ok'])
        self.assertIn('ZeroDivisionError', payload['data']['error'])
        # the bridge keeps serving after a failing snippet
        status, payload = http('POST', self.base + '/exec', {'code': '2 + 2'})
        self.assertEqual(payload['data']['result'], '4')

    def test_bad_request(self):
        for body in ({}, {'code': '   '}, {'code': 123}):
            status, payload = http('POST', self.base + '/exec', body)
            self.assertEqual(status, 400, msg=str(body))
            self.assertEqual(payload['error']['code'], 'bad_request')

    def test_index_lists_exec(self):
        status, payload = http('GET', self.base + '/')
        self.assertEqual(status, 200)
        self.assertIn('/exec', [e['path'] for e in payload['data']['endpoints']])

    def test_s4shell_cli_against_bridge(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = s4shell.main(['--url', self.base, '--json', '6 * 7'])
        self.assertEqual(code, 0)
        self.assertIn('"result": "42"', out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = s4shell.main(['--url', self.base, '1 + 2'])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().strip(), '3')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = s4shell.main(['--url', self.base, '1/0'])
        self.assertEqual(code, 1)
        self.assertIn('ZeroDivisionError', err.getvalue())

    def test_client_roundtrip(self):
        client = Client(self.base, timeout=5.0)
        status, payload = client.request('POST', '/exec', body={'code': '"ok"'})
        self.assertEqual(status, 200)
        self.assertEqual(payload['data']['result'], "'ok'")


if __name__ == '__main__':
    unittest.main()
