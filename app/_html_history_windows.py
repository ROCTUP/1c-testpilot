"""Read the native Web Inspector of an explicitly addressed Windows HTML field."""
from collections import Counter
import ctypes
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psutil

import _html_dom as dom
import _keyboard
from _html_history import InspectorError, public_url

# MSAA roles exposed by WebKit for Windows.
CLIENT, DOCUMENT, GROUP = 10, 15, 20
LINK, FILTER, TAB, TEXT = 30, 34, 37, 42
SELECTED = 2


def inventory(pid):
    import win32gui as gui
    import win32process

    owners, views, visible = [], [], []
    def visit(hwnd, _):
        if win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
            cls = gui.GetClassName(hwnd)
            if cls == 'WebInspectorWindowClass':
                owners.append(hwnd)
            elif cls == 'WebViewWindowClass':
                views.append(hwnd)
                if gui.IsWindowVisible(hwnd):
                    visible.append(hwnd)

    def visit_top(hwnd, _):
        if win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
            visit(hwnd, None)
            gui.EnumChildWindows(hwnd, visit, None)
    gui.EnumWindows(visit_top, None)
    return dict(owners=owners, views=views, visible=visible)


class Accessible:
    """The subset of the MSAA IDispatch interface used by the inspector console."""
    def __init__(self, obj, child=0):
        self.obj, self.child = obj, child

    @classmethod
    def window(cls, hwnd):
        import pythoncom as com
        ptr = ctypes.c_void_p()
        iid = uuid.UUID('618736e0-3c3d-11cf-810c-00aa00389b71').bytes_le
        ctypes.oledll.oleacc.AccessibleObjectFromWindow(ctypes.c_void_p(hwnd), ctypes.c_uint32(-4), iid, ctypes.byref(ptr))
        try:
            return cls(com.ObjectFromAddress(ptr.value, com.IID_IDispatch))
        finally:
            vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(ptr)

    def prop(self, dispid, typ):
        import pythoncom as com
        return self.obj.InvokeTypes(dispid, 0, com.DISPATCH_PROPERTYGET, (typ, 0), ((com.VT_VARIANT, 1),), self.child)

    @property
    def role(self):
        return self.prop(-5006, 12)

    @property
    def name(self):
        return self.prop(-5003, 8) or ''

    def children(self):
        import pythoncom as com
        if self.child:
            return
        count = self.obj.InvokeTypes(-5001, 0, 2, (com.VT_I4, 0), ())
        if count > 2048:
            raise InspectorError('The inspector console exceeded the reading limit.')
        for i in range(1, count+1):
            try:
                child = self.obj.InvokeTypes(-5002, 0, 2, (com.VT_DISPATCH, 0), ((com.VT_VARIANT, 1),), i)
            except com.com_error:
                child = None
            yield Accessible(child or self.obj, 0 if child else i)


    def bounds(self):
        import pythoncom as com
        out = (com.VT_I4 | com.VT_BYREF, 2)
        return self.obj.InvokeTypes(-5015, 0, com.DISPATCH_METHOD, (com.VT_VOID, 0),
                                         (out, out, out, out, (com.VT_VARIANT, 1)), None, None, None, None, self.child)

    def press(self, hwnd, closing=False, guard=None):
        """Click the named inspector control in its own WebView without moving the mouse."""
        import win32gui as gui
        x, y, w, h = self.bounds()
        x, y = gui.ScreenToClient(hwnd, (x+w//2, y+h//2))
        _, _, width, height = gui.GetClientRect(hwnd)
        if w <= 0 or h <= 0 or not (0 <= x < width and 0 <= y < height):
            raise InspectorError('The requested inspector control is outside its visible area.')
        point = x | y << 16
        for message, flags in ((0x0201, 1), (0x0202, 0)):
            if guard is not None:
                guard()
            if closing:
                gui.PostMessage(hwnd, message, flags, point)
            else:
                gui.SendMessageTimeout(hwnd, message, flags, point, 2, 350)


def walk(node, depth=0, budget=None):
    if budget is None:
        budget = [4096]
    budget[0] -= 1
    if budget[0] < 0 or depth > 32:
        raise InspectorError('The inspector tree exceeded the reading limit.')
    yield node
    for child in node.children():
        yield from walk(child, depth+1, budget)


def tab_and_controls(hwnd):
    # The tab list and the severity controls precede the console messages.
    controls = {}
    for n in walk(Accessible.window(hwnd)):
        role = n.role
        if role == TAB and n.name in ('Console', 'Консоль'):
            controls['tab'] = n
            if not n.prop(-5007, 12) & SELECTED:
                break
        if role == FILTER:
            for key, names in FILTERS.items():
                if n.name in names:
                    controls[key] = n
            if len(controls) == 5:
                break
    return controls


FILTERS = {'all': ('All', 'Все'), 'error': ('Errors', 'Ошибки'), 'warning': ('Warnings', 'Предупреждения'),
           'log': ('Logs', 'Журналы')}


def console_session(hwnd):
    # Locate the log by its native session heading, then read sibling message groups.
    budget = 4096
    def groups(n, depth):
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise InspectorError('The inspector tree exceeded the reading limit.')
        if depth > 7:
            return
        children = list(n.children())
        if children:
            first = next(children[0].children(), None)
            if first and first.role == TEXT and first.name.startswith(('Console opened at ', 'Консоль открыта')):
                yield n
                return
        for child in children:
            if child.role in (CLIENT, DOCUMENT, GROUP):
                yield from groups(child, depth+1)
    log = next(groups(Accessible.window(hwnd), 0), None)
    if log is None:
        raise InspectorError('The Web Inspector console message list could not be identified.')
    return log


def console_rows(log):
    result = []
    rows = log.children()
    next(rows, None)  # Session heading.
    for row in rows:
        children = list(row.children())
        if not children and row.role == GROUP and not row.name:
            continue  # WebKit leaves empty layout groups when a severity filter hides their contents.
        text = ' '.join(n.name for n in children if n.role == TEXT).strip()
        if not text and children:
            # An object argument is represented by a nested preview in the final child.
            text = ' '.join(n.name for n in walk(children[-1]) if n.role == TEXT).strip()
        if not text:
            raise InspectorError('A console row could not be read.')
        link = next((n for n in walk(row) if n.role == LINK), None)
        url = link.prop(-5004, 8) if link else ''
        coords = re.search(r':(\d+)(?::(\d+))?$', link.name) if link and link.name != url else None
        result.append((text[:1024], public_url(url), int(coords[1]) if coords else 0, int(coords[2] or 0) if coords else 0))
    return result


def classified_messages(rows, samples, witness, limit):
    observed = Counter(rows)
    if sum(count for row, count in observed.items() if row[0] == witness) != 1:
        raise InspectorError('The console does not contain the addressed document marker.')
    levels = {}
    classified = Counter()
    for level, sample in samples.items():
        for row, count in Counter(sample).items():
            if (row[0] == witness and level != 'log') or row in levels or observed[row] != count:
                raise InspectorError('The console changed or a message has ambiguous severity.')
            levels[row] = level
            classified[row] += count
    if classified != observed:
        raise InspectorError('The inspector filters did not account for every visible console row.')
    messages = [dict(level=levels[row], message=row[0], source=row[1], line=row[2], column=row[3])
                for row in rows if levels[row] != 'log']
    return dict(ok=True, coverage='windows_inspector_visible', messages=messages[-limit:],
                truncated=len(messages) > limit, engine_dropped=None)


def read_console(hwnd, witness, limit, confirm):
    import pythoncom
    ready_by = time.monotonic() + 3
    while True:
        controls = tab_and_controls(hwnd)
        if set(FILTERS) <= controls.keys():
            break
        if time.monotonic() >= ready_by:
            raise InspectorError('The inspector console controls are unavailable.')
        if 'tab' in controls:
            controls['tab'].press(hwnd)
        time.sleep(.08)
    controls['all'].press(hwnd)
    try:
        while True:
            try:
                log = console_session(hwnd)
                rows = console_rows(log)
                if sum(row[0] == witness for row in rows) == 1:
                    break
            except (InspectorError, pythoncom.com_error):
                if time.monotonic() >= ready_by:
                    raise
            if time.monotonic() >= ready_by:
                raise InspectorError('The console does not contain the addressed document marker.')
            time.sleep(.08)
        confirm()
        samples = {}
        for level in ('error', 'warning', 'log'):
            controls[level].press(hwnd)
            samples[level] = console_rows(log)
    finally:
        controls['all'].press(hwnd)
    if console_rows(log) != rows:
        raise InspectorError('The console changed while reading its severity filters.')
    return classified_messages(rows, samples, witness, limit)


def native_property(operation, hwnd, token=None):
    user = ctypes.windll.user32
    name = 'Testpilot.HtmlHistoryOwner'
    if operation == 'set':
        return user.SetPropW(ctypes.c_void_p(hwnd), name, ctypes.c_void_p(token))
    if operation == 'remove':
        return user.RemovePropW(ctypes.c_void_p(hwnd), name)
    return user.GetPropW(ctypes.c_void_p(hwnd), name)


def capture(req):
    import win32process
    from _keyboard_windows import send
    before = None
    thread = None

    def before_press(tid, focus):
        nonlocal before, thread
        before = inventory(req['pid'])
        if before['owners']:
            raise _keyboard.KeyboardError('html_history_inspector_in_use', 'Close the existing Web Inspector before reading history.')
        thread = tid

    send(dict(req, keys=('CTRL', 'ALT', 'SHIFT', 'F12')), before_press)
    until = time.monotonic() + 3
    while time.monotonic() < until:
        current = inventory(req['pid'])
        if len(current['owners']) == 1:
            owner, = current['owners']
            if win32process.GetWindowThreadProcessId(owner)[0] != thread:
                break
            views = set(current['views']) - set(before['views'])
            if len(views) == 1 and views.issubset(current['visible']):
                view, = views
                if win32process.GetWindowThreadProcessId(view)[0] == thread:
                    def confirm():
                        now = inventory(req['pid'])
                        if (now['owners'] != [owner] or set(now['views']) - set(before['views']) != {view}
                                or native_property('get', owner) or native_property('get', view)
                                or not native_property('set', view, req['token'])):
                            raise InspectorError('The native inspector changed before ownership could be confirmed.')
                        if not native_property('set', owner, req['token']):
                            if native_property('get', view) == req['token']:
                                native_property('remove', view)
                            raise InspectorError('Could not mark the native inspector for cleanup.')
                    return read_console(view, req['witness'], req['limit'], confirm)
        elif len(current['owners']) > 1:
            break
        time.sleep(.08)
    raise InspectorError('The addressed field did not open a unique visible Web Inspector.')


def desktop_operation(req):
    import win32gui as gui
    pid = req['pid']
    process = psutil.Process(pid)
    if process.create_time() != req['created'] or process.name().lower() not in ('1cv8.exe', '1cv8c.exe'):
        raise InspectorError('The local client process changed.')
    op = req['operation']
    if op == 'capture':
        return capture(req)
    windows = inventory(pid)
    owners = windows['owners']
    if op == 'inventory':
        return dict(ok=True, in_use=bool(owners))
    if op != 'close':
        raise ValueError('Unknown inspector operation.')
    tagged = [hwnd for hwnd in owners if native_property('get', hwnd) == req['token']]
    views = [view for view in windows['views'] if native_property('get', view) == req['token']]
    if not tagged and not views:
        return dict(ok=True, unclaimed=bool(owners))
    if len(tagged) != 1 or len(views) != 1:
        raise InspectorError('The inspector frame and its view could not both be verified.')
    hwnd, = tagged
    view, = views
    if gui.IsWindowVisible(hwnd) and gui.GetAncestor(view, 2) == hwnd:
        # A detached inspector has its own native frame and no Close toolbar button.
        gui.PostMessage(hwnd, 0x10, 0, 0)
    else:
        for node in walk(Accessible.window(view)):
            if node.role == 43 and node.prop(-5005, 8) in ('Description: Close', 'Описание: Закрыть'):
                if native_property('get', hwnd) != req['token'] or native_property('get', view) != req['token']:
                    raise InspectorError('The inspector changed before closing.')
                node.press(view, closing=True)
                break
        else:
            raise InspectorError('Could not locate the native inspector close button.')
    until = time.monotonic()+2.5
    while any(native_property('get', w) == req['token'] for w in (hwnd, view)):
        if time.monotonic() >= until:
            raise InspectorError('The inspector did not close.')
        time.sleep(.04)
    return dict(ok=True)


def history(runtime, client, key, handle, limit, owner):
    deadline = min(time.monotonic()+22, getattr(client, '_io_deadline', None) or float('inf'))
    isolated = getattr(client, '_isolated_process', None)
    proof = uuid.uuid4()
    token = 1 + proof.int % 0x7ffffffe

    def worker(op, **kwargs):
        req = dict(pid=owner[0], created=owner[1], operation=op, token=token, isolated=bool(isolated), **kwargs)
        try:
            timeout = 4 if op == 'close' else min(15, dom.remaining(deadline))
            if isolated:
                out = isolated.call('html_history', req, timeout=timeout)
            else:
                p = subprocess.run([sys.executable, str(Path(__file__))], input=json.dumps(req).encode(), capture_output=True,
                                   timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
                out = json.loads(p.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if op == 'close':
                raise dom.service.Failure('html_history_cleanup_failed', 'The native Web Inspector may still be open.') from exc
            raise dom.service.Failure('html_history_scope_unknown', 'The inspector helper did not confirm the operation.',
                                      reason='inspector_unavailable') from exc
        if not out.get('ok'):
            if op == 'close':
                raise dom.service.Failure('html_history_cleanup_failed', 'The native Web Inspector may still be open.')
            details = {'reason': out['reason']} if out.get('reason') else {}
            raise dom.service.Failure(out.get('code') or 'html_history_scope_unknown',
                                      out.get('error') or 'The native inspector operation could not be confirmed.', **details)
        return out

    try:
        if _keyboard._local_process(client) != owner[:2]:
            raise InspectorError('Could not link the current connection to its launched process.')
        with dom.wait_budget(client, dom.remaining(deadline)):
            page = dom.run(runtime, client, 'page', key, handle, strict_pages=True)
            if not page.get('ok'):
                return page
            if worker('inventory')['in_use']:
                return dom.fail('html_history_inspector_in_use', 'Close the existing Web Inspector before reading history.')
            pending = runtime._check_pending_text_input(client)
            if pending:
                return pending
            mark = dom.run(runtime, client, 'history_witness', key, handle, expected_document=page['document_id'], proof=str(proof))
            if not mark.get('ok'):
                return mark
            try:
                window = _keyboard.activate_target(runtime, client, key, handle)
                active = runtime._window(client)
                if not active.get('ok') or active.get('key') != window:
                    raise InspectorError('The addressed window changed before opening the inspector.')
                try:
                    result = worker('capture', title=active.get('title') or '', witness='testpilot-history-'+str(proof), limit=limit)
                except dom.service.Failure as exc:
                    if exc.result['code'] == 'html_history_inspector_in_use':
                        return exc.result
                    result = exc.result
                finally:
                    cleanup = worker('close')
            finally:
                runtime._state['window_key'] = None
            if cleanup.get('unclaimed'):
                return dom.fail('html_history_cleanup_failed', 'An unverified Web Inspector remains open.',
                                reason=result.get('reason') or 'inspector_unverified', detail=result.get('error'))
            if not result.get('ok'):
                return result
            checked = dom.run(runtime, client, 'page', key, handle, strict_pages=True)
            if not checked.get('ok'):
                return checked
            if checked.get('document_id') != page['document_id']:
                raise InspectorError('The HTML field navigated while reading its console.')
            return dict(result, document_id=page['document_id'])
    except dom.service.Failure as exc:
        return exc.result
    except _keyboard.KeyboardError as exc:
        return dom.fail(exc.code, str(exc), **exc.details)
    except (InspectorError, OSError, psutil.Error, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return dom.fail('html_history_scope_unknown', str(exc) or 'Could not verify the native inspector.',
                        reason=getattr(exc, 'reason', 'inspector_unavailable'))


def dispatch(request):
    if request['operation'].startswith('expanded_'):
        from _html_console_windows import dispatch as expanded
        return expanded(request)
    try:
        return desktop_operation(request)
    except _keyboard.KeyboardError as exc:
        return dom.fail(exc.code, str(exc))
    except InspectorError as exc:
        code = 'html_history_cleanup_failed' if request['operation'] == 'close' else 'html_history_scope_unknown'
        return dom.fail(code, str(exc), reason=exc.reason)
    except Exception:
        if request['operation'] == 'close':
            return dom.fail('html_history_cleanup_failed', 'The native Web Inspector may still be open.')
        return dom.fail('html_history_scope_unknown', 'Could not verify the addressed document and its visible console.')


if __name__ == '__main__':
    print(json.dumps(dispatch(json.loads(sys.stdin.buffer.read())), ensure_ascii=True))
