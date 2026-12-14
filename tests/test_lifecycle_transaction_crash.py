"""Process-interruption checks; they do not simulate power loss."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import lifecycle_transaction as tx

CRASH = r'''
import os, sys
import lifecycle_transaction as tx
phase, directory = sys.argv[1:]
create = tx._create
initialize = tx.lifecycle_lock.initialize
replace = tx.os.replace

def hooked_create(fd, name, content):
    create(fd, name, content)
    if (phase == 'pending' and name == tx.RECORD) or (phase == 'staged' and name == tx.STAGED):
        os._exit(70)

def hooked_initialize(path):
    identity = initialize(path)
    if phase == 'lock':
        os._exit(70)
    return identity

def hooked_replace(*args, **kwargs):
    replace(*args, **kwargs)
    if phase == 'replace':
        os._exit(70)

tx._create = hooked_create
tx.lifecycle_lock.initialize = hooked_initialize
tx.os.replace = hooked_replace
tx.initialize(directory)
'''


class TransactionCrashTests(unittest.TestCase):
    def test_interruption_boundaries(self):
        for phase in ('pending', 'lock', 'staged', 'replace'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                directory = base / 'lifecycle'
                child = subprocess.run([sys.executable, '-c', CRASH, phase, str(directory)],
                                       capture_output=True, text=True, timeout=10)
                self.assertEqual(child.returncode, 70, child.stderr)
                record = json.loads((base / tx.RECORD).read_text())
                self.assertEqual(record['state'], 'committed' if phase == 'replace' else 'pending')
                if phase == 'replace':
                    # Process crash only: committed is visible, but directory fsync
                    # has not run and durability after power loss is not established.
                    fd = tx.acquire(directory)
                    os.close(fd)
                else:
                    with self.assertRaises(tx.TransactionError):
                        tx.acquire(directory)
                with self.assertRaises(tx.TransactionError):
                    tx.initialize(directory)


if __name__ == '__main__':
    unittest.main()
