"""Native list search with bounded observation of the resulting rows."""
from collections import Counter
from contextvars import ContextVar
import math
import time

import _field_batches as B
import _keyboard
import _row_boundary as Boundary
import _row_search
from _table_details import transport_stamp
import tc1c


def require(result):
    if not result.get('ok'):
        raise B.Failure(result.get('code', 'search_failed'),
                        result.get('error', 'The list search action failed.'), details={'cause': result})
    return result


def search_fields(S, objects, key):
    # The actual addition may be nested in the table's command bar. A similarly
    # named control elsewhere on the form does not establish an association.
    found = []
    for obj in objects:
        if obj.get('class') != 'Additional' or obj.get('type') != 'SearchStringRepresentation' or not obj.get('handle'):
            continue
        parent = S._collection_parent(obj.get('key', ''))
        while parent and S._key_class(parent) != 'Table':
            parent = S._collection_parent(parent)
        if parent == key:
            found.append(obj)
    return found


def fingerprint(result):
    rows, count = result.get('rows'), result.get('row_count')
    count_valid = ((count is None and result.get('truncated') is True)
                   or (type(count) is int and isinstance(rows, list) and count >= len(rows)
                       and result.get('truncated') == (count > len(rows))))
    if (not isinstance(rows, list) or not count_valid
            or type(result.get('truncated')) is not bool
            or any(not isinstance(row, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                  for k, v in row.items()) for row in rows)):
        raise B.Failure('rows_unavailable', 'The table did not return a usable row set.')
    # Selection order is not guaranteed. Preserve duplicate rows and native
    # highlighting: appearance of highlighting is itself an observable change.
    schema = tuple((o.get('key'),o.get('handle'),o.get('name'),o.get('column_key'),o.get('shared_group'))
                   for o in result.get('column_details',[]))
    return count, result['truncated'], Counter(tuple(sorted(row.items())) for row in rows), schema, result.get('column_integrity')


_SEARCH_READ = ContextVar('list_search_row_observation', default=None)


def _shortages(c):
    stamp, shortages = getattr(c, '_list_clear_shortages', (None, None))
    return shortages if stamp == transport_stamp(c) else {}


def _address(key, handle):
    return key, handle.lower() if handle else handle


def _forget_shortage(c, key, handle):
    _shortages(c).pop(_address(key, handle), None)


def verify_read_coverage(S, c, key, handle, count, guard):
    """Public reads respect a shortage already witnessed on this list."""
    address = _address(key, handle)
    observation = _SEARCH_READ.get()
    if observation is not None and observation[0] is c and observation[1] == address:
        coverage = observation[2]
        if coverage is not None:
            coverage.check_connection()
            coverage.read_count = count
        return
    if address not in _shortages(c):
        return
    coverage = ClearCoverage(S, c, dict(key=key, handle=handle), {}, allow_refresh=False)
    coverage.verify(count, guard, stable=False)


