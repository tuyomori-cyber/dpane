"""Formal installation and maintenance in fixed per-user release locations.

Existing targets are never adopted merely because their contents match a
candidate. Updates, pruning and interrupted-operation recovery remain explicit
operations with separately verified records and targets.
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
_CANDIDATE_REQUIREMENTS = 'candidate-requirements.json'


def _read_candidate_requirements(payload_source, version):
    """Read candidate-owned requirements without following links or guessing.

    This is a preliminary snapshot. Callers must bind it to the inspected
    payload and repeat the check at the mutation boundary.
    """
    directory = installation_paths.open_source_directory(payload_source)
    try:
        info, _, data = installation_launch._file(directory, _CANDIDATE_REQUIREMENTS,
                                                  limit=16384)
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise InstallationError('配布候補の要求情報の権限が不正です')
        value = installation_launch._json(data)
        installation_contract.validate_candidate_requirements(value, version)
        return data
    finally:
        os.close(directory)


def _candidate_snapshot(payload_source, entry_source, version):
    def read_requirements():
        try:
            return _read_candidate_requirements(payload_source, version)
        except (OSError, installation_paths.InstallationPathError) as error:
            raise InstallationError(
                f'配布候補の要求情報を確認できません ({payload_source / _CANDIDATE_REQUIREMENTS}): {error}') from error

    requirements = read_requirements()
    manifests = []
    for path in (payload_source, entry_source):
        try:
            directory = installation_paths.open_source_directory(path)
            try:
                manifests.append(installation_launch._manifest(directory, source=True))
            finally:
                os.close(directory)
        except (OSError, installation_paths.InstallationPathError) as error:
            raise InstallationError(f'配布候補を確認できません ({path}): {error}') from error
    for manifest in manifests:
        installation_contract.validate_inventory(manifest)
    for manifest, name in ((manifests[0], 'dpane'), (manifests[1], 'dpane-entry')):
        item = manifest.get(name)
        if not item or item['type'] != 'file' or not item['mode'] & 0o100:
            raise InstallationError('配布候補に実行可能な入口または本体がありません')
    if (manifests[0].get(_CANDIDATE_REQUIREMENTS, {}).get('sha256')
            != hashlib.sha256(requirements).hexdigest()
            or read_requirements() != requirements):
        raise InstallationError('配布候補の要求情報が変更されました')
    return requirements, *manifests


def _same(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


def _update_stage_record(pending, versions_fd, stage_fd):
    parent, stage = os.fstat(versions_fd), os.fstat(stage_fd)
    return (json.dumps({'schema': 1, 'pending_sha256': hashlib.sha256(pending).hexdigest(),
                        'parent_identity': [parent.st_dev, parent.st_ino],
                        'stage_identity': [stage.st_dev, stage.st_ino]},
                       sort_keys=True, separators=(',', ':')) + '\n').encode()


def _forwarder_stamp(info):
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _uninstall_forwarder_record(pending, parent_fd, info):
    parent = os.fstat(parent_fd)
    return (json.dumps({'schema': 1, 'pending_sha256': hashlib.sha256(pending).hexdigest(),
                        'parent_identity': [parent.st_dev, parent.st_ino],
                        'forwarder_stamp': _forwarder_stamp(info)},
                       sort_keys=True, separators=(',', ':')) + '\n').encode()


def _copy_tree(source, parent_fd, target):
    """Copy a verified ordinary-file tree under a pinned target parent."""
    source_fd = installation_paths.open_source_directory(source)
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
                        source_info = os.fstat(child_src)
                        mode = stat.S_IMODE(source_info.st_mode)
                        if source_info.st_uid != os.getuid() or mode & 0o002:
                            raise InstallationError('配布元ディレクトリの所有者または権限が不正です')
                        if mode & 0o020:
                            installation_paths._check_shared_group(child_src, source_info)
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
                            remaining = memoryview(data)
                            while remaining:
                                written = os.write(target_file, remaining)
                                if written <= 0:
                                    raise InstallationError('配布候補を完全に書き込めません')
                                remaining = remaining[written:]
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


def _copy_candidate(source, parent_fd, name, destination):
    try:
        _copy_tree(source, parent_fd, name)
    except (OSError, installation_paths.InstallationPathError, InstallationError) as error:
        raise InstallationError(f'配布候補 ({source}) から配置先 ({destination}) へ複製できません: {error}') from error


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
        remaining = memoryview(data)
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0:
                raise InstallationError('配置ファイルを完全に書き込めません')
            remaining = remaining[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(parent_fd)


class FormalInstaller:
    """Install a supplied release candidate once at policy-derived locations."""
    def __init__(self, payload_source, entry_source):
        self.payload_source = Path(payload_source)
        self.entry_source = Path(entry_source)

    def _verify_menu(self, handle):
        import menu_registration
        if handle.menu_names():
            menu_registration.verify(handle)

    def install_with_candidate(self, version):
        """Complete initial placement only after candidate registration succeeds."""
        self.install(version, candidate_required=True)
        self.resume_candidate_install()

    def install_basic(self, version):
        """Install without a MIME association and register a menu entry."""
        self.install(version, basic_required=True)
        self.resume_basic_menu()

    def resume_basic_menu(self):
        """Finish a verified basic placement and its menu-only entry."""
        import menu_registration
        try:
            with installation_registry.acquire(mime_recovery=True, menu_recovery=True) as handle:
                names = handle.names()
                if names == {installation_registry.COMMITTED, installation_registry.PENDING,
                             installation_registry.BASIC_PENDING}:
                    committed = handle.read(installation_registry.COMMITTED)
                    pending = handle.read(installation_registry.PENDING)
                    marker = handle.read(installation_registry.BASIC_PENDING)
                    layout = installation_paths.release_layout()
                    record = installation_operation.parse(committed[0], parent=layout.parent,
                                                          forwarder_dir=layout.forwarder_dir)
                    expected = (json.dumps(menu_registration.basic_marker(committed[0], record),
                                           sort_keys=True, separators=(',', ':')) + '\n').encode()
                    if pending[0] != committed[0] or marker[0] != expected:
                        raise InstallationError('基本導入の確定記録が一致しません')
                    handle.remove(installation_registry.PENDING, pending)
                if handle.names() != {installation_registry.COMMITTED, installation_registry.BASIC_PENDING}:
                    raise InstallationError('基本導入の未完了記録がありません')
                marker = handle.read(installation_registry.BASIC_PENDING)
                menu_registration.register(handle)
                if handle.read(installation_registry.BASIC_PENDING) != marker:
                    raise InstallationError('基本導入の未完了記録が変更されました')
                handle.remove(installation_registry.BASIC_PENDING, marker)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_operation.OperationRecordError,
                menu_registration.MenuError, InstallationError) as error:
            raise InstallationError(f'基本導入のメニュー登録を停止しました: {error}') from error

    def register_candidate(self, *, _experimental_guard=False):
        """Explicitly register or resume a directory candidate for an installed app."""
        import candidate_desktop
        import menu_registration
        import mime_recovery
        from mime_restore_plan import plan_candidate_association
        desktop = {installation_registry.DESKTOP_PREPARE, installation_registry.DESKTOP_METADATA}
        base = {installation_registry.MIME_BEFORE, installation_registry.MIME_PREPARE,
                installation_registry.MIME_APPLIED}
        try:
            if _experimental_guard:
                if not mime_recovery.ALLOW_GUARD_EXPERIMENT:
                    raise InstallationError('保護付き候補登録の実験は利用できません')
                with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                    self._verify_menu(handle)
                    if not handle.menu_names():
                        raise InstallationError('候補登録には基本導入のメニューが必要です')
                    menu_registration.verify(handle)
                    if (handle.mime_names() & (installation_registry.MIME_GUARD_ANCHORS |
                            {installation_registry.MIME_GUARD_ASSOC_ACTIVE, installation_registry.MIME_GUARD_DEFAULT_DRAFT})
                            and installation_registry.MIME_METADATA in handle.mime_names()):
                        _, current = mime_recovery._record(handle)
                        if isinstance(current.get('mime_recovery'), dict):
                            mime_recovery._validate_experimental_guarded_ready(handle)
                            return
                    if not handle.mime_names():
                        import candidate_default_probe
                        try:
                            candidate_default_probe.observe(mime_recovery.DESKTOP_ID)
                        except candidate_default_probe.CandidateProbeError:
                            pass
                        else:
                            mime_recovery._stage_explicit_candidate_observation(handle)
                    if installation_registry.MIME_EXPLICIT_OBSERVATION in handle.mime_names():
                        mime_recovery._resume_explicit_candidate_experiment(handle)
                        return
                    mime_recovery._resume_guarded_candidate_experiment(handle)
                return
            for _ in range(8):
                action = None
                with installation_registry.acquire(mime_recovery=True) as handle:
                    self._verify_menu(handle)
                    if handle.names() != {installation_registry.COMMITTED}:
                        raise InstallationError('候補登録前の配置が未完了です')
                    if handle.menu_names():
                        menu_registration.verify(handle)
                    names = handle.mime_names()
                    if not names:
                        if not handle.menu_names():
                            raise InstallationError('候補登録には基本導入のメニューが必要です')
                        candidate_desktop._prepare(handle)
                    elif names == {installation_registry.DESKTOP_PREPARE}:
                        candidate_desktop._create(handle)
                    elif names == desktop:
                        candidate_desktop._validate_candidate(handle)
                        target = mime_recovery._open_target(mime_recovery._target_directory())
                        try:
                            planned = plan_candidate_association(mime_recovery._read(target),
                                                                 mime_recovery.DESKTOP_ID)
                        finally:
                            os.close(target)
                        action = ('begin', planned)
                    elif names == desktop | base:
                        action = ('apply', None)
                    elif names == desktop | base | {installation_registry.MIME_METADATA}:
                        mime_recovery.validate_for_launch(handle)
                        _, metadata = mime_recovery._load_json(handle, installation_registry.MIME_METADATA)
                        applied = handle.read(installation_registry.MIME_APPLIED)
                        candidate_desktop._validate_candidate(handle, after_config=applied[0],
                            after_identity=metadata['applied_identity'], metadata_ready=True, active=True)
                        return
                    else:
                        if desktop <= names:
                            mime_recovery.validate_for_launch(handle)
                            return
                        raise InstallationError('候補登録の中断状態を自動的に再開できません')
                if action and action[0] == 'begin':
                    mime_recovery.begin(planned=action[1], candidate=True, _candidate_registration=True,
                                        _separate_candidate=True)
                elif action and action[0] == 'apply':
                    mime_recovery.apply_planned(_candidate_registration=True, _separate_candidate=True)
            raise InstallationError('候補登録を完了できませんでした')
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_operation.OperationRecordError,
                menu_registration.MenuError, mime_recovery.MimeRecoveryError, InstallationError) as error:
            raise InstallationError(f'候補登録を停止しました: {error}') from error

    def resume_candidate_install(self):
        """Resume only complete, independently verified candidate stages."""
        import candidate_desktop
        import mime_recovery
        from mime_restore_plan import plan_candidate_association
        desktop = {installation_registry.DESKTOP_PREPARE, installation_registry.DESKTOP_METADATA}
        base = {installation_registry.MIME_BEFORE, installation_registry.MIME_PREPARE,
                installation_registry.MIME_APPLIED}
        try:
            for _ in range(8):
                action = None
                with installation_registry.acquire(mime_recovery=True) as handle:
                    self._verify_menu(handle)
                    if handle.names() == {installation_registry.COMMITTED, installation_registry.PENDING,
                                          installation_registry.CANDIDATE_PENDING}:
                        if handle.read(installation_registry.PENDING)[0] != handle.read(installation_registry.COMMITTED)[0]:
                            raise InstallationError('候補登録中の未完了操作は自動再開できません')
                        handle.finalize_committed_cleanup()
                    view = candidate_desktop._candidate_install_view(handle)
                    if view is handle:
                        raise InstallationError('候補登録の未完了記録がありません')
                    names = handle.mime_names()
                    if not names:
                        candidate_desktop._prepare(handle)
                    elif names == {installation_registry.DESKTOP_PREPARE}:
                        candidate_desktop._create(handle)
                    elif names == desktop:
                        candidate_desktop._validate_candidate(view)
                        target = mime_recovery._open_target(mime_recovery._target_directory())
                        try:
                            before = mime_recovery._read(target)
                            planned = plan_candidate_association(before, mime_recovery.DESKTOP_ID)
                        finally:
                            os.close(target)
                        action = ('begin', planned)
                    elif names == desktop | base:
                        action = ('apply', None)
                    elif names == desktop | base | {installation_registry.MIME_METADATA}:
                        candidate_desktop._finalize_candidate_install(handle)
                        return
                    else:
                        raise InstallationError('候補登録の中断状態を自動的に再開できません')
                if action and action[0] == 'begin':
                    mime_recovery.begin(planned=action[1], candidate=True, _candidate_registration=True)
                elif action and action[0] == 'apply':
                    mime_recovery.apply_planned(_candidate_registration=True)
            raise InstallationError('候補登録を完了できませんでした')
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError) as error:
            raise InstallationError(f'候補登録を停止しました: {error}') from error

    def install(self, version, *, candidate_required=False, basic_required=False):
        """Stage an install; a required candidate leaves an incomplete marker."""
        layout = installation_paths.release_layout()
        if (type(candidate_required) is not bool or type(basic_required) is not bool
                or (candidate_required and basic_required)):
            raise InstallationError('候補登録の要否が不正です')
        config_directory = str(installation_paths.initial_config_directory())
        try:
            installation_launch._version(version)
            candidate_snapshot = _candidate_snapshot(self.payload_source, self.entry_source, version)
            # These are shared parents only; they do not grant authority over
            # the three managed names created below.
            installation_paths.prepare_shared_directories(layout.home, ('.local', 'state'),
                                                          shared_paths=installation_paths.release_shared_paths())
            parent_fd, forwarder_fd = installation_paths.prepare_release_parents()
        except (OSError, ValueError, installation_paths.InstallationPathError,
                installation_launch.LaunchError) as error:
            raise InstallationError(f'配置先を準備できません: {error}') from error
        try:
            # The registry intentionally never creates or adopts its
            # foundation.  Initial creation is a separate, fully checked
            # operation; any non-absent state is left for diagnosis.
            if installation_foundation.inspect() == {'status': 'absent'}:
                lock_fd = installation_foundation.initialize()
                os.close(lock_fd)
            with installation_registry.initialize() as handle:
                self._install_locked(handle, layout, parent_fd, forwarder_fd, version, config_directory,
                                     candidate_snapshot, candidate_required=candidate_required,
                                     basic_required=basic_required)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_foundation.FoundationError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'初回配置を停止しました: {error}') from error
        finally:
            os.close(forwarder_fd)
            os.close(parent_fd)

    def _validate_uninstalled_record(self, record, layout):
        reference = record['mime_recovery']
        versions = dict(record['retained'])
        versions[record['contract']['version']] = record['runtime_files']
        if (record['operation'] != 'uninstall'
                or record['uninstall']['versions'] != versions
                or record['forwarder'] != _forwarder_record(layout.parent)
                or (reference is not None and (reference['schema'], reference.get('phase'))
                    not in ((3, 'restored'), (6, 'settings-restored')))):
            raise InstallationError('完了したアンインストールを確認できません')

    def reinstall(self, version, *, basic_required=False):
        """Explicitly reinstall after a verified completed uninstall."""
        if type(basic_required) is not bool:
            raise InstallationError('基本導入の指定が不正です')
        layout = installation_paths.release_layout()
        try:
            snapshot = _candidate_snapshot(self.payload_source, self.entry_source, version)
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                if (handle.names() != {installation_registry.COMMITTED} or handle.mime_names()
                        or handle.menu_names()):
                    raise InstallationError('再インストール前の記録が未完了です')
                committed = handle.read(installation_registry.COMMITTED)
                old = installation_operation.parse(committed[0], parent=layout.parent,
                                                   forwarder_dir=layout.forwarder_dir)
                self._validate_uninstalled_record(old, layout)
                installation_settings.validate_existing(old['config_directory'])
                parent_fd = installation_paths.open_release_directory(layout.parent)
                try:
                    forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                except BaseException:
                    os.close(parent_fd)
                    raise
                try:
                    installation_paths.verify_release_directory_path(layout.parent, parent_fd)
                    installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
                    if (any(name in os.listdir(parent_fd) for name in ('entry', 'runtime'))
                            or 'dpane' in os.listdir(forwarder_fd)):
                        raise InstallationError('既存の配置物を採用できません')
                    if _candidate_snapshot(self.payload_source, self.entry_source, version) != snapshot:
                        raise InstallationError('配布候補が変更されました')
                    _, runtime_files, entry_files = snapshot
                    contract = {'schema': 1, 'entry_format': 1, 'record_format': 1, 'payload_abi': 1,
                                'version': version, 'entry_files': entry_files}
                    previous = installation_operation.previous_digest(committed[0])
                    value = dict(old, operation='reinstall', contract=contract, runtime_files=runtime_files,
                                 retained={}, forwarder=_forwarder_record(layout.parent), mime_recovery=None,
                                 prune=None, uninstall=None, previous={'sha256': previous})
                    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                    pending_bytes = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    marker = (json.dumps({'schema': 2, 'install_sha256': hashlib.sha256(pending_bytes).hexdigest(),
                                          'previous_sha256': previous}, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    handle.create(installation_registry.PENDING, pending_bytes)
                    marker_name = (installation_registry.BASIC_PENDING if basic_required
                                   else installation_registry.CANDIDATE_PENDING)
                    handle.create(marker_name, marker)
                    pending = handle.read(installation_registry.PENDING)
                    if pending[0] != pending_bytes:
                        raise InstallationError('再インストール記録が変更されました')
                    self._populate_initial_install(handle, layout, parent_fd, forwarder_fd, value,
                                                   pending, marker, committed, marker_name=marker_name)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError, installation_settings.SettingsError,
                InstallationError) as error:
            raise InstallationError(f'再インストールを停止しました: {error}') from error
        if basic_required:
            self.resume_basic_menu()
        else:
            self.resume_candidate_install()

    def resume_install(self):
        """Resume a verified candidate-required or basic initial placement."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                names = handle.names()
                entry_placed = installation_registry.ENTRY_PLACED in names
                base_names = names - {installation_registry.ENTRY_PLACED}
                markers = base_names & {installation_registry.CANDIDATE_PENDING, installation_registry.BASIC_PENDING}
                if len(markers) != 1:
                    raise InstallationError('配置の再開に必要な記録が揃っていません')
                marker_name = next(iter(markers))
                if (base_names not in ({installation_registry.PENDING, marker_name},
                                       {installation_registry.COMMITTED, installation_registry.PENDING,
                                        marker_name}) or handle.mime_names()):
                    raise InstallationError('配置の再開に必要な記録が揃っていません')
                pending = handle.read(installation_registry.PENDING)
                record = installation_operation.parse(pending[0], parent=layout.parent,
                                                       forwarder_dir=layout.forwarder_dir)
                committed = None
                if base_names == {installation_registry.PENDING, marker_name}:
                    if record['operation'] != 'install' or record['previous'] is not None:
                        raise InstallationError('初回配置の操作記録が不正です')
                    marker_value = {'schema': 1, 'install_sha256': hashlib.sha256(pending[0]).hexdigest()}
                else:
                    committed = handle.read(installation_registry.COMMITTED)
                    old = installation_operation.parse(committed[0], parent=layout.parent,
                                                       forwarder_dir=layout.forwarder_dir)
                    previous = installation_operation.previous_digest(committed[0])
                    self._validate_uninstalled_record(old, layout)
                    if (record['operation'] != 'reinstall' or record['previous'] != {'sha256': previous}
                            or record['config_directory'] != old['config_directory']):
                        raise InstallationError('再配置前の確定記録が一致しません')
                    installation_settings.validate_existing(old['config_directory'])
                    marker_value = {'schema': 2, 'install_sha256': hashlib.sha256(pending[0]).hexdigest(),
                                    'previous_sha256': previous}
                canonical = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode()
                if pending[0] != canonical:
                    raise InstallationError('配置記録の形式が一致しません')
                version = record['contract']['version']
                snapshot = _candidate_snapshot(self.payload_source, self.entry_source, version)
                _, runtime_files, entry_files = snapshot
                marker = (json.dumps(marker_value, sort_keys=True, separators=(',', ':')) + '\n').encode()
                if (record['mime_recovery'] is not None or record['retained']
                        or record['runtime_files'] != runtime_files
                        or record['contract']['entry_files'] != entry_files
                        or record['forwarder'] != _forwarder_record(layout.parent)
                        or handle.read(marker_name)[0] != marker):
                    raise InstallationError('配置記録と配布候補が一致しません')
                parent_fd = installation_paths.open_release_directory(layout.parent)
                try:
                    forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                except BaseException:
                    os.close(parent_fd)
                    raise
                try:
                    if _candidate_snapshot(self.payload_source, self.entry_source, version) != snapshot:
                        raise InstallationError('配布候補が変更されました')
                    present = ({name for name in ('entry', 'runtime') if name in os.listdir(parent_fd)},
                               'dpane' in os.listdir(forwarder_fd))
                    if present == (set(), False) and not entry_placed:
                        self._populate_initial_install(handle, layout, parent_fd, forwarder_fd, record,
                                                       pending, marker, committed, marker_name=marker_name)
                    elif present == ({'entry'}, False) and entry_placed:
                        self._populate_initial_install(handle, layout, parent_fd, forwarder_fd, record,
                                                       pending, marker, committed, entry_placed=True,
                                                       marker_name=marker_name)
                    elif present == ({'entry', 'runtime'}, True) and not entry_placed:
                        self._resume_complete_initial(handle, layout, parent_fd, forwarder_fd, record,
                                                      pending, marker, committed, marker_name=marker_name)
                    else:
                        raise InstallationError('部分配置は自動再開できません')
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError, installation_settings.SettingsError,
                InstallationError) as error:
            raise InstallationError(f'配置の再開を停止しました: {error}') from error
        if marker_name == installation_registry.BASIC_PENDING:
            self.resume_basic_menu()
        else:
            self.resume_candidate_install()

    def _resume_complete_initial(self, handle, layout, parent_fd, forwarder_fd, record,
                                 pending, marker, committed, *, marker_name=installation_registry.CANDIDATE_PENDING):
        """Resync a wholly verified placement before completing its journal."""
        expected_names = {installation_registry.PENDING, marker_name}
        if committed is not None:
            expected_names.add(installation_registry.COMMITTED)
        def check():
            installation_paths.verify_release_directory_path(layout.parent, parent_fd)
            installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
            if (handle.names() != expected_names or handle.mime_names()
                    or handle.read(installation_registry.PENDING) != pending
                    or handle.read(marker_name)[0] != marker
                    or (committed is not None and handle.read(installation_registry.COMMITTED) != committed)):
                raise InstallationError('配置の再開中に記録が変更されました')
            installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
            installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                           record['contract']['version'], record['runtime_files'])
            self._validate_retained(layout, record)
            self._validate_forwarder(forwarder_fd, record['forwarder'])
        def sync_tree(fd, *, runtime_root=False):
            original = os.fstat(fd)
            names = sorted(os.listdir(fd))
            for name in names:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = installation_launch._directory(fd, name)
                    try:
                        if not _same(info, os.fstat(child)):
                            raise InstallationError('配置の同期中にディレクトリが置換されました')
                        sync_tree(child)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(info.st_mode):
                    checked, _, _ = installation_launch._file(fd, name)
                    file_fd = os.open(name, _FILE_FLAGS, dir_fd=fd)
                    try:
                        if not _same(checked, os.fstat(file_fd)):
                            raise InstallationError('配置の同期中にファイルが置換されました')
                        os.fsync(file_fd)
                    finally:
                        os.close(file_fd)
                elif runtime_root and name == 'current' and stat.S_ISLNK(info.st_mode):
                    if (info.st_uid != os.getuid() or
                            os.readlink(name, dir_fd=fd) != 'versions/' + record['contract']['version']):
                        raise InstallationError('稼働版リンクが不正です')
                else:
                    raise InstallationError('配置に不正な項目があります')
            if sorted(os.listdir(fd)) != names or not _same(original, os.fstat(fd)):
                raise InstallationError('配置の同期中に内容が変更されました')
            os.fsync(fd)
        check()
        for name in ('entry', 'runtime'):
            directory = installation_launch._directory(parent_fd, name)
            try:
                sync_tree(directory, runtime_root=name == 'runtime')
            finally:
                os.close(directory)
        info, _, _ = installation_launch._file(forwarder_fd, 'dpane')
        fd = os.open('dpane', _FILE_FLAGS, dir_fd=forwarder_fd)
        try:
            if not _same(info, os.fstat(fd)):
                raise InstallationError('転送ファイルが置換されました')
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(parent_fd)
        os.fsync(forwarder_fd)
        check()
        handle.commit_staged(pending, committed)

    def update(self, version, *, _experimental_guard=False):
        """Stage and publish one new runtime while retaining the fixed entry."""
        layout = installation_paths.release_layout()
        try:
            if type(_experimental_guard) is not bool:
                raise InstallationError('保護付き候補の更新実験の指定が不正です')
            if _experimental_guard:
                import mime_recovery
                if not mime_recovery.ALLOW_GUARD_EXPERIMENT:
                    raise InstallationError('保護付き候補の更新実験は利用できません')
            installation_launch._version(version)
            candidate_snapshot = _candidate_snapshot(self.payload_source, self.entry_source, version)
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=_experimental_guard) as handle:
                self._verify_menu(handle)
                parent_fd = installation_paths.open_release_directory(layout.parent)
                forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                try:
                    self._update_locked(handle, layout, parent_fd, forwarder_fd, version, candidate_snapshot,
                                        _experimental_guard=_experimental_guard)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'更新を停止しました: {error}') from error

    def _uninstall_preflight(self, handle, layout, parent_fd, forwarder_fd, record, *, forwarder_missing=False):
        if record['operation'] == 'uninstall':
            raise InstallationError('既にアンインストールされています')
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        handle.validate()
        installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
        runtime = layout.parent / 'runtime'
        try:
            installation_launch.validate_install_candidate(runtime, record['contract']['version'],
                                                           record['runtime_files'])
        except (OSError, installation_launch.LaunchError) as error:
            raise InstallationError(f'配置本体を確認できません ({runtime}): {error}') from error
        runtime_fd = installation_launch._directory(parent_fd, 'runtime')
        try:
            link = os.stat('current', dir_fd=runtime_fd, follow_symlinks=False)
            if (not stat.S_ISLNK(link.st_mode) or link.st_uid != os.getuid()
                    or os.readlink('current', dir_fd=runtime_fd) != 'versions/' + record['contract']['version']):
                raise InstallationError('稼働版リンクの所有者または内容が不正です')
        finally:
            os.close(runtime_fd)
        self._validate_retained(layout, record)
        if forwarder_missing:
            if 'dpane' in os.listdir(forwarder_fd):
                raise InstallationError('削除済み転送先に新しい項目があります')
        else:
            self._validate_forwarder(forwarder_fd, record['forwarder'])

    def _uninstall_candidate_pending_locked(self, handle, layout):
        """Cancel only an unstarted legacy candidate, then uninstall its placement."""
        import candidate_desktop
        import menu_registration
        import mime_recovery
        names = handle.names()
        committed = handle.read(installation_registry.COMMITTED)
        old = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        if old['mime_recovery'] is not None or handle.mime_names() or handle.menu_names():
            raise InstallationError('候補登録に着手済みまたは不明な記録があります')
        if old['operation'] == 'install' and old['previous'] is None:
            marker_value = {'schema': 1, 'install_sha256': hashlib.sha256(committed[0]).hexdigest()}
        elif old['operation'] == 'reinstall' and isinstance(old['previous'], dict):
            marker_value = {'schema': 2, 'install_sha256': hashlib.sha256(committed[0]).hexdigest(),
                            'previous_sha256': old['previous']['sha256']}
        else:
            raise InstallationError('候補待ち配置の来歴が不正です')
        marker_bytes = (json.dumps(marker_value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        if installation_registry.CANDIDATE_CANCEL not in names:
            if names != {installation_registry.COMMITTED, installation_registry.CANDIDATE_PENDING}:
                raise InstallationError('候補待ち記録が不正です')
            candidate_desktop._candidate_install_view(handle)
            if handle.read(installation_registry.CANDIDATE_PENDING)[0] != marker_bytes:
                raise InstallationError('候補待ち記録が一致しません')
        elif names not in (
                {installation_registry.COMMITTED, installation_registry.CANDIDATE_PENDING,
                 installation_registry.CANDIDATE_CANCEL},
                {installation_registry.COMMITTED, installation_registry.CANDIDATE_CANCEL},
                {installation_registry.COMMITTED, installation_registry.CANDIDATE_CANCEL,
                 installation_registry.PENDING},
                {installation_registry.COMMITTED, installation_registry.CANDIDATE_CANCEL,
                 installation_registry.PENDING, installation_registry.UNINSTALL_FORWARDER}):
            raise InstallationError('候補待ち撤去の記録が不正です')
        parent_fd = installation_paths.open_release_directory(layout.parent)
        try:
            forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
        except BaseException:
            os.close(parent_fd)
            raise
        try:
            self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old)
            directory = menu_registration._apps_path()
            boundary = directory
            missing = []
            while True:
                try:
                    os.lstat(boundary)
                    break
                except FileNotFoundError:
                    if boundary == boundary.parent:
                        raise InstallationError('候補の親を確認できません')
                    missing.append(boundary.name)
                    boundary = boundary.parent
                except OSError as error:
                    raise InstallationError(f'候補の親を確認できません ({boundary}): {error}') from error
            missing.reverse()
            shared = installation_paths.xdg_shared_paths(directory)
            apps = installation_paths.open_existing_directory(boundary, shared_paths=shared)
            try:
                app_info = os.fstat(apps)
                environment = mime_recovery._environment()
                intent = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                          'marker': marker_value, 'environment': environment,
                          'desktop_directory': str(directory),
                          'desktop_boundary': str(boundary), 'desktop_missing': missing,
                          'desktop_parent_identity': [app_info.st_dev, app_info.st_ino]}
                intent_bytes = (json.dumps(intent, sort_keys=True, separators=(',', ':')) + '\n').encode()
                intent_record = None
                def check():
                    if (handle.read(installation_registry.COMMITTED) != committed or handle.mime_names()
                            or handle.menu_names() or mime_recovery._environment() != environment
                            or handle.read(installation_registry.CANDIDATE_CANCEL) != intent_record):
                        raise InstallationError('候補待ち撤去中に記録または環境が変更されました')
                    installation_paths.verify_directory_path(boundary, apps, shared_paths=shared)
                    info = os.fstat(apps)
                    if [info.st_dev, info.st_ino] != intent['desktop_parent_identity']:
                        raise InstallationError('候補の親が置換されました')
                    try:
                        os.stat(missing[0] if missing else mime_recovery.DESKTOP_ID,
                                dir_fd=apps, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise InstallationError('候補または未作成の親が現れました')
                if installation_registry.CANDIDATE_CANCEL not in names:
                    try:
                        os.stat(missing[0] if missing else mime_recovery.DESKTOP_ID,
                                dir_fd=apps, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise InstallationError('候補と同名の項目が存在します')
                    handle.create(installation_registry.CANDIDATE_CANCEL, intent_bytes)
                intent_record = handle.read(installation_registry.CANDIDATE_CANCEL)
                if intent_record[0] != intent_bytes:
                    raise InstallationError('候補取消し記録が一致しません')
                check()
                if installation_registry.CANDIDATE_PENDING in handle.names():
                    marker = handle.read(installation_registry.CANDIDATE_PENDING)
                    if marker[0] != marker_bytes:
                        raise InstallationError('候補待ち記録が変更されました')
                    handle.remove(installation_registry.CANDIDATE_PENDING, marker)
                versions = dict(old['retained'])
                versions[old['contract']['version']] = old['runtime_files']
                value = dict(old, operation='uninstall', prune=None,
                             uninstall={'versions': versions, 'entry_files': old['contract']['entry_files'],
                                        'forwarder': old['forwarder']},
                             previous={'sha256': installation_operation.previous_digest(committed[0])})
                installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                pending_bytes = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
                if installation_registry.PENDING not in handle.names():
                    check()
                    handle.create(installation_registry.PENDING, pending_bytes)
                pending = handle.read(installation_registry.PENDING)
                if pending[0] != pending_bytes:
                    raise InstallationError('撤去前記録が一致しません')
                self._validate_forwarder(forwarder_fd, old['forwarder'])
                forwarder_info, _, _ = installation_launch._file(forwarder_fd, 'dpane')
                forwarder_bytes = _uninstall_forwarder_record(pending[0], forwarder_fd, forwarder_info)
                if installation_registry.UNINSTALL_FORWARDER not in handle.names():
                    handle.create(installation_registry.UNINSTALL_FORWARDER, forwarder_bytes)
                forwarder_record = handle.read(installation_registry.UNINSTALL_FORWARDER)
                if forwarder_record[0] != forwarder_bytes:
                    raise InstallationError('転送ファイルの撤去前記録が一致しません')
                check()
                self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old)
                handle.remove(installation_registry.CANDIDATE_CANCEL, intent_record)
                self._remove_uninstall_targets(handle, layout, parent_fd, forwarder_fd, old, committed,
                                               pending, forwarder_record)
            finally:
                os.close(apps)
        finally:
            os.close(forwarder_fd)
            os.close(parent_fd)

    def uninstall(self, *, _experimental_guard=False):
        """Restore the candidate and remove only the recorded installation."""
        import mime_recovery
        import menu_registration
        layout = installation_paths.release_layout()
        restored = False
        try:
            from dpane_rebind import rebind_manager, rebind_access
            try:
                new_protocol = not _experimental_guard and rebind_manager.is_new()
                if new_protocol:
                    restored = rebind_manager.retire_with_restore(self)
            except rebind_manager.ERRORS as error:
                raise InstallationError(f'候補と既定の復元を停止しました: {error}') from error
            if _experimental_guard and (not mime_recovery.ALLOW_GUARD_EXPERIMENT
                                        or not mime_recovery.ALLOW_CANDIDATE_REMOVAL_EXPERIMENT):
                raise InstallationError('保護付き候補撤去の実験は利用できません')
            with installation_registry.acquire(mime_recovery=True, menu_recovery=True, rebind_recovery=new_protocol,
                                               mime_merge_recovery=_experimental_guard) as handle:
                if handle.names() & {installation_registry.CANDIDATE_PENDING,
                                     installation_registry.CANDIDATE_CANCEL}:
                    self._uninstall_candidate_pending_locked(handle, layout)
                    return 'no-candidate'
                if (handle.names() != {installation_registry.COMMITTED}
                        and not (_experimental_guard and installation_registry.MIME_GUARD_FINALIZE in handle.mime_names()
                                 and handle.names() == {installation_registry.COMMITTED, installation_registry.PENDING})):
                    raise InstallationError('未完了または不明な操作記録があります')
                parent_fd = installation_paths.open_release_directory(layout.parent)
                try:
                    forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                except BaseException:
                    os.close(parent_fd)
                    raise
                try:
                    old = (rebind_access.read_stable(handle, layout) if new_protocol else
                           installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                                                        parent=layout.parent, forwarder_dir=layout.forwarder_dir))
                    self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old)
                    menu_names = handle.menu_names()
                    if menu_names == {installation_registry.MENU_PREPARE,
                                      installation_registry.MENU_METADATA}:
                        menu_registration.verify(handle)
                    elif menu_names and (installation_registry.MENU_REMOVE not in menu_names
                                         or handle.mime_names()):
                        raise InstallationError('メニュー操作の未完了記録があります')
                    if handle.mime_names():
                        mime_recovery._require_enabled()
                        if (not mime_recovery._is_candidate_journal(handle)
                                and not (_experimental_guard and
                                         installation_registry.MIME_GUARD_FINALIZE in handle.mime_names())):
                            raise InstallationError('候補取消しの記録を確認できません')
                        if _experimental_guard:
                            mime_recovery._resume_guarded_candidate_removal_experiment(handle)
                        else:
                            mime_recovery._restore_candidate(handle)
                        restored = True
                    committed = handle.read(installation_registry.COMMITTED)
                    old = (rebind_access.read_stable(handle, layout) if new_protocol else
                           installation_operation.parse(committed[0], parent=layout.parent,
                                                        forwarder_dir=layout.forwarder_dir))
                    reference = old['mime_recovery']
                    if (handle.names() != {installation_registry.COMMITTED} or handle.mime_names()
                            or (not new_protocol and reference is not None and (reference['schema'], reference.get('phase'))
                                not in ((3, 'restored'), (6, 'settings-restored')))):
                        raise InstallationError('候補取消しの完了を確認できません')
                    self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old)
                    if handle.menu_names():
                        menu_registration.remove(handle)
                    versions = dict(old['retained'])
                    versions[old['contract']['version']] = old['runtime_files']
                    value = dict(old, operation='uninstall', prune=None,
                                 mime_recovery=None if new_protocol else old['mime_recovery'],
                                 uninstall={'versions': versions, 'entry_files': old['contract']['entry_files'],
                                            'forwarder': old['forwarder']},
                                 previous={'sha256': installation_operation.previous_digest(committed[0])})
                    installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                    pending_bytes = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
                    handle.create(installation_registry.PENDING, pending_bytes)
                    pending = handle.read(installation_registry.PENDING)
                    if pending[0] != pending_bytes:
                        raise InstallationError('削除前の操作記録が変更されました')
                    self._validate_forwarder(forwarder_fd, old['forwarder'])
                    forwarder_info, _, _ = installation_launch._file(forwarder_fd, 'dpane')
                    forwarder_bytes = _uninstall_forwarder_record(pending[0], forwarder_fd, forwarder_info)
                    handle.create(installation_registry.UNINSTALL_FORWARDER, forwarder_bytes)
                    forwarder_record = handle.read(installation_registry.UNINSTALL_FORWARDER)
                    if forwarder_record[0] != forwarder_bytes:
                        raise InstallationError('転送ファイルの削除前記録が変更されました')
                    self._remove_uninstall_targets(handle, layout, parent_fd, forwarder_fd, old, committed, pending,
                                                   forwarder_record)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except rebind_manager.ERRORS as error:
            stage = '候補取消し完了後' if restored else '候補取消し完了前'
            raise InstallationError(f'アンインストールを停止しました（{stage}）: {error}') from error
        return 'candidate-restored' if restored else 'no-candidate'

    def resume_unstarted_uninstall(self):
        """Resume a verified uninstall, including a missing forwarder."""
        from dpane_rebind import rebind_manager
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                names = handle.names()
                required = {installation_registry.COMMITTED, installation_registry.PENDING}
                if names not in (required, required | {installation_registry.UNINSTALL_FORWARDER}) or handle.mime_names():
                    raise InstallationError('削除再開の記録が揃っていません')
                committed, pending = handle.read(installation_registry.COMMITTED), handle.read(installation_registry.PENDING)
                forwarder_record = (handle.read(installation_registry.UNINSTALL_FORWARDER)
                                    if installation_registry.UNINSTALL_FORWARDER in names else None)
                raw_old = json.loads(committed[0])
                old_ref = raw_old.get('mime_recovery') if isinstance(raw_old, dict) else None
                new_protocol = isinstance(old_ref, dict) and old_ref.get('format') == 'dpane-current-rebind'
                if new_protocol:
                    from dpane_rebind import rebind_access
                    old = rebind_access.read_stable(handle, layout, uninstall_pending=True)
                else:
                    old = installation_operation.parse(committed[0], parent=layout.parent,
                                                       forwarder_dir=layout.forwarder_dir)
                value = installation_operation.parse(pending[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
                versions = dict(old['retained'])
                versions[old['contract']['version']] = old['runtime_files']
                expected = dict(old, operation='uninstall', prune=None,
                                mime_recovery=None if new_protocol else old['mime_recovery'],
                                uninstall={'versions': versions, 'entry_files': old['contract']['entry_files'],
                                           'forwarder': old['forwarder']},
                                previous={'sha256': installation_operation.previous_digest(committed[0])})
                reference = old['mime_recovery']
                if (old['operation'] == 'uninstall' or value != expected or
                        (not new_protocol and reference is not None and (reference['schema'], reference.get('phase'))
                         not in ((3, 'restored'), (6, 'settings-restored')))):
                    raise InstallationError('削除記録の前後関係が不正です')
                parent_fd = installation_paths.open_release_directory(layout.parent)
                try:
                    forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                except BaseException:
                    os.close(parent_fd)
                    raise
                try:
                    missing = 'dpane' not in os.listdir(forwarder_fd)
                    if forwarder_record is None and not missing:
                        raise InstallationError('転送ファイルの削除前実体を確認できません')
                    if forwarder_record is not None:
                        try:
                            stored = json.loads(forwarder_record[0])
                            parent = os.fstat(forwarder_fd)
                            stamp = stored['forwarder_stamp']
                            expected_record = {'schema': 1, 'pending_sha256': hashlib.sha256(pending[0]).hexdigest(),
                                               'parent_identity': [parent.st_dev, parent.st_ino],
                                               'forwarder_stamp': stamp}
                            if (stored != expected_record or type(stored['schema']) is not int
                                    or not isinstance(stamp, list) or len(stamp) != 8
                                    or any(type(part) is not int or part < 0 for part in stamp)
                                    or forwarder_record[0] != (json.dumps(stored, sort_keys=True,
                                                                          separators=(',', ':')) + '\n').encode()):
                                raise InstallationError('転送ファイルの削除前記録が不正です')
                        except (ValueError, TypeError, KeyError) as error:
                            raise InstallationError('転送ファイルの削除前記録が不正です') from error
                        if not missing:
                            info, _, _ = installation_launch._file(forwarder_fd, 'dpane')
                            if _forwarder_stamp(info) != stamp:
                                raise InstallationError('削除前の転送ファイルが置換されました')
                    self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old, forwarder_missing=missing)
                    self._remove_uninstall_targets(handle, layout, parent_fd, forwarder_fd, old, committed, pending,
                                                   forwarder_record, forwarder_missing=missing)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except rebind_manager.ERRORS as error:
            raise InstallationError(f'アンインストールの再開を停止しました: {error}') from error
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError, InstallationError) as error:
            raise InstallationError(f'アンインストールの再開を停止しました: {error}') from error

    def _remove_uninstall_targets(self, handle, layout, parent_fd, forwarder_fd, old, committed, pending,
                                  forwarder_record=None, *, forwarder_missing=False):
        def check():
            installation_paths.verify_release_directory_path(layout.parent, parent_fd)
            installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
            names = {installation_registry.COMMITTED, installation_registry.PENDING}
            if forwarder_record is not None:
                names.add(installation_registry.UNINSTALL_FORWARDER)
            if (handle.names() != names
                    or handle.mime_names() or handle.read(installation_registry.COMMITTED) != committed
                    or handle.read(installation_registry.PENDING) != pending
                    or (forwarder_record is not None and
                        handle.read(installation_registry.UNINSTALL_FORWARDER) != forwarder_record)):
                raise InstallationError('削除中に操作記録が変更されました')
            if forwarder_missing and 'dpane' in os.listdir(forwarder_fd):
                raise InstallationError('削除済み転送先に新しい項目があります')
        check()
        self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old, forwarder_missing=forwarder_missing)
        if forwarder_missing:
            os.fsync(forwarder_fd)
            check()
        if not forwarder_missing:
            self._validate_forwarder(forwarder_fd, old['forwarder'])
            forwarder_info, _, _ = installation_launch._file(forwarder_fd, 'dpane')
            if (forwarder_record is not None and forwarder_record[0] !=
                    _uninstall_forwarder_record(pending[0], forwarder_fd, forwarder_info)):
                raise InstallationError('削除前の転送ファイルが置換されました')
            check()
            self._validate_forwarder(forwarder_fd, old['forwarder'])
            named_forwarder = os.stat('dpane', dir_fd=forwarder_fd, follow_symlinks=False)
            if (not _same(forwarder_info, named_forwarder)
                    or (forwarder_record is not None and forwarder_record[0] !=
                        _uninstall_forwarder_record(pending[0], forwarder_fd, named_forwarder))):
                raise InstallationError('転送ファイルが置換されました')
            os.unlink('dpane', dir_fd=forwarder_fd)
            os.fsync(forwarder_fd)
            forwarder_missing = True
        self._remove_entry_tree(parent_fd, old['contract']['entry_files'], check)
        runtime = installation_launch._directory(parent_fd, 'runtime')
        try:
            versions = installation_launch._directory(runtime, 'versions')
            try:
                def check_runtime():
                    check()
                    self._check_prune_parents(layout, parent_fd, runtime, versions)
                check_runtime()
                link_info = os.stat('current', dir_fd=runtime, follow_symlinks=False)
                if not stat.S_ISLNK(link_info.st_mode) or link_info.st_uid != os.getuid():
                    raise InstallationError('稼働版リンクの所有者または種別が不正です')
                if os.readlink('current', dir_fd=runtime) != 'versions/' + old['contract']['version']:
                    raise InstallationError('稼働版リンクが変更されました')
                check_runtime()
                if not _same(link_info, os.stat('current', dir_fd=runtime, follow_symlinks=False)):
                    raise InstallationError('稼働版リンクが置換されました')
                os.unlink('current', dir_fd=runtime)
                os.fsync(runtime)
                for version, files in sorted({**old['retained'], old['contract']['version']: old['runtime_files']}.items()):
                    self._remove_version(versions, version, files, check_runtime)
                check_runtime()
                if os.listdir(versions):
                    raise InstallationError('版ディレクトリに未知物があります')
                os.rmdir('versions', dir_fd=runtime)
                os.fsync(runtime)
            finally:
                os.close(versions)
            check()
            if not _same(os.fstat(runtime), os.stat('runtime', dir_fd=parent_fd, follow_symlinks=False)):
                raise InstallationError('本体ディレクトリが置換されました')
            if installation_launch._marker(runtime) != {'schema': 1, 'kind': 'isolated-install'}:
                raise InstallationError('本体マーカーが変更されました')
            if set(os.listdir(runtime)) != {installation_launch.MARKER}:
                raise InstallationError('本体に未知物があります')
            os.unlink(installation_launch.MARKER, dir_fd=runtime)
            os.fsync(runtime)
            check()
            if os.listdir(runtime) or not _same(os.fstat(runtime), os.stat('runtime', dir_fd=parent_fd, follow_symlinks=False)):
                raise InstallationError('本体が変更されました')
            os.rmdir('runtime', dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            os.close(runtime)
        check()
        if any(name in os.listdir(parent_fd) for name in ('entry', 'runtime')) or 'dpane' in os.listdir(forwarder_fd):
            raise InstallationError('削除対象が残っています')
        if forwarder_record is not None:
            handle.remove(installation_registry.UNINSTALL_FORWARDER, forwarder_record)
        handle.commit_staged(pending, committed)

    def _remove_entry_tree(self, parent_fd, files, check, *, root_name='entry'):
        root = installation_launch._directory(parent_fd, root_name)
        try:
            root_info = os.fstat(root)
            if installation_launch._manifest(root) != files:
                raise InstallationError('入口の内容が変更されました')
            identities = {}
            def capture(fd, prefix=''):
                for name in os.listdir(fd):
                    key = prefix + name
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    identities[key + ('/' if stat.S_ISDIR(info.st_mode) else '')] = info
                    if stat.S_ISDIR(info.st_mode):
                        child = installation_launch._directory(fd, name)
                        try:
                            if (not _same(info, os.fstat(child)) or files.get(key + '/') !=
                                    {'type': 'directory', 'mode': stat.S_IMODE(info.st_mode)}):
                                raise InstallationError('入口が置換または変更されました')
                            capture(child, key + '/')
                        finally:
                            os.close(child)
            capture(root)
            if set(identities) != set(files):
                raise InstallationError('入口の項目が変更されました')
            def remove(fd, prefix='', chain=()):
                names = sorted(key[len(prefix):].rstrip('/') for key in identities
                               if key.startswith(prefix) and key != prefix
                               and '/' not in key[len(prefix):].rstrip('/'))
                for name in names:
                    check()
                    if not _same(root_info, os.stat(root_name, dir_fd=parent_fd, follow_symlinks=False)):
                        raise InstallationError('入口が置換されました')
                    for parent, part, child, expected in chain:
                        current = os.fstat(child)
                        if (not _same(expected, os.stat(part, dir_fd=parent, follow_symlinks=False))
                                or not _same(expected, current)
                                or (expected.st_mode, expected.st_uid) != (current.st_mode, current.st_uid)):
                            raise InstallationError('入口の親が置換されました')
                    key = prefix + name
                    if key + '/' in identities:
                        expected = identities[key + '/']
                        child = installation_launch._directory(fd, name)
                        try:
                            opened = os.fstat(child)
                            if (not _same(expected, opened) or
                                    (expected.st_mode, expected.st_uid) != (opened.st_mode, opened.st_uid)):
                                raise InstallationError('入口の項目が置換されました')
                            remove(child, key + '/', chain + ((fd, name, child, expected),))
                            check()
                            if not _same(root_info, os.stat(root_name, dir_fd=parent_fd, follow_symlinks=False)):
                                raise InstallationError('入口が置換されました')
                            for ancestor, part, opened, original in chain:
                                current = os.fstat(opened)
                                if (not _same(original, os.stat(part, dir_fd=ancestor, follow_symlinks=False))
                                        or not _same(original, current)
                                        or (original.st_mode, original.st_uid) != (current.st_mode, current.st_uid)):
                                    raise InstallationError('入口の親が置換されました')
                            if os.listdir(child) or not _same(expected, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                                raise InstallationError('入口に未知物があります')
                            os.rmdir(name, dir_fd=fd)
                        finally:
                            os.close(child)
                    else:
                        info, digest, _ = installation_launch._file(fd, name)
                        expected = identities[key]
                        if (not _same(info, expected) or (info.st_mode, info.st_uid, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                                != (expected.st_mode, expected.st_uid, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)
                                or {'type': 'file', 'mode': stat.S_IMODE(info.st_mode), 'sha256': digest} != files[key]):
                            raise InstallationError('入口ファイルが変更されました')
                        os.unlink(name, dir_fd=fd)
                    os.fsync(fd)
            remove(root)
            check()
            if os.listdir(root) or not _same(root_info, os.stat(root_name, dir_fd=parent_fd, follow_symlinks=False)):
                raise InstallationError('入口に未知物があります')
            os.rmdir(root_name, dir_fd=parent_fd)
            os.fsync(parent_fd)
        finally:
            os.close(root)

    def prune(self, version, *, _experimental_guard=False):
        """Delete one recorded retained version; no unrecorded object is removed."""
        layout = installation_paths.release_layout()
        try:
            if type(_experimental_guard) is not bool:
                raise InstallationError('保護付き候補の旧版整理実験の指定が不正です')
            if _experimental_guard:
                import mime_recovery
                if not mime_recovery.ALLOW_GUARD_EXPERIMENT:
                    raise InstallationError('保護付き候補の旧版整理実験は利用できません')
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=_experimental_guard) as handle:
                self._verify_menu(handle)
                parent_fd = installation_paths.open_release_directory(layout.parent)
                forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                try:
                    self._prune_locked(handle, layout, parent_fd, forwarder_fd, version,
                                       _experimental_guard=_experimental_guard)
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
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                if handle.names() != {'operation.committed', 'operation.pending'}:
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
                self._check_pending_candidate(handle, committed, pending)
                parent_fd = installation_paths.open_release_directory(layout.parent)
                forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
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
                    installation_paths.verify_release_directory_path(layout.parent, parent_fd)
                    installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
                    if handle.read('operation.committed') != committed or handle.read('operation.pending') != pending:
                        raise InstallationError('操作記録が変更されました')
                    self._check_pending_candidate(handle, committed, pending)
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
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                committed, pending, old, value = self._pending_update(handle, layout, allow_staged=True)
                self._check_pending_candidate(handle, committed, pending)
                runtime = layout.parent / 'runtime'
                candidate = value['contract']['version']
                if installation_registry.UPDATE_STAGED in handle.names():
                    self._cancel_staged_update(handle, layout, committed, pending, old, value)
                    return
                with ExitStack() as stack:
                    parent_fd = installation_paths.open_release_directory(layout.parent)
                    stack.callback(os.close, parent_fd)
                    forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                    stack.callback(os.close, forwarder_fd)
                    runtime_fd = installation_launch._directory(parent_fd, 'runtime')
                    stack.callback(os.close, runtime_fd)
                    versions_fd = installation_launch._directory(runtime_fd, 'versions')
                    stack.callback(os.close, versions_fd)
                    def check_unstarted():
                        self._check_prune_parents(layout, parent_fd, runtime_fd, versions_fd)
                        for name in (candidate, candidate + '.staging'):
                            path = runtime / 'versions' / name
                            try:
                                os.stat(name, dir_fd=versions_fd, follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            except OSError as error:
                                raise InstallationError(f'更新対象を確認できません ({path}): {error}') from error
                            raise InstallationError(f'実体変更済みの更新は取消できません ({path})')
                        if os.readlink('current', dir_fd=runtime_fd) != 'versions/' + old['contract']['version']:
                            raise InstallationError('実体変更済みの更新は取消できません')
                    check_unstarted()
                    self._uninstall_preflight(handle, layout, parent_fd, forwarder_fd, old)
                    installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
                    self._check_pending_candidate(handle, committed, pending)
                    check_unstarted()
                    handle.remove('operation.pending', pending)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_operation.OperationRecordError,
                installation_launch.LaunchError, installation_entry.EntryError,
                installation_settings.SettingsError) as error:
            raise InstallationError(f'更新取消を停止しました: {error}') from error

    def _cancel_staged_update(self, handle, layout, committed, pending, old, value):
        """Discard only a complete, identity-bound unpublished update stage."""
        version = value['contract']['version']
        contract = dict(old['contract'], version=version, entry_files=value['contract']['entry_files'])
        installation_contract.validate_update(old['contract'], contract)
        retained = dict(old['retained'])
        retained[old['contract']['version']] = old['runtime_files']
        expected = dict(old, operation='update', contract=contract, runtime_files=value['runtime_files'],
                        retained=retained, prune=None, uninstall=None,
                        previous={'sha256': installation_operation.previous_digest(committed[0])})
        if version in retained or value != expected:
            raise InstallationError('新版ステージの更新記録が一致しません')
        saved = handle.read(installation_registry.UPDATE_STAGED)
        stage = version + '.staging'
        with ExitStack() as stack:
            parent = installation_paths.open_release_directory(layout.parent)
            stack.callback(os.close, parent)
            forwarder = installation_paths.open_release_directory(layout.forwarder_dir)
            stack.callback(os.close, forwarder)
            runtime = installation_launch._directory(parent, 'runtime')
            stack.callback(os.close, runtime)
            versions = installation_launch._directory(runtime, 'versions')
            stack.callback(os.close, versions)
            staged = installation_launch._directory(versions, stage)
            stack.callback(os.close, staged)
            if saved[0] != _update_stage_record(pending[0], versions, staged):
                raise InstallationError('新版ステージの記録が一致しません')
            expected_versions = {old['contract']['version'], *old['retained'], stage}
            current_info = os.stat('current', dir_fd=runtime, follow_symlinks=False)
            if (set(os.listdir(versions)) != expected_versions
                    or installation_launch._marker(runtime) != {'schema': 1, 'kind': 'isolated-install'}
                    or set(os.listdir(runtime)) != {installation_launch.MARKER, 'versions', 'current'}
                    or not stat.S_ISLNK(current_info.st_mode) or current_info.st_uid != os.getuid()
                    or os.readlink('current', dir_fd=runtime) != 'versions/' + old['contract']['version']):
                raise InstallationError('更新前の本体または版一覧が一致しません')
            for version, files in {**old['retained'], old['contract']['version']: old['runtime_files']}.items():
                if installation_launch._validate_version(versions, version) != files:
                    raise InstallationError('既存の版が変更されました')
            installation_settings.validate_existing(old['config_directory'])
            installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
            self._validate_forwarder(forwarder, old['forwarder'])
            try:
                staged_files = installation_launch._manifest(staged)
            except OSError as error:
                stage_path = layout.parent / 'runtime/versions' / stage
                raise InstallationError(f'更新ステージを確認できません ({stage_path}): {error}') from error
            if staged_files != value['runtime_files']:
                raise InstallationError('新版ステージの内容が一致しません')
            def check(*, stage_present=True):
                self._check_prune_parents(layout, parent, runtime, versions)
                installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder)
                if (handle.names() != {installation_registry.COMMITTED, installation_registry.PENDING,
                                       installation_registry.UPDATE_STAGED}
                        or handle.read(installation_registry.COMMITTED) != committed
                        or handle.read(installation_registry.PENDING) != pending
                        or handle.read(installation_registry.UPDATE_STAGED) != saved
                        or not _same(current_info, os.stat('current', dir_fd=runtime, follow_symlinks=False))
                        or os.readlink('current', dir_fd=runtime) != 'versions/' + old['contract']['version']):
                    raise InstallationError('新版ステージの取消中に状態が変更されました')
                if stage_present:
                    if not _same(os.fstat(staged), os.stat(stage, dir_fd=versions, follow_symlinks=False)):
                        raise InstallationError('新版ステージが置換されました')
                elif stage in os.listdir(versions):
                    raise InstallationError('削除済みステージに新しい項目があります')
                self._check_pending_candidate(handle, committed, pending)
            check()
            self._remove_entry_tree(versions, value['runtime_files'], check, root_name=stage)
            check(stage_present=False)
            handle.remove(installation_registry.UPDATE_STAGED, saved)
            self._check_pending_candidate(handle, committed, pending)
            installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                           old['contract']['version'], old['runtime_files'])
            self._validate_retained(layout, old)
            installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
            self._validate_forwarder(forwarder, old['forwarder'])
            handle.remove(installation_registry.PENDING, pending)

    def finalize_committed_cleanup(self):
        """Explicitly remove only the duplicate pending record after commit.

        This is intentionally not folded into update, prune, launch, or
        diagnosis.  A failed cleanup must remain visible and must never make a
        later operation guess whether publication happened.
        """
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                if handle.names() != {installation_registry.PENDING, installation_registry.COMMITTED}:
                    raise InstallationError('確定後の後処理対象ではありません')
                committed = handle.read(installation_registry.COMMITTED)
                pending = handle.read(installation_registry.PENDING)
                if pending[0] != committed[0]:
                    raise InstallationError('未完了記録と確定記録の来歴を確認できません')
                record = installation_operation.parse(committed[0], parent=layout.parent,
                                                      forwarder_dir=layout.forwarder_dir)
                parent_fd = installation_paths.open_release_directory(layout.parent)
                forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                try:
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
                    installation_launch.validate_install_candidate(
                        layout.parent / 'runtime', record['contract']['version'], record['runtime_files'])
                    self._validate_retained(layout, record)
                    self._validate_forwarder(forwarder_fd, record['forwarder'])
                    installation_paths.verify_release_directory_path(layout.parent, parent_fd)
                    installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
                    if (handle.read(installation_registry.COMMITTED) != committed
                            or handle.read(installation_registry.PENDING) != pending):
                        raise InstallationError('後処理中に操作記録が変更されました')
                    self._check_pending_candidate(handle, committed, pending)
                    handle.finalize_committed_cleanup()
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError, installation_paths.InstallationPathError,
                installation_launch.LaunchError, installation_entry.EntryError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'確定後の後処理を停止しました: {error}') from error

    def resume_published_update(self):
        """Explicitly commit a fully published update left before record commit."""
        layout = installation_paths.release_layout()
        try:
            with installation_registry.acquire(mime_recovery=True) as handle:
                self._verify_menu(handle)
                committed, pending, old, value = self._pending_update(handle, layout)
                self._check_pending_candidate(handle, committed, pending)
                parent_fd = installation_paths.open_release_directory(layout.parent)
                forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
                try:
                    installation_entry.validate_recorded_entry(layout.parent / 'entry', value['contract'])
                    self._validate_forwarder(forwarder_fd, value['forwarder'])
                    installation_launch.validate_install_candidate(
                        layout.parent / 'runtime', value['contract']['version'], value['runtime_files'])
                    self._validate_retained(layout, value)
                    installation_paths.verify_release_directory_path(layout.parent, parent_fd)
                    if handle.read('operation.committed') != committed or handle.read('operation.pending') != pending:
                        raise InstallationError('操作記録が変更されました')
                    self._check_pending_candidate(handle, committed, pending)
                    handle.commit_staged(pending, committed)
                finally:
                    os.close(forwarder_fd)
                    os.close(parent_fd)
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_operation.OperationRecordError) as error:
            raise InstallationError(f'更新再開を停止しました: {error}') from error

    def _pending_update(self, handle, layout, *, allow_staged=False):
        names = {installation_registry.COMMITTED, installation_registry.PENDING}
        if handle.names() != names and not (allow_staged and handle.names() == names | {installation_registry.UPDATE_STAGED}):
            raise InstallationError('更新再開または取消の対象ではありません')
        committed = handle.read('operation.committed')
        pending = handle.read('operation.pending')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        value = installation_operation.parse(pending[0], parent=layout.parent,
                                             forwarder_dir=layout.forwarder_dir)
        if (value['operation'] != 'update' or value['previous'] != {
                'sha256': installation_operation.previous_digest(committed[0])}
                or value['mime_recovery'] != old['mime_recovery']):
            raise InstallationError('更新操作記録の前後関係が不正です')
        return committed, pending, old, value

    def _check_pending_candidate(self, handle, committed, pending):
        """Validate candidate records while an installation operation is pending."""
        import mime_recovery
        names = handle.mime_names()
        layout = installation_paths.release_layout()
        record = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        if not names:
            reference = record['mime_recovery']
            if (reference is not None and (reference['schema'], reference.get('phase')) not in
                    ((3, 'restored'), (6, 'settings-restored'))):
                raise InstallationError('参照されたMIME復旧記録がありません')
            return
        snapshots = {name: handle.read(name) for name in names}
        class PreviousView:
            def __getattr__(self, name):
                return getattr(handle, name)
            def names(self):
                current = handle.names()
                if (current in ({installation_registry.COMMITTED, installation_registry.PENDING},
                                {installation_registry.COMMITTED, installation_registry.PENDING,
                                 installation_registry.UPDATE_STAGED})
                        and handle.read(installation_registry.COMMITTED) == committed
                        and handle.read(installation_registry.PENDING) == pending):
                    return {installation_registry.COMMITTED}
                return current
        mime_recovery.validate_for_launch(PreviousView(), _independent=True)
        if handle.mime_names() != names or any(handle.read(name) != item for name, item in snapshots.items()):
            raise InstallationError('操作中に候補の記録が変更されました')

    def _check_guarded_maintenance_layout(self, record):
        """Check the runtime, entry and fixed settings described by a record."""
        layout = installation_paths.release_layout()
        parent_fd = installation_paths.open_release_directory(layout.parent)
        try:
            forwarder_fd = installation_paths.open_release_directory(layout.forwarder_dir)
            try:
                installation_settings.validate_existing(record['config_directory'])
                installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
                installation_launch.validate_install_candidate(layout.parent / 'runtime',
                    record['contract']['version'], record['runtime_files'])
                self._validate_retained(layout, record)
                self._validate_forwarder(forwarder_fd, record['forwarder'])
                installation_paths.verify_release_directory_path(layout.parent, parent_fd)
                installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
            finally:
                os.close(forwarder_fd)
        finally:
            os.close(parent_fd)

    def _observe_guarded_maintenance_pending_runtime(self, handle, *, _repeat=False):
        """Inspect the published candidate while the old record remains committed."""
        import mime_recovery
        observe = (mime_recovery._resume_repeat_maintenance_observation if _repeat else
                   mime_recovery._resume_guarded_maintenance_observation)
        evidence = observe(handle, independent=True)
        pending = handle.read(installation_registry.PENDING)
        layout = installation_paths.release_layout()
        record = installation_operation.parse(pending[0], parent=layout.parent,
                                              forwarder_dir=layout.forwarder_dir)
        self._check_guarded_maintenance_layout(record)
        if (handle.read(installation_registry.PENDING) != pending
                or observe(handle, independent=True) != evidence):
            raise InstallationError('保守予定の配置観測中に記録が変更されました')
        return evidence['operation']

    def _observe_guarded_maintenance_runtime(self, handle, *, _repeat=False):
        """Inspect a published guarded maintenance state without authorizing recovery."""
        import mime_recovery
        kind = mime_recovery._observe_guarded_maintenance_committed(handle, _repeat=_repeat)
        layout = installation_paths.release_layout()
        committed = handle.read(installation_registry.COMMITTED)
        record = installation_operation.parse(committed[0], parent=layout.parent,
                                              forwarder_dir=layout.forwarder_dir)
        self._check_guarded_maintenance_layout(record)
        if (handle.read(installation_registry.COMMITTED) != committed
                or mime_recovery._observe_guarded_maintenance_committed(handle, _repeat=_repeat) != kind):
            raise InstallationError('保守後の配置観測中に記録が変更されました')
        return kind

    def _validate_first_rearmed_maintenance(self, handle, names):
        """Allow only a checked first maintenance over a schema-1 rearm anchor."""
        import mime_recovery
        anchors = names & installation_registry.MIME_GUARD_ANCHORS
        if not anchors:
            return False
        if len(anchors) != 1 or installation_registry.MIME_GUARD_MAINTENANCE_SOURCE in names:
            raise InstallationError('反復保守後の再利用候補には未対応です')
        _, anchor = mime_recovery._validate_guarded_candidate_anchor(handle, next(iter(anchors)))
        if anchor.get('schema') != 1:
            raise InstallationError('反復保守後の再利用候補には未対応です')
        return True

    def _is_first_repeat_maintenance(self, handle, names):
        """Recognize only a checked schema-2 anchor before its next maintenance."""
        import mime_recovery
        anchors = names & installation_registry.MIME_GUARD_ANCHORS
        if len(anchors) != 1:
            return False
        _, anchor = mime_recovery._validate_guarded_candidate_anchor(handle, next(iter(anchors)))
        if anchor.get('schema') != 2:
            return False
        if (installation_registry.MIME_GUARD_MAINTENANCE_SOURCE not in anchor['base_records']
                or installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE in names
                or installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION in names
                or installation_registry.MIME_REPEAT_MAINTENANCE_REBIND in names):
            raise InstallationError('反復保守の開始状態を確認できません')
        return True

    def _observe_active_default_maintenance_runtime(self, handle):
        """Inspect both the active-default records and the published layout, read-only."""
        import mime_recovery
        kind = mime_recovery._observe_active_default_maintenance_committed(handle)
        layout = installation_paths.release_layout()
        committed = handle.read(installation_registry.COMMITTED)
        record = installation_operation.parse(committed[0], parent=layout.parent,
                                              forwarder_dir=layout.forwarder_dir)
        self._check_guarded_maintenance_layout(record)
        if (handle.read(installation_registry.COMMITTED) != committed
                or mime_recovery._observe_active_default_maintenance_committed(handle) != kind):
            raise InstallationError('既定変更中の保守後配置の観測中に記録が変更されました')
        return kind

    def _plan_guarded_maintenance_anchor(self, handle):
        """Describe an initial post-maintenance anchor; this does not authorize publication."""
        import mime_recovery
        if handle.names() != {installation_registry.COMMITTED}:
            raise InstallationError('保守後の後処理が未完了です')
        marker = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        source = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
        names = handle.mime_names()
        if names & installation_registry.MIME_GUARD_ANCHORS:
            raise InstallationError('再利用済み候補の保守後結合には未対応です')
        kind = self._observe_guarded_maintenance_runtime(handle)
        committed = handle.read(installation_registry.COMMITTED)
        evidence_raw, evidence = mime_recovery._load_json(handle, marker)
        base = names - {marker}
        records = {name: handle.read(name) for name in base}
        _, _, prepared = mime_recovery._prepared(handle)
        config = mime_recovery._open_target(prepared['target_directory'])
        try:
            mime_recovery._check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            identity = mime_recovery._file_identity(config)
        finally:
            os.close(config)
        anchor = {'schema': 2, 'kind': 'guarded-candidate-anchor',
                  'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                  'base_records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                   for name, item in records.items()},
                  'target_identity': identity, 'origin_identity': evidence['committed']['identity']}
        if (source not in base or handle.names() != {installation_registry.COMMITTED}
                or handle.mime_names() != names or handle.read(marker) != evidence_raw
                or handle.read(installation_registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())
                or self._observe_guarded_maintenance_runtime(handle) != kind):
            raise InstallationError('保守後の候補結合案の観測中に状態が変更されました')
        return {'operation': kind, 'authorizes_write': False, 'anchor': anchor}

    def _plan_rearmed_maintenance_anchor(self, handle):
        """Describe a first post-maintenance successor to a schema-1 anchor, read-only."""
        import mime_recovery
        if handle.names() != {installation_registry.COMMITTED}:
            raise InstallationError('保守後の後処理が未完了です')
        marker = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        source = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
        names = handle.mime_names()
        anchors = names & installation_registry.MIME_GUARD_ANCHORS
        if len(anchors) != 1:
            raise InstallationError('保守前の再利用記録が一つではありません')
        old_name = next(iter(anchors))
        old_raw, old_anchor = mime_recovery._load_json(handle, old_name)
        if not isinstance(old_anchor, dict) or old_anchor.get('schema') != 1:
            raise InstallationError('反復保守後の再利用記録には未対応です')
        kind = self._observe_guarded_maintenance_runtime(handle)
        committed = handle.read(installation_registry.COMMITTED)
        evidence_raw, evidence = mime_recovery._load_json(handle, marker)
        base = names - {marker, old_name}
        records = {name: handle.read(name) for name in base}
        if set(old_anchor.get('base_records', {})) != base - {source}:
            raise InstallationError('保守前の再利用元記録が一致しません')
        _, _, prepared = mime_recovery._prepared(handle)
        config = mime_recovery._open_target(prepared['target_directory'])
        try:
            mime_recovery._check_parent(config, prepared)
            installation_paths.verify_xdg_directory_path(prepared['target_directory'], config)
            identity = mime_recovery._file_identity(config)
        finally:
            os.close(config)
        anchor = {'schema': 2, 'kind': 'guarded-candidate-anchor',
                  'committed': {'sha256': hashlib.sha256(committed[0]).hexdigest(), 'identity': committed[1]},
                  'base_records': {name: {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
                                   for name, item in records.items()},
                  'target_identity': identity, 'origin_identity': evidence['committed']['identity']}
        successor = (installation_registry.MIME_GUARD_ANCHOR_B if old_name == installation_registry.MIME_GUARD_ANCHOR_A
                     else installation_registry.MIME_GUARD_ANCHOR_A)
        if (source not in base or identity != old_anchor['target_identity']
                or handle.mime_names() != names or handle.read(marker) != evidence_raw
                or handle.read(old_name) != old_raw or handle.read(installation_registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())
                or self._observe_guarded_maintenance_runtime(handle) != kind):
            raise InstallationError('保守後の再利用結合案の観測中に状態が変更されました')
        return {'operation': kind, 'authorizes_write': False, 'old_anchor': old_name,
                'successor': successor, 'anchor': anchor}

    def _plan_repeat_maintenance_anchor(self, handle):
        """Describe a two-transition anchor without creating it or authorizing cleanup."""
        import mime_recovery
        marker = installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
        previous = installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE
        origin = installation_registry.MIME_GUARD_MAINTENANCE_SOURCE
        if handle.names() != {installation_registry.COMMITTED}:
            raise InstallationError('反復保守後の操作記録が未完成です')
        names = handle.mime_names()
        anchors = names & installation_registry.MIME_GUARD_ANCHORS
        if len(anchors) != 1 or not {marker, previous, origin} <= names:
            raise InstallationError('反復保守後の来歴記録が不足しています')
        old_name = next(iter(anchors))
        old_raw, old_anchor = mime_recovery._load_json(handle, old_name)
        if (not isinstance(old_anchor, dict) or old_anchor.get('schema') != 2
                or origin not in old_anchor.get('base_records', {})):
            raise InstallationError('反復保守前の候補記録を確認できません')
        kind = self._observe_guarded_maintenance_runtime(handle, _repeat=True)
        committed = handle.read(installation_registry.COMMITTED)
        observed = handle.read(marker)
        base = names - {marker, old_name}
        records = {name: handle.read(name) for name in base}
        layout = installation_paths.release_layout()
        installation_operation.observe_maintenance_transition(
            records[origin][0], records[previous][0], parent=layout.parent,
            forwarder_dir=layout.forwarder_dir)
        installation_operation.observe_maintenance_transition(
            records[previous][0], committed[0], parent=layout.parent,
            forwarder_dir=layout.forwarder_dir)
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        anchor = {'schema': 3, 'kind': 'guarded-candidate-anchor',
                  'committed': reference(committed),
                  'base_records': {name: reference(item) for name, item in records.items()},
                  'target_identity': old_anchor['target_identity'],
                  'origin_identity': old_anchor['origin_identity'], 'previous_source': previous}
        if len(mime_recovery._json(anchor)) > installation_registry.MAX_RECORD_BYTES:
            raise InstallationError('反復保守の候補結合案が上限を超えています')
        if (handle.names() != {installation_registry.COMMITTED} or handle.mime_names() != names
                or handle.read(marker) != observed or handle.read(old_name) != old_raw
                or handle.read(installation_registry.COMMITTED) != committed
                or any(handle.read(name) != item for name, item in records.items())
                or self._observe_guarded_maintenance_runtime(handle, _repeat=True) != kind):
            raise InstallationError('反復保守後の候補結合案の観測中に状態が変更されました')
        successor = (installation_registry.MIME_GUARD_ANCHOR_B
                     if old_name == installation_registry.MIME_GUARD_ANCHOR_A
                     else installation_registry.MIME_GUARD_ANCHOR_A)
        return {'operation': kind, 'authorizes_write': False, 'old_anchor': old_name,
                'successor': successor, 'anchor': anchor}

    def _stage_repeat_maintenance_rebind(self, handle):
        """Stage an experimental two-transition anchor and authenticated cleanup."""
        import mime_recovery
        staged = installation_registry.MIME_REPEAT_MAINTENANCE_REBIND
        observation = installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
        if staged in handle.mime_names():
            return self._resume_repeat_maintenance_rebind(handle)
        plan = self._plan_repeat_maintenance_anchor(handle)
        old, observed = handle.read(plan['old_anchor']), handle.read(observation)
        handle.create(plan['successor'], mime_recovery._json(plan['anchor']))
        successor = handle.read(plan['successor'])
        if (successor[0] != mime_recovery._json(plan['anchor'])
                or mime_recovery._validate_two_maintenance_anchor_plan(handle, plan['anchor']) != 'applied'):
            raise InstallationError('反復保守後の候補結合案を検証できません')
        class OriginalView:
            def __getattr__(self, name):
                return getattr(handle, name)
            def mime_names(self):
                return handle.mime_names() - {plan['successor']}
        if (self._plan_repeat_maintenance_anchor(OriginalView()) != plan
                or handle.read(plan['old_anchor']) != old or handle.read(observation) != observed
                or handle.read(plan['successor']) != successor):
            raise InstallationError('反復保守の候補結合前に状態が変更されました')
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        value = {'schema': 1, 'kind': 'repeat-maintenance-rebind', 'authorizes_cleanup': True,
                 'operation': plan['operation'], 'old_name': plan['old_anchor'], 'old': reference(old),
                 'successor_name': plan['successor'], 'successor': reference(successor),
                 'observation': reference(observed)}
        handle.create(staged, mime_recovery._json(value))
        return self._resume_repeat_maintenance_rebind(handle)

    def _resume_repeat_maintenance_rebind(self, handle):
        """Finish only the ordered cleanup authenticated by the experimental marker."""
        import mime_recovery
        staged = installation_registry.MIME_REPEAT_MAINTENANCE_REBIND
        observation = installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION
        if (not mime_recovery.ALLOW_GUARD_EXPERIMENT or not handle.exclusive
                or not handle.mime_recovery or not handle.mime_merge_recovery):
            raise InstallationError('反復保守の候補結合実験は利用できません')
        raw, value = mime_recovery._load_json(handle, staged)
        fields = {'schema', 'kind', 'authorizes_cleanup', 'operation', 'old_name', 'old',
                  'successor_name', 'successor', 'observation'}
        if (not isinstance(value, dict) or set(value) != fields or type(value['schema']) is not int
                or value['schema'] != 1 or value['kind'] != 'repeat-maintenance-rebind'
                or value['authorizes_cleanup'] is not True or value['operation'] not in ('update', 'prune')
                or not isinstance(value['old_name'], str) or not isinstance(value['successor_name'], str)
                or {value['old_name'], value['successor_name']} != installation_registry.MIME_GUARD_ANCHORS
                or raw[0] != mime_recovery._json(value)):
            raise InstallationError('反復保守の候補結合記録が不正です')
        for field in ('old', 'successor', 'observation'):
            ref = value[field]
            if (not isinstance(ref, dict) or set(ref) != {'sha256', 'identity'}
                    or not isinstance(ref['identity'], list) or len(ref['identity']) != 2
                    or any(type(part) is not int or part < 0 for part in ref['identity'])):
                raise InstallationError('反復保守の候補結合参照が不正です')
            installation_operation._sha256(ref['sha256'], '反復保守の候補結合参照')
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        def verify():
            names = handle.mime_names()
            successor_raw, anchor = mime_recovery._load_json(handle, value['successor_name'])
            committed = handle.read(installation_registry.COMMITTED)
            layout = installation_paths.release_layout()
            record = installation_operation.parse(committed[0], parent=layout.parent,
                                                  forwarder_dir=layout.forwarder_dir)
            old_present, observation_present = value['old_name'] in names, observation in names
            if (not isinstance(anchor, dict) or not isinstance(anchor.get('base_records'), dict)
                    or handle.names() != {installation_registry.COMMITTED} or successor_raw[0] != mime_recovery._json(anchor)
                    or reference(successor_raw) != value['successor'] or record['operation'] != value['operation']
                    or handle.read(staged) != raw or (old_present and not observation_present)
                    or names - {staged, value['successor_name'], value['old_name'], observation}
                       != set(anchor.get('base_records', {}))):
                raise InstallationError('反復保守の候補結合状態が一致しません')
            if old_present and reference(handle.read(value['old_name'])) != value['old']:
                raise InstallationError('以前の候補記録が変更されました')
            if observation_present and reference(handle.read(observation)) != value['observation']:
                raise InstallationError('反復保守の観測記録が変更されました')
            if old_present:
                class OriginalView:
                    def __getattr__(self, name):
                        return getattr(handle, name)
                    def mime_names(self):
                        return handle.mime_names() - {staged, value['successor_name']}
                plan = self._plan_repeat_maintenance_anchor(OriginalView())
                if plan['anchor'] != anchor or plan['operation'] != value['operation']:
                    raise InstallationError('反復保守の候補結合案が一致しません')
            if mime_recovery._validate_two_maintenance_anchor_plan(handle, anchor) != 'applied':
                raise InstallationError('反復保守後の候補を検証できません')
            self._check_guarded_maintenance_layout(record)
            if (handle.mime_names() != names or handle.read(staged) != raw
                    or handle.read(installation_registry.COMMITTED) != committed
                    or handle.read(value['successor_name']) != successor_raw
                    or (old_present and reference(handle.read(value['old_name'])) != value['old'])
                    or (observation_present and reference(handle.read(observation)) != value['observation'])):
                raise InstallationError('反復保守の候補結合の確認中に記録が変更されました')
            return old_present, observation_present
        old_present, _ = verify()
        if old_present:
            os.unlink(value['old_name'], dir_fd=handle.registry)
            os.fsync(handle.registry)
        _, observation_present = verify()
        if observation_present:
            os.unlink(observation, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify() != (False, False):
            raise InstallationError('反復保守前の候補記録が残っています')
        os.unlink(staged, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
        successor_raw, anchor = mime_recovery._load_json(handle, value['successor_name'])
        if (handle.mime_names() != set(anchor['base_records']) | {value['successor_name']}
                or reference(successor_raw) != value['successor']
                or mime_recovery._validate_two_maintenance_anchor_plan(handle, anchor) != 'applied'):
            raise InstallationError('反復保守後の候補記録が一致しません')
        return value['operation']

    def _stage_rearmed_maintenance_rebind(self, handle):
        """Stage test-only ordered cleanup after authenticating both anchors."""
        import mime_recovery
        staged = installation_registry.MIME_REARMED_MAINTENANCE_REBIND
        observation = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        if staged in handle.mime_names():
            return self._resume_rearmed_maintenance_rebind(handle)
        plan = self._plan_rearmed_maintenance_anchor(handle)
        old = handle.read(plan['old_anchor'])
        observed = handle.read(observation)
        handle.create(plan['successor'], mime_recovery._json(plan['anchor']))
        successor = handle.read(plan['successor'])
        mime_recovery._validate_guarded_candidate_anchor(handle, plan['successor'])
        class OriginalView:
            def __getattr__(self, name):
                return getattr(handle, name)
            def mime_names(self):
                return handle.mime_names() - {plan['successor']}
        if (self._plan_rearmed_maintenance_anchor(OriginalView()) != plan
                or handle.read(plan['old_anchor']) != old or handle.read(observation) != observed
                or handle.read(plan['successor']) != successor):
            raise InstallationError('保守後の再利用結合前に状態が変更されました')
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        value = {'schema': 1, 'kind': 'rearmed-maintenance-rebind', 'authorizes_cleanup': True,
                 'operation': plan['operation'], 'old_name': plan['old_anchor'], 'old': reference(old),
                 'successor_name': plan['successor'], 'successor': reference(successor),
                 'observation': reference(observed)}
        handle.create(staged, mime_recovery._json(value))
        return self._resume_rearmed_maintenance_rebind(handle)

    def _resume_rearmed_maintenance_rebind(self, handle):
        """Finish only cleanup authenticated by a new, independently checked anchor."""
        import mime_recovery
        staged = installation_registry.MIME_REARMED_MAINTENANCE_REBIND
        observation = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        if (not mime_recovery.ALLOW_GUARD_EXPERIMENT or not handle.exclusive
                or not handle.mime_recovery or not handle.mime_merge_recovery):
            raise InstallationError('再利用候補の保守結合実験は利用できません')
        raw, value = mime_recovery._load_json(handle, staged)
        fields = {'schema', 'kind', 'authorizes_cleanup', 'operation', 'old_name', 'old',
                  'successor_name', 'successor', 'observation'}
        if (not isinstance(value, dict) or set(value) != fields or type(value['schema']) is not int
                or value['schema'] != 1 or value['kind'] != 'rearmed-maintenance-rebind'
                or value['authorizes_cleanup'] is not True or value['operation'] not in ('update', 'prune')
                or not isinstance(value['old_name'], str) or not isinstance(value['successor_name'], str)
                or {value['old_name'], value['successor_name']} != installation_registry.MIME_GUARD_ANCHORS
                or raw[0] != mime_recovery._json(value)):
            raise InstallationError('再利用候補の保守結合記録が不正です')
        for field in ('old', 'successor', 'observation'):
            ref = value[field]
            if (not isinstance(ref, dict) or set(ref) != {'sha256', 'identity'}
                    or not isinstance(ref['identity'], list) or len(ref['identity']) != 2
                    or any(type(part) is not int or part < 0 for part in ref['identity'])):
                raise InstallationError('再利用候補の保守結合参照が不正です')
            installation_operation._sha256(ref['sha256'], '再利用候補の保守結合参照')
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        def verify():
            names = handle.mime_names()
            successor_raw, anchor = mime_recovery._validate_guarded_candidate_anchor(handle, value['successor_name'])
            committed = handle.read(installation_registry.COMMITTED)
            layout = installation_paths.release_layout()
            record = installation_operation.parse(committed[0], parent=layout.parent,
                                                  forwarder_dir=layout.forwarder_dir)
            old_present, observation_present = value['old_name'] in names, observation in names
            if (handle.names() != {installation_registry.COMMITTED} or anchor.get('schema') != 2
                    or reference(successor_raw) != value['successor'] or record['operation'] != value['operation']
                    or handle.read(staged) != raw or (old_present and not observation_present)
                    or names - {staged, value['successor_name'], value['old_name'], observation}
                       != set(anchor['base_records'])):
                raise InstallationError('再利用候補の保守結合状態が一致しません')
            if old_present and reference(handle.read(value['old_name'])) != value['old']:
                raise InstallationError('以前の再利用記録が変更されました')
            if observation_present and reference(handle.read(observation)) != value['observation']:
                raise InstallationError('保守観測記録が変更されました')
            if old_present:
                class OriginalView:
                    def __getattr__(self, name):
                        return getattr(handle, name)
                    def mime_names(self):
                        return handle.mime_names() - {staged, value['successor_name']}
                plan = self._plan_rearmed_maintenance_anchor(OriginalView())
                if plan['anchor'] != anchor or plan['operation'] != value['operation']:
                    raise InstallationError('再利用結合案が一致しません')
            self._check_guarded_maintenance_layout(record)
            if (handle.mime_names() != names or handle.read(staged) != raw
                    or handle.read(installation_registry.COMMITTED) != committed
                    or mime_recovery._validate_guarded_candidate_anchor(handle, value['successor_name'])
                       != (successor_raw, anchor)
                    or (old_present and reference(handle.read(value['old_name'])) != value['old'])
                    or (observation_present and reference(handle.read(observation)) != value['observation'])):
                raise InstallationError('再利用結合の確認中に記録が変更されました')
            return old_present, observation_present
        old_present, _ = verify()
        if old_present:
            os.unlink(value['old_name'], dir_fd=handle.registry)
            os.fsync(handle.registry)
        _, observation_present = verify()
        if observation_present:
            os.unlink(observation, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify() != (False, False):
            raise InstallationError('保守前の再利用記録が残っています')
        os.unlink(staged, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
        if mime_recovery._observe_guarded_candidate_base(handle) != 'applied':
            raise InstallationError('保守後の再利用候補を確認できません')
        return value['operation']

    def _stage_guarded_maintenance_rebind(self, handle):
        """Publish a test-only anchor and record permission for ordered cleanup."""
        import mime_recovery
        marker = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        staged = installation_registry.MIME_GUARD_MAINTENANCE_REBIND
        anchor_name = installation_registry.MIME_GUARD_ANCHOR_A
        if staged in handle.mime_names():
            return self._resume_guarded_maintenance_rebind(handle)
        plan = self._plan_guarded_maintenance_anchor(handle)
        marker_raw = handle.read(marker)
        handle.create(anchor_name, mime_recovery._json(plan['anchor']))
        anchor_raw = handle.read(anchor_name)
        mime_recovery._validate_guarded_candidate_anchor(handle, anchor_name)
        class OriginalView:
            def __getattr__(self, name):
                return getattr(handle, name)
            def mime_names(self):
                return handle.mime_names() - {anchor_name}
        if (self._plan_guarded_maintenance_anchor(OriginalView()) != plan
                or handle.read(anchor_name) != anchor_raw or handle.read(marker) != marker_raw):
            raise InstallationError('保守後の候補結合前に状態が変更されました')
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        value = {'schema': 1, 'kind': 'guarded-maintenance-rebind', 'authorizes_cleanup': True,
                 'operation': plan['operation'], 'anchor_name': anchor_name,
                 'anchor': reference(anchor_raw), 'observation': reference(marker_raw)}
        handle.create(staged, mime_recovery._json(value))
        return self._resume_guarded_maintenance_rebind(handle)

    def _resume_guarded_maintenance_rebind(self, handle):
        """Finish test-only cleanup only for the authenticated successor anchor."""
        import mime_recovery
        marker = installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION
        staged = installation_registry.MIME_GUARD_MAINTENANCE_REBIND
        if (not mime_recovery.ALLOW_GUARD_EXPERIMENT or not handle.exclusive
                or not handle.mime_recovery or not handle.mime_merge_recovery):
            raise InstallationError('保守後の候補結合実験は利用できません')
        raw, value = mime_recovery._load_json(handle, staged)
        if (not isinstance(value, dict)
                or set(value) != {'schema', 'kind', 'authorizes_cleanup', 'operation',
                                  'anchor_name', 'anchor', 'observation'}
                or type(value['schema']) is not int or value['schema'] != 1
                or value['kind'] != 'guarded-maintenance-rebind' or value['authorizes_cleanup'] is not True
                or value['operation'] not in ('update', 'prune')
                or value['anchor_name'] != installation_registry.MIME_GUARD_ANCHOR_A
                or raw[0] != mime_recovery._json(value)):
            raise InstallationError('保守後の候補結合記録が不正です')
        for field in ('anchor', 'observation'):
            ref = value[field]
            if (not isinstance(ref, dict) or set(ref) != {'sha256', 'identity'}
                    or not isinstance(ref['identity'], list) or len(ref['identity']) != 2
                    or any(type(part) is not int or part < 0 for part in ref['identity'])):
                raise InstallationError('保守後の候補結合参照が不正です')
            try:
                installation_operation._sha256(ref['sha256'], '保守後の候補結合参照')
            except installation_operation.OperationRecordError as error:
                raise InstallationError('保守後の候補結合参照が不正です') from error
        anchor_name = value['anchor_name']
        def reference(item):
            return {'sha256': hashlib.sha256(item[0]).hexdigest(), 'identity': item[1]}
        def verify():
            names = handle.mime_names()
            anchor_raw, anchor = mime_recovery._validate_guarded_candidate_anchor(handle, anchor_name)
            layout = installation_paths.release_layout()
            committed = handle.read(installation_registry.COMMITTED)
            record = installation_operation.parse(committed[0], parent=layout.parent,
                                                  forwarder_dir=layout.forwarder_dir)
            if (anchor.get('schema') != 2 or reference(anchor_raw) != value['anchor']
                    or record['operation'] != value['operation']
                    or handle.names() != {installation_registry.COMMITTED}
                    or handle.read(staged) != raw
                    or names - {marker, staged, anchor_name} != set(anchor['base_records'])):
                raise InstallationError('保守後の候補結合状態が一致しません')
            present = marker in names
            if present:
                marker_raw = handle.read(marker)
                if reference(marker_raw) != value['observation']:
                    raise InstallationError('保守後の観測記録が変更されました')
                class OriginalView:
                    def __getattr__(self, name):
                        return getattr(handle, name)
                    def mime_names(self):
                        return handle.mime_names() - {anchor_name, staged}
                if self._observe_guarded_maintenance_runtime(OriginalView()) != value['operation']:
                    raise InstallationError('保守後の配置が一致しません')
            if handle.mime_names() != names or handle.read(staged) != raw:
                raise InstallationError('保守後の候補結合の確認中に状態が変更されました')
            return present
        if verify():
            os.unlink(marker, dir_fd=handle.registry)
            os.fsync(handle.registry)
        if verify():
            raise InstallationError('保守後の観測記録が残っています')
        os.unlink(staged, dir_fd=handle.registry)
        os.fsync(handle.registry)
        handle.validate()
        if mime_recovery._observe_guarded_candidate_base(handle) != 'applied':
            raise InstallationError('保守後の候補結合を確認できません')
        return value['operation']

    def _resume_guarded_maintenance_experiment(self):
        """Resume selected published guarded maintenance states in isolation only."""
        import mime_recovery
        if not mime_recovery.ALLOW_GUARD_EXPERIMENT:
            raise InstallationError('保護付き候補の保守再開実験は利用できません')
        try:
            with installation_registry.acquire(mime_recovery=True, mime_merge_recovery=True) as handle:
                self._verify_menu(handle)
                names = handle.mime_names()
                if installation_registry.MIME_REPEAT_MAINTENANCE_REBIND in names:
                    return self._resume_repeat_maintenance_rebind(handle)
                if installation_registry.MIME_REARMED_MAINTENANCE_REBIND in names:
                    return self._resume_rearmed_maintenance_rebind(handle)
                if installation_registry.MIME_GUARD_MAINTENANCE_REBIND in names:
                    return self._resume_guarded_maintenance_rebind(handle)
                anchors = names & installation_registry.MIME_GUARD_ANCHORS
                if len(anchors) > 1:
                    raise InstallationError('記録前の候補結合があるため保全停止します')
                repeat = False
                if anchors:
                    _, anchor = mime_recovery._load_json(handle, next(iter(anchors)))
                    repeat = isinstance(anchor, dict) and anchor.get('schema') == 2
                marker = (installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION if repeat else
                          installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)
                operations = handle.names()
                if operations == {installation_registry.COMMITTED, installation_registry.PENDING}:
                    committed = handle.read(installation_registry.COMMITTED)
                    pending = handle.read(installation_registry.PENDING)
                    if committed[0] == pending[0]:
                        if marker not in names:
                            raise InstallationError('再開可能な保守観測記録がありません')
                        kind = self._observe_guarded_maintenance_runtime(handle, _repeat=repeat)
                        handle.finalize_committed_cleanup()
                    else:
                        layout = installation_paths.release_layout()
                        old = installation_operation.parse(committed[0], parent=layout.parent,
                                                           forwarder_dir=layout.forwarder_dir)
                        try:
                            self._check_guarded_maintenance_layout(old)
                        except (OSError, ValueError, InstallationError, installation_launch.LaunchError,
                                installation_entry.EntryError, installation_paths.InstallationPathError):
                            pass
                        else:
                            return self._cancel_unstarted_guarded_maintenance(handle, _repeat=repeat)
                        if marker not in names:
                            raise InstallationError('再開可能な保守観測記録がありません')
                        kind = self._observe_guarded_maintenance_pending_runtime(handle, _repeat=repeat)
                        if (handle.read(installation_registry.COMMITTED) != committed
                                or handle.read(installation_registry.PENDING) != pending):
                            raise InstallationError('保守再開の操作記録が変更されました')
                        handle.commit_staged(pending, committed)
                elif operations == {installation_registry.COMMITTED}:
                    if marker not in names:
                        raise InstallationError('再開可能な保守観測記録がありません')
                    kind = self._observe_guarded_maintenance_runtime(handle, _repeat=repeat)
                else:
                    raise InstallationError('この保守中断状態は自動再開できません')
                if repeat:
                    rebound = self._stage_repeat_maintenance_rebind(handle)
                elif handle.mime_names() & installation_registry.MIME_GUARD_ANCHORS:
                    rebound = self._stage_rearmed_maintenance_rebind(handle)
                else:
                    rebound = self._stage_guarded_maintenance_rebind(handle)
                if rebound != kind:
                    raise InstallationError('保守後の候補結合が一致しません')
                return kind
        except (OSError, ValueError, installation_registry.RegistryError,
                installation_paths.InstallationPathError, installation_launch.LaunchError,
                installation_entry.EntryError, installation_contract.ContractError,
                installation_operation.OperationRecordError) as error:
            raise InstallationError(f'保護付き候補の保守再開を停止しました: {error}') from error

    def _cancel_unstarted_guarded_maintenance(self, handle, *, _repeat=False):
        """Cancel a recorded operation only when its old layout remains intact."""
        import mime_recovery
        if handle.names() != {installation_registry.COMMITTED, installation_registry.PENDING}:
            raise InstallationError('未着手の保守記録ではありません')
        committed, pending = handle.read(installation_registry.COMMITTED), handle.read(installation_registry.PENDING)
        layout = installation_paths.release_layout()
        old = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        names = handle.mime_names()
        marker = (installation_registry.MIME_REPEAT_MAINTENANCE_OBSERVATION if _repeat else
                  installation_registry.MIME_GUARD_MAINTENANCE_OBSERVATION)
        source = (installation_registry.MIME_REPEAT_MAINTENANCE_SOURCE if _repeat else
                  installation_registry.MIME_GUARD_MAINTENANCE_SOURCE)
        if ((installation_registry.MIME_GUARD_ASSOC_INTENT not in names
             and not installation_registry.MIME_EXPLICIT_RECORDS <= names)
                or (source in names and marker not in names)):
            raise InstallationError('未着手の保守対象を確認できません')
        source_names = names - {source, marker}
        class PreviousView:
            def __getattr__(self, name):
                return getattr(handle, name)
            def names(self):
                return {installation_registry.COMMITTED}
            def mime_names(self):
                return handle.mime_names() - {source, marker}
        if _repeat:
            if not self._is_first_repeat_maintenance(PreviousView(), source_names):
                raise InstallationError('反復保守の取消し元が一致しません')
        else:
            self._validate_first_rearmed_maintenance(PreviousView(), source_names)
        self._check_guarded_maintenance_layout(old)
        if marker in names:
            observe = (mime_recovery._resume_repeat_maintenance_observation if _repeat else
                       mime_recovery._resume_guarded_maintenance_observation)
            cancel = (mime_recovery._cancel_repeat_maintenance_observation if _repeat else
                      mime_recovery._cancel_guarded_maintenance_observation)
            kind = observe(handle)['operation']
            self._check_guarded_maintenance_layout(old)
            cancel(handle)
        else:
            kind = mime_recovery._observe_guarded_maintenance_pending(handle)
        if (handle.read(installation_registry.COMMITTED) != committed
                or handle.read(installation_registry.PENDING) != pending
                or mime_recovery._observe_guarded_maintenance_pending(handle) != kind):
            raise InstallationError('未着手の保守取消し中に記録が変更されました')
        self._check_guarded_maintenance_layout(old)
        handle.remove(installation_registry.PENDING, pending)
        return 'cancel-' + kind

    def _check_prune_parents(self, layout, parent_fd, runtime_fd, versions_fd):
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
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

    def _prune_locked(self, handle, layout, parent_fd, forwarder_fd, version, *, _experimental_guard=False):
        if installation_registry.MIME_NEXT_METADATA in handle.mime_names():
            if _experimental_guard:
                raise InstallationError('未対応のMIME復旧記録があるため旧版整理を停止します')
            import mime_recovery
            prior = installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            if version not in prior['retained'] or version == prior['contract']['version']:
                raise InstallationError('削除対象の保持版がありません')
            installation_entry.validate_recorded_entry(layout.parent / 'entry', prior['contract'])
            installation_launch.validate_install_candidate(layout.parent / 'runtime',
                prior['contract']['version'], prior['runtime_files'])
            self._validate_retained(layout, prior)
            self._validate_forwarder(forwarder_fd, prior['forwarder'])
            mime_recovery._bind_rebound_state(handle)
        if handle.names() != {'operation.committed'}:
            raise InstallationError('未完了または不明な操作記録があります')
        mime_names = handle.mime_names()
        mime_records = {name: handle.read(name) for name in mime_names}
        repeat_maintenance = False
        if mime_names:
            import mime_recovery
            expected = installation_registry.MIME_RECORDS | {installation_registry.DESKTOP_PREPARE,
                                                             installation_registry.DESKTOP_METADATA}
            nested = expected | {installation_registry.MIME_DEFAULT_PREPARE, installation_registry.MIME_DEFAULT_APPLIED,
                                 installation_registry.MIME_DEFAULT_METADATA}
            rebound = nested | {installation_registry.MIME_NEXT_METADATA, installation_registry.MIME_DEFAULT_SOURCE}
            if _experimental_guard:
                if ((installation_registry.MIME_GUARD_ASSOC_INTENT not in mime_names
                        and not installation_registry.MIME_EXPLICIT_RECORDS <= mime_names)
                        or mime_recovery._observe_guarded_candidate_base(handle) != 'applied'):
                    raise InstallationError('保護付き候補の旧版整理開始状態に未対応です')
                repeat_maintenance = self._is_first_repeat_maintenance(handle, mime_names)
                if not repeat_maintenance:
                    self._validate_first_rearmed_maintenance(handle, mime_names)
            else:
                if mime_names not in (expected, nested, rebound):
                    raise InstallationError('既定変更または候補復旧中の旧版削除には未対応です')
                mime_recovery.validate_for_launch(handle)
        elif _experimental_guard:
            raise InstallationError('保護付き候補の記録がありません')
        committed = handle.read('operation.committed')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        reference = old['mime_recovery']
        if (not mime_names and reference is not None
                and (reference['schema'], reference.get('phase')) not in ((3, 'restored'), (6, 'settings-restored'))):
            raise InstallationError('参照されたMIME復旧記録がありません')
        if version not in old['retained'] or version == old['contract']['version']:
            raise InstallationError('削除対象の保持版がありません')
        installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
        installation_launch.validate_install_candidate(layout.parent / 'runtime', old['contract']['version'],
                                                       old['runtime_files'])
        self._validate_retained(layout, old)
        self._validate_forwarder(forwarder_fd, old['forwarder'])
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        files = old['retained'][version]
        retained = dict(old['retained'])
        del retained[version]
        value = dict(old, operation='prune', retained=retained,
                     prune={'version': version, 'files': files}, uninstall=None,
                     previous={'sha256': installation_operation.previous_digest(committed[0])})
        installation_operation.validate(value, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
        pending = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        handle.create('operation.pending', pending)
        if _experimental_guard:
            if repeat_maintenance:
                mime_recovery._stage_repeat_maintenance_observation(handle)
            else:
                mime_recovery._stage_guarded_maintenance_observation(handle)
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
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        if handle.read('operation.committed') != committed or handle.read('operation.pending')[0] != pending:
            raise InstallationError('操作記録が変更されました')
        if mime_names and _experimental_guard:
            if self._observe_guarded_maintenance_pending_runtime(handle, _repeat=repeat_maintenance) != 'prune':
                raise InstallationError('保護付き候補の旧版整理状態を確認できません')
        elif mime_names:
            class PreviousView:
                def __getattr__(self, name):
                    return getattr(handle, name)
                def names(self):
                    names = handle.names()
                    if (names == {installation_registry.COMMITTED, installation_registry.PENDING}
                            and handle.read(installation_registry.COMMITTED) == committed
                            and handle.read(installation_registry.PENDING)[0] == pending):
                        return {installation_registry.COMMITTED}
                    return names
            if (handle.mime_names() != mime_names
                    or any(handle.read(name) != item for name, item in mime_records.items())):
                raise InstallationError('旧版削除中に候補の記録が変更されました')
            mime_recovery.validate_for_launch(PreviousView(), _independent=True)
        handle.commit_staged(handle.read('operation.pending'), committed)
        if _experimental_guard:
            rebound = (self._stage_repeat_maintenance_rebind(handle) if repeat_maintenance else
                       self._stage_rearmed_maintenance_rebind(handle)
                       if mime_names & installation_registry.MIME_GUARD_ANCHORS
                       else self._stage_guarded_maintenance_rebind(handle))
            if rebound != 'prune':
                raise InstallationError('保護付き候補の旧版整理後処理を確認できません')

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

    def _update_locked(self, handle, layout, parent_fd, forwarder_fd, version, candidate_snapshot,
                       *, _experimental_guard=False):
        if installation_registry.MIME_NEXT_METADATA in handle.mime_names():
            if _experimental_guard:
                raise InstallationError('未対応のMIME復旧記録があるため更新を停止します')
            import mime_recovery
            prior = installation_operation.parse(handle.read(installation_registry.COMMITTED)[0],
                parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            if _candidate_snapshot(self.payload_source, self.entry_source, version) != candidate_snapshot:
                raise InstallationError('配布候補が変更されました')
            _requirements, _runtime_files, entry_files = candidate_snapshot
            candidate = dict(prior['contract'], version=version, entry_files=entry_files)
            installation_contract.validate_update(prior['contract'], candidate)
            if version == prior['contract']['version'] or version in prior['retained']:
                raise InstallationError('既存または保持中の版には更新できません')
            installation_settings.validate_existing(prior['config_directory'])
            installation_entry.validate_recorded_entry(layout.parent / 'entry', prior['contract'])
            installation_launch.validate_install_candidate(layout.parent / 'runtime',
                prior['contract']['version'], prior['runtime_files'])
            self._validate_retained(layout, prior)
            self._validate_forwarder(forwarder_fd, prior['forwarder'])
            mime_recovery._bind_rebound_state(handle)
        if handle.names() != {'operation.committed'}:
            raise InstallationError('未完了または不明な操作記録があります')
        mime_names = handle.mime_names()
        mime_records = {name: handle.read(name) for name in mime_names}
        repeat_maintenance = False
        if mime_names:
            import mime_recovery
            expected = installation_registry.MIME_RECORDS | {installation_registry.DESKTOP_PREPARE,
                                                             installation_registry.DESKTOP_METADATA}
            nested = expected | {installation_registry.MIME_DEFAULT_PREPARE, installation_registry.MIME_DEFAULT_APPLIED,
                                 installation_registry.MIME_DEFAULT_METADATA}
            rebound = nested | {installation_registry.MIME_NEXT_METADATA, installation_registry.MIME_DEFAULT_SOURCE}
            if _experimental_guard:
                if ((installation_registry.MIME_GUARD_ASSOC_INTENT not in mime_names
                        and not installation_registry.MIME_EXPLICIT_RECORDS <= mime_names)
                        or mime_recovery._observe_guarded_candidate_base(handle) != 'applied'):
                    raise InstallationError('保護付き候補の更新開始状態に未対応です')
                repeat_maintenance = self._is_first_repeat_maintenance(handle, mime_names)
                if not repeat_maintenance:
                    self._validate_first_rearmed_maintenance(handle, mime_names)
            else:
                if mime_names not in (expected, nested, rebound):
                    raise InstallationError('既定変更または候補復旧中の更新には未対応です')
                mime_recovery.validate_for_launch(handle)
        elif _experimental_guard:
            raise InstallationError('保護付き候補の記録がありません')
        committed = handle.read('operation.committed')
        old = installation_operation.parse(committed[0], parent=layout.parent,
                                           forwarder_dir=layout.forwarder_dir)
        reference = old['mime_recovery']
        if (not mime_names and reference is not None
                and (reference['schema'], reference.get('phase')) not in ((3, 'restored'), (6, 'settings-restored'))):
            raise InstallationError('参照されたMIME復旧記録がありません')
        if old['operation'] == 'uninstall':
            raise InstallationError('削除済みの配置は更新できません')
        installation_settings.validate_existing(old['config_directory'])
        installation_entry.validate_recorded_entry(layout.parent / 'entry', old['contract'])
        installation_launch.validate_install_candidate(layout.parent / 'runtime',
                                                       old['contract']['version'], old['runtime_files'])
        self._validate_retained(layout, old)
        self._validate_forwarder(forwarder_fd, old['forwarder'])
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        if _candidate_snapshot(self.payload_source, self.entry_source, version) != candidate_snapshot:
            raise InstallationError('配布候補が変更されました')
        _, runtime_files, entry_files = candidate_snapshot
        candidate = dict(old['contract'], version=version, entry_files=entry_files)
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
        if _experimental_guard:
            if repeat_maintenance:
                mime_recovery._stage_repeat_maintenance_observation(handle)
            else:
                mime_recovery._stage_guarded_maintenance_observation(handle)
        runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
        try:
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                stage = version + '.staging'
                if version in os.listdir(versions_fd) or stage in os.listdir(versions_fd):
                    raise InstallationError('新版の配置先を採用できません')
                _copy_candidate(self.payload_source, versions_fd, stage, layout.parent / 'runtime/versions' / stage)
                stage_fd = os.open(stage, _DIR_FLAGS, dir_fd=versions_fd)
                try:
                    stage_record = _update_stage_record(pending, versions_fd, stage_fd)
                    handle.create(installation_registry.UPDATE_STAGED, stage_record)
                    saved_stage = handle.read(installation_registry.UPDATE_STAGED)
                    if (saved_stage[0] != stage_record
                            or not _same(os.fstat(stage_fd), os.stat(stage, dir_fd=versions_fd, follow_symlinks=False))
                            or installation_launch._manifest(stage_fd) != runtime_files):
                        raise InstallationError('新版ステージまたはその記録が変更されました')
                    handle.remove(installation_registry.UPDATE_STAGED, saved_stage)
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
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        if (handle.read('operation.committed') != committed
                or handle.read('operation.pending')[0] != pending):
            raise InstallationError('操作記録が変更されました')
        if mime_names and _experimental_guard:
            if self._observe_guarded_maintenance_pending_runtime(handle, _repeat=repeat_maintenance) != 'update':
                raise InstallationError('保護付き候補の更新状態を確認できません')
        elif mime_names:
            class PreviousView:
                def __getattr__(self, name):
                    return getattr(handle, name)
                def names(self):
                    names = handle.names()
                    if (names == {installation_registry.COMMITTED, installation_registry.PENDING}
                            and handle.read(installation_registry.COMMITTED) == committed
                            and handle.read(installation_registry.PENDING)[0] == pending):
                        return {installation_registry.COMMITTED}
                    return names
            if (handle.mime_names() != mime_names
                    or any(handle.read(name) != item for name, item in mime_records.items())):
                raise InstallationError('更新中に候補の記録が変更されました')
            mime_recovery.validate_for_launch(PreviousView(), _independent=True)
        handle.commit_staged(handle.read('operation.pending'), committed)
        if _experimental_guard:
            rebound = (self._stage_repeat_maintenance_rebind(handle) if repeat_maintenance else
                       self._stage_rearmed_maintenance_rebind(handle)
                       if mime_names & installation_registry.MIME_GUARD_ANCHORS
                       else self._stage_guarded_maintenance_rebind(handle))
            if rebound != 'update':
                raise InstallationError('保護付き候補の更新後処理を確認できません')

    def _install_locked(self, handle, layout, parent_fd, forwarder_fd, version, config_directory,
                        candidate_snapshot, *, candidate_required=False, basic_required=False):
        if handle.names() or handle.mime_names():
            raise InstallationError('既存の操作記録を採用できません')
        managed = ('entry', 'runtime')
        if any(name in os.listdir(parent_fd) for name in managed) or 'dpane' in os.listdir(forwarder_fd):
            raise InstallationError('既存の配置物を採用できません')
        if _candidate_snapshot(self.payload_source, self.entry_source, version) != candidate_snapshot:
            raise InstallationError('配布候補が変更されました')
        _, runtime_files, entry_files = candidate_snapshot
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
        candidate_marker = None
        marker_name = installation_registry.BASIC_PENDING if basic_required else installation_registry.CANDIDATE_PENDING
        if candidate_required or basic_required:
            candidate_marker = (json.dumps({'schema': 1, 'install_sha256': hashlib.sha256(pending).hexdigest()},
                                           sort_keys=True, separators=(',', ':')) + '\n').encode()
            handle.create(marker_name, candidate_marker)
        pending_record = handle.read('operation.pending')
        if pending_record[0] != pending:
            raise InstallationError('初回配置の操作記録が変更されました')
        self._populate_initial_install(handle, layout, parent_fd, forwarder_fd, record,
                                       pending_record, candidate_marker, marker_name=marker_name)

    def _populate_initial_install(self, handle, layout, parent_fd, forwarder_fd, record,
                                  pending, candidate_marker, committed=None, *, entry_placed=False,
                                  marker_name=installation_registry.CANDIDATE_PENDING):
        version = record['contract']['version']
        runtime_files = record['runtime_files']
        contract = record['contract']
        names = {installation_registry.PENDING}
        if candidate_marker is not None:
            names.add(marker_name)
        if committed is not None:
            names.add(installation_registry.COMMITTED)
        if entry_placed:
            names.add(installation_registry.ENTRY_PLACED)
        if (handle.names() != names or handle.mime_names()
                or (committed is not None and handle.read(installation_registry.COMMITTED) != committed)
                or handle.read(installation_registry.PENDING) != pending
                or (candidate_marker is not None and
                    handle.read(marker_name)[0] != candidate_marker)):
            raise InstallationError('初回配置の未完了記録が変更されました')
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        present = {name for name in ('entry', 'runtime') if name in os.listdir(parent_fd)}
        if present != ({'entry'} if entry_placed else set()) or 'dpane' in os.listdir(forwarder_fd):
            raise InstallationError('既存の配置物を採用できません')
        # All creations are exclusive.  Any failure leaves pending plus the
        # actual residue for a later explicit recovery operation.
        if not entry_placed:
            _copy_candidate(self.entry_source, parent_fd, 'entry', layout.parent / 'entry')
        entry_fd = installation_launch._directory(parent_fd, 'entry')
        try:
            entry_info = os.fstat(entry_fd)
            parent_info = os.fstat(parent_fd)
            entry_record = (json.dumps({'schema': 1, 'pending_sha256': hashlib.sha256(pending[0]).hexdigest(),
                                        'parent_identity': [parent_info.st_dev, parent_info.st_ino],
                                        'entry_identity': [entry_info.st_dev, entry_info.st_ino]},
                                       sort_keys=True, separators=(',', ':')) + '\n').encode()
            installation_entry.validate_recorded_entry(layout.parent / 'entry', contract)
            if not _same(entry_info, os.stat('entry', dir_fd=parent_fd, follow_symlinks=False)):
                raise InstallationError('入口ディレクトリが置換されました')
            if candidate_marker is not None:
                if not entry_placed:
                    handle.create(installation_registry.ENTRY_PLACED, entry_record)
                saved_entry = handle.read(installation_registry.ENTRY_PLACED)
                if saved_entry[0] != entry_record:
                    raise InstallationError('入口の配置記録が一致しません')
        finally:
            os.close(entry_fd)
        _write_new(forwarder_fd, 'dpane', _forwarder(layout.parent), 0o700)
        os.mkdir('runtime', 0o700, dir_fd=parent_fd)
        runtime_fd = os.open('runtime', _DIR_FLAGS, dir_fd=parent_fd)
        try:
            marker = json.dumps({'schema': 1, 'kind': 'isolated-install'}, sort_keys=True).encode()
            _write_new(runtime_fd, installation_launch.MARKER, marker, 0o600)
            os.mkdir('versions', 0o700, dir_fd=runtime_fd)
            versions_fd = os.open('versions', _DIR_FLAGS, dir_fd=runtime_fd)
            try:
                _copy_candidate(self.payload_source, versions_fd, version, layout.parent / 'runtime/versions' / version)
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
        installation_paths.verify_release_directory_path(layout.parent, parent_fd)
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder_fd)
        if handle.read('operation.pending') != pending:
            raise InstallationError('操作前記録が変更されました')
        if candidate_marker is not None and handle.read(marker_name)[0] != candidate_marker:
            raise InstallationError('候補登録の未完了記録が変更されました')
        self._validate_forwarder(forwarder_fd, record['forwarder'])
        if committed is not None and handle.read(installation_registry.COMMITTED) != committed:
            raise InstallationError('再配置前の確定記録が変更されました')
        if candidate_marker is not None:
            if (handle.read(installation_registry.ENTRY_PLACED) != saved_entry
                    or not _same(entry_info, os.stat('entry', dir_fd=parent_fd, follow_symlinks=False))):
                raise InstallationError('入口の配置記録または実体が変更されました')
            handle.remove(installation_registry.ENTRY_PLACED, saved_entry)
        handle.commit_staged(pending, committed)
