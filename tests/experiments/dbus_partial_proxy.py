#!/usr/bin/python3
"""Test-only one-client D-Bus relay that truncates the Submit reply."""
import os
from pathlib import Path
import select
import socket
import struct
import sys

from gi.repository import Gio


def frame_size(data):
    if len(data) < 16:
        return None
    endian = {ord("l"): "<", ord("B"): ">"}[data[0]]
    body, headers = struct.unpack_from(endian + "IxxxxI", data, 4)
    size = ((16 + headers + 7) & ~7) + body
    if size > 16 * 1024 * 1024:
        raise ValueError("unexpected D-Bus message size")
    return size


def main(base, address):
    if not address.startswith("unix:path="):
        raise ValueError("test requires a unix:path D-Bus address")
    remote_path = address[len("unix:path="):].split(",", 1)[0]
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(base / "proxy.sock"))
    listener.listen(1)
    (base / "proxy-ready").touch()
    client, _ = listener.accept()
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    upstream.connect(remote_path)
    buffers = {client: b"", upstream: b""}
    authenticated = False
    submit_serial = None
    try:
        while True:
            ready, _, _ = select.select([client, upstream], [], [], 20)
            if not ready:
                raise TimeoutError("proxy timed out")
            for source in ready:
                data = source.recv(65536)
                if not data:
                    raise EOFError("connection closed before Submit reply")
                if not authenticated and source is upstream:
                    client.sendall(data)
                    continue
                buffers[source] += data
                if not authenticated:
                    while b"\r\n" in buffers[client]:
                        line, buffers[client] = buffers[client].split(b"\r\n", 1)
                        upstream.sendall(line + b"\r\n")
                        if line == b"BEGIN":
                            authenticated = True
                            break
                    if not authenticated:
                        continue
                while (size := frame_size(buffers[source])) is not None and len(buffers[source]) >= size:
                    frame, buffers[source] = buffers[source][:size], buffers[source][size:]
                    message = Gio.DBusMessage.new_from_blob(frame, Gio.DBusCapabilityFlags.NONE)
                    if source is client:
                        if message.get_member() == "Submit":
                            submit_serial = message.get_serial()
                            (base / "submit-forwarded").touch()
                        upstream.sendall(frame)
                    elif (submit_serial is not None and message.get_reply_serial() == submit_serial
                          and message.get_message_type() == Gio.DBusMessageType.METHOD_RETURN):
                        prefix = frame[:16]
                        client.sendall(prefix)
                        (base / "partial-prefix").write_text(prefix.hex(), encoding="ascii")
                        (base / "partial-size").write_text(str(len(frame)), encoding="ascii")
                        return
                    else:
                        client.sendall(frame)
    finally:
        client.close()
        upstream.close()
        listener.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
