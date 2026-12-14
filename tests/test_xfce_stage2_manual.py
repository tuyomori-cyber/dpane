import importlib.util
import errno
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

MODULE_PATH = Path(__file__).resolve().parent / "experiments/xfce_stage2_manual.py"
spec = importlib.util.spec_from_file_location("xfce_stage2_manual", MODULE_PATH)
manual = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manual)


class ManualStage2Tests(unittest.TestCase):
    def test_prepares_private_session_and_does_not_use_user_data_home(self):
        observed = {}

        def run(command, **kwargs):
            if command[0] == "dbus-run-session":
                env = kwargs["env"]
                base = Path(command[-1])
                observed["base"] = base
                self.assertEqual(env["XDG_DATA_HOME"], str(base / "data"))
                self.assertEqual(env["XDG_CONFIG_HOME"], str(base / "config"))
                self.assertNotEqual(env["XDG_DATA_HOME"], "/user-data-sentinel")
                self.assertEqual(env["DPANE_STAGE2_ORIGINAL_BUS"], "original-bus")
                desktop = next((base / "data/applications").glob("*.desktop"))
                self.assertIn("MimeType=inode/directory;", desktop.read_text())
                self.assertIn("thunar.desktop", (base / "config/mimeapps.list").read_text())
                self.assertTrue((base / "folders/日本語 空白").is_dir())
            return subprocess.CompletedProcess(command, 0)

        with patch.object(sys, "argv", [str(MODULE_PATH)]), \
             patch.dict(os.environ, {"DISPLAY": ":test", "XDG_DATA_HOME": "/user-data-sentinel", "DBUS_SESSION_BUS_ADDRESS": "original-bus"}), \
             patch.object(manual.subprocess, "run", side_effect=run):
            self.assertEqual(manual.main(), 0)
        self.assertIn("base", observed)
        self.assertFalse(observed["base"].exists())

    def test_refuses_missing_display(self):
        with patch.object(sys, "argv", [str(MODULE_PATH)]), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(manual.main(), 1)

    def test_cleanup_retries_transient_portal_error(self):
        temporary = Mock(name="temporary")
        temporary.cleanup.side_effect = [OSError(errno.ECONNABORTED, "doc"), None]
        with patch.object(manual.time, "sleep") as sleep:
            manual.cleanup_temporary(temporary)
        self.assertEqual(temporary.cleanup.call_count, 2)
        sleep.assert_called_once()

    def test_cleanup_reports_persistent_error_and_path(self):
        temporary = Mock()
        temporary.name = "/tmp/dpane-xfce-stage2-test"
        temporary.cleanup.side_effect = OSError(errno.EBUSY, "mount busy")
        with patch.object(manual.time, "sleep"), self.assertRaisesRegex(RuntimeError, temporary.name):
            manual.cleanup_temporary(temporary, attempts=2)
        self.assertEqual(temporary.cleanup.call_count, 2)

    def test_cleanup_does_not_retry_unrelated_error(self):
        temporary = Mock()
        temporary.name = "/tmp/dpane-xfce-stage2-test"
        temporary.cleanup.side_effect = PermissionError(errno.EACCES, "denied")
        with patch.object(manual.time, "sleep") as sleep, self.assertRaises(RuntimeError):
            manual.cleanup_temporary(temporary)
        temporary.cleanup.assert_called_once()
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
