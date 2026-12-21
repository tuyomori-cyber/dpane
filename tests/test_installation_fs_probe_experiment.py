"""Single-host filesystem observations in disposable directories only.

These tests are not a production preflight, and do not establish cross-host
locking, durability after power loss, or the capabilities of another mount.
"""
import errno
import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def observe_in_scratch(parent, hook=lambda path: None):
    """Fixture-only candidate: retain artifacts on pre-cleanup check failure.

    The caller supplies an existing disposable test parent. This is not used
    by the installer and is not a general-purpose cleanup routine; failures
    during cleanup and concurrent changes after the checks are not covered.
    """
    scratch = parent / 'probe'
    scratch.mkdir(mode=0o700)  # Existing names are never adopted.
    fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root = os.fstat(fd)
        file_fd = os.open('a', os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                          0o600, dir_fd=fd)
        try:
            os.write(file_fd, b'probe')
            os.fsync(file_fd)
        finally:
            os.close(file_fd)
        os.symlink('a', 'link', dir_fd=fd)
        os.fsync(fd)
        expected = {name: os.stat(name, dir_fd=fd, follow_symlinks=False) for name in ('a', 'link')}
        hook(scratch)
        named = scratch.lstat()
        if ((root.st_dev, root.st_ino) != (named.st_dev, named.st_ino)
                or set(os.listdir(fd)) != set(expected)):
            raise ValueError('scratch changed; retain it')
        for name, old in expected.items():
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (old.st_dev, old.st_ino, old.st_mode, old.st_ctime_ns) != (
                    current.st_dev, current.st_ino, current.st_mode, current.st_ctime_ns):
                raise ValueError('scratch item changed; retain it')
        for name in ('link', 'a'):
            os.unlink(name, dir_fd=fd)
        os.fsync(fd)
        os.rmdir(scratch)
    finally:
        os.close(fd)


