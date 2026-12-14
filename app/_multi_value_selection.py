"""Owned list-valued field operations. A joined display is never a list."""
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
import math

import tc1c
import _field_batches as B
import _selection_proof as P
import _value_selection as V
import _minor_ui as M
import _choice_scan as Scan
import _choice_search as C
from _list_ui import same, safe, observe_sends, unchanged_windows

_UNOBSERVED=object()

def fail(message, code='selection_values_unverifiable', **details):
    P.fail(code,message,**details)

MARK_FORMS=frozenset(('ОбщаяФорма.ВводЗначенийСпискомСФлажками','CommonForm.InputValuesAsListWithCheckboxes'))

def options(values, mode='replace', choice_table=None, choice_column=None, choice_form=None,
            search_in_choice=False, max_rows=500, timeout=180):
    if not isinstance(values,list) or len(values)>100 or mode not in ('replace','add','remove') or not values and mode!='replace':
        fail('Supply values as a list of up to 100 entries; only replace allows an empty list.','invalid_selection')
    if type(search_in_choice) is not bool or any(v is not None and (type(v) is not str or not v or '\0' in v)
                                               for v in (choice_table,choice_column,choice_form)):
        fail('Choice names must be nonempty strings; search_in_choice must be boolean.','invalid_selection')
    if not values and any((choice_table,choice_column,choice_form,search_in_choice)):
        fail('An empty replacement clears the confirmed source list; do not supply choice-form constraints.','invalid_selection')
    if type(max_rows) is not int or not 1<=max_rows<=10000:
        fail('max_rows must be an integer from 1 to 10000.','invalid_row_limit')
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<timeout<=3600:
        fail('timeout must be greater than 0 and at most 3600 seconds.','invalid_timeout')
    items = [B.plain(v) for v in values]
    seen = set()
    kinds = set()
    def valid(s):
        return type(s) is str and bool(s) and '\0' not in s
    for item in items:
        if valid(item):
            key = ('value',item)
            kinds.add('choice')
        elif isinstance(item,dict) and set(item)=={'text'} and valid(item['text']) and not any(c in item['text'] for c in '\r\n'):
            key = ('text',item['text'])
            kinds.add('literal')
        elif (isinstance(item,dict) and set(item)=={'match','expected'} and valid(item['expected'])
              and isinstance(item['match'],dict) and 1<=len(item['match'])<=32 and
              all(valid(k) and type(v) is str and '\0' not in v for k,v in item['match'].items())):
            key = ('match',tuple(sorted(item['match'].items())))
            kinds.add('choice')
        else:
            fail('Each value must be an exact nonempty string, {match: {column: text}, expected: string}, or {text: string}.','invalid_selection')
        if key in seen:
            fail('Duplicate requested values are not allowed.','duplicate_choice')
        seen.add(key)
    literal = kinds == {'literal'}
    if len(kinds)>1 or literal and any((choice_table,choice_column,choice_form,search_in_choice)):
        fail('Do not mix literal list input and existing choices; literal input has no choice options.','invalid_selection')
    if search_in_choice and (mode=='remove' or not items or literal or
                             any(isinstance(i,str) and not choice_column for i in items)):
        fail('search_in_choice requires match or choice_column for each selected value; not removal or literal input.','invalid_selection')
    return dict(values=items,mode=mode,choice_table=choice_table,choice_column=choice_column,
                choice_form=choice_form,search_in_choice=search_in_choice,max_rows=max_rows,timeout=timeout)


def public_error(arguments):
    try:
        options(**{k:v for k,v in arguments.items() if k in (
            'values','mode','choice_table','choice_column','choice_form','search_in_choice','max_rows','timeout')})
    except (B.Failure,TypeError) as exc:
        return dict(ok=False,**B.error(exc))


def label(item):
    return item if isinstance(item,str) else item.get('expected',item.get('text'))


def desired(before, labels, mode):
    result = Counter(before)
    if mode=='replace':
        return Counter(labels)
    for v in labels:
        if mode=='add':
            result[v] = max(1,result[v])
        else:
            result.pop(v,None)
    return result


def unique(objects, name, cls):
    hits = [o for o in objects if o.get('class')==cls and o.get('name')==name and o.get('handle')]
    if len(hits)!=1:
        fail('The expected editor control is missing or ambiguous: '+name)
    return hits[0]


def compatible_presentation(values,presentation):
    # The proven standard list editor uses this representation. This is a
    # consistency check of a structurally read list, NEVER a parser.
    return (presentation is None and not values) or presentation=='; '.join(values)


class Frame:
    """A form opened by this operation, never an arbitrary active dialog."""
    def __init__(self, source, window, form, objects):
        self.source,self.S,self.c,self.scope = source,source.S,source.c,source.scope
        self.window,self.form,self.objects = window,form,objects
        self.pin = self.scope.pin_address(form)
        self.modified = self.S._cell_flag(self.c,self.S.G.CURRENT_MODIFIED,**P.address(form))

    def refresh(self):
        self.scope.guard()
        nodes=Scan.form_nodes(self.scope,self.window,self.form)
        self.scope.live(self.pin,roots={self.window['key']:nodes[self.window['key']]},cache=nodes)
        self.objects=[o for k,o in nodes.items() if k.startswith(self.form['key']+'.')]
        return self

    def button(self, names, *, enabled=True, table=None,refresh=True):
        if refresh:self.refresh()
        hits = [o for o in self.objects if o.get('class')=='Button' and o.get('name') in names
                and self.S._table_owner(o['key']) in (None,table and table['key'])
                and '.ContextMenu' not in o['key'] and B.owner(self.S,o['key'])==self.form['key']
                and self.S._cell_flag(self.c,self.S.G.CURRENT_VISIBLE,**P.address(o)) is True]
        if len(hits)!=1 or enabled and self.S._cell_flag(self.c,self.S.G.CURRENT_ENABLE,**P.address(hits[0])) is not True:
            fail('No unique available confirmation or editing command belongs to this selection editor.')
        return hits[0]

    def click(self, names, *, table=None,verify=None):
        b=self.button(names,table=table,refresh=False)
        def guard():
            fresh=self.button(names,table=table)
            if not same(fresh,b):
                fail('The owned editor command was replaced.','choice_window_changed')
            if verify:
                verify()
                if not same(self.button(names,table=table),b):
                    fail('The owned editor command changed during final verification.','choice_window_changed')
        with self.scope.final_guard(self.S.G.CLICK,b,guard,verified_receiver=True):
            M.pair(self.S,self.c,self.S.G.CLICK,b)

    def table(self, name=None,*,refresh=True):
        if refresh:self.refresh()
        hits = [o for o in self.objects if o.get('class')=='Table' and B.owner(self.S,o['key'])==self.form['key']
                and (name is None or o.get('name')==name)
                and self.S._cell_flag(self.c,self.S.G.CURRENT_VISIBLE,**P.address(o)) is True]
        if len(hits)!=1:
            fail('Specify choice_table for the unique candidate table.','choice_table_ambiguous')
        return hits[0]

    def close(self, parent, *, cancel=('Cancel','CancelValues','FormCancel','ФормаОтмена'), accept=None,verify=None):
        self.refresh()
        if accept is not None:
            self.click(accept,verify=verify)
        elif any(o.get('class')=='Button' and o.get('name') in cancel for o in self.objects):
            self.click(cancel,verify=self.clean)
        elif C.standard_form([self.form]) and self.modified is False:
            self.clean()
            B.require_result(self.S.tc_close_window(key=self.window['key']))
        else:
            fail('The owned editor cannot be safely canceled.')
        self.source.closed(self,parent)

    def clean(self):
        if self.modified is not False or self.S._cell_flag(self.c,self.S.G.CURRENT_MODIFIED,**P.address(self.form)) is not False:
            fail('The owned editor modification state changed; it was left open.')
        P.ensure_selection_pending(self.S,self.c,self.form)
        P.ensure_clean_form(self.S,self.c,self.form,spreadsheet=True,documents=True)
        B.ensure_pending(self.S,self.c,None)
        B.ensure_area_pending(self.S,self.c,self.form['key'])
        if self.S._check_pending_text_input(self.c):
            fail('Pending input appeared in the owned editor; it was left open.','input_pending')
        for obj in self.objects:
            if obj.get('class')=='Table' and self.S._cell_flag(self.c,self.S.G.CURRENT_MODE_IS_EDIT,**P.address(obj)) is not False:
                fail('The owned editor contains an unfinished row; it was left open.','row_edit_pending')


class FilterGuard(P.RowGuard):
    def check(self):
        self.S._cell_window(self.c,self.window)
        B.live(self.S,self.c,self.table)
        cols = Scan.standard_columns(self.S,self.c,self.table,grouped=True)
        for title,value in self.witness.items():
            if title not in cols or P.address(cols[title])!=P.address(self.columns[title]) or (
                    P.current_cell(self.S,self.c,self.table,cols[title]['name'],exact_receiver=True)!=value):
                fail('The original filter row changed.','current_row_changed')
        self.S._cell_window(self.c,self.window)


