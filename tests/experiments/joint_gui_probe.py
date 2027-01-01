#!/usr/bin/python3
"""Exercise joint-record launch and update exclusion on a private GUI session."""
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
import installation_paths
import installation_registry as registry
from tests.experiments.joint_first_install import JointFirstInstall
from tests.experiments.release_payload_probe import bind_test_entry, build_payload, builder


def main():
    from gi.repository import Gio, GLib

    with tempfile.TemporaryDirectory(prefix='dpane-joint-gui-') as temporary:
        base = Path(temporary)
        home = base / 'home'
        state = home / '.local/state'
        state.mkdir(parents=True)
        parent = home / '.local/lib/dpane'
        bin_dir = home / '.local/bin'
        for directory in (home, home / '.local', state):
            directory.chmod(0o700)
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
            parent_fd, bin_fd = installation_paths.prepare_release_parents()
            os.close(parent_fd)
            os.close(bin_fd)
        foreign = (parent / 'other-data', bin_dir / 'other-command')
        for path in foreign:
            path.write_text('preserve', encoding='utf-8')
        source = base / 'payload'
        fixed_config = base / 'fixed-config/dpane'
        build_payload(source, config_directory=fixed_config)
        entry_source = base / 'entry-source'
        builder.build_entry_candidate(entry_source, parent, joint=True, forwarder_dir=bin_dir)
        entry = parent / 'entry/dpane-entry'
        wrapper = entry_source / 'dpane-entry'
        source_text = wrapper.read_text(encoding='utf-8')
        test_setup = ("sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
                      'import installation_paths\nfrom types import SimpleNamespace\n'
                      f'installation_paths.pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir={str(home)!r})\n')
        wrapper.write_text(source_text.replace("if __name__ == '__main__':",
                                               test_setup + "\nif __name__ == '__main__':"), encoding='utf-8')
        bind_test_entry(source, entry)
        with patch.object(installation_paths.pwd, 'getpwuid', return_value=SimpleNamespace(pw_dir=str(home))):
            fd = foundation.initialize()
            os.close(fd)
            with registry.initialize():
                pass
            installation = JointFirstInstall(source, entry_source, parent, forwarder_dir=bin_dir,
                                             config_directory=fixed_config)
            settings = home / 'test-settings.json'
            settings.write_text('{"preserve":true}')
            installation.install('1.0')
            env = dict(os.environ, HOME=str(home), PYTHONPATH='')
            env.pop('PYTHONDONTWRITEBYTECODE', None)
            for name in ('CONFIG', 'STATE', 'DATA', 'CACHE'):
                env[f'XDG_{name}_HOME'] = str(base / name.lower())
            runtime = base / 'session-runtime'
            runtime.mkdir(mode=0o700)
            env['XDG_RUNTIME_DIR'] = str(runtime)
            target = base / 'folder'
            target.mkdir()
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            gui_pid = None
            try:
                result = subprocess.run([str(installation.forwarder), str(target)], env=env, capture_output=True,
                                        text=True, timeout=30)
                if result.returncode:
                    raise RuntimeError(f'CLI起動失敗: {result.returncode}: {result.stderr}')
                gui_pid = bus.call_sync(
                    'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                    'GetConnectionUnixProcessID', GLib.Variant('(s)', ('local.dirgroup.webui',)),
                    GLib.VariantType.new('(u)'), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
                try:
                    installation.update('1.1')
                except registry.RegistryError:
                    pass
                else:
                    raise RuntimeError('GUI実行中に更新できました')
                result = subprocess.run([str(installation.forwarder), str(target)], env=env, capture_output=True,
                                        text=True, timeout=30)
                if result.returncode:
                    raise RuntimeError(f'起動済みGUIへの転送失敗: {result.stderr}')
                os.kill(gui_pid, signal.SIGKILL)
                gui_pid = None
                deadline = time.monotonic() + 10
                while True:
                    try:
                        installation.update('1.1')
                        break
                    except registry.RegistryError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError('GUI終了後もロックが解放されません')
                        time.sleep(0.05)
                invalid = subprocess.run([str(installation.forwarder), '--invalid-option'], env=env,
                                         capture_output=True, text=True, timeout=20)
                if invalid.returncode != 2:
                    raise RuntimeError(f'更新後のCLI起動失敗: {invalid.returncode}: {invalid.stderr}')
                installation.prune('1.0')
                installation.uninstall()
                if (settings.read_text() != '{"preserve":true}' or installation.runtime.exists()
                        or installation.entry.exists() or installation.forwarder.exists()
                        or any(path.read_text(encoding='utf-8') != 'preserve' for path in foreign)):
                    raise RuntimeError('削除後の設定または配置が不正です')
                print('PASS: CLI/GUI lock handoff, update exclusion, update, prune and uninstall; settings preserved')
            finally:
                if gui_pid is not None:
                    try:
                        os.kill(gui_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == '__main__':
    main()
