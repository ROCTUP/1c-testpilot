"""Shared public schemas, admission and polling for expected UI state checks."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import math
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, TypeAdapter, ValidationError, model_validator

import tc1c
import _connections
import _refs
import _row_search
import _check_matching as M
import _field_batches
import _snapshots
import _code_execution
import _connection_readiness


ACTIONS = {'check_fields':'tc_field', 'check_rows':'tc_table', 'check_row_count':'tc_table',
           'check_choice_list':'tc_field', 'check_objects':'tc_find', 'check_user_messages':'tc_window',
           'check_form_state':'tc_form', 'check_window':'tc_window', 'check_cells':'tc_doc'}
MIN_VERSION = dict(check_fields='8.3.12', check_rows='8.3.6', check_row_count='8.3.6',
                   check_choice_list='8.3.12', check_objects='8.3.3', check_user_messages='8.3.3',
                   check_form_state='8.3.3', check_window='8.3.3', check_cells='8.3.13')
ACTIVE = ContextVar('testpilot_check_active', default=False)
ADMISSION = ContextVar('testpilot_check_admission', default=None)
LAST = ContextVar('testpilot_check_last_result', default=None)
Seconds = StrictInt | StrictFloat
LimitRows = Annotated[StrictInt, Field(ge=1, le=10000)]
DifferenceLimit = Annotated[StrictInt, Field(ge=0, le=100)]
ValueLimit = Annotated[StrictInt, Field(ge=0)]
Nonempty = Annotated[StrictStr, Field(min_length=1)]
PROPERTIES = ('text','presentation','edit_text','visible','enabled','readonly','filled','checked')


class CheckedProperties(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: M.TextExpectation | None = None
    presentation: M.TextExpectation | None = None
    edit_text: M.TextExpectation | None = None
    visible: StrictBool | None = None
    enabled: StrictBool | None = None
    readonly: StrictBool | None = None
    filled: StrictBool | None = None
    checked: StrictBool | None = None

    @model_validator(mode='after')
    def properties(self):
        selected = self.model_fields_set.intersection(PROPERTIES)
        if not selected or any(getattr(self, p) is None for p in selected):
            raise ValueError('Specify at least one non-null expected property.')
        return self


class NameCheck(CheckedProperties):
    name: Nonempty


class RefCheck(CheckedProperties):
    ref: Nonempty


class AddressCheck(CheckedProperties):
    key: Nonempty
    handle: Nonempty


ChecksRef = Annotated[list[NameCheck | RefCheck], Field(min_length=1, max_length=100)]
ChecksAddress = Annotated[list[NameCheck | AddressCheck], Field(min_length=1, max_length=100)]


class PageCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    group: Nonempty
    page: Nonempty


class FormState(BaseModel):
    model_config = ConfigDict(extra='forbid')
    modified: StrictBool | None = None
    current_element: Nonempty | None = None
    current_pages: Annotated[list[PageCheck], Field(min_length=1, max_length=100)] | None = None

    @model_validator(mode='after')
    def state(self):
        if not self.model_fields_set or any(getattr(self, p) is None for p in self.model_fields_set):
            raise ValueError('Specify a nonempty set of expected form properties.')
        if self.current_pages and len({p.group for p in self.current_pages}) != len(self.current_pages):
            raise ValueError('Specify each page group once.')
        return self


class CellCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    address: Nonempty
    text: M.TextExpectation


Cells = Annotated[list[CellCheck], Field(min_length=1, max_length=100)]
WindowState = Literal['active','open','closed']
ChoiceSource = Literal['auto','configured','open']
FindScope = Literal['window','application']
REQUIRED = object()
COMMON = {'timeout':(Seconds,0), 'interval':(Seconds,.25), 'max_differences':(DifferenceLimit,20),
          'max_value_chars':(ValueLimit,500)}
_SET = {'mode':(M.Mode,'equals'), 'ordered':(StrictBool,False)}
_TABLE = {'scope':(M.Scope,'all'), 'max_rows':(LimitRows,500)}


def parameters(action, address_mode):
    required = action in ('check_rows','check_row_count','check_choice_list','check_cells')
    target = {} if action == 'check_objects' else (
        {'ref':(Nonempty, REQUIRED if required else None)} if address_mode == 'id' else
        {'key':(Nonempty,REQUIRED if required else None), 'handle':(Nonempty,REQUIRED if required else None)})
    params = {
        'check_fields': {'checks':(ChecksRef if address_mode == 'id' else ChecksAddress,REQUIRED)},
        'check_rows': {'expected_rows':(M.ExpectedRows,REQUIRED), **_SET, **_TABLE},
        'check_row_count': {'expected_count':(M.CountExpectation,REQUIRED), 'conditions':(_row_search.Conditions,None),
                            'case_sensitive':(StrictBool,True), **_TABLE},
        'check_choice_list': {'expected_items':(M.TextList,REQUIRED), **_SET, 'source':(ChoiceSource,'auto')},
        'check_objects': {'name':(Nonempty,None), 'title':(Nonempty,None), 'cls':(Nonempty,None), 'type':(Nonempty,None),
                          ('root_ref' if address_mode=='id' else 'root_key'):(Nonempty,None),
                          'scope':(FindScope,'window'), 'expected_count':(M.CountExpectation,REQUIRED)},
        'check_user_messages': {'expected_messages':(M.TextList,REQUIRED), **_SET, 'mode':(M.Mode,'contains'),
                                'open_if_closed':(StrictBool,False)},
        'check_form_state': {'expected_state':(FormState,REQUIRED)},
        'check_window': {'window_state':(WindowState,'active'), 'window_title':(M.TextExpectation,None),
                         'form_name':(M.TextExpectation,None)},
        'check_cells': {'cells':(Cells,REQUIRED)},
    }[action]
    return {**target, **params, **COMMON}


class Failure(Exception):
    def __init__(self, code, message, *, transient=False, **details):
        self.code, self.transient = code, transient
        self.details = {k:v for k,v in details.items() if k not in ('ok','matched','complete','attempts','elapsed','code','error')}
        super().__init__(message)

    def result(self):
        return refusal(self.code, str(self), **self.details)


def refusal(code, message, **details):
    return dict(ok=False, matched=None, complete=False, attempts=0, elapsed=0., code=code, error=message, **details)


def fail(code, message, *, transient=False, **details):
    raise Failure(code, message, transient=transient, **details)


def _plain(value):
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_unset=True)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k,v in value.items()}
    return value


def _unicode(value):
    if isinstance(value, str):
        value.encode('utf8')
    elif isinstance(value, list):
        for v in value: _unicode(v)
    elif isinstance(value, dict):
        for k,v in value.items(): _unicode(k); _unicode(v)


def validate(action, arguments, address_mode, *, deferred_target=False):
    """Validate and normalize exactly one action, without native I/O or SDK coercion."""
    from _runtime import _document_cell, _document_span
    params = parameters(action,address_mode)
    args = {k:v for k,v in arguments.items() if k not in ('action','connection_id')}
    extra = sorted(k for k,v in args.items() if k not in params and v is not None)
    if extra:
        fail('invalid_arguments','Use only the parameters of the selected check.',unexpected_parameters=extra)
    if arguments.get('connection_id') is not None and not isinstance(arguments['connection_id'],str):
        fail('invalid_arguments','connection_id must be a string.')
    out = {}
    for name,(annotation,default) in params.items():
        v = args.get(name)
        if v is None:
            if default is REQUIRED:
                if deferred_target and name in ('ref','key','handle'):
                    out[name]=None
                    continue
                fail('invalid_arguments',f'{name} is required.',missing_parameters=[name])
            v = default
        if v is not None:
            try:
                v = _plain(TypeAdapter(annotation).validate_python(v,strict=True))
                _unicode(v)
            except (ValidationError, ValueError, TypeError, UnicodeError) as exc:
                locations = ([list(e['loc']) for e in exc.errors(include_input=False, include_context=False, include_url=False)][:5]
                             if isinstance(exc,ValidationError) else [])
                examples = {'checks':'[{ref/name/key+handle, text:"value", visible:true}]',
                            'expected_rows':'[{"Column title":"value"}]',
                            'conditions':'[{"column":"Name","text":"value","match":"exact"}]',
                            'expected_count':'a nonnegative integer or {min:N,max:N}',
                            'expected_items':'["value", {text:"prefix",match:"starts_with"}]',
                            'expected_messages':'["message", {text:"part",match:"contains"}]',
                            'expected_state':'{modified:false,current_pages:[{group:"Pages",page:"Page1"}],current_element:"Field"}',
                            'cells':'[{address:"R1C1",text:"value"}]'}
                fail('invalid_arguments',f'Invalid {name}. Expected '+examples.get(name,'the type and bounds in the action schema')+'.',
                     invalid_parameters=[name], locations=locations)
        out[name]=v
    timeout, interval = out['timeout'],out['interval']
    try:
        valid_time = 0<=timeout<=3600 and math.isfinite(timeout) and interval>0 and math.isfinite(interval)
    except OverflowError:
        valid_time = False
    if not valid_time:
        fail('invalid_timeout','timeout must be 0..3600 seconds; interval must be positive and finite.')
    target = out.get('key',out.get('ref'))
    if out.get('handle') and not target:
        fail('invalid_arguments','handle requires key.')
    if action == 'check_fields':
        seen=set()
        for i, item in enumerate(out['checks']):
            identity=next((item[k] for k in ('ref','key','name') if k in item),None)
            if identity in seen:
                fail('duplicate_target','Check each field once.',index=i)
            seen.add(identity)
            if 'name' in item and target is None and not deferred_target:
                fail('invalid_arguments','A name check requires the owning form address.',index=i)
    if action in ('check_rows','check_choice_list','check_user_messages'):
        expected=out['expected_rows' if action=='check_rows' else 'expected_items' if action=='check_choice_list' else 'expected_messages']
        if (not expected and out['mode']!='equals') or (out['ordered'] and out['mode']=='excludes'):
            fail('invalid_arguments','An empty expectation requires equals; excludes cannot be ordered.')
        if action=='check_rows':
            if any(not row for row in expected) or len({k for row in expected for k in row})>100:
                fail('invalid_arguments','Every expected row needs at least one column; at most 100 different titles.')
            if out['scope']=='selected' and out['ordered']:
                fail('invalid_arguments','Selected rows have no verified display order.')
            if out['scope']=='current' and out['mode']!='excludes' and len(expected)>1:
                fail('invalid_arguments','The current row scope contains at most one row.')
    if action=='check_row_count' and any(not v['text'] and v.get('match','exact')!='exact' for v in out['conditions'] or []):
        fail('invalid_arguments','Use exact with an empty condition text.')
    if action=='check_objects' and out['scope']=='application' and (out.get('root_ref') or out.get('root_key')):
        fail('invalid_arguments','Use application scope without a root address.')
    if action=='check_window':
        selectors=out['window_title'] is not None or out['form_name'] is not None
        if out['window_state']!='active' and not target and not deferred_target and not selectors:
            fail('invalid_arguments','Open/closed needs a window address or a title/form_name selector.')
        if out['window_state']=='closed' and (target or deferred_target) and selectors:
            fail('invalid_arguments','To check closing a specific window, omit title/form_name.')
    if action=='check_cells':
        seen=set()
        for i,item in enumerate(out['cells']):
            a=item['address']
            if len(a)>100 or (not _document_cell(a) and not _document_span(a)) or a in seen:
                fail('invalid_arguments','Use distinct cell addresses or merged rectangles, e.g. R2C1.',index=i)
            seen.add(a)
    if address_mode!='id':
        addresses=[(out.get('key'),out.get('handle')),(out.get('root_key'),None)]
        addresses.extend((e.get('key'),e.get('handle')) for e in out.get('checks',[]))
        try:
            for key,handle in addresses:tc1c.validate_address(key,handle)
        except ValueError:
            fail('invalid_arguments','Use the complete original key and handle returned by discovery.')
    return out


def public_error(action, arguments, mode):
    if action not in ACTIONS: return None
    try: validate(action,arguments,mode)
    except Failure as exc: return exc.result()
    return None


def input_refs(action, args):
    return [args[k] for k in ('ref','root_ref') if args.get(k)] + (
        [v['ref'] for v in args.get('checks',[]) if isinstance(v,dict) and 'ref' in v] if action=='check_fields' else [])


@dataclass
class Admission:
    pool: object
    entry: object
    state: dict
    client: object
    socket: object
    epoch: int
    session: object
    queue_deadline: float
    root_handle: str | None = None

    def verify(self):
        c=self.client
        if (self.state.get('client') is not c or getattr(c,'s',None) is not self.socket
                or getattr(c,'_transport_epoch',0)!=self.epoch or getattr(c,'sess',None)!=self.session
                or self.entry is not None and (self.pool.entries.get(self.entry.id) is not self.entry
                                               or self.entry.interrupting or self.entry.disconnect_cleanup is not None)):
            fail('connection_changed','The connection changed while waiting or reading. Retry explicitly.')
        if not _connections.client_connected(c):
            fail('connection_reconnect_required','The transport is closed. Reconnect explicitly.',suggested_action='connect')


def capture(pool, action, args, mode):
    if not pool.lock.acquire(blocking=False):
        fail('connection_busy','The connection registry is busy. Retry.')
    try:
        entry=pool.select(args.get('connection_id'), input_refs(action,args) if mode=='id' else ())
        if entry is not None and (entry.starting or entry.disconnect_cleanup is not None or entry.interrupting):
            fail('connection_busy','The connection is starting or disconnecting.')
        state=entry.state if entry is not None else pool.legacy_state()
        c=state.get('client')
        if c is None: fail('not_connected','Connect to a test client first.')
        w=Admission(pool,entry,state,c,getattr(c,'s',None),getattr(c,'_transport_epoch',0),getattr(c,'sess',None),
                    time.monotonic()+pool.wait_timeout)
        w.verify(); return w
    except _connections.ConnectionError as exc:
        fail(exc.code,str(exc),**exc.details)
    finally:
        pool.lock.release()


@contextmanager
def admitted(witness):
    token=ADMISSION.set(witness)
    try: yield
    finally: ADMISSION.reset(token)


def pending(c):
    if vars(c).get('_ui_action_unsettled'):
        fail('ui_action_unsettled','A previous UI action is unresolved. Reconnect to a new client.',suggested_action='connect')
    if getattr(c,'_pending_uncertain',False) or getattr(c,'_interrupted',False):
        fail('connection_reconnect_required','The previous reply is uncertain. Reconnect explicitly.',suggested_action='connect')
    if getattr(c,'_pending',0):
        fail('connection_reply_pending','A previous reply is unresolved. No check was sent.',suggested_action='wait_client_ready')
    action=_connection_readiness.logical_pending(c)
    if action is not None:
        fail('previous_operation_pending','Finish the preceding operation before checking UI state.',suggested_action=action)


def capture_allowed(client,result):
    witness=ADMISSION.get()
    if (not witness or witness.client is not client or not isinstance(result,dict) or not result.get('attempts')
            or result.get('unsettled_native_action') or result.get('cleanup_error')):
        return False
    try:
        witness.verify()
        pending(client)
        return True
    except Failure:
        return False


def remember_public_windows(client,action,result):
    """Raw-mode historical evidence only from publicly delivered descriptors.

    Internal active-window probes must not evict an input ref from a small
    registry. ID-mode publication already installs its own window witness.
    """
    if not isinstance(result,dict) or result.get('ok') is not True:
        return
    objects=[result] if action=='get_active_window' else []
    slots=(_refs.OBJECT_SLOTS[action],) if action in _refs.OBJECT_SLOTS else ()
    for slot in slots:
        value=result.get(slot)
        if isinstance(value,list):objects.extend(value)
        elif isinstance(value,dict):objects.append(value)
    for obj in objects:
        if (isinstance(obj,dict) and obj.get('class') in ('MainFrame','SecondaryFrame','HomePage')
                and isinstance(obj.get('key'),str)):
            _refs.for_client(client).remember(obj['key'],obj.get('handle'))


def resolve(S, action, args, mode, c):
    """Resolve only declared addresses, locally. Historical window refs stay usable."""
    out=dict(args)
    registry=_refs.for_client(c)
    if mode=='id':
        for name,keyname in (('ref','key'),('root_ref','root_key')):
            ref=out.pop(name,None)
            if ref:
                key,handle=registry.resolve(ref); out[keyname]=key
                if keyname=='key': out['handle']=handle
                else: out['_root_handle']=handle
    else:
        S._response.check_ref_args(out)
        witness=ADMISSION.get()
        if action=='check_objects' and witness is not None and witness.root_handle is not None:
            out['_root_handle']=witness.root_handle
    if action=='check_fields':
        checks=[]
        for item in out['checks']:
            value=dict(item)
            if 'ref' in value:
                key,handle=registry.resolve(value.pop('ref'));value.update(key=key,handle=handle)
            elif 'key' in value: S._response.check_ref_args(value)
            checks.append(value)
        out['checks']=checks
    for key,handle in [(out.get('key'),out.get('handle')), (out.get('root_key'),out.get('_root_handle'))]+[
            (i.get('key'),i.get('handle')) for i in out.get('checks',[])]:
        try: tc1c.validate_address(key,handle)
        except ValueError: fail('invalid_arguments','Use the original address returned by discovery.')
    return out


class Session:
    """One admitted UI operation, with attempt-local readers and one recording suspension."""
    def __init__(self,S,c,action,args):
        self.S,self.c,self.action,self.args=S,c,action,args
        self.witness=ADMISSION.get()
        self.socket=getattr(c,'s',None);self.epoch=getattr(c,'_transport_epoch',0);self.sess=getattr(c,'sess',None)
        self.anchor={};self.effects={};self.paused=False
        self.track=getattr(c,'_track',None);self.track_mark=len(self.track) if self.track is not None else 0
        self.recording=bool(S._state.get('rec_active'))
        self.capture_id=S._state.get('rec_capture_id')
        self.record_observation=None

    def guard(self):
        if self.witness: self.witness.verify()
        elif (self.S._state.get('client') is not self.c or getattr(self.c,'s',None) is not self.socket
              or getattr(self.c,'_transport_epoch',0)!=self.epoch or getattr(self.c,'sess',None)!=self.sess):
            fail('connection_changed','The connection changed during the check.')
        pending(self.c)
        tc1c.check_composition(self.c)

    def mutation(self):
        self.guard()
        if not self.recording or self.paused: return
        if self.S._state.get('rec_native_stopped') or self.S._state.get('rec_check_recording_unknown'):
            fail('recording_incomplete','Finish the interrupted recording before changing selection.')
        if getattr(self.c,'_track',None) is None:
            if self.S._state.get('rec_paused_track') is not None: return
            fail('recording_incomplete','The recording pause state is unknown.')
        try:
            self.S._state['rec_internal_pause']=True
            result=self.S.tc_record_pause()
        except Exception:
            self.recording_uncertain()
            self.S._state.pop('rec_internal_pause',None)
            raise
        if not result.get('ok'):
            from _scenario_recording import status
            self.recording_uncertain(status=status(self.S._state.data()))
            self.S._state.pop('rec_internal_pause',None)
            fail('recording_incomplete','The recording could not be suspended. No check action was sent.')
        self.paused=True

    def recording_uncertain(self, *, status='unknown'):
        if status=='unknown':
            self.S._state['rec_check_recording_unknown']=True
        errors=self.S._state.setdefault('rec_native_errors',[])
        if self.action not in errors:errors.append(self.action)
        self.effects.update(recording_error='recording_incomplete',recording_status=status)

    def finish(self):
        try:
            if self.paused:
                if self.effects.get('unsettled_native_action'):
                    self.recording_uncertain(status='paused')
                    fail('recording_incomplete','A native action pair is unresolved; recording remains paused.')
                try:self.guard()
                except Exception:
                    self.recording_uncertain(status='paused')
                    raise
                try:
                    resumed=self.S.tc_record_resume()
                    if not resumed.get('ok'):
                        from _scenario_recording import status
                        current=status(self.S._state.data())
                        if current!='unknown' and self.S._state.get('rec_paused_track') is not None:current='paused'
                        self.recording_uncertain(status=current)
                        fail('recording_incomplete','The recording could not be resumed.')
                except Exception:
                    if 'recording_status' not in self.effects:
                        self.recording_uncertain()
                    raise
        finally:
            if self.paused:self.S._state.pop('rec_internal_pause',None)
            if self.recording and self.track is not None:
                # Read probes and the pause/resume frames do not belong to UILOG.
                del self.track[self.track_mark:]


def _exception(exc):
    import _code_execution
    import _field_batches
    if isinstance(exc,Failure): return exc
    if isinstance(exc,_refs.RefError): return Failure(exc.code,str(exc))
    if isinstance(exc,tc1c.OperationError): return Failure(exc.code,str(exc),status_code=exc.status)
    if isinstance(exc,_code_execution.Failure):
        return Failure(exc.result.get('code','check_state_unavailable'),exc.result.get('error','The operation is unavailable.'))
    if isinstance(exc,_field_batches.Failure): return Failure(exc.code,str(exc),**exc.details)
    if isinstance(exc,_snapshots.Failure): return Failure(exc.code,str(exc),**exc.details)
    if isinstance(exc,M.Limit): return Failure('comparison_limit',str(exc))
    if isinstance(exc,(OSError,RuntimeError,ValueError)):
        return Failure('check_state_unavailable',str(exc))
    return Failure('check_state_unavailable','The state could not be verified.')


def _clip(value, limit):
    if isinstance(value,str):
        if not M.safe_text(value): return None,True
        return (value[:limit],True) if limit and len(value)>limit else (value,False)
    if isinstance(value,BaseModel):value=value.model_dump(exclude_unset=True)
    if isinstance(value,dict):
        out={};truncated=len(value)>8
        for k,v in list(value.items())[:8]:
            if not M.safe_text(k):truncated=True;continue
            out[k],cut=_clip(v,limit);truncated|=cut
        return out,truncated
    if isinstance(value,list):
        out=[];truncated=len(value)>10
        for v in value[:10]:
            x,cut=_clip(v,limit);out.append(x);truncated|=cut
        return out,truncated
    return value,False


def envelope(outcome, args, elapsed, attempts, *, timed_out=False, failure=None, effects=None):
    out=dict(ok=outcome.matched is True,matched=outcome.matched,complete=outcome.complete,
             attempts=attempts,elapsed=round(elapsed,4),**outcome.details)
    if 'observed_title' in out:
        out['observed_title'],cut=_clip(out['observed_title'],args['max_value_chars'])
        if cut:out['observed_title_truncated']=True
    if effects:out.update(effects)
    if failure:
        details=dict(failure.details)
        for key in ('value','expected','actual'):
            if key in details:
                details[key],cut=_clip(details[key],args['max_value_chars'])
                if cut:details[key+'_truncated']=True
        out.update(ok=False,matched=None,complete=False,code=failure.code,error=str(failure),**details)
    elif outcome.matched is not True:
        out.update(code='check_timeout' if timed_out else 'check_failed' if outcome.matched is False else 'check_state_unavailable',
                   error='The condition was not verified before the polling deadline.' if timed_out else
                   'The observed state differs from the expectation.' if outcome.matched is False else
                   'The requested state could not be verified.')
        if outcome.reason:out['reason']=outcome.reason
        if outcome.reason=='numeric_value_ambiguous':
            out['suggested_action']='Set decimal_separator to "." or "," to disambiguate the displayed number.'
    diffs=outcome.differences
    if diffs:
        limit=args['max_differences'];shown=[]
        for item in diffs[:limit]:
            row=dict(item)
            for k in ('expected','actual'):
                if k in row:
                    row[k],cut=_clip(row[k],args['max_value_chars'])
                    if cut:row[k+'_truncated']=True
            shown.append(row)
        out.update(difference_count=len(diffs),differences=shown,differences_truncated=len(diffs)>limit)
    return out


def run(S, action, args, *, resolved=False):
    """Runtime entry (direct/internal or already validated public dispatch)."""
    from _check_observation import Observation
    from _check_tables import table_check
    c=S._state.get('client')
    if c is None:return refusal('not_connected','Connect to a test client first.')
    start=time.monotonic();attempts=0;failure=None;session=None
    latest=M.Outcome(None,False)
    timed_out=False
    active=ACTIVE.set(True);strict=tc1c.STRICT_COMPOSITION.set(True)
    try:
        if not resolved:
            args=validate(action,args,'off')
            args=resolve(S,action,args,'off',c)
        if S._vt(S._conn_ver(c)) and S._vt(S._conn_ver(c))<S._vt(MIN_VERSION[action]):
            return refusal('unsupported_platform_version',f'This check needs platform {MIN_VERSION[action]}+.',
                           available_since=MIN_VERSION[action],connected_version=S._conn_ver(c))
        session=Session(S,c,action,args);session.guard()
        if action=='check_window' and args.get('window_state')=='closed':
            import _scenario_checks
            closure=_scenario_checks.closure_anchor(S,c,action,args)
            if closure is not None:session.anchor['checked_window']=closure
        end=start+args['timeout']
        final_panel=False
        while True:
            session.guard()
            if not final_panel or args['timeout']>0:
                attempts+=1
            try:
                with _refs.observation(c):
                    obs=Observation(session)
                    session.record_observation=obs
                    if action in ('check_rows','check_row_count'):
                        latest=table_check(obs,action,args)
                    else:
                        latest=getattr(obs,action)(args, final_panel=final_panel) if action=='check_user_messages' else getattr(obs,action)(args)
                    if latest.matched is None and obs.budget.ambiguity and latest.reason in ('coverage_unavailable','value_unavailable','window_state_unavailable'):
                        expected,actual=obs.budget.ambiguity
                        latest.reason='numeric_value_ambiguous'
                        if not any(d.get('reason')=='numeric_value_ambiguous' for d in latest.differences):
                            latest.differences.insert(0,dict(reason='numeric_value_ambiguous',expected=expected,actual=actual))
                session.guard()
            except (Failure,tc1c.OperationError,_refs.RefError,OSError,RuntimeError,ValueError,M.Limit,_field_batches.Failure) as exc:
                err=_exception(exc)
                latest=M.Outcome(None,False,reason=err.code,transient=err.transient)
                if not err.transient:
                    failure=err;break
            if latest.matched is True:break
            duration=args['timeout'];remaining=end-time.monotonic()
            if final_panel:timed_out=duration>0;break
            if duration==0 or remaining<=0:
                # An explicit final panel attempt is the documented exception
                # to the soft polling deadline. Never toggle on every probe.
                if (action=='check_user_messages' and args['open_if_closed'] and
                        latest.reason=='user_messages_unavailable' and latest.details.get('closed_status')==17):
                    final_panel=True;continue
                timed_out=duration>0;break
            if latest.matched is None and not latest.transient:break
            wake=min(end,time.monotonic()+args['interval'])
            while time.monotonic()<wake:
                # A forced disconnect must release a sleeping assertion
                # promptly even with an interval of many minutes.
                time.sleep(min(.1,max(0,wake-time.monotonic())))
                session.guard()
            if time.monotonic()>=end:
                if (action=='check_user_messages' and args['open_if_closed'] and
                        latest.reason=='user_messages_unavailable' and latest.details.get('closed_status')==17):
                    final_panel=True;continue
                timed_out=True;break
    except (Failure,tc1c.OperationError,_refs.RefError,OSError,RuntimeError,ValueError,M.Limit,_field_batches.Failure) as exc:
        failure=_exception(exc)
    finally:
        if session:
            try:session.finish()
            except Exception as exc:
                if failure:
                    session.effects['recording_error']=_exception(exc).code
                else:failure=_exception(exc)
            try:
                session.guard()
            except Failure as exc:
                if failure is None or failure.code=='check_state_unavailable':failure=exc
                else:session.effects['transport_error']=exc.code
            except (RuntimeError,OSError):
                pass
        tc1c.STRICT_COMPOSITION.reset(strict);ACTIVE.reset(active)
    latest.details.pop('closed_status',None)
    # Validation may have failed before defaults exist.
    options={k:args.get(k,d) for k,(_,d) in COMMON.items()}
    if failure and attempts==0 and not session:
        return failure.result()
    result=envelope(latest,options,time.monotonic()-start,attempts,timed_out=timed_out,failure=failure,
                    effects=session.effects if session else None)
    if session is not None and attempts and session.capture_id==S._state.get('rec_capture_id') and S._state.get('client') is c:
        import _scenario_checks
        _scenario_checks.record(S,c,action,args,result,obs=session.record_observation)
    return result


def connected(S, action, arguments, connection_id):
    """New actions bypass the legacy live-ref/HTML preflight, not the shared pool/log."""
    c=S._state.get('client')
    try:
        witness=ADMISSION.get()
        if witness:witness.verify()
        if c is None:fail('not_connected','Connect to a test client first.')
        pending(c)
        args=validate(action,arguments,S._address_mode())
        args=resolve(S,action,args,S._address_mode(),c)
        result=S._scenario_draft_capture.run(S,c,action,lambda: run(S,action,args,resolved=True))
    except (Failure,_refs.RefError,OSError,RuntimeError,ValueError) as exc:
        result=_exception(exc).result()
    if connection_id is not None:result['connection_id']=connection_id
    result=S._profiles.redact(result)
    LAST.set(result)
    S._call_logging.observe(result)
    if S._execution.get() is None:
        result=S._response.compact_result(result,action,connection_count=len(S._connection_pool().entries))
    return S._deliver(result)


def dispatch(S, acts, group, kw):
    """Select exactly once, pin before waiting, then use normal connected-call logging."""
    action=kw['action'];mode=S._address_mode();pool=S._connection_pool()
    invalid=public_error(action,kw,mode)
    if invalid:return S._deliver(invalid)
    token=LAST.set(None)
    try:
        w=ADMISSION.get() or capture(pool,action,kw,mode)
        w.verify()
        end=w.queue_deadline
        outer=S._html_dom.DEADLINE.get()
        if outer is not None:end=min(end,outer)
        with admitted(w),pool.use(w.entry,action=action,timeout=max(0,end-time.monotonic()),queue_deadline=end):
            w.verify()
            if time.monotonic()>=end:fail('connection_busy','The check expired in the connection queue.')
            pending(w.client)
            result=S._dispatch_connected_action(acts,group,{k:v for k,v in kw.items() if k!='connection_id'},w.entry.id if w.entry else None)
        w.verify()
        return result
    except (_connections.ConnectionError,Failure) as exc:
        error=exc.result() if isinstance(exc,Failure) else refusal(exc.code,str(exc),**exc.details)
        previous=LAST.get()
        if isinstance(previous,dict):
            error.update({k:v for k,v in previous.items() if k in ('attempts','elapsed','selection_changed','selection_cleared',
                        'cursor_restored','cursor_repositioned','row_activation_possible','shortcut_sent','panel_restored',
                        'panel_restore_attempted','cleanup_error','transport_error','recording_error','scope')})
        return S._deliver(error)
    finally:LAST.reset(token)
