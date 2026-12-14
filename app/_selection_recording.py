"""Semantic replay of value and batch workflows; no recorded row/type indexes."""
import json
import re
import time
from contextlib import nullcontext

import _field_batches as B
import _value_selection as V
import _selection_proof as P

STEP = 'testpilot:selection_workflow'
TAG = 'testpilotSelection'
OUTCOMES = ('creation_form_opened', 'choice_type_required')
MINOR_ACTIONS = frozenset(('select_rows', 'execute_choice_from_menu', 'set_check', 'set_report_settings'))


def needs_row(step):
    action,path,options=step['action'],step.get('path') or '',step['options']
    return (action in ('select_value','select_values') and '.Table[' in path
            or action=='set_row_values' and options.get('conditions') is None)


def selection_workflow(S,action,options):
    return S._minor_ui.new_selection(action,options)


def relative(form, key):
    if key == form:
        return ''
    if not key.startswith(form + '.'):
        raise B.Failure('recording_incomplete', 'The selection target has no stable form locator.')
    return key[len(form):]


def minor_payload(target, action, options, **details):
    return dict(schema_version=1, action=action, form_name=target.form['form_name'],
                path=relative(target.form['key'], target.obj['key']), options=options, outcome='ok', **details)


def recorded_minor(S, c, scope, step, operation):
    """Record one intent, never the internal probes of a composed action."""
    track = getattr(c, '_track', None)
    if track is None or not S._state.get('rec_active'):
        return operation()
    _validate_minor(S, step)
    native = B.begin_record(S, c, step['action'])
    token = B._NATIVE_RECORD_OWNER.set(c)
    start = len(track)
    result = None
    try:
        try:
            result = operation()
        except Exception as exc:
            result = S._minor_ui.error(exc)
        if result.get('ok') and result.get('complete', True) and not scope.unknown and scope.pair is None:
            track[start:] = [(STEP, None, json.dumps(step, ensure_ascii=False).encode('utf-8'), 'action')]
        else:
            del track[start:]
            S._ui_operations.record_loss(scope, step['action'])
            result['recording_complete'] = False
        return result
    finally:
        B._NATIVE_RECORD_OWNER.reset(token)
        if native is not None and S._minor_ui.safe(c):
            B.finish_record(S, c, native, step['action'], result)
        elif native is not None or result is None:
            S._ui_operations.record_loss(scope, step['action'])
            if result is not None:
                result['recording_complete'] = False


_SEGMENT = re.compile(r'[A-Za-z][A-Za-z0-9_]*\[[^\[\]\r\n\x00]+\]')


def _validate_minor(S, step):
    action = step.get('action')
    if action=='set_report_settings':
        from _report_settings import validate_recorded
        validate_recorded(step)
        return
    common = {'schema_version','action','form_name','path','options','outcome'}
    expected = common | ({'mode','receiver','chain'} if action == 'execute_choice_from_menu' else set())
    path = step.get('path')
    if (action not in MINOR_ACTIONS or set(step) != expected or type(step.get('schema_version')) is not int
            or step['schema_version'] != 1 or step.get('outcome') != 'ok'
            or not isinstance(step.get('form_name'), str) or not step['form_name']
            or not isinstance(path, str) or not path.startswith('.')
            or any('.'+k+'[' in path for k in ('ManagedForm','UnmanagedForm','MainFrame','SecondaryFrame','HomePage'))
            or not isinstance(step.get('options'), dict)):
        raise B.Failure('invalid_scenario', 'Invalid recorded composed action or relative locator.')
    options = step['options']
    if action=='set_check':
        if set(options)!={'checked'} or type(options['checked']) is not bool or S._key_class(path)!='EditField':
            raise B.Failure('invalid_scenario','Invalid recorded checkbox state or locator.')
        return
    if action == 'select_rows':
        if (set(options) != {'direction','count','include_current'} or S._key_class(path) != 'Table'
                or S._minor_ui.public_error(action, options)):
            raise B.Failure('invalid_scenario', 'Invalid recorded row range.')
        return
    from _context_menu import path_parts, OWNER_CLASSES
    receiver, chain = step['receiver'], step['chain']
    try:
        parts = path_parts(options['index'])
    except Exception as exc:
        raise B.Failure('invalid_scenario', 'Invalid recorded context menu path.') from exc
    if (set(options) != {'index'} or step['mode'] != 'context_path' or not isinstance(receiver, dict)
            or set(receiver) != {'class','type'} or receiver['class'] not in OWNER_CLASSES
            or receiver['class'] != S._key_class(path) or receiver['type'] is not None and not isinstance(receiver['type'], str)
            or not isinstance(chain,list) or len(chain) != len(parts)):
        raise B.Failure('invalid_scenario', 'Invalid recorded context menu receiver or chain.')
    for i, node in enumerate(chain):
        cls = 'Button' if i == len(chain)-1 else 'Group'
        if (not isinstance(node,dict) or set(node) != {'segment','class','type'} or node['class'] != cls
                or not isinstance(node['segment'],str) or not _SEGMENT.fullmatch(node['segment'])
                or not node['segment'].startswith(cls+'[') or not isinstance(node['type'],str)
                or cls == 'Group' and node['type'] not in ('Popup','ButtonGroup')):
            raise B.Failure('invalid_scenario', 'Invalid technical context menu chain.')


