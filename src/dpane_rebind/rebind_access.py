"""Validation shared by the new fixed entry and independent manager."""
import os
import re

import installation_operation as operation
import installation_registry as registry
from dpane_rebind import rebind_journal as journal, rebind_restoration as restoration


class AccessError(Exception):
    pass


def read_stable(handle, layout, *, uninstall_pending=False):
    """Read only a complete, authenticated stable C under the held lock."""
    names = handle.names()
    allowed = ({registry.COMMITTED, registry.PENDING},
               {registry.COMMITTED, registry.PENDING, registry.UNINSTALL_FORWARDER})
    if names != {registry.COMMITTED} and (not uninstall_pending or names not in allowed):
        raise AccessError('未完了の操作記録があります')
    record = journal._decode(handle.read(registry.COMMITTED)[0])
    mime = record.get('mime_recovery')
    if not isinstance(mime, dict) or mime.get('format') != 'dpane-current-rebind':
        raise AccessError('新形式の確定記録ではありません')
    seal = mime.get('seal')
    if (not isinstance(seal, dict) or set(seal) != {'name', 'sha256', 'identity'}
            or seal['name'] != registry.REBIND_SEAL or not isinstance(seal['sha256'], str)
            or not re.fullmatch(r'[0-9a-f]{64}', seal['sha256'])
            or not isinstance(seal['identity'], list) or len(seal['identity']) != 2
            or any(type(item) is not int or item < 0 for item in seal['identity'])):
        raise AccessError('確定記録の参照が不正です')
    core = dict(mime)
    del core['seal']
    journal._validate_next(dict(record, mime_recovery=core))
    if record['parent'] != str(layout.parent) or record['forwarder_dir'] != str(layout.forwarder_dir):
        raise AccessError('配置先と確定記録が一致しません')
    names = handle.mime_names()
    if mime['state'] == 'none':
        if names:
            raise AccessError('撤去後の未知または途中のMIME記録があります')
        return record
    if uninstall_pending:
        raise AccessError('候補撤去前のアンインストールは再開できません')
    expected_barrier = {'schema': 1, 'format': 'dpane-rebind-format', 'uid': os.getuid(),
                        'registry': [os.fstat(handle.registry).st_dev, os.fstat(handle.registry).st_ino]}
    if registry.REBIND_FORMAT not in names or journal._decode(handle.read(registry.REBIND_FORMAT)[0]) != expected_barrier:
        raise AccessError('新形式の管理領域の識別が一致しません')
    reg, _, _, _ = restoration.read_registration(handle, mime['registration'])
    expected = {registry.REBIND_FORMAT, registry.REBIND_REGISTRATION}
    expected.update(x['name'] for x in (reg['before'], reg['protected'], reg['after']) if x is not None)
    if mime['default'] is not None:
        default, _, _ = restoration.read_default(handle, mime['default'])
        if default['registration'] != mime['registration']:
            raise AccessError('既定変更と登録の復元情報が一致しません')
        expected.add(registry.REBIND_DEFAULT)
        expected.update(default[k]['name'] for k in ('before', 'after'))
    if names != expected:
        raise AccessError('未知または未完了の新形式記録があります')
    handle.validate()
    return record
