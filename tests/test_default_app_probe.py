"""Experiments with GIO defaults in disposable XDG directories only."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import mime_restore_plan
from tests.experiments.mime_restore_apply import apply as apply_mime_restore


class DefaultAppProbe(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dpane-default-probe-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config"
        self.apps = self.root / "data/applications"
        self.config.mkdir()
        self.apps.mkdir(parents=True)
        for name in ("other", "dpane-probe"):
            (self.apps / f"{name}.desktop").write_text(
                f"[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n")
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        self.env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"),
                        XDG_DATA_DIRS=str(self.root / "empty"), XDG_CONFIG_HOME=str(self.config),
                        XDG_CONFIG_DIRS=str(self.root / "empty"), XDG_CURRENT_DESKTOP="XFCE")

    def gio(self, source):
        return subprocess.check_output(["/usr/bin/python3", "-c", "from gi.repository import Gio\n" + source],
                                       env=self.env, text=True).strip()

    def default(self):
        return self.gio('a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(a.get_id() if a else "none")')

    def select(self):
        self.gio('a=Gio.DesktopAppInfo.new("dpane-probe.desktop"); assert a; assert a.set_as_default_for_type("inode/directory")')

    def test_existing_explicit_default_snapshot_restore(self):
        config = self.config / "mimeapps.list"
        original = b"[Default Applications]\ninode/directory=other.desktop;\ntext/plain=other.desktop;\n"
        config.write_bytes(original)
        self.assertEqual(self.default(), "other.desktop")
        self.select()
        self.assertEqual(self.default(), "dpane-probe.desktop")
        changed = config.read_bytes()
        self.assertNotEqual(changed, original)
        self.assertIn(b"text/plain=other.desktop;", changed)
        # Safe only here: no outside writer exists in this disposable fixture.
        config.write_bytes(original)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(self.default(), "other.desktop")

    def test_gio_writes_xdg_root_not_dpane_config_subdirectory(self):
        app_config = self.config / 'dpane'
        app_config.mkdir()
        decoy = app_config / 'mimeapps.list'
        decoy.write_bytes(b'[Default Applications]\ninode/directory=untouched.desktop;\n')
        self.select()
        self.assertTrue((self.config / 'mimeapps.list').is_file())
        self.assertIn(b'inode/directory=dpane-probe.desktop;',
                      (self.config / 'mimeapps.list').read_bytes())
        self.assertEqual(decoy.read_bytes(), b'[Default Applications]\ninode/directory=untouched.desktop;\n')

    def test_gio_unset_config_home_uses_home_environment(self):
        isolated_home = self.root / 'different-home'
        isolated_home.mkdir()
        self.env.pop('XDG_CONFIG_HOME')
        self.env['HOME'] = str(isolated_home)
        self.select()
        self.assertTrue((isolated_home / '.config/mimeapps.list').is_file())
        self.assertFalse((self.config / 'mimeapps.list').exists())

    def test_desktop_specific_config_has_priority_over_gio_user_change(self):
        specific = self.config / 'xfce-mimeapps.list'
        specific.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        self.assertEqual(self.default(), 'other.desktop')
        self.select()
        self.assertIn(b'dpane-probe.desktop', (self.config / 'mimeapps.list').read_bytes())
        self.assertEqual(self.default(), 'other.desktop')
        self.assertEqual(specific.read_bytes(),
                         b'[Default Applications]\ninode/directory=other.desktop;\n')

    def test_user_generic_config_overrides_system_config_after_gio_change(self):
        system_config = self.root / 'system-config'
        system_config.mkdir()
        system_file = system_config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        system_file.write_bytes(original)
        self.env['XDG_CONFIG_DIRS'] = str(system_config)
        self.assertEqual(self.default(), 'other.desktop')
        self.select()
        self.assertEqual(self.default(), 'dpane-probe.desktop')
        self.assertEqual(system_file.read_bytes(), original)

    def test_restore_of_user_target_reexposes_system_default(self):
        system_config = self.root / 'system-config'
        system_config.mkdir()
        system_file = system_config / 'mimeapps.list'
        system_file.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        self.env['XDG_CONFIG_DIRS'] = str(system_config)
        self.assertEqual(self.default(), 'other.desktop')
        self.select()
        config = self.config / 'mimeapps.list'
        applied = config.read_bytes()
        result = mime_restore_plan.plan_associations(None, applied, applied)
        self.assertEqual(result.status, 'restore-target')
        # This is a disposable fixture; the formal application is disabled.
        config.write_bytes(result.content)
        self.assertEqual(self.default(), 'other.desktop')
        self.assertTrue(config.exists())

    def test_absent_file_is_created_and_restore_requires_absence(self):
        config = self.config / "mimeapps.list"
        baseline = self.default()
        self.assertFalse(config.exists())
        self.select()
        self.assertTrue(config.is_file())
        self.assertEqual(self.default(), "dpane-probe.desktop")
        config.unlink()  # This fixture owns the file, no concurrent writer.
        self.assertFalse(config.exists())
        self.assertEqual(self.default(), baseline)

    def test_detect_external_edit_before_whole_file_restore(self):
        config = self.config / "mimeapps.list"
        config.write_text("[Default Applications]\ninode/directory=other.desktop;\n")
        self.select()
        after_our_change = config.read_bytes()
        with config.open("ab") as stream:
            stream.write(b"text/plain=external.desktop;\n")
        self.assertNotEqual(config.read_bytes(), after_our_change)
        # A blind snapshot restore here would erase the external edit.
        self.assertIn(b"text/plain=external.desktop;", config.read_bytes())


    def test_isolated_gio_target_restore_preserves_unrelated_changes(self):
        config = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\ntext/plain=other.desktop;\n'
        config.write_bytes(original)
        self.select()
        applied = config.read_bytes()
        current = applied.replace(b'text/plain=other.desktop;', b'text/plain=external.desktop;')
        self.assertNotEqual(current, applied)
        result = mime_restore_plan.plan(original, applied, current)
        self.assertEqual(result.status, 'restore-target')
        self.assertIn(b'text/plain=external.desktop;', result.content)
        # Only this disposable fixture applies the proposed bytes. Real use
        # still needs safe writes, precedence and association handling.
        config.write_bytes(result.content)
        self.assertEqual(self.default(), 'other.desktop')

    def test_isolated_gio_three_key_restore_preserves_unrelated_change(self):
        config = self.config / 'mimeapps.list'
        original = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                    b'[Added Associations]\ninode/directory=other.desktop;\n'
                    b'text/plain=other.desktop;\n')
        config.write_bytes(original)
        self.select()
        applied = config.read_bytes()
        current = applied.replace(b'text/plain=other.desktop;', b'text/plain=external.desktop;')
        result = mime_restore_plan.plan_associations(original, applied, current)
        self.assertEqual(result.status, 'restore-target')
        self.assertIn(b'text/plain=external.desktop;', result.content)
        config.write_bytes(result.content)
        self.assertEqual(self.default(), 'other.desktop')
        self.assertNotIn(b'dpane-probe.desktop', result.content)

    def test_isolated_gio_later_target_change_stops_three_key_restore(self):
        config = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        config.write_bytes(original)
        self.select()
        applied = config.read_bytes()
        current = applied.replace(b'inode/directory=dpane-probe.desktop;',
                                  b'inode/directory=other.desktop;', 1)
        self.assertNotEqual(current, applied)
        result = mime_restore_plan.plan_associations(original, applied, current)
        self.assertEqual(result.status, 'changed-by-others')
        self.assertEqual(result.content, current)

    def test_isolated_gio_three_key_apply_uses_temporary_files_and_restores_default(self):
        self.config.chmod(0o700)
        path = self.config / 'mimeapps.list'
        original = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                    b'[Added Associations]\ninode/directory=other.desktop;\n'
                    b'text/plain=other.desktop;\n')
        path.write_bytes(original)
        path.chmod(0o600)
        self.select()
        applied = path.read_bytes()
        path.write_bytes(applied.replace(b'text/plain=other.desktop;', b'text/plain=external.desktop;'))
        path.chmod(0o600)
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        class RootStat:
            def __init__(self, info):
                self.info = info
            def __getattr__(self, name):
                return 0 if name == 'st_uid' else getattr(self.info, name)
        def normalize(info):
            return RootStat(info) if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid else info
        with patch.object(os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd))), \
             patch.object(os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw))):
            result = apply_mime_restore(self.config, original, applied)
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(self.default(), 'other.desktop')
        self.assertIn(b'text/plain=external.desktop;', path.read_bytes())
        self.assertNotIn(b'dpane-probe.desktop', path.read_bytes())


if __name__ == "__main__":
    unittest.main()
