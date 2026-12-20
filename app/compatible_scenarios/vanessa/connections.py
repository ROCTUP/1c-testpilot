"""Use the ordinary Testpilot connection pool for the duration of a Vanessa run."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import math
from pathlib import Path
import re
from threading import Lock
import time

from ..errors import Failure
from .catalog import key
from .project import setting


_PROFILE_FIELDS = {
    'profile': ('Профиль',), 'base': ('База', 'СтрокаСоединения', 'ConnectionString', 'ПутьКИнфобазе',
                                      'PathToInfobase', 'СтрокаСоединенияИнформационнойБазы'),
    'host': ('Адрес', 'Компьютер', 'Хост', 'ИмяКомпьютера', 'ComputerName'),
    'port': ('Порт', 'ПортКлиентаТестирования', 'ПортЗапускаТестКлиента', 'PortTestClient'),
    'client_type': ('ТипКлиента', 'ТипКлиентаТестирования', 'ClientType'),
    'version': ('ВерсияПлатформы',), 'exe': ('ПутьККлиенту',), 'user': ('Логин', 'Пользователь'),
    'password': ('Пароль',), 'extra_args': ('ДопПараметры', 'Дополнительные параметры строки запуска', 'AdditionalParameters'),
    'desktop': (), 'server': (),
}
_ENDPOINT_LOCK = Lock()
_ENDPOINT_OWNERS = {}


def _client_fields(profile):
    normalized = {key(str(name)): value for name, value in profile.items()}
    return {field: value for field, names in _PROFILE_FIELDS.items()
            if (value := setting(normalized, *(key(n) for n in (field, *names)))) is not None}


@dataclass(frozen=True)
class Target:
    entry: object
    pool: object
    execution: object
    client: object
    stamp: object


class Sessions:
    def __init__(self, runtime, deadline, project, connection_id, application_name):
        self.R, self.deadline, self.project = runtime, deadline, project
        self.execution = runtime._execution.get()
        self.pool = runtime._connection_pool()
        self.connection_id = connection_id
        self.selected = application_name
        self.bound = ExitStack()
        self.targets = {}
        self.launched = set()
        self.aliases = {}
        self.source = self.current = None
        self.origin = None
        self.origin_launch = {}
        self.extra = []
        self.profile_labels = {}
        self.profiles = self._profiles()
        self.profile_row = None
        self.profile_settings = None

    def _profiles(self):
        nested = setting(self.project.settings, 'TestClient', 'КлиентТестирования', default={})
        raw = setting(self.project.settings, 'TestClients', 'datatestclients', 'ДанныеКлиентовТестирования')
        if raw is None and isinstance(nested, dict):
            raw = setting(nested, 'datatestclients', 'ДанныеКлиентовТестирования')
        if isinstance(raw, dict):
            items = [(k, v) for k, v in raw.items() if isinstance(v, dict)]
        else:
            items = [(setting(v, 'Имя', 'Name', 'Имя подключения', 'ИмяКлиента', default=''), v)
                     for v in (raw if isinstance(raw, list) else ()) if isinstance(v, dict)]
        profiles = {self._name(name): _client_fields(v) for name, v in items if name}
        self.profile_labels.update({self._name(name): (name, setting(value, 'Синоним', 'Synonym') or '')
                                    for name, value in items if name})
        for name, value in items:
            alias = setting(value, 'Синоним', 'Synonym')
            if alias and self._name(name) in profiles:
                normalized = self._name(alias)
                profiles.setdefault(normalized, profiles[self._name(name)])
                self.profile_labels.setdefault(normalized, (name, alias))
        return profiles

    def left(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Failure('scenario_timeout', 'The Vanessa scenario deadline expired.')
        return remaining

    def __enter__(self):
        candidates = self._available()
        explicit = self.connection_id is not None
        if explicit and self.connection_id not in candidates:
            raise Failure('dependency_unavailable', 'The requested Testpilot connection is unavailable.',
                          connection_id=self.connection_id)
        original = candidates.get(self.connection_id) if explicit else next(iter(candidates.values())) if len(candidates) == 1 else None
        chosen = self._lookup(self.selected) if self._name(self.selected) else original
        known = {candidate.id: candidate for candidate in candidates.values()
                 if candidate in (original, chosen) or self._declared(candidate)}
        try:
            for entry in sorted(known.values(), key=lambda e: e.id):
                self._reserve(self.pool, entry, self.execution, queued=True)
            self.origin = original
            if original is not None:
                self.origin_launch = dict(version=getattr(original.state['client'], 'platform_version', None),
                                          exe=original.state.get('_launch_native_path'),
                                          desktop=original.state.get('desktop'))
            self.source = self.targets[original.id] if original is not None else None
            self.current = self.targets[chosen.id] if chosen is not None else None
            return self
        except BaseException:
            self.bound.close()
            raise

    def __exit__(self, *exc):
        try:
            self.bound.close()
        finally:
            for runtime in self.extra:
                runtime.pool.close()

    def _available(self):
        with self.pool.lock:
            return {e.id: e for e in self.pool.entries.values()
                    if not e.starting and self.R._connections.client_connected(e.state.get('client'))}

    def _declared(self, entry):
        profile = entry.state.get('profile')
        return bool(profile and profile.casefold() in self.profiles)

    def _lookup(self, name, overrides=None):
        name = self._name(name)
        if not name and not overrides:
            return None
        entries = self._available()
        if name in entries and not overrides:
            return entries[name]
        profile = self._client_profile(name, overrides)
        if profile.get('profile'):
            profile = dict(self._profile_settings(profile['profile']), **profile)
        profile_name = str(profile.get('profile', name)).casefold()
        server = self.R._connections.endpoint(profile.get('host') or '127.0.0.1', int(profile['port'])) if profile.get('port') else None
        base = profile.get('base')
        database = self.R._launch_config.database_key(base, profile.get('server', False)) if base else None
        matches = []
        for entry in entries.values():
            named = name == entry.id or profile_name and str(entry.state.get('profile') or '').casefold() == profile_name
            if not named and (entry.host, entry.port) != server:
                continue
            if not self._matches_identity(entry, profile, database):
                continue
            matches.append(entry)
        if len(matches) > 1:
            raise Failure('connection_required', 'Several Testpilot connections match the Vanessa client.',
                          connections=[e.id for e in matches])
        return next(iter(matches), None)

    def _matches_identity(self, entry, profile, database=None):
        if database is not None and database != getattr(entry, 'environment_base', None):
            return False
        if profile.get('user') is not None and profile['user'] != entry.user:
            return False
        if profile.get('port') and int(profile['port']) != entry.port:
            return False
        expected_host = profile.get('host') or ('127.0.0.1' if profile.get('port') else None)
        if expected_host and self.R._connections.endpoint(expected_host, entry.port)[0] != entry.host:
            return False
        return True

    def _profile_settings(self, name):
        R = self.R
        if self.profile_settings is None:
            try:
                configurations, filename = R._profiles.load()
            except R._profiles.ProfileError as exc:
                raise Failure(exc.code, str(exc)) from exc
            self.profile_settings = (configurations, filename)
        configurations, filename = self.profile_settings
        if name not in configurations:
            raise Failure('profile_not_found', 'The Vanessa client requires an existing Testpilot profile.')
        return R._profiles.paths(configurations[name], filename.parent)

    @staticmethod
    def _name(name):
        name = str(name or '').strip().casefold()
        return '' if name in ('этот клиент', 'этотклиент', 'this client', 'thisclient') else name

    def _client_profile(self, label, overrides=None):
        profile = dict(self.profiles.get(label, {}), **_client_fields(overrides or {}))
        client_type = str(profile.get('client_type', '')).casefold()
        if any(s in client_type for s in ('обычн', 'mobile', 'мобильн', 'web', 'веб', 'толст', 'thick')):
            raise Failure('unsupported_step', 'Vanessa profile must target a managed thin client.')
        base = profile.get('base')
        if isinstance(base, str):
            base = base.strip()
            file = re.fullmatch(r'File\s*=\s*"([^"]+)"\s*;?', base, re.I)
            server = re.fullmatch(r'Srvr\s*=\s*"([^"]+)"\s*;\s*Ref\s*=\s*"([^"]+)"\s*;?', base, re.I)
            if file:
                base = file[1]
            elif server:
                base = server[1] + '\\' + server[2]
                profile['server'] = True
            elif base[:2].casefold() in ('/f', '/s'):
                profile['server'] = base[:2].casefold() == '/s'
                base = base[2:].strip().strip('"')
            if base and not profile.get('server') and not self.R._launch_config.url_base(base):
                base = str((self.project.root / Path(base.replace('\\', '/'))).resolve())
            profile['base'] = base
        extra = profile.get('extra_args') or []
        if isinstance(extra, str):
            extra = re.findall(r'(?:[^"\s]+|"[^"]*")+', extra)
        arguments = []
        tokens = iter(extra)
        for arg in tokens:
            arg = arg.replace('"', '')
            option, value = self.R._launch_config._option(arg, self.R._launch_config._OPTIONS)
            if option in ('n', 'p'):
                profile.setdefault('user' if option == 'n' else 'password', value or next(tokens, ''))
            else:
                arguments.append(arg)
        if arguments:
            profile['extra_args'] = arguments
        else:
            profile.pop('extra_args', None)
        return profile

    def _reserve(self, pool, entry, execution, *, queued=False):
        existing = self.targets.get(entry.id)
        if existing is not None:
            return existing
        client = entry.state.get('client')
        stamp = self.R._element_observation.transport_stamp(client)
        try:
            self.bound.enter_context(pool.use(entry, action='run_compatible_scenario',
                                               timeout=self.left() if queued else 0))
        except self.R._connections.ConnectionError as exc:
            raise Failure(exc.code, str(exc), **exc.details) from exc
        if entry.state.get('client') is not client or self.R._element_observation.transport_stamp(client) != stamp:
            raise Failure('connection_changed', 'The selected client changed before the scenario reserved it.')
        self._claim_endpoint((entry.host, entry.port))
        target = Target(entry, pool, execution, client, stamp)
        self.targets[entry.id] = target
        return target

    def _claim_endpoint(self, endpoint):
        with _ENDPOINT_LOCK:
            owner = _ENDPOINT_OWNERS.get(endpoint)
            if owner is self:
                return
            if owner is not None:
                raise Failure('connection_busy', 'Another Vanessa run owns the test-client endpoint.')
            _ENDPOINT_OWNERS[endpoint] = self
        self.bound.callback(self._release_endpoint, endpoint)

    def _release_endpoint(self, endpoint):
        with _ENDPOINT_LOCK:
            _ENDPOINT_OWNERS.pop(endpoint, None)

    def target(self, *, source=False):
        target = self.source if source else self.current
        if target is not None:
            return target
        if source:
            raise Failure('connection_required', 'This step needs the original manager infobase connection.')
        entries = self._available()
        if self.selected:
            entry = self._lookup(self.selected)
            if entry is not None:
                target = self._reserve(self.pool, entry, self.execution)
        elif len(entries) == 1:
            entry = next(iter(entries.values()))
            target = self._reserve(self.pool, entry, self.execution)
        elif len(entries) > 1:
            raise Failure('connection_required', 'Select a Vanessa client or supply connection_id.',
                          connections=list(entries))
        if target is None:
            raise Failure('dependency_unavailable', 'This step needs a connected 1C client.')
        self.current = target
        return target

    @contextmanager
    def context(self, target):
        R = self.R
        remaining = self.left()
        client = target.client
        if (target.pool.entries.get(target.entry.id) is not target.entry
                or target.entry.state.get('client') is not client
                or R._element_observation.transport_stamp(client) != target.stamp
                or not R._connections.client_connected(client)):
            raise Failure('connection_changed', 'The 1C client changed or disconnected during the scenario.')
        execution = R._execution.set(target.execution)
        raw = R._compatible_raw.set(True)
        deadline = R._html_dom.DEADLINE.set(time.monotonic() + remaining)
        old = getattr(client, '_io_deadline', None)
        client._io_deadline = min(old, self.deadline) if old is not None else self.deadline
        try:
            with R._state.bind(target.entry.state):
                yield
        finally:
            client._io_deadline = old
            R._html_dom.DEADLINE.reset(deadline)
            R._compatible_raw.reset(raw)
            R._execution.reset(execution)

    def call(self, action, arguments, *, source=False):
        R = self.R
        group = R._ACTION_GROUP.get(action)
        if group is None:
            raise Failure('unsupported_step', f'Testpilot action {action!r} is unavailable.')
        target = self.target(source=source)
        with self.context(target):
            return R._dispatch_connected_action_impl(R._ACTIONS[group], group, dict(action=action, **arguments),
                                                     connection_id=target.entry.id)

    def select(self, name='', *, connect=False, launch=False, overrides=None, clean_windows=False,
               single_database=False, connect_deadline=None):
        label = self._name(name) if name else self.profile_row
        if label is None:
            label = self._name(self.selected)
        target = self.aliases.get(label)
        if name and not label and not overrides:
            target = self.source
        if target is not None and overrides:
            profile = self._client_profile(label, overrides)
            if profile.get('profile'):
                profile = dict(self._profile_settings(profile['profile']), **profile)
            base = profile.get('base')
            database = self.R._launch_config.database_key(base, profile.get('server', False)) if base else None
            if not self._matches_identity(target.entry, profile, database):
                target = None
        entry = self._lookup(label, overrides) if target is None else None
        if entry is not None:
            target = self._reserve(self.pool, entry, self.execution)
        if target is None and not label and self.current is not None and not overrides:
            target = self.current
        if single_database:
            self._close_other_database_clients(label, target, overrides)
        if target is None and (connect or launch):
            target = self._open(label, connect, launch, overrides or {}, connect_deadline=connect_deadline)
        if target is None and not name and not overrides:
            target = self.target()
        if target is None:
            raise Failure('dependency_unavailable', 'The named Vanessa client is unavailable.', application_name=name)
        self.current = target
        self.profile_row = label
        self.selected = label
        if label:
            self.aliases[label] = target
        if clean_windows:
            result = self.call('close_windows', {'on_modified': 'discard', 'on_pending_input': 'cancel',
                                                  'answer_save_dialogs': True, 'timeout': min(60, self.left())})
            if isinstance(result, dict) and result.get('ok') is False:
                raise Failure(result.get('code', 'close_refused'), result.get('error', 'Could not close the client windows.'))

    def _close_other_database_clients(self, label, target, overrides):
        profile = self._client_profile(label, overrides)
        if profile.get('profile'):
            profile = dict(self._profile_settings(profile['profile']), **profile)
        base = profile.get('base')
        database = self.R._launch_config.database_key(base, profile.get('server', False)) if base else None
        if database is None and target is not None:
            database = target.entry.environment_base
        if database is None:
            raise Failure('connection_identity_unverified', 'The infobase for the exclusive client is unknown.')
        for other in list(self.targets.values()):
            if other is target or other.entry.environment_base != database:
                continue
            if other in self.aliases.values() or self._declared(other.entry):
                self._close_target(other)

    def _open(self, label, connect, launch, overrides, *, connect_deadline=None):
        R = self.R
        profile = self._client_profile(label, overrides)
        profile_name = profile.get('profile')
        base, host, port = (profile.get(k) for k in ('base', 'host', 'port'))
        if not (profile_name or base or port):
            # A context such as "open or attach this client" accepts the selected
            # Testpilot connection even when the project defines no profile.
            if not label and not overrides and self._available():
                return self.target()
            raise Failure('dependency_unavailable', 'Configure a Testpilot connection or a Vanessa client profile.')
        named = {}
        if profile_name:
            named = self._profile_settings(profile_name)
        launching = launch and ('base' in named or base and not profile_name)
        if launching and host and R._connections.endpoint(host, 0)[0] != '127.0.0.1':
            raise Failure('unsupported_step', 'A Vanessa launch profile must start the client on the Testpilot host.')
        if not launching and not connect:
            raise Failure('dependency_unavailable', 'This step needs a launch profile for a managed thin client.')
        if not launching and 'base' in named:
            raise Failure('dependency_unavailable', 'The requested already running Testpilot client was not found.')
        if not launching and (base or profile.get('user') is not None or profile.get('password') is not None):
            raise Failure('connection_identity_unverified',
                          'The database or user of an untracked test client cannot be confirmed by host and port.')
        endpoint_port = port or named.get('port')
        endpoint_host = '127.0.0.1' if launching else host or named.get('host') or '127.0.0.1'
        if endpoint_port and any((entry.host, entry.port) == R._connections.endpoint(endpoint_host, int(endpoint_port))
                                 for pool in (self.pool, *(runtime.pool for runtime in self.extra))
                                 for entry in pool.entries.values()):
            raise Failure('connection_conflict', 'A different Testpilot client already owns the requested endpoint.')
        if endpoint_port:
            self._claim_endpoint(R._connections.endpoint(endpoint_host, int(endpoint_port)))
        execution = self.execution
        if execution is not None and self.pool.entries:
            if len(self.extra) >= R._pool.limit - 1:
                raise Failure('connection_limit_exceeded', 'The scenario reached the connection limit.')
            execution = R.Runtime()
            self.extra.append(execution)
        pool = execution.pool if execution is not None else self.pool
        args = {}
        if profile_name:
            args['profile'] = str(profile_name)
        if port and not isinstance(port, bool):
            args['port'] = int(port)
        if launching:
            action = 'launch_client'
            if base:
                args['base'] = str(base)
            version = profile.get('version')
            exe = profile.get('exe') or named.get('exe')
            if not exe:
                exe = R._find_1cv8(version or named.get('version'), thin=True)
                if not exe:
                    raise Failure('dependency_unavailable', 'No matching 1C thin client executable was found.')
            for name in ('version', 'user', 'password', 'desktop', 'server', 'extra_args'):
                value = profile.get(name)
                if value is not None:
                    args[name] = value
            if exe.replace('\\', '/').rsplit('/', 1)[-1].casefold() not in ('1cv8c', '1cv8c.exe'):
                raise Failure('unsupported_step', 'The configured executable is not a 1C thin client.')
            args['exe'] = exe
            wait = self.left()
            if wait < 1:
                raise Failure('scenario_timeout', 'The remaining time is too short to launch the client.')
            args['wait'] = max(1, min(120, math.floor(wait)))
        else:
            action = 'connect'
            if host:
                args['host'] = str(host)
        group = R._ACTION_GROUP[action]
        token = R._execution.set(execution)
        raw = R._compatible_raw.set(True)
        deadline = R._html_dom.DEADLINE.set(min(self.deadline, connect_deadline) if connect_deadline is not None else self.deadline)
        before = set(pool.entries)
        try:
            result = R._dispatch_action(R._ACTIONS[group], group, dict(action=action, **args))
        finally:
            R._html_dom.DEADLINE.reset(deadline)
            R._compatible_raw.reset(raw)
            R._execution.reset(token)
        if isinstance(result, dict) and result.get('ok') is False:
            if execution in self.extra and not pool.entries:
                self.extra.remove(execution)
                pool.close()
            raise Failure(result.get('code', 'dependency_unavailable'), result.get('error', 'Could not open the client.'))
        identifier = result.get('connection_id') if isinstance(result, dict) else None
        entries = pool.entries
        entry = entries.get(identifier) or next((e for k, e in entries.items() if k not in before), None)
        if entry is None and port:
            entry = next((e for e in entries.values()
                          if (e.host, e.port) == R._connections.endpoint(host or '127.0.0.1', int(port))), None)
        if entry is None or not R._connections.client_connected(entry.state.get('client')):
            raise Failure('dependency_unavailable', 'The launched client did not establish a Testpilot connection.')
        effective = dict(named, **profile)
        launch_base = effective.get('base') if launching else None
        database = R._launch_config.database_key(launch_base, effective.get('server', False)) if launch_base else None
        if entry.host != R._connections.endpoint(endpoint_host, entry.port)[0] or not self._matches_identity(entry, effective, database):
            raise Failure('connection_identity_unverified', 'The opened client does not match the requested profile.')
        if launching and entry.id not in before and R._connections.owns_launch(entry.state):
            self.launched.add(entry.id)
        return self._reserve(pool, entry, execution)

    def alias(self, name):
        target = self.target()
        label = self._name(self.selected)
        alias = self._name(name)
        display, _ = self.profile_labels.get(label, (self.selected or 'Этот клиент', ''))
        self.profile_labels[label] = (display, name)
        if alias and alias not in self.profiles:
            self.aliases[alias] = target
            self.profile_labels[alias] = (display, name)

    def select_profile_row(self, name):
        label = self._name(name)
        if label not in self.profiles and label not in self.aliases and (label or self.origin is None):
            raise Failure('profile_not_found', 'The Vanessa client profile was not found.', application_name=name)
        self.profile_row = label

    def prepare_demo_profiles(self):
        identity = getattr(self.origin, 'environment_base', None) or ''
        kind, _, base = identity.partition(':')
        if kind not in ('file', 'server') or not base:
            raise Failure('dependency_unavailable', 'The original managed client must identify its infobase.')
        defaults = {k: v for k, v in self.origin_launch.items() if v}
        defaults.update(base=base, server=kind == 'server', client_type='Тонкий')
        profiles = {'': dict(defaults, port=self.origin.port)}
        labels = {'': ('Этот клиент', '')}
        for index, port in enumerate((48011, 48012), 1):
            try:
                port = self.R._connections.free_port(port)
            except self.R._connections.ConnectionError:
                port = self.R._connections.free_port()
            display = f'VanessaUser{index}'
            profiles[self._name(display)] = dict(defaults, port=port)
            labels[self._name(display)] = (display, '')
        self.profiles = profiles
        self.profile_labels = labels
        self.profile_row = ''

    def current_profile(self):
        if self.current is None:
            raise Failure('dependency_unavailable', 'No Vanessa test client is connected.')
        active = self._name(self.selected)
        label = self.profile_row if self.profile_row is not None else active
        selected = self.current if label == active else self.aliases.get(label)
        entry = selected.entry if selected is not None else self.origin if not label else None
        profile = self.profiles.get(label, {})
        display, alias = self.profile_labels.get(label, (self.selected if label else 'Этот клиент', ''))
        extra = profile.get('extra_args', '')
        if isinstance(extra, list):
            extra = ' '.join(extra)
        pid = entry.state.get('launched_pid') if entry is not None else None
        return dict(ИмяКлиентаТестирования=display, СинонимКлиентаТестирования=alias,
                    ТипКлиентаТестирования=profile.get('client_type', 'Тонкий'),
                    ПутьКИнфобазеКлиентаТестирования=profile.get('base', getattr(entry, 'base', '') or ''),
                    ПортЗапускаКлиентаТестирования=getattr(entry, 'port', None) or int(profile.get('port') or 0),
                    ДопПараметрыКлиентаТестирования=extra,
                    ИмяКомпьютераКлиентаТестирования=profile.get('host', getattr(entry, 'host', '')),
                    PIDКлиентаТестирования=pid or 0,
                    ДескрипторОкнаКлиентаТестирования=0)

    def copy_profile(self, name, overrides):
        source = self.profile_row if self.profile_row is not None else self._name(self.selected)
        if not source and self.current is not None:
            source = self._name(self.current.entry.state.get('profile'))
        if source not in self.profiles:
            raise Failure('profile_not_found', 'The current Vanessa client profile is unavailable.')
        destination = self._name(name)
        if not destination:
            raise Failure('invalid_step_arguments', 'The new profile needs a name.')
        self.profiles[destination] = {**self.profiles[source], **_client_fields(overrides)}
        self.profile_labels[destination] = (name, '')

    def close(self, name=None):
        if name:
            self.select(name)
        self._close_target(self.target())

    def _close_target(self, target):
        with self.context(target):
            if self.R._connections.owns_launch(target.entry.state):
                result = self.R.tc_stop_client(graceful_timeout=min(15, self.left()))
            else:
                windows = self.R._read_open_windows(target.client)
                keys = [w['key'] for w in windows if w.get('class') == 'MainFrame' and w.get('key')]
                if len(keys) != 1:
                    raise Failure('ambiguous_target', 'A unique main window is required to close the named client.')
                result = self.R.tc_close_window(key=keys[0])
                if result.get('ok'):
                    self.R.tc_disconnect()
            if isinstance(result, dict) and result.get('ok') is False:
                raise Failure(result.get('code', 'close_refused'), result.get('error', 'The client did not close.'))
            self.R._finish_registration(target.entry, target.pool)
        self._forget_target(target)

    def release_exited(self, target):
        state = target.entry.state
        if state.get('client') is not target.client:
            raise Failure('connection_changed', 'The closed client connection changed.')
        with self.R._state.bind(state):
            if self.R._connections.process_alive(state) is False:
                result = self.R.tc_stop_client(graceful_timeout=0)
                if not result.get('ok'):
                    raise Failure(result.get('code', 'close_refused'), result.get('error', 'Could not release the exited client.'))
            if state.get('client') is not None:
                self.R.tc_disconnect(force=True)
            self.R._finish_registration(target.entry, target.pool)
        self._forget_target(target)

    def _forget_target(self, target):
        self.targets.pop(target.entry.id, None)
        self.launched.discard(target.entry.id)
        self.aliases = {k: v for k, v in self.aliases.items() if v is not target}
        if self.source is target:
            self.source = None
        if self.current is target:
            self.current = None
