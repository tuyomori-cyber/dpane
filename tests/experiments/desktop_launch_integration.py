#!/usr/bin/python3
"""Exercise the stage-2 adapter with the real CLI and an isolated GUI.

Run under a private D-Bus and isolated display, e.g.:
  dbus-run-session -- xvfb-run -a /usr/bin/python3 tests/experiments/desktop_launch_integration.py
The test owns its GUI and temporary XDG directories. It never registers an app.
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
sys.path.insert(0, str(ROOT / "src"))


def wait_for(predicate, timeout=25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise RuntimeError("隔離試験の待機が時間切れです")


def server(base):
    import app
    from gi.repository import GLib

    program = app.DirGroupApplication(empty_start=True)

    def tick():
        window = program.props.active_window
        if window and window.external_ui_ready:
            (base / "ready").touch()
            if (base / "snapshot-request").exists() and program.external_requests.pending_count() == 0 and window.external_ui_inflight is None:
                (base / "snapshot-request").unlink()
                def finish(view, result, _data):
                    try:
                        path = view.run_javascript_finish(result).get_js_value().to_string()
                        data = {"path": path, "records": window.error_log.snapshot()["records"]}
                    except Exception as error:
                        data = {"error": str(error)}
                    (base / "snapshot").write_text(json.dumps(data, ensure_ascii=False))
                window.web_view.run_javascript("document.querySelector('#external-sidebar .path').value", None, finish, None)
        if (base / "stop").exists():
            program.quit()
            return False
        return True

    program.connect("activate", lambda *_: GLib.timeout_add(50, tick))
    return program.run(["dpane-stage2-integration"])


def adapter(base, arguments):
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk
    import desktop_launch
    original = desktop_launch.show_error

    def close_dialog(message):
        (base / "dialog").write_text(message)
        def close():
            for window in Gtk.Window.list_toplevels():
                if isinstance(window, Gtk.MessageDialog):
                    window.response(Gtk.ResponseType.CLOSE)
            return False
        GLib.timeout_add(200, close)
        shown = original(message)
        if shown:
            (base / "dialog-shown").touch()
        return shown

    desktop_launch.show_error = close_dialog
    return desktop_launch.main(arguments)


def scenario():
    with tempfile.TemporaryDirectory(prefix="dpane-stage2-integration-") as temporary:
        base = Path(temporary)
        env = os.environ.copy()
        for name in ("CONFIG", "DATA", "STATE"):
            env[f"XDG_{name}_HOME"] = str(base / name.lower())
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env["XDG_RUNTIME_DIR"] = str(runtime)
        first, second = base / "日本 語", base / "second"
        first.mkdir()
        second.mkdir()
        gui = subprocess.Popen([sys.executable, __file__, "--server", str(base)], env=env)
        try:
            wait_for(lambda: (base / "ready").exists() or gui.poll() is not None)
            if gui.poll() is not None:
                raise RuntimeError(f"GUIが起動前に終了しました: {gui.returncode}")
            valid = subprocess.run([sys.executable, __file__, "--adapter", str(base), first.as_uri(), str(second)], env=env, capture_output=True, text=True, timeout=30)
            if valid.returncode != 0 or (base / "dialog").exists():
                raise RuntimeError(f"正常要求の結果が不正: {valid.returncode} {valid.stderr}")
            mixed = subprocess.run([sys.executable, __file__, "--adapter", str(base), str(first), "sftp://example.invalid/test"], env=env, capture_output=True, text=True, timeout=30)
            if mixed.returncode != 1 or not (base / "dialog").exists() or not (base / "dialog-shown").exists():
                raise RuntimeError(f"混在要求の結果が不正: {mixed.returncode} {mixed.stderr}")
            message = (base / "dialog").read_text()
            if "一部またはすべて" not in message or "sftp" not in message:
                raise RuntimeError(f"通知内容が不正: {message}")
            (base / "snapshot-request").touch()
            wait_for(lambda: (base / "snapshot").exists() or gui.poll() is not None)
            data = json.loads((base / "snapshot").read_text())
            if data.get("path") != str(first) or not any("sftp" in str(item.get("target", "")) for item in data.get("records", [])):
                raise RuntimeError(f"表示先またはエラー履歴が不正: {data}")
            print("OK: 起動済みGUI・実CLIで複数要求0、混在要求1、通知、表示先とエラー履歴を確認")
            return 0
        finally:
            (base / "stop").touch()
            try:
                gui.wait(timeout=8)
            except subprocess.TimeoutExpired:
                gui.terminate()
                try:
                    gui.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    gui.kill()
                    gui.wait(timeout=5)


def bootstrap_scenario():
    """Check first launch in a private bus; stop only the owned GUI process."""
    import external_cli
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix="dpane-stage2-bootstrap-") as temporary:
        base = Path(temporary)
        env = os.environ.copy()
        for name in ("CONFIG", "DATA", "STATE"):
            env[f"XDG_{name}_HOME"] = str(base / name.lower())
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env["XDG_RUNTIME_DIR"] = str(runtime)
        target = base / "空 白"
        target.mkdir()
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if external_cli._owner(bus) is not None:
            raise RuntimeError("試験開始前に専用バスのDpane名が使用されています")
        try:
            result = subprocess.run([sys.executable, __file__, "--adapter", str(base), target.as_uri()],
                                    env=env, capture_output=True, text=True, timeout=30)
            if result.returncode != 0 or (base / "dialog").exists():
                raise RuntimeError(f"新規起動要求に失敗: {result.returncode} {result.stderr}")
            owner = external_cli._owner(bus)
            if owner is None:
                raise RuntimeError("受付後にGUIの所有者がいません")
            print("OK: 未起動時に実CLI経由でGUI起動・正常受付0、エラー通知なし")
        finally:
            owner = external_cli._owner(bus)
            if owner:
                pid = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                    "GetConnectionUnixProcessID", GLib.Variant("(s)", (owner,)),
                                    GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                if b"--dpane-internal-gui" not in command or os.fsencode(str(ROOT / "dpane")) not in command:
                    raise RuntimeError(f"試験用GUIと確認できず停止しません: PID {pid}")
                os.kill(pid, signal.SIGTERM)
                wait_for(lambda: external_cli._owner(bus) is None, timeout=8)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--server":
        sys.exit(server(Path(sys.argv[2])))
    if len(sys.argv) >= 3 and sys.argv[1] == "--adapter":
        sys.exit(adapter(Path(sys.argv[2]), sys.argv[3:]))
    result = scenario()
    if result == 0:
        bootstrap_scenario()
    sys.exit(result)
