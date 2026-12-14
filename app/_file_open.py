"""Open a client-side file and verify the resulting 1C window."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
import re
import sys
import time

import guids as G
import tc1c
import _code_execution
import _file_dialogs
import _html_desktop
import _keyboard
import _ui_operations as U


DOCUMENTS = {
    '.txt': ('TextDocumentForm', 'TextDocumentField'),
    '.mxl': ('SpreadsheetDocumentForm', 'SpreadsheetDocumentField'),
    '.xls': ('SpreadsheetDocumentForm', 'SpreadsheetDocumentField'),
    '.xlsx': ('SpreadsheetDocumentForm', 'SpreadsheetDocumentField'),
    '.ods': ('SpreadsheetDocumentForm', 'SpreadsheetDocumentField'),
    '.pdf': ('PDFDocumentForm', 'PDFDocumentField'),
    '.png': ('ImageForm', 'PictureField'),
}
HTML = frozenset({'.htm', '.html'})
EXTERNAL = {'.epf': 4}
FILTER_BUILDS = {
    'win32': frozenset({'8.3.27.1936', '8.5.1.1343'}),
    'linux': frozenset({'8.3.27.1936'}),
}
OPEN_CHORD = ('CTRL', 'O')
ACTIONS = frozenset({'open_file', 'answer_file_dialog'})
RECEIPT_FIELDS = frozenset({
    'filename', 'filename_verified', 'opened', 'verification', 'window_changed', 'reused_window',
    'selected', 'cancelled', 'input_changed', 'confirmation_sent', 'client_ready', 'dialog_closed',
    'queue_state', 'cleanup_error', 'stage', 'action_sent', 'recording_complete', 'recording_error',
})


@dataclass(frozen=True)
class FilePath:
    path: PurePosixPath | PureWindowsPath

    @classmethod
    def parse(cls, value):
        if (not isinstance(value, str) or not value or
                any(ord(ch) < 32 or ord(ch) == 127 or 0xd800 <= ord(ch) <= 0xdfff for ch in value)):
            U.fail('invalid_filename', 'Pass a valid absolute path on the 1C client computer.')
        if re.match(r'^[A-Za-z]:', value) or value.startswith(('\\\\', '//')):
            path = PureWindowsPath(value)
            unc = path.drive[2:].split('\\') if path.drive.startswith('\\\\') else []
            if (not path.is_absolute() or path.drive.startswith(('\\\\?\\', '\\\\.\\')) or
                    any(re.search(r'[<>:"|?*]', part) or part.endswith((' ', '.')) and part != '..'
                        or PureWindowsPath(part).is_reserved() for part in (*unc, *path.parts[1:]))):
                U.fail('invalid_filename', 'Pass an absolute Windows file path with a drive or UNC share.')
        elif value.startswith('/') and not value.startswith('//'):
            path = PurePosixPath(value)
        else:
            U.fail('invalid_filename', 'Pass an absolute filename on the 1C client computer.')
        last = re.split(r'[\\/]', value)[-1] if isinstance(path, PureWindowsPath) else value.rsplit('/', 1)[-1]
        if not path.name or last in ('', '.', '..'):
            U.fail('invalid_filename', 'Pass a file path including its filename.')
        return cls(path)

    @property
    def suffix(self):
        return self.path.suffix.lower()

    @property
    def windows(self):
        return isinstance(self.path, PureWindowsPath)

    def same_path(self, other):
        try:
            candidate = FilePath.parse(other)
        except U.Failure:
            return False
        if self.windows != candidate.windows:
            return False
        if self.windows:
            # Windows directory case sensitivity is configurable. Fold only the drive.
            return (self.path.drive.casefold() == candidate.path.drive.casefold()
                    and self.path.parts[1:] == candidate.path.parts[1:])
        return self.path.parts == candidate.path.parts

    def from_window(self, url):
        """The platform returns unpacked filenames, including literal % and #."""
        if not isinstance(url, str) or not url.lower().startswith('file://'):
            return False
        decoded = url[7:]
        if self.windows:
            if re.match(r'^/[A-Za-z]:/', decoded):
                decoded = decoded[1:]
            elif self.path.drive.startswith('\\\\') and not decoded.startswith('/'):
                decoded = '\\\\' + decoded
        return self.same_path(decoded)


