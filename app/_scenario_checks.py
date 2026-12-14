"""Capture and replay explicit assertions, not the UI commands used to observe them."""
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import re
import uuid
import xml.etree.ElementTree as ET

import guids as G
import tc1c
import _checks as C
import _field_batches as B
import _reference_state as Ref
import _reference_files
import _scenario_uilog as P
import _scenario_replay as Replay
import _scenario_recording as R
import _selection_recording
import _ui_operations as U
import _ui_dialogs as D
import _refs


STEP='testpilot:check'
TAG='testpilotCheck'
REFERENCE=frozenset(('check_baseline','compare_document','compare_files'))
ACTIONS=frozenset(C.ACTIONS)|REFERENCE
UUID='00000000-0000-0000-0000-000000000001'
WINDOW='SecondaryFrame['+UUID+']'
FORM=WINDOW+'.ManagedForm['+UUID+']'
ACTIVE=ContextVar('recorded_check_outer',default=False)
EXTERNAL_BINDINGS=ContextVar('recorded_check_bindings',default=None)
CLOSURE_WITNESS=ContextVar('recorded_check_closure_witness',default=None)


def invalid(message):
    raise ValueError(message)


def path_valid(path,*,empty=False):
    return isinstance(path,str) and (empty and path=='' or bool(re.fullmatch(
        r'(?:\.[A-Za-z][A-Za-z0-9_]*\[[^\[\]\r\n\x00]+\])+',path))) and not re.search(
        r'\.(?:ManagedForm|UnmanagedForm|MainFrame|SecondaryFrame|HomePage)\[',path)


def relative_valid(locator,*,empty=False):
    if (not isinstance(locator,dict) or set(locator)!={'kind','form_name','path'} or locator['kind']!='form'
            or not isinstance(locator['form_name'],str) or not locator['form_name'] or not path_valid(locator['path'],empty=empty)):
        invalid('Invalid recorded form locator.')


def window_valid(locator):
    if (not isinstance(locator,dict) or set(locator)!={'kind','class','title','url','form_name','active'} or
            locator['kind']!='window' or locator['class'] not in ('MainFrame','SecondaryFrame','HomePage') or
            any(not isinstance(locator[k],str) for k in ('title','url','form_name')) or type(locator['active']) is not bool or
            not (locator['title'] or locator['url'] or locator['form_name'])):
        invalid('Invalid recorded window locator.')


