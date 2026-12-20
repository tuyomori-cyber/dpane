"""Exploratory isolated probes, not a production implementation or acceptance test."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import installation_install
import installation_registry
import tests.test_formal_installation as formal_tests


class PolicyProbe(unittest.TestCase):
    def setUp(self):
        self.fixture = formal_tests.FormalInstallationTests('test_uninstall_removes_recorded_versions_and_preserves_settings')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.home = self.fixture.home
        self.installer = installation_install.FormalInstaller(self.fixture.payload, self.fixture.entry)

    def test_group_writable_shared_parents_lifecycle(self):
        local = self.home / '.local'; local.mkdir(mode=0o700)
        for name in ('lib', 'bin'):
            path = local / name; path.mkdir(mode=0o775); path.chmod(0o775)
        self.installer.install('1.0')
        config = self.home / '.config'; config.mkdir(mode=0o700)
        settings = config / 'dpane'; settings.mkdir(mode=0o700)
        (settings/'keep').write_text('user data')
        neighbor = local/'bin/other-app'; neighbor.write_text('keep')
        self.fixture._update_candidate(self.installer, '1.1')
        with patch.object(self.installer, '_remove_entry_tree', side_effect=OSError('injected')):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        self.installer.resume_unstarted_uninstall()
        self.assertEqual((settings/'keep').read_text(), 'user data')
        self.assertEqual(neighbor.read_text(), 'keep')
        self.assertEqual((local/'lib').stat().st_mode & 0o777, 0o775)

    def test_pending_candidate_uninstall_without_registering_candidate(self):
        data = Path(self.fixture.tmp.name) / 'data'
        apps = data / 'applications'
        apps.mkdir(parents=True, mode=0o700)
        self.installer.install('1.0', candidate_required=True)
        with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
            before = {name: handle.read(name)[0] for name in handle.names()}
            self.assertEqual(handle.mime_names(), set())
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data),
                                     'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test'}):
            self.installer.uninstall()
        with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.COMMITTED})
            self.assertEqual(handle.mime_names(), set())
        self.assertFalse((self.home/'.local/bin/dpane').exists())
        self.assertFalse((apps / 'io.github.tuyomori_cyber.Dpane.desktop').exists())
        self.assertEqual(set(before), {'operation.committed', 'operation.candidate-pending'})


if __name__ == '__main__':
    unittest.main()
