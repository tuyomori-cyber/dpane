#!/usr/bin/env python3
"""Register or remove the stage-1 user application menu entry."""

import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
if ROOT.name == "src" and (ROOT.parent / "dpane").is_file():
    ROOT = ROOT.parent
ENTRY_NAME = "io.github.tuyomori_cyber.Dpane.Development.desktop"
LEGACY_ENTRY_NAME = "io.github.tuyomori_cyber.Dpane.desktop"


def data_home() -> Path:
    value = os.environ.get("XDG_DATA_HOME", "")
    return Path(value) if value and Path(value).is_absolute() else Path.home() / ".local/share"


def desktop_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def exec_argument(value: str) -> str:
    if any(ord(c) < 32 or c in '=%\\"`$' for c in value):
        raise ValueError("実行ファイルのパスに制御文字、=、%、\\、二重引用符、`、$ は使用できません")
    # Exec quoting is decoded after the desktop entry's string escaping.
    quoted = value.replace("%", "%%")
    for char in ("\\", '"', "`", "$"):
        quoted = quoted.replace(char, "\\" + char)
    return desktop_string('"' + quoted + '"')


def entry(root: Path = ROOT, *, legacy: bool = False) -> bytes:
    executable = root / "dpane"
    icon = root / "icon/window-128.png"
    if not executable.is_file() or not os.access(executable, os.X_OK) or not icon.is_file():
        raise ValueError("実行可能な dpane またはアイコンが見つかりません")
    return ("[Desktop Entry]\n"
            f"Type=Application\nName={'Dpane' if legacy else 'Dpane Development'}\n"
            "Comment=Browse folders in multiple panes\n"
            "Comment[ja]=複数ペインでフォルダを表示\n"
            f"Exec={exec_argument(str(executable))}\n"
            f"Icon={desktop_string(str(icon))}\n"
            "Terminal=false\nCategories=System;FileTools;FileManager;\n").encode("utf-8")


def _formal_entry(forwarder: Path, icon: Path, *, candidate: bool) -> bytes:
    if (not forwarder.is_absolute() or not icon.is_absolute()
            or '..' in forwarder.parts or '..' in icon.parts
            or '\0' in str(forwarder) or '\0' in str(icon)):
        raise ValueError('正式候補のパスは絶対パスが必要です')
    content = ("[Desktop Entry]\nType=Application\nName=Dpane\n"
            "Comment=Browse folders in multiple panes\n"
            "Comment[ja]=複数ペインでフォルダを表示\n"
            f"Exec={exec_argument(str(forwarder))} %U\n"
            f"Icon={desktop_string(str(icon))}\n"
            "Terminal=false\nCategories=System;FileTools;FileManager;\n")
    if candidate:
        content += "MimeType=inode/directory;\n"
    return content.encode('utf-8')


def formal_candidate(forwarder: Path, icon: Path) -> bytes:
    """Render a candidate only; this does not inspect or register its paths."""
    return _formal_entry(forwarder, icon, candidate=True)


def formal_menu(forwarder: Path, icon: Path) -> bytes:
    """Render a menu-only entry without advertising directory support."""
    return _formal_entry(forwarder, icon, candidate=False)


def install() -> Path:
    content = entry()
    directory = data_home() / "applications"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / ENTRY_NAME
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    return destination


def uninstall(*, legacy: bool = False) -> Path:
    destination = data_home() / "applications" / (LEGACY_ENTRY_NAME if legacy else ENTRY_NAME)
    expected = entry(legacy=True) if legacy else entry()
    if destination.is_symlink() or not destination.is_file() or destination.read_bytes() != expected:
        raise ValueError("登録ファイルがないか内容が異なるため削除しません")
    destination.unlink()
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description="Dpaneのユーザー用アプリメニュー登録")
    parser.add_argument("action", choices=("install", "uninstall", "uninstall-legacy"))
    args = parser.parse_args()
    try:
        path = install() if args.action == "install" else uninstall(legacy=args.action == "uninstall-legacy")
    except (OSError, ValueError) as error:
        print(f"登録操作に失敗しました: {error}", file=sys.stderr)
        return 1
    print(f"{'登録' if args.action == 'install' else '削除'}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