class ClearCoverage:
    """Keep the evidence of a selection shortage on the affected live table."""
    def __init__(self, S, c, target, result, *, allow_refresh=True):
        self.S, self.c, self.result = S, c, result
        self.target = {key: target[key] for key in ('key', 'handle')}
        self.address = _address(**self.target)
        self.transport = transport_stamp(c)
        self.shortages = _shortages(c)
        self.largest_count = 0
        self.last_count = None
        self.read_count = None
        self.stage = None
        self.allow_refresh = allow_refresh

    def check_connection(self):
        if transport_stamp(self.c) != self.transport:
            raise B.Failure('connection_changed', 'The list connection changed during observation.')

    def remember_shortage(self, count):
        evidence = {'earlier_row_count': self.largest_count, 'stable_row_count': count,
                    'required_row_count': self.largest_count}
        self.shortages[self.address] = evidence
        self.c._list_clear_shortages = (self.transport, self.shortages)
        return evidence

    def observe_failure(self, exc):
        # Preserve evidence obtained before an interrupted stabilization.
        # A transport timeout must not be followed by extra protocol reads.
        if transport_stamp(self.c) != self.transport:
            return
        cause = exc.details.get('cause', {}) if isinstance(exc, B.Failure) else {}
        if isinstance(exc, B.Failure) and exc.code == 'selection_cleanup_failed':
            count = self.read_count
            if count is None:
                count = cause.get('row_count')
            if type(count) is int and count >= 0:
                self.last_count = count
        if self.last_count is not None and self.last_count < self.largest_count:
            prior = self.shortages.get(self.address)
            if prior is None:
                self.remember_shortage(self.last_count)
            elif cause.get('code') != 'search_state_changed':
                prior['required_row_count'] = max(prior['required_row_count'], self.largest_count)

    def criteria(self, nodes):
        from _list_search_state import observe, sources

        S, c = self.S, self.c
        key = self.target['key']
        state = {}
        for source in sources(S, nodes, B.owner(S, key), key):
            if source['association'] != 'table':
                continue
            observed = observe(S, c, source)
            value = (Counter(observed['items']) if observed['items'] is not None
                     else observed['text'])
            state[(*_address(source['key'], source['handle']), source['role'])] = value
        return state

    def verify(self, count, guard, *, stable=True):
        from _list_ui import UI, fail, safe

        self.check_connection()
        prior = self.shortages.get(self.address)
        earlier = prior['earlier_row_count'] if prior else self.largest_count
        required = max(prior['required_row_count'], self.largest_count) if prior else earlier
        smaller = required and (count is None or count < required)
        if not prior and not smaller:
            return False
        failure = B.Failure('row_coverage_unverified',
                            'After clearing the search, selection returned fewer rows. Refresh or reopen the list.',
                            details={'earlier_row_count': earlier,
                                     'stable_row_count': prior['stable_row_count'] if prior else count})
        if prior and count != prior['stable_row_count']:
            failure.details['observed_row_count'] = count
        if required > earlier:
            failure.details['required_row_count'] = required
        try:
            # Only a new decrease in this operation can trigger a refresh.
            pending = prior if prior is not None else self.remember_shortage(count)
            nodes = Boundary.table_nodes(self.S, self.c, self.target)
            self.check_connection()
            mode = Boundary.view_mode(self.S, self.c, self.target, nodes) if nodes is not None else None
            self.check_connection()
            refreshed = self.result.get('list_refreshed')
            if refreshed and prior and mode in ('list', 'tree'):
                prior['changed_view'] = mode
            if mode in ('list', 'tree') and not refreshed and mode != pending.get('changed_view'):
                guard()
                self.check_connection()
                self.shortages.pop(self.address)
                self.largest_count = count or 0
                return False
            if prior:
                if 'criteria' in prior and (nodes is None or self.criteria(nodes) != prior['criteria']
                        or prior['mode'] is not None and mode != prior['mode']
                        or prior.get('changed_view') is not None and mode == prior['changed_view']):
                    fail('search_state_changed', 'The list criteria or view could not be confirmed after refreshing.')
                guard()
                self.check_connection()
                if smaller:
                    prior['required_row_count'] = required
                    raise failure
                if stable:
                    self.shortages.pop(self.address)
                return False
            if count is None or not self.allow_refresh or not Boundary.folder_risk(self.S, self.target, mode, nodes):
                raise failure
            self.stage = 'refresh_list'
            ui = UI(self.S, self.c, **self.target)
            frame = ui.source_frame(activate=False, read_only=True)
            if self.S._cell_flag(self.c, self.S.G.CURRENT_ENABLE, **self.target) is not True:
                fail('target_not_interactive', 'The list is not enabled.')
            pending['mode'] = mode
            pending['criteria'] = self.criteria(nodes)
            button = ui.command('refresh')
            guard()
            ui.source_guard()
            self.check_connection()
            frame.call('click', button)
            self.check_connection()
        except (B.Failure, tc1c.OperationError) as exc:
            if exc is failure or not safe(self.c) or getattr(exc, 'code', None) == 'connection_changed':
                raise
            failure.details['cause'] = B.error(exc)
            raise failure from exc
        self.result['list_refreshed'] = True
        self.stage = None
        return True


