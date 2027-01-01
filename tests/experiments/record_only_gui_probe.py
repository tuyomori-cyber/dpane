#!/usr/bin/python3
"""Compare record-only runtime locking in a private D-Bus/Xvfb session."""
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
sys.path.insert(0, str(ROOT / "src"))
import installation_foundation as foundation
import installation_paths as paths
import installation_registry as registry
from tests.experiments.record_only_installation import RecordOnly
from tests.experiments.release_payload_probe import bind_test_entry, build_payload


def main():
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix='dpane-record-gui-') as tmp:
        base = Path(tmp)
        home = base / 'home'
        state = home / '.local/state'
        state.mkdir(parents=True)
        for directory in (home, home / '.local', state):
            directory.chmod(0o700)
        dest = home / 'install'
        (dest / 'versions').mkdir(parents=True, mode=0o700)
        dest.chmod(0o700)
        payload = base / 'payload'
        build_payload(payload)
        entry = base / 'entry'
        entry.write_text("#!/usr/bin/python3\n"
                         "import runpy, sys\n"
                         "from pathlib import Path\n"
                         "from types import SimpleNamespace\n"
                         f"sys.path.insert(0, {str(ROOT / "src")!r})\n"
                         "import installation_paths as paths\n"
                         f"paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
                         "from tests.experiments.record_only_installation import RecordOnly\n"
                         f"with RecordOnly({str(dest)!r}).runtime() as target:\n"
                         "    target = target.resolve(strict=True)\n"
                         "    sys.path.insert(0, str(target))\n"
                         "    sys.argv[0] = str(target / 'dpane-main')\n"
                         "    runpy.run_path(sys.argv[0], run_name='__main__')\n")
        entry.chmod(0o700)
        bind_test_entry(payload, entry)
        with patch.object(paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
            fd = foundation.initialize()
            os.close(fd)
            with registry.initialize():
                pass
            installer = RecordOnly(dest)
            installer.install(payload, '1.0')
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1')
            for name in ('CONFIG', 'STATE', 'DATA', 'CACHE'):
                env[f'XDG_{name}_HOME'] = str(base / name.lower())
            runtime = base / 'runtime'
            runtime.mkdir(mode=0o700)
            env['XDG_RUNTIME_DIR'] = str(runtime)
            target = base / 'folder'
            target.mkdir()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            gui_pid = None
            try:
                result = subprocess.run([str(entry), str(target)], env=env, capture_output=True,
                                        text=True, timeout=30)
                if result.returncode:
                    raise RuntimeError(f'CLI launch failed: {result.stderr}')
                gui_pid = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                    'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
                    GLib.Variant('(s)', ('local.dirgroup.webui',)), GLib.VariantType.new('(u)'),
                    Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                forwarded = subprocess.run([str(entry), str(target)], env=env, capture_output=True,
                                           text=True, timeout=30)
                if forwarded.returncode:
                    raise RuntimeError(f'existing GUI request failed: {forwarded.stderr}')
                again = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                    'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
                    GLib.Variant('(s)', ('local.dirgroup.webui',)), GLib.VariantType.new('(u)'),
                    Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                if again != gui_pid:
                    raise RuntimeError('request did not reach existing GUI')
                try:
                    installer.install(payload, '1.1')
                except registry.RegistryError:
                    pass
                else:
                    raise RuntimeError('update succeeded while GUI was running')
                os.kill(gui_pid, signal.SIGKILL)
                gui_pid = None
                deadline = time.monotonic() + 10
                while True:
                    try:
                        installer.install(payload, '1.1')
                        break
                    except registry.RegistryError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                print('PASS: CLI to GUI handoff, existing GUI request, update exclusion and release')
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == '__main__':
    main()
