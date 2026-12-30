"""Read-only candidate/R verification for isolated new-format maintenance.

This checks the current MIME keys, candidate and GIO. The caller separately
validates the active runtime, retained versions, forwarder and pinned parents.
It authorises no file creation, replacement or deletion.
"""
import hashlib
import os
import stat

import candidate_default_probe as probe
import installation_launch as launch
import installation_paths as paths
import mime_recovery as mime
from mime_restore_plan import _directory_targets
from tests.experiments import rebind_journal as journal, rebind_restoration as restoration


class StateError(Exception):
    pass


def verify_active(handle, record, expected_candidate, *, allowed_temporary=None, allow_external=False):
    if not isinstance(expected_candidate, bytes):
        raise StateError('候補desktopの期待内容がありません')
    reference = record.get('mime_recovery') if isinstance(record, dict) else None
    if not isinstance(reference, dict) or 'seal' not in reference:
        raise StateError('確定した候補状態ではありません')
    core = dict(reference)
    del core['seal']
    journal._validate_next(dict(record, mime_recovery=core))
    state = reference['state']
    if state not in ('candidate', 'dpane-default', 'external-default'):
        raise StateError('この候補状態の検証には未対応です')
    if type(allow_external) is not bool or (allow_external and state not in ('candidate', 'dpane-default')):
        raise StateError('外部既定の検証条件が不正です')
    external_state = allow_external or state == 'external-default'
    reg, _, _, associated = restoration.read_registration(handle, reference['registration'])
    ctx = reg['context']
    candidate = reference['candidate']
    if (reference['target_directory'] != ctx['target_directory']
            or candidate['desktop_id'] != reg['candidate']
            or candidate['parent_identity'] != ctx['desktop_parent_identity']
            or hashlib.sha256(expected_candidate).hexdigest() != candidate['sha256']
            or mime._environment() != ctx['environment']
            or mime._target_directory() != ctx['target_directory']):
        raise StateError('候補または環境が一致しません')
    if state in ('candidate', 'external-default'):
        desired = associated
        effective = ctx['effective_id']
    else:
        default, _, desired = restoration.read_default(handle, reference['default'])
        if default['registration'] != reference['registration']:
            raise StateError('既定変更と登録が一致しません')
        effective = candidate['desktop_id']
    config = paths.open_xdg_directory(ctx['target_directory'])
    try:
        apps = paths.open_xdg_directory(ctx['desktop_directory'])
        try:
            def check():
                paths.verify_xdg_directory_path(ctx['target_directory'], config)
                paths.verify_xdg_directory_path(ctx['desktop_directory'], apps)
                if ([os.fstat(config).st_dev, os.fstat(config).st_ino] != ctx['parent_identity']
                        or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != ctx['desktop_parent_identity']
                        or mime._environment() != ctx['environment']):
                    raise StateError('候補または設定の親・環境が変更されました')
                probe._desktop_sources_absent(config, (ctx['environment']['XDG_CURRENT_DESKTOP'] or '').split(':'))
                mime._reject_temporaries(config, allowed=allowed_temporary)
                data = mime._read(config)
                actual_targets, expected_targets = _directory_targets(data), _directory_targets(desired)
                if (data is None or (not external_state and actual_targets != expected_targets)
                        or (external_state and ((allow_external and actual_targets['Default Applications'] == expected_targets['Default Applications'])
                            or any(actual_targets[key] != expected_targets[key]
                                   for key in ('Added Associations', 'Removed Associations'))))):
                    raise StateError('対象設定が競合しています')
                identity = mime._file_identity(config)
                info, digest, content = launch._file(apps, candidate['desktop_id'], limit=mime.MAX_BYTES)
                if ([info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != candidate['identity']
                        or digest != candidate['sha256'] or content != expected_candidate):
                    raise StateError('候補desktopが変更されました')
                return data, identity
            first = check()
            actual_effective = probe._query_effective()
            if external_state:
                if (not actual_effective or actual_effective == candidate['desktop_id']
                        or not probe.candidate_preflight(first[0], actual_effective, candidate['desktop_id'])):
                    raise StateError('後続の外部既定を確認できません')
                effective = actual_effective
            if (actual_effective != effective
                    or candidate['desktop_id'] not in probe._query_associated()
                    or (state == 'candidate' and not probe.candidate_preflight(first[0], effective,
                                                                               candidate['desktop_id']))):
                raise StateError('GIOの候補または実効既定が一致しません')
            if check() != first or probe._query_effective() != effective:
                raise StateError('候補検証中に設定または実効既定が変更されました')
            return True
        finally:
            os.close(apps)
    finally:
        os.close(config)
