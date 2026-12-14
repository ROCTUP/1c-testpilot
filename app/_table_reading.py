"""Read tables whose selection mode does not support SelectAllRows."""
import re
import sys
import time
from collections import Counter
from contextlib import contextmanager

import _code_execution as execution
import tc1c
import _row_boundary as Boundary


SCAN_LIMIT = 10000


def helper_state(R, c, key, *, row_identity=False):
    service = vars(c).get('_testpilot_service')
    capability = 'table_row_identity' if row_identity else 'table_selection'
    if (not service or capability not in service.get('capabilities', [])
            or (not row_identity and R._state.get('rec_active')) or vars(c).get('_service_pending')):
        return None
    match = re.search(r'\.ManagedForm\[([^]]+)\].*\.Table\[([^]]+)\]$', key)
    if not match:
        return None
    form_id, name = match.groups()
    timeout = min(30, (vars(c).get('_io_deadline') or float('inf')) - time.monotonic())
    options = dict(form_id=form_id, items=[name])
    if row_identity:
        options['row_identity'] = True
    response = execution.execute(R, c, mode='form_details', context='client',
        options=options, timeout=timeout, check_permissions=False)
    R._cell_step(response, 'The table selection mode could not be read.')
    data = response.get('result')
    items = data.get('items') if isinstance(data, dict) else None
    if (not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)
            or data.get('found') is not True or data.get('form_id') != form_id
            or items[0].get('name') != name or items[0].get('selection_mode') not in ('single', 'multiple')
            or type(items[0].get('has_current_row')) is not bool):
        raise R._CellEditFailure('The helper returned no reliable table selection state.',
                                {'code': 'selection_state_unavailable'})
    return items[0]


