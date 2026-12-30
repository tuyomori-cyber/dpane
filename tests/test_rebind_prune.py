import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import installation_launch as launch
from tests.experiments import rebind_prune as prune


class RebindPruneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.versions = Path(self.temp.name) / 'versions'
        self.versions.mkdir(mode=0o700)
        self.old = self.versions / '1.0'
        self.old.mkdir(mode=0o700)
        (self.old / 'folder').mkdir(mode=0o700)
        (self.old / 'folder' / 'a').write_bytes(b'one')
        (self.old / 'folder' / 'a').chmod(0o600)
        (self.old / 'z').write_bytes(b'two')
        (self.old / 'z').chmod(0o600)
        root_fd = os.open(self.old, launch.DIR_FLAGS)
        try:
            self.files = launch._manifest(root_fd)
        finally:
            os.close(root_fd)
        marker = self.old / launch.MARKER
        marker.write_text(json.dumps({'schema': 1, 'version': '1.0', 'files': self.files}))
        marker.chmod(0o600)
        self.fd = os.open(self.versions, launch.DIR_FLAGS)
        self.addCleanup(os.close, self.fd)
        self.evidence = prune.prepare(self.fd, '1.0', self.files, lambda: None)

    def test_complete_and_repeat_absent(self):
        prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertFalse(self.old.exists())
        prune.remove_remaining(self.fd, self.evidence, lambda: None)

    def test_restart_after_one_unlink_and_nested_deletion(self):
        original = os.unlink
        count = 0
        def interrupt(name, *args, **kwargs):
            nonlocal count
            original(name, *args, **kwargs)
            count += 1
            if count == 2:
                raise OSError('interruption')
        with patch.object(prune.os, 'unlink', side_effect=interrupt):
            with self.assertRaises(OSError):
                prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertFalse((self.old / launch.MARKER).exists())
        self.assertFalse((self.old / 'folder' / 'a').exists())
        self.assertTrue((self.old / 'z').exists())
        prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertFalse(self.old.exists())

    def test_nonprefix_missing_and_unknown_are_preserved(self):
        (self.old / 'z').unlink()
        with self.assertRaises(prune.PruneError):
            prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertTrue((self.old / launch.MARKER).exists())
        (self.old / 'z').write_bytes(b'two')
        (self.old / 'z').chmod(0o600)
        (self.old / 'foreign').write_text('preserve')
        with self.assertRaises(prune.PruneError):
            prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertEqual((self.old / 'foreign').read_text(), 'preserve')

    def test_root_replaced_even_if_contents_match_stops(self):
        import shutil
        saved = self.versions / 'saved'
        self.old.rename(saved)
        shutil.copytree(saved, self.old)
        with self.assertRaises(prune.PruneError):
            prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertTrue((self.old / 'z').exists())
        self.assertTrue((saved / 'z').exists())

    def test_symlink_and_changed_contents_stop(self):
        (self.old / 'z').unlink()
        (self.old / 'z').symlink_to('folder/a')
        with self.assertRaises(prune.PruneError):
            prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertTrue((self.old / launch.MARKER).exists())
        (self.old / 'z').unlink()
        (self.old / 'z').write_bytes(b'changed')
        (self.old / 'z').chmod(0o600)
        with self.assertRaises(prune.PruneError):
            prune.remove_remaining(self.fd, self.evidence, lambda: None)
        self.assertEqual((self.old / 'z').read_bytes(), b'changed')


if __name__ == '__main__':
    unittest.main()
