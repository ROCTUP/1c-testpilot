"""One bounded, sequential operation for multiple native row transitions."""
from contextlib import contextmanager
from contextvars import ContextVar
import functools
import inspect
import time
from typing import Annotated

from pydantic import Field, StrictInt
import guids as G
import tc1c


ACTIONS = {'goto_next_row': (G.GOTO_NEXT_ROW, 'next_row'),
           'goto_previous_row': (G.GOTO_PREVIOUS_ROW, 'prev_row')}
Steps = Annotated[StrictInt, Field(ge=1, le=10000)] | None
CURRENT = ContextVar('row_navigation', default=None)
TIMEOUT = 180.0


def public_error(action, arguments):
    value = arguments.get('steps')
    if action in ACTIONS and value is not None and (type(value) is not int or not 1 <= value <= 10000):
        return dict(ok=False, code='invalid_steps', error='steps must be an integer from 1 to 10000.')


def multi(action, arguments):
    value = arguments.get('steps')
    return action in ACTIONS and type(value) is int and 1 < value <= 10000


def zero(action, arguments, result, stage='check_target'):
    if not multi(action, arguments):
        return result
    return dict(result, ok=False, steps_requested=arguments['steps'], steps_executed=0,
                stage=stage, changed=None)


def expired_queue(action, arguments):
    return zero(action, arguments, dict(ok=False, code='row_navigation_timeout',
                error='The row navigation expired in the queue.'), stage='queue')


class Refusal(Exception):
    def __init__(self, code, message, **details):
        self.result = dict(ok=False, code=code, error=message, **details)
        super().__init__(message)


def unavailable(message):
    return Refusal('row_navigation_state_unavailable', message, suggested_action='get_active_window')


def lost_target():
    return Refusal('ref_unavailable', 'The original table or its owning form is no longer available. Find it again.',
                   suggested_action='find_objects')


def _same_address(left, right):
    return bool(left and right and left.get('key') == right.get('key') and left.get('handle')
                and right.get('handle') and left['handle'].lower() == right['handle'].lower())


