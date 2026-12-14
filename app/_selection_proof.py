"""Private, bounded evidence for selection and row mutations.

The public read_rows contract is intentionally not tightened here. In particular,
an acknowledged SelectAllRows is not evidence of coverage.
"""
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
import time
import uuid
import re
from contextlib import contextmanager
from types import SimpleNamespace

import tc1c
import _field_batches as B
import _row_boundary as Boundary
from _row_search import _HIGHLIGHT


ROW = ContextVar('selection_row_guard', default=None)
CLEAN_LISTS = ContextVar('selection_clean_list_witnesses',default=None)
_FORM_WRITE_FOCUS = ContextVar('form_write_focus', default=None)
ROW_RECORD = ContextVar('selection_recorded_row',default=None)
REPLAY_ROW = ContextVar('selection_replay_row',default=None)


@contextmanager
def clean_lists_scope(scope):
    if CLEAN_LISTS.get() is not None:
        yield
        return
    witnesses={}
    token=CLEAN_LISTS.set(witnesses)
    try:
        with scope.observe_sends(lambda *args:witnesses.clear()):
            yield
    finally:
        CLEAN_LISTS.reset(token)


def remember_clean_list(S,c,obj,presentation,values):
    witnesses=CLEAN_LISTS.get()
    if witnesses is not None:
        witnesses.clear()
        witnesses[obj['key']]=(c,obj['handle'],presentation,tuple(values))


def portable_row(guard):
    if guard is None or not guard.witness:
        return None
    # guard_for has already excluded ordinal and changing columns and
    # established uniqueness across its complete observed range.
    form=B.owner(guard.S,guard.table['key'])
    return dict(path=guard.table['key'][len(form):],match=dict(guard.witness)) if form else None


def capture_row(guard,*,changing=()):
    records=ROW_RECORD.get()
    if records is not None:
        locator=portable_row(guard)
        if locator and any(guard.columns[t]['name'] in changing for t in guard.witness):
            locator=None
        records.append(locator)


def ensure_selection_pending(S,c,form):
    """New composed selection must not accept a lost caller-owned buffer."""
    if any(getattr(c,k,None) for k in ('_pending_text_input','_pending_text_choice','_pending_area_edits')):
        from _row_navigation import _pending,Refusal
        try:
            _pending(S,c,SimpleNamespace(nodes={},chain=[{'key':S._collection_parent(form['key'])}]),
                     form,recognize_moved_loss=True)
        except Refusal as exc:
            B.require_result(exc.result)


def fail(code, message, **details):
    raise B.Failure(code, message, details=details)


def plain(value):
    return _HIGHLIGHT.sub(r'\1', value)


def address(obj):
    return {k: obj[k] for k in ('key', 'handle')}


@dataclass
class _FormWriteFocus:
    client: object
    form: dict
    source: dict | None = None
    destination: dict | None = None
    snapshot: tuple | None = None

    def matches(self, c, form):
        return c is self.client and all(form.get(k) == v for k, v in self.form.items())


@contextmanager
def form_write_focus(S, c, form, *, enabled):
    focus = _FormWriteFocus(c, address(form)) if enabled else None

    def invalidate(client, guid, key, kind):
        if client is c and S._synth_is_mutator(guid):
            focus.destination = focus.snapshot = None

    token = _FORM_WRITE_FOCUS.set(focus)
    observers = (tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(), invalidate))
                 if focus is not None else None)
    try:
        yield focus
    finally:
        if observers is not None:
            tc1c.COMMAND_OBSERVERS.reset(observers)
        _FORM_WRITE_FOCUS.reset(token)


def input_focus_capture(c, form, key, handle):
    focus = _FORM_WRITE_FOCUS.get()
    if focus is not None and focus.matches(c, form) and focus.source == dict(key=key, handle=handle):
        return focus


def _pending_editor(c):
    return any(getattr(c, name, None) for name in (
        '_pending_text_input', '_pending_text_value', '_pending_text_owner', '_pending_text_choice',
        '_pending_area_edits', '_selection_type_session'))


def _display_matches_buffer(S, c, obj, edit):
    try:
        dropdown = S.tc_drop_list_is_open(**address(obj))
        return (dropdown.get('ok') and dropdown.get('open') is False
                and B.read_property(S, c, obj, 'text') == edit)
    except (B.Failure, tc1c.OperationError):
        return False


def _same_focused_field(S, c, form, field):
    actual = {}
    return (S._input_current(c, form, capture=actual) == field['key']
            and actual.get('handle') == field['handle']
            and S._window(c).get('key') == S._collection_parent(form['key']))


