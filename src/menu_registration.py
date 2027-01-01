"""Journalled, menu-only desktop entry for a formal installation.

All public operations require an already-held exclusive registry handle.
Partially written or unrecognized artifacts are retained for diagnosis.
"""
import hashlib
import json
import os
from pathlib import Path
import stat

import desktop_registration
import installation_launch
import installation_operation
import installation_paths
import installation_registry as registry


class MenuError(ValueError):
    pass


DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.Menu.desktop'


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _load(handle, name):
    raw = handle.read(name)
    try:
        value = json.loads(raw[0], object_pairs_hook=registry.foundation._unique_pairs)
    except (ValueError, UnicodeDecodeError) as error:
        raise MenuError('メニュー記録の形式が不正です') from error
    if not isinstance(value, dict) or raw[0] != _json(value):
        raise MenuError('メニュー記録の形式が不正です')
    return raw, value


def _content():
    layout = installation_paths.release_layout()
    return desktop_registration.formal_menu(layout.forwarder_dir / 'dpane',
                                              layout.parent / 'runtime/current/icon/window-128.png')


def _apps_path():
    value = os.environ.get('XDG_DATA_HOME', '')
    if not value or not os.path.isabs(value):
        home = os.environ.get('HOME') or str(installation_paths.release_layout().home)
        value = os.path.join(home, '.local', 'share')
    if ('\0' in value or not os.path.isabs(value) or os.path.normpath(value) != value
            or any(part in ('.', '..') for part in value.split('/'))):
        raise MenuError('XDGデータディレクトリが不正です')
    return Path(value) / 'applications'


def _prepare_apps(path):
    missing = []
    current = path
    while True:
        try:
            os.lstat(current)
            break
        except FileNotFoundError:
            if current == current.parent:
                raise MenuError('メニューの親を確認できません')
            missing.append(current.name)
            current = current.parent
        except OSError as error:
            raise MenuError(f'メニューの親を確認できません ({current}): {error}') from error
    shared = installation_paths.xdg_shared_paths(path)
    if missing:
        return installation_paths.prepare_shared_directories(current, tuple(reversed(missing)), shared_paths=shared)
    return installation_paths.open_xdg_directory(path)


def _prepare_value(directory, parent):
    info = os.fstat(parent)
    return {'schema': 1, 'desktop_id': DESKTOP_ID, 'directory': str(directory),
            'parent_identity': [info.st_dev, info.st_ino],
            'content_sha256': hashlib.sha256(_content()).hexdigest()}


def basic_marker(committed, record):
    digest = hashlib.sha256(committed).hexdigest()
    if record['operation'] == 'install' and record['previous'] is None:
        return {'schema': 1, 'install_sha256': digest}
    if (record['operation'] == 'reinstall' and isinstance(record['previous'], dict)
            and set(record['previous']) == {'sha256'}):
        return {'schema': 2, 'install_sha256': digest,
                'previous_sha256': record['previous']['sha256']}
    raise MenuError('基本導入の来歴が不正です')


def _check_pair(prepare_bytes, prepare, metadata):
    identity = metadata.get('identity')
    if (set(prepare) != {'schema', 'desktop_id', 'directory', 'parent_identity', 'content_sha256'}
            or type(prepare['schema']) is not int or prepare['schema'] != 1
            or prepare['desktop_id'] != DESKTOP_ID or not isinstance(prepare['directory'], str)
            or '\0' in prepare['directory'] or not os.path.isabs(prepare['directory'])
            or os.path.normpath(prepare['directory']) != prepare['directory']
            or Path(prepare['directory']).name != 'applications'
            or not isinstance(prepare['parent_identity'], list) or len(prepare['parent_identity']) != 2
            or any(type(x) is not int or x < 0 for x in prepare['parent_identity'])
            or prepare['content_sha256'] != hashlib.sha256(_content()).hexdigest()
            or set(metadata) != {'schema', 'prepare_sha256', 'identity'}
            or type(metadata['schema']) is not int or metadata['schema'] != 1
            or metadata['prepare_sha256'] != hashlib.sha256(prepare_bytes).hexdigest()
            or not isinstance(identity, list) or len(identity) != 3
            or any(type(x) is not int or x < 0 for x in identity) or identity[2] != 0o600):
        raise MenuError('メニュー記録が不正です')