def filter_value_column(S,c,table,obj):
    from _list_settings_advanced import PREFIX
    form=S._ref_live_object(c,B.owner(S,table['key']))
    name=table.get('name','')
    return bool(form and form.get('form_name')=='DynamicListSettings' and name.startswith(PREFIX)
                and name.endswith('Отбор') and S._table_owner(obj['key'])==table['key']
                and obj.get('name')==name+'ПравоеЗначение')


def filter_guard(source, changing):
    from _list_settings_advanced import PREFIX,view_for
    from _list_settings_tree import hierarchy
    from _list_ui import UI, Frame as ListFrame
    S,c,table = source.S,source.c,source.table
    name = table['name']
    if (source.form.get('form_name')!='DynamicListSettings' or not name.startswith(PREFIX)
            or not name.endswith('Отбор') or source.obj['name']!=name+'ПравоеЗначение'):
        return None
    ui = UI(S,c,**P.address(table))
    frame = ListFrame(ui,source.window,source.form,source.scope.structure(source.form['key']))
    view = view_for(frame,name,'filters',limit=source.opts['max_rows'])
    current = {k:view.cell(view.columns[k]) or '' for k in ('field','comparison')}
    if not current['field'] or current['comparison'] not in ('В списке','In list'):
        fail('The standard filter value must use the In list comparison.','multiple_choice_unavailable')
    nodes,rows = hierarchy(view,limit=source.opts['max_rows'],keep_expanded=True)
    hits = [i for i,r in enumerate(rows) if all(r.values[k]==v for k,v in current.items())]
    if len(hits)!=1 or any(view.columns[k]['name'] in changing for k in current):
        fail('The unchanged filter field and comparison do not uniquely identify the row.','row_identity_unavailable')
    view.position(rows,hits[0])
    columns = {view.columns[k]['title']:view.columns[k] for k in current}
    witness = {view.columns[k]['title']:v for k,v in current.items()}
    source.comparison = view.columns['comparison']
    guard = FilterGuard(S,c,table,source.window['key'],columns,witness)
    guard.check()
    return guard