class Search:
    def __init__(self, S, c, key, handle, text, max_rows, settle_time, columns=None):
        self.S, self.c = S, c
        self.target = dict(key=key, handle=handle)
        self.text, self.max_rows, self.settle_time = text, max_rows, settle_time
        self.columns = columns
        self.stage = 'check_target'
        self.coverage = None
        self.result = dict(ok=False, target=key, text=text, input_attempted=False,
                           rows_stable=False, complete=False, rows=[], row_count=None)

    def check_time(self):
        if time.monotonic() >= self.c._io_deadline:
            raise TimeoutError('List search deadline expired.')

    def call(self, action, obj, **kw):
        self.check_time()
        return require(getattr(self.S, 'tc_' + action)(key=obj['key'], handle=obj['handle'], **kw))

    def active(self):
        self.check_time()
        self.S._cell_window(self.c, self.window)

    def readable_fields(self, candidates):
        readable = []
        for candidate in candidates:
            try:
                before = self.call('get_edit_text', candidate).get('text')
            except B.Failure as exc:
                # Generated placeholders may refuse GetEditText even though the
                # explicitly placed search addition is readable.
                if exc.code in ('unsupported_element_type', 'unsupported_receiver'):
                    continue
                raise
            if not isinstance(before, str):
                raise B.Failure('search_text_unavailable', 'The current search text could not be read.')
            readable.append((candidate, before))
        return readable

    def changed_window(self, active, previous_windows):
        S, c = self.S, self.c
        key = active.get('key')
        if key and key not in previous_windows:
            self.check_time()
            forms = [o for o in S._search_objects(c, key) if o.get('class') == 'ManagedForm']
            if (len(forms) == 1 and forms[0].get('form_name') == 'UniversalListFindExtForm'
                    and S._collection_parent(forms[0]['key']) == key):
                # Only the new native search dialog belongs to this operation.
                # Never close an existing dialog or an arbitrary application form.
                self.stage = 'close_search_dialog'
                self.check_time()
                S._cell_window(c, key)
                closed = S.tc_close_window(key=key)
                self.result['dialog_closed'] = closed.get('ok') is True
                require(closed)
                self.active()
                raise B.Failure('search_dialog_required',
                                'The table opened the advanced search dialog instead of a search string. '
                                'The dialog was closed without entering text. Use get_list_search_fields and search_advanced.')
        raise B.Failure('search_window_changed',
                        'The active window changed while locating the search string. No text was entered; inspect the active window.',
                        details={'active_window': key})

    def external_field(self, obj, form_key):
        S, c = self.S, self.c
        self.stage = 'locate_search_field'
        self.check_time()
        objects = S._search_objects(c, form_key)
        external = [o for o in search_fields(S, objects, None) if B.owner(S, o['key']) == form_key]
        readable = self.readable_fields(external)
        if not readable:
            raise B.Failure('search_field_unavailable', 'The table has no readable standard search-string control.')
        form = S._ref_live_object(c, form_key)
        if not form or not form.get('handle'):
            raise B.Failure('form_unavailable', 'The owning form is no longer available.')
        # Fail for remote/unavailable clients before changing focus.
        try:
            _keyboard._local_process(c)
        except _keyboard.KeyboardError as exc:
            raise B.Failure(exc.code, str(exc), details=exc.details) from exc
        self.check_time()
        previous_windows = {o['key'] for o in S._read_open_windows(c)}
        S._table_activate(c, obj['key'], obj['handle'], self.window)
        self.call('send_keys', obj, keys=['CTRL', 'F'])
        self.result['search_shortcut_sent'] = True
        until = min(c._io_deadline, time.monotonic() + 3)
        while True:
            self.check_time()
            active = require(S._window(c))
            if active.get('key') != self.window:
                self.changed_window(active, previous_windows)
            focused = self.call('get_current_element', form).get('item', [])
            if len(focused) == 1:
                selected = next((o for o, _ in readable if o['key'] == focused[0].get('key')
                                 and o['handle'] == focused[0].get('handle')), None)
                if selected:
                    self.active()  # An inactive form can report its remembered focus.
                    B.live(S, c, selected)
                    current = self.readable_fields([selected])
                    if current:
                        return current[0]
                    raise B.Failure('search_text_unavailable', 'The focused search string is no longer readable.')
            if time.monotonic() >= until:
                raise B.Failure('search_field_unavailable',
                                'The table did not focus a readable external search string. No text was entered.')
            time.sleep(min(0.1, max(0, until - time.monotonic())))

    def prepare(self):
        S, c = self.S, self.c
        self.check_time()
        obj = B.live(S, c, self.target)
        if obj.get('class') != 'Table':
            raise B.Failure('invalid_table', 'Search requires a list table.')
        form = B.owner(S, obj['key'])
        self.window = S._cell_window(c)
        if not form or S._collection_parent(form) != self.window:
            raise B.Failure('inactive_window', 'Activate the window containing the list first.')
        for action, slot in (('is_visible', 'visible'), ('is_enabled', 'enabled')):
            if self.call(action, obj).get(slot) is not True:
                raise B.Failure('target_not_interactive', 'The list must be visible and enabled.')
        B.ensure_pending(S, c, None)
        B.ensure_area_pending(S, c, form)
        if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, obj['key'], obj['handle']) is not False:
            raise B.Failure('row_edit_pending', 'Finish or cancel row editing before searching.')
        children = S._search_objects(c, obj['key'])
        readable = self.readable_fields(search_fields(S, children, obj['key']))
        if len(readable) > 1:
            raise B.Failure('search_field_unavailable', 'The table has no unique readable standard search-string control.')
        if readable:
            self.field, before = readable[0]
            # Checks unfinished input in another table/document before focus moves.
            S._table_activate(c, obj['key'], obj['handle'], self.window)
        else:
            self.field, before = self.external_field(obj, form)
        self.result.update(text_before=before, search_field=self.field.get('name'))

    def check_text(self):
        self.active()
        B.live(self.S, self.c, self.target)
        B.live(self.S, self.c, self.field)
        actual = self.call('get_edit_text', self.field).get('text')
        if actual != self.text:
            raise B.Failure('search_text_changed', 'The search field does not contain the requested text.',
                            details={'actual_text': actual})

    def run(self, titles, text_format):
        self.prepare()
        self.active()
        B.live(self.S, self.c, self.field)
        self.stage = 'enter_search'
        self.result['input_attempted'] = True
        # A standard addition may be hidden while still accepting native InputText.
        # Empty text uses the existing Clear action and resets this search string.
        self.call('input_text', self.field, text=self.text, finish=False)
        self.stage = 'wait_for_rows'
        address = _address(**self.target)
        new_scope = (address if self.text and self.text != self.result['text_before']
                     and address in _shortages(self.c) else None)
        if not self.text and not self.S._guid_available(self.c, self.S.G.DESELECT_ALL_ROWS):
            self.coverage = ClearCoverage(self.S, self.c, self.target, self.result)
        options = dict(max_rows=self.max_rows, settle_time=self.settle_time,
                       columns=self.columns, text_format=text_format)
        rows = stable_rows(self.c, options, titles, self.check_text,
                           lambda **kw: self.call('read_rows', self.target, **kw), coverage=self.coverage,
                           new_scope=new_scope)
        if new_scope is not None:
            _forget_shortage(self.c, **self.target)
        self.result.update(rows, ok=True, verification='search_text_and_stable_rows', settle_time=self.settle_time)
        return self.result


