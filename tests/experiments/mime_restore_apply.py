"""Apply a MIME restoration plan to an isolated test configuration only.

There is no persistent recovery journal and no exclusion of non-cooperating
writers between the last comparison and rename. Never use on user settings.
"""
import os
from pathlib import Path
import secrets

import installation_paths
from mime_restore_plan import plan_associations
from tests.experiments.settings_copy import _read_file


class MimeApplyError(Exception):
    pass


def apply(directory, before, applied):
    directory = Path(directory)
    parent = installation_paths.open_existing_directory(directory)
    name = 'mimeapps.list'

    def snapshot():
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None, None
        data = _read_file(parent, name)
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise MimeApplyError('設定が読込中に変更されました')
        return data, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    try:
        installation_paths.verify_directory_path(directory, parent)
        original = snapshot()
        result = plan_associations(before, applied, original[0])
        if result.status != 'restore-target' or result.content == original[0]:
            return result
        temporary = '.dpane-mime-' + secrets.token_hex(16)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(os.dup(fd), 'wb') as stream:
                stream.write(result.content)
                stream.flush()
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(parent)
        installation_paths.verify_directory_path(directory, parent)
        if snapshot() != original:
            raise MimeApplyError('設定が変更されたため復元を停止しました')
        if original[1] is None:
            os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.fsync(parent)
            os.unlink(temporary, dir_fd=parent)
        else:
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
        installation_paths.verify_directory_path(directory, parent)
        return result
    finally:
        os.close(parent)
