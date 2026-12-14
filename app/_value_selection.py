"""Select an exact value through a field's drop-down or choice form."""
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Annotated

from pydantic import Field, StrictStr

import _field_batches as B
import _selection_proof as P
from _row_search import _HIGHLIGHT

Match = Annotated[dict[StrictStr, StrictStr], Field(min_length=1, max_length=32)]
ACTIVE = ContextVar('active_value_selection', default=None)
STRICT = ContextVar('strict_value_selection', default=False)
REPORT_CHOICE = ContextVar('report_choice_selection', default=False)
REPLAY_OUTCOME = ContextVar('selection_replay_outcome', default=None)


def advanced(options):
    return (options.get('search_text') is not None or options.get('text') is not None
            or options.get('open_create_if_missing') is True or options.get('search_in_choice') is True
            or 'values' in options)


def invalidate(c):
    if ACTIVE.get() is not c:
        c._selection_type_session = None


@contextmanager
def budget(c, timeout):
    prior = getattr(c, '_io_deadline', None)
    c._io_deadline = min(prior if prior is not None else float('inf'), time.monotonic() + timeout)
    try:
        yield
    finally:
        c._io_deadline = prior


def text(value):
    return _HIGHLIGHT.sub(r'\1', value)


def require(result):
    if not result.get('ok'):
        raise B.Failure(result.get('code', 'selection_failed'),
                        result.get('error', 'The choice action failed.'), details={'cause': result})
    return result