def run(S, c, key, handle, text, max_rows=500, timeout=180, settle_time=2, columns=None, text_format='plain'):
    empty = dict(ok=False, target=key, input_attempted=False, rows_stable=False, complete=False)
    if type(text) is not str or any(ch in text for ch in ('\0', '\r', '\n')):
        return dict(empty, code='invalid_search', error='text must be one line; empty text clears the search.')
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        return dict(empty, code='invalid_row_limit', error='max_rows must be an integer from 1 to 10000.')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        return dict(empty, code='invalid_timeout', error='timeout must be greater than 0 and at most 3600 seconds.')
    if type(settle_time) not in (int, float) or not math.isfinite(settle_time) or not 0 < settle_time < timeout:
        return dict(empty, code='invalid_settle_time', error='settle_time must be greater than 0 and less than timeout.')
    try:
        columns = _row_search.output_options(columns, text_format)
    except _row_search.OutputError as exc:
        return dict(empty, code=exc.code, error=str(exc))
    search = Search(S, c, key, handle, text, max_rows, settle_time, columns)
    saved = getattr(c, '_io_deadline', None)
    c._io_deadline = min(saved if saved is not None else float('inf'), time.monotonic() + timeout)
    try:
        titles = _row_search.output_titles(S, c, key, columns)
        return search.run(titles, text_format)
    except _row_search.OutputError as exc:
        return dict(search.result, ok=False, rows=[], code=exc.code, error=str(exc))
    except Exception as exc:
        failure = (dict(code='search_timeout', error='Search observation timed out. Inspect the list before continuing.')
                   if isinstance(exc, TimeoutError) or time.monotonic() >= c._io_deadline else B.error(exc))
        stage = search.coverage.stage if search.coverage and search.coverage.stage else search.stage
        return dict(search.result, **failure, stage=stage)
    finally:
        c._io_deadline = saved
        S._refs.for_client(c).remember(key, handle)


