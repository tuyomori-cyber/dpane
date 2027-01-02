"""Q4 A05: product GTK/WebKit and backend with controlled mock operations."""
import sys
import threading
import time
from unittest.mock import Mock, patch

sys.path[:0] = ['/probe', '/repo/src']
import q2a_gio_probe as isolation
import app
import external_batch_validation
import external_targets
import trash_operations
from gi.repository import GLib

isolation.preflight()
started = threading.Event()
finish_restore = threading.Event()
listing_started = threading.Event()
finish_listing = threading.Event()
restored = []
outcomes = {}
entries = {str(i): trash_operations.Entry(Mock(), ('id', i), f'item{i}', f'/item{i}', '')
           for i in range(3)}

def restore(entry):
    restored.append(entry.name)
    started.set()
    if not finish_restore.wait(15):
        raise RuntimeError('restore release timed out')
    return outcomes.get(entry.name, ('success', ''))

def listing(path):
    if path == '/external-first':
        listing_started.set()
        if not finish_listing.wait(15):
            raise RuntimeError('listing release timed out')
    return {'path': path, 'entries': []}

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
    raise RuntimeError('timed out waiting for GUI condition')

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
    with patch.object(trash_operations, 'enumerate_trash', return_value=(entries, False)) as list_mock, \
         patch.object(trash_operations, 'restore_one', side_effect=restore), \
         patch.object(app, 'list_directory', side_effect=listing), \
         patch.object(application, 'finish_external_request', wraps=application.finish_external_request) as completed:
        wait_for(lambda: window.external_ui_ready)
        js("document.querySelector('#open-trash').click(); 'opened'")
        wait_for(lambda: len(window.trash_state.entries) == 3)
        wait_for(lambda: js("String(document.querySelectorAll('.trash-panel input').length)") == '3')
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='表示中を全選択').click(); 'selected'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='選択を元の場所に戻す').click(); 'confirm'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='復元する').click(); 'restore'")
        wait_for(started.is_set)
        batch = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult('first', '/external-first', None),
            external_targets.TargetResult('second', '/external-second', None)])
        command = Mock()
        app.DirGroupApplication.finish_external_batch(application, command, batch)
        wait_for(listing_started.is_set)
        assert window.trash_state.operation['stopping']
        assert application.external_requests.pending_count() == 2
        assert restored == ['item0']
        finish_restore.set()
        wait_for(lambda: bool(window.trash_state.results))
        assert not finish_listing.is_set()
        result = window.trash_state.results[0]
        assert [item['status'] for item in result['items']] == ['success', 'unstarted', 'unstarted']
        wait_for(lambda: js("String(document.body.textContent.includes('未着手 2'))") == 'true')
        finish_listing.set()
        wait_for(lambda: application.external_requests.pending_count() == 0)
        wait_for(lambda: js("String(document.querySelector('#external-sidebar .path').value)") == '/external-second')
        assert [call.args[0] for call in completed.call_args_list] == [1, 2]
        assert window.trash_state.results == [result]
        assert restored == ['item0']
        print('Q4_A05 product GUI/backend, delayed listing, FIFO, results: PASS', flush=True)

        js("document.querySelector('#open-trash').click(); 'opened'")
        wait_for(lambda: len(window.trash_state.entries) == 3)
        wait_for(lambda: js("String(document.querySelectorAll('.trash-panel input').length)") == '3')
        old_generation = window.trash_state.generation
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='表示中を全選択').click(); 'selected'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='選択を元の場所に戻す').click(); 'confirm'")
        third = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult('third', '/external-third', None)])
        app.DirGroupApplication.finish_external_batch(application, Mock(), third)
        wait_for(lambda: application.external_requests.pending_count() == 0)
        js("document.querySelector('#open-trash').click(); 'reopened'")
        wait_for(lambda: window.trash_state.generation > old_generation and len(window.trash_state.entries) == 3)
        current_generation = window.trash_state.generation
        js("window.webkit.messageHandlers.trashOperation.postMessage({action:'restore',generation:%d,ids:['0','1','2']}); 'late'" % old_generation)
        wait_for(lambda: js("String(document.querySelector('.trash-panel').textContent.includes('一覧が更新されたか'))") == 'true')
        assert window.trash_state.operation is None
        assert window.trash_state.generation == current_generation
        assert len(window.trash_state.entries) == 3
        assert restored == ['item0']
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='表示中を全選択').click(); 'selected'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='選択を元の場所に戻す').click(); 'confirm'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='キャンセル').click(); 'cancel'")
        wait_for(lambda: window.trash_state.generation > current_generation and len(window.trash_state.entries) == 3)
        after_cancel = window.trash_state.generation
        js("window.webkit.messageHandlers.trashOperation.postMessage({action:'restore',generation:%d,ids:['0','1','2']}); 'late'" % current_generation)
        wait_for(lambda: js("String(document.querySelector('.trash-panel').textContent.includes('一覧が更新されたか'))") == 'true')
        assert window.trash_state.operation is None and window.trash_state.generation == after_cancel
        assert restored == ['item0']
        print('Q4_A15 product GUI/backend, delayed cancelled confirmation: PASS', flush=True)

        outcomes.update({'item0': ('failed', 'collision'), 'item1': ('unknown', 'cannot verify')})
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='表示中を全選択').click(); 'selected'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='選択を元の場所に戻す').click(); 'confirm'")
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='復元する').click(); 'restore'")
        wait_for(lambda: len(window.trash_state.results) == 2)
        second_result = window.trash_state.results[1]
        assert [item['status'] for item in second_result['items']] == ['failed', 'unknown', 'unstarted']
        fourth = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult('fourth', '/external-fourth', None)])
        app.DirGroupApplication.finish_external_batch(application, Mock(), fourth)
        wait_for(lambda: application.external_requests.pending_count() == 0)
        generation = window.external_ui_generation
        window.web_view.reload()
        wait_for(lambda: window.external_ui_generation > generation and window.external_ui_ready)
        wait_for(lambda: js("String(document.querySelectorAll('.trash-results details').length)") == '2')
        assert js("String(document.querySelector('.trash-results').textContent.includes('item0 (/item0) — 失敗: collision'))") == 'true'
        assert js("String(document.querySelector('.trash-results').textContent.includes('item1 (/item1) — 結果不明: cannot verify'))") == 'true'
        js("document.querySelector('.trash-results details button').click(); 'ack'")
        wait_for(lambda: len(window.trash_state.results) == 1)
        assert window.trash_state.results[0] == second_result
        wait_for(lambda: js("String(document.querySelectorAll('.trash-results details').length)") == '1')
        assert js("String(document.querySelector('.trash-results').textContent.includes('cannot verify'))") == 'true'
        print('Q4_A17 product GUI/backend, external switch, reload, individual ack: PASS', flush=True)

        list_a_started = threading.Event()
        release_list_a = threading.Event()
        calls = []
        entry_a = {'old': trash_operations.Entry(Mock(), ('old',), 'old-item', '/old', '')}
        entry_b = {'new': trash_operations.Entry(Mock(), ('new',), 'new-item', '/new', '')}
        def reordered_listing():
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                list_a_started.set()
                if not release_list_a.wait(15):
                    raise RuntimeError('old listing release timed out')
                return entry_a, False
            return entry_b, False
        list_mock.side_effect = reordered_listing
        with patch.object(window, 'finish_trash_listing', wraps=window.finish_trash_listing) as finished_lists:
            js("document.querySelector('#open-trash').click(); 'opened'")
            wait_for(list_a_started.is_set)
            js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='更新').click(); 'refresh'")
            wait_for(lambda: list(window.trash_state.entries) == ['new'])
            wait_for(lambda: js("String(document.querySelector('.trash-panel').textContent.includes('new-item'))") == 'true')
            release_list_a.set()
            wait_for(lambda: finished_lists.call_count == 2)
            assert list(window.trash_state.entries) == ['new']
            assert js("String(document.querySelector('.trash-panel').textContent.includes('old-item'))") == 'false'
        list_mock.side_effect = None
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='戻る／閉じる').click(); 'close'")
        print('Q4_A16 product GUI/backend, old listing after new listing: PASS', flush=True)

        outcomes.clear()
        entries.clear()
        entries.update({str(i): trash_operations.Entry(Mock(), ('id', i), f'item{i}', f'/item{i}', '')
                        for i in range(100)})
        for close_action in ('return', 'sidebar', 'window'):
            finish_restore.clear()
            started.clear()
            restored.clear()
            js("document.querySelector('#open-trash').click(); 'opened'")
            wait_for(lambda: len(window.trash_state.entries) == 100)
            wait_for(lambda: js("String(document.querySelectorAll('.trash-panel input').length)") == '100')
            js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='表示中を全選択').click(); 'selected'")
            js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='選択を元の場所に戻す').click(); 'confirm'")
            js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='復元する').click(); 'restore'")
            wait_for(started.is_set)
            if close_action == 'return':
                js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='戻る／閉じる').click(); 'close'")
            elif close_action == 'sidebar':
                js("document.querySelector('#toggle-external-sidebar').click(); 'close'")
            else:
                assert window.on_window_delete(window, None)
            wait_for(lambda: window.trash_state.operation['stopping'])
            before_results = len(window.trash_state.results)
            finish_restore.set()
            wait_for(lambda: len(window.trash_state.results) == before_results + 1)
            result100 = window.trash_state.results[-1]
            assert [item['status'] for item in result100['items']] == ['success'] + ['unstarted'] * 99
            assert restored == ['item0']
            wait_for(lambda: js("String(document.querySelector('.trash-panel').hidden)") == 'false')
            assert js("String(document.body.textContent.includes('未着手 99'))") == 'true'
            js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='戻る／閉じる').click(); 'close'")
            wait_for(lambda: js("String(document.querySelector('.trash-panel').hidden)") == 'true')
        print('Q4_A11 product GUI/backend, 100-item return/sidebar/window stop: PASS', flush=True)

        fifth = external_batch_validation.ValidatedBatch([
            external_targets.TargetResult('fifth', '/external-fifth', None)])
        app.DirGroupApplication.finish_external_batch(application, Mock(), fifth)
        wait_for(lambda: application.external_requests.pending_count() == 0)
        wait_for(lambda: js("String(document.querySelector('#external-sidebar .path').value)") == '/external-fifth')
        js("document.querySelector('#open-trash').click(); 'opened'")
        wait_for(lambda: js("String(document.activeElement.classList.contains('trash-panel'))") == 'true')
        js("[...document.querySelectorAll('.trash-panel button')].find(b=>b.textContent==='戻る／閉じる').click(); 'back'")
        wait_for(lambda: js("String(document.activeElement.closest('#external-sidebar') !== null)") == 'true')
        assert window.get_visible()
        js("document.querySelector('#open-trash').click(); 'opened'")
        wait_for(lambda: js("String(document.activeElement.classList.contains('trash-panel'))") == 'true')
        js("document.querySelector('#toggle-external-sidebar').click(); 'close sidebar'")
        wait_for(lambda: not window.get_visible())
        print('Q4_A09 manual focus, return, last sidebar closes window: PASS', flush=True)
finally:
    finish_restore.set()
    finish_listing.set()
    window.destroy()
    while context.pending():
        context.iteration(False)
