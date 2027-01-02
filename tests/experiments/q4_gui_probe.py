"""Exercise the product WebKit UI in the disposable Q4 namespace only."""
import os
import sys
import time

sys.path[:0] = ['/probe', '/repo/src']
import q2a_gio_probe as isolation
import app
from gi.repository import Gio, GLib

isolation.preflight()
fixture = isolation.HOME / 'gui-fixture'
fixture.write_bytes(b'q4-gui-fixture')
(isolation.HOME / 'keep').write_bytes(b'keep')
subfolder = isolation.HOME / 'subfolder'
subfolder.mkdir()
Gio.File.new_for_path(str(fixture)).trash(None)
isolation.wait_count(1)

application = app.DirGroupApplication(empty_start=True)
assert application.register(None)
window = app.DirGroupWindow(application, initial_paths=[str(subfolder)])
window.show_all()
context = GLib.MainContext.default()

def wait_for(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return
        time.sleep(.02)
    raise RuntimeError('GUI condition timed out')

def js(source):
    result = []
    def done(view, response, _data):
        try:
            result.append(view.run_javascript_finish(response).get_js_value().to_string())
        except Exception as error:
            result.append(error)
    window.web_view.run_javascript(source, None, done, None)
    wait_for(lambda: bool(result))
    if isinstance(result[0], Exception):
        raise result[0]
    return result[0]

try:
    wait_for(lambda: window.external_ui_ready)
    wait_for(lambda: js("String(document.querySelector('#workspace .path').value.endsWith('/subfolder'))") == 'true')
    js("let p=document.querySelector('#workspace .path'); p.focus(); p.value='/tmp/dpane-q2/home'; p.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true})); 'navigate'")
    wait_for(lambda: js("String([...document.querySelectorAll('#workspace .entry-name')].some(e => e.textContent === 'keep'))") == 'true')
    js("[...document.querySelectorAll('#workspace .entry')].find(e => e.querySelector('.entry-name').textContent === 'keep').click(); 'selected'")
    js("{let p=document.querySelector('#workspace .path'); p.focus(); p.value='/unfinished';} 'typed'")
    js("document.querySelector('#open-trash').click(); 'opened'")
    wait_for(lambda: len(window.trash_state.entries) == 1)
    wait_for(lambda: js("String(!!document.querySelector('.trash-panel input'))") == 'true')
    js("document.querySelector('.trash-panel input').click(); 'selected'")
    js("[...document.querySelectorAll('.trash-panel button')].find(b => b.textContent === '選択を元の場所に戻す').click(); 'confirm'")
    assert js("String([...document.querySelectorAll('.trash-panel button')].some(b => b.textContent === '復元する'))") == 'true'
    js("[...document.querySelectorAll('.trash-panel button')].find(b => b.textContent === '復元する').click(); 'restore'")
    wait_for(lambda: bool(window.trash_state.results) and not window.file_operation_busy)
    assert fixture.read_bytes() == b'q4-gui-fixture'
    assert window.trash_state.results[-1]['items'][0]['status'] == 'success'
    wait_for(lambda: js("String(document.body.textContent.includes('復元結果: 成功 1'))") == 'true')
    wait_for(lambda: js("String([...document.querySelectorAll('#workspace .entry-name')].some(e => e.textContent === 'gui-fixture'))") == 'true')
    assert js("document.querySelector('#workspace .path').value") == '/unfinished'
    assert js("String([...document.querySelectorAll('#workspace .entry.selected .entry-name')].some(e => e.textContent === 'keep'))") == 'true'
    js("document.querySelector('#workspace .back').click(); 'back'")
    wait_for(lambda: js("String(document.querySelector('#workspace .path').value.endsWith('/subfolder'))") == 'true')
    generation = window.external_ui_generation
    window.web_view.reload()
    wait_for(lambda: window.external_ui_generation > generation and window.external_ui_ready)
    wait_for(lambda: js("String(document.body.textContent.includes('復元結果: 成功 1'))") == 'true')
    assert len(window.trash_state.results) == 1
    js("[...document.querySelectorAll('button')].find(b => b.textContent === '確認済み').click(); 'ack'")
    wait_for(lambda: not window.trash_state.results)
    print('Q4_GUI WebKit listing, selection, confirmation, restore: PASS', flush=True)
finally:
    window.destroy()
    while context.pending():
        context.iteration(False)
