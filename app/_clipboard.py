"""Text clipboard for the verified local client's Windows session or X11 display."""
import atexit
import ctypes
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import tempfile
import threading
import time


_LIMIT = 1024 * 1024
_OWNERS = {}
_LOCK = threading.Lock()


class Failure(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _failure(exc):
    return dict(ok=False, code=exc.code, error=str(exc))


def validate(text):
    if not isinstance(text, str) or '\0' in text or len(text.encode('utf-8')) > _LIMIT:
        raise Failure('invalid_clipboard_text', 'Use Unicode text without NUL, up to 1 MiB in UTF-8.')
    return text


def action(client, *, text=None):
    import _keyboard

    if sys.platform not in ('win32', 'linux'):
        return dict(ok=False, code='clipboard_platform_unsupported', error='The text clipboard requires Windows or Linux X11.')
    deadline = min(time.monotonic() + 5, getattr(client, '_io_deadline', None) or float('inf'))
    try:
        if text is not None:
            validate(text)
        pid, created = _keyboard._local_process(client, deadline=deadline)
        request = dict(pid=pid, created=created, text=text, deadline=deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Failure('clipboard_timeout', 'No time remains to access the clipboard.')
        isolated = vars(client).get('_isolated_process')
        if isolated is not None:
            result = isolated.call('clipboard', request, timeout=remaining)
        elif sys.platform == 'linux':
            result = linux_operation(request, remaining, environment=_client_x11_environment(pid))
        else:
            result = _worker(request, remaining)
        if result.get('timed_out'):
            raise Failure('clipboard_timeout', 'The clipboard request timed out.')
        return result
    except _keyboard.KeyboardError as exc:
        return dict(ok=False, code=exc.code.replace('keyboard_', 'clipboard_', 1), error=str(exc))
    except Failure as exc:
        return _failure(exc)
    except (TimeoutError, subprocess.TimeoutExpired):
        return dict(ok=False, code='clipboard_timeout', error='The clipboard request timed out.')
    except (OSError, ValueError, UnicodeError):
        return dict(ok=False, code='clipboard_unavailable', error='Cannot access the connected client clipboard.')


def _worker(request, timeout, *, environment=None):
    result = subprocess.run([sys.executable, '-B', str(Path(__file__))],
                            input=json.dumps(request).encode('utf-8'), capture_output=True,
                            timeout=timeout, env=environment,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise Failure('clipboard_unavailable', 'The clipboard helper did not return a result.')
    return json.loads(result.stdout)


def _process(request):
    import psutil
    from _client_process import is_linux_client_process

    process = psutil.Process(request['pid'])
    match = (is_linux_client_process(process) if sys.platform == 'linux'
             else process.name().casefold() in ('1cv8.exe', '1cv8c.exe'))
    if not match or process.create_time() != request['created']:
        raise Failure('clipboard_client_changed', 'The connected 1C process changed.')
    return process


def _client_x11_environment(pid):
    import psutil

    try:
        selected = psutil.Process(pid).environ()
    except psutil.Error:
        return None
    display = selected.get('DISPLAY')
    if not display:
        return None
    environment = dict(os.environ, DISPLAY=display)
    if authority := selected.get('XAUTHORITY'):
        environment['XAUTHORITY'] = authority
    elif display != os.environ.get('DISPLAY'):
        environment.pop('XAUTHORITY', None)
    return environment


def windows(request):
    import pywintypes
    import win32clipboard as clip
    import win32gui

    _process(request)
    own_session, client_session = ctypes.c_uint32(), ctypes.c_uint32()
    session = ctypes.windll.kernel32.ProcessIdToSessionId
    if not (session(os.getpid(), ctypes.byref(own_session))
            and session(request['pid'], ctypes.byref(client_session))
            and own_session.value == client_session.value):
        raise Failure('clipboard_desktop_unavailable', 'The 1C client belongs to another Windows session.')
    window = win32gui.CreateWindow('Static', '', 0, 0, 0, 1, 1, 0, 0, 0, None)
    try:
        while True:
            remaining = request['deadline'] - time.monotonic()
            if remaining <= 0:
                raise Failure('clipboard_timeout', 'The Windows clipboard is busy.')
            try:
                clip.OpenClipboard(window)
                break
            except pywintypes.error:
                time.sleep(min(.03, remaining))
        try:
            if request['text'] is not None:
                clip.EmptyClipboard()
                clip.SetClipboardText(validate(request['text']), clip.CF_UNICODETEXT)
                return dict(ok=True, written=True)
            text = clip.GetClipboardData(clip.CF_UNICODETEXT) if clip.IsClipboardFormatAvailable(clip.CF_UNICODETEXT) else None
            return dict(ok=True, text=validate(text) if text is not None else None)
        finally:
            clip.CloseClipboard()
    finally:
        win32gui.DestroyWindow(window)


def _retire(owner):
    if owner.poll() is None:
        owner.terminate()
        try:
            owner.wait(timeout=.25)
        except subprocess.TimeoutExpired:
            owner.kill()
            owner.wait()
    if owner.stdout:
        owner.stdout.close()


@atexit.register
def release_linux_owners():
    with _LOCK:
        for owner in _OWNERS.values():
            _retire(owner)
        _OWNERS.clear()


def linux_operation(request, timeout, *, environment=None):
    if request['text'] is None:
        return _worker(request, timeout, environment=environment)
    display = (environment if environment is not None else os.environ).get('DISPLAY', '')
    if not _LOCK.acquire(timeout=timeout):
        raise Failure('clipboard_timeout', 'Another clipboard writer did not finish in time.')
    try:
        with tempfile.TemporaryFile() as body:
            body.write(json.dumps(request).encode('utf-8'))
            body.seek(0)
            owner = subprocess.Popen([sys.executable, '-B', str(Path(__file__))], stdin=body,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment)
        try:
            if not select.select([owner.stdout], [], [], max(0, request['deadline'] - time.monotonic()))[0]:
                raise Failure('clipboard_timeout', 'The X11 clipboard owner did not become ready.')
            line = owner.stdout.readline()
            reply = json.loads(line) if line else dict(ok=False, code='clipboard_unavailable',
                                                      error='The X11 clipboard owner exited.')
        except BaseException:
            _retire(owner)
            raise
        if reply.get('ok'):
            previous = _OWNERS.pop(display, None)
            _OWNERS[display] = owner
            if previous is not None:
                _retire(previous)
        else:
            _retire(owner)
        return reply
    finally:
        _LOCK.release()


def _x11(request):
    from Xlib import X, display
    from Xlib.ext import res

    process = _process(request)
    if not re.fullmatch(r'(?:unix/?)?:\d+(?:\.\d+)?', os.environ.get('DISPLAY', '')):
        raise Failure('clipboard_desktop_unavailable', 'The client must use a local X11 display.')
    connection = display.Display()
    try:
        version = connection.res_query_version() if connection.has_extension('X-Resource') else None
        if version is None or (version.server_major, version.server_minor) < (1, 2):
            raise Failure('clipboard_desktop_unavailable', 'X-Resource 1.2 is needed to verify the client display.')
        matches = connection.res_query_client_ids([dict(client=0, mask=res.LocalClientPIDMask)]).ids
        if not any(list(item.value) == [process.pid] for item in matches):
            raise Failure('clipboard_desktop_unavailable', 'The connected client is on another display.')
        screen = connection.screen()
        window = screen.root.create_window(0, 0, 1, 1, 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
                                           event_mask=X.PropertyChangeMask)
        atoms = {name: connection.intern_atom(name) for name in
                 ('CLIPBOARD', 'UTF8_STRING', 'TARGETS', 'STRING', 'ATOM', 'INCR', '_TESTPILOT_CLIPBOARD')}
        if request['text'] is None:
            return _read_x11(connection, window, atoms, request['deadline'])
        _own_x11(connection, window, atoms, validate(request['text']))
        return None
    finally:
        connection.close()


def _events(connection, deadline=None):
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise Failure('clipboard_timeout', 'The X11 clipboard owner did not reply.')
        if connection.pending_events():
            yield connection.next_event()
        else:
            timeout = None if deadline is None else max(0, deadline - time.monotonic())
            if not select.select([connection], [], [], timeout)[0]:
                raise Failure('clipboard_timeout', 'The X11 clipboard owner did not reply.')


def _read_x11(connection, window, atoms, deadline):
    from Xlib import X

    clipboard, prop = atoms['CLIPBOARD'], atoms['_TESTPILOT_CLIPBOARD']
    if connection.get_selection_owner(clipboard) == X.NONE:
        return dict(ok=True, text=None)
    for encoding, codec in (('UTF8_STRING', 'utf-8'), ('STRING', 'latin-1')):
        window.convert_selection(clipboard, atoms[encoding], prop, X.CurrentTime)
        connection.flush()
        events = _events(connection, deadline)
        event = next(e for e in events if e.type == X.SelectionNotify and e.selection == clipboard)
        if event.property == X.NONE:
            continue
        def property_data():
            item = window.get_property(prop, X.AnyPropertyType, 0, (_LIMIT + 3) // 4)
            if item is not None and item.bytes_after:
                raise Failure('clipboard_too_large', 'The clipboard text exceeds 1 MiB.')
            return item

        value = property_data()
        if value is None:
            raise Failure('clipboard_unavailable', 'The clipboard selection did not include data.')
        window.delete_property(prop)
        connection.flush()
        if value.property_type == atoms['INCR']:
            data = bytearray()
            for event in events:
                if event.type != X.PropertyNotify or event.atom != prop or event.state != X.PropertyNewValue:
                    continue
                chunk = property_data()
                window.delete_property(prop)
                connection.flush()
                if chunk is None or not len(chunk.value):
                    break
                data.extend(bytes(chunk.value))
                if len(data) > _LIMIT:
                    raise Failure('clipboard_too_large', 'The clipboard text exceeds 1 MiB.')
        else:
            data = bytes(value.value)
        return dict(ok=True, text=validate(data.decode(codec)))
    return dict(ok=True, text=None)


def _own_x11(connection, window, atoms, text):
    from Xlib import X
    from Xlib.protocol import event

    clipboard = atoms['CLIPBOARD']
    window.set_selection_owner(clipboard, X.CurrentTime)
    connection.sync()
    if connection.get_selection_owner(clipboard) != window:
        raise Failure('clipboard_unavailable', 'Could not own the X11 clipboard selection.')
    print(json.dumps(dict(ok=True, written=True)), flush=True)
    for request in _events(connection):
        if request.type == X.SelectionClear:
            return
        if request.type != X.SelectionRequest:
            continue
        prop = request.property or request.target
        if request.target == atoms['TARGETS']:
            request.requestor.change_property(prop, atoms['ATOM'], 32,
                                              [atoms[k] for k in ('TARGETS', 'UTF8_STRING', 'STRING')])
        elif request.target in (atoms['UTF8_STRING'], atoms['STRING']):
            codec = 'utf-8' if request.target == atoms['UTF8_STRING'] else 'latin-1'
            try:
                data = text.encode(codec)
            except UnicodeEncodeError:
                prop = X.NONE
            else:
                for start in range(0, max(1, len(data)), 32768):
                    request.requestor.change_property(prop, request.target, 8, data[start:start + 32768],
                                                      X.PropModeAppend if start else X.PropModeReplace)
        else:
            prop = X.NONE
        request.requestor.send_event(event.SelectionNotify(time=request.time, requestor=request.requestor,
                                                          selection=request.selection, target=request.target, property=prop))
        connection.flush()


if __name__ == '__main__':
    try:
        request = json.load(sys.stdin)
        reply = windows(request) if sys.platform == 'win32' else _x11(request)
    except Failure as exc:
        reply = _failure(exc)
    except Exception:
        reply = dict(ok=False, code='clipboard_unavailable', error='The desktop clipboard is unavailable.')
    if reply is not None:
        print(json.dumps(reply), flush=True)
