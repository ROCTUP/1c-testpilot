"""HTML captures live in the helper; this module owns readers and delivered pages.

The only state advanced by a read is a successfully handed-off complete result.
Neither an unseen helper page nor a late service receipt is an automatic baseline.
"""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
import re
import sys
import time
import uuid
from weakref import WeakKeyDictionary

import _html_response as response
import _response


CAPABILITY = 'html_context_snapshots'
STORAGE_CAPABILITY = 'html_snapshot_storage'
CURRENT = ContextVar('html_context_delivery', default=None)
TRANSPORT = ContextVar('html_context_transport', default=None)
CHANGES = ('added', 'modified', 'removed', 'moved')
_GUID = response._GUID
_CURSOR = re.compile(r'(?:ctx:(' + _GUID + r')|ctxa:(' + _GUID + r'):(' + _GUID + r')):(0|[1-9][0-9]{0,4})')
_ID = re.compile(r'[0-9a-f]{32}')
_SLOTS = ('item_ref', 'target_ref', 'scope_ref')


def fail(code, error, **details):
    return dict(ok=False, code=code, error=error, **details)


def new_cursor(value):
    return isinstance(value, str) and value.startswith(('ctx:', 'ctxa:'))


def requested(arguments):
    return (arguments.get('save_as_snapshot') is True or arguments.get('snapshot_id') is not None
            or arguments.get('result_mode') is not None or new_cursor(arguments.get('cursor')))


def argument_error(arguments):
    """Public flags, independent of the helper's optional capabilities."""
    a = {k: v for k, v in arguments.items() if v is not None and k not in
         ('action', 'key', 'handle', 'ref', 'connection_id', 'check')}
    timeout = a.pop('timeout', None)
    if timeout is not None:
        from _html_dom import action_timeout_valid
        if not action_timeout_valid(timeout):
            return fail('invalid_timeout', 'Use a positive timeout of at most 3600 seconds.')
    if 'save_as_snapshot' in a and type(a['save_as_snapshot']) is not bool:
        return fail('invalid_arguments', 'save_as_snapshot must be a boolean.')
    if 'result_mode' in a and a['result_mode'] not in ('full', 'changes'):
        return fail('invalid_arguments', 'result_mode must be full or changes.')
    if 'limit' in a and (type(a['limit']) is not int or not 1 <= a['limit'] <= 100):
        return fail('invalid_limit', 'limit must be from 1 to 100.')
    if a.get('item_ref') is not None and a.get('attrs') is True:
        if a.keys() - {'item_ref', 'attrs', 'limit', 'save_as_snapshot'} or a.get('save_as_snapshot') is True:
            return fail('invalid_arguments', 'Read attributes of one item with item_ref and attrs=true, without snapshots or other filters.')
    if 'snapshot_id' in a:
        if (not isinstance(a['snapshot_id'], str) or not _ID.fullmatch(a['snapshot_id'])
                or a.keys() - {'snapshot_id', 'limit'}):
            return fail('invalid_arguments', 'Use snapshot_id with its HTML field and optional limit and timeout only.')
        return None
    if 'cursor' in a and a.keys() - {'cursor'}:
        return fail('invalid_arguments', 'Continue with cursor, the same HTML field and optional timeout only.')
    if a.get('presentation') in ('page', 'file_selection') and a.keys() & {'save_as_snapshot', 'result_mode'}:
        return fail('invalid_arguments', 'Snapshots require an HTML collection, not page or file_selection.')
    return None


def _spec(options):
    # Addresses are compared against real DOM anchors in the helper, not by token.
    def clean(value):
        if isinstance(value, dict):
            return {k: ('<address>' if k in ('item_ref', 'options_for') else clean(v))
                    for k, v in value.items() if v is not None and v is not False and k != 'limit'
                    and not (k == 'header' and v == 'auto')}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value
    return clean({k: v for k, v in options.items() if k not in ('snapshot_id', 'save_as_snapshot', 'result_mode', 'cursor', 'timeout')
                  and v is not False and not (k == 'header' and v == 'auto')})


def _trim(mapping, count):
    while len(mapping) > count:
        mapping.popitem(last=False)


@dataclass
class Version:
    id: str
    scope: tuple
    document: str
    created: float
    spec: dict = field(default_factory=dict)
    addresses: dict = field(default_factory=dict)
    origin_complete: bool = False
    count: int = 0
    touched: float = field(default_factory=time.monotonic)


@dataclass
class Slot:
    baseline: Version | None = None
    pending: str | None = None
    revision: int = 0
    touched: float = field(default_factory=time.monotonic)


@dataclass
class Batch:
    id: str
    scope: tuple
    document: str
    kind: str
    collections: dict
    revision: int
    spec: dict
    fixed: str | None
    context: str | None
    created_fixed: bool
    addresses: dict
    coverage: dict = field(default_factory=dict)
    names: dict = field(default_factory=dict)
    issued: set = field(default_factory=set)
    created: float = field(default_factory=time.monotonic)
    serial: int = 0
    # Original aliases in a fixed comparison may intentionally be repaired.
    repairs: set = field(default_factory=set)
    summary: dict = field(default_factory=dict)
    data_only: bool = False
    identities: dict = field(default_factory=dict)
    input_aliases: dict = field(default_factory=dict)
    resume_previous: bool = False
    omitted: tuple | None = None


