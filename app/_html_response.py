"""MCP-only HTML addresses, tabular presentation and size-limited context pages."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import re
import threading

import _connections
import _refs
import _response


PAGE_CHARS = 12000
CAPABILITY = 'html_context_paging'
CURRENT = ContextVar('html_mcp_response', default=None)

ITEM_ACTIONS = frozenset({
    'get_html_context', 'click_html_element', 'set_html_value', 'focus_html_element',
    'send_html_keys', 'wait_html_element', 'download_html_file', 'select_html_file',
    'get_html_screenshot',
})
ACTIONS = ITEM_ACTIONS | {'wait_html_page'}
WITHIN_ACTIONS = frozenset({'get_html_context', 'click_html_element', 'set_html_value',
                            'focus_html_element', 'wait_html_element', 'download_html_file'})
_GUID = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
_RAW = re.compile(_GUID + ':' + _GUID)
_ALIAS = re.compile(r'h[0-9a-f]{12}-[0-9a-f]+')
_ROOT_PREFIX = re.compile(r'(?:(css|opts):)?(' + _GUID + r'):')
_AREA_PREFIX = re.compile(r'area:(' + _GUID + r'):(' + _GUID + r'):')


def transport_stamp(client):
    """Private receipt/capability provenance, including reuse of a TestClient."""
    if client is None:
        return None
    return vars(client).get('_html_response_epoch', 0), id(getattr(client, 's', None))


def _lock(client):
    # Real TestClients initialize this lock; stand-ins can initialize it lazily.
    lock = vars(client).get('_html_response_lock')
    if lock is None:
        lock = vars(client).setdefault('_html_response_lock', threading.Lock())
    return lock


def transport_live(client, stamp):
    return (client is not None and stamp == transport_stamp(client)
            and not vars(client).get('_html_response_closing', False)
            and _connections.client_connected(client))


class Registry(_refs.Registry):
    def __init__(self):
        super().__init__(_refs.LIMIT, prefix='h')

    def preview(self, tokens):
        """The exact aliases publish() will assign, without touching the LRU/counter."""
        if len(tokens) > self.limit:
            return None
        counter = self._counter
        refs = {}
        for token in tokens:
            entry = self._entries.get(token)
            if entry is not None:
                refs[token] = entry[0]
            else:
                counter += 1
                refs[token] = 'h' + self._namespace + '-' + format(counter, 'x')
        return refs


def _argument_slots(action, arguments):
    if action in ITEM_ACTIONS:
        yield arguments, 'item_ref'
    if action in WITHIN_ACTIONS and isinstance(arguments.get('within'), dict):
        yield arguments['within'], 'item_ref'
    if action == 'get_html_context':
        yield arguments, 'options_for'
        for area in arguments.get('areas') or []:
            yield from _scope_slots(area)
    if action == 'set_html_value':
        yield arguments, 'submitter_ref'
    if action in ('click_html_element', 'set_html_value') and isinstance(arguments.get('expect'), dict):
        yield from _scope_slots(arguments['expect'].get('element'))
    if action == 'wait_html_page':
        yield from _scope_slots(arguments.get('element'))


def _scope_slots(scope):
    if isinstance(scope, dict):
        yield scope, 'item_ref'
        if isinstance(scope.get('within'), dict):
            yield scope['within'], 'item_ref'


def _result_envelopes(result, action):
    """Walk only the declared HTML result containers, not DOM/user values."""
    yield result
    if (action == 'get_html_context' and result.get('ok') is True and result.get('presentation') == 'areas'
            and isinstance(result.get('items'), list)):
        for area in result['items']:
            if isinstance(area, dict):
                yield area
    for key in ('observation', 'last'):
        child = result.get(key)
        if isinstance(child, dict):
            yield from _result_envelopes(child, action)


def _collections(result, action):
    for envelope in _result_envelopes(result, action):
        if (action == 'get_html_context' and envelope.get('ok') is True
                and envelope.get('presentation') != 'areas' and isinstance(envelope.get('items'), list)):
            yield envelope, 'items'
        if isinstance(envelope.get('candidates'), list):
            yield envelope, 'candidates'


def _result_slots(result, action):
    for envelope in _result_envelopes(result, action):
        for key in ('item_ref', 'target_ref', 'scope_ref'):
            yield envelope, key
    for envelope, name in _collections(result, action):
        for row in envelope[name]:
            if isinstance(row, dict):
                yield row, 'item_ref'


def _normalize(result, action, *, changes=False, legacy_table=False):
    def rows(collection, legacy=False):
        if collection and all(isinstance(row, dict) and (legacy or all(
                v is None or type(v) in (str, bool, int, float) for v in row.values())) for row in collection):
            return _response._norm_rows(collection)
        return collection
    for envelope, key in _collections(result, action):
        envelope[key] = rows(envelope[key])
    if action == 'get_html_context' and changes:
        for key in ('added', 'modified', 'removed', 'moved'):
            if isinstance(result.get(key), list):
                # Preserve the existing atomic legacy table projection, including
                # its structured cell lists. Other HTML lists use the flat rule.
                result[key] = rows(result[key], legacy=legacy_table)


def coordinates_requested(client):
    call = CURRENT.get()
    return bool(call is not None and call.client is client and call.page_request)


def confirm_coordinates(client):
    call = CURRENT.get()
    if call is not None and call.client is client and transport_live(client, call.stamp):
        call.coordinates_confirmed = True


def origin(client):
    service = vars(client).get('_testpilot_service') or {}
    return (transport_stamp(client), service.get('html_instance'),
            (service.get('form') or {}).get('key'), vars(client).get('_html_namespace'))


def origin_current(client, witness):
    return (client is not None and isinstance(witness, tuple) and len(witness) == 4
            and bool(witness[1] or witness[2]) and witness[3] is not None
            and witness == origin(client) and transport_live(client, witness[0]))


def historical_result(result):
    """Keep observed data, but do not offer a former helper's window as a live address."""
    if not isinstance(result, dict) or not isinstance(result.get('diagnostics'), dict):
        return result
    out = dict(result, diagnostics=dict(result['diagnostics'], historical=True))
    if isinstance(out.get('window'), dict):
        window = dict(out['window'])
        key = window.pop('key', None)
        window.pop('ref', None)
        window.pop('handle', None)
        if key is not None:
            window['observed_key'] = key
        window['addressable'] = False
        out['window'] = window
    return out