class Selector:
    def __init__(self, S, c, key, handle, max_rows):
        self.S, self.c = S, c
        self.source = dict(key=key, handle=handle)
        self.max_rows = max_rows
        self.stage = 'check_target'
        self.selection_sent = False
        self.window = None
        self.row_guard = None
        self.accepted_expected = None
        self.result = dict(ok=False, target=key, verified=False, changes_started=False)

    def observe_send(self, client, guid, key, kind):
        if client is self.c:
            if self.S._synth_is_mutator(guid):
                self.result['changes_started'] = True
            if guid in (self.S.G.CHOOSE_ROW, self.S.G.CHOOSE_FROM_DROP_LIST) and kind in ('action','commit'):
                self.selection_sent = True

    def call(self, action, obj, **kw):
        return require(getattr(self.S, 'tc_' + action)(key=obj['key'], handle=obj['handle'], **kw))

    def active(self, expected):
        self.S._cell_window(self.c, expected)

    def field_text(self):
        try:
            return B.read_property(self.S, self.c, self.source, 'text')
        except B.Failure as exc:
            # ListChoiceMode fields can refuse GetDisplayedText while exposing
            # their accepted value through GetDataPresentation.
            if exc.code not in ('unsupported_receiver', 'unsupported_element_type'):
                raise
            return B.read_property(self.S, self.c, self.source, 'presentation')

    def prepare(self):
        S, c = self.S, self.c
        obj = B.live(S, c, self.source)
        if obj.get('type') != 'InputField':
            raise B.Failure('unsupported_element_type', 'Select value requires an input field.')
        self.source = obj
        self.origin = self.S._cell_window(c)
        form = B.owner(S, obj['key'])
        if not form or S._collection_parent(form) != self.origin:
            raise B.Failure('inactive_window', 'Activate the field window before choosing a value.')
        B.ensure_pending(S, c, obj['key'])
        S._cell_ready(c, obj['key'], obj['handle'])
        self.table = None
        table_key = S._table_owner(obj['key'])
        if table_key:
            self.table = S._ref_live_object(c, table_key)
            if not self.table or not self.table.get('handle'):
                raise B.Failure('table_unavailable', 'The owning table is unavailable.')
            inherited = P.ROW.get()
            if inherited is not None and inherited.c is c and inherited.table['key'] == table_key:
                self.row_guard = inherited
            elif 'table_row_identity' in (getattr(c, '_testpilot_service', None) or {}).get('capabilities', []):
                identity = P.row_id(S, c, table_key)
                if identity is not None:
                    self.row_guard = P.RowGuard(S, c, self.table, self.origin, {}, {}, identity)
            # Switching columns can accept another editor's unfinished value.
            mode = S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, table_key, self.table['handle'])
            current = self.call('get_current_item', self.table).get('item', [])
            if mode is not False and [o.get('key') for o in current] != [obj['key']]:
                raise B.Failure('row_edit_pending', 'Finish the other table editor before selecting this cell.')
        self.result['value_before'] = (self.call('get_cell_text', self.table, column=obj['name']).get('text')
                                       if self.table else self.field_text())
        self.call('activate', obj)
        self.active(self.origin)
        if self.table:
            if self.row_guard is not None:
                self.row_guard.check()
            current = self.call('get_current_item', self.table).get('item', [])
            if [o.get('key') for o in current] != [obj['key']]:
                raise B.Failure('editor_unavailable', 'The requested table column did not become current.')
            if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **self.address(self.table)) is False:
                self.call('change_row', self.table)
            if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **self.address(self.table)) is not True:
                raise B.Failure('editor_unavailable', 'The table editor did not open.')
            if self.row_guard is not None:
                self.row_guard.check()

    @staticmethod
    def address(obj):
        return {k: obj[k] for k in ('key', 'handle')}

    def dropdown(self, value):
        self.stage = 'dropdown'
        self.call('open_drop_list', self.source)
        self.active(self.origin)
        opened = self.call('drop_list_is_open', self.source).get('open')
        if opened is False:
            return False
        if opened is not True:
            raise B.Failure('choice_list_unavailable', 'The drop-down state could not be determined.')
        choices = self.call('get_choice_list', self.source)
        values = choices.get('presentations')
        if not isinstance(values, list) or (values and choices.get('status') != 'ok'):
            raise B.Failure('choice_list_unavailable', 'The open choice list could not be read.')
        indexes = [i for i, v in enumerate(values) if v == value]
        if len(indexes) > 1:
            raise B.Failure('ambiguous_choice', 'Several choices have this exact text. Use match to select through the choice form.')
        if not indexes:
            self.call('close_drop_list', self.source)
            if self.call('drop_list_is_open', self.source).get('open') is not False:
                raise B.Failure('choice_list_still_open', 'The drop-down could not be closed before opening the choice form.')
            return False
        # Read again immediately before choosing; indexes are not stable identities.
        current = self.call('get_choice_list', self.source)
        if current.get('presentations') != values or current.get('items') != choices.get('items'):
            raise B.Failure('choice_list_changed', 'The choice list changed. No item was selected.')
        items = choices.get('items', [])
        if len(items) == len(values):
            self.accepted_expected = items[indexes[0]].get('presentation')
        self.call('choose_from_drop_list', self.source, value=indexes[0])
        self.result.update(method='dropdown', requested=value)
        return True

    def objects(self):
        self.active(self.window)
        return self.S._search_objects(self.c, self.window)

    def visible(self, objects):
        return [o for o in objects if o.get('handle') and self.call('is_visible', o).get('visible') is True]

    def table_for(self, objects, name=None):
        tables = self.visible([o for o in objects if o.get('class') == 'Table'
                               and (name is None or o.get('name') == name)])
        if len(tables) != 1:
            raise B.Failure('choice_table_ambiguous', 'Specify choice_table as the exact name of the choice table.',
                            details={'tables': [o.get('name') for o in tables]})
        return tables[0]

    def locate(self, table, match=None, value=None, column=None):
        self.stage = 'find_choice'
        self.active(self.window)
        metadata = self.S._table_columns(self.c, table['key'])
        titles = [o.get('title') for o in metadata]
        rows_result = self.call('read_rows', table, max_rows=self.max_rows)
        rows = rows_result.get('rows')
        if (not isinstance(rows, list) or rows_result.get('truncated')
                or rows_result.get('row_count') != len(rows)):
            raise B.Failure('choice_search_incomplete', 'The choice table exceeds max_rows or could not be read completely. Narrow its filters before choosing.')
        if any(not isinstance(row, dict) or any(not isinstance(v, str) for v in row.values()) for row in rows):
            raise B.Failure('choice_rows_unavailable', 'The choice rows do not contain readable displayed text.')
        if match is None:
            if column is None:
                candidates = {k for row in rows for k, v in row.items() if text(v) == value}
                if len(candidates) > 1:
                    raise B.Failure('ambiguous_choice_column', 'The value occurs in several columns. Specify choice_column or match.')
                if not candidates:
                    raise B.Failure('choice_not_found', 'No exact value was found in the selectable rows of this choice table.')
                column = next(iter(candidates))
            match = {column: value}
        non_native_keys = {entry.get('column_key') for entry in rows_result.get('column_details', [])
                           if entry.get('column_key') != entry.get('title') or entry.get('shared_group')}
        for name in match:
            if name in non_native_keys:
                raise B.Failure('ambiguous_choice_column',
                                'A qualified or shared display key cannot be used for native row positioning. '
                                'Specify an unambiguous native column title.')
            if titles.count(name) > 1:
                raise B.Failure('ambiguous_column', 'Several choice columns have the same title: ' + name)
            if (rows and any(name not in row for row in rows)) or (not rows and name not in titles):
                raise B.Failure('choice_column_unavailable', 'The choice table did not return the column: ' + name)
        found = [row for row in rows if all(text(row[k]) == v for k, v in match.items())]
        if len(found) != 1:
            raise B.Failure('ambiguous_choice' if found else 'choice_not_found',
                            'Several rows match. Add distinguishing columns.' if found else
                            'No exact match in the selectable rows of this choice table.', details={'match_count': len(found)})
        # GotoRow treats * and ? as patterns. Never turn literal user input into a wildcard selection.
        if any('*' in v or '?' in v for v in match.values()):
            raise B.Failure('unsupported_choice_text', 'Choice-form positioning does not support literal * or ?. Use other distinguishing columns.')
        self.active(self.window)
        self.call('goto_first_row', table)
        position = self.call('goto_row', table, fields=match)
        if position.get('found') is not True:
            raise B.Failure('choice_changed', 'The matching row could not be positioned.')
        for title, wanted in match.items():
            cols = [o for o in metadata if o.get('title') == title]
            if len(cols) != 1 or not cols[0].get('name'):
                raise B.Failure('choice_column_unavailable', 'The positioned row cannot be checked: ' + title)
            actual = self.call('get_cell_text', table, column=cols[0]['name']).get('text')
            if not isinstance(actual, str) or text(actual) != wanted:
                raise B.Failure('choice_changed', 'The current row no longer matches the requested values.')
        return found[0]

    def form(self, value, match, choice_table, choice_column, data_type):
        self.stage = 'open_choice'
        try:
            before = P.open_windows(self.S, self.c, self.origin)
        except B.Failure:
            before = None  # Retain legacy ordinary choice when strict window evidence is unavailable.
        if self.row_guard is not None:
            self.row_guard.check()
        self.call('start_choosing', self.source)
        self.window = self.S._cell_window(self.c)
        if self.window == self.origin:
            raise B.Failure('choice_not_opened', 'A separate choice window did not open.')
        objects = self.objects()
        type_tables = [o for o in objects if o.get('class') == 'Table' and o.get('name') == 'TypeTree']
        if type_tables:
            self.stage = 'choose_type'
            owned = EnhancedSelector(self.S, self.c, **self.address(self.source), max_rows=self.max_rows)
            owned.__dict__.update(self.__dict__)
            owned.guard = self.row_guard
            if before is None:
                raise B.Failure('choice_type_unavailable', 'Could not establish ownership of the newly opened type dialog.')
            owned.open_type_session(before, objects)
            owned.read_types()
            if self.table and owned.guard is None:
                self.result['resume_supported'] = False
                raise B.Failure('row_identity_unavailable',
                                'Type selection needs a verified source row. Cancel this dialog, then call get_value_types on the cell.',
                                details={'suggested_action':'get_value_types'})
            raise B.Failure('choice_type_required', 'Specify data_type as the displayed type name. The type dialog remains open.')
        table = self.table_for(objects, choice_table)
        row = self.locate(table, match, value, choice_column)
        self.stage = 'choose_row'
        self.active(self.window)
        self.call('choose_row', table)
        self.result.update(method='choice_form', matched_row=row, scope='selectable_rows')
        # Choosing a folder or a row in an unrelated list may open a card instead.
        self.active(self.origin)
        if any(o.get('key') == self.window for o in self.S._read_open_windows(self.c)):
            raise B.Failure('choice_not_completed', 'The choice window is still open. Inspect it before continuing.')

    def verify(self, value, expected):
        self.stage = 'verify'
        self.active(self.origin)
        B.live(self.S, self.c, self.source)
        if self.result.get('method') == 'dropdown' and self.call('drop_list_is_open', self.source).get('open') is not False:
            raise B.Failure('choice_not_completed', 'The drop-down is still open or its state is unknown.')
        actual = self.field_text()
        self.result['value_after'] = actual
        accepted = B.read_property(self.S, self.c, self.source, 'presentation')
        self.result['presentation'] = accepted
        accepted_expected = self.accepted_expected if self.accepted_expected is not None else actual
        if not accepted or accepted not in (accepted_expected, actual):
            raise B.Failure('value_not_confirmed', 'The accepted value does not confirm the selected field text.')
        wanted = expected if expected is not None else value
        displayed = (wanted, self.accepted_expected) if expected is None and self.accepted_expected is not None else (wanted,)
        if wanted is not None and actual not in displayed:
            raise B.Failure('value_not_confirmed', 'The field text differs from the requested value.', details={'expected': wanted})
        if wanted is None and not actual:
            raise B.Failure('value_not_confirmed', 'The selected field is still empty.')
        self.S._resolved_text_input(self.c, self.source['key'], True)
        self.result.update(ok=True, selected=True, verified=True,
                           verification=('exact_text' if actual == wanted else 'selected_item_value')
                           if wanted is not None else 'choice_closed_and_value_read',
                           changed=actual != self.result['value_before'] if self.result['value_before'] is not None else None)


