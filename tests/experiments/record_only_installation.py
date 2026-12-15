"""Isolated comparison prototype; never use for a real installation.

Only install/update, old-version cleanup and explicit recovery are modelled.
The fixed registry and existing lock are used; a complete recorded tree is
the sole source of the active version. This is not a production installer.
"""
import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil

import installation_launch as launch
import installation_paths as paths
import installation_registry as registry
from tests.experiments.isolated_installation import _sync_tree, _sync_directory, _remove_tree_synced


class PrototypeError(Exception):
    pass


def _decode(raw):
    value = launch._json(raw)
    if (not isinstance(value, dict) or set(value) != {'schema', 'version', 'files', 'retired', 'prune', 'destination'}
            or type(value['schema']) is not int or value['schema'] != 1
            or not isinstance(value['files'], dict) or not isinstance(value['retired'], dict)):
        raise PrototypeError('invalid operation record')
    launch._version(value['version'])
    for name, files in value['retired'].items():
        launch._version(name)
        if name == value['version'] or not isinstance(files, dict):
            raise PrototypeError('invalid retired version')
    if value['prune'] is not None:
        launch._version(value['prune'])
        if value['prune'] == value['version'] or value['prune'] in value['retired']:
            raise PrototypeError('invalid prune target')
    return value


def _tree(path):
    fd = paths.open_existing_directory(path)
    try:
        return launch._manifest(fd)
    finally:
        os.close(fd)


