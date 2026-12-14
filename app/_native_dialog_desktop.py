"""Standard file chooser operations inside the verified 1C desktop."""

import json
import os
import stat
import subprocess
import sys
import time

from _html_desktop import check_lease
from _screenshots import CaptureError


_PROPERTY = 'Testpilot.NativeFileDialog.Instance'
_PENDING_PROPERTY = 'Testpilot.NativeFileDialog.AnswerPending'
_WIN_OPEN = frozenset({'open', 'открыть'})
_WIN_SAVE = frozenset({'save', 'сохранить'})
_WIN_FOLDER = frozenset({'select folder', 'choose folder', 'выбор папки', 'выбрать папку', 'выбрать каталог'})
_GTK_OPEN = frozenset({'open file', 'открытие файла', 'открыть файл'})
_GTK_SAVE = frozenset({'save', 'save file', 'save as', 'сохранить', 'сохранение файла', 'сохранить файл'})
_GTK_FOLDER = frozenset({'select folder', 'choose folder', 'выбор папки', 'выбор каталога', 'выбрать папку'})


def fail(code, message):
    raise CaptureError(code, message)


def file_stamp(filename):
    try:
        info = os.stat(filename)
    except FileNotFoundError:
        fail('file_not_found', 'The file does not exist on the 1C client computer.')
    except OSError:
        fail('file_dialog_file_unavailable', 'The file could not be inspected on the client computer.')
    if not stat.S_ISREG(info.st_mode):
        fail('file_dialog_file_unavailable', 'Choose an existing regular file.')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_file(filename, stamp):
    if filename is not None and file_stamp(filename) != stamp:
        fail('file_dialog_file_changed', 'The file changed before confirmation. Inspect the chooser before continuing.')


def maybe_stamp(request):
    filename = request.get('filename')
    if filename is None or not request.get('same_filesystem', True):
        return None
    return file_stamp(filename)


def state(closed=False, **extra):
    return dict(ok=True, dialog_closed=closed, **extra)


def blocker(row, text=None, *, cancel=False):
    out = {'title': row['title'], 'can_dismiss_for_cancel': cancel}
    if text:
        out['text'] = text
    return out


def missing_warning(text):
    return bool(text and any(marker in text.casefold() for marker in ('file not found', 'файл не найден')))


def dispatch(request):
    # Resolving the process and enforcing the original deadline is done by the
    # parent native worker. Below we also verify the exact window at mutation time.
    desktop = WindowsChooser if sys.platform == 'win32' else GtkChooser
    operation = request['operation']
    if operation == 'native_file_reply':
        effect = dict(input_changed=False, confirmation_sent=False)
        try:
            with desktop(dict(request, effect=effect)) as access:
                return access.answer(request['dialog'])
        except CaptureError as exc:
            return state(effect_error=dict(code=exc.code, error=str(exc)), **effect)
        except Exception:
            return state(effect_error=dict(code='file_dialog_unavailable',
                                           error='The system file dialog could not complete the request.'), **effect)
    with desktop(request) as access:
        if operation == 'native_file_describe':
            dialog = access.discover()
            # A busy status can precede construction of the name/type controls.
            until = min(request['deadline'], time.monotonic() + .5)
            while dialog is None and time.monotonic() < until:
                time.sleep(.04)
                check_lease(request)
                dialog = access.discover()
            return state(dialog=dialog, observation=access.inspect(dialog) if dialog else None)
        dialog = request['dialog']
        return access.inspect(dialog)


