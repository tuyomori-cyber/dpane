#!/usr/bin/python3
"""Isolated FUSE/real Dpane CLI shutdown experiment; no sudo required.

The parent creates a private temporary mount and one D-Bus session per case.
Only the test's child processes and test mount are touched. Never run as root.
"""
import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
MODES = ("wait", "abort", "abort_late", "probe", "restart", "saturation", "client_gone")
TIMEOUT = 25


def write_marker(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)


def wait_for(predicate, message, processes=()):
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        if predicate():
            return
        for process in processes:
            if process.poll() is not None:
                raise RuntimeError(f"{message}: 子プロセスが終了しました ({process.returncode})")
        time.sleep(0.05)
    raise RuntimeError(f"{message}: 時間切れ")


def fuse_server(base):
    import pyfuse3
    import trio

    class Filesystem(pyfuse3.Operations):
        async def getattr(self, inode, ctx=None):
            if inode not in (pyfuse3.ROOT_INODE, pyfuse3.ROOT_INODE + 1):
                raise pyfuse3.FUSEError(errno.ENOENT)
            entry = pyfuse3.EntryAttributes()
            entry.st_ino = inode
            entry.st_mode = stat.S_IFDIR | 0o755
            entry.st_nlink = 2
            entry.st_uid, entry.st_gid = os.getuid(), os.getgid()
            entry.entry_timeout = entry.attr_timeout = 0
            return entry

        async def lookup(self, parent_inode, name, ctx):
            if name in (b".", b".."):
                return await self.getattr(pyfuse3.ROOT_INODE, ctx)
            if parent_inode != pyfuse3.ROOT_INODE or name not in (b"slow", b"slow0", b"slow1", b"slow2", b"slow3"):
                raise pyfuse3.FUSEError(errno.ENOENT)
            write_marker(base / "blocked", str(ctx.pid))
            # Safety deadline, not a proposal for Dpane's timeout.
            with trio.move_on_after(40) as cancel:
                while not (base / "release").exists():
                    await trio.sleep(0.05)
            if cancel.cancelled_caught:
                raise pyfuse3.FUSEError(errno.ETIMEDOUT)
            (base / "fuse-released").touch()
            return await self.getattr(pyfuse3.ROOT_INODE + 1, ctx)

        async def opendir(self, inode, ctx):
            if inode not in (pyfuse3.ROOT_INODE, pyfuse3.ROOT_INODE + 1):
                raise pyfuse3.FUSEError(errno.ENOENT)
            return inode

        async def readdir(self, fh, start_id, token):
            if fh == pyfuse3.ROOT_INODE and start_id == 0:
                pyfuse3.readdir_reply(token, b"slow", await self.getattr(pyfuse3.ROOT_INODE + 1), 1)

    options = set(pyfuse3.default_options)
    options.add("fsname=dpane-isolated-test")
    pyfuse3.init(Filesystem(), str(base / "mount"), options)
    try:
        (base / "fuse-ready").touch()
        trio.run(pyfuse3.main)
    finally:
        pyfuse3.close(unmount=False)
    return 0


