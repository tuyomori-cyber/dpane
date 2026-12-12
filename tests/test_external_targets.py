import os
import tempfile
import unittest
from pathlib import Path

from external_targets import parse_arguments, validate_target


class ExternalTargetTests(unittest.TestCase):
    def test_options_require_terminator(self):
        self.assertEqual(parse_arguments(["--", "-folder"]), (["-folder"], None))
        self.assertEqual(parse_arguments(["--bad"]), (None, "未対応のオプションです: --bad"))

    def test_relative_paths_use_invoker_cwd_and_resolve_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "folder"
            folder.mkdir()
            (root / "alias").symlink_to(folder, target_is_directory=True)
            result = validate_target("alias", root)
            self.assertEqual(result.path, str(folder))
            self.assertIsNone(result.error)

    def test_accepts_local_file_uris_and_decodes_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "with space"
            folder.mkdir()
            for uri in (folder.as_uri(), f"file:{folder}", f"file://localhost{folder.as_posix().replace(' ', '%20')}"):
                result = validate_target(uri, root)
                self.assertEqual(result.path, str(folder), uri)

    def test_rejects_invalid_or_remote_uris(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases = ["smb://server/share", "file://remote/tmp", "file://localhost:9/tmp",
                     "file://localhost:/tmp", "file://[bad/tmp", "file:relative/path",
                     "file:///tmp/%ZZ", "file:///tmp/%00", "file:///tmp/%FF",
                     "file:///tmp/path?x=1", "folder:name"]
            for value in cases:
                result = validate_target(value, root)
                self.assertIsNone(result.path, value)
                self.assertIsNotNone(result.error, value)

    def test_rejects_files_and_missing_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "file").write_text("x")
            self.assertIsNotNone(validate_target("file", root).error)
            self.assertIsNotNone(validate_target("missing", root).error)

    def test_rejects_existing_non_utf8_uri_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.mkdir(os.fsencode(temporary) + b"/\xff")
            result = validate_target(root.as_uri() + "/%FF", root)
            self.assertIsNone(result.path)
            self.assertIsNotNone(result.error)


if __name__ == "__main__":
    unittest.main()
