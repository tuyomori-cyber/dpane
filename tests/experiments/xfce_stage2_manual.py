#!/usr/bin/python3
"""Launch a disposable Thunar session with a stage-2 Dpane candidate."""

import os
import errno
from contextlib import contextmanager
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import desktop_registration


def cleanup_temporary(temporary, attempts=20, delay=0.25):
    """Wait briefly for private portal/GVFS mounts to finish disconnecting."""
    transient = {errno.ECONNABORTED, errno.ENOTCONN, errno.EBUSY, errno.ESTALE}
    for attempt in range(attempts):
        try:
            temporary.cleanup()
            return
        except OSError as error:
            if error.errno not in transient or attempt == attempts - 1:
                raise RuntimeError(f"試験用領域の削除に失敗しました: {temporary.name}: {error}") from error
            if attempt == 0:
                print("試験用領域の切断を待ってから後片付けを再試行します。", flush=True)
            time.sleep(delay)


@contextmanager
def temporary_root():
    temporary = tempfile.TemporaryDirectory(prefix="dpane-xfce-stage2-")
    try:
        yield Path(temporary.name)
    finally:
        cleanup_temporary(temporary)


def session(base: Path) -> int:
    import external_cli
    from gi.repository import Gio, GLib

    private_address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if not private_address or private_address == os.environ.get("DPANE_STAGE2_ORIGINAL_BUS"):
        raise RuntimeError("専用D-Busセッションを確認できません")
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    if external_cli._owner(bus) is not None:
        raise RuntimeError("専用セッションに既存のDpaneがあるため中止します")
    print("\n試験用Thunarを開きます。表示されたフォルダで操作してください。", flush=True)
    print("Dpaneを終了してから試験用Thunarを閉じると、試験が終了します。", flush=True)
    thunar = None
    try:
        thunar = subprocess.Popen(["thunar", str(base / "folders")])
        return thunar.wait()
    finally:
        if thunar and thunar.poll() is None:
            thunar.terminate()
            thunar.wait(timeout=5)
        owner = external_cli._owner(bus)
        if owner:
            pid = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                "GetConnectionUnixProcessID", GLib.Variant("(s)", (owner,)),
                                GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
            command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if b"--dpane-internal-gui" not in command or os.fsencode(str(ROOT / "dpane")) not in command:
                raise RuntimeError(f"試験用GUIを確認できず停止しません: PID {pid}")
            print("試験用Dpaneが残っているため終了します。", flush=True)
            os.kill(pid, signal.SIGTERM)
            limit = time.monotonic() + 8
            while external_cli._owner(bus) and time.monotonic() < limit:
                time.sleep(0.05)
            if external_cli._owner(bus):
                raise RuntimeError("試験用Dpaneが終了しません。試験用ウィンドウを閉じてください")


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--session":
        return session(Path(sys.argv[2]))
    if len(sys.argv) != 1:
        print("引数は指定しないでください。", file=sys.stderr)
        return 2
    if not os.environ.get("DISPLAY"):
        print("Xfceの画面を表示できる端末から実行してください。", file=sys.stderr)
        return 1

    with temporary_root() as base:
        apps = base / "data/applications"
        apps.mkdir(parents=True)
        config = base / "config"
        config.mkdir()
        # This is only the disposable session's default, never the user's.
        (config / "mimeapps.list").write_text("[Default Applications]\ninode/directory=thunar.desktop;\n")
        (base / "folders/日本語 空白").mkdir(parents=True)
        (base / "folders/フォルダ 二").mkdir()
        command = desktop_registration.exec_argument(str(ROOT / "src/desktop_launch.py"))
        entry = ("[Desktop Entry]\nType=Application\nName=Dpane (試験用)\n"
                 f"Exec=/usr/bin/python3 {command} %U\n"
                 f"Icon={desktop_registration.desktop_string(str(ROOT / 'icon/window-128.png'))}\n"
                 "Terminal=false\nMimeType=inode/directory;\nCategories=System;FileTools;FileManager;\n")
        desktop = apps / "io.github.tuyomori_cyber.Dpane-stage2-test.desktop"
        desktop.write_text(entry, encoding="utf-8")
        subprocess.run(["desktop-file-validate", str(desktop)], check=True)
        subprocess.run(["update-desktop-database", str(apps)], check=True)
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env = os.environ.copy()
        for name in ("CONFIG", "DATA", "STATE", "CACHE"):
            env[f"XDG_{name}_HOME"] = str(base / name.lower())
        env["XDG_RUNTIME_DIR"] = str(runtime)
        env["XDG_DATA_DIRS"] = "/usr/local/share:/usr/share"
        env["XDG_CONFIG_DIRS"] = "/etc/xdg"
        env["DPANE_STAGE2_ORIGINAL_BUS"] = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
        print(f"試験用ルート: {base}", flush=True)
        print("ユーザーのアプリ登録・MIME設定は変更しません。", flush=True)
        result = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, "--session", str(base)], env=env)
        print(f"試験セッション終了: {result.returncode}", flush=True)
        return result.returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        print(f"試験を開始・終了できません: {error}", file=sys.stderr)
        sys.exit(1)
