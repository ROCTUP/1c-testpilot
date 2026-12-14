"""Bounded, passive diagnostics on the selected test-client connection."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import html
import json
import re
import threading
import time
import uuid
import weakref

import guids as G
import tc1c
import _code_execution as E
import _connections
import _refs
import _snapshot_delivery
import _snapshots


ACTIONS = {'get_event_log': 'tc_app', 'get_report_job': 'tc_form', 'wait_report_job': 'tc_form'}
FEATURES = {'get_event_log': 'event_log', 'get_report_job': 'report_jobs', 'wait_report_job': 'report_jobs'}
CAPABILITIES = frozenset(FEATURES.values())
PURPOSE = 'diagnostic_read'
MIN_VERSION = '8.3.8'
DEADLINE = ContextVar('diagnostic_deadline', default=None)
CANCEL = ContextVar('diagnostic_cancel', default=None)
LINEAGE = ContextVar('diagnostic_lineage', default=())
CURRENT = ContextVar('diagnostic_reader', default=None)
ADMISSION = ContextVar('diagnostic_admission', default=None)


class Failure(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), **self.details)


def fail(code, message, **details):
    raise Failure(code, message, **details)


def unsupported_parameters(extra, message):
    names=sorted(extra)
    fail('invalid_arguments',message,invalid_parameters=[name[:64] for name in names[:10]],
         invalid_parameter_count=len(names),
         invalid_parameters_truncated=len(names)>10 or any(len(name)>64 for name in names[:10]))


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def stamp(client):
    return (getattr(client, '_transport_epoch', 0), id(getattr(client, 's', None)),
            getattr(client, '_html_response_epoch', 0))


def remaining(deadline):
    return max(0., deadline - time.monotonic())


def check_deadline(deadline):
    event = CANCEL.get()
    if event is not None and event.is_set():
        fail('diagnostic_cancelled', 'The diagnostic request was cancelled.')
    if remaining(deadline) <= 0:
        fail('diagnostic_timeout', 'The diagnostic deadline expired.')


@contextmanager
def deadline_for(timeout):
    old = DEADLINE.get()
    end = time.monotonic() + timeout
    if old is not None:
        end = min(end, old)
    token = DEADLINE.set(end)
    try:
        yield end
    finally:
        DEADLINE.reset(token)


def finite(value, name, maximum=3600):
    if type(value) not in (int, float) or not 0 < value <= maximum:
        fail('invalid_arguments', f'{name} must be a positive number up to {maximum}.')
    return value


def iso_date(value, *, upper=False):
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2})?', value):
        fail('invalid_arguments', 'Use YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS in server time.')
    try:
        date = datetime.fromisoformat(value)
        if date.year < 2:
            raise ValueError
        if len(value) == 10 and upper:
            date = date.replace(hour=23, minute=59, second=59)
        return date.isoformat(timespec='seconds')
    except ValueError:
        fail('invalid_arguments', 'The date is not valid.')


def uuid_text(value):
    if not isinstance(value, str):
        fail('invalid_arguments', 'job_id must be the UUID observed for this report form.')
    try:
        result = str(uuid.UUID(value))
        if result != value.lower() or not uuid.UUID(result).int:
            raise ValueError
        return result
    except ValueError:
        fail('invalid_arguments', 'job_id must be the UUID observed for this report form.')


def validate(action, arguments, mode):
    args = {k: v for k, v in arguments.items() if k != 'action'}
    if 'connection_id' in args and args['connection_id'] is not None:
        if not isinstance(args['connection_id'], str) or not args['connection_id']:
            fail('invalid_arguments', 'connection_id must be a connection identifier.')
    if action == 'get_event_log':
        import _event_log
        return _event_log.validate(args)
    allowed = {'connection_id', 'job_id', 'timeout', 'max_response_bytes'}
    allowed.update({'ref'} if mode == 'id' else {'key', 'handle'})
    allowed.add('interval' if action == 'wait_report_job' else 'include_job_session')
    if set(args) - allowed:
        unsupported_parameters(set(args)-allowed,'Unsupported report-job parameter.')
    address = 'ref' if mode == 'id' else 'key'
    if not isinstance(args.get(address), str) or not args[address]:
        fail('invalid_arguments', 'Supply the address of a ManagedForm, not a window or document field.')
    if mode != 'id':
        if not isinstance(args.get('handle'), str) or not args['handle']:
            fail('invalid_arguments', 'Use the original form key and handle.')
        try:
            tc1c.validate_address(args['key'], args['handle'])
        except ValueError:
            fail('invalid_arguments', 'Use the original form key and handle.')
    if args.get('job_id') is not None:
        args['job_id'] = uuid_text(args['job_id'])
    args['timeout'] = finite(args.get('timeout', 120 if action == 'wait_report_job' else 30), 'timeout')
    if action == 'wait_report_job':
        args['interval'] = finite(args.get('interval', .5), 'interval')
    else:
        if type(args.get('include_job_session', False)) is not bool:
            fail('invalid_arguments', 'include_job_session must be a boolean.')
        args.setdefault('include_job_session', False)
    args['max_response_bytes'] = response_limit(args.get('max_response_bytes', 65536))
    return args


def response_limit(value):
    if type(value) is not int or not 4096 <= value <= 1048576:
        fail('invalid_arguments', 'max_response_bytes must be an integer from 4096 to 1048576.')
    return value


def public_error(action, arguments, mode):
    if action in ACTIONS:
        try:
            validate(action, arguments, mode)
        except Failure as exc:
            return exc.result()
    return None


def supported(S, client, feature=None):
    version = getattr(client, 'platform_version', None) or getattr(client, 'DEFAULT_VER', '')
    if S._ver_tuple(version) < S._ver_tuple(MIN_VERSION):
        return False
    service = vars(client).get('_testpilot_service') or {}
    return feature is None or (feature in service.get('capabilities', ()) and bool(service.get('html_instance')))


def acquire(lock, deadline, *, final=False):
    # Cancellation and bounded admission even while waiting for a registry lock.
    while True:
        if final:
            if lock.acquire(blocking=False):
                return True
            if remaining(deadline) <= 0:
                return False
        else:
            check_deadline(deadline)
        if lock.acquire(timeout=min(.05, remaining(deadline))):
            return True


class Lease:
    def __init__(self, pool, entry, client, deadline, state=None):
        self.pool, self.entry, self.client, self.deadline = pool, entry, client, deadline
        self.state = state if state is not None else entry.state if entry is not None else pool.legacy_state()
        self.stamp = stamp(client)
        self.helper_origin = None

    def native_owner(self):
        return (self.state.get('client') is self.client and stamp(self.client) == self.stamp
                and _connections.client_connected(self.client))

    def verify(self):
        if not self.native_owner():
            fail('connection_changed', 'The selected connection changed during diagnostics.')
        if self.entry is None:
            return
        if not acquire(self.pool.lock, self.deadline, final=True):
            fail('connection_busy', 'The connection owner could not be confirmed within the deadline.')
        try:
            if not acquire(self.entry.transition, self.deadline, final=True):
                fail('connection_busy', 'The connection is changing.')
            try:
                if (self.pool.entries.get(self.entry.id) is not self.entry
                        or self.entry.disconnect_cleanup is not None or not self.native_owner()
                        or getattr(self.entry,'_passive_lease',None) is not self):
                    fail('connection_changed', 'The selected connection changed during diagnostics.')
            finally:
                self.entry.transition.release()
        finally:
            self.pool.lock.release()


@contextmanager
def lease(pool, action, deadline, *, connection_id=None, refs=(), expected=None, legacy_state=None, diagnostic=False):
    """Pin one transport before the queue. Never run another owner's cleanup."""
    acquire(pool.lock, deadline)
    try:
        entry = pool.select(connection_id, refs)
        state = entry.state if entry is not None else legacy_state if legacy_state is not None else pool.legacy_state()
        client = state.get('client')
        if client is None or not _connections.client_connected(client):
            fail('not_connected', 'Connect to a test client first.')
        owner = Lease(pool, entry, client, deadline, state)
        if expected is not None and (entry, client, owner.stamp) != expected[:3]:
            fail('connection_changed', 'The prepared connection changed.')
        if diagnostic:
            owner.helper_origin=E.form_property_origin(client,vars(client).get('_testpilot_service'))
            if expected is not None and len(expected)==4 and owner.helper_origin!=expected[3]:
                fail('helper_not_ready','The diagnostic helper changed before admission. Retry the request.')
    finally:
        pool.lock.release()
    lock = entry.lock if entry is not None else pool.legacy_lock
    queue_end = min(deadline, time.monotonic()+pool.wait_timeout)
    previous = None
    entered = False
    try:
        while not entered:
            check_deadline(queue_end)
            acquire(pool.lock, queue_end)
            locked = lock.acquire(blocking=False)
            try:
                if not locked:
                    continue
                if entry is not None:
                    if not entry.transition.acquire(blocking=False):
                        continue
                    try:
                        if (pool.entries.get(entry.id) is not entry or entry.disconnect_cleanup is not None
                                or entry.starting or not owner.native_owner()):
                            fail('connection_changed', 'The selected connection changed before diagnostics.')
                        if diagnostic and E.form_property_origin(client,vars(client).get('_testpilot_service'))!=owner.helper_origin:
                            fail('helper_not_ready','The diagnostic helper changed in the connection queue.')
                        previous = entry.active
                        if previous is not None:
                            fail('connection_busy', 'Another operation owns this connection.')
                        entry._passive_lease = owner
                        entry.active = (action, time.monotonic())
                        entered = True
                    finally:
                        entry.transition.release()
                elif owner.native_owner():
                    if diagnostic and E.form_property_origin(client,vars(client).get('_testpilot_service'))!=owner.helper_origin:
                        fail('helper_not_ready','The diagnostic helper changed in the connection queue.')
                    entered = True
                else:
                    fail('connection_changed', 'The selected connection changed before diagnostics.')
            finally:
                pool.lock.release()
                if locked and not entered:
                    lock.release()
                if not entered:
                    # Never hold the registry while waiting for a connection.
                    event = CANCEL.get()
                    pause = min(.02, remaining(queue_end))
                    event.wait(pause) if event is not None else time.sleep(pause)
        with pool.state.bind(state):
            yield owner
    finally:
        if entered:
            if entry is not None:
                # The marker remains until the next admitted operation. A
                # racing force_disconnect must own its deferred cleanup even
                # between clearing active and releasing the RLock.
                entry.active = previous
            lock.release()
            if entry is not None and entry.transition.acquire(blocking=False):
                try:
                    if getattr(entry, '_passive_lease', None) is owner:
                        entry._passive_lease = None
                finally:
                    entry.transition.release()


