"""Bounded native window operations for addressed HTML fields."""
import hashlib
import json
import os
import re
import select
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from importlib.util import find_spec
from pathlib import Path

from _screenshots import CaptureError, resolve_process
from _connections import client_connected


_desktop_lock = threading.Lock()
FEATURES = frozenset({'html_file_picker', 'html_screenshot'})
CANCELLATION = ContextVar('html_desktop_cancellation', default=None)
_X11_DISPLAY = re.compile(r'(?:unix/?)?:\d+(?:\.\d+)?')


class Cancellation:
    def __init__(self):
        self.cancelled = threading.Event()
        self.lease = None
        self.started = False
        self.request_id = None
        self.selected = False
        self.clicked = False
        self.stage = 'check_target'

    def cancel(self):
        self.cancelled.set()
        if self.lease is not None:
            self.lease.revoke()


def capabilities(client, deadline=None):
    """Cache desktop eligibility for a live transport without polling 1C."""
    if sys.platform == 'win32':
        if find_spec('win32gui') is None:
            return frozenset()
    elif sys.platform == 'linux':
        if find_spec('Xlib') is None or not (vars(client).get('_isolated_process')
                                           or _X11_DISPLAY.fullmatch(os.environ.get('DISPLAY', ''))):
            return frozenset()
    else:
        return frozenset()
    sock = vars(client).get('s')
    if sock is None:
        return frozenset()
    cached = vars(client).get('_html_desktop_socket')
    if cached is not None and cached[0] is sock:
        return cached[1]
    try:
        until = time.monotonic() + 1.5
        response = native_call(client, until if deadline is None else min(until, deadline), operation='capabilities')
    except CaptureError:
        return frozenset()
    result = frozenset(response['features']) & FEATURES
    if result:
        client._html_desktop_socket = (sock, result)
    return result


@contextmanager
def operation(client, deadline, *, guard=None):
    """Keep local picker operations from competing for a shared desktop."""
    shared = vars(client).get('_isolated_process') is None
    if shared:
        if guard is None:
            if not _desktop_lock.acquire(timeout=max(0., deadline - time.monotonic())):
                raise CaptureError('html_io_timeout', 'The local desktop is busy.')
        else:
            while True:
                guard()
                if _desktop_lock.acquire(timeout=min(.1, max(0., deadline - time.monotonic()))):
                    break
    try:
        yield
    finally:
        if shared:
            _desktop_lock.release()


class Lease:
    def __init__(self, client, deadline):
        self.client = client
        self.deadline = deadline
        self.directory = None

    def __enter__(self):
        cancel = CANCELLATION.get()
        self.directory = tempfile.TemporaryDirectory(prefix='testpilot-html-')
        self.filename = str(Path(self.directory.name, 'live'))
        Path(self.filename).touch()
        self.client._html_desktop_lease = self
        if cancel is not None:
            cancel.lease = self
        try:
            self.check()
        except BaseException:
            self.__exit__()
            raise
        return self

    def revoke(self):
        if self.directory is not None:
            Path(self.filename).unlink(missing_ok=True)

    def __exit__(self, *_):
        self.revoke()
        if self.directory is not None:
            self.directory.cleanup()
        if getattr(self.client, '_html_desktop_lease', None) is self:
            self.client._html_desktop_lease = None

    def retain_directory(self):
        """Transfer cleanup of the revoked operation files to its recovery state."""
        self.revoke()
        directory, self.directory = self.directory, None
        return directory

    def request(self):
        return dict(lease=self.filename)

    def check(self):
        cancel = CANCELLATION.get()
        if not client_connected(self.client) or cancel is not None and cancel.cancelled.is_set():
            self.revoke()
        check_lease(dict(self.request(), deadline=self.deadline))


def check_lease(request):
    if time.monotonic() >= request['deadline'] or (request.get('lease') and not Path(request['lease']).is_file()):
        raise CaptureError('html_io_timeout', 'The local desktop operation expired or was cancelled.')


