"""Compare confirmed field values and passive message lists around a public action."""
from collections import Counter, OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from heapq import nsmallest
import math
import threading
import time
from typing import Annotated, Literal

from pydantic import Field

import guids as G
import tc1c
import _check_observation as native
import _checks
from _collection import _key_name_class
import _find_pages
import _refs
import _snapshot_delivery
import _snapshots


CHANGES = frozenset({'click', 'select_value', 'select_values', 'input_text', 'clear', 'set_check', 'set_fields'})
WAIT_ACTIONS = CHANGES | {'click_html_element', 'set_html_value'}
READS = {'get_text': 'text', 'get_data_presentation': 'presentation', 'read_fields': None}
ObserveChanges = Annotated[list[Literal['fields', 'messages']], Field(min_length=1, max_length=2)]
_PROPERTIES = {'text': G.GET_DISPLAYED_TEXT, 'presentation': G.GET_PROPERTY}
_CURRENT = ContextVar('action_observation', default=None)
_REQUEST = ContextVar('action_observation_request', default=None)
_ELEMENT = ContextVar('action_observation_element', default=None)
_REQUESTS = {}
_REQUEST_LOCK = threading.Lock()


def public_error(action, args):
    modes = args.get('observe_changes')
    supported = isinstance(action, str) and action in CHANGES
    if modes is not None and (not supported or type(modes) is not list
            or not 1 <= len(modes) <= 2 or any(type(m) is not str or m not in ('fields', 'messages') for m in modes)
            or len(modes) != len(set(modes))):
        return dict(ok=False, code='invalid_arguments',
                    error='observe_changes must list fields, messages, or both once, on a supported field action.')
    wait = args.get('diagnostics_wait')
    if wait is not None and (not isinstance(action, str) or action not in WAIT_ACTIONS):
        return dict(ok=False, code='invalid_arguments', error='diagnostics_wait is unavailable for this action.')
    if wait is not None and supported and (action != 'click' or modes is not None):
        if type(wait) not in (int, float) or not 0 <= wait <= 60 or not math.isfinite(wait):
            return dict(ok=False, code='invalid_arguments', error='diagnostics_wait must be a number from 0 to 60 seconds.')
        if action != 'click' and 'messages' not in (modes or ()):
            return dict(ok=False, code='invalid_arguments', error='diagnostics_wait requires observe_changes with messages.')
    return None


@contextmanager
def request(reader):
    cancelled = threading.Event()
    with _REQUEST_LOCK:
        _REQUESTS.setdefault(reader, set()).add(cancelled)
    token = _REQUEST.set(cancelled)
    try:
        yield
    finally:
        cancelled.set()
        _REQUEST.reset(token)
        with _REQUEST_LOCK:
            requests = _REQUESTS[reader]
            requests.remove(cancelled)
            if not requests:
                del _REQUESTS[reader]


def close_reader(reader):
    with _REQUEST_LOCK:
        for request_cancelled in _REQUESTS.get(reader, ()):
            request_cancelled.set()


@contextmanager
def element(obj, lineage):
    token = _ELEMENT.set((obj, lineage))
    try:
        yield
    finally:
        _ELEMENT.reset(token)


@dataclass(frozen=True)
class Value:
    key: str
    handle: str
    form: str
    name: str
    prop: str
    text: str
    lineage: tuple = ()
    checked: int = 0


