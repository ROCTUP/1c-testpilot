"""Read a complete retained Windows console session from two owned inspectors."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes

import psutil

import _html_desktop as desktop
import _html_dom as dom
import _html_history_windows as native
import _keyboard
from _html_console_exchange import Exchange
from _html_history import InspectorError
from _native_window import _GUIThreadInfo
from _screenshots import CaptureError


_WEBKIT_VERSIONS = {11403264, 11665408}
_LOG_MANAGER = 'bc5e0662000c0a098be949fa548b38d9e1ef3de90c020086bbaf3fbcc479c0b8'
_EDITABLE = 0x10000
_FOCUSED = 4
_INVISIBLE = 0x8000


def _expired(stage):
    return dom.fail('html_io_timeout', 'The retained console operation expired or was cancelled.', stage=stage)


def _verify_build(process):
    import win32api
    directory = Path(process.exe()).parent
    version = win32api.GetFileVersionInfo(str(directory / 'WebKit.dll'), '\\')
    frontend = directory / 'WebKit.resources' / 'WebInspectorUI'
    if (version['FileVersionMS'] != 0 or version['FileVersionLS'] not in _WEBKIT_VERSIONS
            or hashlib.sha256((frontend / 'Controllers' / 'LogManager.js').read_bytes()).hexdigest() != _LOG_MANAGER):
        raise InspectorError('This WebKit build has not been verified to clear its retained console on navigation.',
                             'inspector_build_unverified')
    return (frontend / 'Main.html').as_uri()


@contextmanager
def _settings_lock(lease):
    # WebKit settings are persisted per user. Isolated desktops can still use the
    # same setting, so reserve it until the original Debug UI has been restored.
    import win32api
    import win32event

    mutex = win32event.CreateMutex(None, False, r'Local\Testpilot.WebInspector.DebugUI')
    acquired = False
    try:
        while not acquired:
            lease.check()
            status = win32event.WaitForSingleObject(mutex, 100)
            acquired = status in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED)
        yield
    finally:
        if acquired:
            win32event.ReleaseMutex(mutex)
        win32api.CloseHandle(mutex)


def _run_worker(client, request, timeout, guard=None):
    from _desktop_windows import helper_reply, stop_helper
    isolated = getattr(client, '_isolated_process', None)
    if isolated:
        return isolated.call('html_history', request, timeout=timeout, guard=guard)
    if guard is not None:
        guard()
    body = json.dumps(request).encode('ascii')
    worker = subprocess.Popen([sys.executable, str(Path(native.__file__))], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
    try:
        return helper_reply(worker, body, timeout, guard)
    finally:
        stop_helper(worker)


def _cleanup(client, request, deadline):
    from _desktop_windows import HelperStopError
    try:
        cleanup = _run_worker(client, dict(request, operation='expanded_close', deadline=deadline), dom.remaining(deadline))
    except HelperStopError as exc:
        return dict(ok=False, reason='inspector_worker_busy', worker=exc.worker)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        cleanup = dict(ok=False, reason='inspector_window_unverified')
    if cleanup.get('ok'):
        return cleanup
    try:
        gone = psutil.Process(request['pid']).create_time() != request['created']
    except psutil.NoSuchProcess:
        gone = True
    except psutil.Error:
        gone = False
    if not gone:
        return cleanup
    state = json.loads(Path(request['journal']).read_text(encoding='ascii'))
    return (dict(ok=False, reason='debug_state_unverified') if state.get('debug_changed') else dict(ok=True))


def _remember_cleanup(runtime, lease, journal, response):
    worker = response.get('worker')
    runtime._state['_html_console_cleanup'] = dict(
        state=json.loads(journal.read_text(encoding='ascii')), worker=worker,
        directory=lease.retain_directory() if worker is not None else None)


def history(runtime, client, key, handle, limit, owner):
    from _desktop_windows import HelperStopError
    deadline = min(dom.DEADLINE.get() or time.monotonic() + 40,
                   getattr(client, '_io_deadline', None) or float('inf'))
    capture_end = deadline - 7
    proof = uuid.uuid4()
    stage = 'check_target'
    try:
        if _keyboard._local_process(client) != owner[:2]:
            raise InspectorError('Could not link the current connection to its launched process.')
        with (desktop.Lease(client, capture_end) as lease,
              desktop.operation(client, capture_end, guard=lease.check), _settings_lock(lease)):
            journal = Path(lease.filename).with_name('inspectors.json')
            request = dict(pid=owner[0], created=owner[1], token=1 + proof.int % 0x7ffffffe, journal=str(journal),
                           isolated=bool(getattr(client, '_isolated_process', None)))

            previous = runtime._state.get('_html_console_cleanup')
            state = previous['state'] if previous else {}
            if (state.get('pid'), state.get('created')) == owner[:2]:
                previous_worker = previous['worker']
                if previous_worker is not None and previous_worker.poll() is None:
                    return dom.fail('html_history_cleanup_failed', 'The previous inspector helper is still stopping.',
                                    stage='cleanup', reason='inspector_worker_busy')
                previous_directory = previous['directory']
                if previous_directory is not None:
                    state = json.loads(Path(previous_directory.name, journal.name).read_text(encoding='ascii'))
                journal.write_text(json.dumps(state), encoding='ascii')
                if previous_directory is not None:
                    previous_directory.cleanup()
                restored = _cleanup(client, dict(request, token=state['token']),
                                    min(capture_end, time.monotonic() + 6))
                if not restored.get('ok'):
                    _remember_cleanup(runtime, lease, journal, restored)
                    return dom.fail('html_history_cleanup_failed', 'The previous inspector operation could not be restored.',
                                    stage='cleanup', reason=restored.get('reason'))
                runtime._state.pop('_html_console_cleanup', None)
                journal.unlink()

            def worker(op, until, **opts):
                args = dict(request, **opts, **lease.request(), operation='expanded_'+op, deadline=until)
                return _run_worker(client, args, dom.remaining(until), guard=lease.check)

            with dom.wait_budget(client, dom.remaining(capture_end)):
                probe = worker('probe', min(capture_end, time.monotonic() + 3))
                if not probe.get('ok'):
                    return probe
                page = dom.run(runtime, client, 'page', key, handle, strict_pages=True)
                if not page.get('ok'):
                    return page
                idle = dom.check_editor_idle(runtime, client, key)
                if idle is not None:
                    return idle
                lease.check()
                try:
                    window = _keyboard.activate_target(runtime, client, key, handle)
                    active = runtime._window(client)
                    if not active.get('ok') or active.get('key') != window:
                        raise InspectorError('The addressed window changed before opening the inspector.')
                    title = active.get('title') or ''
                    focus = worker('focus', min(capture_end, time.monotonic() + 3), title=title)
                    if not focus.get('ok'):
                        return focus
                    form = runtime._ref_live_object(client, dom.fields.owner(runtime, key))
                    if not form or runtime._input_current(client, form) != key:
                        raise InspectorError('The addressed HTML field lost focus before the document check.',
                                             'inspector_focus_unverified')
                    lease.check()
                    mark = dom.run(runtime, client, 'history_witness', key, handle,
                                   expected_document=page['document_id'], proof=str(proof), strict_pages=True)
                    if not mark.get('ok'):
                        return mark
                    if runtime._window(client).get('key') != window or runtime._input_current(client, form) != key:
                        raise InspectorError('The addressed HTML field lost focus before opening the inspector.',
                                             'inspector_focus_unverified')
                    stage = 'capture'
                    result = _expired(stage)
                    blocked_helper = None
                    try:
                        result = worker('capture', min(capture_end, time.monotonic() + 30),
                                        title=title, limit=limit, focused_view=focus['address'],
                                        witness='testpilot-history-'+str(proof))
                    except (TimeoutError, subprocess.TimeoutExpired):
                        result = _expired(stage)
                    except CaptureError as exc:
                        result = _expired(stage) if exc.code == 'html_io_timeout' else dom.fail(exc.code, str(exc), stage=stage)
                    except HelperStopError as exc:
                        blocked_helper = exc.worker
                        result = dom.fail('html_history_cleanup_failed', 'The inspector helper could not be stopped in time.',
                                          stage='cleanup', reason='inspector_worker_busy')
                        if (isinstance(exc.original, (TimeoutError, subprocess.TimeoutExpired))
                                or getattr(exc.original, 'code', None) == 'html_io_timeout'):
                            result['cause_code'] = 'html_io_timeout'
                    except (OSError, ValueError):
                        result = dom.fail('html_history_scope_unknown', 'The native inspector did not finish reading the console.',
                                          reason='inspector_unavailable', stage=stage)
                    finally:
                        lease.revoke()
                        if journal.is_file():
                            if result.get('code') == 'html_io_timeout':
                                try:
                                    if json.loads(journal.read_text(encoding='ascii')).get('stage') == 'transfer':
                                        result['stage'] = 'transfer'
                                except (OSError, ValueError):
                                    pass
                            cleanup = (_cleanup(client, request, min(deadline - 1, time.monotonic() + 6))
                                       if blocked_helper is None else dict(ok=False, reason='inspector_worker_busy', worker=blocked_helper))
                            if not cleanup.get('ok'):
                                _remember_cleanup(runtime, lease, journal, cleanup)
                                if blocked_helper is None:
                                    cause = {'cause_code': result['code']} if 'code' in result else {}
                                    result = dom.fail('html_history_cleanup_failed', 'The inspector windows or Debug UI could not be restored.',
                                                      stage='cleanup', reason=cleanup.get('reason'), **cause)
                finally:
                    runtime._state['window_key'] = None
            if not result.get('ok'):
                return result
            stage = 'verify_document'
            cancellation = desktop.CANCELLATION.get()
            if cancellation is not None and cancellation.cancelled.is_set():
                return _expired(stage)
            with dom.wait_budget(client, min(1., dom.remaining(deadline))):
                checked = dom.run(runtime, client, 'page', key, handle, strict_pages=True)
            if not checked.get('ok'):
                return dict(checked, stage=stage)
            if checked.get('document_id') != page['document_id']:
                raise InspectorError('The HTML field navigated while reading its console.')
            return dict(result, document_id=page['document_id'])
    except dom.service.Failure as exc:
        return dict(exc.result, stage=stage) if exc.result.get('code') == 'html_io_timeout' else exc.result
    except (TimeoutError, subprocess.TimeoutExpired):
        return _expired(stage)
    except (_keyboard.KeyboardError, CaptureError) as exc:
        return dom.fail(exc.code, str(exc), stage=stage)
    except InspectorError as exc:
        return dom.fail('html_history_scope_unknown', str(exc), reason=exc.reason, stage=stage)
    except (OSError, ValueError, psutil.Error):
        return dom.fail('html_history_scope_unknown', 'Could not verify the native inspector.', reason='inspector_unavailable', stage=stage)


def _thread_info(thread):
    info = _GUIThreadInfo(cbSize=ctypes.sizeof(_GUIThreadInfo))
    user = ctypes.windll.user32
    if not user.GetGUIThreadInfo(thread, ctypes.byref(info)):
        raise InspectorError('The Windows input queue could not be verified.', 'inspector_focus_unverified')
    return info


class InspectorWindows:
    def __init__(self, request):
        self.request = request
        self.pid = request['pid']
        self.token = request['token']
        self.path = Path(request['journal'])
        self.state = {}
        self.stage = 'capture'

    def check(self):
        desktop.check_lease(self.request)

    def save(self, **fields):
        self.state.update(fields)
        staged = self.path.with_suffix('.next')
        staged.write_text(json.dumps(self.state), encoding='ascii')
        os.replace(staged, self.path)

    def address(self, view):
        import win32gui as gui
        import win32process as wp
        thread, pid = wp.GetWindowThreadProcessId(view)
        if pid != self.pid or gui.GetClassName(view) != 'WebViewWindowClass' or not gui.IsWindowVisible(view):
            raise InspectorError('The native WebView could not be verified.', 'inspector_window_unverified')
        return dict(view=view, thread=thread, root=gui.GetAncestor(view, 2), parent=gui.GetAncestor(view, 1))

    def pair(self, owner, view, source):
        import win32gui as gui
        import win32process as wp
        view_info = self.address(view)
        thread, pid = wp.GetWindowThreadProcessId(owner)
        if ((thread, pid) != (source['thread'], self.pid) or view_info['thread'] != thread
                or gui.GetClassName(owner) != 'WebInspectorWindowClass'):
            raise InspectorError('The inspector belongs to another window or input queue.', 'inspector_window_unverified')
        detached = bool(gui.IsWindowVisible(owner))
        attached = (view_info['root'] == source['root'] and view_info['parent'] == source['parent']
                    and gui.GetAncestor(owner, 1) == gui.GetAncestor(view_info['root'], 1)
                    and gui.GetWindow(owner, 4) in (0, source['root']))
        if (detached and view_info['root'] != owner) or (not detached and not attached):
            raise InspectorError('The inspector frame and its WebView could not be linked.', 'inspector_window_unverified')
        return dict(view_info, owner=owner, detached=detached)

    def verify(self, name):
        pair = self.state[name]
        if any(native.native_property('get', hwnd) != self.token for hwnd in (pair['owner'], pair['view'])):
            raise InspectorError('The Web Inspector ownership changed.', 'inspector_window_unverified')
        if self.pair(pair['owner'], pair['view'], self.state[name+'_source']) != pair:
            raise InspectorError('The Web Inspector changed its native layout.', 'inspector_window_unverified')
        return pair

    def foreground(self, root):
        import win32gui as gui
        if not self.request['isolated'] and gui.GetForegroundWindow() != root:
            raise InspectorError('Bring the addressed inspector window to the foreground.', 'inspector_focus_unverified')

    def candidate(self, name):
        before = self.state[name+'_before']
        current = native.inventory(self.pid)
        owners = set(current['owners']) - set(before['owners'])
        views = set(current['views']) - set(before['views'])
        if len(owners) > 1 or len(views) > 1 or not set(before['owners']) <= set(current['owners']):
            raise InspectorError('The inspector opening could not be attributed to one native view.', 'inspector_window_unverified')
        if len(owners) == len(views) == 1:
            owner, = owners
            view, = views
            source = self.state[name+'_source']
            if view in current['visible'] and self.address(source['view']) == source:
                pair = self.pair(owner, view, source)
                focused = _thread_info(source['thread'])
                if focused.hwndActive in (source['root'], pair['root']) and focused.hwndFocus in (source['view'], view):
                    return pair

    def claim(self, name, pair):
        self.save(**{name: pair})
        for hwnd in (pair['owner'], pair['view']):
            self.check()
            mark = native.native_property('get', hwnd)
            if mark == self.token:
                continue
            if mark or not native.native_property('set', hwnd, self.token):
                raise InspectorError('Could not mark the Web Inspector for cleanup.', 'inspector_window_unverified')
        self.verify(name)
        self.save(pending=None)

    def identify(self, name, until):
        while time.monotonic() < until:
            self.check()
            pair = self.candidate(name)
            if pair is not None:
                self.claim(name, pair)
                return pair['view']
            time.sleep(.04)
        raise InspectorError('The addressed view did not open a unique Web Inspector.', 'inspector_window_unverified')

    def focus(self, name):
        import win32api
        import win32con as C
        import win32gui as gui
        import win32process as wp
        pair = self.verify(name)
        view, root, thread = (pair[k] for k in ('view', 'root', 'thread'))
        self.foreground(root)
        own = win32api.GetCurrentThreadId()
        gui.PeekMessage(None, 0, 0, C.PM_NOREMOVE)
        user = ctypes.windll.user32
        self.check()
        if tuple(wp.GetWindowThreadProcessId(root)) != (thread, self.pid) or not user.AttachThreadInput(own, thread, True):
            raise InspectorError('The Web Inspector input queue could not be reached.', 'inspector_focus_unverified')
        try:
            self.check()
            gui.SetActiveWindow(root)
            gui.SetFocus(view)
        finally:
            user.AttachThreadInput(own, thread, False)
        self.focused(name)

    def focused(self, name):
        import win32gui as gui
        self.check()
        pair = self.verify(name)
        info = _thread_info(pair['thread'])
        if ((info.hwndFocus, info.hwndActive) != (pair['view'], pair['root']) or info.flags & 0x1e
                or (not self.request['isolated'] and gui.GetForegroundWindow() != pair['root'])):
            raise InspectorError('The Web Inspector lost input focus.', 'inspector_focus_unverified')
        return pair

    def toggle_debug(self):
        import win32gui as gui
        from _keyboard_windows import send
        self.focus('first')
        pair = self.focused('first')
        send(dict(self.request, window_id=pair['root'], title=gui.GetWindowText(pair['root']),
                  keys=('CTRL', 'ALT', 'SHIFT', 'D')),
             lambda thread, focus: self.focused('first'), synchronous=True)

    def debug(self):
        view = self.verify('first')['view']
        choices = []
        toolbar = False
        dump = False
        tabs = False
        for node in native.walk(native.Accessible.window(view)):
            if node.role == native.TAB:
                tabs = True
                break
            if node.role != 43:
                continue
            label = (node.prop(-5005, 8) or '').partition(': ')[2]
            if label.startswith(('Start element selection', 'Stop element selection', 'Начать выбор элемента', 'Остановить выбор элемента')):
                toolbar = True
            if label in ('Enable dump inspector messages to console', 'Disable dump inspector messages to console'):
                dump = True
            if label == 'Open Web Inspector [2]' or node.name == '2':
                choices.append(node)
        if not toolbar or not tabs or len(choices) > 1 or bool(choices) != dump:
            raise InspectorError('The original Web Inspector Debug UI state could not be checked.', 'debug_state_unverified')
        return choices[0] if choices else None

    def wait_debug(self, expected):
        import pywintypes
        until = min(self.request['deadline'], time.monotonic() + 2)
        while time.monotonic() < until:
            self.check()
            try:
                control = self.debug()
            except pywintypes.com_error:
                pass
            else:
                if (control is not None) == expected:
                    return control
            time.sleep(.04)
        raise InspectorError('The Web Inspector Debug UI did not reach its expected state.', 'debug_state_unverified')

    def editor(self):
        import pywintypes
        hwnd = self.verify('second')['view']
        editors = []
        for node in native.walk(native.Accessible.window(hwnd)):
            try:
                if (node.role == native.TEXT and not node.name
                        and node.prop(-5007, 12) & (_EDITABLE | _INVISIBLE) == _EDITABLE):
                    editors.append(node)
            except pywintypes.com_error:
                # CodeMirror can replace its rendered token nodes between MSAA
                # calls. An unavailable node cannot identify the editor.
                continue
        if len(editors) != 1:
            raise InspectorError('Could not identify the native console editor.', 'inspector_editor_unverified')
        return editors[0]

    def select_console(self, name):
        import pywintypes
        pair = self.verify(name)
        hwnd = pair['view']

        def verify_window():
            self.check()
            self.verify(name)
            self.foreground(pair['root'])

        until = min(self.request['deadline'], time.monotonic() + 5)
        while True:
            verify_window()
            try:
                controls = native.tab_and_controls(hwnd)
            except pywintypes.com_error:
                controls = {}
            if set(native.FILTERS) <= controls.keys():
                self.focus(name)
                return
            if 'tab' in controls:
                controls['tab'].press(hwnd, guard=verify_window)
            if time.monotonic() >= until:
                raise InspectorError('The Web Inspector console did not open.', 'inspector_editor_unverified')
            time.sleep(.04)

    def enter(self, command):
        import win32gui as gui
        from _keyboard_windows import send
        hwnd = self.verify('second')['view']
        self.select_console('second')
        editor = self.editor()
        if editor.prop(-5004, 8):
            raise InspectorError('The inspector console editor already has input.', 'inspector_editor_unverified')
        editor.press(hwnd, guard=lambda: self.focused('second'))
        rect = gui.GetWindowRect(hwnd)

        def verify_focus():
            self.focused('second')
            if gui.GetWindowRect(hwnd) != rect or not editor.prop(-5007, 12) & _FOCUSED:
                raise InspectorError('The inspector console editor or its input changed.', 'inspector_editor_unverified')

        def verify_editor():
            verify_focus()
            return editor.prop(-5004, 8) or ''

        def verify_address(thread, focus):
            if focus != hwnd:
                raise InspectorError('The inspector console editor lost input focus.', 'inspector_editor_unverified')
            verify_focus()

        pair = self.focused('second')
        target = dict(self.request, window_id=pair['root'], title=gui.GetWindowText(pair['root']))
        # The CodeMirror input buffer can be empty while the document contains
        # text. Select the whole editor to read the document before typing.
        send(dict(target, keys=('CTRL', 'A')), verify_address, synchronous=True)
        if verify_editor():
            raise InspectorError('The inspector console editor already has input.', 'inspector_editor_unverified')
        # A WebView can retain native focus while its HTML editor changes.
        # Check the MSAA editor before each character and leave no queued input.
        for index, char in enumerate(command):
            verify_focus()
            timeout = max(1, min(500, int(dom.remaining(self.request['deadline']) * 1000)))
            gui.SendMessageTimeout(hwnd, 0x0102, ord(char), 1, 2, timeout)
            if (index + 1) % 32 == 0 and not command[:index+1].startswith(verify_editor()):
                raise InspectorError('The inspector console command could not be verified.', 'inspector_editor_unverified')
        def verify_command(thread, focus):
            if focus != hwnd or verify_editor() != command:
                raise InspectorError('The inspector console command could not be verified.', 'inspector_editor_unverified')

        def verify_submit(thread, focus):
            self.save(stage='transfer')
            verify_command(thread, focus)
            self.stage = 'transfer'

        send(dict(target, keys=('CTRL', 'A')), verify_address, synchronous=True)
        if verify_editor() != command:
            raise InspectorError('The inspector console command could not be verified.', 'inspector_editor_unverified')
        # Select backwards to the start so the accessible edit buffer holds
        # the full expression and the prompt commits it without a syntax probe.
        send(dict(target, keys=('CTRL', 'END')), verify_address, synchronous=True)
        send(dict(target, keys=('CTRL', 'SHIFT', 'HOME')), verify_address, synchronous=True)
        send(dict(target, keys=('ENTER',)), verify_submit, synchronous=True)

    def capture(self, frontend):
        import pywintypes
        import win32gui as gui
        from _keyboard_windows import send

        def before_press(thread, focus):
            self.check()
            before = native.inventory(self.pid)
            if before['owners']:
                raise _keyboard.KeyboardError('html_history_inspector_in_use', 'Close the existing Web Inspector before reading history.')
            source = self.address(focus)
            if (source != self.request['focused_view'] or focus not in before['visible']
                    or source['thread'] != thread or not gui.IsWindowEnabled(source['root'])):
                raise InspectorError('The addressed HTML field did not receive native focus.', 'inspector_focus_unverified')
            self.save(pid=self.pid, created=self.request['created'], token=self.token,
                      pending='first', first_before=before, first_source=source,
                      first_until=time.monotonic() + 4.5)
            current = _thread_info(thread)
            if (current.hwndActive, current.hwndFocus) != (source['root'], focus) or self.address(focus) != source:
                raise InspectorError('The addressed HTML field lost native focus before opening the inspector.',
                                     'inspector_focus_unverified')
            self.foreground(source['root'])

        send(dict(self.request, keys=('CTRL', 'ALT', 'SHIFT', 'F12')), before_press)
        first = self.identify('first', self.state['first_until'])
        self.focus('first')
        self.select_console('first')
        # A newly created inspector may still be initializing its toolbar.
        until = min(self.request['deadline'], time.monotonic() + 4)
        while True:
            self.focused('first')
            try:
                button = self.debug()
                break
            except (InspectorError, pywintypes.com_error):
                if time.monotonic() >= until:
                    raise
                time.sleep(.06)
        self.save(debug_initial=button is not None)
        if button is None:
            self.save(debug_changed=True, debug_until=time.monotonic() + 2.5)
            self.toggle_debug()
            button = self.wait_debug(True)
            self.save(debug_confirmed=True)
        prior = native.inventory(self.pid)
        pair = self.focused('first')
        if prior['owners'] != [pair['owner']]:
            raise InspectorError('Another native Web Inspector appeared.', 'inspector_window_unverified')
        self.save(pending='second', second_before=prior, second_source=self.address(first),
                  second_until=time.monotonic() + 5.7)
        button.press(first, guard=lambda: self.focused('first'))
        self.identify('second', self.state['second_until'])
        self.focus('second')
        with Exchange(self.check, self.request['deadline'], self.request['witness'], self.request['limit']) as relay:
            self.enter(relay.command(self.path.with_name('bootstrap.js'), frontend))
            return relay.read()

    def close(self, name):
        import win32gui as gui
        pair = self.state.get(name)
        if self.state.get('pending') == name:
            until = self.state[name+'_until']
            while True:
                self.check()
                candidate = self.candidate(name)
                if candidate is not None or time.monotonic() >= until:
                    break
                time.sleep(.04)
            # At least one existing mark ties a partially marked pair to this
            # operation. A late pair without a mark needs the still-live opener
            # and the same input queue on the isolated desktop.
            if candidate is not None:
                source = self.state[name+'_source']
                marked = any(native.native_property('get', candidate[k]) == self.token for k in ('owner', 'view'))
                same_opener = (self.request['isolated'] and self.address(source['view']) == source
                               and _thread_info(source['thread']).hwndFocus in (source['view'], candidate['view']))
                if (pair is not None and candidate != pair) or not (marked or same_opener):
                    raise InspectorError('An unverified Web Inspector remains open.', 'inspector_window_unverified')
                self.claim(name, candidate)
                pair = candidate
            else:
                before = self.state[name+'_before']
                current = native.inventory(self.pid)
                if set(current['owners']) - set(before['owners']) or set(current['visible']) - set(before['views']):
                    raise InspectorError('An unverified Web Inspector remains open.', 'inspector_window_unverified')
                self.save(pending=None)
        if pair is None:
            return
        owner, view = pair['owner'], pair['view']
        if not gui.IsWindow(owner) and not gui.IsWindow(view):
            self.save(**{name: None})
            return
        self.check()
        self.verify(name)
        if pair['detached']:
            gui.PostMessage(owner, 0x10, 0, 0)
        else:
            controls = []
            for node in native.walk(native.Accessible.window(view)):
                if node.role == native.TAB:
                    break
                if node.role == 43 and node.prop(-5005, 8) in ('Description: Close', 'Описание: Закрыть'):
                    controls.append(node)
            if len(controls) != 1:
                raise InspectorError('Could not locate the native inspector close button.', 'inspector_window_unverified')
            controls[0].press(view, closing=True, guard=lambda: self.verify(name))
        while gui.IsWindow(owner) or gui.IsWindow(view):
            self.check()
            time.sleep(.04)
        self.save(**{name: None})

    def cleanup(self):
        self.stage = 'cleanup'
        self.state = json.loads(self.path.read_text(encoding='ascii'))
        if any(self.state.get(key) != self.request[key] for key in ('pid', 'created', 'token')):
            raise InspectorError('The native inspector operation could not be identified.', 'inspector_window_unverified')
        self.close('second')
        if self.state.get('debug_changed'):
            button = self.debug()
            while button is None and not self.state.get('debug_confirmed') and time.monotonic() < self.state['debug_until']:
                self.check()
                time.sleep(.04)
                button = self.debug()
            if button is not None:
                self.toggle_debug()
                self.wait_debug(False)
            self.save(debug_changed=False)
        self.close('first')
        return dict(ok=True)


def dispatch(request):
    windows = InspectorWindows(request)
    op = request['operation']
    try:
        windows.check()
        process = psutil.Process(request['pid'])
        if process.create_time() != request['created'] or process.name().lower() not in ('1cv8.exe', '1cv8c.exe'):
            raise InspectorError('The local client process changed.', 'inspector_window_unverified')
        if op == 'expanded_close':
            return windows.cleanup()
        if op == 'expanded_focus':
            from _keyboard_windows import target
            thread, root, view = target(request)
            address = windows.address(view)
            if (address['thread'], address['root']) != (thread, root):
                raise InspectorError('The addressed HTML field did not receive native focus.', 'inspector_focus_unverified')
            return dict(ok=True, address=address)
        frontend = _verify_build(process)
        if op == 'expanded_probe':
            import win32gui as gui
            import win32process as wp
            if native.inventory(windows.pid)['owners']:
                return dom.fail('html_history_inspector_in_use', 'Close the existing Web Inspector before reading history.')
            if not request['isolated']:
                foreground = gui.GetForegroundWindow()
                if not foreground or wp.GetWindowThreadProcessId(foreground)[1] != windows.pid:
                    return dom.fail('keyboard_window_not_foreground', 'Bring the addressed 1C window to the foreground and retry.')
            return dict(ok=True)
        return windows.capture(frontend)
    except (CaptureError, TimeoutError):
        return _expired(windows.stage)
    except _keyboard.KeyboardError as exc:
        return dom.fail(exc.code, str(exc), stage=windows.stage)
    except InspectorError as exc:
        return dom.fail('html_history_scope_unknown', str(exc), reason=exc.reason, stage=windows.stage)
    except Exception:
        return dom.fail('html_history_scope_unknown', 'Could not verify the native Web Inspector or its retained console.',
                        reason='inspector_unavailable', stage=windows.stage)
