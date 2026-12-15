"""Experimental fixed registry bound to the installation foundation.

Not connected to an installer or launcher. Only cooperating processes using
the foundation lock are coordinated. An incomplete registry is never adopted
or removed automatically.
"""
import os
import stat

import installation_foundation as foundation


REGISTRY = 'dpane-installation-records'
RECORD = 'registry.json'
OPERATION_RECORDS = frozenset({'operation.pending', 'operation.committed'})
MAX_RECORD_BYTES = 1024 * 1024


class RegistryError(Exception):
    pass


def _identity(info):
    return [info.st_dev, info.st_ino]


def _registry_info(fd):
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RegistryError('管理領域の所有者または権限が不正です')
    return info


def _snapshot(parent, registry, lock_fd):
    registry_info = _registry_info(registry)
    anchor = foundation._open_anchor(parent)
    try:
        anchor_info = foundation._directory(anchor, private=True)
        held = foundation._regular(lock_fd)
        named_lock = os.stat(foundation.LOCK, dir_fd=anchor, follow_symlinks=False)
        named_anchor = os.stat(foundation.ANCHOR, dir_fd=parent, follow_symlinks=False)
        named_registry = os.stat(REGISTRY, dir_fd=parent, follow_symlinks=False)
        if (not foundation._same(held, named_lock)
                or not foundation._same(anchor_info, named_anchor)
                or not foundation._same(registry_info, named_registry)):
            raise RegistryError('基準点または管理領域が置換されました')
        return {'schema': 1, 'anchor': _identity(anchor_info),
                'lock': _identity(held), 'registry': _identity(registry_info)}
    finally:
        os.close(anchor)