class Source:
    def __init__(self,S,c,scope,key,handle,opts):
        self.S,self.c,self.scope,self.opts = S,c,scope,opts
        self.target = M.Target(scope,key,handle,cls='EditField')
        self.obj,self.form,self.window = self.target.obj,self.target.form,self.target.window
        table_key=S._table_owner(key)
        self.table = S._ref_live_object(c,table_key) if table_key else None
        if table_key and (not self.table or not self.table.get('handle')):
            fail('The owning table is unavailable.','table_unavailable')
        self.row_guard = None
        self.inherited = False
        self.comparison = None
        self.read_action = None
        self.opened = None
        self.result = {}
        self.read_stamp = None
        self.read_values = None
        self.current_marks = False
        self.owned_row_edit = False
        self.target.flags(writable=True,group_readonly=False)
        S._cell_ready(c,key,handle)
        if self.obj.get('type')!='InputField':
            fail('Select values requires a list-valued input field.','unsupported_element_type')

    def call(self,action,obj=None,**kw):
        if action in ('clear','choose_from_drop_list','input_text'):
            self.check(focus=True,writable=True)
        return P.call(self.S,action,obj or self.obj,**kw)

    def mode(self):
        return self.S._cell_flag(self.c,self.S.G.CURRENT_MODE_IS_EDIT,**P.address(self.table))

    def pending(self):
        S,c = self.S,self.c
        problem = S._check_pending_text_input(c)
        if problem:
            B.require_result(problem)
        B.ensure_pending(S,c,None)
        B.ensure_area_pending(S,c,self.form['key'])

    def prepare(self, guard=None):
        P.ensure_selection_pending(self.S,self.c,self.form)
        self.pending()
        if self.table:
            inherited = guard or P.ROW.get()
            recorded=P.REPLAY_ROW.get()
            if inherited is None and recorded is not None:
                if recorded.c is not self.c or recorded.table['key']!=self.table['key']:
                    fail('The recorded row guard belongs to another table.','current_row_changed')
                guard=inherited=recorded
            if inherited is not None and inherited.c is self.c and inherited.table['key']==self.table['key']:
                inherited.check()
                if guard is not None:
                    if self.mode() is not False:
                        fail('Finish the existing row editor before standalone selection.','row_edit_pending')
                    P.ensure_clean_form(self.S,self.c,self.form,spreadsheet=True,documents=True)
                self.row_guard = inherited
                self.inherited = guard is None
                if isinstance(inherited,FilterGuard):
                    self.comparison=next((col for col in inherited.columns.values() if col['name'].endswith('ВидСравнения')),None)
            else:
                if self.mode() is not False:
                    fail('Finish the existing row editor before selecting values.','row_edit_pending')
                P.ensure_clean_form(self.S,self.c,self.form,spreadsheet=True,documents=True)
                self.row_guard = filter_guard(self,{self.obj['name']})
                if self.row_guard is None:
                    P.require_column(self.S,self.table,self.obj)
                    self.row_guard = P.current_guard(self.S,self.c,self.table,self.window['key'],self.opts['max_rows'],{self.obj['name']},bounded=True)
            P.capture_row(self.row_guard)
            self.focus()
        else:
            P.ensure_clean_form(self.S,self.c,self.form,spreadsheet=True,documents=True)
            self.focus()

    def check(self,*,focus=False,edit=True,writable=False):
        nodes=Scan.pinned(self.scope,self.target)
        if writable:
            self.target.flags(writable=True,refresh=False,group_readonly=False)
        error=self.S._table_page_error(self.c,self.obj['key'],strict=True,objects=nodes)
        if error:
            B.require_result(error)
        self.pending()
        if self.row_guard:
            self.row_guard.check()
        if self.table and edit and self.mode() is not True:
            fail('The owned row editor is no longer active.','row_edit_interrupted')
        if focus:
            key = (self.call('get_current_item',self.table).get('item',[]) if self.table else
                   [{'key':self.S._input_current(self.c,self.form)}])
            if [o.get('key') for o in key]!=[self.obj['key']]:
                fail('The source list editor is not current.','editor_unavailable')

    def snapshot_windows(self):
        roots = P.open_windows(self.S,self.c)
        self.scope.observe_structure(roots.values(),recursive=False)
        return roots

    def appeared(self,before,parent_window,parent_form,*,sent):
        roots = self.snapshot_windows()
        active = self.scope.active()
        key = active['key']
        if same(active,parent_window) and unchanged_windows(before,roots):
            return None
        if not sent:
            fail('A window appeared before the expected opening action was sent.','choice_window_changed')
        if (key in before or not unchanged_windows(before,roots,opened=(key,))):
            fail('An unrelated window opened. Inspect it before continuing.','choice_window_changed')
        if not any(same(o,parent_form) for o in self.scope.forms_of(parent_window)):
            fail('The source form changed while opening the selection editor.','choice_window_changed')
        forms = self.scope.forms_of(active)
        if len(forms)!=1 or forms[0].get('class')!='ManagedForm' or forms[0].get('form_name') in (None,'MessageBox','ErrorWindow'):
            fail('An unexpected selection dialog opened.','choice_window_unconfirmed')
        form = forms[0]
        objects = self.scope.structure(form['key'])
        for obj in (active,form,*objects):
            if obj.get('handle'):
                self.scope.step_proofs[(obj['key'],obj['handle'])]=self.scope.revision(obj['key'])
        self.opened = Frame(self,active,form,objects)
        self.opened.before=before
        return self.opened

    def issue(self,guid,obj,operation):
        sent=[]
        def observe(client,actual,key,kind):
            if client is self.c and actual==guid and key==obj['key']:
                sent.append(kind)
        with self.scope.observe_sends(observe):
            try:
                operation()
            except Exception as exc:
                return bool(sent),self.accepted_pair(sent),exc
        return bool(sent),self.accepted_pair(sent),None

    def accepted_pair(self,sent):
        return 'action' in sent and 'commit' in sent and safe(self.c)

    def open(self,action,obj=None,parent=None):
        parent_window,parent_form = (parent.window,parent.form) if parent else (self.window,self.form)
        if parent:
            parent.refresh()
        else:
            self.check(focus=True)
        before = self.snapshot_windows()
        guid={'open_field':self.S.G.OPEN_FIELD,'start_choosing':self.S.G.START_CHOOSING,
              'open_drop_list':self.S.G.OPEN_DROP_LIST,'click':self.S.G.CLICK}[action]
        def operation():
            if action=='open_field':
                with self.scope.final_guard(self.S.G.OPEN_FIELD,self.obj,lambda:self.check(focus=True,writable=True),verified_receiver=True):
                    M.pair(self.S,self.c,self.S.G.OPEN_FIELD,self.obj)
            elif action=='start_choosing':
                with self.scope.final_guard(self.S.G.START_CHOOSING,self.obj,lambda:self.check(focus=True,writable=True),verified_receiver=True):
                    M.pair(self.S,self.c,self.S.G.START_CHOOSING,self.obj)
            else:
                self.call(action,obj)
        sent,accepted,exc=self.issue(guid,obj or self.obj,operation)
        if exc:
            if not safe(self.c) or not sent:
                raise exc
            if not accepted and isinstance(exc,tc1c.OperationError) and exc.key==(obj or self.obj)['key'] and exc.status in (8,10,11,12,13,17):
                # A definite refusal may justify another supported opener,
                # never ownership of a window that appeared during refusal.
                self.appeared(before,parent_window,parent_form,sent=False)
                return None
            raise exc
        return self.appeared(before,parent_window,parent_form,sent=accepted)

    def focus(self):
        self.target.flags(writable=True,group_readonly=False)
        if self.row_guard:
            self.row_guard.check()
        current = (self.S._input_current(self.c,self.form) if not self.table else
                   next(iter(self.call('get_current_item',self.table).get('item',[])),{}).get('key'))
        if current!=self.obj['key']:
            before = self.snapshot_windows()
            sent,accepted,error=self.issue(self.S.G.ACTIVATE,self.obj,lambda:self.call('activate'))
            if error and (not accepted or not self.focus_refusal(error)):
                raise error
            opened = self.appeared(before,self.window,self.form,sent=accepted)
            if opened:
                self.opened = opened
                return
            if error:
                raise error
        if self.table and self.mode() is False:
            before = self.snapshot_windows()
            sent,accepted,error=self.issue(self.S.G.CHANGE_ROW,self.table,lambda:self.call('change_row',self.table))
            if error and (not accepted or not self.focus_refusal(error)):
                raise error
            if self.appeared(before,self.window,self.form,sent=accepted):
                return
            if error:raise error
            if accepted and self.mode() is True:
                self.owned_row_edit = True
        self.check(focus=True)

    @staticmethod
    def focus_refusal(error):
        return isinstance(error,B.Failure) and error.code in ('column_focus_redirected','current_column_unavailable',
            'editor_unavailable','row_edit_refused','focus_not_confirmed','target_not_interactive')

    def closed(self,child,parent):
        roots = self.snapshot_windows()
        if child.window['key'] in roots or not unchanged_windows(child.before,roots):
            fail('The owned selection editor did not close with its original windows intact.','choice_not_completed')
        if parent:
            parent.refresh()
            self.opened = parent
        else:
            self.opened = None
            self.check(focus=True)

    def presentation(self):
        if self.table:
            return P.current_cell(self.S,self.c,self.table,self.obj['name'],raw_value=True,exact_receiver=True)
        if self.current_marks:
            # BSP GetDataPresentation may be shortened with an ellipsis,
            # while GetDisplayedText contains the actual joined list.
            return B.read_property(self.S,self.c,self.obj,'text')
        return B.read_property(self.S,self.c,self.obj,'presentation')

    def current_editor(self):
        if self.opened:
            frame = self.opened
        else:
            self.check(focus=True)
            frame = self.open(self.read_action or 'open_field')
            if frame is None and self.read_action is None:
                if self.call('drop_list_is_open').get('open') is True:
                    self.close_drop()
                frame = self.open('start_choosing')
                if frame:
                    self.read_action='start_choosing'
            elif frame:
                self.read_action=self.read_action or 'open_field'
        if frame is not None and frame.form.get('form_name') in MARK_FORMS:
            editor=CurrentMarks(frame,self.opts)
            self.current_marks=True
            return editor
        if frame is None or frame.form.get('form_name')!='ValueListForm':
            fail('The current separate values cannot be established through a standard ValueList editor.',
                 'multiple_choice_unavailable' if frame is None else 'selection_values_unverifiable')
        return ListEditor(frame,self.opts['max_rows'])

    def read(self):
        before = self.presentation() if not self.opened else None
        display_before = None
        if not self.table and not self.opened and not self.current_marks:
            try:display_before=B.read_property(self.S,self.c,self.obj,'text')
            except B.Failure as exc:
                if exc.code not in ('unsupported_receiver','unsupported_element_type','value_unavailable'):raise
        editor = self.current_editor()
        result = editor.ordered() if isinstance(editor,CurrentMarks) else editor.read()
        editor.frame.close(None,cancel=editor.cancel)
        after = self.presentation()
        if isinstance(editor,CurrentMarks) and display_before is not None:before=display_before
        if before is not None and after!=before:
            fail('Reading the current list changed the source presentation.')
        if not compatible_presentation(result,after):
            fail('The accepted presentation disagrees with the separate values of the standard editor.')
        accepted=(B.read_property(self.S,self.c,self.obj,'presentation') if self.current_marks and not self.table else after)
        P.remember_clean_list(self.S,self.c,self.obj,accepted,result)
        self.read_stamp=(self.scope.sent,after)
        self.read_values=result
        return result

    def expect(self,values,*,fresh=False):
        # A proof is reusable only within this operation and with no
        # intervening native UI effect. Never reuse it across a picker action.
        if not fresh and self.read_stamp is not None and self.read_stamp[0]==self.scope.sent:
            self.check(focus=True)
            actual=self.read_values if self.read_stamp[1]==self.presentation() else self.read()
        else:
            actual=self.read()
        self.result['values_after'] = actual
        if Counter(actual)!=Counter(values):
            fail('The accepted list differs from the expected separate values.','selection_mode_mismatch')
        return actual

    def dropdown(self):
        frame = self.open('open_drop_list')
        if frame is not None:
            fail('An application choice editor opened instead of a drop-down.','choice_window_unconfirmed')
        opened = self.call('drop_list_is_open').get('open')
        if opened is False:
            return None
        if opened is not True:
            fail('The drop-down state is unknown.')
        return P.collection(self.S,self.c,self.obj,choices=True,exact_receiver=True)

    def close_drop(self):
        self.call('close_drop_list')
        if self.call('drop_list_is_open').get('open') is not False:
            fail('The source drop-down did not close.')

    def clear(self):
        self.call('clear')
        self.expect([])

    def finish(self,expected,*,read_only=False):
        self.check(focus=True)
        if self.table and not self.inherited:
            self.call('end_edit_row',self.table,cancel=read_only)
            self.row_guard.check()
            if self.mode() is not False:
                fail('The list row editor did not end.','row_edit_pending')
            presentation = self.presentation()
            self.focus()
            self.expect(expected,fresh=True)
            self.call('end_edit_row',self.table,cancel=True)
            self.row_guard.check()
            if self.mode() is not False or self.presentation()!=presentation:
                fail('The accepted list could not be read without changing its row editor.')
        self.result['presentation'] = self.presentation()
        if not self.table:
            from _action_observation import written_value
            prop = 'text' if self.current_marks else 'presentation'
            written_value(self.c, 'select_values', self.obj, **{prop: self.result['presentation']})


