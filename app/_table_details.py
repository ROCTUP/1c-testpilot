"""Observation-local columns and extended form-table reading.

Rows remain displayed text maps. Extra properties never act as native row
criteria and the positional reader never expands a tree or changes its mode.
"""
from collections import Counter, defaultdict
from functools import wraps
from typing import Annotated, Literal
from pydantic import Field
import time
import tc1c
import _row_search as Text
import _row_boundary as Boundary

Details = Annotated[list[Literal['columns', 'hierarchy', 'row_data']], Field(max_length=3)] | None
KINDS = ('columns', 'hierarchy', 'row_data')
NON_TEXT = frozenset(('PictureField', 'HTMLDocumentField', 'SpreadsheetDocumentField',
                      'TextDocumentField', 'FormattedDocumentField'))
ACTIONS = frozenset(('read_rows','find_rows','search','search_advanced','clear_list_search','get_list_search_state'))


def observed_call(S,fn):
    """Internal discovery must not evict the caller's table reference."""
    @wraps(fn)
    def call(*args,**kwargs):
        c=S._state.get('client')
        if c is None or S._refs.observed(c) is not None:
            return fn(*args,**kwargs)
        with S._refs.observation(c):
            return fn(*args,**kwargs)
    return call


def options(value):
    if value is None:
        return set()
    if (not isinstance(value, list) or any(type(v) is not str or v not in KINDS for v in value)
            or len(value) != len(set(value))):
        raise Text.OutputError('invalid_details', 'details must be a list of distinct columns, hierarchy, row_data.')
    return set(value)


def unavailable(code, error):
    return dict(complete=False, code=code, error=error)


def fingerprint(nodes):
    return tuple(sorted((o['key'], o.get('handle'), o.get('class'), o.get('type'),
                         o.get('name'), o.get('title')) for o in nodes))


def flag(S, c, obj, guid):
    if not S._guid_available(c, guid):
        return None
    try:
        return S._cell_flag(c, guid, obj['key'], obj['handle'])
    except tc1c.OperationError as exc:
        if exc.status not in (8, 10, 11, 12, 13, 17):
            raise
        return None


def discover(S, c, key, *, nodes=None):
    """Keep the older native read path if cataloguing is not available.

    Transport failures are not a missing optional catalogue.
    """
    try:
        if nodes is None and (not callable(getattr(c,'send_cmd',None))
                              or not callable(getattr(S, '_search_objects', None))
                              or not S._guid_available(c, S.G.GET_CHILD_OBJECTS)):
            return None
        return Catalog(S, c, key, nodes=nodes)
    except (ValueError, RuntimeError, tc1c.OperationError) as exc:
        if unsafe(c) or isinstance(exc, TimeoutError):
            raise
        if isinstance(exc, tc1c.OperationError) and exc.status not in (8, 10, 11, 12, 13, 17):
            raise
        return None


def unsafe(c):
    d = vars(c)
    return bool(d.get('_pending') or d.get('_pending_uncertain') or d.get('_interrupted')
                or d.get('_service_pending') or ('s' in d and d['s'] is None))


def transport_stamp(c):
    return vars(c).get('_transport_epoch'),id(vars(c).get('s'))


def cursor_witness(S,c,table,catalog):
    """Read the entry current row independently of the mass selection."""
    import _selection_proof as P
    if S._guid_available(c,S.G.GET_CURRENT_ROW):
        try:
            response=c.send_cmd(S.G.GET_CURRENT_ROW,**table,kind='read',middle=S.RC)
            if response.get('ok'):
                return dict(native=tc1c.decode_complete_rows(response['raw'],current=True,
                                                             expected_receiver=table['key']))
        except (ValueError,tc1c.OperationError) as exc:
            if unsafe(c) or isinstance(exc,tc1c.OperationError) and exc.status not in (8,10,11,12,13,17):
                raise
        return {}
    values={}
    named={}
    for col in catalog.columns:
        if (not catalog.textual(col) or not col.get('name') or catalog.names[col['name']]!=1
                or catalog.visible(col) is False):
            continue
        try:
            value=P.current_cell(S,c,table,col['name'],raw_value=True,exact_receiver=True)
        except tc1c.OperationError as exc:
            if exc.status not in (8,10,11,12,13,17):
                raise
            continue
        except P.B.Failure:
            if unsafe(c):
                raise
            continue
        if isinstance(value,str):
            values[col['name']]=value
            title=col.get('title')
            if title and sum(x.get('title')==title for x in catalog.columns)==1:
                named[title]=value
            if len(named)>=2 or len(values)>=8:
                break
    return dict(values=values,named=named) if values else {}


