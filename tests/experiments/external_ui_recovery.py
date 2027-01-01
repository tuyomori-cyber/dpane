#!/usr/bin/python3
"""Run disposable WebKit recovery checks in a private D-Bus session.

The parent starts one isolated session per scenario. Each child uses temporary
XDG config/state and creates only temporary empty folders. It never connects to
the user's running Dpane. A working graphical display is required.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
MODES = ("reload", "javascript_error", "web_process_terminated")


def run_child(mode):
    if mode not in MODES:
        return 2
    with tempfile.TemporaryDirectory(prefix="dpane-recovery-test-") as temporary:
        base = Path(temporary)
        os.environ["XDG_CONFIG_HOME"] = str(base / "config")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        sys.path.insert(0, str(ROOT / "src"))
        import app
        from gi.repository import GLib

        first, second = base / "a", base / "b"
        first.mkdir()
        second.mkdir()
        program = app.DirGroupApplication(empty_start=True)
        state = {"stage": 0, "ticks": 0, "failure": None, "wait": 0}

        def fail(message):
            state["failure"] = message
            print(f"NG {mode}: {message}", flush=True)
            program.quit()
            return False

        def execute(window, script, callback=None):
            window.web_view.run_javascript(script, None, callback, None)

        def tick():
            state["ticks"] += 1
            if state["ticks"] > 200:
                return fail(f"時間切れ（段階 {state['stage']}）")
            window = program.props.active_window
            if window is None:
                return True
            stage = state["stage"]
            if stage == 0 and window.external_ui_ready:
                program.external_requests.accept_batch([str(first)], "recovery-test")
                program.start_external_requests()
                state["stage"] = 1
            elif stage == 1 and program.external_requests.pending_count() == 0:
                if mode == "javascript_error":
                    execute(window, "window.dirGroup.openExternalRequest = function(){ throw new Error('recovery test'); };")
                else:
                    execute(window, "var p=document.querySelector('#external-sidebar .path'); p.focus(); p.value+='-editing'; p.dispatchEvent(new Event('input',{bubbles:true}));")
                state["stage"] = 2
            elif stage == 2:
                program.external_requests.accept_batch([str(second)], "recovery-test")
                program.start_external_requests()
                state["stage"] = 3
            elif stage == 3 and mode == "javascript_error" and window.external_ui_failed:
                if not window.external_ui_error_dialog:
                    return fail("回復ダイアログがありません")
                state["stage"] = 4
                window.on_external_ui_error_response(window.external_ui_error_dialog, app.Gtk.ResponseType.YES)
            elif stage == 3 and mode != "javascript_error" and program.external_requests.pending_count() == 1:
                state["wait"] += 1
                if state["wait"] >= 10:
                    if not window.external_ui_inflight:
                        return fail("未完了要求が保持されていません")
                    if mode == "reload":
                        state["stage"] = 4
                        window.web_view.reload()
                    else:
                        state["stage"] = 30
                        window.web_view.terminate_web_process()
            elif stage == 30 and window.external_ui_failed and window.external_ui_error_dialog:
                state["stage"] = 4
                window.on_external_ui_error_response(window.external_ui_error_dialog, app.Gtk.ResponseType.YES)
            elif stage == 4 and window.external_ui_ready and program.external_requests.pending_count() == 0:
                state["stage"] = 5
                def check(view, result, _data):
                    try:
                        value = view.run_javascript_finish(result).get_js_value().to_string()
                        if value != str(second) or window.external_ui_inflight is not None:
                            state["failure"] = "再読み込み後のパスまたは要求状態が不正です"
                    except Exception as error:
                        state["failure"] = str(error)
                    program.quit()
                execute(window, "document.querySelector('#external-sidebar .path').value", check)
            return True

        program.connect("activate", lambda *_args: GLib.timeout_add(100, tick))
        program.run(["dpane-recovery-test"])
        if state["failure"] or state["stage"] != 5:
            print(f"NG {mode}: {state['failure'] or '途中で終了しました'}", flush=True)
            return 1
        print(f"OK {mode}: 未完了要求が回復しました", flush=True)
        return 0


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        return run_child(sys.argv[2])
    if len(sys.argv) != 1:
        print("引数なしで実行してください。", file=sys.stderr)
        return 2
    if not os.environ.get("DISPLAY"):
        print("X11の画面に接続できません。Xubuntuのデスクトップ上で実行してください。", file=sys.stderr)
        return 2
    for mode in MODES:
        print(f"実行中: {mode}", flush=True)
        try:
            result = subprocess.run(["dbus-run-session", "--", sys.executable, __file__, "--child", mode], timeout=45)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"NG {mode}: {error}", file=sys.stderr)
            return 1
        if result.returncode:
            return result.returncode
    print("すべての回復試験が完了しました。", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