class Reader:
    def __init__(self, R, c, key, handle, window, result, *, deadline=None, restore_deadline=None,
                 before_change=None, transport=None):
        self.R, self.c, self.key, self.handle = R, c, key, handle
        self.window, self.result = window, result
        self.deadline, self.restore_deadline = deadline, restore_deadline
        self.complete = True
        self.before_change = before_change
        self.current_unavailable = False
        self.modified_witness = None
        self.reverse_range = None
        self.selected_mode = None
        self.current_proven = False
        self.catalog = None
        self.strict = False
        self.unsafe_navigation = False
        self.entry_verified = None
        self.selection_state = None
        from _table_details import transport_stamp
        self.transport = transport if transport is not None else transport_stamp(c)

    @property
    def table(self):
        return dict(key=self.key,handle=self.handle)

    def view_mode(self):
        # A row-activation handler can change the representation. Never
        # reuse a tree proof for a later parent transition.
        nodes = self.catalog.verify() if self.catalog else Boundary.table_nodes(self.R,self.c,self.table)
        mode = Boundary.view_mode(self.R,self.c,self.table,nodes)
        if hasattr(self,'_view_mode') and self._view_mode != mode:
            self.fail('table_view_changed','The table view mode changed during reading.')
        self._view_mode = mode
        self._folder_risk = Boundary.folder_risk(self.R,self.table,mode,nodes)
        return mode

    def guard_folder(self,state=None):
        self.view_mode()
        state=state if state is not None else self.selection_state
        if (self._folder_risk or state and state.get('view_mode')=='hierarchical_list'
                and state.get('has_current_parent') is not False):
            self.fail('row_coverage_unverified','The current hierarchical folder has no safe positional range.')

    def check_time(self):
        from _table_details import transport_stamp,unsafe
        if transport_stamp(self.c)!=self.transport:
            self.unsafe_navigation=True
            self.fail('connection_changed','The table connection changed during reading.')
        if unsafe(self.c):
            self.unsafe_navigation=True
            self.fail('row_state_unavailable','The connection has an unfinished operation.')
        deadline = self.deadline if self.deadline is not None else vars(self.c).get('_io_deadline')
        if deadline is not None and time.monotonic() >= deadline:
            self.fail('row_read_timeout', 'The table reading deadline expired.')

    @contextmanager
    def movement_witness(self):
        """Finish a sent movement's witness using the reserved restore budget."""
        previous = self.deadline
        if self.restore_deadline is not None:
            self.deadline = self.restore_deadline
        try:
            yield
        finally:
            self.deadline = previous

    def call(self, name, **kw):
        self.check_time()
        if self.before_change is not None and name in (
                'select_all_rows', 'deselect_all_rows', 'goto_row', 'goto_first_row',
                'goto_next_row', 'goto_previous_row', 'goto_last_row'):
            self.before_change(name)
            self.check_time()
        result=self.R._cell_step(getattr(self.R, 'tc_' + name)(self.key, handle=self.handle, **kw),
                                 'Table reading failed: ' + name)
        from _table_details import transport_stamp
        if transport_stamp(self.c)!=self.transport:
            self.unsafe_navigation=True
            self.fail('connection_changed','The table connection changed during reading.')
        return result

    def fail(self, code, message):
        raise self.R._CellEditFailure(message, {'code': code})

    def rows(self):
        if self.strict:
            from _selection_proof import collection
            self.check_time()
            return collection(self.R,self.c,self.table,exact_receiver=True)
        return self.call('get_selected_rows')['rows']

    def guard(self):
        self.check_time()
        self.R._cell_window(self.c, self.window)
        self.check_time()
        if self.R._cell_flag(self.c, self.R.G.CURRENT_MODE_IS_EDIT, self.key, self.handle) is not False:
            self.fail('row_edit_pending', 'Row editing started during table reading.')
        if self.modified_witness is not None and Boundary.modified(self.R,self.c,self.table)!=self.modified_witness:
            self.fail('form_changed_during_read','The form modification state changed during table reading.')
        self.check_time()

    def clear_current(self):
        if self.R._guid_available(self.c, self.R.G.DESELECT_ALL_ROWS):
            self.call('deselect_all_rows')
        else:
            self.call('goto_row', toggle_selection=True)
        if self.rows():
            self.fail('selection_cleanup_failed', 'The current row selection was not cleared.')

    def current_exists(self, state):
        self.check_time()
        if state is not None:
            return state['has_current_row']
        if self.R._guid_available(self.c, self.R.G.GET_CURRENT_ROW):
            if self.strict or self.catalog is not None and self.catalog.columns and callable(getattr(self.c,'send_cmd',None)):
                r = self.c.send_cmd(self.R.G.GET_CURRENT_ROW,self.key,kind='read',
                                    middle=self.R.RC,handle=self.handle)
                if not r.get('ok'):
                    self.fail('current_row_unavailable','The current row could not be read.')
                return bool(tc1c.decode_complete_rows(r['raw'],current=True,expected_receiver=self.key))
            return bool(self.call('get_current_row')['row'])
        # A successful, non-null cell read proves a current row, including empty text.
        columns = self.catalog.columns if self.catalog is not None and self.catalog.columns else self.R._table_columns(self.c, self.key)
        columns = [column for column in columns if column.get('name')]
        names = Counter(column['name'] for column in columns)
        unavailable = False
        for column in columns:
            self.check_time()
            if names[column['name']] != 1:
                self.fail('ambiguous_column', 'Use a column element name returned by find_objects for this table.')
            try:
                if self.strict:
                    from _selection_proof import current_cell
                    from _field_batches import Failure
                    try:
                        observed = current_cell(self.R,self.c,self.table,column['name'],
                                                raw_value=True,exact_receiver=True)
                    except Failure:
                        unavailable = True
                        continue
                    if observed is not None:
                        return True
                    continue
                value = self.R._read_cell_text(self.c, self.key, self.handle, column['name'], resolved=[column])
            except tc1c.OperationError as exc:
                if exc.status == 12:
                    unavailable = True
                    continue
                if exc.status not in (11, 13):
                    raise
                continue
            if value.get('ok') and value.get('text') is not None:
                return True
            if not value.get('ok') and value.get('status_code') == 12:
                unavailable = True
                continue
            if not value.get('ok') and value.get('status_code') not in (11, 13):
                self.R._cell_step(value, 'The current table row could not be checked.')
        if unavailable:
            self.current_unavailable = True
            self.fail('selection_state_unavailable', 'A cell was unavailable (status 12); the current row could not be established.')
        return False

    def bulk_rows(self):
        self.call('select_all_rows')
        # On Linux a newly opened dynamic list can initially select only the two
        # endpoints. Repeat selection before fetching the rows; no intermediate
        # read is needed, so even a large list is transferred only once.
        # Do not infer the client's OS from the host running this Python process.
        self.call('select_all_rows')
        return self.rows()

    def establish_current(self, state, positive_rows, *, complete=True):
        """Positive selection alone is not proof that GotoRow has a receiver."""
        if self.current_proven:
            return
        self.selection_state=state
        if state is not None and not vars(self.c).get('_service_pending'):
            live = helper_state(self.R,self.c,self.key)
            self.guard()
            self.current_proven = bool(live and live['has_current_row'])
            if self.current_proven:
                return
        try:
            # A selection handler may have changed the cursor since the
            # preflight helper read. Use a fresh witness.
            self.current_proven = self.current_exists(None)
        except self.R._CellEditFailure as exc:
            if (exc.details.get('code') != 'selection_state_unavailable'
                    or vars(self.c).get('_pending') or not positive_rows):
                raise
        if self.current_proven:
            return
        return self.position_first(positive_rows,complete=complete)

    def position_first(self, positive_rows, *, complete=True):
        if not positive_rows:
            self.fail('current_row_unavailable','No current row or populated table could be established.')
        self.guard()
        self.guard_folder()
        self.result['cursor_repositioned'] = None
        self.call('goto_first_row')
        self.guard()
        one = self.rows()
        if len(one) != 1 or (complete and one[0] not in positive_rows):
            self.fail('current_row_unavailable','The first row could not be established.')
        if one == positive_rows:
            # A no-op reply with the same stale singleton is not a new
            # cursor witness. Check the actual current row independently.
            try:
                observed = self.current_exists(None)
            except self.R._CellEditFailure:
                observed = False
            if not observed:
                live = helper_state(self.R,self.c,self.key)
                observed = bool(live and live.get('has_current_row'))
            if not observed:
                self.fail('current_row_unavailable','The unchanged singleton does not prove a current row.')
        self.current_unavailable = False
        self.current_proven = True
        self.result['cursor_repositioned'] = True
        return one

    def read(self, state, *, allow_sequential=True, selection_verified_empty=False, max_rows=None):
        self.selection_state=state
        self.selected_mode = state['selection_mode'] if state is not None else None
        before_first = None
        if state is None or state['selection_mode'] == 'multiple':
            rows = self.bulk_rows()
            before_first = rows
            if len(rows) > 1 or state is not None or (selection_verified_empty and rows):
                self.selected_mode = 'multiple'
                return rows
        # Never address an unavailable current row with an unqualified GotoRow.
        if not allow_sequential:
            self.result['row_activation_possible'] = True
        had_current = self.current_exists(state)
        had_repositioned = 'cursor_repositioned' in self.result
        previous_repositioned = self.result.get('cursor_repositioned')
        if had_current:
            self.call('goto_row')
        else:
            self.guard()
            self.guard_folder(state)
            if before_first is None:
                before_first = self.rows()
            self.result['cursor_repositioned']=None
            self.call('goto_first_row', toggle_selection=True)
        with self.movement_witness():
            self.guard()
        current = self.rows()
        if not current:
            if had_current:
                self.fail('selection_state_unavailable', 'The existing current row could not be selected.')
            if (not self.R._guid_available(self.c,self.R.G.GET_CURRENT_ROW)
                    and self.catalog is not None and self.catalog.columns and all(
                    not self.catalog.textual(o) or self.catalog.visibility.get(o['key']) is False
                    for o in self.catalog.columns)):
                self.fail('row_coverage_unverified', 'No physical row could be established from the non-text table.')
            if had_repositioned:
                self.result['cursor_repositioned']=previous_repositioned
            else:
                self.result.pop('cursor_repositioned',None)
            return []
        if not had_current:
            if current==before_first:
                try:
                    proved=self.current_exists(None)
                except self.R._CellEditFailure:
                    proved=False
                if not proved:
                    live=helper_state(self.R,self.c,self.key)
                    proved=bool(live and live.get('has_current_row'))
                if not proved:
                    self.current_unavailable=True
                    self.fail('current_row_unavailable','The unchanged selection does not establish a current row.')
            self.result['cursor_repositioned'] = True
            if len(current) > 1:
                # GotoFirstRow with selection can extend an existing range. Rows now
                # prove that navigation reached a populated table; collapse the range
                # before probing bulk selection, without treating it as the full table.
                self.call('goto_row')
                self.guard()
                current = self.rows()
        self.current_proven = bool(current)
        if len(current) != 1:
            self.fail('selection_state_unavailable', 'A single current row could not be selected.')
        if state is None:
            self.clear_current()
            self.guard()
            rows = self.bulk_rows()
            if rows:
                self.selected_mode = 'multiple'
                return rows
            self.call('goto_row')
            self.guard()
        if not allow_sequential:
            self.fail('table_requires_sequential_read',
                      'This table requires sequential row reading. Use read_rows; its rows cannot be included in a stable form snapshot.')
        self.selected_mode = 'single'
        if Boundary.recording(self.R):
            self.fail('table_read_not_recordable','Sequential row navigation cannot be safely replayed from raw XML commands. Read the table outside scenario recording.')
        self.guard_folder(state)
        return self.walk(current[0], max_rows=max_rows)

    def single_step(self, direction, *, require_readonly=False):
        """A cleared single-selection mark distinguishes movement from equal text."""
        self.guard()
        if self.catalog is not None:
            self.view_mode()
            if self._folder_risk:
                self.fail('table_view_changed','The table folder cannot safely be traversed.')
        if require_readonly and not Boundary.readonly(self.R,self.c,self.table):
            self.fail('table_state_changed','The table is no longer confirmed read-only.')
        self.unsafe_navigation = True
        self.clear_current()
        if require_readonly and not Boundary.readonly(self.R,self.c,self.table):
            self.fail('table_state_changed','The table is no longer confirmed read-only.')
        self.call('goto_'+direction+'_row')
        with self.movement_witness():
            rows = self.rows()
        if len(rows)>1:
            self.fail('selection_state_unavailable','Single-row navigation selected multiple rows.')
        self.unsafe_navigation = False
        return rows

    def walk(self, original, *, max_rows=None):
        # Relative ordinals are established by actual selection markers. Do
        # not restore with GotoFirstRow: for a tree that can be sibling-local.
        self.result['cursor_restored'] = False
        safe_end = not Boundary.readonly(self.R,self.c,self.table)
        if safe_end:
            self.modified_witness = Boundary.modified(self.R,self.c,self.table)
            if self.modified_witness is None:
                self.fail('form_state_unavailable','The form modification state could not be checked.')
        route = {0:original}
        pos = 0
        try:
            while True:
                rows = self.single_step('previous')
                if not rows:
                    break
                pos -= 1
                route[pos] = rows[0]
                if len(route)>SCAN_LIMIT:
                    self.fail('row_scan_limit','Sequential table reading exceeds 10000 rows.')
            self.call('goto_row')
            first = self.rows()
            if first != [route[pos]]:
                self.unsafe_navigation = True
                self.fail('row_coverage_unverified','The first displayed row changed during reading.')
            if safe_end:
                if not Boundary.root(self.R,self.table,mode=self.view_mode(),exhausted=True) or self.rows()!=first:
                    self.unsafe_navigation = True
                    self.fail('row_coverage_unverified','The first root row could not be established.')
                self.unsafe_navigation = True
                result = self.read_backward(first[0],max_rows)
                self.unsafe_navigation = False
                # The reverse scan ends at the independently proved first row.
                if any(self.reverse_range[i-pos]!=r for i,r in route.items() if 0<=i-pos<len(self.reverse_range)) or -pos>=len(self.reverse_range):
                    self.unsafe_navigation = True
                    self.fail('row_coverage_unverified','The original cursor route changed.')
                route = {i+pos:r for i,r in enumerate(self.reverse_range)}
                return result
            result = []
            while True:
                if max_rows is not None and len(result)>=max_rows:
                    self.complete = False
                    return result
                if len(result)>=SCAN_LIMIT:
                    self.fail('row_scan_limit','Sequential table reading exceeds 10000 rows.')
                result.append(route[pos])
                rows = self.single_step('next',require_readonly=True)
                if not rows:
                    self.call('goto_row')
                    if self.rows()!=[route[pos]]:
                        self.unsafe_navigation=True
                        self.fail('row_state_changed','The last displayed row changed.')
                    return result
                pos += 1
                if pos in route and route[pos]!=rows[0]:
                    self.unsafe_navigation=True
                    self.fail('row_state_changed','The previously observed row route changed.')
                route[pos]=rows[0]
        finally:
            failed=sys.exc_info()[0] is not None
            from _table_details import unsafe
            try:
                if unsafe(self.c) or self.unsafe_navigation:
                    self.fail('cursor_restore_failed','The last row movement is uncertain; no blind restoration was attempted.')
                self.deadline=self.restore_deadline
                self.guard()
                selected=self.rows()
                if not selected:
                    self.call('goto_row')
                    selected=self.rows()
                if selected != [route[pos]]:
                    self.fail('cursor_restore_failed','The current row no longer agrees with its known route.')
                while pos!=0:
                    direction=1 if pos<0 else -1
                    expected=route[pos+direction]
                    if self.single_step('next' if direction==1 else 'previous') != [expected]:
                        self.fail('cursor_restore_failed','The original row route changed during restoration.')
                    pos+=direction
                self.result['cursor_restored']=True
            except Exception as exc:
                self.unsafe_navigation=True
                self.result.update(cursor_restored=False,cursor_restore_error=str(exc))
                if not failed:
                    raise

    def read_backward(self,first,max_rows):
        # Starting at a known root, GotoLastRow reaches its last sibling.
        # Do not step forward from a sibling which may create an editor.
        self.call('goto_last_row')
        self.guard()
        if not Boundary.leaf(self.R,self.table):
            self.fail('row_coverage_unverified','The last sibling may have displayed descendants.')
        self.call('goto_row')
        reverse=[]
        while True:
            self.guard()
            rows=self.rows()
            if len(rows)!=1:
                self.fail('selection_state_unavailable','The current row was not uniquely selected.')
            reverse.append(rows[0])
            if len(reverse)>SCAN_LIMIT:
                self.fail('row_scan_limit','Sequential table reading exceeds 10000 rows.')
            # A row with displayed children complicates the sibling proof;
            # never claim a flat range by ignoring those children.
            if not Boundary.leaf(self.R,self.table):
                self.fail('row_coverage_unverified','The selected range is not confirmed flat.')
            self.clear_current()
            self.call('goto_previous_row')
            if not self.rows():
                if not Boundary.root(self.R,self.table,mode=self.view_mode(),exhausted=True):
                    self.fail('row_coverage_unverified','The beginning of the root range is unavailable.')
                self.call('goto_row')
                if self.rows()!=[first] or reverse[-1]!=first:
                    self.fail('row_coverage_unverified','The starting row changed during reading.')
                self.guard()
                self.reverse_range=list(reversed(reverse))
                if max_rows is not None and len(self.reverse_range)>max_rows:
                    self.complete=False
                    return self.reverse_range[:max_rows]
                return self.reverse_range
