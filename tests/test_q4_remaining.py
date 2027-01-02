"""Q4 inventory gaps: focused tests, without repeating accepted cases."""
import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import trash_operations as trash
import app
import external_batch_validation
import external_requests
import external_targets
import file_operations


class RemainingTrashTests(unittest.TestCase):
    def entry(self, name):
        return trash.Entry(Mock(), ('identity',), name, '', '')

    def test_trash_uri_rejected_by_normal_operation_requests(self):
        for action in ('copy', 'cut', 'rename', 'trash', 'drag_copy'):
            with self.subTest(action=action):
                window = Mock()
                window.file_operation_busy = False
                window.file_clipboard = None
                result = Mock()
                result.get_js_value.return_value.to_json.return_value = json.dumps({
                    'paneId': '1', 'action': action, 'paths': ['trash:///item'], 'path': '/tmp'})
                app.DirGroupWindow.on_file_operation_request(window, None, result)
                self.assertIn('error', window.send_to_ui.call_args.args[1])
                window.run_modal_dialog.assert_not_called()
                window.start_file_operation.assert_not_called()
                self.assertIsNone(window.file_clipboard)

    def test_trash_uri_rejected_by_normal_open_and_execute(self):
        window = Mock()
        for method in (app.DirGroupWindow.open_file, app.DirGroupWindow.execute_file):
            with self.subTest(method=method.__name__):
                result = method(window, 'trash:///item', False)
                self.assertIn('error', result)
                window.choose_app.assert_not_called()

    def test_trash_uri_rejected_as_normal_directory_and_destination(self):
        self.assertIn('error', app.list_directory('trash:///item'))
        with tempfile.TemporaryDirectory() as root:
            source = os.path.join(root, 'source')
            with open(source, 'wb') as stream:
                stream.write(b'dedicated')
            with self.assertRaises(ValueError):
                file_operations.create_entry('trash:///', 'new', False)
            with self.assertRaises(ValueError):
                file_operations.paste_target(Path(source), 'trash:///')
            with open(source, 'rb') as stream:
                self.assertEqual(stream.read(), b'dedicated')
            self.assertEqual(os.listdir(root), ['source'])

    def test_close_waits_for_unrelated_file_operation(self):
        window = Mock()
        window.trash_state = trash.TrashState()
        window.file_operation_busy = True
        with patch.object(app.Gtk, 'MessageDialog') as dialog:
            self.assertTrue(app.DirGroupWindow.on_window_delete(window, None, None))
        window.run_modal_dialog.assert_called_once_with(dialog.return_value)
        dialog.return_value.destroy.assert_called_once()
        window.destroy.assert_not_called()

    def test_unaccepted_external_does_not_stop_batch(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        state.start_next()
        application = Mock()
        application.props.active_window.trash_state = state
        command = Mock()
        batch = external_batch_validation.ValidatedBatch([], error='rejected')
        app.DirGroupApplication.finish_external_batch(application, command, batch)
        command.set_exit_status.assert_called_once_with(1)
        self.assertFalse(state.operation['stopping'])
        self.assertTrue(state.complete_one(operation, 'a', 'success', ''))
        self.assertEqual(state.start_next()[1], 'b')

    def test_accepted_batch_stops_before_delayed_external_listing(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        state.start_next()
        application = Mock()
        application.external_requests = external_requests.ExternalRequests(3, 1)
        window = application.props.active_window
        window.trash_state = state
        window.file_operation_busy = True
        window.trash_deferred_external = None
        batch = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult('first', '/first', None),
            external_targets.TargetResult('second', '/second', None)])
        app.DirGroupApplication.finish_external_batch(application, Mock(), batch)
        self.assertTrue(state.operation['stopping'])
        self.assertTrue(state.complete_one(operation, 'a', 'success', ''))
        # Listing delivery is deliberately absent here; stopping cannot wait for it.
        app.DirGroupWindow.advance_trash(window)
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['success', 'unstarted'])
        self.assertFalse(window.file_operation_busy)
        first = application.external_requests.start_next()
        self.assertEqual(first.path, '/first')
        application.external_requests.finish(first.sequence, None)
        second = application.external_requests.start_next()
        self.assertEqual(second.path, '/second')

    def test_operation_limit_independent_of_duplicates(self):
        state = trash.TrashState()
        generation = state.invalidate()
        entries = {str(i): self.entry(str(i)) for i in range(1001)}
        state.publish(generation, entries)
        with self.assertRaises(ValueError):
            state.begin(generation, list(entries))
        self.assertIsNone(state.operation)
        self.assertEqual(len(state.entries), 1001)

    def test_id_expiration_does_not_drop_running_completion(self):
        for action in ('refresh', 'leave', 'operation'):
            with self.subTest(action=action):
                state = trash.TrashState()
                old = state.invalidate()
                state.publish(old, {'a': self.entry('a'), 'b': self.entry('b')})
                if action == 'operation':
                    operation = state.begin(old, ['a', 'b'])
                    state.start_next()
                    state.stop()
                    self.assertTrue(state.complete_one(operation, 'a', 'success', ''))
                    state.start_next()
                    self.assertEqual([i['status'] for i in state.results[0]['items']],
                                     ['success', 'unstarted'])
                else:
                    state.invalidate() if action == 'refresh' else state.stop()
                with self.assertRaises(ValueError):
                    state.begin(old, ['a'])
                if action == 'operation':
                    with self.assertRaises(ValueError):
                        state.begin(state.generation, ['b'])

    def test_invalid_original_paths_rejected_before_move(self):
        with tempfile.TemporaryDirectory() as root:
            for path in (b'', b'relative', b'/', b'/a/../b', b'/a\0b'):
                with self.subTest(path=path):
                    identity = ('id', 'fs', 1, path, False, None)
                    source = Mock()
                    entry = trash.Entry(source, identity, 'item', '', '')
                    with patch.object(trash, 'snapshot', return_value=identity):
                        status, reason = trash.restore_one(entry)
                    self.assertEqual(status, 'failed')
                    self.assertTrue(reason)
                    source.move.assert_not_called()
                    source.delete.assert_not_called()
                    self.assertEqual(os.listdir(root), [])

    def test_restore_preflight_failures_report_reason_without_mutation(self):
        identity = ('id', 'fs', 1, b'/parent/item', False, None)
        cases = (
            ('missing attributes', None, '属性なし', None, '属性なし'),
            ('changed target', identity, '', ('different', 'fs', 1, b'/parent/item', False, None), '変更'),
            ('missing parent', identity, '', identity, 'parent missing'),
            ('access denied', identity, '', identity, 'permission denied'),
            ('collision', identity, '', identity, 'collision'),
        )
        for name, saved, error, current, expected in cases:
            with self.subTest(name=name):
                source = Mock()
                entry = trash.Entry(source, saved, 'item', '', '', error)
                failure = None if name in ('missing attributes', 'changed target') else ValueError(expected)
                with patch.object(trash, 'snapshot', return_value=current), \
                     patch.object(trash, 'validate_destination', side_effect=failure), \
                     patch.object(trash.os, 'mkdir') as mkdir, \
                     patch.object(trash.os, 'makedirs') as makedirs:
                    status, reason = trash.restore_one(entry)
                self.assertEqual(status, 'failed')
                self.assertIn(expected, reason)
                source.move.assert_not_called()
                source.delete.assert_not_called()
                mkdir.assert_not_called()
                makedirs.assert_not_called()

    def test_actual_validation_failures_report_reason_and_preserve_dedicated_data(self):
        with tempfile.TemporaryDirectory() as root:
            source = Mock()
            target = os.path.join(root, 'existing')
            with open(target, 'wb') as stream:
                stream.write(b'keep')
            for path, expected in ((os.path.join(root, 'missing', 'item'), 'missing'),
                                   (target, '同名')):
                with self.subTest(path=path):
                    identity = ('id', 'fs', 1, os.fsencode(path), False, None)
                    with patch.object(trash, 'snapshot', return_value=identity):
                        status, reason = trash.restore_one(trash.Entry(source, identity, 'item', '', ''))
                    self.assertEqual(status, 'failed')
                    self.assertIn(expected, reason)
            identity = ('id', 'fs', 1, os.fsencode(os.path.join(root, 'new')), False, None)
            with patch.object(trash, 'snapshot', return_value=identity), \
                 patch.object(trash.os, 'lstat', side_effect=PermissionError('dedicated access denied')):
                status, reason = trash.restore_one(trash.Entry(source, identity, 'item', '', ''))
            self.assertEqual(status, 'failed')
            self.assertIn('dedicated access denied', reason)
            source.query_info.side_effect = FileNotFoundError('dedicated source gone')
            status, reason = trash.restore_one(trash.Entry(source, identity, 'item', '', ''))
            self.assertEqual(status, 'failed')
            self.assertIn('dedicated source gone', reason)
            source.move.assert_not_called()
            source.delete.assert_not_called()
            with open(target, 'rb') as stream:
                self.assertEqual(stream.read(), b'keep')
            self.assertEqual(os.listdir(root), ['existing'])

    def test_distinct_same_name_and_non_utf8_path_display(self):
        root = Mock()
        enumerator = root.enumerate_children.return_value
        infos = []
        for file_id, path in (('first', b'/tmp/name-\xff'), ('second', b'/tmp/name-\xff')):
            info = Mock()
            info.get_name.return_value = file_id
            info.get_display_name.return_value = os.fsdecode(b'name-\xfe')
            info.get_attribute_string.side_effect = lambda key, value=file_id: value if key == 'id::file' else ('fs' if key == 'id::filesystem' else None)
            info.get_attribute_file_path.return_value = os.fsdecode(path)
            info.get_file_type.return_value = trash.Gio.FileType.REGULAR
            info.get_is_symlink.return_value = False
            infos.append(info)
        enumerator.next_file.side_effect = infos + [None]
        with patch.object(trash.Gio.File, 'new_for_uri', return_value=root):
            entries, more = trash.enumerate_trash()
        self.assertFalse(more)
        self.assertEqual(len(entries), 2)
        self.assertEqual({entry.identity[0] for entry in entries.values()}, {'first', 'second'})
        self.assertEqual({entry.identity[3] for entry in entries.values()}, {b'/tmp/name-\xff'})
        self.assertEqual({entry.name for entry in entries.values()}, {r'name-\udcfe'})
        self.assertEqual({entry.original for entry in entries.values()}, {r'/tmp/name-\udcff'})


if __name__ == '__main__':
    unittest.main()