class Store:
    def __init__(self, stamp, instance, memory_bytes, limit):
        self.stamp, self.instance, self.memory_bytes = stamp, instance, memory_bytes
        self.limit = limit
        self.slots, self.fixed, self.batches = OrderedDict(), OrderedDict(), OrderedDict()
        self.pending_slots = OrderedDict()
        self.retired_readers = OrderedDict()
        self.inflight = WeakKeyDictionary()
        self.revision = 0
        self.helper_versions, self.helper_batches = set(), set()

    def slot(self,scope):
        return self.slots.get(scope) or self.pending_slots.get(scope)

    def reserve_slot(self,scope):
        slot=self.slots.get(scope)
        if slot is None:
            slot=self.pending_slots.setdefault(scope,Slot())
            self.pending_slots.move_to_end(scope)
            _trim(self.pending_slots,self.limit)
        return slot

    def within_budget(self, slots=None, fixed=None, batches=None, pending=None):
        # Charge the prospective metadata, including issued cursors and nested sets.
        def charge(v):
            if isinstance(v, (Version, Slot, Batch)):
                return sys.getsizeof(v) + charge(vars(v))
            if isinstance(v, dict):
                return sys.getsizeof(v) + sum(charge(k) + charge(x) for k, x in v.items())
            if isinstance(v, (list, tuple, set, frozenset)):
                return sys.getsizeof(v) + sum(charge(x) for x in v)
            return sys.getsizeof(v)
        return sum(charge(v) for v in (self.slots if slots is None else slots,
                   self.fixed if fixed is None else fixed, self.batches if batches is None else batches,
                   self.pending_slots if pending is None else pending,
                    self.helper_versions, self.helper_batches, self.retired_readers)) <= self.memory_bytes

    def _prune_slots(self, slots, batches, preparations):
        # An undelivered candidate needs its frozen pages. Keep an interrupted
        # delivery marker only when a committed baseline still exists.
        for scope, slot in list(slots.items()):
            if slot.baseline is not None:
                continue
            if slot.pending == 'preparing':
                preparations[scope]=slot
                preparations.move_to_end(scope)
                del slots[scope]
                continue
            batch = batches.get(slot.pending)
            if (batch is None or batch.scope != scope or batch.revision != slot.revision
                    or batch.context not in self.helper_versions):
                del slots[scope]
        # Moving an obsolete owner's preparation must not make it newer than
        # a real, subsequently started request.
        for scope in sorted(preparations,key=lambda key:preparations[key].touched):
            preparations.move_to_end(scope)
        _trim(preparations,self.limit)

    def fit(self, slots, fixed, batches, pending, *, scope, sid, bid):
        """Plan retention on copies, with one LRU for both snapshot kinds."""
        _trim(batches, self.limit)
        self._prune_slots(slots, batches, pending)

        def evict_snapshot():
            candidates = [(v.touched, fixed, k) for k, v in fixed.items() if k != sid]
            candidates.extend((v.touched, slots, k) for k, v in slots.items() if k != scope)
            if not candidates:
                return False
            _, mapping, key = min(candidates, key=lambda item: item[0])
            del mapping[key]
            return True

        while len(fixed) + len(slots) > self.limit:
            if not evict_snapshot():
                return False
        while not self.within_budget(slots, fixed, batches, pending):
            # Frozen output and speculative metadata must not crowd out a
            # committed snapshot unnecessarily.
            spare = next((k for k in pending if k != scope), None)
            if spare is not None:
                del pending[spare]
                continue
            spare = next((k for k in batches if k != bid), None)
            if spare is not None:
                del batches[spare]
                self._prune_slots(slots, batches, pending)
                continue
            if not evict_snapshot():
                return False
        return True

    def reconcile(self, versions, batches):
        self.helper_versions, self.helper_batches = set(versions), set(batches)
        for sid in list(self.fixed):
            if sid not in self.helper_versions:
                del self.fixed[sid]
        for bid in list(self.batches):
            if bid not in self.helper_batches:
                del self.batches[bid]
        for slot in self.slots.values():
            if slot.baseline and slot.baseline.id not in self.helper_versions:
                slot.baseline = None
        self._prune_slots(self.slots, self.batches, self.pending_slots)

    def drop_reader(self, reader):
        retired = False
        for transaction, (scope, _, _) in list(self.inflight.items()):
            if scope[0] == reader:
                self.inflight.pop(transaction,None)
                retired = True
        for mapping in (self.slots,self.pending_slots):
            for scope in list(mapping):
                if scope[0] == reader:
                    del mapping[scope]
                    retired = True
        for bid, batch in list(self.batches.items()):
            if batch.scope[0] == reader:
                del self.batches[bid]
                retired = True
        if retired:
            # A session finalizer must not perform I/O on the shared connection.
            # Reclaim its helper records on the next snapshot request instead.
            self.retired_readers[reader] = None
            self.retired_readers.move_to_end(reader)
            _trim(self.retired_readers, 3 * self.limit)
        # Fixed snapshots are connection-owned and remain explicitly shareable.
        # Their original reader's publication history is no longer needed.
        for sid,version in list(self.fixed.items()):
            if version.scope[0]==reader:
                self.fixed[sid]=replace(version,addresses={},origin_complete=False)

    def drop_address(self, key, *, document=None, handle=None):
        def same_field(scope):
            return scope[1] == key or scope[1].startswith(key + '.')
        def obsolete(scope, doc):
            return same_field(scope) and (
                document is None or doc != document or scope[2] != handle)
        cancelled=set()
        for transaction, (scope, doc, revision) in list(self.inflight.items()):
            if obsolete(scope, doc):
                self.inflight.pop(transaction,None)
                cancelled.add((scope,revision))
        for sid, version in list(self.fixed.items()):
            if obsolete(version.scope, version.document):
                del self.fixed[sid]
        for bid, batch in list(self.batches.items()):
            if obsolete(batch.scope, batch.document):
                del self.batches[bid]
        for scope, slot in list(self.slots.items()):
            if same_field(scope) and (document is None or scope[2] != handle):
                del self.slots[scope]
            elif slot.baseline and obsolete(scope, slot.baseline.document):
                # Keep a preparation for the same native field: it may be the
                # first capture of the newly observed document.
                slot.baseline = None
            if (scope in self.slots and slot.baseline is None and slot.pending=='preparing'
                    and (scope,slot.revision) in cancelled):
                del self.slots[scope]
        for scope,slot in list(self.pending_slots.items()):
            if (same_field(scope) and (document is None or scope[2] != handle)
                    or (scope,slot.revision) in cancelled):
                del self.pending_slots[scope]
        self._prune_slots(self.slots, self.batches, self.pending_slots)


def invalidate(client, *, service=False):
    """Called under the transport lock, or by the serialized helper discovery path."""
    vars(client).pop('_html_context_store', None)
    vars(client).pop('_html_snapshots', None)
    if service:
        vars(client).pop('_testpilot_service', None)
        vars(client).pop('_html_namespace', None)


def observe_document(client, key, handle, document, *, invalidated=False):
    """A verified observation supersedes retained and not-yet-delivered old DOMs."""
    if (not isinstance(key,str) or not isinstance(handle,str)
            or not invalidated and (not isinstance(document,str) or not re.fullmatch(_GUID,document))):
        return
    with response._lock(client):
        if not transport_valid(client) or not response.transport_live(client,response.transport_stamp(client)):
            return
        store=vars(client).get('_html_context_store')
        if isinstance(store,Store) and store.instance==_instance(vars(client).get('_testpilot_service')):
            store.drop_address(key,document=None if invalidated else document,handle=handle)
        snapshots=vars(client).get('_html_snapshots')
        if snapshots:
            from _html_documents import _prune_projections, drop_projections
            if invalidated:
                drop_projections(client,key)
            else:
                _prune_projections(snapshots,key,handle,document)


def retired_sessions(client, limit):
    """Carry only known, now unreachable owners across a successful reconnect."""
    with response._lock(client):
        owners = list(vars(client).get('_html_retired_sessions', ()))
        service = vars(client).get('_testpilot_service') or {}
        namespace = vars(client).get('_html_namespace')
        instance = _instance(service)
        if (namespace and instance and STORAGE_CAPABILITY in service.get('capabilities', ())
                and isinstance(vars(client).get('_html_context_store'), Store)):
            owners.append((instance, namespace))
        return tuple(dict.fromkeys(owners))[-2*limit:]


