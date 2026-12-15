"""Temporary-home installer composition used only by isolated tests.

This is deliberately not a user-facing installer or an application entry
point.  It exercises the installation foundation together with a versioned
runtime tree without registering a desktop entry or MIME candidate.
"""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import stat

import installation_foundation as foundation


class IsolatedInstallationError(Exception):
    pass


MARKER = ".dpane-isolated-install.json"
VERSIONS = "versions"
CURRENT = "current"
STAGING_SUFFIX = ".staging"
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _write_marker(path: Path, value: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
    finally:
        os.close(fd)


def _read_marker_file(path: Path) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise IsolatedInstallationError("管理記録の種別または権限が不正です")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise IsolatedInstallationError("管理記録が大きすぎます")
            named = os.stat(path, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                raise IsolatedInstallationError("管理記録が置換されました")
            return json.loads(data, object_pairs_hook=unique)
        finally:
            os.close(fd)
    except (OSError, ValueError) as error:
        raise IsolatedInstallationError("管理記録を読めません") from error


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sync_tree(directory: Path) -> None:
    """Sync an already validated tree, files before their containing directories."""
    entries = sorted(directory.rglob("*"), key=lambda path: len(path.parts), reverse=True)
    for path in [*entries, directory]:
        if path.is_symlink():
            raise IsolatedInstallationError("同期対象にリンクがあります")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        if path.is_dir():
            flags |= os.O_DIRECTORY
        else:
            flags |= os.O_NONBLOCK
        fd = os.open(path, flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _open_directory(directory: Path) -> int:
    # A verified parent may be pinned by the test coordinator. /proc/self/fd/N
    # itself is a symlink, so duplicate its already-open FD rather than follow it.
    match = re.fullmatch(r'/proc/self/fd/([0-9]+)', str(directory))
    if match:
        return os.dup(int(match.group(1)))
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _sync_directory(directory: Path) -> None:
    fd = _open_directory(directory)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _allowed_version(manifest):
    return {MARKER} | {name.rstrip('/') for name in manifest['files']}


def _allowed_uninstall(details):
    allowed = {MARKER, VERSIONS, CURRENT}
    for version, manifest in details['versions'].items():
        prefix = f'{VERSIONS}/{version}'
        allowed.add(prefix)
        allowed.update(f'{prefix}/{name}' for name in _allowed_version(manifest))
    return allowed


def _remove_tree_synced(root: Path, allowed: set[str]) -> None:
    """Remove a validated test tree using pinned parent FDs and sync each change."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    parent = _open_directory(root.parent)
    try:
        root_fd = os.open(root.name, flags, dir_fd=parent)
        try:
            root_info = os.fstat(root_fd)

            def digest_fd(fd):
                result = hashlib.sha256()
                while True:
                    data = os.read(fd, 65536)
                    if not data:
                        return result.hexdigest()
                    result.update(data)

            def inspect(directory):
                result = {}
                for name in os.listdir(directory):
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if info.st_uid != os.getuid():
                        raise IsolatedInstallationError('削除対象の所有者が不正です')
                    identity = (info.st_dev, info.st_ino, info.st_mode)
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(name, flags, dir_fd=directory)
                        try:
                            if not (os.fstat(child).st_dev, os.fstat(child).st_ino) == identity[:2]:
                                raise IsolatedInstallationError('削除対象が置換されました')
                            result[name] = ('dir', identity, inspect(child))
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        child = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                        dir_fd=directory)
                        try:
                            if not (os.fstat(child).st_dev, os.fstat(child).st_ino) == identity[:2]:
                                raise IsolatedInstallationError('削除対象が置換されました')
                            result[name] = ('file', identity, digest_fd(child))
                        finally:
                            os.close(child)
                    elif stat.S_ISLNK(info.st_mode) and name == CURRENT and directory == root_fd:
                        result[name] = ('link', identity, os.readlink(name, dir_fd=directory))
                    else:
                        raise IsolatedInstallationError('削除対象に不正な項目があります')
                return result

            def remove(directory, snapshot):
                if set(os.listdir(directory)) != set(snapshot):
                    raise IsolatedInstallationError('削除対象に想定外の項目があります')
                for name, (kind, identity, content) in snapshot.items():
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if (info.st_dev, info.st_ino, info.st_mode) != identity:
                        raise IsolatedInstallationError('削除対象が変更されました')
                    if kind == 'dir':
                        child = os.open(name, flags, dir_fd=directory)
                        try:
                            if (os.fstat(child).st_dev, os.fstat(child).st_ino) != identity[:2]:
                                raise IsolatedInstallationError('削除対象が置換されました')
                            remove(child, content)
                        finally:
                            os.close(child)
                        os.rmdir(name, dir_fd=directory)
                    else:
                        if kind == 'file':
                            child = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                                            dir_fd=directory)
                            try:
                                check = os.fstat(child)
                                if ((check.st_dev, check.st_ino, check.st_mode) != identity
                                        or check.st_nlink != 1 or digest_fd(child) != content):
                                    raise IsolatedInstallationError('削除対象が変更されました')
                            finally:
                                os.close(child)
                        elif os.readlink(name, dir_fd=directory) != content:
                            raise IsolatedInstallationError('削除対象リンクが変更されました')
                        os.unlink(name, dir_fd=directory)
                    os.fsync(directory)

            snapshot = inspect(root_fd)
            def paths(tree, prefix=''):
                found = set()
                for name, (kind, _, content) in tree.items():
                    relative = f'{prefix}/{name}' if prefix else name
                    found.add(relative)
                    if kind == 'dir':
                        found.update(paths(content, relative))
                return found
            if not paths(snapshot) <= allowed:
                raise IsolatedInstallationError('削除対象に想定外の項目があります')
            remove(root_fd, snapshot)
            if not foundation._same(root_info, os.stat(root.name, dir_fd=parent, follow_symlinks=False)):
                raise IsolatedInstallationError('削除対象が置換されました')
        finally:
            os.close(root_fd)
        os.rmdir(root.name, dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _regular_files(directory: Path) -> dict[str, dict]:
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise IsolatedInstallationError("配置対象に不正な項目があります")
        info = path.stat(follow_symlinks=False)
        if info.st_uid != os.getuid():
            raise IsolatedInstallationError("配置対象の所有者が不正です")
        if path.is_dir():
            result[str(path.relative_to(directory)) + "/"] = {
                "type": "directory", "mode": stat.S_IMODE(info.st_mode)}
            continue
        if not path.is_file() or info.st_nlink != 1:
            raise IsolatedInstallationError("配置対象に不正な項目があります")
        result[str(path.relative_to(directory))] = {
            "type": "file", "mode": stat.S_IMODE(info.st_mode), "sha256": _digest(path)}
    return result


def _copy_tree_fd(source: Path, stage: Path) -> None:
    """Copy a test payload with pinned directories and no link traversal."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    source_fd = os.open(source, flags)
    parent_fd = stage_fd = None
    try:
        source_info = os.fstat(source_fd)
        if not foundation._same(source_info, os.stat(source, follow_symlinks=False)):
            raise IsolatedInstallationError('配置元が置換されました')
        parent_fd = _open_directory(stage.parent)
        os.mkdir(stage.name, 0o700, dir_fd=parent_fd)
        stage_fd = os.open(stage.name, flags, dir_fd=parent_fd)
        stage_info = os.fstat(stage_fd)
        if not foundation._same(stage_info, os.stat(stage.name, dir_fd=parent_fd, follow_symlinks=False)):
            raise IsolatedInstallationError('ステージが置換されました')

        def copy_directory(src, dst):
            names = sorted(os.listdir(src))
            for name in names:
                initial = os.stat(name, dir_fd=src, follow_symlinks=False)
                if initial.st_uid != os.getuid():
                    raise IsolatedInstallationError('配置元の所有者が不正です')
                if stat.S_ISDIR(initial.st_mode):
                    child = os.open(name, flags, dir_fd=src)
                    try:
                        if not foundation._same(initial, os.fstat(child)):
                            raise IsolatedInstallationError('配置元が置換されました')
                        os.mkdir(name, 0o700, dir_fd=dst)
                        target = os.open(name, flags, dir_fd=dst)
                        try:
                            os.fchmod(target, stat.S_IMODE(initial.st_mode))
                            copy_directory(child, target)
                            os.fsync(target)
                        finally:
                            os.close(target)
                        if not foundation._same(initial, os.stat(name, dir_fd=src, follow_symlinks=False)):
                            raise IsolatedInstallationError('配置元が置換されました')
                    finally:
                        os.close(child)
                elif stat.S_ISREG(initial.st_mode) and initial.st_nlink == 1:
                    child = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src)
                    try:
                        opened = os.fstat(child)
                        if not foundation._same(initial, opened):
                            raise IsolatedInstallationError('配置元が置換されました')
                        target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                         0o600, dir_fd=dst)
                        try:
                            os.fchmod(target, stat.S_IMODE(opened.st_mode))
                            while True:
                                chunk = os.read(child, 65536)
                                if not chunk:
                                    break
                                view = memoryview(chunk)
                                while view:
                                    written = os.write(target, view)
                                    if written <= 0:
                                        raise OSError('short write')
                                    view = view[written:]
                            os.fsync(target)
                        finally:
                            os.close(target)
                        after = os.fstat(child)
                        if ((opened.st_mode, opened.st_uid, opened.st_nlink, opened.st_size,
                             opened.st_mtime_ns, opened.st_ctime_ns)
                                != (after.st_mode, after.st_uid, after.st_nlink, after.st_size,
                                    after.st_mtime_ns, after.st_ctime_ns)
                                or not foundation._same(opened, os.stat(name, dir_fd=src, follow_symlinks=False))):
                            raise IsolatedInstallationError('配置元が読込中に変更されました')
                    finally:
                        os.close(child)
                else:
                    raise IsolatedInstallationError('配置元に不正な項目があります')
            if names != sorted(os.listdir(src)):
                raise IsolatedInstallationError('配置元の一覧が変更されました')
            os.fsync(dst)

        copy_directory(source_fd, stage_fd)
        os.fsync(parent_fd)
        if (not foundation._same(source_info, os.stat(source, follow_symlinks=False))
                or not foundation._same(stage_info, os.stat(stage.name, dir_fd=parent_fd, follow_symlinks=False))):
            raise IsolatedInstallationError('配置元またはステージが置換されました')
    finally:
        for fd in (stage_fd, parent_fd, source_fd):
            if fd is not None:
                os.close(fd)


class IsolatedInstaller:
    """A fail-closed test composition around the foundation's exclusive lock."""

    def __init__(self, source: Path, destination: Path, *, borrowed_lock=None):
        self.source = Path(source)
        self.destination = Path(destination)
        self.borrowed_lock = borrowed_lock

    def _lock(self):
        try:
            if self.borrowed_lock is not None:
                fd = os.dup(self.borrowed_lock)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except BaseException:
                    os.close(fd)
                    raise
            return foundation.acquire(exclusive=True)
        except (foundation.FoundationError, OSError) as error:
            raise IsolatedInstallationError(f"基盤ロックを取得できません: {error}") from error

    def _validate_version(self, version: str) -> None:
        if (not isinstance(version, str) or not VERSION_RE.fullmatch(version)
                or version.endswith(STAGING_SUFFIX)):
            raise IsolatedInstallationError("版名が不正です")

    def _read_marker(self) -> dict:
        value = _read_marker_file(self.destination / MARKER)
        if (not isinstance(value, dict) or value != {"schema": 1, "kind": "isolated-install"}
                or type(value.get("schema")) is not int):
            raise IsolatedInstallationError("配置先の管理記録が不正です")
        return value

    def _validate_root(self, *, allow_next=False, create=False) -> None:
        if self.destination.exists():
            if self.destination.is_symlink() or not self.destination.is_dir():
                raise IsolatedInstallationError("配置先がディレクトリではありません")
            self._read_marker()
            allowed = {MARKER, VERSIONS, CURRENT}
            if allow_next:
                allowed.add(CURRENT + ".next")
            names = {path.name for path in self.destination.iterdir()}
            if not names <= allowed or not {MARKER, VERSIONS, CURRENT} <= names:
                raise IsolatedInstallationError("配置先に想定外または不足した項目があります")
            if not (self.destination / VERSIONS).is_dir() or (self.destination / VERSIONS).is_symlink():
                raise IsolatedInstallationError("版ディレクトリが不正です")
            if not (self.destination / CURRENT).is_symlink():
                raise IsolatedInstallationError("稼働版リンクが不正です")
            target = os.readlink(self.destination / CURRENT)
            parts = Path(target).parts
            if len(parts) != 2 or parts[0] != VERSIONS:
                raise IsolatedInstallationError("稼働版リンク先が不正です")
            self._validate_version(parts[1])
            active = self.destination / VERSIONS / parts[1]
            self._validate_installed_version(active, parts[1])
        else:
            if not create:
                raise IsolatedInstallationError("配置先がありません")
            self.destination.mkdir(mode=0o700, parents=True)
            (self.destination / VERSIONS).mkdir(mode=0o700)
            _write_marker(self.destination / MARKER, {"schema": 1, "kind": "isolated-install"})
            _sync_directory(self.destination / VERSIONS)
            _sync_directory(self.destination)
            _sync_directory(self.destination.parent)

    def _validate_installed_version(self, path: Path, version: str) -> None:
        if path.is_symlink() or not path.is_dir():
            raise IsolatedInstallationError("配置済み版が不正です")
        value = _read_marker_file(path / MARKER)
        if (not isinstance(value, dict) or set(value) != {"schema", "version", "files"}
                or type(value.get("schema")) is not int or value.get("schema") != 1
                or value.get("version") != version or not isinstance(value.get("files"), dict)):
            raise IsolatedInstallationError("配置済み版の管理記録が不正です")
        expected = value["files"]
        actual = _regular_files(path)
        actual.pop(MARKER, None)
        if expected != actual:
            raise IsolatedInstallationError("配置済み版が変更されています")

    def install(self, version: str, *, interrupt_after_stage: bool = False,
                before_mutation=None, after_mutation=None) -> None:
        self._validate_version(version)
        lock = self._lock()
        try:
            if not self.source.is_dir() or self.source.is_symlink():
                raise IsolatedInstallationError("配置元が不正です")
            source_files = _regular_files(self.source)
            if (self.source / MARKER).exists() or (self.source / MARKER).is_symlink():
                raise IsolatedInstallationError("配置元に管理記録があります")
            if before_mutation:
                before_mutation("install", version, source_files)
            self._validate_root(create=True)
            versions = self.destination / VERSIONS
            for existing in versions.iterdir():
                self._validate_version(existing.name)
                self._validate_installed_version(existing, existing.name)
            stage = versions / (version + STAGING_SUFFIX)
            final = versions / version
            if stage.exists() or stage.is_symlink():
                raise IsolatedInstallationError("同じ版または中断した配置が残っています")
            if final.exists() or final.is_symlink():
                self._validate_installed_version(final, version)
                installed = _read_marker_file(final / MARKER)
                if (installed["files"] != source_files
                        or os.readlink(self.destination / CURRENT) != str(Path(VERSIONS) / version)):
                    raise IsolatedInstallationError("同じ版の内容または稼働版が一致しません")
                if after_mutation:
                    after_mutation()
                return
            _copy_tree_fd(self.source, stage)
            files = _regular_files(stage)
            if files != source_files:
                raise IsolatedInstallationError('配置元とコピーが一致しません')
            _write_marker(stage / MARKER, {"schema": 1, "version": version, "files": files})
            self._validate_installed_version(stage, version)
            _sync_tree(stage)
            _sync_directory(versions)
            if interrupt_after_stage:
                raise IsolatedInstallationError("試験用に配置を中断しました")
            os.replace(stage, final)
            _sync_directory(versions)
            next_link = self.destination / (CURRENT + ".next")
            next_link.symlink_to(Path(VERSIONS) / version)
            os.replace(next_link, self.destination / CURRENT)
            _sync_directory(self.destination)
            if after_mutation:
                after_mutation()
        finally:
            os.close(lock)

    def uninstall(self, *, before_mutation=None, after_mutation=None) -> None:
        lock = self._lock()
        try:
            self._validate_root()
            versions = self.destination / VERSIONS
            details = {'active': Path(os.readlink(self.destination / CURRENT)).name, 'versions': {}}
            for path in versions.iterdir():
                self._validate_version(path.name)
                self._validate_installed_version(path, path.name)
                details['versions'][path.name] = _read_marker_file(path / MARKER)
            if before_mutation:
                before_mutation("uninstall", None, details)
            _remove_tree_synced(self.destination, _allowed_uninstall(details))
            _sync_directory(self.destination.parent)
            if after_mutation:
                after_mutation()
        finally:
            os.close(lock)

    def prune(self, version: str, *, before_mutation=None, after_mutation=None) -> None:
        """Remove one validated inactive version in an isolated test tree."""
        self._validate_version(version)
        lock = self._lock()
        try:
            self._validate_root()
            versions = self.destination / VERSIONS
            for path in versions.iterdir():
                self._validate_version(path.name)
                self._validate_installed_version(path, path.name)
            if os.readlink(self.destination / CURRENT) == str(Path(VERSIONS) / version):
                raise IsolatedInstallationError("稼働中の版は削除できません")
            target = versions / version
            self._validate_installed_version(target, version)
            details = _read_marker_file(target / MARKER)
            if before_mutation:
                before_mutation("prune", version, details)
            _remove_tree_synced(target, _allowed_version(details))
            _sync_directory(versions)
            if after_mutation:
                after_mutation()
        finally:
            os.close(lock)

    def validate_for_launch(self, journal) -> None:
        """Permit a pending prune only if the committed active version is intact.

        Caller must already hold the foundation's shared lifecycle lock.
        """
        committed, pending = journal.launch_records()
        self._validate_root()
        active = Path(os.readlink(self.destination / CURRENT)).name
        if committed["operation"] != "install" or committed["version"] != active:
            raise IsolatedInstallationError("完了記録と稼働版が一致しません")
        if committed["details"] != _read_marker_file(self.destination / VERSIONS / active / MARKER)["files"]:
            raise IsolatedInstallationError("完了記録と稼働版の内容が一致しません")
        if pending is not None:
            self._validate_version(pending["version"])
            if pending["version"] == active:
                raise IsolatedInstallationError("稼働版の削除が未完了です")
        for path in (self.destination / VERSIONS).iterdir():
            if pending is not None and path.name == pending["version"]:
                continue  # A partially removed old version is deliberately preserved.
            self._validate_version(path.name)
            self._validate_installed_version(path, path.name)

    def cancel_unstarted_update(self, journal) -> None:
        """Cancel only an update intent for which no new artifact exists."""
        lock = self._lock()
        try:
            committed, pending = journal.recovery_records()
            old, new = committed[0], pending[0]
            if old["operation"] != "install" or new["operation"] != "install":
                raise IsolatedInstallationError("未着手の更新と判断できません")
            self._validate_version(new["version"])
            self._validate_root()
            versions = self.destination / VERSIONS
            active = Path(os.readlink(self.destination / CURRENT)).name
            if old["version"] != active or new["version"] == active:
                raise IsolatedInstallationError("以前の稼働版が一致しません")
            if old["details"] != _read_marker_file(versions / active / MARKER)["files"]:
                raise IsolatedInstallationError("以前の完了記録と稼働版が一致しません")
            for path in versions.iterdir():
                self._validate_version(path.name)
                self._validate_installed_version(path, path.name)
            for path in (versions / new["version"], versions / (new["version"] + STAGING_SUFFIX)):
                if path.exists() or path.is_symlink():
                    raise IsolatedInstallationError("新版の残存物があります")
            journal.cancel_pending(committed, pending)
        finally:
            os.close(lock)

    def resume_prune(self, journal) -> None:
        """Resume cleanup only when each remaining entry matches the saved list."""
        lock = self._lock()
        try:
            committed, pending = journal.recovery_records()
            record = pending[0]
            if record["operation"] != "prune":
                raise IsolatedInstallationError("旧版削除の記録ではありません")
            version = record["version"]
            self._validate_version(version)
            manifest = record["details"]
            if (not isinstance(manifest, dict) or set(manifest) != {"schema", "version", "files"}
                    or type(manifest["schema"]) is not int or manifest["schema"] != 1
                    or manifest["version"] != version or not isinstance(manifest["files"], dict)):
                raise IsolatedInstallationError("旧版削除の記録が不正です")
            self._validate_root()
            active = Path(os.readlink(self.destination / CURRENT)).name
            if (committed[0]["operation"] != "install" or committed[0]["version"] != active
                    or active == version):
                raise IsolatedInstallationError("稼働版を安全に特定できません")
            if committed[0]["details"] != _read_marker_file(self.destination / VERSIONS / active / MARKER)["files"]:
                raise IsolatedInstallationError("完了記録と稼働版が一致しません")
            versions = self.destination / VERSIONS
            target = versions / version
            for path in versions.iterdir():
                if path.name == version:
                    continue
                self._validate_version(path.name)
                self._validate_installed_version(path, path.name)
            if target.exists() or target.is_symlink():
                if target.is_symlink() or not target.is_dir():
                    raise IsolatedInstallationError("旧版の種別が不正です")
                remaining = _regular_files(target)
                if MARKER in remaining:
                    if _read_marker_file(target / MARKER) != manifest:
                        raise IsolatedInstallationError("旧版の記録が変更されています")
                    remaining.pop(MARKER)
                if any(manifest["files"].get(name) != value for name, value in remaining.items()):
                    raise IsolatedInstallationError("旧版の残存物が変更されています")
                _remove_tree_synced(target, _allowed_version(manifest))
            _sync_directory(versions)
            journal.cancel_pending(committed, pending)
        finally:
            os.close(lock)

    def resume_update(self, journal) -> None:
        """Resume a verified staged/promoted update in a private test tree."""
        lock = self._lock()
        try:
            committed, pending = journal.recovery_records()
            old, new = committed[0], pending[0]
            if (old["operation"] != "install" or new["operation"] != "install"
                    or not isinstance(new["details"], dict)):
                raise IsolatedInstallationError("復旧に必要な更新記録がありません")
            version = new["version"]
            self._validate_version(version)
            self._validate_version(old["version"])
            if version == old["version"]:
                raise IsolatedInstallationError("更新前後の版が同じです")
            self._validate_root(allow_next=True)
            versions = self.destination / VERSIONS
            stage, final = versions / (version + STAGING_SUFFIX), versions / version
            self._validate_installed_version(versions / old["version"], old["version"])
            if old["details"] != _read_marker_file(versions / old["version"] / MARKER)["files"]:
                raise IsolatedInstallationError("以前の完了記録と稼働版が一致しません")
            next_link = self.destination / (CURRENT + ".next")
            expected_link = str(Path(VERSIONS) / version)
            current = os.readlink(self.destination / CURRENT)
            if current not in (str(Path(VERSIONS) / old["version"]), expected_link):
                raise IsolatedInstallationError("稼働版が更新記録と一致しません")
            if next_link.exists() or next_link.is_symlink():
                if not next_link.is_symlink() or os.readlink(next_link) != expected_link:
                    raise IsolatedInstallationError("切替用リンクが不正です")
            has_stage = stage.exists() or stage.is_symlink()
            has_final = final.exists() or final.is_symlink()
            if has_stage == has_final:
                raise IsolatedInstallationError("新版を一意に特定できません")
            candidate = stage if has_stage else final
            self._validate_installed_version(candidate, version)
            if _read_marker_file(candidate / MARKER)["files"] != new["details"]:
                raise IsolatedInstallationError("新版が事前記録と一致しません")
            for path in versions.iterdir():
                if path == candidate:
                    continue
                self._validate_version(path.name)
                self._validate_installed_version(path, path.name)
            _sync_tree(candidate)
            self._validate_installed_version(candidate, version)
            if journal.recovery_records() != (committed, pending):
                raise IsolatedInstallationError("復旧中に操作記録が変更されました")
            if os.readlink(self.destination / CURRENT) != current:
                raise IsolatedInstallationError("復旧中に稼働版が変更されました")
            if has_stage:
                os.replace(stage, final)
            _sync_directory(versions)
            if current != expected_link:
                if not (next_link.exists() or next_link.is_symlink()):
                    next_link.symlink_to(expected_link)
                os.replace(next_link, self.destination / CURRENT)
            elif next_link.is_symlink():
                os.unlink(next_link)
            _sync_directory(self.destination)
            journal.finish_recovered(committed, pending)
        finally:
            os.close(lock)

    def resume_first_install(self, journal) -> None:
        """Complete only an intact recorded first-install stage in a test tree."""
        lock = self._lock()
        try:
            pending = journal.first_record()
            record = pending[0]
            if record['operation'] != 'install' or not isinstance(record['details'], dict):
                raise IsolatedInstallationError('初回配置の記録が不正です')
            version = record['version']
            self._validate_version(version)
            root = self.destination
            if (root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid()
                    or stat.S_IMODE(root.stat().st_mode) != 0o700):
                raise IsolatedInstallationError('配置先が不正です')
            self._read_marker()
            names = {path.name for path in root.iterdir()}
            if not {MARKER, VERSIONS} <= names <= {MARKER, VERSIONS, CURRENT, CURRENT + '.next'}:
                raise IsolatedInstallationError('初回配置の残存物が不正です')
            versions = root / VERSIONS
            if (versions.is_symlink() or not versions.is_dir() or versions.stat().st_uid != os.getuid()
                    or stat.S_IMODE(versions.stat().st_mode) != 0o700):
                raise IsolatedInstallationError('版ディレクトリが不正です')
            stage, final = versions / (version + STAGING_SUFFIX), versions / version
            stage_exists = stage.exists() or stage.is_symlink()
            final_exists = final.exists() or final.is_symlink()
            if stage_exists == final_exists:
                raise IsolatedInstallationError('初回配置の新版を特定できません')
            candidate = stage if stage_exists else final
            if {path.name for path in versions.iterdir()} != {candidate.name}:
                raise IsolatedInstallationError('版ディレクトリに想定外の項目があります')
            self._validate_installed_version(candidate, version)
            if _read_marker_file(candidate / MARKER)['files'] != record['details']:
                raise IsolatedInstallationError('新版が事前記録と一致しません')
            expected = str(Path(VERSIONS) / version)
            current, next_link = root / CURRENT, root / (CURRENT + '.next')
            for link in (current, next_link):
                if (link.exists() or link.is_symlink()) and (not link.is_symlink() or os.readlink(link) != expected):
                    raise IsolatedInstallationError('切替リンクが不正です')
            if current.is_symlink() and stage_exists:
                raise IsolatedInstallationError('稼働版とステージが矛盾します')
            _sync_tree(candidate)
            self._validate_installed_version(candidate, version)
            if journal.first_record() != pending:
                raise IsolatedInstallationError('初回操作の記録が変更されました')
            if stage_exists:
                os.replace(stage, final)
            _sync_directory(versions)
            if not current.is_symlink():
                if not next_link.is_symlink():
                    next_link.symlink_to(expected)
                os.replace(next_link, current)
            elif next_link.is_symlink():
                os.unlink(next_link)
            _sync_directory(root)
            _sync_directory(root.parent)
            journal.finish_recovered_first(pending)
        finally:
            os.close(lock)

    def resume_uninstall(self, journal) -> None:
        """Finish an isolated partial removal only if all survivors are recorded."""
        lock = self._lock()
        try:
            committed, pending = journal.recovery_records()
            record = pending[0]
            details = record['details']
            if (record['operation'] != 'uninstall' or not isinstance(details, dict)
                    or set(details) != {'active', 'versions'} or not isinstance(details['versions'], dict)
                    or committed[0]['operation'] != 'install' or committed[0]['version'] != details['active']):
                raise IsolatedInstallationError('削除記録が不正です')
            active = details['active']
            self._validate_version(active)
            manifests = details['versions']
            if active not in manifests or not isinstance(manifests[active], dict):
                raise IsolatedInstallationError('稼働版の削除記録がありません')
            if manifests[active].get('files') != committed[0]['details']:
                raise IsolatedInstallationError('稼働版と完了記録が一致しません')
            for version, manifest in manifests.items():
                self._validate_version(version)
                if (not isinstance(manifest, dict) or set(manifest) != {'schema', 'version', 'files'}
                        or type(manifest['schema']) is not int or manifest['schema'] != 1
                        or manifest['version'] != version or not isinstance(manifest['files'], dict)):
                    raise IsolatedInstallationError('版の削除記録が不正です')
            root = self.destination
            if root.exists() or root.is_symlink():
                if (root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid()
                        or stat.S_IMODE(root.stat().st_mode) != 0o700):
                    raise IsolatedInstallationError('配置先の残存物が不正です')
                names = {path.name for path in root.iterdir()}
                if not names <= {MARKER, VERSIONS, CURRENT}:
                    raise IsolatedInstallationError('配置先に想定外の項目があります')
                if MARKER in names:
                    self._read_marker()
                if CURRENT in names:
                    current = root / CURRENT
                    if not current.is_symlink() or os.readlink(current) != str(Path(VERSIONS) / active):
                        raise IsolatedInstallationError('稼働版リンクが不正です')
                versions = root / VERSIONS
                if VERSIONS in names:
                    if (versions.is_symlink() or not versions.is_dir() or versions.stat().st_uid != os.getuid()
                            or stat.S_IMODE(versions.stat().st_mode) != 0o700):
                        raise IsolatedInstallationError('版ディレクトリが不正です')
                    for path in versions.iterdir():
                        if path.name not in manifests or path.is_symlink() or not path.is_dir():
                            raise IsolatedInstallationError('想定外の版が残っています')
                        manifest = manifests[path.name]
                        remaining = _regular_files(path)
                        if MARKER in remaining:
                            if _read_marker_file(path / MARKER) != manifest:
                                raise IsolatedInstallationError('版の記録が変更されています')
                            remaining.pop(MARKER)
                        if any(manifest['files'].get(name) != value for name, value in remaining.items()):
                            raise IsolatedInstallationError('版の残存物が変更されています')
                if journal.recovery_records() != (committed, pending):
                    raise IsolatedInstallationError('削除記録が変更されました')
                _remove_tree_synced(root, _allowed_uninstall(details))
            _sync_directory(root.parent)
            journal.finish_recovered(committed, pending)
        finally:
            os.close(lock)
