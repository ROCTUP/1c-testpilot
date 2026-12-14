"""Bounded row evidence for checks; read_rows retains its existing contract."""
from collections import Counter
import time

import guids as G
import tc1c
import _field_batches as B
import _selection_proof as P
import _check_matching as M
import _row_boundary as Boundary
from _checks import fail, Failure


SCAN_LIMIT = 10000
SCAN_SECONDS = 180


class Reader:
    def __init__(self, obs, table, *, allow_edit=False):
        self.obs, self.table = obs, table
        self.S,self.c,self.session=obs.S,obs.c,obs.session
        self.allow_edit=allow_edit
        self.effects=self.session.effects
        self.original=None
        self.position=None
        self.mode=None
        self.path=[]
        self.route={}
        self.moved=False
        self.movement_unknown=False
        self.changed=False
        self.current_proven=False
        self.deadline=None
        self.ready=False
        self.ready_stamp=0.
        self.mutating=False
        self.unsettled=False
        self.full_range=None
        self.established=False
        self.index_witness={}
        self.initial_indices={}
        self.safe_end=False
        self.modified_witness=None
        self.projector=None
        self.columns=self.column_map()

    def column_map(self):
        all_cols=[o for o in self.obs.nodes.values() if o.get('class')=='EditField' and
                  self.S._table_owner(o['key'])==self.table['key']]
        self.all_columns=all_cols
        self.leaf_count=len(all_cols)
        self.column_witness=tuple((o['key'],o.get('handle'),o.get('title'),o.get('type'),o.get('name'))
                                  for o in self.obs.nodes.values() if o.get('class') in ('EditField','Group')
                                  and self.S._table_owner(o['key'])==self.table['key'])
        cols=[o for o in all_cols if self.S._collection_parent(o['key'])==self.table['key']]
        names=Counter(o.get('name') for o in cols)
        titles=Counter(o.get('title') for o in all_cols)
        self.ambiguous={k for k,n in titles.items() if n>1}
        return {o['title']:o for o in cols if o.get('title') and o.get('name') and
                names[o['name']]==titles[o['title']]==1}

    def guard(self, *, changing=False):
        self.ready=False
        self.session.guard()
        self.obs.flags.clear()
        self.obs.pages.clear()
        self.obs.verify_form([self.table])
        witness=self.column_witness
        cols=self.column_map()
        if cols!=self.columns or self.column_witness!=witness:
            fail('column_state_changed','Table columns changed during the check.',transient=not self.changed)
        if not self.obs.effective(self.table,'visible'):
            fail('table_not_available','The table is not on a visible active page.',transient=not self.changed)
        if not self.allow_edit and self.obs.flag(self.table,G.CURRENT_MODE_IS_EDIT) is not False:
            fail('row_edit_pending','Finish or explicitly cancel row editing before checking the rows.')
        if self.modified_witness is not None and self.obs.flag(self.obs.form_obj,G.CURRENT_MODIFIED)!=self.modified_witness:
            fail('form_changed_during_read','The form modification state changed during table observation.')
        if changing:
            if not self.obs.effective(self.table,'enabled'):
                fail('table_not_available','The table is not available for selection.')
            self.obs.clean_form()
            self.ready=True
            self.ready_stamp=time.monotonic()

    def current(self,titles=None,*,count_only=False,indices=(), evidence=False,
                sample=None, use_native=None):
        self.guard()
        self.index_witness={}
        native = self.S._guid_available(self.c,G.GET_CURRENT_ROW) if use_native is None else use_native
        markers=set()
        first={}
        sampled=None
        if native:
            raw=self.obs.native(G.GET_CURRENT_ROW,self.table,middle=self.S.RC)
            try:rows=tc1c.decode_complete_rows(raw,current=True,expected_receiver=self.table['key'],
                                              **({'value_markers':markers} if evidence else {}))
            except ValueError:fail('current_row_unavailable','The current row reply is not recognized.')
            if evidence:
                sampled=sample() if sample else None
                self.guard()
                raw=self.obs.native(G.GET_CURRENT_ROW,self.table,middle=self.S.RC)
                again_markers=set()
                try:again=tc1c.decode_complete_rows(raw,current=True,expected_receiver=self.table['key'],
                                                   value_markers=again_markers)
                except ValueError:fail('current_row_changed','The current row reply changed during reading.')
                if rows!=again or markers!=again_markers:
                    fail('current_row_changed','The current row changed during reading.',transient=True)
        else:
            if not self.columns and not self.leaf_count:
                fail('column_unverified','No unambiguous current-row column is available.')
            if titles is not None and set(titles)-self.columns.keys():
                fail('column_unverified','A requested current-row column has no unambiguous technical name.')
            def read_column(column):
                try:
                    value=P.current_cell(self.S,self.c,self.table,column,raw_value=True,exact_receiver=True)
                except tc1c.OperationError as exc:
                    # Status 12 means a value is unavailable (e.g. a
                    # non-readable dynamic-list column), NOT an empty table.
                    if exc.status not in (8,10,11,12,13,17):raise
                    return exc.status,None
                except B.Failure as exc:
                    if exc.code!='value_unavailable':raise
                    return 'unavailable',None
                return 0,value
            def cell(title):
                return read_column(self.columns[title]['name'])
            def vector(selected):
                result={}
                for title in selected:
                    result[title]=cell(title)
                return result
            chosen=list(self.columns) if titles is None and not count_only else [t for t in self.columns if t in (titles or ())]
            first=vector(chosen)
            # When only existence matters, or all requested cells were null,
            # seek just one independent readable witness, not all extras.
            if not any(s==0 and v is not None for s,v in first.values()):
                for title in self.columns:
                    if title not in first:
                        first[title]=cell(title)
                        if first[title][0]==0 and first[title][1] is not None:break
            # Some real lists render their useful data entirely in grouped
            # columns. A correlated index reply can prove current-row
            # existence without guessing which displayed title it belongs to.
            # It is NEVER used as a named comparison value.
            direct_absence=(bool(first) and len(first)==len(self.columns)==self.leaf_count and
                            all(s in (11,13) for s,_ in first.values()))
            by_index={i:read_column(i) for i in indices}
            if (not direct_absence and not any(s==0 and v is not None for s,v in first.values())
                    and not any(s==0 and v is not None for s,v in by_index.values())):
                for i in range(min(8,self.leaf_count)):
                    if i not in by_index:
                        by_index[i]=read_column(i)
                    if by_index[i][0]==0 and by_index[i][1] is not None:break
            if evidence and sample:
                sampled=sample()
            self.guard()
            second=vector(first)
            if first!=second or by_index!={i:read_column(i) for i in by_index}:
                fail('current_row_changed','The current row values changed during the observation.',transient=True)
            self.index_witness={i:v for i,(status,v) in by_index.items() if status==0 and v is not None}
            cell_evidence=[*first.values(),*by_index.values()]
            # A capped index probe can establish presence, never absence.
            # Absence needs the known direct-column layout on 8.3.
            if direct_absence and all(status in (11,13) for status,_ in cell_evidence):
                rows=[]
            elif any(status==0 and v is not None for status,v in cell_evidence):
                rows=[{k:v for k,(status,v) in first.items() if status==0}]
            else:
                fail('current_row_unavailable','Null cell values do not confirm absence of a current row.',transient=True)
        self.guard()
        if evidence:
            if sample and sample()!=sampled:
                fail('current_row_changed','The current editor changed during row reading.',transient=True)
            return dict(rows=rows, native=native, markers=markers, statuses=first, sample=sampled,
                        columns=list(self.all_columns), direct=dict(self.columns))
        return rows

    def selected(self):
        self.guard()
        raw=self.obs.native(G.GET_SELECTED_ROWS,self.table,middle=self.S.RC)
        try:rows=tc1c.decode_complete_rows(raw,expected_receiver=self.table['key'])
        except ValueError:
            fail('rows_unavailable','The selected-row collection could not be completely decoded.')
        self.guard(changing=self.mutating)
        return rows

    def start_change(self):
        if not self.ready or time.monotonic()-self.ready_stamp>.05:
            self.guard(changing=True)
        else:
            self.session.guard()
        before=self.session.paused
        self.session.mutation()
        if self.session.paused!=before:
            self.guard(changing=True)
        self.ready=False
        self.mutating=True
        self.changed=True
        self.effects.update(selection_changed=True,selection_cleared=None,
                            row_activation_possible=True)
        self.effects.setdefault('cursor_restored',None)
        self.effects.setdefault('cursor_repositioned',False)

    def command(self,guid,*,middle=None,kind='read',movement=False):
        if kind=='commit':
            # The action already verified the receiver and suspended recording.
            # Re-reading form/selection state here would interleave another
            # native request into the accepted action/commit pair.
            self.session.guard()
        else:
            self.start_change()
            if guid in (G.GOTO_FIRST_ROW,G.GOTO_LAST_ROW,G.GOTO_PREVIOUS_ROW,G.GOTO_NEXT_ROW,G.GO_ONE_LEVEL_UP):
                nodes=list(self.obs.nodes.values())
                mode=Boundary.view_mode(self.S,self.c,self.table,nodes)
                if Boundary.folder_risk(self.S,self.table,mode,nodes) or (guid==G.GO_ONE_LEVEL_UP and mode!='tree'):
                    fail('row_coverage_unverified','The current table view has no safe positional route.')
        if movement:
            self.movement_unknown=True
            self.effects.update(cursor_repositioned=None,cursor_restored=None)
        if kind=='action':
            self.unsettled=True
        try:
            result=self.obs.native(guid,self.table,kind=kind,middle=middle)
        except tc1c.OperationError:
            if kind=='action':
                self.unsettled=False  # Correlated explicit refusal, not an accepted action phase.
            raise
        if kind=='commit':
            self.unsettled=False
        return result

    def movement(self, occurred):
        self.movement_unknown=False
        self.moved|=occurred
        self.effects['cursor_repositioned']=self.moved

    def pair(self,guid,middle=b''):
        for kind in ('action','commit'):
            self.command(guid,middle=middle,kind=kind)

    def select_current(self):
        if not self.current_proven:
            fail('current_row_unavailable','No safe current row is available for selection.')
        self.command(G.GOTO_ROW,middle=tc1c.mk_gotorow())
        rows=self.selected()
        if len(rows)!=1:
            fail('selection_state_unavailable','The current row was not uniquely selected.')
        return rows[0]

    def clear(self, rows=None, *, current_selected=False):
        if rows is None:rows=self.selected()
        if rows:
            if self.S._guid_available(self.c,G.DESELECT_ALL_ROWS):
                self.pair(G.DESELECT_ALL_ROWS)
            else:
                if not self.current_proven:
                    fail('selection_cleanup_failed','No safe current row is available for selection cleanup.')
                if not current_selected:
                    self.select_current()
                self.command(G.GOTO_ROW,middle=tc1c.mk_gotorow(toggle_selection=True))
            if self.selected():
                fail('selection_cleanup_failed','Selection cleanup could not be confirmed.')
        self.effects['selection_cleared']=True

    def agrees(self,row, current):
        # A null current-cell value is unknown, not empty.
        return (all(k in row and row[k]==v for k,v in current.items() if v is not None) and
                all(v in row.values() for v in self.index_witness.values()))

    def bootstrap(self):
        self.original=self.current()
        self.initial_indices=dict(self.index_witness)
        self.current_proven=bool(self.original)
        self.position=0 if self.current_proven else None
        original_rows=self.selected()
        if self.current_proven:
            one=self.select_current()
            if not self.agrees(one,self.original[0]):
                fail('current_row_changed','Selection does not identify the original current row.')
            self.original=[one]
            self.clear([one],current_selected=True)
        elif original_rows:
            fail('selection_state_unavailable','Selection exists without a confirmed current row.')
        self.pair(G.SELECT_ALL_ROWS)
        self.pair(G.SELECT_ALL_ROWS)
        bulk=self.selected()
        if self.current_proven:
            after=self.current(indices=self.initial_indices)
            if not after or not self.agrees(self.original[0],after[0]) or any(
                    self.index_witness.get(i)!=v for i,v in self.initial_indices.items()):
                fail('current_row_changed','The current row changed while preparing the selection.')
        return bulk

    def step_multi(self, guid, before):
        self.command(guid,middle=b'\xe2',movement=True)
        rows=self.selected()
        return self.range_delta(before,rows),rows

    def range_delta(self,before,rows):
        old,new=P.multiset(before),P.multiset(rows)
        if new==old:
            self.movement(False)
            return None
        delta=new-old
        if old-new or sum(delta.values())!=1:
            fail('row_coverage_unverified','A range step did not preserve the previous row witnesses.')
        self.movement(True)
        return dict(next(iter(delta)))

    def step_single(self,guid,before):
        self.clear(before,current_selected=True)
        self.command(guid,movement=True)
        rows=self.selected()
        if len(rows)>1:
            fail('row_coverage_unverified','The single-row selection changed its behavior.')
        self.movement(bool(rows))
        return (rows[0] if rows else None),rows

    def step(self,guid,rows):
        return self.step_single(guid,rows) if self.mode=='single' else self.step_multi(guid,rows)

    def limit(self,n,*,reserve=0):
        if n>=SCAN_LIMIT or time.monotonic() >= self.deadline-reserve:
            fail('row_scan_limit','The bounded scan cannot safely continue.')

    def root_boundary(self,rows):
        # Previous-row exhaustion establishes the start of the selectable
        # range. Verify the native root witness as well; a local sibling
        # boundary must not be accepted as the global start.
        self.guard(changing=True)
        mode = Boundary.view_mode(self.S,self.c,self.table,list(self.obs.nodes.values()))
        if mode != 'tree':
            # Previous exhaustion/range proof is relative to the displayed
            # sequence, not the root folder of the underlying dynamic list.
            # GoOneLevelUp on a hierarchical list would leave that folder.
            if P.multiset(self.selected()) != P.multiset(rows):
                fail('row_state_changed','The selected range changed at the boundary.')
            self.movement(False)
            return
        self.movement_unknown=True
        try:
            self.command(G.GO_ONE_LEVEL_UP,middle=tc1c.mk_tree_middle(self.S.RC),kind='action',movement=True)
        except tc1c.OperationError as exc:
            if exc.status==12 and P.multiset(self.selected())==P.multiset(rows):
                self.movement(False)
                return
            raise
        fail('row_coverage_unverified','The previous-row boundary was not the table root.')

    def probe_singleton(self,row):
        """Try a reversible neighbour probe before treating a singleton as a range.

        Ordinary previous after a verified clear produces no selection at a
        single-mode boundary. A singleton there can be either a moved single
        row or a reselected multi boundary. The opposite range step can prove
        multi; with equal rows and no independent displacement witness, stop.
        """
        self.movement_unknown=True
        self.clear([row],current_selected=True)
        self.command(G.GOTO_PREVIOUS_ROW,movement=True)
        previous=self.selected()
        if not previous:
            self.mode='single'
            self.position=0
            self.movement(False)
            return True
        if len(previous)!=1:
            fail('row_coverage_unverified','The singleton mode probe returned inconsistent selection.')
        prior=previous[0]
        if self.safe_end and prior==row:
            # No displacement witness: a forward probe could be an AddRow
            # on an editable singleton. Leave it to a positive mode witness.
            self.movement_unknown=True
            fail('row_coverage_unverified','A safe next row could not be proved from the singleton selection.')
        self.command(G.GOTO_NEXT_ROW,middle=b'\xe2',movement=True)
        forward=self.selected()
        if prior!=row and forward==[row]:
            # A singleton replacement is a valid separately witnessed
            # single-selection candidate, not a broken accumulating range.
            self.mode='single_candidate'
            self.position=0
            self.movement(True)
            return False
        add=self.range_delta(previous,forward)
        if add is not None and prior!=row and add==row:
            self.mode='multi'
            self.position=0
            self.movement(True)
            return False
        elif add is not None and prior==row and add!=row:
            # The first probe was a reselected multi boundary; the next
            # range added a distinct row. Undo that confirmed relative step.
            self.mode='multi'
            self.position=1
            current=self.select_current()
            back,_=self.step_multi(G.GOTO_PREVIOUS_ROW,[current])
            if current==add and back==row:
                self.position=0
                return False
        # In particular, equal neighbours and no range growth cannot prove
        # exact one, even when both selection replies contain the same text.
        # The previous/next pair avoids an unverified absolute endpoint jump.
        self.movement_unknown=True
        self.effects['cursor_repositioned']=None
        fail('row_coverage_unverified',
             'A singleton bulk reply and unchanged/ambiguous range do not independently prove one-row coverage.',
             suggested_action='Use scope=current or a lower bound; the connected helper can confirm selection mode.')

    def acquire_start(self,bulk):
        self.clear(bulk)
        row=self.select_current()
        if row!=self.original[0]:
            fail('current_row_changed','The original row witness changed.')
        rows=[row]
        self.mode='multi' if len(bulk)>1 else 'multi_candidate' if bulk else 'single_candidate'
        if self.mode=='multi_candidate':
            # Optional independent mode evidence. The ordinary multi/zero
            # bulk paths and all passive scopes never depend on a helper.
            try:
                state=self.S._table_reading.helper_state(self.S,self.c,self.table['key'])
            except self.S._CellEditFailure as exc:
                fail(exc.details.get('code','selection_state_unavailable'),
                     'The helper could not independently confirm the table selection mode.')
            # A helper exchange must return to the original window, cursor
            # and selection before any navigation of the observed table.
            if state is not None:
                current=self.current(indices=self.initial_indices)
                if (not state['has_current_row'] or not current or not self.agrees(row,current[0])
                        or any(self.index_witness.get(i)!=v for i,v in self.initial_indices.items())
                        or self.selected()!=[row]):
                    self.movement_unknown=True
                    self.effects['cursor_repositioned']=None
                    fail('current_row_changed','The helper observation did not preserve the original selection.')
                self.mode='multi' if state['selection_mode']=='multiple' else 'single_candidate'
        self.path=[row]
        self.route={0:row}
        if self.mode=='multi_candidate':
            at_start=self.probe_singleton(row)
            rows=[self.select_current()]
            if rows!=[row]:
                self.movement_unknown=True
                fail('cursor_restore_failed','The singleton probe changed the original row witness.')
            if at_start:
                self.root_boundary(rows)
                return row
        while True:
            self.limit(len(self.path),reserve=60)
            if self.mode=='single_candidate':
                add,rows=self.step_single(G.GOTO_PREVIOUS_ROW,rows)
            else:
                add,rows=self.step_multi(G.GOTO_PREVIOUS_ROW,rows)
            if add is None:
                if self.mode=='single_candidate':self.mode='single'
                self.root_boundary(rows)
                self.position=-(len(self.path)-1)
                break
            self.path.append(add)
            if self.mode=='multi':
                self.position-=1
                self.route[self.position]=add
        first=self.select_current()
        if first!=self.path[-1]:
            fail('row_coverage_unverified','The observed start disagrees with the backward range.')
        self.route.update({-i:v for i,v in enumerate(self.path)})
        return first

    def restore(self):
        if not self.changed:return
        if self.unsettled:
            self.effects['unsettled_native_action']=True
            fail('selection_cleanup_failed','A native action/commit pair could not be confirmed; no cleanup was sent.')
        if self.established:
            # The table originally had no current row. Establishing one was
            # permitted; there is no prior physical ordinal to restore.
            current=self.current(count_only=True)
            self.current_proven=bool(current)
            self.clear()
            self.effects['cursor_restored']=None
            return
        if self.movement_unknown or self.mode=='single_candidate' and self.moved:
            self.effects['cursor_restored']=None
            # Selection-only cleanup is still safe if a fresh current row
            # can be identified. Do not claim that the original cursor was
            # restored or send another navigation step.
            current=self.current()
            if current:
                self.current_proven=True
                self.clear()
            fail('cursor_restore_failed','The last movement or original ordinal is uncertain; no blind navigation was attempted.')
        if self.original and self.moved:
            if self.position is None:
                fail('cursor_restore_failed','The original cursor position could not be determined.')
            self.effects['cursor_restored']=False
            # Once both global endpoints and the complete range have been
            # observed, an original endpoint can be restored in one range
            # operation (also when its displayed values are duplicated).
            # Never infer endpoint position from an unproved mass selection.
            if self.full_range and self.mode=='multi' and self.position:
                size=len(self.full_range)
                to_last = self.position==-(size-1) and len(self.path)==size
                to_first = self.position==size-1 and len(self.path)==1
                if size>2 and (to_last or to_first):
                    self.select_current()
                    self.command(G.GOTO_LAST_ROW if to_last else G.GOTO_FIRST_ROW,middle=b'\xe2',movement=True)
                    selected=self.selected()
                    if P.multiset(selected)!=P.multiset(self.full_range):
                        fail('cursor_restore_failed','The endpoint range changed during restoration.')
                    if to_first:
                        self.root_boundary(selected)
                    elif self.safe_end:
                        if not Boundary.leaf(self.S,self.table):
                            fail('cursor_restore_failed','The last endpoint was no longer a confirmed leaf.')
                    else:
                        add,_=self.step_multi(G.GOTO_NEXT_ROW,selected)
                        if add is not None:
                            self.movement_unknown=True
                            fail('cursor_restore_failed','The last endpoint was no longer global.')
                    if self.select_current()!=self.original[0]:
                        self.movement_unknown=True
                        fail('cursor_restore_failed','The restored endpoint differs from the original row.')
                    self.position=0
                    self.movement(True)
            if self.position:
                if self.safe_end and self.position<0:
                    if not self.full_range or len(self.path)>len(self.full_range) or not hasattr(self,'last_end'):
                        fail('cursor_restore_failed','The original editable-table ordinal is no longer proved.')
                    # A forward replay can start an editor if a selection
                    # handler removed rows. Restore from the confirmed end.
                    self.command(G.GOTO_LAST_ROW,middle=self.S.RS,movement=True)
                    if not Boundary.leaf(self.S,self.table) or self.select_current()!=self.last_end:
                        fail('cursor_restore_failed','The last endpoint changed during restoration.')
                    self.position=len(self.full_range)-len(self.path)
                direction=G.GOTO_NEXT_ROW if self.position<0 else G.GOTO_PREVIOUS_ROW
                rows=[self.select_current()]
                for _ in range(abs(self.position)):
                    self.limit(_,reserve=0)
                    add,rows=self.step(direction,rows)
                    if add is None:
                        fail('cursor_restore_failed','A reverse movement did not confirm the original path.')
                    self.position+=1 if direction==G.GOTO_NEXT_ROW else -1
                    if self.position in self.route and add!=self.route[self.position]:
                        fail('cursor_restore_failed','The reverse path changed.')
            after=self.select_current()
            if after!=self.original[0]:
                fail('cursor_restore_failed','The restored row does not match the original witness.')
            self.restored=True
        elif self.original:
            current=self.current(indices=self.initial_indices)
            if not current or not self.agrees(self.original[0],current[0]) or any(
                    self.index_witness.get(i)!=v for i,v in self.initial_indices.items()):
                fail('cursor_restore_failed','The selection-only path did not preserve the current witness.')
        self.clear()
        if getattr(self,'restored',False):
            self.effects['cursor_restored']=True

    def empty_or_establish(self,bulk):
        # The initial native current reader positively confirmed absence.
        # A nonempty bulk is therefore a legitimate table with an unset
        # cursor, not an empty table or a reason to use unqualified GotoRow.
        if bulk and self.S._guid_available(self.c,G.DESELECT_ALL_ROWS):
            self.clear(bulk)
        self.command(G.GOTO_FIRST_ROW,middle=self.S.RS if bulk else b'\xe2',movement=True)
        rows=self.selected()
        current=self.current()
        if not current and not rows and not bulk:
            self.movement(False)
            self.moved=False
            self.effects['cursor_repositioned']=False
            return True
        if current:
            self.current_proven=True
            self.movement(True)
            row=self.select_current()
            if self.agrees(row,current[0]):
                self.original=[row]
                self.established=True
                self.position=0
                return False
        fail('row_coverage_unverified','The list changed from its initial empty current state.')

    def ordered_scan(self,first,bulk,evaluate,max_rows):
        actual=[first];selected=[first]
        projected=[self.projector(first)] if self.projector else None
        while True:
            out=evaluate(projected if projected is not None else actual,len(actual),None,False)
            if out.matched is not None:
                return out
            if len(actual)>max_rows:
                return evaluate((projected if projected is not None else actual)[:max_rows],len(actual),None,False)
            self.limit(len(actual),reserve=45)
            add,selected=self.step(G.GOTO_NEXT_ROW,selected)
            if add is None:
                # A multi range may never shrink; an independent bulk witness
                # must confirm the composition, not merely the same length.
                if self.mode=='multi' and P.multiset(actual)!=P.multiset(bulk):
                    fail('row_coverage_unverified','The traversed rows and the mass selection disagree.')
                return evaluate(projected if projected is not None else actual,len(actual),len(actual),True)
            self.position+=1
            actual.append(add)
            if projected is not None:projected.append(self.projector(add))
            if self.position in self.route and add!=self.route[self.position]:
                fail('row_coverage_unverified','The forward and backward paths disagree.')
            self.route[self.position]=add

    def reacquire_start(self,first):
        """Recover a global starting witness after a sibling-local endpoint.

        The jump distance was not established; do not guess it from a partial
        range. Instead build a new backwards path and compare its prefix to
        the original proven path before any relative restoration.
        """
        current=self.current()
        if not current:
            fail('cursor_restore_failed','The endpoint has no confirmed current row.')
        row=self.select_current()
        if not self.agrees(row,current[0]):
            fail('cursor_restore_failed','The endpoint current row is uncertain.')
        selected=[row];reverse=[row]
        self.movement_unknown=True
        while True:
            self.limit(len(reverse),reserve=45)
            add,selected=self.step_multi(G.GOTO_PREVIOUS_ROW,selected)
            self.movement_unknown=True
            if add is None:break
            reverse.append(add)
        self.root_boundary(selected)
        self.movement_unknown=True
        forward=list(reversed(reverse))
        prefix=list(reversed(self.path))
        common=min(len(forward),len(prefix))
        if forward[:common]!=prefix[:common] or self.select_current()!=first:
            self.movement_unknown=True
            fail('cursor_restore_failed','The endpoint traversal cannot be reconciled with the original start.')
        self.position=-(len(self.path)-1)
        self.route.update({self.position+i:v for i,v in enumerate(forward)})
        self.movement(True)

    def fast_range(self,first,bulk,evaluate,max_rows):
        """Independent endpoints and bulk coverage, without reading every row."""
        if self.mode!='multi':
            return None
        self.limit(0,reserve=60)
        self.command(G.GOTO_LAST_ROW,middle=b'\xe2',movement=True)
        last_range=self.selected()
        if not last_range or P.multiset(last_range)!=P.multiset(bulk):
            self.reacquire_start(first)
            if self.safe_end:
                fail('row_coverage_unverified','The last endpoint range disagrees with the mass selection.')
            return self.ordered_scan(first,bulk,evaluate,max_rows)
        # Establish the boundary in the displayed traversal as well; a tree
        # may have descendants beyond its last sibling.
        if self.safe_end:
            if not Boundary.leaf(self.S,self.table):
                self.reacquire_start(first)
                fail('row_coverage_unverified','The last sibling may have displayed descendants.')
        else:
            add,rows=self.step_multi(G.GOTO_NEXT_ROW,last_range)
            if add is not None:
                self.movement_unknown=True
                self.reacquire_start(first)
                return self.ordered_scan(first,bulk,evaluate,max_rows)
        self.movement(len(last_range)>1)
        self.position+=len(last_range)-1
        # The two endpoint ranges must agree before treating a first-row
        # jump as global (in a hierarchical list it can be sibling-local).
        self.last_end=self.select_current()
        self.command(G.GOTO_FIRST_ROW,middle=b'\xe2',movement=True)
        inverse=self.selected()
        if P.multiset(inverse)!=P.multiset(last_range):
            self.reacquire_start(first)
            if self.safe_end:
                fail('row_coverage_unverified','The inverse endpoint range changed.')
            return self.ordered_scan(first,bulk,evaluate,max_rows)
        self.position=-(len(self.path)-1)
        self.root_boundary(inverse)
        if self.select_current()!=first:
            self.movement_unknown=True
            fail('row_coverage_unverified','The reverse endpoint did not identify the original start.')
        self.full_range=bulk
        return evaluate(bulk,len(bulk),len(bulk),True)

    def reverse_scan(self,first,bulk,evaluate,max_rows):
        """Prove an ordered editable range from its last root leaf backwards.

        The previous-row marker is safe at the beginning. No next-row
        boundary check is performed, including during restoration.
        """
        start=self.position
        self.command(G.GOTO_LAST_ROW,middle=self.S.RS,movement=True)
        last=self.select_current()
        self.last_end=last
        if not Boundary.leaf(self.S,self.table):
            fail('row_coverage_unverified','The last sibling is not a confirmed end of the visible range.')
        selected=[last]; reverse=[last]
        projected=[self.projector(last)] if self.projector else None
        while True:
            self.limit(len(reverse),reserve=45)
            add,selected=self.step(G.GOTO_PREVIOUS_ROW,selected)
            self.movement_unknown=True  # jump distance is not known yet
            if add is None:
                self.root_boundary(selected)
                break
            reverse.append(add)
            if projected is not None:projected.append(self.projector(add))
        rows=list(reversed(reverse))
        if (rows[0]!=first or rows[:len(self.path)]!=list(reversed(self.path))
                or (self.mode=='multi' and P.multiset(rows)!=P.multiset(bulk))
                or self.select_current()!=first):
            self.movement_unknown=True
            fail('row_coverage_unverified','The reverse traversal disagrees with the starting witnesses.')
        self.position=start
        self.route.update({start+i:v for i,v in enumerate(rows)})
        self.movement(len(rows)>1)
        self.full_range=rows
        values=list(reversed(projected)) if projected is not None else rows
        return evaluate(values[:max_rows],len(rows),len(rows),len(rows)<=max_rows)

    def prepare_boundary(self):
        self.safe_end=not Boundary.readonly(self.S,self.c,self.table)
        if self.safe_end:
            self.modified_witness=self.obs.flag(self.obs.form_obj,G.CURRENT_MODIFIED)

    def all(self,evaluate,args):
        prev=getattr(self.c,'_io_deadline',None)
        self.deadline=min(prev if prev is not None else float('inf'),time.monotonic()+SCAN_SECONDS)
        self.c._io_deadline=self.deadline
        original_error=None
        try:
            self.prepare_boundary()
            bulk=self.bootstrap()
            if not self.original:
                if bulk and not args.get('ordered') and not self.projector and self.S._guid_available(self.c,G.DESELECT_ALL_ROWS):
                    proof=evaluate(bulk[:args['max_rows']],len(bulk),None,False)
                    if proof.matched is not None:return proof
                if self.empty_or_establish(bulk):return evaluate([],0,0,True)
                previous=bulk
                bulk=self.bootstrap()
                if previous and P.multiset(previous)!=P.multiset(bulk):
                    fail('row_coverage_unverified','Rows changed while establishing a current position.')
            lower=max(len(bulk),1)
            if not args.get('ordered') and not self.projector:
                for source in (bulk,self.original):
                    if source:
                        out=evaluate(source[:args['max_rows']],lower,None,False)
                        if out.matched is not None:return out
                if len(bulk)>args['max_rows']:
                    # If even a verified total could not settle the
                    # comparison with this value budget, navigating to both
                    # ends would add UI effects but no proof.
                    optimistic=evaluate(bulk[:args['max_rows']],len(bulk),len(bulk),True)
                    if optimistic.matched is None:
                        out=evaluate(bulk[:args['max_rows']],lower,None,False)
                        out.reason='row_limit'
                        return out
            nodes=list(self.obs.nodes.values())
            mode=Boundary.view_mode(self.S,self.c,self.table,nodes)
            if Boundary.folder_risk(self.S,self.table,mode,nodes):
                fail('row_coverage_unverified','The current hierarchical folder has no safe positional range.')
            first=self.acquire_start(bulk)
            # For one row, test both directions even though bulk has one item.
            # The traversal and bulk must agree before claiming an exact total.
            if self.mode=='multi' and not self.projector and (len(bulk)==1 or not args.get('ordered')):
                return self.fast_range(first,bulk,evaluate,args['max_rows'])
            if self.safe_end:
                return self.reverse_scan(first,bulk,evaluate,args['max_rows'])
            return self.ordered_scan(first,bulk,evaluate,args['max_rows'])
        except Exception as exc:
            original_error=exc
            raise
        finally:
            try:
                self.session.guard()
                self.restore()
            except Exception as exc:
                if self.changed:
                    self.effects['cleanup_error']=getattr(exc,'code','selection_cleanup_failed')
                    if original_error is None:
                        raise
                    if isinstance(original_error,Failure):
                        original_error.transient=False
            finally:
                self.c._io_deadline=prev


