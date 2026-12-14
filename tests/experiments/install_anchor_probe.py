"""Isolated first-install anchor experiment. Never invoke on a real home.

No recovery, lifecycle lock, installer, or production home selection is provided.
"""
import fcntl
import json
import os
from pathlib import Path
import stat

ANCHOR = '.dpane-install-probe'


class AnchorError(Exception):
    pass


def begin(home, target, *, retain_activity=False):
    home, target = Path(home), Path(target)
    if not home.is_absolute() or not target.is_absolute():
        raise AnchorError('absolute paths required')
    home_fd = anchor_fd = request_fd = activity_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        home_fd = os.open(home, flags)
        info = os.fstat(home_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise AnchorError('unsafe home ownership or permissions')
        os.mkdir(ANCHOR, 0o700, dir_fd=home_fd)
        anchor_fd = os.open(ANCHOR, flags, dir_fd=home_fd)
        anchor_info = os.fstat(anchor_fd)
        if anchor_info.st_uid != os.getuid() or stat.S_IMODE(anchor_info.st_mode) != 0o700:
            raise AnchorError('unsafe anchor ownership or permissions')
        activity_fd = os.open('activity.lock', os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                              0o600, dir_fd=anchor_fd)
        fcntl.flock(activity_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        activity_info = os.fstat(activity_fd)
        request_fd = os.open('request.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=anchor_fd)
        data = (json.dumps({'schema': 1, 'state': 'pending', 'target': str(target)}, sort_keys=True) + '\n').encode()
        with os.fdopen(request_fd, 'wb', closefd=False) as stream:
            stream.write(data)
            stream.flush()
        os.fsync(request_fd)
        os.fsync(anchor_fd)
        named = os.stat(ANCHOR, dir_fd=home_fd, follow_symlinks=False)
        if (anchor_info.st_dev, anchor_info.st_ino) != (named.st_dev, named.st_ino):
            raise AnchorError('anchor changed during creation')
        os.fsync(home_fd)
        activity_named = os.stat('activity.lock', dir_fd=anchor_fd, follow_symlinks=False)
        if ((activity_info.st_dev, activity_info.st_ino) != (activity_named.st_dev, activity_named.st_ino)
                or os.fstat(activity_fd).st_nlink != 1):
            raise AnchorError('activity lock changed during creation')
        if retain_activity:
            lease = activity_fd
            activity_fd = None
            return lease
    except OSError as error:
        raise AnchorError(f'initialization stopped: {error}') from error
    finally:
        for fd in (request_fd, activity_fd, anchor_fd, home_fd):
            if fd is not None:
                os.close(fd)


def inspect(home):
    """Inspect test anchor without adoption; pending does not imply a crash."""
    home = Path(home)
    if not home.is_absolute():
        raise AnchorError('absolute path required')
    home_fd = anchor_fd = request_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        home_fd = os.open(home, flags)
        info = os.fstat(home_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise AnchorError('unsafe home ownership or permissions')
        try:
            info = os.stat(ANCHOR, dir_fd=home_fd, follow_symlinks=False)
        except FileNotFoundError:
            return {'status': 'absent'}
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return {'status': 'invalid-anchor'}
        anchor_fd = os.open(ANCHOR, flags, dir_fd=home_fd)
        opened = os.fstat(anchor_fd)
        if (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            return {'status': 'changed'}
        try:
            request_fd = os.open('request.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor_fd)
        except FileNotFoundError:
            return {'status': 'incomplete'}
        except OSError:
            return {'status': 'invalid-record'}
        record_info = os.fstat(request_fd)
        if (not stat.S_ISREG(record_info.st_mode) or record_info.st_uid != os.getuid()
                or stat.S_IMODE(record_info.st_mode) != 0o600 or record_info.st_nlink != 1):
            return {'status': 'invalid-record'}
        with os.fdopen(request_fd, 'rb', closefd=False) as stream:
            data = stream.read(4097)
        try:
            if len(data) > 4096:
                return {'status': 'invalid-record'}
            record = json.loads(data)
        except (ValueError, UnicodeError):
            return {'status': 'invalid-record'}
        if (not isinstance(record, dict) or set(record) != {'schema', 'state', 'target'}
                or type(record.get('schema')) is not int or record['schema'] != 1
                or record.get('state') != 'pending' or not isinstance(record.get('target'), str)
                or not Path(record['target']).is_absolute() or '\0' in record['target']):
            return {'status': 'invalid-record'}
        current = os.stat('request.json', dir_fd=anchor_fd, follow_symlinks=False)
        current_anchor = os.stat(ANCHOR, dir_fd=home_fd, follow_symlinks=False)
        if ((record_info.st_dev, record_info.st_ino) != (current.st_dev, current.st_ino)
                or (info.st_dev, info.st_ino) != (current_anchor.st_dev, current_anchor.st_ino)):
            return {'status': 'changed'}
        return {'status': 'pending-unverified', 'target': record['target']}
    except OSError as error:
        raise AnchorError(f'inspection failed: {error}') from error
    finally:
        for fd in (request_fd, anchor_fd, home_fd):
            if fd is not None:
                os.close(fd)


def inspect_activity(home):
    """Snapshot of a cooperative trial lock; never creates or modifies files."""
    home = Path(home)
    if not home.is_absolute():
        raise AnchorError('absolute path required')
    home_fd = anchor_fd = activity_fd = None
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        home_fd = os.open(home, flags)
        home_info = os.fstat(home_fd)
        if home_info.st_uid != os.getuid() or stat.S_IMODE(home_info.st_mode) & 0o022:
            raise AnchorError('unsafe home ownership or permissions')
        try:
            anchor_fd = os.open(ANCHOR, flags, dir_fd=home_fd)
        except FileNotFoundError:
            return 'unavailable'
        anchor_info = os.fstat(anchor_fd)
        if anchor_info.st_uid != os.getuid() or stat.S_IMODE(anchor_info.st_mode) != 0o700:
            return 'invalid'
        try:
            activity_fd = os.open('activity.lock', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=anchor_fd)
        except FileNotFoundError:
            return 'unavailable'
        except OSError:
            return 'invalid'
        lock_info = os.fstat(activity_fd)
        if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid()
                or stat.S_IMODE(lock_info.st_mode) != 0o600 or lock_info.st_nlink != 1):
            return 'invalid'
        try:
            fcntl.flock(activity_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = 'available'
        except BlockingIOError:
            status = 'busy'
        named = os.stat('activity.lock', dir_fd=anchor_fd, follow_symlinks=False)
        anchor_named = os.stat(ANCHOR, dir_fd=home_fd, follow_symlinks=False)
        if ((lock_info.st_dev, lock_info.st_ino) != (named.st_dev, named.st_ino)
                or (anchor_info.st_dev, anchor_info.st_ino) != (anchor_named.st_dev, anchor_named.st_ino)):
            return 'changed'
        return status
    except OSError as error:
        raise AnchorError(f'activity inspection failed: {error}') from error
    finally:
        for fd in (activity_fd, anchor_fd, home_fd):
            if fd is not None:
                os.close(fd)
