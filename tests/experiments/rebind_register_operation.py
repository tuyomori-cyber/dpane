"""Isolated journalled registration using the R/C/J experiment.

The caller must independently verify the installed application, provide the
expected desktop bytes and refresh only the isolated desktop cache. This is
not a product CLI or a complete implementation of Q3.
"""
import hashlib
import os
import re
import secrets
import stat

import candidate_default_probe as probe
import candidate_desktop
import installation_paths as paths
import installation_operation as operation
import installation_registry as registry
import mime_recovery as mime
from tests.experiments import rebind_journal as journal, rebind_restoration as restoration, rebind_state


class RegisterError(Exception):
    pass


def _verify(callback, phase, evidence):
    if not callable(callback) or callback(phase, evidence) is not True:
        raise RegisterError('配置または候補の検証が成立しません')


def _id(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def _new_file(directory, name, data, mode):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 mode, dir_fd=directory)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise RegisterError('一時ファイルを書き込めません')
            view = view[count:]
        os.fsync(fd)
        identity = _id(fd)
    finally:
        os.close(fd)
    os.fsync(directory)
    return identity


def _context_check(config, apps, ctx, *, effective=True, expected_effective=None):
    paths.verify_xdg_directory_path(ctx['target_directory'], config)
    paths.verify_xdg_directory_path(ctx['desktop_directory'], apps)
    if ([os.fstat(config).st_dev, os.fstat(config).st_ino] != ctx['parent_identity']
            or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != ctx['desktop_parent_identity']
            or mime._environment() != ctx['environment'] or mime._target_directory() != ctx['target_directory']):
        raise RegisterError('設定または候補の親・環境が変更されました')
    probe._desktop_sources_absent(config, (ctx['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
    if effective and probe._query_effective() != (ctx['effective_id'] if expected_effective is None else expected_effective):
        raise RegisterError('実効既定が変更されました')


def _check_initial(record):
    reference = record.get('mime_recovery')
    if reference is None:
        operation.validate(record, parent=record['parent'], forwarder_dir=record['forwarder_dir'])
        return
    if not isinstance(reference, dict) or reference.get('state') != 'none' or 'seal' not in reference:
        raise RegisterError('登録前の基本導入ではありません')
    core = dict(reference)
    del core['seal']
    journal._validate_next(dict(record, mime_recovery=core))


def begin(handle, registration, observed, expected_candidate, verify):
    if not isinstance(expected_candidate, bytes) or not expected_candidate or len(expected_candidate) > mime.MAX_BYTES:
        raise RegisterError('候補desktopの内容が不正です')
    if (handle.names() != {registry.COMMITTED}
            or handle.mime_names() & {registry.REBIND_FORMAT, registry.REBIND_JOURNAL, registry.REBIND_SOURCE,
                                      registry.REBIND_SEAL, registry.REBIND_PUBLISH}):
        raise RegisterError('登録を開始できない記録があります')
    reg, before, _, associated = restoration.read_registration(handle, registration)
    ctx, candidate = reg['context'], reg['candidate']
    if (not isinstance(observed, dict) or observed.get('config') != before
            or any(observed.get(key) != value for key, value in ctx.items())
            or not probe.candidate_preflight(associated, ctx['effective_id'], candidate)):
        raise RegisterError('登録前の観測が一致しません')
    old = handle.read(registry.COMMITTED)
    record = journal._decode(old[0])
    _check_initial(record)
    _verify(verify, 'before', record)
    if probe._observe(candidate, allow_guard_proposal=True) != observed:
        raise RegisterError('登録前の状態が変更されました')
    barrier = {'schema': 1, 'format': 'dpane-rebind-format', 'uid': os.getuid(),
               'registry': [os.fstat(handle.registry).st_dev, os.fstat(handle.registry).st_ino]}
    handle.create(registry.REBIND_FORMAT, journal._encode(barrier))
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            _context_check(config, apps, ctx)
            mime._reject_temporaries(config)
            if probe._observe(candidate, allow_guard_proposal=True) != observed:
                raise RegisterError('登録前の状態が変更されました')
            guard_temp = '.dpane-mime-guard-' + secrets.token_hex(16)
            candidate_temp = '.dpane-retired-' + secrets.token_hex(16)
            mode = 0o600 if before is None else ctx['file_identity'][2]
            config_id = _new_file(config, guard_temp, associated, mode)
            candidate_id = _new_file(apps, candidate_temp, expected_candidate, 0o600)
            evidence = {'registration': registration, 'guard_temp': guard_temp, 'guard_identity': config_id,
                        'candidate_temp': candidate_temp, 'candidate_identity': candidate_id,
                        'candidate_sha256': hashlib.sha256(expected_candidate).hexdigest()}
            _context_check(config, apps, ctx)
            if probe._observe(candidate, allow_guard_proposal=True) != observed or handle.read(registry.COMMITTED) != old:
                raise RegisterError('登録前の状態が変更されました')
            _verify(verify, 'before', record)
            journal.RebindJournal(handle).begin('candidate-register', evidence,
                lambda phase, value: phase == 'before' and value == evidence and verify('before', record) is True)
        finally:
            os.close(apps)
    finally:
        os.close(config)


def _old(handle, expected_candidate):
    entry = journal._decode(handle.read(registry.REBIND_JOURNAL)[0])
    if (set(entry) != {'schema', 'format', 'id', 'kind', 'before', 'source', 'evidence'}
            or type(entry['schema']) is not int or entry['schema'] != 1
            or entry['format'] != 'dpane-rebind-journal' or entry['kind'] != 'candidate-register'):
        raise RegisterError('候補登録の操作予定が不正です')
    current = journal._matches(handle, entry['before'])
    source = journal._matches(handle, entry['source'])
    if current[0] != source[0]:
        raise RegisterError('登録前の確定記録が一致しません')
    record = journal._decode(current[0])
    _check_initial(record)
    e = entry['evidence']
    fields = {'registration', 'guard_temp', 'guard_identity', 'candidate_temp', 'candidate_identity', 'candidate_sha256'}
    if (not isinstance(e, dict) or set(e) != fields or not isinstance(e['guard_temp'], str)
            or not re.fullmatch(r'\.dpane-mime-guard-[0-9a-f]{32}', e['guard_temp'])
            or not isinstance(e['candidate_temp'], str)
            or not re.fullmatch(r'\.dpane-retired-[0-9a-f]{32}', e['candidate_temp'])
            or not isinstance(expected_candidate, bytes)
            or hashlib.sha256(expected_candidate).hexdigest() != e['candidate_sha256']):
        raise RegisterError('候補登録の実体予定が不正です')
    reg, before, _, associated = restoration.read_registration(handle, e['registration'])
    return e, current, record, reg, before, associated


def resume(handle, expected_candidate, refresh_cache, verify):
    j = journal.RebindJournal(handle)
    names = handle.mime_names()
    if registry.REBIND_PUBLISH in names or registry.REBIND_SEAL in names:
        # Pending C already contains the exact candidate and R references.
        if registry.REBIND_PUBLISH in names:
            p = journal._decode(handle.read(registry.REBIND_PUBLISH)[0])
            journal._validate_publish(p)
            current = handle.read(registry.COMMITTED)
            if journal._ref(registry.COMMITTED, current) == p['before']:
                value = journal._decode(journal._matches(handle, p['pending'])[0])
                rebind_state.verify_active(handle, value, expected_candidate)
                _verify(verify, 'candidate-active', value)
                j.publish(lambda _, data: rebind_state.verify_active(handle, data['record'], expected_candidate)
                          and verify('candidate-active', data['record']) is True)
            elif journal._ref(registry.TRANSITION, current) != p['transition']:
                raise RegisterError('旧／新の確定記録が判別できません')
        current_value = journal._decode(handle.read(registry.COMMITTED)[0])
        rebind_state.verify_active(handle, current_value, expected_candidate)
        _verify(verify, 'candidate-active', current_value)
        j.finish(lambda _, data: rebind_state.verify_active(handle, data['record'], expected_candidate)
                 and verify('candidate-active', data['record']) is True)
        return
    if handle.names() & {registry.PENDING, registry.TRANSITION}:
        raise RegisterError('公開許可のないC候補があります')
    e, old, record, reg, before, associated = _old(handle, expected_candidate)
    ctx, candidate = reg['context'], reg['candidate']
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            def config_state():
                if before is None:
                    return mime._observe_absent_guard_publication(config, e['guard_temp'], associated,
                                                                  e['guard_identity'])
                return mime._observe_candidate_restoration_replacement(config, e['guard_temp'], before,
                    ctx['file_identity'], associated, e['guard_identity'])
            def candidate_state():
                return candidate_desktop._observe_retired_candidate(apps, candidate, e['candidate_temp'],
                    e['candidate_identity'], e['candidate_sha256'])
            _context_check(config, apps, ctx)
            if not probe.candidate_preflight(associated, ctx['effective_id'], candidate):
                raise RegisterError('既定維持の条件が成立しません')
            config_status, desktop_status = config_state(), candidate_state()
            if desktop_status != 'retired' and config_status not in ('published', 'after-replace'):
                raise RegisterError('候補と保護設定の順序が一致しません')
            _verify(verify, 'registration-progress', {'record': record, 'evidence': e})
            if config_status in ('staged', 'before-replace'):
                _context_check(config, apps, ctx)
                if before is None:
                    os.link(e['guard_temp'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config,
                            follow_symlinks=False)
                else:
                    os.replace(e['guard_temp'], 'mimeapps.list', src_dir_fd=config, dst_dir_fd=config)
                os.fsync(config)
                config_status = config_state()
            if config_status == 'linked':
                _context_check(config, apps, ctx)
                os.unlink(e['guard_temp'], dir_fd=config)
                os.fsync(config)
                config_status = config_state()
            if config_status not in ('published', 'after-replace'):
                raise RegisterError('候補設定の公開が未完了です')
            _context_check(config, apps, ctx)
            if candidate_state() == 'retired':
                if config_state() not in ('published', 'after-replace'):
                    raise RegisterError('候補公開前の設定が変更されました')
                again, again_old, _, _, _, _ = _old(handle, expected_candidate)
                if again != e or again_old != old:
                    raise RegisterError('候補登録の記録が変更されました')
                _verify(verify, 'registration-progress', {'record': record, 'evidence': e})
                os.link(e['candidate_temp'], candidate, src_dir_fd=apps, dst_dir_fd=apps, follow_symlinks=False)
                os.fsync(apps)
            if candidate_state() == 'linked':
                _context_check(config, apps, ctx)
                os.unlink(e['candidate_temp'], dir_fd=apps)
                os.fsync(apps)
            if candidate_state() != 'present':
                raise RegisterError('候補の公開が未完了です')
            _context_check(config, apps, ctx)
            if not callable(refresh_cache):
                raise RegisterError('desktopキャッシュを更新できません')
            refresh_cache(ctx['desktop_directory'])
            _context_check(config, apps, ctx)
        finally:
            os.close(apps)
    finally:
        os.close(config)
    candidate_ref = {'desktop_id': candidate, 'sha256': e['candidate_sha256'], 'identity': e['candidate_identity'],
                     'parent_identity': ctx['desktop_parent_identity']}
    mime_ref = {'schema': 8, 'format': 'dpane-current-rebind', 'state': 'candidate',
                'target_directory': ctx['target_directory'], 'file_name': 'mimeapps.list',
                'registration': e['registration'], 'default': None, 'candidate': candidate_ref}
    value = dict(record, operation='mime-change', mime_recovery=mime_ref,
                 prune=None, uninstall=None, previous={'sha256': hashlib.sha256(old[0]).hexdigest()})
    check_value = dict(value, mime_recovery=dict(mime_ref,
        seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
    def validate_next(*_):
        return (rebind_state.verify_active(handle, check_value, expected_candidate)
                and verify('candidate-active', check_value) is True)
    reg_names = [item['name'] for item in (reg['before'], reg['protected'], reg['after']) if item is not None]
    j.stage(value, [], {'registration': e['registration'], 'candidate': candidate_ref}, validate_next,
            retained_names=reg_names)
    j.publish(validate_next)
    j.finish(validate_next)
