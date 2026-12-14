"""Emit readable pytest calls and a validated exact route for non-equivalent steps."""
import ast
import hashlib
import json
import math
import os
from pathlib import Path
import pprint
import time

import _artifacts as A
import _reference_files
import _scenario_uilog as P
import _scenario_recording as R
import _scenario_replay as Replay


def _codec(node):
    return dict(tag=node.tag,attributes=dict(node.attrib),
                children=[_codec(c) for c in node.children])


def _plain_args(node):
    # Row pairs in the IR are tuples; the public descriptor consists of
    # ordinary data and has the same shape after a JSON round trip.
    return json.loads(json.dumps(node.params,ensure_ascii=False))


def descriptor(node,*,preserve_context=False):
    if node.semantic is not None and (node.tag in ('testpilotSelection','testpilotCheck') or node.tag=='setChecked' and node.receiver=='window'):
        return dict(schema_version=1,kind='semantic',operation='check' if node.tag=='testpilotCheck' else 'selection',
                    payload=node.semantic)
    keep=preserve_context or node.tag=='close' or getattr(node,'bind_targets',None)
    return dict(schema_version=1,kind='step',action=node.action,receiver=node.receiver,
                target=[dict(kind=t,attributes=dict(a) if keep else {k:v for k,v in a.items() if k in ('name','form_name','ciPath','formPath','objectUrl')})
                        for t,a in node.ancestors],
                arguments=_plain_args(node),codec=_codec(node))


def locator(node):
    return dict(schema_version=1,kind='resolve_target',
                target=[dict(kind=t,attributes={k:v for k,v in a.items() if k in ('name','form_name','ciPath','formPath','objectUrl')})
                        for t,a in node.ancestors],
                receiver=node.receiver)


def _attrs(value):
    if not isinstance(value,dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in value.items()):
        P.bad('invalid_scenario','Recorded attributes must contain text.')
    if any(k in value for k in ('key','handle','ref','root_ref','root_key','connection_id')):
        P.bad('invalid_scenario','Recorded locators cannot contain live addresses.')
    return value


def _element(value,depth=0):
    if depth>P.MAX_DEPTH or not isinstance(value,dict) or set(value)!={'tag','attributes','children'}:
        P.bad('invalid_scenario','Invalid recorded codec.')
    tag=value['tag']
    allowed=set(P.FIELD)|set(P.TABLE)|set(P.FORM)|set(P.WINDOW)|set(P.RECEIVERS)|P.GROUPS|{'Field','File'}
    if not isinstance(tag,str) or tag not in allowed or not isinstance(value['children'],list):
        P.bad('invalid_scenario','Unknown recorded codec.')
    # This is a typed tree passed to the common normalizer, never a generated
    # XML string or an arbitrary function/dispatch name.
    return P.Node(tag,dict(_attrs(value['attributes'])),
                  tuple(_element(c,depth+1) for c in value['children']))


def _target(parts):
    if not isinstance(parts,list) or not 1<=len(parts)<=P.MAX_DEPTH:
        P.bad('invalid_scenario','Invalid recorded target.')
    out=[]
    mode='root'
    for item in parts:
        if not isinstance(item,dict) or set(item)!={'kind','attributes'}:
            P.bad('invalid_scenario','Invalid recorded target segment.')
        tag=item['kind']
        if tag not in ('window','form') and tag not in P.GROUPS and tag not in P.RECEIVERS:
            P.bad('invalid_scenario','Unsupported recorded target segment.')
        attrs=_attrs(item['attributes'])
        if mode=='root' and tag=='window':mode='window'
        elif mode=='window' and tag=='form':mode='form'
        elif mode=='form' and tag in P.GROUPS:pass
        elif mode=='form' and tag in P.RECEIVERS:mode=P.RECEIVERS[tag]
        elif mode=='table' and tag in ('FormField','FormItemAddition'):mode='field'
        else:P.bad('invalid_scenario','The recorded receiver ancestry is inconsistent.')
        out.append((tag,dict(attrs)))
    if out[0][0]!='window' or any(t=='window' for t,a in out[1:]) or any(t=='form' for t,a in out[2:]):
        P.bad('invalid_scenario','Invalid recorded window/form ancestry.')
    return tuple(out)


def _target_mode(target):
    last=target[-1][0]
    return P.RECEIVERS.get(last,'form' if last in P.GROUPS or last=='form' else 'window')


def _wrap(target,node):
    for kind,attrs in reversed(target):
        node=P.Node({'window':'ClientApplicationWindow','form':'Form'}.get(kind,kind),attrs,(node,))
    return node


