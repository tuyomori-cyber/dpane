#!/usr/bin/python3
"""Exercise pre-acceptance cancellation and cleanup of blocked workers.

All paths are in a private TemporaryDirectory. The FIFO read models a
blocking filesystem syscall; it does not reproduce a blocked directory stat
on a network filesystem. No user files or Dpane GUI are accessed.
"""
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from external_requests import ExternalRequests  # noqa: E402


def line(stream, timeout=3):
    readable, _, _ = select.select([stream], [], [], timeout)
    if not readable:
        raise TimeoutError("child did not report readiness")
    return stream.readline().strip()


def staged_batch_test(timeout):
    queue = ExternalRequests(capacity=2, concurrency=1)
    first_staged = threading.Event()
    release = threading.Event()
    late_done = threading.Event()
    state_lock = threading.Lock()
    state = {"cancelled": False, "staged": [], "committed": []}

    def validate():
        with state_lock:
            state["staged"].append("/first")
        first_staged.set()
        if not release.wait(3):
            raise TimeoutError("test worker was not released")
        with state_lock:
            state["staged"].extend(["/second", "/third"])
            if not state["cancelled"]:
                state["committed"] = queue.accept_batch(state["staged"], "test")
        late_done.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(validate)
        assert first_staged.wait(2)
        started = time.monotonic()
        assert not late_done.wait(timeout)
        waited = time.monotonic() - started
        with state_lock:
            state["cancelled"] = True
            staged = list(state["staged"])
            accepted_before = queue.pending_count()
        elapsed = time.monotonic() - started
        cancelled_future = future.cancel()
        assert staged == ["/first"] and accepted_before == 0 and not cancelled_future
        release.set()
        future.result(timeout=3)
        assert late_done.is_set() and queue.pending_count() == 0 and not state["committed"]
    print(f"cancelled pre-acceptance batch after {waited:.3f}s "
          f"(configured {timeout:.1f}s): staged {len(staged)}, accepted 0; "
          f"late result ignored; running future cancel={cancelled_future}; total {elapsed:.3f}s", flush=True)

    # A separately completed batch uses the existing manager's atomic batch
    # registration and its documented first-items-only capacity behavior.
    accepted = queue.accept_batch(["/first", "/second", "/third"], "test")
    assert [entry.path if entry else None for entry in accepted] == ["/first", "/second", None]
    assert queue.pending_count() == 2
    print("completed batch with capacity 2: accepted first two, rejected third; "
          "both accepted entries remain after partial response", flush=True)


def partial_cancel_test():
    """Prototype snapshots and serialize cancellation with batch acceptance."""
    requests = ExternalRequests(capacity=3, concurrency=1)
    gate = threading.Lock()
    ready = threading.Event()
    release = threading.Event()
    state = {"phase": "validating", "results": [], "responses": []}
    targets = ["/missing", "/valid", "/slow"]

    def worker():
        with gate:
            state["results"].extend([("/missing", "rejected"), ("/valid", "validated")])
        ready.set()
        if not release.wait(3):
            raise TimeoutError("test worker was not released")
        with gate:
            if state["phase"] != "validating":
                return
            state["results"].append(("/slow", "validated"))
            accepted = requests.accept_batch(["/valid", "/slow"], "test")
            state["phase"] = "committed"
            state["responses"].append(("completed", accepted))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        assert ready.wait(2)
        with gate:
            assert state["phase"] == "validating"
            state["phase"] = "cancelled"
            snapshot = list(state["results"])
            state["responses"].append(("cancelled", snapshot))
        release.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert state["responses"] == [("cancelled", [("/missing", "rejected"), ("/valid", "validated")])]
        assert requests.pending_count() == 0
        print("partial cancellation prototype: known rejection retained; validated target is not accepted; "
              f"unvalidated targets {targets[len(snapshot):]}; late result ignored", flush=True)
    finally:
        release.set()
        thread.join(timeout=3)

    # The other ordering is already committed and must not be described as
    # cancelled or accepted for a second time.
    state = {"phase": "validating", "responses": []}
    with gate:
        accepted = requests.accept_batch(["/valid", "/slow"], "test")
        state["phase"] = "committed"
        state["responses"].append(("completed", accepted))
    with gate:
        if state["phase"] == "validating":
            state["phase"] = "cancelled"
            state["responses"].append(("cancelled", []))
    assert state["responses"] == [("completed", accepted)]
    assert all(accepted) and requests.pending_count() == 2
    print("commit-first prototype: committed batch retained; cancellation sends no second response", flush=True)


def blocked_thread_child(fifo):
    pool = ThreadPoolExecutor(max_workers=1)
    entered = threading.Event()
    def worker():
        entered.set()
        with open(fifo, "rb", buffering=0) as stream:
            stream.read(1)
    future = pool.submit(worker)
    entered.wait()
    # The parent waits for this marker before checking process lifetime.
    cancelled = future.cancel()
    pool.shutdown(wait=False)
    print(f"MAIN_RETURNED cancel={cancelled}", flush=True)


def blocked_process_child(fifo):
    print("READY", flush=True)
    with open(fifo, "rb", buffering=0) as stream:
        stream.read(1)


def worker_cleanup_test(root):
    fifo = root / "blocked-io"
    os.mkfifo(fifo)
    command = [sys.executable, os.path.abspath(__file__)]
    child = subprocess.Popen(command + ["thread", str(fifo)], stdout=subprocess.PIPE, text=True, bufsize=1)
    writer = None
    try:
        assert line(child.stdout) == "MAIN_RETURNED cancel=False"
        try:
            child.wait(timeout=0.3)
            raise AssertionError("thread-pool process unexpectedly exited")
        except subprocess.TimeoutExpired:
            pass
        # An explicit writer releases the isolated FIFO reader; do not touch
        # any file or process outside the test's private temporary directory.
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.write(writer, b"x")
        os.close(writer)
        writer = None
        assert child.wait(timeout=3) == 0
        print("blocked thread: shutdown(wait=False) returned but process waited; "
              "after FIFO release process exited", flush=True)
    finally:
        if writer is not None:
            os.close(writer)
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=3)

    child = subprocess.Popen(command + ["process", str(fifo)], stdout=subprocess.PIPE, text=True, bufsize=1)
    try:
        assert line(child.stdout) == "READY"
        time.sleep(0.1)
        assert child.poll() is None
        child.terminate()
        code = child.wait(timeout=3)
        assert code < 0
        print(f"blocked FIFO subprocess: terminated and reaped (status {code})", flush=True)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "thread":
        blocked_thread_child(sys.argv[2])
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "process":
        blocked_process_child(sys.argv[2])
        return 0
    for timeout in (0.1, 0.3):
        staged_batch_test(timeout)
    partial_cancel_test()
    with tempfile.TemporaryDirectory(prefix="dpane-blocked-test-") as temporary:
        worker_cleanup_test(Path(temporary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
