#!/usr/bin/python3
"""Exercise a fixed entry and CLI-to-GUI locking in a private session.

Run from the repository with dbus-run-session and xvfb-run. All generated
entry points, account paths and installed files live in a temporary tree.
This is a probe, not a production launcher or a security boundary.
"""
import os
from pathlib import Path
import signal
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
from tests.experiments.release_payload_probe import build_payload


ENTRY = '''#!/usr/bin/python3
import os, runpy, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, {repository!r})
import installation_paths
import installation_registry as registry
from tests.experiments.bound_installation_probe import BoundJournal, BoundJournalError
from tests.experiments.isolated_installation import IsolatedInstaller, IsolatedInstallationError
installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={home!r})
try:
    handle = registry.acquire(shared=True)
except registry.RegistryError as error:
    print("test entry: " + str(error), file=sys.stderr)
    sys.exit(3)
try:
    logical = Path({destination!r})
    parent = installation_paths.open_existing_directory(logical.parent)
    access = Path('/proc/self/fd') / str(parent) / logical.name
    current = access / "current"
    def check_parent(): installation_paths.verify_directory_path(logical.parent, parent)
    check_parent()
    journal = BoundJournal(handle, logical, access_destination=access, parent_check=check_parent)
    IsolatedInstaller(access, access).validate_for_launch(journal)
    target = current.resolve(strict=True)
    versions = access / "versions"
    if target.parent != versions.resolve() or not (target / "dpane-main").is_file():
        raise RuntimeError("invalid test current target")
    check_parent()
    sys.path.insert(0, str(target))
    sys.argv[0] = str(target / "dpane-main")
    runpy.run_path(sys.argv[0], run_name="__main__")
except (IsolatedInstallationError, BoundJournalError, registry.RegistryError,
        installation_paths.InstallationPathError, OSError, RuntimeError) as error:
    print("test entry: " + str(error), file=sys.stderr)
    sys.exit(3)
finally:
    if 'parent' in locals(): os.close(parent)
    handle.close()
'''

FORWARD = '''#!/usr/bin/python3
import os, sys
os.execv({entry!r}, [{entry!r}, *sys.argv[1:]])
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
        (payload / "dpane").rename(payload / "dpane-main")
        destination = home / "data" / "dpane"
        destination.parent.mkdir(mode=0o700)
        entry = base / "fixed-entry"
        entry.write_text(ENTRY.format(repository=str(ROOT), home=str(home), destination=str(destination)))
        entry.chmod(0o700)
        (payload / "dpane").write_text(FORWARD.format(entry=str(entry)))
        (payload / "dpane").chmod(0o700)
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
                print("PASS: lock handoff, GUI blocks update/deletion, cleanup recovery, pending update blocks entry")
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    main()
