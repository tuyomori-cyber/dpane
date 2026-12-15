#!/usr/bin/python3
"""Exercise a fixed entry and CLI-to-GUI locking in a private session.

Run from the repository with dbus-run-session and xvfb-run. All generated
entry points, account paths and installed files live in a temporary tree.
This is a probe, not a production launcher or a security boundary.
"""
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import installation_foundation as foundation
import installation_paths
import installation_registry as registry
from tests.experiments.bound_installation_probe import BoundInstallation, BoundJournalError
from tests.experiments import isolated_installation
from tests.experiments.release_payload_probe import bind_test_entry, build_payload


ENTRY = '''#!/usr/bin/python3
import os, runpy, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {support!r})
import installation_paths
from installation_launch import verified_runtime, LaunchError
if not Path(installation_paths.__file__).resolve().is_relative_to(Path({support!r}).resolve()):
    raise RuntimeError("entry loaded support code outside the isolated bundle")
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={home!r})
try:
    with verified_runtime(Path({destination!r})) as target:
        # Child processes cannot use our close-on-exec directory descriptor.
        target = target.resolve(strict=True)
        if not (target / "dpane-main").is_file():
            raise RuntimeError("invalid test current target")
        sys.path.insert(0, str(target))
        sys.argv[0] = str(target / "dpane-main")
        runpy.run_path(sys.argv[0], run_name="__main__")
except (LaunchError, OSError, RuntimeError) as error:
    print("test entry: " + str(error), file=sys.stderr)
    sys.exit(3)
'''

def main():
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix="dpane-fixed-entry-") as tmp:
        base = Path(tmp)
        home = base / "home"
        state = home / ".local/state"
        state.mkdir(parents=True)
        for directory in (home, home / ".local", state):
            directory.chmod(0o700)
        payload = base / "payload"
        build_payload(payload)
        # The launch verifier has no dependency on the test installer.
        support = base / "entry-support"
        for name in ("installation_paths.py", "installation_foundation.py", "installation_registry.py",
                     "installation_launch.py"):
            target = support / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
        destination = home / "data" / "dpane"
        destination.parent.mkdir(mode=0o700)
        entry = base / "fixed-entry"
        entry.write_text(ENTRY.format(support=str(support), home=str(home), destination=str(destination)))
        entry.chmod(0o700)
        bind_test_entry(payload, entry)
        account = SimpleNamespace(pw_dir=str(home))
        with patch.object(installation_paths.pwd, "getpwuid", return_value=account):
            fd = foundation.initialize()
            os.close(fd)
            with registry.initialize():
                pass
            installer = BoundInstallation(payload, destination)
            installer.install("1.0")
            env = dict(os.environ, HOME=str(home), PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
            for name in ("CONFIG", "STATE", "DATA", "CACHE"):
                env[f"XDG_{name}_HOME"] = str(base / name.lower())
            runtime = base / "runtime"
            runtime.mkdir(mode=0o700)
            env["XDG_RUNTIME_DIR"] = str(runtime)
            target = base / "folder"
            target.mkdir()
            gui_pid = None
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            try:
                fd = foundation.acquire(exclusive=True)
                try:
                    blocked = subprocess.run([str(entry), str(target)], env=env,
                                             capture_output=True, text=True, timeout=10)
                    if blocked.returncode != 3:
                        raise RuntimeError(f"entry did not refuse exclusive lock: {blocked.stderr}")
                finally:
                    os.close(fd)
                launched = subprocess.run([str(entry), str(target)], env=env,
                                          capture_output=True, text=True, timeout=30)
                if launched.returncode:
                    raise RuntimeError(f"CLI launch failed: {launched.returncode} {launched.stderr}")
                gui_pid = bus.call_sync(
                    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                    "GetConnectionUnixProcessID", GLib.Variant("(s)", ("local.dirgroup.webui",)),
                    GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                for operation in (lambda: installer.install("1.1"), installer.uninstall):
                    try:
                        operation()
                    except Exception as error:
                        if "ロック" not in str(error):
                            raise
                    else:
                        raise RuntimeError("mutation succeeded while GUI held the shared lock")
                os.kill(gui_pid, signal.SIGKILL)
                gui_pid = None
                deadline = time.monotonic() + 10
                while True:
                    try:
                        fd = foundation.acquire(exclusive=True)
                        os.close(fd)
                        break
                    except foundation.FoundationError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError("GUI lock did not release")
                        time.sleep(0.05)
                missing_copy = destination.with_name("dpane-missing-test")
                destination.rename(missing_copy)
                try:
                    missing = subprocess.run([str(entry), "--invalid-option"], env=env,
                                             capture_output=True, text=True, timeout=10)
                    if missing.returncode != 3 or destination.exists():
                        raise RuntimeError("entry created or accepted a missing installation")
                finally:
                    missing_copy.rename(destination)
                installer.install("1.1")
                def interrupt_cleanup(path, allowed):
                    (Path(path) / "ui/index.html").unlink()
                    raise OSError("injected cleanup failure")
                with patch.object(isolated_installation, "_remove_tree_synced", side_effect=interrupt_cleanup):
                    try:
                        installer.prune("1.0")
                    except OSError:
                        pass
                    else:
                        raise RuntimeError("cleanup failure was not injected")
                still_usable = subprocess.run([str(entry), "--invalid-option"], env=env,
                                              capture_output=True, text=True, timeout=10)
                if still_usable.returncode != 2:
                    raise RuntimeError(f"entry rejected valid current after cleanup failure: {still_usable.stderr}")
                installer.resume_prune()
                try:
                    installer.install("1.2", interrupt_after_stage=True)
                except Exception:
                    pass
                else:
                    raise RuntimeError("interruption was not injected")
                blocked = subprocess.run([str(entry), str(target)], env=env,
                                         capture_output=True, text=True, timeout=10)
                if blocked.returncode != 3 or "未完了" not in blocked.stderr:
                    raise RuntimeError(f"entry did not reject pending operation: {blocked.stderr}")
                print("PASS: lock handoff, GUI blocks updates, missing install stays missing, cleanup recovery, pending update blocks entry")
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    main()
