"""Compile, check and execute Vanessa scenarios through Testpilot."""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
import math
import time

from ..errors import Failure
from ..shared.bsl.language import Structure, value_out
from . import manager_steps, project_steps, syntax, values
from .bindings import CONDITION_HANDLERS, HANDLERS
from .catalog import stock
from .connections import Sessions
from .project import Project, setting


_FATAL = {
    'scenario_timeout', 'scenario_limit', 'connection_closed', 'connection_changed',
    'not_connected', 'dependency_unavailable', 'unsupported_step', 'unsupported_dependency',
    'unknown_step', 'connection_busy', 'connection_required', 'connection_conflict', 'connection_identity_unverified',
    'transport_error',
    'connection_desynchronized', 'connection_desynchronised', 'ui_action_unsettled', 'invalid_feature',
    'execution_disabled', 'execution_not_configured', 'forbidden_code', 'invalid_code', 'invalid_execution_mode',
    'execution_timeout', 'execution_pending', 'previous_execution_completed', 'execution_not_recordable',
    'helper_protocol_error', 'helper_not_ready', 'helper_startup_blocked', 'invalid_parameters',
}
_TRANSPORT_ERRORS = {'connection_closed', 'connection_changed', 'not_connected', 'connection_required',
                     'connection_conflict', 'transport_error', 'connection_desynchronized', 'connection_desynchronised'}
_MULTILINE_ARGUMENTS = {
    'managed_steps.html_equal': 2, 'managed_steps.named_html_equal': 2,
    'managed_steps.html_match': 2, 'managed_steps.named_html_match': 2,
    'manager_steps.message': 1, 'manager_steps.string_and_table': 1,
}
_OPTIONAL_ARGUMENTS = {'extension_steps.open_text': 2, 'manager_steps.stop_case': 1}


def _must_stop(result):
    if result.get('code') in _FATAL or result.get('may_be_running') is True or result.get('reconnect_required') is True:
        return True
    native = result.get('action_result')
    return isinstance(native, dict) and _must_stop(native)