def file_identity(request):
    path = request['path']
    unavailable = dict(ok=False, code='html_file_unavailable', error='Use a readable absolute path to a shared local file.')
    try:
        filename = Path(path)
        if not filename.is_absolute() or re.search(r'[\x00-\x1f]', path):
            return unavailable
        if sys.platform == 'win32':
            import ctypes

            if (not re.fullmatch(r'[A-Za-z]:', filename.drive) or re.search(r'[<>:"|?*]', path[2:])
                    or ctypes.windll.kernel32.GetDriveTypeW(filename.anchor) != 3):
                return unavailable
        elif os.stat('/proc/self/ns/mnt').st_ino != os.stat(f'/proc/{request["pid"]}/ns/mnt').st_ino:
            return unavailable
        if filename.is_reserved():
            return unavailable

        def identity(fd):
            st = os.fstat(fd)
            instance = (st.st_dev, st.st_ino)
            if sys.platform == 'win32':
                import msvcrt
                import win32file
                info = win32file.GetFileInformationByHandle(msvcrt.get_osfhandle(fd))
                instance = (info[4], info[8], info[9])
            return (*instance, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

        flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode):
                return unavailable
            limit = 50 * 1024 * 1024
            if st.st_size > limit:
                return dict(ok=False, code='html_file_too_large', error='Select a local file of at most 50 MiB.')
            original = identity(fd)
            digest = hashlib.sha256()
            size = 0
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                size += len(block)
                if size > limit:
                    return unavailable
                digest.update(block)
            requested = os.open(path, flags)
            try:
                stable = original == identity(fd) == identity(requested)
            finally:
                os.close(requested)
            if size != st.st_size or not stable:
                return dict(ok=False, code='html_file_content_mismatch', error='The local file changed during verification.')
        return dict(ok=True, name=filename.name, size=size, identity=original,
                    digest=digest.hexdigest())
    except (OSError, ValueError):
        return unavailable


def windows(pid):
    import ctypes
    from ctypes import wintypes
    import win32con as C
    import win32gui as gui
    import win32process as process
    from _native_window import _GUIThreadInfo

    user = ctypes.WinDLL('user32', use_last_error=True)
    user.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo)]
    user.GetGUIThreadInfo.restype = wintypes.BOOL
    rows = []

    def collect(hwnd, _):
        thread, owner_pid = process.GetWindowThreadProcessId(hwnd)
        if owner_pid != pid or not gui.IsWindowVisible(hwnd) or gui.IsIconic(hwnd):
            return
        state = _GUIThreadInfo(cbSize=ctypes.sizeof(_GUIThreadInfo))
        active = user.GetGUIThreadInfo(thread, ctypes.byref(state)) and state.hwndActive == hwnd
        owner = gui.GetWindow(hwnd, C.GW_OWNER)
        cls, title = gui.GetClassName(hwnd), gui.GetWindowText(hwnd)
        rect = list(gui.GetWindowRect(hwnd))
        shadow = (cls in ('V8Window', 'V8Window0.0') and not title and not active
                  and min(rect[2]-rect[0], rect[3]-rect[1]) <= 12)
        rows.append(dict(id=hwnd, owner=owner, active=bool(active), focus=state.hwndFocus if active else None,
                         kind=cls, title=title, rect=rect,
                         foreground=gui.GetForegroundWindow() == hwnd,
                         modal=cls == '#32770' or bool(owner and not gui.IsWindowEnabled(owner) and not shadow)))

    gui.EnumWindows(collect, None)
    return rows


