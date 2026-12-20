#!/usr/bin/env python3
"""Probe GIO defaults in disposable XDG directories; never touches the user's XDG."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

QUERY = 'import json; from gi.repository import Gio; a=Gio.AppInfo.get_default_for_type("inode/directory", False); print(json.dumps(a.get_id() if a else None))'
DESKTOP = '[Desktop Entry]\nType=Application\nName={name}\nExec=/bin/true %U\nMimeType=inode/directory;\n'


def query(env):
    return json.loads(subprocess.check_output(['/usr/bin/python3', '-I', '-c', QUERY], env=env, text=True))


def cache(path, env):
    subprocess.run(['/usr/bin/update-desktop-database', str(path)], env=env, check=True, capture_output=True)


def run_case(root, mode):
    root.mkdir(mode=0o700)
    paths = {name: root / name for name in ('home', 'config', 'data', 'system_config', 'system_data', 'cache')}
    for p in paths.values():
        p.mkdir(mode=0o700)
    apps = paths['data'] / 'applications'; apps.mkdir(mode=0o700)
    system_apps = paths['system_data'] / 'applications'; system_apps.mkdir(mode=0o700)
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(paths['home']), 'XDG_CONFIG_HOME': str(paths['config']),
           'XDG_CONFIG_DIRS': str(paths['system_config']), 'XDG_DATA_HOME': str(paths['data']),
           'XDG_DATA_DIRS': str(paths['system_data']), 'XDG_CACHE_HOME': str(paths['cache']),
           'XDG_CURRENT_DESKTOP': 'XFCE', 'GIO_USE_VFS': 'local',
           'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/dpane-isolated-test'}
    (system_apps / 'other.desktop').write_text(DESKTOP.format(name='Other'))
    cache(system_apps, env)
    target = paths['config'] / 'mimeapps.list'
    original = b'[Added Associations]\ntext/plain=editor.desktop;\n'
    if mode == 'explicit':
        original += b'[Default Applications]\ninode/directory=other.desktop;\n'
    elif mode == 'lower':
        (paths['system_config'] / 'mimeapps.list').write_text('[Default Applications]\ninode/directory=other.desktop;\n')
    target.write_bytes(original)
    before = query(env)
    candidate = apps / 'dpane.desktop'
    candidate.write_text(DESKTOP.format(name='Dpane') if mode != 'menu-only' else
                         '[Desktop Entry]\nType=Application\nName=Dpane\nExec=/bin/true %U\n')
    after_file = query(env)
    cache(apps, env)
    after_desktop = query(env)
    if mode != 'menu-only':
        target.write_bytes(original + b'inode/directory=dpane.desktop;\n' if mode != 'explicit' else
                           original.replace(b'[Added Associations]\n', b'[Added Associations]\ninode/directory=dpane.desktop;\n'))
    after_added = query(env)
    target.write_bytes(original)
    candidate.unlink(); cache(apps, env)
    after_restore = query(env)
    return {'case': mode, 'before': before, 'desktop_before_cache': after_file, 'desktop_after_cache': after_desktop, 'association': after_added,
            'restored': after_restore, 'unrelated_preserved': target.read_bytes() == original}


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='dpane-k4-gio-') as tmp:
        for case in ('implicit', 'lower', 'explicit', 'menu-only'):
            print(json.dumps(run_case(Path(tmp) / case, case), ensure_ascii=False, sort_keys=True))
