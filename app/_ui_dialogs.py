"""Strict, addressed MessageBox / ErrorWindow answers."""
import time
import re

import guids as G
import tc1c
import _ui_operations as U
import _check_matching as M
import _code_execution

DIALOG_FORMS=frozenset({'MessageBox','ErrorWindow'})
SELECTORS=('confirm','button_name','button_title')


def validate(args,mode,*,chain=False):
    args=dict(args)
    address=('ref',) if mode=='id' else ('key','handle')
    allowed=set(SELECTORS)|{'timeout','expected_question','optional',*address}
    if set(args)-allowed:
        U.fail('invalid_arguments','Use only answer_dialog parameters.',
               unexpected_parameters=sorted(set(args)-allowed))
    selectors=[k for k in SELECTORS if args.get(k) is not None]
    if len(selectors)!=1:
        U.fail('invalid_arguments','Supply exactly one of confirm, button_name or button_title.')
    selector=selectors[0]
    if selector=='confirm':
        if type(args[selector]) is not bool:
            U.fail('invalid_arguments','confirm must be a boolean.')
    elif not isinstance(args[selector],str) or not args[selector]:
        U.fail('invalid_arguments',selector+' must be a nonempty string.')
    addr={k:args[k] for k in address if args.get(k) is not None}
    if addr:
        U.address(addr,mode)
    if args.get('expected_question') is not None:
        args['expected_question']=U.text_rule(args['expected_question'],'expected_question')
    if chain and not addr and args.get('expected_question') is None:
        U.fail('invalid_arguments','In execute_actions identify the question with expected_question or an observed dialog address.')
    if args.get('optional') is not None and type(args['optional']) is not bool:
        U.fail('invalid_arguments','optional must be a boolean.')
    args['optional']=bool(args.get('optional'))
    args['timeout']=U.time_value(args.get('timeout'),5,zero=True)
    return args


def known(state):
    root,active,forms=state
    if any(not form or not (form.get('form_name') or form.get('multiple_forms')) for form in forms.values()):
        U.fail('dialog_state_unavailable','A secondary window cannot be classified as a work form or a standard dialog.')
    dialogs=[key for key,form in forms.items() if form and form.get('form_name') in DIALOG_FORMS]
    if dialogs and (len(dialogs)!=1 or not active or active['key']!=dialogs[0]):
        U.fail('dialog_state_unavailable','More than one dialog, or a non-active dialog, is present.')
    return forms.get(active['key']) if active and active['key'] in dialogs else None


def _clip(value,limit):
    if value is None:return None,False
    if not M.safe_text(value):return None,True
    # Limit UTF-16 code units (native strings), not just codepoints.
    raw=value.encode('utf-16-le')
    if len(raw)<=2*limit:return value,False
    return raw[:2*limit].decode('utf-16-le','ignore'),True


def public(dialog):
    if dialog is None:return None
    out={k:v for k,v in dialog.items() if k not in ('_buttons','_question','_form')}
    out['question'],cut=_clip(dialog['_question'],8192)
    if cut:out['question_truncated']=True
    buttons=[]
    for button in dialog['_buttons']:
        if button['visible'] is not True:
            continue
        row=dict(name=button.get('name'),title=button.get('title'),
                 enabled=button['enabled'])
        row['title'],cut=_clip(row['title'],500)
        if cut:row['title_truncated']=True
        buttons.append(row)
    out['buttons']=buttons
    return out