def _replay_minor(S, c, step):
    _validate_minor(S, step)
    if step['action']=='set_report_settings':
        from _report_settings import replay
        return replay(S,c,step)
    window = S._cell_window(c)
    forms = [o for o in S._search_objects(c, window, strict=True)
             if o.get('class') == 'ManagedForm' and o.get('form_name') == step['form_name']]
    if len(forms) != 1:
        raise B.Failure('form_unavailable', 'The recorded source form is missing or ambiguous.')
    key = forms[0]['key'] + step['path']
    obj = S._ref_live_object(c, key)
    if not obj or not obj.get('handle') or B.owner(S,key) != forms[0]['key']:
        raise B.Failure('ref_unavailable', 'The recorded source element is unavailable.')
    if step['action'] == 'select_rows':
        if obj.get('class') != 'Table':
            raise B.Failure('invalid_scenario', 'The recorded selection target is not a table.')
        return S.tc_select_rows(key, obj['handle'], **step['options'])
    if step['action']=='set_check':
        if obj.get('type')!='CheckBoxField':
            raise B.Failure('invalid_scenario','The recorded checkbox no longer has its original field type.')
        return S.tc_set_check(key,obj['handle'],**step['options'])
    if {k:obj.get(k) for k in ('class','type')} != step['receiver']:
        raise B.Failure('recorded_menu_changed', 'The recorded context menu owner changed.')
    return S._context_menu.run(S,c,key,obj['handle'],step['options']['index'],expected_chain=step['chain'],force_owner=True)


def payload(S, c, action, args):
    import _list_settings as L
    source = args.get('key')
    if source is None and action == 'set_fields':
        entries = args.get('entries') or []
        source = next((B.plain(e).get('key') for e in entries if B.plain(e).get('key')), None)
    form = B.owner(S, source)
    obj = S._ref_live_object(c, form) if form else None
    if not obj or not obj.get('form_name'):
        raise B.Failure('recording_incomplete', 'The owning form has no stable scenario locator.')
    options = {k: v for k, v in args.items() if k not in ('key', 'handle', 'observe_changes', 'diagnostics_wait')}
    if L.enhanced(action, args):
        # Preserve the patch's omitted/null/false distinction, and never
        # persist a connection-bound revision as a future locator.
        def encode(value):
            if isinstance(value, list):
                return [encode(v) for v in value]
            if isinstance(value, dict):
                return {k: encode(v) for k, v in value.items()}
            return L.supplied(value)
        options = encode(options)
        for item in options.get('conditional_updates') or []:
            item.pop('if_match', None)
        return dict(schema_version=2, action=action, form_name=obj['form_name'], path=relative(form, source),
                    options=options)
    if action == 'set_fields':
        entries = B.bounded(args['entries'], ['key','handle','text'], allow_select=True, allow_name=True)
        options['entries'] = [
            e if 'name' in e else {**{k:v for k,v in e.items() if k not in ('key','handle')},
                                  'path': relative(form, e['key'])}
            for e in entries]
    for slot in ('cells', 'rows', 'conditions'):
        if isinstance(options.get(slot), list):
            options[slot] = [B.plain(v) for v in options[slot]]
    step=dict(action=action, form_name=obj['form_name'], path=relative(form, args['key']) if args.get('key') else None,
              options=options)
    if selection_workflow(S,action,options):
        step['schema_version']=3
    return step


