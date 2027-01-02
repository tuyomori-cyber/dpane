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
                identity, original, error = None, "", str(exc)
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
        return "failed", str(exc)
    try:
        flags = Gio.FileCopyFlags.NOFOLLOW_SYMLINKS | Gio.FileCopyFlags.NO_FALLBACK_FOR_MOVE
        entry.file.move(Gio.File.new_for_path(os.fsdecode(path)), flags, None, None, None)
        return "success", ""
    except Exception as exc:
        # A failed move does not establish whether the backend preserved both sides.
        return "unknown", str(exc)
