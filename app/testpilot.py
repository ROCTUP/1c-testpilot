"""Synchronous Python API for 1C Testpilot. No MCP server is created or started."""
from functools import partial
from contextlib import ExitStack, contextmanager, nullcontext
import inspect
import math
import sys
import threading
import time
import uuid
from typing import Mapping

import _runtime as R
import _html_context_snapshots
import _snapshot_delivery
from _screenshots import Screenshot

__all__ = ['Client', 'Element', 'SearchPage', 'ActionError', 'Screenshot']


def _file_arguments_error(client,action,arguments):
    if action in ('get_screenshot','get_html_screenshot'):
        token=R._execution.set(client._runtime)
        try:
            R._artifacts.destination(R,arguments.get('filename'),
                True if arguments.get('return_image') is None else arguments['return_image'])
        except R._artifacts.ArtifactError as exc:
            return exc.result()
        finally:R._execution.reset(token)
    if action=='launch_client' and arguments.get('screen_resolution') is not None:
        if not R._window_geometry.valid_resolution(arguments['screen_resolution']):
            return R._window_geometry.resolution_error(arguments['screen_resolution'],arguments.get('desktop'))


class ActionError(RuntimeError):
    """An action failed; result preserves partial results and 1C diagnostics."""
    def __init__(self, action, result):
        self.action, self.result = action, result
        self.code = result.get('code', 'action_failed')
        detail = result.get('error') or result.get('message') or result.get('connect_error') or self.code
        super().__init__(f'{action}: {detail}')


def _navigation_arguments_error(action, arguments, *, element=False):
    """Validate a composition's public arguments before waiting for a client."""
    if not R._row_navigation.multi(action, arguments):
        return None
    supplied = {k: v for k, v in arguments.items() if not (element and k == 'check')}
    error = None
    if 'connection_id' in supplied:
        error = dict(ok=False, code='invalid_connection_id', error='This Client selects its own connection; omit connection_id.')
    elif element and any(k in supplied for k in ('key','handle','root_key','ref','root_ref')):
        error = dict(ok=False, code='invalid_arguments', error='The Element selects its own target.')
    elif not element and any(supplied.get(k) is None for k in ('key','handle')):
        error = dict(ok=False, code='invalid_arguments', error='Supply the table key and handle from discovery.')
    else:
        try:
            Client._validate(action, supplied)
            if not element:
                R.tc1c.validate_address(supplied['key'], supplied['handle'])
        except (TypeError, ValueError) as exc:
            error = dict(ok=False, code='invalid_arguments', error=str(exc))
    return R._row_navigation.zero(action, arguments, error) if error is not None else None


