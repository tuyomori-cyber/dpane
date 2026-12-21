import fcntl
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import installation_foundation as foundation
import installation_paths

ROOT = Path(__file__).resolve().parents[1]


class FoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.state = self.home / '.local/state'
        self.state.mkdir(parents=True)
        (self.home / '.local').chmod(0o700)
        self.state.chmod(0o700)
        self.anchor = self.state / foundation.ANCHOR
        account = patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(self.home)))
        account.start()
        self.addCleanup(account.stop)

    def test_initialization_and_shared_exclusive(self):
        self.assertEqual(foundation.inspect()['status'], 'absent')
        lock = foundation.initialize()
        try:
            self.assertEqual(foundation.inspect()['status'], 'committed-unverified')
            with self.assertRaises(foundation.FoundationError):
                foundation.acquire()
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        finally:
            os.close(lock)
        a = foundation.acquire()
        b = foundation.acquire()
        try:
            with self.assertRaises(foundation.FoundationError):
                foundation.acquire(exclusive=True)
        finally:
            os.close(a)
            os.close(b)
        lock = foundation.acquire(exclusive=True)
        os.close(lock)

    def test_inspect_does_not_report_absent_if_anchor_disappears_after_open(self):
        lock = foundation.initialize()
        os.close(lock)
        original = os.stat
        def disappear(name, *args, **kwargs):
            if os.fspath(name) == foundation.ANCHOR and kwargs.get('dir_fd') is not None:
                raise FileNotFoundError(errno.ENOENT, 'injected anchor name change')
            return original(name, *args, **kwargs)
        with patch.object(foundation.os, 'stat', side_effect=disappear):
            with self.assertRaises(foundation.FoundationError) as stopped:
                foundation.inspect()
        self.assertIn('injected anchor name change', str(stopped.exception))
        self.assertTrue(self.anchor.is_dir())
        self.assertEqual(foundation.inspect()['status'], 'committed-unverified')

    def test_inspect_does_not_report_missing_record_if_it_disappears_after_open(self):
        lock = foundation.initialize()
        os.close(lock)
        original = os.stat
        def disappear(name, *args, **kwargs):
            if os.fspath(name) == foundation.JOURNAL and kwargs.get('dir_fd') is not None:
                raise FileNotFoundError(errno.ENOENT, 'injected record name change')
            return original(name, *args, **kwargs)
        with patch.object(foundation.os, 'stat', side_effect=disappear):
            self.assertEqual(foundation.inspect()['status'], 'invalid-record')
        self.assertEqual(foundation.inspect()['status'], 'committed-unverified')

    def test_recover_pending_only_before_lock_creation(self):
        with patch.object(foundation, '_complete', side_effect=foundation.FoundationError('interrupted')):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        before = foundation.inspect()
        self.assertEqual(before, {'status': 'pending-unverified', 'entries': [foundation.JOURNAL]})
        with self.assertRaises(foundation.FoundationError):
            foundation.acquire()
        lock = foundation.recover_pending()
        os.close(lock)
        lock = foundation.acquire()
        os.close(lock)

    def test_pending_with_unknown_file_is_preserved(self):
        with patch.object(foundation, '_complete', side_effect=foundation.FoundationError('interrupted')):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        unknown = self.anchor / foundation.LOCK
        unknown.write_text('foreign')
        with self.assertRaises(foundation.FoundationError):
            foundation.recover_pending()
        self.assertEqual(unknown.read_text(), 'foreign')
        self.assertEqual(foundation.inspect()['status'], 'pending-unverified')

    def test_corrupt_and_mismatched_record_stops_without_repair(self):
        lock = foundation.initialize()
        os.close(lock)
        record = self.anchor / foundation.JOURNAL
        value = json.loads(record.read_text())
        value['identity'][3] += 1
        record.write_text(json.dumps(value))
        with self.assertRaises(foundation.FoundationError):
            foundation.acquire()
        record.write_text('{')
        before = record.read_bytes()
        self.assertEqual(foundation.inspect()['status'], 'invalid-record')
        with self.assertRaises(foundation.FoundationError):
            foundation.recover_pending()
        self.assertEqual(record.read_bytes(), before)

    def test_diagnosis_reports_lock_conflict_without_modification(self):
        lock = foundation.initialize()
        os.close(lock)
        target = self.anchor / foundation.LOCK
        target.rename(self.home / 'old-lock')
        before = foundation.inspect()
        self.assertEqual(before['issues'], ['missing:' + foundation.LOCK])
        self.assertFalse(target.exists())
        target.symlink_to(self.anchor / foundation.JOURNAL)
        self.assertEqual(foundation.inspect()['issues'], ['invalid:' + foundation.LOCK])
        self.assertTrue(target.is_symlink())
        target.unlink()
        target.write_text('foreign')
        target.chmod(0o600)
        self.assertEqual(foundation.inspect()['issues'], ['mismatch:' + foundation.LOCK])
        self.assertEqual(target.read_text(), 'foreign')

    def test_other_xdg_process_cannot_acquire_until_holder_dies(self):
        code = '''import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
fd = f.initialize()
print('ready', flush=True)
sys.stdin.readline()
'''
        env = dict(os.environ, HOME='/different', XDG_STATE_HOME='/different/state')
        child = subprocess.Popen([sys.executable, '-c', code, str(self.home)], cwd=ROOT, env=env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with patch.dict(os.environ, {'HOME': '/another', 'XDG_STATE_HOME': '/another/state'}):
                with self.assertRaises(foundation.FoundationError):
                    foundation.acquire(exclusive=True)
                child.kill()
                child.communicate(timeout=5)
                lock = foundation.acquire(exclusive=True)
                os.close(lock)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_recovery_does_not_race_initialization_before_lock_creation(self):
        code = """import sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = f._complete
def pause(*args):
    print('pending', flush=True)
    sys.stdin.readline()
    return original(*args)
f._complete = pause
fd = f.initialize()
"""
        child = subprocess.Popen([sys.executable, '-c', code, str(self.home)], cwd=ROOT,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'pending')
            with self.assertRaises(foundation.FoundationError):
                foundation.recover_pending()
            self.assertEqual(foundation.inspect()['status'], 'pending-unverified')
            child.kill()
            child.communicate(timeout=5)
            lock = foundation.recover_pending()
            os.close(lock)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_process_death_after_lock_or_staging(self):
        code = """import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = f._write_new
def crash(directory, name, value):
    if name == f.STAGED and sys.argv[2] == 'lock': os._exit(74)
    result = original(directory, name, value)
    if name == f.STAGED: os._exit(75)
    return result
f._write_new = crash
f.initialize()
"""
        for boundary in ('lock', 'staged'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                state = home / '.local/state'
                state.mkdir(parents=True)
                (home / '.local').chmod(0o700)
                state.chmod(0o700)
                result = subprocess.run([sys.executable, '-c', code, str(home), boundary], cwd=ROOT, timeout=5)
                self.assertEqual(result.returncode, 74 if boundary == 'lock' else 75)
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                    before = foundation.inspect()
                    self.assertEqual(before['status'], 'pending-unverified')
                    with self.assertRaises(foundation.FoundationError):
                        foundation.acquire()
                    if boundary == 'lock':
                        with self.assertRaises(foundation.FoundationError):
                            foundation.recover_pending()
                        self.assertEqual(foundation.inspect(), before)
                    else:
                        lock = foundation.recover_pending()
                        os.close(lock)
                        self.assertEqual(foundation.inspect()['status'], 'committed-unverified')

    def test_staged_recovery_refuses_held_lifecycle_lock(self):
        with patch.object(foundation.os, 'replace', side_effect=OSError('interrupted')):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        fd = os.open(self.anchor / foundation.LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = foundation.inspect()
            with self.assertRaises(foundation.FoundationError):
                foundation.recover_pending()
            self.assertEqual(foundation.inspect(), before)
        finally:
            os.close(fd)
        recovered = foundation.recover_pending()
        os.close(recovered)

    def test_initialization_rejects_changed_staged_record(self):
        original = foundation._write_new
        def change(directory, name, value):
            original(directory, name, value)
            if name == foundation.STAGED:
                with open(self.anchor / name, 'w', encoding='utf-8') as output:
                    output.write('foreign')
        with patch.object(foundation, '_write_new', side_effect=change):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        self.assertEqual((self.anchor / foundation.STAGED).read_text(), 'foreign')
        self.assertEqual(foundation.inspect()['status'], 'pending-unverified')

    def test_invalid_staged_record_is_preserved(self):
        with patch.object(foundation.os, 'replace', side_effect=OSError('interrupted')):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        staged = self.anchor / foundation.STAGED
        value = json.loads(staged.read_text())
        value['identity'][3] += 1
        staged.write_text(json.dumps(value))
        before = staged.read_bytes()
        with self.assertRaises(foundation.FoundationError):
            foundation.recover_pending()
        self.assertEqual(staged.read_bytes(), before)
        self.assertEqual(foundation.inspect()['status'], 'pending-unverified')

    def test_process_death_after_commit_rename_can_be_opened(self):
        code = """import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
replace = f.os.replace
def crash(*args, **kwargs):
    replace(*args, **kwargs)
    os._exit(76)
f.os.replace = crash
f.initialize()
"""
        result = subprocess.run([sys.executable, '-c', code, str(self.home)], cwd=ROOT, timeout=5)
        self.assertEqual(result.returncode, 76)
        self.assertEqual(foundation.inspect()['status'], 'committed-unverified')
        lock = foundation.acquire(exclusive=True)
        os.close(lock)

    def test_duplicate_record_keys_are_rejected(self):
        lock = foundation.initialize()
        os.close(lock)
        record = self.anchor / foundation.JOURNAL
        record.write_text('{"schema":1,"schema":1,"state":"pending"}')
        self.assertEqual(foundation.inspect()['status'], 'invalid-record')
        with self.assertRaises(foundation.FoundationError):
            foundation.recover_pending()

    def test_fsync_failure_stops_without_deleting_record(self):
        with patch.object(foundation.os, 'fsync', side_effect=OSError('sync failed')):
            with self.assertRaises(foundation.FoundationError):
                foundation.initialize()
        self.assertEqual(foundation.inspect()['status'], 'incomplete')
        self.assertTrue(self.anchor.exists())
        with self.assertRaises(foundation.FoundationError):
            foundation.initialize()

    def test_real_process_death_with_pending_record(self):
        code = '''import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
def crash(*args): os._exit(73)
f._complete = crash
f.initialize()
'''
        result = subprocess.run([sys.executable, '-c', code, str(self.home)], cwd=ROOT, timeout=5)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(foundation.inspect()['status'], 'pending-unverified')
        with self.assertRaises(foundation.FoundationError):
            foundation.acquire()
        lock = foundation.recover_pending()
        os.close(lock)


class MissingParentInspectionTests(unittest.TestCase):
    def test_missing_parents_are_read_only_and_distinguished_from_unsafe_parent(self):
        import installation_registry as registry
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            with patch.object(installation_paths.pwd, 'getpwuid',
                              return_value=SimpleNamespace(pw_dir=str(home))):
                for inspect in (foundation.inspect, registry.inspect):
                    self.assertEqual(inspect(), {'status': 'parent-absent', 'missing': '.local'})
                self.assertEqual(list(home.iterdir()), [])
                local = home / '.local'
                local.mkdir(mode=0o700)
                for inspect in (foundation.inspect, registry.inspect):
                    self.assertEqual(inspect(), {'status': 'parent-absent', 'missing': 'state'})
                self.assertEqual(list(local.iterdir()), [])
                local.chmod(0o777)
                with self.assertRaises(foundation.FoundationError):
                    foundation.inspect()
                with self.assertRaises(registry.RegistryError):
                    registry.inspect()


if __name__ == '__main__':
    unittest.main()