def capture(pool, args, *, diagnostic=True):
    """Pin before the caller enters a worker or the local Client queue."""
    if not pool.lock.acquire(blocking=False):
        fail('connection_busy', 'The connection registry is busy.')
    try:
        entry = pool.select(args.get('connection_id'), [args['ref']] if args.get('ref') else ())
        c = entry.state.get('client') if entry is not None else pool.legacy_state().get('client')
        if c is None or not _connections.client_connected(c):
            fail('not_connected', 'Connect to a test client first.')
        transport=(entry,c,stamp(c))
        return (*transport,E.form_property_origin(c,vars(c).get('_testpilot_service'))) if diagnostic else transport
    finally:
        pool.lock.release()


def passive_state(client, *, allow_diagnostic=False, text=False):
    data = vars(client)
    if data.get('_ui_action_unsettled') or tc1c.UI_COMPOSITION.get() is not None:
        fail('ui_action_unsettled', 'A previous UI action is unresolved. Reconnect explicitly.')
    if data.get('_pending_uncertain') or data.get('_interrupted'):
        fail('connection_reconnect_required', 'The connection reply state is uncertain. Reconnect explicitly.')
    private = data.get('_service_pending')
    if not (allow_diagnostic and private and private.get('purpose') == PURPOSE):
        if (data.get('_pending') or data.get('_pending_replies') or data.get('_pending_reply_owner')
                or data.get('_pending_reply_callback')):
            fail('connection_not_ready', 'A previous native reply is unresolved. Recover the original operation first.')
        if private:
            fail('execution_pending', 'The helper has an unresolved request. Finish that operation first.')
    if data.get('_html_file_picker_pending') or data.get('_html_desktop_lease') or data.get('_file_dialog_queue') == 'pending':
        fail('execution_pending', 'Finish the preceding UI operation before diagnostics.')
    if text and any(data.get(k) is not None for k in ('_pending_text_input', '_pending_text_value',
            '_pending_text_choice', '_selection_type_session', '_list_settings_editor')):
        fail('pending_input', 'Finish or explicitly cancel the pending text input before using the helper.')


