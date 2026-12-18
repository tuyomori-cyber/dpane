"""Read-only preliminary check for a safe desktop candidate.

This does not register anything or authorize a write. Its result must be
revalidated under a complete registration/recovery protocol.
"""
import json
import os
import re
import subprocess

import installation_paths
import mime_recovery
from mime_restore_plan import MimePlanError, candidate_default_preflight


class CandidateProbeError(ValueError):
    pass


def _desktop_sources_absent(directory, desktops):
    for desktop in desktops:
        try:
            os.stat(desktop.lower() + '-mimeapps.list', dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise CandidateProbeError('優先されるdesktop固有MIME設定があります')


def _query_effective():
    script = ('import json; from gi.repository import Gio; '
              'a=Gio.AppInfo.get_default_for_type("inode/directory", False); '
              'print(json.dumps(a.get_id() if a else None))')
    try:
        result = subprocess.run(['/usr/bin/python3', '-I', '-c', script], capture_output=True,
                                text=True, timeout=10, check=True)
        value = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise CandidateProbeError(f'実効既定を照会できません: {error}') from error
    if value is not None and not isinstance(value, str):
        raise CandidateProbeError('実効既定の応答が不正です')
    return value


def _query_associated():
    script = ('import json; from gi.repository import Gio; '
              'print(json.dumps([a.get_id() for a in Gio.AppInfo.get_all_for_type("inode/directory")]))')
    try:
        result = subprocess.run(['/usr/bin/python3', '-I', '-c', script], capture_output=True,
                                text=True, timeout=10, check=True)
        value = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise CandidateProbeError(f'候補一覧を照会できません: {error}') from error
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise CandidateProbeError('候補一覧の応答が不正です')
    return value


def observe(candidate_id):
    """Return a preliminary read-only snapshot or refuse an unclear case."""
    if (not isinstance(candidate_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*\.desktop', candidate_id)):
        raise CandidateProbeError('候補desktop IDが不正です')
    environment = mime_recovery._environment()
    current = environment['XDG_CURRENT_DESKTOP']
    if not current:
        raise CandidateProbeError('desktop環境を確認できません')
    desktops = current.split(':')
    if any(not re.fullmatch(r'[A-Za-z0-9_-]+', name) for name in desktops):
        raise CandidateProbeError('desktop環境の名前が不正です')
    desktop_directory = None
    try:
        target = mime_recovery._target_directory()
        directory = installation_paths.open_existing_directory(target)
        data_home = environment['XDG_DATA_HOME']
        if not data_home or not os.path.isabs(data_home):
            home = environment['HOME'] or str(installation_paths.release_layout().home)
            data_home = os.path.join(home, '.local', 'share')
        if (not os.path.isabs(data_home) or '\0' in data_home
                or any(part in ('.', '..') for part in data_home.split('/'))):
            raise CandidateProbeError('XDGデータの場所が不正です')
        desktop_path = os.path.join(data_home, 'applications')
        desktop_directory = installation_paths.open_existing_directory(desktop_path)
    except (OSError, mime_recovery.MimeRecoveryError, installation_paths.InstallationPathError) as error:
        if 'directory' in locals():
            os.close(directory)
        raise CandidateProbeError(f'既定維持を検査できません: {error}') from error
    except BaseException:
        if 'directory' in locals():
            os.close(directory)
        raise
    try:
        parent = os.fstat(directory)
        desktop_parent = os.fstat(desktop_directory)
        def candidate_absent():
            try:
                os.stat(candidate_id, dir_fd=desktop_directory, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise CandidateProbeError('同名のdesktop候補が存在します')
        candidate_absent()
        _desktop_sources_absent(directory, desktops)
        config = mime_recovery._read(directory)
        identity = None if config is None else mime_recovery._file_identity(directory)
        effective = _query_effective()
        installation_paths.verify_directory_path(target, directory)
        installation_paths.verify_directory_path(desktop_path, desktop_directory)
        candidate_absent()
        _desktop_sources_absent(directory, desktops)
        if (mime_recovery._environment() != environment or mime_recovery._read(directory) != config
                or (config is not None and mime_recovery._file_identity(directory) != identity)
                or _query_effective() != effective):
            raise CandidateProbeError('既定値または設定が検査中に変わりました')
        if not candidate_default_preflight(config, effective, candidate_id, higher_priority_absent=True):
            raise CandidateProbeError('既定維持の必要条件を確認できません')
        return {'environment': environment, 'target_directory': target,
                'parent_identity': [parent.st_dev, parent.st_ino], 'file_identity': identity,
                'config': config, 'effective_id': effective, 'desktop_directory': desktop_path,
                'desktop_parent_identity': [desktop_parent.st_dev, desktop_parent.st_ino]}
    except (OSError, MimePlanError, mime_recovery.MimeRecoveryError,
            installation_paths.InstallationPathError) as error:
        raise CandidateProbeError(f'既定維持を検査できません: {error}') from error
    finally:
        os.close(desktop_directory)
        os.close(directory)