class Series:
    def __init__(self, S, action, arguments):
        self.action, self.arguments = action, arguments
        self.client = S._state.get('client')
        self.socket = getattr(self.client, 's', None)
        self.session = getattr(self.client, 'sess', None)
        deadlines = [time.monotonic() + TIMEOUT, S._html_dom.DEADLINE.get(),
                     getattr(self.client, '_io_deadline', None)]
        self.deadline = min(d for d in deadlines if d is not None)
        self.requested, self.executed = arguments['steps'], 0
        self.stage, self.failed_step = 'check_target', None
        self.key, self.handle = arguments.get('key'), arguments.get('handle')
        self.original_ref = arguments.get('ref')
        self.admission_ok = False
        self.target_current = False
        self.awaiting_move = self.outcome_unknown = self.started_action = False
        self.recording_incomplete = False
        self.chain = None
        self.nodes = {}
        self.observed = None
        self.before = self.after = None

    def transport(self, S):
        c = self.client
        if (c is None or S._state.get('client') is not c or getattr(c, 's', None) is not self.socket
                or getattr(c, 'sess', None) != self.session or not S._connections.client_connected(c)):
            raise ConnectionError('The original test-client connection is unavailable.')
        tc1c.check_composition(c)

    def admission(self, S):
        if self.client is None:
            raise Refusal('not_connected', 'Connect to or launch a test client first.')
        c = self.client
        if any(S._blocked_by_version(a, c) for a in ('get_active_window', 'get_child_objects')):
            raise unavailable('This platform cannot verify the active window and table identity for steps > 1.')
        self.transport(S)
        self.admission_ok = True

    def capture_allowed(self, S):
        if (not self.admission_ok or not (self.started_action or self.target_current)
                or vars(self.client).get('_service_pending') or self.outcome_unknown):
            return False
        try:
            self.transport(S)
        except (OSError, RuntimeError, ValueError):
            return False
        return time.monotonic() < self.deadline

    def result(self, result):
        result = dict(result, steps_requested=self.requested, steps_executed=self.executed)
        if self.key is not None:
            result.setdefault('target', self.key)
        if result.get('ok') is not True:
            result.update(ok=False, stage=self.stage, changed=None)
            if self.failed_step is not None:
                result['failed_step'] = self.failed_step
            if self.outcome_unknown:
                result['outcome_unknown'] = True
            if self.key is not None and not self.target_current:
                result.setdefault('target_check', 'unknown')
            if self.observed is not None or self.arguments.get('column') is not None:
                result.update(value_before=self.before, value_after=None)
        else:
            result['target_check'] = 'present'
            result['changed'] = self.before != self.after if self.before is not None and self.after is not None else None
            if self.arguments.get('column') is not None:
                result.update(value_before=self.before, value_after=self.after)
        if self.observed is not None:
            result['observed'] = self.observed
        if self.recording_incomplete:
            result['recording_complete'] = False
        return result

    def failure(self, S, exc):
        if isinstance(exc, Refusal):
            detail = exc.result
        elif isinstance(exc, (tc1c.OperationError, tc1c.ConnectionFailure)):
            detail = exc.result()
            if isinstance(exc, tc1c.OperationError) and exc.status in (7, 8) and isinstance(exc.key, str):
                # A later native refusal invalidates an earlier observation of
                # that address (including optional diagnostics for ancestors).
                self.nodes = {k: v for k, v in self.nodes.items()
                              if k != exc.key and not k.startswith(exc.key + '.')}
            if (isinstance(exc, tc1c.ConnectionFailure) or exc.status in (7, 8) and isinstance(exc.key, str)
                    and isinstance(self.key, str) and (self.key == exc.key or self.key.startswith(exc.key + '.'))):
                self.target_current = False
        elif isinstance(exc, S._code_execution.Failure):
            detail = exc.result
        elif isinstance(exc, S._ActionRefusal):
            detail = exc.details
        elif isinstance(exc, (S._refs.RefError, S._connections.ConnectionError, S._snapshots.Failure)):
            detail = dict(ok=False, code=exc.code, error=str(exc), **getattr(exc, 'details', {}))
        elif isinstance(exc, S._batches.Failure):
            detail = dict(ok=False, **S._batches.error(exc))
        elif isinstance(exc, TimeoutError):
            self.target_current = False
            detail = dict(ok=False, code='row_navigation_timeout', error='The row navigation timed out.',
                          suggested_action='list_connections')
        elif isinstance(exc, OSError):
            self.target_current = False
            detail = dict(ok=False, code='row_navigation_interrupted', error='The test-client reply or connection is unresolved.',
                          suggested_action='list_connections')
        elif isinstance(exc, S._screenshots.CaptureError):
            detail = dict(ok=False, code=exc.code, error=str(exc))
        else:
            detail = dict(ok=False, code='row_navigation_state_unavailable', error=str(exc))
        return self.result(detail)

    def _existing_ref(self, S, key, obj):
        registry = getattr(self.client, '_object_handles', None)
        if not isinstance(registry, S._refs.Registry) or not obj or not obj.get('handle'):
            return None
        entry = registry._entries.get(key)
        return entry[0] if entry and entry[1] == obj['handle'] else None

    def present(self, S, result):
        """Never mint a live ref from a historical table address or diagnostic."""
        out = dict(result)
        if self.target_current:
            try:
                self.transport(S)
            except (OSError, RuntimeError, ValueError):
                self.target_current = False
                out['target_check'] = 'unknown'
        target = out.pop('target', None)
        if target is None or target == self.key:
            if self.original_ref is not None:
                out['target'] = self.original_ref
                if not self.target_current:
                    out['reference_status'] = 'historical'
        else:
            obj = self.nodes.get(target)
            ref = self._existing_ref(S, target, obj)
            if ref is not None:
                out['target'] = ref
            else:
                out['reference_status'] = 'unavailable'
                out.setdefault('suggested_action', 'find_objects')
                if obj is not None:
                    out['target_name'] = obj.get('name')
        page = out.get('page')
        if isinstance(page, dict):
            ref = self._existing_ref(S, page.get('key'), page)
            out['page'] = {k: v for k, v in page.items() if k not in ('key', 'handle')}
            if ref is not None:
                out['page']['ref'] = ref
            else:
                out['page']['reference_status'] = 'unavailable'
                out['suggested_action'] = 'find_objects'
        return out


