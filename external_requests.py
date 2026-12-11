"""Bounded, ordered acceptance and display arbitration for external requests.

The caller validates targets and owns the panes. This module does no filesystem,
IPC or UI work; all methods are safe to call from different threads.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from threading import Lock


@dataclass(frozen=True)
class Request:
    sequence: int
    path: str
    source: str


@dataclass(frozen=True)
class DisplayCandidate:
    sequence: int
    pane_id: str


class ExternalRequests:
    """Accept batches atomically; process FIFO and arbitrate display separately."""

    def __init__(self, capacity: int, concurrency: int):
        if (type(capacity) is not int or capacity < 1 or type(concurrency) is not int
                or concurrency < 1 or concurrency > capacity):
            raise ValueError("要求容量と同時処理数が不正です")
        self.capacity = capacity
        self.concurrency = concurrency
        self._lock = Lock()
        self._next_sequence = 1
        self._waiting: deque[Request] = deque()
        self._processing: dict[int, Request] = {}
        self._candidate: DisplayCandidate | None = None
        self._display_barrier = 0

    def accept_batch(self, paths: list[str], source: str) -> list[Request | None]:
        """Return one result per input; None means rejected before acceptance."""
        if not isinstance(paths, list) or not isinstance(source, str) or not all(isinstance(path, str) for path in paths):
            raise TypeError("要求の対象と受付経路が不正です")
        with self._lock:
            available = self.capacity - len(self._waiting) - len(self._processing)
            results: list[Request | None] = []
            for path in paths:
                if available <= 0:
                    results.append(None)
                    continue
                request = Request(self._next_sequence, path, source)
                self._next_sequence += 1
                self._waiting.append(request)
                results.append(request)
                available -= 1
            return results

    def start_next(self) -> Request | None:
        with self._lock:
            if not self._waiting or len(self._processing) >= self.concurrency:
                return None
            request = self._waiting.popleft()
            self._processing[request.sequence] = request
            return request

    def finish(self, sequence: int, pane_id: str | None) -> Request:
        """Complete a request; None denotes failure, not a display candidate."""
        if pane_id is not None and (not isinstance(pane_id, str) or not pane_id):
            raise ValueError("ペインIDが不正です")
        with self._lock:
            request = self._processing.pop(sequence, None)
            if request is None:
                raise ValueError("処理中の要求ではありません")
            if pane_id is not None and sequence > self._display_barrier:
                if self._candidate is None or sequence > self._candidate.sequence:
                    self._candidate = DisplayCandidate(sequence, pane_id)
            return request

    def display_candidate(self, *, blocked: bool = False) -> DisplayCandidate | None:
        with self._lock:
            return None if blocked else self._candidate

    def commit_display(self, candidate: DisplayCandidate, *, blocked: bool = False, pane_exists: bool = True) -> bool:
        """Recheck eligibility immediately before the caller displays the pane.

        The caller must serialize this check and its UI update with pane closure
        and explicit selections, for example by executing them on the UI thread.
        """
        if not isinstance(candidate, DisplayCandidate):
            return False
        with self._lock:
            if candidate != self._candidate or candidate.sequence <= self._display_barrier:
                return False
            if not pane_exists:
                self._display_barrier = self._next_sequence - 1
                self._candidate = None
                return False
            if blocked:
                return False
            self._display_barrier = candidate.sequence
            self._candidate = None
            return True

    def user_selected_pane(self) -> None:
        """Cancel auto-display for every request accepted before this action."""
        with self._lock:
            self._display_barrier = self._next_sequence - 1
            self._candidate = None

    def pane_closed(self, pane_id: str) -> None:
        """Closing the current candidate also prevents earlier requests resurfacing."""
        with self._lock:
            if self._candidate is not None and self._candidate.pane_id == pane_id:
                self._display_barrier = self._next_sequence - 1
                self._candidate = None

    def pending_count(self) -> int:
        with self._lock:
            return len(self._waiting) + len(self._processing)