def release_session(runtime, client):
    """Best effort on an orderly disconnect; never recover or replay pending I/O."""
    from _code_execution import discover, execute
    from _html_dom import remaining, wait_budget

    if (not (vars(client).get('_html_retired_sessions') or isinstance(vars(client).get('_html_context_store'), Store))
            or vars(client).get('_service_pending') or vars(client).get('_pending')
            or not response.transport_live(client, response.transport_stamp(client))):
        return
    try:
        with bound_transport(client):
            deadline = getattr(client, '_io_deadline', None)
            timeout = min(2., deadline - time.monotonic()) if deadline is not None else 2.
            if timeout <= 0:
                return
            with wait_budget(client,timeout):
                if vars(client).get('_pending') or vars(client).get('_service_pending'):
                    return
                service=vars(client).get('_testpilot_service')
                owners=vars(client).get('_html_retired_sessions', ())
                # An external client may have reconnected and then disconnected
                # without another HTML read. Only discover its actual helper
                # during this final, bounded cleanup.
                if not service and owners:
                    service=discover(runtime,client)[0]
                instance=_instance(service)
                retired=[ns for owner,ns in owners if owner==instance]
                if (not instance or STORAGE_CAPABILITY not in service.get('capabilities', ())
                        or not (retired or isinstance(vars(client).get('_html_context_store'), Store))
                        or vars(client).get('_pending') or vars(client).get('_service_pending')):
                    return
                namespace=vars(client).get('_html_namespace')
                if namespace is None:
                    namespace=client._html_namespace=uuid.uuid4().hex
                options=dict(action='context_release_session', session=namespace, helper_instance=instance)
                if retired:
                    options['retired_sessions']=retired
                execute(runtime, client, mode='html_dom', context='client', check_permissions=False,
                        options=options,timeout=remaining(client._io_deadline))
    except Exception:
        # The transport is being closed anyway. Retention remains bounded and
        # the helper can reclaim closed forms and LRU owners later.
        pass


def _scope(reader, key, handle):
    return reader, key, handle


def _live_alias(registry, raw, public):
    return public == raw or (registry is not None and registry._keys.get(public) == raw)


def _lost(client, addresses):
    registry = vars(client).get('_html_response_refs')
    return {raw for raw, public in addresses.values() if not _live_alias(registry, raw, public)}


def _required_addresses(addresses, repairs=()):
    return {identity: pair for identity, pair in addresses.items() if pair not in repairs}


def _ref_pairs(addresses):
    return {raw: pub for raw, pub in addresses.values() if pub != raw}


def _input_aliases(client,options):
    call=response.CURRENT.get()
    if call is not None and call.client is client:
        return dict(call.resolved_aliases)
    # Programmatic dispatch can already supply the full raw addresses. Retain
    # any existing aliases for those declared input slots, never arbitrary data.
    registry=vars(client).get('_html_response_refs')
    if registry is None:
        return {}
    return {value:registry._entries[value][0] for obj,key in response._argument_slots('get_html_context',options)
            if isinstance(value:=obj.get(key),str) and value in registry._entries}


def _instance(service):
    value = (service or {}).get('html_instance')
    return value if isinstance(value, str) and re.fullmatch(_GUID, value) else None


def available(runtime, client, refresh=False):
    from _code_execution import discover, refresh_html_service
    service = vars(client).get('_testpilot_service')
    if (refresh or service is None) and callable(getattr(client,'send_cmd',None)):
        service = refresh_html_service(runtime, client) if service else discover(runtime, client)[0]
    return CAPABILITY in (service or {}).get('capabilities', ()) and bool(_instance(service))


def binding(client, key, handle):
    service = vars(client).get('_testpilot_service') or {}
    if CAPABILITY in service.get('capabilities', ()) and _instance(service):
        return dict(native_key=key, native_handle=handle, helper_instance=service['html_instance'])
    return {}


def address_options(options):
    return {k: options[k] for k in ('form_id', 'field', 'session', 'native_key', 'native_handle', 'helper_instance') if k in options}


def transport_valid(client):
    bound = TRANSPORT.get()
    return bound is None or (bound[0] is client and response.transport_live(client, bound[1]))


@contextmanager
def bound_transport(client):
    """Prevent installing a replacement socket during an addressed operation.

    Interrupt/close merely invalidate the epoch; they never wait for this gate.
    """
    from _code_execution import HtmlTransportChanged
    existing = TRANSPORT.get()
    stamp = response.transport_stamp(client)
    gate = vars(client).get('_html_response_request_lock')
    if gate is None and existing is None:
        yield
        return
    if gate is not None and not gate.acquire(blocking=False):
        raise HtmlTransportChanged('html_field_unavailable', 'The HTML connection is changing. Read the field again.')
    token = TRANSPORT.set(existing if existing is not None else (client,stamp))
    try:
        if (gate is not None or existing is not None) and not transport_valid(client):
            raise HtmlTransportChanged('html_field_unavailable', 'The HTML connection is closed or changed.')
        yield
    finally:
        TRANSPORT.reset(token)
        if gate is not None:
            gate.release()


def _origin(page, origin, batch, collections, *, atomic=False):
    if not isinstance(origin, dict) or set(origin) not in (
            {'cursor_prefix', 'start', 'returned', 'total'},
            {'cursor_prefix', 'start', 'returned', 'total', 'area_name'}):
        raise ValueError('missing origin')
    pre, start, size, total = (origin[k] for k in ('cursor_prefix', 'start', 'returned', 'total'))
    match = _CURSOR.fullmatch(pre + '0') if isinstance(pre, str) else None
    if (not match or (match[1] or match[2]) != batch or collections.get(pre) != total
            or any(type(n) is not int for n in (start, size, total))
            or not 0 <= start <= start + size <= total or size > (400 if atomic else 100)
            or not isinstance(page.get('items'), list) or len(page['items']) != size
            or size == 0 and (start != 0 or total != 0)):
        raise ValueError('invalid origin')
    if match[2] and (not isinstance(origin.get('area_name'), str) or origin['area_name'] != page.get('name')):
        raise ValueError('wrong area')
    if match[1] and 'area_name' in origin:
        raise ValueError('unexpected area')
    if page.get('next_cursor') != (pre + str(start + size) if start + size < total else None):
        raise ValueError('wrong continuation')
    return dict(origin)


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _raw_references(record):
    for key in _SLOTS:
        if key in record and (not isinstance(record[key], str) or not response._RAW.fullmatch(record[key])):
            raise ValueError('invalid HTML address')
    if any(k.startswith('_') for k in record):
        raise ValueError('unexpected private fields')