class History:
    """Retained by the connection, with ownership split by public reader."""
    def __init__(self):
        self.limit = _refs.LIMIT
        self.byte_limit = _snapshots.positive_env('TC1C_SNAPSHOT_MEMORY_MB', '128') * 1024**2
        self.entries = OrderedDict()
        self.readers = {}
        self.limited = set()
        self.size = 0
        self.order = 0
        self.lock = threading.RLock()

    def owner(self, reader):
        with self.lock:
            return self.readers.setdefault(reader, object())

    def remove(self, slot):
        value, size = self.entries.pop(slot)
        self.size -= size
        return value

    def save(self, reader, owner, values, cancelled):
        with self.lock:
            if self.readers.get(reader) is not owner or cancelled is not None and cancelled.is_set():
                return
            for value in values:
                slot = reader, value.key
                size = _snapshots.deep_size((value.key, value.handle, value.form, value.name, value.prop,
                                              value.text, value.lineage, reader)) + 256
                if slot in self.entries:
                    self.remove(slot)
                if size > self.byte_limit:
                    self.limited.add(reader)
                    continue
                while len(self.entries) >= self.limit or self.size + size > self.byte_limit:
                    old = next(iter(self.entries))
                    self.remove(old)
                    self.limited.add(old[0])
                self.entries[slot] = value, size
                self.size += size

    def candidates(self, reader, form, targets, names, limit):
        with self.lock:
            count = 0

            def matching():
                nonlocal count
                for (owner, key), (value, _) in reversed(self.entries.items()):
                    if owner == reader and value.form == form and key not in targets and value.name not in names:
                        count += 1
                        yield value

            values = nsmallest(limit, matching(), key=lambda value: value.checked)
            return values, count - len(values), reader in self.limited

    def contains(self, reader, value):
        with self.lock:
            entry = self.entries.get((reader, value.key))
            return entry is not None and entry[0] is value

    def checked(self, reader, owner, value, actual, cancelled):
        with self.lock:
            if (self.readers.get(reader) is not owner or not self.contains(reader, value)
                    or cancelled is not None and cancelled.is_set()):
                return
            self.order += 1
            if actual is None:
                size = self.entries[(reader, value.key)][1]
                self.entries[(reader, value.key)] = replace(value, checked=self.order), size
            else:
                self.save(reader, owner, [replace(value, text=actual, checked=self.order)], cancelled)

    def drop_reader(self, reader):
        with self.lock:
            self.readers.pop(reader, None)
            self.limited.discard(reader)
            for slot in tuple(self.entries):
                if slot[0] == reader:
                    self.remove(slot)

    def drop_address(self, root):
        with self.lock:
            for slot in tuple(self.entries):
                if slot[1] == root or slot[1].startswith(root + '.'):
                    self.remove(slot)
            call = self.in_progress()
            if call is not None:
                call.retire(lambda value: value.key == root or value.key.startswith(root + '.'))

    def in_progress(self):
        call = _CURRENT.get()
        return call if call is not None and call.history is self else None

    def relevant(self, root):
        with self.lock:
            call = self.in_progress()
            return (any(root is None or value.key.startswith(root + '.') for value, _ in self.entries.values())
                    or call is not None and call.wants_structure(root))

    def observe_structure(self, rows, *, root=None, complete=False, recursive=True):
        with self.lock:
            entries = [(slot, value) for slot, (value, _) in self.entries.items()
                       if root is None or value.key.startswith(root + '.')]
            call = self.in_progress()
            values = [value for _, value in entries]
            if call is not None:
                if complete:
                    call.observe_types(rows)
                values.extend(value for value in call.evidence() if root is None or value.key.startswith(root + '.'))
            if not values:
                return
            keys = {key for value in values for key, _ in value.lineage}
            keys.update(value.key for value in values)
            changed = _find_pages.contradiction(rows, keys, root=root, complete=complete, recursive=recursive)

            def retired(value):
                return changed(value.key, value.handle) or any(changed(k, h) for k, h in value.lineage)

            for slot, value in entries:
                if retired(value):
                    self.remove(slot)
            if call is not None:
                call.retire(retired)


def history(client):
    registry = _refs.for_client(client)
    state = getattr(registry, '_action_history', None)
    if state is None:
        state = registry._action_history = History()
    return state


def drop_reader(client, reader):
    state = getattr(getattr(client, '_object_handles', None), '_action_history', None)
    if state is not None:
        state.drop_reader(reader)


def drop_address(client, key):
    state = getattr(getattr(client, '_object_handles', None), '_action_history', None)
    if state is not None:
        state.drop_address(key)


def capture_allowed(initial, client):
    if client is None or client is not initial:
        return False
    try:
        _checks.pending(client)
    except _checks.Failure:
        return False
    scope = tc1c.UI_COMPOSITION.get()
    return scope is None or scope.pair is None and not scope.unknown