class EnhancedSelector(Selector):
    """Owned UI workflow. Never infer a type, choice or created object from a click alone."""

    def __init__(self, S, c, key, handle, max_rows):
        super().__init__(S, c, key, handle, max_rows)
        self.guard = None
        self.type_session = None
        self.result.update(type_selected=None, type_selection_sent=False, type_verified=None,
                           accepted_value_verified=None)
        self.type_button = None
        self.create_button = None
        self.options = {}

    def observe_send(self, client, guid, key, kind):
        if client is not self.c:
            return
        G = self.S.G
        super().observe_send(client, guid, key, kind)
        if guid == G.CLICK and self.type_button == key:
            self.result['type_selection_sent'] = True
            # The confirmation might already have taken effect even if the
            # response is lost. A later call must not replay this owned OK.
            self.c._selection_type_session = None
            self.result['dialog_open'] = None
        if guid == G.CREATE or guid == G.CLICK and self.create_button == key:
            self.result['creation_sent'] = True
        if self.stage in ('autocomplete_input', 'typed_input') and key == self.source['key'] and kind in ('action', 'commit'):
            if guid not in (G.ACTIVATE, G.OPEN_DROP_LIST, G.CLOSE_DROP_LIST):
                self.result['input_attempted'] = True

    def check_source(self, *, active=True, focus=False):
        if active:
            self.active(self.origin)
        B.live(self.S, self.c, self.source)
        if active and self.guard is not None:
            self.guard.check()
        if active and self.table:
            current = self.call('get_current_item', self.table).get('item', [])
            if ([o.get('key') for o in current] != [self.source['key']] or
                    self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **self.address(self.table)) is not True):
                raise B.Failure('row_edit_interrupted', 'The source cell editor is no longer current.')
        elif active and focus:
            form = self.S._ref_live_object(self.c, B.owner(self.S,self.source['key']))
            if not form or self.S._input_current(self.c, form) != self.source['key']:
                raise B.Failure('input_state_unavailable', 'The source field is not the current editor.')

    def prepare(self):
        S, c = self.S, self.c
        obj = B.live(S, c, self.source)
        origin = S._cell_window(c)
        form = B.owner(S, obj['key'])
        if not form or S._collection_parent(form) != origin:
            raise B.Failure('inactive_window', 'Activate the source form first.')
        form_obj = S._ref_live_object(c, form)
        if not form_obj:
            raise B.Failure('form_unavailable', 'The source form is unavailable.')
        if self.options.get('search_in_choice'):
            P.ensure_selection_pending(S,c,form_obj)
        B.ensure_area_pending(S, c, form)
        pending = S._check_pending_text_input(c)
        if pending:
            raise B.Failure(pending['code'], pending['error'])
        B.ensure_pending(S, c, None)
        S._cell_ready(c, obj['key'], obj['handle'])
        key = S._table_owner(obj['key'])
        strict_documents=self.options.get('search_in_choice') is True
        P.ensure_clean_form(S,c,form_obj,owned=P.ROW.get(),spreadsheet=strict_documents,documents=strict_documents)
        if self.options.get('search_in_choice'):
            from _minor_ui import Target
            Target(S.tc1c.UI_COMPOSITION.get(),**P.address(obj),cls='EditField').flags(writable=True,group_readonly=False)
        if key:
            table = S._ref_live_object(c, key)
            if not table:
                raise B.Failure('table_unavailable', 'The owning table is unavailable.')
            P.require_column(S, table, obj)
            inherited = P.ROW.get()
            if inherited is None and self.options.get('search_in_choice'):
                inherited=P.REPLAY_ROW.get()
                if inherited is not None and (inherited.c is not c or inherited.table['key']!=key):
                    P.fail('current_row_changed','The recorded row guard belongs to another table.')
                if inherited is not None and S._cell_flag(c,S.G.CURRENT_MODE_IS_EDIT,**P.address(table)) is not False:
                    P.fail('row_edit_pending','Finish the existing row editor before standalone replay.')
            if inherited is not None and inherited.c is c and inherited.table['key'] == key:
                self.guard = inherited
                inherited.check()
            else:
                if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(table)) is not False:
                    raise B.Failure('row_edit_pending', 'Finish the existing row editor before starting selection.')
                if self.options.get('search_in_choice'):
                    self.guard=P.current_guard(S,c,table,origin,self.max_rows,{obj['name']},bounded=True)
                else:
                    self.guard = P.current_guard(S, c, table, origin, self.max_rows, {obj['name']})
        self.source, self.origin, self.table = obj, origin, table if key else None
        if key and self.options.get('search_in_choice'):
            P.capture_row(self.guard)
        self.result['source'] = self.address(self.source)
        if obj.get('type') != 'InputField':
            raise B.Failure('unsupported_element_type', 'Select value requires an input field.')
        self.result['value_before'] = P.current_cell(S, c, table, obj['name']) if key else self.field_text()
        before = self.windows()
        if REPORT_CHOICE.get():
            self.report_choice_roots=before
            self.report_origin_form=form_obj
        if self.opening_action('activate', obj, before):
            return
        self.active(origin)
        if key:
            self.guard.check()
            if [o.get('key') for o in self.call('get_current_item', table).get('item', [])] != [obj['key']]:
                raise B.Failure('editor_unavailable', 'The requested column did not become current.')
            if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(table)) is False:
                if self.opening_action('change_row', table, self.windows()):
                    return
        self.check_source(focus=True)

    def objects(self):
        self.active(self.window)
        return self.S._search_objects(self.c, self.window, strict=True)

    def capture_type(self, before, *, sent=True):
        if getattr(self.c, '_pending', 0) or (getattr(self.c, '_io_deadline', None) is not None
                and time.monotonic() >= self.c._io_deadline):
            return False
        self.update_window()
        if self.options.get('search_in_choice') and self.window:
            from _list_ui import unchanged_windows
            roots=self.windows()
            opened=(self.window,) if self.window not in before else ()
            if (opened and not sent) or not unchanged_windows(before,roots,opened=opened):
                P.fail('choice_window_unconfirmed','An unrelated window appeared during source activation.')
        if not self.window or self.window == self.origin or self.window in before:
            return False
        objects = self.objects()
        if any(o.get('class') == 'Table' and o.get('name') == 'TypeTree' for o in objects):
            self.open_type_session(before, objects)
            return True
        return False

    def opening_action(self, action, obj, before, **kw):
        """The platform can open TypeTree during editor activation itself."""
        if self.options.get('search_in_choice'):
            from _list_ui import safe,observe_sends
            from _minor_ui import Target
            Target(self.S.tc1c.UI_COMPOSITION.get(),**self.address(self.source),cls='EditField').flags(writable=True,group_readonly=False)
            guid={'activate':self.S.G.ACTIVATE,'change_row':self.S.G.CHANGE_ROW}[action]
            sent=[]
            def observe(client,actual,key,kind):
                if client is self.c and actual==guid and key==obj['key']:
                    sent.append(kind)
            def accepted():
                return 'action' in sent and 'commit' in sent and safe(self.c)
            with observe_sends(self.c,observe):
                try:
                    self.call(action,obj,**kw)
                except B.Failure as exc:
                    if (accepted() and exc.code in ('column_focus_redirected','current_column_unavailable',
                            'editor_unavailable','row_edit_refused','focus_not_confirmed','target_not_interactive')
                            and self.capture_type(before,sent=True)):
                        return True
                    raise
            return self.capture_type(before,sent=accepted())
        try:
            self.call(action, obj, **kw)
        except B.Failure as exc:
            if exc.code in ('batch_interrupted', 'selection_timeout', 'operation_failed'):
                raise
            if self.capture_type(before):
                return True
            raise
        return self.capture_type(before)

    def windows(self):
        current = self.S._cell_window(self.c)
        return P.open_windows(self.S, self.c, current)

    def update_window(self):
        w = self.S._window(self.c)
        self.window = w.get('key') if w.get('ok') else None
        self.result['window'] = w
        return w

    def open_type_session(self, before, objects):
        table = [o for o in objects if o.get('class') == 'Table' and o.get('name') == 'TypeTree'
                 and '.UnmanagedForm[' in o['key']]
        buttons = {name: [o for o in objects if o.get('class') == 'Button' and o.get('name') == name]
                   for name in ('OK', 'Cancel')}
        self.update_window()
        roots=self.windows()
        if (not self.window or self.S._key_class(self.window) != 'SecondaryFrame' or self.window in before
                or len(table) != 1 or any(len(v) != 1 for v in buttons.values())
                or not any(o.get('class') == 'UnmanagedForm' and o.get('key') == self.S._collection_parent(table[0]['key'])
                           and self.S._collection_parent(o['key']) == self.window for o in objects)
                or any(self.S._collection_parent(v[0]['key']) != self.S._collection_parent(table[0]['key'])
                       for v in buttons.values())):
            raise B.Failure('choice_type_unavailable', 'A newly opened standard type dialog is required.')
        if self.S.tc1c.UI_COMPOSITION.get() is not None:
            from _list_ui import unchanged_windows
            if not unchanged_windows(before,roots,opened=(self.window,)):
                P.fail('choice_type_unavailable','The type dialog was not the only new window.')
        session = dict(source=self.source, origin=self.origin, table=self.table, guard=self.guard,
                       window=self.window, tree=table[0], ok=buttons['OK'][0], cancel=buttons['Cancel'][0],
                       before=set(before), value_before=self.result.get('value_before'))
        session['form']=next(o for o in objects if o.get('class')=='UnmanagedForm'
                             and o['key']==self.S._collection_parent(table[0]['key']))
        if self.options.get('search_in_choice'):
            session['search_intent'] = search_intent(self.options)
        self.type_session = session
        self.c._selection_type_session = session
        self.result.update(source=self.address(self.source), dialog_open=True)
        if self.table and self.guard is None:
            self.result['resume_supported'] = False

    def resume(self, session):
        self.source, self.origin, self.table = session['source'], session['origin'], session['table']
        self.guard, self.window, self.type_session = session['guard'], session['window'], session
        active = self.S._window(self.c)
        if active.get('ok') and active.get('key') and active['key'] != self.window:
            self.c._selection_type_session = None
            raise B.Failure('choice_type_unavailable', 'The owned type dialog is no longer active.')
        self.active(self.window)
        self.check_source(active=False)
        self.validate_dialog()
        self.update_window()
        self.result.update(source=self.address(self.source), dialog_open=True, value_before=session['value_before'])
        if self.table and self.guard is None:
            self.result['resume_supported'] = False

    def validate_dialog(self):
        self.active(self.window)
        session = self.type_session
        if not session or getattr(self.c,'_selection_type_session',None) is not session:
            P.fail('choice_type_unavailable','The type dialog is no longer owned by this selection.')
        objects = self.objects()
        form=session.get('form')
        if form and not any(o.get('class')=='UnmanagedForm' and self.address(o)==self.address(form) for o in objects if o.get('handle')):
            P.fail('choice_type_unavailable','The owned type form instance changed.')
        for field in ('tree', 'ok', 'cancel'):
            original = session[field]
            if not any(self.address(o) == self.address(original) for o in objects if o.get('handle')):
                raise B.Failure('choice_type_unavailable', 'The owned type dialog changed.')
        self.check_source(active=False)

    def read_types(self, selected=None):
        self.stage = 'choose_type' if selected is not None else 'read_types'
        self.validate_dialog()
        reader = P.Scan(self.S, self.c, self.type_session['tree'], self.window, self.max_rows, type_tree=True)
        if self.S.tc1c.UI_COMPOSITION.get() is not None:
            reader.type_guard = self.validate_dialog
        self.result.update(complete=False, available_types=[], cursor_restored=None)
        try:
            with B.observations(self.c):
                names = reader.types(select=selected)
        finally:
            self.result.update(complete=reader.complete, available_types=reader.type_names(),
                               cursor_restored=reader.cursor_restored)
        return names

    def open_choice(self):
        self.stage = 'open_choice'
        self.check_source(focus=True)
        before = self.windows()
        # The exact editor is already confirmed; avoid a redundant activation
        # that can redirect focus immediately before the modal operation.
        self.S._cell_ready(self.c, **self.address(self.source))
        if self.options.get('search_in_choice'):
            from _minor_ui import Target,pair
            scope=self.S.tc1c.UI_COMPOSITION.get()
            def guard():
                self.check_source(focus=True)
                Target(scope,**self.address(self.source),cls='EditField').flags(writable=True,group_readonly=False)
            with scope.final_guard(self.S.G.START_CHOOSING,self.source,guard,verified_receiver=True):
                pair(self.S,self.c,self.S.G.START_CHOOSING,self.source)
        else:
            for kind in ('action', 'commit'):
                require(self.c.send_cmd(self.S.G.START_CHOOSING, **self.address(self.source),
                                        kind=kind, middle=b''))
        self.S._state['window_key'] = None
        self.update_window()
        if self.window == self.origin or not self.window or self.window in before:
            raise B.Failure('choice_not_opened', 'A new choice window did not open.')
        objects = self.objects()
        if self.options.get('search_in_choice') or REPORT_CHOICE.get():
            from _list_ui import unchanged_windows
            roots=self.windows()
            if not unchanged_windows(before,roots,opened=(self.window,)):
                P.fail('choice_window_unconfirmed','The choice form was not the only new window.')
            if REPORT_CHOICE.get():
                if getattr(self,'report_choice_roots',None) is not None and not unchanged_windows(self.report_choice_roots,before):
                    P.fail('choice_window_unconfirmed','The original report window collection changed before opening choice.')
                scope=self.S.tc1c.UI_COMPOSITION.get()
                if scope is not None:
                    scope.roots()
                    scope.observe_structure(objects,self.window)
                    for obj in objects:
                        if obj.get('handle'):scope.step_proofs[(obj['key'],obj['handle'])]=scope.revision(obj['key'])
        if any(o.get('name') == 'TypeTree' and o.get('class') == 'Table' for o in objects):
            self.open_type_session(before, objects)
        return before, objects

    def standard_choice(self, objects):
        if self.options.get('search_in_choice') or REPORT_CHOICE.get():
            from _choice_search import standard_form
            return standard_form(objects)
        forms = [o for o in objects if o.get('class') == 'ManagedForm']
        if len(forms) != 1:
            return None
        form = forms[0]
        path = (form.get('form_name') or '').split('.')
        if len(path) == 3 and path[0] in ('Справочник', 'Catalog', 'Документ', 'Document',
                                        'ПланВидовХарактеристик', 'ChartOfCharacteristicTypes') and path[-1] in ('ФормаВыбора', 'ChoiceForm'):
            return form
        return None

    def report_choice_guard(self,chosen_window):
        if not REPORT_CHOICE.get():return
        from _list_ui import same,unchanged_windows
        scope=self.S.tc1c.UI_COMPOSITION.get()
        roots=getattr(self,'report_choice_roots',None)
        form=getattr(self,'report_origin_form',None)
        if (scope is None or roots is None or form is None or not unchanged_windows(roots,self.windows(),opened=(chosen_window,))
                or self.origin not in roots):
            P.fail('choice_window_unconfirmed','The original report window collection changed before the choice.')
        def confirmed(original,window):
            return any(same(f,original) and f.get('form_name')==original.get('form_name') and
                       f.get('title')==original.get('title') for f in scope.forms_of(window))
        if not confirmed(form,roots[self.origin]):
            P.fail('choice_window_unconfirmed','The original report choice source form changed.')
        frame=getattr(self.guard,'frame',None)
        if frame is not None and not confirmed(frame.report.form,frame.report.window):
            P.fail('choice_window_unconfirmed','The owning report form changed before the choice.')

    def verified_choice_form(self, objects):
        if self.standard_choice(objects):
            return True
        # Allow a named specialized choice form of an object, not an
        # arbitrary newly opened card with a table (e.g. Notes).
        forms = [o for o in objects if o.get('class') == 'ManagedForm']
        if len(forms) != 1:
            return False
        path = (forms[0].get('form_name') or '').split('.')
        return (len(path) == 3 and path[0] in ('Справочник','Catalog','Документ','Document')
                and path[-1].startswith(('ФормаВыбора','ChoiceForm')))

    def choose_type(self, options):
        name = options.get('data_type')
        if options.get('search_in_choice') and REPLAY_OUTCOME.get()=='choice_type_required' and name is not None:
            P.fail('recorded_outcome_changed','The recorded type prompt must not be confirmed.')
        self.read_types(name)
        if name is None:
            raise B.Failure('choice_type_required', 'Specify data_type as an exact displayed name; the type dialog remains open.')
        if self.table and self.guard is None:
            raise B.Failure('row_identity_unavailable', 'The original row was not independently identified. Cancel the dialog and start get_value_types on that cell.')
        self.validate_dialog()
        before = self.windows()
        previous = self.window
        self.type_button = self.type_session['ok']['key']
        if P.current_cell(self.S, self.c, self.type_session['tree'], 0) != name:
            raise B.Failure('choice_type_unconfirmed', 'The current type changed before confirmation.')
        rows = P.collection(self.S, self.c, self.type_session['tree'])
        if len(rows) != 1 or list(rows[0].values()) != [name]:
            raise B.Failure('choice_type_unconfirmed', 'The selection no longer identifies the requested type.')
        scope = self.S.tc1c.UI_COMPOSITION.get()
        if scope is not None:
            def confirm():
                self.validate_dialog()
                if (P.current_cell(self.S,self.c,self.type_session['tree'],0,exact_receiver=True) != name
                        or P.collection(self.S,self.c,self.type_session['tree'],exact_receiver=True) != rows):
                    P.fail('choice_type_unconfirmed','The selected type changed before confirmation.')
            with scope.final_guard(self.S.G.CLICK,self.type_session['ok'],confirm,verified_receiver=True):
                from _minor_ui import pair
                pair(self.S,self.c,self.S.G.CLICK,self.type_session['ok'])
        else:
            self.call('click', self.type_session['ok'])
        self.update_window()
        roots=self.windows()
        if not self.window or self.window == previous or previous in roots:
            raise B.Failure('choice_type_unconfirmed', 'The type dialog did not close.')
        self.c._selection_type_session = None
        self.type_session = None
        self.result.update(type_selected=name, type_verified=True, dialog_open=False)
        if options.get('search_in_choice'):
            from _list_ui import unchanged_windows
            opened=() if self.window==self.origin else (self.window,)
            if not unchanged_windows(before,roots,opened=opened,closed=(previous,)):
                P.fail('choice_window_unconfirmed','Confirming the type changed unrelated windows.')
        if self.window == self.origin:
            self.check_source()
            opened = self.call('drop_list_is_open', self.source).get('open')
            if opened is True:
                if options.get('value') is None or options.get('choice_column') or options.get('choice_table'):
                    raise B.Failure('choice_value_required', 'The chosen type opened a drop-down. Specify value, not text or match.')
                if not self.pick_list(options['value']):
                    raise B.Failure('choice_not_found', 'The exact value is not in the selected type list.')
                return None
            if opened is not False or not options.get('text'):
                raise B.Failure('choice_not_opened', 'Inspect the source editor. Use text for ordinary typed input.')
            self.typed_input(options['text'], options.get('expected'))
            return None
        if not self.window or self.window in before or self.window == previous:
            raise B.Failure('choice_not_opened', 'The type did not open a new owned choice window.')
        objects = self.objects()
        if options.get('text') is not None or not self.standard_choice(objects):
            raise B.Failure('choice_not_opened', 'The selected type opened an unexpected choice window.')
        self.check_source(active=False)
        return objects

    def pick_list(self, value, *, items=None):
        self.stage = 'dropdown'
        self.check_source(focus=True)
        if self.call('drop_list_is_open', self.source).get('open') is not True:
            return False
        items = P.collection(self.S, self.c, self.source, choices=True) if items is None else items
        wanted = [item for item in items if value in (item['text'], item['presentation'])]
        if len(wanted) > 1:
            raise B.Failure('ambiguous_choice', 'Several choices match the exact text or presentation.')
        if not wanted:
            return False
        item = wanted[0]
        if any(o is not item and item['text'].casefold() in
               (o['text'].casefold(), o['presentation'].casefold()) for o in items):
            raise B.Failure('ambiguous_choice', 'The platform cannot distinguish these choice labels.')
        if REPLAY_OUTCOME.get() in ('creation_form_opened', 'choice_type_required'):
            raise B.Failure('recorded_outcome_changed', 'The recorded stopping condition changed; no choice was sent.')
        self.check_source(focus=True)
        if (self.call('drop_list_is_open', self.source).get('open') is not True or
                P.collection(self.S, self.c, self.source, choices=True) != items):
            raise B.Failure('choice_list_changed', 'The choice list changed before selection.')
        self.accepted_expected = item['presentation']
        self.call('choose_from_drop_list', self.source, value=item['text'])
        self.result.update(method='dropdown', requested=value)
        return True

    def close_list(self):
        state = self.call('drop_list_is_open', self.source).get('open')
        if state is True:
            self.check_source(focus=True)
            self.call('close_drop_list', self.source)
            state = self.call('drop_list_is_open', self.source).get('open')
        if state is not False:
            raise B.Failure('choice_list_still_open', 'The drop-down state could not be restored.')

    def try_dropdown(self, options):
        self.stage = 'dropdown'
        self.check_source(focus=True)
        if self.opening_action('open_drop_list', self.source, self.windows()):
            return False
        self.check_source()
        if self.call('drop_list_is_open', self.source).get('open') is False:
            return False
        try:
            if self.pick_list(options['value']):
                return True
        except B.Failure as exc:
            if exc.code != 'choice_list_unavailable':
                raise
        self.close_list()
        return False

    def autocomplete(self, options):
        self.stage = 'autocomplete'
        # Establish an observable baseline; an unknown old list is not proof of
        # freshness, even if the platform later reports generation complete.
        self.check_source(focus=True)
        accepted = B.read_property(self.S, self.c, self.source, 'presentation')
        buffer = B.read_property(self.S, self.c, self.source, 'edit_text')
        if accepted != buffer:
            raise B.Failure('input_pending', 'The field already has an unfinished input buffer.')
        before = self.windows()
        baseline = None
        try:
            if self.opening_action('open_drop_list', self.source, before):
                return False
            if self.call('drop_list_is_open', self.source).get('open') is True:
                baseline = P.collection(self.S, self.c, self.source, choices=True)
        except B.Failure as exc:
            if exc.code != 'choice_list_unavailable':
                raise
        self.close_list()
        self.check_source(focus=True)
        if (B.read_property(self.S, self.c, self.source, 'presentation') != accepted or
                B.read_property(self.S, self.c, self.source, 'edit_text') != buffer):
            raise B.Failure('input_pending', 'The source editor changed before the trial input.')
        self.stage = 'autocomplete_input'
        if self.opening_action('input_text', self.source, before, text=options['search_text'], finish=False):
            return False
        def trial():
            self.check_source(focus=True)
            if (B.read_property(self.S, self.c, self.source, 'presentation') != accepted or
                    B.read_property(self.S, self.c, self.source, 'edit_text') != options['search_text']):
                raise B.Failure('pending_input_changed', 'The trial input no longer belongs to this operation. Inspect the editor; no cancellation was sent.')

        trial()
        self.stage = 'autocomplete_wait'
        if self.call('drop_list_is_open', self.source).get('open') is False:
            self.call('open_drop_list', self.source)
        expires = min(self.c._io_deadline, time.monotonic() + 3)
        # Native generation can be true for another list. Use it only as a
        # bounded wait, then verify this field's actual list and buffer.
        if expires - time.monotonic() > 1.2:
            self.call('wait_for_drop_list_generation', self.source, timeout=1)
        while time.monotonic() < expires:
            trial()
            if self.call('drop_list_is_open', self.source).get('open') is True:
                try:
                    items = P.collection(self.S, self.c, self.source, choices=True)
                except B.Failure as exc:
                    if exc.code != 'choice_list_unavailable':
                        raise
                else:
                    current = B.read_property(self.S, self.c, self.source, 'edit_text')
                    if baseline is not None and items != baseline and current == options['search_text']:
                        if self.pick_list(options['value'], items=items):
                            self.result['method'] = 'autocomplete'
                            return True
                        break
            time.sleep(min(.1, max(0, expires - time.monotonic())))
        self.stage = 'autocomplete_restore'
        trial()
        self.close_list()
        trial()
        self.call('cancel_edit', self.source)
        self.check_source()
        if (B.read_property(self.S, self.c, self.source, 'presentation') != accepted or
                B.read_property(self.S, self.c, self.source, 'edit_text') != buffer or
                self.field_text() != self.result['value_before'] or
                self.call('drop_list_is_open', self.source).get('open') is not False):
            raise B.Failure('input_restore_failed', 'The trial input could not be safely restored; no fallback choice was opened.')
        self.result['autocomplete_restored'] = True
        return False

    def locate_complete(self, table, options):
        self.stage = 'find_choice'
        S, c = self.S, self.c
        columns = P.columns_for(S, c, table)
        rows = P.scan(S, c, table, self.window, self.max_rows)
        match = options.get('match')
        column, value = options.get('choice_column'), options.get('value')
        if match is None and column is None:
            meta = S._table_columns(c, table['key'])
            if (not columns or len(meta) != len(columns)
                    or any(set(r) != set(columns) for r in rows)):
                raise B.Failure('choice_search_incomplete', 'Specify a unique choice_column or match; not all columns can be verified.')
            P.check_columns(rows, columns, columns)
            found_columns = [t for t in columns if any(r[t] == value for r in rows)]
            if len(found_columns) > 1:
                raise B.Failure('ambiguous_choice_column', 'Specify the exact column title or match.')
            match = {found_columns[0]: value} if found_columns else None
        elif match is None:
            match = {column: value}
        if match is not None:
            P.check_columns(rows, columns, match)
        found = [r for r in rows if match is not None and all(r[k] == v for k, v in match.items())]
        if len(found) > 1:
            raise B.Failure('ambiguous_choice', 'Several choice rows match exactly.', details={'match_count': len(found)})
        if not found:
            self.result.update(complete=True, match_count=0, scope='selectable_rows')
            return None
        if REPLAY_OUTCOME.get() == 'creation_form_opened':
            raise B.Failure('recorded_outcome_changed', 'The previously missing value now exists.')
        P.position(S, c, table, self.window, rows, found[0], columns)
        actual = P.map_current(S, c, table, columns, match)
        if actual != match:
            raise B.Failure('choice_changed', 'The positioned choice no longer matches.')
        return found[0]

    def creation(self, objects, table, options):
        self.stage = 'create'
        form = self.standard_choice(objects)
        if not form or REPLAY_OUTCOME.get() == 'selected':
            raise B.Failure('choice_not_found', 'No exact value in the selectable rows.')
        candidates = [o for o in objects if o.get('class') == 'Button' and o.get('name') in ('ФормаСоздать', 'FormCreate')
                      and B.owner(self.S, o['key']) == form['key']]
        before = self.windows()
        if len(candidates) == 1 and all(self.call(action, candidates[0]).get(prop) is True
                                        for action, prop in (('is_visible','visible'), ('is_enabled','enabled'))):
            self.create_button = candidates[0]['key']
            self.call('click', candidates[0])
        elif options.get('match') is None and options.get('choice_column') is None:
            # Only close our own unchanged standard chooser. A native Create
            # outside the field's open list is refused by the platform.
            if self.window not in before or self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(table)) is not False:
                raise B.Failure('creation_unavailable', 'Cannot safely close this choice form.')
            if self.call('current_modified', form).get('modified') is not False:
                raise B.Failure('creation_unavailable', 'The choice form has unconfirmed modifications.')
            require(self.S.tc_close_window(key=self.window))
            self.check_source()
            if self.field_text() != self.result['value_before']:
                raise B.Failure('creation_unavailable', 'The source changed while closing the choice form.')
            self.call('open_drop_list', self.source)
            if self.call('drop_list_is_open', self.source).get('open') is not True:
                raise B.Failure('creation_unavailable', 'Cannot establish the source choice list.')
            items = P.collection(self.S, self.c, self.source, choices=True)
            if any(options['value'] in (i['text'], i['presentation']) for i in items):
                raise B.Failure('choice_changed', 'The requested value is now present in the choice list.')
            before = self.windows()
            self.call('create', self.source)
        else:
            raise B.Failure('creation_unavailable', 'No unique standard create command is available.')
        w = self.update_window()
        self.windows()
        self.check_source(active=False)
        cards = [o for o in self.objects() if o.get('class') == 'ManagedForm'] if self.window else []
        prefix = form['form_name'].rsplit('.', 1)[0] + '.'
        if (not self.window or self.window in before or len(cards) != 1 or
                cards[0].get('form_name') not in (prefix + 'ФормаОбъекта', prefix + 'ObjectForm') or
                not (w.get('title') or '').casefold().endswith(('(создание)', '(create)', '(creation)'))):
            raise B.Failure('creation_unconfirmed', 'The requested creation window could not be confirmed.')
        self.result.update(creation_opened=True, selected=False)
        raise B.Failure('creation_form_opened', 'The creation form is open. Complete it explicitly before selecting the value.')

    def choose_form(self, objects, options):
        if REPLAY_OUTCOME.get() == 'choice_type_required':
            raise B.Failure('recorded_outcome_changed', 'The recorded type picker did not open; no choice was sent.')
        if options.get('text') is not None:
            raise B.Failure('choice_type_unavailable', 'Ordinary typed input requires a confirmed type and source editor.')
        strict = STRICT.get() or advanced(options) or self.guard is not None or self.result.get('type_verified') is True
        if strict and not self.verified_choice_form(objects):
            raise B.Failure('choice_window_unconfirmed', 'The newly opened window is not a confirmed choice form.')
        table = self.table_for(objects, options.get('choice_table'))
        if options.get('search_in_choice'):
            from _choice_search import read, select_button, standard_form
            self.stage = 'find_choice'
            form = standard_form(objects)
            if not form:
                P.fail('choice_window_unconfirmed','Expanded search requires an owned standard choice form.')
            if REPLAY_OUTCOME.get()=='creation_form_opened':
                P.fail('recorded_outcome_changed','Searched selection cannot open a creation form.')
            button=select_button(self.S,self.c,objects,form,enabled=False)
            evidence = read(self.S,self.c,table,form,options)
            self.result.update(complete=False,scope=evidence.scope,search_conditions=evidence.applied)
            row = evidence.match(options)
            self.result.update(complete=True,choice_search=evidence.report(1))
            evidence.reader.position(evidence.evidence,row)
            evidence.verify_status()
            from _list_ui import same
            if not same(select_button(self.S,self.c,self.objects(),form),button):
                P.fail('choice_changed','The choice confirmation command changed.')
        elif strict:
            report_choice=None
            if REPORT_CHOICE.get():
                from _report_settings import report_choice_range
                report_choice=report_choice_range(self,objects,table,options)
            if report_choice is not None:
                view,row=report_choice
                self.report_choice=(view,row)
                row=row.raw
            else:
                row = self.locate_complete(table, options)
            if row is None:
                if options['open_create_if_missing']:
                    self.creation(objects, table, options)
                raise B.Failure('choice_not_found', 'No exact match in the selectable rows.')
        else:
            row = self.locate(table, options.get('match'), options.get('value'), options.get('choice_column'))
        self.stage = 'choose_row'
        self.active(self.window)
        self.check_source(active=False)
        chosen_window = self.window
        if options.get('search_in_choice'):
            from _minor_ui import pair
            from _list_ui import unchanged_windows
            before=self.windows()
            def confirm():
                evidence.reader.guard()
                selected=P.collection(self.S,self.c,table,exact_receiver=True)
                if len(selected)!=1 or evidence.reader.normalize(evidence.reader.bind(selected[0]))!=row:
                    P.fail('choice_changed','The selected choice changed before confirmation.')
                evidence.verify_status()
                if not same(select_button(self.S,self.c,self.objects(),form),button):
                    P.fail('choice_changed','The choice confirmation command changed.')
                self.check_source(active=False)
                self.report_choice_guard(chosen_window)
            scope=self.S.tc1c.UI_COMPOSITION.get()
            with scope.final_guard(self.S.G.CHOOSE_ROW,table,confirm,verified_receiver=True):
                pair(self.S,self.c,self.S.G.CHOOSE_ROW,table)
            self.S._state['window_key']=None
        elif getattr(self,'report_choice',None) is not None:
            from _minor_ui import pair
            view,wanted=self.report_choice
            scope=self.S.tc1c.UI_COMPOSITION.get()
            def confirm():
                view.guard()
                if view.selected()!=[wanted.raw] or view.current(wanted.raw)!=wanted:
                    P.fail('choice_changed','The verified report choice row changed before confirmation.')
                self.check_source(active=False)
                self.report_choice_guard(chosen_window)
            with scope.final_guard(self.S.G.CHOOSE_ROW,table,confirm,verified_receiver=True):
                pair(self.S,self.c,self.S.G.CHOOSE_ROW,table)
            self.S._state['window_key']=None
        elif REPORT_CHOICE.get():
            from _minor_ui import pair
            scope=self.S.tc1c.UI_COMPOSITION.get()
            def confirm():
                self.active(chosen_window);self.check_source(active=False)
                selected=P.collection(self.S,self.c,table,exact_receiver=True)
                if len(selected)!=1 or selected[0]!=row:
                    P.fail('choice_changed','The verified report choice row changed before confirmation.')
                self.report_choice_guard(chosen_window)
            with scope.final_guard(self.S.G.CHOOSE_ROW,table,confirm,verified_receiver=True):
                pair(self.S,self.c,self.S.G.CHOOSE_ROW,table)
            self.S._state['window_key']=None
        else:
            self.call('choose_row', table)
        self.result.update(method='choice_form', matched_row=row)
        self.result.setdefault('scope','selectable_rows')
        self.check_source()
        roots=self.windows()
        if chosen_window in roots:
            raise B.Failure('choice_not_completed', 'The choice window is still open.')
        if options.get('search_in_choice') and not unchanged_windows(before,roots,closed=(chosen_window,)):
            P.fail('choice_window_unconfirmed','Choosing the value changed unrelated windows.')
        if REPORT_CHOICE.get() and getattr(self,'report_choice_roots',None) is not None:
            from _list_ui import unchanged_windows
            if not unchanged_windows(self.report_choice_roots,roots):
                P.fail('choice_window_unconfirmed','The original report window collection was not restored.')

    def typed_input(self, value, expected):
        self.stage = 'typed_input'
        self.check_source(focus=True)
        self.call('input_text', self.source, text=value, finish=False)
        self.check_source(focus=True)
        if self.call('drop_list_is_open', self.source).get('open') is not False:
            raise B.Failure('choice_not_completed', 'Typed input opened a choice list. No automatic confirmation was sent.')
        if not self.table:
            result = self.S._finish_input_text(self.c, self.source['key'], value, self.source['handle'])
            if result.get('edit_finished') is not True:
                raise B.Failure('input_pending', 'Typed input did not finish.', details={'cause': result})
            self.S._remember_text_input(self.c, self.source['key'], value, True, result, self.source['handle'])
        self.result['method'] = 'typed_value'
        self.selection_sent = bool(self.result.get('input_attempted'))

    def verify(self, value, expected):
        self.check_source()
        if self.call('drop_list_is_open', self.source).get('open') is not False:
            raise B.Failure('choice_not_completed', 'The source drop-down is still open or unconfirmed.')
        if self.result.get('method') == 'typed_value':
            self.stage = 'verify'
            accepted = B.read_property(self.S, self.c, self.source, 'presentation')
            actual = (B.read_property(self.S, self.c, self.source, 'edit_text') if self.table else self.field_text())
            wanted = expected if expected is not None else value
            verified, how = B.check_value(self.S, wanted, accepted)
            if self.table and actual not in (value, accepted) and not self.S._numeric_equivalent(actual, accepted):
                verified, how = False, 'unconfirmed'
            self.result.update(value_after=actual, presentation=accepted, verified=verified,
                               verification=how, accepted_value_verified=verified)
            if verified is False:
                raise B.Failure('value_not_confirmed', 'The typed presentation differs from the requested value.')
            self.result.update(ok=True, selected=True, changed=actual != self.result.get('value_before'))
        else:
            super().verify(value, expected)
            self.result['accepted_value_verified'] = None if expected is None and value is None else self.result['verified']
        self.result.pop('window', None)