def _validated_pair(handle):
    if handle.menu_names() != {registry.MENU_PREPARE, registry.MENU_METADATA}:
        raise MenuError('メニュー記録が揃っていません')
    prepare_raw, prepare = _load(handle, registry.MENU_PREPARE)
    metadata_raw, metadata = _load(handle, registry.MENU_METADATA)
    _check_pair(prepare_raw[0], prepare, metadata)
    return prepare_raw, prepare, metadata_raw, metadata


def _verify_target(prepare, metadata):
    apps = installation_paths.open_xdg_directory(prepare['directory'])
    try:
        info = os.fstat(apps)
        if [info.st_dev, info.st_ino] != prepare['parent_identity']:
            raise MenuError('メニューの親が置換されました')
        info, digest, _ = installation_launch._file(apps, DESKTOP_ID)
        if ([info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != metadata['identity']
                or digest != prepare['content_sha256']):
            raise MenuError('メニューの実体が記録と一致しません')
        installation_paths.verify_xdg_directory_path(prepare['directory'], apps)
    finally:
        os.close(apps)


def verify(handle):
    """Check the recorded menu and pinned parent without modifying either."""
    prepare_raw, prepare, metadata_raw, metadata = _validated_pair(handle)
    _verify_target(prepare, metadata)
    if (handle.read(registry.MENU_PREPARE) != prepare_raw
            or handle.read(registry.MENU_METADATA) != metadata_raw):
        raise MenuError('メニュー記録が変更されました')


def register(handle):
    """Create or resume only an unstarted menu operation under the lock."""
    if not handle.menu_recovery or not handle.exclusive:
        raise MenuError('メニュー登録には専用の排他ロックが必要です')
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.BASIC_PENDING}):
        raise MenuError('未完了の配置操作があります')
    layout = installation_paths.release_layout()
    committed = handle.read(registry.COMMITTED)
    record = installation_operation.parse(committed[0],
                                          parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if record['operation'] == 'uninstall':
        raise MenuError('削除済みの配置には登録できません')
    if registry.BASIC_PENDING in names:
        marker_raw, marker = _load(handle, registry.BASIC_PENDING)
        if (marker != basic_marker(committed[0], record) or record['mime_recovery'] is not None
                or handle.mime_names()):
            raise MenuError('基本導入の未完了記録が一致しません')
    import installation_install
    import mime_recovery
    parent = installation_paths.open_release_directory(layout.parent)
    try:
        forwarder = installation_paths.open_release_directory(layout.forwarder_dir)
        try:
            installer = installation_install.FormalInstaller(layout.parent, layout.parent)
            installer._uninstall_preflight(handle, layout, parent, forwarder, record)
            if handle.mime_names():
                mime_recovery.validate_for_launch(handle)
        finally:
            os.close(forwarder)
    finally:
        os.close(parent)
    names = handle.menu_names()
    if names == {registry.MENU_PREPARE, registry.MENU_METADATA}:
        verify(handle)
        return
    if names not in (set(), {registry.MENU_PREPARE}):
        raise MenuError('メニュー操作の記録が不正です')
    directory = _apps_path()
    apps = _prepare_apps(directory)
    try:
        value = _prepare_value(directory, apps)
        if not names:
            try:
                os.stat(DESKTOP_ID, dir_fd=apps, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise MenuError('同名のメニュー項目は採用しません')
            handle.create(registry.MENU_PREPARE, _json(value))
        prepare_raw, saved = _load(handle, registry.MENU_PREPARE)
        if saved != value:
            raise MenuError('メニュー準備記録が一致しません')
        installation_paths.verify_xdg_directory_path(directory, apps)
        fd = os.open(DESKTOP_ID, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=apps)
        try:
            os.fchmod(fd, 0o600)
            installation_paths._check_access_acl(fd)
            remaining = memoryview(_content())
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise MenuError('メニュー項目を完全に書き込めません')
                remaining = remaining[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        finally:
            os.close(fd)
        os.fsync(apps)
        info, digest, _ = installation_launch._file(apps, DESKTOP_ID)
        if ([info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != identity
                or digest != value['content_sha256']):
            raise MenuError('メニュー項目が作成中に変更されました')
        installation_paths.verify_xdg_directory_path(directory, apps)
        metadata = {'schema': 1, 'prepare_sha256': hashlib.sha256(prepare_raw[0]).hexdigest(),
                    'identity': identity}
        handle.create(registry.MENU_METADATA, _json(metadata))
        verify(handle)
    finally:
        os.close(apps)


def remove(handle):
    """Remove a verified menu, or resume only its recorded removal."""
    if not handle.menu_recovery or not handle.exclusive:
        raise MenuError('メニュー撤去には専用の排他ロックが必要です')
    names = handle.menu_names()
    if not names:
        return False
    if names == {registry.MENU_PREPARE, registry.MENU_METADATA}:
        verify(handle)
        _, prepare = _load(handle, registry.MENU_PREPARE)
        _, metadata = _load(handle, registry.MENU_METADATA)
        intent = {'schema': 1, 'prepare': prepare, 'metadata': metadata}
        handle.create(registry.MENU_REMOVE, _json(intent))
        names = handle.menu_names()
    if names not in ({registry.MENU_PREPARE, registry.MENU_METADATA, registry.MENU_REMOVE},
                     {registry.MENU_PREPARE, registry.MENU_REMOVE}, {registry.MENU_REMOVE}):
        raise MenuError('メニュー撤去の記録が不正です')
    intent_raw, intent = _load(handle, registry.MENU_REMOVE)
    if (set(intent) != {'schema', 'prepare', 'metadata'} or type(intent['schema']) is not int
            or intent['schema'] != 1 or not isinstance(intent['prepare'], dict)
            or not isinstance(intent['metadata'], dict)):
        raise MenuError('メニュー撤去記録が不正です')
    prepare, metadata = intent['prepare'], intent['metadata']
    _check_pair(_json(prepare), prepare, metadata)
    for name, expected in ((registry.MENU_PREPARE, prepare), (registry.MENU_METADATA, metadata)):
        if name in names and _load(handle, name)[1] != expected:
            raise MenuError('メニュー撤去記録と配置記録が一致しません')
    apps = installation_paths.open_xdg_directory(prepare['directory'])
    try:
        parent = os.fstat(apps)
        if [parent.st_dev, parent.st_ino] != prepare['parent_identity']:
            raise MenuError('メニューの親が置換されました')
        try:
            info, digest, _ = installation_launch._file(apps, DESKTOP_ID)
        except FileNotFoundError:
            info = None
        if info is not None:
            if registry.MENU_METADATA not in names:
                raise MenuError('撤去済みの場所に新しい項目があります')
            if ([info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != metadata['identity']
                    or digest != prepare['content_sha256']):
                raise MenuError('メニュー項目が置換されました')
            installation_paths.verify_xdg_directory_path(prepare['directory'], apps)
            if handle.read(registry.MENU_REMOVE) != intent_raw:
                raise MenuError('メニュー撤去記録が変更されました')
            named = os.stat(DESKTOP_ID, dir_fd=apps, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                raise MenuError('メニュー項目が置換されました')
            os.unlink(DESKTOP_ID, dir_fd=apps)
        # A previous attempt may have removed the entry but failed to sync
        # its parent. Re-sync even when it is already absent before retiring
        # the removal journal.
        try:
            os.fsync(apps)
        except OSError as error:
            raise MenuError(f'メニュー撤去先を同期できません ({prepare["directory"]}): {error}') from error
        for name in (registry.MENU_METADATA, registry.MENU_PREPARE, registry.MENU_REMOVE):
            installation_paths.verify_xdg_directory_path(prepare['directory'], apps)
            try:
                os.stat(DESKTOP_ID, dir_fd=apps, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise MenuError('撤去済みの場所に新しい項目があります')
            if handle.read(registry.MENU_REMOVE) != intent_raw:
                raise MenuError('メニュー撤去記録が変更されました')
            if name in handle.menu_names():
                handle.remove_menu(name, handle.read(name))
        return True
    finally:
        os.close(apps)
