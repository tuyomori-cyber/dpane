"""Private validation worker; stdin/stdout carry bounded JSON lines."""
import json
import sys
from pathlib import Path

import external_targets

MAX_FRAME = 65536


def receive():
    data = sys.stdin.buffer.readline(MAX_FRAME + 1)
    if not data.endswith(b"\n") or len(data) > MAX_FRAME:
        raise ValueError("invalid input frame")
    return json.loads(data)


def send(value):
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
    if len(data) > MAX_FRAME:
        raise ValueError("output frame too large")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def main():
    begin = receive()
    count = begin["count"]
    cwd = Path(begin["cwd"])
    if begin["type"] != "begin" or type(count) is not int or not 1 <= count <= 256 or not cwd.is_absolute():
        raise ValueError("invalid batch")
    for index in range(count):
        target = receive()
        if target["type"] != "target" or target["index"] != index or not isinstance(target["value"], str):
            raise ValueError("invalid target")
        result = external_targets.validate_target(target["value"], cwd)
        send({"type": "result", "index": index, "argument": result.argument,
              "path": result.path, "error": result.error})
    send({"type": "done"})


if __name__ == "__main__":
    main()
