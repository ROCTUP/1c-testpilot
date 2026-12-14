"""Native Save As and verification in the connected client's filesystem."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
import base64
import hashlib
import math
import sys
import tempfile
import threading
import time
import uuid

import _export_files as F
import _field_batches as B
import _selection_proof as P
import _list_ui as UI
import _code_execution as service
import _screenshots
import _html_response
import _mxl_reader as M
import tc1c


FORMATS = {'mxl': 0, 'html': 1, 'pdf': 2, 'xls': 6, 'xlsx': 7, 'ods': 8, 'docx': 9}
INDICES = {v: k for k, v in FORMATS.items()}
KINDS = frozenset(('HTMLDocumentField', 'FormattedDocumentField', 'SpreadsheetDocumentField', 'TextDocumentField'))
CAPABILITY = 'spreadsheet_export_files'
PRESENTATION_CAPABILITY = 'spreadsheet_mxl_presentations'
DIGEST_CAPABILITY = 'spreadsheet_mxl_sha256'
_locks = {}
_lock = threading.Lock()
SAVE_PROOF = ContextVar('testpilot_verified_save_proof', default=None)


def timeout_error(value):
    if type(value) not in (float, int) or not math.isfinite(value) or not 0 < value <= 3600:
        return dict(ok=False, code='invalid_timeout', error='timeout must be greater than zero and at most 3600 seconds.')


def historical(action, options):
    return action in ('read_document', 'find_text') and options.get('export_id') is not None


def composed(action, options):
    return (action == 'write_content_to_file' and options.get('filename') is not None
            and options.get('verify_file') != 'off'
            or action in ('read_document', 'find_text') and options.get('read_mode') == 'export'
            or action=='read_document' and options.get('presentation')=='table'
            or action == 'output_list')


def arguments_error(action, args, *, deferred_target=False):
    args = {k: v for k, v in args.items() if v is not None}
    if action == 'write_content_to_file':
        if type(args.get('publish_artifact',False)) is not bool:
            return dict(ok=False,code='invalid_arguments',error='publish_artifact must be a boolean.')
        if args.get('publish_artifact'):
            if args.get('verify_file')!='required' or not F.absolute(args.get('filename')):
                return dict(ok=False,code='invalid_export_arguments',error='publish_artifact requires verify_file=required and an absolute filename.',save_accepted=False)
            import _artifacts
            if _artifacts.current() is None:
                return dict(ok=False,code='artifact_http_unavailable',error='Artifact publishing requires an enabled HTTP MCP server.',save_accepted=False)
        if args.get('verify_file', 'auto') not in ('auto', 'required', 'off'):
            return dict(ok=False, code='invalid_verification', error='verify_file must be auto, required or off.')
        return timeout_error(args.get('timeout', 120))
    if action not in ('read_document', 'find_text'):
        return None
    if action=='read_document' and args.get('presentation')=='table':
        import _reference_state as R
        try:R.validate(action,args,'id' if 'ref' in args else 'off',deferred_target=deferred_target)
        except R.C.Failure as exc:return exc.result()
        return None
    mode = args.get('read_mode', 'native')
    if mode not in ('native', 'export'):
        return dict(ok=False, code='invalid_read_mode', error='read_mode must be native or export.')
    eid, filename, timeout = (args.get(k) for k in ('export_id', 'filename', 'timeout'))
    if mode == 'native':
        if any(x is not None for x in (eid, filename, timeout)):
            return dict(ok=False, code='invalid_export_arguments', error='filename, export_id and timeout require read_mode=export.')
    elif timeout is not None and timeout_error(timeout):
        return timeout_error(timeout)
    elif eid is not None:
        if not isinstance(eid, str) or not eid or filename is not None or any(args.get(k) is not None for k in ('ref', 'key', 'handle')):
            return dict(ok=False, code='invalid_export_arguments', error='Continue with export_id and omit filename and field address.')
    elif not F.absolute(filename) or F.extension(filename) != 'mxl':
        return dict(ok=False, code='invalid_export_arguments', error='Initial export reading requires an absolute client filename ending in .mxl.')
    if eid is None and not deferred_target and not (args.get('ref') is not None or args.get('key') is not None and args.get('handle') is not None):
        return dict(ok=False, code='invalid_document_target', error='Address the spreadsheet-document field.')


def options(kind, filename, file_format, filter_index, save_as):
    if kind not in KINDS:
        raise F.Unavailable('unsupported_element_type', 'Saving is not supported for this element.',
                            applicable=False if kind else None, kind=kind)
    if filename is not None and (not isinstance(filename, str) or not filename or '\0' in filename):
        raise F.Unavailable('invalid_filename', 'filename must not be empty or contain NUL.')
    if filename and save_as is False:
        raise F.Unavailable('invalid_filename', 'filename requires Save As; omit save_as or set it to true.')
    if (file_format is not None or filter_index is not None) and not filename:
        raise F.Unavailable('invalid_filename', 'filename is required when choosing a file format.')
    if file_format is not None:
        if filter_index is not None:
            raise F.Unavailable('invalid_format', 'Choose file_format or filter_index, not both.')
        if kind != 'SpreadsheetDocumentField' or not isinstance(file_format, str) or file_format.lower() not in FORMATS:
            raise F.Unavailable('invalid_format', 'Spreadsheet file_format: ' + ', '.join(FORMATS))
        filter_index = FORMATS[file_format.lower()]
    if filter_index is not None and (type(filter_index) is not int or not 0 <= filter_index <= 126):
        raise F.Unavailable('invalid_format', 'filter_index must be an integer from 0 to 126.')
    ext = F.extension(filename) if filename else None
    if kind == 'SpreadsheetDocumentField' and filename:
        index = FORMATS.get(ext, 0) if filter_index is None else filter_index
        if ext in FORMATS and FORMATS[ext] != index:
            raise F.Unavailable('invalid_format', 'The filename extension does not match the selected format.')
        expected = INDICES.get(index)
    else:
        index = filter_index if filter_index is not None else 0
        expected = None
    out = dict(filename=filename, save_as=bool(filename) if save_as is None else save_as)
    if filename:
        out['filter_index'] = index
        if expected is not None:
            out['file_format'] = expected
    return out, expected


def receipt(key, **options):
    return dict(ok=False, target=key, save_accepted=False, file_verified=None, format_verified=None, **options)


def remember_queue(pool, client):
    """Retain ambiguous answers across destruction of an attached pool entry."""
    if client is None:
        return
    endpoint = (getattr(client, 'host', None), getattr(client, 'port', None))
    if None in endpoint:
        return
    with pool.lock:
        pending = vars(pool).setdefault('_pending_file_dialogs', set())
        reserved = vars(pool).setdefault('_reserved_file_dialogs', set())
        temporary = vars(pool).setdefault('_temporary_open_file_answers', set())
        if vars(client).get('_temporary_open_file_answer'):
            temporary.add(endpoint)
        elif getattr(client, '_file_dialog_queue', None) == 'clean':
            temporary.discard(endpoint)
        if vars(client).get('_explicit_file_queue_reserved') is True:
            reserved.add(endpoint)
        elif getattr(client, '_file_dialog_queue', None) == 'clean':
            reserved.discard(endpoint)
        if getattr(client, '_file_dialog_queue', None) == 'pending':
            pending.add(endpoint)
        elif getattr(client, '_file_dialog_queue', None) == 'clean':
            pending.discard(endpoint)


def connect_queue(pool, client, old, fresh=False):
    remember_queue(pool, old)
    endpoint = (client.host, client.port)
    with pool.lock:
        pending = vars(pool).setdefault('_pending_file_dialogs', set())
        reserved = vars(pool).setdefault('_reserved_file_dialogs', set())
        temporary = vars(pool).setdefault('_temporary_open_file_answers', set())
        if fresh:
            pending.discard(endpoint)
            reserved.discard(endpoint)
            temporary.discard(endpoint)
            client._file_dialog_queue = 'clean'
        elif endpoint in pending or endpoint in reserved:
            client._file_dialog_queue = 'pending'
        else:
            client._file_dialog_queue = 'unknown'
        client._explicit_file_queue_reserved = endpoint in reserved
        client._temporary_open_file_answer = object() if endpoint in temporary else None


def safe_ui(S, c, key, handle):
    """No implicit editor finalization, tab activation or helper focus switch."""
    UI.check(c)
    window = S._cell_window(c)
    obj = B.live(S, c, dict(key=key, handle=handle))
    owner = B.owner(S, key)
    if not owner or S._collection_parent(owner) != window or obj.get('type') != 'SpreadsheetDocumentField':
        raise F.Unavailable('inactive_window', 'Activate the spreadsheet-document form first.')
    if S._cell_flag(c, S.G.CURRENT_VISIBLE, key, handle) is not True:
        raise F.Unavailable('target_hidden', 'The spreadsheet-document field is not visibly available.')
    B.ensure_pending(S, c, None)
    B.ensure_area_pending(S, c, owner)
    form = S._ref_live_object(c, owner)
    if not form or not form.get('handle'):
        raise F.Unavailable('form_unavailable', 'The owning form could not be identified.')
    P.ensure_clean_form(S, c, form, spreadsheet=True)
    if (not S._guid_available(c, S.G.CURRENT_MODE_IS_EDIT_FIELD)
            or S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT_FIELD, key, handle) is not False):
        raise F.Unavailable('input_pending', 'Finish or cancel the existing spreadsheet cell editor first.')
    return window, obj


def native_save(S, c, key, handle, out, *, legacy=False, closed=None):
    """Keep the native dialog lifecycle; distinguish definite refusal from ambiguous ACK."""
    filename = out['filename']
    if filename and vars(c).get('_explicit_file_queue_reserved') is True:
        from _file_dialogs import reserved_error
        out.update(reserved_error(c))
        return
    # Only the native save/queue phase is absent from the platform's UILOG.
    # Resume recording before file verification, snapshots or HTTP delivery.
    from _scenario_recording import record_exact
    def run():
        _native_save(S,c,key,handle,out,legacy=legacy,closed=closed)
        return out
    record_exact(S,c,'write_content_to_file',run)


def _native_save(S, c, key, handle, out, *, legacy=False, closed=None):
    filename=out['filename']
    G = S.G
    can_clear = S._guid_available(c, G.CLEAR_FILE_DIALOG_RESULT)
    phase = 'prepare'
    cleanup = False
    queue_before = getattr(c,'_file_dialog_queue','unknown')
    try:
        M.check(None, closed)
        if filename and can_clear:
            cleared = c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
            if not cleared.get('ok'):
                out.update(code='file_dialog_reset_failed', error='Previous file-dialog answers could not be cleared; save was not sent.')
                return
            c._file_dialog_queue = 'clean'
        elif filename:
            out.update(dialog_answer_cleared=False,
                       message='This platform cannot clear pending file-dialog answers; prepare only the next dialog.')
        if filename:
            M.check(None, closed)
            cleanup = can_clear
            queue_before = getattr(c,'_file_dialog_queue','unknown')
            phase = 'prepare_dialog'
            pre = c.send_cmd(G.SET_FILE_DIALOG_RESULT, None, kind='commit',
                             middle=tc1c.mk_set_file_dialog_result(True, filename, out['filter_index']), pad=4)
            if not pre.get('ok'):
                out.update(code='file_dialog_prepare_failed', error='the file dialog answer was not accepted; save was not sent')
                return
            c._file_dialog_queue = 'pending'
        phase = 'action'
        out['save_accepted'] = None
        accepted = True
        for call_kind in ('action', 'commit'):
            phase = call_kind
            M.check(None, closed)
            r = c.send_cmd(G.WRITE_CONTENT_TO_FILE, key, kind=call_kind,
                           middle=b'\xe2' if out['save_as'] else S.RS, handle=handle)
            if not r.get('ok'):
                out.update(code='save_not_confirmed', error='The native save request was not confirmed.')
                accepted = False
                if not legacy:
                    return
        out.update(ok=accepted, save_accepted=True if accepted else None)
    except M.Cancelled as exc:
        out.update(ok=False, save_accepted=False, code='export_delivery_changed', error=str(exc))
    except tc1c.CommandNotSentTimeout as exc:
        if phase == 'prepare_dialog':
            c._file_dialog_queue = queue_before
        if phase != 'commit':
            out['save_accepted'] = False
        out.update(code='export_timeout', error=str(exc))
    except tc1c.OperationError as exc:
        if phase != 'commit':
            out['save_accepted'] = False
        out.update(exc.result())
    except Exception as exc:
        if legacy:
            raise
        out.update(code='save_not_confirmed', error=str(exc))
    finally:
        if cleanup:
            try:
                if not legacy and not UI.safe(c):
                    raise ValueError('No safe opportunity remains to clear the file-dialog answer.')
                cleaned = c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
            except Exception as exc:
                cleaned = dict(ok=False, error=str(exc))
            out['dialog_answer_cleared'] = bool(cleaned.get('ok'))
            if cleaned.get('ok'):
                c._file_dialog_queue = 'clean'
            else:
                out['cleanup_error'] = cleaned.get('error') or 'The file-dialog answer could not be cleared.'


@contextmanager
def location_lock(location, deadline, closed=None):
    key = tuple(location)
    with _lock:
        entry = _locks.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    acquired = False
    try:
        while not acquired:
            M.check(deadline, closed)
            seconds = max(0, deadline-time.monotonic())
            acquired = entry[0].acquire(timeout=min(seconds, .1) if closed is not None else seconds)
        yield
    finally:
        if acquired:
            entry[0].release()
        with _lock:
            entry[1] -= 1
            if not entry[1]:
                _locks.pop(key, None)


class Local:
    def __init__(self, S, c, filename, deadline, budget, closed=None):
        try:
            pid, created = _screenshots.resolve_process(c)
        except _screenshots.CaptureError as exc:
            raise F.Unavailable('client_filesystem_unavailable', str(exc)) from exc
        self.request = dict(filename=filename, pid=pid, created=created, budget=budget)
        self.deadline = deadline
        self.closed = closed
        result = self.run('resolve')
        if not result.get('ok'):
            raise F.Unavailable(result['code'], result['error'])
        self.location = result['location']

    def run(self, op, **kwargs):
        M.check(self.deadline, self.closed)
        result = F.worker(dict(self.request, op=op, **kwargs), self.deadline, self.closed)
        return result

    def prepare(self):
        result = self.run('prepare')
        if not result.get('ok'):
            raise F.Unavailable(result['code'], result['error'])
        if result['location'] != self.location:
            raise F.Unavailable('client_filesystem_unavailable', 'The client file location changed.')
        self.baseline = result['baseline']

    def verify(self, copy, expected):
        return self.run('verify', copy=str(copy), format=expected, location=self.location, baseline=self.baseline, proof_digest=True,
                        **({'max_capture_bytes':self.capture_limit} if getattr(self,'capture_limit',None) is not None else {}))

    def release(self):
        pass


class Remote:
    def __init__(self, S, c, filename, deadline, budget, closed=None, *, discover=True, origin=None):
        self.S, self.c, self.deadline = S, c, deadline
        self.closed = closed
        M.check(deadline, closed)
        if S._state.get('rec_active'):
            raise F.Unavailable('recording_active', 'Helper file verification is unavailable during XML recording.')
        if vars(c).get('_service_pending'):
            raise F.Unavailable('execution_pending', 'The helper has an unresolved request.')
        self.origin = _html_response.transport_stamp(c) if origin is None else origin
        if not _html_response.transport_live(c, self.origin):
            raise F.Unavailable('export_verification_unavailable', 'The export connection changed.')
        self.window = S._cell_window(c)
        self.windows = P.open_windows(S,c)
        self.instance = vars(c).get('_testpilot_service')
        if self.instance is None and discover:
            M.check(deadline, closed)
            if not _html_response.transport_live(c,self.origin):
                raise F.Unavailable('export_verification_unavailable', 'The export connection changed.')
            self.instance, _ = service.discover(S, c)
        if not self.instance or CAPABILITY not in self.instance.get('capabilities', ()) or not self.instance.get('html_instance'):
            raise F.Unavailable('client_filesystem_unavailable', 'The connected helper does not support spreadsheet-file verification.')
        self.lease = uuid.uuid4().hex
        # Two retained Base64 values, the next capture, decoding and JSON
        # copies must fit the existing memory budget even with UTF-16 strings.
        self.options = dict(filename=filename, lease=self.lease, helper_instance=self.instance['html_instance'],
                            max_bytes=budget//16)
        # The client file API cannot prove symlink aliases. Serialize helper
        # exports to this host, instead of treating different spellings as
        # independently writable filesystem destinations.
        try:
            peer = c.s.getpeername()[0]
        except (AttributeError, OSError):
            peer = c.host
        self.location = ('remote', peer)
        self.started = False
        self.budget = budget
        self.revision = None
        self.size = None
        self.digest = None

    def work_window(self, operation):
        S,c=self.S,self.c
        active=S._window(c)
        key=active.get('key') if active.get('ok') and not active.get('native') else None
        if key is None or operation in ('prepare', 'resolve_prepare', 'resolve_capture') and key!=self.window:
            raise F.Unavailable('export_verification_unavailable', 'The work window is unavailable for helper verification.')
        roots=P.open_windows(S,c)
        if (set(roots)-set(self.windows) or not UI.same(roots.get(key),self.windows.get(key))):
            raise F.Unavailable('export_verification_unavailable', 'A different window opened during export verification.')
        forms=[o for o in B.strict_children(S,c,key) if o.get('class')=='ManagedForm']
        if len(forms)>1 or (not forms and active.get('class') not in ('MainFrame','HomePage')):
            raise F.Unavailable('export_verification_unavailable', 'The active form editor could not be established.')
        form=forms[0] if forms else None
        if form and form.get('form_name') in ('MessageBox','Question','UniversalListOutput'):
            raise F.Unavailable('export_verification_unavailable', 'Close the active dialog before helper verification.')
        B.ensure_pending(S,c,None)
        B.ensure_area_pending(S,c,form['key'] if form else None)
        if form:
            P.ensure_clean_form(S,c,form,spreadsheet=True)
        return key

    def call(self, operation, **options):
        closed = self.closed if operation != 'release' else None
        M.check(self.deadline, closed)
        UI.check(self.c)
        if (not _html_response.transport_live(self.c, self.origin)
                or vars(self.c).get('_testpilot_service') is not self.instance):
            raise F.Unavailable('export_verification_unavailable', 'The helper connection changed.')
        if vars(self.c).get('_service_pending'):
            raise F.Unavailable('execution_pending', 'The helper has an unresolved request.')
        window = self.work_window(operation)
        M.check(self.deadline, closed)
        if (not _html_response.transport_live(self.c,self.origin)
                or vars(self.c).get('_testpilot_service') is not self.instance):
            raise F.Unavailable('export_verification_unavailable', 'The helper connection changed.')
        if vars(self.c).get('_service_pending'):
            raise F.Unavailable('execution_pending', 'The helper has an unresolved request.')
        remaining = self.deadline-time.monotonic()
        if remaining <= 0:
            raise TimeoutError('The export verification deadline expired.')
        response = service.execute(self.S, self.c, mode='export_file', context='client',
                                   check_permissions=False, timeout=min(3600., remaining), cancel_event=closed,
                                   options=dict(self.options, operation=operation, ttl=max(1, math.ceil(remaining)), **options))
        M.check(None, closed)
        self.S._cell_window(self.c, window)
        result = response.get('result')
        if not response.get('ok') or not isinstance(result, dict) or not result.get('ok'):
            failure = result if isinstance(result, dict) else response
            raise F.Unavailable(failure.get('code', 'export_verification_unavailable'),
                                failure.get('error', 'The client file verification request failed.'))
        if result.get('lease') != self.lease:
            raise F.Unavailable('export_verification_unavailable', 'The export lease changed.')
        return result

    def prepare(self):
        self.started = True
        self.baseline = self.call('prepare')

    def chunk(self, offset, length, size, revision):
        chunk = self.call('chunk', offset=offset, length=length, revision=revision)
        if any(type(chunk.get(k)) is not int or chunk[k] != v for k,v in (
                ('offset',offset),('size',size),('revision',revision))):
            raise ValueError('Inconsistent export chunk.')
        data = base64.b64decode(chunk['data'], validate=True)
        if len(data) != length:
            raise ValueError('Incorrect export chunk length.')
        return data

    def verify(self, copy, expected):
        last_proof = {}
        try:
            return self._verify(copy,expected,last_proof)
        except M.Cancelled as exc:
            return dict(last_proof,ok=False,code='export_delivery_changed',error=str(exc))
        except TimeoutError as exc:
            return dict(last_proof,ok=False,code='export_timeout',error=str(exc))
        except F.Unavailable as exc:
            return dict(last_proof,**exc.result())
        except Exception as exc:
            if not last_proof:
                raise
            return dict(last_proof,ok=False,code='export_verification_unavailable',error=str(exc))

    def _verify(self, copy, expected, last_proof):
        previous = None
        last_failure = None
        last_revision = None
        inaccessible = False
        observations = 0
        while time.monotonic() < self.deadline:
            M.check(None, getattr(self, 'closed', None))
            if self.deadline-time.monotonic() < .15:
                break
            try:
                current = self.call('probe')
                inaccessible = False
                observations += 1
            except F.Unavailable as exc:
                if exc.code != 'export_file_read_pending':
                    raise
                inaccessible = True
                previous = None
                time.sleep(.05)
                continue
            signature = (current.get('exists'), current.get('size'), current.get('mtime'))
            if signature != previous:
                last_failure = None
                last_revision = None
            if signature[0] and signature == previous:
                try:
                    capture = self.call('capture')
                except F.Unavailable as exc:
                    if exc.code != 'export_file_read_pending':
                        raise
                    inaccessible = True
                    previous = None
                    time.sleep(.05)
                    continue
                if capture.get('updated'):
                    size = capture.get('size')
                    revision = capture.get('revision')
                    if type(size) is not int or not 0 <= size <= self.options['max_bytes']:
                        raise F.Unavailable('export_verification_unavailable', 'The helper file size is outside the allowed bound.')
                    if type(revision) is not int or revision < 1:
                        raise F.Unavailable('export_verification_unavailable', 'The helper returned an invalid file revision.')
                    if revision == last_revision:
                        time.sleep(.05)
                        continue
                    last_revision = revision
                    result = dict(ok=False, file_verified=True, format_verified=None, file_size=size,
                                  file_status='replaced' if self.baseline.get('exists') else 'created')
                    last_proof.clear()
                    last_proof.update(result)
                    try:
                        digest = hashlib.sha256()
                        with open(copy, 'wb') as stream:
                            offset = 0
                            while offset < size:
                                length = min(120*1024, size-offset)
                                data = self.chunk(offset,length,size,revision)
                                stream.write(data)
                                digest.update(data)
                                offset += length
                        info = F.verify_format(copy, expected, self.deadline, self.budget, getattr(self,'closed',None))
                        last_failure = dict(result, ok='code' not in info, **info)
                        if last_failure['ok'] or info.get('code') == 'export_format_mismatch' or info.get('format_state')=='unsupported_complete':
                            if last_failure['ok']:
                                self.revision, self.size = revision, size
                                self.digest = base64.b64encode(digest.digest()).decode('ascii')
                                last_failure['_capture_sha256']=digest.hexdigest()
                            return last_failure
                    except M.Cancelled:
                        raise
                    except Exception as exc:
                        return dict(result, code='export_verification_unavailable', error=str(exc))
                else:
                    last_failure = None
                    last_revision = None
            previous = signature
            if self.deadline-time.monotonic() < .15:
                break
            time.sleep(.05)
        if inaccessible or not observations:
            return dict(last_proof or {}, ok=False, file_verified=True if last_proof else None,
                        format_verified=None, code='export_verification_unavailable',
                        error='The exported file became unreadable during verification.')
        if last_failure is not None:
            return last_failure
        return dict(ok=False, file_verified=False, format_verified=None,
                    code='export_file_not_updated' if self.baseline.get('exists') else 'export_file_unavailable',
                    error='No new readable file was established before the deadline.')

    def release(self):
        if self.started and UI.safe(self.c) and not vars(self.c).get('_service_pending'):
            try:
                self.call('release')
            except Exception:
                pass  # The client-side lease also expires independently.
        self.started = False


def prepare_backend(S,c,filename,deadline,budget,closed=None,origin=None,backend_kind=None,capture_limit=None):
    reason = 'client_filesystem_unavailable'
    for implementation in ((Local,) if backend_kind=='local' else (Remote,) if backend_kind=='remote' else (Local,Remote)):
        backend = None
        lease = None
        try:
            M.check(deadline, closed)
            UI.check(c)
            if origin is not None and not _html_response.transport_live(c,origin):
                raise F.Unavailable('export_verification_unavailable','The export connection changed.')
            backend = implementation(S,c,filename,deadline,budget,closed,
                                     **({'origin':origin} if implementation is Remote else {}))
            if capture_limit is not None:
                backend.capture_limit=capture_limit
                if isinstance(backend,Remote):backend.options['max_bytes']=min(backend.options['max_bytes'],capture_limit)
            scope = location_lock(backend.location,deadline,closed)
            scope.__enter__()
            lease = scope
            backend.prepare()
            return backend, lease, None
        except Exception as exc:
            reason = exc.code if isinstance(exc,F.Unavailable) else 'export_verification_unavailable'
            if backend is not None:
                backend.release()
            if lease is not None:
                lease.__exit__(None,None,None)
            if isinstance(exc, (M.Cancelled, TimeoutError)) or reason == 'export_file_unavailable':
                raise
    return None,None,reason


class Capture:
    """A private verified copy and, if necessary, its exact-file presentation lease."""
    def __init__(self, S, c, receipt, path, backend, deadline, budget, closed, *, origin=None):
        self.S, self.c, self.receipt, self.path = S, c, receipt, path
        self.remote = backend if isinstance(backend, Remote) else None
        self.deadline, self.budget, self.closed = deadline, budget, closed
        self.origin = _html_response.transport_stamp(c) if origin is None else origin
        self.helper = self.remote.instance if self.remote else vars(c).get('_testpilot_service')
        self.verified_digest = None

    def release(self):
        if self.remote is not None:
            self.remote.release()

    def _digest(self, size):
        digest = hashlib.sha256()
        read = 0
        with self.path.open('rb') as stream:
            while True:
                M.check(self.deadline, self.closed)
                part = stream.read(64*1024)
                if not part:
                    break
                read += len(part)
                if read > size:
                    raise M.PresentationUnavailable('The private export copy changed.')
                digest.update(part)
        if read != size:
            raise M.PresentationUnavailable('The private export copy changed.')
        return base64.b64encode(digest.digest()).decode('ascii')

    def _compare_revision(self, backend, size, revision, digest):
        """Proof for clients without native SHA256: compare the captured bytes.

        The helper keeps this revision in memory. It never reopens the
        destination after comparison; the manager verifies every chunk.
        """
        actual = hashlib.sha256()
        with self.path.open('rb') as stream:
            offset = 0
            while offset < size:
                M.check(self.deadline, self.closed)
                length = min(120*1024,size-offset)
                data = backend.chunk(offset,length,size,revision)
                if data != stream.read(length):
                    raise M.PresentationUnavailable('The saved MXL bytes differ from the confirmed export.')
                actual.update(data)
                offset += length
            if stream.read(1) or base64.b64encode(actual.digest()).decode('ascii') != digest:
                raise M.PresentationUnavailable('The private export copy changed.')

    def resolve(self, draft):
        """Read all missing strings from a single, hash-bound saved document."""
        M.check(self.deadline, self.closed)
        if not draft.pending:
            return {}
        if (not _html_response.transport_live(self.c,self.origin)
                or vars(self.c).get('_testpilot_service') is not self.helper):
            raise M.PresentationUnavailable('The export connection or helper changed before presentation reading.')
        saved = self.receipt
        size = saved.get('file_size')
        if (saved.get('ok') is not True or saved.get('save_accepted') is not True or saved.get('file_verified') is not True
                or saved.get('format_verified') is not True or saved.get('file_format') != 'mxl'
                or type(size) is not int or size <= 0):
            raise M.PresentationUnavailable('The MXL file capture was not confirmed.')
        helper = self.helper
        if not helper or PRESENTATION_CAPABILITY not in helper.get('capabilities', ()):
            raise M.PresentationUnavailable('The connected helper cannot resolve displayed values from MXL.')
        # Allow for the helper's retained bytes, decoded file, loaded document,
        # the Python draft and the aggregate presentations, not just wire chunks.
        remaining = self.budget - size*16 - draft.size_bytes
        if remaining <= 2048:
            raise M.PresentationUnavailable('The MXL presentations exceed the snapshot memory budget.')
        proof = dict(size=size)
        backend = self.remote
        try:
            proof['digest'] = self._digest(size)
            if (not _html_response.transport_live(self.c,self.origin)
                    or vars(self.c).get('_testpilot_service') is not helper):
                raise M.PresentationUnavailable('The export connection or helper changed before presentation reading.')
            native_digest = DIGEST_CAPABILITY in helper.get('capabilities', ())
            proof['proof_mode'] = 'sha256' if native_digest else 'captured_bytes'
            if backend is None:
                backend = Remote(self.S, self.c, saved['filename'], self.deadline,
                                 self.budget, self.closed, discover=False, origin=self.origin)
                if backend.instance is not helper:
                    raise M.PresentationUnavailable('The export helper changed before presentation reading.')
                backend.started = True
                if native_digest:
                    operation, revision = 'resolve_prepare', 0
                else:
                    # On Linux the hashing type is absent in the thin client.
                    # Establish the identical binary revision without server
                    # processing, external libraries or an unverified hash.
                    response = backend.call('resolve_capture',size=size)
                    revision = response.get('revision')
                    if (type(revision) is not int or revision < 1 or type(response.get('size')) is not int
                            or response['size'] != size or response.get('lease') != backend.lease):
                        raise M.PresentationUnavailable('The MXL presentation capture was not confirmed.')
                    self._compare_revision(backend,size,revision,proof['digest'])
                    operation = 'resolve_begin'
            else:
                operation, revision = 'resolve_begin', backend.revision
                if (backend.size != size or type(revision) is not int or revision < 1
                        or backend.digest != proof['digest']):
                    raise M.PresentationUnavailable('The MXL file revision was not confirmed.')
            proof['revision'] = revision
            return presentation_pages(backend,draft.pending,proof,remaining,self.deadline,self.closed,operation)
        except (M.Cancelled, TimeoutError, M.PresentationUnavailable):
            raise
        except (F.Unavailable, service.Failure, B.Failure, tc1c.OperationError, OSError, ValueError, RuntimeError) as exc:
            raise M.PresentationUnavailable(str(exc)) from exc
        finally:
            if backend is not None:
                backend.release()


def presentation_pages(backend,pending,proof,remaining,deadline,closed,begin='resolve_begin',*,allow_unavailable=False):
    def ask(operation,**kwargs):
        M.check(deadline,closed)
        response=backend.call(operation,**proof,**kwargs)
        M.check(deadline,closed)
        if (response.get('ok') is not True or any(type(response.get(k)) is not type(v) or response.get(k)!=v
                for k,v in proof.items()) or response.get('lease')!=backend.lease):
            raise M.PresentationUnavailable('The MXL presentation lease or file revision changed.')
        return response
    ask(begin);values={};start=0
    while start<len(pending):
        batch=pending[start:start+100]
        response=ask('resolve_page',addresses=list(batch),start_index=start,max_response_bytes=remaining,
                     **({'allow_unavailable':True} if allow_unavailable else {}))
        rows,next_index=response.get('values'),response.get('next_index')
        if (type(rows) is not list or type(next_index) is not int or type(response.get('start_index')) is not int
                or response['start_index']!=start or not start<next_index<=start+len(batch) or len(rows)!=next_index-start):
            raise M.PresentationUnavailable('The helper returned an incomplete MXL presentation batch.')
        used=2048
        for address,row in zip(batch,rows):
            unavailable=(allow_unavailable and isinstance(row,dict) and row.get('status')=='unavailable' and
                         'text' in row and row['text'] is None)
            if not isinstance(row,dict) or row.get('address')!=address or address in values or type(row.get('text')) is not str and not unavailable:
                raise M.PresentationUnavailable('The helper returned an invalid MXL cell presentation.')
            value=row['text'];used+=512+64*(len(address)+len(value or ''))
            if used>remaining:raise M.PresentationUnavailable('The MXL presentation response exceeds the allowed memory budget.')
            values[address]=value
        remaining-=sum(sys.getsizeof(a)+sys.getsizeof(values[a])+128 for a in batch[:len(rows)])
        start=next_index
        if remaining<=2048 and start<len(pending):raise M.PresentationUnavailable('The MXL presentations exceed the snapshot memory budget.')
    return values


def resolve_bytes(S,c,source,pending,budget,deadline,closed=None,*,allow_unavailable=False):
    """Resolve only the already verified MXL bytes in a new bounded lease."""
    if not pending:return {}
    import _artifacts as A
    size=source.size
    remaining=budget-size*16
    if remaining<=2048:raise M.PresentationUnavailable('The MXL presentation bytes exceed the memory budget.')
    backend=Remote(S,c,'',deadline,budget,closed)
    if 'spreadsheet_mxl_bytes_presentations' not in backend.instance.get('capabilities',()):
        raise M.PresentationUnavailable('The connected helper cannot resolve an existing MXL from bytes.')
    digest=base64.b64encode(bytes.fromhex(source.sha256)).decode('ascii')
    native=DIGEST_CAPABILITY in backend.instance.get('capabilities',())
    proof=dict(size=size,digest=digest,proof_mode='sha256' if native else 'captured_bytes',revision=1)
    backend.started=True
    try:
        r=backend.call('upload_prepare',size=size,digest=digest)
        if type(r.get('size')) is not int or r['size']!=size:raise M.PresentationUnavailable('The byte upload size was not confirmed.')
        with A.verified_open(source.path,source.snapshot.info) as stream:
            offset=0;h=hashlib.sha256()
            while offset<size:
                M.check(deadline,closed);length=min(120*1024,size-offset);part=stream.read(length)
                if len(part)!=length:raise M.PresentationUnavailable('The immutable MXL copy changed.')
                h.update(part)
                r=backend.call('upload_chunk',offset=offset,length=length,data=base64.b64encode(part).decode('ascii'))
                offset+=length
                if type(r.get('next_offset')) is not int or r['next_offset']!=offset:raise M.PresentationUnavailable('The uploaded part was not confirmed.')
            if stream.read(1) or h.hexdigest()!=source.sha256:raise M.PresentationUnavailable('The immutable MXL copy changed.')
        result=backend.call('upload_finish',digest=digest)
        if any(type(result.get(k)) is not int or result[k]!=v for k,v in (('size',size),('revision',1))):
            raise M.PresentationUnavailable('The byte upload was not confirmed.')
        if not native:
            # Same independent captured-byte proof as the existing Linux
            # resolver; never accept a digest merely echoed by the helper.
            with A.verified_open(source.path,source.snapshot.info) as stream:
                offset=0
                while offset<size:
                    length=min(120*1024,size-offset)
                    if backend.chunk(offset,length,size,1)!=stream.read(length):raise M.PresentationUnavailable('The helper byte revision differs.')
                    offset+=length
        values=presentation_pages(backend,pending,proof,remaining,deadline,closed,allow_unavailable=allow_unavailable)
        context=dict(method=proof['proof_mode'],platform_version=getattr(c,'platform_version',None),
            **{k:backend.instance.get(k) for k in ('html_instance','language','locale','system_language','date_sample')})
        return values,context
    finally:backend.release()


@contextmanager
def save(S, c, key, handle, filename, file_format, filter_index, save_as, verify_file, timeout):
    """Yield the receipt and a private, stable copy, never remove the user's file."""
    with capture_save(S,c,key,handle,filename,file_format,filter_index,save_as,verify_file,timeout) as (out,capture):
        proof=SAVE_PROOF.get()
        if (proof is not None and capture is not None and capture.verified_digest
                and all(out.get(k) is True for k in ('ok','save_accepted','file_verified','format_verified'))):
            proof.append(capture.verified_digest)
        yield out, capture.path if capture is not None else None


