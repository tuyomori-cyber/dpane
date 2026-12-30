"""Isolated candidate retirement through the R/C/J journal.

The verified original-default and later explicit external-default states are
handled. Other ambiguous external changes remain recorded and stopped.
The caller must validate the installed application and refresh only the
isolated desktop cache. This is not a product CLI.
"""
import hashlib
import os
import re
import secrets

import candidate_default_probe as probe
import candidate_desktop
import installation_paths as paths
import installation_registry as registry
import mime_recovery as mime
from mime_restore_plan import _directory_targets
from tests.experiments import (rebind_journal as journal, rebind_restoration as restoration,
    rebind_state, rebind_register_operation as registration)


class RetireError(Exception):
    pass


def _verify(callback, phase, value):
    if not callable(callback) or callback(phase, value) is not True:
        raise RetireError('配置または設定を検証できません')


def _targets(data):
    return {key: None if value is None else hashlib.sha256(value.encode()).hexdigest()
            for key, value in _directory_targets(data).items()}


def _final_evidence(ctx, candidate, after, effective):
    return {'context': ctx, 'candidate': candidate, 'targets': _targets(after), 'effective': effective}


def _check_final(final):
    if (not isinstance(final, dict) or set(final) != {'context', 'candidate', 'targets', 'effective'}
            or not isinstance(final['candidate'], str) or not isinstance(final['targets'], dict)
            or not isinstance(final['effective'], str)):
        raise RetireError('撤去結果の記録が不正です')
    ctx, candidate = final['context'], final['candidate']
    restoration._context(ctx)
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            def check():
                registration._context_check(config, apps, ctx, expected_effective=final['effective'])
                mime._reject_temporaries(config)
                try:
                    os.stat(candidate, dir_fd=apps, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise RetireError('候補が残っています')
                current = mime._read(config)
                if _targets(current) != final['targets']:
                    raise RetireError('撤去後の対象設定が変更されました')
                identity = None if current is None else mime._file_identity(config)
                return current, identity
            first = check()
            if candidate in probe._query_associated() or probe._query_effective() != final['effective']:
                raise RetireError('候補撤去後のGIOを確認できません')
            if check() != first or probe._query_effective() != final['effective']:
                raise RetireError('撤去結果の確認中に状態が変更されました')
            return True
        finally:
            os.close(apps)
    finally:
        os.close(config)


def begin(handle, expected_candidate, verify):
    if (handle.names() != {registry.COMMITTED}
            or handle.mime_names() & {registry.REBIND_JOURNAL, registry.REBIND_SOURCE, registry.REBIND_SEAL,
                registry.REBIND_PUBLISH, registry.REBIND_SETTINGS_CURRENT, registry.REBIND_SETTINGS_PROPOSED}):
        raise RetireError('未完了の操作があります')
    old = handle.read(registry.COMMITTED)
    record = journal._decode(old[0])
    ref = record.get('mime_recovery')
    if not isinstance(ref, dict) or ref.get('state') not in ('candidate', 'dpane-default', 'external-default'):
        raise RetireError('候補撤去の開始状態が不正です')
    reg, _, _, _ = restoration.read_registration(handle, ref['registration'])
    ctx, candidate = reg['context'], reg['candidate']
    actual_effective = probe._query_effective()
    foreign = (ref['state'] != 'candidate' or actual_effective != ctx['effective_id'])
    rebind_state.verify_active(handle, record, expected_candidate,
                               allow_external=foreign and ref['state'] != 'external-default')
    _verify(verify, 'before', record)
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            effective = probe._query_effective() if foreign else ctx['effective_id']
            registration._context_check(config, apps, ctx, expected_effective=effective)
            mime._reject_temporaries(config)
            before = mime._read(config)
            if before is None:
                raise RetireError('候補の設定がありません')
            before_id = mime._file_identity(config)
            planned = restoration.plan_candidate_release(handle, ref['registration'], before)
            if planned.status != 'restore-target':
                raise RetireError('候補設定の対象が競合しています')
            after = planned.content
            if reg['guard'] and not foreign:
                planned_guard = restoration.plan_guard_release(handle, ref['registration'], after,
                                                                candidate_absent=True)
                if planned_guard.status != 'restore-target':
                    raise RetireError('保護設定の対象が競合しています')
                after = planned_guard.content
            if after == before:
                raise RetireError('候補の復元予定が不正です')
            handle.create(registry.REBIND_SETTINGS_CURRENT, before)
            before_ref = journal._ref(registry.REBIND_SETTINGS_CURRENT, handle.read(registry.REBIND_SETTINGS_CURRENT))
            after_ref = None
            temp = None
            temp_id = None
            if after is not None:
                handle.create(registry.REBIND_SETTINGS_PROPOSED, after)
                after_ref = journal._ref(registry.REBIND_SETTINGS_PROPOSED, handle.read(registry.REBIND_SETTINGS_PROPOSED))
                temp = '.dpane-mime-restore-' + secrets.token_hex(16)
                temp_id = registration._new_file(config, temp, after, before_id[2])
            retired = '.dpane-retired-' + secrets.token_hex(16)
            candidate_ref = ref['candidate']
            if candidate_desktop._observe_retired_candidate(apps, candidate, retired, candidate_ref['identity'],
                                                             candidate_ref['sha256']) != 'present':
                raise RetireError('候補の撤去前状態が不正です')
            allowed = None if temp is None else (temp, after, temp_id)
            rebind_state.verify_active(handle, record, expected_candidate, allowed_temporary=allowed,
                                       allow_external=foreign and ref['state'] != 'external-default')
            _verify(verify, 'before', record)
            evidence = {'before': before_ref, 'after': after_ref, 'before_identity': before_id,
                        'temporary': temp, 'temporary_identity': temp_id, 'retired': retired,
                        'foreign': foreign, 'effective': effective}
            if (handle.read(registry.COMMITTED) != old or mime._read(config) != before
                    or mime._file_identity(config) != before_id):
                raise RetireError('撤去の開始状態が変更されました')
            journal.RebindJournal(handle).begin('candidate-retire', evidence,
                lambda phase, value: phase == 'before' and value == evidence and verify('before', record) is True)
        finally:
            os.close(apps)
    finally:
        os.close(config)


def _source(handle):
    entry = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    if (set(entry) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
            or type(entry['schema']) is not int or entry['schema'] != 1
            or entry['format'] != 'dpane-rebind-journal' or entry['kind'] != 'candidate-retire'):
        raise RetireError('候補撤去の操作予定が不正です')
    old = journal._matches(handle, entry['before'])
    source = journal._matches(handle, entry['source'])
    if old[0] != source[0]:
        raise RetireError('撤去前の確定記録が一致しません')
    record = journal._decode(old[0])
    ref = record.get('mime_recovery')
    if not isinstance(ref, dict) or ref.get('state') not in ('candidate', 'dpane-default', 'external-default'):
        raise RetireError('撤去前の候補状態が不正です')
    e = entry['evidence']
    if (not isinstance(e, dict) or set(e) != {'before', 'after', 'before_identity', 'temporary',
                                              'temporary_identity', 'retired', 'foreign', 'effective'}
            or not isinstance(e['retired'], str) or not re.fullmatch(r'\.dpane-retired-[0-9a-f]{32}', e['retired'])
            or type(e['foreign']) is not bool or (ref['state'] != 'candidate' and not e['foreign'])
            or not isinstance(e['effective'], str) or not e['effective'].endswith('.desktop')
            or e['before'].get('name') != registry.REBIND_SETTINGS_CURRENT):
        raise RetireError('撤去の設定予定が不正です')
    before = journal._matches(handle, e['before'])[0]
    if e['after'] is None:
        if e['temporary'] is not None or e['temporary_identity'] is not None:
            raise RetireError('不在への復元予定が不正です')
        after = None
    else:
        if (e['after'].get('name') != registry.REBIND_SETTINGS_PROPOSED
                or not isinstance(e['temporary'], str)
                or not re.fullmatch(r'\.dpane-mime-restore-[0-9a-f]{32}', e['temporary'])):
            raise RetireError('復元予定の実体が不正です')
        after = journal._matches(handle, e['after'])[0]
    reg, _, _, _ = restoration.read_registration(handle, ref['registration'])
    if e['foreign']:
        if ref['state'] == 'dpane-default':
            default, _, selected = restoration.read_default(handle, ref['default'])
            if default['registration'] != ref['registration']:
                raise RetireError('外部既定と登録が一致しません')
        else:
            _, _, _, selected = restoration.read_registration(handle, ref['registration'])
        selected_keys, before_keys = _directory_targets(selected), _directory_targets(before)
        if (e['effective'] == reg['candidate']
                or (ref['state'] != 'external-default'
                    and before_keys['Default Applications'] == selected_keys['Default Applications'])
                or any(before_keys[key] != selected_keys[key] for key in ('Added Associations', 'Removed Associations'))
                or not probe.candidate_preflight(before, e['effective'], reg['candidate'])):
            raise RetireError('後続の外部既定を確認できません')
    elif e['effective'] != reg['context']['effective_id']:
        raise RetireError('撤去時の実効既定が一致しません')
    proposal = restoration.plan_candidate_release(handle, ref['registration'], before)
    if proposal.status != 'restore-target':
        raise RetireError('候補復元の計画が一致しません')
    planned = proposal.content
    if reg['guard'] and not e['foreign']:
        proposal = restoration.plan_guard_release(handle, ref['registration'], planned, candidate_absent=True)
        if proposal.status != 'restore-target':
            raise RetireError('保護解除の計画が一致しません')
        planned = proposal.content
    if planned != after:
        raise RetireError('撤去後の設定が一致しません')
    return e, old, record, reg, before, after


def resume(handle, expected_candidate, refresh_cache, verify):
    j = journal.RebindJournal(handle)
    names = handle.mime_names()
    if registry.REBIND_PUBLISH in names or registry.REBIND_SEAL in names:
        seal = journal._decode(handle.read(registry.REBIND_SEAL)[0])
        journal._validate_seal(seal)
        final = seal['evidence'].get('final')
        _check_final(final)
        _verify(verify, 'after', final)
        if registry.REBIND_PUBLISH in names:
            p = journal._decode(handle.read(registry.REBIND_PUBLISH)[0])
            journal._validate_publish(p)
            current = handle.read(registry.COMMITTED)
            if journal._ref(registry.COMMITTED, current) == p['before']:
                j.publish(lambda _, data: _check_final(data['seal']['evidence']['final'])
                          and verify('after', data['seal']['evidence']['final']) is True)
            elif journal._ref(registry.TRANSITION, current) != p['transition']:
                raise RetireError('旧／新の確定記録が判別できません')
        j.finish(lambda _, data: _check_final(data['seal']['evidence']['final'])
                 and verify('after', data['seal']['evidence']['final']) is True)
        return
    if handle.names() & {registry.PENDING, registry.TRANSITION}:
        raise RetireError('公開許可のないC候補があります')
    e, old, record, reg, before, after = _source(handle)
    ctx, candidate, candidate_ref = reg['context'], reg['candidate'], record['mime_recovery']['candidate']
    if hashlib.sha256(expected_candidate).hexdigest() != candidate_ref['sha256']:
        raise RetireError('候補の期待内容が一致しません')
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            registration._context_check(config, apps, ctx, expected_effective=e['effective'])
            def candidate_state():
                try:
                    return candidate_desktop._observe_retired_candidate(apps, candidate, e['retired'],
                        candidate_ref['identity'], candidate_ref['sha256'])
                except candidate_desktop.CandidateDesktopError:
                    # Both names absent is accepted only after the setting
                    # already has the complete planned post-retirement state.
                    for name in (candidate, e['retired']):
                        try:
                            os.stat(name, dir_fd=apps, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        raise
                    if after is None and mime._read(config) is None:
                        return 'absent-final'
                    if after is not None and mime._read(config) == after and e['temporary'] not in os.listdir(config):
                        return 'absent-final'
                    raise
            candidate_status = candidate_state()
            if candidate_status == 'present':
                allowed = None if e['temporary'] is None else (e['temporary'], after, e['temporary_identity'])
                rebind_state.verify_active(handle, record, expected_candidate, allowed_temporary=allowed,
                                           allow_external=e['foreign'] and record['mime_recovery']['state'] != 'external-default')
                _verify(verify, 'before', record)
                os.link(candidate, e['retired'], src_dir_fd=apps, dst_dir_fd=apps, follow_symlinks=False)
                os.fsync(apps)
                candidate_status = candidate_state()
            if candidate_status == 'linked':
                registration._context_check(config, apps, ctx, expected_effective=e['effective'])
                os.unlink(candidate, dir_fd=apps)
                os.fsync(apps)
                candidate_status = candidate_state()
            if candidate_status not in ('retired', 'absent-final'):
                raise RetireError('候補の無効化を確認できません')
            if not callable(refresh_cache):
                raise RetireError('desktopキャッシュを更新できません')
            refresh_cache(ctx['desktop_directory'])
            registration._context_check(config, apps, ctx, expected_effective=e['effective'])
            if candidate in probe._query_associated():
                raise RetireError('候補がまだ有効です')
            again, again_old, _, _, _, _ = _source(handle)
            if again != e or again_old != old:
                raise RetireError('候補撤去の記録が変更されました')
            _verify(verify, 'retirement-progress', {'record': record, 'evidence': e})
            registration._context_check(config, apps, ctx, expected_effective=e['effective'])
            if candidate_state() not in ('retired', 'absent-final') or candidate in probe._query_associated():
                raise RetireError('保護解除前に候補の状態が変更されました')
            if after is None:
                current = mime._read(config)
                if current is not None:
                    if current != before or mime._file_identity(config) != e['before_identity']:
                        raise RetireError('撤去対象の設定が変更されました')
                    os.unlink('mimeapps.list', dir_fd=config)
                    os.fsync(config)
            else:
                state = mime._observe_candidate_restoration_replacement(config, e['temporary'], before,
                            e['before_identity'], after, e['temporary_identity'], allow_after_unrelated=True)
                if state == 'before-replace':
                    registration._context_check(config, apps, ctx, expected_effective=e['effective'])
                    os.replace(e['temporary'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                    os.fsync(config)
                if mime._observe_candidate_restoration_replacement(config, e['temporary'], before,
                        e['before_identity'], after, e['temporary_identity'], allow_after_unrelated=True) != 'after-replace':
                    raise RetireError('候補撤去の設定復元が未完了です')
            final = _final_evidence(ctx, candidate, after, e['effective'])
            _check_final(final)
            if candidate_status == 'retired':
                if candidate_state() != 'retired':
                    raise RetireError('候補退避の実体が変更されました')
                os.unlink(e['retired'], dir_fd=apps)
                os.fsync(apps)
            _check_final(final)
        finally:
            os.close(apps)
    finally:
        os.close(config)
    mime_ref = {'schema': 8, 'format': 'dpane-current-rebind', 'state': 'none',
                'target_directory': ctx['target_directory'], 'file_name': 'mimeapps.list',
                'registration': None, 'default': None, 'candidate': None}
    value = dict(record, operation='mime-restore', mime_recovery=mime_ref,
                 prune=None, uninstall=None, previous={'sha256': hashlib.sha256(old[0]).hexdigest()})
    cleanup = [item['name'] for item in (reg['before'], reg['protected'], reg['after']) if item is not None]
    if e['foreign'] and record['mime_recovery']['default'] is not None:
        default = restoration.read_default(handle, record['mime_recovery']['default'])[0]
        cleanup = [default['before']['name'], default['after']['name'], registry.REBIND_DEFAULT] + cleanup
    cleanup += [registry.REBIND_REGISTRATION, registry.REBIND_SETTINGS_CURRENT]
    if e['after'] is not None:
        cleanup.append(registry.REBIND_SETTINGS_PROPOSED)
    cleanup.append(registry.REBIND_FORMAT)
    def validate_next(*_):
        return _check_final(final) and verify('after', final) is True
    j.stage(value, cleanup, {'final': final}, validate_next)
    j.publish(validate_next)
    j.finish(validate_next)