def make_plan(S,step):
    """Admit only a normalized recorded route, or one exact close/answer pair."""
    if not isinstance(step,dict) or type(step.get('schema_version')) is not int or step['schema_version']!=1:
        P.bad('invalid_scenario','Unknown recorded-step schema.')
    if step.get('kind')=='semantic':
        if set(step)!={'schema_version','kind','operation','payload'} or step['operation'] not in ('selection','check') or not isinstance(step['payload'],dict):
            P.bad('invalid_scenario','Invalid recorded semantic descriptor.')
        tag='testpilotCheck' if step['operation']=='check' else 'testpilotSelection'
        raw=P.Node('uilog',{},(P.Node('ClientApplicationWindow',{},(
            P.Node(tag,{'payload':json.dumps(step['payload'],ensure_ascii=False,allow_nan=False)}),)),))
        steps=[];root=P._node(S,raw,'/uilog','root',(),steps)
        issues=[dict(e,**({'index':n.index} if n.index is not None else {})) for n in root.iter() for e in n.issues]
        plan=P.Plan(root,steps,issues);report=plan.report()
        if not report['ok']:P.bad('invalid_scenario','The semantic step did not pass static validation.',issues=report['issues'])
        return plan
    if step.get('kind')=='bound_close':
        import _scenario_checks as C
        if set(step)!={'schema_version','kind','step','bindings'} or not isinstance(step['bindings'],list) or not step['bindings']:
            P.bad('invalid_scenario','Invalid recorded window binding.')
        if not isinstance(step['step'],dict) or step['step'].get('kind') not in ('step','close_pair'):
            P.bad('invalid_scenario','A window binding must precede a close.')
        plan=make_plan(S,step['step'])
        previous=plan.steps[0]
        targets={}
        for t in step['bindings']:
            C.validate_payload(S,dict(schema_version=1,action='check_window',target=t,arguments=dict(window_state='closed')))
            C.verify_anchor(previous,t)
            if t['binding_id'] in targets:P.bad('invalid_scenario','Duplicate recorded window binding.')
            if any(v['locator']!=t['locator'] for v in targets.values()):P.bad('invalid_scenario','Conflicting recorded window bindings.')
            targets[t['binding_id']]=t
        previous.bind_targets=targets
        return plan
    if step.get('kind')=='close_pair':
        if set(step)!={'schema_version','kind','close','answer'}:
            P.bad('invalid_scenario','Invalid recorded close pair.')
        raw,expected=_single(step['close'])
        other,expected_other=_single(step['answer'],container=True)
        # answer codec is the button container, containing [activate,] click.
        children=(raw,other)
        expected_nodes=[expected,expected_other]
    else:
        raw,expected=_single(step)
        children=(raw,);expected_nodes=[expected]
    steps=[]
    root=P._node(S,P.Node('uilog',{},children),'/uilog','root',(),steps)
    issues=[dict(e,**({'index':n.index} if n.index is not None else {})) for n in root.iter() for e in n.issues]
    plan=P.Plan(root,steps,issues)
    if step.get('kind')=='close_pair':
        Replay.close_pair(plan)
        if not steps or steps[0].tag!='close' or not getattr(steps[0],'close_pair',None):
            P.bad('invalid_scenario','The recorded close pair is not a supported immediate save question.')
        if any(n.tag not in ('close','activate','click') for n in steps):
            P.bad('invalid_scenario','Unexpected step in a recorded close pair.')
        if (step['close']['codec']['tag']!='close' or step['answer']['codec']['tag']!='FormButton' or
                not _matches(steps[0],expected) or not _matches(steps[1],expected_other)):
            P.bad('invalid_scenario','The declared close/answer descriptors do not match the recorded pair.')
    else:
        if (not steps or steps[0].tag!=expected['codec']['tag'] or not _matches(steps[0],expected) or
                steps[0].tag!='FormField' and len(steps)!=1):
            P.bad('invalid_scenario','Recorded action and arguments do not match the codec.')
    report=plan.report()
    if not report['ok']:
        P.bad('invalid_scenario','The recorded step did not pass static validation.',issues=report['issues'])
    return plan


def _same_json(left,right):
    if type(left) is not type(right):return False
    if isinstance(left,dict):
        return left.keys()==right.keys() and all(_same_json(v,right[k]) for k,v in left.items())
    if isinstance(left,list):
        return len(left)==len(right) and all(_same_json(a,b) for a,b in zip(left,right))
    return left==right


def _matches(node,expected):
    return (node.action==expected['action'] and node.receiver==expected['receiver'] and
            _same_json(_plain_args(node),expected['arguments']))


