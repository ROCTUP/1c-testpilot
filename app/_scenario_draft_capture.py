"""Connect durable recording to the existing action and UILOG lifecycles."""

from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass, replace
import re
import xml.etree.ElementTree as ET

import guids as G
import tc1c
import _scenario_draft as D


CURRENT = ContextVar('scenario_draft_action', default=None)
REPLAY = ContextVar('scenario_draft_replay', default=None)
CONTROL = frozenset(('launch_client', 'connect', 'disconnect', 'stop_client', 'wait_client_ready',
                     'record_start', 'record_finish', 'record_cancel', 'record_pause', 'record_resume'))
FILE_COMMANDS = frozenset((G.SET_FILE_DIALOG_RESULT, G.CLEAR_FILE_DIALOG_RESULT))


class Witness:
    """Track only effects that reached the sending boundary, with correlated replies."""

    def __init__(self, client, mutates, begin=None, *, single_action=()):
        self.client = client
        self.mutates = mutates
        self.begin = begin
        self.single_action = single_action
        self.reset()

    def reset(self):
        self.frame = None
        self.pair = None
        self.accepted = 0
        self.uncertain = False
        self.sent = False
        self.committed = set()

    @property
    def unknown(self):
        return self.uncertain or self.pair is not None

    def prepare(self, client, guid, key, kind):
        if client is self.client and self.begin is not None and self.mutates(guid):
            self.begin()

    def sending(self, client, guid, key, kind):
        if client is self.client and self.mutates(guid):
            self.frame = guid, key, kind
            self.sent = True

    def finished(self, client, guid, key, kind, *, result=None, error=None):
        if client is not self.client or self.frame != (guid, key, kind):
            return
        self.frame = None
        if error is not None:
            if not isinstance(error, tc1c.OperationError) or not error.correlated or self.pair is not None:
                self.uncertain = True
            return
        raw = result.get('raw', b'')
        status = tc1c.decode_operation_status(raw, guid, expected_receiver=key) if raw else None
        correlated = status == 0 and tc1c.result_end(raw) >= 0
        short_ack = kind == 'commit' and (self.pair == (guid, key) or guid in FILE_COMMANDS) and tc1c._strict_commit_ack(raw)
        if not result.get('ok') or not (correlated or short_ack):
            self.uncertain = True
            return
        if kind == 'action' and guid not in self.single_action:
            if self.pair is not None:
                self.uncertain = True
            self.pair = (guid, key)
        else:
            if kind == 'commit' and guid not in FILE_COMMANDS and self.pair != (guid, key):
                self.uncertain = True
            if self.pair == (guid, key):
                self.pair = None
            self.accepted += 1
            self.committed.add(guid)


class Progress:
    def __init__(self, S, client, replay):
        self.client = client
        self.mutates = S._synth_is_mutator
        self.witness = Witness(client,self.mutates,single_action=S._ui_operations.SINGLE_ACTION)
        self.summary = replay.summary
        self.group = None
        self.completed = None
        self.prepared_form = False

    @contextmanager
    def capture(self):
        progress = REPLAY.set(self)
        observers = tc1c.SCENARIO_WITNESSES.set((*tc1c.SCENARIO_WITNESSES.get(), self.witness))
        try:
            yield
        finally:
            tc1c.SCENARIO_WITNESSES.reset(observers)
            REPLAY.reset(progress)

    def enter(self, group):
        if self.group != group:
            if self.group is not None:
                self.completed = self.group[0]
            self.group = group
            self.witness.reset()

    def result(self, original):
        details = dict(self.summary)
        ok = original['ok'] and not self.witness.unknown
        if self.group is not None:
            details['started_through_step'] = self.group[0]
            if ok:
                self.completed = self.group[0]
            else:
                details['stopped_step'], details['stopped_group_id'] = self.group
        if self.completed is not None:
            details['completed_through_step'] = self.completed
        if self.prepared_form:
            details['context'] = 'prepared_form'
        output = {key:value for key,value in original.items() if key not in ('steps','last_failed_step')}
        output.update(ok=ok,draft=details)
        if not ok:
            if self.witness.unknown:
                output.update(code='outcome_unknown', outcome_unknown=True,
                              error='Inspect the effect of this step before replaying it again.')
            else:
                last = original.get('steps', ())
                if last:
                    output.setdefault('code',last[-1].get('code') or 'scenario_step_failed')
                    output.setdefault('error',last[-1].get('error') or 'The selected scenario step did not complete.')
        return output