def run(S, c, action, args, operation):
    import _list_settings as L
    list_workflow = L.enhanced(action, args)
    selective = action == 'clear_list_search' and args.get('search_field') is not None
    scoped = (action != 'select_value' or V.advanced(args) or args.get('data_type') or
              V.STRICT.get() or getattr(c, '_selection_type_session', None))
    original = operation
    def operation():
        sent = False
        def observe(client, guid, key, kind):
            nonlocal sent
            if client is c and S._synth_is_mutator(guid):
                sent = True
        watch = S.tc1c.COMMAND_OBSERVERS.set((*S.tc1c.COMMAND_OBSERVERS.get(), observe)) if scoped else None
        try:
            with S._refs.observation(c) if scoped and S._refs.observed(c) is None else nullcontext():
                result = original()
            if scoped:
                result.setdefault('changes_started', (False if list_workflow and action in
                    ('get_list_settings', 'get_list_settings_fields', 'get_list_search_fields') else sent))
            return result
        finally:
            if watch is not None:
                S.tc1c.COMMAND_OBSERVERS.reset(watch)
    track = getattr(c, '_track', None)
    if track is None or not S._state.get('rec_active') or B._NATIVE_RECORD_OWNER.get() is c:
        result = operation()
        if list_workflow:
            result.pop('_record_witness', None)
        return result
    # Resolve stable locators before mutation, not after an opened modal.
    try:
        with B.observations(c), S._refs.observation(c) if list_workflow and S._refs.observed(c) is None else nullcontext():
            step = payload(S, c, action, args)
        native_mark = B.begin_record(S, c, action)
    except Exception as exc:
        return dict(ok=False, **B.error(exc))
    token = B._NATIVE_RECORD_OWNER.set(c)
    locators=[]
    row_token=P.ROW_RECORD.set(locators) if step.get('schema_version')==3 and needs_row(step) else None
    start = len(track)
    out = None
    try:
        out = operation()
        witness = out.pop('_record_witness', None) if list_workflow else None
        success = out.get('ok') is True
        expected_stop = action == 'select_value' and out.get('code') in OUTCOMES and (
            out.get('creation_opened') is True or out.get('dialog_open') is True and out.get('complete') is True)
        if success or expected_stop:
            if row_token is not None:
                if not locators or locators[0] is None or any(r!=locators[0] for r in locators):
                    del track[start:]
                    S._state.setdefault('rec_native_errors', []).append(action)
                    out['recording_complete']=False
                    return out
                step['row_locator']=locators[0]
            if list_workflow and step['options'].get('conditional_updates'):
                if not witness:
                    del track[start:]
                    S._state.setdefault('rec_native_errors', []).append(action)
                    out['recording_complete'] = False
                    return out
                step['rule_witness'] = witness
            step['outcome'] = 'selected' if success and action == 'select_value' else 'ok' if success else out['code']
            track[start:] = [(STEP, args.get('key'), json.dumps(step, ensure_ascii=False).encode('utf-8'), 'action')]
        elif selective and out.get('submitted') is False:
            # A refused/unsent selective deletion contributes no replay step.
            # The transport barrier below still reports a lost recording connection.
            del track[start:]
        else:
            # A partially executed workflow must never become a full replay of
            # the original request with its previously unexecuted tail.
            del track[start:]
            S._state.setdefault('rec_native_errors', []).append(action)
            out['recording_complete'] = False
        return out
    finally:
        if row_token is not None:
            P.ROW_RECORD.reset(row_token)
        B._NATIVE_RECORD_OWNER.reset(token)
        if list_workflow and out is None:
            del track[start:]
        deadline = getattr(c, '_io_deadline', None)
        scope = S.tc1c.UI_COMPOSITION.get()
        unsafe = getattr(c,'_pending',0) or (scope is not None and (scope.pair is not None or scope.unknown))
        if selective:
            unsafe = (unsafe or getattr(c,'_pending_uncertain',False) or getattr(c,'_interrupted',False)
                      or getattr(c,'_ui_action_unsettled',None) or ('s' in vars(c) and c.s is None))
        if selective and native_mark is None and out is not None and out.get('submitted') is False and not unsafe:
            # A local expiry before sending cannot invalidate the synthesized prefix.
            pass
        elif out is None or unsafe or (deadline is not None and time.monotonic() >= deadline) or (
                out.get('code') in ('batch_interrupted', 'selection_timeout', 'list_settings_timeout', 'search_timeout')):
            S._state.setdefault('rec_native_errors', []).append(action)
            if out is not None:
                out['recording_complete'] = False
        else:
            B.finish_record(S, c, native_mark, action, out)


