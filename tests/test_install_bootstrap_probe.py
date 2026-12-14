import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_transaction as tx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests/experiments'))
import install_anchor_probe as anchor
import install_bootstrap_probe as bootstrap


class BootstrapProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.state = self.home / 'custom state'
        self.state.mkdir(mode=0o700)
        self.directory = self.state / 'lifecycle'

    def test_restart_after_process_exit_reads_readiness(self):
        code = """import os, sys
sys.path.insert(0, sys.argv[1])
import install_bootstrap_probe as b
activity, lifecycle = b.begin(sys.argv[2], sys.argv[3])
b.publish_ready(sys.argv[2], sys.argv[3], activity, lifecycle)
os._exit(70)
"""
        result = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                 str(self.home), str(self.directory)], timeout=10)
        self.assertEqual(result.returncode, 70)
        fd = bootstrap.open_ready(self.home)
        os.close(fd)
        self.assertFalse((self.state / 'application').exists())

    def test_changed_anchor_after_lock_releases_descriptor(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
        finally:
            os.close(lifecycle)
            os.close(activity)
        real_acquire = tx.acquire
        def change(*args, **kwargs):
            fd = real_acquire(*args, **kwargs)
            ready = self.home / anchor.ANCHOR / 'bootstrap-ready.json'
            ready.rename(ready.with_name('old-ready'))
            ready.write_text('replacement')
            return fd
        with patch.object(tx, 'acquire', side_effect=change):
            with self.assertRaises(anchor.AnchorError):
                bootstrap.open_ready(self.home)
        fd = tx.acquire(self.directory, exclusive=True)
        os.close(fd)

    def test_publish_reacquires_unlocked_descriptors(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            fcntl.flock(activity, fcntl.LOCK_UN)
            fcntl.flock(lifecycle, fcntl.LOCK_UN)
            bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
            self.assertEqual(anchor.inspect_activity(self.home), 'busy')
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)
        finally:
            os.close(lifecycle)
            os.close(activity)

    def test_publish_refuses_when_another_holder_has_lifecycle_lock(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            fcntl.flock(lifecycle, fcntl.LOCK_UN)
            other = tx.acquire(self.directory, exclusive=True)
            try:
                with self.assertRaises(anchor.AnchorError):
                    bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
                self.assertFalse((self.home / anchor.ANCHOR / 'bootstrap-ready.json').exists())
            finally:
                os.close(other)
        finally:
            os.close(lifecycle)
            os.close(activity)

    def test_publish_refuses_record_with_wrong_identity(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            record = self.state / tx.RECORD
            value = json.loads(record.read_text())
            value['identity'][3] += 1
            record.write_text(json.dumps(value))
            with self.assertRaises(anchor.AnchorError):
                bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
            self.assertFalse((self.home / anchor.ANCHOR / 'bootstrap-ready.json').exists())
        finally:
            os.close(lifecycle)
            os.close(activity)

    def test_readiness_allows_restart_only_after_locks_release(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
            with self.assertRaises(anchor.AnchorError):
                bootstrap.open_ready(self.home)
        finally:
            os.close(lifecycle)
            os.close(activity)
        fd = bootstrap.open_ready(self.home)
        try:
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory, exclusive=True)
        finally:
            os.close(fd)
        self.assertEqual(anchor.inspect(self.home)['status'], 'pending-unverified')

    def test_missing_or_mismatched_ready_record_is_refused(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            with self.assertRaises(anchor.AnchorError):
                bootstrap.open_ready(self.home)
            bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
        finally:
            os.close(lifecycle)
            os.close(activity)
        ready = self.home / anchor.ANCHOR / 'bootstrap-ready.json'
        ready.write_text('{"schema":1,"status":"bootstrap-ready","target":"/unexpected"}')
        with self.assertRaises(anchor.AnchorError):
            bootstrap.open_ready(self.home)
        self.assertTrue(ready.exists())

    def test_preexisting_readiness_file_is_never_overwritten(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            ready = self.home / anchor.ANCHOR / 'bootstrap-ready.json'
            ready.write_text('foreign')
            with self.assertRaises(anchor.AnchorError):
                bootstrap.publish_ready(self.home, self.directory, activity, lifecycle)
            self.assertEqual(ready.read_text(), 'foreign')
        finally:
            os.close(lifecycle)
            os.close(activity)

    def test_first_install_keeps_both_locks_until_release(self):
        activity, lifecycle = bootstrap.begin(self.home, self.directory)
        try:
            self.assertEqual(anchor.inspect_activity(self.home), 'busy')
            self.assertEqual(anchor.inspect(self.home)['target'], str(self.directory))
            with self.assertRaises(anchor.AnchorError):
                bootstrap.begin(self.home, self.state / 'other')
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)
        finally:
            os.close(lifecycle)
            os.close(activity)
        self.assertEqual(anchor.inspect_activity(self.home), 'available')
        self.assertEqual(anchor.inspect(self.home)['status'], 'pending-unverified')
        with self.assertRaises(anchor.AnchorError):
            bootstrap.begin(self.home, self.directory)
        fd = tx.acquire(self.directory, exclusive=True)
        os.close(fd)

    def test_other_process_cannot_enter_during_handoff(self):
        code = """import sys
sys.path.insert(0, sys.argv[1])
import install_bootstrap_probe as b
activity, lifecycle = b.begin(sys.argv[2], sys.argv[3])
print('ready', flush=True)
sys.stdin.readline()
"""
        child = subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                  str(self.home), str(self.directory)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            self.assertEqual(anchor.inspect_activity(self.home), 'busy')
            with self.assertRaises(anchor.AnchorError):
                bootstrap.begin(self.home, self.state / 'other')
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)
            child.kill()
            child.communicate(timeout=5)
            self.assertEqual(anchor.inspect_activity(self.home), 'available')
            self.assertEqual(anchor.inspect(self.home)['status'], 'pending-unverified')
            with self.assertRaises(anchor.AnchorError):
                bootstrap.begin(self.home, self.directory)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_failed_lifecycle_initialization_leaves_anchor_without_adoption(self):
        with patch.object(tx, 'initialize', side_effect=tx.TransactionError('failure')):
            with self.assertRaises(tx.TransactionError):
                bootstrap.begin(self.home, self.directory)
        self.assertEqual(anchor.inspect(self.home)['status'], 'pending-unverified')
        self.assertEqual(anchor.inspect_activity(self.home), 'available')
        self.assertFalse(self.directory.exists())
        with self.assertRaises(anchor.AnchorError):
            bootstrap.begin(self.home, self.directory)

    def test_process_death_after_lifecycle_initialization_preserves_pending(self):
        code = """import os, sys
sys.path.insert(0, sys.argv[1])
import install_bootstrap_probe as b
b.begin(sys.argv[2], sys.argv[3])
os._exit(70)
"""
        result = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                 str(self.home), str(self.directory)], timeout=10)
        self.assertEqual(result.returncode, 70)
        self.assertEqual(anchor.inspect_activity(self.home), 'available')
        self.assertEqual(anchor.inspect(self.home)['status'], 'pending-unverified')
        self.assertEqual(tx.inspect(self.directory)['status'], 'committed-unverified')
        with self.assertRaises(anchor.AnchorError):
            bootstrap.begin(self.home, self.directory)


if __name__ == '__main__':
    unittest.main()