def entry_unchanged(before,after,base,complete):
    """Return (known change, independently identifiable entry occurrence)."""
    if not before or not after:
        return False,False
    if before!=after:
        return True,False
    if not complete:
        return False,False
    if 'native' in before:
        return False,bool(before['native'] and base.count(before['native'][0])==1)
    named=before.get('named',{})
    return False,bool(named and sum(all(row.get(k)==v for k,v in named.items()) for row in base)==1)


class Catalog:
    def __init__(self, S, c, key, *, nodes=None):
        self.S, self.c, self.key = S, c, key
        self.nodes = list(S._search_objects(c, key, strict=True) if nodes is None else nodes)
        self.stamp = self.column_stamp(self.nodes)
        by_key = {o['key']: o for o in self.nodes}
        self.groups = {}
        self.columns = []
        self.paths = {}
        self.visibility = {}
        self.group_info = {}
        self.keys = {}
        self.shared = {}
        self.raw_keys = set()
        for o in self.nodes:
            if (o.get('class') not in ('EditField', 'Group') or S._table_owner(o['key']) != key
                    or not o.get('handle')):
                continue
            if o.get('type') == 'ColumnGroup':
                self.groups[o['key']] = o
            elif o['class'] == 'EditField':
                self.columns.append(o)
        self.names = Counter(o.get('name') for o in self.columns)
        for o in self.columns:
            path = []
            parent = S._collection_parent(o['key'])
            while parent and parent != key:
                if parent in self.groups:
                    path.append(parent)
                if parent not in by_key:
                    raise Text.OutputError('columns_unavailable', 'A column group is missing from the table catalogue.')
                parent = S._collection_parent(parent)
            self.paths[o['key']] = tuple(reversed(path))
        self.collisions = {}
        self.duplicate_candidates = {}
        self.visibility_witness = {}
        self.allocate()

    def column_stamp(self,nodes):
        # Transient context-menu contents and list-search history are not
        # the column schema. Owner and actual column/group handles are.
        return fingerprint(o for o in nodes if (o.get('class')=='EditField'
                           or o.get('type')=='ColumnGroup') and self.S._table_owner(o['key'])==self.key)

    def visible(self, o):
        if o['key'] not in self.visibility:
            values = [flag(self.S, self.c, obj, self.S.G.CURRENT_VISIBLE)
                      for obj in [o, *(self.groups[k] for k in self.paths[o['key']])]]
            self.visibility[o['key']] = False if False in values else True if all(x is True for x in values) else None
        return self.visibility[o['key']]

    def textual(self, o):
        return o.get('type') not in NON_TEXT

    def label(self, key):
        o = self.groups[key]
        return o.get('title') or o.get('name') or ''

    def full(self, o):
        return ' / '.join([*(self.label(k) for k in self.paths[o['key']]),
                           o.get('title') or o.get('name') or ''])

    def inspect_collisions(self):
        titles = defaultdict(list)
        for o in self.columns:
            if self.textual(o) and o.get('title'):
                titles[o['title']].append(o)
        self.duplicate_candidates={title:leaves for title,leaves in titles.items() if len(leaves)>1}
        # A uniquely titled sibling can share the same physical InCell
        # group as a repeated title. Its visibility is just as important as
        # visibility of the two original duplicate leaves.
        related_groups={g for leaves in self.duplicate_candidates.values()
                        for obj in leaves for g in self.paths[obj['key']]}
        affected={o['key']:o for leaves in self.duplicate_candidates.values() for o in leaves}
        affected.update((o['key'],o) for o in self.columns if self.textual(o)
                        and related_groups.intersection(self.paths[o['key']]))
        self.visibility_witness=affected
        for o in affected.values():
            self.visible(o)
        self.collisions = {title: [o for o in leaves if self.visible(o) is not False]
                           for title, leaves in self.duplicate_candidates.items()}
        self.collisions = {t: leaves for t, leaves in self.collisions.items() if len(leaves) > 1}
        self.allocate()

    def allocate(self, raw_keys=()):
        self.raw_keys.update(raw_keys)
        reserved = self.raw_keys | {o['title'] for o in self.columns if o.get('title')}
        busy = set(reserved)
        self.keys = {}
        self.shared = {}
        collision_keys = {o['key'] for leaves in self.collisions.values() for o in leaves}
        def unique(label, name):
            base = label if label and label not in busy else f'{label or "Column"} [{name}]'
            candidate = base
            n = 2
            while candidate in busy:
                candidate = f'{base} ({n})'
                n += 1
            busy.add(candidate)
            return candidate
        for o in sorted(self.columns, key=lambda o: o['key']):
            title = o.get('title')
            self.keys[o['key']] = (title if title and o['key'] not in collision_keys else
                                   unique(self.full(o), o.get('name') or o['key']))
        # An InCell ancestor describes one physical displayed cell. Only
        # groups involved in collision recovery change the text projection.
        affected = {next((g for g in self.paths[o['key']]
                          if self.group_info.get(g, {}).get('grouping') == 'in_cell'), None)
                    for leaves in self.collisions.values() for o in leaves}
        for group in sorted(g for g in affected if g):
            members = [o for o in self.columns if group in self.paths[o['key']]
                       and self.textual(o) and self.visible(o) is not False]
            if not members:
                continue
            group_key = unique(' / '.join(self.label(g) for g in
                               (*self.paths[members[0]['key']][:self.paths[members[0]['key']].index(group)], group)),
                               self.groups[group].get('name'))
            for member in members:
                self.shared[member['key']] = group
                self.keys[member['key']] = group_key

    def validate(self, columns):
        if columns is None:
            return
        for title in columns:
            if title in self.collisions or any(o.get('title') == title and o['key'] in self.shared
                                               for o in self.columns):
                leaves = self.collisions.get(title, [o for o in self.columns if o.get('title') == title])
                candidates = [dict(name=o.get('name'), column_key=self.keys[o['key']])
                              for o in leaves]
                raise Text.OutputError('ambiguous_column', 'Several table columns have this title.',
                                       column=title, candidates=candidates)

    def required(self, columns):
        """Only repair columns that are needed in the returned projection."""
        by_key = {o['key']:o for leaves in self.collisions.values() for o in leaves}
        by_key.update((o['key'],o) for o in self.columns if o['key'] in self.shared)
        if columns is None:
            return list(by_key.values())
        wanted = set(columns)
        return [o for k,o in by_key.items() if self.keys[k] in wanted]

    def may_require(self, columns):
        if not self.collisions:
            return False
        if columns is None or self.required(columns):
            return True
        # A literal inherited title or an as-yet-unresolved shared group key
        # can change the allocation once the native data keys arrive.
        unique = {o.get('title') for o in self.columns if self.textual(o)
                  and o.get('title') not in self.collisions and o['key'] not in self.shared}
        return any(column not in unique for column in columns)

    def candidate_titles(self):
        return list(dict.fromkeys([*(self.keys[o['key']] for o in self.columns
                    if self.textual(o) and (o.get('title') or o['key'] in self.shared)), *self.raw_keys]))

    def verify_visibility(self):
        for key,obj in self.visibility_witness.items():
            before=self.visibility.pop(key,None)
            if self.visible(obj)!=before:
                raise Text.OutputError('column_state_changed','A potentially shared display column changed visibility during reading.',
                                       column=obj.get('title') or obj.get('name'))

    def verify(self,*,visibility=False):
        nodes = self.S._search_objects(self.c, self.key, strict=True)
        if self.column_stamp(nodes) != self.stamp:
            raise Text.OutputError('column_state_changed', 'The table columns changed during reading.')
        if visibility:
            self.verify_visibility()
        return nodes

    def recover(self, c, table, raw, required):
        import _selection_proof as P
        S = self.S
        read = {}
        self.group_witness_needed = False
        def cell(o):
            k = o['key']
            if k not in read:
                if self.names[o.get('name')] != 1 or not o.get('name'):
                    raise Text.OutputError('ambiguous_column', 'A column element name is not unique.')
                try:
                    value = P.current_cell(S, c, table, o['name'], raw_value=True, exact_receiver=True)
                except (P.B.Failure, tc1c.OperationError, ValueError) as exc:
                    if getattr(c, '_pending', 0):
                        raise
                    raise Text.OutputError('column_read_unavailable',
                                           'A required displayed cell could not be read.', column=self.keys[k]) from exc
                if not isinstance(value, str):
                    raise Text.OutputError('column_read_unavailable',
                                           'A required displayed cell has no text.', column=self.keys[k])
                title=o.get('title')
                if (title in raw and title not in self.collisions and k not in self.shared
                        and sum(x.get('title')==title for x in self.columns)==1
                        and P.plain(value)!=P.plain(raw[title])):
                    raise Text.OutputError('row_state_changed','An independent display column disagrees with the native row.')
                read[k] = value
            return read[k]
        out = dict(raw)
        # Never retain a short title that cannot identify its source.
        for title, leaves in self.collisions.items():
            out.pop(title, None)
        finished_groups = set()
        for o in required:
            k = o['key']
            value = cell(o)
            if k in self.shared:
                self.group_witness_needed = True
                group = self.shared[k]
                if group in finished_groups:
                    continue
                members = [x for x in self.columns if self.shared.get(x['key']) == group]
                if any(cell(x) != value for x in members):
                    raise Text.OutputError('column_read_unavailable', 'The shared cell text is inconsistent.')
                for member in members:
                    out.pop(member.get('title'), None)
                out[self.keys[k]] = value
                finished_groups.add(group)
                continue
            # A different branch is not sufficient: another member of ANY
            # unknown ancestor may address this same physical cell.
            groups = set(self.paths[k])
            for other in self.columns:
                common = groups.intersection(self.paths[other['key']])
                if (other['key'] == k or not self.textual(other)
                        or not common
                        or self.visible(other) is False):
                    continue
                if cell(other) == value:
                    if any(self.group_info.get(g,{}).get('grouping') not in ('horizontal','vertical') for g in common):
                        raise Text.OutputError('column_read_unavailable',
                                               'Independent values inside this column group could not be established.',
                                               column=self.keys[k])
                    self.group_witness_needed = True
            out[self.keys[k]] = value
        return out

    def presentation(self, rows, *, all_details=False, requested=None):
        details = []
        for o in self.columns:
            k = o['key']
            if not all_details and not any(o in leaves for leaves in self.collisions.values()) and k not in self.shared:
                continue
            column_key = self.keys[k]
            shared_group = self.shared.get(k)
            if all_details and shared_group is None:
                # A known InCell group without colliding titles can keep its
                # original single native display key. Do not invent separate
                # values for the other members just because they have names.
                for group in self.paths[k]:
                    if self.group_info.get(group,{}).get('grouping') != 'in_cell':
                        continue
                    members = [x for x in self.columns if group in self.paths[x['key']]
                               and self.textual(x) and self.visible(x) is not False]
                    keys = {x.get('title') for x in members}.intersection(self.raw_keys)
                    if len(members)>1 and len(keys)==1 and o in members:
                        column_key = next(iter(keys))
                        shared_group = group
                    break
            returned = bool(rows) and all(column_key in row for row in rows)
            visible = self.visible(o) if all_details else self.visibility.get(k)
            status = ('non_text' if not self.textual(o) else 'hidden' if visible is False else
                      'shared_cell' if shared_group else 'returned' if returned else
                      'not_returned' if rows else 'unobserved')
            if status in ('non_text','hidden'):
                column_key = None
            details.append(dict(key=k, handle=o['handle'], name=o.get('name'), title=o.get('title'),
                                full_title=self.full(o), type=o.get('type'), column_key=column_key,
                                group_path=' / '.join(self.label(g) for g in self.paths[k]),
                                shared_group=self.groups[shared_group].get('name') if shared_group else None,
                                visible=visible, text_status=status))
        groups = []
        for key,o in self.groups.items():
            info = self.group_info.get(key, {})
            parent = self.S._collection_parent(key)
            groups.append(dict(key=key, handle=o['handle'], name=o.get('name'), title=o.get('title'),
                               parent_group=self.groups[parent].get('name') if parent in self.groups else None,
                               grouping=info.get('grouping'), show_title=info.get('show_title'),
                               show_in_header=info.get('show_in_header')))
        return dict(column_details=details, **({'column_groups':groups} if all_details else {}))