class RecordOnly:
    def __init__(self, destination):
        self.destination = Path(destination)
        if not self.destination.is_absolute() or '..' in self.destination.parts:
            raise PrototypeError('invalid destination')

    def _root(self):
        fd = paths.open_existing_directory(self.destination)
        paths.verify_directory_path(self.destination, fd)
        return fd

    def _check_root(self, root):
        paths.verify_directory_path(self.destination, root)
        if set(os.listdir(root)) != {'versions'}:
            raise PrototypeError('unexpected installation contents')
        return launch._directory(root, 'versions')

    def _check_bound(self, root, versions):
        paths.verify_directory_path(self.destination, root)
        if not launch._same(os.fstat(versions), os.stat('versions', dir_fd=root, follow_symlinks=False)):
            raise PrototypeError('versions directory replaced')

    def _check_version(self, versions, record):
        fd = launch._directory(versions, record['version'])
        try:
            if launch._manifest(fd) != record['files']:
                raise PrototypeError('version differs from record')
        finally:
            os.close(fd)

    def _records(self, handle):
        names = handle.names()
        committed = handle.read('operation.committed') if 'operation.committed' in names else None
        pending = handle.read('operation.pending') if 'operation.pending' in names else None
        for record in (committed, pending):
            if record is not None and _decode(record[0])['destination'] != str(self.destination):
                raise PrototypeError('record destination mismatch')
        return committed, pending

    def _check_all(self, versions, record):
        expected = {record['version'], *record['retired']}
        if set(os.listdir(versions)) != expected:
            raise PrototypeError('unexpected or missing version')
        self._check_version(versions, record)
        for name, files in record['retired'].items():
            self._check_version(versions, {'version': name, 'files': files})

    def _check_pending_prune(self, versions, old, record):
        target = record['prune']
        if (target is None or target not in old['retired']
                or record['version'] != old['version'] or record['files'] != old['files']
                or record['retired'] != {k: v for k, v in old['retired'].items() if k != target}):
            raise PrototypeError('prune record mismatch')
        self._check_version(versions, old)
        for name, files in record['retired'].items():
            self._check_version(versions, {'version': name, 'files': files})
        names = set(os.listdir(versions))
        if not {old['version'], *record['retired']} <= names <= {old['version'], *record['retired'], target}:
            raise PrototypeError('unexpected or missing version')
        if target in names:
            fd = launch._directory(versions, target)
            try:
                remaining = launch._manifest(fd)
                expected = old['retired'][target]
                if any(expected.get(name) != item for name, item in remaining.items()):
                    raise PrototypeError('unknown or changed residual')
            finally:
                os.close(fd)
        return target, names

    @contextmanager
    def runtime(self):
        """Hold the shared lock and pinned directories throughout a test run."""
        with registry.acquire(shared=True) as handle:
            committed, pending = self._records(handle)
            if committed is None:
                raise PrototypeError('incomplete operation')
            record = _decode(committed[0])
            pending_record = _decode(pending[0]) if pending is not None else None
            if pending_record is not None and pending_record['prune'] is None:
                raise PrototypeError('incomplete operation')
            root = self._root()
            try:
                versions = self._check_root(root)
                try:
                    if pending_record is None:
                        self._check_all(versions, record)
                    else:
                        self._check_pending_prune(versions, record, pending_record)
                    self._check_bound(root, versions)
                    if self._records(handle) != (committed, pending):
                        raise PrototypeError('record changed during verification')
                    handle.validate()
                    yield Path('/proc/self/fd') / str(versions) / record['version']
                finally:
                    os.close(versions)
            finally:
                os.close(root)

    def active(self):
        """Return a snapshot; callers executing code must use runtime()."""
        with self.runtime() as runtime:
            return runtime.name

    def install(self, source, version):
        launch._version(version)
        source = Path(source)
        files = _tree(source)
        with registry.acquire() as handle:
            root = self._root()
            try:
                versions = self._check_root(root)
                try:
                    committed, pending = self._records(handle)
                    if pending is not None:
                        raise PrototypeError('incomplete operation')
                    if committed is not None:
                        old = _decode(committed[0])
                        self._check_all(versions, old)
                        if old['version'] == version:
                            raise PrototypeError('version already active')
                        retired = {**old['retired'], old['version']: old['files']}
                    elif os.listdir(versions):
                        raise PrototypeError('unowned versions')
                    else:
                        retired = {}
                    record = {'schema': 1, 'version': version, 'files': files,
                              'retired': retired, 'prune': None, 'destination': str(self.destination)}
                    data = (json.dumps(record, sort_keys=True) + '\n').encode()
                    stage, final = version + '.staging', version
                    if stage in os.listdir(versions) or final in os.listdir(versions):
                        raise PrototypeError('version already exists')
                    handle.create('operation.pending', data)
                    pending = handle.read('operation.pending')
                    parent = Path('/proc/self/fd') / str(versions)
                    shutil.copytree(source, parent / stage, symlinks=True)
                    self._finish(handle, root, versions, committed, pending)
                finally:
                    os.close(versions)
            finally:
                os.close(root)

    def _finish(self, handle, root, versions, committed, pending):
        record = _decode(pending[0])
        if record['prune'] is not None:
            return self._finish_prune(handle, root, versions, committed, pending, record)
        version = record['version']
        stage, final = version + '.staging', version
        names = set(os.listdir(versions))
        if (stage in names) == (final in names):
            raise PrototypeError('candidate not unique')
        candidate = stage if stage in names else final
        allowed = {candidate}
        if committed is not None:
            old = _decode(committed[0])
            old_version = old['version']
            if old_version == version:
                raise PrototypeError('candidate already active')
            if record['retired'] != {**old['retired'], old_version: old['files']}:
                raise PrototypeError('retired inventories differ')
            allowed.update({old_version, *old['retired']})
        elif record['retired']:
            raise PrototypeError('unowned retired versions')
        if names != allowed:
            raise PrototypeError('unexpected version or residual')
        fd = launch._directory(versions, candidate)
        try:
            if launch._manifest(fd) != record['files']:
                raise PrototypeError('candidate differs from pending record')
        finally:
            os.close(fd)
        parent = Path('/proc/self/fd') / str(versions)
        _sync_tree(parent / candidate)
        if candidate == stage:
            os.rename(stage, final, src_dir_fd=versions, dst_dir_fd=versions)
        _sync_directory(parent)
        self._check_version(versions, record)
        if committed is not None:
            self._check_all_except_candidate(versions, _decode(committed[0]), final)
        self._check_bound(root, versions)
        if self._records(handle) != (committed, pending):
            raise PrototypeError('record changed during operation')
        # commit performs replacement and then fsync. An exception may occur
        # after replacement: never roll back or delete any version here.
        handle.commit(pending, committed)

    def _check_all_except_candidate(self, versions, old, candidate):
        expected = {old['version'], *old['retired'], candidate}
        if set(os.listdir(versions)) != expected:
            raise PrototypeError('unexpected version')
        self._check_version(versions, old)
        for name, files in old['retired'].items():
            self._check_version(versions, {'version': name, 'files': files})

    def prune(self, version):
        """Explicitly delete an independently recorded inactive test version."""
        launch._version(version)
        with registry.acquire() as handle:
            root = self._root()
            try:
                versions = self._check_root(root)
                try:
                    committed, pending = self._records(handle)
                    if committed is None or pending is not None:
                        raise PrototypeError('incomplete operation')
                    old = _decode(committed[0])
                    self._check_all(versions, old)
                    if version not in old['retired']:
                        raise PrototypeError('not a recorded retired version')
                    record = {**old, 'retired': {k: v for k, v in old['retired'].items() if k != version},
                              'prune': version}
                    data = (json.dumps(record, sort_keys=True) + '\n').encode()
                    # _records has re-synced the prior committed record before
                    # this deletion is authorized. Failure never deletes.
                    handle.create('operation.pending', data)
                    pending = handle.read('operation.pending')
                    self._finish_prune(handle, root, versions, committed, pending, record)
                finally:
                    os.close(versions)
            finally:
                os.close(root)

    def _finish_prune(self, handle, root, versions, committed, pending, record):
        if committed is None:
            raise PrototypeError('missing previous record')
        old = _decode(committed[0])
        target, names = self._check_pending_prune(versions, old, record)
        if target in names:
            expected = old['retired'][target]
            self._check_bound(root, versions)
            if self._records(handle) != (committed, pending):
                raise PrototypeError('record changed before cleanup')
            parent = Path('/proc/self/fd') / str(versions)
            _remove_tree_synced(parent / target, {name.rstrip('/') for name in expected})
        _sync_directory(Path('/proc/self/fd') / str(versions))
        self._check_all(versions, record)
        self._check_bound(root, versions)
        if self._records(handle) != (committed, pending):
            raise PrototypeError('record changed during cleanup')
        handle.commit(pending, committed)

    def resume(self):
        with registry.acquire() as handle:
            root = self._root()
            try:
                versions = self._check_root(root)
                try:
                    committed, pending = self._records(handle)
                    if pending is None:
                        raise PrototypeError('no pending operation; inspect committed state')
                    self._finish(handle, root, versions, committed, pending)
                finally:
                    os.close(versions)
            finally:
                os.close(root)
