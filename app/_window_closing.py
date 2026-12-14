"""Close exact working windows without implicit saving or unknown answers."""
import time

import guids as G
import tc1c
import _ui_operations as U
import _ui_dialogs as D
import _check_observation as O
import _code_execution


def editor(scope,window,form=None):
    """Read the current editor of this exact form without activating it."""
    R,c=scope.S,scope.c
    if window is None:
        U.fail('edit_state_unavailable','The active editor could not be identified.')
    if _code_execution.protected(c,window['key']):
        U.fail('service_form_protected','The active window belongs to the service.')
    if form is None:
        form=scope.form_of(window)
    keys=[getattr(c,'_pending_text_input',None),*getattr(c,'_pending_area_edits',())]
    keys=[k for k in keys if k and U.window_key(k)==window['key']]
    if not form:
        if window['class'] in ('MainFrame','HomePage') and not keys:
            return None
        U.fail('edit_state_unavailable','The window has no confirmed managed form.')
    if form['class']!='ManagedForm' or form.get('form_name') in D.DIALOG_FORMS:
        U.fail('edit_state_unavailable','The current editor is not a normal managed form.')
    obs=scope.observation()
    obs.form_obj,obs.window=form,window
    obs.nodes={o['key']:o for o in scope.structure(form['key'])}
    obs.nodes[form['key']]=form
    current=obs.current()
    if current is None:
        if keys:U.fail('edit_state_unavailable','A pending editor no longer matches the current item.')
        return None
    table_key=current['key'] if current['class']=='Table' else R._table_owner(current['key'])
    if table_key:
        target=obs.require_object(obs.nodes,table_key,cls='Table')
        editing=obs.flag(target,G.CURRENT_MODE_IS_EDIT)
        if editing:
            return 'row',target
    elif current.get('type')=='InputField':
        target=current
        editing=obs.text(target,'edit_text')!=obs.text(target,'presentation')
        if editing or target['key'] in keys:
            return 'field',target
    elif current.get('type')=='SpreadsheetDocumentField':
        target=current
        editing=obs.flag(current,G.CURRENT_MODE_IS_EDIT_FIELD)
        if editing:
            return 'area',target
    elif current.get('type') in ('TextDocumentField','FormattedDocumentField','HTMLDocumentField') or (
            current['class']=='EditField' and current.get('type') is None):
        U.fail('edit_state_unavailable','Finish document input and focus a normal element first.')
    if keys:
        U.fail('edit_state_unavailable','A previous pending editor could not be accounted for.')
    return None


def active_editor(scope,state):
    active=state[1]
    if not active:
        U.fail('edit_state_unavailable','No active work window could be confirmed.')
    return editor(scope,active,state[2].get(active['key']))


def working(scope,state,obj):
    if obj['class']!='SecondaryFrame' or obj.get('is_main') or obj.get('home_page') or _code_execution.protected(scope.c,obj['key']):
        return False
    form=state[2].get(obj['key'])
    if not form or not (form.get('form_name') or form.get('multiple_forms')):
        U.fail('window_state_unavailable','A secondary window could not be classified.',window=obj)
    if form.get('form_name') in D.DIALOG_FORMS:
        return False
    if form['class']!='ManagedForm':
        U.fail('unsupported_element_type','A working window has no supported managed form.',window=obj)
    return True