def replay(S, c, step):
    import _list_settings as L
    if not isinstance(step, dict) or not isinstance(step.get('action'), str) or not isinstance(step.get('options'), dict):
        raise B.Failure('invalid_scenario', 'Invalid recorded workflow.')
    action, options = step['action'], step['options']
    if action in MINOR_ACTIONS:
        return _replay_minor(S,c,step)
    list_workflow = action in L.NEW_ACTIONS | L.SETTINGS_ACTIONS
    if list_workflow:
        _validate_list_step(S, action, step)
        from _list_ui import budget
        with budget(S, c, options.get('timeout', 180)):
            return _replay_resolved(S, c, step, list_workflow=True)
    if not list_workflow and action not in ('select_value', 'select_values','get_value_types', 'set_fields', 'set_row_values', 'add_rows'):
        raise B.Failure('invalid_scenario', 'Unknown recorded selection workflow.')
    validate_historical(S,step)
    if selection_workflow(S,action,options):
        from _advanced_batches import batch_seconds
        seconds=batch_seconds(action,options) if action in ('set_fields','set_row_values','add_rows') else options.get('timeout',180)
        return S._minor_ui.composed(S,c,action,options,
                    lambda scope:_replay_resolved(S,c,step,list_workflow=False),
                    seconds=seconds,allow_type_session=action=='select_value')
    return _replay_resolved(S, c, step, list_workflow=False)


def _validate_list_step(S, action, step):
    import inspect
    import _list_settings as L
    options = step['options']
    required = {'schema_version','action','form_name','path','options','outcome'}
    patches = options.get('conditional_updates')
    expected = required | ({'rule_witness'} if patches else set())
    if (set(step) != expected or type(step.get('schema_version')) is not int or step['schema_version'] not in (1, 2)
            or step['schema_version'] == 1 and S._minor_ui.has_date(options)
            or step.get('outcome') != 'ok' or not isinstance(step.get('form_name'), str) or not step['form_name']
            or not isinstance(step.get('path'), str) or not step['path'].startswith('.') or '.ManagedForm[' in step['path']
            or not step['path'].lstrip('.').split('].')[-1].startswith('Table[')
            or set(options) & {'key','handle','ref','root_key','root_ref','connection_id'}
            or not L.enhanced(action, options)):
        raise B.Failure('invalid_scenario', 'The recorded list workflow or relative table locator is invalid.')
    validation = dict(options)
    if patches:
        if not isinstance(patches, list) or any(not isinstance(p, dict) or 'if_match' in p for p in patches):
            raise B.Failure('invalid_scenario', 'Invalid recorded conditional update.')
        witness = step.get('rule_witness')
        if not isinstance(witness, dict) or set(witness) != {'summary','rules'} or not isinstance(witness['summary'],list) or not isinstance(witness['rules'],list) or len(witness['rules'])!=len(patches):
            raise B.Failure('invalid_scenario', 'Invalid recorded conditional rule witness.')
        validation['conditional_updates'] = [dict(p,if_match='recorded') for p in patches]
    try:
        inspect.signature(getattr(S,'tc_'+action)).bind(key='source',handle='handle',**validation)
        L.validate_options(action, validation)
    except Exception as exc:
        raise B.Failure('invalid_scenario', 'The recorded list workflow options are invalid.') from exc