def validate_payload(S,payload):
    if (not isinstance(payload,dict) or set(payload)!={'schema_version','action','target','arguments'} or
            type(payload['schema_version']) is not int or payload['schema_version']!=1 or
            payload['action'] not in ACTIONS or not isinstance(payload['arguments'],dict)):
        invalid('Invalid recorded check schema.')
    action=payload['action'];target=payload['target'];args=dict(payload['arguments'])
    if set(args)&{'ref','key','handle','root_key','root_ref','_root_handle','connection_id','snapshot_id','artifact_id','export_id'}:
        invalid('Recorded check arguments cannot have live or temporary addresses.')
    kind=target.get('kind') if isinstance(target,dict) else None
    address=None
    if kind=='form':
        relative_valid(target,empty=True)
        address=FORM+target['path']
        if action in ('check_fields','check_form_state','check_baseline') and target['path']!='':invalid('Expected a form locator.')
        if action in ('check_rows','check_row_count') and S._key_class(address)!='Table':invalid('Expected a table locator.')
        if action in ('check_choice_list','check_cells') and S._key_class(address)!='EditField':invalid('Expected a field locator.')
    elif kind=='window':
        window_valid(target);address=WINDOW
    elif kind=='closed_window':
        if set(target)!={'kind','locator','binding_id','bind_before'} or action!='check_window' or args.get('window_state')!='closed':
            invalid('Invalid recorded closed-window dependency.')
        window_valid(target['locator'])
        b=target['bind_before']
        if (not isinstance(target['binding_id'],str) or not re.fullmatch(r'b[0-9a-f]{32}',target['binding_id']) or
                not isinstance(b,dict) or set(b)!={'ordinal','location','signature'} or type(b['ordinal']) is not int or b['ordinal']<0 or
                not isinstance(b['location'],str) or not isinstance(b['signature'],str) or not re.fullmatch('[0-9a-f]{64}',b['signature'])):
            invalid('Invalid recorded closed-window anchor.')
        address=WINDOW
    elif target is not None:invalid('Unknown recorded check locator.')
    if action in ('check_rows','check_row_count','check_choice_list','check_cells','check_fields','check_form_state','check_baseline') and kind!='form':
        invalid('The recorded check requires a form/element locator.')
    if action in ('check_window','check_user_messages') and kind not in (None,'window','closed_window'):
        invalid('Expected a window locator.')
    if action=='check_window' and kind=='window' and args.get('window_state')=='closed':invalid('A closed instance requires an earlier binding.')
    if action=='check_objects':
        if address:args['root_key']=address
    elif address:args.update(key=address,handle=UUID)
    if action=='check_fields':
        entries=[]
        for entry in args.get('checks',[]):
            if not isinstance(entry,dict) or set(entry)&{'key','handle','ref'}:invalid('Invalid recorded field expectation.')
            entry=dict(entry)
            if 'path' in entry:
                path=entry.pop('path')
                if not path_valid(path) or 'name' in entry:invalid('Invalid recorded field path.')
                entry.update(key=FORM+path,handle=UUID)
            entries.append(entry)
        args['checks']=entries
    if action in C.ACTIONS:
        C.validate(action,args,'off')
    else:
        if action=='compare_document' and (not args.get('source_filename') or args.get('filename')):invalid('A repeatable document comparison requires a saved source file.')
        if action=='compare_files' and not args.get('actual_filename'):invalid('A repeatable file comparison requires a saved actual file.')
        verified=Ref.validate(action,args,'off')
        if action!='check_baseline' and (target is not None or Ref.offline(action,verified)):
            invalid('Only connection-bound file comparisons belong to a recorded UI check.')
        if args.get('diagnostics_dir'):invalid('Recorded checks cannot reuse an exclusive diagnostics output directory.')
    return payload


def signature(node):
    # The signature includes the actual recorded position's receiver and
    # semantics, not live instance IDs. A replacement step cannot satisfy it.
    value=[node.tag,node.ancestors,node.attrib,node.params]
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf8')).hexdigest()


def verify_anchor(previous,target):
    if previous.tag!='close' or previous.params.get('native_only') or signature(previous)!=target['bind_before']['signature']:
        invalid('The recorded close anchor was replaced.')
    locator=target['locator'];criteria=previous.params.get('criteria')
    caption=next((a.get('caption') for t,a in previous.ancestors if t=='window'),None)
    if criteria and any((locator.get(k) or '')!=v for k,v in criteria.items()):
        invalid('The closed-window locator differs from the recorded close.')
    if not criteria and not locator['active']:
        invalid('An unaddressed close can only bind its active instance.')
    if not criteria and caption and caption!=locator['title']:
        invalid('The closed-window locator differs from the recorded window.')


def link(plan):
    """Validate dependencies in bare UILOG and attach internal pre-close bindings."""
    seen={}
    for node in plan.steps:
        if node.tag!=TAG or not isinstance(node.semantic,dict) or node.legacy_error:continue
        t=node.semantic.get('target')
        if not isinstance(t,dict) or t.get('kind')!='closed_window':continue
        try:
            anchor=t['bind_before'];i=anchor['ordinal']
            if not 0<=i<node.index:invalid('The closed-window check has no earlier close anchor.')
            previous=plan.steps[i]
            if previous.location!=anchor['location']:
                invalid('The recorded close anchor was replaced or moved.')
            verify_anchor(previous,t)
            identity=t['binding_id']
            if identity in seen and seen[identity]!=t:invalid('Conflicting recorded window binding.')
            seen[identity]=t
            attached=getattr(previous,'bind_targets',{})
            if any(v['locator']!=t['locator'] for v in attached.values()):
                invalid('One recorded close cannot bind different window descriptions.')
            attached[identity]=t
            previous.bind_targets=attached
        except (ValueError,KeyError,TypeError,IndexError) as exc:
            plan.issues.append(dict(code='invalid_scenario',tag=TAG,index=node.index,location=node.location,error=str(exc)))


