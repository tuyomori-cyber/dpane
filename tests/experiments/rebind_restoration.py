"""Immutable R registration/default records for the isolated rebind protocol.

These helpers only save and plan. They never modify MIME files or create a
candidate, and do not establish precedence or the GIO effective default.
The operation-specific caller must authenticate observations and ordering.
"""
import installation_registry as registry
from mime_restore_plan import (MimePlanError, plan_candidate_association,
    plan_candidate_restoration, plan_default_change, plan_default_guard,
    plan_guard_restore, plan_guarded_default_restore)
from tests.experiments import rebind_journal as journal


class RestorationError(Exception):
    pass


R_REG_BEFORE = 'mime-rebind-registration-before-v1.snapshot'
R_REG_AFTER = 'mime-rebind-registration-after-v1.snapshot'
R_REG_GUARD = 'mime-rebind-registration-protection-v1.snapshot'
R_DEFAULT_BEFORE = 'mime-rebind-default-before-v1.snapshot'
R_DEFAULT_AFTER = 'mime-rebind-default-after-v1.snapshot'


def _ref(handle, name):
    return journal._ref(name, handle.read(name))


def _verify(callback, context, before):
    if not callable(callback) or callback(context, before) is not True:
        raise RestorationError('対象と実効既定の検証が成立しません')


def _save(handle, name, data):
    if data is None:
        return None
    handle.create(name, data)
    return _ref(handle, name)


def _load(handle, reference, name):
    if reference is None:
        return None
    if not isinstance(reference, dict) or reference.get('name') != name:
        raise RestorationError('復元情報の参照が不正です')
    return journal._matches(handle, reference)[0]


def _context(value):
    if (not isinstance(value, dict) or set(value) != {'target_directory', 'parent_identity',
                                                      'effective_id', 'environment', 'file_identity',
                                                      'desktop_directory', 'desktop_parent_identity'}
            or not isinstance(value['target_directory'], str)
            or not value['target_directory'].startswith('/')
            or any(p in ('', '.', '..') for p in value['target_directory'].split('/')[1:])
            or not isinstance(value['parent_identity'], list) or len(value['parent_identity']) != 2
            or any(type(n) is not int or n < 0 for n in value['parent_identity'])
            or not isinstance(value['effective_id'], str) or not value['effective_id'].endswith('.desktop')
            or (value['file_identity'] is not None and
                (not isinstance(value['file_identity'], list) or len(value['file_identity']) != 3
                 or any(type(n) is not int or n < 0 for n in value['file_identity'])))
            or not isinstance(value['desktop_directory'], str) or not value['desktop_directory'].startswith('/')
            or any(p in ('', '.', '..') for p in value['desktop_directory'].split('/')[1:])
            or not isinstance(value['desktop_parent_identity'], list)
            or len(value['desktop_parent_identity']) != 2
            or any(type(n) is not int or n < 0 for n in value['desktop_parent_identity'])
            or not isinstance(value['environment'], dict)):
        raise RestorationError('復元先の観測が不正です')


def prepare_registration(handle, before, candidate, context, *, guard, verify):
    _context(context)
    if not isinstance(guard, bool) or (before is not None and not isinstance(before, bytes)):
        raise RestorationError('登録前の状態が不正です')
    if (before is None) != (context['file_identity'] is None):
        raise RestorationError('登録前の設定と実体が一致しません')
    _verify(verify, context, before)
    try:
        protected = plan_default_guard(before, context['effective_id']) if guard else before
        applied = plan_candidate_association(protected, candidate)
    except MimePlanError as exc:
        raise RestorationError('候補登録の設定案が不正です') from exc
    names = {registry.REBIND_REGISTRATION, R_REG_BEFORE, R_REG_AFTER, R_REG_GUARD}
    if handle.mime_names() & names:
        raise RestorationError('登録前の復元情報が既にあります')
    if any(data is not None and len(data) > registry.MAX_RECORD_BYTES for data in (before, protected, applied)):
        raise RestorationError('復元情報が大きすぎます')
    before_ref = _save(handle, R_REG_BEFORE, before)
    guard_ref = _save(handle, R_REG_GUARD, protected) if guard else None
    after_ref = _save(handle, R_REG_AFTER, applied)
    value = {'schema': 1, 'format': 'dpane-rebind-registration', 'context': context,
             'candidate': candidate, 'guard': guard, 'before': before_ref,
             'protected': guard_ref, 'after': after_ref}
    _verify(verify, context, before)
    handle.create(registry.REBIND_REGISTRATION, journal._encode(value))
    return _ref(handle, registry.REBIND_REGISTRATION), applied


def observe_and_prepare_registration(handle, candidate):
    """Capture a candidate using the existing real GIO/XDG preflight.

    This saves only R. It does not apply a guard or create the candidate.
    The complete observation must also be bound into the operation's J before
    any configuration or desktop object is changed.
    """
    import candidate_default_probe as probe
    observed = probe._observe(candidate, allow_guard_proposal=True)
    guard = not probe.candidate_preflight(observed['config'], observed['effective_id'], candidate)
    keys = ('target_directory', 'parent_identity', 'effective_id', 'environment', 'file_identity',
            'desktop_directory', 'desktop_parent_identity')
    context = {key: observed[key] for key in keys}
    def verify(current_context, before):
        return (current_context == context and before == observed['config']
                and probe._observe(candidate, allow_guard_proposal=True) == observed)
    ref, applied = prepare_registration(handle, observed['config'], candidate, context,
                                        guard=guard, verify=verify)
    return ref, applied, observed


