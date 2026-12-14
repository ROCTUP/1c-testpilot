"""Owned UILOG capture state and immutable results. No native I/O in readers."""
from contextlib import contextmanager
import copy
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import uuid
from pathlib import Path

import guids as G
import tc1c
import _artifacts
import _reference_files
import _scenario_draft as D


LOCAL = frozenset(('record_status', 'record_get_result', 'convert_to_python'))
_LOCK = threading.RLock()
_ACTIVE_KEYS = ('rec_paused_track', 'rec_obs', 'rec_obs_paused', 'rec_active',
                'rec_native_parts', 'rec_native_stopped', 'rec_native_errors', 'rec_native_covered',
                'rec_check_recording_unknown', 'rec_mode', 'rec_record_checks', 'rec_capture_id',
                'rec_transition', 'rec_unknown', 'rec_internal_pause', 'rec_budget', 'rec_recorded_windows', 'rec_known_losses',
                'rec_owner_stamp','rec_track')


def failure(code, error, **details):
    return dict(ok=False, code=code, error=error, **details)


def lock(state):
    with _LOCK:
        return state.setdefault('_record_lock', threading.RLock())


def cost(value):
    """Conservative retained object cost, including containers and descriptors."""
    if isinstance(value, dict):
        return sys.getsizeof(value) + sum(cost(k)+cost(v) for k,v in value.items())
    if isinstance(value, (list,tuple)):
        return sys.getsizeof(value) + sum(cost(v) for v in value)
    return sys.getsizeof(value)


def reserve(registry, amount):
    if amount <= 0:
        return True
    # Active recordings must not evict another owner's retained files.
    with registry.lock:
        if registry.closed.is_set() or registry.used + amount > registry.max_bytes:
            return False
        registry.used += amount
        return True


def release(registry, amount):
    with registry.lock:
        registry.used -= amount


class Budget:
    def __init__(self, S):
        self.S=S
        self.state=S._state.data()
        self.registry = _reference_files.registry(S)
        self.lists = []
        self.overflow = False
        self.frozen = False

    def list(self, values=(), *, track=False):
        out = ChargedList(self,track=track)
        self.lists.append(out)
        out.extend(values)
        return out

    def close(self):
        for item in self.lists:
            item.dispose()
        self.lists.clear()

    @property
    def size(self):
        return sum(x.charged for x in self.lists)


class ChargedList(list):
    """List-compatible recorder storage. Exhaustion freezes the proved prefix.

    Never raise in transport append after an action has been sent. Subsequent
    composite slice replacement must not overwrite an earlier retained step.
    """
    def __init__(self, budget, *, track=False):
        super().__init__()
        self.budget=budget; self.charged=0;self.track=track

    def _invalidate_provisional(self,values):
        if self.track and not self.budget.frozen and any(isinstance(v,tuple) and len(v)==4 and
                              self.budget.S._synth_is_mutator(v[0]) for v in values):
            with lock(self.budget.state):
                drop_result(self.budget.state,'rec_provisional')

    def _change(self, old, new):
        if self.budget.overflow or self.track and self.budget.frozen:
            return False
        delta=sum(cost(x)+16 for x in new)-sum(cost(x)+16 for x in old)
        if delta>0 and not reserve(self.budget.registry,delta):
            self.budget.overflow=True
            return False
        if delta<0:release(self.budget.registry,-delta)
        self.charged+=delta
        return True

    def append(self, value):
        self._invalidate_provisional((value,))
        if self._change((),(value,)):super().append(value)

    def uncertain(self,guid):
        if self.track and self.budget.S._synth_is_mutator(guid):
            self._invalidate_provisional(((guid,None,None,'action'),))
            self.budget.state.setdefault('rec_known_losses',[]).append(
                self.budget.S._GUID2NAME.get(guid,guid))

    def extend(self, values):
        values=list(values)
        self._invalidate_provisional(values)
        if self._change((),values):super().extend(values)

    def insert(self,index,value):
        self._invalidate_provisional((value,))
        if self._change((),(value,)):super().insert(index,value)

    def __setitem__(self, index, value):
        if self.budget.overflow:return
        old=self[index]
        if isinstance(index,slice):
            value=list(value)
            if self._change(old,value):super().__setitem__(index,value)
        elif self._change((old,),(value,)):super().__setitem__(index,value)

    def __delitem__(self,index):
        if self.budget.overflow:return
        old=self[index]
        if self._change(old if isinstance(index,slice) else (old,),()):super().__delitem__(index)

    def dispose(self):
        if self.charged:release(self.budget.registry,self.charged);self.charged=0
        super().clear()