def table_check(obs,action,args):
    table=obs.target(args['key'],args.get('handle'),'Table')
    reader=Reader(obs,table)
    conditions=args.get('conditions') or []
    titles={c['column'] for c in conditions} if action=='check_row_count' else {k for row in args['expected_rows'] for k in row}
    if reader.ambiguous & titles:
        fail('ambiguous_column','A requested column title is not unique.',columns=sorted(reader.ambiguous & titles))
    known=set(reader.columns)

    def evaluate(raw,lower,upper,complete):
        # Count-only assertions do not need the values of every physical row.
        n=args['max_rows']
        actual=[{k:P.plain(v) if v is not None else None for k,v in row.items()} for row in raw[:n]]
        available=known|{k for row in actual for k in row}
        unknown=titles-available
        if unknown and (complete or actual):
            fail('column_unverified','A requested displayed column title could not be identified.',columns=sorted(unknown))
        if action=='check_rows':
            outcome=M.set_result(args['expected_rows'],actual,rows=True,
                                mode=args['mode'],ordered=args['ordered'],lower=lower,upper=upper,
                                complete=complete and len(actual)==lower,budget=obs.budget)
        elif not conditions:
            outcome=M.count_result(args['expected_count'],lower,upper,complete=complete)
        else:
            yes=maybe=0
            for row in actual:
                value=M.conjunction(M.match_text(dict(text=c['text'],match=c.get('match','exact'),
                    case_sensitive=args['case_sensitive']),row.get(c['column']),obs.budget) for c in conditions)
                if value is not False:maybe+=1
                if value is True:yes+=1
            high=None if upper is None else maybe+upper-len(actual)
            outcome=M.count_result(args['expected_count'],yes,high,complete=complete and len(actual)==lower and yes==maybe)
        outcome.details.update(rows_checked=len(actual),row_count=lower if upper==lower else None)
        return outcome

    scope=args['scope']
    obs.session.effects.update(scope={'all':'selectable_rows','current':'current_row','selected':'selected_rows'}[scope],
                               selection_changed=False)
    if scope=='current':
        rows=reader.current(titles,count_only=not titles)
        outcome=evaluate(rows,len(rows),len(rows),True)
    elif scope=='selected':
        rows=reader.selected()
        outcome=evaluate(rows,len(rows),len(rows),True)
    else:
        outcome=reader.all(evaluate,args)
    if outcome.matched is None:outcome.transient=outcome.reason!='row_limit'
    return outcome
