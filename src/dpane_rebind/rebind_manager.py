"""Locked entry points for the current R/C/J management protocol."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import subprocess

import candidate_desktop
import installation_install as install
import installation_entry
import installation_foundation
import installation_launch as launch
import installation_operation as operation
import installation_paths as paths
import installation_registry as registry
import menu_registration
import mime_recovery
from dpane_rebind import (rebind_access as access, rebind_journal as journal,
    rebind_restoration as restoration, rebind_layout as layout_verify, rebind_state as state,
    rebind_register_operation as register, rebind_default_operation as default,
    rebind_retire_operation as retire, rebind_update_operation as update,
    rebind_prune_operation as prune)
from dpane_rebind import rebind_prune


class ManagerError(Exception):
    pass


ERRORS = (ManagerError, access.AccessError, journal.RebindError, restoration.RestorationError,
          layout_verify.LayoutError, state.StateError, register.RegisterError, default.DefaultError,
          retire.RetireError, update.UpdateError, prune.PruneOperationError, rebind_prune.PruneError,
          registry.RegistryError, paths.InstallationPathError, launch.LaunchError,
          installation_entry.EntryError, installation_foundation.FoundationError, menu_registration.MenuError,
          install.InstallationError, OSError, ValueError, subprocess.SubprocessError)


def _refresh(directory):
    subprocess.run(['/usr/bin/update-desktop-database', directory], check=True, capture_output=True)


def _check_entry_capability(record):
    """Refuse registration unless the recorded entry implements this protocol."""
    package = Path(__file__).resolve().parent
    template = package.parent / 'rebind_entry_template.py'
    if not template.is_file():
        template = package.parent.parent / 'packaging/release/formal_entry.py'
    required = {'dpane-entry': template}
    required.update({'dpane_rebind/' + name: package / name for name in (
        '__init__.py', 'rebind_access.py', 'rebind_manager.py', 'rebind_journal.py',
        'rebind_restoration.py', 'rebind_state.py', 'rebind_register_operation.py',
        'rebind_default_operation.py', 'rebind_retire_operation.py', 'rebind_layout.py',
        'rebind_update_operation.py', 'rebind_prune.py', 'rebind_prune_operation.py')})
    required.update({name: package.parent / name for name in (
        'installation_paths.py', 'installation_foundation.py', 'installation_registry.py',
        'installation_launch.py', 'installation_contract.py', 'installation_entry.py',
        'installation_joint.py', 'installation_operation.py', 'mime_restore_plan.py',
        'mime_recovery.py', 'installation_install.py', 'installation_settings.py', 'keybindings.py',
        'desktop_registration.py', 'candidate_default_probe.py', 'candidate_desktop.py',
        'menu_registration.py')})
    contract = record.get('contract') if isinstance(record, dict) else None
    inventory = contract.get('entry_files') if isinstance(contract, dict) else None
    if not isinstance(inventory, dict):
        raise ManagerError('起動入口の管理記録が不正です')
    for name, source in required.items():
        entry = inventory.get(name)
        if (not isinstance(entry, dict) or entry.get('type') != 'file'
                or hashlib.sha256(source.read_bytes()).hexdigest() != entry.get('sha256')):
            raise ManagerError('既存の起動入口が新形式に対応していません。配置を保持して確認してください')


def _pending_kind(handle):
    names = handle.mime_names()
    if registry.REBIND_JOURNAL in names:
        return journal._decode(handle.read(registry.REBIND_JOURNAL)[0]).get('kind')
    if registry.REBIND_SEAL in names:
        seal = journal._decode(handle.read(registry.REBIND_SEAL)[0])
        journal._validate_seal(seal)
        evidence = seal['evidence']
        if 'final' in evidence:
            return 'candidate-retire'
        if 'registration' in evidence:
            return 'candidate-register'
        if 'action' in evidence:
            return 'default-' + str(evidence['action'])
        if set(evidence) == {'effective'}:
            return 'default-external'
        if 'version' in evidence:
            name = registry.PENDING if registry.PENDING in handle.names() else registry.COMMITTED
            return journal._decode(handle.read(name)[0]).get('operation')
    return None


def _retained(handle, record):
    ref = record['mime_recovery']
    if ref['state'] == 'none':
        return []
    reg, _, _, _ = restoration.read_registration(handle, ref['registration'])
    names = [item['name'] for item in (reg['before'], reg['protected'], reg['after']) if item is not None]
    if ref['default'] is not None:
        saved, _, _ = restoration.read_default(handle, ref['default'])
        names.extend([saved['before']['name'], saved['after']['name']])
    return names


def perform(action, installer, *, version=None):
    """Execute or resume one explicit operation; incomplete unknown states stop."""
    layout = paths.release_layout()
    with registry.acquire(mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h, ExitStack() as stack:
        installer._verify_menu(h)
        if not h.menu_names():
            raise ManagerError('基本導入のメニューを確認できません')
        parent = paths.open_release_directory(layout.parent)
        stack.callback(os.close, parent)
        forwarder = paths.open_release_directory(layout.forwarder_dir)
        stack.callback(os.close, forwarder)
        runtime = launch._directory(parent, 'runtime')
        stack.callback(os.close, runtime)
        versions = launch._directory(runtime, 'versions')
        stack.callback(os.close, versions)
        desktop = candidate_desktop._expected(layout)
        def parents():
            installer._check_prune_parents(layout, parent, runtime, versions)
            paths.verify_release_directory_path(layout.forwarder_dir, forwarder)
        def basic(phase, data):
            if phase in ('registration-progress', 'retirement-progress'):
                value = data['record']
            elif phase == 'after' and isinstance(data, dict) and 'context' in data:
                value = journal._decode(h.read(registry.COMMITTED)[0])
            else:
                value = data
            return layout_verify.verify(value, parent, forwarder)
        def maintenance(phase, data):
            updating = pruning = None
            if phase == 'before':
                value = data
            elif phase in ('staged', 'resume-update', 'switch', 'after-update'):
                value, updating = data['old'], data['evidence']
            elif phase in ('resume-prune', 'after-prune'):
                value, pruning = data['record'], data['evidence']
            elif phase == 'before-publication':
                value = data['next']
            elif phase in ('publish', 'cleanup'):
                value = data['record']
            else:
                return False
            if 'seal' not in value['mime_recovery']:
                value = dict(value, mime_recovery=dict(value['mime_recovery'],
                    seal={'name': registry.REBIND_SEAL, 'sha256': 'a' * 64, 'identity': [1, 1]}))
            return (layout_verify.verify(value, parent, forwarder, update=updating, prune=pruning)
                    and (value['mime_recovery']['state'] == 'none'
                         or state.verify_active(h, value, desktop)))
        if registry.COMMITTED not in h.names():
            raise ManagerError('起動入口の確定記録がありません')
        _check_entry_capability(journal._decode(h.read(registry.COMMITTED)[0]))
        pending = _pending_kind(h)
        allowed = {'register': {'candidate-register'}, 'select': {'default-select'},
                   'restore': {'default-restore', 'default-external'}, 'retire': {'candidate-retire'},
                   'update': {'update'}, 'prune': {'prune'}}
        if action not in allowed or (pending is not None and pending not in allowed[action]):
            raise ManagerError('別の操作または不明な途中記録があります')
        if pending is not None and action in ('update', 'prune'):
            name = registry.REBIND_JOURNAL if registry.REBIND_JOURNAL in h.mime_names() else registry.REBIND_SEAL
            evidence = journal._decode(h.read(name)[0]).get('evidence')
            if not isinstance(evidence, dict) or evidence.get('version') != version:
                raise ManagerError('指定した版と途中操作が一致しません')
        if pending is None:
            if action == 'register' and not h.mime_names():
                if h.names() != {registry.COMMITTED}:
                    raise ManagerError('未完了の操作記録があります')
                raw = h.read(registry.COMMITTED)[0]
                old = journal._decode(raw)
                if old.get('mime_recovery') is None:
                    operation.validate(old, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                else:
                    old = access.read_stable(h, layout)
                    if old['mime_recovery']['state'] != 'none':
                        raise ManagerError('候補は既に登録されています')
                basic('before', old)
                r, _, observed = restoration.observe_and_prepare_registration(h, mime_recovery.DESKTOP_ID)
                register.begin(h, r, observed, desktop, basic)
            else:
                old = access.read_stable(h, layout)
                if action == 'select':
                    default.begin(h, 'select', desktop, basic)
                elif action == 'restore':
                    default.begin(h, 'restore', desktop, basic)
                elif action == 'retire':
                    if old['mime_recovery']['state'] == 'dpane-default':
                        raise ManagerError('先に既定を解除してください')
                    retire.begin(h, desktop, basic)
                elif action == 'update':
                    launch._version(version)
                    _, files, entries = install._candidate_snapshot(installer.payload_source, installer.entry_source, version)
                    contract = dict(old['contract'], version=version, entry_files=entries)
                    update.begin(h, runtime, versions, installer.payload_source, version, contract, files,
                                 parents, maintenance)
                elif action == 'prune':
                    prune.begin(h, versions, version, parents, maintenance)
                else:
                    raise ManagerError('操作の開始状態が不正です')
        if action == 'register':
            register.resume(h, desktop, _refresh, basic)
        elif action in ('select', 'restore'):
            default.resume(h, desktop, basic)
        elif action == 'retire':
            retire.resume(h, desktop, _refresh, basic)
        else:
            # During pre-publication C is still the old record. After C1,
            # retained references are read from the operation seal itself.
            names = h.mime_names()
            retained = []
            if registry.REBIND_PUBLISH not in names and registry.REBIND_SEAL not in names:
                old = journal._decode(h.read(registry.COMMITTED)[0])
                retained = _retained(h, old)
            if action == 'update':
                update.resume(h, runtime, versions, parents, maintenance, retained_names=retained)
            else:
                prune.resume(h, versions, parents, maintenance, retained_names=retained)


def is_new():
    """Select a protocol under a shared lock; every write revalidates under an exclusive lock."""
    with registry.acquire(shared=True, mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
        mime_names = h.mime_names()
        if mime_names & registry.REBIND_RECORDS:
            return True
        if mime_names:
            raise ManagerError('旧形式または未対応のMIME記録があるため操作を停止します')
        if registry.COMMITTED not in h.names():
            return False
        record = journal._decode(h.read(registry.COMMITTED)[0])
        ref = record.get('mime_recovery')
        return isinstance(ref, dict) and ref.get('format') == 'dpane-current-rebind'


def retire_with_restore(installer):
    """Restore an active default before retiring its candidate, with revalidation at each step."""
    with registry.acquire(shared=True, mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
        pending = _pending_kind(h)
        if pending in ('default-restore', 'default-external'):
            restore_first = True
        elif pending is not None:
            if pending != 'candidate-retire':
                raise ManagerError('別の途中操作があります')
            restore_first = False
        else:
            current = access.read_stable(h, paths.release_layout())
            if current['mime_recovery']['state'] == 'none':
                return False
            restore_first = current['mime_recovery']['state'] == 'dpane-default'
    if restore_first:
        perform('restore', installer)
    perform('retire', installer)
    return True


def resume_maintenance(installer, action):
    """Resume the explicitly requested recorded operation and version."""
    if action not in ('update', 'prune'):
        raise ManagerError('再開する操作が不正です')
    with registry.acquire(shared=True, mime_recovery=True, menu_recovery=True, rebind_recovery=True) as h:
        if _pending_kind(h) != action:
            raise ManagerError('再開できる対象操作がありません')
        name = registry.REBIND_JOURNAL if registry.REBIND_JOURNAL in h.mime_names() else registry.REBIND_SEAL
        evidence = journal._decode(h.read(name)[0]).get('evidence')
        version = evidence.get('version') if isinstance(evidence, dict) else None
        launch._version(version)
    perform(action, installer, version=version)