def prepare(action, args):
    allowed = {'filename', 'timeout'} if action == 'open_file' else {'filename', 'timeout', 'ref', 'cancel'}
    if set(args) - allowed:
        U.fail('invalid_arguments', 'Use only the parameters of the selected file action.')
    timeout = U.time_value(args.get('timeout'), 30)
    filename = args.get('filename')
    path = FilePath.parse(filename) if filename is not None or action == 'open_file' else None
    if action == 'answer_file_dialog':
        from _native_file_dialog import valid_ref
        ref, cancel = args.get('ref'), args.get('cancel', False)
        if not valid_ref(ref):
            U.fail('invalid_file_dialog_ref', 'Use the file dialog ref from get_active_window.')
        if type(cancel) is not bool or cancel == (path is not None):
            U.fail('invalid_arguments', 'Pass filename to select a file or cancel=true to cancel the dialog.')
    elif path.suffix not in DOCUMENTS and path.suffix not in HTML and path.suffix not in EXTERNAL:
        U.fail('unsupported_file_type', 'The file type is not supported by open_file.',
               supported_extensions=sorted(DOCUMENTS.keys() | HTML | EXTERNAL.keys()))
    return timeout, path


def invalidate(scope):
    R, c = scope.S, scope.c
    R._state['window_key'] = None
    vars(c).pop('_mcp_window_state', None)
    R._value_selection.invalidate(c)
    if hasattr(c, '_clear_html_points'):
        c._clear_html_points()


@contextmanager
def desktop(scope):
    with _html_desktop.operation(scope.c, scope.deadline, guard=scope.guard):
        with _html_desktop.Lease(scope.c, scope.deadline) as lease:
            scope.desktop_lease = lease
            try:
                yield lease
            finally:
                scope.desktop_lease = None


@contextmanager
def recording(scope, out):
    R, c = scope.S, scope.c
    state = R._state.data()
    if not state.get('rec_active') or c._track is None:
        yield
        return
    native = state.get('rec_mode') == 'native'
    if native and scope.step_action == 'answer_file_dialog':
        U.fail('recording_pause_required', 'Pause native recording before opening the system file dialog.',
               suggested_action='get_active_window')
    if native:
        response = R._scenario_recording.pause_resume(R, c, 'pause')
        if not response.get('ok'):
            U.fail('recording_pause_required', 'Native recording could not be paused.')
    track = c._track
    c._track = None
    try:
        yield
    finally:
        if (out.get('action_sent', False) is not False or out.get('input_changed', False) is not False
                or out.get('cleanup_error')):
            loss_key = 'rec_native_errors' if native else 'rec_known_losses'
            losses = state.setdefault(loss_key, [])
            if scope.step_action not in losses:
                losses.append(scope.step_action)
            out['recording_complete'] = False
        if native:
            try:
                scope.guard()
                response = R._scenario_recording.pause_resume(R, c, 'resume')
                if not response.get('ok'):
                    out['recording_error'] = response.get('error', 'Native recording could not be resumed.')
            except Exception as exc:
                out['recording_error'] = str(exc)
        elif scope.witness.client is c and getattr(c, 's', None) is scope.witness.socket:
            c._track = track


def working_window(scope):
    R, c = scope.S, scope.c
    with scope.probe():
        window = R._navigation_window(c, startup_strict=True)
    if window.get('code') == 'active_window_read_failed':
        U.fail(window['code'], window['error'], platform_error=window.get('platform_error'))
    roots = scope.roots()
    active = scope.active(required=False, raw=True)
    if not active or active['key'] != window.get('key') or _code_execution.protected(c, active['key']):
        U.fail('active_window_unavailable', 'Confirm the active work window before opening a file.')
    root = roots.get(active['key'])
    if root is None and active['class'] == 'HomePage':
        main = roots.get('MainFrame' + active['key'][len('HomePage'):])
        consistent = main is not None and main.get('handle') == active.get('handle')
    else:
        consistent = U.same(active, root)
    if not consistent:
        U.fail('window_state_unavailable', 'The active window changed while reading the application windows.')
    forms = scope.forms_of(active)
    if any(form.get('form_name') in ('MessageBox', 'ErrorWindow') for form in forms):
        U.fail('unexpected_dialog', 'Answer the active 1C dialog before opening a file.')
    pending = R._check_pending_text_input(c)
    if pending:
        U.fail(pending['code'], pending['error'], **{k: v for k, v in pending.items() if k not in ('ok', 'code', 'error')})
    scope.start_window = active
    return roots, active, forms


def _dialog(scope, window, form):
    # Read only this active form. HTML previews can leave other roots unreadable.
    return scope.S._ui_dialogs.read(scope, ({window['key']: window}, window, {window['key']: form}))


def _quoted_path(path, question):
    for candidate in re.findall(r'"([^"\r\n]+)"', question or ''):
        if path.suffix in HTML and not path.windows:
            if candidate == path.path.as_uri()[7:]:
                return True
            continue
        if path.windows and re.match(r'^\\[A-Za-z]:\\', candidate):
            candidate = candidate[1:]
        if path.same_path(candidate):
            return True
    return False