class Store:
    """Immutable bounded evidence, scoped to reader, connection and helper."""
    def __init__(self):
        self.limit = _snapshots.positive_env('TC1C_SNAPSHOT_LIMIT', '100')
        self.budget = _snapshots.positive_env('TC1C_SNAPSHOT_MEMORY_MB', '128')*1024**2
        self.entries = OrderedDict()
        self.lock = threading.RLock()
        self.size = 0
        self.pins = {}

    @contextmanager
    def access(self, *, final=False):
        end=DEADLINE.get()
        if end is None:
            self.lock.acquire()
        elif not acquire(self.lock,end,final=final):
            fail('connection_busy','The diagnostic evidence store is busy.')
        try:
            yield
        finally:
            self.lock.release()

    def _remove(self, key):
        self.size -= self.entries.pop(key)[-1]
        self.pins.pop(key,None)

    def remove(self, key):
        with self.access(final=True):
            if key in self.entries:
                self._remove(key)

    def discard(self, predicate, *, bounded=False):
        with (self.access() if bounded else self.lock):
            for key, entry in tuple(self.entries.items()):
                if predicate(entry):
                    self._remove(key)

    def drop_reader(self, reader):
        self.discard(lambda e: e[0] == reader)

    def drop_client(self, client, *, bounded=False):
        self.discard(lambda e: e[1]() is client,bounded=bounded)

    def prune(self, client, origin):
        self.discard(lambda e: e[1]() is None or (e[1]() is client and e[2] != origin),bounded=True)

    def get(self, key, client, origin):
        with self.access():
            row = self.entries.get(key)
            if (row is None or row[0] != _snapshot_delivery.reader() or row[1]() is not client
                    or row[2] != origin):
                return None
            self.entries.move_to_end(key)
            payload=row[3]
        return json.loads(payload)

    def pin(self,key,client,origin):
        with self.access():
            row=self.entries.get(key)
            if (row is None or row[0]!=_snapshot_delivery.reader() or row[1]() is not client
                    or row[2]!=origin):
                return None,None
            self.entries.move_to_end(key)
            self.pinned_keys()
            pin=threading.Event()
            self.pins.setdefault(key,[]).append(pin)
            payload=row[3]
        return json.loads(payload),pin

    def pinned_keys(self):
        # Releasing a pin never waits for the global store lock, even after
        # the operation's deadline. The next capacity decision prunes it.
        for key,events in tuple(self.pins.items()):
            live=[event for event in events if not event.is_set()]
            if live:self.pins[key]=live
            else:self.pins.pop(key,None)
        return set(self.pins)

    def capacity(self, client, origin, *, protected=()):
        """Maximum encoded payload for a new ID after legal LRU eviction."""
        reserved=[self.entries[k] for k in set(protected)|self.pinned_keys() if k in self.entries]
        if len(reserved)>=self.limit:
            return -1
        overhead=_snapshots.deep_size((_snapshot_delivery.reader(),weakref.ref(client),origin,b''))+256
        return self.budget-sum(e[-1] for e in reserved)-overhead

    def put(self, key, client, origin, value, *, protected=(), dry_run=False, confirm=None):
        data = encoded(value)
        owner = (_snapshot_delivery.reader(), weakref.ref(client), origin, data)
        size = _snapshots.deep_size(owner)+256
        if size > self.budget:
            return False
        with self.access(final=True):
            if CANCEL.get() is not None and CANCEL.get().is_set():
                fail('diagnostic_cancelled','The diagnostic request was cancelled.')
            protected=set(protected)|self.pinned_keys()
            old = self.entries.get(key)
            available = self.size - (old[-1] if old else 0)
            count = len(self.entries) - bool(old)
            remove = []
            for k, row in self.entries.items():
                if count+1 <= self.limit and available+size <= self.budget:
                    break
                if k != key and k not in protected:
                    remove.append(k)
                    count -= 1
                    available -= row[-1]
            if count+1 > self.limit or available+size > self.budget:
                return False
            if dry_run:
                return True
            if confirm is not None:confirm()
            for k in remove:
                self._remove(k)
            if old:
                self._remove(key)
            self.entries[key] = (*owner, size)
            self.size += size
            return True


