"""Formal initial installation into the fixed per-user release locations.

This module deliberately implements only the first, ownership-establishing
operation.  It never adopts an existing target, even if its contents match a
candidate.  Update, removal, and interrupted-operation recovery remain
separate explicit operations until their corresponding state transitions are
implemented and tested.
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat

import installation_contract
import installation_entry
import installation_foundation
import installation_launch
import installation_operation
import installation_paths
import installation_registry
import installation_settings


class InstallationError(Exception):
    pass


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


def _same(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _copy_tree(source, parent_fd, target):
    """Copy a verified ordinary-file tree under a pinned target parent."""
    source_fd = installation_paths.open_existing_directory(source)
    target_fd = None
    try:
        os.mkdir(target, 0o700, dir_fd=parent_fd)
        target_fd = os.open(target, _DIR_FLAGS, dir_fd=parent_fd)
        def copy_children(src, dst):
            names = sorted(os.listdir(src))
            for name in names:
                info = os.stat(name, dir_fd=src, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    os.mkdir(name, 0o700, dir_fd=dst)
                    child_src = os.open(name, _DIR_FLAGS, dir_fd=src)
                    child_dst = os.open(name, _DIR_FLAGS, dir_fd=dst)
                    try:
                        if not _same(info, os.fstat(child_src)):
                            raise InstallationError('配布元ディレクトリが置換されました')
                        copy_children(child_src, child_dst)
                        os.fsync(child_dst)
                    finally:
                        os.close(child_dst)
                        os.close(child_src)
                elif stat.S_ISREG(info.st_mode):
                    source_file = os.open(name, _FILE_FLAGS, dir_fd=src)
                    target_file = None
                    try:
                        source_info = os.fstat(source_file)
                        if not _same(info, source_info):
                            raise InstallationError('配布元ファイルが置換されました')
                        mode = stat.S_IMODE(source_info.st_mode)
                        target_file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                              | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dst)
                        os.fchmod(target_file, mode)
                        while True:
                            data = os.read(source_file, 65536)
                            if not data:
                                break
                            os.write(target_file, data)
                        os.fsync(target_file)
                        if not _same(source_info, os.fstat(source_file)):
                            raise InstallationError('読込み中に配布元ファイルが変更されました')
                    finally:
                        if target_file is not None:
                            os.close(target_file)
                        os.close(source_file)
                else:
                    raise InstallationError('配布元に通常ファイル以外が含まれます')
            if names != sorted(os.listdir(src)):
                raise InstallationError('読込み中に配布元一覧が変更されました')
        copy_children(source_fd, target_fd)
        os.fsync(target_fd)
        os.fsync(parent_fd)
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(source_fd)


def _forwarder(parent):
    target = str(parent / 'entry' / 'dpane-entry')
    return ('#!/usr/bin/python3 -I\nimport os, sys\n'
            f'os.execv({target!r}, [{target!r}, *sys.argv[1:]])\n').encode()


def _forwarder_record(parent):
    return {'name': 'dpane', 'mode': 0o700,
            'sha256': hashlib.sha256(_forwarder(parent)).hexdigest()}


def _write_new(parent_fd, name, data, mode):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 mode, dir_fd=parent_fd)
    try:
        os.fchmod(fd, mode)
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(parent_fd)


class FormalInstaller:
    """Install a supplied release candidate once at policy-derived locations."""
    def __init__(self, payload_source, entry_source):
        self.payload_source = Path(payload_source)
        self.entry_source = Path(entry_source)

    def install(self, version):
        layout = installation_paths.release_layout()
        config_directory = str(installation_paths.initial_config_directory())
        try:
            installation_launch._version(version)
            # These are shared parents only; they do not grant authority over
            # the three managed names created below.
            installation_paths.prepare_shared_directories(layout.home, ('.local', 'state'))
            parent_fd, forwarder_fd = installation_paths.prepare_release_parents()
        except (OSError, installation_paths.InstallationPathError, installation_launch.LaunchError) as error:
            raise InstallationError(f'配置先を準備できません: {error}') from error
        try:
            # The registry intentionally never creates or adopts its
            # foundation.  Initial creation is a separate, fully checked
            # operation; any non-absent state is left for diagnosis.
            if installation_foundation.inspect() == {'status': 'absent'}:
                lock_fd = installation_foundation.initialize()
                os.close(lock_fd)
            with installation_registry.initialize() as handle:
                self._install_locked(handle, layout, parent_fd, forwarder_fd, version, config_directory)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_foundation.FoundationError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'初回配置を停止しました: {error}') from error
        finally:
            os.close(forwarder_fd)
            os.close(parent_fd)

    def update(self, version):
        """Stage and publish one new runtime while retaining the fixed entry."""
        layout = installation_paths.release_layout()
        try:
            installation_launch._version(version)
            with installation_registry.acquire() as handle:
                parent_fd = installation_paths.open_existing_directory(layout.parent)
                forwarder_fd = installation_paths.open_existing_directory(layout.forwarder_dir)
                try:
                    self._update_locked(handle, layout, parent_fd, forwarder_fd, version)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'更新を停止しました: {error}') from error

    def prune(self, version):
        """Delete one recorded retained version; no unrecorded object is removed."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire() as handle:
                parent_fd = installation_paths.open_existing_directory(layout.parent)
                forwarder_fd = installation_paths.open_existing_directory(layout.forwarder_dir)
                try:
                    self._prune_locked(handle, layout, parent_fd, forwarder_fd, version)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'旧版削除を停止しました: {error}') from error

    def resume_unstarted_prune(self):
        """Resume only a prune whose recorded target is still wholly present."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire() as handle:
                if handle.names() != {'operation.committed', 'operation.pending'} or handle.mime_names():
                    raise InstallationError('旧版削除再開の対象ではありません')
                committed = handle.read('operation.committed')
                pending = handle.read('operation.pending')
                old = installation_operation.parse(committed[0], parent=layout.parent,
                                                   forwarder_dir=layout.forwarder_dir)
                value = installation_operation.parse(pending[0], parent=layout.parent,
                                                     forwarder_dir=layout.forwarder_dir)
                if (value['operation'] != 'prune' or value['previous'] != {
                        'sha256': installation_operation.previous_digest(committed[0])}
                        or value['contract'] != old['contract']
                        or value['runtime_files'] != old['runtime_files']):
                    raise InstallationError('旧版削除記録の前後関係が不正です')
                target = value['prune']['version']
                files = value['prune']['files']
                retained = dict(old['retained'])
                retained.pop(target, None)
                expected = dict(old, operation='prune', retained=retained,
                                prune={'version': target, 'files': files}, uninstall=None,
                                previous={'sha256': installation_operation.previous_digest(committed[0])})
                if old['retained'].get(target) != files or value != expected:
                    raise InstallationError('旧版削除対象が確定記録と一致しません')
                parent_fd = installation_paths.open_existing_directory(layout.parent)
                forwarder_fd = installation_paths.open_existing_directory(layout.forwarder_dir)
                try:
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
                    installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                                   old['contract']['version'], old['runtime_files'])
                    self._validate_retained(layout, old)
                    self._validate_forwarder(forwarder_fd, old['forwarder'])
                    runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
                    try:
                        versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
                        try:
                            self._remove_version(versions_fd, target, files,
                                                 lambda: self._check_prune_parents(layout, parent_fd, runtime_fd, versions_fd))
                        finally:
                            os.close(versions_fd)
                        os.fsync(runtime_fd)
                        os.fsync(parent_fd)
                    finally:
                        os.close(runtime_fd)
                    installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                                   value['contract']['version'], value['runtime_files'])
                    self._validate_retained(layout, value)
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', value['contract'])
                    self._validate_forwarder(forwarder_fd, value['forwarder'])
                    installation_paths.verify_directory_path(layout.parent, parent_fd)
                    installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
                    if handle.read('operation.committed') != committed or handle.read('operation.pending') != pending:
                        raise InstallationError('操作記録が変更されました')
                    handle.commit_staged(pending, committed)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_operation.OperationRecordError) as error:
            raise InstallationError(f'旧版削除再開を停止しました: {error}') from error

    def cancel_unstarted_update(self):
        """Explicitly remove only a pending update which changed no runtime."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire() as handle:
                committed, pending, old, value = self._pending_update(handle, layout)
                runtime = layout.parent / 'runtime'
                candidate = value['contract']['version']
                if ((runtime / 'versions' / candidate).exists()
                        or (runtime / 'versions' / (candidate + '.staging')).exists()
                        or os.readlink(runtime / 'current') != 'versions/' + old['contract']['version']):
                    raise InstallationError('実体変更済みの更新は取消できません')
                handle.remove('operation.pending', pending)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_operation.OperationRecordError) as error:
            raise InstallationError(f'更新取消を停止しました: {error}') from error

    def finalize_committed_cleanup(self):
        """Explicitly remove only the duplicate pending record after commit.

        This is intentionally not folded into update, prune, launch, or
        diagnosis.  A failed cleanup must remain visible and must never make a
        later operation guess whether publication happened.
        """
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire() as handle:
                if handle.names() != {installation_registry.PENDING, installation_registry.COMMITTED}:
                    raise InstallationError('確定後の後処理対象ではありません')
                committed = handle.read(installation_registry.COMMITTED)
                pending = handle.read(installation_registry.PENDING)
                if pending[0] != committed[0]:
                    raise InstallationError('未完了記録と確定記録の来歴を確認できません')
                record = installation_operation.parse(committed[0], parent=layout.parent,
                                                      forwarder_dir=layout.forwarder_dir)
                parent_fd = installation_paths.open_existing_directory(layout.parent)
                forwarder_fd = installation_paths.open_existing_directory(layout.forwarder_dir)
                try:
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
                    installation_launch.validate_install_candidate(
                        layout.parent / 'runtime', record['contract']['version'], record['runtime_files'])
                    self._validate_retained(layout, record)
                    self._validate_forwarder(forwarder_fd, record['forwarder'])
                    installation_paths.verify_directory_path(layout.parent, parent_fd)
                    installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
                    if (handle.read(installation_registry.COMMITTED) != committed
                            or handle.read(installation_registry.PENDING) != pending):
                        raise InstallationError('後処理中に操作記録が変更されました')
                    handle.finalize_committed_cleanup()
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, installation_registry.RegistryError, installation_paths.InstallationPathError,
                installation_launch.LaunchError, installation_entry.EntryError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'確定後の後処理を停止しました: {error}') from error

    def resume_published_update(self):
        """Explicitly commit a fully published update left before record commit."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire() as handle:
                committed, pending, old, value = self._pending_update(handle, layout)
                parent_fd = installation_paths.open_existing_directory(layout.parent)
                forwarder_fd = installation_paths.open_existing_directory(layout.forwarder_dir)
                try:
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', value['contract'])
                    self._validate_forwarder(forwarder_fd, value['forwarder'])
                    installation_launch.validate_install_candidate(
                        layout.parent / 'runtime', value['contract']['version'], value['runtime_files'])
                    installation_paths.verify_directory_path(layout.parent, parent_fd)
                    if handle.read('operation.committed') != committed or handle.read('operation.pending') != pending:
                        raise InstallationError('操作記録が変更されました')
                    handle.commit_staged(pending, committed)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_operation.OperationRecordError) as error:
            raise InstallationError(f'更新再開を停止しました: {error}') from error

    def _pending_update(self, handle, layout):
        if handle.names() != {'operation.committed', 'operation.pending'}:
            raise InstallationError('更新再開または取消の対象ではありません')
        committed = handle.read('operation.committed')
        pending = handle.read('operation.pending')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        value = installation_operation.parse(pending[0], parent=layout.parent,
                                             forwarder_dir=layout.forwarder_dir)
        if (value['operation'] != 'update' or value['previous'] != {
                'sha256': installation_operation.previous_digest(committed[0])}):
            raise InstallationError('更新操作記録の前後関係が不正です')
        return committed, pending, old, value

    def _check_prune_parents(self, layout, parent_fd, runtime_fd, versions_fd):
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        for parent, name, child in ((parent_fd, 'runtime', runtime_fd),
                                    (runtime_fd, 'versions', versions_fd)):
            if not _same(os.fstat(child), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise InstallationError('旧版削除の親が置換されました')

    def _remove_version(self, versions_fd, version, files, check_parents=lambda: None):
        fd = os.open(version, _DIR_FLAGS, dir_fd=versions_fd)
        try:
            root_info = os.fstat(fd)
            identities = {}
            def snapshot(directory, prefix=''):
                for name in sorted(os.listdir(directory)):
                    path = prefix + name
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        child = installation_launch._directory(directory, name)
                        try:
                            if not _same(info, os.fstat(child)):
                                raise InstallationError('旧版の項目が置換されました')
                            identities[path + '/'] = os.fstat(child)
                            snapshot(child, path + '/')
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode):
                        identities[path] = info
                    else:
                        raise InstallationError('旧版に不正な項目があります')
            snapshot(fd)
            marker = installation_launch._marker(fd)
            actual = installation_launch._manifest(fd)
            actual.pop(installation_launch.MARKER, None)
            if (marker != {'schema': 1, 'version': version, 'files': files} or actual != files
                    or set(identities) != set(files) | {installation_launch.MARKER}):
                raise InstallationError('旧版の内容が記録と一致しません')
            def check_directory(parent, name, child, expected):
                current = os.fstat(child)
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (not _same(current, named) or not _same(current, expected)
                        or (current.st_mode, current.st_uid) != (expected.st_mode, expected.st_uid)):
                    raise InstallationError('旧版ディレクトリが変更されました')
            def remove(directory, prefix='', chain=()):
                names = sorted(key[len(prefix):].rstrip('/') for key in identities
                               if key.startswith(prefix) and key != prefix
                               and '/' not in key[len(prefix):].rstrip('/'))
                for name in names:
                    check_parents()
                    check_directory(versions_fd, version, fd, root_info)
                    for parent, part, child, expected in chain:
                        check_directory(parent, part, child, expected)
                    key = prefix + name
                    if key + '/' in identities:
                        expected = identities[key + '/']
                        child = installation_launch._directory(directory, name)
                        try:
                            check_directory(directory, name, child, expected)
                            remove(child, key + '/', chain + ((directory, name, child, expected),))
                            check_parents()
                            check_directory(versions_fd, version, fd, root_info)
                            for parent, part, ancestor, ancestor_expected in chain:
                                check_directory(parent, part, ancestor, ancestor_expected)
                            check_directory(directory, name, child, expected)
                            if os.listdir(child):
                                raise InstallationError('旧版に未知の項目があります')
                            os.rmdir(name, dir_fd=directory)
                        finally:
                            os.close(child)
                    else:
                        info, digest, data = installation_launch._file(
                            directory, name, limit=1024 * 1024 if key == installation_launch.MARKER else None)
                        expected = identities[key]
                        if (not _same(info, expected) or
                                (info.st_mode, info.st_uid, info.st_size, info.st_mtime_ns, info.st_ctime_ns) !=
                                (expected.st_mode, expected.st_uid, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)):
                            raise InstallationError('旧版ファイルが変更されました')
                        if key == installation_launch.MARKER:
                            if stat.S_IMODE(info.st_mode) != 0o600 or installation_launch._json(data) != marker:
                                raise InstallationError('旧版マーカーが変更されました')
                        elif {'type': 'file', 'mode': stat.S_IMODE(info.st_mode), 'sha256': digest} != files[key]:
                            raise InstallationError('旧版ファイルが記録と一致しません')
                        os.unlink(name, dir_fd=directory)
                    os.fsync(directory)
            remove(fd)
            check_parents()
            check_directory(versions_fd, version, fd, root_info)
            if os.listdir(fd):
                raise InstallationError('旧版に未知の項目があります')
            os.rmdir(version, dir_fd=versions_fd)
            os.fsync(versions_fd)
        finally:
            os.close(fd)

    def _prune_locked(self, handle, layout, parent_fd, forwarder_fd, version):
        if handle.names() != {'operation.committed'} or handle.mime_names():
            raise InstallationError('未完了または不明な操作記録があります')
        committed = handle.read('operation.committed')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        if version not in old['retained'] or version == old['contract']['version']:
            raise InstallationError('削除対象の保持版がありません')
        installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
        installation_launch.validate_install_candidate(layout.parent / 'runtime', old['contract']['version'],
                                                       old['runtime_files'])
        self._validate_retained(layout, old)
        self._validate_forwarder(forwarder_fd, old['forwarder'])
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
        files = old['retained'][version]
        retained = dict(old['retained'])
        del retained[version]
        value = dict(old, operation='prune', retained=retained,
                     prune={'version': version, 'files': files}, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        handle.create('operation.pending', pending)
        runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
        try:
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                self._remove_version(versions_fd, version, files,
                                     lambda: self._check_prune_parents(layout, parent_fd, runtime_fd, versions_fd))
            finally:
                os.close(versions_fd)
            os.fsync(runtime_fd)
            os.fsync(parent_fd)
        finally:
            os.close(runtime_fd)
        installation_launch.validate_install_candidate(layout.parent / 'runtime', old['contract']['version'],
                                                       old['runtime_files'])
        self._validate_retained(layout, value)
        installation_entry.validate_recorded_entry(layout.parent / 'entry', value['contract'])
        self._validate_forwarder(forwarder_fd, value['forwarder'])
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
        if handle.read('operation.committed') != committed or handle.read('operation.pending')[0] != pending:
            raise InstallationError('操作記録が変更されました')
        handle.commit_staged(handle.read('operation.pending'), committed)

    def _validate_forwarder(self, parent_fd, record):
        info, digest, _ = installation_launch._file(parent_fd, 'dpane')
        actual = {'name': 'dpane', 'mode': stat.S_IMODE(info.st_mode), 'sha256': digest}
        if actual != record:
            raise InstallationError('転送ファイルが確定記録と一致しません')

    def _validate_retained(self, layout, record):
        """Reject a missing, changed, or unrecorded non-current version."""
        runtime_fd = os.open(layout.parent / 'runtime', _DIR_FLAGS)
        try:
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                expected = {record['contract']['version'], *record['retained']}
                names = set(os.listdir(versions_fd))
                if names != expected:
                    raise InstallationError('保持版一覧が確定記録と一致しません')
                for name, files in record['retained'].items():
                    if installation_launch._validate_version(versions_fd, name) != files:
                        raise InstallationError('保持版の内容が確定記録と一致しません')
            finally:
                os.close(versions_fd)
        finally:
            os.close(runtime_fd)

    def _update_locked(self, handle, layout, parent_fd, forwarder_fd, version):
        if handle.names() != {'operation.committed'} or handle.mime_names():
            raise InstallationError('未完了または不明な操作記録があります')
        committed = handle.read('operation.committed')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        if old['operation'] == 'uninstall':
            raise InstallationError('削除済みの配置は更新できません')
        installation_settings.validate_existing(old['config_directory'])
        installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
        installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                       old['contract']['version'], old['runtime_files'])
        self._validate_retained(layout, old)
        self._validate_forwarder(forwarder_fd, old['forwarder'])
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
        payload_fd = installation_paths.open_existing_directory(self.payload_source)
        try:
            runtime_files = installation_launch._manifest(payload_fd)
        finally:
            os.close(payload_fd)
        candidate = dict(old['contract'], version=version)
        installation_contract.validate_update(old['contract'], candidate)
        retained = dict(old['retained'])
        retained[old['contract']['version']] = old['runtime_files']
        if version in retained:
            raise InstallationError('既存または保持中の版には更新できません')
        value = dict(old, operation='update', contract=candidate, runtime_files=runtime_files,
                     retained=retained, prune=None, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        handle.create('operation.pending', pending)
        runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
        try:
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                stage = version + '.staging'
                if version in os.listdir(versions_fd) or stage in os.listdir(versions_fd):
                    raise InstallationError('新版の配置先を採用できません')
                _copy_tree(self.payload_source, versions_fd, stage)
                stage_fd = os.open(stage, _DIR_FLAGS, dir_fd=versions_fd)
                try:
                    marker = json.dumps({'schema': 1, 'version': version, 'files': runtime_files},
                                        sort_keys=True).encode()
                    _write_new(stage_fd, installation_launch.MARKER, marker, 0o600)
                finally:
                    os.close(stage_fd)
                os.rename(stage, version, src_dir_fd=versions_fd, dst_dir_fd=versions_fd)
                os.fsync(versions_fd)
                os.symlink('versions/' + version, 'current.next', dir_fd=runtime_fd)
                os.fsync(runtime_fd)
                os.replace('current.next', 'current', src_dir_fd=runtime_fd, dst_dir_fd=runtime_fd)
                os.fsync(runtime_fd)
                os.fsync(parent_fd)
            finally:
                os.close(versions_fd)
        finally:
            os.close(runtime_fd)
        installation_launch.validate_install_candidate(layout.parent / 'runtime', version, runtime_files)
        installation_entry.validate_recorded_entry(layout.parent / 'entry', candidate)
        self._validate_forwarder(forwarder_fd, value['forwarder'])
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        if (handle.read('operation.committed') != committed
                or handle.read('operation.pending')[0] != pending):
            raise InstallationError('操作記録が変更されました')
        handle.commit_staged(handle.read('operation.pending'), committed)

    def _install_locked(self, handle, layout, parent_fd, forwarder_fd, version, config_directory):
        if handle.names() or handle.mime_names():
            raise InstallationError('既存の操作記録を採用できません')
        managed = ('entry', 'runtime')
        if any(name in os.listdir(parent_fd) for name in managed) or 'dpane' in os.listdir(forwarder_fd):
            raise InstallationError('既存の配置物を採用できません')
        entry_fd = installation_paths.open_existing_directory(self.entry_source)
        payload_fd = installation_paths.open_existing_directory(self.payload_source)
        try:
            entry_files = installation_launch._manifest(entry_fd)
            runtime_files = installation_launch._manifest(payload_fd)
        finally:
            os.close(payload_fd)
            os.close(entry_fd)
        contract = {'schema': 1, 'entry_format': 1, 'record_format': 1, 'payload_abi': 1,
                    'version': version, 'entry_files': entry_files}
        installation_contract.validate(contract)
        record = {'format': installation_operation.FORMAT, 'schema': installation_operation.SCHEMA,
                  'operation': 'install', 'parent': str(layout.parent),
                  'forwarder_dir': str(layout.forwarder_dir), 'contract': contract,
                  'runtime_files': runtime_files, 'retained': {},
                  'forwarder': _forwarder_record(layout.parent),
                  'config_directory': config_directory, 'mime_recovery': None,
                  'prune': None, 'uninstall': None, 'previous': None}
        installation_operation.validate(record, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode()
        handle.create('operation.pending', pending)
        # All creations are exclusive.  Any failure leaves pending plus the
        # actual residue for a later explicit recovery operation.
        _copy_tree(self.entry_source, parent_fd, 'entry')
        _write_new(forwarder_fd, 'dpane', _forwarder(layout.parent), 0o700)
        os.mkdir('runtime', 0o700, dir_fd=parent_fd)
        runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
        try:
            marker = json.dumps({'schema': 1, 'kind': 'isolated-install'}, sort_keys=True).encode()
            _write_new(runtime_fd, installation_launch.MARKER, marker, 0o600)
            os.mkdir('versions', 0o700, dir_fd=runtime_fd)
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                _copy_tree(self.payload_source, versions_fd, version)
                version_fd = os.open(version, _DIR_FLAGS, dir_fd=versions_fd)
                try:
                    version_marker = json.dumps({'schema': 1, 'version': version,
                                                 'files': runtime_files},
                                                sort_keys=True).encode()
                    _write_new(version_fd, installation_launch.MARKER, version_marker, 0o600)
                finally:
                    os.close(version_fd)
                os.symlink('versions/' + version, 'current', dir_fd=runtime_fd)
                os.fsync(versions_fd)
            finally:
                os.close(versions_fd)
            os.fsync(runtime_fd)
            os.fsync(parent_fd)
        finally:
            os.close(runtime_fd)
        installation_entry.validate_recorded_entry(layout.parent / 'entry', contract)
        installation_launch.validate_install_candidate(layout.parent / 'runtime', version, runtime_files)
        installation_paths.verify_directory_path(layout.parent, parent_fd)
        installation_paths.verify_directory_path(layout.forwarder_dir, forwarder_fd)
        if handle.read('operation.pending')[0] != pending:
            raise InstallationError('操作前記録が変更されました')
        handle.commit_staged(handle.read('operation.pending'))
