"""Isolated menu journal tests; no user desktop registration."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import installation_install
import installation_registry as registry
import menu_registration
import tests.test_formal_installation as formal_tests


class MenuRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = formal_tests.FormalInstallationTests('test_uninstall_removes_recorded_versions_and_preserves_settings')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = Path(self.fixture.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.environment = patch.dict(os.environ, {'HOME': str(self.fixture.home),
                                                    'XDG_DATA_HOME': str(self.data)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.installer = installation_install.FormalInstaller(self.fixture.payload, self.fixture.entry)
        self.installer.install('1.0')

    def test_registers_owned_menu_without_mime_declaration(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
            menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        self.assertTrue(item.is_file())
        self.assertNotIn(b'MimeType=', item.read_bytes())
        with registry.acquire(shared=True) as handle:
            menu_registration.verify(handle)
        item.write_text('foreign change')
        with registry.acquire(shared=True) as handle:
            with self.assertRaises(menu_registration.MenuError):
                menu_registration.verify(handle)
        self.assertEqual(item.read_text(), 'foreign change')

    def test_unknown_existing_name_is_not_adopted(self):
        apps = self.data / 'applications'
        apps.mkdir(mode=0o700)
        item = apps / menu_registration.DESKTOP_ID
        item.write_text('keep')
        with registry.acquire(menu_recovery=True) as handle:
            with self.assertRaises(menu_registration.MenuError):
                menu_registration.register(handle)
            self.assertEqual(handle.menu_names(), set())
        self.assertEqual(item.read_text(), 'keep')

    def test_modified_menu_stops_update_before_pending_record(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        item.write_text('foreign change')
        self.fixture._candidate('1.1')
        with self.assertRaises(installation_install.InstallationError):
            self.installer.update('1.1')
        self.assertEqual(item.read_text(), 'foreign change')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {registry.COMMITTED})

    def test_interruption_after_creation_preserves_unverified_item(self):
        original = registry.RegistryHandle.create
        def interrupted(handle, name, data):
            if name == registry.MENU_METADATA:
                raise OSError('injected interruption')
            return original(handle, name, data)
        with registry.acquire(menu_recovery=True) as handle:
            with patch.object(registry.RegistryHandle, 'create', new=interrupted):
                with self.assertRaises(OSError):
                    menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        original_bytes = item.read_bytes()
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        with registry.acquire(menu_recovery=True) as handle:
            with self.assertRaises(FileExistsError):
                menu_registration.register(handle)
        self.assertEqual(item.read_bytes(), original_bytes)

    def test_remove_resumes_after_interruption_and_preserves_neighbors(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        neighbor = item.with_name('other.desktop')
        neighbor.write_text('keep')
        with registry.acquire(menu_recovery=True) as handle:
            with patch.object(handle, 'remove_menu', side_effect=OSError('interrupted')):
                with self.assertRaises(OSError):
                    menu_registration.remove(handle)
        self.assertFalse(item.exists())
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        with registry.acquire(menu_recovery=True) as handle:
            self.assertTrue(menu_registration.remove(handle))
            self.assertEqual(handle.menu_names(), set())
        self.assertEqual(neighbor.read_text(), 'keep')

    def test_remove_resumes_after_metadata_cleanup(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
        original = registry.RegistryHandle.remove_menu
        def interrupted(handle, name, expected):
            if name == registry.MENU_PREPARE:
                raise OSError('interrupted')
            return original(handle, name, expected)
        with registry.acquire(menu_recovery=True) as handle:
            with patch.object(registry.RegistryHandle, 'remove_menu', new=interrupted):
                with self.assertRaises(OSError):
                    menu_registration.remove(handle)
            self.assertEqual(handle.menu_names(), {registry.MENU_PREPARE, registry.MENU_REMOVE})
        with registry.acquire(menu_recovery=True) as handle:
            self.assertTrue(menu_registration.remove(handle))
            self.assertEqual(handle.menu_names(), set())

    def test_process_exit_after_menu_removal_resumes_uninstall(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        admin = self.fixture._independent_admin() / 'dpane-admin'
        source = admin.read_text()
        hook = ("import installation_registry, os\n"
                "real_remove_menu = installation_registry.RegistryHandle.remove_menu\n"
                "def injected(handle, name, expected):\n"
                "    if name == installation_registry.MENU_METADATA and "
                "os.environ.get('DPANE_TEST_EXIT') == '1': os._exit(73)\n"
                "    return real_remove_menu(handle, name, expected)\n"
                "installation_registry.RegistryHandle.remove_menu = injected\n")
        admin.write_text(source.replace("if __name__ == '__main__':", hook + "\nif __name__ == '__main__':"))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', DPANE_TEST_EXIT='1')
        first = subprocess.run([str(admin), 'uninstall'], cwd=self.fixture.home, env=env,
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(first.returncode, 73, first.stderr)
        self.assertFalse(item.exists())
        with registry.acquire(menu_recovery=True) as handle:
            self.assertIn(registry.MENU_REMOVE, handle.menu_names())
        env['DPANE_TEST_EXIT'] = '0'
        resumed = subprocess.run([str(admin), 'uninstall'], cwd=self.fixture.home, env=env,
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertFalse((self.fixture.home / '.local/bin/dpane').exists())

    def test_remove_preserves_menu_changed_after_intent(self):
        with registry.acquire(menu_recovery=True) as handle:
            menu_registration.register(handle)
        item = self.data / 'applications' / menu_registration.DESKTOP_ID
        with registry.acquire(menu_recovery=True) as handle:
            real_create = handle.create
            def change_after_intent(name, data):
                real_create(name, data)
                if name == registry.MENU_REMOVE:
                    item.write_text('external change')
            with patch.object(handle, 'create', side_effect=change_after_intent):
                with self.assertRaises(menu_registration.MenuError):
                    menu_registration.remove(handle)
        self.assertEqual(item.read_text(), 'external change')

    def test_explicit_candidate_preserves_menu_and_default_until_requested(self):
        import candidate_desktop
        import candidate_default_probe
        import mime_recovery
        config = self.root / 'config'
        empty = self.root / 'empty'
        cache = self.root / 'cache'
        for path in (config, empty, cache):
            path.mkdir(mode=0o700)
        apps = self.data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(config), 'XDG_CONFIG_DIRS': str(empty),
               'XDG_DATA_DIRS': str(empty), 'XDG_CACHE_HOME': str(cache),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated'}
        with patch.dict(os.environ, env), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            with registry.acquire(menu_recovery=True) as handle:
                menu_registration.register(handle)
            menu = apps / menu_registration.DESKTOP_ID
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertFalse((apps / 'dpane.desktop').exists())
            with patch.object(candidate_desktop, '_create', side_effect=OSError('interrupted')):
                with self.assertRaises(installation_install.InstallationError):
                    self.installer.register_candidate()
            with registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {registry.DESKTOP_PREPARE})
            self.installer.register_candidate()
            self.assertTrue(menu.exists())
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            original_menu = menu.read_bytes()
            menu.write_text('external menu change')
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            menu.write_bytes(original_menu)
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            menu.write_text('external menu change')
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            with self.assertRaises(installation_install.InstallationError):
                self.installer.uninstall()
            self.assertEqual(menu.read_text(), 'external menu change')
            menu.write_bytes(original_menu)
            self.assertEqual(self.installer.uninstall(), 'candidate-restored')
            self.assertFalse(menu.exists())
            self.assertFalse((apps / 'dpane.desktop').exists())
            self.installer.reinstall('1.0', basic_required=True)
            self.assertTrue(menu.exists())
            self.installer.register_candidate()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertEqual(self.installer.uninstall(), 'candidate-restored')


if __name__ == '__main__':
    unittest.main()
