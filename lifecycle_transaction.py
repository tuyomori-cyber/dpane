"""Isolated initialization journal prototype, not used by the application.

Only cooperating processes are covered. Never remove a pending or invalid
record automatically; the surrounding installer must provide recovery.
"""
import json
import os
from pathlib import Path
import stat

import lifecycle_lock

RECORD = "lifecycle-init.json"
STAGED = ".lifecycle-init.committed"
MAX_RECORD = 4096


class TransactionError(Exception):
    pass


def _parent(directory):
    path = Path(directory)
    if not path.is_absolute() or path.name in ("", ".", ".."):
        raise TransactionError("絶対パスを指定してください")
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise TransactionError("親ディレクトリの所有者または権限が不正です")
    return path, fd


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _create(fd, name, content):
    output = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=fd)
    try:
        with os.fdopen(output, "wb", closefd=False) as stream:
            stream.write(content)
            stream.flush()
        os.fsync(output)
    finally:
        os.close(output)


def _read(fd):
    entry = os.open(RECORD, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    try:
        info = os.fstat(entry)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise TransactionError("管理記録の種別または権限が不正です")
        with os.fdopen(entry, "rb", closefd=False) as stream:
            data = stream.read(MAX_RECORD + 1)
        if len(data) > MAX_RECORD:
            raise TransactionError("管理記録が大きすぎます")
        try:
            record = json.loads(data)
        except (ValueError, UnicodeError) as error:
            raise TransactionError("管理記録が壊れています") from error
        return record, info
    finally:
        os.close(entry)


def initialize(directory):
    """Write pending before creating the lock; commit identity only on success."""
    parent_fd = None
    try:
        path, parent_fd = _parent(directory)
        pending = {"schema": 1, "state": "pending", "directory": path.name}
        pending_bytes = _encode(pending)
        _create(parent_fd, RECORD, pending_bytes)
        os.fsync(parent_fd)
        identity = lifecycle_lock.initialize(path)
        current, info = _read(parent_fd)
        name_info = os.stat(RECORD, dir_fd=parent_fd, follow_symlinks=False)
        if current != pending or (info.st_dev, info.st_ino) != (name_info.st_dev, name_info.st_ino):
            raise TransactionError("操作中に管理記録が変更されました")
        committed = dict(pending, state="committed", identity=list(identity))
        _create(parent_fd, STAGED, _encode(committed))
        latest, latest_info = _read(parent_fd)
        named = os.stat(RECORD, dir_fd=parent_fd, follow_symlinks=False)
        if (latest != pending or (latest_info.st_dev, latest_info.st_ino) != (info.st_dev, info.st_ino)
                or (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino)):
            raise TransactionError("確定前に管理記録が変更されました")
        os.replace(STAGED, RECORD, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        return identity
    except (OSError, lifecycle_lock.LifecycleLockError) as error:
        raise TransactionError(f"ロック初期化は未完了です: {error}") from error
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def acquire(directory, *, exclusive=False):
    """Validate and sync the record before acquiring its referenced lock."""
    parent_fd = None
    lock_fd = None
    try:
        path, parent_fd = _parent(directory)
        record, record_info = _read(parent_fd)
        if (not isinstance(record, dict) or set(record) != {"schema", "state", "directory", "identity"}
                or type(record.get("schema")) is not int or record["schema"] != 1
                or record.get("state") != "committed" or record.get("directory") != path.name):
            raise TransactionError("ロック初期化は未完了か管理記録が不正です")
        # A previous writer may have died after rename but before syncing the
        # directory. Make the observed directory entry durable before using it.
        os.fsync(parent_fd)
        after_sync, after_info = _read(parent_fd)
        if (after_sync != record or (after_info.st_dev, after_info.st_ino) != (record_info.st_dev, record_info.st_ino)):
            raise TransactionError("同期中に管理記録が変更されました")
        lock_fd = lifecycle_lock.acquire(path, expected_identity=record["identity"], exclusive=exclusive)
        final, final_info = _read(parent_fd)
        parent_opened = os.fstat(parent_fd)
        parent_named = os.stat(path.parent, follow_symlinks=False)
        if (final != record or (final_info.st_dev, final_info.st_ino) != (record_info.st_dev, record_info.st_ino)
                or (parent_opened.st_dev, parent_opened.st_ino) != (parent_named.st_dev, parent_named.st_ino)):
            raise TransactionError("ロック取得中に管理記録または親が変更されました")
        result = lock_fd
        lock_fd = None
        return result
    except (OSError, lifecycle_lock.LifecycleLockError) as error:
        raise TransactionError(f"ロックを取得できません: {error}") from error
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def inspect(directory):
    """Report initialization artifacts without altering or adopting them."""
    parent_fd = None
    try:
        path, parent_fd = _parent(directory)
        artifacts = {}
        for name in (RECORD, STAGED, path.name):
            try:
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                artifacts[name] = ('directory' if stat.S_ISDIR(info.st_mode) else
                                   'file' if stat.S_ISREG(info.st_mode) else 'other')
            except FileNotFoundError:
                artifacts[name] = 'absent'
        if artifacts[RECORD] == 'absent':
            status = 'absent' if all(value == 'absent' for value in artifacts.values()) else 'incomplete'
        else:
            try:
                record, _ = _read(parent_fd)
                if (isinstance(record, dict) and record.get('schema') == 1
                        and type(record.get('schema')) is int and record.get('directory') == path.name
                        and record.get('state') == 'pending'
                        and set(record) == {'schema', 'state', 'directory'}):
                    status = 'pending'
                elif (isinstance(record, dict) and record.get('schema') == 1
                        and type(record.get('schema')) is int and record.get('directory') == path.name
                        and record.get('state') == 'committed'
                        and set(record) == {'schema', 'state', 'directory', 'identity'}):
                    status = 'committed-unverified'
                else:
                    status = 'invalid'
            except (OSError, TransactionError):
                status = 'invalid'
        return {'status': status, 'artifacts': artifacts}
    except OSError as error:
        raise TransactionError(f"管理記録を確認できません: {error}") from error
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
