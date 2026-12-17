import os
from pathlib import Path
import subprocess
import importlib.util
import tempfile
import unittest
import warnings
import json
from types import SimpleNamespace
from unittest.mock import patch

import installation_install
import installation_registry
import installation_paths
import mime_recovery


class FormalInstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir(mode=0o700)
        self.payload = Path(self.tmp.name) / 'payload'
        self.entry = Path(self.tmp.name) / 'entry'
        self.payload.mkdir(mode=0o700)
        self.entry.mkdir(mode=0o700)
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n')
        (self.entry / 'dpane-entry').write_text('#!/usr/bin/python3\n')
        for path in (self.payload / 'dpane', self.entry / 'dpane-entry'):
            path.chmod(0o700)
        account = patch.object(installation_paths.pwd, 'getpwuid',
                               return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start()
        self.addCleanup(account.stop)
        # The sandbox maps system ancestors to a non-root overflow UID.  Keep
        # the production ownership checks and model their real root ownership.
        real_fstat, real_stat = os.fstat, os.stat
        mapped_uid = real_stat('/').st_uid
        def normalize(info):
            if mapped_uid not in (0, os.getuid()) and info.st_uid == mapped_uid:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info
        fstat = patch.object(installation_paths.os, 'fstat',
                             side_effect=lambda fd: normalize(real_fstat(fd)))
        stat_patch = patch.object(installation_paths.os, 'stat',
                                  side_effect=lambda *a, **kw: normalize(real_stat(*a, **kw)))
        fstat.start()
        stat_patch.start()
        self.addCleanup(fstat.stop)
        self.addCleanup(stat_patch.stop)

    def test_initial_install_records_and_validates_fixed_targets(self):
        installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        parent = self.home / '.local/lib/dpane'
        self.assertTrue((parent / 'entry/dpane-entry').is_file())
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.0')
        self.assertTrue((self.home / '.local/bin/dpane').is_file())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        with self.assertRaises(installation_install.InstallationError):
            installation_install.FormalInstaller(self.payload, self.entry).install('1.0')

    def test_unverified_mime_record_blocks_update_and_is_preserved(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        directory = self.home / '.local/state/dpane-installation-records'
        snapshot = directory / installation_registry.MIME_BEFORE
        snapshot.write_bytes(b'partial')
        snapshot.chmod(0o600)
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.1')
        self.assertEqual(snapshot.read_bytes(), b'partial')
        self.assertFalse((directory / 'operation.pending').exists())

    def test_formal_entry_accepts_complete_planned_mime_journal_only(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('mime_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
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
        config = Path(self.tmp.name) / 'xdg-config'
        config.mkdir(mode=0o700)
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), HOME='/unused', PYTHONPATH='')
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        def launch():
            return subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                  env=env, capture_output=True, text=True, timeout=10)
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'ENABLED', True), \
                patch.object(mime_recovery, 'APPLY_ENABLED', True), \
                patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            mime_recovery.begin(planned=planned)
            self.assertEqual(launch().returncode, 3)
            mime_recovery.apply_planned()
            result = launch()
            self.assertEqual(result.returncode, 0, result.stderr)
            snapshot = self.home / '.local/state/dpane-installation-records' / installation_registry.MIME_APPLIED
            snapshot.write_bytes(b'corrupted')
            self.assertEqual(launch().returncode, 3)
            self.assertEqual(target.read_bytes(), planned)

    def test_formal_entry_rejects_unsupported_mime_reference_format(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('old_mime_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec); spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'old-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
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
        validator = formal_entry / 'installation_operation.py'
        source = validator.read_text()
        self.assertIn('not in (1, 2, 3)', source)
        validator.write_text(source.replace('not in (1, 2, 3)', 'not in (1,)'))
        config = Path(self.tmp.name) / 'xdg-config'
        config.mkdir(mode=0o700)
        target = config / 'mimeapps.list'
        target.write_bytes(b'[Default Applications]\ninode/directory=thunar.desktop;\n')
        target.chmod(0o600)
        planned = b'[Default Applications]\ninode/directory=dpane.desktop;\n'
        env = dict(os.environ, XDG_CONFIG_HOME=str(config), HOME='/unused', PYTHONPATH='')
        installation_install.FormalInstaller(self.payload, formal_entry).install('1.0')
        with patch.dict(os.environ, env, clear=True), patch.object(mime_recovery, 'ENABLED', True), \
                patch.object(mime_recovery, 'APPLY_ENABLED', True), \
                patch.object(mime_recovery, 'DESKTOP_ID', 'dpane.desktop'):
            mime_recovery.begin(planned=planned)
            mime_recovery.apply_planned()
            result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertIn('MIME', result.stderr)
            self.assertEqual(target.read_bytes(), planned)

    def test_initial_config_directory_is_pinned_across_xdg_changes_and_update(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        first = self.home / 'first config'
        later = self.home / 'later config'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(first)}, clear=False):
            installer.install('1.0')
        with installation_registry.acquire(shared=True) as handle:
            installed = json.loads(handle.read('operation.committed')[0])
        self.assertEqual(installed['config_directory'], str(first / 'dpane'))
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        with patch.dict(os.environ, {'HOME': str(self.home / 'other-home'),
                                     'XDG_CONFIG_HOME': str(later),
                                     'XDG_STATE_HOME': str(self.home / 'other-state')}, clear=False):
            installer.update('1.1')
        with installation_registry.acquire(shared=True) as handle:
            updated = json.loads(handle.read('operation.committed')[0])
        self.assertEqual(updated['config_directory'], str(first / 'dpane'))
        self.assertFalse(later.exists())

    def test_existing_target_is_preserved_and_not_adopted(self):
        target = self.home / '.local/lib/dpane'
        target.mkdir(parents=True, mode=0o700)
        (target / 'entry').write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            installation_install.FormalInstaller(self.payload, self.entry).install('1.0')
        self.assertEqual((target / 'entry').read_text(), 'foreign')

    def test_update_retains_old_version_and_fixed_entry(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        entry = self.home / '.local/lib/dpane/entry/dpane-entry'
        before = entry.read_bytes()
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        installer.update('1.1')
        parent = self.home / '.local/lib/dpane'
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.1')
        self.assertTrue((parent / 'runtime/versions/1.0/dpane').is_file())
        self.assertEqual(entry.read_bytes(), before)
        with installation_registry.acquire(shared=True) as handle:
            record = handle.read('operation.committed')[0]
        self.assertIn(b'"operation":"update"', record)
        self.assertIn(b'"1.0"', record)

    def test_explicit_prune_removes_only_recorded_retained_version(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        installer.update('1.1')
        installer.prune('1.0')
        parent = self.home / '.local/lib/dpane'
        self.assertFalse((parent / 'runtime/versions/1.0').exists())
        self.assertEqual(os.readlink(parent / 'runtime/current'), 'versions/1.1')
        with installation_registry.acquire(shared=True) as handle:
            self.assertIn(b'"operation":"prune"', handle.read('operation.committed')[0])

    def test_unstarted_update_can_only_be_explicitly_cancelled(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
        installer.cancel_unstarted_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_published_update_can_be_explicitly_committed_after_interruption(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        with patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
        self.assertEqual(os.readlink(self.home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
        installer.resume_published_update()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_update_rejects_missing_or_unknown_retained_version(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        installer.update('1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        (versions / '1.0').rename(versions / 'foreign')
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.2')

    def test_interrupted_prune_preserves_pending_and_blocks_next_update(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        installer.update('1.1')
        with patch.object(installer, '_remove_version', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.2')
        installer.resume_unstarted_prune()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_partially_deleted_prune_is_preserved_on_resume(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        (self.payload / 'extra').write_text('retained file')
        (self.payload / 'extra').chmod(0o600)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        def interrupt(*args):
            (old / 'extra').unlink()
            raise OSError('interrupted after deletion')
        with patch.object(installer, '_remove_version', side_effect=interrupt):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        before = sorted(p.name for p in old.iterdir())
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()
        self.assertEqual(sorted(p.name for p in old.iterdir()), before)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_prune_preserves_unknown_file_inserted_after_inventory(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        import installation_launch
        original_manifest = installation_launch._manifest
        original_remove = installer._remove_version
        def intercept(*args):
            def inject(fd):
                result = original_manifest(fd)
                (old / 'foreign').write_text('unowned')
                return result
            with patch.object(installation_launch, '_manifest', side_effect=inject):
                return original_remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercept):
            try:
                installer.prune('1.0')
            except installation_install.InstallationError:
                pass
        self.assertEqual((old / 'foreign').read_text(), 'unowned')

    def test_prune_rejects_changes_after_preflight_and_keeps_pending(self):
        import installation_launch
        for change in ('contents', 'same_contents', 'symlink', 'unknown'):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                # Give each subcase a fresh account and registry.
                home = Path(temp) / 'home'
                home.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    installer = installation_install.FormalInstaller(self.payload, self.entry)
                    installer.install('1.0')
                    installer.update('1.1')
                    old = home / '.local/lib/dpane/runtime/versions/1.0'
                    original = installation_launch._manifest
                    remove = installer._remove_version
                    def intercepted(*args):
                        def manifest(fd):
                            result = original(fd)
                            target = old / 'dpane'
                            if change == 'contents':
                                target.write_text('changed')
                            elif change == 'same_contents':
                                data = target.read_bytes()
                                replacement = old / 'replacement'
                                replacement.write_bytes(data)
                                replacement.chmod(0o700)
                                os.replace(replacement, target)
                            elif change == 'symlink':
                                target.unlink()
                                target.symlink_to('/nonexistent')
                            else:
                                (old / 'foreign').write_text('foreign')
                            return result
                        with patch.object(installation_launch, '_manifest', side_effect=manifest):
                            return remove(*args)
                    with patch.object(installer, '_remove_version', side_effect=intercepted):
                        with self.assertRaises(installation_install.InstallationError):
                            installer.prune('1.0')
                    self.assertEqual(os.readlink(old.parent.parent / 'current'), 'versions/1.1')
                    with installation_registry.acquire(shared=True) as handle:
                        self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
                    if change == 'unknown':
                        self.assertEqual((old / 'foreign').read_text(), 'foreign')
                    else:
                        self.assertTrue((old / 'dpane').exists() or (old / 'dpane').is_symlink())

    def test_prune_preflight_unknown_and_record_mismatch_preserve_target(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        (old / 'foreign').write_text('foreign')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertEqual((old / 'foreign').read_text(), 'foreign')
        (old / 'foreign').unlink()
        (old / 'dpane').write_text('modified')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertEqual((old / 'dpane').read_text(), 'modified')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_prune_sync_failure_and_commit_failure_keep_pending(self):
        for failure in ('sync', 'commit'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / 'home'
                home.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, 'getpwuid',
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    installer = installation_install.FormalInstaller(self.payload, self.entry)
                    installer.install('1.0')
                    installer.update('1.1')
                    if failure == 'sync':
                        original = installer._remove_version
                        def fail_sync(*args):
                            with patch.object(installation_install.os, 'fsync', side_effect=OSError('sync')):
                                return original(*args)
                        context = patch.object(installer, '_remove_version', side_effect=fail_sync)
                    else:
                        context = patch.object(installation_registry.RegistryHandle, 'commit_staged', side_effect=OSError('commit'))
                    with context, self.assertRaises(installation_install.InstallationError):
                        installer.prune('1.0')
                    with installation_registry.acquire(shared=True) as handle:
                        self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
                    self.assertEqual(os.readlink(home / '.local/lib/dpane/runtime/current'), 'versions/1.1')
                    with self.assertRaises(installation_install.InstallationError):
                        installer.resume_unstarted_prune()

    def test_prune_rejects_lock_competition_and_corrupt_record(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        with installation_registry.acquire(shared=True):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        registry = self.home / '.local/state/dpane-installation-records'
        records = list(registry.rglob('operation.committed'))
        self.assertEqual(len(records), 1)
        records[0].write_bytes(b'{broken')
        with self.assertRaises(installation_install.InstallationError):
            installer.prune('1.0')
        self.assertTrue((old / 'dpane').exists())

    def test_prune_rejects_parent_replacement_after_inventory(self):
        import installation_launch
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        versions = self.home / '.local/lib/dpane/runtime/versions'
        original_manifest = installation_launch._manifest
        remove = installer._remove_version
        def intercepted(*args):
            def inject(fd):
                result = original_manifest(fd)
                versions.rename(versions.with_name('versions.saved'))
                versions.mkdir(mode=0o700)
                return result
            with patch.object(installation_launch, '_manifest', side_effect=inject):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertTrue((versions.with_name('versions.saved') / '1.0/dpane').exists())
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_prune_final_check_to_unlink_race_is_not_prevented(self):
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_unlink = os.unlink
        remove = installer._remove_version
        replaced = []
        def intercepted(*args):
            def unlink(name, *a, **kw):
                if name == 'dpane' and not replaced:
                    target = old / 'dpane'
                    original_unlink(target)
                    target.write_text('replacement after final check')
                    replaced.append(True)
                return original_unlink(name, *a, **kw)
            with patch.object(installation_install.os, 'unlink', side_effect=unlink):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            installer.prune('1.0')
        self.assertEqual(replaced, [True])
        self.assertFalse(old.exists())

    def test_prune_commit_sync_failure_leaves_explicit_cleanup_state(self):
        import hashlib
        import json
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        old_version = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_replace, original_fsync = os.replace, os.fsync
        published = []
        def replace(src, dst, *args, **kwargs):
            result = original_replace(src, dst, *args, **kwargs)
            if src == 'operation.transition' and dst == 'operation.committed':
                published.append(True)
            return result
        def fsync(fd):
            if published:
                raise OSError('commit directory sync failed')
            return original_fsync(fd)
        with patch.object(os, 'replace', side_effect=replace), patch.object(os, 'fsync', side_effect=fsync):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
            self.assertTrue((registry / 'operation.pending').exists())
            new_record = json.loads((registry / 'operation.committed').read_bytes())
            self.assertEqual(new_record['previous']['sha256'], hashlib.sha256(old_record).hexdigest())
            self.assertNotEqual((registry / 'operation.committed').read_bytes(), old_record)
            self.assertFalse(old_version.exists())
        self.assertEqual(published, [True])
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
        installer.finalize_committed_cleanup()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
            self.assertIn(b'"operation":"prune"', handle.read('operation.committed')[0])

    def test_prune_transition_sync_failure_preserves_unknown_transition(self):
        """A separately synced T is never mistaken for a completed commit.

        This is the pre-publication counterpart to the post-publication
        cleanup test above.  The next administrator must see P + old C + T
        and stop.  The already-completed runtime deletion is not reversed,
        and no operation record is removed.
        """
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        old_version = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original_fsync = os.fsync

        def fail_transition_directory_sync(fd):
            if ((registry / 'operation.transition').exists()
                    and (registry / 'operation.committed').read_bytes() == old_record):
                raise OSError('transition directory sync failed')
            return original_fsync(fd)

        with patch.object(os, 'fsync', side_effect=fail_transition_directory_sync):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertFalse(old_version.exists())
        self.assertEqual((registry / 'operation.committed').read_bytes(), old_record)
        self.assertTrue((registry / 'operation.pending').is_file())
        self.assertTrue((registry / 'operation.transition').is_file())
        with self.assertRaises(installation_install.InstallationError):
            installer.finalize_committed_cleanup()
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.2')

    def test_prune_process_exit_with_transition_preserves_stop_state(self):
        """An abrupt process exit before T is published leaves P/C/T intact."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_transition_write(fd):
                if ((registry / 'operation.transition').exists()
                        and (registry / 'operation.committed').read_bytes() == old_record):
                    os._exit(91)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_transition_write):
                installer.prune('1.0')
            os._exit(92)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 91)
        self.assertEqual((registry / 'operation.committed').read_bytes(), old_record)
        self.assertTrue((registry / 'operation.pending').is_file())
        self.assertTrue((registry / 'operation.transition').is_file())
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()

    def test_prune_process_exit_after_publish_allows_only_cleanup(self):
        """After T->C, an abrupt exit leaves the recognisable P+C state."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_publish(fd):
                if ((registry / 'operation.pending').exists()
                        and (registry / 'operation.committed').read_bytes() != old_record):
                    os._exit(93)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_publish):
                installer.prune('1.0')
            os._exit(94)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 93)
        self.assertEqual((registry / 'operation.pending').read_bytes(),
                         (registry / 'operation.committed').read_bytes())
        with self.assertRaises(installation_install.InstallationError):
            installer.update('1.2')
        installer.finalize_committed_cleanup()
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})

    def test_prune_process_exit_after_pending_removal_keeps_committed_state(self):
        """An exit after unlink(P) does not turn C back into an incomplete operation."""
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        registry = self.home / '.local/state/dpane-installation-records'
        old_record = (registry / 'operation.committed').read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            child = os.fork()
        if child == 0:
            original_fsync = os.fsync
            def exit_after_pending_removal(fd):
                if (not (registry / 'operation.pending').exists()
                        and (registry / 'operation.committed').read_bytes() != old_record):
                    os._exit(95)
                return original_fsync(fd)
            with patch.object(os, 'fsync', side_effect=exit_after_pending_removal):
                installer.prune('1.0')
            os._exit(96)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 95)
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed'})
        installer.update('1.2')

    def test_formal_entry_accepts_only_identical_post_commit_pending(self):
        """A fixed entry may run during visible, already-published cleanup.

        This exercises the installed entry in a subprocess.  A normal pending
        operation remains covered by ``test_formal_entry_refuses_pending``;
        here the pending record is deliberately left behind only after the
        replacement record has been published.
        """
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('formal_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        paths = formal_entry / 'installation_paths.py'
        source = paths.read_text()
        source += ("\nfrom types import SimpleNamespace\n"
                   f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                   "_real_stat, _real_fstat = os.stat, os.fstat\n"
                   "_mapped_uid = _real_stat('/').st_uid\n"
                   "def _normalize(info):\n"
                   "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                   "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                   "    return info\n"
                   "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                   "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        paths.write_text(source)
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        (self.payload / 'dpane').write_text('#!/usr/bin/python3\n# v2\n')
        (self.payload / 'dpane').chmod(0o700)
        installer.update('1.1')
        real_unlink = os.unlink
        def leave_cleanup_pending(name, *args, **kwargs):
            if name == installation_registry.PENDING:
                raise OSError('leave post-commit cleanup pending')
            return real_unlink(name, *args, **kwargs)
        with patch.object(os, 'unlink', side_effect=leave_cleanup_pending):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})
            self.assertEqual(handle.read('operation.committed')[0], handle.read('operation.pending')[0])

        # The copied entry retains the test-only account mapping that was
        # included in its recorded source before installation.
        result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        installer.finalize_committed_cleanup()

    def test_nested_prune_and_unlink_failure(self):
        nested = self.payload / 'sub'
        nested.mkdir(mode=0o700)
        (nested / 'child').write_text('owned')
        (nested / 'child').chmod(0o600)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        original = os.unlink
        remove = installer._remove_version
        def intercepted(*args):
            def unlink(name, *a, **kw):
                if name == 'child':
                    raise OSError('unlink failed')
                return original(name, *a, **kw)
            with patch.object(os, 'unlink', side_effect=unlink):
                return remove(*args)
        with patch.object(installer, '_remove_version', side_effect=intercepted):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        self.assertEqual((old / 'sub/child').read_text(), 'owned')
        with installation_registry.acquire(shared=True) as handle:
            self.assertEqual(handle.names(), {'operation.committed', 'operation.pending'})

    def test_nested_prune_and_resume_unknown_are_safe(self):
        sub = self.payload / 'sub'
        sub.mkdir(mode=0o700)
        (sub / 'child').write_text('owned')
        (sub / 'child').chmod(0o600)
        installer = installation_install.FormalInstaller(self.payload, self.entry)
        installer.install('1.0')
        installer.update('1.1')
        with patch.object(installer, '_remove_version', side_effect=OSError('before removal')):
            with self.assertRaises(installation_install.InstallationError):
                installer.prune('1.0')
        old = self.home / '.local/lib/dpane/runtime/versions/1.0'
        (old / 'sub/foreign').write_text('unowned')
        with self.assertRaises(installation_install.InstallationError):
            installer.resume_unstarted_prune()
        self.assertEqual((old / 'sub/foreign').read_text(), 'unowned')
        (old / 'sub/foreign').unlink()
        installer.resume_unstarted_prune()
        self.assertFalse(old.exists())

    def test_formal_entry_refuses_pending_before_starting_runtime(self):
        builder_path = Path(__file__).parents[1] / 'packaging/release/build_payload.py'
        spec = importlib.util.spec_from_file_location('formal_entry_builder', builder_path)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        formal_entry = Path(self.tmp.name) / 'formal-entry'
        builder.build_entry_candidate(formal_entry, None, formal=True)
        installer = installation_install.FormalInstaller(self.payload, formal_entry)
        installer.install('1.0')
        with patch.object(installation_install, '_copy_tree', side_effect=OSError('stop')):
            with self.assertRaises(installation_install.InstallationError):
                installer.update('1.1')
        paths = self.home / '.local/lib/dpane/entry/installation_paths.py'
        source = paths.read_text()
        source += ("\nfrom types import SimpleNamespace\n"
                   f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(self.home)!r})\n"
                   "_real_stat, _real_fstat = os.stat, os.fstat\n"
                   "_mapped_uid = _real_stat('/').st_uid\n"
                   "def _normalize(info):\n"
                   "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
                   "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
                   "    return info\n"
                   "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
                   "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
        paths.write_text(source)
        result = subprocess.run([str(self.home / '.local/bin/dpane')], cwd=self.home,
                                env=dict(os.environ, HOME='/unused', PYTHONPATH=''),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 3)
        self.assertIn('未完了', result.stderr)


if __name__ == '__main__':
    unittest.main()