class RegistryHandle:
    """Owns the foundation lock and pinned registry and parent descriptors."""
    def __init__(self, parent, registry, lock_fd, record, *, linked_recovery=False, exclusive=True):
        self.parent, self.registry, self.lock_fd, self.record = parent, registry, lock_fd, record
        self.linked_recovery = linked_recovery
        self.exclusive = exclusive

    def _require_exclusive(self):
        if not self.exclusive:
            raise RegistryError('書込みには排他ロックが必要です')

    def validate(self):
        if self.registry is None:
            raise RegistryError('管理領域は閉じられています')
        try:
            record, _ = foundation._read(self.registry, RECORD)
            if (record != self.record or type(record.get('schema')) is not int
                    or _snapshot(self.parent, self.registry, self.lock_fd) != self.record
                    or not {RECORD} <= foundation._entries(self.registry) <= ({RECORD} | OPERATION_RECORDS)):
                raise RegistryError('管理領域の記録または内容が不正です')
            operation_names = foundation._entries(self.registry) & OPERATION_RECORDS
            linked = []
            for name in operation_names:
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                             dir_fd=self.registry)
                try:
                    info = os.fstat(fd)
                    if self.linked_recovery and info.st_nlink == 2:
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                                or stat.S_IMODE(info.st_mode) != 0o600):
                            raise RegistryError('復旧対象の種別または権限が不正です')
                        linked.append(_identity(info))
                    else:
                        foundation._regular(fd)
                finally:
                    os.close(fd)
            if self.linked_recovery and (operation_names != OPERATION_RECORDS
                                         or len(linked) != 2 or linked[0] != linked[1]):
                raise RegistryError('初回確定途中の記録を一意に特定できません')
        except (OSError, ValueError, TypeError, AttributeError, foundation.FoundationError) as error:
            raise RegistryError(f'管理領域を確認できません: {error}') from error

    def read(self, name):
        """Read an operation record and its identity from the pinned directory."""
        if name not in OPERATION_RECORDS:
            raise RegistryError('操作記録名が不正です')
        self.validate()
        fd = None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=self.registry)
            info = foundation._regular(fd)
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(MAX_RECORD_BYTES + 1)
            if (len(data) > MAX_RECORD_BYTES
                    or not foundation._same(info, os.stat(name, dir_fd=self.registry, follow_symlinks=False))):
                raise RegistryError('操作記録が不正または置換されました')
            os.fsync(fd)
            os.fsync(self.registry)
            os.lseek(fd, 0, os.SEEK_SET)
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                again = stream.read(MAX_RECORD_BYTES + 1)
            if (again != data or not foundation._same(info, foundation._regular(fd))
                    or not foundation._same(info, os.stat(name, dir_fd=self.registry, follow_symlinks=False))):
                raise RegistryError('同期中に操作記録が変更されました')
            return data, _identity(info)
        except (OSError, foundation.FoundationError) as error:
            raise RegistryError(f'操作記録を読めません: {error}') from error
        finally:
            if fd is not None:
                os.close(fd)

    def names(self):
        self.validate()
        return foundation._entries(self.registry) & OPERATION_RECORDS

    def create(self, name, data):
        """Exclusively create and sync a record; preserve partial failures."""
        self._require_exclusive()
        if name not in OPERATION_RECORDS or not isinstance(data, bytes) or len(data) > MAX_RECORD_BYTES:
            raise RegistryError('操作記録が不正です')
        self.validate()
        fd = None
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=self.registry)
            foundation._regular(fd)
            with os.fdopen(fd, 'wb', closefd=False) as stream:
                stream.write(data)
                stream.flush()
            os.fsync(fd)
            os.fsync(self.registry)
            self.validate()
        except (OSError, foundation.FoundationError) as error:
            raise RegistryError(f'操作記録を作成できません: {error}') from error
        finally:
            if fd is not None:
                os.close(fd)

    def commit(self, expected_pending, expected_committed=None):
        """Publish a checked pending record, never silently adopting an old one.

        The caller supplies exact bytes and identities previously returned by
        read(). Concurrent non-cooperating changes remain outside the guarantee.
        """
        self._require_exclusive()
        self.validate()
        pending = self.read('operation.pending')
        if pending != expected_pending:
            raise RegistryError('未完了記録が変更されました')
        names = foundation._entries(self.registry)
        if expected_committed is None:
            if 'operation.committed' in names:
                raise RegistryError('既存の完了記録を採用できません')
        elif ('operation.committed' not in names
              or self.read('operation.committed') != expected_committed):
            raise RegistryError('完了記録が変更されました')
        try:
            if expected_committed is None:
                # link is no-replace; an interrupted link/unlink leaves both
                # names with two links and is rejected on future acquisition.
                os.link('operation.pending', 'operation.committed',
                        src_dir_fd=self.registry, dst_dir_fd=self.registry, follow_symlinks=False)
                os.fsync(self.registry)
                os.unlink('operation.pending', dir_fd=self.registry)
            else:
                os.replace('operation.pending', 'operation.committed',
                           src_dir_fd=self.registry, dst_dir_fd=self.registry)
            os.fsync(self.registry)
            self.validate()
        except (OSError, foundation.FoundationError) as error:
            raise RegistryError(f'操作記録を確定できません: {error}') from error

    def remove(self, name, expected):
        """Remove only a record whose bytes and identity still match."""
        self._require_exclusive()
        if name not in OPERATION_RECORDS or self.read(name) != expected:
            raise RegistryError('削除対象の操作記録が一致しません')
        try:
            self.validate()
            if self.read(name) != expected:
                raise RegistryError('削除対象の操作記録が変更されました')
            os.unlink(name, dir_fd=self.registry)
            os.fsync(self.registry)
        except (OSError, foundation.FoundationError) as error:
            raise RegistryError(f'操作記録を削除できません: {error}') from error

    def close(self):
        for name in ('registry', 'parent', 'lock_fd'):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _open(*, create, linked_recovery=False, exclusive=True):
    parent = registry = lock_fd = None
    try:
        lock_fd = foundation.acquire(exclusive=exclusive)
        parent = foundation._parent()
        if create:
            os.mkdir(REGISTRY, 0o700, dir_fd=parent)
            os.fsync(parent)
        registry = os.open(REGISTRY, foundation.FLAGS, dir_fd=parent)
        record = _snapshot(parent, registry, lock_fd)
        if create:
            foundation._write_new(registry, RECORD, record)
            os.fsync(registry)
            os.fsync(parent)
        else:
            record, initial = foundation._read(registry, RECORD)
            record_fd = os.open(RECORD, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=registry)
            try:
                if not foundation._same(initial, foundation._regular(record_fd)):
                    raise RegistryError('管理記録が置換されました')
                os.fsync(record_fd)
                os.fsync(registry)
                os.fsync(parent)
            finally:
                os.close(record_fd)
            current, current_info = foundation._read(registry, RECORD)
            if current != record or not foundation._same(initial, current_info):
                raise RegistryError('管理記録が変更されました')
        handle = RegistryHandle(parent, registry, lock_fd, record, linked_recovery=linked_recovery,
                                exclusive=exclusive)
        handle.validate()
        parent = registry = lock_fd = None
        return handle
    except (OSError, ValueError, TypeError, AttributeError, foundation.FoundationError) as error:
        raise RegistryError(f'管理領域を開けません: {error}') from error
    finally:
        for fd in (registry, parent, lock_fd):
            if fd is not None:
                os.close(fd)


