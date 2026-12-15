"""Bind the isolated installer to a fixed, locked registry for integration tests.

This remains a test-only coordinator. Production needs a protected payload
layout, path traversal checks, and non-optional integration at every entry.
"""
import json
import os
from pathlib import Path

import installation_registry as registry
import installation_paths
import installation_launch
from tests.experiments.isolated_installation import IsolatedInstaller


class BoundJournalError(Exception):
    pass


class BoundJournal:
    def __init__(self, handle, destination, *, access_destination=None, parent_check=None):
        self.handle = handle
        self.destination = str(Path(destination).absolute())
        self.access_destination = Path(access_destination) if access_destination is not None else Path(self.destination)
        self.parent_check = parent_check or (lambda: None)
        self.started = self.previous = None

    def _read(self, name):
        self.parent_check()
        raw = self.handle.read(name)
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate key')
                result[key] = value
            return result
        try:
            value = json.loads(raw[0], object_pairs_hook=unique)
            if (not isinstance(value, dict)
                    or set(value) != {'schema', 'operation', 'version', 'destination', 'details'}
                    or type(value['schema']) is not int or value['schema'] != 1
                    or value['destination'] != self.destination
                    or value['operation'] not in ('install', 'uninstall', 'prune')
                    or (value['operation'] in ('install', 'prune') and not isinstance(value['version'], str))
                    or (value['operation'] == 'uninstall' and value['version'] is not None)
                    or (value['operation'] == 'prune' and not isinstance(value['details'], dict))
                    or (value['operation'] == 'install' and not isinstance(value['details'], dict))
                    or (value['operation'] == 'uninstall' and not isinstance(value['details'], dict))):
                raise ValueError('invalid record')
        except (ValueError, TypeError) as error:
            raise BoundJournalError('操作記録が不正です') from error
        return value, raw[1]

    def _raw(self, value):
        # Re-read to retain the exact bytes rather than reserializing records.
        name, expected = value
        raw = self.handle.read(name)
        if self._read(name) != expected:
            raise BoundJournalError('操作記録が変更されました')
        return raw

    def ensure_idle(self):
        if 'operation.pending' in self.handle.names():
            raise BoundJournalError('未完了の操作記録があります')
        if 'operation.committed' in self.handle.names():
            self._read('operation.committed')

    def launch_records(self):
        names = self.handle.names()
        committed = self._read('operation.committed')[0]
        pending = self._read('operation.pending')[0] if 'operation.pending' in names else None
        if pending is not None and pending['operation'] != 'prune':
            raise BoundJournalError('未完了の操作記録があります')
        return committed, pending

    def recovery_records(self):
        return self._read('operation.committed'), self._read('operation.pending')

    def first_record(self):
        if self.handle.names() != {'operation.pending'}:
            raise BoundJournalError('初回操作の記録を特定できません')
        return self._read('operation.pending')

    def begin(self, operation, version, details=None):
        self.parent_check()
        self.ensure_idle()
        names = self.handle.names()
        self.previous = self._read('operation.committed') if 'operation.committed' in names else None
        destination = self.access_destination
        if self.previous is not None and self.previous[0]['operation'] == 'install':
            IsolatedInstaller(destination, destination).validate_for_launch(self)
        elif destination.exists() or destination.is_symlink():
            raise BoundJournalError('配置先に対応する完了記録がありません')
        value = {'schema': 1, 'operation': operation, 'version': version,
                 'destination': self.destination, 'details': details}
        self.handle.create('operation.pending', (json.dumps(value, sort_keys=True) + '\n').encode())
        self.started = self._read('operation.pending')

    def finish(self):
        self.parent_check()
        if self.started is None or self._read('operation.pending') != self.started:
            raise BoundJournalError('未完了記録が変更されました')
        current = self._read('operation.committed') if 'operation.committed' in self.handle.names() else None
        if current != self.previous:
            raise BoundJournalError('完了記録が変更されました')
        if self.started[0]['operation'] == 'install':
            installation_launch.validate_install_candidate(
                self.access_destination, self.started[0]['version'], self.started[0]['details'])
            self.parent_check()
        elif self.started[0]['operation'] == 'prune':
            if self.previous is None or self.previous[0]['operation'] != 'install':
                raise BoundJournalError('稼働版の完了記録がありません')
            installation_launch.validate_install_candidate(
                self.access_destination, self.previous[0]['version'], self.previous[0]['details'])
            self.parent_check()
        pending = self._raw(('operation.pending', self.started))
        if self.started[0]['operation'] == 'prune':
            self.handle.remove('operation.pending', pending)
        else:
            previous = self._raw(('operation.committed', current)) if current else None
            self.handle.commit(pending, previous)
        self.started = self.previous = None

    def cancel_pending(self, committed, pending):
        if self.recovery_records() != (committed, pending):
            raise BoundJournalError('復旧中に操作記録が変更されました')
        if committed[0]['operation'] == 'install':
            installation_launch.validate_install_candidate(
                self.access_destination, committed[0]['version'], committed[0]['details'])
            self.parent_check()
        self.handle.remove('operation.pending', self._raw(('operation.pending', pending)))

    def finish_recovered(self, committed, pending):
        if self.recovery_records() != (committed, pending):
            raise BoundJournalError('復旧中に操作記録が変更されました')
        if pending[0]['operation'] == 'install':
            installation_launch.validate_install_candidate(
                self.access_destination, pending[0]['version'], pending[0]['details'])
            self.parent_check()
        self.handle.commit(self._raw(('operation.pending', pending)),
                           self._raw(('operation.committed', committed)))

    def finish_recovered_first(self, pending):
        if self.first_record() != pending:
            raise BoundJournalError('初回操作の記録が変更されました')
        if pending[0]['operation'] == 'install':
            installation_launch.validate_install_candidate(
                self.access_destination, pending[0]['version'], pending[0]['details'])
            self.parent_check()
        self.handle.commit(self._raw(('operation.pending', pending)))