def linux(pid, *, capabilities=False, connection=None):
    if not _X11_DISPLAY.fullmatch(os.environ.get('DISPLAY', '')):
        raise CaptureError('html_desktop_unavailable', 'Use the local client X11 display.')
    from Xlib import X, display
    from Xlib.error import BadWindow
    from Xlib.ext import res

    d = connection if connection is not None else display.Display()
    try:
        r = d.res_query_version()
        if (r.server_major, r.server_minor) < (1, 2):
            raise CaptureError('html_desktop_unavailable', 'X-Resource 1.2 is required to identify the client window.')
        root = d.screen().root
        active = set()
        focus = d.get_input_focus().focus
        for _ in range(32):
            if not getattr(focus, 'id', None) or focus.id == root.id:
                break
            active.add(focus.id)
            focus = focus.query_tree().parent
        atoms = {name: d.intern_atom(name) for name in (
            '_NET_WM_NAME', 'WM_TRANSIENT_FOR', '_NET_WM_STATE', '_NET_WM_STATE_MODAL',
            '_NET_WM_WINDOW_TYPE', '_NET_WM_WINDOW_TYPE_DIALOG')}
        rows = []
        pending = list(root.query_tree().children)
        count = 0
        while pending:
            count += 1
            if count > 2048:
                raise CaptureError('html_desktop_unavailable', 'Too many X11 windows to identify the client safely.')
            w = pending.pop()
            try:
                attrs = w.get_attributes()
                if attrs.map_state != X.IsViewable:
                    continue
                ids = d.res_query_client_ids([dict(client=w.id, mask=res.LocalClientPIDMask)]).ids
                if not any(list(item.value) == [pid] for item in ids):
                    pending.extend(w.query_tree().children)
                    continue
                g = w.get_geometry()
                if g.width < 16 or g.height < 16 or g.depth == 0:
                    continue
                xy = root.translate_coords(w, 0, 0)
                def prop(name, default):
                    p = w.get_full_property(atoms[name], X.AnyPropertyType)
                    return p.value if p is not None else default
                title = prop('_NET_WM_NAME', None) or w.get_wm_name() or ''
                if isinstance(title, bytes):
                    title = title.decode('utf-8', 'replace')
                owner = prop('WM_TRANSIENT_FOR', [0])[0]
                modal = atoms['_NET_WM_STATE_MODAL'] in prop('_NET_WM_STATE', [])
                dialog = atoms['_NET_WM_WINDOW_TYPE_DIALOG'] in prop('_NET_WM_WINDOW_TYPE', [])
                rows.append(dict(id=w.id, owner=owner, active=w.id in active, foreground=w.id in active,
                                 focus=getattr(d.get_input_focus().focus, 'id', None) if w.id in active else None,
                                 title=title, rect=[xy.x, xy.y, xy.x + g.width, xy.y + g.height],
                                 kind='dialog' if dialog else 'window', modal=modal or bool(dialog and owner),
                                 modal_hint=modal,
                                 popup=bool(attrs.override_redirect)))
            except BadWindow:
                continue
        if capabilities:
            extensions = (('XTEST', 'html_file_picker'), ('Composite', 'html_screenshot'))
            return [name for extension, name in extensions if rows and d.has_extension(extension)]
        return rows
    finally:
        if connection is None:
            d.close()


def dispatch(request):
    import psutil
    try:
        pid = request['pid']
        p = psutil.Process(pid)
        if p.create_time() != request['created'] or not p.is_running():
            raise CaptureError('html_client_changed', 'The connected 1C process changed.')
        check_lease(request)
        if request.get('operation') in ('native_file_describe', 'native_file_state', 'native_file_reply'):
            from _native_dialog_desktop import dispatch as file_dialog
            if sys.platform == 'linux':
                try:
                    same = os.path.samefile('/proc/self/ns/mnt', f'/proc/{pid}/ns/mnt')
                except OSError:
                    same = False
                request = dict(request, same_filesystem=same)
            return file_dialog(request)
        if request.get('operation') == 'capabilities':
            features = (sorted(FEATURES) if windows(pid) else []) if sys.platform == 'win32' else linux(pid, capabilities=True)
            return dict(ok=True, features=features)
        rows = windows(pid) if sys.platform == 'win32' else linux(pid)
        if request.get('operation') in ('open_picker', 'pick_file', 'cancel_picker'):
            return picker_operation(request, rows)
        return dict(ok=True, windows=rows)
    except CaptureError as exc:
        return dict(ok=False, code=exc.code, error=str(exc))
    except (OSError, ValueError, ImportError, psutil.Error):
        return dict(ok=False, code='html_desktop_unavailable', error='The local desktop could not be inspected.')