def validate_historical(S, step):
    """Static validation for the original unversioned workflows."""
    import inspect
    import math
    from pydantic import TypeAdapter
    import _advanced_batches as Advanced
    action, options = step['action'], step['options']
    if action not in ('select_value','select_values','get_value_types','set_fields','set_row_values','add_rows'):
        raise B.Failure('invalid_scenario','Unknown recorded selection workflow.')
    modern=selection_workflow(S,action,options)
    required={'action','form_name','path','options','outcome'}
    if modern:
        required.add('schema_version')
        if needs_row(step):
            required.add('row_locator')
    if set(step)!=required or modern and step.get('schema_version')!=3:
        raise B.Failure('invalid_scenario','Invalid recorded selection schema or missing logical row locator.')
    if step['outcome'] != ('selected' if action=='select_value' else 'ok') and not (action=='select_value' and step['outcome'] in OUTCOMES):
        raise B.Failure('invalid_scenario','Invalid recorded selection outcome.')
    if action=='select_value' and options.get('search_in_choice') and (
            step['outcome']=='creation_form_opened' or
            step['outcome']=='choice_type_required' and options.get('data_type') is not None):
        raise B.Failure('invalid_scenario','The recorded expanded-search outcome is incompatible with its selection options.')
    def path_ok(path):
        return (isinstance(path,str) and bool(re.fullmatch(r'(?:\.[A-Za-z][A-Za-z0-9_]*\[[^\[\]\r\n\x00]+\])+',path))
                and not re.search(r'\.(?:ManagedForm|UnmanagedForm|MainFrame|SecondaryFrame|HomePage)\[',path))
    # A form target has the empty relative path; only set_fields uses that or null.
    path=step['path']
    if not (action=='set_fields' and path in (None,'') or path_ok(path)):
        raise B.Failure('invalid_scenario','Invalid recorded workflow locator.')
    if action=='set_fields' and path not in (None,'') or action in ('add_rows','set_row_values') and S._key_class(path)!='Table' or (
            action in ('select_value','select_values','get_value_types') and S._key_class(path)!='EditField'):
        raise B.Failure('invalid_scenario','The recorded workflow receiver has the wrong element class.')
    if modern and needs_row(step):
        row=step['row_locator']
        table_path=path if action=='set_row_values' else '.'+(S._table_owner(path) or '').lstrip('.')
        if (not isinstance(row,dict) or set(row)!={'path','match'} or not path_ok(row['path'])
                or S._key_class(row['path'])!='Table' or row['path']!=table_path
                or not isinstance(row['match'],dict) or not 1<=len(row['match'])<=32
                or any(not isinstance(k,str) or not k or not isinstance(v,str) for k,v in row['match'].items())):
            raise B.Failure('invalid_scenario','The recorded logical row locator does not match the receiver.')
    if set(options)&{'key','handle','ref','root_key','root_ref','connection_id'}:
        raise B.Failure('invalid_scenario','Recorded options cannot contain live addresses.')
    if set(options) & {'observe_changes', 'diagnostics_wait'}:
        raise B.Failure('invalid_scenario', 'Recorded workflows cannot include live observation options.')
    args=dict(options)
    if action=='set_fields':
        timeout=args.get('field_timeout',5)
        if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0<=timeout<=3600:
            raise B.Failure('invalid_batch','field_timeout must be 0..3600 seconds.')
        if not isinstance(args.get('entries'),list):raise ValueError('entries must be a list')
        entries=[]
        for entry in args['entries']:
            if not isinstance(entry,dict) or set(entry)&{'key','handle','ref'}:raise ValueError('Invalid recorded field entry.')
            entry=dict(entry)
            if 'path' in entry:
                relative_path=entry.pop('path')
                if not path_ok(relative_path) or S._key_class(relative_path)!='EditField' or 'name' in entry:raise ValueError('Invalid recorded field locator.')
                entry.update(key='recorded-target',handle='recorded-handle')
            entries.append(entry)
        normalized=B.bounded(entries,['key','handle','text'],allow_select=True,allow_name=True)
        Advanced.validate_entries(normalized,strict=Advanced.strict_fields(normalized,path,args.get('skip_unchanged',False)))
        args['entries']=entries
    elif action=='set_row_values':
        Advanced.row_limit(args.get('max_rows',500))
        normalized=B.bounded(args.get('cells'),['column','text'],allow_select=True)
        Advanced.validate_entries(normalized,strict=Advanced.strict_rows(normalized,args.get('skip_unchanged',False),args.get('conditions')))
    elif action=='add_rows':
        Advanced.row_limit(args.get('max_rows',500))
        if not isinstance(args.get('rows'),list):raise ValueError('rows must be a list')
        total=0
        for row in args['rows']:
            if not isinstance(row,dict) or set(row)!={'cells'}:raise ValueError('Each recorded row requires cells.')
            normalized=B.bounded(row['cells'],['column','text'],allow_select=True)
            Advanced.validate_entries(normalized,strict=Advanced.strict_rows(normalized,args.get('skip_unchanged',False)))
            total+=len(normalized)
        if total>1000:raise B.Failure('invalid_batch','At most 1000 cells may be filled.')
    sig=inspect.signature(getattr(S,'tc_'+action))
    bound=sig.bind(key='recorded-target',handle='recorded-handle',**args)
    for name,value in bound.arguments.items():
        typ=sig.parameters[name].annotation
        if value is not None and typ is not inspect.Parameter.empty:TypeAdapter(typ).validate_python(value,strict=True)
    error=V.public_error(action,args) or S._row_arguments_error(action,args)
    if error:raise B.Failure(error.get('code','invalid_arguments'),error['error'])


