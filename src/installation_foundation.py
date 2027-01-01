"""Experimental installation foundation; not connected to any entry point.

Only cooperating callers using this protocol are coordinated. Unknown and
partially written artifacts are preserved and rejected. No application files
are installed by this module.
"""
import fcntl
import json
import os
import stat

import installation_paths


class FoundationError(Exception):
    pass


ANCHOR = 'dpane-installation'
JOURNAL = 'foundation.json'
STAGED = '.foundation-next'
LOCK = 'lifecycle.lock'
PENDING = {'schema': 1, 'state': 'pending'}
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _same(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _directory(fd, *, private=False, shared=False):
    info = os.fstat(fd)
    mode = stat.S_IMODE(info.st_mode)
    shared_group = (shared and not private and info.st_uid == os.getuid()
                    and bool(mode & 0o020) and not mode & 0o002)
    if info.st_uid != os.getuid() or (mode & 0o022 and not shared_group) or (private and mode != 0o700):
        raise FoundationError('ディレクトリの所有者または権限が不正です')
    if shared_group:
        try:
            installation_paths._check_shared_group(fd, info)
        except installation_paths.InstallationPathError as error:
            raise FoundationError(str(error)) from error
    return info


def _parent():
    path = installation_paths.management_directory()
    fd = None
    try:
        current = path.parents[2]
        fd = os.open(current, FLAGS)
        try:
            _directory(fd)
        except FoundationError as error:
            raise FoundationError(f'{current}: {error}') from error
        for name in ('.local', 'state'):
            child = os.open(name, FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            current = current / name
            try:
                _directory(fd, shared=True)
            except FoundationError as error:
                raise FoundationError(f'{current}: {error}') from error
        result, fd = fd, None
        return result
    finally:
        if fd is not None:
            os.close(fd)


def _lock(fd, exclusive=True):
    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)


def _regular(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise FoundationError('ファイルの種別、所有者または権限が不正です')
    return info


def _write_new(directory, name, value):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=directory)
    try:
        _regular(fd)
        data = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(data)
            stream.flush()
        os.fsync(fd)
    finally:
        os.close(fd)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate record key')
        result[key] = value
    return result


def _read(directory, name=JOURNAL):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    try:
        info = _regular(fd)
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise FoundationError('管理記録が大きすぎます')
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not _same(info, os.stat(name, dir_fd=directory, follow_symlinks=False)):
            raise FoundationError('管理記録が置換されました')
        return value, info
    except FileNotFoundError as error:
        raise FoundationError(f'検査中に管理記録が失われました ({name}): {error}') from error
    finally:
        os.close(fd)


def _open_anchor(parent):
    fd = os.open(ANCHOR, FLAGS, dir_fd=parent)
    try:
        info = _directory(fd, private=True)
        if not _same(info, os.stat(ANCHOR, dir_fd=parent, follow_symlinks=False)):
            raise FoundationError('管理領域が置換されました')
        return fd
    except FileNotFoundError as error:
        os.close(fd)
        raise FoundationError(f'検査中に管理領域が失われました: {error}') from error
    except BaseException:
        os.close(fd)
        raise


def _entries(fd):
    return set(os.listdir(fd))


def _finish_staged(parent, anchor, pending_info):
    """Complete only a fully written staged record matching the lock."""
    staged_fd = lock_fd = None
    try:
        record, staged_info = _read(anchor, STAGED)
        if (not isinstance(record, dict) or set(record) != {'schema', 'state', 'identity'}
                or type(record['schema']) is not int or record['schema'] != 1
                or record['state'] != 'committed' or not isinstance(record['identity'], list)
                or len(record['identity']) != 4
                or any(type(x) is not int or x < 0 for x in record['identity'])):
            raise FoundationError('確定前の記録が不正です')
        staged_fd = os.open(STAGED, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor)
        if not _same(staged_info, _regular(staged_fd)):
            raise FoundationError('確定前の記録が変更されました')
        lock_fd = os.open(LOCK, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor)
        lock_info = _regular(lock_fd)
        anchor_info = _directory(anchor, private=True)
        if record['identity'] != [anchor_info.st_dev, anchor_info.st_ino, lock_info.st_dev, lock_info.st_ino]:
            raise FoundationError('確定前の記録とロックが一致しません')
        _lock(lock_fd)
        os.fsync(lock_fd)
        os.fsync(staged_fd)
        os.fsync(anchor)
        pending, current_pending = _read(anchor)
        current, current_staged = _read(anchor, STAGED)
        if (pending != PENDING or not _same(pending_info, current_pending)
                or current != record or not _same(staged_info, current_staged)
                or not _same(lock_info, os.stat(LOCK, dir_fd=anchor, follow_symlinks=False))
                or not _same(anchor_info, os.stat(ANCHOR, dir_fd=parent, follow_symlinks=False))
                or _entries(anchor) != {JOURNAL, LOCK, STAGED}):
            raise FoundationError('復旧中に管理領域が変更されました')
        os.replace(STAGED, JOURNAL, src_dir_fd=anchor, dst_dir_fd=anchor)
        os.fsync(anchor)
        os.fsync(parent)
        result, lock_fd = lock_fd, None
        return result
    finally:
        for fd in (staged_fd, lock_fd):
            if fd is not None:
                os.close(fd)


def _complete(parent, anchor):
    """Finish a valid pending record only when no other artifact exists."""
    pending, initial = _read(anchor)
    if not isinstance(pending, dict) or pending != PENDING or type(pending.get('schema')) is not int:
        raise FoundationError('復旧対象を安全に特定できません')
    entries = _entries(anchor)
    if entries == {JOURNAL, LOCK, STAGED}:
        return _finish_staged(parent, anchor, initial)
    if entries != {JOURNAL}:
        raise FoundationError('復旧対象を安全に特定できません')
    lock_fd = record_fd = None
    try:
        # A process may have died while publishing pending; make the bytes and
        # directory entry durable before relying on them for recovery.
        record_fd = os.open(JOURNAL, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor)
        record_info = _regular(record_fd)
        if not _same(initial, record_info):
            raise FoundationError('管理記録が変更されました')
        os.fsync(record_fd)
        os.fsync(anchor)
        os.fsync(parent)
        again, again_info = _read(anchor)
        if again != PENDING or not _same(initial, again_info):
            raise FoundationError('管理記録が変更されました')
        lock_fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=anchor)
        lock_info = _regular(lock_fd)
        _lock(lock_fd)
        os.fsync(lock_fd)
        os.fsync(anchor)
        anchor_info = _directory(anchor, private=True)
        committed = {'schema': 1, 'state': 'committed',
                     'identity': [anchor_info.st_dev, anchor_info.st_ino, lock_info.st_dev, lock_info.st_ino]}
        _write_new(anchor, STAGED, committed)
        staged, staged_info = _read(anchor, STAGED)
        now, now_info = _read(anchor)
        if (staged != committed or not _same(staged_info, os.stat(STAGED, dir_fd=anchor, follow_symlinks=False))
                or now != PENDING or not _same(initial, now_info)
                or not _same(lock_info, os.stat(LOCK, dir_fd=anchor, follow_symlinks=False))
                or not _same(anchor_info, os.stat(ANCHOR, dir_fd=parent, follow_symlinks=False))
                or _entries(anchor) != {JOURNAL, LOCK, STAGED}):
            raise FoundationError('初期化中に管理領域が変更されました')
        os.replace(STAGED, JOURNAL, src_dir_fd=anchor, dst_dir_fd=anchor)
        os.fsync(anchor)
        os.fsync(parent)
        result, lock_fd = lock_fd, None
        return result
    finally:
        for fd in (record_fd, lock_fd):
            if fd is not None:
                os.close(fd)


