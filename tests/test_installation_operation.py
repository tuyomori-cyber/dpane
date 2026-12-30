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
    def test_maintenance_deltas_replay_exact_chain_and_reject_changes(self):
        def encode(value):
            return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        first = record('mime-change')
        first['retained'] = {'0.9': inventory('old')}
        original = encode(first)
        second = dict(first, operation='update', contract=dict(first['contract'], version='1.1'),
                      runtime_files=inventory('new'), retained={**first['retained'], '1.0': first['runtime_files']},
                      previous={'sha256': operation.previous_digest(original)})
        second_bytes = encode(second)
        third = dict(second, operation='prune', retained={'1.0': first['runtime_files']},
                     prune={'version': '0.9', 'files': first['retained']['0.9']},
                     previous={'sha256': operation.previous_digest(second_bytes)})
        third_bytes = encode(third)
        update = operation.describe_maintenance_delta(original, second_bytes, parent=PARENT, forwarder_dir=FORWARDER)
        prune = operation.describe_maintenance_delta(second_bytes, third_bytes, parent=PARENT, forwarder_dir=FORWARDER)
        self.assertEqual(operation.replay_maintenance_delta(original, update, parent=PARENT, forwarder_dir=FORWARDER),
                         second_bytes)
        self.assertEqual(operation.replay_maintenance_delta(second_bytes, prune, parent=PARENT, forwarder_dir=FORWARDER),
                         third_bytes)
        for source, delta in ((original, prune), (second_bytes, update),
                              (original, dict(update, sha256='0' * 64)),
                              (second_bytes, dict(prune, version='1.0'))):
            with self.subTest(delta=delta['operation']), self.assertRaises(operation.OperationRecordError):
                operation.replay_maintenance_delta(source, delta, parent=PARENT, forwarder_dir=FORWARDER)
        with self.assertRaises(operation.OperationRecordError):
            operation.describe_maintenance_delta(original, second_bytes.rstrip(), parent=PARENT, forwarder_dir=FORWARDER)

    def test_maintenance_observation_binds_all_unchanged_fields(self):
        source = record('mime-change')
        source['mime_recovery'] = {'schema': 2, 'target_directory': '/home/test/.config',
                                  'file_name': 'mimeapps.list', 'before_sha256': HASH,
                                  'applied_sha256': 'b' * 64, 'metadata_sha256': 'c' * 64}
        source['retained'] = {'0.9': inventory('old')}
        raw = json.dumps(source, sort_keys=True).encode()
        updated = dict(source, operation='update',
                       contract=dict(source['contract'], version='1.1'),
                       runtime_files=inventory('new'),
                       retained={**source['retained'], '1.0': source['runtime_files']},
                       previous={'sha256': operation.previous_digest(raw)})
        pruned = dict(source, operation='prune', retained={},
                      prune={'version': '0.9', 'files': inventory('old')},
                      previous={'sha256': operation.previous_digest(raw)})
        for candidate in (updated, pruned):
            data = json.dumps(candidate, sort_keys=True).encode()
            self.assertEqual(operation.observe_maintenance_transition(
                raw, data, parent=PARENT, forwarder_dir=FORWARDER), candidate['operation'])
            for field, value in (('config_directory', '/home/test/.config/other'),
                                 ('mime_recovery', None), ('forwarder',
                                  {'name': 'dpane', 'mode': 0o700, 'sha256': 'f' * 64}),
                                 ('previous', {'sha256': HASH})):
                altered = dict(candidate, **{field: value})
                with self.subTest(operation=candidate['operation'], field=field), \
                        self.assertRaises(operation.OperationRecordError):
                    operation.observe_maintenance_transition(raw, json.dumps(altered).encode(),
                                                             parent=PARENT, forwarder_dir=FORWARDER)
        altered = copy.deepcopy(pruned)
        altered['prune']['files'] = inventory('different')
        with self.assertRaises(operation.OperationRecordError):
            operation.observe_maintenance_transition(raw, json.dumps(altered).encode(),
                                                     parent=PARENT, forwarder_dir=FORWARDER)
        with self.assertRaises(operation.OperationRecordError):
            operation.observe_maintenance_transition(raw + b' ', json.dumps(updated).encode(),
                                                     parent=PARENT, forwarder_dir=FORWARDER)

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

    def test_rebound_reference_requires_both_metadata_digests_and_phase(self):
        value = record('mime-change')
        value['mime_recovery'] = {'schema': 4, 'target_directory': '/home/test/.config',
                                  'file_name': 'mimeapps.list', 'before_sha256': HASH,
                                  'applied_sha256': 'b' * 64, 'metadata_sha256': 'c' * 64,
                                  'next_metadata_sha256': 'd' * 64, 'phase': 'rebound'}
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        for field, bad in (('next_metadata_sha256', 'invalid'), ('phase', 'unknown')):
            invalid = copy.deepcopy(value)
            invalid['mime_recovery'][field] = bad
            with self.subTest(field=field), self.assertRaises(operation.OperationRecordError):
                operation.validate(invalid, parent=PARENT, forwarder_dir=FORWARDER)

    def test_nested_default_reference_requires_all_digests(self):
        value = record('mime-change')
        value['mime_recovery'] = {'schema': 5, 'target_directory': '/home/test/.config',
            'file_name': 'mimeapps.list', 'before_sha256': HASH, 'applied_sha256': 'b' * 64,
            'metadata_sha256': 'c' * 64, 'default_prepare_sha256': 'd' * 64,
            'default_applied_sha256': 'e' * 64, 'default_metadata_sha256': 'f' * 64,
            'phase': 'default'}
        operation.validate(value, parent=PARENT, forwarder_dir=FORWARDER)
        for field in ('default_prepare_sha256', 'default_applied_sha256', 'default_metadata_sha256'):
            invalid = copy.deepcopy(value)
            invalid['mime_recovery'][field] = 'invalid'
            with self.subTest(field=field), self.assertRaises(operation.OperationRecordError):
                operation.validate(invalid, parent=PARENT, forwarder_dir=FORWARDER)
        restored = copy.deepcopy(value)
        restored['operation'] = 'mime-restore'
        restored['mime_recovery'].update(schema=6, phase='settings-restored',
                                          next_metadata_sha256='1' * 64)
        operation.validate(restored, parent=PARENT, forwarder_dir=FORWARDER)
        restored['mime_recovery']['phase'] = 'rebound'
        with self.assertRaises(operation.OperationRecordError):
            operation.validate(restored, parent=PARENT, forwarder_dir=FORWARDER)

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
