import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_lock
import lifecycle_transaction as tx


class LifecycleTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.directory = self.base / 'lifecycle'

    def test_inspect_reports_incomplete_without_mutation(self):
        self.assertEqual(tx.inspect(self.directory)['status'], 'absent')
        with patch.object(lifecycle_lock, 'initialize', side_effect=lifecycle_lock.LifecycleLockError('fail')):
            with self.assertRaises(tx.TransactionError):
                tx.initialize(self.directory)
        before = (self.base / tx.RECORD).read_bytes()
        self.assertEqual(tx.inspect(self.directory)['status'], 'pending')
        self.assertEqual((self.base / tx.RECORD).read_bytes(), before)
        (self.base / tx.RECORD).unlink()
        self.directory.mkdir()
        self.assertEqual(tx.inspect(self.directory)['status'], 'incomplete')

    def test_inspect_committed_is_not_ownership_proof(self):
        tx.initialize(self.directory)
        self.assertEqual(tx.inspect(self.directory)['status'], 'committed-unverified')
        (self.directory / 'lifecycle.lock').unlink()
        self.assertEqual(tx.inspect(self.directory)['status'], 'committed-unverified')
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)

    def test_inspect_invalid_record_and_symlink(self):
        record = self.base / tx.RECORD
        record.symlink_to('/dev/null')
        self.assertEqual(tx.inspect(self.directory)['status'], 'invalid')
        self.assertTrue(record.is_symlink())

    def test_committed_record_enables_lock_and_repeat_refuses(self):
        identity = tx.initialize(self.directory)
        record = json.loads((self.base / tx.RECORD).read_text())
        self.assertEqual(record['identity'], list(identity))
        fd = tx.acquire(self.directory)
        try:
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory, exclusive=True)
            with self.assertRaises(tx.TransactionError):
                tx.initialize(self.directory)
        finally:
            os.close(fd)
        fd = tx.acquire(self.directory, exclusive=True)
        os.close(fd)

    def test_failed_initialization_leaves_pending_and_refuses_use(self):
        with patch.object(lifecycle_lock, 'initialize', side_effect=lifecycle_lock.LifecycleLockError('fail')):
            with self.assertRaises(tx.TransactionError):
                tx.initialize(self.directory)
        self.assertEqual(json.loads((self.base / tx.RECORD).read_text())['state'], 'pending')
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)
        with self.assertRaises(tx.TransactionError):
            tx.initialize(self.directory)

    def test_changed_pending_record_is_not_overwritten(self):
        create = tx._create
        def alter(parent_fd, name, content):
            create(parent_fd, name, content)
            if name == tx.STAGED:
                (self.base / tx.RECORD).write_text("external change")
        with patch.object(tx, '_create', side_effect=alter):
            with self.assertRaises(tx.TransactionError):
                tx.initialize(self.directory)
        self.assertEqual((self.base / tx.RECORD).read_text(), "external change")
        self.assertTrue((self.base / tx.STAGED).exists())

    def test_failed_commit_keeps_pending_and_staged(self):
        with patch.object(tx.os, 'replace', side_effect=OSError('fail')):
            with self.assertRaises(tx.TransactionError):
                tx.initialize(self.directory)
        self.assertTrue((self.directory / 'lifecycle.lock').exists())
        self.assertTrue((self.base / tx.STAGED).exists())
        self.assertEqual(json.loads((self.base / tx.RECORD).read_text())['state'], 'pending')
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)

    def test_sync_failure_refuses_acquire(self):
        tx.initialize(self.directory)
        with patch.object(tx.os, 'fsync', side_effect=OSError('sync failed')):
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)

    def test_record_changed_during_sync_is_rejected(self):
        tx.initialize(self.directory)
        fsync = tx.os.fsync
        def alter(fd):
            fsync(fd)
            (self.base / tx.RECORD).write_text('changed')
        with patch.object(tx.os, 'fsync', side_effect=alter):
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)

    def test_record_changed_after_lock_releases_fd(self):
        tx.initialize(self.directory)
        self.saved_record = (self.base / tx.RECORD).read_text()
        acquire = lifecycle_lock.acquire
        def alter(*args, **kwargs):
            fd = acquire(*args, **kwargs)
            (self.base / tx.RECORD).write_text('changed')
            return fd
        with patch.object(lifecycle_lock, 'acquire', side_effect=alter):
            with self.assertRaises(tx.TransactionError):
                tx.acquire(self.directory)
        identity = json.loads(self.saved_record)['identity']
        fd = lifecycle_lock.acquire(self.directory, expected_identity=identity, exclusive=True)
        os.close(fd)

    def test_corrupt_record_and_symlink_are_not_followed(self):
        tx.initialize(self.directory)
        record = self.base / tx.RECORD
        record.write_text('{broken')
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)
        record.unlink()
        record.symlink_to('/dev/null')
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)

    def test_replaced_lock_is_rejected(self):
        tx.initialize(self.directory)
        lock = self.directory / 'lifecycle.lock'
        lock.rename(self.directory / 'old-lock')
        lock.touch(mode=0o600)
        with self.assertRaises(tx.TransactionError):
            tx.acquire(self.directory)


if __name__ == '__main__':
    unittest.main()