class Retained:
    """Immutable result; large payloads reside in a private temporary file."""
    def __init__(self,S,result,registry=None):
        self.registry=registry if registry is not None else _reference_files.registry(S)
        self.id=result['capture_id'];self.provisional=bool(result.get('provisional'))
        self._lock=threading.RLock();self._pins=1;self._file=None;self._data=None
        estimated=cost(result)*6+4096
        if not reserve(self.registry,estimated):raise ValueError('The recording storage limit was reached.')
        self._charge=estimated
        try:
            data=json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf8')
            if len(data)>estimated:raise ValueError('The recording storage limit was reached.')
            release(self.registry,estimated-len(data));self._charge=len(data)
            if len(data)>1024*1024:
                self._file=tempfile.TemporaryFile(mode='w+b',dir=self.registry._directory())
                self._file.write(data);self._file.flush()
            else:self._data=data
        except BaseException:
            self.release();raise

    def pin(self):
        with self._lock:
            if self._pins<=0:raise ValueError('The recording is no longer available.')
            self._pins+=1
        return self

    def read(self):
        with self._lock:
            if self._file is not None:self._file.seek(0);raw=self._file.read()
            else:raw=self._data
            if raw is None:raise ValueError('The recording is no longer available.')
            # Decode a separate response; nothing returned can mutate retention.
            return json.loads(raw)

    def release(self):
        with self._lock:
            self._pins-=1
            if self._pins:return
            if self._file is not None:self._file.close();self._file=None
            self._data=None;release(self.registry,self._charge);self._charge=0


def drop_result(state,key):
    old=state.pop(key,None)
    if isinstance(old,Retained):old.release()


def reset(state, *, results=False):
    with lock(state):
        c=state.get('client')
        if c is not None:c._track=None
        budget=state.get('rec_budget')
        writer=state.pop('rec_draft',None)
        for key in _ACTIVE_KEYS:state.pop(key,None)
        if budget is not None:budget.close()
        drop_result(state,'rec_provisional')
        if results:drop_result(state,'rec_last_result')
        if results:state.pop('rec_last_id',None)
    if writer is not None:
        writer.close()


def dispose_state(state):
    reset(state,results=True)


def owner_stamp(c):
    return (c,getattr(c,'s',None),getattr(c,'_transport_epoch',0),getattr(c,'sess',None))


def status(state):
    if state.get('rec_unknown') or state.get('rec_check_recording_unknown'):
        return 'unknown'
    if not state.get('rec_active'):
        return 'idle'
    c=state.get('client')
    if (c is None or getattr(c,'_interrupted',False) or getattr(c,'_pending_uncertain',False) or
            getattr(c,'s',True) is None or getattr(c,'_pending',0) or getattr(c,'_ui_action_unsettled',None) or
            state.get('rec_owner_stamp',owner_stamp(c))!=owner_stamp(c)):
        return 'unknown'
    if state.get('rec_native_stopped') or getattr(state.get('rec_budget'),'overflow',False):
        return 'interrupted'
    if state.get('rec_paused_track') is not None and not state.get('rec_internal_pause'):
        return 'paused'
    return 'recording'