def initialize():
    """Create the fixed anchor; return its held exclusive lifecycle lock."""
    parent = anchor = None
    try:
        parent = _parent()
        _lock(parent)
        os.mkdir(ANCHOR, 0o700, dir_fd=parent)
        anchor = _open_anchor(parent)
        os.fsync(parent)
        _write_new(anchor, JOURNAL, PENDING)
        os.fsync(anchor)
        return _complete(parent, anchor)
    except (OSError, ValueError, TypeError, AttributeError, installation_paths.InstallationPathError) as error:
        raise FoundationError(f'初期化を停止しました: {error}') from error
    finally:
        for fd in (anchor, parent):
            if fd is not None:
                os.close(fd)


def recover_pending():
    """Resume a valid pending journal or a fully matched staged record."""
    parent = anchor = None
    try:
        parent = _parent()
        _lock(parent)
        anchor = _open_anchor(parent)
        return _complete(parent, anchor)
    except (OSError, ValueError, TypeError, AttributeError, installation_paths.InstallationPathError) as error:
        raise FoundationError(f'復旧を停止しました: {error}') from error
    finally:
        for fd in (anchor, parent):
            if fd is not None:
                os.close(fd)


def acquire(*, exclusive=False):
    """Validate a committed record and acquire the referenced lifecycle lock."""
    parent = anchor = lock_fd = None
    try:
        parent = _parent()
        _lock(parent)
        anchor = _open_anchor(parent)
        record, initial = _read(anchor)
        if (not isinstance(record, dict) or set(record) != {'schema', 'state', 'identity'}
                or type(record['schema']) is not int or record['schema'] != 1
                or record['state'] != 'committed' or not isinstance(record['identity'], list)
                or len(record['identity']) != 4
                or any(type(x) is not int or x < 0 for x in record['identity'])
                or _entries(anchor) != {JOURNAL, LOCK}):
            raise FoundationError('管理記録が未完了または不正です')
        lock_fd = os.open(LOCK, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor)
        lock_info = _regular(lock_fd)
        info = _directory(anchor, private=True)
        if record['identity'] != [info.st_dev, info.st_ino, lock_info.st_dev, lock_info.st_ino]:
            raise FoundationError('管理記録とロックが一致しません')
        _lock(lock_fd, exclusive)
        os.fsync(anchor)
        os.fsync(parent)
        final, final_info = _read(anchor)
        if (final != record or not _same(initial, final_info)
                or not _same(info, os.stat(ANCHOR, dir_fd=parent, follow_symlinks=False))
                or not _same(lock_info, os.stat(LOCK, dir_fd=anchor, follow_symlinks=False))
                or _entries(anchor) != {JOURNAL, LOCK}):
            raise FoundationError('ロック取得中に管理領域が変更されました')
        result, lock_fd = lock_fd, None
        return result
    except (OSError, ValueError, TypeError, AttributeError, installation_paths.InstallationPathError) as error:
        raise FoundationError(f'ロック取得を停止しました: {error}') from error
    finally:
        for fd in (lock_fd, anchor, parent):
            if fd is not None:
                os.close(fd)


