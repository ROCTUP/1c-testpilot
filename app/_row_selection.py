"""Verified relative range selection. No forward probe on an editable table."""
from collections import Counter
from dataclasses import dataclass

import guids as G
import tc1c
import _minor_ui as M
import _field_batches as B
import _selection_proof as P
import _element_observation as E
import _check_observation as O
import _selection_recording as R


CHUNK = 32
MOVES = dict(up=G.GOTO_PREVIOUS_ROW, down=G.GOTO_NEXT_ROW,
             first=G.GOTO_FIRST_ROW, last=G.GOTO_LAST_ROW, current=G.GOTO_ROW)
OTHER = {'up':'down','down':'up'}


def unconfirmed(message, **details):
    M.fail('range_selection_unconfirmed', message, **details)


@dataclass(frozen=True)
class Witness:
    present: bool | None
    named: tuple = ()
    indexed: tuple = ()

    def matches(self, row):
        return all(title in row and row[title] == value for title,value in self.named)


class Current:
    """Exact current-row existence; a grouped index is not a named value."""
    def __init__(self, target):
        self.t=target
        self.S,self.c,self.table=target.S,target.c,target.obj
        columns=[o for o in target.scope.structure(self.table['key'])
                 if o.get('class')=='EditField' and self.S._table_owner(o['key'])==self.table['key']]
        self.leaves=len(columns)
        names=Counter(o.get('name') for o in columns)
        titles=Counter(o.get('title') for o in columns)
        self.direct=[o for o in columns if self.S._collection_parent(o['key'])==self.table['key']
                     and o.get('name') and o.get('title') and names[o['name']]==titles[o['title']]==1]
        self.native=E.available(self.S,self.c,G.GET_CURRENT_ROW)
        self.probe=None

    def cell(self,column):
        try:
            return 0,P.current_cell(self.S,self.c,self.table,column,raw_value=True,exact_receiver=True)
        except tc1c.OperationError as exc:
            if exc.status not in (8,10,11,12,13,17):raise
            return exc.status,None
        except B.Failure as exc:
            if exc.code!='value_unavailable':raise
            return None,None

    def read(self, *, full=False):
        if self.native:
            raw=self.t.scope.observation().native(G.GET_CURRENT_ROW,self.table,middle=self.S.RC)
            try:rows=tc1c.decode_complete_rows(raw,current=True,expected_receiver=self.table['key'])
            except ValueError:unconfirmed('The native current row reply is incomplete.')
            if len(rows)>1:unconfirmed('The platform returned several current rows.')
            return Witness(bool(rows),tuple(sorted(rows[0].items())) if rows else ())
        if not full and self.probe is not None:
            title,column=self.probe
            status,value=self.cell(column)
            if status==0 and value is not None:
                return Witness(True,((title,value),) if title is not None else (),
                               ((column,value),) if title is None else ())
        named=[];statuses=[];indexed=[]
        for col in self.direct:
            status,value=self.cell(col['name']);statuses.append(status)
            if status==0 and value is not None:
                named.append((col['title'],value))
                if self.probe is None:self.probe=(col['title'],col['name'])
                if not full:break
        if named and (not full or len(self.direct)==self.leaves):
            return Witness(True,tuple(sorted(named)))
        if self.leaves and len(statuses)==len(self.direct)==self.leaves and all(s in (11,13) for s in statuses):
            return Witness(False)
        for index in range(self.leaves):
            status,value=self.cell(index)
            if status==0 and value is not None:
                indexed.append((index,value))
                if self.probe is None:self.probe=(None,index)
                if not full:break
        if named or indexed:
            return Witness(True,tuple(sorted(named)),tuple(indexed))
        return Witness(None)

    def require(self, *, full=False):
        witness=self.read(full=full)
        if witness.present is not True:
            M.fail('no_current_row' if witness.present is False else 'current_row_unavailable',
                   'The table has no current row.' if witness.present is False else 'The current table row could not be verified.')
        return witness