_stores = weakref.WeakKeyDictionary()
_stores_lock = threading.RLock()
_running = {}


def storage(pool):
    with _stores_lock:
        if pool not in _stores:
            _stores[pool] = Store()
        return _stores[pool]


def drop_reader(pool, reader):
    with _stores_lock:
        store = _stores.get(pool)
        for event in _running.pop(reader, ()):
            event.set()
    if store is not None:
        store.drop_reader(reader)
    # A terminated reader may leave a private request behind, never a
    # public receipt. Recovery is still restricted to its native witnesses.
    with pool.lock:
        clients = [e.state.get('client') for e in pool.entries.values()]
    for c in clients:
        p = vars(c).get('_service_pending') if c is not None else None
        if p and p.get('purpose') == PURPOSE and p.get('reader') == reader:
            p['orphan'] = True
            if p.get('cancel') is not None:
                p['cancel'].set()


def cancel_reader(reader):
    """Cancel active Python or MCP workers without waiting on their UI lease."""
    with _stores_lock:
        for event in _running.get(reader,()):
            event.set()


def drop_client(pool, client):
    with _stores_lock:
        store = _stores.get(pool)
    if store is not None and client is not None:
        store.drop_client(client)


def drop_transport(client):
    with _stores_lock:
        stores=list(_stores.values())
    reader=CURRENT.get()
    for store in stores:
        try:
            store.drop_client(client,bounded=reader is not None and reader.c is client)
        except Failure:
            # An invalidated origin cannot resolve any old evidence. A future
            # admitted request prunes it; never block transport cleanup on a
            # diagnostic store whose deadline has already expired.
            pass


