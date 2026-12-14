"""Commit bounded snapshot candidates only at a successful response boundary."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import copy
import json
import threading
import uuid


CURRENT = ContextVar('form_snapshot_delivery', default=None)
LOCAL_READER = 'local'
READER = ContextVar('form_snapshot_reader', default=LOCAL_READER)


def reader():
    return READER.get()


def remember_table_effects(tables):
    tx = CURRENT.get()
    if tx is not None:
        tx.effects = [
            {k: v for k, v in table.items() if k in (
                'name', 'title', 'selection_left', 'cursor_repositioned',
                'row_activation_possible', 'changes_started', 'last_action')}
            for table in tables if table.get('status') != 'skipped']


def effects():
    tx = CURRENT.get()
    return {'table_effects': tx.effects} if tx is not None and tx.effects else {}


class Delivery:
    def __init__(self, reader_id):
        self.reader = reader_id
        self.token = uuid.uuid4().hex
        self.store = None
        self.baseline_store = None
        self.baseline_id = None
        self.pool = self.state = self.client = None
        self.expected = None
        self.accepted = False
        self.kind = None
        self.effects = None
        self.protocol_stats = None
        self.reopened = False
        self.save_receipt = None
        self.export_transport = None
        self.offline = False
        self.closed = threading.Event()

    @property
    def has_work(self):
        return self.store is not None or self.baseline_id is not None

    def watch_baseline(self, store, snapshot_id):
        self.baseline_store = store
        self.baseline_id = snapshot_id

    def reject_candidate(self):
        """An operation deliberately refused its result before publication.

        Release unpublished candidates without replacing an actionable
        page/budget refusal by a generic delivery error. No baseline or
        already published source is removed, and cancellation stays sticky.
        """
        if self.store is not None:
            self.store.cancel(self.token)
        self.store = self.baseline_store = self.baseline_id = None

    def bind(self, runtime):
        self.pool = runtime._connection_pool()
        self.state = runtime._state.data()
        self.client = self.state.get('client')

    def note(self, result, raw=None):
        if self.has_work:
            self.expected = copy.deepcopy(result)
            raw = result if raw is None else raw
            if isinstance(raw, dict):
                self.protocol_stats = copy.deepcopy(raw.get('protocol_stats'))
                ids = {raw.get('snapshot_id'), raw.get('context_id'), raw.get('export_id')} - {None}
                reserved = self.store.reserved_ids(self.token) if self.store is not None else set()
                export_baseline = self.kind == 'export' and self.baseline_id is not None
                if export_baseline:
                    reserved = {self.baseline_id}
                def baseline_matches(value):
                    return (self.baseline_id is None or
                            value.get('export_id' if export_baseline else 'compared_to') == self.baseline_id)
                self.accepted = (raw.get('ok') is True and ids == reserved and
                                 baseline_matches(raw))
                self.kind = 'export' if raw.get('export_id') or self.kind == 'export' else 'snapshot' if raw.get('snapshot_id') else 'context'
                self.effects = copy.deepcopy(self.effects or raw.get('table_effects') or [
                    {k: v for k, v in table.items() if k in (
                        'ref', 'key', 'name', 'title', 'selection_left', 'cursor_repositioned',
                        'row_activation_possible', 'changes_started', 'last_action')}
                    for table in raw.get('table_rows', raw.get('tables', []))
                    if table.get('row_count') is not None or table.get('selection_left') is not False])
                if result is not None:
                    try:
                        if isinstance(result, str):
                            from toon_format import decode
                            encoded = decode(result)
                        else:
                            encoded = result
                        self.accepted = (self.accepted and isinstance(encoded, dict) and encoded.get('ok') is True
                                         and {encoded.get('snapshot_id'), encoded.get('context_id'), encoded.get('export_id')} - {None} == ids
                                         and baseline_matches(encoded))
                    except (ValueError, TypeError, UnicodeError):
                        self.accepted = False

    def matches_protocol(self, result):
        from mcp.types import CallToolResult, TextContent
        if isinstance(result, CallToolResult):
            if result.isError:
                return False
            blocks = result.content
            if result.structuredContent is not None and result.structuredContent != self.expected:
                return False
        else:
            blocks = result[0] if isinstance(result, tuple) else result
            if isinstance(result, tuple) and result[1] is not None and result[1] != self.expected:
                return False
        if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], TextContent):
            return False
        try:
            blocks[0].text.encode('utf-8')
            if isinstance(result, CallToolResult):
                result.model_dump_json()
            elif isinstance(result, tuple):
                CallToolResult(content=blocks, structuredContent=result[1]).model_dump_json()
        except (UnicodeError, ValueError, TypeError):
            return False
        if isinstance(self.expected, str):
            return blocks[0].text == self.expected
        try:
            return json.loads(blocks[0].text) == self.expected
        except (TypeError, ValueError):
            return False

    def fail(self):
        if self.kind == 'export':
            if self.baseline_id is not None:
                return dict(ok=False, code='export_unavailable',
                            error='The saved export became unavailable before page delivery. Create a new export.')
            return dict(self.save_receipt or {}, ok=False, code='export_delivery_changed',
                        error='The export page could not be delivered. The saved file was not removed.')
        result = dict(ok=False, code=(self.kind or 'snapshot') + '_delivery_changed',
                      error='The saved state could not be delivered. Read the full form again.')
        if self.effects:
            result['table_effects'] = self.effects
        if self.protocol_stats is not None:
            result['protocol_stats'] = self.protocol_stats
        return result

    def finish(self, matches=True):
        if not self.has_work:
            return None
        if not matches or not self.accepted:
            return self.fail()
        if self.offline:
            return None if self.confirm(None,None) else self.fail()
        # A concurrent disconnect/reconnect may have completed during conversion.
        # Pool -> Store is the only lock order used across both resources.
        with self.pool.lock:
            cid = self.state.get('connection_id')
            registered = self.pool.entries.get(cid)
            if ((registered is not None and registered.state is self.state and not registered.starting
                 or self.pool.legacy_state() is self.state
                 or not cid and registered is None)
                    and self.state.get('client') is self.client
                    and self.confirm(self.state.get('_snapshot_owner'),
                                     getattr(self.client, '_snapshot_generation', None))):
                return None
            # Direct, bound handler tests do not use a Pool registration. They
            # finish synchronously inside the same binding (see operation).
        return self.fail()

    def confirm(self, owner, generation):
        if self.kind == 'export' and self.export_transport is not None:
            import _html_response
            if not _html_response.transport_live(self.client, self.export_transport):
                return False
        store = self.store or self.baseline_store
        return store.commit(self.token, owner, generation, closed=self.closed,
                            baseline_id=self.baseline_id, require_candidates=self.store is not None,
                            reader_id=self.reader)

    def cancel(self):
        # The worker may still be constructing its first candidate after an
        # asyncio cancellation. Mark this transaction closed even before it
        # has acquired a reservation; Store.add checks the flag under its lock.
        self.closed.set()
        if self.store is not None:
            self.store.cancel(self.token)


@contextmanager
def delivery(reader_id):
    tx = Delivery(reader_id)
    token = CURRENT.set(tx)
    reader_token = READER.set(reader_id)
    try:
        yield tx
    finally:
        tx.cancel()
        CURRENT.reset(token)
        READER.reset(reader_token)


@contextmanager
def request(reader_id, action):
    """Only the response-producing actions may reserve IDs for their delivery.

    Other actions still select the reader for historical access. Nested
    synchronous observations (for example a scenario's form description)
    have their own local delivery boundary, not the outer action's response.
    """
    if action in ('get_context', 'create_snapshot', 'compare_snapshot', 'delete_snapshot', 'list_snapshots',
                  'read_document', 'find_text','get_document_areas','get_document_images',
                  'save_baseline','check_baseline','compare_document','compare_files'):
        with delivery(reader_id) as tx:
            yield tx
    else:
        token = READER.set(reader_id)
        delivery_token = CURRENT.set(None)
        try:
            yield Delivery(reader_id)
        finally:
            CURRENT.reset(delivery_token)
            READER.reset(token)


def operation(fn):
    """Direct synchronous handlers have no later MCP/Python conversion boundary."""
    @wraps(fn)
    def run(runtime, *args, **kwargs):
        if CURRENT.get() is not None:
            return fn(runtime, *args, **kwargs)
        with delivery(LOCAL_READER) as tx:
            result = fn(runtime, *args, **kwargs)
            if tx.has_work and result.get('ok'):
                tx.note(result)
                owner, generation, _ = runtime._snapshots.identity(runtime)
                if not tx.accepted or not tx.confirm(owner, generation):
                    return tx.fail()
            return result
    return run
