#!/usr/bin/python3
"""Run isolated display/D-Bus regressions and retain diagnostic evidence."""
import argparse
import datetime
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
SCENARIOS = ("cancel_first", "complete_first", "race_completion_cancel", "client_disconnect", "partial_reply_disconnect", "late_result", "disconnect_flush", "disconnect_flush_timeout", "fifo_wait", "ipc_partial", "ipc_oversize",
             "worker_exit", "slot_symlink", "slot_permissions", "slot_missing_race", "slot_replace_race",
             "spawn_failure", "parent_before_spawn", "parent_during_handoff")


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def run_case(backend, mode, index, args, output):
    directory = output / f"{backend}-{mode}-{index:03d}"
    directory.mkdir(mode=0o700)
    events = {"backend": backend, "scenario": mode, "started_utc": now(), "events": []}
    env = os.environ.copy()
    env["DPANE_TEST_BACKEND"] = backend
    env.pop("DPANE_TEST_BROADWAY_GDB", None)
    display = None
    result = 1
    with (directory / "display.log").open("w", encoding="utf-8") as display_log, \
         (directory / "scenario.log").open("w", encoding="utf-8") as scenario_log:
        try:
            if backend == "x11":
                read_fd, write_fd = os.pipe()
                try:
                    display = subprocess.Popen([args.xvfb, "-displayfd", str(write_fd), "-screen", "0",
                                                "1024x768x24", "-nolisten", "tcp"],
                                               pass_fds=(write_fd,), stdout=display_log, stderr=display_log)
                    os.close(write_fd)
                    write_fd = None
                    events["events"].append({"time": now(), "xvfb_pid": display.pid})
                    ready, _, _ = select.select([read_fd], [], [], 10)
                    number = os.read(read_fd, 64).strip() if ready else b""
                    if not number.isdigit():
                        raise RuntimeError(f"Xvfb did not provide a display (exit={display.poll()})")
                    env["DISPLAY"] = ":" + number.decode("ascii")
                    events["events"].append({"time": now(), "display": env["DISPLAY"]})
                finally:
                    os.close(read_fd)
                    if write_fd is not None:
                        os.close(write_fd)
            elif args.gdb:
                env["DPANE_TEST_BROADWAY_GDB"] = "1"
            command = ["dbus-run-session", "--", sys.executable, str(HERE / "validation_dbus_race.py"),
                       "--scenario", mode]
            events["command"] = command
            process = subprocess.Popen(command, env=env, stdout=scenario_log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            events["events"].append({"time": now(), "session_pid": process.pid})
            try:
                result = process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                events["events"].append({"time": now(), "timeout": True})
                os.killpg(process.pid, 15)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, 9)
                    process.wait(timeout=5)
                raise RuntimeError("scenario timed out")
            events["events"].append({"time": now(), "scenario_exit": result})
            if display and display.poll() is not None:
                raise RuntimeError(f"Xvfb exited unexpectedly: {display.returncode}")
            # Some debugger wrappers return success even when their inferior aborts.
            # Bus and WebKit helpers can emit shutdown diagnostics just after
            # the session process exits; keep their inherited log FD open.
            time.sleep(0.5)
            scenario_log.flush()
            log = (directory / "scenario.log").read_text(encoding="utf-8", errors="replace")
            if "assertion failed:" in log or "received signal SIG" in log or "Bail out!" in log:
                raise RuntimeError("display assertion or debugger signal in scenario.log")
            if "ERROR: WebKit encountered an internal error" in log:
                events.setdefault("warnings", []).append("WebKit internal error reported; inspect scenario.log")
            if result:
                raise RuntimeError(f"scenario failed: {result}")
        except (OSError, RuntimeError) as error:
            result = 1
            events["error"] = str(error)
        finally:
            if display:
                prior = display.poll()
                events["events"].append({"time": now(), "xvfb_before_cleanup": prior})
                if prior is None:
                    display.terminate()
                    try:
                        display.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        display.kill()
                        display.wait(timeout=5)
                events["events"].append({"time": now(), "xvfb_exit": display.returncode,
                                         "cleanup_requested": prior is None})
            events["finished_utc"] = now()
            events["result"] = "PASS" if result == 0 else "FAIL"
            (directory / "result.json").write_text(json.dumps(events, indent=2, ensure_ascii=False) + "\n",
                                                   encoding="utf-8")
    print(f"{events['result']} {backend} {mode} #{index}: {directory}", flush=True)
    if events.get("error"):
        print(f"  {events['error']}", flush=True)
    for warning in events.get("warnings", []):
        print(f"  WARNING: {warning}", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("x11", "broadway"), default="x11")
    parser.add_argument("--xvfb", default="Xvfb", help="Xvfb executable or absolute path")
    parser.add_argument("--scenario", choices=SCENARIOS, action="append")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--gdb", action="store_true", help="collect Broadway backtraces using gdb")
    args = parser.parse_args()
    if args.repeat < 1 or args.repeat > 100:
        parser.error("--repeat must be between 1 and 100")
    if args.gdb and args.backend != "broadway":
        parser.error("--gdb is available only with --backend broadway")
    if args.backend == "x11" and shutil.which(args.xvfb) is None:
        parser.error(f"Xvfb executable was not found: {args.xvfb}")
    output = Path(tempfile.mkdtemp(prefix="dpane-validation-diagnostics-"))
    print(f"Diagnostic logs: {output}", flush=True)
    print("Logs can contain temporary paths and environment-specific diagnostic messages.", flush=True)
    failures = 0
    for index in range(1, args.repeat + 1):
        for mode in args.scenario or SCENARIOS:
            failures += run_case(args.backend, mode, index, args, output) != 0
    print(f"Completed: {failures} failure(s); logs retained at {output}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
