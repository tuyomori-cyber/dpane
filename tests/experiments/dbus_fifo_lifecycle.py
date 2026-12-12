#!/usr/bin/python3
"""Isolated probes for FIFO, shutdown, launch failure, and terminal closure.

Run in a dedicated D-Bus session with a disposable GTK display. The server
uses simulated validation, not Dpane's implementation or user files.
"""
import errno
import json
import os
import pty
import select
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

APP_ID = "local.dpane.Experiment.FifoLifecycle"
PATH = "/local/dpane/Experiment/FifoLifecycle"
IFACE = APP_ID
XML = """<node><interface name='local.dpane.Experiment.FifoLifecycle'>
<method name='Ready'><arg type='u' direction='out'/></method>
<method name='Submit'><arg type='s' direction='in'/><arg type='u' direction='in'/>
<arg type='s' direction='out'/><arg type='u' direction='out'/></method>
<method name='Stats'><arg type='s' direction='out'/></method>
<method name='BeginShutdown'/><method name='Stop'/>
</interface></node>"""


class Server(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.events = []
        self.sequence = 0
        self.next_commit = 1
        self.pending = {}
        self.stopping = False
        self.pool = ThreadPoolExecutor(max_workers=2)

    def do_startup(self):
        Gtk.Application.do_startup(self)
        node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.get_dbus_connection().register_object(PATH, node.interfaces[0], self.method, None, None)

    def do_activate(self):
        window = self.props.active_window or Gtk.ApplicationWindow(application=self, title="FIFO experiment")
        window.show_all()

    def method(self, _conn, _sender, _path, _interface, method, params, invocation):
        if method == "Ready":
            invocation.return_value(GLib.Variant("(u)", (os.getpid(),)))
        elif method == "Stats":
            invocation.return_value(GLib.Variant("(s)", (json.dumps(self.events),)))
        elif method == "BeginShutdown":
            self.stopping = True
            self.events.append(["shutdown"])
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "Stop":
            invocation.return_value(GLib.Variant("()", ()))
            GLib.idle_add(self.quit)
        elif method == "Submit":
            name, delay_ms = params.unpack()
            if self.stopping:
                self.events.append(["refused", name])
                invocation.return_value(GLib.Variant("(su)", ("stopping", 0)))
                return
            self.sequence += 1
            number = self.sequence
            self.events.append(["received", name, number])
            self.pending[number] = {"name": name, "reply": invocation, "ready": False}
            self.pool.submit(self.validate, number, delay_ms)

    def validate(self, number, delay_ms):
        time.sleep(delay_ms / 1000)
        GLib.idle_add(self.validated, number)

    def validated(self, number):
        item = self.pending[number]
        item["ready"] = True
        self.events.append(["validated", item["name"], number])
        while self.next_commit in self.pending and self.pending[self.next_commit]["ready"]:
            item = self.pending.pop(self.next_commit)
            self.events.append(["committed", item["name"], self.next_commit])
            item["reply"].return_value(GLib.Variant("(su)", ("accepted", self.next_commit)))
            self.next_commit += 1
        return False


def bus():
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def call(method, params=None, result=None, timeout=3000):
    return bus().call_sync(APP_ID, PATH, IFACE, method, params,
                           GLib.VariantType.new(result) if result else None,
                           Gio.DBusCallFlags.NO_AUTO_START, timeout, None)


def submit(name, delay):
    return call("Submit", GLib.Variant("(su)", (name, delay)), "(su)").unpack()


def events():
    return json.loads(call("Stats", result="(s)").unpack()[0])


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except GLib.Error:
            pass
        time.sleep(0.02)
    raise TimeoutError("condition was not met")


def start_server(invalid_display=False):
    env = os.environ.copy()
    if invalid_display:
        env["GDK_BACKEND"] = "dpane-invalid-backend"
    return subprocess.Popen([sys.executable, os.path.abspath(__file__), "server"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True, env=env)


def pty_client():
    """Launch a detached GUI, and report readiness before the terminal closes."""
    start_server()
    try:
        wait_for(lambda: call("Ready", result="(u)").unpack()[0])
    except TimeoutError:
        print("launch failure", flush=True)
        return 3
    print("READY", flush=True)
    return 0


def failure_client():
    process = start_server(invalid_display=True)
    status = process.wait(timeout=5)
    if status == 0:
        return 0
    try:
        call("Ready", result="(u)", timeout=300)
    except GLib.Error:
        print("GUI startup failed; request not sent", flush=True)
        return 3
    return 0


def check_pty():
    child, master = pty.fork()
    if child == 0:
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), "pty-client"])
    output = b""
    status = None
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.1)
            if readable:
                try:
                    output += os.read(master, 4096)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
            pid, status = os.waitpid(child, os.WNOHANG)
            if pid:
                break
        else:
            raise TimeoutError("PTY launcher did not exit")
    finally:
        os.close(master)
    if os.waitstatus_to_exitcode(status) != 0 or b"READY" not in output:
        raise AssertionError(f"PTY launcher failed: {status}, {output!r}")
    gui_pid = call("Ready", result="(u)").unpack()[0]
    result = submit("after-terminal-closed", 0)
    if result[0] != "accepted":
        raise AssertionError(result)
    print(f"PTY closed: GUI {gui_pid} accepted a subsequent request", flush=True)
    call("Stop")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "server":
        return Server().run([sys.argv[0]])
    if len(sys.argv) > 1 and sys.argv[1] == "pty-client":
        return pty_client()
    if len(sys.argv) > 1 and sys.argv[1] == "failure-client":
        return failure_client()

    failed = subprocess.run([sys.executable, os.path.abspath(__file__), "failure-client"],
                            text=True, capture_output=True, timeout=10)
    if failed.returncode != 3 or "request not sent" not in failed.stdout:
        raise AssertionError(f"startup failure incorrectly reported: {failed.returncode}, {failed.stdout}")
    print(f"startup failure: client exit {failed.returncode}, request not sent", flush=True)

    server = start_server()
    try:
        wait_for(lambda: call("Ready", result="(u)").unpack()[0])
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(submit, "slow", 700)
            wait_for(lambda: [e for e in events() if e[:2] == ["received", "slow"]])
            second = executor.submit(submit, "fast", 20)
            def fast_validated():
                snapshot = events()
                return snapshot if any(event[:2] == ["validated", "fast"] for event in snapshot) else None
            snapshot = wait_for(fast_validated)
            if any(e[0] == "committed" for e in snapshot):
                raise AssertionError(f"later validation was committed early: {snapshot}")
            started = time.monotonic()
            call("Ready", result="(u)")
            latency = time.monotonic() - started
            a, b = first.result(timeout=4), second.result(timeout=4)
            if a != ("accepted", 1) or b != ("accepted", 2) or latency > 0.4:
                raise AssertionError(f"FIFO or responsiveness failure: {a}, {b}, {latency}")
            print(f"FIFO: fast validation finished first; commits {a[1]}, {b[1]}; GUI probe {latency:.3f}s", flush=True)

            pending = executor.submit(submit, "before-shutdown", 400)
            wait_for(lambda: [e for e in events() if e[:2] == ["received", "before-shutdown"]])
            call("BeginShutdown")
            refused = submit("during-shutdown", 0)
            completed = pending.result(timeout=4)
            if refused != ("stopping", 0) or completed != ("accepted", 3):
                raise AssertionError(f"shutdown results: {refused}, {completed}")
            print(f"shutdown: new request {refused[0]}; in-flight {completed[0]}", flush=True)
        call("Stop")
        server.wait(timeout=5)
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)
    check_pty()
    return 0


if __name__ == "__main__":
    sys.exit(main())