def info(state):
    with lock(state):
        current=status(state);last=state.get('rec_last_result');provisional=state.get('rec_provisional')
        last_id=state.get('rec_last_id',last.id if last else None)
        out=dict(ok=True,status=current,mode=state.get('rec_mode') if state.get('rec_active') else None,
                 record_checks=bool(state.get('rec_record_checks')),capture_id=state.get('rec_capture_id'),
                 last_capture_id=last_id,result_available=last is not None and last.id==last_id)
        if last is not None and last.id!=last_id:out['available_capture_id']=last.id
        if provisional is not None:out['provisional_available']=True
        if state.get('rec_transition'):out['transition']=state['rec_transition']['phase']
        if current=='unknown':out['reason']='The native recording state is not confirmed.'
        writer=state.get('rec_draft')
        if writer is not None:
            out['draft']=writer.summary
            if writer.error:
                out['draft_recording']=failure('scenario_draft_write_failed',writer.error)
        return out


def store(S,state,result,*,provisional=False):
    key='rec_provisional' if provisional else 'rec_last_result'
    # The caller does not hold a lock while serializing the completed material.
    budget=state.get('rec_budget')
    try:retained=Retained(S,result,budget.registry if budget else None)
    except (ValueError,TypeError,OSError,RuntimeError,_artifacts.ArtifactError):
        if not provisional:
            with lock(state):
                state['rec_last_id']=result['capture_id']
        result['result_available']=False
        result['retention_error']='The recording result could not be retained; save or use the returned XML.'
        return False
    with lock(state):
        drop_result(state,key);state[key]=retained
        if not provisional:state['rec_last_id']=retained.id
    result['result_available']=True
    return True


@contextmanager
def snapshot_view(state,capture_id=None,*,allow_provisional=False):
    error=None
    with lock(state):
        last=state.get('rec_last_result');retained=last
        last_id=state.get('rec_last_id',last.id if last else None)
        if capture_id is not None and (last is None or last.id!=capture_id):
            provisional=state.get('rec_provisional')
            if provisional is not None and provisional.id==capture_id and allow_provisional:
                retained=provisional
            else:error=failure('capture_not_finished' if capture_id==state.get('rec_capture_id') else 'capture_unavailable' if capture_id==last_id else 'capture_not_found',
                                'The requested recording material is not available.',last_capture_id=last_id)
        if error is None and (retained is None or capture_id is None and retained.id!=last_id):
            error=failure('capture_unavailable' if last_id else 'capture_not_found','There is no retained completed recording.',
                          last_capture_id=last_id,available_capture_id=last.id if last else None)
        if error is not None and state.get('rec_draft') is not None and capture_id==state.get('rec_capture_id'):
            error['draft']=state['rec_draft'].summary
        if error is None:retained.pin()
    if error is not None:
        yield error
        return
    charge=retained._charge*8+4096
    if not reserve(retained.registry,charge):
        retained.release()
        yield failure('resource_limit','There is insufficient working memory to read the retained recording.')
        return
    try:
        try:
            result=retained.read();result['result_available']=True
        except (ValueError,OSError,RuntimeError):
            result=failure('capture_unavailable','The retained recording could not be read.')
        yield result
    finally:
        release(retained.registry,charge)
        retained.release()


def snapshot(state,capture_id=None,*,allow_provisional=False):
    with snapshot_view(state,capture_id,allow_provisional=allow_provisional) as result:
        return result


