"""Q4 isolated prune using the Q2 journal and a real retained tree."""
import json
import os
import unittest
from unittest.mock import patch

import installation_launch as launch
import installation_registry as registry
import tests.test_installation_registry as registry_tests
from tests.test_installation_operation import record
from tests.experiments import rebind_journal as journal, rebind_prune as prune, rebind_prune_operation as operation


class JournalPruneTests(unittest.TestCase):
    setUp = registry_tests.RegistryTests.setUp

    def run_prune(self, *, fail_c1=False):
        versions = self.home / 'versions'
        versions.mkdir(mode=0o700)
        old = versions / '1.0'
        old.mkdir(mode=0o700)
        (old / 'data').write_bytes(b'owned')
        (old / 'data').chmod(0o600)
        versions_fd = os.open(versions, launch.DIR_FLAGS)
        self.addCleanup(os.close, versions_fd)
        root_fd = os.open(old, launch.DIR_FLAGS)
        try:
            files = launch._manifest(root_fd)
        finally:
            os.close(root_fd)
        marker = old / launch.MARKER
        marker.write_text(json.dumps({'schema': 1, 'version': '1.0', 'files': files}))
        marker.chmod(0o600)
        current = record('update')
        current['contract'] = dict(current['contract'], version='1.1')
        current['retained'] = {'1.0': files}
        # A stable schema 8 state includes a historical seal reference. It is
        # intentionally inert when no J remains, as specified for Q2.
        current['mime_recovery'] = {'schema': 8, 'format': 'dpane-current-rebind',
                                    'state': 'none', 'target_directory': '/home/test/.config',
                                    'file_name': 'mimeapps.list', 'registration': None, 'default': None, 'candidate': None,
                                    'seal': {'name': registry.REBIND_SEAL, 'sha256': 'a' * 64,
                                             'identity': [1, 1]}}
        with registry.initialize():
            pass
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            h.create(registry.COMMITTED, journal._encode(current))
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            def verify(phase, _):
                return old.is_dir() if phase in ('before', 'resume-prune') else not old.exists()
            operation.begin(h, versions_fd, '1.0', lambda: None, verify)
            original = os.unlink
            def interrupt(name, *args, **kwargs):
                original(name, *args, **kwargs)
                raise OSError('interruption after first removal')
            with patch.object(prune.os, 'unlink', side_effect=interrupt):
                with self.assertRaises(OSError):
                    operation.resume(h, versions_fd, lambda: None, verify)
            self.assertTrue(old.exists())
        # Reopen the management area and re-read the saved operation, without
        # carrying an in-memory record across the simulated interruption.
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            if fail_c1:
                real_replace, real_fsync = os.replace, os.fsync
                replaced = False
                def replace_then_mark(*args, **kwargs):
                    nonlocal replaced
                    real_replace(*args, **kwargs)
                    if args[0] == registry.TRANSITION:
                        replaced = True
                def fail_sync(fd):
                    if replaced and fd == h.registry:
                        raise OSError('failed C1 directory sync')
                    return real_fsync(fd)
                with patch.object(journal.os, 'replace', side_effect=replace_then_mark), \
                     patch.object(journal.os, 'fsync', side_effect=fail_sync):
                    with self.assertRaises(journal.RebindError):
                        operation.resume(h, versions_fd, lambda: None, verify)
            else:
                operation.resume(h, versions_fd, lambda: None, verify)
        with registry.acquire(mime_recovery=True, rebind_recovery=True) as h:
            if fail_c1:
                operation.resume(h, versions_fd, lambda: None, verify)
            self.assertFalse(old.exists())
            completed = json.loads(h.read(registry.COMMITTED)[0])
            self.assertEqual(completed['retained'], {})
            self.assertEqual(completed['prune']['version'], '1.0')
            self.assertEqual(h.mime_names(), set())

    def test_interrupted_prune_resumes_and_commits_current_state(self):
        self.run_prune()

    def test_prune_c1_sync_failure_resumes_after_actual_deletion(self):
        self.run_prune(fail_c1=True)
