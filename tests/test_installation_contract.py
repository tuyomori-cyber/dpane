import copy
import unittest

import installation_contract as contract


def sample(version='1.0'):
    return {'schema': 1, 'entry_format': 1, 'record_format': 1, 'payload_abi': 1,
            'version': version,
            'entry_files': {'dpane-entry': {'type': 'file', 'mode': 0o700, 'sha256': 'a' * 64}}}


class ContractTests(unittest.TestCase):
    def test_candidate_requirements_are_explicit_and_match_requested_version(self):
        value = {'schema': 1, 'entry_format': 1, 'record_format': 1,
                 'payload_abi': 1, 'admin_format': 1, 'version': '1.1'}
        self.assertEqual(contract.validate_candidate_requirements(value, '1.1'), value)
        for field in value:
            missing = dict(value)
            del missing[field]
            with self.subTest(missing=field), self.assertRaises(contract.ContractError):
                contract.validate_candidate_requirements(missing, '1.1')
        for field in ('schema', 'entry_format', 'record_format', 'payload_abi', 'admin_format'):
            for bad in (2, True, '1'):
                invalid = dict(value, **{field: bad})
                with self.subTest(field=field, bad=bad), self.assertRaises(contract.ContractError):
                    contract.validate_candidate_requirements(invalid, '1.1')
        for invalid in (dict(value, version='1.0'), dict(value, unknown=1)):
            with self.assertRaises(contract.ContractError):
                contract.validate_candidate_requirements(invalid, '1.1')

    def test_update_keeps_entry_and_rejects_unsupported_formats_before_use(self):
        before, after = sample(), sample('1.1')
        contract.validate_update(before, after)
        for field in ('schema', 'entry_format', 'record_format', 'payload_abi'):
            for bad in (0, 2, True, '1'):
                invalid = copy.deepcopy(after)
                invalid[field] = bad
                with self.subTest(field=field, bad=bad), self.assertRaises(contract.ContractError):
                    contract.validate_update(before, invalid)
        after['entry_files']['dpane-entry']['sha256'] = 'b' * 64
        with self.assertRaises(contract.ContractError):
            contract.validate_update(before, after)
        with self.assertRaises(contract.ContractError):
            contract.validate_update(before, sample())

    def test_rejects_ambiguous_inventory_and_unsafe_names(self):
        for name in ('', '/absolute', '../outside', 'dir/../file', 'dir//file', 'nul\0name'):
            value = sample()
            value['entry_files'] = {name: {'type': 'file', 'mode': 0o700, 'sha256': 'a' * 64}}
            with self.subTest(name=name), self.assertRaises(contract.ContractError):
                contract.validate(value)
        for change in ({'type': 'symlink', 'mode': 0o700},
                       {'type': 'file', 'mode': 0o722, 'sha256': 'a' * 64},
                       {'type': 'file', 'mode': True, 'sha256': 'a' * 64},
                       {'type': 'file', 'mode': 0o700, 'sha256': 'invalid'}):
            value = sample()
            value['entry_files']['dpane-entry'] = change
            with self.subTest(change=change), self.assertRaises(contract.ContractError):
                contract.validate(value)

    def test_version_and_unknown_fields_are_rejected(self):
        for value in ('', '../x', '1.staging', 'a/b', 1):
            invalid = sample(value)
            with self.subTest(version=value), self.assertRaises(contract.ContractError):
                contract.validate(invalid)
        invalid = sample()
        invalid['unknown'] = True
        with self.assertRaises(contract.ContractError):
            contract.validate(invalid)


if __name__ == '__main__':
    unittest.main()
