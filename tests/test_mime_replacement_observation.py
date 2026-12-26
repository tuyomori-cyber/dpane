import os
from pathlib import Path
import tempfile
import unittest

import mime_recovery


class MimeReplacementObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = self.root / 'mimeapps.list'
        self.temporary = self.root / ('.dpane-mime-restore-' + 'a' * 32)
        self.before = b'[Added Associations]\ninode/directory=dpane.desktop;\n'
        self.restored = b'[Added Associations]\ntext/plain=editor.desktop;\n'
        self.target.write_bytes(self.before)
        self.temporary.write_bytes(self.restored)
        self.target.chmod(0o600)
        self.temporary.chmod(0o600)
        def identity(path):
            info = path.stat()
            return [info.st_dev, info.st_ino, info.st_mode & 0o777]
        self.before_identity, self.restored_identity = identity(self.target), identity(self.temporary)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self.addCleanup(os.close, self.fd)

    def observe(self):
        return mime_recovery._observe_candidate_restoration_replacement(
            self.fd, self.temporary.name, self.before, self.before_identity,
            self.restored, self.restored_identity)

    def test_recognizes_before_and_after_atomic_replace(self):
        self.assertEqual(self.observe(), 'before-replace')
        os.replace(self.temporary, self.target)
        self.assertEqual(self.observe(), 'after-replace')
        self.assertEqual(self.target.read_bytes(), self.restored)

    def test_rejects_changed_or_missing_temp_and_unexpected_name(self):
        self.temporary.write_bytes(self.restored + b'# changed\n')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.temporary.write_bytes(self.restored)
        unknown = self.root / '.dpane-mime-other'
        unknown.write_bytes(b'unknown')
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        unknown.unlink()
        self.temporary.unlink()
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_rejects_same_bytes_with_an_unrecorded_target_identity(self):
        self.target.rename(self.root / 'mimeapps.list.parked')
        self.target.write_bytes(self.before)
        self.target.chmod(0o600)
        with self.assertRaises(mime_recovery.MimeRecoveryError):
            self.observe()
        self.assertEqual(self.target.read_bytes(), self.before)


if __name__ == '__main__':
    unittest.main()