def _validate_record(record, presentation, *, index=None, change=None, data_only=False, complete=True):
    if not isinstance(record, dict):
        raise ValueError('invalid record')
    _raw_references(record)
    table = presentation == 'table'
    identity = 'row_key' if table else 'item_id'
    if table:
        key = record.get(identity)
        if not (isinstance(key, str) and 0 < len(key) <= 160) and (complete or key is not None):
            raise ValueError('invalid table row identity')
    elif not _integer(record.get(identity), 1):
        raise ValueError('invalid item identity')
    if change == 'removed':
        if set(record) - {identity, 'index', 'area'} or not _integer(record.get('index'), 1):
            raise ValueError('invalid removal')
    elif change == 'moved':
        if (set(record) - {identity, 'before', 'after', 'area'} or not _integer(record.get('before'), 1)
                or not _integer(record.get('after'), 1)):
            raise ValueError('invalid move')
    else:
        if table:
            if not isinstance(record.get('cells'), list) or any(v is not None and not isinstance(v, str) for v in record['cells']):
                raise ValueError('invalid table cells')
        if change or not table:
            if not _integer(record.get('index'), 1) or index is not None and record['index'] != index:
                raise ValueError('invalid item position')
        if data_only and set(record) != {'row_key', 'cells', 'index'}:
            raise ValueError('invalid fixed table record')
        if 'reference_changed' in record or 'data_changed' in record:
            if change != 'modified' or record.get('reference_changed') is not True or type(record.get('data_changed')) is not bool:
                raise ValueError('invalid address change')
    return record.get(identity)


def _area_presentations(spec):
    return {area['name']: area['presentation'] for area in spec.get('areas', [])}


def _validate_full(page, origin, spec, complete, leaves):
    _raw_references(page)
    areas = _area_presentations(spec)
    presentation = spec.get('presentation') if 'area_name' not in origin else areas.get(origin['area_name'])
    # Text and options use the same general record identity, but the table/list/area
    # projections always identify themselves in their public metadata.
    if presentation in ('table', 'list', 'markup', 'frames', 'areas') or 'area_name' in origin:
        if page.get('presentation') != presentation:
            raise ValueError('unexpected presentation')
    if presentation == 'areas':
        names = list(areas)
        if origin['total'] != len(names):
            raise ValueError('wrong area count')
        for row, name in zip(page['items'], names[origin['start']:]):
            if row.get('name') != name or type(row.get('ok')) is not bool:
                raise ValueError('unexpected area')
            if row['ok']:
                nested = next((p for p in leaves.values() if p.get('area_name') == name), None)
                if nested is None:
                    raise ValueError('missing area origin')
                _validate_full(row, nested, spec, complete, {})
            elif complete or not isinstance(row.get('code'), str):
                raise ValueError('incomplete area')
    else:
        identities = [_validate_record(row, presentation, index=origin['start']+i+1, complete=complete)
                      for i, row in enumerate(page['items'])]
        known = [identity for identity in identities if identity is not None]
        if complete and len(set(known)) != len(known):
            raise ValueError('duplicate identities')


def _validate_delta(data, stream, origin, spec, *, data_only=False, atomic=False):
    counts = data.get('counts') if not atomic else None
    areas = _area_presentations(spec)
    if not atomic:
        if (not isinstance(counts, dict) or set(counts) != set(CHANGES)
                or any(not _integer(n) for n in counts.values()) or sum(counts.values()) != origin['total']
                or data.get('total_changes') != origin['total'] or type(data.get('changed')) is not bool
                or data.get('complete') is not True or data.get('result_mode') != 'changes'):
            raise ValueError('invalid change counts')
        kinds = [k for k in CHANGES for _ in range(counts[k])]
        if [r['kind'] for r in stream] != kinds[origin['start']:origin['start']+origin['returned']]:
            raise ValueError('change page does not match counts')
        metadata = data.get('metadata_changes', [])
        if (not isinstance(metadata, list) or len(metadata) > 9 or origin['start'] and metadata
                or data['changed'] != bool(origin['total'] or metadata)):
            raise ValueError('invalid metadata changes')
        seen = set()
        for change in metadata:
            if not isinstance(change, dict) or set(change) not in ({'metadata'}, {'metadata','area'}):
                raise ValueError('invalid metadata replacement')
            name = change.get('area', '')
            if (areas and name not in areas or not areas and 'area' in change or name in seen
                    or not isinstance(change['metadata'], dict)):
                raise ValueError('invalid metadata owner')
            seen.add(name)
            _raw_references(change['metadata'])
    changes = {k: [] for k in CHANGES}
    for row in stream:
        if not isinstance(row, dict) or set(row) != {'kind','record'} or row['kind'] not in changes or not isinstance(row['record'],dict):
            raise ValueError('invalid change')
        name = row['record'].get('area', '')
        if areas and name not in areas or not areas and 'area' in row['record']:
            raise ValueError('wrong change area')
        presentation = areas.get(name, spec.get('presentation'))
        _validate_record(row['record'], presentation, change=row['kind'], data_only=data_only)
        changes[row['kind']].append(row['record'])
    data.update(changes)


def _page_identities(page, origins, kind):
    def records(rows):
        return [row.get('row_key',row.get('item_id')) for row in rows]
    if kind != 'full':
        yield origins[0], [(group,row.get('area',''),row.get('row_key',row.get('item_id')))
                           for group in CHANGES for row in page[group]]
    elif page.get('presentation')=='areas':
        yield origins[0], [row['name'] for row in page['items']]
        for row in page['items']:
            if row.get('ok') is True:
                origin=next(o for o in origins[1:] if o['area_name']==row['name'])
                yield origin,records(row['items'])
    else:
        yield origins[0],records(page['items'])


def _merge_identities(previous, page, origins, kind):
    known={key:dict(positions) for key,positions in previous.items()}
    unique=page.get('complete') is not False
    for origin, ids in _page_identities(page,origins,kind):
        positions=known.setdefault(origin['cursor_prefix'],{})
        offsets={value:offset for offset,value in positions.items() if value is not None}
        for offset,value in enumerate(ids,origin['start']):
            if offset in positions and positions[offset]!=value or unique and value is not None and value in offsets and offsets[value]!=offset:
                raise ValueError('inconsistent record identity across pages')
            positions[offset]=value
            if value is not None: offsets[value]=offset
    return known


def _summary(data):
    return {k: data[k] for k in ('snapshot_id','context_id','result_mode','compared_to','complete','changed',
                                'counts','total_changes','current_count','full_reason','snapshot_error',
                                'snapshot_error_details','context_error') if k in data}


