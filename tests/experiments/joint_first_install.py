"""Isolated first-install experiment; not an installer or recovery CLI.

The caller supplies a temporary parent and an already initialized registry.
Only cooperating operations are covered. Partial trees are retained.
"""
import json
import os
from pathlib import Path
import stat

import installation_contract
import installation_entry
import installation_launch
import installation_paths
import installation_registry
from tests.experiments.isolated_installation import (IsolatedInstaller, _remove_tree_synced,
                                                     _sync_directory, _sync_tree)


from installation_joint import (JointInstallError, _forwarder_data, _forwarder_record,
                                _validate_forwarder, _remove_forwarder,
                                _read_record, _validate_pair, _validate_config_binding,
                                _validate_prune_records, verified_joint_runtime,
                                recover_joint_first_commit)


def _create_entry(source, parent, inventory):
    """Copy the flat test bundle using pinned directories and exclusive creation."""
    if any('/' in name or item['type'] != 'file' for name, item in inventory.items()):
        raise JointInstallError('試験用入口は通常ファイルのみの平坦な構成が必要です')
    source_fd = installation_paths.open_existing_directory(source)
    target_fd = None
    try:
        os.mkdir('entry', 0o700, dir_fd=parent)
        target_fd = os.open('entry', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=parent)
        for name, item in sorted(inventory.items()):
            src = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                          dir_fd=source_fd)
            try:
                if not stat.S_ISREG(os.fstat(src).st_mode):
                    raise JointInstallError('入口の配置元が通常ファイルではありません')
                dst = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                              item['mode'], dir_fd=target_fd)
                try:
                    os.fchmod(dst, item['mode'])
                    with os.fdopen(os.dup(src), 'rb') as reader, os.fdopen(os.dup(dst), 'wb') as writer:
                        while chunk := reader.read(65536):
                            writer.write(chunk)
                        writer.flush()
                    os.fsync(dst)
                finally:
                    os.close(dst)
            finally:
                os.close(src)
        os.fsync(target_fd)
        os.fsync(parent)
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(source_fd)


