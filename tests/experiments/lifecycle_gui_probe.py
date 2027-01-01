#!/usr/bin/python3
"""Test temporary launch wrappers, not an installed launcher.

Run with dbus-run-session -- xvfb-run -a. No user configuration is touched.
"""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from lifecycle_transaction import acquire, initialize, TransactionError
sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_tree_probe import ROOT, copy_runtime

WRAPPER = '''#!/usr/bin/python3
import os, runpy, sys
from pathlib import Path
from lifecycle_transaction import acquire, TransactionError
try:
    fd = acquire(os.environ["DPANE_TEST_LOCK_DIR"])
except TransactionError as error:
    print(error, file=sys.stderr)
    sys.exit(3)
runpy.run_path(str(Path(__file__).with_name("dpane-original")), run_name="__main__")
'''


def main():
    from gi.repository import Gio, GLib
    with tempfile.TemporaryDirectory(prefix="dpane-lifecycle-") as tmp:
        base = Path(tmp)
        tree = base / "installed"
        copy_runtime(ROOT, tree)
        shutil.copyfile(ROOT / "src/lifecycle_lock.py", tree / "lifecycle_lock.py")
        lock_dir = base / "test-lock"
        shutil.copyfile(ROOT / "src/lifecycle_transaction.py", tree / "lifecycle_transaction.py")
        initialize(lock_dir)
        (tree / "dpane").rename(tree / "dpane-original")
        (tree / "dpane").write_text(WRAPPER)
        (tree / "dpane").chmod(0o755)
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env = os.environ.copy()
        for name in ("CONFIG", "STATE", "DATA", "CACHE"):
            env[f"XDG_{name}_HOME"] = str(base / name.lower())
        env.update(HOME=str(base), XDG_RUNTIME_DIR=str(runtime), PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1", DPANE_TEST_LOCK_DIR=str(lock_dir))
        target = base / "folder"
        target.mkdir()
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        name = "local.dirgroup.webui.Development"
        gui_pid = None
        try:
            update = acquire(lock_dir, exclusive=True)
            try:
                blocked = subprocess.run([str(tree / "dpane"), str(target)], env=env, capture_output=True, text=True, timeout=10)
                if blocked.returncode != 3:
                    raise RuntimeError(f"CLI was not blocked: {blocked.returncode} {blocked.stderr}")
            finally:
                os.close(update)
            result = subprocess.run([str(tree / "dpane"), str(target)], env=env, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                raise RuntimeError(f"CLI did not start GUI: {result.returncode} {result.stderr}")
            gui_pid = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetConnectionUnixProcessID", GLib.Variant("(s)", (name,)), GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
            try:
                fd = acquire(lock_dir, exclusive=True)
            except TransactionError:
                pass
            else:
                os.close(fd)
                raise RuntimeError("update acquired while GUI is running")
            os.kill(gui_pid, signal.SIGKILL)
            gui_pid = None
            deadline = time.monotonic() + 10
            while True:
                try:
                    fd = acquire(lock_dir, exclusive=True)
                    break
                except TransactionError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("lock not released after GUI death")
                    time.sleep(0.05)
            os.close(fd)
            print("PASS: update blocks CLI; CLI starts GUI; update blocked until GUI is killed")
        finally:
            if gui_pid is not None:
                os.kill(gui_pid, signal.SIGKILL)


if __name__ == "__main__":
    main()
