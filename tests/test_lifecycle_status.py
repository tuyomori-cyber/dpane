import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import lifecycle_transaction as tx

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'tests/experiments/lifecycle_status.py'


class LifecycleStatusTests(unittest.TestCase):
    def test_pending_is_reported_without_modifying_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / 'lock'
            record = base / tx.RECORD
            record.write_text(json.dumps({'schema': 1, 'state': 'pending', 'directory': 'lock'}))
            record.chmod(0o600)
            before = (record.read_bytes(), record.stat().st_mtime_ns, set(base.iterdir()))
            result = subprocess.run([sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'], 'pending')
            self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns, set(base.iterdir())), before)

    def test_missing_parent_does_not_create_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'missing' / 'lock'
            result = subprocess.run([sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(directory.parent.exists())

    def test_status_does_not_acquire_exclusive_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'lock'
            tx.initialize(directory)
            fd = tx.acquire(directory)
            try:
                result = subprocess.run([sys.executable, str(SCRIPT), str(directory)], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'committed-unverified')
            finally:
                os.close(fd)


if __name__ == '__main__':
    unittest.main()
