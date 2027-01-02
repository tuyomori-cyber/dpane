import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import trash_operations as trash


class TrashOperationsTests(unittest.TestCase):
    def test_enumeration_limit_and_missing_identity(self):
        for count in (0, 1000, 1001):
            with self.subTest(count=count):
                info = Mock()
                info.get_name.return_value = 'same'
                info.get_display_name.return_value = 'same'
                info.get_attribute_string.return_value = None
                enumerator = Mock()
                enumerator.next_file.side_effect = [info] * count + [None]
                root = Mock()
                root.enumerate_children.return_value = enumerator
                with patch.object(trash.Gio.File, 'new_for_uri', return_value=root):
                    entries, more = trash.enumerate_trash()
                self.assertEqual(len(entries), min(count, 1000))
                self.assertEqual(more, count > 1000)
                self.assertTrue(all(entry.identity is None for entry in entries.values()))
                enumerator.close.assert_called_once()

    def test_destination_rejects_collision_and_symlink_parent(self):
        with tempfile.TemporaryDirectory() as root:
            directory = os.fsencode(root)
            target = os.path.join(directory, b'item')
            trash.validate_destination(target)
            with open(target, 'wb') as stream:
                stream.write(b'keep')
            with self.assertRaises(ValueError):
                trash.validate_destination(target)
            os.symlink(directory, os.path.join(directory, b'link'))
            with self.assertRaises(ValueError):
                trash.validate_destination(os.path.join(directory, b'link', b'other'))
            with open(target, 'rb') as stream:
                self.assertEqual(stream.read(), b'keep')

    def test_changed_identity_never_moves(self):
        file = Mock()
        entry = trash.Entry(file, ('expected',), 'name', '', '')
        with patch.object(trash, 'snapshot', return_value=('changed',)):
            self.assertEqual(trash.restore_one(entry)[0], 'failed')
        file.move.assert_not_called()

    def test_missing_target_or_attributes_never_moves(self):
        file = Mock()
        entry = trash.Entry(file, ('expected',), 'name', '', '')
        file.query_info.side_effect = FileNotFoundError('gone')
        self.assertEqual(trash.restore_one(entry)[0], 'failed')
        file.move.assert_not_called()
        missing = trash.Entry(file, None, 'name', '', '', 'missing attributes')
        self.assertEqual(trash.restore_one(missing), ('failed', 'missing attributes'))
        file.move.assert_not_called()

    def test_missing_parent_and_denied_access_never_move(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.fsencode(os.path.join(root, 'missing', 'item'))
            identity = ('id', 'fs', 1, path, False, None)
            file = Mock()
            entry = trash.Entry(file, identity, 'name', '', '')
            with patch.object(trash, 'snapshot', return_value=identity):
                self.assertEqual(trash.restore_one(entry)[0], 'failed')
                with patch.object(trash.os, 'lstat', side_effect=PermissionError('denied')):
                    self.assertEqual(trash.restore_one(entry)[0], 'failed')
            file.move.assert_not_called()
            self.assertFalse(os.path.exists(os.path.join(root, 'missing')))

    def test_move_error_is_unknown(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.fsencode(os.path.join(root, 'item'))
            identity = ('id', 'fs', 1, path, False, None)
            file = Mock()
            file.move.side_effect = RuntimeError('failed')
            entry = trash.Entry(file, identity, 'name', '', '')
            with patch.object(trash, 'snapshot', return_value=identity):
                self.assertEqual(trash.restore_one(entry)[0], 'unknown')

    def test_false_move_is_unknown_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.fsencode(os.path.join(root, 'item'))
            identity = ('id', 'fs', 1, path, False, None)
            file = Mock()
            file.move.return_value = False
            entry = trash.Entry(file, identity, 'name', '', '')
            with patch.object(trash, 'snapshot', return_value=identity):
                self.assertEqual(trash.restore_one(entry)[0], 'unknown')
            flags = file.move.call_args.args[1]
            self.assertFalse(flags & trash.Gio.FileCopyFlags.OVERWRITE)
            self.assertTrue(flags & trash.Gio.FileCopyFlags.NO_FALLBACK_FOR_MOVE)


if __name__ == '__main__':
    unittest.main()


class TrashStateTests(unittest.TestCase):
    def entry(self, name):
        return trash.Entry(Mock(), ('identity',), name, '', '')

    def test_old_listing_and_duplicate_ids_are_rejected(self):
        state = trash.TrashState()
        old = state.invalidate()
        current = state.invalidate()
        self.assertTrue(state.publish(current, {'b': self.entry('b')}))
        self.assertFalse(state.publish(old, {'a': self.entry('a')}))
        with self.assertRaises(ValueError):
            state.begin(current, ['b', 'b'])
        with self.assertRaises(ValueError):
            state.begin(old, ['b'])
        self.assertIn('b', state.entries)

    def test_external_stops_after_running_item(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        self.assertEqual(state.start_next()[:2], (operation, 'a'))
        state.accept_external()
        self.assertTrue(state.complete_one(operation, 'a', 'success', ''))
        self.assertIsNone(state.start_next())
        self.assertEqual([item['status'] for item in state.results[0]['items']], ['success', 'unstarted'])
        with self.assertRaises(ValueError):
            state.begin(state.generation, ['b'])

    def test_unknown_stops_and_old_results_do_not_advance(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        state.start_next()
        self.assertFalse(state.complete_one(operation + 1, 'a', 'success', ''))
        self.assertTrue(state.complete_one(operation, 'a', 'unknown', 'error'))
        self.assertIsNone(state.start_next())
        self.assertEqual([item['status'] for item in state.results[0]['items']], ['unknown', 'unstarted'])

    def test_failure_continues_and_results_are_individually_acknowledged(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        state.start_next()
        state.complete_one(operation, 'a', 'failed', 'collision')
        self.assertEqual(state.start_next()[1], 'b')
        state.complete_one(operation, 'b', 'success', '')
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['failed', 'success'])
        generation = state.invalidate()
        state.publish(generation, {'c': self.entry('c')})
        second = state.begin(generation, ['c'])
        state.start_next()
        state.complete_one(second, 'c', 'success', '')
        state.start_next()
        state.acknowledge(operation)
        self.assertEqual([r['id'] for r in state.results], [second])

    def test_collision_continues_but_unknown_cancels_remaining(self):
        state = trash.TrashState()
        generation = state.invalidate()
        entries = {name: self.entry(name) for name in ('collision', 'unknown', 'last')}
        state.publish(generation, entries)
        operation = state.begin(generation, list(entries))
        state.start_next()
        state.complete_one(operation, 'collision', 'failed', 'collision')
        self.assertEqual(state.start_next()[1], 'unknown')
        state.complete_one(operation, 'unknown', 'unknown', 'cannot verify')
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['failed', 'unknown', 'unstarted'])
        self.assertEqual([i['reason'] for i in state.results[0]['items']], ['collision', 'cannot verify', ''])

    def test_invalid_identifiers_and_oversize_never_reserve(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a')})
        for ids in ([], ['missing'], ['a', 'a'], ['a'] * 1001, ['/client/uri']):
            with self.subTest(ids=ids[:2]), self.assertRaises(ValueError):
                state.begin(generation, ids)
            self.assertIsNone(state.operation)

    def test_stop_before_first_item_and_reject_late_completion(self):
        state = trash.TrashState()
        generation = state.invalidate()
        state.publish(generation, {'a': self.entry('a'), 'b': self.entry('b')})
        operation = state.begin(generation, ['a', 'b'])
        state.accept_external()
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['unstarted', 'unstarted'])
        self.assertFalse(state.complete_one(operation, 'a', 'success', ''))

    def test_stop_during_hundred_item_batch_preserves_running_result(self):
        state = trash.TrashState()
        generation = state.invalidate()
        entries = {str(i): self.entry(str(i)) for i in range(100)}
        state.publish(generation, entries)
        operation = state.begin(generation, list(entries))
        self.assertEqual(state.start_next()[1], '0')
        state.stop()
        self.assertIsNone(state.start_next())  # Still running, not yet finished.
        self.assertEqual(state.results, [])
        state.complete_one(operation, '0', 'success', '')
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['success'] + ['unstarted'] * 99)

    def test_external_after_next_item_starts_waits_for_that_item(self):
        state = trash.TrashState()
        generation = state.invalidate()
        entries = {name: self.entry(name) for name in ('a', 'b', 'c')}
        state.publish(generation, entries)
        operation = state.begin(generation, list(entries))
        state.start_next()
        state.complete_one(operation, 'a', 'success', '')
        self.assertEqual(state.start_next()[1], 'b')
        state.accept_external()
        self.assertIsNone(state.start_next())
        self.assertTrue(state.complete_one(operation, 'b', 'failed', 'collision'))
        self.assertIsNone(state.start_next())
        self.assertEqual([i['status'] for i in state.results[0]['items']], ['success', 'failed', 'unstarted'])
