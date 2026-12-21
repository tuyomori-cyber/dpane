"""Validated, explicit transfer of the supported Dpane settings files."""
import json
import os
from pathlib import Path
import stat

import installation_paths
import keybindings


class SettingsError(ValueError):
    pass


FILES = ('settings.json', 'bookmarks.json', 'keybindings.json')
LIMIT = 1024 * 1024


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
        raise SettingsError('設定形式を読み取れません') from error


def _validate(name, data):
    value = _json(data)
    if not isinstance(value, dict):
        raise SettingsError('設定はオブジェクトである必要があります')
    if name == 'settings.json':
        scales = {'scale', 'uiScale', 'paneScale'}
        booleans = {'showHiddenEntries', 'showShortcutHints'}
        ranges = {'startupPaneCount': (1, 4), 'maxVisiblePanes': (0, 999), 'sidebarWidth': (140, 4000)}
        if set(value) - scales - booleans - ranges.keys():
            raise SettingsError('未対応の表示設定があります')
        for key, item in value.items():
            if key in scales and (type(item) is not int or not 70 <= item <= 150 or item % 10):
                raise SettingsError('表示倍率が不正です')
            if key in booleans and type(item) is not bool:
                raise SettingsError('表示設定が不正です')
            if key in ranges and (type(item) is not int or not ranges[key][0] <= item <= ranges[key][1]):
                raise SettingsError('表示設定の範囲が不正です')
    elif name == 'bookmarks.json':
        if (set(value) != {'version', 'bookmarks'} or type(value['version']) is not int
                or value['version'] != 1 or not isinstance(value['bookmarks'], list)):
            raise SettingsError('ブックマークの形式が不正です')
        for item in value['bookmarks']:
            if (not isinstance(item, dict) or set(item) != {'path'} or not isinstance(item['path'], str)
                    or not Path(item['path']).is_absolute() or '\0' in item['path']):
                raise SettingsError('ブックマークのパスが不正です')
    elif name == 'keybindings.json':
        if set(value) - keybindings.DEFAULTS.keys():
            raise SettingsError('未知のショートカットがあります')
        try:
            bindings = {**keybindings.DEFAULTS,
                        **{key: keybindings.normalize(item) for key, item in value.items()}}
        except ValueError as error:
            raise SettingsError('ショートカットが不正です') from error
        if (len(set(bindings.values())) != len(bindings)
                or set(bindings.values()) & {'Ctrl+C', 'Ctrl+X', 'Ctrl+V', 'Shift+Tab'}):
            raise SettingsError('ショートカットが重複しています')
    else:
        raise SettingsError('許可されていない設定です')


def _read(directory, name, *, allow_group_write=False):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        before = os.fstat(fd)
        mode = stat.S_IMODE(before.st_mode)
        shared_group = allow_group_write and bool(mode & 0o020) and not mode & 0o002
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1
                or (mode & 0o022 and not shared_group)):
            raise SettingsError('設定ファイルの種別・所有者・権限が不正です')
        if shared_group:
            try:
                installation_paths._check_shared_group(fd, before)
            except installation_paths.InstallationPathError as error:
                raise SettingsError(f'設定ファイルのアクセス条件を確認できません: {error}') from error
        data = os.read(fd, LIMIT + 1)
        after = os.fstat(fd)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        identity = lambda info: (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                                 info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if len(data) > LIMIT or identity(before) != identity(after) or identity(after) != identity(named):
            raise SettingsError('設定ファイルが読込み中に変更されました')
        _validate(name, data)
        return data
    except FileNotFoundError as error:
        raise SettingsError(f'設定ファイルが読込み中に失われました ({name}): {error}') from error
    finally:
        os.close(fd)


def _open_destination(path):
    path = Path(path)
    if path.name != 'dpane' or not path.is_absolute():
        raise SettingsError('設定先が不正です')
    try:
        return installation_paths.open_xdg_directory(path)
    except installation_paths.InstallationPathError as error:
        if not isinstance(error, installation_paths.InstallationDirectoryAbsent):
            raise SettingsError(f'設定先を開けません ({path}): {error}') from error
    parent = installation_paths.open_xdg_directory(path.parent)
    try:
        fd, _ = installation_paths.create_child_directory(parent, 'dpane', allow_existing=False,
                                                           shared_parent=True)
        return fd
    except installation_paths.InstallationPathError as error:
        raise SettingsError(f'設定先を作成できません: {error}') from error
    finally:
        os.close(parent)


def validate_existing(directory):
    """Check documented legacy forms before update; an absent directory is valid."""
    directory = Path(directory)
    shared = (*installation_paths.release_shared_paths(), str(directory.parent), str(directory))
    try:
        fd = installation_paths.open_existing_directory(directory, shared_paths=shared)
    except installation_paths.InstallationPathError as error:
        if isinstance(error, installation_paths.InstallationDirectoryAbsent):
            return ()
        raise SettingsError(f'設定先を開けません ({directory}): {error}') from error
    try:
        found = []
        try:
            installation_paths.verify_directory_path(directory, fd, shared_paths=shared)
        except installation_paths.InstallationPathError as error:
            raise SettingsError(f'設定先が変更されました: {error}') from error
        for name in FILES:
            try:
                _read(fd, name, allow_group_write=True)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise SettingsError(f'設定ファイルを確認できません: {error}') from error
            found.append(name)
        try:
            installation_paths.verify_directory_path(directory, fd, shared_paths=shared)
        except installation_paths.InstallationPathError as error:
            raise SettingsError(f'設定先が変更されました: {error}') from error
        return tuple(found)
    finally:
        os.close(fd)


def copy_explicit(source, destination):
    """Copy allowlisted files once; existing or partial output is retained."""
    source_fd = installation_paths.open_xdg_directory(source)
    destination_fd = None
    try:
        destination_fd = _open_destination(destination)
        if (os.fstat(source_fd).st_dev, os.fstat(source_fd).st_ino) == (os.fstat(destination_fd).st_dev,
                                                                          os.fstat(destination_fd).st_ino):
            raise SettingsError('コピー元と先が同じです')
        values = {}
        for name in FILES:
            try:
                values[name] = _read(source_fd, name, allow_group_write=True)
            except FileNotFoundError:
                continue
            try:
                os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise SettingsError(f'コピー先に既存ファイルがあります: {name}')
        for name, data in values.items():
            installation_paths.verify_xdg_directory_path(source, source_fd)
            installation_paths.verify_xdg_directory_path(destination, destination_fd)
            if _read(source_fd, name, allow_group_write=True) != data:
                raise SettingsError('コピー元が変更されました')
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=destination_fd)
            try:
                installation_paths._check_access_acl(fd)
                remaining = memoryview(data)
                while remaining:
                    written = os.write(fd, remaining)
                    if written <= 0:
                        raise SettingsError('設定を完全に書き込めません')
                    remaining = remaining[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(destination_fd)
        installation_paths.verify_xdg_directory_path(destination, destination_fd)
        return tuple(values)
    finally:
        if destination_fd is not None:
            os.close(destination_fd)
        os.close(source_fd)
