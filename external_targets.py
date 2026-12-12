"""Validation for directory targets received from Dpane's command line.

This module deliberately does no IPC or GUI work.  A caller supplies the
working directory of the invoking process, validates a whole argument batch,
and can then hand only the accepted absolute paths to the application.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit


_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


@dataclass(frozen=True)
class TargetResult:
    """One command-line target after syntax and filesystem validation."""

    argument: str
    path: str | None
    error: str | None


def parse_arguments(arguments: list[str]) -> tuple[list[str] | None, str | None]:
    """Parse Dpane's deliberately small command-line grammar.

    There are no options at present.  ``--`` terminates option parsing so a
    path beginning with ``-`` can be passed literally.
    """
    if not isinstance(arguments, list) or not all(isinstance(value, str) for value in arguments):
        raise TypeError("コマンドライン引数が不正です")
    paths: list[str] = []
    options_ended = False
    for argument in arguments:
        if argument == "--" and not options_ended:
            options_ended = True
        elif argument.startswith("-") and not options_ended:
            return None, f"未対応のオプションです: {argument}"
        else:
            paths.append(argument)
    return paths, None


def _uri_path(argument: str) -> tuple[str | None, str | None]:
    if "?" in argument or "#" in argument:
        return None, "file: URI にクエリまたはフラグメントは指定できません。"
    if _BAD_PERCENT.search(argument):
        return None, "file: URI のパーセントエンコードが不正です。"
    try:
        parsed = urlsplit(argument)
    except ValueError:
        return None, "file: URI の構文が不正です。"
    if parsed.scheme.casefold() != "file":
        return None, f"未対応の URI スキームです: {parsed.scheme}"
    try:
        port = parsed.port
    except ValueError:
        return None, "file: URI のポートが不正です。"
    if parsed.username is not None or parsed.password is not None or port is not None:
        return None, "file: URI にユーザー情報またはポートは指定できません。"
    # Inspect the complete authority: parsed.port is None for an empty port,
    # which is nevertheless forbidden by the Dpane URI contract.
    if parsed.netloc and parsed.netloc.casefold() != "localhost":
        return None, "リモートホストの file: URI には対応していません。"
    if not parsed.path.startswith("/"):
        return None, "file: URI には絶対パスを指定してください。"
    try:
        value = os.fsdecode(unquote_to_bytes(parsed.path))
        # D-Bus and the WebKit bridge require strings representable in UTF-8.
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        return None, "file: URI をローカルパスへ変換できません。"
    if "\0" in value:
        return None, "NUL を含むパスは指定できません。"
    return value, None


def validate_target(argument: object, cwd: Path) -> TargetResult:
    """Validate one local directory path or local ``file:`` URI.

    Normal paths are not shell-expanded.  Relative paths are resolved against
    the invoking process's CWD, and successful paths are canonicalized in the
    same way as Dpane's directory listing.
    """
    if not isinstance(argument, str) or "\0" in argument:
        return TargetResult(str(argument), None, "パスが不正です。")
    if not cwd.is_absolute():
        raise ValueError("呼び出し元のカレントディレクトリが不正です")
    raw_path, error = _uri_path(argument) if _URI_SCHEME.match(argument) else (argument, None)
    if error:
        return TargetResult(argument, None, error)
    path = Path(raw_path)
    if not path.is_absolute():
        path = cwd / path
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return TargetResult(argument, None, "指定したフォルダを確認できません。")
    if not path.is_dir():
        return TargetResult(argument, None, "ディレクトリではありません。")
    return TargetResult(argument, str(path), None)