class Reader:
    def __init__(self,target):
        self.t=target
        self.S,self.c,self.scope,self.table=target.S,target.c,target.scope,target.obj
        obs=target.flags()
        self.modified=obs.flag(target.form,G.CURRENT_MODIFIED)
        self.readonly=self.readonly_now(obs)
        self.started=False
        self.last_count=None
        self.selection=None
        self.stage='check_target'
        self.current=Current(target)
        self.mode=None
        self.original_id=None
        self.guard()
        first=self.current.read(full=True)
        self.guard()
        second=self.current.read(full=True)
        if first!=second:
            M.fail('current_row_unavailable','The current row changed during the initial observation.')
        if first.present is not True:
            M.fail('no_current_row' if first.present is False else 'current_row_unavailable',
                   'The table has no current row.' if first.present is False else 'The current table row could not be verified.')
        self.initial=first
        mode,identity=self.helper()
        if mode is not None:self.mode=mode
        self.original_id=identity

    def helper(self):
        service=vars(self.c).get('_testpilot_service') or {}
        capabilities=service.get('capabilities',[])
        if 'table_row_identity' in capabilities:
            state=self.S._table_reading.helper_state(self.S,self.c,self.table['key'],row_identity=True)
        elif 'table_selection' in capabilities:
            state=self.S._table_reading.helper_state(self.S,self.c,self.table['key'])
        else:return None,None
        if not state:return None,None
        if state['has_current_row'] is not True:
            unconfirmed('The helper no longer confirms a current row.')
        identity=state.get('row_identity')
        if identity is not None:
            import uuid
            try:
                if identity.startswith('number:'):int(identity[7:])
                elif identity.startswith('uuid:'):uuid.UUID(identity[5:])
                else:raise ValueError
            except (ValueError,AttributeError,TypeError):unconfirmed('The helper row identity is invalid.')
        self.guard()
        return state['selection_mode'],identity

    def readonly_now(self,obs=None):
        obs=obs or self.scope.observation()
        try:return obs.flag(self.table,G.CURRENT_READONLY) is True
        except tc1c.OperationError as exc:
            if exc.status not in (8,10,11,12,13,17):raise
        except self.S._checks.Failure as exc:
            if exc.code not in ('value_unavailable','unsupported_platform_version'):raise
        return False

    def current_identity(self):
        if self.original_id is None:
            return None
        identity=self.helper()[1]
        if identity is None:
            unconfirmed('A previously supported row identity became unavailable.')
        return identity

    def guard(self, *, next_row=False, current_required=False):
        self.t.refresh()
        obs=self.t.flags(refresh=False)
        if obs.flag(self.table,G.CURRENT_MODE_IS_EDIT) is not False:
            M.fail('row_edit_pending','Finish or explicitly cancel the existing row editor.')
        if obs.flag(self.t.form,G.CURRENT_MODIFIED)!=self.modified:
            M.fail('form_changed_during_selection','The form changed during row selection.')
        self.t.pending(refresh=False,clean_table=self.table['key'])
        if current_required:self.current.require()
        # This is the last observation before the native NEXT. A former
        # readonly value or even a proved tail is not permission to insert.
        if next_row and not self.readonly_now():
            unconfirmed('Forward navigation is not safe on this editable or unknown table.',reason='readonly_changed')

    def moved(self):
        self.started=True
        self.selection=None

    def move(self, direction, *, toggle=True):
        guid=MOVES[direction]
        middle=tc1c.mk_gotorow(fields=[],toggle_selection=toggle) if direction=='current' else b'\xe2' if toggle else self.S.RS
        before=self.scope.sent
        try:
            with self.scope.final_guard(guid,self.table,lambda:self.guard(next_row=direction=='down',current_required=direction=='current'),
                                        verified_receiver=True):
                result=self.c.send_cmd(guid,**P.address(self.table),kind='read',middle=middle)
            B.require_result(result)
            self.moved()
        finally:
            if (self.scope.sent>before and self.scope.last_effect==
                    (guid,self.table['key'],self.table['handle'],'read')):
                self.moved()

    def full(self):
        self.guard()
        rows=P.collection(self.S,self.c,self.table,exact_receiver=True)
        self.current.require()
        self.selection=rows;self.last_count=len(rows)
        return rows

    def light(self):
        self.scope.guard()
        # A one-row vector is still lightweight compared with a growing
        # selected collection. A repeating flag/empty first column must not
        # force quadratic transfers of an otherwise distinguishable range.
        return self.current.require(full=True)

    def bind_current(self,rows,*,full=False):
        witness=self.current.require(full=full)
        if rows and witness.named and not any(witness.matches(r) for r in rows):
            unconfirmed('The current row does not belong to the observed selection.')
        return witness

    def anchor(self, *, membership=True):
        previous=self.current.require(full=True)
        identity=self.current_identity()
        self.move('current',toggle=False)
        rows=self.full()
        if len(rows)!=1:unconfirmed('The current row could not be uniquely selected.')
        if self.bind_current(rows,full=True)!=previous or identity is not None and self.current_identity()!=identity:
            unconfirmed('The current row changed while normalizing its selection.')
        row=rows[0]
        if membership:
            self.clear()
            self.move('current',toggle=False)
            rows=self.full()
            if rows!=[row]:unconfirmed('The current anchor changed during selection verification.')
            if self.bind_current(rows,full=True)!=previous or identity is not None and self.current_identity()!=identity:
                unconfirmed('The anchor changed when restoring its selection.')
        return row

    def clear(self):
        previous=self.current.require(full=True)
        identity=self.current_identity()
        self.move('current',toggle=True)
        if self.full():unconfirmed('The verified current row selection was not cleared.')
        if self.current.require(full=True)!=previous or identity is not None and self.current_identity()!=identity:
            unconfirmed('The current row changed while clearing its selection.')

    def neighbor(self,direction):
        before=self.current.require(full=True)
        identity=self.current_identity()
        self.move(direction)
        rows=self.full()
        if len(rows)>1:unconfirmed('A cleared selection produced several neighbouring rows.')
        after=self.bind_current(rows,full=True)
        after_id=self.current_identity()
        if not rows and (after!=before or identity is not None and after_id!=identity):
            unconfirmed('The cursor changed without a selected neighbour.')
        if rows and identity is not None and after_id==identity:
            unconfirmed('The native movement selected the same row instead of its neighbour.')
        return rows[0] if rows else None

    def root(self,rows):
        """Correlated no-parent refusal, or a fully completed unexpected pair."""
        before=self.current.require(full=True)
        g=G.GO_ONE_LEVEL_UP
        kw=dict(P.address(self.table),middle=tc1c.mk_tree_middle(self.S.RC),pad=tc1c.tree_row_pad(None))
        try:
            with self.scope.final_guard(g,self.table,self.guard,verified_receiver=True):
                action=self.c.send_cmd(g,kind='action',**kw)
        except tc1c.OperationError as exc:
            if exc.status!=12 or self.scope.pair is not None:raise
            if P.multiset(self.full())!=P.multiset(rows) or self.current.require(full=True)!=before:
                unconfirmed('The root probe changed the selection or current row.')
            return
        B.require_result(action)
        self.moved()
        # A positive action is staged. Finish exactly its own commit before
        # returning partial; do not poison the connection on a local edge.
        B.require_result(self.c.send_cmd(g,kind='commit',**kw))
        unconfirmed('The apparent boundary was only a child/sibling boundary.',reason='not_root_boundary')

    def leaf(self):
        for guid in (G.CAN_BE_EXPANDED,G.EXPANDED):
            r=self.c.send_cmd(guid,**P.address(self.table),kind='read',
                              middle=tc1c.mk_tree_middle(b'\xe1\xcb\x55'),pad=tc1c.tree_row_pad(None))
            B.require_result(r)
            value=tc1c.decode_expanded(r['raw'])
            if guid==G.CAN_BE_EXPANDED and value is False:return
            if guid==G.EXPANDED and value is False:return
            if value is not True:break
        unconfirmed('The lower native edge may still have displayed descendants.')

    def edge(self,direction,rows,*,last=False):
        self.guard()
        before=self.current.require(full=True)
        if direction=='up':
            self.root(rows)
        elif last:
            self.leaf();self.root(rows)
        if not last:
            if not rows:
                # A single accepted no-op from an empty selection may be a
                # transient stall, not the actual end of the list.
                if self.neighbor(direction) is not None:
                    unconfirmed('The repeated adjacent check found another row beyond the apparent boundary.')
                if self.current.require(full=True)!=before:
                    unconfirmed('The current row changed during the boundary check.')
            identity=self.helper()[1] if self.original_id is not None else None
            self.move('first' if direction=='up' else 'last');actual=self.full()
            if (self.current.require(full=True)!=before or identity is not None and self.helper()[1]!=identity
                    or rows and P.multiset(actual)!=P.multiset(rows) or not rows and len(actual)>1):
                unconfirmed('The independent endpoint check disagrees with the range.')
            if not rows and len(actual)==1:
                # FIRST+Shift can select the current first row even when
                # the previous verified selection was empty. Remove only
                # that same, independently observed current singleton.
                self.bind_current(actual,full=True)
                self.clear()
        self.bind_current(rows,full=True)

    def result(self,rows,boundary=None):
        if len(rows)==1 and not self.include_current and self.original_id is not None and self.current_identity()==self.original_id:
            unconfirmed('The selected neighbour is the original excluded row.')
        return dict(ok=True,target=self.table['key'],selected_count=len(rows),complete=True,
                    boundary_reached=boundary,selection_started=self.started)

    def singleton_edge(self,direction,row,*,known_multiple=False):
        self.clear()
        neighbour=self.neighbor(direction)
        if neighbour is not None:
            if known_multiple:
                unconfirmed('A previously verified multiple selection did not extend to its neighbour.')
            M.fail('multiple_selection_required','The requested range contains several rows but this table cannot select them together.')
        self.edge(direction,[])
        if self.anchor()!=row:unconfirmed('The boundary row changed.')
        return self.result([row],True)

    def probe_mode(self,direction,row):
        """Reversible only when the actual downward leg is read-only."""
        identity=self.current_identity()
        self.clear()
        neighbour=self.neighbor(direction)
        if neighbour is None:
            self.edge(direction,[])
            if self.anchor()!=row:unconfirmed('The boundary row changed.')
            return self.result([row],True)
        if self.anchor(membership=False)!=neighbour:unconfirmed('The neighbouring row changed.')
        self.move(OTHER[direction]);rows=self.full()
        self.bind_current(rows,full=True)
        if identity is not None and self.current_identity()!=identity:
            unconfirmed('The selection-mode probe returned to a different row identity.')
        if len(rows)==1 and rows==[row]:
            M.fail('multiple_selection_required','The table did not keep both adjacent rows selected.')
        if len(rows)!=2 or P.multiset(rows)!=P.multiset([row,neighbour]):
            unconfirmed('The neighbouring range did not preserve both rows.')
        if self.anchor()!=row or identity is not None and self.current_identity()!=identity:
            unconfirmed('The original anchor changed during the mode probe.')
        self.mode='multiple'
        return None

    def grow(self,rows,direction,count):
        """Bounded native checkpoints; full snapshots at geometric sizes."""
        previous=list(rows);witness=self.light();attempts=0;chunk=1
        while count is None or len(previous)<count:
            expected=len(previous)+attempts
            power=1 << max(1,expected.bit_length())
            if count is not None:
                # Confirm the last possible step separately, including no-op.
                limits=[v for v in (count-1,count,power) if v>expected]
                stop=min(limits)
            else:stop=power
            steps=min(CHUNK,chunk,stop-expected)
            old_light=witness
            for _ in range(steps):self.move(direction)
            attempts+=steps;witness=self.light();chunk=min(CHUNK,chunk*2)
            same_light=witness==old_light
            if len(previous)+attempts!=stop and not same_light:
                continue
            actual=self.full();current=self.bind_current(actual,full=True)
            old,new=P.multiset(previous),P.multiset(actual)
            delta=len(actual)-len(previous)
            if old-new or not 0<=delta<=attempts:
                unconfirmed('The range did not preserve its already selected rows.')
            if delta==attempts:
                previous=actual;attempts=0
                if count is not None and len(actual)==count:return self.result(actual)
                continue
            # A short selection is not permission to send the rest of the
            # requested moves. Prove a stable no-growth adjacent edge.
            if not (delta==0 and same_light and attempts==steps):
                if count is not None and (len(actual)>=count or expected+steps>=count):
                    unconfirmed('The last permitted movement did not prove the requested count or edge.')
                self.move(direction);again=self.full()
                if P.multiset(again)!=new or self.current.require(full=True)!=current:
                    unconfirmed('The short range was not a confirmed row boundary.')
                actual=again
            if len(actual)==1:
                if self.mode=='multiple':
                    return self.singleton_edge(direction,actual[0],known_multiple=True)
                unconfirmed('A singleton cannot prove the extent of a multiple selection.')
            self.edge(direction,actual)
            return self.result(actual,True)
        return self.result(previous)

    def safe_direction(self,row,direction,count,include):
        if not include:
            self.clear();neighbour=self.neighbor(direction)
            if neighbour is None:
                self.edge(direction,[]);return self.result([],True)
            row=self.anchor(membership=False)
            if row!=neighbour:unconfirmed('The next range anchor changed.')
        if count==1:return self.result([row])
        if self.mode=='single':return self.singleton_edge(direction,row)
        if self.readonly:
            if self.mode!='multiple':
                edge=self.probe_mode(direction,row)
                if edge is not None:return edge
            return self.grow([row],direction,count)
        # Up on an editable table: one safe backward extension, never a
        # forward return from a probe. A singleton may require positioning.
        identity=self.helper()[1]
        self.move('up');rows=self.full();self.bind_current(rows,full=True)
        if len(rows)==2 and not (P.multiset([row])-P.multiset(rows)):
            if self.mode=='single':unconfirmed('The selection mode changed.',reason='selection_mode_changed')
            self.mode='multiple'
            if count==2:return self.result(rows)
            return self.grow(rows,'up',count)
        if len(rows)!=1:unconfirmed('The first upward extension was not reliable.')
        records,identities,offset,top=self.locate_from_end(row,identity,need_top=True)
        if top and offset<len(records)-1 and rows==[records[offset+1]] and rows!=[row]:
            M.fail('multiple_selection_required','The table did not keep both adjacent rows selected.')
        if not top or offset!=len(records)-1:
            unconfirmed('The singleton did not establish a complete upward range.')
        self.position(records,offset,identities)
        return self.result([row],True)

    def contract(self,rows,size,anchor,*,checkpoints=()):
        """Shrink an anchored tail by independently confirmed adjacent steps."""
        before=list(rows);expected=len(rows);snapshot={expected:before};witness=self.light();full_witness=witness
        identities={expected:self.current_identity()} if self.original_id is not None else {}
        next_half=max(size,expected//2);attempts=0
        required=set(checkpoints)|{size,1,2}
        while expected>size:
            stops=[v for v in required|{next_half} if size<=v<expected]
            stop=max(stops) if stops else size
            steps=min(CHUNK,expected-stop)
            old_light=witness
            for _ in range(steps):self.move('up')
            attempts+=steps;expected-=steps;witness=self.light()
            if expected!=stop and witness!=old_light:continue
            actual=self.full();self.bind_current(actual,full=True)
            old,new=P.multiset(before),P.multiset(actual)
            if len(actual)!=expected or new-old or len(before)-len(actual)!=attempts or P.multiset([anchor])-new:
                unconfirmed('The native tail does not contract by the expected adjacent rows.')
            # The previous endpoint must be among the removed witnesses when
            # its values can identify it. Duplicates use multiplicity.
            removed=old-new
            if full_witness.named and not any(full_witness.matches(dict(sig)) for sig in removed):
                unconfirmed('The old range endpoint was not removed by backward navigation.')
            if expected in required:
                snapshot[expected]=actual
                if self.original_id is not None:identities[expected]=self.current_identity()
            before=actual;attempts=0;full_witness=witness
            while next_half>=expected and next_half>size:next_half=max(size,next_half//2)
        return before,snapshot,identities

    def tail(self,anchor):
        self.move('last');rows=self.full();self.bind_current(rows,full=True)
        if not rows or len(rows)>1 and P.multiset([anchor])-P.multiset(rows):
            unconfirmed('The lower range did not retain the initial anchor.')
        mode,_=self.helper()
        if mode is not None and self.mode is not None and mode!=self.mode:
            unconfirmed('The selection mode changed.',reason='selection_mode_changed')
        if mode is not None:self.mode=mode
        if len(rows)>1 and self.mode=='single':
            unconfirmed('The selected range contradicts the current single-selection mode.',reason='selection_mode_changed')
        return rows

    def restore_tail(self,anchor,expected):
        rows=self.tail(anchor)
        if P.multiset(rows)!=P.multiset(expected):unconfirmed('The lower range changed during reconstruction.')
        return rows

    def locate_from_end(self,row,identity,*,need_top=False):
        """Safe singleton positioning, with a full unique witness if no ID."""
        self.move('last',toggle=False);last=self.anchor()
        self.edge('down',[last],last=True)
        records=[last];identities=[];matches=[];top=False
        while True:
            index=len(records)-1
            if identity is not None:
                observed=self.helper()[1]
                if observed is None:unconfirmed('A previously supported row identity became unavailable.')
                identities.append(observed)
                same_id=observed==identity
                if same_id and records[-1]!=row:unconfirmed('The original row identity has different values.')
            else:same_id=records[-1]==row
            if same_id:
                matches.append(index)
                if identity is not None and not need_top:break
            self.clear();neighbour=self.neighbor('up')
            if neighbour is None:
                self.edge('up',[]);top=True
                break
            records.append(self.anchor(membership=False))
            if records[-1]!=neighbour:unconfirmed('The reverse scan lost its current row.')
        if len(matches)!=1 or identity is None and not top:
            unconfirmed('The original row has no unique verified position in the safe reverse scan.')
        return records,identities,matches[0],top

    def position(self,records,index,identities=()):
        self.move('last',toggle=False)
        if self.anchor()!=records[0]:unconfirmed('The last row changed before positioning.')
        if identities and self.helper()[1]!=identities[0]:
            unconfirmed('The last row identity changed before positioning.')
        self.edge('down',[records[0]],last=True)
        for i,wanted in enumerate(records[1:index+1],1):
            self.clear()
            if self.neighbor('up')!=wanted or self.anchor(membership=False)!=wanted:
                unconfirmed('The verified reverse positioning sequence changed.')
            if identities and self.helper()[1]!=identities[i]:
                unconfirmed('The verified reverse row identity sequence changed.')
        return records[index]

    def single_tail(self,row,count,include):
        records,identities,distance,_=self.locate_from_end(row,self.original_id)
        available=distance+(1 if include else 0)
        wanted=available if count is None else min(count,available)
        if wanted>1:
            if self.mode=='single':
                M.fail('multiple_selection_required','The requested range requires multiple row selection.')
            # We know the first two descending positions independently.
            # Check a genuine two-row native extension before classifying
            # the singleton result as incapable of multiple selection.
            if len(records)>1:
                self.position(records,0,identities)
                self.move('up');actual=self.full();self.bind_current(actual,full=True)
                if len(actual)==1 and actual==[records[1]] and records[0]!=records[1]:
                    M.fail('multiple_selection_required','The table did not keep both adjacent rows selected.')
            unconfirmed('The singleton tail does not support a verified multiple range.')
        if wanted==0:
            self.position(records,distance,identities);self.clear()
            return self.result([],True)
        index=distance if include else distance-1
        chosen=self.position(records,index,identities)
        return self.result([chosen],True if index==0 else None)

    def editable_down(self,row,count,include):
        if include and count==1:return self.result([row])
        tail=self.tail(row);n=len(tail)
        if n==1:return self.single_tail(row,count,include)
        available=n if include else n-1
        boundary=count is None or count>available
        k=available if count is None else min(count,available)
        if boundary:self.edge('down',tail,last=True)
        proof,points,identities=self.contract(tail,1,row,checkpoints=(2,k if include else k+1))
        if proof!=[row] or self.anchor()!=row:
            unconfirmed('The tail did not return to its original anchor.')
        if self.original_id is not None and self.helper()[1]!=self.original_id:
            unconfirmed('The lower range returned to a different row identity.')
        self.mode='multiple'
        restored=self.restore_tail(row,tail)
        if identities and self.current_identity()!=identities[n]:
            unconfirmed('The lower range endpoint identity changed during reconstruction.')
        if include:
            final=restored if k==n else self.contract(restored,k,row)[0]
            if P.multiset(final)!=P.multiset(points[k]):unconfirmed('The reconstructed range differs from the proved prefix.')
            if identities and self.current_identity()!=identities[k]:
                unconfirmed('The reconstructed range endpoint identity changed.')
        else:
            pair=restored if n==2 else self.contract(restored,2,row)[0]
            if P.multiset(pair)!=P.multiset(points[2]):unconfirmed('The verified neighbouring pair changed.')
            if identities and (self.current_identity()!=identities[2] or identities[2]==self.original_id):
                unconfirmed('The verified neighbouring row identity changed.')
            neighbour=self.anchor()
            if P.multiset([neighbour])!=P.multiset(pair)-P.multiset([row]):
                unconfirmed('The nearest lower row does not match the verified pair.')
            if k==1:final=[neighbour]
            else:
                remaining=self.tail(neighbour)
                if P.multiset(remaining)!=P.multiset(tail)-P.multiset([row]):
                    unconfirmed('The range without the original row changed.')
                final=remaining if k==len(remaining) else self.contract(remaining,k,neighbour)[0]
                if P.multiset(final)!=P.multiset(points[k+1])-P.multiset([row]):
                    unconfirmed('The range without the original row differs from the proved prefix.')
                if identities and self.current_identity()!=identities[k+1]:
                    unconfirmed('The range without the original row has a different endpoint identity.')
        if boundary:self.edge('down',final,last=True)
        return self.result(final,True if boundary else None)

    def run(self,direction,count,include):
        self.include_current=include
        self.stage='anchor'
        if self.current.require(full=True)!=self.initial:
            unconfirmed('The initial current row changed before selection started.')
        row=self.anchor()
        if self.current.require(full=True)!=self.initial or self.original_id is not None and self.helper()[1]!=self.original_id:
            unconfirmed('The original anchor changed while normalizing its selection.')
        self.stage='select_range'
        if direction=='down' and not self.readonly:
            return self.editable_down(row,count,include)
        return self.safe_direction(row,direction,count,include)

    def failure(self,exc):
        out=dict(M.error(exc),target=self.table['key'],complete=False,boundary_reached=None,
                 selection_started=self.started,selected_count=None,stage=self.stage)
        if self.last_count is not None:out['last_confirmed_selected_count']=self.last_count
        return out


def run(S,c,key,handle,direction,count=None,include_current=False):
    args=dict(key=key,handle=handle,direction=direction,count=count,include_current=include_current)
    def operation(scope):
        target=M.Target(scope,key,handle,cls='Table')
        options=dict(direction=direction,count=count,include_current=bool(include_current))
        step=R.minor_payload(target,'select_rows',options)
        def select():
            reader=Reader(target)
            try:return reader.run(direction,count,bool(include_current))
            except Exception as exc:return reader.failure(exc)
        return R.recorded_minor(S,c,scope,step,select)
    result=M.composed(S,c,'select_rows',args,operation)
    if not result.get('ok'):
        result.setdefault('complete',False);result.setdefault('selection_started',False)
        result.setdefault('selected_count',None);result.setdefault('boundary_reached',None)
        result.setdefault('stage','check_target')
    return result
