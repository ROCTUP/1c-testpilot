"""Bounded, ordered evidence for the new choice/list workflows.

An editable table can insert a row on Next. Never probe that boundary or
request a whole unknown selection merely to find out that it exceeds a limit.
The original selection scanner and public read_rows retain their contracts.
"""
from collections import Counter
from dataclasses import dataclass

import tc1c
import _field_batches as B
import _minor_ui as M
import _selection_proof as P


def fail(message, **details):
    P.fail('choice_search_incomplete', message, **details)


def form_nodes(scope,window,form):
    """One fresh strict recursive reply supplies the entire pinned lineage."""
    active=scope.active()
    if not M.same(active,window):
        fail('The original selection window is no longer active.')
    rows=scope.structure(window['key'])
    nodes={o['key']:o for o in rows}
    nodes[active['key']]=active
    forms=[o for o in rows if o.get('class') in ('ManagedForm','UnmanagedForm')
           and scope.S._collection_parent(o['key'])==active['key']]
    if len(forms)!=1 or not M.same(forms[0],form) or forms[0].get('form_name')!=form.get('form_name'):
        fail('The original selection form was replaced.')
    return nodes


def pinned(scope,target):
    nodes=form_nodes(scope,target.window,target.form)
    roots={target.window['key']:nodes[target.window['key']]}
    current=scope.live(target.pinned,roots=roots,cache=nodes)
    if not M.same(current,target.obj) or any(not M.same(nodes.get(n['key']),n) for n in target.path):
        fail('The original selection receiver or a containing group changed.')
    return nodes


def standard_columns(S, c, table, *, grouped=False):
    objects = S._search_objects(c, table['key'], strict=True)
    cols = [o for o in objects if o.get('class') == 'EditField'
            and S._table_owner(o['key']) == table['key']]
    names, titles = Counter(o.get('name') for o in cols), Counter(o.get('title') for o in cols)
    return {o['title']: o for o in cols if o.get('title') and o.get('name') and o.get('handle')
            and names[o['name']] == titles[o['title']] == 1
            and (grouped or S._collection_parent(o['key']) == table['key'])}


@dataclass(frozen=True)
class Range:
    rows: list
    columns: dict
    mode: str | None
    raw_edges: tuple | None = None