@contextmanager
def capture_save(S, c, key, handle, filename, file_format, filter_index, save_as, verify_file, timeout,
                 *, retain_lease=False, closed=None,destination_guard=None,backend_kind=None,capture_limit=None):
    """Keep a successful remote revision until the model is materialized."""
    out = receipt(key, filename=filename)
    if filename and vars(c).get('_explicit_file_queue_reserved') is True:
        from _file_dialogs import reserved_error
        yield dict(out, **reserved_error(c)), None
        return
    if closed is not None and closed.is_set():
        yield dict(out, code='export_delivery_changed', error='The export request was cancelled.'), None
        return
    error = arguments_error('write_content_to_file', dict(verify_file=verify_file, timeout=timeout))
    if error:
        yield dict(out, **error), None
        return
    try:
        kind = S._kind_of(c, key)
        opts, expected = options(kind, filename, file_format, filter_index, save_as)
        out.update(opts)
    except F.Unavailable as exc:
        yield dict(out, **exc.result()), None
        return
    verified_path = bool(filename and kind == 'SpreadsheetDocumentField' and verify_file != 'off')
    if verify_file == 'required' and (not verified_path or not F.absolute(filename) or expected is None):
        yield dict(out, code='export_verification_unavailable',
                   error='Required verification needs a spreadsheet field, absolute filename and known format.'), None
        return
    if not verified_path:
        native_save(S, c, key, handle, out, legacy=True, closed=closed)
        yield out, None
        return
    with UI.budget(S, c, timeout), tempfile.TemporaryDirectory(prefix='testpilot-export-') as directory:
        deadline = c._io_deadline
        origin = _html_response.transport_stamp(c)
        path = Path(directory)/'capture'
        backend, lease = None, None
        reason = None
        budget = S._snapshot_storage().memory_bytes
        retained = False
        try:
            M.check(deadline, closed)
            window, obj = safe_ui(S, c, key, handle)
            old_queue = getattr(c, '_file_dialog_queue', 'unknown')
            old_platform = not S._guid_available(c, S.G.CLEAR_FILE_DIALOG_RESULT)
            if old_platform and old_queue == 'pending':
                raise F.Unavailable('file_dialog_answer_pending',
                                    'An earlier dialog answer may still be pending; consume it or restart the client.')
            if old_platform and old_queue != 'clean':
                reason = 'file_dialog_queue_unknown'
            elif not F.absolute(filename):
                reason = 'client_filesystem_unavailable'
            else:
                backend, lease, reason = prepare_backend(S,c,filename,deadline,budget,closed,origin,backend_kind,
                    **({'capture_limit':capture_limit} if capture_limit is not None else {}))
            # An attempted helper probe cannot make auto mode edit an unrelated UI.
            M.check(deadline, closed)
            if not _html_response.transport_live(c,origin):
                raise F.Unavailable('export_verification_unavailable', 'The client connection changed before saving.')
            S._cell_window(c, window)
            safe_ui(S, c, key, obj['handle'])
            if vars(c).get('_service_pending'):
                raise F.Unavailable('execution_pending', 'The helper has an unresolved request; save was not sent.')
            if not _html_response.transport_live(c, origin):
                raise F.Unavailable('export_verification_unavailable', 'The client connection changed before saving.')
            if reason and verify_file == 'required':
                if reason == 'export_file_too_large':
                    raise F.Unavailable(reason, 'Increase TC1C_SNAPSHOT_MEMORY_MB or use local file verification.')
                raise F.Unavailable('export_verification_unavailable', 'The client file cannot be verified.', verification_reason=reason)
            M.check(deadline, closed)
            if destination_guard is not None:destination_guard()
            native_save(S, c, key, handle, out, closed=closed)
            if out.get('ok'):
                M.check(deadline, closed)
                if reason:
                    out.update(verification_reason=reason,
                               message='The save was accepted. File creation could not be verified.')
                elif backend is not None:
                    result = backend.verify(path, expected)
                    verified_digest=result.pop('_capture_sha256',None)
                    out.update(result)
                    if not _html_response.transport_live(c, origin):
                        raise F.Unavailable('export_verification_unavailable', 'The client connection changed during file verification.')
                    M.check(None,closed)
                    if (old_platform and old_queue == 'clean' and result.get('file_verified') is True
                            and result.get('format_verified') is True):
                        c._file_dialog_queue = 'clean'
                    retained = bool(retain_lease and out.get('ok') and isinstance(backend, Remote))
        except M.Cancelled as exc:
            out.update(ok=False, code='export_delivery_changed', error=str(exc))
        except F.Unavailable as exc:
            out.update(exc.result())
            if out.get('save_accepted') is True and exc.code == 'client_filesystem_unavailable':
                out['code'] = 'export_verification_unavailable'
        except Exception as exc:
            from _reference_common import Failure as ReferenceFailure
            out.update(exc.result() if isinstance(exc,ReferenceFailure) else B.error(exc))
            out['ok'] = False
            if out.get('save_accepted') is True:
                out['code'] = 'export_verification_unavailable'
            elif isinstance(exc, TimeoutError):
                out['code'] = 'export_timeout'
        finally:
            if not retained:
                if backend is not None:
                    backend.release()
                if lease is not None:
                    lease.__exit__(None, None, None)
        try:
            capture = Capture(S,c,out,path,backend if retained else None,deadline,budget,closed,origin=origin) if (
                out.get('file_verified') and path.is_file()) else None
            if capture is not None:capture.verified_digest=locals().get('verified_digest')
            yield out, capture
        finally:
            if retained:
                try:
                    backend.release()
                finally:
                    if lease is not None:
                        lease.__exit__(None, None, None)