class PositionReader:
    """A singleton cursor plus physical movement marks, not row-text identities.

    The base Reader owns the cleanup/deadline. This reader adds an ordered
    route only when a returned cell or optional property needs an actual row.
    """
    def __init__(self, reader, catalog, base, state, *, native_mode=None, view_mode=None):
        from _selection_proof import multiset
        self.reader, self.catalog, self.base, self.state = reader, catalog, base, state
        self.S, self.c, self.table = reader.R, reader.c, reader.table
        self.native_mode, self.view_mode = native_mode, view_mode
        self.epoch = transport_stamp(self.c)
        self.mode = reader.selected_mode
        self.readonly = Boundary.readonly(self.S, self.c, self.table)
        self.multiset = multiset
        self.base_counter = multiset(base)
        self.row = None
        self.pos = None
        self.original = None
        self.route = []
        self.steps = 0
        self.touched = False
        self.local_range = False
        self.local_prefix = None
        self.initial_row = None

    def fail(self, code, message):
        self.reader.fail(code, message)

    def guard(self, *, structure=True):
        from _field_batches import owner, ensure_area_pending, ensure_pending
        from _selection_proof import ensure_selection_pending
        S,c = self.S,self.c
        if unsafe(c) or transport_stamp(c) != self.epoch:
            self.fail('row_state_unavailable','The table transport or pending operation changed.')
        self.reader.guard()
        if structure:
            nodes = self.catalog.verify()
            current_mode=Boundary.view_mode(S,c,self.table,nodes)
            if current_mode!=self.native_mode or Boundary.folder_risk(S,self.table,current_mode,nodes):
                self.fail('table_view_changed','The table view mode changed during reading.')
        page = S._table_page_error(c,self.table['key'],strict=True)
        if page:
            S._cell_step(page,'The table page is no longer active.')
        if S._cell_flag(c,S.G.CURRENT_VISIBLE,**self.table) is not True:
            self.fail('target_hidden','The table is not visible.')
        form = owner(S,self.table['key'])
        if not form or S._collection_parent(form) != self.reader.window:
            self.fail('inactive_form','The owning form is not active.')
        ensure_area_pending(S,c,form)
        ensure_pending(S,c,None)
        ensure_selection_pending(S,c,dict(key=form))
        if self.readonly and not Boundary.readonly(S,c,self.table):
            self.fail('table_state_changed','The table is no longer confirmed read-only.')

    def rows(self):
        from _selection_proof import collection
        self.reader.check_time()
        return collection(self.S,self.c,self.table,exact_receiver=True)

    def isolate(self, expected=None):
        if not self.reader.current_proven:
            self.fail('current_row_unavailable','The current row has not been established.')
        self.reader.call('goto_row')
        got = self.rows()
        if len(got) != 1 or (expected is not None and got != [expected]):
            self.fail('row_state_changed','The selected current row changed during reading.')
        self.row = got[0]
        return self.row

    def witness(self, required):
        from _selection_proof import current_cell
        # Addressed text is independent of the lossy title map. Preserve the
        # same values across the initial isolation, including duplicate titles.
        values = {}
        for o in required:
            v = current_cell(self.S,self.c,self.table,o['name'],raw_value=True,exact_receiver=True)
            values[o['key']] = v
        return values

    def start(self, required):
        self.guard()
        if not self.readonly:
            self.reader.modified_witness = Boundary.modified(self.S,self.c,self.table)
            if self.reader.modified_witness is None:
                self.fail('form_state_unavailable','The form modification state could not be established.')
        if self.mode not in ('single','multiple'):
            self.fail('selection_state_unavailable','The table selection mode is unavailable.')
        if self.native_mode=='hierarchical_list':
            self.fail('selection_state_unavailable','The hierarchical-list folder has no safe positional route.')
        # Reader may already have moved to, or restored, a proved current row.
        self.touched = True
        self.reader.result['cursor_restored'] = False
        self.reader.establish_current(self.state,self.base)
        before = self.witness(required)
        initial = self.isolate()
        if self.witness(required) != before:
            self.fail('row_state_changed','Addressed values changed while isolating the original row.')
        self.initial_row = initial
        if self.mode=='multiple' and self.native_mode!='tree':
            # In HierarchicalList even Previous at the first child can leave
            # the current folder. For non-tree/unknown views use marked local
            # endpoints and a bounded route, never a past-the-edge probe.
            self.start_local(initial)
            return
        reverse = self.to_first()
        self.original = len(reverse)-1
        self.route = list(reversed(reverse))
        self.pos = 0
        if self.route[-1] != initial:
            self.fail('row_state_changed','The original row no longer agrees with its route.')

    def marked_endpoint(self, direction, expected=None):
        self.guard()
        self.reader.unsafe_navigation = True
        self.pos = None
        old = self.row
        self.reader.call('goto_'+direction+'_row',toggle_selection=True)
        marked = self.rows()
        if (not marked or self.multiset([old])-self.multiset(marked)
                or self.multiset(marked)-self.multiset(self.base)
                or expected is not None and self.multiset(marked)!=self.multiset(expected)):
            self.fail('row_coverage_unverified','The marked local range disagrees with the observed rows.')
        self.isolate()
        if self.multiset([self.row])-self.multiset(marked):
            self.fail('row_coverage_unverified','The local endpoint is not in its marked range.')
        self.guard(structure=False)
        self.reader.unsafe_navigation = False
        return marked

    def start_local(self, initial):
        if not self.reader.complete:
            self.fail('row_coverage_unverified','A complete local selection is needed to establish its endpoints.')
        self.local_range = True
        self.local_prefix = self.marked_endpoint('first')
        rank = len(self.local_prefix)-1
        first = self.row
        whole = self.marked_endpoint('last',self.base)
        n = len(whole)
        if rank>=n:
            self.fail('row_coverage_unverified','The original row is not in the local range.')
        if self.readonly:
            self.marked_endpoint('first',whole)
            if self.row!=first:
                self.fail('row_state_changed','The first local row changed.')
            self.route=[first]
            self.pos=0
            # In this mode the full local endpoint range, not a Previous
            # boundary probe, establishes the allowed forward step count.
            self.original=rank
        else:
            self.pos=n-1
            reverse=[self.row]
            for _ in range(n-1):
                self.step('previous')
                reverse.append(self.row)
            found=list(reversed(reverse))
            if (found[0]!=first or self.multiset(found)!=self.multiset(whole)
                    or found[rank]!=initial
                    or self.multiset(found[:rank+1])!=self.multiset(self.local_prefix)):
                self.fail('row_coverage_unverified','The local reverse route does not identify the original row.')
            self.route=found
            self.pos=0
            self.original=rank

    def step(self, direction, *, expected=None, boundary=False):
        """Return False only at a verified boundary; never infer one from duplicate text."""
        self.reader.check_time()
        self.steps += 1
        if self.steps > 4*10000:
            self.fail('row_scan_limit','The bounded positional scan cannot continue.')
        self.guard()
        if self.row is None or self.rows() != [self.row]:
            self.fail('selection_state_unavailable','The current row selection changed.')
        old, pos = self.row, self.pos
        if direction == 'next' and not self.readonly and expected is None:
            self.fail('row_coverage_unverified','The next editable row has not been proved.')
        self.pos = None
        self.reader.unsafe_navigation = True
        if self.mode == 'single':
            self.reader.clear_current()
            self.reader.call('goto_'+direction+'_row')
            selected = self.rows()
            if len(selected) > 1:
                self.fail('selection_state_unavailable','Single selection changed its behavior.')
            moved = bool(selected)
            if not moved:
                self.isolate(old)
        else:
            self.reader.call('goto_'+direction+'_row',toggle_selection=True)
            selected = self.rows()
            delta = self.multiset(selected)-self.multiset([old])
            if len(selected) == 2 and sum(delta.values()) == 1 and not (self.multiset([old])-self.multiset(selected)):
                moved = True
                added = dict(next(iter(delta)))
                self.isolate(added)
            elif selected == [old]:
                moved = False
                self.row = old
            else:
                self.fail('selection_state_unavailable','The row movement did not preserve the single selection witness.')
        if self.mode == 'single' and moved:
            self.row = selected[0]
        if not moved:
            self.pos = pos
            if not boundary:
                self.fail('row_state_changed','A previously observed adjacent row is no longer available.')
        elif expected is not None and self.row != expected:
            self.fail('row_state_changed','The previously observed adjacent row changed.')
        elif pos is not None:
            self.pos = pos + (1 if direction == 'next' else -1)
        self.guard(structure=False)
        self.reader.unsafe_navigation = False
        return moved

    def to_first(self):
        """Find global previous exhaustion, not GotoFirstRow's first sibling."""
        reverse = [self.row]
        while self.step('previous',boundary=True):
            reverse.append(self.row)
            if len(reverse)>10000:
                self.fail('row_scan_limit','The beginning of the table is beyond the scan limit.')
        if self.native_mode == 'tree':
            self.guard()
            self.reader.unsafe_navigation = True
            if not Boundary.root(self.S,self.table,mode='tree') or self.rows() != [self.row]:
                self.fail('row_coverage_unverified','The first root row could not be established.')
            self.reader.unsafe_navigation = False
        return reverse

    def prove_range(self, count):
        if self.local_range:
            if self.readonly:
                end=max(count,self.original+1)
                for _ in range(1,end):
                    self.step('next')
                    self.route.append(self.row)
                if (self.route[self.original]!=self.initial_row
                        or self.multiset(self.route[:self.original+1])!=self.multiset(self.local_prefix)
                        or self.multiset(self.route)-self.multiset(self.base)):
                    self.fail('row_coverage_unverified','The local prefix does not identify the original row.')
                self.position(0)
            return
        # A writable table needs a complete safe reverse range. It is never
        # probed by Next beyond the last existing row.
        if not self.readonly:
            self.guard()
            self.pos = None
            self.reader.unsafe_navigation = True
            self.reader.call('goto_last_row')
            selected = self.rows()
            if len(selected) != 1 or not Boundary.leaf(self.S,self.table):
                self.fail('row_coverage_unverified','The last selectable editable row could not be established.')
            self.row = selected[0]
            self.reader.unsafe_navigation = False
            reverse = self.to_first()
            found = list(reversed(reverse))
            base = self.reader.reverse_range if self.reader.reverse_range is not None else self.base
            if (found[:len(self.route)] != self.route or self.multiset(found) != self.multiset(base)
                    or not (self.reader.complete or self.reader.reverse_range is not None)):
                self.fail('row_coverage_unverified','The safe reverse route disagrees with the base row collection.')
            self.route = found
            self.pos = 0
        else:
            # The requested prefix and the original cursor route are enough
            # when the bulk reader has returned more rows than requested.
            # A full requested range also proves the last displayed row.
            end = min(count,len(self.base))
            for i in range(1,max(end,len(self.route))):
                if i < len(self.route):
                    self.step('next',expected=self.route[i])
                else:
                    if not self.step('next',boundary=True):
                        self.fail('row_coverage_unverified','The visible range is shorter than the base collection.')
                    self.route.append(self.row)
            if self.reader.complete and len(self.route)==len(self.base):
                if self.step('next',boundary=True):
                    self.fail('row_coverage_unverified','There are more visible rows than the base collection.')
            if self.reader.complete and (self.multiset(self.route)-self.multiset(self.base)
                   or (len(self.route)==len(self.base) and self.multiset(self.route)!=self.multiset(self.base))):
                self.fail('row_coverage_unverified','The selectable range disagrees with the base rows.')
            if not self.reader.complete and self.route[:min(len(self.route),len(self.base))] != self.base[:len(self.route)]:
                self.fail('row_state_changed','The sequential prefix changed.')
            self.position(0)

    def position(self,index):
        if self.pos is None or not 0 <= index < len(self.route):
            self.fail('cursor_restore_failed','The route to this row is not established.')
        while self.pos != index:
            step = 1 if index > self.pos else -1
            self.step('next' if step==1 else 'previous',expected=self.route[self.pos+step])

    def native_parent(self,index):
        if self.native_mode != 'tree':
            self.fail('hierarchy_not_tree_view','The native tree view has not been established.')
        self.guard()
        self.reader.unsafe_navigation = True
        self.pos = None
        response = self.S.tc_go_one_level_up(**self.table)
        if not response.get('ok') and response.get('status_code') != 12:
            self.S._cell_step(response,'The parent row could not be established.')
        # A successful transition or a correlated no-parent refusal leaves a
        # proved current row in a tree. Re-establish its absolute visible rank.
        self.isolate(self.route[index] if not response.get('ok') else None)
        reverse = self.to_first()
        j = len(reverse)-1
        if list(reversed(reverse)) != self.route[:j+1] or (
                j>=index if response.get('ok') else j!=index):
            self.fail('hierarchy_unverified','The parent route is not part of the observed prefix.')
        self.pos = 0
        self.reader.unsafe_navigation = False
        self.position(index)
        return j if response.get('ok') else None

    def verify_rank(self,index):
        """A callback may move the cursor between text-identical occurrences."""
        self.guard()
        if self.rows()!=[self.route[index]]:
            self.fail('row_state_changed','The selected row changed during detail reading.')
        if self.local_range:
            prefix=self.marked_endpoint('first')
            actual=len(prefix)-1
            valid=(actual<len(self.route) and self.row==self.route[0]
                   and self.multiset(prefix)==self.multiset(self.route[:actual+1]))
        else:
            self.pos=None
            reverse=self.to_first()
            actual=len(reverse)-1
            valid=list(reversed(reverse))==self.route[:actual+1]
        if not valid:
            self.reader.unsafe_navigation=True
            self.fail('row_state_changed','The current row rank can no longer be related to the known range.')
        self.pos=0
        if actual!=index:
            self.fail('row_state_changed','A different physical row became current during detail reading.')
        self.position(index)

    def current_agrees(self,raw):
        """Independent current witness, rather than assuming selection is focus."""
        from _selection_proof import current_cell, plain
        if self.S._guid_available(self.c,self.S.G.GET_CURRENT_ROW):
            response=self.S.tc_get_current_row(**self.table)
            if not response.get('ok') or response.get('row')!=[raw]:
                self.fail('row_state_changed','The actual current row no longer agrees with selection.')
            return True
        witnessed={}
        for col in self.catalog.columns:
            title=col.get('title')
            if (not self.catalog.textual(col) or title not in raw
                    or title in self.catalog.collisions
                    or self.catalog.names[col.get('name')]!=1
                    or sum(o.get('title')==title for o in self.catalog.columns)!=1):
                continue
            try:
                value=current_cell(self.S,self.c,self.table,col['name'],raw_value=True,exact_receiver=True)
            except tc1c.OperationError as exc:
                if exc.status not in (8,10,11,12,13,17):
                    raise
                continue
            if value is not None:
                if plain(value)!=plain(raw[title]):
                    self.fail('row_state_changed','An independently read current cell changed during observation.')
                witnessed[title]=raw[title]
                # A distinguishing subset is enough; no need to query every
                # displayed column of a large ordinary list.
                if sum(all(r.get(k)==v for k,v in witnessed.items()) for r in self.base)==1:
                    return True
        return False

    def restore(self):
        if self.original is None or self.pos is None or unsafe(self.c) or self.reader.unsafe_navigation:
            self.fail('cursor_restore_failed','The original physical row cannot safely be restored.')
        self.reader.deadline = self.reader.restore_deadline
        self.position(self.original)
        self.guard()
        if self.rows() != [self.route[self.original]]:
            self.fail('cursor_restore_failed','The original row changed during restoration.')
        self.reader.result['cursor_restored'] = (None if self.reader.entry_verified is False
                                                 else not self.reader.result.get('cursor_repositioned',False))
        if self.reader.entry_verified is False and not self.reader.result.get('cursor_repositioned'):
            self.reader.result['cursor_repositioned']=None


