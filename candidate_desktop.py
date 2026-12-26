"""Fail-closed preparation, validation and publication of a desktop candidate.

The formal installer uses these helpers while holding the installation lock;
an incomplete candidate remains recorded and blocks ordinary launch.
"""
import hashlib
import json
import os
import re
import stat

import candidate_default_probe
import desktop_registration
import installation_entry
import installation_install
import installation_launch
import installation_operation
import installation_paths
import installation_registry as registry
import mime_recovery


class CandidateDesktopError(ValueError):
    pass


def _observe_retired_candidate(directory, candidate_name, retired_name, expected_identity, expected_digest):
    """Observe two possible names of one candidate; never authorize a write.

    The caller must separately validate the durable intent, directory, MIME
    settings and GIO state. Absence of both names is deliberately ambiguous.
    """
    if (not isinstance(candidate_name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.desktop', candidate_name)
            or not isinstance(retired_name, str) or not re.fullmatch(r'\.dpane-retired-[0-9a-f]{32}', retired_name)
            or not isinstance(expected_identity, list) or len(expected_identity) != 3
            or any(type(part) is not int or part < 0 for part in expected_identity)
            or not isinstance(expected_digest, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_digest)):
        raise CandidateDesktopError('候補退避の識別が不正です')

    def read(name):
        try:
            named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        try:
            before = os.fstat(fd)
            stamp = lambda item: (item.st_dev, item.st_ino, item.st_mode, item.st_uid, item.st_gid,
                                  item.st_nlink, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or [before.st_dev, before.st_ino, stat.S_IMODE(before.st_mode)] != expected_identity
                    or before.st_nlink not in (1, 2) or before.st_size > mime_recovery.MAX_BYTES
                    or stamp(named) != stamp(before)):
                raise CandidateDesktopError('候補退避の実体または権限が一致しません')
            data = bytearray()
            while len(data) <= mime_recovery.MAX_BYTES:
                part = os.read(fd, min(65536, mime_recovery.MAX_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            after = os.fstat(fd)
            again = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if (len(data) != before.st_size or len(data) > mime_recovery.MAX_BYTES
                    or hashlib.sha256(data).hexdigest() != expected_digest
                    or stamp(before) != stamp(after) or stamp(after) != stamp(again)):
                raise CandidateDesktopError('候補退避の内容または実体が変更されました')
            return stamp(after)
        finally:
            os.close(fd)
    try:
        candidate, retired = read(candidate_name), read(retired_name)
        if candidate is None and retired is None:
            raise CandidateDesktopError('候補と退避先がともに不在です')
        if candidate is not None and retired is not None:
            if candidate != retired or candidate[5] != 2:
                raise CandidateDesktopError('候補と退避先の実体またはリンク数が一致しません')
            state = 'linked'
        elif candidate is not None:
            if candidate[5] != 1:
                raise CandidateDesktopError('候補に不明なリンクがあります')
            state = 'present'
        else:
            if retired[5] != 1:
                raise CandidateDesktopError('退避先に不明なリンクがあります')
            state = 'retired'
        if read(candidate_name) != candidate or read(retired_name) != retired:
            raise CandidateDesktopError('候補退避の確認中に実体が変更されました')
        return state
    except OSError as error:
        raise CandidateDesktopError(f'候補退避を確認できません: {error}') from error


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _expected(layout):
    return desktop_registration.formal_candidate(layout.forwarder_dir / 'dpane',
        layout.parent / 'runtime/current/icon/window-128.png')


def _observed_record(observed):
    result = dict(observed)
    content = result.pop('config')
    result['config_absent'] = content is None
    result['config_sha256'] = None if content is None else hashlib.sha256(content).hexdigest()
    return result


def _candidate_install_view(handle):
    """Mask only an intact initial-install marker for private candidate work."""
    names = handle.names()
    if registry.CANDIDATE_PENDING not in names:
        return handle
    if names != {registry.COMMITTED, registry.CANDIDATE_PENDING}:
        raise CandidateDesktopError('候補登録の未完了状態が不正です')
    committed = handle.read(registry.COMMITTED)
    marker = handle.read(registry.CANDIDATE_PENDING)
    layout = installation_paths.release_layout()
    record = installation_operation.parse(committed[0], parent=layout.parent, forwarder_dir=layout.forwarder_dir)
    try:
        marker_value = installation_launch._json(marker[0])
    except installation_launch.LaunchError as error:
        raise CandidateDesktopError('候補登録の未完了記録が不正です') from error
    if (not isinstance(marker_value, dict) or type(marker_value.get('schema')) is not int
            or marker[0] != _json(marker_value)):
        raise CandidateDesktopError('候補登録の未完了記録が不正です')
    if marker_value.get('schema') == 1 and set(marker_value) == {'schema', 'install_sha256'}:
        initial_operation, initial_previous = 'install', None
    elif marker_value.get('schema') == 2 and set(marker_value) == {'schema', 'install_sha256', 'previous_sha256'}:
        installation_operation._sha256(marker_value['previous_sha256'], '再配置前の確定記録')
        initial_operation = 'reinstall'
        initial_previous = {'sha256': marker_value['previous_sha256']}
    else:
        raise CandidateDesktopError('候補登録の未完了記録が未対応です')
    installation_operation._sha256(marker_value['install_sha256'], '候補登録前の配置記録')
    if (record['operation'] == initial_operation and record['mime_recovery'] is None
            and record['previous'] == initial_previous):
        install_digest = hashlib.sha256(committed[0]).hexdigest()
    elif (record['operation'] == 'mime-change' and isinstance(record['mime_recovery'], dict)
          and record['mime_recovery'].get('schema') == 2 and isinstance(record['previous'], dict)):
        install_digest = record['previous']['sha256']
        initial = dict(record, operation=initial_operation, mime_recovery=None, previous=initial_previous)
        if hashlib.sha256(_json(initial)).hexdigest() != install_digest:
            raise CandidateDesktopError('配置と候補登録の来歴が一致しません')
    else:
        raise CandidateDesktopError('候補登録中の配置ではありません')
    if marker_value['install_sha256'] != install_digest:
        raise CandidateDesktopError('候補登録の未完了記録が一致しません')
    class CandidateInstallView:
        def __getattr__(self, name):
            return getattr(handle, name)
        def names(self):
            current = handle.names()
            if (current == {registry.COMMITTED, registry.CANDIDATE_PENDING}
                    and handle.read(registry.COMMITTED) == committed
                    and handle.read(registry.CANDIDATE_PENDING) == marker):
                return {registry.COMMITTED}
            return current
    return CandidateInstallView()


def _finalize_candidate_install(handle):
    """Retire the initial marker only for a complete, verified candidate."""
    view = _candidate_install_view(handle)
    if view is handle or handle.names() != {registry.COMMITTED, registry.CANDIDATE_PENDING}:
        raise CandidateDesktopError('完了できる候補登録記録ではありません')
    committed = handle.read(registry.COMMITTED)
    marker = handle.read(registry.CANDIDATE_PENDING)
    prepare, before, prepared = mime_recovery._prepared(view)
    metadata_raw, metadata = mime_recovery._load_json(view, registry.MIME_METADATA)
    applied = handle.read(registry.MIME_APPLIED)
    identity = metadata.get('applied_identity') if isinstance(metadata, dict) else None
    _raw, record = mime_recovery._record(view)
    if (prepared['schema'] != 3 or metadata_raw[0] != _json(metadata)
            or metadata != dict(prepared, applied_sha256=hashlib.sha256(applied[0]).hexdigest(),
                                applied_identity=identity, planned=True)
            or record['operation'] != 'mime-change' or record['mime_recovery'] != mime_recovery._reference(metadata)):
        raise CandidateDesktopError('候補関連付けの完了記録が一致しません')
    mime_recovery._verify_candidate_association_planned(None if prepared['before_absent'] else before[0], applied[0])
    _validate_candidate(view, after_config=applied[0], after_identity=identity, metadata_ready=True, active=True)
    names = handle.mime_names()
    records = {name: handle.read(name) for name in names}
    if (handle.names() != {registry.COMMITTED, registry.CANDIDATE_PENDING}
            or handle.read(registry.COMMITTED) != committed or handle.read(registry.CANDIDATE_PENDING) != marker
            or handle.read(registry.MIME_PREPARE) != prepare or handle.read(registry.MIME_BEFORE) != before
            or handle.read(registry.MIME_METADATA) != metadata_raw or handle.read(registry.MIME_APPLIED) != applied):
        raise CandidateDesktopError('候補登録の確定前に記録が変更されました')
    _validate_candidate(view, after_config=applied[0], after_identity=identity, metadata_ready=True, active=True)
    if (handle.names() != {registry.COMMITTED, registry.CANDIDATE_PENDING}
            or handle.read(registry.COMMITTED) != committed or handle.mime_names() != names
            or any(handle.read(name) != value for name, value in records.items())):
        raise CandidateDesktopError('候補登録の確定前に補助記録が変更されました')
    handle.remove(registry.CANDIDATE_PENDING, marker)


def _validated_committed(handle, *, active=False, independent=False):
    committed, record = mime_recovery._record(handle)
    if (record['operation'] == 'uninstall'
            or (not active and record['mime_recovery'] is not None)
            or (active and (record['operation'] not in ('mime-change', 'update', 'prune')
                            or not isinstance(record['mime_recovery'], dict)
                            or record['mime_recovery'].get('schema') not in (2, 4, 5, 7)))):
        raise CandidateDesktopError('既存の操作または復旧参照を採用できません')
    layout = installation_paths.release_layout()
    if independent:
        return committed, layout, record
    installation_entry.validate_recorded_entry(layout.parent / 'entry', record['contract'])
    installation_launch.validate_install_candidate(layout.parent / 'runtime',
        record['contract']['version'], record['runtime_files'])
    installer = installation_install.FormalInstaller(layout.parent, layout.parent)
    installer._validate_retained(layout, record)
    forwarder = installation_paths.open_release_directory(layout.forwarder_dir)
    try:
        installer._validate_forwarder(forwarder, record['forwarder'])
        installation_paths.verify_release_directory_path(layout.forwarder_dir, forwarder)
    finally:
        os.close(forwarder)
    return committed, layout, record


def _base_digest_for_candidate(handle, record, prepare, committed, *, active):
    if not active:
        return hashlib.sha256(committed[0]).hexdigest()
    schema = record['mime_recovery']['schema']
    if schema == 2:
        base_digest = prepare.get('committed_sha256') if isinstance(prepare, dict) else None
        installation_operation._sha256(base_digest, '候補登録前の確定記録')
        metadata_raw, metadata = mime_recovery._load_json(handle, registry.MIME_METADATA)
        _prepare, _before, prepared = mime_recovery._prepared(handle)
        if (metadata_raw[0] != _json(metadata) or not isinstance(metadata, dict)
                or any(metadata.get(key) != value for key, value in prepared.items())
                or record['mime_recovery'] != mime_recovery._reference(metadata)):
            raise CandidateDesktopError('候補と確定記録の参照が一致しません')
        return base_digest
    base_digest = prepare.get('committed_sha256') if isinstance(prepare, dict) else None
    installation_operation._sha256(base_digest, '候補登録前の確定記録')
    metadata_raw, metadata = mime_recovery._load_json(handle, registry.MIME_METADATA)
    nested_raw, nested = mime_recovery._load_json(handle, registry.MIME_DEFAULT_PREPARE)
    planned = handle.read(registry.MIME_DEFAULT_APPLIED)
    default_raw, _default = mime_recovery._load_json(handle, registry.MIME_DEFAULT_METADATA)
    _prepare, _before, prepared = mime_recovery._prepared(handle)
    reference_base = mime_recovery._reference(metadata)
    if (metadata_raw[0] != _json(metadata) or any(metadata.get(key) != value for key, value in prepared.items())
            or any(record['mime_recovery'].get(key) != value for key, value in reference_base.items()
                   if key != 'schema') or not isinstance(nested, dict)):
        raise CandidateDesktopError('候補登録後の確定参照が一致しません')
    base_hash = nested.get('committed_sha256')
    installation_operation._sha256(base_hash, '既定変更前の確定記録')
    if schema == 7:
        source = handle.read(registry.MIME_DEFAULT_SOURCE)[0]
        reference = record['mime_recovery']
        if (reference['source_sha256'] != hashlib.sha256(source).hexdigest()
                or reference['default_prepare_sha256'] != hashlib.sha256(nested_raw[0]).hexdigest()
                or reference['default_applied_sha256'] != hashlib.sha256(planned[0]).hexdigest()
                or reference['default_metadata_sha256'] != hashlib.sha256(default_raw[0]).hexdigest()):
            raise CandidateDesktopError('候補復元後の記録が一致しません')
    elif schema == 5:
        if record['operation'] == 'mime-change' and record['previous']['sha256'] != base_hash:
            raise CandidateDesktopError('既定変更前の記録が一致しません')
    else:
        reference = mime_recovery._reference(metadata)
        reference.update(schema=5, phase='default',
            default_prepare_sha256=hashlib.sha256(nested_raw[0]).hexdigest(),
            default_applied_sha256=hashlib.sha256(planned[0]).hexdigest(),
            default_metadata_sha256=hashlib.sha256(default_raw[0]).hexdigest())
        if registry.MIME_DEFAULT_SOURCE in handle.mime_names():
            source = handle.read(registry.MIME_DEFAULT_SOURCE)[0]
            layout = installation_paths.release_layout()
            previous = installation_operation.parse(source, parent=layout.parent, forwarder_dir=layout.forwarder_dir)
            expected = dict(previous, operation='mime-change', mime_recovery=record['mime_recovery'],
                            prune=None, uninstall=None, previous={'sha256': hashlib.sha256(source).hexdigest()})
            if (previous['operation'] not in ('mime-change', 'update', 'prune') or previous['mime_recovery'] != reference
                    or record != expected):
                raise CandidateDesktopError('既定復元前の記録が一致しません')
        else:
            previous = dict(record, mime_recovery=reference, previous={'sha256': base_hash})
            if hashlib.sha256(_json(previous)).hexdigest() != record['previous']['sha256']:
                raise CandidateDesktopError('既定復元前の記録が一致しません')
    return base_digest


def _prepare(handle):
    """Persist a candidate plan, never create or register the desktop file."""
    handle = _candidate_install_view(handle)
    if handle.names() != {registry.COMMITTED} or handle.mime_names():
        raise CandidateDesktopError('未完了または不明な操作記録があります')
    try:
        committed, layout, _record = _validated_committed(handle)
        observed = candidate_default_probe.observe(mime_recovery.DESKTOP_ID)
        value = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                 'candidate_id': mime_recovery.DESKTOP_ID,
                 'candidate_sha256': hashlib.sha256(_expected(layout)).hexdigest(),
                 'candidate_mode': 0o600, 'observation': _observed_record(observed)}
        handle.create(registry.DESKTOP_PREPARE, _json(value))
        if (handle.names() != {registry.COMMITTED}
                or handle.mime_names() != {registry.DESKTOP_PREPARE}
                or handle.read(registry.COMMITTED) != committed
                or handle.read(registry.DESKTOP_PREPARE)[0] != _json(value)
                or candidate_default_probe.observe(mime_recovery.DESKTOP_ID) != observed):
            raise CandidateDesktopError('候補の準備中に設定または記録が変更されました')
        return value
    except (OSError, ValueError, installation_entry.EntryError,
            installation_launch.LaunchError, installation_install.InstallationError,
            installation_paths.InstallationPathError, registry.RegistryError) as error:
        raise CandidateDesktopError(f'候補の準備を停止しました: {error}') from error


def _create(handle):
    """Create the prepared candidate exclusively; incomplete states remain blocked."""
    handle = _candidate_install_view(handle)
    if handle.names() != {registry.COMMITTED} or handle.mime_names() != {registry.DESKTOP_PREPARE}:
        raise CandidateDesktopError('候補の準備記録が未完了です')
    try:
        committed, layout, _record = _validated_committed(handle)
        raw, value = mime_recovery._load_json(handle, registry.DESKTOP_PREPARE)
        observed = candidate_default_probe.observe(mime_recovery.DESKTOP_ID)
        content = _expected(layout)
        expected = {'schema': 1, 'committed_sha256': hashlib.sha256(committed[0]).hexdigest(),
                    'candidate_id': mime_recovery.DESKTOP_ID,
                    'candidate_sha256': hashlib.sha256(content).hexdigest(),
                    'candidate_mode': 0o600, 'observation': _observed_record(observed)}
        if value != expected or raw[0] != _json(expected):
            raise CandidateDesktopError('候補の準備記録が一致しません')
        config = installation_paths.open_xdg_directory(observed['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(observed['desktop_directory'])
        except BaseException:
            os.close(config)
            raise
        try:
            def verify_config(*, check_effective=True):
                if (mime_recovery._environment() != observed['environment']
                        or mime_recovery._read(config) != observed['config']
                        or (observed['config'] is not None
                            and mime_recovery._file_identity(config) != observed['file_identity'])
                        or [os.fstat(config).st_dev, os.fstat(config).st_ino] != observed['parent_identity']
                        or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observed['desktop_parent_identity']
                        or (check_effective and candidate_default_probe._query_effective() != observed['effective_id'])):
                    raise CandidateDesktopError('既定値または設定が変更されました')
                names = observed['environment']['XDG_CURRENT_DESKTOP'].split(':')
                candidate_default_probe._desktop_sources_absent(config, names)
                installation_paths.verify_xdg_directory_path(observed['target_directory'], config)
                installation_paths.verify_xdg_directory_path(observed['desktop_directory'], apps)
            verify_config()
            if (handle.names() != {registry.COMMITTED}
                    or handle.mime_names() != {registry.DESKTOP_PREPARE}
                    or handle.read(registry.COMMITTED) != committed or handle.read(registry.DESKTOP_PREPARE) != raw):
                raise CandidateDesktopError('候補の準備記録が変更されました')
            fd = os.open(mime_recovery.DESKTOP_ID, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=apps)
            try:
                os.fchmod(fd, 0o600)
                remaining = memoryview(content)
                while remaining:
                    count = os.write(fd, remaining)
                    if count <= 0:
                        raise OSError('候補ファイルを書き込めません')
                    remaining = remaining[count:]
                os.fsync(fd)
                info = os.fstat(fd)
                identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
            finally:
                os.close(fd)
            os.fsync(apps)
            def rollback_candidate(error, metadata_record=None):
                try:
                    verify_config(check_effective=False)
                    found, digest, _ = installation_launch._file(apps, mime_recovery.DESKTOP_ID)
                    expected_names = {registry.DESKTOP_PREPARE}
                    if metadata_record is not None:
                        expected_names.add(registry.DESKTOP_METADATA)
                    if (handle.names() != {registry.COMMITTED} or handle.mime_names() != expected_names
                            or handle.read(registry.COMMITTED) != committed or handle.read(registry.DESKTOP_PREPARE) != raw
                            or (metadata_record is not None and handle.read(registry.DESKTOP_METADATA) != metadata_record)
                            or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != identity
                            or digest != expected['candidate_sha256']):
                        raise CandidateDesktopError('候補の取消し対象が一致しません')
                    os.unlink(mime_recovery.DESKTOP_ID, dir_fd=apps)
                    os.fsync(apps)
                    verify_config(check_effective=False)
                    if mime_recovery.DESKTOP_ID in os.listdir(apps):
                        raise CandidateDesktopError('候補の取消し後に同名ファイルがあります')
                    if metadata_record is not None:
                        if (handle.names() != {registry.COMMITTED} or handle.read(registry.COMMITTED) != committed
                                or handle.read(registry.DESKTOP_PREPARE) != raw
                                or handle.read(registry.DESKTOP_METADATA) != metadata_record):
                            raise CandidateDesktopError('候補取消し中に記録が変更されました')
                        handle.remove_desktop_record(registry.DESKTOP_METADATA, metadata_record)
                except (OSError, ValueError, registry.RegistryError) as rollback_error:
                    raise CandidateDesktopError(f'候補の安全な取消しを確認できません: {rollback_error}') from rollback_error
                raise CandidateDesktopError(f'既定維持を確認できず候補を取り消しました: {error}') from error
            try:
                verify_config()
            except (OSError, ValueError) as error:
                rollback_candidate(error)
            found, digest, _ = installation_launch._file(apps, mime_recovery.DESKTOP_ID)
            if ([found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != identity
                    or digest != expected['candidate_sha256']
                    or handle.names() != {registry.COMMITTED}
                    or handle.mime_names() != {registry.DESKTOP_PREPARE}
                    or handle.read(registry.COMMITTED) != committed
                    or handle.read(registry.DESKTOP_PREPARE) != raw):
                raise CandidateDesktopError('候補の実体または記録が変更されました')
            if _validated_committed(handle)[0] != committed:
                raise CandidateDesktopError('配置済み本体または記録が変更されました')
            metadata = {'schema': 1, 'prepare_sha256': hashlib.sha256(raw[0]).hexdigest(),
                        'identity': identity}
            handle.create(registry.DESKTOP_METADATA, _json(metadata))
            metadata_record = handle.read(registry.DESKTOP_METADATA)
            try:
                verify_config()
            except (OSError, ValueError) as error:
                rollback_candidate(error, metadata_record)
            found, digest, _ = installation_launch._file(apps, mime_recovery.DESKTOP_ID)
            if (handle.names() != {registry.COMMITTED}
                    or handle.mime_names() != {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
                    or handle.read(registry.COMMITTED) != committed
                    or handle.read(registry.DESKTOP_PREPARE) != raw
                    or handle.read(registry.DESKTOP_METADATA)[0] != _json(metadata)
                    or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != identity
                    or digest != expected['candidate_sha256']):
                raise CandidateDesktopError('候補の実体記録が変更されました')
            return metadata
        finally:
            os.close(apps)
            os.close(config)
    except (OSError, ValueError, installation_entry.EntryError, installation_launch.LaunchError,
            installation_install.InstallationError, installation_paths.InstallationPathError,
            registry.RegistryError) as error:
        raise CandidateDesktopError(f'候補の作成を停止しました: {error}') from error


def _validate_candidate(handle, *, prepared=False, after_config=None, after_identity=None,
                        metadata_ready=False, active=False, extra_names=frozenset(), new_default=False,
                        verify_gio=True, independent=False):
    """Check candidate and recorded context before or immediately after association."""
    after = after_config is not None
    if after and (not isinstance(after_config, bytes) or not isinstance(after_identity, list)
                  or len(after_identity) != 3 or any(type(x) is not int or x < 0 for x in after_identity)):
        raise CandidateDesktopError('関連付け後の設定識別が不正です')
    expected_names = {registry.DESKTOP_PREPARE, registry.DESKTOP_METADATA}
    if (type(prepared) is not bool or type(metadata_ready) is not bool or type(active) is not bool
            or type(new_default) is not bool or type(verify_gio) is not bool or type(independent) is not bool
            or (independent and verify_gio) or (metadata_ready and not after)
            or (active and not metadata_ready) or (new_default and not active)):
        raise CandidateDesktopError('候補の検証状態が不正です')
    allowed_extra = {registry.MIME_DEFAULT_PREPARE, registry.MIME_DEFAULT_APPLIED,
                     registry.MIME_DEFAULT_METADATA, registry.MIME_NEXT_METADATA, registry.MIME_DEFAULT_SOURCE,
                     registry.MIME_REBIND, registry.MIME_OLD_METADATA}
    if not isinstance(extra_names, (set, frozenset)) or not extra_names <= allowed_extra:
        raise CandidateDesktopError('候補の追加記録が不正です')
    if after or prepared:
        expected_names |= {registry.MIME_BEFORE, registry.MIME_PREPARE, registry.MIME_APPLIED}
    if metadata_ready:
        expected_names.add(registry.MIME_METADATA)
    expected_names |= extra_names
    if (handle.names() != {registry.COMMITTED}
            or handle.mime_names() != expected_names):
        raise CandidateDesktopError('候補の実体記録が未完了です')
    try:
        committed, layout, record = _validated_committed(handle, active=active, independent=independent)
        prepare_raw, prepare = mime_recovery._load_json(handle, registry.DESKTOP_PREPARE)
        metadata_raw, metadata = mime_recovery._load_json(handle, registry.DESKTOP_METADATA)
        observation = prepare.get('observation') if isinstance(prepare, dict) else None
        if (not isinstance(observation, dict) or set(observation) != {
                'environment', 'target_directory', 'parent_identity', 'file_identity',
                'effective_id', 'desktop_directory', 'desktop_parent_identity',
                'config_absent', 'config_sha256'}):
            raise CandidateDesktopError('候補の環境記録が不正です')
        base_digest = _base_digest_for_candidate(handle, record, prepare, committed, active=active)
        expected = {'schema': 1, 'committed_sha256': base_digest,
                    'candidate_id': mime_recovery.DESKTOP_ID,
                    'candidate_sha256': hashlib.sha256(_expected(layout)).hexdigest(),
                    'candidate_mode': 0o600, 'observation': observation}
        identity = metadata.get('identity') if isinstance(metadata, dict) else None
        expected_meta = {'schema': 1, 'prepare_sha256': hashlib.sha256(prepare_raw[0]).hexdigest(),
                         'identity': identity}
        if (prepare != expected or prepare_raw[0] != _json(expected)
                or not isinstance(identity, list) or len(identity) != 3
                or any(type(part) is not int or part < 0 for part in identity)
                or identity[2] != 0o600 or metadata != expected_meta or metadata_raw[0] != _json(expected_meta)
                or type(observation['config_absent']) is not bool
                or mime_recovery._environment() != observation['environment']
                or mime_recovery._target_directory() != observation['target_directory']):
            raise CandidateDesktopError('候補の準備・実体記録が一致しません')
        environment = observation['environment']
        expected_effective = mime_recovery.DESKTOP_ID if new_default else observation['effective_id']
        data_home = environment['XDG_DATA_HOME']
        if not data_home or not os.path.isabs(data_home):
            data_home = os.path.join(environment['HOME'] or str(layout.home), '.local', 'share')
        if (not os.path.isabs(data_home) or '\0' in data_home
                or any(part in ('.', '..') for part in data_home.split('/'))
                or os.path.join(data_home, 'applications') != observation['desktop_directory']):
            raise CandidateDesktopError('候補の配置先が一致しません')
        config = installation_paths.open_xdg_directory(observation['target_directory'])
        try:
            apps = installation_paths.open_xdg_directory(observation['desktop_directory'])
            try:
                def read_config():
                    try:
                        return mime_recovery._read(config)
                    except OSError as error:
                        target = os.path.join(observation['target_directory'], 'mimeapps.list')
                        raise CandidateDesktopError(f'候補設定を読み取れません ({target}): {error}') from error
                content = read_config()
                config_hash = None if content is None else hashlib.sha256(content).hexdigest()
                file_identity = None if content is None else mime_recovery._file_identity(config)
                found, digest, _ = installation_launch._file(apps, mime_recovery.DESKTOP_ID)
                if ((not after and (config_hash != observation['config_sha256']
                                     or (content is None) != observation['config_absent']
                                     or file_identity != observation['file_identity']))
                        or (after and (content != after_config or file_identity != after_identity))
                        or [os.fstat(config).st_dev, os.fstat(config).st_ino] != observation['parent_identity']
                        or [os.fstat(apps).st_dev, os.fstat(apps).st_ino] != observation['desktop_parent_identity']
                        or [found.st_dev, found.st_ino, stat.S_IMODE(found.st_mode)] != identity
                        or digest != expected['candidate_sha256']
                        or (verify_gio and candidate_default_probe._query_effective() != expected_effective)):
                    raise CandidateDesktopError('候補・設定・実効既定が一致しません')
                names = environment['XDG_CURRENT_DESKTOP'].split(':')
                candidate_default_probe._desktop_sources_absent(config, names)
                if verify_gio and not new_default and not candidate_default_probe.candidate_preflight(
                        content, observation['effective_id'], mime_recovery.DESKTOP_ID):
                    raise CandidateDesktopError('既定維持の必要条件が一致しません')
                if verify_gio and after and mime_recovery.DESKTOP_ID not in candidate_default_probe._query_associated():
                    raise CandidateDesktopError('追加した候補をGIOで確認できません')
                installation_paths.verify_xdg_directory_path(observation['target_directory'], config)
                installation_paths.verify_xdg_directory_path(observation['desktop_directory'], apps)
                again, again_digest, _ = installation_launch._file(apps, mime_recovery.DESKTOP_ID)
                if (handle.names() != {registry.COMMITTED}
                        or handle.mime_names() != expected_names
                        or handle.read(registry.COMMITTED) != committed
                        or handle.read(registry.DESKTOP_PREPARE) != prepare_raw
                        or handle.read(registry.DESKTOP_METADATA) != metadata_raw
                        or mime_recovery._environment() != environment
                        or read_config() != content
                        or (content is not None and mime_recovery._file_identity(config) != file_identity)
                        or [again.st_dev, again.st_ino, stat.S_IMODE(again.st_mode)] != identity
                        or again_digest != digest
                        or (verify_gio and candidate_default_probe._query_effective() != expected_effective)):
                    raise CandidateDesktopError('候補の管理記録が変更されました')
                if verify_gio and after and mime_recovery.DESKTOP_ID not in candidate_default_probe._query_associated():
                    raise CandidateDesktopError('候補一覧が変更されました')
                return prepare_raw, metadata_raw, observation
            finally:
                os.close(apps)
        finally:
            os.close(config)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, installation_entry.EntryError,
            installation_launch.LaunchError, installation_install.InstallationError,
            installation_paths.InstallationPathError, registry.RegistryError) as error:
        raise CandidateDesktopError(f'候補の検証を停止しました: {error}') from error
