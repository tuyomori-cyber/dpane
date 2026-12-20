"""Isolated K4 transition experiment; not an operational settings editor.

All paths are created by TemporaryDirectory. It deliberately does not claim
protection against a writer racing the final comparison and os.replace.
"""
import os
from pathlib import Path
import stat
import tempfile
import unittest


class K4TransitionExperiment(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.config = root / 'config'
        self.backup = root / 'backup'
        self.config.mkdir(mode=0o700)
        self.backup.mkdir(mode=0o700)
        self.target = self.config / 'mimeapps.list'
        self.stage = self.config / '.k4-test-stage'
        self.original = b'[Default Applications]\ntext/plain=editor.desktop;\n'
        self.temporary_value = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                                b'text/plain=editor.desktop;\n')
        self.target.write_bytes(self.original)
        self.target.chmod(0o664)

    @staticmethod
    def snapshot(path):
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('not a regular file')
        data = path.read_bytes()
        after = path.lstat()
        stamp = lambda s: (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid,
                           s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if stamp(before) != stamp(after):
            raise ValueError('changed while reading')
        return stamp(after), data

    @staticmethod
    def new_file(path, data, mode):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, 'wb', closefd=False) as stream:
                stream.write(data)
                stream.flush()
            os.fsync(fd)
        finally:
            os.close(fd)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)

    def transition(self, expected, desired, backup_name, hook=lambda phase: None):
        # Fixture-limited experiment: it does not copy ACLs or xattrs.
        initial = self.snapshot(self.target)
        if initial[1] != expected:
            raise ValueError('unexpected target')
        self.new_file(self.backup / backup_name, expected, 0o600)
        hook('backup')
        self.new_file(self.stage, desired, stat.S_IMODE(initial[0][2]))
        staged = self.snapshot(self.stage)
        hook('staged')
        if self.snapshot(self.target) != initial or self.snapshot(self.stage) != staged:
            raise ValueError('conflict')
        hook('checked')
        os.replace(self.stage, self.target)
        hook('replaced')
        directory = os.open(self.config, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        if self.snapshot(self.target)[1] != desired:
            raise ValueError('postcondition')

    def test_add_and_restore_keep_original_bytes_and_mode(self):
        self.transition(self.original, self.temporary_value, 'original')
        self.assertEqual(self.target.read_bytes(), self.temporary_value)
        self.transition(self.temporary_value, self.original, 'temporary')
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o664)
        self.assertEqual((self.backup / 'original').read_bytes(), self.original)
        self.assertEqual((self.backup / 'temporary').read_bytes(), self.temporary_value)

    def test_external_change_before_final_check_is_preserved(self):
        changed = self.original + b'application/pdf=external.desktop;\n'
        def change(phase):
            if phase == 'staged':
                self.target.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.transition(self.original, self.temporary_value, 'original', change)
        self.assertEqual(self.target.read_bytes(), changed)
        self.assertEqual(self.stage.read_bytes(), self.temporary_value)
        self.assertEqual((self.backup / 'original').read_bytes(), self.original)

    def test_external_change_before_restore_is_preserved(self):
        self.transition(self.original, self.temporary_value, 'original')
        changed = self.temporary_value + b'application/pdf=external.desktop;\n'
        self.target.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, 'unexpected target'):
            self.transition(self.temporary_value, self.original, 'temporary')
        self.assertEqual(self.target.read_bytes(), changed)
        self.assertEqual((self.backup / 'original').read_bytes(), self.original)
        self.assertFalse((self.backup / 'temporary').exists())

    def test_final_check_alone_does_not_preserve_racing_writer(self):
        # Show why this experiment must not be used as an operational editor.
        changed = self.original + b'application/pdf=external.desktop;\n'
        def race(phase):
            if phase == 'checked':
                self.target.write_bytes(changed)
        self.transition(self.original, self.temporary_value, 'original', race)
        self.assertEqual(self.target.read_bytes(), self.temporary_value)
        self.assertNotEqual((self.backup / 'original').read_bytes(), changed)

    def test_interruption_keeps_backup_and_visible_state(self):
        for phase in ('backup', 'staged', 'replaced'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temporary:
                # Each phase gets a fresh, fully isolated fixture.
                root = Path(temporary)
                old_config, old_backup, old_target, old_stage = self.config, self.backup, self.target, self.stage
                self.config, self.backup = root / 'config', root / 'backup'
                self.config.mkdir(mode=0o700); self.backup.mkdir(mode=0o700)
                self.target, self.stage = self.config / 'mimeapps.list', self.config / '.k4-test-stage'
                self.target.write_bytes(self.original); self.target.chmod(0o664)
                try:
                    def interrupt(current):
                        if current == phase:
                            raise RuntimeError('injected interruption')
                    with self.assertRaisesRegex(RuntimeError, 'injected'):
                        self.transition(self.original, self.temporary_value, 'original', interrupt)
                    self.assertEqual((self.backup / 'original').read_bytes(), self.original)
                    self.assertEqual(self.target.read_bytes(), self.temporary_value if phase == 'replaced' else self.original)
                    self.assertEqual(self.stage.exists(), phase == 'staged')
                finally:
                    self.config, self.backup, self.target, self.stage = old_config, old_backup, old_target, old_stage

    def test_unknown_stage_is_not_overwritten(self):
        self.stage.write_bytes(b'unknown')
        with self.assertRaises(FileExistsError):
            self.transition(self.original, self.temporary_value, 'original')
        self.assertEqual(self.stage.read_bytes(), b'unknown')
        self.assertEqual(self.target.read_bytes(), self.original)

    @unittest.skipUnless(hasattr(os, 'fork'), 'requires fork')
    def test_process_exit_after_stage_preserves_evidence(self):
        pid = os.fork()
        if pid == 0:
            def stop(phase):
                if phase == 'staged':
                    os._exit(73)
            self.transition(self.original, self.temporary_value, 'original', stop)
            os._exit(74)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.stage.read_bytes(), self.temporary_value)
        self.assertEqual((self.backup / 'original').read_bytes(), self.original)
        # An unidentified leftover stage is never adopted or overwritten.
        with self.assertRaises(FileExistsError):
            self.transition(self.original, self.temporary_value, 'second')
        self.assertEqual(self.stage.read_bytes(), self.temporary_value)


if __name__ == '__main__':
    unittest.main()
