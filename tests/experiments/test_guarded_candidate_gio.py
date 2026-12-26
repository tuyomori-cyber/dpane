#!/usr/bin/env python3
"""Isolated GIO experiment, not an implementation of Dpane's recovery protocol."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


QUERY = ('from gi.repository import Gio; '
         'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
         'print(a.get_id() if a else "")')
DESKTOP = ('[Desktop Entry]\nType=Application\nName={name}\n'
           'Exec=/bin/true %U\nMimeType=inode/directory;\n')


class GuardedCandidateGio(unittest.TestCase):
    def test_hardlinked_candidate_can_be_hidden_before_guard_is_removed(self):
        """Ordering probe only: no journal, recovery, or race-safety claim."""
        with tempfile.TemporaryDirectory(prefix='dpane-candidate-hide-') as temporary:
            root = Path(temporary)
            for name in ('home', 'config', 'data', 'system-config', 'system-data', 'cache'):
                (root / name).mkdir(mode=0o700)
            apps = root / 'data/applications'
            system_apps = root / 'system-data/applications'
            apps.mkdir(mode=0o700)
            system_apps.mkdir(mode=0o700)
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(root / 'home'),
                   'XDG_CONFIG_HOME': str(root / 'config'),
                   'XDG_CONFIG_DIRS': str(root / 'system-config'),
                   'XDG_DATA_HOME': str(root / 'data'),
                   'XDG_DATA_DIRS': str(root / 'system-data'),
                   'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_CURRENT_DESKTOP': 'XFCE',
                   'GIO_USE_VFS': 'local',
                   'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
            def query(script):
                return subprocess.check_output(['/usr/bin/python3', '-I', '-c', script], env=env, text=True).strip()
            associated = ('from gi.repository import Gio; '
                          'print(";".join(a.get_id() for a in Gio.AppInfo.get_all_for_type("inode/directory")))')
            def cache(directory):
                subprocess.run(['/usr/bin/update-desktop-database', str(directory)], env=env, check=True,
                               capture_output=True)
            (system_apps / 'other.desktop').write_text(DESKTOP.format(name='Other'))
            candidate = apps / 'dpane.desktop'
            retired = apps / '.dpane-retired'
            candidate.write_text(DESKTOP.format(name='Dpane'))
            config = root / 'config/mimeapps.list'
            config.write_text('[Default Applications]\ninode/directory=other.desktop;\n'
                              '[Added Associations]\ninode/directory=dpane.desktop;\n')
            cache(system_apps)
            cache(apps)
            self.assertIn('dpane.desktop', query(associated).split(';'))
            os.link(candidate, retired)
            self.assertEqual(candidate.stat().st_ino, retired.stat().st_ino)
            self.assertEqual(candidate.stat().st_nlink, 2)
            self.assertIn('dpane.desktop', query(associated).split(';'))
            candidate.unlink()
            self.assertEqual(retired.stat().st_nlink, 1)
            self.assertNotIn('dpane.desktop', query(associated).split(';'))
            self.assertEqual(query(QUERY), 'other.desktop')
            cache(apps)
            self.assertNotIn('dpane.desktop', query(associated).split(';'))
            config.unlink()
            self.assertEqual(query(QUERY), 'other.desktop')

    def test_removing_guard_before_candidate_can_change_default(self):
        with tempfile.TemporaryDirectory(prefix='dpane-guard-order-') as temporary:
            root = Path(temporary)
            for name in ('home', 'config', 'data', 'system-config', 'system-data', 'cache'):
                (root / name).mkdir(mode=0o700)
            apps = root / 'data/applications'
            system_apps = root / 'system-data/applications'
            apps.mkdir(mode=0o700)
            system_apps.mkdir(mode=0o700)
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(root / 'home'),
                   'XDG_CONFIG_HOME': str(root / 'config'),
                   'XDG_CONFIG_DIRS': str(root / 'system-config'),
                   'XDG_DATA_HOME': str(root / 'data'),
                   'XDG_DATA_DIRS': str(root / 'system-data'),
                   'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_CURRENT_DESKTOP': 'XFCE',
                   'GIO_USE_VFS': 'local',
                   'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
            def query():
                return subprocess.check_output(['/usr/bin/python3', '-I', '-c', QUERY],
                                               env=env, text=True).strip()
            def cache(directory):
                subprocess.run(['/usr/bin/update-desktop-database', str(directory)],
                               env=env, check=True, capture_output=True)
            (system_apps / 'other.desktop').write_text(DESKTOP.format(name='Other'))
            cache(system_apps)
            self.assertEqual(query(), 'other.desktop')
            config = root / 'config/mimeapps.list'
            config.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
            (apps / 'dpane.desktop').write_text(DESKTOP.format(name='Dpane'))
            cache(apps)
            self.assertEqual(query(), 'other.desktop')
            config.unlink()
            self.assertEqual(query(), 'dpane.desktop')

    @unittest.skipUnless(Path('/usr/share/xubuntu/applications/defaults.list').is_file()
                         and Path('/usr/share/applications/xfce4-file-manager.desktop').is_file(),
                         'Xubuntu のシステム候補がありません')
    def test_xubuntu_effective_id_with_guard(self):
        with tempfile.TemporaryDirectory(prefix='dpane-guard-xubuntu-') as temporary:
            root = Path(temporary)
            for name in ('home', 'config', 'data', 'system-config', 'cache'):
                (root / name).mkdir(mode=0o700)
            apps = root / 'data/applications'
            apps.mkdir(mode=0o700)
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(root / 'home'),
                   'XDG_CONFIG_HOME': str(root / 'config'),
                   'XDG_CONFIG_DIRS': str(root / 'system-config'),
                   'XDG_DATA_HOME': str(root / 'data'),
                   'XDG_DATA_DIRS': '/usr/share/xubuntu:/usr/share',
                   'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_CURRENT_DESKTOP': 'XFCE',
                   'GIO_USE_VFS': 'local',
                   'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
            def query():
                return subprocess.check_output(['/usr/bin/python3', '-I', '-c', QUERY],
                                               env=env, text=True).strip()
            def cache():
                subprocess.run(['/usr/bin/update-desktop-database', str(apps)],
                               env=env, check=True, capture_output=True)
            config = root / 'config/mimeapps.list'
            self.assertEqual(query(), 'xfce4-file-manager.desktop')
            config.write_text('[Default Applications]\ninode/directory=xfce4-file-manager.desktop;\n')
            self.assertEqual(query(), 'xfce4-file-manager.desktop')
            candidate = apps / 'dpane.desktop'
            candidate.write_text(DESKTOP.format(name='Dpane'))
            cache()
            self.assertEqual(query(), 'xfce4-file-manager.desktop')
            config.write_text('[Default Applications]\ninode/directory=dpane.desktop;\n')
            self.assertEqual(query(), 'dpane.desktop')
            config.write_text('[Default Applications]\ninode/directory=xfce4-file-manager.desktop;\n')
            self.assertEqual(query(), 'xfce4-file-manager.desktop')
            candidate.unlink()
            cache()
            config.unlink()
            self.assertEqual(query(), 'xfce4-file-manager.desktop')

    def test_explicit_guard_lifecycle(self):
        for initially_absent in (True, False):
            with self.subTest(initially_absent=initially_absent), tempfile.TemporaryDirectory(
                    prefix='dpane-guard-gio-') as temporary:
                root = Path(temporary)
                for name in ('home', 'config', 'data', 'system-config', 'system-data', 'cache'):
                    (root / name).mkdir(mode=0o700)
                apps = root / 'data/applications'
                system_apps = root / 'system-data/applications'
                apps.mkdir(mode=0o700)
                system_apps.mkdir(mode=0o700)
                env = {'PATH': '/usr/bin:/bin', 'HOME': str(root / 'home'),
                       'XDG_CONFIG_HOME': str(root / 'config'),
                       'XDG_CONFIG_DIRS': str(root / 'system-config'),
                       'XDG_DATA_HOME': str(root / 'data'),
                       'XDG_DATA_DIRS': str(root / 'system-data'),
                       'XDG_CACHE_HOME': str(root / 'cache'), 'XDG_CURRENT_DESKTOP': 'XFCE',
                       'GIO_USE_VFS': 'local',
                       'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
                def query():
                    return subprocess.check_output(['/usr/bin/python3', '-I', '-c', QUERY],
                                                   env=env, text=True).strip()
                def cache(directory):
                    subprocess.run(['/usr/bin/update-desktop-database', str(directory)],
                                   env=env, check=True, capture_output=True)
                (system_apps / 'other.desktop').write_text(DESKTOP.format(name='Other'))
                cache(system_apps)
                config = root / 'config/mimeapps.list'
                original = '[Added Associations]\ntext/plain=editor.desktop;\n'
                if not initially_absent:
                    config.write_text(original)
                self.assertEqual(query(), 'other.desktop')
                # This deliberately models the ordering only; it has no journal,
                # race protection, production writes, or conflict handling.
                prefix = '' if initially_absent else original
                guard = prefix + '[Default Applications]\ninode/directory=other.desktop;\n'
                config.write_text(guard)
                self.assertEqual(query(), 'other.desktop')
                candidate = apps / 'dpane.desktop'
                candidate.write_text(DESKTOP.format(name='Dpane'))
                cache(apps)
                self.assertEqual(query(), 'other.desktop')
                config.write_text(guard + '[Added Associations]\ninode/directory=dpane.desktop;\n'
                                  if initially_absent else guard.replace(
                                      '[Added Associations]\n',
                                      '[Added Associations]\ninode/directory=dpane.desktop;\n'))
                self.assertEqual(query(), 'other.desktop')
                protected = config.read_text()
                config.write_text(protected.replace('inode/directory=other.desktop;',
                                                     'inode/directory=dpane.desktop;'))
                self.assertEqual(query(), 'dpane.desktop')
                config.write_text(protected)
                self.assertEqual(query(), 'other.desktop')
                candidate.unlink()
                cache(apps)
                config.unlink() if initially_absent else config.write_text(original)
                self.assertEqual(query(), 'other.desktop')
                self.assertEqual(config.exists(), not initially_absent)
                if not initially_absent:
                    self.assertEqual(config.read_text(), original)


if __name__ == '__main__':
    unittest.main()