def _remember_padded_input(S, c, focus, obj):
    if (not obj.get('handle') or obj.get('class') != 'EditField' or obj.get('type') != 'InputField'
            or B.owner(S, obj['key']) != focus.form['key'] or S._table_owner(obj['key']) or _pending_editor(c)):
        return
    try:
        edit = B.read_property(S, c, obj, 'edit_text')
        if not re.search(r'[.,][0-9]*0$', edit):
            return
        accepted = B.read_property(S, c, obj, 'presentation')
    except (B.Failure, tc1c.OperationError):
        return
    # This is evidence from our own focus transition. Equal numbers alone say
    # nothing about whether an arbitrary input field contains an unfinished edit.
    prefix = accepted.replace('.', ',')
    if ',' not in prefix:
        prefix += ','
    padded = edit.replace('.', ',')
    padding = padded.removeprefix(prefix)
    field = address(obj)
    if (padding and padding != padded and not padding.strip('0')
            and S._numeric_equivalent(edit, accepted) and _display_matches_buffer(S, c, obj, edit)
            and _same_focused_field(S, c, focus.form, field)
            and focus.destination is obj and not _pending_editor(c)):
        focus.snapshot = (field, edit, accepted)


def input_form_text(S, c, obj, *, has_more):
    focus = _FORM_WRITE_FOCUS.get() if has_more and obj['text'] else None
    if focus is None:
        return S.tc_input_text(obj['key'], obj['text'], obj['handle'])
    focus.source = address(obj)
    focus.destination = focus.snapshot = None
    try:
        result = S.tc_input_text(obj['key'], obj['text'], obj['handle'])
        focus.source = None
        if (focus.destination and result.get('ok') and result.get('committed') is True
                and result.get('edit_finished') is True):
            _remember_padded_input(S, c, focus, focus.destination)
        return result
    finally:
        focus.source = focus.destination = None


def call(S, action, obj, **kw):
    result = getattr(S, 'tc_' + action)(**address(obj), **kw)
    B.require_result(result)
    return result


def collection(S, c, obj, *, choices=False, exact_receiver=False):
    guid = S.G.GET_CHOICE_LIST if choices else S.G.GET_SELECTED_ROWS
    r = c.send_cmd(guid, **address(obj), kind='read818' if choices else 'read',
                   middle=S.CHOICE_READ if choices else S.RC)
    if not r.get('ok'):
        fail('choice_list_unavailable' if choices else 'rows_unavailable',
             'The collection could not be read.')
    try:
        kw = {'expected_receiver': obj['key']} if exact_receiver else {}
        return tc1c.decode_complete_rows(r['raw'], choices=choices, **kw)
    except (ValueError, KeyError) as exc:
        fail('choice_list_unavailable' if choices else 'rows_unavailable', str(exc))


def open_windows(S, c, expected=None):
    r = c.send_cmd(S.G.GET_CHILD_OBJECTS, None, kind='read', middle=S.CHILD_MIDDLE)
    if not r.get('ok'):
        fail('window_state_unavailable', 'Could not establish the open window instances.')
    try:
        objects = S._form_observation.decode_structure(r['raw'], None)
    except Exception as exc:
        fail('window_state_unavailable', 'The open window collection is incomplete or unrecognized.')
    windows = {o['key']:o for o in objects}
    if expected is not None and expected not in windows:
        fail('window_state_unavailable', 'The active window is missing from the open window collection.')
    return windows


def current_cell(S, c, table, column, *, raw_value=False, exact_receiver=False):
    """Do not accept the display reader's fallback or a neighboring cell."""
    r = c.send_cmd(S.G.GET_CELL_TEXT, **address(table), kind='read',
                   middle=tc1c.mk_cell(column))
    if not r.get('ok'):
        fail('value_unavailable', 'The current cell could not be read.')
    raw = r['raw']
    kw = {'expected_receiver': table['key']} if exact_receiver else {}
    start = tc1c._reply_status_offset(raw, S.G.GET_CELL_TEXT, **kw)
    end = tc1c.result_end(raw)
    marker = b'\x81\x81\x81\xe0\x4b\x53'
    if start is None or end <= start or not raw.startswith(marker, start):
        fail('value_unavailable', 'The current cell reply has an unknown layout.')
    p = start + len(marker)
    size, value = (1, None) if raw[p:p+1] == b'\x81' else tc1c._text_at(raw, p)
    q = p + size
    if not size:
        fail('value_unavailable', 'The current cell value has an unknown layout.')
    if isinstance(column, int):
        expected = bytes([0x81 + column]) if 0 <= column <= 9 else tc1c.enc_int(column)
        valid = raw[q:end] == b'\xeb\x4e' + expected + b'\x20'
    else:
        n, name = tc1c._text_at(raw, q + 2)
        valid = raw[q:q+2] == b'\xeb\x53' and n and name == column and raw[q+2+n:end] == b'\x20'
    if not valid:
        fail('value_unavailable', 'The cell reply does not confirm the requested column.')
    return value if raw_value or value is None else plain(value)


