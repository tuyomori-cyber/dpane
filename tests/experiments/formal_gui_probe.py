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
import tarfile
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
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


def _prepare_group_writable_parents(home):
    """Optionally exercise existing shared parents without changing real HOME."""
    if os.environ.get('DPANE_TEST_GROUP_WRITABLE') != '1':
        return
    local = home / '.local'
    local.mkdir(mode=0o700)
    local.chmod(0o775)
    for name in ('lib', 'bin', 'state'):
        directory = local / name
        directory.mkdir(mode=0o700)
        directory.chmod(0o775)


def _check_initial_panes(home):
    """Check three real WebKit panes and navigation in a private AT-SPI session."""
    import gi
    gi.require_version('Atspi', '2.0')
    from gi.repository import Atspi

    def walk(node):
        yield node
        for index in range(node.get_child_count()):
            yield from walk(node.get_child_at_index(index))

    def panes():
        for node in walk(Atspi.get_desktop(0)):
            if node.get_name() == 'ファイルペイン':
                return [node.get_child_at_index(index) for index in range(node.get_child_count())]
        return []

    def paths(sections):
        result = []
        for section in sections:
            entries = [node for node in walk(section) if node.get_role_name() == 'entry']
            if len(entries) != 1:
                return []
            result.append(Atspi.Text.get_text(entries[0], 0, -1))
        return result

    expected = [str(home), str(home / 'Downloads'), str(home / 'Documents')]
    deadline = time.monotonic() + 15
    while True:
        sections = panes()
        if len(sections) == 3 and paths(sections) == expected:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f'初期3ペインを確認できません: {paths(sections)}')
        time.sleep(0.1)
    up = next(node for node in walk(sections[0])
              if node.get_role_name() == 'push button' and node.get_name() == '↑')
    if not Atspi.Action.do_action(up, 0):
        raise RuntimeError('1ペイン目の親移動を実行できません')
    expected[0] = str(home.parent)
    deadline = time.monotonic() + 10
    while paths(panes()) != expected:
        if time.monotonic() >= deadline:
            raise RuntimeError('ペインの独立した移動を確認できません')
        time.sleep(0.1)


