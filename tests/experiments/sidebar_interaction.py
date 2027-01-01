#!/usr/bin/python3
"""Check sidebar behavior in real WebKit on a disposable D-Bus session."""
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def main():
    with tempfile.TemporaryDirectory(prefix="dpane-sidebar-ui-") as directory:
        base = Path(directory)
        runtime = base / "runtime"
        runtime.mkdir(mode=0o700)
        os.environ.update(XDG_CONFIG_HOME=str(base / "config"), XDG_STATE_HOME=str(base / "state"),
                          XDG_RUNTIME_DIR=str(runtime))
        import app
        from gi.repository import GLib

        program = app.DirGroupApplication(empty_start=True)
        program.initial_paths = [str(base)]
        state = {"stage": 0, "ticks": 0, "failure": None}
        path = json.dumps(str(base))

        def run_script(window, script, next_stage):
            state["stage"] = -1
            def done(view, result, _data):
                try:
                    result_text = view.run_javascript_finish(result).get_js_value().to_string()
                    result_value = json.loads(result_text)
                    if result_value is not True:
                        raise ValueError(str(result_value))
                    state["stage"] = next_stage
                except Exception as error:
                    state["failure"] = str(error)
                    program.quit()
            window.web_view.run_javascript(script, None, done, None)

        def tick():
            state["ticks"] += 1
            if state["ticks"] > 300:
                state["failure"] = f"timeout at stage {state['stage']}"
                program.quit()
                return False
            window = program.props.active_window
            if window is None or not window.external_ui_ready:
                return True
            if state["stage"] == 0:
                run_script(window, f"""(() => {{
                  const p = document.querySelector('#workspace .path');
                  if (!p || !p.value) return JSON.stringify('normal pane not loaded');
                  p.focus(); p.value += '-editing';
                  window.dirGroup.externalAccepted(1);
                  const side = document.querySelector('#external-sidebar');
                  if (side.hidden || document.activeElement !== p) return JSON.stringify('open/focus');
                  window.dirGroup.openExternalRequest({{sequence:1, path:{path}, listing:{{path:{path},entries:[]}}}});
                  if (side.querySelector('.path').value !== {path} || !p.value.endsWith('-editing'))
                    return JSON.stringify('normal editing');
                  const s = side.querySelector('.path'); s.focus(); s.value += '-editing';
                  window.dirGroup.externalAccepted(2);
                  window.dirGroup.openExternalRequest({{sequence:2,path:'/tmp',listing:{{path:'/tmp',entries:[]}}}});
                  side.querySelector('.close-pane').click();
                  window.dirGroup.externalAccepted(3);
                  if (side.hidden || !s.value.endsWith('-editing') || side.querySelector('.external-pending-notice').hidden)
                    return JSON.stringify('restore/pending');
                  s.dispatchEvent(new KeyboardEvent('keydown', {{key:'Escape',bubbles:true}}));
                  return JSON.stringify(true);
                }})()""", 1)
            elif state["stage"] == 1:
                run_script(window, f"""(() => {{
                  const side = document.querySelector('#external-sidebar');
                  const s = side.querySelector('.path');
                  if (s.value !== '/tmp') return JSON.stringify('pending request not applied');
                  window.dirGroup.openExternalRequest({{sequence:3,path:{path},listing:{{path:{path},entries:[]}}}});
                  if (s.value !== {path} || !side.querySelector('.external-pending-notice').hidden)
                    return JSON.stringify('latest request');
                  const resize = document.querySelector('#sidebar-resizer');
                  const before = parseFloat(side.style.flexBasis);
                  resize.dispatchEvent(new KeyboardEvent('keydown', {{key:'ArrowLeft',bubbles:true}}));
                  if (parseFloat(side.style.flexBasis) !== before + 20 || resize.hidden || side.getBoundingClientRect().width <= 0)
                    return JSON.stringify('sidebar width');
                  document.querySelector('#workspace .close-pane').click();
                  if (side.hidden || document.querySelector('#workspace .pane')) return JSON.stringify('last normal pane');
                  document.querySelector('#open-sidebar-normal').click();
                  if (!document.querySelector('#workspace .pane')) return JSON.stringify('create normal pane');
                  return JSON.stringify(true);
                }})()""", 2)
            elif state["stage"] == 2:
                program.quit()
                return False
            return True

        program.connect("activate", lambda *_args: GLib.timeout_add(100, tick))
        program.run(["dpane-sidebar-ui-test"])
        if state["failure"] or state["stage"] != 2:
            print(f"NG sidebar: {state['failure'] or 'incomplete'}", file=sys.stderr)
            return 1
        print("OK sidebar: real WebKit layout, pending requests, resize and normal pane")
        return 0


if __name__ == "__main__":
    sys.exit(main())
