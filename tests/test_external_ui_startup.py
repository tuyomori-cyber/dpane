import unittest
from unittest.mock import Mock, patch

import app
import external_targets


class ExternalUiStartupTests(unittest.TestCase):
    def test_requests_and_errors_wait_for_page_and_keep_order(self):
        window = Mock()
        window.external_ui_ready = False
        window.external_ui_failed = False
        window.external_ui_pending = []
        window.native_modal_depth = 0
        window.flush_external_ui.side_effect = lambda: app.DirGroupWindow.flush_external_ui(window)
        window.send_external_to_ui.side_effect = lambda callback, payload: app.DirGroupWindow.send_external_to_ui(window, callback, payload)
        error = external_targets.TargetResult("bad", None, "invalid")
        window.error_log.snapshot.return_value = {"unconfirmed": 1}
        app.DirGroupWindow.open_external_paths(window, ["/one"])
        app.DirGroupWindow.record_external_errors(window, [error])
        app.DirGroupWindow.open_external_paths(window, ["/two"])
        window.send_to_ui.assert_not_called()
        app.DirGroupWindow.on_external_ui_load_changed(window, None, app.WebKit2.LoadEvent.FINISHED)
        self.assertEqual(window.send_to_ui.call_args_list, [
            unittest.mock.call("openExternalPaths", ["/one"]),
            unittest.mock.call("receiveErrorLog", {"unconfirmed": 1}),
            unittest.mock.call("openExternalPaths", ["/two"]),
        ])
        self.assertEqual(window.external_ui_pending, [])
        app.DirGroupWindow.open_external_paths(window, ["/three"])
        self.assertEqual(window.send_to_ui.call_args.args, ("openExternalPaths", ["/three"]))

    def test_failed_page_load_does_not_consume_pending_requests(self):
        window = Mock()
        window.external_ui_ready = False
        window.external_ui_failed = False
        window.external_ui_pending = [("openExternalPaths", ["/one"])]
        window.external_ui_error_dialog = None
        window.native_modal_depth = 0
        window.flush_external_ui.side_effect = lambda: app.DirGroupWindow.flush_external_ui(window)
        with patch.object(app.Gtk, "MessageDialog") as factory:
            app.DirGroupWindow.on_external_ui_load_failed(window, None, None, "file:///ui", RuntimeError("error"))
            factory.return_value.show_all.assert_called_once()
            window.error_log.record.assert_called_once()
        app.DirGroupWindow.on_external_ui_load_changed(window, None, app.WebKit2.LoadEvent.FINISHED)
        window.send_to_ui.assert_not_called()
        self.assertEqual(len(window.external_ui_pending), 1)
        app.DirGroupWindow.on_external_ui_load_changed(window, None, app.WebKit2.LoadEvent.STARTED)
        app.DirGroupWindow.on_external_ui_load_changed(window, None, app.WebKit2.LoadEvent.FINISHED)
        window.send_to_ui.assert_called_once_with("openExternalPaths", ["/one"])

    def test_modal_dialog_defers_external_ui_until_return(self):
        window = Mock()
        window.native_modal_depth = 0
        window.external_ui_ready = True
        window.external_ui_pending = []
        window.flush_external_ui.side_effect = lambda: app.DirGroupWindow.flush_external_ui(window)
        dialog = Mock()
        def run():
            app.DirGroupWindow.send_external_to_ui(window, "openExternalRequest", {"sequence": 1})
            window.send_to_ui.assert_not_called()
            return app.Gtk.ResponseType.OK
        dialog.run.side_effect = run
        self.assertEqual(app.DirGroupWindow.run_modal_dialog(window, dialog), app.Gtk.ResponseType.OK)
        window.send_to_ui.assert_called_once_with("openExternalRequest", {"sequence": 1})
        self.assertEqual(window.native_modal_depth, 0)

    def test_failure_dialog_retry_and_close(self):
        window, dialog = Mock(), Mock()
        app.DirGroupWindow.on_external_ui_error_response(window, dialog, app.Gtk.ResponseType.YES)
        self.assertIsNone(window.external_ui_error_dialog)
        dialog.destroy.assert_called_once()
        window.web_view.reload.assert_called_once()
        app.DirGroupWindow.on_external_ui_error_response(window, dialog, app.Gtk.ResponseType.CLOSE)
        window.close.assert_called_once()

    def test_modal_exception_releases_delivery_guard(self):
        window, dialog = Mock(), Mock()
        window.native_modal_depth = 0
        window.external_ui_ready = True
        window.external_ui_pending = [("externalAccepted", 1)]
        window.flush_external_ui.side_effect = lambda: app.DirGroupWindow.flush_external_ui(window)
        dialog.run.side_effect = RuntimeError("dialog failed")
        with self.assertRaises(RuntimeError):
            app.DirGroupWindow.run_modal_dialog(window, dialog)
        self.assertEqual(window.native_modal_depth, 0)
        window.send_to_ui.assert_called_once_with("externalAccepted", 1)


if __name__ == "__main__":
    unittest.main()