class WindowsChooser:
    def __init__(self, request):
        import ctypes
        from ctypes import wintypes
        import win32con
        import win32gui
        import win32process
        self.request = request
        self.C, self.gui, self.process = win32con, win32gui, win32process
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.SetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE]
        user.SetPropW.restype = wintypes.BOOL
        user.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user.GetPropW.restype = wintypes.HANDLE
        user.RemovePropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
        user.RemovePropW.restype = wintypes.HANDLE
        self.user = user

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def rows(self):
        from _html_desktop import windows
        return windows(self.request['pid'])

    def owns(self, hwnd, owner):
        return (self.gui.IsWindow(hwnd) and self.gui.IsWindow(owner)
                and self.process.GetWindowThreadProcessId(hwnd)[1] == self.request['pid']
                and self.process.GetWindowThreadProcessId(owner)[1] == self.request['pid']
                and self.gui.GetWindow(hwnd, self.C.GW_OWNER) == owner)

    def tag(self, hwnd):
        return self.user.GetPropW(hwnd, _PROPERTY)

    def mark(self, row, tag):
        check_lease(self.request)
        hwnd = row['id']
        # A Win32 window property belongs to the window instance. An HWND
        # reused for another window does not inherit this marker.
        if (not self.owns(hwnd, row['owner']) or not self.user.SetPropW(hwnd, _PROPERTY, tag) or
                not self.user.SetPropW(row['owner'], _PROPERTY, tag)):
            fail('file_dialog_unavailable', 'Could not bind the system file dialog instance.')
        if not self.exact(row, tag):
            fail('file_dialog_ref_stale', 'The file dialog changed during discovery.')

    def exact(self, dialog, tag):
        return (self.owns(dialog['id'], dialog['owner']) and self.tag(dialog['id']) == tag
                and self.tag(dialog['owner']) == tag)

    def message(self, hwnd, message, value=0, param=0):
        check_lease(self.request)
        timeout = max(1, min(500, round(1000 * (self.request['deadline'] - time.monotonic()))))
        return self.gui.SendMessageTimeout(hwnd, message, value, param, self.C.SMTO_ABORTIFHUNG, timeout)[1]

    def text(self, hwnd, length=None):
        size = length if length is not None else self.message(hwnd, self.C.WM_GETTEXTLENGTH)
        if not 0 < size <= 32768:
            return ''
        buffer = self.gui.PyMakeBuffer(2 * (size + 1))
        self.message(hwnd, self.C.WM_GETTEXT, size + 1, buffer)
        return bytes(buffer).decode('utf-16-le').split('\0', 1)[0]

    def item(self, hwnd, ident):
        try:
            result = self.gui.GetDlgItem(hwnd, ident)
        except self.gui.error:
            return None
        if result and self.gui.IsChild(hwnd, result) and self.process.GetWindowThreadProcessId(result)[1] == self.request['pid']:
            return result
        return None

    def classify(self, row):
        hwnd = row['id']
        if (row['kind'] != '#32770' or not row['owner'] or not self.owns(hwnd, row['owner'])
                or not self.gui.GetClassName(row['owner']).startswith('V8')):
            return None
        choose = self.item(hwnd, self.C.IDOK)
        cancel = self.item(hwnd, self.C.IDCANCEL)
        combo = self.item(hwnd, 1136)
        if not (choose and cancel and self.gui.GetClassName(choose) == self.gui.GetClassName(cancel) == 'Button'):
            return None
        caption = self.text(choose).replace('&', '').strip().casefold()
        edits = []
        save_edits = []
        tree = []

        def find_controls(control, _):
            if not self.gui.IsWindowVisible(control) or self.process.GetWindowThreadProcessId(control)[1] != self.request['pid']:
                return
            kind = self.gui.GetClassName(control)
            if kind == 'Edit':
                ident = self.gui.GetDlgCtrlID(control)
                if ident == 1148:
                    edits.append(control)
                elif ident == 1001 and self.gui.GetClassName(self.gui.GetParent(control)) == 'ComboBox':
                    # The modern Windows save picker uses nested name controls.
                    save_edits.append(control)
            elif kind == 'SysTreeView32':
                tree.append(control)

        self.gui.EnumChildWindows(hwnd, find_controls, None)
        if caption in _WIN_FOLDER or caption in ('ok', 'ок') and tree and not combo:
            return 'folder', None, choose, cancel
        if caption in _WIN_SAVE and (edits or combo or save_edits):
            return 'save', None, choose, cancel
        if caption in _WIN_OPEN and len(edits) == 1 and combo and self.gui.GetClassName(combo) == 'ComboBox':
            return 'open', edits[0], choose, cancel
        return None

    def discover(self):
        found = [(row, controls) for row in self.rows() if (controls := self.classify(row)) is not None]
        if len(found) != 1:
            return None
        row, controls = found[0]
        tag = self.request['tag']
        self.mark(row, tag)
        return {k: row[k] for k in ('id', 'owner', 'title')} | {'tag': tag, 'mode': controls[0]}

    def inspect(self, dialog):
        hwnd = dialog['id']
        if not self.gui.IsWindow(hwnd):
            return state(closed=True)
        if not self.exact(dialog, dialog['tag']):
            return state(stale=True)
        rows = self.rows()
        modals = [row for row in rows if row['modal'] and row['id'] != hwnd]
        child = modals[0] if modals else None
        text = self.read_warning(child) if len(modals) == 1 and child['owner'] == hwnd else None
        return state(blocker=blocker(child, text, cancel=missing_warning(text)) if child else None,
                     answer_pending=bool(self.user.GetPropW(hwnd, _PENDING_PROPERTY)),
                     visible=self.gui.IsWindowVisible(hwnd) and not self.gui.IsIconic(hwnd))

    def read_warning(self, row):
        if row['kind'] != '#32770' or not self.owns(row['id'], row['owner']):
            return None
        # The standard warning's ContentText is unavailable through WM_GETTEXT.
        script = (
            'Add-Type -AssemblyName UIAutomationClient; Add-Type -AssemblyName UIAutomationTypes; '
            f'$w=[Windows.Automation.AutomationElement]::FromHandle([IntPtr]{row["id"]}); '
            f'if ($w.Current.ProcessId -eq {self.request["pid"]}) {{ '
            '$c=New-Object Windows.Automation.PropertyCondition '
            '([Windows.Automation.AutomationElement]::AutomationIdProperty),"ContentText"; '
            '$e=$w.FindFirst([Windows.Automation.TreeScope]::Descendants,$c); '
            'if($e){ $e.Current.Name | ConvertTo-Json -Compress } }'
        )
        try:
            seconds = min(1.5, self.request['deadline'] - time.monotonic())
            if seconds <= 0:
                return None
            reply = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                                    '[Console]::OutputEncoding=[Text.Encoding]::UTF8; ' + script],
                                   capture_output=True, timeout=seconds,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
            if reply.returncode == 0 and len(reply.stdout) <= 16384 and self.owns(row['id'], row['owner']):
                text = json.loads(reply.stdout.decode('utf-8-sig'))
                return text[:2000] if isinstance(text, str) else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return None

    def focused_dialog(self, dialog):
        check_lease(self.request)
        hwnd = dialog['id']
        rows = self.rows()
        row = next((v for v in rows if v['id'] == hwnd), None)
        if (row is None or not self.exact(dialog, dialog['tag'])
                or not row['active'] or not (row['foreground'] or self.request.get('isolated'))
                or any(v['modal'] and v['id'] != hwnd for v in rows)):
            fail('file_dialog_ref_stale', 'The addressed file dialog is no longer the active chooser.')
        controls = self.classify(row)
        if controls is None or controls[0] != dialog['mode']:
            fail('file_dialog_ref_stale', 'The addressed file dialog changed its controls or mode.')
        return controls

    def answer(self, dialog):
        hwnd = dialog['id']
        cancel = self.request['cancel']
        filename = self.request.get('filename')
        stamp = maybe_stamp(self.request)
        dismissed = self.dismiss_missing(dialog) if cancel else False
        if self.user.GetPropW(hwnd, _PENDING_PROPERTY) and not dismissed:
            fail('file_dialog_answer_pending', 'A previous answer is still pending for this file dialog.')
        mode, edit, choose, cancel_button = self.focused_dialog(dialog)
        button = cancel_button if cancel else choose
        if not self.gui.IsWindowEnabled(button) or not cancel and (mode != 'open' or not self.gui.IsWindowEnabled(edit)):
            fail('file_dialog_unavailable', 'The requested file-dialog action is unavailable.')
        if not cancel:
            self.request['effect']['input_changed'] = None
            self.message(edit, self.C.WM_SETTEXT, 0, filename)
            self.request['effect']['input_changed'] = True
            if stamp is not None:
                check_file(filename, stamp)
        if (self.focused_dialog(dialog) != (mode, edit, choose, cancel_button)
                or not self.gui.IsWindowEnabled(button) or not self.gui.IsWindowVisible(button)):
            fail('file_dialog_ref_stale', 'The file dialog controls changed before the answer.')
        if not cancel and self.text(edit) != filename:
            fail('file_dialog_path_unconfirmed', 'The chooser did not accept the requested path.')
        check_lease(self.request)
        if not self.exact(dialog, dialog['tag']) or self.item(hwnd, self.C.IDCANCEL if cancel else self.C.IDOK) != button:
            fail('file_dialog_ref_stale', 'The file dialog changed before the answer.')
        if self.user.GetPropW(hwnd, _PENDING_PROPERTY) and not dismissed:
            fail('file_dialog_answer_pending', 'A previous answer is still pending for this file dialog.')
        if not self.user.SetPropW(hwnd, _PENDING_PROPERTY, dialog['tag']):
            fail('file_dialog_unavailable', 'Could not bind the answer to this dialog instance.')
        try:
            check_lease(self.request)
        except CaptureError:
            if self.exact(dialog, dialog['tag']) and self.user.GetPropW(hwnd, _PENDING_PROPERTY) == dialog['tag']:
                self.user.RemovePropW(hwnd, _PENDING_PROPERTY)
            raise
        self.request['effect']['confirmation_sent'] = None
        self.gui.PostMessage(hwnd, self.C.WM_COMMAND, self.C.IDCANCEL if cancel else self.C.IDOK, button)
        self.request['effect']['confirmation_sent'] = True
        return state(**self.request['effect'])

    def dismiss_missing(self, dialog):
        hwnd = dialog['id']
        modal = [v for v in self.rows() if v['id'] != hwnd and v['modal']]
        if not modal:
            return False
        if len(modal) != 1 or modal[0]['owner'] != hwnd or not self.exact(dialog, dialog['tag']):
            fail('file_dialog_blocked', 'A different modal window is over the file dialog.')
        child = modal[0]
        text = self.read_warning(child)
        if not missing_warning(text):
            fail('file_dialog_blocked', 'Resolve the warning over the file dialog first.')
        button = self.item(child['id'], 0)
        if (not button or not self.gui.IsWindowEnabled(button) or not child['active'] or
                not (child['foreground'] or self.request.get('isolated')) or
                self.text(button).replace('&', '').strip().casefold() not in ('ok', 'ок')):
            fail('file_dialog_blocked', 'The file warning confirmation button could not be identified.')
        check_lease(self.request)
        if not self.owns(child['id'], hwnd) or not self.exact(dialog, dialog['tag']):
            fail('file_dialog_ref_stale', 'The file warning or its parent changed.')
        self.gui.PostMessage(button, self.C.BM_CLICK, 0, 0)
        while self.gui.IsWindow(child['id']):
            check_lease(self.request)
            time.sleep(.025)
        return True