def columns_for(S, c, table):
    # A native recursive search is one protocol request. In particular, do not
    # traverse every group and leaf separately for each row-witness check.
    cols = [o for o in S._search_objects(c, table['key'], strict=True)
            if o.get('class') == 'EditField' and S._collection_parent(o['key']) == table['key']]
    names = Counter(o.get('name') for o in cols)
    titles = Counter(o.get('title') for o in cols)
    return {o['title']: o for o in cols if o.get('title') and o.get('name')
            and names[o['name']] == titles[o['title']] == 1}


def require_column(S, table, column):
    if S._collection_parent(column['key']) != table['key']:
        guard=ROW.get()
        prove=getattr(guard,'prove_grouped_column',None)
        if prove is not None and prove(S,table,column):
            return
        fail('column_read_unavailable',
             'Grouped columns may return a neighboring cell; this verified workflow requires an individual column.',
             column=column.get('name'))


def map_current(S, c, table, columns, titles,*,exact_receiver=False,raw_value=None):
    values = {}
    selected = None
    for title in titles:
        column = columns.get(title)
        if not column:
            fail('column_unverified', 'A column has no unambiguous element name.', column=title)
        kw=dict(raw_value=exact_receiver if raw_value is None else raw_value,exact_receiver=exact_receiver) if exact_receiver or raw_value is not None else {}
        v = current_cell(S, c, table, column['name'],**kw)
        if v is None and S._cell_flag(c, S.G.CURRENT_VISIBLE, **address(column)) is True:
            # A structurally recognized null cell can be an empty display.
            # Require independent column coverage by a single selected row.
            if selected is None:
                selected = collection(S, c, table,**({'exact_receiver':True} if exact_receiver else {}))
            if len(selected) == 1 and selected[0].get(title) == '':
                v = ''
        if v is not None:
            values[title] = v
    return values


def signature(row):
    return tuple(sorted(row.items()))


def multiset(rows):
    return Counter(signature(r) for r in rows)


