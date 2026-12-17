"""Formal, GUI-independent recovery of one pinned MIME configuration file.

This deliberately does not register a desktop candidate or change a default.
It records snapshots around an externally performed explicit GIO change, and
later restores only the three ``inode/directory`` association lines.  The
installation registry lock serialises Dpane operations; non-cooperating MIME
writers are detected before replacement but cannot be completely excluded.
"""
import hashlib
import json
import os
import secrets
import stat

import installation_operation
import installation_paths
import installation_registry as registry
from mime_restore_plan import MimePlanError, plan_associations


class MimeRecoveryError(ValueError):
    pass


MAX_BYTES = 1024 * 1024
ABSENT = b'\0dpane-mimeapps-absent\0'


def _read(fd, name):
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
        after = os.fstat(source)
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
        if len(data) > MAX_BYTES or identity(info) != identity(after) or identity(info) != identity(current):
            raise MimeRecoveryError('設定ファイルが読込み中に変更されました')
        return data
    finally:
        os.close(source)


def _config(record):
    path = record['config_directory']
    try:
        return installation_paths.open_existing_directory(path)
    except installation_paths.InstallationPathError as error:
        raise MimeRecoveryError(f'固定済み設定先を開けません: {error}') from error


def _record(handle):
    if handle.names() != {registry.COMMITTED}:
        raise MimeRecoveryError('未完了または不明なインストール操作があります')
    layout = installation_paths.release_layout()
    try:
        return installation_operation.parse(handle.read(registry.COMMITTED)[0], parent=layout.parent,
                                            forwarder_dir=layout.forwarder_dir)
    except installation_operation.OperationRecordError as error:
        raise MimeRecoveryError(f'インストール記録が不正です: {error}') from error


def _metadata(before, applied, config, before_absent):
    return (json.dumps({'schema': 1, 'config_directory': config, 'before_absent': before_absent,
                        'before_sha256': hashlib.sha256(before).hexdigest(),
                        'applied_sha256': hashlib.sha256(applied).hexdigest()},
                       sort_keys=True, separators=(',', ':')) + '\n').encode()


def _load(handle, record):
    expected = {registry.COMMITTED, registry.MIME_BEFORE, registry.MIME_APPLIED, registry.MIME_METADATA}
    if handle.names() != {registry.COMMITTED} or (set(os.listdir(handle.registry)) - {registry.RECORD} - expected):
        raise MimeRecoveryError('復旧記録を一意に特定できません')
    try:
        before = handle.read(registry.MIME_BEFORE)[0]
        applied = handle.read(registry.MIME_APPLIED)[0]
        raw = handle.read(registry.MIME_METADATA)[0]
        value = json.loads(raw.decode('utf-8'))
    except (registry.RegistryError, UnicodeDecodeError, ValueError) as error:
        raise MimeRecoveryError('復旧記録が不正です') from error
    if (not isinstance(value, dict) or set(value) != {'schema', 'config_directory', 'before_absent', 'before_sha256', 'applied_sha256'}
            or value['schema'] != 1 or value['config_directory'] != record['config_directory']
            or type(value['before_absent']) is not bool
            or value['before_sha256'] != hashlib.sha256(before).hexdigest()
            or value['applied_sha256'] != hashlib.sha256(applied).hexdigest()):
        raise MimeRecoveryError('復旧記録の整合性を確認できません')
    return (None if value['before_absent'] else before), applied


def begin():
    """Store the explicit pre-change snapshot; refuse any existing recovery."""
    raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')
    with registry.acquire() as handle:
        record = _record(handle)
        if set(os.listdir(handle.registry)) != {registry.RECORD, registry.COMMITTED}:
            raise MimeRecoveryError('既存の復旧記録または不明な項目があります')
        config = _config(record)
        try:
            installation_paths.verify_directory_path(record['config_directory'], config)
            before = _read(config, 'mimeapps.list')
            # An absent file is a first-class snapshot; bytes use an explicit
            # empty marker plus metadata rather than treating it as empty text.
            handle.create(registry.MIME_BEFORE, ABSENT if before is None else before)
        finally:
            os.close(config)


def capture_applied():
    """Seal the post-GIO snapshot after verifying a target association exists."""
    raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')
    with registry.acquire() as handle:
        record = _record(handle)
        if set(os.listdir(handle.registry)) != {registry.RECORD, registry.COMMITTED, registry.MIME_BEFORE}:
            raise MimeRecoveryError('変更前の復旧記録を一意に特定できません')
        config = _config(record)
        try:
            stored_before = handle.read(registry.MIME_BEFORE)[0]
            # The before snapshot has no separate marker until sealing.  An
            # empty configuration file is valid and is therefore distinct
            # from absent only when the caller records absence explicitly.
            before_absent = stored_before == ABSENT
            before = None if before_absent else stored_before
            applied = _read(config, 'mimeapps.list')
            if applied is None or plan_associations(before, applied, applied).status != 'restore-target':
                raise MimeRecoveryError('変更後の対象設定を確認できません')
            handle.create(registry.MIME_APPLIED, applied)
            handle.create(registry.MIME_METADATA, _metadata(stored_before, applied, record['config_directory'], before_absent))
            # Metadata is immutable by design, so a second metadata file would
            # be needed to revise it.  The digest-bearing applied snapshot is
            # independently checked on restore.
        except MimePlanError as error:
            raise MimeRecoveryError(f'変更後設定を解釈できません: {error}') from error
        finally:
            os.close(config)


def restore():
    """Restore only unchanged target keys and leave the durable evidence."""
    raise MimeRecoveryError('MIME復旧候補は対象と記録の安全性を検証中です')
    with registry.acquire() as handle:
        record = _record(handle)
        before, applied = _load(handle, record)
        config = _config(record)
        try:
            installation_paths.verify_directory_path(record['config_directory'], config)
            current = _read(config, 'mimeapps.list')
            result = plan_associations(before or None, applied, current)
            if result.status != 'restore-target':
                raise MimeRecoveryError('対象設定が他者に変更されたため復元を停止しました')
            if result.content == current:
                return result.status
            temporary = '.dpane-mime-' + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=config)
            try:
                os.write(fd, result.content)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(config)
            if _read(config, 'mimeapps.list') != current:
                raise MimeRecoveryError('設定が変更されたため復元を停止しました')
            if current is None:
                os.link(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config, follow_symlinks=False)
                os.unlink(temporary, dir_fd=config)
            else:
                os.replace(temporary, 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
            os.fsync(config)
            return result.status
        except MimePlanError as error:
            raise MimeRecoveryError(f'設定を解釈できません: {error}') from error
        finally:
            os.close(config)
