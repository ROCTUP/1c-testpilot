"""Bounded form observations. Stored baselines never own clients or live element refs."""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sys
import threading
import time
import uuid
import tc1c
import _snapshot_tables as table_rows
import _snapshot_delivery as delivery


PROPERTIES = ('visible', 'enabled', 'readonly', 'presentation')
FLAGS = frozenset(PROPERTIES[:3])
FLAG_CLASSES = {
    'visible': {'Group', 'Decoration', 'Button', 'Table', 'Additional', 'EditField'},
    'enabled': {'Group', 'Decoration', 'Button', 'Table', 'Additional', 'EditField'},
    'readonly': {'Group', 'Decoration', 'Table', 'Additional', 'EditField'},
}


class Failure(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def positive_env(name, default):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        raise ValueError(name + ' must be a positive integer') from None
    if value < 1:
        raise ValueError(name + ' must be a positive integer')
    return value


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def property_value(S, obj, prop, fn, slot, valid, errors, *, catch_operation=False, require_handle=False):
    """Interpret one native property without converting a failed read to a value."""
    if require_handle and not obj.get('handle'):
        result = {}
    else:
        try:
            result = fn(obj['key'], obj.get('handle'))
        except S.tc1c.OperationError as exc:
            if not catch_operation:
                raise
            result = exc.result()
    value = result.get(slot)
    if result.get('ok') and valid(value):
        return value, 'read'
    errors.append(dict(key=obj['key'], handle=obj.get('handle'), title=obj.get('title'), property=prop,
                       code=result.get('code', 'value_unavailable'),
                       error=result.get('error') or result.get('message') or 'The property could not be read.'))
    return ('unknown' if prop in FLAGS else None), 'error'


def deep_size(value, seen=None):
    seen = set() if seen is None else seen
    if id(value) in seen:
        return 0
    seen.add(id(value))
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(deep_size(k, seen) + deep_size(v, seen) for k, v in value.items())
    elif isinstance(value, (list, tuple)):
        size += sum(deep_size(v, seen) for v in value)
    return size


class Store:
    def __init__(self, limit=None, memory_bytes=None):
        self.limit = positive_env('TC1C_SNAPSHOT_LIMIT', '100') if limit is None else limit
        self.memory_bytes = (positive_env('TC1C_SNAPSHOT_MEMORY_MB', '128') * 1024**2
                             if memory_bytes is None else memory_bytes)
        if type(self.limit) is not int or type(self.memory_bytes) is not int or min(self.limit, self.memory_bytes) < 1:
            raise ValueError('Snapshot limits must be positive integers')
        self.entries = OrderedDict()
        self.size = 0
        self.pending = {}
        self.pending_size = 0
        self.pending_count = 0
        self.lock = threading.RLock()

    def info(self, entry):
        return {k: entry[k] for k in ('snapshot_id', 'connection_id', 'form_title',
                'created_at', 'last_used_at', 'element_count', 'size_bytes', 'include_tables', 'max_rows')}

    def stats(self):
        with self.lock:
            return dict(count=len(self.entries), limit=self.limit,
                        size_bytes=self.size, limit_bytes=self.memory_bytes)

    def add(self, owner, generation, connection_id, form, capture, *, automatic=False, protected=(),
            expected=None):
        # Immutable UTF-8 payload avoids retaining mutable live objects and makes storage
        # accounting independent of shared strings in the discovery registry.
        try:
            payload = json.dumps(capture, ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'surrogatepass')
        except (ValueError, TypeError, UnicodeError) as exc:
            raise Failure('snapshot_serialization_failed', 'The form state could not be serialized.') from exc
        stamp = now()
        entry = dict(snapshot_id='s' + uuid.uuid4().hex, owner=owner, generation=generation,
                     connection_id=connection_id, key=form['key'], handle=form.get('handle'),
                     form_title=form.get('title'), created_at=stamp, last_used_at=stamp,
                     element_count=len(capture['elements']), payload=payload, size_bytes=0,
                     automatic=automatic, reader=delivery.reader(), expected=expected)
        entry.update(capture.get('options', table_rows.options(False, 500)))
        # Separate equal timestamps for conservative ownership accounting; include map overhead.
        entry['last_used_at'] = stamp.encode().decode()
        entry['size_bytes'] = deep_size(entry) + 256
        with self.lock:
            if entry['size_bytes'] > self.memory_bytes:
                raise Failure('snapshot_too_large', 'The snapshot exceeds TC1C_SNAPSHOT_MEMORY_MB; no snapshot was stored.')
            tx = delivery.CURRENT.get()
            if tx is None:
                self._apply([entry], self._plan([entry], protected))
            else:
                if tx.closed.is_set() or tx.store is not None and (tx.store is not self or tx.token not in self.pending):
                    raise Failure('snapshot_delivery_changed', 'The snapshot reservation is no longer valid.')
                candidates = self.pending.get(tx.token, [])
                if (self.pending_count >= self.limit or
                        self.pending_size + entry['size_bytes'] > self.memory_bytes):
                    raise Failure('snapshot_storage_full', 'No room for another pending snapshot.')
                self._plan([*candidates, entry], protected)
                tx.store = self
                if tx.closed.is_set():
                    raise Failure('snapshot_delivery_changed', 'The snapshot request was cancelled.')
                self.pending.setdefault(tx.token, []).append(entry)
                self.pending_count += 1
                self.pending_size += entry['size_bytes']
            return self.info(entry)

    @staticmethod
    def same_slot(a, b):
        return (a.get('automatic') and b.get('automatic') and a['owner'] == b['owner']
                and a.get('reader', delivery.LOCAL_READER) == b.get('reader', delivery.LOCAL_READER)
                and a['key'] == b['key'])

    def _plan(self, candidates, protected=()):
        size = sum(e['size_bytes'] for e in candidates)
        remove = {sid for sid, old in self.entries.items() if any(self.same_slot(e, old) for e in candidates)}
        remaining = self.size - sum(self.entries[sid]['size_bytes'] for sid in remove)
        for sid, old in self.entries.items():
            if len(self.entries) - len(remove) + len(candidates) <= self.limit and remaining + size <= self.memory_bytes:
                break
            if sid not in remove and sid not in protected:
                remove.add(sid)
                remaining -= old['size_bytes']
        if len(self.entries) - len(remove) + len(candidates) > self.limit or remaining + size > self.memory_bytes:
            raise Failure('snapshot_storage_full', 'No room for an automatic baseline alongside the requested snapshot.')
        return remove

    def _apply(self, candidates, remove, token=None):
        # A later publication changes the observed slot revision even if that
        # new entry is immediately evicted/deleted. Cancel competing pending
        # proposals now instead of retaining unbounded per-slot tombstones.
        for other, pending in list(self.pending.items()):
            if other != token and any(self.same_slot(a, b) for a in candidates for b in pending):
                self.cancel(other)
        for sid in remove:
            self.size -= self.entries.pop(sid)['size_bytes']
        for entry in candidates:
            self.entries[entry['snapshot_id']] = entry
            self.size += entry['size_bytes']

    def cancel(self, token):
        with self.lock:
            candidates = self.pending.pop(token, [])
            self.pending_count -= len(candidates)
            self.pending_size -= sum(e['size_bytes'] for e in candidates)

    def reserved_ids(self, token):
        with self.lock:
            return {e['snapshot_id'] for e in self.pending.get(token, [])}

    def commit(self, token, owner, generation, *, closed=None, baseline_id=None,
               require_candidates=True, reader_id=None):
        with self.lock:
            candidates = self.pending.get(token)
            try:
                if closed is not None and closed.is_set():
                    return False
                if baseline_id is not None:
                    baseline = self.entries.get(baseline_id)
                    if (baseline is None or baseline['owner'] != owner or baseline['generation'] != generation
                            or not baseline.get('automatic') or baseline.get('reader', delivery.LOCAL_READER) != reader_id):
                        return False
                if not candidates:
                    if require_candidates:
                        return False
                    return baseline_id is not None
                for entry in candidates:
                    if entry['owner'] != owner or entry['generation'] != generation:
                        return False
                    if entry.get('automatic'):
                        prior = next((sid for sid, e in self.entries.items() if self.same_slot(e, entry)), None)
                        if prior != entry['expected']:
                            return False
                remove = self._plan(candidates)
            except Failure:
                return False
            else:
                self._apply(candidates, remove, token)
                return True
            finally:
                self.cancel(token)

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.pending.clear()
            self.size = self.pending_size = self.pending_count = 0

    def get(self, snapshot_id, owner, touch=False):
        with self.lock:
            entry = self.entries.get(snapshot_id)
            if entry is None:
                raise Failure('snapshot_unavailable', 'The snapshot is unknown, deleted or evicted. Create a new snapshot.')
            if entry['owner'] != owner:
                raise Failure('snapshot_connection_mismatch', 'The snapshot belongs to another connection.')
            if entry.get('automatic') and entry.get('reader', delivery.LOCAL_READER) != delivery.reader():
                raise Failure('snapshot_unavailable', 'The automatic context is not available to this reader.')
            if touch:
                entry['last_used_at'] = now()
                self.entries.move_to_end(snapshot_id)
            return dict(entry)

    def list(self, owner, key=None, generation=None):
        with self.lock:
            return [self.info(e) for e in reversed(self.entries.values()) if e['owner'] == owner
                    and not e.get('automatic')
                    and (key is None or (e['key'] == key and e['generation'] == generation))]

    def context(self, owner, key):
        with self.lock:
            return next((dict(e) for e in self.entries.values()
                         if e.get('automatic') and e['owner'] == owner and e['key'] == key
                         and e.get('reader', delivery.LOCAL_READER) == delivery.reader()), None)

    def drop_contexts(self, owner, window=None):
        self._invalidate(lambda e: e['owner'] == owner and (
            window is None or e['key'] == window or e['key'].startswith(window + '.')))

    def drop_reader(self, reader_id):
        self._invalidate(lambda e: e.get('reader', delivery.LOCAL_READER) == reader_id)

    def _invalidate(self, matches):
        with self.lock:
            for sid, entry in list(self.entries.items()):
                if entry.get('automatic') and matches(entry):
                    self.size -= self.entries.pop(sid)['size_bytes']
            for token, candidates in list(self.pending.items()):
                if any(matches(e) for e in candidates):
                    self.cancel(token)

    def observe_form(self, owner, generation, form):
        def stale(e):
            return e['owner'] == owner and (e['generation'] != generation or (
                e['key'] == form['key'] and e['handle'] != form.get('handle') and bool(form.get('handle'))))
        with self.lock:
            old = self.context(owner, form['key'])
            reopened = old is not None and stale(old)
            self._invalidate(stale)
            return reopened

    def delete(self, snapshot_id, owner):
        with self.lock:
            entry = self.get(snapshot_id, owner)
            del self.entries[snapshot_id]
            self.size -= entry['size_bytes']


def identity(S):
    owner = S._state.get('_snapshot_owner')
    if owner is None:
        owner = uuid.uuid4().hex
        S._state['_snapshot_owner'] = owner
    c = S._state.get('client')
    generation = None
    if c is not None:
        generation = getattr(c, '_snapshot_generation', None)
        if generation is None:
            generation = c._snapshot_generation = uuid.uuid4().hex
    tx = delivery.CURRENT.get()
    if tx is not None and tx.pool is None:
        tx.bind(S)
    return owner, generation, S._state.get('connection_id')


def observe_form(S, form):
    if tc1c.UI_COMPOSITION.get() is not None:
        # A composed stateless observation is not a public snapshot capture.
        return
    owner, generation, _ = identity(S)
    if S._snapshot_storage().observe_form(owner, generation, form):
        tx = delivery.CURRENT.get()
        if tx is not None:
            tx.reopened = True


def form_object(S, c, key=None):
    if key is None:
        window = S._window(c)
        if not window.get('key'):
            raise Failure('active_window_unavailable', 'The active form cannot be identified. Pass a form ref.')
        candidates = [o for o in S._search_objects(c, window['key']) if o.get('class') == 'ManagedForm']
        if len(candidates) != 1:
            raise Failure('form_required', 'Pass the ref of one ManagedForm.')
        key = candidates[0]['key']
    if S._key_class(key) != 'ManagedForm':
        raise Failure('unsupported_receiver', 'Pass a ManagedForm ref.')
    try:
        obj = S._ref_live_object(c, key)
    except S.tc1c.OperationError as exc:
        if exc.result().get('code') != 'target_unavailable':
            raise
        obj = None
    if obj is None:
        raise Failure('snapshot_form_unavailable', 'The form is no longer available. Find the form and create a new snapshot.')
    observe_form(S, obj)
    return obj


@contextmanager
def pause_table_recording(S, c, native):
    def recording(middle, message):
        try:
            r = c.send_cmd(S.G.UILOG, None, kind='read818', middle=middle)
            if not r.get('ok'):
                raise Failure('recording_incomplete', message)
        except Exception:
            S._state.setdefault('rec_native_errors', []).append('snapshot_tables')
            raise
    if native:
        recording(b'\xe2\x81', 'Recording could not be paused for table preparation.')
    try:
        yield
    finally:
        if native:
            recording(b'\xe3\x81', 'Recording could not be resumed after table preparation.')


def capture(S, c, form, inspect=None, include_tables=False, max_rows=500):
    import _form_observation
    start = time.perf_counter()
    track = getattr(c, '_track', None)
    c._track = None
    try:
        with _form_observation.structure_evidence(form['key']) as evidence:
            prepared = None
            if include_tables:
                objects = S._search_objects(c, form['key'])
                native = (S._state.get('rec_active') and S._state.get('rec_mode') == 'native' and track is not None)
                with pause_table_recording(S, c, native):
                    prepared = table_rows.prepare(S, c, form, objects)
            result = _capture(S, c, form, start, inspect, prepared, max_rows)
            if prepared is not None:
                delivery.remember_table_effects(result.get('tables', {}).values())
            result.update(structural_coverage='verified' if len(evidence) >= 2 and all(evidence) else 'unknown',
                          form_metadata=form)
            return result
    finally:
        c._track = track


def _capture(S, c, form, start, inspect=None, prepared=None, max_rows=500):
    errors = []

    def read(obj, prop):
        fn = S.tc_get_data_presentation if prop == 'presentation' else getattr(S, 'tc_is_' + prop)
        valid = (lambda v: type(v) is bool) if prop in FLAGS else (lambda v: isinstance(v, str))
        return property_value(S, obj, prop, fn, prop, valid, errors)

    def guard():
        modified = S.tc_current_modified(form['key'], form.get('handle'))
        focus = S.tc_get_current_element(form['key'], form.get('handle'))
        if (not modified.get('ok') or type(modified.get('modified')) is not bool
                or not focus.get('ok') or focus.get('current_status') == 'unavailable'):
            raise Failure('snapshot_state_unavailable', 'The form state could not be checked. Retry after the form finishes updating.')
        return modified['modified'], [o['key'] for o in focus.get('item', [])]

    before = guard()
    objects = S._search_objects(c, form['key'])
    if prepared is not None:
        tables, preparation_errors = prepared
        current_tables = {o['key']: o.get('handle') for o in objects if o.get('class') == 'Table'}
        if current_tables != {k: t.get('handle') for k, t in tables.items()}:
            raise Failure('snapshot_unstable', 'The form tables changed during preparation. Retry.')
        errors.extend(preparation_errors)
        errors.extend(table_rows.read(S, tables, max_rows,structure=objects))
    data, inherited = {}, {}
    # Parents precede children, independent of the order of the native result.
    def depth(obj):
        key, n = obj['key'], 0
        while key:
            key, n = S._collection_parent(key), n + 1
        return n
    for obj in sorted(objects, key=depth):
        key, cls = obj['key'], obj.get('class')
        parent = S._collection_parent(key)
        hidden, disabled = inherited.get(parent, (False, False))
        # Keep the baseline's standard columns even when discovery omits a value,
        # and preserve additional attributes such as form_name for the overview.
        item = {k: obj.get(k) for k in ('key', 'handle', 'name', 'title', 'class', 'type')}
        item.update(obj)
        status = {}
        for prop in PROPERTIES[:3]:
            item[prop], status[prop] = '-', 'skipped'
        item['presentation'], status['presentation'] = None, 'skipped'
        if not hidden and cls in FLAG_CLASSES['visible']:
            item['visible'], status['visible'] = read(obj, 'visible')
        hidden = hidden or item['visible'] is False
        if not hidden and not disabled and cls in FLAG_CLASSES['enabled']:
            item['enabled'], status['enabled'] = read(obj, 'enabled')
        disabled = disabled or item['enabled'] is False
        if not hidden and not disabled and cls in FLAG_CLASSES['readonly']:
            item['readonly'], status['readonly'] = read(obj, 'readonly')
        if (not hidden and cls == 'EditField' and obj.get('type') in S._batches.SCALAR_KINDS
                and not S._table_owner(key)):
            item['presentation'], status['presentation'] = read(obj, 'presentation')
        item['_status'] = status
        data[key] = item
        inherited[key] = hidden, disabled

    context = inspect(data, before) if inspect is not None else None
    after = guard()
    current = form_object(S, c, form['key'])
    again = S._search_objects(c, form['key'])
    from _form_observation import structure_signature as structure
    if before != after or current.get('handle') != form.get('handle') or structure(objects) != structure(again):
        raise Failure('snapshot_unstable', 'The form changed while it was being read. Retry after the form finishes updating.')
    result = dict(elements=data, errors=errors, complete=not errors,
                  captured_at=now(), seconds=round(time.perf_counter() - start, 4))
    if prepared is not None:
        result.update(tables=tables, options=table_rows.options(True, max_rows))
    if inspect is not None:
        result.update(context=context, modified=before[0])
    return result


def difference(before, after):
    old, new = before['elements'], after['elements']
    changes, observed = [], []
    for key, item in new.items():
        if key not in old:
            continue
        previous = old[key]
        for prop in ('title', 'type') + PROPERTIES:
            prev_status = previous['_status'].get(prop, 'read')
            status = item['_status'].get(prop, 'read')
            target = {p: item[p] for p in ('key', 'handle', 'name', 'title')}
            if status == 'read' and prev_status == 'read' and previous[prop] != item[prop]:
                changes.append(dict(target, property=prop, before=previous[prop], after=item[prop]))
            elif status == 'read' and prev_status != 'read':
                observed.append(dict(target, property=prop, value=item[prop]))
    def public(item):
        return {k: v for k, v in item.items() if k != '_status'}
    # Removed elements must not mint usable refs for objects that no longer exist.
    removed = [{p: old[k][p] for p in ('name', 'title', 'class', 'type')} for k in old if k not in new]
    result = dict(changes=changes, observed=observed,
                added=[public(new[k]) for k in new if k not in old], removed=removed,
                errors=after['errors'], baseline_complete=before['complete'], complete=after['complete'])
    if before.get('options', {}).get('include_tables'):
        result.update(table_changes=table_rows.difference(before.get('tables', {}), after.get('tables', {})),
                      tables=table_rows.summary(after.get('tables', {})))
    return result


@delivery.operation
def run(S, action, key=None, snapshot_id=None, include_tables=False, max_rows=500,
        root_key=None, visible_only=False, include_commands=True, read_profile=None, properties=None):
    import _form_observation as observation
    import _snapshot_history as history
    arguments = dict(key=key, root_key=root_key, visible_only=visible_only, include_commands=include_commands,
                     include_tables=include_tables, max_rows=max_rows, read_profile=read_profile, properties=properties)
    invalid = observation.public_error(action, arguments)
    if invalid:
        return invalid
    try:
        try:
            options = table_rows.options(include_tables, max_rows)
        except ValueError as exc:
            return dict(ok=False, code='invalid_argument', error=str(exc))
        owner, generation, connection_id = identity(S)
        store = S._snapshot_storage()
        if action == 'delete_snapshot':
            store.delete(snapshot_id, owner)
            return dict(ok=True, deleted_snapshot_id=snapshot_id, storage=store.stats())
        if action == 'list_snapshots':
            if key is not None:
                form_object(S, S._need(), key)
            return dict(ok=True, snapshots=store.list(owner, key, generation), storage=store.stats())
        c, error = S._need_ver('8.3.3')
        if error:
            return error
        if action == 'compare_snapshot':
            entry = store.get(snapshot_id, owner)
            if entry.get('automatic'):
                raise Failure('invalid_snapshot', 'Use create_snapshot or save_as_snapshot for a fixed comparison baseline.')
            if entry['generation'] != generation:
                raise Failure('snapshot_connection_changed', 'The connection was re-established. Create a new snapshot.')
            if key is not None and key != entry['key']:
                raise Failure('snapshot_form_mismatch', 'The snapshot belongs to another form instance.')
            baseline = json.loads(entry['payload'])
            if not baseline.get('scoped'):
                form = form_object(S, c, entry['key'])
                if form.get('handle') != entry['handle']:
                    raise Failure('snapshot_form_unavailable', 'This is a different form instance. Create a new snapshot.')
            options = baseline.get('options', table_rows.options(False, 500))
            if options['include_tables']:
                _, error = S._need_ver('8.3.6')
                if error:
                    return error
            if baseline.get('scoped'):
                with S._refs.observation(c):
                    form, window = observation.form_and_window(S, c, entry['key'])
                    if form.get('handle') != entry['handle']:
                        raise Failure('snapshot_form_unavailable', 'This is a different form instance. Create a new snapshot.')
                    from _form_details import saved_schema
                    detail_status = baseline.get('context', {}).get('form_details', {})
                    spec = observation.Spec.restore(baseline['spec'], details_schema=saved_schema(baseline),
                        details_baseline_error=detail_status.get('code', 'form_details_unavailable')
                        if detail_status.get('complete') is False else None)
                    current, _ = observation.prepare_capture(S, c, form, window, spec,
                                                             expected_root=baseline['spec']['root_handle'])
                    before = history.History(S, entry, baseline)
                    after = history.History(S, {**entry, 'snapshot_id': 'current'}, current)
                    result = history.Comparison(before, after).live()
            else:
                current = capture(S, c, form, **options)
                result = difference(baseline, current)
            # Another connection can evict the baseline during the read. The local immutable
            # copy is still valid; do not resurrect it or fail an already completed comparison.
            try:
                store.get(snapshot_id, owner, touch=True)
            except Failure:
                pass
            return dict(ok=True, compared_to=snapshot_id, form_title=form.get('title'),
                        seconds=current['seconds'], **result)
        scoped = observation.scoped(action, arguments)
        if not scoped:
            form = form_object(S, c, key)
        if include_tables:
            _, error = S._need_ver('8.3.6')
            if error:
                return error
        if scoped:
            with S._refs.observation(c):
                form, window = observation.form_and_window(S, c, key)
                spec = observation.Spec.make(read_profile, properties, root_key, visible_only,
                                             include_commands, include_tables, max_rows)
                current, result = observation.prepare_capture(S, c, form, window, spec)
                info = store.add(owner, generation, connection_id, form, current)
                return dict(ok=True, **info, complete=current['complete'], observation=result['observation'],
                            error_count=len(history.saved_errors(current, current.get('context', {}))),
                            table_count=len(current.get('tables', {})),
                            seconds=current['seconds'])
        current = capture(S, c, form, **options)
        if (S._address_mode() == 'id'
                and len({e['key'] for e in current['errors']} | set(current.get('tables', {}))) > S._refs.for_client(c).limit):
            raise Failure('ref_limit_exceeded', 'The snapshot result exceeds TC1C_REF_LIMIT; no snapshot was stored.')
        info = store.add(owner, generation, connection_id, form, current)
        result = dict(ok=True, **info, complete=current['complete'], errors=current['errors'], seconds=current['seconds'])
        if include_tables:
            result['tables'] = table_rows.summary(current['tables'])
        return result
    except Failure as exc:
        return dict(ok=False, code=exc.code, error=str(exc), **(delivery.effects() | exc.details))
    except (OSError, RuntimeError) as exc:
        # No partial baseline after a transport failure or incomplete discovery.
        return dict(ok=False, code='snapshot_read_failed', error=str(exc))