class Scan:
    def __init__(self, S, c, table, window, limit, *, type_tree=False):
        self.S, self.c, self.table = S, c, table
        self.window, self.limit, self.type_tree = window, limit, type_tree
        self.complete = False
        self.cursor_restored = None
        self.prefix = []
        self.modified_witness = None
        self.type_guard = None
        self.root_selection_mode = None

    def guard(self):
        self.S._cell_window(self.c, self.window)
        if not self.type_tree:
            if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT,
                                 **address(self.table)) is not False:
                fail('row_edit_pending', 'Finish row editing before scanning the table.')
            error = self.S._table_page_error(self.c, self.table['key'], strict=True)
            if error:
                B.require_result(error)
            if self.modified_witness is not None and Boundary.modified(self.S,self.c,self.table)!=self.modified_witness:
                fail('form_changed_during_read','The form modification state changed during the row scan.')

    def move(self, name, **kw):
        self.guard()
        if not self.type_tree and name in ('goto_first_row','goto_last_row','goto_previous_row','goto_next_row'):
            nodes=Boundary.table_nodes(self.S,self.c,self.table)
            mode=Boundary.view_mode(self.S,self.c,self.table,nodes)
            if Boundary.folder_risk(self.S,self.table,mode,nodes):
                fail('row_scan_incomplete','The current hierarchical folder has no safe positional route.')
        if self.type_tree and self.type_guard is not None:
            scope = tc1c.UI_COMPOSITION.get()
            guid = {'goto_row':self.S.G.GOTO_ROW,'goto_first_row':self.S.G.GOTO_FIRST_ROW,
                    'goto_next_row':self.S.G.GOTO_NEXT_ROW,'goto_previous_row':self.S.G.GOTO_PREVIOUS_ROW}[name]
            def guard():
                self.type_guard()
                if name != 'goto_first_row' and current_cell(self.S,self.c,self.table,0,exact_receiver=True) is None:
                    fail('choice_type_unconfirmed','The current type is unavailable.')
            middle = tc1c.mk_gotorow(toggle_selection=kw.get('toggle_selection',False)) if name=='goto_row' else self.S.RS
            with scope.final_guard(guid,self.table,guard,verified_receiver=True):
                B.require_result(self.c.send_cmd(guid,**address(self.table),kind='read',middle=middle))
        else:
            call(self.S, name, self.table, **kw)

    def rows(self):
        self.guard()
        result = collection(self.S, self.c, self.table,exact_receiver=self.type_guard is not None)
        return [{k: plain(v) for k, v in row.items()} for row in result]

    def clear(self):
        # The unqualified GotoRow is safe only after a current row was proved.
        self.move('goto_row', toggle_selection=True)
        if self.rows():
            fail('selection_cleanup_failed', 'Could not clear the current row selection.')

    def select_first(self):
        self.move('goto_first_row')
        rows = self.rows()
        if len(rows) > 1:
            self.move('goto_row')
            rows = self.rows()
        if len(rows) > 1:
            fail('selection_state_unavailable', 'Could not establish a single selected row.')
        return rows

    def root(self, first):
        # GotoFirstRow can mean first sibling rather than first root row.
        # The native no-parent refusal (12) is positive evidence at the root.
        self.guard()
        nodes=Boundary.table_nodes(self.S,self.c,self.table)
        mode = Boundary.view_mode(self.S,self.c,self.table,nodes)
        if Boundary.folder_risk(self.S,self.table,mode,nodes):
            fail('row_scan_incomplete','The current hierarchical folder has no safe global start probe.')
        if mode == 'tree':
            if not Boundary.root(self.S,self.table,mode=mode) or self.rows() != first:
                fail('row_scan_incomplete', 'The table root could not be established without expanding groups.')
            return
        if len(first)!=1 or self.rows()!=first:
            fail('row_scan_incomplete','The singleton start is unavailable.')
        # GotoFirstRow alone may be sibling-local even if this particular
        # row is a leaf. Establish the selection mode from a freshly cleared
        # mass selection, then prove the Previous boundary without GoUp.
        if self.root_selection_mode is None:
            self.clear()
            self.move('select_all_rows')
            self.move('select_all_rows')
            self.root_selection_mode = 'multi' if self.rows() else 'single'
            if self.select_first()!=first:
                fail('row_scan_incomplete','The starting row changed while establishing the selection mode.')
        if self.root_selection_mode=='single':
            self.clear()
            self.move('goto_previous_row')
            observed=self.rows()
            if not observed:
                self.move('goto_row')
                if self.rows()==first:
                    return
            elif len(observed)==1:
                # Return along the one proved adjacent edge, not a blind
                # endpoint jump (including in an editable table).
                self.clear()
                self.move('goto_next_row')
                if self.rows()!=first:
                    fail('cursor_restore_failed','The starting row changed after the Previous probe.')
        else:
            self.move('goto_previous_row',toggle_selection=True)
            observed=self.rows()
            if observed==first:
                return
            delta=multiset(observed)-multiset(first)
            if len(observed)==2 and sum(delta.values())==1 and not (multiset(first)-multiset(observed)):
                self.move('goto_row')
                if self.rows()!=[dict(next(iter(delta)))]:
                    fail('cursor_restore_failed','The previous row changed during the probe.')
                self.move('goto_next_row',toggle_selection=True)
                if multiset(self.rows())!=multiset(observed):
                    fail('cursor_restore_failed','The marked edge changed during the probe.')
                self.move('goto_row')
                if self.rows()!=first:
                    fail('cursor_restore_failed','The starting row changed after the Previous probe.')
        # Neither a leaf nor a matching value proves the absolute start.
        fail('row_scan_incomplete', 'The table root could not be established without expanding groups.')

    def flat_row(self):
        result = call(self.S, 'can_be_expanded', self.table)
        if result.get('can_expand') is False:
            return
        if result.get('can_expand') is True and call(self.S, 'is_expanded', self.table).get('expanded') is False:
            return
        fail('row_scan_incomplete', 'Could not establish a flat or collapsed selectable row range.')

    def single(self, first):
        self.prefix = [first]
        while True:
            if not self.type_tree:
                self.flat_row()
            self.clear()
            self.move('goto_next_row')
            rows = self.rows()
            if not rows:
                self.complete = True
                return self.prefix
            if len(rows) != 1:
                fail('row_scan_incomplete', 'Single-row navigation changed its selection behavior.')
            if len(self.prefix) >= self.limit:
                fail('row_scan_incomplete', 'The table exceeds max_rows.')
            self.prefix.append(rows[0])

    def types(self, *, select=None):
        """Read a single-selection TypeTree; restore its exact original ordinal."""
        original = self.rows()
        if len(original) > 1:
            fail('choice_type_unavailable', 'Unexpected selection in the type dialog.')
        original_text = current_cell(self.S, self.c, self.table, 0)
        if not original_text:
            fail('choice_type_unavailable', 'The current type is unavailable.')
        self.move('goto_row')
        initial = self.rows()
        if len(initial) != 1 or list(initial[0].values()) != [original_text]:
            fail('choice_type_unavailable', 'The current type could not be identified.')
        offset, at_first, path_known = 0, False, True
        try:
            while True:
                self.clear()
                path_known = False
                self.move('goto_previous_row')
                rows = self.rows()
                if not rows:
                    at_first = True
                    path_known = True
                    break
                if len(rows) != 1:
                    fail('choice_search_incomplete', 'Could not establish the first type.')
                offset += 1
                path_known = True
                if offset >= self.limit:
                    fail('choice_search_incomplete', 'The type dialog exceeds max_rows before its beginning.')
            self.move('goto_row')
            first = self.rows()
            if len(first) != 1:
                fail('choice_type_unavailable', 'Could not select the first type.')
            self.single(first[0])
        finally:
            if path_known and not getattr(self.c, '_pending', 0):
                self.cursor_restored = False
                if at_first:
                    self.move('goto_first_row')
                # The ordinal of the original cursor is known from movement
                # markers. On a truncated backward scan, walk only the path
                # actually travelled, rather than jumping to an unknown start.
                for _ in range(offset):
                    selected = self.rows()
                    if not selected:
                        self.move('goto_row')
                    self.clear()
                    self.move('goto_next_row')
                    if len(self.rows()) != 1:
                        fail('cursor_restore_failed', 'The original position could not be restored.')
                if current_cell(self.S, self.c, self.table, 0) != original_text:
                    fail('cursor_restore_failed', 'The original type position changed.')
                self.move('goto_row')
                if not original:
                    self.clear()
                if self.rows() != original:
                    fail('cursor_restore_failed', 'The original type selection was not restored.')
                self.cursor_restored = True
        names = self.type_names()
        if select is not None:
            if names.count(select) != 1:
                fail('ambiguous_choice_type' if select in names else 'choice_type_not_found',
                     'Specify one exact displayed type.', available_types=names)
            self.cursor_restored = False
            # Re-read a complete current sequence before selecting by ordinal.
            # The list may have been rebuilt while restoring its old cursor.
            self.move('goto_first_row')
            first = self.rows()
            if len(first) != 1:
                fail('choice_type_unconfirmed', 'The type dialog changed.')
            self.complete = False
            self.single(first[0])
            if self.type_names() != names:
                fail('choice_type_unconfirmed', 'The available types changed before selection.')
            self.move('goto_first_row')
            for index in range(names.index(select)):
                self.clear()
                self.move('goto_next_row')
                selected = self.rows()
                if len(selected) != 1 or list(selected[0].values()) != [names[index+1]]:
                    fail('choice_type_unconfirmed', 'The type order changed before confirmation.')
            if current_cell(self.S, self.c, self.table, 0) != select:
                fail('choice_type_unconfirmed', 'The type dialog changed during positioning.')
        return names

    def type_names(self):
        names = []
        for row in self.prefix:
            if len(row) != 1 or not next(iter(row.values())):
                fail('choice_type_unavailable', 'The type row is not readable.')
            names.append(next(iter(row.values())))
        return names

    def flat(self):
        safe_end=not self.type_tree and not self.readonly()
        if safe_end:
            self.modified_witness=Boundary.modified(self.S,self.c,self.table)
            if self.modified_witness is None:
                fail('form_state_unavailable','The form modification state could not be checked.')
        nodes=Boundary.table_nodes(self.S,self.c,self.table)
        mode=Boundary.view_mode(self.S,self.c,self.table,nodes)
        if Boundary.folder_risk(self.S,self.table,mode,nodes):
            fail('row_scan_incomplete','The current hierarchical folder has no safe positional range.')
        first = self.select_first()
        if not first:
            # A structurally empty selection plus no readable current row and a
            # second safe attempt at the first row distinguish emptiness from
            # a table that simply failed to select its current row.
            meta = columns_for(self.S, self.c, self.table)
            if not meta:
                fail('row_scan_incomplete', 'Could not establish the empty table state.')
            state = self.S._table_reading.helper_state(self.S, self.c, self.table['key'])
            no_current = state is not None and state['has_current_row'] is False
            refused = 0
            for column in meta.values():
                try:
                    if current_cell(self.S, self.c, self.table, column['name']) is not None:
                        fail('row_scan_incomplete', 'An unselected current row exists.')
                except tc1c.OperationError as exc:
                    if exc.status not in (11, 13):
                        raise
                    refused += 1
            if not no_current and refused != len(meta):
                fail('row_scan_incomplete', 'No current row could be proved absent.')
            self.move('goto_first_row', toggle_selection=True)
            if self.rows():
                fail('row_scan_incomplete', 'The table has an unconfirmed current row.')
            self.complete = True
            return []
        self.prefix = first
        self.root(first)
        if safe_end:
            return self.flat_backward(first[0])
        # Range extension provides a movement marker, even for equal row texts.
        while True:
            self.flat_row()
            self.move('goto_next_row', toggle_selection=True)
            rows = self.rows()
            if len(rows) == len(self.prefix) + 1 and not (multiset(self.prefix) - multiset(rows)):
                if len(rows) > self.limit:
                    fail('row_scan_incomplete', 'The table exceeds max_rows.')
                self.prefix = rows
                continue
            if len(self.prefix) == len(rows) == 1 and first != rows:
                # Single-selection mode: the range replaced the selected row.
                first = self.select_first()
                if len(first) != 1:
                    fail('row_scan_incomplete', 'The start of the table changed.')
                self.root(first)
                return self.single(first[0])
            if multiset(rows) != multiset(self.prefix):
                fail('row_scan_incomplete', 'The selection changed during the table scan.')
            break
        # A single-selection table can replace one row with an identical row.
        # In the one-row case independently use the clear/move boundary,
        # before accepting a single-row result.
        if len(self.prefix) == 1:
            first = self.select_first()
            if len(first) != 1:
                fail('row_scan_incomplete', 'The start of the table changed.')
            self.clear()
            self.move('goto_next_row')
            rows = self.rows()
            if not rows:
                self.prefix = first
                self.complete = True
                return self.prefix
            if len(rows) != 1:
                fail('row_scan_incomplete', 'Selection changed while checking the boundary.')
            # The next row can have identical text. A single-selection table
            # must be walked using the selection marker, not value equality.
            # Determine the mode using a cleared selection at the first boundary.
            self.select_first()
            self.clear()
            self.move('goto_previous_row')
            if not self.rows():
                initial = self.select_first()
                if len(initial) != 1:
                    fail('row_scan_incomplete', 'Could not establish the first row.')
                self.root(initial)
                return self.single(initial[0])
            # Multiple-selection mode reselects its boundary row.
        found = self.prefix
        first = self.select_first()
        if len(first) != 1:
            fail('row_scan_incomplete', 'Could not re-establish the start of the table.')
        self.move('goto_last_row', toggle_selection=True)
        last = self.rows()
        if len(last) > self.limit or multiset(last) != multiset(found):
            fail('row_scan_incomplete', 'The independent range check disagrees with the scan.')
        self.complete = True
        return found

    def readonly(self):
        return Boundary.readonly(self.S,self.c,self.table)

    def flat_backward(self, first):
        self.flat_row()
        self.clear()
        self.move('select_all_rows')
        self.move('select_all_rows')
        bulk=self.rows()
        if len(bulk)>self.limit:
            fail('row_scan_incomplete','The table exceeds max_rows.')
        self.move('goto_row')
        if self.rows()!=[first]:
            fail('row_scan_incomplete','The initial current row changed during selection.')
        mode='multi' if len(bulk)>1 else 'single' if not bulk else None
        if mode is None:
            state=self.S._table_reading.helper_state(self.S,self.c,self.table['key'])
            if state is not None:
                if not state['has_current_row'] or self.rows()!=[first]:
                    fail('row_scan_incomplete','The helper did not preserve the current row.')
                mode='multi' if state['selection_mode']=='multiple' else 'single'
        self.move('goto_last_row',toggle_selection=True)
        end_range=self.rows()
        if len(end_range)>self.limit:
            fail('row_scan_incomplete','The table exceeds max_rows.')
        if len(end_range)>1:
            if mode=='single' or multiset(end_range)!=multiset(bulk):
                fail('row_scan_incomplete','The endpoint selection disagrees with the mass selection.')
            mode='multi'
        self.flat_row()
        self.move('goto_row')
        selected=self.rows()
        if len(selected)!=1:
            fail('row_scan_incomplete','The last row was not uniquely selected.')
        reverse=[selected[0]]
        if mode is None:
            # One selected row may be the entire multiple-selection table,
            # or a singleton from a single-selection list. Only a backward
            # displacement or empty cleared boundary may settle this probe.
            self.clear();self.move('goto_previous_row');previous=self.rows()
            if not previous:
                mode='single';selected=[]
            elif len(previous)==1 and previous[0]!=reverse[0]:
                mode='single';selected=previous;reverse.extend(previous)
            else:
                fail('row_scan_incomplete','The singleton mode and its safe boundary are unverified.')
        while selected:
            self.flat_row()
            if mode=='single':
                self.clear();self.move('goto_previous_row');rows=self.rows()
                if not rows:
                    selected=[];break
                if len(rows)!=1:
                    fail('row_scan_incomplete','Single selection changed during reverse navigation.')
                add=rows[0]
            else:
                self.move('goto_previous_row',toggle_selection=True);rows=self.rows()
                old,new=multiset(selected),multiset(rows)
                if old==new:break
                delta=new-old
                if old-new or sum(delta.values())!=1:
                    fail('row_scan_incomplete','The reverse selection did not preserve row witnesses.')
                add=dict(next(iter(delta)))
            reverse.append(add);selected=rows
            if len(reverse)>self.limit:
                fail('row_scan_incomplete','The table exceeds max_rows.')
        self.move('goto_row')
        self.root([first])
        found=list(reversed(reverse))
        if self.rows()!=[first] or found[0]!=first or (mode=='multi' and multiset(found)!=multiset(bulk)):
            fail('row_scan_incomplete','The backward range disagrees with the starting witnesses.')
        self.prefix=found
        self.complete=True
        return found