def read(scope,state=None):
    state=scope.windows(all_forms=True) if state is None else state
    roots,active,forms=state
    form=known(state)
    if form is None:
        if not active or _code_execution.protected(scope.c,active['key']):
            U.fail('dialog_state_unavailable','No addressable active work window could be confirmed.')
        if active['class']=='SecondaryFrame' and (not forms.get(active['key']) or not forms[active['key']].get('form_name') and not forms[active['key']].get('multiple_forms')):
            U.fail('dialog_state_unavailable','The active window form could not be identified.')
        return None
    items=scope.structure(form['key'])
    if len(items)>256:
        U.fail('dialog_state_unavailable','The standard dialog structure is too large.')
    name='Message' if form['form_name']=='MessageBox' else 'ErrorInfo'
    questions=[o for o in items if o.get('class')=='Decoration' and o.get('name')==name
               and o['key'].startswith(form['key']+'.')]
    question=questions[0].get('title') if len(questions)==1 else None
    if not M.safe_text(question) or question in ('',name):
        question=None
    candidates=[o for o in items if o.get('class')=='Button' and o['key'].startswith(form['key']+'.')]
    if form['form_name']=='MessageBox':
        candidates=[o for o in candidates if re.fullmatch(r'Button[0-9]+',o.get('name') or '')
                    and '.Group[Buttons].Button[' in o['key']]
    obs=scope.observation()
    buttons=[]
    for obj in candidates:
        try:
            visible=obs.flag(obj,G.CURRENT_VISIBLE)
        except (tc1c.OperationError, U.Failure) as exc:
            visible=None
        except Exception:
            scope.guard()
            visible=None
        if visible is not False:
            try:enabled=obs.flag(obj,G.CURRENT_ENABLE)
            except Exception:
                scope.guard()
                enabled=None
        else:
            enabled=False
        buttons.append(dict(obj,visible=visible,enabled=enabled))
    # Recheck the exact form/active instance after all reads used for the answer.
    if not U.same(scope.active(raw=True),active) or not U.same(scope.form_of(active),form):
        U.fail('dialog_changed','The dialog changed during observation.')
    return {**active,'kind':'message_box' if form['form_name']=='MessageBox' else 'error_window',
            'form_name':form['form_name'],'_form':form,'_question':question,'_buttons':buttons}


def _fingerprint(dialog):
    return (dialog['key'],dialog.get('handle'),dialog['_form']['key'],dialog['_form'].get('handle'),
            dialog['_question'],[(o['key'],o.get('handle'),o.get('title'),o.get('visible'),o.get('enabled'))
                                 for o in dialog['_buttons']])


def choose(dialog,args,*,chain=False):
    info=public(dialog)
    expected=args.get('expected_question')
    if expected is not None and M.match_text(expected,dialog['_question']) is not True:
        U.fail('question_mismatch' if dialog['_question'] is not None else 'dialog_state_unavailable',
               'The current dialog does not match expected_question.',dialog=info)
    if args.get('button_title') is not None:
        matches=[o for o in dialog['_buttons'] if o.get('title')==args['button_title'] and o['visible'] is not False]
    else:
        name=args.get('button_name')
        if name is None:name='Button0' if args.get('confirm') else 'Button1'
        matches=[o for o in dialog['_buttons'] if o.get('name')==name]
    if not matches:
        U.fail('dialog_button_not_found','No matching dialog button.',dialog=info)
    if len(matches)!=1:
        U.fail('dialog_button_ambiguous','The button selection is ambiguous; use its technical name.',dialog=info)
    button=matches[0]
    if button['visible'] is False:
        U.fail('dialog_button_hidden','The selected technical button is hidden.',dialog=info)
    if button['visible'] is not True or button['enabled'] is not True or not M.safe_text(button.get('title')):
        U.fail('dialog_button_unavailable','The selected button is not confirmed visible and enabled.',dialog=info)
    if chain and dialog['kind']=='error_window' and button.get('name') in ('Restart','Finish'):
        U.fail('invalid_arguments','Use a separate explicit action for application termination or restart.',dialog=info)
    if dialog['_question'] is None:
        U.fail('dialog_state_unavailable','The dialog message could not be read.',dialog=info)
    return button