def _form_locator(S,c,obj,form=None):
    key=obj['key']
    owner=B.owner(S,key)
    if not owner:raise ValueError('The target has no managed form owner.')
    if form is None or form['key']!=owner:form=S._ref_live_object(c,owner)
    if not form or not form.get('form_name'):raise ValueError('The owning form has no stable name.')
    path=_selection_recording.relative(owner,key)
    return dict(kind='form',form_name=form['form_name'],path=path)


def _window_locator(S,c,obj,*,active):
    forms=[o for o in S._search_objects(c,obj['key'],strict=True) if o.get('class')=='ManagedForm']
    return dict(kind='window',**{k:obj.get(k) or '' for k in ('class','title','url')},
                form_name=forms[0].get('form_name') or '' if len(forms)==1 else '',active=active)


def _same_window_descriptor(actual,expected):
    return bool(actual and expected and all((actual.get(k) or '')==(expected.get(k) or '')
                                            for k in ('key','class','title','url')) and
                (expected.get('handle') is None or actual.get('handle')==expected['handle']))


def _active_descriptor(S,c):
    # Use the same complete single-object decoder as check_window, not the
    # permissive public summary (which may contain only an extracted key).
    from _check_observation import descriptor,WINDOW_CLASSES
    reply=c.send_cmd(G.GET_ACTIVE_WINDOW,None,kind='read',middle=S.RC)
    if not reply.get('ok'):invalid('The active recorded window could not be confirmed.')
    obj=descriptor(reply['raw'],G.GET_ACTIVE_WINDOW,None)
    if obj is not None:
        if obj.get('class') not in WINDOW_CLASSES or not S._WINDOW_KEY_RE.fullmatch(obj['key']):
            invalid('The active recorded window is not addressable.')
        tc1c.validate_address(obj['key'],obj.get('handle'))
    return obj


def capture_close(S,c,window,track_start,*,was_active=None):
    """Remember the accepted source, not a title-based assertion after closure."""
    state=S._state
    if not state.get('rec_record_checks') or not state.get('rec_active') or getattr(c,'_track',None) is None:
        return None
    try:
        roots=S._read_open_windows(c,strict=True)
        original=next((w for w in roots if w['key']==window['key']),None)
        if not _same_window_descriptor(original,window):
            return None
        current=_active_descriptor(S,c)
        active=bool(current and current['key']==window['key'])
        if (active and not _same_window_descriptor(current,original)) or (was_active is not None and was_active!=active):
            return None
        locator=_window_locator(S,c,original,active=active)
        window_valid(locator)
        # Only an active instance is safe to identify later among equal titles.
        # Explicit inactive targets need a unique descriptor at the source.
        if not active and sum(all((w.get(k) or '')==locator[k] for k in ('class','title','url')) for w in roots)!=1:
            return None
        return dict(key=original['key'],handle=original.get('handle'),locator=locator,track_start=track_start,
                    capture_id=state.get('rec_capture_id'),transport=P.transport(c))
    except Exception:return None


def accepted_close(S,c,witness):
    if witness is None:return
    track=getattr(c,'_track',None)
    if track is None:return
    matches=[i for i in range(witness['track_start'],len(track)) if track[i][0]==G.CLOSE and track[i][1]==witness['key'] and track[i][3]=='action']
    if len(matches)!=1:return
    index=matches[0]
    witness=dict(witness,ordinal=sum(g==G.CLOSE and kind=='action' for g,k,m,kind in track[:index+1])-1,
                 index=index,binding_id='b'+uuid.uuid4().hex)
    S._state.setdefault('rec_recorded_windows',[]).append(witness)


