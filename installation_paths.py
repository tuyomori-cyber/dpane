"""Fixed per-user installation management location; creates no files."""
import os
from pathlib import Path
import pwd


class InstallationPathError(Exception):
    pass


def management_directory():
    """Use the account database home, independently of HOME and XDG settings."""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as error:
        raise InstallationPathError('ユーザーのホームを取得できません') from error
    if not isinstance(home, str) or not home or not Path(home).is_absolute() or '\0' in home:
        raise InstallationPathError('ユーザーのホームが不正です')
    return Path(home) / '.local' / 'state' / 'dpane-installation'


def open_management_directory():
    """Open an existing fixed location without following its descendant links.

    This only validates and opens a directory; it neither creates nor adopts it.
    The returned descriptor belongs to the caller. Ancestors of the account
    home and changes after this check remain outside this function's guarantee.
    """
    import stat

    directory = management_directory()
    home = directory.parents[2]
    fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(home, flags)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise InstallationPathError('ホームの所有者または権限が不正です')
        for name in ('.local', 'state', 'dpane-installation'):
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            if info.st_uid != os.getuid() or mode & 0o022 or (name == 'dpane-installation' and mode != 0o700):
                raise InstallationPathError('管理領域の所有者または権限が不正です')
        result = fd
        fd = None
        return result
    except OSError as error:
        raise InstallationPathError(f'管理領域を開けません: {error}') from error
    finally:
        if fd is not None:
            os.close(fd)