def position_recorded_row(S,c,form,step,args,session):
    row=step.get('row_locator')
    if row is None:
        return
    if session:
        if P.portable_row(session.get('guard'))!=row:
            P.fail('current_row_changed','The recorded row locator differs from the owned type dialog source.')
        return session.get('guard')
    key=form['key']+row['path']
    table=S._ref_live_object(c,key)
    if not table:
        P.fail('row_identity_unavailable','The recorded source table is unavailable.')
    window=S._cell_window(c)
    P.ensure_selection_pending(S,c,form)
    B.ensure_area_pending(S,c,form['key'])
    B.ensure_pending(S,c,None)
    P.ensure_clean_form(S,c,form,spreadsheet=True,documents=True)
    limit=args.get('max_rows',500)
    match=row['match']
    changing=set()
    if step['action']=='set_row_values':
        changing={B.plain(e)['column'] for e in args['cells']}
    else:
        obj=S._ref_live_object(c,args['key'])
        changing={obj['name']} if obj else set()
    # The standard filter is a hierarchical, grouped-column exception.
    if form.get('form_name')=='DynamicListSettings':
        from _list_settings_advanced import PREFIX,view_for
        from _list_settings_tree import hierarchy
        from _list_ui import Frame,UI
        if table.get('name','').startswith(PREFIX) and table['name'].endswith('Отбор'):
            ui=UI(S,c,**P.address(table))
            frame=Frame(ui,P.open_windows(S,c,window)[window],form,S._search_objects(c,form['key'],strict=True))
            view=view_for(frame,table['name'],'filters',limit=limit)
            allowed={view.columns[k]['title'] for k in ('field','comparison') if view.columns[k]['name'] not in changing}
            if set(match)!=allowed:
                P.fail('row_identity_unavailable','The recorded filter locator is not an unchanged field/comparison pair.')
            nodes,rows=hierarchy(view,limit=limit,keep_expanded=True)
            hits=[i for i,r in enumerate(rows) if all(r.raw.get(k)==v for k,v in match.items())]
            if len(hits)!=1:
                P.fail('row_identity_unavailable','The recorded filter row is missing or ambiguous.')
            view.position(rows,hits[0])
            from _multi_value_selection import FilterGuard
            cols={col['title']:col for col in view.columns.values() if col['title'] in match}
            guard=FilterGuard(S,c,table,window,cols,match)
            guard.check()
            return guard
    cols=P.columns_for(S,c,table)
    from _choice_scan import read
    reader,evidence=read(S,c,table,limit)
    rows=evidence.rows
    stable={t for t in P.stable_titles(rows,cols) if cols[t]['name'] not in changing}
    P.check_columns(rows,cols,match)
    hits=[r for r in rows if all(r.get(k)==v for k,v in match.items())]
    if len(hits)!=1 or not set(match)<=stable:
        P.fail('row_identity_unavailable','The recorded row is missing, ambiguous or not independently identifiable.')
    reader.position(evidence,hits[0])
    guard=P.RowGuard(S,c,table,window,cols,match,exact_receiver=True)
    guard.check()
    return guard


