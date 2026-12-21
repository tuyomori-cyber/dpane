"""Isolated direct removal of an unstarted candidate registration."""
import errno
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import installation_install
import installation_registry as registry
import mime_recovery
import tests.test_formal_installation as formal_tests


class CandidatePendingUninstallTests(unittest.TestCase):
    def setUp(self):
        self.fixture = formal_tests.FormalInstallationTests('test_uninstall_removes_recorded_versions_and_preserves_settings')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.home = self.fixture.home
        self.root = Path(self.fixture.tmp.name)
        self.data = self.root / 'data'
        self.apps = self.data / 'applications'
        self.apps.mkdir(parents=True, mode=0o700)
        self.env = patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(self.data),
                                           'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.installer = installation_install.FormalInstaller(self.fixture.payload, self.fixture.entry)
        self.installer.install('1.0', candidate_required=True)

    def _assert_removed(self):
        self.assertFalse((self.home / '.local/bin/dpane').exists())
        self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED})
            self.assertEqual(handle.mime_names(), set())

    def test_direct_uninstall_preserves_user_data(self):
        neighbor = self.apps / 'other.desktop'
        neighbor.write_text('keep')
        self.assertEqual(self.installer.uninstall(), 'no-candidate')
        self._assert_removed()
        self.assertEqual(neighbor.read_text(), 'keep')

    def test_direct_uninstall_when_applications_directory_is_absent(self):
        self.apps.rmdir()
        self.assertEqual(self.installer.uninstall(), 'no-candidate')
        self._assert_removed()
        self.assertFalse(self.apps.exists())

    def test_candidate_parent_lookup_failure_preserves_records_and_retries(self):
        self.apps.rmdir()
        with registry.acquire(mime_recovery=True, shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        original = os.lstat
        def fail_lookup(path, *args, **kwargs):
            if os.fspath(path) == str(self.apps):
                raise OSError(errno.EIO, 'injected candidate parent failure')
            return original(path, *args, **kwargs)
        with patch.object(installation_install.os, 'lstat', side_effect=fail_lookup):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                self.installer.uninstall()
        self.assertIn(str(self.apps), str(stopped.exception))
        self.assertIn('injected candidate parent failure', str(stopped.exception))
        self.assertFalse(self.apps.exists())
        self.assertTrue((self.home / '.local/bin/dpane').exists())
        with registry.acquire(mime_recovery=True, shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        self.assertEqual(self.installer.uninstall(), 'no-candidate')
        self._assert_removed()

    def test_independent_admin_uninstalls_unstarted_candidate(self):
        admin = self.fixture._independent_admin()
        result = subprocess.run([str(admin / 'dpane-admin'), 'uninstall'], cwd=self.home,
                                env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_removed()

    def test_process_exit_after_candidate_marker_removal_resumes(self):
        admin = self.fixture._independent_admin() / 'dpane-admin'
        source = admin.read_text()
        hook = ("import installation_registry, os\n"
                "real_remove = installation_registry.RegistryHandle.remove\n"
                "def injected(handle, name, expected):\n"
                "    real_remove(handle, name, expected)\n"
                "    if name == installation_registry.CANDIDATE_PENDING and "
                "os.environ.get('DPANE_TEST_EXIT') == '1': os._exit(73)\n"
                "installation_registry.RegistryHandle.remove = injected\n")
        admin.write_text(source.replace("if __name__ == '__main__':", hook + "\nif __name__ == '__main__':"))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', DPANE_TEST_EXIT='1')
        first = subprocess.run([str(admin), 'uninstall'], cwd=self.home, env=env,
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(first.returncode, 73, first.stderr)
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_CANCEL})
        env['DPANE_TEST_EXIT'] = '0'
        resumed = subprocess.run([str(admin), 'uninstall'], cwd=self.home, env=env,
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self._assert_removed()

    def test_k4_like_group_writable_state_preserves_mime_and_settings(self):
        for path in (self.home / '.local/lib', self.home / '.local/bin', self.apps):
            path.chmod(0o775)
        config = self.root / 'config'
        config.mkdir(mode=0o700)
        mime = config / 'mimeapps.list'
        mime.write_bytes(b'[Added Associations]\ntext/plain=editor.desktop;\n')
        mime.chmod(0o664)
        settings = config / 'dpane'
        settings.mkdir(mode=0o700)
        (settings / 'settings.json').write_text('{"startupPaneCount":3}')
        before = mime.read_bytes()
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}):
            self.installer.uninstall()
        self._assert_removed()
        self.assertEqual(mime.read_bytes(), before)
        self.assertEqual(mime.stat().st_mode & 0o777, 0o664)
        self.assertEqual((settings / 'settings.json').read_text(), '{"startupPaneCount":3}')

    def test_candidate_collision_stops_without_deleting(self):
        foreign = self.apps / mime_recovery.DESKTOP_ID
        foreign.write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            self.installer.uninstall()
        self.assertEqual(foreign.read_text(), 'foreign')
        self.assertTrue((self.home / '.local/bin/dpane').exists())
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_PENDING})

    def test_partial_candidate_journal_stops_without_deleting(self):
        with registry.acquire(mime_recovery=True) as handle:
            handle.create(registry.DESKTOP_PREPARE, b'{"partial":true}\n')
        with self.assertRaises(installation_install.InstallationError):
            self.installer.uninstall()
        self.assertTrue((self.home / '.local/bin/dpane').exists())
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.mime_names(), {registry.DESKTOP_PREPARE})
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_PENDING})

    def test_resume_after_marker_removed_before_uninstall_record(self):
        original = registry.RegistryHandle.create
        def interrupted(handle, name, data):
            if name == registry.PENDING:
                raise OSError('injected interruption')
            return original(handle, name, data)
        with patch.object(registry.RegistryHandle, 'create', new=interrupted):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_CANCEL})
        self.installer.uninstall()
        self._assert_removed()

    def test_resume_after_cancel_intent_before_marker_removal(self):
        original = registry.RegistryHandle.remove
        def interrupted(handle, name, expected):
            if name == registry.CANDIDATE_PENDING:
                raise OSError('injected interruption')
            return original(handle, name, expected)
        with patch.object(registry.RegistryHandle, 'remove', new=interrupted):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_PENDING,
                                              registry.CANDIDATE_CANCEL})
        self.installer.uninstall()
        self._assert_removed()

    def test_resume_after_uninstall_record_before_forwarder_record(self):
        original = registry.RegistryHandle.create
        def interrupted(handle, name, data):
            if name == registry.UNINSTALL_FORWARDER:
                raise OSError('injected interruption')
            return original(handle, name, data)
        with patch.object(registry.RegistryHandle, 'create', new=interrupted):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.CANDIDATE_CANCEL, registry.PENDING})
        self.installer.uninstall()
        self._assert_removed()

    def test_late_candidate_creation_preserves_unknown_and_records(self):
        original = registry.RegistryHandle.create
        foreign = self.apps / mime_recovery.DESKTOP_ID
        def introduce(handle, name, data):
            original(handle, name, data)
            if name == registry.CANDIDATE_CANCEL:
                foreign.write_text('foreign')
        with patch.object(registry.RegistryHandle, 'create', new=introduce):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        self.assertEqual(foreign.read_text(), 'foreign')
        self.assertTrue((self.home / '.local/bin/dpane').exists())
        with registry.acquire(mime_recovery=True) as handle:
            self.assertIn(registry.CANDIDATE_CANCEL, handle.names())

    def test_absent_applications_created_during_uninstall_stops(self):
        self.apps.rmdir()
        original = registry.RegistryHandle.create
        def introduce(handle, name, data):
            original(handle, name, data)
            if name == registry.CANDIDATE_CANCEL:
                self.apps.mkdir(mode=0o700)
                (self.apps / 'foreign.desktop').write_text('keep')
        with patch.object(registry.RegistryHandle, 'create', new=introduce):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        self.assertEqual((self.apps / 'foreign.desktop').read_text(), 'keep')
        self.assertTrue((self.home / '.local/bin/dpane').exists())

    def test_resume_normal_uninstall_after_cancel_intent_removed(self):
        with patch.object(self.installer, '_remove_entry_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
        with registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED, registry.PENDING,
                                              registry.UNINSTALL_FORWARDER})
        self.installer.resume_unstarted_uninstall()
        self._assert_removed()


if __name__ == '__main__':
    unittest.main()