@contextmanager
def running(reader, event):
    with _stores_lock:
        _running.setdefault(reader,set()).add(event)
    try:
        yield
    finally:
        with _stores_lock:
            events=_running.get(reader)
            if events is not None:
                events.discard(event)
                if not events:_running.pop(reader,None)


class Reader:
    def __init__(self, S, owner, action):
        self.S, self.owner, self.action = S, owner, action
        self.c, self.deadline = owner.client, owner.deadline
        self.service = self.origin = None
        self.store = storage(owner.pool)
        self.pending = None
        self.last_command = None
        self.cursor_pin = None

    def before_send(self, client, method, key, kind):
        self.admit(client)
        self.last_command = method,key,kind
        p=vars(client).get('_service_pending')
        if (p is self.pending and p is not None and p.get('stage')=='commit'
                and method==G.CLICK and key==p.get('button') and kind=='commit'):
            # This is the last admission observer of the native send path.
            # A subsequent CommandNotSentTimeout still proves it was unsent.
            p['committed']=True

    def admit(self, client=None):
        check_deadline(self.deadline)
        if client is not None and client is not self.c:
            fail('connection_changed', 'A diagnostic command addressed another client.')
        if not self.owner.native_owner():
            fail('connection_changed', 'The selected connection changed during diagnostics.')
        if self.origin is not None and E.form_property_origin(self.c, vars(self.c).get('_testpilot_service')) != self.origin:
            fail('helper_not_ready', 'The diagnostic helper changed.')
        if client is not None and (client._pending or client._pending_replies or client._pending_uncertain):
            fail('connection_not_ready','A native reply remains unresolved. No additional diagnostic command was sent.')

    def confirm_delivery(self):
        if CANCEL.get() is not None and CANCEL.get().is_set():
            fail('diagnostic_cancelled','The diagnostic request was cancelled.')
        entry=self.owner.entry
        if (not self.owner.native_owner() or entry is not None and
                (entry.disconnect_cleanup is not None or getattr(entry,'_passive_lease',None) is not self.owner)):
            fail('connection_changed','The diagnostic connection changed before delivery.')
        if E.form_property_origin(self.c,vars(self.c).get('_testpilot_service'))!=self.origin:
            fail('helper_not_ready','The diagnostic helper changed before delivery.')

    @contextmanager
    def budget(self):
        c = self.c
        previous = c._io_deadline, c._track, c._max_action_time, vars(c).get('RESYNC_TIMEOUT')
        old, _, _, _ = previous
        self.deadline = self.deadline if old is None else min(self.deadline, old)
        c._io_deadline = self.deadline
        c._track = None
        c.RESYNC_TIMEOUT = remaining(self.deadline)
        tokens = (tc1c.READ_BUDGETS.set((*tc1c.READ_BUDGETS.get(), self.admit)),
                  tc1c.STRICT_COMPOSITION.set(True), tc1c.DEFER_TRANSPORT_CLEANUP.set(True),
                  tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(), self.before_send)))
        token = CURRENT.set(self)
        try:
            yield
        finally:
            CURRENT.reset(token)
            tc1c.READ_BUDGETS.reset(tokens[0])
            tc1c.STRICT_COMPOSITION.reset(tokens[1])
            tc1c.DEFER_TRANSPORT_CLEANUP.reset(tokens[2])
            tc1c.COMMAND_OBSERVERS.reset(tokens[3])
            c._io_deadline, c._track, c._max_action_time, resync = previous
            if resync is None:
                vars(c).pop('RESYNC_TIMEOUT', None)
            else:
                c.RESYNC_TIMEOUT = resync

    def new_pending(self, mode, **extra):
        self.last_command=None
        p = dict(purpose=PURPOSE, mode=mode, reader=_snapshot_delivery.reader(),
                 stamp=self.owner.stamp, cancel=CANCEL.get(), origin=self.origin,
                 request_id=uuid.uuid4().hex, stage='read', committed=False, **extra)
        self.c._service_pending = self.pending = p
        return p

    def remember_debt(self, p):
        # This scope exclusively owned the transport and checked that no
        # debt existed on entry. Never designate an unknown accumulated queue.
        c = self.c
        if (self.owner.native_owner() and vars(c).get('_service_pending') is p
                and c._pending == 1 and c.known_pending() and len(c._pending_replies) == 1
                and not vars(c).get('_pending_reply_callback')):
            witness = c._pending_replies[0]
            if witness.socket is c.s and (witness.method,witness.receiver,witness.kind)==self.last_command:
                p['witness'] = witness
                c._pending_reply_owner = (p, witness)

    def recover(self):
        c = self.c
        p = vars(c).get('_service_pending')
        if not p:
            return
        if (p.get('purpose') != PURPOSE or p.get('stamp') != self.owner.stamp
                or (p.get('reader') != _snapshot_delivery.reader() and not p.get('orphan'))):
            fail('execution_pending', 'Finish the previous helper operation first.')
        if c._pending:
            witness = p.get('witness')
            owner = vars(c).get('_pending_reply_owner')
            if (not c.known_pending() or len(c._pending_replies) != 1
                    or witness is not c._pending_replies[0] or witness.socket is not c.s
                    or not owner or owner[0] is not p or owner[1] is not witness
                    or vars(c).get('_pending_reply_callback') is not None):
                fail('execution_pending', 'The previous diagnostic reply cannot be safely recovered.')
            self.admit()
            recovered=c.drain_pending(deadline=self.deadline, require_known=True)
            if (p.get('stage')=='commit' and recovered and recovered[0][1]
                    and recovered[0][1].get('ok') is False):
                p['committed']=False
        elif (vars(c).get('_pending_replies') or vars(c).get('_pending_reply_owner')
              or vars(c).get('_pending_reply_callback')):
            fail('execution_pending', 'An unrelated native reply is unresolved.')
        if p.get('committed'):
            service = vars(c).get('_testpilot_service')
            current_origin=E.form_property_origin(c, service)
            if current_origin is not None and current_origin!=p.get('origin'):
                # A different, already discovered helper cannot contain this
                # request. No native reply is owed at this point.
                c._service_pending=None
                return
            if current_origin is None:
                fail('execution_pending', 'The previous diagnostic request belongs to another helper.')
            try:
                with E.internal(c):
                    info=E._read(self.S,service['fields']['ServiceInfo'])
                    actual=info.get('html_instance')
                    if not info['ok'] or not isinstance(actual,str) or not actual:
                        fail('execution_pending','The previous diagnostic helper cannot be confirmed.')
                    if actual!=p['origin'][3]:
                        E._invalidate_html_helper(c,stamp=p['origin'][2],expected=service)
                        c._service_pending=None
                        return
                    response = E._read(self.S, service['fields'][p['field']])
                if response.get('request_id') != p['request_id']:
                    fail('execution_pending', 'The previous diagnostic request has no matching result yet.')
                if response['ok'] and (not isinstance(response.get('result'),dict)
                        or response['result'].get('helper_instance')!=p['origin'][3]
                        or response['result'].get('diagnostic_mode')!=p['mode']):
                    fail('execution_pending','The previous diagnostic response does not match its helper and mode.')
            except BaseException:
                self.remember_debt(p)
                raise
        # A staged but unsent commit is never repeated. The old read's
        # result, if any, is deliberately discarded, not returned to a new call.
        c._service_pending = None

    def prepare(self):
        c = self.c
        if self.owner.state.get('rec_active') is True:
            fail('execution_not_recordable','Finish XML scenario recording before using the diagnostic processing.')
        if not supported(self.S, c):
            fail('unsupported_platform_version', 'Diagnostic helper reads require platform 8.3.8 or later.')
        passive_state(c, allow_diagnostic=True, text=True)
        self.recover()
        passive_state(c, text=True)
        p = self.new_pending('discovery')
        try:
            service = E.refresh_html_service(self.S, c)
        except BaseException:
            self.remember_debt(p)
            if not c._pending and not c._pending_uncertain:
                c._service_pending = None
            raise
        c._service_pending = None
        if not service:
            fail('helper_not_ready', 'Start the client with the Testpilot processing.')
        if not supported(self.S, c, FEATURES[self.action]):
            fail('helper_version_mismatch', 'Update the connected Testpilot processing to use diagnostics.')
        self.service = service
        self.origin = E.form_property_origin(c, service)
        if self.origin is None:
            fail('helper_not_ready', 'The diagnostic helper could not be identified.')
        if self.owner.helper_origin is not None and self.origin!=self.owner.helper_origin:
            fail('helper_not_ready','The diagnostic helper changed before the request. Retry with the current helper.')
        self.store.prune(c, self.origin)

    def native_read(self, fn):
        """Address discovery may time out too; attribute only its own debt."""
        self.admit()
        p = self.new_pending('address')
        try:
            return fn()
        finally:
            if self.c._pending:
                self.remember_debt(p)
            elif not self.c._pending_uncertain:
                self.c._service_pending = None

    def request(self, mode, options, timeout=None):
        self.admit()
        return E.execute(self.S, self.c, mode=mode,
                         context='server' if mode == 'event_log' else 'client',
                         check_permissions=False, purpose=PURPOSE, options=options,
                         timeout=min(remaining(self.deadline), timeout or 3600))

    def private_read(self, mode, options, timeout):
        c, S, service = self.c, self.S, self.service
        self.admit()
        prefix = 'Server' if mode == 'event_log' else 'Client'
        fields = service['fields']
        p = self.new_pending(mode, field=prefix+'Result')
        request = dict(protocol=E.PROTOCOL, request_id=p['request_id'], mode=mode,
                       context='server' if mode == 'event_log' else 'client',
                       parameters={}, limit=100, options=dict(options, helper_instance=service['html_instance']))
        payload = '<pre>'+html.escape(encoded(request).decode('utf8'))+'</pre>'
        old = c._io_deadline
        c._io_deadline = min(old, time.monotonic()+timeout)
        try:
            with E.internal(c):
                # Same formatted-document request and same pair of native
                # commands as all other Helper modes. No UI activation.
                E._checked(S._input_html(c, **E._address(fields[prefix+'Request']), html=payload, attachments=None))
                button = fields['Run'+prefix]
                p['button']=button['key']
                p['stage'] = 'action'
                E._checked(c.send_cmd(G.CLICK, button['key'], kind='action', handle=button['handle']))
                self.admit()
                p['stage'] = 'commit'
                try:
                    E._checked(c.send_cmd(G.CLICK, button['key'], kind='commit', handle=button['handle']))
                    p['committed']=True
                except (tc1c.CommandNotSentTimeout, tc1c.OperationError):
                    p['committed'] = False
                    raise
                p['stage'] = 'result'
                response = E._read(S, fields[prefix+'Result'])
                self.admit()
                if response.get('request_id') != p['request_id']:
                    fail('helper_protocol_error', 'The helper returned a different diagnostic request.')
                if not response['ok']:
                    c._service_pending = None
                    fail('event_log_unavailable' if mode=='event_log' else 'report_job_unavailable',
                         response.get('error') or 'The helper could not read diagnostics.')
                result = response.get('result')
                if (not isinstance(result, dict) or result.get('helper_instance') != service['html_instance']
                        or result.get('diagnostic_mode')!=mode or type(result.get('ok')) is not bool):
                    fail('helper_not_ready', 'The diagnostic result belongs to a different helper.')
                p['stage']='confirm'
                info=E._read(S,fields['ServiceInfo'])
                if not info.get('ok') or info.get('html_instance')!=service['html_instance']:
                    fail('helper_not_ready','The diagnostic helper changed before delivery.')
                self.admit()
                c._service_pending = None
                result.pop('helper_instance')
                result.pop('diagnostic_mode')
                return result
        except BaseException:
            self.remember_debt(p)
            if c._service_pending is p and not p['committed'] and not c._pending and not c._pending_uncertain:
                c._service_pending = None
            raise
        finally:
            c._io_deadline = old