class JointFirstInstall:
    def __init__(self, source, entry_source, parent, *, forwarder_dir=None, config_directory=None):
        self.source = Path(source)
        self.entry_source = Path(entry_source)
        self.parent = Path(parent)
        self.runtime = self.parent / 'runtime'
        self.entry = self.parent / 'entry'
        self.forwarder_dir = self.parent if forwarder_dir is None else Path(forwarder_dir)
        self.forwarder = self.forwarder_dir / 'dpane'
        self.config_directory = str(config_directory) if config_directory is not None else None

    def _run(self, action, version=None, **kwargs):
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            forwarder_fd = None
            try:
                forwarder_fd = installation_paths.open_existing_directory(self.forwarder_dir)
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    installation_paths.verify_directory_path(self.forwarder_dir, forwarder_fd)
                    handle.validate()

                def read_pending():
                    return _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)

                def finish():
                    check()
                    record, pending = read_pending()
                    _validate_pair(self.parent, record)
                    _sync_tree(self.entry)
                    _sync_tree(self.runtime / 'versions' / record['contract']['version'])
                    _sync_directory(self.runtime / 'versions')
                    _sync_directory(self.runtime)
                    os.fsync(parent)
                    _validate_pair(self.parent, record)
                    check()
                    if handle.read('operation.pending') != pending:
                        raise JointInstallError('操作記録が変更されました')
                    handle.commit(pending)

                check()
                if action in ('resume', 'resume_stage', 'cancel'):
                    if handle.names() != {'operation.pending'}:
                        raise JointInstallError('再開対象の記録が一意ではありません')
                    if action == 'resume':
                        finish()
                    elif action == 'resume_stage':
                        record, _ = read_pending()
                        _validate_forwarder(self.forwarder_dir, record['forwarder'])
                        installation_entry.validate_recorded_entry(self.entry, record['contract'])
                        _sync_tree(self.entry)
                        os.fsync(parent)
                        installation_entry.validate_recorded_entry(self.entry, record['contract'])
                        check()

                        class JournalAdapter:
                            def first_record(self):
                                value, raw = read_pending()
                                return ({'operation': 'install', 'version': value['contract']['version'],
                                         'details': value['runtime_files']}, raw[1])

                            def finish_recovered_first(self, expected):
                                if self.first_record() != expected:
                                    raise JointInstallError('操作記録が変更されました')
                                finish()

                        access = Path('/proc/self/fd') / str(parent) / 'runtime'
                        installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                        installer.resume_first_install(JournalAdapter())
                    else:
                        _, pending = read_pending()
                        if any(os.path.lexists(path) for path in (self.runtime, self.entry, self.forwarder)):
                            raise JointInstallError('配置物が残っているため取消しできません')
                        check()
                        handle.remove('operation.pending', pending)
                    return
                if handle.names() or any(os.path.lexists(path) for path in (self.runtime, self.entry, self.forwarder)):
                    raise JointInstallError('既存の記録または配置を採用できません')
                entry_fd = installation_paths.open_existing_directory(self.entry_source)
                try:
                    inventory = installation_launch._manifest(entry_fd)
                finally:
                    os.close(entry_fd)
                if any('/' in name or item['type'] != 'file' for name, item in inventory.items()):
                    raise JointInstallError('試験用入口は通常ファイルのみの平坦な構成が必要です')
                contract = {'schema': 1, 'entry_format': 1, 'record_format': 1,
                            'payload_abi': 1, 'version': version, 'entry_files': inventory}
                installation_contract.validate(contract)
                _validate_config_binding(self.source, self.config_directory)

                def begin(operation, recorded_version, runtime_files):
                    check()
                    if operation != 'install' or recorded_version != version:
                        raise JointInstallError('操作が一致しません')
                    record = {'schema': 2, 'operation': 'install', 'parent': str(self.parent),
                              'contract': contract, 'runtime_files': runtime_files, 'retained': {},
                              'prune': None, 'uninstall': None, 'forwarder': _forwarder_record(self.parent),
                              'forwarder_dir': str(self.forwarder_dir), 'config_directory': self.config_directory}
                    handle.create('operation.pending', (json.dumps(record, sort_keys=True) + '\n').encode())
                    check()
                    # Exclusively create the tree; failure retains it for inspection.
                    _create_entry(self.entry_source, parent, inventory)
                    installation_entry.validate_recorded_entry(self.entry, contract)
                    _sync_tree(self.entry)
                    check()
                    forwarder = os.open('dpane', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                        0o700, dir_fd=forwarder_fd)
                    try:
                        os.fchmod(forwarder, 0o700)
                        with os.fdopen(os.dup(forwarder), 'wb') as stream:
                            stream.write(_forwarder_data(self.parent))
                            stream.flush()
                        os.fsync(forwarder)
                    finally:
                        os.close(forwarder)
                    os.fsync(parent)
                    os.fsync(forwarder_fd)
                    _validate_forwarder(self.forwarder_dir, record['forwarder'])
                    check()

                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.install(version, before_mutation=begin, after_mutation=finish, **kwargs)
            finally:
                if forwarder_fd is not None:
                    os.close(forwarder_fd)
                os.close(parent)

    def install(self, version, **kwargs):
        return self._run('install', version, **kwargs)

    def update(self, version, **kwargs):
        """Update a test installation while preserving the recorded entry."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            try:
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    handle.validate()

                check()
                if handle.names() != {'operation.committed'}:
                    raise JointInstallError('未完了の操作があります')
                old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                _validate_pair(self.parent, old)
                candidate = dict(old['contract'], version=version)
                installation_contract.validate_update(old['contract'], candidate)
                _validate_config_binding(self.source, old['config_directory'])
                retained = dict(old['retained'])
                retained[old['contract']['version']] = old['runtime_files']
                if version in retained:
                    raise JointInstallError('保持中の版には更新できません')
                started = None

                def begin(operation, recorded_version, runtime_files):
                    nonlocal started
                    check()
                    if operation != 'install' or recorded_version != version:
                        raise JointInstallError('操作が一致しません')
                    if handle.read('operation.committed') != old_raw:
                        raise JointInstallError('完了記録が変更されました')
                    _validate_pair(self.parent, old)
                    value = {'schema': 2, 'operation': 'install', 'parent': str(self.parent),
                             'contract': candidate, 'runtime_files': runtime_files, 'retained': retained,
                             'prune': None, 'uninstall': None, 'forwarder': old['forwarder'],
                             'forwarder_dir': str(self.forwarder_dir), 'config_directory': old['config_directory']}
                    handle.create('operation.pending', (json.dumps(value, sort_keys=True) + '\n').encode())
                    started = handle.read('operation.pending')

                def finish():
                    check()
                    value, pending = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    if pending != started or handle.read('operation.committed') != old_raw:
                        raise JointInstallError('操作記録が変更されました')
                    _validate_pair(self.parent, value)
                    _sync_tree(self.entry)
                    _sync_tree(self.runtime / 'versions' / version)
                    _sync_directory(self.runtime / 'versions')
                    _sync_directory(self.runtime)
                    os.fsync(parent)
                    _validate_pair(self.parent, value)
                    check()
                    handle.commit(pending, old_raw)

                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.install(version, before_mutation=begin, after_mutation=finish, **kwargs)
            finally:
                os.close(parent)

    def resume_update(self):
        """Resume a complete staged update after checking both recorded inventories."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            try:
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    handle.validate()

                def records():
                    check()
                    if handle.names() != {'operation.committed', 'operation.pending'}:
                        raise JointInstallError('更新記録を一意に特定できません')
                    old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                    new, new_raw = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    installation_contract.validate_update(old['contract'], new['contract'])
                    _validate_forwarder(self.forwarder_dir, old['forwarder'])
                    retained = dict(old['retained'])
                    retained[old['contract']['version']] = old['runtime_files']
                    if new['retained'] != retained:
                        raise JointInstallError('更新前の保持版と記録が一致しません')
                    if new['config_directory'] != old['config_directory']:
                        raise JointInstallError('更新で設定先を変更できません')
                    installation_entry.validate_recorded_entry(self.entry, old['contract'])
                    versions = self.runtime / 'versions'
                    names = set(os.listdir(versions))
                    candidate = new['contract']['version']
                    allowed = set(retained) | {candidate, candidate + '.staging'}
                    if not set(retained) <= names <= allowed:
                        raise JointInstallError('保持版に不足または想定外の項目があります')
                    fd = os.open(versions, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    try:
                        for name, expected in retained.items():
                            if installation_launch._validate_version(fd, name) != expected:
                                raise JointInstallError('保持版が記録と一致しません')
                    finally:
                        os.close(fd)
                    def legacy(value, raw):
                        return ({'operation': 'install', 'version': value['contract']['version'],
                                 'details': value['runtime_files']}, raw[1])
                    return (legacy(old, old_raw), legacy(new, new_raw)), (old_raw, new_raw), new

                class JournalAdapter:
                    def recovery_records(self):
                        return records()[0]

                    def finish_recovered(self, committed, pending):
                        current, raw, value = records()
                        if current != (committed, pending):
                            raise JointInstallError('更新記録が変更されました')
                        _validate_pair(self_outer.parent, value)
                        _sync_tree(self_outer.entry)
                        _sync_tree(self_outer.runtime / 'versions' / value['contract']['version'])
                        _sync_directory(self_outer.runtime / 'versions')
                        _sync_directory(self_outer.runtime)
                        os.fsync(parent)
                        _validate_pair(self_outer.parent, value)
                        check()
                        if (handle.read('operation.committed'), handle.read('operation.pending')) != raw:
                            raise JointInstallError('更新記録が変更されました')
                        handle.commit(raw[1], raw[0])

                self_outer = self
                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.resume_update(JournalAdapter())
            finally:
                os.close(parent)

    def prune(self, version):
        """Delete a recorded inactive version under one pending operation."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            try:
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    handle.validate()

                check()
                if handle.names() != {'operation.committed'}:
                    raise JointInstallError('未完了の操作があります')
                old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                _validate_pair(self.parent, old)
                if version not in old['retained']:
                    raise JointInstallError('記録された旧版ではありません')
                retained = dict(old['retained'])
                deleted_files = retained.pop(version)
                started = None

                def begin(operation, recorded_version, details):
                    nonlocal started
                    check()
                    if (operation != 'prune' or recorded_version != version
                            or details != {'schema': 1, 'version': version, 'files': deleted_files}):
                        raise JointInstallError('削除予定と記録が一致しません')
                    if handle.read('operation.committed') != old_raw:
                        raise JointInstallError('完了記録が変更されました')
                    _validate_pair(self.parent, old)
                    value = dict(old, operation='prune', retained=retained, prune=details)
                    handle.create('operation.pending', (json.dumps(value, sort_keys=True) + '\n').encode())
                    started = handle.read('operation.pending')

                def finish():
                    check()
                    value, pending = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    if pending != started or handle.read('operation.committed') != old_raw:
                        raise JointInstallError('操作記録が変更されました')
                    _validate_pair(self.parent, value)
                    _sync_directory(self.runtime / 'versions')
                    _sync_directory(self.runtime)
                    os.fsync(parent)
                    _validate_pair(self.parent, value)
                    check()
                    handle.commit(pending, old_raw)

                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.prune(version, before_mutation=begin, after_mutation=finish)
            finally:
                os.close(parent)

    def resume_prune(self):
        """Resume only a recorded old-version deletion with matching survivors."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            try:
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    handle.validate()

                def records():
                    check()
                    if handle.names() != {'operation.committed', 'operation.pending'}:
                        raise JointInstallError('削除記録を一意に特定できません')
                    old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                    new, new_raw = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    _validate_prune_records(self.parent, old, new)
                    detail = new['prune']
                    version = detail['version']
                    active = old['contract']['version']
                    legacy_old = ({'operation': 'install', 'version': active,
                                   'details': old['runtime_files']}, old_raw[1])
                    legacy_new = ({'operation': 'prune', 'version': version, 'details': detail}, new_raw[1])
                    return (legacy_old, legacy_new), (old_raw, new_raw), new

                class JournalAdapter:
                    def recovery_records(self):
                        return records()[0]

                    def cancel_pending(self, committed, pending):
                        current, raw, value = records()
                        if current != (committed, pending):
                            raise JointInstallError('削除記録が変更されました')
                        _validate_pair(self_outer.parent, value)
                        _sync_directory(self_outer.runtime / 'versions')
                        _sync_directory(self_outer.runtime)
                        os.fsync(parent)
                        _validate_pair(self_outer.parent, value)
                        check()
                        if (handle.read('operation.committed'), handle.read('operation.pending')) != raw:
                            raise JointInstallError('削除記録が変更されました')
                        handle.commit(raw[1], raw[0])

                self_outer = self
                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.resume_prune(JournalAdapter())
            finally:
                os.close(parent)

    def uninstall(self):
        """Remove only the recorded test trees; MIME and settings are out of scope."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            forwarder_fd = None
            try:
                forwarder_fd = installation_paths.open_existing_directory(self.forwarder_dir)
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    installation_paths.verify_directory_path(self.forwarder_dir, forwarder_fd)
                    handle.validate()

                check()
                if handle.names() != {'operation.committed'}:
                    raise JointInstallError('未完了の操作があります')
                old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                if old['operation'] == 'uninstall':
                    raise JointInstallError('既に削除されています')
                _validate_pair(self.parent, old)
                versions = {**old['retained'], old['contract']['version']: old['runtime_files']}
                expected = {'active': old['contract']['version'],
                            'versions': {name: {'schema': 1, 'version': name, 'files': files}
                                         for name, files in versions.items()}}
                started = None

                def begin(operation, version, details):
                    nonlocal started
                    check()
                    if operation != 'uninstall' or version is not None or details != expected:
                        raise JointInstallError('削除対象と記録が一致しません')
                    if handle.read('operation.committed') != old_raw:
                        raise JointInstallError('完了記録が変更されました')
                    _validate_pair(self.parent, old)
                    value = dict(old, operation='uninstall', prune=None, uninstall=details)
                    handle.create('operation.pending', (json.dumps(value, sort_keys=True) + '\n').encode())
                    started = handle.read('operation.pending')

                def finish():
                    check()
                    value, pending = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    if pending != started or handle.read('operation.committed') != old_raw:
                        raise JointInstallError('操作記録が変更されました')
                    if os.path.lexists(self.runtime):
                        raise JointInstallError('本体の削除が完了していません')
                    _validate_forwarder(self.forwarder_dir, value['forwarder'])
                    installation_entry.validate_recorded_entry(self.entry, value['contract'])
                    allowed = {name.rstrip('/') for name in value['contract']['entry_files']}
                    access_entry = Path('/proc/self/fd') / str(parent) / 'entry'
                    _remove_tree_synced(access_entry, allowed)
                    _remove_forwarder(self.forwarder_dir, forwarder_fd, value['forwarder'])
                    os.fsync(parent)
                    check()
                    if any(os.path.lexists(path) for path in (self.runtime, self.entry, self.forwarder)):
                        raise JointInstallError('配置物が残っています')
                    handle.commit(pending, old_raw)

                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.uninstall(before_mutation=begin, after_mutation=finish)
            finally:
                if forwarder_fd is not None:
                    os.close(forwarder_fd)
                os.close(parent)

    def resume_uninstall(self):
        """Resume a test-only uninstall when every survivor matches its record."""
        with installation_registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.parent)
            forwarder_fd = None
            try:
                forwarder_fd = installation_paths.open_existing_directory(self.forwarder_dir)
                def check():
                    installation_paths.verify_directory_path(self.parent, parent)
                    installation_paths.verify_directory_path(self.forwarder_dir, forwarder_fd)
                    handle.validate()

                def records():
                    check()
                    if handle.names() != {'operation.committed', 'operation.pending'}:
                        raise JointInstallError('削除記録を一意に特定できません')
                    old, old_raw = _read_record(handle, 'operation.committed', self.parent, self.forwarder_dir)
                    new, new_raw = _read_record(handle, 'operation.pending', self.parent, self.forwarder_dir)
                    versions = {**old['retained'], old['contract']['version']: old['runtime_files']}
                    expected = {'active': old['contract']['version'],
                                'versions': {name: {'schema': 1, 'version': name, 'files': files}
                                             for name, files in versions.items()}}
                    if (old['operation'] == 'uninstall' or new['operation'] != 'uninstall'
                            or new['uninstall'] != expected or new['contract'] != old['contract']
                            or new['runtime_files'] != old['runtime_files']
                            or new['retained'] != old['retained']
                            or new['forwarder'] != old['forwarder']
                            or new['config_directory'] != old['config_directory']):
                        raise JointInstallError('削除記録が一致しません')
                    if os.path.lexists(self.forwarder):
                        _validate_forwarder(self.forwarder_dir, old['forwarder'])
                    if os.path.lexists(self.entry):
                        fd = installation_paths.open_existing_directory(self.entry)
                        try:
                            remaining = installation_launch._manifest(fd)
                        finally:
                            os.close(fd)
                        inventory = old['contract']['entry_files']
                        if any(inventory.get(name) != item for name, item in remaining.items()):
                            raise JointInstallError('入口に不明または変更された項目があります')
                    legacy_old = ({'operation': 'install', 'version': old['contract']['version'],
                                   'details': old['runtime_files']}, old_raw[1])
                    legacy_new = ({'operation': 'uninstall', 'version': None,
                                   'details': expected}, new_raw[1])
                    return (legacy_old, legacy_new), (old_raw, new_raw), new

                class JournalAdapter:
                    def recovery_records(self):
                        return records()[0]

                    def finish_recovered(self, committed, pending):
                        current, raw, value = records()
                        if current != (committed, pending):
                            raise JointInstallError('削除記録が変更されました')
                        if os.path.lexists(self_outer.runtime):
                            raise JointInstallError('本体の削除が完了していません')
                        if os.path.lexists(self_outer.entry):
                            allowed = {name.rstrip('/') for name in value['contract']['entry_files']}
                            _remove_tree_synced(Path('/proc/self/fd') / str(parent) / 'entry', allowed)
                        if os.path.lexists(self_outer.forwarder):
                            _remove_forwarder(self_outer.forwarder_dir, forwarder_fd, value['forwarder'])
                        os.fsync(parent)
                        check()
                        if any(os.path.lexists(path) for path in
                               (self_outer.runtime, self_outer.entry, self_outer.forwarder)):
                            raise JointInstallError('配置物が残っています')
                        if (handle.read('operation.committed'), handle.read('operation.pending')) != raw:
                            raise JointInstallError('削除記録が変更されました')
                        handle.commit(raw[1], raw[0])

                self_outer = self
                access = Path('/proc/self/fd') / str(parent) / 'runtime'
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                installer.resume_uninstall(JournalAdapter())
            finally:
                if forwarder_fd is not None:
                    os.close(forwarder_fd)
                os.close(parent)

    def resume_completed(self):
        """Commit only an already complete, matching pair; never repair partial trees."""
        return self._run('resume')

    def cancel_unstarted(self):
        """Cancel a recorded intent only when neither target was created."""
        return self._run('cancel')

    def resume_stage(self):
        """Explicitly resume an intact stage after checking the entry bundle."""
        return self._run('resume_stage')

    def recover_linked_commit(self):
        """Recover the two-name first commit only after locked pair verification."""
        recover_joint_first_commit(self.parent, self.forwarder_dir, require_fixed_config=False)