def _replay_resolved(S, c, step, *, list_workflow):
    action, options = step['action'], step['options']
    session = getattr(c, '_selection_type_session', None)
    window = S._cell_window(c)
    if session and window == session['window'] and action in ('select_value', 'get_value_types'):
        form = S._ref_live_object(c, B.owner(S, session['source']['key']))
        forms = [form] if form else []
    else:
        forms = [o for o in S._search_objects(c, window, strict=True) if o.get('class') == 'ManagedForm']
    forms = [o for o in forms if o.get('form_name') == step['form_name']]
    if len(forms) != 1:
        raise B.Failure('form_unavailable', 'The recorded source form is missing or ambiguous.')
    form = forms[0]

    def locate(path):
        if not isinstance(path, str) or path and not path.startswith('.'):
            raise B.Failure('invalid_scenario', 'Invalid recorded element path.')
        key = form['key'] + path
        obj = S._ref_live_object(c, key)
        if not obj or not obj.get('handle') or B.owner(S, key) != form['key']:
            raise B.Failure('ref_unavailable', 'The recorded source element is missing.')
        return B.plain(obj)

    args = dict(options)
    if step['path'] is not None:
        obj = locate(step['path'])
        if list_workflow and obj.get('class') != 'Table':
            raise B.Failure('invalid_scenario', 'The recorded list target is not a live table.')
        args.update(key=obj['key'], handle=obj['handle'])
    if action == 'set_fields':
        entries = []
        for e in options['entries']:
            if 'path' in e:
                obj = locate(e['path'])
                entries.append({**{k:v for k,v in e.items() if k != 'path'},
                                'key':obj['key'], 'handle':obj['handle']})
            else:
                entries.append(e)
        args['entries'] = entries
    if list_workflow:
        from _list_settings_advanced import replay_options
        def operation():
            resolved = args if action == 'output_list' else replay_options(
                S, c, action, args, step.get('rule_witness'), schema_version=step['schema_version'])
            return getattr(S, 'tc_' + action)(**resolved)
        if action == 'set_list_settings' and S._minor_ui.has_date(args):
            def exact(scope):
                target = S._minor_ui.Target(scope, args['key'], args['handle'], cls='Table')
                target.flags()
                target.pending()
                return operation()
            return S._minor_ui.composed(S,c,action,args,exact,seconds=args.get('timeout',180))
        return operation()
    guard=position_recorded_row(S,c,form,step,args,session)
    row_token=P.REPLAY_ROW.set(guard)
    token = V.REPLAY_OUTCOME.set('selected' if action in ('set_fields', 'set_row_values', 'add_rows') else step['outcome'])
    try:
        result = getattr(S, 'tc_' + action)(**args)
    finally:
        P.REPLAY_ROW.reset(row_token)
        V.REPLAY_OUTCOME.reset(token)
    expected = step['outcome']
    if expected in OUTCOMES:
        if result.get('code') == expected:
            return dict(result, ok=True, recorded_outcome=expected)
        return dict(result, ok=False, code='recorded_outcome_changed',
                    error='The recorded selection stopped in a different state.')
    return result
