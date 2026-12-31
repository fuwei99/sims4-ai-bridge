"""Compile the in-game package to .pyc with the running interpreter (Python 3.7).

Usage: python compile37.py <src_pkg_dir> <out_pkg_dir>

Writes legacy-layout .pyc files (``out_pkg_dir/module.pyc``) so the game's
zipimport finds them at the package root, matching the layout produced by the
Sims 4 toolchain used by the reference projects.
"""

import os
import py_compile
import sys


def main(src, out):
    count = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d != '__pycache__')
        rel = os.path.relpath(root, src)
        dest_dir = out if rel == '.' else os.path.join(out, rel)
        if not os.path.isdir(dest_dir):
            os.makedirs(dest_dir)
        for name in sorted(files):
            if not name.endswith('.py'):
                continue
            src_file = os.path.join(root, name)
            dest_file = os.path.join(dest_dir, name[:-3] + '.pyc')
            py_compile.compile(src_file, cfile=dest_file, dfile=name, doraise=True, optimize=0)
            count += 1
    print('compiled %d files with Python %s' % (count, sys.version.split()[0]))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.stderr.write('usage: compile37.py <src_pkg_dir> <out_pkg_dir>\n')
        sys.exit(2)
    if sys.version_info[:2] != (3, 7):
        sys.stderr.write('warning: expected Python 3.7, got %s\n' % sys.version.split()[0])
    main(sys.argv[1], sys.argv[2])
