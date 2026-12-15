import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_foundation as foundation
import installation_launch as launch
import installation_paths as paths
import installation_registry as registry
from tests.experiments.record_only_installation import RecordOnly, PrototypeError


class RecordOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / 'home'
        self.state = self.home / '.local/state'
        self.state.mkdir(parents=True)
        for directory in (self.home, self.home / '.local', self.state):
            directory.chmod(0o700)
        self.root = self.home / 'install'
        (self.root / 'versions').mkdir(parents=True, mode=0o700)
        self.root.chmod(0o700)
        self.source = self.home / 'payload'
        self.source.mkdir(mode=0o700)
        (self.source / 'app').write_text('first')
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid != 0 and mapped_uid != os.getuid() and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        for attr, func in (('fstat', lambda fd: normalize(real_fstat(fd))),
                           ('stat', lambda *a, **kw: normalize(real_stat(*a, **kw)))):
            item = patch.object(paths.os, attr, side_effect=func)
            item.start()
            self.addCleanup(item.stop)
        account = patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start()
        self.addCleanup(account.stop)
        fd = foundation.initialize()
        os.close(fd)
        with registry.initialize():
            pass
        self.instance = RecordOnly(self.root)
        self.area = self.state / registry.REGISTRY

    def initial(self):
        self.instance.install(self.source, '1.0')
        (self.source / 'app').write_text('second')

    def interrupted_resume(self, module, method, exit_code):
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import installation_paths as paths
from tests.experiments.record_only_installation import RecordOnly
real_fstat, real_stat = os.fstat, os.stat
mapped_uid = real_stat('/').st_uid
def normalize(info):
    if mapped_uid != 0 and mapped_uid != os.getuid() and info.st_uid == mapped_uid:
        values = list(info)
        values[4] = 0
        return os.stat_result(values)
    return info
paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
paths.os.fstat = lambda fd: normalize(real_fstat(fd))
paths.os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))
if sys.argv[3] == 'remove_tree':
    from tests.experiments.isolated_installation import _remove_tree_synced as target
else:
    target = getattr(os, sys.argv[3])
def stop(*args, **kwargs):
    target(*args, **kwargs)
    os._exit(int(sys.argv[4]))
with patch(sys.argv[2], side_effect=stop):
    RecordOnly(Path(sys.argv[1]) / 'install').resume()