class ListEditor:
    def __init__(self,frame,limit,*,custom=False):
        self.frame,self.limit = frame,limit
        self.custom=custom
        frame.refresh()
        self.table = frame.table(None if custom else 'ValueList',refresh=False)
        if custom:
            columns=[o for o in Scan.standard_columns(frame.S,frame.c,self.table,grouped=True).values()
                     if frame.S._cell_flag(frame.c,frame.S.G.CURRENT_VISIBLE,**P.address(o)) is True]
            if len(columns)!=1 or columns[0].get('type') not in ('InputField','LabelField'):
                fail('The explicitly named list editor has no unique value column.')
            self.col=columns[0]
        else:
            self.col = unique(frame.objects,'Value','EditField')
        if (frame.S._table_owner(self.col['key'])!=self.table['key']
                or frame.S._cell_flag(frame.c,frame.S.G.CURRENT_VISIBLE,**P.address(self.col)) is not True):
            fail('The standard list value column is not owned by its table.')
        self.title = self.col['title']
        self.accept=('OK','AcceptValues','ФормаВыбрать','FormSelect') if custom else ('OK',)
        self.cancel=('Cancel','CancelValues','ФормаОтмена','FormCancel') if custom else ('Cancel',)
        self.pickup=(('PickMore',) if any(o.get('name')=='PickMore' for o in frame.objects) else
                     (self.table['name']+'Подбор',self.table['name']+'PickUp')) if custom else ('Assortment',)
        self.remove=('Delete',self.table['name']+'Удалить',self.table['name']+'Delete') if custom else ('Delete',)
        self.accept_button=frame.button(self.accept,refresh=False)
        self.cancel_button=frame.button(self.cancel,refresh=False)
        self.accept=(self.accept_button['name'],)
        self.cancel=(self.cancel_button['name'],)
        self.pickup_button=None

    def pickup_target(self):
        button=self.frame.button(self.pickup,table=self.table)
        if self.pickup_button is not None and not same(button,self.pickup_button):
            fail('The original pickup command changed.','choice_window_changed')
        self.pickup_button=button
        return button

    def check_accept(self):
        if not same(self.frame.button(self.accept),self.accept_button):
            fail('The original list acceptance command changed.','choice_window_changed')

    def evidence(self):
        self.reader,self.range = Scan.read(self.frame.S,self.frame.c,self.table,self.limit,
                                           grouped=True,flat=not self.custom,anchors=[self.title])
        return self.range

    def read(self):
        return [r[self.title] for r in self.evidence().rows]

    def accept_values(self,parent,expected):
        # Reuse only a completed observation of this exact recipient; the
        # confirmation itself must still see its pinned clean table.
        if Counter(self.read())!=Counter(expected):
            fail('The list recipient differs from the expected values.')
        def verify():
            self.reader.guard()
            self.check_accept()
        self.frame.close(parent,accept=self.accept,verify=verify)

    def delete(self,values,expected,*,literal=False,on_value=None,source_presentation=_UNOBSERVED):
        # The current view is a selected-value editor, not a catalog list.
        initial=self.evidence()
        contents=[r[self.title] for r in initial.rows]
        if Counter(contents)!=expected or source_presentation is not _UNOBSERVED and not compatible_presentation(contents,source_presentation):
            fail('The selected-value list changed before deletion.')
        for value in values:
            if on_value:on_value(value)
            matches=[r for r in initial.rows if r[self.title]==value]
            if not matches or not literal and (len(matches)!=1 or not P.distinctive(initial.rows,matches[0],initial.columns,literal=True)):
                fail('A requested removal is not uniquely identifiable.','row_identity_unavailable')
            if literal:self.reader.position_index(initial,initial.rows.index(matches[0]))
            else:self.reader.position(initial,matches[0])
            self.frame.button(self.remove,table=self.table)
        for value in values:
            if on_value:on_value(value)
            rows = self.evidence()
            matches = [r for r in rows.rows if r[self.title]==value]
            if Counter(r[self.title] for r in rows.rows)!=expected or not matches or not literal and len(matches)!=1:
                fail('The selected value to delete is no longer uniquely identifiable.')
            if literal:self.reader.position_index(rows,rows.rows.index(matches[0]))
            else:self.reader.position(rows,matches[0])
            def verify():
                self.reader.guard()
                selected=self.reader.selected()
                if len(selected)!=1 or self.reader.normalize(self.reader.bind(selected[0]))!=matches[0]:
                    fail('The row to remove changed before Delete.','choice_changed')
            self.frame.click(self.remove,table=self.table,verify=verify)
            expected[value]-=1
            expected+=Counter()
            if Counter(self.read())!=expected:
                fail('The list editor deleted an unexpected value.')
        return expected


class Marks:
    def __init__(self,frame,opts):
        self.frame,self.opts=frame,opts
        frame.refresh()
        self.table=frame.table(opts['choice_table'],refresh=False)
        cols=[o for o in Scan.standard_columns(frame.S,frame.c,self.table,grouped=True).values()
              if frame.S._cell_flag(frame.c,frame.S.G.CURRENT_VISIBLE,**P.address(o)) is True]
        marks=[o for o in cols if o.get('type')=='CheckBoxField']
        values=[o for o in cols if o.get('type') in ('InputField','LabelField') and o.get('name') in
                ('Value','ItemValue','Значение','Представление','Presentation',self.table['name']+'Значение')]
        if not values:
            values=[o for o in cols if o.get('type') in ('InputField','LabelField')]
        if len(marks)!=1 or len(values)!=1:
            fail('The choice form has no unique linked value and checkbox columns.')
        self.mark,self.value=marks[0],values[0]
        self.m,self.v=self.mark['title'],self.value['title']
        self.accept=('OK','AcceptValues','ФормаВыбрать','FormSelect','Выбрать','Select','КомандаОК')
        self.accept_button=frame.button(self.accept,refresh=False)
        self.cancel_button=frame.button(('Cancel','CancelValues','FormCancel','ФормаОтмена'),refresh=False)
        self.accept=(self.accept_button['name'],)
        self.cancel=(self.cancel_button['name'],)

    def read(self):
        self.reader,self.range=Scan.read(self.frame.S,self.frame.c,self.table,self.opts['max_rows'],grouped=True)
        self.rows=self.range.rows
        self.immutable={k:o for k,o in self.range.columns.items() if k!=self.m}
        for row in self.rows:
            if self.m not in row or self.v not in row:
                fail('The complete checkbox/value row is unavailable.')
            B.checkbox_state(row[self.m])
        return Counter(row[self.v] for row in self.rows if B.checkbox_state(row[self.m]))

    def identity(self,row):
        return P.signature({k:v for k,v in row.items() if k!=self.m})

    def plan(self,workflow,before):
        if self.read()!=Counter(before):
            fail('The checkbox candidates do not account for the complete current list.')
        evidence=C.ChoiceRange(self.reader,self.range,'selectable_rows',{},None,None)
        candidates=[]
        wanted=set()
        for index,item in enumerate(self.opts['values']):
            workflow.index=index
            criteria=workflow.criteria(item)
            # A bare value refers to the proven value column, not the mark.
            if criteria['match'] is None and not criteria['choice_column']:
                criteria['choice_column']=self.v
            row=evidence.match(criteria)
            signature=self.identity(row)
            if signature in wanted or row[self.v]!=label(item):
                fail('The target row is duplicated or its accepted label is not established.','ambiguous_choice')
            wanted.add(signature)
            candidates.append(Candidate(item,row,label(item),criteria,
                                        search=evidence.report(1) if criteria['search_in_choice'] else None))
        if len({c.accepted for c in candidates})!=len(candidates):
            fail('Different candidate records would have indistinguishable accepted presentations.','duplicate_choice')
        if any(sum(r[self.v]==c.accepted for r in self.rows)>1 for c in candidates):
            fail('A current value cannot be attributed to one checkbox candidate.','selection_identity_unavailable')
        if self.opts['mode']!='replace':
            labels=Counter(r[self.v] for r in self.rows)
            if any(labels[v]>1 for v in before):
                fail('A retained current value cannot be attributed to a unique checkbox record.','selection_identity_unavailable')
        state=self.mark_state()
        changes=[]
        for r in self.rows:
            key=self.identity(r)
            old=B.checkbox_state(r[self.m])
            new = key in wanted if self.opts['mode']=='replace' else old or key in wanted if self.opts['mode']=='add' else old and key not in wanted
            if new!=old:
                if not P.distinctive(self.rows,r,self.immutable,literal=True):
                    fail('A changed checkbox row has no unique unchanged locator.','row_identity_unavailable')
                changes.append((key,new))
        target=desired(before,[r.accepted for r in candidates],self.opts['mode'])
        return candidates,state,changes,target

    def signature(self):
        def relative(obj):
            return (obj['key'][len(self.frame.form['key']):],obj.get('class'),obj.get('type'),obj.get('name'),obj.get('title'))
        if not same(self.frame.button(self.accept),self.accept_button) or not same(
                self.frame.button(self.cancel),self.cancel_button):
            fail('The original checkbox editor commands changed.','choice_window_changed')
        return (self.frame.form['form_name'],relative(self.table),relative(self.mark),relative(self.value),
                tuple(sorted((title,relative(col)) for title,col in self.range.columns.items())),
                relative(self.accept_button),relative(self.cancel_button),self.range.mode)

    def mark_state(self):
        return Counter((self.identity(r),B.checkbox_state(r[self.m])) for r in self.rows)

    def focus_mark(self,row):
        S,c=self.frame.S,self.frame.c
        self.reader.position(self.range,row,titles=self.immutable)
        self.frame.refresh()
        S._cell_ready(c,**P.address(self.mark))
        current=lambda:[o.get('key') for o in P.call(S,'get_current_item',self.table).get('item',[])]
        if current()!=[self.mark['key']]:
            P.call(S,'activate',self.mark)
        self.reader.guard()
        selected=self.reader.selected()
        # BSP places the checkbox and its value in a single visual column.
        # Even a successful activation of the checkbox is reported as the
        # value member by GET_CURRENT_ITEM (confirmed on 8.3.27). Only the
        # independently bound standard list row permits the addressed mark.
        allowed=([self.mark['key']],[self.value['key']]) if isinstance(self,CurrentMarks) else ([self.mark['key']],)
        if current() not in allowed or len(selected)!=1 or self.reader.normalize(self.reader.bind(selected[0]))!=row:
            fail('The marked column or its original row did not become current.','choice_changed')

    def confirmed_marks(self,original,state):
        marked=self.read()
        if Counter(self.identity(r) for r in self.rows)!=original or self.mark_state()!=state:
            fail('The candidate rows or their check states changed.','choice_changed')
        return marked

    def prepare(self,workflow,before,*,recheck=True):
        prepared=self.plan(workflow,before)
        _,state,changes,_=prepared
        original=Counter(self.identity(r) for r in self.rows)
        # A disabled/noncurrent checkbox is a preflight refusal, not an
        # excuse to leave an earlier mark changed.
        for identity,_ in changes:
            self.focus_mark(next(r for r in self.rows if self.identity(r)==identity))
        if recheck:
            self.confirmed_marks(original,state)
        else:
            # Reopening has already established a fresh complete state.
            # Every changed row was then checked in its real position;
            # check it again just before its own mutation. Another full
            # double traversal here adds no target proof. The complete
            # immutable-row/mark multiset is still required in the OK guard.
            self.reader.guard()
        return prepared

    def apply(self,workflow,before,*,prepared=None,draft_changed=False):
        candidates,state,changes,target=prepared if prepared is not None else self.plan(workflow,before)
        state=state.copy()
        if not changes and not draft_changed:
            self.frame.close(None,cancel=self.cancel)
            workflow.source.expect(target,fresh=True)
            return candidates,target
        original=Counter(self.identity(r) for r in self.rows)
        for identity,checked in changes:
            # All rows and availability were proved in prepare(). Before
            # each individual mark, bind its unchanged identity and old
            # check state again. A full traversal of every other row after
            # each checkbox would be quadratic; the final exact state
            # witness before OK detects any unexpected additional change.
            rows=[r for r in self.rows if self.identity(r)==identity]
            if len(rows)!=1:
                fail('The candidate rows or their check states changed during selection.','choice_changed')
            self.focus_mark(rows[0])
            mark_row = {k:v for k,v in rows[0].items() if k!=self.m}
            token = M.MARK_ROW.set((self.table,self.mark,self.value,mark_row)) if isinstance(self,CurrentMarks) else None
            try:
                with workflow.mutation():
                    P.call(self.frame.S,'set_check',self.mark,checked=checked)
            finally:
                if token is not None:M.MARK_ROW.reset(token)
            modified=self.frame.S._cell_flag(self.frame.c,self.frame.S.G.CURRENT_MODIFIED,**P.address(self.frame.form))
            if type(modified) is not bool:
                fail('The checkbox editor modification state is unavailable.')
            self.reader.modified=modified
            self.reader.guard()
            selected=self.reader.selected()
            if len(selected)!=1:
                fail('The changed checkbox row is no longer isolated.','choice_changed')
            actual=self.reader.normalize(self.reader.bind(selected[0]))
            if self.identity(actual)!=identity or B.checkbox_state(actual[self.m])!=checked:
                fail('The requested checkbox state was not accepted.','choice_changed')
            state[identity,not checked]-=1
            state+=Counter()
            state[identity,checked]+=1
        def verify():
            if self.confirmed_marks(original,state)!=target:
                fail('The final marks changed before confirmation.','choice_changed')
            if not same(self.frame.button(self.accept),self.accept_button):
                fail('The original checkbox confirmation changed.','choice_window_changed')
        with workflow.mutation():
            self.frame.close(None,accept=self.accept,verify=verify)
        workflow.source.expect(target,fresh=True)
        return candidates,target