@dataclass(frozen=True)
class Pending:
    kind: str
    mark: int
    windows: int
    key: str | None = None
    origin: str | None = None
    file_queue: bool = False


class Action:
    def __init__(self, S, client, name, writer):
        self.S = S
        self.client = client
        self.writer = writer
        self.name = name
        self.state = S._state.data()
        self.track = self.state['rec_track']
        self.mark = len(self.track)
        self.windows = len(self.state.get('rec_recorded_windows', ()))
        self.losses = len(self.state.get('rec_known_losses', ()))
        self.native_errors = len(self.state.get('rec_native_errors', ()))
        self.witness = Witness(client,self.mutates,self.begin,single_action=S._ui_operations.SINGLE_ACTION)
        self.intent = None
        self.dialog = None
        self.answer = None
        self.external = False
        self.external_confirmed = False
        self.blocked = None
        self.completed_inputs = set()

    def mutates(self, guid):
        # Checks temporarily suppress recording during their own observation.
        return (not self.state.get('rec_internal_pause') and
                not (self.name=='get_user_message_texts' and guid==G.CLOSE_USER_MESSAGES_PANEL) and
                self.S._synth_is_mutator(guid))

    def owns(self):
        from _scenario_recording import owner_stamp

        return (self.state.get('rec_draft') is self.writer and self.state.get('client') is self.client and
                self.state.get('rec_owner_stamp') == owner_stamp(self.client))

    def begin(self):
        if not self.owns():
            D.fail('connection_changed', 'The recording owner changed before the action was sent.')
        if self.intent is None:
            carry = self.writer.pending
            values = dict(action=self.name)
            if carry is not None:
                values['group'] = self.writer.index.groups[-1].id
            try:
                self.intent = self.writer.append('intent', **values)
            except D.DraftError as exc:
                self.blocked = exc
                raise

    def saving_error(self, result, exc=None):
        if not isinstance(result, dict):
            return result
        details = exc.result() if isinstance(exc, D.DraftError) else dict(
            ok=False, code='scenario_draft_write_failed', error=str(exc or self.writer.error))
        details.setdefault('draft', self.writer.summary)
        if not self.witness.sent and not self.external:
            return dict(result, **details)
        return dict(result, draft_recording=details)

    def complete(self, result):
        if self.blocked is not None:
            return self.saving_error(result, self.blocked)
        if not self.owns():
            if self.intent is not None and isinstance(result, dict):
                return dict(result, draft_recording=dict(ok=False, code='connection_changed',
                    error='The recording owner changed. Inspect the scenario draft before retrying.',
                    draft=self.writer.summary))
            return result
        if self.writer.error is not None:
            if self.intent is not None or capture_failed(result):
                return self.saving_error(result)
            return result
        try:
            return self.save(result)
        except (D.DraftError, ValueError, OSError, UnicodeError) as exc:
            self.writer.error = str(exc)
            return self.saving_error(result, exc)

    def save(self, result):
        from _scenario_recording import reserve, release, cost

        change = self.track[self.mark:]
        if self.name=='get_user_message_texts':
            change=[entry for entry in change if entry[0]!=G.CLOSE_USER_MESSAGES_PANEL]
            self.track[self.mark:]=change
        new_losses = (len(self.state.get('rec_known_losses', ())) > self.losses or
                      len(self.state.get('rec_native_errors', ())) > self.native_errors)
        overflow = self.state['rec_budget'].overflow
        changed = any(g == self.S._scenario_checks.STEP or self.S._synth_is_mutator(g)
                      and g not in self.S._ui_operations.RECORD_MARKERS for g, _, _, _ in change)
        dependency_resolved = bool(self.writer.pending and self.writer.pending.key in self.completed_inputs)
        if self.intent is None and not (changed or new_losses or self.external or dependency_resolved):
            return result
        carry = self.writer.pending
        if self.intent is not None and not self.witness.accepted and not self.witness.unknown and not (
                changed or new_losses or self.external):
            self.writer.append('result', intent=self.intent, status='omitted')
            return result
        if carry is not None and self.intent is None:
            # A recorded check is part of the still open action, in its actual order.
            self.begin()
        mark = carry.mark if carry is not None else self.mark
        seen_windows = carry.windows if carry is not None else self.windows
        pending, reason = completion(self, result if isinstance(result, dict) else {}, carry)
        if self.witness.unknown or self.external and not self.external_confirmed:
            status, reason = 'outcome_unknown', 'test_client_result_unknown'
        elif (overflow or self.external and self.name == 'send_keys' or
              new_losses and not recognized_answer(self, carry) or self.S._synth_unhandled(change)):
            status, reason = 'incomplete', 'recording_coverage_incomplete'
        elif pending is not None:
            status = 'awaiting_completion'
        elif reason:
            status = 'incomplete'
        else:
            status = 'recorded'
        values = dict(status=status)
        if reason:
            values['reason'] = reason
        anchors = {}
        if status == 'recorded':
            tracked = self.track[mark:]
            work = cost(tracked) * 6 + 4096
            budget = self.state['rec_budget'].registry
            if not reserve(budget, work):
                values.update(status='incomplete', reason='resource_limit')
            else:
                try:
                    try:
                        fragment = self.xml(tracked, carry)
                        if fragment is None:
                            values.update(status='incomplete', reason='dialog_order_unrepresentable')
                        elif not len(ET.fromstring(fragment)):
                            values.update(status='incomplete', reason='no_replayable_action')
                        else:
                            bindings = close_bindings(tracked, self.state.get('rec_recorded_windows', ())[seen_windows:], mark)
                            anchors = close_signatures(self.S, fragment, bindings)
                            values.update(xml=fragment, bindings=bindings)
                    except (ET.ParseError,ValueError,IndexError):
                        values.update(status='incomplete',reason='invalid_recording_xml')
                finally:
                    release(budget, work)
        if self.intent is None:
            self.writer.append('step', action=self.name, **values)
        else:
            self.writer.append('result', intent=self.intent, **values)
        self.writer.close_anchors.update(anchors)
        self.writer.pending = pending if values['status'] == 'awaiting_completion' else None
        if values['status'] in ('outcome_unknown', 'incomplete') and isinstance(result, dict):
            return dict(result, draft_recording=dict(ok=False, code=values['status'], draft=self.writer.summary))
        return result

    def xml(self, tracked, carry):
        confirms = None
        if recognized_answer(self, carry):
            key, answer = self.answer
            close = next((i for i, (g, k, _, phase) in enumerate(tracked)
                          if g == G.CLOSE and k == carry.origin and phase == 'action'), None)
            click = next((i for i, (g, k, _, phase) in enumerate(tracked)
                          if g == G.CLICK and k == key and phase == 'action'), None)
            if close is None or click is None or close >= click:
                return None
            markers = self.S._ui_operations.RECORD_MARKERS
            if any(phase != 'commit' and guid not in markers and self.S._synth_is_mutator(guid)
                   for guid, _, _, phase in tracked[close+1:click]):
                return None
            confirms = (close, click, answer)
        return self.S._synth_uilog(tracked, locators=getattr(self.writer, 'locators', None), confirmed_answer=confirms)


