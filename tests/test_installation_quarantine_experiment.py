"""Isolated rename experiment; not used by the installation product.

The test does not provide a durable journal, recovery, cross-host exclusion,
or a guarantee that the source has not been changed immediately before move.
"""
import ctypes
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


_libc = ctypes.CDLL(None, use_errno=True)
_renameat2 = getattr(_libc, 'renameat2', None)
if _renameat2 is not None:
    _renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    _renameat2.restype = ctypes.c_int


def move_without_overwrite(source_parent, name, destination_parent, destination, *, before_move=lambda: None):
    """Move a fixture entry, preserving a replacement for later inspection."""
    source_fd = os.open(source_parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        destination_fd = os.open(destination_parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            observed = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            before_move()
            if _renameat2(source_fd, os.fsencode(name), destination_fd, os.fsencode(destination), 1) != 0:
                number = ctypes.get_errno()
                raise OSError(number, os.strerror(number))
            moved = os.stat(destination, dir_fd=destination_fd, follow_symlinks=False)
            if (observed.st_dev, observed.st_ino) != (moved.st_dev, moved.st_ino):
                raise ValueError('source changed; retain the moved object')
            os.fsync(destination_fd)
            os.fsync(source_fd)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


@unittest.skipUnless(_renameat2 is not None, 'libc renameat2 unavailable')
class QuarantineExperiment(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source, self.dest = root / 'versions', root / 'quarantine'
        self.source.mkdir(mode=0o700)
        self.dest.mkdir(mode=0o700)
        self.stage = self.source / '1.1.staging'
        self.stage.mkdir(mode=0o700)
        (self.stage / 'partial').write_bytes(b'partial')
        (self.stage / 'unknown').write_bytes(b'user data')
        (self.stage / 'link').symlink_to('unknown')

    def move(self, **kwargs):
        try:
            move_without_overwrite(self.source, self.stage.name, self.dest, 'held', **kwargs)
        except OSError as error:
            if error.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                self.skipTest(f'renameat2 no-replace unsupported in temporary filesystem: {error}')
            raise

    def test_move_preserves_unknown_and_refuses_destination_collision(self):
        occupied = self.dest / 'held'
        occupied.write_bytes(b'other')
        with self.assertRaises(OSError) as stopped:
            self.move()
        self.assertEqual(stopped.exception.errno, errno.EEXIST)
        self.assertEqual(occupied.read_bytes(), b'other')
        self.assertEqual((self.stage / 'unknown').read_bytes(), b'user data')
        occupied.unlink()
        identity = self.stage.stat().st_ino
        self.move()
        self.assertFalse(self.stage.exists())
        self.assertEqual((self.dest / 'held').stat().st_ino, identity)
        self.assertEqual((self.dest / 'held/unknown').read_bytes(), b'user data')
        self.assertEqual(os.readlink(self.dest / 'held/link'), 'unknown')

    def test_cross_device_failure_keeps_source_and_destination(self):
        def fail_cross_device(*_args):
            ctypes.set_errno(errno.EXDEV)
            return -1
        with patch(__name__ + '._renameat2', side_effect=fail_cross_device):
            with self.assertRaises(OSError) as stopped:
                self.move()
        self.assertEqual(stopped.exception.errno, errno.EXDEV)
        self.assertEqual((self.stage / 'unknown').read_bytes(), b'user data')
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_source_replacement_is_detected_after_it_has_been_moved(self):
        saved = self.source / 'saved'
        def replace():
            self.stage.rename(saved)
            self.stage.mkdir()
            (self.stage / 'foreign').write_bytes(b'foreign')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.move(before_move=replace)
        self.assertEqual((saved / 'unknown').read_bytes(), b'user data')
        self.assertEqual((self.dest / 'held/foreign').read_bytes(), b'foreign')
        self.assertFalse(self.stage.exists())

    def test_sync_failure_preserves_moved_data_without_journal(self):
        with patch.object(os, 'fsync', side_effect=OSError(errno.EIO, 'injected sync failure')):
            with self.assertRaisesRegex(OSError, 'injected sync failure'):
                self.move()
        self.assertFalse(self.stage.exists())
        self.assertEqual((self.dest / 'held/unknown').read_bytes(), b'user data')

    @unittest.skipUnless(hasattr(os, 'fork'), 'requires fork')
    def test_process_exit_after_move_leaves_data_without_recovery_record(self):
        child = os.fork()
        if child == 0:
            try:
                with patch.object(os, 'fsync', side_effect=lambda _fd: os._exit(73)):
                    self.move()
            except unittest.SkipTest:
                os._exit(77)
            os._exit(74)
        _, status = os.waitpid(child, 0)
        status = os.waitstatus_to_exitcode(status)
        if status == 77:
            self.skipTest('renameat2 no-replace unsupported in temporary filesystem')
        self.assertEqual(status, 73)
        self.assertFalse(self.stage.exists())
        self.assertEqual((self.dest / 'held/unknown').read_bytes(), b'user data')


if __name__ == '__main__':
    unittest.main()
