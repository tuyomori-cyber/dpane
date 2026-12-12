#!/usr/bin/python3
"""Isolated GTK lifecycle probe; run inside a private D-Bus/display session.

This is an experiment, not Dpane's IPC implementation.  It opens a blank
window under the display supplied by the caller and uses a dedicated app ID.
"""
import os
import signal
import subprocess
import sys
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

APP_ID = "local.dpane.Experiment.Lifecycle"


class WindowApp(Gtk.Application):
    def __init__(self, local=False):
        flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        if local:
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=APP_ID, flags=flags)
        self.local = local
        self.window = None

    def do_command_line(self, command):
        argument = command.get_arguments()[1]
        if argument in ("local", "serve"):
            self.window = Gtk.ApplicationWindow(application=self, title="Dpane lifecycle experiment")
            self.window.show_all()
            if self.local:
                GLib.timeout_add(200, self._close)
                return 1
            print("READY", flush=True)
            GLib.timeout_add_seconds(15, self._close)
            return 0
        if argument == "stop":
            GLib.idle_add(self._close)
            return 0
        if argument == "delayed":
            # Retaining the command object keeps a remote caller waiting until
            # the response has been assigned and the reference is released.
            self.pending_command = command
            GLib.timeout_add(250, self._finish_delayed)
            return 0
        return {"accepted": 0, "rejected": 1, "syntax": 2}[argument]

    def _finish_delayed(self):
        self.pending_command.set_exit_status(1)
        self.pending_command = None
        return False

    def _close(self):
        if self.window:
            self.window.destroy()
        return False


def run_app(argument):
    return WindowApp(local=argument == "local").run([sys.argv[0], argument])


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "launch":
        command = [sys.executable, os.path.abspath(__file__)]
        gui = subprocess.Popen(command + ["serve"], stdout=subprocess.PIPE, text=True, start_new_session=True)
        if gui.stdout.readline().strip() != "READY":
            return 3
        gui.stdout.close()
        client = subprocess.run(command + ["rejected"], timeout=10, check=False)
        print(f"GUI_PID={gui.pid}", flush=True)
        return client.returncode
    if len(sys.argv) > 1:
        return run_app(sys.argv[1])
    command = [sys.executable, os.path.abspath(__file__)]
    local = subprocess.run(command + ["local"], timeout=10, check=False)
    print(f"local window, callback 1 -> process {local.returncode}", flush=True)
    gui = subprocess.Popen(command + ["serve"], stdout=subprocess.PIPE, text=True)
    try:
        ready = gui.stdout.readline().strip()
        if ready != "READY":
            raise RuntimeError(f"GUI did not start: {ready!r}")
        for argument, expected in (("accepted", 0), ("rejected", 1), ("syntax", 2)):
            client = subprocess.run(command + [argument], timeout=10, check=False)
            alive = gui.poll() is None
            print(f"remote {argument}: {client.returncode}, GUI alive: {alive}", flush=True)
            if client.returncode != expected or not alive:
                raise AssertionError(argument)
        started = time.monotonic()
        client = subprocess.run(command + ["delayed"], timeout=10, check=False)
        elapsed = time.monotonic() - started
        print(f"remote delayed: {client.returncode}, elapsed: {elapsed:.2f}s, GUI alive: {gui.poll() is None}", flush=True)
        if client.returncode != 1 or elapsed < 0.20 or gui.poll() is not None:
            raise AssertionError("delayed response")
        subprocess.run(command + ["stop"], timeout=10, check=True)
        gui.wait(timeout=10)
        if local.returncode != 0:
            raise AssertionError("local lifecycle result differs from observed behavior")
    finally:
        if gui.poll() is None:
            gui.terminate()
            try:
                gui.wait(timeout=5)
            except subprocess.TimeoutExpired:
                gui.kill()
                gui.wait()
    launch = subprocess.run(command + ["launch"], timeout=10, text=True, stdout=subprocess.PIPE, check=False)
    print(f"new GUI launcher result: {launch.returncode}; {launch.stdout.strip()}", flush=True)
    if launch.returncode != 1 or not launch.stdout.startswith("GUI_PID="):
        raise AssertionError("launch result")
    gui_pid = int(launch.stdout.strip().removeprefix("GUI_PID="))
    termination_sent = False
    try:
        followup = subprocess.run(command + ["accepted"], timeout=10, check=False)
        print(f"GUI after launcher exit: remote result {followup.returncode}", flush=True)
        if followup.returncode != 0:
            raise AssertionError("GUI did not survive launcher")
        interrupted = subprocess.Popen(command + ["delayed"], stderr=subprocess.PIPE, text=True)
        time.sleep(0.15)
        os.kill(gui_pid, signal.SIGTERM)
        termination_sent = True
        _out, error = interrupted.communicate(timeout=10)
        print(f"GUI terminated before reply: client {interrupted.returncode}; stderr: {error.strip()}", flush=True)
        if interrupted.returncode == 0:
            raise AssertionError("lost response was reported as success")
    finally:
        if not termination_sent:
            try:
                os.kill(gui_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
