#!/usr/bin/env python3
"""Package ``in_game_mod/s4bridge`` into ``dist/s4bridge.ts4script``.

The archive is a plain zip whose root contains the ``s4bridge/`` package, which
is the layout The Sims 4 expects for ``<name>.ts4script`` (the game puts the
archive on ``sys.path`` and imports the package named after the file).

Source ``.py`` files are shipped as-is: the game's embedded interpreter is
Python 3.7, so byte-compiling with the host interpreter (usually 3.8+) would
produce incompatible ``.pyc`` files. A syntax gate using ``ast`` with
``feature_version=(3, 7)`` catches accidental use of newer syntax.

Usage:
    python scripts/build_mod.py                     # build only
    python scripts/build_mod.py --install           # build + copy to Mods
    python scripts/build_mod.py --install --mods-dir "E:\\Electronic Arts\\The Sims 4\\Mods"
"""

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_PKG = os.path.join(ROOT, 'in_game_mod', 's4bridge')
DIST_DIR = os.path.join(ROOT, 'dist')
ARCHIVE_NAME = 's4bridge.ts4script'
PKG_NAME = 's4bridge'


def iter_sources(pkg_dir=SRC_PKG):
    """Return sorted absolute paths of every .py file in the package."""
    paths = []
    for dirpath, dirnames, filenames in os.walk(pkg_dir):
        dirnames[:] = sorted(d for d in dirnames if d != '__pycache__')
        for filename in sorted(filenames):
            if filename.endswith('.py'):
                paths.append(os.path.join(dirpath, filename))
    return paths