def _closed_target(S,c,args):
    matches=[w for w in S._state.get('rec_recorded_windows',[]) if w['key']==args['key'] and
             (args.get('handle') is None or args['handle']==w['handle'])]
    if len(matches)!=1:raise ValueError('The closed instance has no unambiguous earlier recorded close.')
    return dict(kind='closed_window',locator=matches[0]['locator'],binding_id=matches[0]['binding_id'],
                _witness=matches[0])


def _materialize_binding(S,c,target):
    witness=target.pop('_witness')
    writer=S._state.get('rec_draft')
    if writer is not None and witness['binding_id'] in writer.close_anchors:
        # The authoritative fragment may include an answer received by a
        # later call. Its normalized close can differ from the raw track.
        target['bind_before']=dict(writer.close_anchors[witness['binding_id']])
        return target
    track=c._track
    budget=S._state.get('rec_budget')
    registry=budget.registry if budget else _reference_files.registry(S)
    charge=(budget.size if budget else R.cost(track)+R.cost(S._state.get('rec_native_parts',[])))*6+4096
    if not R.reserve(registry,charge):invalid('The recording budget cannot hold the close-anchor prefix.')
    plan=None
    try:
        prefix=S._join_uilogs(S._state.get('rec_native_parts',[])) if S._state.get('rec_mode')=='native' else S._synth_uilog(track)
        plan=P.parse(S,prefix)
        closes=[n for n in plan.steps if n.tag=='close']
        tracked=[(g,k,m,kind) for g,k,m,kind in track if g==G.CLOSE and kind=='action']
        if len(closes)!=len(tracked) or witness['ordinal']>=len(closes):
            invalid('The native close cannot be uniquely paired with the recorded instance.')
        # Native fragments have no technical source ID. Require a consistent
        # ordered correspondence for every prior tracked close, not just the
        # presence of a similarly named native command.
        known={w['ordinal']:w for w in S._state.get('rec_recorded_windows',[])}
        for ordinal,node in enumerate(closes):
            earlier=known.get(ordinal)
            if earlier is None:invalid('A preceding close has no confirmed recording witness.')
            locator=earlier['locator']
            criteria=node.params.get('criteria')
            caption=next((a.get('caption') for t,a in node.ancestors if t=='window'),None)
            if criteria:
                if any((locator.get(k) or '')!=v for k,v in criteria.items()):invalid('Recorded close descriptor changed.')
            elif caption and caption!=locator['title']:invalid('Recorded native close caption changed.')
            elif S._state.get('rec_mode')=='native' and not caption:invalid('Native close has no confirmed source description.')
        previous=closes[witness['ordinal']]
        target['bind_before']=dict(ordinal=previous.index,location=previous.location,signature=signature(previous))
    finally:
        if plan:plan.release()
        R.release(registry,charge)
    return target


