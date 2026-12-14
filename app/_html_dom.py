"""Structured access to a managed form's HTML document via the client helper."""
import math
import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal
from pydantic import StrictBool, StrictInt, StrictStr
from typing_extensions import TypedDict

import _code_execution as service
import _field_batches as fields
import _html_response
import _html_context_snapshots
import _action_diagnostics as native_diagnostics
import guids as G
import tc1c


PARAM_FEATURE = {
    'selector': 'html_search', 'exact': 'html_search', 'attrs': 'html_search',
    'options_for': 'html_select', 'match_by': 'html_select', 'mode': 'html_mouse',
    'append': 'html_input', 'focus': 'html_input', 'setter': 'html_input',
    'submitter_ref': 'html_submit', 'checked': 'html_typed_controls',
    'allow_generic': 'html_selector_actions', 'presentation': 'html_document',
    'all_matches': 'html_document', 'include_hidden': 'html_document',
    'page_title': 'html_document', 'page_url': 'html_document', 'previous_document': 'html_document',
    'within': 'html_scoped', 'expect': 'html_conditions', 'element': 'html_conditions',
    'expected_value': 'html_conditions',
    'validate_form': 'html_validate_form', 'old_text': 'html_editor', 'values': 'html_editor',
    'selected_only': 'html_editor', 'areas': 'html_projections', 'columns': 'html_projections', 'header': 'html_projections',
    'include_external': 'html_scripts', 'include_collapsed': 'html_windows_console_history',
    'save_as_snapshot': 'html_projections', 'snapshot_id': 'html_projections',
    'result_mode': 'html_context_snapshots',
    'visible_only': 'html_visible_target', 'ready_timeout': 'html_action_ready',
}
TYPED_ROLES = ('checkbox', 'radio', 'spinbutton', 'tab', 'disclosure')
ROLES = ('text', 'heading', 'link', 'button', 'textbox', 'combobox', *TYPED_ROLES)
READ_ROLES = (*ROLES, 'file_input')
LEGACY_STATES = ('visible', 'gone', 'attached', 'detached')
VALUE_STATES = ('enabled', 'focused', 'text', 'value', 'checked', 'expanded', 'selected', 'selection')
STATES = LEGACY_STATES + VALUE_STATES
PROJECTIONS = ('table', 'list', 'markup', 'frames', 'areas')
MUTATIONS = ('click', 'set', 'focus')
ACTION_FEATURE = {'wait_html_page': 'html_page_discovery', 'list_html_pages': 'html_document', 'get_html_diagnostics': 'html_diagnostics',
                  'download_html_file': 'html_download', 'focus_html_element': 'html_editor', 'send_html_keys': 'html_editor',
                  'get_html_screenshot': 'html_screenshot', 'select_html_file': 'html_file_picker',
                  'click_html_point': 'html_point_click'}
FEATURES = frozenset(PARAM_FEATURE.values()) | set(ACTION_FEATURE.values()) | {
    'html_buttons', 'html_enter', 'html_resource_diagnostics', 'html_frames', 'html_file_input', 'html_download_text',
    'html_item_attrs',
}
DEADLINE = ContextVar('html_deadline', default=None)
DEADLINE_ACTION = ContextVar('deadline_action', default=None)
READY_DEADLINE = ContextVar('html_ready_deadline', default=None)
ObservedValue = StrictBool | StrictStr | list[StrictStr]
Column = StrictStr | StrictInt


class Scope(TypedDict, total=False):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    selector: str
    role: Literal[ROLES]
    text: str
    exact: bool
    item_ref: str


class Condition(Scope, total=False):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    within: Scope
    state: Literal[STATES]
    expected_value: ObservedValue
    match_by: Literal['label', 'value']


class Expectation(TypedDict, total=False):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    element: Condition
    transition: Literal['becomes_true', 'changed']
    page_title: str
    page_url: str


class Area(Scope, total=False):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    name: str
    presentation: Literal['table', 'list', 'markup', 'text']
    within: Scope
    columns: list[Column]
    header: Literal['auto', 'first_row']
    limit: int


def has_target(options):
    return any(options.get(k) is not None for k in ('selector', 'role', 'text', 'item_ref'))


def target_error(options, roles=ROLES):
    for key, maximum in (('selector', 1024), ('text', 4096), ('item_ref', 160)):
        value = options.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > maximum):
            return fail('invalid_arguments', f'Supply a nonempty {key} of at most {maximum} characters.')
    if options.get('role') is not None and options['role'] not in roles:
        return fail('invalid_arguments', 'Unknown HTML role.')
    if options.get('exact') is not None and (type(options['exact']) is not bool
                                             or options['exact'] and not options.get('text')):
        return fail('invalid_arguments', 'Use exact with text.')
    if options.get('item_ref') is not None and any(options.get(k) is not None for k in ('selector', 'role', 'text', 'within')):
        return fail('invalid_arguments', 'Use an item_ref alone or criteria with an optional within.')
    scope = options.get('within')
    if scope is not None:
        if (not isinstance(scope, dict) or set(scope) - Scope.__annotations__.keys() or not has_target(scope)):
            return fail('invalid_arguments', 'within requires a single container item_ref or selector, role or text.')
        return target_error(scope)


def condition_error(options, transition=None):
    if not isinstance(options, dict) or set(options) - Condition.__annotations__.keys() or not has_target(options):
        return fail('invalid_arguments', 'Supply one HTML condition with item_ref or selector, role or text.')
    error = target_error(options)
    if error is not None:
        return error
    state = options.get('state', 'visible')
    expected = options.get('expected_value')
    match_by = options.get('match_by')
    if state not in STATES or (match_by is not None and (state != 'selection' or match_by not in ('label', 'value'))):
        return fail('invalid_arguments', 'Use match_by only with selection and choose a supported HTML state.')
    if transition == 'changed' and state not in ('text', 'value'):
        return fail('invalid_arguments', 'transition=changed requires state=text or state=value.')
    if state in LEGACY_STATES or state in ('enabled', 'focused') and expected is None:
        valid = expected is None
    elif state in ('enabled', 'focused', 'checked', 'expanded', 'selected'):
        valid = type(expected) is bool
    elif state == 'selection' and isinstance(expected, list):
        valid = (len(expected) <= 500 and all(type(v) is str and len(v) <= 16384 for v in expected)
                 and len(set(expected)) == len(expected) and sum(map(len, expected)) <= 65536)
    else:
        valid = type(expected) is str and len(expected) <= 16384 or expected is None and transition == 'changed'
    if not valid:
        return fail('invalid_arguments', 'Supply expected_value of the type required by the HTML state.')


def expectation_error(expect, timeout, *, additional_wait=False):
    if timeout is not None and (expect is None and not additional_wait or not action_timeout_valid(timeout)):
        return fail('invalid_arguments', 'timeout requires expect, positive ready_timeout or diagnostics=true and must be positive and at most 3600 seconds.')
    if expect is None:
        return None
    if not isinstance(expect, dict) or set(expect) - Expectation.__annotations__.keys():
        return fail('invalid_arguments', 'Supply an expect object with element or a new page filter.')
    page = any(expect.get(k) is not None for k in ('page_title', 'page_url'))
    transition = expect.get('transition')
    if (transition not in (None, 'becomes_true', 'changed') or page and transition is not None
            or any(k in expect and (type(expect[k]) is not str or not expect[k].strip() or len(expect[k]) > 4096)
                   for k in ('page_title', 'page_url'))):
        return fail('invalid_arguments', 'A transition applies to an element on the original page.')
    if 'element' in expect:
        error = condition_error(expect['element'], transition)
        if error is not None:
            return error
        if page and any('item_ref' in selector for selector in (expect['element'], expect['element'].get('within') or {})):
            return fail('invalid_arguments', 'Use criteria rather than item_ref on a new page.')
    elif not page:
        return fail('invalid_arguments', 'Specify an element or a title or URL of a new page.')


