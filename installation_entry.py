"""Validation of a fixed-entry candidate before installation is committed.

The expected inventory must come from an independently protected operation
record. This module does not install files or establish their ownership.
"""
import os
from pathlib import Path

import installation_launch
import installation_paths


class EntryError(Exception):
    pass


def validate_entry_bundle(path, expected):
    """Compare a private bundle with a previously recorded complete inventory."""
    raw = os.fspath(path)
    if (not isinstance(raw, str) or not raw.startswith('/') or '\0' in raw
            or any(part == '..' for part in raw.split('/'))
            or Path(raw).name in ('', '.', '..') or not isinstance(expected, dict)):
        raise EntryError('入口の配置先または期待一覧が不正です')
    logical = Path(raw)
    parent = bundle = None
    try:
        parent = installation_paths.open_existing_directory(logical.parent)
        installation_paths.verify_directory_path(logical.parent, parent)
        bundle = installation_launch._directory(parent, logical.name)
        initial = os.fstat(bundle)
        actual = installation_launch._manifest(bundle)
        if actual != expected:
            raise EntryError('入口と管理記録が一致しません')
        if not installation_launch._same(initial, os.stat(logical.name, dir_fd=parent,
                                                           follow_symlinks=False)):
            raise EntryError('入口が検査中に置換されました')
        installation_paths.verify_directory_path(logical.parent, parent)
    except (OSError, installation_launch.LaunchError,
            installation_paths.InstallationPathError) as error:
        raise EntryError(f'入口を検証できません: {error}') from error
    finally:
        for fd in (bundle, parent):
            if fd is not None:
                os.close(fd)
