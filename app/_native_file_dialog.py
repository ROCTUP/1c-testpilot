"""Address an observed system file dialog without sending protocol mutations."""

from contextlib import ExitStack
from dataclasses import dataclass
import re
import secrets
import time

import tc1c
import _html_desktop as desktop
import _ui_operations as U
from _screenshots import CaptureError


_REF = re.compile(r'fd-[0-9a-f]{32}')


@dataclass
class ObservedDialog:
    ref: str
    native: dict
    socket: object
    epoch: int
    session: object
    pending: bool = False

    def owns(self, client):
        return (client.s is self.socket and getattr(client, '_transport_epoch', 0) == self.epoch
                and client.sess == self.session)


def valid_ref(value):
    return isinstance(value, str) and _REF.fullmatch(value) is not None


def connection_for_ref(pool, ref, connection_id):
    for entry in pool.entries.values():
        client = entry.state.get('client')
        record = getattr(client, '_native_file_dialog', None)
        if record and record.ref == ref and record.owns(client):
            if connection_id is not None and entry.id != connection_id:
                U.fail('connection_mismatch', 'The file dialog reference belongs to a different connection.')
            return entry
    if not pool.entries and connection_id is None:
        client = pool.legacy_state().get('client')
        record = getattr(client, '_native_file_dialog', None)
        if record and record.ref == ref and record.owns(client):
            return None
    U.fail('file_dialog_ref_stale', 'Read the current file dialog again with get_active_window.')


def call(client, deadline, operation, *, record=None, lease=None, before_dispatch=None, **options):
    request = dict(options, operation=operation)
    if record is not None:
        if not record.owns(client):
            U.fail('file_dialog_ref_stale', 'The file dialog connection changed.')
        request['dialog'] = record.native
    if lease is not None:
        lease.check()
        request.update(lease.request())
    return desktop.native_call(client, deadline, before_dispatch=before_dispatch, **request)


def public(record, observation, *, cancel_only=False):
    blocker = observation.get('blocker')
    dismissable = blocker is not None and blocker.get('can_dismiss_for_cancel')
    pending = (record.pending or observation.get('answer_pending')) and not dismissable
    result = dict(kind='file_dialog', title=record.native['title'], mode=record.native['mode'],
                  can_select=record.native['mode'] == 'open' and not blocker and not pending and not cancel_only,
                  can_cancel=(not blocker or bool(dismissable)) and not pending)
    if pending:
        result['answer_pending'] = True
    if result['can_select'] or result['can_cancel']:
        result['ref'] = record.ref
    if blocker:
        result['blocker'] = blocker
    return result


def describe(client, result):
    state = vars(client)
    if any(state.get(field) for field in ('_html_file_picker_pending', '_html_desktop_lease', '_service_pending',
                                          '_pending_reply_callback', '_pending', '_pending_uncertain',
                                          '_interrupted')):
        return result
    deadline = min(time.monotonic() + 3, getattr(client, '_io_deadline', None) or float('inf'))
    try:
        with desktop.operation(client, deadline):
            record = state.get('_native_file_dialog')
            if record and not record.owns(client):
                record = None
            observation = call(client, deadline, 'native_file_state', record=record) if record else {}
            if observation.get('dialog_closed') or observation.get('stale'):
                state.pop('_native_file_dialog', None)
                record = None
            if record is None:
                snapshot = (client.s, getattr(client, '_transport_epoch', 0), client.sess)
                discovery = call(client, deadline, 'native_file_describe', tag=secrets.randbits(47) + 1)
                native = discovery.get('dialog')
                if native is None or snapshot != (client.s, getattr(client, '_transport_epoch', 0), client.sess):
                    return result
                record = ObservedDialog('fd-' + secrets.token_hex(16), native, *snapshot)
                state['_native_file_dialog'] = record
                observation = discovery['observation']
            if observation.get('dialog_closed') or observation.get('stale') or not observation.get('visible'):
                return result
            cancel_only = bool(state.get('_temporary_open_file_answer'))
            result['dialog'] = public(record, observation, cancel_only=cancel_only)
            if 'ref' in result['dialog']:
                result.update(suggested_action='answer_file_dialog',
                              recovery=('Cancel this dialog before clearing the temporary file answer.' if cancel_only else
                                        'Use answer_file_dialog with the current dialog.ref.'))
            else:
                result.update(suggested_action='get_active_window',
                              recovery='Wait for the previous file dialog answer and inspect the active window again.')
    except (CaptureError, U.Failure, OSError, ValueError):
        pass  # Keep the original, correlated protocol refusal.
    return result