# Native advanced search is intentionally separate from Search.prepare: it
# never types into an inferred external search string or sends Ctrl+F.
_MATCHES = {
    'starts_with': ('По началу строки', 'At the beginning of line'),
    'contains': ('По части строки', 'Anywhere in line'),
    'exact': ('По точному совпадению', 'Exact match'),
}


def stable_rows(c, options, titles, guard, read, *, coverage=None, new_scope=None):
    from _list_ui import check
    previous = None
    address = coverage.address if coverage is not None else new_scope
    token = _SEARCH_READ.set((c, address, coverage)) if address is not None else None
    try:
        while True:
            guard()
            if coverage is not None:
                coverage.read_count = None
            rows = read(max_rows=options.get('max_rows',500),text_format='raw',
                        **({'columns':options['columns']} if options.get('columns') is not None else {}))
            guard()
            stamp = fingerprint(rows)
            count = rows['row_count']
            if coverage is not None and count is not None:
                coverage.last_count = count
                coverage.largest_count = max(coverage.largest_count, count)
            if stamp == previous:
                check(c)
                if coverage is not None and coverage.verify(count, guard):
                    previous = None
                    continue
                out = {k:rows[k] for k in ('rows','row_count','returned_rows','truncated',
                       'selection_cleared','cursor_repositioned','column_details','column_groups','column_integrity') if k in rows}
                out['rows'] = _row_search.project(out['rows'],options.get('columns'),options.get('text_format','plain'),
                    [*titles,*(d.get('column_key') for d in out.get('column_details',[]))])
                return dict(out,rows_stable=True,complete=not rows['truncated'],scope='selectable_rows')
            previous = stamp
            check(c)
            time.sleep(min(options.get('settle_time',2),max(0,c._io_deadline-time.monotonic())))
    except Exception as exc:
        if coverage is not None:
            coverage.observe_failure(exc)
        raise
    finally:
        if token is not None:
            _SEARCH_READ.reset(token)


def status_caption(field, items):
    """Resolve one displayed item without guessing a field/value boundary."""
    from _list_ui import fail
    prefix = field + ': '
    candidates = [item for item in items if item.startswith(prefix) and item != prefix]
    if not candidates:
        fail('search_condition_unavailable','No displayed status item matches this search field.',status_items=items)
    if len(candidates) != 1 or candidates[0].count(': ') != 1:
        fail('ambiguous_search_condition','Use the exact displayed item on the addressed view-status addition.',status_items=items)
    return candidates[0]


class ListStatus:
    def __init__(self, scope, key, handle):
        self.scope = scope
        self.S, self.c = scope.S, scope.c
        self.table = self.S._minor_ui.Target(scope,key,handle,cls='Table')
        self.slot = None
        self.ready(refresh=False)
        self.source = self.slot_object()
        self.slot = scope.pin_address(self.source)

    def ready(self, *, refresh=True):
        from _list_ui import fail
        obs = self.table.flags(refresh=refresh)
        if obs.flag(self.table.obj,self.S.G.CURRENT_MODE_IS_EDIT):
            fail('row_edit_pending','Finish or explicitly cancel editing the list row first.')
        self.table.pending(refresh=False,clean_table=self.table.obj['key'])

    def slot_object(self):
        from _list_ui import fail
        key = self.table.obj['key']
        children = self.scope.structure(key,recursive=False)
        slots = [child for child in children if child.get('class') == 'Additional'
                 and child.get('type') == 'ViewStatusRepresentation' and self.S._collection_parent(child['key']) == key]
        if self.slot is not None:
            if len(slots) != 1 or not self.S._minor_ui.same(slots[0],self.source):
                fail('search_state_changed','The original view-status addition changed.')
            self.scope.live(self.slot,roots=self.table._roots,cache={slots[0]['key']:slots[0]})
        elif len(slots) > 1:
            fail('ambiguous_search_source','The table has multiple direct view-status additions.')
        elif not slots or not slots[0].get('handle'):
            fail('search_source_unavailable','No direct view-status addition belongs to this table. Read get_list_search_state and use delete_view_status_item on the identified addition.',
                 suggested_action='get_list_search_state')
        return slots[0]

    def guard(self):
        # Flags also prove the active page and the enclosing form/group chain.
        self.table.flags()
        self.slot_object()

    def items(self, *, ready=False):
        from _list_ui import fail
        from _choice_search import decode_status
        if ready:
            self.slot_object()
        else:
            self.guard()
        source = self.source
        raw = self.scope.observation().native(self.S.G.GET_VIEW_STATUS_ITEM_TEXTS,source,middle=self.S.RC)
        try:
            items = decode_status(raw,source['key'])
        except ValueError as exc:
            fail('search_source_unavailable',str(exc))
        self.guard()
        return items


