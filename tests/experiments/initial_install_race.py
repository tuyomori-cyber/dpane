#!/usr/bin/python3
"""Probe only: simultaneous creation of an explicitly supplied common anchor."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CHILD = r'''
import os, sys
from pathlib import Path
anchor = Path(sys.argv[1])
sys.stdin.readline()
try:
    anchor.mkdir(mode=0o700)
except FileExistsError:
    print('occupied', flush=True)
else:
    print('created', flush=True)
'''


def main():
    with tempfile.TemporaryDirectory(prefix='dpane-anchor-') as tmp:
        anchor = Path(tmp) / 'common-anchor'
        children = []
        try:
            for index in range(2):
                env = dict(os.environ, XDG_STATE_HOME=str(Path(tmp) / f'state-{index}'))
                children.append(subprocess.Popen([sys.executable, '-c', CHILD, str(anchor)],
                                                 env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE, text=True))
            for child in children:
                child.stdin.write('\n')
                child.stdin.flush()
            results = []
            for child in children:
                out, err = child.communicate(timeout=5)
                if child.returncode:
                    raise RuntimeError(err)
                results.append(out.strip())
            if sorted(results) != ['created', 'occupied']:
                raise RuntimeError(f'unexpected result: {results}')
            print('PASS: one creation and one collision with distinct XDG_STATE_HOME values')
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()


if __name__ == '__main__':
    main()
