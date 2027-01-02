import json
import unittest
from unittest.mock import Mock

import app
import trash_operations as trash


class TrashIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.window = Mock()
        self.window.trash_state = trash.TrashState()
        self.window.file_operation_busy = False
        self.window.trash_deferred_external = None
        self.entry = trash.Entry(Mock(), ('identity',), 'one', '/original', '')

    def request(self, payload):
        result = Mock()
        result.get_js_value.return_value.to_json.return_value = json.dumps(payload)
        app.DirGroupWindow.on_trash_request(self.window, None, result)

    def test_external_acceptance_rejects_late_confirmation(self):
        state = self.window.trash_state
        generation = state.invalidate()
        state.publish(generation, {'id': self.entry})
        state.accept_external()
        self.request({'action': 'restore', 'generation': generation, 'ids': ['id']})
        self.window.advance_trash.assert_not_called()
        self.assertFalse(self.window.file_operation_busy)
        self.assertEqual(self.window.send_to_ui.call_args.args[1]['type'], 'error')

    def test_old_confirmation_rejected_after_external_and_new_listing(self):
        state = self.window.trash_state
        old = state.invalidate()
        state.publish(old, {'old': self.entry})
        state.accept_external()
        state.external_pending = False
        current = state.invalidate()
        state.publish(current, {'new': self.entry})
        self.request({'action': 'restore', 'generation': old, 'ids': ['old']})
        self.assertIsNone(state.operation)
        self.assertEqual(list(state.entries), ['new'])
        self.window.advance_trash.assert_not_called()

    def test_busy_existing_operation_rejects_restore(self):
        state = self.window.trash_state
        generation = state.invalidate()
        state.publish(generation, {'id': self.entry})
        self.window.file_operation_busy = True
        self.request({'action': 'restore', 'generation': generation, 'ids': ['id']})
        self.window.advance_trash.assert_not_called()
        self.assertIsNone(state.operation)

    def test_restore_rejects_client_destination_and_uri(self):
        state = self.window.trash_state
        generation = state.invalidate()
        state.publish(generation, {'id': self.entry})
        for key in ('path', 'uri', 'destination'):
            with self.subTest(key=key):
                self.request({'action': 'restore', 'generation': generation,
                              'ids': ['id'], key: '/client/chosen'})
                self.window.advance_trash.assert_not_called()
                self.assertIsNone(state.operation)
                self.assertFalse(self.window.file_operation_busy)
                self.assertEqual(self.window.send_to_ui.call_args.args[1]['type'], 'error')

    def test_trash_uri_is_not_a_normal_file_selection(self):
        with self.assertRaises(ValueError):
            app.selected_entries(['trash:///item'])

    def test_stale_listing_cannot_publish(self):
        state = self.window.trash_state
        old = state.invalidate()
        current = state.invalidate()
        state.publish(current, {'new': self.entry})
        app.DirGroupWindow.finish_trash_listing(self.window, 1, old, {'old': self.entry}, False, None)
        self.assertEqual(list(state.entries), ['new'])
        self.window.send_to_ui.assert_not_called()

    def test_stale_listing_error_cannot_replace_new_listing(self):
        state = self.window.trash_state
        old = state.invalidate()
        current = state.invalidate()
        state.publish(current, {'new': self.entry})
        app.DirGroupWindow.finish_trash_listing(self.window, 1, old, {}, False, 'late failure')
        self.assertEqual(list(state.entries), ['new'])
        self.window.send_to_ui.assert_not_called()

    def test_close_stops_without_closing_or_aborting_running_item(self):
        state = self.window.trash_state
        generation = state.invalidate()
        state.publish(generation, {'id': self.entry})
        state.begin(generation, ['id'])
        state.start_next()
        self.assertTrue(app.DirGroupWindow.on_window_delete(self.window, None, None))
        self.assertTrue(state.operation['stopping'])
        self.assertIsNotNone(state.operation['running'])
        self.window.destroy.assert_not_called()

    def test_window_close_during_hundred_item_restore_does_not_close(self):
        state = self.window.trash_state
        generation = state.invalidate()
        entries = {str(i): self.entry for i in range(100)}
        state.publish(generation, entries)
        operation = state.begin(generation, list(entries))
        state.start_next()
        self.assertTrue(app.DirGroupWindow.on_window_delete(self.window, None, None))
        self.assertTrue(state.complete_one(operation, '0', 'success', ''))
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['success'] + ['unstarted'] * 99)
        self.window.destroy.assert_not_called()

    def test_accepted_external_waits_for_running_item_and_stops_rest(self):
        state = self.window.trash_state
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry, 'b': self.entry})
        operation = state.begin(generation, ['a', 'b'])
        state.start_next()
        state.accept_external()
        self.window.trash_deferred_external = ('request', 'listing')
        state.complete_one(operation, 'a', 'success', '')
        app.DirGroupWindow.advance_trash(self.window)
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['success', 'unstarted'])
        self.window.open_external_request.assert_called_once_with('request', 'listing')
        self.assertFalse(self.window.file_operation_busy)


if __name__ == '__main__':
    unittest.main()