def close_request(scope,target,*,wait=1.,form=None,initial_state=None):
    """One exact Close pair. Its receipt is distinct from disappearance."""
    R,c=scope.S,scope.c
    out=dict(ok=False,target=target['key'],closed=None,close_request_accepted=False)
    before=scope.windows(all_forms=True)
    if initial_state is not None and scope.changes(initial_state,before):
        U.fail('window_changed','The original collection changed before the close request.')
    if not U.same(before[0].get(target['key']),target):
        U.fail('window_unavailable','The addressed window is no longer open.')
    import _scenario_checks
    track_start=len(getattr(c,'_track',None) or [])
    witness=_scenario_checks.capture_close(R,c,target,track_start,was_active=U.same(before[1],target))
    try:
        with scope.permit_close(target,form,before):
            for kind in ('action','commit'):
                r=c.send_cmd(G.CLOSE,target['key'],kind=kind,middle=b'')
                if not r.get('ok'):
                    U.fail('close_refused','The native close request was refused.')
                if kind=='action' and getattr(c,'_track',None) is not None and len(c._track)>track_start:
                    # Reuse the established synth window-title descriptor.
                    import json
                    attrs={a:target.get(f) or '' for a,f in (('targetTitle','title'),('targetClass','class'),('targetUrl','url'))}
                    c._track[-1]=(G.CLOSE,target['key'],b'window:'+json.dumps(attrs).encode('utf8'),'action')
    except Exception as exc:
        out.update(U.result_error(exc))
        if scope.unknown or scope.pair:out['close_request_accepted']=None
        return out,None
    _scenario_checks.accepted_close(R,c,witness)
    out['close_request_accepted']=True
    R._state['window_key']=None
    end=min(scope.deadline,time.monotonic()+wait)
    try:
        while True:
            state=scope.windows(all_forms=True)
            closed=target['key'] not in state[0]
            if closed:
                scope.closed[target['key']]=target
                R._forget_closed_window(c,target['key'])
                out['closed']=target['key']
            if not closed and not U.same(target,state[0][target['key']]):
                U.fail('window_state_unavailable','The original window address was reused.')
            dialog=D.known(state)
            changes=scope.changes(before,state)
            new_dialog=state[1]['key'] if dialog and state[1]['key'] not in before[0] else None
            unexpected=(any(o['key']!=target['key'] for o in changes.get('closed',[]))
                        or any(o['key']!=new_dialog for o in changes.get('opened',[]))
                        or not closed and not dialog and not U.same(before[1],state[1]))
            if unexpected:
                out.update(ok=False,code='window_changed',error='An unexpected window transition occurred while closing.',
                           window_changes=changes)
                return out,state
            if closed:
                out['ok']=True
                return out,state
            if dialog is not None or time.monotonic()+.1>=end:
                out.update(code='window_not_closed',error='The window is still open; inspect its dialog or editor.')
                return out,state
            scope.sleep(.1)
    except Exception as exc:
        error=U.result_error(exc)
        out.update(error,code='close_unverified',verification_error=error.get('code'))
        return out,None


def close_one(scope,args):
    state=scope.windows(all_forms=True)
    key=args.get('key')
    target=state[0].get(key) if key else state[1]
    if target is None or not working(scope,state,target):
        U.fail('invalid_window','In a chain close_window requires a working SecondaryFrame.')
    if D.known(state):
        U.fail('unexpected_dialog','Answer the active dialog before closing a working window.')
    return close_request(scope,target,form=state[2].get(target['key']),initial_state=state)


SAVE_QUESTIONS=frozenset({
    'Данные были изменены. Сохранить изменения?',
    'Сохранить изменения?',
    'Data has been changed. Save changes?',
    'Data has been changed. Do you want to save the changes?',
    'Data have been changed. Save changes?',
    'Data has been modified. Save changes?',
    'Data have been modified. Save changes?',
    'Save changes?', 'Do you want to save changes?',
})


def save_no(dialog):
    if not dialog or dialog['kind']!='message_box' or dialog['_question'] not in SAVE_QUESTIONS:
        return None
    if any(b['visible'] is None for b in dialog['_buttons']):
        return None
    buttons=[b for b in dialog['_buttons'] if b['visible']]
    names={b.get('title') for b in buttons}
    if len(names)!=len(buttons) or names not in ({'Да','Нет'},{'Да','Нет','Отмена'},{'Yes','No'},{'Yes','No','Cancel'}):
        return None
    return next((b for b in buttons if b.get('title') in ('Нет','No') and b['enabled'] is True),None)


