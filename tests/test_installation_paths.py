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


if __name__ == '__main__':
    unittest.main()
