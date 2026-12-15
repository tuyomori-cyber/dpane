import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_foundation as foundation
import installation_paths
from tests.experiments.isolated_installation import IsolatedInstaller, IsolatedInstallationError, MARKER
from tests.experiments.release_payload_probe import build_payload
from tests.experiments.isolated_install_journal import IsolatedJournal, JournalError


class IsolatedInstallationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "ホーム"
        (self.home / ".local/state").mkdir(parents=True)
        self.home.chmod(0o700)
        (self.home / ".local").chmod(0o700)
        (self.home / ".local/state").chmod(0o700)
        self.source = Path(self.temp.name) / "source"
        self.source.mkdir()
        (self.source / "dpane").write_text("#!/bin/sh\necho isolated\n", encoding="utf-8")
        (self.source / "dpane").chmod(0o700)
        (self.source / "ui").mkdir()
        (self.source / "ui/index.html").write_text("test", encoding="utf-8")
        self.destination = self.home / "custom data" / "dpane"
        self.account = patch.object(installation_paths.pwd, "getpwuid",
                                    return_value=SimpleNamespace(pw_dir=str(self.home)))
        self.account.start()
        self.addCleanup(self.account.stop)
        lock = foundation.initialize()
        os.close(lock)
        self.installer = IsolatedInstaller(self.source, self.destination)

    def test_install_update_and_uninstall_preserve_unmanaged_config(self):
        config = self.home / "custom config" / "dpane" / "settings.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"keep":true}', encoding="utf-8")
        self.installer.install("1.0")
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.0")
        self.assertTrue((self.destination / "versions/1.0" / MARKER).is_file())
        (self.source / "ui/index.html").write_text("updated", encoding="utf-8")
        self.installer.install("1.1")
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.1")
        self.assertTrue((self.destination / "versions/1.0").is_dir())
        self.installer.uninstall()
        self.assertFalse(self.destination.exists())
        self.assertEqual(config.read_text(encoding="utf-8"), '{"keep":true}')

    def test_exclusive_foundation_lock_blocks_install(self):
        lock = foundation.acquire(exclusive=True)
        try:
            with self.assertRaises(IsolatedInstallationError):
                self.installer.install("1.0")
        finally:
            os.close(lock)
        self.installer.install("1.0")

    def test_matching_active_version_is_idempotent_but_changed_source_is_refused(self):
        self.installer.install("1.0")
        entry = self.destination / "versions/1.0/dpane"
        original_inode = entry.stat().st_ino
        self.installer.install("1.0")
        self.assertEqual(entry.stat().st_ino, original_inode)
        (self.source / "ui/index.html").write_text("different", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.0")
        self.assertEqual((self.destination / "versions/1.0/ui/index.html").read_text(), "test")

    def test_interrupted_stage_is_preserved_and_not_adopted(self):
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.0", interrupt_after_stage=True)
        stage = self.destination / "versions/1.0.staging"
        self.assertTrue(stage.is_dir())
        self.assertFalse((self.destination / "current").exists())
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.0")

    def test_source_change_after_manifest_preserves_stage_and_blocks_commit(self):
        from tests.experiments.isolated_installation import _copy_tree_fd
        journal_dir = self.home / 'journal'
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        def change_source(source, stage):
            (Path(source) / 'ui/index.html').write_text('changed')
            _copy_tree_fd(source, stage)
        with patch('tests.experiments.isolated_installation._copy_tree_fd', side_effect=change_source):
            with self.assertRaises(IsolatedInstallationError):
                self.installer.install('1.0', before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertTrue(journal.pending.exists())
        self.assertFalse(journal.committed.exists())
        self.assertTrue((self.destination / 'versions/1.0.staging/ui/index.html').exists())

    def test_interrupted_update_retains_current_and_blocks_later_update(self):
        self.installer.install("1.0")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1", interrupt_after_stage=True)
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.0")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.2")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertTrue((self.destination / "versions/1.1.staging").exists())

    def test_uninstall_refuses_changed_payload(self):
        self.installer.install("1.0")
        (self.destination / "versions/1.0/ui/index.html").write_text("changed", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertTrue((self.destination / "versions/1.0").exists())

    def test_prune_only_validated_inactive_version(self):
        self.installer.install("1.0")
        self.installer.install("1.1")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.prune("1.1")
        old = self.destination / "versions/1.0"
        (old / "ui/index.html").write_text("modified", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.prune("1.0")
        self.assertTrue(old.exists())
        (old / "ui/index.html").write_text("test", encoding="utf-8")
        self.installer.prune("1.0")
        self.assertFalse(old.exists())
        self.assertTrue((self.destination / "versions/1.1").exists())

    def test_pending_prune_permits_valid_active_version_but_blocks_updates(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        from tests.experiments.isolated_installation import _read_marker_file
        journal.begin("prune", "1.0", _read_marker_file(self.destination / "versions/1.0" / MARKER))
        (self.destination / "versions/1.0/ui/index.html").unlink()
        self.installer.validate_for_launch(journal)
        with self.assertRaises(JournalError):
            self.installer.install("1.2", before_mutation=journal.begin, after_mutation=journal.finish)
        (self.destination / "versions/1.1/ui/index.html").write_text("changed", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.validate_for_launch(journal)

    def test_successful_journaled_prune_retains_active_commit(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        self.installer.prune("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertFalse(journal.pending.exists())
        self.installer.validate_for_launch(journal)

    def test_prune_recovery_refuses_unexpected_remaining_file(self):
        from tests.experiments.isolated_installation import _read_marker_file
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        old = self.destination / "versions/1.0"
        journal.begin("prune", "1.0", _read_marker_file(old / MARKER))
        unknown = old / "unknown"
        unknown.write_text("preserve", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.resume_prune(journal)
        self.assertEqual(unknown.read_text(), "preserve")
        self.assertTrue(journal.pending.exists())

    def test_killed_prune_retains_new_version_for_launch(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
journal = IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3]))
def stop(path, allowed):
    (Path(path) / "ui/index.html").unlink()
    os._exit(76)
install._remove_tree_synced = stop
install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3])).prune(
    "1.0", before_mutation=journal.begin, after_mutation=journal.finish)
'''
        result = subprocess.run(["/usr/bin/python3", "-c", code, str(self.home), str(self.source),
                                 str(self.destination), str(journal_dir)], timeout=10)
        self.assertEqual(result.returncode, 76)
        fd = foundation.acquire()
        try:
            self.installer.validate_for_launch(journal)
        finally:
            os.close(fd)
        with self.assertRaises(JournalError):
            self.installer.install("1.2", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertTrue((self.destination / "versions/1.1/ui/index.html").exists())
        self.installer.resume_prune(journal)
        self.assertFalse((self.destination / "versions/1.0").exists())
        self.assertFalse(journal.pending.exists())
        self.installer.validate_for_launch(journal)

    def test_uninstall_refuses_changed_permissions(self):
        self.installer.install("1.0")
        entry = self.destination / "versions/1.0/dpane"
        entry.chmod(0o600)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertTrue(entry.exists())

    def test_uninstall_refuses_hardlink_added_after_install(self):
        self.installer.install("1.0")
        entry = self.destination / "versions/1.0/dpane"
        extra = self.home / "outside-hardlink"
        os.link(entry, extra)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertEqual(extra.read_text(), "#!/bin/sh\necho isolated\n")

    def test_uninstall_refuses_unknown_empty_directory_and_marker_link(self):
        self.installer.install("1.0")
        version = self.destination / "versions/1.0"
        (version / "unmanaged").mkdir()
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        (version / "unmanaged").rmdir()
        marker = version / MARKER
        original = marker.read_text(encoding="utf-8")
        saved = self.home / "saved-marker"
        saved.write_text(original, encoding="utf-8")
        marker.unlink()
        marker.symlink_to(saved)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertEqual(saved.read_text(encoding="utf-8"), original)

    def test_source_link_is_rejected_before_copy(self):
        (self.source / "external").symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.0")
        self.assertFalse(self.destination.exists())

    def test_changed_current_link_stops_update_and_uninstall(self):
        self.installer.install("1.0")
        current = self.destination / "current"
        current.unlink()
        current.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.uninstall()
        self.assertTrue((self.destination / "versions/1.0").exists())

    def test_launch_rejects_tree_and_local_marker_changed_together(self):
        from tests.experiments.isolated_installation import _regular_files
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        version = self.destination / "versions/1.0"
        (version / "ui/index.html").write_text("altered", encoding="utf-8")
        files = _regular_files(version)
        files.pop(MARKER)
        (version / MARKER).write_text(json.dumps({"schema": 1, "version": "1.0", "files": files}),
                                       encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.validate_for_launch(journal)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertFalse(journal.pending.exists())

    def test_real_release_profile_candidate_in_installed_tree(self):
        payload = Path(self.temp.name) / "release payload"
        build_payload(payload)
        installer = IsolatedInstaller(payload, self.destination)
        installer.install("1.0")
        env = dict(os.environ, HOME=str(self.home), PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
        for name in ("CONFIG", "STATE", "DATA", "CACHE"):
            env[f"XDG_{name}_HOME"] = str(self.home / ("xdg-" + name.lower()))
        current = self.destination / "current"
        check = ("import app; from application_profile import PROFILE; "
                 "assert PROFILE.config_name == 'dpane'; "
                 "assert app.UI_FILE.is_file() and app.MINIMAL_UI_FILE.is_file(); "
                 "assert all(p.is_file() for p in app.ICON_FILES)")
        result = subprocess.run(["/usr/bin/python3", "-c", check], cwd=current,
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([str(current / "dpane"), "--invalid-option"], cwd=self.home,
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("--invalid-option", result.stderr)
        for name in ("config", "state", "data", "cache"):
            self.assertFalse((self.home / ("xdg-" + name)).exists())

    def test_launch_with_missing_installation_does_not_create_anything(self):
        class Journal:
            def launch_records(self):
                return ({'operation': 'install', 'version': '1.0', 'details': {}}, None)

        self.assertFalse(self.destination.exists())
        with self.assertRaises(IsolatedInstallationError):
            self.installer.validate_for_launch(Journal())
        self.assertFalse(self.destination.exists())

    def test_intent_is_written_before_mutation_and_blocks_retry_after_failure(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.0", interrupt_after_stage=True,
                                   before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertTrue(journal.pending.is_file())
        self.assertFalse(journal.committed.exists())
        with self.assertRaises(JournalError):
            self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertFalse((self.destination / "versions/1.1").exists())

    def test_successful_operations_publish_separate_completion_record(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertFalse(journal.pending.exists())
        self.assertTrue(journal.committed.exists())
        self.installer.uninstall(before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertIn('"operation": "uninstall"', journal.committed.read_text())

    def test_invalid_committed_journal_is_not_overwritten(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        journal.committed.write_text('{"unexpected":true}', encoding="utf-8")
        journal.committed.chmod(0o600)
        with self.assertRaises(JournalError):
            self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertFalse(self.destination.exists())
        self.assertEqual(journal.committed.read_text(), '{"unexpected":true}')

    def test_changed_pending_record_prevents_completion(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        journal.begin("install", "1.0")
        journal.pending.write_text('{"unexpected":true}', encoding="utf-8")
        with self.assertRaises(JournalError):
            journal.finish()
        self.assertTrue(journal.pending.exists())
        self.assertFalse(journal.committed.exists())

    def test_changed_previous_completion_record_prevents_replacement(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        journal.begin("install", "1.1")
        journal.committed.unlink()
        with self.assertRaises(JournalError):
            journal.finish()
        self.assertTrue(journal.pending.exists())

    def test_process_exit_during_copy_preserves_intent_and_blocks_retry(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
journal = IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3]))
original = install._copy_tree_fd
def stop(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(73)
install._copy_tree_fd = stop
install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3])).install(
    "1.0", before_mutation=journal.begin, after_mutation=journal.finish)
'''
        result = subprocess.run(["/usr/bin/python3", "-c", code, str(self.home), str(self.source),
                                 str(self.destination), str(journal_dir)], timeout=10)
        self.assertEqual(result.returncode, 73)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.assertTrue(journal.pending.exists())
        self.assertTrue((self.destination / "versions/1.0.staging").exists())
        with self.assertRaises(JournalError):
            self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)

    def test_process_exit_during_deletion_leaves_journal_and_unmanaged_config(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        config = self.home / "settings.json"
        config.write_text("keep", encoding="utf-8")
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
journal = IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3]))
def stop(path, allowed):
    (Path(path) / "versions/1.0/ui/index.html").unlink()
    os._exit(74)