def initialize():
    """Create once and retain the exclusive foundation lock until close."""
    return _open(create=True)


def acquire(*, shared=False):
    """Open an already initialized registry without creating or repairing it."""
    return _open(create=False, exclusive=not shared)


def recover_first_commit(expected_data=None, *, validate=None):
    """Finish only the known first-commit link/unlink interruption.

    The caller supplies independently verified exact record bytes, or a
    validator that checks the bytes and associated state under the lock.
    Other incomplete or ambiguous states are preserved and rejected.
    """
    if ((expected_data is None and validate is None)
            or (expected_data is not None and
                (not isinstance(expected_data, bytes) or len(expected_data) > MAX_RECORD_BYTES))):
        raise RegistryError('復旧対象の内容が不正です')
    if validate is not None and not callable(validate):
        raise RegistryError('復旧検証が不正です')
    with _open(create=False, linked_recovery=True) as handle:
        fd = None
        try:
            fd = os.open('operation.pending', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=handle.registry)
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                data = stream.read(MAX_RECORD_BYTES + 1)
            if len(data) > MAX_RECORD_BYTES or (expected_data is not None and data != expected_data):
                raise RegistryError('復旧対象の内容が一致しません')
            if validate is not None:
                validate(data)
            os.fsync(fd)
            os.fsync(handle.registry)
            handle.validate()
            info = os.fstat(fd)
            if not foundation._same(info, os.stat('operation.pending', dir_fd=handle.registry,
                                                  follow_symlinks=False)):
                raise RegistryError('復旧対象が置換されました')
            os.lseek(fd, 0, os.SEEK_SET)
            with os.fdopen(os.dup(fd), 'rb') as stream:
                if stream.read(MAX_RECORD_BYTES + 1) != data:
                    raise RegistryError('復旧対象の内容が変更されました')
            if validate is not None:
                validate(data)
            handle.validate()
            os.lseek(fd, 0, os.SEEK_SET)
            with os.fdopen(os.dup(fd), 'rb') as stream:
                if stream.read(MAX_RECORD_BYTES + 1) != data:
                    raise RegistryError('復旧対象の内容が変更されました')
            if not foundation._same(info, os.stat('operation.pending', dir_fd=handle.registry,
                                                  follow_symlinks=False)):
                raise RegistryError('復旧対象が置換されました')
            os.unlink('operation.pending', dir_fd=handle.registry)
            os.fsync(handle.registry)
            handle.linked_recovery = False
            handle.validate()
        except (OSError, foundation.FoundationError) as error:
            raise RegistryError(f'初回確定を復旧できません: {error}') from error
        finally:
            if fd is not None:
                os.close(fd)


def inspect():
    """Return a non-locking, read-only snapshot; never authorize recovery.

    Files may change during or immediately after inspection. Reported entries
    and identities must be revalidated under the lifecycle lock before use.
    """
    parent = area = anchor = lock_fd = None
    try:
        parent = foundation._parent()
        try:
            area = os.open(REGISTRY, foundation.FLAGS, dir_fd=parent)
        except FileNotFoundError:
            return {'status': 'absent'}
        _registry_info(area)
        names = foundation._entries(area)
        result = {'status': 'present-unverified', 'entries': sorted(names), 'issues': []}
        result['issues'].extend('unexpected:' + name for name in sorted(names - ({RECORD} | OPERATION_RECORDS)))
        try:
            record, _ = foundation._read(area, RECORD)
            anchor = foundation._open_anchor(parent)
            lock_fd = os.open(foundation.LOCK, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                              dir_fd=anchor)
            if (not isinstance(record, dict) or type(record.get('schema')) is not int
                    or record != _snapshot(parent, area, lock_fd)):
                result['issues'].append('registry-mismatch')
        except (OSError, ValueError, TypeError, AttributeError, foundation.FoundationError, RegistryError):
            result['issues'].append('invalid-registry-record')
        for name in sorted(names & OPERATION_RECORDS):
            fd = None
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=area)
                info = foundation._regular(fd)
                if info.st_size > MAX_RECORD_BYTES:
                    result['issues'].append('oversized:' + name)
            except (OSError, foundation.FoundationError):
                result['issues'].append('invalid:' + name)
            finally:
                if fd is not None:
                    os.close(fd)
        return result
    except (OSError, foundation.FoundationError, RegistryError) as error:
        raise RegistryError(f'管理領域を診断できません: {error}') from error
    finally:
        for fd in (lock_fd, anchor, area, parent):
            if fd is not None:
                os.close(fd)
