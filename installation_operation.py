"""Formal v1 operation-record syntax.

This is deliberately a pure validator.  It neither creates records nor treats
a syntactically valid record as proof that any filesystem object is owned.
"""
import hashlib
import json
import re

import installation_contract


class OperationRecordError(ValueError):
    pass


FORMAT = 'dpane-install-operation'
SCHEMA = 1
MAX_BYTES = 1024 * 1024
_SHA256 = re.compile(r'[0-9a-f]{64}\Z')
_OPERATIONS = frozenset(('install', 'reinstall', 'update', 'prune', 'uninstall',
                         'mime-change', 'mime-restore'))


def _absolute(value, name):
    if (not isinstance(value, str) or not value.startswith('/') or '\0' in value
            or any(part in ('', '.', '..') for part in value.split('/')[1:])):
        raise OperationRecordError(f'{name}が不正です')


def _sha256(value, name):
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise OperationRecordError(f'{name}が不正です')


def _inventory(value, name):
    try:
        installation_contract.validate_inventory(value)
    except installation_contract.ContractError as error:
        raise OperationRecordError(f'{name}が不正です') from error


def _forwarder(value):
    if (not isinstance(value, dict) or set(value) != {'name', 'mode', 'sha256'}
            or value['name'] != 'dpane' or type(value['mode']) is not int
            or value['mode'] != 0o700):
        raise OperationRecordError('転送ファイル記録が不正です')
    _sha256(value['sha256'], '転送ファイルの内容識別')


def _previous(value, operation):
    if operation == 'install':
        if value is not None:
            raise OperationRecordError('初回操作にpreviousは指定できません')
    else:
        if not isinstance(value, dict) or set(value) != {'sha256'}:
            raise OperationRecordError('previousが不正です')
        _sha256(value['sha256'], 'previous')


def _mime(value, config_directory):
    """Validate the immutable MIME journal reference, not its file contents.

    Version 1 is a legacy syntax only. Version 2 binds the snapshots and
    metadata for an active restoration; version 3 retains the same binding
    for a completed restoration and its ordered cleanup. Validation here is
    syntactic; the recovery code checks the private files and their hashes.
    """
    if value is None:
        return
    if (not isinstance(value, dict) or type(value.get('schema')) is not int
            or value['schema'] not in (1, 2, 3)
            or set(value) != ({'schema', 'target_directory', 'file_name', 'before_sha256', 'applied_sha256'}
                              | ({'metadata_sha256'} if value['schema'] in (2, 3) else set())
                              | ({'phase'} if value['schema'] == 3 else set()))
            or value['file_name'] != 'mimeapps.list'):
        raise OperationRecordError('MIME復旧記録が不正です')
    _absolute(value['target_directory'], 'MIME設定先')
    _sha256(value['before_sha256'], 'MIME変更前記録')
    _sha256(value['applied_sha256'], 'MIME変更後記録')
    if value['schema'] in (2, 3):
        _sha256(value['metadata_sha256'], 'MIME復旧メタデータ')
    if value['schema'] == 3 and value['phase'] != 'restored':
        raise OperationRecordError('MIME後処理状態が不正です')


def validate(value, *, parent, forwarder_dir):
    """Validate one decoded record against fixed policy-derived locations."""
    required = {'format', 'schema', 'operation', 'parent', 'forwarder_dir', 'contract',
                'runtime_files', 'retained', 'forwarder', 'config_directory', 'mime_recovery',
                'prune', 'uninstall', 'previous'}
    if not isinstance(value, dict) or set(value) != required:
        raise OperationRecordError('操作記録の項目が不正です')
    if value['format'] != FORMAT or type(value['schema']) is not int or value['schema'] != SCHEMA:
        raise OperationRecordError('操作記録形式が未対応です')
    operation = value['operation']
    if operation not in _OPERATIONS:
        raise OperationRecordError('操作種別が不正です')
    if value['parent'] != str(parent) or value['forwarder_dir'] != str(forwarder_dir):
        raise OperationRecordError('固定配置先が一致しません')
    _absolute(value['parent'], '本体の親')
    _absolute(value['forwarder_dir'], '転送ファイルの親')
    try:
        installation_contract.validate(value['contract'])
    except installation_contract.ContractError as error:
        raise OperationRecordError('インストール契約が不正です') from error
    _inventory(value['runtime_files'], '稼働版一覧')
    if not isinstance(value['retained'], dict):
        raise OperationRecordError('保持版一覧が不正です')
    active = value['contract']['version']
    if active in value['retained']:
        raise OperationRecordError('稼働版が保持版に重複しています')
    for version, files in value['retained'].items():
        if not isinstance(version, str) or version == active:
            raise OperationRecordError('保持版名が不正です')
        try:
            installation_contract.validate(dict(value['contract'], version=version))
        except installation_contract.ContractError as error:
            raise OperationRecordError('保持版名が不正です') from error
        _inventory(files, '保持版一覧')
    _forwarder(value['forwarder'])
    _absolute(value['config_directory'], '設定先')
    _mime(value['mime_recovery'], value['config_directory'])
    _previous(value['previous'], operation)
    if operation == 'prune':
        detail = value['prune']
        if (not isinstance(detail, dict) or set(detail) != {'version', 'files'}
                or detail['version'] in value['retained']):
            raise OperationRecordError('旧版削除記録が不正です')
        try:
            installation_contract.validate(dict(value['contract'], version=detail['version']))
        except installation_contract.ContractError as error:
            raise OperationRecordError('旧版削除記録が不正です') from error
        _inventory(detail['files'], '旧版削除一覧')
    elif value['prune'] is not None:
        raise OperationRecordError('この操作に旧版削除記録は指定できません')
    if operation == 'uninstall':
        detail = value['uninstall']
        if (not isinstance(detail, dict) or set(detail) != {'versions', 'entry_files', 'forwarder'}
                or not isinstance(detail['versions'], dict) or not detail['versions']
                or detail['entry_files'] != value['contract']['entry_files']
                or detail['forwarder'] != value['forwarder']):
            raise OperationRecordError('アンインストール記録が不正です')
        for version, files in detail['versions'].items():
            try:
                installation_contract.validate(dict(value['contract'], version=version))
            except installation_contract.ContractError as error:
                raise OperationRecordError('アンインストール対象版が不正です') from error
            _inventory(files, 'アンインストール対象一覧')
    elif value['uninstall'] is not None:
        raise OperationRecordError('この操作にアンインストール記録は指定できません')
    return value


def parse(data, *, parent, forwarder_dir):
    """Decode strict UTF-8 JSON, reject duplicate keys, then validate it."""
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise OperationRecordError('操作記録が大きすぎます')
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = item
        return result
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
    except (UnicodeDecodeError, ValueError, TypeError) as error:
        raise OperationRecordError('操作記録はUTF-8 JSONではありません') from error
    return validate(value, parent=parent, forwarder_dir=forwarder_dir)


def previous_digest(committed_bytes):
    """Return the exact-byte digest required when beginning a successor operation."""
    if not isinstance(committed_bytes, bytes):
        raise OperationRecordError('確定記録が不正です')
    return hashlib.sha256(committed_bytes).hexdigest()
