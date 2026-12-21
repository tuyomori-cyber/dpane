"""Isolated formal MIME recovery lifecycle; never invokes GIO or user XDG."""
import errno
import hashlib
import json
import importlib.util
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import installation_install
import installation_paths
import installation_registry
import mime_recovery
import candidate_desktop


class MimeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home, self.config = root / 'home', root / 'config'
        self.home.mkdir(mode=0o700); self.config.mkdir(mode=0o700)
        payload, entry = root / 'payload', root / 'entry'
        payload.mkdir(mode=0o700); entry.mkdir(mode=0o700)
        (payload / 'dpane').write_text('#!/usr/bin/python3\n')
        (payload / 'candidate-requirements.json').write_text(json.dumps(
            {'schema': 1, 'entry_format': 1, 'record_format': 1,
             'payload_abi': 1, 'admin_format': 1, 'version': '1.0'}))
        (payload / 'candidate-requirements.json').chmod(0o600)
        (entry / 'dpane-entry').write_text('#!/usr/bin/python3\n')
        for path in (payload / 'dpane', entry / 'dpane-entry'):
            path.chmod(0o700)
        account = patch.object(installation_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start(); self.addCleanup(account.stop)
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info); values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_paths.os, 'fstat', side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_paths.os, 'stat',
                                  side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start(); stat_patch.start()
        self.addCleanup(fstat.stop); self.addCleanup(stat_patch.stop)
        installation_install.FormalInstaller(payload, entry).install('1.0')
        enabled = patch.object(mime_recovery, 'ENABLED', True)
        enabled.start(); self.addCleanup(enabled.stop)
        apply_enabled = patch.object(mime_recovery, 'APPLY_ENABLED', True)
        apply_enabled.start(); self.addCleanup(apply_enabled.stop)
        legacy = patch.object(mime_recovery, 'ALLOW_LEGACY_FOR_TEST', True)
        legacy.start(); self.addCleanup(legacy.stop)
        desktop = patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop')
        desktop.start(); self.addCleanup(desktop.stop)

    def test_group_writable_mime_refuses_known_other_member_and_acl(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(original)
        target.chmod(0o664)
        directory = os.open(self.config, os.O_RDONLY | os.O_DIRECTORY)
        try:
            other = SimpleNamespace(pw_gid=target.stat().st_gid, pw_uid=os.getuid() + 1)
            with patch.object(installation_paths.pwd, 'getpwall', return_value=[other]):
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._read(directory)
            subprocess.run(['setfacl', '-m', f'u:{os.getuid()}:rw', str(target)], check=True)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery._read(directory)
            self.assertEqual(target.read_bytes(), original)
        finally:
            os.close(directory)

    def test_target_snapshot_is_bound_and_later_unrelated_change_stops_recovery(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\ntext/plain=editor.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=external.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                record = json.loads(handle.read('operation.committed')[0])
                self.assertEqual(record['operation'], 'mime-change')
                self.assertEqual(record['mime_recovery']['target_directory'], str(self.config))
                self.assertTrue(handle.mime_names())
            later = target.read_bytes() + b'application/pdf=viewer.desktop;\n'
            target.write_bytes(later)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), later)
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_xfce_specific_source_refuses_before_any_journal_write(self):
        specific = self.config / 'xfce-mimeapps.list'
        specific.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); specific.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.begin()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())

    def test_candidate_is_disabled_before_opening_registry(self):
        with patch.object(mime_recovery, 'ENABLED', False), \
                patch.object(mime_recovery.registry, 'acquire') as acquire:
            for operation in (mime_recovery.begin, mime_recovery.capture_applied, mime_recovery.restore):
                with self.subTest(operation=operation.__name__), self.assertRaises(mime_recovery.MimeRecoveryError):
                    operation()
            acquire.assert_not_called()

    def test_default_change_remains_separately_disabled(self):
        with patch.object(mime_recovery, 'APPLY_ENABLED', False), \
                patch.object(mime_recovery.registry, 'acquire') as acquire:
            for operation in (mime_recovery.begin, mime_recovery.apply_planned, mime_recovery.capture_applied):
                with self.subTest(operation=operation.__name__), self.assertRaises(mime_recovery.MimeRecoveryError):
                    operation()
            acquire.assert_not_called()

    def test_unset_config_home_resolves_from_home_environment(self):
        with patch.dict(os.environ, {'HOME': str(self.config)}, clear=True):
            self.assertEqual(mime_recovery._target_directory(), str(self.config / '.config'))

    def test_replaced_parent_between_capture_and_restore_is_rejected(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            moved = self.config.with_name('old-config')
            self.config.rename(moved)
            self.config.mkdir(mode=0o700)
            target.write_bytes(applied); target.chmod(0o600)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), applied)
            self.assertEqual((moved / 'mimeapps.list').read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_restore_preserves_original_mode(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before); target.chmod(0o640)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            mime_recovery.restore()
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)

    def test_admin_restore_read_failure_preserves_state_and_retries(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        admin_path = Path(__file__).parents[1] / 'packaging/release/admin.py'
        spec = importlib.util.spec_from_file_location('mime_failure_admin', admin_path)
        admin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admin)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                records = {name: handle.read(name) for name in handle.names() | handle.mime_names()}
            with patch('sys.argv', ['dpane-admin', 'restore-default-file-manager']), \
                    patch.object(mime_recovery, '_read', side_effect=OSError(errno.EIO, 'injected read failure')), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(admin.main(), 3)
            self.assertIn('restore-default-file-manager', output.getvalue())
            self.assertIn('injected read failure', output.getvalue())
            self.assertIn(str(target), output.getvalue())
            self.assertIn('inspect', output.getvalue())
            self.assertEqual(target.read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual({name: handle.read(name) for name in handle.names() | handle.mime_names()}, records)
            with patch('sys.argv', ['dpane-admin', 'restore-default-file-manager']), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(admin.main(), 0)
            self.assertEqual(target.read_bytes(), before)

    def test_extended_attributes_are_not_discarded(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        try:
            os.setxattr(target, 'user.dpane-test', b'keep')
        except OSError as error:
            self.skipTest(f'extended attributes unavailable: {error}')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.begin()
        self.assertEqual(os.getxattr(target, 'user.dpane-test'), b'keep')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())

    def test_planned_snapshot_rejects_unrelated_change_during_application(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\ntext/plain=editor.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=editor.desktop;\n'
        changed = planned.replace(b'editor.desktop', b'external.desktop')
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), changed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.read(installation_registry.MIME_APPLIED)[0], planned)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertNotIn(installation_registry.MIME_METADATA, handle.mime_names())

    def test_planned_snapshot_exact_match_can_be_restored_in_isolation(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            mime_recovery.restore()
        self.assertEqual(target.read_bytes(), before)

    def test_planned_apply_refuses_unrelated_changes_in_proposed_bytes(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\ntext/plain=editor.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\ntext/plain=external.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((self.config / '.dpane-mime-apply').exists())

    def test_planned_apply_restores_initial_absence(self):
        target = self.config / 'mimeapps.list'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), planned)
            mime_recovery.restore()
            self.assertFalse(target.exists())

    def test_apply_refuses_same_content_file_replacement_and_keeps_journal(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            replacement = self.config / 'replacement'
            replacement.write_bytes(before); replacement.chmod(0o600)
            os.replace(replacement, target)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), before)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(len(handle.mime_names()), 3)

    def test_unknown_mime_temporary_prevents_apply(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            extra = self.config / '.dpane-mime-unknown'
            extra.write_bytes(b'preserve')
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.apply_planned()
            self.assertEqual(extra.read_bytes(), b'preserve')
            self.assertEqual(target.read_bytes(), before)

    def test_restore_refuses_lock_conflict_and_replaced_applied_file(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with installation_registry.acquire(shared=True, mime_recovery=True):
                with self.assertRaises(installation_registry.RegistryError):
                    mime_recovery.restore()
            replacement = self.config / 'replacement'
            replacement.write_bytes(planned); replacement.chmod(0o600)
            os.replace(replacement, target)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), planned)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_missing_complete_journal_blocks_ordinary_management(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            records = self.home / '.local/state/dpane-installation-records'
            for name in installation_registry.MIME_RECORDS:
                (records / name).unlink()
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()
            installer = installation_install.FormalInstaller(Path(self.tmp.name) / 'payload',
                                                                Path(self.tmp.name) / 'entry')
            requirements = Path(self.tmp.name) / 'payload/candidate-requirements.json'
            value = json.loads(requirements.read_text())
            value['version'] = '1.1'
            requirements.write_text(json.dumps(value))
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
            self.assertEqual(target.read_bytes(), planned)
            self.assertFalse((records / installation_registry.PENDING).exists())

    def test_association_only_roundtrip_with_single_isolated_journal(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        proposed = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=proposed)
            mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), proposed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
                mime_recovery.validate_for_launch(handle)
            self.assertEqual(mime_recovery.restore(), 'restore-target')
            self.assertEqual(target.read_bytes(), before)

    def test_association_only_restore_keeps_external_change(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        proposed = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=proposed)
            mime_recovery.apply_planned()
            changed = proposed + b'text/plain=other.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), changed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_association_apply_interruption_preserves_evidence(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        proposed = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=proposed)
            with patch.object(mime_recovery, '_publish_applied', side_effect=OSError('injected')):
                with self.assertRaises(OSError):
                    mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), proposed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {installation_registry.MIME_BEFORE,
                                 installation_registry.MIME_PREPARE, installation_registry.MIME_APPLIED})
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()

    def test_same_bytes_at_new_inode_cannot_reuse_candidate_journal_identity(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        proposed = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=proposed)
            mime_recovery.apply_planned()
            replacement = self.config / 'replacement'
            replacement.write_bytes(proposed)
            replacement.chmod(0o600)
            os.replace(replacement, target)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), proposed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_isolated_prepared_file_identity_survives_replacement(self):
        target = self.config / 'mimeapps.list'
        staged = self.config / 'prepared'
        target.write_bytes(b'old')
        staged.write_bytes(b'new')
        staged.chmod(0o600)
        with staged.open('rb') as stream:
            os.fsync(stream.fileno())
            identity = (os.fstat(stream.fileno()).st_dev, os.fstat(stream.fileno()).st_ino)
        os.replace(staged, target)
        current = target.stat()
        self.assertEqual((current.st_dev, current.st_ino), identity)
        self.assertEqual(target.read_bytes(), b'new')

    def test_reserved_layered_metadata_blocks_ordinary_use_and_is_preserved(self):
        with installation_registry.acquire(mime_recovery=True) as handle:
            handle.create(installation_registry.MIME_NEXT_METADATA, b'partial')
        with self.assertRaises(installation_registry.RegistryError):
            installation_registry.acquire()
        with installation_registry.acquire(mime_recovery=True) as handle:
            self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.validate_for_launch(handle)
            self.assertEqual(handle.read(installation_registry.MIME_NEXT_METADATA)[0], b'partial')
            with self.assertRaises(installation_registry.RegistryError):
                handle.remove_mime(installation_registry.MIME_NEXT_METADATA,
                                   handle.read(installation_registry.MIME_NEXT_METADATA))

    def test_desktop_candidate_preparation_and_creation_are_fail_closed(self):
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', return_value='other.desktop'):
            with installation_registry.acquire(mime_recovery=True) as handle:
                value = candidate_desktop._prepare(handle)
                self.assertEqual(value['candidate_id'], mime_recovery.DESKTOP_ID)
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE})
                self.assertEqual(target.read_bytes(), before)
                self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())
                metadata = candidate_desktop._create(handle)
                candidate = apps / mime_recovery.DESKTOP_ID
                self.assertTrue(candidate.is_file())
                self.assertEqual(candidate.stat().st_ino, metadata['identity'][1])
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE,
                                                       installation_registry.DESKTOP_METADATA})
                candidate_desktop._validate_candidate(handle)
                candidate.write_bytes(b'foreign change')
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    candidate_desktop._validate_candidate(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_lower_config_default_preflight_rejects_ambiguous_sources(self):
        import candidate_default_probe
        lower = Path(self.tmp.name) / 'lower'
        lower.mkdir(mode=0o700)
        system = lower / 'mimeapps.list'
        system.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        system.chmod(0o600)
        env = {'XDG_CONFIG_DIRS': str(lower), 'XDG_CURRENT_DESKTOP': 'XFCE'}
        with patch.dict(os.environ, env, clear=False):
            self.assertTrue(candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop'))
            self.assertTrue(candidate_default_probe.candidate_preflight(
                b'[Default Applications]\ntext/plain=editor.desktop;\n', 'other.desktop', 'dpane.desktop'))
            self.assertFalse(candidate_default_probe.candidate_preflight(None, 'different.desktop', 'dpane.desktop'))
            self.assertFalse(candidate_default_probe.candidate_preflight(
                b'[Default Applications]\ninode/directory=different.desktop;\n', 'other.desktop', 'dpane.desktop'))
            self.assertFalse(candidate_default_probe.candidate_preflight(
                b'[Removed Associations]\ninode/directory=other.desktop;\n', 'other.desktop', 'dpane.desktop'))
            system.write_bytes(b'[Default Applications]\ninode/directory=different.desktop;\n')
            self.assertFalse(candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop'))
            system.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            with patch.dict(os.environ, {'XDG_CURRENT_DESKTOP': 'OTHER'}, clear=False):
                self.assertFalse(candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop'))
            specific = lower / 'xfce-mimeapps.list'
            specific.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
            with self.assertRaises(candidate_default_probe.CandidateProbeError):
                candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop')
            specific.unlink()
            system.chmod(0o666)
            self.assertFalse(candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop'))
            system.unlink()
            system.symlink_to(self.config / 'missing')
            with self.assertRaises(OSError):
                candidate_default_probe.candidate_preflight(None, 'other.desktop', 'dpane.desktop')

    def test_candidate_preparation_keeps_initial_install_marker(self):
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', return_value='other.desktop'):
            with installation_registry.acquire(mime_recovery=True) as handle:
                committed = handle.read(installation_registry.COMMITTED)[0]
                marker = candidate_desktop._json({'schema': 1, 'install_sha256': hashlib.sha256(committed).hexdigest()})
                handle.create(installation_registry.CANDIDATE_PENDING, marker)
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
                self.assertTrue((apps / mime_recovery.DESKTOP_ID).is_file())
                self.assertEqual(handle.read(installation_registry.CANDIDATE_PENDING)[0], marker)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED,
                                                 installation_registry.CANDIDATE_PENDING})

    def test_desktop_candidate_preparation_refuses_existing_foreign_file(self):
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        foreign = apps / mime_recovery.DESKTOP_ID
        foreign.write_bytes(b'foreign')
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', return_value='other.desktop'):
            with installation_registry.acquire(mime_recovery=True) as handle:
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    candidate_desktop._prepare(handle)
                self.assertEqual(handle.mime_names(), set())
        self.assertEqual(foreign.read_bytes(), b'foreign')

    def test_desktop_candidate_unexpected_default_change_rolls_back_candidate(self):
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        candidate = apps / mime_recovery.DESKTOP_ID
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        def query():
            return 'changed.desktop' if candidate.exists() else 'other.desktop'
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', side_effect=query):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    candidate_desktop._create(handle)
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE})
            self.assertFalse(candidate.exists())
            self.assertEqual(target.read_bytes(), before)

    def test_candidate_rollback_preserves_candidate_when_configuration_changed(self):
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        candidate = apps / mime_recovery.DESKTOP_ID
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        changed = before + b'text/plain=external.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        def query():
            if candidate.exists():
                target.write_bytes(changed)
                return 'changed.desktop'
            return 'other.desktop'
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', side_effect=query):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    candidate_desktop._create(handle)
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE})
            self.assertTrue(candidate.exists())
            self.assertEqual(target.read_bytes(), changed)

    def test_candidate_association_preparation_binds_desktop_records(self):
        from mime_restore_plan import plan_candidate_association
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home)}
        with patch.dict(os.environ, env, clear=False), \
                patch('candidate_default_probe._query_effective', return_value='other.desktop'):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            planned = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
            mime_recovery.begin(planned=planned, candidate=True)
            with installation_registry.acquire(mime_recovery=True) as handle:
                _, _, prepared = mime_recovery._prepared(handle)
                self.assertEqual(prepared['schema'], 3)
                self.assertEqual(prepared['desktop_prepare_sha256'], hashlib.sha256(
                    handle.read(installation_registry.DESKTOP_PREPARE)[0]).hexdigest())
                self.assertEqual(prepared['desktop_metadata_sha256'], hashlib.sha256(
                    handle.read(installation_registry.DESKTOP_METADATA)[0]).hexdigest())
            self.assertEqual(target.read_bytes(), before)

    def test_desktop_candidate_creation_with_private_gio_preserves_default(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        target = self.config / 'mimeapps.list'
        before = (b'[Default Applications]\ninode/directory=other.desktop;\n'
                  b'[Added Associations]\ninode/directory=other.desktop;\n')
        target.write_bytes(before)
        target.chmod(0o600)
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir(mode=0o700)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CONFIG_DIRS': str(empty), 'XDG_DATA_DIRS': str(empty),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home), 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test-bus'}
        with patch.dict(os.environ, env, clear=False):
            with installation_registry.acquire(mime_recovery=True) as handle:
                initial = handle.read(installation_registry.COMMITTED)[0]
                marker = candidate_desktop._json({'schema': 1, 'install_sha256': hashlib.sha256(initial).hexdigest()})
                handle.create(installation_registry.CANDIDATE_PENDING, marker)
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
                candidate_desktop._validate_candidate(candidate_desktop._candidate_install_view(handle))
                self.assertEqual(candidate_desktop.candidate_default_probe._query_effective(), 'other.desktop')
                self.assertEqual(handle.mime_names(), {installation_registry.DESKTOP_PREPARE,
                                                       installation_registry.DESKTOP_METADATA})
            self.assertEqual(target.read_bytes(), before)
            self.assertTrue((apps / mime_recovery.DESKTOP_ID).is_file())
            planned = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
            mime_recovery.begin(planned=planned, candidate=True)
            mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), planned)
            self.assertEqual(candidate_desktop.candidate_default_probe._query_effective(), 'other.desktop')
            self.assertIn(mime_recovery.DESKTOP_ID, candidate_desktop.candidate_default_probe._query_associated())
            with installation_registry.acquire(mime_recovery=True) as handle:
                metadata = json.loads(handle.read(installation_registry.MIME_METADATA)[0])
                candidate_desktop._validate_candidate(candidate_desktop._candidate_install_view(handle),
                    after_config=planned, after_identity=metadata['applied_identity'], metadata_ready=True, active=True)
                (apps / mime_recovery.DESKTOP_ID).chmod(0o644)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    candidate_desktop._finalize_candidate_install(handle)
                self.assertIn(installation_registry.CANDIDATE_PENDING, handle.names())
                (apps / mime_recovery.DESKTOP_ID).chmod(0o600)
                candidate_desktop._finalize_candidate_install(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                mime_recovery.validate_for_launch(handle)
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS |
                                 {installation_registry.DESKTOP_PREPARE, installation_registry.DESKTOP_METADATA})
            nested = plan_default_change(planned, mime_recovery.DESKTOP_ID)
            child = os.fork()
            if child == 0:
                with installation_registry.acquire(mime_recovery=True) as child_handle:
                    mime_recovery._begin_nested_default(child_handle, nested)
                os._exit(73)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                records = {name: handle.read(name) for name in handle.names() | handle.mime_names()}
            with patch.object(mime_recovery, '_read', side_effect=OSError(errno.EIO, 'injected default read failure')):
                with self.assertRaises(candidate_desktop.CandidateDesktopError) as stopped:
                    mime_recovery.set_default_file_manager()
            self.assertIn('injected default read failure', str(stopped.exception))
            self.assertIn(str(target), str(stopped.exception))
            self.assertEqual(target.read_bytes(), planned)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual({name: handle.read(name) for name in handle.names() | handle.mime_names()}, records)
            external = planned + b'text/plain=external.desktop;\n'
            target.write_bytes(external)
            with self.assertRaises(ValueError):
                mime_recovery.set_default_file_manager()
            self.assertEqual(target.read_bytes(), external)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.read(installation_registry.MIME_BEFORE)[0], before)
            target.write_bytes(planned)
            with patch.object(candidate_desktop.candidate_default_probe, '_query_effective',
                              return_value='external.desktop'):
                with self.assertRaises(ValueError):
                    mime_recovery.set_default_file_manager()
            self.assertEqual(target.read_bytes(), planned)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.read(installation_registry.MIME_BEFORE)[0], before)
            child = os.fork()
            if child == 0:
                create = installation_registry.RegistryHandle.create
                def exit_after_metadata(handle, name, data):
                    create(handle, name, data)
                    if name == installation_registry.MIME_DEFAULT_METADATA:
                        os._exit(75)
                with patch.object(installation_registry.RegistryHandle, 'create', new=exit_after_metadata):
                    mime_recovery.set_default_file_manager()
                os._exit(76)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 75)
            self.assertEqual(target.read_bytes(), nested)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                records = {name: handle.read(name) for name in handle.names() | handle.mime_names()}
            with patch.object(mime_recovery, '_read', side_effect=OSError(errno.EIO, 'injected default read failure')):
                with self.assertRaises(candidate_desktop.CandidateDesktopError) as stopped:
                    mime_recovery.set_default_file_manager()
            self.assertIn('injected default read failure', str(stopped.exception))
            self.assertIn(str(target), str(stopped.exception))
            self.assertEqual(target.read_bytes(), nested)
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual({name: handle.read(name) for name in handle.names() | handle.mime_names()}, records)
            external = nested + b'text/plain=external.desktop;\n'
            target.write_bytes(external)
            with self.assertRaises(ValueError):
                mime_recovery.set_default_file_manager()
            self.assertEqual(target.read_bytes(), external)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.read(installation_registry.MIME_BEFORE)[0], before)
            target.write_bytes(nested)
            with patch.object(candidate_desktop.candidate_default_probe, '_query_effective',
                              return_value='external.desktop'):
                with self.assertRaises(ValueError):
                    mime_recovery.set_default_file_manager()
            self.assertEqual(target.read_bytes(), nested)
            mime_recovery.set_default_file_manager()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery.validate_for_launch(handle)
                self.assertEqual(candidate_desktop.candidate_default_probe._query_effective(),
                                 mime_recovery.DESKTOP_ID)
                desktop = apps / mime_recovery.DESKTOP_ID
                desktop.chmod(0o644)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    mime_recovery._stage_nested_rebound(handle)
                self.assertEqual(target.read_bytes(), nested)
                desktop.chmod(0o600)
                layout = installation_paths.release_layout()
                (layout.parent / 'entry').rename(layout.parent / 'entry-unavailable')
                (layout.parent / 'runtime').rename(layout.parent / 'runtime-unavailable')
                with patch.object(candidate_desktop.candidate_default_probe, '_query_effective',
                                  side_effect=RuntimeError('GIO unavailable')):
                    mime_recovery._load_committed_nested_default(handle)
                    mime_recovery._stage_nested_rebound(handle)
                    mime_recovery._load_committed_nested_default(handle, allow_next=True)
                    mime_recovery._restore_nested_default(handle)
                    mime_recovery._load_rebound_state(handle)
                    mime_recovery._restore_rebound_settings(handle)
                    with patch.object(handle, 'remove_nested_mime_record', side_effect=OSError('injected cleanup failure')):
                        with self.assertRaises(OSError):
                            mime_recovery._finalize_candidate_cleanup(handle)
                    mime_recovery._restore_candidate(handle)
                    self.assertEqual(handle.mime_names(), set())
                self.assertEqual(candidate_desktop.candidate_default_probe._query_effective(), 'other.desktop')
                self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())
            self.assertEqual(target.read_bytes(), before)
            with installation_registry.acquire(shared=True) as clean_handle:
                self.assertEqual(clean_handle.names(), {installation_registry.COMMITTED})

    def test_candidate_association_can_be_restored_without_default_change(self):
        from mime_restore_plan import plan_candidate_association
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CONFIG_DIRS': str(empty), 'XDG_DATA_DIRS': str(empty),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home), 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test-bus'}
        with patch.dict(os.environ, env, clear=False):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            mime_recovery.begin(planned=plan_candidate_association(before, mime_recovery.DESKTOP_ID), candidate=True)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                layout = installation_paths.release_layout()
                (layout.parent / 'entry').rename(layout.parent / 'entry-unavailable')
                (layout.parent / 'runtime').rename(layout.parent / 'runtime-unavailable')
                desktop = apps / mime_recovery.DESKTOP_ID
                desktop.chmod(0o644)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    mime_recovery._restore_candidate_association(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                desktop.chmod(0o600)
                with patch.object(candidate_desktop.candidate_default_probe, '_query_effective',
                                  side_effect=RuntimeError('GIO unavailable')):
                    mime_recovery._restore_candidate_association(handle)
                self.assertEqual(target.read_bytes(), before)
                self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertIn(installation_registry.DESKTOP_METADATA, handle.mime_names())
                foreign = apps / mime_recovery.DESKTOP_ID
                foreign.write_bytes(b'foreign replacement')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._finalize_candidate_cleanup(handle)
                self.assertEqual(handle.mime_names(), set(mime_recovery._CANDIDATE_CLEANUP_ORDER))
                foreign.unlink()
                with patch.object(handle, 'remove_desktop_record', side_effect=OSError('injected cleanup failure')):
                    with self.assertRaises(OSError):
                        mime_recovery._finalize_candidate_cleanup(handle)
                self.assertEqual(handle.mime_names(), set(mime_recovery._CANDIDATE_CLEANUP_ORDER[2:]))
                mime_recovery._restore_candidate(handle)
                self.assertEqual(handle.mime_names(), set())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})

    def test_rebound_inode_reuse_recreates_only_its_exclusive_temporary(self):
        directory = os.open(self.config, os.O_RDONLY | os.O_DIRECTORY)
        first = os.open('.dpane-mime-rebound', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        actual = os.fstat(first)
        original_fstat, original_stat = os.fstat, os.stat
        synthetic_inode = actual.st_ino + 10**12
        def substituted(info):
            parts = list(info)
            parts[1] = synthetic_inode
            return os.stat_result(parts)
        def fake_fstat(fd):
            info = original_fstat(fd)
            return substituted(info) if fd == first else info
        def fake_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            return substituted(info) if path == '.dpane-mime-rebound' else info
        verified = []
        try:
            with patch.object(mime_recovery.os, 'fstat', side_effect=fake_fstat), \
                    patch.object(mime_recovery.os, 'stat', side_effect=fake_stat):
                replacement = mime_recovery._avoid_reused_rebound_inode(
                    directory, '.dpane-mime-rebound', first,
                    [actual.st_dev, synthetic_inode, 0o600], lambda: verified.append(True))
            try:
                current = os.fstat(replacement)
                self.assertNotEqual((current.st_dev, current.st_ino), (actual.st_dev, actual.st_ino))
                self.assertEqual(verified, [True])
                self.assertEqual(os.listdir(directory), ['.dpane-mime-rebound'])
            finally:
                os.close(replacement)
        finally:
            os.close(directory)

    def test_rebound_inode_reuse_unlink_failure_preserves_temporary(self):
        directory = os.open(self.config, os.O_RDONLY | os.O_DIRECTORY)
        first = os.open('.dpane-mime-rebound', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        info = os.fstat(first)
        try:
            with patch.object(mime_recovery.os, 'unlink', side_effect=OSError('injected unlink failure')):
                with self.assertRaises(OSError):
                    mime_recovery._avoid_reused_rebound_inode(
                        directory, '.dpane-mime-rebound', first,
                        [info.st_dev, info.st_ino, 0o600], lambda: None)
            self.assertEqual(os.listdir(directory), ['.dpane-mime-rebound'])
            self.assertEqual(os.fstat(first).st_ino, info.st_ino)
        finally:
            os.close(first)
            os.close(directory)

    def _rebound_collision_interrupted_after_unlink(self, *, process_exit, after_recreate=False):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                names = handle.names()
                mime_names = handle.mime_names()
                records = {name: handle.read(name) for name in names | mime_names}
                original_helper = mime_recovery._avoid_reused_rebound_inode
                original_fsync = os.fsync
                original_open = os.open
                def force_collision(config, temporary, fd, old_identity, verify):
                    first = os.fstat(fd)
                    if after_recreate:
                        def stop_after_recreate(name, *args, **kwargs):
                            result = original_open(name, *args, **kwargs)
                            if name == temporary:
                                os._exit(81)
                            return result
                        with patch.object(mime_recovery.os, 'open', side_effect=stop_after_recreate):
                            return original_helper(config, temporary, fd,
                                                   [first.st_dev, first.st_ino, old_identity[2]], verify)
                    def stop_after_unlink(sync_fd):
                        if sync_fd == config and not (self.config / temporary).exists():
                            if process_exit:
                                os._exit(79)
                            raise OSError('injected fsync failure')
                        return original_fsync(sync_fd)
                    with patch.object(mime_recovery.os, 'fsync', side_effect=stop_after_unlink):
                        return original_helper(config, temporary, fd,
                                               [first.st_dev, first.st_ino, old_identity[2]], verify)
                if process_exit:
                    child = os.fork()
                    if child == 0:
                        with patch.object(mime_recovery, '_avoid_reused_rebound_inode', side_effect=force_collision):
                            mime_recovery._stage_nested_rebound(handle)
                        os._exit(80)
                    _, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 81 if after_recreate else 79)
                else:
                    with patch.object(mime_recovery, '_avoid_reused_rebound_inode', side_effect=force_collision):
                        with self.assertRaises(OSError):
                            mime_recovery._stage_nested_rebound(handle)
                self.assertEqual(handle.names(), names)
                self.assertEqual(handle.mime_names(), mime_names)
                for name, expected in records.items():
                    self.assertEqual(handle.read(name), expected)
                self.assertEqual(target.read_bytes(), planned)
                temporary = self.config / '.dpane-mime-rebound'
                if after_recreate:
                    self.assertTrue(temporary.exists())
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._stage_nested_rebound(handle)
                    self.assertEqual(target.read_bytes(), planned)
                    for name, expected in records.items():
                        self.assertEqual(handle.read(name), expected)
                else:
                    self.assertFalse(temporary.exists())
                    mime_recovery._stage_nested_rebound(handle)
                    mime_recovery._restore_nested_default(handle)
                    self.assertEqual(target.read_bytes(), associated)

    def test_rebound_collision_fsync_failure_can_retry(self):
        self._rebound_collision_interrupted_after_unlink(process_exit=False)

    def test_rebound_collision_process_exit_can_retry(self):
        self._rebound_collision_interrupted_after_unlink(process_exit=True)

    def test_rebound_collision_exit_after_recreate_preserves_evidence(self):
        self._rebound_collision_interrupted_after_unlink(process_exit=True, after_recreate=True)

    def test_previous_rebound_identity_rejection_preserves_state_and_blocks_retry(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        original = mime_recovery._rebind_applied_identity
        def force_old_inode(prepared, applied, metadata, identity):
            return original(prepared, applied, metadata, metadata['applied_identity'])
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, plan_default_change(associated, 'dpane.desktop'))
                mime_recovery._apply_nested_default(handle)
                names = handle.names()
                mime_names = handle.mime_names()
                records = {name: handle.read(name) for name in names | mime_names}
                with patch.object(mime_recovery, '_rebind_applied_identity', side_effect=force_old_inode):
                    with self.assertRaises(mime_recovery.MimeRecoveryError):
                        mime_recovery._stage_nested_rebound(handle)
                self.assertEqual(target.read_bytes(), planned)
                self.assertEqual((self.config / '.dpane-mime-rebound').read_bytes(), associated)
                self.assertEqual(handle.names(), names)
                self.assertEqual(handle.mime_names(), mime_names)
                for name, expected in records.items():
                    self.assertEqual(handle.read(name), expected)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._stage_nested_rebound(handle)

    def test_candidate_restore_retries_after_collision_sync_failure(self):
        from mime_restore_plan import plan_candidate_association
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CONFIG_DIRS': str(empty), 'XDG_DATA_DIRS': str(empty),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home), 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test-bus'}
        with patch.dict(os.environ, env, clear=False):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            association = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
            mime_recovery.begin(planned=association, candidate=True)
            mime_recovery.apply_planned()
            mime_recovery.set_default_file_manager()
            changed = target.read_bytes()
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                names = handle.names()
                mime_names = handle.mime_names()
                records = {name: handle.read(name) for name in names | mime_names}
            original_helper = mime_recovery._avoid_reused_rebound_inode
            original_fsync = os.fsync
            def force_collision(config, temporary, fd, old_identity, verify):
                first = os.fstat(fd)
                def fail_after_unlink(sync_fd):
                    if sync_fd == config and not (self.config / temporary).exists():
                        raise OSError('injected fsync failure')
                    return original_fsync(sync_fd)
                with patch.object(mime_recovery.os, 'fsync', side_effect=fail_after_unlink):
                    return original_helper(config, temporary, fd,
                                           [first.st_dev, first.st_ino, old_identity[2]], verify)
            with patch.object(mime_recovery, '_avoid_reused_rebound_inode', side_effect=force_collision):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), changed)
            self.assertTrue((apps / mime_recovery.DESKTOP_ID).exists())
            with installation_registry.acquire(mime_recovery=True, shared=True) as handle:
                self.assertEqual(handle.names(), names)
                self.assertEqual(handle.mime_names(), mime_names)
                for name, expected in records.items():
                    self.assertEqual(handle.read(name), expected)
            mime_recovery.restore()
            self.assertEqual(target.read_bytes(), association)
            self.assertTrue((apps / mime_recovery.DESKTOP_ID).exists())
            mime_recovery.restore_candidate_registration()
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())

    def test_absent_candidate_restore_preserves_file_created_before_cleanup(self):
        from mime_restore_plan import plan_candidate_association
        root = Path(self.tmp.name)
        data, system = root / 'data-absent', root / 'system-absent'
        data.mkdir(mode=0o700)
        system.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        system_file = system / 'mimeapps.list'
        system_file.write_bytes(b'[Default Applications]\ninode/directory=other.desktop;\n')
        system_file.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(system),
                   XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(system), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        target = self.config / 'mimeapps.list'
        with patch.dict(os.environ, env, clear=True):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            mime_recovery.begin(planned=plan_candidate_association(None, 'dpane.desktop'), candidate=True)
            mime_recovery.apply_planned()
            with patch.object(mime_recovery, '_finalize_candidate_cleanup', side_effect=OSError('interrupted')):
                with self.assertRaises(OSError):
                    mime_recovery.restore_candidate_registration()
            self.assertFalse(target.exists())
            target.write_bytes(b'[Default Applications]\ntext/plain=external.desktop;\n')
            target.chmod(0o600)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.finalize_cleanup()
            self.assertEqual(target.read_bytes(), b'[Default Applications]\ntext/plain=external.desktop;\n')
            target.unlink()
            mime_recovery.finalize_cleanup()
            self.assertFalse(target.exists())
            self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())

    def test_candidate_removal_failure_retains_pending_and_records(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        data = Path(self.tmp.name) / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_DATA_HOME': str(data),
               'XDG_CONFIG_DIRS': str(empty), 'XDG_DATA_DIRS': str(empty),
               'XDG_CURRENT_DESKTOP': 'XFCE', 'HOME': str(self.home), 'GIO_USE_VFS': 'local',
               'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-test-bus'}
        with patch.dict(os.environ, env, clear=False):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            association = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
            mime_recovery.begin(planned=association, candidate=True)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, plan_default_change(association, mime_recovery.DESKTOP_ID))
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
                mime_recovery._restore_nested_default(handle)
                original_unlink = os.unlink
                def fail_candidate(path, *args, **kwargs):
                    if path == mime_recovery.DESKTOP_ID:
                        raise OSError('injected candidate removal failure')
                    return original_unlink(path, *args, **kwargs)
                with patch.object(mime_recovery.os, 'unlink', side_effect=fail_candidate):
                    with self.assertRaises(OSError):
                        mime_recovery._restore_rebound_settings(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING})
                self.assertIn(installation_registry.DESKTOP_METADATA, handle.mime_names())
                self.assertTrue((apps / mime_recovery.DESKTOP_ID).is_file())
                self.assertEqual(target.read_bytes(), before)
                (apps / mime_recovery.DESKTOP_ID).chmod(0o644)
                with self.assertRaises(candidate_desktop.CandidateDesktopError):
                    mime_recovery._resume_candidate_removal(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING})
                (apps / mime_recovery.DESKTOP_ID).chmod(0o600)
                target.write_bytes(before + b'text/plain=other.desktop;\n')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._resume_candidate_removal(handle)
                self.assertTrue((apps / mime_recovery.DESKTOP_ID).exists())
                target.write_bytes(before)
                mime_recovery._resume_candidate_removal(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())
                self.assertEqual(target.read_bytes(), before)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_rebound_metadata_preserves_snapshot_and_rejects_mismatch(self):
        import hashlib
        prepared = {'before_absent': False, 'target_directory': str(self.config)}
        applied = b'candidate association'
        metadata = dict(prepared, applied_sha256=hashlib.sha256(applied).hexdigest(),
                        applied_identity=[1, 2, 0o600], planned=True)
        rebound = mime_recovery._rebind_applied_identity(prepared, applied, metadata, [1, 3, 0o600])
        self.assertEqual(rebound['applied_identity'], [1, 3, 0o600])
        self.assertEqual(rebound['applied_sha256'], metadata['applied_sha256'])
        for data, identity in ((b'tampered', [1, 3, 0o600]),
                               (applied, [1, 3, 0o644]), (applied, [True, 3, 0o600]),
                               (applied, [1, 2, 0o600])):
            with self.subTest(data=data, identity=identity), self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery._rebind_applied_identity(prepared, data, metadata, identity)

    def test_stage_rebound_metadata_keeps_original_and_blocks_ordinary_use(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        planned = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            staged = self.config / '.dpane-mime-rebound'
            with installation_registry.acquire(mime_recovery=True) as handle:
                old = handle.read(installation_registry.MIME_METADATA)
                staged.write_bytes(planned)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._stage_rebound_metadata(handle)
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
                staged.unlink()
                rebound = mime_recovery._stage_rebound_metadata(handle)
                self.assertEqual(handle.read(installation_registry.MIME_METADATA), old)
                self.assertEqual(json.loads(rebound[0])['applied_identity'][:2],
                                 [staged.stat().st_dev, staged.stat().st_ino])
                _prepare, _snapshot, prepared = mime_recovery._prepared(handle)
                reference = mime_recovery._rebound_reference(prepared, planned,
                    json.loads(old[0]), json.loads(rebound[0]))
                self.assertEqual(reference['schema'], 4)
                self.assertEqual(reference['phase'], 'rebound')
                self.assertEqual(reference['next_metadata_sha256'],
                                 hashlib.sha256(rebound[0]).hexdigest())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()
            self.assertEqual(target.read_bytes(), planned)
            self.assertTrue(staged.exists())

    def test_stage_rebound_sync_failure_preserves_temporary(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        planned = plan_candidate_association(before, 'dpane.desktop')
        real_fsync = os.fsync
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                def fail_temporary(fd):
                    if os.readlink('/proc/self/fd/' + str(fd)).endswith('/.dpane-mime-rebound'):
                        raise OSError('injected staged fsync failure')
                    return real_fsync(fd)
                with patch.object(mime_recovery.os, 'fsync', side_effect=fail_temporary):
                    with self.assertRaises(OSError):
                        mime_recovery._stage_rebound_metadata(handle)
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertTrue((self.config / '.dpane-mime-rebound').exists())
            self.assertEqual(target.read_bytes(), planned)

    def test_stage_rebound_record_failure_preserves_new_record(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        planned = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                create = handle.create
                def fail_after_create(name, data):
                    create(name, data)
                    raise OSError('injected after metadata creation')
                with patch.object(handle, 'create', side_effect=fail_after_create):
                    with self.assertRaises(OSError):
                        mime_recovery._stage_rebound_metadata(handle)
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                self.assertTrue(handle.read(installation_registry.MIME_NEXT_METADATA)[0])
            self.assertTrue((self.config / '.dpane-mime-rebound').exists())
            self.assertEqual(target.read_bytes(), planned)

    def test_stage_rebound_process_exit_preserves_evidence(self):
        from mime_restore_plan import plan_candidate_association
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        planned = plan_candidate_association(before, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            child = os.fork()
            if child == 0:
                try:
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        create = handle.create
                        def exit_after_create(name, data):
                            create(name, data)
                            os._exit(73)
                        with patch.object(handle, 'create', side_effect=exit_after_create):
                            mime_recovery._stage_rebound_metadata(handle)
                finally:
                    os._exit(74)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 73)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertTrue((self.config / '.dpane-mime-rebound').exists())
            self.assertEqual(target.read_bytes(), planned)

    def test_nested_default_preparation_keeps_candidate_journal_and_settings(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                old = handle.read(installation_registry.MIME_METADATA)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._begin_nested_default(handle, planned + b'text/plain=other.desktop;\n')
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
                mime_recovery._begin_nested_default(handle, planned)
                self.assertEqual(handle.read(installation_registry.MIME_METADATA), old)
                self.assertEqual(handle.read(installation_registry.MIME_DEFAULT_APPLIED)[0], planned)
                self.assertIn(installation_registry.MIME_DEFAULT_PREPARE, handle.mime_names())
                self.assertEqual(mime_recovery._load_nested_default(handle)[8][0], planned)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), associated)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_nested_default_interruption_keeps_base_and_partial_plan(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                old = handle.read(installation_registry.MIME_METADATA)
                create = handle.create
                def interrupted(name, data):
                    create(name, data)
                    if name == installation_registry.MIME_DEFAULT_APPLIED:
                        raise OSError('injected after default snapshot')
                with patch.object(handle, 'create', side_effect=interrupted):
                    with self.assertRaises(OSError):
                        mime_recovery._begin_nested_default(handle, planned)
                self.assertEqual(handle.read(installation_registry.MIME_METADATA), old)
                self.assertIn(installation_registry.MIME_DEFAULT_APPLIED, handle.mime_names())
                self.assertNotIn(installation_registry.MIME_DEFAULT_PREPARE, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), associated)

    def test_nested_default_apply_commits_both_journal_references(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        import installation_operation
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                layout = installation_paths.release_layout()
                record = installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                    parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                self.assertEqual(record['mime_recovery']['schema'], 5)
                self.assertEqual(record['mime_recovery']['phase'], 'default')
                self.assertEqual(handle.read(installation_registry.MIME_APPLIED)[0], associated)
                self.assertEqual(handle.read(installation_registry.MIME_DEFAULT_APPLIED)[0], planned)
                self.assertEqual(mime_recovery._load_committed_nested_default(handle)[8][0], planned)
                mime_recovery._stage_nested_rebound(handle)
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                self.assertEqual((self.config / '.dpane-mime-rebound').read_bytes(), associated)
                mime_recovery._restore_nested_default(handle)
                rebound_record = installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                    parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                self.assertEqual(rebound_record['mime_recovery']['schema'], 4)
                self.assertEqual(rebound_record['mime_recovery']['phase'], 'rebound')
                self.assertEqual(mime_recovery._load_rebound_state(handle)[6][0], associated)
                self.assertEqual(target.read_bytes(), associated)
                mime_recovery._restore_rebound_settings(handle)
                final_record = installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                    parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                self.assertEqual(final_record['mime_recovery']['schema'], 6)
                self.assertEqual(final_record['mime_recovery']['phase'], 'settings-restored')
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), before)

    def test_nested_default_interruption_after_replacement_preserves_evidence(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                committed = handle.read(installation_registry.COMMITTED)
                replace = os.replace
                def interrupted(src, dst, **kwargs):
                    replace(src, dst, **kwargs)
                    if src == '.dpane-mime-default':
                        raise OSError('injected after replacement')
                with patch.object(mime_recovery.os, 'replace', side_effect=interrupted):
                    with self.assertRaises(OSError):
                        mime_recovery._apply_nested_default(handle)
                self.assertEqual(handle.read(installation_registry.COMMITTED), committed)
                self.assertIn(installation_registry.MIME_DEFAULT_APPLIED, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), planned)

    def test_nested_restore_interruption_keeps_pending_and_both_journals(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                old = handle.read(installation_registry.COMMITTED)
                mime_recovery._stage_nested_rebound(handle)
                replace = os.replace
                def interrupted(src, dst, **kwargs):
                    replace(src, dst, **kwargs)
                    if src == '.dpane-mime-rebound':
                        raise OSError('injected after rebound replacement')
                with patch.object(mime_recovery.os, 'replace', side_effect=interrupted):
                    with self.assertRaises(OSError):
                        mime_recovery._restore_nested_default(handle)
                self.assertEqual(handle.read(installation_registry.COMMITTED), old)
                self.assertIn(installation_registry.PENDING, handle.names())
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), associated)

    def test_nested_restore_process_exit_keeps_pending_and_both_journals(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
            child = os.fork()
            if child == 0:
                try:
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        replace = os.replace
                        def exit_after_replace(src, dst, **kwargs):
                            replace(src, dst, **kwargs)
                            if src == '.dpane-mime-rebound':
                                os._exit(75)
                        with patch.object(mime_recovery.os, 'replace', side_effect=exit_after_replace):
                            mime_recovery._restore_nested_default(handle)
                finally:
                    os._exit(76)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 75)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertIn(installation_registry.PENDING, handle.names())
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), associated)

    def test_nested_restore_refuses_external_change_and_keeps_records(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
                changed = planned + b'text/plain=someone-else.desktop;\n'
                target.write_bytes(changed)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery._restore_nested_default(handle)
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
            self.assertEqual(target.read_bytes(), changed)

    def test_nested_restore_read_failure_preserves_records_and_can_resume(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
                records = {name: handle.read(name) for name in handle.names() | handle.mime_names()}
                with patch.object(mime_recovery, '_read', side_effect=OSError(errno.EIO, 'injected read failure')):
                    with self.assertRaisesRegex(OSError, 'injected read failure'):
                        mime_recovery._restore_nested_default(handle)
                self.assertEqual({name: handle.read(name) for name in handle.names() | handle.mime_names()}, records)
                self.assertEqual(target.read_bytes(), planned)
                self.assertEqual((self.config / '.dpane-mime-rebound').read_bytes(), associated)
                mime_recovery._restore_nested_default(handle)
                self.assertEqual(target.read_bytes(), associated)

    def test_nested_settings_restore_preserves_original_absence(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        associated = plan_candidate_association(None, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
                mime_recovery._restore_nested_default(handle)
                mime_recovery._restore_rebound_settings(handle)
            self.assertFalse(target.exists())

    def test_base_settings_restore_interruption_preserves_evidence(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(before)
        target.chmod(0o600)
        associated = plan_candidate_association(before, 'dpane.desktop')
        planned = plan_default_change(associated, 'dpane.desktop')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=associated)
            mime_recovery.apply_planned()
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, planned)
                mime_recovery._apply_nested_default(handle)
                mime_recovery._stage_nested_rebound(handle)
                mime_recovery._restore_nested_default(handle)
                old = handle.read(installation_registry.COMMITTED)
                replace = os.replace
                def interrupted(src, dst, **kwargs):
                    replace(src, dst, **kwargs)
                    if src == '.dpane-mime-base-restore':
                        raise OSError('injected after base restoration')
                with patch.object(mime_recovery.os, 'replace', side_effect=interrupted):
                    with self.assertRaises(OSError):
                        mime_recovery._restore_rebound_settings(handle)
                self.assertEqual(handle.read(installation_registry.COMMITTED), old)
                self.assertIn(installation_registry.PENDING, handle.names())
                self.assertIn(installation_registry.MIME_NEXT_METADATA, handle.mime_names())
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            self.assertEqual(target.read_bytes(), before)

    def test_interruption_after_apply_replacement_retains_evidence_and_refuses_capture(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        replace = os.replace
        def interrupt(src, dst, *args, **kwargs):
            replace(src, dst, *args, **kwargs)
            if src == '.dpane-mime-apply':
                raise OSError('injected after target replacement')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            with patch.object(mime_recovery.os, 'replace', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.apply_planned()
            self.assertEqual(target.read_bytes(), planned)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.capture_applied(planned=True)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED})
                self.assertEqual(len(handle.mime_names()), 3)
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)

    def test_launch_validation_accepts_only_a_complete_planned_journal(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            mime_recovery.apply_planned()
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                mime_recovery.validate_for_launch(handle)
            metadata = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_METADATA
            metadata.write_bytes(b'{}\n')
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)

    def test_launch_rejects_legacy_unplanned_capture(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            mime_recovery.capture_applied()
            with installation_registry.acquire(shared=True, mime_recovery=True) as handle:
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.validate_for_launch(handle)
            with patch.object(mime_recovery, 'ALLOW_LEGACY_FOR_TEST', False):
                with self.assertRaises(mime_recovery.MimeRecoveryError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), b'[Default Applications]\ninode/directory=dpane.desktop;\n')

    def test_altered_metadata_is_not_authorized_by_snapshot_hashes(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            records = self.home / '.local/state/dpane-installation-records'
            prepare = records / installation_registry.MIME_PREPARE
            metadata = records / installation_registry.MIME_METADATA
            prepare_value = json.loads(prepare.read_bytes())
            metadata_value = json.loads(metadata.read_bytes())
            prepare_value['before_mode'] = 0o640
            metadata_value['before_mode'] = 0o640
            prepare.write_bytes(mime_recovery._json(prepare_value))
            metadata.write_bytes(mime_recovery._json(metadata_value))
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), planned)

    def test_cleanup_can_resume_after_a_synced_record_removal(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        remove = installation_registry.RegistryHandle.remove_mime
        def interrupt(handle, name, expected):
            remove(handle, name, expected)
            if name == installation_registry.MIME_APPLIED:
                raise OSError('injected after synced cleanup')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with patch.object(installation_registry.RegistryHandle, 'remove_mime', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), before)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()
            mime_recovery.finalize_cleanup()
            with installation_registry.acquire() as handle:
                self.assertEqual(handle.mime_names(), set())
            mime_recovery.finalize_cleanup()

    def test_cleanup_refuses_changed_restored_target(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        remove = installation_registry.RegistryHandle.remove_mime
        def interrupt(handle, name, expected):
            remove(handle, name, expected)
            raise OSError('injected after synced cleanup')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with patch.object(installation_registry.RegistryHandle, 'remove_mime', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            changed = before + b'text/plain=editor.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.finalize_cleanup()
            self.assertEqual(target.read_bytes(), changed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertTrue(handle.mime_names())

    def test_cleanup_resumes_at_every_synced_removal_boundary(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        remove = installation_registry.RegistryHandle.remove_mime
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            for boundary in mime_recovery._CLEANUP_ORDER:
                with self.subTest(boundary=boundary):
                    target.write_bytes(before); target.chmod(0o600)
                    mime_recovery.begin(planned=planned)
                    mime_recovery.apply_planned()
                    def interrupt(handle, name, expected):
                        remove(handle, name, expected)
                        if name == boundary:
                            raise OSError('injected after synced cleanup')
                    with patch.object(installation_registry.RegistryHandle, 'remove_mime', interrupt):
                        with self.assertRaises(OSError):
                            mime_recovery.restore()
                    mime_recovery.finalize_cleanup()
                    self.assertEqual(target.read_bytes(), before)
                    with installation_registry.acquire() as handle:
                        self.assertFalse(handle.mime_names())

    def test_unstarted_restore_can_be_cancelled_only_while_target_is_unchanged(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        create = installation_registry.RegistryHandle.create
        def interrupt(handle, name, data):
            create(handle, name, data)
            if name == installation_registry.PENDING:
                raise OSError('injected after pending sync')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with patch.object(installation_registry.RegistryHandle, 'create', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            changed = planned + b'text/plain=editor.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.cancel_unstarted_restore()
            self.assertEqual(target.read_bytes(), changed)
            target.write_bytes(planned)
            mime_recovery.cancel_unstarted_restore()
            mime_recovery.restore()
        self.assertEqual(target.read_bytes(), before)

    def test_interruption_after_restore_replacement_refuses_unstarted_cancel(self):
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        replace = os.replace
        def interrupt(src, dst, *args, **kwargs):
            replace(src, dst, *args, **kwargs)
            if src.startswith('.dpane-mime-') and dst == 'mimeapps.list':
                raise OSError('injected after restore replacement')
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with patch.object(mime_recovery.os, 'replace', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), before)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.cancel_unstarted_restore()
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.names(), {installation_registry.COMMITTED, installation_registry.PENDING})
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)

    def test_restore_sync_and_publication_failures_retain_evidence(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        real_sync, real_unlink = os.fsync, os.unlink
        real_create = installation_registry.RegistryHandle.create
        for stage in ('temporary-sync', 'target-sync', 'transition-created', 'pending-cleanup'):
            with self.subTest(stage=stage):
                root = Path(self.tmp.name) / ('fault-' + stage)
                home, config = root / 'home', root / 'config'
                root.mkdir(mode=0o700)
                home.mkdir(mode=0o700); config.mkdir(mode=0o700)
                target = config / 'mimeapps.list'
                target.write_bytes(before); target.chmod(0o600)
                payload, entry = Path(self.tmp.name) / 'payload', Path(self.tmp.name) / 'entry'
                account = SimpleNamespace(pw_dir=str(home))
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=account), \
                        patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}, clear=False):
                    installation_install.FormalInstaller(payload, entry).install('1.0')
                    mime_recovery.begin(planned=planned)
                    mime_recovery.apply_planned()
                    triggered = []
                    def sync(fd):
                        path = os.readlink(f'/proc/self/fd/{fd}')
                        fail = (stage == 'temporary-sync' and '/.dpane-mime-' in path
                                or stage == 'target-sync' and path == str(config)
                                and target.exists() and target.read_bytes() == before)
                        if fail and not triggered:
                            triggered.append(stage)
                            raise OSError('injected fsync failure')
                        return real_sync(fd)
                    def create(handle, name, data):
                        real_create(handle, name, data)
                        if stage == 'transition-created' and name == installation_registry.TRANSITION:
                            triggered.append(stage)
                            raise OSError('injected transition interruption')
                    def unlink(name, *args, **kwargs):
                        if stage == 'pending-cleanup' and name == installation_registry.PENDING:
                            triggered.append(stage)
                            raise OSError('injected pending cleanup failure')
                        return real_unlink(name, *args, **kwargs)
                    with patch.object(os, 'fsync', sync), patch.object(os, 'unlink', unlink), \
                            patch.object(installation_registry.RegistryHandle, 'create', create):
                        with self.assertRaises((OSError, installation_registry.RegistryError)):
                            mime_recovery.restore()
                    self.assertEqual(triggered, [stage])
                    self.assertIn(target.read_bytes(), (before, planned))
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        self.assertIn(installation_registry.COMMITTED, handle.names())
                        self.assertTrue(handle.mime_names())

    def test_each_restore_fsync_failure_preserves_a_recognizable_state(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        real_sync = os.fsync
        payload, entry = Path(self.tmp.name) / 'payload', Path(self.tmp.name) / 'entry'
        def trial(number, fail_at, absent):
            root = Path(self.tmp.name) / f'fsync-{absent}-{number}'
            root.mkdir(mode=0o700)
            home, config = root / 'home', root / 'config'
            home.mkdir(mode=0o700); config.mkdir(mode=0o700)
            target = config / 'mimeapps.list'
            if not absent:
                target.write_bytes(before); target.chmod(0o600)
            with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))), \
                    patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}, clear=False):
                installation_install.FormalInstaller(payload, entry).install('1.0')
                mime_recovery.begin(planned=planned)
                mime_recovery.apply_planned()
                count = [0]
                def sync(fd):
                    count[0] += 1
                    if count[0] == fail_at:
                        raise OSError('injected fsync boundary')
                    return real_sync(fd)
                with patch.object(os, 'fsync', sync):
                    if fail_at is None:
                        mime_recovery.restore()
                    else:
                        with self.assertRaises((OSError, installation_registry.RegistryError,
                                                installation_paths.InstallationPathError,
                                                mime_recovery.MimeRecoveryError)):
                            mime_recovery.restore()
                if fail_at is not None:
                    self.assertEqual(count[0], fail_at)
                    current = target.read_bytes() if target.exists() else None
                    self.assertIn(current, ((None if absent else before), planned))
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        self.assertIn(installation_registry.COMMITTED, handle.names())
                        record = json.loads(handle.read(installation_registry.COMMITTED)[0])
                        remaining = handle.mime_names()
                        if record['operation'] == 'mime-change':
                            self.assertEqual(remaining, installation_registry.MIME_RECORDS)
                        else:
                            self.assertEqual(record['operation'], 'mime-restore')
                            self.assertIn(remaining, [set(mime_recovery._CLEANUP_ORDER[i:])
                                                      for i in range(len(mime_recovery._CLEANUP_ORDER) + 1)])
                return count[0]
        for absent in (False, True):
            total = trial('baseline', None, absent)
            for index in range(1, total + 1):
                with self.subTest(absent=absent, fsync=index, total=total):
                    trial(index, index, absent)

    def test_each_prepare_and_apply_fsync_failure_stops_safely(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        real_sync = os.fsync
        payload, entry = Path(self.tmp.name) / 'payload', Path(self.tmp.name) / 'entry'
        def trial(phase, number, fail_at, absent):
            root = Path(self.tmp.name) / f'{phase}-fsync-{absent}-{number}'
            root.mkdir(mode=0o700)
            home, config = root / 'home', root / 'config'
            home.mkdir(mode=0o700); config.mkdir(mode=0o700)
            target = config / 'mimeapps.list'
            if not absent:
                target.write_bytes(before); target.chmod(0o600)
            with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))), \
                    patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}, clear=False):
                installation_install.FormalInstaller(payload, entry).install('1.0')
                if phase == 'apply':
                    mime_recovery.begin(planned=planned)
                count = [0]
                def sync(fd):
                    count[0] += 1
                    if count[0] == fail_at:
                        raise OSError('injected fsync boundary')
                    return real_sync(fd)
                def operation():
                    if phase == 'prepare':
                        mime_recovery.begin(planned=planned)
                    else:
                        mime_recovery.apply_planned()
                with patch.object(os, 'fsync', sync):
                    if fail_at is None:
                        operation()
                    else:
                        with self.assertRaises((OSError, installation_registry.RegistryError,
                                                installation_paths.InstallationPathError,
                                                mime_recovery.MimeRecoveryError)):
                            operation()
                if fail_at is not None:
                    self.assertEqual(count[0], fail_at)
                    current = target.read_bytes() if target.exists() else None
                    self.assertIn(current, ((None if absent else before), planned))
                    if phase == 'prepare':
                        self.assertEqual(current, None if absent else before)
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        self.assertIn(installation_registry.COMMITTED, handle.names())
                        if handle.mime_names():
                            try:
                                mime_recovery.validate_for_launch(handle)
                            except mime_recovery.MimeRecoveryError:
                                pass
                            else:
                                self.assertEqual(current, planned)
                                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
                return count[0]
        for phase in ('prepare', 'apply'):
            for absent in (False, True):
                total = trial(phase, 'baseline', None, absent)
                for index in range(1, total + 1):
                    with self.subTest(phase=phase, absent=absent, fsync=index, total=total):
                        trial(phase, index, index, absent)

    def test_process_death_preserves_major_apply_restore_and_cleanup_boundaries(self):
        before = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        payload, entry = Path(self.tmp.name) / 'payload', Path(self.tmp.name) / 'entry'
        for stage in ('apply-replaced', 'restore-replaced', 'transition-created',
                      'committed-replaced', 'cleanup-removed'):
            with self.subTest(stage=stage):
                root = Path(self.tmp.name) / ('death-' + stage)
                root.mkdir(mode=0o700)
                home, config = root / 'home', root / 'config'
                home.mkdir(mode=0o700); config.mkdir(mode=0o700)
                target = config / 'mimeapps.list'
                target.write_bytes(before); target.chmod(0o600)
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))), \
                        patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}, clear=False):
                    installation_install.FormalInstaller(payload, entry).install('1.0')
                    mime_recovery.begin(planned=planned)
                    if stage != 'apply-replaced':
                        mime_recovery.apply_planned()
                    child = os.fork()
                    if child == 0:
                        real_replace = os.replace
                        real_create = installation_registry.RegistryHandle.create
                        real_remove = installation_registry.RegistryHandle.remove_mime
                        def replace(src, dst, *args, **kwargs):
                            real_replace(src, dst, *args, **kwargs)
                            if (stage == 'apply-replaced' and src == '.dpane-mime-apply'
                                    or stage == 'restore-replaced' and src.startswith('.dpane-mime-')
                                    and dst == 'mimeapps.list'
                                    or stage == 'committed-replaced' and src == installation_registry.TRANSITION):
                                os._exit(97)
                        def create(handle, name, data):
                            real_create(handle, name, data)
                            if stage == 'transition-created' and name == installation_registry.TRANSITION:
                                os._exit(97)
                        def remove(handle, name, expected):
                            real_remove(handle, name, expected)
                            if stage == 'cleanup-removed':
                                os._exit(97)
                        with patch.object(os, 'replace', replace), \
                                patch.object(installation_registry.RegistryHandle, 'create', create), \
                                patch.object(installation_registry.RegistryHandle, 'remove_mime', remove):
                            if stage == 'apply-replaced':
                                mime_recovery.apply_planned()
                            else:
                                mime_recovery.restore()
                        os._exit(98)
                    _pid, status = os.waitpid(child, 0)
                    self.assertEqual(os.waitstatus_to_exitcode(status), 97)
                    self.assertIn(target.read_bytes(), (before, planned))
                    with installation_registry.acquire(mime_recovery=True) as handle:
                        self.assertIn(installation_registry.COMMITTED, handle.names())
                        self.assertTrue(handle.mime_names())
                    if stage in ('committed-replaced', 'cleanup-removed'):
                        mime_recovery.finalize_cleanup()
                        self.assertEqual(target.read_bytes(), before)
                        with installation_registry.acquire() as handle:
                            self.assertFalse(handle.mime_names())

    def test_user_change_to_target_is_not_overwritten(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            other = b'[Default Applications]\ninode/directory=other.desktop;\n'
            target.write_bytes(other)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), other)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_absent_original_is_restored_when_applied_file_is_unchanged(self):
        target = self.config / 'mimeapps.list'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            mime_recovery.restore()
            self.assertFalse(target.exists())

    def test_replaced_parent_is_not_modified_or_reported_restored(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            read = mime_recovery._read
            moved = self.config.with_name('old-config')
            def replace_parent(fd, name='mimeapps.list'):
                result = read(fd, name)
                if not moved.exists():
                    self.config.rename(moved)
                    self.config.mkdir(mode=0o700)
                    (self.config / 'mimeapps.list').write_bytes(b'foreign')
                return result
            with patch.object(mime_recovery, '_read', side_effect=replace_parent):
                with self.assertRaises((mime_recovery.MimeRecoveryError, installation_paths.InstallationPathError)):
                    mime_recovery.restore()
            self.assertEqual((moved / 'mimeapps.list').read_bytes(), applied)
            self.assertEqual((self.config / 'mimeapps.list').read_bytes(), b'foreign')

    def test_absent_original_with_later_unrelated_change_is_preserved(self):
        target = self.config / 'mimeapps.list'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            target.chmod(0o600)
            mime_recovery.capture_applied()
            changed = target.read_bytes() + b'text/plain=editor.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), changed)

    def test_restore_interruption_keeps_pending_and_snapshots(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            with patch.object(mime_recovery.os, 'replace', side_effect=OSError('injected')):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
            self.assertEqual(target.read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertIn(installation_registry.PENDING, handle.names())
                self.assertEqual(handle.mime_names(), installation_registry.MIME_RECORDS)
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_private_gio_change_and_recovery_reexpose_system_default(self):
        root = Path(self.tmp.name)
        data, system = root / 'data', root / 'system'
        apps = data / 'applications'
        apps.mkdir(parents=True); system.mkdir()
        for name in ('other', 'dpane'):
            (apps / f'{name}.desktop').write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        (system / 'mimeapps.list').write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(system),
                   XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        def gio(source):
            return subprocess.check_output(['dbus-run-session', '--', '/usr/bin/python3', '-c',
                                            'from gi.repository import Gio\n' + source], env=env, text=True).strip()
        query = 'a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(a.get_id() if a else "none")'
        self.assertEqual(gio(query), 'other.desktop')
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin()
            gio('a=Gio.DesktopAppInfo.new("dpane.desktop"); assert a; assert a.set_as_default_for_type("inode/directory")')
            self.assertEqual(gio(query), 'dpane.desktop')
            mime_recovery.capture_applied()
            mime_recovery.restore()
        self.assertFalse((self.config / 'mimeapps.list').exists())
        self.assertEqual(gio(query), 'other.desktop')

    def test_probe_later_system_default_change_can_defeat_effective_restoration(self):
        """Document why the disabled candidate must not claim full restoration."""
        root = Path(self.tmp.name)
        data, system = root / 'data', root / 'system'
        apps = data / 'applications'
        apps.mkdir(parents=True); system.mkdir()
        for name in ('other', 'later', 'dpane'):
            (apps / f'{name}.desktop').write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n')
        subprocess.run(['update-desktop-database', str(apps)], check=True)
        system_file = system / 'mimeapps.list'
        system_file.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_CONFIG_DIRS=str(system),
                   XDG_DATA_HOME=str(data), XDG_DATA_DIRS=str(root / 'empty'), XDG_CURRENT_DESKTOP='XFCE')
        def gio(source):
            return subprocess.check_output(['dbus-run-session', '--', '/usr/bin/python3', '-c',
                                            'from gi.repository import Gio\n' + source], env=env, text=True).strip()
        query = 'a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(a.get_id() if a else "none")'
        self.assertEqual(gio(query), 'other.desktop')
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin()
            gio('a=Gio.DesktopAppInfo.new("dpane.desktop"); assert a; assert a.set_as_default_for_type("inode/directory")')
            mime_recovery.capture_applied()
            system_file.write_text('[Default Applications]\ninode/directory=later.desktop;\n')
            self.assertEqual(mime_recovery.restore(), 'restore-target')
        self.assertEqual(gio(query), 'later.desktop')

    def test_copied_admin_restores_candidate_after_runtime_removed(self):
        from mime_restore_plan import plan_candidate_association, plan_default_change
        root = Path(self.tmp.name)
        source = Path(__file__).resolve().parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('candidate_mime_builder', source)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        admin = root / 'admin'
        builder.build_admin_candidate(admin)
        paths = admin / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        recovery = admin / 'mime_recovery.py'
        recovery.write_text(recovery.read_text().replace('io.github.tuyomori_cyber.Dpane.desktop', 'dpane.desktop'))
        data = root / 'data'
        data.mkdir(mode=0o700)
        apps = data / 'applications'
        apps.mkdir(mode=0o700)
        (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                                           'Exec=/bin/true %U\nMimeType=inode/directory;\n')
        empty = root / 'empty'
        empty.mkdir(mode=0o700)
        target = self.config / 'mimeapps.list'
        before = b'[Default Applications]\ninode/directory=other.desktop;\n'
        target.write_bytes(before); target.chmod(0o600)
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config), XDG_DATA_HOME=str(data),
                   XDG_CONFIG_DIRS=str(empty), XDG_DATA_DIRS=str(empty), XDG_CURRENT_DESKTOP='XFCE',
                   HOME=str(self.home), GIO_USE_VFS='local',
                   DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/dpane-test-bus')
        with patch.dict(os.environ, env, clear=True):
            with installation_registry.acquire(mime_recovery=True) as handle:
                candidate_desktop._prepare(handle)
                candidate_desktop._create(handle)
            association = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
            mime_recovery.begin(planned=association, candidate=True)
            mime_recovery.apply_planned()
            payload = root / 'payload'
            requirements = payload / 'candidate-requirements.json'
            requirements.write_text(json.dumps({'schema': 1, 'entry_format': 1, 'record_format': 1,
                                                'payload_abi': 1, 'admin_format': 1, 'version': '1.1'}))
            installer = installation_install.FormalInstaller(payload, root / 'entry')
            real_commit = installation_registry.RegistryHandle.commit_staged
            def fail_update_commit(handle, pending, committed=None):
                if json.loads(pending[0])['operation'] == 'update':
                    raise OSError('injected update interruption')
                return real_commit(handle, pending, committed)
            with patch.object(installation_registry.RegistryHandle, 'commit_staged', new=fail_update_commit):
                with self.assertRaises(installation_install.InstallationError):
                    installer.update('1.1')
            resumed = subprocess.run([str(admin / 'dpane-admin'), 'resume-published-update'],
                                     env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            with installation_registry.acquire(mime_recovery=True) as handle:
                mime_recovery._begin_nested_default(handle, plan_default_change(association, mime_recovery.DESKTOP_ID))
            original_recovery = recovery.read_text()
            recovery.write_text(original_recovery + (
                '\n_original_create = registry.RegistryHandle.create\n'
                'def _exit_after_default_metadata(handle, name, data):\n'
                '    _original_create(handle, name, data)\n'
                '    if name == registry.MIME_DEFAULT_METADATA: os._exit(89)\n'
                'registry.RegistryHandle.create = _exit_after_default_metadata\n'))
            interrupted = subprocess.run([str(admin / 'dpane-admin'), 'set-default-file-manager'],
                                         env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(interrupted.returncode, 89, interrupted.stderr)
            recovery.write_text(original_recovery)
            changed = subprocess.run([str(admin / 'dpane-admin'), 'set-default-file-manager'],
                                     env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(changed.returncode, 0, changed.stderr)
            layout = installation_paths.release_layout()
            (layout.parent / 'entry').rename(layout.parent / 'entry-unavailable')
            (layout.parent / 'runtime').rename(layout.parent / 'runtime-unavailable')
            restored_default = subprocess.run([str(admin / 'dpane-admin'), 'restore-default-file-manager'],
                                              env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(restored_default.returncode, 0, restored_default.stderr)
            self.assertEqual(target.read_bytes(), association)
            self.assertTrue((apps / mime_recovery.DESKTOP_ID).exists())
            (layout.parent / 'entry-unavailable').rename(layout.parent / 'entry')
            (layout.parent / 'runtime-unavailable').rename(layout.parent / 'runtime')
            source_text = recovery.read_text()
            recovery.write_text(source_text + (
                '\n_rebind_original = registry.RegistryHandle.promote_mime_metadata\n'
                'def _exit_after_rebind(handle, old, new):\n'
                '    _rebind_original(handle, old, new)\n'
                '    os._exit(88)\n'
                'registry.RegistryHandle.promote_mime_metadata = _exit_after_rebind\n'))
            interrupted = subprocess.run([str(admin / 'dpane-admin'), 'set-default-file-manager'],
                                         env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(interrupted.returncode, 88)
            recovery.write_text(source_text)
            repeated = subprocess.run([str(admin / 'dpane-admin'), 'set-default-file-manager'],
                                      env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(repeated.returncode, 0, repeated.stderr)
            (layout.parent / 'entry').rename(layout.parent / 'entry-unavailable')
            (layout.parent / 'runtime').rename(layout.parent / 'runtime-unavailable')
            restored_default = subprocess.run([str(admin / 'dpane-admin'), 'restore-default-file-manager'],
                                              env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(restored_default.returncode, 0, restored_default.stderr)
            self.assertTrue((apps / mime_recovery.DESKTOP_ID).exists())
            result = subprocess.run([str(admin / 'dpane-admin'), 'restore-candidate-registration'],
                                    env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((apps / mime_recovery.DESKTOP_ID).exists())
            with installation_registry.acquire(shared=True) as handle:
                self.assertEqual(handle.mime_names(), set())

    def test_copied_admin_restores_after_runtime_removed(self):
        root = Path(self.tmp.name)
        source = Path(__file__).resolve().parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('mime_test_builder', source)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        admin = root / 'admin'
        builder.build_admin_candidate(admin)
        # These edits affect only the disposable copied bundle.  Production
        # remains disabled and always resolves its account through NSS.
        paths = admin / 'installation_paths.py'
        paths.write_text(paths.read_text() + (
            '\nfrom types import SimpleNamespace\n'
            f'pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n'
            '_real_stat, _real_fstat = os.stat, os.fstat\n'
            '_mapped_uid = _real_stat("/").st_uid\n'
            'def _normalize(info):\n'
            '    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n'
            '        values = list(info); values[4] = 0; return os.stat_result(values)\n'
            '    return info\n'
            'os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n'
            'os.fstat = lambda fd: _normalize(_real_fstat(fd))\n'))
        recovery = admin / 'mime_recovery.py'
        source_text = recovery.read_text()
        recovery.write_text(source_text.replace('io.github.tuyomori_cyber.Dpane.desktop', 'dpane.desktop'))
        env = dict(os.environ, XDG_CONFIG_HOME=str(self.config))
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        def run(command):
            return subprocess.run([str(admin / 'dpane-admin'), command], env=env,
                                  capture_output=True, text=True, timeout=10)
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
        committed = self.home / '.local/state/dpane-installation-records' / installation_registry.COMMITTED
        committed_bytes = committed.read_bytes()
        unknown = json.loads(committed_bytes)
        unknown['mime_recovery']['schema'] = 99
        committed.write_bytes(mime_recovery._json(unknown))
        refused = run('restore-default-file-manager')
        self.assertEqual(refused.returncode, 3)
        self.assertEqual(target.read_bytes(), planned)
        committed.write_bytes(committed_bytes)
        shutil.rmtree(self.home / '.local/lib/dpane/runtime')
        restored = run('restore-default-file-manager')
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(target.read_bytes(), original)
        remove = installation_registry.RegistryHandle.remove_mime
        def interrupt(handle, name, expected):
            remove(handle, name, expected)
            raise OSError('injected cleanup interruption')
        with patch.dict(os.environ, env, clear=True):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            with patch.object(installation_registry.RegistryHandle, 'remove_mime', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.restore()
        finalized = run('finalize-default-file-manager-restore')
        self.assertEqual(finalized.returncode, 0, finalized.stderr)
        self.assertEqual(target.read_bytes(), original)

    def test_capture_rejects_another_file_manager_and_keeps_prepare(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            changed = b'[Default Applications]\ninode/directory=other.desktop;\n'
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), changed)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {installation_registry.MIME_BEFORE,
                                                        installation_registry.MIME_PREPARE})

    def test_capture_rejects_changed_other_associations(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'
                           b'[Added Associations]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            changed = (b'[Default Applications]\ninode/directory=dpane.desktop;\n'
                       b'[Added Associations]\ninode/directory=dpane.desktop;other.desktop;\n')
            target.write_bytes(changed)
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), changed)

    def test_capture_interrupted_after_applied_snapshot_preserves_all_evidence(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            create = installation_registry.RegistryHandle.create
            def interrupt(handle, name, data):
                create(handle, name, data)
                if name == installation_registry.MIME_APPLIED:
                    raise OSError('injected after applied sync')
            with patch.object(installation_registry.RegistryHandle, 'create', interrupt):
                with self.assertRaises(OSError):
                    mime_recovery.capture_applied()
            self.assertEqual(target.read_bytes(), applied)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self.assertEqual(handle.mime_names(), {installation_registry.MIME_BEFORE,
                                 installation_registry.MIME_PREPARE, installation_registry.MIME_APPLIED})
            with self.assertRaises(installation_registry.RegistryError):
                installation_registry.acquire()

    def test_restore_refuses_when_xdg_environment_changes(self):
        target = self.config / 'mimeapps.list'
        original = b'[Default Applications]\ninode/directory=thunar.desktop;\n'
        target.write_bytes(original); target.chmod(0o600)
        other = Path(self.tmp.name) / 'other-config'
        other.mkdir(mode=0o700)
        decoy = other / 'mimeapps.list'
        decoy.write_bytes(b'unrelated'); decoy.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            target.write_bytes(b'[Default Applications]\ninode/directory=dpane.desktop;\n')
            mime_recovery.capture_applied()
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(other)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
        self.assertEqual(target.read_bytes(), b'[Default Applications]\ninode/directory=dpane.desktop;\n')
        self.assertEqual(decoy.read_bytes(), b'unrelated')

    def test_symbolic_link_target_is_rejected_without_changing_it(self):
        foreign = Path(self.tmp.name) / 'foreign'
        foreign.write_bytes(b'foreign')
        (self.config / 'mimeapps.list').symlink_to(foreign)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.begin()
        self.assertEqual(foreign.read_bytes(), b'foreign')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.mime_names(), set())

    def test_corrupted_applied_snapshot_stops_before_setting_change(self):
        target = self.config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n'); target.chmod(0o600)
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}, clear=False):
            mime_recovery.begin()
            applied = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
            target.write_bytes(applied)
            mime_recovery.capture_applied()
            snapshot = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_APPLIED
            snapshot.write_bytes(b'corrupt')
            with self.assertRaises(mime_recovery.MimeRecoveryError):
                mime_recovery.restore()
            self.assertEqual(target.read_bytes(), applied)
            self.assertEqual(snapshot.read_bytes(), b'corrupt')


if __name__ == '__main__':
    unittest.main()