def projection_error(presentation, options, *, item_ref=None, text=None, role=None):
    if presentation not in PROJECTIONS or options.keys() - {
            'presentation', 'selector', 'within', 'columns', 'areas', 'header'}:
        return fail('invalid_arguments', 'Use table, list, markup, frames or areas with its projection arguments.')
    if text is not None or role is not None:
        return fail('invalid_arguments', 'Use a selector or item_ref to address a projection.')
    if options.get('header') is not None and (presentation != 'table' or options['header'] not in ('auto', 'first_row')):
        return fail('invalid_arguments', 'Use header=first_row or auto for a table projection.')
    columns = options.get('columns')
    if columns is not None and (presentation != 'table' or not isinstance(columns, list) or not 1 <= len(columns) <= 100
            or not all(type(c) is int and 1 <= c <= 500 or type(c) is str and 0 < len(c) <= 1024 for c in columns)
            or len(set(columns)) != len(columns)):
        return fail('invalid_arguments', 'Supply distinct table columns by exact heading or one-based number.')
    areas = options.get('areas')
    if presentation == 'areas':
        if (item_ref or options.get('selector') or options.get('within')
                or not isinstance(areas, list) or not 1 <= len(areas) <= 8):
            return fail('invalid_arguments', 'Supply between one and eight named areas.')
        names = set()
        for area in areas:
            if not isinstance(area, dict) or set(area) - Area.__annotations__.keys():
                return fail('invalid_arguments', 'Supply a named area with a projection and a target.')
            name, kind, limit = area.get('name'), area.get('presentation'), area.get('limit', 20)
            if (not isinstance(name, str) or not name.strip() or len(name) > 80 or name in names
                    or kind not in ('table', 'list', 'markup', 'text') or type(limit) is not int or not 1 <= limit <= 100
                    or not (area.get('item_ref') or area.get('selector')) or 'role' in area or 'text' in area):
                return fail('invalid_arguments', 'Areas need distinct names, a projection and item_ref or selector.')
            names.add(name)
            error = target_error(area)
            if error is not None:
                return error
            if kind != 'text':
                error = projection_error(kind, {k: v for k, v in area.items() if k not in ('name', 'limit', 'item_ref')},
                                         item_ref=area.get('item_ref'))
                if error is not None:
                    return error
            elif area.get('columns') is not None or area.get('header') is not None:
                return fail('invalid_arguments', 'columns and header require a table projection.')
    elif areas is not None or presentation == 'frames' and (item_ref or options.keys() & {'selector', 'within'}):
        return fail('invalid_arguments', 'Use areas only for the areas projection; frames lists the current document.')
    elif presentation == 'markup' and not (item_ref or options.get('selector')):
        return fail('invalid_arguments', 'Address a markup fragment with selector or item_ref.')


def action_timeout_valid(timeout):
    return type(timeout) in (float, int) and 0 < timeout <= 3600


def item_attributes(arguments):
    return arguments.get('item_ref') is not None and arguments.get('attrs') is True


def seconds_valid(value, maximum):
    return type(value) in (int, float) and 0 <= value <= maximum


def composed_action(action, arguments):
    return (action in ('click_html_element', 'set_html_value', 'focus_html_element')
            and (arguments.get('diagnostics') is True or
                 seconds_valid(arguments.get('ready_timeout'), 3600) and arguments['ready_timeout'] > 0))


def bounded_context_read(action, arguments):
    return action == 'get_html_context' and arguments.get('timeout') is not None


def enhanced_parameters(action, arguments):
    return (bounded_context_read(action, arguments) or
            action == 'get_html_context' and item_attributes(arguments) or
            action in ('click_html_element', 'set_html_value', 'focus_html_element') and any(
                arguments.get(k) is not None for k in ('ready_timeout', 'visible_only', 'diagnostics',
                                                       'diagnostics_wait', 'diagnostics_stop_on_unmodified')))


def composition_budget(ready, diagnostics, wait):
    return min(3600., 30. + (ready or 0.) + ((2. if wait is None else wait) if diagnostics else 0.))


def expanded_history(action, arguments):
    return (action == 'get_html_diagnostics' and arguments.get('operation') == 'history'
            and arguments.get('include_collapsed') is True)


def deadline_for(action, arguments):
    deadline = DEADLINE.get()
    if action in ('get_window_geometry','set_window_geometry','get_artifact_link'):
        timeout=arguments.get('timeout')
        if timeout is None:timeout=120 if action=='get_artifact_link' else 10
        if seconds_valid(timeout,3600 if action=='get_artifact_link' else 60) and timeout>0:
            limit=time.monotonic()+timeout
            return limit if deadline is None else min(limit,deadline)
        return deadline
    if action == 'wait_client_ready':
        from _connection_readiness import public_error, timeout_value
        if public_error(action, arguments) is None:
            limit = time.monotonic() + timeout_value(arguments)
            return limit if deadline is None else min(limit, deadline)
        return deadline
    from _list_settings import enhanced as bounded_list
    if bounded_list(action, arguments):
        timeout = arguments.get('timeout')
        timeout = 180 if timeout is None else timeout
        if action_timeout_valid(timeout):
            limit = time.monotonic() + timeout
            return limit if deadline is None else min(limit, deadline)
    from _document_exports import composed as bounded_document
    if bounded_document(action, arguments):
        timeout = arguments.get('timeout')
        timeout = 120 if timeout is None else timeout
        if action_timeout_valid(timeout):
            limit = time.monotonic() + timeout
            return limit if deadline is None else min(limit, deadline)
    if action in ('select_value', 'select_values', 'get_value_types','get_report_settings','set_report_settings'):
        timeout = arguments.get('timeout')
        if timeout is None:timeout=180
        if action_timeout_valid(timeout):
            limit = time.monotonic() + timeout
            return limit if deadline is None else min(limit, deadline)
    if action in ('set_fields','set_row_values','add_rows'):
        from _minor_ui import new_selection
        if new_selection(action,arguments):
            from _advanced_batches import batch_seconds
            limit=time.monotonic()+batch_seconds(action,arguments)
            return limit if deadline is None else min(limit,deadline)
    if expanded_history(action, arguments):
        limit = time.monotonic() + 40.
        return limit if deadline is None else min(limit, deadline)
    if bounded_context_read(action, arguments) and action_timeout_valid(arguments['timeout']):
        limit = time.monotonic() + arguments['timeout']
        return limit if deadline is None else min(limit, deadline)
    if deadline is not None:
        return deadline
    if action in ('select_html_file', 'click_html_point') and arguments.get('request_id') is not None:
        return time.monotonic() + 3.
    if composed_action(action, arguments):
        ready, wait = arguments.get('ready_timeout'), arguments.get('diagnostics_wait')
        timeout = arguments.get('timeout')
        if timeout is None and (ready is None or seconds_valid(ready, 3600)) and (wait is None or seconds_valid(wait, 60)):
            timeout = composition_budget(ready, arguments.get('diagnostics'), wait)
        if action_timeout_valid(timeout):
            return time.monotonic() + timeout
    if action in ('get_html_screenshot', 'select_html_file', 'click_html_point') or (action in ('click_html_element', 'set_html_value')
                                           and arguments.get('expect') is not None):
        timeout = arguments.get('timeout')
        if timeout is None:
            timeout = 30.
        if action_timeout_valid(timeout):
            return time.monotonic() + timeout


def queue_budget(deadline):
    return None if deadline is None else max(0., deadline - time.monotonic())


def expired_queue():
    if DEADLINE_ACTION.get()=='get_artifact_link':
        return fail('artifact_timeout','The artifact request expired in the queue.',stage='queue')
    if DEADLINE_ACTION.get() in ('get_window_geometry','set_window_geometry'):
        return fail('window_geometry_timeout','The window operation expired in the queue.',stage='queue',operation_sent=False)
    if DEADLINE_ACTION.get() == 'wait_client_ready':
        from _connection_readiness import expired_queue as ready_queue
        return ready_queue()
    from _list_settings import NEW_ACTIONS, SETTINGS_ACTIONS
    if DEADLINE_ACTION.get() in NEW_ACTIONS | SETTINGS_ACTIONS:
        return fail('list_settings_timeout', 'The list operation expired before addressing its source.', stage='queue',
                    changes_started=False)
    if DEADLINE_ACTION.get() in ('select_value', 'select_values', 'get_value_types'):
        return fail('selection_timeout', 'The selection expired before addressing the source.', stage='queue',
                    selected=False, selection_sent=False)
    if DEADLINE_ACTION.get() in ('set_fields','set_row_values','add_rows'):
        return fail('selection_timeout','The filling operation expired in the queue.',stage='queue',
                    changes_started=False,completed=0,results=[])
    if DEADLINE_ACTION.get() in ('write_content_to_file', 'read_document', 'find_text'):
        return fail('export_timeout', 'The document operation expired in the queue.', stage='queue', save_accepted=False)
    return fail('html_io_timeout', 'The HTML operation expired in the queue.', stage='queue')