def gui_server(base, mode):
    sys.path.insert(0, str(ROOT / "src"))
    import app
    from gi.repository import GLib

    program = app.DirGroupApplication(empty_start=True)
    if mode == "abort_late":
        # Keep the event loop alive after the window closes so the test can
        # observe the original child being reaped after the FUSE response.
        program.hold()
    if mode == "client_gone":
        original_finish = program.finish_external_batch
        def finish(reply, batch):
            original_finish(reply, batch)
            write_marker(base / "accepted", str(program.external_requests._next_sequence))
        program.finish_external_batch = finish
    write_marker(base / "gui-pid", str(os.getpid()))

    def tick():
        if mode == "abort_late" and (base / "inspect").exists():
            if program.batch_validator.children:
                return True
            result = {"next_sequence": program.external_requests._next_sequence,
                      "pending_batches": program.batch_validator.pending_count(),
                      "pending_requests": program.external_requests.pending_count()}
            write_marker(base / "late-state", json.dumps(result))
            program.quit()
            return False
        window = program.props.active_window
        if not window:
            return True
        if window.external_ui_ready and not (base / "gui-ready").exists():
            (base / "gui-ready").touch()
        if (base / "shutdown").exists() and not (base / "waiting").exists():
            blocked = window.on_window_delete(window, None)
            result = {"blocked": blocked, "batches": program.batch_validator.pending_count(),
                      "requests": program.external_requests.pending_count(),
                      "dialog": window.shutdown_dialog is not None}
            write_marker(base / "waiting", json.dumps(result))
        if mode in ("abort", "abort_late") and window.shutdown_dialog and (base / "abort").exists():
            # Exercise the actual confirmation handler without manual clicks.
            window.run_modal_dialog = lambda _dialog: app.Gtk.ResponseType.YES
            window.on_shutdown_response(window.shutdown_dialog, app.Gtk.ResponseType.CLOSE)
            (base / "abort-handled").touch()
            return mode == "abort_late"
        return True

    program.connect("activate", lambda *_args: GLib.timeout_add(50, tick))
    code = program.run(["dpane-fuse-test"])
    (base / "gui-loop-returned").touch()
    return code


def syscall_probe(base):
    """Isolate process exit from GTK, D-Bus, and Python's normal shutdown."""
    import threading

    def blocked_lookup():
        (base / "mount" / "slow").resolve(strict=True)

    threading.Thread(target=blocked_lookup, daemon=True).start()
    while not (base / "exit-probe").exists():
        time.sleep(0.05)
    os._exit(0)


def mounted(path):
    # TemporaryDirectory's name has no mountinfo escaping characters.
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        return any(line.split()[4] == str(path) for line in stream)


def task_diagnostics(pid, thread_id):
    details = []
    for tid in (pid, thread_id):
        task = Path(f"/proc/{pid}/task/{tid}")
        try:
            lines = (task / "status").read_text(encoding="utf-8").splitlines()
            state = next(line for line in lines if line.startswith("State:"))
            wait_channel = (task / "wchan").read_text(encoding="utf-8").strip()
            details.append(f"tid={tid} {state} wchan={wait_channel}")
        except (OSError, StopIteration) as error:
            details.append(f"tid={tid} 取得失敗: {error}")
    return "; ".join(details)


