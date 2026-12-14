import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_paths as paths


class InstallationPathsTests(unittest.TestCase):
    def test_account_home_ignores_environment(self):
        with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir='/home/test user')), \
             patch.dict(os.environ, {'HOME': '/tmp/other', 'XDG_STATE_HOME': '/tmp/custom'}):
            self.assertEqual(paths.management_directory(), Path('/home/test user/.local/state/dpane-installation'))

    def test_missing_or_invalid_home_fails(self):
        with patch.object(paths.pwd, 'getpwuid', side_effect=KeyError):
            with self.assertRaises(paths.InstallationPathError):
                paths.management_directory()
        for home in ('', 'relative', '/tmp/\0bad'):
            with self.subTest(home=home), patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=home)):
                with self.assertRaises(paths.InstallationPathError):
                    paths.management_directory()


class ExistingManagementDirectoryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.directory = self.home / '.local/state/dpane-installation'
        self.directory.mkdir(parents=True, mode=0o700)
        (self.home / '.local').chmod(0o700)
        (self.home / '.local/state').chmod(0o700)
        self.directory.chmod(0o700)
        self.account = patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(self.home)))
        self.account.start()
        self.addCleanup(self.account.stop)

    def test_opens_fixed_directory_ignoring_environment(self):
        with patch.dict(os.environ, {'HOME': '/elsewhere', 'XDG_STATE_HOME': '/elsewhere/state'}):
            fd = paths.open_management_directory()
        try:
            self.assertEqual(os.fstat(fd).st_ino, self.directory.stat().st_ino)
        finally:
            os.close(fd)

    def test_rejects_links_permissions_and_missing_directory(self):
        self.directory.chmod(0o755)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.chmod(0o700)
        (self.home / '.local').chmod(0o722)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        (self.home / '.local').chmod(0o700)
        self.directory.rmdir()
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()
        self.directory.unlink()
        state = self.home / '.local/state'
        state.rmdir()
        state.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(paths.InstallationPathError):
            paths.open_management_directory()


if __name__ == '__main__':
    unittest.main()
