import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import file_icons


class DirectoryListingTests(unittest.TestCase):
    def test_limit_reports_only_actual_omissions_including_links(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(app, "MAX_ENTRIES", 2):
            root = Path(temp)
            (root / "target").mkdir()
            (root / "link").symlink_to("target")
            complete = app.list_directory(str(root))
            self.assertEqual({entry["name"] for entry in complete["entries"]}, {"target", "link"})
            self.assertFalse(complete["truncated"])
            (root / "extra").touch()
            limited = app.list_directory(str(root))
            self.assertEqual(len(limited["entries"]), 2)
            self.assertTrue(limited["truncated"])

    def test_icon_categories_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            samples = {"notes.txt": "text", "report.pdf": "document", "main.py": "code",
                       "photo.png": "image", "song.mp3": "audio", "movie.mp4": "video",
                       "files.zip": "archive", "mystery.unknownextension": "unknown"}
            for name in samples:
                (root / name).write_bytes(b"sample")
            (root / "mystery.unknownextension").write_bytes(b"\x00\xff\x00\xff")
            (root / "notes.txt").chmod(0o755)
            (root / "folder").mkdir()
            (root / "linked-folder").symlink_to("folder")
            (root / "named-like-text.txt").symlink_to("report.pdf")
            (root / "broken").symlink_to("missing")
            entries = {entry["name"]: entry for entry in app.list_directory(str(root))["entries"]}
            for name, category in samples.items():
                self.assertEqual(entries[name]["icon"], category, name)
            self.assertEqual(entries["folder"]["icon"], "folder")
            self.assertTrue(entries["linked-folder"]["directory"])
            self.assertTrue(entries["linked-folder"]["isSymlink"])
            self.assertEqual(entries["named-like-text.txt"]["icon"], "document")
            self.assertTrue(entries["named-like-text.txt"]["isSymlink"])
            self.assertEqual(entries["broken"]["icon"], "broken-link")

    def test_icon_type_does_not_treat_script_as_binary(self):
        self.assertEqual(file_icons.classify("script.sh", "application/x-shellscript"), "code")
        self.assertEqual(file_icons.classify("program", "application/x-executable"), "executable")
        self.assertEqual(file_icons.classify("app.AppImage", "application/vnd.appimage"), "executable")
        self.assertEqual(file_icons.classify("vector.svg", "image/svg+xml"), "image")

    def test_modification_times_for_files_and_folders(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            file = root / "file.txt"
            folder = root / "folder"
            file.write_text("content")
            folder.mkdir()
            os.utime(file, (1700000000, 1700000000))
            os.utime(folder, (1600000000, 1600000000))
            result = app.list_directory(str(root))
        entries = {entry["name"]: entry for entry in result["entries"]}
        self.assertEqual(entries["file.txt"]["modified"], 1700000000)
        self.assertEqual(entries["folder"]["modified"], 1600000000)
        self.assertTrue(entries["folder"]["directory"])


if __name__ == "__main__":
    unittest.main()