@contextmanager
def operation_budget(client, deadline):
    if deadline is None or client is None:
        yield
    else:
        timeout = queue_budget(deadline)
        if timeout <= 0:
            from _list_settings import NEW_ACTIONS, SETTINGS_ACTIONS
            if DEADLINE_ACTION.get() in NEW_ACTIONS | SETTINGS_ACTIONS:
                raise service.Failure('list_settings_timeout', 'The list operation expired before addressing its source.',
                                      stage='check_target', changes_started=False)
            if DEADLINE_ACTION.get() in ('select_value', 'select_values', 'get_value_types'):
                raise service.Failure('selection_timeout', 'The selection expired before addressing its target.',
                                      stage='check_target', selected=False, selection_sent=False)
            if DEADLINE_ACTION.get() in ('set_fields','set_row_values','add_rows'):
                raise service.Failure('selection_timeout','The filling operation expired before addressing its target.',
                                      stage='check_target',changes_started=False,completed=0,results=[])
            if DEADLINE_ACTION.get() in ('write_content_to_file', 'read_document', 'find_text'):
                raise service.Failure('export_timeout', 'The document operation expired before addressing its target.',
                                      stage='check_target', save_accepted=False)
            raise service.Failure('html_io_timeout', 'The HTML operation expired before addressing its target.')
        batch=DEADLINE_ACTION.get() in ('set_fields','set_row_values','add_rows')
        budget=wait_budget(client,timeout,max_timeout=math.inf) if batch else wait_budget(client,min(3600.,timeout))
        with budget:
            yield


@contextmanager
def call_deadline(action, arguments):
    from _list_settings import enhanced as bounded_list
    token = DEADLINE.set(deadline_for(action, arguments))
    kind = DEADLINE_ACTION.set(action)
    transport = tc1c.STRICT_COMPOSITION.set(True) if bounded_list(action, arguments) else None
    try:
        yield
    finally:
        if transport is not None:
            tc1c.STRICT_COMPOSITION.reset(transport)
        DEADLINE_ACTION.reset(kind)
        DEADLINE.reset(token)


@contextmanager
def readiness_phase(action, arguments):
    """Start admission only once, after acquisition and before native addressing."""
    seconds = arguments.get('ready_timeout')
    if (READY_DEADLINE.get() is not None or action not in ('click_html_element', 'set_html_value', 'focus_html_element')
            or not seconds_valid(seconds, 3600) or seconds == 0):
        yield
        return
    end = time.monotonic() + seconds
    total = DEADLINE.get()
    token = READY_DEADLINE.set(end if total is None else min(end, total))
    try:
        yield
    finally:
        READY_DEADLINE.reset(token)


def history_feature():
    import sys
    return 'html_windows_history' if sys.platform == 'win32' else 'html_page_discovery'


def required_features(options):
    required = {feature for param, feature in PARAM_FEATURE.items() if options.get(param) is not None
                and param not in ('visible_only', 'ready_timeout')}
    if options.get('item_attrs') is True:
        required.add('html_item_attrs')
    if options.get('visible_only') is True:
        required.add('html_visible_target')
    if options.get('ready_ms') is not None:
        required.add('html_action_ready')
    if options.get('strict_target') is True:
        required.add(_html_context_snapshots.CAPABILITY)
    if options.get('action') == 'context_release_session':
        required.add(_html_context_snapshots.STORAGE_CAPABILITY)
    if options.get('context_request') is not None or _html_context_snapshots.new_cursor(options.get('cursor')):
        required.add(_html_context_snapshots.CAPABILITY)
    if options.get('role') == 'file_input' or options.get('action') == 'file_selection':
        required.add('html_file_input')
    if options.get('action') in ('visual_target', 'visual_begin', 'visual_end'):
        required.add('html_screenshot')
    if options.get('visual_point') or options.get('action') == 'point_apply':
        required.add('html_point_click')
    if options.get('action') in ('file_stage', 'file_apply'):
        required.update(('html_file_input', 'html_file_picker'))
    if options.get('action') == 'history_witness':
        required.add('html_windows_history')
    if options.get('role') in TYPED_ROLES:
        required.add('html_typed_controls')
    if options.get('action') in ('click', 'set') and (options.get('role') or options.get('text')):
        required.add('html_scoped')
    if options.get('presentation') in PROJECTIONS:
        required.add('html_frames' if options['presentation'] == 'frames' else 'html_projections')
    if (options.get('cursor') or '').startswith('area:'):
        required.add('html_projections')
    if options.get('action') == 'focus':
        required.add('html_editor')
    if options.get('action') == 'observe':
        required.add('html_conditions')
    if (options.get('operation') or '').startswith('scripts'):
        required.add('html_scripts')
    if options.get('action') in ('page_preview', 'history_target', 'history_verify', 'history_release'):
        required.add('html_page_discovery')
    if options.get('selector') and options.get('action') in ('click', 'set'):
        required.add('html_selector_actions')
    if options.get('action') in ('page', 'pages_probe', 'diagnostics', 'download'):
        required.add({'page': 'html_document', 'pages_probe': 'html_document',
                      'diagnostics': 'html_diagnostics', 'download': 'html_download'}[options['action']])
    if options.get('action') == 'download' and options.get('text') is not None:
        required.add('html_download_text')
    cursor = options.get('cursor') or ''
    if cursor.startswith('css:'):
        required.add('html_search')
    if cursor.startswith('opts:') or options.get('role') == 'combobox':
        required.add('html_select')
    if options.get('state') in ('attached', 'detached'):
        required.add('html_search')
    if options.get('after_input'):
        required.add('html_' + options['after_input'])
    return required


def fail(code, message, **details):
    return dict(ok=False, code=code, error=message, **details)


READY_REASONS = frozenset({'html_target_missing', 'html_scope_missing', 'target_hidden',
                           'target_disabled', 'readonly', 'html_document_not_ready', 'html_ready_timeout'})
READY_FIELDS = frozenset({'ok', 'code', 'error', 'stage', 'not_dispatched', 'reason',
                          'action', 'form_id', 'field', 'document_id', 'helper_instance'})


def ready_refusal(reply, options, *, request_id=None):
    """A proven pre-dispatch refusal, not an error from an executed DOM event."""
    data = reply.get('result') if reply.get('ok') is True else None
    if (options.get('ready_ms') is None or not isinstance(data, dict)
            or reply.keys() - {'ok', 'result', 'request_id', 'protocol'}
            or not READY_FIELDS <= data.keys() or data.keys() - READY_FIELDS - {'document_state', '_snapshot_document'}
            or not isinstance(data['reason'], str)
            or data.get('ok') is not False or data.get('not_dispatched') is not True
            or data.get('stage') != 'ready' or data.get('reason') not in READY_REASONS
            or data.get('code') != ('html_ready_timeout' if data.get('reason') == 'html_ready_timeout' else 'html_target_not_ready')
            or not isinstance(data.get('error'), str) or not isinstance(reply.get('request_id'), str)
            or request_id is not None and reply['request_id'] != request_id
            or not options.get('helper_instance') or data.get('helper_instance') != options['helper_instance']
            or any(data.get(k) != options.get(k) for k in ('action', 'form_id', 'field'))
            or 'document_id' not in data):
        return None
    document = data['document_id']
    pinned = options.get('expected_document')
    if document is None:
        if (data['reason'] != 'html_document_not_ready' or data.get('document_state') != 'loading'
                or pinned is not None or options.get('item_ref') or (options.get('within') or {}).get('item_ref')):
            return None
    elif not isinstance(document, str) or not re.fullmatch(_html_response._GUID, document) or pinned and document != pinned:
        return None
    elif data['reason'] == 'html_document_not_ready' or 'document_state' in data:
        return None
    if '_snapshot_document' in data and data['_snapshot_document'] != document:
        return None
    return data


def not_dispatched(action):
    return { {'click': 'clicked', 'set': 'input_sent', 'focus': 'focused'}[action]: False }


def ready_timed_out(action, last=None):
    return fail('html_ready_timeout', 'The HTML target did not become ready within the timeout.',
                stage='ready', **({'last': last} if last is not None else {}), **not_dispatched(action))


