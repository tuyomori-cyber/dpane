import copy
import hashlib
import json
import unittest

import installation_operation as operation


PARENT = '/home/test/.local/lib/dpane'
FORWARDER = '/home/test/.local/bin'
HASH = 'a' * 64


def inventory(name='payload'):
    return {name: {'type': 'file', 'mode': 0o700, 'sha256': HASH}}


def record(kind='install'):
    return {'format': operation.FORMAT, 'schema': 1, 'operation': kind,
            'parent': PARENT, 'forwarder_dir': FORWARDER,
            'contract': {'schema': 1, 'entry_format': 1, 'record_format': 1, 'payload_abi': 1,
                         'version': '1.0', 'entry_files': inventory('dpane-entry')},
            'runtime_files': inventory(), 'retained': {},
            'forwarder': {'name': 'dpane', 'mode': 0o700, 'sha256': HASH},
            'config_directory': '/home/test/.config/dpane', 'mime_recovery': None,
            'prune': None, 'uninstall': None,
            'previous': None if kind == 'install' else {'sha256': HASH}}


class OperationRecordTests(unittest.TestCase):
    def test_parse_and_exact_previous_digest(self):
        value = record()
        data = json.dumps(value, sort_keys=True).encode()
        self.assertEqual(operation.parse(data, parent=PARENT, forwarder_dir=FORWARDER), value)
        self.assertEqual(operation.previous_digest(b'prior'), hashlib.sha256(b'prior').hexdigest())

    def test_rejects_ambiguous_or_incomplete_or_wrong_fixed_location(self):
        for change in (
                lambda value: value.pop('mime_recovery'),
                lambda value: value.update(parent='/elsewhere'),
                lambda value: value.update(config_directory=None),
                lambda value: value['forwarder'].update(mode=True),
                lambda value: value['runtime_files'].update({'../escape': inventory()['payload']})):
            value = record()
            change(value)
            with self.subTest(change=change), self.assertRaises(operation.OperationRecordError):
                operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        duplicate = b'{"format":"x","format":"y"}'
        with self.assertRaises(operation.OperationRecordError):
            operation.parse(duplicate, parent=PARENT, forwarder_dir=FORWARDER)

    def test_mime_reference_binds_gio_target_and_two_snapshots(self):
        value = record('update')
        value['mime_recovery'] = {'schema': 1, 'target_directory': '/home/test/.config',
                                  'file_name': 'mimeapps.list', 'before_sha256': HASH,
                                  'applied_sha256': 'b' * 64}
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        value['mime_recovery']['file_name'] = 'other.list'
        with self.assertRaises(operation.OperationRecordError):
            operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)

    def test_prune_and_uninstall_require_their_exact_owned_lists(self):
        value = record('prune')
        value['prune'] = {'version': '0.9', 'files': inventory('old')}
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        value['retained'] = {'0.9': inventory('old')}
        with self.assertRaises(operation.OperationRecordError):
            operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        value['retained'] = {}
        value['prune']['files'] = inventory('changed')
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        value = record('uninstall')
        value['uninstall'] = {'versions': {'1.0': inventory()},
                              'entry_files': value['contract']['entry_files'],
                              'forwarder': value['forwarder']}
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)


if __name__ == '__main__':
    unittest.main()
