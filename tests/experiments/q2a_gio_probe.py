"""Q2a disposable-GVFS probe. Run only inside the documented private namespace."""
import os
import pathlib
import subprocess
import sys
import time
from gi.repository import Gio, GLib

BASE = pathlib.Path('/tmp/dpane-q2')
HOME = BASE / 'home'
DATA = BASE / 'data'
FLAGS = Gio.FileCopyFlags.NOFOLLOW_SYMLINKS | Gio.FileCopyFlags.NO_FALLBACK_FOR_MOVE
ATTRS = ('standard::name,standard::type,standard::is-symlink,standard::symlink-target,'
         'trash::orig-path,trash::deletion-date,id::file,id::filesystem,unix::device,unix::inode')


def out(event, **values):
    print(event, ' '.join(f'{k}={v!r}' for k, v in values.items()), flush=True)


def preflight():
    if not __debug__:
        raise RuntimeError('assertions must be enabled for isolation preflight')
    assert os.environ.get('HOME') == str(HOME)
    assert os.environ.get('XDG_DATA_HOME') == str(DATA)
    assert os.environ.get('XDG_RUNTIME_DIR') == str(BASE / 'runtime')
    assert os.environ.get('DBUS_SESSION_BUS_ADDRESS', '').startswith('unix:path=/tmp/')
    assert not any(pathlib.Path(p).exists() for p in ('/home/tuyomori', '/run/user', '/media', '/mnt', '/root'))
    mounts = pathlib.Path('/proc/self/mountinfo').read_text()
    assert pathlib.Path('/proc/1/comm').read_text().strip() == 'bwrap'
    root_mount = next(line for line in mounts.splitlines() if line.split()[4] == '/')
    assert ' - tmpfs ' in root_mount, root_mount
    for line in mounts.splitlines():
        parts = line.split()
        filesystem = line.split(' - ', 1)[1].split()[0]
        if filesystem not in ('tmpfs', 'proc', 'devpts', 'devtmpfs'):
            assert 'ro' in parts[5].split(','), line
    for target in ('/tmp', '/run', '/var'):
        line = next(line for line in mounts.splitlines() if line.split()[4] == target)
        assert ' - tmpfs ' in line, line
    for target in ('/usr', '/etc'):
        line = next(line for line in mounts.splitlines() if line.split()[4] == target)
        assert 'ro' in line.split()[5].split(','), line
    assert Gio.File.new_for_uri('trash:///').query_info('trash::item-count', Gio.FileQueryInfoFlags.NONE, None).get_attribute_uint32('trash::item-count') == 0
    processes = subprocess.run(['ps', '-eo', 'pid,ppid,comm'], check=True, text=True, capture_output=True).stdout
    assert 'gvfsd-trash' in processes
    out('PREFLIGHT', home=str(HOME), data=str(DATA), bus=os.environ['DBUS_SESSION_BUS_ADDRESS'], processes=processes)