def publish(S,state,out,path):
    """Preserve the established record_finish path/inline recovery contract."""
    if path is None:return out
    xml=out.get('uilog')
    if xml is None:
        if out.get('draft') and not out.get('ok'):
            return dict(out,path=path)
        return dict(out,ok=False,code='scenario_xml_unavailable',error='No complete XML document is available to save.')
    full=None;charge=0;registry=None
    try:
        full=os.path.abspath(path)
        if _artifacts.reserved(full,S,journals=True):
            _artifacts.fail('invalid_artifact_filename','The destination is reserved for internal Testpilot files.')
        destination=Path(full)
        target=_artifacts.Destination(Path(destination.anchor),destination)
        retained=state.get('rec_last_result') or state.get('rec_provisional')
        registry=retained.registry if isinstance(retained,Retained) else _reference_files.registry(S)
        requested=len(xml)*8+4096
        if not reserve(registry,requested):
            _artifacts.fail('resource_limit','The recording budget cannot hold the file publication.')
        charge=requested
        data=xml.replace('\n',os.linesep).encode('utf8')
        with D.destination_transition(destination),_artifacts.DirectoryLease(target,create=False) as lease:
            if destination.exists() or destination.is_symlink():
                previous=_artifacts.regular(destination)
                if getattr(previous,'st_nlink',1)>1:
                    _artifacts.fail('invalid_artifact_filename','A linked file cannot be replaced as a scenario output.')
                with D.export_destination(S,destination,_artifacts.stamp(previous)):
                    part=_artifacts.Destination(target.root,destination.parent/('.testpilot-'+uuid.uuid4().hex+'.part'))
                    with _artifacts.DirectoryLease(part,create=False) as temporary:
                        saved=temporary.publish(data)
                        try:
                            lease.check()
                            if _artifacts.stamp(_artifacts.regular(destination))!=_artifacts.stamp(previous):
                                _artifacts.fail('artifact_changed','The scenario destination changed before replacement.')
                            if os.name=='nt':os.replace(part.path,destination)
                            else:os.replace(part.path.name,destination.name,src_dir_fd=lease.handles[-1],dst_dir_fd=lease.handles[-1])
                            lease.check();written=_artifacts.regular(destination)
                        finally:
                            if part.path.exists():_artifacts.remove_confirmed(part.root,part.path,_artifacts.stamp(saved))
            else:
                written=lease.publish(data)
        out=dict(out,path=full);out.pop('uilog',None)
        if _artifacts.current() is not None:
            expected=hashlib.sha256(data).hexdigest()
            try:
                stat,digest=_artifacts.file_info(full)
                if digest!=expected or _artifacts.identity(stat)!=_artifacts.identity(written):
                    _artifacts.fail('artifact_changed','The scenario file changed after writing.')
                receipt=dict(path=full,size=len(data),sha256=expected)
                _artifacts.attach_file(receipt,state.get('connection_id'),info=stat)
                out.update({k:v for k,v in receipt.items() if k in ('artifact_id','artifact_error')})
            except (_artifacts.ArtifactError,OSError,ValueError,RuntimeError) as exc:
                out['artifact_error']=dict(code=getattr(exc,'code','artifact_unavailable'),error='The scenario was saved, but its download registration failed.')
        return out
    except D.DraftError as exc:
        return dict(out,**exc.result(),path=full if full is not None else path)
    except (OSError,ValueError,_artifacts.ArtifactError) as exc:
        return dict(out,ok=False,path=full if full is not None else path,
                    error='scenario not written to file: %s'%exc,uilog=xml)
    finally:
        if charge:release(registry,charge)


def validate_reply(raw,phase):
    """Confirmed UILOG phase envelope (8.3/8.5 captured replies)."""
    p=tc1c._reply_status_offset(raw,G.UILOG,expected_receiver=None)
    end=tc1c.result_end(raw)
    st=tc1c.decode_operation_status(raw,G.UILOG,expected_receiver=None)
    if p is None or st is None or end<0:return None
    if st!=0:
        width=1 if 0x81<=raw[p]<=0x8a else tc1c.value_size(raw,p)
        tail=raw[p+width:end] if width else b''
        # Generic refused-result envelopes have no phase echo. When an
        # echo is present it must identify the actual UILOG operation.
        generic=tail in (b'\x81\x81',b'\x82\x81')
        echoed=tail in (b'\x81\x81'+bytes([phase,0x81]),b'\x81\x81'+bytes([phase]))
        if not (generic or echoed):return None
        return dict(ok=False,status_code=st)
    prefix=b'\x81\x81\x81'+bytes([phase])
    if raw[p:p+4]!=prefix:return None
    if phase==0xe5:
        size,text=tc1c._text_at(raw,p+4,compact=False)
        if not size or p+4+size!=end:return None
        return dict(ok=True)
    return dict(ok=True) if raw[p+4:end]==b'\x81' else None


PHASES=dict(start=0xe1,pause=0xe2,resume=0xe3,cancel=0xe4,finish=0xe5)


