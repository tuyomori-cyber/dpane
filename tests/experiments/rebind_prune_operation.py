"""Isolated Q2 journal adapter for a recorded retained-version prune.

The caller owns the lock, verifies the installation's pinned parents and
current candidate/settings, and provides retained R names. This is not a CLI.
"""
import hashlib

import installation_registry as registry
from tests.experiments import rebind_journal as journal, rebind_prune as prune


class PruneOperationError(Exception):
    pass


def _verify(callback, phase, evidence):
    if not callable(callback) or callback(phase, evidence) is not True:
        raise PruneOperationError('配置または設定を検証できません')


def _source(handle):
    j = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    fields = {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
    if (set(j) != fields or j['schema'] != 1 or j['format'] != 'dpane-rebind-journal'
            or j['kind'] != 'prune'):
        raise PruneOperationError('旧版整理の予定が不正です')
    current = journal._matches(handle, j['before'])
    source = journal._matches(handle, j['source'])
    if current[0] != source[0]:
        raise PruneOperationError('旧版整理の確定元が一致しません')
    record = journal._decode(source[0])
    mime = record.get('mime_recovery')
    if not isinstance(mime, dict) or mime.get('schema') != 8 or 'seal' not in mime:
        raise PruneOperationError('新形式の確定元ではありません')
    core = dict(record, mime_recovery=dict(mime))
    del core['mime_recovery']['seal']
    journal._validate_next(core)
    evidence = j['evidence']
    if (not isinstance(evidence, dict) or set(evidence) != {'version', 'files', 'versions', 'root'}
            or evidence['version'] not in record['retained']
            or record['retained'][evidence['version']] != evidence['files']
            or evidence['version'] == record['contract']['version']):
        raise PruneOperationError('削除対象が確定済み一覧と一致しません')
    return j, current, record


def begin(handle, versions_fd, version, check_parents, verify):
    current = handle.read(registry.COMMITTED)
    record = journal._decode(current[0])
    if version not in record.get('retained', {}) or version == record.get('contract', {}).get('version'):
        raise PruneOperationError('削除対象の保持版がありません')
    _verify(verify, 'before', record)
    evidence = prune.prepare(versions_fd, version, record['retained'][version], check_parents)
    # A deletion plan is usable only after Q2 has saved and synced the old C
    # and the exact version tree identities under the held registry lock.
    result = journal.RebindJournal(handle).begin('prune', evidence,
        lambda phase, value: phase == 'before' and value == evidence and verify('before', record) is True)
    _source(handle)
    return result


def resume(handle, versions_fd, check_parents, verify, *, retained_names=()):
    names = handle.mime_names()
    j = journal.RebindJournal(handle)
    if registry.REBIND_PUBLISH in names:
        p = journal._decode(handle.read(registry.REBIND_PUBLISH)[0])
        journal._validate_publish(p)
        # C0 and C1 are distinguished by the transition identity, not bytes.
        current = handle.read(registry.COMMITTED)
        if journal._ref(registry.COMMITTED, current) == p['before']:
            j.publish(lambda phase, data: verify(phase, data) is True)
        elif journal._ref(registry.TRANSITION, current) != p['transition']:
            raise PruneOperationError('旧／新の確定記録が判別できません')
        j.finish(lambda phase, data: verify(phase, data) is True)
        return
    if registry.REBIND_SEAL in names:
        # Only Q2 can authenticate the final-seal-only state and require all
        # other cleanup objects absent before removing that last seal.
        j.finish(lambda phase, data: verify(phase, data) is True)
        return
    if handle.names() & {registry.PENDING, registry.TRANSITION}:
        raise PruneOperationError('許可のないC候補が残っています')
    operation, old, record = _source(handle)
    evidence = operation['evidence']
    _verify(verify, 'resume-prune', {'record': record, 'evidence': evidence})
    prune.remove_remaining(versions_fd, evidence, check_parents)
    _verify(verify, 'after-prune', {'record': record, 'evidence': evidence})
    retained = dict(record['retained'])
    del retained[evidence['version']]
    mime = dict(record['mime_recovery'])
    del mime['seal']
    successor = dict(record, operation='prune', retained=retained, mime_recovery=mime,
                     prune={'version': evidence['version'], 'files': evidence['files']}, uninstall=None,
                     previous={'sha256': hashlib.sha256(old[0]).hexdigest()})
    j.stage(successor, [], {'version': evidence['version']},
            lambda phase, data: verify(phase, data) is True, retained_names=retained_names)
    j.publish(lambda phase, data: verify(phase, data) is True)
    j.finish(lambda phase, data: verify(phase, data) is True)
