import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

import desktop_launch


class DesktopLaunchTests(unittest.TestCase):
    def run_case(self, code, message=b"detail"):
        def run(args, **kwargs):
            kwargs["stderr"].write(message)
            return subprocess.CompletedProcess(args, code)
        with patch.object(desktop_launch.subprocess, "run", side_effect=run) as child, \
             patch.object(desktop_launch, "show_error", return_value=True) as notify, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            result = desktop_launch.main(["file:///tmp/a", "-folder"])
        self.assertEqual(child.call_count, 1)
        self.assertEqual(child.call_args.args[0][1:], ["--", "file:///tmp/a", "-folder"])
        self.assertEqual(result, code)
        return notify, stderr.getvalue()

    def test_success_does_not_show_dialog(self):
        notify, _ = self.run_case(0)
        notify.assert_not_called()

    def test_partial_rejection_is_visible(self):
        notify, output = self.run_case(1)
        self.assertIn("一部またはすべて", output)
        self.assertIn("detail", notify.call_args.args[0])

    def test_invalid_and_unknown_are_distinct(self):
        _, invalid = self.run_case(2)
        _, unknown = self.run_case(3)
        self.assertIn("指定が正しくありません", invalid)
        self.assertIn("重複", unknown)

    def test_long_message_is_bounded(self):
        notify, _ = self.run_case(1, b"x" * (desktop_launch.MAX_MESSAGE_BYTES + 1))
        self.assertIn("出力を省略", notify.call_args.args[0])

    def test_no_display_fallback_and_no_retry_on_spawn_failure(self):
        with patch.object(desktop_launch.subprocess, "run", side_effect=OSError("test")) as child, \
             patch.object(desktop_launch, "show_error", return_value=False), \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(desktop_launch.main(["/tmp"]), 3)
        self.assertEqual(child.call_count, 1)
        self.assertIn("送信されていません", stderr.getvalue())
        self.assertNotIn("重複", stderr.getvalue())

    def test_no_argument_launch_uses_existing_entrypoint(self):
        with patch.object(desktop_launch.os, "execv", side_effect=OSError("test")) as execute, \
             patch.object(desktop_launch, "show_error", return_value=False), \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(desktop_launch.main([]), 3)
        execute.assert_called_once_with(str(desktop_launch.DPANE), [str(desktop_launch.DPANE)])


if __name__ == "__main__":
    unittest.main()