def capture_failed(result):
    return isinstance(result, dict) and result.get('code') == 'scenario_draft_write_failed'


def close_bindings(tracked, witnesses, mark=0):
    positions = {i + mark: ordinal for ordinal, i in enumerate(
        i for i, (guid, _, _, phase) in enumerate(tracked) if guid == G.CLOSE and phase == 'action')}
    return {entry['binding_id']: positions[entry['index']] for entry in witnesses if entry['index'] in positions}


def close_signatures(S, fragment, bindings):
    if not bindings:
        return {}
    plan = S._scenario_uilog.parse(S,fragment,link_checks=False)
    try:
        closes = [node for node in plan.steps if node.tag=='close']
        return {key:dict(ordinal=closes[i].index,location=closes[i].location,
                         signature=S._scenario_checks.signature(closes[i])) for key,i in bindings.items()}
    finally:
        plan.release()


def recognized_answer(scope, pending):
    return (pending is not None and pending.kind == 'dialog' and scope.answer is not None and
            scope.answer[0].split('.', 1)[0] == pending.key)


def completion(scope, result, pending):
    """Only combine the concrete dependent operations still open on this owner."""
    client, action = scope.client, scope.name
    file_queue = getattr(client,'_file_dialog_queue',None)!='clean' and (
        G.SET_FILE_DIALOG_RESULT in scope.witness.committed or
        pending is not None and (pending.kind=='file' or pending.file_queue))
    input_key = getattr(client,'_pending_text_input',None) if G.INPUT_TEXT in scope.witness.committed else None
    mark, windows = (pending.mark,pending.windows) if pending is not None else (scope.mark,scope.windows)
    if not result.get('ok') and (scope.witness.accepted or scope.external) and not (
            scope.dialog is not None and result.get('code')=='window_not_closed'):
        return None, 'action_incomplete'
    if pending is not None:
        if pending.kind == 'dialog':
            if recognized_answer(scope, pending) and result.get('ok'):
                if file_queue or input_key:
                    return None, 'dialog_has_unfinished_dependencies'
                return None, None
            if not scope.witness.sent and not scope.external:
                return pending, 'dialog_answer_required'
            return None, 'dialog_answer_unconfirmed'
        if pending.kind == 'input':
            current = getattr(client, '_pending_text_input', None)
            if current == pending.key:
                return replace(pending,file_queue=file_queue), 'input_unfinished'
            directly_resolved = (result.get('ok') and result.get('target')==pending.key and
                                  action in ('input_text','cancel_edit','clear','end_edit_current_area',
                                             'choose_from_drop_list','execute_choice_from_choice_list'))
            if current is None and (pending.key in scope.completed_inputs or directly_resolved):
                if file_queue:
                    return Pending('file',mark,windows), 'file_dialog_queue_pending'
                return None, None
            return None, 'input_completion_unconfirmed'
    if scope.dialog is not None:
        dialog, origin = scope.dialog
        return Pending('dialog', mark, windows, dialog, origin,file_queue), 'dialog_answer_required'
    if input_key and result.get('edit_finished') is not True:
        return Pending('input',mark,windows,input_key,file_queue=file_queue), 'input_unfinished'
    if file_queue:
        return Pending('file',mark,windows), 'file_dialog_queue_pending'
    if scope.witness.committed & scope.S._CONFIRM_ACTIONS and result.get('ok') and result.get('dialog_answered') is None:
        if result.get('deleted') is not True:
            return None, 'row_confirmation_unverified'
    return None, None