class FileSystemObservations(unittest.TestCase):
    def test_scratch_probe_retains_collision_and_unsafe_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            observe_in_scratch(parent)
            self.assertFalse((parent / 'probe').exists())
            (parent / 'probe').mkdir()
            (parent / 'probe/foreign').write_bytes(b'keep')
            with self.assertRaises(FileExistsError):
                observe_in_scratch(parent)
            self.assertEqual((parent / 'probe/foreign').read_bytes(), b'keep')
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            def add_unknown(scratch):
                (scratch / 'foreign').write_bytes(b'keep')
            with self.assertRaisesRegex(ValueError, 'retain'):
                observe_in_scratch(parent, add_unknown)
            self.assertEqual((parent / 'probe/foreign').read_bytes(), b'keep')
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')

    def test_scratch_probe_retains_artifacts_on_symlink_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            with patch.object(os, 'symlink', side_effect=OSError(errno.EOPNOTSUPP, 'injected')):
                with self.assertRaisesRegex(OSError, 'injected'):
                    observe_in_scratch(parent)
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')
            self.assertFalse((parent / 'probe/link').exists())

    def test_scratch_probe_rejects_replaced_known_item(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            def replace_item(scratch):
                (scratch / 'new').write_bytes(b'probe')
                os.replace(scratch / 'new', scratch / 'a')
            with self.assertRaisesRegex(ValueError, 'retain'):
                observe_in_scratch(parent, replace_item)
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')
            self.assertEqual(os.readlink(parent / 'probe/link'), 'a')

    def test_scratch_probe_cleanup_failure_leaves_partial_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            original = os.unlink
            def fail_file(name, *args, **kwargs):
                if name == 'a':
                    raise OSError(errno.EIO, 'injected cleanup failure')
                return original(name, *args, **kwargs)
            with patch.object(os, 'unlink', side_effect=fail_file):
                with self.assertRaisesRegex(OSError, 'injected cleanup failure'):
                    observe_in_scratch(parent)
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')
            self.assertFalse((parent / 'probe/link').exists())
            with self.assertRaises(FileExistsError):
                observe_in_scratch(parent)

    def test_scratch_probe_cleanup_can_remove_replacement_after_check(self):
        # Demonstrates why this experimental cleanup cannot be adopted as a
        # safe production preflight in the presence of non-cooperative writes.
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            original = os.unlink
            def replace_before_unlink(name, *args, **kwargs):
                if name == 'link':
                    scratch = parent / 'probe'
                    (scratch / 'foreign').write_bytes(b'foreign data')
                    os.replace(scratch / 'foreign', scratch / 'link')
                return original(name, *args, **kwargs)
            with patch.object(os, 'unlink', side_effect=replace_before_unlink):
                observe_in_scratch(parent)
            self.assertFalse((parent / 'probe').exists())

    def test_retaining_probe_does_not_protect_replacement_target(self):
        # A retained scratch directory avoids cleanup, but an overwrite test
        # still has its own check/replace race. This is a failure example.
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary) / 'probe'
            scratch.mkdir(mode=0o700)
            source, target = scratch / 'source', scratch / 'target'
            source.write_bytes(b'probe source')
            target.write_bytes(b'probe target')
            before = target.stat()
            self.assertEqual(before.st_ino, target.stat().st_ino)
            foreign = scratch / 'foreign'
            foreign.write_bytes(b'foreign data')
            os.replace(foreign, target)  # Non-cooperative change after check.
            os.replace(source, target)  # Probe overwrites the replacement.
            self.assertEqual(target.read_bytes(), b'probe source')
            self.assertFalse(foreign.exists())

    @unittest.skipUnless(hasattr(os, 'fork'), 'requires fork')
    def test_scratch_probe_process_exit_leaves_unadopted_artifacts(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            child = os.fork()
            if child == 0:
                observe_in_scratch(parent, lambda _scratch: os._exit(73))
                os._exit(74)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')
            self.assertEqual(os.readlink(parent / 'probe/link'), 'a')
            with self.assertRaises(FileExistsError):
                observe_in_scratch(parent)
            self.assertEqual((parent / 'probe/a').read_bytes(), b'probe')

    @unittest.skipUnless(hasattr(os, 'fork'), 'requires fork')
    def test_flock_excludes_separately_opened_descriptor(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'lock'
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                child = os.fork()
                if child == 0:
                    os.close(fd)
                    other = os.open(path, os.O_RDWR)
                    try:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as error:
                        os._exit(0 if error.errno in (errno.EACCES, errno.EAGAIN) else 2)
                    os._exit(1)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                fcntl.flock(fd, fcntl.LOCK_UN)
                other = os.open(path, os.O_RDWR)
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(other, fcntl.LOCK_UN)
                finally:
                    os.close(other)
            finally:
                os.close(fd)

    @unittest.skipUnless(hasattr(os, 'O_TMPFILE') and hasattr(os, 'fork'),
                         'requires Linux O_TMPFILE and fork')
    def test_anonymous_file_lock_observation_without_named_probe_objects(self):
        # A limited observation, not a complete or production preflight.
        with tempfile.TemporaryDirectory() as temporary:
            directory = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY)
            try:
                try:
                    fd = os.open(temporary, os.O_TMPFILE | os.O_RDWR, 0o600)
                except OSError as error:
                    if error.errno in (errno.EOPNOTSUPP, errno.EISDIR, errno.EINVAL, errno.ENOSYS):
                        self.skipTest(f'anonymous files unavailable here: {error}')
                    raise
                try:
                    self.assertEqual(os.fstat(fd).st_nlink, 0)
                    os.write(fd, b'probe')
                    os.fsync(fd)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    child = os.fork()
                    if child == 0:
                        try:
                            other = os.open(f'/proc/self/fd/{fd}', os.O_RDWR)
                            os.close(fd)
                            try:
                                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except OSError as error:
                                os._exit(0 if error.errno in (errno.EACCES, errno.EAGAIN) else 2)
                        except OSError:
                            os._exit(3)
                        os._exit(1)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    other = os.open(f'/proc/self/fd/{fd}', os.O_RDWR)
                    try:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(other, fcntl.LOCK_UN)
                    finally:
                        os.close(other)
                    os.fsync(directory)
                    self.assertEqual(os.listdir(directory), [])
                finally:
                    os.close(fd)
            finally:
                os.close(directory)

    def test_symlink_same_directory_replace_and_sync(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            first, second = parent / 'first', parent / 'second'
            first.write_bytes(b'first')
            second.write_bytes(b'second')
            for path in (first, second):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            link = parent / 'link'
            os.symlink('first', link)
            self.assertEqual(os.readlink(link), 'first')
            os.replace(second, first)
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            self.assertEqual(first.read_bytes(), b'second')
            self.assertFalse(second.exists())
            self.assertEqual(link.read_bytes(), b'second')


if __name__ == '__main__':
    unittest.main()