def run_enhanced(S, c, key, handle, options, *, types_only=False):
    selector = EnhancedSelector(S, c, key, handle, options['max_rows'])
    selector.options = options
    selector.result['changes_started'] = False
    token = ACTIVE.set(c)
    scope = S.tc1c.UI_COMPOSITION.get()
    observer = None
    if scope is not None:
        scope.sent_observers.append(selector.observe_send)
    else:
        observer = S.tc1c.COMMAND_OBSERVERS.set((*S.tc1c.COMMAND_OBSERVERS.get(), selector.observe_send))
    strict_pending=B.STRICT_PENDING.set(True) if options.get('search_in_choice') else None
    try:
        with budget(c, options['timeout']):
            session = getattr(c, '_selection_type_session', None)
            if session and selector.source == P.address(session['source']):
                if session.get('search_intent') is not None and not types_only and session['search_intent'] != search_intent(options):
                    P.fail('choice_intent_changed','Repeat the original search selection with data_type; the owned type dialog remains open.')
                selector.resume(session)
                if selector.table and options.get('search_in_choice'):
                    P.capture_row(selector.guard)
            elif session:
                raise B.Failure('choice_type_unavailable', 'A type dialog owned by another source field is open. Cancel it before selecting another field.')
            else:
                c._selection_type_session = None
                selector.prepare()
            if selector.type_session:
                objects = None
            elif not types_only and options.get('search_text') is not None:
                if selector.autocomplete(options):
                    selector.verify(options['value'], options.get('expected'))
                    return selector.result
                _, objects = selector.open_choice() if not selector.type_session else (None,None)
            elif not types_only and not any(options.get(k) is not None for k in ('match', 'data_type', 'choice_table', 'choice_column', 'text')):
                if selector.try_dropdown(options):
                    selector.verify(options['value'], options.get('expected'))
                    return selector.result
                _, objects = selector.open_choice() if not selector.type_session else (None,None)
            else:
                _, objects = selector.open_choice()
            if types_only:
                if not selector.type_session:
                    raise B.Failure('choice_type_unavailable', 'This field did not open the standard type dialog.')
                selector.read_types()
                selector.result.update(ok=True)
                return selector.result
            if selector.type_session:
                objects = selector.choose_type(options)
            if objects is not None:
                selector.choose_form(objects, options)
            selector.verify(options.get('text') if options.get('text') is not None else options.get('value'), options.get('expected'))
            return selector.result
    except Exception as exc:
        detail = B.error(exc)
        if getattr(c, '_pending', 0) or getattr(c, '_interrupted', False):
            c._selection_type_session = None
            if selector.type_session is not None:
                selector.result['dialog_open'] = None
        if isinstance(exc, TimeoutError):
            detail.update(code='selection_timeout', error='Selection timed out. Inspect the field and open windows.')
        selector.result.update(detail, ok=False, stage=selector.stage, selection_sent=selector.selection_sent,
                               selected=None if selector.selection_sent or selector.result.get('input_attempted') and not types_only else False)
        if detail.get('code') == 'creation_form_opened':
            selector.result['selected'] = False
        return selector.result
    finally:
        if observer is not None:
            S.tc1c.COMMAND_OBSERVERS.reset(observer)
        else:
            scope.sent_observers.remove(selector.observe_send)
        if strict_pending is not None:
            B.STRICT_PENDING.reset(strict_pending)
        ACTIVE.reset(token)
        if S._refs.observed(c) is None:
            S._refs.for_client(c).remember(key, handle)