def unpack(reply, options):
    if not reply.get('ok'):
        return reply
    data = reply.get('result')
    if isinstance(data, dict) and type(data.get('ok')) is bool:
        if not data['ok'] and isinstance(data.get('code'), str) and isinstance(data.get('error'), str):
            if options.get('ready_ms') is not None and data['code'] in ('html_target_not_ready', 'html_ready_timeout'):
                if ready_refusal(reply, options) is None:
                    return fail('helper_protocol_error', 'Invalid HTML readiness result.')
                return {k: v for k, v in data.items() if k not in ('action', 'form_id', 'field', 'helper_instance', '_snapshot_document')}
            return {k:v for k,v in data.items() if k not in ('helper_instance','_snapshot_document')}
        if data['ok'] and all(data.get(k) == options[k] for k in ('form_id', 'field', 'action')):
            action = data.get('action')
            valid = ((action == 'context' and isinstance(data.get('items'), list)
                      and type(data.get('truncated')) is bool)
                     or (action == 'probe' and type(data.get('found')) is bool
                         and isinstance(data.get('document'), str))
                     or (action == 'click' and data.get('clicked') is True)
                     or (action == 'set' and (data.get('input_sent') is True or (data.get('input_sent') is False
                             and (data.get('changed') is False and data.get('verified') is True
                                  or data.get('changed') is True and 'verified' in data and data['verified'] is None)))))
            if action == 'context' and options.get('item_attrs') is True:
                items = data.get('items')
                valid = (valid and len(items) == 1 and isinstance(items[0], dict)
                         and items[0].get('item_ref') == options.get('item_ref')
                         and isinstance(items[0].get('attrs'), dict) and isinstance(data.get('document_id'), str)
                         and not data.get('next_cursor'))
            if action == 'page':
                valid = all(isinstance(data.get(k), str) for k in ('title','url','document_id'))
            if action == 'file_selection':
                files = data.get('files')
                valid = (isinstance(data.get('document_id'), str) and type(data.get('truncated')) is bool
                         and isinstance(files, list) and len(files) <= options.get('limit', 50)
                         and all(isinstance(f, dict) and set(f) == {'name', 'size'}
                                 and isinstance(f['name'], str) and type(f['size']) is int and f['size'] >= 0
                                 for f in files))
            if action in ('visual_begin', 'visual_end'):
                valid = isinstance(data.get('document_id'), str) and isinstance(data.get('geometry'), dict)
            if action == 'visual_target':
                valid = (isinstance(data.get('document_id'), str)
                         and (not (options.get('item_ref') or options.get('selector'))
                              or isinstance(data.get('scope_ref'), str)))
            if action == 'point_apply':
                valid = (isinstance(data.get('document_id'), str) and data.get('clicked') is True
                         and data.get('input_sent') is True)
            if action == 'file_stage':
                valid = isinstance(data.get('document_id'), str)
            if action == 'file_apply':
                valid = (isinstance(data.get('document_id'), str) and data.get('selected') is True
                         and isinstance(data.get('name'), str) and type(data.get('size')) is int
                         and data.get('input_sent') is True and data.get('change_sent') is True)
            if action == 'observe':
                valid = type(data.get('condition_met')) is bool and isinstance(data.get('document_id'), str)
            if action == 'focus':
                valid = data.get('focused') is True
            if action == 'history_witness':
                valid = isinstance(data.get('document_id'), str)
            if action == 'page_preview':
                valid = all(isinstance(data.get(k), str) for k in ('title', 'url'))
            if action in ('history_target', 'history_release'):
                valid = isinstance(data.get('document_id'), str)
            if action in ('history_verify','history_release'):
                valid = isinstance(data.get('document_id'), str) and type(data.get('confirmed')) is bool
            if action in ('diagnostics', 'download') and isinstance(data.get('payload'), dict) and isinstance(data.get('document_id'), str):
                payload = data['payload']
                if payload.get('ok') is True:
                    return dict(payload, document_id=data['document_id'])
            followup = options.get('after_input')
            if action == 'set' and followup:
                valid = valid and data.get('after_input') == followup
                if followup == 'submit':
                    valid = valid and data.get('submit_requested') is True
            if valid:
                return {k: v for k, v in data.items() if k not in ('form_id', 'field', 'action', 'helper_instance','_snapshot_document')}
    return fail('helper_protocol_error', 'Invalid HTML operation result.')


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


@contextmanager
def wait_budget(client, timeout, *, max_timeout=3600):
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= max_timeout:
        raise service.Failure('invalid_timeout', 'timeout must be between 0 and 3600 seconds.')
    old = getattr(client, '_io_deadline', None)
    deadline = time.monotonic() + (timeout or 30)
    client._io_deadline = min(deadline, old) if old is not None else deadline
    try:
        yield
    except TimeoutError:
        from _list_settings import NEW_ACTIONS, SETTINGS_ACTIONS
        if DEADLINE_ACTION.get() in NEW_ACTIONS | SETTINGS_ACTIONS:
            raise service.Failure('list_settings_timeout', 'The list source could not be addressed before the deadline.',
                                  stage='check_target', changes_started=False) from None
        if DEADLINE_ACTION.get() in ('select_value', 'select_values', 'get_value_types'):
            raise service.Failure('selection_timeout', 'The source could not be addressed before the deadline.',
                                  stage='check_target', selected=False, selection_sent=False) from None
        if DEADLINE_ACTION.get() in ('set_fields','set_row_values','add_rows'):
            raise service.Failure('selection_timeout','The filling operation exceeded its deadline.') from None
        raise service.Failure('html_io_timeout', 'The HTML field state could not be read before the deadline.') from None
    finally:
        client._io_deadline = old


def receipt(client, action, request_id, execute):
    saved = vars(client).get('_html_receipts', {}).get(request_id)
    if saved and saved[0]['action'] == action:
        return unpack_receipt(client, saved)
    pending = vars(client).get('_service_pending') or {}
    if (pending.get('request_id'), pending.get('html_action')) != (request_id, action):
        return fail('request_unavailable', 'No matching HTML action result on this connection.')
    provenance = vars(client).get('_html_pending_stamp')
    _html_response.receipt_origin(client, provenance[1] if provenance and provenance[0] == request_id else None,
                                  witness=pending.get('_html_origin'), strict=bool(pending.get('strict_receipt')))
    # The connection lock covers the lookup and the drain. execute returns
    # the previous result before it can dispatch a new request.
    reply = execute(dict(action='receipt'))
    if reply.get('code') == 'previous_execution_completed':
        saved = vars(client).get('_html_receipts', {}).get(request_id)
        if saved and saved[0]['action'] == action:
            return unpack_receipt(client, saved)
        return fail('request_unavailable', 'The previous HTML action receipt is unavailable.')
    return reply


def unpack_receipt(client, saved):
    target = saved[0]
    witness = target.get('_html_origin')
    strict = bool(target.get('strict_receipt'))
    _html_response.receipt_origin(client, saved[2] if len(saved) > 2 else None,
                                  witness=witness, strict=strict)
    result = unpack(saved[1], target)
    if result.get('not_dispatched') is True:
        result.update(not_dispatched(target['action']))
        result['request_id'] = saved[1].get('request_id')
    if strict and not _html_response.origin_current(client, witness):
        result = _html_response.historical_result(result)
    return result


def accessible(R, c, owner, key, handle, mutating, strict_pages=False):
    if R._window(c).get('key') != R._collection_parent(owner):
        return fail('html_field_unavailable', 'The HTML field is not on the active window.')
    page_error = R._table_page_error(c, key, strict=True) if strict_pages else R._table_page_error(c, key)
    if page_error:
        return dict(page_error, error='The page containing the HTML field is inactive or unavailable.')
    visible = R._cell_flag(c, G.CURRENT_VISIBLE, key, handle)
    if visible is not True:
        return fail('html_field_unavailable', 'The HTML field is hidden or its visibility is unknown.', visible=visible)
    if mutating and R._cell_flag(c, G.CURRENT_ENABLE, key, handle) is not True:
        return fail('target_disabled', 'The HTML field is disabled or its availability is unknown.')
    return None


def check_editor_idle(R, c, key):
    """Verify that moving focus cannot accept text or finish a 1C editor."""
    error = R._check_pending_text_input(c)
    if error is not None:
        return error
    if vars(c).get('_pending_text_input') or vars(c).get('_pending_text_value'):
        return fail('pending_input', 'Finish or cancel the pending input before changing focus.')
    owner = fields.owner(R, key)
    form = R._ref_live_object(c, owner) if owner else None
    current = R._input_current(c, form) if form else None
    if current is None:
        return fail('input_state_unavailable', 'The current form editor could not be checked.')
    if not current:
        return None
    item = R._ref_live_object(c, current)
    if item is None:
        return fail('input_state_unavailable', 'The current form editor could not be identified.')
    types = (item.get('class'), item.get('type'))
    if 'Table' in types or 'SpreadsheetDocumentField' in types:
        if R._cell_flag(c, G.CURRENT_MODE_IS_EDIT, current, item['handle']) is not False:
            return fail('pending_input', 'Finish or cancel editing the current row or area first.')
    if 'InputField' in types or 'TextDocumentField' in types:
        editor = R._pending_input_value(c, current, item['handle'], G.GET_EDIT_TEXT)
        accepted = R._pending_input_value(c, current, item['handle'], G.GET_PROPERTY)
        if editor is None or accepted is None or editor != accepted:
            return fail('pending_input', 'Finish or cancel editing the current field first.')
    return None


