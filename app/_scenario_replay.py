"""Live resolution and guarded operations shared by recorded scenario routes."""
from contextlib import contextmanager
import time

import guids as G
import tc1c
import _checks
import _code_execution
import _ui_operations as U
import _ui_dialogs as D
import _window_closing as W
import _scenario_uilog as P
import _refs
from _scenario_draft_capture import REPLAY


def refuse(code,message,**details):
    raise P.ScenarioError(code,message,**details)


def target(S,c,ancestors,*,receiver=None):
    """Resolve a literal technical locator in a fresh, complete active-form tree.

    Older logs have neither a technical form name nor a class. Their caption
    may contain an object value, so only an unambiguous work form is admissible.
    """
    parts=[(tag,attrs) for tag,attrs in ancestors if tag not in ('window','form')]
    if parts and 'ciPath' in parts[-1][1]:
        if receiver not in (None,'field') or parts[-1][0] not in ('FormField','FormButton'):
            refuse('invalid_scenario','The recorded CI receiver is inconsistent.')
        error=P.ci_locator_error(S,*ancestors[-1],ancestors[:-1])
        if error:refuse('invalid_scenario',error)
        obj=S._command_interface_element(c,parts[-1][1]['ciPath'],strict=True)
        if not obj:refuse('ref_unavailable','The recorded command-interface element is missing or ambiguous.')
        return obj
    window=S._window(c)
    if not window.get('key') or _code_execution.protected(c,window['key']):
        refuse('active_window_unavailable','No addressable work window is active.')
    object_url=next((a['objectUrl'] for t,a in ancestors if t=='window' and a.get('objectUrl')),None)
    if object_url and window.get('url') != object_url:
        refuse('recorded_window_mismatch','Open the recorded object before replaying this step.')
    rows=S._search_objects(c,window['key'],strict=True)
    forms=[o for o in rows if o.get('class') in ('ManagedForm','UnmanagedForm') and
           S._collection_parent(o['key'])==window['key']]
    technical=next((a.get('form_name') for t,a in ancestors if t=='form' and a.get('form_name')),None)
    if technical:forms=[o for o in forms if o.get('form_name')==technical]
    if len(forms)!=1:refuse('form_unavailable','The recorded work form is missing or ambiguous.')
    form=forms[0];parent=form
    progress=REPLAY.get()
    if progress is not None and not object_url:
        progress.prepared_form=True
        title=next((a.get('title') for t,a in ancestors if t=='form'),None)
        if not technical and title and not any(ch.isdigit() or ch=='*' for ch in title):
            if title not in (form.get('title'),window.get('title')):
                refuse('recorded_window_mismatch','Open the matching form before replaying this step.')
    if parts and 'formPath' in parts[-1][1]:
        tag,attrs=parts[-1]
        error=P.form_locator_error(S,tag,attrs,ancestors[:-1])
        if error or receiver not in (None,'field'):
            refuse('invalid_scenario',error or 'The recorded form receiver is inconsistent.')
        key=form['key']+attrs['formPath']
        live=S._ref_live_object(c,key)
        if not live or live.get('key')!=key or not live.get('handle') or live.get('class')!=S._key_class(key):
            refuse('recorded_target_unavailable','The recorded receiver is missing or ambiguous.',name=attrs['name'],receiver=tag)
        return live
    for tag,attrs in parts:
        name=attrs.get('name')
        # Some native group wrappers only describe layout; named groups and
        # tables are never skipped or replaced by a globally matching leaf.
        if tag in P.GROUPS and not name:continue
        if not name:refuse('invalid_scenario','A recorded receiver is missing its name.')
        classes={
            'FormTable':('Table',),'FormButton':('Button',),
            'FormItemAddition':('Additional',),'FormDecoration':('Decoration',),
            'FormField':('EditField','Additional','Decoration','Button','Group','Table'),
        }.get(tag,('Group',) if tag in P.GROUPS else ())
        if tag=='FormField' and parent.get('class')=='Table':classes=('EditField',)
        matches=[o for o in rows if o.get('name')==name and o.get('class') in classes
                 and o['key'].startswith(parent['key']+'.')]
        if parent.get('class')=='Table' or tag=='FormItemAddition':
            expected=parent['key'] if parent.get('class')=='Table' else None
            matches=[o for o in matches if S._table_owner(o['key'])==expected]
        elif tag!='FormField' and tag!='FormTable':
            matches=[o for o in matches if not S._table_owner(o['key'])]
        if len(matches)!=1:
            refuse('recorded_target_unavailable','The recorded receiver is missing or ambiguous.',name=name,receiver=tag)
        parent=matches[0]
    # A layout wrapper may contain a form-level navigation command in an
    # old log. Its lineage is verified above; the receiver remains the form.
    if receiver=='form':parent=form
    if not parent.get('handle'):
        refuse('ref_unavailable','The recorded receiver has no confirmed handle.')
    if receiver and receiver not in ('form','field','table'):
        refuse('invalid_scenario','Unknown recorded receiver.')
    fresh=S._ref_live_object(c,parent['key'])
    if not fresh or fresh.get('handle')!=parent.get('handle'):
        refuse('ref_unavailable','The recorded receiver changed during resolution.')
    return parent