def native_call(client, deadline, *, identity=None, before_dispatch=None, **options):
    if sys.platform not in ('win32', 'linux'):
        raise CaptureError('html_desktop_unsupported', 'This action requires a local Windows or Linux/X11 client.')
    if identity is not None and options.get('operation') not in (None, 'cancel_picker'):
        raise ValueError('Saved process identity is limited to cleanup.')
    pid, created = resolve_process(client,deadline) if identity is None else identity
    # A GTK reply can verify the path twice when the first Enter dismisses completion.
    limit = 6. if options.get('operation') == 'native_file_reply' and sys.platform == 'linux' else 3.
    time_left = min(limit, deadline - time.monotonic())
    if time_left <= 0:
        raise CaptureError('html_io_timeout', 'The desktop operation expired.')
    isolated = vars(client).get('_isolated_process')
    request = dict(options, pid=pid, created=created, deadline=deadline, isolated=isolated is not None)
    if before_dispatch is not None:
        before_dispatch()
    try:
        if isolated is None:
            result = subprocess.run([sys.executable, str(Path(__file__))], input=json.dumps(request).encode(),
                capture_output=True, timeout=time_left, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode or len(result.stdout) > 1024 * 1024:
                raise OSError('Invalid desktop response.')
            response = json.loads(result.stdout)
        else:
            response = isolated.call('html_desktop', request, timeout=time_left)
    except subprocess.TimeoutExpired as exc:
        raise CaptureError('html_io_timeout', 'The local desktop did not respond before the deadline.') from exc
    except (OSError, ValueError) as exc:
        if isinstance(exc, CaptureError):
            raise
        raise CaptureError('html_desktop_unavailable', 'The local desktop could not be inspected.') from exc
    if not response.get('ok'):
        raise CaptureError(response['code'], response['error'])
    return response


def inventory(client, deadline, *, identity=None):
    return native_call(client, deadline, identity=identity)['windows']


def picker_owner(rows, title, owner):
    matches = [w for w in rows if w['modal'] and w['owner'] == owner
               and w['title'] in (title, title + ': FilePicker')]
    return matches[0] if len(matches) == 1 else None


def picker_operation(request, rows):
    pid = request['pid']
    picker = picker_owner(rows, request['title'], request['owner'])
    if not picker or picker['id'] != request['picker']:
        raise CaptureError('html_file_dialog_unavailable', 'The Testpilot file picker is no longer available.')
    operation = request['operation']
    modals = [w for w in rows if w['modal'] and w['id'] != picker['id']]
    if operation == 'open_picker':
        if modals or not picker['active']:
            raise CaptureError('html_file_dialog_unavailable', 'The Testpilot file picker is not ready to open.')
        from _keyboard import dispatch as keyboard
        check_lease(request)
        return keyboard(dict(request, title=picker['title'], window_id=picker['id'], keys=['ENTER']))
    if len(modals) != 1 or modals[0]['owner'] != picker['id'] or modals[0]['id'] != request['dialog']:
        raise CaptureError('html_file_dialog_unavailable', 'The file dialog could not be tied to the Testpilot picker.')
    dialog = modals[0]
    check_lease(request)
    if sys.platform == 'win32':
        return _pick_windows(request, dialog, pid)
    return _pick_linux(request, dialog)


def _pick_windows(request, dialog, pid):
    import win32gui as gui
    import win32con as C
    import win32process as process

    hwnd = dialog['id']
    def verified():
        check_lease(request)
        return (gui.IsWindow(hwnd) and gui.IsWindowVisible(hwnd)
                and (request.get('isolated') or gui.GetForegroundWindow() == hwnd)
                and process.GetWindowThreadProcessId(hwnd)[1] == pid and gui.GetWindow(hwnd, C.GW_OWNER) == dialog['owner']
                and gui.GetClassName(hwnd) == '#32770' and time.monotonic() < request['deadline'])

    if not verified() or dialog['title'].strip().casefold() not in ('upload', 'file upload', 'select file', 'выбор файла'):
        raise CaptureError('html_file_dialog_unavailable', 'The Windows file chooser could not be identified.')
    cancel = request['operation'] == 'cancel_picker'
    button_id = C.IDCANCEL if cancel else C.IDOK
    button = gui.GetDlgItem(hwnd, button_id)
    if not button or not gui.IsWindowEnabled(button) or process.GetWindowThreadProcessId(button)[1] != pid:
        raise CaptureError('html_file_dialog_unavailable', 'The Windows file chooser button is unavailable.')
    if not cancel:
        edits = []
        def find_edit(control, _):
            if (gui.GetDlgCtrlID(control) == 1148 and gui.GetClassName(control) == 'Edit'
                    and gui.IsWindowVisible(control) and gui.IsWindowEnabled(control)
                    and process.GetWindowThreadProcessId(control)[1] == pid):
                edits.append(control)
        gui.EnumChildWindows(hwnd, find_edit, None)
        if len(edits) != 1 or not verified():
            raise CaptureError('html_file_dialog_unavailable', 'Could not identify the Windows file name entry.')
        filename = request['filename']
        flags = C.SMTO_ABORTIFHUNG
        milliseconds = max(1, min(500, int(1000*(request['deadline']-time.monotonic()))))
        gui.SendMessageTimeout(edits[0], C.WM_SETTEXT, 0, filename, flags, milliseconds)
        size = len(filename.encode('utf-16-le')) // 2 + 1
        buffer = gui.PyMakeBuffer(size*2)
        gui.SendMessageTimeout(edits[0], C.WM_GETTEXT, size, buffer, flags, milliseconds)
        if bytes(buffer).decode('utf-16-le').split('\0', 1)[0] != filename:
            raise CaptureError('html_file_dialog_unavailable', 'The Windows chooser did not accept the requested path.')
    if not verified():
        raise CaptureError('html_file_dialog_unavailable', 'The Windows file chooser changed before confirmation.')
    gui.PostMessage(hwnd, C.WM_COMMAND, button_id, button)
    return {'ok': True}


def _pick_linux(request, dialog, *, instance=None, verify_file=None, bind_confirmation=None):
    from Xlib import X, XK, Xatom, display
    from Xlib.error import BadWindow
    from Xlib.ext import res, xtest

    if instance is None and (dialog['kind'] != 'dialog' or not dialog.get('modal_hint')
                             or dialog['title'].strip().casefold() not in ('select file', 'выбор файла')):
        raise CaptureError('html_file_dialog_unavailable', 'The GTK file chooser could not be identified.')
    d = display.Display()
    try:
        window = d.create_resource_object('window', dialog['id'])
        root = d.screen().root
        def owns_focus():
            return dialog_open() and focus_in_dialog()

        def dialog_open():
            ids = d.res_query_client_ids([dict(client=window.id, mask=res.LocalClientPIDMask)]).ids
            owner = window.get_wm_transient_for()
            return (any(list(i.value) == [request['pid']] for i in ids)
                    and getattr(owner, 'id', None) == dialog['owner']
                    and window.get_attributes().map_state == X.IsViewable
                    and (instance is None or instance(d, window, dialog)))

        def focus_in_dialog():
            focus = d.get_input_focus().focus
            for _ in range(24):
                if getattr(focus, 'id', None) == window.id:
                    return True
                if getattr(focus, 'id', None) in (None, root.id):
                    return False
                focus = focus.query_tree().parent
            return False

        check_lease(request)
        if not owns_focus() and request.get('isolated'):
            d.grab_server()
            try:
                check_lease(request)
                if not dialog_open():
                    raise CaptureError('file_dialog_ref_stale', 'The GTK file dialog changed before focusing it.')
                window.set_input_focus(X.RevertToParent, X.CurrentTime)
                d.sync()
            finally:
                d.ungrab_server()
                d.sync()
        if not owns_focus():
            raise CaptureError('html_file_dialog_unavailable', 'The GTK file chooser did not receive focus.')
        if not d.has_extension('XTEST'):
            raise CaptureError('html_desktop_unavailable', 'The X11 server does not support XTest.')

        def keycode(symbol):
            sym = XK.string_to_keysym(symbol)
            code = d.keysym_to_keycode(sym)
            if not code:
                raise CaptureError('html_file_dialog_unavailable', 'A required key is unavailable in the X11 keyboard map.')
            return code

        effect = request.get('effect')

        def send(strokes, focus=None, selection_owner=None, *, phase=None, require_clear_popup=False):
            d.grab_server()
            try:
                check_lease(request)
                if (not owns_focus() or any(d.query_keymap())
                        or focus is not None and d.get_input_focus().focus != focus
                        or selection_owner is not None
                        and getattr(d.get_selection_owner(Xatom.PRIMARY), 'id', None) != selection_owner):
                    raise CaptureError('html_file_dialog_unavailable', 'The GTK chooser changed before the keystroke.')
                overlays = None
                if phase == 'confirmation_sent' and instance is not None:
                    overlays = picker_popups(connection=d)
                    if overlays is None or (require_clear_popup and overlays):
                        raise CaptureError('file_dialog_blocked', 'A different window is over the GTK file dialog.')
                for keys in strokes:
                    check_lease(request)
                    if phase is not None and effect[phase] is False:
                        if phase == 'confirmation_sent' and bind_confirmation is not None:
                            bind_confirmation(window)
                        effect[phase] = None
                    pressed = []
                    try:
                        for k in keys:
                            xtest.fake_input(d, X.KeyPress, k)
                            pressed.append(k)
                    finally:
                        for k in reversed(pressed):
                            xtest.fake_input(d, X.KeyRelease, k)
                d.sync()
                if phase is not None:
                    effect[phase] = True
                return overlays
            finally:
                d.ungrab_server()
                d.sync()

        def picker_popups(connection=None):
            rows = linux(request['pid'], connection=connection)
            bounds = next((row['rect'] for row in rows if row['id'] == window.id), None)
            if bounds is None or any(row['modal'] and row['id'] != window.id for row in rows):
                return None
            left, top, right, bottom = bounds
            return {row['id'] for row in rows if row['popup'] and row['id'] != window.id
                    and (row['owner'] == window.id or
                         left <= row['rect'][0] < right and top <= row['rect'][1] < bottom)}

        def popup_dismissed(before):
            if not before:
                return False
            until = min(request['deadline'], time.monotonic() + .35)
            while time.monotonic() < until:
                if not owns_focus():
                    return False
                current = picker_popups()
                if current is None or current - before:
                    return False
                if not current:
                    return True
                time.sleep(.025)
            return False

        if request['operation'] == 'cancel_picker':
            confirmation = 'confirmation_sent' if effect is not None else None
            before = send([(keycode('Escape'),)], phase=confirmation)
            if before:
                try:
                    if popup_dismissed(before):
                        send([(keycode('Escape'),)], phase=confirmation, require_clear_popup=True)
                except BadWindow:
                    pass
            return {'ok': True, 'confirmation_sent': True, 'input_changed': False}
        names = {'/':'slash', '-':'minus', '.':'period', '_':'minus', ':':'semicolon', '%':'5', '~':'grave', ' ':'space'}
        encoded = request['filename'] if instance is not None else Path(request['filename']).as_uri()
        control, shift, enter = map(keycode, ('Control_L', 'Shift_L', 'Return'))
        strokes = []
        for ch in encoded:
            if instance is not None and not (ch.isascii() and (ch.isalnum() or ch in '/.-_ ')):
                strokes.extend([(control, shift, keycode('u')),
                                *((keycode(digit),) for digit in f'{ord(ch):x}'),
                                (keycode('space'),)])
                continue
            symbol = names.get(ch, ch.lower())
            code = keycode(symbol)
            shifted = ch.isupper() or ch in '_%:~'
            # Check that the selected X11 key produces the intended character in the current group.
            expected = XK.string_to_keysym({'_':'underscore', '%':'percent', ':':'colon', '~':'asciitilde'}.get(
                ch, names.get(ch, ch)))
            if d.keycode_to_keysym(code, int(shifted)) not in (expected, 0 if not shifted else -1):
                code = 'file_dialog_path_unconfirmed' if instance is not None else 'html_file_dialog_unavailable'
                raise CaptureError(code, 'The current X11 keymap cannot type the requested file path.')
            strokes.append((shift, code) if shifted else (code,))
        a = keycode('a')
        send([(control, keycode('l'))])
        time.sleep(min(.15, max(0, request['deadline']-time.monotonic())))
        focus = d.get_input_focus().focus
        send([(control, a), *strokes], focus, phase='input_changed' if effect is not None else None)
        # GTK normally publishes the selected location text through PRIMARY. Read
        # it back before confirming, including when completion consumes Enter.
        probe = root.create_window(0, 0, 1, 1, 0, X.CopyFromParent, X.InputOnly, X.CopyFromParent)
        prop = d.intern_atom('_TESTPILOT_FILE_LOCATION')
        utf8 = d.intern_atom('UTF8_STRING')
        timestamp = d.intern_atom('TIMESTAMP')

        def primary(atom, property_type):
            owner = d.get_selection_owner(Xatom.PRIMARY)
            if not getattr(owner, 'id', None):
                return None, None
            ids = d.res_query_client_ids([dict(client=owner.id, mask=res.LocalClientPIDMask)]).ids
            if not any(list(i.value) == [request['pid']] for i in ids):
                return owner.id, None
            probe.delete_property(prop)
            probe.convert_selection(Xatom.PRIMARY, atom, prop, X.CurrentTime)
            d.flush()
            until = min(request['deadline'], time.monotonic() + .2)
            while time.monotonic() < until:
                while d.pending_events():
                    event = d.next_event()
                    if (event.type == X.SelectionNotify and event.requestor == probe
                            and event.selection == Xatom.PRIMARY and event.target == atom):
                        value = probe.get_full_property(prop, property_type)
                        if event.property == prop and value is not None and d.get_selection_owner(Xatom.PRIMARY) == owner:
                            return owner.id, value.value
                        return owner.id, None
                select.select([d.fileno()], [], [], max(0, until - time.monotonic()))
            return owner.id, None

        def verify_location():
            before_owner, before_time = primary(timestamp, X.AnyPropertyType)
            # End releases any previous selection in the location entry. Fresh
            # ownership or a fresh timestamp proves that the following Ctrl+A
            # read this entry, including on the second confirmation.
            send([(keycode('End'),), (control, a)], focus)
            # The chooser can claim PRIMARY before GTK can serve the entered text.
            readback_wait = 2. if instance is not None else .5
            until = min(request['deadline'], time.monotonic() + readback_wait)
            while time.monotonic() < until:
                owner, contents = primary(utf8, utf8)
                if contents is not None and bytes(contents) == encoded.encode('utf-8'):
                    current_owner, current_time = primary(timestamp, X.AnyPropertyType)
                    fresh = owner != before_owner or (before_time is not None and current_time is not None
                                                      and current_time != before_time)
                    if fresh and owner == current_owner and d.get_input_focus().focus == focus:
                        return owner
                time.sleep(.025)
            code = 'file_dialog_path_unconfirmed' if instance is not None else 'html_file_dialog_unavailable'
            raise CaptureError(code, 'Could not verify the path entered into the GTK chooser.')

        def confirm_location(owner, *, require_clear_popup=False):
            if verify_file is not None:
                verify_file()
            return send([(enter,)], focus, selection_owner=owner,
                        phase='confirmation_sent' if effect is not None else None,
                        require_clear_popup=require_clear_popup)

        try:
            owner = verify_location()
            before = confirm_location(owner)
            if instance is None:
                time.sleep(min(.3, max(0, request['deadline']-time.monotonic())))
                if dialog_open():
                    confirm_location(verify_location())
            elif popup_dismissed(before):
                # Moving the caret reopens GTK completion. Read the still-selected
                # location again without changing the entry or the current focus.
                current_owner, contents = primary(utf8, utf8)
                if current_owner == owner and contents is not None and bytes(contents) == encoded.encode('utf-8'):
                    confirm_location(owner, require_clear_popup=True)
        except BadWindow:
            pass
        finally:
            probe.destroy()
        if effect is not None:
            return dict(ok=True, **effect)
        return {'ok': True}
    finally:
        d.close()


if __name__ == '__main__':
    try:
        handler = file_identity if sys.argv[1:] == ['file_identity'] else dispatch
        response = handler(json.loads(sys.stdin.buffer.read()))
    except Exception:
        response = dict(ok=False, code='html_desktop_unavailable', error='The local desktop could not be inspected.')
    print(json.dumps(response))
