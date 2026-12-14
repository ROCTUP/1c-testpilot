"""Pytest fixtures for direct 1C testing. Loaded by the testpilot pytest entry point."""
import hashlib
import json
import os
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
import uuid

import pytest
import _log_reports


_ATTEMPT = pytest.StashKey()
_OWNERS = pytest.StashKey()
_ITEM = ContextVar('testpilot_pytest_item', default=None)
_STEPS = ContextVar('testpilot_pytest_steps', default=())
_LOGGER = logging.getLogger(__name__)


def pytest_addoption(parser):
    group = parser.getgroup('testpilot', '1C Testpilot')
    group.addoption('--tc-profile', help='YAML profile from TC1C_PROFILES_FILE for the testpilot fixture.')
    group.addoption('--tc-artifacts', default='test-results', help='Directory for per-test Testpilot artifacts.')
    group.addoption('--tc-reports', help='Comma-separated html, allure, pdf, or none (JSONL only); default TC1C_LOG_REPORTS or html.')
    group.addoption('--tc-screenshots', choices=('off', 'actions', 'all', 'on-failure'), default='off',
                    help='Screenshots after actions, all calls, or only on pytest failures. Default off.')
    group.addoption('--tc-client-scope', choices=('test', 'session'), default='test',
                    help='Client lifetime: test (default) or session. Session reuses application state; '
                         'journals and artifacts remain separate for each test.')
    group.addoption('--tc-performance', action='store_true', default=False,
                    help='Measure the change in 1C session performance counters during each test.')


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    config.addinivalue_line('markers', 'testpilot_users(role=profile, ...): 1C profiles for the testpilot_users fixture.')
    config.stash[_OWNERS] = {}
    try:
        config._testpilot_reports = _log_reports.formats(config.getoption('--tc-reports')
                                                        or os.environ.get('TC1C_LOG_REPORTS', 'html'))
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from None
    if 'pdf' in config._testpilot_reports:
        import _pdf_report
        error=_pdf_report.preflight()
        if error is not None:
            raise pytest.UsageError(error['error'])
    if 'allure' in config._testpilot_reports:
        if not hasattr(config.option, 'allure_report_dir'):
            raise pytest.UsageError('Allure reports require allure-pytest. Install 1c-testpilot[allure] '
                                    'and enable its pytest plugin (allure_pytest.plugin).')
        if not config.option.allure_report_dir:
            config.option.allure_report_dir = str(Path(config.getoption('--tc-artifacts')) / 'allure-results')


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    run = item.stash.get(_ATTEMPT, None)
    if run is not None:
        run.report(report, call.excinfo.value if call.excinfo is not None else None)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    current = _ITEM.set(item)
    try:
        yield
    finally:
        try:
            run = item.stash.get(_ATTEMPT, None)
            if run is not None:
                try:
                    run.release()
                    run.publish()
                finally:
                    del item.stash[_ATTEMPT]
        finally:
            _ITEM.reset(current)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    item = _ITEM.get()
    run = item.stash.get(_ATTEMPT, None) if item is not None else None
    if run is not None and run.terminal_report is report:
        run.publish()


def pytest_sessionfinish(session, exitstatus):
    owners = session.config.stash[_OWNERS]
    errors = _close_owners(owners, reversed(tuple(owners)))
    if errors:
        _LOGGER.error('Testpilot could not release clients at session end: %s', _cleanup_message(errors))
        if exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture
def testpilot_artifacts(request):
    """Unique artifact directory for this test, including parameterized/parallel runs."""
    name = re.sub(r'[^\w.-]+', '_', request.node.name)[:70]
    digest = hashlib.sha256(request.node.nodeid.encode('utf8')).hexdigest()[:10]
    directory = Path(request.config.getoption('--tc-artifacts')).resolve() / f'{name}-{digest}-{uuid.uuid4().hex[:8]}'
    directory.mkdir(parents=True)
    request.node.user_properties.append(('testpilot_artifacts', str(directory)))
    return directory