def deadline_after(timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
        raise Failure('invalid_timeout', 'timeout must be greater than 0 and at most 86400 seconds.')
    return time.monotonic() + timeout


def _arguments_error(step, code, message, **details):
    return Failure(code, message, **step.at(), **details)


def _skip_entry(entry):
    return {
        'ОбычныеФормы': 'Ordinary forms and ordinary-application clients',
        'Mobile': 'Mobile client and device integration',
        'SikuliX': 'SikuliX image and screen recognition',
        'UIAutomation': 'Native desktop and mouse automation',
        'VanessaExtBrowser': 'External browser automation',
        'Браузер': 'External browser automation',
        'ИнтернетПочта': 'SMTP and IMAP integration',
        'ПакетныйРежим': 'Infobase administration',
        'VB': 'Vanessa editor or internal test infrastructure',
        'MCP': 'Vanessa MCP internals',
        'ТаблоПеременных': 'Vanessa rollback extension',
    }.get(entry.library, 'No compatible Testpilot implementation for this registered step')


def handler(entry):
    return HANDLERS[entry.handler] if entry.handler is not None else None


class Program:
    def __init__(self, project):
        self.project = project
        self.catalog = stock()

    def resolve(self, feature, step):
        condition = step.kind in ('if', 'elseif')
        entry, args = self.catalog.match(step.text, condition=condition, parsed=True)
        if entry is None:
            alternate, supplied = self.catalog.match(step.text + ' ""', condition=condition, parsed=True)
            if alternate is not None:
                arity = _OPTIONAL_ARGUMENTS.get(alternate.handler)
                if step.doc is not None:
                    arity = _MULTILINE_ARGUMENTS.get(alternate.handler, arity)
                if len(supplied) == arity:
                    entry, args = alternate, supplied[:-1]
        if entry is not None:
            action = handler(entry)
            if action is not None and (condition or action not in CONDITION_HANDLERS):
                from .data_steps import check_arguments
                docs = len(step.docs)
                if action is manager_steps.three_messages and docs != 3:
                    raise _arguments_error(step, 'invalid_step_arguments',
                                           'This step requires exactly three multiline blocks.', **entry.reference())
                if docs > 1 and action is not manager_steps.three_messages:
                    raise _arguments_error(step, 'unsupported_step',
                                           'This step does not accept several multiline blocks.', **entry.reference())
                if action is manager_steps.typed_tables and len(step.table_breaks) != 2:
                    raise _arguments_error(step, 'invalid_step_arguments',
                                           'This step requires exactly three Gherkin tables.', **entry.reference())
                if step.table_breaks and action is not manager_steps.typed_tables:
                    raise _arguments_error(step, 'invalid_step_arguments',
                                           'This step accepts a single Gherkin table.', **entry.reference())
                if action is project_steps.compare_file_lines and len(args) != 2:
                    raise _arguments_error(step, 'invalid_step_arguments',
                                           'Supply the path to each of the two files.', **entry.reference())
                if entry.handler in ('list_steps.replace_filters', 'list_steps.replace_optional_filters',
                                     'list_steps.edit_filters', 'list_steps.edit_optional_filters') and not step.table:
                    raise _arguments_error(step, 'invalid_step_arguments',
                                           'Supply a table of filter conditions.', **entry.reference())
                check_arguments(step, action, entry)
                return 'native', (action, entry, args)
        nested = self.project.nested(feature, step.text)
        if nested is not None:
            return 'nested', nested
        if entry is not None:
            reason = ('This registered step requires an If or ElseIf condition.'
                      if action in CONDITION_HANDLERS else _skip_entry(entry))
            raise _arguments_error(step, 'unsupported_step', reason, **entry.reference())
        raise _arguments_error(step, 'unknown_step', 'The phrase is absent from the Vanessa registry and project libraries.')

    def _inspect(self, feature, steps, call_stack, conditional):
        previous = None
        for step in steps:
            self.project.deadline()
            issue = None
            branch = step.kind in ('if', 'elseif', 'else', 'loop', 'except')
            span = conditional or branch
            if step.kind in ('action', 'if', 'elseif', 'loop'):
                try:
                    kind, target = self.resolve(feature, step)
                    if kind == 'nested':
                        yield from self.inspect_nested(step, target, call_stack, span)
                    else:
                        from .ui_steps import check_arguments
                        check_arguments(self.project, step, *target)
                except Failure as exc:
                    if not _expression_condition(step, exc):
                        issue = exc.result
            elif step.kind == 'group' and not step.children:
                issue = _arguments_error(step, 'invalid_feature', 'An unnamed step group has no children.').result
            if (step.kind in ('else', 'elseif') and previous not in ('if', 'elseif')
                    or step.kind == 'except' and previous != 'try'):
                issue = _arguments_error(step, 'invalid_feature', 'A control branch has no matching predecessor.').result
            if issue is not None:
                yield dict(issue, phrase=step.text, conditional=span, call_stack=[n.at() for n in call_stack])
            yield from self._inspect(feature, step.children, call_stack, span)
            previous = step.kind

    def _hooks(self, feature, conditional=False):
        for hook in self.project.hooks(feature):
            yield dict(ok=False, code='unsupported_dependency',
                       error='The feature has a project .epf step library or lifecycle hook.',
                       path=str(feature.path), line=1, dependency=str(hook), conditional=conditional)

    def inspect(self, case):
        yield from self._hooks(case.feature)
        yield from self._inspect_variables(case.feature)
        yield from self._inspect(case.feature, case.steps, (), False)

    def _inspect_variables(self, feature, call_stack=(), conditional=False):
        try:
            values.Scope({}, self.project).use(feature)
        except Failure as exc:
            issue = dict(exc.result)
            issue.setdefault('path', str(feature.path))
            issue.setdefault('line', 1)
            yield dict(issue, conditional=conditional, call_stack=[n.at() for n in call_stack])

    def inspect_nested(self, call, target, call_stack, conditional):
        feature, scenario, params = target
        if any((n.path, n.line) == (call.path, call.line) for n in call_stack):
            yield dict(ok=False, code='cyclic_dependency', error='Cyclic scenario call.',
                       **call.at(), call_stack=[n.at() for n in call_stack], conditional=conditional)
            return
        yield from self._hooks(feature, conditional)
        yield from self._inspect_variables(feature, (*call_stack, call), conditional)
        steps = syntax.nested_steps(scenario, call, params)
        yield from self._inspect(feature, steps, (*call_stack, call), conditional)


def _expression_condition(step, exc):
    return (step.kind in ('if', 'elseif') and exc.result.get('code') == 'unknown_step'
            and bool(step.text) and step.text[0] in ('"', "'"))


def _secrets(value):
    if isinstance(value, dict):
        for key, child in value.items():
            lower = str(key).casefold()
            if isinstance(child, str) and child and any(k in lower for k in ('password', 'пароль', 'token', 'secret', 'секрет')):
                yield child
            else:
                yield from _secrets(child)
    elif isinstance(value, list):
        for item in value:
            yield from _secrets(item)


class Mask:
    def __init__(self, runtime, project, parameters):
        self.runtime = runtime
        self.items = set(_secrets(project.settings)) | set(_secrets(parameters))

    def __call__(self, value):
        if isinstance(value, dict):
            return {k: v if k in ('code', 'status', 'sha256', 'framework', 'catalog_version') else self(v)
                    for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [self(v) for v in value]
        if isinstance(value, str):
            for secret in sorted(self.items, key=len, reverse=True):
                value = value.replace(secret, '***')
            return self.runtime._profiles.redact(value)
        return value

    def step(self, step):
        # A step argument can contain a password even though it has no field name.
        lowered = step.text.casefold()
        if any(word in lowered for word in ('парол', 'password', 'секрет', 'token', 'команду системы',
                                            'пользователь smtp', 'пользователь imap',
                                            'выгружаю базу', 'загружаю базу', 'создаю пустую базу')):
            return '[Sensitive step arguments omitted]'
        return self(step.text)


class LoopControl(Exception):
    def __init__(self, operation):
        self.operation = operation


class StopCase(Exception):
    def __init__(self, target, status):
        self.target, self.status = target, status


class Runner:
    def __init__(self, program, sessions, parameters, mask):
        self.program = program
        self.sessions = sessions
        self.R = sessions.R
        self.mask = mask
        initial = setting(program.project.settings, 'GlobalVars', default={})
        if not isinstance(initial, dict):
            raise Failure('invalid_settings', 'GlobalVars must be an object.')
        self.scope = values.Scope(dict(initial, **parameters), program.project, message=self._message)
        self.feature = None
        self.case = None
        self.step = None
        self.steps = []
        self.calls = []
        self.metadata = {}
        self.last_error = None
        self.unregistered_error = None
        self.registered_errors = []
        self.allure_files = {}
        self.resources = ExitStack()
        self.diagnostics = []
        self.total = 0
        self.previous_case = None
        self.stop_target = None
        self.step_interval = 0
        self.layout_bounds = None
        self.fixed_forms = {}
        self.fixed_tables = {}
        self.group_rules = {}
        self.mail_profile = {}
        self.mail_state = {}
        self.initiator_undo = {}
        self.initiator_values = set()

    def _message(self, text):
        self.diagnostics.append(dict(level='info', text=text, **self.step.at()))

    def left(self):
        return self.sessions.left()

    def poll(self, seconds, observe, *, interval=.15, initial_delay=0, strict_deadline=False):
        duration = float(seconds)
        end = min(self.sessions.deadline, time.monotonic() + duration)
        result = None
        if initial_delay:
            self.left()
            time.sleep(min(initial_delay, max(0, end - time.monotonic())))
        while True:
            self.left()
            if strict_deadline and duration > 0 and time.monotonic() > end:
                return result
            # Vanessa's delayed handlers check time in whole seconds. A missed tick
            # cannot establish the expected state after the waiting period.
            if initial_delay and time.monotonic() >= end + interval:
                return result
            observed = observe()
            remaining = end - time.monotonic()
            if strict_deadline and duration > 0 and remaining < 0:
                return result
            if initial_delay and remaining <= -interval:
                return result
            result = observed
            if result or remaining <= 0:
                return result
            time.sleep(min(interval, remaining))

    def call(self, action, /, *, source=False, allow_failure=False, **arguments):
        self.left()
        arguments = value_out(arguments)
        result = self.sessions.call(action, arguments, source=source)
        if isinstance(result, dict) and result.get('ok') is False and (not allow_failure or _must_stop(result)):
            raise Failure(result.get('code', 'action_failed'), result.get('error') or f'{action} failed.',
                          action=action, action_result=result)
        return result

    def value(self, argument):
        return self.scope.argument(argument)

    def text(self, argument):
        return values.text(self.value(argument))

    def require_args(self, args, lo, hi=None):
        hi = lo if hi is None else hi
        if not lo <= len(args) <= hi:
            raise Failure('invalid_step_arguments', f'The step needs {lo}–{hi} arguments.')
        return args

    def check(self, matched, message, **details):
        if not matched:
            raise Failure('assertion_failed', message, **details)
        return True

    def set(self, name, value, *, global_scope=False):
        scope = self.scope.global_values if global_scope else self.scope.local
        scope[syntax.unquote(name)] = value
        return None

    def set_fixture(self, name, value):
        self.scope.fixtures[name] = value
        self.set(name, value)

    def table(self, step=None, *, literal_linebreaks=False):
        step = step or self.step
        if literal_linebreaks:
            # Vanessa keeps a table's \n escape literal before variables are substituted.
            return [[self.value(cell.replace('\n', '\\n')) for cell in row] for row in step.table]
        return [[self.value(cell) for cell in row] for row in step.table]

    def register_caught_error(self, description):
        cause = self.unregistered_error
        if cause is None:
            raise Failure('invalid_step_arguments', 'There is no caught error available to register.')
        self.unregistered_error = None
        message = description + '\n' + cause['error']
        registered = dict(ok=False, code='registered_exception', error=self.mask(message), **self.step.at())
        self.registered_errors.append(registered)
        return registered

    def run_case(self, case):
        self.case = case
        self.steps, self.calls, self.metadata, self.diagnostics = [], [], {}, []
        self.last_error = None
        self.unregistered_error = None
        self.registered_errors = []
        self.stop_target = None
        self.scope.local = Structure()
        self.mail_state = {}
        self.initiator_values = set()
        self.feature = case.feature
        feature = case.feature
        started = time.monotonic()
        result = dict(ok=True)
        scope = self.sessions.source or self.sessions.current
        journal = scope.entry.state.get('_call_journal') if scope is not None and self.R.LOGGING else None
        journal_call = token = None
        try:
            if journal is not None and journal.active:
                try:
                    journal_call = journal.begin('compatible_scenario', 'test',
                                                 self.mask(dict(path=str(feature.path), scenario=case.scenario.title)), {})
                    token = self.R._call_logging.CURRENT.set(journal_call)
                except Exception:
                    journal.pause('log_write_failed')
            self.scope.use(feature, case.tags)
            self.block(case.steps)
        except StopCase as exc:
            self.stop_target = exc.target
            result['status'] = exc.status
            if exc.status in ('failed', 'broken'):
                result.update(ok=False, code='scenario_stopped', error=f'Scenario stopped with status {exc.status}.')
        except LoopControl as exc:
            result = dict(ok=False, code='invalid_feature', error=f'{exc.operation} used outside a Vanessa loop.')
        except Failure as exc:
            result = dict(exc.result)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, ArithmeticError, IndexError, KeyError) as exc:
            result = dict(ok=False, code='scenario_failed', error=str(exc))
        finally:
            if self.registered_errors:
                if result['ok']:
                    result.update(self.registered_errors[0], status='failed')
                result['registered_errors'] = self.registered_errors
            result.setdefault('path', str(feature.path))
            result.setdefault('status', 'passed' if result['ok'] else 'failed')
            result.update(scenario=case.scenario.title, scenario_line=case.scenario.line,
                          elapsed=round(time.monotonic() - started, 3), steps=self.steps,
                          diagnostics=self.diagnostics)
            if case.example_line is not None:
                result.setdefault('example_line', case.example_line)
            if self.metadata:
                result['report_metadata'] = self.metadata
            if journal_call is not None:
                try:
                    journal_call['result'] = self.mask(result)
                    journal.finish(journal_call)
                except Exception:
                    journal.pause('log_write_failed')
            if token is not None:
                self.R._call_logging.CURRENT.reset(token)
        self.previous_case = result
        return result

    def _evaluation(self, step):
        kind, target = self.program.resolve(self.feature, step)
        if kind == 'nested':
            return self._nested(step, *target)
        action, entry, args = target
        return action(self, entry, args, step)

    def _nested(self, call, feature, scenario, params):
        if len(self.calls) >= 64 or any((n.path, n.line) == (call.path, call.line) for n in self.calls):
            raise Failure('cyclic_dependency', 'Cyclic or too deeply nested Vanessa scenario call.')
        dependency = next(self.program._hooks(feature), None)
        if dependency is not None:
            raise Failure(dependency['code'], dependency['error'], path=feature.path,
                          dependency=dependency['dependency'])
        prior = (self.feature, self.scope.feature, self.scope.feature_values, dict(self.scope.local))
        self.calls.append(call)
        self.feature = feature
        try:
            args = {name: self.value(value) if isinstance(value, str) else value for name, value in params.items()}
            for name, value in args.items():
                self.set(name, value)
            self.scope.use(feature, self.case.tags)
            steps = syntax.nested_steps(scenario, call, {name: values.text(value) for name, value in args.items()})
            self.block(steps)
        finally:
            self.calls.pop()
            self.feature, self.scope.feature, self.scope.feature_values, old = prior
            for name in (*params, 'КаталогФичи', 'ТегиСценария', 'workspaceRoot'):
                if name in old:
                    self.scope.local[name] = old[name]
                else:
                    self.scope.local.pop(name, None)

    def perform(self, step, *, condition=False):
        if self.step_interval and self.steps:
            time.sleep(min(self.step_interval, self.left()))
        self.left()
        self.total += 1
        previous, self.step = self.step, step
        began = time.monotonic()
        report = dict(ok=True, **step.at(), phrase=self.mask.step(step))
        if step.path == self.case.feature.path and step.line < self.case.scenario.line:
            report['background'] = True
        try:
            if condition:
                try:
                    matched = self._evaluation(step)
                except Failure as exc:
                    if _expression_condition(step, exc):
                        matched = self.scope.evaluate(syntax.unquote(step.text))
                    elif exc.result.get('code') == 'assertion_failed':
                        matched = False
                    else:
                        raise
                self.left()
                report['matched'] = bool(matched)
                return bool(matched)
            outcome = self._evaluation(step)
            try:
                self.left()
            except Failure as exc:
                exc.result['step_returned'] = True
                raise
            if self.registered_errors and outcome is self.registered_errors[-1]:
                report.update(outcome)
            return outcome
        except (OSError, ValueError, TypeError, AttributeError, ArithmeticError, KeyError, IndexError, Failure) as exc:
            if not isinstance(exc, Failure):
                exc = Failure('scenario_failed', str(exc))
            for name, value in step.at().items():
                exc.result.setdefault(name, value)
            exc.result.setdefault('phrase', report['phrase'])
            if self.calls:
                exc.result.setdefault('call_stack', [s.at() for s in self.calls])
            report.update(self.mask(exc.result))
            if exc.result['path'] != str(step.path) or exc.result['line'] != step.line:
                report.pop('allure_attachment', None)
            raise exc
        finally:
            report['elapsed'] = round(time.monotonic() - began, 3)
            self.steps.append(report)
            self.step = previous

    def block(self, steps):
        index = 0
        while index < len(steps):
            self.left()
            step = steps[index]
            index += 1
            if step.kind == 'if':
                matched = self.perform(step, condition=True)
                if matched:
                    self.block(step.children)
                while index < len(steps) and steps[index].kind in ('elseif', 'else'):
                    branch = steps[index]
                    index += 1
                    if not matched and (branch.kind == 'else' or self.perform(branch, condition=True)):
                        self.block(branch.children)
                        matched = True
            elif step.kind == 'try':
                catch = steps[index] if index < len(steps) and steps[index].kind == 'except' else None
                if catch is not None:
                    index += 1
                start = len(self.steps)
                try:
                    self.block(step.children)
                except Failure as exc:
                    if catch is None or _must_stop(exc.result):
                        raise
                    for report in self.steps[start:]:
                        if report['ok'] is False and report.get('code') != 'registered_exception':
                            report['handled'] = True
                    self.unregistered_error = exc.result
                    prior, self.last_error = self.last_error, exc.result
                    try:
                        self.block(catch.children)
                    finally:
                        self.last_error = prior
            elif step.kind in ('else', 'elseif', 'except'):
                raise _arguments_error(step, 'invalid_feature', 'A control branch has no matching predecessor.')
            elif step.kind == 'group':
                if not step.children:
                    raise _arguments_error(step, 'invalid_feature', 'An unnamed step group has no children.')
                self.block(step.children)
            else:
                self.perform(step)
                if step.kind != 'loop':
                    self.block(step.children)


def run(R, *, path, framework='vanessa', parameters=None, roots=None, timeout=1800, check_only=False,
        application_name='', stop_on_failure=False, settings_path=None, connection_id=None, deadline=None,
        applications=None, metadata_path=None, environments_path=None):
    started = time.monotonic()
    result = None
    runner = None
    try:
        end = deadline_after(timeout)
        end = min(end, deadline) if deadline is not None else end

        def left():
            if time.monotonic() >= end:
                raise Failure('scenario_timeout', 'The Vanessa scenario deadline expired.')

        if applications is not None or metadata_path is not None or environments_path is not None:
            raise Failure('invalid_arguments', 'Vanessa uses settings_path and roots to load its project.')
        if type(check_only) is not bool or type(stop_on_failure) is not bool or not isinstance(application_name, str):
            raise Failure('invalid_arguments', 'Invalid check_only, stop_on_failure or application_name.')
        if parameters is not None and not isinstance(parameters, dict):
            raise Failure('invalid_arguments', 'Vanessa parameters must be named values in an object.')
        project = Project(path, roots, settings_path, deadline=left)
        mask = Mask(R, project, parameters or {})
        cases = tuple(project.cases())
        if not cases:
            result = Failure('no_scenarios', 'No scenarios matched the input and project filters.').result
            if not check_only:
                result['vanessa_status'] = 3
                from .reports import publish
                if artifacts := publish(project, [], mask, status=3, runtime=R):
                    result['scenario_artifacts'] = artifacts
            return dict(mask(result), framework=framework, elapsed=round(time.monotonic() - started, 3))
        project.index()
        program = Program(project)
        issues = [dict(issue, scenario=case.scenario.title) for case in cases for issue in program.inspect(case)]
        for issue in issues:
            if issue.get('phrase'):
                fake = syntax.Step(Path(issue['path']), issue['line'], 0, issue['phrase'])
                issue['phrase'] = mask.step(fake)
        sources = [dict(path=str(feature.path), sha256=feature.digest) for feature in project.features.values()]
        warnings = [dict(code='duplicate_export', path=str(p), line=l, scenario=mask(s)) for p, l, s in project.shadowed]
        warnings.extend(dict(problem, code='invalid_library_feature') for problem in project.library_errors)
        common = dict(sources=sources, scenarios=len(cases), catalog_version=program.catalog.version)
        if warnings:
            common['warnings'] = warnings
        if check_only:
            errors = [issue for issue in issues if issue['code'] != 'unresolved_step_arguments']
            incomplete = any(i['code'] in ('unknown_step', 'unresolved_step_arguments') for i in issues)
            result = dict(ok=not errors, checked=True, complete=not incomplete and not project.library_errors,
                          issues=issues, **common)
            if errors:
                first = errors[0]
                result.update(code=first['code'], error=first['error'], path=first['path'], line=first['line'])
        else:
            mandatory = next((i for i in issues if i['code'] == 'invalid_feature'
                              or i['code'] == 'unsupported_dependency' and not i['conditional']), None)
            if mandatory:
                result = dict(mandatory, executed=0, **common)
            else:
                results = []
                with Sessions(R, end, project, connection_id, application_name) as sessions:
                    runner = Runner(program, sessions, parameters or {}, mask)
                    stopped_features = set()
                    for case in cases:
                        if case.feature.path in stopped_features:
                            continue
                        outcome = runner.run_case(case)
                        results.append(outcome)
                        if runner.stop_target == 'feature':
                            stopped_features.add(case.feature.path)
                        if runner.stop_target == 'run':
                            break
                        if not outcome['ok'] and (stop_on_failure or _must_stop(outcome)):
                            break
                failed = next((case for case in results if not case['ok']), None)
                if len(cases) == 1:
                    result = dict(results[0], **common)
                else:
                    result = dict(ok=failed is None, suite=True, tests=results,
                                  passed=sum(test['status'] == 'passed' for test in results),
                                  failed=sum(not test['ok'] for test in results),
                                  skipped=len(cases) - len(results)
                                  + sum(test['status'] in ('skipped', 'pending') for test in results), **common)
                    if failed is not None:
                        result.update({k: failed[k] for k in ('code', 'error', 'path', 'line', 'example_line') if k in failed})
                from .reports import publish
                status = _status(results)
                result['vanessa_status'] = status
                artifacts = publish(project, mask(results), mask, status=status, runtime=R, attachments=runner.allure_files)
                if artifacts:
                    result['scenario_artifacts'] = artifacts
        result = mask(result)
    except Failure as exc:
        result = exc.result
    except (ValueError, TypeError, OSError, KeyError, RecursionError) as exc:
        result = dict(ok=False, code='invalid_scenario', error=str(exc))
    finally:
        if runner is not None:
            runner.resources.close()
    return dict(result, framework=framework, elapsed=round(time.monotonic() - started, 3))


def _status(results):
    failed = [case for case in results if not case['ok']]
    for case in failed:
        if case.get('code') in _TRANSPORT_ERRORS or any(s.get('background') and s.get('ok') is False
                                                       and not s.get('handled') for s in case.get('steps', ())):
            return 2
    return int(bool(failed))
