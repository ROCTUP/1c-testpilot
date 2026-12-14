"""One native reader, explicit admission and bounded recovery of known replies."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
import time

import guids as G
import tc1c
import _connections
import _form_observation
import _snapshots


ADMISSION = ContextVar('testpilot_ready_admission', default=None)
QUEUE_DEADLINE = ContextVar('testpilot_ready_queue_deadline', default=None)
ROOT_MIDDLE = b'\xe1' + b'\x81' * 7
MIN_VERSION = '8.3.3'
_WINDOW = re.compile(r'^(?:MainFrame|HomePage|SecondaryFrame)\[[^\]]+\]$')


def timeout_value(arguments):
    value = arguments.get('timeout')
    return 30.0 if value is None else value


def public_error(action, arguments):
    if action == 'wait_client_ready':
        value = timeout_value(arguments)
        if type(value) not in (int, float) or not 0 < value <= 3600:
            return failure('invalid_timeout', 'timeout must be a positive number up to 3600 seconds.')
    return None


def failure(code, message, *, stage=None, client=None, recovered=None, **extra):
    result = dict(ok=False, ready=False, code=code, error=message, **extra)
    if stage is not None:
        result['stage'] = stage
    if client is not None:
        state = _connections.protocol_status(client)
        result.update(connected=state['connected'], pending_replies=state['pending_replies'])
    if recovered is not None:
        result['recovered_replies'] = recovered
    return result


def expired_queue():
    return failure('connection_ready_timeout', 'The readiness check expired before acquiring the connection.', stage='queue')


def busy_queue(**details):
    return failure('connection_busy', 'The connection is busy. Check list_connections and retry.', stage='queue', **details)


def connection_failure(exc):
    return failure(exc.code, str(exc), stage='queue', **exc.details)


@dataclass(frozen=True)
class Admission:
    pool: object
    entry: object
    state: dict
    client: object
    socket: object
    epoch: int

    def verify(self):
        current = self.state.get('client')
        if self.entry is not None and (self.entry.interrupting or self.entry.disconnect_cleanup is not None):
            return reconnect(self.client, 'queue', 0)
        if current is not self.client:
            return failure('connection_changed', 'The connection was replaced while waiting. Retry explicitly.', stage='queue')
        if not _connections.client_connected(current):
            return reconnect(current, 'queue', 0)
        if current.s is not self.socket or getattr(current, '_transport_epoch', 0) != self.epoch:
            return failure('connection_changed', 'The transport was replaced while waiting. Retry explicitly.', stage='queue')
        return None


def capture_admission(pool, connection_id=None):
    # This is deliberately one nonblocking attempt, including on the MCP
    # event loop. No desktop inspection, native calls or other locks here.
    if not pool.lock.acquire(blocking=False):
        raise _connections.ConnectionError('connection_busy', 'The connection registry is busy. Retry.')
    try:
        if connection_id is not None:
            entry = pool.entries.get(connection_id)
            if entry is None:
                raise _connections.ConnectionError('connection_not_found', 'Unknown connection_id. Use list_connections.')
        else:
            choices = [entry for entry in pool.entries.values() if not entry.starting and entry.state.get('client') is not None]
            if len(choices) > 1:
                raise _connections.ConnectionError('connection_required', 'Several connections are available. Supply connection_id.')
            if choices:
                entry = choices[0]
            elif any(entry.starting for entry in pool.entries.values()):
                raise _connections.ConnectionError('connection_busy', 'The client is still starting. Use list_connections.')
            elif pool.entries:
                raise _connections.ConnectionError('not_connected', 'Connect to a test client first.')
            else:
                entry = None
        if entry is not None and (entry.starting or entry.disconnect_cleanup is not None):
            raise _connections.ConnectionError('connection_busy', 'The connection is still starting or disconnecting.',
                                               connection_id=entry.id)
        state = pool.legacy_state() if entry is None else entry.state
        client = state.get('client')
        if client is None:
            raise _connections.ConnectionError('not_connected', 'Connect to a test client first.')
        if not _connections.client_connected(client) or getattr(client, '_pending_uncertain', False):
            status = _connections.protocol_status(client)
            raise _connections.ConnectionError('connection_reconnect_required', 'The transport is closed or uncertain. Reconnect explicitly.',
                connected=status['connected'], pending_replies=status['pending_replies'], reconnect_required=True,
                suggested_action='connect')
        return Admission(pool, entry, state, client, getattr(client, 's', None), getattr(client, '_transport_epoch', 0))
    finally:
        pool.lock.release()


@contextmanager
def admitted(witness, queue_deadline=None):
    a = ADMISSION.set(witness)
    q = QUEUE_DEADLINE.set(queue_deadline)
    try:
        yield
    finally:
        QUEUE_DEADLINE.reset(q)
        ADMISSION.reset(a)


def queue_limit(pool, deadline):
    existing = QUEUE_DEADLINE.get()
    return min(deadline, existing if existing is not None else time.monotonic() + pool.wait_timeout)


def with_connection(witness, deadline, invoke):
    pool, entry = witness.pool, witness.entry
    end = queue_limit(pool, deadline)
    remaining = end - time.monotonic()
    if remaining <= 0:
        return expired_queue() if end == deadline else busy_queue()
    try:
        with pool.use(entry, action='wait_client_ready', timeout=remaining, queue_deadline=end):
            if time.monotonic() >= end:
                return expired_queue() if end == deadline else busy_queue()
            if (changed := witness.verify()) is not None:
                return changed
            result = invoke()
        if isinstance(result, dict) and result.get('ok'):
            if witness.verify() is not None:
                result = reconnect(witness.client, 'probe', result.get('recovered_replies', 0))
            elif time.monotonic() >= deadline:
                result = timed_out(witness.client, 'probe', result.get('recovered_replies', 0))
            if entry is not None:
                result['connection_id'] = entry.id
        return result
    except _connections.ConnectionError as exc:
        if exc.code == 'connection_busy' and 'queue_timeout' in exc.details and end == deadline:
            return expired_queue()
        return connection_failure(exc)


def supported(runtime, client):
    return runtime._ver_tuple(runtime._conn_ver(client)) >= runtime._ver_tuple(MIN_VERSION)


def root_reply(raw):
    """Return a definite native result, or None for an uncorrelated frame."""
    exception = tc1c.decode_exception_message(raw)
    if exception is not None:
        return dict(ok=False, platform_error=exception)
    status = tc1c.decode_operation_status(raw, G.GET_CHILD_OBJECTS, expected_receiver=None)
    if status is None or tc1c.result_end(raw) < 0:
        return None
    if status:
        return dict(ok=False, status_code=status, platform_error=str(tc1c.OperationError(status, None)))
    try:
        objects = _form_observation.decode_structure(raw, None)
    except (_snapshots.Failure, ValueError, TypeError, IndexError):
        return None
    return {'ok': any(_WINDOW.fullmatch(obj['key']) for obj in objects)}


def probe(client, timeout):
    return client.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=ROOT_MIDDLE,
                           timeout=timeout, decode_values=False, reply_validator=root_reply)['verdict']


@contextmanager
def transport_budget(client, deadline, *, defer_cleanup=False):
    old = client._io_deadline
    client._io_deadline = deadline if old is None else min(old, deadline)
    token = tc1c.DEFER_TRANSPORT_CLEANUP.set(True) if defer_cleanup else None
    try:
        yield client._io_deadline
    finally:
        client._io_deadline = old
        if token is not None:
            tc1c.DEFER_TRANSPORT_CLEANUP.reset(token)


def reconnect(client, stage, recovered):
    return failure('connection_reconnect_required', 'The transport is closed or its reply state is uncertain. '
                   'Reconnect explicitly before continuing.', stage=stage, client=client, recovered=recovered,
                   reconnect_required=True, suggested_action='connect')


def timed_out(client, stage, recovered):
    message = ('The previous native reply has not been recovered within the timeout.' if stage == 'pending_reply'
               else 'The application check did not complete within the timeout.')
    return failure('connection_ready_timeout', message, stage=stage, client=client, recovered=recovered,
                   reconnect_required=False, suggested_action='wait_client_ready')


def logical_pending(client, *, allow_callback=False, recording_owner=None):
    data = vars(client)
    pending = data.get('_service_pending')
    if data.get('_html_file_picker_pending') or data.get('_html_desktop_lease'):
        return 'select_html_file' if data.get('_html_file_picker_pending') else 'previous operation'
    if pending:
        # Only the existing action-response callback may accept a native late
        # reply on behalf of the same pending object. It must not send/commit.
        owner = data.get('_pending_reply_owner')
        callback = (allow_callback and client._pending == 1 and client.known_pending()
                    and isinstance(owner, tuple) and len(owner) == 2 and owner[0] is pending
                    and owner[1] is client._pending_replies[0] and pending.get('action_pending')
                    and data.get('_pending_reply_callback') is not None)
        if not callback:
            return ('select_html_file' if pending.get('file_request') else 'click_html_point' if pending.get('point_request')
                    else {'code': 'execute_code', 'query': 'execute_query', 'metadata': 'get_metadata'}.get(pending.get('mode'), 'previous operation'))
    recording_callback = (allow_callback and recording_owner is not None and
                          data.get('_pending_reply_owner') is recording_owner and client._pending == 1)
    if data.get('_file_dialog_queue') == 'pending' and not recording_callback:
        return 'clear_file_dialog_result'
    if data.get('_pending_reply_callback') is not None and not (pending or recording_callback):
        return 'previous operation'
    return None


def previous_operation(client, action, recovered):
    return failure('previous_operation_pending', 'Retrieve or finish the previous operation before checking readiness. '
                   'No new application command was sent.', stage='pending_reply', client=client,
                   recovered=recovered, suggested_action=action)


def wait(runtime, client, deadline, *, mask=None):
    if client is not None and vars(client).get('_ui_action_unsettled'):
        return failure('ui_action_unsettled','A previous action pair is unresolved; do not send a new command.',
                       stage='pending_reply',client=client,reconnect_required=True,suggested_action='connect')
    witness = ADMISSION.get()
    if not _connections.client_connected(client):
        return reconnect(client, 'probe', 0)
    sock, epoch = client.s, getattr(client, '_transport_epoch', 0)
    if getattr(client, '_pending_uncertain', False) or not client.known_pending():
        return reconnect(client, 'pending_reply', 0)
    if not supported(runtime, client):
        return {**runtime._version_refusal('tc_wait_client_ready', MIN_VERSION, runtime._conn_ver(client)),
                'ready': False, 'stage': 'probe'}
    recovered = 0
    stage = 'pending_reply' if client._pending else 'probe'
    state = runtime._state.data()
    transition = state.get('rec_transition')
    recording_owner = None
    if (state.get('rec_draft') is not None and transition is not None and
            state.get('client') is client and state.get('rec_owner_stamp') ==
            runtime._scenario_recording.owner_stamp(client)):
        recording_owner = transition['token']
    with transport_budget(client, deadline, defer_cleanup=True) as end:
        try:
            if (pending := logical_pending(client, allow_callback=True,recording_owner=recording_owner)) is not None:
                return previous_operation(client, pending, recovered)
            if client._pending:
                recovered = len(client.drain_pending(end, require_known=True))
            if (pending := logical_pending(client)) is not None:
                return previous_operation(client, pending, recovered)
            if time.monotonic() >= end:
                return timed_out(client, stage, recovered)
            if not _connections.client_connected(client) or client.s is not sock or client._transport_epoch != epoch:
                return reconnect(client, stage, recovered)
            stage = 'probe'
            result = probe(client, end - time.monotonic())
            # A complete frame may have been buffered before the deadline,
            # but decoding/validation may itself have consumed the budget.
            if (not _connections.client_connected(client) or client.s is not sock or client._transport_epoch != epoch
                    or witness is not None and witness.state.get('client') is not client
                    or witness is not None and witness.entry is not None and (
                        witness.entry.interrupting or witness.entry.disconnect_cleanup is not None)
                    or client._pending_uncertain or client._pending):
                return reconnect(client, stage, recovered)
            if time.monotonic() >= end:
                return timed_out(client, stage, recovered)
            if not result['ok']:
                details = {}
                if 'status_code' in result:
                    details['status_code'] = result['status_code']
                    details['platform_error'] = str(tc1c.OperationError(result['status_code'], None))
                elif result.get('platform_error') and mask is not None:
                    details['platform_error'] = mask.text(result['platform_error'])
                # A standalone native exception can echo arbitrary startup
                # credentials; after capture is discarded we no longer have
                # the corresponding secrets. Do not publish unverified text.
                return failure('connection_not_ready', 'The application did not report an accessible window. '
                               'Wait again or inspect the client startup/dialog.', stage=stage, client=client, recovered=recovered,
                               reconnect_required=False, **details)
            return dict(ok=True, ready=True, connected=True, pending_replies=0, recovered_replies=recovered)
        except TimeoutError as exc:
            recovered += getattr(exc, 'recovered_replies', 0)
            if not _connections.client_connected(client):
                return reconnect(client, stage, recovered)
            return timed_out(client, stage, recovered)
        except (OSError, RuntimeError) as exc:
            recovered += getattr(exc, 'recovered_replies', 0)
            return reconnect(client, stage, recovered)


def wait_startup(client, owner, deadline):
    """Repeat definite startup refusals, never an unresolved request."""
    last = {}
    with transport_budget(client, deadline) as end:
        while time.monotonic() < end and owner.poll() is None:
            result = None
            try:
                interval = min(end, time.monotonic() + .5)
                if client._pending:
                    receipts = client.drain_pending(interval, require_known=True)
                    if len(receipts) != 1 or receipts[0][0].validator is not root_reply:
                        raise tc1c.UncertainReply('The outstanding reply is not the startup probe.')
                    result = receipts[0][1]
                else:
                    result = probe(client, interval - time.monotonic())
            except TimeoutError:
                continue  # The same native reply, not another probe.
            if result is not None:
                last = result
                if result['ok'] and time.monotonic() < end and owner.poll() is None and _connections.client_connected(client):
                    return result
                time.sleep(max(0, min(.25, end - time.monotonic())))
    return {**last, 'ok': False}
