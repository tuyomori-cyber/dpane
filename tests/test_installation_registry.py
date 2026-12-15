import os
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_foundation as foundation
import installation_contract
import installation_entry
import installation_launch
import installation_paths
import installation_registry as registry
from tests.experiments.bound_installation_probe import BoundInstallation, BoundJournal, BoundJournalError
from tests.experiments.isolated_installation import IsolatedInstallationError, IsolatedInstaller


ROOT = Path(__file__).resolve().parents[1]


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.state = self.home / '.local/state'
        self.state.mkdir(parents=True)
        for path in (self.home, self.home / '.local', self.state):
            path.chmod(0o700)
        (self.home / 'data').mkdir(mode=0o700)
        # Model real root ownership for the sandbox's overflow-mapped system
        # ancestors while retaining real UID checks on temporary home entries.
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid != 0 and mapped_uid != os.getuid() and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_paths.os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start()
        stat_patch.start()
        self.addCleanup(fstat.stop)
        self.addCleanup(stat_patch.stop)
        account = patch.object(installation_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start()
        self.addCleanup(account.stop)
        fd = foundation.initialize()
        os.close(fd)
        self.area = self.state / registry.REGISTRY

    def test_fixed_location_and_lifetime_lock_ignore_xdg(self):
        with patch.dict(os.environ, {'HOME': '/unused', 'XDG_STATE_HOME': '/unused/state'}):
            with registry.initialize() as handle:
                handle.validate()
                self.assertTrue((self.area / registry.RECORD).is_file())
                with self.assertRaises(registry.RegistryError):
                    registry.acquire()
                with self.assertRaises(foundation.FoundationError):
                    foundation.acquire()
            with registry.acquire() as handle:
                handle.validate()
        fd = foundation.acquire()
        os.close(fd)

    def test_inspect_does_not_lock_create_or_modify_records(self):
        self.assertEqual(registry.inspect(), {'status': 'absent'})
        with registry.initialize() as handle:
            handle.create('operation.pending', b'test')
            record = self.area / 'operation.pending'
            before = (record.read_bytes(), record.stat().st_mtime_ns, sorted(p.name for p in self.area.iterdir()))
            snapshot = registry.inspect()
            after = (record.read_bytes(), record.stat().st_mtime_ns, sorted(p.name for p in self.area.iterdir()))
            self.assertEqual(before, after)
            self.assertEqual(snapshot['status'], 'present-unverified')
            self.assertIn('operation.pending', snapshot['entries'])
            self.assertEqual(snapshot['issues'], [])
            # The exclusive registry lock is still held; inspection took no lock.
            with self.assertRaises(registry.RegistryError):
                registry.acquire()

    def test_inspect_reports_unexpected_and_bad_operation_entry(self):
        with registry.initialize():
            pass
        (self.area / 'unknown').write_text('preserve')
        (self.area / 'operation.pending').symlink_to(self.home / 'missing')
        snapshot = registry.inspect()
        self.assertIn('unexpected:unknown', snapshot['issues'])
        self.assertIn('invalid:operation.pending', snapshot['issues'])
        self.assertEqual((self.area / 'unknown').read_text(), 'preserve')

    def test_shared_handles_coexist_and_cannot_write_or_allow_update(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'test')
        with registry.acquire(shared=True) as first, registry.acquire(shared=True) as second:
            self.assertEqual(first.read('operation.pending')[0], b'test')
            with self.assertRaises(registry.RegistryError):
                first.create('operation.committed', b'forbidden')
            with self.assertRaises(registry.RegistryError):
                second.remove('operation.pending', second.read('operation.pending'))
            with self.assertRaises(registry.RegistryError):
                registry.acquire()
        with registry.acquire() as handle:
            handle.remove('operation.pending', handle.read('operation.pending'))

    def test_existing_or_incomplete_area_is_never_adopted(self):
        self.area.mkdir(mode=0o700)
        with self.assertRaises(registry.RegistryError):
            registry.initialize()
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        self.assertEqual(list(self.area.iterdir()), [])

    def test_link_permissions_extra_entry_and_replacement_are_rejected(self):
        with registry.initialize():
            pass
        self.area.chmod(0o755)
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        self.area.chmod(0o700)
        extra = self.area / 'foreign'
        extra.write_text('keep')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        self.assertEqual(extra.read_text(), 'keep')
        extra.unlink()
        self.area.rename(self.state / 'renamed')
        self.area.symlink_to(self.state / 'renamed', target_is_directory=True)
        with self.assertRaises(registry.RegistryError):
            registry.acquire()

    def test_corrupted_record_and_different_foundation_are_rejected(self):
        with registry.initialize():
            pass
        record = self.area / registry.RECORD
        original = record.read_bytes()
        record.write_bytes(b'{broken')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        record.write_bytes(original)
        anchor = self.state / foundation.ANCHOR
        anchor.rename(self.state / 'old-anchor')
        fd = foundation.initialize()
        os.close(fd)
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        self.assertEqual(record.read_bytes(), original)

    def test_process_exit_before_record_preserves_unadopted_directory(self):
        code = '''import os,sys
from types import SimpleNamespace
import installation_paths, installation_foundation, installation_registry
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
installation_foundation._write_new = lambda *args: os._exit(81)
installation_registry.initialize()
'''
        result = subprocess.run(['/usr/bin/python3', '-c', code, str(self.home)], cwd=ROOT, timeout=10)
        self.assertEqual(result.returncode, 81)
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        with self.assertRaises(registry.RegistryError):
            registry.initialize()
        self.assertTrue(self.area.is_dir())
        self.assertEqual(list(self.area.iterdir()), [])

    def test_held_handle_detects_replacement(self):
        with registry.initialize() as handle:
            self.area.rename(self.state / 'renamed')
            self.area.mkdir(mode=0o700)
            with self.assertRaises(registry.RegistryError):
                handle.validate()

    def test_record_access_uses_bound_area_and_refuses_existing_or_links(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'pending')
            data, identity = handle.read('operation.pending')
            self.assertEqual(data, b'pending')
            self.assertEqual(identity[1], (self.area / 'operation.pending').stat().st_ino)
            with self.assertRaises(registry.RegistryError):
                handle.create('operation.pending', b'overwrite')
            with self.assertRaises(registry.RegistryError):
                handle.create('../foreign', b'no')
            self.assertEqual(handle.read('operation.pending')[0], b'pending')
        with registry.acquire() as handle:
            self.assertEqual(handle.read('operation.pending')[0], b'pending')
        (self.area / 'operation.pending').unlink()
        (self.area / 'operation.pending').symlink_to(self.home / 'foreign')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()

    def test_record_sync_failure_leaves_entry_and_releases_lock(self):
        with registry.initialize() as handle:
            real_fsync = os.fsync
            def fail_record(fd):
                if os.readlink(f'/proc/self/fd/{fd}').endswith('/operation.pending'):
                    raise OSError('injected failure')
                return real_fsync(fd)
            with patch('installation_registry.os.fsync', side_effect=fail_record):
                with self.assertRaises(registry.RegistryError):
                    handle.create('operation.pending', b'pending')
        with registry.acquire() as handle:
            self.assertEqual(handle.read('operation.pending')[0], b'pending')
            with self.assertRaises(registry.RegistryError):
                handle.create('operation.pending', b'new')

    def test_initialization_each_sync_failure_is_not_silently_adopted(self):
        real_fsync = os.fsync
        calls = []
        def count(fd):
            calls.append(1)
            return real_fsync(fd)
        with patch('installation_registry.os.fsync', side_effect=count):
            with registry.initialize():
                pass
        total = len(calls)
        self.assertGreaterEqual(total, 5)
        for failure in range(1, total + 1):
            with self.subTest(sync=failure), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / 'home'
                state = home / '.local/state'
                state.mkdir(parents=True)
                for path in (home, home / '.local', state):
                    path.chmod(0o700)
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    fd = foundation.initialize()
                    os.close(fd)
                    calls = []
                    def fail(fd):
                        calls.append(1)
                        if len(calls) == failure:
                            raise OSError('injected fsync failure')
                        return real_fsync(fd)
                    with patch('installation_registry.os.fsync', side_effect=fail):
                        with self.assertRaises(registry.RegistryError):
                            registry.initialize()
                    area = state / registry.REGISTRY
                    if not area.exists():
                        with registry.initialize() as handle:
                            handle.validate()
                    elif not (area / registry.RECORD).exists():
                        with self.assertRaises(registry.RegistryError):
                            registry.acquire()
                        self.assertEqual(list(area.iterdir()), [])
                    else:
                        with registry.acquire() as handle:
                            handle.validate()

    def test_commit_requires_exact_prior_records_and_never_overwrites_unknown(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'first')
            pending = handle.read('operation.pending')
            handle.commit(pending)
            old = handle.read('operation.committed')
            handle.create('operation.pending', b'second')
            next_pending = handle.read('operation.pending')
            with self.assertRaises(registry.RegistryError):
                handle.commit(next_pending)
            with self.assertRaises(registry.RegistryError):
                handle.commit((b'wrong', next_pending[1]), old)
            self.assertEqual(handle.read('operation.committed'), old)
            handle.commit(next_pending, old)
            self.assertEqual(handle.read('operation.committed')[0], b'second')

    def test_interruption_between_link_and_unlink_is_preserved_and_rejected(self):
        code = '''import os,sys
from types import SimpleNamespace
import installation_paths, installation_registry as r
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
with r.acquire() as h:
    pending = h.read("operation.pending")
    original = os.link
    def stop(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(82)
    r.os.link = stop
    h.commit(pending)
'''
        with registry.initialize() as handle:
            handle.create('operation.pending', b'pending')
        result = subprocess.run(['/usr/bin/python3', '-c', code, str(self.home)], cwd=ROOT, timeout=10)
        self.assertEqual(result.returncode, 82)
        self.assertEqual((self.area / 'operation.pending').read_bytes(), b'pending')
        self.assertEqual((self.area / 'operation.committed').read_bytes(), b'pending')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        with self.assertRaises(registry.RegistryError):
            registry.recover_first_commit(b'wrong')
        registry.recover_first_commit(b'pending')
        with registry.acquire() as handle:
            self.assertEqual(handle.read('operation.committed')[0], b'pending')

    def test_bound_install_update_cleanup_and_uninstall(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('version 1')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        (source / 'file').write_text('version 2')
        installation.install('1.1')
        with registry.acquire() as handle:
            journal = BoundJournal(handle, destination)
            IsolatedInstaller(source, destination).validate_for_launch(journal)
        installation.prune('1.0')
        self.assertFalse((destination / 'versions/1.0').exists())
        installation.uninstall()
        self.assertFalse(destination.exists())
        with registry.acquire() as handle:
            self.assertIn(b'"uninstall"', handle.read('operation.committed')[0])

    def test_entry_contract_preflight_refuses_update_before_mutation(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('version 1')
        entry = self.home / 'entry'
        entry.mkdir(mode=0o700)
        (entry / 'dpane-entry').write_text('entry')
        (entry / 'dpane-entry').chmod(0o700)
        fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY)
        try:
            inventory = installation_launch._manifest(fd)
        finally:
            os.close(fd)
        old = {'schema': 1, 'entry_format': 1, 'record_format': 1, 'payload_abi': 1,
               'version': '1.0', 'entry_files': inventory}
        candidate = {**old, 'version': '1.1'}
        destination = self.home / 'data/dpane'
        BoundInstallation(source, destination).install('1.0')
        (source / 'file').write_text('version 2')
        def preflight(handle, method, args):
            self.assertTrue(handle.exclusive)
            self.assertEqual((method, args), ('install', ('1.1',)))
            installation_contract.validate_update(old, candidate)
            installation_entry.validate_recorded_entry(entry, old)
        guarded = BoundInstallation(source, destination, preflight=preflight)
        candidate['payload_abi'] = 2
        with self.assertRaises(installation_contract.ContractError):
            guarded.install('1.1')
        self.assertFalse((self.area / 'operation.pending').exists())
        self.assertEqual(os.readlink(destination / 'current'), 'versions/1.0')
        candidate['payload_abi'] = 1
        (entry / 'dpane-entry').write_text('changed')
        with self.assertRaises(installation_entry.EntryError):
            guarded.install('1.1')
        self.assertFalse((self.area / 'operation.pending').exists())
        (entry / 'dpane-entry').write_text('entry')
        guarded.install('1.1')
        self.assertEqual(os.readlink(destination / 'current'), 'versions/1.1')

    def test_isolated_update_interruption_and_uninstall_preserve_both_profiles(self):
        with registry.initialize():
            pass
        config = self.home / 'custom-config'
        contents = {}
        for profile in ('dpane', 'dpane-dev'):
            directory = config / profile
            directory.mkdir(parents=True, mode=0o700)
            for name, value in (('settings.json', '{"showHidden": true}'),
                                ('bookmarks.json', '{"version": 1, "bookmarks": []}'),
                                ('keybindings.json', '{}')):
                path = directory / name
                path.write_text(value, encoding='utf-8')
                contents[path] = path.read_bytes()
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('version 1')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}):
            installation.install('1.0')
            (source / 'file').write_text('version 2')
            with self.assertRaises(IsolatedInstallationError):
                installation.install('1.1', interrupt_after_stage=True)
            installation.resume_update()
            installation.uninstall()
        for path, expected in contents.items():
            self.assertEqual(path.read_bytes(), expected)

    def test_independent_admin_diagnoses_without_mutation_and_reports_lock_conflict(self):
        with registry.initialize():
            pass
        builder_spec = importlib.util.spec_from_file_location(
            'admin_test_builder', ROOT / 'packaging/release/build_payload.py')
        builder = importlib.util.module_from_spec(builder_spec)
        builder_spec.loader.exec_module(builder)
        bundle = self.home / 'standalone-admin'
        builder.build_admin_candidate(bundle)
        entry = bundle / 'dpane-admin'
        test_setup = ("from types import SimpleNamespace\n"
                      "import installation_paths\n"
                      f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                      "real_stat, real_fstat = os.stat, os.fstat\n"
                      "mapped = real_stat('/').st_uid\n"
                      "def normalized(info):\n"
                      "    if mapped != 0 and mapped != os.getuid() and info.st_uid == mapped:\n"
                      "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                      "    return info\n"
                      "os.stat = lambda *a, **kw: normalized(real_stat(*a, **kw))\n"
                      "os.fstat = lambda fd: normalized(real_fstat(fd))\n")
        content = entry.read_text()
        entry.write_text(content.replace("if __name__ == '__main__':",
                                         'import os\n' + test_setup + "\nif __name__ == '__main__':"))
        before = {p.name: p.read_bytes() for p in self.area.iterdir()}
        def run_admin():
            result = subprocess.run([str(entry), 'inspect'], cwd=self.home,
                                    env=dict(os.environ, PYTHONPATH='/nonexistent'),
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        snapshot = run_admin()
        self.assertEqual(snapshot['lock'], 'shared')
        self.assertFalse(snapshot['authorizes_recovery'])
        self.assertEqual(snapshot['registry']['status'], 'present-unverified')
        with registry.acquire():
            snapshot = run_admin()
            self.assertEqual(snapshot['lock'], 'unavailable')
            self.assertFalse(snapshot['authorizes_recovery'])
            self.assertEqual(snapshot['registry']['status'], 'present-unverified')
        self.assertEqual({p.name: p.read_bytes() for p in self.area.iterdir()}, before)
        self.assertFalse((bundle / '__pycache__').exists())

    def test_independent_launch_verifies_record_and_holds_shared_lock(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        with installation_launch.verified_runtime(destination) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'payload')
            with self.assertRaises(registry.RegistryError):
                installation.install('1.1')
        installation.install('1.1')
        with installation_launch.verified_runtime(destination) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'payload')
        (destination / 'versions/1.1/file').write_text('changed')
        with self.assertRaises(installation_launch.LaunchError):
            with installation_launch.verified_runtime(destination):
                self.fail('changed runtime was accepted')

    def test_independent_launch_rejects_missing_and_pending_without_creating(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        moved = self.home / 'data/saved'
        destination.rename(moved)
        with self.assertRaises(installation_launch.LaunchError):
            with installation_launch.verified_runtime(destination):
                self.fail('missing runtime was accepted')
        self.assertFalse(destination.exists())
        moved.rename(destination)
        with self.assertRaises(IsolatedInstallationError):
            installation.install('1.1', interrupt_after_stage=True)
        with self.assertRaises(installation_launch.LaunchError):
            with installation_launch.verified_runtime(destination):
                self.fail('pending update was accepted')

    def test_independent_launch_rejects_symlink_inside_runtime(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        BoundInstallation(source, destination).install('1.0')
        (destination / 'versions/1.0/unexpected').symlink_to(source / 'file')
        with self.assertRaises(installation_launch.LaunchError):
            with installation_launch.verified_runtime(destination):
                self.fail('unexpected link was accepted')

    def test_independent_launch_rejects_changed_management_record(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        BoundInstallation(source, destination).install('1.0')
        record = self.area / 'operation.committed'
        record.write_text('{"schema":1,"schema":1}')
        with self.assertRaises(installation_launch.LaunchError):
            with installation_launch.verified_runtime(destination):
                self.fail('corrupted record was accepted')

    def test_independent_launch_preserves_exception_from_runtime(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        BoundInstallation(source, destination).install('1.0')
        with self.assertRaisesRegex(OSError, 'application error'):
            with installation_launch.verified_runtime(destination):
                raise OSError('application error')
        with registry.acquire():
            pass

    def test_bound_interrupted_update_requires_recovery(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        with self.assertRaises(IsolatedInstallationError):
            installation.install('1.1', interrupt_after_stage=True)
        with self.assertRaises(BoundJournalError):
            installation.install('1.2')
        installation.resume_update()
        self.assertEqual((destination / 'current').resolve(), destination / 'versions/1.1')
        with registry.acquire() as handle:
            self.assertNotIn('operation.pending', handle.names())

    def test_bound_operation_refuses_competing_lock(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        with registry.acquire():
            with self.assertRaises(registry.RegistryError):
                installation.install('1.0')
        self.assertFalse(destination.exists())

    def test_bound_install_refuses_symlinked_parent(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        data = self.home / 'data'
        data.rename(self.home / 'actual-data')
        data.symlink_to(self.home / 'actual-data', target_is_directory=True)
        with self.assertRaises(installation_paths.InstallationPathError):
            BoundInstallation(source, data / 'dpane').install('1.0')
        self.assertFalse((self.home / 'actual-data/dpane').exists())
        with registry.acquire() as handle:
            self.assertNotIn('operation.pending', handle.names())

    def test_bound_install_refuses_missing_or_writable_parent_without_writes(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        with self.assertRaises(installation_paths.InstallationPathError):
            BoundInstallation(source, self.home / 'missing/dpane').install('1.0')
        self.assertFalse((self.home / 'missing').exists())
        data = self.home / 'data'
        data.chmod(0o777)
        with self.assertRaises(installation_paths.InstallationPathError):
            BoundInstallation(source, data / 'dpane').install('1.0')
        self.assertFalse((data / 'dpane').exists())
        with registry.acquire() as handle:
            self.assertNotIn('operation.pending', handle.names())

    def test_bound_install_refuses_parent_replacement_before_operation(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        data = self.home / 'data'
        original = installation_paths.open_existing_directory
        calls = []
        def replace(path):
            fd = original(path)
            if Path(path) == data and not calls:
                calls.append(1)
                data.rename(self.home / 'old-data')
                data.mkdir(mode=0o700)
            return fd
        with patch.object(installation_paths, 'open_existing_directory', side_effect=replace):
            with self.assertRaises(installation_paths.InstallationPathError):
                BoundInstallation(source, data / 'dpane').install('1.0')
        self.assertFalse((data / 'dpane').exists())
        self.assertFalse((self.home / 'old-data/dpane').exists())
        with registry.acquire() as handle:
            self.assertNotIn('operation.pending', handle.names())

    def test_bound_install_rejects_unlaunchable_source_before_journal(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        nested = source / 'nested'
        nested.mkdir(mode=0o700)
        (nested / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        nested.chmod(0o777)
        with self.assertRaises(installation_launch.LaunchError):
            BoundInstallation(source, destination).install('1.0')
        self.assertFalse(destination.exists())
        with registry.acquire() as handle:
            self.assertNotIn('operation.pending', handle.names())

    def test_bound_install_rejects_unlaunchable_version_before_commit(self):
        from tests.experiments import isolated_installation
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        original_sync = isolated_installation._sync_tree
        def change_mode(stage):
            original_sync(stage)
            Path(stage).chmod(0o777)
        with patch.object(isolated_installation, '_sync_tree', side_effect=change_mode):
            with self.assertRaises(installation_launch.LaunchError):
                BoundInstallation(source, destination).install('1.0')
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())
            self.assertNotIn('operation.committed', handle.names())

    def test_first_install_recovery_rechecks_version_before_commit(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        with self.assertRaises(IsolatedInstallationError):
            installation.install('1.0', interrupt_after_stage=True)
        (destination / 'versions/1.0.staging').chmod(0o777)
        with self.assertRaises(installation_launch.LaunchError):
            installation.resume_first_install()
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())
            self.assertNotIn('operation.committed', handle.names())

    def test_prune_keeps_pending_if_active_version_changes_during_cleanup(self):
        from tests.experiments import isolated_installation
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        installation.install('1.1')
        original_remove = isolated_installation._remove_tree_synced
        def corrupt_active(path, allowed):
            original_remove(path, allowed)
            (destination / 'versions/1.1/file').write_text('changed')
        with patch.object(isolated_installation, '_remove_tree_synced', side_effect=corrupt_active):
            with self.assertRaises(installation_launch.LaunchError):
                installation.prune('1.0')
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())

    def test_update_keeps_pending_if_old_version_changes_before_commit(self):
        from tests.experiments import isolated_installation
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        original_sync = isolated_installation._sync_tree
        def corrupt_old(stage):
            original_sync(stage)
            (destination / 'versions/1.0/file').write_text('changed')
        with patch.object(isolated_installation, '_sync_tree', side_effect=corrupt_old):
            with self.assertRaises(installation_launch.LaunchError):
                installation.install('1.1')
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())
            self.assertIn(b'"version": "1.0"', handle.read('operation.committed')[0])

    def test_candidate_verification_rejects_versions_directory_replacement(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        BoundInstallation(source, destination).install('1.0')
        with registry.acquire() as handle:
            expected = BoundJournal(handle, destination)._read('operation.committed')[0]['details']
        original = installation_launch._validate_version
        def replace_during_validation(fd, version):
            files = original(fd, version)
            versions = destination / 'versions'
            versions.rename(destination / 'old-versions')
            versions.mkdir(mode=0o700)
            return files
        with patch.object(installation_launch, '_validate_version', side_effect=replace_during_validation):
            with self.assertRaises(installation_launch.LaunchError):
                installation_launch.validate_install_candidate(destination, '1.0', expected)
        self.assertEqual(list((destination / 'versions').iterdir()), [])

    def test_parent_replacement_before_commit_leaves_pending_and_new_parent_untouched(self):
        from tests.experiments import isolated_installation
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        data = self.home / 'data'
        original = isolated_installation._sync_tree
        def replace_after_sync(path):
            original(path)
            data.rename(self.home / 'old-data')
            data.mkdir(mode=0o700)
        with patch.object(isolated_installation, '_sync_tree', side_effect=replace_after_sync):
            with self.assertRaises(installation_paths.InstallationPathError):
                BoundInstallation(source, data / 'dpane').install('1.0')
        self.assertFalse((data / 'dpane').exists())
        self.assertTrue((self.home / 'old-data/dpane').exists())
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())

    def test_bound_first_install_resumes_intact_stage_and_rejects_changes(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        with self.assertRaises(IsolatedInstallationError):
            installation.install('1.0', interrupt_after_stage=True)
        stage_file = destination / 'versions/1.0.staging/file'
        stage_file.write_text('changed')
        with self.assertRaises(IsolatedInstallationError):
            installation.resume_first_install()
        self.assertEqual(stage_file.read_text(), 'changed')
        stage_file.write_text('payload')
        installation.resume_first_install()
        self.assertEqual((destination / 'current').resolve(), destination / 'versions/1.0')
        with registry.acquire() as handle:
            IsolatedInstaller(source, destination).validate_for_launch(BoundJournal(handle, destination))

    def test_partial_stage_is_preserved_and_not_adopted(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        def partial_copy(src, dst, **kwargs):
            Path(dst).mkdir(mode=0o700)
            (Path(dst) / 'file').write_text('partial')
            raise OSError('injected partial copy')
        with patch('tests.experiments.isolated_installation.shutil.copytree', side_effect=partial_copy):
            with self.assertRaises(OSError):
                installation.install('1.0')
        partial = destination / 'versions/1.0.staging/file'
        with self.assertRaises(IsolatedInstallationError):
            installation.resume_first_install()
        self.assertEqual(partial.read_text(), 'partial')
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())

    def test_bound_first_install_restarts_after_promotion_and_switch(self):
        code = '''import os,sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.bound_installation_probe import BoundInstallation
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
real_stat, real_fstat = os.stat, os.fstat
mapped = real_stat('/').st_uid
def normalized(info):
    if mapped != 0 and mapped != os.getuid() and info.st_uid == mapped:
        values = list(info); values[4] = 0; return os.stat_result(values)
    return info
os.stat = lambda *args, **kwargs: normalized(real_stat(*args, **kwargs))
os.fstat = lambda fd: normalized(real_fstat(fd))
original = os.replace
def stop(src, dst, *args, **kwargs):
    original(src, dst, *args, **kwargs)
    if Path(dst).name == sys.argv[4]: os._exit(83)
install.os.replace = stop
BoundInstallation(Path(sys.argv[2]), Path(sys.argv[3])).install('1.0')
'''
        for boundary in ('1.0', 'current'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / 'home'
                state = home / '.local/state'
                state.mkdir(parents=True)
                for path in (home, home / '.local', state):
                    path.chmod(0o700)
                source = home / 'source'
                source.mkdir(mode=0o700)
                (home / 'data').mkdir(mode=0o700)
                (source / 'file').write_text('payload')
                destination = home / 'data/dpane'
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    fd = foundation.initialize()
                    os.close(fd)
                    with registry.initialize():
                        pass
                    result = subprocess.run(['/usr/bin/python3', '-c', code, str(home), str(source),
                                             str(destination), boundary], cwd=ROOT, timeout=10)
                    self.assertEqual(result.returncode, 83)
                    installation = BoundInstallation(source, destination)
                    installation.resume_first_install()
                    self.assertEqual((destination / 'current').resolve(), destination / 'versions/1.0')

    def test_bound_partial_uninstall_recovers_only_known_remaining_files(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        config = self.home / 'settings'
        config.write_text('keep')
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        def partial(path, allowed):
            (Path(path) / 'versions/1.0/file').unlink()
            raise OSError('injected partial deletion')
        with patch('tests.experiments.isolated_installation._remove_tree_synced', side_effect=partial):
            with self.assertRaises(OSError):
                installation.uninstall()
        foreign = destination / 'versions/1.0/foreign'
        foreign.write_text('preserve')
        with self.assertRaises(IsolatedInstallationError):
            installation.resume_uninstall()
        self.assertEqual(foreign.read_text(), 'preserve')
        foreign.unlink()
        installation.resume_uninstall()
        self.assertFalse(destination.exists())
        self.assertEqual(config.read_text(), 'keep')

    def test_uninstall_directory_sync_failure_retains_journal_for_recovery(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        destination = self.home / 'data/dpane'
        installation = BoundInstallation(source, destination)
        installation.install('1.0')
        original = os.fsync
        def fail_removal(fd):
            target = os.readlink(f'/proc/self/fd/{fd}')
            if target.endswith('/versions/1.0') and not (destination / 'versions/1.0/file').exists():
                raise OSError('injected deletion directory sync failure')
            return original(fd)
        with patch('tests.experiments.isolated_installation.os.fsync', side_effect=fail_removal):
            with self.assertRaises(OSError):
                installation.uninstall()
        with registry.acquire() as handle:
            self.assertIn('operation.pending', handle.names())
        installation.resume_uninstall()
        self.assertFalse(destination.exists())

    def test_delete_helper_preserves_unknown_entry(self):
        from tests.experiments.isolated_installation import _remove_tree_synced
        root = self.home / 'test-tree'
        root.mkdir()
        (root / 'known').write_text('known')
        (root / 'unknown').write_text('preserve')
        with self.assertRaises(IsolatedInstallationError):
            _remove_tree_synced(root, {'known'})
        self.assertEqual((root / 'known').read_text(), 'known')
        self.assertEqual((root / 'unknown').read_text(), 'preserve')


if __name__ == '__main__':
    unittest.main()
