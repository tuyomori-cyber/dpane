"""Product trash operations in the Q2a disposable namespace only."""
import os
import pathlib
import sys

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
