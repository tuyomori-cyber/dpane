"""Isolated journalled default selection and restoration for R/C/J.

Only the expected Dpane/current states are implemented here. A later external
change to the default is preserved and stopped for separate assessment.
The caller must independently validate the application layout.
"""
import hashlib
import os
import re
import secrets

import candidate_default_probe as probe
import installation_paths as paths
import installation_registry as registry
import mime_recovery as mime
from mime_restore_plan import _directory_targets
from tests.experiments import (rebind_journal as journal, rebind_restoration as restoration,
                               rebind_state, rebind_register_operation as registration)


class DefaultError(Exception):
    pass


def _verify(callback, phase, value):
    if not callable(callback) or callback(phase, value) is not True:
        raise DefaultError('配置または設定を検証できません')


def _context(config, apps, ctx, expected_effective):
    paths.verify_xdg_directory_path(ctx['target_directory'], config)
    paths.verify_xdg_directory_path(ctx['desktop_directory'], apps)
    if ([os.fstat(config).st_dev, os.fstat(config).st_ino] != ctx['parent_identity']
            or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != ctx['desktop_parent_identity']
            or mime._environment() != ctx['environment'] or mime._target_directory() != ctx['target_directory']):
        raise DefaultError('候補または設定の親・環境が変更されました')
    probe._desktop_sources_absent(config, (ctx['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
    if probe._query_effective() != expected_effective:
        raise DefaultError('実効既定が変更されました')


def begin(handle, action, expected_candidate, verify):
    if action not in ('select', 'restore'):
        raise DefaultError('既定操作が不正です')
    if (handle.names() != {registry.COMMITTED}
            or handle.mime_names() & {registry.REBIND_JOURNAL, registry.REBIND_SOURCE,
                registry.REBIND_SEAL, registry.REBIND_PUBLISH, registry.REBIND_SETTINGS_CURRENT,
                registry.REBIND_SETTINGS_PROPOSED}):
        raise DefaultError('未完了の操作があります')
    old = handle.read(registry.COMMITTED)
    record = journal._decode(old[0])
    reference = record.get('mime_recovery')
    if (not isinstance(reference, dict) or (action == 'select' and reference.get('state') not in
            ('candidate', 'external-default')) or (action == 'restore' and reference.get('state') != 'dpane-default')):
        raise DefaultError('既定操作の開始状態が不正です')
    reg, _, _, _ = restoration.read_registration(handle, reference['registration'])
    ctx = reg['context']
    observed_effective = probe._query_effective()
    foreign = (action == 'restore' and observed_effective != reference['candidate']['desktop_id'])
    selection_external = (action == 'select' and (reference['state'] == 'external-default'
                          or observed_effective != ctx['effective_id']))
    rebind_state.verify_active(handle, record, expected_candidate,
                               allow_external=foreign or (selection_external and reference['state'] == 'candidate'))
    _verify(verify, 'before', record)
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            expected = (observed_effective if foreign or selection_external else
                        ctx['effective_id'] if action == 'select' else reg['candidate'])
            _context(config, apps, ctx, expected)
            mime._reject_temporaries(config)
            before = mime._read(config)
            if before is None:
                raise DefaultError('候補の設定がありません')
            before_id = mime._file_identity(config)
            if foreign:
                handle.create(registry.REBIND_SETTINGS_CURRENT, before)
                before_ref = journal._ref(registry.REBIND_SETTINGS_CURRENT,
                                          handle.read(registry.REBIND_SETTINGS_CURRENT))
                evidence = {'default': reference['default'], 'before': before_ref,
                            'before_identity': before_id, 'effective': expected}
                _context(config, apps, ctx, expected)
                rebind_state.verify_active(handle, record, expected_candidate, allow_external=True)
                if (mime._read(config) != before or mime._file_identity(config) != before_id
                        or handle.read(registry.COMMITTED) != old):
                    raise DefaultError('外部既定の観測が変更されました')
                journal.RebindJournal(handle).begin('default-external', evidence,
                    lambda phase, value: phase == 'before' and value == evidence and verify('before', record) is True)
                return
            if action == 'select':
                default_context = dict(ctx, file_identity=before_id, effective_id=expected)
                default_ref, after = restoration.prepare_default(handle, reference['registration'], before,
                    default_context, lambda context, data: (context == default_context and data == before
                                                             and mime._read(config) == before
                                                             and mime._file_identity(config) == before_id),
                    return_state='external-default' if selection_external else 'candidate')
                default, _, _ = restoration.read_default(handle, default_ref)
                source_ref, result_ref = default['before'], default['after']
            else:
                default_ref = reference['default']
                result = restoration.plan_default_release(handle, default_ref, before)
                if result.status != 'restore-target' or not isinstance(result.content, bytes):
                    raise DefaultError('後続の対象変更があるため設定と記録を保持します')
                after = result.content
                handle.create(registry.REBIND_SETTINGS_CURRENT, before)
                source_ref = journal._ref(registry.REBIND_SETTINGS_CURRENT,
                                          handle.read(registry.REBIND_SETTINGS_CURRENT))
                handle.create(registry.REBIND_SETTINGS_PROPOSED, after)
                result_ref = journal._ref(registry.REBIND_SETTINGS_PROPOSED,
                                          handle.read(registry.REBIND_SETTINGS_PROPOSED))
            temp = '.dpane-mime-restore-' + secrets.token_hex(16)
            temp_id = registration._new_file(config, temp, after, before_id[2])
            evidence = {'action': action, 'default': default_ref, 'before': source_ref, 'after': result_ref,
                        'before_identity': before_id, 'temporary': temp, 'temporary_identity': temp_id}
            _context(config, apps, ctx, expected)
            if (mime._read(config) != before or mime._file_identity(config) != before_id
                    or handle.read(registry.COMMITTED) != old):
                raise DefaultError('既定操作の開始状態が変更されました')
            rebind_state.verify_active(handle, record, expected_candidate, allowed_temporary=(temp, after, temp_id),
                allow_external=selection_external and reference['state'] == 'candidate')
            _verify(verify, 'before', record)
            journal.RebindJournal(handle).begin('default-' + action, evidence,
                lambda phase, value: phase == 'before' and value == evidence and verify('before', record) is True)
        finally:
            os.close(apps)
    finally:
        os.close(config)


def _source(handle):
    entry = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    if (set(entry) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
            or type(entry['schema']) is not int or entry['schema'] != 1
            or entry['format'] != 'dpane-rebind-journal' or entry['kind'] not in ('default-select', 'default-restore')):
        raise DefaultError('既定操作の記録が不正です')
    old = journal._matches(handle, entry['before'])
    source = journal._matches(handle, entry['source'])
    if old[0] != source[0]:
        raise DefaultError('既定操作の確定元が一致しません')
    record = journal._decode(old[0])
    e = entry['evidence']
    fields = {'action', 'default', 'before', 'after', 'before_identity', 'temporary', 'temporary_identity'}
    if (not isinstance(e, dict) or set(e) != fields or entry['kind'] != 'default-' + str(e['action'])
            or e['action'] not in ('select', 'restore') or not isinstance(e['temporary'], str)
            or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', e['temporary'])):
        raise DefaultError('既定操作の設定予定が不正です')
    ref = record.get('mime_recovery')
    if (not isinstance(ref, dict) or (e['action'] == 'select' and ref.get('state') not in ('candidate', 'external-default'))
            or (e['action'] == 'restore' and ref.get('state') != 'dpane-default')
            or (e['action'] == 'restore' and ref.get('default') != e['default'])):
        raise DefaultError('既定操作の状態が一致しません')
    default, _, _ = restoration.read_default(handle, e['default'])
    if default['registration'] != ref['registration']:
        raise DefaultError('既定操作と登録が一致しません')
    if e['action'] == 'select':
        if e['before'] != default['before'] or e['after'] != default['after']:
            raise DefaultError('既定変更の前後が一致しません')
    else:
        if (e['before'].get('name') != registry.REBIND_SETTINGS_CURRENT
                or e['after'].get('name') != registry.REBIND_SETTINGS_PROPOSED):
            raise DefaultError('既定復元の前後が一致しません')
    before = journal._matches(handle, e['before'])[0]
    after = journal._matches(handle, e['after'])[0]
    if e['action'] == 'restore':
        proposal = restoration.plan_default_release(handle, e['default'], before)
        if proposal.status != 'restore-target' or proposal.content != after:
            raise DefaultError('既定復元の対象が一致しません')
    return e, old, record, before, after


def resume(handle, expected_candidate, verify):
    j = journal.RebindJournal(handle)
    names = handle.mime_names()
    if registry.REBIND_PUBLISH in names or registry.REBIND_SEAL in names:
        seal = journal._decode(handle.read(registry.REBIND_SEAL)[0])
        journal._validate_seal(seal)
        expected_effective = seal['evidence'].get('effective')
        if not isinstance(expected_effective, str) or probe._query_effective() != expected_effective:
            raise DefaultError('確定後の実効既定が変更されました')
        def check_after(value, saved_seal):
            return (saved_seal['evidence'].get('effective') == expected_effective
                    and probe._query_effective() == expected_effective
                    and rebind_state.verify_active(handle, value, expected_candidate)
                    and verify('after', value) is True)
        if registry.REBIND_PUBLISH in names:
            p = journal._decode(handle.read(registry.REBIND_PUBLISH)[0])
            journal._validate_publish(p)
            current = handle.read(registry.COMMITTED)
            if journal._ref(registry.COMMITTED, current) == p['before']:
                value = journal._decode(journal._matches(handle, p['pending'])[0])
                if not check_after(value, seal):
                    raise DefaultError('確定後の設定を確認できません')
                j.publish(lambda _, data: check_after(data['record'], data['seal']))
            elif journal._ref(registry.TRANSITION, current) != p['transition']:
                raise DefaultError('旧／新の確定記録が判別できません')
        value = journal._decode(handle.read(registry.COMMITTED)[0])
        if not check_after(value, seal):
            raise DefaultError('確定後の設定を確認できません')
        j.finish(lambda _, data: check_after(data['record'], data['seal']))
        return
    if handle.names() & {registry.PENDING, registry.TRANSITION}:
        raise DefaultError('公開許可のないC候補があります')
    entry = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    if entry.get('kind') == 'default-external':
        _resume_external(handle, entry, expected_candidate, verify)
        return
    e, old, record, before, after = _source(handle)
    ref = record['mime_recovery']
    reg, _, _, _ = restoration.read_registration(handle, ref['registration'])
    ctx, candidate = reg['context'], reg['candidate']
    default = restoration.read_default(handle, e['default'])[0]
    value = dict(record, operation='mime-change' if e['action'] == 'select' else 'mime-restore',
                 prune=None, uninstall=None, previous={'sha256': hashlib.sha256(old[0]).hexdigest()})
    value['mime_recovery'] = dict(ref, state='dpane-default' if e['action'] == 'select' else default['return_state'],
                                  default=e['default'] if e['action'] == 'select' else None)
    value['mime_recovery'].pop('seal')
    check_value = dict(value, mime_recovery=dict(value['mime_recovery'],
        seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            state = mime._observe_candidate_restoration_replacement(config, e['temporary'], before,
                         e['before_identity'], after, e['temporary_identity'], allow_after_unrelated=True)
            if state == 'before-replace':
                before_effective = default['context']['effective_id'] if e['action'] == 'select' else candidate
                _context(config, apps, ctx, before_effective)
                rebind_state.verify_active(handle, record, expected_candidate,
                    allowed_temporary=(e['temporary'], after, e['temporary_identity']),
                    allow_external=e['action'] == 'select' and default['return_state'] == 'external-default'
                    and ref['state'] == 'candidate')
                _verify(verify, 'before', record)
                if mime._observe_candidate_restoration_replacement(config, e['temporary'], before,
                        e['before_identity'], after, e['temporary_identity']) != 'before-replace':
                    raise DefaultError('既定操作の対象が変更されました')
                os.replace(e['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                os.fsync(config)
            _context(config, apps, ctx, candidate if e['action'] == 'select' else default['context']['effective_id'])
            if mime._observe_candidate_restoration_replacement(config, e['temporary'], before,
                    e['before_identity'], after, e['temporary_identity'], allow_after_unrelated=True) != 'after-replace':
                raise DefaultError('既定操作の設定結果を確認できません')
            os.fsync(config)
            rebind_state.verify_active(handle, check_value, expected_candidate)
            _verify(verify, 'after', check_value)
        finally:
            os.close(apps)
    finally:
        os.close(config)
    reg_names = [item['name'] for item in (reg['before'], reg['protected'], reg['after']) if item is not None]
    if e['action'] == 'select':
        retained = reg_names + [default['before']['name'], default['after']['name']]
        cleanup = []
    else:
        retained = reg_names
        cleanup = [default['before']['name'], default['after']['name'], registry.REBIND_DEFAULT,
                   registry.REBIND_SETTINGS_CURRENT, registry.REBIND_SETTINGS_PROPOSED]
    def validate_next(*_):
        return (rebind_state.verify_active(handle, check_value, expected_candidate)
                and verify('after', check_value) is True)
    after_effective = candidate if e['action'] == 'select' else default['context']['effective_id']
    j.stage(value, cleanup, {'action': e['action'], 'effective': after_effective}, validate_next,
            retained_names=retained)
    j.publish(validate_next)
    j.finish(validate_next)


def _resume_external(handle, entry, expected_candidate, verify):
    if (set(entry) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
            or type(entry['schema']) is not int or entry['schema'] != 1
            or entry['format'] != 'dpane-rebind-journal'):
        raise DefaultError('外部既定の記録が不正です')
    old = journal._matches(handle, entry['before'])
    if journal._matches(handle, entry['source'])[0] != old[0]:
        raise DefaultError('外部既定の確定元が一致しません')
    record = journal._decode(old[0])
    ref = record['mime_recovery']
    e = entry['evidence']
    if (not isinstance(e, dict) or set(e) != {'default', 'before', 'before_identity', 'effective'}
            or ref['state'] != 'dpane-default' or ref['default'] != e['default']
            or e['before'].get('name') != registry.REBIND_SETTINGS_CURRENT):
        raise DefaultError('外部既定の操作予定が不正です')
    before = journal._matches(handle, e['before'])[0]
    default, _, _ = restoration.read_default(handle, e['default'])
    reg, _, _, _ = restoration.read_registration(handle, ref['registration'])
    if default['registration'] != ref['registration']:
        raise DefaultError('外部既定と登録が一致しません')
    ctx = reg['context']
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            _context(config, apps, ctx, e['effective'])
            current = mime._read(config)
            if (current is None or _directory_targets(current) != _directory_targets(before)
                    or mime._file_identity(config) != e['before_identity']):
                raise DefaultError('外部既定の対象が変更されました')
            rebind_state.verify_active(handle, record, expected_candidate, allow_external=True)
            _verify(verify, 'before', record)
        finally:
            os.close(apps)
    finally:
        os.close(config)
    value = dict(record, operation='mime-restore', prune=None, uninstall=None,
                 previous={'sha256': hashlib.sha256(old[0]).hexdigest()})
    value['mime_recovery'] = dict(ref, state='external-default', default=None)
    value['mime_recovery'].pop('seal')
    check_value = dict(value, mime_recovery=dict(value['mime_recovery'],
        seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
    def validate_next(*_):
        return (probe._query_effective() == e['effective']
                and rebind_state.verify_active(handle, check_value, expected_candidate)
                and verify('after', check_value) is True)
    retained = [item['name'] for item in (reg['before'], reg['protected'], reg['after']) if item is not None]
    cleanup = [default['before']['name'], default['after']['name'], registry.REBIND_DEFAULT,
               registry.REBIND_SETTINGS_CURRENT]
    j = journal.RebindJournal(handle)
    j.stage(value, cleanup, {'effective': e['effective']}, validate_next, retained_names=retained)
    j.publish(validate_next)
    j.finish(validate_next)
