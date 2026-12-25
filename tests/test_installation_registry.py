import os
import importlib.util
import json
import shutil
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
from tests.experiments.joint_first_install import JointFirstInstall, JointInstallError, verified_joint_runtime
from tests.experiments.settings_copy import copy_settings, SettingsCopyError
from tests.experiments.mime_restore_apply import apply as apply_mime_restore, MimeApplyError
from tests.experiments.mime_recovery_journal import MimeRecoveryJournal, MimeJournalError
from mime_restore_plan import plan_associations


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

    def test_parent_replacement_stops_held_registry_and_preserves_both(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'preserve')
            old = self.state.with_name('state-saved')
            self.state.rename(old)
            self.state.mkdir(mode=0o700)
            marker = self.state / 'other-app'
            marker.write_text('keep')
            with self.assertRaises(registry.RegistryError):
                handle.validate()
            self.assertEqual(marker.read_text(), 'keep')
            self.assertEqual((old / registry.REGISTRY / 'operation.pending').read_bytes(), b'preserve')

    def test_incomplete_menu_journal_blocks_normal_operations(self):
        import hashlib
        import menu_registration
        with registry.initialize():
            pass
        apps = self.home / 'data/applications'
        apps.mkdir(mode=0o700)
        entry = apps / menu_registration.DESKTOP_ID
        entry.write_bytes(menu_registration._content())
        entry.chmod(0o600)
        parent_info, entry_info = apps.stat(), entry.stat()
        value = {'schema': 1, 'desktop_id': menu_registration.DESKTOP_ID,
                 'directory': str(apps), 'parent_identity': [parent_info.st_dev, parent_info.st_ino],
                 'content_sha256': hashlib.sha256(menu_registration._content()).hexdigest()}
        prepare = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        with registry.acquire(menu_recovery=True) as handle:
            handle.create(registry.MENU_PREPARE, prepare)
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        metadata = (json.dumps({'schema': 1, 'prepare_sha256': hashlib.sha256(prepare).hexdigest(),
                                'identity': [entry_info.st_dev, entry_info.st_ino, 0o600]},
                               sort_keys=True, separators=(',', ':')) + '\n').encode()
        with registry.acquire(menu_recovery=True) as handle:
            handle.create(registry.MENU_METADATA, metadata)
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.menu_names(), {registry.MENU_PREPARE, registry.MENU_METADATA})
        (self.area / registry.MENU_METADATA).write_bytes(b'{}\n')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()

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

    def test_unrecognized_guard_journal_blocks_old_registry_without_modification(self):
        # A distinct future guard journal must never be silently accepted by
        # an old registry.  This checks the current pre-guard implementation;
        # a future implementation must additionally exercise an actual old CLI.
        with registry.initialize():
            pass
        for name in sorted(registry.MIME_MERGE_RECORDS | {'mime-guard-v1.json'}):
            marker = self.area / name
            marker.write_bytes(b'{"schema":1}\n')
            marker.chmod(0o600)
            original = marker.read_bytes()
            for options in ({}, {'mime_recovery': True}, {'mime_recovery': True, 'menu_recovery': True}):
                with self.subTest(name=name, options=options), self.assertRaises(registry.RegistryError):
                    registry.acquire(**options)
                self.assertEqual(marker.read_bytes(), original)
            expected_issue = ('unverified-mime:' if name in registry.MIME_MERGE_RECORDS else 'unexpected:') + name
            self.assertIn(expected_issue, registry.inspect()['issues'])
            if name in registry.MIME_MERGE_RECORDS:
                with registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self.assertEqual(handle.read(name)[0], original)
            marker.unlink()

    def test_merge_records_require_dedicated_mime_recovery_and_exclusive_staging(self):
        import mime_recovery
        with registry.initialize():
            pass
        with self.assertRaises(registry.RegistryError):
            registry.acquire(mime_merge_recovery=True)
        with registry.acquire(mime_recovery=True) as handle:
            with self.assertRaises(registry.RegistryError):
                handle.create(registry.MIME_MERGE_INTENT, b'{}')
            self.assertEqual(handle.mime_names(), set())
        with registry.acquire(shared=True, mime_recovery=True, mime_merge_recovery=True) as handle:
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery._stage_candidate_restoration_evidence(handle)
            self.assertEqual(handle.mime_names(), set())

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

    def test_staged_commit_preserves_transition_and_never_adopts_it(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'first')
            pending = handle.read('operation.pending')
            real_replace = os.replace
            def stop_transition(src, dst, *args, **kwargs):
                if src == registry.TRANSITION and dst == registry.COMMITTED:
                    raise OSError('injected before publication')
                return real_replace(src, dst, *args, **kwargs)
            with patch.object(os, 'replace', side_effect=stop_transition):
                with self.assertRaises(registry.RegistryError):
                    handle.commit_staged(pending)
            self.assertEqual(handle.names(), {registry.PENDING, registry.TRANSITION})
            self.assertEqual(handle.read(registry.PENDING)[0], b'first')
            self.assertEqual(handle.read(registry.TRANSITION)[0], b'first')
            with self.assertRaises(registry.RegistryError):
                handle.commit_staged(pending)

    def test_staged_commit_cleanup_requires_identical_published_record(self):
        with registry.initialize() as handle:
            handle.create(registry.PENDING, b'first')
            first = handle.read(registry.PENDING)
            handle.commit_staged(first)
            handle.create(registry.PENDING, b'second')
            second = handle.read(registry.PENDING)
            old = handle.read(registry.COMMITTED)
            real_unlink = os.unlink
            def stop_cleanup(name, *args, **kwargs):
                if name == registry.PENDING:
                    raise OSError('injected after publication')
                return real_unlink(name, *args, **kwargs)
            with patch.object(os, 'unlink', side_effect=stop_cleanup):
                with self.assertRaises(registry.RegistryError):
                    handle.commit_staged(second, old)
            self.assertEqual(handle.names(), {registry.PENDING, registry.COMMITTED})
            self.assertEqual(handle.read(registry.PENDING)[0], b'second')
            self.assertEqual(handle.read(registry.COMMITTED)[0], b'second')
            handle.finalize_committed_cleanup()
            self.assertEqual(handle.names(), {registry.COMMITTED})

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
        with patch('tests.experiments.isolated_installation._copy_tree_fd', side_effect=partial_copy):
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

    def _joint_first(self):
        with registry.initialize():
            pass
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        (source / 'file').write_text('payload')
        entry = self.home / 'entry-source'
        entry.mkdir(mode=0o700)
        (entry / 'dpane-entry').write_text('entry')
        (entry / 'dpane-entry').chmod(0o700)
        return JointFirstInstall(source, entry, self.home / 'data')

    def test_joint_first_commits_both_in_one_record_and_refuses_existing(self):
        joint = self._joint_first()
        joint.install('1.0')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
            record = json.loads(handle.read('operation.committed')[0])
            self.assertEqual(record['contract']['version'], '1.0')
            self.assertIn('dpane-entry', record['contract']['entry_files'])
            self.assertIn('file', record['runtime_files'])
        with self.assertRaises(JointInstallError):
            joint.install('1.1')

    def test_joint_first_interruption_preserves_partial_and_rejects_resume(self):
        joint = self._joint_first()
        with self.assertRaises(IsolatedInstallationError):
            joint.install('1.0', interrupt_after_stage=True)
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.pending'})
        with self.assertRaises((OSError, installation_launch.LaunchError)):
            joint.resume_completed()
        self.assertTrue((joint.runtime / 'versions/1.0.staging').is_dir())
        self.assertTrue(joint.entry.is_dir())
        entry = joint.entry / 'dpane-entry'
        entry.write_text('modified')
        with self.assertRaises(installation_entry.EntryError):
            joint.resume_stage()
        entry.write_text('entry')
        joint.resume_stage()
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'payload')

    def test_joint_first_resume_requires_unchanged_complete_pair(self):
        joint = self._joint_first()
        with patch.object(registry.RegistryHandle, 'commit', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                joint.install('1.0')
        entry = joint.entry / 'dpane-entry'
        entry.write_text('modified')
        with self.assertRaises(installation_entry.EntryError):
            joint.resume_completed()
        entry.write_text('entry')
        joint.resume_completed()
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_joint_first_process_exit_after_intent_allows_explicit_cancel(self):
        joint = self._joint_first()
        code = '''import os,sys
from types import SimpleNamespace
from unittest.mock import patch
import installation_paths
from tests.experiments.joint_first_install import JointFirstInstall
real_fstat, real_stat = os.fstat, os.stat
mapped_uid = real_stat('/').st_uid
def normalize(info):
    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
        values = list(info)
        values[4] = 0
        return os.stat_result(values)
    return info
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
with patch.object(os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd))), \\
     patch.object(os, 'stat', side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw))), \\
     patch('tests.experiments.joint_first_install._create_entry', side_effect=lambda *a, **kw: os._exit(79)):
    JointFirstInstall(sys.argv[2], sys.argv[3], sys.argv[4]).install('1.0')
'''
        result = subprocess.run(['/usr/bin/python3', '-c', code, str(self.home),
                                 str(joint.source), str(joint.entry_source), str(joint.parent)],
                                cwd=ROOT, timeout=10)
        self.assertEqual(result.returncode, 79)
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.pending'})
        joint.cancel_unstarted()
        joint.install('1.0')

    def test_joint_first_sync_failure_keeps_partial_and_cannot_cancel(self):
        joint = self._joint_first()
        with patch('tests.experiments.joint_first_install._sync_tree', side_effect=OSError('sync')):
            with self.assertRaises(OSError):
                joint.install('1.0')
        with self.assertRaises(JointInstallError):
            joint.cancel_unstarted()
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.pending'})
        self.assertTrue((joint.entry / 'dpane-entry').is_file())

    def test_joint_first_refuses_existing_entry_without_record_or_change(self):
        joint = self._joint_first()
        joint.entry.mkdir(mode=0o700)
        (joint.entry / 'foreign').write_text('preserve')
        with self.assertRaises(JointInstallError):
            joint.install('1.0')
        self.assertEqual((joint.entry / 'foreign').read_text(), 'preserve')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), set())

    def test_joint_first_refuses_existing_forwarder_without_record(self):
        joint = self._joint_first()
        joint.forwarder.write_text('preserve')
        with self.assertRaises(JointInstallError):
            joint.install('1.0')
        self.assertEqual(joint.forwarder.read_text(), 'preserve')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), set())

    def test_joint_forwarder_change_blocks_launch_and_update(self):
        joint = self._joint_first()
        joint.install('1.0')
        joint.forwarder.write_text('modified')
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('modified forwarder accepted')
        with self.assertRaises(JointInstallError):
            joint.update('1.1')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_joint_separate_forwarder_directory_lifecycle_and_wrong_directory_refusal(self):
        first = self._joint_first()
        bin_dir = self.home / 'bin'
        bin_dir.mkdir(mode=0o700)
        joint = JointFirstInstall(first.source, first.entry_source, first.parent, forwarder_dir=bin_dir)
        joint.install('1.0')
        self.assertTrue((bin_dir / 'dpane').is_file())
        self.assertFalse((joint.parent / 'dpane').exists())
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('incorrect forwarder directory accepted')
        joint.update('1.1')
        joint.prune('1.0')
        with verified_joint_runtime(joint.parent, bin_dir) as runtime:
            self.assertEqual(runtime.name, '1.1')
        joint.uninstall()
        self.assertFalse((bin_dir / 'dpane').exists())
        self.assertTrue(bin_dir.is_dir())

    def test_joint_separate_forwarder_parent_replacement_stops_before_write(self):
        from tests.experiments.joint_first_install import _create_entry
        first = self._joint_first()
        bin_dir = self.home / 'bin'
        old_bin = self.home / 'old-bin'
        bin_dir.mkdir(mode=0o700)
        joint = JointFirstInstall(first.source, first.entry_source, first.parent, forwarder_dir=bin_dir)
        def replace_parent(*args):
            _create_entry(*args)
            bin_dir.rename(old_bin)
            bin_dir.mkdir(mode=0o700)
        with patch('tests.experiments.joint_first_install._create_entry', side_effect=replace_parent):
            with self.assertRaises(installation_paths.InstallationPathError):
                joint.install('1.0')
        self.assertEqual(list(bin_dir.iterdir()), [])
        self.assertEqual(list(old_bin.iterdir()), [])
        self.assertTrue(joint.entry.exists())

    def test_joint_first_partial_entry_is_not_adopted(self):
        joint = self._joint_first()
        def partial(source, parent, inventory):
            os.mkdir('entry', 0o700, dir_fd=parent)
            raise OSError('injected partial copy')
        with patch('tests.experiments.joint_first_install._create_entry', side_effect=partial):
            with self.assertRaises(OSError):
                joint.install('1.0')
        with self.assertRaises(JointInstallError):
            joint.cancel_unstarted()
        with self.assertRaises((installation_entry.EntryError, FileNotFoundError)):
            joint.resume_stage()
        self.assertEqual(list(joint.entry.iterdir()), [])

    def test_joint_runtime_verifies_pair_and_holds_shared_lock(self):
        joint = self._joint_first()
        joint.install('1.0')
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent, require_fixed_config=True):
                self.fail('unbound config accepted')
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'payload')
            with self.assertRaises(registry.RegistryError):
                registry.acquire()
        (joint.entry / 'dpane-entry').write_text('modified')
        with self.assertRaises(installation_entry.EntryError):
            with verified_joint_runtime(joint.parent):
                self.fail('modified entry accepted')
        (joint.entry / 'dpane-entry').write_text('entry')
        (joint.runtime / 'versions/1.0/file').write_text('modified')
        with self.assertRaises(installation_launch.LaunchError):
            with verified_joint_runtime(joint.parent):
                self.fail('modified runtime accepted')

    def test_joint_runtime_rejects_pending_first_install(self):
        joint = self._joint_first()
        with self.assertRaises(IsolatedInstallationError):
            joint.install('1.0', interrupt_after_stage=True)
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('pending install accepted')

    def test_joint_first_rejects_unrecorded_but_valid_extra_version(self):
        joint = self._joint_first()
        joint.install('1.0')
        other = joint.runtime / 'versions/1.1'
        shutil.copytree(joint.runtime / 'versions/1.0', other)
        marker = other / '.dpane-isolated-install.json'
        value = json.loads(marker.read_text())
        value['version'] = '1.1'
        marker.write_text(json.dumps(value))
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('unrecorded version accepted')
        self.assertTrue(other.exists())

    def test_joint_first_linked_commit_requires_matching_pair(self):
        joint = self._joint_first()
        real_unlink = os.unlink
        def fail_pending(path, *args, **kwargs):
            if path == 'operation.pending':
                raise OSError('injected interruption after link')
            return real_unlink(path, *args, **kwargs)
        with patch.object(os, 'unlink', side_effect=fail_pending):
            with self.assertRaises(registry.RegistryError):
                joint.install('1.0')
        with self.assertRaises(registry.RegistryError):
            registry.acquire()
        entry = joint.entry / 'dpane-entry'
        entry.write_text('modified')
        with self.assertRaises(installation_entry.EntryError):
            joint.recover_linked_commit()
        self.assertTrue((self.area / 'operation.pending').exists())
        self.assertTrue((self.area / 'operation.committed').exists())
        entry.write_text('entry')
        joint.recover_linked_commit()
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'payload')

    def test_independent_admin_recovers_checked_first_commit_without_runtime_imports(self):
        from tests.experiments.release_payload_probe import builder
        with registry.initialize():
            pass
        parent = self.home / '.local/lib/dpane'
        parent.mkdir(mode=0o700, parents=True)
        parent.parent.chmod(0o700)
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(mode=0o700)
        source = self.home / 'source'
        source.mkdir(mode=0o700)
        config = self.home / 'fixed-config/dpane'
        profile = source / 'application_profile.py'
        profile.write_text(f'CONFIG_DIR = {str(config)!r}\n')
        profile.chmod(0o600)
        entry = self.home / 'entry-source'
        entry.mkdir(mode=0o700)
        (entry / 'dpane-entry').write_text('entry')
        (entry / 'dpane-entry').chmod(0o700)
        joint = JointFirstInstall(source, entry, parent, forwarder_dir=bin_dir, config_directory=config)
        real_unlink = os.unlink
        def fail_pending(path, *args, **kwargs):
            if path == 'operation.pending':
                raise OSError('injected interruption after link')
            return real_unlink(path, *args, **kwargs)
        with patch.object(os, 'unlink', side_effect=fail_pending):
            with self.assertRaises(registry.RegistryError):
                joint.install('1.0')
        admin_dir = self.home / 'independent-admin'
        builder.build_admin_candidate(admin_dir)
        admin = admin_dir / 'dpane-admin'
        script = admin.read_text()
        setup = ("import installation_paths, os\nfrom types import SimpleNamespace\n"
                 f"installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                 "real_stat, real_fstat = os.stat, os.fstat\n"
                 "mapped_uid = real_stat('/').st_uid\n"
                 "def normalize(info):\n"
                 "    if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:\n"
                 "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                 "    return info\n"
                 "os.stat = lambda *a, **kw: normalize(real_stat(*a, **kw))\n"
                 "os.fstat = lambda fd: normalize(real_fstat(fd))\n")
        admin.write_text(script.replace("if __name__ == '__main__':", setup + "\nif __name__ == '__main__':"))
        installed_entry = parent / 'entry' / 'dpane-entry'
        original_entry = installed_entry.read_bytes()
        installed_entry.write_bytes(b'modified')
        refused = subprocess.run([str(admin), 'recover-first-commit'], cwd=self.home,
                                 env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertTrue((self.area / 'operation.pending').exists())
        self.assertTrue((self.area / 'operation.committed').exists())
        installed_entry.write_bytes(original_entry)
        result = subprocess.run([str(admin), 'recover-first-commit'], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        with verified_joint_runtime(parent, bin_dir, require_fixed_config=True) as runtime:
            self.assertEqual(runtime.name, '1.0')

    def test_joint_update_records_retained_version_and_preserves_entry(self):
        joint = self._joint_first()
        joint.install('1.0')
        before = (joint.entry / 'dpane-entry').read_bytes()
        (joint.source / 'file').write_text('new payload')
        joint.update('1.1')
        self.assertEqual((joint.entry / 'dpane-entry').read_bytes(), before)
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual((runtime / 'file').read_text(), 'new payload')
        with registry.acquire(shared=True) as handle:
            record = json.loads(handle.read('operation.committed')[0])
            self.assertIn('1.0', record['retained'])
        (joint.runtime / 'versions/1.0/file').write_text('tampered')
        with self.assertRaises(installation_launch.LaunchError):
            with verified_joint_runtime(joint.parent):
                self.fail('modified retained version accepted')

    def test_joint_update_rejects_config_directory_change_before_mutation(self):
        first = self._joint_first()
        config = self.home / 'custom config' / 'dpane'
        profile = first.source / 'application_profile.py'
        profile.write_text(f'CONFIG_DIR = {str(config)!r}\n')
        profile.chmod(0o600)
        joint = JointFirstInstall(first.source, first.entry_source, first.parent, config_directory=config)
        joint.install('1.0')
        with registry.acquire(shared=True) as handle:
            record = json.loads(handle.read('operation.committed')[0])
            self.assertEqual(record['config_directory'], str(config))
        profile.write_text(f'CONFIG_DIR = {str(self.home / "different")!r}\n')
        with self.assertRaises(JointInstallError):
            joint.update('1.1')
        self.assertEqual(os.readlink(joint.runtime / 'current'), 'versions/1.0')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_joint_update_rejects_entry_change_and_pending_update(self):
        joint = self._joint_first()
        joint.install('1.0')
        entry = joint.entry / 'dpane-entry'
        entry.write_text('changed')
        with self.assertRaises(installation_entry.EntryError):
            joint.update('1.1')
        entry.write_text('entry')
        with self.assertRaises(IsolatedInstallationError):
            joint.update('1.1', interrupt_after_stage=True)
        self.assertEqual(os.readlink(joint.runtime / 'current'), 'versions/1.0')
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('pending update accepted')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.pending', 'operation.committed'})
        entry.write_text('changed')
        with self.assertRaises(installation_entry.EntryError):
            joint.resume_update()
        self.assertEqual(os.readlink(joint.runtime / 'current'), 'versions/1.0')
        entry.write_text('entry')
        joint.resume_update()
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual(runtime.name, '1.1')

    def test_joint_update_recovery_refuses_changed_retained_version(self):
        joint = self._joint_first()
        joint.install('1.0')
        joint.update('1.1')
        with self.assertRaises(IsolatedInstallationError):
            joint.update('1.2', interrupt_after_stage=True)
        (joint.runtime / 'versions/1.0/file').write_text('changed')
        with self.assertRaises(installation_launch.LaunchError):
            joint.resume_update()
        self.assertEqual(os.readlink(joint.runtime / 'current'), 'versions/1.1')
        self.assertTrue((joint.runtime / 'versions/1.2.staging').is_dir())

    def test_joint_prune_removes_only_recorded_old_version(self):
        joint = self._joint_first()
        joint.install('1.0')
        joint.update('1.1')
        with self.assertRaises(JointInstallError):
            joint.prune('1.1')
        joint.prune('1.0')
        self.assertFalse((joint.runtime / 'versions/1.0').exists())
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual(runtime.name, '1.1')
        joint.update('1.2')
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual(runtime.name, '1.2')

    def test_joint_prune_resume_checks_entry_and_preserves_unknown_files(self):
        joint = self._joint_first()
        joint.install('1.0')
        joint.update('1.1')
        def partial(path, allowed):
            (Path(path) / 'file').unlink()
            raise OSError('injected partial deletion')
        with patch('tests.experiments.isolated_installation._remove_tree_synced', side_effect=partial):
            with self.assertRaises(OSError):
                joint.prune('1.0')
        old = joint.runtime / 'versions/1.0'
        foreign = old / 'foreign'
        foreign.write_text('preserve')
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual(runtime.name, '1.1')
        with self.assertRaises(IsolatedInstallationError):
            joint.resume_prune()
        self.assertEqual(foreign.read_text(), 'preserve')
        foreign.unlink()
        entry = joint.entry / 'dpane-entry'
        entry.write_text('changed')
        with self.assertRaises(installation_entry.EntryError):
            joint.resume_prune()
        entry.write_text('entry')
        joint.resume_prune()
        self.assertFalse(old.exists())
        with verified_joint_runtime(joint.parent) as runtime:
            self.assertEqual(runtime.name, '1.1')

    def test_joint_uninstall_removes_only_recorded_trees_and_keeps_settings(self):
        joint = self._joint_first()
        settings = self.home / 'settings'
        settings.write_text('preserve')
        joint.install('1.0')
        joint.update('1.1')
        joint.uninstall()
        self.assertFalse(joint.runtime.exists())
        self.assertFalse(joint.entry.exists())
        self.assertFalse(joint.forwarder.exists())
        self.assertEqual(settings.read_text(), 'preserve')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'uninstall')
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('removed installation accepted')

    def test_joint_uninstall_rejects_unknown_entry_before_mutation(self):
        joint = self._joint_first()
        joint.install('1.0')
        foreign = joint.entry / 'foreign'
        foreign.write_text('preserve')
        with self.assertRaises(installation_entry.EntryError):
            joint.uninstall()
        self.assertEqual(foreign.read_text(), 'preserve')
        self.assertTrue(joint.runtime.exists())

    def test_joint_reinstall_does_not_adopt_uninstall_record_as_first_install(self):
        joint = self._joint_first()
        settings = self.home / 'settings'
        settings.write_text('preserve')
        joint.install('1.0')
        joint.uninstall()
        with registry.acquire(shared=True) as handle:
            before = handle.read('operation.committed')
        with self.assertRaises(JointInstallError):
            joint.install('1.1')
        with registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
            self.assertEqual(handle.read('operation.committed'), before)
        self.assertFalse(joint.runtime.exists())
        self.assertFalse(joint.entry.exists())
        self.assertFalse(joint.forwarder.exists())
        self.assertEqual(settings.read_text(), 'preserve')

    def test_joint_uninstall_resumes_partial_entry_and_refuses_unknown(self):
        joint = self._joint_first()
        (joint.entry_source / 'support.py').write_text('support')
        (joint.entry_source / 'support.py').chmod(0o600)
        joint.install('1.0')
        def partial(path, allowed):
            (Path(path) / 'dpane-entry').unlink()
            raise OSError('injected entry deletion interruption')
        with patch('tests.experiments.joint_first_install._remove_tree_synced', side_effect=partial):
            with self.assertRaises(OSError):
                joint.uninstall()
        self.assertFalse(joint.runtime.exists())
        foreign = joint.entry / 'foreign'
        foreign.write_text('preserve')
        with self.assertRaises(JointInstallError):
            joint.resume_uninstall()
        self.assertEqual(foreign.read_text(), 'preserve')
        foreign.unlink()
        joint.resume_uninstall()
        self.assertFalse(joint.entry.exists())

    def test_joint_uninstall_resumes_partial_runtime(self):
        joint = self._joint_first()
        joint.install('1.0')
        def partial(path, allowed):
            (Path(path) / 'versions/1.0/file').unlink()
            raise OSError('injected runtime deletion interruption')
        with patch('tests.experiments.isolated_installation._remove_tree_synced', side_effect=partial):
            with self.assertRaises(OSError):
                joint.uninstall()
        joint.resume_uninstall()
        self.assertFalse(joint.runtime.exists())
        self.assertFalse(joint.entry.exists())

    def test_joint_uninstall_resumes_when_deletion_finished_before_commit(self):
        joint = self._joint_first()
        joint.install('1.0')
        with patch.object(registry.RegistryHandle, 'commit', side_effect=OSError('injected commit failure')):
            with self.assertRaises(OSError):
                joint.uninstall()
        self.assertFalse(joint.runtime.exists())
        self.assertFalse(joint.entry.exists())
        self.assertFalse(joint.forwarder.exists())
        with self.assertRaises(JointInstallError):
            with verified_joint_runtime(joint.parent):
                self.fail('pending removal accepted')
        joint.resume_uninstall()
        with registry.acquire(shared=True) as handle:
            self.assertEqual(json.loads(handle.read('operation.committed')[0])['operation'], 'uninstall')

    def test_joint_first_each_sync_failure_preserves_settings_and_never_accepts_partial_pair(self):
        def prepare(base):
            home = base / 'home'
            state = home / '.local/state'
            state.mkdir(parents=True)
            for directory in (home, home / '.local', state):
                directory.chmod(0o700)
            parent = home / 'data'
            parent.mkdir(mode=0o700)
            source = home / 'source'
            source.mkdir(mode=0o700)
            (source / 'file').write_text('payload')
            entry = home / 'entry-source'
            entry.mkdir(mode=0o700)
            (entry / 'dpane-entry').write_text('entry')
            (entry / 'dpane-entry').chmod(0o700)
            (home / 'settings').write_text('preserve')
            fd = foundation.initialize()
            os.close(fd)
            with registry.initialize():
                pass
            return home, JointFirstInstall(source, entry, parent)

        real_sync = os.fsync
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            home = base / 'home'
            with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                _, joint = prepare(base)
                calls = []
                def count(fd):
                    calls.append(1)
                    return real_sync(fd)
                with patch.object(os, 'fsync', side_effect=count):
                    joint.install('1.0')
                total = len(calls)
        self.assertGreater(total, 10)
        for failure in range(1, total + 1):
            with self.subTest(sync=failure), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                home = base / 'home'
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                    _, joint = prepare(base)
                    count = [0]
                    def fail(fd):
                        count[0] += 1
                        if count[0] == failure:
                            raise OSError('injected sync failure')
                        return real_sync(fd)
                    with patch.object(os, 'fsync', side_effect=fail):
                        with self.assertRaises(Exception):
                            joint.install('1.0')
                    self.assertEqual((home / 'settings').read_text(), 'preserve')
                    try:
                        with verified_joint_runtime(joint.parent) as runtime:
                            self.assertEqual((runtime / 'file').read_text(), 'payload')
                            self.assertEqual((joint.entry / 'dpane-entry').read_text(), 'entry')
                            self.assertTrue(joint.forwarder.is_file())
                    except (JointInstallError, registry.RegistryError, OSError,
                            installation_entry.EntryError, installation_launch.LaunchError):
                        pass

    def test_settings_copy_only_allowlisted_files_and_preserves_existing_data(self):
        source, target = self.home / 'old-config', self.home / 'new-config'
        source.mkdir(mode=0o700)
        target.mkdir(mode=0o700)
        files = {'settings.json': b'{"uiScale": 100}\n',
                 'bookmarks.json': b'{"version": 1, "bookmarks": [{"path": "/tmp"}]}\n',
                 'keybindings.json': b'{}\n'}
        for name, data in files.items():
            (source / name).write_bytes(data)
            (source / name).chmod(0o600)
        (source / 'recovery.json').write_text('do not copy')
        self.assertEqual(set(copy_settings(source, target)), set(files))
        for name, data in files.items():
            self.assertEqual((target / name).read_bytes(), data)
        self.assertFalse((target / 'recovery.json').exists())
        with self.assertRaises(SettingsCopyError):
            copy_settings(source, target)
        self.assertEqual((target / 'settings.json').read_bytes(), files['settings.json'])

    def test_settings_copy_refuses_bad_source_before_writing(self):
        source, target = self.home / 'old-config', self.home / 'new-config'
        source.mkdir(mode=0o700)
        target.mkdir(mode=0o700)
        (source / 'settings.json').write_text('{"uiScale": 100}')
        (source / 'settings.json').chmod(0o600)
        bad = source / 'bookmarks.json'
        bad.write_text('{"version": 2, "bookmarks": []}')
        bad.chmod(0o600)
        with self.assertRaises(SettingsCopyError):
            copy_settings(source, target)
        self.assertEqual(list(target.iterdir()), [])
        bad.unlink()
        bad.symlink_to(source / 'settings.json')
        with self.assertRaises(OSError):
            copy_settings(source, target)
        self.assertEqual(list(target.iterdir()), [])

    def test_mime_apply_preserves_unrelated_changes_and_conflicts(self):
        config = self.home / 'mime-config'
        config.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        path.write_bytes(applied + b'text/plain=editor.desktop;\n')
        path.chmod(0o600)
        result = apply_mime_restore(config, before, applied)
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(path.read_bytes(), before + b'text/plain=editor.desktop;\n')
        path.write_bytes(b'[Default Applications]\ninode/directory=third.desktop;\n')
        result = apply_mime_restore(config, before, applied)
        self.assertEqual(result.status, 'changed-by-others')
        self.assertIn(b'third.desktop', path.read_bytes())

    def test_mime_apply_detects_change_before_replace(self):
        config = self.home / 'mime-config'
        config.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        other = b'[Default Applications]\ninode/directory=third.desktop;\n'
        path.write_bytes(applied)
        path.chmod(0o600)
        def change(*args):
            result = plan_associations(*args)
            path.write_bytes(other)
            return result
        with patch('tests.experiments.mime_restore_apply.plan_associations', side_effect=change):
            with self.assertRaises(MimeApplyError):
                apply_mime_restore(config, before, applied)
        self.assertEqual(path.read_bytes(), other)
        self.assertTrue(any(p.name.startswith('.dpane-mime-') for p in config.iterdir()))

    def test_mime_journal_recovers_target_and_retains_unrelated_later_changes(self):
        config, state = self.home / 'mime-config', self.home / 'mime-recovery'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\ntext/plain=old.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=old.desktop;\n'
        path.write_bytes(before)
        path.chmod(0o600)
        journal = MimeRecoveryJournal(config, state)
        journal.begin()
        with self.assertRaises(MimeJournalError):
            journal.restore()
        path.write_bytes(applied)
        journal.capture_applied()
        path.write_bytes(applied.replace(b'text/plain=old.desktop;', b'text/plain=later.desktop;'))
        result = journal.restore()
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(path.read_bytes(), before.replace(b'text/plain=old.desktop;', b'text/plain=later.desktop;'))
        self.assertEqual({p.name for p in state.iterdir()}, {'before.json', 'applied.json'})

    def test_isolated_mime_journal_retains_later_change_to_untouched_directory_key(self):
        # This test exercises a text plan and isolated journal, not the formal
        # CLI: effective-default and concurrent-writer checks remain required.
        from mime_restore_plan import plan_candidate_association
        config, state = self.home / 'mime-config', self.home / 'mime-recovery'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        before = (b'[Default Applications]\ninode/directory=old.desktop;\n'
                  b'[Added Associations]\ninode/directory=old.desktop;\n')
        applied = plan_candidate_association(before, 'dpane.desktop')
        path.write_bytes(before)
        path.chmod(0o600)
        journal = MimeRecoveryJournal(config, state)
        journal.begin()
        path.write_bytes(applied)
        journal.capture_applied()
        later = applied.replace(b'inode/directory=old.desktop;\n',
                                b'inode/directory=external.desktop;\n', 1)
        path.write_bytes(later)
        result = journal.restore()
        self.assertEqual(result.status, 'restore-target')
        self.assertEqual(path.read_bytes(), before.replace(b'inode/directory=old.desktop;\n',
                                                           b'inode/directory=external.desktop;\n', 1))

    def test_mime_journal_stops_on_corruption_or_later_target_change(self):
        config, state = self.home / 'mime-config', self.home / 'mime-recovery'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        later = b'[Default Applications]\ninode/directory=third.desktop;\n'
        path.write_bytes(before)
        path.chmod(0o600)
        journal = MimeRecoveryJournal(config, state)
        journal.begin()
        path.write_bytes(applied)
        journal.capture_applied()
        path.write_bytes(later)
        self.assertEqual(journal.restore().status, 'changed-by-others')
        self.assertEqual(path.read_bytes(), later)
        (state / 'before.json').write_bytes(b'{}')
        with self.assertRaises(MimeJournalError):
            journal.restore()
        self.assertEqual(path.read_bytes(), later)

    def test_mime_journal_restores_isolated_gio_change(self):
        config, state = self.home / 'mime-config', self.home / 'mime-recovery'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        apps = self.home / 'data/applications'
        apps.mkdir(mode=0o700)
        for name in ('other', 'dpane-probe'):
            (apps / f'{name}.desktop').write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), XDG_CONFIG_DIRS=str(self.home / 'empty'),
                   XDG_DATA_HOME=str(self.home / 'data'), XDG_DATA_DIRS=str(self.home / 'empty'),
                   XDG_CURRENT_DESKTOP='XFCE')
        path = config / 'mimeapps.list'
        path.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\ntext/plain=old.desktop;\n')
        path.chmod(0o600)
        journal = MimeRecoveryJournal(config, state)
        journal.begin()
        code = ('from gi.repository import Gio; a=Gio.DesktopAppInfo.new("dpane-probe.desktop"); '
                'assert a and a.set_as_default_for_type("inode/directory")')
        subprocess.run(['/usr/bin/python3', '-c', code], env=env, check=True)
        journal.capture_applied()
        path.write_bytes(path.read_bytes().replace(b'text/plain=old.desktop;', b'text/plain=later.desktop;'))
        result = journal.restore()
        self.assertEqual(result.status, 'restore-target')
        query = ('from gi.repository import Gio; a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
                 'print(a.get_id() if a else "none")')
        output = subprocess.check_output(['/usr/bin/python3', '-c', query], env=env, text=True).strip()
        self.assertEqual(output, 'other.desktop')
        self.assertIn(b'text/plain=later.desktop;', path.read_bytes())

    def test_mime_journal_reports_prior_file_absence_without_deleting_new_file(self):
        config, state = self.home / 'mime-config', self.home / 'mime-recovery'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        path = config / 'mimeapps.list'
        journal = MimeRecoveryJournal(config, state)
        journal.begin()
        path.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
        path.chmod(0o600)
        journal.capture_applied()
        result = journal.restore()
        self.assertEqual(result.status, 'restore-target')
        self.assertTrue(result.prior_file_absent)
        self.assertTrue(path.exists())
        self.assertNotIn(b'inode/directory=', path.read_bytes())

    def test_linked_recovery_rechecks_bytes_after_validator(self):
        with registry.initialize() as handle:
            handle.create('operation.pending', b'first')
            pending = handle.read('operation.pending')
            real_unlink = os.unlink
            def fail_pending(path, *args, **kwargs):
                if path == 'operation.pending':
                    raise OSError('injected')
                return real_unlink(path, *args, **kwargs)
            with patch.object(os, 'unlink', side_effect=fail_pending):
                with self.assertRaises(registry.RegistryError):
                    handle.commit(pending)
        def change(data):
            (self.area / 'operation.pending').write_bytes(b'changed')
        with self.assertRaises(registry.RegistryError):
            registry.recover_first_commit(validate=change)
        self.assertTrue((self.area / 'operation.pending').exists())
        self.assertTrue((self.area / 'operation.committed').exists())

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
