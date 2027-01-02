"""Observe flagged trash moves across disposable tmpfs mounts, never host data."""
import os
import pathlib
import sys

sys.path.insert(0, '/probe')
import q2a_gio_probe as isolation
from gi.repository import Gio, GLib

isolation.preflight()
other = pathlib.Path('/other')
mounts = pathlib.Path('/proc/self/mountinfo').read_text().splitlines()
mount = next(line for line in mounts if line.split()[4] == '/other')
assert ' - tmpfs ' in mount, mount
assert os.stat(other).st_dev != os.stat(isolation.HOME).st_dev
assert not list(other.iterdir())
work = isolation.HOME / 'cross-device'
work.mkdir()

for kind in ('file', 'directory', 'link'):
    source = work / kind
    destination = other / kind
    if kind == 'file':
        source.write_bytes(b'dedicated-file')
    elif kind == 'directory':
        source.mkdir()
        (source / 'child').write_bytes(b'dedicated-child')
    else:
        source.symlink_to('dedicated-missing-target')
    Gio.File.new_for_path(str(source)).trash(None)
    [(trash_file, _)] = isolation.wait_count(1)
    try:
        moved = trash_file.move(Gio.File.new_for_path(str(destination)),
                                isolation.FLAGS, None, None, None)
        detail = f'return={moved!r}'
    except GLib.Error as error:
        moved = False
        detail = f'error={error!s}'
    rows = isolation.list_trash(False)
    exists = os.path.lexists(destination)
    print(f'CROSS_DEVICE kind={kind} {detail} trash_count={len(rows)} destination_exists={exists}', flush=True)
    if moved or len(rows) != 1 or exists:
        raise RuntimeError('Unexpected move outcome: stop and preserve isolated evidence in output')
    retained = rows[0][0]
    if kind == 'file':
        ok, data, _ = retained.load_contents(None)
        assert ok and data == b'dedicated-file'
    elif kind == 'directory':
        ok, data, _ = retained.get_child('child').load_contents(None)
        assert ok and data == b'dedicated-child'
    else:
        info = retained.query_info(isolation.ATTRS, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
        assert info.get_is_symlink() and info.get_symlink_target() == 'dedicated-missing-target'
    # Clear the one identified fixture by restoring it to its original tmpfs.
    assert isolation.move(retained, source, f'{kind}-cleanup')
    isolation.wait_count(0)
print('CROSS_DEVICE no-fallback and retained contents: PASS', flush=True)
