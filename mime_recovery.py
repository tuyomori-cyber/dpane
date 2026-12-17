"""Disabled experimental recovery for the GIO MIME write target.

This module neither registers a desktop candidate nor invokes GIO.  It stores
the exact user configuration target before an explicit external GIO change,
then restores only unchanged directory-association keys.  A partial journal
is deliberately retained and blocks unrelated installation operations.
"""
import hashlib
import json
import os
import secrets
import stat

import installation_operation
import installation_paths
import installation_registry as registry
from mime_restore_plan import MimePlanError, plan_associations, _locate_all


class MimeRecoveryError(ValueError):
    pass


MAX_BYTES = 1024 * 1024
ABSENT = b'\0dpane-mimeapps-absent\0'
ENABLED = False  # Only isolated tests may temporarily enable the candidate.
DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'
CONTEXT_KEYS = ('HOME', 'XDG_CONFIG_HOME', 'XDG_CONFIG_DIRS', 'XDG_DATA_HOME',
                'XDG_DATA_DIRS', 'XDG_CURRENT_DESKTOP')


def _require_enabled():
    if not ENABLED:
        raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')


def _read(fd, name='mimeapps.list'):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o022 or info.st_nlink != 1):
        raise MimeRecoveryError('設定ファイルの種別、所有者または権限が不正です')
    source = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        data = os.read(source, MAX_BYTES + 1)
        after, current = os.fstat(source), os.stat(name, dir_fd=fd, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
        if (len(data) > MAX_BYTES or len(data) != info.st_size
                or identity(info) != identity(after) or identity(info) != identity(current)):
            raise MimeRecoveryError('設定ファイルが読込み中に変更されました')
        return data
    finally:
        os.close(source)


def _target_directory():
    value = os.environ.get('XDG_CONFIG_HOME')
    if not value:
        home = os.environ.get('HOME') or str(installation_paths.release_layout().home)
        if not os.path.isabs(home) or '\0' in home or any(part in ('.', '..') for part in home.split('/')):
            raise MimeRecoveryError('HOMEが安全な絶対パスではありません')
        value = os.path.join(home, '.config')
    if not os.path.isabs(value) or '\0' in value or any(part in ('.', '..') for part in value.split('/')):
        raise MimeRecoveryError('XDG_CONFIG_HOMEが安全な絶対パスではありません')
    return os.path.normpath(value)


def _open_target(path):
    try:
        fd = installation_paths.open_existing_directory(path)
    except installation_paths.InstallationPathError as error:
        raise MimeRecoveryError(f'GIO設定先を開けません: {error}') from error
    try:
        # Xfce may prefer its desktop-specific source over the generic GIO
        # target.  Refuse rather than claim an effective-default change.
        try:
            os.stat('xfce-mimeapps.list', dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise MimeRecoveryError('xfce-mimeapps.list があるため実効既定を確認できません')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _record(handle):
    if handle.names() != {registry.COMMITTED}:
        raise MimeRecoveryError('未完了または不明なインストール操作があります')
    layout = installation_paths.release_layout()
    try:
        raw = handle.read(registry.COMMITTED)
        return raw, installation_operation.parse(raw[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    except installation_operation.OperationRecordError as error:
        raise MimeRecoveryError(f'インストール記録が不正です: {error}') from error


def _load_json(handle, name):
    try:
        raw = handle.read(name)
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate key')
                result[key] = value
            return result
        return raw, json.loads(raw[0].decode('utf-8'), object_pairs_hook=unique)
    except (registry.RegistryError, UnicodeDecodeError, ValueError) as error:
        raise MimeRecoveryError('MIME復旧記録が不正です') from error


def _prepared(handle):
    prepare, value = _load_json(handle, registry.MIME_PREPARE)
    snapshot = handle.read(registry.MIME_BEFORE)
    if (not isinstance(value, dict) or set(value) != {'schema', 'target_directory', 'before_absent', 'before_sha256', 'environment'}
            or value['schema'] != 1 or type(value['before_absent']) is not bool
            or not isinstance(value['target_directory'], str)
            or not isinstance(value['environment'], dict) or set(value['environment']) != set(CONTEXT_KEYS)
            or any(v is not None and not isinstance(v, str) for v in value['environment'].values())
            or value['before_sha256'] != hashlib.sha256(snapshot[0]).hexdigest()):
        raise MimeRecoveryError('変更前のMIME復旧記録が不正です')
    return prepare, snapshot, value


def _environment():
    return {key: os.environ.get(key) for key in CONTEXT_KEYS}


def _check_environment(value):
    if value['environment'] != _environment():
        raise MimeRecoveryError('記録時とXDG環境が異なるため実効既定を確認できません')


def _reference(metadata):
    return {'schema': 1, 'target_directory': metadata['target_directory'], 'file_name': 'mimeapps.list',
            'before_sha256': metadata['before_sha256'], 'applied_sha256': metadata['applied_sha256']}


def _verify_applied_default(applied):
    lines, _, targets = _locate_all(applied)
    index = targets.get('Default Applications')
    if index is None:
        raise MimeRecoveryError('変更後の既定ファイラーがありません')
    ids = lines[index].split('=', 1)[1].strip().split(';')
    if not ids or ids[0] != DESKTOP_ID:
        raise MimeRecoveryError('変更後の既定ファイラーはDpaneではありません')


def _verify_association_changes(before, applied):
    """Do not claim modifications to other apps' association lists as ours."""
    def associations(data, section):
        lines, _, targets = _locate_all(data)
        index = targets.get(section)
        if index is None:
            return []
        value = lines[index].split('=', 1)[1].strip()
        if value and not value.endswith(';'):
            raise MimeRecoveryError('関連付け一覧の形式が不正です')
        items = value.split(';')[:-1] if value else []
        if any(not item or item.strip() != item for item in items) or len(items) != len(set(items)):
            raise MimeRecoveryError('関連付け一覧を安全に解釈できません')
        return [item for item in items if item != DESKTOP_ID]
    for section in ('Added Associations', 'Removed Associations'):
        if associations(before, section) != associations(applied, section):
            raise MimeRecoveryError('他のアプリの関連付け変更をDpaneの変更として記録できません')


def begin():
    """Persist the target and pre-change bytes before the user invokes GIO."""
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        if handle.mime_names():
            raise MimeRecoveryError('既存のMIME復旧記録があるため開始できません')
        _committed, old = _record(handle)
        if old['mime_recovery'] is not None or old['operation'] == 'uninstall':
            raise MimeRecoveryError('既存の復旧参照または削除記録を採用できません')
        target = _target_directory()
        config = _open_target(target)
        try:
            before = _read(config)
            installation_paths.verify_directory_path(target, config)
            stored = ABSENT if before is None else before
            handle.create(registry.MIME_BEFORE, stored)
            handle.create(registry.MIME_PREPARE, _json({'schema': 1, 'target_directory': target,
                         'before_absent': before is None, 'before_sha256': hashlib.sha256(stored).hexdigest(),
                         'environment': _environment()}))
            if _read(config) != before:
                raise MimeRecoveryError('記録中にGIO設定先が変更されました')
            installation_paths.verify_directory_path(target, config)
        finally:
            os.close(config)


def capture_applied():
    """Seal the post-GIO bytes and bind them to a committed operation record."""
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        if handle.mime_names() != {registry.MIME_BEFORE, registry.MIME_PREPARE}:
            raise MimeRecoveryError('変更前のMIME復旧記録を一意に特定できません')
        committed, old = _record(handle)
        _prepare, snapshot, prepared = _prepared(handle)
        _check_environment(prepared)
        config = _open_target(prepared['target_directory'])
        try:
            before, applied = (None if prepared['before_absent'] else snapshot[0]), _read(config)
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            if applied is None or plan_associations(before, applied, applied).status != 'restore-target':
                raise MimeRecoveryError('変更後の対象設定を確認できません')
            _verify_applied_default(applied)
            _verify_association_changes(before, applied)
            handle.create(registry.MIME_APPLIED, applied)
            metadata = dict(prepared, applied_sha256=hashlib.sha256(applied).hexdigest())
            handle.create(registry.MIME_METADATA, _json(metadata))
            value = dict(old, operation='mime-change', mime_recovery=_reference(metadata), prune=None,
                         uninstall=None, previous={'sha256': installation_operation.previous_digest(committed[0])})
            layout = installation_paths.release_layout()
            installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            handle.create(registry.PENDING, _json(value))
            if _read(config) != applied:
                raise MimeRecoveryError('記録中にGIO設定先が変更されました')
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            handle.commit_staged(handle.read(registry.PENDING), committed)
        except MimePlanError as error:
            raise MimeRecoveryError(f'変更後設定を解釈できません: {error}') from error
        finally:
            os.close(config)


def restore():
    """Restore only unchanged target keys and retire the journal after commit."""
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        expected = {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED, registry.MIME_METADATA}
        if handle.mime_names() != expected:
            raise MimeRecoveryError('復元に必要なMIME記録が揃っていません')
        committed, old = _record(handle)
        if old['operation'] != 'mime-change' or old['mime_recovery'] is None:
            raise MimeRecoveryError('確定記録がMIME変更を参照していません')
        _prepare, snapshot, prepared = _prepared(handle)
        _check_environment(prepared)
        _meta, metadata = _load_json(handle, registry.MIME_METADATA)
        applied = handle.read(registry.MIME_APPLIED)
        if (metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest())
                or old['mime_recovery'] != _reference(metadata)):
            raise MimeRecoveryError('MIME復旧記録と確定記録が一致しません')
        config = _open_target(metadata['target_directory'])
        try:
            before, current = (None if metadata['before_absent'] else snapshot[0]), _read(config)
            installation_paths.verify_directory_path(metadata['target_directory'], config)
            result = plan_associations(before, applied[0], current)
            if result.status != 'restore-target':
                raise MimeRecoveryError('対象設定が他者に変更されたため復元を停止しました')
            if before is None and current != applied[0]:
                raise MimeRecoveryError('元の不在を復元すると後日の変更が失われます')
            value = dict(old, operation='mime-restore', mime_recovery=None, prune=None, uninstall=None,
                         previous={'sha256': installation_operation.previous_digest(committed[0])})
            layout = installation_paths.release_layout()
            installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            handle.create(registry.PENDING, _json(value))
            if before is None:
                if _read(config) != current:
                    raise MimeRecoveryError('設定が変更されたため復元を停止しました')
                installation_paths.verify_directory_path(metadata['target_directory'], config)
                os.unlink('mimeapps.list', dir_fd=config)
                os.fsync(config)
            elif result.content != current:
                mode = stat.S_IMODE(os.stat('mimeapps.list', dir_fd=config, follow_symlinks=False).st_mode)
                temporary = '.dpane-mime-' + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=config)
                try:
                    os.fchmod(fd, mode)
                    view = memoryview(result.content)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError('MIME設定を完全に書き込めません')
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.fsync(config)
                if _read(config) != current:
                    raise MimeRecoveryError('設定が変更されたため復元を停止しました')
                installation_paths.verify_directory_path(metadata['target_directory'], config)
                os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                os.fsync(config)
            if _read(config) != (None if before is None else result.content):
                raise MimeRecoveryError('復元後にGIO設定先が変更されました')
            installation_paths.verify_directory_path(metadata['target_directory'], config)
            handle.commit_staged(handle.read(registry.PENDING), committed)
            for name in (registry.MIME_METADATA, registry.MIME_APPLIED, registry.MIME_PREPARE, registry.MIME_BEFORE):
                handle.remove_mime(name, handle.read(name))
            return result.status
        except MimePlanError as error:
            raise MimeRecoveryError(f'設定を解釈できません: {error}') from error
        finally:
            os.close(config)
