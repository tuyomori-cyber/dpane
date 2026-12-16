"""Fixed per-user installation management location; creates no files."""
import os
from pathlib import Path
import pwd
import stat
from typing import NamedTuple


class InstallationPathError(Exception):
    pass


class ReleaseLayout(NamedTuple):
    """Fixed account-relative paths; deriving them does not create anything."""
    home: Path
    parent: Path
    forwarder_dir: Path
    management: Path


def release_layout():
    """Resolve the candidate release layout from the account database only."""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as error:
        raise InstallationPathError('ユーザーのホームを取得できません') from error
    if (not isinstance(home, str) or not home or not os.path.isabs(home) or '\0' in home
            or any(part == '..' for part in home.split('/'))):
        raise InstallationPathError('ユーザーのホームが不正です')
    home = Path(home)
    return ReleaseLayout(home, home / '.local/lib/dpane', home / '.local/bin',
                         home / '.local/state/dpane-installation')


def open_existing_directory(path):
    """Open an absolute directory path without traversing links.

    Existing ancestors must be owned by root or the user and not writable by
    others, except root-owned sticky directories such as /tmp. The final
    directory must be user-owned and not writable by others. This function
    creates nothing and does not guarantee paths above the returned descriptor
    remain unchanged after the checks.
    """
    try:
        value = os.fspath(path)
    except TypeError as error:
        raise InstallationPathError('ディレクトリパスが不正です') from error
    if (not isinstance(value, str) or not value.startswith('/') or '\0' in value
            or any(part == '..' for part in value.split('/'))):
        raise InstallationPathError('絶対ディレクトリパスが必要です')
    parts = [part for part in value.split('/') if part not in ('', '.')]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = None
    try:
        fd = os.open('/', flags)
        def check(info, final):
            mode = stat.S_IMODE(info.st_mode)
            sticky_root = info.st_uid == 0 and bool(mode & stat.S_ISVTX)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or (mode & 0o022 and not (sticky_root and not final))
                    or (final and info.st_uid != os.getuid())):
                raise InstallationPathError('ディレクトリの所有者または権限が不正です')
        check(os.fstat(fd), not parts)
        for index, name in enumerate(parts):
            child = os.open(name, flags, dir_fd=fd)
            try:
                info = os.fstat(child)
                check(info, index == len(parts) - 1)
                named = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                    raise InstallationPathError('ディレクトリが置換されました')
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        result, fd = fd, None
        return result
    except OSError as error:
        raise InstallationPathError(f'ディレクトリを開けません: {error}') from error
    finally:
        if fd is not None:
            os.close(fd)


def create_child_directory(parent_fd, name, *, allow_existing=False):
    """Create a private child via an already verified parent descriptor.

    Existing children are accepted only when explicitly requested. Failures
    preserve any created entry; a managed root must not be retried as existing.
    The caller owns the returned descriptor and must retain/validate its parent.
    """
    if (not isinstance(name, str) or name in ('', '.', '..') or '/' in name or '\0' in name):
        raise InstallationPathError('ディレクトリ名が不正です')
    fd = None
    try:
        parent = os.fstat(parent_fd)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or stat.S_IMODE(parent.st_mode) & 0o022):
            raise InstallationPathError('親ディレクトリの所有者または権限が不正です')
        created = False
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            if not allow_existing:
                raise
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=parent_fd)
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022
                or (created and stat.S_IMODE(info.st_mode) != 0o700)):
            raise InstallationPathError('子ディレクトリの所有者または権限が不正です')
        named = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
            raise InstallationPathError('子ディレクトリが置換されました')
        if created:
            os.fsync(fd)
            os.fsync(parent_fd)
            current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                raise InstallationPathError('同期中に子ディレクトリが置換されました')
        result, fd = fd, None
        return result, created
    except OSError as error:
        raise InstallationPathError(f'子ディレクトリを作成できません: {error}') from error
    finally:
        if fd is not None:
            os.close(fd)


def verify_directory_path(path, expected_fd):
    """Reopen a checked path and compare it to an already pinned directory."""
    current = open_existing_directory(path)
    try:
        expected, actual = os.fstat(expected_fd), os.fstat(current)
        if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
            raise InstallationPathError('親ディレクトリが置換されました')
    finally:
        os.close(current)


def prepare_shared_directories(base, names):
    """Prepare shared ancestors, not a Dpane-owned or removable directory.

    ``base`` must already exist and pass the full path check. The returned
    descriptor belongs to the caller. Creation history is intentionally not
    returned as authority to manage or delete any directory. This bootstrap
    has no installation lock; callers must use exclusive creation and the
    installation foundation before creating managed objects.
    """
    if not isinstance(names, (tuple, list)) or not names:
        raise InstallationPathError('作成する共有ディレクトリ名が必要です')
    if any(not isinstance(name, str) or name in ('', '.', '..')
           or '/' in name or '\0' in name for name in names):
        raise InstallationPathError('ディレクトリ名が不正です')
    base = os.fspath(base)
    fd = open_existing_directory(base)
    current = base
    try:
        for name in names:
            verify_directory_path(current, fd)
            child, _ = create_child_directory(fd, name, allow_existing=True)
            try:
                # An existing entry may have been created by a failed or
                # concurrent bootstrap whose parent sync did not complete.
                os.fsync(child)
                os.fsync(fd)
                verify_directory_path(current, fd)
                verify_directory_path(os.path.join(current, name), child)
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
            current = os.path.join(current, name)
        result, fd = fd, None
        return result
    except OSError as error:
        raise InstallationPathError(f'共有ディレクトリを準備できません: {error}') from error
    finally:
        if fd is not None:
            os.close(fd)


def prepare_release_parents():
    """Prepare non-owned release parent directories and return pinned FDs.

    Neither the returned directories nor their unrelated contents may be
    removed on the basis of this preparation. Managed entry and runtime names
    must still be created exclusively under the installation registry lock.
    """
    layout = release_layout()
    parent_fd = forwarder_fd = None
    try:
        parent_fd = prepare_shared_directories(layout.home, ('.local', 'lib', 'dpane'))
        forwarder_fd = prepare_shared_directories(layout.home, ('.local', 'bin'))
        verify_directory_path(layout.parent, parent_fd)
        verify_directory_path(layout.forwarder_dir, forwarder_fd)
        result = parent_fd, forwarder_fd
        parent_fd = forwarder_fd = None
        return result
    finally:
        for fd in (parent_fd, forwarder_fd):
            if fd is not None:
                os.close(fd)


def management_directory():
    """Use the account database home, independently of HOME and XDG settings."""
    return release_layout().management


def initial_config_directory():
    """Choose a candidate once; the installer must persist and validate it.

    Relative or empty XDG values are ignored. The fallback is the account
    database home, not the caller's HOME. This function does not create paths.
    """
    xdg = os.environ.get('XDG_CONFIG_HOME', '')
    if xdg and os.path.isabs(xdg):
        if '\0' in xdg or any(part == '..' for part in xdg.split('/')):
            raise InstallationPathError('XDG設定ディレクトリが不正です')
        return Path(xdg) / 'dpane'
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError as error:
        raise InstallationPathError('ユーザーのホームを取得できません') from error
    if (not isinstance(home, str) or not home or not os.path.isabs(home) or '\0' in home
            or any(part == '..' for part in home.split('/'))):
        raise InstallationPathError('ユーザーのホームが不正です')
    return Path(home) / '.config' / 'dpane'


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