def exception(exc):
    if isinstance(exc, Failure):
        return exc.result()
    if isinstance(exc, E.Failure):
        return exc.result
    if isinstance(exc, tc1c.OperationError):
        result = exc.result()
        result.pop('target', None)
        return result
    if isinstance(exc, (_connections.ConnectionError, _refs.RefError)):
        return dict(ok=False, code=exc.code, error=str(exc), **getattr(exc, 'details', {}))
    if isinstance(exc, TimeoutError):
        return dict(ok=False, code='diagnostic_timeout', error='The diagnostic deadline expired or the native command timed out.')
    if isinstance(exc, tc1c.UncertainReply):
        return dict(ok=False, code='connection_reconnect_required', error=str(exc))
    return dict(ok=False, code='diagnostic_unavailable', error=str(exc) or type(exc).__name__)


def dispatch(S, action, arguments, *, mode=None):
    """Raw admission; skip generic UI preflight and screenshot diagnostics."""
    try:
        args = validate(action, arguments, mode or S._address_mode())
        encoded(args)  # Reject non-UTF-8 input before any native request.
        with deadline_for(args['timeout']) as end:
            pool = S._connection_pool()
            with lease(pool, action, end, connection_id=args.get('connection_id'),
                       refs=[args['ref']] if args.get('ref') else (), expected=ADMISSION.get(),
                       legacy_state=S._state.data(),diagnostic=True) as owner:
                passive_state(owner.client, allow_diagnostic=True, text=True)
                reader = Reader(S, owner, action)
                if action == 'get_event_log':
                    import _event_log as handler
                else:
                    import _report_jobs as handler
                # Admission of historical IDs is local, before helper I/O.
                try:
                    handler.admit(reader, args)
                    return execute_logged(reader, handler, args, arguments)
                finally:
                    if reader.cursor_pin is not None:reader.cursor_pin.set()
    except (Failure, E.Failure, _connections.ConnectionError, _refs.RefError, OSError, RuntimeError, ValueError) as exc:
        return S._deliver(S._profiles.redact(exception(exc)))