def _single(step,*,container=False):
    if not isinstance(step,dict) or set(step)!={'schema_version','kind','action','receiver','target','arguments','codec'} or (
            type(step['schema_version']) is not int or step['schema_version']!=1 or step['kind']!='step' or not isinstance(step['arguments'],dict)):
        P.bad('invalid_scenario','Use a validated recorded-step descriptor.')
    target=_target(step['target'])
    if not container and _target_mode(target)!=step['receiver']:
        P.bad('invalid_scenario','The declared receiver differs from its recorded ancestry.')
    return _wrap(target,_element(step['codec'])),step


# These are ordinary, accepted-step routes with direct Python counterparts.
# Special replay guards (row proof, action/commit compositions, guarded
# selection, file queue, native preview, etc.) remain in the shared executor.
DIRECT_FIELD=frozenset(('activate','click','clear','inputText','openField','cancelEdit','create',
                        'increaseValue','decreaseValue','setCheck','openDropList','startChoosing',
                        'startChoosingFromChoiceList','selectOption','executeChoiceFromChoiceList',
                        'gotoValue','gotoDate','gotoNextMonth','gotoPreviousMonth','gotoNextYear',
                        'gotoPreviousYear','clickHTMLHyperlink','clickFormattedDocHyperlink',
                        'clickFormattedStringHyperlink','clickViewStatusItem','deleteViewStatusItem'))
DIRECT_TABLE=frozenset(('activate','gotoNextRow','gotoPreviousRow','gotoFirstRow','gotoLastRow',
                        'gotoNextItem','gotoPreviousItem','selectAllRows','deselectAllRows',
                        'selectRow','deselectRow','expand','collapse','goOneLevelDown','goOneLevelUp'))
# Window operations need the exact window/receipt and native navigation
# policy of replay. Element calls below can share strict receipts directly.
DIRECT_WINDOW=frozenset()


def literal(value):
    return pprint.pformat(value,width=100,sort_dicts=False,compact=True)


def _call(lines,name,args=None,*,charge=lambda n:None):
    charge(R.cost(args or {})*8+len(name)*4+1024)
    if args:
        arguments=', '.join(k+'='+literal(v) for k,v in args.items())
        lines.append('    '+name+'('+arguments+')')
    else:lines.append('    '+name+'()')


def _exact(lines,value,*,bindings=False,charge=lambda n:None):
    charge(R.cost(value)*8+1024)
    prefix='    testpilot.execute_recorded_step('
    data=literal(value).replace('\n','\n    ')
    lines.append(prefix+data+(', bindings=bindings)' if bindings else ')'))


def emit(S,plan,*,charge=lambda n:None):
    """One source plan, no interpolation of script expressions from UILOG."""
    if not plan.steps:P.bad('empty_scenario','The recording contains no executable steps.')
    report=plan.report()
    if not report['ok']:P.bad('invalid_scenario','The scenario cannot be converted completely.',issues=report['issues'])
    Replay.close_pair(plan)
    charge(4096)
    lines=['# Generated from a UILOG recording. Review the test data before running.',
           '# The testpilot fixture supplies the connected 1C client.',
           'def test_recorded_scenario(testpilot):']
    has_bindings=any(getattr(n,'bind_targets',None) for n in plan.steps)
    if has_bindings:lines.append('    bindings = {}')
    if report['required_version']:
        _exact(lines,dict(schema_version=1,kind='requirements',minimum_version=report['required_version']),charge=charge)
    excluded=set()
    for node in plan.steps:
        if id(node) in excluded:continue
        if getattr(node,'close_pair',None):
            following,button,actions=node.close_pair
            # A typed button container retains the activation and click and
            # their actual target ancestry in this atomic route.
            answer=descriptor(actions[0],preserve_context=True);answer['codec']=_codec(button)
            answer['target']=answer['target'][:-1]
            value=dict(schema_version=1,kind='close_pair',close=descriptor(node),answer=answer)
            targets=getattr(node,'bind_targets',None)
            if targets:value=dict(schema_version=1,kind='bound_close',step=value,bindings=list(targets.values()))
            _exact(lines,value,bindings=bool(targets),charge=charge)
            excluded.update(id(x) for x in actions)
            continue
        if node.receiver=='window' and node.tag in DIRECT_WINDOW:
            _call(lines,'testpilot.'+node.action,node.params,charge=charge)
            continue
        direct=(node.receiver=='field' and node.tag in DIRECT_FIELD or
                node.receiver=='table' and node.tag in DIRECT_TABLE)
        direct=direct and not any('ciPath' in a for t,a in node.ancestors)
        if direct:
            args={k:v for k,v in node.params.items() if k!='pairs'}
            # Keep addressing exact even for hidden additions and ordinary
            # forms. The locator returns a fresh Element, not a stored ref.
            label='table' if node.receiver=='table' else 'field'
            target=locator(node)
            charge(R.cost(target)*8+1024)
            lines.append('    '+label+' = testpilot.execute_recorded_step('+literal(target).replace('\n','\n    ')+')')
            _call(lines,label+'.'+node.action,args,charge=charge)
        else:
            value=descriptor(node);targets=getattr(node,'bind_targets',None)
            if targets:value=dict(schema_version=1,kind='bound_close',step=value,bindings=list(targets.values()))
            uses_binding=bool(targets or node.tag=='testpilotCheck' and isinstance(node.semantic.get('target'),dict) and
                              node.semantic['target'].get('kind')=='closed_window')
            _exact(lines,value,bindings=uses_binding,charge=charge)
            if node.tag=='FormField':excluded.update(id(x) for x in node.iter() if x is not node)
    charge(sum(R.cost(line) for line in lines)*6+4096)
    code='\n'.join(lines)+'\n'
    ast.parse(code)
    return code