def current(client):
    scope = CURRENT.get()
    return scope if scope is not None and scope.client is client else None


def input_finished(client, key):
    scope=current(client)
    if scope is not None:
        scope.completed_inputs.add(key)


def transition_error(S, client, action):
    writer=S._state.get('rec_draft')
    if (writer is not None and client is not None and action not in CONTROL and
            S._state.get('rec_transition') is not None):
        return dict(ok=False,code='recording_state_unknown',draft=writer.summary,
                    error='Wait for the pending recording operation before acting.',
                    suggested_action='wait_client_ready')


def run(S, client, action, invoke):
    refusal=transition_error(S,client,action)
    if refusal is not None:
        return refusal
    writer = S._state.get('rec_draft')
    if (writer is None or writer.index.mode != 'synth' and writer.error is None or client is None or action in CONTROL or
            CURRENT.get() is not None or not S._state.get('rec_active') or
            S._state.get('rec_paused_track') is not None or S._state.get('rec_track') is None):
        return invoke()
    scope = Action(S, client, action, writer)
    token = CURRENT.set(scope)
    observers = tc1c.SCENARIO_WITNESSES.set((*tc1c.SCENARIO_WITNESSES.get(), scope.witness))
    try:
        try:
            result = invoke()
        except D.DraftError as exc:
            return scope.saving_error(dict(ok=False), exc)
        except (OSError, RuntimeError) as exc:
            result = scope.complete(dict(ok=False,code='operation_failed',error=str(exc)))
            if result.get('draft_recording') or scope.blocked is not None:
                return result
            raise
        except BaseException:
            scope.complete(None)
            raise
        return scope.complete(result)
    finally:
        tc1c.SCENARIO_WITNESSES.reset(observers)
        CURRENT.reset(token)


def observe_objects(S, client, objects):
    writer = S._state.get('rec_draft')
    if writer is None or writer.index.mode != 'synth' or S._state.get('client') is not client:
        return
    for obj in objects:
        key = obj.get('key')
        if not key:
            continue
        if obj.get('class') in ('ManagedForm', 'UnmanagedForm') and obj.get('form_name'):
            writer.locators[key] = obj['form_name']
        elif obj.get('class') in ('SecondaryFrame', 'MainFrame'):
            url = obj.get('url') or ''
            if stable_url(url):
                writer.locators[key] = url


def stable_url(url):
    return isinstance(url,str) and re.fullmatch(r'e1cib/data/[^?#]+\?ref=[0-9a-fA-F-]+',url) is not None


def recorded_object(url):
    return CURRENT.get() is not None and stable_url(url)


def native_writer(S, client):
    writer=S._state.get('rec_draft')
    if (writer is not None and writer.index.mode=='native' and
            S._state.get('client') is client and getattr(client,'_track',None) is not None):
        return writer


def native_closed(S, client, window):
    writer=native_writer(S,client)
    if writer is not None:
        writer.native_open_closes.pop(window['key'],None)
        title=window.get('title')
        if title:
            writer.native_closed_titles[title]=writer.native_closed_titles.get(title,0)+1