def summary(diagnostic):
    """Keep compact receipts when a sequence cannot deliver diagnostic details."""
    out = {k: diagnostic[k] for k in ('status', 'code', 'timed_out', 'message_changes_status') if k in diagnostic}
    out['details_omitted'] = True
    for k in ('messages', 'added_messages'):
        if k in diagnostic:
            out[k + '_count'] = len(diagnostic[k]) if diagnostic[k] is not None else None
    if fields := diagnostic.get('fields'):
        out['fields'] = {k: fields[k] for k in ('status', 'code', 'checked', 'compared_to', 'omitted_count',
                                                'history_limited') if k in fields}
        out['fields'].update(change_count=len(fields['changes']), unavailable_count=len(fields['unavailable']))
    return out


def current(client, action=None, key=None):
    call = _CURRENT.get()
    if (call is not None and client is call.client and (action is None or action == call.action)
            and (key is None or key == call.args.get('key'))):
        return call
    return None


def prepare(client, action):
    """Capture the original panel before an admitted action can skip its write."""
    call = current(client, action)
    if call is not None and 'messages' in call.modes:
        call.before_command(client, 'action')


def scalar(client, key, handle, prop, text, *, raw=None, kind=None):
    """Retain the native property that actually produced the returned string."""
    call = current(client)
    if call is None or call.history is None or prop not in _PROPERTIES or not handle:
        return
    call.scalar(key, handle, prop, text, raw, kind)


def written_value(client, action, obj, *, text=None, presentation=None):
    call = current(client, action)
    if call is not None:
        value = call.confirmed(obj['key'], obj['handle'], presentation=presentation, text=text)
        if value is not None:
            call.writes[obj['key']] = value
        else:
            call.writes.pop(obj['key'], None)


def additions(before, after):
    remaining = Counter(before)
    added = []
    for text in after:
        if remaining[text]:
            remaining[text] -= 1
        else:
            added.append(text)
    return added