def payload(S,c,action,args,obs=None):
    options={k:C._plain(v) for k,v in args.items() if v is not None and k not in ('key','handle','root_key','_root_handle','ref','root_ref','_explicit','_artifact_owner','_export_owner')}
    if action in REFERENCE and '_explicit' in args:
        # Reference comparison validation distinguishes supplied options from
        # defaults belonging to other formats. Do not turn defaults into an
        # explicit CSV option on a text comparison (or vice versa).
        options={k:v for k,v in options.items() if k in args['_explicit']}
    target=None;key=args.get('key') or args.get('root_key')
    form=getattr(obs,'form_obj',None)
    nodes=getattr(obs,'nodes',{})
    if action in REFERENCE and args.get('diagnostics_dir'):invalid('An explicit diagnostics directory cannot be reused by replay.')
    if action=='compare_document' and (args.get('filename') or args.get('export_id') or args.get('artifact_id')):
        invalid('The comparison source is an ephemeral export or creates an explicit file.')
    if action=='compare_files' and args.get('artifact_id'):invalid('The comparison source is an ephemeral artifact.')
    if action=='check_window' and key and args['window_state']=='closed':
        target=_closed_target(S,c,args)
    elif key and S._key_class(key) in ('MainFrame','SecondaryFrame','HomePage'):
        obj=S._ref_live_object(c,key)
        if not obj:invalid('The addressed window has no stable live witness.')
        target=_window_locator(S,c,obj,active=False)
    elif key or action in ('check_fields','check_form_state','check_baseline'):
        obj=nodes.get(key) if key else form
        if not obj and key:obj=S._ref_live_object(c,key)
        if obj is None and not key:
            forms=[o for o in S._search_objects(c,S._cell_window(c),strict=True) if o.get('class')=='ManagedForm']
            if len(forms)==1:obj=forms[0]
        if not obj:invalid('The check target has no stable live locator.')
        target=_form_locator(S,c,obj,form)
    if action=='check_fields':
        if target is None or target['kind']!='form':invalid('The field checks have no unique owning form.')
        target=dict(target,path='')
        entries=[]
        for entry in args['checks']:
            if 'name' in entry:entries.append(dict(entry));continue
            obj=nodes.get(entry['key'])
            if obj is None:obj=S._ref_live_object(c,entry['key'])
            if not obj or obj.get('handle')!=entry['handle']:invalid('An addressed field no longer has its original instance.')
            relative=_form_locator(S,c,obj,form)
            if relative['form_name']!=target['form_name']:invalid('Field checks have different owners.')
            entries.append(dict({k:v for k,v in entry.items() if k not in ('key','handle','ref')},path=relative['path']))
        options['checks']=entries
    return dict(schema_version=1,action=action,target=target,arguments=options)


def recording_enabled(S,c):
    state=S._state
    return bool(c is not None and state.get('client') is c and state.get('rec_active') and
                state.get('rec_record_checks') and state.get('rec_paused_track') is None and
                not ACTIVE.get())


def loss(S,result,action,reason):
    errors=S._state.setdefault('rec_known_losses',[])
    errors.append(action)
    result.update(recording_complete=False,recording_error=str(reason))


def record(S,c,action,args,result,*,obs=None,prepared=None):
    if not recording_enabled(S,c):return
    if getattr(c,'_track',None) is None or R.status(S._state.data())!='recording':
        loss(S,result,action,'The recording is interrupted or its state is unknown.');return
    mark=None
    try:
        if getattr(c,'_pending',0) or getattr(c,'_interrupted',False) or getattr(c,'_ui_action_unsettled',None):
            invalid('A previous native reply is unresolved.')
        step=prepared if prepared is not None else payload(S,c,action,args,obs)
        target=step['target']
        # Flush native only after the check's own read/cleanup/resume.
        mark=S._native_composite_begin(c,action)
        if isinstance(target,dict) and '_witness' in target:
            _materialize_binding(S,c,target)
        validate_payload(S,step)
        c._track.append((STEP,None,json.dumps(step,ensure_ascii=False,separators=(',',':')).encode('utf8'),'action'))
        if getattr(S._state.get('rec_budget'),'overflow',False):invalid('The recording storage limit was reached.')
    except Exception as exc:loss(S,result,action,exc)
    finally:
        if mark is not None and not (getattr(c,'_pending',0) or getattr(c,'_interrupted',False) or getattr(c,'_ui_action_unsettled',None)):
            try:
                S._native_composite_end(c,mark,action)
                S._state.setdefault('rec_native_covered',[]).append((mark,len(c._track)))
            except Exception as exc:loss(S,result,action,exc)


@dataclass(frozen=True)
class Binding:
    client: object
    stamp: tuple
    key: str
    handle: str|None
    locator: dict
    anchor: dict
    scope_id: int


