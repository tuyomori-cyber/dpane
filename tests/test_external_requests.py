import unittest
from concurrent.futures import ThreadPoolExecutor

from external_requests import DisplayCandidate, ExternalRequests


class ExternalRequestsTests(unittest.TestCase):
    def test_fifo_partial_acceptance_and_duplicates(self):
        queue = ExternalRequests(capacity=3, concurrency=2)
        accepted = queue.accept_batch(["/a", "/a", "/b", "/c"], "cli")
        self.assertEqual([item.path if item else None for item in accepted], ["/a", "/a", "/b", None])
        self.assertEqual([item.sequence for item in accepted if item], [1, 2, 3])
        first = queue.start_next()
        second = queue.start_next()
        self.assertEqual((first.sequence, second.sequence), (1, 2))
        self.assertIsNone(queue.start_next())
        self.assertEqual(queue.pending_count(), 3)
        queue.finish(second.sequence, "pane-2")
        extra = queue.accept_batch(["/later"], "other")[0]
        self.assertEqual(extra.sequence, 4)
        self.assertEqual(queue.start_next().sequence, 3)
        queue.finish(first.sequence, None)
        self.assertEqual(queue.start_next().sequence, 4)

    def test_concurrent_batches_are_not_interleaved(self):
        queue = ExternalRequests(40, 2)
        with ThreadPoolExecutor(max_workers=4) as executor:
            batches = list(executor.map(lambda name: queue.accept_batch([name] * 10, name), ["a", "b", "c", "d"]))
        for batch in batches:
            sequences = [item.sequence for item in batch]
            self.assertEqual(sequences, list(range(sequences[0], sequences[0] + 10)))
        self.assertEqual(queue.pending_count(), 40)

    def test_newest_success_is_candidate_when_later_request_fails(self):
        queue = ExternalRequests(4, 3)
        requests = queue.accept_batch(["/a", "/b", "/c"], "cli")
        for _ in requests:
            queue.start_next()
        queue.finish(2, "b")
        queue.finish(3, None)
        self.assertEqual(queue.display_candidate(), DisplayCandidate(2, "b"))
        self.assertIsNone(queue.display_candidate(blocked=True))
        self.assertFalse(queue.commit_display(DisplayCandidate(2, "b"), blocked=True))
        self.assertTrue(queue.commit_display(DisplayCandidate(2, "b")))
        queue.finish(1, "a")
        self.assertIsNone(queue.display_candidate())

    def test_out_of_order_completion_and_stale_commit(self):
        queue = ExternalRequests(2, 2)
        queue.accept_batch(["/a", "/b"], "cli")
        queue.start_next()
        queue.start_next()
        queue.finish(1, "a")
        old = queue.display_candidate()
        queue.finish(2, "b")
        self.assertFalse(queue.commit_display(old))
        self.assertTrue(queue.commit_display(queue.display_candidate()))
        self.assertFalse(queue.commit_display(old))

    def test_selection_cancels_earlier_display_without_canceling_work(self):
        queue = ExternalRequests(3, 2)
        queue.accept_batch(["/a", "/b"], "cli")
        queue.start_next()
        queue.start_next()
        queue.finish(1, "a")
        queue.user_selected_pane()
        queue.finish(2, "b")
        self.assertIsNone(queue.display_candidate())
        queue.accept_batch(["/c"], "cli")
        queue.start_next()
        queue.finish(3, "c")
        self.assertEqual(queue.display_candidate().pane_id, "c")

    def test_missing_candidate_never_resurfaces_older_work(self):
        queue = ExternalRequests(2, 2)
        queue.accept_batch(["/a", "/b"], "cli")
        queue.start_next()
        queue.start_next()
        queue.finish(2, "b")
        candidate = queue.display_candidate()
        self.assertFalse(queue.commit_display(candidate, pane_exists=False))
        queue.finish(1, "a")
        self.assertIsNone(queue.display_candidate())
        self.assertFalse(queue.commit_display(candidate))

    def test_closing_candidate_prevents_older_late_results_resurfacing(self):
        queue = ExternalRequests(3, 2)
        queue.accept_batch(["/a", "/b"], "cli")
        queue.start_next()
        queue.start_next()
        queue.finish(2, "b")
        queue.pane_closed("b")
        queue.finish(1, "a")
        self.assertIsNone(queue.display_candidate())
        queue.accept_batch(["/c"], "cli")
        queue.start_next()
        queue.finish(3, "c")
        self.assertEqual(queue.display_candidate().pane_id, "c")

    def test_invalid_completion_and_capacity_do_not_corrupt_state(self):
        with self.assertRaises(ValueError):
            ExternalRequests(2, 3)
        queue = ExternalRequests(1, 1)
        with self.assertRaises(TypeError):
            queue.accept_batch(["/a", 2], "cli")
        self.assertEqual(queue.pending_count(), 0)
        request = queue.accept_batch(["/a"], "cli")[0]
        queue.start_next()
        with self.assertRaises(ValueError):
            queue.finish(request.sequence, "")
        self.assertEqual(queue.pending_count(), 1)
        queue.finish(request.sequence, None)
        with self.assertRaises(ValueError):
            queue.finish(request.sequence, "pane")
        self.assertEqual(queue.pending_count(), 0)


if __name__ == "__main__":
    unittest.main()
