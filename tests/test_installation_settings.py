import json
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import installation_settings


class InstallationSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / 'old-dpane'
        self.source.mkdir(mode=0o700)
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_settings.installation_paths.os, 'fstat',
                             side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_settings.installation_paths.os, 'stat',
                                  side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start()
        stat_patch.start()
        self.addCleanup(fstat.stop)
        self.addCleanup(stat_patch.stop)

    def _write(self, name, value):
        path = self.source / name
        path.write_text(json.dumps(value), encoding='utf-8')
        path.chmod(0o600)

    def test_explicit_copy_accepts_legacy_scale_and_creates_empty_destination(self):
        self._write('settings.json', {'scale': 110, 'showHiddenEntries': False})
        self._write('bookmarks.json', {'version': 1, 'bookmarks': [{'path': '/tmp'}]})
        self._write('keybindings.json', {})
        parent = self.base / 'fixed-config'
        parent.mkdir(mode=0o700)
        target = parent / 'dpane'
        self.assertEqual(installation_settings.copy_explicit(self.source, target),
                         ('settings.json', 'bookmarks.json', 'keybindings.json'))
        self.assertEqual(json.loads((target / 'settings.json').read_text())['scale'], 110)
        self.assertEqual(installation_settings.validate_existing(target),
                         ('settings.json', 'bookmarks.json', 'keybindings.json'))

    def test_existing_destination_or_invalid_source_is_preserved(self):
        self._write('settings.json', {'unknown': True})
        parent = self.base / 'fixed-config'
        target = parent / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        marker = target / 'settings.json'
        marker.write_text('{"uiScale":100}', encoding='utf-8')
        marker.chmod(0o600)
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.copy_explicit(self.source, target)
        self.assertEqual(marker.read_text(), '{"uiScale":100}')

    def test_links_and_corrupt_fixed_settings_are_rejected_before_update(self):
        target = self.base / 'fixed-config' / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        (target / 'settings.json').symlink_to('/etc/passwd')
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.validate_existing(target)

    def test_missing_settings_are_allowed_but_dangling_directory_link_is_not(self):
        parent = self.base / 'fixed-config'
        parent.mkdir(mode=0o700)
        target = parent / 'dpane'
        self.assertEqual(installation_settings.validate_existing(target), ())
        target.symlink_to('missing-target')
        with self.assertRaises(installation_settings.SettingsError) as stopped:
            installation_settings.validate_existing(target)
        self.assertIn(str(target), str(stopped.exception))
        self.assertEqual(os.readlink(target), 'missing-target')

    def test_missing_settings_under_unsafe_parent_are_not_assumed_safe(self):
        parent = self.base / 'fixed-config'
        parent.mkdir(mode=0o700)
        parent.chmod(0o777)
        target = parent / 'dpane'
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.validate_existing(target)
        self.assertFalse(target.exists())

    def test_explicit_copy_preserves_dangling_destination_link(self):
        self._write('settings.json', {'startupPaneCount': 3})
        parent = self.base / 'fixed-config'
        parent.mkdir(mode=0o700)
        target = parent / 'dpane'
        target.symlink_to('missing-target')
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.copy_explicit(self.source, target)
        self.assertEqual(os.readlink(target), 'missing-target')
        self.assertFalse((parent / 'missing-target').exists())
        self.assertEqual(json.loads((self.source / 'settings.json').read_text()), {'startupPaneCount': 3})

    def test_settings_directory_read_error_is_not_treated_as_absence(self):
        target = self.base / 'fixed-config' / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        original = os.open
        def fail_directory(path, *args, **kwargs):
            if os.fspath(path) == 'dpane' and kwargs.get('dir_fd') is not None:
                raise OSError(errno.EIO, 'injected settings directory failure')
            return original(path, *args, **kwargs)
        with patch.object(installation_settings.installation_paths.os, 'open', side_effect=fail_directory):
            with self.assertRaises(installation_settings.SettingsError) as stopped:
                installation_settings.validate_existing(target)
        self.assertIn(str(target), str(stopped.exception))
        self.assertIn('injected settings directory failure', str(stopped.exception))
        self.assertTrue(target.is_dir())

    def test_settings_directory_disappearance_after_open_is_not_initial_absence(self):
        target = self.base / 'fixed-config' / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        original = os.stat
        def disappear(path, *args, **kwargs):
            if os.fspath(path) == 'dpane' and kwargs.get('dir_fd') is not None:
                raise FileNotFoundError(errno.ENOENT, 'injected changed name')
            return original(path, *args, **kwargs)
        with patch.object(installation_settings.installation_paths.os, 'stat', side_effect=disappear):
            with self.assertRaises(installation_settings.SettingsError) as stopped:
                installation_settings.validate_existing(target)
        self.assertIn(str(target), str(stopped.exception))
        self.assertIn('injected changed name', str(stopped.exception))
        self.assertTrue(target.is_dir())

    def test_settings_file_disappearance_after_open_is_not_initial_absence(self):
        target = self.base / 'fixed-config' / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        settings = target / 'settings.json'
        settings.write_text('{"startupPaneCount":3}')
        settings.chmod(0o600)
        original = os.stat
        def disappear(path, *args, **kwargs):
            if os.fspath(path) == 'settings.json' and kwargs.get('dir_fd') is not None:
                raise FileNotFoundError(errno.ENOENT, 'injected changed file name')
            return original(path, *args, **kwargs)
        with patch.object(installation_settings.installation_paths.os, 'stat', side_effect=disappear):
            with self.assertRaises(installation_settings.SettingsError) as stopped:
                installation_settings.validate_existing(target)
        self.assertIn('settings.json', str(stopped.exception))
        self.assertIn('injected changed file name', str(stopped.exception))
        self.assertTrue(settings.exists())

    def test_group_writable_existing_settings_are_read_without_chmod(self):
        target = self.base / 'fixed-config' / 'dpane'
        target.mkdir(parents=True, mode=0o700)
        target.chmod(0o775)
        settings = target / 'settings.json'
        settings.write_text('{"startupPaneCount":3}', encoding='utf-8')
        settings.chmod(0o664)
        self.assertEqual(installation_settings.validate_existing(target), ('settings.json',))
        self.assertEqual(settings.stat().st_mode & 0o777, 0o664)
        self.assertEqual(target.stat().st_mode & 0o777, 0o775)
        settings.chmod(0o666)
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.validate_existing(target)
        self.assertEqual(settings.read_text(), '{"startupPaneCount":3}')

    def test_explicit_copy_from_group_writable_source_preserves_existing_destination(self):
        self._write('settings.json', {'startupPaneCount': 3})
        self.source.chmod(0o775)
        (self.source / 'settings.json').chmod(0o664)
        parent = self.base / 'fixed-config'
        parent.mkdir(mode=0o700)
        parent.chmod(0o775)
        target = parent / 'dpane'
        self.assertEqual(installation_settings.copy_explicit(self.source, target), ('settings.json',))
        copied = target / 'settings.json'
        self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(installation_settings.SettingsError):
            installation_settings.copy_explicit(self.source, target)
        self.assertEqual(json.loads(copied.read_text()), {'startupPaneCount': 3})
        self.assertEqual((self.source / 'settings.json').stat().st_mode & 0o777, 0o664)


if __name__ == '__main__':
    unittest.main()