class Reader:
    def __init__(self, S, c, table, limit, *, grouped=False, flat=False, anchors=None, highlight=False):
        self.S, self.c, self.table, self.limit = S, c, table, limit
        self.scope = tc1c.UI_COMPOSITION.get()
        if self.scope is None or self.scope.c is not c:
            fail('A bounded choice scan requires its owned UI operation.')
        self.target = M.Target(self.scope, **P.address(table), cls='Table')
        self.target.flags()
        self.form = self.target.form
        self.window = self.target.window['key']
        self.columns = standard_columns(S, c, table, grouped=grouped)
        self.grouped=grouped
        self.flat = flat
        self.highlight = set(highlight or ())
        self.required = list(anchors or ())
        if any(t not in self.columns for t in self.required):
            fail('A requested choice column is missing or ambiguous.')
        if any(S._cell_flag(c,S.G.CURRENT_VISIBLE,**P.address(self.columns[t])) is not True
               for t in self.required):
            fail('A requested choice column is not visibly readable.')
        self.anchors = ([self.columns[t] for t in self.required] if self.required else
                        [o for o in self.columns.values() if o.get('type') in ('InputField','LabelField','CheckBoxField')
                         and S._cell_flag(c, S.G.CURRENT_VISIBLE, **P.address(o)) is True])
        if not self.anchors:
            fail('The table has no independently readable choice column.')
        self.modified = S._cell_flag(c,S.G.CURRENT_MODIFIED,**P.address(self.form))
        if self.modified is None:
            fail('The owning form modification state is unavailable.')
        self.mode = None
        self.after_move = False
        P.ensure_selection_pending(S,c,self.form)
        B.ensure_pending(S,c,None)
        B.ensure_area_pending(S,c,self.form['key'])
        P.ensure_clean_form(S,c,self.form,spreadsheet=True,documents=True)
        self.guard()

    def guard(self, *, current=False):
        nodes=pinned(self.scope,self.target)
        S, c = self.S, self.c
        live=[o for o in nodes.values() if o.get('class')=='EditField' and S._table_owner(o['key'])==self.table['key']]
        titles,names=Counter(o.get('title') for o in live),Counter(o.get('name') for o in live)
        live_columns={o['title']:o for o in live if o.get('title') and o.get('name')
                      and titles[o['title']]==names[o['name']]==1
                      and (self.grouped or S._collection_parent(o['key'])==self.table['key'])}
        if set(live_columns)!=set(self.columns):
            fail('The choice columns changed during the bounded scan.')
        for title,col in self.columns.items():
            fresh=live_columns.get(title)
            if not M.same(fresh,col) or fresh.get('name')!=col.get('name') or fresh.get('type')!=col.get('type'):
                fail('A choice column changed during the bounded scan.')
        if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(self.table)) is not False:
            P.fail('row_edit_pending', 'Finish the row editor before reading the choice table.')
        err = S._table_page_error(c, self.table['key'], strict=True,objects=nodes)
        if err:
            B.require_result(err)
        if S._cell_flag(c,S.G.CURRENT_MODIFIED,**P.address(self.form)) is not self.modified:
            fail('The form changed while reading its choice rows.')
        if (getattr(c,'_pending_text_input',None) or getattr(c,'_pending_area_edits',None)):
            P.fail('input_pending','An unfinished editor appeared during the choice scan.')
        if current and self.current_presence()[0] is not True:
            fail('The current row could not be established before navigation.')

    def move(self, direction, *, toggle=False, fields=None,expected_current=None,expected_selection=None):
        S, c, G = self.S, self.c, self.S.G
        guid = dict(first=G.GOTO_FIRST_ROW, last=G.GOTO_LAST_ROW,
                    up=G.GOTO_PREVIOUS_ROW, current=G.GOTO_ROW)[direction]
        mid = tc1c.mk_gotorow(fields=list((fields or {}).items()), toggle_selection=toggle) if direction == 'current' else b'\xe2' if toggle else S.RS
        pad = tc1c.GOTOROW_PAD if fields else None
        def verify():
            self.guard(current=direction=='current' and not fields and expected_current is None)
            if expected_selection is not None and P.collection(S,c,self.table,exact_receiver=True)!=expected_selection:
                fail('The selection changed before navigation.')
            if expected_current is not None:
                self.bind(expected_current)
        if self.scope.probing:
            # A final mark witness is itself a bounded read-only traversal.
            # The enclosing proof suppresses the generic mutation guard;
            # retain this reader's exact navigation guard for every move.
            verify()
        with self.scope.final_guard(guid, self.table,verify,
                                    verified_receiver=True):
            r = c.send_cmd(guid, **P.address(self.table), kind='read', middle=mid, pad=pad)
        B.require_result(r)
        self.after_move=True
        if fields and tc1c.decode_goto_row(r['raw']) is not True:
            P.fail('choice_changed', 'The exact choice row could not be positioned.')

    def selected(self, bound=2):
        if not self.after_move:
            self.guard()
        self.scope.guard()
        self.after_move=False
        rows = P.collection(self.S, self.c, self.table, exact_receiver=True)
        if len(rows) > bound:
            fail('The observed selection exceeds the expected bounded range.')
        if any(not isinstance(r, dict) or not r or any(not isinstance(v, str) for v in r.values()) for r in rows):
            fail('A choice row is not a complete readable collection.')
        return rows

    def current_presence(self):
        S, c = self.S, self.c
        values, absent = {}, 0
        for col in self.anchors:
            try:
                v = P.current_cell(S, c, self.table, col['name'], raw_value=True, exact_receiver=True)
            except tc1c.OperationError as exc:
                if exc.status==10:
                    continue  # An unsupported column is not evidence of absence.
                if exc.status != 11:
                    raise
                absent += 1
                continue
            if v is not None:
                values[col['title']] = v
        if values:
            return True, values
        # On newer clients a structurally empty/native current-row reply also
        # distinguishes a row with blank cells from no current row.
        if S._guid_available(c, S.G.GET_CURRENT_ROW):
            present,row=self.current_marker()
            if present is True and absent==len(self.anchors):
                fail('The native current row contradicts the cell state.')
            return present,row
        if absent==len(self.anchors):
            # On 8.3, the independently confirmed first/last boundary
            # probes additionally require an empty exact selected collection.
            return False,{}
        return None, {}

    def current_marker(self):
        S,c=self.S,self.c
        r=c.send_cmd(S.G.GET_CURRENT_ROW,**P.address(self.table),kind='read',middle=S.RC)
        B.require_result(r)
        raw=r['raw']
        if tc1c.empty_current_row(raw,self.table['key']):
            return False,{}
        try:
            rows=tc1c.decode_complete_rows(raw,current=True,expected_receiver=self.table['key'])
        except ValueError:
            fail('The native current row reply is incomplete.')
        if len(rows)==1:return True,rows[0]
        fail('The native current row is not structurally confirmed.')

    def bind(self, row):
        if any(t not in row for t in self.required):
            fail('The choice row does not cover the requested columns.')
        if not row or any(t not in self.columns for t in row):
            fail('The native row has an ambiguous or unsupported column.')
        positive=False
        for title, value in row.items():
            col = self.columns[title]
            actual = P.current_cell(self.S, self.c, self.table, col['name'], raw_value=True, exact_receiver=True)
            if actual != value and not (actual is None and value == ''):
                fail('The current cell disagrees with the selected row.', column=title)
            positive=positive or actual is not None
        if not positive:
            if not self.S._guid_available(self.c,self.S.G.GET_CURRENT_ROW):
                fail('Blank cells alone do not establish a current row.')
            present,current=self.current_marker()
            if not present or current!=row:
                fail('The blank selected row lacks an independent current-row witness.')
        if not self.flat and not self.leaf():
            fail('The choice range contains an unverified expanded branch.')
        return row

    def leaf(self):
        def confirmed(guid):
            r=self.c.send_cmd(guid,**P.address(self.table),kind='read',
                              middle=tc1c.mk_tree_middle(b'\xe1\xcb\x55'),pad=tc1c.tree_row_pad())
            B.require_result(r)
            if tc1c._reply_status_offset(r['raw'],guid,expected_receiver=self.table['key']) is None:
                fail('The branch state belongs to an unconfirmed receiver.')
            return tc1c.decode_expanded(r['raw'])
        expandable=confirmed(self.S.G.CAN_BE_EXPANDED)
        return expandable is False or expandable is True and confirmed(self.S.G.EXPANDED) is False

    def isolated(self, *, allow_empty=False):
        rows=self.selected()
        if not rows:
            present,_=self.current_presence()
            if present is False and allow_empty:
                return None
            if present is not True:
                fail('The current choice row is unavailable.')
            self.move('current')
            rows=self.selected()
        if len(rows) != 1:
            fail('The current choice row is not isolated.')
        return self.bind(rows[0])

    def root(self, row):
        if not self.flat:
            if self.scope.probing:self.guard(current=True)
            with self.scope.final_guard(self.S.G.GO_ONE_LEVEL_UP,self.table,
                                        lambda:self.guard(current=True),verified_receiver=True):
                r = self.S.tc_go_one_level_up(**P.address(self.table))
            if r.get('status_code') != 12:
                fail('The start of the selectable choice range is not a confirmed root.')
        if self.selected()!=[row] or self.bind(row)!=row:
            fail('The initial choice row changed.')

    def first(self):
        self.move('first')
        row = self.isolated(allow_empty=True)
        if row is not None:
            self.root(row)
        return row

    def clear(self, row):
        self.move('current',toggle=True,expected_current=row,expected_selection=[row])
        if self.selected():
            fail('The confirmed current choice row could not be deselected.')
        self.bind(row)

    def establish_mode(self, first):
        self.clear(first)
        self.move('up')
        result = self.selected()
        self.bind(first)
        if not result:
            return 'single'
        if result == [first]:
            return 'multiple'
        fail('The left boundary does not establish a supported selection mode.')

    def backward(self):
        first = self.first()
        if first is None:
            self.move('last')
            if self.isolated(allow_empty=True) is not None:
                fail('The empty choice range changed during observation.')
            return [], None
        mode = self.establish_mode(first)
        self.move('last')
        current = self.isolated()
        reverse = [current]
        while True:
            if mode == 'single':
                self.clear(current)
                self.move('up')
                selected = self.selected()
                if not selected:
                    self.bind(current)
                    break
                if len(selected) != 1:
                    fail('The single-selection choice range changed.')
                next_row = self.bind(selected[0])
            else:
                self.move('up',toggle=True,expected_current=current,expected_selection=[current])
                selected = self.selected()
                if selected == [current]:
                    self.bind(current)
                    break
                delta = P.multiset(selected) - P.multiset([current])
                if P.multiset([current]) - P.multiset(selected) or sum(delta.values()) != 1 or len(selected) != 2:
                    fail('The adjacent range did not extend by one row.')
                next_row = self.bind(dict(next(iter(delta))))
                self.move('current',expected_current=next_row)
                if self.selected() != [next_row]:
                    fail('The adjacent current row could not be isolated.')
            reverse.append(next_row)
            if len(reverse) > self.limit:
                fail('The choice table exceeds max_rows.', truncated=True)
            current = next_row
        if current != first:
            fail('The reverse choice range disagrees with its original start.')
        self.isolated()
        self.root(first)
        return list(reversed(reverse)), mode

    def read(self):
        with B.observations(self.c):
            a, mode = self.backward()
            b, second_mode = self.backward()
            if a != b or mode != second_mode:
                fail('The bounded choice table changed between its independent scans.')
            self.guard()
            self.mode = mode
            edges=(P.signature(a[0]),P.signature(a[-1])) if a else (None,None)
            return Range([self.normalize(r) for r in a], self.columns, mode,edges)

    def normalize(self,row):
        # Only a search result can contain native Find highlighting.
        # A value-list string can itself contain that exact markup.
        return {k:P.plain(v) if k in self.highlight else v for k,v in row.items()}

    def position(self, evidence, row, *, titles=None):
        # Determine the literal address from a previously verified complete
        # range. Never send a wildcard or continue on a failed seek.
        witness = P.distinctive(evidence.rows, row, evidence.columns if titles is None else titles, literal=True)
        if not witness:
            P.fail('row_identity_unavailable', 'No unique literal positioning criteria identify this choice row.')
        self.move('first')
        if evidence.rows[0]!=row:
            self.move('current', fields=witness)
        actual = self.isolated()
        if self.normalize(actual) != row:
            P.fail('choice_changed', 'The positioned choice row changed since the scan.')
        return witness

    def position_index(self,evidence,index):
        """Proven literal-list ordinal, never used as a reference identity."""
        if not 0<=index<len(evidence.rows):
            fail('The list index is outside the confirmed range.')
        self.move('last')
        for i in range(len(evidence.rows)-1,index-1,-1):
            actual=self.isolated()
            if self.normalize(actual)!=evidence.rows[i]:
                fail('The ordered literal list changed before positioning.')
            if i>index:
                self.move('up')


def read(S, c, table, limit, **kw):
    reader = Reader(S, c, table, limit, **kw)
    return reader, reader.read()