def closing(S, client, initial, remaining, key):
    scope = current(client)
    writer=native_writer(S,client)
    if scope is None and writer is None:
        return
    previous = {w.get('key') for w in initial}
    dialogs = [w['key'] for w in remaining if w.get('key') and w['key'] not in previous and
               w.get('title') in ('1С:Предприятие', '1C:Enterprise') and not w.get('url')]
    if len(dialogs) == 1:
        if scope is not None:
            scope.dialog = dialogs[0], key
        if writer is not None:
            writer.native_open_closes[key]=dialogs[0]
    elif writer is not None:
        writer.native_open_closes[key]=None


def answered(S, client, key, question):
    import _window_closing

    scope = current(client)
    if question not in _window_closing.SAVE_QUESTIONS:
        return
    match = re.search(r'\.Group\[Buttons\]\.Button\[Button([01])\]$', key)
    if match:
        if scope is not None:
            scope.answer = (key, 'true' if match[1] == '0' else 'false')
        writer=native_writer(S,client)
        if writer is not None:
            dialog=key.split('.',1)[0]
            for window, observed in list(writer.native_open_closes.items()):
                if observed==dialog:
                    writer.native_open_closes.pop(window)


def before_external(client):
    scope = current(client)
    if scope is not None and not scope.state.get('rec_internal_pause'):
        scope.begin()
        scope.external = True


def confirm_external(client):
    scope = current(client)
    if scope is not None and scope.external:
        scope.external_confirmed = True


def finish(S, client, result):
    """Persist the confirmed Finish and materialize an export only for a complete draft."""
    import _scenario_replay as replay
    import _scenario_uilog as uilog

    state = S._state.data()
    writer = state['rec_draft']
    mode = writer.index.mode
    out = dict(ok=True, mode=mode, capture_id=state['rec_capture_id'],
               record_checks=bool(state.get('rec_record_checks')), finish_confirmed=True,
               recording_complete=False, draft=writer.summary)
    if writer.error is not None:
        return dict(out, ok=False, code='scenario_draft_write_failed', error=writer.error)
    try:
        values = {}
        if mode == 'native':
            capture = S._assemble_recording(client, result, confirmed=True)
            xml = capture.get('uilog')
            if not capture.get('recording_complete') or xml is None:
                values.update(status='incomplete', reason='native_recording_incomplete')
                out['lost_actions'] = capture.get('lost_actions', [])
            else:
                native = uilog.parse(S, xml)
                try:
                    replay.close_pair(native)
                    last = next((node for node in reversed(native.steps) if node.tag!=S._scenario_checks.TAG),None)
                    terminal_close = last is not None and last.tag=='close' and last.get('confirm') is None
                    known_close = False
                    if terminal_close:
                        caption=next((a.get('caption') for kind,a in last.ancestors if kind=='window'),None)
                        matching=sum(node.tag=='close' and any(kind=='window' and a.get('caption')==caption
                                     for kind,a in node.ancestors) for node in native.steps)
                        known_close=matching==writer.native_closed_titles.get(caption)
                    if not native.report()['ok']:
                        values.update(status='incomplete', reason='native_steps_unsupported')
                    elif getattr(client, '_file_dialog_queue', None) == 'pending':
                        values.update(status='incomplete', reason='file_dialog_queue_pending')
                    elif writer.native_open_closes or terminal_close and not known_close:
                        values.update(status='incomplete', reason='native_close_unconfirmed')
                    elif not native.steps:
                        values.update(status='omitted')
                    else:
                        tracked = state['rec_track']
                        values.update(status='recorded', xml=xml, bindings=close_bindings(
                            tracked, state.get('rec_recorded_windows', ())))
                finally:
                    native.release()
        writer.append('finish', session=writer.index.session, **values)
        out['draft'] = writer.summary
        plan, xml = D.compile_draft(S, writer.stream, writer.path, writer.stamp, export=True)
        try:
            report = plan.report()
            if not report['ok']:
                return dict(out, ok=False, code='recording_incomplete',
                            error='The scenario draft did not pass static validation.', issues=report['issues'])
            return dict(out, uilog=xml, recording_complete=True)
        finally:
            plan.release()
    except (D.DraftError, uilog.ScenarioError, ValueError, OSError) as exc:
        error = exc.result() if isinstance(exc, (D.DraftError, uilog.ScenarioError)) else dict(
            ok=False, code='scenario_draft_write_failed', error=str(exc))
        return dict(out, **error)
