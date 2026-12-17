#!/usr/bin/python3
"""Exercise the installed formal entry's GUI lock handoff in a private session.

Run from the repository with dbus-run-session and xvfb-run.  The account
record override is embedded only in the temporary entry candidate, so this
probe never reads or changes the invoking user's installation.
"""
import importlib.util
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
import installation_install
import installation_paths


def _builder():
    source = ROOT / 'packaging/release/build_payload.py'
    spec = importlib.util.spec_from_file_location('formal_gui_builder', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bind_temporary_account(entry, home):
    """Make the copied entry resolve only the probe's temporary account."""
    paths = entry / 'installation_paths.py'
    source = paths.read_text()
    source += ("\nfrom types import SimpleNamespace\n"
               f"pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n"
               "_real_stat, _real_fstat = os.stat, os.fstat\n"
               "_mapped_uid = _real_stat('/').st_uid\n"
               "def _normalize(info):\n"
               "    if _mapped_uid not in (0, os.getuid()) and info.st_uid == _mapped_uid:\n"
               "        values = list(info); values[4] = 0; return os.stat_result(values)\n"
               "    return info\n"
               "os.stat = lambda *a, **kw: _normalize(_real_stat(*a, **kw))\n"
               "os.fstat = lambda fd: _normalize(_real_fstat(fd))\n")
    paths.write_text(source)


def main():
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix='dpane-formal-gui-') as temporary:
        base = Path(temporary)
        home = base / 'home'
        home.mkdir(mode=0o700)
        payload = base / 'payload'
        entry = base / 'entry'
        builder = _builder()
        builder.build_payload(payload)
        builder.build_entry_candidate(entry, None, formal=True)
        _bind_temporary_account(entry, home)
        account = SimpleNamespace(pw_dir=str(home))
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=account):
            installer = installation_install.FormalInstaller(payload, entry)
            installer.install('1.0')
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
                launched = subprocess.run([str(home / '.local/bin/dpane'), str(target)], env=env,
                                         capture_output=True, text=True, timeout=30)
                if launched.returncode:
                    raise RuntimeError(f'正式入口のCLI起動失敗: {launched.returncode}: {launched.stderr}')
                gui_pid = bus.call_sync(
                    'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                    'GetConnectionUnixProcessID', GLib.Variant('(s)', ('local.dirgroup.webui',)),
                    GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=account):
                    try:
                        installer.update('1.1')
                    except installation_install.InstallationError:
                        pass
                    else:
                        raise RuntimeError('GUI実行中に正式更新できました')
                os.kill(gui_pid, signal.SIGKILL)
                gui_pid = None
                deadline = time.monotonic() + 10
                while True:
                    try:
                        with patch.object(installation_paths.pwd, 'getpwuid', return_value=account):
                            installer.update('1.1')
                        break
                    except installation_install.InstallationError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError('GUI終了後も正式更新ロックが解放されません')
                        time.sleep(0.05)
                with patch.object(installation_paths.pwd, 'getpwuid', return_value=account):
                    installer.prune('1.0')
                print('PASS: formal entry GUI lock handoff, update exclusion, update and prune')
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == '__main__':
    main()
