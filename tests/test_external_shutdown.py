import unittest
from unittest.mock import Mock, patch

import app


class ExternalShutdownTests(unittest.TestCase):
    def make_window(self, batches, requests):
        window = Mock()
        application = Mock()
        application.batch_validator.pending_count.return_value = batches
        application.external_requests.pending_count.return_value = requests
        application.shutting_down = False
        window.get_application.return_value = application
        window.file_operation_busy = False
        window.trash_state = app.trash_operations.TrashState()
        window.shutdown_dialog = None
        window.shutdown_confirmation = False
        window.update_shutdown_wait.side_effect = lambda: app.DirGroupWindow.update_shutdown_wait(window)
        return window, application

    def test_wait_stops_new_acceptance_and_exits_only_after_completion(self):
        window, application = self.make_window(1, 2)
        with patch.object(app.Gtk, "MessageDialog") as dialog, patch.object(app.GLib, "timeout_add"):
            self.assertTrue(app.DirGroupWindow.on_window_delete(window, None, None))
            self.assertTrue(application.shutting_down)
            dialog.return_value.format_secondary_text.assert_called_with("受付判定中: 1バッチ / 受付済み未完了: 2件")
            self.assertTrue(app.DirGroupWindow.update_shutdown_wait(window))
            window.destroy.assert_not_called()
            application.batch_validator.pending_count.return_value = 0
            application.external_requests.pending_count.return_value = 0
            self.assertFalse(app.DirGroupWindow.update_shutdown_wait(window))
            window.destroy.assert_called_once()

    def test_rejects_new_command_during_shutdown(self):
        application = Mock()
        application.shutting_down = True
        command = Mock()
        self.assertEqual(app.DirGroupApplication.do_command_line(application, command), 1)
        command.printerr_literal.assert_called_once()
        application.batch_validator.submit.assert_not_called()

    def test_abort_requires_confirmation(self):
        window, application = self.make_window(1, 1)
        application.get_dbus_connection.return_value = None
        window.shutdown_dialog = Mock()
        with patch.object(app.Gtk, "MessageDialog"):
            window.run_modal_dialog.return_value = app.Gtk.ResponseType.NO
            app.DirGroupWindow.on_shutdown_response(window, None, app.Gtk.ResponseType.CLOSE)
            window.destroy.assert_not_called()
            window.run_modal_dialog.return_value = app.Gtk.ResponseType.YES
            app.DirGroupWindow.on_shutdown_response(window, None, app.Gtk.ResponseType.CLOSE)
            window.destroy.assert_called_once()
            application.batch_validator.cancel_all.assert_called_once()

    def test_active_confirmation_does_not_close_automatically(self):
        window, _ = self.make_window(0, 0)
        window.shutdown_dialog = Mock()
        window.shutdown_confirmation = True
        self.assertTrue(app.DirGroupWindow.update_shutdown_wait(window))
        window.destroy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
