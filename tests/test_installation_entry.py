import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import installation_entry
import installation_launch
import installation_contract


class EntryValidationTests(unittest.TestCase):
    def setUp(self):
        # Some sandbox environments map the host root directory to another
        # uid. Preserve all stat fields while representing that ancestor as root.
        real_fstat, real_stat = os.fstat, os.stat
        root_info = real_stat('/')
        class RootStat:
            def __init__(self, info):
                self.info = info
            def __getattr__(self, name):
                return 0 if name == 'st_uid' else getattr(self.info, name)
        def normalize(info):
            if root_info.st_uid not in (0, os.getuid()) and info.st_uid == root_info.st_uid:
                return RootStat(info)
            return info
        fstat_patch = patch.object(os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat_patch.start()
        stat_patch.start()
        self.addCleanup(fstat_patch.stop)
        self.addCleanup(stat_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bundle = self.base / 'entry'
        self.bundle.mkdir(mode=0o700)
        (self.bundle / 'dpane-entry').write_text('entry')
        (self.bundle / 'dpane-entry').chmod(0o700)
        (self.bundle / 'support.py').write_text('support')
        (self.bundle / 'support.py').chmod(0o600)
        fd = os.open(self.bundle, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.expected = installation_launch._manifest(fd)
        finally:
            os.close(fd)

    def test_accepts_matching_bundle_and_refuses_changed_extra_or_missing(self):
        installation_entry.validate_entry_bundle(self.bundle, self.expected)
        support = self.bundle / 'support.py'
        support.write_text('changed')
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_entry_bundle(self.bundle, self.expected)
        support.write_text('support')
        (self.bundle / 'unexpected').touch()
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_entry_bundle(self.bundle, self.expected)
        (self.bundle / 'unexpected').unlink()
        support.unlink()
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_entry_bundle(self.bundle, self.expected)

    def test_recorded_entry_rejects_incompatible_contract_and_modified_bundle(self):
        record = {'schema': installation_contract.SCHEMA,
                  'entry_format': installation_contract.ENTRY_FORMAT,
                  'record_format': installation_contract.RECORD_FORMAT,
                  'payload_abi': installation_contract.PAYLOAD_ABI,
                  'version': '1.0', 'entry_files': self.expected}
        installation_entry.validate_recorded_entry(self.bundle, record)
        record['entry_format'] = 2
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_recorded_entry(self.bundle, record)
        record['entry_format'] = 1
        (self.bundle / 'support.py').write_text('modified')
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_recorded_entry(self.bundle, record)

    def test_refuses_link_and_replacement_during_scan(self):
        support = self.bundle / 'support.py'
        support.unlink()
        support.symlink_to(self.bundle / 'dpane-entry')
        with self.assertRaises(installation_entry.EntryError):
            installation_entry.validate_entry_bundle(self.bundle, self.expected)
        support.unlink()
        support.write_text('support')
        support.chmod(0o600)
        original = installation_launch._manifest
        def replace(fd):
            result = original(fd)
            self.bundle.rename(self.base / 'old-entry')
            self.bundle.mkdir(mode=0o700)
            return result
        with patch.object(installation_launch, '_manifest', side_effect=replace):
            with self.assertRaises(installation_entry.EntryError):
                installation_entry.validate_entry_bundle(self.bundle, self.expected)


if __name__ == '__main__':
    unittest.main()