def _file_question(path, dialog):
    question = dialog['_question'] or ''
    text = ' '.join(question.casefold().split())
    if path.suffix in HTML:
        phrases = ('полеhtmlдокумента пытается открыть локальный файл',
                   'htmldocumentfield is attempting to open a local file')
    elif path.suffix in EXTERNAL:
        phrases = ('предупреждение безопасности открывается ', 'security warning attempting to open ')
    else:
        return False
    buttons = {(b['name'], (b.get('title') or '').replace('&', '').strip().casefold())
               for b in dialog['_buttons'] if b['visible'] is True and b['enabled'] is True}
    offered = {(('Button0', 'yes'), ('Button1', 'no')), (('Button0', 'да'), ('Button1', 'нет'))}
    return any(phrase in text for phrase in phrases) and any(set(pair) <= buttons for pair in offered) and _quoted_path(path, question)


def classify(scope, roots, before, forms, path, out):
    window = scope.active(required=False, raw=True)
    if window is None:
        return False
    current = scope.form_of(window, classify=True)
    moved = not U.same(window, before)
    out.update(window=window, window_changed=moved)
    if not current or not current.get('key'):
        return False
    name = current.get('form_name')
    old_window = roots.get(window['key'])
    new_instance = (old_window is None or not U.same(window, old_window) or
                    not moved and not any(U.same(current, form) for form in forms))
    if name == 'ErrorWindow':
        dialog = _dialog(scope, window, current)
        out.update(opened=False, code='file_open_failed', error='1C opened an error instead of the requested file.',
                   dialog=scope.S._ui_dialogs.public(dialog))
        return True
    if name == 'MessageBox':
        dialog = _dialog(scope, window, current)
        related = new_instance and _file_question(path, dialog)
        out.update(opened=False, dialog=scope.S._ui_dialogs.public(dialog),
                   code='confirmation_required' if related else 'unexpected_dialog',
                   error='1C is waiting for an explicit answer to the new question.')
        if related:
            out['suggested_action'] = 'find_objects' if path.suffix in HTML else 'answer_dialog'
        return True
    if path.suffix in EXTERNAL:
        prefixes = ('внешняяобработка.', 'externaldataprocessor.', 'externaldataprocessing.')
        url = window.get('url')
        if (name and name.casefold().startswith(prefixes) and new_instance and
                (not url or path.from_window(url))):
            out.update(ok=True, opened=True, verification='external_form', filename_verified=bool(url))
            return True
    elif path.suffix in DOCUMENTS:
        form_name, field = DOCUMENTS[path.suffix]
        if name == form_name and path.from_window(window.get('url')):
            if any(row.get('type') == field for row in scope.structure(current['key'])):
                out.update(ok=True, opened=True, verification='path_and_type', filename_verified=True,
                           reused_window=U.same(window, old_window))
                return True
    return False


def observe_open(scope, roots, before, forms, path, out):
    out.update(stage='verify', opened=None)
    # Allow windows opened by UI callbacks to appear. Leave budget for queue cleanup.
    remaining = scope.deadline - time.monotonic()
    budget = remaining - min(remaining / 4, 1) if path.suffix in EXTERNAL else remaining
    with scope.budget(budget):
        while time.monotonic() < scope.deadline:
            try:
                if classify(scope, roots, before, forms, path, out):
                    return
            except tc1c.OperationError as exc:
                if exc.status != 15:
                    raise
            if scope.deadline - time.monotonic() < .08:
                break
            scope.sleep(.05)
    out.update(code='file_open_unconfirmed', error='The file opening could not be verified in 1C.')


def execute_document(scope, path, out, roots, before, forms):
    candidates = [obj for obj in roots.values()
                  if obj['class'] == 'MainFrame' and not _code_execution.protected(scope.c, obj['key'])]
    if len(candidates) != 1:
        U.fail('main_window_unavailable', 'One live main window is required to open this document.')
    command = tc1c.mk_command(path.path.as_uri())
    main = candidates[0]
    out['stage'] = 'open'

    def sent(*_):
        out['action_sent'] = None
        out['opened'] = None
        invalidate(scope)

    with scope.observe_sends(sent):
        for kind in ('action', 'commit'):
            try:
                reply = scope.c.send_cmd(G.EXECUTE_COMMAND, main['key'], kind=kind, middle=command)
            except tc1c.OperationError:
                out['action_sent'] = True
                if kind == 'action':
                    out['opened'] = False
                raise
            if not reply['ok']:
                U.fail('file_open_failed', '1C refused the file command.')
    out['action_sent'] = True
    observe_open(scope, roots, before, forms, path, out)


def executable_version(scope, pid):
    import psutil
    c, R = scope.c, scope.S
    try:
        exe = psutil.Process(pid).exe()
    except psutil.Error:
        exe = ''
    version = R._exe_version(exe)
    declared = c.platform_version if getattr(c, '_scenario_version_source', '') != 'default_hint' else None
    if (not path_is_thin(exe) or version not in FILTER_BUILDS.get(sys.platform, ()) or
            declared and declared != version):
        U.fail('file_open_filter_unavailable', 'The external-file filter has not been verified for this client build.')
    return version


