#!/usr/bin/python3
"""Probe explicit D-Bus replies and simultaneous launch in an isolated session.

Run only in a private D-Bus session with a disposable GTK display. This is a
minimal experiment: no Dpane files, settings, paths, or queues are accessed.
"""
import json
import os
import subprocess
import sys
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

APP_ID = "local.dpane.Experiment.Acceptance"
OBJECT_PATH = "/local/dpane/Experiment/Acceptance"
INTERFACE = "local.dpane.Experiment.Acceptance"
INTROSPECTION = """<node><interface name='local.dpane.Experiment.Acceptance'>
<method name='Ready'><arg type='u' direction='out'/></method>
<method name='Submit'><arg type='s' direction='in'/><arg type='s' direction='in'/>
<arg type='s' direction='out'/><arg type='s' direction='out'/><arg type='u' direction='out'/><arg type='u' direction='out'/></method>
<method name='Stop'/></interface></node>"""


class Server(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.sequence = 0
        self.registration = 0

    def do_startup(self):
        Gtk.Application.do_startup(self)
        # The name is owned before the acceptance endpoint is ready.
        GLib.timeout_add(500, self._register_endpoint)

    def do_activate(self):
        window = self.props.active_window
        if window is None:
            window = Gtk.ApplicationWindow(application=self, title="Acceptance experiment")
        window.show_all()

    def _register_endpoint(self):
        info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION).interfaces[0]
        self.registration = self.get_dbus_connection().register_object(
            OBJECT_PATH, info, self._method_call, None, None
        )
        return False

    def _method_call(self, _connection, _sender, _path, _interface, method, parameters, invocation):
        if method == "Ready":
            invocation.return_value(GLib.Variant("(u)", (os.getpid(),)))
        elif method == "Stop":
            invocation.return_value(GLib.Variant("()", ()))
            GLib.idle_add(self.quit)
        elif method == "Submit":
            request_id, mode = parameters.unpack()
            self.sequence += 1
            sequence = self.sequence
            if mode == "drop":
                # Simulate loss after the server has received the request.
                GLib.timeout_add(50, lambda: os._exit(7))
                return
            result = "rejected" if mode == "reject" else "accepted"
            invocation.return_value(GLib.Variant("(ssuu)", (request_id, result, sequence, os.getpid())))


def call(bus, destination, method, params=None, response_type=None, timeout=1500):
    return bus.call_sync(destination, OBJECT_PATH, INTERFACE, method, params,
                         GLib.VariantType.new(response_type) if response_type else None,
                         Gio.DBusCallFlags.NO_AUTO_START, timeout, None)


def owner(bus):
    try:
        reply = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                              "org.freedesktop.DBus", "GetNameOwner",
                              GLib.Variant("(s)", (APP_ID,)), GLib.VariantType.new("(s)"),
                              Gio.DBusCallFlags.NONE, 1000, None)
        return reply.unpack()[0]
    except GLib.Error:
        return None


def client(request_id, mode):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    launched = False
    if owner(bus) is None:
        launched = True
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "server"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + 8
    destination = None
    not_ready = 0
    while time.monotonic() < deadline:
        destination = owner(bus)
        if destination:
            try:
                call(bus, destination, "Ready", response_type="(u)", timeout=300)
                break
            except GLib.Error:
                not_ready += 1  # Readiness probes send no request and can be retried.
        time.sleep(0.04)
    else:
        print(json.dumps({"id": request_id, "result": "not-ready"}))
        return 3
    try:
        reply = call(bus, destination, "Submit", GLib.Variant("(ss)", (request_id, mode)), "(ssuu)")
        returned_id, result, sequence, pid = reply.unpack()
        if returned_id != request_id:
            print(json.dumps({"id": request_id, "result": "wrong-id"}))
            return 3
        print(json.dumps({"id": returned_id, "result": result, "sequence": sequence,
                          "pid": pid, "launched": launched, "not_ready": not_ready}))
        return 1 if result == "rejected" else 0
    except GLib.Error as error:
        # Once submitted, an error is outcome-unknown; do not send again.
        print(json.dumps({"id": request_id, "result": "unknown", "error": str(error)}))
        return 3


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "server":
        return Server().run([sys.argv[0]])
    if len(sys.argv) > 1 and sys.argv[1] == "client":
        return client(sys.argv[2], sys.argv[3])

    command = [sys.executable, os.path.abspath(__file__), "client"]
    clients = [subprocess.Popen(command + [f"race-{i}", "accept"], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True) for i in range(8)]
    results = []
    for process in clients:
        out, err = process.communicate(timeout=15)
        if process.returncode != 0:
            raise AssertionError(f"client {process.returncode}: {out} {err}")
        results.append(json.loads(out))
    pids = {result["pid"] for result in results}
    sequences = sorted(result["sequence"] for result in results)
    if len(pids) != 1 or sequences != list(range(1, 9)) or len({r["id"] for r in results}) != 8:
        raise AssertionError(f"race results: {results}")
    launch_count = sum(result["launched"] for result in results)
    print(f"simultaneous clients: {len(results)}, GUI launch attempts: {launch_count}, primary PIDs: {len(pids)}, readiness failures: {sum(r['not_ready'] for r in results)}, sequences: {sequences}", flush=True)

    rejected = subprocess.run(command + ["rejected", "reject"], text=True, capture_output=True, timeout=10)
    if rejected.returncode != 1 or json.loads(rejected.stdout)["result"] != "rejected":
        raise AssertionError(f"rejection: {rejected.returncode} {rejected.stdout} {rejected.stderr}")
    print(f"normal rejection: exit {rejected.returncode}, reply {rejected.stdout.strip()}", flush=True)

    lost = subprocess.run(command + ["lost", "drop"], text=True, capture_output=True, timeout=10)
    if lost.returncode != 3 or json.loads(lost.stdout)["result"] != "unknown":
        raise AssertionError(f"lost reply: {lost.returncode} {lost.stdout} {lost.stderr}")
    print(f"lost reply: exit {lost.returncode}, result unknown", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