def read_registration(handle, reference):
    if reference.get('name') != registry.REBIND_REGISTRATION:
        raise RestorationError('登録の参照が不正です')
    value = journal._decode(journal._matches(handle, reference)[0])
    fields = {'schema', 'format', 'context', 'candidate', 'guard', 'before', 'protected', 'after'}
    if (set(value) != fields or type(value['schema']) is not int or value['schema'] != 1
            or value['format'] != 'dpane-rebind-registration' or type(value['guard']) is not bool):
        raise RestorationError('登録の復元情報が不正です')
    _context(value['context'])
    before = _load(handle, value['before'], R_REG_BEFORE)
    if (before is None) != (value['context']['file_identity'] is None):
        raise RestorationError('登録前の設定と実体が一致しません')
    protected = _load(handle, value['protected'], R_REG_GUARD)
    after = _load(handle, value['after'], R_REG_AFTER)
    try:
        expected = plan_default_guard(before, value['context']['effective_id']) if value['guard'] else before
        if (protected != (expected if value['guard'] else None)
                or after != plan_candidate_association(expected, value['candidate'])):
            raise RestorationError('登録の復元情報が一致しません')
    except MimePlanError as exc:
        raise RestorationError('登録の復元情報が不正です') from exc
    return value, before, expected, after


def prepare_default(handle, registration_ref, before, context, verify, *, return_state='candidate'):
    reg, _, _, associated = read_registration(handle, registration_ref)
    _context(context)
    if any(context[key] != reg['context'][key]
           for key in ('target_directory', 'parent_identity', 'environment',
                       'desktop_directory', 'desktop_parent_identity')):
        raise RestorationError('登録時と既定変更時の対象が一致しません')
    if not isinstance(before, bytes) or context['file_identity'] is None or return_state not in ('candidate', 'external-default'):
        raise RestorationError('既定変更前の設定がありません')
    _verify(verify, context, before)
    # Existing planner rejects a conflict on any of the relevant keys while
    # preserving unrelated changes between registration and default change.
    from mime_restore_plan import plan_guarded_default_change, _directory_targets
    if return_state == 'candidate':
        proposal = plan_guarded_default_change(associated, before, reg['candidate'])
        if proposal.status != 'change-target':
            raise RestorationError('既定変更の対象が競合しています')
        after = proposal.content
    else:
        current_keys, associated_keys = _directory_targets(before), _directory_targets(associated)
        if any(current_keys[key] != associated_keys[key] for key in ('Added Associations', 'Removed Associations')):
            raise RestorationError('候補関連付けが競合しています')
        after = plan_default_change(before, reg['candidate'])
    names = {registry.REBIND_DEFAULT, R_DEFAULT_BEFORE, R_DEFAULT_AFTER}
    if handle.mime_names() & names:
        raise RestorationError('既定変更の復元情報が既にあります')
    if any(len(data) > registry.MAX_RECORD_BYTES for data in (before, after)):
        raise RestorationError('復元情報が大きすぎます')
    before_ref = _save(handle, R_DEFAULT_BEFORE, before)
    after_ref = _save(handle, R_DEFAULT_AFTER, after)
    value = {'schema': 1, 'format': 'dpane-rebind-default', 'context': context,
             'registration': registration_ref, 'candidate': reg['candidate'],
             'before': before_ref, 'after': after_ref, 'return_state': return_state}
    _verify(verify, context, before)
    handle.create(registry.REBIND_DEFAULT, journal._encode(value))
    return _ref(handle, registry.REBIND_DEFAULT), after


def read_default(handle, reference):
    if reference.get('name') != registry.REBIND_DEFAULT:
        raise RestorationError('既定変更の参照が不正です')
    value = journal._decode(journal._matches(handle, reference)[0])
    fields = {'schema', 'format', 'context', 'registration', 'candidate', 'before', 'after', 'return_state'}
    if (set(value) != fields or type(value['schema']) is not int or value['schema'] != 1
            or value['format'] != 'dpane-rebind-default'
            or value['return_state'] not in ('candidate', 'external-default')):
        raise RestorationError('既定変更の復元情報が不正です')
    _context(value['context'])
    reg, _, _, _ = read_registration(handle, value['registration'])
    if any(value['context'][key] != reg['context'][key]
           for key in ('target_directory', 'parent_identity', 'environment',
                       'desktop_directory', 'desktop_parent_identity')):
        raise RestorationError('登録と既定変更の復元先が一致しません')
    before = _load(handle, value['before'], R_DEFAULT_BEFORE)
    after = _load(handle, value['after'], R_DEFAULT_AFTER)
    if (not isinstance(before, bytes) or not isinstance(after, bytes) or value['context']['file_identity'] is None
            or reg['candidate'] != value['candidate']
            or after != plan_default_change(before, value['candidate'])):
        raise RestorationError('既定変更の復元情報が一致しません')
    return value, before, after


def plan_default_release(handle, reference, current):
    value, before, after = read_default(handle, reference)
    return plan_guarded_default_restore(before, after, current, value['candidate'])


def plan_candidate_release(handle, reference, current):
    value, _, protected, after = read_registration(handle, reference)
    return plan_candidate_restoration(protected, after, current, value['candidate'])


def plan_guard_release(handle, reference, current, *, candidate_absent):
    value, before, _, _ = read_registration(handle, reference)
    if not value['guard'] or candidate_absent is not True:
        raise RestorationError('候補が無効になる前に保護を解除できません')
    return plan_guard_restore(before, value['context']['effective_id'], current)