install._remove_tree_synced = stop
install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3])).uninstall(
    before_mutation=journal.begin, after_mutation=journal.finish)
'''
        result = subprocess.run(["/usr/bin/python3", "-c", code, str(self.home), str(self.source),
                                 str(self.destination), str(journal_dir)], timeout=10)
        self.assertEqual(result.returncode, 74)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.assertTrue(journal.pending.exists())
        with self.assertRaises((JournalError, IsolatedInstallationError)):
            self.installer.uninstall(before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertEqual(config.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.destination.exists())
        self.installer.resume_uninstall(journal)
        self.assertFalse(self.destination.exists())
        self.assertEqual(config.read_text(encoding="utf-8"), "keep")

    def test_update_process_exit_after_promotion_and_switch(self):
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
journal = IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3]))
original = install.os.replace
def stop(src, dst, *args, **kwargs):
    original(src, dst, *args, **kwargs)
    if Path(dst).name == sys.argv[5]: os._exit(75)
install.os.replace = stop
install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3])).install(
    "1.1", before_mutation=journal.begin, after_mutation=journal.finish)
'''
        for boundary, expected in (("1.1", "1.0"), ("current", "1.1")):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                home = base / "home"
                state = home / ".local/state"
                state.mkdir(parents=True)
                for directory in (home, home / ".local", state):
                    directory.chmod(0o700)
                destination = home / "data/dpane"
                journal_dir = home / "journal"
                journal_dir.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, "getpwuid",
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    fd = foundation.initialize()
                    os.close(fd)
                    installer = IsolatedInstaller(self.source, destination)
                    initial_journal = IsolatedJournal(journal_dir, destination)
                    installer.install("1.0", before_mutation=initial_journal.begin,
                                      after_mutation=initial_journal.finish)
                    result = subprocess.run(["/usr/bin/python3", "-c", code, str(home), str(self.source),
                                             str(destination), str(journal_dir), boundary], timeout=10)
                    self.assertEqual(result.returncode, 75)
                    self.assertEqual((destination / "current").resolve(), destination / "versions" / expected)
                    journal = IsolatedJournal(journal_dir, destination)
                    self.assertTrue(journal.pending.exists())
                    with self.assertRaises(JournalError):
                        installer.install("1.2", before_mutation=journal.begin, after_mutation=journal.finish)
                    self.assertTrue((destination / "versions/1.0").exists())
                    self.assertTrue((destination / "versions/1.1").exists())
                    installer.resume_update(journal)
                    self.assertFalse(journal.pending.exists())
                    self.assertEqual((destination / "current").resolve(), destination / "versions/1.1")
                    installer.validate_for_launch(journal)

    def test_explicit_recovery_of_update_stopped_before_mutation(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
journal = IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3]))
installer = install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3]))
installer._validate_root = lambda **kwargs: os._exit(77)
installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
'''
        result = subprocess.run(["/usr/bin/python3", "-c", code, str(self.home), str(self.source),
                                 str(self.destination), str(journal_dir)], timeout=10)
        self.assertEqual(result.returncode, 77)
        self.assertTrue(journal.pending.exists())
        self.installer.cancel_unstarted_update(journal)
        self.assertFalse(journal.pending.exists())
        self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.1")

    def test_recovery_refuses_existing_new_artifact(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1", interrupt_after_stage=True,
                                   before_mutation=journal.begin, after_mutation=journal.finish)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.cancel_unstarted_update(journal)
        self.assertTrue(journal.pending.exists())
        self.assertTrue((self.destination / "versions/1.1.staging").exists())

    def test_staged_update_can_resume_only_when_record_and_tree_match(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1", interrupt_after_stage=True,
                                   before_mutation=journal.begin, after_mutation=journal.finish)
        entry = self.destination / "versions/1.1.staging/ui/index.html"
        entry.write_text("foreign change", encoding="utf-8")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.resume_update(journal)
        self.assertTrue(journal.pending.exists())
        self.assertEqual(entry.read_text(), "foreign change")
        entry.write_text("test", encoding="utf-8")
        self.installer.resume_update(journal)
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.1")
        self.installer.validate_for_launch(journal)

    def test_stage_sync_failure_keeps_pending_and_previous_current(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        original = os.fsync
        def fail_stage(fd):
            if ("1.1.staging" in os.readlink(f"/proc/self/fd/{fd}")
                    and (self.destination / 'versions/1.1.staging' / MARKER).exists()):
                raise OSError("injected stage sync failure")
            return original(fd)
        with patch("tests.experiments.isolated_installation.os.fsync", side_effect=fail_stage):
            with self.assertRaises(OSError):
                self.installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
        self.assertTrue(journal.pending.exists())
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.0")
        self.installer.resume_update(journal)
        self.installer.validate_for_launch(journal)

    def test_update_each_sync_failure_retains_recoverable_or_blocked_state(self):
        def prepare(base):
            home = base / "home"
            state = home / ".local/state"
            state.mkdir(parents=True)
            for directory in (home, home / ".local", state):
                directory.chmod(0o700)
            destination = home / "data/dpane"
            journal_dir = home / "journal"
            journal_dir.mkdir(mode=0o700)
            return home, destination, journal_dir

        with tempfile.TemporaryDirectory() as temp:
            home, destination, journal_dir = prepare(Path(temp))
            with patch.object(installation_paths.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))):
                fd = foundation.initialize()
                os.close(fd)
                installer = IsolatedInstaller(self.source, destination)
                journal = IsolatedJournal(journal_dir, destination)
                installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
                original = os.fsync
                calls = []
                def count(fd):
                    calls.append(1)
                    return original(fd)
                with patch("tests.experiments.isolated_installation.os.fsync", side_effect=count):
                    installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
                count_total = len(calls)
        self.assertGreater(count_total, 5)

        for failure in range(1, count_total + 1):
            with self.subTest(sync=failure), tempfile.TemporaryDirectory() as temp:
                home, destination, journal_dir = prepare(Path(temp))
                with patch.object(installation_paths.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))):
                    fd = foundation.initialize()
                    os.close(fd)
                    installer = IsolatedInstaller(self.source, destination)
                    journal = IsolatedJournal(journal_dir, destination)
                    installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
                    original = os.fsync
                    calls = []
                    def fail(fd):
                        calls.append(1)
                        if len(calls) == failure:
                            raise OSError("injected sync failure")
                        return original(fd)
                    with patch("tests.experiments.isolated_installation.os.fsync", side_effect=fail):
                        with self.assertRaises((OSError, IsolatedInstallationError, JournalError)):
                            installer.install("1.1", before_mutation=journal.begin, after_mutation=journal.finish)
                    self.assertTrue((destination / "versions/1.0").is_dir())
                    self.assertIn(os.readlink(destination / "current"), ("versions/1.0", "versions/1.1"))
                    if journal.pending.exists():
                        with self.assertRaises(JournalError):
                            installer.validate_for_launch(journal)
                    else:
                        installer.validate_for_launch(journal)

    def test_update_recovery_process_exit_at_each_replacement(self):
        code = '''import os, sys
