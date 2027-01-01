"""Command-line client for the existing single-instance GUI's private session API."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from gi.repository import Gio, GLib

from application_profile import PROFILE
import external_targets

_MODULE_DIR = Path(__file__).resolve().parent
DPANE = (_MODULE_DIR.parent if not PROFILE.desktop_integration_allowed and _MODULE_DIR.name == "src"
         else _MODULE_DIR) / "dpane"

PROTOCOL_VERSION = 1
BUS_NAME = PROFILE.application_id
OBJECT_PATH = "/local/dirgroup/webui/External"
INTERFACE = "local.dirgroup.webui.External"
INTROSPECTION = """<node><interface name='local.dirgroup.webui.External'>
<method name='Ready'/>
<method name='GetProtocolVersion'><arg type='u' direction='out'/></method>
<method name='Submit'><arg type='s' direction='in'/><arg type='s' direction='out'/></method>
</interface></node>"""


def _call(bus, destination, method, parameters=None, result_type=None, timeout=1000):
    return bus.call_sync(destination, OBJECT_PATH, INTERFACE, method, parameters,
                         GLib.VariantType.new(result_type) if result_type else None,
                         Gio.DBusCallFlags.NO_AUTO_START, timeout, None)


def _owner(bus):
    try:
        return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                             "GetNameOwner", GLib.Variant("(s)", (BUS_NAME,)),
                             GLib.VariantType.new("(s)"), Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
    except GLib.Error:
        return None


def main(arguments: list[str]) -> int:
    _, error = external_targets.parse_arguments(arguments)
    if error:
        print(f"Dpane: {error}", file=sys.stderr)
        return 2
    try:
        cwd = os.getcwd()
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if _owner(bus) is None:
            # The installed formal entry supplies this descriptor only while
            # it holds a verified shared installation lock.  Passing it to
            # the GUI makes that lock survive this short-lived CLI client;
            # ordinary development launches have no such environment value.
            lock_fd = os.environ.get("DPANE_INSTALL_LOCK_FD")
            pass_fds = ()
            if lock_fd is not None:
                if not lock_fd.isdecimal():
                    raise ValueError("インストールロック記述子が不正です")
                descriptor = int(lock_fd)
                os.fstat(descriptor)
                pass_fds = (descriptor,)
            subprocess.Popen([sys.executable, "-B", str(DPANE), "--dpane-internal-gui"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, pass_fds=pass_fds)
        deadline = time.monotonic() + 10
        destination = None
        while time.monotonic() < deadline:
            destination = _owner(bus)
            if destination:
                try:
                    _call(bus, destination, "Ready", timeout=300)
                    break
                except GLib.Error:
                    pass
            time.sleep(0.04)
        else:
            print("Dpane: GUIに接続できません。要求は送信されていません。", file=sys.stderr)
            return 3
    except (GLib.Error, OSError, ValueError) as error:
        print(f"Dpane: GUIを起動または接続できません。要求は送信されていません: {error}", file=sys.stderr)
        return 3
    try:
        version = _call(bus, destination, "GetProtocolVersion", result_type="(u)", timeout=1000).unpack()[0]
    except (GLib.Error, ValueError, TypeError, IndexError, AttributeError) as error:
        print(f"Dpane: 接続先の通信バージョンを確認できません。要求は送信されていません: {error}", file=sys.stderr)
        return 3
    if type(version) is not int or version != PROTOCOL_VERSION:
        print(f"Dpane: 接続先の通信バージョンが非対応です（接続先: {version}、必要: {PROTOCOL_VERSION}）。要求は送信されていません。", file=sys.stderr)
        return 1
    try:
        payload = json.dumps({"arguments": arguments, "cwd": cwd}, ensure_ascii=True)
        reply = _call(bus, destination, "Submit", GLib.Variant("(s)", (payload,)), "(s)", timeout=2147483647)
        result = json.loads(reply.unpack()[0])
        code = result.get("code")
        message = result.get("message")
        if type(code) is not int or code not in (0, 1, 2, 3) or not isinstance(message, str):
            raise ValueError("不正な受付応答")
        if message:
            print(message, end="", file=sys.stderr)
        return code
    except (GLib.Error, ValueError, TypeError, AttributeError, json.JSONDecodeError) as error:
        print(f"Dpane: 要求送信後に受付結果を取得できません。再試行すると重複する可能性があります: {error}", file=sys.stderr)
        return 3