class CurrentMarks(Marks):
    """The unrestricted BSP list editor accounts for ALL accepted values.

    A restricted list of candidates is not a current-list witness, even when
    its display happens to agree with the field's joined presentation.
    """
    def __init__(self,frame,opts):
        if frame.form.get('form_name') not in MARK_FORMS:
            fail('The current marks editor is not the standard BSP form.')
        if opts.get('choice_table') not in (None,'Список') or opts.get('choice_form') not in (None,frame.form.get('form_name')):
            fail('The requested choice surface does not match the proved current BSP list.')
        super().__init__(frame,dict(opts,choice_table='Список'))
        if (self.table.get('name')!='Список' or self.mark.get('name')!='СписокПометка' or
                self.value.get('name')!='СписокЗначение' or self.accept!=('КомандаОК',) or self.cancel!=('ФормаОтмена',)):
            fail('The standard BSP current list controls could not be confirmed.')
        self.unrestricted()

    def unrestricted(self):
        frame=self.frame
        frame.refresh()
        if frame.S._cell_flag(frame.c,frame.S.G.CURRENT_READONLY,**P.address(self.value)) is not False:
            fail('The restricted or unknown BSP choice does not prove the entire current list.')
        for name in ('СписокДобавлениеУдаление','СписокСортировка','СписокПеремещение'):
            obj=unique(frame.objects,name,'Group')
            if frame.S._cell_flag(frame.c,frame.S.G.CURRENT_VISIBLE,**P.address(obj)) is not True:
                fail('The unrestricted BSP list mode could not be confirmed.')
        if C.status(frame.S,frame.c,self.table,frame.form)!=[]:
            fail('The current BSP value list is filtered or its full search state is unknown.')

    def read(self):
        self.unrestricted()
        result=super().read()
        if C.status(self.frame.S,self.frame.c,self.table,self.frame.form)!=[]:
            fail('The current BSP value list search state changed during reading.')
        return result

    def ordered(self):
        self.read()
        return [r[self.v] for r in self.rows if B.checkbox_state(r[self.m])]

    def pickup(self):
        return self.frame.button(('СписокПодбор',),table=self.table)


def exact_item(items,value,*,missing=False):
    matches = [i for i in items if value in (i['text'],i['presentation'])]
    if len(matches)>1:
        fail('Several choices have the exact requested text.','ambiguous_choice')
    if not matches:
        if missing:
            return None
        fail('The requested value is absent from the choice list.','choice_not_found')
    item = matches[0]
    if any(i is not item and item['text'].casefold() in (i['text'].casefold(),i['presentation'].casefold()) for i in items):
        fail('The native choice argument is ambiguous.','ambiguous_choice')
    return item


def presentation_item(items,value):
    matches=[i for i in items if i['presentation']==value]
    if len(matches)>1:
        fail('Several native choices have the same accepted presentation.','selection_identity_unavailable')
    return exact_item(items,matches[0]['text']) if matches else None


@dataclass
class Candidate:
    item: object
    row: dict
    accepted: str
    criteria: dict
    baseline: list | None = None
    surface: tuple | None = None
    search: dict | None = None


def picker_signature(frame,table,evidence,button,parent):
    """Portable roles across freshly owned instances, never window UUIDs."""
    def relative(f,o):
        return (o['key'][len(f.form['key']):],o.get('class'),o.get('type'),o.get('name'),o.get('title'))
    columns=tuple(sorted((title,relative(frame,col)) for title,col in evidence.columns.items()))
    outer=(parent.frame.form['form_name'],relative(parent.frame,parent.table),
           relative(parent.frame,parent.col),relative(parent.frame,parent.pickup_button),
           relative(parent.frame,parent.accept_button),relative(parent.frame,parent.cancel_button)) if parent else None
    return (frame.form['form_name'],relative(frame,table),columns,relative(frame,button),evidence.mode,outer)