def get_types(S, c, key, handle, max_rows=500, timeout=180):
    failure = validate_options(value='types', max_rows=max_rows, timeout=timeout)
    if failure:
        return failure
    return run_enhanced(S, c, key, handle, dict(max_rows=max_rows, timeout=timeout), types_only=True)


def search_intent(options):
    return {k: options.get(k) for k in ('value','match','choice_table','choice_column','expected','search_in_choice')}


def validate_options(*, value=None, match=None, choice_table=None, choice_column=None,
                     data_type=None, expected=None, max_rows=500, timeout=180,
                     search_text=None, text=None, open_create_if_missing=False, search_in_choice=False):
    out = dict(ok=False, selected=False, verified=False)
    if sum(v is not None for v in (value, match, text)) != 1 or any(
            v is not None and (type(v) is not str or not v) for v in (value, text, search_text)):
        return dict(out, code='invalid_selection',
                    error='Supply one of nonempty value, match={column title: exact text}, or text after data_type.')
    if match is not None and (not isinstance(match, dict) or not 1 <= len(match) <= 32
                             or any(type(k) is not str or not k or type(v) is not str for k, v in match.items())):
        return dict(out, code='invalid_selection', error='match requires 1 to 32 column titles and string values.')
    if any(v is not None and (type(v) is not str or not v) for v in (choice_table, choice_column, data_type, expected)) or (match is not None and choice_column is not None):
        return dict(out, code='invalid_selection', error='Optional names and expected must be nonempty text; choice_column applies only to value.')
    if (type(open_create_if_missing) is not bool or
            search_text is not None and any(v is not None for v in (match, choice_table, choice_column, data_type, text)) or
            text is not None and (not data_type or choice_table or choice_column or open_create_if_missing)):
        return dict(out, code='invalid_selection', error='search_text applies only to value without choice/type options; text requires data_type and no choice/create options.')
    if type(search_in_choice) is not bool or search_in_choice and (
            text is not None or search_text is not None or open_create_if_missing
            or match is None and choice_column is None):
        return dict(out, code='invalid_selection', error='search_in_choice requires match or value with choice_column, without text, search_text or creation.')
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        return dict(out, code='invalid_row_limit', error='max_rows must be an integer from 1 to 10000.')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        return dict(out, code='invalid_timeout', error='timeout must be greater than 0 and at most 3600 seconds.')


