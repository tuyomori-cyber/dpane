"""Isolated formal MIME recovery lifecycle; never invokes GIO or user XDG."""
import json
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import installation_install
import installation_paths
import installation_registry
import mime_recovery


class MimeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home, self.config = root / 'home', root / 'config'
        self.home.mkdir(mode=0o700); self.config.mkdir(mode=0o700)
        payload, entry = root / 'payload', root / 'entry'
        payload.mkdir(mode=0o700); entry.mkdir(mode=0o700)
        (payload / 'dpane').write_text('#!/usr/bin/python3\n')
        (entry / 'dpane-entry').write_text('#!/usr/bin/python3\n')
        for path in (payload / 'dpane', entry / 'dpane-entry'):
            path.chmod(0o700)
        account = patch.object(installation_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start(); self.addCleanup(account.stop)
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info); values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_paths.os, 'stat',
                                  side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start(); stat_patch.start()
        self.addCleanup(fstat.stop); self.addCleanup(stat_patch.stop)
        installation_install.FormalInstaller(payload, entry).install('1.0')
        enabled = patch.object(mime_recovery, 'ENABLED', True)
        enabled.start(); self.addCleanup(enabled.stop)
        desktop = patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop')
        desktop.start(); self.addCleanup(desktop.stop)

    def test_target_snapshot_is_bound_and_recovery_preserves_unrelated_change(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\ntext/plain=editor.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=external.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                record = json.loads(handle.read('operation.committed')[0])
                self.assertEqual(record['operation'], 'mime-change')
                self.assertEqual(record['mime_recovery']['target_directory'], str(self.config))
                self.assertTrue(handle.mime_names())
            # The recovery code reads only the independent management CLI and
            # journal.  It must not need a surviving application or GUI tree.
            shutil.rmtree(self.home / '.local/lib/dpane/runtime')
            mime_recovery.restore()
        self.assertEqual(target.read_bytes(), before.replace(b'editor.desktop', b'external.desktop'))
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'mime-restore')

    def test_xfce_specific_source_refuses_before_any_journal_write(self):
        specific = self.config / 'xfce-mimeapps.list'
        specific.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); specific.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.begin()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())

    def test_candidate_is_disabled_before_opening_registry(self):
        with patch.object(mime_recovery, 'ENABLED', False), \
                patch.object(mime_recovery.registry, 'acquire') as acquire:
            for operation in (mime_recovery.begin, mime_recovery.capture_applied, mime_recovery.restore):
                with self.subTest(operation=operation.__name__), self.assertRaises(mime_recovery.MimeRecoveryError):
                    operation()
            acquire.assert_not_called()

    def test_unset_config_home_resolves_from_home_environment(self):
        with patch.dict(os.environ, {'HOME': str(self.config)}, clear=True):
            self.assertEqual(mime_recovery._target_directory(), str(self.config / '.config'))

    def test_user_change_to_target_is_not_overwritten(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            other = b'[Default Applications]\ninode/directory=other.desktop;\n'
            target.write_bytes(other)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), other)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_absent_original_is_restored_when_applied_file_is_unchanged(self):
        target = self.config / 'mimeapps.list'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            mime_recovery.restore()
            self.assertFalse(target.exists())

    def test_replaced_parent_is_not_modified_or_reported_restored(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            read = mime_recovery._read
            moved = self.config.with_name('old-config')
            def replace_parent(fd, name='mimeapps.list'):
                result = read(fd, name)
                if not moved.exists():
                    self.config.rename(moved)
                    self.config.mkdir(mode=0o700)
                    (self.config / 'mimeapps.list').write_bytes(b'foreign')
                return result
            with patch.object(mime_recovery, '_read', side_effect=replace_parent):
                with self.assertRaises((mime_recovery.MimeRecoveryError, installation_paths.InstallationPathError)):
                    mime_recovery.restore()
            self.assertEqual((moved / 'mimeapps.list').read_bytes(), applied)
            self.assertEqual((self.config / 'mimeapps.list').read_bytes(), b'foreign')

    def test_absent_original_with_later_unrelated_change_is_preserved(self):
        target = self.config / 'mimeapps.list'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            changed = target.read_bytes() + b'text/plain=editor.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), changed)

    def test_restore_interruption_keeps_pending_and_snapshots(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            with patch.object(mime_recovery.os, 'replace', side_effect=OSError('injected')):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertIn(installation_registry.PENDING, handle.names())
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_private_gio_change_and_recovery_reexpose_system_default(self):
        root = Path(self.tmp.name)
        data, system = root / 'data', root / 'system'
        apps = data / 'applications'
        apps.mkdir(parents=True); system.mkdir()
        for name in ('other', 'dpane'):
            (apps / f'{name}.desktop').write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        (system / 'mimeapps.list').write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(system),
                   XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        def gio(source):
            return subprocess.check_output(['dbus-run-session', '--', '/usr/bin/python3', '-c',
                                            'from gi.repository import Gio\n' + source], env=env, text=True).strip()
        query = 'a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(a.get_id() if a else "none")'
        self.assertEqual(gio(query), 'other.desktop')
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin()
            gio('a=Gio.DesktopAppInfo.new("dpane.desktop"); assert a; assert a.set_as_default_for_type("inode/directory")')
            self.assertEqual(gio(query), 'dpane.desktop')
            mime_recovery.capture_applied()
            mime_recovery.restore()
        self.assertFalse((self.config / 'mimeapps.list').exists())
        self.assertEqual(gio(query), 'other.desktop')

    def test_probe_later_system_default_change_can_defeat_effective_restoration(self):
        """Document why the disabled candidate must not claim full restoration."""
        root = Path(self.tmp.name)
        data, system = root / 'data', root / 'system'
        apps = data / 'applications'
        apps.mkdir(parents=True); system.mkdir()
        for name in ('other', 'later', 'dpane'):
            (apps / f'{name}.desktop').write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        system_file = system / 'mimeapps.list'
        system_file.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(system),
                   XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        def gio(source):
            return subprocess.check_output(['dbus-run-session', '--', '/usr/bin/python3', '-c',
                                            'from gi.repository import Gio\n' + source], env=env, text=True).strip()
        query = 'a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(a.get_id() if a else "none")'
        self.assertEqual(gio(query), 'other.desktop')
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin()
            gio('a=Gio.DesktopAppInfo.new("dpane.desktop"); assert a; assert a.set_as_default_for_type("inode/directory")')
            mime_recovery.capture_applied()
            system_file.write_text('[Default Applications]\ninode/directory=later.desktop;\n')
            self.assertEqual(mime_recovery.restore(), 'restore-target')
        self.assertEqual(gio(query), 'later.desktop')

    def test_copied_admin_restores_after_runtime_removed(self):
        root = Path(self.tmp.name)
        source = Path(__file__).resolve().parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('mime_test_builder', source)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        admin = root / 'admin'
        builder.build_admin_candidate(admin)
        # These edits affect only the disposable copied bundle.  Production
        # remains disabled and always resolves its account through NSS.
        paths = admin / 'installation_paths.py'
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
        recovery = admin / 'mime_recovery.py'
        source_text = recovery.read_text().replace('ENABLED = False', 'ENABLED = True')
        recovery.write_text(source_text.replace('io.github.tuyomori_cyber.Dpane.desktop', 'dpane.desktop'))
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config))
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        def run(command):
            return subprocess.run([str(admin / 'dpane-admin'), command], env=env,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(run('begin-default-file-manager-change').returncode, 0)
        target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
        self.assertEqual(run('capture-default-file-manager-change').returncode, 0)
        shutil.rmtree(self.home / '.local/lib/dpane/runtime')
        restored = run('restore-default-file-manager')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(target.read_bytes(), original)

    def test_capture_rejects_another_file_manager_and_keeps_prepare(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            changed = b'[Default Applications]\ninode/directory=other.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), changed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {installation_registry.MIME_BEFORE,
                                                        installation_registry.MIME_PREPARE})

    def test_capture_rejects_changed_other_associations(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'
                           b'[Added Associations]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            changed = (b'[Default Applications]\ninode/directory=dpane.desktop;\n'
                       b'[Added Associations]\ninode/directory=dpane.desktop;other.desktop;\n')
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), changed)

    def test_capture_interrupted_after_applied_snapshot_preserves_all_evidence(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            create = installation_registry.RegistryHandle.create
            def interrupt(handle, name, data):
                create(handle, name, data)
                if name == installation_registry.MIME_APPLIED:
                    raise OSError('injected after applied sync')
            with patch.object(installation_registry.RegistryHandle, 'create', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {installation_registry.MIME_BEFORE,
                                 installation_registry.MIME_PREPARE, installation_registry.MIME_APPLIED})
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_restore_refuses_when_xdg_environment_changes(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        other = Path(self.tmp.name) / 'other-config'
        other.mkdir(mode=0o700)
        decoy = other / 'mimeapps.list'
        decoy.write_bytes(b'unrelated'); decoy.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            mime_recovery.capture_applied()
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(other)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
        self.assertEqual(target.read_bytes(), b'[Default Applications]\ninode/directory=dpane.desktop;\n')
        self.assertEqual(decoy.read_bytes(), b'unrelated')

    def test_symbolic_link_target_is_rejected_without_changing_it(self):
        foreign = Path(self.tmp.name) / 'foreign'
        foreign.write_bytes(b'foreign')
        (self.config / 'mimeapps.list').symlink_to(foreign)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.begin()
        self.assertEqual(foreign.read_bytes(), b'foreign')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())

    def test_corrupted_applied_snapshot_stops_before_setting_change(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            snapshot = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_APPLIED
            snapshot.write_bytes(b'corrupt')
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), applied)
            self.assertEqual(snapshot.read_bytes(), b'corrupt')


if __name__ == '__main__':
    unittest.main()