def receipt_origin(client, stamp, *, witness=None, strict=False):
    call = CURRENT.get()
    if call is not None and call.client is client:
        if strict:
            call.strict_receipt = True
            call.receipt_witness = witness
        if stamp != call.stamp or (strict and not origin_current(client, witness)):
            call.aliases = False


def alias_transport_valid(client):
    call = CURRENT.get()
    return (call is None or call.client is not client or not call.bound_alias
            or transport_live(client, call.stamp))


def page_transport_valid(client):
    call = CURRENT.get()
    return (call is None or call.client is not client or not call.page_request
            or transport_live(client, call.stamp))


def extract_coordinates(client, result, *, requested=False):
    """Keep internal page coordinates out of snapshots, journals, JSON and Python results."""
    if not isinstance(result, dict):
        return result
    root = result.get('_page_origin')
    area_origins = []
    if '_page_origin' in result:
        result = {k: v for k, v in result.items() if k != '_page_origin'}
    if (result.get('ok') is True and result.get('presentation') == 'areas'
            and isinstance(result.get('items'), list)):
        items = []
        for area in result['items']:
            if isinstance(area, dict):
                area_origins.append(area.get('_page_origin'))
                items.append({k: v for k, v in area.items() if k != '_page_origin'})
            else:
                area_origins.append(None)
                items.append(area)
        result = dict(result, items=items)
    call = CURRENT.get()
    if requested and call is not None and call.client is client and call.paging and call.coordinates_confirmed:
        call.origins = root, area_origins
    return result


def _valid_origin(page, origin):
    if not isinstance(origin, dict) or not {'cursor_prefix', 'start', 'returned', 'total'} <= origin.keys():
        return False
    prefix, start, returned, total = (origin[k] for k in ('cursor_prefix', 'start', 'returned', 'total'))
    if (not isinstance(prefix, str) or not (_ROOT_PREFIX.fullmatch(prefix) or _AREA_PREFIX.fullmatch(prefix))
            or any(type(n) is not int for n in (start, returned, total))
            or not 0 <= start <= start + returned <= total <= (8 if page.get('presentation') == 'areas' else 500)
            or not isinstance(page.get('items'), list) or returned != len(page['items'])
            or returned > 100 or (returned == 0 and (start != 0 or total != 0))):
        return False
    end = start + returned
    if page.get('next_cursor') != (prefix + str(end) if end < total else None):
        return False
    # Fresh row/target references, unlike a caller's within scope, are issued
    # under this selection. They can also corroborate an otherwise cursorless
    # first page; never derive an offset or a cursor from a reference alone.
    area = _AREA_PREFIX.fullmatch(prefix)
    expected = {'cursor_prefix', 'start', 'returned', 'total'} | ({'area_name'} if area else set())
    if (set(origin) != expected or area and (not isinstance(origin['area_name'], str)
                                            or origin['area_name'] != page.get('name'))):
        return False
    selection = (area[1] if area else _ROOT_PREFIX.fullmatch(prefix)[2]).lower()
    refs = [page.get('target_ref')]
    refs.extend(row.get('item_ref') for row in page['items'] if isinstance(row, dict))
    return all(v.split(':', 1)[0].lower() == selection for v in refs
               if isinstance(v, str) and _RAW.fullmatch(v))