def clear_one(scope,key,handle,options):
    from _list_ui import error, fail, observe_sends
    import tc1c

    S,c = scope.S,scope.c
    field = options['search_field']
    out = dict(ok=False,target=key,search_field=field,submitted=False,clear_verified=None,
               input_attempted=False,stage='check_target')
    source = None
    attempted = False
    address = _address(key, handle)
    shortages = _shortages(c)
    prior = None

    def sent(client,guid,address,kind):
        nonlocal attempted
        if client is c and guid==S.G.DELETE_VIEW_STATUS_ITEM and address==source['key'] and kind=='action':
            attempted = True
            out['submitted'] = None

    try:
        titles = _row_search.output_titles(S,c,key,options.get('columns')) if options['return_rows'] else None
        state = ListStatus(scope,key,handle)
        source = state.source
        initial = state.items()
        before = Counter(initial)
        caption = status_caption(field,initial)
        expected = before - Counter([caption])

        def verify():
            state.ready()
            if Counter(state.items(ready=True)) != before:
                fail('search_state_changed','The displayed search items changed before removal.')

        out['stage'] = 'submit'
        scope.refused_pair = None
        with scope.final_guard(S.G.DELETE_VIEW_STATUS_ITEM,source,verify,verified_receiver=True), observe_sends(c,sent):
            S._minor_ui.pair(S,c,S.G.DELETE_VIEW_STATUS_ITEM,source,middle=tc1c.mk_choice(caption))
        out.update(submitted=True,stage='observe_search')
        observe_until = min(scope.deadline,time.monotonic()+options['settle_time'])
        while True:
            after = state.items()
            observed = Counter(after)
            if observed == expected:
                break
            if observed != before or time.monotonic() >= observe_until:
                out['clear_verified'] = False
                fail('search_clear_unconfirmed','The view-status items did not change as requested.',status_items=after)
            scope.sleep(min(.1,max(0,observe_until-time.monotonic())))
        out.update(clear_verified=True,removed_item=caption)
        prior = shortages.pop(address, None)
        if options['return_rows']:
            out['stage'] = 'read_rows'
            coverage = None
            if not S._guid_available(c, S.G.DESELECT_ALL_ROWS):
                coverage = ClearCoverage(S, c, dict(key=key, handle=handle), out, allow_refresh=False)
            rows = stable_rows(c,options,titles,state.guard,
                               lambda **kw: require(S.tc_read_rows(key,handle,**kw)), coverage=coverage)
            out['stage'] = 'recheck_status'
            after = state.items()
            if Counter(after) != expected:
                fail('search_state_changed','The search items changed while reading the resulting rows.',status_items=after)
            out.update(rows)
        out.update(ok=True,status_items=after)
    except Exception as exc:
        if prior is not None and _shortages(c) is shortages:
            shortages.setdefault(address, prior)
        if (attempted and source is not None and isinstance(exc,tc1c.OperationError)
                and scope.refused_pair == (S.G.DELETE_VIEW_STATUS_ITEM,source['key'],source['handle'])
                and scope.pair is None and out['submitted'] is None):
            out['submitted'] = False
        detail = error(c,exc,'search_timeout') if isinstance(exc,TimeoutError) else S._minor_ui.error(exc)
        out.update(detail,ok=False,target=key,complete=False)
    out['changes_started'] = attempted and out['submitted'] is not False
    return out


