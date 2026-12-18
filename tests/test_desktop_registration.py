import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio

import desktop_registration as registration


class DesktopRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="dpane-desktop-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / '日本 語'
        self.root.mkdir()
        (self.root / "icon").mkdir()
        (self.root / "icon/window-128.png").write_bytes(b"test")
        executable = self.root / "dpane"
        executable.write_text('#!/usr/bin/python3\nimport os, pathlib, sys\npathlib.Path(os.environ["DPANE_TEST_RESULT"]).write_text(repr(sys.argv[1:]))\n', encoding="utf-8")
        executable.chmod(0o755)
        self.environment = patch.dict(os.environ, {"XDG_DATA_HOME": str(self.base / "data"), "DPANE_TEST_RESULT": str(self.base / "result")})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.root_patch = patch.object(registration, "ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    def test_install_validate_launch_and_remove(self):
        # Default arguments are bound at definition time; override the entry
        # source explicitly so the isolated test never uses the real tree.
        with patch.object(registration, "entry", lambda: original_entry(self.root)):
            path = registration.install()
            subprocess.run(["desktop-file-validate", str(path)], check=True)
            app = Gio.DesktopAppInfo.new_from_filename(str(path))
            self.assertIsNotNone(app)
            self.assertTrue(app.launch([], None))
            result = self.base / "result"
            deadline = time.monotonic() + 5
            while not result.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(result.read_text(), "[]")
            self.assertEqual(registration.uninstall(), path)
            self.assertFalse(path.exists())

    def test_formal_candidate_renders_mime_and_uri_launcher_without_registering(self):
        destination = self.base / 'candidate.desktop'
        content = registration.formal_candidate(self.root / 'dpane', self.root / 'icon/window-128.png')
        destination.write_bytes(content)
        subprocess.run(['desktop-file-validate', str(destination)], check=True)
        app = Gio.DesktopAppInfo.new_from_filename(str(destination))
        self.assertIsNotNone(app)
        self.assertIn('inode/directory', app.get_supported_types())
        self.assertIn(b' %U\n', content)
        self.assertFalse((self.base / 'data/applications').exists())
        with self.assertRaises(ValueError):
            registration.formal_candidate(Path('relative'), self.root / 'icon/window-128.png')

    def test_no_overwrite_or_unexpected_removal(self):
        with patch.object(registration, "entry", lambda: original_entry(self.root)):
            path = registration.install()
            with self.assertRaises(FileExistsError):
                registration.install()
            path.write_text("user modified entry")
            with self.assertRaises(ValueError):
                registration.uninstall()
            self.assertEqual(path.read_text(), "user modified entry")

    def test_development_registration_preserves_formal_id(self):
        directory = self.base / "data" / "applications"
        directory.mkdir(parents=True)
        formal = directory / registration.LEGACY_ENTRY_NAME
        formal.write_text("foreign entry")
        with patch.object(registration, "entry", lambda: original_entry(self.root)):
            path = registration.install()
            self.assertEqual(path.name, registration.ENTRY_NAME)
            self.assertEqual(formal.read_text(), "foreign entry")
            registration.uninstall()
            self.assertEqual(formal.read_text(), "foreign entry")

    def test_legacy_removal_requires_exact_match(self):
        directory = self.base / "data" / "applications"
        directory.mkdir(parents=True)
        legacy = directory / registration.LEGACY_ENTRY_NAME
        legacy.write_bytes(original_entry(self.root, legacy=True))
        with patch.object(registration, "entry", lambda *, legacy=False: original_entry(self.root, legacy=legacy)):
            self.assertEqual(registration.uninstall(legacy=True), legacy)
            legacy.write_text("foreign entry")
            with self.assertRaises(ValueError):
                registration.uninstall(legacy=True)
            self.assertEqual(legacy.read_text(), "foreign entry")

    def test_reject_invalid_exec_path(self):
        for name in ("with=equals", "with\nnewline", "with%percent", 'with"quote', "with\\slash", "with$dollar", "with`backtick"):
            with self.assertRaises(ValueError):
                registration.exec_argument(str(self.base / name / "dpane"))


original_entry = registration.entry

if __name__ == "__main__":
    unittest.main()