def control(S,c,phase,accepted,*,rejected=None,unknown=None,internal=False):
    """One phased receipt; a late response is applied only to its original owner."""
    state=S._state.data(); token=object();value=PHASES[phase]
    if state.get('rec_owner_stamp',owner_stamp(c))!=owner_stamp(c):
        return failure('connection_changed','The recording belongs to a previous transport generation. Reconnect explicitly.')
    if getattr(c,'s',True) is None or getattr(c,'_interrupted',False):
        return failure('connection_reconnect_required','The recording transport is closed.')
    if getattr(c,'_pending',0) or getattr(c,'_pending_uncertain',False) or getattr(c,'_ui_action_unsettled',None):
        return failure('recording_state_unknown','Settle the previous client reply before issuing a recording command.')
    stamp=(getattr(c,'s',None),getattr(c,'_transport_epoch',0),getattr(c,'sess',None))
    with lock(state):
        prior_unknown=bool(state.get('rec_unknown') or state.get('rec_check_recording_unknown'))
        state['rec_transition']=dict(phase=phase,token=token)
    def original_owner():
        return state.get('client') is c and state.get('rec_transition',{}).get('token') is token
    def owns():
        return (original_owner() and
                stamp==(getattr(c,'s',None),getattr(c,'_transport_epoch',0),getattr(c,'sess',None)))
    def settle(result,late=False):
        with lock(state):
            if not owns():return failure('connection_changed','The recording owner changed.')
            if result.get('ok') or not prior_unknown:
                state.pop('rec_unknown',None)
                # A late, identified reply settles the recorder transition
                # even when negative, unless it was already unknown before
                # that operation (an explicit recovery Cancel).
                state.pop('rec_check_recording_unknown',None)
                budget=state.get('rec_budget')
                if budget is not None:budget.frozen=False
        # Finishing can serialize and publish large material. Local status
        # and immutable-result readers must not wait for this disk I/O.
        try:
            if result.get('ok'):
                return accepted(result,late)
            return rejected(result,late) if rejected else dict(ok=False,code='recording_refused',error='The platform refused the recording operation.')
        finally:
            with lock(state):
                if owns():state.pop('rec_transition',None)
    validator=lambda raw:validate_reply(raw,value)
    try:
        result=c.send_cmd(G.UILOG,None,kind='read818',middle=bytes([value,0x81]),reply_validator=validator)
    except tc1c.CommandNotSentTimeout as exc:
        with lock(state):
            if owns():state.pop('rec_transition',None)
        return failure('recording_timeout',str(exc))
    except tc1c.OperationError as exc:
        result=exc.result();return settle(result)
    except Exception as exc:
        with lock(state):
            if original_owner():
                state['rec_unknown']=True
                budget=state.get('rec_budget')
                if budget is not None:budget.frozen=True
                if phase=='start':state['rec_active']=True
        if isinstance(exc,socket.timeout) and getattr(c,'known_pending',lambda:False)():
            witnesses=getattr(c,'_pending_replies',())
            if len(witnesses)==1 and witnesses[0].validator is validator and not getattr(c,'_pending_reply_callback',None):
                def recover(raw):
                    verdict=validator(raw)
                    if verdict is None:raise ValueError('Unconfirmed recording reply')
                    with S._state.bind(state):settle(dict(verdict,raw=raw),True)
                c._pending_reply_callback=recover;c._pending_reply_owner=token
        result=failure('recording_state_unknown','The recording operation was not confirmed: '+str(exc))
        return unknown(result) if unknown else result
    return settle(result)