class Workflow:
    def __init__(self,S,c,scope,key,handle,opts):
        self.S,self.c,self.scope,self.opts = S,c,scope,opts
        self.result = dict(ok=False,mode=opts['mode'],values_before=None,values_after=None,
                           verified=False,changed=None,completed=0,selection_sent=False,changes_started=False,
                           results=[dict(index=i,status='not_executed',requested=v) for i,v in enumerate(opts['values'])])
        self.source = None
        self.key,self.handle = key,handle
        self.stage = 'check_target'
        self.mutating = False
        self.index=None

    def observed_ui(self,client,guid,key,kind):
        if client is self.c:self.result['changes_started']=True

    def sent(self,client,guid,key,kind):
        G=self.S.G
        if self.mutating and client is self.c and guid in (
                G.CLICK,G.CHOOSE_ROW,G.CHOOSE_FROM_DROP_LIST,G.CLEAR,G.INPUT_TEXT,G.SET_CHECK,G.DELETE_ROW,G.END_EDIT_ROW):
            self.result['changes_started']=True
            self.result['selection_sent']=True
            self.result['values_after']=None

    def mutation(self):
        self.mutating=True
        return observe_sends(self.c,self.sent)

    def criteria(self,item):
        return dict(value=item if isinstance(item,str) else None,
                    match=item['match'] if isinstance(item,dict) else None,
                    choice_column=self.opts['choice_column'] if isinstance(item,str) else None,
                    search_in_choice=self.opts['search_in_choice'],max_rows=self.opts['max_rows'])

    def candidate(self,item,evidence,surface=None):
        self.index=self.opts['values'].index(item)
        criteria = self.criteria(item)
        row = evidence.match(criteria)
        if not P.distinctive(evidence.evidence.rows,row,evidence.evidence.columns,literal=True):
            fail('The candidate has no unique literal positioning criteria.','row_identity_unavailable')
        # A label shared by more than one proven candidate cannot serve as
        # an independent accepted-value identity.
        return Candidate(item,row,label(item),criteria,evidence.baseline,surface,
                         evidence.report(1) if criteria['search_in_choice'] else None)

    def choose_frame(self,parent=None,*,expected=None,frame=None):
        s = self.source
        if parent:
            frame = s.open('click',parent.pickup_target(),parent.frame)
        elif frame is None:
            frame = s.open('start_choosing')
        if frame is None:
            fail('No separate choice editor opened.','choice_not_opened')
        form_name = frame.form.get('form_name')
        if not parent and self.opts['choice_form'] and form_name!=self.opts['choice_form']:
            fail('The requested choice_form did not open.','choice_window_unconfirmed')
        if not parent and (form_name=='ValueListForm' or self.opts['choice_form']==form_name and not C.standard_form([frame.form])):
            parent = ListEditor(frame,self.opts['max_rows'],custom=form_name!='ValueListForm')
            if expected is not None and Counter(parent.read())!=Counter(expected):
                fail('The assortment recipient does not contain the independently observed current list.')
            frame = s.open('click',parent.pickup_target(),parent.frame)
            if frame is None:
                fail('The standard list assortment editor did not open.','choice_not_opened')
        if not C.standard_form([frame.form]):
            fail('The candidate editor is not a verified standard choice form.','choice_window_unconfirmed')
        return frame,parent

    def catalog(self,items,before,initial=None):
        """Resolve every target before changing the selected-value recipient."""
        s = self.source
        searched = self.opts['search_in_choice']
        resolved = []
        baseline = None
        surface=None
        for batch in ([i] for i in items) if searched else [items]:
            self.index=self.opts['values'].index(batch[0]) if searched else None
            frame,parent = self.choose_frame(expected=before,frame=initial)
            initial=None
            table = frame.table(self.opts['choice_table'])
            button=C.select_button(self.S,self.c,frame.objects,frame.form,enabled=False)
            evidence = C.read(self.S,self.c,table,frame.form,self.criteria(batch[0]),baseline=baseline,
                              expected_baseline=searched and bool(resolved))
            if evidence.evidence.mode!='multiple' and (not parent or len(batch)>1):
                fail('The opened chooser did not prove multiple-row selection.','multiple_choice_unavailable')
            signature=picker_signature(frame,table,evidence.evidence,button,parent)
            if surface is not None and signature!=surface:
                fail('The independently opened choice has a different form, table, role or selection mode.','choice_window_changed')
            surface=signature
            candidates=[self.candidate(i,evidence,signature) for i in batch]
            # Establish actual navigation/selection and command availability
            # BEFORE clearing or otherwise modifying the original list.
            self.accumulate(evidence,candidates)
            if not same(C.select_button(self.S,self.c,frame.refresh().objects,frame.form),button):
                fail('The resolved candidates have no available confirmation.','choice_window_unconfirmed')
            resolved.extend(candidates)
            baseline = evidence.baseline
            frame.close(parent.frame if parent else None)
            if parent:
                if Counter(parent.read())!=Counter(before):
                    fail('The recipient list changed during preflight.')
                parent.frame.close(None,cancel=parent.cancel)
            # No recipient command has been sent. Recheck the full source
            # once, after *all* candidates were resolved, before application.
            # Source.closed already verifies the exact returning source.
        if len({P.signature(r.row) for r in resolved})!=len(resolved) or len({r.accepted for r in resolved})!=len(resolved):
            fail('Several requests resolve to the same row or indistinguishable accepted labels.','duplicate_choice')
        return resolved

    def accumulate(self,evidence,candidates):
        reader,rows = evidence.reader,evidence.evidence.rows
        wanted = sorted((rows.index(r.row),r.row) for r in candidates)
        if len(wanted)>1 and evidence.evidence.mode!='multiple':
            fail('The candidate table does not support accumulating these choices.','selection_mode_mismatch')
        first = reader.first()
        normalized = lambda vals:[reader.normalize(r) for r in vals]
        if first is None or normalized([first])!=[rows[0]]:
            fail('The choice range changed before accumulating values.','choice_changed')
        selected=[]
        if wanted[0][0]==0:
            selected.append(rows[0])
            wanted=wanted[1:]
        else:
            reader.clear(first)
        for index,row in wanted:
            witness=P.distinctive(rows,row,evidence.evidence.columns,literal=True)
            if not witness:
                fail('The exact row cannot be positioned without patterns.','row_identity_unavailable')
            reader.move('current',fields=witness,toggle=True)
            selected.append(row)
            if P.multiset(normalized(reader.selected(len(selected))))!=P.multiset(selected):
                fail('The native selection does not contain exactly the intended rows.','selection_mode_mismatch')
            actual=reader.normalize(P.map_current(self.S,self.c,reader.table,evidence.evidence.columns,row,
                                                  exact_receiver=True,raw_value=True))
            if actual!=row:
                fail('The current row differs from the resolved candidate.','choice_changed')
        evidence.verify_status()
        if P.multiset(normalized(reader.selected(len(candidates))))!=P.multiset([r.row for r in candidates]):
            fail('The final choice selection changed.','choice_changed')

    def apply_catalog(self,candidates,current):
        s = self.source
        searched = self.opts['search_in_choice']
        for batch in ([i] for i in candidates) if searched else [candidates]:
            self.index=self.opts['values'].index(batch[0].item) if len(batch)==1 else None
            s.expect(current)
            frame,parent = self.choose_frame(expected=current)
            table = frame.table(self.opts['choice_table'])
            evidence = C.read(self.S,self.c,table,frame.form,batch[0].criteria,baseline=batch[0].baseline,
                              expected_baseline=searched)
            button=C.select_button(self.S,self.c,frame.objects,frame.form,enabled=False)
            signature=picker_signature(frame,table,evidence.evidence,button,parent)
            if any(r.surface!=signature for r in batch):
                fail('The reopened choice form, table, columns, confirmation or selection mode differs from preflight.',
                     'choice_window_changed')
            again = [self.candidate(r.item,evidence,signature) for r in batch]
            if [r.row for r in again]!=[r.row for r in batch] or [r.search for r in again]!=[r.search for r in batch]:
                fail('The freshly opened chooser no longer resolves the preflight candidates.','choice_changed')
            self.accumulate(evidence,again)
            def guard():
                evidence.reader.guard()
                evidence.verify_status()
                actual=P.collection(self.S,self.c,table,exact_receiver=True)
                actual=[evidence.reader.normalize(r) for r in actual]
                if P.multiset(actual)!=P.multiset([r.row for r in again]):
                    fail('The final selected rows changed before confirmation.','choice_changed')
                if not same(C.select_button(self.S,self.c,frame.refresh().objects,frame.form),button):
                    fail('The choice confirmation command changed.','choice_changed')
            with self.mutation():
                with self.scope.final_guard(self.S.G.CLICK,button,guard,verified_receiver=True):
                    M.pair(self.S,self.c,self.S.G.CLICK,button)
            expected=current+Counter(r.accepted for r in batch)
            if parent:
                roots=s.snapshot_windows()
                if frame.window['key'] in roots:
                    frame.close(parent.frame)
                else:
                    s.closed(frame,parent.frame)
                with self.mutation():
                    parent.accept_values(None,expected)
            else:
                s.closed(frame,None)
            s.expect(expected)
            current=expected
            for candidate in batch:
                self.completed(candidate.item,'applied')
        return current

    def delete(self, remove, current,*,literal=False,on_value=None):
        s=self.source
        presentation=s.presentation()
        editor=s.current_editor()
        # delete() first proves the full current list and all requested
        # removal positions, before its first Delete.
        with self.mutation():
            current=editor.delete(remove,current.copy(),literal=literal,on_value=on_value,source_presentation=presentation)
            editor.accept_values(None,current)
        s.expect(current)
        return current

    def string_type(self):
        s=self.source
        if not s.comparison:
            fail('Literal list input requires a positively identified string list editor.','multiple_choice_unavailable')
        # The native standard filter comparison list is specific to the
        # actual field type. Confirm text comparisons, not a name heuristic.
        s.call('activate',s.comparison)
        s.row_guard.check()
        s.call('open_drop_list',s.comparison)
        items=P.collection(self.S,self.c,s.comparison,choices=True,exact_receiver=True)
        s.call('close_drop_list',s.comparison)
        names={x['text'] for x in items}
        if not (names & {'Содержит','Contains'} and names & {'Начинается с','Begins with','Starts with'}
                and names & {'Подобно','Соответствует шаблону','Like'}) or names & {'В группе','In group'}:
            fail('The standard editor does not confirm string list values.','multiple_choice_unavailable')
        s.focus()

    def inline(self,items,current,target):
        s=self.source
        self.string_type()
        if current==target:
            return
        # Never reconstruct retained values from display text. They can be
        # empty or contain characters that are invalid for a new input.
        s.expect(current,fresh=True)
        mode=self.opts['mode']
        if mode=='remove':
            def index(value):self.index=next(i for i,item in enumerate(items) if label(item)==value)
            self.delete(list((current-target).elements()),current,literal=True,on_value=index)
            for item in items:self.completed(item,'applied' if current[label(item)] else 'unchanged')
            return
        if mode=='replace':
            with self.mutation():
                s.clear()
            expected=Counter()
        else:
            expected=current.copy()
        # Each separate input must cross the verified comparison column
        # boundary, otherwise a second input replaces the first.
        for value in (target-expected).elements():
            self.index=next((i for i,v in enumerate(items) if label(v)==value),None)
            with self.mutation():
                s.call('input_text',text=value,finish=True)
                s.call('activate',s.comparison)
                s.row_guard.check()
                if s.mode() is not True:
                    fail('The literal list row editor ended unexpectedly.','row_edit_interrupted')
                s.focus()
            expected[value]+=1
            s.expect(expected)
            if self.index is not None:self.completed(items[self.index],'applied')

    def completed(self,item,status='applied'):
        for result in self.result['results']:
            if result['requested']==item:
                result['status']=status
        self.result['completed']=sum(r['status'] in ('applied','unchanged') for r in self.result['results'])

    def toggle(self,item,expected):
        s=self.source
        choices=s.dropdown()
        if choices is None or exact_item(choices,item['text'])!=item:
            fail('The resolved drop-down choice changed.','choice_changed')
        with self.mutation():
            s.call('choose_from_drop_list',value=item['text'])
        if s.call('drop_list_is_open').get('open') is not False:
            fail('The drop-down did not close after selecting the value.','choice_not_completed')
        s.expect(expected,fresh=True)

    def apply_quick(self,items,quick,labels,choices,current,target,mode):
        s=self.source
        # A catalog drop-down can expose only the *current* list, not
        # possible additions. Never clear retained values and assume those
        # variant labels will still exist afterwards.
        removed=current-target
        requests_by_label={v:(self.opts['values'].index(i),i) for i,v in zip(items,labels)} if mode=='remove' else {}
        def index(value):
            self.index=requests_by_label[value][0] if value in requests_by_label else None
        def removed_confirmed(value):
            if value in requests_by_label:self.completed(requests_by_label[value][1],'applied')
        if removed:
            if any(current[v]!=1 for v in removed):
                fail('The old identical presentations cannot be individually removed. Use an exact choice-form replacement.',
                     'selection_identity_unavailable')
            deletions=[]
            for value in removed:
                index(value)
                candidate=presentation_item(choices,value) if choices is not None else None
                if candidate is None:
                    deletions.append(value)
            # Establish all deletable rows before toggling any source item.
            if deletions:
                current=self.delete(deletions,current,on_value=index)
                for value in deletions:removed_confirmed(value)
            for value in removed:
                if value in deletions:
                    continue
                index(value)
                s.expect(current)
                candidate=presentation_item(choices,value)
                current=current-Counter({value:1})
                self.toggle(candidate,current)
                removed_confirmed(value)
        for requested,item,accepted in zip(items,quick or [None]*len(items),labels):
            self.index=self.opts['values'].index(requested)
            if mode=='remove':
                if not removed[accepted]:self.completed(requested,'unchanged')
                continue
            if current[accepted]:
                self.completed(requested,'unchanged')
                continue
            if item is None:
                fail('The requested addition is not a resolved drop-down candidate.','choice_not_found')
            s.expect(current)
            current=current+Counter({accepted:1})
            self.toggle(item,current)
            self.completed(requested,'applied')
        return current

    def mark_pickup(self,picker,item,previous=None):
        """Select one previously missing reference in a nested owned chooser."""
        source=self.source
        outer=picker.frame
        frame=source.open('click',picker.pickup(),outer)
        if frame is None or not C.standard_form([frame.form]):
            fail('The standard BSP assortment chooser could not be established.','choice_window_unconfirmed')
        table=frame.table(None)
        button=C.select_button(self.S,self.c,frame.objects,frame.form,enabled=False)
        criteria=self.criteria(item)
        evidence=C.read(self.S,self.c,table,frame.form,criteria,
                        baseline=previous.baseline if previous and criteria['search_in_choice'] else None,
                        expected_baseline=bool(previous and criteria['search_in_choice']))
        signature=picker_signature(frame,table,evidence.evidence,button,None)
        candidate=self.candidate(item,evidence,signature)
        if previous is not None and (candidate.row!=previous.row or candidate.surface!=previous.surface or
                candidate.accepted!=previous.accepted or candidate.search!=previous.search):
            fail('The nested assortment candidate changed after preflight.','choice_changed')
        # A nested assortment may select one row at a time. The exact
        # independently resolved row, not an accumulated selection, is
        # the required recipient witness.
        evidence.reader.position(evidence.evidence,candidate.row)
        evidence.verify_status()
        if not same(C.select_button(self.S,self.c,frame.refresh().objects,frame.form),button):
            fail('The assortment confirmation changed.','choice_window_changed')
        if previous is None:
            frame.close(outer)
        else:
            def verify():
                evidence.reader.guard()
                chosen=evidence.reader.selected()
                if len(chosen)!=1 or evidence.reader.normalize(evidence.reader.bind(chosen[0]))!=candidate.row:
                    fail('The assortment choice changed before confirmation.','choice_changed')
                evidence.verify_status()
            with self.mutation():
                frame.close(outer,accept=(button['name'],),verify=verify)
        return candidate

    def checkbox_with_pickup(self,picker,before,missing):
        original_options=self.opts
        requested=original_options['values']
        present=[i for i in requested if i not in missing]
        picker.opts=dict(original_options,values=present)
        prepared=picker.prepare(self,before)
        signature=picker.signature();original=picker.mark_state()
        candidates={}
        for item in missing:
            c=self.mark_pickup(picker,item)
            if c.accepted!=label(item) or c.accepted in {r[picker.v] for r in picker.rows}:
                fail('The missing assortment value cannot be identified independently.','selection_identity_unavailable')
            candidates[label(item)]=c
            if picker.read()!=Counter(before) or picker.mark_state()!=original:
                fail('The current list changed while resolving new assortment candidates.','choice_changed')
        picker.frame.close(None,cancel=picker.cancel)
        self.source.expect(before,fresh=True)
        reopened=self.source.open(self.source.read_action or 'start_choosing')
        if reopened is None:fail('The original BSP list did not reopen.','choice_window_changed')
        picker=CurrentMarks(reopened,dict(original_options,values=present))
        if picker.prepare(self,before,recheck=False)!=prepared or picker.signature()!=signature or picker.mark_state()!=original:
            fail('The current BSP list changed after preflight.','choice_changed')
        self.stage='apply_values'
        marked=Counter(before)
        for item in missing:
            value=label(item)
            self.mark_pickup(picker,item,candidates[value])
            new_marked=picker.read();new_state=picker.mark_state()
            added=new_state-original
            new_rows=[r for r in picker.rows if r[picker.v]==value]
            if (original-new_state or sum(added.values())!=1 or len(new_rows)!=1 or
                    not B.checkbox_state(new_rows[0][picker.m]) or new_marked!=marked+Counter([value])):
                fail('The nested assortment did not add exactly the confirmed value.','choice_changed')
            marked,original=new_marked,new_state
        # The newly added marks have already been bound by the full chooser
        # identity; their unique resulting list presentation is now enough
        # to locate those particular draft rows. Keep the user's original
        # criteria and results for recording and reporting.
        translated=[label(i) if i in missing else i for i in requested]
        picker.opts=dict(original_options,values=translated,choice_column=None,search_in_choice=False)
        try:
            self.opts=picker.opts
            final=picker.prepare(self,list(marked.elements()),recheck=False)
            resolved,target=picker.apply(self,list(marked.elements()),prepared=final,draft_changed=True)
        finally:self.opts=original_options
        resolved=[candidates.get(label(item),candidate) for item,candidate in zip(requested,resolved)]
        return resolved,target

    def checkbox(self,frame,before):
        current_marks=self.source.current_marks is True
        cls=CurrentMarks if current_marks else Marks
        picker=cls(frame,self.opts)
        if current_marks and self.opts['mode']!='remove':
            if picker.read()!=Counter(before):
                fail('The complete current BSP value list changed before selection.')
            available={r[picker.v] for r in picker.rows}
            missing=[i for i in self.opts['values'] if label(i) not in available]
            if missing:
                return self.checkbox_with_pickup(picker,before,missing)
        prepared=picker.prepare(self,before)
        signature=picker.signature()
        candidates,_,changes,target=prepared
        # A custom OnOpen handler can change the source. Read it
        # independently after closing the initial untouched picker,
        # before any mark is changed.
        picker.frame.close(None,cancel=picker.cancel)
        self.source.expect(before,fresh=True)
        if not changes:
            return candidates,target
        reopened=self.source.open((self.source.read_action or 'start_choosing') if current_marks else 'start_choosing')
        if not reopened or reopened.form.get('form_name')!=signature[0]:
            fail('The original checkbox picker did not reopen.','choice_window_changed')
        picker=cls(reopened,self.opts)
        again=picker.prepare(self,before,recheck=False)
        if picker.signature()!=signature or again!=prepared:
            fail('The reopened checkbox candidates or initial marks changed.','choice_changed')
        self.stage='apply_values'
        return picker.apply(self,before,prepared=again)

    def run(self):
        s=self.source=Source(self.S,self.c,self.scope,self.key,self.handle,self.opts)
        s.result=self.result
        self.result['source']=P.address(s.obj)
        s.prepare()
        self.stage='read_current'
        before=s.read()
        self.result.update(values_before=before,values_after=before)
        current=Counter(before)
        items=self.opts['values']
        mode=self.opts['mode']
        self.stage='resolve_values'
        literal=bool(items and isinstance(items[0],dict) and 'text' in items[0])
        if s.current_marks is True and not literal:
            frame=s.open(s.read_action or 'start_choosing')
            if frame is None or frame.form.get('form_name') not in MARK_FORMS:
                fail('The proven BSP current-list editor did not reopen.','choice_window_changed')
            self.result['method']='checkbox_form'
            candidates,target=self.checkbox(frame,before)
            for record,candidate in zip(self.result['results'],candidates):
                record.update(self.public_candidate(candidate))
            return self.finish(before,target)
        if literal:
            labels=[label(i) for i in items]
            target=desired(before,labels,mode)
            self.result['method']='inline'
            self.inline(items,current,target)
        else:
            quick=None
            choices=None
            constrained=any(self.opts[k] for k in ('choice_table','choice_column','choice_form')) or any(isinstance(i,dict) for i in items)
            if items and not constrained:
                choices=s.dropdown()
                if choices is not None:
                    quick=[]
                    for self.index,i in enumerate(items):
                        quick.append(exact_item(choices,i,missing=True))
                    s.close_drop()
            candidates=[]
            need_form=bool(items and (constrained or mode!='remove' and (quick is None or any(x is None for x in quick))))
            initial=None
            if need_form:
                frame=s.open('start_choosing')
                if not frame or self.opts['choice_form'] and frame.form.get('form_name')!=self.opts['choice_form']:
                    fail('The explicitly requested choice form did not open.','choice_window_unconfirmed')
                mark_form=frame.form.get('form_name') in MARK_FORMS or self.opts['choice_form']==frame.form.get('form_name')
                checkboxes=[o for o in frame.objects if mark_form and o.get('type')=='CheckBoxField' and self.S._table_owner(o['key'])
                            and self.S._cell_flag(self.c,self.S.G.CURRENT_VISIBLE,**P.address(o)) is True]
                if checkboxes:
                    self.result['method']='checkbox_form'
                    candidates,target=self.checkbox(frame,before)
                    for record,candidate in zip(self.result['results'],candidates):
                        record.update(self.public_candidate(candidate))
                    return self.finish(before,target)
                initial=frame
            if need_form:
                candidates=self.catalog(items,before,initial=initial)
                labels=[r.accepted for r in candidates]
                for item,record in zip(self.result['results'],candidates):
                    item.update(self.public_candidate(record))
                quick=None
            else:
                labels=[i['presentation'] if i is not None else label(v) for i,v in zip(quick or [None]*len(items),items)]
            if len(set(labels))!=len(labels):
                fail('Several requests have the same accepted presentation.','duplicate_choice')
            for record,presentation in zip(self.result['results'],labels):
                record['presentation']=presentation
            if mode!='replace' and any(current[v]>1 for v in labels):
                fail('Identical existing presentations cannot be attributed to the requested value.','ambiguous_choice')
            if mode!='replace' and candidates and any(current[r.accepted] for r in candidates):
                fail('The already accepted presentation cannot identify the requested reference record.','selection_identity_unavailable')
            if choices and any(current[v] and sum(i['presentation']==v for i in choices)>1 for v in labels):
                fail('The accepted presentation is shared by different candidates.','selection_identity_unavailable')
            target=desired(before,labels,mode)
            self.result['method']='dropdown' if quick is not None else 'choice_form' if candidates else 'value_list'
            self.stage='apply_values'
            s.expect(current,fresh=bool(candidates or current!=target))
            if not items:
                if current:
                    with self.mutation():
                        s.clear()
            elif candidates:
                if mode=='replace':
                    if current:
                        with self.mutation():
                            s.clear()
                    current=Counter()
                if mode!='remove':
                    add=[r for r in candidates if not current[r.accepted]]
                    if add:
                        self.apply_catalog(add,current)
            elif current!=target:
                self.apply_quick(items,quick,labels,choices,current,target,mode)
        return self.finish(before,target)

    def finish(self,before,target):
        s=self.source
        items=self.opts['values']
        self.stage='verify'
        self.index=None
        actual=s.expect(target,fresh=True)
        s.finish(actual)
        for record in self.result['results']:
            record.setdefault('presentation',label(record['requested']))
            if record['status'] not in ('applied','unchanged'):
                v=record['presentation']
                changed=(Counter(before)[v]>0 if self.opts['mode']=='remove' else
                         Counter(before)[v]==0 or self.opts['mode']=='replace' and self.result['selection_sent'])
                record['status']='applied' if changed else 'unchanged'
        changed=Counter(before)!=target
        if not changed and self.result['selection_sent'] and self.opts['mode']=='replace' and any(isinstance(i,dict) and 'match' in i for i in items):
            changed=None
        self.result.update(ok=True,verified=True,verification='structured_values',changed=changed,
                           completed=len(items),values_after=actual)
        return self.result

    @staticmethod
    def public_candidate(candidate):
        result={'presentation':candidate.accepted}
        if isinstance(candidate.item,dict) and 'match' in candidate.item:
            result.update(matched_row={k:candidate.row[k] for k in candidate.item['match']},identity_verified=None)
        if candidate.search is not None:result['choice_search']=candidate.search
        return result

    def execute(self):
        token=V.ACTIVE.set(self.c)
        pending=B.STRICT_PENDING.set(True)
        try:
            with self.scope.observe_sends(self.observed_ui):
                return self.run()
        except Exception as exc:
            detail=B.error(exc)
            if isinstance(exc,TimeoutError):
                detail.update(code='selection_timeout',error='Selection timed out. Inspect the current editor and connection.')
            unknown=not safe(self.c) or self.result['selection_sent'] and self.result['values_after'] is None
            self.result.update(detail,ok=False,stage=self.stage,verified=None if unknown else False)
            if unknown:
                self.result['values_after']=None
            if self.source and safe(self.c):
                try:
                    active=self.scope.active(required=False)
                    if active and not same(active,self.source.window):
                        self.result['window']=active
                except Exception:
                    pass
            elif self.source and self.source.opened:
                self.result.update(window=P.address(self.source.opened.window),window_state_unknown=True)
            before,after=self.result['values_before'],self.result['values_after']
            if before is not None and after is not None and not unknown:
                self.result['changed']=Counter(before)!=Counter(after)
            if self.index is not None:
                self.result['stopped_at']=self.index
                item=self.result['results'][self.index]
                if item['status'] not in ('applied','unchanged'):
                    item['status']='unknown' if unknown and self.result['selection_sent'] else 'not_confirmed'
            return self.result
        finally:
            B.STRICT_PENDING.reset(pending)
            V.ACTIVE.reset(token)


