"""G07: controlled post-validation parent replacement in disposable tmpfs."""
import os
import sys
from unittest.mock import patch

sys.path[:0] = ['/probe', '/src']
import q2a_gio_probe as isolation
import trash_operations as trash
from gi.repository import Gio

isolation.preflight()
parent = isolation.HOME / 'original-parent'
parent.mkdir()
fixture = parent / 'item'
fixture.write_bytes(b'parent-race-data')
target = isolation.HOME / 'dedicated-link-target'
target.mkdir()
Gio.File.new_for_path(str(fixture)).trash(None)
isolation.wait_count(1)
entries, _ = trash.enumerate_trash()
entry = next(iter(entries.values()))
validate = trash.validate_destination
def replace_parent(path):
    validate(path)
    parent.rename(isolation.HOME / 'saved-parent')
    parent.symlink_to(target, target_is_directory=True)
with patch.object(trash, 'validate_destination', side_effect=replace_parent):
    status, reason = trash.restore_one(entry)
destination = target / 'item'
trash_present = entry.file.query_exists(None)
data = destination.read_bytes() if destination.exists() else None
print('PARENT_RACE', 'status=', status, 'reason=', reason,
      'link_target_exists=', destination.exists(), 'content=', repr(data),
      'trash_present=', trash_present, 'saved_parent_exists=', (isolation.HOME / 'saved-parent').is_dir(), flush=True)
assert (trash_present or data == b'parent-race-data'), 'dedicated source content unaccounted for'
