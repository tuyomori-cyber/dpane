"""Experimental joint-record launch verification; not a release installer.

The caller must provide trusted installation paths. The shared lock remains
held while the returned runtime is in use.
"""
import ast
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat

import installation_contract
import installation_entry
import installation_launch
import installation_paths
import installation_registry


class JointInstallError(Exception):
    pass


def _forwarder_data(parent):
    target = str(parent / 'entry' / 'dpane-entry')
    return ('#!/usr/bin/python3 -I\nimport os, sys\n'
            f'os.execv({target!r}, [{target!r}, *sys.argv[1:]])\n').encode()


def _forwarder_record(parent):
    return {'mode': 0o700, 'sha256': hashlib.sha256(_forwarder_data(parent)).hexdigest()}


def _validate_forwarder(parent, expected):
    parent_fd = installation_paths.open_existing_directory(parent)
    try:
        info, digest, _ = installation_launch._file(parent_fd, 'dpane')
        if {'mode': stat.S_IMODE(info.st_mode), 'sha256': digest} != expected:
            raise JointInstallError('転送ファイルが記録と一致しません')
        installation_paths.verify_directory_path(parent, parent_fd)
    finally:
        os.close(parent_fd)


def _remove_forwarder(parent, parent_fd, expected):
    _validate_forwarder(parent, expected)
    info = os.stat('dpane', dir_fd=parent_fd, follow_symlinks=False)
    current, digest, _ = installation_launch._file(parent_fd, 'dpane')
    if (not installation_launch._same(info, current)
            or {'mode': stat.S_IMODE(current.st_mode), 'sha256': digest} != expected):
        raise JointInstallError('削除する転送ファイルが変更されました')
    os.unlink('dpane', dir_fd=parent_fd)
    os.fsync(parent_fd)


def _parse_record(data, parent, forwarder_dir=None):
    forwarder_dir = parent if forwarder_dir is None else forwarder_dir
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate key')
            value[key] = item
        return value
    try:
        record = json.loads(data, object_pairs_hook=unique)
        if (not isinstance(record, dict) or set(record) != {
                'schema', 'operation', 'parent', 'contract', 'runtime_files', 'retained', 'prune', 'uninstall', 'forwarder', 'forwarder_dir', 'config_directory'}
                or type(record['schema']) is not int or record['schema'] != 2
                or record['operation'] not in ('install', 'prune', 'uninstall')
                or record['parent'] != str(parent)
                or record['forwarder_dir'] != str(forwarder_dir)
                or not isinstance(record['runtime_files'], dict)
                or not isinstance(record['retained'], dict)):
            raise ValueError('invalid record')
        installation_contract.validate(record['contract'])
        config = record['config_directory']
        if config is not None and (not isinstance(config, str) or not config.startswith('/')
                                   or '\0' in config or any(part == '..' for part in config.split('/'))
                                   or Path(config).name in ('', '.', '..')):
            raise ValueError('invalid config directory')
        if record['forwarder'] != _forwarder_record(parent):
            raise ValueError('invalid forwarder')
        if ((record['operation'] != 'prune' and record['prune'] is not None)
                or (record['operation'] == 'prune' and
                    (not isinstance(record['prune'], dict)
                     or set(record['prune']) != {'schema', 'version', 'files'}
                     or type(record['prune']['schema']) is not int
                     or record['prune']['schema'] != 1
                     or not isinstance(record['prune']['files'], dict)))):
            raise ValueError('invalid prune record')
        if ((record['operation'] == 'uninstall' and not isinstance(record['uninstall'], dict))
                or (record['operation'] != 'uninstall' and record['uninstall'] is not None)):
            raise ValueError('invalid uninstall record')
        if record['prune'] is not None:
            installation_launch._version(record['prune']['version'])
        if record['contract']['version'] in record['retained']:
            raise ValueError('duplicate version')
    except (ValueError, TypeError) as error:
        raise JointInstallError('操作記録が不正です') from error
    return record


def _read_record(handle, name, parent, forwarder_dir=None):
    raw = handle.read(name)
    return _parse_record(raw[0], parent, forwarder_dir), raw