def _slots(page, *, area='', delta=False):
    """Yield explicit (address owner, record, property) slots, never user cells."""
    if not isinstance(page, dict):
        return
    area = page.get('name', area) if 'name' in page and 'items' in page else area
    for k in _SLOTS:
        if isinstance(page.get(k), str) and response._RAW.fullmatch(page[k]):
            yield (area, None, k), page, k
    for row in page.get('items', []):
        if page.get('presentation') == 'areas':
            if isinstance(row, dict) and row.get('ok') is True:
                yield from _slots(row, area=row.get('name', ''))
        elif isinstance(row, dict):
            identity = row.get('row_key', row.get('item_id'))
            if identity is not None and isinstance(row.get('item_ref'), str) and response._RAW.fullmatch(row['item_ref']):
                yield (area, identity, 'item_ref'), row, 'item_ref'
    if delta:
        for name in ('added', 'modified'):
            for row in page.get(name, []):
                identity = row.get('row_key', row.get('item_id'))
                if identity is not None and isinstance(row.get('item_ref'), str) and response._RAW.fullmatch(row['item_ref']):
                    yield (row.get('area', ''), identity, 'item_ref'), row, 'item_ref'
        for change in page.get('metadata_changes', []):
            metadata = change['metadata']
            for k in _SLOTS:
                if isinstance(metadata.get(k), str) and response._RAW.fullmatch(metadata[k]):
                    yield (change.get('area', ''), None, k), metadata, k


def _encoded_page(page, *, delta=False, legacy_table=False):
    rendered = deepcopy(page)
    response._normalize(rendered, 'get_html_context', changes=delta, legacy_table=legacy_table)
    return _response.respond(rendered)


def _add_range(ranges, prefix, start, end):
    merged = []
    for left, right in sorted([*ranges.get(prefix, []), (start, end)]):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    ranges[prefix] = merged


def _covered(batch, coverage):
    return all(coverage.get(prefix) == [(0, total)] for prefix, total in batch.collections.items())


def _current(slot,batch,cursor):
    if slot is None:
        return False
    if batch.context and slot.pending is None and slot.baseline and slot.baseline.id==batch.context:
        return True
    return slot.revision==batch.revision and (not cursor or slot.pending==batch.id)


def _omit_legacy_owner(data, omitted):
    name, identifier = omitted
    if data.pop(name, None) != identifier:
        raise ValueError('wrong suppressed snapshot identity')
    if name == 'snapshot_id':
        data['snapshot_error'] = 'html_snapshot_storage_full'
    else:
        data['context_error'] = dict(code='html_snapshot_storage_full',error='The automatic HTML baseline was not saved.')


