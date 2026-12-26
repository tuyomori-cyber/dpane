import hashlib
import os
from pathlib import Path
import tempfile
import unittest

import candidate_desktop


class CandidateRetirementObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.candidate = self.root / 'dpane.desktop'
        self.retired = self.root / ('.dpane-retired-' + 'a' * 32)
        self.content = b'[Desktop Entry]\nType=Application\nName=Dpane\n'
        self.candidate.write_bytes(self.content)
        self.candidate.chmod(0o600)
        info = self.candidate.stat()
        self.identity = [info.st_dev, info.st_ino, info.st_mode & 0o777]
        self.digest = hashlib.sha256(self.content).hexdigest()
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        self.addCleanup(os.close, self.fd)

    def observe(self):
        return candidate_desktop._observe_retired_candidate(
            self.fd, self.candidate.name, self.retired.name, self.identity, self.digest)

    def test_observes_link_then_retirement_and_preserves_evidence(self):
        self.assertEqual(self.observe(), 'present')
        os.link(self.candidate, self.retired)
        self.assertEqual(self.observe(), 'linked')
        self.candidate.unlink()
        self.assertEqual(self.observe(), 'retired')
        self.assertEqual(self.retired.read_bytes(), self.content)
        self.retired.unlink()
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            self.observe()

    def test_rejects_replacement_unexpected_link_and_content_change(self):
        os.link(self.candidate, self.retired)
        extra = self.root / 'extra'
        os.link(self.candidate, extra)
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            self.observe()
        extra.unlink()
        self.retired.unlink()
        self.retired.write_bytes(self.content)
        self.retired.chmod(0o600)
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            self.observe()
        self.retired.unlink()
        self.candidate.write_bytes(self.content + b'# changed\n')
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            self.observe()

    def test_rejects_symlink_and_unsafe_names(self):
        self.retired.symlink_to(self.candidate)
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            self.observe()
        with self.assertRaises(candidate_desktop.CandidateDesktopError):
            candidate_desktop._observe_retired_candidate(
                self.fd, self.candidate.name, '../other', self.identity, self.digest)


if __name__ == '__main__':
    unittest.main()
