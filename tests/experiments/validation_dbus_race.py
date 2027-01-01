#!/usr/bin/python3
"""Exercise current process validation through the actual D-Bus CLI.

Uses controlled children for ordering and IPC fault scenarios. Run each
scenario separately; it starts a private Broadway display:

    dbus-run-session -- /usr/bin/python3 tests/experiments/validation_dbus_race.py --scenario cancel_first

The client_disconnect case kills the CLI just before the cancellation
response, not during D-Bus transmission. Fault modes also test lock failures.
Set DPANE_TEST_BACKEND=x11 and DISPLAY to use an already isolated X11 server.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
FAULT_MODES = ("ipc_partial", "ipc_oversize", "worker_exit", "slot_symlink", "slot_permissions",
               "slot_missing_race", "slot_replace_race", "spawn_failure")
HANDOFF_MODES = ("parent_before_spawn", "parent_during_handoff")
MODES = ("cancel_first", "complete_first", "race_completion_cancel", "client_disconnect", "partial_reply_disconnect", "late_result", "disconnect_flush", "disconnect_flush_timeout",
         "fifo_wait", *FAULT_MODES, *HANDOFF_MODES)


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def wait_for(predicate, message, processes=(), timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        if any(p.poll() is not None for p in processes):
            raise RuntimeError(f"{message}: process exited")
        time.sleep(0.02)
    raise RuntimeError(f"{message}: timeout")


def worker(base, mode):
    if mode == "parent_during_handoff":
        (base / "worker-pid").write_text(str(os.getpid()), encoding="utf-8")
        wait_for(lambda: (base / "release").exists(), "handoff release")
        return
    begin = json.loads(sys.stdin.readline())
    assert begin["count"] == 1
    target = json.loads(sys.stdin.readline())
    if mode == "ipc_partial":
        sys.stdout.write('{"type":')
        sys.stdout.flush()
        (base / "worker-ready").touch()
        wait_for(lambda: (base / "release").exists(), "worker release")
        return
    if mode == "ipc_oversize":
        sys.stdout.buffer.write(b"x" * 65536)
        sys.stdout.buffer.flush()
        return
    if mode == "worker_exit":
        os._exit(9)
    if mode == "late_result":
        (base / "worker-ready").touch()
        wait_for(lambda: (base / "release").exists(), "late result release")
    print(json.dumps({"type": "result", "index": 0, "argument": target["value"],
                      "path": target["value"], "error": None}), flush=True)
    print(json.dumps({"type": "done"}), flush=True)
    if mode == "late_result":
        return
    (base / "worker-ready").touch()
    wait_for(lambda: (base / "release").exists(), "worker release")


def server(base, mode):
    sys.path.insert(0, str(ROOT / "src"))
    import app
    import external_batch_validation
    import validation_slots
    from gi.repository import Gio, GLib

    program = app.DirGroupApplication(empty_start=True)
    validator = program.batch_validator
    original_close = validator._close
    if mode == "late_result":
        original_message = validator._message

        def defer_close(job, terminate):
            # Deliberately preserve this test child's pipe and process after
            # cancellation to inject a successful late result.
            if not terminate:
                original_close(job, terminate)

        def observe_message(job, message):
            original_message(job, message)
            if message.get("type") == "done" and validator.active is not job:
                (base / "late-result-received").touch()

        validator._close = defer_close
        validator._message = observe_message
    original_start = validator._start_next
    original_popen = subprocess.Popen
    starts = [0]
    if mode in ("slot_missing_race", "slot_replace_race"):
        original_acquire = validation_slots.acquire_slot
        original_stat = os.stat
        injected = [False]

        def acquire_with_race():
            def raced_stat(path, *args, **kwargs):
                if not injected[0] and path == "slot-0.lock" and kwargs.get("dir_fd") is not None:
                    injected[0] = True
                    os.unlink(path, dir_fd=kwargs["dir_fd"])
                    if mode == "slot_replace_race":
                        os.symlink("nonexistent", path, dir_fd=kwargs["dir_fd"])
                return original_stat(path, *args, **kwargs)
            os.stat = raced_stat
            try:
                return original_acquire()
            finally:
                os.stat = original_stat

        validation_slots.acquire_slot = acquire_with_race

    def start():
        def spawn(_args, **kwargs):
            starts[0] += 1
            if mode == "spawn_failure" and starts[0] == 1:
                raise OSError("injected worker startup failure")
            if mode == "parent_before_spawn":
                (base / "parent-fd").write_text(str(kwargs["pass_fds"][0]), encoding="utf-8")
                (base / "handoff-ready").touch()
                wait_for(lambda: (base / "release").exists(), "before-spawn release")
            if mode == "parent_during_handoff":
                process = original_popen([sys.executable, __file__, "--worker", str(base), mode], **kwargs)
                (base / "parent-fd").write_text(str(kwargs["pass_fds"][0]), encoding="utf-8")
                (base / "handoff-ready").touch()
                wait_for(lambda: (base / "release").exists(), "handoff release")
                return process
            if (mode in ("slot_symlink", "slot_permissions", "slot_missing_race", "slot_replace_race")
                    or (mode in (*FAULT_MODES, "fifo_wait") and starts[0] > 1)):
                return original_popen(_args, **kwargs)
            return original_popen([sys.executable, __file__, "--worker", str(base), mode], **kwargs)
        external_batch_validation.subprocess.Popen = spawn
        try:
            return original_start()
        finally:
            external_batch_validation.subprocess.Popen = original_popen

    validator._start_next = start
    finished = []
    original_finish = program.finish_external_batch

    def finish(reply, batch):
        original_finish(reply, batch)
        record = {"cancelled": batch.cancelled, "status": reply.status}
        if mode == "fifo_wait":
            record["arguments"] = list(batch.arguments)
        finished.append(record)
        write_json(base / "finished", finished)

    program.finish_external_batch = finish
    program.hold()
    state = {"shutdown": False, "aborted": False, "job": None, "flooded": False}

    def tick():
        if (base / "inspect").exists():
            if mode == "complete_first":
                validator.cancel_all()
                validator._finish(state["job"])
            if mode == "late_result":
                if validator.children:
                    return True
                validator._complete_when_exited(state["job"])
                validator._finish(state["job"])
                original_close(state["job"], False)
            result = {"finished": finished, "next_sequence": program.external_requests._next_sequence,
                      "pending_batches": validator.pending_count()}
            write_json(base / "result", result)
            program.quit()
            return False
        window = program.props.active_window
        if not window:
            if mode in ("disconnect_flush", "disconnect_flush_timeout") and state["aborted"]:
                (base / "window-closed").touch(exist_ok=True)
            return True
        if window.external_ui_ready:
            (base / "ready").touch(exist_ok=True)
        if validator.active and validator.active["done"]:
            state["job"] = validator.active
            (base / "done-received").touch(exist_ok=True)
        if mode == "late_result" and validator.active and (base / "worker-ready").exists():
            state["job"] = validator.active
            (base / "late-worker-waiting").touch(exist_ok=True)
        if mode == "ipc_partial" and validator.active and validator.active["buffer"]:
            (base / "partial-received").touch(exist_ok=True)
        if mode == "fifo_wait" and validator.active and validator.active["done"] and len(validator.queue) == 1:
            info = {"pending": validator.pending_count(), "accepted_next": program.external_requests._next_sequence,
                    "active": list(validator.active["arguments"]),
                    "queued": list(validator.queue[0]["arguments"])}
            write_json(base / "fifo-held", info)
        if (base / "shutdown").exists() and not state["shutdown"]:
            state["shutdown"] = True
            window.on_window_delete(window, None)
            (base / "waiting").touch()
        if mode in ("disconnect_flush", "disconnect_flush_timeout") and (base / "flood").exists() and not state["flooded"]:
            state["flooded"] = True
            connection = program.get_dbus_connection()
            for _ in range(256):
                message = Gio.DBusMessage.new_signal("/local/dirgroup/test", "local.dirgroup.test", "Filler")
                message.set_body(GLib.Variant("(s)", ("x" * 32768,)))
                connection.send_message(message, Gio.DBusSendMessageFlags.NONE)
            (base / "flooded").touch()
        if (base / "abort").exists() and window.shutdown_dialog and not state["aborted"]:
            state["aborted"] = True
            job = validator.active
            if mode == "client_disconnect":
                os.kill(int((base / "client-pid").read_text()), signal.SIGKILL)
            window.run_modal_dialog = lambda _dialog: app.Gtk.ResponseType.YES
            if mode in ("disconnect_flush", "disconnect_flush_timeout"):
                real_connection = program.get_dbus_connection()
                original_get_connection = program.get_dbus_connection

                class FlushObserver:
                    def flush(self, cancellable, callback, data):
                        def completed(connection, result, user_data):
                            (base / "flush-completed").touch()
                            callback(connection, result, user_data)
                        real_connection.flush(cancellable, completed, data)
                        (base / "flush-started").touch()

                program.get_dbus_connection = lambda: FlushObserver()
                try:
                    window.on_shutdown_response(window.shutdown_dialog, app.Gtk.ResponseType.CLOSE)
                finally:
                    program.get_dbus_connection = original_get_connection
            else:
                window.on_shutdown_response(window.shutdown_dialog, app.Gtk.ResponseType.CLOSE)
            # Deliver stale completion callbacks explicitly after cancellation.
            if job is not None:
                validator._complete_when_exited(job)
                validator._finish(job)
            (base / "aborted").touch()
        return True

    GLib.timeout_add(20, tick)
    return program.run(["dpane-validation-dbus-test"])


def scenario(mode):
    with tempfile.TemporaryDirectory(prefix="dpane-dbus-race-") as name:
        base = Path(name)
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env = os.environ.copy()
        backend = os.environ.get("DPANE_TEST_BACKEND", "broadway")
        if backend not in ("x11", "broadway"):
            raise ValueError("unknown test backend")
        env.update(XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(base / "config"),
                   XDG_STATE_HOME=str(base / "state"), GDK_BACKEND=backend)
        if mode in ("slot_symlink", "slot_permissions"):
            slots = runtime / "dpane-validation-slots"
            slots.mkdir(mode=0o700)
            if mode == "slot_symlink":
                (slots / "slot-0.lock").symlink_to("nonexistent")
            else:
                (slots / "slot-0.lock").touch(mode=0o644)
                (slots / "slot-0.lock").chmod(0o644)
        display = None
        gui = None
        client = None
        later = None
        proxy = None
        bus_pid = None
        bus_paused = False
        bus_guard = None
        try:
            if backend == "broadway":
                env["BROADWAY_DISPLAY"] = ":82"
                command = ["broadwayd", "-a", "127.0.0.1", ":82"]
                if os.environ.get("DPANE_TEST_BROADWAY_GDB") == "1":
                    command = ["gdb", "-batch", "-ex", "set pagination off", "-ex", "run",
                               "-ex", "thread apply all bt full", "--args", *command]
                display = subprocess.Popen(command, env=env, start_new_session=True)
                time.sleep(0.8)
                if display.poll() is not None:
                    raise RuntimeError("Broadway exited before GUI startup")
            elif not env.get("DISPLAY"):
                raise RuntimeError("isolated X11 DISPLAY is required")
            gui = subprocess.Popen([sys.executable, __file__, "--server", str(base), mode], env=env)
            print(f"EVENT backend={backend} gui_pid={gui.pid} display_pid={display.pid if display else 'external'}", flush=True)
            wait_for(lambda: (base / "ready").exists(), "GUI ready", (gui,))
            first_target = base / "first" if mode == "fifo_wait" else base
            second_target = base / "second"
            if mode == "fifo_wait":
                first_target.mkdir()
                second_target.mkdir()
            client_env = env.copy()
            client_command = [sys.executable, str(ROOT / "dpane"), str(first_target)]
            if mode == "partial_reply_disconnect":
                proxy = subprocess.Popen([sys.executable, str(ROOT / "tests/experiments/dbus_partial_proxy.py"),
                                          str(base), env["DBUS_SESSION_BUS_ADDRESS"]], env=env)
                wait_for(lambda: (base / "proxy-ready").exists(), "proxy ready", (gui, proxy))
                client_env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={base / 'proxy.sock'}"
                client_command = ["strace", "-f", "-xx", "-s", "256", "-e", "trace=read,recvmsg,recvfrom",
                                  "-o", str(base / "client.trace"), *client_command]
            client = subprocess.Popen(client_command, env=client_env, start_new_session=mode == "partial_reply_disconnect",
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            (base / "client-pid").write_text(str(client.pid), encoding="utf-8")
            if mode == "partial_reply_disconnect":
                wait_for(lambda: (base / "done-received").exists(), "validation pending", (gui, client, proxy))
                (base / "release").touch()
                _, err = client.communicate(timeout=15)
                proxy.wait(timeout=5)
                if proxy.returncode != 0 or client.returncode != 3 or "要求送信後" not in err or "重複" not in err:
                    raise RuntimeError(f"partial reply outcome: proxy={proxy.returncode}, CLI={client.returncode}, {err}")
                prefix = bytes.fromhex((base / "partial-prefix").read_text(encoding="ascii"))
                size = int((base / "partial-size").read_text(encoding="ascii"))
                trace = (base / "client.trace").read_text(encoding="utf-8", errors="replace")
                escaped = "".join(f"\\x{byte:02x}" for byte in prefix)
                if len(prefix) != 16 or size <= len(prefix) or escaped not in trace:
                    raise RuntimeError(f"partial reply was not observed in a CLI read: {len(prefix)}/{size}")
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "partial reply inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                expected = {"finished": [{"cancelled": False, "status": 0}],
                            "next_sequence": 2, "pending_batches": 0}
                if result != expected:
                    raise RuntimeError(f"partial reply acceptance state: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"OK partial_reply_disconnect: CLI read {len(prefix)}/{size} reply bytes, "
                      f"returned 3 without resend; state={result}", flush=True)
                return
            if mode == "late_result":
                wait_for(lambda: (base / "late-worker-waiting").exists(), "late worker ready", (gui, client))
                (base / "shutdown").touch()
                wait_for(lambda: (base / "waiting").exists(), "shutdown wait", (gui, client))
                (base / "abort").touch()
                wait_for(lambda: (base / "aborted").exists(), "cancel before late result", (gui,))
                _, err = client.communicate(timeout=10)
                if client.returncode != 3 or "受理されていません" not in err:
                    raise RuntimeError(f"late-result cancel response: {client.returncode} {err}")
                (base / "release").touch()
                wait_for(lambda: (base / "late-result-received").exists(), "successful late result", (gui,))
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "late result inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                if result != {"finished": [{"cancelled": True, "status": 3}],
                              "next_sequence": 1, "pending_batches": 0}:
                    raise RuntimeError(f"late result accepted or answered twice: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"OK late_result: successful child result and done received after cancel; state={result}", flush=True)
                return
            if mode in ("disconnect_flush", "disconnect_flush_timeout"):
                # D-Bus is private to this test. Stop its daemon before the
                # reply is enqueued and saturate the GUI's outgoing stream.
                from gi.repository import Gio, GLib
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
                reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                      "org.freedesktop.DBus", "GetConnectionUnixProcessID",
                                      GLib.Variant("(s)", ("org.freedesktop.DBus",)),
                                      GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 1000, None)
                bus_pid = reply.unpack()[0]
                if b"dbus-daemon" not in Path(f"/proc/{bus_pid}/cmdline").read_bytes():
                    raise RuntimeError("private D-Bus daemon identity mismatch")
                bus_status = Path(f"/proc/{bus_pid}/status").read_text(encoding="utf-8")
                if f"PPid:\t{os.getppid()}\n" not in bus_status:
                    raise RuntimeError("refusing to stop a bus not owned by this dbus-run-session")
                wait_for(lambda: (base / "done-received").exists(), "validation pending", (gui, client))
                (base / "shutdown").touch()
                wait_for(lambda: (base / "waiting").exists(), "shutdown wait", (gui, client))
                start_time = Path(f"/proc/{bus_pid}/stat").read_text().split()[21]
                guard_code = ("import os,signal,sys,time; time.sleep(8); p=int(sys.argv[1]); "
                              "s=open('/proc/%d/stat' % p).read().split()[21]; "
                              "s == sys.argv[2] and os.kill(p,signal.SIGCONT)")
                bus_guard = subprocess.Popen([sys.executable, "-c", guard_code, str(bus_pid), start_time],
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, start_new_session=True)
                os.kill(bus_pid, signal.SIGSTOP)
                bus_paused = True
                (base / "flood").touch()
                wait_for(lambda: (base / "flooded").exists(), "D-Bus outbound saturation", (gui, client))
                (base / "abort").touch()
                wait_for(lambda: (base / "flush-started").exists(), "pending async response flush", (gui, client))
                time.sleep(0.2)
                state_text = Path(f"/proc/{bus_pid}/status").read_text(encoding="utf-8")
                if ("State:\tT" not in state_text or (base / "flush-completed").exists()
                        or client.poll() is not None):
                    raise RuntimeError("flush did not remain pending while bus was stopped")
                client.kill()
                client.wait(timeout=5)
                disconnect_time = time.monotonic()
                if mode == "disconnect_flush_timeout":
                    wait_for(lambda: (base / "window-closed").exists(), "shutdown while bus remains stopped",
                             (gui,), timeout=3)
                    if (base / "flush-completed").exists():
                        raise RuntimeError("flush completed despite stopped bus")
                os.kill(bus_pid, signal.SIGCONT)
                bus_paused = False
                wait_for(lambda: (base / "window-closed").exists(), "finite shutdown after disconnected client",
                         (gui,), timeout=3)
                close_time = time.monotonic() - disconnect_time
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "disconnect inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                if result != {"finished": [{"cancelled": True, "status": 3}],
                              "next_sequence": 1, "pending_batches": 0}:
                    raise RuntimeError(f"disconnect state is invalid: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0 or client.returncode != -signal.SIGKILL:
                    raise RuntimeError(f"disconnect exits: GUI={gui.returncode}, CLI={client.returncode}")
                print(f"OK {mode}: client killed while flush pending; "
                      f"callback={(base / 'flush-completed').exists()}; close_after_disconnect={close_time:.3f}s; "
                      f"state={result}", flush=True)
                return
            if mode == "fifo_wait":
                wait_for(lambda: (base / "done-received").exists(), "first batch blocked", (gui, client))
                later = subprocess.Popen([sys.executable, str(ROOT / "dpane"), str(second_target)], env=env,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                wait_for(lambda: (base / "fifo-held").exists(), "second batch queued", (gui, client, later))
                held = json.loads((base / "fifo-held").read_text(encoding="utf-8"))
                expected_held = {"pending": 2, "accepted_next": 1, "active": [str(first_target)],
                                 "queued": [str(second_target)]}
                if held != expected_held or client.poll() is not None or later.poll() is not None:
                    raise RuntimeError(f"FIFO waiting state is invalid: {held}")
                (base / "release").touch()
                _, err_first = client.communicate(timeout=15)
                _, err_later = later.communicate(timeout=15)
                if client.returncode != 0 or later.returncode != 0:
                    raise RuntimeError(f"FIFO responses: {client.returncode} {err_first}; {later.returncode} {err_later}")
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "FIFO inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                expected = {"finished": [{"cancelled": False, "status": 0, "arguments": [str(first_target)]},
                                         {"cancelled": False, "status": 0, "arguments": [str(second_target)]}],
                            "next_sequence": 3, "pending_batches": 0}
                if result != expected:
                    raise RuntimeError(f"FIFO acceptance state is invalid: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"EVENT waiting={held} accepted={result} cli_exits=0,0 gui_exit={gui.returncode}", flush=True)
                print("OK fifo_wait: later batch waited and both were accepted in receive order", flush=True)
                return
            if mode in HANDOFF_MODES:
                import fcntl
                slot_path = runtime / "dpane-validation-slots" / "slot-0.lock"
                wait_for(lambda: (base / "handoff-ready").exists(), "parent handoff", (gui, client))
                parent_fd = int((base / "parent-fd").read_text(encoding="utf-8"))
                lock_stat = slot_path.stat()
                fd_stat = os.stat(f"/proc/{gui.pid}/fd/{parent_fd}")
                if (lock_stat.st_dev, lock_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
                    raise RuntimeError("parent does not hold the expected lock descriptor")
                if mode == "parent_during_handoff":
                    wait_for(lambda: (base / "worker-pid").exists(), "handoff worker", (gui, client))
                    worker_pid = int((base / "worker-pid").read_text(encoding="utf-8"))
                    child_fd = os.stat(f"/proc/{worker_pid}/fd/{parent_fd}")
                    if (lock_stat.st_dev, lock_stat.st_ino) != (child_fd.st_dev, child_fd.st_ino):
                        raise RuntimeError("worker did not inherit the lock descriptor")
                def locked():
                    fd = os.open(slot_path, os.O_RDWR)
                    try:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            return False
                        except BlockingIOError:
                            return True
                    finally:
                        os.close(fd)
                if not locked():
                    raise RuntimeError("parent slot is not locked")
                gui.kill()
                gui.wait(timeout=5)
                _, err = client.communicate(timeout=10)
                if client.returncode != 3 or "要求送信後" not in err or "重複" not in err:
                    raise RuntimeError(f"parent crash reply: {client.returncode} {err}")
                if mode == "parent_before_spawn":
                    if locked() or (base / "worker-pid").exists():
                        raise RuntimeError("slot not released after pre-spawn parent death")
                else:
                    if not locked():
                        raise RuntimeError("worker failed to retain the lock after parent death")
                    (base / "release").touch()
                    wait_for(lambda: not locked(), "worker lock release")
                print(f"EVENT parent_exit={gui.returncode} client_exit={client.returncode} stderr={err!r}", flush=True)
                print(f"OK {mode}: lock lifetime verified across actual GUI death", flush=True)
                return
            if mode in FAULT_MODES and mode != "ipc_partial":
                _, err = client.communicate(timeout=15)
                expected_error = {"ipc_oversize": "上限", "worker_exit": "検証結果",
                                  "slot_symlink": "検証を開始", "slot_permissions": "ファイルが不正",
                                  "slot_missing_race": "検証を開始", "slot_replace_race": "ファイルが不正",
                                  "spawn_failure": "injected worker startup failure"}[mode]
                if client.returncode != 1 or expected_error not in err or "受理されていません" not in err:
                    raise RuntimeError(f"fault reply: {client.returncode} {err}")
                print(f"EVENT fault_exit={client.returncode} stderr={err!r}", flush=True)
                if mode in ("slot_symlink", "slot_permissions"):
                    (slots / "slot-0.lock").unlink()
                if mode == "slot_replace_race":
                    (runtime / "dpane-validation-slots" / "slot-0.lock").unlink()
                after = subprocess.run([sys.executable, str(ROOT / "dpane"), str(base)], env=env,
                                       capture_output=True, text=True, timeout=15)
                if after.returncode != 0:
                    raise RuntimeError(f"follow-up reply: {after.returncode} {after.stderr}")
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                expected = {"finished": [{"cancelled": False, "status": 1},
                                         {"cancelled": False, "status": 0}],
                            "next_sequence": 2, "pending_batches": 0}
                if result != expected:
                    raise RuntimeError(f"unexpected fault state: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"EVENT gui_exit={gui.returncode} client_exit={client.returncode}", flush=True)
                print(f"OK {mode}: fault rejected and follow-up accepted", flush=True)
                return
            if mode == "ipc_partial":
                wait_for(lambda: (base / "partial-received").exists(), "partial IPC", (gui, client))
                (base / "shutdown").touch()
                wait_for(lambda: (base / "waiting").exists(), "shutdown wait", (gui, client))
                (base / "abort").touch()
                wait_for(lambda: (base / "aborted").exists(), "cancel partial IPC", (gui,))
                _, err = client.communicate(timeout=10)
                if client.returncode != 3 or "受理されていません" not in err:
                    raise RuntimeError(f"partial IPC cancellation: {client.returncode} {err}")
                print(f"EVENT partial_exit={client.returncode} stderr={err!r}", flush=True)
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                if result != {"finished": [{"cancelled": True, "status": 3}],
                              "next_sequence": 1, "pending_batches": 0}:
                    raise RuntimeError(f"unexpected partial IPC state: {result}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"EVENT gui_exit={gui.returncode} client_exit={client.returncode}", flush=True)
                print("OK ipc_partial: GUI remained responsive and cancelled unfinished batch", flush=True)
                return
            wait_for(lambda: (base / "done-received").exists(), "validation result", (gui, client))
            (base / "shutdown").touch()
            wait_for(lambda: (base / "waiting").exists(), "shutdown wait", (gui, client))
            if mode == "race_completion_cancel":
                # Release the child and offer cancellation without waiting for
                # either event to win. The GLib owner loop resolves the race.
                (base / "release").touch()
                (base / "abort").touch()
                _, err = client.communicate(timeout=10)
                if client.returncode not in (0, 3):
                    raise RuntimeError(f"race reply: {client.returncode} {err}")
                if client.returncode == 3 and "受理されていません" not in err:
                    raise RuntimeError(f"race cancellation reply: {err}")
                (base / "inspect").touch()
                wait_for(lambda: (base / "result").exists(), "race inspection", (gui,))
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                cancelled = client.returncode == 3
                expected = {"finished": [{"cancelled": cancelled, "status": client.returncode}],
                            "next_sequence": 1 if cancelled else 2, "pending_batches": 0}
                if result != expected:
                    raise RuntimeError(f"race state: {result}, expected {expected}")
                gui.wait(timeout=10)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
                print(f"OK race_completion_cancel: client={client.returncode} state={result}", flush=True)
                return
            if mode == "complete_first":
                (base / "release").touch()
                _, err = client.communicate(timeout=10)
                if client.returncode != 0:
                    raise RuntimeError(f"completion reply: {client.returncode} {err}")
                wait_for(lambda: (base / "finished").exists(), "acceptance", (gui,))
                # The acceptance may finish the shutdown before cancellation is offered.
                (base / "inspect").touch()
            else:
                (base / "abort").touch()
                wait_for(lambda: (base / "aborted").exists(), "cancel", (gui,))
                _, err = client.communicate(timeout=10)
                if mode == "cancel_first" and (client.returncode != 3 or "受理されていません" not in err):
                    raise RuntimeError(f"cancel reply: {client.returncode} {err}")
                if mode == "client_disconnect" and client.returncode != -signal.SIGKILL:
                    raise RuntimeError(f"client did not disconnect: {client.returncode}")
                (base / "release").touch()
                (base / "inspect").touch()
            wait_for(lambda: (base / "result").exists(), "inspection", (gui,))
            result = json.loads((base / "result").read_text(encoding="utf-8"))
            expected = {"finished": [{"cancelled": mode != "complete_first",
                                      "status": 0 if mode == "complete_first" else 3}],
                        "next_sequence": 2 if mode == "complete_first" else 1,
                        "pending_batches": 0}
            if result != expected:
                raise RuntimeError(f"unexpected state: {result}, expected {expected}")
            gui.wait(timeout=10)
            print(f"EVENT gui_exit={gui.returncode} client_exit={client.returncode}", flush=True)
            if gui.returncode != 0:
                raise RuntimeError(f"GUI exited abnormally: {gui.returncode}")
            if display:
                time.sleep(0.3)
                if display.poll() is not None:
                    raise RuntimeError(f"Broadway exited unexpectedly: {display.returncode}")
            print(f"OK {mode}: {result}", flush=True)
        finally:
            if bus_paused:
                os.kill(bus_pid, signal.SIGCONT)
            if bus_guard:
                if bus_guard.poll() is None:
                    bus_guard.terminate()
                bus_guard.wait(timeout=5)
            (base / "release").touch()
            for process in (client, later, proxy, gui, display):
                if process and process.poll() is None:
                    if process is display or (process is client and mode == "partial_reply_disconnect"):
                        # Include the debugger or tracer's child process.
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                if process:
                    process.wait(timeout=5)
                    print(f"EVENT cleanup_pid={process.pid} exit={process.returncode}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker" and sys.argv[3] in MODES:
        worker(Path(sys.argv[2]), sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] == "--server" and sys.argv[3] in MODES:
        sys.exit(server(Path(sys.argv[2]), sys.argv[3]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--scenario" and sys.argv[2] in MODES:
        scenario(sys.argv[2])
    else:
        print(f"Use --scenario <{'|'.join(MODES)}> in an isolated D-Bus session.", file=sys.stderr)
        sys.exit(2)