def run(scope,args,mode=None):
    R,c=scope.S,scope.c
    mode=scope.request.mode if mode is None else mode
    out=dict(ok=False,complete=False,closed_count=0,remaining_count=None,closed=[],remaining=[],excluded=[],
             closed_by_other_effect=[])
    initial=state=None
    selected=[]
    current=None
    processed=set()
    try:
        # Resolve all literal refs even if the window is not selected.
        windows=None if args.get('windows') is None else [scope.resolve(a,mode) for a in args['windows']]
        exclude=[scope.resolve(a,mode) for a in args.get('exclude') or []]
        initial=state=scope.windows(all_forms=True)
        roots=initial[0]
        def exact(addr):
            obj=roots.get(addr['key'])
            if not obj or addr.get('handle') is not None and addr['handle']!=obj.get('handle'):
                U.fail('window_unavailable','A requested or excluded window is not open.',window=addr)
            return obj
        excluded={exact(a)['key'] for a in exclude}
        out['excluded']=[roots[k] for k in roots if k in excluded]
        if windows is None:
            selected=[obj for obj in roots.values() if obj['key'] not in excluded and working(scope,state,obj)]
        else:
            wanted=[exact(a) for a in windows]
            if len({o['key'] for o in wanted})!=len(wanted):
                U.fail('invalid_arguments','Duplicate window addresses.')
            for obj in wanted:
                if not working(scope,state,obj):
                    U.fail('invalid_window','Only working SecondaryFrame windows can be closed.',window=obj)
            selected=[o for o in wanted if o['key'] not in excluded]
        if len(selected)>100:
            U.fail('too_many_windows','Select at most 100 working windows per call.')
        if not selected:
            out.update(ok=True,complete=True,remaining_count=0)
            return out
        if D.known(state):
            U.fail('unexpected_dialog','Answer the existing dialog explicitly before closing windows.',dialog=D.public(D.read(scope,state)))
        remaining={o['key']: (i,o) for i,o in enumerate(selected)}
        current_keys=set(remaining)
        if state[1] and state[1]['key'] not in current_keys and active_editor(scope,state):
            U.fail('input_pending','The active unselected window has unfinished input.')
        while remaining:
            scope.guard()
            active=state[1]
            key=active['key'] if active and active['key'] in remaining else next(iter(remaining))
            index,target=remaining.pop(key)
            current=dict(window=target,initial_index=index,modified_before=None,pending_input_cancelled=None,
                         activated=False,close_request_accepted=False,closed=False,
                         authorization=args['on_modified'],save_dialog_answer=None,data_outcome='unknown')
            form=scope.form_of(target)
            if not form or form['class']!='ManagedForm':
                U.fail('window_state_unavailable','The working form is no longer available.')
            if not U.same(form,initial[2].get(key)):
                U.fail('window_changed','The working form selected at the start was replaced.')
            obs=scope.observation()
            modified=obs.flag(form,G.CURRENT_MODIFIED)
            current['modified_before']=modified
            if modified and args['on_modified']=='stop':
                U.fail('window_modified','A selected window has unsaved modifications.')
            edit=editor(scope,target,form)
            if edit and args['on_pending_input']=='stop':
                U.fail('input_pending','A selected window has unfinished input.')
            # Only a selected window can receive an activation or cancellation.
            if not U.same(active,target) and (edit or modified and args.get('answer_save_dialogs')):
                if active_editor(scope,state):
                    U.fail('input_pending','The current window has unfinished input; switching would change it.')
                with scope.working_form(target,form):
                    for kind in ('action','commit'):
                        r=c.send_cmd(G.ACTIVATE,target['key'],kind=kind,middle=b'')
                        if not r.get('ok'):U.fail('window_activation_refused','The selected window could not be activated.')
                current['activated']=True
                fresh=scope.windows(all_forms=True)
                _unexpected(scope,out,state,fresh,allowed_close=set(),allowed_open=set())
                if not U.same(fresh[1],target):
                    U.fail('window_activation_refused','The selected window did not become active.')
                state=fresh
                edit=editor(scope,target,form)
            if edit:
                kind,obj=edit
                action={'row':'end_edit_row','field':'cancel_edit','area':'end_edit_current_area'}[kind]
                if R._blocked_by_version(action,c):
                    U.fail('unsupported_platform_version','The required editor cancellation is unavailable.')
                kwargs=dict(key=obj['key'],handle=obj['handle'])
                if kind!='field':kwargs['cancel']=True
                with scope.working_form(target,form):
                    result=R._ACTIONS[R._ACTION_GROUP[action]][action](**kwargs)
                if not result.get('ok'):
                    U.fail(result.get('code','input_cancel_refused'),result.get('error','Could not cancel the editor.'),cause=result)
                fresh=scope.windows(all_forms=True)
                _unexpected(scope,out,state,fresh,allowed_close=set(),allowed_open=set())
                state=fresh
                if not U.same(state[1],target) or editor(scope,target,form):
                    U.fail('input_cancel_unverified','The original editor did not demonstrably stop.')
                current['pending_input_cancelled']=True
            # Recheck changed form/editor and the policy after activation/cancel.
            modified=obs.flag(form,G.CURRENT_MODIFIED)
            current['modified_before']=modified
            if modified and args['on_modified']=='stop':
                U.fail('window_modified','The selected form changed before closing.')
            if editor(scope,target,form):
                U.fail('input_pending','The original editor is still active.')
            if not U.same(state[1],target) and active_editor(scope,state):
                U.fail('input_pending','Closing could disturb another active editor.')
            prior=state
            receipt,state=close_request(scope,target,form=form,initial_state=prior)
            current['close_request_accepted']=receipt['close_request_accepted']
            current['closed']=receipt.get('closed')==key
            if state is None:
                U.fail(receipt.get('code','close_unverified'),receipt.get('error','The close result could not be verified.'))
            dialog_form=D.known(state)
            new_dialog=state[1]['key'] if dialog_form and state[1]['key'] not in prior[0] else None
            _unexpected(scope,out,prior,state,allowed_close={key},allowed_open={new_dialog} if new_dialog else set())
            if not receipt['ok']:
                if receipt.get('code')!='window_not_closed':
                    U.fail(receipt.get('code','close_unverified'),receipt.get('error','Close could not be verified.'),
                           **({'window_changes':receipt['window_changes']} if 'window_changes' in receipt else {}))
                dialog=D.read(scope,state) if dialog_form else None
                no=save_no(dialog)
                if (args.get('answer_save_dialogs') and args['on_modified']=='discard' and modified
                        and U.same(prior[1],target) and new_dialog and no and key in state[0]):
                    if not U.same(state[0].get(key),target) or not U.same(state[2].get(key),form):
                        U.fail('window_changed','The original working form changed before its save-dialog answer.')
                    answer=D.answer(scope,dict(button_name=no['name'],expected_question=dialog['_question'],
                            timeout=max(0,scope.deadline-time.monotonic()),optional=False),
                            target=dialog,initial=dialog,expected_roots=U.signature(state[0]),
                            expected_owner=(target,form))
                    current['save_dialog_answer']=answer.get('answered')
                    if not answer.get('ok'):
                        U.fail(answer.get('code','dialog_answer_refused'),answer.get('error','The save answer was not confirmed.'),cause=answer)
                    new_state=scope.windows(all_forms=True)
                    second=D.known(new_state)
                    allowed={new_state[1]['key']} if second and new_state[1]['key'] not in state[0] else set()
                    _unexpected(scope,out,state,new_state,allowed_close={key,new_dialog},allowed_open=allowed)
                    state=new_state
                    current['closed']=key not in state[0]
                    if current['closed']:
                        scope.closed[key]=target
                        R._forget_closed_window(c,key)
                    if second:
                        if current['closed']:
                            out['closed'].append(current);processed.add(key);current=None
                        U.fail('unexpected_dialog','A second dialog remains open.',dialog=D.public(D.read(scope,state)))
                else:
                    U.fail('unexpected_dialog' if dialog else 'window_not_closed',
                        'The close request was accepted; explicitly answer its dialog.' if dialog else receipt['error'],
                        **({'dialog':D.public(dialog)} if dialog else {}))
            if not current['closed']:
                U.fail('window_not_closed','The original working window is still open.')
            out['closed'].append(current);processed.add(key);current=None
            if D.known(state):
                U.fail('unexpected_dialog','A new dialog remains open.',dialog=D.public(D.read(scope,state)))
            if remaining and state[1] and state[1]['key'] not in remaining and active_editor(scope,state):
                U.fail('input_pending','An unselected active window has unfinished input.')
        out.update(ok=True,complete=True)
    except Exception as exc:
        out.update(U.result_error(exc))
        if current is not None:
            out['blocked_window']=current
            if current['closed']:
                out['closed'].append(current)
                processed.add(current['window']['key'])
    if initial is not None:
        try:
            final=scope.windows(all_forms=True)
            # Preserve independent side effects even when the last command
            # failed while verifying its target.
            for k,old in initial[0].items():
                if k not in final[0] and k not in processed and not (current and current['window']['key']==k and current['closed']):
                    if not any(o['key']==k for o in out['closed_by_other_effect']):out['closed_by_other_effect'].append(old)
            if out['closed_by_other_effect']:
                out.update(ok=False,complete=False)
                out.setdefault('code','window_changed')
                out.setdefault('error','Other windows disappeared during closing.')
            if state is not None and (extra:=scope.changes(state,final)) and (extra.get('opened') or extra.get('closed')):
                out.update(ok=False,complete=False,window_changes=extra)
                out.setdefault('code','window_changed')
                out.setdefault('error','The root windows changed before the final observation.')
            reused=[o for o in selected if o['key'] in final[0] and not U.same(o,final[0][o['key']])]
            out['remaining']=[final[0][o['key']] for o in selected if U.same(o,final[0].get(o['key']))]
            out['remaining_count']=None if reused else len(out['remaining'])
            if reused:
                out.update(ok=False,complete=False)
                out.setdefault('code','window_changed')
                out.setdefault('error','An original window address was reused; its closure is not confirmed.')
            out['active_window']=final[1]
        except Exception as exc:
            out.update(ok=False,complete=False,remaining_count=None)
            out.setdefault('code',U.result_error(exc).get('code','window_state_unavailable'))
            out.setdefault('error','The final window collection could not be verified.')
    out['closed_count']=len(out['closed'])
    return out


def _unexpected(scope,out,before,after,*,allowed_close,allowed_open):
    changes=scope.changes(before,after)
    bad_closed=[o for o in changes.get('closed',[]) if o['key'] not in allowed_close]
    bad_open=[o for o in changes.get('opened',[]) if o['key'] not in allowed_open]
    if bad_closed or bad_open:
        out['closed_by_other_effect'].extend(o for o in bad_closed if o not in out['closed_by_other_effect'])
        U.fail('window_changed','Other windows changed during closing; no further Close was sent.',window_changes=changes)