class _ClientSession:
    """Own the client until close succeeds, including partially failed starts."""

    def __init__(self, profile, role=None):
        self.profile, self.role = profile, role
        self.client = None
        self.started = False
        self.recovery = None

    def prepare(self, logs):
        from testpilot import Client
        self.recovery = None
        if self.client is not None:
            reason = self._reuse_failure() if self.started else 'previous_setup_or_cleanup_failed'
            if reason:
                self.recovery = reason
                _LOGGER.warning('Preparing a new Testpilot client: %s', reason)
                self.close()  # Do not replace an owner whose cleanup failed.
        if self.client is None:
            self.client = Client(profile=self.profile)
            self.client._runtime.logs = logs
            self.client.start()
            self.started = True
        else:
            self.client._runtime.logs = logs
        return self.client

    def _reuse_failure(self):
        from testpilot import ActionError
        import _connections
        client = self.client
        with client._access('pytest_prepare'):
            if client._closed:
                return 'client_closed'
            pool = client._runtime.pool
            with pool.lock:
                entry = next(iter(pool.entries.values()), None)
            if entry is None:
                return 'disconnected'
            with pool.use(entry, action='pytest_prepare'):
                proc = entry.state.get('_desktop_opens') or entry.state.get('launched_process')
                if proc is not None and proc.poll() is not None:
                    return 'process_exited'
                wire = entry.state.get('client')
                if not _connections.client_connected(wire):
                    return 'connection_closed'
                if getattr(wire, '_pending_uncertain', False):
                    raise ActionError('pytest_prepare', dict(ok=False, code='connection_not_ready',
                        error='The previous native reply could not be identified. The client was not restarted; reconnect explicitly.'))
                if getattr(wire, '_pending', 0):
                    # Read only outstanding replies; never send a probe or repeat an action.
                    previous = wire._io_deadline
                    deadline = time.monotonic() + wire.RESYNC_TIMEOUT
                    wire._io_deadline = min(previous, deadline) if previous is not None else deadline
                    try:
                        wire._resync()
                    except (OSError, RuntimeError) as exc:
                        raise ActionError('pytest_prepare', dict(ok=False, code='connection_not_ready',
                            error='The previous reply could not be recovered. The client was not restarted; '
                                  'the previous action may still be running.', details=str(exc))) from exc
                    finally:
                        wire._io_deadline = previous
        return None

    def close(self):
        if self.client is not None:
            self.started = False
            self.client.close()
            self.client = None


def _error_fields(error, message=None):
    import _profiles
    from _launch_config import safe_urls

    fields = {'type': type(error).__name__} if error is not None else {}
    text = fields.get('type', 'pytest reported a failure.')
    for candidate in (error, message):
        if candidate is not None:
            try:
                description = _profiles.redact(safe_urls(str(candidate)))
            except Exception:
                continue
            if description:
                text = description
                break
    fields['message'] = _safe_text(text)[:2048]
    if error is not None:
        for key in ('action', 'code'):
            try:
                value = getattr(error, key, None)
            except Exception:
                continue
            if isinstance(value, str):
                fields[key] = _safe_text(value)
    return fields


def _safe_text(text):
    return text.encode('utf-8', errors='backslashreplace').decode('utf-8')


def _close_owners(registry, owners):
    errors = []
    for owner in owners:
        try:
            owner.close()
        except Exception as exc:
            errors.append(dict(_error_fields(exc), user=owner.role, operation='close_client'))
        else:
            registry.pop(owner, None)
    return errors


def _cleanup_message(errors):
    return '\n'.join(f'{row["user"]}: {row["message"]}' if row['user'] else row['message'] for row in errors)


@pytest.fixture(scope='session')
def _testpilot_session(request):
    owners = {}
    try:
        yield owners
    finally:
        item = _ITEM.get()
        run = item.stash.get(_ATTEMPT, None) if item is not None else None
        if run is not None:
            run.close_at_end = owners
        else:
            errors = _close_owners(request.config.stash[_OWNERS], reversed(tuple(owners.values())))
            if errors:
                pytest.fail('Testpilot cleanup failed: ' + _cleanup_message(errors), pytrace=False)


def _stop_test_logging(client, store):
    with client._access('pytest_stop_logging'):
        with client._runtime.pool.lock:
            states = [entry.state for entry in client._runtime.pool.entries.values()]
        for state in [client._runtime.legacy, *states]:
            journal = state.get('_call_journal')
            if journal is not None and journal.store is store:
                journal.stop(wait_pdf=False)