def path_is_thin(exe):
    return exe.replace('\\', '/').rsplit('/', 1)[-1].lower() in ('1cv8c', '1cv8c.exe')


def execute_external(scope, path, out, roots, before, forms):
    R, c = scope.S, scope.c
    pid, _ = _keyboard._local_process(c, scope.deadline)
    executable_version(scope, pid)
    if not path.path.is_absolute() or path.windows != (sys.platform == 'win32'):
        U.fail('invalid_filename', 'Pass an absolute path for the local 1C client OS.')
    if any(not R._guid_available(c, g) for g in (G.SET_FILE_DIALOG_RESULT, G.CLEAR_FILE_DIALOG_RESULT)):
        U.fail('unsupported_platform_version', 'Opening an external file needs 1C platform 8.3.25 or newer.', available_since='8.3.25')
    queue = _file_dialogs.queue_state(c)
    if _file_dialogs.reserved(c) or queue == 'pending':
        U.fail('file_dialog_answer_pending', 'Finish or clear the existing file dialog answers first.',
               suggested_action='clear_file_dialog_result')
    if queue != 'clean':
        U.fail('file_dialog_queue_unknown', 'Clear the existing file dialog queue before opening an external file.',
               suggested_action='clear_file_dialog_result')

    form_signature = {(f['key'], f.get('handle'), f.get('form_name')) for f in forms}

    def verify_window():
        current = scope.active(raw=True)
        if not U.same(before, current) or U.signature(roots) != U.signature(scope.roots()):
            U.fail('window_changed', 'The original 1C window changed during file opening.')
        now = {(f['key'], f.get('handle'), f.get('form_name')) for f in scope.forms_of(current)}
        if now != form_signature:
            U.fail('window_changed', 'The original 1C window changed during file opening.')
        pending = R._check_pending_text_input(c)
        if pending:
            U.fail(pending['code'], pending['error'])

    _keyboard.send_shortcut(R, c, before['key'], list(OPEN_CHORD), check_only=True)
    out['stage'] = 'prepare_dialog'
    token = object()

    def prepared(*_):
        c._temporary_open_file_answer = token

    try:
        with _file_dialogs.explicit(reserve=True), scope.observe_sends(prepared):
            verify_window()
            middle = tc1c.mk_set_file_dialog_result(True, str(path.path), EXTERNAL[path.suffix])
            try:
                reply = c.send_cmd(G.SET_FILE_DIALOG_RESULT, None, kind='commit', middle=middle, pad=4)
            except tc1c.OperationError as exc:
                if exc.correlated and vars(c).get('_temporary_open_file_answer') is token:
                    _file_dialogs.restore(c, ('clean', False))
                    c._temporary_open_file_answer = None
                raise
            if not reply['ok']:
                U.fail('file_dialog_prepare_failed', 'The client did not prepare a file dialog answer.')
        verify_window()
        out['stage'] = 'open'
        scope.open_file_shortcut = (before['key'], token)
        try:
            _keyboard.send_shortcut(R, c, before['key'], list(OPEN_CHORD), before_send=verify_window)
            out['action_sent'] = True
        finally:
            scope.open_file_shortcut = None
            if scope.os_sent is not False:
                out['action_sent'] = scope.os_sent
                out['opened'] = None
                invalidate(scope)
        observe_open(scope, roots, before, forms, path, out)
    finally:
        if vars(c).get('_temporary_open_file_answer') is token:
            try:
                with scope.clear_owned_file_answer(token), _file_dialogs.explicit():
                    reply = c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
                if not reply['ok']:
                    U.fail('file_dialog_cleanup_failed', '1C did not clear the temporary file answer.')
            except Exception as exc:
                out.update(ok=False, code='file_dialog_cleanup_failed',
                           error='The temporary file dialog answer could not be cleared.',
                           cleanup_error=str(exc), suggested_action='clear_file_dialog_result')
            out['queue_state'] = _file_dialogs.queue_state(c)


def run(scope, action, args, path):
    if action == 'answer_file_dialog':
        from _native_file_dialog import answer
        return answer(scope, args, path)
    out = dict(ok=False, opened=False, filename=args['filename'], filename_verified=False,
               action_sent=False, stage='check_target')
    try:
        roots, before, forms = working_window(scope)
        with recording(scope, out):
            if path.suffix in EXTERNAL:
                with desktop(scope):
                    execute_external(scope, path, out, roots, before, forms)
            else:
                execute_document(scope, path, out, roots, before, forms)
    except Exception as exc:
        if 'cleanup_error' not in out:
            out.update(U.result_error(exc))
        else:
            out['opening_error'] = U.result_error(exc)
    return out
