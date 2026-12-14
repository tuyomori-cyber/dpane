import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import lifecycle_lock


class LifecycleLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "lock-area"
        self.identity = lifecycle_lock.initialize(self.directory)

    def test_invalid_or_wrong_record_rejects_existing_lock(self):
        for identity in (None, [], [0, 0, 0, 0], [True, 0, 0, 0]):
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.acquire(self.directory, expected_identity=identity)

    def test_file_created_before_failed_initialization_cannot_use_old_record(self):
        directory = Path(self.tmp.name) / "partial-after-file"
        with patch.object(lifecycle_lock.os, "fsync", side_effect=OSError("simulated failure")):
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.initialize(directory)
        self.assertTrue((directory / "lifecycle.lock").is_file())
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(directory, expected_identity=self.identity)

    def test_initialization_never_adopts_existing_directory(self):
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.initialize(self.directory)
        fd = lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        os.close(fd)

    def test_initialization_rejects_unsafe_parent_and_relative_path(self):
        parent = Path(self.tmp.name) / "unsafe"
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.initialize(parent / "lock")
        self.assertFalse((parent / "lock").exists())
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.initialize("relative/lock")

    def test_interrupted_initialization_does_not_recreate_missing_lock(self):
        directory = Path(self.tmp.name) / "partial"
        real_open = lifecycle_lock.os.open
        def fail_on_lock(path, flags, *args, **kwargs):
            if path == "lifecycle.lock":
                raise OSError("simulated failure")
            return real_open(path, flags, *args, **kwargs)
        with patch.object(lifecycle_lock.os, "open", side_effect=fail_on_lock):
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.initialize(directory)
        self.assertTrue(directory.is_dir())
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(directory, expected_identity=self.identity)
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.initialize(directory)
        self.assertEqual(list(directory.iterdir()), [])

    def test_removed_lock_while_held_does_not_create_second_lock(self):
        fd = lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        try:
            (self.directory / "lifecycle.lock").unlink()
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=True)
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.initialize(self.directory)
            self.assertFalse((self.directory / "lifecycle.lock").exists())
        finally:
            os.close(fd)

    def test_missing_lock_is_not_recreated(self):
        (self.directory / "lifecycle.lock").unlink()
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        self.assertFalse((self.directory / "lifecycle.lock").exists())

    def test_shared_handoff_blocks_update_until_both_close(self):
        first = lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        self.addCleanup(lambda: os.close(first) if first is not None else None)
        code = ('import os,sys,json,lifecycle_lock; '
                'fd=lifecycle_lock.acquire(sys.argv[1], expected_identity=json.loads(sys.argv[2])); print("ready", flush=True); '
                'sys.stdin.readline(); os.close(fd)')
        child = subprocess.Popen([sys.executable, '-c', code, str(self.directory), __import__('json').dumps(self.identity)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=True)
            os.close(first)
            first = None
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=True)
            child.communicate('\n', timeout=5)
            self.assertEqual(child.returncode, 0)
            fd = lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=True)
            os.close(fd)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def test_exclusive_blocks_shared_and_second_exclusive(self):
        fd = lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=True)
        try:
            for exclusive in (False, True):
                with self.assertRaises(lifecycle_lock.LifecycleLockError):
                    lifecycle_lock.acquire(self.directory, expected_identity=self.identity, exclusive=exclusive)
        finally:
            os.close(fd)

    def test_rejects_file_replacement_during_acquisition(self):
        real_flock = lifecycle_lock.fcntl.flock
        def replace(fd, operation):
            real_flock(fd, operation)
            lock = self.directory / "lifecycle.lock"
            lock.unlink()
            lock.touch(mode=0o600)
        with patch.object(lifecycle_lock.fcntl, "flock", side_effect=replace):
            with self.assertRaises(lifecycle_lock.LifecycleLockError):
                lifecycle_lock.acquire(self.directory, expected_identity=self.identity)

    def test_rejects_symlinks_and_unsafe_modes(self):
        lock = self.directory / 'lifecycle.lock'
        lock.unlink()
        lock.symlink_to('/dev/null')
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        lock.unlink()
        lock.write_text('')
        lock.chmod(0o644)
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(self.directory, expected_identity=self.identity)
        lock.unlink()
        self.directory.chmod(0o755)
        with self.assertRaises(lifecycle_lock.LifecycleLockError):
            lifecycle_lock.acquire(self.directory, expected_identity=self.identity)


if __name__ == '__main__':
    unittest.main()
