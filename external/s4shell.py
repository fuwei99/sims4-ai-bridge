#!/usr/bin/env python3
"""s4shell - run Python inside the running game through s4bridge's /exec.

The snippet executes on the game's main thread inside the already-loaded
s4bridge mod, so new probes do not need a game restart. The namespace persists
between calls (define helpers once, reuse them); use ``--reset`` / ``:reset``
to start from a clean one.

Configuration (flags win over environment variables):
    --url   / S4BRIDGE_URL    default http://127.0.0.1:8765
    --token / S4BRIDGE_TOKEN  bearer token (only needed when the bridge sets one)
    --timeout                 HTTP timeout in seconds (default 30)

Examples:
    s4shell.py "1 + 2"
    s4shell.py "import services; print(services.active_sim_info())"
    s4shell.py "adapter.list_sims()[0]['name']"
    s4shell.py -f probe.py
    echo "40 + 2" | s4shell.py -
    s4shell.py                        # interactive REPL
    s4shell.py --reset "x = 1"

Preloaded names in the shell namespace: ``adapter`` (LiveGameAdapter),
``services``, ``sims4``, ``commands`` (sims4.commands), ``shell``.

Exit codes: 0 ok, 1 the snippet raised / bridge answered ok=false,
2 usage or connection error.
"""

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from s4cli import CliError, Client, DEFAULT_URL  # noqa: E402

REPL_HELP = """:help            show this help
:reset           clear the game-side namespace (variables/functions)
:quit / :exit    leave s4shell
blank line       submit a multi-line block (def/if/for ...)
"""


def _emit_run(data, raw=False):
    """Print one /exec result (or the raw envelope)."""
    if raw:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    out = data.get('stdout') or ''
    if out:
        sys.stdout.write(out if out.endswith('\n') else out + '\n')
    err = data.get('stderr') or ''
    if err:
        sys.stderr.write(err if err.endswith('\n') else err + '\n')
    if data.get('result') is not None:
        print(data['result'])
    if data.get('error'):
        text = data['error']
        sys.stderr.write(text if text.endswith('\n') else text + '\n')


def run_code(client, code, reset=False, raw=False):
    """POST *code* to /exec and print the outcome. Returns the data dict."""
    status, payload = client.request('POST', '/exec', body={'code': code, 'reset': bool(reset)})
    if status != 200 or not payload.get('ok'):
        if raw:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        err = payload.get('error')
        if isinstance(err, dict):
            message = err.get('message') or err.get('code') or str(err)
        else:
            message = str(err or ('HTTP %s' % status))
        raise CliError('bridge error (HTTP %s): %s' % (status, message))
    data = payload.get('data') or {}
    _emit_run(data, raw=raw)
    return data


def _incomplete(text):
    """True when *text* is a valid prefix that needs more lines (def/if/for...)."""
    try:
        compile(text, '<s4shell>', 'exec')
    except SyntaxError as exc:
        msg = str(exc).lower()
        for marker in ('unexpected eof', 'was never closed', 'expected an indented block',
                       'unindent', 'incomplete input'):
            if marker in msg:
                return True
        return False
    except Exception:
        return False
    return False


def _submit(client, code, reset, raw):
    """Run one block; returns True when it succeeded."""
    try:
        data = run_code(client, code, reset=reset, raw=raw)
    except CliError as exc:
        sys.stderr.write('%s\n' % exc)
        return False
    return bool(data.get('ok'))


def repl(client, reset=False, raw=False):
    print('s4shell - Python inside The Sims 4 via s4bridge /exec. '
          ':help for commands, :quit to exit.')
    buffer = []
    pending_reset = bool(reset)
    while True:
        try:
            prompt = '... ' if buffer else '>>> '
            line = input(prompt)
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            buffer = []
            continue
        stripped = line.strip()
        if not buffer:
            if stripped in (':quit', ':exit', ':q'):
                break
            if stripped == ':help':
                print(REPL_HELP, end='')
                continue
            if stripped == ':reset':
                try:
                    run_code(client, 'pass', reset=True, raw=raw)
                except CliError as exc:
                    sys.stderr.write('%s\n' % exc)
                else:
                    print('namespace reset')
                continue
            if not stripped:
                continue
        if not stripped and buffer:
            code = '\n'.join(buffer)
            buffer = []
            _submit(client, code, pending_reset, raw)
            pending_reset = False
            continue
        buffer.append(line)
        candidate = '\n'.join(buffer)
        if not _incomplete(candidate):
            buffer = []
            _submit(client, candidate, pending_reset, raw)
            pending_reset = False


def _read_file(path):
    with open(path, 'r', encoding='utf-8') as fh:
        return fh.read()


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='s4shell',
        description='Run Python inside the running game through the s4bridge /exec endpoint.')
    parser.add_argument('code', nargs='*',
                        help='Python source to run; "-" reads from stdin; omit for a REPL')
    parser.add_argument('-f', '--file', dest='file', default=None,
                        help='read the Python source from a file')
    parser.add_argument('-u', '--url', default=os.environ.get('S4BRIDGE_URL', DEFAULT_URL),
                        help='bridge base URL (default %s)' % DEFAULT_URL)
    parser.add_argument('--token', default=os.environ.get('S4BRIDGE_TOKEN', ''),
                        help='bearer token (only when the bridge sets one)')
    parser.add_argument('--timeout', type=float, default=30.0,
                        help='HTTP timeout in seconds (default 30)')
    parser.add_argument('--reset', action='store_true',
                        help='clear the game-side namespace before running')
    parser.add_argument('--json', dest='raw', action='store_true',
                        help='print the raw bridge envelope instead of formatted output')
    args = parser.parse_args(argv)

    client = Client(args.url, token=args.token, timeout=args.timeout)
    try:
        if args.file is not None:
            code = _read_file(args.file)
            data = run_code(client, code, reset=args.reset, raw=args.raw)
            return 0 if data.get('ok') else 1
        if args.code:
            if args.code == ['-']:
                code = sys.stdin.read()
                data = run_code(client, code, reset=args.reset, raw=args.raw)
                return 0 if data.get('ok') else 1
            code = ' '.join(args.code)
            data = run_code(client, code, reset=args.reset, raw=args.raw)
            return 0 if data.get('ok') else 1
        if not sys.stdin.isatty():
            code = sys.stdin.read()
            if code.strip():
                data = run_code(client, code, reset=args.reset, raw=args.raw)
                return 0 if data.get('ok') else 1
        repl(client, reset=args.reset, raw=args.raw)
        return 0
    except CliError as exc:
        sys.stderr.write('%s\n' % exc)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
