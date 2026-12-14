import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests/experiments'))
import install_anchor_probe as probe


class AnchorProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.target = self.home / 'state' / 'dpane'

    def test_inspection_distinguishes_partial_and_pending_without_adoption(self):
        self.assertEqual(probe.inspect(self.home), {'status': 'absent'})
        anchor = self.home / probe.ANCHOR
        anchor.mkdir(mode=0o700)
        self.assertEqual(probe.inspect(self.home), {'status': 'incomplete'})
        anchor.rmdir()
        probe.begin(self.home, self.target)
        request = anchor / 'request.json'
        before = request.read_bytes()
        self.assertEqual(probe.inspect(self.home), {'status': 'pending-unverified', 'target': str(self.target)})
        self.assertEqual(request.read_bytes(), before)
        self.assertFalse(self.target.exists())
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)

    def test_inspection_rejects_symlink_and_invalid_record(self):
        anchor = self.home / probe.ANCHOR
        anchor.symlink_to(self.home / 'outside')
        self.assertEqual(probe.inspect(self.home)['status'], 'invalid-anchor')
        anchor.unlink()
        anchor.mkdir(mode=0o700)
        (anchor / 'request.json').symlink_to('/dev/null')
        self.assertEqual(probe.inspect(self.home)['status'], 'invalid-record')
        self.assertTrue((anchor / 'request.json').is_symlink())

    def test_create_pending_does_not_touch_target(self):
        probe.begin(self.home, self.target)
        record = json.loads((self.home / probe.ANCHOR / 'request.json').read_text())
        self.assertEqual(record['target'], str(self.target))
        self.assertEqual(record['state'], 'pending')
        self.assertFalse(self.target.exists())
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.home / 'other')

    def test_existing_link_and_unsafe_home_are_not_adopted(self):
        anchor = self.home / probe.ANCHOR
        anchor.symlink_to(self.home / 'outside')
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)
        self.assertTrue(anchor.is_symlink())
        anchor.unlink()
        self.home.chmod(0o777)
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)
        self.assertFalse(anchor.exists())
        self.home.chmod(0o700)

    def test_crash_before_request_refuses_second_begin(self):
        opener = probe.os.open
        def fail(name, flags, *args, **kwargs):
            if name == 'request.json':
                raise OSError('simulated crash boundary')
            return opener(name, flags, *args, **kwargs)
        with patch.object(probe.os, 'open', side_effect=fail):
            with self.assertRaises(probe.AnchorError):
                probe.begin(self.home, self.target)
        self.assertTrue((self.home / probe.ANCHOR).is_dir())
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)

    def test_retained_lease_covers_following_work(self):
        lease = probe.begin(self.home, self.target, retain_activity=True)
        try:
            self.assertEqual(probe.inspect_activity(self.home), 'busy')
            with self.assertRaises(probe.AnchorError):
                probe.begin(self.home, self.home / 'other')
        finally:
            os.close(lease)
        self.assertEqual(probe.inspect_activity(self.home), 'available')
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)

    def test_available_before_first_lock_does_not_permit_second_install(self):
        code = """import sys
sys.path.insert(0, sys.argv[1])
import install_anchor_probe as p
flock = p.fcntl.flock
def pause(fd, operation):
    print('before-lock', flush=True)
    sys.stdin.readline()
    return flock(fd, operation)
p.fcntl.flock = pause
p.begin(sys.argv[2], sys.argv[3])
"""
        child = subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                  str(self.home), str(self.target)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'before-lock')
            self.assertEqual(probe.inspect_activity(self.home), 'available')
            with self.assertRaises(probe.AnchorError):
                probe.begin(self.home, self.home / 'other')
            out, err = child.communicate('continue\n', timeout=5)
            self.assertEqual(child.returncode, 0, err)
            self.assertEqual(probe.inspect(self.home)['status'], 'pending-unverified')
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_activity_snapshot_during_work_and_after_process_death(self):
        code = """import os, sys
sys.path.insert(0, sys.argv[1])
import install_anchor_probe as p
real_fsync = p.os.fsync
def pause(fd):
    print('locked', flush=True)
    sys.stdin.readline()
    real_fsync(fd)
p.os.fsync = pause
p.begin(sys.argv[2], sys.argv[3])
"""
        child = subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                  str(self.home), str(self.target)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'locked')
            self.assertEqual(probe.inspect_activity(self.home), 'busy')
            child.kill()
            child.communicate(timeout=5)
            self.assertEqual(probe.inspect_activity(self.home), 'available')
            self.assertEqual(probe.inspect(self.home)['status'], 'pending-unverified')
            with self.assertRaises(probe.AnchorError):
                probe.begin(self.home, self.target)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_activity_absence_and_symlink_are_not_adopted(self):
        self.assertEqual(probe.inspect_activity(self.home), 'unavailable')
        anchor = self.home / probe.ANCHOR
        anchor.mkdir(mode=0o700)
        self.assertEqual(probe.inspect_activity(self.home), 'unavailable')
        (anchor / 'activity.lock').symlink_to('/dev/null')
        self.assertEqual(probe.inspect_activity(self.home), 'invalid')
        self.assertTrue((anchor / 'activity.lock').is_symlink())

    def test_process_exit_after_anchor_creation_leaves_diagnostic_state(self):
        code = """import os, sys
sys.path.insert(0, sys.argv[1])
import install_anchor_probe as p
mkdir = p.os.mkdir
def crash(*args, **kwargs):
    mkdir(*args, **kwargs)
    os._exit(70)
p.os.mkdir = crash
p.begin(sys.argv[2], sys.argv[3])
"""
        child = subprocess.run([sys.executable, '-c', code, str(ROOT / 'tests/experiments'),
                                str(self.home), str(self.target)], timeout=10)
        self.assertEqual(child.returncode, 70)
        self.assertTrue((self.home / probe.ANCHOR).is_dir())
        self.assertFalse((self.home / probe.ANCHOR / 'request.json').exists())
        with self.assertRaises(probe.AnchorError):
            probe.begin(self.home, self.target)

    def test_concurrent_distinct_xdg_states_one_winner(self):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import install_anchor_probe as p; '
                'sys.stdin.readline(); '
                '\ntry: p.begin(sys.argv[2], sys.argv[3]); print("created")'
                '\nexcept p.AnchorError: print("stopped")')
        children = []
        try:
            for i in range(2):
                state = self.home / f'state-{i}'
                env = dict(os.environ, XDG_STATE_HOME=str(state))
                children.append(subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'tests/experiments'), str(self.home), str(state)],
                                                 env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            for child in children:
                child.stdin.write('\n')
                child.stdin.flush()
            results = []
            for child in children:
                out, err = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, err)
                results.append(out.strip())
            self.assertEqual(sorted(results), ['created', 'stopped'])
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()


if __name__ == '__main__':
    unittest.main()
