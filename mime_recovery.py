"""Journalled candidate registration and recovery for the GIO MIME target.

The complete before and planned configurations are recorded before writes.
Unknown or partially verified states remain recorded and block unrelated
operations. GIO observations are kept separate from restoration success.
"""
import hashlib
import base64
import binascii
import contextlib
import json
import os
import re
import secrets
import stat

import installation_launch
import installation_operation
import installation_paths
import installation_registry as registry
from mime_restore_plan import (MimePlanError, plan_associations, plan_candidate_association, plan_default_guard, plan_guard_restore,
                               plan_candidate_restoration, plan_default_change, plan_guarded_default_change,
                               plan_guarded_default_restore, _locate_all)


class MimeRecoveryError(ValueError):
    pass


MAX_BYTES = 1024 * 1024
ABSENT = b'\0dpane-mimeapps-absent\0'
ENABLED = True  # Restore only; recording and application are separately disabled.
APPLY_ENABLED = False  # Legacy unscoped application remains disabled.
ALLOW_LEGACY_FOR_TEST = False  # Never authorize the unplanned experimental journal.
ALLOW_CANDIDATE_REMOVAL_EXPERIMENT = False  # Isolated tests only; not a product command.
ALLOW_GUARD_EXPERIMENT = False  # Isolated tests only; not a product command.
DESKTOP_ID = 'io.github.tuyomori_cyber.Dpane.desktop'
CONTEXT_KEYS = ('HOME', 'XDG_CONFIG_HOME', 'XDG_CONFIG_DIRS', 'XDG_DATA_HOME',
                'XDG_DATA_DIRS', 'XDG_CURRENT_DESKTOP')


def _require_enabled():
    if not ENABLED:
        raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')


def _require_apply_enabled(*, candidate_registration=False):
    _require_enabled()
    if not APPLY_ENABLED and not candidate_registration:
        raise MimeRecoveryError('MIME設定の変更操作はまだ利用できません')


def _read(fd, name='mimeapps.list'):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o002 or info.st_nlink != 1):
        raise MimeRecoveryError('設定ファイルの種別、所有者または権限が不正です')
    source = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        if stat.S_IMODE(info.st_mode) & 0o020:
            try:
                installation_paths._check_shared_group(source, info)
            except installation_paths.InstallationPathError as error:
                raise MimeRecoveryError(f'設定ファイルのアクセス条件を確認できません: {error}') from error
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
        fd = installation_paths.open_xdg_directory(path)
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
    base_fields = {'schema', 'target_directory', 'before_absent', 'before_sha256', 'environment',
                   'before_mode', 'before_identity', 'parent_identity'}
    if (not isinstance(value, dict) or type(value.get('schema')) is not int or value['schema'] not in (2, 3)
            or set(value) != (base_fields | ({'desktop_prepare_sha256', 'desktop_metadata_sha256',
                                              'desktop_directory', 'desktop_parent_identity'}
                                            if value['schema'] == 3 else set()))
            or type(value['before_absent']) is not bool
            or (value['before_mode'] is not None and (type(value['before_mode']) is not int
                or not 0 <= value['before_mode'] <= 0o777 or value['before_mode'] & 0o002))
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
    if value['schema'] == 3:
        desktop_prepare, desktop_plan = _load_json(handle, registry.DESKTOP_PREPARE)
        desktop_metadata = handle.read(registry.DESKTOP_METADATA)
        observation = desktop_plan.get('observation') if isinstance(desktop_plan, dict) else None
        if (value['desktop_prepare_sha256'] != hashlib.sha256(desktop_prepare[0]).hexdigest()
                or value['desktop_metadata_sha256'] != hashlib.sha256(desktop_metadata[0]).hexdigest()
                or not isinstance(observation, dict)
                or value['desktop_directory'] != observation.get('desktop_directory')
                or value['desktop_parent_identity'] != observation.get('desktop_parent_identity')):
            raise MimeRecoveryError('候補desktopの記録が一致しません')
    return prepare, snapshot, value


def _check_parent(fd, prepared):
    info = os.fstat(fd)
    if [info.st_dev, info.st_ino] != prepared['parent_identity']:
        raise MimeRecoveryError('記録時の設定先ディレクトリが置換されています')


def _file_identity(fd):
    info = os.stat('mimeapps.list', dir_fd=fd, follow_symlinks=False)
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def _observe_candidate_restoration_replacement(fd, temporary, before, before_identity,
                                               restored, restored_identity, *, allow_after_unrelated=False,
                                               allow_before_unrelated=False, allowed_after_temporary=None):
    """Identify two rename states without authorizing replacement or cleanup.

    The caller must authenticate both snapshots, identities, parent and
    operation journal and must check candidate and GIO state separately.
    """
    if (type(allow_after_unrelated) is not bool or type(allow_before_unrelated) is not bool
            or not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-(?:restore|guard)-[0-9a-f]{32}', temporary)
            or not isinstance(before, bytes) or not isinstance(restored, bytes)
            or len(before) > MAX_BYTES or len(restored) > MAX_BYTES
            or before == restored):
        raise MimeRecoveryError('候補復元の置換予定が不正です')
    for identity in (before_identity, restored_identity):
        if (not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)
                or identity[2] > 0o777 or identity[2] & 0o002):
            raise MimeRecoveryError('候補復元の置換実体が不正です')
    if before_identity[:2] == restored_identity[:2] or before_identity[2] != restored_identity[2]:
        raise MimeRecoveryError('候補復元の置換前後の実体または権限が不正です')
    def read(name):
        data = _read(fd, name)
        if data is None:
            return None
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        if _read(fd, name) != data:
            raise MimeRecoveryError('候補復元の実体が読取り中に変更されました')
        again = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if [again.st_dev, again.st_ino, stat.S_IMODE(again.st_mode)] != identity:
            raise MimeRecoveryError('候補復元の実体が読取り中に置換されました')
        return data, identity
    try:
        names = {name for name in os.listdir(fd) if name.startswith('.dpane-mime-')}
        allowed_names = {temporary}
        if allowed_after_temporary is not None:
            _reject_temporaries(fd, allowed=allowed_after_temporary)
            allowed_names.add(allowed_after_temporary[0])
        if names - allowed_names:
            raise MimeRecoveryError('不明なMIME一時ファイルがあります')
        target, staged = read('mimeapps.list'), read(temporary)
        if (allowed_after_temporary is None and target is not None and target[1] == before_identity and staged == (restored, restored_identity)
                and (target[0] == before or (allow_before_unrelated
                     and _directory_target_lines(target[0]) == _directory_target_lines(before)))):
            state = 'before-replace'
        elif target is not None and target[1] == restored_identity and staged is None:
            if target[0] != restored:
                if not allow_after_unrelated:
                    raise MimeRecoveryError('候補復元後の設定が変更されました')
                try:
                    restored_lines, _, restored_targets = _locate_all(restored)
                    current_lines, _, current_targets = _locate_all(target[0])
                except MimePlanError as error:
                    raise MimeRecoveryError(f'候補復元後の設定を解釈できません: {error}') from error
                for section in ('Default Applications', 'Added Associations', 'Removed Associations'):
                    old_index, current_index = restored_targets.get(section), current_targets.get(section)
                    old_line = None if old_index is None else restored_lines[old_index].rstrip('\r\n')
                    current_line = None if current_index is None else current_lines[current_index].rstrip('\r\n')
                    if old_line != current_line:
                        raise MimeRecoveryError('候補復元後の対象設定が変更されました')
            state = 'after-replace'
        else:
            raise MimeRecoveryError('候補復元の置換前後を識別できません')
        if (read('mimeapps.list') != target or read(temporary) != staged
                or {name for name in os.listdir(fd) if name.startswith('.dpane-mime-')} != names):
            raise MimeRecoveryError('候補復元の確認中に実体が変更されました')
        return state
    except OSError as error:
        raise MimeRecoveryError(f'候補復元の置換状態を確認できません: {error}') from error


def _observe_guarded_default_replacement(fd, temporary, associated, before, after,
                                         before_identity, after_identity, *, restore=False,
                                         default_applied=None, allow_after_unrelated=False,
                                         allow_before_unrelated=False, allowed_after_temporary=None):
    """Check a guarded default plan and its rename state; authorize no writes.

    Journal, parent, candidate, higher priority settings and GIO must be
    authenticated separately by the caller. The optional relaxed observation
    is for replanning after replacement, not permission to perform a write.
    """
    if type(restore) is not bool or type(allow_after_unrelated) is not bool or type(allow_before_unrelated) is not bool:
        raise MimeRecoveryError('保護付き既定変更の操作が不正です')
    try:
        if restore:
            proposal = plan_guarded_default_restore(associated, default_applied, before, DESKTOP_ID)
            expected_status = 'restore-target'
        else:
            if default_applied is not None:
                raise MimeRecoveryError('不要な既定変更記録があります')
            proposal = plan_guarded_default_change(associated, before, DESKTOP_ID)
            expected_status = 'change-target'
        if proposal.status != expected_status or proposal.content != after:
            raise MimeRecoveryError('保護付き既定変更の置換予定が一致しません')
        return _observe_candidate_restoration_replacement(
            fd, temporary, before, before_identity, after, after_identity,
            allow_after_unrelated=allow_after_unrelated, allow_before_unrelated=allow_before_unrelated,
            allowed_after_temporary=allowed_after_temporary)
    except MimePlanError as error:
        raise MimeRecoveryError(f'保護付き既定変更の置換予定が不正です: {error}') from error


def _observe_absent_guard_publication(fd, temporary, planned, identity):
    """Observe a guard for an originally absent target; authorize no writes.

    The caller must authenticate the journal, parent, environment and GIO.
    The linked state is deliberately supported only by this observation.
    """
    if (not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', temporary)
            or not isinstance(planned, bytes) or len(planned) > MAX_BYTES
            or not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity) or identity[2] != 0o600):
        raise MimeRecoveryError('保護設定の公開予定が不正です')
    def read(name):
        try:
            named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        source = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            info = os.fstat(source)
            stamp = lambda x: (x.st_dev, x.st_ino, x.st_mode, x.st_uid, x.st_gid, x.st_nlink,
                               x.st_size, x.st_mtime_ns, x.st_ctime_ns)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_gid != os.getegid()
                    or [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != identity
                    or info.st_nlink not in (1, 2) or info.st_size > MAX_BYTES or os.listxattr(source)
                    or stamp(named) != stamp(info)):
                raise MimeRecoveryError('保護設定の実体または属性が一致しません')
            content = os.read(source, MAX_BYTES + 1)
            if (content != planned or len(content) != info.st_size or stamp(os.fstat(source)) != stamp(info)
                    or stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != stamp(info)):
                raise MimeRecoveryError('保護設定の実体が読取り中に変更されました')
            return stamp(info)
        finally:
            os.close(source)
    try:
        names = {name for name in os.listdir(fd) if name.startswith('.dpane-mime-')}
        if names - {temporary}:
            raise MimeRecoveryError('不明なMIME一時ファイルがあります')
        target, staged = read('mimeapps.list'), read(temporary)
        if target is None and staged is not None and staged[5] == 1:
            state = 'staged'
        elif target is not None and target == staged and target[5] == 2:
            state = 'linked'
        elif staged is None and target is not None and target[5] == 1:
            state = 'published'
        else:
            raise MimeRecoveryError('保護設定の公開状態を識別できません')
        if (read('mimeapps.list') != target or read(temporary) != staged
                or {name for name in os.listdir(fd) if name.startswith('.dpane-mime-')} != names):
            raise MimeRecoveryError('保護設定の確認中に実体が変更されました')
        return state
    except OSError as error:
        raise MimeRecoveryError(f'保護設定の公開状態を確認できません: {error}') from error


def _reject_temporaries(fd, *, allowed=None):
    names = {name for name in os.listdir(fd) if name.startswith('.dpane-mime-')}
    if allowed is None:
        if names:
            raise MimeRecoveryError('不明なMIME一時ファイルがあるため停止します')
        return
    name, content, identity = allowed
    if (not isinstance(name, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', name)
            or not isinstance(content, bytes) or len(content) > MAX_BYTES
            or not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)
            or names != {name} or _read(fd, name) != content):
        raise MimeRecoveryError('不明なMIME一時ファイルがあるため停止します')
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if ([info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != identity
            or _read(fd, name) != content
            or {item for item in os.listdir(fd) if item.startswith('.dpane-mime-')} != names):
        raise MimeRecoveryError('MIME一時ファイルが変更されました')


def _environment():
    return {key: os.environ.get(key) for key in CONTEXT_KEYS}


def _check_environment(value):
    if value['environment'] != _environment():
        raise MimeRecoveryError('記録時とXDG環境が異なるため実効既定を確認できません')


def _experimental_guard_evidence(handle):
    """Describe a guard without authorizing a setting or candidate write."""
    import candidate_default_probe
    import candidate_desktop
    import installation_entry
    import installation_install
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or handle.mime_names()):
        raise MimeRecoveryError('保護設定の実験案は利用できません')
    try:
        committed, _, _ = candidate_desktop._validated_committed(handle)
        observed, planned = candidate_default_probe._observe_guard_proposal(DESKTOP_ID)
        config = _open_target(observed['target_directory'])
        try:
            installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
            _reject_temporaries(config)
        finally:
            os.close(config)
        snapshot = ABSENT if observed['config'] is None else observed['config']
        evidence = {'schema': 1, 'kind': 'default-guard-draft', 'authorizes_write': False,
                    'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                    'committed_identity': committed[1],
                    'observation': candidate_desktop._observed_record(observed),
                    'before_sha256': hashlib.sha256(snapshot).hexdigest(),
                    'planned_sha256': hashlib.sha256(planned).hexdigest()}
        if (candidate_default_probe._observe_guard_proposal(DESKTOP_ID) != (observed, planned)
                or handle.names() != {registry.COMMITTED} or handle.mime_names()
                or handle.read(registry.COMMITTED) != committed):
            raise MimeRecoveryError('保護設定の実験案の検査中に状態が変更されました')
        return _json(evidence), snapshot, planned
    except (OSError, registry.RegistryError, candidate_default_probe.CandidateProbeError,
            candidate_desktop.CandidateDesktopError, installation_entry.EntryError,
            installation_install.InstallationError,
            installation_paths.InstallationPathError, installation_launch.LaunchError,
            installation_operation.OperationRecordError) as error:
        raise MimeRecoveryError(f'保護設定の実験案を確認できません: {error}') from error


def _resume_experimental_guard_draft(handle):
    """Complete only an unchanged prefix of a non-authorizing guard draft."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護設定の実験案は利用できません')
    order = (registry.MIME_GUARD_PLAN, registry.MIME_GUARD_BEFORE, registry.MIME_GUARD_PLANNED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    present = handle.mime_names()
    if present not in [set(order[:i]) for i in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護設定の実験案の記録順序が一致しません')
    for index in range(len(present), len(order) + 1):
        if handle.mime_names() != set(order[:index]):
            raise MimeRecoveryError('保護設定の実験案の記録順序が一致しません')
        saved = {name: handle.read(name) for name in order[:index]}
        fresh = _experimental_guard_evidence(SourceView())
        if (any(saved[name][0] != fresh[position] for position, name in enumerate(order[:index]))
                or handle.mime_names() != set(order[:index])
                or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護設定の実験案と現在の状態が一致しません')
        if index < len(order):
            handle.create(order[index], fresh[index])
    return fresh


def _stage_experimental_guard_draft(handle):
    """Start a guard draft; no MIME configuration is modified."""
    evidence, _, _ = _experimental_guard_evidence(handle)
    handle.create(registry.MIME_GUARD_PLAN, evidence)
    return _resume_experimental_guard_draft(handle)


def _stage_experimental_guard_intent(handle):
    """Bind a non-authorizing staging intent to an authenticated guard draft."""
    evidence, before, planned = _resume_experimental_guard_draft(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    temporary = '.dpane-mime-guard-' + secrets.token_hex(16)
    if (_resume_experimental_guard_draft(handle) != (evidence, before, planned)
            or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護設定の適用予定の記録が変更されました')
    intent = {'schema': 1, 'kind': 'guard-intent', 'authorizes_write': False,
              'temporary': temporary,
              'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    handle.create(registry.MIME_GUARD_INTENT, _json(intent))
    return _observe_experimental_guard_application(handle)


def _observe_experimental_guard_application(handle, *, candidate_present=False):
    """Authenticate a guard's saved sources and observe its publication state."""
    import candidate_default_probe
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護設定の実験は利用できません')
    names = handle.mime_names()
    base = registry.MIME_GUARD_DRAFT_RECORDS | {registry.MIME_GUARD_INTENT}
    possible = (base, base | {registry.MIME_GUARD_STAGED},
                base | {registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH})
    if names not in possible or handle.names() != {registry.COMMITTED}:
        raise MimeRecoveryError('保護設定の実験記録が未完了です')
    raw, intent = _load_json(handle, registry.MIME_GUARD_INTENT)
    if (not isinstance(intent, dict) or set(intent) != {'schema', 'kind', 'authorizes_write', 'temporary',
                                                        'committed', 'records'}
            or type(intent['schema']) is not int or intent['schema'] != 1
            or intent['kind'] != 'guard-intent' or intent['authorizes_write'] is not False
            or raw[0] != _json(intent) or not isinstance(intent['temporary'], str)
            or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', intent['temporary'])
            or not isinstance(intent['records'], dict)
            or set(intent['records']) != registry.MIME_GUARD_DRAFT_RECORDS):
        raise MimeRecoveryError('保護設定の適用予定が不正です')
    records = {name: handle.read(name) for name in registry.MIME_GUARD_DRAFT_RECORDS}
    committed = handle.read(registry.COMMITTED)
    if (intent['committed'] != {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]}
            or intent['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                     for name, item in records.items()}):
        raise MimeRecoveryError('保護設定の適用元記録が変更されました')
    try:
        draft = json.loads(records[registry.MIME_GUARD_PLAN][0],
                           object_pairs_hook=registry.foundation._unique_pairs)
        observed = draft['observation']
        before = records[registry.MIME_GUARD_BEFORE][0]
        planned = records[registry.MIME_GUARD_PLANNED][0]
        draft_fields = {'schema', 'kind', 'authorizes_write', 'committed_sha256', 'committed_identity',
                        'observation', 'before_sha256', 'planned_sha256'}
        observed_fields = {'environment', 'target_directory', 'parent_identity', 'file_identity',
                           'config_absent', 'config_sha256', 'effective_id', 'desktop_directory',
                           'desktop_parent_identity'}
        if (not isinstance(draft, dict) or set(draft) != draft_fields or type(draft['schema']) is not int
                or draft['schema'] != 1 or draft['kind'] != 'default-guard-draft'
                or records[registry.MIME_GUARD_PLAN][0] != _json(draft)
                or not isinstance(observed, dict) or set(observed) != observed_fields
                or draft['authorizes_write'] is not False or type(observed['config_absent']) is not bool
                or (observed['config_absent'] and (before != ABSENT or observed['file_identity'] is not None
                                                    or observed['config_sha256'] is not None))
                or (not observed['config_absent'] and observed['config_sha256'] != hashlib.sha256(before).hexdigest())
                or draft['committed_sha256'] != hashlib.sha256(committed[0]).hexdigest()
                or draft['committed_identity'] != committed[1]
                or draft['before_sha256'] != hashlib.sha256(before).hexdigest()
                or draft['planned_sha256'] != hashlib.sha256(planned).hexdigest()
                or planned != plan_default_guard(None if observed['config_absent'] else before,
                                                 observed['effective_id'])
                or observed['environment'] != _environment()
                or observed['target_directory'] != _target_directory()):
            raise MimeRecoveryError('保護設定の適用予定と元の案が一致しません')
        staged = None
        if registry.MIME_GUARD_STAGED in names:
            staged_raw, staged = _load_json(handle, registry.MIME_GUARD_STAGED)
            if (not isinstance(staged, dict) or set(staged) != {'schema', 'kind', 'intent_sha256',
                                                               'intent_identity', 'temporary_identity'}
                    or type(staged['schema']) is not int or staged['schema'] != 1
                    or staged['kind'] != 'guard-staged' or staged_raw[0] != _json(staged)
                    or staged['intent_sha256'] != hashlib.sha256(raw[0]).hexdigest()
                    or staged['intent_identity'] != raw[1]):
                raise MimeRecoveryError('保護設定の一時実体記録が不正です')
        if registry.MIME_GUARD_PUBLISH in names:
            publish_raw, publish = _load_json(handle, registry.MIME_GUARD_PUBLISH)
            expected = {'schema': 1, 'kind': 'guard-publish-experiment', 'authorizes_publish': True,
                        'staged_sha256': hashlib.sha256(staged_raw[0]).hexdigest(), 'staged_identity': staged_raw[1]}
            if publish != expected or publish_raw[0] != _json(expected):
                raise MimeRecoveryError('保護設定の公開記録が不正です')
        config = _open_target(observed['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(observed['desktop_directory'])
            try:
                def check():
                    if observed['environment'] != _environment():
                        raise MimeRecoveryError('保護設定の環境が変更されました')
                    installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
                    installation_paths.verify_xdg_directory_path(observed['desktop_directory'], apps)
                    if ([os.fstat(config).st_dev, os.fstat(config).st_ino] != observed['parent_identity']
                            or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observed['desktop_parent_identity']):
                        raise MimeRecoveryError('保護設定の親が変更されました')
                    candidate_default_probe._desktop_sources_absent(
                        config, (observed['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                    try:
                        os.stat(DESKTOP_ID, dir_fd=apps, follow_symlinks=False)
                    except FileNotFoundError:
                        if candidate_present:
                            raise MimeRecoveryError('記録された候補が存在しません')
                    else:
                        if not candidate_present:
                            raise MimeRecoveryError('同名の候補が存在します')
                    if staged is None:
                        _reject_temporaries(config)
                        current = _read(config)
                        if (current != (None if observed['config_absent'] else before)
                                or (current is not None and _file_identity(config) != observed['file_identity'])):
                            raise MimeRecoveryError('保護設定の予定先が変更されました')
                        state = 'intent'
                    else:
                        if observed['config_absent']:
                            state = _observe_absent_guard_publication(config, intent['temporary'], planned,
                                                                      staged['temporary_identity'])
                        else:
                            replacement = _observe_candidate_restoration_replacement(
                                config, intent['temporary'], before, observed['file_identity'],
                                planned, staged['temporary_identity'])
                            state = {'before-replace': 'staged', 'after-replace': 'published'}[replacement]
                        if registry.MIME_GUARD_PUBLISH not in names and state != 'staged':
                            raise MimeRecoveryError('保護設定の公開は許可されていません')
                    if not candidate_default_probe.candidate_preflight(planned, observed['effective_id'], DESKTOP_ID):
                        raise MimeRecoveryError('保護設定の実効既定を確認できません')
                    return state
                state = check()
                if (candidate_default_probe._query_effective() != observed['effective_id'] or check() != state
                        or candidate_default_probe._query_effective() != observed['effective_id']
                        or handle.mime_names() != names or handle.names() != {registry.COMMITTED}
                        or handle.read(registry.COMMITTED) != committed or handle.read(registry.MIME_GUARD_INTENT) != raw
                        or any(handle.read(name) != item for name, item in records.items())
                        or (staged is not None and handle.read(registry.MIME_GUARD_STAGED) != staged_raw)
                        or (registry.MIME_GUARD_PUBLISH in names and handle.read(registry.MIME_GUARD_PUBLISH) != publish_raw)):
                    raise MimeRecoveryError('保護設定の確認中に状態が変更されました')
                return state
            finally:
                os.close(apps)
        finally:
            os.close(config)
    except (OSError, KeyError, TypeError, ValueError, installation_paths.InstallationPathError,
            candidate_default_probe.CandidateProbeError) as error:
        raise MimeRecoveryError(f'保護設定の公開状態を確認できません: {error}') from error


def _stage_experimental_guard_temporary(handle):
    """Create a private guard file; an unrecorded interruption is retained."""
    if _observe_experimental_guard_application(handle) != 'intent':
        raise MimeRecoveryError('保護設定の一時実体を作成できません')
    intent, value = _load_json(handle, registry.MIME_GUARD_INTENT)
    _, draft = _load_json(handle, registry.MIME_GUARD_PLAN)
    planned = handle.read(registry.MIME_GUARD_PLANNED)[0]
    config = _open_target(draft['observation']['target_directory'])
    fd = None
    try:
        if _observe_experimental_guard_application(handle) != 'intent':
            raise MimeRecoveryError('保護設定の適用予定が変更されました')
        _check_parent(config, draft['observation'])
        installation_paths.verify_xdg_directory_path(draft['observation']['target_directory'], config)
        fd = os.open(value['temporary'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        mode = 0o600 if draft['observation']['config_absent'] else draft['observation']['file_identity'][2]
        os.fchmod(fd, mode)
        view = memoryview(planned)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise MimeRecoveryError('保護設定の一時実体を書き込めません')
            view = view[count:]
        os.fsync(fd)
        info = os.fstat(fd)
        identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        os.fsync(config)
        if draft['observation']['config_absent']:
            state = _observe_absent_guard_publication(config, value['temporary'], planned, identity)
        else:
            before = handle.read(registry.MIME_GUARD_BEFORE)[0]
            state = _observe_candidate_restoration_replacement(
                config, value['temporary'], before, draft['observation']['file_identity'], planned, identity)
        if state not in ('staged', 'before-replace'):
            raise MimeRecoveryError('保護設定の一時実体を確認できません')
        record = {'schema': 1, 'kind': 'guard-staged',
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'temporary_identity': identity}
        handle.create(registry.MIME_GUARD_STAGED, _json(record))
        return _observe_experimental_guard_application(handle)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(config)


def _publish_experimental_guard(handle):
    """Record authority, then publish only the bound guard file."""
    if registry.MIME_GUARD_PUBLISH not in handle.mime_names():
        if _observe_experimental_guard_application(handle) != 'staged':
            raise MimeRecoveryError('保護設定の公開を開始できません')
        staged = handle.read(registry.MIME_GUARD_STAGED)
        record = {'schema': 1, 'kind': 'guard-publish-experiment', 'authorizes_publish': True,
                  'staged_sha256': hashlib.sha256(staged[0]).hexdigest(), 'staged_identity': staged[1]}
        handle.create(registry.MIME_GUARD_PUBLISH, _json(record))
    _, intent = _load_json(handle, registry.MIME_GUARD_INTENT)
    _, draft = _load_json(handle, registry.MIME_GUARD_PLAN)
    config = _open_target(draft['observation']['target_directory'])
    try:
        state = _observe_experimental_guard_application(handle)
        _check_parent(config, draft['observation'])
        installation_paths.verify_xdg_directory_path(draft['observation']['target_directory'], config)
        if state == 'staged':
            if draft['observation']['config_absent']:
                os.link(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config,
                        follow_symlinks=False)
            else:
                os.replace(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
            os.fsync(config)
            state = _observe_experimental_guard_application(handle)
        if state == 'linked':
            os.unlink(intent['temporary'], dir_fd=config)
            os.fsync(config)
            state = _observe_experimental_guard_application(handle)
        if state != 'published':
            raise MimeRecoveryError('保護設定の公開が未完了です')
        os.fsync(config)
        if _observe_experimental_guard_application(handle) != 'published':
            raise MimeRecoveryError('保護設定の公開後に状態が変更されました')
        return state
    finally:
        os.close(config)


def _experimental_guarded_candidate_step(handle):
    """Prepare or create a candidate while retaining the experimental guard."""
    import candidate_desktop
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き候補の実験は利用できません')
    guard = (registry.MIME_GUARD_DRAFT_RECORDS |
             {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH})
    names = handle.mime_names()
    extras = names - guard
    complete = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if not guard <= names or extras not in (set(), {registry.DESKTOP_PREPARE}, complete):
        raise MimeRecoveryError('保護付き候補の記録が未対応です')
    saved = {name: handle.read(name) for name in guard}
    class GuardView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - guard
    if _observe_experimental_guard_application(GuardView(), candidate_present=(extras == complete)) != 'published':
        raise MimeRecoveryError('保護設定の公開を確認できません')
    if not extras:
        candidate_desktop._prepare(CandidateView())
        expected = {registry.DESKTOP_PREPARE}
        candidate_present = False
    elif extras == {registry.DESKTOP_PREPARE}:
        candidate_desktop._create(CandidateView())
        expected = complete
        candidate_present = True
        candidate_desktop._validate_candidate(CandidateView())
    else:
        expected = complete
        candidate_present = True
        candidate_desktop._validate_candidate(CandidateView())
    if (handle.mime_names() != guard | expected
            or _observe_experimental_guard_application(GuardView(), candidate_present=candidate_present) != 'published'
            or any(handle.read(name) != item for name, item in saved.items())):
        raise MimeRecoveryError('保護付き候補の確認中に記録が変更されました')
    if candidate_present:
        candidate_desktop._validate_candidate(CandidateView())
    return 'created' if candidate_present else 'prepared'


def _stage_experimental_guarded_association(handle):
    """Bind candidate association intent to the verified guard and old commit."""
    if _experimental_guarded_candidate_step(handle) != 'created':
        raise MimeRecoveryError('保護付き候補の実体が未完成です')
    if handle.mime_names() & {registry.MIME_GUARD_SOURCE, registry.MIME_GUARD_ASSOC_INTENT,
                              registry.MIME_GUARD_ASSOC_ACTIVE}:
        raise MimeRecoveryError('保護付き候補の関連付け記録が既にあります')
    committed = handle.read(registry.COMMITTED)
    guard_planned = handle.read(registry.MIME_GUARD_PLANNED)[0]
    planned = plan_candidate_association(guard_planned, DESKTOP_ID)
    handle.create(registry.MIME_GUARD_SOURCE, committed[0])
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_GUARD_SOURCE}
    if (_experimental_guarded_candidate_step(SourceView()) != 'created'
            or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.MIME_GUARD_SOURCE)[0] != committed[0]):
        raise MimeRecoveryError('保護付き候補の関連付け前に状態が変更されました')
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    intent = {'schema': 1, 'kind': 'guarded-candidate-association', 'authorizes_write': False,
              'committed_identity': committed[1], 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
              'planned_sha256': hashlib.sha256(planned).hexdigest(),
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    if (handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の関連付け記録が変更されました')
    handle.create(registry.MIME_GUARD_ASSOC_INTENT, _json(intent))
    return _observe_experimental_guarded_association(handle)


def _observe_experimental_guarded_association(handle, *, allow_unrelated=False, allowed_temporary=None,
                                              _rearmed_identity=None, _independent=False):
    """Observe an association before or after its separately journalled apply."""
    import candidate_desktop
    if (type(allow_unrelated) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き候補の関連付け実験は利用できません')
    if (_rearmed_identity is not None and (not allow_unrelated or not isinstance(_rearmed_identity, list)
            or len(_rearmed_identity) != 3 or any(type(part) is not int or part < 0 for part in _rearmed_identity))):
        raise MimeRecoveryError('保護付き候補の再利用実体が不正です')
    guard = (registry.MIME_GUARD_DRAFT_RECORDS |
             {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH})
    desktop = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    originals = guard | desktop | {registry.MIME_GUARD_SOURCE}
    names = handle.mime_names()
    if not originals | {registry.MIME_GUARD_ASSOC_INTENT} <= names:
        raise MimeRecoveryError('保護付き候補の関連付け記録が不足しています')
    raw, intent = _load_json(handle, registry.MIME_GUARD_ASSOC_INTENT)
    if (not isinstance(intent, dict) or set(intent) != {'schema', 'kind', 'authorizes_write',
                                                        'committed_identity', 'committed_sha256',
                                                        'planned_sha256', 'records'}
            or type(intent['schema']) is not int or intent['schema'] != 1
            or intent['kind'] != 'guarded-candidate-association' or intent['authorizes_write'] is not False
            or raw[0] != _json(intent) or not isinstance(intent['records'], dict)
            or set(intent['records']) != originals):
        raise MimeRecoveryError('保護付き候補の関連付け予定が不正です')
    records = {name: handle.read(name) for name in originals}
    if intent['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in records.items()}:
        raise MimeRecoveryError('保護付き候補の元記録が変更されました')
    source = records[registry.MIME_GUARD_SOURCE][0]
    if hashlib.sha256(source).hexdigest() != intent['committed_sha256']:
        raise MimeRecoveryError('保護付き候補の元の確定記録が一致しません')
    layout = installation_paths.release_layout()
    previous = installation_operation.parse(source, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    guard_planned = records[registry.MIME_GUARD_PLANNED][0]
    planned = plan_candidate_association(guard_planned, DESKTOP_ID)
    if (intent['planned_sha256'] != hashlib.sha256(planned).hexdigest()
            or previous['mime_recovery'] is not None):
        raise MimeRecoveryError('保護付き候補の関連付け予定が一致しません')
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    class GuardView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (desktop | registry.MIME_RECORDS |
                {registry.MIME_GUARD_SOURCE, registry.MIME_GUARD_ASSOC_INTENT, registry.MIME_GUARD_ASSOC_ACTIVE})
    base = {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    active = registry.MIME_GUARD_ASSOC_ACTIVE in names
    extra = names - originals - {registry.MIME_GUARD_ASSOC_INTENT, registry.MIME_GUARD_ASSOC_ACTIVE}
    if extra not in (set(), base, base | {registry.MIME_METADATA}):
        raise MimeRecoveryError('保護付き候補の関連付け途中を確認できません')
    committed = handle.read(registry.COMMITTED)
    prepared_records = {name: handle.read(name) for name in base} if base <= extra else {}
    if active:
        active_raw, active_value = _load_json(handle, registry.MIME_GUARD_ASSOC_ACTIVE)
        expected = {'schema': 1, 'kind': 'guarded-candidate-association-active', 'authorizes_apply': True,
                    'intent_sha256': hashlib.sha256(raw[0]).hexdigest(), 'intent_identity': raw[1],
                    'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                for name, item in prepared_records.items()}}
        if not prepared_records or active_value != expected or active_raw[0] != _json(expected):
            raise MimeRecoveryError('保護付き候補の適用記録が一致しません')
    if prepared_records:
        _, snapshot, prepared = _prepared(CandidateView())
        staged_value = json.loads(records[registry.MIME_GUARD_STAGED][0])
        if (snapshot[0] != guard_planned or prepared['before_absent']
                or prepared['before_identity'] != staged_value['temporary_identity']
                or prepared_records[registry.MIME_APPLIED][0] != planned):
            raise MimeRecoveryError('保護設定と候補の関連付け記録が一致しません')
    if registry.MIME_METADATA not in extra:
        if (committed[0] != source or committed[1] != intent['committed_identity']
                or _observe_experimental_guard_application(GuardView(), candidate_present=True) != 'published'):
            raise MimeRecoveryError('保護付き候補の関連付け前の状態が一致しません')
        candidate_desktop._validate_candidate(CandidateView(), prepared=bool(prepared_records))
        state = 'prepared' if prepared_records else 'candidate'
        if active and state != 'prepared':
            raise MimeRecoveryError('保護付き候補の適用記録が早すぎます')
    else:
        if not active:
            raise MimeRecoveryError('保護付き候補の適用は許可されていません')
        record = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
        identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
        if (record['operation'] != 'mime-change' or record['previous'] != {'sha256': intent['committed_sha256']}
                or metadata != dict(prepared, applied_sha256=hashlib.sha256(planned).hexdigest(),
                                    applied_identity=identity, planned=True)
                or metadata_raw[0] != _json(metadata) or record['mime_recovery'] != _reference(metadata)):
            raise MimeRecoveryError('保護付き候補の確定記録が一致しません')
        if _rearmed_identity is not None:
            identity = _rearmed_identity
        candidate_config = planned
        if allow_unrelated:
            config = _open_target(prepared['target_directory'])
            try:
                _check_parent(config, prepared)
                installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                _reject_temporaries(config, allowed=allowed_temporary)
                candidate_config = _read(config)
                if (candidate_config is None or _file_identity(config) != identity
                        or _directory_target_lines(candidate_config) != _directory_target_lines(planned)):
                    raise MimeRecoveryError('保護付き候補の対象設定が変更されました')
            finally:
                os.close(config)
        candidate_desktop._validate_candidate(CandidateView(), after_config=candidate_config, after_identity=identity,
                                              metadata_ready=True, active=True, independent=_independent)
        state = 'applied'
    if (handle.mime_names() != names or handle.names() != {registry.COMMITTED}
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.MIME_GUARD_ASSOC_INTENT) != raw
            or any(handle.read(name) != item for name, item in records.items())
            or any(handle.read(name) != item for name, item in prepared_records.items())
            or (active and handle.read(registry.MIME_GUARD_ASSOC_ACTIVE) != active_raw)):
        raise MimeRecoveryError('保護付き候補の確認中に記録が変更されました')
    return state


def _resume_experimental_guarded_association(handle):
    """Prepare and apply the recorded association only in the experiment."""
    state = _observe_experimental_guarded_association(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    if state == 'candidate':
        planned = plan_candidate_association(handle.read(registry.MIME_GUARD_PLANNED)[0], DESKTOP_ID)
        begin(planned=planned, candidate=True, _candidate_registration=True, _separate_candidate=True,
              _experimental_handle=CandidateView())
        state = _observe_experimental_guarded_association(handle)
    if state == 'prepared':
        if registry.MIME_GUARD_ASSOC_ACTIVE not in handle.mime_names():
            raw = handle.read(registry.MIME_GUARD_ASSOC_INTENT)
            names = {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
            records = {name: handle.read(name) for name in names}
            active = {'schema': 1, 'kind': 'guarded-candidate-association-active', 'authorizes_apply': True,
                      'intent_sha256': hashlib.sha256(raw[0]).hexdigest(), 'intent_identity': raw[1],
                      'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                  for name, item in records.items()}}
            if _observe_experimental_guarded_association(handle) != 'prepared':
                raise MimeRecoveryError('保護付き候補の適用前に状態が変更されました')
            handle.create(registry.MIME_GUARD_ASSOC_ACTIVE, _json(active))
        if _observe_experimental_guarded_association(handle) != 'prepared':
            raise MimeRecoveryError('保護付き候補の適用状態が変更されました')
        apply_planned(_candidate_registration=True, _separate_candidate=True, _experimental_handle=CandidateView())
        state = _observe_experimental_guarded_association(handle)
    return state


def _explicit_candidate_observation(handle):
    """Observe an explicit default before registration; authorize no writes."""
    import candidate_default_probe
    import candidate_desktop
    import menu_registration
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or handle.mime_names() or not handle.menu_names()):
        raise MimeRecoveryError('明示既定の候補登録前を観測できません')
    committed, _, _ = candidate_desktop._validated_committed(handle)
    menu_registration.verify(handle)
    menus = {name: handle.read(name) for name in handle.menu_names()}
    observed = candidate_default_probe.observe(DESKTOP_ID)
    config = _open_target(observed['target_directory'])
    try:
        installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
        _reject_temporaries(config)
    finally:
        os.close(config)
    evidence = {'schema': 1, 'kind': 'explicit-candidate-observation', 'authorizes_write': False,
                'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                'menu': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                         for name, item in menus.items()},
                'observation': candidate_desktop._observed_record(observed)}
    if (candidate_default_probe.observe(DESKTOP_ID) != observed or handle.names() != {registry.COMMITTED}
            or handle.mime_names() or handle.read(registry.COMMITTED) != committed
            or handle.menu_names() != set(menus)
            or any(handle.read(name) != item for name, item in menus.items())):
        raise MimeRecoveryError('明示既定の候補登録前の観測中に状態が変更されました')
    return _json(evidence)


def _resume_explicit_candidate_observation(handle):
    """Revalidate a non-authorizing observation and preserve it on mismatch."""
    marker = registry.MIME_EXPLICIT_OBSERVATION
    if handle.mime_names() != {marker}:
        raise MimeRecoveryError('明示既定の観測記録が不足または競合しています')
    saved = handle.read(marker)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker}
    if (_explicit_candidate_observation(SourceView()) != saved[0]
            or handle.mime_names() != {marker} or handle.read(marker) != saved):
        raise MimeRecoveryError('明示既定の観測記録と現在の状態が一致しません')
    return saved


def _stage_explicit_candidate_observation(handle):
    evidence = _explicit_candidate_observation(handle)
    handle.create(registry.MIME_EXPLICIT_OBSERVATION, evidence)
    return _resume_explicit_candidate_observation(handle)


def _cancel_explicit_candidate_observation(handle):
    saved = _resume_explicit_candidate_observation(handle)
    if (_resume_explicit_candidate_observation(handle) != saved
            or handle.read(registry.MIME_EXPLICIT_OBSERVATION) != saved):
        raise MimeRecoveryError('明示既定の観測記録が変更されました')
    os.unlink(registry.MIME_EXPLICIT_OBSERVATION, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _observe_explicit_candidate_prepare(handle):
    """Validate an explicit-default observation and prepared desktop plan."""
    import candidate_desktop
    observation = registry.MIME_EXPLICIT_OBSERVATION
    prepare = registry.DESKTOP_PREPARE
    if handle.mime_names() != {observation, prepare}:
        raise MimeRecoveryError('明示既定の候補準備記録が不足または競合しています')
    saved, prepared = handle.read(observation), handle.read(prepare)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {observation, prepare}
    fresh = _explicit_candidate_observation(SourceView())
    committed, layout, _ = candidate_desktop._validated_committed(SourceView())
    evidence = json.loads(fresh)
    expected = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                'candidate_id': DESKTOP_ID,
                'candidate_sha256': hashlib.sha256(candidate_desktop._expected(layout)).hexdigest(),
                'candidate_mode': 0o600, 'observation': evidence['observation']}
    if (saved[0] != fresh or prepared[0] != _json(expected)
            or handle.mime_names() != {observation, prepare}
            or handle.read(observation) != saved or handle.read(prepare) != prepared
            or handle.read(registry.COMMITTED) != committed):
        raise MimeRecoveryError('明示既定の候補準備と観測が一致しません')
    return saved, prepared


def _stage_explicit_candidate_prepare(handle):
    """Persist a desktop preparation only, after rechecking the observation."""
    import candidate_desktop
    if handle.mime_names() == {registry.MIME_EXPLICIT_OBSERVATION, registry.DESKTOP_PREPARE}:
        return _observe_explicit_candidate_prepare(handle)
    saved = _resume_explicit_candidate_observation(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_EXPLICIT_OBSERVATION}
    if handle.read(registry.MIME_EXPLICIT_OBSERVATION) != saved:
        raise MimeRecoveryError('明示既定の観測記録が変更されました')
    candidate_desktop._prepare(CandidateView())
    return _observe_explicit_candidate_prepare(handle)


def _cancel_explicit_candidate_prepare(handle):
    saved, prepared = _observe_explicit_candidate_prepare(handle)
    if (_observe_explicit_candidate_prepare(handle) != (saved, prepared)
            or handle.read(registry.DESKTOP_PREPARE) != prepared):
        raise MimeRecoveryError('明示既定の候補準備記録が変更されました')
    handle.remove_desktop_record(registry.DESKTOP_PREPARE, prepared)
    _cancel_explicit_candidate_observation(handle)


def _observe_explicit_candidate_created(handle, *, prepared=False):
    """Authenticate a created candidate against its prior observation."""
    import candidate_desktop
    marker = registry.MIME_EXPLICIT_OBSERVATION
    if type(prepared) is not bool:
        raise MimeRecoveryError('明示既定の候補の観測条件が不正です')
    names = {marker, registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if prepared:
        names |= {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or handle.mime_names() != names):
        raise MimeRecoveryError('明示既定の候補実体を観測できません')
    saved, evidence = _load_json(handle, marker)
    fields = {'schema', 'kind', 'authorizes_write', 'committed', 'menu', 'observation'}
    if (not isinstance(evidence, dict) or set(evidence) != fields or saved[0] != _json(evidence)
            or type(evidence['schema']) is not int or evidence['schema'] != 1
            or evidence['kind'] != 'explicit-candidate-observation' or evidence['authorizes_write'] is not False):
        raise MimeRecoveryError('明示既定の観測記録が不正です')
    committed = handle.read(registry.COMMITTED)
    menus = {name: handle.read(name) for name in handle.menu_names()}
    if (not menus or evidence['committed'] != {'sha256': hashlib.sha256(committed[0]).hexdigest(),
                                                'identity': committed[1]}
            or evidence['menu'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                    for name, item in menus.items()}):
        raise MimeRecoveryError('明示既定の観測元記録が変更されました')
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker}
    prepare, metadata, observed = candidate_desktop._validate_candidate(CandidateView(), prepared=prepared)
    association = {name: handle.read(name) for name in names - {marker, registry.DESKTOP_PREPARE,
                                                               registry.DESKTOP_METADATA}}
    if prepared:
        _, snapshot, plan = _prepared(CandidateView())
        before = None if plan['before_absent'] else snapshot[0]
        if (plan_candidate_association(before, DESKTOP_ID) != association[registry.MIME_APPLIED][0]
                or (None if before is None else hashlib.sha256(before).hexdigest()) != observed['config_sha256']):
            raise MimeRecoveryError('明示既定の候補関連付け予定が一致しません')
    if (observed != evidence['observation'] or handle.names() != {registry.COMMITTED}
            or handle.mime_names() != names or handle.read(marker) != saved
            or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.DESKTOP_PREPARE) != prepare
            or handle.read(registry.DESKTOP_METADATA) != metadata
            or any(handle.read(name) != item for name, item in association.items())
            or handle.menu_names() != set(menus)
            or any(handle.read(name) != item for name, item in menus.items())):
        raise MimeRecoveryError('明示既定の候補と観測記録が一致しません')
    return saved, prepare, metadata


def _stage_explicit_candidate_create(handle):
    """Create only a candidate whose preparation is tied to the observation."""
    import candidate_desktop
    marker = registry.MIME_EXPLICIT_OBSERVATION
    if handle.mime_names() == {marker, registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}:
        return _observe_explicit_candidate_created(handle)
    saved, prepared = _observe_explicit_candidate_prepare(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker}
    if (handle.read(marker) != saved or handle.read(registry.DESKTOP_PREPARE) != prepared):
        raise MimeRecoveryError('明示既定の候補準備が変更されました')
    candidate_desktop._create(CandidateView())
    return _observe_explicit_candidate_created(handle)


def _stage_explicit_candidate_association_plan(handle):
    """Save an association plan without authorizing or applying it."""
    marker = registry.MIME_EXPLICIT_OBSERVATION
    complete = {marker, registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA,
                registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    if handle.mime_names() == complete:
        return _observe_explicit_candidate_created(handle, prepared=True)
    saved, prepare, metadata = _observe_explicit_candidate_created(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker}
    _, evidence = _load_json(handle, marker)
    config = _open_target(evidence['observation']['target_directory'])
    try:
        current = _read(config)
        planned = plan_candidate_association(current, DESKTOP_ID)
    finally:
        os.close(config)
    if (_observe_explicit_candidate_created(handle) != (saved, prepare, metadata)):
        raise MimeRecoveryError('明示既定の関連付け予定前に状態が変更されました')
    begin(planned=planned, candidate=True, _candidate_registration=True, _separate_candidate=True,
          _experimental_handle=CandidateView())
    return _observe_explicit_candidate_created(handle, prepared=True)


def _explicit_association_evidence(handle):
    """Bind all planned association records without permitting application."""
    _observe_explicit_candidate_created(handle, prepared=True)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    evidence = {'schema': 1, 'kind': 'explicit-association-intent', 'authorizes_write': False,
                'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                            for name, item in records.items()}}
    _observe_explicit_candidate_created(handle, prepared=True)
    if (handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('明示既定の関連付け予定の記録中に状態が変更されました')
    return _json(evidence)


def _resume_explicit_association_intent(handle):
    marker = registry.MIME_EXPLICIT_ASSOC_INTENT
    source = registry.MIME_EXPLICIT_ASSOC_SOURCE
    if not {marker, source} <= handle.mime_names():
        raise MimeRecoveryError('明示既定の関連付け予定記録がありません')
    saved = handle.read(marker)
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker, source}
    evidence = json.loads(_explicit_association_evidence(SourceView()))
    evidence['source'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(), 'identity': snapshot[1]}
    if (snapshot[0] != handle.read(registry.COMMITTED)[0] or _json(evidence) != saved[0]
            or handle.read(source) != snapshot or handle.read(marker) != saved):
        raise MimeRecoveryError('明示既定の関連付け予定記録が一致しません')
    return saved


def _stage_explicit_association_intent(handle):
    marker = registry.MIME_EXPLICIT_ASSOC_INTENT
    source = registry.MIME_EXPLICIT_ASSOC_SOURCE
    if marker in handle.mime_names():
        return _resume_explicit_association_intent(handle)
    if source in handle.mime_names():
        raise MimeRecoveryError('未完成の明示既定の元記録があるため保全停止します')
    _explicit_association_evidence(handle)
    committed = handle.read(registry.COMMITTED)
    handle.create(source, committed[0])
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {source}
    evidence = json.loads(_explicit_association_evidence(SourceView()))
    if (snapshot[0] != committed[0] or handle.read(registry.COMMITTED) != committed
            or handle.read(source) != snapshot):
        raise MimeRecoveryError('明示既定の関連付け元記録が変更されました')
    evidence['source'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(), 'identity': snapshot[1]}
    handle.create(marker, _json(evidence))
    return _resume_explicit_association_intent(handle)


def _stage_explicit_association_active(handle):
    """Record application authority only after the complete plan is rechecked."""
    active = registry.MIME_EXPLICIT_ASSOC_ACTIVE
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {active}
    intent = _resume_explicit_association_intent(SourceView())
    if active in handle.mime_names():
        raw = handle.read(active)
    else:
        raw = None
    source = handle.read(registry.MIME_EXPLICIT_ASSOC_SOURCE)
    value = {'schema': 1, 'kind': 'explicit-association-active', 'authorizes_apply': True,
             'intent': {'sha256': hashlib.sha256(intent[0]).hexdigest(), 'identity': intent[1]},
             'source': {'sha256': hashlib.sha256(source[0]).hexdigest(), 'identity': source[1]}}
    if (_resume_explicit_association_intent(SourceView()) != intent
            or handle.read(registry.MIME_EXPLICIT_ASSOC_SOURCE) != source):
        raise MimeRecoveryError('明示既定の関連付け許可前に状態が変更されました')
    if raw is None:
        handle.create(active, _json(value))
        raw = handle.read(active)
    if raw[0] != _json(value) or handle.read(active) != raw:
        raise MimeRecoveryError('明示既定の関連付け許可記録が一致しません')
    return raw


def _observe_explicit_association_applied(handle, *, allowed_temporary=None, rearmed_identity=None, independent=False):
    """Observe a fully committed explicit-default association and its origin."""
    import candidate_desktop
    marker, source_name, intent_name, active_name = (registry.MIME_EXPLICIT_OBSERVATION,
        registry.MIME_EXPLICIT_ASSOC_SOURCE, registry.MIME_EXPLICIT_ASSOC_INTENT, registry.MIME_EXPLICIT_ASSOC_ACTIVE)
    base = {marker, registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA,
            registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    names = base | {source_name, intent_name, active_name, registry.MIME_METADATA}
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or handle.mime_names() != names):
        raise MimeRecoveryError('明示既定の関連付け確定状態を観測できません')
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    source, intent, active = records[source_name], records[intent_name], records[active_name]
    try:
        observation = json.loads(records[marker][0], object_pairs_hook=registry.foundation._unique_pairs)
        intention = json.loads(intent[0], object_pairs_hook=registry.foundation._unique_pairs)
        enabled = json.loads(active[0], object_pairs_hook=registry.foundation._unique_pairs)
    except (ValueError, TypeError) as error:
        raise MimeRecoveryError('明示既定の関連付け記録が不正です') from error
    reference = lambda item: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    if (not isinstance(observation, dict) or set(observation) !=
            {'schema', 'kind', 'authorizes_write', 'committed', 'menu', 'observation'}
            or records[marker][0] != _json(observation) or type(observation['schema']) is not int
            or observation['schema'] != 1
            or observation['kind'] != 'explicit-candidate-observation' or observation['authorizes_write'] is not False
            or not isinstance(intention, dict) or set(intention) !=
               {'schema', 'kind', 'authorizes_write', 'committed', 'records', 'source'}
            or type(intention['schema']) is not int or intention['authorizes_write'] is not False
            or intention != {'schema': 1, 'kind': 'explicit-association-intent', 'authorizes_write': False,
                             'committed': observation['committed'],
                             'records': {name: reference(records[name]) for name in base}, 'source': reference(source)}
            or intent[0] != _json(intention)
            or not isinstance(enabled, dict) or type(enabled.get('schema')) is not int
            or enabled.get('authorizes_apply') is not True
            or enabled != {'schema': 1, 'kind': 'explicit-association-active', 'authorizes_apply': True,
                           'intent': reference(intent), 'source': reference(source)}
            or active[0] != _json(enabled)
            or not isinstance(observation['committed'], dict)
            or observation['committed'].get('sha256') != hashlib.sha256(source[0]).hexdigest()):
        raise MimeRecoveryError('明示既定の関連付けの来歴が一致しません')
    menus = {name: handle.read(name) for name in handle.menu_names()}
    if not menus or observation['menu'] != {name: reference(item) for name, item in menus.items()}:
        raise MimeRecoveryError('明示既定のメニュー記録が変更されました')
    layout = installation_paths.release_layout()
    old = installation_operation.parse(source[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    current = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker, source_name, intent_name, active_name}
    view = CandidateView()
    _, snapshot, prepared = _prepared(view)
    metadata_raw, metadata = _load_json(view, registry.MIME_METADATA)
    planned = records[registry.MIME_APPLIED][0]
    saved_identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    identity = saved_identity if rearmed_identity is None else rearmed_identity
    before = None if prepared['before_absent'] else snapshot[0]
    if (old['mime_recovery'] is not None or old['operation'] == 'uninstall'
            or not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(planned).hexdigest(),
                                applied_identity=saved_identity, planned=True) or metadata_raw[0] != _json(metadata)
            or plan_candidate_association(before, DESKTOP_ID) != planned
            or current != dict(old, operation='mime-change', mime_recovery=_reference(metadata), prune=None,
                               uninstall=None, previous={'sha256': installation_operation.previous_digest(source[0])})):
        raise MimeRecoveryError('明示既定の関連付け前後の確定記録が一致しません')
    config = _open_target(prepared['target_directory'])
    try:
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config, allowed=allowed_temporary)
        current_config = _read(config)
        if (current_config is None or _directory_target_lines(current_config) != _directory_target_lines(planned)
                or _file_identity(config) != identity):
            raise MimeRecoveryError('明示既定の適用後設定が変更されました')
        _, _, observed = candidate_desktop._validate_candidate(view, after_config=current_config,
            after_identity=identity, metadata_ready=True, active=True, independent=independent)
        if (observed != observation['observation'] or prepared['before_absent'] != observed['config_absent']
                or (None if before is None else hashlib.sha256(before).hexdigest()) != observed['config_sha256']
                or handle.names() != {registry.COMMITTED}
                or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())
                or handle.menu_names() != set(menus) or any(handle.read(name) != item for name, item in menus.items())
                or _read(config) != current_config or _file_identity(config) != identity):
            raise MimeRecoveryError('明示既定の関連付け確定中に状態が変更されました')
    finally:
        os.close(config)
    return 'applied'


def _apply_explicit_association_experiment(handle):
    """Apply a verified explicit-default association under the experiment lock."""
    marker, source, intent, active = (registry.MIME_EXPLICIT_OBSERVATION, registry.MIME_EXPLICIT_ASSOC_SOURCE,
                                      registry.MIME_EXPLICIT_ASSOC_INTENT, registry.MIME_EXPLICIT_ASSOC_ACTIVE)
    if registry.MIME_METADATA in handle.mime_names():
        return _observe_explicit_association_applied(handle)
    _stage_explicit_association_active(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker, source, intent, active}
    apply_planned(_candidate_registration=True, _separate_candidate=True, _experimental_handle=CandidateView())
    return _observe_explicit_association_applied(handle)


def _resume_explicit_candidate_experiment(handle):
    """Drive only the recorded, supported explicit-default registration states."""
    marker = registry.MIME_EXPLICIT_OBSERVATION
    desktop = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    planned = {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    intent = {registry.MIME_EXPLICIT_ASSOC_SOURCE, registry.MIME_EXPLICIT_ASSOC_INTENT}
    active = registry.MIME_EXPLICIT_ASSOC_ACTIVE
    for _ in range(8):
        names = handle.mime_names()
        if names == {marker}:
            _stage_explicit_candidate_prepare(handle)
        elif names == {marker, registry.DESKTOP_PREPARE}:
            _stage_explicit_candidate_create(handle)
        elif names == {marker} | desktop:
            _stage_explicit_candidate_association_plan(handle)
        elif names == {marker} | desktop | planned:
            _stage_explicit_association_intent(handle)
        elif names in ({marker} | desktop | planned | intent,
                       {marker} | desktop | planned | intent | {active}):
            return _apply_explicit_association_experiment(handle)
        elif registry.MIME_METADATA in names:
            return _observe_explicit_association_applied(handle)
        else:
            raise MimeRecoveryError('明示既定の候補登録途中を自動的に再開できません')
    raise MimeRecoveryError('明示既定の候補登録の実験が未完了です')


def _observe_unguarded_candidate(handle, *, allowed_temporary=None, rearmed_identity=None, independent=False):
    """Accept only a candidate tied to the new explicit-default protocol."""
    if not registry.MIME_EXPLICIT_RECORDS <= handle.mime_names():
        raise MimeRecoveryError('明示既定の候補は新旧の来歴を確認できないため保全停止します')
    return _observe_explicit_association_applied(handle, allowed_temporary=allowed_temporary,
        rearmed_identity=rearmed_identity, independent=independent)


def _validate_guarded_candidate_anchor(handle, anchor_name, *, allowed_temporary=None, independent=False):
    """Validate a compacted candidate identity against its original guard."""
    if anchor_name not in registry.MIME_GUARD_ANCHORS:
        raise MimeRecoveryError('保護付き候補の再利用記録名が不正です')
    raw, value = _load_json(handle, anchor_name)
    if isinstance(value, dict) and type(value.get('schema')) is int and value['schema'] == 3:
        if (raw[0] != _json(value) or _validate_two_maintenance_anchor_plan(
                handle, value, allowed_temporary=allowed_temporary, independent=independent) != 'applied'
                or handle.read(anchor_name) != raw):
            raise MimeRecoveryError('２回の保守後の候補記録が変更されました')
        return raw, value
    fields = {'schema', 'kind', 'committed', 'base_records', 'target_identity'}
    if (not isinstance(value, dict) or type(value.get('schema')) is not int
            or value['schema'] not in (1, 2)
            or set(value) != fields | ({'origin_identity'} if value['schema'] == 2 else set())
            or value['kind'] != 'guarded-candidate-anchor'
            or raw[0] != _json(value) or not isinstance(value['base_records'], dict)):
        raise MimeRecoveryError('保護付き候補の再利用記録が不正です')
    committed = handle.read(registry.COMMITTED)
    base = set(value['base_records'])
    if not base <= handle.mime_names():
        raise MimeRecoveryError('保護付き候補の再利用元記録が不足しています')
    records = {name: handle.read(name) for name in base}
    if (value['committed'] != {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]}
            or value['base_records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                         for name, item in records.items()}):
        raise MimeRecoveryError('保護付き候補の再利用元記録が変更されました')
    origin_name = registry.MIME_GUARD_MAINTENANCE_SOURCE
    if value['schema'] == 2:
        identity = value['origin_identity']
        if (origin_name not in base or not isinstance(identity, list) or len(identity) != 2
                or any(type(part) is not int or part < 0 for part in identity)):
            raise MimeRecoveryError('保守後の候補の元記録が不正です')
        layout = installation_paths.release_layout()
        installation_operation.observe_maintenance_transition(
            records[origin_name][0], committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        import candidate_desktop
        candidate_desktop._validated_committed(handle, active=True, independent=independent)
    class BaseView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return (handle.mime_names() & base) - ({origin_name} if value['schema'] == 2 else set())
        def read(self, name):
            if value['schema'] == 2 and name == registry.COMMITTED:
                return records[origin_name][0], value['origin_identity']
            return handle.read(name)
    if registry.MIME_GUARD_ASSOC_INTENT in base:
        observed = _observe_experimental_guarded_association(BaseView(), allow_unrelated=True,
                     allowed_temporary=allowed_temporary, _rearmed_identity=value['target_identity'],
                     _independent=(independent or value['schema'] == 2))
    else:
        observed = _observe_unguarded_candidate(BaseView(), allowed_temporary=allowed_temporary,
                                                rearmed_identity=value['target_identity'],
                                                independent=(independent or value['schema'] == 2))
    if (observed != 'applied'
            or handle.read(anchor_name) != raw or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の再利用状態が変更されました')
    return raw, value


def _validate_two_maintenance_anchor_plan(handle, value, *, allowed_temporary=None, independent=False):
    """Independently inspect a two-transition anchor proposal, without publishing it."""
    fields = {'schema', 'kind', 'committed', 'base_records', 'target_identity',
              'origin_identity', 'previous_source'}
    origin = registry.MIME_GUARD_MAINTENANCE_SOURCE
    previous = registry.MIME_REPEAT_MAINTENANCE_SOURCE
    if (type(independent) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or not isinstance(value, dict) or set(value) != fields or type(value['schema']) is not int
            or value['schema'] != 3 or value['kind'] != 'guarded-candidate-anchor'
            or value['previous_source'] != previous or not isinstance(value['base_records'], dict)
            or not isinstance(value['origin_identity'], list) or len(value['origin_identity']) != 2
            or any(type(part) is not int or part < 0 for part in value['origin_identity'])):
        raise MimeRecoveryError('２回の保守後の候補結合案が不正です')
    base = set(value['base_records'])
    names = handle.mime_names()
    if not {origin, previous} <= base or not base <= names:
        raise MimeRecoveryError('２回の保守後の候補元記録が不足しています')
    committed = handle.read(registry.COMMITTED)
    records = {name: handle.read(name) for name in base}
    def reference(item):
        return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    if (value['committed'] != reference(committed)
            or value['base_records'] != {name: reference(item) for name, item in records.items()}):
        raise MimeRecoveryError('２回の保守後の候補元記録が変更されました')
    layout = installation_paths.release_layout()
    installation_operation.observe_maintenance_transition(records[origin][0], records[previous][0],
        parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    installation_operation.observe_maintenance_transition(records[previous][0], committed[0],
        parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    import candidate_desktop
    candidate_desktop._validated_committed(handle, active=True, independent=independent)
    class BaseView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return (handle.mime_names() & base) - {origin, previous}
        def read(self, name):
            if name == registry.COMMITTED:
                return records[origin][0], value['origin_identity']
            return handle.read(name)
    if registry.MIME_GUARD_ASSOC_INTENT in base:
        observed = _observe_experimental_guarded_association(BaseView(), allow_unrelated=True,
                     allowed_temporary=allowed_temporary, _rearmed_identity=value['target_identity'],
                     _independent=True)
    else:
        observed = _observe_unguarded_candidate(BaseView(), allowed_temporary=allowed_temporary,
                                                rearmed_identity=value['target_identity'],
                                                independent=True)
    if (observed != 'applied' or handle.names() != {registry.COMMITTED}
            or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('２回の保守後の候補結合案の検証中に状態が変更されました')
    return 'applied'


def _observe_guarded_candidate_base(handle, *, allowed_temporary=None, independent=False):
    anchors = handle.mime_names() & registry.MIME_GUARD_ANCHORS
    if not anchors:
        if registry.MIME_GUARD_ASSOC_INTENT in handle.mime_names():
            return _observe_experimental_guarded_association(handle, allow_unrelated=True,
                                                              allowed_temporary=allowed_temporary,
                                                              _independent=independent)
        return _observe_unguarded_candidate(handle, allowed_temporary=allowed_temporary, independent=independent)
    if len(anchors) != 1:
        raise MimeRecoveryError('保護付き候補の再利用状態を確認できません')
    anchor = next(iter(anchors))
    _, value = _validate_guarded_candidate_anchor(handle, anchor, allowed_temporary=allowed_temporary,
                                                   independent=independent)
    if handle.mime_names() != set(value['base_records']) | {anchor}:
        raise MimeRecoveryError('保護付き候補の再利用記録に未完了の状態があります')
    return 'applied'


def _resume_guarded_candidate_experiment(handle):
    """Drive a guarded candidate registration under the experimental lock."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き候補登録の実験は利用できません')
    guard = registry.MIME_GUARD_DRAFT_RECORDS
    desktop = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    published = guard | {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH}
    for _ in range(12):
        names = handle.mime_names()
        if not names:
            _stage_experimental_guard_draft(handle)
        elif names in [set((registry.MIME_GUARD_PLAN, registry.MIME_GUARD_BEFORE,
                            registry.MIME_GUARD_PLANNED)[:i]) for i in range(1, 4)]:
            _resume_experimental_guard_draft(handle)
            _stage_experimental_guard_intent(handle)
        elif names == guard | {registry.MIME_GUARD_INTENT}:
            _stage_experimental_guard_temporary(handle)
        elif names in (guard | {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED}, published):
            if names == published and _observe_experimental_guard_application(handle) == 'published':
                _experimental_guarded_candidate_step(handle)
            else:
                _publish_experimental_guard(handle)
        elif names in (published | {registry.DESKTOP_PREPARE}, published | desktop):
            if _experimental_guarded_candidate_step(handle) == 'created':
                _stage_experimental_guarded_association(handle)
        elif registry.MIME_GUARD_ASSOC_INTENT in names:
            if _resume_experimental_guarded_association(handle) == 'applied':
                return 'applied'
        else:
            raise MimeRecoveryError('保護付き候補登録の途中状態を自動再開できません')
    raise MimeRecoveryError('保護付き候補登録の実験が未完了です')


def _guarded_default_draft_evidence(handle, *, allowed_temporary=None):
    """Observe a change proposal over an authenticated guarded candidate."""
    if _observe_guarded_candidate_base(handle, allowed_temporary=allowed_temporary) != 'applied':
        raise MimeRecoveryError('保護付き候補の関連付けが未完成です')
    names = handle.mime_names()
    if names & registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS:
        raise MimeRecoveryError('保護付き既定変更の案が既にあります')
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config, allowed=allowed_temporary)
        current = _read(config)
        identity = _file_identity(config)
        proposal = plan_guarded_default_change(records[registry.MIME_APPLIED][0], current, DESKTOP_ID)
        if (proposal.status != 'change-target' or proposal.content == current
                or _observe_guarded_candidate_base(handle, allowed_temporary=allowed_temporary) != 'applied'
                or _read(config) != current or _file_identity(config) != identity
                or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('保護付き既定変更の案または記録が変更されました')
        value = {'schema': 1, 'kind': 'guarded-default-change-draft', 'authorizes_write': False,
                 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                 'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in records.items()},
                 'current_identity': identity, 'current_sha256': hashlib.sha256(current).hexdigest(),
                 'proposed_sha256': hashlib.sha256(proposal.content).hexdigest()}
        return _json(value), current, proposal.content
    except (OSError, MimePlanError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'保護付き既定変更の案を確認できません: {error}') from error
    finally:
        os.close(config)


def _resume_guarded_default_draft(handle, *, allowed_temporary=None):
    """Complete an unchanged prefix of a draft; authorize no setting writes."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の案は利用できません')
    order = (registry.MIME_GUARD_DEFAULT_DRAFT, registry.MIME_GUARD_DEFAULT_CURRENT,
             registry.MIME_GUARD_DEFAULT_PROPOSED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS
    initial = handle.mime_names() & registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS
    if initial not in [set(order[:i]) for i in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護付き既定変更の案の作成順序が一致しません')
    for index in range(len(initial), len(order) + 1):
        names = handle.mime_names()
        if names & registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS != set(order[:index]):
            raise MimeRecoveryError('保護付き既定変更の案の作成順序が変更されました')
        saved = {name: handle.read(name) for name in order[:index]}
        fresh = _guarded_default_draft_evidence(SourceView(), allowed_temporary=allowed_temporary)
        if (any(saved[name][0] != fresh[position] for position, name in enumerate(order[:index]))
                or handle.mime_names() != names or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護付き既定変更の案と現在の状態が一致しません')
        if index < len(order):
            handle.create(order[index], fresh[index])
    return fresh


def _stage_guarded_default_draft(handle):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.mime_names() & registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS):
        raise MimeRecoveryError('保護付き既定変更の案を開始できません')
    evidence, _, _ = _guarded_default_draft_evidence(handle)
    handle.create(registry.MIME_GUARD_DEFAULT_DRAFT, evidence)
    return _resume_guarded_default_draft(handle)


def _guarded_default_apply_intent(handle, temporary, *, allowed_temporary=None):
    """Build a non-authorizing intent for an unchanged complete draft."""
    if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
        raise MimeRecoveryError('保護付き既定変更の一時名が不正です')
    names = handle.mime_names()
    if not registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS <= names:
        raise MimeRecoveryError('保護付き既定変更の案が未完成です')
    draft = _resume_guarded_default_draft(handle, allowed_temporary=allowed_temporary)
    if (allowed_temporary is not None and
            (not isinstance(allowed_temporary, tuple) or len(allowed_temporary) != 3
             or allowed_temporary[0] != temporary or allowed_temporary[1] != draft[2])):
        raise MimeRecoveryError('保護付き既定変更の一時実体が予定と一致しません')
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    if (_resume_guarded_default_draft(handle, allowed_temporary=allowed_temporary) != draft or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き既定変更の適用案が変更されました')
    return _json({'schema': 1, 'kind': 'guarded-default-change-apply-intent', 'authorizes_write': False,
                  'temporary': temporary,
                  'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}})


def _validate_guarded_default_apply_intent(handle, *, allowed_temporary=None):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の適用案は利用できません')
    name = registry.MIME_GUARD_DEFAULT_APPLY_INTENT
    saved, value = _load_json(handle, name)
    if not isinstance(value, dict) or saved[0] != _json(value):
        raise MimeRecoveryError('保護付き既定変更の適用案が不正です')
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - {name}
    names = handle.mime_names()
    if (_guarded_default_apply_intent(SourceView(), value.get('temporary'), allowed_temporary=allowed_temporary) != saved[0]
            or handle.mime_names() != names or handle.read(name) != saved):
        raise MimeRecoveryError('保護付き既定変更の適用案が変更されました')
    return saved


def _stage_guarded_default_apply_intent(handle):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or registry.MIME_GUARD_DEFAULT_APPLY_INTENT in handle.mime_names()):
        raise MimeRecoveryError('保護付き既定変更の適用案を開始できません')
    intent = _guarded_default_apply_intent(handle, '.dpane-mime-restore-' + secrets.token_hex(16))
    handle.create(registry.MIME_GUARD_DEFAULT_APPLY_INTENT, intent)
    return _validate_guarded_default_apply_intent(handle)


def _stage_guarded_default_temporary(handle):
    """Create and record an experimental temporary; never replace the target."""
    intent = _validate_guarded_default_apply_intent(handle)
    if registry.MIME_GUARD_DEFAULT_STAGED in handle.mime_names():
        raise MimeRecoveryError('保護付き既定変更の一時実体は記録済みです')
    value = json.loads(intent[0])
    draft = json.loads(handle.read(registry.MIME_GUARD_DEFAULT_DRAFT)[0])
    proposed = handle.read(registry.MIME_GUARD_DEFAULT_PROPOSED)[0]
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config)
        if _validate_guarded_default_apply_intent(handle) != intent:
            raise MimeRecoveryError('保護付き既定変更の適用案が変更されました')
        fd = os.open(value['temporary'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        try:
            os.fchmod(fd, draft['current_identity'][2])
            data = memoryview(proposed)
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise MimeRecoveryError('保護付き既定変更の一時実体を書込めません')
                data = data[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        finally:
            os.close(fd)
        os.fsync(config)
        if identity[:2] == draft['current_identity'][:2]:
            raise MimeRecoveryError('保護付き既定変更の実体が変更前と一致しています')
        allowed = (value['temporary'], proposed, identity)
        if _validate_guarded_default_apply_intent(handle, allowed_temporary=allowed) != intent:
            raise MimeRecoveryError('保護付き既定変更の一時実体作成中に状態が変更されました')
        staged = {'schema': 1, 'kind': 'guarded-default-change-staged', 'authorizes_write': False,
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'temporary_identity': identity}
        handle.create(registry.MIME_GUARD_DEFAULT_STAGED, _json(staged))
        return _validate_guarded_default_temporary(handle)
    finally:
        os.close(config)


def _validate_guarded_default_temporary(handle):
    name = registry.MIME_GUARD_DEFAULT_STAGED
    staged, value = _load_json(handle, name)
    intent = handle.read(registry.MIME_GUARD_DEFAULT_APPLY_INTENT)
    intent_value = json.loads(intent[0])
    identity = value.get('temporary_identity') if isinstance(value, dict) else None
    expected = {'schema': 1, 'kind': 'guarded-default-change-staged', 'authorizes_write': False,
                'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                'temporary_identity': identity}
    if value != expected or staged[0] != _json(expected):
        raise MimeRecoveryError('保護付き既定変更の一時実体記録が不正です')
    proposed = handle.read(registry.MIME_GUARD_DEFAULT_PROPOSED)[0]
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - {name}
    names = handle.mime_names()
    if (_validate_guarded_default_apply_intent(SourceView(),
            allowed_temporary=(intent_value.get('temporary'), proposed, identity)) != intent
            or handle.mime_names() != names or handle.read(name) != staged):
        raise MimeRecoveryError('保護付き既定変更の一時実体が変更されました')
    return staged


def _stage_guarded_default_replace(handle):
    """Bind an experimental replacement authority to all existing records."""
    name = registry.MIME_GUARD_DEFAULT_REPLACE
    if name in handle.mime_names():
        raise MimeRecoveryError('保護付き既定変更の置換記録が既にあります')
    staged = _validate_guarded_default_temporary(handle)
    names = handle.mime_names()
    records = {item: handle.read(item) for item in names}
    committed = handle.read(registry.COMMITTED)
    if (_validate_guarded_default_temporary(handle) != staged or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed
            or any(handle.read(item) != value for item, value in records.items())):
        raise MimeRecoveryError('保護付き既定変更の置換前に記録が変更されました')
    value = {'schema': 1, 'kind': 'guarded-default-change-replace', 'authorizes_replace': True,
             'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
             'records': {item: {'sha256': hashlib.sha256(raw[0]).hexdigest(), 'identity': raw[1]}
                         for item, raw in records.items()}}
    handle.create(name, _json(value))
    return _observe_guarded_default_replace(handle)


def _observe_guarded_default_replace(handle, *, allow_after_unrelated=False, allow_before_unrelated=False,
                                     allowed_after_temporary=None, independent=False):
    """Authenticate and observe either side of the experimental rename."""
    import candidate_desktop
    if (type(allow_after_unrelated) is not bool or type(allow_before_unrelated) is not bool
            or type(independent) is not bool
            or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き既定変更の置換実験は利用できません')
    name = registry.MIME_GUARD_DEFAULT_REPLACE
    raw, marker = _load_json(handle, name)
    names = handle.mime_names()
    source_names = names - {name}
    committed = handle.read(registry.COMMITTED)
    records = {item: handle.read(item) for item in source_names}
    expected = {'schema': 1, 'kind': 'guarded-default-change-replace', 'authorizes_replace': True,
                'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                'records': {item: {'sha256': hashlib.sha256(value[0]).hexdigest(), 'identity': value[1]}
                            for item, value in records.items()}}
    if marker != expected or raw[0] != _json(expected):
        raise MimeRecoveryError('保護付き既定変更の置換記録が一致しません')
    try:
        draft = json.loads(records[registry.MIME_GUARD_DEFAULT_DRAFT][0])
        intent = json.loads(records[registry.MIME_GUARD_DEFAULT_APPLY_INTENT][0])
        staged = json.loads(records[registry.MIME_GUARD_DEFAULT_STAGED][0])
        before = records[registry.MIME_GUARD_DEFAULT_CURRENT][0]
        after = records[registry.MIME_GUARD_DEFAULT_PROPOSED][0]
        associated = records[registry.MIME_APPLIED][0]
        _, _, prepared = _prepared(handle)
        class CandidateView:
            def __getattr__(self, item):
                return getattr(handle, item)
            def mime_names(self):
                return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
        class SourceView:
            def __getattr__(self, item):
                return getattr(handle, item)
            def mime_names(self):
                return handle.mime_names() - {name}
        config = _open_target(prepared['target_directory'])
        try:
            def check():
                _check_environment(prepared)
                _check_parent(config, prepared)
                installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                state = _observe_guarded_default_replacement(config, intent['temporary'], associated, before, after,
                                                            draft['current_identity'], staged['temporary_identity'],
                                                            allow_after_unrelated=allow_after_unrelated,
                                                            allow_before_unrelated=allow_before_unrelated,
                                                            allowed_after_temporary=allowed_after_temporary)
                if state == 'before-replace':
                    if allow_before_unrelated:
                        _validate_guarded_default_cancel_source(SourceView(), staged=True)
                    elif _validate_guarded_default_temporary(SourceView()) != records[registry.MIME_GUARD_DEFAULT_STAGED]:
                        raise MimeRecoveryError('保護付き既定変更の置換元が一致しません')
                else:
                    current = _read(config) if allow_after_unrelated else after
                    candidate_desktop._validate_candidate(CandidateView(), after_config=current,
                        after_identity=staged['temporary_identity'], metadata_ready=True, active=True, new_default=True,
                        independent=independent)
                return state
            state = check()
            if (check() != state or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                    or handle.read(name) != raw or handle.read(registry.COMMITTED) != committed
                    or any(handle.read(item) != value for item, value in records.items())):
                raise MimeRecoveryError('保護付き既定変更の置換確認中に状態が変更されました')
            return state
        finally:
            os.close(config)
    except (KeyError, TypeError, ValueError, OSError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'保護付き既定変更の置換状態を確認できません: {error}') from error


def _resume_guarded_default_replace(handle):
    state = _observe_guarded_default_replace(handle)
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if state == 'before-replace':
            intent = json.loads(handle.read(registry.MIME_GUARD_DEFAULT_APPLY_INTENT)[0])
            if _observe_guarded_default_replace(handle) != state:
                raise MimeRecoveryError('保護付き既定変更の置換前に状態が変更されました')
            os.replace(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
    finally:
        os.close(config)
    if _observe_guarded_default_replace(handle) != 'after-replace':
        raise MimeRecoveryError('保護付き既定変更の置換後を確認できません')
    return 'after-replace'


def _guarded_default_undo_evidence(handle, *, allowed_temporary=None):
    """Build an undo proposal over a validated, applied experimental change."""
    if _observe_guarded_default_replace(handle, allow_after_unrelated=True, allowed_after_temporary=allowed_temporary) != 'after-replace':
        raise MimeRecoveryError('保護付き既定変更が未適用です')
    names = handle.mime_names()
    records = {item: handle.read(item) for item in names}
    committed = handle.read(registry.COMMITTED)
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config, allowed=allowed_temporary)
        current = _read(config)
        identity = _file_identity(config)
        proposal = plan_guarded_default_restore(records[registry.MIME_GUARD_DEFAULT_CURRENT][0],
                    records[registry.MIME_GUARD_DEFAULT_PROPOSED][0], current, DESKTOP_ID)
        if (proposal.status != 'restore-target' or proposal.content == current
                or _observe_guarded_default_replace(handle, allow_after_unrelated=True, allowed_after_temporary=allowed_temporary) != 'after-replace'
                or _read(config) != current or _file_identity(config) != identity
                or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(item) != value for item, value in records.items())):
            raise MimeRecoveryError('保護付き既定解除の案または記録が変更されました')
        value = {'schema': 1, 'kind': 'guarded-default-undo-draft', 'authorizes_write': False,
                 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                 'records': {item: {'sha256': hashlib.sha256(raw[0]).hexdigest(), 'identity': raw[1]}
                             for item, raw in records.items()},
                 'current_identity': identity, 'current_sha256': hashlib.sha256(current).hexdigest(),
                 'proposed_sha256': hashlib.sha256(proposal.content).hexdigest()}
        return _json(value), current, proposal.content
    except (OSError, MimePlanError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'保護付き既定解除の案を確認できません: {error}') from error
    finally:
        os.close(config)


def _resume_guarded_default_undo_draft(handle, *, allowed_temporary=None):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定解除の案は利用できません')
    order = (registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, registry.MIME_GUARD_DEFAULT_UNDO_CURRENT,
             registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_GUARD_DEFAULT_UNDO_RECORDS
    initial = handle.mime_names() & registry.MIME_GUARD_DEFAULT_UNDO_RECORDS
    if initial not in [set(order[:i]) for i in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護付き既定解除の案の作成順序が一致しません')
    for index in range(len(initial), len(order) + 1):
        names = handle.mime_names()
        if names & registry.MIME_GUARD_DEFAULT_UNDO_RECORDS != set(order[:index]):
            raise MimeRecoveryError('保護付き既定解除の案の作成順序が変更されました')
        saved = {name: handle.read(name) for name in order[:index]}
        fresh = _guarded_default_undo_evidence(SourceView(), allowed_temporary=allowed_temporary)
        if (any(saved[name][0] != fresh[position] for position, name in enumerate(order[:index]))
                or handle.mime_names() != names or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護付き既定解除の案と現在の状態が一致しません')
        if index < len(order):
            handle.create(order[index], fresh[index])
    return fresh


def _stage_guarded_default_undo_draft(handle):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.mime_names() & registry.MIME_GUARD_DEFAULT_UNDO_RECORDS):
        raise MimeRecoveryError('保護付き既定解除の案を開始できません')
    evidence, _, _ = _guarded_default_undo_evidence(handle)
    handle.create(registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, evidence)
    return _resume_guarded_default_undo_draft(handle)


def _cancel_guarded_default_draft(handle, *, undo=False):
    """Cancel a non-authorizing draft in a recorded, restartable order."""
    if (type(undo) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の案の取消しは利用できません')
    if undo:
        order = (registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, registry.MIME_GUARD_DEFAULT_UNDO_CURRENT,
                 registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED)
        marker = registry.MIME_GUARD_DEFAULT_UNDO_CANCEL
        later = {registry.MIME_GUARD_DEFAULT_UNDO_INTENT, registry.MIME_GUARD_DEFAULT_UNDO_STAGED,
                 registry.MIME_GUARD_DEFAULT_UNDO_REPLACE}
        evidence = _guarded_default_undo_evidence
        kind = 'guarded-default-undo-cancel'
    else:
        order = (registry.MIME_GUARD_DEFAULT_DRAFT, registry.MIME_GUARD_DEFAULT_CURRENT,
                 registry.MIME_GUARD_DEFAULT_PROPOSED)
        marker = registry.MIME_GUARD_DEFAULT_CANCEL
        later = {registry.MIME_GUARD_DEFAULT_APPLY_INTENT, registry.MIME_GUARD_DEFAULT_STAGED,
                 registry.MIME_GUARD_DEFAULT_REPLACE}
        evidence = _guarded_default_draft_evidence
        kind = 'guarded-default-change-cancel'
    if handle.mime_names() & later:
        raise MimeRecoveryError('適用予定または一時実体があるため案を取消せません')
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - set(order) - {marker}
    def same_source(old, fresh):
        if not isinstance(old, dict) or not isinstance(fresh, dict) or set(old) != set(fresh):
            return False
        changed = {'current_sha256', 'proposed_sha256'}
        return ({key: value for key, value in old.items() if key not in changed}
                == {key: value for key, value in fresh.items() if key not in changed})
    names = handle.mime_names()
    if marker not in names:
        present = names & set(order)
        if present not in [set(order[:index]) for index in range(1, len(order) + 1)]:
            raise MimeRecoveryError('保護付き既定変更の案の作成順序が不正です')
        saved = {name: handle.read(name) for name in present}
        raw, draft = _load_json(handle, order[0])
        fresh = evidence(SourceView())
        if (raw != saved[order[0]] or raw[0] != _json(draft)
                or not same_source(draft, json.loads(fresh[0])) or handle.mime_names() != names
                or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護付き既定変更の案の取消し元が一致しません')
        if order[1] in present:
            current = saved[order[1]][0]
            if undo:
                proposal = plan_guarded_default_restore(handle.read(registry.MIME_GUARD_DEFAULT_CURRENT)[0],
                           handle.read(registry.MIME_GUARD_DEFAULT_PROPOSED)[0], current, DESKTOP_ID)
                status = 'restore-target'
            else:
                proposal = plan_guarded_default_change(handle.read(registry.MIME_APPLIED)[0], current, DESKTOP_ID)
                status = 'change-target'
            if (hashlib.sha256(current).hexdigest() != draft['current_sha256'] or proposal.status != status
                    or hashlib.sha256(proposal.content).hexdigest() != draft['proposed_sha256']
                    or (order[2] in present and saved[order[2]][0] != proposal.content)):
                raise MimeRecoveryError('保護付き既定変更の取消し対象が一致しません')
        value = {'schema': 1, 'kind': kind, 'draft': draft,
                 'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in saved.items()}}
        handle.create(marker, _json(value))
    raw, value = _load_json(handle, marker)
    if (not isinstance(value, dict) or set(value) != {'schema', 'kind', 'draft', 'records'}
            or type(value['schema']) is not int or value['schema'] != 1 or value['kind'] != kind
            or raw[0] != _json(value) or not isinstance(value['draft'], dict)
            or not isinstance(value['records'], dict)):
        raise MimeRecoveryError('保護付き既定変更の取消し記録が不正です')
    initial = set(value['records'])
    if initial not in [set(order[:index]) for index in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護付き既定変更の取消し対象が不正です')
    reverse = tuple(name for name in reversed(order) if name in initial)
    expected_hash = {order[0]: hashlib.sha256(_json(value['draft'])).hexdigest(),
                     order[1]: value['draft'].get('current_sha256'), order[2]: value['draft'].get('proposed_sha256')}
    for name, item in value['records'].items():
        if (not isinstance(item, dict) or set(item) != {'sha256', 'identity'}
                or item['sha256'] != expected_hash[name] or not isinstance(item['identity'], list)
                or len(item['identity']) != 2 or any(type(part) is not int or part < 0 for part in item['identity'])
                or not isinstance(item['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', item['sha256'])):
            raise MimeRecoveryError('保護付き既定変更の取消し対象の識別が不正です')
    def verify():
        present = handle.mime_names() & set(order)
        if (present not in [set(reverse[index:]) for index in range(len(reverse) + 1)]
                or handle.read(marker) != raw or handle.mime_names() & later):
            raise MimeRecoveryError('保護付き既定変更の取消し順序が不正です')
        if not same_source(value['draft'], json.loads(evidence(SourceView())[0])):
            raise MimeRecoveryError('保護付き既定変更の取消し中に状態が変更されました')
        for name in present:
            item = handle.read(name)
            if (item[1] != value['records'][name]['identity']
                    or hashlib.sha256(item[0]).hexdigest() != value['records'][name]['sha256']):
                raise MimeRecoveryError('保護付き既定変更の取消し対象が変更されました')
        return present
    for name in reverse:
        if name in verify():
            os.unlink(name, dir_fd=handle.registry)
            os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('保護付き既定変更の案の取消しが未完了です')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _guarded_default_undo_intent(handle, temporary, *, allowed_temporary=None):
    if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
        raise MimeRecoveryError('保護付き既定解除の一時名が不正です')
    names = handle.mime_names()
    if not registry.MIME_GUARD_DEFAULT_UNDO_RECORDS <= names:
        raise MimeRecoveryError('保護付き既定解除の案が未完成です')
    draft = _resume_guarded_default_undo_draft(handle, allowed_temporary=allowed_temporary)
    if (allowed_temporary is not None and
            (not isinstance(allowed_temporary, tuple) or len(allowed_temporary) != 3
             or allowed_temporary[0] != temporary or allowed_temporary[1] != draft[2])):
        raise MimeRecoveryError('保護付き既定解除の一時実体が予定と一致しません')
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    if (_resume_guarded_default_undo_draft(handle, allowed_temporary=allowed_temporary) != draft
            or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き既定解除の適用案が変更されました')
    return _json({'schema': 1, 'kind': 'guarded-default-undo-intent', 'authorizes_write': False,
                  'temporary': temporary, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                  'committed_identity': committed[1],
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}})


def _validate_guarded_default_undo_intent(handle, *, allowed_temporary=None):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定解除の適用案は利用できません')
    name = registry.MIME_GUARD_DEFAULT_UNDO_INTENT
    saved, value = _load_json(handle, name)
    if not isinstance(value, dict) or saved[0] != _json(value):
        raise MimeRecoveryError('保護付き既定解除の適用案が不正です')
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - {name}
    names = handle.mime_names()
    if (_guarded_default_undo_intent(SourceView(), value.get('temporary'), allowed_temporary=allowed_temporary) != saved[0]
            or handle.mime_names() != names or handle.read(name) != saved):
        raise MimeRecoveryError('保護付き既定解除の適用案が変更されました')
    return saved


def _stage_guarded_default_undo_intent(handle):
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or registry.MIME_GUARD_DEFAULT_UNDO_INTENT in handle.mime_names()):
        raise MimeRecoveryError('保護付き既定解除の適用案を開始できません')
    intent = _guarded_default_undo_intent(handle, '.dpane-mime-restore-' + secrets.token_hex(16))
    handle.create(registry.MIME_GUARD_DEFAULT_UNDO_INTENT, intent)
    return _validate_guarded_default_undo_intent(handle)


def _stage_guarded_default_undo_temporary(handle):
    intent = _validate_guarded_default_undo_intent(handle)
    if registry.MIME_GUARD_DEFAULT_UNDO_STAGED in handle.mime_names():
        raise MimeRecoveryError('保護付き既定解除の一時実体は記録済みです')
    value = json.loads(intent[0])
    draft = json.loads(handle.read(registry.MIME_GUARD_DEFAULT_UNDO_DRAFT)[0])
    proposed = handle.read(registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED)[0]
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config)
        if _validate_guarded_default_undo_intent(handle) != intent:
            raise MimeRecoveryError('保護付き既定解除の適用案が変更されました')
        fd = os.open(value['temporary'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        try:
            os.fchmod(fd, draft['current_identity'][2])
            data = memoryview(proposed)
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise MimeRecoveryError('保護付き既定解除の一時実体を書込めません')
                data = data[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        finally:
            os.close(fd)
        os.fsync(config)
        if identity[:2] == draft['current_identity'][:2]:
            raise MimeRecoveryError('保護付き既定解除の実体が変更前と一致しています')
        allowed = (value['temporary'], proposed, identity)
        if _validate_guarded_default_undo_intent(handle, allowed_temporary=allowed) != intent:
            raise MimeRecoveryError('保護付き既定解除の一時実体作成中に状態が変更されました')
        staged = {'schema': 1, 'kind': 'guarded-default-undo-staged', 'authorizes_write': False,
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'temporary_identity': identity}
        handle.create(registry.MIME_GUARD_DEFAULT_UNDO_STAGED, _json(staged))
        return _validate_guarded_default_undo_temporary(handle)
    finally:
        os.close(config)


def _validate_guarded_default_undo_temporary(handle):
    name = registry.MIME_GUARD_DEFAULT_UNDO_STAGED
    staged, value = _load_json(handle, name)
    intent = handle.read(registry.MIME_GUARD_DEFAULT_UNDO_INTENT)
    intent_value = json.loads(intent[0])
    identity = value.get('temporary_identity') if isinstance(value, dict) else None
    expected = {'schema': 1, 'kind': 'guarded-default-undo-staged', 'authorizes_write': False,
                'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                'temporary_identity': identity}
    if value != expected or staged[0] != _json(expected):
        raise MimeRecoveryError('保護付き既定解除の一時実体記録が不正です')
    proposed = handle.read(registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED)[0]
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - {name}
    names = handle.mime_names()
    if (_validate_guarded_default_undo_intent(SourceView(),
            allowed_temporary=(intent_value.get('temporary'), proposed, identity)) != intent
            or handle.mime_names() != names or handle.read(name) != staged):
        raise MimeRecoveryError('保護付き既定解除の一時実体が変更されました')
    return staged


def _validate_guarded_default_cancel_source(handle, *, undo=False, staged=False):
    """Validate an old proposal against a fresh target without authorizing writes."""
    if (type(undo) is not bool or type(staged) is not bool or not ALLOW_GUARD_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の取消し元は利用できません')
    if undo:
        draft_names = registry.MIME_GUARD_DEFAULT_UNDO_RECORDS
        draft_name, current_name, proposed_name = (registry.MIME_GUARD_DEFAULT_UNDO_DRAFT,
            registry.MIME_GUARD_DEFAULT_UNDO_CURRENT, registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED)
        intent_name, staged_name = registry.MIME_GUARD_DEFAULT_UNDO_INTENT, registry.MIME_GUARD_DEFAULT_UNDO_STAGED
        marker, replace = registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL, registry.MIME_GUARD_DEFAULT_UNDO_REPLACE
        evidence, intent_kind, staged_kind = (_guarded_default_undo_evidence, 'guarded-default-undo-intent',
                                               'guarded-default-undo-staged')
    else:
        draft_names = registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS
        draft_name, current_name, proposed_name = (registry.MIME_GUARD_DEFAULT_DRAFT,
            registry.MIME_GUARD_DEFAULT_CURRENT, registry.MIME_GUARD_DEFAULT_PROPOSED)
        intent_name, staged_name = registry.MIME_GUARD_DEFAULT_APPLY_INTENT, registry.MIME_GUARD_DEFAULT_STAGED
        marker, replace = registry.MIME_GUARD_DEFAULT_STAGE_CANCEL, registry.MIME_GUARD_DEFAULT_REPLACE
        evidence, intent_kind, staged_kind = (_guarded_default_draft_evidence, 'guarded-default-change-apply-intent',
                                               'guarded-default-change-staged')
    names = handle.mime_names()
    if (replace in names or not draft_names | {intent_name} <= names
            or (staged_name in names) != staged):
        raise MimeRecoveryError('保護付き既定変更の取消し元が未完成です')
    records = {name: handle.read(name) for name in names - {intent_name, staged_name, marker}}
    committed = handle.read(registry.COMMITTED)
    draft_raw, draft = _load_json(handle, draft_name)
    intent_raw, intent = _load_json(handle, intent_name)
    if not isinstance(draft, dict) or not isinstance(intent, dict) or draft_raw[0] != _json(draft):
        raise MimeRecoveryError('保護付き既定変更の取消し元記録が不正です')
    temporary = intent.get('temporary')
    if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
        raise MimeRecoveryError('保護付き既定変更の一時名が不正です')
    expected_intent = {'schema': 1, 'kind': intent_kind, 'authorizes_write': False, 'temporary': temporary,
                       'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                       'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                   for name, item in records.items()}}
    if intent != expected_intent or intent_raw[0] != _json(expected_intent):
        raise MimeRecoveryError('保護付き既定変更の適用案が一致しません')
    prior, proposed = records[current_name][0], records[proposed_name][0]
    if undo:
        proposal = plan_guarded_default_restore(records[registry.MIME_GUARD_DEFAULT_CURRENT][0],
                   records[registry.MIME_GUARD_DEFAULT_PROPOSED][0], prior, DESKTOP_ID)
        status = 'restore-target'
    else:
        proposal = plan_guarded_default_change(records[registry.MIME_APPLIED][0], prior, DESKTOP_ID)
        status = 'change-target'
    if (proposal.status != status or proposal.content != proposed
            or draft.get('current_sha256') != hashlib.sha256(prior).hexdigest()
            or draft.get('proposed_sha256') != hashlib.sha256(proposed).hexdigest()):
        raise MimeRecoveryError('保護付き既定変更の保存済み案が一致しません')
    allowed = None
    if staged:
        staged_raw, staged_value = _load_json(handle, staged_name)
        identity = staged_value.get('temporary_identity') if isinstance(staged_value, dict) else None
        expected_staged = {'schema': 1, 'kind': staged_kind, 'authorizes_write': False,
                           'intent_sha256': hashlib.sha256(intent_raw[0]).hexdigest(),
                           'intent_identity': intent_raw[1], 'temporary_identity': identity}
        if staged_value != expected_staged or staged_raw[0] != _json(expected_staged):
            raise MimeRecoveryError('保護付き既定変更の一時実体記録が一致しません')
        allowed = (temporary, proposed, identity)
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - draft_names - {intent_name, staged_name, marker}
    fresh = json.loads(evidence(SourceView(), allowed_temporary=allowed)[0])
    ignored = {'current_sha256', 'proposed_sha256'}
    if (set(draft) != set(fresh)
            or {key: value for key, value in draft.items() if key not in ignored}
               != {key: value for key, value in fresh.items() if key not in ignored}
            or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed or handle.read(intent_name) != intent_raw
            or any(handle.read(name) != item for name, item in records.items())
            or (staged and handle.read(staged_name) != staged_raw)):
        raise MimeRecoveryError('保護付き既定変更の取消し元が変更されました')
    return intent_raw


def _cancel_guarded_default_temporary(handle, *, undo=False):
    """Cancel only an intact staged object, with restartable cleanup."""
    if (type(undo) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の一時実体の取消しは利用できません')
    if undo:
        intent_name, staged_name = registry.MIME_GUARD_DEFAULT_UNDO_INTENT, registry.MIME_GUARD_DEFAULT_UNDO_STAGED
        marker, replace = registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL, registry.MIME_GUARD_DEFAULT_UNDO_REPLACE
        kind = 'guarded-default-undo-stage-cancel'
    else:
        intent_name, staged_name = registry.MIME_GUARD_DEFAULT_APPLY_INTENT, registry.MIME_GUARD_DEFAULT_STAGED
        marker, replace = registry.MIME_GUARD_DEFAULT_STAGE_CANCEL, registry.MIME_GUARD_DEFAULT_REPLACE
        kind = 'guarded-default-change-stage-cancel'
    if replace in handle.mime_names():
        raise MimeRecoveryError('置換許可があるため一時実体を取消せません')
    class SourceView:
        def __init__(self, hidden):
            self.hidden = hidden
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - self.hidden
    if marker not in handle.mime_names():
        _validate_guarded_default_cancel_source(handle, undo=undo, staged=True)
        staged = handle.read(staged_name)
        intent = handle.read(intent_name)
        value = {'schema': 1, 'kind': kind, 'intent_sha256': hashlib.sha256(intent[0]).hexdigest(),
                 'intent_identity': intent[1], 'staged': json.loads(staged[0]), 'staged_identity': staged[1]}
        handle.create(marker, _json(value))
    raw, value = _load_json(handle, marker)
    if (not isinstance(value, dict) or set(value) != {'schema', 'kind', 'intent_sha256', 'intent_identity',
                                                       'staged', 'staged_identity'}
            or type(value['schema']) is not int or value['schema'] != 1 or value['kind'] != kind
            or raw[0] != _json(value) or not isinstance(value['staged'], dict)):
        raise MimeRecoveryError('保護付き既定変更の一時実体の取消し記録が不正です')
    intent, intent_value = _load_json(handle, intent_name)
    if (not isinstance(intent_value, dict) or value['intent_sha256'] != hashlib.sha256(intent[0]).hexdigest()
            or value['intent_identity'] != intent[1] or value['staged'].get('intent_sha256') != value['intent_sha256']
            or value['staged'].get('intent_identity') != intent[1]):
        raise MimeRecoveryError('保護付き既定変更の取消し元が一致しません')
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        def verify():
            names = handle.mime_names()
            if replace in names or handle.read(marker) != raw or handle.read(intent_name) != intent:
                raise MimeRecoveryError('保護付き既定変更の取消し記録が変更されました')
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            temporary = intent_value.get('temporary')
            if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
                raise MimeRecoveryError('保護付き既定変更の一時名が不正です')
            present = _read(config, temporary) is not None
            has_staged = staged_name in names
            if has_staged:
                staged = handle.read(staged_name)
                if staged != (_json(value['staged']), value['staged_identity']):
                    raise MimeRecoveryError('保護付き既定変更の一時実体記録が変更されました')
            if present:
                if not has_staged or _validate_guarded_default_cancel_source(SourceView({marker}), undo=undo, staged=True) != intent:
                    raise MimeRecoveryError('保護付き既定変更の一時実体を確認できません')
            elif _validate_guarded_default_cancel_source(SourceView({marker, staged_name}), undo=undo) != intent:
                raise MimeRecoveryError('保護付き既定変更の適用案が変更されました')
            if handle.mime_names() != names or handle.read(marker) != raw:
                raise MimeRecoveryError('保護付き既定変更の取消し確認中に状態が変更されました')
            return present, has_staged
        present, _ = verify()
        if present:
            os.unlink(intent_value['temporary'], dir_fd=config)
            os.fsync(config)
        present, has_staged = verify()
        if present:
            raise MimeRecoveryError('保護付き既定変更の一時実体が残っています')
        if has_staged:
            os.unlink(staged_name, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify() != (False, False):
            raise MimeRecoveryError('保護付き既定変更の一時実体の取消しが未完了です')
        os.unlink(marker, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
    finally:
        os.close(config)


def _cancel_guarded_default_intent(handle, *, undo=False):
    if type(undo) is not bool:
        raise MimeRecoveryError('保護付き既定変更の取消し条件が不正です')
    if undo:
        name = registry.MIME_GUARD_DEFAULT_UNDO_INTENT
        blocked = {registry.MIME_GUARD_DEFAULT_UNDO_STAGED, registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL,
                   registry.MIME_GUARD_DEFAULT_UNDO_REPLACE}
    else:
        name = registry.MIME_GUARD_DEFAULT_APPLY_INTENT
        blocked = {registry.MIME_GUARD_DEFAULT_STAGED, registry.MIME_GUARD_DEFAULT_STAGE_CANCEL,
                   registry.MIME_GUARD_DEFAULT_REPLACE}
    if handle.mime_names() & blocked:
        raise MimeRecoveryError('一時実体または置換許可があるため適用案を取消せません')
    saved = _validate_guarded_default_cancel_source(handle, undo=undo)
    if _validate_guarded_default_cancel_source(handle, undo=undo) != saved:
        raise MimeRecoveryError('保護付き既定変更の適用案が変更されました')
    os.unlink(name, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _stage_guarded_default_undo_replace(handle):
    name = registry.MIME_GUARD_DEFAULT_UNDO_REPLACE
    if name in handle.mime_names():
        raise MimeRecoveryError('保護付き既定解除の置換記録が既にあります')
    staged = _validate_guarded_default_undo_temporary(handle)
    names = handle.mime_names()
    records = {item: handle.read(item) for item in names}
    committed = handle.read(registry.COMMITTED)
    if (_validate_guarded_default_undo_temporary(handle) != staged or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed
            or any(handle.read(item) != value for item, value in records.items())):
        raise MimeRecoveryError('保護付き既定解除の置換前に記録が変更されました')
    value = {'schema': 1, 'kind': 'guarded-default-undo-replace', 'authorizes_replace': True,
             'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
             'records': {item: {'sha256': hashlib.sha256(raw[0]).hexdigest(), 'identity': raw[1]}
                         for item, raw in records.items()}}
    handle.create(name, _json(value))
    return _observe_guarded_default_undo_replace(handle)


def _observe_guarded_default_undo_replace(handle, *, allow_after_unrelated=False, allow_before_unrelated=False):
    import candidate_desktop
    if (type(allow_after_unrelated) is not bool or type(allow_before_unrelated) is not bool
            or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き既定解除の置換実験は利用できません')
    name = registry.MIME_GUARD_DEFAULT_UNDO_REPLACE
    raw, marker = _load_json(handle, name)
    names = handle.mime_names()
    committed = handle.read(registry.COMMITTED)
    records = {item: handle.read(item) for item in names - {name}}
    expected = {'schema': 1, 'kind': 'guarded-default-undo-replace', 'authorizes_replace': True,
                'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                'records': {item: {'sha256': hashlib.sha256(value[0]).hexdigest(), 'identity': value[1]}
                            for item, value in records.items()}}
    if marker != expected or raw[0] != _json(expected):
        raise MimeRecoveryError('保護付き既定解除の置換記録が一致しません')
    try:
        draft = json.loads(records[registry.MIME_GUARD_DEFAULT_UNDO_DRAFT][0])
        intent = json.loads(records[registry.MIME_GUARD_DEFAULT_UNDO_INTENT][0])
        staged = json.loads(records[registry.MIME_GUARD_DEFAULT_UNDO_STAGED][0])
        before = records[registry.MIME_GUARD_DEFAULT_UNDO_CURRENT][0]
        after = records[registry.MIME_GUARD_DEFAULT_UNDO_PROPOSED][0]
        original = records[registry.MIME_GUARD_DEFAULT_CURRENT][0]
        applied = records[registry.MIME_GUARD_DEFAULT_PROPOSED][0]
        _, _, prepared = _prepared(handle)
        class CandidateView:
            def __getattr__(self, item):
                return getattr(handle, item)
            def mime_names(self):
                return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
        class SourceView:
            def __getattr__(self, item):
                return getattr(handle, item)
            def mime_names(self):
                return handle.mime_names() - {name}
        config = _open_target(prepared['target_directory'])
        try:
            def check():
                _check_environment(prepared)
                _check_parent(config, prepared)
                installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                state = _observe_guarded_default_replacement(config, intent['temporary'], original, before, after,
                            draft['current_identity'], staged['temporary_identity'], restore=True, default_applied=applied,
                            allow_after_unrelated=allow_after_unrelated, allow_before_unrelated=allow_before_unrelated)
                if state == 'before-replace':
                    if allow_before_unrelated:
                        _validate_guarded_default_cancel_source(SourceView(), undo=True, staged=True)
                    elif _validate_guarded_default_undo_temporary(SourceView()) != records[registry.MIME_GUARD_DEFAULT_UNDO_STAGED]:
                        raise MimeRecoveryError('保護付き既定解除の置換元が一致しません')
                else:
                    current = _read(config) if allow_after_unrelated else after
                    candidate_desktop._validate_candidate(CandidateView(), after_config=current,
                        after_identity=staged['temporary_identity'], metadata_ready=True, active=True)
                return state
            state = check()
            if (check() != state or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                    or handle.read(name) != raw or handle.read(registry.COMMITTED) != committed
                    or any(handle.read(item) != value for item, value in records.items())):
                raise MimeRecoveryError('保護付き既定解除の置換確認中に状態が変更されました')
            return state
        finally:
            os.close(config)
    except (KeyError, TypeError, ValueError, OSError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'保護付き既定解除の置換状態を確認できません: {error}') from error


def _resume_guarded_default_undo_replace(handle):
    state = _observe_guarded_default_undo_replace(handle)
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if state == 'before-replace':
            intent = json.loads(handle.read(registry.MIME_GUARD_DEFAULT_UNDO_INTENT)[0])
            if _observe_guarded_default_undo_replace(handle) != state:
                raise MimeRecoveryError('保護付き既定解除の置換前に状態が変更されました')
            os.replace(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
    finally:
        os.close(config)
    if _observe_guarded_default_undo_replace(handle) != 'after-replace':
        raise MimeRecoveryError('保護付き既定解除の置換後を確認できません')
    return 'after-replace'


def _cancel_guarded_default_replace(handle, *, undo=False):
    """Withdraw an unexecuted replacement authority in recorded order."""
    if (type(undo) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の置換取消しは利用できません')
    if undo:
        name, marker = registry.MIME_GUARD_DEFAULT_UNDO_REPLACE, registry.MIME_GUARD_DEFAULT_UNDO_REPLACE_CANCEL
        observe, kind = _observe_guarded_default_undo_replace, 'guarded-default-undo-replace-cancel'
    else:
        name, marker = registry.MIME_GUARD_DEFAULT_REPLACE, registry.MIME_GUARD_DEFAULT_REPLACE_CANCEL
        observe, kind = _observe_guarded_default_replace, 'guarded-default-change-replace-cancel'
    class SourceView:
        def __init__(self, hidden):
            self.hidden = hidden
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - self.hidden
    if marker not in handle.mime_names():
        if observe(handle, allow_before_unrelated=True) != 'before-replace':
            raise MimeRecoveryError('置換後の許可は取消せません')
        old = handle.read(name)
        value = {'schema': 1, 'kind': kind, 'replace': json.loads(old[0]), 'replace_identity': old[1]}
        handle.create(marker, _json(value))
    raw, value = _load_json(handle, marker)
    if (not isinstance(value, dict) or set(value) != {'schema', 'kind', 'replace', 'replace_identity'}
            or type(value['schema']) is not int or value['schema'] != 1 or value['kind'] != kind
            or raw[0] != _json(value) or not isinstance(value['replace'], dict)
            or not isinstance(value['replace_identity'], list) or len(value['replace_identity']) != 2
            or any(type(part) is not int or part < 0 for part in value['replace_identity'])):
        raise MimeRecoveryError('保護付き既定変更の置換取消し記録が不正です')
    def verify():
        names = handle.mime_names()
        if handle.read(marker) != raw:
            raise MimeRecoveryError('保護付き既定変更の置換取消し記録が変更されました')
        records = {item: handle.read(item) for item in names - {name, marker}}
        committed = handle.read(registry.COMMITTED)
        expected = {'schema': 1, 'kind': 'guarded-default-undo-replace' if undo else 'guarded-default-change-replace',
                    'authorizes_replace': True,
                    'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                    'records': {item: {'sha256': hashlib.sha256(item_raw[0]).hexdigest(), 'identity': item_raw[1]}
                                for item, item_raw in records.items()}}
        if value['replace'] != expected:
            raise MimeRecoveryError('保護付き既定変更の置換取消し元が変更されました')
        if name in names:
            if (handle.read(name) != (_json(expected), value['replace_identity'])
                    or observe(SourceView({marker}), allow_before_unrelated=True) != 'before-replace'):
                raise MimeRecoveryError('保護付き既定変更の置換前状態が一致しません')
        else:
            _validate_guarded_default_cancel_source(SourceView({marker}), undo=undo, staged=True)
        if (handle.mime_names() != names or handle.read(marker) != raw
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(item) != item_raw for item, item_raw in records.items())):
            raise MimeRecoveryError('保護付き既定変更の置換取消し中に状態が変更されました')
        return name in names
    if verify():
        os.unlink(name, dir_fd=handle.registry)
        os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('保護付き既定変更の置換取消しが未完了です')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _resume_guarded_default_merge(handle, *, undo=False):
    """Drive one isolated change or undo, replanning only after safe cancellation."""
    if (type(undo) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き既定変更の実験は利用できません')
    if undo:
        draft_names = registry.MIME_GUARD_DEFAULT_UNDO_RECORDS
        draft_first, intent = registry.MIME_GUARD_DEFAULT_UNDO_DRAFT, registry.MIME_GUARD_DEFAULT_UNDO_INTENT
        staged, replace = registry.MIME_GUARD_DEFAULT_UNDO_STAGED, registry.MIME_GUARD_DEFAULT_UNDO_REPLACE
        draft_cancel, stage_cancel = registry.MIME_GUARD_DEFAULT_UNDO_CANCEL, registry.MIME_GUARD_DEFAULT_UNDO_STAGE_CANCEL
        replace_cancel = registry.MIME_GUARD_DEFAULT_UNDO_REPLACE_CANCEL
        stage_draft, resume_draft = _stage_guarded_default_undo_draft, _resume_guarded_default_undo_draft
        stage_intent, stage_temp = _stage_guarded_default_undo_intent, _stage_guarded_default_undo_temporary
        stage_replace, observe, resume = (_stage_guarded_default_undo_replace, _observe_guarded_default_undo_replace,
                                          _resume_guarded_default_undo_replace)
    else:
        draft_names = registry.MIME_GUARD_DEFAULT_DRAFT_RECORDS
        draft_first, intent = registry.MIME_GUARD_DEFAULT_DRAFT, registry.MIME_GUARD_DEFAULT_APPLY_INTENT
        staged, replace = registry.MIME_GUARD_DEFAULT_STAGED, registry.MIME_GUARD_DEFAULT_REPLACE
        draft_cancel, stage_cancel = registry.MIME_GUARD_DEFAULT_CANCEL, registry.MIME_GUARD_DEFAULT_STAGE_CANCEL
        replace_cancel = registry.MIME_GUARD_DEFAULT_REPLACE_CANCEL
        stage_draft, resume_draft = _stage_guarded_default_draft, _resume_guarded_default_draft
        stage_intent, stage_temp = _stage_guarded_default_apply_intent, _stage_guarded_default_temporary
        stage_replace, observe, resume = (_stage_guarded_default_replace, _observe_guarded_default_replace,
                                          _resume_guarded_default_replace)
        if handle.mime_names() & registry.MIME_GUARD_DEFAULT_UNDO_RECORDS:
            raise MimeRecoveryError('既定解除の記録があるため既定変更を開始できません')
    for _ in range(32):
        names = handle.mime_names()
        if replace_cancel in names:
            _cancel_guarded_default_replace(handle, undo=undo)
        elif stage_cancel in names:
            _cancel_guarded_default_temporary(handle, undo=undo)
        elif draft_cancel in names:
            _cancel_guarded_default_draft(handle, undo=undo)
        elif replace in names:
            try:
                state = observe(handle, allow_after_unrelated=True)
                if state == 'after-replace':
                    return state
                return resume(handle)
            except ValueError:
                _cancel_guarded_default_replace(handle, undo=undo)
                _cancel_guarded_default_temporary(handle, undo=undo)
                _cancel_guarded_default_intent(handle, undo=undo)
                _cancel_guarded_default_draft(handle, undo=undo)
        elif staged in names:
            try:
                stage_replace(handle)
            except ValueError:
                _cancel_guarded_default_temporary(handle, undo=undo)
                _cancel_guarded_default_intent(handle, undo=undo)
                _cancel_guarded_default_draft(handle, undo=undo)
        elif intent in names:
            try:
                stage_temp(handle)
            except ValueError:
                _cancel_guarded_default_intent(handle, undo=undo)
                _cancel_guarded_default_draft(handle, undo=undo)
        elif draft_first in names:
            try:
                resume_draft(handle)
                stage_intent(handle)
            except ValueError:
                _cancel_guarded_default_draft(handle, undo=undo)
        elif names & draft_names:
            raise MimeRecoveryError('保護付き既定変更の案の記録が不足しています')
        else:
            stage_draft(handle)
    raise MimeRecoveryError('保護付き既定変更の実験が未完了です')


def _stage_experimental_guarded_default(handle):
    """Bind a default-change experiment to the completed guarded association."""
    if _observe_experimental_guarded_association(handle) != 'applied':
        raise MimeRecoveryError('保護付き候補の関連付けが未完成です')
    extra = {registry.MIME_GUARD_DEFAULT_SOURCE, registry.MIME_GUARD_DEFAULT_INTENT,
             registry.MIME_GUARD_DEFAULT_ACTIVE, registry.MIME_GUARD_DEFAULT_RESTORE}
    if handle.mime_names() & extra:
        raise MimeRecoveryError('保護付き既定変更の記録が既にあります')
    committed = handle.read(registry.COMMITTED)
    planned = plan_default_change(handle.read(registry.MIME_APPLIED)[0], DESKTOP_ID)
    handle.create(registry.MIME_GUARD_DEFAULT_SOURCE, committed[0])
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_GUARD_DEFAULT_SOURCE}
    if (_observe_experimental_guarded_association(SourceView()) != 'applied'
            or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.MIME_GUARD_DEFAULT_SOURCE)[0] != committed[0]):
        raise MimeRecoveryError('保護付き既定変更の元記録が変更されました')
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    intent = {'schema': 1, 'kind': 'guarded-default-intent', 'authorizes_write': False,
              'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
              'planned_sha256': hashlib.sha256(planned).hexdigest(),
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    if (handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き既定変更の予定が変更されました')
    handle.create(registry.MIME_GUARD_DEFAULT_INTENT, _json(intent))
    return _observe_experimental_guarded_default(handle)


def _observe_experimental_guarded_default(handle, *, allow_unrelated=False):
    """Observe guarded association, nested default, and restored-default states."""
    import candidate_default_probe
    import candidate_desktop
    if (type(allow_unrelated) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き既定変更の実験は利用できません')
    guard = (registry.MIME_GUARD_DRAFT_RECORDS |
             {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH,
              registry.MIME_GUARD_SOURCE, registry.MIME_GUARD_ASSOC_INTENT, registry.MIME_GUARD_ASSOC_ACTIVE})
    desktop = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    originals = guard | desktop | registry.MIME_RECORDS | {registry.MIME_GUARD_DEFAULT_SOURCE}
    names = handle.mime_names()
    raw, intent = _load_json(handle, registry.MIME_GUARD_DEFAULT_INTENT)
    if (not isinstance(intent, dict) or set(intent) != {'schema', 'kind', 'authorizes_write',
                                                        'committed_sha256', 'committed_identity',
                                                        'planned_sha256', 'records'}
            or type(intent['schema']) is not int or intent['schema'] != 1
            or intent['kind'] != 'guarded-default-intent' or intent['authorizes_write'] is not False
            or raw[0] != _json(intent) or not isinstance(intent['records'], dict)
            or set(intent['records']) != originals or not originals <= names):
        raise MimeRecoveryError('保護付き既定変更の予定が不正です')
    records = {name: handle.read(name) for name in originals}
    if intent['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in records.items()}:
        raise MimeRecoveryError('保護付き既定変更の元記録が変更されました')
    source = records[registry.MIME_GUARD_DEFAULT_SOURCE][0]
    if hashlib.sha256(source).hexdigest() != intent['committed_sha256']:
        raise MimeRecoveryError('保護付き既定変更の元の確定記録が一致しません')
    layout = installation_paths.release_layout()
    old = installation_operation.parse(source, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if old['operation'] != 'mime-change' or not isinstance(old['mime_recovery'], dict) or old['mime_recovery'].get('schema') != 2:
        raise MimeRecoveryError('保護付き既定変更の元状態が不正です')
    applied = records[registry.MIME_APPLIED][0]
    planned = plan_default_change(applied, DESKTOP_ID)
    if hashlib.sha256(planned).hexdigest() != intent['planned_sha256']:
        raise MimeRecoveryError('保護付き既定変更の予定が一致しません')
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    class AssociationView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_GUARD_DEFAULT_SOURCE, registry.MIME_GUARD_DEFAULT_INTENT,
                                          registry.MIME_GUARD_DEFAULT_ACTIVE, registry.MIME_GUARD_DEFAULT_RESTORE}
    nested = {registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED}
    extra = names - originals - {registry.MIME_GUARD_DEFAULT_INTENT, registry.MIME_GUARD_DEFAULT_ACTIVE,
                                 registry.MIME_GUARD_DEFAULT_RESTORE}
    if extra not in (set(), nested, nested | {registry.MIME_DEFAULT_METADATA},
                     nested | {registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}):
        raise MimeRecoveryError('保護付き既定変更の途中記録を確認できません')
    active = registry.MIME_GUARD_DEFAULT_ACTIVE in names
    restoring = registry.MIME_GUARD_DEFAULT_RESTORE in names
    if registry.MIME_NEXT_METADATA in extra and not restoring:
        raise MimeRecoveryError('保護付き既定解除の許可がない復元記録があります')
    committed = handle.read(registry.COMMITTED)
    nested_records = {name: handle.read(name) for name in nested} if nested <= extra else {}
    if active:
        active_raw, value = _load_json(handle, registry.MIME_GUARD_DEFAULT_ACTIVE)
        expected = {'schema': 1, 'kind': 'guarded-default-active', 'authorizes_apply': True,
                    'intent_sha256': hashlib.sha256(raw[0]).hexdigest(), 'intent_identity': raw[1],
                    'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                for name, item in nested_records.items()}}
        if not nested_records or value != expected or active_raw[0] != _json(expected):
            raise MimeRecoveryError('保護付き既定変更の適用記録が一致しません')
    if nested_records and nested_records[registry.MIME_DEFAULT_APPLIED][0] != planned:
        raise MimeRecoveryError('保護付き既定変更の内容が一致しません')
    restore_raw = restore = None
    if restoring:
        restore_raw, restore = _load_json(handle, registry.MIME_GUARD_DEFAULT_RESTORE)
        if (not isinstance(restore, dict) or set(restore) != {'schema', 'kind', 'authorizes_restore',
                                                              'committed_sha256', 'committed_identity',
                                                              'default_sha256', 'default_identity'}
                or type(restore['schema']) is not int or restore['schema'] != 1
                or restore['kind'] != 'guarded-default-restore' or restore['authorizes_restore'] is not True
                or restore_raw[0] != _json(restore) or registry.MIME_DEFAULT_METADATA not in extra):
            raise MimeRecoveryError('保護付き既定解除の記録が不正です')
        default_raw = handle.read(registry.MIME_DEFAULT_METADATA)
        if (restore['default_sha256'] != hashlib.sha256(default_raw[0]).hexdigest()
                or restore['default_identity'] != default_raw[1]):
            raise MimeRecoveryError('保護付き既定解除の元記録が変更されました')
    if not extra:
        if active or restoring or committed != (source, intent['committed_identity']):
            raise MimeRecoveryError('保護付き既定変更前の状態が一致しません')
        if _observe_experimental_guarded_association(AssociationView()) != 'applied':
            raise MimeRecoveryError('保護付き候補の状態が一致しません')
        state = 'association'
    elif extra == nested:
        if restoring or committed != (source, intent['committed_identity']):
            raise MimeRecoveryError('保護付き既定変更前の確定記録が一致しません')
        _load_nested_default(CandidateView())
        state = 'prepared'
    else:
        if not active:
            raise MimeRecoveryError('保護付き既定変更は許可されていません')
        record = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        schema = record['mime_recovery'].get('schema') if isinstance(record['mime_recovery'], dict) else None
        if schema == 5:
            if (record['previous'] != {'sha256': intent['committed_sha256']}
                    or (restoring and (hashlib.sha256(committed[0]).hexdigest() != restore['committed_sha256']
                                       or committed[1] != restore['committed_identity']))):
                raise MimeRecoveryError('保護付き既定変更後の来歴が一致しません')
            state_data = _load_committed_nested_default(CandidateView(), allow_next=registry.MIME_NEXT_METADATA in extra)
            identity = state_data[-1]
            extras = set(nested) | {registry.MIME_DEFAULT_METADATA}
            if registry.MIME_NEXT_METADATA in extra:
                extras.add(registry.MIME_NEXT_METADATA)
            candidate_desktop._validate_candidate(CandidateView(), after_config=planned, after_identity=identity,
                metadata_ready=True, active=True, new_default=True, extra_names=extras)
            state = 'default'
        elif schema == 4 and restoring and registry.MIME_NEXT_METADATA in extra:
            if record['previous'] != {'sha256': restore['committed_sha256']}:
                raise MimeRecoveryError('保護付き既定解除後の来歴が一致しません')
            _, next_metadata = _load_json(handle, registry.MIME_NEXT_METADATA)
            next_identity = next_metadata.get('applied_identity') if isinstance(next_metadata, dict) else None
            if (not isinstance(next_identity, list) or len(next_identity) != 3
                    or any(type(part) is not int or part < 0 for part in next_identity)):
                raise MimeRecoveryError('保護付き既定解除後の実体記録が不正です')
            candidate_config = applied
            if allow_unrelated:
                _, _, prepared = _prepared(CandidateView())
                config = _open_target(prepared['target_directory'])
                try:
                    _check_parent(config, prepared)
                    installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                    _reject_temporaries(config)
                    candidate_config = _read(config)
                    if (candidate_config is None or _file_identity(config) != next_identity
                            or _directory_target_lines(candidate_config) != _directory_target_lines(applied)):
                        raise MimeRecoveryError('保護付き既定解除後の対象設定が変更されました')
                finally:
                    os.close(config)
            _load_rebound_state(CandidateView(), candidate_config=candidate_config,
                                candidate_identity=next_identity)
            candidate_desktop._validate_candidate(CandidateView(), after_config=candidate_config,
                after_identity=next_identity, metadata_ready=True, active=True,
                extra_names=nested | {registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA})
            _, guard_plan = _load_json(handle, registry.MIME_GUARD_PLAN)
            if candidate_default_probe._query_effective() != guard_plan['observation']['effective_id']:
                raise MimeRecoveryError('保護付き既定解除後の実効既定が一致しません')
            state = 'restored'
        else:
            raise MimeRecoveryError('保護付き既定変更の確定状態が未対応です')
    if (handle.mime_names() != names or handle.names() != {registry.COMMITTED}
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.MIME_GUARD_DEFAULT_INTENT) != raw
            or any(handle.read(name) != item for name, item in records.items())
            or any(handle.read(name) != item for name, item in nested_records.items())
            or (active and handle.read(registry.MIME_GUARD_DEFAULT_ACTIVE) != active_raw)
            or (restoring and handle.read(registry.MIME_GUARD_DEFAULT_RESTORE) != restore_raw)):
        raise MimeRecoveryError('保護付き既定変更の確認中に記録が変更されました')
    return state


def _resume_experimental_guarded_default(handle):
    """Prepare and apply a guarded default change in the isolated experiment."""
    state = _observe_experimental_guarded_default(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    if state == 'association':
        _begin_nested_default(CandidateView(), plan_default_change(handle.read(registry.MIME_APPLIED)[0], DESKTOP_ID))
        state = _observe_experimental_guarded_default(handle)
    if state == 'prepared':
        if registry.MIME_GUARD_DEFAULT_ACTIVE not in handle.mime_names():
            raw = handle.read(registry.MIME_GUARD_DEFAULT_INTENT)
            records = {name: handle.read(name) for name in (registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED)}
            active = {'schema': 1, 'kind': 'guarded-default-active', 'authorizes_apply': True,
                      'intent_sha256': hashlib.sha256(raw[0]).hexdigest(), 'intent_identity': raw[1],
                      'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                  for name, item in records.items()}}
            if _observe_experimental_guarded_default(handle) != 'prepared':
                raise MimeRecoveryError('保護付き既定変更の適用前に状態が変更されました')
            handle.create(registry.MIME_GUARD_DEFAULT_ACTIVE, _json(active))
        if _observe_experimental_guarded_default(handle) != 'prepared':
            raise MimeRecoveryError('保護付き既定変更の適用状態が変更されました')
        _apply_nested_default(CandidateView())
        state = _observe_experimental_guarded_default(handle)
    return state


def _resume_experimental_guarded_default_restore(handle):
    """Record and perform the guarded default restoration in the experiment."""
    state = _observe_experimental_guarded_default(handle)
    if state == 'restored':
        return state
    if state != 'default':
        raise MimeRecoveryError('保護付き既定解除を開始できません')
    if registry.MIME_GUARD_DEFAULT_RESTORE not in handle.mime_names():
        committed = handle.read(registry.COMMITTED)
        default = handle.read(registry.MIME_DEFAULT_METADATA)
        marker = {'schema': 1, 'kind': 'guarded-default-restore', 'authorizes_restore': True,
                  'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                  'default_sha256': hashlib.sha256(default[0]).hexdigest(), 'default_identity': default[1]}
        if _observe_experimental_guarded_default(handle) != 'default':
            raise MimeRecoveryError('保護付き既定解除前に状態が変更されました')
        handle.create(registry.MIME_GUARD_DEFAULT_RESTORE, _json(marker))
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    if _observe_experimental_guarded_default(handle) != 'default':
        raise MimeRecoveryError('保護付き既定解除の状態が変更されました')
    _restore_candidate_default(CandidateView())
    return _observe_experimental_guarded_default(handle)


def _stage_experimental_guarded_removal(handle):
    """Bind candidate removal to an intact guarded candidate/default state."""
    if not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT:
        raise MimeRecoveryError('保護付き候補撤去の実験は利用できません')
    merged = registry.MIME_GUARD_DEFAULT_UNDO_REPLACE in handle.mime_names()
    default = registry.MIME_GUARD_DEFAULT_INTENT in handle.mime_names()
    anchored = bool(handle.mime_names() & registry.MIME_GUARD_ANCHORS)
    guarded = registry.MIME_GUARD_PLAN in handle.mime_names()
    if not guarded:
        mode = 'explicit-merged' if merged else ('explicit-anchored' if anchored else 'explicit')
    else:
        mode = 'merged-restored' if merged else ('restored' if default else ('anchored' if anchored else 'association'))
    def valid(view):
        if merged:
            return _observe_guarded_default_undo_replace(view, allow_after_unrelated=True) == 'after-replace'
        if default:
            return _observe_experimental_guarded_default(view, allow_unrelated=True) == 'restored'
        return _observe_guarded_candidate_base(view) == 'applied'
    if not valid(handle):
        raise MimeRecoveryError('保護付き候補の撤去前状態が一致しません')
    if handle.mime_names() & {registry.MIME_GUARD_REMOVE_SOURCE, registry.MIME_GUARD_REMOVE_INTENT}:
        raise MimeRecoveryError('保護付き候補の撤去記録が既にあります')
    committed = handle.read(registry.COMMITTED)
    handle.create(registry.MIME_GUARD_REMOVE_SOURCE, committed[0])
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_GUARD_REMOVE_SOURCE}
    if (not valid(SourceView()) or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.MIME_GUARD_REMOVE_SOURCE)[0] != committed[0]):
        raise MimeRecoveryError('保護付き候補の撤去前に記録が変更されました')
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    marker = {'schema': 1, 'kind': 'guarded-candidate-removal', 'authorizes_write': False, 'mode': mode,
              'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    if (handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の撤去予定が変更されました')
    handle.create(registry.MIME_GUARD_REMOVE_INTENT, _json(marker))
    _validate_experimental_guarded_removal(handle)


def _validate_experimental_guarded_removal(handle):
    """Keep the pre-removal evidence intact while the candidate is retired."""
    if (not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery
            or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き候補撤去の実験は利用できません')
    raw, marker = _load_json(handle, registry.MIME_GUARD_REMOVE_INTENT)
    guard = (registry.MIME_GUARD_DRAFT_RECORDS |
             {registry.MIME_GUARD_INTENT, registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH,
              registry.MIME_GUARD_SOURCE, registry.MIME_GUARD_ASSOC_INTENT, registry.MIME_GUARD_ASSOC_ACTIVE})
    baseline = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA,
                                        registry.MIME_GUARD_REMOVE_SOURCE}
    if (not isinstance(marker, dict) or set(marker) != {'schema', 'kind', 'authorizes_write', 'mode',
                                                        'committed_sha256', 'committed_identity', 'records'}
            or type(marker['schema']) is not int or marker['schema'] != 1
            or marker['kind'] != 'guarded-candidate-removal' or marker['authorizes_write'] is not False
            or marker['mode'] not in ('association', 'restored', 'merged-restored', 'anchored',
                                      'explicit', 'explicit-anchored', 'explicit-merged') or raw[0] != _json(marker)
            or not isinstance(marker['records'], dict)):
        raise MimeRecoveryError('保護付き候補の撤去予定が不正です')
    if marker['mode'].startswith('explicit'):
        baseline |= registry.MIME_EXPLICIT_RECORDS
    else:
        baseline |= guard
    if marker['mode'] == 'restored':
        baseline |= {registry.MIME_GUARD_DEFAULT_SOURCE, registry.MIME_GUARD_DEFAULT_INTENT,
                     registry.MIME_GUARD_DEFAULT_ACTIVE, registry.MIME_GUARD_DEFAULT_RESTORE,
                     registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                     registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
    elif marker['mode'] in ('merged-restored', 'explicit-merged'):
        baseline |= registry.MIME_GUARD_DEFAULT_MERGED_RECORDS | (set(marker['records']) & registry.MIME_GUARD_ANCHORS)
    elif marker['mode'] in ('anchored', 'explicit-anchored'):
        anchors = set(marker['records']) & registry.MIME_GUARD_ANCHORS
        if len(anchors) != 1:
            raise MimeRecoveryError('保護付き候補の再利用記録が不正です')
        baseline |= anchors
    anchors = set(marker['records']) & registry.MIME_GUARD_ANCHORS
    if len(anchors) == 1:
        _, anchor = _load_json(handle, next(iter(anchors)))
        if isinstance(anchor, dict) and anchor.get('schema') in (2, 3):
            baseline |= {registry.MIME_GUARD_MAINTENANCE_SOURCE}
            if anchor['schema'] == 3:
                baseline |= {registry.MIME_REPEAT_MAINTENANCE_SOURCE}
    names = handle.mime_names()
    if set(marker['records']) != baseline or not baseline | {registry.MIME_GUARD_REMOVE_INTENT} <= names:
        raise MimeRecoveryError('保護付き候補の撤去元記録が不足しています')
    records = {name: handle.read(name) for name in baseline}
    committed = handle.read(registry.COMMITTED)
    if (marker['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}
            or marker['committed_sha256'] != hashlib.sha256(committed[0]).hexdigest()
            or marker['committed_identity'] != committed[1]
            or records[registry.MIME_GUARD_REMOVE_SOURCE][0] != committed[0]
            or handle.mime_names() != names or handle.read(registry.MIME_GUARD_REMOVE_INTENT) != raw
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の撤去元が変更されました')
    return raw


def _resume_experimental_guarded_removal(handle):
    """Retire a guarded candidate and restore its association in isolation."""
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    view = CandidateView()
    draft = registry.MIME_MERGE_DRAFT_RECORDS
    remove = draft | {registry.MIME_REMOVE_INTENT, registry.MIME_REMOVE_ACTIVE}
    plan = remove | registry.MIME_RETIRED_PLAN_RECORDS
    for _ in range(12):
        marker = _validate_experimental_guarded_removal(handle)
        merge = view.mime_names() & registry.MIME_MERGE_RECORDS
        if not merge:
            _stage_candidate_restoration_evidence(view)
        elif merge == draft:
            _stage_candidate_removal_intent(view)
        elif merge == draft | {registry.MIME_REMOVE_INTENT}:
            _begin_experimental_candidate_removal(view)
        elif merge == remove:
            if _resume_experimental_candidate_removal(view, allow_retired_unrelated=True) != 'retired':
                raise MimeRecoveryError('保護付き候補の退避を確認できません')
            _stage_experimental_retired_plan(view)
        elif remove < merge and merge <= plan:
            _resume_experimental_retired_plan(view)
            if merge == plan:
                _stage_experimental_retired_apply_intent(view)
        elif merge == plan | {registry.MIME_RETIRED_APPLY_INTENT}:
            _stage_experimental_retired_temporary(view)
        elif merge == plan | {registry.MIME_RETIRED_APPLY_INTENT, registry.MIME_RETIRED_STAGED}:
            _stage_experimental_retired_replacement(view)
        elif merge == plan | {registry.MIME_RETIRED_APPLY_INTENT, registry.MIME_RETIRED_STAGED,
                              registry.MIME_RETIRED_REPLACE}:
            state = _resume_experimental_retired_replacement(view, allow_after_unrelated=True)
            if _validate_experimental_guarded_removal(handle) != marker:
                raise MimeRecoveryError('保護付き候補撤去中に記録が変更されました')
            return state
        else:
            raise MimeRecoveryError('保護付き候補撤去の途中状態を自動再開できません')
        if _validate_experimental_guarded_removal(handle) != marker:
            raise MimeRecoveryError('保護付き候補撤去中に記録が変更されました')
    raise MimeRecoveryError('保護付き候補撤去の実験が未完了です')


def _experimental_guard_release_evidence(handle):
    """Build a non-authorizing guard-release plan after candidate retirement."""
    _validate_experimental_guarded_removal(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    if _observe_experimental_retired_replacement(CandidateView(), allow_after_unrelated=True) != 'after-replace':
        raise MimeRecoveryError('候補の関連付けが復元されていません')
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
    original_raw = handle.read(registry.MIME_GUARD_BEFORE)[0]
    original = None if guard['observation']['config_absent'] else original_raw
    config = _open_target(guard['observation']['target_directory'])
    try:
        _check_parent(config, guard['observation'])
        installation_paths.verify_xdg_directory_path(guard['observation']['target_directory'], config)
        current = _read(config)
        identity = _file_identity(config)
        proposal = plan_guard_restore(original, guard['observation']['effective_id'], current)
        if proposal.status != 'restore-target':
            raise MimeRecoveryError('保護設定の復元対象が競合しています')
        result = ABSENT if proposal.content is None else proposal.content
        if (not isinstance(current, bytes) or not isinstance(result, bytes) or current == result
                or _observe_experimental_retired_replacement(CandidateView(), allow_after_unrelated=True) != 'after-replace'
                or _read(config) != current or _file_identity(config) != identity
                or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('保護設定の解除案の検査中に状態が変更されました')
        evidence = {'schema': 1, 'kind': 'guard-release-draft', 'authorizes_write': False,
                    'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
                    'current_sha256': hashlib.sha256(current).hexdigest(), 'current_identity': identity,
                    'result_sha256': hashlib.sha256(result).hexdigest(), 'result_absent': proposal.content is None,
                    'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                for name, item in records.items()}}
        return _json(evidence), current, result
    finally:
        os.close(config)


def _resume_experimental_guard_release_plan(handle):
    """Finish an unchanged prefix of a non-authorizing release draft."""
    order = (registry.MIME_GUARD_RELEASE_PLAN, registry.MIME_GUARD_RELEASE_CURRENT,
             registry.MIME_GUARD_RELEASE_RESULT)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_GUARD_RELEASE_PLAN_RECORDS
    present = handle.mime_names() & registry.MIME_GUARD_RELEASE_PLAN_RECORDS
    if present not in [set(order[:i]) for i in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護設定の解除案の記録順序が一致しません')
    for index in range(len(present), len(order) + 1):
        names = handle.mime_names()
        if names & registry.MIME_GUARD_RELEASE_PLAN_RECORDS != set(order[:index]):
            raise MimeRecoveryError('保護設定の解除案の記録順序が一致しません')
        saved = {name: handle.read(name) for name in order[:index]}
        fresh = _experimental_guard_release_evidence(SourceView())
        if (any(saved[name][0] != fresh[position] for position, name in enumerate(order[:index]))
                or handle.mime_names() != names or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護設定の解除案と現在の状態が一致しません')
        if index < len(order):
            handle.create(order[index], fresh[index])
    return fresh


def _stage_experimental_guard_release_plan(handle):
    if handle.mime_names() & registry.MIME_GUARD_RELEASE_RECORDS:
        raise MimeRecoveryError('保護設定の解除案が既にあります')
    evidence, _, _ = _experimental_guard_release_evidence(handle)
    handle.create(registry.MIME_GUARD_RELEASE_PLAN, evidence)
    return _resume_experimental_guard_release_plan(handle)


def _cancel_experimental_guard_release_draft(handle):
    """Discard a release draft while preserving independently changed rows."""
    if (not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護設定の解除案の取消しは利用できません')
    order = (registry.MIME_GUARD_RELEASE_PLAN, registry.MIME_GUARD_RELEASE_CURRENT,
             registry.MIME_GUARD_RELEASE_RESULT)
    marker = registry.MIME_GUARD_RELEASE_DRAFT_CANCEL
    blocked = {registry.MIME_GUARD_RELEASE_INTENT, registry.MIME_GUARD_RELEASE_STAGED,
               registry.MIME_GUARD_RELEASE_ACTIVE, registry.MIME_GUARD_RELEASE_CANCEL}
    if handle.mime_names() & blocked:
        raise MimeRecoveryError('保護設定の適用予定があるため解除案を取消せません')
    class SourceView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - set(order) - {marker}
    def same_source(old, fresh):
        if not isinstance(old, dict) or not isinstance(fresh, dict) or set(old) != set(fresh):
            return False
        changed = {'current_sha256', 'result_sha256', 'result_absent'}
        return ({key: value for key, value in old.items() if key not in changed}
                == {key: value for key, value in fresh.items() if key not in changed})
    names = handle.mime_names()
    if marker not in names:
        present = names & set(order)
        if present not in [set(order[:index]) for index in range(1, len(order) + 1)]:
            raise MimeRecoveryError('保護設定の解除案の作成順序が不正です')
        saved = {name: handle.read(name) for name in present}
        raw, draft = _load_json(handle, order[0])
        fresh = _experimental_guard_release_evidence(SourceView())
        if (raw != saved[order[0]] or raw[0] != _json(draft)
                or not same_source(draft, json.loads(fresh[0])) or handle.mime_names() != names
                or any(handle.read(name) != item for name, item in saved.items())):
            raise MimeRecoveryError('保護設定の解除案の取消し元が一致しません')
        if order[1] in present:
            current = saved[order[1]][0]
            _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
            original_raw = handle.read(registry.MIME_GUARD_BEFORE)[0]
            original = None if guard['observation']['config_absent'] else original_raw
            proposal = plan_guard_restore(original, guard['observation']['effective_id'], current)
            result = ABSENT if proposal.content is None else proposal.content
            if (proposal.status != 'restore-target' or type(draft.get('result_absent')) is not bool
                    or draft['result_absent'] != (proposal.content is None)
                    or hashlib.sha256(current).hexdigest() != draft['current_sha256']
                    or hashlib.sha256(result).hexdigest() != draft['result_sha256']
                    or (order[2] in present and saved[order[2]][0] != result)):
                raise MimeRecoveryError('保護設定の解除予定が一致しません')
        value = {'schema': 1, 'kind': 'guard-release-draft-cancel', 'draft': draft,
                 'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in saved.items()}}
        handle.create(marker, _json(value))
    raw, value = _load_json(handle, marker)
    if (not isinstance(value, dict) or set(value) != {'schema', 'kind', 'draft', 'records'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['kind'] != 'guard-release-draft-cancel' or raw[0] != _json(value)
            or not isinstance(value['draft'], dict) or not isinstance(value['records'], dict)):
        raise MimeRecoveryError('保護設定の解除案の取消し記録が不正です')
    initial = set(value['records'])
    if initial not in [set(order[:index]) for index in range(1, len(order) + 1)]:
        raise MimeRecoveryError('保護設定の解除案の取消し対象が不正です')
    reverse = tuple(name for name in reversed(order) if name in initial)
    expected_hash = {order[0]: hashlib.sha256(_json(value['draft'])).hexdigest(),
                     order[1]: value['draft'].get('current_sha256'), order[2]: value['draft'].get('result_sha256')}
    for name, item in value['records'].items():
        if (not isinstance(item, dict) or set(item) != {'sha256', 'identity'}
                or item['sha256'] != expected_hash[name] or not isinstance(item['identity'], list)
                or len(item['identity']) != 2 or any(type(part) is not int or part < 0 for part in item['identity'])
                or not isinstance(item['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', item['sha256'])):
            raise MimeRecoveryError('保護設定の解除案の取消し対象の識別が不正です')
    def verify():
        present = handle.mime_names() & set(order)
        if (present not in [set(reverse[index:]) for index in range(len(reverse) + 1)]
                or handle.read(marker) != raw or handle.mime_names() & blocked):
            raise MimeRecoveryError('保護設定の解除案の取消し順序が不正です')
        if not same_source(value['draft'], json.loads(_experimental_guard_release_evidence(SourceView())[0])):
            raise MimeRecoveryError('保護設定の解除案の取消し中に状態が変更されました')
        for name in present:
            item = handle.read(name)
            if (item[1] != value['records'][name]['identity']
                    or hashlib.sha256(item[0]).hexdigest() != value['records'][name]['sha256']):
                raise MimeRecoveryError('保護設定の解除案の取消し対象が変更されました')
        return present
    for name in reverse:
        if name in verify():
            os.unlink(name, dir_fd=handle.registry)
            os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('保護設定の解除案の取消しが未完了です')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _stage_experimental_guard_release_intent(handle):
    evidence, current, result = _resume_experimental_guard_release_plan(handle)
    plan = json.loads(evidence)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in registry.MIME_GUARD_RELEASE_PLAN_RECORDS}
    if _resume_experimental_guard_release_plan(handle) != (evidence, current, result):
        raise MimeRecoveryError('保護設定の解除予定が変更されました')
    marker = {'schema': 1, 'kind': 'guard-release-intent', 'authorizes_write': False,
              'temporary': None if plan['result_absent'] else '.dpane-mime-guard-' + secrets.token_hex(16),
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    if (handle.mime_names() != names or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護設定の解除記録が変更されました')
    handle.create(registry.MIME_GUARD_RELEASE_INTENT, _json(marker))
    return _observe_experimental_guard_release(handle)


def _observe_experimental_guard_release(handle, *, allow_before_unrelated=False):
    """Authenticate release evidence and observe before/after guard removal."""
    import candidate_default_probe
    import candidate_desktop
    if (type(allow_before_unrelated) is not bool or not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery
            or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護設定の解除実験は利用できません')
    intent_raw, intent = _load_json(handle, registry.MIME_GUARD_RELEASE_INTENT)
    if (not isinstance(intent, dict) or set(intent) != {'schema', 'kind', 'authorizes_write', 'temporary', 'records'}
            or type(intent['schema']) is not int or intent['schema'] != 1
            or intent['kind'] != 'guard-release-intent' or intent['authorizes_write'] is not False
            or intent_raw[0] != _json(intent) or not isinstance(intent['records'], dict)
            or set(intent['records']) != registry.MIME_GUARD_RELEASE_PLAN_RECORDS):
        raise MimeRecoveryError('保護設定の解除予定が不正です')
    plan_records = {name: handle.read(name) for name in registry.MIME_GUARD_RELEASE_PLAN_RECORDS}
    if intent['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in plan_records.items()}:
        raise MimeRecoveryError('保護設定の解除案が変更されました')
    try:
        plan = json.loads(plan_records[registry.MIME_GUARD_RELEASE_PLAN][0],
                          object_pairs_hook=registry.foundation._unique_pairs)
        current = plan_records[registry.MIME_GUARD_RELEASE_CURRENT][0]
        result = plan_records[registry.MIME_GUARD_RELEASE_RESULT][0]
        fields = {'schema', 'kind', 'authorizes_write', 'committed_sha256', 'committed_identity',
                  'current_sha256', 'current_identity', 'result_sha256', 'result_absent', 'records'}
        if (not isinstance(plan, dict) or set(plan) != fields or type(plan['schema']) is not int
                or plan['schema'] != 1 or plan['kind'] != 'guard-release-draft'
                or plan['authorizes_write'] is not False or type(plan['result_absent']) is not bool
                or plan_records[registry.MIME_GUARD_RELEASE_PLAN][0] != _json(plan)
                or not isinstance(plan['records'], dict)
                or plan['current_sha256'] != hashlib.sha256(current).hexdigest()
                or plan['result_sha256'] != hashlib.sha256(result).hexdigest()
                or (plan['result_absent'] and (result != ABSENT or intent['temporary'] is not None))
                or (not plan['result_absent'] and (not isinstance(intent['temporary'], str)
                    or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', intent['temporary'])))):
            raise MimeRecoveryError('保護設定の解除案が不正です')
        names = handle.mime_names()
        expected_base = set(plan['records']) | registry.MIME_GUARD_RELEASE_PLAN_RECORDS | {registry.MIME_GUARD_RELEASE_INTENT}
        optional = {registry.MIME_GUARD_RELEASE_STAGED, registry.MIME_GUARD_RELEASE_ACTIVE}
        if not expected_base <= names or names - expected_base - optional:
            raise MimeRecoveryError('保護設定の解除記録の集合が一致しません')
        records = {name: handle.read(name) for name in plan['records']}
        committed = handle.read(registry.COMMITTED)
        if (plan['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                               for name, item in records.items()}
                or plan['committed_sha256'] != hashlib.sha256(committed[0]).hexdigest()
                or plan['committed_identity'] != committed[1]):
            raise MimeRecoveryError('保護設定の解除元記録が変更されました')
        _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
        observed = guard['observation']
        original_raw = records[registry.MIME_GUARD_BEFORE][0]
        original = None if observed['config_absent'] else original_raw
        proposal = plan_guard_restore(original, observed['effective_id'], current)
        if (proposal.status != 'restore-target' or (proposal.content is None) != plan['result_absent']
                or (ABSENT if proposal.content is None else proposal.content) != result
                or observed['environment'] != _environment()):
            raise MimeRecoveryError('保護設定の解除予定が元の設定と一致しません')
        _, removal = _load_json(handle, registry.MIME_REMOVE_INTENT)
        staged_raw = staged = None
        if registry.MIME_GUARD_RELEASE_STAGED in names:
            staged_raw, staged = _load_json(handle, registry.MIME_GUARD_RELEASE_STAGED)
            if (plan['result_absent'] or not isinstance(staged, dict)
                    or set(staged) != {'schema', 'kind', 'intent_sha256', 'intent_identity', 'temporary_identity'}
                    or type(staged['schema']) is not int or staged['schema'] != 1
                    or staged['kind'] != 'guard-release-staged' or staged_raw[0] != _json(staged)
                    or staged['intent_sha256'] != hashlib.sha256(intent_raw[0]).hexdigest()
                    or staged['intent_identity'] != intent_raw[1]):
                raise MimeRecoveryError('保護設定の解除用一時実体が不正です')
        active_raw = None
        active = registry.MIME_GUARD_RELEASE_ACTIVE in names
        if active:
            active_raw, active_value = _load_json(handle, registry.MIME_GUARD_RELEASE_ACTIVE)
            expected = {'schema': 1, 'kind': 'guard-release-active', 'authorizes_apply': True,
                        'intent_sha256': hashlib.sha256(intent_raw[0]).hexdigest(), 'intent_identity': intent_raw[1],
                        'staged_sha256': None if staged_raw is None else hashlib.sha256(staged_raw[0]).hexdigest(),
                        'staged_identity': None if staged_raw is None else staged_raw[1]}
            if (active_value != expected or active_raw[0] != _json(expected)
                    or (not plan['result_absent'] and staged_raw is None)):
                raise MimeRecoveryError('保護設定の解除許可が不正です')
        config = _open_target(observed['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(removal['desktop_directory'])
            try:
                def check():
                    if observed['environment'] != _environment():
                        raise MimeRecoveryError('保護設定の解除環境が変更されました')
                    _check_parent(config, observed)
                    installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
                    installation_paths.verify_xdg_directory_path(removal['desktop_directory'], apps)
                    if [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != removal['desktop_parent_identity']:
                        raise MimeRecoveryError('候補の配置先が変更されました')
                    candidate_default_probe._desktop_sources_absent(
                        config, (observed['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                    if candidate_desktop._observe_retired_candidate(
                            apps, DESKTOP_ID, removal['retired_name'], removal['candidate_identity'],
                            removal['candidate_sha256']) != 'retired':
                        raise MimeRecoveryError('候補が退避されていません')
                    if plan['result_absent']:
                        _reject_temporaries(config)
                        content = _read(config)
                        if (content is not None and _file_identity(config) == plan['current_identity']
                                and (content == current or (allow_before_unrelated
                                     and _directory_target_lines(content) == _directory_target_lines(current)))):
                            state = 'before'
                        elif content is None and active:
                            state = 'after'
                        else:
                            raise MimeRecoveryError('保護設定の削除前後を識別できません')
                    elif staged is None:
                        _reject_temporaries(config)
                        content = _read(config)
                        if (content is None or _file_identity(config) != plan['current_identity']
                                or (content != current and (not allow_before_unrelated
                                    or _directory_target_lines(content) != _directory_target_lines(current)))):
                            raise MimeRecoveryError('保護設定の解除前が変更されました')
                        state = 'intent'
                    else:
                        observed_state = _observe_candidate_restoration_replacement(
                            config, intent['temporary'], current, plan['current_identity'], result,
                            staged['temporary_identity'], allow_before_unrelated=allow_before_unrelated)
                        state = 'before' if observed_state == 'before-replace' else 'after'
                        if state == 'after' and not active:
                            raise MimeRecoveryError('保護設定の解除は許可されていません')
                    return state
                state = check()
                if (candidate_default_probe._query_effective() != observed['effective_id']
                        or DESKTOP_ID in candidate_default_probe._query_associated() or check() != state
                        or candidate_default_probe._query_effective() != observed['effective_id']
                        or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
                        or handle.read(registry.MIME_GUARD_RELEASE_INTENT) != intent_raw
                        or any(handle.read(name) != item for name, item in {**records, **plan_records}.items())
                        or (staged_raw is not None and handle.read(registry.MIME_GUARD_RELEASE_STAGED) != staged_raw)
                        or (active and handle.read(registry.MIME_GUARD_RELEASE_ACTIVE) != active_raw)):
                    raise MimeRecoveryError('保護設定の解除確認中に状態が変更されました')
                return state
            finally:
                os.close(apps)
        finally:
            os.close(config)
    except (OSError, KeyError, TypeError, ValueError, installation_paths.InstallationPathError,
            candidate_default_probe.CandidateProbeError, candidate_desktop.CandidateDesktopError) as error:
        raise MimeRecoveryError(f'保護設定の解除状態を確認できません: {error}') from error


def _stage_experimental_guard_release_temporary(handle):
    if _observe_experimental_guard_release(handle) != 'intent':
        raise MimeRecoveryError('保護設定の解除用一時実体を作成できません')
    intent, value = _load_json(handle, registry.MIME_GUARD_RELEASE_INTENT)
    _, plan = _load_json(handle, registry.MIME_GUARD_RELEASE_PLAN)
    _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
    current = handle.read(registry.MIME_GUARD_RELEASE_CURRENT)[0]
    result = handle.read(registry.MIME_GUARD_RELEASE_RESULT)[0]
    config = _open_target(guard['observation']['target_directory'])
    fd = None
    try:
        if _observe_experimental_guard_release(handle) != 'intent':
            raise MimeRecoveryError('保護設定の解除予定が変更されました')
        _check_parent(config, guard['observation'])
        installation_paths.verify_xdg_directory_path(guard['observation']['target_directory'], config)
        fd = os.open(value['temporary'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        os.fchmod(fd, plan['current_identity'][2])
        remaining = memoryview(result)
        while remaining:
            count = os.write(fd, remaining)
            if count <= 0:
                raise MimeRecoveryError('保護設定の解除用一時実体を書き込めません')
            remaining = remaining[count:]
        os.fsync(fd)
        info = os.fstat(fd)
        identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        os.fsync(config)
        if _observe_candidate_restoration_replacement(config, value['temporary'], current,
                                                       plan['current_identity'], result, identity) != 'before-replace':
            raise MimeRecoveryError('保護設定の解除用一時実体が一致しません')
        record = {'schema': 1, 'kind': 'guard-release-staged',
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'temporary_identity': identity}
        handle.create(registry.MIME_GUARD_RELEASE_STAGED, _json(record))
        return _observe_experimental_guard_release(handle)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(config)


def _resume_experimental_guard_release(handle):
    """Remove the guard only after the candidate is verifiably retired."""
    state = _observe_experimental_guard_release(handle)
    _, plan = _load_json(handle, registry.MIME_GUARD_RELEASE_PLAN)
    if state == 'intent':
        _stage_experimental_guard_release_temporary(handle)
        state = _observe_experimental_guard_release(handle)
    if state == 'before' and registry.MIME_GUARD_RELEASE_ACTIVE not in handle.mime_names():
        intent = handle.read(registry.MIME_GUARD_RELEASE_INTENT)
        staged = (handle.read(registry.MIME_GUARD_RELEASE_STAGED)
                  if registry.MIME_GUARD_RELEASE_STAGED in handle.mime_names() else None)
        marker = {'schema': 1, 'kind': 'guard-release-active', 'authorizes_apply': True,
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'staged_sha256': None if staged is None else hashlib.sha256(staged[0]).hexdigest(),
                  'staged_identity': None if staged is None else staged[1]}
        if _observe_experimental_guard_release(handle) != 'before':
            raise MimeRecoveryError('保護設定の解除前に状態が変更されました')
        handle.create(registry.MIME_GUARD_RELEASE_ACTIVE, _json(marker))
    _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
    config = _open_target(guard['observation']['target_directory'])
    try:
        state = _observe_experimental_guard_release(handle)
        _check_parent(config, guard['observation'])
        installation_paths.verify_xdg_directory_path(guard['observation']['target_directory'], config)
        if state == 'before':
            _, intent = _load_json(handle, registry.MIME_GUARD_RELEASE_INTENT)
            if plan['result_absent']:
                os.unlink('mimeapps.list', dir_fd=config)
            else:
                os.replace(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
            os.fsync(config)
        os.fsync(config)
        if _observe_experimental_guard_release(handle) != 'after':
            raise MimeRecoveryError('保護設定の解除後を確認できません')
        return 'after'
    finally:
        os.close(config)


def _cancel_experimental_guard_release(handle):
    """Cancel a not-yet-applied release while preserving unrelated edits."""
    import candidate_default_probe
    import candidate_desktop
    if (not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery
            or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護設定の解除案を取消せません')
    marker_name = registry.MIME_GUARD_RELEASE_CANCEL
    order_all = (registry.MIME_GUARD_RELEASE_ACTIVE, registry.MIME_GUARD_RELEASE_STAGED,
                 registry.MIME_GUARD_RELEASE_INTENT, registry.MIME_GUARD_RELEASE_RESULT,
                 registry.MIME_GUARD_RELEASE_CURRENT, registry.MIME_GUARD_RELEASE_PLAN)
    if marker_name not in handle.mime_names():
        state = _observe_experimental_guard_release(handle, allow_before_unrelated=True)
        if state not in ('intent', 'before'):
            raise MimeRecoveryError('保護設定の解除が適用済みのため取消せません')
        names = handle.mime_names()
        records = {name: handle.read(name) for name in names}
        committed = handle.read(registry.COMMITTED)
        _, plan = _load_json(handle, registry.MIME_GUARD_RELEASE_PLAN)
        _, intent = _load_json(handle, registry.MIME_GUARD_RELEASE_INTENT)
        _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
        _, removal = _load_json(handle, registry.MIME_REMOVE_INTENT)
        staged = None
        if registry.MIME_GUARD_RELEASE_STAGED in names:
            _, staged = _load_json(handle, registry.MIME_GUARD_RELEASE_STAGED)
        obs = {'environment': guard['observation']['environment'],
               'target_directory': guard['observation']['target_directory'],
               'parent_identity': guard['observation']['parent_identity'],
               'target_identity': plan['current_identity'],
               'target_keys': _directory_target_lines(handle.read(registry.MIME_GUARD_RELEASE_CURRENT)[0]),
               'desktop_directory': removal['desktop_directory'],
               'desktop_parent_identity': removal['desktop_parent_identity'],
               'candidate_identity': removal['candidate_identity'], 'candidate_sha256': removal['candidate_sha256'],
               'retired_name': removal['retired_name'], 'effective_id': removal['effective_id'],
               'temporary': intent['temporary'],
               'temporary_identity': None if staged is None else staged['temporary_identity'],
               'temporary_sha256': None if staged is None else plan['result_sha256']}
        marker = {'schema': 1, 'kind': 'guard-release-cancel', 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                  'committed_identity': committed[1], 'observation': obs,
                  'order': [name for name in order_all if name in names],
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}}
        if (_observe_experimental_guard_release(handle, allow_before_unrelated=True) != state
                or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('保護設定の解除取消し前に状態が変更されました')
        handle.create(marker_name, _json(marker))
    raw, marker = _load_json(handle, marker_name)
    fields = {'schema', 'kind', 'committed_sha256', 'committed_identity', 'observation', 'order', 'records'}
    required = registry.MIME_GUARD_RELEASE_PLAN_RECORDS | {registry.MIME_GUARD_RELEASE_INTENT}
    if (not isinstance(marker, dict) or set(marker) != fields or type(marker['schema']) is not int
            or marker['schema'] != 1 or marker['kind'] != 'guard-release-cancel' or raw[0] != _json(marker)
            or not isinstance(marker['records'], dict) or not isinstance(marker['order'], list)
            or marker['order'] != [name for name in order_all if name in marker['records']]
            or not required <= set(marker['order']) or marker_name in marker['records']
            or not set(marker['records']) <= registry.ALL_MIME_RECORDS):
        raise MimeRecoveryError('保護設定の解除取消し記録が不正です')
    obs = marker['observation']
    obs_fields = {'environment', 'target_directory', 'parent_identity', 'target_identity', 'target_keys',
                  'desktop_directory', 'desktop_parent_identity', 'candidate_identity', 'candidate_sha256',
                  'retired_name', 'effective_id', 'temporary', 'temporary_identity', 'temporary_sha256'}
    if (not isinstance(obs, dict) or set(obs) != obs_fields or obs['environment'] != _environment()
            or obs['target_directory'] != _target_directory() or not isinstance(obs['target_keys'], dict)
            or set(obs['target_keys']) != {'Default Applications', 'Added Associations', 'Removed Associations'}
            or not isinstance(obs['retired_name'], str)
            or not re.fullmatch(r'\.dpane-retired-[0-9a-f]{32}', obs['retired_name'])
            or (obs['temporary'] is not None and (not isinstance(obs['temporary'], str)
                or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', obs['temporary'])))):
        raise MimeRecoveryError('保護設定の解除取消し環境が不正です')
    config = _open_target(obs['target_directory'])
    try:
        apps = installation_paths.open_xdg_directory(obs['desktop_directory'])
        try:
            def verify():
                names = handle.mime_names()
                remaining = names - {marker_name}
                baseline = set(marker['records']) - set(marker['order'])
                if (remaining - baseline not in [set(marker['order'][i:]) for i in range(len(marker['order']) + 1)]
                        or not baseline <= remaining or handle.read(marker_name) != raw
                        or handle.names() != {registry.COMMITTED}):
                    raise MimeRecoveryError('保護設定の解除取消し順序が一致しません')
                committed = handle.read(registry.COMMITTED)
                records = {name: handle.read(name) for name in remaining}
                if (marker['committed_sha256'] != hashlib.sha256(committed[0]).hexdigest()
                        or marker['committed_identity'] != committed[1]
                        or any(marker['records'][name] != {'sha256': hashlib.sha256(item[0]).hexdigest(),
                                                           'identity': item[1]} for name, item in records.items())):
                    raise MimeRecoveryError('保護設定の解除取消し元が変更されました')
                _check_environment({'environment': obs['environment']})
                _check_parent(config, obs)
                installation_paths.verify_xdg_directory_path(obs['target_directory'], config)
                installation_paths.verify_xdg_directory_path(obs['desktop_directory'], apps)
                if [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != obs['desktop_parent_identity']:
                    raise MimeRecoveryError('候補の配置先が変更されました')
                candidate_default_probe._desktop_sources_absent(
                    config, (obs['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                current = _read(config)
                try:
                    current_keys = _directory_target_lines(current)
                except MimePlanError as error:
                    raise MimeRecoveryError(f'保護設定の取消し対象を解釈できません: {error}') from error
                if (current is None or _file_identity(config) != obs['target_identity']
                        or current_keys != obs['target_keys']):
                    raise MimeRecoveryError('保護設定の解除取消し対象が変更されました')
                temp_names = {name for name in os.listdir(config) if name.startswith('.dpane-mime-')}
                temporary = obs['temporary']
                if temp_names - ({temporary} if temporary is not None else set()):
                    raise MimeRecoveryError('不明なMIME一時ファイルがあります')
                present = temporary is not None and temporary in temp_names
                if present:
                    if registry.MIME_GUARD_RELEASE_STAGED not in remaining:
                        raise MimeRecoveryError('記録のない一時実体は取消せません')
                    data = _read(config, temporary)
                    info = os.stat(temporary, dir_fd=config, follow_symlinks=False)
                    if (data is None or hashlib.sha256(data).hexdigest() != obs['temporary_sha256']
                            or [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != obs['temporary_identity']):
                        raise MimeRecoveryError('保護設定の解除用一時実体が変更されました')
                def temporary_unchanged():
                    if not present:
                        return True
                    info = os.stat(temporary, dir_fd=config, follow_symlinks=False)
                    return (_read(config, temporary) == data
                            and [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] == obs['temporary_identity'])
                if (candidate_desktop._observe_retired_candidate(
                        apps, DESKTOP_ID, obs['retired_name'], obs['candidate_identity'], obs['candidate_sha256'])
                        != 'retired' or candidate_default_probe._query_effective() != obs['effective_id']
                        or DESKTOP_ID in candidate_default_probe._query_associated()
                        or _read(config) != current or _file_identity(config) != obs['target_identity']
                        or {name for name in os.listdir(config) if name.startswith('.dpane-mime-')} != temp_names
                        or not temporary_unchanged()
                        or handle.mime_names() != names or handle.read(marker_name) != raw
                        or any(handle.read(name) != item for name, item in records.items())):
                    raise MimeRecoveryError('保護設定の解除取消し中に状態が変更されました')
                return present, records
            present, _ = verify()
            if present:
                os.unlink(obs['temporary'], dir_fd=config)
                os.fsync(config)
            for name in marker['order']:
                present, records = verify()
                if present:
                    raise MimeRecoveryError('保護設定の解除用一時実体が残っています')
                if name not in records:
                    continue
                os.unlink(name, dir_fd=handle.registry)
                os.fsync(handle.registry)
            present, records = verify()
            if present or set(records) & set(marker['order']):
                raise MimeRecoveryError('保護設定の解除取消しが未完了です')
            os.unlink(marker_name, dir_fd=handle.registry)
            os.fsync(handle.registry)
            handle.validate()
        finally:
            os.close(apps)
    finally:
        os.close(config)


def _directory_target_lines(data):
    lines, _, targets = _locate_all(data)
    return {section: (None if section not in targets else lines[targets[section]].rstrip('\r\n'))
            for section in ('Default Applications', 'Added Associations', 'Removed Associations')}


def _stage_experimental_guard_finalize(handle):
    """Bind final settings, retired candidate and all cleanup records."""
    if registry.MIME_GUARD_FINALIZE in handle.mime_names():
        raise MimeRecoveryError('保護付き撤去の確定記録が既にあります')
    if _observe_experimental_guard_release(handle) != 'after':
        raise MimeRecoveryError('保護設定の解除が未完了です')
    committed, old = _record(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    _, release = _load_json(handle, registry.MIME_GUARD_RELEASE_PLAN)
    _, guard = _load_json(handle, registry.MIME_GUARD_PLAN)
    _, removal = _load_json(handle, registry.MIME_REMOVE_INTENT)
    result = handle.read(registry.MIME_GUARD_RELEASE_RESULT)[0]
    final_content = None if release['result_absent'] else result
    staged = None
    if final_content is not None:
        _, staged = _load_json(handle, registry.MIME_GUARD_RELEASE_STAGED)
    final = dict(old, operation='mime-restore', mime_recovery=None, prune=None, uninstall=None,
                 previous={'sha256': hashlib.sha256(committed[0]).hexdigest()})
    layout = installation_paths.release_layout()
    installation_operation.validate(final, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    observation = {'environment': guard['observation']['environment'],
                   'target_directory': guard['observation']['target_directory'],
                   'parent_identity': guard['observation']['parent_identity'],
                   'target_identity': None if staged is None else staged['temporary_identity'],
                   'target_keys': _directory_target_lines(final_content),
                   'desktop_directory': removal['desktop_directory'],
                   'desktop_parent_identity': removal['desktop_parent_identity'],
                   'candidate_identity': removal['candidate_identity'], 'candidate_sha256': removal['candidate_sha256'],
                   'retired_name': removal['retired_name'], 'effective_id': removal['effective_id']}
    marker = {'schema': 1, 'kind': 'guarded-removal-finalize', 'authorizes_finalize': True,
              'prior_sha256': hashlib.sha256(committed[0]).hexdigest(), 'prior_identity': committed[1],
              'final_record': final, 'observation': observation, 'order': sorted(names),
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    if (_observe_experimental_guard_release(handle) != 'after' or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き撤去の確定前に状態が変更されました')
    handle.create(registry.MIME_GUARD_FINALIZE, _json(marker))
    return _observe_experimental_guard_finalize(handle)


def _stage_experimental_explicit_finalize(handle):
    """Bind an explicit-default candidate removal with no guard to release."""
    if registry.MIME_GUARD_FINALIZE in handle.mime_names():
        raise MimeRecoveryError('候補撤去の確定記録が既にあります')
    _, removal_marker = _load_json(handle, registry.MIME_GUARD_REMOVE_INTENT)
    if not isinstance(removal_marker, dict) or not str(removal_marker.get('mode', '')).startswith('explicit'):
        raise MimeRecoveryError('明示既定の候補撤去記録ではありません')
    _validate_experimental_guarded_removal(handle)
    class CandidateView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - (registry.MIME_GUARD_RECORDS | registry.MIME_EXPLICIT_RECORDS)
    if _observe_experimental_retired_replacement(CandidateView(), allow_after_unrelated=True) != 'after-replace':
        raise MimeRecoveryError('候補の関連付けが復元されていません')
    committed, old = _record(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    _, _, prepared = _prepared(handle)
    _, removal = _load_json(handle, registry.MIME_REMOVE_INTENT)
    _, staged = _load_json(handle, registry.MIME_RETIRED_STAGED)
    result = handle.read(registry.MIME_RETIRED_RESTORED)[0]
    config = _open_target(prepared['target_directory'])
    try:
        current = _read(config)
        restore_absence = prepared['before_absent'] and current == b'' and result == b''
        final = dict(old, operation='mime-restore', mime_recovery=None, prune=None, uninstall=None,
                     previous={'sha256': hashlib.sha256(committed[0]).hexdigest()})
        layout = installation_paths.release_layout()
        installation_operation.validate(final, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        observation = {'environment': prepared['environment'], 'target_directory': prepared['target_directory'],
                       'parent_identity': prepared['parent_identity'], 'target_identity': staged['temporary_identity'],
                       'target_keys': _directory_target_lines(result),
                       'desktop_directory': removal['desktop_directory'],
                       'desktop_parent_identity': removal['desktop_parent_identity'],
                       'candidate_identity': removal['candidate_identity'], 'candidate_sha256': removal['candidate_sha256'],
                       'retired_name': removal['retired_name'], 'effective_id': removal['effective_id']}
        marker = {'schema': 1, 'kind': 'explicit-absent-finalize' if restore_absence else 'explicit-removal-finalize',
                  'authorizes_finalize': True,
                  'prior_sha256': hashlib.sha256(committed[0]).hexdigest(), 'prior_identity': committed[1],
                  'final_record': final, 'observation': observation, 'order': sorted(names),
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}}
        if (_observe_experimental_retired_replacement(CandidateView(), allow_after_unrelated=True) != 'after-replace'
                or _read(config) != current or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('明示既定の候補撤去の確定前に状態が変更されました')
        handle.create(registry.MIME_GUARD_FINALIZE, _json(marker))
        return _observe_experimental_guard_finalize(handle)
    finally:
        os.close(config)


def _observe_experimental_guard_finalize(handle):
    """Verify each ordered cleanup step without adopting unknown objects."""
    import candidate_default_probe
    import candidate_desktop
    if (not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き撤去の確定実験は利用できません')
    raw, marker = _load_json(handle, registry.MIME_GUARD_FINALIZE)
    fields = {'schema', 'kind', 'authorizes_finalize', 'prior_sha256', 'prior_identity',
              'final_record', 'observation', 'order', 'records'}
    if (not isinstance(marker, dict) or set(marker) != fields or type(marker['schema']) is not int
            or marker['schema'] != 1 or marker['kind'] not in
               ('guarded-removal-finalize', 'explicit-removal-finalize', 'explicit-absent-finalize')
            or marker['authorizes_finalize'] is not True or raw[0] != _json(marker)
            or not isinstance(marker['records'], dict) or not isinstance(marker['order'], list)
            or marker['order'] != sorted(marker['records']) or registry.MIME_GUARD_FINALIZE in marker['records']
            or not set(marker['records']) <= registry.ALL_MIME_RECORDS):
        raise MimeRecoveryError('保護付き撤去の確定記録が不正です')
    required = {registry.MIME_GUARD_PLAN, registry.MIME_GUARD_BEFORE, registry.MIME_GUARD_REMOVE_SOURCE,
                registry.MIME_GUARD_REMOVE_INTENT, registry.MIME_REMOVE_INTENT, registry.MIME_RETIRED_REPLACE,
                registry.MIME_GUARD_RELEASE_PLAN, registry.MIME_GUARD_RELEASE_CURRENT,
                registry.MIME_GUARD_RELEASE_RESULT, registry.MIME_GUARD_RELEASE_INTENT,
                registry.MIME_GUARD_RELEASE_ACTIVE}
    if marker['kind'] in ('explicit-removal-finalize', 'explicit-absent-finalize'):
        required = {registry.MIME_GUARD_REMOVE_SOURCE, registry.MIME_GUARD_REMOVE_INTENT,
                    registry.MIME_REMOVE_INTENT, registry.MIME_RETIRED_REPLACE, registry.MIME_RETIRED_STAGED,
                    registry.MIME_RETIRED_RESTORED}
    if not required <= set(marker['records']):
        raise MimeRecoveryError('保護付き撤去の確定元記録が不足しています')
    layout = installation_paths.release_layout()
    final = installation_operation.validate(marker['final_record'], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if (final['operation'] != 'mime-restore' or final['mime_recovery'] is not None
            or final['previous'] != {'sha256': marker['prior_sha256']}):
        raise MimeRecoveryError('保護付き撤去の確定予定が不正です')
    names = handle.mime_names()
    remaining = names - {registry.MIME_GUARD_FINALIZE}
    order = marker['order']
    if remaining not in [set(order[i:]) for i in range(len(order) + 1)]:
        raise MimeRecoveryError('保護付き撤去の後処理順序が一致しません')
    records = {name: handle.read(name) for name in remaining}
    if any(marker['records'][name] != {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
           for name, item in records.items()):
        raise MimeRecoveryError('保護付き撤去の後処理対象が変更されました')
    op_names = handle.names()
    if op_names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('保護付き撤去の確定途中を確認できません')
    committed = handle.read(registry.COMMITTED)
    pending = handle.read(registry.PENDING) if registry.PENDING in op_names else None
    final_bytes = _json(final)
    if pending is not None and pending[0] != final_bytes:
        raise MimeRecoveryError('保護付き撤去の未完了記録が一致しません')
    if hashlib.sha256(committed[0]).hexdigest() == marker['prior_sha256'] and committed[1] == marker['prior_identity']:
        prior = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        expected = dict(prior, operation='mime-restore', mime_recovery=None, prune=None, uninstall=None,
                        previous={'sha256': marker['prior_sha256']})
        if final != expected or remaining != set(order):
            raise MimeRecoveryError('保護付き撤去の確定前状態が一致しません')
        phase = 'before-commit'
    elif committed[0] == final_bytes:
        phase = 'committed'
    else:
        raise MimeRecoveryError('保護付き撤去の確定記録が一致しません')
    obs = marker['observation']
    obs_fields = {'environment', 'target_directory', 'parent_identity', 'target_identity', 'target_keys',
                  'desktop_directory', 'desktop_parent_identity', 'candidate_identity', 'candidate_sha256',
                  'retired_name', 'effective_id'}
    if (not isinstance(obs, dict) or set(obs) != obs_fields or obs['environment'] != _environment()
            or obs['target_directory'] != _target_directory() or not isinstance(obs['target_keys'], dict)
            or set(obs['target_keys']) != {'Default Applications', 'Added Associations', 'Removed Associations'}
            or any(value is not None and not isinstance(value, str) for value in obs['target_keys'].values())
            or not isinstance(obs['retired_name'], str)
            or not re.fullmatch(r'\.dpane-retired-[0-9a-f]{32}', obs['retired_name'])
            or not isinstance(obs['candidate_sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', obs['candidate_sha256'])
            or not isinstance(obs['candidate_identity'], list) or len(obs['candidate_identity']) != 3
            or any(type(part) is not int or part < 0 for part in obs['candidate_identity'])):
        raise MimeRecoveryError('保護付き撤去の環境記録が不正です')
    if marker['kind'] == 'explicit-absent-finalize':
        if (not isinstance(obs['target_identity'], list) or len(obs['target_identity']) != 3
                or any(type(part) is not int or part < 0 for part in obs['target_identity'])
                or obs['target_keys'] != _directory_target_lines(None)):
            raise MimeRecoveryError('設定不在の復元記録が不正です')
        if phase == 'before-commit':
            _, _, prepared = _prepared(handle)
            _, staged = _load_json(handle, registry.MIME_RETIRED_STAGED)
            if (not prepared['before_absent'] or handle.read(registry.MIME_RETIRED_RESTORED)[0] != b''
                    or not isinstance(staged, dict) or staged.get('temporary_identity') != obs['target_identity']):
                raise MimeRecoveryError('設定不在の復元元が一致しません')
    data_home = obs['environment']['XDG_DATA_HOME'] or os.path.join(obs['environment']['HOME'] or str(layout.home),
                                                                  '.local', 'share')
    if (not os.path.isabs(data_home) or any(part in ('.', '..') for part in data_home.split('/'))
            or obs['desktop_directory'] != os.path.join(data_home, 'applications')):
        raise MimeRecoveryError('保護付き撤去の候補配置先が不正です')
    try:
        config = _open_target(obs['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(obs['desktop_directory'])
            try:
                def check():
                    if obs['environment'] != _environment():
                        raise MimeRecoveryError('保護付き撤去の環境が変更されました')
                    _check_parent(config, obs)
                    installation_paths.verify_xdg_directory_path(obs['target_directory'], config)
                    installation_paths.verify_xdg_directory_path(obs['desktop_directory'], apps)
                    if [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != obs['desktop_parent_identity']:
                        raise MimeRecoveryError('候補の配置先が変更されました')
                    _reject_temporaries(config)
                    candidate_default_probe._desktop_sources_absent(
                        config, (obs['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                    current = _read(config)
                    if marker['kind'] == 'explicit-absent-finalize':
                        if (current is not None and (phase != 'before-commit' or current != b''
                                or _file_identity(config) != obs['target_identity'])):
                            raise MimeRecoveryError('不在に戻す対象設定が変更されました')
                    elif (_directory_target_lines(current) != obs['target_keys']
                            or (obs['target_identity'] is not None and
                                (current is None or _file_identity(config) != obs['target_identity']))):
                        raise MimeRecoveryError('保護付き撤去後の対象設定が変更されました')
                    try:
                        os.stat(DESKTOP_ID, dir_fd=apps, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise MimeRecoveryError('撤去済み候補が再出現しました')
                    try:
                        os.stat(obs['retired_name'], dir_fd=apps, follow_symlinks=False)
                    except FileNotFoundError:
                        candidate_state = 'removed'
                    else:
                        candidate_state = candidate_desktop._observe_retired_candidate(
                            apps, DESKTOP_ID, obs['retired_name'], obs['candidate_identity'], obs['candidate_sha256'])
                        if candidate_state != 'retired':
                            raise MimeRecoveryError('候補退避の状態が一致しません')
                    return candidate_state
                candidate_state = check()
                if (phase == 'before-commit' and candidate_state != 'retired'
                        or candidate_state == 'retired' and remaining != set(order)
                        or candidate_default_probe._query_effective() != obs['effective_id']
                        or DESKTOP_ID in candidate_default_probe._query_associated()
                        or check() != candidate_state or candidate_default_probe._query_effective() != obs['effective_id']
                        or handle.names() != op_names or handle.mime_names() != names
                        or handle.read(registry.COMMITTED) != committed or handle.read(registry.MIME_GUARD_FINALIZE) != raw
                        or (pending is not None and handle.read(registry.PENDING) != pending)
                        or any(handle.read(name) != item for name, item in records.items())):
                    raise MimeRecoveryError('保護付き撤去の後処理中に状態が変更されました')
                return phase, candidate_state
            finally:
                os.close(apps)
        finally:
            os.close(config)
    except (OSError, KeyError, TypeError, ValueError, installation_paths.InstallationPathError,
            candidate_default_probe.CandidateProbeError, candidate_desktop.CandidateDesktopError) as error:
        raise MimeRecoveryError(f'保護付き撤去の後処理を確認できません: {error}') from error


def _resume_experimental_guard_finalize(handle):
    """Publish a final operation and remove only the authenticated suffix."""
    raw, marker = _load_json(handle, registry.MIME_GUARD_FINALIZE)
    phase, candidate = _observe_experimental_guard_finalize(handle)
    if marker['kind'] == 'explicit-absent-finalize' and phase == 'before-commit':
        config = _open_target(marker['observation']['target_directory'])
        try:
            if _observe_experimental_guard_finalize(handle) != ('before-commit', 'retired'):
                raise MimeRecoveryError('設定不在の復元前に状態が変更されました')
            current = _read(config)
            if current is not None:
                if current != b'' or _file_identity(config) != marker['observation']['target_identity']:
                    raise MimeRecoveryError('不在に戻す対象設定が変更されました')
                os.unlink('mimeapps.list', dir_fd=config)
            os.fsync(config)
            if _read(config) is not None or _observe_experimental_guard_finalize(handle) != ('before-commit', 'retired'):
                raise MimeRecoveryError('設定不在の復元後に状態が変更されました')
        finally:
            os.close(config)
    if phase == 'before-commit':
        committed = handle.read(registry.COMMITTED)
        if registry.PENDING not in handle.names():
            handle.create(registry.PENDING, _json(marker['final_record']))
        pending = handle.read(registry.PENDING)
        if _observe_experimental_guard_finalize(handle) != ('before-commit', 'retired'):
            raise MimeRecoveryError('保護付き撤去の確定前に状態が変更されました')
        handle.commit_staged(pending, committed)
        phase, candidate = _observe_experimental_guard_finalize(handle)
    if phase != 'committed':
        raise MimeRecoveryError('保護付き撤去を確定できません')
    if registry.PENDING in handle.names():
        handle.finalize_committed_cleanup()
    if candidate == 'retired':
        obs = marker['observation']
        apps = installation_paths.open_xdg_directory(obs['desktop_directory'])
        try:
            if _observe_experimental_guard_finalize(handle) != ('committed', 'retired'):
                raise MimeRecoveryError('退避候補の削除前に状態が変更されました')
            if [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != obs['desktop_parent_identity']:
                raise MimeRecoveryError('候補の配置先が変更されました')
            installation_paths.verify_xdg_directory_path(obs['desktop_directory'], apps)
            os.unlink(obs['retired_name'], dir_fd=apps)
            os.fsync(apps)
        finally:
            os.close(apps)
    else:
        obs = marker['observation']
        apps = installation_paths.open_xdg_directory(obs['desktop_directory'])
        try:
            if [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != obs['desktop_parent_identity']:
                raise MimeRecoveryError('候補の配置先が変更されました')
            installation_paths.verify_xdg_directory_path(obs['desktop_directory'], apps)
            os.fsync(apps)
        finally:
            os.close(apps)
        if _observe_experimental_guard_finalize(handle) != ('committed', 'removed'):
            raise MimeRecoveryError('候補の削除後に状態が変更されました')
    for name in marker['order']:
        if name not in handle.mime_names():
            continue
        if _observe_experimental_guard_finalize(handle) != ('committed', 'removed'):
            raise MimeRecoveryError('保護付き撤去の後処理状態が一致しません')
        entry = handle.read(name)
        expected = marker['records'][name]
        if expected != {'sha256': hashlib.sha256(entry[0]).hexdigest(), 'identity': entry[1]}:
            raise MimeRecoveryError('保護付き撤去の後処理対象が変更されました')
        os.unlink(name, dir_fd=handle.registry)
        os.fsync(handle.registry)
    if (_observe_experimental_guard_finalize(handle) != ('committed', 'removed')
            or handle.read(registry.MIME_GUARD_FINALIZE) != raw):
        raise MimeRecoveryError('保護付き撤去の後処理が未完了です')
    os.unlink(registry.MIME_GUARD_FINALIZE, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()
    return 'completed'


def _resume_guarded_candidate_removal_experiment(handle):
    """Drive the isolated candidate, guard and journal removal stages."""
    if (not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT
            or not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('保護付き候補撤去の実験は利用できません')
    for _ in range(20):
        names = handle.mime_names()
        if not names:
            _, record = _record(handle)
            if record['operation'] != 'mime-restore' or record['mime_recovery'] is not None:
                raise MimeRecoveryError('保護付き候補撤去の完了を確認できません')
            return 'removed'
        if registry.MIME_GUARD_FINALIZE in names:
            _resume_experimental_guard_finalize(handle)
        elif names & {registry.MIME_GUARD_REARM_PLAN, registry.MIME_GUARD_REARM_STAGED}:
            _resume_guarded_candidate_rearm(handle)
        elif registry.MIME_GUARD_RELEASE_DRAFT_CANCEL in names:
            _cancel_experimental_guard_release_draft(handle)
        elif registry.MIME_GUARD_RELEASE_CANCEL in names:
            _cancel_experimental_guard_release(handle)
        elif registry.MIME_GUARD_RELEASE_INTENT in names:
            try:
                _resume_experimental_guard_release(handle)
            except ValueError:
                _cancel_experimental_guard_release(handle)
            else:
                _stage_experimental_guard_finalize(handle)
        elif registry.MIME_GUARD_RELEASE_PLAN in names:
            try:
                _resume_experimental_guard_release_plan(handle)
                _stage_experimental_guard_release_intent(handle)
            except ValueError:
                _cancel_experimental_guard_release_draft(handle)
        elif registry.MIME_GUARD_REMOVE_INTENT in names:
            _resume_experimental_guarded_removal(handle)
            if registry.MIME_GUARD_PLAN in handle.mime_names():
                _stage_experimental_guard_release_plan(handle)
            else:
                _stage_experimental_explicit_finalize(handle)
        elif registry.MIME_GUARD_DEFAULT_DRAFT in names:
            if registry.MIME_GUARD_DEFAULT_REPLACE not in names:
                _resume_guarded_default_merge(handle)
            _resume_guarded_default_merge(handle, undo=True)
            _stage_experimental_guarded_removal(handle)
        else:
            _stage_experimental_guarded_removal(handle)
    raise MimeRecoveryError('保護付き候補撤去の実験が未完了です')


def _stage_guarded_candidate_rearm(handle):
    """Record a compact candidate state after a verified default restoration."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}
            or handle.mime_names() & {registry.MIME_GUARD_REARM_PLAN, registry.MIME_GUARD_REARM_STAGED}):
        raise MimeRecoveryError('保護付き候補の再利用を開始できません')
    if _observe_guarded_default_undo_replace(handle, allow_after_unrelated=True) != 'after-replace':
        raise MimeRecoveryError('保護付き既定解除が未完了です')
    names = handle.mime_names()
    anchors = names & registry.MIME_GUARD_ANCHORS
    if len(anchors) > 1 or not registry.MIME_GUARD_DEFAULT_MERGED_RECORDS <= names:
        raise MimeRecoveryError('保護付き候補の再利用元が不正です')
    new_anchor = (registry.MIME_GUARD_ANCHOR_B if registry.MIME_GUARD_ANCHOR_A in anchors
                  else registry.MIME_GUARD_ANCHOR_A)
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    undo = json.loads(records[registry.MIME_GUARD_DEFAULT_UNDO_STAGED][0])
    base = names - registry.MIME_GUARD_DEFAULT_MERGED_RECORDS - anchors
    anchor = {'schema': 1, 'kind': 'guarded-candidate-anchor',
              'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
              'base_records': {name: {'sha256': hashlib.sha256(records[name][0]).hexdigest(),
                                      'identity': records[name][1]} for name in base},
              'target_identity': undo['temporary_identity']}
    if anchors:
        prior = json.loads(records[next(iter(anchors))][0])
        if prior.get('schema') in (2, 3):
            anchor['schema'] = prior['schema']
            anchor['origin_identity'] = prior['origin_identity']
            if prior['schema'] == 3:
                anchor['previous_source'] = prior['previous_source']
    plan = {'schema': 1, 'kind': 'guarded-candidate-rearm', 'authorizes_cleanup': False,
            'new_anchor': new_anchor, 'anchor': anchor,
            'order': sorted(registry.MIME_GUARD_DEFAULT_MERGED_RECORDS | anchors),
            'committed': anchor['committed'],
            'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                        for name, item in records.items()}}
    if (_observe_guarded_default_undo_replace(handle, allow_after_unrelated=True) != 'after-replace'
            or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の再利用前に状態が変更されました')
    handle.create(registry.MIME_GUARD_REARM_PLAN, _json(plan))
    return _resume_guarded_candidate_rearm(handle)


def _resume_guarded_candidate_rearm(handle):
    """Publish the new anchor, then remove only the authenticated old cycle."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護付き候補の再利用は利用できません')
    plan_name, staged_name = registry.MIME_GUARD_REARM_PLAN, registry.MIME_GUARD_REARM_STAGED
    names = handle.mime_names()
    if staged_name in names:
        staged_raw, staged = _load_json(handle, staged_name)
        if (not isinstance(staged, dict) or set(staged) != {'schema', 'kind', 'plan', 'plan_identity', 'anchor_identity'}
                or type(staged['schema']) is not int or staged['schema'] != 1
                or staged['kind'] != 'guarded-candidate-rearm-staged' or staged_raw[0] != _json(staged)
                or not isinstance(staged['plan'], dict)):
            raise MimeRecoveryError('保護付き候補の再利用実体記録が不正です')
        plan = staged['plan']
        plan_identity = staged['plan_identity']
    else:
        plan_raw, plan = _load_json(handle, plan_name)
        if not isinstance(plan, dict) or plan_raw[0] != _json(plan):
            raise MimeRecoveryError('保護付き候補の再利用予定が不正です')
        plan_identity = plan_raw[1]
    fields = {'schema', 'kind', 'authorizes_cleanup', 'new_anchor', 'anchor', 'order', 'committed', 'records'}
    if (set(plan) != fields or type(plan['schema']) is not int or plan['schema'] != 1
            or plan['kind'] != 'guarded-candidate-rearm' or plan['authorizes_cleanup'] is not False
            or plan['new_anchor'] not in registry.MIME_GUARD_ANCHORS or not isinstance(plan['anchor'], dict)
            or not isinstance(plan['records'], dict) or not isinstance(plan['order'], list)
            or any(not isinstance(name, str) for name in plan['order'])
            or plan['order'] != sorted(plan['order']) or len(set(plan['order'])) != len(plan['order'])
            or set(plan['order']) != (registry.MIME_GUARD_DEFAULT_MERGED_RECORDS |
                                     (set(plan['records']) & registry.MIME_GUARD_ANCHORS))
            or len(set(plan['records']) & registry.MIME_GUARD_ANCHORS) > 1
            or plan['new_anchor'] in plan['records'] or not set(plan['order']) <= set(plan['records'])
            or plan['committed'] != plan['anchor'].get('committed')
            or plan['anchor'].get('base_records') != {name: value for name, value in plan['records'].items()
                                                      if name not in set(plan['order'])}):
        raise MimeRecoveryError('保護付き候補の再利用予定の内容が不正です')
    new_anchor, order = plan['new_anchor'], plan['order']
    class OriginalView:
        def __getattr__(self, item):
            return getattr(handle, item)
        def mime_names(self):
            return handle.mime_names() - {plan_name, staged_name, new_anchor}
    def check_original():
        current_names = handle.mime_names()
        if (current_names - {plan_name, staged_name, new_anchor} != set(plan['records'])
                or handle.read(plan_name) != (_json(plan), plan_identity)
                or _observe_guarded_default_undo_replace(OriginalView(), allow_after_unrelated=True) != 'after-replace'):
            raise MimeRecoveryError('保護付き候補の再利用元が変更されました')
        for name, expected in plan['records'].items():
            item = handle.read(name)
            if expected != {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}:
                raise MimeRecoveryError('保護付き候補の再利用元記録が変更されました')
        undo = json.loads(handle.read(registry.MIME_GUARD_DEFAULT_UNDO_STAGED)[0])
        if (not isinstance(undo, dict) or plan['anchor'].get('target_identity') != undo.get('temporary_identity')):
            raise MimeRecoveryError('保護付き候補の再利用実体が解除記録と一致しません')
    if staged_name not in names:
        if new_anchor in names:
            raise MimeRecoveryError('記録前の再利用実体があるため保全停止します')
        check_original()
        handle.create(new_anchor, _json(plan['anchor']))
        anchor_raw = handle.read(new_anchor)
        if anchor_raw[0] != _json(plan['anchor']):
            raise MimeRecoveryError('保護付き候補の再利用実体が変更されました')
        check_original()
        staged = {'schema': 1, 'kind': 'guarded-candidate-rearm-staged', 'plan': plan,
                  'plan_identity': plan_identity, 'anchor_identity': anchor_raw[1]}
        handle.create(staged_name, _json(staged))
        staged_raw = handle.read(staged_name)
    def verify():
        current_names = handle.mime_names()
        if (handle.names() != {registry.COMMITTED} or handle.read(staged_name) != staged_raw
                or handle.read(new_anchor) != (_json(plan['anchor']), staged['anchor_identity'])):
            raise MimeRecoveryError('保護付き候補の再利用記録が変更されました')
        remaining = current_names & set(order)
        if remaining not in [set(order[index:]) for index in range(len(order) + 1)]:
            raise MimeRecoveryError('保護付き候補の再利用後処理順序が不正です')
        base = set(plan['records']) - set(order)
        expected_names = base | remaining | {new_anchor, staged_name}
        if plan_name in current_names:
            if handle.read(plan_name) != (_json(plan), plan_identity):
                raise MimeRecoveryError('保護付き候補の再利用予定が変更されました')
            expected_names.add(plan_name)
        elif remaining:
            raise MimeRecoveryError('保護付き候補の再利用予定が不足しています')
        if current_names != expected_names:
            raise MimeRecoveryError('保護付き候補の再利用記録集合が不正です')
        for name in base | remaining:
            item = handle.read(name)
            if plan['records'][name] != {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}:
                raise MimeRecoveryError('保護付き候補の再利用対象が変更されました')
        _validate_guarded_candidate_anchor(handle, new_anchor)
        if handle.mime_names() != current_names or handle.read(staged_name) != staged_raw:
            raise MimeRecoveryError('保護付き候補の再利用確認中に状態が変更されました')
        return remaining, plan_name in current_names
    for name in order:
        remaining, _ = verify()
        if name in remaining:
            os.unlink(name, dir_fd=handle.registry)
            os.fsync(handle.registry)
    remaining, has_plan = verify()
    if remaining:
        raise MimeRecoveryError('保護付き候補の再利用後処理が未完了です')
    if has_plan:
        os.unlink(plan_name, dir_fd=handle.registry)
        os.fsync(handle.registry)
    if verify() != (set(), False):
        raise MimeRecoveryError('保護付き候補の再利用を確定できません')
    os.unlink(staged_name, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()
    return 'rearmed'


def _cancel_experimental_guard_intent(handle):
    """Cancel only an unchanged intent with no staged object."""
    if handle.mime_names() & {registry.MIME_GUARD_STAGED, registry.MIME_GUARD_PUBLISH,
                              registry.MIME_GUARD_STAGE_CANCEL}:
        raise MimeRecoveryError('保護設定の一時実体または公開記録があるため取消せません')
    if _observe_experimental_guard_application(handle) != 'intent':
        raise MimeRecoveryError('保護設定の適用予定を取消せません')
    intent = handle.read(registry.MIME_GUARD_INTENT)
    if _observe_experimental_guard_application(handle) != 'intent' or handle.read(registry.MIME_GUARD_INTENT) != intent:
        raise MimeRecoveryError('保護設定の適用予定が変更されました')
    os.unlink(registry.MIME_GUARD_INTENT, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _cancel_experimental_guard_temporary(handle):
    """Journal removal of a bound guard temporary before publication."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or registry.MIME_GUARD_PUBLISH in handle.mime_names()):
        raise MimeRecoveryError('保護設定の一時実体は取消せません')
    marker_name = registry.MIME_GUARD_STAGE_CANCEL
    staged_name = registry.MIME_GUARD_STAGED
    class SourceView:
        def __init__(self, hidden):
            self.hidden = hidden
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - self.hidden
    if marker_name not in handle.mime_names():
        if _observe_experimental_guard_application(handle) != 'staged':
            raise MimeRecoveryError('保護設定の一時実体を確認できません')
        staged, staged_value = _load_json(handle, staged_name)
        intent = handle.read(registry.MIME_GUARD_INTENT)
        marker = {'schema': 1, 'kind': 'guard-stage-cancel',
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'staged': staged_value, 'staged_identity': staged[1]}
        if (_observe_experimental_guard_application(handle) != 'staged'
                or handle.read(staged_name) != staged or handle.read(registry.MIME_GUARD_INTENT) != intent):
            raise MimeRecoveryError('保護設定の取消し前に記録が変更されました')
        handle.create(marker_name, _json(marker))
    raw, marker = _load_json(handle, marker_name)
    if (not isinstance(marker, dict) or set(marker) != {'schema', 'kind', 'intent_sha256',
                                                        'intent_identity', 'staged', 'staged_identity'}
            or type(marker['schema']) is not int or marker['schema'] != 1
            or marker['kind'] != 'guard-stage-cancel' or raw[0] != _json(marker)
            or not isinstance(marker['staged'], dict)):
        raise MimeRecoveryError('保護設定の一時実体の取消し記録が不正です')
    intent, intent_value = _load_json(handle, registry.MIME_GUARD_INTENT)
    if (not isinstance(intent_value, dict) or marker['intent_sha256'] != hashlib.sha256(intent[0]).hexdigest()
            or marker['intent_identity'] != intent[1]
            or marker['staged'].get('intent_sha256') != marker['intent_sha256']
            or marker['staged'].get('intent_identity') != intent[1]):
        raise MimeRecoveryError('保護設定の取消し元が一致しません')
    _, draft = _load_json(handle, registry.MIME_GUARD_PLAN)
    config = _open_target(draft['observation']['target_directory'])
    try:
        def verify():
            names = handle.mime_names()
            if handle.read(marker_name) != raw or handle.read(registry.MIME_GUARD_INTENT) != intent:
                raise MimeRecoveryError('保護設定の取消し記録が変更されました')
            _check_parent(config, draft['observation'])
            installation_paths.verify_xdg_directory_path(draft['observation']['target_directory'], config)
            temporary = intent_value.get('temporary')
            if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', temporary):
                raise MimeRecoveryError('保護設定の一時名が不正です')
            present = _read(config, temporary) is not None
            has_staged = staged_name in names
            if has_staged:
                staged = handle.read(staged_name)
                if staged != (_json(marker['staged']), marker['staged_identity']):
                    raise MimeRecoveryError('保護設定の一時実体の記録が変更されました')
            if present:
                if not has_staged or _observe_experimental_guard_application(SourceView({marker_name})) != 'staged':
                    raise MimeRecoveryError('保護設定の一時実体を確認できません')
            elif _observe_experimental_guard_application(SourceView({marker_name, staged_name})) != 'intent':
                raise MimeRecoveryError('保護設定の適用予定が変更されました')
            if handle.mime_names() != names or handle.read(marker_name) != raw:
                raise MimeRecoveryError('保護設定の取消し確認中に記録が変更されました')
            return present, has_staged
        present, _ = verify()
        if present:
            os.unlink(intent_value['temporary'], dir_fd=config)
            os.fsync(config)
        present, has_staged = verify()
        if present:
            raise MimeRecoveryError('保護設定の一時実体が残っています')
        if has_staged:
            os.unlink(staged_name, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify() != (False, False):
            raise MimeRecoveryError('保護設定の一時実体の取消しが未完了です')
        os.unlink(marker_name, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
    finally:
        os.close(config)


def _cancel_experimental_guard_draft(handle):
    """Cancel a non-authorizing draft without changing any MIME setting."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED}):
        raise MimeRecoveryError('保護設定の実験案の取消しは利用できません')
    order = (registry.MIME_GUARD_PLAN, registry.MIME_GUARD_BEFORE, registry.MIME_GUARD_PLANNED)
    marker_name = registry.MIME_GUARD_CANCEL
    names = handle.mime_names()
    if marker_name not in names:
        if names not in [set(order[:i]) for i in range(1, len(order) + 1)]:
            raise MimeRecoveryError('保護設定の実験案の記録順序が一致しません')
        records = {name: handle.read(name) for name in names}
        committed = handle.read(registry.COMMITTED)
        try:
            plan = json.loads(records[registry.MIME_GUARD_PLAN][0],
                              object_pairs_hook=registry.foundation._unique_pairs)
            fields = {'schema', 'kind', 'authorizes_write', 'committed_sha256', 'committed_identity',
                      'observation', 'before_sha256', 'planned_sha256'}
            if (not isinstance(plan, dict) or set(plan) != fields or type(plan['schema']) is not int
                    or plan['schema'] != 1 or plan['kind'] != 'default-guard-draft'
                    or plan['authorizes_write'] is not False or records[registry.MIME_GUARD_PLAN][0] != _json(plan)
                    or plan['committed_sha256'] != hashlib.sha256(committed[0]).hexdigest()
                    or plan['committed_identity'] != committed[1] or not isinstance(plan['observation'], dict)
                    or any(not isinstance(plan[key], str) or not re.fullmatch('[0-9a-f]{64}', plan[key])
                           for key in ('before_sha256', 'planned_sha256'))):
                raise MimeRecoveryError('保護設定の実験案の記録が不正です')
            observed = plan['observation']
            observed_fields = {'environment', 'target_directory', 'parent_identity', 'file_identity',
                               'config_absent', 'config_sha256', 'effective_id', 'desktop_directory',
                               'desktop_parent_identity'}
            if (set(observed) != observed_fields or type(observed.get('config_absent')) is not bool
                    or observed['environment'] != _environment()
                    or observed['target_directory'] != _target_directory()):
                raise MimeRecoveryError('保護設定の変更前の記録が不正です')
            config = _open_target(observed['target_directory'])
            apps = None
            try:
                apps = installation_paths.open_xdg_directory(observed['desktop_directory'])
                installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
                installation_paths.verify_xdg_directory_path(observed['desktop_directory'], apps)
                if ([os.fstat(config).st_dev, os.fstat(config).st_ino] != observed['parent_identity']
                        or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observed['desktop_parent_identity']):
                    raise MimeRecoveryError('保護設定の親が変更されました')
                if registry.MIME_GUARD_BEFORE not in records:
                    if observed['config_absent']:
                        snapshot = ABSENT
                        original = None
                    else:
                        snapshot = _read(config)
                        if snapshot is None or _file_identity(config) != observed['file_identity']:
                            raise MimeRecoveryError('変更前の設定を確認できません')
                        original = snapshot
                    if (hashlib.sha256(snapshot).hexdigest() != plan['before_sha256']
                            or (observed['config_absent'] and observed['config_sha256'] is not None)
                            or (not observed['config_absent'] and observed['config_sha256'] != plan['before_sha256'])
                            or hashlib.sha256(plan_default_guard(original, observed['effective_id'])).hexdigest()
                               != plan['planned_sha256']):
                        raise MimeRecoveryError('保護設定の実験案を確認できません')
            finally:
                if apps is not None:
                    os.close(apps)
                os.close(config)
            if registry.MIME_GUARD_BEFORE in records:
                snapshot = records[registry.MIME_GUARD_BEFORE][0]
                original = None if observed['config_absent'] else snapshot
                if (hashlib.sha256(snapshot).hexdigest() != plan['before_sha256']
                        or (observed['config_absent'] and (snapshot != ABSENT or observed.get('config_sha256') is not None))
                        or (not observed['config_absent'] and observed.get('config_sha256') != plan['before_sha256'])):
                    raise MimeRecoveryError('保護設定の変更前の内容が一致しません')
                planned = plan_default_guard(original, observed['effective_id'])
                if hashlib.sha256(planned).hexdigest() != plan['planned_sha256']:
                    raise MimeRecoveryError('保護設定の予定内容が一致しません')
                if (registry.MIME_GUARD_PLANNED in records
                        and records[registry.MIME_GUARD_PLANNED][0] != planned):
                    raise MimeRecoveryError('保護設定の予定記録が一致しません')
        except (KeyError, TypeError, ValueError, MimePlanError) as error:
            raise MimeRecoveryError(f'保護設定の実験案を取消せません: {error}') from error
        marker = {'schema': 1, 'kind': 'default-guard-cancel',
                  'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in records.items()}}
        if (handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('保護設定の取消し前に記録が変更されました')
        handle.create(marker_name, _json(marker))
    raw, marker = _load_json(handle, marker_name)
    if (not isinstance(marker, dict) or set(marker) != {'schema', 'kind', 'committed', 'records'}
            or type(marker['schema']) is not int or marker['schema'] != 1
            or marker['kind'] != 'default-guard-cancel' or raw[0] != _json(marker)
            or not isinstance(marker['records'], dict)
            or set(marker['records']) not in [set(order[:i]) for i in range(1, len(order) + 1)]):
        raise MimeRecoveryError('保護設定の取消し記録が不正です')
    initial = set(marker['records'])
    def verify():
        current = handle.mime_names()
        remaining = current - {marker_name}
        if (remaining not in [set(order[:i]) for i in range(len(initial) + 1)]
                or handle.names() != {registry.COMMITTED} or handle.read(marker_name) != raw):
            raise MimeRecoveryError('保護設定の取消し順序が一致しません')
        committed = handle.read(registry.COMMITTED)
        if marker['committed'] != {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]}:
            raise MimeRecoveryError('保護設定の取消し元が変更されました')
        records = {name: handle.read(name) for name in remaining}
        if any(marker['records'][name] != {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
               for name, item in records.items()):
            raise MimeRecoveryError('保護設定の取消し対象が変更されました')
        if handle.mime_names() != current or handle.read(marker_name) != raw:
            raise MimeRecoveryError('保護設定の取消し確認中に記録が変更されました')
        return records
    for name in reversed(order):
        records = verify()
        if name not in records:
            continue
        if handle.read(name) != records[name]:
            raise MimeRecoveryError('保護設定の取消し対象が変更されました')
        os.unlink(name, dir_fd=handle.registry)
        os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('保護設定の実験案が残っています')
    os.unlink(marker_name, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _reference(metadata, *, restored=False):
    result = {'schema': 3 if restored else 2, 'target_directory': metadata['target_directory'], 'file_name': 'mimeapps.list',
            'before_sha256': metadata['before_sha256'], 'applied_sha256': metadata['applied_sha256'],
            'metadata_sha256': hashlib.sha256(_json(metadata)).hexdigest()}
    if restored:
        result['phase'] = 'restored'
    return result


def _rebind_applied_identity(prepared, applied, metadata, staged_identity):
    """Build a replacement metadata value; this never authorizes a transition.

    The caller must verify the old committed record, all snapshots, the
    staged file and parent under the lifecycle lock before persisting or using
    this value. A later state transition must bind its digest before rename.
    """
    if not isinstance(prepared, dict) or not isinstance(applied, bytes) or not isinstance(metadata, dict):
        raise MimeRecoveryError('復旧記録の更新情報が不正です')
    old_identity = metadata.get('applied_identity')
    for identity in (old_identity, staged_identity):
        if (not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)):
            raise MimeRecoveryError('復元対象の実体識別が不正です')
    expected = dict(prepared, applied_sha256=hashlib.sha256(applied).hexdigest(),
                    applied_identity=old_identity, planned=True)
    if (metadata != expected or staged_identity[2] != old_identity[2]
            or staged_identity[:2] == old_identity[:2]):
        raise MimeRecoveryError('既存の復旧記録または予定した権限が一致しません')
    return dict(expected, applied_identity=staged_identity)


def _rebound_reference(prepared, applied, metadata, next_metadata):
    """Build a syntactic reference binding the original and rebound records."""
    if not isinstance(next_metadata, dict):
        raise MimeRecoveryError('復元後の補助記録が不正です')
    expected = _rebind_applied_identity(prepared, applied, metadata,
                                        next_metadata.get('applied_identity'))
    if next_metadata != expected:
        raise MimeRecoveryError('復元後の補助記録が一致しません')
    reference = _reference(metadata)
    reference.update(schema=4, phase='rebound',
                     next_metadata_sha256=hashlib.sha256(_json(next_metadata)).hexdigest())
    return reference


def _stage_rebound_metadata(handle):
    """Persist a verified provisional identity; does not perform restoration.

    This isolated building block intentionally leaves its record in a
    fail-closed state. It cannot authorize a rename or remove its evidence.
    """
    staged_name = '.dpane-mime-rebound'
    if handle.names() != {registry.COMMITTED} or handle.mime_names() != registry.MIME_RECORDS:
        raise MimeRecoveryError('基礎のMIME復旧記録が未完了です')
    committed, record = _record(handle)
    prepare, snapshot, prepared = _prepared(handle)
    old_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    try:
        reference = _reference(metadata)
    except (TypeError, KeyError) as error:
        raise MimeRecoveryError('基礎のMIME復旧記録が不正です') from error
    if (record['operation'] != 'mime-change' or record['mime_recovery'] != reference
            or old_raw[0] != _json(metadata)):
        raise MimeRecoveryError('基礎のMIME復旧参照が一致しません')
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if any(name.startswith('.dpane-mime-') for name in os.listdir(config)):
            raise MimeRecoveryError('不明なMIME一時ファイルがあります')
        old_identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
        if (not isinstance(old_identity, list) or len(old_identity) != 3
                or any(type(part) is not int or part < 0 for part in old_identity)
                or old_identity[2] > 0o777 or old_identity[2] & 0o002):
            raise MimeRecoveryError('基礎のMIME復旧記録が不正です')
        if metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                            applied_identity=old_identity, planned=True):
            raise MimeRecoveryError('基礎のMIME復旧記録が一致しません')
        fd = os.open(staged_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        try:
            os.fchmod(fd, old_identity[2])
            remaining = memoryview(applied[0])
            while remaining:
                count = os.write(fd, remaining)
                if count <= 0:
                    raise OSError('復元用一時ファイルを完全に書き込めません')
                remaining = remaining[count:]
            os.fsync(fd)
            held = os.fstat(fd)
            identity = [held.st_dev, held.st_ino, stat.S_IMODE(held.st_mode)]
        finally:
            os.close(fd)
        os.fsync(config)
        content = _read(config, staged_name)
        if content != applied[0]:
            raise MimeRecoveryError('一時ファイルと保存済み設定が一致しません')
        updated = _rebind_applied_identity(prepared, applied[0], metadata, identity)
        current = os.stat(staged_name, dir_fd=config, follow_symlinks=False)
        if (handle.read(registry.COMMITTED) != committed
                or handle.names() != {registry.COMMITTED}
                or handle.mime_names() != registry.MIME_RECORDS
                or handle.read(registry.MIME_PREPARE) != prepare
                or handle.read(registry.MIME_BEFORE) != snapshot
                or handle.read(registry.MIME_METADATA) != old_raw
                or handle.read(registry.MIME_APPLIED) != applied
                or _read(config, staged_name) != content
                or [current.st_dev, current.st_ino, stat.S_IMODE(current.st_mode)] != identity):
            raise MimeRecoveryError('記録または一時ファイルが検査中に変更されました')
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        handle.create(registry.MIME_NEXT_METADATA, _json(updated))
        return handle.read(registry.MIME_NEXT_METADATA)
    finally:
        os.close(config)


def _begin_nested_default(handle, planned):
    """Stage a default-change proposal over a verified active base journal."""
    if not isinstance(planned, bytes) or len(planned) > MAX_BYTES:
        raise MimeRecoveryError('既定変更の予定が不正です')
    names = handle.mime_names()
    candidate_names = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if handle.names() != {registry.COMMITTED} or names not in (registry.MIME_RECORDS, candidate_names):
        raise MimeRecoveryError('基礎のMIME復旧記録が未完了です')
    committed, record = _record(handle)
    prepare, before, prepared = _prepared(handle)
    candidate = prepared['schema'] == 3
    if candidate != (names == candidate_names):
        raise MimeRecoveryError('候補の復旧参照が一致しません')
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)
            or metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)
            or record['operation'] not in ('mime-change', 'update', 'prune')
            or record['mime_recovery'] != _reference(metadata)):
        raise MimeRecoveryError('基礎のMIME復旧記録が一致しません')
    base_before = None if prepared['before_absent'] else before[0]
    _verify_candidate_association_planned(base_before, applied[0])
    if candidate:
        from candidate_desktop import _validate_candidate
        _validate_candidate(handle, after_config=applied[0], after_identity=identity,
                            metadata_ready=True, active=True)
    try:
        if plan_default_change(applied[0], DESKTOP_ID) != planned or planned == applied[0]:
            raise MimeRecoveryError('既定変更の予定が一致しません')
    except MimePlanError as error:
        raise MimeRecoveryError(f'既定変更の予定が不正です: {error}') from error
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    try:
        _reject_temporaries(config)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        def verify_base(expected_names):
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if (handle.names() != {registry.COMMITTED} or handle.mime_names() != expected_names
                    or handle.read(registry.COMMITTED) != committed
                    or handle.read(registry.MIME_PREPARE) != prepare
                    or handle.read(registry.MIME_BEFORE) != before
                    or handle.read(registry.MIME_METADATA) != metadata_raw
                    or handle.read(registry.MIME_APPLIED) != applied
                    or _read(config) != applied[0] or _file_identity(config) != identity):
                raise MimeRecoveryError('基礎の設定または復旧記録が変更されました')
        verify_base(names)
        nested = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                  'metadata_sha256': hashlib.sha256(metadata_raw[0]).hexdigest(),
                  'before_identity': identity, 'planned_sha256': hashlib.sha256(planned).hexdigest()}
        handle.create(registry.MIME_DEFAULT_APPLIED, planned)
        nested_applied = handle.read(registry.MIME_DEFAULT_APPLIED)
        if nested_applied[0] != planned:
            raise MimeRecoveryError('既定変更の予定が変更されました')
        verify_base(names | {registry.MIME_DEFAULT_APPLIED})
        handle.create(registry.MIME_DEFAULT_PREPARE, _json(nested))
        verify_base(names | {registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE})
        if (handle.read(registry.MIME_DEFAULT_APPLIED) != nested_applied
                or handle.read(registry.MIME_DEFAULT_PREPARE)[0] != _json(nested)):
            raise MimeRecoveryError('既定変更の準備記録が変更されました')
    finally:
        os.close(config)


def _load_nested_default(handle, *, applied_identity=None):
    """Validate every immutable input of a prepared nested default change."""
    expected_names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE}
    if applied_identity is not None:
        expected_names |= {registry.MIME_DEFAULT_METADATA}
    candidate_names = expected_names | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    names = handle.mime_names()
    if handle.names() != {registry.COMMITTED} or names not in (expected_names, candidate_names):
        raise MimeRecoveryError('既定変更の準備記録が未完了です')
    committed, record = _record(handle)
    prepare, before, prepared = _prepared(handle)
    candidate = prepared['schema'] == 3
    if candidate != (names == candidate_names):
        raise MimeRecoveryError('候補の復旧参照が一致しません')
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    nested_prepare, nested = _load_json(handle, registry.MIME_DEFAULT_PREPARE)
    planned = handle.read(registry.MIME_DEFAULT_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)
            or metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)
            or record['operation'] not in ('mime-change', 'update', 'prune')
            or record['mime_recovery'] != _reference(metadata)):
        raise MimeRecoveryError('基礎のMIME復旧記録が一致しません')
    expected = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                'metadata_sha256': hashlib.sha256(metadata_raw[0]).hexdigest(),
                'before_identity': identity, 'planned_sha256': hashlib.sha256(planned[0]).hexdigest()}
    if (not isinstance(nested, dict) or type(nested.get('schema')) is not int
            or nested != expected or nested_prepare[0] != _json(expected)):
        raise MimeRecoveryError('既定変更の準備記録が一致しません')
    base_before = None if prepared['before_absent'] else before[0]
    _verify_candidate_association_planned(base_before, applied[0])
    if candidate:
        from candidate_desktop import _validate_candidate
        extra = {registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE}
        if applied_identity is not None:
            extra.add(registry.MIME_DEFAULT_METADATA)
        _validate_candidate(handle, after_config=planned[0] if applied_identity is not None else applied[0],
                            after_identity=applied_identity if applied_identity is not None else identity,
                            metadata_ready=True, active=True, new_default=applied_identity is not None,
                            extra_names=extra)
    try:
        if plan_default_change(applied[0], DESKTOP_ID) != planned[0] or planned[0] == applied[0]:
            raise MimeRecoveryError('既定変更の予定が一致しません')
    except MimePlanError as error:
        raise MimeRecoveryError(f'既定変更の予定が不正です: {error}') from error
    return committed, record, prepare, before, prepared, metadata_raw, applied, nested_prepare, planned, identity


def _apply_nested_default(handle):
    """Apply and durably record a previously prepared default change."""
    initial = _load_nested_default(handle)
    (committed, old, _prepare, _before, prepared, metadata_raw, applied,
     nested_prepare, planned, identity) = initial
    candidate = prepared['schema'] == 3
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    temporary = '.dpane-mime-default'
    try:
        _reject_temporaries(config)
        def verify_base():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if (_load_nested_default(handle) != initial or _read(config) != applied[0]
                    or _file_identity(config) != identity):
                raise MimeRecoveryError('既定変更前の設定または記録が変更されました')
        verify_base()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        try:
            os.fchmod(fd, identity[2])
            view = memoryview(planned[0])
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('既定変更の一時ファイルを完全に書き込めません')
                view = view[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            staged_identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        finally:
            os.close(fd)
        os.fsync(config)
        verify_base()
        current = os.stat(temporary, dir_fd=config, follow_symlinks=False)
        if ([current.st_dev, current.st_ino, stat.S_IMODE(current.st_mode)] != staged_identity
                or _read(config, temporary) != planned[0]):
            raise MimeRecoveryError('既定変更の一時ファイルが変更されました')
        os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
        if _read(config) != planned[0] or _file_identity(config) != staged_identity:
            raise MimeRecoveryError('既定変更後の設定が予定と一致しません')
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if candidate:
            from candidate_desktop import _validate_candidate
            _validate_candidate(handle, after_config=planned[0], after_identity=staged_identity,
                metadata_ready=True, active=True, new_default=True,
                extra_names={registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE})
        default_meta = {'schema': 1, 'prepare_sha256': hashlib.sha256(nested_prepare[0]).hexdigest(),
                        'applied_sha256': hashlib.sha256(planned[0]).hexdigest(),
                        'applied_identity': staged_identity}
        handle.create(registry.MIME_DEFAULT_METADATA, _json(default_meta))
        nested_metadata = handle.read(registry.MIME_DEFAULT_METADATA)
        if candidate:
            _validate_candidate(handle, after_config=planned[0], after_identity=staged_identity,
                metadata_ready=True, active=True, new_default=True,
                extra_names={registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE,
                             registry.MIME_DEFAULT_METADATA})
        _commit_nested_default(handle, initial, config, staged_identity, nested_metadata)
    finally:
        os.close(config)



def _commit_nested_default(handle, initial, config, staged_identity, nested_metadata):
    """Commit a validated applied default without replacing the saved original."""
    (committed, old, _prepare, _before, prepared, metadata_raw, applied,
     nested_prepare, planned, _identity) = initial
    candidate = prepared['schema'] == 3
    default_meta = {'schema': 1, 'prepare_sha256': hashlib.sha256(nested_prepare[0]).hexdigest(),
                    'applied_sha256': hashlib.sha256(planned[0]).hexdigest(),
                    'applied_identity': staged_identity}
    if (nested_metadata[0] != _json(default_meta) or _read(config) != planned[0]
            or _file_identity(config) != staged_identity):
        raise MimeRecoveryError('既定変更後の設定または記録が一致しません')
    _check_environment(prepared)
    _check_parent(config, prepared)
    installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
    reference = _reference(json.loads(metadata_raw[0]))
    reference.update(schema=5, phase='default',
                     default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
                     default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
                     default_metadata_sha256=hashlib.sha256(nested_metadata[0]).hexdigest())
    value = dict(old, operation='mime-change', mime_recovery=reference, prune=None, uninstall=None,
                 previous={'sha256': installation_operation.previous_digest(committed[0])})
    layout = installation_paths.release_layout()
    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    pending_bytes = _json(value)
    handle.create(registry.PENDING, pending_bytes)
    expected_names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_APPLIED,
                                              registry.MIME_DEFAULT_PREPARE,
                                              registry.MIME_DEFAULT_METADATA}
    if candidate:
        expected_names |= {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if (handle.names() != {registry.COMMITTED, registry.PENDING}
            or handle.mime_names() != expected_names
            or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.MIME_PREPARE) != initial[2]
            or handle.read(registry.MIME_BEFORE) != initial[3]
            or handle.read(registry.MIME_METADATA) != metadata_raw
            or handle.read(registry.MIME_APPLIED) != applied
            or handle.read(registry.MIME_DEFAULT_PREPARE) != nested_prepare
            or handle.read(registry.MIME_DEFAULT_APPLIED) != planned
            or handle.read(registry.MIME_DEFAULT_METADATA) != nested_metadata
            or nested_metadata[0] != _json(default_meta)
            or _read(config) != planned[0] or _file_identity(config) != staged_identity):
        raise MimeRecoveryError('既定変更の確定前に設定または記録が変わりました')
    _check_environment(prepared)
    _check_parent(config, prepared)
    installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
    pending = handle.read(registry.PENDING)
    if pending[0] != pending_bytes:
        raise MimeRecoveryError('既定変更の操作記録が変更されました')
    handle.commit_staged(pending, committed)


def _resume_applied_nested_default(handle):
    """Commit an applied default only with its saved identity and full journal."""
    nested_metadata, metadata = _load_json(handle, registry.MIME_DEFAULT_METADATA)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (not isinstance(identity, list) or len(identity) != 3
            or any(type(part) is not int or part < 0 for part in identity)):
        raise MimeRecoveryError('既定変更後の実体記録が不正です')
    initial = _load_nested_default(handle, applied_identity=identity)
    prepared = initial[4]
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    try:
        _reject_temporaries(config)
        _commit_nested_default(handle, initial, config, identity, nested_metadata)
    finally:
        os.close(config)

def _load_committed_nested_default(handle, *, allow_next=False, allow_source=False, candidate_config=None):
    """Validate a completed B2 journal without consulting installed payloads."""
    expected_names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_APPLIED,
        registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_METADATA}
    if allow_next:
        expected_names |= {registry.MIME_NEXT_METADATA}
    if allow_source:
        expected_names |= {registry.MIME_DEFAULT_SOURCE}
    if {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA} <= handle.mime_names():
        expected_names |= {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if handle.names() != {registry.COMMITTED} or handle.mime_names() != expected_names:
        raise MimeRecoveryError('確定した既定変更の記録が揃っていません')
    committed, record = _record(handle)
    prepare, before, prepared = _prepared(handle)
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    nested_prepare, nested = _load_json(handle, registry.MIME_DEFAULT_PREPARE)
    planned = handle.read(registry.MIME_DEFAULT_APPLIED)
    default_raw, default = _load_json(handle, registry.MIME_DEFAULT_METADATA)
    if record['operation'] not in ('mime-change', 'update', 'prune') or not isinstance(record.get('previous'), dict):
        raise MimeRecoveryError('確定記録が既定変更を参照していません')
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    default_identity = default.get('applied_identity') if isinstance(default, dict) else None
    for item in (identity, default_identity):
        if (not isinstance(item, list) or len(item) != 3
                or any(type(part) is not int or part < 0 for part in item)):
            raise MimeRecoveryError('MIME設定の実体識別が不正です')
    if (metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)):
        raise MimeRecoveryError('基礎のMIME復旧記録が一致しません')
    base_hash = nested.get('committed_sha256') if isinstance(nested, dict) else None
    try:
        installation_operation._sha256(base_hash, '既定変更前の確定記録')
    except installation_operation.OperationRecordError as error:
        raise MimeRecoveryError('既定変更前の記録識別が不正です') from error
    if record['operation'] == 'mime-change' and record['previous']['sha256'] != base_hash:
        raise MimeRecoveryError('既定変更前の記録が一致しません')
    expected_nested = {'schema': 1, 'committed_sha256': base_hash,
                       'metadata_sha256': hashlib.sha256(metadata_raw[0]).hexdigest(),
                       'before_identity': identity, 'planned_sha256': hashlib.sha256(planned[0]).hexdigest()}
    if (not isinstance(nested, dict) or type(nested.get('schema')) is not int
            or nested != expected_nested or nested_prepare[0] != _json(expected_nested)):
        raise MimeRecoveryError('既定変更の準備記録が一致しません')
    expected_default = {'schema': 1, 'prepare_sha256': hashlib.sha256(nested_prepare[0]).hexdigest(),
                        'applied_sha256': hashlib.sha256(planned[0]).hexdigest(),
                        'applied_identity': default_identity}
    if (not isinstance(default, dict) or type(default.get('schema')) is not int
            or default != expected_default or default_raw[0] != _json(expected_default)):
        raise MimeRecoveryError('既定変更の確定情報が一致しません')
    reference = _reference(metadata)
    reference.update(schema=5, phase='default',
                     default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
                     default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
                     default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
    if record['operation'] not in ('mime-change', 'update', 'prune') or record['mime_recovery'] != reference:
        raise MimeRecoveryError('既定変更と確定記録が一致しません')
    base_before = None if prepared['before_absent'] else before[0]
    _verify_candidate_association_planned(base_before, applied[0])
    try:
        if plan_default_change(applied[0], DESKTOP_ID) != planned[0] or planned[0] == applied[0]:
            raise MimeRecoveryError('既定変更の予定が一致しません')
    except MimePlanError as error:
        raise MimeRecoveryError(f'既定変更の予定が不正です: {error}') from error
    if prepared['schema'] == 3:
        import candidate_desktop
        extras = {registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                  registry.MIME_DEFAULT_METADATA}
        if allow_next:
            extras.add(registry.MIME_NEXT_METADATA)
        if allow_source:
            extras.add(registry.MIME_DEFAULT_SOURCE)
        candidate_desktop._validate_candidate(handle, after_config=planned[0] if candidate_config is None else candidate_config,
            after_identity=default_identity, metadata_ready=True, active=True,
            extra_names=extras, new_default=True, verify_gio=False, independent=True)
    elif {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA} & expected_names:
        raise MimeRecoveryError('候補とMIME復旧記録が対応していません')
    return (committed, record, prepare, before, prepared, metadata_raw, applied,
            nested_prepare, planned, default_raw, metadata, default_identity)


def _avoid_reused_rebound_inode(config, temporary, fd, old_identity, verify_default):
    """Replace our new empty file while pinning a reused old inode."""
    first = os.fstat(fd)
    if [first.st_dev, first.st_ino] != old_identity[:2]:
        return fd
    verify_default()
    named = os.stat(temporary, dir_fd=config, follow_symlinks=False)
    if ((named.st_dev, named.st_ino) != (first.st_dev, first.st_ino)
            or not stat.S_ISREG(named.st_mode) or named.st_uid != os.getuid()
            or named.st_nlink != 1):
        raise MimeRecoveryError('復元用一時ファイルが変更されました')
    os.unlink(temporary, dir_fd=config)
    os.fsync(config)
    replacement = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                          os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=config)
    os.close(fd)
    return replacement


def _stage_nested_rebound(handle):
    """Stage a verified B1 copy for a completed nested B2, without replacing it."""
    initial = _load_committed_nested_default(handle)
    (_committed, _record_value, _prepare, _before, prepared, _metadata_raw, applied,
     _nested_prepare, planned, _default_raw, metadata, default_identity) = initial
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    temporary = '.dpane-mime-rebound'
    try:
        _reject_temporaries(config)
        def verify_default():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if (_load_committed_nested_default(handle) != initial
                    or _read(config) != planned[0] or _file_identity(config) != default_identity):
                raise MimeRecoveryError('既定変更後の設定または記録が変更されました')
        verify_default()
        old_identity = metadata['applied_identity']
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        try:
            # The old B1 inode may have been legitimately recycled.  Keep
            # that inode open while creating a distinct exclusive temporary.
            fd = _avoid_reused_rebound_inode(config, temporary, fd, old_identity, verify_default)
            os.fchmod(fd, old_identity[2])
            view = memoryview(applied[0])
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError('復元用一時ファイルを完全に書き込めません')
                view = view[written:]
            os.fsync(fd)
            info = os.fstat(fd)
            identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        finally:
            os.close(fd)
        os.fsync(config)
        verify_default()
        current = os.stat(temporary, dir_fd=config, follow_symlinks=False)
        if ([current.st_dev, current.st_ino, stat.S_IMODE(current.st_mode)] != identity
                or _read(config, temporary) != applied[0]):
            raise MimeRecoveryError('復元用一時ファイルが変更されました')
        rebound = _rebind_applied_identity(prepared, applied[0], metadata, identity)
        handle.create(registry.MIME_NEXT_METADATA, _json(rebound))
        if handle.read(registry.MIME_NEXT_METADATA)[0] != _json(rebound):
            raise MimeRecoveryError('復元後の補助記録が変更されました')
    finally:
        os.close(config)


def _restore_nested_default(handle):
    """Restore B1 from a verified staged copy; cleanup remains disabled."""
    has_source = registry.MIME_DEFAULT_SOURCE in handle.mime_names()
    initial = _load_committed_nested_default(handle, allow_next=True, allow_source=has_source)
    (committed, old, prepare, before, prepared, metadata_raw, applied,
     nested_prepare, planned, default_raw, metadata, default_identity) = initial
    source = None
    if old['operation'] in ('update', 'prune'):
        if registry.MIME_DEFAULT_SOURCE not in handle.mime_names():
            handle.create(registry.MIME_DEFAULT_SOURCE, committed[0])
        source = handle.read(registry.MIME_DEFAULT_SOURCE)
        if source[0] != committed[0]:
            raise MimeRecoveryError('既定復元元の確定記録が一致しません')
        initial = _load_committed_nested_default(handle, allow_next=True, allow_source=True)
    elif has_source:
        raise MimeRecoveryError('不要な既定復元元記録があります')
    next_raw, next_metadata = _load_json(handle, registry.MIME_NEXT_METADATA)
    if next_raw[0] != _json(next_metadata):
        raise MimeRecoveryError('復元後の補助記録が不正です')
    reference = _rebound_reference(prepared, applied[0], metadata, next_metadata)
    next_identity = next_metadata['applied_identity']
    candidate_records = None
    if prepared['schema'] == 3:
        import candidate_desktop
        candidate_records = candidate_desktop._validate_candidate(handle,
            after_config=planned[0], after_identity=default_identity, metadata_ready=True,
            active=True, extra_names={registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                                     registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
                                     | ({registry.MIME_DEFAULT_SOURCE} if source else set()),
            new_default=True, verify_gio=False, independent=True)
    def verify_candidate(effective):
        if candidate_records is None:
            return
        prepare_raw, desktop_metadata_raw, observation = candidate_records
        if (handle.read(registry.DESKTOP_PREPARE) != prepare_raw
                or handle.read(registry.DESKTOP_METADATA) != desktop_metadata_raw):
            raise MimeRecoveryError('候補の管理記録が変更されました')
        desktop_meta = json.loads(desktop_metadata_raw[0])
        apps = installation_paths.open_xdg_directory(observation['desktop_directory'])
        try:
            found, digest, _ = installation_launch._file(apps, DESKTOP_ID)
            desktop_plan = json.loads(prepare_raw[0])
            if ([os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observation['desktop_parent_identity']
                    or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != desktop_meta['identity']
                    or digest != desktop_plan['candidate_sha256']
                    or (effective is not None and (
                        candidate_desktop.candidate_default_probe._query_effective() != effective
                        or DESKTOP_ID not in candidate_desktop.candidate_default_probe._query_associated()))):
                raise MimeRecoveryError('候補または実効既定が変更されました')
            installation_paths.verify_xdg_directory_path(observation['desktop_directory'], apps)
        finally:
            os.close(apps)
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    temporary = '.dpane-mime-rebound'
    try:
        def verify_target():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if any(name.startswith('.dpane-mime-') and name != temporary for name in os.listdir(config)):
                raise MimeRecoveryError('不明なMIME一時ファイルがあります')
            current = os.stat(temporary, dir_fd=config, follow_symlinks=False)
            if (_read(config) != planned[0] or _file_identity(config) != default_identity
                    or _read(config, temporary) != applied[0]
                    or [current.st_dev, current.st_ino, stat.S_IMODE(current.st_mode)] != next_identity):
                raise MimeRecoveryError('復元前の設定または一時ファイルが変更されました')
        if _load_committed_nested_default(handle, allow_next=True, allow_source=source is not None) != initial:
            raise MimeRecoveryError('既定変更の記録が変更されました')
        verify_target()
        value = dict(old, operation='mime-change', mime_recovery=reference, prune=None, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        layout = installation_paths.release_layout()
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending_bytes = _json(value)
        handle.create(registry.PENDING, pending_bytes)
        expected_names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_PREPARE,
            registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
        if candidate_records is not None:
            expected_names |= {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
        if source is not None:
            expected_names |= {registry.MIME_DEFAULT_SOURCE}
        if (handle.names() != {registry.COMMITTED, registry.PENDING} or handle.mime_names() != expected_names
                or handle.read(registry.COMMITTED) != committed
                or handle.read(registry.MIME_PREPARE) != prepare
                or handle.read(registry.MIME_BEFORE) != before
                or handle.read(registry.MIME_METADATA) != metadata_raw
                or handle.read(registry.MIME_APPLIED) != applied
                or handle.read(registry.MIME_DEFAULT_PREPARE) != nested_prepare
                or handle.read(registry.MIME_DEFAULT_APPLIED) != planned
                or handle.read(registry.MIME_DEFAULT_METADATA) != default_raw
                or handle.read(registry.MIME_NEXT_METADATA) != next_raw
                or (source is not None and handle.read(registry.MIME_DEFAULT_SOURCE) != source)):
            raise MimeRecoveryError('復元前の操作記録が変更されました')
        verify_target()
        verify_candidate(None)
        pending = handle.read(registry.PENDING)
        if pending[0] != pending_bytes:
            raise MimeRecoveryError('復元の操作記録が変更されました')
        os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
        if _read(config) != applied[0] or _file_identity(config) != next_identity:
            raise MimeRecoveryError('復元後の設定が予定と一致しません')
        if candidate_records is not None:
            verify_candidate(None)
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if (handle.names() != {registry.COMMITTED, registry.PENDING} or handle.mime_names() != expected_names
                or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
                or handle.read(registry.MIME_PREPARE) != prepare or handle.read(registry.MIME_BEFORE) != before
                or handle.read(registry.MIME_METADATA) != metadata_raw or handle.read(registry.MIME_APPLIED) != applied
                or handle.read(registry.MIME_DEFAULT_PREPARE) != nested_prepare
                or handle.read(registry.MIME_DEFAULT_APPLIED) != planned
                or handle.read(registry.MIME_DEFAULT_METADATA) != default_raw
                or handle.read(registry.MIME_NEXT_METADATA) != next_raw
                or (source is not None and handle.read(registry.MIME_DEFAULT_SOURCE) != source)):
            raise MimeRecoveryError('復元後に操作記録が変更されました')
        handle.commit_staged(pending, committed)
    finally:
        os.close(config)


def _load_rebound_state(handle, *, candidate_config=None, candidate_identity=None):
    """Validate the rebound C and retained nested history, without cleanup."""
    names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE,
                                     registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
    source = handle.read(registry.MIME_DEFAULT_SOURCE) if registry.MIME_DEFAULT_SOURCE in handle.mime_names() else None
    if source is not None:
        names |= {registry.MIME_DEFAULT_SOURCE}
    if {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA} <= handle.mime_names():
        names |= {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if handle.names() != {registry.COMMITTED} or handle.mime_names() != names:
        raise MimeRecoveryError('復元後の記録が揃っていません')
    committed, record = _record(handle)
    if (record['operation'] not in ('mime-change', 'update', 'prune')
            or not isinstance(record['mime_recovery'], dict)
            or record['mime_recovery'].get('schema') not in (4, 7)
            or (record['mime_recovery']['schema'] == 4 and record['operation'] != 'mime-change')):
        raise MimeRecoveryError('復元後の確定記録ではありません')
    prepare, before, prepared = _prepared(handle)
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    nested_prepare, nested = _load_json(handle, registry.MIME_DEFAULT_PREPARE)
    planned = handle.read(registry.MIME_DEFAULT_APPLIED)
    default_raw, default = _load_json(handle, registry.MIME_DEFAULT_METADATA)
    next_raw, next_metadata = _load_json(handle, registry.MIME_NEXT_METADATA)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    default_identity = default.get('applied_identity') if isinstance(default, dict) else None
    for item in (identity, default_identity):
        if (not isinstance(item, list) or len(item) != 3
                or any(type(part) is not int or part < 0 for part in item)):
            raise MimeRecoveryError('MIME設定の実体識別が不正です')
    if (metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)):
        raise MimeRecoveryError('基礎のMIME復旧記録が一致しません')
    if not isinstance(nested, dict) or type(nested.get('schema')) is not int:
        raise MimeRecoveryError('既定変更の準備記録が不正です')
    base_digest = nested.get('committed_sha256')
    try:
        installation_operation._sha256(base_digest, '基礎の確定記録')
    except installation_operation.OperationRecordError as error:
        raise MimeRecoveryError('基礎の確定記録の識別が不正です') from error
    expected_nested = {'schema': 1, 'committed_sha256': base_digest,
        'metadata_sha256': hashlib.sha256(metadata_raw[0]).hexdigest(),
        'before_identity': identity, 'planned_sha256': hashlib.sha256(planned[0]).hexdigest()}
    expected_default = {'schema': 1, 'prepare_sha256': hashlib.sha256(nested_prepare[0]).hexdigest(),
        'applied_sha256': hashlib.sha256(planned[0]).hexdigest(), 'applied_identity': default_identity}
    if (nested != expected_nested or nested_prepare[0] != _json(expected_nested)
            or not isinstance(default, dict) or type(default.get('schema')) is not int
            or default != expected_default or default_raw[0] != _json(expected_default)
            or next_raw[0] != _json(next_metadata)):
        raise MimeRecoveryError('既定変更の復旧記録が一致しません')
    rebound_reference = _rebound_reference(prepared, applied[0], metadata, next_metadata)
    if record['mime_recovery']['schema'] == 7:
        if source is None:
            raise MimeRecoveryError('再利用する候補の復元元記録がありません')
        rebound_reference = dict(rebound_reference, schema=7, phase='rebound-bound',
            source_sha256=hashlib.sha256(source[0]).hexdigest(),
            default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
            default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
            default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
    if record['mime_recovery'] != rebound_reference:
        raise MimeRecoveryError('復元後の参照が一致しません')
    previous_ref = _reference(metadata)
    previous_ref.update(schema=5, phase='default',
        default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
        default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
        default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
    if source is not None:
        layout = installation_paths.release_layout()
        previous = installation_operation.parse(source[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        base_ref = _rebound_reference(prepared, applied[0], metadata, next_metadata)
        expected_record = dict(previous, operation='mime-change', mime_recovery=base_ref,
                               prune=None, uninstall=None, previous={'sha256': hashlib.sha256(source[0]).hexdigest()})
        valid_old = previous['operation'] in ('mime-change', 'update', 'prune') and previous['mime_recovery'] == previous_ref
        if record['mime_recovery']['schema'] == 4:
            valid = record == expected_record
        elif record['operation'] == 'mime-change':
            valid = record['previous']['sha256'] == hashlib.sha256(_json(expected_record)).hexdigest()
        else:
            valid = True
        if not valid_old or not valid:
            raise MimeRecoveryError('復元前後の確定記録の来歴が一致しません')
    else:
        previous = dict(record, mime_recovery=previous_ref, previous={'sha256': base_digest})
        if hashlib.sha256(_json(previous)).hexdigest() != record['previous']['sha256']:
            raise MimeRecoveryError('復元前後の確定記録の来歴が一致しません')
    base_before = None if prepared['before_absent'] else before[0]
    _verify_candidate_association_planned(base_before, applied[0])
    try:
        if plan_default_change(applied[0], DESKTOP_ID) != planned[0] or planned[0] == applied[0]:
            raise MimeRecoveryError('既定変更の予定が一致しません')
    except MimePlanError as error:
        raise MimeRecoveryError(f'既定変更の予定が不正です: {error}') from error
    if prepared['schema'] == 3:
        import candidate_desktop
        candidate_desktop._validate_candidate(handle,
            after_config=applied[0] if candidate_config is None else candidate_config,
            after_identity=next_metadata['applied_identity'] if candidate_identity is None else candidate_identity,
            metadata_ready=True, active=True,
            extra_names={registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                         registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
                         | ({registry.MIME_DEFAULT_SOURCE} if source else set()),
            verify_gio=False, independent=True)
    elif {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA} & names:
        raise MimeRecoveryError('候補とMIME復旧記録が対応していません')
    return (committed, record, prepare, before, prepared, metadata_raw, applied,
            next_raw, next_metadata, nested_prepare, planned, default_raw)


def _bind_rebound_state(handle):
    """Bind a restored default's retained history before later maintenance."""
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('候補復元後の操作記録が未完了です')
    committed = handle.read(registry.COMMITTED)
    pending = handle.read(registry.PENDING) if registry.PENDING in names else None
    if pending is not None and pending[0] == committed[0]:
        handle.finalize_committed_cleanup()
        pending = None
    class PreviousView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            current = handle.names()
            if (pending is not None and current == {registry.COMMITTED, registry.PENDING}
                    and handle.read(registry.COMMITTED) == committed and handle.read(registry.PENDING) == pending):
                return {registry.COMMITTED}
            return current
    view = PreviousView()
    state = _load_rebound_state(view)
    (_committed, old, _prepare, _before, prepared, metadata_raw, applied,
     _next_raw, next_metadata, nested_prepare, planned, default_raw) = state
    if prepared['schema'] != 3:
        raise MimeRecoveryError('再利用する候補の記録ではありません')
    if old['mime_recovery']['schema'] == 7:
        if pending is not None:
            raise MimeRecoveryError('再利用前の未完了操作が残っています')
        return
    if registry.MIME_DEFAULT_SOURCE not in handle.mime_names():
        if pending is not None:
            raise MimeRecoveryError('再利用前の復元元記録がありません')
        _nested_raw, nested = _load_json(handle, registry.MIME_DEFAULT_PREPARE)
        _metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
        reference = _reference(metadata)
        reference.update(schema=5, phase='default',
            default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
            default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
            default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
        source_value = dict(old, mime_recovery=reference, previous={'sha256': nested['committed_sha256']})
        source_bytes = _json(source_value)
        if hashlib.sha256(source_bytes).hexdigest() != old['previous']['sha256']:
            raise MimeRecoveryError('再利用する復元元の来歴が一致しません')
        handle.create(registry.MIME_DEFAULT_SOURCE, source_bytes)
        state = _load_rebound_state(view)
    source = handle.read(registry.MIME_DEFAULT_SOURCE)
    reference = dict(old['mime_recovery'], schema=7, phase='rebound-bound',
        source_sha256=hashlib.sha256(source[0]).hexdigest(),
        default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
        default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
        default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
    value = dict(old, operation='mime-change', mime_recovery=reference, prune=None, uninstall=None,
                 previous={'sha256': hashlib.sha256(committed[0]).hexdigest()})
    layout = installation_paths.release_layout()
    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if pending is None:
        handle.create(registry.PENDING, _json(value))
        pending = handle.read(registry.PENDING)
    if pending[0] != _json(value) or _load_rebound_state(view) != state:
        raise MimeRecoveryError('候補復元後の再利用記録が一致しません')
    handle.commit_staged(pending, committed)


_REBIND_CLEANUP_ORDER = (registry.MIME_DEFAULT_SOURCE, registry.MIME_DEFAULT_APPLIED,
    registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_METADATA, registry.MIME_OLD_METADATA, registry.MIME_REBIND)


def _finish_candidate_rebind(handle):
    """Retire old default history after the new base is durably published."""
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('候補再利用の確定記録が未完了です')
    committed = handle.read(registry.COMMITTED)
    if registry.PENDING in names:
        if handle.read(registry.PENDING)[0] != committed[0]:
            raise MimeRecoveryError('候補再利用の未完了操作が一致しません')
        handle.finalize_committed_cleanup()
    _committed, record = _record(handle)
    base_names = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    extras = handle.mime_names() - base_names
    if (record['operation'] != 'mime-change' or not isinstance(record.get('mime_recovery'), dict)
            or record['mime_recovery'].get('schema') != 2 or handle.mime_names() != base_names | extras
            or extras not in [set(_REBIND_CLEANUP_ORDER[i:]) for i in range(len(_REBIND_CLEANUP_ORDER))]):
        raise MimeRecoveryError('候補再利用の後処理記録が不正です')
    old_raw = handle.read(registry.MIME_REBIND)
    layout = installation_paths.release_layout()
    old = installation_operation.parse(old_raw[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if (not isinstance(old.get('mime_recovery'), dict) or old['mime_recovery'].get('schema') != 7
            or hashlib.sha256(old_raw[0]).hexdigest() != record['previous']['sha256']):
        raise MimeRecoveryError('候補再利用前の確定記録が一致しません')
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (metadata_raw[0] != _json(metadata) or record['mime_recovery'] != _reference(metadata)
            or hashlib.sha256(metadata_raw[0]).hexdigest() != old['mime_recovery']['next_metadata_sha256']
            or record != dict(old, operation='mime-change', mime_recovery=_reference(metadata),
                              prune=None, uninstall=None, previous={'sha256': hashlib.sha256(old_raw[0]).hexdigest()})):
        raise MimeRecoveryError('候補再利用後の確定記録が一致しません')
    expected_hashes = {registry.MIME_DEFAULT_SOURCE: old['mime_recovery']['source_sha256'],
        registry.MIME_DEFAULT_PREPARE: old['mime_recovery']['default_prepare_sha256'],
        registry.MIME_DEFAULT_APPLIED: old['mime_recovery']['default_applied_sha256'],
        registry.MIME_DEFAULT_METADATA: old['mime_recovery']['default_metadata_sha256'],
        registry.MIME_OLD_METADATA: old['mime_recovery']['metadata_sha256']}
    def check():
        import candidate_desktop
        if (handle.names() != {registry.COMMITTED} or handle.read(registry.COMMITTED) != committed
                or handle.mime_names() != base_names | extras or handle.read(registry.MIME_REBIND) != old_raw
                or handle.read(registry.MIME_METADATA) != metadata_raw or handle.read(registry.MIME_APPLIED) != applied):
            raise MimeRecoveryError('候補再利用の記録が変更されました')
        entries = {name: handle.read(name) for name in extras}
        if any(hashlib.sha256(entries[name][0]).hexdigest() != expected_hashes[name]
               for name in extras if name in expected_hashes):
            raise MimeRecoveryError('候補再利用の履歴が変更されました')
        candidate_desktop._validate_candidate(handle, after_config=applied[0], after_identity=identity,
            metadata_ready=True, active=True, verify_gio=False, independent=True, extra_names=extras)
        return entries
    for name in _REBIND_CLEANUP_ORDER:
        if name not in extras:
            continue
        entries = check()
        handle.remove_nested_mime_record(name, entries[name])
        extras.remove(name)


def _rearm_candidate(handle):
    """Promote restored B1 metadata, retaining enough history to resume."""
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('候補再利用の操作記録が未完了です')
    committed = handle.read(registry.COMMITTED)
    layout = installation_paths.release_layout()
    old = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if (isinstance(old.get('mime_recovery'), dict) and old['mime_recovery'].get('schema') == 2
            and registry.MIME_REBIND in handle.mime_names()):
        _finish_candidate_rebind(handle)
        return
    if (not isinstance(old.get('mime_recovery'), dict) or old['mime_recovery'].get('schema') != 7):
        raise MimeRecoveryError('再利用できる候補の記録ではありません')
    pending = handle.read(registry.PENDING) if registry.PENDING in names else None
    if pending is not None and pending[0] == committed[0]:
        handle.finalize_committed_cleanup()
        pending = None
    extra_names = {registry.MIME_REBIND, registry.MIME_OLD_METADATA}
    if registry.MIME_REBIND not in handle.mime_names():
        if pending is not None:
            raise MimeRecoveryError('候補再利用前の記録がありません')
        handle.create(registry.MIME_REBIND, committed[0])
    rebound = handle.read(registry.MIME_REBIND)
    if rebound[0] != committed[0]:
        raise MimeRecoveryError('候補再利用前の記録が一致しません')
    swapped = registry.MIME_NEXT_METADATA not in handle.mime_names()
    if registry.MIME_OLD_METADATA not in handle.mime_names():
        if pending is not None or swapped:
            raise MimeRecoveryError('候補再利用前のメタデータがありません')
        handle.create(registry.MIME_OLD_METADATA, handle.read(registry.MIME_METADATA)[0])
    old_metadata = handle.read(registry.MIME_OLD_METADATA)
    if hashlib.sha256(old_metadata[0]).hexdigest() != old['mime_recovery']['metadata_sha256']:
        raise MimeRecoveryError('候補再利用前のメタデータが一致しません')
    class ReboundView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            current = handle.names()
            if (pending is not None and current == {registry.COMMITTED, registry.PENDING}
                    and handle.read(registry.COMMITTED) == committed and handle.read(registry.PENDING) == pending):
                return {registry.COMMITTED}
            return current
        def mime_names(self):
            current = handle.mime_names() - extra_names
            if swapped:
                current.add(registry.MIME_NEXT_METADATA)
            return current
        def read(self, name):
            if swapped and name == registry.MIME_METADATA:
                return handle.read(registry.MIME_OLD_METADATA)
            if swapped and name == registry.MIME_NEXT_METADATA:
                return handle.read(registry.MIME_METADATA)
            return handle.read(name)
    view = ReboundView()
    state = _load_rebound_state(view)
    next_metadata = state[8]
    new_reference = _reference(next_metadata)
    value = dict(old, operation='mime-change', mime_recovery=new_reference, prune=None, uninstall=None,
                 previous={'sha256': hashlib.sha256(committed[0]).hexdigest()})
    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if pending is None:
        if swapped:
            raise MimeRecoveryError('候補再利用の未完了記録がありません')
        handle.create(registry.PENDING, _json(value))
        pending = handle.read(registry.PENDING)
    if (pending[0] != _json(value) or handle.read(registry.MIME_REBIND) != rebound
            or handle.read(registry.MIME_OLD_METADATA) != old_metadata):
        raise MimeRecoveryError('候補再利用の準備記録が変更されました')
    _load_rebound_state(view)
    if not swapped:
        old_current = handle.read(registry.MIME_METADATA)
        new_current = handle.read(registry.MIME_NEXT_METADATA)
        if (old_current[0] != old_metadata[0]
                or hashlib.sha256(new_current[0]).hexdigest() != old['mime_recovery']['next_metadata_sha256']):
            raise MimeRecoveryError('候補再利用のメタデータが一致しません')
        handle.promote_mime_metadata(old_current, new_current)
        swapped = True
        _load_rebound_state(view)
    if (handle.read(registry.MIME_REBIND) != rebound or handle.read(registry.MIME_OLD_METADATA) != old_metadata
            or handle.read(registry.PENDING) != pending or handle.read(registry.COMMITTED) != committed):
        raise MimeRecoveryError('候補再利用の確定前に記録が変更されました')
    handle.commit_staged(pending, committed)
    _finish_candidate_rebind(handle)


def _restore_rebound_settings(handle):
    """Restore B0 from B1 and remove a verified candidate; retain the journal."""
    initial = _load_rebound_state(handle)
    (committed, old, prepare, before, prepared, metadata_raw, applied, next_raw,
     next_metadata, nested_prepare, planned, default_raw) = initial
    source = handle.read(registry.MIME_DEFAULT_SOURCE) if registry.MIME_DEFAULT_SOURCE in handle.mime_names() else None
    candidate_records = None
    if prepared['schema'] == 3:
        import candidate_desktop
        candidate_records = candidate_desktop._validate_candidate(handle, after_config=applied[0],
            after_identity=next_metadata['applied_identity'], metadata_ready=True, active=True,
            extra_names={registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                         registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
                         | ({registry.MIME_DEFAULT_SOURCE} if source else set()),
            verify_gio=False, independent=True)
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    identity = next_metadata['applied_identity']
    original = None if prepared['before_absent'] else before[0]
    temporary = '.dpane-mime-base-restore'
    try:
        _reject_temporaries(config)
        def verify_target():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if _read(config) != applied[0] or _file_identity(config) != identity:
                raise MimeRecoveryError('候補復元前の設定が変更されました')
        verify_target()
        reference = dict(old['mime_recovery'], schema=6, phase='settings-restored',
                         default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
                         default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
                         default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
        value = dict(old, operation='mime-restore', mime_recovery=reference, prune=None, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        layout = installation_paths.release_layout()
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending_bytes = _json(value)
        handle.create(registry.PENDING, pending_bytes)
        expected_names = registry.MIME_RECORDS | {registry.MIME_DEFAULT_PREPARE,
            registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA}
        if candidate_records is not None:
            expected_names |= {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
        if source is not None:
            expected_names |= {registry.MIME_DEFAULT_SOURCE}
        def verify_records():
            if (handle.names() != {registry.COMMITTED, registry.PENDING} or handle.mime_names() != expected_names
                    or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING)[0] != pending_bytes
                    or handle.read(registry.MIME_PREPARE) != prepare or handle.read(registry.MIME_BEFORE) != before
                    or handle.read(registry.MIME_METADATA) != metadata_raw or handle.read(registry.MIME_APPLIED) != applied
                    or handle.read(registry.MIME_NEXT_METADATA) != next_raw
                    or handle.read(registry.MIME_DEFAULT_PREPARE) != nested_prepare
                    or handle.read(registry.MIME_DEFAULT_APPLIED) != planned
                    or handle.read(registry.MIME_DEFAULT_METADATA) != default_raw
                    or (source is not None and handle.read(registry.MIME_DEFAULT_SOURCE) != source)):
                raise MimeRecoveryError('候補復元の記録が変更されました')
            if candidate_records is not None and (handle.read(registry.DESKTOP_PREPARE) != candidate_records[0]
                    or handle.read(registry.DESKTOP_METADATA) != candidate_records[1]):
                raise MimeRecoveryError('候補の管理記録が変更されました')
        def candidate_file(apps):
            observation = candidate_records[2]
            found, digest, _ = installation_launch._file(apps, DESKTOP_ID)
            plan = json.loads(candidate_records[0][0])
            meta = json.loads(candidate_records[1][0])
            if ([os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observation['desktop_parent_identity']
                    or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != meta['identity']
                    or digest != plan['candidate_sha256']):
                raise MimeRecoveryError('候補の実体が変更されました')
            installation_paths.verify_xdg_directory_path(observation['desktop_directory'], apps)
        verify_records()
        verify_target()
        if candidate_records is not None:
            apps = installation_paths.open_xdg_directory(candidate_records[2]['desktop_directory'])
            try:
                candidate_file(apps)
            finally:
                os.close(apps)
        if original is None:
            os.unlink('mimeapps.list', dir_fd=config)
        else:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=config)
            try:
                os.fchmod(fd, prepared['before_mode'])
                view = memoryview(original)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError('候補復元の一時ファイルを書き込めません')
                    view = view[written:]
                os.fsync(fd)
                info = os.fstat(fd)
                staged_identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
            finally:
                os.close(fd)
            os.fsync(config)
            verify_records()
            verify_target()
            if any(name.startswith('.dpane-mime-') and name != temporary for name in os.listdir(config)):
                raise MimeRecoveryError('不明なMIME一時ファイルがあります')
            current = os.stat(temporary, dir_fd=config, follow_symlinks=False)
            if ([current.st_dev, current.st_ino, stat.S_IMODE(current.st_mode)] != staged_identity
                    or _read(config, temporary) != original):
                raise MimeRecoveryError('候補復元の一時ファイルが変更されました')
            os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
        if (_read(config) != original
                or (original is not None and _file_identity(config) != staged_identity)):
            raise MimeRecoveryError('候補復元後の設定が一致しません')
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        verify_records()
        if candidate_records is not None:
            apps = installation_paths.open_xdg_directory(candidate_records[2]['desktop_directory'])
            try:
                candidate_file(apps)
                verify_records()
                os.unlink(DESKTOP_ID, dir_fd=apps)
                os.fsync(apps)
                if DESKTOP_ID in os.listdir(apps):
                    raise MimeRecoveryError('候補の撤去を確認できません')
                installation_paths.verify_xdg_directory_path(candidate_records[2]['desktop_directory'], apps)
            finally:
                os.close(apps)
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if (_read(config) != original
                    or (original is not None and _file_identity(config) != staged_identity)):
                raise MimeRecoveryError('候補撤去中に設定が変更されました')
            verify_records()
        pending = handle.read(registry.PENDING)
        handle.commit_staged(pending, committed)
    finally:
        os.close(config)


def _restore_candidate_association(handle):
    """Restore a candidate-only association, retaining all journal records."""
    import candidate_desktop
    committed, old = _record(handle)
    prepare, before, prepared = _prepared(handle)
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    if (prepared['schema'] != 3
            or metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)
            or old['operation'] not in ('mime-change', 'update', 'prune') or old['mime_recovery'] != _reference(metadata)):
        raise MimeRecoveryError('候補関連付けの復元記録が一致しません')
    original = None if prepared['before_absent'] else before[0]
    _verify_candidate_association_planned(original, applied[0])
    desktop = candidate_desktop._validate_candidate(handle, after_config=applied[0],
        after_identity=identity, metadata_ready=True, active=True, verify_gio=False, independent=True)
    expected_names = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    records = {name: handle.read(name) for name in expected_names}
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    apps = None
    temporary = '.dpane-mime-candidate-restore'
    try:
        apps = installation_paths.open_xdg_directory(desktop[2]['desktop_directory'])
        def verify_records(pending=None):
            names = {registry.COMMITTED} if pending is None else {registry.COMMITTED, registry.PENDING}
            if (handle.names() != names or handle.mime_names() != expected_names
                    or handle.read(registry.COMMITTED) != committed
                    or (pending is not None and handle.read(registry.PENDING) != pending)
                    or any(handle.read(name) != value for name, value in records.items())):
                raise MimeRecoveryError('候補復元の操作記録が変更されました')
        def verify_candidate():
            found, digest, _ = installation_launch._file(apps, DESKTOP_ID)
            candidate_plan, candidate_meta = json.loads(desktop[0][0]), json.loads(desktop[1][0])
            if ([os.fstat(apps).st_dev, os.fstat(apps).st_ino] != desktop[2]['desktop_parent_identity']
                    or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != candidate_meta['identity']
                    or digest != candidate_plan['candidate_sha256']):
                raise MimeRecoveryError('候補の実体が変更されました')
            installation_paths.verify_xdg_directory_path(desktop[2]['desktop_directory'], apps)
        def verify_target():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if _read(config) != applied[0] or _file_identity(config) != identity:
                raise MimeRecoveryError('候補の関連付けが変更されました')
        _reject_temporaries(config)
        verify_records(); verify_target(); verify_candidate()
        value = dict(old, operation='mime-restore', mime_recovery=_reference(metadata, restored=True),
                     prune=None, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        layout = installation_paths.release_layout()
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        handle.create(registry.PENDING, _json(value))
        pending = handle.read(registry.PENDING)
        if pending[0] != _json(value):
            raise MimeRecoveryError('候補復元の未完了記録が変更されました')
        staged_identity = None
        if original is None:
            verify_records(pending); verify_target(); verify_candidate()
            os.unlink('mimeapps.list', dir_fd=config)
        else:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=config)
            try:
                os.fchmod(fd, prepared['before_mode'])
                view = memoryview(original)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError('候補復元の一時ファイルを書き込めません')
                    view = view[written:]
                os.fsync(fd)
                staged = os.fstat(fd)
                staged_identity = [staged.st_dev, staged.st_ino, prepared['before_mode']]
            finally:
                os.close(fd)
            os.fsync(config)
            verify_records(pending); verify_target(); verify_candidate()
            if any(name.startswith('.dpane-mime-') and name != temporary for name in os.listdir(config)):
                raise MimeRecoveryError('不明なMIME一時ファイルがあります')
            named = os.stat(temporary, dir_fd=config, follow_symlinks=False)
            if ([named.st_dev, named.st_ino, stat.S_IMODE(named.st_mode)] != staged_identity
                    or _read(config, temporary) != original):
                raise MimeRecoveryError('候補復元の一時ファイルが変更されました')
            os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
        if (_read(config) != original or (original is not None and _file_identity(config) != staged_identity)):
            raise MimeRecoveryError('候補復元後の設定が一致しません')
        verify_records(pending); verify_candidate()
        os.unlink(DESKTOP_ID, dir_fd=apps)
        os.fsync(apps)
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        installation_paths.verify_xdg_directory_path(desktop[2]['desktop_directory'], apps)
        if (DESKTOP_ID in os.listdir(apps) or _read(config) != original
                or (original is not None and _file_identity(config) != staged_identity)):
            raise MimeRecoveryError('候補撤去後の状態が変更されました')
        verify_records(pending)
        handle.commit_staged(pending, committed)
    finally:
        if apps is not None:
            os.close(apps)
        os.close(config)


def _resume_candidate_removal(handle):
    """Resume only a recorded B0 state whose candidate is still intact."""
    if handle.names() != {registry.COMMITTED, registry.PENDING}:
        raise MimeRecoveryError('再開可能な候補撤去の操作記録ではありません')
    committed, pending = handle.read(registry.COMMITTED), handle.read(registry.PENDING)
    class CommittedView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            return {registry.COMMITTED} if handle.names() == {registry.COMMITTED, registry.PENDING} else handle.names()
    view = CommittedView()
    _prepare, before, prepared = _prepared(handle)
    if prepared['schema'] != 3 or prepared['before_absent']:
        raise MimeRecoveryError('候補撤去の再開条件を満たしません')
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    apps = None
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config)
        original = before[0]
        identity = _file_identity(config)
        if (_read(config) != original or identity[2] != prepared['before_mode']):
            raise MimeRecoveryError('復元後の設定が変更されました')
        initial = _load_rebound_state(view, candidate_config=original, candidate_identity=identity)
        (_committed, old, prepare, _before, _prepared_value, metadata_raw, applied,
         next_raw, next_metadata, nested_prepare, planned, default_raw) = initial
        reference = dict(old['mime_recovery'], schema=6, phase='settings-restored',
            default_prepare_sha256=hashlib.sha256(nested_prepare[0]).hexdigest(),
            default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
            default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
        expected = dict(old, operation='mime-restore', mime_recovery=reference, prune=None, uninstall=None,
                        previous={'sha256': installation_operation.previous_digest(committed[0])})
        if pending[0] != _json(expected):
            raise MimeRecoveryError('候補撤去の未完了記録が一致しません')
        desktop_prepare = handle.read(registry.DESKTOP_PREPARE)
        desktop_metadata = handle.read(registry.DESKTOP_METADATA)
        plan, metadata = json.loads(desktop_prepare[0]), json.loads(desktop_metadata[0])
        names = handle.mime_names()
        records = {name: handle.read(name) for name in names}
        observation = plan['observation']
        apps = installation_paths.open_xdg_directory(observation['desktop_directory'])
        def verify():
            _check_environment(prepared)
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            installation_paths.verify_xdg_directory_path(observation['desktop_directory'], apps)
            _reject_temporaries(config)
            if (_read(config) != original or _file_identity(config) != identity
                    or handle.names() != {registry.COMMITTED, registry.PENDING}
                    or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
                    or handle.read(registry.DESKTOP_PREPARE) != desktop_prepare
                    or handle.read(registry.DESKTOP_METADATA) != desktop_metadata
                    or _load_rebound_state(view, candidate_config=original, candidate_identity=identity) != initial):
                raise MimeRecoveryError('候補撤去の再開中に記録または設定が変更されました')
            found, digest, _ = installation_launch._file(apps, DESKTOP_ID)
            if ([os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observation['desktop_parent_identity']
                    or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != metadata['identity']
                    or digest != plan['candidate_sha256']):
                raise MimeRecoveryError('候補の実体が変更されました')
        verify()
        os.unlink(DESKTOP_ID, dir_fd=apps)
        os.fsync(apps)
        if (DESKTOP_ID in os.listdir(apps) or _read(config) != original
                or _file_identity(config) != identity
                or handle.names() != {registry.COMMITTED, registry.PENDING}
                or handle.read(registry.COMMITTED) != committed
                or handle.read(registry.PENDING) != pending or handle.mime_names() != names
                or any(handle.read(name) != value for name, value in records.items())):
            raise MimeRecoveryError('候補撤去後の状態が変更されました')
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        installation_paths.verify_xdg_directory_path(observation['desktop_directory'], apps)
        handle.commit_staged(pending, committed)
    finally:
        if apps is not None:
            os.close(apps)
        os.close(config)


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
    try:
        _verify_candidate_association_planned(before, planned)
        return
    except MimeRecoveryError:
        pass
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


def _verify_candidate_association_planned(before, planned):
    """Validate an association-only proposal; this does not enable applying it."""
    try:
        restoration = plan_candidate_restoration(before, planned, planned, DESKTOP_ID)
    except MimePlanError as error:
        raise MimeRecoveryError(f'関連付けの適用予定が不正です: {error}') from error
    if restoration.status != 'restore-target':
        raise MimeRecoveryError('関連付けの適用予定が一致しません')


def _validate_candidate_operation(handle, separate):
    if separate:
        if (handle.names() != {registry.COMMITTED}
                or handle.menu_names() != {registry.MENU_PREPARE, registry.MENU_METADATA}):
            raise MimeRecoveryError('基本導入のメニュー記録がありません')
        import menu_registration
        menu_registration.verify(handle)
    elif registry.CANDIDATE_PENDING not in handle.names():
        raise MimeRecoveryError('候補登録の未完了記録がありません')


def begin(*, planned=None, candidate=False, _candidate_registration=False, _separate_candidate=False,
          _experimental_handle=None):
    """Persist the target and pre-change bytes before the user invokes GIO."""
    if (type(_candidate_registration) is not bool or type(_separate_candidate) is not bool
            or (_candidate_registration and not candidate) or (_separate_candidate and not _candidate_registration)):
        raise MimeRecoveryError('候補登録の操作条件が不正です')
    _require_apply_enabled(candidate_registration=_candidate_registration)
    if planned is None and not ALLOW_LEGACY_FOR_TEST:
        raise MimeRecoveryError('予定を伴わない旧変更操作は利用できません')
    if planned is not None and (not isinstance(planned, bytes) or len(planned) > MAX_BYTES):
        raise MimeRecoveryError('適用予定の設定が不正です')
    if type(candidate) is not bool or (candidate and planned is None):
        raise MimeRecoveryError('候補関連付けの準備条件が不正です')
    if (_experimental_handle is not None and
            (not ALLOW_GUARD_EXPERIMENT or not _candidate_registration or not _separate_candidate
             or not _experimental_handle.exclusive or not _experimental_handle.mime_merge_recovery)):
        raise MimeRecoveryError('保護付き候補の実験ハンドルは利用できません')
    context = (contextlib.nullcontext(_experimental_handle) if _experimental_handle is not None
               else registry.acquire(mime_recovery=True))
    with context as actual_handle:
        handle = actual_handle
        if _candidate_registration:
            _validate_candidate_operation(handle, _separate_candidate)
        desktop_prepare = desktop_metadata = None
        if candidate:
            from candidate_desktop import _candidate_install_view, _validate_candidate
            handle = _candidate_install_view(handle)
            desktop_prepare, desktop_metadata, observation = _validate_candidate(handle)
        elif handle.mime_names():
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
            if candidate:
                _verify_candidate_association_planned(before, planned)
                before_hash = None if before is None else hashlib.sha256(before).hexdigest()
                if (before_hash != observation['config_sha256']
                        or (before is None) != observation['config_absent']
                        or handle.read(registry.DESKTOP_PREPARE) != desktop_prepare
                        or handle.read(registry.DESKTOP_METADATA) != desktop_metadata):
                    raise MimeRecoveryError('候補の準備後に設定が変更されました')
            before_mode = None if before is None else stat.S_IMODE(
                os.stat('mimeapps.list', dir_fd=config, follow_symlinks=False).st_mode)
            before_identity = None if before is None else _file_identity(config)
            if before_identity is not None and before_identity[2] != before_mode:
                raise MimeRecoveryError('変更前の権限が検査中に変更されました')
            parent = os.fstat(config)
            installation_paths.verify_xdg_directory_path(target, config)
            stored = ABSENT if before is None else before
            handle.create(registry.MIME_BEFORE, stored)
            prepared = {'schema': 3 if candidate else 2, 'target_directory': target,
                         'before_absent': before is None, 'before_sha256': hashlib.sha256(stored).hexdigest(),
                         'environment': _environment(), 'before_mode': before_mode,
                         'before_identity': before_identity, 'parent_identity': [parent.st_dev, parent.st_ino]}
            if candidate:
                prepared.update(desktop_prepare_sha256=hashlib.sha256(desktop_prepare[0]).hexdigest(),
                                desktop_metadata_sha256=hashlib.sha256(desktop_metadata[0]).hexdigest(),
                                desktop_directory=observation['desktop_directory'],
                                desktop_parent_identity=observation['desktop_parent_identity'])
            handle.create(registry.MIME_PREPARE, _json(prepared))
            if (_read(config) != before
                    or (before is not None and _file_identity(config) != before_identity)):
                raise MimeRecoveryError('記録中にGIO設定先が変更されました')
            installation_paths.verify_xdg_directory_path(target, config)
            if planned is not None:
                if planned == before:
                    raise MimeRecoveryError('適用予定が変更前と同じです')
                handle.create(registry.MIME_APPLIED, planned)
                if (_read(config) != before
                        or (before is not None and _file_identity(config) != before_identity)):
                    raise MimeRecoveryError('適用予定の記録中に設定先が変更されました')
                installation_paths.verify_xdg_directory_path(target, config)
                if candidate and (handle.read(registry.DESKTOP_PREPARE) != desktop_prepare
                                  or handle.read(registry.DESKTOP_METADATA) != desktop_metadata):
                    raise MimeRecoveryError('候補の記録が変更されました')
        finally:
            os.close(config)


def apply_planned(*, _candidate_registration=False, _separate_candidate=False, _experimental_handle=None):
    """Isolated candidate: apply previously recorded bytes, never invoke GIO."""
    if (type(_candidate_registration) is not bool or type(_separate_candidate) is not bool
            or (_separate_candidate and not _candidate_registration)):
        raise MimeRecoveryError('候補登録の操作条件が不正です')
    _require_apply_enabled(candidate_registration=_candidate_registration)
    if (_experimental_handle is not None and
            (not ALLOW_GUARD_EXPERIMENT or not _candidate_registration or not _separate_candidate
             or not _experimental_handle.exclusive or not _experimental_handle.mime_merge_recovery)):
        raise MimeRecoveryError('保護付き候補の実験ハンドルは利用できません')
    context = (contextlib.nullcontext(_experimental_handle) if _experimental_handle is not None
               else registry.acquire(mime_recovery=True))
    with context as actual_handle:
        handle = actual_handle
        if _candidate_registration:
            _validate_candidate_operation(handle, _separate_candidate)
        basic_names = {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
        candidate_names = basic_names | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
        names = handle.mime_names()
        if _candidate_registration and names != candidate_names:
            raise MimeRecoveryError('候補登録以外の設定は適用できません')
        if names == candidate_names:
            from candidate_desktop import _candidate_install_view
            handle = _candidate_install_view(handle)
        if (handle.names() != {registry.COMMITTED} or names not in (basic_names, candidate_names)):
            raise MimeRecoveryError('適用予定の記録が未完了です')
        committed, _old = _record(handle)
        prepare, snapshot, prepared = _prepared(handle)
        candidate = prepared['schema'] == 3
        if candidate != (names == candidate_names):
            raise MimeRecoveryError('候補の復旧参照が一致しません')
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
                installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                if (_read(config) != before
                        or (before is not None and _file_identity(config) != prepared['before_identity'])
                        or handle.read(registry.COMMITTED) != committed
                        or handle.read(registry.MIME_PREPARE) != prepare
                        or handle.read(registry.MIME_BEFORE) != snapshot
                        or handle.read(registry.MIME_APPLIED) != planned):
                    raise MimeRecoveryError('適用前の設定または記録が変更されました')
                if candidate:
                    from candidate_desktop import _validate_candidate
                    _validate_candidate(handle, prepared=True)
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
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            applied_identity = _file_identity(config)
            if applied_identity[:2] != [temp_info.st_dev, temp_info.st_ino]:
                raise MimeRecoveryError('適用後の対象が置換されました')
            if candidate:
                from candidate_desktop import _validate_candidate
                _validate_candidate(handle, after_config=planned[0], after_identity=applied_identity)
            _publish_applied(handle, config, committed, _old, prepared, planned[0], applied_identity, True)
        finally:
            os.close(config)


def _publish_applied(handle, config, committed, old, prepared, applied, applied_identity, planned):
    metadata = dict(prepared, applied_sha256=hashlib.sha256(applied).hexdigest(),
                    applied_identity=applied_identity, planned=planned)
    handle.create(registry.MIME_METADATA, _json(metadata))
    if prepared['schema'] == 3:
        from candidate_desktop import _validate_candidate
        _validate_candidate(handle, after_config=applied, after_identity=applied_identity,
                            metadata_ready=True)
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
    installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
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
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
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


_CANDIDATE_CLEANUP_ORDER = (registry.MIME_APPLIED, registry.MIME_BEFORE,
    registry.DESKTOP_METADATA, registry.DESKTOP_PREPARE, registry.MIME_PREPARE, registry.MIME_METADATA)
_NESTED_CANDIDATE_CLEANUP_ORDER = (registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE,
    registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA) + _CANDIDATE_CLEANUP_ORDER


def _finalize_candidate_cleanup(handle):
    """Retire a candidate restoration journal in restartable order."""
    names = handle.names()
    if names not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('候補後処理の操作記録が不正です')
    committed = handle.read(registry.COMMITTED)
    layout = installation_paths.release_layout()
    record = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    ref = record['mime_recovery']
    if record['operation'] != 'mime-restore' or not ref or ref.get('schema') not in (3, 6):
        raise MimeRecoveryError('候補の復元確定記録を確認できません')
    remaining = handle.mime_names()
    order = _NESTED_CANDIDATE_CLEANUP_ORDER if ref['schema'] == 6 else _CANDIDATE_CLEANUP_ORDER
    if registry.MIME_DEFAULT_SOURCE in remaining:
        if ref['schema'] != 6:
            raise MimeRecoveryError('不要な既定復元元記録があります')
        order = (registry.MIME_DEFAULT_SOURCE,) + order
    if remaining not in [set(order[i:]) for i in range(len(order) + 1)]:
        raise MimeRecoveryError('候補後処理の記録順序が不正です')
    if not remaining:
        if registry.PENDING in names:
            raise MimeRecoveryError('候補後処理の未完了操作を採用できません')
        return
    metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
    prepared_fields = {'schema', 'target_directory', 'before_absent', 'before_sha256', 'environment',
        'before_mode', 'before_identity', 'parent_identity', 'desktop_prepare_sha256',
        'desktop_metadata_sha256', 'desktop_directory', 'desktop_parent_identity'}
    if (not isinstance(metadata, dict) or set(metadata) != prepared_fields | {'applied_sha256', 'applied_identity', 'planned'}
            or metadata_raw[0] != _json(metadata) or metadata.get('schema') != 3
            or metadata.get('planned') is not True or type(metadata.get('before_absent')) is not bool
            or (metadata['before_absent'] and (metadata.get('before_mode') is not None
                                               or metadata.get('before_identity') is not None))
            or (not metadata['before_absent'] and
                (type(metadata.get('before_mode')) is not int or metadata['before_mode'] & ~0o775
                 or not isinstance(metadata.get('before_identity'), list) or len(metadata['before_identity']) != 3
                 or any(type(x) is not int or x < 0 for x in metadata['before_identity'])
                 or metadata['before_identity'][2] != metadata['before_mode']))
            or not isinstance(metadata.get('applied_identity'), list) or len(metadata['applied_identity']) != 3
            or any(type(x) is not int or x < 0 for x in metadata['applied_identity'])
            or not isinstance(metadata.get('environment'), dict)
            or set(metadata['environment']) != set(CONTEXT_KEYS)
            or not isinstance(metadata.get('parent_identity'), list) or len(metadata['parent_identity']) != 2
            or not isinstance(metadata.get('desktop_parent_identity'), list) or len(metadata['desktop_parent_identity']) != 2
            or any(type(x) is not int or x < 0 for x in metadata['parent_identity'] + metadata['desktop_parent_identity'])):
        raise MimeRecoveryError('候補後処理のメタデータが不正です')
    expected_ref = _reference(metadata, restored=True)
    if ref['schema'] == 6:
        expected_ref = dict(_reference(metadata), schema=6, phase='settings-restored',
            next_metadata_sha256=ref['next_metadata_sha256'],
            default_prepare_sha256=ref['default_prepare_sha256'],
            default_applied_sha256=ref['default_applied_sha256'],
            default_metadata_sha256=ref['default_metadata_sha256'])
        if 'source_sha256' in ref:
            expected_ref['source_sha256'] = ref['source_sha256']
    if expected_ref != ref:
        raise MimeRecoveryError('候補後処理の確定参照が一致しません')
    for field in ('desktop_prepare_sha256', 'desktop_metadata_sha256'):
        try:
            installation_operation._sha256(metadata[field], '候補の管理記録')
        except installation_operation.OperationRecordError as error:
            raise MimeRecoveryError('候補後処理の記録識別が不正です') from error
    environment = metadata['environment']
    data_home = environment['XDG_DATA_HOME']
    if not data_home or not os.path.isabs(data_home):
        data_home = os.path.join(environment['HOME'] or str(layout.home), '.local', 'share')
    if (not os.path.isabs(data_home) or any(part in ('.', '..') for part in data_home.split('/'))
            or metadata['desktop_directory'] != os.path.join(data_home, 'applications')):
        raise MimeRecoveryError('候補後処理の配置先が不正です')
    _check_environment(metadata)
    config = _open_target(metadata['target_directory'])
    apps = None
    try:
        apps = installation_paths.open_xdg_directory(metadata['desktop_directory'])
        def check():
            _check_environment(metadata)
            _reject_temporaries(config)
            _check_parent(config, metadata)
            installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
            installation_paths.verify_xdg_directory_path(metadata['desktop_directory'], apps)
            current = _read(config)
            restored_matches = (current is None if metadata['before_absent'] else
                                current is not None and hashlib.sha256(current).hexdigest() == ref['before_sha256']
                                and _file_identity(config)[2] == metadata['before_mode'])
            if (not restored_matches
                    or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != metadata['desktop_parent_identity']
                    or DESKTOP_ID in os.listdir(apps) or handle.read(registry.COMMITTED) != committed
                    or handle.mime_names() != remaining):
                raise MimeRecoveryError('候補復元後の状態が変更されました')
            entries = {name: handle.read(name) for name in remaining}
            prepared = {key: metadata[key] for key in prepared_fields}
            if registry.MIME_DEFAULT_SOURCE in entries:
                source = entries[registry.MIME_DEFAULT_SOURCE][0]
                previous = installation_operation.parse(source, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                if 'source_sha256' in ref:
                    source_valid = (hashlib.sha256(source).hexdigest() == ref['source_sha256']
                                    and previous['operation'] in ('mime-change', 'update', 'prune'))
                else:
                    _next_raw, next_metadata = _load_json(handle, registry.MIME_NEXT_METADATA)
                    applied = handle.read(registry.MIME_APPLIED)[0]
                    rebound_ref = _rebound_reference(prepared, applied, metadata, next_metadata)
                    rebound = dict(record, operation='mime-change', mime_recovery=rebound_ref, prune=None, uninstall=None,
                                   previous={'sha256': hashlib.sha256(source).hexdigest()})
                    source_valid = (previous['operation'] in ('update', 'prune')
                                    and hashlib.sha256(_json(rebound)).hexdigest() == record['previous']['sha256'])
                if not source_valid:
                    raise MimeRecoveryError('候補復元元の来歴が一致しません')
            expected = {registry.MIME_APPLIED: ref['applied_sha256'], registry.MIME_BEFORE: ref['before_sha256'],
                        registry.DESKTOP_PREPARE: metadata['desktop_prepare_sha256'],
                        registry.DESKTOP_METADATA: metadata['desktop_metadata_sha256']}
            if registry.MIME_DEFAULT_SOURCE in entries:
                expected[registry.MIME_DEFAULT_SOURCE] = hashlib.sha256(source).hexdigest()
            if ref['schema'] == 6:
                expected.update({registry.MIME_DEFAULT_APPLIED: ref['default_applied_sha256'],
                    registry.MIME_DEFAULT_PREPARE: ref['default_prepare_sha256'],
                    registry.MIME_DEFAULT_METADATA: ref['default_metadata_sha256'],
                    registry.MIME_NEXT_METADATA: ref['next_metadata_sha256']})
            for name, entry in entries.items():
                if name in expected:
                    valid = hashlib.sha256(entry[0]).hexdigest() == expected[name]
                elif name == registry.MIME_PREPARE:
                    valid = entry[0] == _json(prepared)
                else:
                    valid = entry == metadata_raw
                if not valid:
                    raise MimeRecoveryError('候補後処理の記録が変更されました')
            return entries
        check()
        if registry.PENDING in names:
            if handle.read(registry.PENDING)[0] != committed[0]:
                raise MimeRecoveryError('候補後処理の未完了記録が一致しません')
            handle.finalize_committed_cleanup()
        for name in order:
            if name not in remaining:
                continue
            entries = check()
            if name in {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}:
                handle.remove_desktop_record(name, entries[name])
            elif name not in registry.MIME_RECORDS:
                handle.remove_nested_mime_record(name, entries[name])
            else:
                handle.remove_mime(name, entries[name])
            remaining.remove(name)
    finally:
        if apps is not None:
            os.close(apps)
        os.close(config)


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
            installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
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


def _is_candidate_journal(handle):
    names = handle.mime_names()
    candidate_names = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA,
        registry.MIME_NEXT_METADATA, registry.MIME_DEFAULT_PREPARE,
        registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_METADATA, registry.MIME_DEFAULT_SOURCE,
        registry.MIME_REBIND, registry.MIME_OLD_METADATA}
    if candidate_names & names:
        return True
    if registry.MIME_METADATA in names:
        _raw, metadata = _load_json(handle, registry.MIME_METADATA)
        if isinstance(metadata, dict) and metadata.get('schema') == 3:
            return True
    if registry.COMMITTED in handle.names():
        layout = installation_paths.release_layout()
        record = installation_operation.parse(handle.read(registry.COMMITTED)[0], parent=layout.parent,
                                              forwarder_dir=layout.forwarder_dir)
        return isinstance(record.get('mime_recovery'), dict) and record['mime_recovery'].get('schema') == 6
    return False


def finalize_cleanup():
    _require_enabled()
    with registry.acquire(mime_recovery=True) as handle:
        if _is_candidate_journal(handle):
            _finalize_candidate_cleanup(handle)
        else:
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
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            if _read(config) != applied[0] or _file_identity(config) != identity:
                raise MimeRecoveryError('復元開始前の対象を確認できません')
            os.fsync(config)
            if (handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
                    or _read(config) != applied[0] or _file_identity(config) != identity):
                raise MimeRecoveryError('取消し中に対象または記録が変更されました')
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            handle.remove(registry.PENDING, pending)
        finally:
            os.close(config)


def _validate_experimental_guarded_ready(handle):
    """Validate only a completed guarded candidate or default state."""
    if not ALLOW_GUARD_EXPERIMENT:
        raise MimeRecoveryError('保護付き候補の実験は利用できません')
    names = handle.mime_names()
    if registry.MIME_GUARD_DEFAULT_UNDO_REPLACE in names:
        state = _observe_guarded_default_undo_replace(handle, allow_after_unrelated=True)
        if state != 'after-replace':
            raise MimeRecoveryError('保護付き既定解除が未完了です')
    elif registry.MIME_GUARD_DEFAULT_REPLACE in names:
        state = _observe_guarded_default_replace(handle, allow_after_unrelated=True)
        if state != 'after-replace':
            raise MimeRecoveryError('保護付き既定変更が未完了です')
    elif _observe_guarded_candidate_base(handle) != 'applied':
        raise MimeRecoveryError('保護付き候補登録が未完了です')


def _observe_guarded_maintenance_pending(handle, *, independent=False):
    """Read-only check of a guarded candidate and its pending maintenance record.

    This observes the pre-commit state only. It is not a permit to publish,
    delete, update an anchor, or resume a maintenance operation.
    With independent=True it does not validate the installed runtime; the
    caller must separately inspect the published runtime before any action.
    """
    if (type(independent) is not bool or not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery
            or handle.names() != {registry.COMMITTED, registry.PENDING}):
        raise MimeRecoveryError('保護付き候補の保守予定を観測できません')
    committed = handle.read(registry.COMMITTED)
    pending = handle.read(registry.PENDING)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}

    class CommittedView:
        def __getattr__(self, name):
            return getattr(handle, name)

        def names(self):
            if (handle.names() == {registry.COMMITTED, registry.PENDING}
                    and handle.read(registry.COMMITTED) == committed
                    and handle.read(registry.PENDING) == pending):
                return {registry.COMMITTED}
            return handle.names()

    layout = installation_paths.release_layout()
    kind = installation_operation.observe_maintenance_transition(
        committed[0], pending[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if _observe_guarded_candidate_base(CommittedView(), independent=independent) != 'applied':
        raise MimeRecoveryError('保守前の候補が未完成です')
    if (handle.names() != {registry.COMMITTED, registry.PENDING}
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
            or handle.mime_names() != names
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保護付き候補の保守予定の観測中に状態が変更されました')
    return kind


def _observe_active_default_maintenance_pending(handle):
    """Read an active-default maintenance plan without permitting any writes."""
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery or handle.names() != {registry.COMMITTED, registry.PENDING}
            or registry.MIME_GUARD_DEFAULT_REPLACE not in handle.mime_names()
            or handle.mime_names() & registry.MIME_GUARD_DEFAULT_UNDO_RECORDS):
        raise MimeRecoveryError('既定変更中の保守予定を観測できません')
    committed = handle.read(registry.COMMITTED)
    pending = handle.read(registry.PENDING)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    class CommittedView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            if (handle.names() == {registry.COMMITTED, registry.PENDING}
                    and handle.read(registry.COMMITTED) == committed and handle.read(registry.PENDING) == pending):
                return {registry.COMMITTED}
            return handle.names()
    layout = installation_paths.release_layout()
    kind = installation_operation.observe_maintenance_transition(
        committed[0], pending[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if (_observe_guarded_default_replace(CommittedView(), allow_after_unrelated=True) != 'after-replace'
            or handle.names() != {registry.COMMITTED, registry.PENDING}
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
            or handle.mime_names() != names or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('既定変更中の保守予定の観測中に状態が変更されました')
    return kind


def _active_default_maintenance_evidence(handle):
    """Describe a checked active-default plan; the record permits no writes."""
    kind = _observe_active_default_maintenance_pending(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed, pending = handle.read(registry.COMMITTED), handle.read(registry.PENDING)
    def reference(item):
        return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    value = {'schema': 1, 'kind': 'active-default-maintenance-observation', 'operation': kind,
             'authorizes_write': False, 'committed': reference(committed), 'pending': reference(pending),
             'records': {name: reference(item) for name, item in records.items()}}
    if (_observe_active_default_maintenance_pending(handle) != kind or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.PENDING) != pending
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('既定変更中の保守観測記録の作成中に状態が変更されました')
    return _json(value)


def _resume_active_default_maintenance_observation(handle):
    marker = registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION
    source = registry.MIME_ACTIVE_MAINTENANCE_SOURCE
    saved = handle.read(marker)
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker, source}
    evidence = json.loads(_active_default_maintenance_evidence(SourceView()))
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    if (snapshot[0] != handle.read(registry.COMMITTED)[0] or _json(evidence) != saved[0]
            or handle.read(source) != snapshot or handle.read(marker) != saved):
        raise MimeRecoveryError('既定変更中の保守観測記録が一致しません')
    return saved


def _stage_active_default_maintenance_observation(handle):
    marker = registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION
    source = registry.MIME_ACTIVE_MAINTENANCE_SOURCE
    if marker in handle.mime_names():
        return _resume_active_default_maintenance_observation(handle)
    if source in handle.mime_names():
        raise MimeRecoveryError('未完成の保守元記録があるため保全停止します')
    _active_default_maintenance_evidence(handle)
    committed = handle.read(registry.COMMITTED)
    handle.create(source, committed[0])
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {source}
    evidence = json.loads(_active_default_maintenance_evidence(SourceView()))
    if (snapshot[0] != committed[0] or handle.read(registry.COMMITTED) != committed
            or handle.read(source) != snapshot):
        raise MimeRecoveryError('保守元記録が変更されました')
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    serialized = _json(evidence)
    if len(serialized) > registry.MAX_RECORD_BYTES:
        raise MimeRecoveryError('保守予定の観測記録が上限を超えています')
    handle.create(marker, serialized)
    return _resume_active_default_maintenance_observation(handle)


def _cancel_active_default_maintenance_observation(handle):
    marker = registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION
    source = registry.MIME_ACTIVE_MAINTENANCE_SOURCE
    saved = _resume_active_default_maintenance_observation(handle)
    snapshot = handle.read(source)
    if (_resume_active_default_maintenance_observation(handle) != saved or handle.read(marker) != saved
            or handle.read(source) != snapshot):
        raise MimeRecoveryError('既定変更中の保守観測記録が変更されました')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    if handle.read(source) != snapshot:
        raise MimeRecoveryError('保守元記録が変更されました')
    os.unlink(source, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _observe_active_default_maintenance_committed(handle):
    """Compare a published operation with its saved source without authorizing cleanup."""
    marker = registry.MIME_ACTIVE_MAINTENANCE_OBSERVATION
    source_name = registry.MIME_ACTIVE_MAINTENANCE_SOURCE
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery
            or handle.names() not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING})):
        raise MimeRecoveryError('既定変更中の保守後記録を観測できません')
    raw, evidence = _load_json(handle, marker)
    fields = {'schema', 'kind', 'operation', 'authorizes_write', 'committed', 'pending',
              'records', 'source_snapshot'}
    if (not isinstance(evidence, dict) or set(evidence) != fields or raw[0] != _json(evidence)
            or type(evidence['schema']) is not int or evidence['schema'] != 1
            or evidence['kind'] != 'active-default-maintenance-observation'
            or evidence['authorizes_write'] is not False
            or not isinstance(evidence['committed'], dict)
            or set(evidence['committed']) != {'sha256', 'identity'}
            or not isinstance(evidence['pending'], dict)
            or set(evidence['pending']) != {'sha256', 'identity'}
            or not isinstance(evidence['records'], dict)):
        raise MimeRecoveryError('既定変更中の保守観測記録が不正です')
    def reference(item):
        return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    source, committed = handle.read(source_name), handle.read(registry.COMMITTED)
    old_identity = evidence['committed']['identity']
    names, mime_names = handle.names(), handle.mime_names()
    records = {name: handle.read(name) for name in mime_names - {marker, source_name}}
    pending = handle.read(registry.PENDING) if registry.PENDING in names else None
    if (not isinstance(old_identity, list) or len(old_identity) != 2
            or any(type(part) is not int or part < 0 for part in old_identity)
            or reference(source) != evidence['source_snapshot']
            or hashlib.sha256(source[0]).hexdigest() != evidence['committed']['sha256']
            or hashlib.sha256(committed[0]).hexdigest() != evidence['pending']['sha256']
            or (pending is not None and (reference(pending) != evidence['pending'] or pending[0] != committed[0]))
            or evidence['records'] != {name: reference(item) for name, item in records.items()}):
        raise MimeRecoveryError('既定変更中の保守前後の記録が一致しません')
    layout = installation_paths.release_layout()
    kind = installation_operation.observe_maintenance_transition(
        source[0], committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if kind != evidence['operation']:
        raise MimeRecoveryError('保守操作の種類が一致しません')
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            return {registry.COMMITTED}
        def mime_names(self):
            return handle.mime_names() - {marker, source_name}
        def read(self, name):
            return (source[0], old_identity) if name == registry.COMMITTED else handle.read(name)
    if _observe_guarded_default_replace(SourceView(), allow_after_unrelated=True, independent=True) != 'after-replace':
        raise MimeRecoveryError('保守前の既定変更が未完成です')
    if (handle.names() != names or handle.mime_names() != mime_names or handle.read(marker) != raw
            or handle.read(source_name) != source or handle.read(registry.COMMITTED) != committed
            or (pending is not None and handle.read(registry.PENDING) != pending)
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('既定変更中の保守後観測中に記録が変更されました')
    return kind


def _guarded_maintenance_evidence(handle, *, independent=False):
    """Snapshot a checked pre-commit state; the result permits no writes."""
    if registry.MIME_GUARD_MAINTENANCE_OBSERVATION in handle.mime_names():
        raise MimeRecoveryError('保守予定の観測記録が既にあります')
    kind = _observe_guarded_maintenance_pending(handle, independent=independent)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed, pending = handle.read(registry.COMMITTED), handle.read(registry.PENDING)
    def reference(item):
        return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    evidence = {'schema': 1, 'kind': 'guarded-maintenance-observation',
                'operation': kind, 'authorizes_write': False,
                'committed': reference(committed), 'pending': reference(pending),
                'records': {name: reference(item) for name, item in records.items()}}
    if (_observe_guarded_maintenance_pending(handle, independent=independent) != kind
            or handle.mime_names() != names or handle.read(registry.COMMITTED) != committed
            or handle.read(registry.PENDING) != pending
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保守予定の観測記録中に状態が変更されました')
    return _json(evidence)


def _resume_guarded_maintenance_observation(handle, *, independent=False):
    """Revalidate an intact observation; never permit maintenance writes."""
    marker = registry.MIME_GUARD_MAINTENANCE_OBSERVATION
    source = registry.MIME_GUARD_MAINTENANCE_SOURCE
    raw, value = _load_json(handle, marker)
    if not isinstance(value, dict) or value.get('authorizes_write') is not False:
        raise MimeRecoveryError('保守予定の観測記録が不正です')
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)

        def mime_names(self):
            return handle.mime_names() - {marker, source}
    evidence = json.loads(_guarded_maintenance_evidence(SourceView(), independent=independent))
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    if (snapshot[0] != handle.read(registry.COMMITTED)[0] or _json(evidence) != raw[0]
            or handle.read(source) != snapshot or handle.read(marker) != raw):
        raise MimeRecoveryError('保守予定の観測記録または対象が変更されました')
    return value


def _stage_guarded_maintenance_observation(handle):
    marker = registry.MIME_GUARD_MAINTENANCE_OBSERVATION
    source = registry.MIME_GUARD_MAINTENANCE_SOURCE
    if marker in handle.mime_names():
        return _resume_guarded_maintenance_observation(handle)
    if source in handle.mime_names():
        raise MimeRecoveryError('未完成の保守元記録があるため保全停止します')
    _guarded_maintenance_evidence(handle)
    committed = handle.read(registry.COMMITTED)
    handle.create(source, committed[0])
    snapshot = handle.read(source)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)

        def mime_names(self):
            return handle.mime_names() - {source}
    evidence = json.loads(_guarded_maintenance_evidence(SourceView()))
    if (snapshot[0] != committed[0] or handle.read(registry.COMMITTED) != committed
            or handle.read(source) != snapshot):
        raise MimeRecoveryError('保守元記録が変更されました')
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    serialized = _json(evidence)
    if len(serialized) > registry.MAX_RECORD_BYTES:
        raise MimeRecoveryError('保守予定の観測記録が上限を超えています')
    handle.create(marker, serialized)
    return _resume_guarded_maintenance_observation(handle)


def _resume_repeat_maintenance_observation(handle, *, independent=False):
    """Recheck a non-authorizing repeat-maintenance observation and both sources."""
    marker = registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
    source = registry.MIME_REPEAT_MAINTENANCE_SOURCE
    raw = handle.read(marker)
    snapshot = handle.read(source)
    class OriginalView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {marker, source}
    view = OriginalView()
    anchors = view.mime_names() & registry.MIME_GUARD_ANCHORS
    if len(anchors) != 1:
        raise MimeRecoveryError('反復保守前の候補記録を特定できません')
    evidence = json.loads(_guarded_maintenance_evidence(view, independent=independent))
    anchor_name = next(iter(anchors))
    anchor_raw, anchor = _load_json(view, anchor_name)
    if anchor['schema'] != 2 or registry.MIME_GUARD_MAINTENANCE_SOURCE not in anchor['base_records']:
        raise MimeRecoveryError('反復保守前の来歴が一致しません')
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    if (snapshot[0] != handle.read(registry.COMMITTED)[0] or _json(evidence) != raw[0]
            or handle.read(source) != snapshot or handle.read(marker) != raw
            or handle.read(anchor_name) != anchor_raw):
        raise MimeRecoveryError('反復保守の観測記録または対象が変更されました')
    return evidence


def _stage_repeat_maintenance_observation(handle):
    """Record a repeat plan for inspection only, keeping the original source intact."""
    marker = registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
    source = registry.MIME_REPEAT_MAINTENANCE_SOURCE
    names = handle.mime_names()
    if marker in names:
        return _resume_repeat_maintenance_observation(handle)
    if source in names:
        raise MimeRecoveryError('未完成の反復保守元記録があるため保全停止します')
    anchors = names & registry.MIME_GUARD_ANCHORS
    if len(anchors) != 1:
        raise MimeRecoveryError('反復保守前の候補記録を特定できません')
    _guarded_maintenance_evidence(handle)
    anchor_name = next(iter(anchors))
    anchor_raw, anchor = _load_json(handle, anchor_name)
    if anchor['schema'] != 2 or registry.MIME_GUARD_MAINTENANCE_SOURCE not in anchor['base_records']:
        raise MimeRecoveryError('反復保守前の来歴が一致しません')
    committed = handle.read(registry.COMMITTED)
    handle.create(source, committed[0])
    snapshot = handle.read(source)
    class OriginalView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {source}
    evidence = json.loads(_guarded_maintenance_evidence(OriginalView()))
    if (snapshot[0] != committed[0] or handle.read(registry.COMMITTED) != committed
            or handle.read(source) != snapshot or handle.read(anchor_name) != anchor_raw):
        raise MimeRecoveryError('反復保守元記録が変更されました')
    evidence['source_snapshot'] = {'sha256': hashlib.sha256(snapshot[0]).hexdigest(),
                                   'identity': snapshot[1]}
    serialized = _json(evidence)
    if len(serialized) > registry.MAX_RECORD_BYTES:
        raise MimeRecoveryError('反復保守の観測記録が上限を超えています')
    handle.create(marker, serialized)
    return _resume_repeat_maintenance_observation(handle)


def _cancel_repeat_maintenance_observation(handle):
    marker = registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
    source = registry.MIME_REPEAT_MAINTENANCE_SOURCE
    _resume_repeat_maintenance_observation(handle)
    raw, snapshot = handle.read(marker), handle.read(source)
    _resume_repeat_maintenance_observation(handle)
    if handle.read(marker) != raw or handle.read(source) != snapshot:
        raise MimeRecoveryError('反復保守の観測記録が変更されました')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    if handle.read(source) != snapshot:
        raise MimeRecoveryError('反復保守元記録が変更されました')
    os.unlink(source, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _cancel_guarded_maintenance_observation(handle):
    marker = registry.MIME_GUARD_MAINTENANCE_OBSERVATION
    source = registry.MIME_GUARD_MAINTENANCE_SOURCE
    _resume_guarded_maintenance_observation(handle)
    raw = handle.read(marker)
    snapshot = handle.read(source)
    _resume_guarded_maintenance_observation(handle)
    if handle.read(marker) != raw or handle.read(source) != snapshot:
        raise MimeRecoveryError('保守予定の観測記録が変更されました')
    os.unlink(marker, dir_fd=handle.registry)
    os.fsync(handle.registry)
    if handle.read(source) != snapshot:
        raise MimeRecoveryError('保守元記録が変更されました')
    os.unlink(source, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _observe_guarded_maintenance_committed(handle, *, _repeat=False):
    """Observe a published record against the saved source, without permitting cleanup.

    Runtime and retained-version ownership still require separate validation;
    this observation is not an update/prune completion or recovery decision.
    """
    if type(_repeat) is not bool:
        raise MimeRecoveryError('保守後の観測種別が不正です')
    marker, source_name = ((registry.MIME_REPEAT_MAINTENANCE_OBSERVATION,
                            registry.MIME_REPEAT_MAINTENANCE_SOURCE) if _repeat else
                           (registry.MIME_GUARD_MAINTENANCE_OBSERVATION,
                            registry.MIME_GUARD_MAINTENANCE_SOURCE))
    if (not ALLOW_GUARD_EXPERIMENT or not handle.exclusive or not handle.mime_recovery
            or not handle.mime_merge_recovery
            or handle.names() not in ({registry.COMMITTED}, {registry.COMMITTED, registry.PENDING})):
        raise MimeRecoveryError('保守後の確定記録を観測できません')
    raw, evidence = _load_json(handle, marker)
    fields = {'schema', 'kind', 'operation', 'authorizes_write', 'committed', 'pending',
              'records', 'source_snapshot'}
    if (not isinstance(evidence, dict) or set(evidence) != fields or raw[0] != _json(evidence)
            or type(evidence['schema']) is not int or evidence['schema'] != 1
            or evidence['kind'] != 'guarded-maintenance-observation'
            or evidence['authorizes_write'] is not False
            or not isinstance(evidence['committed'], dict)
            or set(evidence['committed']) != {'sha256', 'identity'}
            or not isinstance(evidence['pending'], dict)
            or set(evidence['pending']) != {'sha256', 'identity'}
            or not isinstance(evidence['records'], dict)):
        raise MimeRecoveryError('保守後の観測記録が不正です')
    def reference(item):
        return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
    source, committed = handle.read(source_name), handle.read(registry.COMMITTED)
    old_identity = evidence['committed']['identity']
    names, mime_names = handle.names(), handle.mime_names()
    base_names = mime_names - {marker, source_name}
    records = {name: handle.read(name) for name in base_names}
    pending = handle.read(registry.PENDING) if registry.PENDING in names else None
    if (not isinstance(old_identity, list) or len(old_identity) != 2
            or any(type(part) is not int or part < 0 for part in old_identity)
            or reference(source) != evidence['source_snapshot']
            or hashlib.sha256(source[0]).hexdigest() != evidence['committed']['sha256']
            or hashlib.sha256(committed[0]).hexdigest() != evidence['pending']['sha256']
            or (pending is not None and (reference(pending) != evidence['pending'] or pending[0] != committed[0]))
            or evidence['records'] != {name: reference(item) for name, item in records.items()}):
        raise MimeRecoveryError('保守前後の記録または対象が一致しません')
    layout = installation_paths.release_layout()
    kind = installation_operation.observe_maintenance_transition(
        source[0], committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    if kind != evidence['operation']:
        raise MimeRecoveryError('保守操作の種類が一致しません')

    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)

        def names(self):
            return {registry.COMMITTED}

        def mime_names(self):
            return handle.mime_names() - {marker, source_name}

        def read(self, name):
            if name == registry.COMMITTED:
                return source[0], old_identity
            return handle.read(name)

    if _observe_guarded_candidate_base(SourceView(), independent=True) != 'applied':
        raise MimeRecoveryError('保守前の候補が未完成です')
    if (handle.names() != names or handle.mime_names() != mime_names
            or handle.read(marker) != raw or handle.read(source_name) != source
            or handle.read(registry.COMMITTED) != committed
            or (pending is not None and handle.read(registry.PENDING) != pending)
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('保守後の観測中に記録が変更されました')
    return kind


def validate_for_launch(handle, *, _independent=False):
    """Read-only validation of a complete active journal under the held lock."""
    candidate_names = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    nested_names = candidate_names | {registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                                      registry.MIME_DEFAULT_METADATA}
    rebound_names = nested_names | {registry.MIME_NEXT_METADATA}
    rebound_source_names = rebound_names | {registry.MIME_DEFAULT_SOURCE}
    names = handle.mime_names()
    if handle.names() != {registry.COMMITTED} or names not in (registry.MIME_RECORDS, candidate_names,
                                                               nested_names, rebound_names, rebound_source_names):
        raise MimeRecoveryError('MIME復旧記録が未完了です')
    _committed, record = _record(handle)
    if record['operation'] not in ('mime-change', 'update', 'prune'):
        raise MimeRecoveryError('確定記録がMIME変更を参照していません')
    if names in (rebound_names, rebound_source_names):
        try:
            state = _load_rebound_state(handle)
        except ValueError as error:
            raise MimeRecoveryError(f'復元済みの候補を検証できません: {error}') from error
        if state[4]['schema'] != 3:
            raise MimeRecoveryError('候補と復元後の記録が一致しません')
        _check_environment(state[4])
        return
    if names == nested_names:
        try:
            state = _load_committed_nested_default(handle)
        except ValueError as error:
            raise MimeRecoveryError(f'既定変更の候補を検証できません: {error}') from error
        if state[4]['schema'] != 3:
            raise MimeRecoveryError('候補と既定変更の記録が一致しません')
        _check_environment(state[4])
        return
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
    if (prepared['schema'] == 3) != (names == candidate_names):
        raise MimeRecoveryError('候補とMIME復旧記録が一致しません')
    if prepared['schema'] == 3:
        import candidate_desktop
        _verify_candidate_association_planned(None if prepared['before_absent'] else _snapshot[0], applied[0])
        try:
            candidate_desktop._validate_candidate(handle, after_config=applied[0], after_identity=identity,
                                                   metadata_ready=True, active=True, verify_gio=False,
                                                   independent=_independent)
        except candidate_desktop.CandidateDesktopError as error:
            raise MimeRecoveryError(f'候補を検証できません: {error}') from error
    config = installation_paths.open_xdg_directory(prepared['target_directory'])
    try:
        _reject_temporaries(config)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
    finally:
        os.close(config)


def _preview_candidate_restoration(handle):
    """Read a candidate restoration proposal; never authorize or perform writes.

    This does not decide whether a changed default, precedence source, candidate
    removal, or a non-cooperating writer is safe. It does not make the result
    durable and must not be used as a substitute for a journalled transition.
    """
    import candidate_desktop
    if handle.names() != {registry.COMMITTED}:
        raise MimeRecoveryError('候補復元の操作記録が未完了です')
    names = handle.mime_names()
    snapshots = {name: handle.read(name) for name in names}
    committed, record = _record(handle)
    reference = record.get('mime_recovery')
    if (record['operation'] not in ('mime-change', 'update', 'prune')
            or not isinstance(reference, dict) or reference.get('schema') not in (2, 4, 7)):
        raise MimeRecoveryError('候補復元の確定記録が未対応です')
    prepare, before, prepared = _prepared(handle)
    if prepared['schema'] != 3:
        raise MimeRecoveryError('候補の復元記録ではありません')
    _check_environment(prepared)
    applied = handle.read(registry.MIME_APPLIED)
    original = None if prepared['before_absent'] else before[0]
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config)
        current = _read(config)
        if current is None:
            raise MimeRecoveryError('候補の設定ファイルが見つかりません')
        identity = _file_identity(config)
        if _read(config) != current or _file_identity(config) != identity:
            raise MimeRecoveryError('候補の設定が読取り中に変更されました')
        try:
            proposal = plan_candidate_restoration(original, applied[0], current, DESKTOP_ID)
        except MimePlanError as error:
            raise MimeRecoveryError(f'候補復元の計画を作成できません: {error}') from error
        if reference['schema'] in (4, 7):
            _load_rebound_state(handle, candidate_config=current, candidate_identity=identity)
        else:
            metadata_raw, metadata = _load_json(handle, registry.MIME_METADATA)
            saved_identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
            if (metadata_raw[0] != _json(metadata)
                    or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                        applied_identity=saved_identity, planned=True)
                    or reference != _reference(metadata)):
                raise MimeRecoveryError('候補の復旧記録が一致しません')
            candidate_desktop._validate_candidate(handle, after_config=current, after_identity=identity,
                metadata_ready=True, active=True, verify_gio=False, independent=True)
        if (handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or handle.read(registry.MIME_PREPARE) != prepare
                or handle.read(registry.MIME_BEFORE) != before
                or any(handle.read(name) != value for name, value in snapshots.items())
                or _read(config) != current or _file_identity(config) != identity):
            raise MimeRecoveryError('候補復元の診断中に設定または記録が変更されました')
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        return proposal
    except (OSError, candidate_desktop.CandidateDesktopError,
            installation_paths.InstallationPathError, registry.RegistryError) as error:
        raise MimeRecoveryError(f'候補復元を診断できません: {error}') from error
    finally:
        os.close(config)


def _candidate_restoration_evidence(handle):
    """Build, but do not persist or apply, a bound candidate restoration draft.

    This is not an operation record or authorization. A future transition must
    persist its own durable evidence and revalidate all safety conditions.
    """
    proposal = _preview_candidate_restoration(handle)
    if proposal.status != 'restore-target' or not isinstance(proposal.content, bytes):
        raise MimeRecoveryError('候補復元の対象に競合があるため記録案を作成できません')
    names = handle.mime_names()
    snapshots = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    _, _, prepared = _prepared(handle)
    _check_environment(prepared)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        current = _read(config)
        if current is None:
            raise MimeRecoveryError('候補の設定ファイルが見つかりません')
        identity = _file_identity(config)
        parent = os.fstat(config)
        if (_preview_candidate_restoration(handle) != proposal
                or _read(config) != current or _file_identity(config) != identity
                or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != value for name, value in snapshots.items())):
            raise MimeRecoveryError('復元記録案の作成中に設定または記録が変更されました')
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        evidence = {'schema': 1, 'kind': 'candidate-restoration-draft',
                    'authorizes_write': False, 'target_directory': prepared['target_directory'],
                    'environment': prepared['environment'],
                    'parent_identity': [parent.st_dev, parent.st_ino], 'current_identity': identity,
                    'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                    'committed_identity': committed[1],
                    'record_sha256': {name: hashlib.sha256(item[0]).hexdigest()
                                      for name, item in sorted(snapshots.items())},
                    'record_identity': {name: item[1] for name, item in sorted(snapshots.items())},
                    'current_sha256': hashlib.sha256(current).hexdigest(),
                    'restored_sha256': hashlib.sha256(proposal.content).hexdigest(),
                    'before_absent': prepared['before_absent']}
        return _json(evidence), current, proposal.content
    except (OSError, installation_paths.InstallationPathError, registry.RegistryError) as error:
        raise MimeRecoveryError(f'候補復元の記録案を作成できません: {error}') from error
    finally:
        os.close(config)


def _stage_candidate_restoration_evidence(handle):
    """Persist a non-authorizing draft; applying or recovering it is not enabled.

    Incomplete evidence is retained and blocks ordinary operations. This
    private primitive is not connected to a user command.
    """
    if not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('MIME復元計画には専用の排他ロックが必要です')
    existing = handle.mime_names()
    if existing & registry.MIME_MERGE_RECORDS:
        raise MimeRecoveryError('復元計画の記録が既に存在します')
    evidence, current, restored = _candidate_restoration_evidence(handle)
    value = json.loads(evidence)
    if (value.get('authorizes_write') is not False
            or value.get('current_sha256') != hashlib.sha256(current).hexdigest()
            or value.get('restored_sha256') != hashlib.sha256(restored).hexdigest()):
        raise MimeRecoveryError('復元計画の記録案が一致しません')
    handle.create(registry.MIME_MERGE_INTENT, evidence)
    handle.create(registry.MIME_MERGE_CURRENT, current)
    handle.create(registry.MIME_MERGE_RESTORED, restored)
    if (handle.mime_names() != existing | registry.MIME_MERGE_DRAFT_RECORDS
            or handle.read(registry.MIME_MERGE_INTENT)[0] != evidence
            or handle.read(registry.MIME_MERGE_CURRENT)[0] != current
            or handle.read(registry.MIME_MERGE_RESTORED)[0] != restored):
        raise MimeRecoveryError('復元計画の記録が変更されました')
    if (handle.names() != {registry.COMMITTED}
            or hashlib.sha256(handle.read(registry.COMMITTED)[0]).hexdigest() != value['committed_sha256']
            or handle.read(registry.COMMITTED)[1] != value['committed_identity']
            or {name: hashlib.sha256(handle.read(name)[0]).hexdigest() for name in existing}
            != value['record_sha256']
            or {name: handle.read(name)[1] for name in existing} != value['record_identity']
            or _environment() != value['environment']):
        raise MimeRecoveryError('復元前の記録または環境が変更されました')
    config = _open_target(value['target_directory'])
    try:
        info = os.fstat(config)
        if ([info.st_dev, info.st_ino] != value['parent_identity']
                or _read(config) != current or _file_identity(config) != value['current_identity']):
            raise MimeRecoveryError('復元前の設定が変更されました')
        installation_paths.verify_xdg_directory_path(value['target_directory'], config)
    finally:
        os.close(config)
    return evidence, current, restored


def _validate_staged_candidate_restoration_evidence(handle):
    """Recheck a complete staged draft without changing it or authorizing use."""
    if not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('MIME復元計画の専用ロックが必要です')
    names = handle.mime_names()
    if (not registry.MIME_MERGE_DRAFT_RECORDS <= names
            or names & (registry.MIME_RETIRED_ALL_RECORDS |
                        {registry.MIME_MERGE_CLEANUP, registry.MIME_REMOVE_INTENT, registry.MIME_REMOVE_ACTIVE})):
        raise MimeRecoveryError('MIME復元計画の記録が揃っていません')
    staged = {name: handle.read(name) for name in registry.MIME_MERGE_DRAFT_RECORDS}
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_MERGE_RECORDS
    fresh = _candidate_restoration_evidence(SourceView())
    if (staged[registry.MIME_MERGE_INTENT][0] != fresh[0]
            or staged[registry.MIME_MERGE_CURRENT][0] != fresh[1]
            or staged[registry.MIME_MERGE_RESTORED][0] != fresh[2]
            or handle.mime_names() != names
            or any(handle.read(name) != value for name, value in staged.items())):
        raise MimeRecoveryError('MIME復元計画と現在の設定または記録が一致しません')
    return fresh


def _observe_candidate_removal_intent(handle, *, allow_retired_unrelated=False, allowed_temporary=None):
    """Inspect a removal-intent snapshot; this never authorizes removal or recovery.

    An absent candidate is an observation, not proof that Dpane removed it.
    Any changed evidence or target is retained for investigation.
    """
    import candidate_default_probe
    import candidate_desktop
    if not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('候補撤去の確認には専用ロックが必要です')
    raw, value = _load_json(handle, registry.MIME_REMOVE_INTENT)
    fields = {'schema', 'kind', 'authorizes_write', 'draft_sha256', 'draft_identity',
              'records', 'committed_sha256', 'committed_identity', 'environment',
              'target_directory', 'parent_identity', 'current_identity', 'current_sha256',
              'desktop_directory', 'desktop_parent_identity', 'candidate_identity',
              'candidate_sha256', 'effective_id', 'retired_name'}
    if (not isinstance(value, dict) or set(value) != fields or raw[0] != _json(value)
            or type(value['schema']) is not int or value['schema'] != 1
            or value['kind'] != 'candidate-removal-observation'
            or value['authorizes_write'] is not False
            or not isinstance(value['records'], dict)
            or not isinstance(value['draft_sha256'], dict)
            or not isinstance(value['draft_identity'], dict)):
        raise MimeRecoveryError('候補撤去の準備記録が不正です')
    expected_names = set(value['records']) | registry.MIME_MERGE_DRAFT_RECORDS | {registry.MIME_REMOVE_INTENT}
    if (set(value['records']) & registry.MIME_MERGE_RECORDS
            or set(value['draft_sha256']) != registry.MIME_MERGE_DRAFT_RECORDS
            or set(value['draft_identity']) != registry.MIME_MERGE_DRAFT_RECORDS
            or handle.names() != {registry.COMMITTED} or handle.mime_names() != expected_names):
        raise MimeRecoveryError('候補撤去の記録集合が一致しません')
    committed = handle.read(registry.COMMITTED)
    records = {name: handle.read(name) for name in value['records']}
    draft = {name: handle.read(name) for name in registry.MIME_MERGE_DRAFT_RECORDS}
    if (hashlib.sha256(committed[0]).hexdigest() != value['committed_sha256']
            or committed[1] != value['committed_identity']
            or {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                for name, item in records.items()} != value['records']
            or {name: hashlib.sha256(item[0]).hexdigest() for name, item in draft.items()}
                != value['draft_sha256']
            or {name: item[1] for name, item in draft.items()} != value['draft_identity']):
        raise MimeRecoveryError('候補撤去の基礎記録が変更されました')
    try:
        draft_value = json.loads(draft[registry.MIME_MERGE_INTENT][0])
        desktop_plan = json.loads(records[registry.DESKTOP_PREPARE][0])
        desktop_metadata = json.loads(records[registry.DESKTOP_METADATA][0])
        observation = desktop_plan['observation']
        if (draft_value['environment'] != value['environment']
                or draft_value['target_directory'] != value['target_directory']
                or draft_value['parent_identity'] != value['parent_identity']
                or draft_value['current_identity'] != value['current_identity']
                or draft_value['current_sha256'] != value['current_sha256']
                or observation['desktop_directory'] != value['desktop_directory']
                or observation['desktop_parent_identity'] != value['desktop_parent_identity']
                or observation['effective_id'] != value['effective_id']
                or desktop_plan['candidate_sha256'] != value['candidate_sha256']
                or desktop_metadata['identity'] != value['candidate_identity']):
            raise MimeRecoveryError('候補撤去の準備記録と基礎記録が一致しません')
    except (KeyError, TypeError, ValueError) as error:
        raise MimeRecoveryError('候補撤去の基礎記録が不正です') from error
    if _environment() != value['environment']:
        raise MimeRecoveryError('候補撤去のXDG環境が変更されました')
    config = _open_target(value['target_directory'])
    apps = None
    try:
        apps = installation_paths.open_xdg_directory(value['desktop_directory'])
        def check():
            current = _read(config)
            if (_environment() != value['environment']
                    or [os.fstat(config).st_dev, os.fstat(config).st_ino] != value['parent_identity']
                    or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != value['desktop_parent_identity']
                    or _file_identity(config) != value['current_identity']):
                raise MimeRecoveryError('候補撤去の設定または親が変更されました')
            installation_paths.verify_xdg_directory_path(value['target_directory'], config)
            installation_paths.verify_xdg_directory_path(value['desktop_directory'], apps)
            _reject_temporaries(config, allowed=allowed_temporary)
            candidate_default_probe._desktop_sources_absent(
                config, (value['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
            state = candidate_desktop._observe_retired_candidate(
                apps, DESKTOP_ID, value['retired_name'], value['candidate_identity'], value['candidate_sha256'])
            if current != draft[registry.MIME_MERGE_CURRENT][0]:
                if not allow_retired_unrelated or state != 'retired':
                    raise MimeRecoveryError('候補撤去後の設定が変更されました')
                _, before, prepared = _prepared(handle)
                original = None if prepared['before_absent'] else before[0]
                proposal = plan_candidate_restoration(original, records[registry.MIME_APPLIED][0], current,
                                                      DESKTOP_ID)
                if proposal.status != 'restore-target' or not isinstance(proposal.content, bytes):
                    raise MimeRecoveryError('候補撤去後の復元対象が競合しています')
            return state, current
        state, current = check()
        if (candidate_default_probe._query_effective() != value['effective_id']
                or not candidate_default_probe.candidate_preflight(
                    current, value['effective_id'], DESKTOP_ID)):
            raise MimeRecoveryError('候補撤去の実効既定または保護を確認できません')
        if state == 'retired' and DESKTOP_ID in candidate_default_probe._query_associated():
            raise MimeRecoveryError('退避後もGIOが候補を認識しています')
        if (check() != (state, current) or candidate_default_probe._query_effective() != value['effective_id']
                or handle.names() != {registry.COMMITTED}
                or handle.mime_names() != expected_names or handle.read(registry.COMMITTED) != committed
                or handle.read(registry.MIME_REMOVE_INTENT) != raw
                or any(handle.read(name) != item for name, item in {**records, **draft}.items())):
            raise MimeRecoveryError('候補撤去の確認中に対象または記録が変更されました')
        return state
    except (OSError, installation_paths.InstallationPathError,
            candidate_desktop.CandidateDesktopError, candidate_default_probe.CandidateProbeError,
            MimePlanError) as error:
        raise MimeRecoveryError(f'候補撤去を確認できません: {error}') from error
    finally:
        if apps is not None:
            os.close(apps)
        os.close(config)


def _stage_candidate_removal_intent(handle):
    """Record a non-authorizing removal observation; never remove the candidate."""
    if not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('候補撤去の準備には専用の排他ロックが必要です')
    _validate_staged_candidate_restoration_evidence(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names - registry.MIME_MERGE_RECORDS}
    draft = {name: handle.read(name) for name in registry.MIME_MERGE_DRAFT_RECORDS}
    committed = handle.read(registry.COMMITTED)
    draft_value = json.loads(draft[registry.MIME_MERGE_INTENT][0])
    desktop_plan = json.loads(records[registry.DESKTOP_PREPARE][0])
    desktop_metadata = json.loads(records[registry.DESKTOP_METADATA][0])
    observation = desktop_plan['observation']
    value = {'schema': 1, 'kind': 'candidate-removal-observation', 'authorizes_write': False,
             'draft_sha256': {name: hashlib.sha256(item[0]).hexdigest() for name, item in draft.items()},
             'draft_identity': {name: item[1] for name, item in draft.items()},
             'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                         for name, item in records.items()},
             'committed_sha256': hashlib.sha256(committed[0]).hexdigest(), 'committed_identity': committed[1],
             'environment': draft_value['environment'], 'target_directory': draft_value['target_directory'],
             'parent_identity': draft_value['parent_identity'], 'current_identity': draft_value['current_identity'],
             'current_sha256': draft_value['current_sha256'], 'desktop_directory': observation['desktop_directory'],
             'desktop_parent_identity': observation['desktop_parent_identity'],
             'candidate_identity': desktop_metadata['identity'], 'candidate_sha256': desktop_plan['candidate_sha256'],
             'effective_id': observation['effective_id'], 'retired_name': '.dpane-retired-' + secrets.token_hex(16)}
    _validate_staged_candidate_restoration_evidence(handle)
    handle.create(registry.MIME_REMOVE_INTENT, _json(value))
    if _observe_candidate_removal_intent(handle) != 'present':
        raise MimeRecoveryError('候補撤去の準備後に候補が見つかりません')
    return handle.read(registry.MIME_REMOVE_INTENT)


def _cancel_candidate_removal_intent(handle):
    """Cancel only an intact, still-present observation; missing is ambiguous."""
    if not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('候補撤去の取消しには専用の排他ロックが必要です')
    raw = handle.read(registry.MIME_REMOVE_INTENT)
    if _observe_candidate_removal_intent(handle) != 'present':
        raise MimeRecoveryError('候補が不在のため撤去の準備を取消せません')
    if handle.read(registry.MIME_REMOVE_INTENT) != raw:
        raise MimeRecoveryError('候補撤去の準備記録が変更されました')
    os.unlink(registry.MIME_REMOVE_INTENT, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _experimental_candidate_removal_state(handle, *, allow_retired_unrelated=False, allowed_temporary=None):
    """Validate both records and observe a test-only candidate removal stage."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補撤去実験は利用できません')
    if registry.MIME_REMOVE_ACTIVE not in handle.mime_names():
        raise MimeRecoveryError('候補撤去の実験記録がありません')
    active_raw, active = _load_json(handle, registry.MIME_REMOVE_ACTIVE)
    intent = handle.read(registry.MIME_REMOVE_INTENT)
    expected = {'schema': 1, 'kind': 'candidate-removal-experiment',
                'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                'authorizes_candidate_unlink': True}
    if active != expected or active_raw[0] != _json(expected):
        raise MimeRecoveryError('候補撤去の実験記録が一致しません')
    class IntentView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_REMOVE_ACTIVE}
    state = _observe_candidate_removal_intent(IntentView(), allow_retired_unrelated=allow_retired_unrelated,
                                              allowed_temporary=allowed_temporary)
    if (handle.read(registry.MIME_REMOVE_INTENT) != intent
            or handle.read(registry.MIME_REMOVE_ACTIVE) != active_raw):
        raise MimeRecoveryError('候補撤去の実験記録が変更されました')
    return state


def _preview_experimental_retired_restoration(handle, *, allowed_temporary=None):
    """Read a fresh target-key plan after retirement; never authorize writes."""
    if _experimental_candidate_removal_state(handle, allow_retired_unrelated=True,
                                             allowed_temporary=allowed_temporary) != 'retired':
        raise MimeRecoveryError('候補が退避されていないため復元案を作成できません')
    _, before, prepared = _prepared(handle)
    applied = handle.read(registry.MIME_APPLIED)
    original = None if prepared['before_absent'] else before[0]
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        current = _read(config)
        identity = _file_identity(config)
        proposal = plan_candidate_restoration(original, applied[0], current, DESKTOP_ID)
        if (proposal.status != 'restore-target' or not isinstance(proposal.content, bytes)
                or _experimental_candidate_removal_state(handle, allow_retired_unrelated=True,
                                                          allowed_temporary=allowed_temporary) != 'retired'
                or _read(config) != current or _file_identity(config) != identity):
            raise MimeRecoveryError('候補退避後の復元案または設定が変更されました')
        return proposal
    except (OSError, MimePlanError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'候補退避後の復元案を作成できません: {error}') from error
    finally:
        os.close(config)


def _experimental_retired_plan_evidence(handle, *, allowed_temporary=None):
    """Build an authenticated, non-authorizing plan for an isolated experiment."""
    proposal = _preview_experimental_retired_restoration(handle, allowed_temporary=allowed_temporary)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        current = _read(config)
        identity = _file_identity(config)
        if (not isinstance(current, bytes)
                or _preview_experimental_retired_restoration(handle, allowed_temporary=allowed_temporary) != proposal
                or _read(config) != current or _file_identity(config) != identity
                or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
                or handle.read(registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())):
            raise MimeRecoveryError('候補退避後の復元案または記録が変更されました')
        value = {'schema': 1, 'kind': 'retired-restoration-draft', 'authorizes_write': False,
                 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                 'committed_identity': committed[1],
                 'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in records.items()},
                 'current_identity': identity, 'current_sha256': hashlib.sha256(current).hexdigest(),
                 'restored_sha256': hashlib.sha256(proposal.content).hexdigest()}
        return _json(value), current, proposal.content
    finally:
        os.close(config)


def _stage_experimental_retired_plan(handle):
    """Save a non-authorizing post-retirement plan; it cannot apply settings."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補退避後の復元案は利用できません')
    names = handle.mime_names()
    if names & registry.MIME_RETIRED_ALL_RECORDS:
        raise MimeRecoveryError('候補退避後の復元案が既にあります')
    evidence, _, _ = _experimental_retired_plan_evidence(handle)
    handle.create(registry.MIME_RETIRED_PLAN, evidence)
    return _resume_experimental_retired_plan(handle)


def _resume_experimental_retired_plan(handle):
    """Complete only an unchanged, prefix-ordered non-authorizing draft."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補退避後の復元案は利用できません')
    if registry.MIME_RETIRED_CANCEL in handle.mime_names():
        raise MimeRecoveryError('候補退避後の復元案を取消し中です')
    order = (registry.MIME_RETIRED_PLAN, registry.MIME_RETIRED_CURRENT, registry.MIME_RETIRED_RESTORED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_RETIRED_PLAN_RECORDS
    initial = handle.mime_names() & registry.MIME_RETIRED_PLAN_RECORDS
    possible = [set(order[:index]) for index in range(1, len(order) + 1)]
    if initial not in possible:
        raise MimeRecoveryError('候補退避後の復元案の作成順序が一致しません')
    for index in range(len(initial), len(order) + 1):
        names = handle.mime_names()
        present = names & registry.MIME_RETIRED_PLAN_RECORDS
        if present != set(order[:index]):
            raise MimeRecoveryError('候補退避後の復元案の作成順序が一致しません')
        staged = {name: handle.read(name) for name in present}
        fresh = _experimental_retired_plan_evidence(SourceView())
        if (any(staged[name][0] != fresh[position] for position, name in enumerate(order[:index]))
                or handle.mime_names() != names
                or any(handle.read(name) != item for name, item in staged.items())):
            raise MimeRecoveryError('候補退避後の復元案と現在の状態が一致しません')
        if index < len(order):
            handle.create(order[index], fresh[index])
    return _validate_experimental_retired_plan(handle)


def _validate_experimental_retired_plan(handle, *, allowed_temporary=None):
    """Recheck a complete draft; incomplete or changed records are retained."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.mime_recovery
            or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補退避後の復元案は利用できません')
    names = handle.mime_names()
    if not registry.MIME_RETIRED_PLAN_RECORDS <= names or registry.MIME_RETIRED_CANCEL in names:
        raise MimeRecoveryError('候補退避後の復元案が未完了です')
    staged = {name: handle.read(name) for name in registry.MIME_RETIRED_PLAN_RECORDS}
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_RETIRED_PLAN_RECORDS
    fresh = _experimental_retired_plan_evidence(SourceView(), allowed_temporary=allowed_temporary)
    if (staged[registry.MIME_RETIRED_PLAN][0] != fresh[0]
            or staged[registry.MIME_RETIRED_CURRENT][0] != fresh[1]
            or staged[registry.MIME_RETIRED_RESTORED][0] != fresh[2]
            or handle.mime_names() != names
            or any(handle.read(name) != item for name, item in staged.items())):
        raise MimeRecoveryError('候補退避後の復元案と現在の状態が一致しません')
    return fresh


def _experimental_retired_apply_intent(handle, temporary, *, allowed_temporary=None):
    """Describe a proposed staging operation without persisting or authorizing it."""
    if not handle.exclusive:
        raise MimeRecoveryError('候補復元の適用案には排他ロックが必要です')
    if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
        raise MimeRecoveryError('候補復元の一時名が不正です')
    evidence, current, restored = _validate_experimental_retired_plan(handle, allowed_temporary=allowed_temporary)
    if (allowed_temporary is not None
            and (not isinstance(allowed_temporary, tuple) or len(allowed_temporary) != 3
                 or allowed_temporary[0] != temporary or allowed_temporary[1] != restored)):
        raise MimeRecoveryError('候補復元の一時ファイルが予定と一致しません')
    names = handle.mime_names()
    records = {name: handle.read(name) for name in registry.MIME_RETIRED_PLAN_RECORDS}
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_environment(prepared)
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config, allowed=allowed_temporary)
        identity = _file_identity(config)
        if (current == restored or _read(config) != current
                or _validate_experimental_retired_plan(handle, allowed_temporary=allowed_temporary)
                   != (evidence, current, restored)
                or handle.mime_names() != names
                or any(handle.read(name) != item for name, item in records.items())
                or _file_identity(config) != identity):
            raise MimeRecoveryError('候補復元の適用案または設定が変更されました')
        value = {'schema': 1, 'kind': 'retired-restoration-apply-intent',
                 'authorizes_write': False, 'temporary': temporary,
                 'target_directory': prepared['target_directory'],
                 'parent_identity': prepared['parent_identity'], 'before_identity': identity,
                 'before_sha256': hashlib.sha256(current).hexdigest(),
                 'restored_sha256': hashlib.sha256(restored).hexdigest(),
                 'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                             for name, item in records.items()}}
        return _json(value)
    except (OSError, installation_paths.InstallationPathError) as error:
        raise MimeRecoveryError(f'候補復元の適用案を確認できません: {error}') from error
    finally:
        os.close(config)


def _stage_experimental_retired_apply_intent(handle):
    """Persist only a non-authorizing intent, before any staging file exists."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補復元の適用案は利用できません')
    if registry.MIME_RETIRED_APPLY_INTENT in handle.mime_names():
        raise MimeRecoveryError('候補復元の適用案が既にあります')
    temporary = '.dpane-mime-restore-' + secrets.token_hex(16)
    intent = _experimental_retired_apply_intent(handle, temporary)
    handle.create(registry.MIME_RETIRED_APPLY_INTENT, intent)
    return _validate_experimental_retired_apply_intent(handle)


def _validate_experimental_retired_apply_intent(handle, *, allowed_temporary=None):
    """Recheck the saved intent while no staging file has been created."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補復元の適用案は利用できません')
    names = handle.mime_names()
    if registry.MIME_RETIRED_APPLY_INTENT not in names:
        raise MimeRecoveryError('候補復元の適用案がありません')
    saved = handle.read(registry.MIME_RETIRED_APPLY_INTENT)
    try:
        value = json.loads(saved[0], object_pairs_hook=registry.foundation._unique_pairs)
    except (ValueError, UnicodeDecodeError) as error:
        raise MimeRecoveryError('候補復元の適用案が不正です') from error
    if not isinstance(value, dict) or saved[0] != _json(value):
        raise MimeRecoveryError('候補復元の適用案が不正です')
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_RETIRED_APPLY_INTENT}
    fresh = _experimental_retired_apply_intent(SourceView(), value.get('temporary'),
                                               allowed_temporary=allowed_temporary)
    if (fresh != saved[0] or handle.mime_names() != names
            or handle.read(registry.MIME_RETIRED_APPLY_INTENT) != saved):
        raise MimeRecoveryError('候補復元の適用案と現在の状態が一致しません')
    return saved


def _cancel_experimental_retired_apply_intent(handle):
    """Remove an unchanged intent only while no staging file exists.

    The record is a single durable object: before unlink it can be retried,
    after unlink the unchanged retired plan remains. Unknown staging files,
    changed configuration and incomplete records are preserved and refused.
    """
    if handle.mime_names() & {registry.MIME_RETIRED_STAGED, registry.MIME_RETIRED_STAGE_CANCEL}:
        raise MimeRecoveryError('候補復元の一時実体の記録があるため取消せません')
    saved = _validate_experimental_retired_apply_intent(handle)
    if _validate_experimental_retired_apply_intent(handle) != saved:
        raise MimeRecoveryError('候補復元の適用案が変更されました')
    os.unlink(registry.MIME_RETIRED_APPLY_INTENT, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _stage_experimental_retired_temporary(handle):
    """Create and bind a test-only temporary; never replace the setting.

    A failure between creation and its binding leaves an unknown object and
    deliberately blocks recovery. It is never adopted by name alone.
    """
    intent = _validate_experimental_retired_apply_intent(handle)
    if registry.MIME_RETIRED_STAGED in handle.mime_names():
        raise MimeRecoveryError('候補復元の一時実体は記録済みです')
    value = json.loads(intent[0])
    restored = handle.read(registry.MIME_RETIRED_RESTORED)[0]
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    temporary = value['temporary']
    fd = None
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        _reject_temporaries(config)
        if _validate_experimental_retired_apply_intent(handle) != intent:
            raise MimeRecoveryError('候補復元の適用案が変更されました')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=config)
        os.fchmod(fd, value['before_identity'][2])
        data = memoryview(restored)
        while data:
            count = os.write(fd, data)
            if count <= 0:
                raise MimeRecoveryError('候補復元の一時ファイルを書込めません')
            data = data[count:]
        os.fsync(fd)
        info = os.fstat(fd)
        identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        if identity[:2] == value['before_identity'][:2]:
            raise MimeRecoveryError('候補復元の一時実体が変更前と一致しています')
        os.fsync(config)
        allowed = (temporary, restored, identity)
        if _validate_experimental_retired_apply_intent(handle, allowed_temporary=allowed) != intent:
            raise MimeRecoveryError('候補復元の適用案が変更されました')
        record = {'schema': 1, 'kind': 'retired-restoration-staged', 'authorizes_write': False,
                  'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                  'temporary_identity': identity}
        handle.create(registry.MIME_RETIRED_STAGED, _json(record))
        return _validate_experimental_retired_temporary(handle)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(config)


def _validate_experimental_retired_temporary(handle):
    """Revalidate a bound temporary and all source evidence without applying it."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補復元の一時実体は利用できません')
    names = handle.mime_names()
    raw, record = _load_json(handle, registry.MIME_RETIRED_STAGED)
    if (not isinstance(record, dict) or set(record) != {'schema', 'kind', 'authorizes_write',
                                                        'intent_sha256', 'intent_identity', 'temporary_identity'}
            or type(record['schema']) is not int or record['schema'] != 1
            or record['kind'] != 'retired-restoration-staged' or record['authorizes_write'] is not False
            or raw[0] != _json(record)):
        raise MimeRecoveryError('候補復元の一時実体の記録が不正です')
    intent, value = _load_json(handle, registry.MIME_RETIRED_APPLY_INTENT)
    if not isinstance(value, dict):
        raise MimeRecoveryError('候補復元の適用案が不正です')
    restored = handle.read(registry.MIME_RETIRED_RESTORED)[0]
    identity = record['temporary_identity']
    allowed = (value.get('temporary'), restored, identity)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - {registry.MIME_RETIRED_STAGED}
    if (record['intent_sha256'] != hashlib.sha256(intent[0]).hexdigest()
            or record['intent_identity'] != intent[1]
            or _validate_experimental_retired_apply_intent(SourceView(), allowed_temporary=allowed) != intent
            or not isinstance(identity, list) or len(identity) != 3
            or identity[:2] == value['before_identity'][:2]
            or identity[2] != value['before_identity'][2]
            or handle.mime_names() != names or handle.read(registry.MIME_RETIRED_STAGED) != raw):
        raise MimeRecoveryError('候補復元の一時実体と記録が一致しません')
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        before = handle.read(registry.MIME_RETIRED_CURRENT)[0]
        if (_observe_candidate_restoration_replacement(config, value['temporary'], before,
                                                       value['before_identity'], restored, identity)
                != 'before-replace'
                or handle.mime_names() != names or handle.read(registry.MIME_RETIRED_STAGED) != raw):
            raise MimeRecoveryError('候補復元の置換前の状態が一致しません')
    finally:
        os.close(config)
    return raw


def _stage_experimental_retired_replacement(handle):
    """Record a test-only replacement authority after validating every source."""
    if registry.MIME_RETIRED_REPLACE in handle.mime_names():
        raise MimeRecoveryError('候補復元の置換記録が既にあります')
    staged = _validate_experimental_retired_temporary(handle)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    committed = handle.read(registry.COMMITTED)
    if (_validate_experimental_retired_temporary(handle) != staged
            or handle.names() != {registry.COMMITTED} or handle.mime_names() != names
            or handle.read(registry.COMMITTED) != committed
            or any(handle.read(name) != item for name, item in records.items())):
        raise MimeRecoveryError('候補復元の置換前に記録が変更されました')
    record = {'schema': 1, 'kind': 'retired-restoration-replace-experiment',
              'authorizes_replace': True,
              'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
              'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                          for name, item in records.items()}}
    handle.create(registry.MIME_RETIRED_REPLACE, _json(record))
    return _observe_experimental_retired_replacement(handle)


def _observe_experimental_retired_replacement(handle, *, allow_after_unrelated=False):
    """Verify the experiment's journal and target on either side of rename."""
    import candidate_default_probe
    import candidate_desktop
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補復元の置換実験は利用できません')
    raw, marker = _load_json(handle, registry.MIME_RETIRED_REPLACE)
    if (not isinstance(marker, dict) or set(marker) != {'schema', 'kind', 'authorizes_replace',
                                                        'committed', 'records'}
            or type(marker['schema']) is not int or marker['schema'] != 1
            or marker['kind'] != 'retired-restoration-replace-experiment'
            or marker['authorizes_replace'] is not True or not isinstance(marker['records'], dict)
            or raw[0] != _json(marker)):
        raise MimeRecoveryError('候補復元の置換記録が不正です')
    names = handle.mime_names()
    source_names = names - {registry.MIME_RETIRED_REPLACE}
    if (set(marker['records']) != source_names or handle.names() != {registry.COMMITTED}
            or registry.MIME_RETIRED_STAGE_CANCEL in names
            or registry.MIME_RETIRED_CANCEL in names):
        raise MimeRecoveryError('候補復元の置換記録の集合が一致しません')
    records = {name: handle.read(name) for name in source_names}
    committed = handle.read(registry.COMMITTED)
    if (marker['committed'] != {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]}
            or marker['records'] != {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                      for name, item in records.items()}):
        raise MimeRecoveryError('候補復元の置換元記録が変更されました')
    try:
        intent = json.loads(records[registry.MIME_RETIRED_APPLY_INTENT][0])
        staged = json.loads(records[registry.MIME_RETIRED_STAGED][0])
        removal = json.loads(records[registry.MIME_REMOVE_INTENT][0])
        before = records[registry.MIME_RETIRED_CURRENT][0]
        restored = records[registry.MIME_RETIRED_RESTORED][0]
        _, snapshot, prepared = _prepared(handle)
        original = None if prepared['before_absent'] else snapshot[0]
        proposal = plan_candidate_restoration(original, records[registry.MIME_APPLIED][0], before, DESKTOP_ID)
        if proposal.status != 'restore-target' or proposal.content != restored:
            raise MimeRecoveryError('候補復元の置換内容が計画と一致しません')
        _check_environment(prepared)
        config = _open_target(prepared['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(removal['desktop_directory'])
            try:
                def check():
                    _check_environment(prepared)
                    _check_parent(config, prepared)
                    installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
                    installation_paths.verify_xdg_directory_path(removal['desktop_directory'], apps)
                    app_info = os.fstat(apps)
                    if [app_info.st_dev, app_info.st_ino] != removal['desktop_parent_identity']:
                        raise MimeRecoveryError('候補の親ディレクトリが変更されました')
                    candidate_default_probe._desktop_sources_absent(
                        config, (prepared['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                    state = _observe_candidate_restoration_replacement(
                        config, intent['temporary'], before, intent['before_identity'],
                        restored, staged['temporary_identity'], allow_after_unrelated=allow_after_unrelated)
                    if candidate_desktop._observe_retired_candidate(
                            apps, DESKTOP_ID, removal['retired_name'], removal['candidate_identity'],
                            removal['candidate_sha256']) != 'retired':
                        raise MimeRecoveryError('候補が退避されていません')
                    content = before if state == 'before-replace' else _read(config)
                    if not candidate_default_probe.candidate_preflight(content, removal['effective_id'], DESKTOP_ID):
                        raise MimeRecoveryError('候補復元の既定維持を確認できません')
                    return state
                state = check()
                if state == 'before-replace':
                    class SourceView:
                        def __getattr__(self, name):
                            return getattr(handle, name)
                        def mime_names(self):
                            return handle.mime_names() - {registry.MIME_RETIRED_REPLACE}
                    if _validate_experimental_retired_temporary(SourceView()) != records[registry.MIME_RETIRED_STAGED]:
                        raise MimeRecoveryError('候補復元の置換元を再照合できません')
                if (candidate_default_probe._query_effective() != removal['effective_id']
                        or DESKTOP_ID in candidate_default_probe._query_associated()
                        or check() != state or candidate_default_probe._query_effective() != removal['effective_id']
                        or handle.mime_names() != names or handle.names() != {registry.COMMITTED}
                        or handle.read(registry.MIME_RETIRED_REPLACE) != raw
                        or handle.read(registry.COMMITTED) != committed
                        or any(handle.read(name) != item for name, item in records.items())):
                    raise MimeRecoveryError('候補復元の置換確認中に状態が変更されました')
                return state
            finally:
                os.close(apps)
        finally:
            os.close(config)
    except (KeyError, TypeError, ValueError, OSError, installation_paths.InstallationPathError,
            candidate_desktop.CandidateDesktopError, candidate_default_probe.CandidateProbeError) as error:
        raise MimeRecoveryError(f'候補復元の置換状態を確認できません: {error}') from error


def _resume_experimental_retired_replacement(handle, *, allow_after_unrelated=False):
    """Apply only the recorded experiment, or observe an already moved object."""
    if type(allow_after_unrelated) is not bool:
        raise MimeRecoveryError('候補復元の再開条件が不正です')
    state = _observe_experimental_retired_replacement(handle, allow_after_unrelated=allow_after_unrelated)
    if state == 'after-replace':
        _, _, prepared = _prepared(handle)
        config = _open_target(prepared['target_directory'])
        try:
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            os.fsync(config)
        finally:
            os.close(config)
        if _observe_experimental_retired_replacement(handle, allow_after_unrelated=allow_after_unrelated) != state:
            raise MimeRecoveryError('候補復元の置換後が変更されました')
        return state
    intent = json.loads(handle.read(registry.MIME_RETIRED_APPLY_INTENT)[0])
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        _check_parent(config, prepared)
        installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
        if _observe_experimental_retired_replacement(handle) != 'before-replace':
            raise MimeRecoveryError('候補復元の置換前の状態が変更されました')
        os.replace(intent['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
        os.fsync(config)
    finally:
        os.close(config)
    if _observe_experimental_retired_replacement(handle, allow_after_unrelated=allow_after_unrelated) != 'after-replace':
        raise MimeRecoveryError('候補復元の置換後を確認できません')
    return 'after-replace'


def _cancel_experimental_retired_temporary(handle):
    """Journal cleanup of a verified staging file without touching the target."""
    if registry.MIME_RETIRED_REPLACE in handle.mime_names():
        raise MimeRecoveryError('候補復元の置換記録があるため取消せません')
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補復元の一時実体の取消しは利用できません')
    marker = registry.MIME_RETIRED_STAGE_CANCEL
    staged_name = registry.MIME_RETIRED_STAGED
    class SourceView:
        def __init__(self, hidden):
            self.hidden = hidden
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - self.hidden
    if marker not in handle.mime_names():
        staged = _validate_experimental_retired_temporary(handle)
        intent = handle.read(registry.MIME_RETIRED_APPLY_INTENT)
        staged_value = json.loads(staged[0])
        value = {'schema': 1, 'kind': 'retired-restoration-stage-cancel',
                 'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
                 'staged': staged_value, 'staged_identity': staged[1]}
        handle.create(marker, _json(value))
    raw, value = _load_json(handle, marker)
    if (not isinstance(value, dict) or set(value) != {'schema', 'kind', 'intent_sha256',
                                                       'intent_identity', 'staged', 'staged_identity'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['kind'] != 'retired-restoration-stage-cancel' or raw[0] != _json(value)
            or not isinstance(value['staged'], dict)):
        raise MimeRecoveryError('候補復元の一時実体の取消し記録が不正です')
    intent, intent_value = _load_json(handle, registry.MIME_RETIRED_APPLY_INTENT)
    if (not isinstance(intent_value, dict) or value['intent_sha256'] != hashlib.sha256(intent[0]).hexdigest()
            or value['intent_identity'] != intent[1]
            or value['staged'].get('intent_sha256') != value['intent_sha256']
            or value['staged'].get('intent_identity') != intent[1]):
        raise MimeRecoveryError('候補復元の一時実体の取消し元が一致しません')
    _, _, prepared = _prepared(handle)
    config = _open_target(prepared['target_directory'])
    try:
        def verify():
            names = handle.mime_names()
            if handle.read(marker) != raw or handle.read(registry.MIME_RETIRED_APPLY_INTENT) != intent:
                raise MimeRecoveryError('候補復元の取消し記録が変更されました')
            _check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            temporary = intent_value.get('temporary')
            if not isinstance(temporary, str) or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', temporary):
                raise MimeRecoveryError('候補復元の一時名が不正です')
            present = _read(config, temporary) is not None
            has_staged = staged_name in names
            if has_staged:
                staged = handle.read(staged_name)
                if staged != (_json(value['staged']), value['staged_identity']):
                    raise MimeRecoveryError('候補復元の一時実体の記録が変更されました')
            if present:
                if not has_staged or _validate_experimental_retired_temporary(SourceView({marker})) != staged:
                    raise MimeRecoveryError('候補復元の一時実体を確認できません')
            elif _validate_experimental_retired_apply_intent(SourceView({marker, staged_name})) != intent:
                raise MimeRecoveryError('候補復元の適用案が変更されました')
            if handle.mime_names() != names or handle.read(marker) != raw:
                raise MimeRecoveryError('候補復元の取消し確認中に記録が変更されました')
            return present, has_staged
        present, _ = verify()
        if present:
            os.unlink(intent_value['temporary'], dir_fd=config)
            os.fsync(config)
        present, has_staged = verify()
        if present:
            raise MimeRecoveryError('候補復元の一時実体が残っています')
        if has_staged:
            os.unlink(staged_name, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify() != (False, False):
            raise MimeRecoveryError('候補復元の一時実体の取消しが未完了です')
        os.unlink(marker, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
    finally:
        os.close(config)


def _cancel_experimental_retired_plan(handle):
    """Journal cancellation of a draft while retaining all MIME settings."""
    if registry.MIME_RETIRED_APPLY_INTENT in handle.mime_names():
        raise MimeRecoveryError('候補復元の適用案があるため取消しを停止します')
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補退避後の復元案の取消しは利用できません')
    order = (registry.MIME_RETIRED_PLAN, registry.MIME_RETIRED_CURRENT, registry.MIME_RETIRED_RESTORED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_RETIRED_ALL_RECORDS
    def same_source(old, fresh):
        if not isinstance(old, dict) or not isinstance(fresh, dict) or set(old) != set(fresh):
            return False
        changed = {'current_sha256', 'restored_sha256'}
        return ({key: value for key, value in old.items() if key not in changed}
                == {key: value for key, value in fresh.items() if key not in changed})
    names = handle.mime_names()
    if registry.MIME_RETIRED_CANCEL not in names:
        present = names & registry.MIME_RETIRED_PLAN_RECORDS
        if present not in [set(order[:index]) for index in range(1, len(order) + 1)]:
            raise MimeRecoveryError('候補退避後の復元案の作成順序が一致しません')
        staged = {name: handle.read(name) for name in present}
        raw, draft = _load_json(handle, registry.MIME_RETIRED_PLAN)
        fresh = _experimental_retired_plan_evidence(SourceView())
        if (raw != staged[registry.MIME_RETIRED_PLAN] or raw[0] != _json(draft)
                or not same_source(draft, json.loads(fresh[0])) or handle.mime_names() != names
                or any(handle.read(name) != item for name, item in staged.items())):
            raise MimeRecoveryError('候補退避後の復元案と現在の状態が一致しません')
        for key in ('current_sha256', 'restored_sha256'):
            try:
                installation_operation._sha256(draft.get(key), '候補退避後の復元案の内容識別')
            except installation_operation.OperationRecordError as error:
                raise MimeRecoveryError('候補退避後の復元案の内容識別が不正です') from error
        if registry.MIME_RETIRED_CURRENT in present:
            prior = staged[registry.MIME_RETIRED_CURRENT][0]
            _, before, prepared = _prepared(handle)
            applied = handle.read(registry.MIME_APPLIED)[0]
            original = None if prepared['before_absent'] else before[0]
            try:
                proposal = plan_candidate_restoration(original, applied, prior, DESKTOP_ID)
            except MimePlanError as error:
                raise MimeRecoveryError(f'候補退避後の復元案が不正です: {error}') from error
            if (hashlib.sha256(prior).hexdigest() != draft['current_sha256']
                    or proposal.status != 'restore-target' or not isinstance(proposal.content, bytes)
                    or hashlib.sha256(proposal.content).hexdigest() != draft['restored_sha256']
                    or (registry.MIME_RETIRED_RESTORED in present
                        and staged[registry.MIME_RETIRED_RESTORED][0] != proposal.content)):
                raise MimeRecoveryError('候補退避後の復元予定が一致しません')
        record = {'schema': 1, 'kind': 'retired-restoration-cancel', 'draft': draft,
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in staged.items()}}
        handle.create(registry.MIME_RETIRED_CANCEL, _json(record))
    raw, record = _load_json(handle, registry.MIME_RETIRED_CANCEL)
    if (not isinstance(record, dict) or set(record) != {'schema', 'kind', 'draft', 'records'}
            or type(record['schema']) is not int or record['schema'] != 1
            or record['kind'] != 'retired-restoration-cancel' or raw[0] != _json(record)
            or not isinstance(record['draft'], dict) or not isinstance(record['records'], dict)):
        raise MimeRecoveryError('候補退避後の取消し記録が不正です')
    initial = set(record['records'])
    if initial not in [set(order[:index]) for index in range(1, len(order) + 1)]:
        raise MimeRecoveryError('候補退避後の取消し対象が不正です')
    reverse = tuple(name for name in reversed(order) if name in initial)
    expected_hash = {registry.MIME_RETIRED_PLAN: hashlib.sha256(_json(record['draft'])).hexdigest(),
                     registry.MIME_RETIRED_CURRENT: record['draft'].get('current_sha256'),
                     registry.MIME_RETIRED_RESTORED: record['draft'].get('restored_sha256')}
    for name, value in record['records'].items():
        if (not isinstance(value, dict) or set(value) != {'sha256', 'identity'}
                or not isinstance(value['identity'], list) or len(value['identity']) != 2
                or any(type(part) is not int or part < 0 for part in value['identity'])
                or value['sha256'] != expected_hash[name]):
            raise MimeRecoveryError('候補退避後の取消し対象の識別が不正です')
        try:
            installation_operation._sha256(value['sha256'], '候補退避後の取消し対象の内容識別')
        except installation_operation.OperationRecordError as error:
            raise MimeRecoveryError('候補退避後の取消し対象の内容識別が不正です') from error
    def verify():
        present = handle.mime_names() & registry.MIME_RETIRED_PLAN_RECORDS
        if (present not in [set(reverse[index:]) for index in range(len(reverse) + 1)]
                or handle.read(registry.MIME_RETIRED_CANCEL) != raw):
            raise MimeRecoveryError('候補退避後の取消し順序が不正です')
        fresh = _experimental_retired_plan_evidence(SourceView())
        if not same_source(record['draft'], json.loads(fresh[0])):
            raise MimeRecoveryError('候補退避後の取消し中に設定または記録が変更されました')
        for name in present:
            item = handle.read(name)
            if (item[1] != record['records'][name]['identity']
                    or hashlib.sha256(item[0]).hexdigest() != record['records'][name]['sha256']):
                raise MimeRecoveryError('候補退避後の取消し対象が変更されました')
        return present
    for name in reverse:
        if name in verify():
            os.unlink(name, dir_fd=handle.registry)
            os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('候補退避後の復元案の取消しが未完了です')
    os.unlink(registry.MIME_RETIRED_CANCEL, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _begin_experimental_candidate_removal(handle):
    """Durably start an isolated removal experiment; never called by a CLI."""
    if (not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT or not handle.exclusive
            or not handle.mime_recovery or not handle.mime_merge_recovery):
        raise MimeRecoveryError('候補撤去実験は利用できません')
    if _observe_candidate_removal_intent(handle) != 'present':
        raise MimeRecoveryError('候補撤去の開始状態が一致しません')
    intent = handle.read(registry.MIME_REMOVE_INTENT)
    value = {'schema': 1, 'kind': 'candidate-removal-experiment',
             'intent_sha256': hashlib.sha256(intent[0]).hexdigest(), 'intent_identity': intent[1],
             'authorizes_candidate_unlink': True}
    handle.create(registry.MIME_REMOVE_ACTIVE, _json(value))
    return _resume_experimental_candidate_removal(handle)


def _resume_experimental_candidate_removal(handle, *, allow_retired_unrelated=False):
    """Link and hide a candidate in isolated tests, retaining all evidence.

    This does not restore MIME settings, remove the retired link, finalize a
    record, or guarantee safety against a non-cooperating concurrent writer.
    """
    if type(allow_retired_unrelated) is not bool:
        raise MimeRecoveryError('候補撤去の再開条件が不正です')
    state = _experimental_candidate_removal_state(handle, allow_retired_unrelated=allow_retired_unrelated)
    intent_raw, intent = _load_json(handle, registry.MIME_REMOVE_INTENT)
    apps = installation_paths.open_xdg_directory(intent['desktop_directory'])
    try:
        def check_parent():
            info = os.fstat(apps)
            if ([info.st_dev, info.st_ino] != intent['desktop_parent_identity']
                    or handle.read(registry.MIME_REMOVE_INTENT) != intent_raw):
                raise MimeRecoveryError('候補撤去の配置先または記録が変更されました')
            installation_paths.verify_xdg_directory_path(intent['desktop_directory'], apps)
        if state == 'present':
            check_parent()
            if _experimental_candidate_removal_state(handle) != 'present':
                raise MimeRecoveryError('候補撤去の開始状態が変更されました')
            os.link(DESKTOP_ID, intent['retired_name'], src_dir_fd=apps, dst_dir_fd=apps,
                    follow_symlinks=False)
            os.fsync(apps)
            check_parent()
            state = _experimental_candidate_removal_state(handle)
        if state == 'linked':
            check_parent()
            if _experimental_candidate_removal_state(handle) != 'linked':
                raise MimeRecoveryError('候補退避後の状態が変更されました')
            os.unlink(DESKTOP_ID, dir_fd=apps)
            os.fsync(apps)
            check_parent()
            state = _experimental_candidate_removal_state(handle)
        if state != 'retired':
            raise MimeRecoveryError('候補撤去後の状態を確認できません')
        os.fsync(apps)
        check_parent()
        if _experimental_candidate_removal_state(handle, allow_retired_unrelated=allow_retired_unrelated) != 'retired':
            raise MimeRecoveryError('候補撤去後に状態が変更されました')
        return state
    finally:
        os.close(apps)


def _cancel_staged_candidate_restoration_evidence(handle):
    """Cancel an authenticated draft without writing MIME settings.

    Cleanup is journalled so a process exit during record removal can resume.
    This private operation is not connected to the management CLI.
    """
    if not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('MIME復元計画の取消しには専用の排他ロックが必要です')
    if handle.mime_names() & (registry.MIME_RETIRED_ALL_RECORDS |
                              {registry.MIME_REMOVE_INTENT, registry.MIME_REMOVE_ACTIVE}):
        raise MimeRecoveryError('候補撤去の準備記録があるため復元案を取消せません')
    stage_order = (registry.MIME_MERGE_INTENT, registry.MIME_MERGE_CURRENT, registry.MIME_MERGE_RESTORED)
    class SourceView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def mime_names(self):
            return handle.mime_names() - registry.MIME_MERGE_RECORDS
    def same_source(draft, fresh):
        if not isinstance(draft, dict) or not isinstance(fresh, dict) or set(draft) != set(fresh):
            return False
        identity = draft.get('current_identity')
        if (not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)):
            return False
        allowed = {'current_identity', 'current_sha256', 'restored_sha256'}
        return (_json({key: value for key, value in draft.items() if key not in allowed})
                == _json({key: value for key, value in fresh.items() if key not in allowed}))
    names = handle.mime_names()
    if registry.MIME_MERGE_CLEANUP not in names:
        present = names & registry.MIME_MERGE_DRAFT_RECORDS
        if present not in [set(stage_order[:index]) for index in range(1, len(stage_order) + 1)]:
            raise MimeRecoveryError('MIME復元計画の作成順序が不正です')
        staged = {name: handle.read(name) for name in present}
        fresh = _candidate_restoration_evidence(SourceView())
        intent_raw, draft = _load_json(handle, registry.MIME_MERGE_INTENT)
        if (intent_raw != staged[registry.MIME_MERGE_INTENT] or intent_raw[0] != _json(draft)
                or not same_source(draft, json.loads(fresh[0])) or handle.mime_names() != names
                or any(handle.read(name) != value for name, value in staged.items())):
            raise MimeRecoveryError('MIME復元計画と現在の設定または記録が一致しません')
        for key in ('current_sha256', 'restored_sha256'):
            try:
                installation_operation._sha256(draft.get(key), 'MIME復元計画の内容識別')
            except installation_operation.OperationRecordError as error:
                raise MimeRecoveryError('MIME復元計画の内容識別が不正です') from error
        if registry.MIME_MERGE_CURRENT in present:
            prior_current = staged[registry.MIME_MERGE_CURRENT][0]
            if hashlib.sha256(prior_current).hexdigest() != draft['current_sha256']:
                raise MimeRecoveryError('MIME復元計画の変更前内容が一致しません')
            _, prior_before, prepared = _prepared(handle)
            prior_applied = handle.read(registry.MIME_APPLIED)[0]
            original = None if prepared['before_absent'] else prior_before[0]
            try:
                prior_plan = plan_candidate_restoration(original, prior_applied, prior_current, DESKTOP_ID)
            except MimePlanError as error:
                raise MimeRecoveryError(f'MIME復元計画が不正です: {error}') from error
            if (prior_plan.status != 'restore-target' or not isinstance(prior_plan.content, bytes)
                    or hashlib.sha256(prior_plan.content).hexdigest() != draft['restored_sha256']
                    or (registry.MIME_MERGE_RESTORED in present
                        and staged[registry.MIME_MERGE_RESTORED][0] != prior_plan.content)):
                raise MimeRecoveryError('MIME復元計画の復元予定が一致しません')
        record = {'schema': 1, 'kind': 'candidate-restoration-cancel',
                  'draft': draft,
                  'records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                              for name, item in sorted(staged.items())}}
        handle.create(registry.MIME_MERGE_CLEANUP, _json(record))
    raw, record = _load_json(handle, registry.MIME_MERGE_CLEANUP)
    if (not isinstance(record, dict) or set(record) != {'schema', 'kind', 'draft', 'records'}
            or type(record['schema']) is not int or record['schema'] != 1
            or record['kind'] != 'candidate-restoration-cancel' or raw[0] != _json(record)
            or not isinstance(record['draft'], dict) or not isinstance(record['records'], dict)):
        raise MimeRecoveryError('MIME復元計画の取消し記録が不正です')
    initial = set(record['records'])
    if initial not in [set(stage_order[:index]) for index in range(1, len(stage_order) + 1)]:
        raise MimeRecoveryError('MIME復元計画の取消し記録の対象が不正です')
    order = tuple(name for name in reversed(stage_order) if name in initial)
    expected_digests = {registry.MIME_MERGE_INTENT: hashlib.sha256(_json(record['draft'])).hexdigest(),
                        registry.MIME_MERGE_CURRENT: record['draft'].get('current_sha256'),
                        registry.MIME_MERGE_RESTORED: record['draft'].get('restored_sha256')}
    for name, value in record['records'].items():
        if (not isinstance(value, dict) or set(value) != {'sha256', 'identity'}
                or not isinstance(value['identity'], list) or len(value['identity']) != 2
                or any(type(part) is not int or part < 0 for part in value['identity'])):
            raise MimeRecoveryError('MIME復元計画の記録識別が不正です')
        try:
            installation_operation._sha256(value['sha256'], 'MIME復元計画の記録識別')
        except installation_operation.OperationRecordError as error:
            raise MimeRecoveryError('MIME復元計画の記録識別が不正です') from error
        if value['sha256'] != expected_digests[name]:
            raise MimeRecoveryError('MIME復元計画と取消し記録の内容識別が一致しません')
    def verify():
        present = handle.mime_names() & registry.MIME_MERGE_DRAFT_RECORDS
        if (present not in [set(order[index:]) for index in range(len(order) + 1)]
                or handle.read(registry.MIME_MERGE_CLEANUP) != raw):
            raise MimeRecoveryError('MIME復元計画の取消し順序が不正です')
        fresh = _candidate_restoration_evidence(SourceView())
        if not same_source(record['draft'], json.loads(fresh[0])):
            raise MimeRecoveryError('MIME復元計画の取消し中に設定または記録が変更されました')
        for name in present:
            item = handle.read(name)
            expected = record['records'][name]
            if (item[1] != expected['identity']
                    or hashlib.sha256(item[0]).hexdigest() != expected['sha256']):
                raise MimeRecoveryError('取消し対象のMIME復元計画が変更されました')
        return present
    for name in order:
        if name in verify():
            os.unlink(name, dir_fd=handle.registry)
            os.fsync(handle.registry)
    if verify():
        raise MimeRecoveryError('MIME復元計画の取消しが未完了です')
    os.unlink(registry.MIME_MERGE_CLEANUP, dir_fd=handle.registry)
    os.fsync(handle.registry)
    handle.validate()


def _refresh_staged_candidate_restoration_evidence(handle):
    """Replace an authenticated draft after unrelated changes, without applying it.

    The caller keeps one exclusive lock across cancellation and restaging. If
    restaging fails after cancellation, no MIME setting has been changed.
    """
    if not handle.exclusive or not handle.mime_recovery or not handle.mime_merge_recovery:
        raise MimeRecoveryError('MIME復元計画の更新には専用の排他ロックが必要です')
    if not handle.mime_names() & registry.MIME_MERGE_RECORDS:
        raise MimeRecoveryError('更新するMIME復元計画がありません')
    _cancel_staged_candidate_restoration_evidence(handle)
    return _stage_candidate_restoration_evidence(handle)


def restore(*, _experimental_guard=False):
    """Restore only unchanged target keys and retire the journal after commit."""
    _require_enabled()
    if _experimental_guard:
        if not ALLOW_GUARD_EXPERIMENT:
            raise MimeRecoveryError('保護付き既定解除の実験は利用できません')
        with registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
            names = handle.mime_names()
            if names & {registry.MIME_GUARD_REARM_PLAN, registry.MIME_GUARD_REARM_STAGED}:
                _resume_guarded_candidate_rearm(handle)
            elif registry.MIME_GUARD_DEFAULT_UNDO_REPLACE in names:
                _resume_guarded_default_merge(handle, undo=True)
                _stage_guarded_candidate_rearm(handle)
            elif registry.MIME_GUARD_DEFAULT_DRAFT not in names:
                _observe_guarded_candidate_base(handle)
            else:
                _resume_guarded_default_merge(handle, undo=True)
                _stage_guarded_candidate_rearm(handle)
        return 'restore-default'
    with registry.acquire(mime_recovery=True) as handle:
        if _is_candidate_journal(handle):
            _restore_candidate_default(handle)
            return 'restore-default'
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
            try:
                before, current = (None if metadata['before_absent'] else snapshot[0]), _read(config)
            except OSError as error:
                target = os.path.join(metadata['target_directory'], 'mimeapps.list')
                raise MimeRecoveryError(f'MIME復元対象を読み取れません ({target}): {error}') from error
            installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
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
                installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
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
                installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
                named_temporary = os.stat(temporary, dir_fd=config, follow_symlinks=False)
                if ((temporary_info.st_dev, temporary_info.st_ino) != (named_temporary.st_dev, named_temporary.st_ino)
                        or stat.S_IMODE(named_temporary.st_mode) != mode
                        or _read(config, temporary) != before):
                    raise MimeRecoveryError('復元用一時ファイルが変更されました')
                os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                os.fsync(config)
            if _read(config) != before:
                raise MimeRecoveryError('復元後にGIO設定先が変更されました')
            installation_paths.verify_xdg_directory_path(metadata['target_directory'], config)
            handle.commit_staged(handle.read(registry.PENDING), committed)
            _finalize_cleanup(handle)
            return 'restore-target'
        except MimePlanError as error:
            raise MimeRecoveryError(f'設定を解釈できません: {error}') from error
        finally:
            os.close(config)


def set_default_file_manager(*, _experimental_guard=False):
    """Explicitly set the registered candidate as the directory default."""
    _require_enabled()
    if _experimental_guard:
        if not ALLOW_GUARD_EXPERIMENT:
            raise MimeRecoveryError('保護付き既定変更の実験は利用できません')
        with registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
            if handle.menu_names():
                import menu_registration
                menu_registration.verify(handle)
            names = handle.mime_names()
            if names & {registry.MIME_GUARD_REARM_PLAN, registry.MIME_GUARD_REARM_STAGED}:
                _resume_guarded_candidate_rearm(handle)
            elif registry.MIME_GUARD_DEFAULT_UNDO_REPLACE in names:
                _resume_guarded_default_merge(handle, undo=True)
                _stage_guarded_candidate_rearm(handle)
            _resume_guarded_default_merge(handle)
        return
    with registry.acquire(mime_recovery=True) as handle:
        if handle.menu_names():
            import menu_registration
            try:
                menu_registration.verify(handle)
            except (OSError, ValueError, installation_paths.InstallationPathError,
                    installation_launch.LaunchError, registry.RegistryError) as error:
                raise MimeRecoveryError(f'メニューを確認できません: {error}') from error
        if registry.COMMITTED in handle.names():
            layout = installation_paths.release_layout()
            record = installation_operation.parse(handle.read(registry.COMMITTED)[0], parent=layout.parent,
                                                  forwarder_dir=layout.forwarder_dir)
            reference = record.get('mime_recovery')
            if isinstance(reference, dict) and reference.get('schema') == 4:
                _bind_rebound_state(handle)
                record = installation_operation.parse(handle.read(registry.COMMITTED)[0], parent=layout.parent,
                                                      forwarder_dir=layout.forwarder_dir)
                reference = record.get('mime_recovery')
            if ((isinstance(reference, dict) and reference.get('schema') == 7)
                    or registry.MIME_REBIND in handle.mime_names()):
                _rearm_candidate(handle)
        expected = registry.MIME_RECORDS | {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
        prepared = expected | {registry.MIME_DEFAULT_APPLIED, registry.MIME_DEFAULT_PREPARE}
        if (handle.names() == {registry.COMMITTED}
                and handle.mime_names() == prepared | {registry.MIME_DEFAULT_METADATA}):
            _resume_applied_nested_default(handle)
            return
        if handle.names() == {registry.COMMITTED} and handle.mime_names() == prepared:
            # Reuse the saved plan and the original snapshot; the apply path
            # checks the target, identity, candidate and every record again.
            _apply_nested_default(handle)
            return
        if handle.names() != {registry.COMMITTED} or handle.mime_names() != expected:
            raise MimeRecoveryError('既定変更を開始できる候補登録ではありません')
        _raw, _record_value = _record(handle)
        applied = handle.read(registry.MIME_APPLIED)[0]
        try:
            planned = plan_default_change(applied, DESKTOP_ID)
        except MimePlanError as error:
            raise MimeRecoveryError(f'既定変更の予定を作成できません: {error}') from error
        _begin_nested_default(handle, planned)
        _apply_nested_default(handle)


def _restore_candidate_default(handle):
    """Undo only an explicit default change, preserving candidate registration."""
    if handle.names() != {registry.COMMITTED}:
        raise MimeRecoveryError('既定復元の操作記録が未完了です')
    _committed, record = _record(handle)
    reference = record.get('mime_recovery')
    if record['operation'] not in ('mime-change', 'update', 'prune') or not isinstance(reference, dict):
        raise MimeRecoveryError('既定復元の変更記録を確認できません')
    schema = reference.get('schema')
    if schema == 5:
        if registry.MIME_NEXT_METADATA not in handle.mime_names():
            _stage_nested_rebound(handle)
        _restore_nested_default(handle)
    elif schema in (4, 7):
        _load_rebound_state(handle)
    elif schema == 2:
        validate_for_launch(handle)
    else:
        raise MimeRecoveryError('候補付き既定変更の状態は未対応です')


def restore_candidate_registration(*, _experimental_guard=False):
    """Explicitly remove a candidate and restore the saved configuration."""
    _require_enabled()
    if _experimental_guard:
        if not ALLOW_GUARD_EXPERIMENT or not ALLOW_CANDIDATE_REMOVAL_EXPERIMENT:
            raise MimeRecoveryError('保護付き候補撤去の実験は利用できません')
        with registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
            _resume_guarded_candidate_removal_experiment(handle)
        return
    with registry.acquire(mime_recovery=True) as handle:
        if not _is_candidate_journal(handle):
            raise MimeRecoveryError('復元できる候補登録の記録がありません')
        _restore_candidate(handle)


def _restore_candidate(handle):
    """Restore supported candidate states; preserve every ambiguous state."""
    names = handle.names()
    if names == {registry.COMMITTED, registry.PENDING}:
        layout = installation_paths.release_layout()
        committed = handle.read(registry.COMMITTED)
        pending = handle.read(registry.PENDING)
        old = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        if pending[0] == committed[0]:
            _finalize_candidate_cleanup(handle)
            return
        if (old['operation'] in ('mime-change', 'update', 'prune') and isinstance(old['mime_recovery'], dict)
                and old['mime_recovery'].get('schema') in (4, 7)):
            _resume_candidate_removal(handle)
            _finalize_candidate_cleanup(handle)
            return
        raise MimeRecoveryError('候補復元の未完了状態を自動的に再開できません')
    if names != {registry.COMMITTED}:
        raise MimeRecoveryError('候補復元の操作記録が未完了です')
    _committed, record = _record(handle)
    reference = record.get('mime_recovery')
    if not isinstance(reference, dict):
        raise MimeRecoveryError('候補復元の確定参照がありません')
    schema = reference.get('schema')
    if record['operation'] in ('mime-change', 'update', 'prune') and schema == 2:
        _restore_candidate_association(handle)
    elif record['operation'] in ('mime-change', 'update', 'prune') and schema == 5:
        if registry.MIME_NEXT_METADATA not in handle.mime_names():
            _stage_nested_rebound(handle)
        _restore_nested_default(handle)
        _restore_rebound_settings(handle)
    elif record['operation'] in ('mime-change', 'update', 'prune') and schema in (4, 7):
        _restore_rebound_settings(handle)
    elif record['operation'] != 'mime-restore' or schema not in (3, 6):
        raise MimeRecoveryError('候補復元の状態は未対応です')
    _finalize_candidate_cleanup(handle)