def _set_test_artifacts(runtime, client, directory):
    with client._access('pytest_prepare_artifacts'):
        context = client._runtime
        if getattr(context, 'artifacts', None) is not None:
            pool = context.pool
            with pool.lock:
                entries = tuple(pool.entries.values())
            for entry in entries:
                with pool.use(entry, action='pytest_prepare_artifacts'):
                    transport = entry.state.get('client')
                    if transport is not None and vars(transport).get('_html_downloads'):
                        runtime._html_documents.reset_test_downloads(runtime, transport, min(30, pool.wait_timeout))
        context.artifacts = directory


def _role_profiles(item):
    import _profiles
    from _connections import endpoint
    from testpilot import ActionError

    markers = tuple(item.iter_markers('testpilot_users'))
    if len(markers) != 1 or markers[0].args or not markers[0].kwargs:
        raise pytest.UsageError('Use one @pytest.mark.testpilot_users(role="profile", ...) with named roles.')
    profiles = markers[0].kwargs
    if any(not role.strip() or not isinstance(profile, str) or not profile.strip()
           for role, profile in profiles.items()):
        raise pytest.UsageError('Each testpilot_users role requires a nonempty profile name.')
    listing = {p['name']: p['action'] for p in _profiles.listing()['profiles']}
    endpoints = {}
    for role, profile in profiles.items():
        try:
            action = listing.get(profile)
            if action is None:
                raise _profiles.ProfileError('profile_not_found', 'Choose a name from list_profiles.')
            spec, _ = _profiles.resolve(action, {'profile': profile})
            if spec.get('connect') is False:
                raise _profiles.ProfileError('profile_connection_required', 'A participant must connect to its 1C client.')
            if spec.get('port') is not None:
                target = endpoint(spec.get('host', '127.0.0.1'), spec['port'])
                other = endpoints.setdefault(target, role)
                if other != role:
                    raise _profiles.ProfileError('profile_endpoint_conflict', f'The endpoint is also assigned to {other!r}.')
        except _profiles.ProfileError as exc:
            raise ActionError('start', dict(ok=False, code=exc.code, error=f'{role}: {exc}', user=role)) from None
    return profiles


@dataclass
class _Participant:
    owner: _ClientSession
    directory: Path
    previous: object = None
    client: object = None
    expected: tuple | None = None
    store: object = None
    performance: object = None
    diagnostics: dict = field(default_factory=dict)
    context: dict | None = None
    connection_id: str | None = None

    def remember(self):
        from _pytest_performance import prepared_owner

        self.client = self.owner.client
        if self.client is not None:
            self.expected = prepared_owner(self.client)
            if self.expected is not None:
                self.connection_id = self.expected[0].id

    def journal(self):
        if self.client is None or self.store is None:
            return None
        pool = self.client._runtime.pool
        if not pool.lock.acquire(blocking=False):
            return None
        try:
            entry = next(iter(pool.entries.values()), None)
            journal = entry.state.get('_call_journal') if entry is not None else None
        finally:
            pool.lock.release()
        if journal is not None and journal.active and journal.store is self.store:
            return journal
        return None


def _json_text(data, *, result=False, indent=None):
    from _call_logging import clean

    document = clean(data)
    if result and 'users' in data:
        # Role names are dictionary keys chosen by the test, not secret field names.
        document['users'] = {role: clean(participant) for role, participant in data['users'].items()}
    return _safe_text(json.dumps(document, ensure_ascii=False, indent=indent))


def _write_json(directory, filename, data):
    import _artifacts

    payload = _json_text(data, result=filename == 'result.json', indent=2).encode('utf-8')
    with _artifacts.DirectoryLease(_artifacts.Destination(directory, directory / filename)) as lease:
        lease.publish(payload)


