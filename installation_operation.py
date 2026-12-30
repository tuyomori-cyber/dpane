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
    for a completed restoration and ordered cleanup. Versions 4 and 5 bind
    rebound and nested default states; version 6 marks a restored candidate,
    and version 7 binds reusable rebound history. This is syntactic validation;
    callers must check the referenced files and their hashes.
    """
    if value is None:
        return
    if (not isinstance(value, dict) or type(value.get('schema')) is not int
            or value['schema'] not in (1, 2, 3, 4, 5, 6, 7)
            or set(value) != ({'schema', 'target_directory', 'file_name', 'before_sha256', 'applied_sha256'}
                              | ({'metadata_sha256'} if value['schema'] in (2, 3, 4, 5, 6, 7) else set())
                              | ({'phase'} if value['schema'] in (3, 4, 5, 6, 7) else set())
                              | ({'next_metadata_sha256'} if value['schema'] in (4, 6, 7) else set())
                              | ({'default_prepare_sha256', 'default_applied_sha256', 'default_metadata_sha256'}
                                 if value['schema'] in (5, 6, 7) else set())
                              | ({'source_sha256'} if value['schema'] == 7
                                 or (value['schema'] == 6 and 'source_sha256' in value) else set()))
            or value['file_name'] != 'mimeapps.list'):
        raise OperationRecordError('MIME復旧記録が不正です')
    _absolute(value['target_directory'], 'MIME設定先')
    _sha256(value['before_sha256'], 'MIME変更前記録')
    _sha256(value['applied_sha256'], 'MIME変更後記録')
    if value['schema'] in (2, 3, 4, 5, 6, 7):
        _sha256(value['metadata_sha256'], 'MIME復旧メタデータ')
    if value['schema'] == 3 and value['phase'] != 'restored':
        raise OperationRecordError('MIME後処理状態が不正です')
    if value['schema'] == 4:
        _sha256(value['next_metadata_sha256'], 'MIME復元後メタデータ')
        if value['phase'] != 'rebound':
            raise OperationRecordError('MIME復元後の状態が不正です')
    if value['schema'] == 5:
        for field in ('default_prepare_sha256', 'default_applied_sha256', 'default_metadata_sha256'):
            _sha256(value[field], '既定変更の復旧情報')
        if value['phase'] != 'default':
            raise OperationRecordError('既定変更の状態が不正です')
    if value['schema'] == 6:
        for field in ('next_metadata_sha256', 'default_prepare_sha256',
                      'default_applied_sha256', 'default_metadata_sha256'):
            _sha256(value[field], '候補復元の復旧情報')
        if value['phase'] != 'settings-restored':
            raise OperationRecordError('設定復元の状態が不正です')
        if 'source_sha256' in value:
            _sha256(value['source_sha256'], '候補復元元記録')
    if value['schema'] == 7:
        for field in ('next_metadata_sha256', 'default_prepare_sha256', 'default_applied_sha256',
                      'default_metadata_sha256', 'source_sha256'):
            _sha256(value[field], '再利用する候補復元記録')
        if value['phase'] != 'rebound-bound':
            raise OperationRecordError('候補復元後の状態が不正です')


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


def observe_maintenance_transition(source_bytes, successor_bytes, *, parent, forwarder_dir):
    """Check an update/prune record pair without authorizing any filesystem change.

    The caller must independently authenticate both records and the candidate,
    settings and runtime state; syntactic lineage alone is not ownership proof.
    """
    source = parse(source_bytes, parent=parent, forwarder_dir=forwarder_dir)
    successor = parse(successor_bytes, parent=parent, forwarder_dir=forwarder_dir)
    if source['operation'] == 'uninstall' or successor['operation'] not in ('update', 'prune'):
        raise OperationRecordError('更新または旧版整理の前後関係ではありません')
    previous = {'sha256': previous_digest(source_bytes)}
    if successor['operation'] == 'update':
        try:
            installation_contract.validate_update(source['contract'], successor['contract'])
        except installation_contract.ContractError as error:
            raise OperationRecordError('更新契約が一致しません') from error
        version = successor['contract']['version']
        retained = dict(source['retained'])
        retained[source['contract']['version']] = source['runtime_files']
        if version in retained:
            raise OperationRecordError('更新先は稼働中または保持中の版です')
        expected = dict(source, operation='update', contract=successor['contract'],
                        runtime_files=successor['runtime_files'], retained=retained,
                        prune=None, uninstall=None, previous=previous)
    else:
        detail = successor['prune']
        version = detail['version']
        if source['retained'].get(version) != detail['files']:
            raise OperationRecordError('削除対象が元の保持版と一致しません')
        retained = dict(source['retained'])
        del retained[version]
        expected = dict(source, operation='prune', retained=retained, prune=detail,
                        uninstall=None, previous=previous)
    if successor != expected:
        raise OperationRecordError('更新または旧版整理の記録の前後関係が一致しません')
    return successor['operation']


def describe_maintenance_delta(source_bytes, successor_bytes, *, parent, forwarder_dir):
    """Describe a canonical maintenance transition; this authorizes no changes."""
    kind = observe_maintenance_transition(source_bytes, successor_bytes,
                                          parent=parent, forwarder_dir=forwarder_dir)
    successor = parse(successor_bytes, parent=parent, forwarder_dir=forwarder_dir)
    canonical = (json.dumps(successor, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if canonical != successor_bytes:
        raise OperationRecordError('後継操作記録が正規の形式ではありません')
    value = {'operation': kind, 'sha256': previous_digest(successor_bytes)}
    if kind == 'update':
        value.update(contract=successor['contract'], runtime_files=successor['runtime_files'])
    else:
        value['version'] = successor['prune']['version']
    return value


def replay_maintenance_delta(source_bytes, delta, *, parent, forwarder_dir):
    """Reconstruct and validate one transition; the result is not ownership proof."""
    source = parse(source_bytes, parent=parent, forwarder_dir=forwarder_dir)
    if not isinstance(delta, dict) or delta.get('operation') not in ('update', 'prune'):
        raise OperationRecordError('保守差分が不正です')
    kind = delta['operation']
    fields = {'operation', 'sha256'} | ({'contract', 'runtime_files'} if kind == 'update' else {'version'})
    if set(delta) != fields:
        raise OperationRecordError('保守差分の項目が不正です')
    _sha256(delta['sha256'], '保守差分の後継ハッシュ')
    if kind == 'update':
        retained = dict(source['retained'])
        retained[source['contract']['version']] = source['runtime_files']
        result = dict(source, operation='update', contract=delta['contract'], runtime_files=delta['runtime_files'],
                      retained=retained, prune=None, uninstall=None,
                      previous={'sha256': previous_digest(source_bytes)})
    else:
        version = delta['version']
        if not isinstance(version, str) or version not in source['retained']:
            raise OperationRecordError('保守差分の削除対象が不正です')
        retained = dict(source['retained'])
        files = retained.pop(version)
        result = dict(source, operation='prune', retained=retained, prune={'version': version, 'files': files},
                      uninstall=None, previous={'sha256': previous_digest(source_bytes)})
    data = (json.dumps(result, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if previous_digest(data) != delta['sha256']:
        raise OperationRecordError('保守差分の後継記録が一致しません')
    if observe_maintenance_transition(source_bytes, data, parent=parent, forwarder_dir=forwarder_dir) != kind:
        raise OperationRecordError('保守差分の遷移が一致しません')
    return data
