"""Bounded FIFO validation of batches away from the GTK main loop.

Validation here does not mean acceptance into ExternalRequests. Delivery is
posted to the owner's event loop, and the owner is responsible for accepting
and processing the results. A blocked validator runs in a daemon thread: it
cannot be forcefully cancelled, but it does not prevent process termination.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from queue import Full, Queue
from threading import Event, Lock, Thread
from typing import Callable

import external_targets


@dataclass(frozen=True)
class ValidatedBatch:
    results: list[external_targets.TargetResult]
    error: str | None = None


class BatchValidator:
    """Validate one batch at a time in its received order, without GUI I/O."""

    def __init__(self, dispatch: Callable, *, max_waiting: int = 32,
                 validate: Callable = external_targets.validate_target):
        if type(max_waiting) is not int or max_waiting < 1:
            raise ValueError("受付待ちバッチの上限が不正です")
        self._dispatch = dispatch
        self._validate = validate
        self._jobs = Queue(maxsize=max_waiting)
        self._lock = Lock()
        self._pending = 0
        self._thread = Thread(target=self._run, name="external-batch-validator", daemon=True)
        self._thread.start()

    def submit(self, arguments: list[str], cwd: Path, callback: Callable[[ValidatedBatch], None]) -> bool:
        if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
            raise TypeError("引数が不正です")
        if not isinstance(cwd, Path) or not cwd.is_absolute() or not callable(callback):
            raise ValueError("受付情報が不正です")
        with self._lock:
            try:
                self._jobs.put_nowait((arguments[:], cwd, callback))
            except Full:
                return False
            self._pending += 1
        return True

    def pending_count(self) -> int:
        with self._lock:
            return self._pending

    def _run(self) -> None:
        while True:
            arguments, cwd, callback = self._jobs.get()
            try:
                results = [self._validate(argument, cwd) for argument in arguments]
                result = ValidatedBatch(results)
            except Exception as error:
                result = ValidatedBatch([], f"要求の検証に失敗しました: {error}")
            delivered = Event()
            self._dispatch(self._deliver, callback, result, delivered)
            # A Gio.ApplicationCommandLine may be retained by the callback;
            # drop worker-thread references so the remote response can finish.
            del callback, result, arguments, cwd
            # Do not rely on event-loop source ordering: the next batch starts
            # only after this batch has been delivered on the owner thread.
            delivered.wait()

    def _deliver(self, callback: Callable, result: ValidatedBatch, delivered: Event) -> bool:
        try:
            callback(result)
        finally:
            with self._lock:
                self._pending -= 1
            delivered.set()
        return False
