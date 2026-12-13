import json
import tempfile
import unittest
from pathlib import Path

import app


class ViewSettingsTests(unittest.TestCase):
    def test_save_and_load_all_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dpane" / "settings.json"
            settings = {"uiScale": 130, "paneScale": 90, "showHiddenEntries": False, "showShortcutHints": False,
                        "startupPaneCount": 4, "maxVisiblePanes": 12, "sidebarWidth": 480}
            app.save_view_settings(path, settings)
            self.assertEqual(app.load_view_settings(path), settings)
            self.assertEqual(json.loads(path.read_text()), settings)

    def test_missing_corrupt_and_invalid_values_use_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertEqual(app.load_view_settings(path), app.DEFAULT_VIEW_SETTINGS)
            path.write_text("{invalid", encoding="utf-8")
            self.assertEqual(app.load_view_settings(path), app.DEFAULT_VIEW_SETTINGS)
            path.write_text(json.dumps({"scale": True, "showHiddenEntries": False,
                                        "showShortcutHints": "false", "startupPaneCount": 5}), encoding="utf-8")
            self.assertEqual(app.load_view_settings(path),
                             {"uiScale": 100, "paneScale": 100, "showHiddenEntries": False, "showShortcutHints": True,
                              "startupPaneCount": 3, "maxVisiblePanes": 8, "sidebarWidth": 360})

    def test_sidebar_width_validation(self):
        for width in (140, 480, 4000):
            self.assertEqual(app.validate_view_settings({"sidebarWidth": width})["sidebarWidth"], width)
        for width in (139, 4001, True, 1.5, "480"):
            self.assertEqual(app.validate_view_settings({"sidebarWidth": width})["sidebarWidth"], 360)

    def test_visible_pane_limit_validation(self):
        for valid in (0, 1, 8, 999):
            self.assertEqual(app.validate_view_settings({"maxVisiblePanes": valid})["maxVisiblePanes"], valid)
        for invalid in (-1, 1000, True, 1.5, "8"):
            self.assertEqual(app.validate_view_settings({"maxVisiblePanes": invalid})["maxVisiblePanes"], 8)

    def test_legacy_migration_and_individual_validation(self):
        self.assertEqual(app.validate_view_settings({"scale": 130})["paneScale"], 130)
        self.assertEqual(app.validate_view_settings({"scale": 130})["uiScale"], 130)
        settings = app.validate_view_settings({"scale": 130, "uiScale": 80, "paneScale": True})
        self.assertEqual(settings["uiScale"], 80)
        self.assertEqual(settings["paneScale"], 100)


if __name__ == "__main__":
    unittest.main()
