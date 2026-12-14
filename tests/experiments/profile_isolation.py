#!/usr/bin/python3
"""Run under dbus-run-session and xvfb-run; only temporary copies are started."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_tree_probe import ROOT, copy_runtime


SERVER = r"""
import json, sys
from pathlib import Path
import app
from gi.repository import GLib
base = Path(sys.argv[1])
program = app.DirGroupApplication(empty_start=True)
def tick():
    window = program.props.active_window
    if window and window.external_ui_ready:
        if not (base / "ready").exists():
            (base / "loaded-bookmarks").write_text(json.dumps(window.bookmarks))
            app.bookmarks.save(window.bookmark_path, [*window.bookmarks, str(base)])
            (base / "ready").touch()
        if (base / "snapshot-request").exists() and program.external_requests.pending_count() == 0 and window.external_ui_inflight is None:
            (base / "snapshot-request").unlink()
            def finish(view, result, data):
                try:
                    value = view.run_javascript_finish(result).get_js_value().to_string()
                    (base / "snapshot").write_text(value)
                except Exception as error:
                    (base / "snapshot").write_text("ERROR: " + str(error))
            window.web_view.run_javascript("document.querySelector('#external-sidebar .path').value", None, finish, None)
    return True
program.connect("activate", lambda *_: GLib.timeout_add(50, tick))
program.run(["dpane-profile-test"])
"""

def main():
    with tempfile.TemporaryDirectory(prefix="dpane-profile-") as tmp:
        base = Path(tmp)
        dev, release = base / "開発", base / "正式"
        copy_runtime(ROOT, dev)
        copy_runtime(ROOT, release)
        shutil.copyfile(ROOT / "packaging/release/application_profile.py", release / "application_profile.py")
        env = os.environ.copy()
        for name in ("CONFIG", "STATE", "DATA", "CACHE"):
            env[f"XDG_{name}_HOME"] = str(base / name.lower())
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env.update(XDG_RUNTIME_DIR=str(runtime), HOME=str(base), PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
        target_dev, target_release = base / "dev folder", base / "release folder"
        target_dev.mkdir()
        target_release.mkdir()
        # Each process reads a different pre-existing bookmark file under one XDG root.
        import json
        for name, target in (("dpane-dev", target_dev), ("dpane", target_release)):
            directory = base / "config" / name
            directory.mkdir(parents=True)
            (directory / "bookmarks.json").write_text(json.dumps({"version": 1, "bookmarks": [{"path": str(target)}]}))
        procs = []
        try:
            for tree in (dev, release):
                marker = base / (tree.name + "-marker")
                marker.mkdir()
                procs.append(subprocess.Popen(["/usr/bin/python3", "-c", SERVER, str(marker)], cwd=tree, env=env,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            from gi.repository import Gio, GLib
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            names = ("local.dirgroup.webui.Development", "local.dirgroup.webui")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                owners = [bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner", GLib.Variant("(s)", (name,)), GLib.VariantType.new("(b)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0] for name in names]
                if all(owners):
                    break
                if any(proc.poll() is not None for proc in procs):
                    raise RuntimeError("a GUI exited during startup")
                time.sleep(0.1)
            else:
                raise RuntimeError(f"D-Bus owners not ready: {owners}")
            unique = [bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner", GLib.Variant("(s)", (name,)), GLib.VariantType.new("(s)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0] for name in names]
            if unique[0] == unique[1]:
                raise RuntimeError("both identities belong to the same connection")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not all((base / (tree.name + "-marker") / "ready").exists() for tree in (dev, release)):
                if any(proc.poll() is not None for proc in procs):
                    raise RuntimeError("a GUI exited before UI became ready")
                time.sleep(0.1)
            if not all((base / (tree.name + "-marker") / "ready").exists() for tree in (dev, release)):
                raise RuntimeError("UI readiness timed out")
            for tree, target, name in ((dev, target_dev, "dpane-dev"), (release, target_release, "dpane")):
                marker = base / (tree.name + "-marker")
                loaded = json.loads((marker / "loaded-bookmarks").read_text())
                saved = json.loads((base / "config" / name / "bookmarks.json").read_text())
                if loaded != [str(target)] or [entry["path"] for entry in saved["bookmarks"]] != [str(target), str(marker)]:
                    raise RuntimeError(f"{tree.name}: bookmark isolation failed")
            for tree, target in ((dev, target_dev), (release, target_release)):
                result = subprocess.run([str(tree / "dpane"), str(target)], env=env, capture_output=True, text=True, timeout=30)
                if result.returncode:
                    raise RuntimeError(f"{tree.name}: {result.returncode} {result.stderr}")
            for tree, target in ((dev, target_dev), (release, target_release)):
                marker = base / (tree.name + "-marker")
                (marker / "snapshot-request").touch()
                deadline = time.monotonic() + 30
                while not (marker / "snapshot").exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
                if not (marker / "snapshot").exists() or (marker / "snapshot").read_text() != str(target):
                    raise RuntimeError(f"{tree.name}: wrong displayed target")
            print("PASS: distinct GUI identities, isolated bookmarks and correctly routed displayed targets")
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.terminate()
            for proc in procs:
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


if __name__ == "__main__":
    main()