def public_error(action, arguments):
    if action == 'select_values':
        from _multi_value_selection import public_error
        return public_error(arguments)
    if action == 'get_value_types':
        return validate_options(value='types', max_rows=arguments.get('max_rows', 500),
                                timeout=arguments.get('timeout', 180))
    if action == 'select_value':
        return validate_options(**{k: v for k, v in arguments.items() if k in (
            'value', 'match', 'choice_table', 'choice_column', 'data_type', 'expected', 'max_rows',
            'timeout', 'search_text', 'text', 'open_create_if_missing','search_in_choice')})


def run(S, c, key, handle, *, value=None, match=None, choice_table=None, choice_column=None,
        data_type=None, expected=None, max_rows=500, timeout=180,
        search_text=None, text=None, open_create_if_missing=False, search_in_choice=False):
    options = dict(value=value, match=match, choice_table=choice_table, choice_column=choice_column,
                   data_type=data_type, expected=expected, max_rows=max_rows, timeout=timeout,
                   search_text=search_text, text=text, open_create_if_missing=open_create_if_missing,
                   search_in_choice=search_in_choice)
    failure = validate_options(value=value, match=match, choice_table=choice_table,
                               choice_column=choice_column, data_type=data_type, expected=expected,
                               max_rows=max_rows, timeout=timeout, search_text=search_text,
                               text=text, open_create_if_missing=open_create_if_missing,search_in_choice=search_in_choice)
    if failure:
        return dict(failure, target=key)
    if search_in_choice:
        from _minor_ui import composed
        return composed(S,c,'select_value',dict(key=key,handle=handle,**options),
                        lambda scope:run_enhanced(S,c,key,handle,options),seconds=timeout,allow_type_session=True)
    if advanced(options) or data_type or STRICT.get() or getattr(c, '_selection_type_session', None) or REPLAY_OUTCOME.get() in (
            'creation_form_opened', 'choice_type_required'):
        return run_enhanced(S, c, key, handle, options)
    selector = Selector(S, c, key, handle, max_rows)
    token = ACTIVE.set(c)
    observer = S.tc1c.COMMAND_OBSERVERS.set((*S.tc1c.COMMAND_OBSERVERS.get(), selector.observe_send))
    deadline = getattr(c, '_io_deadline', None)
    c._io_deadline = min(deadline if deadline is not None else float('inf'), time.monotonic() + timeout)
    try:
        selector.prepare()
        if match is not None or choice_table or choice_column or data_type or not selector.dropdown(value):
            selector.form(value, match, choice_table, choice_column, data_type)
        selector.verify(value, expected)
        selector.result['accepted_value_verified'] = None if match is not None and expected is None else selector.result.get('verified')
        return selector.result
    except Exception as exc:
        failure = (dict(code='selection_timeout', error='Selection timed out. Inspect the field and open choice window before retrying.')
                   if isinstance(exc, TimeoutError) else B.error(exc))
        if getattr(c, '_pending', 0) or getattr(c, '_interrupted', False):
            c._selection_type_session = None
            if 'dialog_open' in selector.result:
                selector.result['dialog_open'] = None
        return dict(selector.result, **failure, ok=False, selected=None if selector.selection_sent else False,
                    stage=selector.stage, selection_sent=selector.selection_sent)
    finally:
        S.tc1c.COMMAND_OBSERVERS.reset(observer)
        ACTIVE.reset(token)
        c._io_deadline = deadline
        S._refs.for_client(c).remember(key, handle)