class Client:
    """One test-client connection. Use a context manager to release owned resources.

    Client(profile='demo') starts that profile on entering the context. connect()
    attaches to an existing client; launch_client() starts an owned process.
    launch_client(code_epf='.../Testpilot.epf') prepares code, queries, metadata and custom BSL functions.
    The path can come from the profile or TC1C_CODE_EPF; code_epf='' skips the processing.
    launch_client(code_processor='Обработка.ЮТТестПилот') uses the Helper form embedded in the extension;
    code_processor is mutually exclusive with code_epf.
    close() stops owned processes and only disconnects from externally started ones.
    All actions are also available as call('action', **parameters), returning Python
    dictionaries (or Screenshot for get_screenshot). Failed actions raise ActionError.
    """
    def __init__(self, profile=None):
        self.profile = profile
        self._runtime = R.Runtime()
        self._html_reader = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._reference_lock = threading.RLock()
        self._generation = 0
        self._closed = False

    @property
    def connection_id(self):
        entries = self._runtime.pool.list()
        return entries[0]['connection_id'] if entries else None

    def __enter__(self):
        if self.profile is not None and self.connection_id is None:
            try:
                self.start()
            except BaseException:
                self.__exit__(*sys.exc_info())
                raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.close()
        except Exception as cleanup:
            if exc is None:
                raise
            # Preserve the original test failure, but do not hide cleanup failures.
            if hasattr(exc, 'add_note'):
                exc.add_note(f'Testpilot cleanup failed: {cleanup}')
            else:
                import warnings
                warnings.warn(f'Testpilot cleanup failed: {cleanup}', RuntimeWarning)

    def start(self, **overrides):
        """Launch/connect using the named YAML profile, with explicit overrides."""
        profiles = self.call('list_profiles')['profiles']
        profile = next((p for p in profiles if p['name'] == self.profile), None)
        if profile is None:
            raise ActionError('start', {'code': 'profile_not_found', 'error': 'Choose a name from list_profiles.'})
        return self.call(profile['action'], profile=self.profile, **overrides)

    def call(self, action, *, check=True, **arguments):
        """Call an existing Testpilot action. check=False returns expected refusals."""
        if action == 'run_compatible_scenario' and arguments.get('framework') == 'vanessa':
            return self._vanessa_call(check, arguments)
        if action in R._diagnostic_reads.ACTIONS:
            return self._diagnostic_call(action,check,arguments)
        invalid=R._scenario_uilog.arguments_error(R,action,arguments)
        if invalid is not None or R._scenario_uilog.is_local(action,arguments):
            if invalid is None:
                if self._closed:
                    invalid=dict(ok=False,code='client_closed',error='Create a new Client after close().')
                elif 'connection_id' in arguments:
                    invalid=dict(ok=False,code='invalid_connection_id',error='This Client selects its own connection; omit connection_id.')
            result=invalid if invalid is not None else self._runtime.call(action,arguments)
            if check and result.get('ok') is False:raise ActionError(action,result)
            return result
        if R._scenario_uilog.prepare_replay(action,arguments) and R._scenario_uilog.PREPARED.get() is None:
            # Read and admit the static plan before joining the live Python
            # queue. A late static error cannot cause logging or UI probes.
            P=R._scenario_uilog
            plan=None
            execution=R._execution.set(self._runtime)
            try:
                if self._closed:P.bad('client_closed','Create a new Client after close().')
                if 'connection_id' in arguments:P.bad('invalid_connection_id','This Client selects its own connection; omit connection_id.')
                error=R._action_argument_error(R.tc_run_scenario,arguments)
                if error:raise ActionError(action,error)
                entry=self._runtime.pool.select(offline=True)
                if entry is None or entry.state.get('client') is None:P.bad('not_connected','Connect to a test client first.')
                c=entry.state['client'];stamp=P.transport(c)
                plan,report=P.admission(R,arguments,entry.state)
                if report is not None and not report['ok']:
                    if check:raise ActionError(action,report)
                    return report
                token=P.PREPARED.set((plan,c,stamp))
                try:return self.call(action,check=check,**arguments)
                finally:P.PREPARED.reset(token)
            except (P.ScenarioError,R._connections.ConnectionError) as exc:
                result=dict(ok=False,code=exc.code,error=str(exc),executed=0,played=0,**exc.details)
                if check:raise ActionError(action,result) from None
                return result
            except ActionError as exc:
                if check:raise
                return exc.result
            finally:
                if plan:plan.release()
                R._execution.reset(execution)
        if R._reference_state.extended(action,arguments):
            return self._reference_call(action,check,arguments)
        if R._ui_operations.enhanced(action,arguments):
            return self._ui_call(action,check,arguments)
        if action in R._checks.ACTIONS:
            return self._check_call(action,check,arguments)
        if action in R._navigation_links.ACTIONS:
            result = (dict(ok=False, code='client_closed', error='Create a new Client after close().')
                      if self._closed else R._navigation_links.dispatch(action, arguments))
            if check and not result.get('ok'):
                raise ActionError(action, result)
            return result
        invalid = (R._action_observation.public_error(action, arguments) or
                   R._element_observation.public_error(action, arguments) or
                   R._row_arguments_error(action, arguments) or _navigation_arguments_error(action, arguments)
                   or R._connection_readiness.public_error(action, arguments) or R._list_settings.public_error(action, arguments)
                   or R._document_exports.arguments_error(action, arguments)
                   or R._window_geometry.public_error(action,arguments) or _file_arguments_error(self,action,arguments))
        if invalid is not None:
            if check: raise ActionError(action, invalid)
            return invalid
        deadlines = nullcontext() if R._row_navigation.multi(action, arguments) else R._html_dom.call_deadline(action, arguments)
        with deadlines, _html_context_snapshots.delivery(self._html_reader) as transaction, \
                _snapshot_delivery.request(self._html_reader, action) as form_tx:
            context = nullcontext()
            if action == 'wait_client_ready':
                if 'connection_id' in arguments:
                    raise ValueError('This Client selects its own connection; omit connection_id.')
                if self._closed:
                    raise ActionError(action, {'code': 'client_closed', 'error': 'Create a new Client after close().'})
                try:
                    witness = R._connection_readiness.capture_admission(self._runtime.pool)
                except R._connections.ConnectionError as exc:
                    invalid = R._connection_readiness.connection_failure(exc)
                    if check:
                        raise ActionError(action, invalid) from None
                    return invalid
                end = R._connection_readiness.queue_limit(self._runtime.pool, R._html_dom.DEADLINE.get())
                context = R._connection_readiness.admitted(witness, end)
            with context:
                result = self._call(action, check, arguments)
            if not isinstance(result, dict) or result.get('ok') is not True:
                return result
            failure = form_tx.finish(result == form_tx.expected)
            if failure is not None:
                if check:
                    raise ActionError(action, failure)
                return failure
            if transaction.proposal is not None and result != transaction.proposal[0]:
                failure = _html_context_snapshots.fail('html_context_delivery_lost','The HTML result could not be delivered unchanged.')
            else:
                failure = transaction.finish()
            if failure is not None:
                if check: raise ActionError(action, failure)
                return failure
            return result

    def execute_recorded_step(self, step, *, bindings=None):
        """Execute an exact typed step from a converted UILOG pytest test.

        Not a general action dispatcher: only the recorded codec, stable target
        and its original guards are admitted. The current Client owns all I/O.
        """
        import _scenario_python
        return _scenario_python.execute(self, step, bindings)

    def _reference_call(self,action,check,arguments,*,element=None):
        V=R._reference_state
        C=V.C
        if 'connection_id' in arguments:
            raise ValueError('This Client selects its own connection; omit connection_id.')
        try:
            if self._closed:C.fail('client_closed','Create a new Client after close().')
            if element is not None:
                if any(k in arguments for k in ('key','handle','root_key','ref','root_ref')):
                    C.fail('invalid_arguments','The Element selects its own target.')
                if action not in V.DOCUMENT_ACTIONS | {'save_baseline','check_baseline'} or any(
                        arguments.get(k) is not None for k in ('source_filename','artifact_id','export_id','snapshot_id')):
                    C.fail('invalid_arguments','Use Client for saved files and snapshots, not a live Element.')
                arguments=dict(arguments,**element.address)
            args=V.validate(action,arguments,'off')
            file_only=V.offline(action,args) and not args.get('snapshot_id')
            if file_only and args.get('export_id'):
                reader=_snapshot_delivery.READER.set(self._html_reader)
                try:file_only=self._runtime.document_exports.describe(args['export_id'])['owner'] is None
                except R._snapshots.Failure as exc:return self._reference_refusal(action,check,V._exception(exc))
                finally:_snapshot_delivery.READER.reset(reader)
            lock=self._reference_lock if file_only else self._lock
            deadline=time.monotonic()+args.get('io_timeout',args['timeout'])
            inherited=C.DEADLINE.get()
            if inherited is not None:deadline=min(deadline,inherited)
            token=C.DEADLINE.set(deadline)
            try:
                remaining=deadline-time.monotonic()
                if remaining<=0 or not lock.acquire(timeout=remaining):
                    C.fail('connection_busy','The reference operation expired in the Client queue.')
                try:
                    if self._closed:C.fail('client_closed','Create a new Client after close().')
                    if element is not None and element._generation!=self._generation:
                        C.fail('stale_element','Find the element again after reconnecting.')
                    with _snapshot_delivery.request(self._html_reader,action) as tx,R._form_observation.input_witness():
                        if element is not None and action=='read_document' and args.get('presentation')=='table':
                            current=element.address
                            if current!={k:arguments[k] for k in ('key','handle')}:
                                C.fail('ref_unavailable','The original document field changed in the queue.')
                            R._element_observation.witness_original(R,current['key'],current['handle'],element._lineage)
                        result=self._runtime.call(action,arguments)
                        failure=tx.finish(result==tx.expected)
                        if failure is not None:result=failure
                finally:lock.release()
            finally:C.DEADLINE.reset(token)
        except ActionError as exc:
            result=exc.result
        except C.Failure as exc:
            result=exc.result()
        except R._refs.RefError as exc:
            result=dict(ok=False,code=exc.code,error=str(exc))
        if check and not result.get('ok'):
            raise ActionError(action,result)
        return result

    @staticmethod
    def _reference_refusal(action,check,result):
        if check:raise ActionError(action,result)
        return result

    def _ui_call(self,action,check,arguments,*,elements=()):
        U=R._ui_operations
        try:
            if 'connection_id' in arguments:
                U.fail('invalid_arguments','This Client selects its own connection; omit connection_id.')
            request=U.prepare(R,action,arguments,'off')
            if self._closed:U.fail('client_closed','Create a new Client after close().')
            U.capture(self._runtime.pool,request)
            remaining=request.queue_deadline-time.monotonic()
            if remaining<=0 or not self._lock.acquire(timeout=remaining):
                U.fail('connection_busy','The operation expired in the Client queue.',stage='queue')
            try:
                request.witness.verify()
                if self._closed:U.fail('client_closed','Create a new Client after close().')
                for element in elements:
                    if element.client is not self or element._generation!=self._generation:
                        U.fail('stale_element','Find the element again after reconnecting.')
                if action=='close_function_panel' and elements:
                    request.witness.root_handle=elements[0].address['handle']
                with U.admitted(request),R._form_observation.input_witness(), _snapshot_delivery.request(self._html_reader, action):
                    for element in elements:
                        addr=element.address
                        R._element_observation.witness_original(R,addr['key'],addr.get('handle'),element._lineage)
                    result=self._runtime.call(action,arguments)
            finally:
                self._lock.release()
        except Exception as exc:
            result=U.result_error(exc)
        if check and not result.get('ok'):
            raise ActionError(action,result)
        return result

    def _diagnostic_call(self,action,check,arguments,*,element=None):
        D=R._diagnostic_reads
        try:
            if 'connection_id' in arguments:
                D.fail('invalid_arguments','This Client selects its own connection; omit connection_id.')
            if self._closed:
                D.fail('client_closed','Create a new Client after close().')
            if element is not None:
                if action=='get_event_log' or any(k in arguments for k in ('ref','key','handle')):
                    D.fail('invalid_arguments','Use the Element form address or call get_event_log on Client.')
                arguments=dict(arguments,**element.address)
            args=D.validate(action,arguments,'off')
            with D.deadline_for(args['timeout']) as end:
                witness=D.capture(self._runtime.pool,args)
                cancelled=threading.Event()
                cancel_token=D.CANCEL.set(cancelled)
                try:
                    with D.running(self._html_reader,cancelled):
                        D.acquire(self._lock,end)
                        try:
                            if self._closed or element is not None and element._generation!=self._generation:
                                D.fail('ref_unavailable','The client or original element is no longer available.')
                            with _snapshot_delivery.request(self._html_reader,action):
                                origin=D.ADMISSION.set(witness)
                                lineage=D.LINEAGE.set(element._lineage if element is not None else ())
                                try:result=self._runtime.call(action,arguments)
                                finally:
                                    D.ADMISSION.reset(origin)
                                    D.LINEAGE.reset(lineage)
                        finally:self._lock.release()
                finally:
                    cancelled.set()
                    D.CANCEL.reset(cancel_token)
        except ActionError as exc:
            result=exc.result
        except (D.Failure,R._connections.ConnectionError) as exc:
            result=D.exception(exc)
        if check and not result.get('ok'):raise ActionError(action,result)
        return result

    def _check_call(self, action, check, arguments, *, elements=()):
        C=R._checks
        result=C.public_error(action,arguments,'off')
        if result is None and 'connection_id' in arguments:
            result=C.refusal('invalid_arguments','This Client selects its own connection; omit connection_id.')
        try:
            if result is None:
                if self._closed:
                    C.fail('client_closed','Create a new Client after close().')
                witness=C.capture(self._runtime.pool,action,arguments,'off')
                remaining=witness.queue_deadline-time.monotonic()
                if remaining<=0 or not self._lock.acquire(timeout=remaining):
                    C.fail('connection_busy','The check expired in the Client queue.')
                try:
                    if self._closed:
                        C.fail('client_closed','Create a new Client after close().')
                    witness.verify()
                    for element in elements:
                        if element.client is not self or element._generation!=self._generation:
                            C.fail('stale_element','Find the element again after reconnecting.')
                    if action=='check_objects' and elements:
                        witness.root_handle=elements[0].address['handle']
                    with C.admitted(witness):
                        result=self._runtime.call(action,arguments)
                finally:
                    self._lock.release()
        except C.Failure as exc:
            result=exc.result()
        if check and not result.get('ok'):
            raise ActionError(action,result)
        return result

    def _vanessa_call(self, check, arguments):
        from compatible_scenarios.vanessa.runner import deadline_after
        from compatible_scenarios.errors import Failure

        action = 'run_compatible_scenario'
        try:
            end = deadline_after(arguments.get('timeout', 1800))
            if 'connection_id' in arguments:
                raise Failure('invalid_connection_id', 'This Client selects its own connection; omit connection_id.')
            self._validate(action, arguments)
            generation = self._generation
            offline = arguments.get('check_only') is True
            limit = min(self._runtime.pool.wait_timeout, max(0, end - time.monotonic()))
            if not offline and not self._lock.acquire(timeout=limit):
                raise Failure('connection_busy', 'The scenario expired in the Client queue.')
            try:
                if self._closed:
                    raise Failure('client_closed', 'Create a new Client after close().')
                if not offline and self._generation != generation:
                    raise Failure('connection_changed', 'The original Client connection changed in the queue.')
                previous = None if offline else self._connected_object()
                token = R._compatible_deadline.set(end)
                try:
                    result = self._runtime.call(action, arguments)
                finally:
                    R._compatible_deadline.reset(token)
                    if not offline and self._connected_object() is not previous:
                        self._generation += 1
            finally:
                if not offline:
                    self._lock.release()
        except Failure as exc:
            result = exc.result
        if check and result.get('ok') is False:
            raise ActionError(action, result)
        return result

    def _call(self, action, check, arguments):
        control = action == 'list_connections' or (action == 'disconnect' and arguments.get('force') is True)
        bounded = (action in ('click_html_point', 'select_value', 'select_values', 'get_value_types', 'get_report_settings','set_report_settings', 'wait_client_ready', 'get_artifact_link', 'get_window_geometry', 'set_window_geometry')
                   or action=='get_html_screenshot' and arguments.get('filename') is not None or R._list_settings.enhanced(action, arguments) or R._html_dom.expanded_history(action, arguments)
                   or R._minor_ui.new_selection(action,arguments) or R._html_dom.composed_action(action, arguments) or R._html_dom.bounded_context_read(action, arguments) or R._document_exports.composed(action, arguments))
        result = None if control else self._acquire(expanded=bounded)
        if result is not None:
            if R._row_navigation.multi(action, arguments):
                deadline = R._html_dom.DEADLINE.get()
                if deadline is not None and time.monotonic() >= deadline and result.get('code') == 'connection_busy':
                    result = R._row_navigation.expired_queue(action, arguments)
            result = R._row_navigation.zero(action, arguments, result, stage='queue')
            if check: raise ActionError(action, result)
            return result
        try:
            if self._closed:
                if R._row_navigation.multi(action, arguments):
                    result = R._row_navigation.zero(action, arguments, dict(ok=False, code='client_closed', error='Create a new Client after close().'))
                    if check:
                        raise ActionError(action, result)
                    return result
                raise ActionError(action, {'code': 'client_closed', 'error': 'Create a new Client after close().'})
            if action not in R._ACTION_GROUP:
                raise ValueError(f'Unknown Testpilot action: {action}')
            if 'connection_id' in arguments:
                if R._row_navigation.multi(action, arguments):
                    result = R._row_navigation.zero(action, arguments, dict(ok=False, code='invalid_connection_id',
                                  error='This Client selects its own connection; omit connection_id.'))
                    if check:
                        raise ActionError(action, result)
                    return result
                raise ValueError('This Client selects its own connection; omit connection_id.')
            invalid = (R._value_selection.public_error(action, arguments) or R._form_observation.public_error(action, arguments) or
                       (R._html_dom.public_error(action, arguments)
                        if R._html_dom.enhanced_parameters(action, arguments) else None))
            if invalid is not None:
                if check:
                    raise ActionError(action, invalid)
                return invalid
            if action in ('get_screenshot', 'get_html_screenshot') and not R.SCREENSHOTS:
                result = {'ok': False, 'code': 'screenshots_disabled', 'error': 'Screenshots are disabled.'}
            else:
                try:
                    self._validate(action, arguments)
                except TypeError as exc:
                    if not R._row_navigation.multi(action, arguments):
                        raise
                    result = R._row_navigation.zero(action, arguments, dict(ok=False, code='invalid_arguments', error=str(exc)))
                    if check:
                        raise ActionError(action, result) from None
                    return result
                ready = action == 'wait_client_ready'
                previous = None if ready else self._connected_object()
                try:
                    result = self._runtime.call(action, arguments)
                except (OSError, RuntimeError) as exc:
                    result = R._row_navigation.zero(action, arguments, {'ok': False, 'code': 'operation_failed', 'error': str(exc)})
                finally:
                    if not ready and self._connected_object() is not previous:
                        self._generation += 1
            if check and isinstance(result, dict) and result.get('ok') is False:
                raise ActionError(action, result)
            return result
        finally:
            if not control: self._lock.release()

    def _busy_result(self):
        entries = self._runtime.pool.list()
        result = {'ok': False, 'code': 'connection_busy', 'error': 'The previous action is still running.',
                  'queue_timeout': self._runtime.pool.wait_timeout}
        if entries:
            result.update({k: entries[0][k] for k in ('connection_id', 'busy', 'active_action', 'active_seconds')})
        return result

    def _acquire(self, *, expanded):
        if R._html_dom.DEADLINE_ACTION.get() == 'wait_client_ready':
            end = R._connection_readiness.QUEUE_DEADLINE.get()
            deadline = R._html_dom.DEADLINE.get()
            budget = end - time.monotonic()
            if budget <= 0 or not self._lock.acquire(timeout=budget):
                if end == deadline:
                    return R._connection_readiness.expired_queue()
                witness = R._connection_readiness.ADMISSION.get()
                return R._connection_readiness.busy_queue(**(witness.entry.activity() if witness.entry else {}))
            return None
        budget = R._html_dom.queue_budget(R._html_dom.DEADLINE.get())
        limit = self._runtime.pool.wait_timeout
        if not self._lock.acquire(timeout=limit if budget is None else min(limit, budget)):
            return R._html_dom.expired_queue() if expanded and budget is not None and budget <= limit else self._busy_result()

    @contextmanager
    def _access(self, action, *, expanded=False):
        blocked = self._acquire(expanded=expanded)
        if blocked is not None:
            raise ActionError(action, blocked)
        previous, generation = self._connected_object(), self._generation
        try: yield
        except R._connections.ConnectionError as exc:
            raise ActionError(action, dict(ok=False, code=exc.code, error=str(exc), **exc.details)) from exc
        finally:
            # Element verification can finish deferred disconnect cleanup before
            # reaching Client.call. Invalidate its elements on that path as well.
            if self._generation == generation and self._connected_object() is not previous:
                self._generation += 1
            self._lock.release()

    def _connected_object(self):
        with self._runtime.pool.lock:
            return next((entry.state.get('client') for entry in self._runtime.pool.entries.values()), None)

    def wait_until(self, description, probe, *, condition, timeout=120, interval=1):
        """Poll a read until condition(result) is true; return that result.

        Explicitly groups probes in the journal. Exceptions abort the wait; only
        a false condition is retried. timeout bounds polling, not an in-flight call.
        """
        if not isinstance(description, str) or not description.strip():
            raise ValueError('description must be a nonempty string')
        if not callable(probe) or not callable(condition):
            raise TypeError('probe and condition must be callable')
        for name, value in (('timeout', timeout), ('interval', interval)):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value < 0 or (name == 'interval' and value == 0)):
                raise ValueError(f'{name} must be finite and ' + ('positive' if name == 'interval' else 'nonnegative'))
        with self._access('wait_until'):
            if self._closed:
                raise ActionError('wait_until', dict(ok=False, code='client_closed'))
            if R._call_logging.WAIT.get() is not None:
                raise ValueError('Nested waits are not supported')
            journal = next((e.state.get('_call_journal') for e in self._runtime.pool.entries.values()), None)
            identity = None
            if R.LOGGING and journal is not None and journal.active:
                try:
                    identity = journal.begin_wait(R._profiles.redact(description), timeout, interval)
                except Exception:
                    journal.pause('log_write_failed')
            token = R._call_logging.WAIT.set((journal, identity))
            started = time.monotonic()
            deadline = started + timeout
            attempts, last, outcome = 0, None, None
            try:
                while True:
                    if attempts and time.monotonic() >= deadline:
                        raise ActionError('wait_until', dict(ok=False, code='wait_timeout',
                            error='The condition was not met before the polling deadline.', last_result=last))
                    attempts += 1
                    last = probe()
                    if condition(last):
                        outcome = dict(ok=True, value=last)
                        return last
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ActionError('wait_until', dict(ok=False, code='wait_timeout',
                            error='The condition was not met before the polling deadline.', last_result=last))
                    time.sleep(min(interval, remaining))
            except BaseException as exc:
                outcome = (exc.result if isinstance(exc, ActionError) else
                           dict(ok=False, exception=type(exc).__name__, error=str(exc)))
                raise
            finally:
                R._call_logging.WAIT.reset(token)
                if identity is not None:
                    try:
                        journal.finish_wait(identity, R._profiles.redact(outcome), attempts, time.monotonic() - started)
                    except Exception:
                        journal.pause('log_write_failed')

    @staticmethod
    def _validate(action, arguments):
        """Validate before side effects, without depending on MCP's merged schema."""
        from pydantic import TypeAdapter, ValidationError
        fn = R._ACTIONS[R._ACTION_GROUP[action]][action]
        params = inspect.signature(fn).parameters
        for name, value in arguments.items():
            if name == 'profile' and action in ('connect', 'launch_client'):
                annotation = str
            elif name in ('code_epf', 'code_processor') and action == 'launch_client':
                annotation = str
            elif name in params:
                annotation = params[name].annotation
            else:
                raise TypeError(f'{action}: unexpected parameter {name!r}')
            if value is not None and annotation is not inspect.Parameter.empty:
                try:
                    TypeAdapter(annotation).validate_python(value, strict=True)
                except ValidationError:
                    # ValidationError's text includes the input, possibly a password.
                    message = f'{action}: invalid value for parameter {name!r}'
                    if action in ('find_rows', 'set_row_values') and name == 'conditions':
                        message += ('. Expected a list of 1–32 objects: '
                                    '[{"column": "Name", "text": "Bolt", "match": "exact"}]. '
                                    'column is a nonempty displayed column title; text is a string. '
                                    'match is optional: exact (default), contains, starts_with, ends_with.')
                    raise TypeError(message) from None

    def __getattr__(self, name):
        if name in R._ACTION_GROUP:
            return partial(self.call, name)
        raise AttributeError(name)

    def find_objects(self, **criteria):
        with self._access('find_objects'),R._refs.python_lineage_capture() as lineage:
            result = self.call('find_objects', **criteria)
            if (criteria.get('visible_only') is True and (result.get('ok') is not True or result.get('complete') is not True)
                    or result.get('ok') is False and 'objects' not in result):
                raise ActionError('find_objects', result)
            objects = [Element(self, obj, lineage=lineage) for obj in result['objects']]
            return SearchPage(objects, result) if 'next_cursor' in result else objects

    def find_object(self, **criteria):
        """Find exactly one object; fail rather than choosing between ambiguous matches."""
        if criteria.get('limit') is not None or criteria.get('cursor') is not None:
            raise TypeError('find_object requires a complete search; use find_objects for paging.')
        with self._access('find_object'),R._refs.python_lineage_capture() as lineage:
            result = self.call('find_objects', **criteria)
            if criteria.get('visible_only') is True and (result.get('ok') is not True or result.get('complete') is not True):
                raise ActionError('find_object', result)
            objects = result['objects']
            if len(objects) != 1:
                raise ActionError('find_object', dict(ok=False,
                    code='object_not_found' if not objects else 'ambiguous_object',
                    error=f'Expected one element, found {len(objects)}.',
                    objects=objects, **{k: result[k] for k in (
                        'suggestions', 'suggestions_truncated', 'suggested_parameters', 'note') if k in result}))
            return Element(self, objects[0], lineage=lineage)

    def read_fields(self, targets, properties=None, effective=False):
        with self._access('read_fields'),R._form_observation.input_witness():
            values=[]
            for element in targets:
                address=self._address(element)
                if isinstance(element, Element):
                    try:R._element_observation.witness_original(R,address['key'],address['handle'],element._lineage)
                    except R._refs.RefError as exc:raise ActionError('read_fields',dict(ok=False,code=exc.code,error=str(exc))) from exc
                values.append(address)
            return self.call('read_fields',targets=values,properties=properties,effective=effective)

    def set_fields(self, values: Mapping, *, form=None, skip_unchanged=False, field_timeout=5,
                   observe_changes=None, diagnostics_wait=None):
        """Fill {Element or exact name: text, boolean, or {"select": options}} in order."""
        if not isinstance(values, Mapping):
            raise TypeError('set_fields expects a mapping of Element to text, boolean, or {"select": options}.')
        with self._access('set_fields'), R._form_observation.input_witness():
            entries = []
            for element, value in values.items():
                address = {'name': element} if isinstance(element, str) else self._address(element)
                if isinstance(element, Element):
                    try:
                        R._element_observation.witness_original(R, address['key'], address.get('handle'), element._lineage)
                    except R._refs.RefError as exc:
                        raise ActionError('set_fields', dict(ok=False, code=exc.code, error=str(exc))) from exc
                entry = dict(value) if isinstance(value, Mapping) and set(value) == {'select'} else {
                    'checked' if type(value) is bool else 'text': value}
                entries.append({**address, **entry})
            options = {}
            if form is not None:
                options.update(self._address(form))
            if skip_unchanged:
                options['skip_unchanged'] = skip_unchanged
            if field_timeout != 5:
                options['field_timeout'] = field_timeout
            if observe_changes is not None:
                options['observe_changes'] = observe_changes
            if diagnostics_wait is not None:
                options['diagnostics_wait'] = diagnostics_wait
            return self.call('set_fields', entries=entries, **options)

    def check_fields(self, mapping: Mapping, *, form=None, timeout=0, interval=.25,
                     max_differences=20, max_value_chars=500, check=True):
        """Check {Element or exact name: {property: expectation}} on one form."""
        if not isinstance(mapping, Mapping):
            raise TypeError('check_fields expects a mapping of Element or exact name to expected properties.')
        elements=[]
        entries=[]
        try:
            for element,properties in mapping.items():
                if not isinstance(properties,Mapping) or any(k in properties for k in ('name','ref','key','handle')):
                    R._checks.fail('invalid_arguments','Each mapped value must contain only expected field properties.')
                if isinstance(element,str):
                    address={'name':element}
                else:
                    if not isinstance(element,Element) or element.client is not self:
                        R._checks.fail('connection_mismatch','The element must belong to this Client.')
                    address=element.address
                    elements.append(element)
                entries.append(dict(address,**properties))
            args=dict(checks=entries,timeout=timeout,interval=interval,max_differences=max_differences,max_value_chars=max_value_chars)
            if form is not None:
                if not isinstance(form,Element) or form.client is not self:
                    R._checks.fail('connection_mismatch','The form must belong to this Client.')
                args.update(form.address);elements.append(form)
        except (R._checks.Failure,ActionError) as exc:
            result=exc.result() if isinstance(exc,R._checks.Failure) else R._checks.refusal(exc.result.get('code','stale_element'),str(exc))
            if check:raise ActionError('check_fields',result) from exc
            return result
        return self._check_call('check_fields',check,args,elements=elements)

    def _address(self, element):
        if not isinstance(element, Element) or element.client is not self:
            raise ValueError('The element must belong to this Client.')
        return element.address

    def close(self):
        """Release this session; a failed stop retains ownership so close can be retried."""
        R._diagnostic_reads.cancel_reader(self._html_reader)
        with self._access('close'), self._reference_lock:
            if self._closed:
                return
            entries = self._runtime.pool.list()
            if entries:
                self.call('stop_client' if entries[0]['launched'] else 'disconnect')
            self._runtime.pool.close()
            self._runtime.snapshots.clear()
            self._runtime.document_exports.clear()
            R._diagnostic_reads.drop_reader(self._runtime.pool,self._html_reader)
            registry=getattr(self._runtime,'reference_registry',None)
            if registry is not None:registry.close()
            self._closed = True
            self._generation += 1
        import _pdf_report
        for journal in list(self._runtime.pdf_journals):
            _pdf_report.wait(journal)
        self._runtime.pdf_journals.clear()


