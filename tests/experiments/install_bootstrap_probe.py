"""Isolated composition of first-install anchor and lifecycle lock prototypes.

The caller owns both returned descriptors. This is not an installer; a trial
readiness record denotes only lock preparation. Installation and recovery are
not implemented.
"""
import fcntl
import os

import install_anchor_probe as anchor
import lifecycle_transaction as transaction


def begin(home, lock_directory):
    """Hold the first-install activity lock while initializing lifecycle lock."""
    activity_fd = anchor.begin(home, lock_directory, retain_activity=True)
    lifecycle_fd = None
    try:
        transaction.initialize(lock_directory)
        lifecycle_fd = transaction.acquire(lock_directory, exclusive=True)
        result = activity_fd, lifecycle_fd
        activity_fd = lifecycle_fd = None
        return result
    finally:
        for fd in (lifecycle_fd, activity_fd):
            if fd is not None:
                os.close(fd)


def publish_ready(home, lock_directory, activity_fd, lifecycle_fd):
    """Publish trial bootstrap readiness, not application installation success."""
    import json
    from pathlib import Path
    import stat

    home, lock_directory = Path(home), Path(lock_directory)
    if anchor.inspect(home) != {'status': 'pending-unverified', 'target': str(lock_directory)}:
        raise anchor.AnchorError('anchor request changed or invalid')
    home_fd = anchor_fd = ready_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        home_fd = os.open(home, flags)
        anchor_fd = os.open(anchor.ANCHOR, flags, dir_fd=home_fd)
        anchor_info = os.fstat(anchor_fd)
        if anchor_info.st_uid != os.getuid() or stat.S_IMODE(anchor_info.st_mode) != 0o700:
            raise anchor.AnchorError('invalid anchor')
        held = os.fstat(activity_fd)
        named = os.stat('activity.lock', dir_fd=anchor_fd, follow_symlinks=False)
        if (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino) or held.st_nlink != 1:
            raise anchor.AnchorError('activity descriptor does not match')
        record = transaction.inspect(lock_directory)
        if record['status'] != 'committed-unverified':
            raise anchor.AnchorError('lifecycle record not committed')
        # The caller must hold the lifecycle descriptor obtained during begin.
        held_lifecycle = os.fstat(lifecycle_fd)
        named_lifecycle = os.stat(lock_directory / 'lifecycle.lock', follow_symlinks=False)
        if ((held_lifecycle.st_dev, held_lifecycle.st_ino) != (named_lifecycle.st_dev, named_lifecycle.st_ino)
                or held_lifecycle.st_nlink != 1):
            raise anchor.AnchorError('lifecycle descriptor does not match')
        # fstat alone does not show whether either descriptor still holds a lock.
        # Explicitly (re)acquire nonblocking exclusive locks before publishing.
        fcntl.flock(activity_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lifecycle_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        named = os.stat('activity.lock', dir_fd=anchor_fd, follow_symlinks=False)
        named_lifecycle = os.stat(lock_directory / 'lifecycle.lock', follow_symlinks=False)
        if ((held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
                or (held_lifecycle.st_dev, held_lifecycle.st_ino) != (named_lifecycle.st_dev, named_lifecycle.st_ino)
                or os.fstat(activity_fd).st_nlink != 1 or os.fstat(lifecycle_fd).st_nlink != 1):
            raise anchor.AnchorError('lock replaced during acquisition')
        record_path, record_parent = transaction._parent(lock_directory)
        try:
            lifecycle_record, _ = transaction._read(record_parent)
            directory_info = os.stat(record_path, follow_symlinks=False)
            expected = [directory_info.st_dev, directory_info.st_ino, held_lifecycle.st_dev, held_lifecycle.st_ino]
            if (not isinstance(lifecycle_record, dict)
                    or lifecycle_record != {'schema': 1, 'state': 'committed', 'directory': record_path.name, 'identity': expected}
                    or type(lifecycle_record.get('schema')) is not int
                    or any(type(item) is not int for item in lifecycle_record.get('identity', []))):
                raise anchor.AnchorError('lifecycle identity does not match record')
        finally:
            os.close(record_parent)
        ready_fd = os.open('bootstrap-ready.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                           0o600, dir_fd=anchor_fd)
        payload = {'schema': 1, 'status': 'bootstrap-ready', 'target': str(lock_directory)}
        with os.fdopen(ready_fd, 'w', encoding='utf-8', closefd=False) as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
        os.fsync(ready_fd)
        os.fsync(anchor_fd)
    except OSError as error:
        raise anchor.AnchorError(f'bootstrap readiness failed: {error}') from error
    finally:
        for fd in (ready_fd, anchor_fd, home_fd):
            if fd is not None:
                os.close(fd)


def open_ready(home):
    """Trial restart: validate both records and acquire shared lifecycle lock."""
    import json
    from pathlib import Path
    import stat

    home = Path(home)
    request = anchor.inspect(home)
    if request.get('status') != 'pending-unverified':
        raise anchor.AnchorError('anchor request is not valid')
    home_fd = anchor_fd = ready_fd = lifecycle_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        home_fd = os.open(home, flags)
        anchor_fd = os.open(anchor.ANCHOR, flags, dir_fd=home_fd)
        anchor_info = os.fstat(anchor_fd)
        ready_fd = os.open('bootstrap-ready.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor_fd)
        info = os.fstat(ready_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise anchor.AnchorError('invalid readiness record')
        with os.fdopen(ready_fd, 'rb', closefd=False) as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise anchor.AnchorError('readiness record too large')
        value = json.loads(raw)
        if value != {'schema': 1, 'status': 'bootstrap-ready', 'target': request['target']} or type(value.get('schema')) is not int:
            raise anchor.AnchorError('readiness record does not match')
        os.fsync(ready_fd)
        os.fsync(anchor_fd)
        current = os.stat('bootstrap-ready.json', dir_fd=anchor_fd, follow_symlinks=False)
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise anchor.AnchorError('readiness record changed')
        lifecycle_fd = transaction.acquire(request['target'])
        current = os.stat('bootstrap-ready.json', dir_fd=anchor_fd, follow_symlinks=False)
        current_anchor = os.stat(anchor.ANCHOR, dir_fd=home_fd, follow_symlinks=False)
        if ((info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)
                or (anchor_info.st_dev, anchor_info.st_ino) != (current_anchor.st_dev, current_anchor.st_ino)
                or anchor.inspect(home) != request):
            raise anchor.AnchorError('bootstrap records changed during acquisition')
        result = lifecycle_fd
        lifecycle_fd = None
        return result
    except (OSError, ValueError, TypeError, AttributeError, transaction.TransactionError) as error:
        raise anchor.AnchorError(f'bootstrap unavailable: {error}') from error
    finally:
        for fd in (lifecycle_fd, ready_fd, anchor_fd, home_fd):
            if fd is not None:
                os.close(fd)