class _TestRun:
    """Ownership, phase evidence and result publication for one pytest attempt."""

    def __init__(self, request, directory):
        self.config, self.item, self.directory = request.config, request.node, directory
        self.scope = self.config.getoption('--tc-client-scope')
        self.mode = self.config.getoption('--tc-screenshots')
        self.reports = self.config._testpilot_reports
        self.measure = self.config.getoption('--tc-performance')
        self.registry = self.config.stash[_OWNERS]
        self.fixture = None
        self.participants = {}
        self.phases = {}
        self.setup_error = None
        self.setup_user = None
        self.cleanup_errors = []
        self.report_errors = []
        self.steps = []
        self.step_error = None
        self.close_at_end = None
        self.terminal_report = None
        self.released = self.measured = self.published = False

    def _plan(self, request, fixture):
        if self.fixture is not None or ({'testpilot', 'testpilot_users'} <= set(request.fixturenames)):
            raise pytest.UsageError('Use either testpilot or testpilot_users in one test.')
        self.fixture = fixture
        if fixture == 'testpilot_users':
            return _role_profiles(request.node)
        profile = self.config.getoption('--tc-profile')
        if not profile:
            raise pytest.UsageError('The testpilot fixture requires --tc-profile and TC1C_PROFILES_FILE.')
        return {None: profile}

    def prepare(self, request, fixture):
        import _runtime as R

        try:
            profiles = self._plan(request, fixture)
            mode = 'off' if self.mode == 'on-failure' else self.mode
            screenshots = R._call_logging.enabled('TC1C_LOG_SCREENSHOTS')
            if self.mode == 'on-failure' and not R.SCREENSHOTS:
                raise pytest.UsageError('Enable TC1C_SCREENSHOTS to use --tc-screenshots on-failure.')
            if mode != 'off' and (not R.SCREENSHOTS or not R.LOGGING or not screenshots):
                raise pytest.UsageError('Screenshot logging must be enabled to use --tc-screenshots.')
            owners = request.getfixturevalue('_testpilot_session') if self.scope == 'session' else {}
            wanted = set(profiles.items())
            retired = [key for key in owners if key not in wanted]
            errors = _close_owners(self.registry, (owners[key] for key in reversed(retired)))
            self.cleanup_errors.extend(errors)
            for key in retired:
                if owners[key].client is None:
                    del owners[key]
            if errors:
                pytest.fail('Testpilot cleanup failed: ' + _cleanup_message(errors), pytrace=False)
            for index, (role, profile) in enumerate(profiles.items(), 1):
                self.setup_user = role
                directory = self.directory
                if role is not None:
                    name = re.sub(r'[^\w-]+', '_', role)[:40].strip('_') or 'user'
                    directory = directory / 'users' / f'{index:02d}-{name}'
                    directory.mkdir(parents=True)
                owner = owners.setdefault((role, profile), _ClientSession(profile, role))
                participant = self.participants[role] = _Participant(owner, directory, previous=owner.client)
                self.registry[owner] = None
                if R.LOGGING:
                    participant.store = R._call_logging.Store(root=directory, screenshots=mode != 'off',
                        default_mode=mode, reports=self.reports,
                        allure_factory=_log_reports.PytestAllure if 'allure' in self.reports else None,
                        allure_directory=getattr(self.config.option, 'allure_report_dir', None),
                        collect_results=True, pytest_user=role, pytest_steps=self.active_steps)
                self._prepare_client(R, participant, mode)
            if self.measure:
                import _pytest_performance
                for participant in self.participants.values():
                    participant.performance = (_pytest_performance.sample(participant.client, prepared=participant.expected)
                                               if participant.expected is not None
                                               else _pytest_performance.unavailable('connection_changed'))
            if fixture == 'testpilot_users':
                self._verify_participants()
            self.setup_user = None
            return {role: participant.client for role, participant in self.participants.items()}
        except (Exception, pytest.fail.Exception) as exc:
            self.setup_error = _error_fields(exc)
            error_result = getattr(exc, 'result', None)
            if self.setup_user is None and isinstance(error_result, dict):
                self.setup_user = error_result.get('user')
            raise

    def _prepare_client(self, runtime, participant, mode):
        try:
            client = participant.owner.prepare(participant.store)
        finally:
            participant.remember()
        if participant.owner.role is not None and participant.expected is None:
            from testpilot import ActionError
            raise ActionError('start', dict(ok=False, code='not_connected', error='The participant could not connect.'))
        _set_test_artifacts(runtime, client, participant.directory)
        if participant.store is not None:
            client.start_logging(screenshot_mode=mode)

    def _verify_participants(self):
        from _pytest_performance import prepared_owner
        from testpilot import ActionError

        for role, participant in self.participants.items():
            if prepared_owner(participant.client) != participant.expected:
                self.setup_user = role
                raise ActionError('start', dict(ok=False, code='connection_changed',
                    error=f'The connection for {role!r} changed during test setup.'))

    def _finish_performance(self):
        if self.measured or not self.measure:
            return
        self.measured = True
        import _pytest_performance

        for participant in self.participants.values():
            initial = participant.performance
            participant.performance = (_pytest_performance.finish(participant.client, initial) if initial is not None
                                       else _pytest_performance.unavailable('setup_failed'))

    def _attach(self, name, data, *, image=False, result=False):
        if 'allure' not in self.reports:
            return
        try:
            import allure

            if image:
                allure.attach.file(str(data), name=_safe_text(name), attachment_type=allure.attachment_type.PNG)
            else:
                allure.attach(_json_text(data, result=result), name=_safe_text(name),
                              attachment_type=allure.attachment_type.JSON)
        except Exception as exc:
            self.report_errors.append(dict(format='allure', **_error_fields(exc)))

    def _phase_diagnostics(self, phase, error, exc=None):
        from _call_logging import enabled, now
        import _pytest_diagnostics as diagnostics

        self._finish_performance()
        deadline = diagnostics.phase_deadline()
        step_path = self.step_error[1] if self.step_error is not None and self.step_error[0] is exc else ()
        pictures = {}
        for role, participant in self.participants.items():
            if phase in participant.diagnostics:
                continue
            if self.mode == 'on-failure':
                picture, failure = diagnostics.screenshot(participant.client, participant.expected, deadline)
                pictures[role] = picture, failure, now()
        publish_image = enabled('TC1C_LOG_SCREENSHOTS')
        for role, participant in self.participants.items():
            if phase in participant.diagnostics:
                continue
            picture, failure, stamp = pictures.get(role, (None, None, now()))
            evidence = dict(time=stamp, connection_id=participant.connection_id)
            participant.diagnostics[phase] = evidence
            if step_path:
                evidence.update(step_id=step_path[-1]['step_id'], step_path=[step['description'] for step in step_path])
            state = diagnostics.read(participant.client, participant.expected, deadline)
            evidence.update(state)
            context = state['context']
            if context.get('ok'):
                path = f'context-{phase}.json'
                first = participant.context is None
                try:
                    _write_json(participant.directory, path, context)
                    if first:
                        _write_json(participant.directory, 'context.json', context)
                        participant.context = context
                    evidence['context'] = dict(ok=True, path=path, complete=context.get('complete'))
                    label = 'Form context' if first and role is None else self._evidence_title('Form context', phase, role)
                    self._attach(label, context)
                except Exception as fault:
                    evidence['context'] = dict(_error_fields(fault), ok=False, code='context_save_failed')
            if failure is not None:
                evidence['screenshot'] = failure
            shot = self._journal_event(participant, 'pytest_failure', phase, error, evidence,
                                       picture if publish_image else None, expected=participant.connection_id)
            if picture is not None:
                evidence['screenshot'] = self._save_picture(participant, phase, picture, shot, publish_image)

    def _journal_event(self, participant, event, *args, expected=None):
        try:
            journal = participant.journal()
            if journal is not None and (expected is None or journal.connection_id == expected):
                return getattr(journal, event)(*args)
        except Exception as exc:
            self.report_errors.append(dict(format='journal', user=participant.owner.role, operation=event,
                                           **_error_fields(exc)))
        return None

    def _evidence_title(self, kind, phase, role):
        return f'{kind} at {phase} failure' + (f' [{role}]' if role is not None else '')

    def _save_picture(self, participant, phase, picture, journal_path, publish_image):
        import _artifacts

        path = journal_path or participant.directory / f'failure-{phase}.png'
        try:
            if journal_path is None:
                if os.path.lexists(path):
                    path = participant.directory / f'failure-{phase}-{uuid.uuid4().hex[:8]}.png'
                _artifacts.save_png(_artifacts.Destination(participant.directory, path), picture.png)
        except Exception as exc:
            return dict(ok=False, code='screenshot_save_failed', message=_error_fields(exc)['message'])
        if publish_image:
            label = self._evidence_title('1C', phase, participant.owner.role)
            steps = participant.diagnostics[phase].get('step_path', [])
            if steps:
                label += ' / ' + ' → '.join(steps)
            self._attach(label, path, image=True)
        return dict(picture.metadata, ok=True, path=path.relative_to(participant.directory).as_posix())

    def report(self, report, exc):
        phase = report.when
        previous = self.phases.get(phase)
        if previous is not None and previous['outcome'] == 'failed':
            # Subtests can report a failed call before the enclosing call reports success.
            previous['duration'] = report.duration
        else:
            row = self.phases[phase] = dict(outcome=report.outcome, duration=report.duration)
            if hasattr(report, 'wasxfail'):
                row['xpass' if report.passed else 'xfail'] = report.wasxfail
            if report.failed:
                row['error'] = self.setup_error if phase == 'setup' and self.setup_error else _error_fields(exc, report.longrepr)
                if phase == 'setup' and self.setup_error is not None and self.setup_user is not None:
                    row['user'] = self.setup_user
                if not self.participants:
                    row['diagnostics'] = dict(ok=False, code='no_owned_connection')
                self._phase_diagnostics(phase, row['error'], exc)
        self.step_error = None
        if phase != 'teardown':
            return
        self.release(report)
        self.terminal_report = report

    def release(self, report=None):
        if self.released:
            return
        self.released = True
        self._finish_performance()
        owners = {}
        for participant in reversed(tuple(self.participants.values())):
            owner = participant.owner
            failed_start = self.setup_error is not None and (owner.client is not participant.previous or not owner.started)
            if self.scope == 'test' or failed_start:
                owners[owner] = None
        if self.close_at_end is not None:
            owners.update(dict.fromkeys(reversed(tuple(self.close_at_end.values()))))
        allure = _log_reports.pytest_step_open('Testpilot cleanup') if owners and 'allure' in self.reports else None
        try:
            close_errors = _close_owners(self.registry, owners)
        except BaseException as exc:
            _log_reports.pytest_step_close(allure, exc)
            raise
        else:
            error = RuntimeError(_cleanup_message(close_errors)) if close_errors else None
            _log_reports.pytest_step_close(allure, error)
        self.cleanup_errors.extend(close_errors)
        if report is not None and close_errors:
            self._report_cleanup(report, close_errors)
        for participant in self.participants.values():
            if participant.store is not None:
                try:
                    if participant.client is not None:
                        _stop_test_logging(participant.client, participant.store)
                    participant.store.wait_pdfs()
                except Exception as exc:
                    participant.owner.started = False
                    self.report_errors.append(dict(format='journal', user=participant.owner.role, **_error_fields(exc)))
                finally:
                    participant.store.pytest_steps = None

    def _report_cleanup(self, report, errors):
        message = 'Testpilot cleanup failed: ' + _cleanup_message(errors)
        error = dict(type='RuntimeError', message=message)
        if not report.failed:
            phase = self.phases['teardown']
            phase['previous_outcome'] = report.outcome
            if hasattr(report, 'wasxfail'):
                phase['previous_xfail'] = report.wasxfail
                phase.pop('xfail', None)
                phase.pop('xpass', None)
                del report.wasxfail
            report.outcome, report.longrepr = 'failed', message
            phase.update(outcome='failed', error=error)
            self._phase_diagnostics('teardown', error)

    def active_steps(self):
        return tuple(stage for run, stage in _STEPS.get() if run is self and not self.released and 'result' not in stage)

    @contextmanager
    def step(self, name):
        from _call_logging import now

        if not isinstance(name, str) or not name.strip():
            raise ValueError('A Testpilot step requires a nonempty name.')
        if self.released:
            raise RuntimeError('This Testpilot step belongs to a finished test.')
        name = _safe_text(name)
        parents = self.active_steps()
        stage = dict(step_id='step-' + uuid.uuid4().hex, description=name, time=now())
        if parents:
            stage['parent_step_id'] = parents[-1]['step_id']
        self.steps.append(stage)
        start = time.monotonic()
        token = _STEPS.set((*_STEPS.get(), (self, stage)))
        allure = _log_reports.pytest_step_open(name) if 'allure' in self.reports else None
        failed = None
        try:
            for participant in self.participants.values():
                self._journal_event(participant, 'project_steps')
            yield
        except BaseException as exc:
            failed = exc
            if self.step_error is None or self.step_error[0] is not exc:
                self.step_error = (exc, (*parents, stage))
            raise
        finally:
            _STEPS.reset(token)
            result = dict(ok=failed is None)
            allure_error = None
            if failed is not None:
                result['error'] = _error_fields(failed)['message']
                if isinstance(failed, (pytest.skip.Exception, pytest.xfail.Exception)):
                    result['skipped'] = True
                    allure_error = pytest.skip.Exception(result['error'])
                elif isinstance(failed, (AssertionError, pytest.fail.Exception)):
                    allure_error = AssertionError(result['error'])
                else:
                    result['exception_type'] = type(failed).__name__
                    allure_error = RuntimeError(result['error'])
            stage.update(result=result, duration_ms=round((time.monotonic() - start) * 1000))
            for participant in self.participants.values():
                self._journal_event(participant, 'finish_step', stage)
            _log_reports.pytest_step_close(allure, allure_error)

    def publish(self):
        if self.published:
            return
        self.published = True
        failed = next((name for name, row in self.phases.items() if row['outcome'] == 'failed'), None)
        main = 'interrupted'
        if self.terminal_report is not None:
            main = self.phases.get('call', self.phases.get('setup', {})).get('outcome', main)
        outcome = ('setup_failed' if failed == 'setup' and self.setup_error else 'failed' if failed else main)
        summary = dict(test=self.item.nodeid, outcome=outcome, phases=self.phases,
                       cleanup_error=_cleanup_message(self.cleanup_errors) if self.cleanup_errors else None)
        if failed:
            summary['failure_phase'] = failed
        if self.setup_error is not None:
            summary['setup_error'] = self.setup_error['message']
        if self.setup_user is not None and self.setup_error is not None:
            summary['setup_user'] = self.setup_user
        if self.cleanup_errors:
            summary['cleanup_errors'] = self.cleanup_errors
        if self.steps:
            summary['steps'] = self.steps
        pdf_reports, report_errors = [], list(self.report_errors)
        for role, participant in self.participants.items():
            details = self._participant_result(participant)
            if role is None:
                summary.update(details)
            else:
                summary.setdefault('users', {})[role] = dict(details, profile=participant.owner.profile,
                    directory=participant.directory.relative_to(self.directory).as_posix())
            if participant.store is not None and participant.store.collect_results:
                named = {'user': role} if role is not None else {}
                report_errors.extend(dict(error, **named) for error in participant.store.report_error_snapshot())
                for status in participant.store.pdf_result_snapshot():
                    pdf_reports.append(dict(logging_id=status['logging_id'], pdf_status=status['pdf_status'],
                                            pdf_report=status['pdf_report'], **named,
                                            **({'finalization_pending': True} if status.get('finalization_pending') else {})))
                    report_errors.extend(dict(error, **named) for error in status['report_errors'])
        if 'pdf' in self.reports:
            summary['pdf_reports'] = pdf_reports
        if report_errors or 'pdf' in self.reports:
            summary['report_errors'] = report_errors
        attachment_errors_before = len(self.report_errors)
        self._attach('Testpilot result', summary, result=True)
        if len(self.report_errors) > attachment_errors_before:
            summary['report_errors'] = report_errors + self.report_errors[attachment_errors_before:]
        try:
            _write_json(self.directory, 'result.json', summary)
        except Exception as exc:
            _LOGGER.warning('Could not write Testpilot result: %s', exc)
        self.terminal_report = self.step_error = None

    def _participant_result(self, participant):
        details = dict(connection_id=participant.connection_id)
        if participant.store is not None and participant.store.pytest_journals:
            details['journals'] = list(participant.store.pytest_journals)
        if participant.owner.recovery is not None:
            details['client_recovery'] = participant.owner.recovery
        if self.measure:
            details['platform_performance'] = participant.performance
        if participant.diagnostics:
            details['diagnostics'] = participant.diagnostics
        return details


def _run(request, directory):
    run = request.node.stash.get(_ATTEMPT, None)
    if run is None or run.published:
        run = request.node.stash[_ATTEMPT] = _TestRun(request, directory)
    return run


@pytest.fixture
def testpilot(request, testpilot_artifacts):
    """A 1C client selected by --tc-profile, with per-test artifacts."""
    return _run(request, testpilot_artifacts).prepare(request, 'testpilot')[None]


@pytest.fixture
def testpilot_users(request, testpilot_artifacts):
    """Separate 1C clients keyed by the roles in @pytest.mark.testpilot_users."""
    return _run(request, testpilot_artifacts).prepare(request, 'testpilot_users')


@pytest.fixture
def testpilot_step(request, testpilot_artifacts):
    """Use `with testpilot_step(name)` to group Python checks and actions in reports."""
    return _run(request, testpilot_artifacts).step