class SearchPage(list):
    """A page of Elements; pass next_cursor to Client.find_objects for the next page."""
    def __init__(self, objects, result):
        super().__init__(objects)
        self.total = result['total']
        self.offset = result['offset']
        self.has_more = result['has_more']
        self.next_cursor = result['next_cursor']


class Element:
    """An element discovered in this session; rediscover after reconnecting."""
    def __init__(self, client, info, *, lineage=None):
        self.client, self.info = client, dict(info)
        self._generation = client._generation
        self._retired = False
        self._lineage=R._refs.ancestor_witnesses(info['key'],info.get('handle'),lineage or {})
        if hasattr(getattr(client,'_runtime',None),'_elements'):
            client._runtime._elements.add(self)

    @property
    def address(self):
        if self.client._closed or self._generation != self.client._generation:
            raise ActionError('element', {'code': 'stale_element', 'error': 'Find the element again after reconnecting.'})
        if self._retired:
            raise ActionError('element', {'ok':False,'code':'ref_unavailable','error':'The original element was replaced or disappeared. Find it again.'})
        return {'key': self.info['key'], 'handle': self.info.get('handle')}

    @contextmanager
    def _remember_loss(self):
        try:
            yield
        except R._refs.RefError as exc:
            self._retired=True
            raise ActionError('element',dict(ok=False,code=exc.code,error=str(exc))) from exc
        except ActionError as exc:
            if exc.code=='ref_unavailable':self._retired=True
            raise

    def _live_object(self, action, address, *, expanded=False, preparation=None, ready_arguments=None):
        # The caller holds the client lock through verification and the operation.
        pool = self.client._runtime.pool
        with pool.lock:
            connection = next(iter(pool.entries.values()), None)
        if connection is None:
            raise ActionError(action, dict(ok=False, code='not_connected', error='No connected test client.'))
        wait = R._html_dom.queue_budget(R._html_dom.DEADLINE.get())
        limited = expanded and wait is not None and wait <= pool.wait_timeout
        with ExitStack() as access:
            try:
                access.enter_context(pool.use(connection, action=action, timeout=wait))
            except R._connections.ConnectionError as exc:
                if limited and exc.code == 'connection_busy' and 'queue_timeout' in exc.details:
                    raise ActionError(action, R._html_dom.expired_queue()) from exc
                raise
            c = R._state.get('client')
            if c is None:
                raise ActionError(action, dict(ok=False, code='not_connected', error='No connected test client.'))
            if preparation is not None:
                preparation.enter_context(R._html_dom.readiness_phase(action, ready_arguments))
            track = getattr(c, '_track', None)
            try:
                c._track = None
                found = R._ref_live_object(c, address['key'])
                if (found and found.get('class') == 'ManagedForm' and found.get('handle')
                        and connection.state.get('_snapshot_owner') is not None):
                    self.client._runtime.snapshots.observe_form(connection.state['_snapshot_owner'],
                        getattr(c, '_snapshot_generation', None), found)
            except R.tc1c.OperationError as exc:
                result = exc.result()
                if exc.code == 'target_unavailable':
                    result.update(code='element_unavailable',
                                  error='The element is no longer available. Find it again.')
                raise ActionError(action, result) from exc
            except R._code_execution.Failure as exc:
                raise ActionError(action, exc.result) from exc
            except TimeoutError as exc:
                if action == 'wait_html_element':
                    raise
                raise ActionError(action, {'ok': False, 'code': 'operation_failed', 'error': str(exc)}) from exc
            except (OSError, RuntimeError) as exc:
                raise ActionError(action, {'ok': False, 'code': 'operation_failed',
                                          'error': str(exc)}) from exc
            finally:
                c._track = track
        if found is None or (address['handle'] is not None and R._collection_parent(address['key']) is not None
                              and found.get('handle') != address['handle']):
            raise ActionError(action, {'code': 'element_unavailable', 'error': 'The element is no longer available. Find it again.'})
        return found

    def call(self, action, **arguments):
        if self._retired:
            result=dict(ok=False,code='ref_unavailable',error='The original element was replaced or disappeared. Find it again.')
            if arguments.get('check',True):raise ActionError(action,result)
            return result
        if action in R._diagnostic_reads.ACTIONS:
            return self.client._diagnostic_call(action,arguments.pop('check',True),arguments,element=self)
        if R._reference_state.extended(action,arguments):
            return self.client._reference_call(action,arguments.pop('check',True),arguments,element=self)
        if action in ('answer_dialog','close_function_panel','get_report_settings','set_report_settings'):
            check=arguments.pop('check',True)
            try:
                if any(k in arguments for k in ('key','handle','ref','root_key','root_ref')):
                    R._ui_operations.fail('invalid_arguments','The Element selects its own target.')
                addr=self.address
                if action=='close_function_panel':addr.pop('handle',None)
                return self.client._ui_call(action,check,dict(addr,**arguments),elements=(self,))
            except ActionError as exc:
                if check:raise
                return exc.result
            except Exception as exc:
                result=R._ui_operations.result_error(exc)
                if check:raise ActionError(action,result) from exc
                return result
        if action in R._checks.ACTIONS:
            check=arguments.pop('check',True)
            try:
                if any(k in arguments for k in ('key','handle','root_key','ref','root_ref')):
                    R._checks.fail('invalid_arguments','The Element selects its own target.')
                address=self.address
                if action=='check_objects':
                    address={'root_key':address['key']}
                return self.client._check_call(action,check,dict(address,**arguments),elements=(self,))
            except (R._checks.Failure,ActionError) as exc:
                result=exc.result() if isinstance(exc,R._checks.Failure) else exc.result
                if 'matched' not in result:
                    result=R._checks.refusal(result.get('code','stale_element'),result.get('error',str(exc)))
                if check:raise ActionError(action,result) from exc
                return result
        if action in R._navigation_links.ACTIONS:
            raise TypeError(f'{action} is not an element action; call it on Client.')
        invalid = (R._action_observation.public_error(action, arguments) or
                   R._element_observation.public_error(action, arguments) or
                   R._row_arguments_error(action, arguments) or _navigation_arguments_error(action, arguments, element=True)
                   or R._list_settings.public_error(action, arguments) or
                   (R._document_exports.arguments_error(action,arguments) if action=='write_content_to_file' else None)
                   or _file_arguments_error(self.client,action,arguments))
        if invalid is not None:
            if arguments.get('check', True): raise ActionError(action, invalid)
            return invalid
        if R._row_navigation.multi(action, arguments):
            # Keep generation validation and dispatch under the same Client lock.
            # No separate _live_object probe is allowed before the strict scope.
            try:
                with self.client._access(action):
                    address = self.address
                    if any(k in arguments for k in ('key', 'handle', 'root_key', 'ref', 'root_ref')):
                        raise ActionError(action, dict(ok=False, code='invalid_arguments', error='The Element selects its own target.'))
                    if not address['handle']:
                        raise ActionError(action, dict(ok=False, code='ref_unavailable', error='Find the table again; multi-step navigation needs its original handle.'))
                    return self.client.call(action, **address, **arguments)
            except ActionError as exc:
                result = exc.result
                if 'steps_executed' not in result:
                    deadline = R._html_dom.DEADLINE.get()
                    if result.get('code') == 'connection_busy' and deadline is not None and time.monotonic() >= deadline:
                        result = R._row_navigation.expired_queue(action, arguments)
                    else:
                        result = R._row_navigation.zero(action, arguments, result, stage='queue' if result.get('code') == 'connection_busy' else 'check_target')
                if arguments.get('check', True):
                    raise ActionError(action, result) from exc
                return result
        expanded = (action in ('click_html_point', 'select_value', 'select_values', 'get_value_types','get_report_settings','set_report_settings') or action=='get_html_screenshot' and arguments.get('filename') is not None or R._list_settings.enhanced(action, arguments) or R._html_dom.expanded_history(action, arguments)
                    or R._minor_ui.new_selection(action,arguments) or R._html_dom.composed_action(action, arguments) or R._html_dom.bounded_context_read(action, arguments) or R._document_exports.composed(action, arguments))
        with R._html_dom.call_deadline(action, arguments):
            try:
                return self._call(action, arguments, expanded)
            except ActionError as exc:
                if R._element_observation.enhanced(action,arguments) and not arguments.get('check',True) and exc.code=='ref_unavailable':
                    return exc.result
                if (expanded and not arguments.get('check', True) and exc.result.get('code') in ('html_io_timeout', 'selection_timeout', 'list_settings_timeout', 'export_timeout')
                        and exc.result.get('stage') == 'queue'):
                    return exc.result
                raise

    def _call(self, action, arguments, expanded):
        with self.client._access(action, expanded=expanded):
            invalid = R._value_selection.public_error(action, arguments) or R._form_observation.public_error(action, arguments)
            if action in R._form_observation.OFFLINE or R._document_exports.historical(action, arguments):
                invalid = dict(ok=False, code='invalid_argument',
                               error='Historical actions select a snapshot, not a live Element. Call them on Client.')
            if invalid is not None:
                if arguments.get('check', True):
                    raise ActionError(action, invalid)
                return invalid
            address = self.address
            if any(k in arguments for k in ('key', 'handle', 'root_key', 'ref', 'root_ref')):
                raise TypeError('The Element selects its own target.')
            if action not in R._ACTION_GROUP:
                raise ValueError(f'Unknown Testpilot action: {action}')
            fn = R._ACTIONS[R._ACTION_GROUP[action]][action]
            validation = (dict(arguments, ref=address['key'])
                          if action in ('select_html_file', 'click_html_point', 'get_html', 'download_html_file') else arguments)
            invalid = R._html_dom.public_error(action, validation)
            if invalid is not None:
                if arguments.get('check', True):
                    raise ActionError(action, invalid)
                return invalid
            params = inspect.signature(fn).parameters
            if 'key' not in params:
                raise TypeError(f'{action} is not an element action; call it on Client.')
            if (R._element_observation.enhanced(action, arguments) or
                    R._minor_ui.strict_address(R, action, arguments, key=address['key'], obj=self.info)):
                # The strict reader owns live verification. Never replace the
                # Element's original address with another same-key instance.
                if not address.get('handle'):
                    result = dict(ok=False, code='ref_unavailable', error='Find the element again; its original handle is required.')
                    if arguments.get('check', True): raise ActionError(action, result)
                    return result
                with self._remember_loss(),R._form_observation.input_witness():
                    R._element_observation.witness_original(R,address['key'],address['handle'],self._lineage)
                    result=self.client.call(action, **address, **arguments)
                if isinstance(result,dict) and result.get('code')=='ref_unavailable':self._retired=True
                return result
            wait = action == 'wait_html_element'
            deadline = R._html_dom.DEADLINE.get()
            client = self.client._connected_object() if wait or deadline is not None else None
            budget = (R._html_dom.operation_budget(client, deadline) if deadline is not None else
                      R._html_dom.wait_budget(client, arguments.get('timeout', 5.0)) if client is not None else nullcontext())
            try:
                with budget, ExitStack() as preparation:
                    if action == 'get_html_screenshot' and not R.SCREENSHOTS:
                        return self.client.call(action, **address, **arguments)
                    if action == 'click_html_point' and address['handle'] is not None:
                        return self.client.call(action, **address, **arguments)
                    if action in ('get_html_screenshot', 'select_html_file', 'click_html_point') and address['handle'] is None:
                        feature = 'html_screenshot' if action == 'click_html_point' else R._html_dom.ACTION_FEATURE[action]
                        R._html_capture.preflight(client, deadline, feature)
                    # HTML wait verifies a known handle in its handler under this deadline.
                    if address['handle'] is not None and (expanded or wait or action in ('focus_html_element', 'get_html_screenshot', 'select_html_file')
                                                           or arguments.get('expect') is not None):
                        return self.client.call(action, **address, **arguments)
                    ready = (dict(preparation=preparation, ready_arguments=arguments)
                             if arguments.get('ready_timeout') else {})
                    found = self._live_object(action, address, expanded=expanded, **ready)
                    kw = {'key': address['key']}
                    if 'handle' in params:
                        kw['handle'] = found.get('handle') or address['handle']
                        if kw['handle'] is None:
                            raise ActionError(action, {'code': 'element_unavailable', 'error': 'The element has no action handle.'})
                        if wait:
                            self.info['handle'] = kw['handle']
                    lineage = self._lineage if kw.get('handle') == address.get('handle') else ()
                    with R._form_observation.input_witness(), R._action_observation.element(found, lineage):
                        R._form_observation.witness_address(address['key'], found.get('handle'))
                        return self.client.call(action, **kw, **arguments)
            except R._screenshots.CaptureError as exc:
                result = dict(ok=False, code=exc.code, error=str(exc))
                if arguments.get('check', True):
                    raise ActionError(action, result) from exc
                return result
            except R._code_execution.Failure as exc:
                if arguments.get('check', True):
                    raise ActionError(action, exc.result) from exc
                return exc.result

    def __getattr__(self, name):
        if name in R._ACTION_GROUP:
            return partial(self.call, name)
        raise AttributeError(name)

    def find_objects(self, **criteria):
        invalid=R._element_observation.public_error('find_objects',criteria)
        if invalid is not None:raise ActionError('find_objects',invalid)
        with self.client._access('find_objects'):
            address = self.address
            if criteria.get('visible_only') is True:
                if not address.get('handle'):
                    raise ActionError('find_objects', dict(ok=False, code='ref_unavailable', error='Find the search root again.'))
                with R._form_observation.input_witness():
                    with self._remember_loss():
                        R._element_observation.witness_original(R,address['key'],address['handle'],self._lineage)
                        return self.client.find_objects(root_key=address['key'], **criteria)
            self._live_object('find_objects', address)
            return self.client.find_objects(root_key=address['key'], **criteria)

    def find_object(self, **criteria):
        invalid=R._element_observation.public_error('find_objects',criteria)
        if invalid is not None:raise ActionError('find_object',invalid)
        with self.client._access('find_object'):
            address = self.address
            if criteria.get('visible_only') is True:
                if not address.get('handle'):
                    raise ActionError('find_object', dict(ok=False, code='ref_unavailable', error='Find the search root again.'))
                with R._form_observation.input_witness():
                    with self._remember_loss():
                        R._element_observation.witness_original(R,address['key'],address['handle'],self._lineage)
                        return self.client.find_object(root_key=address['key'], **criteria)
            self._live_object('find_object', address)
            return self.client.find_object(root_key=address['key'], **criteria)

    def get_text(self):
        return self._value('get_text', 'text')

    def get_data_presentation(self):
        return self._value('get_data_presentation', 'presentation')

    def _value(self, action, name):
        result = self.call(action)
        if result.get(name) is None:
            raise ActionError(action, {**result, 'ok': False, 'code': 'value_unavailable',
                                      'error': 'The value could not be read; this does not mean it is empty.'})
        return result[name]

    def __repr__(self):
        return f"Element({self.info.get('name') or self.info.get('title') or self.info['key']!r})"