@contextmanager
def admitted(S, action, arguments):
    """Begin after connection admission and before *any* native preflight."""
    current = CURRENT.get()
    if current is not None:
        yield current
        return
    state = Series(S, action, arguments)
    token = CURRENT.set(state)
    strict = tc1c.STRICT_COMPOSITION.set(True)
    deadline = S._html_dom.DEADLINE.set(state.deadline)
    c = state.client
    previous = getattr(c, '_io_deadline', None)
    try:
        if c is not None:
            c._io_deadline = state.deadline
        with S._refs.observation(c):
            yield state
    finally:
        if c is not None:
            c._io_deadline = previous
        S._html_dom.DEADLINE.reset(deadline)
        tc1c.STRICT_COMPOSITION.reset(strict)
        CURRENT.reset(token)


def wrap(S, fn, action):
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        arguments = sig.bind(*args, **kwargs).arguments
        invalid = public_error(action, arguments)
        if invalid is not None:
            return invalid
        if not multi(action, arguments):
            return fn(*args, **kwargs)
        with admitted(S, action, arguments) as state:
            state.key, state.handle = arguments.get('key'), arguments.get('handle')
            try:
                state.admission(S)
                try:
                    tc1c.validate_address(state.key, state.handle)
                except ValueError as exc:
                    raise Refusal('invalid_arguments', 'Use the original table address returned by discovery.', target_check='invalid') from exc
                if not state.handle:
                    raise lost_target()
                return state.result(fn(*args, **kwargs))
            except (Refusal, tc1c.OperationError, OSError, RuntimeError, S._refs.RefError,
                    S._batches.Failure, S._screenshots.CaptureError, ValueError) as exc:
                return state.failure(S, exc)
    return wrapped


def _find_child(S, c, parent, key):
    return next((obj for obj in S._batches.strict_children(S, c, parent) if obj.get('key') == key), None)


def _path(S, key):
    parts = []
    while key:
        parts.append(key)
        key = S._collection_parent(key)
    return list(reversed(parts))


def _form_closed(S, c, form):
    if not form:
        return False
    window = S._collection_parent(form)
    if not window:
        return False
    return (_find_child(S, c, None, window) is None or _find_child(S, c, window, form) is None)


