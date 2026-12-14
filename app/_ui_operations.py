"""Admission, exact observations and effect accounting for composed UI actions.

This is not a scenario interpreter or a second transport. The active scope owns
one connection and its deadline; native handlers retain their own semantics.
"""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import inspect
import json
import math
import time

from pydantic import TypeAdapter, ValidationError

import guids as G
import tc1c
import _checks
import _check_matching as M
import _check_observation as O
import _connections
import _connection_readiness
import _code_execution
import _refs
import _snapshots
import _find_pages


GROUPS = {
    'execute_actions': 'tc_scenario', 'answer_dialog': 'tc_window',
    'close_windows': 'tc_window', 'close_function_panel': 'tc_window',
    'open_file': 'tc_window', 'answer_file_dialog': 'tc_window',
    'set_file_dialog_result': 'tc_app', 'set_file_dialog_results': 'tc_app',
    'get_report_settings': 'tc_form', 'set_report_settings': 'tc_form',
}
NEW = frozenset(GROUPS) - {'answer_dialog', 'set_file_dialog_result'}
DIALOG_OPTIONS = ('button_name', 'button_title', 'expected_question', 'optional',
                  'ref', 'key', 'handle')
REQUEST = ContextVar('ui_operation_request', default=None)
BOUND = ContextVar('ui_bound_step', default=None)