def start(S,c,mode,record_checks,*,compatible=False,path=None,keep_steps=None):
    state=S._state.data()
    current=status(state)
    if current!='idle':
        if compatible and current=='recording' and state.get('rec_mode')=='native' and mode=='native':return dict(ok=True)
        return failure('recording_already_active' if current in ('recording','paused') else 'recording_state_unknown',
                       'Finish or cancel the existing recording first.',status=current)
    capture='r'+uuid.uuid4().hex
    original=owner_stamp(c)
    try:budget=Budget(S)
    except (ValueError,OSError,RuntimeError,_artifacts.ArtifactError) as exc:
        return failure('resource_limit','The recording storage could not be initialized: '+str(exc))
    writer=None
    attempt=None
    if path is not None:
        try:
            writer=D.open_writer(S,path,mode,keep_steps)
            mode=writer.index.mode
            attempt=writer.append('start',keep=0 if keep_steps is None else keep_steps)
        except D.DraftError as exc:
            if writer is not None:writer.close()
            return exc.result()
        with lock(state):
            state['rec_draft']=writer
    def accepted(result,late):
        # Retain the last completed capture independently of this one.
        with lock(state):
            state.update(rec_active=True,rec_mode=mode,rec_record_checks=record_checks,rec_capture_id=capture,rec_owner_stamp=original)
            state['rec_budget']=budget;c._track=budget.list(track=True);state['rec_track']=c._track
            for key in ('rec_obs','rec_native_parts','rec_native_errors','rec_native_covered','rec_known_losses','rec_recorded_windows'):
                state[key]=budget.list()
        out=dict(ok=True,capture_id=capture,mode=mode,record_checks=record_checks)
        if writer is not None:
            try:writer.append('started',start=attempt)
            except D.DraftError as exc:out.update(exc.result(),capture_started=True)
            out['draft']=writer.summary
        return out
    def rejected(result,late):
        out=failure('recording_refused','Could not start recording.')
        return refused(out)
    def refused(out):
        if writer is not None:
            try:writer.append('start_refused',start=attempt)
            except D.DraftError as exc:out['draft_recording']=exc.result()
            out['draft']=writer.summary
        reset(state)
        return out
    def unknown(result):
        with lock(state):
            if state.get('client') is c:
                state.update(rec_mode=mode,rec_record_checks=record_checks,rec_capture_id=capture,rec_owner_stamp=original)
        return dict(result,capture_id=capture,**({'draft':writer.summary} if writer is not None else {}))
    out=control(S,c,'start',accepted,rejected=rejected,unknown=unknown)
    if writer is not None and state.get('rec_draft') is writer and not state.get('rec_active'):
        return refused(out)
    return out


def pause_resume(S,c,phase,*,internal=False):
    state=S._state.data();current=status(state)
    if current=='idle':return dict(ok=True)
    if current=='unknown' and not internal or state.get('rec_native_stopped'):
        return failure('recording_state_unknown','Finish or cancel the interrupted recording first.')
    if phase=='pause' and state.get('rec_paused_track') is not None:return dict(ok=True)
    if phase=='resume' and state.get('rec_paused_track') is None:return dict(ok=True)
    def accepted(result,late):
        with lock(state):
            state.pop('rec_check_recording_unknown',None)
            if phase=='pause':
                if c._track is not None:state['rec_paused_track']=c._track;c._track=None
                if state.get('rec_obs') is not None:state['rec_obs_paused']=state.pop('rec_obs')
                if internal:state['rec_internal_pause']=True
            else:
                if c._track is None and 'rec_paused_track' in state:c._track=state.pop('rec_paused_track')
                if state.get('rec_obs') is None and 'rec_obs_paused' in state:state['rec_obs']=state.pop('rec_obs_paused')
                state.pop('rec_internal_pause',None)
        writer=state.get('rec_draft')
        if writer is not None and not internal and not state.get('rec_internal_pause') and phase=='pause':
            try:writer.interrupt_group('paused_with_unfinished_action')
            except D.DraftError as exc:return dict(ok=True,draft_recording=exc.result())
        return dict(ok=True)
    return control(S,c,phase,accepted,internal=internal)


