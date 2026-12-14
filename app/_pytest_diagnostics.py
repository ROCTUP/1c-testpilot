"""Bounded observations of the client that belonged to a failed pytest phase."""
from contextlib import contextmanager, ExitStack
import time

import _diagnostic_reads as reads
import _form_details
import _screenshots
import tc1c


def phase_deadline():
    return time.monotonic() + _screenshots.CAPTURE_TIMEOUT


def unavailable(code, message):
    return dict(ok=False, code=code, error=message)


def describe_failure(exc):
    code = getattr(exc, 'code', None)
    if isinstance(exc, (TimeoutError, tc1c.CommandNotSentTimeout)):
        code = 'diagnostic_timeout'
    if isinstance(exc, reads.Failure):
        return exc.result()
    if isinstance(exc, tc1c.OperationError):
        return exc.result()
    return unavailable(code or 'diagnostic_failed', str(exc) or type(exc).__name__)


@contextmanager
def _client_lease(client, expected, deadline):
    if expected is None:
        reads.fail('no_owned_connection', 'There was no connected Testpilot client for this test.')
    reads.acquire(client._lock, deadline)
    try:
        if client._closed:
            reads.fail('connection_changed', 'The client used by this test has closed.')
        with reads.lease(client._runtime.pool, 'pytest_diagnostics', deadline, expected=expected) as owner:
            yield owner
            owner.verify()
    finally:
        client._lock.release()


def screenshot(client, expected, deadline):
    try:
        with _client_lease(client, expected, deadline) as owner:
            picture = _screenshots.capture(owner.client, deadline=deadline)
    except Exception as exc:
        return None, describe_failure(exc)
    return picture, None


@contextmanager
def _passive(runtime, client, owner):
    wire = owner.client
    previous_deadline, previous_track = wire._io_deadline, wire._track
    deadline = owner.deadline if previous_deadline is None else min(owner.deadline, previous_deadline)

    def admit(target=None):
        reads.check_deadline(deadline)
        if (target is not None and target is not wire) or not owner.native_owner():
            reads.fail('connection_changed', 'The selected connection changed during diagnostics.')
        reads.passive_state(wire)

    admit()
    with ExitStack() as stack:
        for variable, value in (
            (runtime._execution, client._runtime),
            (runtime._native_window_fallback, False),
            (tc1c.READ_BUDGETS, (*tc1c.READ_BUDGETS.get(), admit)),
            (tc1c.STRICT_COMPOSITION, True),
            (tc1c.DEFER_TRANSPORT_CLEANUP, True),
        ):
            stack.callback(variable.reset, variable.set(value))
        stack.enter_context(runtime._state.bind(owner.state))
        stack.enter_context(_form_details.suppress())
        wire._io_deadline, wire._track = deadline, None
        try:
            yield admit
        finally:
            wire._io_deadline, wire._track = previous_deadline, previous_track


def _read(admit, operation):
    try:
        admit()
        return operation()
    except Exception as exc:
        return describe_failure(exc)


def _messages(runtime, wire):
    window = runtime._window(wire, native_fallback=False)
    if not window.get('key'):
        return unavailable('active_window_unavailable', '1C did not provide a key for the active window.')
    return runtime.tc_get_user_message_texts(key=window['key'], open_if_closed=False)


def read(client, expected, deadline):
    # Import the runtime only when a test uses a client.
    import _runtime as runtime

    fields = ('current_error', 'user_messages', 'context')
    try:
        with _client_lease(client, expected, deadline) as owner, _passive(runtime, client, owner) as admit:
            if runtime._vt(runtime._conn_ver(owner.client)) < (8, 3, 3):
                reads.fail('unsupported_platform_version', 'These diagnostic reads require 1C 8.3.3 or later.')
            return dict(
                current_error=_read(admit, runtime.tc_get_current_error),
                user_messages=_read(admit, lambda: _messages(runtime, owner.client)),
                context=_read(admit, lambda: runtime._form_context.run_stateless(
                    runtime, result_mode='full', include_tables=False, save_as_snapshot=False,
                    read_profile='field_values', visible_only=True, include_commands=False)),
            )
    except Exception as exc:
        return dict.fromkeys(fields, describe_failure(exc))
