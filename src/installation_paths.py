"""Fixed per-user installation management location; creates no files."""
import os
from pathlib import Path
import errno
import grp
import pwd
import stat
import struct
from typing import NamedTuple


class InstallationPathError(Exception):
    pass


class InstallationDirectoryAbsent(InstallationPathError):
    """A component was absent when opened under a verified parent."""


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


def release_shared_paths():
    """The account-relative shared ancestors, never the private installation."""
    home = release_layout().home
    return tuple(str(home / path) for path in ('.local', '.local/lib', '.local/lib/dpane',
                                                '.local/bin', '.local/state'))


def _check_access_acl(fd):
    try:
        acl = os.getxattr(fd, 'system.posix_acl_access')
    except OSError as error:
        if error.errno == errno.ENODATA:
            return
        raise InstallationPathError(f'アクセスACLを確認できません: {error}') from error
    if (len(acl) < 4 or (len(acl) - 4) % 8
            or struct.unpack_from('<I', acl)[0] != 2):
        raise InstallationPathError('アクセスACLが不正です')
    for offset in range(4, len(acl), 8):
        tag, _permissions, _identifier = struct.unpack_from('<HHI', acl, offset)
        if tag in (2, 8):
            raise InstallationPathError('拡張アクセスACLを使用できません')
        if tag not in (1, 4, 16, 32):
            raise InstallationPathError('アクセスACLが未対応です')


def _check_shared_group(fd, info):
    """Accept only a locally identifiable user-private writable group.

    NSS enumeration cannot prove that no unenumerated remote principal exists;
    callers must keep using pinned descriptors and conflict checks.
    """
    try:
        _check_access_acl(fd)
        group = grp.getgrgid(info.st_gid)
        for name in group.gr_mem:
            if pwd.getpwnam(name).pw_uid != os.getuid():
                raise InstallationPathError('共有親のグループに別の利用者がいます')
        if any(account.pw_gid == info.st_gid and account.pw_uid != os.getuid()
               for account in pwd.getpwall()):
            raise InstallationPathError('共有親のグループに別の利用者がいます')
        after = os.fstat(fd)
        if ((after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid, after.st_ctime_ns)
                != (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_ctime_ns)):
            raise InstallationPathError('共有親の所有者または権限が検査中に変更されました')
    except (OSError, KeyError, ValueError) as error:
        raise InstallationPathError(f'共有親のACLまたはグループを確認できません: {error}') from error


def open_existing_directory(path, *, shared_paths=()):
    """Open an absolute directory path without traversing links.

    Existing ancestors must be owned by root or the user and not writable by
    others, except root-owned sticky directories such as /tmp. The final
    directory must be user-owned. Explicitly listed shared paths may be
    group-writable only after the separate group and access-ACL checks. This
    creates nothing and cannot guarantee that paths remain unchanged later.
    """
    try:
        value = os.fspath(path)
    except TypeError as error:
        raise InstallationPathError('ディレクトリパスが不正です') from error
    if (not isinstance(value, str) or not value.startswith('/') or '\0' in value
            or any(part == '..' for part in value.split('/'))):
        raise InstallationPathError('絶対ディレクトリパスが必要です')
    parts = [part for part in value.split('/') if part not in ('', '.')]
    if (not isinstance(shared_paths, (tuple, list, set, frozenset))
            or any(not isinstance(item, str) or not item.startswith('/')
                   or os.path.normpath(item) != item or '\0' in item for item in shared_paths)):
        raise InstallationPathError('共有親の指定が不正です')
    shared_paths = frozenset(shared_paths)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = None
    try:
        fd = os.open('/', flags)
        def check(info, final, current, current_fd):
            mode = stat.S_IMODE(info.st_mode)
            sticky_root = info.st_uid == 0 and bool(mode & stat.S_ISVTX)
            shared_group = (current in shared_paths and info.st_uid == os.getuid()
                            and bool(mode & 0o020) and not mode & 0o002)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or (mode & 0o022 and not shared_group and not (sticky_root and not final))
                    or (final and info.st_uid != os.getuid())):
                raise InstallationPathError('ディレクトリの所有者または権限が不正です')
            if shared_group:
                _check_shared_group(current_fd, info)
        check(os.fstat(fd), not parts, '/', fd)
        current = ''
        for index, name in enumerate(parts):
            try:
                child = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError as error:
                raise InstallationDirectoryAbsent(f'ディレクトリがありません: {current}/{name}') from error
            try:
                info = os.fstat(child)
                current += '/' + name
                check(info, index == len(parts) - 1, current, child)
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


