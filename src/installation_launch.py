"""Experimental read-only launch verification, independent of the installer.

The returned runtime is valid only while the context and its shared lock are
held. This module is not a production launcher or a recovery mechanism.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

import installation_paths
import installation_registry


class LaunchError(Exception):
    pass


MARKER = '.dpane-isolated-install.json'
VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _same(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _directory(parent, name):
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022
                or not _same(info, os.stat(name, dir_fd=parent, follow_symlinks=False))):
            raise LaunchError('ディレクトリの所有者・権限または実体が不正です')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _file(parent, name, *, limit=None):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or not _same(info, os.stat(name, dir_fd=parent, follow_symlinks=False))):
            raise LaunchError('ファイルの種別・所有者または実体が不正です')
        digest = hashlib.sha256()
        data = bytearray() if limit is not None else None
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
            if data is not None:
                data.extend(chunk)
                if len(data) > limit:
                    raise LaunchError('管理記録が大きすぎます')
        after = os.fstat(fd)
        if (not _same(info, after)
                or (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or not _same(info, os.stat(name, dir_fd=parent, follow_symlinks=False))):
            raise LaunchError('検査中にファイルが置換されました')
        return info, digest.hexdigest(), bytes(data) if data is not None else None
    except FileNotFoundError as error:
        raise LaunchError(f'検査中にファイルが失われました ({name}): {error}') from error
    finally:
        os.close(fd)


def _json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result
    try:
        return json.loads(data, object_pairs_hook=unique)
    except (ValueError, UnicodeError, TypeError) as error:
        raise LaunchError('管理記録が不正です') from error


def _marker(directory):
    info, _, data = _file(directory, MARKER, limit=1024 * 1024)
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise LaunchError('管理記録の権限が不正です')
    return _json(data)


def _manifest(directory, *, source=False):
    result = {}
    def scan(fd, prefix=''):
        names = sorted(os.listdir(fd))
        for name in names:
            relative = prefix + name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if source:
                    child = os.open(name, DIR_FLAGS, dir_fd=fd)
                    try:
                        current = os.fstat(child)
                        mode = stat.S_IMODE(current.st_mode)
                        if (current.st_uid != os.getuid() or mode & 0o002
                                or not _same(current, info)):
                            raise LaunchError('配布元ディレクトリの所有者または権限が不正です')
                        if mode & 0o020:
                            installation_paths._check_shared_group(child, current)
                    except BaseException:
                        os.close(child)
                        raise
                else:
                    child = _directory(fd, name)
                try:
                    current = os.fstat(child)
                    result[relative + '/'] = {'type': 'directory', 'mode': 0o700 if source else stat.S_IMODE(current.st_mode)}
                    scan(child, relative + '/')
                    if not _same(current, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                        raise LaunchError('検査中にディレクトリが置換されました')
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                current, digest, _ = _file(fd, name)
                result[relative] = {'type': 'file', 'mode': stat.S_IMODE(current.st_mode), 'sha256': digest}
            else:
                raise LaunchError('配置対象に不正な項目があります')
        if names != sorted(os.listdir(fd)):
            raise LaunchError('検査中にディレクトリの内容が変更されました')
    scan(directory)
    return result


def _version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value) or value.endswith('.staging'):
        raise LaunchError('版名が不正です')
    return value


def _record(handle, name, destination):
    value = _json(handle.read(name)[0])
    if (not isinstance(value, dict)
            or set(value) != {'schema', 'operation', 'version', 'destination', 'details'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['destination'] != destination
            or value['operation'] not in ('install', 'uninstall', 'prune')
            or not isinstance(value['details'], dict)):
        raise LaunchError('操作記録が不正です')
    if value['operation'] in ('install', 'prune'):
        _version(value['version'])
    elif value['version'] is not None:
        raise LaunchError('操作記録が不正です')
    return value


def _validate_version(versions, name):
    _version(name)
    fd = _directory(versions, name)
    try:
        record = _marker(fd)
        if (not isinstance(record, dict) or set(record) != {'schema', 'version', 'files'}
                or type(record['schema']) is not int or record['schema'] != 1
                or record['version'] != name or not isinstance(record['files'], dict)):
            raise LaunchError('配置済み版の管理記録が不正です')
        files = _manifest(fd)
        files.pop(MARKER, None)
        if files != record['files']:
            raise LaunchError('配置済み版が変更されています')
        return record['files']
    finally:
        os.close(fd)


def validate_install_candidate(destination, version, expected_files):
    """Check a staged test installation before publishing its operation record."""
    _version(version)
    root = os.open(destination, DIR_FLAGS)
    try:
        info = os.fstat(root)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise LaunchError('配置先の所有者または権限が不正です')
        marker = _marker(root)
        if (marker != {'schema': 1, 'kind': 'isolated-install'}
                or type(marker.get('schema')) is not int
                or set(os.listdir(root)) != {MARKER, 'versions', 'current'}
                or os.readlink('current', dir_fd=root) != 'versions/' + version):
            raise LaunchError('確定前の配置先が不正です')
        versions = _directory(root, 'versions')
        try:
            names = set(os.listdir(versions))
            if version not in names:
                raise LaunchError('確定前の稼働版がありません')
            for name in sorted(names):
                files = _validate_version(versions, name)
                if name == version and files != expected_files:
                    raise LaunchError('確定前の配置と操作記録が一致しません')
            if (names != set(os.listdir(versions))
                    or not _same(os.fstat(versions),
                                 os.stat('versions', dir_fd=root, follow_symlinks=False))
                    or not _same(info, os.stat(destination, follow_symlinks=False))
                    or os.readlink('current', dir_fd=root) != 'versions/' + version):
                raise LaunchError('確定前に配置先が変更されました')
        finally:
            os.close(versions)
    finally:
        os.close(root)


@contextmanager
def verified_runtime(destination):
    """Lock and verify a test-format installation without creating paths."""
    raw = os.fspath(destination)
    if (not isinstance(raw, str) or not raw.startswith('/') or '\0' in raw
            or any(part == '..' for part in raw.split('/')) or Path(raw).name in ('', '.', '..')):
        raise LaunchError('配置先が不正です')
    logical = Path(raw)
    destination_text = str(logical.absolute())
    entered = False
    try:
        with installation_registry.acquire(shared=True) as handle:
            parent = installation_paths.open_existing_directory(logical.parent)
            try:
                def check_parent():
                    installation_paths.verify_directory_path(logical.parent, parent)
                check_parent()
                names = handle.names()
                committed = _record(handle, 'operation.committed', destination_text)
                pending = (_record(handle, 'operation.pending', destination_text)
                           if 'operation.pending' in names else None)
                if committed['operation'] != 'install' or (pending and pending['operation'] != 'prune'):
                    raise LaunchError('未完了または未配置の操作記録があります')
                root = _directory(parent, logical.name)
                try:
                    if set(os.listdir(root)) != {MARKER, 'versions', 'current'}:
                        raise LaunchError('配置先に想定外または不足した項目があります')
                    root_marker = _marker(root)
                    if (root_marker != {'schema': 1, 'kind': 'isolated-install'}
                            or type(root_marker.get('schema')) is not int):
                        raise LaunchError('配置先の管理記録が不正です')
                    target = os.readlink('current', dir_fd=root)
                    parts = target.split('/')
                    if len(parts) != 2 or parts[0] != 'versions':
                        raise LaunchError('稼働版リンクが不正です')
                    active = _version(parts[1])
                    if committed['version'] != active or (pending and pending['version'] == active):
                        raise LaunchError('完了記録と稼働版が一致しません')
                    versions = _directory(root, 'versions')
                    try:
                        version_names = set(os.listdir(versions))
                        if active not in version_names:
                            raise LaunchError('稼働版がありません')
                        for name in sorted(version_names):
                            if pending and name == pending['version']:
                                continue
                            files = _validate_version(versions, name)
                            if name == active and files != committed['details']:
                                raise LaunchError('完了記録と稼働版の内容が一致しません')
                        if (version_names != set(os.listdir(versions))
                                or not _same(os.fstat(versions),
                                             os.stat('versions', dir_fd=root, follow_symlinks=False))
                                or os.readlink('current', dir_fd=root) != target):
                            raise LaunchError('検査中に配置先が変更されました')
                        handle.validate()
                        check_parent()
                        if not _same(os.fstat(root), os.stat(logical.name, dir_fd=parent, follow_symlinks=False)):
                            raise LaunchError('配置先が置換されました')
                        entered = True
                        yield Path('/proc/self/fd') / str(versions) / active
                    finally:
                        os.close(versions)
                finally:
                    os.close(root)
            finally:
                os.close(parent)
    except (OSError, installation_paths.InstallationPathError,
            installation_registry.RegistryError) as error:
        if entered:
            raise
        raise LaunchError(f'起動検証を停止しました: {error}') from error
