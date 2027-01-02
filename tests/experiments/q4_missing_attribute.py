"""G03: missing trash metadata, only inside the Q2a disposable namespace."""
import sys
import time

sys.path[:0] = ['/probe', '/src']
import q2a_gio_probe as isolation
import trash_operations as trash
from gi.repository import Gio

isolation.preflight()
fixture = isolation.HOME / 'missing-original-attribute'
fixture.write_bytes(b'preserve-missing-attribute')
Gio.File.new_for_path(str(fixture)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
entry = next(iter(entries.values()))
name = entry.file.get_basename()
stored = isolation.DATA / 'Trash' / 'files' / name
metadata = isolation.DATA / 'Trash' / 'info' / (name + '.trashinfo')
assert stored.read_bytes() == b'preserve-missing-attribute'
original = metadata.read_bytes()
assert any(line.startswith(b'Path=') for line in original.splitlines())
metadata.write_bytes(b'\n'.join(line for line in original.splitlines() if not line.startswith(b'Path=')) + b'\n')
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    entries, _ = trash.enumerate_trash()
    if not entries:
        print('MISSING_ATTRIBUTE not observable: GVFS excluded item', flush=True)
        break
    current = next(iter(entries.values()))
    if current.identity is None:
        status, reason = trash.restore_one(current)
        assert status == 'failed' and reason
        assert not fixture.exists()
        assert stored.read_bytes() == b'preserve-missing-attribute'
        print('MISSING_ATTRIBUTE rejected; dedicated source preserved', flush=True)
        break
    time.sleep(.1)
else:
    print('MISSING_ATTRIBUTE not observable: GVFS retained original attributes', flush=True)