def run(S,c,key,handle,**args):
    bad=public_error(args)
    if bad:
        return bad
    opts=options(**args)
    return M.composed(S,c,'select_values',dict(key=key,handle=handle,**opts),
                      lambda scope:Workflow(S,c,scope,key,handle,opts).execute(),seconds=opts['timeout'])


def verify_accepted(S,c,obj,expected,guard=None):
    """A batch's final witness must read separate values, not its joined text."""
    scope=tc1c.UI_COMPOSITION.get()
    opts=dict(max_rows=obj['select'].get('max_rows',500))
    source=Source(S,c,scope,obj['key'],obj['handle'],opts)
    mode=source.mode() if source.table else None
    original=source.presentation() if source.table else None
    # A clean final row verification opens only its own reversible editor.
    source.prepare(guard=guard)
    actual=source.read()
    if source.table and mode is False:
        source.call('end_edit_row',source.table,cancel=True)
        source.row_guard.check()
        if source.mode() is not False or source.presentation()!=original:
            fail('The list readback did not leave the accepted row unchanged.','value_not_confirmed')
    if Counter(actual)!=Counter(expected):
        fail('The accepted list changed after filling.','value_not_confirmed',values_after=actual)
    if not source.table:
        from _action_observation import written_value
        prop = 'text' if source.current_marks else 'presentation'
        written_value(c, 'set_fields', obj, **{prop: source.read_stamp[1]})
    return actual