def convert(S,args,state=None):
    plan=None;charge=0
    try:
        plan=P.source(S,args.get('uilog'),args.get('path'),args.get('capture_id'),strict=True,state=state)
        report=plan.report()
        if not report['ok']:return dict(report,converted=False)
        def output_charge(amount):
            nonlocal charge
            if not R.reserve(plan.registry,amount):P.bad('resource_limit','The generated test exceeds the configured working budget.')
            charge+=amount
        python=emit(S,plan,charge=output_charge)
        output_charge(len(python)*4+4096)
        data=python.encode('utf8')
        result=dict(ok=True,converted=True,step_count=len(plan.steps),source_complete=plan.source_complete,
                    required_version=report['required_version'])
        output=args.get('output_path')
        if output is None:return dict(result,python=python)
        try:
            path=Path(output).expanduser().absolute()
            if not output or path.suffix.lower()!='.py' or path==plan.input_path or A.reserved(path,S,journals=True):
                P.bad('invalid_output_path','Choose a new Python (.py) file on the manager, distinct from the scenario.')
            if path.exists() or path.is_symlink():P.bad('output_exists','The Python output already exists. Choose another path.')
            target=A.Destination(Path(path.anchor),path)
            with A.DirectoryLease(target,create=False) as lease:
                published=lease.publish(data)
            result.update(saved=True,path=str(path))
            registry=A.current()
            if registry is not None:
                try:
                    info,digest=A.file_info(path)
                    if A.stamp(info)!=A.stamp(published) or digest!=hashlib.sha256(data).hexdigest():
                        A.fail('artifact_changed','The generated Python file changed after publication.')
                    result.update(registry.publish_copy(path,info,digest,None,path.name,time.monotonic()+10))
                except Exception:
                    result['artifact_error']='The file was saved, but its HTTP artifact receipt is unavailable.'
            return result
        except (P.ScenarioError,A.ArtifactError,OSError,ValueError,RuntimeError) as exc:
            return dict(ok=False,converted=True,saved=False,code=getattr(exc,'code','scenario_write_failed'),
                        error=str(exc),python=python,source_complete=plan.source_complete)
    except P.ScenarioError as exc:
        return dict(exc.result(),converted=False)
    finally:
        if plan:
            if charge:R.release(plan.registry,charge)
            plan.release()