def advanced(S, c, key, handle, action, *, choice_probe=False, **options):
    from _list_ui import UI, budget, check, error, safe, fail
    import _list_settings as L
    import _selection_proof as P
    import tc1c

    out = dict(ok=False, target=key, submitted=False, input_attempted=False)
    try:
        opts = L.validate_options(action, options)
    except Exception as exc:
        return dict(out, **error(c, exc))
    ui = UI(S, c, key, handle)
    ui.strict_choice=choice_probe
    timeout = opts.get('timeout', 180)
    with budget(S, c, timeout):
        frame = None
        coverage = None
        try:
            parent = ui.source_frame()
            target = ui.target
            field = opts.get('search_field')
            titles = (_row_search.output_titles(S, c, key, opts.get('columns'))
                      if action != 'get_list_search_fields' and opts.get('return_rows', True) else None)

            def status():
                if not S._guid_available(c, S.G.GET_VIEW_STATUS_ITEM_TEXTS):
                    return None
                parent.refresh()
                candidates = []
                tables = [o for o in parent.objects if o.get('class') == 'Table']
                for obj in parent.objects:
                    if obj.get('class') != 'Additional' or obj.get('type') != 'ViewStatusRepresentation':
                        continue
                    owner = S._collection_parent(obj['key'])
                    while owner and S._key_class(owner) not in ('Table', 'ManagedForm'):
                        owner = S._collection_parent(owner)
                    if owner == key or owner == parent.form['key'] and len(tables) == 1:
                        candidates.append(obj)
                if len(candidates) != 1:
                    return None
                try:
                    values = parent.call('get_view_status_item_texts', candidates[0]).get('items')
                except (B.Failure, tc1c.OperationError):
                    return None
                return values if isinstance(values, list) and all(isinstance(v, str) for v in values) else None

            def submit(button, owner):
                ui.stage = 'submit'
                def sent(client, guid, address, kind):
                    if client is c and guid == S.G.CLICK and address == button['key'] and kind == 'action':
                        out['submitted'] = None
                        ui.changes_started = True
                token = tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(), sent))
                try:
                    owner.call('click', button)
                    # Actual close/readback follows; a successful click alone
                    # is not proof of an accepted Find dialog.
                    out['submitted'] = None
                finally:
                    tc1c.COMMAND_OBSERVERS.reset(token)

            previous_status = (status() if action == 'search_advanced' and not choice_probe
                               and _address(key, handle) in _shortages(c) else None)
            if action == 'clear_list_search':
                button = ui.command('clear')
                submit(button, parent)
                ui.source_guard()
                out['submitted'] = True
                out['clear_verified'] = None
                # Empty ViewStatusRepresentation is not proof of absence. It
                # may contain user filters or omit criteria altogether.
            else:
                ui.stage = 'open_search'
                button = ui.command('find')
                frame = ui.open_dialog(parent, lambda: parent.call('click', button),
                    ('UniversalListFindExtForm',), (('FieldSelector', 'EditField'), ('Pattern', 'EditField'),
                     ('CompareType', 'EditField'), ('Find', 'Button'), ('Cancel', 'Button')))
                if choice_probe:out['dialog_opened']=True
                ui.stage = 'read_fields'
                selector = frame.one('FieldSelector')
                fields = [r['text'] for r in P.collection(S, c, selector, choices=True, exact_receiver=True)]
                if action == 'get_list_search_fields' or choice_probe:
                    out['fields'] = fields
                if field is not None:
                    if fields.count(field) != 1:
                        fail('search_field_unavailable', 'Specify one exact displayed search field.', fields=fields)
                    ui.stage = 'select_field'
                    ui.choose(frame, selector, field)
                    frame.refresh()
                    if frame.call('get_text', frame.one('FieldSelector')).get('text') != field:
                        fail('search_field_unavailable', 'The selected search field could not be verified.')
                    compare = frame.one('CompareType')
                    editable = S._cell_flag(c, S.G.CURRENT_ENABLE, **P.address(compare))
                    if type(editable) is not bool:
                        fail('search_match_unavailable', 'The comparison control state could not be read.')
                    available = ([r['text'] for r in P.collection(S, c, compare, choices=True, exact_receiver=True)]
                                 if editable else [])
                    matches = {k: values[0] for k, names in _MATCHES.items()
                               if len(values := [v for v in available if v in names]) == 1}
                    display = frame.call('get_text', compare).get('text')
                    out.update(search_field=field, pattern=frame.call('get_text', frame.one('Pattern')).get('text'))
                    if action == 'get_list_search_fields':
                        out.update(match_editable=editable, matches=list(matches) if editable else [],
                                   current_match=next((k for k, names in _MATCHES.items() if display in names), None))
                    if action == 'search_advanced':
                        mode = opts.get('match')
                        if not editable and mode is not None:
                            fail('search_match_unavailable', 'This field uses its own comparison and cannot change match.')
                        if editable:
                            mode = mode or 'contains'
                            if mode not in matches:
                                fail('search_match_unavailable', 'The field does not offer that comparison.', matches=list(matches))
                            if display != matches[mode]:
                                ui.choose(frame, compare, matches[mode], drop=False)
                            frame.refresh()
                            if frame.call('get_text', frame.one('CompareType')).get('text') != matches[mode]:
                                fail('search_match_unavailable', 'The comparison was not confirmed.')
                        ui.stage = 'enter_pattern'
                        pattern = frame.one('Pattern')
                        requested = opts['text']
                        out['input_attempted'] = True
                        entered = frame.call('input_text', pattern, text=requested)
                        frame.refresh()
                        actual = frame.call('get_text', frame.one('Pattern')).get('text')
                        numeric = (not editable and entered.get('verification') == 'numeric_equivalent' and
                                   entered.get('data_presentation') == actual and S._numeric_equivalent(requested, actual))
                        if (not isinstance(actual, str) or not (actual == requested or numeric)
                                or entered.get('edit_finished') is not True and entered.get('committed') is not True):
                            fail('search_pattern_unconfirmed', 'The search pattern was not accepted. Inspect or finish the search dialog.',
                                 actual_pattern=actual)
                        if frame.call('get_text', frame.one('FieldSelector')).get('text') != field or (
                                mode is not None and frame.call('get_text', frame.one('CompareType')).get('text') != matches[mode]):
                            fail('search_pattern_unconfirmed', 'The field or comparison changed while entering the pattern.')
                        out.update(text=requested, pattern=actual, match=mode, input_verified=True)
                        submit(frame.one('Find', 'Button'), frame)
                        ui.closed(frame, parent, lambda: out.update(submitted=True))
                        frame = None
                        ui.source_guard()
                        out['submitted'] = True
                if action == 'get_list_search_fields':
                    ui.stage = 'close_search'
                    frame.close('Cancel', parent)
                    frame = None
                    out.update(ok=True, dialog_closed=True)
                    return out
            ui.stage = 'observe_search'
            # The strict choice reader observes its own exact raw status before
            # and after the submitted criterion, not this public projection.
            values = None if choice_probe else status()
            if values is not None:
                out['status_items'] = values
            new_scope = None
            if action == 'search_advanced':
                out['criterion_observed'] = True if values and f"{field}: {out['pattern']}" in values else None
                if (out['criterion_observed'] and previous_status is not None
                        and Counter(values) != Counter(previous_status)):
                    new_scope = _address(key, handle)
            if opts.get('return_rows', True):
                if action == 'clear_list_search' and not S._guid_available(c, S.G.DESELECT_ALL_ROWS):
                    coverage = ClearCoverage(S, c, target, out)
                rows = stable_rows(c,opts,titles,ui.source_guard,lambda **kw: parent.call('read_rows',target,**kw),
                                   coverage=coverage,new_scope=new_scope)
                if new_scope is not None and Counter(status() or ()) != Counter(values):
                    fail('search_state_changed', 'The search criteria changed while reading the resulting rows.')
                out.update(rows, verification='submitted_and_stable_rows')
            else:
                out['verification'] = 'submitted'
            if new_scope is not None:
                _forget_shortage(c, key, handle)
            out['ok'] = True
            return out
        except Exception as exc:
            stage = coverage.stage if coverage and coverage.stage else ui.stage
            out.update(error(c, exc, 'search_timeout'), stage=stage, ok=False, complete=False)
            # Cancel only an owned, untouched input dialog, not an unfinished
            # pattern, or a dialog whose acceptance may already be in flight.
            if frame is not None and not out['input_attempted'] and out['submitted'] is False and safe(c):
                try:
                    frame.close('Cancel', ui.source)
                    out['dialog_closed'] = True
                    frame = None
                except Exception:
                    pass
            ui.result_state(out)
            return out