class Unavailable(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Observation:
    def __init__(self, S, client, action, args, reader, invocation):
        self.S, self.client, self.action, self.args = S, client, action, args
        self.reader = reader
        self.cancelled = _REQUEST.get()
        self.socket = getattr(client, 's', None)
        self.epoch = getattr(client, '_transport_epoch', None)
        self.session = getattr(client, 'sess', None)
        self.deadline = getattr(client, '_io_deadline', None)
        if action in ('select_value', 'select_values') and type(args.get('timeout')) in (int, float):
            operation_end = time.monotonic() + args['timeout']
            self.deadline = min(self.deadline, operation_end) if self.deadline is not None else operation_end
        self.invocation = invocation
        self.modes = args.get('observe_changes') or ()
        self.history = history(client) if (reader is not None and (action != 'click' or 'fields' in self.modes)
                                          and not (self.cancelled is not None and self.cancelled.is_set())) else None
        self.owner = self.history.owner(reader) if self.history is not None else None
        self.values = {}
        self.writes = {}
        self.types = {}
        self.baseline = None
        self.window = None
        self.window_handle = None
        self.messages_finished = False
        self.failure_panel = None
        self.effect = False
        self.started = False
        self.action_attempted = False
        self.abort = None
        self.targets = {args['key']} if args.get('key') and action != 'click' else set()
        self.names = set()
        self.form = S._batches.owner(S, args.get('key'))
        if action == 'set_fields':
            entries = args.get('entries') or ()
            self.targets = {ent['key'] for ent in entries if 'key' in ent}
            self.names = {ent['name'] for ent in entries if 'name' in ent}
            owners = {S._batches.owner(S, key) for key in self.targets}
            if self.form is not None:
                owners.add(self.form)
            self.form = next(iter(owners)) if len(owners) == 1 else None
        else:
            self.entries = list(args.get('targets') or ()) if action == 'read_fields' else ()
            self.targets.update(entry['key'] for entry in self.entries)
        self.fields, self.omitted, self.limited = [], 0, False
        if self.history is not None and self.form and 'fields' in self.modes:
            self.fields, self.omitted, self.limited = self.history.candidates(
                self.reader, self.form, self.targets, self.names, 100)
        self.watched = {value.key for value in self.fields}

    def same_transport(self):
        c = self.client
        return (self.S._state.get('client') is c and self.socket is not None and getattr(c, 's', None) is self.socket
                and getattr(c, '_transport_epoch', None) == self.epoch and getattr(c, 'sess', None) == self.session)

    def socket_unresolved(self):
        c = self.client
        return (not self.same_transport() or getattr(c, '_pending', 0) or getattr(c, '_pending_uncertain', False)
                or getattr(c, '_interrupted', False) or vars(c).get('_ui_action_unsettled'))

    def transport_unresolved(self):
        scope = tc1c.UI_COMPOSITION.get()
        return self.socket_unresolved() or scope is not None and (scope.pair is not None or scope.unknown)

    def time_limit(self):
        return min((end for end in (self.deadline, getattr(self.client, '_io_deadline', None)) if end is not None),
                   default=float('inf'))

    def guard(self, *, before=True):
        if self.transport_unresolved():
            raise Unavailable('connection_reply_pending', 'The previous response is unresolved. Inspect the connection.')
        if self.cancelled is not None and self.cancelled.is_set():
            raise Unavailable('diagnostics_cancelled', 'The request was cancelled.')
        self.S._checks.pending(self.client)
        if before and time.monotonic() >= self.time_limit():
            raise Unavailable('diagnostics_deadline_expired', 'The time for an additional read has expired.')
        if getattr(self.client, '_selection_type_session', None):
            raise Unavailable('choice_type_pending', 'Continue the pending type selection before reading observations.')

    @contextmanager
    def passive(self):
        self.guard()
        c = self.client
        track = getattr(c, '_track', None)
        strict = tc1c.STRICT_COMPOSITION.set(True)
        c._track = None
        try:
            yield
            self.guard(before=False)
        finally:
            c._track = track
            tc1c.STRICT_COMPOSITION.reset(strict)

    def read(self, guid, key, middle, handle=None):
        if not self.S._guid_available(self.client, guid):
            raise Unavailable('unsupported_platform_version', 'This observation requires a read unavailable on this version.')
        c = self.client
        if key and self.S._code_execution.protected(c, key):
            raise Unavailable('service_form_protected', 'The observation address belongs to the Testpilot service.')
        with self.passive():
            return c.send_cmd(guid, key, kind='read', middle=middle, handle=handle)

    def scalar(self, key, handle, prop, text, raw, kind):
        S, c = self.S, self.client
        form = S._batches.owner(S, key) if S._key_class(key) == 'EditField' and not S._table_owner(key) else None
        if not form or (self.action not in ('set_fields', 'read_fields') and key not in self.targets and key not in self.watched):
            return
        slot = key, handle, prop
        self.values.pop(slot, None)
        if not isinstance(text, str):
            return
        nodes = _refs.observed(c) or {}
        known = nodes.get(key, {})
        registry = _refs.for_client(c)
        witness = _ELEMENT.get()
        if witness is not None and (witness[0].get('key'), witness[0].get('handle')) != (key, handle):
            witness = None
        kind = self.types.get((key, handle), kind)
        if kind is None and known.get('handle') == handle:
            kind = known.get('type')
        if kind is None and witness is not None:
            kind = witness[0].get('type')
        if kind is None:
            kind = registry.field_type(key, handle)
        if kind not in S._batches.SCALAR_KINDS:
            return
        if raw is not None:
            try:
                confirmed_kind = self.types.get((key, handle)) if not text else kind
                if native.scalar(raw, _PROPERTIES[prop], key, confirmed_kind) != text:
                    return
            except (_checks.Failure, ValueError, UnicodeError, IndexError):
                return
        lineage = registry._lineage.get(key, ()) if registry._entries.get(key, (None, None))[1] == handle else ()
        ancestors = _find_pages.path(key)[:-1]
        if S._form_observation.expected_handle(key) == handle:
            lineage = tuple((k, h) for k in ancestors if (h := S._form_observation.expected_handle(k))) or lineage
        if witness is not None:
            lineage = witness[1] or lineage
        if known.get('handle') == handle:
            lineage = tuple((k, nodes[k]['handle']) for k in ancestors
                            if k in nodes and nodes[k].get('handle')) or lineage
        if self.action == 'set_fields' and self.args.get('key') == form and self.args.get('handle'):
            known_ancestors = dict(lineage)
            known_ancestors[form] = self.args['handle']
            lineage = tuple(known_ancestors.items())
        self.values[slot] = Value(key, handle, form, _key_name_class(key)[0], prop, text, lineage)

    def evidence(self):
        yield from self.values.values()
        yield from self.writes.values()

    def wants_structure(self, root):
        if root is None:
            return bool(self.targets or self.watched or self.names)
        if self.names and self.form and (self.form == root or self.form.startswith(root + '.') or root.startswith(self.form + '.')):
            return True
        prefix = root + '.'
        return any(key.startswith(prefix) for key in self.targets | self.watched)

    def observe_types(self, rows):
        for obj in rows:
            key = obj.get('key')
            if not key or not obj.get('handle') or not obj.get('type'):
                continue
            if (key in self.targets or key in self.watched or self.form and obj.get('name') in self.names
                    and key.startswith(self.form + '.')):
                self.types[key, obj['handle']] = obj['type']

    def retire(self, predicate):
        for receipts in (self.values, self.writes):
            for slot, value in tuple(receipts.items()):
                if predicate(value):
                    del receipts[slot]

    def confirmed(self, key, handle, **values):
        for prop in ('presentation', 'text'):
            receipt = self.values.get((key, handle, prop))
            if receipt is not None and isinstance(values.get(prop), str) and receipt.text == values[prop]:
                return receipt
        return None

    def remember(self, result):
        if self.history is None or not self.same_transport():
            return
        action, args = self.action, self.args
        key, handle = args.get('key'), args.get('handle')
        values = []
        if action == 'read_fields':
            for item in result.get('results', ()):
                index = item.get('index')
                if isinstance(index, int) and 0 <= index < len(self.entries):
                    entry = self.entries[index]
                    value = self.confirmed(entry['key'], entry.get('handle'), **item.get('values', {}))
                    if value is not None:
                        values.append(value)
        elif action == 'set_fields' and result.get('ok') is True:
            values = self.writes.values()
        elif result.get('ok') is True:
            if action in READS:
                prop = READS[action]
                values = [self.confirmed(key, handle, **{prop: result.get(prop)})]
            elif action == 'input_text' and args.get('finish', True) and result.get('committed') is True:
                values = [self.confirmed(key, handle, presentation=result.get('data_presentation', args.get('text')))]
            elif action == 'select_value' and result.get('selected') is True and result.get('verified') is True:
                values = [self.confirmed(key, handle, presentation=result.get('presentation'))]
            elif action == 'select_values' and result.get('verified') is True:
                values = [self.writes.get(key)]
            elif action in ('clear', 'set_check') and (args.get('checked') is None or result.get('verified') is True):
                after = result.get('value_after')
                values = [self.confirmed(key, handle, text=after,
                                         presentation=after if action == 'set_check' and args.get('checked') is None else None)]
        self.history.save(self.reader, self.owner, (value for value in values if value is not None), self.cancelled)

    def active_window(self, *, native_fallback=False):
        reply = self.read(G.GET_ACTIVE_WINDOW, None, self.S.RC)
        obj = native.descriptor(reply['raw'], G.GET_ACTIVE_WINDOW, None)
        with self.passive():
            window = self.S._window_from_reply(self.client, reply, native_fallback=native_fallback)
        if obj is None or obj['key'] != window.get('key'):
            return window, None
        return window, obj.get('handle')

    def read_messages(self, key):
        reply = self.read(G.GET_USER_MESSAGE_TEXTS, key, self.S.RC)
        return tc1c.decode_user_messages(reply['raw'], expected_receiver=key)

    def prepare_messages(self):
        if getattr(self.client, '_selection_type_session', None):
            return None
        try:
            state = self.invocation.state if self.invocation is not None else None
            if state is not None:
                from _ui_dialogs import known
                if known(state):
                    return None
                window = state[1] or {}
                handle = window.get('handle')
                window = dict(window, addressable=bool(handle))
            else:
                window, handle = self.active_window()
            owner = self.S._collection_parent(self.form) if self.form else window.get('key')
            if not handle or owner != window.get('key') or not window.get('addressable'):
                return None
            self.window, self.window_handle = owner, handle
            self.baseline = self.read_messages(owner)
        except (Unavailable, _checks.Failure, tc1c.OperationError, OSError, RuntimeError) as exc:
            if self.transport_unresolved():
                return self.before_failed(exc)
        return None

    def before_failed(self, exc):
        fail = error(exc)
        return dict(ok=False, changes_started=False, **fail,
                    diagnostics=dict(status='failed', messages=None, added_messages=None,
                                     message_changes_status='unavailable', **fail))

    def before_command(self, client, kind):
        if client is not self.client:
            return
        if self.abort is not None:
            raise Unavailable(self.abort['code'], self.abort['error'])
        if self.socket_unresolved():
            exc = Unavailable('connection_reply_pending', 'The previous response is unresolved. Inspect the connection.')
            if not self.action_attempted:
                self.abort = self.before_failed(exc)
            raise exc
        if not self.started and 'messages' in self.modes and kind in ('action', 'commit'):
            self.started = True
            self.abort = self.prepare_messages()
            if self.abort is not None:
                raise Unavailable(self.abort['code'], self.abort['error'])

    def match_window(self, window, handle):
        if self.window is None and window.get('addressable') and handle:
            owner = self.S._collection_parent(self.form) if self.form else window.get('key')
            if owner == window.get('key'):
                self.window, self.window_handle = owner, handle
        return bool(self.window and self.window == window.get('key') and handle == self.window_handle)

    def message_changes(self, diagnostic):
        diagnostic['added_messages'] = None
        if diagnostic.get('code') in ('active_window_changed', 'window_changed'):
            diagnostic['message_changes_status'] = 'window_changed'
        elif diagnostic['messages'] is None:
            diagnostic['message_changes_status'] = 'unavailable'
        elif self.baseline is None:
            diagnostic['message_changes_status'] = 'baseline_unavailable'
        else:
            added = additions(self.baseline, diagnostic['messages'])
            diagnostic.update(added_messages=added, message_changes_status='added' if added else 'no_additions')
        return bool(diagnostic['added_messages'] if self.baseline is not None else diagnostic['messages'])

    def read_value(self, value, parents):
        S = self.S
        tc1c.validate_address(value.key, value.handle)
        guid = _PROPERTIES[value.prop]
        reply = self.read(guid, value.key, S.RC if value.prop == 'presentation' else S.RS, value.handle)
        raw = reply['raw']
        kind = self.types.get((value.key, value.handle))
        if kind is not None:
            if kind not in S._batches.SCALAR_KINDS:
                raise Unavailable('unsupported_element_type', 'The original receiver is no longer a scalar field.')
            return native.scalar(raw, guid, value.key, kind)
        try:
            return native.scalar(raw, guid, value.key, None)
        except _checks.Failure:
            empty = (b'\x81\x81\x81\xe0\x4b\x53\x81\x20' if value.prop == 'presentation' else b'\x81\x81\x81\xe1')
            if native.body(raw, guid, value.key) != empty:
                raise
        parent = S._collection_parent(value.key)
        if parent not in parents:
            response = self.read(G.GET_CHILD_OBJECTS, parent, S.CHILD_MIDDLE)
            rows = S._form_observation.decode_structure(response['raw'], parent)
            parents[parent] = {obj['key']: obj for obj in rows}
        obj = parents[parent].get(value.key)
        if not obj or obj.get('handle') != value.handle:
            raise Unavailable('target_unavailable', 'The original field is no longer available.')
        return native.scalar(raw, guid, value.key, obj.get('type'))

    def compare_fields(self):
        result = dict(status='read', compared_to='last_observed', checked=0, changes=[], unavailable=[])
        if not self.form:
            return dict(result, status='unavailable', code='form_unavailable')
        if self.history is None:
            return dict(result, status='no_observations')
        if self.limited:
            result['history_limited'] = True
        if not self.fields:
            return dict(result, status='unavailable' if self.limited else 'no_observations')
        budget = self.S._element_observation.ReadBudget(self.client, 2, 24)
        token = tc1c.READ_BUDGETS.set((*tc1c.READ_BUDGETS.get(), budget.sending))
        parents = {}
        updates = []
        try:
            for index, value in enumerate(self.fields):
                unresolved = self.transport_unresolved()
                expired = time.monotonic() >= self.time_limit()
                if unresolved or expired or budget.remaining == 0 or time.monotonic() >= budget.end:
                    self.omitted += len(self.fields) - index
                    result['code'] = ('connection_reply_pending' if unresolved else
                                      'diagnostics_deadline_expired' if expired else 'resource_limit')
                    break
                try:
                    if not self.history.contains(self.reader, value):
                        raise Unavailable('field_observation_unavailable', 'The earlier field observation is no longer valid.')
                    observed = self.values.get((value.key, value.handle, value.prop)) if self.effect else None
                    actual = observed.text if observed is not None else self.read_value(value, parents)
                except (Unavailable, _checks.Failure, _snapshots.Failure, tc1c.OperationError,
                        OSError, RuntimeError, ValueError) as exc:
                    detail = error(exc)
                    result['unavailable'].append(dict(name=value.name, **detail))
                    if detail['code'] == 'target_unavailable' and (
                            isinstance(exc, Unavailable) or isinstance(exc, tc1c.OperationError) and exc.correlated):
                        self.history.drop_address(value.key)
                    updates.append((value, None))
                    continue
                result['checked'] += 1
                if value.text != actual:
                    result['changes'].append(dict(name=value.name, property=value.prop, before=value.text, after=actual))
                updates.append((value, actual))
        finally:
            tc1c.READ_BUDGETS.reset(token)
        if self.same_transport():
            for value, actual in updates:
                self.history.checked(self.reader, self.owner, value, actual, self.cancelled)
        if self.omitted:
            result['omitted_count'] = self.omitted
        if self.omitted or result['unavailable'] or self.limited:
            result['status'] = 'partial' if result['checked'] else 'unavailable'
        return result

    def complete(self, result):
        if not isinstance(result, dict):
            return result
        chain_unconfirmed = False
        if self.invocation is not None:
            from _ui_sequences import _unconfirmed
            chain_unconfirmed = _unconfirmed(self.action, self.args, result)
        if self.modes and not chain_unconfirmed and (result.get('ok') is True or self.effect):
            diag = result.setdefault('diagnostics', {})
            if 'messages' in self.modes and not self.messages_finished:
                diag.update(self.S._action_diagnostics.collect(self.S, self.client, True,
                             self.args.get('diagnostics_wait') if self.args.get('diagnostics_wait') is not None else 2.0,
                             comparison=self)['diagnostics'])
            if 'fields' in self.modes:
                diag['fields'] = self.compare_fields()
        self.remember(result)
        if self.modes and self.transport_unresolved():
            result['diagnostics_connection_unavailable'] = True
        return result

    def observe_reply(self, client, method, key, kind, middle, reply):
        if client is self.client and kind in ('action', 'commit'):
            self.values.clear()
            self.types.clear()
            if kind == 'commit' and reply.get('ok'):
                self.effect = True

    def observe_send(self, client, method, key, kind):
        if client is self.client and kind in ('action', 'commit'):
            self.action_attempted = True


def error(exc):
    if hasattr(exc, 'result') and callable(exc.result):
        result = exc.result()
        return dict(code=result.get('code', 'diagnostics_read_failed'), error=result.get('error', str(exc)))
    return dict(code=getattr(exc, 'code', 'diagnostics_read_failed'), error=str(exc))


def run(S, client, action, args, operation, *, invocation=None):
    modes = args.get('observe_changes')
    reader = _snapshot_delivery.reader()
    if reader == _snapshot_delivery.LOCAL_READER:
        reader = None
    if (client is None or action not in READS and action not in CHANGES
            or not modes and (reader is None or action == 'click') or _CURRENT.get() is not None
            or S._blocked_by_version(action, client)):
        return operation()
    call = Observation(S, client, action, args, reader, invocation)
    token = _CURRENT.set(call)
    watch = tc1c.REPLY_OBSERVERS.set((*tc1c.REPLY_OBSERVERS.get(), call.observe_reply)) if action in CHANGES else None
    before = tc1c.ACTION_PREFLIGHT.set(call.before_command) if modes else None
    sending = tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(), call.observe_send)) if modes else None
    try:
        try:
            result = operation()
        except Exception:
            if call.abort is None:
                raise
            result = call.abort
        return call.complete(call.abort or result)
    finally:
        if sending is not None:
            tc1c.COMMAND_OBSERVERS.reset(sending)
        if before is not None:
            tc1c.ACTION_PREFLIGHT.reset(before)
        if watch is not None:
            tc1c.REPLY_OBSERVERS.reset(watch)
        _CURRENT.reset(token)