def execute_logged(reader, handler, args, arguments):
    S,owner,action=reader.S,reader.owner,reader.action
    journal=owner.state.get('_call_journal')
    call=None
    if S.LOGGING:
        try:
            if journal is None and S._log_auto_start:
                S.tc_start_logging()
                journal=owner.state.get('_call_journal')
            if journal is not None and journal.active:
                call=journal.begin(ACTIONS[action],action,dict(action=action,**{
                    k:v for k,v in arguments.items() if k!='action'}),S._logging_targets(arguments))
                call['capture_skipped']='passive_diagnostics'
        except Exception:
            if journal is not None:journal.pause('log_write_failed')
    try:
        try:
            with reader.budget():
                reader.prepare()
                result=handler.run(reader,args)
            owner.verify()
            if CANCEL.get() is not None and CANCEL.get().is_set():
                fail('diagnostic_cancelled','The diagnostic request was cancelled.')
            if result.get('code')!='report_job_timeout':
                check_deadline(reader.deadline)
            result=handler.finalize(reader,args,result)
            owner.verify()
            reader.confirm_delivery()
            if result.get('code')!='report_job_timeout':
                check_deadline(reader.deadline)
            if hasattr(handler,'publish'):
                result=handler.publish(reader,args,result)
        except (Failure,E.Failure,_connections.ConnectionError,_refs.RefError,OSError,RuntimeError,ValueError) as exc:
            result=exception(exc)
            if result.get('code')=='target_not_interactive':
                result=modal_context(reader,result)
            result=bounded_error(reader,result,args['max_response_bytes'],'diagnostic_response_limit')
        if call is not None:
            token=S._call_logging.CURRENT.set(call)
            try:S._call_logging.observe(result)
            finally:S._call_logging.CURRENT.reset(token)
        return S._deliver(S._response.compact_result(result,action,
                       connection_count=len(owner.pool.entries)) if S._execution.get() is None else result)
    finally:
        if call is not None:
            try:journal.finish(call)
            except Exception:journal.pause('log_write_failed')


