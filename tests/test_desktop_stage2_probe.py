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
        (self.apps / "other.desktop").write_text('[Desktop Entry]\nType=Application\nName=Other\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        (self.config / "mimeapps.list").write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        env = dict(os.environ, XDG_DATA_HOME=str(self.root / "data"), XDG_DATA_DIRS=str(self.root / "empty"), XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(self.root / "empty"), XDG_CURRENT_DESKTOP="XFCE")
        source = 'from gi.repository import Gio; print(Gio.AppInfo.get_default_for_type("inode/directory", False).get_id()); print(",".join(a.get_id() for a in Gio.AppInfo.get_all_for_type("inode/directory")))'
        output = subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).splitlines()
        self.assertEqual(output[0], "other.desktop")
        self.assertIn("dpane-probe.desktop", output[1].split(","))
        self.assertEqual((self.config / "mimeapps.list").read_text(), '[Default Applications]\ninode/directory=other.desktop;\n')
        self.desktop.unlink()
        subprocess.run(["update-desktop-database", str(self.apps)], check=True)
        after = subprocess.check_output(["/usr/bin/python3", "-c", source], env=env, text=True).splitlines()
        self.assertEqual(after[0], "other.desktop")
        self.assertNotIn("dpane-probe.desktop", after[1].split(","))

    def test_candidate_can_become_default_without_explicit_choice(self):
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


if __name__ == "__main__":
    unittest.main()