def scan(S, c, table, window, limit):
    with B.observations(c), scan_budget(c):
        reader = Scan(S, c, table, window, limit)
        rows = reader.flat()
        # Leave a single current selection, not a multi-row range; callers
        # always position from the returned evidence before writing.
        if rows:
            reader.move('goto_row')
            if len(reader.rows()) != 1:
                fail('selection_cleanup_failed', 'Could not collapse the selection.')
        return rows


@contextmanager
def scan_budget(c):
    previous = getattr(c, '_io_deadline', None)
    c._io_deadline = min(previous if previous is not None else float('inf'), time.monotonic() + 180)
    try:
        yield
    finally:
        c._io_deadline = previous


def check_columns(rows, columns, titles):
    for title in titles:
        if title not in columns or any(title not in row for row in rows):
            fail('choice_search_incomplete', 'A requested column is not covered by the scan.', column=title)


def distinctive(rows, wanted, titles, *, literal=False):
    """Find a combination that is unique in the fully scanned row set."""
    witness = {}
    candidates = [row for row in rows]
    # Prefer columns discriminating many rows, rather than taking the first
    # common default/blank that happens to distinguish the current row.
    titles = sorted(titles, key=lambda t: -len({r.get(t) for r in rows}))
    for title in titles:
        value = wanted.get(title)
        if value is None or (literal and (not value or '*' in value or '?' in value)):
            continue
        if any(title not in row for row in rows):
            continue
        witness[title] = value
        candidates = [row for row in candidates if row[title] == value]
        if len(candidates) == 1:
            return witness
    return {}


