"""Disabled experimental recovery for the GIO MIME write target.

This module neither registers a desktop candidate nor invokes GIO.  It stores
the exact user configuration target before an explicit external GIO change,
then restores the complete original file only if the complete applied file
is unchanged.  A partial journal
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
ENABLED = True  # Restore only; recording and application are separately disabled.
APPLY_ENABLED = False  # Default changes remain a separate, unapproved phase.
ALLOW_LEGACY_FOR_TEST = False  # Never authorize the unplanned experimental journal.
DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'
CONTEXT_KEYS = ('HOME', 'XDG_CONFIG_HOME', 'XDG_CONFIG_DIRS', 'XDG_DATA_HOME',
                'XDG_DATA_DIRS', 'XDG_CURRENT_DESKTOP')


def _require_enabled():
    if not ENABLED:
        raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')


def _require_apply_enabled():
    _require_enabled()
    if not APPLY_ENABLED:
        raise MimeRecoveryError('MIME設定の変更操作はまだ利用できません')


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
        if info.st_gid != os.getegid() or os.listxattr(source):
            raise MimeRecoveryError('設定ファイルのグループまたは拡張属性を安全に復元できません')
        data = os.read(source, MAX_BYTES + 1)
        after, current = os.fstat(source), os.stat(name, dir_fd=fd, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_mode, item.st_uid, item.st_gid,
                                 item.st_nlink, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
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
    if (not isinstance(value, dict) or set(value) != {'schema', 'target_directory', 'before_absent', 'before_sha256', 'environment', 'before_mode', 'before_identity', 'parent_identity'}
            or type(value['schema']) is not int or value['schema'] != 2 or type(value['before_absent']) is not bool
            or (value['before_mode'] is not None and (type(value['before_mode']) is not int
                or not 0 <= value['before_mode'] <= 0o777 or value['before_mode'] & 0o022))
            or (value['before_absent'] != (value['before_mode'] is None))
            or (value['before_absent'] != (value['before_identity'] is None))
            or (value['before_identity'] is not None and (not isinstance(value['before_identity'], list)
                or len(value['before_identity']) != 3 or any(type(part) is not int or part < 0
                                                             for part in value['before_identity'])))
            or (value['before_identity'] is not None and value['before_identity'][2] != value['before_mode'])
            or (value['before_absent'] and snapshot[0] != ABSENT)
            or not isinstance(value['parent_identity'], list) or len(value['parent_identity']) != 2
            or any(type(part) is not int or part < 0 for part in value['parent_identity'])
            or not isinstance(value['target_directory'], str)
            or not isinstance(value['environment'], dict) or set(value['environment']) != set(CONTEXT_KEYS)
            or any(v is not None and not isinstance(v, str) for v in value['environment'].values())
            or value['before_sha256'] != hashlib.sha256(snapshot[0]).hexdigest()):
        raise MimeRecoveryError('変更前のMIME復旧記録が不正です')
    return prepare, snapshot, value


def _check_parent(fd, prepared):
    info = os.fstat(fd)
    if [info.st_dev, info.st_ino] != prepared['parent_identity']:
        raise MimeRecoveryError('記録時の設定先ディレクトリが置換されています')


def _file_identity(fd):
    info = os.stat('mimeapps.list', dir_fd=fd, follow_symlinks=False)
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def _reject_temporaries(fd):
    if any(name.startswith('.dpane-mime-') for name in os.listdir(fd)):
        raise MimeRecoveryError('不明なMIME一時ファイルがあるため停止します')


def _environment():
    return {key: os.environ.get(key) for key in CONTEXT_KEYS}


def _check_environment(value):
    if value['environment'] != _environment():
        raise MimeRecoveryError('記録時とXDG環境が異なるため実効既定を確認できません')


def _reference(metadata, *, restored=False):
    result = {'schema': 3 if restored else 2, 'target_directory': metadata['target_directory'], 'file_name': 'mimeapps.list',
            'before_sha256': metadata['before_sha256'], 'applied_sha256': metadata['applied_sha256'],
            'metadata_sha256': hashlib.sha256(_json(metadata)).hexdigest()}
    if restored:
        result['phase'] = 'restored'
    return result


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


def _verify_planned(before, planned):
    """Permit only the intended directory keys and necessary new sections."""
    old_lines, old_sections, old_targets = _locate_all(before)
    new_lines, new_sections, new_targets = _locate_all(planned)
    _verify_applied_default(planned)
    _verify_association_changes(before, planned)
    added_sections = set(new_sections) - set(old_sections)
    def remainder(lines, targets, sections, skip_sections):
        ignored = set(targets.values()) | {sections[name] for name in skip_sections}
        return [line for index, line in enumerate(lines) if index not in ignored]
    if remainder(old_lines, old_targets, old_sections, set()) != remainder(
            new_lines, new_targets, new_sections, added_sections):
        raise MimeRecoveryError('適用予定に無関係な行の変更があります')


def begin(*, planned=None):
    """Persist the target and pre-change bytes before the user invokes GIO."""
    _require_apply_enabled()
    if planned is None and not ALLOW_LEGACY_FOR_TEST:
        raise MimeRecoveryError('予定を伴わない旧変更操作は利用できません')
    if planned is not None and (not isinstance(planned, bytes) or len(planned) > MAX_BYTES):
        raise MimeRecoveryError('適用予定の設定が不正です')
    with registry.acquire(mime_recovery=True) as handle:
        if handle.mime_names():
            raise MimeRecoveryError('既存のMIME復旧記録があるため開始できません')
        _committed, old = _record(handle)
        reference = old['mime_recovery']
        if ((reference is not None and not (reference.get('schema') == 3
                                            and reference.get('phase') == 'restored'))
                or old['operation'] == 'uninstall'):
            raise MimeRecoveryError('既存の復旧参照または削除記録を採用できません')
        target = _target_directory()
        config = _open_target(target)
        try:
            _reject_temporaries(config)
            before = _read(config)
            before_mode = None if before is None else stat.S_IMODE(
                os.stat('mimeapps.list', dir_fd=config, follow_symlinks=False).st_mode)
            before_identity = None if before is None else _file_identity(config)
            if before_identity is not None and before_identity[2] != before_mode:
                raise MimeRecoveryError('変更前の権限が検査中に変更されました')
            parent = os.fstat(config)
            installation_paths.verify_directory_path(target, config)
            stored = ABSENT if before is None else before
            handle.create(registry.MIME_BEFORE, stored)
            handle.create(registry.MIME_PREPARE, _json({'schema': 2, 'target_directory': target,
                         'before_absent': before is None, 'before_sha256': hashlib.sha256(stored).hexdigest(),
                         'environment': _environment(), 'before_mode': before_mode,
                         'before_identity': before_identity, 'parent_identity': [parent.st_dev, parent.st_ino]}))
            if (_read(config) != before
                    or (before is not None and _file_identity(config) != before_identity)):
                raise MimeRecoveryError('記録中にGIO設定先が変更されました')
            installation_paths.verify_directory_path(target, config)
            if planned is not None:
                if planned == before:
                    raise MimeRecoveryError('適用予定が変更前と同じです')
                handle.create(registry.MIME_APPLIED, planned)
                if (_read(config) != before
                        or (before is not None and _file_identity(config) != before_identity)):
                    raise MimeRecoveryError('適用予定の記録中に設定先が変更されました')
                installation_paths.verify_directory_path(target, config)
        finally:
            os.close(config)


def apply_planned():
    """Isolated candidate: apply previously recorded bytes, never invoke GIO."""
    _require_apply_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        if (handle.names() != {registry.COMMITTED}
                or handle.mime_names() != {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}):
            raise MimeRecoveryError('適用予定の記録が未完了です')
        committed, _old = _record(handle)
        prepare, snapshot, prepared = _prepared(handle)
        _check_environment(prepared)
        planned = handle.read(registry.MIME_APPLIED)
        before = None if prepared['before_absent'] else snapshot[0]
        try:
            _verify_planned(before, planned[0])
        except MimePlanError as error:
            raise MimeRecoveryError(f'適用予定の設定が不正です: {error}') from error
        config = _open_target(prepared['target_directory'])
        temporary = '.dpane-mime-apply'
        try:
            _reject_temporaries(config)
            def verify_before():
                _check_parent(config, prepared)
                installation_paths.verify_directory_path(prepared['target_directory'], config)
                if (_read(config) != before
                        or (before is not None and _file_identity(config) != prepared['before_identity'])
                        or handle.read(registry.COMMITTED) != committed
                        or handle.read(registry.MIME_PREPARE) != prepare
                        or handle.read(registry.MIME_BEFORE) != snapshot
                        or handle.read(registry.MIME_APPLIED) != planned):
                    raise MimeRecoveryError('適用前の設定または記録が変更されました')
            verify_before()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=config)
            try:
                os.fchmod(fd, 0o600 if before is None else prepared['before_mode'])
                temp_info = os.fstat(fd)
                view = memoryview(planned[0])
                while view:
                    count = os.write(fd, view)
                    if count <= 0:
                        raise OSError('適用予定を完全に書き込めません')
                    view = view[count:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(config)
            verify_before()
            temp_current = os.stat(temporary, dir_fd=config, follow_symlinks=False)
            if ((temp_info.st_dev, temp_info.st_ino) != (temp_current.st_dev, temp_current.st_ino)
                    or _read(config, temporary) != planned[0]
                    or stat.S_IMODE(temp_current.st_mode) != (0o600 if before is None else prepared['before_mode'])):
                raise MimeRecoveryError('適用用一時ファイルが変更されました')
            os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
            os.fsync(config)
            if _read(config) != planned[0]:
                raise MimeRecoveryError('適用後の対象が予定と一致しません')
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            applied_identity = _file_identity(config)
            if applied_identity[:2] != [temp_info.st_dev, temp_info.st_ino]:
                raise MimeRecoveryError('適用後の対象が置換されました')
            _publish_applied(handle, config, committed, _old, prepared, planned[0], applied_identity, True)
        finally:
            os.close(config)


def _publish_applied(handle, config, committed, old, prepared, applied, applied_identity, planned):
    metadata = dict(prepared, applied_sha256=hashlib.sha256(applied).hexdigest(),
                    applied_identity=applied_identity, planned=planned)
    handle.create(registry.MIME_METADATA, _json(metadata))
    value = dict(old, operation='mime-change', mime_recovery=_reference(metadata), prune=None,
                 uninstall=None, previous={'sha256': installation_operation.previous_digest(committed[0])})
    layout = installation_paths.release_layout()
    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    handle.create(registry.PENDING, _json(value))
    _current_prepare, current_snapshot, current_prepared = _prepared(handle)
    if (current_prepared != prepared
            or hashlib.sha256(current_snapshot[0]).hexdigest() != prepared['before_sha256']
            or handle.read(registry.MIME_APPLIED)[0] != applied
            or handle.read(registry.MIME_METADATA)[0] != _json(metadata)
            or _read(config) != applied or _file_identity(config) != applied_identity):
        raise MimeRecoveryError('記録中にGIO設定先が変更されました')
    installation_paths.verify_directory_path(prepared['target_directory'], config)
    handle.commit_staged(handle.read(registry.PENDING), committed)


def capture_applied(*, planned=False):
    """Seal the post-GIO bytes and bind them to a committed operation record."""
    _require_apply_enabled()
    if not ALLOW_LEGACY_FOR_TEST:
        raise MimeRecoveryError('事後採用する旧変更操作は利用できません')
    if planned:
        raise MimeRecoveryError('予定の確定は適用操作内でのみ行います')
    with registry.acquire(mime_recovery=True) as handle:
        expected = {registry.MIME_BEFORE, registry.MIME_PREPARE}
        if planned:
            expected.add(registry.MIME_APPLIED)
        if handle.mime_names() != expected:
            raise MimeRecoveryError('変更前のMIME復旧記録を一意に特定できません')
        committed, old = _record(handle)
        _prepare, snapshot, prepared = _prepared(handle)
        _check_environment(prepared)
        config = _open_target(prepared['target_directory'])
        try:
            _reject_temporaries(config)
            _check_parent(config, prepared)
            before, applied = (None if prepared['before_absent'] else snapshot[0]), _read(config)
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            if planned and applied != handle.read(registry.MIME_APPLIED)[0]:
                raise MimeRecoveryError('対象全体が事前の適用予定と一致しません')
            if applied is None or plan_associations(before, applied, applied).status != 'restore-target':
                raise MimeRecoveryError('変更後の対象設定を確認できません')
            _verify_applied_default(applied)
            _verify_association_changes(before, applied)
            applied_identity = _file_identity(config)
            if _read(config) != applied or _file_identity(config) != applied_identity:
                raise MimeRecoveryError('変更後の対象が検査中に変更されました')
            if not planned:
                handle.create(registry.MIME_APPLIED, applied)
            _publish_applied(handle, config, committed, old, prepared, applied, applied_identity, False)
        except MimePlanError as error:
            raise MimeRecoveryError(f'変更後設定を解釈できません: {error}') from error
        finally:
            os.close(config)


_CLEANUP_ORDER = (registry.MIME_APPLIED, registry.MIME_BEFORE,
                  registry.MIME_PREPARE, registry.MIME_METADATA)


def _finalize_cleanup(handle):
    """Remove only the authenticated suffix of a committed restoration."""
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('MIME後処理の操作記録が不正です')
    layout = installation_paths.release_layout()
    committed = handle.read(registry.COMMITTED)
    record = installation_operation.parse(committed[0], parent=layout.parent,
                                          forwarder_dir=layout.forwarder_dir)
    ref = record['mime_recovery']
    if record['operation'] != 'mime-restore' or not ref or ref.get('schema') != 3:
        raise MimeRecoveryError('復元確定記録を確認できません')
    remaining = handle.mime_names()
    if remaining not in [set(_CLEANUP_ORDER[i:]) for i in range(len(_CLEANUP_ORDER) + 1)]:
        raise MimeRecoveryError('MIME後処理の記録順序が不正です')
    if not remaining:
        if registry.PENDING in names:
            raise MimeRecoveryError('後処理記録のない未完了操作を採用できません')
        return
    raw, metadata = _load_json(handle, registry.MIME_METADATA)
    if (not isinstance(metadata, dict) or raw[0] != _json(metadata)
            or hashlib.sha256(raw[0]).hexdigest() != ref['metadata_sha256']
            or metadata.get('schema') != 2
            or type(metadata.get('before_absent')) is not bool):
        raise MimeRecoveryError('MIME後処理メタデータが不正です')
    try:
        if _reference(metadata, restored=True) != ref:
            raise MimeRecoveryError('MIME後処理記録が確定記録と一致しません')
        _check_environment(metadata)
        config = _open_target(metadata['target_directory'])
    except (KeyError, TypeError) as error:
        raise MimeRecoveryError('MIME後処理メタデータが不正です') from error
    try:
        _reject_temporaries(config)
        def check_target():
            _check_parent(config, metadata)
            installation_paths.verify_directory_path(metadata['target_directory'], config)
            current = _read(config)
            if metadata['before_absent']:
                if current is not None or metadata['before_mode'] is not None:
                    raise MimeRecoveryError('復元後の不在が変更されました')
            elif (current is None or hashlib.sha256(current).hexdigest() != ref['before_sha256']
                  or _file_identity(config)[2] != metadata['before_mode']):
                raise MimeRecoveryError('復元後の設定が変更されました')
            if handle.read(registry.COMMITTED) != committed:
                raise MimeRecoveryError('後処理中に確定記録が変更されました')

        def check_remaining():
            if handle.mime_names() != remaining:
                raise MimeRecoveryError('MIME後処理記録が変更されました')
            entries = {name: handle.read(name) for name in remaining}
            for name, entry in entries.items():
                if name == registry.MIME_APPLIED:
                    valid = hashlib.sha256(entry[0]).hexdigest() == ref['applied_sha256']
                elif name == registry.MIME_BEFORE:
                    valid = hashlib.sha256(entry[0]).hexdigest() == ref['before_sha256']
                elif name == registry.MIME_PREPARE:
                    prepared = {key: metadata[key] for key in ('schema', 'target_directory', 'before_absent',
                                'before_sha256', 'environment', 'before_mode', 'before_identity', 'parent_identity')}
                    valid = entry[0] == _json(prepared)
                else:
                    valid = entry == raw
                if not valid:
                    raise MimeRecoveryError('MIME後処理対象が変更されました')
            return entries

        check_target()
        check_remaining()
        if registry.PENDING in names:
            if handle.read(registry.PENDING)[0] != committed[0]:
                raise MimeRecoveryError('未完了記録と確定記録が一致しません')
            handle.finalize_committed_cleanup()
        for name in _CLEANUP_ORDER:
            if name not in remaining:
                continue
            check_target()
            entries = check_remaining()
            handle.remove_mime(name, entries[name])
            remaining.remove(name)
    finally:
        os.close(config)


def finalize_cleanup():
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        _finalize_cleanup(handle)


def cancel_unstarted_restore():
    """Cancel only a restore whose applied target and journal are unchanged."""
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        if (handle.names() != {registry.COMMITTED, registry.PENDING}
                or handle.mime_names() != registry.MIME_RECORDS):
            raise MimeRecoveryError('取消し可能な復元記録ではありません')
        layout = installation_paths.release_layout()
        committed, pending = handle.read(registry.COMMITTED), handle.read(registry.PENDING)
        old = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        new = installation_operation.parse(pending[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        _prepare, _snapshot, prepared = _prepared(handle)
        raw, metadata = _load_json(handle, registry.MIME_METADATA)
        applied = handle.read(registry.MIME_APPLIED)
        identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
        if (not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)
                or type(metadata.get('planned')) is not bool or raw[0] != _json(metadata)
                or (not metadata['planned'] and not ALLOW_LEGACY_FOR_TEST)
                or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                    applied_identity=identity, planned=metadata['planned'])
                or old['operation'] != 'mime-change' or old['mime_recovery'] != _reference(metadata)):
            raise MimeRecoveryError('変更記録を確認できません')
        expected = dict(old, operation='mime-restore', mime_recovery=_reference(metadata, restored=True),
                        prune=None, uninstall=None,
                        previous={'sha256': installation_operation.previous_digest(committed[0])})
        if new != expected:
            raise MimeRecoveryError('復元操作記録の来歴を確認できません')
        _check_environment(prepared)
        config = _open_target(prepared['target_directory'])
        try:
            _reject_temporaries(config)
            _check_parent(config, prepared)
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            if _read(config) != applied[0] or _file_identity(config) != identity:
                raise MimeRecoveryError('復元開始前の対象を確認できません')
            os.fsync(config)
            if (handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
                    or _read(config) != applied[0] or _file_identity(config) != identity):
                raise MimeRecoveryError('取消し中に対象または記録が変更されました')
            installation_paths.verify_directory_path(prepared['target_directory'], config)
            handle.remove(registry.PENDING, pending)
        finally:
            os.close(config)


def validate_for_launch(handle):
    """Read-only validation of a complete active journal under the held lock."""
    if handle.names() != {registry.COMMITTED} or handle.mime_names() != registry.MIME_RECORDS:
        raise MimeRecoveryError('MIME復旧記録が未完了です')
    _committed, record = _record(handle)
    if record['operation'] != 'mime-change':
        raise MimeRecoveryError('確定記録がMIME変更を参照していません')
    _prepare, _snapshot, prepared = _prepared(handle)
    raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)
            or raw[0] != _json(metadata)
            or metadata.get('planned') is not True
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)
            or record['mime_recovery'] != _reference(metadata)):
        raise MimeRecoveryError('MIME復旧記録と確定記録が一致しません')
    config = installation_paths.open_existing_directory(prepared['target_directory'])
    try:
        _reject_temporaries(config)
        _check_parent(config, prepared)
        installation_paths.verify_directory_path(prepared['target_directory'], config)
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
        identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
        if (not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)
                or _meta[0] != _json(metadata)
                or type(metadata.get('planned')) is not bool
                or (not metadata['planned'] and not ALLOW_LEGACY_FOR_TEST)
                or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                    applied_identity=identity, planned=metadata['planned'])
                or old['mime_recovery'] != _reference(metadata)):
            raise MimeRecoveryError('MIME復旧記録と確定記録が一致しません')
        config = _open_target(metadata['target_directory'])
        try:
            _reject_temporaries(config)
            _check_parent(config, prepared)
            before, current = (None if metadata['before_absent'] else snapshot[0]), _read(config)
            installation_paths.verify_directory_path(metadata['target_directory'], config)
            if current != applied[0] or _file_identity(config) != identity:
                raise MimeRecoveryError('対象設定が変更されたため復元を停止しました')
            value = dict(old, operation='mime-restore', mime_recovery=_reference(metadata, restored=True), prune=None, uninstall=None,
                         previous={'sha256': installation_operation.previous_digest(committed[0])})
            layout = installation_paths.release_layout()
            installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            handle.create(registry.PENDING, _json(value))
            if before is None:
                if _read(config) != current or _file_identity(config) != identity:
                    raise MimeRecoveryError('設定が変更されたため復元を停止しました')
                installation_paths.verify_directory_path(metadata['target_directory'], config)
                os.unlink('mimeapps.list', dir_fd=config)
                os.fsync(config)
            elif before != current:
                mode = prepared['before_mode']
                temporary = '.dpane-mime-' + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=config)
                try:
                    os.fchmod(fd, mode)
                    temporary_info = os.fstat(fd)
                    view = memoryview(before)
                    while view:
                        written = os.write(fd, view)
                        if written <= 0:
                            raise OSError('MIME設定を完全に書き込めません')
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.fsync(config)
                if _read(config) != current or _file_identity(config) != identity:
                    raise MimeRecoveryError('設定が変更されたため復元を停止しました')
                installation_paths.verify_directory_path(metadata['target_directory'], config)
                named_temporary = os.stat(temporary, dir_fd=config, follow_symlinks=False)
                if ((temporary_info.st_dev, temporary_info.st_ino) != (named_temporary.st_dev, named_temporary.st_ino)
                        or stat.S_IMODE(named_temporary.st_mode) != mode
                        or _read(config, temporary) != before):
                    raise MimeRecoveryError('復元用一時ファイルが変更されました')
                os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                os.fsync(config)
            if _read(config) != before:
                raise MimeRecoveryError('復元後にGIO設定先が変更されました')
            installation_paths.verify_directory_path(metadata['target_directory'], config)
            handle.commit_staged(handle.read(registry.PENDING), committed)
            _finalize_cleanup(handle)
            return 'restore-target'
        except MimePlanError as error:
            raise MimeRecoveryError(f'設定を解釈できません: {error}') from error
        finally:
            os.close(config)