class Failure(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code, self.details = code, details

    def result(self):
        return dict(ok=False, code=self.code, error=str(self), **self.details)


def fail(code, message, **details):
    raise Failure(code, message, **details)


def result_error(exc):
    if isinstance(exc, (_checks.Failure, Failure, tc1c.OperationError,
                        tc1c.UnsettledAction, tc1c.ConnectionFailure, tc1c.TemporaryFileAnswerPending)):
        return exc.result()
    if isinstance(exc, _code_execution.Failure):
        return exc.result
    if isinstance(exc, (_refs.RefError, _connections.ConnectionError, _snapshots.Failure)):
        return dict(ok=False, code=exc.code, error=str(exc), **getattr(exc, 'details', {}))
    if isinstance(exc, TimeoutError):
        return dict(ok=False, code='ui_operation_timeout', error=str(exc))
    if isinstance(exc, (OSError, RuntimeError, ValueError, TypeError)):
        details = getattr(exc, 'details', {})
        if isinstance(details, dict) and details.get('ok') is False:
            return details
        return dict(ok=False, code=getattr(exc, 'code', 'ui_operation_failed'), error=str(exc))
    return dict(ok=False, code='ui_operation_failed', error=str(exc) or type(exc).__name__)


def enhanced(action, args):
    return (action in NEW or action == 'answer_dialog' and
            any(args.get(k) is not None for k in DIALOG_OPTIONS) or
            action == 'set_file_dialog_result' and args.get('append') is not None)


def time_value(value, default, *, zero=False):
    value = default if value is None else value
    if (type(value) not in (int, float) or not 0 <= value <= 3600 or
            not zero and value == 0):
        fail('invalid_timeout', 'timeout must be a finite number of seconds in the supported range.')
    return value


def typed(annotation, value, name):
    try:
        return _checks._plain(TypeAdapter(annotation).validate_python(value, strict=True))
    except (ValueError, TypeError, ValidationError):
        fail('invalid_arguments', 'Invalid parameter: ' + name + '. Use the selected action schema.',
             invalid_parameters=[name])


def text_rule(value, name):
    value = typed(M.TextExpectation, value, name)
    if isinstance(value, dict) and value.get('match') == 'numeric':
        fail('invalid_arguments', name + ' requires a text comparison.')
    return value


def plain_json(value, limit=1024*1024):
    def visit(v, depth=0):
        if depth > 32:
            fail('invalid_arguments', 'Arguments are nested too deeply.')
        if type(v) is dict:
            for k, item in v.items():
                if type(k) is not str:
                    fail('invalid_arguments', 'Object property names must be strings.')
                visit(item, depth+1)
        elif type(v) is list:
            for item in v:
                visit(item, depth+1)
        elif v is not None and type(v) not in (str, int, float, bool):
            fail('invalid_arguments', 'Use JSON values in action arguments.')
    visit(value)
    try:
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf8')) > limit:
            fail('invalid_arguments', 'The operation arguments exceed 1 MiB.')
    except (ValueError, UnicodeError, OverflowError):
        fail('invalid_arguments', 'Arguments must contain finite numbers and valid Unicode.')


def address(value, mode):
    if not isinstance(value, dict):
        fail('invalid_arguments', 'Use an address object: {ref} or {key,handle}.')
    allowed = {'ref'} if mode == 'id' else {'key', 'handle'}
    field = 'ref' if mode == 'id' else 'key'
    if set(value) - allowed or not isinstance(value.get(field), str) or not value[field]:
        fail('invalid_arguments', 'Use the original address returned by discovery.')
    if mode != 'id':
        if value.get('handle') is not None and not isinstance(value['handle'], str):
            fail('invalid_arguments', 'handle must be the original descriptor string.')
        try:
            tc1c.validate_address(value['key'], value.get('handle'))
        except ValueError as exc:
            fail('invalid_arguments', str(exc))
    return dict(value)


def address_list(value, mode, name):
    if value is None:
        return None
    if type(value) is not list or len(value) > 100:
        fail('invalid_arguments', name + ' must be an array of at most 100 window addresses.')
    items = [address(item, mode) for item in value]
    field = 'ref' if mode == 'id' else 'key'
    if len({item[field] for item in items}) != len(items):
        fail('invalid_arguments', 'Use each address only once in ' + name + '.')
    return items


def selected(R, action, args, mode, *, late=()):
    """Validate exact selected parameters, allowing only declared deferred slots."""
    fn = R._ACTIONS[GROUPS.get(action, R._ACTION_GROUP.get(action))][action]
    params = {p.name: p for p in R._public_parameters(fn, mode=mode)}
    extra = set(args) - params.keys()
    if extra:
        fail('invalid_arguments', 'Use only parameters of the selected action.',
             unexpected_parameters=sorted(extra))
    values = {}
    for name, p in params.items():
        if name in late:
            continue
        v = args.get(name)
        if v is None:
            if p.default is inspect.Parameter.empty:
                fail('invalid_arguments', name + ' is required.', missing_parameters=[name])
            continue
        # Native functions using an unannotated parameter still validate the
        # argument shape in their own public validators.
        values[name] = typed(p.annotation, v, name) if p.annotation is not inspect.Parameter.empty else v
    return values


@dataclass
class Request:
    action: str
    arguments: dict
    mode: str
    refs: tuple
    deadline: float
    witness: object = None
    plan: object = None

    @property
    def queue_deadline(self):
        return min(self.deadline, self.witness.queue_deadline)


def prepare(R, action, args, mode):
    try:
        return _prepare(R,action,args,mode)
    except Failure as exc:
        if action in ('set_file_dialog_result','set_file_dialog_results'):
            answers=args.get('answers')
            exc.details.setdefault('requested_count',1 if action=='set_file_dialog_result' else
                                   len(answers) if isinstance(answers,list) else None)
            for k,v in dict(stage='validate',prepared_count=0,failed_index=None,
                            clear_confirmed=False,preparation_uncertain=False).items():
                exc.details.setdefault(k,v)
        raise


def _prepare(R, action, args, mode):
    from _ui_sequences import validate as sequence_validate
    import _ui_dialogs
    import _file_dialogs

    args = dict(args)
    connection_id = args.pop('connection_id', None)
    args.pop('action', None)
    if connection_id is not None and not isinstance(connection_id, str):
        fail('invalid_arguments', 'connection_id must be a string.')
    plain_json(args)
    refs = []
    plan = None
    if action == 'execute_actions':
        plan = sequence_validate(R, args, mode)
        refs = plan.refs
        timeout = plan.timeout
    elif action in ('answer_dialog',):
        args = _ui_dialogs.validate(args, mode)
        timeout = args['timeout'] or 30.
        refs = [args['ref']] if args.get('ref') else []
    elif action in ('set_file_dialog_result', 'set_file_dialog_results'):
        args, plan = _file_dialogs.validate(action, args)
        timeout = args.get('timeout',30.)
    elif action in ('open_file', 'answer_file_dialog'):
        from _file_open import prepare as prepare_file
        timeout, plan = prepare_file(action, args)
    elif action == 'close_windows':
        values = selected(R, action, args, mode)
        values['windows'] = address_list(values.get('windows'), mode, 'windows')
        values['exclude'] = address_list(values.get('exclude'), mode, 'exclude') or []
        values['on_modified'] = values.get('on_modified') or 'stop'
        values['on_pending_input'] = values.get('on_pending_input') or 'stop'
        if values.get('answer_save_dialogs') is True and values['on_modified'] != 'discard':
            fail('invalid_arguments','answer_save_dialogs=true requires on_modified="discard".')
        timeout = values['timeout'] = time_value(values.get('timeout'),60.)
        args = values
        if mode=='id':
            refs = [v['ref'] for v in (values['windows'] or []) + values['exclude']]
    elif action == 'close_function_panel':
        args = selected(R, action, args, mode)
        timeout = args['timeout'] = time_value(args.get('timeout'),5.)
        if args.get('ref'):
            refs = [args['ref']]
        if args.get('key'):
            address({'key':args['key']},mode)
    elif action in ('get_report_settings','set_report_settings'):
        import _report_settings as Reports
        invalid=Reports.public_error(action,args,mode)
        if invalid:
            fail(invalid['code'],invalid['error'],**{k:v for k,v in invalid.items() if k not in ('ok','code','error')})
        values=selected(R,action,args,mode)
        timeout=values['timeout']=time_value(values.get('timeout'),180.)
        values.setdefault('max_rows',500)
        args=values
        if mode=='id':
            refs=[args['ref'],*Reports.refs(action,args)]
    else:
        fail('invalid_arguments','Unknown composed operation.')
    if connection_id is not None:
        args['connection_id'] = connection_id
    return Request(action,args,mode,tuple(refs),time.monotonic()+timeout,plan=plan)


def capture(pool, request):
    # Resolve ownership before a worker/lock wait. Registry.resolve itself is
    # protected by the entry lock and performed later, before any mutation.
    if not pool.lock.acquire(blocking=False):
        fail('connection_busy','The connection registry is busy. Retry.')
    try:
        if request.action == 'answer_file_dialog':
            from _native_file_dialog import connection_for_ref
            entry = connection_for_ref(pool, request.arguments['ref'], request.arguments.get('connection_id'))
        else:
            entry = pool.select(request.arguments.get('connection_id'),request.refs)
        if entry is not None and (entry.starting or entry.disconnect_cleanup is not None or entry.interrupting):
            fail('connection_busy','The connection is starting or disconnecting.')
        state = entry.state if entry is not None else pool.legacy_state()
        c = state.get('client')
        if c is None:
            fail('not_connected','Connect to a test client first.')
        witness = _checks.Admission(pool,entry,state,c,getattr(c,'s',None),
                    getattr(c,'_transport_epoch',0),getattr(c,'sess',None),
                    time.monotonic()+pool.wait_timeout)
        witness.verify()
        request.witness = witness
        return request
    finally:
        pool.lock.release()


@contextmanager
def admitted(request):
    token = REQUEST.set(request)
    try:
        yield
    finally:
        REQUEST.reset(token)


# Native effect classification. A kind=read traversal can change cursor/selection;
# clicking a view-status item is standalone; deleting it uses a pair.
READ_MOVES = frozenset({G.GOTO_ROW,G.GOTO_FIRST_ROW,G.GOTO_LAST_ROW,G.GOTO_NEXT_ROW,G.GOTO_PREVIOUS_ROW})
SINGLE_ACTION = frozenset({G.CLICK_VIEW_STATUS_ITEM})
COMMIT_ONLY = frozenset({G.SET_FILE_DIALOG_RESULT,G.CLEAR_FILE_DIALOG_RESULT})
READS = frozenset(v for k,v in vars(G).items() if k.startswith(('GET_','CURRENT_'))) | {
    G.FORM_GET_CURRENT_ITEM,G.FIND_DEFAULT_BUTTON,G.CAN_BE_EXPANDED,G.EXPANDED,G.DROP_LIST_IS_OPEN,
    G.INCLUDED_IN_MERGED_AREA,G.TEXT_WITHIN_AREA_BOUNDS,G.TITLE_IS_SHOWN,
    G.WAIT_FOR_DROP_LIST_GENERATION}
# Explicit paired effects, not all future GUIDs or arbitrary action/commit.
PAIRS = frozenset(getattr(G,k) for k in """
ACTIVATE ADD_ROW BEGIN_EDIT_CURRENT_AREA CANCEL_EDIT CHANGE_ROW CHOOSE_FROM_DROP_LIST
CHOOSE_ROW CHOOSE_USER_MESSAGE CLEAR CLICK CLICK_CI CLICK_DECORATION CLICK_FIELD
CLICK_FORMATTED_DOC_HYPERLINK CLICK_FORMATTED_STRING_HYPERLINK CLICK_HTML_DOC_HYPERLINK
CLOSE CLOSE_DROP_LIST CLOSE_USER_MESSAGES_PANEL COLLAPSE_GROUP COLLAPSE_TABLE COPY_ROW CREATE
DECREASE_VALUE DELETE_ROW DELETE_VIEW_STATUS_ITEM DESELECT_ALL_ROWS DESELECT_ROW END_EDIT_CURRENT_AREA END_EDIT_ROW
EXECUTE_CHOICE_FROM_CHOICE_LIST EXECUTE_CHOICE_FROM_LIST EXECUTE_CHOICE_FROM_MENU EXECUTE_COMMAND
EXPAND_GROUP EXPAND_TABLE FORM_GOTO_NEXT_ITEM FORM_GOTO_PREVIOUS_ITEM GOTO_DATE GOTO_NEXT_ITEM
GOTO_PREVIOUS_ITEM GOTO_NEXT_MONTH GOTO_PREVIOUS_MONTH GOTO_NEXT_YEAR GOTO_PREVIOUS_YEAR
GOTO_NEXT_WINDOW GOTO_PREVIOUS_WINDOW GOTO_START_PAGE GOTO_VALUE GO_ONE_LEVEL_DOWN GO_ONE_LEVEL_UP
INCREASE_VALUE INPUT_HTML INPUT_TEXT OPEN_DROP_LIST OPEN_FIELD SELECT_ALL_ROWS SELECT_OPTION
SELECT_ROW SET_CHECK SET_CURRENT_AREA SET_ORDER START_CHOOSING START_CHOOSING_FROM_CHOICE_LIST
SWITCH_ROW_DELETE_MARK
""".split())


def same(a,b):
    return O.same(a,b)


def window_key(key):
    return key.split('.',1)[0] if key else None


def signature(roots):
    return {(k,v.get('handle')) for k,v in roots.items()}


@dataclass
class Frame:
    guid: str
    key: str | None
    handle: str | None
    kind: str
    effect: bool
    sent: bool = False

    @property
    def identity(self):
        return self.guid,self.key,self.handle


class BoundAddress(dict):
    """A local binding's identity witness, not an additional API field."""
    def __init__(self, key, handle, revision, ancestors=()):
        super().__init__(key=key, handle=handle)
        self.revision=revision
        self.ancestors=ancestors


class Scope:
    def __init__(self,R,request):
        self.S,self.request = R,request
        self.witness=request.witness
        self.c=self.witness.client
        self.deadline=request.deadline
        self.anchor={}
        self.effects={}
        self.calls=[]
        self.pair=None
        self.refused_pair=None
        self.sent=0
        self.confirmed=0
        self.last_effect=None
        self.sent_observers=[]
        self.unknown=False
        self.probing=0
        self.step_action=request.action
        self.step_args=request.arguments
        self.own_helper=None
        self.helper_origin=None
        self.helper_phase=None
        self.allowed_answer=None
        self.answer_witness=None
        self.answer_owner=None
        self.answer_instance=None
        self.close_witness=None
        self.working_owner=None
        self.menu_witness=None
        self._final_guard=None
        self.os_sent=False
        self.open_file_shortcut=None
        self.desktop_lease=None
        self.file_answer_cleanup=None
        self.ref_pairs={}
        self.ref_lineages={}
        self.known={}
        self.ambiguous=set()
        self.revisions={}
        self.retired_pairs=set()
        self.vanished=set()
        self.step_proofs={}
        self.step_lineages={}
        self.closed={}
        self.recording=False
        self.dialog=None
        self.start_window=None

    def guard_transport(self,c):
        if c is not self.c:
            fail('connection_mismatch','The operation is bound to one test client.')
        self.witness.verify()
        cleaning_answer = (self.file_answer_cleanup is not None and
                           vars(c).get('_temporary_open_file_answer') is self.file_answer_cleanup)
        if self.request.action in ('open_file','answer_file_dialog') and not cleaning_answer:
            from _html_desktop import CANCELLATION
            cancel=CANCELLATION.get()
            if cancel is not None and cancel.cancelled.is_set():
                raise tc1c.CommandNotSentTimeout('The file operation was cancelled.')
        if time.monotonic()>=self.deadline:
            raise tc1c.CommandNotSentTimeout('The operation deadline expired before the next command.')
        if vars(c).get('_ui_action_unsettled'):
            raise tc1c.UnsettledAction()
        if getattr(c,'_pending',0) or getattr(c,'_pending_uncertain',False) or getattr(c,'_interrupted',False):
            fail('connection_reconnect_required','The previous reply is unresolved. No further command was sent.')
        if self.unknown and not cleaning_answer:
            fail('ui_effect_unknown','A previous action has an unconfirmed effect. Inspect its result separately.')
        d=vars(c)
        desktop_lease=d.get('_html_desktop_lease')
        if (d.get('_html_file_picker_pending') or d.get('_pending_reply_callback') or
                desktop_lease is not None and desktop_lease is not self.desktop_lease):
            fail('previous_operation_pending','Finish the preceding operation before continuing.')
        pending=d.get('_service_pending')
        if pending and (pending is not self.own_helper or
                not self.helper_origin or pending.get('request_id')!=self.helper_origin[0] or d.get('_testpilot_service') is not self.helper_origin[4]
                or _code_execution.form_property_origin(c,d['_testpilot_service'])!=self.helper_origin[5]):
            fail('previous_operation_pending','Retrieve the previous helper result before continuing.')

    def guard(self):
        self.guard_transport(self.c)
        tc1c.check_composition(self.c)

    @contextmanager
    def clear_owned_file_answer(self, token):
        if self.step_action != 'open_file' or vars(self.c).get('_temporary_open_file_answer') is not token:
            fail('file_dialog_cleanup_failed','The temporary file dialog answer has another owner.')
        self.file_answer_cleanup=token
        try:
            self.guard()
            yield
        finally:
            self.file_answer_cleanup=None

    def start_step(self,action,args):
        self.guard()
        if self.pair:
            raise tc1c.UnsettledAction()
        self.step_action,self.step_args=action,args
        self.anchor={}
        self.step_proofs.clear()
        self.step_lineages.clear()
        self.sent=self.confirmed=0
        self.last_effect=None
        self.os_sent=False
        self.start_window=None
        self.refused_pair=None
        self.own_helper=self.helper_origin=None
        self.helper_phase=None

    def register_helper(self,client,pending,service,button,result):
        self.witness.verify()
        if (client is not self.c or vars(client).get('_service_pending') is not pending
                or pending is self.own_helper or not _code_execution.internal_access(client)):
            fail('previous_operation_pending','The helper request does not belong to this operation.')
        origin=_code_execution.form_property_origin(client,service)
        if origin is None:
            fail('helper_not_ready','The helper request has no confirmed service form.')
        self.own_helper=pending
        self.helper_origin=(pending['request_id'],service.get('form',{}).get('key'),
                            button['key'],result['key'],service,origin,button.get('handle'),result.get('handle'))
        self.helper_phase='action'

        # Pending object and receiver identity must be checked on every phase.

    def command(self,c,guid,key,kind,middle,handle):
        self.guard_transport(c)
        if self.file_answer_cleanup is not None and (guid,key,kind)!=(G.CLEAR_FILE_DIALOG_RESULT,None,'commit'):
            fail('file_dialog_cleanup_failed','Only clearing the owned file dialog answer is allowed here.')
        if guid not in (G.UILOG,) and not self.S._guid_available(c,guid):
            fail('unsupported_platform_version','A required native method is unavailable on this platform.')
        if guid in READ_MOVES and kind=='read':
            effect=True
        elif guid in READS and kind in ('read','read818','wait'):
            effect=(guid==G.GET_PERFORMANCE and middle==self.S.PERF_CLEAR)
        elif guid in PAIRS and kind in ('action','commit') or guid in SINGLE_ACTION and kind=='action' or guid in COMMIT_ONLY and kind=='commit':
            effect=True
        elif guid==G.UILOG and kind=='read818':
            # Existing native recording pause/resume of a concrete handler.
            effect=False
        else:
            fail('unsupported_composition_phase','The native operation has no supported composition phase.')
        f=Frame(guid,key,handle,kind,effect)
        if self.pair is not None and (kind!='commit' or f.identity!=self.pair.identity):
            self.unknown=True
            fail('ui_action_unsettled','Only the matching commit may follow the accepted action.')
        if kind=='commit' and guid in PAIRS and (self.pair is None or f.identity!=self.pair.identity):
            fail('ui_action_unsettled','No accepted matching action for this commit.')
        pending=vars(c).get('_service_pending')
        if pending:
            origin=self.helper_origin
            run=(guid==G.CLICK and key==origin[2] and handle==origin[6] and kind==self.helper_phase and kind in ('action','commit'))
            result=(guid==G.GET_PROPERTY and key==origin[3] and handle==origin[7] and kind=='read' and self.helper_phase=='result')
            # The request has already been written. Only its exact execution
            # and receipt are allowed, not another service operation.
            if not _code_execution.internal_access(c) or not (run or result):
                self.helper_phase='failed'
                fail('previous_operation_pending','Only the current helper request may execute.')
        if effect and kind!='commit' and not self.probing and pending is None:
            self.check_mutation(guid,key,handle)
        self.calls.append(f)
        return f

    def command_sending(self,c):
        self.guard_transport(c)
        f=self.calls[-1]
        f.sent=True
        if f.effect:
            self.sent+=1
            self.last_effect=(f.guid,f.key,f.handle,f.kind)
            for observer in tuple(self.sent_observers):
                observer(c,f.guid,f.key,f.kind)
        if f.guid in PAIRS and f.kind=='action':
            self.pair=f

    @contextmanager
    def observe_sends(self,observer):
        self.sent_observers.append(observer)
        try:
            yield
        finally:
            self.sent_observers.remove(observer)

    def matching_commit(self,guid,key):
        """The original receiver was already verified before its action.

        Do not let the general service guard repeat a discovery RPC between
        the exact accepted action and its matching commit.
        """
        return bool(self.pair and self.calls and self.calls[-1].kind=='commit'
                    and self.calls[-1].identity==self.pair.identity
                    and (guid,key)==(self.pair.guid,self.pair.key))

    def command_finished(self,f,result=None,error=None):
        assert self.calls and self.calls[-1] is f
        self.calls.pop()
        helper=vars(self.c).get('_service_pending') is self.own_helper and self.own_helper is not None
        if not f.sent:
            if f.kind=='commit' and self.pair is not None:self.unknown=True
            if helper:self.helper_phase='failed'
            return
        try:
            self.witness.verify()
        except Exception:
            if f.effect:
                self.unknown=True
                record_loss(self,self.step_action)
            if helper:self.helper_phase='failed'
            if error is None:raise
            return
        refused=isinstance(error,tc1c.OperationError)
        accepted=error is None and isinstance(result,dict) and result.get('ok') is True
        if helper:
            self.helper_phase={'action':'commit','commit':'result','read':'done'}.get(f.kind,'failed') if accepted else 'failed'
        if f.effect:
            if accepted:
                self.confirmed+=1
            elif not refused:
                self.unknown=True
                record_loss(self,self.step_action)
        if f.guid in PAIRS:
            if f.kind=='action' and refused:
                self.pair=None
                self.refused_pair=f.identity
            elif f.kind=='commit' and accepted:
                self.pair=None
            elif f.kind=='commit':
                # An accepted action phase is outstanding even on a known
                # negative commit reply. No handler may try its commit again.
                self.unknown=True
                record_loss(self,self.step_action)
        # Read errors can also leave a reply pending; the transport guard
        # checks that independently. Do not label a pure read a UI mutation.

    def check_mutation(self,guid,key,handle=None):
        # No standard-dialog action may be reached implicitly by a nested
        # handler. Inspect the native window's forms, including a HomePage
        # with several ordinary forms, rather than guessing from its title.
        if guid in COMMIT_ONLY or (_code_execution.internal_access(self.c) and _code_execution.protected(self.c,key)):
            return
        if guid==G.CLOSE and key and key.startswith(('MainFrame[','HomePage[')):
            fail('invalid_window','A composed action cannot close the main application window.')
        if self._final_guard is not None and self._final_guard[3]:
            wanted,receiver,verify,_=self._final_guard
            if (guid,key,handle)!=(wanted,receiver['key'],receiver['handle']):
                fail('ui_effect_unknown','The operation attempted a different protected native action.')
            # Repeated range navigation has its own exact active-form,
            # receiver, page, pending and mode guard. Keep the normal effect
            # observer, but do not enumerate the same ancestry twice.
            with self.probe():verify()
            return
        with self.probe():
            active=self.active(required=False,raw=True)
            if not active:
                fail('active_window_unavailable','No addressable active window could be confirmed.')
            if _code_execution.protected(self.c,active['key']):
                fail('service_form_protected','The active window belongs to the service.')
            if not self.sent and self.start_window is not None and self.allowed_answer is None and not same(active,self.start_window):
                fail('window_changed','The active working window changed before the first action.')
            forms=self.forms_of(active)
            if active['class']=='SecondaryFrame' and (not forms or any(f.get('form_name') is None for f in forms)):
                fail('window_state_unavailable','The active window cannot be classified for a composed action.')
            dialogs=[f for f in forms if f.get('form_name') in ('MessageBox','ErrorWindow')]
            allowed=self.allowed_answer
            if allowed and ((guid,key,active['key'])!=allowed or len(dialogs)!=1):
                fail('dialog_changed','The addressed dialog is no longer active.')
            if allowed and self.answer_instance is not None:
                window,form=self.answer_instance
                if not same(active,window) or not same(dialogs[0],form):
                    fail('dialog_changed','The addressed dialog or its native form was replaced.')
            if dialogs and (not allowed or (guid,key,active['key'])!=allowed):
                fail('unexpected_dialog','A standard dialog is open. Use an explicit answer_dialog step.')
            target_window=window_key(key)
            if target_window and target_window!=active['key']:
                root=self.roots().get(target_window)
                if root and any(f.get('form_name') in ('MessageBox','ErrorWindow') for f in self.forms_of(root)):
                    fail('unexpected_dialog','An inactive standard dialog is not a target for this action.')
                main_navigation=target_window.startswith('MainFrame[') and guid in (
                    G.CLICK_CI,G.EXECUTE_COMMAND,G.GOTO_NEXT_WINDOW,G.GOTO_PREVIOUS_WINDOW,G.GOTO_START_PAGE)
                activation=guid==G.ACTIVATE and self.step_action in (
                    'activate','activate_window','send_keys','close_windows')
                addressed_close=guid==G.CLOSE and self.step_action in ('close_windows','close_window') and key==target_window
                messages=guid==G.CLOSE_USER_MESSAGES_PANEL and key==target_window
                if not (main_navigation or activation or addressed_close or messages):
                    fail('inactive_form','The action receiver is no longer in the active working window.')
            receiver=None
            if key:
                # Revalidate the exact receiver, never substitute an element
                # newly found by name or a reused handle after the preflight.
                if target_window==active['key'] and self.step_action=='set_list_settings':
                    # The standard settings workflow observes the same
                    # active window and direct form collection in this guard.
                    # Reuse only these fresh descriptors for the ancestry
                    # lookup; do not enumerate the application's roots again.
                    roots_now={active['key']:active}
                    cache={active['key']:active,**{f['key']:f for f in forms}}
                    receiver=self.live({'key':key,'handle':handle},roots=roots_now,cache=cache)
                else:
                    receiver=self.live({'key':key,'handle':handle})
            if guid==G.CLOSE and self.close_witness is not None:
                target,form,roots,original_active=self.close_witness
                if not same(receiver,target):
                    fail('window_changed','The original window changed before Close.')
                self.confirm_owner(target,form)
                if roots is not None and (signature(self.roots())!=roots or not same(active,original_active)):
                    fail('window_changed','The window collection changed immediately before Close.')
            if self.answer_witness is not None and signature(self.roots())!=self.answer_witness:
                fail('window_changed','The window collection changed before the automatic save-dialog answer.')
            if self.answer_owner is not None:
                self.confirm_owner(*self.answer_owner)
            if self.answer_instance is not None:
                self.confirm_owner(*self.answer_instance)
            if self.working_owner is not None:
                self.confirm_owner(*self.working_owner)
            if self.menu_witness is not None:
                roots,expected_active,main,layout=self.menu_witness
                if signature(self.roots())!=roots or not same(active,expected_active):
                    fail('menu_state_changed','The active window or its collection changed before closing the menu.')
                current=self.S._command_interface._strict_menu(self,main)
                if current[4]!=layout:
                    fail('menu_state_changed','The open section menu changed before the closing action.')
            if not same(self.active(raw=True),active):
                fail('window_changed','The active window changed while verifying the action receiver.')
            if self._final_guard is not None:
                wanted, receiver, verify, _ = self._final_guard
                if (guid,key,handle) != (wanted,receiver['key'],receiver['handle']):
                    fail('ui_effect_unknown','The operation attempted a different protected native action.')
                verify()

    @contextmanager
    def final_guard(self,guid,receiver,verify,*,verified_receiver=False):
        """A workflow-specific witness checked just before its action frame."""
        previous=self._final_guard
        self._final_guard=(guid,receiver,verify,verified_receiver)
        try:
            yield
        finally:
            self._final_guard=previous

    @contextmanager
    def probe(self):
        self.probing+=1
        track=getattr(self.c,'_track',None)
        self.c._track=None
        try:
            yield
        finally:
            self.c._track=track
            self.probing-=1

    def confirm_owner(self,target,form):
        if not form:return
        current=self.live({'key':target['key'],'handle':target.get('handle')})
        forms=self.forms_of(current)
        if len(forms)!=1 or not same(forms[0],form):
            fail('window_changed','The original working form changed.')

    @contextmanager
    def working_form(self,target,form):
        old=self.working_owner
        self.working_owner=(target,form)
        try:yield
        finally:self.working_owner=old

    @contextmanager
    def menu_operation(self,state,main,layout):
        old=self.menu_witness
        self.menu_witness=(signature(state[0]),state[1],main,layout)
        try:yield
        finally:self.menu_witness=old

    @contextmanager
    def permit_close(self,target,form,state=None):
        old=self.close_witness
        self.close_witness=(target,form,signature(state[0]) if state else None,state[1] if state else None)
        try:yield
        finally:self.close_witness=old

    @contextmanager
    def permit_answer(self,button,dialog,expected_roots=None,expected_owner=None,*,method=G.CLICK):
        old,old_witness,old_owner,old_instance=self.allowed_answer,self.answer_witness,self.answer_owner,self.answer_instance
        self.allowed_answer=(method,button['key'],dialog['key'])
        self.answer_witness=expected_roots
        self.answer_owner=expected_owner
        self.answer_instance=(dialog,dialog['_form'])
        try:
            yield
        finally:
            self.allowed_answer=old
            self.answer_witness=old_witness
            self.answer_owner=old_owner
            self.answer_instance=old_instance

    def keyboard_begin(self,window,chord,check_only):
        self.guard()
        if check_only:
            return
        allow = self.step_action in ('send_keys','send_html_keys','open_user_messages_panel','close_function_panel','search') or (
            self.step_action in ('get_user_message_texts','check_user_messages') and self.step_args.get('open_if_closed') is True)
        if (self.step_action == 'open_file' and tuple(chord) == ('CTRL','O') and self.open_file_shortcut
                and self.open_file_shortcut == (window, vars(self.c).get('_temporary_open_file_answer'))):
            allow=True
        if not allow:
            fail('keyboard_not_authorized','Use an explicit keyboard or permitted panel action.')
        with self.probe():
            self.check_mutation(G.ACTIVATE,window)

    def keyboard_sending(self):
        self.guard()
        self.sent+=1
        self.os_sent=None

    def keyboard_finished(self,result=None,error=None):
        if self.os_sent is not None:
            return
        try:
            self.witness.verify()
        except Exception:
            self.unknown=True
            record_loss(self,self.step_action)
            if error is None:raise
            return
        if error is None and result and result.get('ok'):
            self.confirmed+=1
            self.os_sent=True
            record_loss(self,self.step_action)
        elif error is not None and getattr(error,'code',None) in {
            'keyboard_platform_unsupported','keyboard_remote_client','keyboard_client_changed',
            'keyboard_window_not_active','keyboard_window_not_foreground','keyboard_window_changed',
            'keyboard_window_unavailable','keyboard_key_unavailable','keyboard_keys_pressed',
            'keyboard_permission_required','keyboard_deadline_exceeded'}:
            self.os_sent=False
            self.sent=max(0,self.sent-1)
        else:
            self.unknown=True
            record_loss(self,self.step_action)

    def observation(self):
        return O.Observation(self)

    def remember(self,obj):
        key=obj['key']
        old=self.known.get(key)
        if old and old.get('handle') and obj.get('handle') and old['handle']!=obj['handle'] and key not in self.vanished:
            self.changed_identity(key)
        self.vanished.discard(key)
        self.known[key]=obj

    def changed_identity(self,key):
        self.ambiguous.add(key)
        self.revisions[key]=self.revisions.get(key,0)+1
        self.S._action_observation.drop_address(self.c,key)
        registry=_refs.for_client(self.c)
        for address,obj in self.known.items():
            if address==key or address.startswith(key+'.'):
                self.retired_pairs.add((address,obj.get('handle')))
                entry=registry._entries.get(address)
                if entry is not None and entry[1]==obj.get('handle'):
                    registry.discard(address)

    def revision(self,key):
        return tuple(self.revisions.get(k,0) for k in _find_pages.path(key))

    def pin_address(self,obj,*,current=True,ancestors=None):
        key=obj['key']
        revision=self.revision(key) if current else (0,)*len(_find_pages.path(key))
        if ancestors is None:
            ancestors=tuple((p,self.known[p]['handle']) for p in _find_pages.path(key)[:-1]
                            if p in self.known and self.known[p].get('handle')) if current else ()
        return BoundAddress(key,obj.get('handle'),revision,ancestors)

    def observe_structure(self,rows,root=None,*,recursive=True):
        rows=list(rows)
        if not recursive and any(self.S._collection_parent(o['key'])!=root for o in rows):
            for obj in rows:self.remember(obj)
            return
        present={o['key'] for o in rows}
        witnesses={k:o.get('handle') for k,o in self.known.items()
                   if _find_pages.tree_member(k,root,recursive,self.S._DERIVED_REF_SOURCES)}
        for key in _find_pages.conflicts(witnesses,rows,root=root,complete=True,recursive=recursive):
            if key not in present and key not in self.vanished:
                self.vanished.add(key)
                self.changed_identity(key)
        for obj in rows:self.remember(obj)

    def observe_native(self,method,key,kind,middle,reply):
        if self.request.action!='execute_actions':return
        frame=_find_pages.native_structure(method,key,kind,middle,reply)
        if frame is not None:
            rows,recursive=frame
            self.observe_structure(rows,key,recursive=recursive)

    def roots(self):
        with self.probe(), _code_execution.internal(self.c):
            roots=self.observation().roots(public=False)
        self.observe_structure(roots.values(),recursive=False)
        return roots

    def structure(self,key=None,*,recursive=True,public=True):
        with self.probe():
            if not public:
                with _code_execution.internal(self.c):
                    rows=self.observation().structure(key,recursive=recursive,public=False)
            else:
                rows=self.observation().structure(key,recursive=recursive)
        self.observe_structure(rows,key,recursive=recursive)
        _refs.remember_observed(self.c,rows,replace=True)
        return rows

    def active(self,required=True,raw=False):
        with self.probe():
            obj=O.descriptor(self.observation().native(G.GET_ACTIVE_WINDOW,middle=self.S.RC),G.GET_ACTIVE_WINDOW,None)
        if obj:
            if obj['class'] not in O.WINDOW_CLASSES or not self.S._WINDOW_KEY_RE.fullmatch(obj['key']):
                fail('window_state_unavailable','The active object is not a work window.')
            if not raw and _code_execution.protected(self.c,obj['key']):
                obj=None
        if obj is None and required:
            fail('active_window_unavailable','No addressable work window could be confirmed.')
        if obj:
            self.remember(obj)
        return obj

    def forms_of(self,window):
        return [o for o in self.structure(window['key'],recursive=False,public=False)
                if o.get('class') in ('ManagedForm','UnmanagedForm')]

    def form_of(self,window,*,classify=False):
        forms=self.forms_of(window)
        if len(forms)>1:
            # The initial page, and some compound work windows, contain
            # several ordinary forms. This is not a standard modal dialog.
            if classify and all(f.get('form_name') not in (None,'MessageBox','ErrorWindow') for f in forms):
                return {'class':'MultipleForms','form_name':None,'multiple_forms':True}
            fail('window_state_unavailable','The window contains ambiguous forms.')
        return forms[0] if forms else None

    def windows(self,*,all_forms=False):
        roots=self.roots()
        active=self.active(required=False,raw=True)
        if active and active['key'] not in roots:
            main='MainFrame'+active['key'][len('HomePage'):] if active['class']=='HomePage' else None
            if not main or main not in roots or roots[main].get('handle')!=active.get('handle'):
                fail('window_state_unavailable','The active window is not in the complete window collection.')
        elif active and not same(roots[active['key']],active):
            fail('window_state_unavailable','The active window descriptor changed.')
        for obj in roots.values():
            self.remember(obj)
        forms={}
        for obj in (roots.values() if all_forms else [active] if active else []):
            if obj['class']=='SecondaryFrame' and not _code_execution.protected(self.c,obj['key']):
                forms[obj['key']]=self.form_of(obj,classify=True)
        return roots,active,forms

    def resolve(self,value,mode):
        value=address(value,mode)
        if mode=='id':
            ref=value['ref']
            if ref not in self.ref_pairs:
                registry=_refs.for_client(self.c)
                self.ref_pairs[ref]=registry.resolve(ref)
                self.ref_lineages[ref]=registry._lineage.get(self.ref_pairs[ref][0],())
            key,handle=self.ref_pairs[ref]
            ancestors=self.ref_lineages.get(ref,())
        else:
            key,handle=value['key'],value.get('handle')
            ancestors=tuple((p,h) for p in _find_pages.path(key)[:-1]
                            if (h:=self.S._form_observation.expected_handle(p)))
        return self.pin_address(dict(key=key,handle=handle),current=False,ancestors=ancestors)

    def lookup(self,key,roots=None,cache=None):
        """Read the exact ancestry, including non-tree native subobjects."""
        if roots is None:roots=self.roots()
        if cache is None:cache={}
        if key in cache:return cache[key]
        parent=self.S._collection_parent(key)
        if parent is None:
            found=roots.get(key)
            if found is None and key.startswith('HomePage['):
                active=self.active(required=False)
                main=roots.get('MainFrame'+key[len('HomePage'):])
                if active and active['key']==key and main and main.get('handle')==active.get('handle'):
                    found=active
        else:
            owner=self.lookup(parent,roots,cache)
            if not owner:return None
            suffix=key[len(parent)+1:]
            source=self.S._DERIVED_REF_SOURCES.get(suffix)
            if source:
                if suffix!='CI' and not owner.get('handle'):return None
                with self.probe():
                    raw=self.observation().native(source,key=parent,
                            handle=None if suffix=='CI' else owner.get('handle'),middle=self.S.RC)
                found=O.descriptor(raw,source,parent)
                if found and found.get('key')!=key:
                    fail('ref_unavailable','The native subobject no longer belongs to the addressed owner.')
            else:
                found=next((o for o in self.structure(parent,recursive=False,public=False) if o['key']==key),None)
        cache[key]=found
        if found:self.remember(found)
        return found

    def live(self,value,*,allow_closed=False,roots=None,cache=None):
        key,handle=value['key'],value.get('handle')
        if not key:
            fail('ref_unavailable','The original target is unavailable.')
        if _code_execution.protected(self.c,key):
            fail('service_form_protected','Use the dedicated Testpilot processing actions.')
        revision=getattr(value,'revision',None)
        if revision is None:
            revision=self.step_proofs.get((key,handle),(0,)*len(_find_pages.path(key)))
        if self.revision(key)!=revision and not allow_closed:
            fail('ref_unavailable','The original target or its container was replaced. Find it again.')
        found=self.lookup(key) if roots is None and cache is None else self.lookup(key,roots,cache)
        if found is None and allow_closed and self.S._collection_parent(key) is None:
            historical=self.known.get(key)
            entry=_refs.for_client(self.c)._entries.get(key)
            if historical and (handle is None or historical.get('handle')==handle):
                return historical
            if entry and (handle is None or entry[1]==handle):
                return dict(key=key,handle=entry[1],**{'class':self.S._key_class(key)})
        if not found or handle is not None and found.get('handle')!=handle or self.revision(key)!=revision:
            fail('ref_unavailable','The original target is no longer available. Find it again.')
        if any(self.known.get(p,{}).get('handle')!=h for p,h in getattr(value,'ancestors',())):
            fail('ref_unavailable','A container of the original target was replaced. Find it again.')
        if _code_execution.protected(self.c,key):
            fail('service_form_protected','Use the dedicated Testpilot processing actions.')
        self.remember(found)
        self.step_lineages[key]=tuple((p,self.known[p]['handle']) for p in _find_pages.path(key)[:-1]
                                     if p in self.known and self.known[p].get('handle'))
        for parent in _find_pages.path(key):
            obj=self.known.get(parent)
            if obj:
                self.step_proofs[(parent,obj.get('handle'))]=self.revision(parent)
                self.step_proofs[(parent,None)]=self.revision(parent)
        _refs.remember_observed(self.c,[found],replace=True)
        return found

    def changes(self,before,after):
        old,new=before[0],after[0]
        changed={}
        opened=[v for k,v in new.items() if k not in old or not same(v,old[k])]
        closed=[v for k,v in old.items() if k not in new or not same(v,new[k])]
        if opened:changed['opened']=opened
        if closed:changed['closed']=closed
        if not same(before[1],after[1]) and (before[1] is not None or after[1] is not None):
            changed['active_window']={'before':before[1],'after':after[1]}
        return changed

    @contextmanager
    def budget(self,seconds):
        if seconds is None or seconds<=0:
            yield
            return
        old=self.deadline
        old_io=getattr(self.c,'_io_deadline',None)
        self.deadline=min(old,time.monotonic()+seconds)
        self.c._io_deadline=min(x for x in (old_io,self.deadline) if x is not None)
        token=self.S._html_dom.DEADLINE.set(self.deadline)
        try:
            yield
        finally:
            self.S._html_dom.DEADLINE.reset(token)
            self.c._io_deadline=old_io
            self.deadline=old

    def sleep(self,seconds):
        end=min(self.deadline,time.monotonic()+max(0,seconds))
        while time.monotonic()<end:
            self.guard()
            time.sleep(min(.05,max(0,end-time.monotonic())))

    def finish(self):
        if self.pair is not None:
            c=self.c
            c._ui_action_unsettled=dict(method=self.pair.guid,key=self.pair.key,kind=self.pair.kind)
            remember_unsettled(self.witness.pool,c,self.witness.session)
            self.unknown=True
            record_loss(self,self.step_action)


def remember_unsettled(pool,c,session=None):
    if c is None or not vars(c).get('_ui_action_unsettled'):
        return
    endpoint=(getattr(c,'host',None),getattr(c,'port',None))
    if None not in endpoint:
        with pool.lock:
            vars(pool).setdefault('_unsettled_ui_endpoints',{})[endpoint]=(session or getattr(c,'sess',None),c._ui_action_unsettled)


def connect_unsettled(pool,c,old,*,fresh=False):
    if old is not None:
        remember_unsettled(pool,old)
    endpoint=(c.host,c.port)
    with pool.lock:
        pending=vars(pool).setdefault('_unsettled_ui_endpoints',{})
        if fresh:
            pending.pop(endpoint,None)
            c._ui_action_unsettled=None
        elif endpoint in pending:
            # A different local socket/epoch is not proof of a new application
            # session. Only a genuinely fresh, owned launch clears this barrier.
            c._ui_action_unsettled=pending[endpoint][1]


@contextmanager
def scoped(R,request):
    existing=tc1c.UI_COMPOSITION.get()
    if existing is not None:
        yield existing
        return
    scope=Scope(R,request)
    c=scope.c
    old=getattr(c,'_io_deadline',None)
    scope.deadline=min(x for x in (old,request.deadline) if x is not None)
    c._io_deadline=scope.deadline
    strict=tc1c.STRICT_COMPOSITION.set(True)
    ctx=tc1c.UI_COMPOSITION.set(scope)
    deadline=R._html_dom.DEADLINE.set(scope.deadline)
    try:
        with _checks.admitted(request.witness),_refs.observation(c):
            scope.guard()
            # Resolve every literal id-ref before issuing UI mutations.
            for ref in request.refs:
                registry=_refs.for_client(c)
                scope.ref_pairs[ref]=registry.resolve(ref)
                scope.ref_lineages[ref]=registry._lineage.get(scope.ref_pairs[ref][0],())
            yield scope
    finally:
        scope.finish()
        R._html_dom.DEADLINE.reset(deadline)
        tc1c.UI_COMPOSITION.reset(ctx)
        tc1c.STRICT_COMPOSITION.reset(strict)
        c._io_deadline=old


def dispatch(R,acts,group,kw):
    action=kw['action']
    try:
        request=REQUEST.get()
        if request is None:
            request=capture(R._connection_pool(),prepare(R,action,kw,R._address_mode()))
        request.witness.verify()
        remaining=request.queue_deadline-time.monotonic()
        if remaining<=0:
            fail('connection_busy','The operation expired in the connection queue.',stage='queue')
        with admitted(request),request.witness.pool.use(request.witness.entry,action=action,
                      timeout=remaining,queue_deadline=request.queue_deadline):
            request.witness.verify()
            return R._dispatch_connected_action(acts,group,dict(kw),request.witness.entry.id if request.witness.entry else None)
    except Exception as exc:
        return R._deliver(result_error(exc))

# Recording markers are private logical metadata. They are never sent as
# native requests or emitted as new UILOG methods.
RECORD_START='testpilot:explicit-ui-policy-start'
RECORD_END='testpilot:explicit-ui-policy-end'
RECORD_ANSWER='testpilot:explicit-dialog-answer'
RECORD_FORM='testpilot:recorded-receiver-form'
RECORD_MARKERS={RECORD_START,RECORD_END,RECORD_ANSWER,RECORD_FORM}


def record_loss(scope,action):
    if scope.S._state.get('rec_active') and scope.S._state.get('rec_paused_track') is None:
        errors=scope.S._state.setdefault('rec_native_errors',[])
        if action not in errors:errors.append(action)


def record_dialog_answer(scope,button,start):
    track=getattr(scope.c,'_track',None)
    if track is not None:
        for i in range(start,len(track)):
            if track[i][0]==G.CLICK and track[i][1]==button['key'] and track[i][3]=='action':
                track.insert(i,(RECORD_ANSWER,button['key'],b'','action'))
                break
    record_loss(scope,'answer_dialog')


POLICY_ACTIONS=frozenset({'answer_dialog','close_window','close_windows','copy_row','delete_row','delete_rows',
                          'switch_row_delete_mark','set_file_dialog_result','set_file_dialog_results'})


@contextmanager
def recording(scope, action=None, *, paired=False):
    R,c=scope.S,scope.c
    action=scope.request.action if action is None else action
    track=getattr(c,'_track',None)
    if not ((action in POLICY_ACTIONS or paired) and R._state.get('rec_active') and track is not None):
        yield
        return
    if paired and R._batches._NATIVE_RECORD_OWNER.get() is c:
        yield
        return
    native=R._state.get('rec_mode')=='native'
    mark=R._native_composite_begin(c,action) if native else None
    owner=R._batches._NATIVE_RECORD_OWNER.set(c) if mark is not None else None
    start=len(track)
    track.append((RECORD_START,None,b'','action'))
    try:
        yield
    finally:
        if scope.pair is not None:
            # Never turn a staged action without a matching commit into a
            # replayable completed command.
            for i in range(len(track)-1,start,-1):
                if track[i][0]==scope.pair.guid and track[i][1]==scope.pair.key and track[i][3]=='action':
                    del track[i]
                    break
            scope.unknown = True
        if scope.unknown or scope.pair:
            record_loss(scope,action)
        track.append((RECORD_END,None,b'','action'))
        try:
            if mark is not None:
                for lost in R._synth_unhandled(track[mark:]):record_loss(scope,lost)
                R._state.setdefault('rec_native_covered',[]).append((mark,len(track)))
                try:
                    scope.guard()
                except Exception:
                    # Preserve the local confirmed fragment; no restart I/O
                    # on a connection with an unresolved native phase.
                    R._state.setdefault('rec_native_parts',[]).append(R._synth_uilog(track[mark:]))
                    record_loss(scope,action)
                else:
                    try:R._native_composite_end(c,mark,action)
                    except Exception:record_loss(scope,action)
        finally:
            if owner is not None:R._batches._NATIVE_RECORD_OWNER.reset(owner)


class Projection:
    """Reuse declared response slots without publishing or evicting public refs."""
    def __init__(self,scope,references=None,reasons=None):
        public=_refs.for_client(scope.c)
        self._entries=dict(public._entries)
        self._entries.update({key:(None,obj.get('handle')) for key,obj in scope.known.items()})
        self.ambiguous=getattr(scope,'ambiguous',set())
        self.limit=10**9
        self.pairs={}
        self.optional_pairs={}
        self.references=references
        self.reasons=reasons or {}

    def __len__(self):
        return len(self._entries)

    def get(self,key,default=None):
        if key in self.ambiguous:
            return default
        pair=self._entries.get(key)
        return pair[1] if pair else default

    def identity(self,key,handle=None):
        return key,handle if handle is not None else self.get(key)

    def reference(self,key,handle=None):
        if key is None:return None
        pair=self.identity(key,handle)
        self.pairs.setdefault(pair,None)
        return key if self.references is None else self.references.get(pair)

    def optional_reference(self,key,handle=None):
        if key is None:return None
        pair=self.identity(key,handle)
        self.optional_pairs.setdefault(pair,None)
        return key if self.references is None else self.references.get(pair)

    def reason(self,key,handle=None):
        return self.reasons.get(self.identity(key,handle),'unverified')

    def publish(self,pairs):
        return {k:self.reference(k,v) for k,v in pairs.items()}

    def node(self,obj):
        if not isinstance(obj,dict) or not obj.get('key'):
            return obj
        key=obj['key']
        ref=self.reference(key,obj.get('handle'))
        out={k:v for k,v in obj.items() if k not in ('key','handle')}
        out['ref']=ref
        if ref is None:
            out.update(reference_status='unavailable',reference_reason=self.reason(key,obj.get('handle')))
        return out


def _project(payload,action,p):
    # New compound result edges are explicit. Business dictionaries, HTML
    # text and table cells are deliberately not recursively interpreted.
    if not isinstance(payload,dict):return payload
    if action in ('get_report_settings','set_report_settings') or action not in GROUPS and action not in ('close_window','wait_for_closing'):
        return _refs.present(payload,action,p)
    out=dict(payload)
    for slot in ('active_window','dialog','next_dialog','section','window'):
        if isinstance(out.get(slot),dict):out[slot]=p.node(out[slot])
    if isinstance(out.get('window_changes'),dict):
        changes=dict(out['window_changes'])
        for slot in ('opened','closed'):
            if slot in changes:changes[slot]=[p.node(v) for v in changes[slot]]
        if isinstance(changes.get('active_window'),dict):
            changes['active_window']={k:p.node(v) for k,v in changes['active_window'].items()}
        out['window_changes']=changes
    if action=='close_windows':
        for slot in ('remaining','excluded','closed_by_other_effect'):
            if slot in out:out[slot]=[p.node(v) for v in out[slot]]
        if 'closed' in out:
            out['closed']=[{**item,'window':p.node(item['window'])} for item in out['closed']]
        if isinstance(out.get('blocked_window'),dict):
            item=dict(out['blocked_window'])
            item['window']=p.node(item['window'])
            out['blocked_window']=item
    if action=='execute_actions':
        out['bindings']={name:p.node(obj) for name,obj in out.get('bindings',{}).items()}
        if 'steps' in out:
            rows=[]
            for row in out['steps']:
                item=dict(row)
                if 'result' in item:item['result']=_project(item['result'],item['action'],p)
                if 'receipt' in item:item['receipt']=_project(item['receipt'],item['action'],p)
                rows.append(item)
            out['steps']=rows
        if isinstance(out.get('stopped_step'),dict):
            row=dict(out['stopped_step'])
            if isinstance(row.get('receipt'),dict):
                row['receipt']=_project(row['receipt'],row['action'],p)
            out['stopped_step']=row
    if isinstance(out.get('target'),str) and out['target'] in p._entries:
        key=out['target'];out['target']=p.reference(key)
        if out['target'] is None:
            out.update(reference_status='unavailable',reference_reason=p.reason(key))
    out=_refs.historical_action_receipt(out)
    if action in ('close_window','wait_for_closing') and isinstance(out.get('closed'),str):
        # This descriptor is historical, not a new reference to a closed window.
        out['closed']=None
        out['reference_status']='unavailable'
        out['reference_reason']='closed_or_stale'
    if isinstance(out.get('cause'),dict) and 'dialog' in out['cause']:
        out['cause']=_project(out['cause'],'answer_dialog',p)
    return out


def _live_pairs(scope,pairs):
    valid={};reasons={}
    if not pairs:return valid,reasons
    try:
        scope.guard()
        roots=scope.roots()
        active=scope.active(required=False)
        if active:roots.setdefault(active['key'],active)
    except Exception:
        return valid,{pair:'unverified' for pair in pairs}
    trees={};lookup_cache={}
    for pair in pairs:
        key,handle=pair
        if pair in getattr(scope,'retired_pairs',()):
            reasons[pair]='closed_or_stale';continue
        root=window_key(key)
        closed=scope.closed.get(key)
        if closed and closed.get('handle')==handle:
            reasons[pair]='closed_or_stale';continue
        if root not in roots:
            reasons[pair]='closed_or_stale';continue
        if root in scope.closed and same(scope.closed[root],roots[root]):
            reasons[pair]='closed_or_stale';continue
        if handle is None:
            reasons[pair]='unverified';continue
        try:
            if _code_execution.protected(scope.c,root):
                reasons[pair]='protected';continue
            if key not in roots and root not in trees:
                trees[root]={o['key']:o for o in scope.structure(root)}
            obj=roots.get(key) or trees.get(root,{}).get(key)
            if obj is None:
                obj=scope.lookup(key,roots,lookup_cache)
            if obj and obj.get('handle')==handle:
                valid[pair]=handle
            else:reasons[pair]='closed_or_stale'
        except Exception:
            reasons[pair]='unverified'
    for pair in tuple(valid):
        if pair in getattr(scope,'retired_pairs',()):
            valid.pop(pair)
            reasons[pair]='closed_or_stale'
    return valid,reasons


def _continuation_bindings(scope,out):
    """Only declared binding slots can make an incoming name necessary."""
    plan=scope.request.plan
    start=out.get('next_step')
    if scope.request.action!='execute_actions' or plan is None or type(start) is not int:
        return set()
    result=set()
    for step in plan.steps[start:]:
        for address in (step.target,(step.target or {}).get('root'),step.after):
            if isinstance(address,dict) and 'binding' in address:
                result.add(address['binding'])
    return result


def present(scope,payload,action):
    import copy
    out=copy.deepcopy(payload)
    for obj in (_refs.observed(scope.c) or {}).values():
        scope.remember(obj)
    # Return bindings only if they still denote live objects. Raw Python/prefix
    # responses need the same liveness guarantee as ID-mode responses.
    collector=Projection(scope)
    bindings=out.get('bindings',{})
    needed=_continuation_bindings(scope,out)
    old_bindings={name for name,value in bindings.items() if isinstance(value,BoundAddress)
                  and value.revision!=scope.revision(value['key'])}
    if old_bindings:
        out['bindings']={n:v for n,v in bindings.items() if n not in old_bindings}
    for name,value in bindings.items():
        if name in needed and name not in old_bindings:collector.node(value)
    if scope.request.mode=='id' or action=='get_report_settings':
        # Stop diagnostics and the live active window come before optional
        # historical full results or unused bindings.
        _project({k:v for k,v in out.items() if k not in ('bindings','steps')},action,collector)
    for name,value in bindings.items():
        if name not in needed and name not in old_bindings:collector.node(value)
    if scope.request.mode=='id':
        _project(out,action,collector)
    valid,reasons=_live_pairs(scope,{**collector.pairs,**collector.optional_pairs})
    if action in ('get_report_settings','set_report_settings'):
        scope.guard()
    # A deliberate new binding may refer to a reappeared pair. It has an
    # independent revision witness; historical step results do not. Deliver
    # a new reference for that binding alone, never for the historical pair.
    rebound={}
    for name,value in bindings.items():
        pair=collector.identity(value['key'],value.get('handle'))
        if (isinstance(value,BoundAddress) and pair in scope.retired_pairs and
                value.revision==scope.revision(value['key']) and value.get('handle')):
            try:
                scope.guard()
                scope.live(value)
                rebound[name]=pair
            except Exception:
                pass
    old_bindings.update(name for name,value in bindings.items() if isinstance(value,BoundAddress)
                        and value.revision!=scope.revision(value['key']))
    rebound={n:p for n,p in rebound.items() if n not in old_bindings}
    fresh_pairs=set(rebound.values())
    for pair in tuple(valid):
        if pair in scope.retired_pairs:
            valid.pop(pair)
            reasons[pair]='closed_or_stale'
    valid.update({pair:pair[1] for pair in fresh_pairs})
    if scope.request.mode=='id':
        registry=_refs.for_client(scope.c)
        mandatory={p:valid[p] for p in collector.pairs if p in valid}
        chosen=dict(list(mandatory.items())[:registry.limit])
        refs=registry.publish({key:handle for key,handle in chosen})
        pairs_to_refs={pair:refs[pair[0]] for pair in chosen if pair not in fresh_pairs}
        # Suggestions and blockers can reuse a proved ref or consume a free
        # slot, never evict an already published unrelated reference.
        for pair in collector.optional_pairs:
            if pair in chosen or pair not in valid or pair in mandatory:continue
            key,handle=pair
            old=registry._entries.get(key)
            if old is not None and old[1]==handle:
                pairs_to_refs[pair]=old[0]
            elif old is None and len(registry)<registry.limit:
                pairs_to_refs[pair]=registry.remember(key,handle)
            else:continue
            chosen[pair]=handle
        reasons.update({pair:'ref_limit' for pair in valid if pair not in chosen})
        out=_project(out,action,Projection(scope,pairs_to_refs,reasons))
        valid=chosen
        known_handles={k:o.get('handle') for k,o in scope.known.items()}
        for key,handle in chosen:
            registry.witness(key,handle,known_handles)
        # Projection cannot guarantee a live ref if it has no remaining slot.
        out_bind=out.get('bindings',{})
        for name,pair in rebound.items():
            if pair in chosen:
                out_bind[name]={'ref':refs[pair[0]]}
        missing={name:reasons.get(collector.identity(value['key'],value.get('handle')),'unverified') for name,value in bindings.items()
                 if name in old_bindings or collector.identity(value['key'],value.get('handle')) not in valid or
                 (collector.identity(value['key'],value.get('handle')) in fresh_pairs and name not in rebound)}
        if missing:
            out['bindings']={n:{'ref':v['ref']} for n,v in out_bind.items() if n not in missing}
        elif bindings:
            out['bindings']={n:{'ref':v['ref']} for n,v in out_bind.items()}
    else:
        missing={name:reasons.get(collector.identity(value['key'],value.get('handle')),'unverified') for name,value in bindings.items()
                 if name in old_bindings or collector.identity(value['key'],value.get('handle')) not in valid or
                 (collector.identity(value['key'],value.get('handle')) in fresh_pairs and name not in rebound)}
        if bindings:
            out['bindings']={n:v for n,v in bindings.items() if n not in missing}
    if missing:
        out['unavailable_bindings']=missing
        out['continuation_ready']=out.get('next_step') is not None and not (needed & missing.keys())
    elif action=='execute_actions':
        out['continuation_ready']=out.get('next_step') is not None
    if action=='get_report_settings' and out.get('ok'):
        if any(pair not in valid for pair in collector.pairs):
            out.update(ok=False,complete=False,code='ref_unavailable',
                       error='Some original report setting addresses could not be delivered. Read the report again.')
        scope.guard()
    return out


def _execute(scope):
    R=scope.S
    request=scope.request
    action=request.action
    args={k:v for k,v in request.arguments.items() if k!='connection_id'}
    scope.start_step(action,args)
    if R._blocked_by_version(action,scope.c):
        return R._version_refusal('tc_'+action,R.TOOL_MIN_VERSION.get('tc_'+action),R._conn_ver(scope.c))
    if action=='execute_actions':
        return R._ui_sequences.run(scope,request.plan)
    if action=='answer_dialog':
        target=None
        addr={k:v for k,v in args.items() if k in ('key','handle','ref') and v is not None}
        if addr:target=scope.live(scope.resolve(addr,request.mode))
        return R._ui_dialogs.answer(scope,args,target=target)
    if action=='close_windows':
        return R._window_closing.run(scope,args)
    if action=='close_function_panel':
        return R._command_interface.close_function_panel(scope,args)
    if action in ('open_file','answer_file_dialog'):
        from _file_open import run as run_file
        return run_file(scope,action,args,request.plan)
    if action in ('get_report_settings','set_report_settings'):
        addr={k:args.pop(k) for k in ('key','handle','ref') if k in args}
        target=scope.live(scope.resolve(addr,request.mode))
        if action=='set_report_settings':
            for item in args['settings']:
                if 'ref' not in item and 'key' not in item:
                    continue
                raw={k:item.pop(k) for k in ('key','handle','ref') if k in item}
                resolved=scope.live(scope.resolve(raw,request.mode))
                item.update(key=resolved['key'],handle=resolved['handle'])
        return R._report_settings.run(R,scope.c,action,target['key'],target['handle'],**args)
    return R._file_dialogs.run(scope,action,args,request.plan)


def execute(R,request):
    result=None
    try:
        with scoped(R,request) as scope:
            with recording(scope):
                result=_execute(scope)
            if scope.pair is not None:
                scope.unknown=True
                result=dict(result,ok=False,unsettled_native_action={
                    'method':scope.pair.guid,'key':scope.pair.key,'kind':scope.pair.kind},
                    reconnect_required=True)
                result.setdefault('code','ui_action_unsettled')
                result.setdefault('error','The last native action pair is unresolved.')
            elif scope.unknown and result.get('ok'):
                result=dict(result,ok=False,code='ui_effect_unknown',error='An action effect is not confirmed.')
            # Publish once while the pinned generation is still owned.
            try:
                result=present(scope,result,request.action)
            except Exception as exc:
                result=dict(result,output_error=result_error(exc).get('code','response_unavailable'))
                report_action=request.action in ('get_report_settings','set_report_settings')
                if request.action in ('open_file','answer_file_dialog'):
                    from _file_open import RECEIPT_FIELDS
                    fields=RECEIPT_FIELDS | {'ok','code','error','output_error','reconnect_required'}
                    return dict({k:v for k,v in result.items() if k in fields},continuation_ready=False)
                if report_action:
                    # Keep partial setting observations and receipts when no
                    # reference can be safely delivered. Never expose stale
                    # addresses from an interrupted report composition.
                    def strip_refs(value):
                        if isinstance(value,list):return [strip_refs(v) for v in value]
                        if not isinstance(value,dict):return value
                        return {k:strip_refs(v) for k,v in value.items()
                                if k not in ('key','handle','ref','blocker_key','blocker_handle','blocker_ref')}
                    result=strip_refs(result)
                    if result.get('ok'):
                        result.update(ok=False,complete=False,code='report_response_unavailable',
                                      error='The report result could not be verified for delivery.')
                # Never expose stale raw nested targets in ID mode after a
                # failed publication. Preserve the action receipt separately.
                if request.mode=='id' and not report_action:
                    result={k:v for k,v in result.items() if k in ('ok','status','complete','total_steps','completed_steps',
                        'stopped_at','next_step','code','error','output_error','prepared_count','requested_count',
                        'clear_confirmed','preparation_uncertain','closed_count','remaining_count','answered','dialog_closed',
                        'panel_closed','action_sent','reconnect_required','changes_started','changed','ui_changed','completed_count',
                        'verified','step_receipts')}
                    result['continuation_ready']=False
            return result
    except Exception as exc:
        error=result_error(exc)
        if result is not None:
            result.update(ok=False,output_error=error.get('code'))
            return result
        if request.action=='execute_actions':
            return dict(error,status='failed',complete=False,total_steps=len(request.plan.steps),completed_steps=0,next_step=None)
        return error


def connected(R,action,kw,connection_id):
    request=REQUEST.get()
    if request is None:
        request=capture(R._connection_pool(),prepare(R,action,kw,R._address_mode()))
    result=R._scenario_draft_capture.run(R,request.witness.client,action,lambda: execute(R,request))
    if connection_id:
        result['connection_id']=connection_id
    result=R._profiles.redact(result)
    R._call_logging.observe(result)
    if R._execution.get() is None:
        result=R._response.compact_result(result,action,connection_count=len(R._connection_pool().entries))
    try:
        if action=='get_report_settings' and R._execution.get() is None and R._format_result is not None:
            return R._deliver(R._response.respond_action(result,action,addrs=True))
        return R._deliver(result)
    except Exception:
        receipt={k:v for k,v in result.items() if k in ('ok','status','complete','total_steps','completed_steps',
            'stopped_at','next_step','code','error','prepared_count','closed_count','answered','dialog_closed','panel_closed','action_sent',
            'changes_started','changed','ui_changed','completed_count','verified','step_receipts')}
        if action in ('get_report_settings','set_report_settings'):
            receipt.update(ok=False,complete=False,code='report_response_unavailable',error='The report result could not be encoded.')
        if action in ('open_file','answer_file_dialog'):
            from _file_open import RECEIPT_FIELDS
            receipt.update({k:v for k,v in result.items() if k in RECEIPT_FIELDS})
        return R._deliver(dict(receipt,output_error='response_encoding_failed',continuation_ready=False))


def direct(R,action,args):
    # Direct runtime handlers use raw addresses; public MCP and Client calls
    # enter via dispatch above. Preserve the existing direct-handler use.
    try:
        req=prepare(R,action,{k:v for k,v in args.items() if v is not None},'off')
        capture(R._connection_pool(),req)
        with req.witness.pool.use(req.witness.entry,action=action,timeout=max(0,req.queue_deadline-time.monotonic()),
                                   queue_deadline=req.queue_deadline):
            return execute(R,req)
    except Exception as exc:
        return result_error(exc)