from pathlib import Path
from types import SimpleNamespace
import installation_paths
from tests.experiments import isolated_installation as install
from tests.experiments.isolated_install_journal import IsolatedJournal
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = install.os.replace
def stop(src, dst, *args, **kwargs):
    original(src, dst, *args, **kwargs)
    if Path(dst).name == sys.argv[5]: os._exit(78)
install.os.replace = stop
install.IsolatedInstaller(Path(sys.argv[2]), Path(sys.argv[3])).resume_update(
    IsolatedJournal(Path(sys.argv[4]), Path(sys.argv[3])))
'''
        for boundary in ("1.1", "current", "operation.committed"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / "home"
                state = home / ".local/state"
                state.mkdir(parents=True)
                for directory in (home, home / ".local", state):
                    directory.chmod(0o700)
                destination = home / "data/dpane"
                journal_dir = home / "journal"
                journal_dir.mkdir(mode=0o700)
                with patch.object(installation_paths.pwd, "getpwuid",
                                  return_value=SimpleNamespace(pw_dir=str(home))):
                    fd = foundation.initialize()
                    os.close(fd)
                    installer = IsolatedInstaller(self.source, destination)
                    journal = IsolatedJournal(journal_dir, destination)
                    installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
                    with self.assertRaises(IsolatedInstallationError):
                        installer.install("1.1", interrupt_after_stage=True,
                                          before_mutation=journal.begin, after_mutation=journal.finish)
                    result = subprocess.run(["/usr/bin/python3", "-c", code, str(home), str(self.source),
                                             str(destination), str(journal_dir), boundary], timeout=10)
                    self.assertEqual(result.returncode, 78)
                    if journal.pending.exists():
                        installer.resume_update(journal)
                    self.assertEqual((destination / "current").resolve(), destination / "versions/1.1")
                    installer.validate_for_launch(journal)

    def test_update_recovery_handles_existing_temporary_link_and_rejects_tampering(self):
        journal_dir = self.home / "journal"
        journal_dir.mkdir(mode=0o700)
        journal = IsolatedJournal(journal_dir, self.destination)
        self.installer.install("1.0", before_mutation=journal.begin, after_mutation=journal.finish)
        with self.assertRaises(IsolatedInstallationError):
            self.installer.install("1.1", interrupt_after_stage=True,
                                   before_mutation=journal.begin, after_mutation=journal.finish)
        stage = self.destination / "versions/1.1.staging"
        stage.rename(self.destination / "versions/1.1")
        next_link = self.destination / "current.next"
        next_link.symlink_to("versions/other")
        with self.assertRaises(IsolatedInstallationError):
            self.installer.resume_update(journal)
        self.assertEqual(os.readlink(next_link), "versions/other")
        next_link.unlink()
        next_link.symlink_to("versions/1.1")
        self.installer.resume_update(journal)
        self.assertFalse(next_link.is_symlink())
        self.assertEqual((self.destination / "current").resolve(), self.destination / "versions/1.1")


if __name__ == "__main__":
    unittest.main()