def _pending(S, c, state, form, *, recognize_moved_loss=False):
    """Release tracked input only on positive evidence, not a permissive None."""
    areas = getattr(c, '_pending_area_edits', ())
    for key in tuple(areas):
        owner = S._batches.native_owner(S, key)
        if owner == form['key'] or not _form_closed(S, c, owner):
            raise Refusal('input_pending', 'Finish or cancel the existing document edit before moving rows.')
    pending = getattr(c, '_pending_text_input', None)
    choice = getattr(c, '_pending_text_choice', None)
    if not pending:
        if choice:
            raise Refusal('input_state_unavailable', 'The previous field choice could not be verified.')
    elif getattr(c, '_pending_text_owner', None):
        if not S._batches.native_pending_closed(S, c):
            raise Refusal('input_state_unavailable', 'Finish or cancel the input in its original form before moving rows.')
        S._batches.clear_pending(c)
    else:
        saved = getattr(c, '_pending_text_value', None)
        owner = S._batches.owner(S, pending)
        if owner != form['key'] and _form_closed(S, c, owner):
            S._batches.clear_pending(c)
        else:
            if (owner != form['key'] or not saved or saved.get('key') != pending
                    or not saved.get('handle') or not isinstance(saved.get('text'), str)
                    or not all(S._guid_available(c, guid) for guid in
                               (G.FORM_GET_CURRENT_ITEM, G.GET_EDIT_TEXT, G.GET_PROPERTY))):
                raise Refusal('input_state_unavailable', 'The pending field input could not be verified.', target=pending)
            obj = S._ref_live_object(c, pending)
            if not _same_address(obj, saved):
                raise Refusal('input_state_unavailable', 'The original pending field could not be identified.', target=pending)
            state.nodes[pending] = obj
            current = S._input_current(c, form)
            if current is None:
                raise Refusal('input_state_unavailable', 'The current form editor could not be identified.', target=pending)
            accepted = S._pending_input_value(c, pending, saved['handle'], G.GET_PROPERTY)
            expected = saved['text']

            def equivalent(value):
                return value is not None and (value == expected or S._numeric_equivalent(expected, value))

            # A completed, positively identified choice may accept a display
            # value different from the text originally typed into the field.
            selected = (choice and choice.get('key') == pending and choice.get('baseline') is saved
                        and choice.get('selected') and choice.get('handle') == saved['handle']
                        and choice.get('origin') == state.chain[0]['key'] and choice.get('window'))
            if selected and _find_child(S, c, None, choice['window']) is None and accepted:
                buffer = S._pending_input_value(c, pending, saved['handle'], G.GET_EDIT_TEXT)
                if buffer == accepted:
                    S._batches.clear_pending(c)
                    pending = None
            if pending and current != pending and equivalent(accepted):
                S._batches.clear_pending(c)
                pending = None
            if recognize_moved_loss and pending and current != pending and accepted is not None:
                # A moved focus is not evidence that the old buffer was
                # accepted. Preserve the original witness on loss.
                buffer = S._pending_input_value(c, pending, saved['handle'], G.GET_EDIT_TEXT)
                if buffer is not None and not (equivalent(buffer) or equivalent(accepted)):
                    raise Refusal('pending_input_changed', 'The entered text changed before input was completed. Enter it again or cancel input.',
                                  target=pending, expected_text=expected, edit_text=buffer, data_presentation=accepted)
            if pending and current == pending:
                buffer = S._pending_input_value(c, pending, saved['handle'], G.GET_EDIT_TEXT)
                if buffer is not None and accepted is not None and not (equivalent(buffer) or equivalent(accepted)):
                    raise Refusal('pending_input_changed', 'The entered text changed before input was completed. Enter it again or cancel input.',
                                  target=pending, expected_text=expected, edit_text=buffer, data_presentation=accepted)
                if equivalent(buffer) or equivalent(accepted):
                    raise Refusal('input_pending', 'Finish or cancel the pending field input before moving rows.', target=pending)
            if pending:
                raise Refusal('input_state_unavailable',
                              'Finish or cancel the pending field input before moving rows.', target=pending)
    for key in tuple(areas):
        S._clear_pending_area_edit(c, key)


def _guard(S, state):
    c, key, handle = state.client, state.key, state.handle
    state.target_current = False
    state.nodes = {}
    state.transport(S)
    path = _path(S, key)
    if not path or S._key_class(key) != 'Table' or not handle:
        raise lost_target()
    form_key = next((k for k in path[1:] if S._key_class(k) in ('ManagedForm', 'UnmanagedForm')), None)
    if not form_key or S._collection_parent(form_key) != path[0]:
        raise unavailable('Could not establish the table\'s owning work window and form.')
    active = S._window(c, native_fallback=False)
    if active.get('ok') is not True or not active.get('key'):
        raise unavailable('The active work window could not be identified.')
    if active['key'] != path[0]:
        raise Refusal('window_changed', 'The table is not in the active window. Inspect the active window before continuing.',
                      active_window_title=active.get('title'), active_window_class=active.get('class'),
                      suggested_action='get_active_window')
    nodes = []
    parent = None
    for index, item in enumerate(path):
        obj = _find_child(S, c, parent, item)
        if not obj or not obj.get('handle') or obj.get('class') != S._key_class(item):
            raise lost_target()
        if state.chain is not None and not _same_address(obj, state.chain[index]):
            raise lost_target()
        nodes.append(obj)
        state.nodes[item] = obj
        parent = item
    if not _same_address(nodes[-1], {'key': key, 'handle': handle}):
        raise lost_target()
    if state.chain is None:
        state.chain = nodes
    error = S._table_page_error(c, key, strict=True, objects=state.nodes)
    if error:
        raise Refusal(error['code'], error['error'], **{k: v for k, v in error.items() if k not in ('ok', 'code', 'error')})
    for guid, prop, code in ((G.CURRENT_VISIBLE, 'visible', 'target_hidden'),
                             (G.CURRENT_ENABLE, 'enabled', 'target_disabled')):
        if S._guid_available(c, guid):
            value = S._cell_flag(c, guid, key, handle)
            if value is False:
                raise Refusal(code, f'The original table is not {prop}.')
            if value is not True:
                raise unavailable(f'The table property {prop} could not be verified.')
    _pending(S, c, state, state.nodes[form_key])
    state.transport(S)
    state.target_current = True