def inspect():
    """Read a snapshot without creating, deleting, locking or repairing files."""
    parent = anchor = None
    try:
        try:
            parent = _parent()
        except FileNotFoundError as error:
            if error.filename in ('.local', 'state'):
                return {'status': 'parent-absent', 'missing': error.filename}
            raise
        try:
            anchor = _open_anchor(parent)
        except FileNotFoundError:
            return {'status': 'absent'}
        names = sorted(_entries(anchor))
        try:
            record, _ = _read(anchor)
        except FileNotFoundError:
            return {'status': 'incomplete', 'entries': names}
        except (OSError, ValueError, TypeError, FoundationError):
            return {'status': 'invalid-record', 'entries': names}
        if record == PENDING and isinstance(record, dict) and type(record.get('schema')) is int:
            status = 'pending-unverified'
        elif (isinstance(record, dict) and set(record) == {'schema', 'state', 'identity'}
              and type(record.get('schema')) is int and record['schema'] == 1
              and record.get('state') == 'committed' and isinstance(record.get('identity'), list)
              and len(record['identity']) == 4
              and all(type(x) is int and x >= 0 for x in record['identity'])):
            status = 'committed-unverified'
        else:
            status = 'invalid-record'
        result = {'status': status, 'entries': names}
        issues = []
        if status == 'pending-unverified':
            allowed = {JOURNAL, LOCK, STAGED}
            issues.extend('unexpected:' + name for name in names if name not in allowed)
            if STAGED in names and LOCK not in names:
                issues.append('missing:' + LOCK)
        elif status == 'committed-unverified':
            issues.extend('unexpected:' + name for name in names if name not in {JOURNAL, LOCK})
            if LOCK not in names:
                issues.append('missing:' + LOCK)
            else:
                lock_fd = None
                try:
                    lock_fd = os.open(LOCK, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor)
                    lock_info = _regular(lock_fd)
                    anchor_info = os.fstat(anchor)
                    if record['identity'] != [anchor_info.st_dev, anchor_info.st_ino, lock_info.st_dev, lock_info.st_ino]:
                        issues.append('mismatch:' + LOCK)
                except (OSError, FoundationError):
                    issues.append('invalid:' + LOCK)
                finally:
                    if lock_fd is not None:
                        os.close(lock_fd)
        if issues:
            result['issues'] = issues
        return result
    except (OSError, ValueError, TypeError, installation_paths.InstallationPathError) as error:
        raise FoundationError(f'診断できません: {error}') from error
    finally:
        for fd in (anchor, parent):
            if fd is not None:
                os.close(fd)