def _validate_pair(parent, record):
    version = record['contract']['version']
    _validate_forwarder(Path(record['forwarder_dir']), record['forwarder'])
    installation_entry.validate_recorded_entry(parent / 'entry', record['contract'])
    installation_launch.validate_install_candidate(parent / 'runtime', version, record['runtime_files'])
    _validate_config_binding(parent / 'runtime' / 'versions' / version, record['config_directory'])
    versions = parent / 'runtime' / 'versions'
    if set(os.listdir(versions)) != ({version} | set(record['retained'])):
        raise JointInstallError('配置に想定外または不足した版があります')
    fd = os.open(versions, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for name, expected in record['retained'].items():
            if installation_launch._validate_version(fd, name) != expected:
                raise JointInstallError('保持版が独立した記録と一致しません')
    finally:
        os.close(fd)


def _validate_config_binding(payload, expected):
    if expected is None:
        return
    directory = installation_paths.open_existing_directory(payload)
    try:
        _, _, data = installation_launch._file(directory, 'application_profile.py', limit=1024 * 1024)
        try:
            tree = ast.parse(data)
            assignments = [node for node in tree.body if isinstance(node, ast.Assign)
                           and any(isinstance(target, ast.Name) and target.id == 'CONFIG_DIR'
                                   for target in node.targets)]
            if len(assignments) != 1 or ast.literal_eval(assignments[0].value) != expected:
                raise ValueError('config mismatch')
        except (ValueError, SyntaxError, TypeError) as error:
            raise JointInstallError('本体の設定先が管理記録と一致しません') from error
    finally:
        os.close(directory)


def _validate_prune_records(parent, old, new):
    detail = new['prune']
    if new['operation'] != 'prune' or not isinstance(detail, dict):
        raise JointInstallError('旧版削除記録ではありません')
    version = detail['version']
    remaining = dict(old['retained'])
    if version not in remaining or remaining.pop(version) != detail['files']:
        raise JointInstallError('削除対象が記録と一致しません')
    if (new['contract'] != old['contract'] or new['runtime_files'] != old['runtime_files']
            or new['retained'] != remaining or new['forwarder'] != old['forwarder']
            or new['forwarder_dir'] != old['forwarder_dir']
            or new['config_directory'] != old['config_directory']):
        raise JointInstallError('削除後の記録が不正です')
    _validate_forwarder(Path(old['forwarder_dir']), old['forwarder'])
    installation_entry.validate_recorded_entry(parent / 'entry', old['contract'])
    runtime = parent / 'runtime'
    parent_fd = installation_paths.open_existing_directory(parent)
    try:
        root = installation_launch._directory(parent_fd, 'runtime')
    finally:
        os.close(parent_fd)
    try:
        root_info = os.fstat(root)
        marker = installation_launch._marker(root)
        if (set(os.listdir(root)) != {installation_launch.MARKER, 'versions', 'current'}
                or marker != {'schema': 1, 'kind': 'isolated-install'}
                or type(marker.get('schema')) is not int
                or os.readlink('current', dir_fd=root) != 'versions/' + old['contract']['version']):
            raise JointInstallError('稼働版の配置が不正です')
        versions = installation_launch._directory(root, 'versions')
        try:
            version_info = os.fstat(versions)
            active = old['contract']['version']
            names = set(os.listdir(versions))
            required = {active} | set(remaining)
            if not required <= names <= required | {version}:
                raise JointInstallError('保持版に不足または想定外の項目があります')
            for name, expected in {**remaining, active: old['runtime_files']}.items():
                if installation_launch._validate_version(versions, name) != expected:
                    raise JointInstallError('保持版が記録と一致しません')
            _validate_config_binding(runtime / 'versions' / active, old['config_directory'])
            if (set(os.listdir(versions)) != names
                    or not installation_launch._same(version_info, os.stat('versions', dir_fd=root, follow_symlinks=False))
                    or not installation_launch._same(root_info, os.stat(runtime, follow_symlinks=False))
                    or os.readlink('current', dir_fd=root) != 'versions/' + active):
                raise JointInstallError('検査中に配置が変更されました')
        finally:
            os.close(versions)
    finally:
        os.close(root)


@contextmanager
def verified_joint_runtime(parent, forwarder_dir=None, *, require_fixed_config=False):
    """Test-only runtime selection; keep the shared lock until caller exits."""
    parent = Path(parent)
    forwarder_dir = parent if forwarder_dir is None else Path(forwarder_dir)
    with installation_registry.acquire(shared=True) as handle:
        parent_fd = installation_paths.open_existing_directory(parent)
        try:
            names = handle.names()
            if names not in ({'operation.committed'}, {'operation.committed', 'operation.pending'}):
                raise JointInstallError('確定していない操作があります')
            record, initial = _read_record(handle, 'operation.committed', parent, forwarder_dir)
            if record['operation'] == 'uninstall':
                raise JointInstallError('インストールは削除されています')
            if require_fixed_config and record['config_directory'] is None:
                raise JointInstallError('設定先が固定されていません')
            pending = None
            if 'operation.pending' in names:
                next_record, pending = _read_record(handle, 'operation.pending', parent, forwarder_dir)
                _validate_prune_records(parent, record, next_record)
            else:
                _validate_pair(parent, record)
            installation_paths.verify_directory_path(parent, parent_fd)
            if handle.read('operation.committed') != initial:
                raise JointInstallError('操作記録が変更されました')
            if pending is not None and handle.read('operation.pending') != pending:
                raise JointInstallError('操作記録が変更されました')
            yield parent / 'runtime' / 'versions' / record['contract']['version']
        finally:
            os.close(parent_fd)


def _sync_tree(directory):
    """Synchronize a verified tree without following links."""
    root = installation_paths.open_existing_directory(directory)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        def sync(fd):
            names = sorted(os.listdir(fd))
            for name in names:
                initial = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(initial.st_mode):
                    child = os.open(name, flags, dir_fd=fd)
                    try:
                        if not installation_launch._same(initial, os.fstat(child)):
                            raise JointInstallError('同期対象が置換されました')
                        sync(child)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(initial.st_mode):
                    child = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                    dir_fd=fd)
                    try:
                        if not installation_launch._same(initial, os.fstat(child)):
                            raise JointInstallError('同期対象が置換されました')
                        os.fsync(child)
                    finally:
                        os.close(child)
                else:
                    raise JointInstallError('同期対象に不正な項目があります')
                if not installation_launch._same(initial, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                    raise JointInstallError('同期対象が置換されました')
            if names != sorted(os.listdir(fd)):
                raise JointInstallError('同期対象が変更されました')
            os.fsync(fd)
        sync(root)
        installation_paths.verify_directory_path(directory, root)
    finally:
        os.close(root)


def recover_joint_first_commit(parent, forwarder_dir, *, require_fixed_config=True):
    """Recover only a verified two-name initial commit under the exclusive lock.

    Paths must come from the trusted installation policy, not from a record.
    This is a candidate operation, not a complete installation recovery CLI.
    """
    parent, forwarder_dir = Path(parent), Path(forwarder_dir)
    parent_fd = installation_paths.open_existing_directory(parent)
    forwarder_fd = None
    try:
        forwarder_fd = installation_paths.open_existing_directory(forwarder_dir)
        def validate(data):
            installation_paths.verify_directory_path(parent, parent_fd)
            installation_paths.verify_directory_path(forwarder_dir, forwarder_fd)
            record = _parse_record(data, parent, forwarder_dir)
            if record['operation'] != 'install' or (require_fixed_config and record['config_directory'] is None):
                raise JointInstallError('初回配置の復旧記録が不正です')
            _validate_pair(parent, record)
            _sync_tree(parent / 'entry')
            _sync_tree(parent / 'runtime' / 'versions' / record['contract']['version'])
            versions = runtime = forwarder = None
            try:
                versions = installation_paths.open_existing_directory(parent / 'runtime' / 'versions')
                runtime = installation_paths.open_existing_directory(parent / 'runtime')
                forwarder = os.open('dpane', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                    dir_fd=forwarder_fd)
                os.fsync(forwarder)
                os.fsync(versions)
                os.fsync(runtime)
                os.fsync(parent_fd)
                os.fsync(forwarder_fd)
            finally:
                if forwarder is not None:
                    os.close(forwarder)
                if runtime is not None:
                    os.close(runtime)
                if versions is not None:
                    os.close(versions)
            _validate_pair(parent, record)
            installation_paths.verify_directory_path(parent, parent_fd)
            installation_paths.verify_directory_path(forwarder_dir, forwarder_fd)
        installation_registry.recover_first_commit(validate=validate)
    finally:
        if forwarder_fd is not None:
            os.close(forwarder_fd)
        os.close(parent_fd)