def modal_context(reader,result):
    """Only a positively identified platform error window warrants this hint."""
    try:
        c,S=reader.c,reader.S
        passive_state(c,text=True)
        if remaining(reader.deadline)<.05:return result
        def read():
            active=S._window(c)
            key=active.get('key')
            if not active.get('ok') or not key:return False
            reply=S._read_children(c,key)
            if not reply.get('ok'):return False
            forms=[o for o in S._coll(reply,key,remember=False) if o.get('class')=='ManagedForm']
            return (len(forms)==1 and forms[0].get('form_name')=='ErrorWindow'
                    and S._window(c).get('key')==key)
        with reader.budget():
            if reader.native_read(read):
                return dict(result,blocked_by='error_window',suggested_action='get_current_error',
                            hint='Read the current application error, then explicitly close its window if appropriate before retrying.')
    except (Failure,E.Failure,ValueError,OSError,RuntimeError):
        pass
    return result


def common(reader, result):
    if reader.owner.entry is not None:
        result = dict(result, connection_id=reader.owner.entry.id)
    return reader.S._profiles.redact(result)


def bounded_error(reader, result, limit, code):
    result = common(reader, result)
    if len(encoded(result)) <= limit:
        return result
    original=result.get('code')
    return common(reader, dict(ok=False, code=code, error='The diagnostic error exceeded max_response_bytes.',
                               original_code=original if isinstance(original,str) and len(original)<=128 else None))


def helper_failure(result, default):
    """Only the documented refusal, never internal proof or candidate fields."""
    code=result.get('code')
    error=result.get('error')
    if not isinstance(code,str) or not isinstance(error,str) or len(code)>128:
        fail(default,'The helper returned an invalid diagnostic refusal.')
    out=dict(ok=False,code=code,error=error)
    if code=='event_log_permission_denied':
        out['required_right']='EventLog'
    return out
