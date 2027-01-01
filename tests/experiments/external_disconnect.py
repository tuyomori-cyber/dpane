#!/usr/bin/python3
"""Exercise the actual CLI against an isolated GUI during acceptance failure.

Each scenario runs in its own D-Bus session and temporary XDG directories.
The production process validator uses a controlled test child for delays;
the disappearing-target case uses the production child and delays listing.
Run on an isolated display, for example: xvfb-run -a /usr/bin/python3
tests/experiments/external_disconnect.py. Confirmation is automated.
No existing Dpane instance or user file is touched.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
MODES = ("gui_exit", "bus_disconnect", "shutdown_wait", "shutdown_abort", "shutdown_partial", "client_gone", "target_disappears")


def wait_for(predicate, message, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise RuntimeError(message)


def worker(base, mode):
    sys.path.insert(0, str(ROOT / "src"))
    import validation_worker
    import external_targets

    begin = validation_worker.receive()
    cwd = Path(begin["cwd"])
    for index in range(begin["count"]):
        target = validation_worker.receive()
        if mode == "shutdown_partial" and index == 0:
            result = external_targets.validate_target(target["value"], cwd)
            validation_worker.send({"type": "result", "index": index, "argument": result.argument,
                                    "path": result.path, "error": result.error})
            continue
        (base / "received").touch()
        wait_for(lambda: (base / "release").exists(), "検証子の解放待ちが時間切れです")
        result = external_targets.validate_target(target["value"], cwd)
        validation_worker.send({"type": "result", "index": index, "argument": result.argument,
                                "path": result.path, "error": result.error})
    validation_worker.send({"type": "done"})


def server(base, mode):
    sys.path.insert(0, str(ROOT / "src"))
    import app
    import external_batch_validation
    from gi.repository import GLib

    program = app.DirGroupApplication(empty_start=True)
    validator = program.batch_validator
    original_start = validator._start_next
    original_popen = subprocess.Popen

    def start():
        def spawn(args, **kwargs):
            if mode == "target_disappears":
                return original_popen(args, **kwargs)
            return original_popen([sys.executable, __file__, "--worker", str(base), mode], **kwargs)
        external_batch_validation.subprocess.Popen = spawn
        try:
            return original_start()
        finally:
            external_batch_validation.subprocess.Popen = original_popen

    validator._start_next = start
    original_message = validator._message

    def message(job, value):
        original_message(job, value)
        if mode == "shutdown_partial" and len(job["results"]) == 1:
            (base / "first-validated").touch()

    validator._message = message
    original_listing = app.list_directory
    original_finish = program.finish_external_batch

    def finish(reply, batch):
        original_finish(reply, batch)
        if mode == "client_gone":
            (base / "accepted").touch()

    program.finish_external_batch = finish

    def listing(path):
        if mode == "target_disappears" and str(path) == str(base / "target"):
            (base / "received").touch()
            while not (base / "release").exists():
                threading.Event().wait(0.05)
        return original_listing(path)

    app.list_directory = listing

    def close_bus(*_args):
        def close():
            program.get_dbus_connection().close_sync(None)
            return False
        GLib.idle_add(close)

    signal.signal(signal.SIGTERM, close_bus)

    def mark_ready():
        window = program.props.active_window
        if window and window.external_ui_ready:
            (base / "ready").write_text("ready", encoding="utf-8")
            return False
        return True

    def activated(*_args):
        GLib.timeout_add(100, mark_ready)

    program.connect("activate", activated)

    def control():
        window = program.props.active_window
        if (mode == "client_gone" and window and (base / "accepted").exists()
                and program.external_requests.pending_count() == 0 and window.external_ui_inflight is None):
            def record_client_gone(view, result, _data):
                try:
                    path = view.run_javascript_finish(result).get_js_value().to_string()
                    data = {"path": path, "next_sequence": program.external_requests._next_sequence}
                    (base / "result").write_text(json.dumps(data), encoding="utf-8")
                except Exception as error:
                    (base / "result").write_text(json.dumps({"error": str(error)}), encoding="utf-8")
            window.web_view.run_javascript("document.querySelector('#external-sidebar .path').value", None,
                                           record_client_gone, None)
            return False
        if (mode == "target_disappears" and window and (base / "release").exists()
                and program.external_requests.pending_count() == 0
                and any(record.get("target") == str(base / "target") for record in window.error_log.records)
                and not (base / "result").exists()):
            def record(view, result, _data):
                try:
                    path = view.run_javascript_finish(result).get_js_value().to_string()
                    data = {"path": path, "records": window.error_log.snapshot()["records"]}
                    (base / "result").write_text(json.dumps(data), encoding="utf-8")
                except Exception as error:
                    (base / "result").write_text(json.dumps({"error": str(error)}), encoding="utf-8")
            window.web_view.run_javascript("document.querySelector('#external-sidebar .path').value", None, record, None)
            return False
        if window and (base / "shutdown").exists() and not (base / "shutdown-started").exists():
            window.on_window_delete(window, None)
            (base / "shutdown-started").write_text("started", encoding="utf-8")
        if window and window.shutdown_dialog and (base / "abort").exists():
            # Use the real shutdown handler and dialog, but choose YES without
            # requiring a human to interact with this disposable window.
            window.run_modal_dialog = lambda _dialog: app.Gtk.ResponseType.YES
            window.on_shutdown_response(window.shutdown_dialog, app.Gtk.ResponseType.CLOSE)
            return False
        return True

    GLib.timeout_add(50, control)
    return program.run(["dpane-disconnect-test"])


def scenario(mode):
    with tempfile.TemporaryDirectory(prefix="dpane-disconnect-test-") as temporary:
        base = Path(temporary)
        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = str(base / "config")
        env["XDG_STATE_HOME"] = str(base / "state")
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        env["XDG_RUNTIME_DIR"] = str(runtime)
        target = base / "target"
        target.mkdir()
        gui = subprocess.Popen([sys.executable, __file__, "--server", str(base), mode], env=env)
        client = None
        try:
            wait_for(lambda: (base / "ready").exists() or gui.poll() is not None, "GUI起動待ちが時間切れです")
            if gui.poll() is not None:
                raise RuntimeError(f"GUIが起動前に終了しました: {gui.returncode}")
            if mode == "target_disappears":
                baseline = base / "baseline"
                baseline.mkdir()
                first = subprocess.run([sys.executable, str(ROOT / "dpane"), str(baseline)], env=env,
                                       capture_output=True, text=True, timeout=10)
                if first.returncode != 0:
                    raise RuntimeError(f"初期要求に失敗しました: {first.stderr}")
            targets = [str(base / "missing"), str(target)] if mode == "shutdown_partial" else [str(target)]
            client = subprocess.Popen([sys.executable, str(ROOT / "dpane"), *targets],
                                      env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            wait_for(lambda: (base / "received").exists() or client.poll() is not None,
                     "要求の受信待ちが時間切れです")
            if not (base / "received").exists():
                raise RuntimeError(f"要求受信前にCLIが終了しました: {client.communicate()}")
            if mode == "client_gone":
                client.kill()
                client.wait(timeout=5)
                (base / "release").touch()
                wait_for(lambda: (base / "result").exists() or gui.poll() is not None,
                         "呼び出し元消失後の処理が時間切れです")
                if gui.poll() is not None:
                    raise RuntimeError(f"呼び出し元の終了後にGUIが終了しました: {gui.returncode}")
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                if result != {"path": str(target), "next_sequence": 2}:
                    raise RuntimeError(f"呼び出し元消失後の表示・受付回数が不正です: {result}")
                print("OK client_gone: 送信元終了後もGUIは要求を1回受理し、対象を表示", flush=True)
                return 0
            if mode == "target_disappears":
                stdout, stderr = client.communicate(timeout=10)
                if client.returncode != 0:
                    raise RuntimeError(f"対象消失前の受付に失敗しました: {client.returncode}, {stderr!r}")
                target.rmdir()
                (base / "release").touch()
                wait_for(lambda: (base / "result").exists(), "対象消失後の処理が時間切れです")
                result = json.loads((base / "result").read_text(encoding="utf-8"))
                if result.get("path") != str(baseline) or not any(
                        record.get("target") == str(target) for record in result.get("records", [])):
                    raise RuntimeError(f"現在の場所またはエラー履歴が不正です: {result}")
                print("OK target_disappears: 受付は0、表示先を維持して消失をエラー履歴に記録", flush=True)
                return 0
            if mode.startswith("shutdown_"):
                (base / "shutdown").touch()
                wait_for(lambda: (base / "shutdown-started").exists(), "終了待機の開始が時間切れです")
                rejected = subprocess.run([sys.executable, str(ROOT / "dpane"), str(target)], env=env,
                                          capture_output=True, text=True, timeout=10)
                if rejected.returncode != 1 or "終了中" not in rejected.stderr:
                    raise RuntimeError(f"終了中の拒否が不正です: {rejected.returncode}, {rejected.stderr!r}")
                if client.poll() is not None or gui.poll() is not None:
                    raise RuntimeError("検証中の要求を待たずに終了しました")
                if mode == "shutdown_partial":
                    wait_for(lambda: (base / "first-validated").exists(), "部分結果の受信待ちが時間切れです")
                (base / ("release" if mode == "shutdown_wait" else "abort")).touch()
                if mode == "shutdown_partial":
                    stdout, stderr = client.communicate(timeout=15)
                    if (client.returncode != 3 or "受理されていません" not in stderr
                            or str(base / "missing") not in stderr or str(target) not in stderr
                            or "検証未完了" not in stderr):
                        raise RuntimeError(f"部分結果またはCLI応答が不正です: {client.returncode}, {stderr!r}")
                    gui.wait(timeout=15)
                    if gui.returncode != 0:
                        raise RuntimeError(f"GUIが異常終了しました: {gui.returncode}")
                    print("OK shutdown_partial: 中止3、検証済みエラーと未完了対象を通知", flush=True)
                    return 0
            elif mode == "gui_exit":
                gui.kill()
            else:
                gui.send_signal(signal.SIGTERM)
            stdout, stderr = client.communicate(timeout=15)
            if mode == "shutdown_wait":
                if client.returncode != 0:
                    raise RuntimeError(f"待機中の受付結果が不正です: {client.returncode}, {stderr!r}")
                gui.wait(timeout=15)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUIが異常終了しました: {gui.returncode}")
                print("OK shutdown_wait: 新規要求を拒否し、検証・受付済み処理を待って終了", flush=True)
                return 0
            if mode == "shutdown_abort":
                if client.returncode != 3 or "受理されていません" not in stderr:
                    raise RuntimeError(f"中止応答が不正です: {client.returncode}, {stderr!r}")
                gui.wait(timeout=15)
                if gui.returncode != 0:
                    raise RuntimeError(f"GUIが異常終了しました: {gui.returncode}")
                print("OK shutdown_abort: 明示中止を未受付3で通知", flush=True)
                return 0
            if client.returncode != 3 or "要求送信後" not in stderr or "重複" not in stderr:
                raise RuntimeError(f"受付結果不明の通知が不正です: {client.returncode}, {stdout!r}, {stderr!r}")
            # An automatic resend could start a new GUI. Check the bus owner
            # after the client has returned, using the real CLI helper.
            sys.path.insert(0, str(ROOT / "src"))
            import external_cli
            from gi.repository import Gio
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            if external_cli._owner(bus) is not None:
                raise RuntimeError("切断後もDpaneのD-Bus名が所有されています")
            print(f"OK {mode}: 送信後の結果不明を終了コード3で通知、GUIの自動再起動なし", flush=True)
            return 0
        finally:
            (base / "release").touch()
            for process in (client, gui):
                if process is not None and process.poll() is None:
                    process.kill()
                if process is not None:
                    process.wait(timeout=5)


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--worker" and sys.argv[3] in MODES:
        return worker(Path(sys.argv[2]), sys.argv[3])
    if len(sys.argv) == 4 and sys.argv[1] == "--server" and sys.argv[3] in MODES:
        return server(Path(sys.argv[2]), sys.argv[3])
    if len(sys.argv) == 3 and sys.argv[1] == "--scenario" and sys.argv[2] in MODES:
        try:
            return scenario(sys.argv[2])
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"NG {sys.argv[2]}: {error}", file=sys.stderr, flush=True)
            return 1
    if len(sys.argv) != 1 or not os.environ.get("DISPLAY"):
        print("X11または隔離ディスプレイ上で引数なしで実行してください。", file=sys.stderr)
        return 2
    for mode in MODES:
        print(f"実行中: {mode}", flush=True)
        result = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, "--scenario", mode], timeout=60)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
