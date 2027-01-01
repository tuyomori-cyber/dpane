"""Q5 isolated management entry checks with real GIO."""
import json
import importlib.util
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

import installation_install as installation
import installation_paths as paths
import installation_registry as registry
import mime_recovery
import tests.test_formal_installation as formal_tests
from dpane_rebind import (rebind_access as access, rebind_manager as manager, rebind_journal as journal,
                          rebind_state as state)


class ManagerTests(unittest.TestCase):
    setUp = formal_tests.FormalInstallationTests.setUp
    _candidate = formal_tests.FormalInstallationTests._candidate
    _independent_admin = formal_tests.FormalInstallationTests._independent_admin

    def legacy_admin(self, current):
        root = Path(__file__).resolve().parents[1]
        admin = Path(self.tmp.name) / 'legacy-admin'
        shutil.copytree(current, admin)
        try:
            for item in admin.iterdir():
                if item.is_dir() or item.name == 'rebind_entry_template.py':
                    continue
                source = 'packaging/release/admin.py' if item.name == 'dpane-admin' else item.name
                item.write_bytes(subprocess.check_output(['git', 'show', '38b2ac5:' + source],
                                                        cwd=root, stderr=subprocess.DEVNULL))
        except (OSError, subprocess.CalledProcessError):
            self.skipTest('旧管理CLIの基準コミットを参照できません')
        path = admin / 'installation_paths.py'
        path.write_text(path.read_text() + '\nfrom types import SimpleNamespace\n'
                        + f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
                        + "_real_stat, _real_fstat = os.stat, os.fstat\n"
                        + "_mapped_uid = _real_stat('/').st_uid\n"
                        + "def _normalize(info):\n"
                        + "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                        + "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                        + "    return info\n"
                        + "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                        + "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        return admin / 'dpane-admin'

    def assert_legacy_refuses(self, command, env, config):
        area = self.home / '.local/state' / registry.REGISTRY
        before = {p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}
        settings = config.read_bytes() if config.exists() else None
        for arguments in (['register-candidate'], ['uninstall'], ['set-default-file-manager'],
                          ['restore-default-file-manager'], ['restore-candidate-registration'],
                          ['update', '--version', '9.9'], ['prune', '--version', '1.0']):
            with self.subTest(legacy=arguments):
                result = subprocess.run([str(command), *arguments], env=env, cwd=self.home,
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual({p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}, before)
                self.assertEqual(config.read_bytes() if config.exists() else None, settings)

    def test_old_fixed_entry_is_refused_before_registration(self):
        config, data = self.home / '.config', self.home / 'data'
        config.mkdir(mode=0o700)
        data.mkdir(mode=0o700)
        (data / 'applications').mkdir(mode=0o700)
        with patch.dict(os.environ, {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(config),
                                     'XDG_DATA_HOME': str(data)}):
            installer = installation.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            area = self.home / '.local/state' / registry.REGISTRY
            before = {p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}
            with self.assertRaisesRegex(manager.ManagerError, '起動入口が新形式に対応していません'):
                manager.perform('register', installer)
            self.assertEqual({p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}, before)
            self.assertFalse((config / 'mimeapps.list').exists())
            with registry.acquire(mime_recovery=True, menu_recovery=True) as h:
                h.create(registry.MIME_BEFORE, b'legacy')
            snapshot = {p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}
            with self.assertRaisesRegex(manager.ManagerError, '旧形式または未対応'):
                manager.is_new()
            self.assertEqual({p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}, snapshot)

    def test_real_gio_management_entry_register_select_update_prune_restore_retire(self):
        config, data = self.home / '.config', self.home / 'data'
        sysconfig, sysdata, cache = self.home / 'system-config', self.home / 'system-data', self.home / 'cache'
        for directory in (config, data, sysconfig, sysdata, cache, data / 'applications', sysdata / 'applications'):
            directory.mkdir(mode=0o700)
        (sysdata / 'applications/other.desktop').write_text(
            '[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        env = {'HOME': str(self.home), 'XDG_CONFIG_HOME': str(config), 'XDG_CONFIG_DIRS': str(sysconfig),
               'XDG_DATA_HOME': str(data), 'XDG_DATA_DIRS': str(sysdata), 'XDG_CACHE_HOME': str(cache),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
        with patch.dict(os.environ, env):
            subprocess.run(['/usr/bin/update-desktop-database', str(sysdata / 'applications')], check=True)
            builder_spec = importlib.util.spec_from_file_location('q5_builder',
                Path(__file__).parents[1] / 'packaging/release/build_payload.py')
            builder = importlib.util.module_from_spec(builder_spec)
            builder_spec.loader.exec_module(builder)
            shutil.rmtree(self.entry)
            builder.build_entry_candidate(self.entry, None, formal=True)
            installer = installation.FormalInstaller(self.payload, self.entry)
            installer.install_basic('1.0')
            current = self._independent_admin()
            (current / 'installation_paths.py').write_bytes(
                (Path(__file__).parents[1] / 'src/installation_paths.py').read_bytes())
            command = current / 'dpane-admin'
            script = command.read_text()
            setup = ("import installation_paths, os\nfrom types import SimpleNamespace\n"
                     + f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                     + "real_stat, real_fstat = os.stat, os.fstat\n"
                     + "mapped_uid = real_stat('/').st_uid\n"
                     + "def normalize(info):\n"
                     + "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                     + "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                     + "    return info\n"
                     + "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                     + "os.fstat = lambda fd: normalize(real_fstat(fd))\n")
            command.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
            registered = subprocess.run([str(current / 'dpane-admin'), 'register-candidate'],
                                        cwd=self.home, env=os.environ.copy(), capture_output=True, text=True,
                                        timeout=120)
            self.assertEqual(registered.returncode, 0, registered.stderr)
            original = paths.release_layout().parent
            missing = original.with_name(original.name + '.temporarily-missing')
            original.rename(missing)
            try:
                inspected = subprocess.run([str(current / 'dpane-admin'), 'inspect'], cwd=self.home,
                                           env=os.environ.copy(), capture_output=True, text=True, timeout=30)
                self.assertEqual(inspected.returncode, 0, inspected.stderr)
                info = json.loads(inspected.stdout)['management']
                self.assertIn(registry.REBIND_REGISTRATION, info['rebind_records'])
                self.assertIn('value', info['rebind_records'][registry.REBIND_REGISTRATION])
                self.assertEqual(info['targets']['entry']['status'], 'unknown-or-mismatch')
            finally:
                missing.rename(original)
            legacy = self.legacy_admin(current)
            self.assert_legacy_refuses(legacy, os.environ.copy(), config / 'mimeapps.list')
            legacy_entry = legacy.parent / 'dpane-entry'
            legacy_entry.write_bytes(subprocess.check_output(['git', 'show',
                '38b2ac5:packaging/release/formal_entry.py'], cwd=Path(__file__).parents[1]))
            legacy_entry.chmod(0o700)
            area = self.home / '.local/state' / registry.REGISTRY
            snapshot = {p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}
            old_launch = subprocess.run([str(legacy_entry)], cwd=self.home, env=os.environ.copy(),
                                        capture_output=True, text=True, timeout=30)
            self.assertNotEqual(old_launch.returncode, 0, old_launch.stdout)
            self.assertEqual({p.name: p.read_bytes() for p in area.iterdir() if p.is_file()}, snapshot)
            spec = importlib.util.spec_from_file_location('q5_formal_entry',
                Path(__file__).parents[1] / 'packaging/release/formal_entry.py')
            entry = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(entry)
            def running_gui(*args, **kwargs):
                with self.assertRaises(registry.RegistryError):
                    manager.perform('select', installer)
            with patch.object(entry.runpy, 'run_path', side_effect=running_gui), patch('sys.argv', ['dpane']):
                self.assertEqual(entry.main(), 0)
            with registry.acquire(mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
                h.create(registry.REBIND_JOURNAL, b'partial')
                partial = h.read(registry.REBIND_JOURNAL)
            with self.assertRaises(journal.RebindError):
                manager.perform('select', installer)
            with patch.object(entry.runpy, 'run_path') as launch, patch('sys.argv', ['dpane']), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(entry.main(), 3)
                launch.assert_not_called()
            with registry.acquire(mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
                self.assertEqual(h.read(registry.REBIND_JOURNAL), partial)
                h.remove_rebind(registry.REBIND_JOURNAL, partial)
            manager.perform('select', installer)
            target = config / 'mimeapps.list'
            selected = target.read_bytes()
            start = selected.index(b'inode/directory=')
            end = selected.index(b'\n', start)
            external = selected[:start] + b'inode/directory=other.desktop;' + selected[end:]
            self.assertNotEqual(external, selected)
            target.write_bytes(external)
            remove = registry.RegistryHandle.remove_rebind
            def interrupt_after_journal(handle, name, expected):
                remove(handle, name, expected)
                if name == registry.REBIND_JOURNAL:
                    raise RuntimeError('interrupted after J deletion')
            with patch.object(registry.RegistryHandle, 'remove_rebind', interrupt_after_journal):
                with self.assertRaisesRegex(RuntimeError, 'interrupted after J deletion'):
                    manager.perform('restore', installer)
            manager.perform('restore', installer)
            self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
            manager.perform('select', installer)
            self._candidate('1.1')
            (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# 1.1\n')
            selected = target.read_bytes()
            conflicting = selected.replace(('inode/directory=' + mime_recovery.DESKTOP_ID + ';').encode(),
                                           b'inode/directory=unknown.desktop;', 1)
            self.assertNotEqual(conflicting, selected)
            target.write_bytes(conflicting)
            with self.assertRaises(state.StateError):
                manager.perform('update', installer, version='1.1')
            self.assertEqual(target.read_bytes(), conflicting)
            target.write_bytes(selected)
            shutil.copytree(self.payload, Path(self.tmp.name) / 'runtime')
            for arguments in (['update', '--version', '1.1'], ['prune', '--version', '1.0'],
                              ['restore-default-file-manager'], ['restore-candidate-registration']):
                result = subprocess.run([str(current / 'dpane-admin'), *arguments], cwd=self.home,
                                        env=os.environ.copy(), capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
            with registry.acquire(shared=True, mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
                result = access.read_stable(h, paths.release_layout())
                self.assertEqual(result['mime_recovery']['state'], 'none')
                self.assertEqual(result['contract']['version'], '1.1')
                self.assertFalse(h.mime_names())
                with self.assertRaises(registry.RegistryError):
                    h.create(registry.REBIND_FORMAT, b'not allowed')
                with self.assertRaises(journal.RebindError):
                    journal.RebindJournal(h)
            self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
            self.assert_legacy_refuses(legacy, os.environ.copy(), config / 'mimeapps.list')
            manager.perform('register', installer)
            manager.perform('select', installer)
            self.assertEqual(installer.uninstall(), 'candidate-restored')
            self.assertIn(b'inode/directory=other.desktop;', target.read_bytes())