def list_trash(verbose=True):
    root = Gio.File.new_for_uri('trash:///')
    enum = root.enumerate_children(ATTRS, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
    rows = []
    while True:
        info = enum.next_file(None)
        if info is None:
            break
        try:
            original = info.get_attribute_byte_string('trash::orig-path')
        except Exception as error:
            original = ('ATTRIBUTE_ERROR', type(error).__name__, str(error))
        try:
            attribute_data = info.get_attribute_data('trash::orig-path')
            value_type = type(attribute_data[2]).__name__ if attribute_data[0] else None
        except Exception as error:
            value_type = f'{type(error).__name__}: {error}'
        try:
            original_path = info.get_attribute_file_path('trash::orig-path')
        except Exception as error:
            original_path = ('PATH_ERROR', type(error).__name__, str(error))
        row = {'name': info.get_name(), 'orig': original, 'orig_path': original_path,
               'orig_data_type': value_type,
               'orig_display': info.get_attribute_as_string('trash::orig-path'),
               'type': str(info.get_file_type()),
               'symlink': info.get_is_symlink(),
               'file_id': info.get_attribute_string('id::file'),
               'fs_id': info.get_attribute_string('id::filesystem'),
               'inode': info.get_attribute_uint64('unix::inode') if info.has_attribute('unix::inode') else None,
               'date': info.get_attribute_string('trash::deletion-date')}
        rows.append((root.get_child(info.get_name()), row))
        if verbose:
            out('ENTRY', **row)
    enum.close(None)
    return rows


def wait_count(expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        entries = list_trash(False)
        if len(entries) == expected:
            for _, row in entries:
                out('ENTRY', **row)
            return entries
        time.sleep(0.1)
    out('STOP', reason='trash listing did not converge', expected=expected, observed=len(entries))
    raise RuntimeError('trash listing did not converge')


def discard(path):
    Gio.File.new_for_path(os.fspath(path)).trash(None)
    out('TRASHED', path=os.fspath(path))


def move(source, destination, label):
    try:
        source.move(Gio.File.new_for_path(os.fspath(destination)), FLAGS, None, None, None)
        out('MOVE', case=label, success=True)
        return True
    except (GLib.Error, ValueError, UnicodeError, TypeError) as error:
        out('MOVE', case=label, success=False, error=type(error).__name__, detail=str(error))
        return False


def main():
    preflight()
    work = HOME / 'fixtures'
    work.mkdir()
    source = work / 'one.txt'
    source.write_bytes(b'dpane-q2-original\n')
    discard(source)
    entries = wait_count(1)
    rechecked = entries[0][0].query_info(ATTRS, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
    same_id = rechecked.get_attribute_string('id::file') == entries[0][1]['file_id']
    same_fs = rechecked.get_attribute_string('id::filesystem') == entries[0][1]['fs_id']
    out('RECHECK', file_id=same_id, filesystem_id=same_fs, same_type=str(rechecked.get_file_type()) == entries[0][1]['type'])
    moved = move(entries[0][0], source, 'single')
    out('CHECK_SINGLE', restored=source.exists(), content=source.read_bytes() if source.exists() else None)
    if not moved:
        out('STOP', reason='flagged single-file move failed; no fallback')
        return 2

    wait_count(0)
    discard(source)
    source.write_bytes(b'dpane-q2-existing\n')
    entries = wait_count(1)
    collision = move(entries[0][0], source, 'existing_file')
    remaining_entry = wait_count(1)
    load_ok, remaining_data, _ = remaining_entry[0][0].load_contents(None)
    out('CHECK_COLLISION', unexpected_success=collision, destination=source.read_bytes(),
        source_readable=load_ok, source_content=remaining_data, remaining=len(remaining_entry))
    if collision or source.read_bytes() != b'dpane-q2-existing\n' or not load_ok or remaining_data != b'dpane-q2-original\n':
        out('STOP', reason='collision did not preserve target')
        return 3

    discard(source)
    pair = wait_count(2)
    out('SAME_ORIGINAL', first=pair[0][1]['orig'], second=pair[1][1]['orig'],
        first_id=pair[0][1]['file_id'], second_id=pair[1][1]['file_id'])
    first_moved = move(pair[0][0], source, 'same_original_first')
    if not first_moved:
        out('STOP', reason='first same-original move failed; no fallback')
        return 4
    if first_moved:
        remaining = wait_count(1)
        before = source.read_bytes()
        second_moved = move(remaining[0][0], source, 'same_original_collision')
        out('CHECK_SAME_ORIGINAL', first=first_moved, second=second_moved,
            target_preserved=source.read_bytes() == before, remaining=len(wait_count(1)))
        if second_moved or source.read_bytes() != before:
            out('STOP', reason='same-original collision did not preserve target')
            return 3

    directory = work / 'folder'
    directory.mkdir()
    (directory / 'child').write_bytes(b'dpane-q2-child\n')
    discard(directory)
    candidates = [row for row in wait_count(2) if row[1]['name'].startswith('folder')]
    assert len(candidates) == 1
    directory_moved = move(candidates[0][0], directory, 'nonempty_directory')
    directory_ok = directory_moved and (directory / 'child').exists() and (directory / 'child').read_bytes() == b'dpane-q2-child\n'
    out('CHECK_DIRECTORY', success=directory_moved, child=(directory / 'child').read_bytes() if (directory / 'child').exists() else None)

    if directory_moved:
        wait_count(1)
    link = work / 'broken'
    os.symlink('no-target', link)
    discard(link)
    candidates = [row for row in wait_count(2 if directory_moved else 3) if row[1]['name'].startswith('broken')]
    assert len(candidates) == 1
    link_moved = move(candidates[0][0], link, 'broken_link')
    link_ok = link_moved and link.is_symlink() and os.readlink(link) == 'no-target'
    out('CHECK_LINK', success=link_moved, is_link=link.is_symlink(), target=os.readlink(link) if link.is_symlink() else None)

    if link_moved:
        wait_count(1 if directory_moved else 2)
    if link_moved:
        discard(link)
        os.symlink('occupied-target', link)
        expected = 2 if directory_moved else 3
        candidates = [row for row in wait_count(expected) if row[1]['name'].startswith('broken')]
        assert len(candidates) == 1
        collided = move(candidates[0][0], link, 'existing_broken_link')
        link_info = candidates[0][0].query_info('standard::is-symlink,standard::symlink-target', Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
        source_target = link_info.get_symlink_target()
        out('CHECK_LINK_COLLISION', unexpected_success=collided, is_link=link.is_symlink(),
            target=os.readlink(link) if link.is_symlink() else None, source_target=source_target)
        if collided or not link.is_symlink() or os.readlink(link) != 'occupied-target' or source_target != 'no-target':
            out('STOP', reason='existing broken-link collision was not preserved')
            return 3

    raw = os.fsencode(work) + b'/nonutf-\xff'
    with open(raw, 'wb') as file:
        file.write(b'dpane-q2-byte-path\n')
    byte_ok = False
    try:
        discard(os.fsdecode(raw))
        candidates = wait_count((2 if directory_moved else 3) + 1)
        row = next(row for _, row in candidates if row['name'].startswith('nonutf-'))
        origin = row['orig_path']
        valid = isinstance(origin, (str, bytes)) and os.fsencode(origin) == raw
        out('BYTE_PATH', trashed=True, orig=row['orig'], orig_path=origin, path_roundtrip=valid, orig_data_type=row['orig_data_type'], orig_display=row['orig_display'])
        if valid:
            child = next(child for child, candidate in candidates if candidate is row)
            restored = move(child, os.fsdecode(raw), 'non_utf8')
            with open(raw, 'rb') if os.path.exists(raw) else open(os.devnull, 'rb') as file:
                content = file.read()
            byte_ok = restored and content == b'dpane-q2-byte-path\n'
            out('CHECK_BYTE_RESTORE', restored=restored, exists=os.path.exists(raw), content=content)
    except (GLib.Error, ValueError, UnicodeError, TypeError) as error:
        out('BYTE_PATH', trashed=False, error=type(error).__name__, detail=str(error))

    os.symlink('folder', work / 'parent-link')
    out('PARENT_SYMLINK', detected=(work / 'parent-link').is_symlink(), target=os.readlink(work / 'parent-link'))
    out('INVENTORY', home=list(str(p.relative_to(BASE)) for p in BASE.rglob('*')))
    return 0 if directory_ok and link_ok and byte_ok and same_id and same_fs else 4


if __name__ == '__main__':
    sys.exit(main())