def create_child_directory(parent_fd, name, *, allow_existing=False,
                           shared_parent=False, shared_child=False):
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
        parent_mode = stat.S_IMODE(parent.st_mode)
        permitted_parent = (shared_parent and parent.st_uid == os.getuid()
                            and bool(parent_mode & 0o020) and not parent_mode & 0o002)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or (parent_mode & 0o022 and not permitted_parent)):
            raise InstallationPathError('親ディレクトリの所有者または権限が不正です')
        if permitted_parent:
            _check_shared_group(parent_fd, parent)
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
        child_mode = stat.S_IMODE(info.st_mode)
        permitted_child = (not created and shared_child and info.st_uid == os.getuid()
                           and bool(child_mode & 0o020) and not child_mode & 0o002)
        if (info.st_uid != os.getuid() or (child_mode & 0o022 and not permitted_child)
                or (created and stat.S_IMODE(info.st_mode) != 0o700)):
            raise InstallationPathError('子ディレクトリの所有者または権限が不正です')
        if permitted_child:
            _check_shared_group(fd, info)
        elif created and shared_parent:
            _check_access_acl(fd)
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


def verify_directory_path(path, expected_fd, *, shared_paths=()):
    """Reopen a checked path and compare it to an already pinned directory."""
    current = (open_existing_directory(path, shared_paths=shared_paths)
               if shared_paths else open_existing_directory(path))
    try:
        expected, actual = os.fstat(expected_fd), os.fstat(current)
        if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
            raise InstallationPathError('親ディレクトリが置換されました')
    finally:
        os.close(current)


def open_release_directory(path):
    """Open a release path while checking only its designated shared ancestors."""
    return open_existing_directory(path, shared_paths=release_shared_paths())


def open_source_directory(path):
    """Open a caller-selected source with checked user-owned group ancestors."""
    value = os.fspath(path)
    if (not isinstance(value, str) or not os.path.isabs(value) or '\0' in value
            or any(part == '..' for part in value.split('/'))):
        raise InstallationPathError('配布元のパスが不正です')
    current = Path(value)
    shared = []
    while current != current.parent:
        shared.append(str(current))
        current = current.parent
    return open_existing_directory(path, shared_paths=shared)


def verify_release_directory_path(path, expected_fd):
    verify_directory_path(path, expected_fd, shared_paths=release_shared_paths())


def xdg_shared_paths(path):
    """Allow the explicitly selected XDG directory and its immediate parent."""
    value = os.fspath(path)
    if (not isinstance(value, str) or not os.path.isabs(value) or '\0' in value
            or os.path.normpath(value) != value):
        raise InstallationPathError('XDGディレクトリのパスが不正です')
    return (*release_shared_paths(), os.path.dirname(value), value)


def open_xdg_directory(path):
    return open_existing_directory(path, shared_paths=xdg_shared_paths(path))


def verify_xdg_directory_path(path, expected_fd):
    verify_directory_path(path, expected_fd, shared_paths=xdg_shared_paths(path))


def prepare_shared_directories(base, names, *, shared_paths=()):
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
    fd = open_existing_directory(base, shared_paths=shared_paths)
    current = base
    def verify(path, descriptor):
        if shared_paths:
            verify_directory_path(path, descriptor, shared_paths=shared_paths)
        else:
            verify_directory_path(path, descriptor)
    try:
        for name in names:
            verify(current, fd)
            child_path = os.path.join(current, name)
            child, _ = create_child_directory(fd, name, allow_existing=True,
                                               shared_parent=current in shared_paths,
                                               shared_child=child_path in shared_paths)
            try:
                # An existing entry may have been created by a failed or
                # concurrent bootstrap whose parent sync did not complete.
                os.fsync(child)
                os.fsync(fd)
                verify(current, fd)
                verify(child_path, child)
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
        shared = release_shared_paths()
        parent_fd = prepare_shared_directories(layout.home, ('.local', 'lib', 'dpane'), shared_paths=shared)
        forwarder_fd = prepare_shared_directories(layout.home, ('.local', 'bin'), shared_paths=shared)
        verify_directory_path(layout.parent, parent_fd, shared_paths=shared)
        verify_directory_path(layout.forwarder_dir, forwarder_fd, shared_paths=shared)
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