def _prefix_page(page, origin, count):
    if count == len(page['items']):
        return dict(page)
    end = origin['start'] + count
    return dict(page, items=page['items'][:count], next_cursor=origin['cursor_prefix'] + str(end))


class Call:
    def __init__(self, client, action, arguments):
        self.client, self.action = client, action
        self.stamp = transport_stamp(client)
        self.aliases = _response.REF_MODE == 'id'
        self.strict_receipt = False
        self.receipt_witness = None
        self.paging = action == 'get_html_context' and _response.DETAIL == 'compact'
        self.page_request = (self.paging and arguments.get('snapshot_id') is None
                             and not (arguments.get('item_ref') is not None and arguments.get('attrs') is True)
                             and arguments.get('presentation') not in ('page', 'file_selection'))
        self.coordinates_confirmed = False
        self.cursor = arguments.get('cursor')
        self.snapshot_compare = action == 'get_html_context' and arguments.get('snapshot_id') is not None
        self.family = ('opts' if arguments.get('options_for') is not None else
                       'css' if arguments.get('selector') is not None or arguments.get('exact') is True
                       or arguments.get('attrs') is True else None)
        self.origins = None, []
        self.registry = self.previous_registry = None
        self.bound_alias = False
        self.resolved_aliases = {}
        self.encoded = None

    @contextmanager
    def bind(self, arguments):
        self.bound_alias = any(isinstance(obj.get(key), str) and _ALIAS.fullmatch(obj[key])
                               for obj, key in _argument_slots(self.action, arguments))
        if not self.bound_alias and not self.page_request:
            yield
            return
        gate = vars(self.client).get('_html_response_request_lock') if self.client is not None else None
        if gate is not None and not gate.acquire(blocking=False):
            raise self._transport_error()
        try:
            self.check_transport()
            yield
        finally:
            if gate is not None:
                gate.release()

    def _transport_error(self):
        if self.bound_alias:
            return _refs.RefError('html_item_stale', 'The HTML reference expired. Read the field again.')
        return _refs.RefError('cursor_unavailable' if self.cursor else 'html_field_unavailable',
                              'The connection changed while reading the HTML field. Read the field again.')

    def check_transport(self):
        if (self.bound_alias or self.page_request) and not transport_live(self.client, self.stamp):
            raise self._transport_error()

    def resolve(self, arguments):
        slots = list(_argument_slots(self.action, arguments))
        if not any(isinstance(obj.get(key), str) and _ALIAS.fullmatch(obj[key]) for obj, key in slots):
            return arguments
        out = deepcopy(arguments)
        client = self.client
        if client is None:
            raise _refs.RefError('html_item_stale', 'The HTML reference expired. Read the field again.')
        with _lock(client):
            registry = vars(client).get('_html_response_refs')
            if not transport_live(client, self.stamp) or registry is None or registry.stamp != self.stamp:
                raise _refs.RefError('html_item_stale', 'The HTML reference expired. Read the field again.')
            for obj, key in _argument_slots(self.action, out):
                v = obj.get(key)
                if isinstance(v, str) and _ALIAS.fullmatch(v):
                    try:
                        obj[key] = registry.resolve(v)[0]
                        self.resolved_aliases[obj[key]] = v
                    except _refs.RefError:
                        raise _refs.RefError('html_item_stale', 'The HTML reference expired. Read the field again.') from None
        return out

    def _prepare_registry(self):
        client = self.client
        if not self.aliases or client is None:
            return
        with _lock(client):
            if not transport_live(client, self.stamp):
                return
            self.previous_registry = vars(client).get('_html_response_refs')
            if self.previous_registry is not None and self.previous_registry.stamp == self.stamp:
                self.registry = self.previous_registry
            else:
                self.registry = Registry()
                self.registry.stamp = self.stamp

    def _render(self, result, *, full_refs=False, measure=False):
        out = deepcopy(result)
        refs = None
        if not full_refs and self.registry is not None:
            slots = [(obj, key) for obj, key in _result_slots(out, self.action)
                     if isinstance(obj.get(key), str) and _RAW.fullmatch(obj[key])]
            tokens = dict.fromkeys(obj[key] for obj, key in slots)
            refs = self.registry.preview(tokens)
            if refs:
                for obj, key in slots:
                    obj[key] = refs[obj[key]]
        _normalize(out, self.action, changes=self.snapshot_compare)
        return out, refs, _response.respond(out) if measure else None

    def _coordinates(self, page):
        root, areas = self.origins
        if not _valid_origin(page, root):
            return False
        prefix = root['cursor_prefix']
        if self.cursor is None:
            match = _ROOT_PREFIX.fullmatch(prefix)
            if root['start'] != 0 or not match or match[1] != self.family:
                return False
        elif not isinstance(self.cursor, str) or self.cursor != prefix + str(root['start']):
            return False
        if page.get('presentation') == 'areas':
            match = _ROOT_PREFIX.fullmatch(prefix)
            if not match or match[1] or len(areas) != len(page['items']):
                return False
            seen = set()
            for area, origin in zip(page['items'], areas):
                if not isinstance(area, dict):
                    return False
                if area.get('ok') is not True:
                    continue
                if not _valid_origin(area, origin) or origin['start'] != 0:
                    return False
                nested = _AREA_PREFIX.fullmatch(origin['cursor_prefix'])
                if not nested or nested[1] != match[2] or nested[2] in seen:
                    return False
                if (page.get('document_id') is not None and area.get('document_id') is not None
                        and page['document_id'] != area['document_id']):
                    return False
                seen.add(nested[2])
        return True

    @staticmethod
    def _fit(build, count):
        """Find a verified nonempty prefix under budget, without assuming maximality."""
        low, high, best = 1, count, None
        while low <= high:
            middle = (low + high) // 2
            candidate = build(middle)
            if len(candidate[2]) <= PAGE_CHARS:
                best, low = candidate, middle + 1
            else:
                high = middle - 1
        return best

    def _paged(self, result):
        return self.paging and result.get('ok') is True and isinstance(result.get('items'), list)

    @staticmethod
    def _mark_oversize(candidate):
        value, refs, encoded = candidate
        if encoded is not None and len(encoded) > PAGE_CHARS:
            value = dict(value, page_size_exceeded=True)
            encoded = _response.respond(value)
        return value, refs, encoded

    def _page(self, result):
        complete = self._render(result, measure=self._paged(result))
        if complete[2] is None or len(complete[2]) <= PAGE_CHARS:
            return complete
        if not result['items'] or not self._coordinates(result):
            return self._mark_oversize(complete)
        root, areas = self.origins
        whole = lambda n: _prefix_page(result, root, n)
        best = self._fit(lambda n: self._render(whole(n), measure=True), len(result['items']) - 1)
        if best is not None:
            return best
        first = whole(1)
        if result.get('presentation') == 'areas' and first['items'][0].get('ok') is True:
            area = first['items'][0]
            if len(area['items']) > 1:
                nested = lambda n: dict(first, items=[_prefix_page(area, areas[0], n)])
                best = self._fit(lambda n: self._render(nested(n), measure=True), len(area['items']) - 1)
                if best is not None:
                    return best
                first = nested(1)
        return self._mark_oversize(self._render(first, measure=True))

    def present(self, result):
        if not isinstance(result, dict):
            return result
        if self.strict_receipt and not origin_current(self.client, self.receipt_witness):
            self.aliases = False
            result = historical_result(result)
        self._prepare_registry()
        out, refs, encoded = self._page(result)
        client = self.client
        if client is not None:
            with _lock(client):
                if transport_live(client, self.stamp) and (
                        not self.strict_receipt or origin_current(client, self.receipt_witness)):
                    if not refs:
                        self.encoded = encoded
                        return out
                    if (vars(client).get('_html_response_refs') is self.previous_registry
                            and self.registry.preview(refs) == refs):
                        self.registry.publish(dict.fromkeys(refs))
                        client._html_response_refs = self.registry
                        self.encoded = encoded
                        return out
        # A closed/replaced transport must not lose any already-read rows or
        # publish historical aliases under its replacement namespace.
        if self.strict_receipt and not origin_current(client, self.receipt_witness):
            result = historical_result(result)
        out, _, self.encoded = self._mark_oversize(self._render(result, full_refs=True, measure=self._paged(result)))
        return out


def begin(client, action, arguments):
    if action in ACTIONS and (_response.FORMAT == 'toon' or
            action in ('click_html_element', 'set_html_value', 'focus_html_element') and (
                arguments.get('request_id') is not None or arguments.get('diagnostics') is True
                or arguments.get('visible_only') is True or arguments.get('ready_timeout'))):
        call = Call(client, action, arguments)
        if _response.FORMAT != 'toon':
            # Keep provenance for optional native window addresses in JSON too.
            call.aliases = call.paging = call.page_request = False
        return call
    return None
