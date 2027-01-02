"""Check the restore-result layout in the Q4 disposable GTK/WebKit namespace."""
import sys
import time

sys.path[:0] = ['/probe', '/repo/src']
import q2a_gio_probe as isolation
import app
from gi.repository import GLib

isolation.preflight()
application = app.DirGroupApplication(empty_start=True)
assert application.register(None)
window = app.DirGroupWindow(application, initial_paths=[])
window.show_all()
context = GLib.MainContext.default()

def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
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
    js("window.dirGroup.receiveTrash({type:'results',running:false,results:[{id:1,items:Array.from({length:100},(_,i)=>({name:'item'+i,original:'/dedicated/item'+i,status:'failed',reason:'test failure'}))}]}); 'ready'")
    wait_for(lambda: js("String(!!document.querySelector('.trash-results details'))") == 'true')
    height = float(js("String(document.querySelector('.pane-bar-row').getBoundingClientRect().height)"))
    js("document.querySelector('.trash-results summary').click(); 'open'")
    wait_for(lambda: js("String(document.querySelector('.trash-results details').open)") == 'true')
    opened_height = float(js("String(document.querySelector('.pane-bar-row').getBoundingClientRect().height)"))
    assert abs(opened_height - height) < 1, (height, opened_height)
    assert js("getComputedStyle(document.querySelector('.trash-result-body')).position") == 'absolute'
    assert js("String(document.querySelector('.trash-result-body').scrollHeight > document.querySelector('.trash-result-body').clientHeight)") == 'true'
    js("[...document.querySelectorAll('.trash-result-body button')].find(b=>b.textContent==='閉じる').click(); 'close'")
    assert js("String(document.querySelector('.trash-results details').open)") == 'false'
    assert js("String(document.querySelectorAll('.trash-results details').length)") == '1'
    js("window.dirGroup.receiveTrash({type:'results',running:false,results:[1,2].map(id=>({id,items:[{name:'item'+id,original:'/dedicated/item'+id,status:'success',reason:''}]}))}); 'two'")
    assert js("String(document.querySelectorAll('.trash-results details').length)") == '2'
    multi_height = float(js("String(document.querySelector('.pane-bar-row').getBoundingClientRect().height)"))
    assert abs(multi_height - height) < 1, (height, multi_height)
    print('Q5_RESULT_LAYOUT unchanged bar height, multiple results, scrollable details, close preserves result: PASS', flush=True)
finally:
    window.destroy()
    while context.pending():
        context.iteration(False)
