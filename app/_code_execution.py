"""Optional execution through the protected Testpilot external processing form."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import html
import json
import os
from pathlib import Path
import re
import time
import uuid

import guids as G
import tc1c
import _html_response

FORM_NAME = 'ВнешняяОбработка.Testpilot.Форма.Helper'
FORM_NAMES = frozenset({FORM_NAME, 'ExternalDataProcessor.Testpilot.Form.Helper'})
PICKER_FORM_NAMES = frozenset({'ВнешняяОбработка.Testpilot.Форма.FilePicker', 'ExternalDataProcessor.Testpilot.Form.FilePicker'})
PROTOCOL = 1
_STARTUP_MESSAGE_FORMS = frozenset({'MessageBox', 'MessageBox85'})
_PROCESSOR_HELPER_NAMES = set()
_PROCESSOR_PICKER_NAMES = set()


def processor_form_names(processor):
    """Derive the Russian and English service-form names for an embedded processing."""
    if not isinstance(processor, str) or '\0' in processor or not processor.strip():
        raise ValueError('code_processor must be a nonempty full metadata name, for example Обработка.ЮТТестПилот.')
    value = processor.strip()
    match = re.fullmatch(r'(?:Обработка|DataProcessor)\.([^\W\d]\w*)', value, re.IGNORECASE)
    if match is None:
        raise ValueError('code_processor must be a full metadata name like Обработка.ЮТТестПилот.')
    name = match.group(1)
    helper = frozenset({f'Обработка.{name}.Форма.Helper', f'DataProcessor.{name}.Form.Helper'})
    picker = frozenset({f'Обработка.{name}.Форма.FilePicker', f'DataProcessor.{name}.Form.FilePicker'})
    return helper, picker


def register_processor(processor):
    helper, picker = processor_form_names(processor)
    _PROCESSOR_HELPER_NAMES.update(helper)
    _PROCESSOR_PICKER_NAMES.update(picker)
    return processor.strip()


def clear_processors():
    _PROCESSOR_HELPER_NAMES.clear()
    _PROCESSOR_PICKER_NAMES.clear()


def form_names():
    return FORM_NAMES | frozenset(_PROCESSOR_HELPER_NAMES)


def picker_form_names():
    return PICKER_FORM_NAMES | frozenset(_PROCESSOR_PICKER_NAMES)

DEFAULT_FORBIDDEN = '''Удалить Delete Записать Write
УстановитьПривилегированныйРежим SetPrivilegedMode
ПодключитьВнешнююКомпоненту AttachAddIn УстановитьВнешнююКомпоненту InstallAddIn
COMОбъект COMObject УстановитьМонопольныйРежим SetExclusiveMode
УдалитьФайлы DeleteFiles КопироватьФайл CopyFile ПереместитьФайл MoveFile
СоздатьКаталог CreateDirectory
КомандаСистемы System ЗапуститьПриложение RunApp
НачатьЗапускПриложения BeginRunningApplication
ЗапуститьПриложениеАсинх RunAppAsync'''.split()
ALWAYS_FORBIDDEN = {'выполнить', 'execute', 'вычислить', 'eval'}
_internal = ContextVar('testpilot_service_access', default=None)


class Failure(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.result = dict(ok=False, code=code, error=message, **details)


class HtmlTransportChanged(Failure):
    """The bound HTML request was refused before its helper request was written."""


def _same_transport(client, stamp):
    return stamp == _html_response.transport_stamp(client) and (
        '_html_response_request_lock' not in vars(client) or _html_response.transport_live(client,stamp))


def _flag(name):
    value = os.environ.get(name, 'false').strip().lower()
    if value not in ('true', 'false', '1', '0', 'yes', 'no', 'on', 'off'):
        raise ValueError(name + ' must be true or false')
    return value in ('true', '1', 'yes', 'on')


@dataclass(frozen=True)
class Settings:
    code: bool
    query: bool
    epf: str
    forbidden: frozenset
    metadata: str = 'auto'
    functions: bool = False
    form_details: str = 'auto'

    @property
    def metadata_enabled(self):
        return self.code or self.query if self.metadata == 'auto' else self.metadata == 'true'

    @property
    def enabled(self):
        return self.code or self.query or self.metadata_enabled or self.functions or self.form_details == 'true'


def settings():
    form_details = os.environ.get('TC1C_FORM_DETAILS', 'auto').strip().lower()
    if form_details not in ('auto', 'true', 'false'):
        raise ValueError('TC1C_FORM_DETAILS must be auto, true or false')
    metadata = os.environ.get('TC1C_METADATA', 'auto').strip().lower()
    if metadata not in ('auto', 'true', 'false'):
        raise ValueError('TC1C_METADATA must be auto, true or false')
    words = lambda name: {w.casefold() for w in re.split(r'[,;\s]+', os.environ.get(name, '')) if w}
    forbidden = ({w.casefold() for w in DEFAULT_FORBIDDEN} |
                 words('TC1C_CODE_FORBIDDEN_WORDS')) - words('TC1C_CODE_ALLOWED_WORDS')
    return Settings(_flag('TC1C_CODE_EXECUTION'), _flag('TC1C_QUERY_EXECUTION'),
                    os.environ.get('TC1C_CODE_EPF', '').strip(),
                    frozenset(forbidden | ALWAYS_FORBIDDEN), metadata, _flag('TC1C_FUNCTIONS'), form_details)


SETTINGS = settings()


# BSL strings continue through lines starting with |. Blank/comment lines between
# their parts are not string content; quotes in those comments cannot end a string.
_BSL_STRING_PART = r'(?:""|[^"\n])*'
_BSL_STRING_GAP = r'(?:[ \t\f\v]*(?://[^\n]*)?\n)*[ \t\f\v]*'
_BSL_STRING = rf'"{_BSL_STRING_PART}(?:\n{_BSL_STRING_GAP}\|{_BSL_STRING_PART})*"'
_BSL_TOKENS = re.compile(r'//[^\n]*|/\*[\s\S]*?\*/|' + _BSL_STRING + r'|[\w]+|[^\s]', re.UNICODE)
_QUERY_TOKENS = re.compile(r'//[^\r\n]*|/\*[\s\S]*?\*/|"(?:""|[^"])*"|[\w]+|[^\s]', re.UNICODE)


def _bsl_lines(text):
    """Normalize CRLF/lone CR without shifting offsets in the original code."""
    return text.replace('\r\n', ' \n').replace('\r', '\n')


def tokens(text, *, bsl=True):
    """Yield identifiers/punctuation with positions; strings and comments are opaque."""
    pattern = _BSL_TOKENS if bsl else _QUERY_TOKENS
    for match in pattern.finditer(_bsl_lines(text) if bsl else text):
        word = match.group()
        if word.startswith(('//', '/*', '"')):
            if word == '"':
                raise Failure('invalid_code', 'Unterminated string literal.')
            continue
        yield word.casefold(), match.start(), match.end()


def validate_code(code):
    if not isinstance(code, str) or not code.strip():
        raise Failure('invalid_code', 'code must be a nonempty string.')
    for word, start, end in tokens(code):
        if word in SETTINGS.forbidden:
            raise Failure('forbidden_code', 'This identifier is forbidden by the execution policy.',
                          identifier=code[start:end], line=_bsl_lines(code).count('\n', 0, start) + 1)


def prepare_query(query):
    if not isinstance(query, str) or not query.strip():
        raise Failure('invalid_query', 'query must be nonempty query text.')
    try:
        parsed = list(tokens(query, bsl=False))
    except Failure as exc:
        raise Failure('invalid_query', str(exc)) from None
    if not parsed:
        raise Failure('invalid_query', 'query must be nonempty query text.')
    # A batch has independent statements separated by top-level semicolons.
    # Add ALLOWED to the first SELECT of each statement, never to UNION branches
    # or nested selections. Leave strings, comments and all other syntax to 1C.
    additions = []
    statement_start, depth = True, 0
    for index, (word, start, end) in enumerate(parsed):
        if word == ';' and depth == 0:
            statement_start = True
            continue
        if statement_start:
            if word in ('выбрать', 'select'):
                following = parsed[index + 1][0] if index + 1 < len(parsed) else None
                if following not in ('разрешенные', 'allowed'):
                    additions.append((end, ' РАЗРЕШЕННЫЕ' if word == 'выбрать' else ' ALLOWED'))
            statement_start = False
        if word == '(':
            depth += 1
        elif word == ')':
            depth -= 1
    for end, addition in reversed(additions):
        query = query[:end] + addition + query[end:]
    return query


@contextmanager
def internal(client):
    token = _internal.set(client)
    try:
        yield
    finally:
        _internal.reset(token)


def protected(client, key):
    return bool(key and any(key == root or key.startswith(root + '.')
                for root in vars(client).get('_service_roots', ())))


def internal_access(client):
    return _internal.get() is client


def guard(client, method, key):
    if _internal.get() is client:
        return
    scope=tc1c.UI_COMPOSITION.get()
    if scope is not None and scope.c is client and scope.matching_commit(method,key):
        if protected(client,key):
            raise Failure('service_form_protected','Use the dedicated Testpilot processing tools to access this form.')
        # The receiver's original instance was already checked, and only
        # this matching commit is now permitted by the transport scope.
        return
    # A server may reconnect with execution disabled while a previously opened
    # service still exists. Identify its form before accepting even guessed keys.
    if key and vars(client).get('_service_guard_installed') and not protected(client, key):
        window = key.split('.', 1)[0]
        checked = vars(client).setdefault('_service_checked_windows', set())
        if window.startswith(('MainFrame[', 'SecondaryFrame[')) and window not in checked:
            with internal(client):
                reply = client.send_cmd(G.GET_CHILD_OBJECTS, window, kind='read', middle=b'\xe1' + b'\x81' * 7)
                if reply.get('ok'):
                    objects = tc1c.decode_collection(reply['raw'], window)
                    filter_objects(client, objects)
                    if any(o.get('class') == 'ManagedForm' for o in objects):
                        checked.add(window)
                else:
                    raise Failure('window_identity_unavailable', 'Could not identify the target window before accessing it.')
    if protected(client, key):
        raise Failure('service_form_protected', 'Use the dedicated Testpilot processing tools to access this form.')


def filter_objects(client, objects):
    if client is None:
        return objects
    roots = vars(client).setdefault('_service_roots', set())
    for obj in objects:
        if obj.get('class') == 'ManagedForm' and obj.get('form_name') and obj.get('key'):
            vars(client).setdefault('_service_checked_windows', set()).add(obj['key'].split('.ManagedForm[', 1)[0])
        if obj.get('form_name') in form_names() | picker_form_names() and obj.get('key'):
            roots.add(obj['key'].split('.ManagedForm[', 1)[0])
    if _internal.get() is client:
        return objects
    return [obj for obj in objects if not protected(client, obj.get('key'))]


def install(client):
    client._service_guard_installed = True
    client._command_guard = lambda method, key: guard(client, method, key)


def check_screenshot(client):
    if client is not None and (vars(client).get('_service_guard_installed') or vars(client).get('_service_roots')):
        # OS capture does not pass through send_cmd and needs its own target check.
        reply = client.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=tc1c.RES_COLLECTION)
        keys = tc1c.extract_object_keys(reply['raw']) if reply.get('ok') else []
        if not keys:
            if reply.get('ok') and tc1c.empty_object_reply(reply['raw'], G.GET_ACTIVE_WINDOW):
                return  # Native preview: the OS capture identifies this window.
            raise Failure('screenshot_target_unavailable', 'Could not identify the active window for screenshot capture.')
        guard(client, G.GET_ACTIVE_WINDOW, keys[0])


def launch_config(epf_override=None, processor_override=None, *, python_api=False):
    """Choose the configured Testpilot source: external EPF or embedded processing."""
    if not python_api and not SETTINGS.enabled:
        return None
    processor = processor_override.strip() if isinstance(processor_override, str) else processor_override
    if processor is not None and not isinstance(processor, str):
        raise Failure('invalid_code_processor', 'code_processor must be a full metadata name like Обработка.ЮТТестПилот.')
    if processor == '':
        processor = None
    epf = epf_override if epf_override is not None else ('' if processor_override is not None else SETTINGS.epf)
    if processor and epf:
        raise Failure('conflicting_code_source', 'Use either code_epf or code_processor, not both.')
    if processor:
        try:
            helper_forms, picker_forms = processor_form_names(processor)
        except ValueError as exc:
            raise Failure('invalid_code_processor', str(exc)) from None
        register_processor(processor)
        return dict(mode='processor', processor=processor, helper_forms=helper_forms, picker_forms=picker_forms)
    if not epf:
        if python_api:
            return None
        raise Failure('execution_not_configured', 'Configure the path to Testpilot.epf or code_processor before launching the client.')
    path = Path(epf).expanduser().absolute()
    if not path.is_file() or path.suffix.lower() != '.epf':
        raise Failure('execution_not_configured', 'The configured Testpilot.epf file is unavailable.')
    return dict(mode='epf', path=str(path))


def launch_path(override=None, *, python_api=False, processor=None):
    config = launch_config(override, processor, python_api=python_api)
    return config['path'] if config and config.get('mode') == 'epf' else None


def _configured_warning(message, path):
    if not isinstance(message, str):
        return False
    question = any(text in message for text in (
        'Разрешить открывать данный файл?', 'Allow opening this file?',
        'Do you want to open the file?'))
    filename = re.search(r'(?:из файла|from (?:the )?file)\s+"([^"]+)"', message, re.IGNORECASE)
    normal = lambda value: os.path.normcase(os.path.normpath(value))
    return bool(question and filename and normal(filename.group(1)) == normal(path))


def _address(obj):
    return {k: obj[k] for k in ('key', 'handle')}


def _checked(result):
    if not result.get('ok'):
        raise Failure(result.get('code', 'helper_operation_failed'), result.get('error', 'The helper operation failed.'))
    return result


def _read(R, obj):
    text = _checked(R.tc_get_data_presentation(**_address(obj))).get('presentation')
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        raise Failure('helper_protocol_error', 'The helper did not return a valid JSON response.') from None
    if not isinstance(result, dict) or type(result.get('protocol')) is not int or result.get('protocol') != PROTOCOL:
        raise Failure('helper_version_mismatch', 'Use the Testpilot.epf distributed with this server.')
    if type(result.get('ok')) is not bool or not isinstance(result.get('request_id'), str):
        raise Failure('helper_protocol_error', 'The helper returned an invalid result envelope.')
    return result


_UNCHECKED = object()


@contextmanager
def _service_cache_lock(client):
    from _diagnostic_reads import CURRENT, acquire
    reader=CURRENT.get()
    lock=_html_response._lock(client)
    if reader is None or reader.c is not client:
        with lock:
            yield
        return
    acquire(lock,reader.deadline)
    try:
        yield
    finally:
        lock.release()


def _check_discovery(client, stamp, expected=_UNCHECKED):
    if not _same_transport(client,stamp) or (expected is not _UNCHECKED and
            vars(client).get('_testpilot_service') is not expected):
        raise HtmlTransportChanged('html_field_unavailable','The connection changed during helper discovery.')


def observe_service(R, client, objects, *, transport=None):
    """Reconcile the cached helper with one complete, unfiltered application tree."""
    stamp = _html_response.transport_stamp(client) if transport is None else transport
    forms = [o for o in objects if o.get('form_name') in form_names()]
    with _service_cache_lock(client):
        _check_discovery(client,stamp)
        cached = vars(client).get('_testpilot_service')
        if cached:
            key = cached['form']['key']
            if len(forms) == 1 and forms[0]['key'] == key and forms[0].get('handle') == cached['form'].get('handle'):
                return
            pending = vars(client).get('_service_pending')
            if pending:
                pending.setdefault('service_form_key', key)
            _invalidate_html_helper_locked(client,drop_pending=False)
    if len(forms) == 1:
        try:
            discover(R, client, objects=objects, expected_transport=stamp)
        except Failure:
            pass  # An incompatible service form does not prevent ordinary searches.


def discover(R, client, *, startup=False, objects=None, expected_transport=None):
    from _html_context_snapshots import bound_transport
    with bound_transport(client):
        transport=_html_response.transport_stamp(client)
        if expected_transport is not None:
            _check_discovery(client,expected_transport)
        return _discover(R,client,transport,startup=startup,objects=objects)


def _discover(R, client, transport, *, startup=False, objects=None):
    previous=vars(client).get('_testpilot_service')
    with internal(client):
        if objects is None:
            objects = R._search_objects(client, R._APPLICATION_ROOT)
        # A reply from an old transport must not alter the replacement's cache.
        with _service_cache_lock(client):
            _check_discovery(client,transport,previous)
            filter_objects(client, objects)
        if startup:
            active = R._window(client)
            active_forms = [o for o in objects if o.get('class') == 'ManagedForm'
                            and o.get('key', '').startswith((active.get('key') or '\0') + '.')]
            for form in active_forms:
                if form.get('form_name') in ('ОбщаяФорма.ПодключениеИнтернетПоддержки',
                                             'CommonForm.ПодключениеИнтернетПоддержки'):
                    _checked(R.tc_close_window(key=active['key']))
                    return None, []
                if form.get('form_name') in _STARTUP_MESSAGE_FORMS:
                    # Read the startup question before trying fields behind its modal window.
                    return None, objects
        forms = [o for o in objects if o.get('form_name') in form_names()]
        if not forms:
            with _service_cache_lock(client):
                _check_discovery(client,transport,previous)
                if previous is not None:
                    _invalidate_html_helper_locked(client,drop_pending=False)
            return None, objects
        if len(forms) != 1:
            raise Failure('helper_ambiguous', 'More than one Testpilot service form is open.')
        form = forms[0]
        fields = {o.get('name'): o for o in objects if o.get('key', '').startswith(form['key'] + '.')}
        names = ('ClientRequest', 'ClientResult', 'RunClient', 'ServerRequest', 'ServerResult', 'RunServer')
        if any(name not in fields for name in names):
            raise Failure('helper_version_mismatch', 'The Testpilot service form has an incompatible structure.')
        for name in ('ClientResult', 'ServerResult'):
            _read(R, fields[name])
        service = dict(form=form, fields=fields, capabilities=[], functions=[])
        if 'ServiceInfo' in fields:
            from _service_metadata import validate_registry
            info = _read(R, fields['ServiceInfo'])
            if not info['ok']:
                raise Failure('invalid_function_registry', info.get('error', 'Invalid custom BSL function registry.'))
            capabilities = info.get('capabilities', [])
            if not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
                raise Failure('helper_protocol_error', 'The helper returned invalid capabilities.')
            service['capabilities'] = capabilities
            from _html_context_snapshots import _instance
            instance = _instance(info)
            if 'html_context_snapshots' in capabilities and instance is None:
                raise Failure('helper_protocol_error', 'The helper returned no HTML instance identifier.')
            if instance is not None:
                # Diagnostics may use a helper which reports its identity but
                # does not implement the newer identity echo in DOM responses.
                service['html_instance'] = instance
            if _html_response.CAPABILITY in capabilities:
                service['_html_paging_transport'] = transport
            service['separators'] = info.get('separators')
            service['language'] = info.get('language')
            service['locale'] = info.get('locale')
            service['system_language'] = info.get('system_language')
            service['date_sample'] = info.get('date_sample')
            service['functions'] = validate_registry(info.get('functions', []))
        with _service_cache_lock(client):
            _check_discovery(client,transport,previous)
            if previous is not None and (previous.get('html_instance') != service.get('html_instance')
                    or previous['form']['key'] != service['form']['key']
                    or previous['form'].get('handle') != service['form'].get('handle')):
                _invalidate_html_helper_locked(client)
            pending=vars(client).get('_service_pending') or {}
            if pending.get('mode')=='html_dom' and (
                    pending.get('service_form_key',service['form']['key'])!=service['form']['key']
                    or _pending_helper_instance(pending)!=service.get('html_instance')):
                client._service_pending=None
            previous_request = vars(client).get('_service_pending')
            if replaced_export_origin(client, service, previous_request):
                client._service_pending = None
            client._testpilot_service = service
            client._html_service_seen = True
        return service, objects


def _invalidate_html_helper_locked(client, *, drop_pending=True):
    from _html_context_snapshots import invalidate
    from _diagnostic_reads import drop_transport
    invalidate(client, service=True)
    drop_transport(client)
    vars(client).pop('_html_response_refs', None)
    previous = vars(client).get('_service_pending')
    if drop_pending and previous and previous.get('mode') == 'html_dom':
        client._service_pending = None


def _invalidate_html_helper(client, *, stamp, expected):
    with _service_cache_lock(client):
        _check_discovery(client,stamp,expected)
        _invalidate_html_helper_locked(client)


def _pending_helper_instance(pending):
    """ServiceInfo identity is independent of the negotiated DOM result echo."""
    witness = pending.get('_html_origin')
    if pending.get('strict_receipt') and isinstance(witness, tuple) and len(witness) == 4:
        return witness[1]
    return pending.get('_service_instance', pending.get('_helper_instance'))


def refresh_html_service(R, client, *, rediscover=True):
    """Read the actual ServiceInfo of a cached helper without moving the work window."""
    from _html_context_snapshots import bound_transport
    with bound_transport(client):
        stamp=_html_response.transport_stamp(client)
        cached = vars(client).get('_testpilot_service')
        if not cached or 'ServiceInfo' not in cached.get('fields', {}):
            if rediscover:
                return discover(R, client, expected_transport=stamp)[0]
            raise Failure('execution_pending','The previous helper instance cannot be confirmed. Retrieve its result again.')
        try:
            with internal(client):
                info = _read(R, cached['fields']['ServiceInfo'])
            capabilities = info.get('capabilities', [])
            if not info['ok'] or not isinstance(capabilities, list) or any(not isinstance(item, str) for item in capabilities):
                raise Failure('helper_protocol_error', 'Invalid helper capabilities.')
        except (Failure, tc1c.OperationError):
            # A read refusal is not evidence that the helper was replaced.
            # In particular do not forget an uncertain, already sent action.
            with _service_cache_lock(client):
                _check_discovery(client,stamp,cached)
            if rediscover:
                return discover(R,client,expected_transport=stamp)[0]
            pending=vars(client).get('_service_pending') or {}
            raise Failure('execution_pending','The previous helper instance cannot be confirmed. Retrieve its result again.',
                          request_id=pending.get('request_id')) from None
        from _html_context_snapshots import _instance
        if (_instance(info) != cached.get('html_instance')
                or set(capabilities) != set(cached.get('capabilities', ()))):
            _invalidate_html_helper(client,stamp=stamp,expected=cached)
            return discover(R, client,expected_transport=stamp)[0] if rediscover else None
        with _service_cache_lock(client):
            _check_discovery(client,stamp,cached)
        return cached


def prepare(R, client, path, deadline):
    """Only startup may approve the exact configured file; never an arbitrary dialog."""
    old_deadline = getattr(client, '_io_deadline', None)
    client._io_deadline = deadline
    last_error = None
    try:
        while time.monotonic() < deadline:
            with internal(client):
                try:
                    service, objects = discover(R, client, startup=True)
                except Failure as exc:
                    if exc.result['code'] not in ('target_not_interactive', 'invalid_element_state', 'client_busy', 'target_unavailable'):
                        raise
                    last_error = exc.result
                    time.sleep(min(.2, max(0, deadline - time.monotonic())))
                    continue
                except (RuntimeError, TimeoutError) as exc:
                    last_error = {'error': str(exc)}
                    time.sleep(min(.2, max(0, deadline - time.monotonic())))
                    continue
                if service:
                    active = R._window(client)
                    if active.get('key') and not protected(client, active['key']):
                        return
                    work = [o for o in objects if o.get('class') in ('ManagedForm', 'MainFrame')
                            and not protected(client, o.get('key'))]
                    if not work:
                        raise Failure('helper_startup_blocked', 'No application window is available outside the service form.')
                    if work:
                        target = next((o for o in work if o.get('class') == 'ManagedForm'), work[0])
                        try:
                            for kind in ('action', 'commit'):
                                _checked(client.send_cmd(G.ACTIVATE, target['key'], kind=kind,
                                                        handle=target.get('handle') if target.get('class') == 'ManagedForm' else None))
                        except tc1c.OperationError as exc:
                            if exc.status not in (7, 9, 11, 15):
                                raise
                            time.sleep(min(.2, max(0, deadline - time.monotonic())))
                            continue
                        active = R._window(client)
                        if not active.get('key'):
                            time.sleep(min(.2, max(0, deadline - time.monotonic())))
                            continue
                        if active.get('key') and protected(client, active['key']):
                            # An empty main window can accept navigation without becoming active.
                            # Ordinary navigation resolves it separately; the helper stays protected.
                            if not any(o.get('class') == 'MainFrame' for o in work):
                                raise Failure('helper_startup_blocked', 'Could not activate a work window.')
                    return
                for form in [o for o in objects if o.get('form_name') in _STARTUP_MESSAGE_FORMS]:
                    children = [o for o in objects if o.get('key', '').startswith(form['key'] + '.')]
                    message = next((o.get('title', '') for o in children if o.get('name') == 'Message'), '')
                    if _configured_warning(message, path):
                        yes = [o for o in children if o.get('class') == 'Button' and o.get('title') in ('Да', 'Yes')]
                        if len(yes) == 1:
                            _checked(R.tc_click(**_address(yes[0])))
                            break
                    if message:
                        raise Failure('helper_startup_blocked', 'A startup dialog requires attention.', dialog=message)
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
        raise Failure('helper_not_ready', 'Testpilot.epf did not become ready before the startup deadline. Check external-processing permissions and startup dialogs.',
                      **({'last_error': last_error} if last_error else {}))
    finally:
        client._io_deadline = old_deadline


def _activate_work_window(R, client, objects, processor, deadline):
    active = R._window(client)
    if active.get('key') and not protected(client, active['key']):
        return
    work = [o for o in objects if o.get('class') in ('ManagedForm', 'MainFrame')
            and not protected(client, o.get('key'))]
    if not work:
        raise Failure('helper_startup_blocked',
                      f'No application window is available outside the TestPilot Helper form (marker /CTestPilot, code_processor={processor}).')
    target = next((o for o in work if o.get('class') == 'ManagedForm'), work[0])
    while time.monotonic() < deadline:
        try:
            for kind in ('action', 'commit'):
                _checked(client.send_cmd(G.ACTIVATE, target['key'], kind=kind,
                                        handle=target.get('handle') if target.get('class') == 'ManagedForm' else None))
        except tc1c.OperationError as exc:
            if exc.status not in (7, 9, 11, 15):
                raise
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
            continue
        active = R._window(client)
        if not active.get('key'):
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
            continue
        if active.get('key') and protected(client, active['key']):
            if not any(o.get('class') == 'MainFrame' for o in work):
                raise Failure('helper_startup_blocked',
                              'Could not activate a work window outside the TestPilot Helper form (marker /CTestPilot).')
        return
    raise Failure('helper_startup_blocked',
                  'Could not activate a work window outside the TestPilot Helper form (marker /CTestPilot).')


def prepare_processor(R, client, processor, deadline):
    """Wait for the Helper form opened by the extension and expose a work window."""
    old_deadline = getattr(client, '_io_deadline', None)
    client._io_deadline = deadline
    last_error = None
    try:
        while time.monotonic() < deadline:
            with internal(client):
                try:
                    service, objects = discover(R, client, startup=True)
                except Failure as exc:
                    if exc.result['code'] not in ('target_not_interactive', 'invalid_element_state', 'client_busy', 'target_unavailable'):
                        raise
                    last_error = exc.result
                    time.sleep(min(.2, max(0, deadline - time.monotonic())))
                    continue
                except (RuntimeError, TimeoutError) as exc:
                    last_error = {'error': str(exc)}
                    time.sleep(min(.2, max(0, deadline - time.monotonic())))
                    continue
                if service:
                    _activate_work_window(R, client, objects, processor, deadline)
                    return
            time.sleep(min(.2, max(0, deadline - time.monotonic())))
        raise Failure('helper_not_ready',
                      'The embedded TestPilot Helper form did not become ready before the startup deadline. '
                      'Check that the yaxunit extension with subsystem TestPilot is installed and the client was launched with /CTestPilot.',
                      **({'last_error': last_error} if last_error else {}))
    finally:
        client._io_deadline = old_deadline


def _remember_action_reply(pending, key, raw):
    status = tc1c.decode_operation_status(raw, G.CLICK)
    if status == 0:
        reply = {'ok': True}
    elif status is not None:
        reply = tc1c.OperationError(status, key).result()
    else:
        reply = dict(ok=False, code='helper_protocol_error', error='Could not confirm the delayed execution command.')
    pending['action_reply'] = reply


def _finish_pending(client, pending, response, *, synchronous=False):
    client._service_pending = None
    if pending.get('file_request'):
        from _html_file_picker import settle_receipt
        settle_receipt(client, pending, response)
    elif pending.get('point_request'):
        from _html_point import settle_receipt
        settle_receipt(client, pending, response)
    elif 'html_transfer' in pending:
        from _html_documents import settle_transfer
        settle_transfer(client, pending, response)
    elif 'html_target' in pending:
        receipts = vars(client).setdefault('_html_receipts', {})
        provenance = vars(client).get('_html_pending_stamp')
        stamp = provenance[1] if provenance and provenance[0] == pending['request_id'] else None
        if provenance and provenance[0] == pending['request_id']:
            vars(client).pop('_html_pending_stamp', None)
        if synchronous and pending.get('strict_receipt'):
            from _html_dom import ready_refusal
            if ready_refusal(response, pending['html_target'], request_id=pending['request_id']) is not None:
                # A delivered readiness probe never executed the requested event.
                # It is not a public receipt and must not evict real action results.
                return
        receipts[pending['request_id']] = (pending['html_target'], response, stamp)
        if len(receipts) > 16:
            del receipts[next(iter(receipts))]


def _take_html_observation(response, target):
    """Do not erase contradictory evidence before validating a ready refusal."""
    inner = response.get('result')
    if not isinstance(inner, dict):
        return False, None
    if (target.get('ready_ms') is not None
            and inner.get('code') in ('html_target_not_ready', 'html_ready_timeout')):
        from _html_dom import ready_refusal
        if ready_refusal(response, target) is None:
            # Keep the original invalid reply for unpack()/receipt validation.
            # It is neither a successful probe nor a document observation.
            return False, None
    observed = '_snapshot_document' in inner
    return observed, inner.pop('_snapshot_document', None)


def _abandon_uncommitted_html(R, client, service, previous):
    """Settle a new-mode request whose commit was never sent, without a UI action."""
    if not _html_response.origin_current(client, previous.get('_html_origin')):
        raise Failure('html_helper_changed', 'The previous HTML request belongs to a different helper instance.')
    if vars(client).get('_pending'):
        client._resync()
    if previous.get('action_pending'):
        reply = previous.get('action_reply')
        if reply is None or reply.get('code') == 'helper_protocol_error':
            raise Failure('execution_pending', 'The previous execution command has not been confirmed.',
                          request_id=previous['request_id'])
    response = _read(R, service['fields'][previous['field']])
    if not _html_response.origin_current(client, previous.get('_html_origin')):
        raise Failure('html_helper_changed', 'The previous HTML request belongs to a different helper instance.')
    if response.get('request_id') == previous['request_id']:
        # Never discard an actual result, even if a platform unexpectedly ran
        # the handler before the commit. It still has to match its origin.
        if previous.get('_helper_instance') is not None and response.get('ok') and (
                not isinstance(response.get('result'), dict)
                or response['result'].get('helper_instance') != previous['_helper_instance']):
            raise Failure('html_helper_changed', 'The previous HTML result belongs to a different helper instance.')
    else:
        response = dict(ok=False, code='html_action_not_committed',
                        error='The HTML request expired before its commit was sent.',
                        request_id=previous['request_id'], stage='commit', commit_sent=False,
                        not_dispatched=True, may_be_running=False)
    response.pop('protocol', None)
    _take_html_observation(response, previous.get('html_target') or {})
    _finish_pending(client, previous, response)
    return response


def read_html_desktop_result(R, client, request_id):
    """Read an already sent transaction; this path never sends a commit."""
    from _html_dom import unpack

    pending = vars(client).get('_service_pending') or {}
    helper = vars(client).get('_testpilot_service')
    sent = pending.get('file_commit_sent') or pending.get('point_commit_sent')
    form_key = pending.get('service_form_key')
    if (pending.get('request_id') != request_id or not sent or not helper
            or form_key is not None and form_key != helper['form']['key']):
        return None
    if pending.get('_transport_stamp') is not None and not _same_transport(client, pending['_transport_stamp']):
        return None
    if pending.get('_helper_instance') is not None and helper.get('html_instance') != pending['_helper_instance']:
        return None
    with internal(client):
        response = _read(R, helper['fields'][pending['field']])
    if response.get('request_id') != request_id:
        return None
    _finish_pending(client, pending, response)
    return unpack(response, pending['html_target'])


def execute(R, client, *, mode, **options):
    from _html_context_snapshots import bound_transport
    if mode == 'html_dom' or (vars(client).get('_service_pending') or {}).get('mode') == 'html_dom':
        with bound_transport(client):
            return _execute(R, client, mode=mode, **options)
    return _execute(R, client, mode=mode, **options)


FORM_PROPERTY_READ = 'form_property_read'


def form_property_origin(client, service):
    form = (service or {}).get('form') or {}
    if not form.get('key') or not form.get('handle'):
        return None
    return (form.get('key'), form.get('handle'), _html_response.transport_stamp(client),
            service.get('html_instance'))


def replaced_export_origin(client, service, pending):
    if not pending or not pending.get('export_private'):
        return False
    old = pending.get('_export_origin')
    new = form_property_origin(client, service)
    if old is None or new is None:
        return False
    # Do not confuse failed discovery with replacement. A freshly read unique
    # service form, or a different confirmed instance, is positive evidence.
    return (old[2] != new[2] or old[:2] != new[:2] or
            old[3] is not None and new[3] is not None and old[3] != new[3])


def owns_export_pending(client, service, pending):
    origin = form_property_origin(client, service)
    return bool(pending and pending.get('export_private') and origin is not None
                and pending.get('_export_origin') == origin and _same_transport(client, origin[2]))


def owns_form_property_pending(client, service, pending):
    origin = form_property_origin(client, service)
    return (pending.get('mode') == 'form_details' and pending.get('purpose') == FORM_PROPERTY_READ
            and bool(pending.get('request_id'))
            and origin is not None and pending.get('_property_origin') == origin
            and _same_transport(client, origin[2]))


def _confirm_property_pending(R, client, pending, *, live=False):
    """Never resume a staged property request against a replacement helper."""
    service = vars(client).get('_testpilot_service')
    def same():
        return (vars(client).get('_service_pending') is pending
                and vars(client).get('_testpilot_service') is service
                and owns_form_property_pending(client, service, pending))
    def refuse():
        raise Failure('execution_pending', 'The previous form-property request belongs to a different helper or connection.',
                      request_id=pending['request_id'])
    if not same():
        refuse()
    if live:
        key, handle, _, instance = pending['_property_origin']
        observed = R._ref_live_object(client, key)
        if (not observed or observed.get('key') != key or observed.get('handle') != handle
                or observed.get('class') != 'ManagedForm' or not same()):
            refuse()
        if instance is not None and (refresh_html_service(R, client, rediscover=False) is not service or not same()):
            refuse()
    return service


def _execute(R, client, *, mode, context, code=None, query=None, parameters=None, limit=100, timeout=180,
            check_permissions=True, options=None, name=None, page_coordinates=False,
            strict_receipt=False, ready_deadline=None, purpose=None, cancel_event=None):
    from _diagnostic_reads import CURRENT as diagnostic_reader, PURPOSE as diagnostic_purpose
    if mode in ('event_log', 'report_job'):
        reader = diagnostic_reader.get()
        if (purpose != diagnostic_purpose or check_permissions or reader is None or reader.c is not client
                or context != ('server' if mode == 'event_log' else 'client')
                or not isinstance(options, dict)):
            raise Failure('invalid_execution_mode', 'This mode is reserved for diagnostic reads.')
        return reader.private_read(mode, options, timeout)
    if (vars(client).get('_service_pending') or {}).get('purpose') == diagnostic_purpose:
        raise Failure('execution_pending', 'Recover the previous private diagnostic request before executing another helper operation.')
    permitted = {'code': SETTINGS.code, 'query': SETTINGS.query,
                 'metadata': SETTINGS.metadata_enabled, 'function': SETTINGS.functions,
                 'form_context': False, 'form_details': False, 'html_dom': False, 'export_file': False}
    if mode not in permitted:
        raise Failure('invalid_execution_mode', 'Unknown execution mode.')
    if purpose is not None and (purpose != FORM_PROPERTY_READ or mode != 'form_details'
                                or check_permissions or (options or {}).get('row_identity')):
        raise Failure('invalid_execution_mode', 'Invalid internal form-property request.')
    if check_permissions and not permitted[mode]:
        raise Failure('execution_disabled', 'This execution mode is disabled in the server settings.')
    recording_row_probe = (mode == 'form_details' and not check_permissions and options
                           and options.get('row_identity') is True and
                           (R._state.get('rec_mode') == 'synth' or R._state.get('rec_native_stopped')
                            or R._state.get('rec_paused_track') is not None))
    if R._state.get('rec_active') is True and not recording_row_probe:
        raise Failure('execution_not_recordable', 'Finish XML scenario recording before using the Testpilot processing. Use Python tests for these calls.')
    if context not in ('client', 'server'):
        raise Failure('invalid_context', 'context must be client or server.')
    if mode in ('form_context', 'form_details', 'html_dom', 'export_file') and context != 'client':
        raise Failure('invalid_context', 'Form properties are read in the client context.')
    if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
        raise Failure('invalid_timeout', 'timeout must be greater than zero and at most 3600 seconds.')
    if mode == 'code':
        validate_code(code)
    elif mode == 'query':
        if type(limit) is not int or not 1 <= limit <= 500:
            raise Failure('invalid_limit', 'limit must be an integer from 1 to 500.')
        query = prepare_query(query)
    if parameters is not None and not isinstance(parameters, dict):
        raise Failure('invalid_parameters', 'parameters must be a JSON object.')
    request_id = uuid.uuid4().hex
    transport = _html_response.transport_stamp(client) if mode == 'html_dom' else None
    html_action = options.get('action') if mode == 'html_dom' else None
    strict_receipt = bool(strict_receipt and html_action in ('click', 'set', 'focus'))
    file_action = html_action in ('file_stage', 'file_apply')
    point_action = html_action == 'point_apply'
    lease_holder = {'file_stage': 'file_lease', 'file_apply': 'file_lease',
                    'visual_begin': 'visual_file_lease', 'point_apply': 'point_lease'}.get(html_action)
    request = dict(protocol=PROTOCOL, request_id=request_id, mode=mode, context=context,
                   code=code, query=query, parameters=parameters or {}, limit=limit)
    if mode in ('metadata', 'form_context', 'form_details', 'html_dom', 'export_file'):
        request['options'] = options
    if mode == 'function':
        request['name'] = name
    try:
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        raise Failure('invalid_parameters', 'Use JSON values and documented typed date/reference values.') from None
    old_deadline = getattr(client, '_io_deadline', None)
    old_track = getattr(client, '_track', None)
    old_max = getattr(client, '_max_action_time', None)
    old_resync = vars(client).get('RESYNC_TIMEOUT')
    client.RESYNC_TIMEOUT = timeout
    # A DOM read has an absolute deadline of its own. Do not let the
    # implicit socket timeout shorten it; retain an explicitly set action limit.
    bounded_html_read = html_action in ('context', 'page', 'file_selection') and old_max is None
    client._max_action_time = old_max if mode == 'html_dom' and not bounded_html_read else 0
    client._io_deadline = time.monotonic() + timeout
    if (mode in ('html_dom', 'export_file') or purpose == FORM_PROPERTY_READ) and old_deadline is not None:
        client._io_deadline = min(client._io_deadline, old_deadline)

    def admit():
        if mode == 'export_file' and cancel_event is not None and cancel_event.is_set():
            raise Failure('export_delivery_changed', 'The export request was cancelled.')
        if ready_deadline is not None and time.monotonic() >= ready_deadline:
            raise Failure('html_ready_timeout', 'The HTML target readiness deadline expired before dispatch.')
    try:
        with internal(client):
            admit()
            previous = vars(client).get('_service_pending')
            if mode == 'export_file' and previous:
                raise Failure('execution_pending', 'The helper has an unresolved request; no export command was sent.')
            if previous and previous.get('purpose') == FORM_PROPERTY_READ:
                if R._state.get('rec_active') is True:
                    raise Failure('execution_not_recordable', 'Finish XML scenario recording before recovering form properties.')
                _confirm_property_pending(R, client, previous)
            service = vars(client).get('_testpilot_service')
            if service is None:
                service, _ = discover(R, client)
            if service is None:
                raise Failure('helper_not_ready', 'Launch the client with the configured Testpilot processing enabled.')
            previous = vars(client).get('_service_pending')
            if mode == 'export_file' and previous:
                raise Failure('execution_pending', 'The helper has an unresolved request; no export command was sent.')
            property_pending = previous and previous.get('purpose') == FORM_PROPERTY_READ
            if property_pending:
                _confirm_property_pending(R, client, previous)
            if (previous and purpose == FORM_PROPERTY_READ
                    and not owns_form_property_pending(client, service, previous)):
                raise Failure('execution_pending', 'Read the pending execution result before requesting form details.')
            if previous and previous.get('mode') == 'html_dom' and previous.get('_transport_stamp') is not None:
                if not _same_transport(client, previous['_transport_stamp']):
                    client._service_pending = None
                    previous = None
                elif 'ServiceInfo' in service.get('fields', {}) or _pending_helper_instance(previous) is not None:
                    service = refresh_html_service(R, client, rediscover=False)
                    if not service or service.get('html_instance') != _pending_helper_instance(previous):
                        raise Failure('html_helper_changed', 'The previous HTML request belongs to a different helper instance.')
            if replaced_export_origin(client, service, previous):
                client._service_pending = None
                previous = None
            if previous and previous.get('export_private'):
                if (not owns_export_pending(client, service, previous)
                        or refresh_html_service(R, client, rediscover=False) is not service):
                    raise Failure('execution_pending', 'The previous private export request belongs to a different helper.')
                if previous.get('commit_pending') or previous.get('action_pending'):
                    # No replay of an uncommitted private request after its lease deadline.
                    if vars(client).get('_pending'):
                        client._resync()
                    _finish_pending(client, previous, {})
                    return dict(ok=False, code='previous_execution_completed',
                                error='The previous private export request was abandoned. No new request was executed.')
            if previous:
                if 'service_form_key' in previous and previous['service_form_key'] != service['form']['key']:
                    raise Failure('execution_pending', 'The previous request belongs to a closed helper form. '
                                  'Check its outcome before reconnecting.', request_id=previous['request_id'])
                if previous.get('strict_receipt') and not _html_response.origin_current(client, previous.get('_html_origin')):
                    raise Failure('html_helper_changed', 'The previous HTML request belongs to a different helper instance.')
                if previous.get('strict_receipt') and previous.get('commit_state') == 'unsent':
                    response = _abandon_uncommitted_html(R, client, service, previous)
                    return dict(ok=False, code='previous_execution_completed',
                                error='The previous execution completed. No new request was executed.',
                                previous_result={k: response[k] for k in ('ok', 'request_id', 'code') if k in response})
                if previous.get('action_pending'):
                    client._resync()
                    if property_pending:
                        _confirm_property_pending(R, client, previous)
                    reply = previous.get('action_reply')
                    if reply is None:
                        raise Failure('execution_pending', 'The previous execution command has not been confirmed.')
                    if not reply.get('ok'):
                        if reply.get('code') != 'helper_protocol_error':
                            _finish_pending(client, previous, reply)
                        _checked(reply)
                    previous.pop('action_pending')
                    previous.pop('action_reply')
                commit = previous.get('commit_pending')
                if commit:
                    if previous.get('strict_receipt'):
                        raise Failure('execution_pending', 'The previous HTML commit cannot be sent during recovery.',
                                      request_id=previous['request_id'])
                    # An intervening UI command may still owe a reply. Drain it while
                    # the unsent commit remains recorded, including on resync failure.
                    if vars(client).get('_pending'):
                        client._resync()
                    if property_pending:
                        service = _confirm_property_pending(R, client, previous, live=True)
                    # Only retry a frame proven not to have reached the socket.
                    # Once sent, even a receive timeout must never repeat this commit.
                    button = service['fields'][commit]
                    if previous.get('_transport_stamp') is not None and not _same_transport(client, previous['_transport_stamp']):
                        raise HtmlTransportChanged('html_field_unavailable', 'The previous HTML request belongs to a closed connection.')
                    previous.pop('commit_pending')
                    try:
                        _checked(client.send_cmd(G.CLICK, button['key'], kind='commit', handle=button['handle']))
                    except tc1c.CommandNotSentTimeout:
                        previous['commit_pending'] = commit
                        raise
                if property_pending:
                    service = _confirm_property_pending(R, client, previous, live=not commit)
                response = _read(R, service['fields'][previous['field']])
                if property_pending:
                    _confirm_property_pending(R, client, previous)
                if response.get('request_id') != previous['request_id']:
                    details = ({'request_id': previous['request_id']}
                               if previous.get('html_private') or previous.get('export_private') or previous.get('purpose') == FORM_PROPERTY_READ else previous)
                    raise Failure('execution_pending', 'The previous execution has no matching result yet.', **details)
                if previous.get('_helper_instance') is not None and response.get('ok') and (
                        not isinstance(response.get('result'),dict) or response['result'].get('helper_instance') != previous['_helper_instance']):
                    _invalidate_html_helper(client,stamp=previous['_transport_stamp'],expected=service)
                    raise Failure('html_helper_changed','The previous HTML result belongs to a different helper instance.')
                if previous.get('mode')=='html_dom' and isinstance(response.get('result'),dict):
                    # A recovered receipt is not a fresh document observation.
                    _take_html_observation(response, previous.get('html_target') or {})
                _finish_pending(client, previous, response)
                return dict(ok=False, code='previous_execution_completed',
                            error='The previous execution completed. No new request was executed.', previous_result=({k: response[k] for k in ('ok', 'request_id', 'code') if k in response}
                                             if previous.get('html_private') or previous.get('export_private') or property_pending else response))
            if mode == 'html_dom' and options.get('action') == 'receipt':
                raise Failure('request_unavailable', 'No previous HTML request is pending.')
            if mode in ('metadata', 'function', 'form_context', 'form_details', 'html_dom', 'export_file'):
                from _service_metadata import function_arguments
                capability = {'metadata': 'metadata', 'function': 'custom_functions',
                              'form_context': 'form_context', 'form_details': 'form_details', 'html_dom': 'html_dom', 'export_file': 'spreadsheet_export_files'}[mode]
                if mode == 'metadata' and options and options.get('format') == 'tester':
                    capability = 'tester_metadata'
                if mode == 'html_dom':
                    from _html_dom import FEATURES, required_features
                    available = set(service.get('capabilities', ()))
                    missing = required_features(options) - available
                    if missing == {'html_submit'} and 'html_enter' in available:
                        raise Failure('html_submit_unsupported', 'Form submission is unavailable on this client build.')
                    if missing:
                        raise Failure('helper_version_mismatch', 'The connected helper lacks the requested HTML operation.')
                    if ('html_context_snapshots' in available or options.get('helper_instance') is not None) and (
                            options.get('helper_instance') != service.get('html_instance') or options.get('helper_instance') is None):
                        raise Failure('html_helper_changed', 'The HTML helper instance changed. Read the field again.')
                    if FEATURES & available:
                        request['options'] = dict(options, contract=2)
                        if 'html_typed_controls' in available:
                            request['options']['typed'] = True
                        if 'html_snapshot_storage' in available:
                            request['options']['snapshot_observation'] = True
                        payload = json.dumps(request, ensure_ascii=False, allow_nan=False)
                    if (page_coordinates and html_action == 'context' and _html_response.CAPABILITY in available
                            and service.get('_html_paging_transport') == transport
                            and _html_response.transport_live(client, transport)):
                        request['options'] = dict(request['options'], page_coordinates=True)
                        payload = json.dumps(request, ensure_ascii=False, allow_nan=False)
                        _html_response.confirm_coordinates(client)
                if capability not in service.get('capabilities', []):
                    raise Failure('helper_version_mismatch', 'Rebuild or update Testpilot.epf to use this operation.')
                if mode == 'function':
                    definition, arguments = function_arguments(service['functions'], name, parameters)
                    context = definition['context']
                    request.update(context=context, parameters=arguments)
                    payload = json.dumps(request, ensure_ascii=False, allow_nan=False)
            prefix = 'Client' if context == 'client' else 'Server'
            fields = service['fields']
            export_origin = form_property_origin(client, service) if mode == 'export_file' else None
            if mode == 'export_file' and (export_origin is None or options.get('helper_instance') != service.get('html_instance')
                    or refresh_html_service(R, client, rediscover=False) is not service):
                raise Failure('helper_not_ready', 'The spreadsheet-export helper changed.')
            property_origin = form_property_origin(client, service) if purpose == FORM_PROPERTY_READ else None
            if purpose == FORM_PROPERTY_READ and property_origin is None:
                raise Failure('helper_not_ready', 'The form-property helper could not be identified.')
            client._track = None
            if mode == 'html_dom':
                from _html_context_snapshots import transport_valid
                if not transport_valid(client) or (options.get('helper_instance') is not None and (
                        options.get('session') != vars(client).get('_html_namespace')
                        or vars(client).get('_testpilot_service') is not service)):
                    raise HtmlTransportChanged('html_field_unavailable', 'The HTML connection changed while addressing the field.')
            if mode == 'html_dom' and not _html_response.alias_transport_valid(client):
                raise HtmlTransportChanged('html_item_stale', 'The HTML reference expired. Read the field again.')
            if mode == 'html_dom' and page_coordinates and (not _html_response.page_transport_valid(client)
                    or (request['options'].get('page_coordinates') and (
                        not _html_response.transport_live(client, transport)
                        or vars(client).get('_testpilot_service') is not service))):
                raise HtmlTransportChanged('cursor_unavailable' if options.get('cursor') else 'html_field_unavailable',
                                           'The connection changed while reading the HTML field. Read the field again.')
            admit()
            if ready_deadline is not None:
                request['options'] = dict(request['options'], ready_ms=max(1, int(1000 * (ready_deadline - time.monotonic()))))
                payload = json.dumps(request, ensure_ascii=False, allow_nan=False)
            _checked(R.tc_input_html(**_address(fields[prefix + 'Request']),
                                    html='<pre>' + html.escape(payload) + '</pre>'))
            if purpose == FORM_PROPERTY_READ and (
                    property_origin != form_property_origin(client, vars(client).get('_testpilot_service'))
                    or not _same_transport(client, property_origin[2])):
                raise Failure('helper_not_ready', 'The form-property helper changed before execution.')
            client._service_pending = dict(request_id=request_id, field=prefix + 'Result', mode=mode)
            if mode == 'export_file':
                client._service_pending.update(export_private=True, _export_origin=export_origin,
                                               service_form_key=service['form']['key'])
            property_record = None
            if purpose == FORM_PROPERTY_READ:
                property_record = client._service_pending
                property_record.update(purpose=purpose,
                    _property_origin=property_origin)
            if mode == 'html_dom':
                client._service_pending['html_private'] = True
                client._service_pending['_transport_stamp'] = transport
                client._service_pending['_helper_instance'] = options.get('helper_instance')
                client._service_pending['_service_instance'] = service.get('html_instance')
                if service.get('form', {}).get('key'):
                    client._service_pending['service_form_key'] = service['form']['key']
            if mode == 'html_dom' and (file_action or point_action or options['action'] in ('click', 'set', 'focus')):
                client._service_pending['html_action'] = options['action']
                client._service_pending['html_target'] = {k: options[k] for k in ('form_id', 'field', 'action', 'after_input', 'session', 'native_key', 'native_handle', 'helper_instance') if k in options}
                if not file_action and not point_action:
                    client._html_pending_stamp = request_id, transport
                if strict_receipt:
                    pending = client._service_pending
                    witness = _html_response.origin(client)
                    pending.update(strict_receipt=True, commit_state='unsent', _html_origin=witness)
                    pending['html_target'].update(strict_receipt=True, _html_origin=witness)
                    pending['html_target'].update({k: request['options'][k] for k in
                        ('ready_ms', 'expected_document', 'item_ref', 'within', 'strict_target', 'visible_only')
                        if k in request['options']})
            if file_action:
                client._service_pending['file_request'] = options['file_request']
            if point_action:
                client._service_pending.update(point_request=options['point_request'], service_form_key=service['form']['key'])
            if html_action == 'download' and options.get('job') in vars(client).get('_html_downloads', {}):
                client._service_pending['html_transfer'] = options['job'], options['operation']
            # Avoid public click readback: the result field itself synchronizes with 1C.
            button = fields['Run' + prefix]
            scope = tc1c.UI_COMPOSITION.get()
            if scope is not None:
                scope.register_helper(client, client._service_pending, service, button, fields[prefix + 'Result'])
            for kind in ('action', 'commit'):
                try:
                    cancellation = None
                    if mode == 'export_file' and cancel_event is not None and cancel_event.is_set():
                        # No commit was sent. Never replay this private request.
                        client._service_pending = None
                        admit()
                    if mode == 'export_file' and not owns_export_pending(client, service, client._service_pending):
                        raise Failure('helper_not_ready', 'The spreadsheet-export helper changed.')
                    if purpose == FORM_PROPERTY_READ:
                        _confirm_property_pending(R, client, property_record)
                    if mode=='html_dom' and not transport_valid(client):
                        raise HtmlTransportChanged('html_field_unavailable', 'The HTML connection closed before execution.')
                    if strict_receipt:
                        admit()
                        if not _html_response.origin_current(client, client._service_pending.get('_html_origin')):
                            raise HtmlTransportChanged('html_field_unavailable', 'The HTML helper changed before execution.')
                        if kind == 'commit':
                            client._service_pending['commit_state'] = 'unknown'
                    if lease_holder:
                        from _html_desktop import CANCELLATION, check_lease
                        try:
                            check_lease(dict(lease=options[lease_holder], deadline=client._io_deadline))
                        except Exception:
                            client._service_pending = None
                            raise
                        if file_action and kind == 'commit':
                            # The platform may run the handler before its acknowledgement
                            # reaches us. EOF or an interrupted send cannot prove rejection.
                            client._service_pending['file_commit_sent'] = True
                            if html_action == 'file_apply':
                                cancellation = CANCELLATION.get()
                                if cancellation is not None:
                                    cancellation.selected = None
                        if point_action and kind == 'commit':
                            client._service_pending['point_commit_sent'] = True
                            cancellation = CANCELLATION.get()
                            if cancellation is not None:
                                cancellation.clicked = None
                    _checked(client.send_cmd(G.CLICK, button['key'], kind=kind, handle=button['handle'],
                                             **({'send_before': ready_deadline} if ready_deadline is not None else {})))
                    if strict_receipt and kind == 'commit':
                        client._service_pending['commit_state'] = 'sent'
                except tc1c.CommandNotSentTimeout:
                    if cancellation is not None:
                        if point_action:
                            cancellation.clicked = False
                        else:
                            cancellation.selected = False
                    if kind == 'action' or lease_holder:
                        client._service_pending = None
                    elif strict_receipt:
                        client._service_pending['commit_state'] = 'unsent'
                    else:
                        client._service_pending['commit_pending'] = 'Run' + prefix
                    if ready_deadline is not None and time.monotonic() >= ready_deadline:
                        raise Failure('html_ready_timeout', 'The HTML target readiness deadline expired before dispatch.') from None
                    raise
                except TimeoutError:
                    if lease_holder:
                        if kind == 'action':
                            client._service_pending = None
                    elif kind == 'action' and vars(client).get('_pending'):
                        pending = client._service_pending
                        pending['action_pending'] = True
                        if not strict_receipt:
                            pending['commit_pending'] = 'Run' + prefix
                        client._pending_reply_callback = lambda raw: _remember_action_reply(pending, button['key'], raw)
                        witnesses = vars(client).get('_pending_replies', ())
                        if (len(witnesses) == 1 and client.known_pending() and
                                (witnesses[0].method, witnesses[0].receiver, witnesses[0].kind) ==
                                (G.CLICK, button['key'], 'action')):
                            client._pending_reply_owner = (pending, witnesses[0])
                    raise
                except (tc1c.OperationError, Failure) as exc:
                    if kind == 'action' or (point_action and isinstance(exc, tc1c.OperationError)):
                        # A complete rejection confirms no execution of this frame.
                        if property_record is None or vars(client).get('_service_pending') is property_record:
                            client._service_pending = None
                    raise
            # Once commit was sent, keep its private pending record on
            # cancellation. The existing recovery path reads it, not replays it.
            if mode == 'export_file':
                admit()
            response = _read(R, fields[prefix + 'Result'])
            if mode == 'export_file' and not owns_export_pending(client, service, client._service_pending):
                raise Failure('helper_not_ready', 'The spreadsheet-export helper changed.')
            if purpose == FORM_PROPERTY_READ:
                _confirm_property_pending(R, client, property_record)
            if response.get('request_id') != request_id:
                raise Failure('helper_protocol_error', 'The helper returned a result for a different request.', request_id=request_id)
            response.pop('protocol', None)
            if mode == 'html_dom' and options.get('helper_instance') is not None:
                inner = response.get('result')
                if response.get('ok') and (not isinstance(inner, dict) or inner.get('helper_instance') != options['helper_instance']):
                    _invalidate_html_helper(client,stamp=transport,expected=service)
                    raise Failure('html_helper_changed', 'The HTML helper instance changed. Read the field again.')
                if response.get('ok') and isinstance(inner,dict):
                    observed, document = _take_html_observation(response, request['options'])
                    if (observed and request['options'].get('snapshot_observation') is True
                            and type(inner.get('ok')) is bool and (not inner['ok'] or all(
                            inner.get(k)==options.get(k) for k in ('form_id','field','action')))):
                        from _html_context_snapshots import observe_document
                        observe_document(client,options.get('native_key'),options.get('native_handle'),document,
                                         invalidated=document is None)
            _finish_pending(client, client._service_pending, response, synchronous=True)
            return response
    except tc1c.UncertainReply:
        pending = vars(client).get('_service_pending')
        raise Failure('helper_protocol_error', 'The native reply could not be confirmed. Reconnect before continuing.',
                      request_id=pending['request_id'] if pending else request_id,
                      may_be_running=bool(pending), reconnect_required=True) from None
    except TimeoutError:
        pending = vars(client).get('_service_pending')
        raise Failure('execution_timeout', 'The deadline expired. Execution may still be running; the next execution call first reads its result.',
                      request_id=pending['request_id'] if pending else request_id, may_be_running=bool(pending)) from None
    except RuntimeError as exc:
        pending = vars(client).get('_service_pending')
        if pending and isinstance(exc.__context__, TimeoutError):
            raise Failure('execution_timeout', 'The previous execution is still pending; no new request was sent.',
                          request_id=pending['request_id'], may_be_running=True) from None
        raise
    finally:
        client._track = old_track
        client._io_deadline = old_deadline
        client._max_action_time = old_max
        if old_resync is None:
            vars(client).pop('RESYNC_TIMEOUT', None)
        else:
            client.RESYNC_TIMEOUT = old_resync
