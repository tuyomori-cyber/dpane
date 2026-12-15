"""Operation-intent probe; only for a private, already-created test directory.

This journal is not production ownership evidence or a recovery tool. The
installer must hold the same exclusive foundation lock across both callbacks.
"""
import json
import os
from pathlib import Path
import stat


class JournalError(Exception):
    pass


class IsolatedJournal:
    def __init__(self, directory: Path, destination: Path):
        self.directory = Path(directory)
        self.destination = str(Path(destination).absolute())
        self.pending = self.directory / "operation.pending"
        self.committed = self.directory / "operation.committed"
        self._started = None
        self._previous = None

    def _read(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                    raise JournalError("操作記録の種別または権限が不正です")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(1024 * 1024 + 1)
                if len(data) > 1024 * 1024:
                    raise JournalError("操作記録が大きすぎます")
                def unique(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("duplicate key")
                        result[key] = value
                    return result
                record = json.loads(data, object_pairs_hook=unique)
                named = os.stat(path, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino):
                    raise JournalError("操作記録が置換されました")
                if (not isinstance(record, dict)
                        or set(record) != {"schema", "operation", "version", "destination", "details"}
                        or type(record["schema"]) is not int or record["schema"] != 1
                        or record["operation"] not in ("install", "uninstall", "prune")
                        or record["destination"] != self.destination
                        or (record["operation"] in ("install", "prune") and not isinstance(record["version"], str))
                        or (record["operation"] == "uninstall" and record["version"] is not None)
                        or (record["operation"] == "prune" and not isinstance(record["details"], dict))
                        or (record["operation"] == "install" and record["details"] is not None
                            and not isinstance(record["details"], dict))
                        or (record["operation"] == "uninstall" and not isinstance(record["details"], dict))):
                    raise JournalError("操作記録の内容が不正です")
                return record, (info.st_dev, info.st_ino)
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError) as error:
            raise JournalError(f"操作記録を確認できません: {error}") from error

    def ensure_idle(self):
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise JournalError("記録ディレクトリが不正です")
        if self.pending.exists() or self.pending.is_symlink():
            raise JournalError("未完了の操作記録があります")
        if self.committed.exists() or self.committed.is_symlink():
            self._read(self.committed)

    def launch_records(self):
        """Return records for a caller that validates the retained current tree."""
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise JournalError("記録ディレクトリが不正です")
        committed = self._read(self.committed)[0]
        pending = self._read(self.pending)[0] if (self.pending.exists() or self.pending.is_symlink()) else None
        if pending is not None and pending["operation"] != "prune":
            raise JournalError("未完了の操作記録があります")
        return committed, pending

    def recovery_records(self):
        """Read both records for explicit recovery while the caller holds a lock."""
        return self._read(self.committed), self._read(self.pending)

    def cancel_pending(self, expected_committed, expected_pending):
        """Drop an unchanged intent after the caller verified no mutation occurred."""
        if self._read(self.committed) != expected_committed or self._read(self.pending) != expected_pending:
            raise JournalError("復旧中に操作記録が変更されました")
        os.unlink(self.pending)
        self._sync_directory()

    def finish_recovered(self, expected_committed, expected_pending):
        """Commit a verified recovered operation without trusting process memory."""
        if self._read(self.committed) != expected_committed or self._read(self.pending) != expected_pending:
            raise JournalError("復旧中に操作記録が変更されました")
        os.replace(self.pending, self.committed)
        self._sync_directory()

    def begin(self, operation, version, details=None):
        self.ensure_idle()
        self._previous = (self._read(self.committed)
                          if self.committed.exists() or self.committed.is_symlink() else None)
        destination = Path(self.destination)
        if self._previous is not None and self._previous[0]["operation"] == "install":
            # Validate the independently retained commit against the complete
            # active tree before authorizing another operation.
            from tests.experiments.isolated_installation import IsolatedInstaller
            IsolatedInstaller(destination, destination).validate_for_launch(self)
        elif destination.exists() or destination.is_symlink():
            raise JournalError("配置先に対応する完了記録がありません")
        record = {"schema": 1, "operation": operation, "version": version,
                  "destination": self.destination, "details": details}
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(self.pending, flags, 0o600)
            try:
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write((json.dumps(record, sort_keys=True) + "\n").encode())
                    stream.flush()
                os.fsync(fd)
            finally:
                os.close(fd)
            self._sync_directory()
            self._started = self._read(self.pending)
        except OSError as error:
            raise JournalError(f"操作記録を作成できません: {error}") from error

    def finish(self):
        # The retained pending file is intentionally not recovered automatically.
        # os.replace here assumes this isolated directory is exclusively owned by
        # the test; production ownership and replacement checks remain necessary.
        if self._started is None or self._read(self.pending) != self._started:
            raise JournalError("操作記録が変更されました")
        current = (self._read(self.committed)
                   if self.committed.exists() or self.committed.is_symlink() else None)
        if current != self._previous:
            raise JournalError("完了記録が変更されました")
        if self._started[0]["operation"] == "prune":
            # The active-version commit remains authoritative after old cleanup.
            os.unlink(self.pending)
        else:
            os.replace(self.pending, self.committed)
        self._sync_directory()
        self._started = None
        self._previous = None

    def _sync_directory(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
