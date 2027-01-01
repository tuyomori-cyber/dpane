"""Bounded FIFO validation of batches away from the GTK main loop.

Validation is separate from acceptance into ExternalRequests. The production
validator isolates filesystem calls in a child process.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from queue import Full, Queue
from threading import Event, Lock, Thread
from typing import Callable
from collections import deque
import json
import os
import subprocess
import sys

import external_targets
import validation_slots


@dataclass(frozen=True)
class ValidatedBatch:
    results: list[external_targets.TargetResult]
    error: str | None = None
    cancelled: bool = False
    arguments: tuple[str, ...] = ()


class ProcessBatchValidator:
    """One active batch, nonblocking IPC, and cancellation on the main loop."""

    MAX_FRAME = 65536

    def __init__(self, glib, *, max_waiting=32):
        self.glib = glib
        self.max_waiting = max_waiting
        self.queue = deque()
        self.active = None
        self.stopping = False
        self.children = set()

    def pending_count(self):
        return len(self.queue) + (self.active is not None)

    def submit(self, arguments, cwd, callback):
        if not isinstance(arguments, list) or not all(isinstance(x, str) for x in arguments):
            raise TypeError("引数が不正です")
        if not isinstance(cwd, Path) or not cwd.is_absolute() or not callable(callback):
            raise ValueError("受付情報が不正です")
        if self.stopping or self.pending_count() >= self.max_waiting + 1:
            return False
        self.queue.append({"arguments": tuple(arguments), "cwd": str(cwd), "callback": callback,
                           "results": [], "sources": set(), "buffer": b"", "done": False})
        self.glib.idle_add(self._start_next)
        return True

    def _start_next(self):
        if self.stopping or self.active is not None or not self.queue:
            return False
        job = self.active = self.queue.popleft()
        fd = None
        try:
            frames = [{"type": "begin", "count": len(job["arguments"]), "cwd": job["cwd"]}]
            frames.extend({"type": "target", "index": i, "value": value}
                          for i, value in enumerate(job["arguments"]))
            encoded = [(json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8") for frame in frames]
            if not job["arguments"] or any(len(frame) > self.MAX_FRAME for frame in encoded):
                raise ValueError("検証要求の大きさが上限を超えています。")
            job["input"] = b"".join(encoded)
            fd = validation_slots.acquire_slot()
            worker = str(Path(__file__).with_name("validation_worker.py"))
            process = subprocess.Popen([sys.executable, "-B", worker], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, pass_fds=(fd,), close_fds=True,
                                       start_new_session=True)
            job["process"] = process
            self.children.add(process)
            self.glib.timeout_add(100, self._reap, process)
            os.set_blocking(process.stdin.fileno(), False)
            os.set_blocking(process.stdout.fileno(), False)
            self._watch(job, process.stdin.fileno(), self.glib.IO_OUT | self.glib.IO_ERR | self.glib.IO_HUP,
                        self._write)
            self._watch(job, process.stdout.fileno(), self.glib.IO_IN | self.glib.IO_ERR | self.glib.IO_HUP,
                        self._read)
        except (OSError, ValueError, UnicodeError, validation_slots.SlotError) as error:
            self._finish(job, f"要求の検証を開始できません: {error}")
        finally:
            if fd is not None:
                os.close(fd)
        return False

    def _watch(self, job, fd, condition, handler):
        def invoke(_fd, event):
            keep = handler(job, event)
            if not keep:
                job["sources"].discard(source)
            return keep
        source = self.glib.io_add_watch(fd, self.glib.PRIORITY_DEFAULT, condition, invoke)
        job["sources"].add(source)

    def _write(self, job, event):
        try:
            if event & (self.glib.IO_ERR | self.glib.IO_HUP):
                raise OSError("検証子への通信が切断されました")
            written = os.write(job["process"].stdin.fileno(), job["input"][:16384])
            job["input"] = job["input"][written:]
            if not job["input"]:
                job["process"].stdin.close()
                return False
            return True
        except (OSError, ValueError) as error:
            self._finish(job, f"検証子への送信に失敗しました: {error}")
            return False

    def _read(self, job, event):
        try:
            data = os.read(job["process"].stdout.fileno(), 16384)
            job["buffer"] += data
            while b"\n" in job["buffer"]:
                line, job["buffer"] = job["buffer"].split(b"\n", 1)
                if len(line) + 1 > self.MAX_FRAME:
                    raise ValueError("検証結果が上限を超えています")
                self._message(job, json.loads(line))
            if len(job["buffer"]) >= self.MAX_FRAME:
                raise ValueError("検証結果が上限を超えています")
            if not data:
                if job["buffer"] or not job["done"]:
                    raise ValueError("検証結果が途中で終了しました")
                job["eof"] = True
                self._complete_when_exited(job)
                return False
            return True
        except (OSError, ValueError, TypeError, KeyError, UnicodeError) as error:
            self._finish(job, f"検証結果を受信できません: {error}")
            return False

    def _message(self, job, message):
        if not isinstance(message, dict) or job["done"]:
            raise ValueError("検証結果の形式が不正です")
        if message.get("type") == "done":
            if len(job["results"]) != len(job["arguments"]):
                raise ValueError("検証結果が不足しています")
            job["done"] = True
            return
        index = len(job["results"])
        if (message.get("type") != "result" or type(message.get("index")) is not int
                or message["index"] != index or index >= len(job["arguments"])
                or message.get("argument") != job["arguments"][index]):
            raise ValueError("検証結果の順序が不正です")
        path, error = message.get("path"), message.get("error")
        if not ((isinstance(path, str) and os.path.isabs(path) and error is None)
                or (path is None and isinstance(error, str) and error)):
            raise ValueError("検証結果の内容が不正です")
        job["results"].append(external_targets.TargetResult(message["argument"], path, error))

    def _complete_when_exited(self, job):
        if self.active is not job:
            return False
        status = job["process"].poll()
        if status is None:
            self.glib.timeout_add(100, self._complete_when_exited, job)
        else:
            self._finish(job, None if status == 0 else "検証子が異常終了しました。")
        return False

    def _reap(self, process):
        if process.poll() is None:
            return True
        self.children.discard(process)
        return False

    def _finish(self, job, error=None, cancelled=False):
        if self.active is not job:
            return
        self.active = None
        self._close(job, terminate=bool(error) or cancelled)
        result = ValidatedBatch(job["results"][:], error, cancelled, job["arguments"])
        try:
            job["callback"](result)
        finally:
            if not self.stopping:
                self.glib.idle_add(self._start_next)

    def _close(self, job, terminate):
        for source in job["sources"].copy():
            self.glib.source_remove(source)
        job["sources"].clear()
        process = job.get("process")
        if process:
            for stream in (process.stdin, process.stdout):
                if stream and not stream.closed:
                    stream.close()
            if terminate and process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    def cancel_all(self):
        self.stopping = True
        queued = list(self.queue)
        self.queue.clear()
        if self.active is not None:
            self._finish(self.active, "ユーザー操作により要求の受付が中止されました。", True)
        for job in queued:
            job["callback"](ValidatedBatch([], "ユーザー操作により要求の受付が中止されました。",
                                           True, job["arguments"]))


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
