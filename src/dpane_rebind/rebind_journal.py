"""R/C/J publication primitives; callers must validate operation-specific state.

The operation-specific verifier must independently check the filesystem and
settings described by the immutable plan/seal under the same registry lock.
This module alone cannot authorise changing or deleting application data.
"""
import hashlib
import json
import os
import re
import uuid

import installation_foundation as foundation
import installation_operation as operation
import installation_registry as registry


class RebindError(Exception):
    pass


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True) + '\n').encode()


def _decode(data):
    try:
        obj = json.loads(data, object_pairs_hook=foundation._unique_pairs)
        if not isinstance(obj, dict) or _encode(obj) != data:
            raise ValueError('not canonical')
        return obj
    except (ValueError, TypeError, UnicodeError) as exc:
        raise RebindError('記録の形式が不正です') from exc


def _ref(name, value):
    data, ident = value
    return {'name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'identity': ident}


def _matches(handle, ref):
    if (not isinstance(ref, dict) or set(ref) != {'name', 'sha256', 'identity'}
            or ref['name'] not in registry.RECORD_FILES):
        raise RebindError('記録参照が不正です')
    try:
        value = handle.read(ref['name'])
    except registry.RegistryError as exc:
        raise RebindError('記録を確認できません') from exc
    if _ref(ref['name'], value) != ref:
        raise RebindError('記録の内容または実体が一致しません')
    return value


def _validate_publish(p):
    fields = {'schema', 'format', 'id', 'before', 'seal', 'pending', 'transition'}
    if (not isinstance(p, dict) or set(p) != fields or type(p['schema']) is not int
            or p['schema'] != 1 or p['format'] != 'dpane-rebind-publish'
            or not isinstance(p['id'], str) or len(p['id']) != 32):
        raise RebindError('公開許可が不正です')
    for field, name in (('before', registry.COMMITTED), ('seal', registry.REBIND_SEAL),
                        ('pending', registry.PENDING), ('transition', registry.TRANSITION)):
        ref = p[field]
        if not isinstance(ref, dict) or set(ref) != {'name', 'sha256', 'identity'} or ref['name'] != name:
            raise RebindError('公開許可の参照が不正です')


def _validate_seal(seal):
    fields = {'schema', 'format', 'id', 'core', 'cleanup', 'retained', 'evidence'}
    if (not isinstance(seal, dict) or set(seal) != fields or type(seal['schema']) is not int
            or seal['schema'] != 1 or seal['format'] != 'dpane-rebind-seal'
            or not isinstance(seal['id'], str) or len(seal['id']) != 32
            or not isinstance(seal['cleanup'], list) or not isinstance(seal['retained'], list)
            or not isinstance(seal['evidence'], dict)):
        raise RebindError('後処理記録が不正です')
    names = []
    for ref in seal['cleanup']:
        if not isinstance(ref, dict) or set(ref) != {'name', 'sha256', 'identity'}:
            raise RebindError('後処理参照が不正です')
        names.append(ref['name'])
    tail = [registry.REBIND_JOURNAL, registry.REBIND_SOURCE]
    if names and names[-1] == registry.REBIND_FORMAT:
        tail.append(registry.REBIND_FORMAT)
    if (len(names) < len(tail) or names[-len(tail):] != tail or len(names) != len(set(names))
            or any(n not in registry.REBIND_RECORDS - {registry.REBIND_SEAL, registry.REBIND_PUBLISH}
                   for n in names)):
        raise RebindError('後処理順序が不正です')
    retained = []
    for ref in seal['retained']:
        if not isinstance(ref, dict) or set(ref) != {'name', 'sha256', 'identity'}:
            raise RebindError('保持する記録の参照が不正です')
        retained.append(ref['name'])
    if (len(retained) != len(set(retained)) or set(retained) & set(names)
            or any(n not in registry.REBIND_RECORDS - {registry.REBIND_SEAL, registry.REBIND_PUBLISH,
                       registry.REBIND_SOURCE, registry.REBIND_JOURNAL} for n in retained)):
        raise RebindError('保持する記録が不正です')


def _core(record):
    value = dict(record)
    mime = dict(value['mime_recovery'])
    mime.pop('seal', None)
    value['mime_recovery'] = mime
    return hashlib.sha256(_encode(value)).hexdigest()


def _referenced_names(value):
    if isinstance(value, dict):
        result = {value['name']} if set(value) == {'name', 'sha256', 'identity'} else set()
        for child in value.values():
            result.update(_referenced_names(child))
        return result
    if isinstance(value, list):
        result = set()
        for child in value:
            result.update(_referenced_names(child))
        return result
    return set()


def _check_references(handle, value):
    if isinstance(value, dict):
        if set(value) == {'name', 'sha256', 'identity'}:
            _matches(handle, value)
        else:
            for child in value.values():
                _check_references(handle, child)
    elif isinstance(value, list):
        for child in value:
            _check_references(handle, child)


def _check(callback, phase, evidence):
    if not callable(callback) or callback(phase, evidence) is not True:
        raise RebindError('対象の検証が成立しません')


def _check_known(handle, seal, record):
    known = (_referenced_names(record) | _referenced_names(seal['cleanup'])
             | _referenced_names(seal['retained'])
             | {registry.REBIND_FORMAT, registry.REBIND_SEAL, registry.REBIND_PUBLISH})
    if foundation._entries(handle.registry) & registry.REBIND_RECORDS - known:
        raise RebindError('未検証の新形式記録があります')


def _validate_next(record):
    try:
        mime = record['mime_recovery']
        fields = {'schema', 'format', 'state', 'target_directory', 'file_name', 'registration', 'default',
                  'candidate'}
        if (not isinstance(mime, dict) or set(mime) != fields or type(mime['schema']) is not int
                or mime['schema'] != 8 or mime['format'] != 'dpane-current-rebind'
                or mime['state'] not in {'candidate', 'dpane-default', 'external-default', 'none'}
                or mime['file_name'] != 'mimeapps.list'):
            raise ValueError('mime')
        operation._absolute(mime['target_directory'], 'MIME設定先')
        registration, default = mime['registration'], mime['default']
        candidate = mime['candidate']
        if ((mime['state'] == 'none' and (registration is not None or default is not None))
                or (mime['state'] != 'none' and registration is None)
                or (mime['state'] == 'candidate' and default is not None)
                or (mime['state'] == 'external-default' and default is not None)
                or (mime['state'] == 'dpane-default' and default is None)):
            raise ValueError('R')
        if mime['state'] == 'none':
            if candidate is not None:
                raise ValueError('candidate')
        elif (not isinstance(candidate, dict)
              or set(candidate) != {'desktop_id', 'sha256', 'identity', 'parent_identity'}
              or not isinstance(candidate['desktop_id'], str)
              or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.desktop', candidate['desktop_id'])
              or not isinstance(candidate['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', candidate['sha256'])
              or not isinstance(candidate['identity'], list) or len(candidate['identity']) != 3
              or not isinstance(candidate['parent_identity'], list) or len(candidate['parent_identity']) != 2
              or any(type(n) is not int or n < 0 for n in candidate['identity'] + candidate['parent_identity'])
              or candidate['identity'][2] != 0o600):
            raise ValueError('candidate')
        for ref, name in ((registration, registry.REBIND_REGISTRATION), (default, registry.REBIND_DEFAULT)):
            if ref is not None and (not isinstance(ref, dict)
                    or set(ref) != {'name', 'sha256', 'identity'} or ref['name'] != name):
                raise ValueError('R ref')
        base = dict(record, mime_recovery=None)
        operation.validate(base, parent=base['parent'], forwarder_dir=base['forwarder_dir'])
    except (KeyError, TypeError, ValueError, operation.OperationRecordError) as exc:
        raise RebindError('新状態の形式が不正です') from exc


class RebindJournal:
    """Exclusive, explicit experimental protocol. No automatic adoption."""
    def __init__(self, handle):
        if not handle.exclusive or not handle.rebind_recovery:
            raise RebindError('専用の排他ロックが必要です')
        self.h = handle
        handle.validate()

    def _names(self):
        self.h.validate()
        return foundation._entries(self.h.registry)

    def begin(self, kind, evidence, verify):
        if not isinstance(kind, str) or not kind or not isinstance(evidence, dict):
            raise RebindError('操作予定が不正です')
        names = self._names()
        forbidden = {registry.REBIND_SOURCE, registry.REBIND_JOURNAL, registry.REBIND_SEAL,
                     registry.REBIND_PUBLISH, registry.PENDING, registry.TRANSITION}
        if names & forbidden or registry.COMMITTED not in names:
            raise RebindError('未完了の操作があります')
        old = self.h.read(registry.COMMITTED)
        _check(verify, 'before', evidence)
        self.h.create(registry.REBIND_SOURCE, old[0])
        source = _ref(registry.REBIND_SOURCE, self.h.read(registry.REBIND_SOURCE))
        journal = {'schema': 1, 'format': 'dpane-rebind-journal', 'id': uuid.uuid4().hex,
                   'kind': kind, 'before': _ref(registry.COMMITTED, old),
                   'source': source, 'evidence': evidence}
        self.h.create(registry.REBIND_JOURNAL, _encode(journal))
        return journal['id']

    def stage(self, next_record, cleanup_names, evidence, verify, *, retained_names=()):
        names = self._names()
        if names & {registry.REBIND_SEAL, registry.REBIND_PUBLISH, registry.PENDING, registry.TRANSITION}:
            raise RebindError('操作候補が残っています')
        journal_raw = self.h.read(registry.REBIND_JOURNAL)
        journal = _decode(journal_raw[0])
        if (set(journal) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
                or journal['schema'] != 1 or journal['format'] != 'dpane-rebind-journal'):
            raise RebindError('操作予定が不正です')
        _matches(self.h, journal['before'])
        source = _matches(self.h, journal['source'])
        if source[0] != self.h.read(registry.COMMITTED)[0]:
            raise RebindError('旧状態の写しが一致しません')
        if (not isinstance(next_record, dict) or not isinstance(next_record.get('mime_recovery'), dict)
                or next_record['mime_recovery'].get('schema') != 8
                or 'seal' in next_record['mime_recovery'] or not isinstance(evidence, dict)):
            raise RebindError('新状態が不正です')
        _validate_next(next_record)
        if next_record['previous'] != {'sha256': hashlib.sha256(source[0]).hexdigest()}:
            raise RebindError('新状態が現在の確定状態に結合されていません')
        allowed = registry.REBIND_RECORDS - {registry.REBIND_JOURNAL, registry.REBIND_SOURCE,
                                              registry.REBIND_SEAL, registry.REBIND_PUBLISH}
        if (not isinstance(cleanup_names, list) or len(cleanup_names) != len(set(cleanup_names))
                or any(n not in allowed for n in cleanup_names)
                or set(cleanup_names) & _referenced_names(next_record)):
            raise RebindError('後処理対象が不正です')
        if (not isinstance(retained_names, (list, tuple)) or len(retained_names) != len(set(retained_names))
                or any(n not in allowed for n in retained_names) or set(retained_names) & set(cleanup_names)
                or any(n not in names for n in retained_names)):
            raise RebindError('保持する記録が不正です')
        accounted = (set(cleanup_names) | set(retained_names) | _referenced_names(next_record)
                     | {registry.REBIND_FORMAT, registry.REBIND_JOURNAL, registry.REBIND_SOURCE})
        if names & registry.REBIND_RECORDS - accounted:
            raise RebindError('未検証の新形式記録があります')
        # Caller must verify that no object retained by C1 is included.
        _check(verify, 'before-publication', {'journal': journal, 'next': next_record,
                                              'cleanup': cleanup_names, 'retained': list(retained_names),
                                              'evidence': evidence})
        cleanup = [_ref(n, self.h.read(n)) for n in cleanup_names if n != registry.REBIND_FORMAT]
        cleanup.extend([_ref(registry.REBIND_JOURNAL, journal_raw), journal['source']])
        if registry.REBIND_FORMAT in cleanup_names:
            cleanup.append(_ref(registry.REBIND_FORMAT, self.h.read(registry.REBIND_FORMAT)))
        retained = [_ref(n, self.h.read(n)) for n in retained_names]
        seal = {'schema': 1, 'format': 'dpane-rebind-seal', 'id': journal['id'],
                'core': _core(next_record), 'cleanup': cleanup, 'retained': retained, 'evidence': evidence}
        self.h.create(registry.REBIND_SEAL, _encode(seal))
        seal_ref = _ref(registry.REBIND_SEAL, self.h.read(registry.REBIND_SEAL))
        next_record = dict(next_record, mime_recovery=dict(next_record['mime_recovery'], seal=seal_ref))
        self.h.create(registry.PENDING, _encode(next_record))
        pending = self.h.read(registry.PENDING)
        self.h.create(registry.TRANSITION, pending[0])
        transition = self.h.read(registry.TRANSITION)
        publish = {'schema': 1, 'format': 'dpane-rebind-publish', 'id': journal['id'],
                   'before': journal['before'], 'seal': seal_ref,
                   'pending': _ref(registry.PENDING, pending),
                   'transition': _ref(registry.TRANSITION, transition)}
        self.h.create(registry.REBIND_PUBLISH, _encode(publish))

    def publish(self, verify):
        p = _decode(self.h.read(registry.REBIND_PUBLISH)[0])
        _validate_publish(p)
        seal = _decode(_matches(self.h, p['seal'])[0])
        _validate_seal(seal)
        pending = _matches(self.h, p['pending'])
        trans = _matches(self.h, p['transition'])
        _matches(self.h, p['before'])
        record = _decode(pending[0])
        if (pending[0] != trans[0] or record.get('mime_recovery', {}).get('seal') != p['seal']
                or seal.get('id') != p['id'] or seal.get('core') != _core(record)):
            raise RebindError('公開対象が一致しません')
        for ref in seal['cleanup']:
            _matches(self.h, ref)
        _check_references(self.h, seal['retained'])
        _check_references(self.h, record)
        _check_known(self.h, seal, record)
        _check(verify, 'publish', {'seal': seal, 'record': record})
        # Recheck all identities immediately before the same atomic replacement
        # and directory sync used by the existing staged publication.
        _matches(self.h, p['before'])
        _matches(self.h, p['pending'])
        _matches(self.h, p['transition'])
        _matches(self.h, p['seal'])
        for ref in seal['cleanup']:
            _matches(self.h, ref)
        _check_references(self.h, seal['retained'])
        _check_references(self.h, record)
        _check_known(self.h, seal, record)
        try:
            os.replace(registry.TRANSITION, registry.COMMITTED,
                       src_dir_fd=self.h.registry, dst_dir_fd=self.h.registry)
            os.fsync(self.h.registry)
        except OSError as exc:
            raise RebindError('確定と同期が完了しません') from exc

    def finish(self, verify):
        names = self._names()
        if registry.REBIND_SEAL not in names or registry.COMMITTED not in names:
            raise RebindError('後処理の記録がありません')
        seal_raw = self.h.read(registry.REBIND_SEAL)
        seal_ref = _ref(registry.REBIND_SEAL, seal_raw)
        seal = _decode(seal_raw[0])
        _validate_seal(seal)
        committed = self.h.read(registry.COMMITTED)
        record = _decode(committed[0])
        if (record.get('mime_recovery', {}).get('seal') != seal_ref
                or _core(record) != seal['core']):
            raise RebindError('確定状態と後処理が一致しません')
        _check_references(self.h, record)
        _check_references(self.h, seal['retained'])
        _check_known(self.h, seal, record)
        cleanup = seal['cleanup']
        cleanup_names = [r.get('name') if isinstance(r, dict) else None for r in cleanup]
        if (len(cleanup_names) != len(set(cleanup_names))
                or any(n not in registry.REBIND_RECORDS - {registry.REBIND_SEAL, registry.REBIND_PUBLISH}
                       for n in cleanup_names)):
            raise RebindError('後処理対象が不正です')
        if registry.REBIND_PUBLISH in names:
            publish_raw = self.h.read(registry.REBIND_PUBLISH)
            p = _decode(publish_raw[0])
            _validate_publish(p)
            if (p['id'] != seal['id'] or p['seal'] != seal_ref
                    or p['transition'] != _ref(registry.TRANSITION, committed)):
                raise RebindError('確定実体と公開許可が一致しません')
            if registry.TRANSITION in names:
                raise RebindError('遷移記録が残っています')
            ordered = [p['pending']] + cleanup
            # No gaps after the first surviving record. Missing early entries
            # are permissible only as a prefix of the recorded cleanup order.
            seen_present = False
            for ref in ordered:
                if ref['name'] in names:
                    seen_present = True
                    _matches(self.h, ref)
                elif seen_present:
                    raise RebindError('後処理の欠落順序が不正です')
            _check(verify, 'cleanup', {'seal': seal, 'record': record, 'names': names})
            try:
                os.fsync(self.h.registry)
            except OSError as exc:
                raise RebindError('確定状態を同期できません') from exc
            for ref in ordered:
                if ref['name'] in self._names():
                    _check(verify, 'cleanup', {'seal': seal, 'record': record, 'names': self._names()})
                    if self.h.read(registry.COMMITTED) != committed:
                        raise RebindError('確定状態が変更されました')
                    _matches(self.h, seal_ref)
                    _check_references(self.h, record)
                    _check_references(self.h, seal['retained'])
                    _check_known(self.h, seal, record)
                    current = _matches(self.h, ref)
                    if ref['name'] == registry.PENDING:
                        self.h.remove(registry.PENDING, current)
                    else:
                        self.h.remove_rebind(ref['name'], current)
            _check(verify, 'cleanup', {'seal': seal, 'record': record, 'names': self._names()})
            self.h.remove_rebind(registry.REBIND_PUBLISH, publish_raw)
        else:
            if (registry.PENDING in names or registry.TRANSITION in names
                    or any(n in names for n in cleanup_names)):
                raise RebindError('後処理の公開許可が早期に失われました')
        _check(verify, 'cleanup', {'seal': seal, 'record': record, 'names': self._names()})
        _check_references(self.h, seal['retained'])
        _check_known(self.h, seal, record)
        if self.h.read(registry.COMMITTED) != committed:
            raise RebindError('確定状態が変更されました')
        self.h.remove_rebind(registry.REBIND_SEAL, seal_raw)