def scenario(mode):
    base = Path(tempfile.mkdtemp(prefix="dpane-fuse-test-"))
    mount = base / "mount"
    mount.mkdir()
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(base / "config")
    env["XDG_STATE_HOME"] = str(base / "state")
    runtime = base / "runtime"
    runtime.mkdir(mode=0o700)
    env["XDG_RUNTIME_DIR"] = str(runtime)
    fuse = gui = client = None
    try:
        fuse = subprocess.Popen([sys.executable, __file__, "--fuse", str(base)], env=env)
        wait_for(lambda: (base / "fuse-ready").exists(), "FUSE起動", (fuse,))
        if not mounted(mount):
            raise RuntimeError("試験用FUSEマウントを確認できません")
        if mode == "probe":
            gui = subprocess.Popen([sys.executable, __file__, "--probe", str(base)], env=env)
            wait_for(lambda: (base / "blocked").exists(), "FUSEの対象確認", (fuse, gui))
            origin_pid = int((base / "blocked").read_text(encoding="utf-8"))
            if not Path(f"/proc/{gui.pid}/task/{origin_pid}").exists():
                raise RuntimeError("検証スレッドが試験プロセスに属していません")
            (base / "exit-probe").touch()
            try:
                gui.wait(timeout=5)
                print("probe: FUSE応答前にプロセスが終了しました", flush=True)
            except subprocess.TimeoutExpired:
                print("probe: os._exit後もFUSE応答前はプロセスが残存: "
                      + task_diagnostics(gui.pid, origin_pid), flush=True)
            (base / "release").touch()
            gui.wait(timeout=10)
            print("probe: FUSE応答後にプロセスを回収", flush=True)
            return 0
        gui = subprocess.Popen([sys.executable, __file__, "--gui", str(base), mode], env=env)
        wait_for(lambda: (base / "gui-ready").exists(), "試験GUI起動", (fuse, gui))
        gui_pid = int((base / "gui-pid").read_text(encoding="utf-8"))
        targets = [str(mount / ("slow0" if mode == "saturation" else "slow"))]
        if mode in ("abort", "abort_late"):
            targets = [str(base / "missing"), str(base), *targets]
        client = subprocess.Popen([sys.executable, str(ROOT / "dpane"), *targets], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(lambda: (base / "blocked").exists(), "FUSEの対象確認", (fuse, gui, client))
        origin_pid = int((base / "blocked").read_text(encoding="utf-8"))
        worker_status = Path(f"/proc/{origin_pid}/status").read_text(encoding="utf-8")
        if f"PPid:\t{gui_pid}\n" not in worker_status:
            raise RuntimeError(f"検証子がGUIの子プロセスではありません: {origin_pid}")
        if mode == "client_gone":
            client.kill()
            client.wait(timeout=5)
            (base / "release").touch()
            wait_for(lambda: (base / "accepted").exists(), "CLI消失後の受付", (fuse, gui))
            if (base / "accepted").read_text(encoding="utf-8") != "2":
                raise RuntimeError("CLI消失後の受付が1件ではありません")
            after = subprocess.run([sys.executable, str(ROOT / "dpane"), str(base)], env=env,
                                   capture_output=True, text=True, timeout=10)
            if after.returncode != 0:
                raise RuntimeError(f"CLI消失後の本体が要求を処理できません: {after.returncode} {after.stderr}")
            print("OK client_gone: CLI消失後も1回だけ受付し、後続要求を処理", flush=True)
            return 0
        if mode == "saturation":
            worker_pids = []
            current_worker = origin_pid
            for index in range(4):
                worker_pids.append(current_worker)
                gui.kill()
                gui.wait(timeout=5)
                _out, err = client.communicate(timeout=5)
                if client.returncode != 3:
                    raise RuntimeError(f"異常終了後のCLI結果が不正: {client.returncode} {err}")
                (base / "gui-ready").unlink()
                (base / "blocked").unlink(missing_ok=True)
                gui = subprocess.Popen([sys.executable, __file__, "--gui", str(base), mode], env=env)
                wait_for(lambda: (base / "gui-ready").exists(), "GUI再起動", (fuse, gui))
                if index < 3:
                    client = subprocess.Popen([sys.executable, str(ROOT / "dpane"), str(mount / f"slow{index + 1}")],
                                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    def blocked_worker():
                        for entry in Path("/proc").iterdir():
                            if not entry.name.isdigit():
                                continue
                            try:
                                status = (entry / "status").read_text(encoding="utf-8")
                                command = (entry / "cmdline").read_bytes()
                            except OSError:
                                continue
                            if (f"PPid:\t{gui.pid}\n" in status and "State:\tD" in status
                                    and b"validation_worker.py" in command):
                                return int(entry.name)
                        return None
                    wait_for(blocked_worker, "検証子のFS待機", (fuse, gui, client))
                    current_worker = blocked_worker()
                    if current_worker is None:
                        raise RuntimeError("検証子のFS待機状態が変化しました")
            if len(set(worker_pids)) != 4 or not all(Path(f"/proc/{pid}").exists() for pid in worker_pids):
                raise RuntimeError(f"4個の残存子を確認できません: {worker_pids}")
            after = subprocess.run([sys.executable, str(ROOT / "dpane"), str(base)], env=env,
                                   capture_output=True, text=True, timeout=10)
            if after.returncode != 1 or "すべて使用中" not in after.stderr:
                raise RuntimeError(f"上限到達時の拒否が不正: {after.returncode} {after.stderr}")
            (base / "release").touch()
            print("OK saturation: 再起動を4回繰り返し、5回目を未受付1で拒否", flush=True)
            return 0
        if mode == "restart":
            gui.kill()
            gui.wait(timeout=5)
            _out, err = client.communicate(timeout=5)
            if client.returncode != 3:
                raise RuntimeError(f"本体異常終了後のCLI結果が不正です: {client.returncode} {err}")
            if not Path(f"/proc/{origin_pid}").exists():
                raise RuntimeError("FUSE応答前に検証子が消えました")
            # The new process sees one occupied slot and exactly three free ones.
            script = ("import os,validation_slots; "
                      "fds=[validation_slots.acquire_slot() for _ in range(3)]; "
                      "\ntry: validation_slots.acquire_slot()\n"
                      "except validation_slots.SlotError: pass\n"
                      "else: raise SystemExit('unexpected fourth free slot')\n"
                      "for fd in fds: os.close(fd)\n")
            check = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env,
                                   capture_output=True, text=True, timeout=5)
            if check.returncode:
                raise RuntimeError(f"残存子のスロット認識に失敗: {check.stderr}")
            (base / "gui-ready").unlink()
            gui = subprocess.Popen([sys.executable, __file__, "--gui", str(base), mode], env=env)
            wait_for(lambda: (base / "gui-ready").exists(), "GUI再起動", (fuse, gui))
            after = subprocess.run([sys.executable, str(ROOT / "dpane"), str(base)], env=env,
                                   capture_output=True, text=True, timeout=10)
            if after.returncode != 0:
                raise RuntimeError(f"再起動後の正常要求が失敗: {after.returncode} {after.stderr}")
            if not Path(f"/proc/{origin_pid}").exists():
                raise RuntimeError("FUSE解放前に残存子が消えました")
            (base / "release").touch()
            print("OK restart: 本体異常終了後の残存ロックと、再起動後の正常受付を確認", flush=True)
            return 0
        (base / "shutdown").touch()
        wait_for(lambda: (base / "waiting").exists(), "終了待機", (fuse, gui, client))
        state = json.loads((base / "waiting").read_text(encoding="utf-8"))
        if state != {"blocked": True, "batches": 1, "requests": 0, "dialog": True}:
            raise RuntimeError(f"終了待機の状態が不正です: {state}")
        rejected = subprocess.run([sys.executable, str(ROOT / "dpane"), str(base)], env=env,
                                  capture_output=True, text=True, timeout=10)
        if rejected.returncode != 1 or "終了中" not in rejected.stderr:
            raise RuntimeError(f"終了中の拒否が不正です: {rejected.returncode} {rejected.stderr}")
        if client.poll() is not None or gui.poll() is not None:
            raise RuntimeError("FUSEの応答前にGUIまたはCLIが終了しました")
        if mode == "wait":
            (base / "release").touch()
            _out, err = client.communicate(timeout=15)
            if client.returncode != 0:
                raise RuntimeError(f"待機後の受付が不正です: {client.returncode} {err}")
            gui.wait(timeout=15)
            print("OK wait: FUSE応答まで待機し、受付0と処理完了後の終了を確認", flush=True)
        elif mode == "abort_late":
            (base / "abort").touch()
            wait_for(lambda: (base / "abort-handled").exists(), "明示中止操作", (fuse, gui))
            _out, err = client.communicate(timeout=5)
            if (client.returncode != 3 or "中止" not in err or "受理されていません" not in err
                    or str(base / "missing") not in err or "検証済み・受付未確定" not in err
                    or "検証未完了" not in err):
                raise RuntimeError(f"中止後の結果が不正です: {client.returncode} {err}")
            if not Path(f"/proc/{origin_pid}").exists() or gui.poll() is not None:
                raise RuntimeError("FUSE解除前に検証子または試験GUIが消えました")
            (base / "release").touch()
            wait_for(lambda: (base / "fuse-released").exists(), "FUSE遅延応答", (fuse, gui))
            (base / "inspect").touch()
            wait_for(lambda: (base / "late-state").exists(), "遅延応答後の子回収と状態確認", (fuse, gui))
            result = json.loads((base / "late-state").read_text(encoding="utf-8"))
            if result != {"next_sequence": 1, "pending_batches": 0, "pending_requests": 0}:
                raise RuntimeError(f"中止後の受付状態が不正です: {result}")
            gui.wait(timeout=10)
            if gui.returncode != 0:
                raise RuntimeError(f"試験GUIが異常終了しました: {gui.returncode}")
            print(f"OK abort_late: FUSE復旧・検証子回収後も未受付、CLI 3: {result}", flush=True)
        else:
            (base / "abort").touch()
            deadline = time.monotonic() + 5
            wait_for(lambda: (base / "abort-handled").exists() or gui.poll() is not None,
                     "明示中止操作", (fuse,))
            try:
                gui.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                # Release only this test mount, then collect what happened.
                # This keeps an unsuccessful test from leaving a stuck mount.
                loop_returned = (base / "gui-loop-returned").exists()
                if os.environ.get("DPANE_FUSE_TRACE") == "1":
                    print("試験GUIのOSスレッド状態: " + task_diagnostics(gui_pid, origin_pid),
                          file=sys.stderr, flush=True)
                (base / "release").touch()
                try:
                    _out, err = client.communicate(timeout=10)
                    gui.wait(timeout=10)
                    result = f"解放後のCLI={client.returncode}, 出力={err.strip()}"
                except subprocess.TimeoutExpired:
                    result = "解放後もGUIまたはCLIが終了しません"
                raise RuntimeError(f"明示中止後もFUSE応答前にはGUIが終了しませんでした"
                                   f"（GTKメインループ終了={loop_returned}）。{result}")
            _out, err = client.communicate(timeout=max(0.01, deadline - time.monotonic()))
            if (client.returncode != 3 or "中止" not in err or "受理されていません" not in err
                    or str(base / "missing") not in err or "検証済み・受付未確定" not in err
                    or "検証未完了" not in err):
                raise RuntimeError(f"中止後の結果が不正です: {client.returncode} {err}")
            (base / "release").touch()
            print("OK abort: FUSE応答前に本体とCLIが終了し、未受理確定3を通知", flush=True)
        return 0
    finally:
        (base / "release").touch()
        for process in (client, gui):
            if process and process.poll() is None:
                process.kill()
            if process:
                process.wait(timeout=5)
        if mounted(mount):
            try:
                deadline = time.monotonic() + 5
                while True:
                    result = subprocess.run(["fusermount3", "-u", str(mount)], capture_output=True, text=True, timeout=10)
                    if result.returncode == 0 or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
                if result.returncode:
                    print(f"マウント解除失敗: {result.stderr.strip()}", file=sys.stderr)
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f"マウント解除失敗: {error}", file=sys.stderr)
        if fuse and fuse.poll() is None:
            fuse.send_signal(signal.SIGTERM)
            try:
                fuse.wait(timeout=5)
            except subprocess.TimeoutExpired:
                fuse.kill()
                fuse.wait(timeout=5)
        if mounted(mount):
            print(f"試験用マウントが残っています。手動で解除してください: fusermount3 -u {mount}", file=sys.stderr)
            raise RuntimeError("試験用マウントを解除できません")
        shutil.rmtree(base)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--fuse":
        return fuse_server(Path(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        return syscall_probe(Path(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "--gui" and sys.argv[3] in MODES:
        return gui_server(Path(sys.argv[2]), sys.argv[3])
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario" and sys.argv[2] in MODES:
        try:
            return scenario(sys.argv[2])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"NG {sys.argv[2]}: {error}", file=sys.stderr, flush=True)
            return 1
    if len(sys.argv) != 1 or os.geteuid() == 0 or not os.environ.get("DISPLAY"):
        print("一般ユーザーでXubuntuのデスクトップから引数なしで実行してください。", file=sys.stderr)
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
    for mode in ("wait", "abort", "abort_late", "restart", "saturation", "client_gone"):
        print(f"実行中: {mode}", flush=True)
        result = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, "--scenario", mode], timeout=100)
        if result.returncode:
            return result.returncode
    print("すべてのFUSE試験が完了しました。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