class Delivery:
    def __init__(self, reader):
        self.reader = reader
        self.prepared = None
        self.proposal = None

    def prepare(self, client, store, scope, request, options, result, previous=None, fixed=None, revision=0,
                resume_previous=False):
        data = dict(result)
        meta = data.pop('_context', None)
        root_origin = data.pop('_page_origin', None)
        try:
            if (not isinstance(meta, dict) or set(meta) != {'batch','kind','reader','session','key','handle','collections','versions','batches'}
                    or meta['reader'] != self.reader or meta['session'] != getattr(client, '_html_namespace', None)
                    or (meta['key'], meta['handle']) != scope[1:] or not re.fullmatch(_GUID, meta['batch'])
                    or meta['kind'] not in ('full', 'changes', 'legacy_table')
                    or not isinstance(data.get('document_id'), str) or not re.fullmatch(_GUID, data['document_id'])):
                raise ValueError('invalid capture binding')
            bid, kind, collections = meta['batch'], meta['kind'], meta['collections']
            versions, batches = meta['versions'], meta['batches']
            limit = store.limit
            version_limit, batch_limit = 2 * limit, limit
            legacy_storage = STORAGE_CAPABILITY not in (vars(client).get('_testpilot_service') or {}).get('capabilities', ())
            if legacy_storage:
                # Keep the original inventory validation for older helpers.
                version_limit, batch_limit = 24, 8
            for retained, pattern, maximum in ((versions, _ID, version_limit), (batches, re.compile(_GUID), batch_limit)):
                if (not isinstance(retained,list) or len(retained)>maximum or
                        any(not isinstance(v,str) or not pattern.fullmatch(v) for v in retained) or len(set(retained))!=len(retained)):
                    raise ValueError('invalid retention witness')
            if bid not in batches:
                raise ValueError('unretained result')
            root = 'ctx:' + bid + ':'
            if (not isinstance(collections, dict) or root not in collections or len(collections)>9
                    or any(not isinstance(k,str) or not (m:=_CURSOR.fullmatch(k+'0')) or (m[1] or m[2])!=bid
                           or type(n) is not int or not 0<=n<=(16000 if k==root and kind=='changes' else 500)
                           for k,n in collections.items())):
                raise ValueError('invalid collections')
            if kind != 'full' and len(collections) != 1:
                raise ValueError('delta has nested collections')
            origin = _origin(data, root_origin, bid, collections, atomic=kind=='legacy_table')
            cursor = options.get('cursor')
            if (cursor is None and (origin['cursor_prefix']!=root or origin['start']!=0)
                    or cursor is not None and cursor != origin['cursor_prefix']+str(origin['start'])):
                raise ValueError('wrong origin')
            leaf_origins = {}
            if kind == 'full' and data.get('presentation') == 'areas':
                if collections[root] > 8:
                    raise ValueError('too many areas')
                for row in data['items']:
                    if not isinstance(row,dict):
                        raise ValueError('invalid area')
                    nested = row.pop('_page_origin',None)
                    if row.get('ok') is True:
                        nested = _origin(row,nested,bid,collections)
                        if (row.get('document_id')!=data['document_id'] or nested['start']!=0
                                or nested['cursor_prefix'] in leaf_origins or 'area_name' not in nested):
                            raise ValueError('wrong area page')
                        leaf_origins[nested['cursor_prefix']]=nested
            sid, cid = data.get('snapshot_id'), data.get('context_id')
            if not _integer(data.get('current_count')) and not (
                    kind=='full' and data.get('presentation')=='table' and 'complete' not in data and sid):
                raise ValueError('invalid total')
            with response._lock(client):
                if not response.transport_live(client,store.stamp) or vars(client).get('_html_context_store') is not store:
                    return fail('html_context_delivery_lost','The HTML connection changed before delivery.')
                if cursor:
                    batch=store.batches.get(bid)
                    if batch is not None and batch.omitted:
                        _omit_legacy_owner(data,batch.omitted)
                        sid,cid=data.get('snapshot_id'),data.get('context_id')
                    if (batch is None or cursor not in batch.issued or batch.scope!=scope or batch.document!=data['document_id']
                            or batch.kind!=kind or batch.collections!=collections or batch.fixed!=sid or batch.context!=cid
                            or batch.summary!=_summary(data)):
                        raise ValueError('continuation belongs to another result')
                    if origin['cursor_prefix'] != root and batch.names.get(origin['cursor_prefix']) != origin.get('area_name'):
                        raise ValueError('unissued area')
                    spec=batch.spec
                else:
                    if (sid is not None and sid not in (request.get('snapshot_id'),request.get('new_snapshot'))
                            or request.get('snapshot_id') is not None and sid != request['snapshot_id']
                            or request.get('new_snapshot') and sid is None and not data.get('snapshot_error')
                            or cid is not None and cid!=request.get('new_context')
                            or request.get('new_context') and cid is None and not data.get('context_error')
                            or cid and data.get('complete') is not True
                            or data.get('compared_to') is not None and data['compared_to']!=request.get('compare_to')
                            or kind!='full' and not (fixed or previous)
                            or kind=='changes' and not fixed and data.get('compared_to')!=request.get('compare_to')
                            or kind=='full' and fixed):
                        raise ValueError('wrong snapshot identities')
                    if any(identifier is not None and identifier not in versions for identifier in (sid,cid)):
                        raise ValueError('unretained version')
                    omitted=None
                    if (legacy_storage and limit==1 and request.get('new_context')
                            and options.get('save_as_snapshot') is True and not request.get('new_snapshot')):
                        omitted=('snapshot_id',None)
                    elif legacy_storage and limit==1 and sid and request.get('new_snapshot') and request.get('new_context'):
                        # The old helper can save both kinds at once even though
                        # the configured controller limit admits only one owner.
                        if request.get('retain_committed') in versions:
                            omitted=('snapshot_id',sid)
                        elif cid:
                            omitted=('context_id',cid)
                    if omitted:
                        _omit_legacy_owner(data,omitted)
                        sid,cid=data.get('snapshot_id'),data.get('context_id')
                    spec = fixed.spec if fixed else _spec(options)
                    base = fixed if fixed else previous
                    if kind!='full' and base.document!=data['document_id']:
                        raise ValueError('comparison belongs to another document')
                    data_only = fixed is not None and spec.get('presentation')=='table'
                    inherited = dict(base.addresses) if (base and kind!='full' and not data_only
                                 and base.scope[0]==scope[0]) else {}
                    # A fixed comparison is always relative to its originally published
                    # aliases, not the aliases of an earlier comparison.
                    repairs={pair for pair in inherited.values() if pair[0] in request.get('repair_refs',[])}
                    batch=Batch(bid,scope,data['document_id'],kind,dict(collections),revision,spec,sid,cid,
                                bool(sid and sid==request.get('new_snapshot')),inherited,repairs=repairs,
                                summary=_summary(data),data_only=data_only,input_aliases=_input_aliases(client,options),
                                resume_previous=resume_previous,omitted=omitted)
                if kind == 'full':
                    legacy = 'complete' not in data and spec.get('presentation')=='table' and sid and not cid
                    if not legacy and (type(data.get('complete')) is not bool or data.get('result_mode')!='full'):
                        raise ValueError('invalid full capture')
                    complete=legacy or data.get('complete') is True
                    if complete and data.get('truncated') is True and not legacy:
                        raise ValueError('contradictory completeness')
                    _validate_full(data, origin, spec, complete, leaf_origins)
                    if spec.get('presentation') == 'areas':
                        if complete and len(collections) != collections[root]+1:
                            raise ValueError('missing area collections')
                        for pre, nested in leaf_origins.items():
                            if (pre in batch.names and batch.names[pre]!=nested['area_name']
                                    or any(k!=pre and name==nested['area_name'] for k,name in batch.names.items())):
                                raise ValueError('inconsistent area identity')
                        if data.get('current_count')!=sum(n for pre,n in collections.items() if pre!=root):
                            raise ValueError('wrong total area population')
                    elif len(collections)!=1:
                        raise ValueError('unexpected leaf collections')
                    elif not legacy and data.get('current_count')!=collections[root]:
                        raise ValueError('wrong total population')
                else:
                    stream=data.pop('items')
                    _validate_delta(data, stream, origin, spec, data_only=batch.data_only,
                                    atomic=kind=='legacy_table')
                    if not cursor:
                        base=fixed or previous
                        counts=data.get('counts') or {k:len(data[k]) for k in CHANGES}
                        if data['current_count']!=base.count+counts['added']-counts['removed']:
                            raise ValueError('inconsistent comparison population')
                    if kind == 'legacy_table':
                        data.pop('truncated',None)
                        if set(data) != {'ok','snapshot_id','document_id','columns','current_count',*CHANGES}:
                            raise ValueError('invalid legacy comparison')
                serial=batch.serial
                store.reconcile(versions,batches)
                store.drop_address(scope[1],document=batch.document,handle=scope[2])
                self.prepared=(client,store,batch,serial,origin,leaf_origins,dict(request),cursor)
                store.inflight[self]=(batch.scope,batch.document,batch.revision)
            return data
        except (ValueError,TypeError,KeyError,AttributeError):
            return fail('helper_protocol_error','Invalid HTML snapshot page or comparison result.')

    def _slice(self, data, count, nested=None):
        client,store,batch,serial,origin,leaves,request,cursor=self.prepared
        out=deepcopy(data)
        origins=[dict(origin)]
        if batch.kind=='full':
            out['items']=out['items'][:count]
            if out.get('presentation')=='areas':
                for row in out['items']:
                    if row.get('ok') is not True: continue
                    leaf=next((v for v in leaves.values() if v.get('area_name')==row['name']),None)
                    if leaf is None: raise ValueError('missing area coordinates')
                    leaf=dict(leaf)
                    if nested is not None and len(out['items'])==1:
                        row['items']=row['items'][:nested]
                        leaf['returned']=len(row['items']); self._next(row,leaf)
                    origins.append(leaf)
        else:
            left=count
            for k in CHANGES:
                out[k]=out[k][:left]; left-=len(out[k])
        origins[0]['returned']=count; self._next(out,origins[0])
        return out,origins

    @staticmethod
    def _next(page,origin):
        end=origin['start']+origin['returned']
        if end<origin['total']: page['next_cursor']=origin['cursor_prefix']+str(end)
        else: page.pop('next_cursor',None)

    def present(self,data,*,toon=False):
        if not isinstance(data, dict) or data.get('ok') is not True:
            self.prepared=None
            return data
        client,store,batch,serial,origin,leaves,request,cursor=self.prepared
        alias=toon and _response.REF_MODE=='id'
        compact=toon and _response.DETAIL=='compact' and batch.kind!='legacy_table'
        with response._lock(client):
            old_registry=vars(client).get('_html_response_refs')
            registry=old_registry if old_registry is not None else response.Registry()
            if old_registry is None: registry.stamp=store.stamp
            known=dict(batch.addresses)
            required=_required_addresses(known,batch.repairs)
            protected=_ref_pairs(required)
            protected.update(batch.input_aliases)
            if _lost(client,required) or any(not _live_alias(registry,raw,pub) for raw,pub in batch.input_aliases.items()):
                self.prepared=None
                return fail('html_context_references_changed','HTML references expired during comparison. Read the full context again.')
            slot=store.slot(batch.scope)
            current=_current(slot,batch,cursor)
        delta=batch.kind!='full'
        prior_public={raw:pub for raw,pub in required.values()}

        def build(n, nested=None):
            out,origins=self._slice(data,n,nested)
            addresses=dict(known)
            if delta:
                for group in ('removed','modified'):
                    for row in out[group]:
                        ident=row.get('row_key',row.get('item_id'))
                        addresses.pop((row.get('area',''),ident,'item_ref'),None)
                for row in out.get('metadata_changes',[]):
                    for key in _SLOTS: addresses.pop((row.get('area',''),None,key),None)
            slots=list(_slots(out,delta=delta))
            raw_tokens=dict.fromkeys(obj[k] for _,obj,k in slots)
            pairs=dict(protected) if alias else {}
            if alias:
                for raw in raw_tokens:
                    if raw in pairs or prior_public.get(raw)==raw: continue
                    if len(pairs)<registry.limit: pairs[raw]=None
                plan=registry.preview(pairs)
                if plan is None: raise ValueError('reference budget')
            else: plan={}
            for identity,obj,k in slots:
                raw=obj[k]; pub=plan.get(raw,raw)
                obj[k]=pub; addresses[identity]=(raw,pub)
            coverage=deepcopy(batch.coverage)
            for coord in origins:
                _add_range(coverage,coord['cursor_prefix'],coord['start'],coord['start']+coord['returned'])
            _merge_identities(batch.identities,out,origins,batch.kind)
            if batch.context:
                out['context_complete']=bool(current and _covered(batch,coverage) and out.get('complete') is True)
            encoded=None
            if toon:
                encoded=_encoded_page(out, delta=delta, legacy_table=batch.kind=='legacy_table')
            return out,encoded,origins,addresses,coverage,plan,old_registry,registry

        try:
            count=origin['returned']; candidate=build(count)
            if compact and len(candidate[1])>response.PAGE_CHARS and count:
                def fit(n):
                    # Existing binary prefix fitter measures the complete rendered result.
                    p=build(n); return None,None,p[1],p
                best=response.Call._fit(fit,count-1)
                if best is not None: candidate=best[3]
                else:
                    candidate=build(1)
                    if len(candidate[1])>response.PAGE_CHARS and data.get('presentation')=='areas' and data['items'][0].get('ok') is True:
                        size=len(data['items'][0]['items'])
                        def fit_leaf(n):
                            p=build(1,n); return None,None,p[1],p
                        best=response.Call._fit(fit_leaf,size-1)
                        if best is not None: candidate=best[3]
                        elif size>1: candidate=build(1,1)
            if compact and len(candidate[1])>response.PAGE_CHARS:
                out=candidate[0]; out['page_size_exceeded']=True
                encoded=_encoded_page(out, delta=delta, legacy_table=batch.kind=='legacy_table')
                candidate=(out,encoded,*candidate[2:])
            self.proposal=candidate
            return candidate[1] if toon else candidate[0]
        except (ValueError,TypeError,KeyError):
            self.prepared=None
            return fail('helper_protocol_error','The HTML snapshot page could not be presented safely.')

    def finish(self):
        if self.prepared is None or self.proposal is None:
            return None
        client,store,batch,serial,origin,leaves,request,cursor=self.prepared
        out,_,origins,addresses,coverage,plan,old_registry,registry=self.proposal
        self.prepared=None
        with response._lock(client):
            valid=store.inflight.pop(self,None)
            if (valid is None or not response.transport_live(client,store.stamp) or vars(client).get('_html_context_store') is not store
                    or batch.serial!=serial
                    or cursor and store.batches.get(batch.id) is not batch
                    or batch.id not in store.helper_batches
                    or not cursor and batch.created_fixed and batch.fixed not in store.helper_versions
                    or not cursor and batch.context and batch.context not in store.helper_versions
                    or _instance(vars(client).get('_testpilot_service'))!=store.instance):
                return fail('html_context_delivery_lost','The HTML result changed before delivery. Read the context again.')
            slot=store.slot(batch.scope)
            current=_current(slot,batch,cursor)
            complete=bool(current and _covered(batch,coverage) and out.get('complete') is True)
            if complete and batch.context and batch.context not in store.helper_versions:
                return fail('html_context_delivery_lost','The candidate HTML context was evicted before delivery.')
            if batch.context and out.get('context_complete')!=complete:
                return fail('html_context_delivery_lost','The HTML context was superseded before delivery.')
            required=_required_addresses(batch.addresses,batch.repairs)
            if (plan and (vars(client).get('_html_response_refs') is not old_registry or registry.preview(plan)!=plan)
                    or _lost(client,required) or any(not _live_alias(vars(client).get('_html_response_refs'),raw,pub)
                                                      for raw,pub in batch.input_aliases.items())):
                return fail('html_context_references_changed','HTML references expired during delivery. Read the full context again.')
            if _covered(batch,coverage) and any(pair in batch.repairs and not _live_alias(registry,*pair)
                                                   for pair in addresses.values()):
                return fail('html_context_references_changed','The comparison did not renew all expired HTML references.')
            # Make copies of the metadata maps. Failed reservations must not
            # destroy the committed baseline or resurrect an evicted fixed snapshot.
            issued = set(batch.issued)
            names = dict(batch.names)
            for coord in origins:
                end=coord['start']+coord['returned']
                if end<coord['total']:
                    issued.add(coord['cursor_prefix']+str(end))
                if 'area_name' in coord:
                    names[coord['cursor_prefix']]=coord['area_name']
            try:
                identities=_merge_identities(batch.identities,out,origins,batch.kind)
            except ValueError:
                return fail('helper_protocol_error','Inconsistent HTML record identities in the returned pages.')
            proposed=replace(batch,addresses=addresses,coverage=coverage,serial=serial+1,issued=issued,names=names,identities=identities)
            slots, fixed, batches, pending = (OrderedDict(m) for m in (store.slots,store.fixed,store.batches,store.pending_slots))
            batches[batch.id]=proposed
            batches.move_to_end(batch.id)
            if batch.created_fixed:
                version=fixed.get(batch.fixed)
                if version is None and cursor is None:
                    count=out.get('current_count',batch.collections['ctx:'+batch.id+':'])
                    version=Version(batch.fixed,batch.scope,batch.document,batch.created,batch.spec,count=count)
                    fixed[batch.fixed]=version
                if version is not None and not version.origin_complete:
                    fixed[batch.fixed]=replace(version, addresses=dict(addresses), origin_complete=_covered(batch,coverage))
            if batch.fixed in fixed:
                fixed[batch.fixed]=replace(fixed[batch.fixed],touched=time.monotonic())
                fixed.move_to_end(batch.fixed)
            if batch.context and current:
                next_slot=replace(slot,pending=batch.id,touched=time.monotonic())
                if complete:
                    next_slot.baseline=Version(batch.context,batch.scope,batch.document,batch.created,batch.spec,dict(addresses),True,
                                               out['current_count'])
                    next_slot.pending=None
                slots[batch.scope]=next_slot
                slots.move_to_end(batch.scope)
                pending.pop(batch.scope,None)
            elif current:
                pending.pop(batch.scope,None)
                if batch.resume_previous and slot.baseline is not None:
                    slots[batch.scope]=replace(slot,pending=None,touched=time.monotonic())
                elif slot.baseline is None:
                    slots.pop(batch.scope,None)
            if not store.fit(slots,fixed,batches,pending,scope=batch.scope if current else None,
                             sid=batch.fixed,bid=batch.id):
                # This first page was never delivered. If the helper still
                # retains the exact previously committed version, it is safe to
                # continue from it. A partially delivered result is different.
                if not cursor and current and slot.pending=='preparing':
                    if slot.baseline is None:
                        store.pending_slots.pop(batch.scope,None)
                        store.slots.pop(batch.scope,None)
                    elif batch.resume_previous and slot.baseline.id==request.get('retain_committed'):
                        slot.pending=None
                return fail('html_snapshot_storage_full','The HTML context metadata exceeds the snapshot storage limits.')
            if plan:
                registry.publish(dict.fromkeys(plan))
                client._html_response_refs=registry
            store.slots,store.fixed,store.batches,store.pending_slots=slots,fixed,batches,pending
        return None


