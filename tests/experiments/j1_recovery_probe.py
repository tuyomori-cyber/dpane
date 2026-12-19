#!/usr/bin/env python3
"""J1 isolated feasibility probe, not a production recovery implementation."""
import ctypes
import fcntl
import os
from pathlib import Path
import tempfile
import unittest

LIBC = ctypes.CDLL(None, use_errno=True)
LINKAT = LIBC.linkat
LINKAT.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
LINKAT.restype = ctypes.c_int
AT_FDCWD, AT_SYMLINK_FOLLOW = -100, 0x400


def syncdir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(directory, name, data, stop=None):
    """Publish complete bytes without overwriting an existing name via procfs."""
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    fd = os.open(directory, os.O_TMPFILE | os.O_RDWR, 0o600)
    try:
        os.write(fd, data[:len(data)//2])
        if stop == 'partial': os._exit(61)
        os.write(fd, data[len(data)//2:])
        os.fsync(fd)
        if stop == 'synced': os._exit(62)
        src = f'/proc/self/fd/{fd}'.encode()
        if LINKAT(AT_FDCWD, src, dfd, name.encode(), AT_SYMLINK_FOLLOW):
            e = ctypes.get_errno()
            raise OSError(e, os.strerror(e))
        if stop == 'linked': os._exit(63)
        os.fsync(dfd)
        if stop == 'dirsynced': os._exit(64)
    finally:
        os.close(fd)
        os.close(dfd)


def child(fn):
    pid = os.fork()
    if pid == 0:
        try:
            fn()
            os._exit(0)
        except BaseException:
            os._exit(99)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


def write(path, data):
    with open(path, 'xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    syncdir(path.parent)


def checked_delete(root, expected, stop_after=None):
    # All survivors validated before each deletion; unknown objects halt.
    names = set(os.listdir(root))
    if names - set(expected): raise ValueError('unknown')
    for name in names:
        p = root / name
        if p.is_symlink() or not p.is_file() or p.read_bytes() != expected[name]:
            raise ValueError('changed')
    count = 0
    for name in sorted(names):
        (root / name).unlink()
        syncdir(root)
        count += 1
        if count == stop_after: os._exit(65)


class Probe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='dpane-j1-', dir=os.environ.get('J1_TEST_ROOT', '/tmp'))
        self.root = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def test_first_publication_and_collision(self):
        # A pre-existing empty directory remains in place throughout initialization.
        for stage, code in [('partial',61), ('synced',62), ('linked',63), ('dirsynced',64)]:
            with self.subTest(stage=stage):
                d = self.root / stage; d.mkdir(mode=0o700)
                original = d.stat().st_ino
                self.assertEqual(child(lambda: publish(d, 'foundation', b'complete', stage)), code)
                if (d / 'foundation').exists():
                    self.assertEqual((d / 'foundation').read_bytes(), b'complete'); syncdir(d)
                else: publish(d, 'foundation', b'complete')
                self.assertEqual((d / 'foundation').read_bytes(), b'complete')
                self.assertEqual(d.stat().st_ino, original)
                with self.assertRaises(FileExistsError): publish(d, 'foundation', b'different')
                self.assertEqual((d / 'foundation').read_bytes(), b'complete')

    def test_ptc_reinterrupt(self):
        for stage in ['partial', 'synced', 'linked', 'dirsynced', 'renamed']:
            with self.subTest(stage=stage):
                d=self.root/stage; d.mkdir(); write(d/'C', b'old'); write(d/'P', b'new')
                def first():
                    publish(d, 'T', b'new', None if stage == 'renamed' else stage)
                    os.replace(d/'T', d/'C'); os._exit(66)
                self.assertIn(child(first), (61,62,63,64,66))
                def recover(stop):
                    if (d/'T').exists():
                        assert (d/'T').read_bytes() == (d/'P').read_bytes(); syncdir(d)
                    elif (d/'C').read_bytes() != (d/'P').read_bytes():
                        publish(d, 'T', (d/'P').read_bytes())
                    if (d/'T').exists(): os.replace(d/'T', d/'C')
                    if stop: os._exit(67)
                    syncdir(d)
                    assert (d/'C').read_bytes() == (d/'P').read_bytes()
                    (d/'P').unlink(); syncdir(d)
                self.assertEqual(child(lambda: recover(True)), 67)
                recover(False)
                self.assertEqual((d/'C').read_bytes(), b'new'); self.assertFalse((d/'P').exists())

    def test_partial_delete_and_unknown(self):
        d=self.root/'data'; d.mkdir(); expected={'a':b'A','b':b'B','c':b'C'}
        for n,v in expected.items(): write(d/n,v)
        self.assertEqual(child(lambda: checked_delete(d, expected, 1)),65)
        survivor = next(iter(d.iterdir()))
        old = survivor.read_bytes(); survivor.write_bytes(b'changed')
        with self.assertRaises(ValueError): checked_delete(d,expected)
        self.assertEqual(survivor.read_bytes(), b'changed')
        survivor.write_bytes(old)
        write(d/'unknown',b'keep')
        with self.assertRaises(ValueError): checked_delete(d,expected)
        self.assertEqual((d/'unknown').read_bytes(),b'keep')
        (d/'unknown').unlink(); checked_delete(d,expected)
        self.assertEqual(list(d.iterdir()),[])

    def test_mime_temp_bypass(self):
        for stage in ('linked', 'renamed'):
            with self.subTest(stage=stage):
                d=self.root/stage; d.mkdir()
                write(d/'mimeapps.list',b'before'); write(d/'.dpane-mime-unknown',b'keep')
                def apply():
                    publish(d,'.dpane-mime-new',b'after', 'linked' if stage == 'linked' else None)
                    os.replace(d/'.dpane-mime-new', d/'mimeapps.list'); os._exit(68)
                self.assertEqual(child(apply), 63 if stage == 'linked' else 68)
                current=(d/'mimeapps.list').read_bytes()
                self.assertIn(current, (b'before',b'after'))
                if current == b'before':
                    self.assertEqual((d/'.dpane-mime-new').read_bytes(),b'after')
                    os.replace(d/'.dpane-mime-new', d/'mimeapps.list')
                syncdir(d)
                self.assertEqual((d/'.dpane-mime-unknown').read_bytes(),b'keep')
                self.assertEqual((d/'mimeapps.list').read_bytes(),b'after')

    def test_parent_lock_before_after_anchor(self):
        lockfd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
        try:
            fcntl.flock(lockfd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            def try_lock():
                fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    os._exit(10)
                except BlockingIOError: os._exit(11)
            self.assertEqual(child(try_lock),11)
            (self.root/'anchor').mkdir()
            self.assertEqual(child(try_lock),11)
        finally: os.close(lockfd)
        self.assertEqual(child(lambda: fcntl.flock(os.open(self.root,os.O_RDONLY|os.O_DIRECTORY),fcntl.LOCK_EX|fcntl.LOCK_NB)),0)

if __name__ == '__main__': unittest.main(verbosity=2)
