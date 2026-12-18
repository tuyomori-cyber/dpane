"""Experimental contract validation; it does not establish ownership.

Only records protected by the installation registry and made by the agreed
creation procedure can be used as evidence. This module performs no I/O.
"""
import re


class ContractError(ValueError):
    pass


SCHEMA = 1
ENTRY_FORMAT = 1
RECORD_FORMAT = 1
PAYLOAD_ABI = 1
CANDIDATE_SCHEMA = 1
ADMIN_FORMAT = 1
_VERSION = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')
_SHA256 = re.compile(r'[0-9a-f]{64}\Z')


def _integer(value, supported, name):
    if type(value) is not int or value != supported:
        raise ContractError(f'未対応の{name}です')


def _inventory(value):
    if not isinstance(value, dict) or not value:
        raise ContractError('入口の一覧が不正です')
    for name, item in value.items():
        if (not isinstance(name, str) or not name or name.startswith('/')
                or '\0' in name or any(part in ('', '.', '..')
                                       for part in (name[:-1] if name.endswith('/') else name).split('/'))
                or not isinstance(item, dict)):
            raise ContractError('入口の一覧が不正です')
        kind = item.get('type')
        mode = item.get('mode')
        if type(mode) is not int or mode < 0 or mode > 0o7777 or mode & 0o022:
            raise ContractError('入口の権限が不正です')
        if kind == 'directory':
            if not name.endswith('/') or set(item) != {'type', 'mode'}:
                raise ContractError('入口のディレクトリ一覧が不正です')
        elif kind == 'file':
            if (name.endswith('/') or set(item) != {'type', 'mode', 'sha256'}
                    or not isinstance(item['sha256'], str) or not _SHA256.fullmatch(item['sha256'])):
                raise ContractError('入口のファイル一覧が不正です')
        else:
            raise ContractError('入口の種別が不正です')


def validate_inventory(value):
    """Validate a non-empty owned-file inventory without assigning a role."""
    _inventory(value)
    return value


def validate(record):
    """Validate the complete contract without asserting its origin or ownership."""
    if not isinstance(record, dict) or set(record) != {
            'schema', 'entry_format', 'record_format', 'payload_abi', 'version', 'entry_files'}:
        raise ContractError('インストール契約が不正です')
    _integer(record['schema'], SCHEMA, '契約形式')
    _integer(record['entry_format'], ENTRY_FORMAT, '入口形式')
    _integer(record['record_format'], RECORD_FORMAT, '管理記録形式')
    _integer(record['payload_abi'], PAYLOAD_ABI, '本体インターフェース')
    version = record['version']
    if (not isinstance(version, str) or not _VERSION.fullmatch(version)
            or version.endswith('.staging')):
        raise ContractError('本体の版名が不正です')
    _inventory(record['entry_files'])
    return record


def validate_update(installed, candidate):
    """Check a candidate before mutation; normal updates keep the entry unchanged."""
    validate(installed)
    validate(candidate)
    if installed['entry_files'] != candidate['entry_files']:
        raise ContractError('通常更新で入口を変更できません')
    if installed['version'] == candidate['version']:
        raise ContractError('同じ版への更新はできません')


def validate_candidate_requirements(requirements, version):
    """Validate requirements supplied by a candidate, never infer ownership.

    The supported combination is explicit; accepting each number separately
    must not silently admit an untested future combination.
    """
    fields = {'schema', 'entry_format', 'record_format', 'payload_abi',
              'admin_format', 'version'}
    if not isinstance(requirements, dict) or set(requirements) != fields:
        raise ContractError('配布候補の要求情報が不正です')
    expected = (CANDIDATE_SCHEMA, ENTRY_FORMAT, RECORD_FORMAT, PAYLOAD_ABI, ADMIN_FORMAT)
    actual = tuple(requirements[key] for key in
                   ('schema', 'entry_format', 'record_format', 'payload_abi', 'admin_format'))
    if any(type(value) is not int for value in actual) or actual != expected:
        raise ContractError('配布候補が要求する形式の組合せに対応していません')
    candidate_version = requirements['version']
    if (not isinstance(candidate_version, str) or not _VERSION.fullmatch(candidate_version)
            or candidate_version.endswith('.staging') or candidate_version != version):
        raise ContractError('配布候補の版が指定と一致しません')
    return requirements