def observation_options(options, condition, **changes):
    address = _html_context_snapshots.address_options(options)
    return dict(address, action='observe', condition=condition, **changes)


def waiting_for_scope(result, condition):
    return (result.get('code') == 'html_scope_missing' and condition.get('within')
            and not condition['within'].get('item_ref'))


def remember_followup(client, request_id, info):
    if request_id is not None:
        followups = vars(client).setdefault('_html_followups', {})
        followups[request_id] = info
        if len(followups) > 16:
            del followups[next(iter(followups))]


def observe_expected(R, client, info, result, execute):
    from _html_documents import matches_page

    expect, options, deadline = info['expect'], info['options'], info['deadline']
    baseline = result.get('baseline')
    document = result.get('document_id')
    condition = expect.get('element')
    page = expect.get('page_title') or expect.get('page_url')
    if not document or (expect.get('transition') and not isinstance(baseline, dict)):
        return fail('helper_protocol_error', 'The action result is missing its original observation.')
    if condition and baseline and baseline.get('scope_ref'):
        condition = dict(condition, within={'item_ref': baseline['scope_ref']})
    last = None
    while time.monotonic() < deadline:
        refusal = accessible(R, client, info['owner'], info['key'], info['handle'], False, True)
        if refusal:
            return dict(refusal, last=last)
        if page:
            query = _html_context_snapshots.address_options(options)
            query.update(action='page', previous_document=document)
            observed = unpack(execute(query), query)
            if observed.get('ok'):
                last = {k: observed[k] for k in ('title', 'url', 'document_id', 'ready_state', 'empty_body') if k in observed}
                info['last'] = last
            if observed.get('ok') and observed.get('changed') is True and matches_page(
                    observed, expect.get('page_title'), expect.get('page_url')):
                document = observed['document_id']
                if condition is None:
                    return dict(ok=True, condition_met=True, page=observed)
                page = None
            elif not observed.get('ok') and observed.get('code') != 'html_document_not_ready':
                return dict(observed, last=last)
        if condition is not None and not page:
            probe = observation_options(options, condition, expected_document=document)
            observed = unpack(execute(probe), probe)
            if waiting_for_scope(observed, condition):
                if last is None:
                    last = dict(code=observed['code'])
            elif not observed.get('ok'):
                return dict(observed, last=last)
            else:
                last = {k: v for k, v in observed.items() if k not in ('ok', 'scope_ref')}
                info['last'] = last
                if observed.get('scope_ref'):
                    condition = dict(condition, within={'item_ref': observed['scope_ref']})
                changed = True
                if expect.get('transition') == 'changed':
                    changed = 'observed' in observed and observed['observed'] != baseline.get('observed')
                if observed['condition_met'] and changed:
                    return dict(ok=True, **last)
        pause = min(.1, deadline - time.monotonic())
        if pause > 0:
            time.sleep(pause)
    return fail('html_wait_timeout', 'The action was sent; the expected condition was not observed.', last=last)


def diagnostics_unavailable(code, message, *, timed_out=False):
    return dict(diagnostics=dict(status='unavailable', messages=None, messages_scope='window',
                                 timed_out=timed_out, code=code, message=message))


def native_sample(R, client, info, *, phase=None):
    if not _html_response.origin_current(client, info.get('origin')):
        out = diagnostics_unavailable('html_field_unavailable', 'The original HTML connection or helper changed.')
    elif vars(client).get('_pending', 0) or vars(client).get('_interrupted'):
        out = diagnostics_unavailable('diagnostics_read_failed', 'The connection has an unresolved response.')
    else:
        deadline = info['deadline']
        current_deadline = getattr(client, '_io_deadline', None)
        if current_deadline is not None:
            deadline = min(deadline, current_deadline)
        budget = deadline - time.monotonic()
        if budget <= 0:
            out = diagnostics_unavailable('diagnostics_deadline_expired', 'The HTML action deadline expired.', timed_out=True)
        else:
            try:
                with operation_budget(client, deadline):
                    out = native_diagnostics.collect(R, client, enabled=True,
                        wait=0. if phase else min(info['diagnostics_wait'], budget),
                        form=None if phase else info.get('modified_form'),
                        read_dialogs=True, budget_end=deadline)
            except Exception as exc:
                if time.monotonic() >= deadline:
                    out = diagnostics_unavailable('diagnostics_deadline_expired', 'The HTML action deadline expired.', timed_out=True)
                else:
                    out = diagnostics_unavailable('diagnostics_read_failed', str(exc))
    if phase:
        out['diagnostics']['phase'] = phase
    return out


def action_pending(client, request_id, info):
    pending = vars(client).get('_service_pending') or {}
    return (request_id is not None and pending.get('request_id') == request_id
            and pending.get('html_action') == info['options']['action']
            and pending.get('_html_origin') == info.get('origin'))


def finish_action(R, client, request_id, result, info, execute):
    strict = info.get('strict_receipt') is True
    current = not strict or _html_response.origin_current(client, info.get('origin'))
    if strict:
        _html_response.receipt_origin(client, info.get('_html_transport'), witness=info.get('origin'), strict=True)
    if 'finished' in info:
        return info['finished'] if current else _html_response.historical_result(info['finished'])
    if strict and action_pending(client, request_id, info):
        remember_followup(client, request_id, info)
        result = dict(result, request_id=request_id, may_be_running=True)
        if info.get('diagnostics'):
            if 'pending_sample' not in info:
                pending = vars(client)['_service_pending']
                info['pending_sample'] = (native_sample(R, client, info, phase='pending')
                    if pending.get('commit_state') != 'unsent' else
                    diagnostics_unavailable('execution_pending', 'The HTML request has not been committed.'))
                info['pending_sample']['diagnostics']['phase'] = 'pending'
            result.update(info['pending_sample'])
        return result if current else _html_response.historical_result(result)
    if not result.get('ok') and result.get('code') in ('execution_pending', 'execution_timeout', 'html_action_uncertain') and result.get('may_be_running'):
        return result
    remember_followup(client, request_id, info)
    result = dict(result)
    diagnosed = bool(info.get('diagnostics') and any(result.get(k) is True for k in (
        'ok', 'clicked', 'input_sent', 'changed', 'focused', 'submit_requested', 'outcome_unknown')))
    uncertain = result.get('outcome_unknown') is True
    if request_id:
        result['request_id'] = request_id
    if 'external' in info and current:
        before = info['external']
        if before.get('observer_available'):
            if strict:
                try:
                    with operation_budget(client, info['deadline']):
                        after = R._external_open_events(client, before['next_cursor'], after_click=result.get('ok'), bounded=True)
                except (service.Failure, TimeoutError):
                    after = fail('observer_timeout', 'No time remains to read external openings.', observer_available=False)
            else:
                after = R._external_open_events(client, before['next_cursor'], after_click=result.get('ok'))
            result['external_opens'] = {'next_cursor': before['next_cursor'], **after}
        else:
            result['external_opens'] = before
    if result.get('ok') and info.get('expect') is not None:
        try:
            if not current:
                observed = fail('html_field_unavailable', 'The original HTML connection or helper changed.')
            else:
                with operation_budget(client, info['deadline']):
                    observed = observe_expected(R, client, info, result, execute)
        except service.Failure as exc:
            observed = dict(exc.result, last=info.get('last'))
        except (RuntimeError, OSError):
            observed = fail('html_io_timeout', 'Could not verify the condition after the action.', last=info.get('last'))
        if observed.get('ok'):
            result.update(condition_met=True, observation=observed)
        else:
            result.update(ok=False, condition_met=None if observed.get('code') != 'html_wait_timeout' else False,
                          code=observed.get('code'), error=observed.get('error'), observation=observed)
    if diagnosed:
        result.update(native_sample(R, client, info, phase='uncertain' if uncertain else None))
    result.pop('baseline', None)
    info['finished'] = result
    return result if current else _html_response.historical_result(result)


def uses_condition(item_ref, state, extra):
    return item_ref is not None or any(extra.get(k) is not None for k in ('within', 'expected_value', 'match_by')) or state in VALUE_STATES


def make_condition(item_ref, role, text, state, options):
    condition = dict(item_ref=item_ref, role=role, text=text, state=state)
    condition.update({k: options.get(k) for k in ('selector', 'exact', 'within', 'expected_value', 'match_by')})
    return {k: v for k, v in condition.items() if v is not None}