def relative_target(S,c,locator):
    window=S._cell_window(c)
    forms=[o for o in S._search_objects(c,window,strict=True)
           if o.get('class')=='ManagedForm' and o.get('form_name')==locator['form_name']]
    if len(forms)!=1:refuse('form_unavailable','The recorded source form is missing or ambiguous.')
    key=forms[0]['key']+locator['path']
    obj=S._ref_live_object(c,key)
    if not obj or not obj.get('handle') or not (key==forms[0]['key'] or key.startswith(forms[0]['key']+'.')):
        refuse('ref_unavailable','The recorded source is no longer available.')
    return obj


@contextmanager
def scope(S,c,action,seconds=15.):
    pool=S._connection_pool();state=S._state.data()
    entry=next((e for e in pool.entries.values() if e.state is state),None)
    w=_checks.Admission(pool,entry,state,c,getattr(c,'s',None),
                        getattr(c,'_transport_epoch',0),getattr(c,'sess',None),
                        time.monotonic()+pool.wait_timeout)
    request=U.Request(action,{},'off',(),time.monotonic()+seconds,witness=w)
    with U.scoped(S,request) as operation:
        yield operation


def close_pair(plan):
    """Recognize only immediately adjacent, structurally recorded Save/No."""
    windows=[n for n in plan.root.iter() if n.tag=='ClientApplicationWindow']
    for i,(w,following) in enumerate(zip(windows,windows[1:])):
        if not w.children or w.children[-1].tag!='close':continue
        close=w.children[-1]
        if 'confirm' in close.attrib or close.params.get('native_only'):continue
        if len(following.children)!=1 or following.children[0].tag!='Form':continue
        form=following.children[0]
        if form.get('form_name') not in (None,'MessageBox') or form.get('title') not in (None,'',following.get('caption')):continue
        leaf=form
        groups=[]
        while len(leaf.children)==1 and leaf.children[0].tag in P.GROUPS:
            leaf=leaf.children[0]
            groups.append(leaf.get('name'))
        if groups!=['Content','BottomGroup','Buttons']:continue
        if len(leaf.children)!=1:continue
        button=leaf.children[0]
        if button.tag!='FormButton' or button.get('name')!='Button1' or button.get('title') not in ('Нет','No'):
            continue
        if tuple(x.tag for x in button.children) not in (('click',),('activate','click')):continue
        if following.get('caption') not in ('1С:Предприятие','1C:Enterprise'):continue
        close.close_pair=(following,button,button.children)


def _standard_save_button(dialog,want):
    no=W.save_no(dialog)
    if no is None:refuse('unexpected_dialog','The close request did not open a verified standard save question.')
    if not want:return no
    return D.choose(dialog,dict(button_title='Да' if no['title']=='Нет' else 'Yes'))


def verify_close_context(node, window, windows):
    recorded = next((attrs for kind, attrs in node.ancestors if kind == 'window'), {})
    url = recorded.get('objectUrl')
    caption = recorded.get('caption')
    property_name = 'url' if url else 'title'
    expected = url or caption
    if expected:
        matches = {w['key'] for w in windows if w.get(property_name) == expected}
        if window.get(property_name) != expected or window['key'] not in matches:
            refuse('recorded_window_mismatch', 'Open the recorded window before replaying this close.')
        if len(matches) != 1:
            refuse('recorded_window_ambiguous', 'More than one open window matches the recorded close.')
    if not url:
        REPLAY.get().prepared_form = True