class BoundInstallation:
    """Every operation keeps the registry lock and its journal callbacks."""
    def __init__(self, source, destination, *, preflight=None):
        raw = os.fspath(destination)
        if (not isinstance(raw, str) or not raw.startswith('/') or '\0' in raw
                or any(part == '..' for part in raw.split('/'))):
            raise installation_paths.InstallationPathError('絶対配置先パスが必要です')
        self.source, self.destination = Path(source), Path(raw)
        self.preflight = preflight
        if self.destination.name in ('', '.', '..'):
            raise installation_paths.InstallationPathError('配置先名が不正です')

    def _execute(self, method, *args, **kwargs):
        with registry.acquire() as handle:
            parent = installation_paths.open_existing_directory(self.destination.parent)
            try:
                access = Path('/proc/self/fd') / str(parent) / self.destination.name
                def check_parent():
                    installation_paths.verify_directory_path(self.destination.parent, parent)
                check_parent()
                if self.preflight is not None:
                    self.preflight(handle, method, args)
                    handle.validate()
                    check_parent()
                journal = BoundJournal(handle, self.destination, access_destination=access,
                                       parent_check=check_parent)
                installer = IsolatedInstaller(self.source, access, borrowed_lock=handle.lock_fd)
                if method in ('install', 'uninstall', 'prune'):
                    result = getattr(installer, method)(*args, before_mutation=journal.begin,
                                                        after_mutation=journal.finish, **kwargs)
                else:
                    result = getattr(installer, method)(journal)
                check_parent()
                return result
            finally:
                os.close(parent)

    def install(self, version, **kwargs):
        # Reject a source whose directories the independent launcher would
        # refuse before starting a transaction or changing the installation.
        source_fd = installation_paths.open_existing_directory(self.source)
        try:
            installation_launch._manifest(source_fd)
        finally:
            os.close(source_fd)
        return self._execute('install', version, **kwargs)

    def uninstall(self):
        return self._execute('uninstall')

    def prune(self, version):
        return self._execute('prune', version)

    def resume_update(self):
        return self._execute('resume_update')

    def resume_first_install(self):
        return self._execute('resume_first_install')

    def resume_prune(self):
        return self._execute('resume_prune')

    def resume_uninstall(self):
        return self._execute('resume_uninstall')