def validate(action, *, item_ref=None, value=None, request_id=None, text=None, role=None, limit=None,
             cursor=None, state='visible', timeout=5.0, expect=None, action_timeout=None, observe_external=None,
             visible_only=None, ready_timeout=None, diagnostics=None, diagnostics_wait=None,
             diagnostics_stop_on_unmodified=None, **extra):
    extra = {k: v for k, v in extra.items() if v is not None}
    mutating = action in MUTATIONS
    observe = action == 'probe' and uses_condition(item_ref, state, extra)
    target = dict(item_ref=item_ref, text=text, role=role, **{k: extra[k] for k in ('selector', 'exact', 'within') if k in extra})
    error = target_error({k: v for k, v in target.items() if v is not None},
                         READ_ROLES if action == 'context' else ROLES)
    if error is not None:
        return error
    new_flags = (visible_only, ready_timeout, diagnostics, diagnostics_wait, diagnostics_stop_on_unmodified)
    if visible_only is not None and (type(visible_only) is not bool or not mutating or not extra.get('selector') or item_ref is not None):
        return fail('invalid_arguments', 'visible_only requires a boolean and a CSS selector for click, set or focus.')
    if ready_timeout is not None and (not mutating or not seconds_valid(ready_timeout, 3600)):
        return fail('invalid_arguments', 'ready_timeout must be a number from 0 to 3600 seconds for click, set or focus.')
    if any(v is not None for v in (diagnostics, diagnostics_wait, diagnostics_stop_on_unmodified)):
        if (action not in ('click', 'set') or type(diagnostics) is not bool
                or diagnostics_wait is not None and not seconds_valid(diagnostics_wait, 60)
                or diagnostics_stop_on_unmodified is not None and type(diagnostics_stop_on_unmodified) is not bool
                or diagnostics is not True and (diagnostics_wait is not None or diagnostics_stop_on_unmodified is not None)):
            return fail('invalid_arguments', 'Use diagnostics=true for click or set with an optional diagnostics_wait (0..60 seconds) and boolean diagnostics_stop_on_unmodified.')
    error = expectation_error(expect, action_timeout, additional_wait=bool(ready_timeout or diagnostics))
    if error is not None:
        return error
    if request_id is not None:
        if extra or not mutating or any(x is not None for x in (item_ref, value, text, role, expect, action_timeout, observe_external, *new_flags)):
            return fail('invalid_arguments', 'Pass request_id alone to retrieve the previous action result.')
    elif mutating and not has_target(target):
        return fail('invalid_arguments', 'Supply item_ref or criteria selecting one HTML control.')
    if action == 'set' and not request_id:
        if (value is not None) + ('checked' in extra) + ('values' in extra) != 1:
            return fail('invalid_arguments', 'Supply exactly one of value, values or checked.')
        if 'checked' in extra and (type(extra['checked']) is not bool or
                extra.keys() - {'checked', 'selector', 'within', 'exact'}):
            return fail('invalid_arguments', 'Use checked alone with the addressed checkbox or radio button.')
        if 'old_text' in extra and (not extra['old_text'] or value is None or
                extra.keys() & {'values', 'checked', 'append', 'setter', 'match_by', 'after_input'}):
            return fail('invalid_arguments', 'Use a nonempty old_text with the replacement value.')
        if 'values' in extra:
            values = extra['values']
            if (extra.keys() & {'append', 'setter', 'after_input'} or not isinstance(values, list) or len(values) > 500
                    or not all(type(v) is str and len(v) <= 16384 for v in values) or len(values) != len(set(values))
                    or sum(map(len, values)) > 65536):
                return fail('invalid_arguments', 'Use values with up to 500 distinct strings for a multiple select.')
    if 'allow_generic' in extra and (action != 'click' or not extra.get('selector')):
        return fail('invalid_arguments', 'allow_generic requires a click by selector.')
    if extra.get('validate_form') and (extra.get('mode') == 'mouse' or extra.get('allow_generic')):
        return fail('invalid_arguments', 'Use validate_form with a native submit button and direct click.')
    if action == 'context' and cursor is not None and (extra or not cursor
                                                       or any(x is not None for x in (text, role, limit, item_ref))):
        return fail('invalid_arguments', 'Use next_cursor as cursor with the same HTML field, without presentation, filters or limit.')
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 100):
        return fail('invalid_limit', 'limit must be from 1 to 100.')
    selector = extra.get('selector')
    if 'options_for' in extra and (not extra['options_for'] or role or text or item_ref or
                                   extra.keys() - {'options_for', 'selected_only'}):
        return fail('invalid_arguments', 'Use options_for with the HTML field and optional limit only.')
    if 'selected_only' in extra and 'options_for' not in extra:
        return fail('invalid_arguments', 'Use selected_only with options_for.')
    presentation = extra.get('presentation')
    if action == 'file_selection' or action == 'context' and presentation == 'file_selection':
        if (bool(item_ref) == bool(selector) or extra.keys() - {'presentation', 'selector'}
                or any(v is not None for v in (text, role, cursor, value, request_id))):
            return fail('invalid_arguments', 'Use file_selection with one item_ref or selector and an optional limit.')
        return None
    if presentation == 'text' and (role or text or item_ref or
                                   extra.keys() - {'presentation', 'all_matches', 'selector', 'within'}):
        return fail('invalid_arguments', 'Text presentation accepts a selector, all_matches and a page limit.')
    if action == 'context' and item_ref is not None and extra.get('attrs') is True:
        if extra.keys() != {'attrs'} or text is not None or role is not None or cursor is not None:
            return fail('invalid_arguments', 'Read one HTML item with item_ref and attrs=true without other filters or presentations.')
    elif action == 'context' and (presentation in PROJECTIONS or any(k in extra for k in ('columns', 'areas', 'header')) or item_ref):
        error = projection_error(presentation, extra, item_ref=item_ref, text=text, role=role)
        if error is not None:
            return error
    if 'all_matches' in extra and extra.get('presentation') != 'text':
        return fail('invalid_arguments', 'all_matches requires text presentation.')
    if 'include_hidden' in extra and (not selector or action != 'context' or text or role):
        return fail('invalid_arguments', 'Use include_hidden with a CSS selector alone.')
    presence = state in ('attached', 'detached')
    if action == 'probe' and not observe and (not (role or text or selector) or state not in LEGACY_STATES
                              or (presence and (not selector or role or text))):
        return fail('invalid_arguments', 'Wait by text, role or selector. attached/detached require selector alone.')
    if observe:
        condition = make_condition(item_ref, role, text, state, extra)
        error = condition_error(condition)
        if error is not None:
            return error
    if 'submitter_ref' in extra and (not extra['submitter_ref'] or extra.get('after_input') != 'submit'):
        return fail('invalid_arguments', 'submitter_ref requires after_input=submit.')

    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 3600:
        return fail('invalid_timeout', 'timeout must be between 0 and 3600 seconds.')


_PUBLIC_ACTION = {
    'get_html_context': 'context', 'click_html_element': 'click', 'set_html_value': 'set',
    'focus_html_element': 'focus', 'wait_html_element': 'probe',
}