'''
        result = subprocess.run([sys.executable, '-c', code, str(self.home), module,
                                 method, str(exit_code)], timeout=10)
        self.assertEqual(result.returncode, exit_code)

    def test_install_update_no_current_and_shared_lock(self):
        self.initial()
        self.assertEqual(self.instance.active(), '1.0')
        with registry.acquire(shared=True):
            with self.assertRaises(registry.RegistryError):
                self.instance.install(self.source, '1.1')
        self.instance.install(self.source, '1.1')
        self.assertEqual(self.instance.active(), '1.1')
        self.assertEqual(set(p.name for p in self.root.iterdir()), {'versions'})
        self.assertEqual((self.root / 'versions/1.0/app').read_text(), 'first')

    def test_runtime_holds_lock_for_entire_use_and_releases_after_exception(self):
        self.initial()
        with self.assertRaisesRegex(RuntimeError, 'test exit'):
            with self.instance.runtime() as target:
                self.assertEqual((target / 'app').read_text(), 'first')
                with self.assertRaises(registry.RegistryError):
                    self.instance.install(self.source, '1.1')
                raise RuntimeError('test exit')
        self.instance.install(self.source, '1.1')
        self.assertEqual(self.instance.active(), '1.1')

    def test_first_commit_interrupted_between_link_and_unlink_is_not_adopted(self):
        real_link = os.link
        def interrupt(*args, **kwargs):
            real_link(*args, **kwargs)
            raise OSError('first commit interrupted')
        with patch('installation_registry.os.link', side_effect=interrupt):
            with self.assertRaises(registry.RegistryError):
                self.instance.install(self.source, '1.0')
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        with self.assertRaises(registry.RegistryError):
            self.instance.active()
        with self.assertRaises(registry.RegistryError):
            self.instance.resume()

    def test_first_install_complete_stage_can_resume_but_partial_stage_cannot(self):
        with patch('tests.experiments.record_only_installation._sync_tree', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.install(self.source, '1.0')
        with self.assertRaises(PrototypeError):
            self.instance.active()
        staged = self.root / 'versions/1.0.staging/app'
        staged.write_text('partial')
        with self.assertRaises(PrototypeError):
            self.instance.resume()
        self.assertEqual(staged.read_text(), 'partial')
        staged.write_text('first')
        self.instance.resume()
        self.assertEqual(self.instance.active(), '1.0')

    def test_pending_complete_stage_requires_explicit_resume(self):
        self.initial()
        with patch('tests.experiments.record_only_installation._sync_tree', side_effect=OSError('sync')):
            with self.assertRaises(OSError):
                self.instance.install(self.source, '1.1')
        with self.assertRaises(PrototypeError):
            self.instance.active()
        self.assertTrue((self.area / 'operation.pending').exists())
        self.instance.resume()
        self.assertEqual(self.instance.active(), '1.1')
        self.assertTrue((self.root / 'versions/1.0/app').exists())

    def test_commit_replace_then_sync_failure_keeps_both_and_no_rollback(self):
        self.initial()
        original = os.fsync
        def fail_after_replace(fd):
            if (not (self.area / 'operation.pending').exists()
                    and (self.root / 'versions/1.1').exists()
                    and os.path.samefile('/proc/self/fd/' + str(fd), self.area)):
                raise OSError('injected post-replace registry sync failure')
            return original(fd)
        with patch('installation_registry.os.fsync', side_effect=fail_after_replace):
            with self.assertRaises(registry.RegistryError):
                self.instance.install(self.source, '1.1')
        self.assertFalse((self.area / 'operation.pending').exists())
        self.assertIn(b'1.1', (self.area / 'operation.committed').read_bytes())
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        self.assertTrue((self.root / 'versions/1.1/app').exists())
        # A later fresh acquire/read re-syncs the record and registry before use.
        self.assertEqual(self.instance.active(), '1.1')
        with self.assertRaises(PrototypeError):
            self.instance.resume()

    def test_unknown_and_changed_objects_are_preserved(self):
        self.initial()
        (self.root / 'versions/foreign').mkdir()
        with self.assertRaises(PrototypeError):
            self.instance.install(self.source, '1.1')
        self.assertTrue((self.root / 'versions/foreign').is_dir())
        (self.root / 'versions/1.0/app').write_text('changed')
        with self.assertRaises(PrototypeError):
            self.instance.active()
        self.assertEqual((self.root / 'versions/1.0/app').read_text(), 'changed')

    def test_recovery_killed_after_promotion_can_be_retried(self):
        self.initial()
        with patch('tests.experiments.record_only_installation._sync_tree', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.install(self.source, '1.1')
        self.interrupted_resume('tests.experiments.record_only_installation.os.rename', 'rename', 79)
        self.assertTrue((self.area / 'operation.pending').exists())
        self.instance.resume()
        self.assertEqual(self.instance.active(), '1.1')
        self.assertTrue((self.root / 'versions/1.0/app').exists())

    def test_recovery_killed_after_commit_replace_preserves_old_version(self):
        self.initial()
        with patch('tests.experiments.record_only_installation._sync_tree', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.install(self.source, '1.1')
        self.interrupted_resume('installation_registry.os.replace', 'replace', 78)
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        self.assertEqual(self.instance.active(), '1.1')

    def test_partial_stage_and_record_corruption_are_not_adopted(self):
        self.initial()
        with patch('tests.experiments.record_only_installation._sync_tree', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.install(self.source, '1.1')
        (self.root / 'versions/1.1.staging/app').write_text('partial')
        with self.assertRaises(PrototypeError):
            self.instance.resume()
        self.assertEqual((self.root / 'versions/1.1.staging/app').read_text(), 'partial')
        (self.area / 'operation.pending').write_text('{broken')
        with self.assertRaises(launch.LaunchError):
            self.instance.resume()
        self.assertTrue((self.root / 'versions/1.0/app').exists())

    def test_retired_ownership_cleanup_and_unknown_rejection(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        extra = self.root / 'versions/foreign'
        extra.mkdir()
        with self.assertRaises(PrototypeError):
            self.instance.active()
        with self.assertRaises(PrototypeError):
            self.instance.prune('1.0')
        extra.rmdir()
        (self.root / 'versions/1.0/app').write_text('changed')
        with self.assertRaises(PrototypeError):
            self.instance.prune('1.0')
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        (self.root / 'versions/1.0/app').write_text('first')
        self.instance.prune('1.0')
        self.assertFalse((self.root / 'versions/1.0').exists())
        self.assertEqual(self.instance.active(), '1.1')
        self.instance.install(self.source, '1.2')
        self.assertEqual(self.instance.active(), '1.2')

    def test_failed_resync_never_starts_cleanup(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        original = os.fsync
        def fail_record_sync(fd):
            if os.path.samefile('/proc/self/fd/' + str(fd), self.area / 'operation.committed'):
                raise OSError('committed record sync failed')
            return original(fd)
        with patch('installation_registry.os.fsync', side_effect=fail_record_sync):
            with self.assertRaises(registry.RegistryError):
                self.instance.prune('1.0')
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        self.assertFalse((self.area / 'operation.pending').exists())

    def test_partial_prune_is_explicitly_resumed_and_unknown_survivor_preserved(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        old = self.root / 'versions/1.0'
        def partial(root, allowed):
            (root / 'app').unlink()
            raise OSError('interrupted cleanup')
        with patch('tests.experiments.record_only_installation._remove_tree_synced', side_effect=partial):
            with self.assertRaises(OSError):
                self.instance.prune('1.0')
        self.assertEqual(self.instance.active(), '1.1')
        with self.assertRaises(PrototypeError):
            self.instance.install(self.source, '1.2')
        (old / 'unknown').write_text('keep')
        with self.assertRaises(PrototypeError):
            self.instance.active()
        with self.assertRaises(PrototypeError):
            self.instance.resume()
        self.assertEqual((old / 'unknown').read_text(), 'keep')
        (old / 'unknown').unlink()
        self.instance.resume()
        self.assertFalse(old.exists())
        self.assertEqual(self.instance.active(), '1.1')

    def test_cleanup_commit_sync_failure_stops_and_keeps_active(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        original = os.fsync
        def fail_after_cleanup_commit(fd):
            if (not (self.area / 'operation.pending').exists()
                    and not (self.root / 'versions/1.0').exists()
                    and os.path.samefile('/proc/self/fd/' + str(fd), self.area)):
                raise OSError('post-cleanup commit sync')
            return original(fd)
        with patch('installation_registry.os.fsync', side_effect=fail_after_cleanup_commit):
            with self.assertRaises(registry.RegistryError):
                self.instance.prune('1.0')
        self.assertEqual(self.instance.active(), '1.1')

    def test_prune_recovery_interrupted_after_deletion_retries(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        with patch('tests.experiments.record_only_installation._remove_tree_synced', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.prune('1.0')
        self.interrupted_resume('tests.experiments.record_only_installation._remove_tree_synced', 'remove_tree', 77)
        self.assertFalse((self.root / 'versions/1.0').exists())
        self.assertTrue((self.area / 'operation.pending').exists())
        self.assertEqual(self.instance.active(), '1.1')
        self.instance.resume()
        self.assertEqual(self.instance.active(), '1.1')

    def test_pending_prune_requires_intact_active_and_matching_record(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        with patch('tests.experiments.record_only_installation._remove_tree_synced', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.prune('1.0')
        self.assertEqual(self.instance.active(), '1.1')
        active = self.root / 'versions/1.1/app'
        active.write_text('changed')
        with self.assertRaises(PrototypeError):
            self.instance.active()
        active.write_text('second')
        pending = self.area / 'operation.pending'
        record = json.loads(pending.read_text())
        record['files'] = {}
        pending.write_text(json.dumps(record))
        with self.assertRaises(PrototypeError):
            self.instance.active()
        self.assertTrue((self.root / 'versions/1.0/app').exists())

    def test_pending_prune_launch_fails_if_record_sync_or_lock_fails(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        with patch('tests.experiments.record_only_installation._remove_tree_synced', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.prune('1.0')
        with registry.acquire():
            with self.assertRaises(registry.RegistryError):
                self.instance.active()
        original = os.fsync
        def fail(fd):
            if os.path.samefile('/proc/self/fd/' + str(fd), self.area / 'operation.committed'):
                raise OSError('sync failed')
            return original(fd)
        with patch('installation_registry.os.fsync', side_effect=fail):
            with self.assertRaises(registry.RegistryError):
                self.instance.active()

    def test_prune_resume_sync_failure_never_deletes_unverified_version(self):
        self.initial()
        self.instance.install(self.source, '1.1')
        with patch('tests.experiments.record_only_installation._remove_tree_synced', side_effect=OSError('stop')):
            with self.assertRaises(OSError):
                self.instance.prune('1.0')
        original = os.fsync
        def fail_record_sync(fd):
            if os.path.samefile('/proc/self/fd/' + str(fd), self.area / 'operation.committed'):
                raise OSError('resync failed')
            return original(fd)
        with patch('installation_registry.os.fsync', side_effect=fail_record_sync):
            with self.assertRaises(registry.RegistryError):
                self.instance.resume()
        self.assertTrue((self.root / 'versions/1.0/app').exists())
        self.assertTrue((self.area / 'operation.pending').exists())

    def test_update_each_fsync_failure_keeps_old_version(self):
        def execute(failure):
            case = RecordOnlyTests('runTest')
            case.setUp()
            try:
                case.initial()
                real_fsync = os.fsync
                count = 0
                def inject(fd):
                    nonlocal count
                    count += 1
                    if count == failure:
                        raise OSError('injected sync failure')
                    return real_fsync(fd)
                with patch('os.fsync', side_effect=inject):
                    if failure is None:
                        case.instance.install(case.source, '1.1')
                    else:
                        with self.assertRaises((OSError, registry.RegistryError, foundation.FoundationError)):
                            case.instance.install(case.source, '1.1')
                self.assertEqual((case.root / 'versions/1.0/app').read_text(), 'first')
                return count
            finally:
                case.doCleanups()
        total = execute(None)
        self.assertGreater(total, 5)
        for failure in range(1, total + 1):
            with self.subTest(sync=failure):
                execute(failure)

    def test_prune_each_fsync_failure_keeps_active_and_never_deletes_before_resync(self):
        from tests.experiments.isolated_installation import _remove_tree_synced
        def execute(failure):
            case = RecordOnlyTests('runTest')
            case.setUp()
            try:
                case.initial()
                case.instance.install(case.source, '1.1')
                real_fsync = os.fsync
                count = 0
                synced_record = synced_area = False
                def inject(fd):
                    nonlocal count, synced_record, synced_area
                    count += 1
                    if count == failure:
                        raise OSError('injected sync failure')
                    result = real_fsync(fd)
                    try:
                        if os.path.samefile('/proc/self/fd/' + str(fd), case.area / 'operation.committed'):
                            synced_record = True
                        if synced_record and os.path.samefile('/proc/self/fd/' + str(fd), case.area):
                            synced_area = True
                    except FileNotFoundError:
                        pass
                    return result
                def remove(root, allowed):
                    self.assertTrue(synced_record and synced_area)
                    return _remove_tree_synced(root, allowed)
                with patch('os.fsync', side_effect=inject), patch(
                        'tests.experiments.record_only_installation._remove_tree_synced', side_effect=remove):
                    if failure is None:
                        case.instance.prune('1.0')
                    else:
                        with self.assertRaises((OSError, registry.RegistryError, foundation.FoundationError)):
                            case.instance.prune('1.0')
                self.assertEqual((case.root / 'versions/1.1/app').read_text(), 'second')
                return count
            finally:
                case.doCleanups()
        total = execute(None)
        self.assertGreater(total, 5)
        for failure in range(1, total + 1):
            with self.subTest(sync=failure):
                execute(failure)


if __name__ == '__main__':
    unittest.main()
