"""Nonblocking, inherited locks limiting validation workers per login."""
import fcntl
import os
import stat

from application_profile import PROFILE


class SlotError(Exception):
    pass


def acquire_slot():
    """Return a locked FD. Close it without LOCK_UN after passing it on."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not os.path.isabs(runtime):
        raise SlotError("安全なランタイムディレクトリを確認できません。")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    opened = []
    runtime_fd = directory_fd = None
    try:
        runtime_fd = os.open(runtime, directory_flags)
        info = os.fstat(runtime_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise SlotError("ランタイムディレクトリの所有者または権限が不正です。")
        try:
            os.mkdir(PROFILE.validation_slots_name, 0o700, dir_fd=runtime_fd)
        except FileExistsError:
            pass
        directory_fd = os.open(PROFILE.validation_slots_name, directory_flags, dir_fd=runtime_fd)
        info = os.fstat(directory_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise SlotError("検証スロットのディレクトリが不正です。")
        for index in range(4):
            name = f"slot-{index}.lock"
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=directory_fd)
            opened.append(fd)
            info = os.fstat(fd)
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
                raise SlotError("検証スロットのファイルが不正です。")
        for fd in opened:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            opened.remove(fd)
            return fd
        raise SlotError("検証スロットがすべて使用中です。")
    except OSError as error:
        raise SlotError(f"検証スロットを利用できません: {error}") from error
    finally:
        for fd in opened:
            os.close(fd)
        if directory_fd is not None:
            os.close(directory_fd)
        if runtime_fd is not None:
            os.close(runtime_fd)