def answer(scope,args,*,target=None,chain=False,initial=None,expected_roots=None,expected_form=None,expected_owner=None):
    R,c=scope.S,scope.c
    out=dict(ok=False,status='refused',answered=None,button_name=None,question=None,dialog_closed=None)
    duration=args['timeout']
    end=min(scope.deadline,time.monotonic()+duration) if duration else scope.deadline
    try:
        dialog=initial
        read_cost=0.
        while True:
            scope.guard()
            if dialog is None:
                begun=time.monotonic()
                dialog=read(scope)
                read_cost=max(read_cost,time.monotonic()-begun)
            if dialog is not None:
                break
            if target:
                # A previously observed exact dialog cannot be substituted.
                U.fail('dialog_not_found','The addressed dialog is not active.')
            now=time.monotonic()
            if duration==0 or 0<=end-now<=.005:
                if args.get('optional'):
                    return dict(out,ok=True,status='absent')
                U.fail('dialog_not_found','No active standard dialog was observed.')
            if now>=end:
                U.fail('ui_operation_timeout','The dialog observation exceeded the requested timeout.')
            scope.sleep(min(.1,(end-now)/2))
        out['dialog']=public(dialog)
        out['question']=out['dialog']['question']
        if target and not U.same(target,dialog):
            U.fail('unexpected_dialog','The active dialog is not the addressed instance.',dialog=public(dialog))
        if expected_form is not None and not U.same(expected_form,dialog['_form']):
            U.fail('dialog_changed','The originally observed dialog form was replaced.',dialog=public(dialog))
        button=choose(dialog,args,chain=chain)
        begun=time.monotonic()
        fresh=read(scope)
        read_cost=max(read_cost,time.monotonic()-begun)
        if fresh is None or _fingerprint(fresh)!=_fingerprint(dialog):
            U.fail('dialog_changed','The dialog or its buttons changed before clicking.',dialog=public(fresh))
        button=choose(fresh,args,chain=chain)
        out['button_name']=button['name']
        if expected_roots is not None and U.signature(scope.roots())!=expected_roots:
            U.fail('window_changed','The window collection changed before the automatic save-dialog answer.')
        if expected_owner is not None:scope.confirm_owner(*expected_owner)
        track_start=len(getattr(c,'_track',None) or [])
        with scope.permit_answer(button,fresh,expected_roots,expected_owner):
            for kind in ('action','commit'):
                response=c.send_cmd(G.CLICK,button['key'],kind=kind,middle=b'',handle=button.get('handle'))
                if not response.get('ok'):
                    U.fail('dialog_answer_refused','The client did not accept the dialog answer.')
        U.record_dialog_answer(scope,button,track_start)
        out.update(answered=button['title'],status='unknown')
        R._state['window_key']=None
        # Do not click a second dialog and do not infer closure from focus alone.
        while True:
            roots=scope.roots()
            if fresh['key'] not in roots:
                out.update(ok=True,status='answered',dialog_closed=True)
                R._scenario_draft_capture.answered(R,c,button['key'],out['question'])
                # The original closure is confirmed even if a subsequent
                # diagnostic cannot describe the newly active window.
                try:
                    if scope.deadline-time.monotonic()<=max(.05,read_cost):
                        out['next_dialog_unavailable']='deadline'
                    else:
                        following=read(scope)
                        if following:
                            out['next_dialog']=public(following)
                except Exception as exc:
                    out['next_dialog_unavailable']=U.result_error(exc).get('code')
                return out
            if not U.same(fresh,roots[fresh['key']]):
                U.fail('dialog_close_unverified','The dialog address was reused; closure is unknown.')
            now=time.monotonic()
            if duration==0 or end-now<=.005:
                out['dialog_closed']=False
                U.fail('dialog_not_closed','The answer was accepted but the dialog remains open.')
            scope.sleep(min(.1,(end-now)/2))
    except Exception as exc:
        error=U.result_error(exc)
        if out['answered'] is not None or scope.unknown or scope.pair is not None:
            out['status']='unknown'
            if out['answered'] is not None and out['dialog_closed'] is None:
                error=dict(error,code='dialog_close_unverified')
        out.update(error)
        return out