def _column(S, state, column):
    if column is None or column == '':
        return None
    column = S._as_index(column)
    matches = []
    error = S._column_error(state.client, state.key, column, resolved=matches)
    if error:
        raise Refusal(error['code'], error['error'], **{k: v for k, v in error.items() if k not in ('ok', 'code', 'error')})
    # The native numeric index cannot be proved from the order of discovered
    # columns. Do not compare possibly different columns by index.
    return matches[0] if S.READBACK and len(matches) == 1 and matches[0].get('handle') else None


def _read_cell(S, state, column):
    c = state.client
    if not S._guid_available(c, G.GET_CELL_TEXT):
        return None
    try:
        reply = c.send_cmd(G.GET_CELL_TEXT, state.key, kind='read', middle=tc1c.mk_cell(column['name']), handle=state.handle)
    except tc1c.OperationError as exc:
        if exc.status not in (10, 11, 12, 13, 17):
            raise
        return None
    recognized, text = tc1c.decode_cell_text(reply['raw']) if reply.get('ok') else (False, None)
    return (text if text is not None else '') if recognized else None


def run(S, c, key, handle, column, toggle_selection):
    state = CURRENT.get()
    guid, direction = ACTIONS[state.action]
    state.key, state.handle = key, handle
    result = dict(ok=True, target=key, action=direction)
    try:
        with S._batches.observations(c):
            _guard(S, state)
            state.stage = 'observe_before'
            observed = _column(S, state, column)
            if observed is not None:
                state.observed = dict(kind='cell_text', column=observed['name'])
                state.before = _read_cell(S, state, observed)
                state.transport(S)
        for step in range(1, state.requested + 1):
            state.stage, state.failed_step = 'move', step
            if step > 1:
                with S._batches.observations(c):
                    _guard(S, state)
            state.transport(S)
            state.started_action = True
            state.target_current = False

            def sending(client, method, target, kind):
                if client is c and method == guid and target == key and kind == 'read':
                    state.awaiting_move = True

            observer = tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(), sending))
            try:
                reply = c.send_cmd(guid, key, kind='read', middle=b'\xe2' if toggle_selection else S.RS, handle=handle)
            except (tc1c.OperationError, tc1c.CommandNotSentTimeout):
                state.awaiting_move = False
                raise
            finally:
                tc1c.COMMAND_OBSERVERS.reset(observer)
            state.awaiting_move = False
            if reply.get('ok') is not True:
                raise Refusal('client_operation_rejected', '1C refused the row navigation command.')
            state.executed += 1
        state.stage, state.failed_step = 'verify_after', None
        with S._batches.observations(c):
            _guard(S, state)
            if observed is not None:
                # Re-identify that named column after the series; do not infer
                # that a replacement with the same caption is the old editor.
                matches = []
                error = S._column_error(c, key, observed['name'], resolved=matches)
                if not error and len(matches) == 1 and _same_address(matches[0], observed):
                    actual = matches[0]
                    state.after = _read_cell(S, state, actual)
            state.transport(S)
        if not S.READBACK:
            result['readback'] = 'off'
    except (Refusal, tc1c.OperationError, OSError, RuntimeError, S._refs.RefError, S._snapshots.Failure,
            S._batches.Failure, S._screenshots.CaptureError) as exc:
        state.outcome_unknown = state.awaiting_move
        if state.outcome_unknown and S._state.get('rec_active') and getattr(c, '_track', None) is not None:
            S._state.setdefault('rec_native_errors', []).append(state.action)
            state.recording_incomplete = True
        result = state.failure(S, exc)
    result = state.result(result)
    if result.get('ok') and result.get('changed') is False:
        result.update(suggested_action='read_rows',
                      message='Equal cell text does not establish a row boundary. Use read_rows to check the table contents and count.')
    if state.started_action:
        S._rec_note(state.action, key, result.get('observed'), result.get('changed'))
    return result