def stable_titles(rows, columns):
    """A display row number is not a row identifier.

    Besides the standard captions/names, exclude columns that may be a
    renumbered contiguous ordinal. Native metadata cannot prove that such
    values are stored independently of the current ordering.
    """
    known = {'n', 'no', '№', 'rownumber', 'linenumber', 'rowno', 'lineno',
             'номерстроки', 'номерстрокиn', 'строка', 'номерпопорядку', 'порядковыйномер'}
    result = []
    for title, col in columns.items():
        names = [re.sub(r'[\W_]+', '', str(s).casefold()) for s in (title, col.get('name'))]
        if title.strip() == '№' or any(n in known or n.endswith(('rownumber', 'linenumber', 'номерстроки')) for n in names):
            continue
        values = [r.get(title) for r in rows]
        if values and all(isinstance(v, str) and re.fullmatch(r'0|[1-9]\d*', v) for v in values):
            nums = {int(v) for v in values}
            if len(nums) == len(values) and (len(nums) > 1 and max(nums)-min(nums)+1 == len(nums)
                                             or len(nums) == 1 and min(nums) <= 1):
                continue
        result.append(title)
    return result


def position(S, c, table, window, rows, wanted, columns):
    witness = distinctive(rows, wanted, columns, literal=True)
    if not witness:
        fail('row_identity_unavailable', 'No unique literal row positioning criteria are available.')
    S._cell_window(c, window)
    call(S, 'goto_first_row', table)
    if call(S, 'goto_row', table, fields=witness).get('found') is not True:
        fail('row_changed', 'The matching row could not be positioned.')
    if map_current(S, c, table, columns, witness) != witness:
        fail('row_changed', 'The positioned row does not match the scanned row.')
    stable = {t: wanted[t] for t in stable_titles(rows, columns) if t in wanted}
    if map_current(S, c, table, columns, stable) != stable:
        fail('row_changed', 'The positioned row changed since the scan.')
    S._cell_window(c, window)
    return witness


