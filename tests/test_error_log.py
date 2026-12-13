import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
from error_log import ErrorLog, MAX_LOG_BYTES


class ErrorLogTests(unittest.TestCase):
    def test_aggregation_and_confirmation_survive_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dpane" / "errors.json"
            log = ErrorLog(path)
            log.record("directory", "/x", "失敗", timestamp="first")
            log.record("directory", "/x", "失敗", timestamp="last")
            self.assertEqual(log.unconfirmed, 1)
            self.assertEqual((log.records[0]["first"], log.records[0]["last"], log.records[0]["count"]), ("first", "last", 2))
            self.assertTrue(log.confirm(log.records[0]["id"]))
            self.assertFalse(log.confirm("unknown"))
            self.assertEqual(ErrorLog(path).unconfirmed, 0)
            log.record("directory", "/x", "失敗", timestamp="again")
            self.assertEqual(ErrorLog(path).unconfirmed, 1)
            self.assertEqual(ErrorLog(path).records[0]["count"], 3)

    def test_limit_discards_old_records_including_unconfirmed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            log = ErrorLog(path)
            for index in range(30):
                log.record("directory", str(index), "あ" * 300)
            self.assertLessEqual(path.stat().st_size, MAX_LOG_BYTES)
            self.assertGreater(log.discarded, 0)
            self.assertGreater(log.unconfirmed, 0)
            self.assertEqual(ErrorLog(path).discarded, log.discarded)
            self.assertEqual(log.records[-1]["target"], "29")

    def test_oversized_single_record_is_bounded_and_identified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            log = ErrorLog(path)
            log.record("directory", "/x", "失敗" * 20000)
            self.assertLessEqual(path.stat().st_size, MAX_LOG_BYTES)
            self.assertTrue(log.records[0]["truncated"])
            self.assertEqual(len(ErrorLog(path).records), 1)

    def test_only_consecutive_identical_errors_are_grouped(self):
        with tempfile.TemporaryDirectory() as directory:
            log = ErrorLog(Path(directory) / "errors.json")
            log.record("directory", "/x", "failure")
            log.record("directory", "/y", "failure")
            log.record("directory", "/x", "failure")
            self.assertEqual(len(log.records), 3)
            self.assertEqual(log.unconfirmed, 3)

    def test_write_failure_keeps_changes_and_retry_persists_them(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            log = ErrorLog(path)
            log.record("directory", "/old", "old")
            before = path.read_bytes()
            with patch("error_log.os.replace", side_effect=OSError("disk full")):
                log.record("directory", "/new", "new")
                self.assertEqual(path.read_bytes(), before)
                self.assertIn("disk full", log.save_error)
                self.assertEqual(log.unconfirmed, 2)
                self.assertFalse(list(Path(directory).glob(".error-log-*")))
            self.assertTrue(log.save())
            self.assertIsNone(log.save_error)
            self.assertEqual(ErrorLog(path).unconfirmed, 2)

    def test_failed_confirmation_is_retained_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            log = ErrorLog(path)
            log.record("directory", "/x", "failure")
            with patch("error_log.os.replace", side_effect=OSError("denied")):
                self.assertTrue(log.confirm(log.records[0]["id"]))
            self.assertEqual(log.unconfirmed, 0)
            self.assertEqual(ErrorLog(path).unconfirmed, 1)
            self.assertTrue(log.save())
            self.assertEqual(ErrorLog(path).unconfirmed, 0)

    def test_malformed_file_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            path.write_bytes(b"{bad")
            log = ErrorLog(path)
            log.record("directory", "/x", "new")
            self.assertEqual(path.read_bytes(), b"{bad")
            self.assertEqual(log.unconfirmed, 1)
            self.assertIsNotNone(log.save_error)
            self.assertFalse(log.save())

    def test_app_handler_records_confirms_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            window = Mock(error_log=ErrorLog(path))

            def request(value):
                result = Mock()
                result.get_js_value.return_value.to_json.return_value = json.dumps(value)
                app.DirGroupWindow.on_error_log_request(window, None, result)
                return window.send_to_ui.call_args.args

            callback, state = request({"action": "record", "kind": "directory", "target": "/missing", "message": "not found"})
            self.assertEqual(callback, "receiveErrorLog")
            self.assertEqual(state["unconfirmed"], 1)
            self.assertEqual(ErrorLog(path).records[0]["target"], "/missing")
            _, state = request({"action": "confirm", "id": state["records"][0]["id"]})
            self.assertEqual(state["unconfirmed"], 0)
            with patch("error_log.os.replace", side_effect=OSError("disk full")):
                _, state = request({"action": "record", "kind": "open", "target": "/x", "message": "denied"})
                self.assertIn("disk full", state["saveError"])
            _, state = request({"action": "retry"})
            self.assertIsNone(state["saveError"])
            self.assertEqual(ErrorLog(path).unconfirmed, 1)

    def test_app_handler_rejects_invalid_records(self):
        with tempfile.TemporaryDirectory() as directory:
            window = Mock(error_log=ErrorLog(Path(directory) / "errors.json"))
            result = Mock()
            result.get_js_value.return_value.to_json.return_value = json.dumps(
                {"action": "record", "kind": "arbitrary", "target": "/x", "message": "bad"})
            app.DirGroupWindow.on_error_log_request(window, None, result)
            self.assertEqual(window.error_log.records, [])
            window.send_to_ui.assert_not_called()

    def test_app_handler_records_external_processing_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "errors.json"
            window = Mock(error_log=ErrorLog(path))
            result = Mock()
            result.get_js_value.return_value.to_json.return_value = json.dumps(
                {"action": "record", "kind": "external", "target": "/gone", "message": "not found"})
            app.DirGroupWindow.on_error_log_request(window, None, result)
            record = ErrorLog(path).records[0]
            self.assertEqual((record["kind"], record["target"], record["message"]),
                             ("external", "/gone", "not found"))
            self.assertEqual(window.send_to_ui.call_args.args[1]["unconfirmed"], 1)


if __name__ == "__main__":
    unittest.main()