def main():
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix='dpane-formal-gui-') as temporary:
        base = Path(temporary)
        home = base / 'home'
        home.mkdir(mode=0o700)
        _prepare_group_writable_parents(home)
        builder = _builder()
        if os.environ.get('DPANE_TEST_ARCHIVE') == '1':
            archive = base / 'candidate.tar.gz'
            builder.build_archive_candidate(archive, version='1.0')
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(base / 'unpacked', filter='data')
            bundle = base / 'unpacked/dpane-candidate'
            for directory in [base / 'unpacked', *(p for p in (base / 'unpacked').rglob('*') if p.is_dir())]:
                directory.chmod(0o700)
            if not (bundle / 'LICENSE').is_file() or not (bundle / 'INSTALL.md').is_file():
                raise RuntimeError('配布候補に同梱文書がありません')
            payload, entry = bundle / 'runtime', bundle / 'entry'
        else:
            payload = base / 'payload'
            entry = base / 'entry'
            builder.build_payload(payload)
            builder.write_candidate_requirements(payload, '1.0')
            builder.build_entry_candidate(entry, None, formal=True)
        _bind_temporary_account(entry, home)
        account = SimpleNamespace(pw_dir=str(home))
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=account):
            installer = installation_install.FormalInstaller(payload, entry)
            env = dict(os.environ, HOME=str(home), PYTHONPATH='', PYTHONDONTWRITEBYTECODE='1')
            for name in ('CONFIG', 'STATE', 'DATA', 'CACHE'):
                env[f'XDG_{name}_HOME'] = str(base / name.lower())
            runtime = base / 'runtime'
            runtime.mkdir(mode=0o700)
            env['XDG_RUNTIME_DIR'] = str(runtime)
            if os.environ.get('DPANE_TEST_BASIC_MENU') == '1':
                with patch.dict(os.environ, env, clear=True):
                    installer.install_basic('1.0')
            else:
                installer.install('1.0')
            target = base / 'folder'
            target.mkdir()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            gui_pid = None
            direct_gui = None
            try:
                if os.environ.get('DPANE_TEST_BASIC_MENU') == '1':
                    menu_launch = ('import sys; from gi.repository import Gio; '
                                   'app=Gio.DesktopAppInfo.new("io.github.tuyomori_cyber.Dpane.Menu.desktop"); '
                                   'sys.exit(0 if app and app.launch_uris([sys.argv[1]], None) else 1)')
                    launched = subprocess.run(['/usr/bin/python3', '-I', '-c', menu_launch, target.as_uri()],
                                              env=env, capture_output=True, text=True, timeout=30)
                else:
                    launched = subprocess.run([str(home / '.local/bin/dpane'), str(target)], env=env,
                                              capture_output=True, text=True, timeout=30)
                if launched.returncode:
                    raise RuntimeError(f'正式入口のCLI起動失敗: {launched.returncode}: {launched.stderr}')
                deadline = time.monotonic() + 15
                while not bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                                        'org.freedesktop.DBus', 'NameHasOwner',
                                        GLib.Variant('(s)', ('local.dirgroup.webui',)),
                                        GLib.VariantType.new('(b)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('メニュー起動後にGUIのバス名を確認できません')
                    time.sleep(0.05)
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
                _prepare_group_writable_parents(candidate_home)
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
                if os.environ.get('DPANE_TEST_GROUP_WRITABLE') == '1':
                    apps.chmod(0o775)
                (apps / 'other.desktop').write_text('[Desktop Entry]\nType=Application\nName=Other\n'
                    'Exec=/bin/true %U\nMimeType=inode/directory;\n')
                mime = candidate_empty / 'mimeapps.list'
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
                    if os.environ.get('DPANE_TEST_BASIC_MENU') == '1':
                        candidate_installer.install_basic('1.1')
                        candidate_installer.register_candidate()
                    else:
                        candidate_installer.install_with_candidate('1.1')
                    import candidate_default_probe
                    if candidate_default_probe._query_effective() != 'other.desktop':
                        raise RuntimeError('初回配置で既定ファイラーが変化しました')
                (candidate_home / 'Downloads').mkdir(mode=0o700)
                (candidate_home / 'Documents').mkdir(mode=0o700)
                settings = candidate_config / 'dpane'
                settings.mkdir(mode=0o700)
                view_settings = settings / 'settings.json'
                bookmarks = settings / 'bookmarks.json'
                view_settings.write_text('{"startupPaneCount":3}')
                bookmarks.write_text('{"version":1,"bookmarks":[]}')
                view_settings.chmod(0o600)
                bookmarks.chmod(0o600)
                direct_gui = subprocess.Popen([str(candidate_home / '.local/bin/dpane')],
                    env=candidate_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _check_initial_panes(candidate_home)
                direct_gui.kill()
                direct_gui.wait(timeout=10)
                direct_gui = None
                deadline = time.monotonic() + 10
                while bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                                    'org.freedesktop.DBus', 'NameHasOwner',
                                    GLib.Variant('(s)', ('local.dirgroup.webui',)),
                                    GLib.VariantType.new('(b)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]:
                    if time.monotonic() >= deadline:
                        raise RuntimeError('初回GUI終了後にバス名が解放されません')
                    time.sleep(0.05)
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
                    direct_gui = subprocess.Popen([str(candidate_home / '.local/bin/dpane')],
                        env=candidate_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    _check_initial_panes(candidate_home)
                    if (view_settings.read_text() != '{"startupPaneCount":3}'
                            or bookmarks.read_text() != '{"version":1,"bookmarks":[]}'):
                        raise RuntimeError('更新後のGUIで設定が維持されません')
                    direct_gui.kill()
                    direct_gui.wait(timeout=10)
                    direct_gui = None
                    deadline = time.monotonic() + 10
                    while True:
                        try:
                            candidate_installer.prune('1.1')
                            break
                        except installation_install.InstallationError:
                            if time.monotonic() >= deadline:
                                raise RuntimeError('更新後GUI終了後の旧版削除を完了できません')
                            time.sleep(0.05)
                    import candidate_default_probe
                    if candidate_default_probe._query_effective() != 'other.desktop':
                        raise RuntimeError('更新中に既定ファイラーが変化しました')
                    if candidate_installer.uninstall() != 'candidate-restored':
                        raise RuntimeError('候補の取消し結果が不正です')
                    if (candidate_config / 'mimeapps.list').exists():
                        raise RuntimeError('元は不在だったユーザーMIME設定が残っています')
                    if (candidate_home / '.local/lib/dpane/runtime').exists() or (apps / 'dpane.desktop').exists():
                        raise RuntimeError('候補または本体が残っています')
                    candidate_installer.reinstall('1.2', basic_required=(os.environ.get('DPANE_TEST_BASIC_MENU') == '1'))
                if (view_settings.read_text() != '{"startupPaneCount":3}'
                        or bookmarks.read_text() != '{"version":1,"bookmarks":[]}'):
                    raise RuntimeError('更新・再インストールで設定が変更されました')
                direct_gui = subprocess.Popen([str(candidate_home / '.local/bin/dpane')],
                    env=candidate_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _check_initial_panes(candidate_home)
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
                print('PASS: three independent initial panes in a private session')
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if direct_gui is not None:
                    if direct_gui.poll() is None:
                        direct_gui.kill()
                    direct_gui.wait(timeout=10)


if __name__ == '__main__':
    main()
