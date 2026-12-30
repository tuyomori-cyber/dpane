import hashlib
import errno
import os
from pathlib import Path
import subprocess
import importlib.util
import shutil
import tempfile
import unittest
import warnings
import json
import io
import contextlib
from types import SimpleNamespace
from unittest.mock import patch

import installation_install
import installation_entry
import installation_launch
import installation_operation
import installation_registry
import installation_paths
import mime_recovery


class FormalInstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir(mode=0o700)
        self.payload = Path(self.tmp.name) / 'payload'
        self.entry = Path(self.tmp.name) / 'entry'
        self.payload.mkdir(mode=0o700)
        self.entry.mkdir(mode=0o700)
        self._candidate('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n')
        (self.entry / 'dpane-entry').write_text('#!/usr/bin/python3\n')
        for path in (self.payload / 'dpane', self.entry / 'dpane-entry'):
            path.chmod(0o700)
        account = patch.object(installation_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start()
        self.addCleanup(account.stop)
        # The sandbox maps system ancestors to a non-root overflow UID.  Keep
        # the production ownership checks and model their real root ownership.
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_paths.os, 'fstat',
                             new=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_paths.os, 'stat',
                                  new=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start()
        stat_patch.start()
        self.addCleanup(fstat.stop)
        self.addCleanup(stat_patch.stop)

    def _candidate(self, version):
        path = self.payload / 'candidate-requirements.json'
        path.write_text(json.dumps({'schema': 1, 'entry_format': 1, 'record_format': 1,
                                    'payload_abi': 1, 'admin_format': 1, 'version': version}))
        path.chmod(0o600)

    def test_admin_failure_guides_inspection_without_choosing_recovery(self):
        from dpane_rebind import rebind_manager
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('failure_guidance_admin', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        for command, target, exception in (
            ('resume-published-update', 'installation_install.FormalInstaller.resume_published_update',
             installation_install.InstallationError('模擬読取障害')),
            ('restore-default-file-manager', 'mime_recovery.restore',
             mime_recovery.MimeRecoveryError('模擬読取障害')),
        ):
            with self.subTest(command=command), patch('sys.argv', ['dpane-admin', command]), \
                    patch('dpane_rebind.rebind_manager.is_new', return_value=False), \
                    patch(target, side_effect=exception), contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(admin.main(), 3)
            self.assertIn(command, output.getvalue())
            self.assertIn('模擬読取障害', output.getvalue())
            self.assertIn('inspect', output.getvalue())
            self.assertIn('安全な再開方法を確認', output.getvalue())
        with patch('sys.argv', ['dpane-admin', 'set-default-file-manager']), \
                patch('dpane_rebind.rebind_manager.is_new', return_value=True), \
                patch('dpane_rebind.rebind_manager.perform',
                      side_effect=rebind_manager.ManagerError('対象が競合')), \
                patch('mime_recovery._target_directory', return_value=str(self.home / '.config')), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(admin.main(), 3)
        self.assertIn('対象が競合', output.getvalue())
        self.assertIn(str(self.home / '.config/mimeapps.list'), output.getvalue())
        self.assertIn('inspect', output.getvalue())

    def test_admin_settings_copy_failure_reports_partial_output_and_preserves_it(self):
        import installation_settings
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        source = self.home / 'old-dpane'
        source.mkdir(mode=0o700)
        original = source / 'settings.json'
        original.write_text('{"scale":110}', encoding='utf-8')
        original.chmod(0o600)
        destination = self.home / '.config/dpane/settings.json'
        destination.parent.parent.mkdir(mode=0o700, exist_ok=True)
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('settings_failure_admin', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        original_fsync = os.fsync
        def fail_destination_file(fd):
            if destination.exists() and os.fstat(fd).st_ino == destination.stat().st_ino:
                raise OSError(errno.EIO, '模擬同期障害')
            return original_fsync(fd)
        with patch('sys.argv', ['dpane-admin', 'migrate-settings', '--from-dir', str(source)]), \
                patch.object(installation_settings.os, 'fsync', side_effect=fail_destination_file), \
                contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(admin.main(), 3)
        self.assertIn('模擬同期障害', output.getvalue())
        self.assertIn('途中まで作成された設定', output.getvalue())
        self.assertEqual(destination.read_text(), original.read_text())
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.copy_explicit(source, destination.parent)
        self.assertEqual(destination.read_text(), original.read_text())

    def _update_candidate(self, installer, version):
        self._candidate(version)
        return installer.update(version)

    def test_uninstall_removes_recorded_versions_and_preserves_settings(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        settings = self.home / '.config' / 'dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        neighbor = self.home / '.local/lib/dpane/unrelated'
        neighbor.write_text('keep')
        self.assertEqual(installer.uninstall(), 'no-candidate')
        self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())
        self.assertFalse((self.home / '.local/lib/dpane/entry').exists())
        self.assertFalse((self.home / '.local/bin/dpane').exists())
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        self.assertEqual(neighbor.read_text(), 'keep')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'uninstall')
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_lifecycle_preserves_private_group_writable_shared_parents(self):
        local = self.home / '.local'
        local.mkdir(mode=0o700)
        for name in ('lib', 'bin'):
            (local / name).mkdir(mode=0o700)
            (local / name).chmod(0o775)
        neighbor = local / 'bin' / 'other-app'
        neighbor.write_text('preserve')
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        with patch.object(installer, '_remove_entry_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        installer.resume_unstarted_uninstall()
        self.assertEqual(neighbor.read_text(), 'preserve')
        for name in ('lib', 'bin'):
            self.assertEqual((local / name).stat().st_mode & 0o777, 0o775)

    def test_install_rejects_known_other_group_member_and_preserves_files(self):
        local = self.home / '.local'
        local.mkdir(mode=0o700)
        lib = local / 'lib'
        lib.mkdir(mode=0o700)
        lib.chmod(0o775)
        neighbor = lib / 'other-app'
        neighbor.write_text('preserve')
        other = SimpleNamespace(pw_gid=lib.stat().st_gid, pw_uid=os.getuid() + 1)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        with patch.object(installation_paths.pwd, 'getpwall', return_value=[other]):
            with self.assertRaises(installation_install.InstallationError):
                installer.install('1.0')
        self.assertEqual(neighbor.read_text(), 'preserve')
        self.assertFalse((lib / 'dpane').exists())

    def test_group_writable_distribution_directories_are_copied_privately(self):
        self.payload.chmod(0o775)
        self.entry.chmod(0o775)
        nested = self.payload / 'resources'
        nested.mkdir(mode=0o700)
        nested.chmod(0o775)
        resource = nested / 'data'
        resource.write_text('preserve')
        resource.chmod(0o600)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installed = self.home / '.local/lib/dpane/runtime/versions/1.0/resources'
        self.assertEqual(installed.stat().st_mode & 0o777, 0o700)
        self.assertEqual((installed / 'data').read_text(), 'preserve')
        self.assertEqual(nested.stat().st_mode & 0o777, 0o775)

    def test_distribution_with_other_group_writer_is_not_adopted(self):
        self.payload.chmod(0o775)
        other = SimpleNamespace(pw_gid=self.payload.stat().st_gid, pw_uid=os.getuid() + 1)
        with patch.object(installation_paths.pwd, 'getpwall', return_value=[other]):
            with self.assertRaises(installation_install.InstallationError):
                installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        self.assertTrue((self.payload / 'dpane').exists())
        self.assertFalse((self.home / '.local').exists())

    def test_update_preserves_group_writable_existing_settings(self):
        config = self.home / '.config'
        config.mkdir(mode=0o700)
        settings_dir = config / 'dpane'
        settings_dir.mkdir(mode=0o700)
        settings_dir.chmod(0o775)
        settings = settings_dir / 'settings.json'
        settings.write_text('{"startupPaneCount":3}')
        settings.chmod(0o664)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install('1.0')
            self._update_candidate(installer, '1.1')
        self.assertEqual(settings.read_text(), '{"startupPaneCount":3}')
        self.assertEqual(settings.stat().st_mode & 0o777, 0o664)
        self.assertEqual(settings_dir.stat().st_mode & 0o777, 0o775)

    def test_basic_install_creates_menu_without_mime_and_uninstalls(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            item = data / 'applications' / menu_registration.DESKTOP_ID
            self.assertTrue(item.exists())
            self.assertNotIn(b'MimeType=', item.read_bytes())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.mime_names(), set())
                menu_registration.verify(handle)
            self.assertEqual(installer.uninstall(), 'no-candidate')
            self.assertFalse(item.exists())
            installer.reinstall('1.0', basic_required=True)
            self.assertTrue(item.exists())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.mime_names(), set())

    def test_changed_entry_requires_removal_before_same_version_reinstall(self):
        """Isolated pre-release transition, not a procedure for an unverified installation."""
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        settings = self.home / '.config/dpane'
        settings.parent.mkdir(mode=0o700)
        settings.mkdir(mode=0o700)
        saved = settings / 'settings.json'
        saved.write_text('{"uiScale":100}\n')
        saved.chmod(0o600)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installed_entry = self.home / '.local/lib/dpane/entry/dpane-entry'
            previous = installed_entry.read_bytes()
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.0')
            entry = self.entry / 'dpane-entry'
            entry.write_bytes(entry.read_bytes() + b'# changed entry\n')
            self._candidate('1.1')
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
            self.assertEqual(installed_entry.read_bytes(), previous)
            self.assertEqual(saved.read_text(), '{"uiScale":100}\n')
            self.assertEqual(installer.uninstall(), 'no-candidate')
            self._candidate('1.0')
            installer.reinstall('1.0', basic_required=True)
            self.assertEqual(installed_entry.read_bytes(), entry.read_bytes())
            self.assertEqual(saved.read_text(), '{"uiScale":100}\n')

    def test_basic_menu_lookup_failure_preserves_state_and_resumes(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        neighbor = data / 'other-app'
        neighbor.write_text('keep')
        applications = data / 'applications'
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True)
        (settings / 'keep').write_text('user data')
        original = os.lstat
        def fail_lookup(path, *args, **kwargs):
            if os.fspath(path) == str(applications):
                raise OSError(errno.EIO, 'injected menu lookup failure')
            return original(path, *args, **kwargs)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            with patch.object(menu_registration.os, 'lstat', side_effect=fail_lookup):
                with self.assertRaises(installation_install.InstallationError) as stopped:
                    installer.install_basic('1.0')
            self.assertIn(str(applications), str(stopped.exception))
            self.assertIn('injected menu lookup failure', str(stopped.exception))
            self.assertFalse(applications.exists())
            self.assertEqual(neighbor.read_text(), 'keep')
            self.assertEqual((settings / 'keep').read_text(), 'user data')
            with installation_registry.acquire(shared=True, menu_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.BASIC_PENDING})
                self.assertEqual(handle.menu_names(), set())
            installer.resume_basic_menu()
            self.assertTrue((applications / menu_registration.DESKTOP_ID).is_file())
            self.assertEqual(neighbor.read_text(), 'keep')
            self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_menu_parent_dangling_link_is_not_treated_as_missing(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        applications = data / 'applications'
        applications.symlink_to('missing-target')
        with self.assertRaises(installation_paths.InstallationPathError):
            menu_registration._prepare_apps(applications)
        self.assertEqual(os.readlink(applications), 'missing-target')
        self.assertFalse((data / 'missing-target').exists())

    def test_uninstall_resyncs_menu_parent_after_removal_sync_failure(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True)
        (settings / 'keep').write_text('user data')
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            applications = data / 'applications'
            target = applications / menu_registration.DESKTOP_ID
            neighbor = applications / 'other.desktop'
            neighbor.write_bytes(b'other application')
            apps_info = applications.stat()
            sync = os.fsync
            def fail_sync(fd):
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) == (apps_info.st_dev, apps_info.st_ino):
                    raise OSError(errno.EIO, 'injected menu parent sync failure')
                return sync(fd)
            with patch.object(menu_registration.os, 'fsync', side_effect=fail_sync):
                with self.assertRaises(installation_install.InstallationError) as stopped:
                    installer.uninstall()
            self.assertIn('injected menu parent sync failure', str(stopped.exception))
            self.assertIn(str(applications), str(stopped.exception))
            self.assertFalse(target.exists())
            with installation_registry.acquire(shared=True, menu_recovery=True) as handle:
                records = {name: handle.read(name) for name in handle.names() | handle.menu_names()}
                self.assertIn(installation_registry.MENU_REMOVE, handle.menu_names())
            with patch.object(menu_registration.os, 'fsync', side_effect=fail_sync):
                with self.assertRaises(installation_install.InstallationError) as stopped:
                    installer.uninstall()
            self.assertIn('injected menu parent sync failure', str(stopped.exception))
            self.assertIn(str(applications), str(stopped.exception))
            with installation_registry.acquire(shared=True, menu_recovery=True) as handle:
                self.assertEqual({name: handle.read(name) for name in handle.names() | handle.menu_names()}, records)
            self.assertTrue((self.home / '.local/lib/dpane/runtime').exists())
            self.assertEqual((settings / 'keep').read_text(), 'user data')
            installer.uninstall()
            self.assertFalse(target.exists())
            self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())
            self.assertEqual((settings / 'keep').read_text(), 'user data')
            self.assertEqual(neighbor.read_bytes(), b'other application')

    def test_uninstall_menu_disappearing_after_open_preserves_removal_journal(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            target = data / 'applications' / menu_registration.DESKTOP_ID
            original_create = installation_registry.RegistryHandle.create
            original_stat = os.stat
            armed = [False]
            def create(handle, name, value):
                result = original_create(handle, name, value)
                if name == installation_registry.MENU_REMOVE:
                    armed[0] = True
                return result
            def disappear(name, *args, **kwargs):
                if armed[0] and os.fspath(name) == menu_registration.DESKTOP_ID and kwargs.get('dir_fd') is not None:
                    armed[0] = False
                    os.unlink(name, dir_fd=kwargs['dir_fd'])
                    raise FileNotFoundError(errno.ENOENT, 'injected removed after open')
                return original_stat(name, *args, **kwargs)
            with patch.object(installation_registry.RegistryHandle, 'create', new=create), \
                    patch.object(installation_launch.os, 'stat', side_effect=disappear):
                with self.assertRaises(installation_install.InstallationError) as stopped:
                    installer.uninstall()
            self.assertIn('injected removed after open', str(stopped.exception))
            self.assertFalse(target.exists())
            self.assertTrue((self.home / '.local/lib/dpane/runtime').exists())
            with installation_registry.acquire(shared=True, menu_recovery=True) as handle:
                self.assertIn(installation_registry.MENU_REMOVE, handle.menu_names())
                self.assertIn(installation_registry.MENU_PREPARE, handle.menu_names())
                self.assertIn(installation_registry.MENU_METADATA, handle.menu_names())
            installer.uninstall()
            self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())

    def test_basic_install_preserves_implicit_default_after_cache_refresh(self):
        import menu_registration
        root = Path(self.tmp.name)
        config, data, system, cache = (root / name for name in ('config', 'data', 'system', 'cache'))
        for directory in (config, data, system, cache):
            directory.mkdir(mode=0o700)
        system_apps = system / 'applications'
        system_apps.mkdir(mode=0o700)
        (system_apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                                  'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        unrelated = config / 'other-settings'
        unrelated.write_text('keep')
        env = dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(config),
                   XDG_CONFIG_DIRS=str(system), XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(system),
                   XDG_CACHE_HOME=str(cache), XDG_CURRENT_DESKTOP='XFCE', GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-isolated')
        query = ('from gi.repository import Gio; '
                 'app=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                 'print(app.get_id() if app else "none")')
        def default():
            return subprocess.check_output(['/usr/bin/python3', '-I', '-c', query], env=env, text=True).strip()
        subprocess.run(['update-desktop-database', str(system_apps)], env=env, check=True, capture_output=True)
        self.assertEqual(default(), 'other.desktop')
        with patch.dict(os.environ, env, clear=True):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            self.assertEqual(default(), 'other.desktop')
            apps = data / 'applications'
            subprocess.run(['update-desktop-database', str(apps)], env=env, check=True, capture_output=True)
            self.assertEqual(default(), 'other.desktop')
            self.assertTrue((apps / menu_registration.DESKTOP_ID).exists())
            self.assertFalse((config / 'mimeapps.list').exists())
            self.assertEqual(unrelated.read_text(), 'keep')
            self.assertEqual(installer.uninstall(), 'no-candidate')
            subprocess.run(['update-desktop-database', str(apps)], env=env, check=True, capture_output=True)
            self.assertEqual(default(), 'other.desktop')

    def test_basic_install_resumes_before_placement(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            with patch.object(installer, '_populate_initial_install', side_effect=OSError('interrupted')):
                with self.assertRaises(installation_install.InstallationError):
                    installer.install_basic('1.0')
            installer.resume_install()
            self.assertTrue((data / 'applications' / menu_registration.DESKTOP_ID).exists())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.mime_names(), set())

    def _resume_basic_install_at_boundary(self, boundary):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            target = (patch.object(installation_install, '_write_new', side_effect=OSError('interrupted'))
                      if boundary == 'entry' else
                      patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('interrupted')))
            with target, self.assertRaises(installation_install.InstallationError):
                installer.install_basic('1.0')
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertIn(installation_registry.BASIC_PENDING, handle.names())
                self.assertEqual(installation_registry.ENTRY_PLACED in handle.names(), boundary == 'entry')
            installer.resume_install()
            item = data / 'applications' / menu_registration.DESKTOP_ID
            self.assertTrue(item.exists())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.mime_names(), set())

    def test_basic_install_resumes_after_entry_placement(self):
        self._resume_basic_install_at_boundary('entry')

    def test_basic_install_resumes_after_complete_placement(self):
        self._resume_basic_install_at_boundary('complete')

    def test_basic_menu_completion_resumes_after_marker_cleanup_failure(self):
        import menu_registration
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        original = installation_registry.RegistryHandle.remove
        def interrupted(handle, name, expected):
            if name == installation_registry.BASIC_PENDING:
                raise OSError('interrupted')
            return original(handle, name, expected)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_DATA_HOME': str(data)}):
            with patch.object(installation_registry.RegistryHandle, 'remove', new=interrupted):
                with self.assertRaises(installation_install.InstallationError):
                    installer.install_basic('1.0')
            with installation_registry.acquire(menu_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.BASIC_PENDING})
                self.assertEqual(handle.menu_names(), {installation_registry.MENU_PREPARE,
                                                        installation_registry.MENU_METADATA})
            installer.resume_basic_menu()
            self.assertTrue((data / 'applications' / menu_registration.DESKTOP_ID).exists())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})

    def test_independent_admin_installs_basic_menu_without_candidate(self):
        import menu_registration
        root = Path(self.tmp.name)
        shutil.copytree(self.payload, root / 'runtime')
        admin = self._independent_admin()
        data = root / 'data'
        data.mkdir(mode=0o700)
        env = dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(data),
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-isolated',
                   GIO_USE_VFS='local', PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run([str(admin / 'dpane-admin'), 'install', '--version', '1.0'],
                                cwd=self.home, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        item = data / 'applications' / menu_registration.DESKTOP_ID
        self.assertTrue(item.exists())
        self.assertNotIn(b'MimeType=', item.read_bytes())
        self.assertFalse((data / 'applications' / mime_recovery.DESKTOP_ID).exists())
        result = subprocess.run([str(admin / 'dpane-admin'), 'uninstall'], cwd=self.home, env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(item.exists())

    def test_formal_entry_starts_from_private_group_writable_shared_parents(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('group_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        local = self.home / '.local'
        local.mkdir(mode=0o700)
        local.chmod(0o775)
        for name in ('lib', 'bin', 'state'):
            (local / name).mkdir(mode=0o700)
            (local / name).chmod(0o775)
        installation_install.FormalInstaller(self.payload, formal_entry).install('1.0')
        result = subprocess.run([str(local / 'bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME=str(self.home), PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_candidate_registration_with_group_writable_release_parents(self):
        import candidate_default_probe
        local = self.home / '.local'
        local.mkdir(mode=0o700)
        for name in ('lib', 'bin'):
            (local / name).mkdir(mode=0o700)
            (local / name).chmod(0o775)
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        data.chmod(0o775)
        config.chmod(0o775)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        apps.chmod(0o775)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o664)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertEqual(installer.uninstall(), 'candidate-restored')
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertEqual(target.stat().st_mode & 0o777, 0o664)

    def test_gio_default_candidate_lifecycle(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        subprocess.run(['gio', 'mime', 'inode/directory', 'other.desktop'], env=env, check=True,
                       capture_output=True, text=True)
        target = config / 'mimeapps.list'
        original = target.read_bytes()
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertEqual(installer.uninstall(), 'candidate-restored')
            self.assertEqual(target.read_bytes(), original)

    def test_staged_candidate_draft_cancellation_after_reopening_registry(self):
        """Use a disposable pre-existing guard; no product command stages it yet."""
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            current = target.read_bytes() + b'text/plain=unrelated.desktop;\n'
            target.write_bytes(current)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                create = handle.create
                def stop_after_intent(name, data):
                    create(name, data)
                    if name == installation_registry.MIME_MERGE_INTENT:
                        raise OSError('interrupted')
                with patch.object(handle, 'create', side_effect=stop_after_intent):
                    with self.assertRaises(OSError):
                        mime_recovery._stage_candidate_restoration_evidence(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                self.assertFalse(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS)
                mime_recovery._stage_candidate_restoration_evidence(handle)
                unlink = os.unlink
                def stop_after_current(name, *args, **kwargs):
                    unlink(name, *args, **kwargs)
                    if name == installation_registry.MIME_MERGE_CURRENT:
                        raise OSError('interrupted')
                with patch.object(mime_recovery.os, 'unlink', side_effect=stop_after_current):
                    with self.assertRaises(OSError):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                self.assertFalse(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS)
                mime_recovery._stage_candidate_restoration_evidence(handle)
                candidate = apps / 'dpane.desktop'
                parked = apps / 'dpane.desktop.parked'
                marker = mime_recovery._stage_candidate_removal_intent(handle)
                self.assertFalse(json.loads(marker[0])['authorizes_write'])
                self.assertEqual(mime_recovery._observe_candidate_removal_intent(handle), 'present')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                candidate.rename(parked)
                try:
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._observe_candidate_removal_intent(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_candidate_removal_intent(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS,
                                     installation_registry.MIME_MERGE_DRAFT_RECORDS |
                                     {installation_registry.MIME_REMOVE_INTENT})
                    self.assertEqual(target.read_bytes(), current)
                    candidate.write_bytes(parked.read_bytes())
                    candidate.chmod(0o600)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._observe_candidate_removal_intent(handle)
                    candidate.unlink()
                finally:
                    parked.rename(candidate)
                retired = apps / json.loads(marker[0])['retired_name']
                os.link(candidate, retired)
                self.assertEqual(mime_recovery._observe_candidate_removal_intent(handle), 'linked')
                candidate.unlink()
                self.assertEqual(mime_recovery._observe_candidate_removal_intent(handle), 'retired')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_candidate_removal_intent(handle)
                os.link(retired, candidate)
                retired.unlink()
                target.write_bytes(current + b'text/html=other.desktop;\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_candidate_removal_intent(handle)
                target.write_bytes(current)
                mime_recovery._cancel_candidate_removal_intent(handle)
                mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                self.assertFalse(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS)
            self.assertEqual(target.read_bytes(), current)

    def test_guard_proposal_observes_implicit_default_without_registering(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(candidate_default_probe.CandidateProbeError):
                candidate_default_probe.observe('dpane.desktop')
            observed, proposal = candidate_default_probe._observe_guard_proposal('dpane.desktop')
            self.assertEqual(observed['effective_id'], 'other.desktop')
            self.assertIsNone(observed['config'])
            self.assertIn(b'inode/directory=other.desktop;', proposal)
            self.assertFalse(target.exists())
            with patch.object(candidate_default_probe, '_query_effective', return_value='dpane.desktop'):
                with self.assertRaises(candidate_default_probe.CandidateProbeError):
                    candidate_default_probe._observe_guard_proposal('dpane.desktop')
            with patch.object(candidate_default_probe, '_query_effective', side_effect=['other.desktop', 'changed.desktop']):
                with self.assertRaises(candidate_default_probe.CandidateProbeError):
                    candidate_default_probe._observe_guard_proposal('dpane.desktop')
            unrelated = b'[Added Associations]\ntext/plain=unrelated.desktop;\n'
            target.write_bytes(unrelated)
            target.chmod(0o600)
            observed, proposal = candidate_default_probe._observe_guard_proposal('dpane.desktop')
            self.assertEqual(observed['config'], unrelated)
            self.assertIn(unrelated, proposal)
            self.assertEqual(target.read_bytes(), unrelated)
            target.write_bytes(b'[Default Applications]\ninode/directory=another.desktop;\n')
            target.chmod(0o600)
            with self.assertRaises(candidate_default_probe.CandidateProbeError):
                candidate_default_probe._observe_guard_proposal('dpane.desktop')
            target.unlink()
            (config / 'xfce-mimeapps.list').write_bytes(b'')
            with self.assertRaises(candidate_default_probe.CandidateProbeError):
                candidate_default_probe._observe_guard_proposal('dpane.desktop')
            self.assertFalse(target.exists())

    def test_guard_draft_resumes_after_interruption_and_rejects_changes(self):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_plan(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_PLAN:
                            os._exit(95)
                    with patch.object(handle, 'create', side_effect=exit_after_plan):
                        mime_recovery._stage_experimental_guard_draft(handle)
                    os._exit(96)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 95)
                self.assertFalse(target.exists())
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                target.write_bytes(b'[Added Associations]\ntext/plain=unrelated.desktop;\n')
                target.chmod(0o600)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_guard_draft(handle)
                self.assertIn(b'unrelated.desktop', target.read_bytes())
                target.unlink()
                evidence, before, planned = mime_recovery._resume_experimental_guard_draft(handle)
                self.assertFalse(json.loads(evidence)['authorizes_write'])
                self.assertEqual(before, mime_recovery.ABSENT)
                self.assertIn(b'inode/directory=other.desktop;', planned)
                self.assertFalse(target.exists())
                self.assertEqual(mime_recovery._resume_experimental_guard_draft(handle), (evidence, before, planned))
                changed = b'[Added Associations]\ntext/plain=unrelated.desktop;\n'
                target.write_bytes(changed)
                target.chmod(0o600)
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_cancel(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_CANCEL:
                            os._exit(97)
                    with patch.object(handle, 'create', side_effect=exit_after_cancel):
                        mime_recovery._cancel_experimental_guard_draft(handle)
                    os._exit(98)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 97)
                area = self.home / '.local/state' / installation_registry.REGISTRY
                planned_path = area / installation_registry.MIME_GUARD_PLANNED
                planned_path.write_bytes(planned + b'# changed\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertEqual(target.read_bytes(), changed)
                planned_path.write_bytes(planned)
                child = os.fork()
                if child == 0:
                    unlink = os.unlink
                    def exit_after_planned(name, *args, **kwargs):
                        unlink(name, *args, **kwargs)
                        if name == installation_registry.MIME_GUARD_PLANNED:
                            os._exit(99)
                    with patch.object(os, 'unlink', side_effect=exit_after_planned):
                        mime_recovery._cancel_experimental_guard_draft(handle)
                    os._exit(100)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 99)
                self.assertEqual(target.read_bytes(), changed)
                mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertFalse(handle.mime_names())
                self.assertEqual(target.read_bytes(), changed)
                unknown = config / '.dpane-mime-unknown'
                unknown.write_bytes(b'unknown')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._stage_experimental_guard_draft(handle)
                self.assertEqual(unknown.read_bytes(), b'unknown')
                unknown.unlink()
                create = handle.create
                def interrupt_after_plan(name, content):
                    create(name, content)
                    if name == installation_registry.MIME_GUARD_PLAN:
                        raise OSError('interrupted guard draft')
                with patch.object(handle, 'create', side_effect=interrupt_after_plan):
                    with self.assertRaisesRegex(OSError, 'interrupted guard draft'):
                        mime_recovery._stage_experimental_guard_draft(handle)
                newer = changed + b'text/xml=unrelated.desktop;\n'
                target.write_bytes(newer)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertEqual(target.read_bytes(), newer)
                target.write_bytes(changed)
                mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertFalse(handle.mime_names())
                revised = mime_recovery._stage_experimental_guard_draft(handle)
                self.assertEqual(revised[1], changed)
                self.assertIn(changed, revised[2])
                self.assertEqual(mime_recovery._stage_experimental_guard_intent(handle), 'intent')
                self.assertEqual(mime_recovery._stage_experimental_guard_temporary(handle), 'staged')
                mime_recovery._cancel_experimental_guard_temporary(handle)
                mime_recovery._cancel_experimental_guard_intent(handle)
                self.assertEqual(target.read_bytes(), changed)
                mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertFalse(handle.mime_names())
                self.assertEqual(target.read_bytes(), changed)

    def test_absent_guard_publication_resumes_link_without_clobbering_target(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                draft = mime_recovery._stage_experimental_guard_draft(handle)
                self.assertEqual(mime_recovery._stage_experimental_guard_intent(handle), 'intent')
                intent = json.loads(handle.read(installation_registry.MIME_GUARD_INTENT)[0])
                temporary = config / intent['temporary']
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_before_staged(name, content):
                        if name == installation_registry.MIME_GUARD_STAGED:
                            os._exit(105)
                        return create(name, content)
                    with patch.object(handle, 'create', side_effect=exit_before_staged):
                        mime_recovery._stage_experimental_guard_temporary(handle)
                    os._exit(106)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 105)
                self.assertEqual(temporary.read_bytes(), draft[2])
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._stage_experimental_guard_temporary(handle)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_experimental_guard_draft(handle)
                self.assertFalse(target.exists())
                # Fixture cleanup: the experimental code never adopts this file.
                temporary.unlink()
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_staged(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_STAGED:
                            os._exit(101)
                    with patch.object(handle, 'create', side_effect=exit_after_staged):
                        mime_recovery._stage_experimental_guard_temporary(handle)
                    os._exit(102)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 101)
                self.assertEqual(mime_recovery._observe_experimental_guard_application(handle), 'staged')
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_cancel(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_STAGE_CANCEL:
                            os._exit(107)
                    with patch.object(handle, 'create', side_effect=exit_after_cancel):
                        mime_recovery._cancel_experimental_guard_temporary(handle)
                    os._exit(108)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 107)
                temporary.write_bytes(draft[2] + b'# conflict\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_experimental_guard_temporary(handle)
                self.assertTrue(temporary.exists())
                temporary.write_bytes(draft[2])
                child = os.fork()
                if child == 0:
                    unlink = os.unlink
                    def exit_after_temporary(name, *args, **kwargs):
                        unlink(name, *args, **kwargs)
                        if name == temporary.name:
                            os._exit(109)
                    with patch.object(os, 'unlink', side_effect=exit_after_temporary):
                        mime_recovery._cancel_experimental_guard_temporary(handle)
                    os._exit(110)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 109)
                mime_recovery._cancel_experimental_guard_temporary(handle)
                self.assertFalse(temporary.exists())
                mime_recovery._cancel_experimental_guard_intent(handle)
                self.assertEqual(mime_recovery._resume_experimental_guard_draft(handle), draft)
                self.assertEqual(mime_recovery._stage_experimental_guard_intent(handle), 'intent')
                intent = json.loads(handle.read(installation_registry.MIME_GUARD_INTENT)[0])
                temporary = config / intent['temporary']
                self.assertEqual(mime_recovery._stage_experimental_guard_temporary(handle), 'staged')
                target.write_bytes(b'external')
                target.chmod(0o600)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._publish_experimental_guard(handle)
                self.assertEqual(target.read_bytes(), b'external')
                target.unlink()
                temporary.write_bytes(draft[2] + b'# changed\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._publish_experimental_guard(handle)
                self.assertFalse(target.exists())
                temporary.write_bytes(draft[2])
                original_link = os.link
                def collide_at_link(source, destination, *args, **kwargs):
                    target.write_bytes(b'external at publication')
                    target.chmod(0o600)
                    return original_link(source, destination, *args, **kwargs)
                with patch.object(os, 'link', side_effect=collide_at_link):
                    with self.assertRaises(FileExistsError):
                        mime_recovery._publish_experimental_guard(handle)
                self.assertEqual(target.read_bytes(), b'external at publication')
                target.unlink()
                child = os.fork()
                if child == 0:
                    link = os.link
                    def exit_after_link(source, destination, *args, **kwargs):
                        link(source, destination, *args, **kwargs)
                        if destination == 'mimeapps.list':
                            os._exit(103)
                    with patch.object(os, 'link', side_effect=exit_after_link):
                        mime_recovery._publish_experimental_guard(handle)
                    os._exit(104)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 103)
                self.assertEqual(mime_recovery._observe_experimental_guard_application(handle), 'linked')
                self.assertEqual(target.read_bytes(), draft[2])
                self.assertEqual(mime_recovery._publish_experimental_guard(handle), 'published')
                self.assertEqual(candidate_default_probe.observe('dpane.desktop')['effective_id'], 'other.desktop')
                self.assertEqual(target.read_bytes(), draft[2])
                target.write_bytes(draft[2] + b'# external change\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._publish_experimental_guard(handle)
                self.assertTrue(target.read_bytes().endswith(b'# external change\n'))
                target.write_bytes(draft[2])
                with patch.object(candidate_default_probe, '_query_effective', return_value='changed.desktop'):
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._publish_experimental_guard(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self.assertEqual(mime_recovery._publish_experimental_guard(handle), 'published')

    def test_existing_guard_publication_resumes_after_replace(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        original = b'[Added Associations]\ntext/plain=unrelated.desktop;\n'
        target.write_bytes(original)
        target.chmod(0o600)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                draft = mime_recovery._stage_experimental_guard_draft(handle)
                self.assertEqual(draft[1], original)
                self.assertEqual(mime_recovery._stage_experimental_guard_intent(handle), 'intent')
                self.assertEqual(mime_recovery._stage_experimental_guard_temporary(handle), 'staged')
                target.write_bytes(original + b'text/xml=external.desktop;\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._publish_experimental_guard(handle)
                self.assertTrue(target.read_bytes().endswith(b'external.desktop;\n'))
                target.write_bytes(original)
                child = os.fork()
                if child == 0:
                    replace = os.replace
                    def exit_after_replace(*args, **kwargs):
                        replace(*args, **kwargs)
                        os._exit(111)
                    with patch.object(os, 'replace', side_effect=exit_after_replace):
                        mime_recovery._publish_experimental_guard(handle)
                    os._exit(112)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 111)
                self.assertEqual(mime_recovery._observe_experimental_guard_application(handle), 'published')
                self.assertEqual(mime_recovery._publish_experimental_guard(handle), 'published')
                self.assertEqual(target.read_bytes(), draft[2])
                self.assertIn(original, target.read_bytes())
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertEqual(candidate_default_probe.observe('dpane.desktop')['effective_id'], 'other.desktop')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self.assertEqual(mime_recovery._publish_experimental_guard(handle), 'published')

    def _guarded_candidate_desktop(self, existing, late_change=True, finalize=False, interrupt_default=False,
                                   default_draft=False):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        original = b'[Added Associations]\ntext/plain=unrelated.desktop;\n' if existing else None
        if isinstance(default_draft, str) and default_draft.startswith('explicit-lower-'):
            lower = empty / 'mimeapps.list'
            lower.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            lower.chmod(0o600)
        if default_draft in ('explicit-driver', 'explicit-guard-entry', 'explicit-observation', 'explicit-prepare',
                             'explicit-create', 'explicit-create-orphan', 'explicit-plan', 'explicit-plan-partial',
                             'explicit-assoc-intent', 'explicit-assoc-source', 'explicit-apply-active',
                             'explicit-apply-committed', 'explicit-apply-unrecorded', 'explicit-apply-metadata',
                             'explicit-apply-pending', 'explicit-new-full', 'explicit-new-remove',
                             'explicit-driver-resume', 'explicit-maintenance-update', 'explicit-maintenance-prune',
                             'explicit-maintenance-update-full', 'explicit-maintenance-prune-full',
                             'explicit-maintenance-update-before', 'explicit-maintenance-update-after',
                             'explicit-maintenance-prune-before', 'explicit-maintenance-prune-after',
                             'explicit-maintenance-active', 'explicit-maintenance-rearmed',
                             'explicit-maintenance-rearmed-repeat-observe',
                             'explicit-maintenance-rearmed-repeat-committed',
                             'explicit-maintenance-rearmed-repeat-interrupt',
                             'explicit-maintenance-rearmed-repeat-rebind-marker',
                             'explicit-maintenance-rearmed-repeat-rebind-old',
                             'explicit-maintenance-rearmed-repeat-rebind-observation',
                             'explicit-maintenance-rearmed-repeat-rebind-default',
                             'explicit-maintenance-repeat-real-update', 'explicit-maintenance-repeat-real-prune',
                             'explicit-maintenance-repeat-real-update-before', 'explicit-maintenance-repeat-real-update-after',
                             'explicit-maintenance-repeat-real-prune-before', 'explicit-maintenance-repeat-real-prune-after',
                             'explicit-maintenance-repeat-real-update-pending',
                             'explicit-maintenance-repeat-real-update-observation',
                             'explicit-maintenance-rearmed-observe', 'explicit-maintenance-rearmed-observe-prune',
                             'explicit-maintenance-rearmed-interrupt-marker',
                             'explicit-maintenance-rearmed-interrupt-old',
                             'explicit-maintenance-rearmed-interrupt-observation',
                             'explicit-maintenance-rearmed-real-update', 'explicit-maintenance-rearmed-real-prune',
                             'explicit-maintenance-rearmed-real-update-before', 'explicit-maintenance-rearmed-real-update-after',
                             'explicit-maintenance-rearmed-real-prune-before', 'explicit-maintenance-rearmed-real-prune-after',
                             'explicit-maintenance-active-observe', 'explicit-maintenance-active-observe-prune',
                             'explicit-maintenance-active-interrupt'):
            original = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                        b'[Added Associations]\ntext/plain=unrelated.desktop;\n')
        if original is not None:
            target.write_bytes(original)
            target.chmod(0o600)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True), \
                patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            if default_draft == 'explicit-maintenance-active-interrupt':
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                config_before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    committed = handle.read(installation_registry.COMMITTED)
                    layout = installation_paths.release_layout()
                    source = installation_operation.parse(committed[0], parent=layout.parent,
                                                           forwarder_dir=layout.forwarder_dir)
                    retained = dict(source['retained'])
                    retained[source['contract']['version']] = source['runtime_files']
                    value = dict(source, operation='update', contract=dict(source['contract'], version='1.2'),
                                 retained=retained, prune=None, uninstall=None,
                                 previous={'sha256': installation_operation.previous_digest(committed[0])})
                    handle.create(installation_registry.PENDING,
                                  (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode())
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_observation(name, data):
                            create(name, data)
                            if name == installation_registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION:
                                os._exit(223)
                        with patch.object(handle, 'create', side_effect=exit_after_observation):
                            mime_recovery._stage_active_default_maintenance_observation(handle)
                    os._exit(224)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 223)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    saved = mime_recovery._resume_active_default_maintenance_observation(handle)
                    self.assertFalse(json.loads(saved[0])['authorizes_write'])
                    target.write_bytes(config_before.replace(b'dpane.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._cancel_active_default_maintenance_observation(handle)
                    self.assertEqual(handle.read(installation_registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION), saved)
                    target.write_bytes(config_before)
                    mime_recovery._cancel_active_default_maintenance_observation(handle)
                    handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                    self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                return
            if default_draft in ('explicit-maintenance-active-observe', 'explicit-maintenance-active-observe-prune'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                config_before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    committed = handle.read(installation_registry.COMMITTED)
                    layout = installation_paths.release_layout()
                    source = installation_operation.parse(committed[0], parent=layout.parent,
                                                           forwarder_dir=layout.forwarder_dir)
                    names = handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    retained = dict(source['retained'])
                    retained[source['contract']['version']] = source['runtime_files']
                    operations = (
                        dict(source, operation='update', contract=dict(source['contract'], version='1.2'),
                             retained=retained, prune=None, uninstall=None,
                             previous={'sha256': installation_operation.previous_digest(committed[0])}),
                        dict(source, operation='prune', retained={},
                             prune={'version': '1.0', 'files': source['retained']['1.0']}, uninstall=None,
                             previous={'sha256': installation_operation.previous_digest(committed[0])}),
                    )
                    for operation in operations:
                        pending = (json.dumps(operation, sort_keys=True, separators=(',', ':')) + '\n').encode()
                        handle.create(installation_registry.PENDING, pending)
                        self.assertEqual(mime_recovery._observe_active_default_maintenance_pending(handle),
                                         operation['operation'])
                        observation = mime_recovery._stage_active_default_maintenance_observation(handle)
                        self.assertFalse(json.loads(observation[0])['authorizes_write'])
                        target.write_bytes(config_before.replace(b'dpane.desktop;', b'foreign.desktop;'))
                        with self.assertRaises(ValueError):
                            mime_recovery._resume_active_default_maintenance_observation(handle)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                        self.assertEqual(handle.read(installation_registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION), observation)
                        target.write_bytes(config_before)
                        self.assertEqual(mime_recovery._resume_active_default_maintenance_observation(handle), observation)
                        mime_recovery._cancel_active_default_maintenance_observation(handle)
                        handle.create(installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE, committed[0])
                        orphan = handle.read(installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE)
                        with self.assertRaises(ValueError):
                            mime_recovery._stage_active_default_maintenance_observation(handle)
                        self.assertEqual(handle.read(installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE), orphan)
                        os.unlink(installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE, dir_fd=handle.registry)
                        os.fsync(handle.registry)
                        handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                    self.assertEqual(handle.mime_names(), names)
                    self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                    chosen = operations[1] if default_draft.endswith('prune') else operations[0]
                    pending = (json.dumps(chosen, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    handle.create(installation_registry.PENDING, pending)
                    mime_recovery._stage_active_default_maintenance_observation(handle)
                    handle.commit_staged(handle.read(installation_registry.PENDING), committed)
                    self.assertEqual(mime_recovery._observe_active_default_maintenance_committed(handle), chosen['operation'])
                    snapshot_name = installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE
                    snapshot = handle.read(snapshot_name)
                    fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                    try:
                        os.write(fd, b'corrupt')
                    finally:
                        os.close(fd)
                    with self.assertRaises(ValueError):
                        mime_recovery._observe_active_default_maintenance_committed(handle)
                    self.assertEqual(handle.read(snapshot_name)[0], b'corrupt')
                    fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                    try:
                        os.write(fd, snapshot[0])
                    finally:
                        os.close(fd)
                    if chosen['operation'] == 'update':
                        with self.assertRaises((ValueError, OSError, installation_install.InstallationError,
                                                installation_launch.LaunchError, installation_entry.EntryError,
                                                installation_paths.InstallationPathError)):
                            installer._observe_active_default_maintenance_runtime(handle)
                    after_names = handle.mime_names()
                    after_records = {name: handle.read(name) for name in after_names}
                    target.write_bytes(config_before.replace(b'dpane.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._observe_active_default_maintenance_committed(handle)
                    self.assertEqual({name: handle.read(name) for name in after_names}, after_records)
                    target.write_bytes(config_before)
                    self.assertEqual(mime_recovery._observe_active_default_maintenance_committed(handle), chosen['operation'])
                    runtime = layout.parent / 'runtime'
                    if chosen['operation'] == 'update':
                        version = runtime / 'versions' / '1.2'
                        shutil.copytree(runtime / 'versions' / '1.1', version)
                        (version / installation_launch.MARKER).write_text(json.dumps(
                            {'schema': 1, 'version': '1.2', 'files': chosen['runtime_files']}, sort_keys=True))
                        (runtime / 'current').unlink()
                        (runtime / 'current').symlink_to('versions/1.2')
                    else:
                        shutil.rmtree(runtime / 'versions' / '1.0')
                    self.assertEqual(installer._observe_active_default_maintenance_runtime(handle), chosen['operation'])
                self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                return
            if default_draft in ('explicit-maintenance-rearmed-observe', 'explicit-maintenance-rearmed-observe-prune',
                                 'explicit-maintenance-rearmed-interrupt-marker',
                                 'explicit-maintenance-rearmed-interrupt-old',
                                 'explicit-maintenance-rearmed-interrupt-observation'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                mime_recovery.restore(_experimental_guard=True)
                config_before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    committed = handle.read(installation_registry.COMMITTED)
                    layout = installation_paths.release_layout()
                    source = installation_operation.parse(committed[0], parent=layout.parent,
                                                           forwarder_dir=layout.forwarder_dir)
                    original_names = handle.mime_names()
                    original_records = {name: handle.read(name) for name in original_names}
                    retained = dict(source['retained'])
                    retained[source['contract']['version']] = source['runtime_files']
                    operations = (
                        dict(source, operation='update', contract=dict(source['contract'], version='1.2'),
                             retained=retained, prune=None, uninstall=None,
                             previous={'sha256': installation_operation.previous_digest(committed[0])}),
                        dict(source, operation='prune', retained={},
                             prune={'version': '1.0', 'files': source['retained']['1.0']}, uninstall=None,
                             previous={'sha256': installation_operation.previous_digest(committed[0])}),
                    )
                    for operation in operations:
                        pending = (json.dumps(operation, sort_keys=True, separators=(',', ':')) + '\n').encode()
                        handle.create(installation_registry.PENDING, pending)
                        self.assertEqual(mime_recovery._observe_guarded_maintenance_pending(handle), operation['operation'])
                        evidence = mime_recovery._stage_guarded_maintenance_observation(handle)
                        self.assertFalse(evidence['authorizes_write'])
                        mime_recovery._cancel_guarded_maintenance_observation(handle)
                        handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                        self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                        self.assertEqual(handle.mime_names(), original_names)
                        self.assertEqual({name: handle.read(name) for name in original_names}, original_records)
                        self.assertEqual(target.read_bytes(), config_before)
                    chosen = operations[1] if default_draft.endswith('prune') else operations[0]
                    pending_bytes = (json.dumps(chosen, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    handle.create(installation_registry.PENDING, pending_bytes)
                    mime_recovery._stage_guarded_maintenance_observation(handle)
                    handle.commit_staged(handle.read(installation_registry.PENDING), committed)
                    self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(handle), chosen['operation'])
                    names = handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._observe_guarded_maintenance_committed(handle)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                    target.write_bytes(config_before)
                    self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(handle), chosen['operation'])
                    runtime = layout.parent / 'runtime'
                    if chosen['operation'] == 'update':
                        version = runtime / 'versions' / '1.2'
                        shutil.copytree(runtime / 'versions' / '1.1', version)
                        (version / installation_launch.MARKER).write_text(json.dumps(
                            {'schema': 1, 'version': '1.2', 'files': chosen['runtime_files']}, sort_keys=True))
                        (runtime / 'current').unlink()
                        (runtime / 'current').symlink_to('versions/1.2')
                    else:
                        shutil.rmtree(runtime / 'versions' / '1.0')
                    plan = installer._plan_rearmed_maintenance_anchor(handle)
                    self.assertFalse(plan['authorizes_write'])
                    self.assertEqual(plan['operation'], chosen['operation'])
                    self.assertEqual(handle.mime_names(), names)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                    handle.create(plan['successor'], mime_recovery._json(plan['anchor']))
                    _, successor = mime_recovery._validate_guarded_candidate_anchor(handle, plan['successor'])
                    self.assertEqual(successor, plan['anchor'])
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                    unrecorded = handle.read(plan['successor'])
                    with self.assertRaises(installation_install.InstallationError):
                        installer._stage_rearmed_maintenance_rebind(handle)
                    self.assertEqual(handle.read(plan['successor']), unrecorded)
                    os.unlink(plan['successor'], dir_fd=handle.registry)
                    os.fsync(handle.registry)
                    if 'interrupt' in default_draft:
                        child = os.fork()
                        if child == 0:
                            create, unlink = handle.create, os.unlink
                            def exit_after_marker(name, data):
                                create(name, data)
                                if (default_draft.endswith('marker')
                                        and name == installation_registry.MIME_REARMED_MAINTENANCE_REBIND):
                                    os._exit(231)
                            def exit_after_old(name, *args, **kwargs):
                                unlink(name, *args, **kwargs)
                                if ((default_draft.endswith('old') and name == plan['old_anchor'])
                                        or (default_draft.endswith('observation')
                                            and name == installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)):
                                    os._exit(231)
                            with patch.object(handle, 'create', side_effect=exit_after_marker), \
                                    patch.object(os, 'unlink', side_effect=exit_after_old):
                                installer._stage_rearmed_maintenance_rebind(handle)
                            os._exit(232)
                        _, status = os.waitpid(child, 0)
                        self.assertEqual(os.waitstatus_to_exitcode(status), 231)
                    else:
                        self.assertEqual(installer._stage_rearmed_maintenance_rebind(handle), chosen['operation'])
                        self.assertNotIn(plan['old_anchor'], handle.mime_names())
                        self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                if 'interrupt' in default_draft:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        paused_names = handle.mime_names()
                        paused_records = {name: handle.read(name) for name in paused_names}
                        target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                        with self.assertRaises((ValueError, installation_install.InstallationError)):
                            installer._resume_rearmed_maintenance_rebind(handle)
                        self.assertEqual({name: handle.read(name) for name in paused_names}, paused_records)
                        target.write_bytes(config_before)
                        self.assertEqual(installer._resume_rearmed_maintenance_rebind(handle), chosen['operation'])
                        self.assertNotIn(plan['old_anchor'], handle.mime_names())
                        self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                mime_recovery.restore(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if (default_draft.startswith('explicit-maintenance-rearmed-real-')
                    or default_draft.startswith('guard-maintenance-rearmed-real-')):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                mime_recovery.restore(_experimental_guard=True)
                config_before = target.read_bytes()
                candidate_before = (apps / 'dpane.desktop').read_bytes()
                pruning = 'prune' in default_draft
                if not pruning:
                    self._candidate('1.2')
                def maintenance():
                    if pruning:
                        installer.prune('1.0', _experimental_guard=True)
                    else:
                        installer.update('1.2', _experimental_guard=True)
                if default_draft.endswith(('before', 'after')):
                    child = os.fork()
                    if child == 0:
                        commit = installation_registry.RegistryHandle.commit_staged
                        def exit_at_commit(instance, *args, **kwargs):
                            if default_draft.endswith('after'):
                                commit(instance, *args, **kwargs)
                            os._exit(241)
                        with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=exit_at_commit):
                            maintenance()
                        os._exit(242)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 241)
                    self.assertEqual(installer._resume_guarded_maintenance_experiment(),
                                     'prune' if pruning else 'update')
                else:
                    maintenance()
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual((apps / 'dpane.desktop').read_bytes(), candidate_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                mime_recovery.restore(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft.startswith(('explicit-maintenance-repeat-real-', 'guard-maintenance-repeat-real-')):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                mime_recovery.restore(_experimental_guard=True)
                self._candidate('1.2')
                installer.update('1.2', _experimental_guard=True)
                config_before = target.read_bytes()
                candidate_before = (apps / 'dpane.desktop').read_bytes()
                pruning = 'prune' in default_draft
                if not pruning:
                    self._candidate('1.3')
                def maintenance():
                    if pruning:
                        installer.prune('1.0', _experimental_guard=True)
                    else:
                        installer.update('1.3', _experimental_guard=True)
                if default_draft.endswith(('before', 'after', 'pending', 'observation')):
                    child = os.fork()
                    if child == 0:
                        commit = installation_registry.RegistryHandle.commit_staged
                        create = installation_registry.RegistryHandle.create
                        def exit_at_commit(instance, *args, **kwargs):
                            if default_draft.endswith('after'):
                                commit(instance, *args, **kwargs)
                            os._exit(255)
                        def exit_at_record(instance, name, data):
                            create(instance, name, data)
                            if ((default_draft.endswith('pending') and name == installation_registry.PENDING) or
                                    (default_draft.endswith('observation') and name ==
                                     installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION)):
                                os._exit(255)
                        with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=exit_at_commit), \
                                patch.object(installation_registry.RegistryHandle, 'create', new=exit_at_record):
                            maintenance()
                        os._exit(254)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 255)
                    if default_draft.endswith('update-before'):
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            names = handle.names() | handle.mime_names()
                            saved = {name: handle.read(name) for name in names}
                        target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                        with self.assertRaises(installation_install.InstallationError):
                            installer._resume_guarded_maintenance_experiment()
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            self.assertEqual(handle.names() | handle.mime_names(), names)
                            self.assertEqual({name: handle.read(name) for name in names}, saved)
                        target.write_bytes(config_before)
                    expected_resume = ('cancel-update' if default_draft.endswith(('pending', 'observation'))
                                       else 'prune' if pruning else 'update')
                    self.assertEqual(installer._resume_guarded_maintenance_experiment(), expected_resume)
                else:
                    maintenance()
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual((apps / 'dpane.desktop').read_bytes(), candidate_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                    anchors = handle.mime_names() & installation_registry.MIME_GUARD_ANCHORS
                    self.assertEqual(len(anchors), 1)
                    _, anchor = mime_recovery._load_json(handle, next(iter(anchors)))
                    self.assertEqual(anchor['schema'], 2 if default_draft.endswith(('pending', 'observation')) else 3)
                return
            if default_draft in ('explicit-maintenance-active', 'explicit-maintenance-rearmed',
                                 'explicit-maintenance-rearmed-repeat-observe',
                                 'explicit-maintenance-rearmed-repeat-committed',
                                 'explicit-maintenance-rearmed-repeat-interrupt',
                                 'explicit-maintenance-rearmed-repeat-rebind-marker',
                                 'explicit-maintenance-rearmed-repeat-rebind-old',
                                 'explicit-maintenance-rearmed-repeat-rebind-observation',
                                 'explicit-maintenance-rearmed-repeat-rebind-default'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                expected = 'dpane.desktop'
                rearmed = default_draft in ('explicit-maintenance-rearmed',
                                            'explicit-maintenance-rearmed-repeat-observe',
                                            'explicit-maintenance-rearmed-repeat-committed',
                                            'explicit-maintenance-rearmed-repeat-interrupt',
                                            'explicit-maintenance-rearmed-repeat-rebind-marker',
                                            'explicit-maintenance-rearmed-repeat-rebind-old',
                                            'explicit-maintenance-rearmed-repeat-rebind-observation',
                                            'explicit-maintenance-rearmed-repeat-rebind-default')
                if rearmed:
                    mime_recovery.restore(_experimental_guard=True)
                    expected = 'other.desktop'
                self._candidate('1.2')
                if rearmed:
                    installer.update('1.2', _experimental_guard=True)
                    self._candidate('1.3')
                if (default_draft.endswith(('repeat-observe', 'repeat-committed', 'repeat-interrupt'))
                        or 'repeat-rebind-' in default_draft):
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        committed = handle.read(installation_registry.COMMITTED)
                        layout = installation_paths.release_layout()
                        source = installation_operation.parse(committed[0], parent=layout.parent,
                                                               forwarder_dir=layout.forwarder_dir)
                        names = handle.mime_names()
                        records = {name: handle.read(name) for name in names}
                        retained = dict(source['retained'])
                        retained[source['contract']['version']] = source['runtime_files']
                        operations = (
                            dict(source, operation='update', contract=dict(source['contract'], version='1.3'),
                                 retained=retained, prune=None, uninstall=None,
                                 previous={'sha256': installation_operation.previous_digest(committed[0])}),
                            dict(source, operation='prune', retained={key: value for key, value in source['retained'].items()
                                                                     if key != '1.0'},
                                 prune={'version': '1.0', 'files': source['retained']['1.0']}, uninstall=None,
                                 previous={'sha256': installation_operation.previous_digest(committed[0])}),
                        )
                        config_before = target.read_bytes()
                        for operation in operations:
                            pending = (json.dumps(operation, sort_keys=True, separators=(',', ':')) + '\n').encode()
                            handle.create(installation_registry.PENDING, pending)
                            self.assertEqual(mime_recovery._observe_guarded_maintenance_pending(handle),
                                             operation['operation'])
                            if operation['operation'] == 'update':
                                if default_draft.endswith('repeat-interrupt'):
                                    child = os.fork()
                                    if child == 0:
                                        create = handle.create
                                        def exit_after_marker(name, data):
                                            create(name, data)
                                            if name == installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION:
                                                os._exit(251)
                                        with patch.object(handle, 'create', side_effect=exit_after_marker):
                                            mime_recovery._stage_repeat_maintenance_observation(handle)
                                        os._exit(252)
                                    _, status = os.waitpid(child, 0)
                                    self.assertEqual(os.waitstatus_to_exitcode(status), 251)
                                    break
                                evidence = mime_recovery._stage_repeat_maintenance_observation(handle)
                                self.assertFalse(evidence['authorizes_write'])
                                self.assertEqual({name: handle.read(name) for name in names}, records)
                                original_source = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
                                original_snapshot = handle.read(original_source)
                                fd = os.open(original_source, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                                try:
                                    os.write(fd, b'corrupt')
                                finally:
                                    os.close(fd)
                                with self.assertRaises(ValueError):
                                    mime_recovery._resume_repeat_maintenance_observation(handle)
                                self.assertEqual(handle.read(original_source)[0], b'corrupt')
                                fd = os.open(original_source, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                                try:
                                    os.write(fd, original_snapshot[0])
                                finally:
                                    os.close(fd)
                                if default_draft.endswith('repeat-committed') or 'repeat-rebind-' in default_draft:
                                    handle.commit_staged(handle.read(installation_registry.PENDING), committed)
                                    self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(
                                        handle, _repeat=True), 'update')
                                    target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                                    with self.assertRaises(ValueError):
                                        mime_recovery._observe_guarded_maintenance_committed(handle, _repeat=True)
                                    self.assertEqual({name: handle.read(name) for name in names}, records)
                                    target.write_bytes(config_before)
                                    self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(
                                        handle, _repeat=True), 'update')
                                    with self.assertRaises((ValueError, OSError, installation_install.InstallationError,
                                                            installation_launch.LaunchError, installation_entry.EntryError,
                                                            installation_paths.InstallationPathError)):
                                        installer._observe_guarded_maintenance_runtime(handle, _repeat=True)
                                    runtime = layout.parent / 'runtime'
                                    version = runtime / 'versions' / '1.3'
                                    shutil.copytree(runtime / 'versions' / '1.2', version)
                                    (version / installation_launch.MARKER).write_text(json.dumps(
                                        {'schema': 1, 'version': '1.3', 'files': operation['runtime_files']},
                                        sort_keys=True))
                                    (runtime / 'current').unlink()
                                    (runtime / 'current').symlink_to('versions/1.3')
                                    self.assertEqual(installer._observe_guarded_maintenance_runtime(
                                        handle, _repeat=True), 'update')
                                    plan_names = handle.mime_names()
                                    plan_records = {name: handle.read(name) for name in plan_names}
                                    plan = installer._plan_repeat_maintenance_anchor(handle)
                                    self.assertFalse(plan['authorizes_write'])
                                    self.assertEqual(plan['operation'], 'update')
                                    self.assertEqual(plan['anchor']['schema'], 3)
                                    self.assertIn(installation_registry.MIME_GUARD_MAINTENANCE_SOURCE,
                                                  plan['anchor']['base_records'])
                                    self.assertIn(installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE,
                                                  plan['anchor']['base_records'])
                                    self.assertNotIn(plan['successor'], plan_names)
                                    self.assertEqual(mime_recovery._validate_two_maintenance_anchor_plan(
                                        handle, plan['anchor']), 'applied')
                                    class CleanupView:
                                        def __getattr__(self, name):
                                            return getattr(handle, name)
                                        def mime_names(self):
                                            return handle.mime_names() - {
                                                plan['old_anchor'],
                                                installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION}
                                    self.assertEqual(mime_recovery._validate_two_maintenance_anchor_plan(
                                        CleanupView(), plan['anchor']), 'applied')
                                    altered = dict(plan['anchor'], previous_source=installation_registry.MIME_GUARD_MAINTENANCE_SOURCE)
                                    with self.assertRaises(ValueError):
                                        mime_recovery._validate_two_maintenance_anchor_plan(handle, altered)
                                    altered_records = dict(plan['anchor']['base_records'])
                                    previous_name = installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE
                                    altered_records[previous_name] = dict(altered_records[previous_name], sha256='0' * 64)
                                    with self.assertRaises(ValueError):
                                        mime_recovery._validate_two_maintenance_anchor_plan(
                                            handle, dict(plan['anchor'], base_records=altered_records))
                                    self.assertEqual(handle.mime_names(), plan_names)
                                    self.assertEqual({name: handle.read(name) for name in plan_names}, plan_records)
                                    target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                                    with self.assertRaises(ValueError):
                                        installer._plan_repeat_maintenance_anchor(handle)
                                    self.assertEqual({name: handle.read(name) for name in plan_names}, plan_records)
                                    target.write_bytes(config_before)
                                    handle.create(plan['successor'], mime_recovery._json(plan['anchor']))
                                    unrecorded = handle.read(plan['successor'])
                                    with self.assertRaises(installation_install.InstallationError):
                                        installer._stage_repeat_maintenance_rebind(handle)
                                    self.assertEqual(handle.read(plan['successor']), unrecorded)
                                    os.unlink(plan['successor'], dir_fd=handle.registry)
                                    os.fsync(handle.registry)
                                    if ('repeat-rebind-' in default_draft
                                            and not default_draft.endswith('rebind-default')):
                                        child = os.fork()
                                        if child == 0:
                                            create, unlink = handle.create, os.unlink
                                            def exit_after_marker(name, data):
                                                create(name, data)
                                                if (default_draft.endswith('marker') and
                                                        name == installation_registry.MIME_REPEAT_MAINTENANCE_REBIND):
                                                    os._exit(253)
                                            def exit_after_remove(name, *args, **kwargs):
                                                unlink(name, *args, **kwargs)
                                                if ((default_draft.endswith('old') and name == plan['old_anchor']) or
                                                        (default_draft.endswith('observation') and name ==
                                                         installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION)):
                                                    os._exit(253)
                                            with patch.object(handle, 'create', side_effect=exit_after_marker), \
                                                    patch.object(os, 'unlink', side_effect=exit_after_remove):
                                                installer._stage_repeat_maintenance_rebind(handle)
                                            os._exit(254)
                                        _, status = os.waitpid(child, 0)
                                        self.assertEqual(os.waitstatus_to_exitcode(status), 253)
                                        break
                                    self.assertEqual(installer._stage_repeat_maintenance_rebind(handle), 'update')
                                    self.assertNotIn(plan['old_anchor'], handle.mime_names())
                                    self.assertNotIn(installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION,
                                                     handle.mime_names())
                                    _, result = mime_recovery._load_json(handle, plan['successor'])
                                    self.assertEqual(result, plan['anchor'])
                                    self.assertEqual(mime_recovery._validate_two_maintenance_anchor_plan(
                                        handle, result), 'applied')
                                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                                    if default_draft.endswith('rebind-default'):
                                        marker_path = version / installation_launch.MARKER
                                        marker_before = marker_path.read_bytes()
                                        marker_path.write_bytes(b'corrupt')
                                        with self.assertRaises((ValueError, OSError, installation_install.InstallationError,
                                                                installation_launch.LaunchError,
                                                                installation_entry.EntryError,
                                                                installation_paths.InstallationPathError)):
                                            mime_recovery._observe_guarded_candidate_base(handle)
                                        self.assertEqual(marker_path.read_bytes(), b'corrupt')
                                        marker_path.write_bytes(marker_before)
                                        break
                                    return
                                target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                                with self.assertRaises(ValueError):
                                    mime_recovery._resume_repeat_maintenance_observation(handle)
                                self.assertEqual({name: handle.read(name) for name in names}, records)
                                target.write_bytes(config_before)
                                self.assertEqual(mime_recovery._resume_repeat_maintenance_observation(handle), evidence)
                                mime_recovery._cancel_repeat_maintenance_observation(handle)
                                repeat_source = installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE
                                handle.create(repeat_source, committed[0])
                                orphan = handle.read(repeat_source)
                                with self.assertRaises(ValueError):
                                    mime_recovery._stage_repeat_maintenance_observation(handle)
                                self.assertEqual(handle.read(repeat_source), orphan)
                                self.assertEqual({name: handle.read(name) for name in names}, records)
                                os.unlink(repeat_source, dir_fd=handle.registry)
                                os.fsync(handle.registry)
                            target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                            with self.assertRaises(ValueError):
                                mime_recovery._observe_guarded_maintenance_pending(handle)
                            self.assertEqual({name: handle.read(name) for name in names}, records)
                            target.write_bytes(config_before)
                            self.assertEqual(mime_recovery._observe_guarded_maintenance_pending(handle),
                                             operation['operation'])
                            handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                        if not default_draft.endswith('repeat-interrupt') and 'repeat-rebind-' not in default_draft:
                            self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                            self.assertEqual(handle.mime_names(), names)
                            self.assertEqual({name: handle.read(name) for name in names}, records)
                    if default_draft.endswith('repeat-interrupt'):
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            observed_names = handle.mime_names()
                            observed = {name: handle.read(name) for name in observed_names}
                            target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                            with self.assertRaises(ValueError):
                                mime_recovery._resume_repeat_maintenance_observation(handle)
                            self.assertEqual({name: handle.read(name) for name in observed_names}, observed)
                            target.write_bytes(config_before)
                            self.assertFalse(mime_recovery._resume_repeat_maintenance_observation(handle)['authorizes_write'])
                            mime_recovery._cancel_repeat_maintenance_observation(handle)
                            handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                            self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                            self.assertEqual(handle.mime_names(), names)
                            self.assertEqual({name: handle.read(name) for name in names}, records)
                    if 'repeat-rebind-' in default_draft and not default_draft.endswith('rebind-default'):
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            paused_names = handle.mime_names()
                            paused = {name: handle.read(name) for name in paused_names}
                            target.write_bytes(config_before.replace(b'other.desktop;', b'foreign.desktop;'))
                            with self.assertRaises((ValueError, installation_install.InstallationError)):
                                installer._resume_repeat_maintenance_rebind(handle)
                            self.assertEqual({name: handle.read(name) for name in paused_names}, paused)
                            target.write_bytes(config_before)
                            self.assertEqual(installer._resume_repeat_maintenance_rebind(handle), 'update')
                            self.assertNotIn(plan['old_anchor'], handle.mime_names())
                            _, result = mime_recovery._load_json(handle, plan['successor'])
                            self.assertEqual(result, plan['anchor'])
                            self.assertEqual(mime_recovery._validate_two_maintenance_anchor_plan(handle, result),
                                             'applied')
                    if default_draft.endswith('rebind-default'):
                        self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                        for _ in range(2):
                            mime_recovery.set_default_file_manager(_experimental_guard=True)
                            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                            mime_recovery.restore(_experimental_guard=True)
                            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                            anchors = handle.mime_names() & installation_registry.MIME_GUARD_ANCHORS
                            self.assertEqual(len(anchors), 1)
                            _, final_anchor = mime_recovery._load_json(handle, next(iter(anchors)))
                            self.assertEqual(final_anchor['schema'], 3)
                            self.assertEqual(final_anchor['previous_source'],
                                             installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE)
                        mime_recovery.restore_candidate_registration(_experimental_guard=True)
                        self.assertEqual(target.read_bytes(), original)
                        self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                        self.assertFalse((apps / 'dpane.desktop').exists())
                        self.assertEqual(installer.uninstall(_experimental_guard=True), 'no-candidate')
                    return
                if default_draft == 'explicit-maintenance-rearmed':
                    installer.update('1.3', _experimental_guard=True)
                    self._candidate('1.4')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.names() | handle.mime_names() | handle.menu_names()
                    records = {name: handle.read(name) for name in names}
                config_before = target.read_bytes()
                candidate_before = (apps / 'dpane.desktop').read_bytes()
                update_version = '1.4' if default_draft.endswith('rearmed') else '1.2'
                for operation in (lambda: installer.update(update_version, _experimental_guard=True),
                                  lambda: installer.prune('1.0', _experimental_guard=True)):
                    with self.assertRaises(installation_install.InstallationError):
                        operation()
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                    self.assertEqual(target.read_bytes(), config_before)
                    self.assertEqual((apps / 'dpane.desktop').read_bytes(), candidate_before)
                    self.assertEqual(candidate_default_probe._query_effective(), expected)
                return
            if default_draft in ('explicit-maintenance-update', 'explicit-maintenance-prune',
                                 'explicit-maintenance-update-full', 'explicit-maintenance-prune-full',
                                 'explicit-maintenance-update-before', 'explicit-maintenance-update-after',
                                 'explicit-maintenance-prune-before', 'explicit-maintenance-prune-after'):
                pruning = 'prune' in default_draft
                if pruning:
                    self._candidate('1.1')
                    installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                before = target.read_bytes()
                if not pruning:
                    self._candidate('1.1')
                def maintenance():
                    if pruning:
                        installer.prune('1.0', _experimental_guard=True)
                    else:
                        installer.update('1.1', _experimental_guard=True)
                if default_draft.endswith(('before', 'after')):
                    child = os.fork()
                    if child == 0:
                        commit = installation_registry.RegistryHandle.commit_staged
                        def exit_at_commit(instance, *args, **kwargs):
                            if default_draft.endswith('after'):
                                commit(instance, *args, **kwargs)
                            os._exit(221)
                        with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=exit_at_commit):
                            maintenance()
                        os._exit(222)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 221)
                    self.assertEqual(installer._resume_guarded_maintenance_experiment(), 'prune' if pruning else 'update')
                else:
                    maintenance()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                    self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                if default_draft.endswith('full'):
                    subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    mime_recovery.restore(_experimental_guard=True)
                    target.write_bytes(target.read_bytes() + b'text/css=unrelated-after-maintenance.desktop;\n')
                    mime_recovery.restore_candidate_registration(_experimental_guard=True)
                    self.assertIn(b'text/css=unrelated-after-maintenance.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    installer.uninstall()
                return
            if isinstance(default_draft, str) and default_draft.startswith('explicit-lower-'):
                self.assertFalse(target.exists())
                observed = candidate_default_probe.observe(mime_recovery.DESKTOP_ID)
                self.assertIsNone(observed['config'])
                self.assertEqual(observed['effective_id'], 'other.desktop')
                installer.register_candidate(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertIn(installation_registry.MIME_EXPLICIT_OBSERVATION, handle.mime_names())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                if default_draft.endswith('unrelated'):
                    target.write_bytes(target.read_bytes() + b'text/plain=foreign.desktop;\n')
                if default_draft not in ('explicit-lower-absent', 'explicit-lower-unrelated'):
                    child = os.fork()
                    if child == 0:
                        create = installation_registry.RegistryHandle.create
                        commit = installation_registry.RegistryHandle.commit_staged
                        unlink = os.unlink
                        def exit_after_marker(instance, name, data):
                            create(instance, name, data)
                            if (name == installation_registry.MIME_GUARD_FINALIZE and 'unlink' not in default_draft
                                    and not default_draft.endswith('commit')):
                                os._exit(218)
                        def exit_after_commit(instance, *args, **kwargs):
                            result = commit(instance, *args, **kwargs)
                            if default_draft.endswith('commit'):
                                os._exit(218)
                            return result
                        def exit_after_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == 'mimeapps.list':
                                os._exit(218)
                        with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_marker), \
                                patch.object(installation_registry.RegistryHandle, 'commit_staged', new=exit_after_commit), \
                                patch.object(os, 'unlink', side_effect=exit_after_unlink if 'unlink' in default_draft else unlink):
                            mime_recovery.restore_candidate_registration(_experimental_guard=True)
                        os._exit(219)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 218)
                    if default_draft.endswith('conflict'):
                        if 'unlink' in default_draft:
                            self.assertFalse(target.exists())
                        else:
                            self.assertEqual(target.read_bytes(), b'')
                        target.write_bytes(b'[Added Associations]\ntext/plain=foreign.desktop;\n')
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery.restore_candidate_registration(_experimental_guard=True)
                        self.assertIn(b'text/plain=foreign.desktop;', target.read_bytes())
                        if 'unlink' in default_draft:
                            target.unlink()
                        else:
                            target.write_bytes(b'')
                    if 'unlink' in default_draft or default_draft.endswith('commit'):
                        self.assertFalse(target.exists())
                mime_recovery.restore_candidate_registration(_experimental_guard=True)
                if default_draft.endswith('unrelated'):
                    self.assertIn(b'text/plain=foreign.desktop;', target.read_bytes())
                else:
                    self.assertFalse(target.exists())
                self.assertEqual(lower.read_bytes(), b'[Default Applications]\ninode/directory=other.desktop;\n')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                installer.uninstall()
                return
            if default_draft == 'explicit-driver-resume':
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                    mime_recovery._stage_explicit_candidate_create(handle)
                    mime_recovery._stage_explicit_candidate_association_plan(handle)
                    mime_recovery._stage_explicit_association_intent(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_active(name, data):
                            create(name, data)
                            if name == installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE:
                                os._exit(216)
                        with patch.object(handle, 'create', side_effect=exit_after_active):
                            installer._verify_menu(handle)
                            mime_recovery._resume_explicit_candidate_experiment(handle)
                    os._exit(217)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 216)
                installer.register_candidate(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_explicit_association_applied(handle), 'applied')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('explicit-new-full', 'explicit-new-remove'):
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                    mime_recovery._stage_explicit_candidate_create(handle)
                    mime_recovery._stage_explicit_candidate_association_plan(handle)
                    mime_recovery._stage_explicit_association_intent(handle)
                    self.assertEqual(mime_recovery._apply_explicit_association_experiment(handle), 'applied')
                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                target.write_bytes(target.read_bytes() + b'text/css=unrelated.desktop;\n')
                for _ in range(2 if default_draft == 'explicit-new-full' else 1):
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    installer.register_candidate(_experimental_guard=True)
                    mime_recovery.restore(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    installer.register_candidate(_experimental_guard=True)
                mime_recovery.restore_candidate_registration(_experimental_guard=True)
                self.assertIn(before, target.read_bytes())
                self.assertIn(b'text/css=unrelated.desktop;', target.read_bytes())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                installer.uninstall()
                return
            if default_draft in ('explicit-apply-active', 'explicit-apply-committed', 'explicit-apply-unrecorded',
                                 'explicit-apply-metadata', 'explicit-apply-pending'):
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                    mime_recovery._stage_explicit_candidate_create(handle)
                    mime_recovery._stage_explicit_candidate_association_plan(handle)
                    mime_recovery._stage_explicit_association_intent(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        publish = mime_recovery._publish_applied
                        def exit_during_create(name, data):
                            if name == installation_registry.MIME_METADATA and default_draft.endswith('unrecorded'):
                                os._exit(214)
                            create(name, data)
                            if ((name == installation_registry.MIME_METADATA and default_draft.endswith('metadata'))
                                    or (name == installation_registry.PENDING and default_draft.endswith('pending'))):
                                os._exit(214)
                            if name == installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE and default_draft.endswith('active'):
                                os._exit(214)
                        def exit_after_publish(*args, **kwargs):
                            publish(*args, **kwargs)
                            os._exit(214)
                        with patch.object(handle, 'create', side_effect=exit_during_create), \
                                patch.object(mime_recovery, '_publish_applied',
                                             side_effect=exit_after_publish if default_draft.endswith('committed') else publish):
                            mime_recovery._apply_explicit_association_experiment(handle)
                    os._exit(215)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 214)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    if default_draft.endswith(('unrecorded', 'metadata', 'pending')):
                        names = handle.mime_names()
                        operation_names = handle.names()
                        records = {name: handle.read(name) for name in names | operation_names}
                        changed = target.read_bytes()
                        with self.assertRaises(ValueError):
                            mime_recovery._apply_explicit_association_experiment(handle)
                        self.assertEqual(handle.mime_names(), names)
                        self.assertEqual(handle.names(), operation_names)
                        self.assertEqual({name: handle.read(name) for name in names | operation_names}, records)
                        self.assertEqual(target.read_bytes(), changed)
                    else:
                        if default_draft.endswith('active'):
                            active = handle.read(installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE)
                            target.write_bytes(before.replace(b'other.desktop;', b'foreign.desktop;'))
                            with self.assertRaises(ValueError):
                                mime_recovery._apply_explicit_association_experiment(handle)
                            self.assertEqual(handle.read(installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE), active)
                            target.write_bytes(before)
                        self.assertEqual(mime_recovery._apply_explicit_association_experiment(handle), 'applied')
                        self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
                        self.assertIn(b'inode/directory=dpane.desktop;', target.read_bytes())
                        self.assertNotEqual(target.read_bytes(), before)
                        if default_draft.endswith('committed'):
                            subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                            self.assertEqual(mime_recovery._observe_explicit_association_applied(handle), 'applied')
                            source_name = installation_registry.MIME_EXPLICIT_ASSOC_SOURCE
                            source = handle.read(source_name)
                            changed = target.read_bytes()
                            fd = os.open(source_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, b'corrupt')
                            finally:
                                os.close(fd)
                            with self.assertRaises(ValueError):
                                mime_recovery._observe_explicit_association_applied(handle)
                            self.assertEqual(target.read_bytes(), changed)
                            fd = os.open(source_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, source[0])
                            finally:
                                os.close(fd)
                            self.assertEqual(mime_recovery._observe_explicit_association_applied(handle), 'applied')
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('explicit-assoc-intent', 'explicit-assoc-source'):
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                    mime_recovery._stage_explicit_candidate_create(handle)
                    mime_recovery._stage_explicit_candidate_association_plan(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_intent(name, data):
                            create(name, data)
                            wanted = (installation_registry.MIME_EXPLICIT_ASSOC_SOURCE
                                      if default_draft.endswith('source') else installation_registry.MIME_EXPLICIT_ASSOC_INTENT)
                            if name == wanted:
                                os._exit(212)
                        with patch.object(handle, 'create', side_effect=exit_after_intent):
                            mime_recovery._stage_explicit_association_intent(handle)
                    os._exit(213)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 212)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    if default_draft.endswith('source'):
                        names = handle.mime_names()
                        records = {name: handle.read(name) for name in names}
                        with self.assertRaises(ValueError):
                            mime_recovery._stage_explicit_association_intent(handle)
                        self.assertEqual(handle.mime_names(), names)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                        self.assertEqual(target.read_bytes(), before)
                        return
                    saved = mime_recovery._stage_explicit_association_intent(handle)
                    self.assertFalse(json.loads(saved[0])['authorizes_write'])
                    names = handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    target.write_bytes(before.replace(b'other.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_explicit_association_intent(handle)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                    target.write_bytes(before)
                    self.assertEqual(mime_recovery._resume_explicit_association_intent(handle), saved)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('explicit-plan', 'explicit-plan-partial'):
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                    mime_recovery._stage_explicit_candidate_create(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_plan(name, data):
                            create(name, data)
                            wanted = (installation_registry.MIME_BEFORE if default_draft.endswith('partial')
                                      else installation_registry.MIME_APPLIED)
                            if name == wanted:
                                os._exit(210)
                        with patch.object(handle, 'create', side_effect=exit_after_plan):
                            mime_recovery._stage_explicit_candidate_association_plan(handle)
                    os._exit(211)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 210)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    if default_draft.endswith('partial'):
                        with self.assertRaises(ValueError):
                            mime_recovery._stage_explicit_candidate_association_plan(handle)
                    else:
                        mime_recovery._stage_explicit_candidate_association_plan(handle)
                        target.write_bytes(before.replace(b'other.desktop;', b'foreign.desktop;'))
                        with self.assertRaises(ValueError):
                            mime_recovery._stage_explicit_candidate_association_plan(handle)
                        target.write_bytes(before)
                    self.assertEqual(handle.mime_names(), names)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('explicit-create', 'explicit-create-orphan'):
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                    mime_recovery._stage_explicit_candidate_prepare(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_metadata(name, data):
                            if name == installation_registry.DESKTOP_METADATA and default_draft.endswith('orphan'):
                                os._exit(209)
                            create(name, data)
                            if name == installation_registry.DESKTOP_METADATA:
                                os._exit(207)
                        with patch.object(handle, 'create', side_effect=exit_after_metadata):
                            mime_recovery._stage_explicit_candidate_create(handle)
                    os._exit(208)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status),
                                 209 if default_draft.endswith('orphan') else 207)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    if default_draft.endswith('orphan'):
                        names = handle.mime_names()
                        records = {name: handle.read(name) for name in names}
                        candidate = apps / 'dpane.desktop'
                        content = candidate.read_bytes()
                        with self.assertRaises(ValueError):
                            mime_recovery._stage_explicit_candidate_create(handle)
                        self.assertEqual(handle.mime_names(), names)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                        self.assertEqual(candidate.read_bytes(), content)
                        self.assertEqual(target.read_bytes(), before)
                        self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                        return
                    records = mime_recovery._observe_explicit_candidate_created(handle)
                    self.assertEqual(mime_recovery._stage_explicit_candidate_create(handle), records)
                    candidate = apps / 'dpane.desktop'
                    content = candidate.read_bytes()
                    candidate.write_bytes(content + b'# changed\n')
                    with self.assertRaises(ValueError):
                        mime_recovery._observe_explicit_candidate_created(handle)
                    self.assertEqual(handle.read(installation_registry.MIME_EXPLICIT_OBSERVATION), records[0])
                    candidate.write_bytes(content)
                    self.assertEqual(mime_recovery._observe_explicit_candidate_created(handle), records)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft == 'explicit-prepare':
                before = target.read_bytes()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    mime_recovery._stage_explicit_candidate_observation(handle)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_prepare(name, data):
                            create(name, data)
                            if name == installation_registry.DESKTOP_PREPARE:
                                os._exit(203)
                        with patch.object(handle, 'create', side_effect=exit_after_prepare):
                            mime_recovery._stage_explicit_candidate_prepare(handle)
                    os._exit(204)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 203)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    saved = mime_recovery._observe_explicit_candidate_prepare(handle)
                    self.assertEqual(mime_recovery._stage_explicit_candidate_prepare(handle), saved)
                    target.write_bytes(before.replace(b'other.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._cancel_explicit_candidate_prepare(handle)
                    self.assertEqual(handle.read(installation_registry.MIME_EXPLICIT_OBSERVATION), saved[0])
                    self.assertEqual(handle.read(installation_registry.DESKTOP_PREPARE), saved[1])
                    target.write_bytes(before)
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        remove = handle.remove_desktop_record
                        def exit_after_remove(name, value):
                            remove(name, value)
                            os._exit(205)
                        with patch.object(handle, 'remove_desktop_record', side_effect=exit_after_remove):
                            mime_recovery._cancel_explicit_candidate_prepare(handle)
                    os._exit(206)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 205)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(handle.mime_names(), {installation_registry.MIME_EXPLICIT_OBSERVATION})
                    mime_recovery._cancel_explicit_candidate_observation(handle)
                    self.assertFalse(handle.mime_names())
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertFalse((apps / 'dpane.desktop').exists())
                return
            if default_draft == 'explicit-observation':
                before = target.read_bytes()
                marker = installation_registry.MIME_EXPLICIT_OBSERVATION
                child = os.fork()
                if child == 0:
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        create = handle.create
                        def exit_after_observation(name, data):
                            create(name, data)
                            if name == marker:
                                os._exit(201)
                        with patch.object(handle, 'create', side_effect=exit_after_observation):
                            mime_recovery._stage_explicit_candidate_observation(handle)
                    os._exit(202)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 201)
                with self.assertRaises(installation_registry.RegistryError):
                    with installation_registry.acquire(mime_recovery=True):
                        pass
                with self.assertRaises(installation_install.InstallationError):
                    installer.register_candidate()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    saved = mime_recovery._resume_explicit_candidate_observation(handle)
                    self.assertFalse(json.loads(saved[0])['authorizes_write'])
                    fd = os.open(marker, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                    try:
                        os.write(fd, b'corrupt')
                    finally:
                        os.close(fd)
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_explicit_candidate_observation(handle)
                    fd = os.open(marker, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                    try:
                        os.write(fd, saved[0])
                    finally:
                        os.close(fd)
                    target.write_bytes(before.replace(b'other.desktop;', b'foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_explicit_candidate_observation(handle)
                    self.assertEqual(handle.read(marker), saved)
                    target.write_bytes(before)
                    self.assertEqual(mime_recovery._resume_explicit_candidate_observation(handle), saved)
                    mime_recovery._cancel_explicit_candidate_observation(handle)
                    self.assertFalse(handle.mime_names())
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertFalse((apps / 'dpane.desktop').exists())
                return
            if default_draft == 'explicit-guard-entry':
                installer.register_candidate(_experimental_guard=True)
                installer.register_candidate(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_explicit_association_applied(handle), 'applied')
                self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
                self.assertIn(b'text/plain=unrelated.desktop;', target.read_bytes())
                self.assertTrue((apps / 'dpane.desktop').exists())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('real-maintenance-active-default', 'real-maintenance-rearmed'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                mime_recovery.set_default_file_manager(_experimental_guard=True)
                expected_default = 'dpane.desktop'
                if default_draft == 'real-maintenance-rearmed':
                    mime_recovery.restore(_experimental_guard=True)
                    expected_default = 'other.desktop'
                self._candidate('1.2')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.names()
                    mime_names = handle.mime_names()
                    menu_names = handle.menu_names()
                    records = {name: handle.read(name) for name in names | mime_names | menu_names}
                before = target.read_bytes()
                candidate = apps / 'dpane.desktop'
                candidate_before = candidate.read_bytes(), candidate.stat().st_ino
                self.assertEqual(candidate_default_probe._query_effective(), expected_default)
                for operation in (lambda: installer.update('1.2', _experimental_guard=True),
                                  lambda: installer.prune('1.0', _experimental_guard=True)):
                    with self.assertRaises(installation_install.InstallationError):
                        operation()
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        self.assertEqual(handle.names(), names)
                        self.assertEqual(handle.mime_names(), mime_names)
                        self.assertEqual(handle.menu_names(), menu_names)
                        self.assertEqual({name: handle.read(name) for name in names | mime_names | menu_names}, records)
                    self.assertEqual(target.read_bytes(), before)
                    self.assertEqual((candidate.read_bytes(), candidate.stat().st_ino), candidate_before)
                    self.assertEqual(candidate_default_probe._query_effective(), expected_default)
                if default_draft == 'real-maintenance-active-default':
                    mime_recovery.restore(_experimental_guard=True)
                mime_recovery.restore_candidate_registration(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                installer.update('1.2')
                installer.prune('1.0')
                installer.register_candidate(_experimental_guard=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft in ('real-guarded-prune', 'real-guarded-prune-full', 'real-guarded-prune-crash-before',
                                 'real-guarded-prune-crash-after', 'real-guarded-prune-crash-pending',
                                 'real-guarded-prune-crash-observation'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                config_before = target.read_bytes()
                if default_draft in ('real-guarded-prune', 'real-guarded-prune-full'):
                    installer.prune('1.0', _experimental_guard=True)
                else:
                    child = os.fork()
                    if child == 0:
                        if default_draft.endswith(('pending', 'observation')):
                            create = installation_registry.RegistryHandle.create
                            def exit_after_record(instance, name, data):
                                create(instance, name, data)
                                wanted = (installation_registry.PENDING if default_draft.endswith('pending') else
                                          installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)
                                if name == wanted:
                                    os._exit(179)
                            with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_record):
                                installer.prune('1.0', _experimental_guard=True)
                        elif default_draft.endswith('before'):
                            with patch.object(installation_registry.RegistryHandle, 'commit_staged',
                                              side_effect=lambda *_args: os._exit(173)):
                                installer.prune('1.0', _experimental_guard=True)
                        else:
                            unlink = os.unlink
                            def exit_before_cleanup(name, *args, **kwargs):
                                if name == installation_registry.PENDING:
                                    os._exit(174)
                                return unlink(name, *args, **kwargs)
                            with patch.object(os, 'unlink', side_effect=exit_before_cleanup):
                                installer.prune('1.0', _experimental_guard=True)
                        os._exit(175)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status),
                                     179 if default_draft.endswith(('pending', 'observation')) else
                                     (173 if default_draft.endswith('before') else 174))
                    expected = 'cancel-prune' if default_draft.endswith(('pending', 'observation')) else 'prune'
                    self.assertEqual(installer._resume_guarded_maintenance_experiment(), expected)
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                    self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                    self.assertNotIn(installation_registry.MIME_GUARD_MAINTENANCE_REBIND, handle.mime_names())
                    record = json.loads(handle.read(installation_registry.COMMITTED)[0])
                    self.assertEqual(record['contract']['version'], '1.1')
                    if default_draft.endswith(('pending', 'observation')):
                        self.assertIn('1.0', record['retained'])
                    else:
                        self.assertNotIn('1.0', record['retained'])
                if default_draft == 'real-guarded-prune-full':
                    subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    mime_recovery.restore(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    target.write_bytes(target.read_bytes() + b'text/html=unrelated-after-prune.desktop;\n')
                    mime_recovery.restore_candidate_registration(_experimental_guard=True)
                    self.assertIn(b'text/html=unrelated-after-prune.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    installer.uninstall()
                return
            if default_draft in ('real-guarded-update', 'real-guarded-update-full', 'real-guarded-update-crash-before',
                                 'real-guarded-update-crash-after', 'real-guarded-update-crash-pending',
                                 'real-guarded-update-crash-observation', 'real-guarded-update-crash-source',
                                 'real-guarded-update-crash-stage', 'real-guarded-update-crash-transition',
                                 'real-guarded-update-crash-anchor', 'real-guarded-update-crash-rebind',
                                 'real-guarded-update-crash-rebind-cleanup'):
                installer.register_candidate(_experimental_guard=True)
                config_before = target.read_bytes()
                self._candidate('1.1')
                if default_draft in ('real-guarded-update', 'real-guarded-update-full'):
                    installer.update('1.1', _experimental_guard=True)
                else:
                    child = os.fork()
                    if child == 0:
                        if default_draft.endswith(('anchor', 'rebind')):
                            create = installation_registry.RegistryHandle.create
                            def exit_after_rebind_record(instance, name, data):
                                create(instance, name, data)
                                wanted = (installation_registry.MIME_GUARD_ANCHOR_A if default_draft.endswith('anchor')
                                          else installation_registry.MIME_GUARD_MAINTENANCE_REBIND)
                                if name == wanted:
                                    os._exit(183)
                            with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_rebind_record):
                                installer.update('1.1', _experimental_guard=True)
                        elif default_draft.endswith('rebind-cleanup'):
                            unlink = os.unlink
                            def exit_after_observation_removal(name, *args, **kwargs):
                                unlink(name, *args, **kwargs)
                                if name == installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION:
                                    os._exit(184)
                            with patch.object(os, 'unlink', side_effect=exit_after_observation_removal):
                                installer.update('1.1', _experimental_guard=True)
                        elif default_draft.endswith('stage'):
                            def create_partial(_source, versions_fd, stage, _path):
                                os.mkdir(stage, 0o700, dir_fd=versions_fd)
                                os._exit(181)
                            with patch.object(installation_install, '_copy_candidate', side_effect=create_partial):
                                installer.update('1.1', _experimental_guard=True)
                        elif default_draft.endswith('transition'):
                            replace = os.replace
                            def exit_before_transition(src, dst, *args, **kwargs):
                                if src == installation_registry.TRANSITION:
                                    os._exit(182)
                                return replace(src, dst, *args, **kwargs)
                            with patch.object(os, 'replace', side_effect=exit_before_transition):
                                installer.update('1.1', _experimental_guard=True)
                        elif default_draft.endswith(('pending', 'observation', 'source')):
                            create = installation_registry.RegistryHandle.create
                            def exit_after_record(instance, name, data):
                                create(instance, name, data)
                                wanted = (installation_registry.PENDING if default_draft.endswith('pending') else
                                          installation_registry.MIME_GUARD_MAINTENANCE_SOURCE if default_draft.endswith('source') else
                                          installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)
                                if name == wanted:
                                    os._exit(180)
                            with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_record):
                                installer.update('1.1', _experimental_guard=True)
                        elif default_draft.endswith('before'):
                            with patch.object(installation_registry.RegistryHandle, 'commit_staged',
                                              side_effect=lambda *_args: os._exit(176)):
                                installer.update('1.1', _experimental_guard=True)
                        else:
                            unlink = os.unlink
                            def exit_before_cleanup(name, *args, **kwargs):
                                if name == installation_registry.PENDING:
                                    os._exit(177)
                                return unlink(name, *args, **kwargs)
                            with patch.object(os, 'unlink', side_effect=exit_before_cleanup):
                                installer.update('1.1', _experimental_guard=True)
                        os._exit(178)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status),
                                     183 if default_draft.endswith(('anchor', 'rebind')) else
                                     184 if default_draft.endswith('rebind-cleanup') else
                                     181 if default_draft.endswith('stage') else
                                     182 if default_draft.endswith('transition') else
                                     180 if default_draft.endswith(('pending', 'observation', 'source')) else
                                     (176 if default_draft.endswith('before') else 177))
                    if default_draft.endswith(('source', 'stage', 'transition', 'anchor')):
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            names = handle.names() | handle.mime_names() | handle.menu_names()
                            saved = {name: handle.read(name) for name in names}
                        runtime = installation_paths.release_layout().parent / 'runtime'
                        target_link = os.readlink(runtime / 'current')
                        if default_draft.endswith('stage'):
                            self.assertTrue((runtime / 'versions' / '1.1.staging').is_dir())
                        if default_draft.endswith('transition'):
                            self.assertIn(installation_registry.TRANSITION, names)
                        with self.assertRaises(installation_install.InstallationError):
                            installer._resume_guarded_maintenance_experiment()
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                            self.assertEqual({name: handle.read(name) for name in names}, saved)
                        self.assertEqual(target.read_bytes(), config_before)
                        self.assertEqual(os.readlink(runtime / 'current'), target_link)
                        if default_draft.endswith('stage'):
                            self.assertTrue((runtime / 'versions' / '1.1.staging').is_dir())
                        return
                    if default_draft.endswith(('before', 'observation')):
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            names = handle.names() | handle.mime_names() | handle.menu_names()
                            saved = {name: handle.read(name) for name in names}
                        candidate_before = (apps / 'dpane.desktop').read_bytes()
                        target.write_bytes(config_before + b'inode/directory=foreign.desktop;\n')
                        with self.assertRaises(installation_install.InstallationError):
                            installer._resume_guarded_maintenance_experiment()
                        with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                            self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                            self.assertEqual({name: handle.read(name) for name in names}, saved)
                        self.assertEqual((apps / 'dpane.desktop').read_bytes(), candidate_before)
                        self.assertIn(b'inode/directory=foreign.desktop;', target.read_bytes())
                        target.write_bytes(config_before)
                    expected = 'cancel-update' if default_draft.endswith(('pending', 'observation')) else 'update'
                    self.assertEqual(installer._resume_guarded_maintenance_experiment(), expected)
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                    self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                    self.assertNotIn(installation_registry.MIME_GUARD_MAINTENANCE_REBIND, handle.mime_names())
                    record = json.loads(handle.read(installation_registry.COMMITTED)[0])
                    if default_draft.endswith(('pending', 'observation')):
                        self.assertEqual(record['contract']['version'], '1.0')
                        self.assertNotIn('1.0', record['retained'])
                    else:
                        self.assertEqual(record['contract']['version'], '1.1')
                        self.assertIn('1.0', record['retained'])
                if default_draft == 'real-guarded-update-full':
                    subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    mime_recovery.restore(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    target.write_bytes(target.read_bytes() + b'text/html=unrelated-after-update.desktop;\n')
                    mime_recovery.restore_candidate_registration(_experimental_guard=True)
                    self.assertIn(b'text/html=unrelated-after-update.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    installer.uninstall()
                return
            if default_draft in ('observe-maintenance', 'observe-maintenance-committed',
                                 'observe-prune-committed', 'observe-maintenance-default',
                                 'observe-new-runtime-before-commit'):
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                if default_draft == 'observe-maintenance-default':
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    committed = handle.read(installation_registry.COMMITTED)
                    layout = installation_paths.release_layout()
                    source = installation_operation.parse(committed[0], parent=layout.parent,
                                                           forwarder_dir=layout.forwarder_dir)
                    names = handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    config_before = target.read_bytes()
                    retained = dict(source['retained'])
                    retained[source['contract']['version']] = source['runtime_files']
                    update = dict(source, operation='update',
                                  contract=dict(source['contract'], version='1.2'),
                                  retained=retained, prune=None, uninstall=None,
                                  previous={'sha256': installation_operation.previous_digest(committed[0])})
                    prune = dict(source, operation='prune', retained={},
                                 prune={'version': '1.0', 'files': source['retained']['1.0']},
                                 uninstall=None,
                                 previous={'sha256': installation_operation.previous_digest(committed[0])})
                    values = (prune,) if default_draft == 'observe-prune-committed' else (update, prune)
                    for value in values:
                        raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
                        handle.create(installation_registry.PENDING, raw)
                        if default_draft == 'observe-maintenance-default':
                            with self.assertRaises(mime_recovery.MimeRecoveryError):
                                mime_recovery._stage_guarded_maintenance_observation(handle)
                            self.assertEqual(handle.read(installation_registry.PENDING)[0], raw)
                            self.assertEqual(handle.mime_names(), names)
                            self.assertEqual(target.read_bytes(), config_before)
                            return
                        self.assertEqual(mime_recovery._observe_guarded_maintenance_pending(handle),
                                         value['operation'])
                        if value['operation'] == 'update':
                            marker_name = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
                            source_name = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
                            handle.create(source_name, b'incomplete')
                            partial_source = handle.read(source_name)
                            with self.assertRaises(mime_recovery.MimeRecoveryError):
                                mime_recovery._stage_guarded_maintenance_observation(handle)
                            self.assertEqual(handle.read(source_name), partial_source)
                            os.unlink(source_name, dir_fd=handle.registry)
                            handle.create(marker_name, b'{')
                            partial = handle.read(marker_name)
                            with self.assertRaises((mime_recovery.MimeRecoveryError, ValueError)):
                                mime_recovery._resume_guarded_maintenance_observation(handle)
                            self.assertEqual(handle.read(marker_name), partial)
                            # Isolated fixture cleanup only; incomplete records are not adopted.
                            os.unlink(marker_name, dir_fd=handle.registry)
                            child = os.fork()
                            if child == 0:
                                create = handle.create
                                def exit_after_observation(name, data):
                                    create(name, data)
                                    if name == installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION:
                                        os._exit(161)
                                with patch.object(handle, 'create', side_effect=exit_after_observation):
                                    mime_recovery._stage_guarded_maintenance_observation(handle)
                                os._exit(162)
                            _, status = os.waitpid(child, 0)
                            self.assertEqual(os.waitstatus_to_exitcode(status), 161)
                        else:
                            mime_recovery._stage_guarded_maintenance_observation(handle)
                        evidence = mime_recovery._resume_guarded_maintenance_observation(handle)
                        self.assertFalse(evidence['authorizes_write'])
                        self.assertEqual(evidence['operation'], value['operation'])
                        if default_draft == 'observe-new-runtime-before-commit':
                            import candidate_desktop
                            runtime = layout.parent / 'runtime'
                            with self.assertRaises(installation_launch.LaunchError):
                                installer._observe_guarded_maintenance_pending_runtime(handle)
                            version = runtime / 'versions' / '1.2'
                            shutil.copytree(runtime / 'versions' / '1.1', version)
                            (version / installation_launch.MARKER).write_text(json.dumps(
                                {'schema': 1, 'version': '1.2', 'files': value['runtime_files']},
                                sort_keys=True))
                            (runtime / 'current').unlink()
                            (runtime / 'current').symlink_to('versions/1.2')
                            with self.assertRaises(candidate_desktop.CandidateDesktopError):
                                mime_recovery._resume_guarded_maintenance_observation(handle)
                            self.assertFalse(mime_recovery._resume_guarded_maintenance_observation(
                                handle, independent=True)['authorizes_write'])
                            self.assertEqual(installer._observe_guarded_maintenance_pending_runtime(handle), 'update')
                            self.assertEqual(target.read_bytes(), config_before)
                            return
                        if default_draft in ('observe-maintenance-committed', 'observe-prune-committed'):
                            pending = handle.read(installation_registry.PENDING)
                            child = os.fork()
                            if child == 0:
                                unlink = os.unlink
                                def exit_before_pending_cleanup(name, *args, **kwargs):
                                    if name == installation_registry.PENDING:
                                        os._exit(165)
                                    return unlink(name, *args, **kwargs)
                                with patch.object(os, 'unlink', side_effect=exit_before_pending_cleanup):
                                    handle.commit_staged(pending, committed)
                                os._exit(166)
                            _, status = os.waitpid(child, 0)
                            self.assertEqual(os.waitstatus_to_exitcode(status), 165)
                            self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(handle), value['operation'])
                            self.assertEqual(handle.read(installation_registry.PENDING), pending)
                            handle.remove(installation_registry.PENDING, pending)
                            self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(handle), value['operation'])
                            snapshot_name = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
                            snapshot = handle.read(snapshot_name)
                            fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, b'corrupt')
                            finally:
                                os.close(fd)
                            with self.assertRaises(mime_recovery.MimeRecoveryError):
                                mime_recovery._observe_guarded_maintenance_committed(handle)
                            self.assertEqual(handle.read(snapshot_name)[0], b'corrupt')
                            fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, snapshot[0])
                            finally:
                                os.close(fd)
                            self.assertEqual(mime_recovery._observe_guarded_maintenance_committed(handle), value['operation'])
                            if value['operation'] == 'prune':
                                with self.assertRaises(installation_install.InstallationError):
                                    installer._observe_guarded_maintenance_runtime(handle)
                                # Isolated fixture simulates the separately completed version removal.
                                shutil.rmtree(layout.parent / 'runtime' / 'versions' / '1.0')
                                self.assertEqual(installer._observe_guarded_maintenance_runtime(handle), 'prune')
                            else:
                                with self.assertRaises(installation_launch.LaunchError):
                                    installer._observe_guarded_maintenance_runtime(handle)
                                # Isolated fixture simulates a published version with identical payload.
                                runtime = layout.parent / 'runtime'
                                version = runtime / 'versions' / '1.2'
                                shutil.copytree(runtime / 'versions' / '1.1', version)
                                (version / installation_launch.MARKER).write_text(json.dumps(
                                    {'schema': 1, 'version': '1.2', 'files': value['runtime_files']},
                                    sort_keys=True))
                                (runtime / 'current').unlink()
                                (runtime / 'current').symlink_to('versions/1.2')
                                self.assertEqual(installer._observe_guarded_maintenance_runtime(handle), 'update')
                            plan = installer._plan_guarded_maintenance_anchor(handle)
                            self.assertFalse(plan['authorizes_write'])
                            self.assertEqual(plan['operation'], value['operation'])
                            anchor_name = installation_registry.MIME_GUARD_ANCHOR_A
                            if value['operation'] == 'update':
                                child = os.fork()
                                if child == 0:
                                    create = handle.create
                                    def exit_after_rebind(name, data):
                                        create(name, data)
                                        if name == installation_registry.MIME_GUARD_MAINTENANCE_REBIND:
                                            os._exit(167)
                                    with patch.object(handle, 'create', side_effect=exit_after_rebind):
                                        installer._stage_guarded_maintenance_rebind(handle)
                                    os._exit(168)
                                _, status = os.waitpid(child, 0)
                                self.assertEqual(os.waitstatus_to_exitcode(status), 167)
                                marker_name = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
                                marker = handle.read(marker_name)
                                fd = os.open(marker_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                                try:
                                    os.write(fd, b'corrupt')
                                finally:
                                    os.close(fd)
                                with self.assertRaises(installation_install.InstallationError):
                                    installer._resume_guarded_maintenance_rebind(handle)
                                self.assertEqual(handle.read(marker_name)[0], b'corrupt')
                                fd = os.open(marker_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                                try:
                                    os.write(fd, marker[0])
                                finally:
                                    os.close(fd)
                                child = os.fork()
                                if child == 0:
                                    unlink = os.unlink
                                    def exit_after_marker(name, *args, **kwargs):
                                        unlink(name, *args, **kwargs)
                                        if name == marker_name:
                                            os._exit(169)
                                    with patch.object(os, 'unlink', side_effect=exit_after_marker):
                                        installer._resume_guarded_maintenance_rebind(handle)
                                    os._exit(170)
                                _, status = os.waitpid(child, 0)
                                self.assertEqual(os.waitstatus_to_exitcode(status), 169)
                                self.assertEqual(installer._resume_guarded_maintenance_rebind(handle), 'update')
                            else:
                                child = os.fork()
                                if child == 0:
                                    create = handle.create
                                    def exit_before_rebind_record(name, data):
                                        create(name, data)
                                        if name == anchor_name:
                                            os._exit(171)
                                    with patch.object(handle, 'create', side_effect=exit_before_rebind_record):
                                        installer._stage_guarded_maintenance_rebind(handle)
                                    os._exit(172)
                                _, status = os.waitpid(child, 0)
                                self.assertEqual(os.waitstatus_to_exitcode(status), 171)
                                orphan_anchor = handle.read(anchor_name)
                                with self.assertRaises(installation_install.InstallationError):
                                    installer._stage_guarded_maintenance_rebind(handle)
                                self.assertEqual(handle.read(anchor_name), orphan_anchor)
                                # Isolated fixture cleanup; product preserves the incomplete anchor.
                                os.unlink(anchor_name, dir_fd=handle.registry)
                                self.assertEqual(installer._stage_guarded_maintenance_rebind(handle), 'prune')
                            self.assertEqual(handle.read(anchor_name)[0], mime_recovery._json(plan['anchor']))
                            self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                            saved_source = handle.read(snapshot_name)
                            fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, b'corrupt')
                            finally:
                                os.close(fd)
                            with self.assertRaises(mime_recovery.MimeRecoveryError):
                                mime_recovery._observe_guarded_candidate_base(handle)
                            fd = os.open(snapshot_name, os.O_WRONLY | os.O_TRUNC, dir_fd=handle.registry)
                            try:
                                os.write(fd, saved_source[0])
                            finally:
                                os.close(fd)
                            mime_recovery._resume_guarded_default_merge(handle)
                            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                            mime_recovery._resume_guarded_default_merge(handle, undo=True)
                            mime_recovery._stage_guarded_candidate_rearm(handle)
                            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                            self.assertEqual(mime_recovery._observe_guarded_candidate_base(handle), 'applied')
                            self.assertEqual(target.read_bytes(), config_before)
                            self.assertEqual({name: handle.read(name) for name in names}, records)
                            target.write_bytes(config_before + b'text/html=unrelated-after-maintenance.desktop;\n')
                            self.assertEqual(mime_recovery._resume_guarded_candidate_removal_experiment(handle), 'removed')
                            self.assertFalse(handle.mime_names())
                            self.assertIn(b'text/html=unrelated-after-maintenance.desktop;', target.read_bytes())
                            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                            handle.close()
                            installer.uninstall()
                            self.assertIn(b'text/html=unrelated-after-maintenance.desktop;', target.read_bytes())
                            return
                        marker = handle.read(installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)
                        before_change = target.read_bytes()
                        target.write_bytes(before_change + b'inode/directory=foreign.desktop;\n')
                        with self.assertRaises((mime_recovery.MimeRecoveryError, ValueError)):
                            mime_recovery._cancel_guarded_maintenance_observation(handle)
                        self.assertEqual(handle.read(installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION), marker)
                        target.write_bytes(before_change)
                        mime_recovery._cancel_guarded_maintenance_observation(handle)
                        if value['operation'] == 'prune':
                            mime_recovery._stage_guarded_maintenance_observation(handle)
                            child = os.fork()
                            if child == 0:
                                unlink = os.unlink
                                def exit_after_marker_removal(name, *args, **kwargs):
                                    unlink(name, *args, **kwargs)
                                    if name == installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION:
                                        os._exit(163)
                                with patch.object(os, 'unlink', side_effect=exit_after_marker_removal):
                                    mime_recovery._cancel_guarded_maintenance_observation(handle)
                                os._exit(164)
                            _, status = os.waitpid(child, 0)
                            self.assertEqual(os.waitstatus_to_exitcode(status), 163)
                            source_name = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
                            orphan = handle.read(source_name)
                            with self.assertRaises(mime_recovery.MimeRecoveryError):
                                mime_recovery._stage_guarded_maintenance_observation(handle)
                            self.assertEqual(handle.read(source_name), orphan)
                            # Isolated fixture cleanup; product leaves unknown source records intact.
                            os.unlink(source_name, dir_fd=handle.registry)
                        self.assertEqual(target.read_bytes(), config_before)
                        self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                        handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                    foreign = dict(update, mime_recovery=None)
                    raw = (json.dumps(foreign, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    handle.create(installation_registry.PENDING, raw)
                    with self.assertRaises(installation_operation.OperationRecordError):
                        mime_recovery._observe_guarded_maintenance_pending(handle)
                    self.assertEqual(handle.read(installation_registry.PENDING)[0], raw)
                    self.assertEqual(target.read_bytes(), config_before)
                    handle.remove(installation_registry.PENDING, handle.read(installation_registry.PENDING))
                return
            if default_draft == 'update-prune-guard':
                self._candidate('1.1')
                installer.update('1.1')
                installer.register_candidate(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.names() | handle.mime_names() | handle.menu_names()
                    records = {name: handle.read(name) for name in names}
                config_before = target.read_bytes()
                self._candidate('1.2')
                with self.assertRaises(installation_install.InstallationError):
                    installer.update('1.2')
                with self.assertRaises(installation_install.InstallationError):
                    installer.prune('1.0')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                self.assertEqual(target.read_bytes(), config_before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft == 'explicit-driver':
                installer.register_candidate()
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.names() | handle.mime_names() | handle.menu_names()
                    records = {name: handle.read(name) for name in names}
                before = target.read_bytes()
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                return
            if default_draft == 'registration-driver':
                installer.register_candidate(_experimental_guard=True)
                installer.register_candidate(_experimental_guard=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                if default_draft == 'registration-driver':
                    self.assertEqual(mime_recovery._observe_experimental_guarded_association(handle), 'applied')
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    self.assertIn('dpane.desktop', candidate_default_probe._query_associated())
                    if original is not None:
                        self.assertIn(original, target.read_bytes())
                    handle.close()
                    self.assertEqual(installer.uninstall(_experimental_guard=True), 'candidate-restored')
                    self.assertEqual(target.read_bytes() if target.exists() else None, original)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    return
                draft = mime_recovery._stage_experimental_guard_draft(handle)
                mime_recovery._stage_experimental_guard_intent(handle)
                mime_recovery._stage_experimental_guard_temporary(handle)
                mime_recovery._publish_experimental_guard(handle)
                target.write_bytes(draft[2] + b'# external change\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._experimental_guarded_candidate_step(handle)
                self.assertFalse((apps / 'dpane.desktop').exists())
                target.write_bytes(draft[2])
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_prepare(name, content):
                        create(name, content)
                        if name == installation_registry.DESKTOP_PREPARE:
                            os._exit(113)
                    with patch.object(handle, 'create', side_effect=exit_after_prepare):
                        mime_recovery._experimental_guarded_candidate_step(handle)
                    os._exit(114)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 113)
                self.assertFalse((apps / 'dpane.desktop').exists())
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_metadata(name, content):
                        create(name, content)
                        if name == installation_registry.DESKTOP_METADATA:
                            os._exit(115)
                    with patch.object(handle, 'create', side_effect=exit_after_metadata):
                        mime_recovery._experimental_guarded_candidate_step(handle)
                    os._exit(116)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 115)
                self.assertEqual(mime_recovery._experimental_guarded_candidate_step(handle), 'created')
                self.assertTrue((apps / 'dpane.desktop').is_file())
                self.assertEqual(target.read_bytes(), draft[2])
                if original is not None:
                    self.assertIn(original, target.read_bytes())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertIn('dpane.desktop', candidate_default_probe._query_associated())
                self.assertEqual(mime_recovery._stage_experimental_guarded_association(handle), 'candidate')
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_active(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_ASSOC_ACTIVE:
                            os._exit(117)
                    with patch.object(handle, 'create', side_effect=exit_after_active):
                        mime_recovery._resume_experimental_guarded_association(handle)
                    os._exit(118)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 117)
                self.assertEqual(mime_recovery._observe_experimental_guarded_association(handle), 'prepared')
                target.write_bytes(draft[2] + b'# external change\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_guarded_association(handle)
                target.write_bytes(draft[2])
                child = os.fork()
                if child == 0:
                    commit = handle.commit_staged
                    def exit_after_commit(*args, **kwargs):
                        commit(*args, **kwargs)
                        os._exit(119)
                    with patch.object(handle, 'commit_staged', side_effect=exit_after_commit):
                        mime_recovery._resume_experimental_guarded_association(handle)
                    os._exit(120)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 119)
                self.assertEqual(mime_recovery._resume_experimental_guarded_association(handle), 'applied')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                if default_draft in ('driver-only', 'rearm-only'):
                    mime_recovery._validate_experimental_guarded_ready(handle)
                    handle.close()
                    original_stage = mime_recovery._stage_guarded_default_temporary
                    changed = []
                    def change_before_staging(view):
                        if not changed:
                            target.write_bytes(target.read_bytes() + b'text/plain=driver.desktop;\n')
                            changed.append(True)
                        return original_stage(view)
                    with patch.object(mime_recovery, '_stage_guarded_default_temporary', side_effect=change_before_staging):
                        mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertIn(b'text/plain=driver.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as ready:
                        mime_recovery._validate_experimental_guarded_ready(ready)
                    target.write_bytes(target.read_bytes() + b'text/html=driver-undo.desktop;\n')
                    child = os.fork()
                    if child == 0:
                        create = installation_registry.RegistryHandle.create
                        def exit_after_rearm_stage(view, name, content):
                            create(view, name, content)
                            if name == installation_registry.MIME_GUARD_REARM_STAGED:
                                os._exit(153)
                        with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_rearm_stage):
                            mime_recovery.restore(_experimental_guard=True)
                        os._exit(154)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 153)
                    staged_path = (self.home / '.local/state' / installation_registry.REGISTRY /
                                   installation_registry.MIME_GUARD_REARM_STAGED)
                    staged_bytes = staged_path.read_bytes()
                    staged_path.write_bytes(staged_bytes + b' ')
                    with self.assertRaises(ValueError):
                        mime_recovery.restore(_experimental_guard=True)
                    staged_path.write_bytes(staged_bytes)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_during_rearm_cleanup(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_GUARD_DEFAULT_APPLY_INTENT:
                                os._exit(155)
                        with patch.object(os, 'unlink', side_effect=exit_during_rearm_cleanup):
                            mime_recovery.restore(_experimental_guard=True)
                        os._exit(156)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 155)
                    self.assertEqual(mime_recovery.restore(_experimental_guard=True), 'restore-default')
                    self.assertIn(b'text/plain=driver.desktop;', target.read_bytes())
                    self.assertIn(b'text/html=driver-undo.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as ready:
                        mime_recovery._validate_experimental_guarded_ready(ready)
                    self.assertEqual(mime_recovery.restore(_experimental_guard=True), 'restore-default')
                    if default_draft == 'rearm-only':
                        return
                    mime_recovery.set_default_file_manager(_experimental_guard=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    self.assertEqual(mime_recovery.restore(_experimental_guard=True), 'restore-default')
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as ready:
                        mime_recovery._validate_experimental_guarded_ready(ready)
                        self.assertIn(installation_registry.MIME_GUARD_ANCHOR_B, ready.mime_names())
                    installer.register_candidate(_experimental_guard=True)
                    original_release = mime_recovery._stage_experimental_guard_release_intent
                    release_changed = []
                    def change_before_release(view):
                        if not release_changed:
                            target.write_bytes(target.read_bytes() + b'text/css=release.desktop;\n')
                            release_changed.append(True)
                        return original_release(view)
                    with patch.object(mime_recovery, '_stage_experimental_guard_release_intent', side_effect=change_before_release):
                        mime_recovery.restore_candidate_registration(_experimental_guard=True)
                    self.assertIn(b'text/plain=driver.desktop;', target.read_bytes())
                    self.assertIn(b'text/html=driver-undo.desktop;', target.read_bytes())
                    self.assertIn(b'text/css=release.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    installer.uninstall()
                    return
                if default_draft:
                    current = target.read_bytes() + b'text/xml=viewer.desktop;\n'
                    target.write_bytes(current)
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_after_draft(name, content):
                            create(name, content)
                            if name == installation_registry.MIME_GUARD_DEFAULT_DRAFT:
                                os._exit(133)
                        with patch.object(handle, 'create', side_effect=exit_after_draft):
                            mime_recovery._stage_guarded_default_draft(handle)
                        os._exit(134)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 133)
                    evidence, observed, planned = mime_recovery._resume_guarded_default_draft(handle)
                    self.assertEqual(observed, current)
                    self.assertIn(b'text/xml=viewer.desktop;', planned)
                    self.assertIn(b'inode/directory=dpane.desktop;', planned)
                    self.assertEqual(target.read_bytes(), current)
                    current += b'text/css=style.desktop;\n'
                    target.write_bytes(current)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_draft_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_GUARD_DEFAULT_PROPOSED:
                                os._exit(145)
                        with patch.object(os, 'unlink', side_effect=exit_after_draft_unlink):
                            mime_recovery._cancel_guarded_default_draft(handle)
                        os._exit(146)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 145)
                    mime_recovery._cancel_guarded_default_draft(handle)
                    evidence, observed, planned = mime_recovery._stage_guarded_default_draft(handle)
                    self.assertEqual(observed, current)
                    self.assertIn(b'text/css=style.desktop;', planned)
                    intent = mime_recovery._stage_guarded_default_apply_intent(handle)
                    self.assertFalse(json.loads(intent[0])['authorizes_write'])
                    self.assertEqual(mime_recovery._validate_guarded_default_apply_intent(handle), intent)
                    target.write_bytes(current + b'# changed\n')
                    with self.assertRaises(ValueError):
                        mime_recovery._validate_guarded_default_apply_intent(handle)
                    self.assertEqual(target.read_bytes(), current + b'# changed\n')
                    target.write_bytes(current)
                    self.assertEqual(mime_recovery._validate_guarded_default_apply_intent(handle), intent)
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_before_staged(name, content):
                            if name == installation_registry.MIME_GUARD_DEFAULT_STAGED:
                                os._exit(143)
                            create(name, content)
                        with patch.object(handle, 'create', side_effect=exit_before_staged):
                            mime_recovery._stage_guarded_default_temporary(handle)
                        os._exit(144)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 143)
                    temporary = config / json.loads(intent[0])['temporary']
                    self.assertEqual(temporary.read_bytes(), planned)
                    with self.assertRaises(ValueError):
                        mime_recovery._stage_guarded_default_temporary(handle)
                    self.assertEqual(target.read_bytes(), current)
                    # The test owns this isolated object; production never adopts it by name.
                    temporary.unlink()
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_after_staged(name, content):
                            create(name, content)
                            if name == installation_registry.MIME_GUARD_DEFAULT_STAGED:
                                os._exit(135)
                        with patch.object(handle, 'create', side_effect=exit_after_staged):
                            mime_recovery._stage_guarded_default_temporary(handle)
                        os._exit(136)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 135)
                    staged = mime_recovery._validate_guarded_default_temporary(handle)
                    temporary = config / json.loads(intent[0])['temporary']
                    self.assertEqual(temporary.read_bytes(), planned)
                    temporary.write_bytes(planned + b'# changed\n')
                    with self.assertRaises(ValueError):
                        mime_recovery._validate_guarded_default_temporary(handle)
                    temporary.write_bytes(planned)
                    self.assertEqual(mime_recovery._validate_guarded_default_temporary(handle), staged)
                    current += b'text/markdown=notes.desktop;\n'
                    target.write_bytes(current)
                    target.write_bytes(current.replace(b'inode/directory=other.desktop;',
                                                       b'inode/directory=foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._cancel_guarded_default_temporary(handle)
                    self.assertEqual(temporary.read_bytes(), planned)
                    target.write_bytes(current)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_temp_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == temporary.name:
                                os._exit(149)
                        with patch.object(os, 'unlink', side_effect=exit_after_temp_unlink):
                            mime_recovery._cancel_guarded_default_temporary(handle)
                        os._exit(150)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 149)
                    mime_recovery._cancel_guarded_default_temporary(handle)
                    mime_recovery._cancel_guarded_default_intent(handle)
                    mime_recovery._cancel_guarded_default_draft(handle)
                    _, observed, planned = mime_recovery._stage_guarded_default_draft(handle)
                    self.assertEqual(observed, current)
                    self.assertIn(b'text/markdown=notes.desktop;', planned)
                    intent = mime_recovery._stage_guarded_default_apply_intent(handle)
                    staged = mime_recovery._stage_guarded_default_temporary(handle)
                    target.write_bytes(current.replace(b'inode/directory=other.desktop;',
                                                       b'inode/directory=foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._validate_guarded_default_temporary(handle)
                    target.write_bytes(current)
                    self.assertEqual(mime_recovery._stage_guarded_default_replace(handle), 'before-replace')
                    current += b'text/tab-separated-values=table.desktop;\n'
                    target.write_bytes(current)
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_guarded_default_replace(handle)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_authority_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_GUARD_DEFAULT_REPLACE:
                                os._exit(151)
                        with patch.object(os, 'unlink', side_effect=exit_after_authority_unlink):
                            mime_recovery._cancel_guarded_default_replace(handle)
                        os._exit(152)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 151)
                    mime_recovery._cancel_guarded_default_replace(handle)
                    mime_recovery._cancel_guarded_default_temporary(handle)
                    mime_recovery._cancel_guarded_default_intent(handle)
                    mime_recovery._cancel_guarded_default_draft(handle)
                    _, observed, planned = mime_recovery._stage_guarded_default_draft(handle)
                    self.assertEqual(observed, current)
                    self.assertIn(b'text/tab-separated-values=table.desktop;', planned)
                    if default_draft == 'replace-cancel-only':
                        return
                    mime_recovery._stage_guarded_default_apply_intent(handle)
                    mime_recovery._stage_guarded_default_temporary(handle)
                    self.assertEqual(mime_recovery._stage_guarded_default_replace(handle), 'before-replace')
                    child = os.fork()
                    if child == 0:
                        replace = os.replace
                        def exit_after_replace(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if dst == 'mimeapps.list':
                                os._exit(137)
                        with patch.object(os, 'replace', side_effect=exit_after_replace):
                            mime_recovery._resume_guarded_default_replace(handle)
                        os._exit(138)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 137)
                    handle.close()
                    handle = installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True)
                    self.addCleanup(handle.close)
                    self.assertEqual(mime_recovery._resume_guarded_default_replace(handle), 'after-replace')
                    self.assertEqual(target.read_bytes(), planned)
                    self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                    with self.assertRaises(ValueError):
                        mime_recovery._cancel_guarded_default_replace(handle)
                    target.write_bytes(planned + b'# external\n')
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_guarded_default_replace(handle)
                    self.assertEqual(target.read_bytes(), planned + b'# external\n')
                    self.assertEqual(mime_recovery._observe_guarded_default_replace(handle, allow_after_unrelated=True),
                                     'after-replace')
                    target.write_bytes(planned.replace(b'inode/directory=dpane.desktop;',
                                                       b'inode/directory=foreign.desktop;'))
                    with self.assertRaises(ValueError):
                        mime_recovery._observe_guarded_default_replace(handle, allow_after_unrelated=True)
                    target.write_bytes(planned)
                    self.assertEqual(mime_recovery._observe_guarded_default_replace(handle), 'after-replace')
                    later = planned + b'text/html=browser.desktop;\n'
                    target.write_bytes(later)
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_after_undo_draft(name, content):
                            create(name, content)
                            if name == installation_registry.MIME_GUARD_DEFAULT_UNDO_DRAFT:
                                os._exit(139)
                        with patch.object(handle, 'create', side_effect=exit_after_undo_draft):
                            mime_recovery._stage_guarded_default_undo_draft(handle)
                        os._exit(140)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 139)
                    _, observed_undo, undo = mime_recovery._resume_guarded_default_undo_draft(handle)
                    self.assertEqual(observed_undo, later)
                    self.assertIn(b'text/html=browser.desktop;', undo)
                    self.assertIn(b'inode/directory=other.desktop;', undo)
                    self.assertEqual(target.read_bytes(), later)
                    later += b'text/calendar=calendar.desktop;\n'
                    target.write_bytes(later)
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_after_undo_cancel(name, content):
                            create(name, content)
                            if name == installation_registry.MIME_GUARD_DEFAULT_UNDO_CANCEL:
                                os._exit(147)
                        with patch.object(handle, 'create', side_effect=exit_after_undo_cancel):
                            mime_recovery._cancel_guarded_default_draft(handle, undo=True)
                        os._exit(148)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 147)
                    mime_recovery._cancel_guarded_default_draft(handle, undo=True)
                    _, observed_undo, undo = mime_recovery._stage_guarded_default_undo_draft(handle)
                    self.assertEqual(observed_undo, later)
                    self.assertIn(b'text/calendar=calendar.desktop;', undo)
                    undo_intent = mime_recovery._stage_guarded_default_undo_intent(handle)
                    self.assertFalse(json.loads(undo_intent[0])['authorizes_write'])
                    undo_staged = mime_recovery._stage_guarded_default_undo_temporary(handle)
                    self.assertEqual(mime_recovery._validate_guarded_default_undo_temporary(handle), undo_staged)
                    undo_temp = config / json.loads(undo_intent[0])['temporary']
                    self.assertEqual(undo_temp.read_bytes(), undo)
                    self.assertEqual(target.read_bytes(), later)
                    later += b'text/x-log=logs.desktop;\n'
                    target.write_bytes(later)
                    mime_recovery._cancel_guarded_default_temporary(handle, undo=True)
                    self.assertFalse(undo_temp.exists())
                    mime_recovery._cancel_guarded_default_intent(handle, undo=True)
                    mime_recovery._cancel_guarded_default_draft(handle, undo=True)
                    _, observed_undo, undo = mime_recovery._stage_guarded_default_undo_draft(handle)
                    self.assertEqual(observed_undo, later)
                    self.assertIn(b'text/x-log=logs.desktop;', undo)
                    undo_intent = mime_recovery._stage_guarded_default_undo_intent(handle)
                    undo_staged = mime_recovery._stage_guarded_default_undo_temporary(handle)
                    if default_draft == 'undo-cancel-only':
                        self.assertEqual(mime_recovery._validate_guarded_default_undo_temporary(handle), undo_staged)
                        return
                    self.assertEqual(mime_recovery._stage_guarded_default_undo_replace(handle), 'before-replace')
                    later += b'text/vcard=contacts.desktop;\n'
                    target.write_bytes(later)
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_guarded_default_undo_replace(handle)
                    mime_recovery._cancel_guarded_default_replace(handle, undo=True)
                    mime_recovery._cancel_guarded_default_temporary(handle, undo=True)
                    mime_recovery._cancel_guarded_default_intent(handle, undo=True)
                    mime_recovery._cancel_guarded_default_draft(handle, undo=True)
                    _, observed_undo, undo = mime_recovery._stage_guarded_default_undo_draft(handle)
                    self.assertEqual(observed_undo, later)
                    self.assertIn(b'text/vcard=contacts.desktop;', undo)
                    mime_recovery._stage_guarded_default_undo_intent(handle)
                    mime_recovery._stage_guarded_default_undo_temporary(handle)
                    self.assertEqual(mime_recovery._stage_guarded_default_undo_replace(handle), 'before-replace')
                    child = os.fork()
                    if child == 0:
                        replace = os.replace
                        def exit_after_undo_replace(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if dst == 'mimeapps.list':
                                os._exit(141)
                        with patch.object(os, 'replace', side_effect=exit_after_undo_replace):
                            mime_recovery._resume_guarded_default_undo_replace(handle)
                        os._exit(142)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 141)
                    handle.close()
                    handle = installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True)
                    self.addCleanup(handle.close)
                    self.assertEqual(mime_recovery._resume_guarded_default_undo_replace(handle), 'after-replace')
                    self.assertEqual(target.read_bytes(), undo)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    with self.assertRaises(ValueError):
                        mime_recovery._cancel_guarded_default_replace(handle, undo=True)
                    mime_recovery._stage_experimental_guarded_removal(handle)
                    self.assertEqual(mime_recovery._resume_experimental_guarded_removal(handle), 'after-replace')
                    self.assertIn(b'text/html=browser.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    release = mime_recovery._stage_experimental_guard_release_plan(handle)
                    self.assertIn(b'text/html=browser.desktop;', release[2])
                    mime_recovery._stage_experimental_guard_release_intent(handle)
                    self.assertEqual(mime_recovery._resume_experimental_guard_release(handle), 'after')
                    self.assertEqual(mime_recovery._stage_experimental_guard_finalize(handle), ('before-commit', 'retired'))
                    mime_recovery._resume_experimental_guard_finalize(handle)
                    self.assertFalse(handle.mime_names())
                    self.assertIn(b'text/html=browser.desktop;', target.read_bytes())
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    return
                self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
                if original is not None:
                    self.assertIn(b'text/plain=unrelated.desktop;', target.read_bytes())
                source_path = self.home / '.local/state' / installation_registry.REGISTRY / installation_registry.MIME_GUARD_SOURCE
                source = source_path.read_bytes()
                source_path.write_bytes(source + b' ')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_guarded_association(handle)
                source_path.write_bytes(source)
                candidate = apps / 'dpane.desktop'
                parked = apps / 'parked-candidate'
                candidate.rename(parked)
                candidate.write_bytes(parked.read_bytes())
                candidate.chmod(0o600)
                with self.assertRaises(ValueError):
                    mime_recovery._resume_experimental_guarded_association(handle)
                candidate.unlink()
                parked.rename(candidate)
                subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                self.assertEqual(mime_recovery._resume_experimental_guarded_association(handle), 'applied')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertEqual(mime_recovery._stage_experimental_guarded_default(handle), 'association')
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_default_active(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_DEFAULT_ACTIVE:
                            os._exit(121)
                    with patch.object(handle, 'create', side_effect=exit_after_default_active):
                        mime_recovery._resume_experimental_guarded_default(handle)
                    os._exit(122)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 121)
                self.assertEqual(mime_recovery._observe_experimental_guarded_default(handle), 'prepared')
                applied_before_default = target.read_bytes()
                target.write_bytes(applied_before_default + b'# external change\n')
                with self.assertRaises(ValueError):
                    mime_recovery._resume_experimental_guarded_default(handle)
                target.write_bytes(applied_before_default)
                if interrupt_default == 'change':
                    child = os.fork()
                    if child == 0:
                        replace = os.replace
                        def exit_after_default_replace(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if dst == 'mimeapps.list':
                                os._exit(129)
                        with patch.object(os, 'replace', side_effect=exit_after_default_replace):
                            mime_recovery._resume_experimental_guarded_default(handle)
                        os._exit(130)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 129)
                    after_replace = target.read_bytes()
                    self.assertIn(b'inode/directory=dpane.desktop;', after_replace)
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_experimental_guarded_default(handle)
                    self.assertEqual(target.read_bytes(), after_replace)
                    return
                child = os.fork()
                if child == 0:
                    commit = handle.commit_staged
                    def exit_after_default_commit(*args, **kwargs):
                        commit(*args, **kwargs)
                        os._exit(123)
                    with patch.object(handle, 'commit_staged', side_effect=exit_after_default_commit):
                        mime_recovery._resume_experimental_guarded_default(handle)
                    os._exit(124)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 123)
                self.assertEqual(mime_recovery._resume_experimental_guarded_default(handle), 'default')
                self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
                current_default = target.read_bytes()
                target.write_bytes(current_default + b'# external change\n')
                with self.assertRaises(ValueError):
                    mime_recovery._resume_experimental_guarded_default_restore(handle)
                target.write_bytes(current_default)
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_restore_marker(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_DEFAULT_RESTORE:
                            os._exit(125)
                    with patch.object(handle, 'create', side_effect=exit_after_restore_marker):
                        mime_recovery._resume_experimental_guarded_default_restore(handle)
                    os._exit(126)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 125)
                self.assertEqual(mime_recovery._observe_experimental_guarded_default(handle), 'default')
                if interrupt_default == 'restore':
                    child = os.fork()
                    if child == 0:
                        replace = os.replace
                        def exit_after_restore_replace(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if dst == 'mimeapps.list':
                                os._exit(131)
                        with patch.object(os, 'replace', side_effect=exit_after_restore_replace):
                            mime_recovery._resume_experimental_guarded_default_restore(handle)
                        os._exit(132)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 131)
                    after_replace = target.read_bytes()
                    self.assertIn(b'inode/directory=other.desktop;', after_replace)
                    with self.assertRaises(ValueError):
                        mime_recovery._resume_experimental_guarded_default_restore(handle)
                    self.assertEqual(target.read_bytes(), after_replace)
                    return
                child = os.fork()
                if child == 0:
                    commit = handle.commit_staged
                    def exit_after_restore_commit(*args, **kwargs):
                        commit(*args, **kwargs)
                        os._exit(127)
                    with patch.object(handle, 'commit_staged', side_effect=exit_after_restore_commit):
                        mime_recovery._resume_experimental_guarded_default_restore(handle)
                    os._exit(128)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 127)
                self.assertEqual(mime_recovery._resume_experimental_guarded_default_restore(handle), 'restored')
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertIn('dpane.desktop', candidate_default_probe._query_associated())
                before_removal = b'text/plain=before-removal.desktop;\n'
                if late_change:
                    target.write_bytes(target.read_bytes() + before_removal)
                mime_recovery._stage_experimental_guarded_removal(handle)
                unrelated = b'text/html=additional.desktop;\n'
                if late_change:
                    target.write_bytes(target.read_bytes() + unrelated)
                child = os.fork()
                if child == 0:
                    unlink = os.unlink
                    def exit_after_candidate_unlink(name, *args, **kwargs):
                        unlink(name, *args, **kwargs)
                        if name == 'dpane.desktop':
                            os._exit(129)
                    with patch.object(os, 'unlink', side_effect=exit_after_candidate_unlink):
                        mime_recovery._resume_experimental_guarded_removal(handle)
                    os._exit(130)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 129)
                self.assertFalse((apps / 'dpane.desktop').exists())
                self.assertEqual(mime_recovery._resume_experimental_guarded_removal(handle), 'after-replace')
                if late_change:
                    self.assertIn(unrelated, target.read_bytes())
                    self.assertIn(before_removal, target.read_bytes())
                self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
                if original is not None:
                    self.assertIn(b'text/plain=unrelated.desktop;', target.read_bytes())
                subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                self.assertNotIn('dpane.desktop', candidate_default_probe._query_associated())
                post_removal = b'text/xml=after-removal.desktop;\n'
                if late_change:
                    target.write_bytes(target.read_bytes() + post_removal)
                    self.assertEqual(mime_recovery._resume_experimental_guarded_removal(handle), 'after-replace')
                release = mime_recovery._stage_experimental_guard_release_plan(handle)
                should_be_absent = not existing and not late_change
                self.assertEqual(release[2] == mime_recovery.ABSENT, should_be_absent)
                self.assertEqual(mime_recovery._stage_experimental_guard_release_intent(handle),
                                 'before' if should_be_absent else 'intent')
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_release_active(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_GUARD_RELEASE_ACTIVE:
                            os._exit(131)
                    with patch.object(handle, 'create', side_effect=exit_after_release_active):
                        mime_recovery._resume_experimental_guard_release(handle)
                    os._exit(132)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 131)
                self.assertEqual(mime_recovery._observe_experimental_guard_release(handle), 'before')
                release_before = target.read_bytes()
                changed_after_plan = release_before + b'# external change after plan\n'
                target.write_bytes(changed_after_plan)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_guard_release(handle)
                if late_change:
                    target.write_bytes(changed_after_plan + b'inode/directory=foreign.desktop;\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_guard_release(handle)
                    self.assertTrue(target.read_bytes().endswith(b'foreign.desktop;\n'))
                    target.write_bytes(changed_after_plan)
                    child = os.fork()
                    if child == 0:
                        create = handle.create
                        def exit_after_release_cancel(name, content):
                            create(name, content)
                            if name == installation_registry.MIME_GUARD_RELEASE_CANCEL:
                                os._exit(141)
                        with patch.object(handle, 'create', side_effect=exit_after_release_cancel):
                            mime_recovery._cancel_experimental_guard_release(handle)
                        os._exit(142)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 141)
                    _, cancel_marker = mime_recovery._load_json(handle, installation_registry.MIME_GUARD_RELEASE_CANCEL)
                    release_temp = config / cancel_marker['observation']['temporary']
                    release_bytes = release_temp.read_bytes()
                    release_temp.write_bytes(release_bytes + b'# changed\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_guard_release(handle)
                    self.assertTrue(release_temp.exists())
                    release_temp.write_bytes(release_bytes)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_release_active_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_GUARD_RELEASE_ACTIVE:
                                os._exit(143)
                        with patch.object(os, 'unlink', side_effect=exit_after_release_active_unlink):
                            mime_recovery._cancel_experimental_guard_release(handle)
                        os._exit(144)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 143)
                    mime_recovery._cancel_experimental_guard_release(handle)
                    self.assertEqual(target.read_bytes(), changed_after_plan)
                    release = mime_recovery._stage_experimental_guard_release_plan(handle)
                    self.assertIn(b'# external change after plan\n', release[2])
                    mime_recovery._stage_experimental_guard_release_intent(handle)
                else:
                    mime_recovery._cancel_experimental_guard_release(handle)
                    self.assertEqual(target.read_bytes(), changed_after_plan)
                    revised = mime_recovery._stage_experimental_guard_release_plan(handle)
                    self.assertIn(b'# external change after plan\n', revised[2])
                    mime_recovery._stage_experimental_guard_release_intent(handle)
                    mime_recovery._cancel_experimental_guard_release(handle)
                    # Restore the fixture to cover an actually absent result.
                    target.write_bytes(release_before)
                    release = mime_recovery._stage_experimental_guard_release_plan(handle)
                    self.assertEqual(release[2], mime_recovery.ABSENT)
                    mime_recovery._stage_experimental_guard_release_intent(handle)
                child = os.fork()
                if child == 0:
                    if should_be_absent:
                        unlink = os.unlink
                        def exit_after_target_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == 'mimeapps.list':
                                os._exit(133)
                        with patch.object(os, 'unlink', side_effect=exit_after_target_unlink):
                            mime_recovery._resume_experimental_guard_release(handle)
                    else:
                        replace = os.replace
                        def exit_after_guard_replace(*args, **kwargs):
                            replace(*args, **kwargs)
                            os._exit(133)
                        with patch.object(os, 'replace', side_effect=exit_after_guard_replace):
                            mime_recovery._resume_experimental_guard_release(handle)
                    os._exit(134)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 133)
                self.assertEqual(mime_recovery._resume_experimental_guard_release(handle), 'after')
                if should_be_absent:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), release[2])
                    self.assertNotIn(b'inode/directory=other.desktop;', target.read_bytes())
                    if late_change:
                        self.assertIn(unrelated, target.read_bytes())
                        self.assertIn(post_removal, target.read_bytes())
                        self.assertIn(before_removal, target.read_bytes())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                if finalize:
                    self.assertEqual(mime_recovery._stage_experimental_guard_finalize(handle),
                                     ('before-commit', 'retired'))
                    child = os.fork()
                    if child == 0:
                        commit = handle.commit_staged
                        def exit_after_final_commit(*args, **kwargs):
                            commit(*args, **kwargs)
                            os._exit(135)
                        with patch.object(handle, 'commit_staged', side_effect=exit_after_final_commit):
                            mime_recovery._resume_experimental_guard_finalize(handle)
                        os._exit(136)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 135)
                    self.assertEqual(mime_recovery._observe_experimental_guard_finalize(handle),
                                     ('committed', 'retired'))
                    previous = target.read_bytes() if target.exists() else None
                    if previous is None:
                        target.write_bytes(b'[Default Applications]\ninode/directory=foreign.desktop;\n')
                        target.chmod(0o600)
                    else:
                        target.write_bytes(previous + b'inode/directory=foreign.desktop;\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._resume_experimental_guard_finalize(handle)
                    if previous is None:
                        target.unlink()
                    else:
                        target.write_bytes(previous)
                    if target.exists():
                        target.write_bytes(target.read_bytes() + b'# unrelated after release\n')
                    _, final_marker = mime_recovery._load_json(handle, installation_registry.MIME_GUARD_FINALIZE)
                    retired_name = final_marker['observation']['retired_name']
                    retired = apps / retired_name
                    parked_retired = apps / 'parked-retired'
                    retired.rename(parked_retired)
                    retired.write_bytes(parked_retired.read_bytes())
                    retired.chmod(0o600)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._resume_experimental_guard_finalize(handle)
                    retired.unlink()
                    parked_retired.rename(retired)
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_retired_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == retired_name:
                                os._exit(137)
                        with patch.object(os, 'unlink', side_effect=exit_after_retired_unlink):
                            mime_recovery._resume_experimental_guard_finalize(handle)
                        os._exit(138)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 137)
                    self.assertEqual(mime_recovery._observe_experimental_guard_finalize(handle),
                                     ('committed', 'removed'))
                    first_record = final_marker['order'][0]
                    child = os.fork()
                    if child == 0:
                        unlink = os.unlink
                        def exit_after_record_unlink(name, *args, **kwargs):
                            unlink(name, *args, **kwargs)
                            if name == first_record:
                                os._exit(139)
                        with patch.object(os, 'unlink', side_effect=exit_after_record_unlink):
                            mime_recovery._resume_experimental_guard_finalize(handle)
                        os._exit(140)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 139)
                    self.assertEqual(mime_recovery._resume_experimental_guard_finalize(handle), 'completed')
                    self.assertFalse(handle.mime_names())
                    self.assertIsNone(json.loads(handle.read(installation_registry.COMMITTED)[0])['mime_recovery'])
                    if target.exists():
                        self.assertIn(b'# unrelated after release\n', target.read_bytes())
            if not finalize:
                with self.assertRaises(installation_registry.RegistryError):
                    installation_registry.acquire(mime_recovery=True)
            if finalize:
                with installation_registry.acquire(mime_recovery=True) as handle:
                    self.assertFalse(handle.mime_names())
                saved_config = target.read_bytes() if target.exists() else None
                installer.uninstall()
                self.assertEqual(target.read_bytes() if target.exists() else None, saved_config)
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            else:
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(mime_recovery._resume_experimental_guard_release(handle), 'after')

    def test_guarded_candidate_desktop_with_absent_config(self):
        self._guarded_candidate_desktop(False)

    def test_guarded_candidate_desktop_with_existing_config(self):
        self._guarded_candidate_desktop(True)

    def test_guarded_default_interrupted_after_replace_preserves_state(self):
        self._guarded_candidate_desktop(True, interrupt_default='change')

    def test_guarded_default_draft_resume_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft=True)

    def test_guarded_default_draft_from_absent_config(self):
        self._guarded_candidate_desktop(False, default_draft=True)

    def test_guarded_default_undo_temporary_cancel(self):
        self._guarded_candidate_desktop(True, default_draft='undo-cancel-only')

    def test_guarded_default_replace_cancel(self):
        self._guarded_candidate_desktop(True, default_draft='replace-cancel-only')

    def test_guarded_default_driver_replans_unrelated_change(self):
        self._guarded_candidate_desktop(True, default_draft='driver-only')

    def test_guarded_default_rearm_after_interruption(self):
        self._guarded_candidate_desktop(True, default_draft='rearm-only')

    def test_guarded_candidate_registration_driver(self):
        self._guarded_candidate_desktop(False, default_draft='registration-driver')

    def test_guarded_candidate_blocks_update_and_prune_without_changes(self):
        self._guarded_candidate_desktop(False, default_draft='update-prune-guard')

    def test_experimental_guarded_update_keeps_candidate_and_default(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update')

    def test_experimental_guarded_prune_keeps_candidate_and_default(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune')

    def test_experimental_guarded_update_then_default_and_uninstall(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-full')

    def test_experimental_guarded_prune_then_default_and_uninstall(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune-full')

    def test_experimental_guarded_update_resumes_before_commit(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-before')

    def test_experimental_guarded_update_resumes_after_commit(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-after')

    def test_experimental_guarded_prune_resumes_before_commit(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune-crash-before')

    def test_experimental_guarded_prune_resumes_after_commit(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune-crash-after')

    def test_experimental_guarded_update_cancels_after_pending(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-pending')

    def test_experimental_guarded_update_cancels_after_observation(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-observation')

    def test_experimental_guarded_update_preserves_unrecorded_source(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-source')

    def test_experimental_guarded_update_preserves_partial_stage(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-stage')

    def test_experimental_guarded_update_preserves_transition(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-transition')

    def test_experimental_guarded_update_preserves_unrecorded_anchor(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-anchor')

    def test_experimental_guarded_update_resumes_after_rebind_record(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-rebind')

    def test_experimental_guarded_update_resumes_after_rebind_cleanup(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-update-crash-rebind-cleanup')

    def test_experimental_guarded_prune_cancels_after_pending(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune-crash-pending')

    def test_experimental_guarded_prune_cancels_after_observation(self):
        self._guarded_candidate_desktop(False, default_draft='real-guarded-prune-crash-observation')

    def test_guarded_maintenance_pending_is_read_only(self):
        self._guarded_candidate_desktop(False, default_draft='observe-maintenance')

    def test_guarded_maintenance_committed_is_read_only(self):
        self._guarded_candidate_desktop(False, default_draft='observe-maintenance-committed')

    def test_guarded_prune_committed_is_read_only(self):
        self._guarded_candidate_desktop(False, default_draft='observe-prune-committed')

    def test_guarded_maintenance_rejects_active_default(self):
        self._guarded_candidate_desktop(False, default_draft='observe-maintenance-default')

    def test_experimental_maintenance_preserves_active_default(self):
        self._guarded_candidate_desktop(False, default_draft='real-maintenance-active-default')

    def test_experimental_maintenance_preserves_rearmed_candidate(self):
        self._guarded_candidate_desktop(False, default_draft='real-maintenance-rearmed')

    def test_guarded_maintenance_observation_after_runtime_publish(self):
        self._guarded_candidate_desktop(False, default_draft='observe-new-runtime-before-commit')

    def test_legacy_default_records_are_preserved_by_experimental_entrypoints(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        target = config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(original)
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True), \
                patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            self._candidate('1.1')

            # Schema 2 has no provenance distinguishing old and new candidates.
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                names = handle.names() | handle.mime_names() | handle.menu_names()
                records = {name: handle.read(name) for name in names}
                config_before = target.read_bytes()
                self.assertEqual(json.loads(records[installation_registry.COMMITTED][0])['mime_recovery']['schema'], 2)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_guarded_candidate_base(handle)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._stage_explicit_candidate_observation(handle)
                self.assertEqual({name: handle.read(name) for name in names}, records)
                self.assertEqual(target.read_bytes(), config_before)

            def assert_preserved(schema, effective):
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    names = handle.names() | handle.mime_names() | handle.menu_names()
                    records = {name: handle.read(name) for name in names}
                    self.assertEqual(json.loads(records[installation_registry.COMMITTED][0])['mime_recovery']['schema'], schema)
                config_before = target.read_bytes()
                candidate_before = (apps / 'dpane.desktop').read_bytes()
                for action in (lambda: installer.register_candidate(_experimental_guard=True),
                               lambda: mime_recovery.set_default_file_manager(_experimental_guard=True),
                               lambda: mime_recovery.restore(_experimental_guard=True),
                               lambda: mime_recovery.restore_candidate_registration(_experimental_guard=True),
                               lambda: installer.update('1.1', _experimental_guard=True),
                               lambda: installer.prune('1.0', _experimental_guard=True)):
                    with self.assertRaises((installation_install.InstallationError, mime_recovery.MimeRecoveryError)):
                        action()
                    with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                        self.assertEqual(handle.names() | handle.mime_names() | handle.menu_names(), names)
                        self.assertEqual({name: handle.read(name) for name in names}, records)
                    self.assertEqual(target.read_bytes(), config_before)
                    self.assertEqual((apps / 'dpane.desktop').read_bytes(), candidate_before)
                    self.assertEqual(candidate_default_probe._query_effective(), effective)

            assert_preserved(2, 'other.desktop')
            mime_recovery.set_default_file_manager()
            assert_preserved(5, 'dpane.desktop')
            mime_recovery.restore()
            assert_preserved(4, 'other.desktop')
            self._candidate('1.1')
            installer.update('1.1')
            assert_preserved(7, 'other.desktop')
            mime_recovery.restore_candidate_registration()
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_experimental_default_change_rejects_unproven_candidate(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-driver')

    def test_experimental_registration_preserves_explicit_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-guard-entry')

    def test_explicit_observation_interruption_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-observation')

    def test_explicit_prepare_interruption_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-prepare')

    def test_explicit_create_interruption_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-create')

    def test_explicit_create_preserves_unrecorded_candidate(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-create-orphan')

    def test_explicit_association_plan_interruption_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-plan')

    def test_explicit_association_plan_preserves_partial_record(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-plan-partial')

    def test_explicit_association_intent_interruption_and_conflict(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-assoc-intent')

    def test_explicit_association_preserves_unrecorded_source(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-assoc-source')

    def test_explicit_association_resumes_after_active(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-apply-active')

    def test_explicit_association_observes_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-apply-committed')

    def test_explicit_association_preserves_unrecorded_apply(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-apply-unrecorded')

    def test_explicit_association_preserves_uncommitted_metadata(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-apply-metadata')

    def test_explicit_association_preserves_uncommitted_operation(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-apply-pending')

    def test_explicit_new_candidate_default_and_removal(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-new-full')

    def test_explicit_new_candidate_removal_after_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-new-remove')

    def test_explicit_registration_driver_resumes_after_active(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-driver-resume')

    def test_explicit_candidate_update_preserves_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-update')

    def test_explicit_candidate_prune_preserves_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-prune')

    def test_explicit_update_then_default_and_uninstall(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-update-full')

    def test_explicit_prune_then_default_and_uninstall(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-prune-full')

    def test_explicit_update_resumes_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-update-before')

    def test_explicit_update_resumes_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-update-after')

    def test_explicit_prune_resumes_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-prune-before')

    def test_explicit_prune_resumes_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-prune-after')

    def test_explicit_maintenance_preserves_active_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-active')

    def test_explicit_maintenance_preserves_rearmed_candidate(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed')

    def test_explicit_rearmed_candidate_observes_maintenance_plan(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-observe')

    def test_explicit_rearmed_candidate_observes_prune_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-observe-prune')

    def test_explicit_rearmed_rebind_resumes_after_marker(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-interrupt-marker')

    def test_explicit_rearmed_rebind_resumes_after_old_anchor_removal(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-interrupt-old')

    def test_explicit_rearmed_rebind_resumes_after_observation_removal(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-interrupt-observation')

    def test_explicit_rearmed_repeat_maintenance_observation(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-observe')

    def test_explicit_rearmed_repeat_maintenance_committed_observation(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-committed')

    def test_explicit_rearmed_repeat_maintenance_observation_interruption(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-interrupt')

    def test_repeat_rebind_resumes_after_marker(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-rebind-marker')

    def test_repeat_rebind_resumes_after_old_anchor_removal(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-rebind-old')

    def test_repeat_rebind_resumes_after_observation_removal(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-rebind-observation')

    def test_repeat_rebind_then_default_cycles(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-repeat-rebind-default')

    def test_explicit_repeat_real_update(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-update')

    def test_explicit_repeat_real_prune(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-prune')

    def test_guard_repeat_real_update(self):
        self._guarded_candidate_desktop(False, default_draft='guard-maintenance-repeat-real-update')

    def test_guard_repeat_real_prune(self):
        self._guarded_candidate_desktop(False, default_draft='guard-maintenance-repeat-real-prune')

    def test_explicit_repeat_update_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-update-before')

    def test_explicit_repeat_update_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-update-after')

    def test_explicit_repeat_update_cancels_after_pending(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-update-pending')

    def test_explicit_repeat_update_cancels_after_observation(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-update-observation')

    def test_explicit_repeat_prune_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-prune-before')

    def test_explicit_repeat_prune_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-repeat-real-prune-after')

    def test_explicit_rearmed_real_update_then_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-update')

    def test_explicit_rearmed_real_prune_then_default(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-prune')

    def test_guarded_rearmed_real_update_then_default(self):
        self._guarded_candidate_desktop(False, default_draft='guard-maintenance-rearmed-real-update')

    def test_guarded_rearmed_real_prune_then_default(self):
        self._guarded_candidate_desktop(False, default_draft='guard-maintenance-rearmed-real-prune')

    def test_explicit_rearmed_real_update_resumes_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-update-before')

    def test_explicit_rearmed_real_update_resumes_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-update-after')

    def test_explicit_rearmed_real_prune_resumes_before_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-prune-before')

    def test_explicit_rearmed_real_prune_resumes_after_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-rearmed-real-prune-after')

    def test_explicit_active_default_observes_maintenance_plan(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-active-observe')

    def test_explicit_active_default_observes_prune_commit(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-active-observe-prune')

    def test_explicit_active_maintenance_observation_resumes_after_interruption(self):
        self._guarded_candidate_desktop(True, default_draft='explicit-maintenance-active-interrupt')

    def test_explicit_lower_default_restores_absent_config(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-absent')

    def test_explicit_absence_resumes_after_finalize_marker(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-marker')

    def test_explicit_absence_preserves_conflicting_config(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-conflict')

    def test_explicit_absence_resumes_after_unlink(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-unlink')

    def test_explicit_absence_resumes_after_commit(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-commit')

    def test_explicit_absence_preserves_config_created_after_unlink(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-unlink-conflict')

    def test_explicit_absence_preserves_unrelated_setting(self):
        self._guarded_candidate_desktop(False, default_draft='explicit-lower-unrelated')

    def test_guarded_default_restore_interrupted_after_replace_preserves_state(self):
        self._guarded_candidate_desktop(True, interrupt_default='restore')

    def test_guarded_candidate_desktop_restores_absent_config(self):
        self._guarded_candidate_desktop(False, late_change=False)

    def test_guarded_candidate_finalization_preserves_unrelated_config(self):
        self._guarded_candidate_desktop(True, finalize=True)

    def test_guarded_candidate_finalization_restores_absent_config(self):
        self._guarded_candidate_desktop(False, late_change=False, finalize=True)

    def _guarded_removal_without_default_change(self, unrelated=False):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True, capture_output=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = config / 'mimeapps.list'
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_GUARD_EXPERIMENT', True), \
                patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._stage_experimental_guard_draft(handle)
                mime_recovery._stage_experimental_guard_intent(handle)
                mime_recovery._stage_experimental_guard_temporary(handle)
                mime_recovery._publish_experimental_guard(handle)
                mime_recovery._experimental_guarded_candidate_step(handle)
                mime_recovery._experimental_guarded_candidate_step(handle)
                mime_recovery._stage_experimental_guarded_association(handle)
                self.assertEqual(mime_recovery._resume_experimental_guarded_association(handle), 'applied')
                if unrelated:
                    target.write_bytes(target.read_bytes() + b'text/plain=external.desktop;\n')
                mime_recovery._stage_experimental_guarded_removal(handle)
                self.assertEqual(mime_recovery._resume_experimental_guarded_removal(handle), 'after-replace')
                release = mime_recovery._stage_experimental_guard_release_plan(handle)
                if unrelated:
                    self.assertIn(b'text/plain=external.desktop;', release[2])
                else:
                    self.assertEqual(release[2], mime_recovery.ABSENT)
                mime_recovery._stage_experimental_guard_release_intent(handle)
                self.assertEqual(mime_recovery._resume_experimental_guard_release(handle), 'after')
                if unrelated:
                    self.assertIn(b'text/plain=external.desktop;', target.read_bytes())
                    self.assertNotIn(b'inode/directory=', target.read_bytes())
                else:
                    self.assertFalse(target.exists())
                self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_guarded_removal_without_default_change_restores_absence(self):
        self._guarded_removal_without_default_change()

    def test_guarded_removal_preserves_unrelated_changes_before_planning(self):
        self._guarded_removal_without_default_change(unrelated=True)


    def test_experimental_retired_replacement_resumes_and_preserves_conflicts(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(original)
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'), \
                patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            target.write_bytes(target.read_bytes() + b'text/plain=unrelated.desktop;\n')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._stage_candidate_restoration_evidence(handle)
                mime_recovery._stage_candidate_removal_intent(handle)
                mime_recovery._begin_experimental_candidate_removal(handle)
                plan = mime_recovery._stage_experimental_retired_plan(handle)
                mime_recovery._stage_experimental_retired_apply_intent(handle)
                mime_recovery._stage_experimental_retired_temporary(handle)
                child = os.fork()
                if child == 0:
                    create = handle.create
                    def exit_after_marker(name, content):
                        create(name, content)
                        if name == installation_registry.MIME_RETIRED_REPLACE:
                            os._exit(91)
                    with patch.object(handle, 'create', side_effect=exit_after_marker):
                        mime_recovery._stage_experimental_retired_replacement(handle)
                    os._exit(92)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 91)
                self.assertEqual(mime_recovery._observe_experimental_retired_replacement(handle), 'before-replace')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._cancel_experimental_retired_temporary(handle)
                with patch.object(candidate_default_probe, '_query_effective', return_value='changed.desktop'):
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._resume_experimental_retired_replacement(handle)
                self.assertEqual(target.read_bytes(), plan[1])
                child = os.fork()
                if child == 0:
                    replace = os.replace
                    def exit_after_replace(*args, **kwargs):
                        replace(*args, **kwargs)
                        os._exit(93)
                    with patch.object(os, 'replace', side_effect=exit_after_replace):
                        mime_recovery._resume_experimental_retired_replacement(handle)
                    os._exit(94)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 93)
                self.assertEqual(target.read_bytes(), plan[2])
                self.assertIn(b'text/plain=unrelated.desktop;', target.read_bytes())
                self.assertEqual(mime_recovery._resume_experimental_retired_replacement(handle), 'after-replace')
                cache_tool = shutil.which('update-desktop-database')
                if cache_tool:
                    subprocess.run([cache_tool, str(apps)], check=True, capture_output=True, timeout=30)
                    self.assertEqual(mime_recovery._observe_experimental_retired_replacement(handle), 'after-replace')
                target.write_bytes(plan[2] + b'# external change\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_retired_replacement(handle)
                self.assertTrue(target.read_bytes().endswith(b'# external change\n'))
                target.write_bytes(plan[2])
                self.assertEqual(mime_recovery._observe_experimental_retired_replacement(handle), 'after-replace')
                unexpected = config / '.dpane-mime-unexpected'
                unexpected.write_bytes(b'unknown')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_retired_replacement(handle)
                self.assertEqual(unexpected.read_bytes(), b'unknown')
                unexpected.unlink()
                retired_name = json.loads(handle.read(installation_registry.MIME_REMOVE_INTENT)[0])['retired_name']
                os.link(apps / retired_name, apps / 'dpane.desktop')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_retired_replacement(handle)
                (apps / 'dpane.desktop').unlink()
                with patch.object(candidate_default_probe, '_query_effective', return_value='changed.desktop'):
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._resume_experimental_retired_replacement(handle)
                staged_record = self.home / '.local/state' / installation_registry.REGISTRY / installation_registry.MIME_RETIRED_STAGED
                staged_bytes = staged_record.read_bytes()
                staged_record.write_bytes(staged_bytes + b' ')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_experimental_retired_replacement(handle)
                staged_record.write_bytes(staged_bytes)
                self.assertEqual(target.read_bytes(), plan[2])
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self.assertEqual(mime_recovery._resume_experimental_retired_replacement(handle), 'after-replace')

    def test_candidate_removal_observation_survives_interruption_and_rejects_changes(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._stage_candidate_restoration_evidence(handle)
                create = handle.create
                def stop_after_marker(name, content):
                    create(name, content)
                    if name == installation_registry.MIME_REMOVE_INTENT:
                        raise OSError('injected interruption')
                with patch.object(handle, 'create', side_effect=stop_after_marker):
                    with self.assertRaisesRegex(OSError, 'injected interruption'):
                        mime_recovery._stage_candidate_removal_intent(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self.assertEqual(mime_recovery._observe_candidate_removal_intent(handle), 'present')
                with patch.object(candidate_default_probe, '_query_effective', return_value='another.desktop'):
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._observe_candidate_removal_intent(handle)
                higher = config / 'xfce-mimeapps.list'
                higher.write_text('[Default Applications]\ninode/directory=another.desktop;\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._observe_candidate_removal_intent(handle)
                higher.unlink()
                self.assertIn(installation_registry.MIME_REMOVE_INTENT, handle.mime_names())
                self.assertTrue((apps / 'dpane.desktop').exists())
                mime_recovery._cancel_candidate_removal_intent(handle)
                mime_recovery._cancel_staged_candidate_restoration_evidence(handle)

    def _experimental_removal_interruption(self, boundary):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            current = target.read_bytes() + b'text/plain=unrelated.desktop;\n'
            target.write_bytes(current)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._stage_candidate_restoration_evidence(handle)
                marker = mime_recovery._stage_candidate_removal_intent(handle)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._begin_experimental_candidate_removal(handle)
                create, link, unlink = handle.create, os.link, os.unlink
                def interrupt_create(name, content):
                    create(name, content)
                    if boundary == 'record' and name == installation_registry.MIME_REMOVE_ACTIVE:
                        raise OSError('interrupted after record')
                def interrupt_link(source, destination, *args, **kwargs):
                    link(source, destination, *args, **kwargs)
                    if boundary == 'link' and source == 'dpane.desktop':
                        raise OSError('interrupted after link')
                def interrupt_unlink(name, *args, **kwargs):
                    unlink(name, *args, **kwargs)
                    if boundary == 'unlink' and name == 'dpane.desktop':
                        raise OSError('interrupted after unlink')
                with patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True), \
                        patch.object(handle, 'create', side_effect=interrupt_create), \
                        patch.object(os, 'link', side_effect=interrupt_link), \
                        patch.object(os, 'unlink', side_effect=interrupt_unlink):
                    with self.assertRaisesRegex(OSError, 'interrupted'):
                        mime_recovery._begin_experimental_candidate_removal(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire(mime_recovery=True)
            with patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True), \
                    installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                expected = {'record': 'present', 'link': 'linked', 'unlink': 'retired'}[boundary]
                self.assertEqual(mime_recovery._experimental_candidate_removal_state(handle), expected)
                if boundary == 'link':
                    changed = current + b'text/html=unrelated.desktop;\n'
                    target.write_bytes(changed)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._resume_experimental_candidate_removal(handle)
                    self.assertEqual(target.read_bytes(), changed)
                    self.assertTrue((apps / 'dpane.desktop').exists())
                    self.assertTrue((apps / json.loads(marker[0])['retired_name']).exists())
                    target.write_bytes(current)
                    parked_config = config / 'mimeapps.list.parked'
                    target.rename(parked_config)
                    try:
                        target.write_bytes(current)
                        target.chmod(0o600)
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._resume_experimental_candidate_removal(handle)
                        self.assertTrue((apps / 'dpane.desktop').exists())
                    finally:
                        target.unlink()
                        parked_config.rename(target)
                self.assertEqual(mime_recovery._resume_experimental_candidate_removal(handle), 'retired')
                self.assertIn(installation_registry.MIME_REMOVE_ACTIVE, handle.mime_names())
                if boundary == 'unlink':
                    changed = current + b'text/html=unrelated.desktop;\n'
                    target.write_bytes(changed)
                    proposal = mime_recovery._preview_experimental_retired_restoration(handle)
                    self.assertIn(b'text/plain=unrelated.desktop;', proposal.content)
                    self.assertIn(b'text/html=unrelated.desktop;', proposal.content)
                    self.assertNotIn(b'inode/directory=dpane.desktop;', proposal.content)
                    self.assertEqual(target.read_bytes(), changed)
                    create_plan = handle.create
                    def interrupt_plan(name, content):
                        create_plan(name, content)
                        if name == installation_registry.MIME_RETIRED_CURRENT:
                            raise OSError('interrupted after retired current')
                    with patch.object(handle, 'create', side_effect=interrupt_plan):
                        with self.assertRaisesRegex(OSError, 'interrupted after retired current'):
                            mime_recovery._stage_experimental_retired_plan(handle)
                    self.assertIn(installation_registry.MIME_RETIRED_CURRENT, handle.mime_names())
                    self.assertNotIn(installation_registry.MIME_RETIRED_RESTORED, handle.mime_names())
                    evidence, saved_current, saved_restored = mime_recovery._resume_experimental_retired_plan(handle)
                    self.assertFalse(json.loads(evidence)['authorizes_write'])
                    self.assertEqual(saved_current, changed)
                    self.assertEqual(saved_restored, proposal.content)
                    self.assertEqual(mime_recovery._validate_experimental_retired_plan(handle),
                                     (evidence, saved_current, saved_restored))
                    temp_name = '.dpane-mime-restore-' + 'a' * 32
                    intent = json.loads(mime_recovery._experimental_retired_apply_intent(handle, temp_name))
                    self.assertFalse(intent['authorizes_write'])
                    self.assertEqual(intent['temporary'], temp_name)
                    self.assertEqual(intent['before_sha256'], hashlib.sha256(changed).hexdigest())
                    self.assertEqual(intent['restored_sha256'], hashlib.sha256(saved_restored).hexdigest())
                    self.assertEqual(set(intent['records']), installation_registry.MIME_RETIRED_PLAN_RECORDS)
                    self.assertEqual(target.read_bytes(), changed)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._experimental_retired_apply_intent(handle, '../unsafe')
                    unknown_temp = config / temp_name
                    unknown_temp.write_bytes(b'unknown')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._experimental_retired_apply_intent(handle, temp_name)
                    unknown_temp.unlink()
                    conflicting = changed.replace(b'inode/directory=dpane.desktop;',
                                                  b'inode/directory=another.desktop;')
                    self.assertNotEqual(conflicting, changed)
                    target.write_bytes(conflicting)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_experimental_retired_plan(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_plan(handle)
                    self.assertEqual(target.read_bytes(), conflicting)
                    target.write_bytes(changed)
                    self.assertEqual(mime_recovery._validate_experimental_retired_plan(handle),
                                     (evidence, saved_current, saved_restored))
                    newer = changed + b'text/xml=unrelated.desktop;\n'
                    target.write_bytes(newer)
                    unlink_plan = os.unlink
                    def interrupt_cancel(name, *args, **kwargs):
                        unlink_plan(name, *args, **kwargs)
                        if name == installation_registry.MIME_RETIRED_CURRENT:
                            raise OSError('interrupted cancelling retired plan')
                    with patch.object(os, 'unlink', side_effect=interrupt_cancel):
                        with self.assertRaisesRegex(OSError, 'interrupted cancelling retired plan'):
                            mime_recovery._cancel_experimental_retired_plan(handle)
                    self.assertIn(installation_registry.MIME_RETIRED_CANCEL, handle.mime_names())
                    mime_recovery._cancel_experimental_retired_plan(handle)
                    self.assertFalse(handle.mime_names() & installation_registry.MIME_RETIRED_ALL_RECORDS)
                    refreshed = mime_recovery._stage_experimental_retired_plan(handle)
                    self.assertEqual(refreshed[1], newer)
                    self.assertIn(b'text/xml=unrelated.desktop;', refreshed[2])
                    self.assertEqual(target.read_bytes(), newer)
                    create_intent = handle.create
                    def interrupt_intent(name, content):
                        create_intent(name, content)
                        if name == installation_registry.MIME_RETIRED_APPLY_INTENT:
                            raise OSError('interrupted after apply intent')
                    with patch.object(handle, 'create', side_effect=interrupt_intent):
                        with self.assertRaisesRegex(OSError, 'interrupted after apply intent'):
                            mime_recovery._stage_experimental_retired_apply_intent(handle)
                    saved_intent = mime_recovery._validate_experimental_retired_apply_intent(handle)
                    self.assertFalse(json.loads(saved_intent[0])['authorizes_write'])
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_plan(handle)
                    target.write_bytes(newer + b'text/html=changed.desktop;\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_experimental_retired_apply_intent(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    target.write_bytes(newer)
                    self.assertEqual(mime_recovery._validate_experimental_retired_apply_intent(handle), saved_intent)
                    temp = config / json.loads(saved_intent[0])['temporary']
                    temp.write_bytes(b'unknown')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    self.assertEqual(temp.read_bytes(), b'unknown')
                    temp.unlink()
                    # The single-record cancellation is restartable across a
                    # process exit immediately after unlink and before fsync.
                    child = os.fork()
                    if child == 0:
                        original_unlink = os.unlink
                        def exit_after_unlink(name, *args, **kwargs):
                            original_unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_RETIRED_APPLY_INTENT:
                                os._exit(73)
                        with patch.object(os, 'unlink', side_effect=exit_after_unlink):
                            mime_recovery._cancel_experimental_retired_apply_intent(handle)
                        os._exit(74)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 73)
                    self.assertNotIn(installation_registry.MIME_RETIRED_APPLY_INTENT, handle.mime_names())
                    self.assertEqual(mime_recovery._validate_experimental_retired_plan(handle), refreshed)
                    child = os.fork()
                    if child == 0:
                        original_create = handle.create
                        def exit_after_create(name, data):
                            original_create(name, data)
                            if name == installation_registry.MIME_RETIRED_APPLY_INTENT:
                                os._exit(75)
                        with patch.object(handle, 'create', side_effect=exit_after_create):
                            mime_recovery._stage_experimental_retired_apply_intent(handle)
                        os._exit(76)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 75)
                    self.assertFalse(json.loads(mime_recovery._validate_experimental_retired_apply_intent(handle)[0])
                                     ['authorizes_write'])
                    mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    self.assertEqual(mime_recovery._validate_experimental_retired_plan(handle), refreshed)
                    intent = mime_recovery._stage_experimental_retired_apply_intent(handle)
                    temp = config / json.loads(intent[0])['temporary']
                    child = os.fork()
                    if child == 0:
                        original_create = handle.create
                        def exit_before_staged(name, data):
                            if name == installation_registry.MIME_RETIRED_STAGED:
                                os._exit(79)
                            return original_create(name, data)
                        with patch.object(handle, 'create', side_effect=exit_before_staged):
                            mime_recovery._stage_experimental_retired_temporary(handle)
                        os._exit(80)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 79)
                    self.assertEqual(temp.read_bytes(), refreshed[2])
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._stage_experimental_retired_temporary(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    # Fixture cleanup only: the product does not adopt or remove
                    # an unrecorded temporary after this interruption.
                    temp.unlink()
                    child = os.fork()
                    if child == 0:
                        original_create = handle.create
                        def exit_after_staged(name, data):
                            original_create(name, data)
                            if name == installation_registry.MIME_RETIRED_STAGED:
                                os._exit(77)
                        with patch.object(handle, 'create', side_effect=exit_after_staged):
                            mime_recovery._stage_experimental_retired_temporary(handle)
                        os._exit(78)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 77)
                    staged = mime_recovery._validate_experimental_retired_temporary(handle)
                    self.assertFalse(json.loads(staged[0])['authorizes_write'])
                    self.assertEqual(temp.read_bytes(), refreshed[2])
                    self.assertEqual(target.read_bytes(), newer)
                    # Model a crash after rename using only the isolated fixture.
                    # The low-level observer recognizes it, but the current
                    # journal validator must not authorize recovery yet.
                    parked_target = config / 'parked-before-replace'
                    before_identity = json.loads(intent[0])['before_identity']
                    staged_identity = json.loads(staged[0])['temporary_identity']
                    target.rename(parked_target)
                    temp.rename(target)
                    config_fd = os.open(config, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        self.assertEqual(mime_recovery._observe_candidate_restoration_replacement(
                            config_fd, temp.name, newer, before_identity, refreshed[2], staged_identity),
                            'after-replace')
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._validate_experimental_retired_temporary(handle)
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._cancel_experimental_retired_temporary(handle)
                        self.assertEqual(target.read_bytes(), refreshed[2])
                    finally:
                        os.close(config_fd)
                        target.rename(temp)
                        parked_target.rename(target)
                    self.assertEqual(mime_recovery._validate_experimental_retired_temporary(handle), staged)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    temp.write_bytes(refreshed[2] + b'# changed\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_experimental_retired_temporary(handle)
                    self.assertEqual(target.read_bytes(), newer)
                    temp.write_bytes(refreshed[2])
                    self.assertEqual(mime_recovery._validate_experimental_retired_temporary(handle), staged)
                    parked = config / 'parked-staged'
                    temp.rename(parked)
                    temp.write_bytes(refreshed[2])
                    temp.chmod(0o600)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_experimental_retired_temporary(handle)
                    temp.unlink()
                    parked.rename(temp)
                    extra = config / '.dpane-mime-unexpected'
                    extra.write_bytes(b'unknown')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_experimental_retired_temporary(handle)
                    self.assertEqual(extra.read_bytes(), b'unknown')
                    extra.unlink()
                    child = os.fork()
                    if child == 0:
                        original_create = handle.create
                        def exit_after_cancel_record(name, data):
                            original_create(name, data)
                            if name == installation_registry.MIME_RETIRED_STAGE_CANCEL:
                                os._exit(85)
                        with patch.object(handle, 'create', side_effect=exit_after_cancel_record):
                            mime_recovery._cancel_experimental_retired_temporary(handle)
                        os._exit(86)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 85)
                    temp.write_bytes(refreshed[2] + b'# changed after cancel record\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_temporary(handle)
                    self.assertTrue(temp.exists())
                    temp.write_bytes(refreshed[2])
                    child = os.fork()
                    if child == 0:
                        original_unlink = os.unlink
                        def exit_after_temp_unlink(name, *args, **kwargs):
                            original_unlink(name, *args, **kwargs)
                            if name == temp.name:
                                os._exit(81)
                        with patch.object(os, 'unlink', side_effect=exit_after_temp_unlink):
                            mime_recovery._cancel_experimental_retired_temporary(handle)
                        os._exit(82)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 81)
                    self.assertFalse(temp.exists())
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    child = os.fork()
                    if child == 0:
                        original_unlink = os.unlink
                        def exit_after_staged_unlink(name, *args, **kwargs):
                            original_unlink(name, *args, **kwargs)
                            if name == installation_registry.MIME_RETIRED_STAGED:
                                os._exit(83)
                        with patch.object(os, 'unlink', side_effect=exit_after_staged_unlink):
                            mime_recovery._cancel_experimental_retired_temporary(handle)
                        os._exit(84)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 83)
                    self.assertNotIn(installation_registry.MIME_RETIRED_STAGED, handle.mime_names())
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    mime_recovery._cancel_experimental_retired_temporary(handle)
                    self.assertNotIn(installation_registry.MIME_RETIRED_STAGED, handle.mime_names())
                    self.assertNotIn(installation_registry.MIME_RETIRED_STAGE_CANCEL, handle.mime_names())
                    self.assertEqual(target.read_bytes(), newer)
                    mime_recovery._cancel_experimental_retired_apply_intent(handle)
                    self.assertEqual(mime_recovery._validate_experimental_retired_plan(handle), refreshed)
                    target.write_bytes(current)
            self.assertFalse((apps / 'dpane.desktop').exists())
            retired = apps / json.loads(marker[0])['retired_name']
            self.assertTrue(retired.is_file())
            self.assertEqual(target.read_bytes(), current)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_experimental_candidate_removal_resumes_after_record(self):
        self._experimental_removal_interruption('record')

    def test_experimental_candidate_removal_resumes_after_link(self):
        self._experimental_removal_interruption('link')

    def test_experimental_candidate_removal_resumes_after_unlink(self):
        self._experimental_removal_interruption('unlink')

    def test_experimental_candidate_removal_survives_process_exit_after_unlink(self):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            installer.register_candidate()
            current = target.read_bytes()
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                mime_recovery._stage_candidate_restoration_evidence(handle)
                marker = mime_recovery._stage_candidate_removal_intent(handle)
                unlink = os.unlink
                child = os.fork()
                if child == 0:
                    def exit_after_unlink(name, *args, **kwargs):
                        unlink(name, *args, **kwargs)
                        if name == 'dpane.desktop':
                            os._exit(73)
                    with patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True), \
                            patch.object(os, 'unlink', side_effect=exit_after_unlink):
                        mime_recovery._begin_experimental_candidate_removal(handle)
                    os._exit(74)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            with patch.object(mime_recovery, 'ALLOW_CANDIDATE_REMOVAL_EXPERIMENT', True), \
                    installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self.assertEqual(mime_recovery._experimental_candidate_removal_state(handle), 'retired')
                self.assertEqual(mime_recovery._resume_experimental_candidate_removal(handle), 'retired')
            self.assertEqual(target.read_bytes(), current)
            self.assertFalse((apps / 'dpane.desktop').exists())
            self.assertTrue((apps / json.loads(marker[0])['retired_name']).exists())

    def test_guard_model_wraps_separate_candidate_lifecycle(self):
        """Test-only writes model guard ordering; this is not product recovery."""
        import candidate_default_probe
        from mime_restore_plan import plan_default_guard, plan_guard_restore
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['/usr/bin/update-desktop-database', str(apps)], check=True, capture_output=True)
        target = config / 'mimeapps.list'
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            self.assertFalse(target.exists())
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            guard = plan_default_guard(None, 'other.desktop')
            target.write_bytes(guard)
            target.chmod(0o600)
            installer.register_candidate()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            def preview_unrelated():
                recorded = target.read_bytes()
                changed = recorded + b'text/plain=unrelated.desktop;\n'
                target.write_bytes(changed)
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    names = handle.names() | handle.mime_names()
                    records = {name: handle.read(name) for name in names}
                    result = mime_recovery._preview_candidate_restoration(handle)
                    self.assertEqual(result.status, 'restore-target')
                    self.assertIn(b'text/plain=unrelated.desktop;', result.content)
                    self.assertNotIn(b'inode/directory=dpane.desktop;', result.content)
                    draft, snapshot, restored = mime_recovery._candidate_restoration_evidence(handle)
                    evidence = json.loads(draft)
                    self.assertFalse(evidence['authorizes_write'])
                    self.assertEqual(snapshot, changed)
                    self.assertEqual(restored, result.content)
                    self.assertEqual(evidence['current_sha256'], hashlib.sha256(snapshot).hexdigest())
                    self.assertEqual(evidence['restored_sha256'], hashlib.sha256(restored).hexdigest())
                    self.assertEqual(evidence['record_sha256'],
                                     {name: hashlib.sha256(handle.read(name)[0]).hexdigest()
                                      for name in handle.mime_names()})
                    self.assertEqual(evidence['record_identity'],
                                     {name: handle.read(name)[1] for name in handle.mime_names()})
                    self.assertEqual(evidence['committed_identity'],
                                     handle.read(installation_registry.COMMITTED)[1])
                    self.assertEqual({name: handle.read(name) for name in names}, records)
                self.assertEqual(target.read_bytes(), changed)
                # Only the dedicated recovery handle can stage these records.
                merge = SimpleNamespace(
                    INTENT=installation_registry.MIME_MERGE_INTENT,
                    CURRENT=installation_registry.MIME_MERGE_CURRENT,
                    RESTORED=installation_registry.MIME_MERGE_RESTORED,
                    RECORDS=installation_registry.MIME_MERGE_DRAFT_RECORDS,
                    stage=mime_recovery._stage_candidate_restoration_evidence)
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    base_names = handle.mime_names()
                    real_create = handle.create
                    for stop_after in (merge.INTENT, merge.CURRENT, merge.RESTORED):
                        def interrupt(name, data):
                            real_create(name, data)
                            if name == stop_after:
                                raise OSError('injected staging interruption')
                        with patch.object(handle, 'create', side_effect=interrupt):
                            with self.assertRaises(OSError):
                                merge.stage(handle)
                        staged_names = handle.mime_names() & merge.RECORDS
                        self.assertIn(merge.INTENT, staged_names)
                        self.assertEqual(target.read_bytes(), changed)
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery.validate_for_launch(handle)
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                        self.assertEqual(handle.mime_names(), base_names)
                    def interrupt_after_intent(name, data):
                        real_create(name, data)
                        if name == merge.INTENT:
                            raise OSError('injected intent interruption')
                    for field, invalid in (('current_identity', 'invalid'), ('schema', True)):
                        with patch.object(handle, 'create', side_effect=interrupt_after_intent):
                            with self.assertRaises(OSError):
                                merge.stage(handle)
                        intent = self.home / '.local/state' / installation_registry.REGISTRY / merge.INTENT
                        damaged = json.loads(intent.read_bytes())
                        damaged[field] = invalid
                        intent.write_bytes(mime_recovery._json(damaged))
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                        self.assertEqual(target.read_bytes(), changed)
                        self.assertEqual(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS,
                                         {merge.INTENT})
                        # Isolated test cleanup for intentionally corrupted evidence.
                        os.unlink(merge.INTENT, dir_fd=handle.registry)
                        os.fsync(handle.registry)
                    child = os.fork()
                    if child == 0:
                        def exit_after_current(name, data):
                            real_create(name, data)
                            if name == merge.CURRENT:
                                os._exit(73)
                        handle.create = exit_after_current
                        try:
                            merge.stage(handle)
                        except BaseException:
                            os._exit(74)
                        os._exit(75)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 73)
                    self.assertEqual(handle.mime_names() & merge.RECORDS, {merge.INTENT, merge.CURRENT})
                    self.assertEqual(target.read_bytes(), changed)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery.validate_for_launch(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_staged_candidate_restoration_evidence(handle)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                    def change_while_staging(name, data):
                        real_create(name, data)
                        if name == merge.INTENT:
                            target.write_bytes(changed + b'# external change\n')
                    with patch.object(handle, 'create', side_effect=change_while_staging):
                        with self.assertRaises(ValueError):
                            merge.stage(handle)
                    self.assertEqual(target.read_bytes(), changed + b'# external change\n')
                    self.assertTrue(handle.mime_names() & merge.RECORDS)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery.validate_for_launch(handle)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(target.read_bytes(), changed + b'# external change\n')
                    target.write_bytes(changed)
                    self.assertEqual(handle.mime_names(), base_names)
                    held = Path(self.tmp.name) / 'held-mime-applied'
                    original_applied = handle.read(installation_registry.MIME_APPLIED)
                    def replace_record_with_same_bytes(name, data):
                        real_create(name, data)
                        if name == merge.INTENT:
                            os.rename(installation_registry.MIME_APPLIED, held,
                                      src_dir_fd=handle.registry)
                            fd = os.open(installation_registry.MIME_APPLIED,
                                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600,
                                         dir_fd=handle.registry)
                            try:
                                os.write(fd, original_applied[0])
                                os.fsync(fd)
                            finally:
                                os.close(fd)
                    with patch.object(handle, 'create', side_effect=replace_record_with_same_bytes):
                        with self.assertRaises(ValueError):
                            merge.stage(handle)
                    self.assertEqual(target.read_bytes(), changed)
                    self.assertNotEqual(handle.read(installation_registry.MIME_APPLIED)[1],
                                        original_applied[1])
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    os.unlink(installation_registry.MIME_APPLIED, dir_fd=handle.registry)
                    os.rename(held, installation_registry.MIME_APPLIED, dst_dir_fd=handle.registry)
                    os.fsync(handle.registry)
                    self.assertEqual(handle.read(installation_registry.MIME_APPLIED), original_applied)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                    merge.stage(handle)
                    refreshed_source = changed + b'# unrelated after staging\n'
                    target.write_bytes(refreshed_source)
                    refreshed = mime_recovery._refresh_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(refreshed[1], refreshed_source)
                    self.assertIn(b'# unrelated after staging', refreshed[2])
                    self.assertEqual(mime_recovery._validate_staged_candidate_restoration_evidence(handle), refreshed)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(target.read_bytes(), refreshed_source)
                    target.write_bytes(changed)
                    merge.stage(handle)
                    target.write_bytes(changed.replace(b'inode/directory=dpane.desktop;',
                                                       b'inode/directory=external.desktop;'))
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._refresh_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS,
                                     installation_registry.MIME_MERGE_DRAFT_RECORDS)
                    target.write_bytes(changed)
                    with patch.object(mime_recovery, '_stage_candidate_restoration_evidence',
                                      side_effect=OSError('injected restaging failure')):
                        with self.assertRaises(OSError):
                            mime_recovery._refresh_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                    self.assertEqual(target.read_bytes(), changed)
                    staged = merge.stage(handle)
                    self.assertEqual(staged[1], changed)
                    self.assertIn(b'text/plain=unrelated.desktop;', staged[2])
                    self.assertEqual(handle.mime_names(), base_names | merge.RECORDS)
                    self.assertEqual(target.read_bytes(), changed)
                    self.assertEqual(mime_recovery._validate_staged_candidate_restoration_evidence(handle), staged)
                    # Model the desired order only in the disposable fixture:
                    # withdraw the candidate while its guard is still active,
                    # then remove its association without losing another row.
                    candidate = apps / 'dpane.desktop'
                    withheld = root / 'withheld-dpane.desktop'
                    candidate.rename(withheld)
                    subprocess.run(['/usr/bin/update-desktop-database', str(apps)],
                                   check=True, capture_output=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    target.write_bytes(staged[2])
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    self.assertIn(b'text/plain=unrelated.desktop;', target.read_bytes())
                    target.write_bytes(changed)
                    withheld.rename(candidate)
                    subprocess.run(['/usr/bin/update-desktop-database', str(apps)],
                                   check=True, capture_output=True)
                    self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
                    self.assertEqual(mime_recovery._validate_staged_candidate_restoration_evidence(handle), staged)
                    target.write_bytes(changed + b'# later change\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(target.read_bytes(), changed + b'# later change\n')
                    target.write_bytes(changed)
                    stored = self.home / '.local/state' / installation_registry.REGISTRY / merge.RESTORED
                    stored.write_bytes(staged[2] + b'# corrupted\n')
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._validate_staged_candidate_restoration_evidence(handle)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertNotIn(installation_registry.MIME_MERGE_CLEANUP, handle.mime_names())
                    self.assertEqual(stored.read_bytes(), staged[2] + b'# corrupted\n')
                    stored.write_bytes(staged[2])
                    self.assertEqual(mime_recovery._validate_staged_candidate_restoration_evidence(handle), staged)
                    real_unlink = os.unlink
                    def interrupt_cleanup(name, *args, **kwargs):
                        real_unlink(name, *args, **kwargs)
                        if name == merge.CURRENT:
                            raise OSError('injected cleanup interruption')
                    with patch.object(mime_recovery.os, 'unlink', side_effect=interrupt_cleanup):
                        with self.assertRaises(OSError):
                            mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertIn(installation_registry.MIME_MERGE_CLEANUP, handle.mime_names())
                    self.assertEqual(target.read_bytes(), changed)
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery.validate_for_launch(handle)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                    staged = merge.stage(handle)
                    def change_during_cancel(name, data):
                        real_create(name, data)
                        if name == installation_registry.MIME_MERGE_CLEANUP:
                            target.write_bytes(changed + b'# external during cancel\n')
                    with patch.object(handle, 'create', side_effect=change_during_cancel):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(target.read_bytes(), changed + b'# external during cancel\n')
                    self.assertFalse(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS)
                    target.write_bytes(changed)
                    self.assertEqual(handle.mime_names(), base_names)
                    staged = merge.stage(handle)
                    target.write_bytes(changed.replace(b'inode/directory=dpane.desktop;',
                                                       b'inode/directory=external.desktop;'))
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS,
                                     installation_registry.MIME_MERGE_DRAFT_RECORDS)
                    target.write_bytes(changed)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                    staged = merge.stage(handle)
                    child = os.fork()
                    if child == 0:
                        def exit_after_intent(name, *args, **kwargs):
                            real_unlink(name, *args, **kwargs)
                            if name == merge.INTENT:
                                os._exit(76)
                        mime_recovery.os.unlink = exit_after_intent
                        try:
                            mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                        except BaseException:
                            os._exit(77)
                        os._exit(78)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 76)
                    self.assertEqual(handle.mime_names() & installation_registry.MIME_MERGE_RECORDS,
                                     {installation_registry.MIME_MERGE_CLEANUP})
                    self.assertEqual(target.read_bytes(), changed)
                    mime_recovery._cancel_staged_candidate_restoration_evidence(handle)
                    self.assertEqual(handle.mime_names(), base_names)
                original_preview = mime_recovery._preview_candidate_restoration
                calls = 0
                def alter_after_second_preview(handle):
                    nonlocal calls
                    result = original_preview(handle)
                    calls += 1
                    if calls == 2:
                        target.write_bytes(changed + b'# concurrent change\n')
                    return result
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    with patch.object(mime_recovery, '_preview_candidate_restoration',
                                      side_effect=alter_after_second_preview):
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._candidate_restoration_evidence(handle)
                self.assertEqual(target.read_bytes(), changed + b'# concurrent change\n')
                target.write_bytes(recorded)
                changed_default = recorded.replace(b'inode/directory=other.desktop;',
                                                   b'inode/directory=external.desktop;', 1)
                self.assertNotEqual(changed_default, recorded)
                target.write_bytes(changed_default)
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    result = mime_recovery._preview_candidate_restoration(handle)
                    self.assertEqual(result.status, 'restore-target')
                    self.assertIn(b'inode/directory=external.desktop;', result.content)
                self.assertEqual(target.read_bytes(), changed_default)
                target.write_bytes(recorded)
                conflicting = recorded.replace(b'inode/directory=dpane.desktop;',
                                               b'inode/directory=external.desktop;')
                self.assertNotEqual(conflicting, recorded)
                target.write_bytes(conflicting)
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    result = mime_recovery._preview_candidate_restoration(handle)
                    self.assertEqual((result.status, result.content), ('changed-by-others', conflicting))
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._candidate_restoration_evidence(handle)
                self.assertEqual(target.read_bytes(), conflicting)
                target.write_bytes(recorded)
                real_read = mime_recovery._read
                injected = False
                def changed_during_read(fd, name='mimeapps.list'):
                    nonlocal injected
                    data = real_read(fd, name)
                    if not injected and name == 'mimeapps.list':
                        injected = True
                        target.write_bytes(conflicting)
                    return data
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    with patch.object(mime_recovery, '_read', side_effect=changed_during_read):
                        with self.assertRaises(mime_recovery.MimeRecoveryError):
                            mime_recovery._preview_candidate_restoration(handle)
                self.assertTrue(injected)
                self.assertEqual(target.read_bytes(), conflicting)
                target.write_bytes(recorded)
                malformed = recorded + b'[Added Associations]\ninode/directory=duplicate.desktop;\n'
                target.write_bytes(malformed)
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._preview_candidate_restoration(handle)
                self.assertEqual(target.read_bytes(), malformed)
                target.write_bytes(recorded)
                candidate = apps / 'dpane.desktop'
                original_candidate = candidate.read_bytes()
                candidate.write_bytes(original_candidate + b'# external change\n')
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._preview_candidate_restoration(handle)
                self.assertEqual(candidate.read_bytes(), original_candidate + b'# external change\n')
                candidate.write_bytes(original_candidate)
            preview_unrelated()
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            preview_unrelated()
            self.assertEqual(installer.uninstall(), 'candidate-restored')
            self.assertFalse((apps / 'dpane.desktop').exists())
            self.assertEqual(target.read_bytes(), guard)
            restoration = plan_guard_restore(None, 'other.desktop', target.read_bytes())
            self.assertEqual((restoration.status, restoration.content), ('restore-target', None))
            target.unlink()
            subprocess.run(['/usr/bin/update-desktop-database', str(apps)], check=True, capture_output=True)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_isolated_temporary_explicit_default_and_candidate_lifecycle(self):
        """Rehearse MIME states; the test writes are not an operational procedure."""
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        target = config / 'mimeapps.list'
        original = b'[Default Applications]\ntext/plain=editor.desktop;\n'
        target.write_bytes(original)
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertFalse(candidate_default_probe.candidate_preflight(original, 'other.desktop', 'dpane.desktop'))
            temporary = original.replace(b'[Default Applications]\n',
                                         b'[Default Applications]\ninode/directory=other.desktop;\n', 1)
            target.write_bytes(temporary)
            self.assertTrue(candidate_default_probe.candidate_preflight(temporary, 'other.desktop', 'dpane.desktop'))
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            mime_recovery.restore()
            self.assertEqual(installer.uninstall(), 'candidate-restored')
            self.assertEqual(target.read_bytes(), temporary)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            target.write_bytes(original)
            self.assertEqual(target.read_bytes(), original)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_uninstall_resume_requires_intact_recorded_targets(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installer, '_remove_uninstall_targets', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        installer.resume_unstarted_uninstall()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'uninstall')

    def test_uninstall_partial_removal_and_unknown_objects_stop(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        unknown = self.home / '.local/lib/dpane/entry/unknown'
        unknown.write_text('keep')
        with self.assertRaises(installation_install.InstallationError):
            installer.uninstall()
        self.assertEqual(unknown.read_text(), 'keep')
        unknown.unlink()
        with patch.object(installer, '_remove_entry_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        installer.resume_unstarted_uninstall()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        self.assertFalse((self.home / '.local/lib/dpane/entry').exists())

    def test_uninstall_rejects_shared_lock(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with installation_registry.acquire(shared=True):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        self.assertTrue((self.home / '.local/lib/dpane/runtime').exists())

    def test_uninstall_resume_preserves_forwarder_created_after_absence_check(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installer, '_remove_entry_tree', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        forwarder = self.home / '.local/bin/dpane'
        preflight = installer._uninstall_preflight
        def introduce_foreign(*args, **kwargs):
            preflight(*args, **kwargs)
            forwarder.write_text('foreign')
        with patch.object(installer, '_uninstall_preflight', side_effect=introduce_foreign):
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_unstarted_uninstall()
        self.assertEqual(forwarder.read_text(), 'foreign')
        self.assertTrue((self.home / '.local/lib/dpane/entry').exists())

    def test_uninstall_resume_without_forwarder_evidence_preserves_existing_file(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installer, '_remove_uninstall_targets', side_effect=OSError('interrupted')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        with installation_registry.acquire(mime_recovery=True) as handle:
            marker = handle.read(installation_registry.UNINSTALL_FORWARDER)
            handle.remove(installation_registry.UNINSTALL_FORWARDER, marker)
        forwarder = self.home / '.local/bin/dpane'
        original = forwarder.read_bytes()
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_uninstall()
        self.assertEqual(forwarder.read_bytes(), original)
        self.assertTrue((self.home / '.local/lib/dpane/entry').exists())

    def test_uninstall_rejects_corrupt_record_and_keeps_targets(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        record = self.home / '.local/state/dpane-installation-records/operation.committed'
        record.write_bytes(b'broken')
        with self.assertRaises(installation_install.InstallationError):
            installer.uninstall()
        self.assertEqual(record.read_bytes(), b'broken')
        self.assertTrue((self.home / '.local/bin/dpane').exists())

    def test_uninstall_refuses_unknown_object_added_after_pending(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        original = installer._remove_uninstall_targets
        unknown = self.home / '.local/lib/dpane/entry/unknown'
        def mutate(*args):
            unknown.write_text('keep')
            return original(*args)
        with patch.object(installer, '_remove_uninstall_targets', side_effect=mutate):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        self.assertEqual(unknown.read_text(), 'keep')
        self.assertTrue((self.home / '.local/bin/dpane').exists())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending',
                                              installation_registry.UNINSTALL_FORWARDER})

    def test_uninstall_sync_failure_preserves_pending_and_survivors(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        neighbor = self.home / '.local/bin/other-app'
        neighbor.write_text('other app')
        original = installer._remove_uninstall_targets
        real_fsync = os.fsync
        bin_info = (self.home / '.local/bin').stat()
        def sync(fd):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (bin_info.st_dev, bin_info.st_ino):
                raise OSError('injected sync failure')
            return real_fsync(fd)
        def fail_sync(*args):
            with patch.object(installation_install.os, 'fsync', side_effect=sync):
                return original(*args)
        with patch.object(installer, '_remove_uninstall_targets', side_effect=fail_sync):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        self.assertFalse((self.home / '.local/bin/dpane').exists())
        self.assertTrue((self.home / '.local/lib/dpane/entry').exists())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending',
                                              installation_registry.UNINSTALL_FORWARDER})
            records = {name: handle.read(name) for name in handle.names()}
        # A still-unavailable sync must not advance the recovery or lose its evidence.
        with patch.object(installation_install.os, 'fsync', side_effect=sync):
            with self.assertRaisesRegex(installation_install.InstallationError, 'injected sync failure'):
                installer.resume_unstarted_uninstall()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        self.assertEqual(neighbor.read_text(), 'other app')
        installer.resume_unstarted_uninstall()
        self.assertFalse((self.home / '.local/lib/dpane/entry').exists())
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        self.assertEqual(neighbor.read_text(), 'other app')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.COMMITTED})
            self.assertEqual(json.loads(handle.read(installation_registry.COMMITTED)[0])['operation'], 'uninstall')

    def test_uninstall_commit_failure_preserves_pending_and_rejects_resume(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('sync failure')):
            with self.assertRaises(installation_install.InstallationError):
                installer.uninstall()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_uninstall()

    def _independent_admin(self):
        source = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('uninstall_admin_builder', source)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        admin = Path(self.tmp.name) / 'admin'
        builder.build_admin_candidate(admin)
        paths = admin / 'installation_paths.py'
        paths.write_text(paths.read_text() + "\nfrom types import SimpleNamespace\n"
                         + f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                         + "_real_stat, _real_fstat = os.stat, os.fstat\n"
                         + "_mapped_uid = _real_stat('/').st_uid\n"
                         + "def _normalize(info):\n"
                         + "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                         + "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                         + "    return info\n"
                         + "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                         + "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        return admin

    def test_legacy_admin_refuses_new_merge_marker_without_changes(self):
        """Exercise the prior independent CLI against an unknown staged record."""
        root = Path(__file__).resolve().parents[1]
        base = Path(self.tmp.name)
        data, config, empty = base / 'data', base / 'config', base / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        (data / 'applications').mkdir(mode=0o700)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        admin = self._independent_admin()
        try:
            for item in admin.iterdir():
                if item.is_dir() or item.name == 'rebind_entry_template.py':
                    continue
                source = 'packaging/release/admin.py' if item.name == 'dpane-admin' else item.name
                old = subprocess.check_output(['git', 'show', '38b2ac5:' + source],
                                              cwd=root, stderr=subprocess.DEVNULL)
                item.write_bytes(old)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest('旧管理CLIの基準コミットを参照できません')
        # The isolated account and mapped-root overrides are the only changes
        # to the old admin bundle; its code and journal rules remain old.
        paths = admin / 'installation_paths.py'
        paths.write_text(paths.read_text() + "\nfrom types import SimpleNamespace\n"
                         + f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                         + "_real_stat, _real_fstat = os.stat, os.fstat\n"
                         + "_mapped_uid = _real_stat('/').st_uid\n"
                         + "def _normalize(info):\n"
                         + "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                         + "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                         + "    return info\n"
                         + "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                         + "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        with patch.dict(os.environ, env, clear=True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
        area = self.home / '.local/state' / installation_registry.REGISTRY
        for name in (installation_registry.MIME_MERGE_INTENT, installation_registry.MIME_MERGE_CLEANUP,
                     installation_registry.MIME_REMOVE_INTENT, installation_registry.MIME_REMOVE_ACTIVE,
                     installation_registry.MIME_RETIRED_PLAN, installation_registry.MIME_RETIRED_CURRENT,
                     installation_registry.MIME_RETIRED_RESTORED, installation_registry.MIME_RETIRED_CANCEL,
                     installation_registry.MIME_RETIRED_APPLY_INTENT, installation_registry.MIME_RETIRED_STAGED,
                     installation_registry.MIME_RETIRED_STAGE_CANCEL, installation_registry.MIME_RETIRED_REPLACE,
                     installation_registry.MIME_LEGACY_MIGRATION, installation_registry.MIME_EXPLICIT_OBSERVATION,
                     installation_registry.MIME_EXPLICIT_ASSOC_INTENT, installation_registry.MIME_EXPLICIT_ASSOC_SOURCE,
                     installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE,
                     installation_registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE,
                     installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_GUARD_MAINTENANCE_SOURCE,
                     installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE,
                     installation_registry.MIME_REPEAT_MAINTENANCE_REBIND,
                     installation_registry.MIME_GUARD_MAINTENANCE_REBIND,
                     installation_registry.MIME_REARMED_MAINTENANCE_REBIND,
                     installation_registry.MIME_GUARD_PLAN, installation_registry.MIME_GUARD_BEFORE,
                     installation_registry.MIME_GUARD_PLANNED, installation_registry.MIME_GUARD_CANCEL,
                     installation_registry.MIME_GUARD_INTENT, installation_registry.MIME_GUARD_STAGED,
                     installation_registry.MIME_GUARD_PUBLISH, installation_registry.MIME_GUARD_STAGE_CANCEL,
                     installation_registry.MIME_GUARD_SOURCE, installation_registry.MIME_GUARD_ASSOC_INTENT,
                     installation_registry.MIME_GUARD_ASSOC_ACTIVE, installation_registry.MIME_GUARD_DEFAULT_SOURCE,
                     installation_registry.MIME_GUARD_DEFAULT_INTENT, installation_registry.MIME_GUARD_DEFAULT_ACTIVE,
                     installation_registry.MIME_GUARD_DEFAULT_DRAFT, installation_registry.MIME_GUARD_DEFAULT_CURRENT,
                     installation_registry.MIME_GUARD_DEFAULT_PROPOSED, installation_registry.MIME_GUARD_DEFAULT_APPLY_INTENT,
                     installation_registry.MIME_GUARD_DEFAULT_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_REPLACE,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, installation_registry.MIME_GUARD_DEFAULT_UNDO_CURRENT,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_INTENT, installation_registry.MIME_GUARD_DEFAULT_UNDO_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_REPLACE,
                     installation_registry.MIME_GUARD_DEFAULT_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_CANCEL,
                     installation_registry.MIME_GUARD_DEFAULT_STAGE_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL,
                     installation_registry.MIME_GUARD_DEFAULT_REPLACE_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_REPLACE_CANCEL,
                     installation_registry.MIME_GUARD_ANCHOR_A, installation_registry.MIME_GUARD_ANCHOR_B,
                     installation_registry.MIME_GUARD_REARM_PLAN, installation_registry.MIME_GUARD_REARM_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_RESTORE, installation_registry.MIME_GUARD_REMOVE_SOURCE,
                     installation_registry.MIME_GUARD_REMOVE_INTENT, installation_registry.MIME_GUARD_RELEASE_PLAN,
                     installation_registry.MIME_GUARD_RELEASE_CURRENT, installation_registry.MIME_GUARD_RELEASE_RESULT,
                     installation_registry.MIME_GUARD_RELEASE_INTENT, installation_registry.MIME_GUARD_RELEASE_STAGED,
                     installation_registry.MIME_GUARD_RELEASE_ACTIVE, installation_registry.MIME_GUARD_RELEASE_CANCEL,
                     installation_registry.MIME_GUARD_RELEASE_DRAFT_CANCEL,
                     installation_registry.MIME_GUARD_FINALIZE, *sorted(installation_registry.REBIND_RECORDS)):
            marker = area / name
            marker.write_bytes(b'{"schema":1}\n')
            marker.chmod(0o600)
            before = {item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}
            for command in ('register-candidate', 'uninstall', 'restore-default-file-manager'):
                with self.subTest(name=name, command=command):
                    result = subprocess.run([str(admin / 'dpane-admin'), command], cwd=self.home,
                                            env=env, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn('管理領域', result.stderr)
                    self.assertEqual({item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}, before)
                    self.assertTrue((self.home / '.local/bin/dpane').exists())
                    self.assertFalse((config / 'mimeapps.list').exists())
            inspected = subprocess.run([str(admin / 'dpane-admin'), 'inspect'], cwd=self.home,
                                       env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            self.assertIn('unexpected:' + name, json.loads(inspected.stdout)['registry']['issues'])
            self.assertEqual({item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}, before)
            marker.unlink()

    def test_current_admin_refuses_staged_merge_without_changes(self):
        base = Path(self.tmp.name)
        data, config, empty = base / 'data', base / 'config', base / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        (data / 'applications').mkdir(mode=0o700)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        admin = self._independent_admin()
        with patch.dict(os.environ, env, clear=True):
            installation_install.FormalInstaller(self.payload, self.entry).install_basic('1.0')
        area = self.home / '.local/state' / installation_registry.REGISTRY
        for name in (installation_registry.MIME_MERGE_INTENT, installation_registry.MIME_MERGE_CLEANUP,
                     installation_registry.MIME_REMOVE_INTENT, installation_registry.MIME_REMOVE_ACTIVE,
                     installation_registry.MIME_RETIRED_PLAN, installation_registry.MIME_RETIRED_CURRENT,
                     installation_registry.MIME_RETIRED_RESTORED, installation_registry.MIME_RETIRED_CANCEL,
                     installation_registry.MIME_RETIRED_APPLY_INTENT, installation_registry.MIME_RETIRED_STAGED,
                     installation_registry.MIME_RETIRED_STAGE_CANCEL, installation_registry.MIME_RETIRED_REPLACE,
                     installation_registry.MIME_LEGACY_MIGRATION, installation_registry.MIME_EXPLICIT_OBSERVATION,
                     installation_registry.MIME_EXPLICIT_ASSOC_INTENT, installation_registry.MIME_EXPLICIT_ASSOC_SOURCE,
                     installation_registry.MIME_EXPLICIT_ASSOC_ACTIVE,
                     installation_registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_ACTIVE_MAINTENANCE_SOURCE,
                     installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_GUARD_MAINTENANCE_SOURCE,
                     installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION,
                     installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE,
                     installation_registry.MIME_REPEAT_MAINTENANCE_REBIND,
                     installation_registry.MIME_GUARD_MAINTENANCE_REBIND,
                     installation_registry.MIME_REARMED_MAINTENANCE_REBIND,
                     installation_registry.MIME_GUARD_PLAN, installation_registry.MIME_GUARD_BEFORE,
                     installation_registry.MIME_GUARD_PLANNED, installation_registry.MIME_GUARD_CANCEL,
                     installation_registry.MIME_GUARD_INTENT, installation_registry.MIME_GUARD_STAGED,
                     installation_registry.MIME_GUARD_PUBLISH, installation_registry.MIME_GUARD_STAGE_CANCEL,
                     installation_registry.MIME_GUARD_SOURCE, installation_registry.MIME_GUARD_ASSOC_INTENT,
                     installation_registry.MIME_GUARD_ASSOC_ACTIVE, installation_registry.MIME_GUARD_DEFAULT_SOURCE,
                     installation_registry.MIME_GUARD_DEFAULT_INTENT, installation_registry.MIME_GUARD_DEFAULT_ACTIVE,
                     installation_registry.MIME_GUARD_DEFAULT_DRAFT, installation_registry.MIME_GUARD_DEFAULT_CURRENT,
                     installation_registry.MIME_GUARD_DEFAULT_PROPOSED, installation_registry.MIME_GUARD_DEFAULT_APPLY_INTENT,
                     installation_registry.MIME_GUARD_DEFAULT_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_REPLACE,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, installation_registry.MIME_GUARD_DEFAULT_UNDO_CURRENT,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_INTENT, installation_registry.MIME_GUARD_DEFAULT_UNDO_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_UNDO_REPLACE,
                     installation_registry.MIME_GUARD_DEFAULT_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_CANCEL,
                     installation_registry.MIME_GUARD_DEFAULT_STAGE_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL,
                     installation_registry.MIME_GUARD_DEFAULT_REPLACE_CANCEL, installation_registry.MIME_GUARD_DEFAULT_UNDO_REPLACE_CANCEL,
                     installation_registry.MIME_GUARD_ANCHOR_A, installation_registry.MIME_GUARD_ANCHOR_B,
                     installation_registry.MIME_GUARD_REARM_PLAN, installation_registry.MIME_GUARD_REARM_STAGED,
                     installation_registry.MIME_GUARD_DEFAULT_RESTORE, installation_registry.MIME_GUARD_REMOVE_SOURCE,
                     installation_registry.MIME_GUARD_REMOVE_INTENT, installation_registry.MIME_GUARD_RELEASE_PLAN,
                     installation_registry.MIME_GUARD_RELEASE_CURRENT, installation_registry.MIME_GUARD_RELEASE_RESULT,
                     installation_registry.MIME_GUARD_RELEASE_INTENT, installation_registry.MIME_GUARD_RELEASE_STAGED,
                     installation_registry.MIME_GUARD_RELEASE_ACTIVE, installation_registry.MIME_GUARD_RELEASE_CANCEL,
                     installation_registry.MIME_GUARD_RELEASE_DRAFT_CANCEL,
                     installation_registry.MIME_GUARD_FINALIZE):
            marker = area / name
            marker.write_bytes(b'{"schema":1}\n')
            marker.chmod(0o600)
            before = {item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}
            for command in ('register-candidate', 'uninstall', 'restore-default-file-manager'):
                with self.subTest(name=name, command=command):
                    result = subprocess.run([str(admin / 'dpane-admin'), command], cwd=self.home,
                                            env=env, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn('未完了のMIME復元計画', result.stderr)
                    self.assertEqual({item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}, before)
                    self.assertTrue((self.home / '.local/bin/dpane').exists())
                    self.assertFalse((config / 'mimeapps.list').exists())
            inspected = subprocess.run([str(admin / 'dpane-admin'), 'inspect'], cwd=self.home,
                                       env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            self.assertIn('unverified-mime:' + name, json.loads(inspected.stdout)['registry']['issues'])
            self.assertEqual({item.name: item.read_bytes() for item in area.iterdir() if item.is_file()}, before)
            marker.unlink()

    def test_independent_admin_uninstalls_after_payload_disappears(self):
        admin = self._independent_admin()
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        import shutil
        shutil.rmtree(self.payload)
        shutil.rmtree(self.entry)
        result = subprocess.run([str(admin / 'dpane-admin'), 'uninstall'], cwd=self.home,
                                env=dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE='1'),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('取消しが必要な候補登録はありません', result.stdout)
        self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())

    def _uninstall_candidate_scenario(self, change_default=False, external_change=False, interrupted=False, independent=False,
                                      partial_exit=False, external_default=False):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            if change_default:
                mime_recovery.set_default_file_manager()
            if external_change or external_default:
                modified = (target.read_bytes().replace(b'inode/directory=dpane.desktop;',
                                                       b'inode/directory=other.desktop;') if external_default
                            else target.read_bytes() + b'text/plain=other.desktop;\n')
                if external_default:
                    self.assertNotEqual(modified, target.read_bytes())
                target.write_bytes(modified)
                with self.assertRaises(installation_install.InstallationError):
                    installer.uninstall()
                self.assertEqual(target.read_bytes(), modified)
                self.assertTrue((apps / 'dpane.desktop').exists())
                self.assertTrue((self.home / '.local/lib/dpane/runtime').exists())
            else:
                if partial_exit:
                    settings = config / 'dpane'
                    settings.mkdir(mode=0o700, parents=True, exist_ok=True)
                    (settings / 'bookmarks.json').write_text('{"version":1,"bookmarks":[]}')
                    (settings / 'bookmarks.json').chmod(0o600)
                    forwarder = self.home / '.local/bin/dpane'
                    forwarder_bytes = forwarder.read_bytes()
                    child = os.fork()
                    if child == 0:
                        with patch.object(installer, '_remove_entry_tree', side_effect=lambda *args: os._exit(73)):
                            installer.uninstall()
                        os._exit(74)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 73)
                    self.assertEqual(target.read_bytes(), before)
                    self.assertFalse((apps / 'dpane.desktop').exists())
                    self.assertFalse(forwarder.exists())
                    forwarder.write_bytes(forwarder_bytes)
                    forwarder.chmod(0o700)
                    with self.assertRaises(installation_install.InstallationError):
                        installer.resume_unstarted_uninstall()
                    self.assertEqual(forwarder.read_bytes(), forwarder_bytes)
                    forwarder.unlink()
                    unknown = self.home / '.local/lib/dpane/entry/unknown'
                    unknown.write_text('foreign')
                    with self.assertRaises(installation_install.InstallationError):
                        installer.resume_unstarted_uninstall()
                    self.assertEqual(unknown.read_text(), 'foreign')
                    unknown.unlink()
                    admin = self._independent_admin()
                    result = subprocess.run([str(admin / 'dpane-admin'), 'resume-unstarted-uninstall'],
                                            cwd=self.home, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((settings / 'bookmarks.json').read_text(), '{"version":1,"bookmarks":[]}')
                elif interrupted:
                    with patch.object(installer, '_remove_uninstall_targets', side_effect=OSError('interrupted')):
                        with self.assertRaisesRegex(installation_install.InstallationError, '候補取消し完了後'):
                            installer.uninstall()
                    self.assertEqual(target.read_bytes(), before)
                    self.assertFalse((apps / 'dpane.desktop').exists())
                    installer.resume_unstarted_uninstall()
                elif independent:
                    admin = self._independent_admin()
                    recovery = admin / 'mime_recovery.py'
                    recovery.write_text(recovery.read_text().replace(
                        "DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'", "DESKTOP_ID = 'dpane.desktop'"))
                    result = subprocess.run([str(admin / 'dpane-admin'), 'uninstall'], cwd=self.home,
                                            env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('候補登録を取り消し', result.stdout)
                else:
                    self.assertEqual(installer.uninstall(), 'candidate-restored')
                self.assertEqual(target.read_bytes(), before)
                self.assertFalse((apps / 'dpane.desktop').exists())
                self.assertFalse((self.home / '.local/lib/dpane/runtime').exists())
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    self.assertEqual(handle.mime_names(), set())
                    self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'uninstall')

    def test_uninstall_restores_candidate(self):
        self._uninstall_candidate_scenario()

    def test_uninstall_restores_candidate_and_changed_default(self):
        self._uninstall_candidate_scenario(change_default=True)

    def test_uninstall_preserves_external_mime_change(self):
        self._uninstall_candidate_scenario(external_change=True)

    def test_uninstall_preserves_later_default_choice(self):
        self._uninstall_candidate_scenario(change_default=True, external_default=True)

    def test_uninstall_resumes_after_candidate_restoration(self):
        self._uninstall_candidate_scenario(change_default=True, interrupted=True)

    def test_uninstall_resumes_after_forwarder_removed_by_interrupted_process(self):
        self._uninstall_candidate_scenario(change_default=True, partial_exit=True)

    def test_uninstall_candidate_using_independent_admin(self):
        self._uninstall_candidate_scenario(change_default=True, independent=True)

    def test_candidate_requirements_read_rejects_bad_input_and_symlink(self):
        name = self.payload / 'candidate-requirements.json'
        value = {'schema': 1, 'entry_format': 1, 'record_format': 1,
                 'payload_abi': 1, 'admin_format': 1, 'version': '1.0'}
        name.write_text(json.dumps(value))
        name.chmod(0o600)
        self.assertEqual(json.loads(installation_install._read_candidate_requirements(
            self.payload, '1.0')), value)
        for content in ('{"schema":1,"schema":1}', '{', json.dumps(dict(value, admin_format=2))):
            name.write_text(content)
            with self.subTest(content=content), self.assertRaises((ValueError, OSError,
                    installation_launch.LaunchError, installation_install.InstallationError)):
                installation_install._read_candidate_requirements(self.payload, '1.0')
        name.unlink()
        name.symlink_to(self.payload / 'dpane')
        with self.assertRaises(OSError):
            installation_install._read_candidate_requirements(self.payload, '1.0')

    def test_invalid_candidate_is_rejected_before_initial_install_mutation(self):
        path = self.payload / 'candidate-requirements.json'
        for data in (None, b'{', b'{"schema":1,"schema":1}',
                     json.dumps({'schema': 2}).encode()):
            if path.exists():
                path.unlink()
            if data is not None:
                path.write_bytes(data)
                path.chmod(0o600)
            with self.subTest(data=data), self.assertRaises(installation_install.InstallationError):
                installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
            self.assertEqual(list(self.home.iterdir()), [])

    def test_missing_candidate_launcher_is_rejected_before_install_mutation(self):
        (self.entry / 'dpane-entry').unlink()
        (self.entry / 'other').write_text('not a launcher')
        with self.assertRaises(installation_install.InstallationError):
            installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        self.assertEqual(list(self.home.iterdir()), [])

    def test_update_rejects_incompatible_candidate_entry_before_pending(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._candidate('1.1')
        (self.entry / 'dpane-entry').write_text('different candidate entry')
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.1')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.0')

    def test_update_rejects_incompatible_requirements_without_touching_records(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        records = self.home / '.local/state/dpane-installation-records'
        original = (records / installation_registry.COMMITTED).read_bytes()
        requirements = self.payload / 'candidate-requirements.json'
        for field in ('schema', 'entry_format', 'record_format', 'payload_abi', 'admin_format'):
            self._candidate('1.1')
            value = json.loads(requirements.read_text())
            value[field] = 2
            requirements.write_text(json.dumps(value))
            with self.subTest(field=field), self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
            self.assertEqual((records / installation_registry.COMMITTED).read_bytes(), original)
            self.assertFalse((records / installation_registry.PENDING).exists())

    def test_update_rechecks_candidate_after_initial_snapshot(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._candidate('1.1')
        original = installation_install._candidate_snapshot
        count = 0
        def changed(*args):
            nonlocal count
            count += 1
            if count == 2:
                self._candidate('2.0')
            return original(*args)
        with patch.object(installation_install, '_candidate_snapshot', side_effect=changed):
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.0')

    def test_independent_inspection_reports_pending_and_mime_evidence(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with installation_registry.acquire(mime_recovery=True) as handle:
            committed = handle.read(installation_registry.COMMITTED)[0]
            handle.create(installation_registry.PENDING, committed)
            handle.create(installation_registry.MIME_BEFORE, b'partial')
            handle.create(installation_registry.MIME_NEXT_METADATA, b'unverified')
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('independent_inspection_test', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        result = admin.inspect()
        self.assertEqual(result['management']['committed_state'], 'unfinished-or-recovery-evidence')
        self.assertIn(installation_registry.MIME_BEFORE, result['management']['mime_records'])
        self.assertIn(installation_registry.MIME_NEXT_METADATA, result['management']['mime_records'])
        self.assertFalse(result['authorizes_recovery'])
        with installation_registry.acquire(mime_recovery=True) as handle:
            self.assertEqual(handle.read(installation_registry.MIME_BEFORE)[0], b'partial')
            self.assertEqual(handle.read(installation_registry.MIME_NEXT_METADATA)[0], b'unverified')

    def test_independent_inspection_identifies_missing_or_unsafe_parent(self):
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('independent_inspection_parent_test', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        local = self.home / '.local'
        result = admin.inspect()
        self.assertFalse(result['authorizes_recovery'])
        for name in ('foundation', 'registry'):
            self.assertEqual(result[name]['status'], 'parent-absent')
            self.assertEqual(result[name]['missing_path'], str(local))
            self.assertIn('初期状態', result[name]['guidance'])
            self.assertTrue(result[name]['target'].startswith(str(local / 'state') + '/'))
        self.assertFalse(local.exists())
        local.mkdir(mode=0o700)
        result = admin.inspect()
        for name in ('foundation', 'registry'):
            self.assertEqual(result[name]['missing_path'], str(local / 'state'))
        self.assertEqual(list(local.iterdir()), [])
        local.chmod(0o777)
        result = admin.inspect()
        for name in ('foundation', 'registry'):
            self.assertEqual(result[name]['status'], 'unavailable')
            self.assertIn('権限', result[name]['error'])
            self.assertIn(str(local), result[name]['error'])
            self.assertNotIn('guidance', result[name])
        self.assertEqual(list(local.iterdir()), [])

    def test_independent_inspection_lists_initial_targets_without_creating_them(self):
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('initial_targets_admin', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        config, data = Path(self.tmp.name) / 'config', Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config), 'XDG_DATA_HOME': str(data)}):
            result = admin.inspect()
        targets = result['initial_targets']
        self.assertFalse(targets['authorizes_installation'])
        self.assertIn('FS機能', targets['guidance'])
        self.assertEqual(targets['placement'], str(self.home / '.local/lib/dpane'))
        self.assertEqual(targets['forwarder'], str(self.home / '.local/bin/dpane'))
        self.assertEqual(targets['settings'], str(config / 'dpane'))
        self.assertEqual(targets['menu'], str(data / 'applications/io.github.tuyomori_cyber.Dpane.Menu.desktop'))
        self.assertFalse((self.home / '.local').exists())
        self.assertFalse(config.exists())
        self.assertFalse(data.exists())

    def test_initial_target_diagnostic_reports_invalid_xdg_values_independently(self):
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('invalid_initial_targets_admin', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': '/tmp/../invalid',
                                     'XDG_DATA_HOME': '/tmp/../invalid'}):
            targets = admin.inspect()['initial_targets']
        self.assertFalse(targets['authorizes_installation'])
        self.assertIn('不正', targets['settings_error'])
        self.assertIn('不正', targets['menu_error'])
        self.assertEqual(targets['placement'], str(self.home / '.local/lib/dpane'))
        self.assertFalse((self.home / '.local').exists())

    def test_initial_install_records_and_validates_fixed_targets(self):
        installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        parent = self.home / '.local/lib/dpane'
        self.assertTrue((parent / 'entry/dpane-entry').is_file())
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.0')
        self.assertTrue((self.home / '.local/bin/dpane').is_file())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        with self.assertRaises(installation_install.InstallationError):
            installation_install.FormalInstaller(self.payload, self.entry).install('1.0')

    def test_candidate_required_install_retains_incomplete_marker(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0', candidate_required=True)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.COMMITTED,
                                             installation_registry.CANDIDATE_PENDING})
            committed = handle.read(installation_registry.COMMITTED)[0]
            marker = json.loads(handle.read(installation_registry.CANDIDATE_PENDING)[0])
            self.assertEqual(marker, {'schema': 1, 'install_sha256': hashlib.sha256(committed).hexdigest()})
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.1')

    def test_candidate_required_install_failure_keeps_pending_marker(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('injected')):
            with self.assertRaises(installation_install.InstallationError):
                installer.install('1.0', candidate_required=True)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.PENDING,
                                             installation_registry.CANDIDATE_PENDING})
            pending = handle.read(installation_registry.PENDING)[0]
            self.assertEqual(json.loads(handle.read(installation_registry.CANDIDATE_PENDING)[0])['install_sha256'],
                             hashlib.sha256(pending).hexdigest())

    def test_formal_entry_rejects_incomplete_candidate(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('candidate_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        installation_install.FormalInstaller(self.payload, formal_entry).install('1.0', candidate_required=True)
        result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 3)
        self.assertIn('未完了', result.stderr)

    def test_formal_entry_checks_candidate_and_nested_default(self):
        import candidate_desktop
        from mime_restore_plan import plan_candidate_association, plan_default_change
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('active_candidate_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        entry_recovery = formal_entry / 'mime_recovery.py'
        entry_recovery.write_text(entry_recovery.read_text().replace(
            'io.github.tuyomori_cyber.Dpane.desktop', 'dpane.desktop'))
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0', candidate_required=True)
        root = Path(self.tmp.name)
        data = root / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        config = root / 'config'
        config.mkdir(mode=0o700)
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target = config / 'mimeapps.list'
        target.write_bytes(before); target.chmod(0o600)
        empty = root / 'empty'
        empty.mkdir(mode=0o700)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus', PYTHONPATH='')
        def launch():
            return subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                  env=env, capture_output=True, text=True, timeout=10)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'APPLY_ENABLED', True), \
                patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle); candidate_desktop._create(handle)
            association = plan_candidate_association(before, 'dpane.desktop')
            mime_recovery.begin(planned=association, candidate=True)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._finalize_candidate_install(handle)
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, plan_default_change(association, 'dpane.desktop'))
                mime_recovery._apply_nested_default(handle)
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(mime_recovery.restore(), 'restore-default')
            self.assertEqual(target.read_bytes(), association)
            self.assertTrue((apps / 'dpane.desktop').exists())
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            mime_recovery.set_default_file_manager()
            self.assertEqual(launch().returncode, 0)
            mime_recovery.restore()
            self._candidate('1.1')
            installer.update('1.1')
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            (apps / 'dpane.desktop').chmod(0o644)
            self.assertEqual(launch().returncode, 3)
            (apps / 'dpane.desktop').chmod(0o600)
            mime_recovery.restore_candidate_registration()
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((apps / 'dpane.desktop').exists())

    def _initial_storage_failure(self, number):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        with patch.object(installation_install, '_copy_tree', side_effect=OSError(number, 'injected')):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.install('1.0', candidate_required=True)
        self.assertIn(str(self.entry), str(stopped.exception))
        self.assertIn(str(self.home / '.local/lib/dpane/entry'), str(stopped.exception))
        with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.PENDING, installation_registry.CANDIDATE_PENDING})
        self.assertFalse((self.home / '.local/lib/dpane/entry').exists())
        self.assertFalse((self.home / '.local/bin/dpane').exists())

    def test_initial_enospc_preserves_pending(self):
        self._initial_storage_failure(errno.ENOSPC)

    def test_initial_read_only_failure_preserves_pending(self):
        self._initial_storage_failure(errno.EROFS)

    def test_initial_permission_failure_preserves_pending(self):
        self._initial_storage_failure(errno.EACCES)

    def test_reinstall_rejects_lock_and_inconsistent_uninstall_record(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.uninstall()
        self._candidate('1.1')
        with installation_registry.acquire(shared=True):
            with self.assertRaises(installation_install.InstallationError):
                installer.reinstall('1.1')
        path = self.home / '.local/state/dpane-installation-records/operation.committed'
        original = path.read_bytes()
        record = json.loads(original)
        files = record['uninstall']['versions']['1.0']
        first = next(name for name, value in files.items() if value['type'] == 'file')
        files[first]['sha256'] = '0' * 64
        damaged = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode()
        path.write_bytes(damaged)
        with self.assertRaises(installation_install.InstallationError):
            installer.reinstall('1.1')
        self.assertEqual(path.read_bytes(), damaged)
        self.assertFalse((self.home / '.local/lib/dpane/entry').exists())
        self.assertFalse((self.home / '.local/bin/dpane').exists())

    def _reinstall_scenario(self, complete=False):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            settings = config / 'dpane'
            settings.mkdir(mode=0o700)
            (settings / 'bookmarks.json').write_text('{\"version\": 1, \"bookmarks\": []}')
            (settings / 'bookmarks.json').chmod(0o600)
            installer.uninstall()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                removed = handle.read(installation_registry.COMMITTED)
            self._candidate('1.1')
            foreign = self.home / '.local/lib/dpane/entry'
            foreign.mkdir()
            (foreign / 'keep').write_text('foreign')
            with self.assertRaises(installation_install.InstallationError):
                installer.reinstall('1.1')
            self.assertEqual((foreign / 'keep').read_text(), 'foreign')
            (foreign / 'keep').unlink()
            foreign.rmdir()
            interruption = (patch.object(installation_registry.RegistryHandle, 'commit_staged',
                                         side_effect=OSError('interrupted')) if complete else
                            patch.object(installer, '_populate_initial_install', side_effect=OSError('interrupted')))
            with interruption:
                with self.assertRaises(installation_install.InstallationError):
                    installer.reinstall('1.1')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING,
                                                   installation_registry.CANDIDATE_PENDING})
                self.assertEqual(handle.read(installation_registry.COMMITTED), removed)
            import shutil
            shutil.copytree(self.payload, root / 'runtime')
            admin = self._independent_admin()
            recovery = admin / 'mime_recovery.py'
            recovery.write_text(recovery.read_text().replace(
                "DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'", "DESKTOP_ID = 'dpane.desktop'"))
            result = subprocess.run([str(admin / 'dpane-admin'), 'resume-install'],
                                    cwd=self.home, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                mime_recovery.validate_for_launch(handle)
                record = json.loads(handle.read(installation_registry.COMMITTED)[0])
                self.assertEqual(record['config_directory'], str(settings))
                self.assertEqual(record['contract']['version'], '1.1')
            self.assertEqual((settings / 'bookmarks.json').read_text(), '{\"version\": 1, \"bookmarks\": []}')
            self.assertTrue((apps / 'dpane.desktop').exists())
            self.assertNotEqual(removed[0], json.dumps(record).encode())
            installer.uninstall()
            self.assertEqual((settings / 'bookmarks.json').read_text(), '{\"version\": 1, \"bookmarks\": []}')
            result = subprocess.run([str(admin / 'dpane-admin'), 'reinstall', '--version', '1.1'],
                                    cwd=self.home, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((apps / 'dpane.desktop').exists())
            self.assertTrue((apps / 'io.github.tuyomori_cyber.Dpane.Menu.desktop').exists())
            result = subprocess.run([str(admin / 'dpane-admin'), 'register-candidate'],
                                    cwd=self.home, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((apps / 'dpane.desktop').exists())
            self.assertEqual((settings / 'bookmarks.json').read_text(), '{\"version\": 1, \"bookmarks\": []}')

    def test_reinstall_resumes_before_placement_and_preserves_settings(self):
        self._reinstall_scenario()

    def test_reinstall_resumes_complete_placement_and_preserves_settings(self):
        self._reinstall_scenario(complete=True)

    def _resume_initial_install_scenario(self, complete=False, process_exit=False, entry_partial=False):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            if process_exit:
                child = os.fork()
                if child == 0:
                    create = installation_registry.RegistryHandle.create
                    def exit_after_entry(handle, name, data):
                        create(handle, name, data)
                        if name == installation_registry.ENTRY_PLACED:
                            os._exit(71)
                    interruption = (patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_entry)
                                    if entry_partial else
                                    patch.object(installation_registry.RegistryHandle, 'commit_staged',
                                                 side_effect=lambda *args: os._exit(71)) if complete else
                                    patch.object(installer, '_populate_initial_install',
                                                 side_effect=lambda *args, **kwargs: os._exit(71)))
                    with interruption:
                        installer.install_with_candidate('1.0')
                    os._exit(72)
                _, status = os.waitpid(child, 0)
                self.assertEqual(os.waitstatus_to_exitcode(status), 71)
            else:
                interruption = (patch.object(installation_registry.RegistryHandle, 'commit_staged',
                                             side_effect=OSError('interrupted')) if complete else
                                patch.object(installer, '_populate_initial_install', side_effect=OSError('interrupted')))
                with interruption:
                    with self.assertRaises(installation_install.InstallationError):
                        installer.install_with_candidate('1.0')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                expected = {installation_registry.PENDING, installation_registry.CANDIDATE_PENDING}
                if entry_partial:
                    expected.add(installation_registry.ENTRY_PLACED)
                self.assertEqual(handle.names(), expected)
                original = handle.read(installation_registry.PENDING)
                records = {name: handle.read(name) for name in handle.names()}
            if process_exit and (entry_partial or complete):
                before_target = target.read_bytes()
                with patch.object(installation_install, '_read_candidate_requirements',
                                  side_effect=OSError(errno.EIO, 'injected initial resume read failure')):
                    with self.assertRaises(installation_install.InstallationError) as stopped:
                        installer.resume_install()
                self.assertIn(str(self.payload / 'candidate-requirements.json'), str(stopped.exception))
                self.assertIn('injected initial resume read failure', str(stopped.exception))
                self.assertEqual(target.read_bytes(), before_target)
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
            extra = self.home / '.local/lib/dpane/entry'
            if entry_partial:
                saved = root / 'saved-installed-entry'
                extra.rename(saved)
                shutil.copytree(self.entry, extra)
                with self.assertRaises(installation_install.InstallationError):
                    installer.resume_install()
                self.assertTrue(extra.exists())
                shutil.rmtree(extra)
                saved.rename(extra)
            if not complete and not entry_partial:
                extra.mkdir()
            (extra / 'unknown').write_text('keep')
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_install()
            self.assertEqual((extra / 'unknown').read_text(), 'keep')
            (extra / 'unknown').unlink()
            if not complete and not entry_partial:
                extra.rmdir()
            payload_file = self.payload / 'dpane'
            old = payload_file.read_bytes()
            payload_file.write_bytes(old + b'changed')
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_install()
            payload_file.write_bytes(old)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.read(installation_registry.PENDING), original)
            marker = self.home / '.local/state/dpane-installation-records' / installation_registry.CANDIDATE_PENDING
            marker_data = marker.read_bytes()
            marker.write_bytes(b'corrupt')
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_install()
            marker.write_bytes(marker_data)
            if complete:
                target_file = extra / 'dpane-entry'
                target_info = target_file.stat()
                real_fsync = os.fsync
                def fail_file_sync(fd):
                    info = os.fstat(fd)
                    if (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino):
                        raise OSError('injected sync failure')
                    return real_fsync(fd)
                with patch.object(installation_install.os, 'fsync', side_effect=fail_file_sync):
                    with self.assertRaises(installation_install.InstallationError):
                        installer.resume_install()
                with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                    self.assertEqual(handle.read(installation_registry.PENDING), original)
            if entry_partial or complete:
                shutil.copytree(self.payload, root / 'runtime')
                admin = self._independent_admin()
                recovery = admin / 'mime_recovery.py'
                recovery.write_text(recovery.read_text().replace(
                    "DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'", "DESKTOP_ID = 'dpane.desktop'"))
                result = subprocess.run([str(admin / 'dpane-admin'), 'resume-install'], cwd=self.home,
                                        env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
            else:
                installer.resume_install()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(json.loads(handle.read(installation_registry.COMMITTED)[0])['config_directory'],
                                 str(config / 'dpane'))
                mime_recovery.validate_for_launch(handle)
            self.assertTrue((apps / 'dpane.desktop').exists())

    def test_resume_initial_install_before_placement(self):
        self._resume_initial_install_scenario()

    def test_resume_initial_install_after_complete_placement(self):
        self._resume_initial_install_scenario(complete=True)

    def test_resume_initial_install_after_process_exit(self):
        self._resume_initial_install_scenario(process_exit=True)

    def test_resume_complete_initial_install_after_process_exit(self):
        self._resume_initial_install_scenario(complete=True, process_exit=True)

    def test_resume_initial_install_after_entry_process_exit(self):
        self._resume_initial_install_scenario(process_exit=True, entry_partial=True)

    def test_install_with_candidate_completes_and_preserves_default(self):
        import candidate_default_probe
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install_with_candidate('1.0')
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self.assertIn('dpane.desktop', candidate_default_probe._query_associated())
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                mime_recovery.validate_for_launch(handle)
            self._candidate('1.1')
            association = target.read_bytes()
            target.write_bytes(association + b'text/plain=other.desktop;\n')
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
            target.write_bytes(association)
            real_update_commit = installation_registry.RegistryHandle.commit_staged
            def fail_published_update(handle, pending, committed=None):
                if json.loads(pending[0])['operation'] == 'update':
                    raise OSError('injected published update failure')
                return real_update_commit(handle, pending, committed)
            with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=fail_published_update):
                with self.assertRaises(installation_install.InstallationError):
                    installer.update('1.1')
            target.write_bytes(association + b'text/plain=other.desktop;\n')
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_published_update()
            target.write_bytes(association)
            installer.resume_published_update()
            with patch.object(installer, '_remove_version', side_effect=OSError('injected prune interruption')):
                with self.assertRaises(installation_install.InstallationError):
                    installer.prune('1.0')
            installer.resume_unstarted_prune()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                mime_recovery.validate_for_launch(handle)
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            self._candidate('1.2')
            installer.update('1.2')
            installer.prune('1.1')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                mime_recovery.validate_for_launch(handle)
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self._candidate('1.3')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                before_reject = handle.read(installation_registry.COMMITTED)
            entry_file = self.entry / 'dpane-entry'
            entry_source = entry_file.read_bytes()
            entry_file.write_bytes(entry_source + b'# incompatible\n')
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.3')
            entry_file.write_bytes(entry_source)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.read(installation_registry.COMMITTED), before_reject)
            real_commit = installation_registry.RegistryHandle.commit_staged
            def fail_binding(handle, pending, committed=None):
                if json.loads(pending[0])['mime_recovery']['schema'] == 7:
                    raise OSError('injected binding failure')
                return real_commit(handle, pending, committed)
            with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=fail_binding):
                with self.assertRaises(installation_install.InstallationError):
                    installer.update('1.3')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING})
            installer.update('1.3')
            installer.prune('1.2')
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                mime_recovery.validate_for_launch(handle)
            real_promote = installation_registry.RegistryHandle.promote_mime_metadata
            def fail_before_promote(handle, old, new):
                raise OSError('injected before metadata promotion')
            def fail_after_promote(handle, old, new):
                real_promote(handle, old, new)
                raise OSError('injected after metadata promotion')
            real_remove_nested = installation_registry.RegistryHandle.remove_nested_mime_record
            def fail_after_cleanup(handle, name, expected):
                real_remove_nested(handle, name, expected)
                raise OSError('injected rebind cleanup failure')
            with patch.object(installation_registry.RegistryHandle, 'promote_mime_metadata', new=fail_before_promote):
                with self.assertRaises(OSError):
                    mime_recovery.set_default_file_manager()
            with patch.object(installation_registry.RegistryHandle, 'promote_mime_metadata', new=fail_after_promote):
                with self.assertRaises(OSError):
                    mime_recovery.set_default_file_manager()
            with patch.object(installation_registry.RegistryHandle, 'remove_nested_mime_record', new=fail_after_cleanup):
                with self.assertRaises(OSError):
                    mime_recovery.set_default_file_manager()
            mime_recovery.set_default_file_manager()
            self.assertEqual(candidate_default_probe._query_effective(), 'dpane.desktop')
            mime_recovery.restore()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')
            self._candidate('1.4')
            installer.update('1.4')
            installer.prune('1.3')
            source = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_DEFAULT_SOURCE
            original_source = source.read_bytes()
            source.write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                mime_recovery.restore_candidate_registration()
            self.assertTrue(source.exists())
            source.write_bytes(original_source)
            original_unlink = os.unlink
            def fail_candidate(path, *args, **kwargs):
                if path == 'dpane.desktop':
                    raise OSError('injected candidate removal failure')
                return original_unlink(path, *args, **kwargs)
            with patch.object(mime_recovery.os, 'unlink', side_effect=fail_candidate):
                with self.assertRaises(OSError):
                    mime_recovery.restore_candidate_registration()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING})
            mime_recovery.restore_candidate_registration()
            self.assertEqual(candidate_default_probe._query_effective(), 'other.desktop')

    def test_install_with_candidate_failure_preserves_incomplete_marker(self):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        (data / 'applications').mkdir(mode=0o700)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            with self.assertRaises(installation_install.InstallationError):
                installer.install_with_candidate('1.0')
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED,
                                                 installation_registry.CANDIDATE_PENDING})
            (data / 'applications' / 'other.desktop').write_text(
                '[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
            target = config / 'mimeapps.list'
            target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            target.chmod(0o600)
            with patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
                installer.resume_candidate_install()
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})

    def test_candidate_creation_interruption_preserves_unverified_file(self):
        root = Path(self.tmp.name)
        data, config, empty = root / 'data', root / 'config', root / 'empty'
        for path in (data, config, empty):
            path.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        real_create = installation_registry.RegistryHandle.create
        def fail_metadata(handle, name, data):
            if name == installation_registry.DESKTOP_METADATA:
                raise OSError('injected candidate metadata failure')
            return real_create(handle, name, data)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            installer = installation_install.FormalInstaller(self.payload, self.entry)
            installer.install('1.0', candidate_required=True)
            with patch.object(installation_registry.RegistryHandle, 'create', new=fail_metadata):
                with self.assertRaises(installation_install.InstallationError):
                    installer.resume_candidate_install()
            candidate = apps / 'dpane.desktop'
            original = candidate.read_bytes()
            with self.assertRaises(installation_install.InstallationError):
                installer.resume_candidate_install()
            self.assertEqual(candidate.read_bytes(), original)
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED,
                                                 installation_registry.CANDIDATE_PENDING})
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE})

    def test_unverified_mime_record_blocks_update_and_is_preserved(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        directory = self.home / '.local/state/dpane-installation-records'
        snapshot = directory / installation_registry.MIME_BEFORE
        snapshot.write_bytes(b'partial')
        snapshot.chmod(0o600)
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.1')
        self.assertEqual(snapshot.read_bytes(), b'partial')
        self.assertFalse((directory / 'operation.pending').exists())

    def test_formal_entry_accepts_complete_planned_mime_journal_only(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('mime_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        config = Path(self.tmp.name) / 'xdg-config'
        config.mkdir(mode=0o700)
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), HOME='/unused', PYTHONPATH='')
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        def launch():
            return subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                  env=env, capture_output=True, text=True, timeout=10)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'ENABLED', True), \
                patch.object(mime_recovery, 'APPLY_ENABLED', True), \
                patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            mime_recovery.begin(planned=planned)
            self.assertEqual(launch().returncode, 3)
            mime_recovery.apply_planned()
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            snapshot = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_APPLIED
            snapshot.write_bytes(b'corrupted')
            self.assertEqual(launch().returncode, 3)
            self.assertEqual(target.read_bytes(), planned)

    def test_formal_entry_rejects_unsupported_mime_reference_format(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('old_mime_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'old-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        validator = formal_entry / 'installation_operation.py'
        source = validator.read_text()
        self.assertIn('not in (1, 2, 3, 4, 5, 6, 7)', source)
        validator.write_text(source.replace('not in (1, 2, 3, 4, 5, 6, 7)', 'not in (1,)'))
        config = Path(self.tmp.name) / 'xdg-config'
        config.mkdir(mode=0o700)
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), HOME='/unused', PYTHONPATH='')
        installation_install.FormalInstaller(self.payload, formal_entry).install('1.0')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'ENABLED', True), \
                patch.object(mime_recovery, 'APPLY_ENABLED', True), \
                patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('MIME', result.stderr)
            self.assertEqual(target.read_bytes(), planned)

    def test_initial_config_directory_is_pinned_across_xdg_changes_and_update(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        first = self.home / 'first config'
        later = self.home / 'later config'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(first)}, clear=False):
            installer.install('1.0')
        with installation_registry.acquire(shared=True) as handle:
            installed = json.loads(handle.read('operation.committed')[0])
        self.assertEqual(installed['config_directory'], str(first / 'dpane'))
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        with patch.dict(os.environ, {'HOME': str(self.home / 'other-home'),
                                     'XDG_CONFIG_HOME': str(later),
                                     'XDG_STATE_HOME': str(self.home / 'other-state')}, clear=False):
            self._update_candidate(installer, '1.1')
        with installation_registry.acquire(shared=True) as handle:
            updated = json.loads(handle.read('operation.committed')[0])
        self.assertEqual(updated['config_directory'], str(first / 'dpane'))
        self.assertFalse(later.exists())

    def test_existing_target_is_preserved_and_not_adopted(self):
        target = self.home / '.local/lib/dpane'
        target.mkdir(parents=True, mode=0o700)
        (target / 'entry').write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        self.assertEqual((target / 'entry').read_text(), 'foreign')

    def test_update_retains_old_version_and_fixed_entry(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        entry = self.home / '.local/lib/dpane/entry/dpane-entry'
        before = entry.read_bytes()
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        self._update_candidate(installer, '1.1')
        parent = self.home / '.local/lib/dpane'
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.1')
        self.assertTrue((parent / 'runtime/versions/1.0/dpane').is_file())
        self.assertEqual(entry.read_bytes(), before)
        with installation_registry.acquire(shared=True) as handle:
            record = handle.read('operation.committed')[0]
        self.assertIn(b'"operation":"update"', record)
        self.assertIn(b'"1.0"', record)

    def test_explicit_prune_removes_only_recorded_retained_version(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        self._update_candidate(installer, '1.1')
        installer.prune('1.0')
        parent = self.home / '.local/lib/dpane'
        self.assertFalse((parent / 'runtime/versions/1.0').exists())
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.1')
        with installation_registry.acquire(shared=True) as handle:
            self.assertIn(b'"operation":"prune"', handle.read('operation.committed')[0])

    def test_unstarted_update_can_only_be_explicitly_cancelled(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        installer.cancel_unstarted_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_update_preserves_dangling_settings_directory_and_records(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        config = self.home / '.config'
        config.mkdir(mode=0o700)
        settings = config / 'dpane'
        settings.symlink_to('missing-settings')
        self._candidate('1.1')
        runtime = self.home / '.local/lib/dpane/runtime'
        with installation_registry.acquire(shared=True) as handle:
            before = {name: handle.read(name) for name in handle.names()}
        with self.assertRaises(installation_install.InstallationError) as stopped:
            installer.update('1.1')
        self.assertIn(str(settings), str(stopped.exception))
        self.assertEqual(os.readlink(settings), 'missing-settings')
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.0')
        self.assertEqual(set(os.listdir(runtime / 'versions')), {'1.0'})
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, before)

    def test_partial_update_copy_failure_is_preserved_not_silently_cancelled(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._candidate('1.1')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        runtime = self.home / '.local/lib/dpane/runtime'
        def partial_copy(_source, parent_fd, target):
            os.mkdir(target, 0o700, dir_fd=parent_fd)
            stage_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
            try:
                fd = os.open('partial', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=stage_fd)
                try:
                    os.write(fd, b'partial')
                finally:
                    os.close(fd)
            finally:
                os.close(stage_fd)
            raise OSError(errno.EIO, 'injected copy failure')
        with patch.object(installation_install, '_copy_tree', side_effect=partial_copy):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.update('1.1')
        stage = runtime / 'versions/1.1.staging'
        self.assertIn('injected copy failure', str(stopped.exception))
        self.assertIn(str(self.payload), str(stopped.exception))
        self.assertIn(str(stage), str(stopped.exception))
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
            self.assertEqual(set(records), {installation_registry.COMMITTED, installation_registry.PENDING})
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('partial_update_inspection', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        result = admin.inspect()
        self.assertFalse(result['authorizes_recovery'])
        self.assertEqual(result['management']['committed_state'], 'unfinished-or-recovery-evidence')
        retained = result['management']['targets']['retained']
        self.assertEqual(retained['status'], 'unknown-or-mismatch')
        self.assertEqual(retained['target'], str(runtime / 'versions'))
        with self.assertRaises(installation_install.InstallationError):
            installer.cancel_unstarted_update()
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.1')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        self.assertEqual((stage / 'partial').read_bytes(), b'partial')
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.0')
        self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_cancel_unstarted_update_preserves_dangling_version_or_stage_link(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        for name in ('1.1', '1.1.staging'):
            with self.subTest(name=name):
                item = versions / name
                item.symlink_to('missing-target')
                with self.assertRaises(installation_install.InstallationError) as stopped:
                    installer.cancel_unstarted_update()
                self.assertIn(str(item), str(stopped.exception))
                self.assertEqual(os.readlink(item), 'missing-target')
                with installation_registry.acquire(shared=True) as handle:
                    self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
                item.unlink()

    def test_cancel_unstarted_update_stops_when_stage_lookup_fails(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        stage = self.home / '.local/lib/dpane/runtime/versions/1.1.staging'
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        original = os.stat
        def fail_stage(path, *args, **kwargs):
            if os.fspath(path) == stage.name and kwargs.get('dir_fd') is not None:
                raise OSError(errno.EIO, 'injected lookup failure')
            return original(path, *args, **kwargs)
        with patch.object(installation_install.os, 'stat', side_effect=fail_stage):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.cancel_unstarted_update()
        self.assertIn(str(stage), str(stopped.exception))
        self.assertIn('injected lookup failure', str(stopped.exception))
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        installer.cancel_unstarted_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.COMMITTED})

    def test_cancel_unstarted_update_rechecks_installed_runtime(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        active = self.home / '.local/lib/dpane/runtime/versions/1.0/dpane'
        before = active.read_bytes()
        active.write_bytes(b'changed')
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        with self.assertRaises(installation_install.InstallationError):
            installer.cancel_unstarted_update()
        self.assertEqual(active.read_bytes(), b'changed')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        active.write_bytes(before)
        installer.cancel_unstarted_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {installation_registry.COMMITTED})

    def test_cancel_unstarted_update_preserves_record_when_versions_parent_changes(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        saved = Path(self.tmp.name) / 'saved-versions'
        original = installer._uninstall_preflight
        def replace_parent(*args, **kwargs):
            original(*args, **kwargs)
            versions.rename(saved)
            versions.mkdir(mode=0o700)
            (versions / 'unknown').write_text('keep')
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        with patch.object(installer, '_uninstall_preflight', side_effect=replace_parent):
            with self.assertRaises(installation_install.InstallationError):
                installer.cancel_unstarted_update()
        self.assertEqual((versions / 'unknown').read_text(), 'keep')
        self.assertTrue((saved / '1.0/dpane').exists())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)

    def test_cancel_unstarted_update_rechecks_for_late_stage(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        stage = self.home / '.local/lib/dpane/runtime/versions/1.1.staging'
        original = installer._uninstall_preflight
        def add_stage(*args, **kwargs):
            original(*args, **kwargs)
            stage.symlink_to('missing-target')
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        with patch.object(installer, '_uninstall_preflight', side_effect=add_stage):
            with self.assertRaises(installation_install.InstallationError):
                installer.cancel_unstarted_update()
        self.assertEqual(os.readlink(stage), 'missing-target')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)

    def test_staged_update_process_exit_can_be_cancelled_and_retried(self):
        config_env = patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / '.config')})
        config_env.start()
        self.addCleanup(config_env.stop)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(mode=0o700, parents=True)
        settings.parent.chmod(0o700)
        (settings / 'bookmarks.json').write_text('{"version":1,"bookmarks":[]}')
        (settings / 'bookmarks.json').chmod(0o600)
        (settings / 'settings.json').write_text('{"startupPaneCount":3}')
        (settings / 'settings.json').chmod(0o600)
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        self._candidate('1.1')
        child = os.fork()
        if child == 0:
            create = installation_registry.RegistryHandle.create
            def exit_after_stage(handle, name, data):
                create(handle, name, data)
                if name == installation_registry.UPDATE_STAGED:
                    os._exit(73)
            with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_stage):
                installer.update('1.1')
            os._exit(74)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        runtime = self.home / '.local/lib/dpane/runtime'
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.0')
        stage = runtime / 'versions/1.1.staging'
        saved = Path(self.tmp.name) / 'saved-stage'
        stage.rename(saved)
        shutil.copytree(self.payload, stage)
        with self.assertRaises(installation_install.InstallationError):
            installer.cancel_unstarted_update()
        self.assertTrue(stage.exists())
        shutil.rmtree(stage)
        saved.rename(stage)
        unknown = stage / 'unknown'
        unknown.write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            installer.cancel_unstarted_update()
        self.assertEqual(unknown.read_text(), 'foreign')
        unknown.unlink()
        root = Path(self.tmp.name)
        shutil.copytree(self.payload, root / 'runtime')
        admin = self._independent_admin()
        env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE='1')
        for args in (['cancel-unstarted-update'], ['update', '--version', '1.1']):
            result = subprocess.run([str(admin / 'dpane-admin'), *args], cwd=self.home, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.1')
        self.assertEqual((settings / 'bookmarks.json').read_text(), '{"version":1,"bookmarks":[]}')
        self.assertEqual((settings / 'settings.json').read_text(), '{"startupPaneCount":3}')

    def test_staged_update_read_failure_preserves_and_cancels_after_recovery(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._candidate('1.1')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        create = installation_registry.RegistryHandle.create
        def stop_after_stage(handle, name, data):
            create(handle, name, data)
            if name == installation_registry.UPDATE_STAGED:
                raise OSError(errno.EIO, 'injected after stage record')
        with patch.object(installation_registry.RegistryHandle, 'create', new=stop_after_stage):
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
        stage = self.home / '.local/lib/dpane/runtime/versions/1.1.staging'
        stage_info = stage.stat()
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
            self.assertIn(installation_registry.UPDATE_STAGED, records)
        manifest = installation_launch._manifest
        def read_failure(fd, *args, **kwargs):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (stage_info.st_dev, stage_info.st_ino):
                raise OSError(errno.EIO, 'injected stage read failure')
            return manifest(fd, *args, **kwargs)
        with patch.object(installation_launch, '_manifest', side_effect=read_failure):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.cancel_unstarted_update()
        self.assertIn('injected stage read failure', str(stopped.exception))
        self.assertIn(str(stage), str(stopped.exception))
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        self.assertEqual((stage / 'dpane').read_bytes(), (self.payload / 'dpane').read_bytes())
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        installer.cancel_unstarted_update()
        self.assertFalse(stage.exists())
        installer.update('1.1')
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
        self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_published_update_can_be_explicitly_committed_after_interruption(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        with patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
        with installation_registry.acquire(shared=True) as handle:
            records = {name: handle.read(name) for name in handle.names()}
        with patch.object(installation_launch, 'validate_install_candidate',
                          side_effect=OSError(errno.EIO, 'injected read failure')):
            with self.assertRaisesRegex(installation_install.InstallationError, 'injected read failure'):
                installer.resume_published_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, records)
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        installer.resume_published_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['contract']['version'], '1.1')
        self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_update_candidate_read_failure_before_mutation_preserves_and_retries(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        self._candidate('1.1')
        runtime = self.home / '.local/lib/dpane/runtime'
        with installation_registry.acquire(shared=True) as handle:
            before = {name: handle.read(name) for name in handle.names()}
        with patch.object(installation_install, '_read_candidate_requirements',
                          side_effect=OSError(errno.EIO, 'injected candidate read failure')):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.update('1.1')
        self.assertIn('injected candidate read failure', str(stopped.exception))
        self.assertIn(str(self.payload / 'candidate-requirements.json'), str(stopped.exception))
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, before)
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.0')
        self.assertEqual(set(os.listdir(runtime / 'versions')), {'1.0'})
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        installer.update('1.1')
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.1')
        self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_candidate_entry_read_failure_identifies_source(self):
        original = installation_launch._manifest
        calls = 0
        def manifest(fd, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.EIO, 'injected entry read failure')
            return original(fd, **kwargs)
        with patch.object(installation_launch, '_manifest', side_effect=manifest):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installation_install._candidate_snapshot(self.payload, self.entry, '1.0')
        self.assertIn(str(self.entry), str(stopped.exception))
        self.assertIn('injected entry read failure', str(stopped.exception))

    def test_uninstall_preflight_read_failure_preserves_and_retries(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(parents=True, exist_ok=True)
        (settings / 'keep').write_text('user data')
        runtime = self.home / '.local/lib/dpane/runtime'
        with installation_registry.acquire(shared=True) as handle:
            before = {name: handle.read(name) for name in handle.names()}
        with patch.object(installation_launch, 'validate_install_candidate',
                          side_effect=OSError(errno.EIO, 'injected installed read failure')):
            with self.assertRaises(installation_install.InstallationError) as stopped:
                installer.uninstall()
        self.assertIn(str(runtime), str(stopped.exception))
        self.assertIn('injected installed read failure', str(stopped.exception))
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual({name: handle.read(name) for name in handle.names()}, before)
        self.assertEqual(os.readlink(runtime / 'current'), 'versions/1.0')
        self.assertEqual((settings / 'keep').read_text(), 'user data')
        self.assertEqual(installer.uninstall(), 'no-candidate')
        self.assertFalse(runtime.exists())
        self.assertEqual((settings / 'keep').read_text(), 'user data')

    def test_published_update_process_exit_resumes_with_independent_admin(self):
        config_env = patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.home / '.config')})
        config_env.start()
        self.addCleanup(config_env.stop)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        settings = self.home / '.config/dpane'
        settings.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings.parent.chmod(0o700)
        (settings / 'bookmarks.json').write_text('{"version":1,"bookmarks":[]}')
        (settings / 'bookmarks.json').chmod(0o600)
        (settings / 'settings.json').write_text('{"startupPaneCount":3}')
        (settings / 'settings.json').chmod(0o600)
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        self._candidate('1.1')
        child = os.fork()
        if child == 0:
            with patch.object(installation_registry.RegistryHandle, 'commit_staged',
                              side_effect=lambda *args: os._exit(73)):
                installer.update('1.1')
            os._exit(74)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
        admin = self._independent_admin()
        result = subprocess.run([str(admin / 'dpane-admin'), 'resume-published-update'], cwd=self.home,
                                env=dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE='1'),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((settings / 'bookmarks.json').read_text(), '{"version":1,"bookmarks":[]}')
        self.assertEqual((settings / 'settings.json').read_text(), '{"startupPaneCount":3}')
        with installation_registry.acquire(shared=True) as handle:
            record = json.loads(handle.read('operation.committed')[0])
            self.assertEqual(record['contract']['version'], '1.1')
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_update_rejects_missing_or_unknown_retained_version(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        self._update_candidate(installer, '1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        (versions / '1.0').rename(versions / 'foreign')
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.2')

    def test_interrupted_prune_preserves_pending_and_blocks_next_update(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        self._update_candidate(installer, '1.1')
        with patch.object(installer, '_remove_version', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.2')
        installer.resume_unstarted_prune()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_partially_deleted_prune_is_preserved_on_resume(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        (self.payload / 'extra').write_text('retained file')
        (self.payload / 'extra').chmod(0o600)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        def interrupt(*args):
            (old / 'extra').unlink()
            raise OSError('interrupted after deletion')
        with patch.object(installer, '_remove_version', side_effect=interrupt):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        before = sorted(p.name for p in old.iterdir())
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()
        self.assertEqual(sorted(p.name for p in old.iterdir()), before)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_prune_preserves_unknown_file_inserted_after_inventory(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        import installation_launch
        original_manifest = installation_launch._manifest
        original_remove = installer._remove_version
        def intercept(*args):
            def inject(fd):
                result = original_manifest(fd)
                (old / 'foreign').write_text('unowned')
                return result
            with patch.object(installation_launch, '_manifest', side_effect=inject):
                return original_remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercept):
            try:
                installer.prune('1.0')
            except installation_install.InstallationError:
                pass
        self.assertEqual((old / 'foreign').read_text(), 'unowned')

    def test_prune_rejects_changes_after_preflight_and_keeps_pending(self):
        import installation_launch
        for change in ('contents', 'same_contents', 'symlink', 'unknown'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                # Give each subcase a fresh account and registry.
                home = Path(temp) / 'home'
                home.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    self._candidate('1.0')
                    installer = installation_install.FormalInstaller(self.payload, self.entry)
                    installer.install('1.0')
                    self._update_candidate(installer, '1.1')
                    old = home / '.local/lib/dpane/runtime/versions/1.0'
                    original = installation_launch._manifest
                    remove = installer._remove_version
                    def intercepted(*args):
                        def manifest(fd):
                            result = original(fd)
                            target = old / 'dpane'
                            if change == 'contents':
                                target.write_text('changed')
                            elif change == 'same_contents':
                                data = target.read_bytes()
                                replacement = old / 'replacement'
                                replacement.write_bytes(data)
                                replacement.chmod(0o700)
                                os.replace(replacement, target)
                            elif change == 'symlink':
                                target.unlink()
                                target.symlink_to('/nonexistent')
                            else:
                                (old / 'foreign').write_text('foreign')
                            return result
                        with patch.object(installation_launch, '_manifest', side_effect=manifest):
                            return remove(*args)
                    with patch.object(installer, '_remove_version', side_effect=intercepted):
                        with self.assertRaises(installation_install.InstallationError):
                            installer.prune('1.0')
                    self.assertEqual(os.readlink(old.parent.parent / 'current'), 'versions/1.1')
                    with installation_registry.acquire(shared=True) as handle:
                        self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
                    if change == 'unknown':
                        self.assertEqual((old / 'foreign').read_text(), 'foreign')
                    else:
                        self.assertTrue((old / 'dpane').exists() or (old / 'dpane').is_symlink())

    def test_prune_preflight_unknown_and_record_mismatch_preserve_target(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        (old / 'foreign').write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertEqual((old / 'foreign').read_text(), 'foreign')
        (old / 'foreign').unlink()
        (old / 'dpane').write_text('modified')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertEqual((old / 'dpane').read_text(), 'modified')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_prune_sync_failure_and_commit_failure_keep_pending(self):
        for failure in ('sync', 'commit'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / 'home'
                home.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    self._candidate('1.0')
                    installer = installation_install.FormalInstaller(self.payload, self.entry)
                    installer.install('1.0')
                    self._update_candidate(installer, '1.1')
                    if failure == 'sync':
                        original = installer._remove_version
                        def fail_sync(*args):
                            with patch.object(installation_install.os, 'fsync', side_effect=OSError('sync')):
                                return original(*args)
                        context = patch.object(installer, '_remove_version', side_effect=fail_sync)
                    else:
                        context = patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('commit'))
                    with context, self.assertRaises(installation_install.InstallationError):
                        installer.prune('1.0')
                    with installation_registry.acquire(shared=True) as handle:
                        self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
                    self.assertEqual(os.readlink(home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
                    with self.assertRaises(installation_install.InstallationError):
                        installer.resume_unstarted_prune()

    def test_prune_rejects_lock_competition_and_corrupt_record(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        with installation_registry.acquire(shared=True):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        registry = self.home / '.local/state/dpane-installation-records'
        records = list(registry.rglob('operation.committed'))
        self.assertEqual(len(records), 1)
        records[0].write_bytes(b'{broken')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertTrue((old / 'dpane').exists())

    def test_prune_rejects_parent_replacement_after_inventory(self):
        import installation_launch
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        original_manifest = installation_launch._manifest
        remove = installer._remove_version
        def intercepted(*args):
            def inject(fd):
                result = original_manifest(fd)
                versions.rename(versions.with_name('versions.saved'))
                versions.mkdir(mode=0o700)
                return result
            with patch.object(installation_launch, '_manifest', side_effect=inject):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertTrue((versions.with_name('versions.saved') / '1.0/dpane').exists())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_prune_final_check_to_unlink_race_is_not_prevented(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_unlink = os.unlink
        remove = installer._remove_version
        replaced = []
        def intercepted(*args):
            def unlink(name, *a, **kw):
                if name == 'dpane' and not replaced:
                    target = old / 'dpane'
                    original_unlink(target)
                    target.write_text('replacement after final check')
                    replaced.append(True)
                return original_unlink(name, *a, **kw)
            with patch.object(installation_install.os, 'unlink', side_effect=unlink):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            installer.prune('1.0')
        self.assertEqual(replaced, [True])
        self.assertFalse(old.exists())

    def test_prune_commit_sync_failure_leaves_explicit_cleanup_state(self):
        import hashlib
        import json
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        old_version = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_replace, original_fsync = os.replace, os.fsync
        published = []
        def replace(src, dst, *args, **kwargs):
            result = original_replace(src, dst, *args, **kwargs)
            if src == 'operation.transition' and dst == 'operation.committed':
                published.append(True)
            return result
        def fsync(fd):
            if published:
                raise OSError('commit directory sync failed')
            return original_fsync(fd)
        with patch.object(os, 'replace', side_effect=replace), patch.object(os, 'fsync', side_effect=fsync):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
            self.assertTrue((registry / 'operation.pending').exists())
            new_record = json.loads((registry / 'operation.committed').read_bytes())
            self.assertEqual(new_record['previous']['sha256'], hashlib.sha256(old_record).hexdigest())
            self.assertNotEqual((registry / 'operation.committed').read_bytes(), old_record)
            self.assertFalse(old_version.exists())
        self.assertEqual(published, [True])
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
        installer.finalize_committed_cleanup()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
            self.assertIn(b'"operation":"prune"', handle.read('operation.committed')[0])

    def test_prune_transition_sync_failure_preserves_unknown_transition(self):
        """A separately synced T is never mistaken for a completed commit.

        This is the pre-publication counterpart to the post-publication
        cleanup test above.  The next administrator must see P + old C + T
        and stop.  The already-completed runtime deletion is not reversed,
        and no operation record is removed.
        """
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        old_version = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_fsync = os.fsync

        def fail_transition_directory_sync(fd):
            if ((registry / 'operation.transition').exists()
                    and (registry / 'operation.committed').read_bytes() == old_record):
                raise OSError('transition directory sync failed')
            return original_fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_transition_directory_sync):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertFalse(old_version.exists())
        self.assertEqual((registry / 'operation.committed').read_bytes(), old_record)
        self.assertTrue((registry / 'operation.pending').is_file())
        self.assertTrue((registry / 'operation.transition').is_file())
        with self.assertRaises(installation_install.InstallationError):
            installer.finalize_committed_cleanup()
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.2')

    def test_prune_process_exit_with_transition_preserves_stop_state(self):
        """An abrupt process exit before T is published leaves P/C/T intact."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_transition_write(fd):
                if ((registry / 'operation.transition').exists()
                        and (registry / 'operation.committed').read_bytes() == old_record):
                    os._exit(91)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_transition_write):
                installer.prune('1.0')
            os._exit(92)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 91)
        self.assertEqual((registry / 'operation.committed').read_bytes(), old_record)
        self.assertTrue((registry / 'operation.pending').is_file())
        self.assertTrue((registry / 'operation.transition').is_file())
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()

    def test_prune_process_exit_after_publish_allows_only_cleanup(self):
        """After T->C, an abrupt exit leaves the recognisable P+C state."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_publish(fd):
                if ((registry / 'operation.pending').exists()
                        and (registry / 'operation.committed').read_bytes() != old_record):
                    os._exit(93)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_publish):
                installer.prune('1.0')
            os._exit(94)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 93)
        self.assertEqual((registry / 'operation.pending').read_bytes(),
                         (registry / 'operation.committed').read_bytes())
        with self.assertRaises(installation_install.InstallationError):
            self._update_candidate(installer, '1.2')
        installer.finalize_committed_cleanup()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_prune_process_exit_after_pending_removal_keeps_committed_state(self):
        """An exit after unlink(P) does not turn C back into an incomplete operation."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_pending_removal(fd):
                if (not (registry / 'operation.pending').exists()
                        and (registry / 'operation.committed').read_bytes() != old_record):
                    os._exit(95)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_pending_removal):
                installer.prune('1.0')
            os._exit(96)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 95)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        self._update_candidate(installer, '1.2')

    def test_formal_entry_accepts_only_identical_post_commit_pending(self):
        """A fixed entry may run during visible, already-published cleanup.

        This exercises the installed entry in a subprocess.  A normal pending
        operation remains covered by ``test_formal_entry_refuses_pending``;
        here the pending record is deliberately left behind only after the
        replacement record has been published.
        """
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('formal_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        source = paths.read_text()
        source += ("\nfrom types import SimpleNamespace\n"
                   f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                   "_real_stat, _real_fstat = os.stat, os.fstat\n"
                   "_mapped_uid = _real_stat('/').st_uid\n"
                   "def _normalize(info):\n"
                   "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                   "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                   "    return info\n"
                   "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                   "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        paths.write_text(source)
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        self._update_candidate(installer, '1.1')
        real_unlink = os.unlink
        def leave_cleanup_pending(name, *args, **kwargs):
            if name == installation_registry.PENDING:
                raise OSError('leave post-commit cleanup pending')
            return real_unlink(name, *args, **kwargs)
        with patch.object(os, 'unlink', side_effect=leave_cleanup_pending):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
            self.assertEqual(handle.read('operation.committed')[0], handle.read('operation.pending')[0])

        # The copied entry retains the test-only account mapping that was
        # included in its recorded source before installation.
        result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        installer.finalize_committed_cleanup()

    def test_nested_prune_and_unlink_failure(self):
        nested = self.payload / 'sub'
        nested.mkdir(mode=0o700)
        (nested / 'child').write_text('owned')
        (nested / 'child').chmod(0o600)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original = os.unlink
        remove = installer._remove_version
        def intercepted(*args):
            def unlink(name, *a, **kw):
                if name == 'child':
                    raise OSError('unlink failed')
                return original(name, *a, **kw)
            with patch.object(os, 'unlink', side_effect=unlink):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertEqual((old / 'sub/child').read_text(), 'owned')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_nested_prune_and_resume_unknown_are_safe(self):
        sub = self.payload / 'sub'
        sub.mkdir(mode=0o700)
        (sub / 'child').write_text('owned')
        (sub / 'child').chmod(0o600)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        self._update_candidate(installer, '1.1')
        with patch.object(installer, '_remove_version', side_effect=OSError('before removal')):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        (old / 'sub/foreign').write_text('unowned')
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()
        self.assertEqual((old / 'sub/foreign').read_text(), 'unowned')
        (old / 'sub/foreign').unlink()
        installer.resume_unstarted_prune()
        self.assertFalse(old.exists())

    def test_formal_entry_refuses_pending_before_starting_runtime(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('formal_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                self._update_candidate(installer, '1.1')
        paths = self.home / '.local/lib/dpane/entry/installation_paths.py'
        source = paths.read_text()
        source += ("\nfrom types import SimpleNamespace\n"
                   f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                   "_real_stat, _real_fstat = os.stat, os.fstat\n"
                   "_mapped_uid = _real_stat('/').st_uid\n"
                   "def _normalize(info):\n"
                   "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                   "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                   "    return info\n"
                   "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                   "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        paths.write_text(source)
        result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 3)
        self.assertIn('未完了', result.stderr)


if __name__ == '__main__':
    unittest.main()