def window_target(S,c,locator):
    roots=S._read_open_windows(c,strict=True)
    if locator['active']:
        active=_active_descriptor(S,c)
        if active is None:invalid('The active recorded window could not be confirmed.')
        roots=[w for w in roots if _same_window_descriptor(active,w)]
    matches=[w for w in roots if all((w.get(k) or '')==locator[k] for k in ('class','title','url'))]
    if locator['form_name']:
        matches=[w for w in matches if len([o for o in S._search_objects(c,w['key'],strict=True)
                if o.get('class')=='ManagedForm' and o.get('form_name')==locator['form_name']])==1]
    if len(matches)!=1:invalid('The recorded window instance is missing or ambiguous.')
    S._code_execution.guard(c,G.GET_CHILD_OBJECTS,matches[0]['key'])
    return matches[0]


def bind(S,c,node):
    bindings=P.BINDINGS.get()
    targets=getattr(node,'bind_targets',{})
    found=None
    for identity,t in targets.items():
        if identity in bindings:invalid('The recorded window binding already exists.')
        obj=window_target(S,c,t['locator'])
        if found is not None and found!=obj['key']:invalid('One close cannot bind different windows.')
        found=obj['key']
        _refs.for_client(c).remember(obj['key'],obj.get('handle'))
        bindings[identity]=Binding(c,P.transport(c),obj['key'],obj.get('handle'),t['locator'],t['bind_before'],id(bindings))
    return found


def binding(S,c,target):
    bindings=P.BINDINGS.get() or EXTERNAL_BINDINGS.get() or {}
    witness=bindings.get(target['binding_id'])
    if (not isinstance(witness,Binding) or witness.client is not c or witness.stamp!=P.transport(c) or
            witness.locator!=target['locator'] or witness.anchor!=target['bind_before'] or witness.scope_id!=id(bindings)):
        invalid('The recorded check requires its original fresh window binding.')
    return witness


def closure_anchor(S,c,action,args):
    """An earlier observed instance remains evidence after its live ref is
    correctly retired by a root collection that no longer contains it."""
    if action!='check_window' or args.get('window_state')!='closed' or not args.get('key'):
        return None
    w=CLOSURE_WITNESS.get()
    if (isinstance(w,Binding) and w.client is c and w.stamp==P.transport(c) and
            w.key==args['key'] and (args.get('handle') is None or args['handle']==w.handle)):
        return w.key,w.handle
    state=S._state
    candidates=[v for v in state.get('rec_recorded_windows',[]) if
                v.get('capture_id')==state.get('rec_capture_id') and v.get('transport')==P.transport(c) and
                v.get('key')==args['key'] and (args.get('handle') is None or v.get('handle')==args['handle'])]
    if len(candidates)==1:return candidates[0]['key'],candidates[0].get('handle')
    return None


def replay(S,c,step):
    validate_payload(S,step)
    action=step['action'];args=dict(step['arguments']);target=step['target']
    error=S._check_pending_text_input(c)
    if error:return error
    closure=None
    if target is not None:
        kind=target['kind']
        if kind=='form':obj=Replay.relative_target(S,c,target)
        elif kind=='window':obj=window_target(S,c,target)
        else:
            w=binding(S,c,target)
            closure=w
            obj=dict(key=w.key,handle=w.handle)
        if action=='check_objects':args['root_key']=obj['key']
        else:args.update(key=obj['key'],handle=obj.get('handle'))
    if action=='check_fields':
        entries=[]
        for entry in args['checks']:
            entry=dict(entry)
            if 'path' in entry:
                obj=Replay.relative_target(S,c,dict(target,path=entry.pop('path')))
                entry.update(key=obj['key'],handle=obj['handle'])
            entries.append(entry)
        args['checks']=entries
    # The internal call must not append a second logical marker. Re-record
    # from the freshly resolved addresses/own capture, not old bindings.
    token=ACTIVE.set(True)
    closure_token=CLOSURE_WITNESS.set(closure)
    try:
        result= C.run(S,action,args) if action in C.ACTIONS else Ref.direct(S,action,args)
    finally:
        CLOSURE_WITNESS.reset(closure_token)
        ACTIVE.reset(token)
    if recording_enabled(S,c):
        try:record(S,c,action,args,result)
        except Exception as exc:loss(S,result,action,exc)
    return result
