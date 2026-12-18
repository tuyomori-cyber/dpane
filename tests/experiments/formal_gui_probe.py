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
        builder.write_candidate_requirements(payload, '1.0')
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
                (payload / 'candidate-requirements.json').unlink()
                builder.write_candidate_requirements(payload, '1.1')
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
                candidate_home = base / 'candidate-home'
                candidate_home.mkdir(mode=0o700)
                candidate_entry = base / 'candidate-entry'
                builder.build_entry_candidate(candidate_entry, None, formal=True)
                _bind_temporary_account(candidate_entry, candidate_home)
                candidate_config = base / 'candidate-config'
                candidate_data = base / 'candidate-data'
                candidate_runtime = base / 'candidate-runtime'
                candidate_empty = base / 'candidate-empty'
                for directory in (candidate_config, candidate_data, candidate_runtime, candidate_empty):
                    directory.mkdir(mode=0o700)
                apps = candidate_data / 'applications'
                apps.mkdir(mode=0o700)
                (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                    'Exec=/bin/true %U\nMimeType=inode/directory;\n')
                mime = candidate_config / 'mimeapps.list'
                mime.write_text('[Default Applications]\ninode/directory=other.desktop;\n')
                mime.chmod(0o600)
                candidate_env = dict(env, HOME=str(candidate_home), XDG_CONFIG_HOME=str(candidate_config),
                    XDG_DATA_HOME=str(candidate_data), XDG_RUNTIME_DIR=str(candidate_runtime),
                    XDG_STATE_HOME=str(base / 'candidate-state'), XDG_CACHE_HOME=str(base / 'candidate-cache'),
                    XDG_CONFIG_DIRS=str(candidate_empty), XDG_CURRENT_DESKTOP='XFCE')
                candidate_installer = installation_install.FormalInstaller(payload, candidate_entry)
                with patch.dict(os.environ, candidate_env, clear=True), \
                        patch.object(installation_paths.pwd, 'getpwuid',
                                     return_value=SimpleNamespace(pw_dir=str(candidate_home))):
                    candidate_installer.install_with_candidate('1.1')
                candidate_launch = subprocess.run([str(candidate_home / '.local/bin/dpane'), str(target)],
                    env=candidate_env, capture_output=True, text=True, timeout=30)
                if candidate_launch.returncode:
                    raise RuntimeError(f'候補付き正式入口の起動失敗: {candidate_launch.returncode}: '
                                       f'{candidate_launch.stderr}')
                gui_pid = bus.call_sync(
                    'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                    'GetConnectionUnixProcessID', GLib.Variant('(s)', ('local.dirgroup.webui',)),
                    GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                (payload / 'candidate-requirements.json').unlink()
                builder.write_candidate_requirements(payload, '1.2')
                with patch.dict(os.environ, candidate_env, clear=True), \
                        patch.object(installation_paths.pwd, 'getpwuid',
                                     return_value=SimpleNamespace(pw_dir=str(candidate_home))):
                    try:
                        candidate_installer.update('1.2')
                    except installation_install.InstallationError:
                        pass
                    else:
                        raise RuntimeError('候補付きGUIの実行中に更新できました')
                    try:
                        candidate_installer.uninstall()
                    except installation_install.InstallationError:
                        pass
                    else:
                        raise RuntimeError('候補付きGUIの実行中にアンインストールできました')
                    os.kill(gui_pid, signal.SIGKILL)
                    gui_pid = None
                    deadline = time.monotonic() + 10
                    while True:
                        try:
                            candidate_installer.update('1.2')
                            break
                        except installation_install.InstallationError:
                            if time.monotonic() >= deadline:
                                raise RuntimeError('候補付きGUI終了後の更新を完了できません')
                            time.sleep(0.05)
                    candidate_installer.prune('1.1')
                    import candidate_default_probe
                    if candidate_default_probe._query_effective() != 'other.desktop':
                        raise RuntimeError('更新中に既定ファイラーが変化しました')
                    if candidate_installer.uninstall() != 'candidate-restored':
                        raise RuntimeError('候補の取消し結果が不正です')
                    if (candidate_home / '.local/lib/dpane/runtime').exists() or (apps / 'dpane.desktop').exists():
                        raise RuntimeError('候補または本体が残っています')
                    candidate_installer.reinstall('1.2')
                candidate_launch = subprocess.run([str(candidate_home / '.local/bin/dpane'), str(target)],
                    env=candidate_env, capture_output=True, text=True, timeout=30)
                if candidate_launch.returncode:
                    raise RuntimeError(f'再インストール後の正式入口起動失敗: {candidate_launch.stderr}')
                gui_pid = bus.call_sync(
                    'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                    'GetConnectionUnixProcessID', GLib.Variant('(s)', ('local.dirgroup.webui',)),
                    GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                with patch.dict(os.environ, candidate_env, clear=True), \
                        patch.object(installation_paths.pwd, 'getpwuid',
                                     return_value=SimpleNamespace(pw_dir=str(candidate_home))):
                    try:
                        candidate_installer.uninstall()
                    except installation_install.InstallationError:
                        pass
                    else:
                        raise RuntimeError('再インストール後のGUI稼働中に削除できました')
                print('PASS: candidate install, GUI lock, update, uninstall and reinstall in a private session')
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == '__main__':
    main()
