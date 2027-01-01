#!/usr/bin/python3
"""Isolated GTK shutdown and CLI partial-result protocol experiment.

Run only under a private D-Bus session and disposable GTK display. This is a
test prototype, not Dpane's UI, acceptance protocol, or filesystem validation.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from external_requests import ExternalRequests  # noqa: E402

APP_ID = "local.dpane.Experiment.ShutdownPartial"
PATH = "/local/dpane/Experiment/ShutdownPartial"
XML = """<node><interface name='local.dpane.Experiment.ShutdownPartial'>
<method name='Ready'/><method name='State'><arg type='s' direction='out'/></method>
<method name='Submit'><arg type='s' direction='in'/><arg type='s' direction='out'/></method>
<method name='Complete'/><method name='Shutdown'/><method name='ClickCancel'/>
<method name='Confirm'><arg type='b' direction='in'/></method>
<method name='Release'/><method name='Crash'/><method name='Stop'/>
</interface></node>"""
TARGETS = ["/test/a", "/test/b", "/test/c"]


class Server(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.queue = ExternalRequests(capacity=2, concurrency=1)
        self.pending = None
        self.dialog = None
        self.stopping = False
        self.worker_release = threading.Event()
        self.late_ignored = 0
        self.worker_done = False
        self.window = self.label = self.cancel_button = None

    def do_startup(self):
        Gtk.Application.do_startup(self)
        info = Gio.DBusNodeInfo.new_for_xml(XML).interfaces[0]
        self.get_dbus_connection().register_object(PATH, info, self.method, None, None)

    def do_activate(self):
        self.window = Gtk.ApplicationWindow(application=self, title="終了待ちの隔離実験")
        self.window.set_default_size(400, 120)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.label = Gtk.Label(label="実験中")
        self.cancel_button = Gtk.Button(label="待機を中止")
        self.cancel_button.connect("clicked", self.on_cancel)
        box.pack_start(self.label, True, True, 0)
        box.pack_start(self.cancel_button, False, False, 0)
        self.window.add(box)
        self.window.show_all()
        self.cancel_button.hide()

    def state(self):
        return {"label": self.label.get_text(), "window_visible": self.window.get_visible(),
                "button_visible": self.cancel_button.get_visible(),
                "dialog_visible": bool(self.dialog and self.dialog.get_visible()),
                "dialog_text": self.dialog.get_property("text") if self.dialog else None,
                "pending": bool(self.pending), "queue_count": self.queue.pending_count(),
                "late_ignored": self.late_ignored, "worker_done": self.worker_done}

    def on_cancel(self, _button):
        if self.dialog is not None:
            return
        self.dialog = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                        message_type=Gtk.MessageType.WARNING,
                                        buttons=Gtk.ButtonsType.YES_NO,
                                        text="未完了の要求が失われる可能性があります。終了しますか？")
        self.dialog.connect("response", self.on_confirmation)
        self.dialog.show_all()

    def on_confirmation(self, dialog, response):
        dialog.destroy()
        self.dialog = None
        if response != Gtk.ResponseType.YES:
            return
        if self.pending:
            invocation, self.pending = self.pending, None
            result = {"items": [{"target": target, "status": "cancelled"} for target in TARGETS]}
            invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
        self.label.set_text("中止を確認しました")
        self.cancel_button.hide()

    def late_validation(self):
        self.worker_release.wait(5)
        GLib.idle_add(self.validation_finished)

    def validation_finished(self):
        self.worker_done = True
        if self.pending is None:
            self.late_ignored += 1
        return False

    def method(self, _conn, _sender, _path, _interface, method, params, invocation):
        if method == "Ready":
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "State":
            invocation.return_value(GLib.Variant("(s)", (json.dumps(self.state()),)))
        elif method == "Submit":
            mode = params.unpack()[0]
            if self.stopping:
                result = {"items": [{"target": target, "status": "rejected"} for target in TARGETS]}
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif mode == "partial":
                entries = self.queue.accept_batch(TARGETS, "experiment")
                items = [{"target": target, "status": "accepted" if entry else "rejected"}
                         for target, entry in zip(TARGETS, entries)]
                invocation.return_value(GLib.Variant("(s)", (json.dumps({"items": items}),)))
            elif mode == "known-unknown":
                self.queue.accept_batch(TARGETS[:1], "experiment")
                result = {"items": [{"target": TARGETS[0], "status": "accepted"},
                                    {"target": TARGETS[1], "status": "unknown"},
                                    {"target": TARGETS[2], "status": "unknown"}]}
                invocation.return_value(GLib.Variant("(s)", (json.dumps(result),)))
            elif mode in ("blocked", "lost"):
                self.pending = invocation
                if mode == "blocked":
                    threading.Thread(target=self.late_validation, daemon=True).start()
            else:
                invocation.return_dbus_error("local.dpane.InvalidMode", "invalid mode")
        elif method == "Complete":
            while request := self.queue.start_next():
                self.queue.finish(request.sequence, None)
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "Shutdown":
            self.stopping = True
            count = self.queue.pending_count() + int(self.pending is not None)
            self.label.set_text(f"終了待ち: 未完了 {count}件")
            self.cancel_button.show()
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "ClickCancel":
            self.cancel_button.clicked()
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "Confirm":
            if self.dialog:
                self.dialog.response(Gtk.ResponseType.YES if params.unpack()[0] else Gtk.ResponseType.NO)
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "Release":
            self.worker_release.set()
            invocation.return_value(GLib.Variant("()", ()))
        elif method == "Crash":
            # Simulate a crash only after the controller has observed a pending request.
            os._exit(7)
        elif method == "Stop":
            invocation.return_value(GLib.Variant("()", ()))
            GLib.idle_add(self.quit)


def call(method, params=None, result=None, timeout=3000):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync(APP_ID, PATH, APP_ID, method, params,
                         GLib.VariantType.new(result) if result else None,
                         Gio.DBusCallFlags.NO_AUTO_START, timeout, None)


def state():
    return json.loads(call("State", result="(s)").unpack()[0])


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except GLib.Error:
            pass
        time.sleep(0.02)
    raise TimeoutError("experiment condition not met")


def client(mode):
    try:
        reply = call("Submit", GLib.Variant("(s)", (mode,)), "(s)", timeout=5000)
        result = json.loads(reply.unpack()[0])
        for item in result["items"]:
            print(f"{item['target']}: {item['status']}", file=sys.stderr)
        if any(item["status"] == "unknown" for item in result["items"]):
            return 3
        return 0 if all(item["status"] == "accepted" for item in result["items"]) else 1
    except GLib.Error:
        print("受付結果不明: 送信後に応答を取得できませんでした。", file=sys.stderr)
        return 3


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "server":
        return Server().run([sys.argv[0]])
    if len(sys.argv) > 2 and sys.argv[1] == "client":
        return client(sys.argv[2])
    loss_only = len(sys.argv) > 1 and sys.argv[1] == "loss-check"
    command = [sys.executable, os.path.abspath(__file__)]
    server = subprocess.Popen(command + ["server"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    blocked = lost = None
    try:
        wait_for(lambda: call("Ready") is not None)
        if loss_only:
            lost = subprocess.Popen(command + ["client", "lost"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            wait_for(lambda: state()["pending"])
            try:
                call("Crash")
            except GLib.Error:
                pass
            _out, errors = lost.communicate(timeout=8)
            if lost.returncode != 3 or "受付結果不明" not in errors:
                raise AssertionError(f"lost response: {lost.returncode} {errors}")
            print("CLI lost response: outcome unknown, exit 3", flush=True)
            server.wait(timeout=5)
            return 0
        partial = subprocess.run(command + ["client", "partial"], capture_output=True, text=True, timeout=8)
        if partial.returncode != 1 or [line.split(": ")[-1] for line in partial.stderr.splitlines()] != ["accepted", "accepted", "rejected"]:
            raise AssertionError(f"partial: {partial.returncode} {partial.stderr}")
        if state()["queue_count"] != 2:
            raise AssertionError("accepted items not held")
        print("CLI partial result: accepted 2, rejected 1, exit 1", flush=True)
        call("Complete")
        mixed = subprocess.run(command + ["client", "known-unknown"], capture_output=True, text=True, timeout=8)
        if mixed.returncode != 3 or [line.split(": ")[-1] for line in mixed.stderr.splitlines()] != ["accepted", "unknown", "unknown"]:
            raise AssertionError(f"mixed result: {mixed.returncode} {mixed.stderr}")
        if state()["queue_count"] != 1:
            raise AssertionError("known accepted item was not retained")
        print("CLI mixed result: accepted 1, unknown 2, exit 3", flush=True)
        call("Complete")

        blocked = subprocess.Popen(command + ["client", "blocked"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(lambda: state()["pending"])
        call("Shutdown")
        display = state()
        if not display["window_visible"] or not display["button_visible"] or display["label"] != "終了待ち: 未完了 1件":
            raise AssertionError(f"waiting UI: {display}")
        during = subprocess.run(command + ["client", "partial"], capture_output=True, text=True, timeout=8)
        if during.returncode != 1 or [line.split(": ")[-1] for line in during.stderr.splitlines()] != ["rejected"] * 3:
            raise AssertionError(f"shutdown rejection: {during.returncode} {during.stderr}")
        call("ClickCancel")
        dialog = state()
        if not dialog["dialog_visible"] or "失われる可能性" not in dialog["dialog_text"]:
            raise AssertionError("confirmation dialog was not shown")
        call("Confirm", GLib.Variant("(b)", (False,)))
        if state()["dialog_visible"] or not state()["pending"]:
            raise AssertionError("declining confirmation did not preserve waiting")
        call("ClickCancel")
        call("Confirm", GLib.Variant("(b)", (True,)))
        _out, errors = blocked.communicate(timeout=8)
        if blocked.returncode != 1 or [line.split(": ")[-1] for line in errors.splitlines()] != ["cancelled"] * 3:
            raise AssertionError(f"cancelled result: {blocked.returncode} {errors}")
        call("Release")
        wait_for(lambda: state()["worker_done"])
        final = state()
        if final["late_ignored"] != 1 or final["queue_count"] != 0:
            raise AssertionError(f"late result was not ignored: {final}")
        print("GTK waiting label/count, confirmation no/yes, cancelled CLI results, late result ignored", flush=True)

        call("Stop")
        server.wait(timeout=5)
        return 0
    finally:
        for process in (blocked, lost, server):
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