def cancel(S,c):
    state=S._state.data();current=status(state)
    if current=='idle':return dict(ok=True)
    if current=='unknown' and (getattr(c,'_pending',0) or getattr(c,'_pending_uncertain',False)
            or getattr(c,'_interrupted',False) or getattr(c,'_ui_action_unsettled',None) or getattr(c,'s',True) is None):
        return failure('recording_state_unknown','Reconnect or settle the outstanding reply before cancelling.')
    def accepted(result,late):
        out=dict(ok=True)
        writer=state.get('rec_draft')
        if writer is not None:
            try:
                if writer.index.session is not None:
                    writer.append('cancel',session=writer.index.session)
                elif writer.index.start is not None:
                    writer.append('start_refused',start=writer.index.start[0])
            except D.DraftError as exc:
                out['draft_recording']=exc.result()
            out['draft']=writer.summary
        reset(state)
        return out
    if state.get('rec_native_stopped') and current!='unknown':return accepted({},False)
    return control(S,c,'cancel',accepted)


_EXACT_PAIRS=frozenset((G.SET_ORDER,G.CHANGE_ROW,G.WRITE_CONTENT_TO_FILE))


def _unpaired_exact(track):
    pending=None
    for guid,key,middle,kind in track:
        if guid not in _EXACT_PAIRS:continue
        current=(guid,key,middle)
        if kind=='action':
            if pending is not None:return pending
            pending=current
        elif kind=='commit':
            if pending!=current:return pending or current
            pending=None
    return pending


def record_exact(S,c,action,operation):
    """Isolate a known native recording gap, rather than matching same-named
    events from another form or manually performed action after the fact.
    """
    import _field_batches as B
    if (B._NATIVE_RECORD_OWNER.get() is c or not S._state.get('rec_active') or
            S._state.get('rec_mode')!='native' or getattr(c,'_track',None) is None):
        return operation()
    stamp=owner_stamp(c);state=S._state.data()
    mark=S._native_composite_begin(c,action)
    track=c._track;pending=None
    def before(owner,guid,key,kind):
        if owner is c and pending is not None and (guid,key,kind)!=(pending[0],pending[1],'commit'):
            raise tc1c.UnsettledAction()
    def after(owner,guid,key,kind,middle,result):
        nonlocal pending
        if owner is not c or guid not in _EXACT_PAIRS or result.get('ok') is not True:return
        current=(guid,key,middle)
        if kind=='action':pending=current
        elif kind=='commit':pending=None if pending==current else pending or current
    token=B._NATIVE_RECORD_OWNER.set(c)
    strict=tc1c.STRICT_COMPOSITION.set(True)
    commands=tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(),before))
    replies=tc1c.REPLY_OBSERVERS.set((*tc1c.REPLY_OBSERVERS.get(),after))
    out=None
    try:
        out=operation()
        return out
    except (tc1c.OperationError,tc1c.CommandNotSentTimeout) as exc:
        # A definite refusal (or a command not sent at all) can still leave
        # a healthy recorder. Preserve the accepted prefix and resume it.
        # An earlier accepted action without its commit is checked below.
        out=exc.result() if isinstance(exc,tc1c.OperationError) else failure('operation_timeout',str(exc))
        raise
    finally:
        tc1c.REPLY_OBSERVERS.reset(replies)
        tc1c.COMMAND_OBSERVERS.reset(commands)
        tc1c.STRICT_COMPOSITION.reset(strict)
        B._NATIVE_RECORD_OWNER.reset(token)
        unsettled=pending or (_unpaired_exact(track[mark:]) if mark is not None and track is not None else None)
        same=owner_stamp(c)==stamp and state.get('client') is c and getattr(c,'s',None) is not None
        if unsettled and same:
            c._ui_action_unsettled=dict(method=unsettled[0],key=unsettled[1],kind='action')
        if (out is not None and same and c._track is track and not
                (unsettled or getattr(c,'_pending',0) or getattr(c,'_pending_uncertain',False) or
                 getattr(c,'_interrupted',False) or getattr(c,'_ui_action_unsettled',None))):
            B.finish_record(S,c,mark,action,out)
        elif mark is not None:
            state.setdefault('rec_native_errors',[]).append(action)
            if out is not None:
                out['recording_complete']=False
                if out.get('ok'):out.update(ok=False,code='recording_incomplete',error='The recorded operation could not be confirmed completely.')
