"""Q4 G05: deny a dedicated destination just before the actual GIO move."""
import os
import sys
from unittest.mock import patch

sys.path[:0] = ['/probe', '/src']
import q2a_gio_probe as isolation
import trash_operations as trash
from gi.repository import Gio

isolation.preflight()
parent = isolation.HOME / 'write-denied-parent'
parent.mkdir(mode=0o700)
destination = parent / 'item'
destination.write_bytes(b'dedicated-write-denied')
Gio.File.new_for_path(str(destination)).trash(None)
isolation.wait_count(1)
entries, more = trash.enumerate_trash()
assert len(entries) == 1 and not more
entry = next(iter(entries.values()))
validate = trash.validate_destination

def deny_after_validation(path):
    validate(path)
    parent.chmod(0o500)

try:
    with patch.object(trash, 'validate_destination', side_effect=deny_after_validation):
        status, reason = trash.restore_one(entry)
finally:
    parent.chmod(0o700)
exists = os.path.lexists(destination)
items = isolation.list_trash(False)
print(f'WRITE_DENIED status={status!r} reason={reason!r} destination_exists={exists} trash_count={len(items)}', flush=True)
assert status == 'unknown' and reason and not exists and len(items) == 1
ok, data, _ = items[0][0].load_contents(None)
assert ok and data == b'dedicated-write-denied'
assert trash.restore_one(entry)[0] == 'success'
assert destination.read_bytes() == b'dedicated-write-denied'
isolation.wait_count(0)
print('WRITE_DENIED actual GIO move refused, source retained: PASS', flush=True)
