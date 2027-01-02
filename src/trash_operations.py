"""GIO trash enumeration and conservative, one-item restoration primitives.

The caller owns generation publication and scheduling on the main loop. This
module never accepts an external URI or a client-supplied destination.
"""
from __future__ import annotations

import os
import secrets
import stat
from dataclasses import dataclass

from gi.repository import Gio

ATTRIBUTES = ",".join(("standard::name", "standard::display-name", "standard::type",
                       "standard::is-symlink", "standard::symlink-target", "id::file",
                       "id::filesystem", "trash::orig-path", "trash::deletion-date"))
LIMIT = 1000


def display(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = os.fsdecode(value)
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def snapshot(info):
    file_id = info.get_attribute_string("id::file")
    filesystem_id = info.get_attribute_string("id::filesystem")
    path = info.get_attribute_file_path("trash::orig-path")
    kind = info.get_file_type()
    if not file_id or not filesystem_id or not path or kind == Gio.FileType.UNKNOWN:
        raise ValueError("対象を安全に識別する属性がありません。")
    path = os.fsencode(path)
    link = info.get_is_symlink()
    link_target = info.get_symlink_target() if link else None
    if link and link_target is None:
        raise ValueError("リンクの対象を確認できません。")
    return (file_id, filesystem_id, kind, path, link, link_target)


@dataclass(frozen=True)
class Entry:
    file: object
    identity: tuple | None
    name: str
    original: str
    deleted: str
    error: str = ""


def enumerate_trash():
    root = Gio.File.new_for_uri("trash:///")
    enumerator = root.enumerate_children(ATTRIBUTES, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
    entries = {}
    more = False
    try:
        while (info := enumerator.next_file(None)) is not None:
            if len(entries) >= LIMIT:
                more = True
                break
            name = info.get_name()
            if not name:
                raise ValueError("ゴミ箱項目の名前を取得できません。")
            try:
                identity = snapshot(info)
                original = display(identity[3])
                error = ""
            except Exception as exc:
                identity, original, error = None, "", display(str(exc))
            token = secrets.token_urlsafe(32)
            entries[token] = Entry(root.get_child(name), identity,
                                   display(info.get_display_name() or name), original,
                                   display(info.get_attribute_string("trash::deletion-date")), error)
    finally:
        enumerator.close(None)
    return entries, more


def validate_destination(path: bytes):
    if not path.startswith(b"/") or b"\0" in path or os.path.normpath(path) != path or path == b"/":
        raise ValueError("元の場所が不正です。")
    parent = os.path.dirname(path)
    current = b"/"
    for component in parent.split(b"/"):
        if not component:
            continue
        current = os.path.join(current, component)
        mode = os.lstat(current).st_mode
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise ValueError("元の親フォルダにリンクまたはフォルダ以外が含まれます。")
    if os.path.lexists(path):
        raise ValueError("元の場所に同名の項目があります。上書きしません。")


def restore_one(entry: Entry):
    """Return status and reason; uncertain GIO failures require stopping the batch."""
    if entry.identity is None:
        return "failed", entry.error or "対象を識別できません。"
    try:
        current = snapshot(entry.file.query_info(ATTRIBUTES, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None))
        if current != entry.identity:
            raise ValueError("ゴミ箱の対象が変更されました。")
        path = current[3]
        validate_destination(path)
    except Exception as exc:
        return "failed", display(str(exc))
    try:
        flags = Gio.FileCopyFlags.NOFOLLOW_SYMLINKS | Gio.FileCopyFlags.NO_FALLBACK_FOR_MOVE
        if not entry.file.move(Gio.File.new_for_path(os.fsdecode(path)), flags, None, None, None):
            return "unknown", "移動APIが失敗を返しました。"
        return "success", ""
    except Exception as exc:
        # A failed move does not establish whether the backend preserved both sides.
        return "unknown", display(str(exc))


class TrashState:
    """State transitions are called only by the GTK main loop."""

    def __init__(self):
        self.generation = 0
        self.entries = {}
        self.operation = None
        self.results = []
        self.next_operation = 0
        self.external_pending = False

    def invalidate(self):
        self.generation += 1
        self.entries = {}
        return self.generation

    def publish(self, generation, entries):
        if generation != self.generation:
            return False
        self.entries = entries
        return True

    def begin(self, generation, identifiers):
        if self.external_pending or self.operation is not None:
            raise ValueError("別の要求または復元を処理中です。")
        if len(self.results) >= 100:
            raise ValueError("未確認の復元結果を確認してください。")
        if (type(generation) is not int or generation != self.generation or
                not isinstance(identifiers, list) or not identifiers or len(identifiers) > LIMIT or
                not all(isinstance(item, str) for item in identifiers) or
                len(set(identifiers)) != len(identifiers) or
                not all(item in self.entries for item in identifiers)):
            raise ValueError("一覧が更新されたか、選択が不正です。")
        self.next_operation += 1
        selected = [(item, self.entries[item]) for item in identifiers]
        self.invalidate()
        self.operation = {"id": self.next_operation, "pending": selected,
                          "running": None, "stopping": False, "items": []}
        return self.next_operation

    def stop(self):
        self.invalidate()
        if self.operation is not None:
            self.operation["stopping"] = True

    def accept_external(self):
        self.external_pending = True
        self.stop()

    def start_next(self):
        operation = self.operation
        if operation is None or operation["running"] is not None:
            return None
        if operation["stopping"] or not operation["pending"]:
            self.finish()
            return None
        operation["running"] = operation["pending"].pop(0)
        identifier, entry = operation["running"]
        return operation["id"], identifier, entry

    def complete_one(self, operation_id, identifier, status, reason):
        operation = self.operation
        if (operation is None or operation["id"] != operation_id or
                operation["running"] is None or operation["running"][0] != identifier):
            return False
        if status not in ("success", "failed", "unknown"):
            status, reason = "unknown", "復元結果を確認できません。"
        _, entry = operation["running"]
        operation["items"].append({"id": identifier, "name": entry.name,
                                   "original": entry.original, "status": status, "reason": str(reason)})
        operation["running"] = None
        if status == "unknown":
            operation["stopping"] = True
        return True

    def finish(self):
        operation = self.operation
        if operation is None or operation["running"] is not None:
            return None
        for identifier, entry in operation["pending"]:
            operation["items"].append({"id": identifier, "name": entry.name,
                                       "original": entry.original, "status": "unstarted", "reason": ""})
        result = {"id": operation["id"], "items": operation["items"]}
        self.results.append(result)
        self.operation = None
        return result

    def acknowledge(self, operation_id):
        self.results = [item for item in self.results if item["id"] != operation_id]