def read_version(pkg_dir=SRC_PKG):
    path = os.path.join(pkg_dir, 'protocol.py')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            text = fh.read()
        m = re.search(r"VERSION\s*=\s*'([^']+)'", text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return '0.0.0'


def check_py37(pkg_dir=SRC_PKG):
    """Return a list of ``(relative_path, message)`` for syntax newer than 3.7."""
    problems = []
    for path in iter_sources(pkg_dir):
        rel = os.path.relpath(path, pkg_dir).replace(os.sep, '/')
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                source = fh.read()
        except Exception as exc:
            problems.append((rel, 'cannot read: %s' % exc))
            continue
        try:
            ast.parse(source, filename=rel, feature_version=(3, 7))
        except SyntaxError as exc:
            problems.append((rel, 'line %s: %s' % (exc.lineno, exc.msg)))
        except Exception as exc:  # pragma: no cover
            problems.append((rel, 'parse failed: %s' % exc))
    return problems


def find_py37(explicit=None):
    """Return the path of a Python 3.7 interpreter used to produce .pyc files.

    Search order: *explicit*, ``S4BRIDGE_PY37``, ``.toolchain/py37/python.exe``
    (the embeddable 3.7.9 distribution), then ``py -3.7`` / ``python3.7``.
    """
    candidates = [explicit, os.environ.get('S4BRIDGE_PY37'),
                  os.path.join(ROOT, '.toolchain', 'py37', 'python.exe')]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    for command in (['py', '-3.7'], ['python3.7']):
        try:
            proc = subprocess.run(command + ['-c', 'import sys;print(sys.executable)'],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        except Exception:
            continue
        if proc.returncode == 0:
            path = proc.stdout.decode('utf-8', 'replace').strip()
            if path and os.path.isfile(path):
                return path
    return None


def compile_bytecode(py37, src_pkg=SRC_PKG, out_pkg=None):
    """Compile *src_pkg* to legacy-layout .pyc files with *py37*.

    Returns the directory holding ``<module>.pyc`` files.
    """
    if out_pkg is None:
        out_pkg = os.path.join(ROOT, 'build', 'pyc', PKG_NAME)
    if os.path.isdir(out_pkg):
        shutil.rmtree(out_pkg)
    os.makedirs(out_pkg)
    helper = os.path.join(ROOT, 'scripts', 'compile37.py')
    proc = subprocess.run([py37, helper, src_pkg, out_pkg],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = proc.stdout.decode('utf-8', 'replace')
    if proc.returncode != 0:
        raise SystemExit('Python 3.7 bytecode compilation failed:\n' + output)
    return out_pkg


def build(out_dir=DIST_DIR, run_check=True):
    """Build the archive. Returns a dict describing the build."""
    if run_check:
        problems = check_py37()
        if problems:
            lines = ['%s: %s' % (rel, msg) for rel, msg in problems]
            raise SystemExit('Python 3.7 syntax check failed:\n  ' + '\n  '.join(lines))
    if not os.path.isdir(SRC_PKG):
        raise SystemExit('package directory not found: %s' % SRC_PKG)
    os.makedirs(out_dir, exist_ok=True)
    archive_path = os.path.join(out_dir, ARCHIVE_NAME)
    py37 = find_py37()
    pyc_dir = compile_bytecode(py37) if py37 else None
    if not py37:
        sys.stderr.write('warning: Python 3.7 toolchain not found; shipping .py sources only '
                         '(the game may not load them)\n')
    files = []
    with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path in iter_sources():
            rel = os.path.relpath(path, os.path.join(ROOT, 'in_game_mod')).replace(os.sep, '/')
            zf.write(path, rel)
            files.append(rel)
        if pyc_dir:
            # The game's script loader imports compiled modules; ship the 3.7
            # bytecode next to the sources so zipimport prefers it.
            for name in sorted(os.listdir(pyc_dir)):
                if not name.endswith('.pyc'):
                    continue
                zf.write(os.path.join(pyc_dir, name), PKG_NAME + '/' + name)
                files.append(PKG_NAME + '/' + name)
    with open(archive_path, 'rb') as fh:
        data = fh.read()
    info = {
        'name': ARCHIVE_NAME,
        'package': PKG_NAME,
        'version': read_version(),
        'built_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'size_bytes': len(data),
        'sha256': hashlib.sha256(data).hexdigest(),
        'files': files,
        'python_target': '3.7',
        'bytecode': bool(pyc_dir),
        'py37': py37,
    }
    info_path = os.path.join(out_dir, 'build_info.json')
    with open(info_path, 'w', encoding='utf-8') as fh:
        json.dump(info, fh, ensure_ascii=False, indent=2)
    return {'archive': archive_path, 'info': info, 'info_path': info_path}


def candidate_mods_dirs():
    """Likely Mods folders, most specific first."""
    candidates = []
    env_dir = os.environ.get('S4BRIDGE_MODS_DIR')
    if env_dir:
        candidates.append(env_dir)
    home = os.path.expanduser('~')
    candidates.append(os.path.join(home, 'Documents', 'Electronic Arts', 'The Sims 4', 'Mods'))
    for drive in ('E:', 'D:', 'F:', 'C:'):
        candidates.append(os.path.join(drive + os.sep, 'Electronic Arts', 'The Sims 4', 'Mods'))
    return candidates


def detect_mods_dir():
    """Pick the existing Mods folder whose game version file is the newest."""
    best = None
    best_mtime = -1.0
    for path in candidate_mods_dirs():
        if not os.path.isdir(path):
            continue
        version_file = os.path.join(os.path.dirname(path), 'GameVersion.txt')
        try:
            mtime = os.path.getmtime(version_file) if os.path.isfile(version_file) else os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        if mtime > best_mtime:
            best = path
            best_mtime = mtime
    return best


def install(archive_path, mods_dir):
    """Copy the archive into *mods_dir*, replacing a previous build."""
    if not os.path.isdir(mods_dir):
        raise SystemExit('Mods folder does not exist: %s' % mods_dir)
    target = os.path.join(mods_dir, ARCHIVE_NAME)
    shutil.copy2(archive_path, target)
    # remove leftover bytecode from earlier experiments so the new source is used
    cache_dir = os.path.join(mods_dir, '__pycache__')
    if os.path.isdir(cache_dir):
        for name in os.listdir(cache_dir):
            if name.startswith(PKG_NAME + '.') or name.startswith(PKG_NAME + os.sep):
                try:
                    os.remove(os.path.join(cache_dir, name))
                except OSError:
                    pass
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build s4bridge.ts4script')
    parser.add_argument('--out', default=DIST_DIR, help='output directory (default: dist/)')
    parser.add_argument('--install', action='store_true', help='copy the archive into the Sims 4 Mods folder')
    parser.add_argument('--mods-dir', default=None, help='explicit Mods folder (overrides auto-detection)')
    parser.add_argument('--skip-check', action='store_true', help='skip the Python 3.7 syntax gate')
    args = parser.parse_args(argv)

    result = build(out_dir=args.out, run_check=not args.skip_check)
    info = result['info']
    print('built  %s  (version %s, %d files, %d bytes)' % (
        result['archive'], info['version'], len(info['files']), info['size_bytes']))
    print('sha256 %s' % info['sha256'])
    print('manifest %s' % result['info_path'])

    if args.install:
        mods_dir = args.mods_dir or detect_mods_dir()
        if not mods_dir:
            print('could not detect a Mods folder; pass --mods-dir', file=sys.stderr)
            return 2
        target = install(result['archive'], mods_dir)
        print('installed -> %s' % target)
    return 0


if __name__ == '__main__':
    sys.exit(main())