def guarded_close(S,c,node,on_step,*,bind=None,bound_key=None):
    """Close one instance, optionally answer the one recorded save question.

    The separate native click is not an invitation to answer an arbitrary
    Button1. Keep the source request, accepted question and original owner
    in the same guarded operation.
    """
    pair=getattr(node,'close_pair',None)
    want=False if pair else node.params.get('confirm')
    with scope(S,c,'close_windows') as sc:
        before=sc.windows(all_forms=True)
        roots,active,forms=before
        if D.known(before):refuse('unexpected_dialog','Answer the existing dialog before closing a work window.')
        criteria=node.params.get('criteria')
        matches=[o for o in roots.values() if all((o.get(k) or '')==v for k,v in criteria.items())] if criteria else [active] if active else []
        if bound_key is not None:matches=[o for o in roots.values() if o['key']==bound_key]
        if len(matches)!=1:refuse('window_unavailable','The recorded window is missing or ambiguous.')
        owner=matches[0]
        if not criteria and bound_key is None and REPLAY.get() is not None:
            verify_close_context(node, owner, roots.values())
        if not W.working(sc,before,owner):
            refuse('invalid_window','The recorded close is not a working form.')
        owner_form=forms.get(owner['key'])
        if bind:bind(owner,owner_form)
        out,state=W.close_request(sc,owner,form=owner_form,initial_state=before)
        if out.get('ok'):
            if pair:
                out.update(ok=False,code='recorded_dialog_missing',error='The original window closed without the recorded save question.')
            return out
        if want is None or out.get('code')!='window_not_closed' or out.get('close_request_accepted') is not True or not state:
            return out
        stage=None
        try:
            dialog=D.read(sc,state)
            if not dialog or dialog['key'] in roots or not U.same(owner,state[0].get(owner['key'])):
                refuse('unexpected_dialog','The original close did not open the recorded dialog.')
            if U.signature(state[0])!=U.signature(roots)|{(dialog['key'],dialog.get('handle'))}:
                refuse('window_changed','Unexpected windows changed during the close.')
            button=_standard_save_button(dialog,want)
            if pair:
                following,recorded,actions=pair
                if button.get('name')!=recorded.get('name') or button.get('title')!=recorded.get('title') or dialog.get('title')!=following.get('caption'):
                    refuse('recorded_dialog_changed','The recorded save-dialog button or window has changed.')
                if not button['key'].endswith('.Group[Content].Group[BottomGroup].Group[Buttons].Button['+recorded.get('name')+']'):
                    refuse('recorded_dialog_changed','The recorded save-dialog button has a different technical parent chain.')
                # The result of the request is provisional until the answer proves
                # disappearance. Preserve all original leaf steps in the receipt.
                if actions[0].tag=='activate':
                    stage='activate'
                    sc.start_step('activate',{})
                    with sc.permit_answer(button,dialog,U.signature(state[0]),(owner,owner_form),method=G.ACTIVATE):
                        for kind in ('action','commit'):
                            if not c.send_cmd(G.ACTIVATE,button['key'],kind=kind,middle=b'',handle=button['handle']).get('ok'):
                                refuse('dialog_activation_refused','The recorded dialog button could not be activated.')
                    on_step(actions[0],dict(ok=True,target=button['name'],action='activate'))
                    stage='click'
                    fresh=D.read(sc)
                    if fresh is None or D._fingerprint(fresh)!=D._fingerprint(dialog):
                        refuse('dialog_changed','The recorded dialog changed after activation.')
                    dialog=fresh
            stage='click'
            sc.start_step('answer_dialog',{})
            answer=D.answer(sc,dict(button_name=button['name'],expected_question=dialog['_question'],timeout=5.),
                            target=dialog,initial=dialog,expected_roots=U.signature(state[0]),
                            expected_form=dialog['_form'],expected_owner=(owner,owner_form))
            if not answer.get('ok'):return dict(answer,close_request_accepted=True,recorded_answer_failure=stage)
            now=sc.roots()
            if owner['key'] in now or dialog['key'] in now:
                return dict(ok=False,code='window_not_closed',error='The original recorded window or dialog is still open.',close_request_accepted=True,recorded_answer_failure=stage,dialog_answered=button['title'])
            if set(now)!=set(roots)-{owner['key']}:
                return dict(ok=False,code='window_changed',error='Unexpected windows changed after answering the save question.',close_request_accepted=True,recorded_answer_failure=stage,dialog_answered=button['title'])
            S._forget_closed_window(c,owner['key'])
            return dict(ok=True,closed=owner['key'],close_request_accepted=True,dialog_answered=button['title'])

        except Exception as exc:
            details=exc.result() if isinstance(exc,P.ScenarioError) else U.result_error(exc)
            return dict(out,**{**details,'ok':False,'close_request_accepted':True,'recorded_answer_failure':stage})


