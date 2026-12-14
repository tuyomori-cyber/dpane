import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from unittest.mock import patch

from gi.repository import GLib

import external_batch_validation
import validation_slots


class ValidationProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp.name})
        self.env.start()
        self.validator = external_batch_validation.ProcessBatchValidator(GLib)

    def tearDown(self):
        self.validator.cancel_all()
        self.env.stop()
        self.tmp.cleanup()

    def wait(self, predicate):
        loop = GLib.MainLoop()
        timed_out = [True]
        def check():
            if predicate():
                timed_out[0] = False
                loop.quit()
                return False
            return True
        tick = GLib.timeout_add(10, check)
        deadline = GLib.timeout_add(5000, lambda: (loop.quit(), False)[1])
        loop.run()
        if timed_out[0]:
            GLib.source_remove(tick)
        else:
            GLib.source_remove(deadline)
        self.assertFalse(timed_out[0], "validation timed out")

    def test_results_and_fifo(self):
        replies = []
        cwd = Path(self.tmp.name)
        self.validator.submit([self.tmp.name, "missing"], cwd, lambda b: replies.append((1, b)))
        self.validator.submit([self.tmp.name], cwd, lambda b: replies.append((2, b)))
        self.wait(lambda: len(replies) == 2)
        self.assertEqual([x[0] for x in replies], [1, 2])
        self.assertIsNone(replies[0][1].error)
        self.assertIsNotNone(replies[0][1].results[0].path)
        self.assertIsNotNone(replies[0][1].results[1].error)

    def test_slots_full_and_released_by_close(self):
        slots = [validation_slots.acquire_slot() for _ in range(4)]
        try:
            with self.assertRaises(validation_slots.SlotError):
                validation_slots.acquire_slot()
            os.close(slots.pop())
            slots.append(validation_slots.acquire_slot())
        finally:
            for fd in slots:
                os.close(fd)

    def test_cancel_queued_batch_once(self):
        replies = []
        self.validator.submit(["missing"], Path(self.tmp.name), replies.append)
        self.validator.cancel_all()
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].cancelled)
        self.assertEqual(replies[0].arguments, ("missing",))

    def test_symlink_slot_rejected(self):
        directory = Path(self.tmp.name) / "dpane-dev-validation-slots"
        directory.mkdir(mode=0o700)
        (directory / "slot-0.lock").symlink_to("elsewhere")
        with self.assertRaises(validation_slots.SlotError):
            validation_slots.acquire_slot()

    def test_inherited_lock_survives_parent_fd_close(self):
        fd = validation_slots.acquire_slot()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], pass_fds=(fd,))
        os.close(fd)
        others = []
        try:
            others = [validation_slots.acquire_slot() for _ in range(3)]
            with self.assertRaises(validation_slots.SlotError):
                validation_slots.acquire_slot()
            child.terminate()
            child.wait(timeout=3)
            others.append(validation_slots.acquire_slot())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
            for slot in others:
                os.close(slot)

    def test_protocol_rejects_bad_order_and_incomplete_done(self):
        job = {"arguments": ("a",), "results": [], "done": False}
        with self.assertRaises(ValueError):
            self.validator._message(job, {"type": "done"})
        with self.assertRaises(ValueError):
            self.validator._message(job, {"type": "result", "index": 1, "argument": "a",
                                          "path": "/tmp", "error": None})

    def submit_fake_worker(self, code, replies):
        """Replace only the executable while retaining real pipes and locks."""
        popen = subprocess.Popen
        def spawn(_args, **kwargs):
            return popen([sys.executable, "-c", code], **kwargs)
        with patch.object(external_batch_validation.subprocess, "Popen", side_effect=spawn):
            self.validator.submit(["missing"], Path(self.tmp.name), replies.append)
            self.validator._start_next()
            self.assertIn("process", self.validator.active)

    def test_partial_message_does_not_block_main_loop_and_can_cancel(self):
        replies = []
        code = ("import sys,time; sys.stdin.readline(); sys.stdin.readline(); "
                "sys.stdout.write('{\\\"type\\\":'); sys.stdout.flush(); time.sleep(10)")
        self.submit_fake_worker(code, replies)
        self.wait(lambda: bool(self.validator.active["buffer"]))
        self.assertEqual(replies, [])
        self.validator.cancel_all()
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].cancelled)
        self.wait(lambda: not self.validator.children)
        self.assertEqual(len(replies), 1)

    def test_oversized_unterminated_message_rejected(self):
        replies = []
        code = ("import sys; sys.stdin.readline(); sys.stdin.readline(); "
                "sys.stdout.buffer.write(b'x' * 65536); sys.stdout.flush()")
        self.submit_fake_worker(code, replies)
        self.wait(lambda: bool(replies))
        self.assertIn("上限", replies[0].error)
        self.assertFalse(replies[0].cancelled)
        self.assertEqual(self.validator.pending_count(), 0)

    def test_worker_abnormal_exit_does_not_accept_and_next_batch_runs(self):
        replies = []
        code = "import os,sys; sys.stdin.readline(); sys.stdin.readline(); os._exit(9)"
        self.submit_fake_worker(code, replies)
        self.validator.submit([self.tmp.name], Path(self.tmp.name), replies.append)
        self.wait(lambda: len(replies) == 2)
        self.assertIsNotNone(replies[0].error)
        self.assertEqual(replies[0].results, [])
        self.assertIsNone(replies[1].error)
        self.assertEqual(replies[1].results[0].path, self.tmp.name)

    def test_slot_exhaustion_is_rejected_without_starting_worker(self):
        slots = [validation_slots.acquire_slot() for _ in range(4)]
        replies = []
        try:
            self.validator.submit([self.tmp.name], Path(self.tmp.name), replies.append)
            self.wait(lambda: len(replies) == 1)
            self.assertIn("すべて使用中", replies[0].error)
            self.assertEqual(self.validator.children, set())
        finally:
            for fd in slots:
                os.close(fd)

    def test_cancellation_wins_over_late_completion(self):
        replies = []
        code = ("import sys,time,json; sys.stdin.readline(); target=json.loads(sys.stdin.readline()); "
                "print(json.dumps({'type':'result','index':0,'argument':target['value'],"
                "'path':'/tmp','error':None}),flush=True); "
                "print(json.dumps({'type':'done'}),flush=True); time.sleep(10)")
        self.submit_fake_worker(code, replies)
        self.wait(lambda: self.validator.active["done"])
        job = self.validator.active
        self.validator.cancel_all()
        self.validator._complete_when_exited(job)
        self.validator._finish(job)
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0].cancelled)
        self.assertEqual(len(replies[0].results), 1)
        self.wait(lambda: not self.validator.children)

    def test_completion_wins_over_later_cancel(self):
        replies = []
        self.validator.submit([self.tmp.name], Path(self.tmp.name), replies.append)
        self.wait(lambda: len(replies) == 1)
        self.validator.cancel_all()
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0].cancelled)
        self.assertIsNone(replies[0].error)
