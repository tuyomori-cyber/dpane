"""Isolated current-state update adapter for the Q2 journal.

The caller pins and validates the enclosing installation parents, candidate,
R, configuration and GIO. This is not a CLI or a release entry point.
Unrecorded stages and links are preserved rather than adopted.
"""
import hashlib
import json
import os
import stat

import installation_contract as contract
import installation_install as installer
import installation_launch as launch
import installation_registry as registry
from tests.experiments import rebind_journal as journal


class UpdateError(Exception):
    pass


def _id(info):
    return [info.st_dev, info.st_ino]


def _named(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _verify(callback, phase, evidence):
    if not callable(callback) or callback(phase, evidence) is not True:
        raise UpdateError('配置または設定を検証できません')


def _old(handle, operation='update'):
    entry = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    if (set(entry) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
            or type(entry['schema']) is not int or entry['schema'] != 1
            or entry['format'] != 'dpane-rebind-journal' or entry['kind'] != operation):
        raise UpdateError('更新予定が不正です')
    current = journal._matches(handle, entry['before'])
    source = journal._matches(handle, entry['source'])
    if current[0] != source[0]:
        raise UpdateError('更新元の確定記録が一致しません')
    old = journal._decode(source[0])
    if not isinstance(old.get('mime_recovery'), dict) or 'seal' not in old['mime_recovery']:
        raise UpdateError('新形式の更新元ではありません')
    mime = dict(old['mime_recovery'])
    del mime['seal']
    journal._validate_next(dict(old, mime_recovery=mime))
    e = entry['evidence']
    fields = {'version', 'contract', 'files', 'runtime', 'versions', 'stage', 'old_link', 'new_link'}
    if not isinstance(e, dict) or set(e) != fields:
        raise UpdateError('更新の配置予定が不正です')
    if any(not isinstance(e[key], list) or len(e[key]) != 2
           or any(type(part) is not int or part < 0 for part in e[key])
           for key in ('runtime', 'versions', 'stage', 'old_link', 'new_link')):
        raise UpdateError('更新実体の識別が不正です')
    try:
        contract.validate_update(old['contract'], e['contract'])
        contract.validate_inventory(e['files'])
        if (e['version'] != e['contract']['version'] or e['version'] in old['retained']
                or e['version'] == old['contract']['version']):
            raise UpdateError('更新先の版が不正です')
    except contract.ContractError as exc:
        raise UpdateError('更新候補が不正です') from exc
    return entry, current, old


def _parents(runtime_fd, versions_fd, e, check_parents):
    check_parents()
    if (_id(os.fstat(runtime_fd)) != e['runtime'] or _id(os.fstat(versions_fd)) != e['versions']
            or _id(os.stat('versions', dir_fd=runtime_fd, follow_symlinks=False)) != e['versions']):
        raise UpdateError('更新先の親が置換されました')


def _stage_matches(versions_fd, name, e):
    fd = launch._directory(versions_fd, name)
    try:
        if _id(os.fstat(fd)) != e['stage']:
            raise UpdateError('新版の実体が一致しません')
        marker = launch._marker(fd)
        manifest = launch._manifest(fd)
        manifest.pop(launch.MARKER, None)
        if marker != {'schema': 1, 'version': e['version'], 'files': e['files']} or manifest != e['files']:
            raise UpdateError('新版の内容が一致しません')
        if _id(os.stat(name, dir_fd=versions_fd, follow_symlinks=False)) != e['stage']:
            raise UpdateError('新版が置換されました')
    finally:
        os.close(fd)


def begin(handle, runtime_fd, versions_fd, source, version, candidate_contract, candidate_files,
          check_parents, verify):
    if (handle.names() != {registry.COMMITTED}
            or handle.mime_names() & {registry.REBIND_JOURNAL, registry.REBIND_SOURCE,
                                      registry.REBIND_SEAL, registry.REBIND_PUBLISH}):
        raise UpdateError('未完了の操作があります')
    old_raw = handle.read(registry.COMMITTED)
    old = journal._decode(old_raw[0])
    if not isinstance(old.get('mime_recovery'), dict) or 'seal' not in old['mime_recovery']:
        raise UpdateError('新形式の更新元ではありません')
    mime = dict(old['mime_recovery'])
    del mime['seal']
    journal._validate_next(dict(old, mime_recovery=mime))
    try:
        contract.validate_update(old['contract'], candidate_contract)
        contract.validate_inventory(candidate_files)
    except contract.ContractError as exc:
        raise UpdateError('更新候補が不正です') from exc
    if (version != candidate_contract['version'] or version in old['retained']
            or version == old['contract']['version']):
        raise UpdateError('更新先の版が不正です')
    check_parents()
    _verify(verify, 'before', old)
    current = _named(runtime_fd, 'current')
    if (current is None or not stat.S_ISLNK(current.st_mode)
            or os.readlink('current', dir_fd=runtime_fd) != 'versions/' + old['contract']['version']
            or _named(runtime_fd, 'current.next') is not None
            or _named(versions_fd, version) is not None or _named(versions_fd, version + '.staging') is not None):
        raise UpdateError('更新先または稼働版が不正です')
    # These private objects are intentionally not adopted if creation is
    # interrupted before J can bind their identities.
    stage = version + '.staging'
    installer._copy_candidate(source, versions_fd, stage, 'versions/' + stage)
    stage_fd = launch._directory(versions_fd, stage)
    try:
        if launch._manifest(stage_fd) != candidate_files:
            raise UpdateError('更新候補の一覧が一致しません')
        marker = json.dumps({'schema': 1, 'version': version, 'files': candidate_files}, sort_keys=True).encode()
        installer._write_new(stage_fd, launch.MARKER, marker, 0o600)
        stage_id = _id(os.fstat(stage_fd))
    finally:
        os.close(stage_fd)
    os.symlink('versions/' + version, 'current.next', dir_fd=runtime_fd)
    os.fsync(runtime_fd)
    link = os.stat('current.next', dir_fd=runtime_fd, follow_symlinks=False)
    evidence = {'version': version, 'contract': candidate_contract, 'files': candidate_files,
                'runtime': _id(os.fstat(runtime_fd)), 'versions': _id(os.fstat(versions_fd)),
                'stage': stage_id, 'old_link': _id(current), 'new_link': _id(link)}
    _parents(runtime_fd, versions_fd, evidence, check_parents)
    _stage_matches(versions_fd, stage, evidence)
    if (handle.read(registry.COMMITTED) != old_raw or _id(os.stat('current', dir_fd=runtime_fd, follow_symlinks=False))
            != evidence['old_link'] or os.readlink('current.next', dir_fd=runtime_fd) != 'versions/' + version):
        raise UpdateError('更新元または配置候補が変更されました')
    _verify(verify, 'staged', {'old': old, 'evidence': evidence})
    journal.RebindJournal(handle).begin('update', evidence,
        lambda phase, value: phase == 'before' and value == evidence
        and verify('staged', {'old': old, 'evidence': evidence}) is True)
    _old(handle)


def resume(handle, runtime_fd, versions_fd, check_parents, verify, *, retained_names=()):
    j = journal.RebindJournal(handle)
    names = handle.mime_names()
    if registry.REBIND_PUBLISH in names:
        p = journal._decode(handle.read(registry.REBIND_PUBLISH)[0])
        journal._validate_publish(p)
        current = handle.read(registry.COMMITTED)
        if journal._ref(registry.COMMITTED, current) == p['before']:
            j.publish(lambda phase, data: verify(phase, data) is True)
        elif journal._ref(registry.TRANSITION, current) != p['transition']:
            raise UpdateError('旧／新の確定記録が判別できません')
        j.finish(lambda phase, data: verify(phase, data) is True)
        return
    if registry.REBIND_SEAL in names:
        j.finish(lambda phase, data: verify(phase, data) is True)
        return
    if handle.names() & {registry.PENDING, registry.TRANSITION}:
        raise UpdateError('許可のないC候補が残っています')
    operation, old_raw, old = _old(handle)
    e = operation['evidence']
    _parents(runtime_fd, versions_fd, e, check_parents)
    stage, version = e['version'] + '.staging', e['version']
    staged, published = _named(versions_fd, stage), _named(versions_fd, version)
    current, next_link = _named(runtime_fd, 'current'), _named(runtime_fd, 'current.next')
    if current is None or not stat.S_ISLNK(current.st_mode):
        raise UpdateError('稼働版リンクが不正です')
    old_current = _id(current) == e['old_link'] and os.readlink('current', dir_fd=runtime_fd) == 'versions/' + old['contract']['version']
    new_current = _id(current) == e['new_link'] and os.readlink('current', dir_fd=runtime_fd) == 'versions/' + version
    expected_next = (next_link is not None and stat.S_ISLNK(next_link.st_mode)
                     and _id(next_link) == e['new_link']
                     and os.readlink('current.next', dir_fd=runtime_fd) == 'versions/' + version)
    _verify(verify, 'resume-update', {'old': old, 'evidence': e})
    if staged is not None and published is None and old_current and expected_next:
        _stage_matches(versions_fd, stage, e)
        _parents(runtime_fd, versions_fd, e, check_parents)
        if (_id(os.stat(stage, dir_fd=versions_fd, follow_symlinks=False)) != e['stage']
                or _named(versions_fd, version) is not None):
            raise UpdateError('新版ステージが変更されました')
        os.rename(stage, version, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
        os.fsync(versions_fd)
        staged, published = None, os.stat(version, dir_fd=versions_fd, follow_symlinks=False)
    if staged is None and published is not None and old_current and expected_next:
        _stage_matches(versions_fd, version, e)
        _parents(runtime_fd, versions_fd, e, check_parents)
        _verify(verify, 'switch', {'old': old, 'evidence': e})
        if (_id(os.stat('current', dir_fd=runtime_fd, follow_symlinks=False)) != e['old_link']
                or _id(os.stat('current.next', dir_fd=runtime_fd, follow_symlinks=False)) != e['new_link']):
            raise UpdateError('稼働版リンクが変更されました')
        os.replace('current.next', 'current', src_dir_fd=runtime_fd, dst_dir_fd=runtime_fd)
        os.fsync(runtime_fd)
        new_current = True
        next_link = None
    if staged is not None or published is None or not new_current or next_link is not None:
        raise UpdateError('更新の前後状態を一意に判別できません')
    _stage_matches(versions_fd, version, e)
    _parents(runtime_fd, versions_fd, e, check_parents)
    if (_id(os.stat('current', dir_fd=runtime_fd, follow_symlinks=False)) != e['new_link']
            or os.readlink('current', dir_fd=runtime_fd) != 'versions/' + version):
        raise UpdateError('新しい稼働版が変更されました')
    os.fsync(versions_fd)
    os.fsync(runtime_fd)
    _verify(verify, 'after-update', {'old': old, 'evidence': e})
    retained = dict(old['retained'])
    retained[old['contract']['version']] = old['runtime_files']
    mime = dict(old['mime_recovery'])
    del mime['seal']
    successor = dict(old, operation='update', contract=e['contract'], runtime_files=e['files'],
                     retained=retained, mime_recovery=mime, prune=None, uninstall=None,
                     previous={'sha256': hashlib.sha256(old_raw[0]).hexdigest()})
    j.stage(successor, [], {'version': version}, lambda phase, data: verify(phase, data) is True,
            retained_names=retained_names)
    j.publish(lambda phase, data: verify(phase, data) is True)
    j.finish(lambda phase, data: verify(phase, data) is True)
