"""Product trash operations in the Q2a disposable namespace only."""
import os
import pathlib
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, '/probe')
sys.path.insert(0, '/src')
import q2a_gio_probe as isolation
import trash_operations as trash
from gi.repository import Gio

isolation.preflight()
work = isolation.HOME / 'fixtures'
work.mkdir()
path = work / 'item'
path.write_bytes(b'original')
Gio.File.new_for_path(str(path)).trash(None)
isolation.wait_count(1)
entries, more = trash.enumerate_trash()
assert len(entries) == 1 and not more
entry = next(iter(entries.values()))
assert trash.restore_one(entry)[0] == 'success'
assert path.read_bytes() == b'original'
isolation.wait_count(0)
Gio.File.new_for_path(str(path)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
entry = next(iter(entries.values()))
path.write_bytes(b'occupied')
assert trash.restore_one(entry)[0] == 'failed'
assert path.read_bytes() == b'occupied'
ok, data, _ = entry.file.load_contents(None)
assert ok and data == b'original'
print('PRODUCT_GIO single restore and collision preservation: PASS', flush=True)

# Remove only the dedicated destination, then restore the original trash item.
path.unlink()
assert trash.restore_one(entry)[0] == 'success'
assert path.read_bytes() == b'original'
isolation.wait_count(0)

folder = work / 'folder'
folder.mkdir()
(folder / 'child').write_bytes(b'child')
Gio.File.new_for_path(str(folder)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
assert trash.restore_one(next(iter(entries.values())))[0] == 'success'
assert (folder / 'child').read_bytes() == b'child'
isolation.wait_count(0)

byte_path = os.fsencode(work) + b'/nonutf-\xff'
with open(byte_path, 'wb') as stream:
    stream.write(b'bytes')
Gio.File.new_for_path(os.fsdecode(byte_path)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
byte_entry = next(iter(entries.values()))
assert byte_entry.identity[3] == byte_path
assert trash.restore_one(byte_entry)[0] == 'success'
with open(byte_path, 'rb') as stream:
    assert stream.read() == b'bytes'
isolation.wait_count(0)
print('PRODUCT_GIO directory and byte path: PASS', flush=True)

link = work / 'broken'
link.symlink_to('missing-target')
Gio.File.new_for_path(str(link)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
link_entry = next(iter(entries.values()))
link.symlink_to('occupied-target')
assert trash.restore_one(link_entry)[0] == 'failed'
assert os.readlink(link) == 'occupied-target'
assert link_entry.file.query_info(trash.ATTRIBUTES, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None).get_symlink_target() == 'missing-target'
link.unlink()
assert trash.restore_one(link_entry)[0] == 'success'
assert os.readlink(link) == 'missing-target'
isolation.wait_count(0)
print('PRODUCT_GIO broken link and collision preservation: PASS', flush=True)

parent = work / 'parent'
parent.mkdir()
child = parent / 'item'
child.write_bytes(b'parent-test')
Gio.File.new_for_path(str(child)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
parent_entry = next(iter(entries.values()))
parent.rmdir()
assert trash.restore_one(parent_entry)[0] == 'failed'
assert not parent.exists()
ok, data, _ = parent_entry.file.load_contents(None)
assert ok and data == b'parent-test'
parent.mkdir()
assert trash.restore_one(parent_entry)[0] == 'success'
assert child.read_bytes() == b'parent-test'
isolation.wait_count(0)

same = work / 'same'
same.write_bytes(b'first')
Gio.File.new_for_path(str(same)).trash(None)
isolation.wait_count(1)
same.write_bytes(b'second')
Gio.File.new_for_path(str(same)).trash(None)
isolation.wait_count(2)
entries, _ = trash.enumerate_trash()
assert len(entries) == 2
first, second = entries.values()
assert first.identity != second.identity
assert trash.restore_one(first)[0] == 'success'
restored = same.read_bytes()
assert trash.restore_one(second)[0] == 'failed'
ok, other, _ = second.file.load_contents(None)
assert ok and {restored, other} == {b'first', b'second'}
print('PRODUCT_GIO missing parent and same original: PASS', flush=True)

# Remove this fixture from trash to exercise a stale product entry.
second.file.delete(None)
assert trash.restore_one(second)[0] == 'failed'
assert same.read_bytes() == restored
isolation.wait_count(0)

replace_parent = work / 'replace-parent'
replace_parent.mkdir()
replacement = replace_parent / 'item'
replacement.write_bytes(b'protected')
Gio.File.new_for_path(str(replacement)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
replacement_entry = next(iter(entries.values()))
replace_parent.rmdir()
target = work / 'link-target'
target.mkdir()
replace_parent.symlink_to(target, target_is_directory=True)
assert trash.restore_one(replacement_entry)[0] == 'failed'
assert not (target / 'item').exists()
ok, data, _ = replacement_entry.file.load_contents(None)
assert ok and data == b'protected'
print('PRODUCT_GIO disappeared target and symlink parent: PASS', flush=True)

race = work / 'race'
race.write_bytes(b'trash-source')
Gio.File.new_for_path(str(race)).trash(None)
isolation.wait_count(2)
entries, _ = trash.enumerate_trash()
race_entry = next(item for item in entries.values() if item.identity[3] == os.fsencode(race))
validate = trash.validate_destination
def create_after_validation(path):
    validate(path)
    subprocess.run(['/usr/bin/python3', '-c',
                    "import sys; open(sys.argv[1], 'xb').write(b'concurrent-target')",
                    os.fsdecode(path)], check=True)
with patch.object(trash, 'validate_destination', side_effect=create_after_validation):
    status, reason = trash.restore_one(race_entry)
assert status == 'unknown', (status, reason)
assert race.read_bytes() == b'concurrent-target'
ok, data, _ = race_entry.file.load_contents(None)
assert ok and data == b'trash-source'
print('PRODUCT_GIO target created after validation: PASS (both preserved, result unknown)', flush=True)

denied_parent = work / 'denied'
denied_parent.mkdir()
denied = denied_parent / 'item'
denied.write_bytes(b'permission-test')
Gio.File.new_for_path(str(denied)).trash(None)
isolation.wait_count(3)
entries, _ = trash.enumerate_trash()
denied_entry = next(item for item in entries.values() if item.identity[3] == os.fsencode(denied))
denied_parent.chmod(0o500)
try:
    status, reason = trash.restore_one(denied_entry)
    assert status in ('failed', 'unknown'), (status, reason)
    assert not denied.exists()
    ok, data, _ = denied_entry.file.load_contents(None)
    assert ok and data == b'permission-test'
finally:
    denied_parent.chmod(0o700)
print('PRODUCT_GIO permission denied and source preserved: PASS', flush=True)

replace = work / 'replacement'
replace.write_bytes(b'original-object')
Gio.File.new_for_path(str(replace)).trash(None)
isolation.wait_count(4)
entries, _ = trash.enumerate_trash()
replace_entry = next(item for item in entries.values() if item.identity[3] == os.fsencode(replace))
stored = isolation.DATA / 'Trash' / 'files' / replace_entry.file.get_basename()
assert stored.is_file() and stored.read_bytes() == b'original-object'
saved = work / 'saved-original'
stored.rename(saved)
stored.write_bytes(b'replacement-object')
status, reason = trash.restore_one(replace_entry)
assert status == 'failed', (status, reason)
assert not replace.exists()
assert saved.read_bytes() == b'original-object'
assert stored.read_bytes() == b'replacement-object'
print('PRODUCT_GIO changed trash identity rejected: PASS', flush=True)