def execute(client,step,bindings=None):
    """Python-only entry; all live actions use the same selected runtime."""
    import _runtime as S
    import _scenario_checks as C
    from testpilot import ActionError,Element
    class RecordedElement(Element):
        def call(self,action,**arguments):
            token=S.tc1c.STRICT_COMPOSITION.set(True)
            try:
                with S._form_observation.input_witness():
                    addr=self.address
                    S._element_observation.witness_original(S,addr['key'],addr['handle'],self._lineage)
                    return super().call(action,**arguments)
            finally:S.tc1c.STRICT_COMPOSITION.reset(token)
    kind=step.get('kind') if isinstance(step,dict) else None
    action='execute_recorded_step'
    plan=None;registry=None;charge=0
    execution=S._execution.set(client._runtime)
    try:
        def plain(value,depth=0):
            if depth>P.MAX_DEPTH*4+16:P.bad('invalid_scenario','Recorded data is nested too deeply.')
            if type(value) is dict:
                for k,v in value.items():
                    if type(k) is not str:P.bad('invalid_scenario','Recorded property names must be strings.')
                    plain(v,depth+1)
            elif type(value) is list:
                for v in value:plain(v,depth+1)
            elif value is not None and type(value) not in (str,int,float,bool):
                P.bad('invalid_scenario','Use typed literal data in recorded steps.')
            elif type(value) is float and not math.isfinite(value):
                P.bad('invalid_scenario','Recorded numbers must be finite.')
        plain(step)
        registry=_reference_files.registry(S)
        requested=R.cost(step)*8+4096
        if not R.reserve(registry,requested):P.bad('resource_limit','The recorded step exceeds the configured working budget.')
        charge=requested
        if not isinstance(step,dict) or type(step.get('schema_version')) is not int or step['schema_version']!=1:
            P.bad('invalid_scenario','Unknown recorded-step schema.')
        if kind=='resolve_target':
            if set(step)!={'schema_version','kind','target','receiver'} or step['receiver'] not in ('form','field','table'):
                P.bad('invalid_scenario','Invalid recorded target.')
            target=_target(step['target'])
            if _target_mode(target)!=step['receiver']:P.bad('invalid_scenario','The recorded target receiver is inconsistent.')
            for i,(tag,attrs) in enumerate(target):
                error=P.ci_locator_error(S,tag,attrs,target[:i]) or P.form_locator_error(S,tag,attrs,target[:i])
                if error:P.bad('invalid_scenario',error)
        elif kind=='requirements':
            if set(step)!={'schema_version','kind','minimum_version'}:P.bad('invalid_scenario','Invalid scenario requirements.')
            P.version_tuple(step['minimum_version'])
        else:
            plan=make_plan(S,step)
        if bindings is not None and (type(bindings) is not dict or any(not isinstance(k,str) or type(v) is not C.Binding for k,v in bindings.items())):
            P.bad('invalid_scenario','Use the fresh bindings dictionary of the generated test.')
        with client._access(action):
            if client._closed:P.bad('client_closed','Create a new Client after close().')
            runtime=client._runtime
            entry=runtime.pool.select(offline=True)
            if entry is None:P.bad('not_connected','Connect to a test client first.')
            state=entry.state;c=state.get('client')
            if c is None:P.bad('not_connected','Connect to a test client first.')
            version,_=P.known_version(state)
            if version is None:P.bad('platform_version_unknown','Connect with an explicit or detected platform version.')
            if kind=='requirements':
                if P.version_tuple(version)<P.version_tuple(step['minimum_version']):
                    P.bad('unsupported_platform_version','The scenario requires a newer platform.',available_since=step['minimum_version'],connected_version=version)
                return dict(ok=True)
            if kind=='resolve_target':
                if P.version_tuple(version)<P.version_tuple(P.BASE_VERSION):
                    P.bad('unsupported_platform_version','Scenario target discovery is unavailable on this platform.',
                          available_since=P.BASE_VERSION,connected_version=version)
                stamp=P.transport(c)
                token=S._execution.set(runtime)
                try:
                    with runtime.pool.use(entry,action=action):
                        if state.get('client') is not c or P.transport(c)!=stamp:P.bad('connection_changed','The recorded target owner changed.')
                        with S._refs.observation(c):
                            obj=Replay.target(S,c,target,receiver=step['receiver'])
                            lineage={k:v.get('handle') for k,v in (S._refs.observed(c) or {}).items()}
                        return RecordedElement(client,obj,lineage=lineage)
                finally:S._execution.reset(token)
            report=plan.report(version)
            if not report['ok']:raise ActionError(action,report)
            if any(getattr(n,'bind_targets',None) for n in plan.steps) and bindings is None:
                P.bad('invalid_scenario','This recorded close requires a run-local bindings dictionary.')
            if bindings is not None and any(v.client is not c or v.stamp!=P.transport(c) or v.scope_id!=id(bindings) for v in bindings.values()):
                P.bad('connection_changed','The recorded bindings belong to another client generation.')
            token=P.PREPARED.set((plan,c,P.transport(c)))
            binding_token=C.EXTERNAL_BINDINGS.set(bindings)
            try:
                return client.call('run_scenario',strict=True,result_mode='full')
            finally:
                C.EXTERNAL_BINDINGS.reset(binding_token)
                P.PREPARED.reset(token)
    except ActionError:raise
    except P.ScenarioError as exc:raise ActionError(action,exc.result()) from None
    except (TypeError,ValueError,KeyError,RuntimeError,OSError,S._checks.Failure,S._reference_state.C.Failure) as exc:
        raise ActionError(action,dict(ok=False,code=getattr(exc,'code','recorded_step_failed'),error=str(exc))) from exc
    finally:
        if plan:plan.release()
        if charge:R.release(registry,charge)
        S._execution.reset(execution)
