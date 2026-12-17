import json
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


if __name__ == '__main__':
    unittest.main()
