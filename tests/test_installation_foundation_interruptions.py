"""Fault injection for the isolated foundation; no real home is modified."""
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

# One row for each fsync in initialize(), ordered by execution. A new sync
# requires an explicit decision about its failure and process-death behavior.
SYNC_ORDER = [
    'state', 'pending-file', 'anchor', 'pending-file', 'anchor', 'state',
    'lock-file', 'anchor', 'staged-file', 'anchor', 'state',
]
OUTCOME = ['incomplete', 'pending', 'pending', 'pending', 'pending', 'pending',
           'ambiguous-lock', 'ambiguous-lock', 'staged', 'committed', 'committed']


def sync_kind(fd):
    path = Path(os.readlink('/proc/self/fd/' + str(fd)))
    return {foundation.JOURNAL: 'pending-file', foundation.LOCK: 'lock-file',
            foundation.STAGED: 'staged-file', foundation.ANCHOR: 'anchor',
            'state': 'state'}[path.name]


class InterruptionTests(unittest.TestCase):
    def make_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        state = home / '.local/state'
        state.mkdir(parents=True)
        state.chmod(0o700)
        state.parent.chmod(0o700)
        return home

    def check_outcome(self, home, expected):
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
            anchor = home / '.local/state' / foundation.ANCHOR
            if expected == 'incomplete':
                self.assertEqual(foundation.inspect()['status'], 'incomplete')
                with self.assertRaises(foundation.FoundationError):
                    foundation.recover_pending()
                with self.assertRaises(foundation.FoundationError):
                    foundation.acquire()
                self.assertEqual(list(anchor.iterdir()), [])
            elif expected in ('pending', 'staged'):
                self.assertEqual(foundation.inspect()['status'], 'pending-unverified')
                with self.assertRaises(foundation.FoundationError):
                    foundation.acquire()
                fd = foundation.recover_pending()
                os.close(fd)
                fd = foundation.acquire()
                os.close(fd)
            elif expected == 'ambiguous-lock':
                before = {p.name: p.read_bytes() for p in anchor.iterdir()}
                with self.assertRaises(foundation.FoundationError):
                    foundation.recover_pending()
                with self.assertRaises(foundation.FoundationError):
                    foundation.acquire()
                self.assertEqual({p.name: p.read_bytes() for p in anchor.iterdir()}, before)
            else:
                self.assertEqual(foundation.inspect()['status'], 'committed-unverified')
                fd = foundation.acquire()
                os.close(fd)

    def test_fsync_order_and_each_sync_failure(self):
        for stop in range(len(SYNC_ORDER) + 1):
            with self.subTest(failed_sync=stop):
                home = self.make_home()
                events = []
                real = os.fsync
                def injected(fd):
                    events.append(sync_kind(fd))
                    if len(events) == stop:
                        raise OSError('injected fsync failure')
                    return real(fd)
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                    with patch.object(foundation.os, 'fsync', side_effect=injected):
                        if stop:
                            with self.assertRaises(foundation.FoundationError):
                                foundation.initialize()
                        else:
                            fd = foundation.initialize()
                            os.close(fd)
                self.assertEqual(events, SYNC_ORDER[:stop] if stop else SYNC_ORDER)
                if stop:
                    self.check_outcome(home, OUTCOME[stop - 1])

    def test_process_exit_after_each_successful_sync(self):
        code = '''import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = os.fsync
count = 0
def crash(fd):
    global count
    original(fd)
    count += 1
    if count == int(sys.argv[2]): os._exit(77)
f.os.fsync = crash
f.initialize()
os._exit(78)
'''
        for stop, expected in enumerate(OUTCOME, 1):
            with self.subTest(sync=stop):
                home = self.make_home()
                result = subprocess.run([sys.executable, '-c', code, str(home), str(stop)], cwd=ROOT, timeout=5)
                self.assertEqual(result.returncode, 77)
                self.check_outcome(home, expected)

    def test_partial_record_creation_stops_without_deletion(self):
        code = """import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = f._write_new
def crash(directory, name, value):
    if name == sys.argv[2]:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        os.write(fd, b'{')
        os._exit(79)
    original(directory, name, value)
f._write_new = crash
f.initialize()
"""
        for name in (foundation.JOURNAL, foundation.STAGED):
            with self.subTest(file=name):
                home = self.make_home()
                result = subprocess.run([sys.executable, '-c', code, str(home), name], cwd=ROOT, timeout=5)
                self.assertEqual(result.returncode, 79)
                anchor = home / '.local/state' / foundation.ANCHOR
                before = {p.name: p.read_bytes() for p in anchor.iterdir()}
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                    with self.assertRaises(foundation.FoundationError):
                        foundation.acquire()
                    with self.assertRaises(foundation.FoundationError):
                        foundation.recover_pending()
                self.assertEqual({p.name: p.read_bytes() for p in anchor.iterdir()}, before)

    def test_each_recovery_sync_failure_can_be_retried_or_stops(self):
        orders = {
            'pending': ['pending-file', 'anchor', 'state', 'lock-file', 'anchor', 'staged-file', 'anchor', 'state'],
            'staged': ['lock-file', 'staged-file', 'anchor', 'anchor', 'state'],
        }
        for scenario in ('pending', 'staged'):
            expected_count = len(orders[scenario])
            for stop in range(1, expected_count + 1):
                with self.subTest(scenario=scenario, failed_sync=stop):
                    home = self.make_home()
                    with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                        if scenario == 'pending':
                            with patch.object(foundation, '_complete', side_effect=foundation.FoundationError('stop')):
                                with self.assertRaises(foundation.FoundationError):
                                    foundation.initialize()
                        else:
                            with patch.object(foundation.os, 'replace', side_effect=OSError('stop')):
                                with self.assertRaises(foundation.FoundationError):
                                    foundation.initialize()
                        real = os.fsync
                        calls = []
                        def injected(fd):
                            calls.append(sync_kind(fd))
                            if len(calls) == stop:
                                raise OSError('injected fsync failure')
                            return real(fd)
                        with patch.object(foundation.os, 'fsync', side_effect=injected):
                            with self.assertRaises(foundation.FoundationError):
                                foundation.recover_pending()
                        self.assertEqual(calls, orders[scenario][:stop])
                    if scenario == 'pending':
                        expected = OUTCOME[stop + 2]
                    else:
                        expected = 'staged' if stop <= 3 else 'committed'
                    self.check_outcome(home, expected)

    def test_process_exit_after_each_recovery_sync(self):
        code = """import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
original = os.fsync
count = 0
def crash(fd):
    global count
    original(fd)
    count += 1
    if count == int(sys.argv[2]): os._exit(80)
f.os.fsync = crash
f.recover_pending()
os._exit(81)
"""
        for scenario in ('pending', 'staged'):
            count = 8 if scenario == 'pending' else 5
            for stop in range(1, count + 1):
                with self.subTest(scenario=scenario, sync=stop):
                    home = self.make_home()
                    with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
                        if scenario == 'pending':
                            with patch.object(foundation, '_complete', side_effect=foundation.FoundationError('stop')):
                                with self.assertRaises(foundation.FoundationError):
                                    foundation.initialize()
                        else:
                            with patch.object(foundation.os, 'replace', side_effect=OSError('stop')):
                                with self.assertRaises(foundation.FoundationError):
                                    foundation.initialize()
                    result = subprocess.run([sys.executable, '-c', code, str(home), str(stop)], cwd=ROOT, timeout=5)
                    self.assertEqual(result.returncode, 80)
                    if scenario == 'pending':
                        expected = OUTCOME[stop + 2]
                    else:
                        expected = 'staged' if stop <= 3 else 'committed'
                    self.check_outcome(home, expected)

    def test_acquisition_sync_failure_releases_lock(self):
        home = self.make_home()
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
            fd = foundation.initialize()
            os.close(fd)
            for stop in (1, 2):
                calls = []
                real = os.fsync
                def injected(fd):
                    calls.append(sync_kind(fd))
                    if len(calls) == stop:
                        raise OSError('injected fsync failure')
                    return real(fd)
                with patch.object(foundation.os, 'fsync', side_effect=injected):
                    with self.assertRaises(foundation.FoundationError):
                        foundation.acquire(exclusive=True)
                self.assertEqual(calls, ['anchor', 'state'][:stop])
                fd = foundation.acquire(exclusive=True)
                os.close(fd)

    def test_record_fifo_is_refused_without_waiting(self):
        home = self.make_home()
        code = '''import os, sys
from types import SimpleNamespace
import installation_foundation as f
import installation_paths as p
p.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
try: f.acquire()
except f.FoundationError: sys.exit(0)
sys.exit(1)
'''
        anchor = home / '.local/state' / foundation.ANCHOR
        anchor.mkdir(mode=0o700)
        anchor.chmod(0o700)
        os.mkfifo(anchor / foundation.JOURNAL, 0o600)
        result = subprocess.run([sys.executable, '-c', code, str(home)], cwd=ROOT, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertTrue((anchor / foundation.JOURNAL).exists())


if __name__ == '__main__':
    unittest.main()
