"""Isolated one-file MIME recovery journal; not a release recovery tool.

The caller must hold the relevant operation lock and ensure no unrelated
writer changes MIME settings while applying. Multi-file precedence and
concurrent non-cooperating writers remain outside this experiment.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat

import installation_paths
from mime_restore_plan import plan_associations
from tests.experiments.mime_restore_apply import apply
from tests.experiments.settings_copy import _read_file


class MimeJournalError(Exception):
    pass


def _encode(data):
    return None if data is None else base64.b64encode(data).decode('ascii')


def _decode(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise MimeJournalError('復元記録の内容が不正です')
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as error:
        raise MimeJournalError('復元記録の内容が不正です') from error


def _snapshot(fd):
    try:
        os.stat('mimeapps.list', dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _read_file(fd, 'mimeapps.list')


def _load(fd, name):
    raw = _read_file(fd, name)
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result
    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError) as error:
        raise MimeJournalError('復元記録が不正です') from error
    return raw, value


def _create(fd, name, value):
    data = (json.dumps(value, sort_keys=True) + '\n').encode('utf-8')
    if len(data) > 1024 * 1024:
        raise MimeJournalError('復元記録が大きすぎます')
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                  0o600, dir_fd=fd)
    try:
        with os.fdopen(os.dup(out), 'wb') as stream:
            stream.write(data)
            stream.flush()
        os.fsync(out)
    finally:
        os.close(out)
    os.fsync(fd)


class MimeRecoveryJournal:
    def __init__(self, config_dir, state_dir):
        self.config_dir = Path(config_dir)
        self.state_dir = Path(state_dir)

    def _open(self):
        config = installation_paths.open_existing_directory(self.config_dir)
        state = None
        try:
            state = installation_paths.open_existing_directory(self.state_dir)
            if stat.S_IMODE(os.fstat(state).st_mode) != 0o700:
                raise MimeJournalError('復元記録領域の権限が不正です')
        except BaseException:
            if state is not None:
                os.close(state)
            os.close(config)
            raise
        return config, state

    def _check(self, config, state):
        installation_paths.verify_directory_path(self.config_dir, config)
        installation_paths.verify_directory_path(self.state_dir, state)

    def begin(self):
        config, state = self._open()
        try:
            self._check(config, state)
            if os.listdir(state):
                raise MimeJournalError('復元記録領域に既存物があります')
            before = _snapshot(config)
            value = {'schema': 1, 'config_dir': str(self.config_dir), 'before': _encode(before)}
            self._check(config, state)
            _create(state, 'before.json', value)
            if _snapshot(config) != before:
                raise MimeJournalError('保存中に設定が変更されました')
        finally:
            os.close(state)
            os.close(config)

    def _before(self, state):
        raw, record = _load(state, 'before.json')
        if (not isinstance(record, dict) or set(record) != {'schema', 'config_dir', 'before'}
                or type(record['schema']) is not int or record['schema'] != 1
                or record['config_dir'] != str(self.config_dir)):
            raise MimeJournalError('変更前の復元記録が不正です')
        return raw, _decode(record['before'])

    def capture_applied(self):
        config, state = self._open()
        try:
            self._check(config, state)
            if set(os.listdir(state)) != {'before.json'}:
                raise MimeJournalError('変更前の記録を一意に特定できません')
            raw, before = self._before(state)
            applied = _snapshot(config)
            if plan_associations(before, applied, applied).status != 'restore-target':
                raise MimeJournalError('対象の設定変更を確認できません')
            value = {'schema': 1, 'before_sha256': hashlib.sha256(raw).hexdigest(),
                     'applied': _encode(applied)}
            self._check(config, state)
            _create(state, 'applied.json', value)
            if _snapshot(config) != applied or self._before(state)[0] != raw:
                raise MimeJournalError('保存中に設定または記録が変更されました')
        finally:
            os.close(state)
            os.close(config)

    def restore(self):
        config, state = self._open()
        try:
            self._check(config, state)
            if set(os.listdir(state)) != {'before.json', 'applied.json'}:
                raise MimeJournalError('復元に必要な記録が揃っていません')
            raw, before = self._before(state)
            applied_raw, record = _load(state, 'applied.json')
            if (not isinstance(record, dict) or set(record) != {'schema', 'before_sha256', 'applied'}
                    or type(record['schema']) is not int or record['schema'] != 1
                    or record['before_sha256'] != hashlib.sha256(raw).hexdigest()):
                raise MimeJournalError('変更後の復元記録が不正です')
            applied = _decode(record['applied'])
            if plan_associations(before, applied, applied).status != 'restore-target':
                raise MimeJournalError('対象の設定変更を確認できません')
            self._check(config, state)
            if self._before(state)[0] != raw or _load(state, 'applied.json')[0] != applied_raw:
                raise MimeJournalError('復元記録が変更されました')
            return apply(self.config_dir, before, applied)
        finally:
            os.close(state)
            os.close(config)
