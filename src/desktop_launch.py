"""Desktop-only launch adapter; not yet registered in the desktop entry."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile

from application_profile import PROFILE

_MODULE_DIR = Path(__file__).resolve().parent
DPANE = (_MODULE_DIR.parent if not PROFILE.desktop_integration_allowed and _MODULE_DIR.name == "src"
         else _MODULE_DIR) / "dpane"
MAX_MESSAGE_BYTES = 16 * 1024


def show_error(message: str) -> bool:
    """Show plain text without markup; return False if no display is usable."""
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
        initialized, _ = Gtk.init_check(None)
        if not initialized:
            return False
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR,
                                   buttons=Gtk.ButtonsType.CLOSE,
                                   text="Dpaneの外部要求を処理できませんでした")
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()
        return True
    except (ImportError, RuntimeError, OSError, ValueError):
        return False


def main(arguments: list[str]) -> int:
    if not arguments:
        try:
            os.execv(str(DPANE), [str(DPANE)])
        except OSError as error:
            message = f"Dpaneを起動できません: {error}"
            print(message, file=sys.stderr)
            show_error(message)
            return 3

    spawn_failed = False
    try:
        # A temporary file avoids an unbounded in-memory capture of stderr.
        with tempfile.TemporaryFile() as output:
            result = subprocess.run([str(DPANE), "--", *arguments], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=output, check=False)
            output.seek(0)
            raw = output.read(MAX_MESSAGE_BYTES + 1)
    except OSError as error:
        spawn_failed = True
        code = 3
        detail = f"Dpaneを起動できません。要求は送信されていません: {error}"
    else:
        code = result.returncode
        detail = raw[:MAX_MESSAGE_BYTES].decode("utf-8", errors="replace").strip()
        if len(raw) > MAX_MESSAGE_BYTES:
            detail += "\n（出力を省略しました）"

    if code:
        if code == 1:
            heading = "一部またはすべての要求が受け付けられませんでした。"
        elif code == 2:
            heading = "要求の指定が正しくありません。"
        elif spawn_failed:
            heading = "Dpaneを起動できず、要求は送信されていません。"
        else:
            heading = "受付結果を確認できません。再試行すると重複する可能性があります。"
        message = heading + ("\n\n" + detail if detail else "")
        print(message, file=sys.stderr)
        show_error(message)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
