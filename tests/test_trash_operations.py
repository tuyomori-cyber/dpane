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


if __name__ == '__main__':
    unittest.main()