def confirmation_before(S,c):
    with scope(S,c,'answer_dialog') as sc:
        state=sc.windows(all_forms=True)
        if D.known(state):refuse('unexpected_dialog','An existing dialog blocks the recorded table operation.')
        return state


def table_source(S,c,action,key,operation,want,*,unmark=False):
    """Source action and its optional answer share a guarded native scope."""
    public={'deleteRow':'delete_row','deleteRows':'delete_rows','copyRow':'copy_row','switchRowDeleteMark':'switch_row_delete_mark'}[action]
    with scope(S,c,public) as sc:
        before=sc.windows(all_forms=True)
        roots,owner,forms=before
        if D.known(before) or not owner or U.window_key(key)!=owner['key']:
            refuse('unexpected_dialog','The recorded table must belong to the active working form without a dialog.')
        form=forms.get(owner['key']) or sc.form_of(owner)
        if not form or not key.startswith(form['key']+'.'):
            refuse('inactive_form','The recorded table owner is not confirmed.')
        sc.start_step(public,{})
        with sc.working_form(owner,form):
            result=operation()
        if not isinstance(result,dict):result=dict(ok=bool(result))
        if result.get('ok') and want is not None:
            confirmed=table_confirmation(S,c,before,action,want,unmark=unmark)
            result.update(confirmed)
        return result


def table_confirmation(S,c,before,action,want,*,unmark=False):
    """Never answer an unrelated/preexisting question after a recorded row command."""
    if want is None:return dict(ok=True)
    with scope(S,c,'answer_dialog') as sc:
        roots,owner,forms=before
        end=time.monotonic()+(3. if action=='switchRowDeleteMark' else 2.)
        while True:
            now=sc.windows(all_forms=True)
            dialog=D.read(sc,now)
            if dialog:break
            if U.signature(now[0])!=U.signature(roots) or not U.same(now[1],owner):
                refuse('window_changed','The recorded table command changed windows unexpectedly.')
            if time.monotonic()>=end:return dict(ok=True,dialog_answered=None)
            sc.sleep(min(.1,max(0,end-time.monotonic())))
        if dialog['key'] in roots or not owner or not U.same(owner,now[0].get(owner['key'])):
            refuse('unexpected_dialog','The recorded table command did not open a new owned question.')
        if U.signature(now[0])!=U.signature(roots)|{(dialog['key'],dialog.get('handle'))}:
            refuse('window_changed','Unexpected windows changed before confirmation.')
        q=dialog['_question']
        mark=S._is_mark_deletion_question(q);unmarked=S._is_unmark_deletion_question(q)
        ordinary_delete=q in ('Удалить строку?', 'Удалить текущую строку?', 'Удалить выделенные строки?', 'Delete row?', 'Delete the current row?', 'Delete selected rows?')
        ordinary_copy=q in ('Скопировать строку?', 'Скопировать текущую строку?', 'Copy row?', 'Copy the current row?')
        allowed=(ordinary_copy if action=='copyRow' else mark or unmarked if action=='switchRowDeleteMark'
                 else unmarked if unmark else mark or ordinary_delete)
        if not allowed:refuse('question_mismatch','The recorded row confirmation is not the expected standard question.',dialog=D.public(dialog))
        titles=('Да','Yes') if want else ('Нет','No')
        candidates=[b for b in dialog['_buttons'] if b.get('title') in titles and b.get('visible') is True and b.get('enabled') is True]
        if len(candidates)!=1:refuse('dialog_button_unavailable','The recorded answer is not confirmed.')
        sc.start_step('answer_dialog',{})
        return D.answer(sc,dict(button_name=candidates[0]['name'],expected_question=q,timeout=5.),
                        target=dialog,initial=dialog,expected_roots=U.signature(now[0]),
                        expected_form=dialog['_form'],expected_owner=(owner,forms.get(owner['key'])))
