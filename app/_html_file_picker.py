"""Select one verified file through a private 1C dialog."""
import json
import os
import re
import subprocess
import sys
import time
import uuid

import _code_execution as service
import _html_capture
import _html_desktop as desktop
import _html_dom as dom
import tc1c
from _screenshots import CaptureError


_RECEIPTS = 16
_CLEANUP_BUDGET = .8


def _failure(code, message):
    return CaptureError(code, message)


def _source(path, pid, deadline):
    budget = min(5., deadline - time.monotonic() - _CLEANUP_BUDGET)
    if budget <= 0:
        raise _failure('html_io_timeout', 'The file check expired before it could start.')
    try:
        proc = subprocess.run([sys.executable, desktop.__file__, 'file_identity'],
                              input=json.dumps(dict(path=path, pid=pid)).encode(),
                              capture_output=True, timeout=budget,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if proc.returncode:
            raise OSError
        result = json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        raise _failure('html_io_timeout', 'The local file could not be read before the deadline.') from None
    except (OSError, ValueError):
        raise _failure('html_file_unavailable', 'The requested local file could not be read.') from None
    if not result.get('ok'):
        raise _failure(result['code'], result['error'])
    return result


def _remember(client, request_id, result, helper_id=None):
    receipts = vars(client).setdefault('_html_file_receipts', {})
    receipts[request_id] = (result.copy(), helper_id)
    while len(receipts) > _RECEIPTS:
        del receipts[next(iter(receipts))]
    cancellation = desktop.CANCELLATION.get()
    if cancellation is not None:
        cancellation.selected = result.get('selected')
    return result


def _receipt(runtime, client, request_id):
    found = vars(client).get('_html_file_receipts', {}).get(request_id)
    if not found:
        return dom.fail('request_unavailable', 'The file selection request is unavailable on this connection.')
    result, helper_id = found
    if not helper_id:
        return result.copy()
    if not desktop.client_connected(client):
        return dict(result, code='html_file_selection_unverified',
                    error='The connection closed before the file selection was confirmed.')
    deadline = dom.DEADLINE.get() or time.monotonic() + 3.
    try:
        with dom.operation_budget(client, deadline):
            _html_capture.preflight(client, deadline)
            reply = service.read_html_desktop_result(runtime, client, helper_id)
    except (CaptureError, service.Failure, OSError, RuntimeError):
        reply = None
    if reply is None:
        return dict(result, code='execution_pending', error='The file selection result has not been confirmed.')
    return vars(client)['_html_file_receipts'][request_id][0].copy()


def settle_receipt(client, pending, response):
    """Keep the outcome even if another helper call drains this response first."""
    request_id = pending['file_request']
    receipt = vars(client).get('_html_file_receipts', {}).get(request_id)
    if receipt is None or receipt[1] != pending['request_id']:
        return
    result = (dict(receipt[0], selected=False, dialog_open=False) if pending['html_action'] == 'file_stage'
              else _applied(dom.unpack(response, pending['html_target']), request_id))
    _remember(client, request_id, result)


def _applied(reply, request_id):
    result = {k: v for k, v in reply.items() if k in
              ('ok', 'code', 'error', 'selected', 'input_sent', 'change_sent', 'document_id', 'name', 'size')}
    result.update(stage='complete' if result.get('ok') else 'apply_file',
                  request_id=request_id, dialog_open=False)
    uncertain = result.get('code') in ('helper_protocol_error', 'execution_timeout', 'html_io_timeout')
    result.setdefault('selected', None if uncertain else False)
    return result


def select(runtime, client, key, handle, *, item_ref, selector, filename, timeout, request_id):
    if request_id is not None:
        return _receipt(runtime, client, request_id)
    if vars(client).get('_explicit_file_queue_reserved') is True:
        from _file_dialogs import reserved_error
        return dict(reserved_error(client), selected=False)
    if runtime._state.get('rec_active'):
        return dom.fail('execution_not_recordable', 'Finish recording before selecting an HTML file.', selected=False)
    if not key or not handle:
        return dom.fail('invalid_arguments', 'Supply the HTML field reference.', selected=False)
    pending = vars(client).get('_service_pending') or {}
    if pending:
        return dom.fail('execution_pending', 'Retrieve the previous helper result before selecting a file.',
                        selected=False, request_id=pending.get('file_request', pending['request_id']))
    deadline = dom.DEADLINE.get() or time.monotonic() + timeout
    request_id = uuid.uuid4().hex
    file_token = uuid.uuid4().hex
    cancellation = desktop.CANCELLATION.get()
    if cancellation is not None:
        cancellation.request_id = request_id
    stage = 'check_target'

    def at(value):
        nonlocal stage
        stage = value
        if cancellation is not None:
            cancellation.stage = value

    picker = dialog = None
    dialog_open = False
    native = None
    identity = None
    picker_was_launched = False
    attempted = False
    options = dict(item_ref=item_ref, selector=selector, strict_pages=True, file_token=file_token, file_request=request_id)
    title = 'Testpilot File ' + file_token
    try:
        lease = desktop.Lease(client, deadline)
        with lease, desktop.operation(client, deadline):
            lease.check()
            preflight = _html_capture.PREFLIGHT.get()
            target_window = (preflight[1] if preflight and preflight[0] is client
                             else _html_capture.preflight(client, deadline, 'html_file_picker'))
            identity = desktop.resolve_process(client)
            peer = identity[0]
            at('check_file')
            source = _source(filename, peer, deadline)
            lease.check()
            at('check_target')
            if _html_capture.preflight(client, deadline)['id'] != target_window['id']:
                raise _failure('html_file_dialog_unavailable', 'The addressed 1C window changed before file selection.')
            refused = dom.check_editor_idle(runtime, client, key)
            if refused is not None:
                return dict(refused, selected=False, stage=stage)
            at('open_picker')
            expires = int(time.time() + deadline - time.monotonic())
            bound = dict(options, file_deadline=expires, file_lease=lease.filename,
                         file_lease_seconds=max(0, int(deadline - time.monotonic())))
            if _html_capture.preflight(client, deadline)['id'] != target_window['id']:
                raise _failure('html_file_dialog_unavailable', 'The addressed 1C window changed before opening the picker.')
            start = dom.run(runtime, client, 'file_stage', key, handle, **bound, file_name=source['name'],
                            file_size=source['size'], file_digest=source['digest'], file_copy_bytes=sys.platform == 'linux')
            if not start.get('ok'):
                if (vars(client).get('_service_pending') or {}).get('file_request') == request_id:
                    dialog_open = None
                    picker_was_launched = True
                    client._html_file_picker_pending = True
                    raise _failure(start['code'], start['error'])
                return dict(start, selected=False, stage=stage)
            client._html_file_picker_pending = True
            picker_was_launched = True
            dialog_open = None
            until = min(deadline - _CLEANUP_BUDGET, time.monotonic() + 4)
            while time.monotonic() < until:
                rows = desktop.inventory(client, until)
                picker = desktop.picker_owner(rows, title, target_window['id'])
                if any(w['modal'] and w['id'] != (picker or {}).get('id')
                       and w['title'] not in (title + ' (preparing)', title + ' (preparing): FilePicker') for w in rows):
                    raise _failure('html_file_dialog_unavailable', 'A different modal window appeared during file selection.')
                if picker and picker['active']:
                    break
                time.sleep(.045)
            else:
                raise _failure('html_file_dialog_unavailable', 'The Testpilot file picker did not become ready.')
            native = dict(title=title, owner=target_window['id'], picker=picker['id'], **lease.request())
            desktop.native_call(client, until, operation='open_picker', **native)
            at('choose_file')
            dialog_open = None
            until = min(deadline - _CLEANUP_BUDGET, time.monotonic() + 4)
            while time.monotonic() < until:
                rows = desktop.inventory(client, until)
                modals = [w for w in rows if w['modal'] and w['id'] != picker['id']]
                if modals:
                    if len(modals) != 1 or modals[0]['owner'] != picker['id']:
                        raise _failure('html_file_dialog_unavailable', 'A different modal window appeared during file selection.')
                    dialog = modals[0]['id']
                    break
                time.sleep(.045)
            else:
                raise _failure('html_file_dialog_unavailable', 'The Testpilot picker did not open a file dialog.')
            dialog_open = True
            desktop.native_call(client, min(deadline - _CLEANUP_BUDGET, time.monotonic() + 3),
                                operation='pick_file', dialog=dialog, filename=filename, **native)
            at('verify_file')
            until = deadline - _CLEANUP_BUDGET
            while time.monotonic() < until:
                rows = desktop.inventory(client, until)
                if not any(w['modal'] for w in rows) and any(
                        w['id'] == target_window['id'] and w['active'] for w in rows):
                    dialog_open = False
                    picker_was_launched = False
                    client._html_file_picker_pending = False
                    break
                if any(w['modal'] and w['id'] not in (picker['id'], dialog) for w in rows):
                    raise _failure('html_file_dialog_unavailable', 'The file chooser was replaced by a different modal window.')
                time.sleep(.05)
            else:
                raise _failure('html_file_dialog_unavailable', 'The file dialog and its picker did not close in time.')
            if _source(filename, peer, deadline) != source:
                raise _failure('html_file_content_mismatch', 'The local file changed during selection.')
            # Recheck native modality before resuming the test protocol.
            if _html_capture.preflight(client, deadline)['id'] != target_window['id']:
                raise _failure('html_file_dialog_unavailable', 'The addressed 1C window changed during selection.')
            lease.check()
            at('apply_file')
            attempted = True
            reply = dom.run(runtime, client, 'file_apply', key, handle,
                            **bound, expected_document=start['document_id'])
            if not reply.get('ok') and (vars(client).get('_service_pending') or {}).get('file_request') == request_id:
                raise _failure(reply['code'], reply['error'])
            return _remember(client, request_id, _applied(reply, request_id))
    except (CaptureError, service.Failure, tc1c.OperationError, OSError, RuntimeError) as exc:
        if (isinstance(exc, service.HtmlTransportChanged) and stage == 'open_picker'
                and not picker_was_launched and not attempted):
            # No helper request or file dialog was started. Do not advertise a
            # receipt for an operation refused before dispatch.
            if cancellation is not None:
                cancellation.request_id = None
                cancellation.selected = False
                cancellation.stage = 'check_target'
            return dict(exc.result, selected=False, stage='check_target')
        if isinstance(exc, CaptureError):
            code, message = exc.code, str(exc)
        elif isinstance(exc, service.Failure):
            code, message = exc.result['code'], str(exc)
        else:
            code, message = 'html_file_selection_unverified', 'The file selection could not be completed.'
        pending = vars(client).get('_service_pending') or {}
        helper_id = (pending['request_id'] if pending.get('file_request') == request_id
                     and pending.get('file_commit_sent') else None)
        if picker_was_launched:
            try:
                # The operation has been revoked. Only a separate, bounded cancel
                # to the same owned dialog is allowed during cleanup.
                if dialog is not None and dialog_open is not False and native is not None:
                    cleanup = {k: v for k, v in native.items() if k != 'lease'}
                    desktop.native_call(client, deadline - .15, identity=identity, operation='cancel_picker',
                                        dialog=dialog, **cleanup)
            except (CaptureError, OSError):
                pass
            try:
                rows = desktop.inventory(client, deadline, identity=identity)
                dialog_open = any(w['modal'] for w in rows)
                client._html_file_picker_pending = dialog_open
            except (CaptureError, OSError):
                pass
        result = dom.fail(code, message, stage=stage, request_id=request_id,
                          selected=None if attempted and helper_id else False, dialog_open=dialog_open)
        return _remember(client, request_id, result, helper_id)