@contextmanager
def delivery(reader):
    txn=Delivery(reader)
    token=CURRENT.set(txn)
    try: yield txn
    finally: CURRENT.reset(token)


def run(runtime, client, key, handle, options):
    with bound_transport(client):
        return _run(runtime, client, key, handle, options)


def _run(runtime, client, key, handle, options):
    import _html_dom as dom
    error=argument_error(options)
    if error: return error
    service=vars(client).get('_testpilot_service') or {}
    instance=_instance(service)
    if CAPABILITY not in service.get('capabilities',()) or not instance:
        return fail('helper_version_mismatch','Update Testpilot.epf to use HTML context snapshots.')
    tx=CURRENT.get(); local=tx is None
    if local: tx=Delivery('direct-'+str(id(client)))
    scope=_scope(tx.reader,key,handle)
    cursor=options.get('cursor'); sid=options.get('snapshot_id'); mode=options.get('result_mode')
    with response._lock(client):
        stamp=response.transport_stamp(client)
        if not response.transport_live(client,stamp): return fail('html_field_unavailable','The HTML connection is closed.')
        store=vars(client).get('_html_context_store')
        settings=runtime._snapshot_storage()
        if not isinstance(store,Store) or store.stamp!=stamp or store.instance!=instance:
            store=Store(stamp,instance,settings.memory_bytes,settings.limit); client._html_context_store=store
        else:
            store.memory_bytes,store.limit=settings.memory_bytes,settings.limit
        request=dict(reader=tx.reader,memory_bytes=store.memory_bytes,snapshot_limit=store.limit)
        released=tuple(store.retired_readers)
        retired=tuple(vars(client).get('_html_retired_sessions', ()))
        if released and STORAGE_CAPABILITY in service.get('capabilities',()):
            request['release_readers']=list(released)
        if retired and STORAGE_CAPABILITY in service.get('capabilities',()):
            same=[ns for owner,ns in retired if owner==instance]
            if same:
                request['release_sessions']=same
        previous=fixed=None; revision=0; resume_previous=False
        if cursor:
            match=_CURSOR.fullmatch(cursor)
            batch=store.batches.get(match[1] or match[2]) if match else None
            if batch is None or batch.scope!=scope or cursor not in batch.issued:
                return fail('cursor_unavailable','The HTML context cursor is unavailable or belongs to another reader.')
        elif sid:
            fixed=store.fixed.get(sid)
            if fixed is None or fixed.scope[1:]!=scope[1:]:
                return fail('html_snapshot_unavailable','Create a snapshot of this HTML field again.')
            request.update(snapshot_id=sid,explicit_limit=options.get('limit') is not None,
                           repair_refs=list(_lost(client,fixed.addresses)),history_unknown=not fixed.origin_complete)
            # A different reader has an explicit data reference, not the original reader's rolling history.
            if fixed.scope[0]!=scope[0]: request.update(repair_refs=[],history_unknown=True)
        else:
            if options.get('save_as_snapshot') is True: request['new_snapshot']=uuid.uuid4().hex
            if mode:
                slot=store.reserve_slot(scope)
                resume_previous=slot.pending is None and slot.baseline is not None
                reason='requested' if mode=='full' else 'previous_result_incomplete' if slot.pending else None
                previous=slot.baseline
                if previous: request['retain_committed']=previous.id
                if (previous and store.limit==1
                        and STORAGE_CAPABILITY not in service.get('capabilities',())):
                    # With a committed auto, do not let an old helper spend
                    # the available memory on a fixed version we cannot keep.
                    request.pop('new_snapshot',None)
                if reason is None:
                    if previous is None: reason='baseline_unavailable'
                    elif previous.spec!=_spec(options): reason='options_changed'
                    elif _lost(client,previous.addresses): reason='references_changed'
                if reason: request['full_reason']=reason
                else: request['compare_to']=previous.id
                if reason: previous=None
                store.revision=max(store.revision,slot.revision)+1
                slot.revision=revision=store.revision; slot.pending='preparing'; slot.touched=time.monotonic()
                request['new_context']=uuid.uuid4().hex
    query={k:v for k,v in options.items() if k not in ('snapshot_id','save_as_snapshot','result_mode','timeout')}
    if options.get('timeout') is not None:
        query['read_timeout'] = options['timeout']
    def refused(result):
        if not mode:
            return
        with response._lock(client):
            slot=store.slot(scope)
            if slot is None or slot.revision!=revision:
                return
            if scope in store.pending_slots:
                del store.pending_slots[scope]
            elif slot.baseline is None:
                store.slots.pop(scope,None)
            elif (resume_previous and result.get('code') not in ('execution_timeout','execution_pending',
                    'previous_execution_completed','helper_protocol_error','html_io_timeout',
                    'html_context_delivery_lost','operation_failed') and not vars(client).get('_service_pending')
                    and response.transport_live(client,store.stamp)):
                slot.pending=None
    try:
        result=dom.run(runtime,client,'context',key,handle,context_request=request,**query)
    except dom.service.Failure as exc:
        refused(exc.result)
        raise
    if not result.get('ok'):
        # This exact fixed version can no longer be read, not a similarly named
        # version of the next document or field.
        if fixed and result.get('code') in ('html_document_changed','html_snapshot_unavailable'):
            with response._lock(client):
                if store.fixed.get(fixed.id) is fixed:
                    del store.fixed[fixed.id]
        refused(result)
        return result
    result=tx.prepare(client,store,scope,request,options,result,previous,fixed,revision,resume_previous)
    if not result.get('ok'):
        refused(result)
    else:
        with response._lock(client):
            for reader in released:
                store.retired_readers.pop(reader,None)
            if retired:
                # Other helper instances are not the current retained store.
                current=vars(client).get('_html_retired_sessions', ())
                remaining=tuple(owner for owner in current if owner not in retired)
                if remaining:
                    client._html_retired_sessions=remaining
                else:
                    vars(client).pop('_html_retired_sessions',None)
    if local and result.get('ok') and tx.prepared:
        result=tx.present(result)
        return tx.finish() or result
    return result
