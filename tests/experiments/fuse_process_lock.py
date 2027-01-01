#!/usr/bin/python3
"""FUSE worker isolation and inherited flock experiment, not Dpane code.

Run with a private D-Bus session only for consistency with other experiments;
the prototype uses a private Unix socket and has no GTK or Dpane IPC. It
creates only its own temporary mount, socket, and lock and never runs as root.
"""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from fuse_shutdown import mounted, wait_for, write_marker

SELF = str(Path(__file__).resolve())
FUSE = str(Path(__file__).with_name("fuse_shutdown.py"))


def slot(base):
    fd = os.open(base / "slot.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def worker(base, fd, mode):
    # The inherited descriptor retains the original open-file-description lock.
    os.fstat(fd)
    write_marker(base / "worker-pid", str(os.getpid()))
    try:
        if mode == "partial":
            sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
            from external_targets import validate_target
            for target in ("missing", "valid"):
                result = validate_target(str(base / target), base)
                status = "invalid" if result.error else "validated"
                print(json.dumps({"target": target, "status": status}), flush=True)
        (base / "mount" / "slow").resolve(strict=True)
        (base / "worker-finished").touch()
    finally:
        os.close(fd)
    return 0


def coordinator(base, mode):
    lock_fd = slot(base)
    if lock_fd is None:
        print("slot busy", flush=True)
        return 1
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(base / "control.sock"))
    server.listen(1)
    (base / "coordinator-ready").touch()
    try:
        connection, _ = server.accept()
        with connection:
            if connection.recv(32) != b"submit":
                raise RuntimeError("unexpected test request")
            if mode == "before_spawn":
                (base / "before-spawn").touch()
                while True:
                    time.sleep(1)
            # Only the worker inherits the slot; it does not inherit the socket.
            process = subprocess.Popen([sys.executable, SELF, "--worker", str(base), str(lock_fd), mode],
                                       pass_fds=(lock_fd,), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE if mode == "partial" else subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
            if mode == "handoff":
                (base / "handoff").touch()
                while True:
                    time.sleep(1)
            os.close(lock_fd)
            lock_fd = None
            results = []
            if mode == "partial":
                pending = b""
                while len(results) < 2:
                    if not select.select([process.stdout], [], [], 10)[0]:
                        raise RuntimeError("逐次検証結果の受信が時間切れです")
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        raise RuntimeError("検証子が途中で終了しました")
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        results.append(json.loads(line))
                (base / "progress").touch()
            while not (base / "cancel").exists():
                time.sleep(0.05)
            response = {"code": 3, "accepted": False}
            if mode == "partial":
                response["results"] = results + [{"target": "slow", "status": "unverified"}]
            connection.sendall(json.dumps(response).encode() + b"\n")
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        server.close()
    return 0


def client(base):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(15)
        connection.connect(str(base / "control.sock"))
        connection.sendall(b"submit")
        data = bytearray()
        try:
            while not data.endswith(b"\n"):
                chunk = connection.recv(4096)
                if not chunk:
                    print("result unknown", flush=True)
                    return 3
                data.extend(chunk)
        except (OSError, TimeoutError):
            print("result unknown", flush=True)
            return 3
    result = json.loads(data)
    print(json.dumps(result), flush=True)
    return result["code"]


def probe(base):
    fd = slot(base)
    if fd is None:
        return 1
    os.close(fd)
    return 0


def contender(base, number):
    fd = slot(base)
    write_marker(base / f"contender-{number}", "busy" if fd is None else "acquired")
    if fd is None:
        return 0
    try:
        deadline = time.monotonic() + 10
        while not (base / "release-contenders").exists():
            if time.monotonic() > deadline:
                return 1
            time.sleep(0.05)
    finally:
        os.close(fd)
    return 0


def lock_mechanics():
    with tempfile.TemporaryDirectory(prefix="dpane-flock-race-") as temporary:
        base = Path(temporary)
        contenders = [subprocess.Popen([sys.executable, SELF, "--contender", str(base), str(number)])
                      for number in range(8)]
        try:
            wait_for(lambda: all((base / f"contender-{number}").exists() for number in range(8)),
                     "同時取得試験")
            results = [(base / f"contender-{number}").read_text(encoding="utf-8") for number in range(8)]
            if results.count("acquired") != 1 or results.count("busy") != 7:
                raise RuntimeError(f"同時取得の結果が不正です: {results}")
            check_slot(base, 1)
            # Demonstrate the inode-replacement hazard only inside this private
            # test directory; production code must not unlink a live slot file.
            (base / "slot.lock").unlink()
            check_slot(base, 0)
            print("OK race: 同時取得8件中1件のみ成功。ロックファイル削除・再生成では二重取得が可能", flush=True)
        finally:
            (base / "release-contenders").touch()
            for process in contenders:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def check_slot(base, expected):
    result = subprocess.run([sys.executable, SELF, "--probe", str(base)],
                            capture_output=True, text=True, timeout=5)
    if result.returncode != expected:
        raise RuntimeError(f"スロット状態不一致: expected={expected}, actual={result.returncode}")


def scenario(mode):
    base = Path(tempfile.mkdtemp(prefix="dpane-flock-test-"))
    mount = base / "mount"
    mount.mkdir()
    (base / "valid").mkdir()
    fuse = parent = cli = None
    worker_pid = None
    try:
        fuse = subprocess.Popen([sys.executable, FUSE, "--fuse", str(base)])
        wait_for(lambda: (base / "fuse-ready").exists(), "FUSE起動", (fuse,))
        if not mounted(mount):
            raise RuntimeError("試験用FUSEマウントを確認できません")
        parent = subprocess.Popen([sys.executable, SELF, "--coordinator", str(base), mode])
        wait_for(lambda: (base / "coordinator-ready").exists(), "受付役起動", (parent,))
        cli = subprocess.Popen([sys.executable, SELF, "--client", str(base)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if mode == "before_spawn":
            wait_for(lambda: (base / "before-spawn").exists(), "子起動前のロック取得", (parent, cli))
            check_slot(base, 1)
            parent.kill()
            output, _ = cli.communicate(timeout=8)
            parent.wait(timeout=8)
            if cli.returncode != 3 or "result unknown" not in output:
                raise RuntimeError(f"受付役異常終了後のCLI応答が不正です: {cli.returncode} {output}")
            check_slot(base, 0)
            if (base / "worker-pid").exists():
                raise RuntimeError("子起動前にもかかわらず検証子が存在します")
            print("OK before_spawn: 子起動前の親終了でロック解放、CLIは結果不明3", flush=True)
            return 0
        wait_for(lambda: (base / "blocked").exists() and (base / "worker-pid").exists(),
                 "子プロセスのFUSE待機", (parent, cli, fuse))
        worker_pid = int((base / "worker-pid").read_text(encoding="utf-8"))
        if int((base / "blocked").read_text(encoding="utf-8")) != worker_pid:
            raise RuntimeError("試験対象へのアクセス元が検証子ではありません")
        check_slot(base, 1)
        if mode == "partial":
            wait_for(lambda: (base / "progress").exists(), "部分結果の受信", (parent, cli))
        if mode in ("cancel", "late", "partial"):
            (base / "cancel").touch()
        else:
            if mode == "handoff" and not (base / "handoff").exists():
                raise RuntimeError("親のFD保持中に終了できませんでした")
            parent.kill()
        output, _ = cli.communicate(timeout=8)
        parent.wait(timeout=8)
        if cli.returncode != 3:
            raise RuntimeError(f"CLI終了コードが不正です: {cli.returncode} {output}")
        if mode in ("cancel", "late") and json.loads(output) != {"code": 3, "accepted": False}:
            raise RuntimeError(f"中止応答が不正です: {output}")
        if mode == "partial":
            expected = {"code": 3, "accepted": False, "results": [
                {"target": "missing", "status": "invalid"},
                {"target": "valid", "status": "validated"},
                {"target": "slow", "status": "unverified"}]}
            if json.loads(output) != expected:
                raise RuntimeError(f"逐次結果と中止応答が不正です: {output}")
            print("OK partial: 不正・検証済み未受付・未検証を中止応答で区別", flush=True)
        if mode in ("crash", "handoff") and "result unknown" not in output:
            raise RuntimeError(f"応答喪失時の通知が不正です: {output}")
        if not Path(f"/proc/{worker_pid}").exists():
            raise RuntimeError("FUSE解放前に検証子が消えました")
        # Independent new processes model repeated Dpane restarts.
        for _ in range(3):
            check_slot(base, 1)
        if mode == "late":
            (base / "release").touch()
            wait_for(lambda: (base / "worker-finished").exists(), "遅延した子の正常終了")
            wait_for(lambda: subprocess.run([sys.executable, SELF, "--probe", str(base)],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
                     "正常終了後のスロット解放")
            print("OK late: 中止後に子が正常完了しても受付役は終了済み、スロットは解放", flush=True)
            return 0
        os.kill(worker_pid, signal.SIGKILL)
        check_slot(base, 1)
        print(f"OK {mode}: 受付役・CLIはFUSE解放前に終了、再起動3回とSIGKILL後もスロット保持", flush=True)
        (base / "release").touch()
        wait_for(lambda: subprocess.run([sys.executable, SELF, "--probe", str(base)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
                 "FUSE解放後のスロット解放")
        if (base / "worker-finished").exists():
            raise RuntimeError("SIGKILL後に検証子が後続処理を実行しました")
        print(f"OK {mode}: FUSE解放後にスロット解放、遅延処理なし", flush=True)
        return 0
    finally:
        (base / "release").touch()
        for process in (cli, parent):
            if process and process.poll() is None:
                process.kill()
            if process:
                process.wait(timeout=5)
        if mounted(mount):
            subprocess.run(["fusermount3", "-u", str(mount)], timeout=10, check=False)
        if fuse and fuse.poll() is None:
            fuse.terminate()
            try:
                fuse.wait(timeout=5)
            except subprocess.TimeoutExpired:
                fuse.kill()
                fuse.wait(timeout=5)
        if mounted(mount):
            raise RuntimeError(f"試験マウントが残存: fusermount3 -u {mount}")
        shutil.rmtree(base)


def main():
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        return worker(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    if len(sys.argv) == 4 and sys.argv[1] == "--coordinator":
        return coordinator(Path(sys.argv[2]), sys.argv[3])
    if len(sys.argv) == 3 and sys.argv[1] == "--client":
        return client(Path(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        return probe(Path(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "--contender":
        return contender(Path(sys.argv[2]), int(sys.argv[3]))
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario" and sys.argv[2] in ("cancel", "late", "partial", "crash", "before_spawn", "handoff"):
        try:
            return scenario(sys.argv[2])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"NG {sys.argv[2]}: {error}", file=sys.stderr, flush=True)
            return 1
    if len(sys.argv) != 1 or os.geteuid() == 0:
        print("一般ユーザーで引数なしで実行してください。", file=sys.stderr)
        return 2
    if not os.path.exists("/dev/fuse") or not os.access("/dev/fuse", os.R_OK | os.W_OK):
        print("/dev/fuse にアクセスできません。", file=sys.stderr)
        return 2
    if any(importlib.util.find_spec(name) is None for name in ("pyfuse3", "trio")):
        print("python3-pyfuse3 が必要です: sudo apt install python3-pyfuse3", file=sys.stderr)
        return 2
    if not shutil.which("fusermount3") or not shutil.which("dbus-run-session"):
        print("fusermount3 と dbus-run-session が必要です。", file=sys.stderr)
        return 2
    try:
        lock_mechanics()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"NG race: {error}", file=sys.stderr, flush=True)
        return 1
    for mode in ("cancel", "late", "partial", "crash", "before_spawn", "handoff"):
        result = subprocess.run(["dbus-run-session", "--", sys.executable, SELF, "--scenario", mode], timeout=100)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
