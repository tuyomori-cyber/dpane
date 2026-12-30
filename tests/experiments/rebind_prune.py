"""Isolated resumable deletion of one recorded retained version.

Caller must hold the installation lock, authenticate C0 and the J operation
plan, and check all enclosing installation parents through check_parents.
This helper does not open an arbitrary path or publish a new C.
"""
import os
import stat

import installation_contract
import installation_launch as launch


class PruneError(Exception):
    pass


def _identity(info):
    return [info.st_dev, info.st_ino]


def _same(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _order(files):
    try:
        installation_contract.validate_inventory(files)
    except installation_contract.ContractError as exc:
        raise PruneError('旧版一覧が不正です') from exc
    if launch.MARKER in files:
        raise PruneError('版一覧にマーカーが重複しています')
    paths = set(files) | {launch.MARKER}
    for path in paths:
        parts = path.rstrip('/').split('/')
        for end in range(1, len(parts)):
            if '/'.join(parts[:end]) + '/' not in files:
                raise PruneError('旧版一覧の親ディレクトリがありません')
    ordered = []
    def visit(prefix):
        children = sorted(key[len(prefix):].rstrip('/') for key in paths
                          if key.startswith(prefix) and key != prefix
                          and '/' not in key[len(prefix):].rstrip('/'))
        for name in children:
            key = prefix + name
            if key + '/' in paths:
                visit(key + '/')
                ordered.append(key + '/')
            else:
                ordered.append(key)
    visit('')
    if set(ordered) != paths or len(ordered) != len(paths):
        raise PruneError('旧版一覧の構造が不正です')
    return ordered


def _scan(root, version, files):
    """Check remaining known objects and capture identities for this run."""
    identities = {}
    def visit(fd, prefix=''):
        names = sorted(os.listdir(fd))
        for name in names:
            key = prefix + name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                key += '/'
                expected = files.get(key)
                if expected is None or expected['type'] != 'directory':
                    raise PruneError('旧版に未知のディレクトリがあります')
                child = launch._directory(fd, name)
                try:
                    current = os.fstat(child)
                    if not _same(info, current) or stat.S_IMODE(current.st_mode) != expected['mode']:
                        raise PruneError('旧版ディレクトリが一致しません')
                    identities[key] = current
                    visit(child, key)
                    if not _same(current, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                        raise PruneError('旧版ディレクトリが変更されました')
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode):
                current, digest, data = launch._file(fd, name, limit=1024 * 1024 if key == launch.MARKER else None)
                if not _same(info, current):
                    raise PruneError('旧版ファイルが変更されました')
                if key == launch.MARKER:
                    if (stat.S_IMODE(current.st_mode) != 0o600
                            or launch._json(data) != {'schema': 1, 'version': version, 'files': files}):
                        raise PruneError('旧版マーカーが一致しません')
                elif files.get(key) != {'type': 'file', 'mode': stat.S_IMODE(current.st_mode), 'sha256': digest}:
                    raise PruneError('旧版ファイルが一致しません')
                identities[key] = current
            else:
                raise PruneError('旧版に不正な項目があります')
        if names != sorted(os.listdir(fd)):
            raise PruneError('旧版の一覧が変更されました')
    visit(root)
    return identities


def prepare(versions_fd, version, files, check_parents):
    """Check a complete version before recording this operation in J."""
    launch._version(version)
    ordered = _order(files)
    check_parents()
    root = launch._directory(versions_fd, version)
    try:
        identities = _scan(root, version, files)
        if set(identities) != set(ordered):
            raise PruneError('旧版が完全ではありません')
        check_parents()
        if not _same(os.fstat(root), os.stat(version, dir_fd=versions_fd, follow_symlinks=False)):
            raise PruneError('旧版が置換されました')
        return {'version': version, 'files': files, 'versions': _identity(os.fstat(versions_fd)),
                'root': _identity(os.fstat(root))}
    finally:
        os.close(root)


def remove_remaining(versions_fd, evidence, check_parents):
    """Resume only a checked prefix of the recorded deterministic order."""
    if not isinstance(evidence, dict) or set(evidence) != {'version', 'files', 'versions', 'root'}:
        raise PruneError('旧版整理の記録が不正です')
    version, files = evidence['version'], evidence['files']
    launch._version(version)
    ordered = _order(files)
    def check_root(root=None):
        check_parents()
        if _identity(os.fstat(versions_fd)) != evidence['versions']:
            raise PruneError('版の親が置換されました')
        if root is not None:
            named = os.stat(version, dir_fd=versions_fd, follow_symlinks=False)
            if (_identity(os.fstat(root)) != evidence['root'] or not _same(os.fstat(root), named)):
                raise PruneError('旧版が置換されました')
    check_root()
    try:
        root = launch._directory(versions_fd, version)
    except FileNotFoundError:
        os.fsync(versions_fd)
        check_root()
        return
    try:
        check_root(root)
        identities = _scan(root, version, files)
        present = set(identities)
        seen = False
        for key in ordered:
            if key in present:
                seen = True
            elif seen:
                raise PruneError('削除済み項目が記録順序と一致しません')
        # Re-sync surviving directories after an interrupted unlink/sync.
        # This is once per surviving directory, not a per-entry journal.
        def sync_dirs(fd):
            for name in sorted(os.listdir(fd)):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = launch._directory(fd, name)
                    try:
                        sync_dirs(child)
                    finally:
                        os.close(child)
            os.fsync(fd)
        sync_dirs(root)
        check_root(root)
        for key in ordered:
            if key not in identities:
                continue
            check_root(root)
            parts = key.rstrip('/').split('/')
            parent = os.dup(root)
            opened = [parent]
            chain = []
            prefix = ''
            try:
                for part in parts[:-1]:
                    prefix += part + '/'
                    child = launch._directory(parent, part)
                    expected = identities[prefix]
                    current = os.fstat(child)
                    if (not _same(current, expected) or current.st_mode != expected.st_mode
                            or current.st_uid != expected.st_uid):
                        os.close(child)
                        raise PruneError('旧版の親が変更されました')
                    chain.append((parent, part, child, expected))
                    opened.append(child)
                    parent = child
                def check_chain():
                    check_root(root)
                    for directory, part, child, expected in chain:
                        current = os.fstat(child)
                        named = os.stat(part, dir_fd=directory, follow_symlinks=False)
                        if (not _same(current, named) or not _same(current, expected)
                                or current.st_mode != expected.st_mode or current.st_uid != expected.st_uid):
                            raise PruneError('旧版の親が変更されました')
                name = parts[-1]
                expected = identities[key]
                if key.endswith('/'):
                    child = launch._directory(parent, name)
                    try:
                        current = os.fstat(child)
                        if (not _same(current, expected) or current.st_mode != expected.st_mode
                                or current.st_uid != expected.st_uid or os.listdir(child)):
                            raise PruneError('旧版ディレクトリが変更されました')
                        check_chain()
                        if not _same(current, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                            raise PruneError('旧版ディレクトリが置換されました')
                        os.rmdir(name, dir_fd=parent)
                    finally:
                        os.close(child)
                else:
                    current, digest, data = launch._file(parent, name, limit=1024 * 1024 if key == launch.MARKER else None)
                    if _stamp(current) != _stamp(expected):
                        raise PruneError('旧版ファイルが変更されました')
                    if key == launch.MARKER:
                        if (stat.S_IMODE(current.st_mode) != 0o600
                                or launch._json(data) != {'schema': 1, 'version': version, 'files': files}):
                            raise PruneError('旧版マーカーが変更されました')
                    elif files[key] != {'type': 'file', 'mode': stat.S_IMODE(current.st_mode), 'sha256': digest}:
                        raise PruneError('旧版ファイルが一致しません')
                    check_chain()
                    if not _same(current, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                        raise PruneError('旧版ファイルが置換されました')
                    os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            finally:
                for descriptor in reversed(opened):
                    os.close(descriptor)
        check_root(root)
        if os.listdir(root):
            raise PruneError('旧版に未知の項目があります')
        os.rmdir(version, dir_fd=versions_fd)
        os.fsync(versions_fd)
    finally:
        os.close(root)
