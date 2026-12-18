"""Isolated stage-2 desktop-entry experiments; no user registration."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio


class Stage2DesktopProbe(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        isolation = patch.dict(os.environ, {'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test-bus',
                                             'GIO_USE_VFS': 'local'})
        isolation.start()
        self.addCleanup(isolation.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="dpane-stage2-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.apps = self.root / "data/applications"
        self.apps.mkdir(parents=True)
        self.config = self.root / "config"
        self.config.mkdir()
        self.result = self.root / "arguments.json"
        script = self.root / "fake launcher"
        script.write_text('#!/usr/bin/python3\nimport json, os, sys\nwith open(os.environ["DPANE_STAGE2_RESULT"], "w") as f: json.dump(sys.argv[1:], f)\n')
        script.chmod(0o755)
        self.desktop = self.apps / "dpane-probe.desktop"
        self.desktop.write_text('[Desktop Entry]\nType=Application\nName=Dpane Probe\nExec="' + str(script) + '" %U\nMimeType=inode/directory;\nTerminal=false\n')

    def test_uri_delivery_and_validation(self):
        subprocess.run(["desktop-file-validate", str(self.desktop)], check=True)
        app = Gio.DesktopAppInfo.new_from_filename(str(self.desktop))
        self.assertIsNotNone(app)
        uris = [(self.root / "空 白").as_uri(), (self.root / "two").as_uri(), "sftp://example.invalid/path"]
        old = os.environ.get("DPANE_STAGE2_RESULT")
        os.environ["DPANE_STAGE2_RESULT"] = str(self.result)
        try:
            self.assertTrue(app.launch_uris(uris, None))
            deadline = time.monotonic() + 5
            while not self.result.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            # This GLib converts local file: URIs to paths even for %U.
            self.assertEqual(json.loads(self.result.read_text()), [str(self.root / "空 白"), str(self.root / "two"), uris[2]])
        finally:
            if old is None:
                os.environ.pop("DPANE_STAGE2_RESULT", None)
            else:
                os.environ["DPANE_STAGE2_RESULT"] = old

    def test_candidate_with_explicit_default_preserved(self):
        from mime_restore_plan import candidate_default_preflight
        (self.apps / "other.desktop").write_text('[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        (self.config / "mimeapps.list").write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_DATA_DIRS=str(self.root / "empty"), XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(self.root / "empty"), XDG_CURRENT_DESKTOP="XFCE")
        source = 'from gi.repository import Gio; print(Gio.AppInfo.get_default_for_type("inode/directory", False).get_id()); print(",".join(a.get_id() for a in Gio.AppInfo.get_all_for_type("inode/directory")))'
        output = subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).splitlines()
        self.assertEqual(output[0], "other.desktop")
        self.assertTrue(candidate_default_preflight((self.config / 'mimeapps.list').read_bytes(),
                        output[0], 'dpane-probe.desktop', higher_priority_absent=True))
        self.assertIn("dpane-probe.desktop", output[1].split(","))
        self.assertEqual((self.config / "mimeapps.list").read_text(), '[Default Applications]\ninode/directory=other.desktop;\n')
        self.desktop.unlink()
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        after = subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).splitlines()
        self.assertEqual(after[0], "other.desktop")
        self.assertNotIn("dpane-probe.desktop", after[1].split(","))

    def test_candidate_can_become_default_without_explicit_choice(self):
        from mime_restore_plan import candidate_default_preflight
        self.assertFalse(candidate_default_preflight(None, None, 'dpane-probe.desktop',
                                                     higher_priority_absent=True))
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_DATA_DIRS=str(self.root / "empty"), XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(self.root / "empty"), XDG_CURRENT_DESKTOP="XFCE")
        source = 'from gi.repository import Gio; app=Gio.AppInfo.get_default_for_type("inode/directory", False); print(app.get_id() if app else "none")'
        output = subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).strip()
        self.assertEqual(output, "dpane-probe.desktop")

    def test_candidate_add_remove_without_explicit_default(self):
        self.desktop.unlink()
        (self.apps / "other.desktop").write_text('[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_DATA_DIRS=str(self.root / "empty"), XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(self.root / "empty"), XDG_CURRENT_DESKTOP="XFCE")
        source = 'from gi.repository import Gio; app=Gio.AppInfo.get_default_for_type("inode/directory", False); print(app.get_id() if app else "none")'
        def current_default():
            subprocess.run(["update-desktop-database", str(self.apps)], check=True)
            return subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).strip()
        self.assertEqual(current_default(), "other.desktop")
        self.desktop.write_text('[Desktop Entry]\nType=Application\nName=Dpane Probe\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        after_add = current_default()
        self.assertIn(after_add, ("other.desktop", "dpane-probe.desktop"))
        self.desktop.unlink()
        self.assertEqual(current_default(), "other.desktop")

    def test_planned_explicit_change_adds_association_and_selects_candidate(self):
        from mime_restore_plan import plan_default_change
        self.desktop.write_text('[Desktop Entry]\nType=Application\nName=Dpane Probe\n'
                                'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        before = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                  b'[Removed Associations]\ninode/directory=dpane-probe.desktop;\n')
        config_file = self.config / 'mimeapps.list'
        config_file.write_bytes(before)
        subprocess.run(['update-desktop-database', str(self.apps)], check=True)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(self.root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        source = ('from gi.repository import Gio; '
                  'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                  'print(a.get_id() if a else "none")')
        query = lambda: subprocess.check_output(['/usr/bin/python3', '-c', source], env=env, text=True).strip()
        self.assertEqual(query(), 'other.desktop')
        config_file.write_bytes(plan_default_change(before, 'dpane-probe.desktop'))
        self.assertEqual(query(), 'dpane-probe.desktop')

    def test_preflight_prerequisite_then_candidate_add_preserves_explicit_default(self):
        from mime_restore_plan import candidate_default_preflight
        candidate = self.desktop.read_text()
        self.desktop.unlink()
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        data = b'[Default Applications]\ninode/directory=other.desktop;\n'
        (self.config / 'mimeapps.list').write_bytes(data)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(self.root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        source = ('from gi.repository import Gio; '
                  'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                  'print(a.get_id() if a else "none")')
        def query():
            subprocess.run(['update-desktop-database', str(self.apps)], check=True)
            return subprocess.check_output(['/usr/bin/python3', '-c', source], env=env, text=True).strip()
        before = query()
        self.assertTrue(candidate_default_preflight(data, before, 'dpane-probe.desktop',
                                                    higher_priority_absent=True))
        self.desktop.write_text(candidate)
        self.assertEqual(query(), before)

    def test_added_association_can_expose_candidate_without_rewriting_cache(self):
        from mime_restore_plan import plan_candidate_association
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        config = self.config / 'mimeapps.list'
        before = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                  b'[Added Associations]\ninode/directory=other.desktop;\n')
        config.write_bytes(plan_candidate_association(before, 'dpane-probe.desktop'))
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(self.root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        source = ('from gi.repository import Gio; '
                  'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                  'print(a.get_id() if a else "none"); '
                  'print(",".join(x.get_id() for x in Gio.AppInfo.get_all_for_type("inode/directory")))')
        result = subprocess.check_output(['/usr/bin/python3', '-c', source], env=env, text=True).splitlines()
        self.assertEqual(result[0], 'other.desktop')
        self.assertIn('dpane-probe.desktop', result[1].split(','))
        self.assertFalse((self.apps / 'mimeinfo.cache').exists())

    def test_user_association_overrides_lower_priority_removal(self):
        from mime_restore_plan import plan_candidate_association
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        lower = self.root / 'system-config'
        lower.mkdir()
        (lower / 'mimeapps.list').write_text('[Removed Associations]\n'
            'inode/directory=dpane-probe.desktop;\n')
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        (self.config / 'mimeapps.list').write_bytes(
            plan_candidate_association(before, 'dpane-probe.desktop'))
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(lower), XDG_CURRENT_DESKTOP='XFCE')
        source = ('from gi.repository import Gio; '
                  'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                  'print(a.get_id() if a else "none"); '
                  'print(",".join(x.get_id() for x in Gio.AppInfo.get_all_for_type("inode/directory")))')
        result = subprocess.check_output(['/usr/bin/python3', '-c', source], env=env, text=True).splitlines()
        self.assertEqual(result[0], 'other.desktop')
        self.assertIn('dpane-probe.desktop', result[1].split(','))

    def test_three_isolated_settings_states_restore_in_reverse(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        config = self.config / 'mimeapps.list'
        before = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                  b'[Added Associations]\ninode/directory=other.desktop;\n')
        registered = plan_candidate_association(before, 'dpane-probe.desktop')
        selected = plan_default_change(registered, 'dpane-probe.desktop')
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(self.root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        source = ('from gi.repository import Gio; '
                  'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                  'print(a.get_id() if a else "none"); '
                  'print(",".join(x.get_id() for x in Gio.AppInfo.get_all_for_type("inode/directory")))')
        def query(data):
            config.write_bytes(data)
            return subprocess.check_output(['/usr/bin/python3', '-c', source], env=env, text=True).splitlines()
        self.assertEqual(query(before)[0], 'other.desktop')
        self.assertEqual(query(registered)[0], 'other.desktop')
        self.assertEqual(query(selected)[0], 'dpane-probe.desktop')
        restored = query(registered)
        self.assertEqual(restored[0], 'other.desktop')
        self.assertIn('dpane-probe.desktop', restored[1].split(','))
        self.assertEqual(query(before)[0], 'other.desktop')

    def test_read_only_probe_checks_precedence_and_effective_value(self):
        from unittest.mock import patch
        from candidate_default_probe import CandidateProbeError, observe
        self.desktop.unlink()
        (self.root / 'data').chmod(0o700)
        self.apps.chmod(0o700)
        (self.apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\n'
            'Name=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        data = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target = self.config / 'mimeapps.list'
        self.config.chmod(0o700)
        target.write_bytes(data)
        target.chmod(0o600)
        subprocess.run(['update-desktop-database', str(self.apps)], check=True)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / 'data'),
                   XDG_DATA_DIRS=str(self.root / 'empty'), XDG_CONFIG_HOME=str(self.config),
                   XDG_CONFIG_DIRS=str(self.root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        import installation_paths
        real_stat, real_fstat = os.stat, os.fstat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        with patch.dict(os.environ, env, clear=True), \
                patch.object(installation_paths.os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw))), \
                patch.object(installation_paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd))):
            observed = observe('dpane-probe.desktop')
            self.assertEqual(observed['effective_id'], 'other.desktop')
            with patch('candidate_default_probe._query_effective',
                       side_effect=['other.desktop', 'changed.desktop']):
                with self.assertRaises(CandidateProbeError):
                    observe('dpane-probe.desktop')
            self.desktop.write_text('foreign')
            with self.assertRaises(CandidateProbeError):
                observe('dpane-probe.desktop')
            self.assertEqual(self.desktop.read_text(), 'foreign')
            self.desktop.unlink()
            (self.config / 'xfce-mimeapps.list').write_text('')
            with self.assertRaises(CandidateProbeError):
                observe('dpane-probe.desktop')
        self.assertEqual(target.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
