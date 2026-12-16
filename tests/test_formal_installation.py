import os
from pathlib import Path
import subprocess
import importlib.util
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import installation_install
import installation_registry
import installation_paths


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
        with patch.object(installation_registry.RegistryHandle, 'commit', side_effect=OSError('stop')):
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

    @unittest.expectedFailure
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
