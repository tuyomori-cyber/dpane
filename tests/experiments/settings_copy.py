"""Test-only, explicit settings copy into an existing private directory.

The caller must coordinate application access. Failures retain partial output;
this helper is not connected to the installer or a user-facing command.
"""
import json
import os
from pathlib import Path
import stat

import installation_paths
import keybindings


class SettingsCopyError(Exception):
    pass


FILES = ('settings.json', 'bookmarks.json', 'keybindings.json')
LIMIT = 1024 * 1024


def _parse(data):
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
        raise SettingsCopyError('設定形式を読み取れません') from error


def _validate(name, data):
    value = _parse(data)
    if not isinstance(value, dict):
        raise SettingsCopyError('設定はオブジェクトである必要があります')
    if name == 'settings.json':
        scales = {'scale', 'uiScale', 'paneScale'}
        booleans = {'showHiddenEntries', 'showShortcutHints'}
        ranges = {'startupPaneCount': (1, 4), 'maxVisiblePanes': (0, 999), 'sidebarWidth': (140, 4000)}
        if set(value) - scales - booleans - ranges.keys():
            raise SettingsCopyError('未対応の表示設定があります')
        for key, item in value.items():
            if key in scales and (type(item) is not int or not 70 <= item <= 150 or item % 10):
                raise SettingsCopyError('表示倍率が不正です')
            if key in booleans and type(item) is not bool:
                raise SettingsCopyError('表示設定が不正です')
            if key in ranges and (type(item) is not int or not ranges[key][0] <= item <= ranges[key][1]):
                raise SettingsCopyError('表示設定の範囲が不正です')
    elif name == 'bookmarks.json':
        if (set(value) != {'version', 'bookmarks'} or type(value['version']) is not int
                or value['version'] != 1 or not isinstance(value['bookmarks'], list)):
            raise SettingsCopyError('ブックマークの形式が不正です')
        for item in value['bookmarks']:
            if (not isinstance(item, dict) or set(item) != {'path'} or not isinstance(item['path'], str)
                    or not Path(item['path']).is_absolute() or '\0' in item['path']):
                raise SettingsCopyError('ブックマークのパスが不正です')
    elif name == 'keybindings.json':
        if set(value) - keybindings.DEFAULTS.keys():
            raise SettingsCopyError('未知のショートカットがあります')
        try:
            bindings = {**keybindings.DEFAULTS, **{key: keybindings.normalize(item) for key, item in value.items()}}
        except ValueError as error:
            raise SettingsCopyError('ショートカットが不正です') from error
        if (len(set(bindings.values())) != len(bindings)
                or set(bindings.values()) & {'Ctrl+C', 'Ctrl+X', 'Ctrl+V', 'Shift+Tab'}):
            raise SettingsCopyError('ショートカットが重複しています')
    else:
        raise SettingsCopyError('許可されていない設定です')


def _read_file(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o022):
            raise SettingsCopyError('コピー元の種別・所有者・権限が不正です')
        with os.fdopen(os.dup(fd), 'rb') as stream:
            data = stream.read(LIMIT + 1)
        after = os.fstat(fd)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (len(data) > LIMIT or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                or (info.st_mode, info.st_uid, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                != (after.st_mode, after.st_uid, after.st_nlink, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or (after.st_mode, after.st_uid, after.st_nlink, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (named.st_mode, named.st_uid, named.st_nlink, named.st_size, named.st_mtime_ns, named.st_ctime_ns)):
            raise SettingsCopyError('コピー元が不正または読込中に変更されました')
        return data
    finally:
        os.close(fd)


def copy_settings(source, destination):
    """Copy all present allowlisted files after validation; never replace a target."""
    source_fd = installation_paths.open_existing_directory(source)
    target_fd = None
    try:
        target_fd = installation_paths.open_existing_directory(destination)
        source_info, target_info = os.fstat(source_fd), os.fstat(target_fd)
        if (source_info.st_dev, source_info.st_ino) == (target_info.st_dev, target_info.st_ino):
            raise SettingsCopyError('コピー元と先が同じです')
        files = {}
        for name in FILES:
            try:
                data = _read_file(source_fd, name)
            except FileNotFoundError:
                continue
            _validate(name, data)
            files[name] = data
            try:
                os.stat(name, dir_fd=target_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise SettingsCopyError(f'コピー先に既存ファイルがあります: {name}')
        for name, data in files.items():
            installation_paths.verify_directory_path(source, source_fd)
            installation_paths.verify_directory_path(destination, target_fd)
            if _read_file(source_fd, name) != data:
                raise SettingsCopyError('コピー元が変更されました')
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=target_fd)
            try:
                with os.fdopen(os.dup(fd), 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(target_fd)
        installation_paths.verify_directory_path(destination, target_fd)
        return tuple(files)
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(source_fd)