def extended(reader, catalog, base, state, required, requested, max_rows, probe, view_mode, native_mode):
    """One route for collision repair, hierarchy and the optional helper batch."""
    from _table_row_data import Unavailable
    walker = PositionReader(reader,catalog,base,state,native_mode=native_mode,view_mode=view_mode)
    count = min(len(base),max_rows)
    ordered = []
    hierarchy = []
    tree_ids = {}
    failure = None
    hierarchy_error = None
    wants_tree = 'hierarchy' in requested and view_mode == 'tree'
    wants_data = 'row_data' in requested and probe is not None
    try:
        walker.start(required)
        walker.prove_range(count)
        for index in range(count):
            walker.position(index)
            walker.guard()
            raw = walker.row
            if walker.rows() != [raw]:
                walker.fail('row_state_changed','The current row changed before reading details.')
            catalog.verify_visibility()
            row = catalog.recover(reader.c,reader.table,raw,required) if required else dict(raw)
            tree = None
            verify_groups = bool(required and catalog.group_witness_needed)
            if probe is not None and (wants_tree or wants_data or verify_groups):
                try:
                    tree = probe.read(index,row_data=wants_data,hierarchy=wants_tree,
                                      groups=verify_groups,deadline=reader.deadline)
                except Unavailable as exc:
                    if unsafe(reader.c):
                        raise
                    probe.failure = exc
                    if verify_groups:
                        raise Text.OutputError('column_read_unavailable','The current column grouping could not be confirmed.') from exc
            elif verify_groups:
                raise Text.OutputError('column_read_unavailable','The current column grouping could not be confirmed.')
            if wants_tree:
                try:
                    can = walker.S.tc_can_be_expanded(**walker.table)
                    exp = walker.S.tc_is_expanded(**walker.table)
                    can_expand = can.get('can_expand') if can.get('ok') else None
                    expanded = exp.get('expanded') if exp.get('ok') else None
                    children = None
                    if tree is not None:
                        parent_id = tree['parent_id']
                        if tree['id'] in tree_ids or (parent_id is not None and parent_id not in tree_ids):
                            walker.fail('hierarchy_unverified','The helper tree parent is not part of the visible prefix.')
                        parent = tree_ids[parent_id] if parent_id is not None else None
                        tree_ids[tree['id']] = index
                        children = tree['child_count']
                        if expanded is not None and expanded != tree['expanded']:
                            walker.fail('hierarchy_unverified','The tree expansion state changed during reading.')
                        expanded = tree['expanded']
                    elif native_mode == 'tree':
                        parent = walker.native_parent(index)
                    else:
                        raise Unavailable('hierarchy_unavailable','The helper could not establish this tree node.')
                    if parent is not None and parent>=len(hierarchy):
                        raise Unavailable('hierarchy_unavailable','An earlier parent level is unavailable.')
                    level = hierarchy[parent]['level']+1 if parent is not None else 0
                    hierarchy.append(dict(index=index,level=level,parent_index=parent,
                                          expanded=expanded,can_expand=can_expand,child_count=children,
                                          has_children=children>0 if children is not None else None))
                    if type(expanded) is not bool:
                        hierarchy_error = unavailable('hierarchy_incomplete','Some expansion states are unavailable.')
                except Unavailable as exc:
                    hierarchy_error = unavailable(exc.code,str(exc))
                    wants_tree = False
            walker.guard()
            catalog.verify_visibility()
            if walker.rows() != [raw]:
                walker.fail('row_state_changed','The singleton row changed during detail reading.')
            # On a complete distinct raw map, strict singleton and live
            # checks identify the observed row. Equal maps (or an incomplete
            # base range) require a physical position proof. Do not join
            # helper values to a guessed occurrence.
            current_agrees=walker.current_agrees(raw)
            if (not current_agrees or not reader.complete or walker.base_counter[tuple(sorted(raw.items()))]>1):
                walker.verify_rank(index)
            ordered.append(row)
    except Exception as exc:
        failure = exc
    finally:
        try:
            if walker.original is not None:
                walker.restore()
            elif failure is not None and walker.touched:
                reader.unsafe_navigation = True
        except Exception as exc:
            reader.unsafe_navigation = True
            reader.result.update(cursor_restored=False,cursor_restore_error=str(exc))
            if failure is None:
                failure = exc
    if failure is not None:
        code = getattr(failure,'details',{}).get('code')
        if (not required and not walker.touched and not unsafe(reader.c)
                and code in ('form_state_unavailable','selection_state_unavailable')):
            for section in requested.intersection(('row_data','hierarchy')):
                reader.result['details_status'][section] = unavailable(code,str(failure))
            return base[:count]
        raise failure
    if 'hierarchy' in requested and view_mode == 'tree':
        for item in hierarchy:
            parent=item['parent_index']
            if parent is not None:
                hierarchy[parent]['has_children']=True
        reader.result['row_hierarchy'] = hierarchy
        reader.result['details_status']['hierarchy'] = hierarchy_error or dict(
            complete=len(hierarchy)==count,observed_rows=len(hierarchy))
    if wants_data:
        fields,status = probe.presentation(count)
        reader.result.update(fields)
        reader.result['details_status']['row_data'] = status
    return ordered