class GtkChooser:
    def __init__(self, request):
        from Xlib import X, Xatom, display
        self.request = request
        self.X, self.Xatom = X, Xatom
        self.display = display.Display()
        self.atom = self.display.intern_atom('_TESTPILOT_NATIVE_FILE_DIALOG_INSTANCE')
        self.pending_atom = self.display.intern_atom('_TESTPILOT_NATIVE_FILE_DIALOG_ANSWER_PENDING')
        self.window_role = self.display.intern_atom('WM_WINDOW_ROLE')

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.display.close()

    def resource(self, xid):
        return self.display.create_resource_object('window', xid)

    def rows(self):
        from _html_desktop import linux
        return linux(self.request['pid'])

    def mode(self, row, owners):
        if not (row['modal'] and row['kind'] == 'dialog' and row['owner'] in owners and not row['popup']):
            return None
        window = self.resource(row['id'])
        role = window.get_full_property(self.window_role, self.Xatom.STRING)
        if role is None or bytes(role.value) != b'GtkFileChooserDialog':
            return None
        klass = window.get_wm_class()
        if not klass or not any('1cv8' in word.casefold() for word in klass):
            return None
        title = row['title'].strip().casefold()
        if title in _GTK_OPEN:
            return 'open'
        if title in _GTK_SAVE:
            return 'save'
        if title in _GTK_FOLDER:
            return 'folder'
        return None

    def discover(self):
        rows = self.rows()
        owners = {v['id'] for v in rows if not v['modal'] and not v['popup']}
        found = [(row, mode) for row in rows if (mode := self.mode(row, owners)) is not None]
        if len(found) != 1:
            return None
        row, mode = found[0]
        dialog = {k: row[k] for k in ('id', 'owner', 'title')} | {'tag': self.request['tag'], 'mode': mode}
        window = self.resource(row['id'])
        check_lease(self.request)
        self.display.grab_server()
        try:
            if (getattr(window.get_wm_transient_for(), 'id', None) != dialog['owner'] or
                    window.get_attributes().map_state != self.X.IsViewable or not self.owns(window)):
                fail('file_dialog_ref_stale', 'The GTK file dialog changed during discovery.')
            window.change_property(self.atom, self.Xatom.STRING, 8, self.marker(dialog))
            owner = self.resource(dialog['owner'])
            if not self.owns(owner):
                fail('file_dialog_ref_stale', 'The GTK dialog owner changed during discovery.')
            owner.change_property(self.atom, self.Xatom.STRING, 8, self.marker(dialog))
            self.display.sync()
            if not self.exact(window, dialog):
                fail('file_dialog_unavailable', 'Could not bind the GTK file dialog instance.')
        finally:
            self.display.ungrab_server()
            self.display.sync()
        return dialog

    @staticmethod
    def marker(dialog):
        return str(dialog['tag']).encode('ascii')

    def owns(self, window, connection=None):
        from Xlib.ext import res
        connection = self.display if connection is None else connection
        ids = connection.res_query_client_ids([dict(client=window.id, mask=res.LocalClientPIDMask)]).ids
        return any(list(item.value) == [self.request['pid']] for item in ids)

    def exact(self, window, dialog, connection=None):
        connection = self.display if connection is None else connection
        prop = window.get_full_property(self.atom, self.Xatom.STRING)
        owner = connection.create_resource_object('window', dialog['owner'])
        owner_prop = owner.get_full_property(self.atom, self.Xatom.STRING)
        return (prop is not None and bytes(prop.value) == self.marker(dialog) and self.owns(window, connection)
                and getattr(window.get_wm_transient_for(), 'id', None) == dialog['owner']
                and owner_prop is not None and bytes(owner_prop.value) == self.marker(dialog)
                and owner.get_attributes().map_state == self.X.IsViewable and self.owns(owner, connection))

    def restore_focus(self, dialog):
        # A forced focus on the chooser in bare Xvfb can revert to PointerRoot
        # when GTK destroys it. Restore only its tagged owner on that private display.
        if not (self.request.get('isolated') and self.request.get('lease')):
            return
        owner = self.resource(dialog['owner'])
        if any(row['modal'] for row in self.rows()):
            return
        root = self.display.screen().root
        self.display.grab_server()
        try:
            check_lease(self.request)
            focus = self.display.get_input_focus().focus
            prop = owner.get_full_property(self.atom, self.Xatom.STRING)
            if (getattr(focus, 'id', focus) in (0, 1, root.id) and prop is not None
                    and bytes(prop.value) == self.marker(dialog) and self.owns(owner)
                    and owner.get_attributes().map_state == self.X.IsViewable):
                owner.set_input_focus(self.X.RevertToParent, self.X.CurrentTime)
                owner.delete_property(self.atom)
        finally:
            self.display.ungrab_server()
            self.display.sync()

    def inspect(self, dialog):
        from Xlib.error import BadWindow
        window = self.resource(dialog['id'])
        try:
            visible = window.get_attributes().map_state == self.X.IsViewable
        except BadWindow:
            try:
                self.restore_focus(dialog)
            except BadWindow:
                pass
            return state(closed=True)
        try:
            if not self.exact(window, dialog):
                return state(stale=True)
            pending = window.get_full_property(self.pending_atom, self.Xatom.STRING) is not None
        except BadWindow:
            return state(stale=True)
        child = next((v for v in self.rows() if v['modal'] and v['id'] != window.id), None)
        return state(visible=visible, answer_pending=pending, blocker=blocker(child) if child else None)

    def answer(self, dialog):
        from _html_desktop import _pick_linux
        if (observation := self.inspect(dialog)).get('blocker'):
            fail('file_dialog_blocked', 'Resolve the window over the GTK file dialog first.')
        if observation.get('stale') or observation['dialog_closed'] or not observation['visible']:
            fail('file_dialog_ref_stale', 'The GTK file dialog is no longer available.')
        if observation.get('answer_pending'):
            fail('file_dialog_answer_pending', 'A previous answer is still pending for this file dialog.')
        rows = self.rows()
        row = next((v for v in rows if v['id'] == dialog['id']), None)
        owners = {v['id'] for v in rows if not v['modal'] and not v['popup']}
        if not row or self.mode(row, owners) != dialog['mode']:
            fail('file_dialog_ref_stale', 'The GTK file dialog changed its mode.')
        cancel = self.request['cancel']
        if not cancel and dialog['mode'] != 'open':
            fail('file_dialog_unavailable', 'This GTK file dialog only supports cancellation.')
        stamp = maybe_stamp(self.request)
        options = dict(self.request, operation='cancel_picker' if cancel else 'pick_file')
        def verify_file():
            if stamp is not None:
                check_file(options['filename'], stamp)

        def bind_confirmation(window):
            if self.request['effect']['confirmation_sent'] is True:
                return
            if window.get_full_property(self.pending_atom, self.Xatom.STRING) is not None:
                fail('file_dialog_answer_pending', 'A previous answer is still pending for this file dialog.')
            window.change_property(self.pending_atom, self.Xatom.STRING, 8, self.marker(dialog))

        return _pick_linux(options, dialog, instance=lambda d, w, current: self.exact(w, current, d),
                           verify_file=verify_file, bind_confirmation=bind_confirmation)