@dataclass
class RowGuard:
    S: object
    c: object
    table: dict
    window: str
    columns: dict
    witness: dict
    identity: object = None
    exact_receiver: bool = False

    def check(self):
        self.S._cell_window(self.c, self.window)
        B.live(self.S, self.c, self.table)
        if self.identity is not None:
            if row_id(self.S, self.c, self.table['key']) != self.identity:
                fail('current_row_changed', 'The helper no longer identifies the original row.')
        else:
            columns = columns_for(self.S, self.c, self.table)
            for title in self.witness:
                if title not in columns or address(columns[title]) != address(self.columns[title]):
                    fail('current_row_changed', 'The row witness column was rebuilt or became ambiguous.')
            if map_current(self.S, self.c, self.table, columns, self.witness,
                           **({'exact_receiver':True} if self.exact_receiver else {})) != self.witness:
                fail('current_row_changed', 'The original row witness changed. Inspect the table before continuing.')
        self.S._cell_window(self.c, self.window)

    @property
    def method(self):
        return 'identity' if self.identity is not None else 'displayed_guard'


def guard_for(S, c, table, window, rows, wanted, columns, changing,*,exact_receiver=False):
    stable = stable_titles(rows, columns)
    binding = distinctive(rows, wanted, stable)
    kw={'exact_receiver':True} if exact_receiver else {}
    if not binding or map_current(S, c, table, columns, binding,**kw) != binding:
        fail('row_identity_unavailable', 'The selected or newly added row could not be independently bound.')
    identity = row_id(S, c, table['key'])
    # The first helper ID must identify the row we just proved, not another
    # row focused by an application handler during the helper exchange.
    if identity is not None and map_current(S, c, table, columns, binding,**kw) != binding:
        fail('current_row_changed', 'The row changed before its identity could be bound.')
    witness = distinctive(rows, wanted, [t for t in stable if columns[t]['name'] not in changing])
    if identity is None and not witness:
        fail('row_identity_unavailable', 'No independent unchanged row identifier is available.')
    result = RowGuard(S, c, table, window, columns, witness, identity,exact_receiver)
    result.check()
    return result