def public_error(name, arguments):
    from _list_settings import public_error as list_error
    invalid = list_error(name, arguments)
    if invalid is not None:
        return invalid
    if name == 'get_html_diagnostics':
        collapsed = arguments.get('include_collapsed')
        if collapsed is not None and (type(collapsed) is not bool or arguments.get('operation') != 'history'):
            return fail('invalid_arguments', 'include_collapsed accepts a boolean and requires operation=history.')
    if name == 'get_html':
        from _html_documents import get_html_error
        return get_html_error(arguments)
    if name == 'download_html_file':
        from _html_documents import download_error
        return download_error(arguments)
    if name == 'click_html_point':
        request = arguments.get('request_id')
        if request is not None:
            if (not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request)
                    or any(arguments.get(k) is not None for k in ('ref', 'key', 'handle', 'timeout', 'screenshot_id', 'x', 'y'))):
                return fail('invalid_arguments', 'Use request_id alone to read the HTML point result.', clicked=False)
            return None
        screenshot = arguments.get('screenshot_id')
        if (not (arguments.get('ref') or arguments.get('key') and arguments.get('handle'))
                or not isinstance(screenshot, str) or not re.fullmatch('[a-f0-9]{32}', screenshot)
                or any(type(arguments.get(axis)) is not int or arguments[axis] < 0 for axis in ('x', 'y'))):
            return fail('invalid_arguments', 'Use the HTML field reference, screenshot_id, and nonnegative integer x and y.',
                        clicked=False)
        if arguments.get('timeout') is not None and not action_timeout_valid(arguments['timeout']):
            return fail('invalid_arguments', 'Use a positive timeout of at most 3600 seconds.', clicked=False)
        return None
    if name == 'select_html_file':
        request = arguments.get('request_id')
        targets = {k: arguments.get(k) for k in ('item_ref', 'selector')}
        if request is not None:
            if (not isinstance(request, str) or not re.fullmatch('[a-f0-9]{32}', request)
                    or any(arguments.get(k) is not None for k in (*targets, 'ref', 'key', 'handle', 'timeout', 'filename'))):
                return fail('invalid_arguments', 'Use request_id alone to read a file selection result.')
            return None
        if not arguments.get('ref') and not (arguments.get('key') and arguments.get('handle')):
            return fail('invalid_arguments', 'Supply the HTML field reference.')
        filename, timeout = arguments.get('filename'), arguments.get('timeout')
        if not isinstance(filename, str) or not filename or len(filename) > 32767:
            return fail('invalid_arguments', 'Supply filename as an absolute local path.')
        if timeout is not None and not action_timeout_valid(timeout):
            return fail('invalid_arguments', 'Use a positive timeout of at most 3600 seconds.')
        if not any(targets.values()):
            return fail('invalid_arguments', 'Use one item_ref or selector for the file input.')
        return target_error(targets)
    if name == 'get_html_screenshot':
        if ('timeout' in arguments and arguments['timeout'] is not None and not action_timeout_valid(arguments['timeout'])
                or arguments.get('activate') is not None and type(arguments['activate']) is not bool
                or arguments.get('scale') is not None and (type(arguments['scale']) is not int
                                                           or not 25 <= arguments['scale'] <= 100)):
            return fail('invalid_arguments', 'Use scale from 25 to 100, a boolean activate and a positive timeout of at most 3600 seconds.')
        return target_error(dict(item_ref=arguments.get('item_ref'), selector=arguments.get('selector')))
    if name == 'wait_html_page':
        element = arguments.get('element')
        return condition_error(element) if element is not None else None
    action = _PUBLIC_ACTION.get(name)
    if action is None:
        return None
    options = {k: v for k, v in arguments.items()
               if k not in ('action', 'ref', 'key', 'handle', 'connection_id', 'save_as_snapshot', 'snapshot_id', 'result_mode', 'check') and v is not None}
    if name == 'wait_html_element' and any(k in options for k in ('page_title', 'page_url', 'previous_document')):
        if options.keys() - {'page_title', 'page_url', 'previous_document', 'timeout', 'state'} or options.get('state', 'visible') != 'visible':
            return fail('invalid_arguments', 'Wait for either a page or an element.')
        return None
    if name in ('click_html_element', 'set_html_value', 'focus_html_element') and 'timeout' in options:
        options['action_timeout'] = options.pop('timeout')
    if name == 'get_html_context':
        invalid = _html_context_snapshots.argument_error(arguments)
        if invalid is not None or arguments.get('snapshot_id') is not None:
            return invalid
        options.pop('timeout', None)  # A time budget, not a projection filter.
    if name == 'get_html_context' and options.get('presentation') == 'page' and set(options) != {'presentation'}:
        return fail('invalid_arguments', 'Use page presentation with the field reference and optional timeout only.')
    return validate(action, **options)


def run(R, c, action, key, handle, **options):
    with _html_context_snapshots.bound_transport(c):
        return _run(R, c, action, key, handle, **options)


