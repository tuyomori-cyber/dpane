"""Candidate lifecycle lock; not yet connected to application startup.

The caller supplies an already chosen, private, stable directory. This module
must not be used as the sole security boundary against non-cooperating writers.
"""
import fcntl
import os
from pathlib import Path
import stat


class LifecycleLockError(Exception):
    pass


def initialize(directory):
    """Create a new private lock directory and file; never adopt an existing one.

    A partial result is retained on failure for explicit inspection. The caller
    must separately ensure the parent path is trusted and stable.
    """
    directory_fd = None
    parent_fd = None
    lock_fd = None
    try:
        path = Path(directory)
        if not path.is_absolute() or path.name in ("", ".", ".."):
            raise LifecycleLockError("ロックディレクトリは絶対パスで指定してください")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent_fd = os.open(path.parent, flags)
        parent = os.fstat(parent_fd)
        if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise LifecycleLockError("親ディレクトリの所有者または権限が不正です")
        os.mkdir(path.name, 0o700, dir_fd=parent_fd)
        directory_fd = os.open(path.name, flags, dir_fd=parent_fd)
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise LifecycleLockError("ロックディレクトリの所有者または権限が不正です")
        lock_fd = os.open("lifecycle.lock", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=directory_fd)
        os.fsync(lock_fd)
        os.fsync(directory_fd)
        current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise LifecycleLockError("ロックディレクトリが置換されました")
        parent_current = os.stat(path.parent, follow_symlinks=False)
        if (parent.st_dev, parent.st_ino) != (parent_current.st_dev, parent_current.st_ino):
            raise LifecycleLockError("親ディレクトリが置換されました")
        os.fsync(parent_fd)
        lock_info = os.fstat(lock_fd)
        lock_current = os.stat("lifecycle.lock", dir_fd=directory_fd, follow_symlinks=False)
        if (lock_info.st_nlink != 1 or (lock_info.st_dev, lock_info.st_ino) != (lock_current.st_dev, lock_current.st_ino)):
            raise LifecycleLockError("初期化中にロックファイルが置換されました")
        return (info.st_dev, info.st_ino, lock_info.st_dev, lock_info.st_ino)
    except OSError as error:
        raise LifecycleLockError(f"ロック領域を初期化できません: {error}") from error
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def acquire(directory, *, expected_identity, exclusive=False):
    """Acquire using identity from an independently committed installation record.

    Device/inode values detect ordinary replacement, not hostile changes or inode
    reuse. Persisting and validating the record is the caller's responsibility.
    """
    directory_fd = None
    lock_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        directory_fd = os.open(directory, flags)
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise LifecycleLockError("ロックディレクトリの所有者または権限が不正です")
        lock_fd = os.open("lifecycle.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=directory_fd)
        opened = os.fstat(lock_fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                or stat.S_IMODE(opened.st_mode) != 0o600 or opened.st_nlink != 1):
            raise LifecycleLockError("ロックファイルの所有者、種別または権限が不正です")
        if (not isinstance(expected_identity, (tuple, list)) or len(expected_identity) != 4
                or any(type(value) is not int or value < 0 for value in expected_identity)
                or tuple(expected_identity) != (info.st_dev, info.st_ino, opened.st_dev, opened.st_ino)):
            raise LifecycleLockError("ロック領域が記録された初期化結果と一致しません")
        fcntl.flock(lock_fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        directory_current = os.stat(directory, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (directory_current.st_dev, directory_current.st_ino):
            raise LifecycleLockError("ロックディレクトリが置換されました")
        current = os.stat("lifecycle.lock", dir_fd=directory_fd, follow_symlinks=False)
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino) or os.fstat(lock_fd).st_nlink != 1:
            raise LifecycleLockError("ロックファイルが置換されました")
        result = lock_fd
        lock_fd = None
        return result
    except BlockingIOError as error:
        raise LifecycleLockError("別のDpane操作が実行中です") from error
    except OSError as error:
        raise LifecycleLockError(f"ライフサイクルロックを取得できません: {error}") from error
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if directory_fd is not None:
            os.close(directory_fd)
