import queue
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
import external_batch_validation
import external_targets
import external_requests


class BatchValidationTests(unittest.TestCase):
    def test_slow_batch_keeps_fifo_and_does_not_block_submit(self):
        started, release = threading.Event(), threading.Event()
        delivery = queue.Queue()
        outputs = []

        def validate(value, _cwd):
            if value == "slow":
                started.set()
                if not release.wait(3):
                    raise TimeoutError("test did not release validator")
            return external_targets.TargetResult(value, "/" + value, None)

        validator = external_batch_validation.BatchValidator(
            lambda *args: delivery.put(args), max_waiting=1, validate=validate)
        self.assertTrue(validator.submit(["slow"], Path("/tmp"), lambda result: outputs.append(result.results[0].argument)))
        self.assertTrue(started.wait(2))
        self.assertTrue(validator.submit(["fast"], Path("/tmp"), lambda result: outputs.append(result.results[0].argument)))
        self.assertFalse(validator.submit(["overflow"], Path("/tmp"), lambda result: None))
        self.assertEqual(validator.pending_count(), 2)
        release.set()
        for _ in range(2):
            function, *arguments = delivery.get(timeout=3)
            function(*arguments)
        self.assertEqual(outputs, ["slow", "fast"])
        self.assertEqual(validator.pending_count(), 0)

    def test_validation_exception_is_reported_and_next_batch_continues(self):
        delivery = queue.Queue()
        outputs = []

        def validate(value, _cwd):
            if value == "bad":
                raise OSError("test failure")
            return external_targets.TargetResult(value, "/good", None)

        validator = external_batch_validation.BatchValidator(lambda *args: delivery.put(args), validate=validate)
        validator.submit(["bad"], Path("/tmp"), outputs.append)
        validator.submit(["good"], Path("/tmp"), outputs.append)
        for _ in range(2):
            function, *arguments = delivery.get(timeout=3)
            function(*arguments)
        self.assertIn("test failure", outputs[0].error)
        self.assertEqual(outputs[1].results[0].path, "/good")

    def test_batch_completion_delivers_paths_and_failures(self):
        application = Mock()
        application.external_requests = external_requests.ExternalRequests(2, 1)
        window = application.props.active_window
        command = Mock()
        batch = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult("one", "/one", None),
            external_targets.TargetResult("missing", None, "not found"),
        ])
        app.DirGroupApplication.finish_external_batch(application, command, batch)
        self.assertEqual(application.external_requests.pending_count(), 1)
        application.start_external_requests.assert_called_once_with()
        self.assertEqual(window.record_external_errors.call_args.args[0], batch.results[1:])
        command.set_exit_status.assert_called_once_with(1)

    def test_capacity_refusal_is_recorded_and_returns_one(self):
        application = Mock()
        application.external_requests = external_requests.ExternalRequests(1, 1)
        command = Mock()
        batch = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult("one", "/one", None),
            external_targets.TargetResult("two", "/two", None),
        ])
        app.DirGroupApplication.finish_external_batch(application, command, batch)
        self.assertEqual(application.external_requests.pending_count(), 1)
        errors = application.props.active_window.record_external_errors.call_args.args[0]
        self.assertEqual(errors[0].argument, "two")
        command.set_exit_status.assert_called_once_with(1)

    def test_completion_starts_waiting_request_and_ignores_duplicate(self):
        application = Mock()
        application.external_requests = external_requests.ExternalRequests(2, 1)
        first, second = application.external_requests.accept_batch(["/one", "/two"], "cli")
        with patch.object(app.threading, "Thread") as factory:
            app.DirGroupApplication.start_external_requests(application)
            self.assertEqual(factory.call_args.kwargs["args"], (first,))
            application.start_external_requests.side_effect = lambda: app.DirGroupApplication.start_external_requests(application)
            app.DirGroupApplication.finish_external_request(application, first.sequence)
            self.assertEqual(factory.call_args.kwargs["args"], (second,))
            app.DirGroupApplication.finish_external_request(application, first.sequence)
            self.assertEqual(application.external_requests.pending_count(), 1)

    def test_listing_work_dispatches_result_and_handles_exception(self):
        application = Mock()
        request = external_requests.Request(1, "/one", "cli")
        with patch.object(app, "list_directory", return_value={"path": "/one", "entries": []}), patch.object(app.GLib, "idle_add") as dispatch:
            app.DirGroupApplication._load_external_request(application, request)
            self.assertEqual(dispatch.call_args.args[1:], (request, {"path": "/one", "entries": []}))
        with patch.object(app, "list_directory", side_effect=OSError("test")), patch.object(app.GLib, "idle_add") as dispatch:
            app.DirGroupApplication._load_external_request(application, request)
            self.assertIn("test", dispatch.call_args.args[2]["error"])

    def test_slow_external_listing_does_not_block_owner(self):
        started, release = threading.Event(), threading.Event()
        delivered = queue.Queue()
        application = Mock()
        application.external_requests = external_requests.ExternalRequests(1, 1)
        application.external_requests.accept_batch(["/slow"], "cli")
        application._load_external_request.side_effect = lambda request: app.DirGroupApplication._load_external_request(application, request)
        def slow_listing(_path):
            started.set()
            if not release.wait(3):
                raise TimeoutError("test did not release listing")
            return {"path": "/slow", "entries": []}
        with patch.object(app, "list_directory", side_effect=slow_listing), patch.object(app.GLib, "idle_add", side_effect=lambda *args: delivered.put(args)):
            try:
                app.DirGroupApplication.start_external_requests(application)
                self.assertTrue(started.wait(2))
                self.assertEqual(application.external_requests.pending_count(), 1)
                self.assertTrue(delivered.empty())
            finally:
                release.set()
            args = delivered.get(timeout=3)
            self.assertEqual(args[2]["path"], "/slow")

    def test_close_with_validation_in_progress_requires_confirmation(self):
        window = Mock()
        window.file_operation_busy = False
        window.get_application.return_value.batch_validator.pending_count.return_value = 1
        window.run_modal_dialog.side_effect = lambda dialog: dialog.run()
        for answer, blocked in ((app.Gtk.ResponseType.NO, True), (app.Gtk.ResponseType.YES, False)):
            with self.subTest(answer=answer), patch.object(app.Gtk, "MessageDialog") as factory:
                dialog = factory.return_value
                dialog.run.return_value = answer
                self.assertEqual(app.DirGroupWindow.on_window_delete(window, None, None), blocked)
                dialog.set_default_response.assert_called_once_with(app.Gtk.ResponseType.NO)
                dialog.destroy.assert_called_once()

    def test_close_with_accepted_work_requires_confirmation(self):
        window = Mock()
        window.file_operation_busy = False
        window.get_application.return_value.batch_validator.pending_count.return_value = 0
        window.get_application.return_value.external_requests.pending_count.return_value = 1
        window.run_modal_dialog.side_effect = lambda dialog: dialog.run()
        with patch.object(app.Gtk, "MessageDialog") as factory:
            factory.return_value.run.return_value = app.Gtk.ResponseType.NO
            self.assertTrue(app.DirGroupWindow.on_window_delete(window, None, None))
            factory.return_value.set_default_response.assert_called_once_with(app.Gtk.ResponseType.NO)


if __name__ == "__main__":
    unittest.main()