def current_guard(S, c, table, window, limit, changing, *, bounded=False):
    identity = row_id(S, c, table['key'])
    columns = columns_for(S, c, table)
    portable=bounded and ROW_RECORD.get() is not None and any(
        columns[t]['name'] not in changing for t in stable_titles([],columns))
    def helper_guard():
        guard = RowGuard(S, c, table, window, columns, {}, identity)
        guard.check()
        return guard
    if identity is not None and not portable:
        return helper_guard()
    if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **address(table)) is not False:
        fail('row_edit_pending', 'Cannot establish row identity inside an unowned editor.')
    before = map_current(S, c, table, columns, columns,**({'exact_receiver':True} if bounded else {}))
    if not before:
        if identity is not None:return helper_guard()
        fail('row_identity_unavailable', 'Could not identify the current row.')
    reader=None
    if bounded:
        from _choice_scan import read
        reader,evidence=read(S,c,table,limit)
        rows=evidence.rows
    else:
        rows = scan(S, c, table, window, limit)
    matches = [r for r in rows if all(r.get(k) == v for k, v in before.items())]
    if len(matches) != 1:
        if identity is not None and row_id(S,c,table['key'])==identity:
            return helper_guard()
        fail('row_identity_unavailable', 'The current row is not distinguishable in the complete scan.')
    if bounded:
        reader.position(evidence,matches[0])
    else:
        position(S, c, table, window, rows, matches[0], columns)
    if identity is not None and row_id(S,c,table['key'])!=identity:
        fail('current_row_changed','The original helper row identity changed during the portable locator scan.')
    return guard_for(S, c, table, window, rows, matches[0], columns, changing,exact_receiver=bounded)


def row_id(S, c, key):
    state = S._table_reading.helper_state(S, c, key, row_identity=True)
    value = state.get('row_identity') if state and state.get('has_current_row') is True else None
    if value is None:
        return None
    if not isinstance(value, str) or not value.startswith(('number:', 'uuid:')):
        fail('row_identity_unavailable', 'The helper did not report a supported stable row identity.')
    try:
        if value.startswith('uuid:'):
            uuid.UUID(value[5:])
        else:
            int(value[7:])
    except ValueError:
        fail('row_identity_unavailable', 'The helper row identity is malformed.')
    return value


def ensure_clean_form(S, c, form, *, owned=None, spreadsheet=False, documents=False):
    """Protect an editor that was opened outside our composition."""
    current = S._input_current(c, form)
    focus = _FORM_WRITE_FOCUS.get()
    if focus is not None and focus.snapshot is not None and (
            not focus.matches(c, form) or focus.snapshot[0]['key'] != current):
        focus.snapshot = None
    if current is None:
        fail('input_state_unavailable', 'The current form editor could not be established.')
    if not current or S._key_class(current) not in ('EditField', 'Table'):
        return
    table_key = current if S._key_class(current) == 'Table' else S._table_owner(current)
    if table_key:
        if owned is not None and owned.c is c and owned.table['key'] == table_key:
            owned.check()
            return
        table = S._ref_live_object(c, table_key)
        if not table or S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **address(table)) is not False:
            fail('row_edit_pending', 'Finish the existing row editor first.')
        return
    obj = S._ref_live_object(c, current)
    if not obj or not obj.get('handle'):
        fail('input_state_unavailable', 'The current field could not be identified.')
    if obj.get('type') == 'InputField':
        edit=B.read_property(S,c,obj,'edit_text')
        accepted=B.read_property(S,c,obj,'presentation')
        witness=(CLEAN_LISTS.get() or {}).get(current)
        list_clean=(edit=='' and isinstance(accepted,str) and not getattr(c,'_pending_text_input',None)
                    and witness and witness[:3]==(c,obj['handle'],accepted))
        padded_clean = False
        if focus is not None and focus.snapshot is not None:
            snapshot = focus.snapshot
            padded_clean = (snapshot == (address(obj), edit, accepted) and not _pending_editor(c)
                            and _display_matches_buffer(S, c, obj, edit)
                            and _same_focused_field(S, c, form, snapshot[0])
                            and focus.snapshot is snapshot and not _pending_editor(c))
            if not padded_clean:
                focus.snapshot = None
        if edit != accepted and not list_clean and not padded_clean:
            fail('input_pending', 'Finish or cancel unfinished input on the source form.')
    elif spreadsheet and obj.get('type') == 'SpreadsheetDocumentField':
        if (not S._guid_available(c, S.G.CURRENT_MODE_IS_EDIT_FIELD)
                or S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT_FIELD, **address(obj)) is not False):
            fail('input_pending', 'Finish or cancel the existing spreadsheet cell editor first.')
    elif documents and obj.get('type') in ('TextDocumentField','FormattedDocumentField','HTMLDocumentField'):
        fail('edit_state_unavailable','Finish document editing and focus a normal form element first.')