def _run(R, c, action, key, handle, *, item_ref=None, value=None, request_id=None, text=None, role=None,
        limit=None, cursor=None, state='visible', timeout=5.0, transfer_target=None, strict_pages=False,
        expect=None, action_timeout=None, observe_external=None, page_coordinates=False, context_request=None,
        visible_only=None, ready_timeout=None, diagnostics=None, diagnostics_wait=None,
        diagnostics_stop_on_unmodified=None, read_timeout=None, **extra):
    extra = {k: v for k, v in extra.items() if v is not None}
    if read_timeout is not None and (action not in ('context', 'page', 'file_selection')
                                     or not action_timeout_valid(read_timeout)):
        return fail('invalid_timeout', 'Use a positive timeout of at most 3600 seconds for HTML context reading.')
    error = validate(action, item_ref=item_ref, value=value, request_id=request_id, text=text, role=role,
                     limit=limit, cursor=cursor, state=state, timeout=timeout, expect=expect,
                     action_timeout=action_timeout, observe_external=observe_external, visible_only=visible_only,
                     ready_timeout=ready_timeout, diagnostics=diagnostics, diagnostics_wait=diagnostics_wait,
                     diagnostics_stop_on_unmodified=diagnostics_stop_on_unmodified, **extra)
    if error is not None:
        return error
    if request_id is not None and (key is not None or handle is not None):
        return fail('invalid_arguments', 'Pass request_id alone to retrieve the previous action result.')
    if request_id is None and (not key or not handle):
        return fail('invalid_arguments', 'Supply the HTML field reference.')
    if 'values' in extra:
        extra.setdefault('match_by', 'value')
    waiting_ready = bool(ready_timeout)
    read_attrs = action == 'context' and item_ref is not None and extra.get('attrs') is True
    strict_target = bool(read_attrs or visible_only or waiting_ready)
    strict_receipt = bool(visible_only or waiting_ready or diagnostics)
    if read_attrs:
        extra['item_attrs'] = True
        page_coordinates = False
    if visible_only:
        extra['visible_only'] = True
    if strict_target:
        extra['strict_target'] = True
    mutating = action in MUTATIONS or action in ('file_stage', 'file_apply', 'point_apply')
    observe = action == 'probe' and uses_condition(item_ref, state, extra)
    condition = make_condition(item_ref, role, text, state, extra) if observe else None
    if R._state.get('rec_active') is True:
        return fail('execution_not_recordable', 'Finish XML scenario recording before accessing an HTML field.')
    pending = vars(c).get('_service_pending') or {}
    if pending.get('mode') == 'html_dom' and pending.get('_transport_stamp') not in (None, _html_response.transport_stamp(c)):
        c._service_pending = None
        pending = {}
    if pending and request_id is None and (pending.get('mode') != 'html_dom' or pending.get('html_action')):
        return fail('execution_pending', 'Retrieve the previous helper request before starting another action.',
                    request_id=pending.get('point_request') or pending.get('file_request') or pending['request_id'])
    old = getattr(c, '_io_deadline', None)
    budget = (read_timeout if read_timeout is not None else
              timeout if action == 'probe' and timeout else
              action_timeout or composition_budget(ready_timeout, diagnostics, diagnostics_wait))
    start = time.monotonic()
    deadline = start + budget
    if old is not None:
        deadline = min(deadline, old)
    c._io_deadline = deadline
    ready_deadline = None
    if waiting_ready:
        admitted_until = READY_DEADLINE.get()
        ready_deadline = min(deadline, start + ready_timeout if admitted_until is None else admitted_until)
    last = None
    info = None
    try:
        def readiness_expired():
            return waiting_ready and time.monotonic() >= ready_deadline

        def check_pending_input():
            error = R._check_pending_text_input(c)
            if error is not None:
                return error
            if waiting_ready and (vars(c).get('_pending_text_input') or vars(c).get('_pending_text_value')):
                return fail('pending_input', 'Finish or cancel the pending input before changing the HTML control.')

        def execute(options):
            if not _html_context_snapshots.transport_valid(c):
                raise service.HtmlTransportChanged('html_field_unavailable', 'The HTML connection changed.')
            if context_request is not None:
                options['context_request'] = dict(context_request, remaining_ms=max(1, int(1000*remaining(min(deadline,c._io_deadline)))-150))
            admission = ({'strict_receipt': True, 'ready_deadline': ready_deadline}
                         if strict_receipt and options.get('action') == action else {})
            return service.execute(R, c, mode='html_dom', context='client', options=options,
                                   check_permissions=False, timeout=remaining(min(deadline, c._io_deadline)),
                                   **admission,
                                   **({'page_coordinates': True} if page_coordinates and options.get('action') == 'context' else {}))

        if request_id is not None:
            info = vars(c).get('_html_followups', {}).get(request_id)
            if info is not None and info['options']['action'] != action:
                info = None
            result = receipt(c, action, request_id, execute)
            if info is not None and result.get('code') != 'request_unavailable':
                _html_response.receipt_origin(c, info.get('_html_transport'), witness=info.get('origin'),
                                              strict=bool(info.get('strict_receipt')))
                return finish_action(R, c, request_id, result, info, execute)
            return result
        if pending:
            drained = execute(dict(action='receipt'))
            if drained.get('code') != 'previous_execution_completed':
                return drained

        if readiness_expired():
            return ready_timed_out(action, last)
        owner = fields.owner(R, key)
        remaining(deadline)
        obj = fields.live(R, c, dict(key=key, handle=handle))
        if not owner or obj.get('type') != 'HTMLDocumentField' or not obj.get('name'):
            return fail('unsupported_element_type', 'Use a managed form HTML-document field.')
        if readiness_expired():
            return ready_timed_out(action, last)
        if vars(c).get('_testpilot_service') is None and '_html_response_request_lock' in vars(c):
            # Negotiate before binding a freshly addressed HTML operation, not
            # after composing an unbound request inside the execution service.
            helper,_=service.discover(R,c)
            if helper is None:
                raise service.Failure('helper_not_ready','Launch the client with the configured Testpilot processing enabled.')
            if readiness_expired():
                return ready_timed_out(action, last)
        if not vars(c).get('_html_namespace'):
            c._html_namespace = uuid.uuid4().hex
        options = dict(action=action, form_id=owner.rsplit('[', 1)[1][:-1], field=obj['name'],
                       session=c._html_namespace, item_ref=item_ref, value=value,
                       text=text, role=role, limit=limit or 50, cursor=cursor, **extra)
        options.update(_html_context_snapshots.binding(c,key,handle))
        if strict_target and not options.get('helper_instance'):
            return fail('helper_version_mismatch', 'The connected helper lacks the requested HTML operation.')
        attrs_origin = _html_response.origin(c) if read_attrs else None
        if read_attrs:
            _html_response.receipt_origin(c, attrs_origin[0], witness=attrs_origin, strict=True)
        if action == 'probe':
            options.update(state=state, once=timeout == 0)
            if observe:
                options = observation_options(options, condition)
        if extra.get('selector') and re.fullmatch(r'#[A-Za-z_][A-Za-z0-9_-]{0,62}', extra['selector']):
            options['simple_id_selector'] = True
        if mutating:
            error = check_pending_input()
            if error:
                return error
            if readiness_expired():
                return ready_timed_out(action, last)
            if expect is not None or observe_external or strict_receipt:
                if expect is not None:
                    options['expect'] = expect
                info = dict(key=key, handle=handle, owner=owner, options=options, expect=expect, deadline=deadline)
                info['_html_transport'] = _html_response.transport_stamp(c)
                if strict_receipt:
                    info.update(strict_receipt=True, origin=_html_response.origin(c),
                                diagnostics=bool(diagnostics),
                                diagnostics_wait=2. if diagnostics_wait is None else diagnostics_wait)
                if observe_external:
                    info['external'] = R._external_open_events(c, None, before_click=True,
                                                               **({'bounded': True} if strict_receipt else {}))
        first_attempt = True
        while True:
            if readiness_expired():
                return ready_timed_out(action, last)
            if waiting_ready and not first_attempt:
                fields.live(R, c, dict(key=key, handle=handle))
                if readiness_expired():
                    return ready_timed_out(action, last)
                error = check_pending_input()
                if error:
                    return error
                if readiness_expired():
                    return ready_timed_out(action, last)
            first_attempt = False
            error = accessible(R, c, owner, key, handle, mutating, strict_pages or action=='page_preview')
            if error:
                return error
            if readiness_expired():
                return ready_timed_out(action, last)
            if transfer_target is not None:
                transfer_target.update(dict(_html_context_snapshots.address_options(options), action=options['action']))
            if diagnostics and diagnostics_stop_on_unmodified and info['diagnostics_wait']:
                try:
                    info['modified_form'] = native_diagnostics.modified_form(R, c, key)
                except (tc1c.OperationError, OSError, RuntimeError):
                    info['modified_form'] = None
                if vars(c).get('_pending', 0):
                    return fail('html_io_timeout', 'The form state could not be read before dispatch.', **not_dispatched(action))
            if waiting_ready:
                left = ready_deadline - time.monotonic()
                if left <= 0:
                    return ready_timed_out(action, last)
                options['ready_ms'] = max(1, int(1000 * left))
            if strict_receipt and not _html_response.origin_current(c, info['origin']):
                return fail('html_field_unavailable', 'The HTML connection or helper changed before dispatch.')
            reply = execute(options)
            result = unpack(reply, options)
            if waiting_ready and ready_refusal(reply, options) is not None:
                last = dict(code=result['reason'], error=result['error'], document_id=result.get('document_id'))
                if result.get('document_id') is not None:
                    options['expected_document'] = result['document_id']
                if result['code'] == 'html_ready_timeout' or time.monotonic() >= ready_deadline:
                    return ready_timed_out(action, last)
                time.sleep(min(.1, max(0., ready_deadline - time.monotonic())))
                continue
            if context_request is None and result.get('ok'):
                _html_context_snapshots.observe_document(c,key,handle,result.get('document_id'))
            if action == 'context' and (context_request is not None or read_attrs) and result.get('ok'):
                fields.live(R,c,dict(key=key,handle=handle))
                error=accessible(R,c,owner,key,handle,False,strict_pages)
                if error: return error
                if not _html_context_snapshots.transport_valid(c):
                    return fail('html_context_delivery_lost', 'The HTML connection changed before delivery.')
                if read_attrs and not _html_response.origin_current(c, attrs_origin):
                    return fail('html_field_unavailable', 'The original HTML field or helper changed.')
            if action == 'context' and context_request is None:
                result = _html_response.extract_coordinates(c, result, requested=page_coordinates)
            if info is not None:
                return finish_action(R, c, reply.get('request_id'), result, info, execute)
            if action != 'probe':
                return result
            remaining(deadline)
            if result.get('ok'):
                if observe:
                    options['expected_document'] = result['document_id']
                    if result.get('scope_ref'):
                        options['condition'] = dict(options['condition'], within={'item_ref': result['scope_ref']})
                    last = {k: v for k, v in result.items() if k != 'ok'}
                    if result['condition_met']:
                        return dict(ok=True, state=state, **last)
                else:
                    options['document'] = result['document']
                    last = dict(found=result['found'])
                    if result['found'] == (state in ('visible', 'attached')):
                        return dict(ok=True, state=state, **last)
            elif result.get('code') == 'html_document_not_ready' and not options.get('document'):
                if last is None:
                    last = dict(code=result['code'])
            elif observe and waiting_for_scope(result, options['condition']):
                if isinstance(result.get('document_id'), str):
                    options.setdefault('expected_document', result['document_id'])
                if last is None:
                    last = dict(code=result['code'], document_id=result.get('document_id'))
            else:
                return dict(result, last=last) if last is not None else result
            if not timeout or deadline <= time.monotonic():
                break
            time.sleep(min(.1, remaining(deadline)))
            if deadline <= time.monotonic():
                break
    except fields.Failure as exc:
        return dict(ok=False, **fields.error(exc))
    except service.Failure as exc:
        pending = vars(c).get('_service_pending') or {}
        if mutating and pending.get('html_action') == action and (request_id is None or pending.get('request_id') == request_id):
            if info is not None:
                remember_followup(c, pending['request_id'], info)
            result = dict(exc.result, request_id=pending['request_id'], may_be_running=True)
            if info is not None and info.get('strict_receipt'):
                return finish_action(R, c, pending['request_id'], result, info, execute)
            return result
        if waiting_ready and exc.result.get('code') == 'html_ready_timeout':
            return ready_timed_out(action, last)
        if action == 'probe' and last is not None:
            return dict(exc.result, last=last)
        raise
    except TimeoutError:
        if waiting_ready or last is None or getattr(c, '_pending', 0):
            return fail('html_io_timeout', 'The HTML field state could not be read before the deadline.', last=last)
    except (tc1c.OperationError, OSError, RuntimeError):
        pending = vars(c).get('_service_pending') or {}
        if mutating and pending.get('html_action') == action and (request_id is None or pending.get('request_id') == request_id):
            if info is not None:
                remember_followup(c, pending['request_id'], info)
            result = fail('html_action_uncertain', 'The helper reply is unavailable. Retrieve the result by request_id.',
                          request_id=pending['request_id'], may_be_running=True)
            if info is not None and info.get('strict_receipt'):
                return finish_action(R, c, pending['request_id'], result, info, execute)
            return result
        raise
    finally:
        c._io_deadline = old
    return fail('html_wait_timeout', 'The HTML condition was not observed within the timeout.', last=last)
