import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import trash_operations as trash


class TrashOperationsTests(unittest.TestCase):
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