def settle(scope, record, lease, out, *, cancel):
    client = scope.c
    while time.monotonic() < scope.deadline:
        scope.guard()
        observation = call(client, scope.deadline, 'native_file_state', record=record, lease=lease)
        if observation.get('dialog_closed'):
            out['dialog_closed'] = True
            vars(client).pop('_native_file_dialog', None)
            break
        if observation.get('stale'):
            vars(client).pop('_native_file_dialog', None)
            U.fail('file_dialog_ref_stale', 'The original file dialog changed after the answer was sent.')
        out['dialog_closed'] = False
        if observation.get('blocker'):
            out.update(dialog_closed=False, client_ready=False, dialog=public(record, observation))
            U.fail('file_dialog_blocked', 'A modal window is over the file dialog.')
        scope.sleep(.05)
    if not out['dialog_closed']:
        U.fail('file_dialog_unconfirmed', 'The addressed file dialog did not close within the timeout.')
    while time.monotonic() < scope.deadline:
        try:
            window = scope.active(required=False, raw=True)
        except tc1c.OperationError as exc:
            if exc.status != 15:
                raise
            out['client_ready'] = False
            scope.sleep(.05)
            continue
        out['client_ready'] = True
        confirmed = out['confirmation_sent'] is True
        if confirmed:
            out.update(ok=True, selected=not cancel, cancelled=cancel)
        if window is not None:
            out['window'] = window
            form = scope.form_of(window, classify=True)
            if form and form.get('form_name') in ('MessageBox', 'ErrorWindow'):
                from _file_open import _dialog
                observed = _dialog(scope, window, form)
                out['dialog'] = scope.S._ui_dialogs.public(observed)
        if not confirmed:
            U.fail('file_dialog_unconfirmed', 'The dialog closed without a confirmed answer.')
        return
    U.fail('file_dialog_unconfirmed', 'The chooser closed but the 1C protocol did not become ready.')


def answer(scope, args, path):
    from _file_open import desktop as own_desktop, invalidate, recording
    client = scope.c
    record = vars(client).get('_native_file_dialog')
    out = dict(ok=False, stage='check_target', input_changed=False, confirmation_sent=False,
               action_sent=False, dialog_closed=None, client_ready=None, selected=False, cancelled=False)
    cancel = args.get('cancel', False)
    if path:
        out['filename'] = str(path.path)
    if record is None or record.ref != args['ref'] or not record.owns(client):
        return dict(out, code='file_dialog_ref_stale', error='Read the current file dialog with get_active_window.')
    try:
        with own_desktop(scope) as lease, ExitStack() as record_scope:
            observation = call(client, scope.deadline, 'native_file_state', record=record, lease=lease)
            if observation.get('stale') or observation.get('dialog_closed') or not observation.get('visible'):
                U.fail('file_dialog_ref_stale', 'The original file dialog is no longer open and visible.')
            out['dialog_closed'] = False
            out['dialog'] = public(record, observation,
                                   cancel_only=bool(vars(client).get('_temporary_open_file_answer')))
            if (record.pending or observation.get('answer_pending')) and not (cancel and out['dialog']['can_cancel']):
                U.fail('file_dialog_answer_pending', 'Inspect the previous answer before confirming the dialog again.')
            if not cancel and (record.native['mode'] != 'open' or observation.get('blocker')):
                U.fail('file_dialog_blocked', 'The current file dialog is not available for choosing an existing file.')
            if path and path.windows != (scope.S.sys.platform == 'win32'):
                U.fail('invalid_filename', 'Pass an absolute path for the local 1C client OS.')
            if vars(client).get('_temporary_open_file_answer') and not cancel:
                raise tc1c.TemporaryFileAnswerPending()
            record_scope.enter_context(recording(scope, out))
            def dispatched():
                scope.guard()
                lease.check()
                scope.S._scenario_draft_capture.before_external(client)
                out.update(stage='answer', action_sent=None, input_changed=None if path else False,
                           confirmation_sent=None, dialog_closed=None)
                record.pending = True

            try:
                result = call(client, scope.deadline, 'native_file_reply', record=record, lease=lease,
                              before_dispatch=dispatched, cancel=cancel, filename=str(path.path) if path else None)
                out.update(action_sent=result.get('confirmation_sent'), confirmation_sent=result.get('confirmation_sent'),
                           input_changed=result.get('input_changed'))
                record.pending = out['confirmation_sent'] is not False
            finally:
                if out['action_sent'] is not False or out['input_changed'] is not False:
                    invalidate(scope)
            if result.get('effect_error') and out['confirmation_sent'] is False:
                out.update(result['effect_error'])
                return out
            out.pop('dialog', None)
            out['stage'] = 'verify'
            settle(scope, record, lease, out, cancel=cancel)
            if out.get('ok'):
                scope.S._scenario_draft_capture.confirm_external(client)
    except Exception as exc:
        out.update(U.result_error(exc))
        if record.pending and out.get('dialog') and not out['dialog'].get('blocker'):
            out['dialog'] = public(record, {})
    return out
