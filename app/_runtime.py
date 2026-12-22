# -*- coding: utf-8 -*-
"""Shared 1C operations for the Python API and MCP adapter.
Инструменты поверх tc1c.TestClient. На Windows для NTLM используется SSPI.
"""
import re, os, sys, glob, socket, time, base64, subprocess, inspect, typing, functools, threading, json, hashlib
from contextvars import ContextVar
from contextlib import nullcontext
from pydantic import ConfigDict, StrictBool, StrictFloat, StrictInt
from typing_extensions import TypedDict
import tc1c
import guids as G
import _response
import _refs
import _collection
import _connections
import _screenshots
import _artifacts
import _window_geometry
import _field_batches as _batches
import _snapshots
import _snapshot_tables
import _form_context
import _form_observation
import _snapshot_delivery
import _snapshot_history
import _action_diagnostics
import _action_observation
import _protocol_stats
import _row_search
import _row_navigation
import _row_boundary
import _navigation_links
import _table_reading
import _table_details
import _table_row_data
import _find_pages
import _element_observation
import _element_search
import _command_interface
import _user_messages
import _list_search
import _list_search_state
import _list_settings
import _value_selection
import _multi_value_selection
import _selection_proof
import math
import _advanced_batches
import _selection_recording
import _scenario_recording
import _scenario_draft
import _scenario_draft_capture
import _scenario_uilog
import _scenario_replay
import _scenario_checks
import _call_logging
import _profiles
import _code_execution
import _html_documents
import _html_history
import _html_dom
import _html_response
import _html_context_snapshots
import _html_capture
import _html_file_picker
import _html_point
import _client_shutdown
import _document_exports
import _document_export_pages
import _list_output
import _launch_config
import _startup_diagnostics
import _connection_readiness
import _checks
import _ui_operations
import _ui_dialogs
import _file_dialogs
import _ui_sequences
import _window_closing
import _reference_state
import _report_settings
import _minor_ui
import _context_menu
import _row_selection
import _diagnostic_reads
# Минимальная версия платформы 1С: по инструменту и по GUID метода (для воспроизведения
# сценариев, где метод известен только по GUID).
try:
    from tool_versions import TOOL_MIN_VERSION, GUID_MIN_VERSION
except Exception:
    TOOL_MIN_VERSION = {}; GUID_MIN_VERSION = {}

# ---- middle-байты (маркеры результата / особые) ----
RS   = tc1c.RES_SCALAR                 # e1      — скаляр/булево
RC   = tc1c.RES_COLLECTION             # e04b55  — коллекция
CHILD_MIDDLE = b'\xe1' + b'\x81' * 7   # GetChildObjects без фильтра
FIND_MIDDLE = b'\xe1\x82' + b'\x81' * 6  # FindObjects: рекурсивный поиск без фильтра
HTML_READ    = b'\xe1\xcb\x55'         # GetDocumentHTML
CHOICE_READ  = b'\xe2\xcb\x55'         # GetChoiceListPresentation (kind=read818)
PERF_MIDDLE  = tc1c.PERF_MIDDLE
PERF_CLEAR   = tc1c.PERF_CLEAR
CANCEL_EDIT_MID = b'\xe2'              # ОтменаРедактирования=Истина в кадре действия (e1=Ложь)
ERR_MIDDLE   = b'\xe0\x41'             # GetCurrentErrorInfo (pad=4)
REC_START    = b'\xe1\x81'             # StartUILogRecording (read818)
REC_FINISH   = b'\xe5\x81'             # FinishUILogRecording (read818)
# захваченная дата «следующего месяца» (ПерейтиНаМесяцВперед = GotoDate с датой)
CAL_MONTH_DATE = bytes.fromhex('f100b073f89b450200')

_state = _connections.State()
_pool = _connections.Pool(_state)
_snapshot_store = _snapshots.Store()
_document_export_store = _document_export_pages.Store()
_html_point_store = _html_point.Store()
SCREENSHOTS = os.environ.get('TC1C_SCREENSHOTS', 'true').strip().lower() not in ('false', '0', 'no', 'off')
LOGGING = _call_logging.enabled('TC1C_LOGGING')
_log_store = _call_logging.Store() if LOGGING else None
_log_auto_start = LOGGING and _call_logging.enabled('TC1C_LOG_AUTO_START', 'false')

# A direct Python session owns its pool and snapshots. Context-local routing also
# allows it to coexist with MCP and other Python sessions in the same process.
_execution = ContextVar('testpilot_execution', default=None)
_compatible_origin = ContextVar('compatible_scenario_connection', default=None)
_compatible_deadline = ContextVar('compatible_scenario_deadline', default=None)
_compatible_raw = ContextVar('compatible_scenario_raw', default=False)
_native_window_fallback = ContextVar('testpilot_native_window_fallback', default=True)
_format_result = None


def _address_mode():
    return 'off' if _execution.get() is not None or _compatible_raw.get() else _response.REF_MODE


def _connection_pool():
    context = _execution.get()
    return context.pool if context is not None else _pool


def _snapshot_storage():
    context = _execution.get()
    return context.snapshots if context is not None else _snapshot_store


def _document_export_storage():
    context = _execution.get()
    return context.document_exports if context is not None else _document_export_store


def _html_point_storage():
    context = _execution.get()
    return context.html_points if context is not None else _html_point_store


def _journal_store():
    context = _execution.get()
    return context.logs if context is not None else _log_store


def _deliver(result, *, addrs=False):
    if _execution.get() is not None or _format_result is None or _compatible_raw.get():
        return result
    return _format_result(result, addrs=addrs)


def _state_presentation_envelope(result, structured):
    if structured is True and isinstance(result,dict) and result.get('ok') is not True:
        return dict(result,state_status='unavailable',presentation=None)
    return result


def _with_state_presentation_envelope(fn):
    signature=inspect.signature(fn)
    @functools.wraps(fn)
    def wrapped(*args,**kwargs):
        requested=signature.bind(*args,**kwargs).arguments.get('structured')
        return _state_presentation_envelope(fn(*args,**kwargs),requested)
    return wrapped


class Runtime:
    """Resources for one Python client. Operations still use the common handlers."""
    def __init__(self):
        self.legacy = _connections.empty_state()
        self.pool = _connections.Pool(_state, limit=1, legacy=self.legacy)
        self.snapshots = _snapshots.Store()
        self.document_exports = _document_export_pages.Store()
        self.html_points = _html_point.Store()
        self.logs = _log_store
        self.artifacts = None
        from weakref import WeakSet
        self.pdf_journals = WeakSet()
        self._elements = WeakSet()  # Only live Python wrappers, never a history of addresses.

    def call(self, action, arguments):
        with _element_observation.python_observations(sys.modules[__name__],self):
            return self._call(action,arguments)

    def _call(self, action, arguments):
        if action in _diagnostic_reads.ACTIONS:
            token = _execution.set(self)
            try:
                with _state.bind(self.legacy):
                    return _diagnostic_reads.dispatch(sys.modules[__name__], action, arguments)
            finally:
                _execution.reset(token)
        if action in _navigation_links.ACTIONS:
            return _navigation_links.dispatch(action, arguments)
        invalid = _scenario_uilog.arguments_error(sys.modules[__name__], action, arguments)
        if invalid is not None:
            return invalid
        if _scenario_uilog.is_local(action, arguments):
            token = _execution.set(self)
            try:
                with _state.bind(self.legacy):
                    return _scenario_uilog.local(sys.modules[__name__], action, arguments)
            finally:
                _execution.reset(token)
        if _reference_state.extended(action, arguments):
            token = _execution.set(self)
            try:
                with _state.bind(self.legacy):
                    return _reference_state.execute(sys.modules[__name__], action, arguments)
            finally:
                _execution.reset(token)
        request=_ui_operations.REQUEST.get()
        if request is None and _ui_operations.enhanced(action,arguments):
            try:
                request=_ui_operations.prepare(sys.modules[__name__],action,arguments,'off')
            except Exception as exc:
                return _ui_operations.result_error(exc)
        if action in _checks.ACTIONS:
            invalid=_checks.public_error(action,arguments,'off')
            if invalid is not None:return invalid
            if not self.pool.entries:
                return _checks.refusal('not_connected','Connect to or launch a test client first.')
        invalid = _row_arguments_error(action, arguments)
        if invalid is not None:
            return invalid
        group = _ACTION_GROUP[action]
        offline_check = action == 'run_compatible_scenario' and (
            arguments.get('check_only') is True or arguments.get('framework') == 'vanessa')
        point_receipt = action == 'click_html_point' and arguments.get('request_id') is not None
        if (action not in ('connect', 'launch_client', 'list_connections', 'list_profiles', 'list_shortcuts', 'wait_client_ready', 'get_artifact_link')
                and not offline_check and not point_receipt and not self.pool.entries):
            error = {'ok': False, 'code': 'not_connected', 'error': 'Connect to or launch a test client first.'}
            return _state_presentation_envelope(error,arguments.get('structured')) if action=='get_state_presentation' else _row_navigation.zero(action, arguments, error)
        token = _execution.set(self)
        try:
            with _state.bind(self.legacy):
                if request is not None:
                    try:
                        if request.witness is None:_ui_operations.capture(self.pool,request)
                    except Exception as exc:
                        return _ui_operations.result_error(exc)
                    with _ui_operations.admitted(request):
                        return _dispatch_action(_ACTIONS[group], group, dict(action=action, **arguments))
                return _dispatch_action(_ACTIONS[group], group, dict(action=action, **arguments))
        finally:
            _execution.reset(token)

_ACTIONS = {}          # группа -> {действие: функция-обработчик}
_APPLICATION_ROOT = object()

_SPREADSHEET_ACTIONS = frozenset({
    'set_current_area', 'get_current_area_address', 'get_current_area_text',
    'get_area_text', 'get_current_area_field', 'begin_edit_current_area',
    'end_edit_current_area', 'included_in_merged_area', 'text_within_area_bounds',
    'get_doc_area_horizontal_size', 'get_doc_area_vertical_size',
})
_spreadsheet_checked = ContextVar('spreadsheet_checked', default=None)

def _action(group):
    """Пометить функцию действием группы. В MCP она сама НЕ регистрируется: группа публикуется
    одним инструментом (см. _register_groups). В модуле остаётся функция с той же сигнатурой и
    обычными dict, поэтому прямые Python-вызовы и внутренний контур записи работают как раньше.

    Проверка цели оборачивает мутирующее действие, чтобы работать и при вызове через MCP,
    и при прямом Python-вызове, включая запись сценария."""
    def deco(fn):
        name = fn.__name__[3:]
        if name in _diagnostic_reads.ACTIONS:
            @functools.wraps(fn)
            def diagnostic(*args, **kwargs):
                try:
                    arguments = inspect.signature(fn).bind(*args, **kwargs).arguments
                except TypeError as exc:
                    return dict(ok=False,code='invalid_arguments',error=str(exc))
                return _diagnostic_reads.dispatch(sys.modules[__name__], name, arguments, mode='off')
            _ACTIONS.setdefault(group, {})[name] = diagnostic
            return diagnostic
        if name in _navigation_links.ACTIONS or name in _checks.ACTIONS or name in _reference_state.ACTIONS or name in _scenario_recording.LOCAL:
            _ACTIONS.setdefault(group, {})[name] = fn
            return fn  # No connected-client guards for pure, offline conversions.
        target = _verified(fn, name) if name in _VERIFY_ACTIONS else fn
        if name in ('expand', 'collapse', 'can_be_expanded', 'is_expanded',
                    'go_one_level_up', 'go_one_level_down'):
            target = _with_tree_criterion(target)
        if name in _SPREADSHEET_ACTIONS:
            target = _with_spreadsheet_target(target)
        target = _addressed(target, name)
        target = _with_operation_errors(target)
        if name=='get_state_presentation':
            target=_with_state_presentation_envelope(target)
        if name in _row_search.CELL_LIMIT_ACTIONS:
            target = _row_search.with_cell_limit(target, name)
        if name in _table_details.ACTIONS:
            target = _table_details.observed_call(sys.modules[__name__],target)
        if name in _row_navigation.ACTIONS:
            target = _row_navigation.wrap(sys.modules[__name__], target, name)
        _ACTIONS.setdefault(group, {})[name] = target
        return target
    return deco


def _with_operation_errors(fn):
    sig = inspect.signature(fn)
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            client = _state.get('client')
            action = fn.__name__[3:]
            if (client is not None and getattr(client, '_selection_type_session', None)
                    and action not in ('select_value', 'get_value_types', 'get_context', 'read_fields',
                                       'get_list_settings_fields')
                    and action in _LOG_CHANGING):
                arguments=sig.bind(*args,**kwargs).arguments
                if action=='run_scenario':
                    pass  # Inspect the scenario for guarded intents before discarding a choice.
                elif action=='execute_choice_from_menu' and _minor_ui.multiline(arguments.get('index')) and _key_class(arguments.get('key'))=='EditField':
                    pass  # Resolve native spreadsheet vs context path before invalidation.
                elif _minor_ui.strict_address(sys.modules[__name__],action,arguments):
                    result = _minor_ui.pending_choice()
                    if action == 'clear_list_search':
                        result.update(_list_settings.SELECTIVE_NOT_SUBMITTED)
                    return result
                else:
                    _value_selection.invalidate(client)
            if client is not None and vars(client).get('_service_roots'):
                arguments = sig.bind(*args, **kwargs).arguments
                cached_menu = fn.__name__ == 'tc_get_command_interface' and _command_interface.is_cached(
                    client, arguments.get('key'), arguments.get('all_sections'), arguments.get('refresh'))
                if not cached_menu:
                    for name in ('key', 'root_key'):
                        _code_execution.guard(client, None, arguments.get(name))
            result = fn(*args, **kwargs)
        except (_ui_operations.Failure, tc1c.UnsettledAction, tc1c.TemporaryFileAnswerPending) as exc:
            return exc.result()
        except tc1c.OperationError as exc:
            result = exc.result()
        except _ActionRefusal as exc:
            result = exc.details
            if action=='clear_list_search' and sig.bind(*args,**kwargs).arguments.get('search_field') is not None:
                result = dict(result,**_list_settings.SELECTIVE_NOT_SUBMITTED)
        except _code_execution.Failure as exc:
            return exc.result
        if isinstance(result, dict) and result.get('ok') is False:
            bound = sig.bind(*args, **kwargs).arguments
            if fn.__name__[3:] in _action_diagnostics.FAILURE_ACTIONS and not _minor_ui.strict_address(
                    sys.modules[__name__],fn.__name__[3:],bound):
                result = _action_diagnostics.failure(sys.modules[__name__], _state.get('client'),
                    bound.get('key'), bound.get('handle'), result, action=fn.__name__[3:])
            elif fn.__name__[3:] in ('goto_date','calendar_next_month','calendar_next_year','calendar_previous_month','calendar_previous_year'):
                result = _action_diagnostics.type_recommendation(sys.modules[__name__], _state.get('client'),
                    fn.__name__[3:], bound.get('key'), bound.get('handle'), result)
        return result
    return wrapped


def _with_spreadsheet_target(fn):
    """Reject known incompatible editors before observation, input or recording."""
    sig = inspect.signature(fn)
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        key = bound.arguments.get('key')
        c, error = _need_ver(TOOL_MIN_VERSION.get(fn.__name__, '8.3.1'))
        if error:
            return error
        area = bound.arguments.get('area')
        if (fn.__name__ in ('tc_get_area_text', 'tc_get_current_area_text')
                and area and ':' in area and not _guid_available(c, G.INCLUDED_IN_MERGED_AREA)):
            return _range_refused(key, area)
        # MoxelEditField is the spreadsheet's editing subobject, not a tree child.
        kind = 'SpreadsheetDocumentField' if _key_class(key) == 'MoxelEditField' else _kind_of(c, key)
        if kind and kind != 'SpreadsheetDocumentField':
            result = {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                      'kind': kind, 'error': 'This action requires a spreadsheet-document field.'}
            if kind == 'TextDocumentField':
                result['suggested_action'] = 'get_data_presentation'
            elif kind in ('FormattedDocumentField', 'HTMLDocumentField'):
                result['suggested_action'] = 'get_html'
            return result
        # Unknown types are not evidence of incompatibility (older clients/subobjects).
        token = _spreadsheet_checked.set((c, key))
        try:
            return fn(*bound.args, **bound.kwargs)
        finally:
            _spreadsheet_checked.reset(token)
    return wrapped

class _TreeCriterionError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _tree_criteria(c, key, pairs):
    """Translate unambiguous column names/titles to the titles used by 1C row criteria."""
    if not pairs:
        return []
    if _key_class(key) != 'Table':
        raise _TreeCriterionError('invalid_table', 'Row criteria require a table.')
    for column, value in pairs:
        if not isinstance(column, str) or not column or value is None:
            raise _TreeCriterionError('invalid_row_criterion', 'Supply both row_column and row_value.')
    # The table address is known: its GetChildObjects is available from 8.3.1.
    # Resolving a name to a title is required for the native row criterion.
    columns = _table_columns(c, key)
    if not columns:
        raise _TreeCriterionError('columns_unavailable', 'The table columns could not be read.')
    result = []
    for column, value in pairs:
        matches = [o for o in columns if column in (o.get('name'), o.get('title'))]
        if not matches:
            raise _TreeCriterionError('column_not_found', 'Use a column name or title returned by find_objects for this table.')
        if len(matches) != 1 or not matches[0].get('title') or sum(
                o.get('title') == matches[0]['title'] for o in columns) != 1:
            raise _TreeCriterionError('ambiguous_column', 'The row criterion does not identify a unique column.')
        title = matches[0]['title']
        if any(t == title for t, _ in result):
            raise _TreeCriterionError('ambiguous_column', 'The row criterion repeats the same column.')
        result.append((title, value))
    return result


_TREE_FIELDS_ACTIONS=frozenset(('expand','collapse','go_one_level_up','go_one_level_down'))


def _tree_fields_error(action,args):
    if action not in _TREE_FIELDS_ACTIONS:return None
    fields=args.get('fields')
    if fields is not None and (not isinstance(fields,dict) or not 1<=len(fields)<=32 or
            any(not isinstance(k,str) or not k or not isinstance(v,str) for k,v in fields.items()) or
            args.get('row_column') is not None or args.get('row_value') is not None):
        return dict(ok=False,code='invalid_row_criterion',error='Use fields={column name or title: text} (1..32 columns), or row_column and row_value, not both.')


def _with_tree_criterion(fn):
    sig = inspect.signature(fn)
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        b = sig.bind(*args, **kwargs)
        column, value = b.arguments.get('row_column'), b.arguments.get('row_value')
        fields=b.arguments.get('fields')
        error=_tree_fields_error(fn.__name__[3:],b.arguments)
        if error:return error
        if fields is not None:
            try:b.arguments['fields']=dict(_tree_criteria(_need(),b.arguments['key'],list(fields.items())))
            except _TreeCriterionError as exc:return dict(ok=False,code=exc.code,error=str(exc))
        elif column is not None or value is not None:
            key = b.arguments.get('key')
            try:
                b.arguments['row_column'] = _tree_criteria(_need(), key, [(column, value)])[0][0]
            except _TreeCriterionError as exc:
                return {'ok': False, 'target': key, 'code': exc.code, 'error': str(exc)}
        # Normalize before observation, so diagnostics measure the same row as the action.
        return fn(*b.args, **b.kwargs)
    return wrapped


class _ActionRefusal(RuntimeError):
    def __init__(self, result):
        super().__init__(result['error'])
        self.details = result


def _version_refusal(action, minv, cur):
    result = {'ok': False, 'code': 'unsupported_platform_version',
              'error': 'this method needs 1C platform %s+, connected to %s' % (minv, cur),
              'available_since': minv, 'connected_version': cur}
    alternatives = {
        'tc_get_current_row': ('get_cell_text', 'Read the current row with get_cell_text and a column name; use read_rows for the table.'),
        'tc_select_row': ('goto_row', 'Use goto_row with toggle_selection=true to toggle the current row.'),
        'tc_deselect_row': ('goto_row', 'Use goto_row with toggle_selection=true to toggle the current row.'),
        'tc_deselect_all_rows': ('goto_row', 'Use goto_row without a search condition to leave only the current row selected.'),
    }
    if action in alternatives:
        result['suggested_action'], result['message'] = alternatives[action]
    return result


def _need():
    """Подключённый клиент. Заодно сверяет версию ПОДКЛЮЧЕНИЯ с минимальной версией
    вызывающего инструмента (TOOL_MIN_VERSION): старому клиенту нельзя слать неизвестный
    GUID — он не отвечает, и вызов висит до таймаута сокета."""
    if not _state['client']:
        raise RuntimeError('not connected — call tc_connect first')
    c = _state['client']
    action = sys._getframe(1).f_code.co_name
    minv = TOOL_MIN_VERSION.get(action)
    cur = _conn_ver(c)
    if minv and _vt(cur) and _vt(minv) and _vt(cur) < _vt(minv):
        raise _ActionRefusal(_version_refusal(action, minv, cur))
    return c

def _vt(s):
    try: return tuple(int(x) for x in str(s).split('.')[:3])
    except Exception: return ()

# Методы, после которых активное окно может смениться (открылась форма/диалог, закрылось
# окно): кэш window_key после них недействителен — иначе следующая команда уйдёт старому окну.
_WINDOW_CHANGING = {G.CLICK, G.CLICK_FIELD, G.CLICK_DECORATION, G.CLICK_CI, G.START_CHOOSING, G.OPEN_FIELD, G.CREATE, G.CHOOSE_ROW,
                    G.CLICK_HTML_DOC_HYPERLINK, G.CLICK_FORMATTED_DOC_HYPERLINK,
                    G.CLICK_FORMATTED_STRING_HYPERLINK, G.DELETE_ROW, G.COPY_ROW,
                    G.SWITCH_ROW_DELETE_MARK, G.EXECUTE_COMMAND, G.CLOSE,
                    G.GOTO_NEXT_WINDOW, G.GOTO_PREVIOUS_WINDOW, G.GOTO_START_PAGE,
                    G.START_CHOOSING_FROM_CHOICE_LIST, G.EXECUTE_CHOICE_FROM_LIST,
                    G.EXECUTE_CHOICE_FROM_MENU, G.EXECUTE_CHOICE_FROM_CHOICE_LIST}

def _key_class(key):
    """Класс объекта из последнего сегмента ключа: '...EditField[Поле]' -> 'EditField'."""
    return _collection.object_class(key)

def _conn_ver(c):
    """Версия платформы этого соединения (аргумент tc_connect, иначе версия по умолчанию)."""
    return getattr(c, 'platform_version', None) or getattr(tc1c.TestClient, 'DEFAULT_VER', '8.3.1')

def _need_ver(minv):
    """Как _need, но с проверкой версии платформы. Возвращает (client, error):
    если метод требует версию новее подключённой — client=None, error=понятный dict
    (иначе вызов недоступного метода приводит к зависанию клиента, напр. 8.5.1 на 8.3.27)."""
    c = _need()
    cur = _conn_ver(c)
    if _vt(cur) and _vt(minv) and _vt(cur) < _vt(minv):
        return None, _version_refusal(sys._getframe(1).f_code.co_name, minv, cur)
    return c, None

# ================= предполётная проверка объекта-цели =======================
# CurrentVisible проверяет наличие и видимость цели до изменения состояния.
# Отказы самой операции дополнительно обрабатываются в TestClient.send_cmd.
VERIFY_TARGET = os.environ.get('TC1C_VERIFY_TARGET', 'true').strip().lower() \
                not in ('false', '0', 'no', 'off')

# Классы объектов, к которым применим CurrentVisible — по одному на каждый тип из справки
# (docs/TOOLS.md, «Применим к типам»); соответствие закреплено тестом, чтобы имя класса не
# разошлось с типом. Для остальных классов кадр НЕ отправляется: неприменимость метода — это
# отсутствие проверки ('unknown'), а не отсутствие объекта.
VERIFY_CLASS_BY_TYPE = {
    'ТестируемоеПолеФормы':                'EditField',
    'ТестируемаяКнопкаФормы':              'Button',
    'ТестируемаяТаблицаФормы':             'Table',
    'ТестируемаяГруппаФормы':              'Group',
    'ТестируемаяДекорацияФормы':           'Decoration',
    'ТестируемоеДополнениеЭлементаФормы':  'Additional',
}
_VERIFY_CLASSES = frozenset(VERIFY_CLASS_BY_TYPE.values())

def _verify_target(c, key, handle):
    """Проверка цели перед действием: (state, visible).

    state — 'present' | 'absent' | 'unknown' | 'off'. 'unknown' означает, что проверка НЕ
    выполнена (выше версии соединения, неприменимый тип, нераспознанный формат ответа). Это не
    «объекта нет»: блокировать действие по 'unknown' нельзя, иначе на платформе 8.3.1–8.3.2 запрет
    получат действия, которые там доступны (CurrentVisible — 8.3.3, click/input_text — 8.3.1).

    visible — True/False/None. Это НЕЗАВИСИМЫЙ факт из ТОГО ЖЕ кадра, а не следствие state:
    существующий объект бывает невидим, и действие по нему принимается, но эффекта не имеет.
    Дополнительного чтения ради видимости не выполняется."""
    if not VERIFY_TARGET:
        return 'off', None
    if not c or not key or _key_class(key) not in _VERIFY_CLASSES:
        return 'unknown', None
    minv = TOOL_MIN_VERSION.get('tc_is_visible')       # источник версии один — tool_versions
    cur = _conn_ver(c)
    if minv and _vt(cur) and _vt(minv) and _vt(cur) < _vt(minv):
        return 'unknown', None
    tr = getattr(c, '_track', None)
    try:
        c._track = None      # диагностический кадр — не действие пользователя, в запись не идёт
        r = c.send_cmd(G.CURRENT_VISIBLE, key, kind='read', middle=RS, handle=handle)
    except tc1c.OperationError as exc:
        return ('absent', None) if exc.status == 7 else ('unknown', None)
    except Exception:
        if tc1c.STRICT_COMPOSITION.get():
            raise
        return 'unknown', None
    finally:
        c._track = tr
    if not r.get('ok'):
        return 'unknown', None       # кадр отказа о состоянии цели не сообщает ничего
    return tc1c.decode_target_state(r['raw']), _bool_from_resp(r['raw'])

# ---- разбор ответа: из кадра ОТКАЗА значений не бывает ---------------------
# В кадре отказа лежит диагностика платформы, из которой декодер достаёт правдоподобную строку.
# Охраняется СТАТУС, а не способ разбора: декодеры у читателей разные (документ — extract_strings,
# строки таблицы — decode_rows). Статус — у КОНКРЕТНОГО кадра, а не итоговый ok операции.

def _rec_reset(*, results=False):
    """Сбросить всё состояние записи сценария: признаков несколько, и рассыпанный сброс уже
    приводил к тому, что «запись идёт» переживала потерю накопленного."""
    _scenario_recording.reset(_state.data(), results=results)


def _body(r):
    """Тело успешного кадра, иначе пусто — там, где разбирает свой код, а не декодер ниже."""
    return r['raw'] if r.get('ok') else b''

def _vals(r, min_len=1):
    """Короткие строки ответа; у отказа — пусто."""
    return tc1c.clean_strings(r['raw'], min_len) if r.get('ok') else []

# Сколько байт 0x20 стоит в ответе перед завершением кадра. Это свойство КОМАНДЫ, а не значения:
# у одной команды число одинаково и для пустого значения, и для одного символа, и для длинной
# строки. Компактную форму читаем только у команд отсюда: для остальных число неизвестно, а
# гадать нельзя — байт значения может совпасть с байтом тега.
_TAIL_PAD = {G.GET_DISPLAYED_TEXT: 1, G.GET_EDIT_TEXT: 1, G.GET_TOOLTIP: 1,
             G.GET_AREA_TEXT: 1, G.GET_CURRENT_AREA_TEXT: 1,
             G.GET_PROPERTY: 2, G.GET_CELL_TEXT: 2}

def _tail_char(raw, cmd):
    """Односимвольное значение из компактной формы хвоста ответа на команду `cmd`.
    Непечатный байт значением не считаем."""
    b = tc1c.decode_tail_byte(raw, _TAIL_PAD.get(cmd))
    return chr(b) if b is not None and 0x20 <= b <= 0x7e else None

def _scalar_text(r, cmd):
    """Значение-строка из ответа на команду `cmd`. Если обычный разбор ничего не дал, пробуем
    компактную форму «один байт» из хвоста: односимвольное значение приходит именно ею, и без
    этого «в поле один символ» неотличимо от «поле пусто»."""
    if r.get('ok') and cmd in (G.GET_DISPLAYED_TEXT, G.GET_EDIT_TEXT, G.GET_PROPERTY, G.GET_TOOLTIP):
        text = tc1c.decode_field_text(r['raw'], property_value=cmd == G.GET_PROPERTY)
        if text is not None:
            return text
    vals = _vals(r)
    if vals:
        return vals[-1]
    return _tail_char(r['raw'], cmd) if r.get('ok') else None

def _field_scalar_text(c, key, r, cmd, *, handle=None):
    """Пустой текст поля ввода или надписи: подтверждённый вид и полный известный ответ.

    Такой же скалярный хвост бывает у неподдерживаемых элементов. Одного маркера
    недостаточно: у колонки дополнительно проверяем открытый редактор этой ячейки.
    У отсутствующей цели перед значением другой маркер; отсутствие/обрыв кадра
    тоже не являются пустой строкой.
    """
    value = _scalar_text(r, cmd)
    if value is not None or not r.get('ok'):
        _remember_scalar(c, key, handle, r, cmd, value if r.get('ok') else None)
        return value
    tails = {
        G.GET_DISPLAYED_TEXT: b'\x81\x81\x81\xe1',
        G.GET_EDIT_TEXT: b'\x81\x81\x81\xe1',
        G.GET_PROPERTY: b'\x81\x81\x81\xe0\x4b\x53\x81\x20',
    }
    tail = tails.get(cmd)
    end = tc1c.result_end(r['raw'])
    if tail and end >= len(tail) and r['raw'].startswith(b'\x42') and r['raw'][:end].endswith(tail):
        cls = _key_class(key)
        kind = _kind_of(c, key) if cls == 'EditField' else None
        if cls == 'EditField' and (kind == 'InputField' or
                (kind == 'LabelField' and cmd in (G.GET_PROPERTY, G.GET_DISPLAYED_TEXT))):
            if '.Table[' not in key:
                _remember_scalar(c, key, handle, r, cmd, '', kind)
                return ''
            p = tc1c._reply_status_offset(r['raw'], cmd)
            if (p is not None and r['raw'][p:end] == tail
                    and _active_column_editor(c, key)):
                return ''
        if (cls == 'Additional' and cmd == G.GET_EDIT_TEXT
                and _kind_of(c, key) == 'SearchStringRepresentation'):
            return ''
    _remember_scalar(c, key, handle, r, cmd, None)
    return None


def _remember_scalar(c, key, handle, reply, guid, value, kind=None):
    if handle and guid in (G.GET_DISPLAYED_TEXT, G.GET_PROPERTY) and (raw := reply.get('raw')) is not None:
        _action_observation.scalar(c, key, handle, 'presentation' if guid == G.GET_PROPERTY else 'text',
                                   value, raw=raw, kind=kind)


def _active_column_editor(c, key):
    """An empty scalar is meaningful only for this table's current input editor."""
    table = _table_owner(key)
    if not table or not all(_guid_available(c, g) for g in
                            (G.CURRENT_MODE_IS_EDIT, G.GET_CURRENT_ITEM)):
        return False
    try:
        handle = _own_handle(c, table)
        if not handle or _cell_flag(c, G.CURRENT_MODE_IS_EDIT, table, handle) is not True:
            return False
        current = tc_get_current_item(table, handle)
        return (current.get('ok') and len(current.get('item', [])) == 1
                and current['item'][0].get('key') == key)
    except Exception:
        return False  # Unreadable state is not evidence of an empty cell.


def _remember_handles(objects, *, replace_observed=False):
    c = _state.get('client')
    objects = _code_execution.filter_objects(c, objects)
    if c is not None and not _code_execution.internal_access(c):
        _find_pages.observe(c, objects)
        if _state.get('rec_draft') is not None:
            _scenario_draft_capture.observe_objects(sys.modules[__name__],c,objects)
        if (_state.get('_snapshot_owner') is not None and not _checks.ACTIVE.get()
                and tc1c.UI_COMPOSITION.get() is None):
            for obj in objects:
                if obj.get('class') == 'ManagedForm' and obj.get('handle'):
                    _snapshots.observe_form(sys.modules[__name__], obj)
        if _refs.remember_observed(c, objects, replace=replace_observed):
            return objects
        registry = _refs.for_client(c)
        for obj in objects:
            if obj.get('key') and obj.get('handle'):
                registry[obj['key']] = obj['handle']
                registry.note_type(obj)
    return objects


def _coll(r, parent=None, remember=True):
    """Коллекция объектов ответа; у отказа — пусто."""
    objects = tc1c.decode_collection(r['raw'], parent) if r.get('ok') else []
    objects = _code_execution.filter_objects(_state.get('client'), objects)
    return _remember_handles(objects) if remember else objects

def _rows(r):
    """Строки таблицы; у отказа — пусто."""
    return tc1c.decode_rows(r['raw']) if r.get('ok') else []

def _scalar(r, fn, *a):
    """Скаляр (булево, признак развёрнутости, результат поиска строки); у отказа — None,
    то есть «значения нет», а не «значение ложно»."""
    return fn(r['raw'], *a) if r.get('ok') else None

# ---- адресация колонки: индекс и заголовок различаются по НАПИСАНИЮ ---------
# Имя элемента формы в 1С не может начинаться с цифры, поэтому '0' — это всегда индекс. Иначе
# цифровая строка уходила бы как имя колонки и молча давала null.

def _is_index(column):
    return (isinstance(column, int) and not isinstance(column, bool)) or \
           (isinstance(column, str) and column.strip().isdigit())

def _as_index(column):
    return int(column) if isinstance(column, str) and column.strip().isdigit() else column

_COLUMN_BY_TITLE = ('column: here the column is addressed by its TITLE as shown in the table; '
                    'an index is accepted only by get_cell_text')

def _blocked_by_version(action, c):
    """Действие недоступно на этом подключении — проверять его цель незачем: обработчик всё равно
    откажет по версии, а лишний кадр уже уйдёт."""
    minv = TOOL_MIN_VERSION.get('tc_' + action)
    cur = _conn_ver(c)
    return bool(minv and _vt(cur) and _vt(minv) and _vt(cur) < _vt(minv))

def _absent_error(key, check='absent'):
    return {'ok': False, 'target': key, 'target_check': check,
            'error': 'no object at this address: %s. Addresses come from walking the tree '
                     '(tc_app(action="get_child_objects") / tc_find(action="find_objects")), '
                     'they are not composed by hand.' % key}

# Действия, перед которыми проверяется существование цели. Перечень ЯВНЫЙ: вид кадра семантику не
# задаёт — goto_row и построчная навигация меняют текущую строку и выделение, но отправляются с
# kind='read'. Сессионные команды без объекта-получателя (connect, оконные переходы,
# set_file_dialog_result) в перечень не входят.
_VERIFY_ACTIONS = frozenset({
    # ввод и клик
    'input_text', 'input_html', 'click', 'activate', 'set_check', 'clear', 'cancel_edit', 'create',
    'open_field', 'start_choosing', 'start_choosing_from_choice_list', 'select_option',
    'goto_value', 'increase_value', 'decrease_value',
    'open_drop_list', 'close_drop_list', 'choose_from_drop_list', 'execute_choice_from_choice_list',
    'click_view_status_item', 'delete_view_status_item',
    # календарь
    'goto_date', 'calendar_next_month', 'calendar_previous_month',
    'calendar_next_year', 'calendar_previous_year',
    # таблица: строки, выделение, порядок, иерархия
    'table_add_row', 'delete_row', 'delete_rows', 'copy_row', 'change_row', 'end_edit_row', 'choose_row',
    'switch_row_delete_mark', 'set_order', 'expand', 'collapse',
    'go_one_level_down', 'go_one_level_up',
    'select_row', 'deselect_row', 'select_all_rows', 'deselect_all_rows',
    'goto_row', 'goto_first_row', 'goto_last_row', 'goto_next_row', 'goto_previous_row',
    'goto_next_item', 'goto_previous_item',
    # документы
    'set_current_area', 'begin_edit_current_area', 'end_edit_current_area',
    'write_content_to_file', 'click_html_hyperlink', 'click_formatted_doc_hyperlink',
    'click_formatted_string_hyperlink',
    # форма
    'execute_choice_from_list', 'execute_choice_from_menu',
    'goto_next_element', 'goto_previous_element',
})

# Те же операции на уровне ПРОТОКОЛА — для воспроизведения сценария, где действие известно по
# GUID, а не по имени инструмента. Перечни обязаны совпадать по составу операций.
_VERIFY_GUIDS = frozenset({
    G.INPUT_TEXT, G.INPUT_HTML, G.CLICK, G.CLICK_FIELD, G.CLICK_DECORATION, G.CLICK_CI, G.SET_CHECK, G.CLEAR, G.CANCEL_EDIT, G.CREATE,
    G.OPEN_FIELD, G.START_CHOOSING, G.START_CHOOSING_FROM_CHOICE_LIST, G.SELECT_OPTION,
    G.GOTO_VALUE, G.INCREASE_VALUE, G.DECREASE_VALUE, G.ACTIVATE,
    G.OPEN_DROP_LIST, G.CLOSE_DROP_LIST, G.CHOOSE_FROM_DROP_LIST, G.EXECUTE_CHOICE_FROM_CHOICE_LIST,
    G.CLICK_VIEW_STATUS_ITEM, G.DELETE_VIEW_STATUS_ITEM,
    G.GOTO_DATE, G.GOTO_NEXT_MONTH, G.GOTO_PREVIOUS_MONTH, G.GOTO_NEXT_YEAR, G.GOTO_PREVIOUS_YEAR,
    G.ADD_ROW, G.DELETE_ROW, G.COPY_ROW, G.CHANGE_ROW, G.END_EDIT_ROW, G.CHOOSE_ROW,
    G.SWITCH_ROW_DELETE_MARK, G.SET_ORDER,
    # у разворачивания/сворачивания ДВА метода: группа формы и узел таблицы. Воспроизведение
    # шага <expand/> внутри FormTable шлёт табличный, поэтому нужны оба.
    G.EXPAND_GROUP, G.COLLAPSE_GROUP, G.EXPAND_TABLE, G.COLLAPSE_TABLE,
    G.GO_ONE_LEVEL_DOWN, G.GO_ONE_LEVEL_UP,
    G.SELECT_ROW, G.DESELECT_ROW, G.SELECT_ALL_ROWS, G.DESELECT_ALL_ROWS,
    G.GOTO_ROW, G.GOTO_FIRST_ROW, G.GOTO_LAST_ROW, G.GOTO_NEXT_ROW, G.GOTO_PREVIOUS_ROW,
    G.GOTO_NEXT_ITEM, G.GOTO_PREVIOUS_ITEM, G.FORM_GOTO_NEXT_ITEM, G.FORM_GOTO_PREVIOUS_ITEM,
    G.SET_CURRENT_AREA, G.BEGIN_EDIT_CURRENT_AREA, G.END_EDIT_CURRENT_AREA,
    G.WRITE_CONTENT_TO_FILE, G.CLICK_HTML_DOC_HYPERLINK, G.CLICK_FORMATTED_DOC_HYPERLINK,
    G.CLICK_FORMATTED_STRING_HYPERLINK,
    G.EXECUTE_CHOICE_FROM_LIST, G.EXECUTE_CHOICE_FROM_MENU,
})

# Чтения, у которых признак существования лежит на известном месте. Для остальных read-методов
# состояние остаётся 'unknown': значение при этом не меняется — статус адресата и достоверность
# прочитанного это разные вопросы.
_TARGET_STATE_READS = frozenset({G.CURRENT_VISIBLE})

# ---- наблюдение до/после действия ------------------------------------------
# Кадр действия эффекта не сообщает: у построчной навигации ответы «строка сменилась» и «не
# менялась» побайтово одинаковы. Единственный способ что-то утверждать — прочитать состояние
# обратно. Наблюдение НАЗЫВАЕТСЯ в ответе (`observed`), потому что оно не равно «состоянию»:
# текст колонки не идентифицирует строку, в списке бывают строки с одинаковым текстом.
READBACK = os.environ.get('TC1C_READBACK', 'true').strip().lower() \
           not in ('false', '0', 'no', 'off')

def _obs_text(c, key, handle):
    """Отображаемый текст элемента: один кадр вместо двух у _read_value.

    Пустое поле — это НАБЛЮДЕНИЕ '' , а не отсутствие наблюдения: иначе ввод в пустое поле,
    самое частое действие, всегда давал бы changed=null. None остаётся только там, где прочитать
    не удалось: метод недоступен по версии либо клиент ответил отказом."""
    if _vt(_conn_ver(c)) < (8, 3, 12):        # GetDisplayedText — с 8.3.12
        return None
    r = c.send_cmd(G.GET_DISPLAYED_TEXT, key, kind='read', middle=RS, handle=handle)
    if not r['ok']:
        return None
    # разбор тот же, что у публичных чтений: односимвольное значение приходит компактной формой,
    # и без неё ввод 'X' выглядел бы как «поле осталось пустым»
    v = _scalar_text(r, G.GET_DISPLAYED_TEXT)
    if v is None and _key_class(key) == 'MoxelEditField':
        return None
    kind = _kind_of(c, key) if v is None else None
    if kind in ('SpreadsheetDocumentField', 'TextDocumentField'):
        # Пока идёт редактирование ячейки, GetAreaText ещё возвращает старое значение,
        # а GetDisplayedText документа ничего не говорит о буфере ячейки.
        return None
    value = v if v is not None else ''
    _remember_scalar(c, key, handle, r, G.GET_DISPLAYED_TEXT, value, kind)
    return value

# Виды полей, которые документом не являются: их содержимое через tc_doc не читается, и пустой
# ответ у них означает не «документ пуст», а «это не документ».
_NOT_DOC_KINDS = ('GraphicalSchemaField', 'PlannerField', 'PictureField', 'ChartField',
                  'DendrogramField', 'GanttChartField', 'GeographicalSchemaField')

def _kind_of(c, key):
    """Вид элемента по ТОЧНОМУ адресу: один кадр GetChildObjects по непосредственному родителю.
    Обход всего дерева для одного `type` не нужен — он шлёт кадр на каждый узел.
    None, когда родителя в ключе нет, кадр отвергнут или цели среди детей не оказалось: у
    подобъектов (.CI, .ContextMenu, .CommandPanel, .MoxelEditField) детей родителя не бывает,
    и это штатный исход, а не признак чего-либо."""
    if not key or '.' not in key:
        return None
    nodes = _refs.observed(c)
    if nodes is not None and key in nodes:
        return nodes[key].get('type')
    if not _guid_available(c, G.GET_CHILD_OBJECTS):
        return None
    parent = _collection_parent(key)
    if not parent:
        return None
    # Addressed form/field metadata exists from 8.3.1. Window children require
    # 8.3.2; the public tool's 8.3.3 minimum includes finding the active window.
    version = _vt(_conn_ver(c))
    if _key_class(parent) in ('MainFrame', 'SecondaryFrame') and version and version < (8, 3, 2):
        return None
    try:
        r = c.send_cmd(G.GET_CHILD_OBJECTS, parent, kind='read', middle=CHILD_MIDDLE)
    except Exception:
        return None
    for it in _coll(r, parent):
        if it.get('key') == key:
            return it.get('type')
    return None

# Чтения группы tc_doc, у которых пустой ответ может объясняться видом элемента, и критерий
# пустоты КАЖДОГО. Перечень здесь один: иначе добавленное позже чтение молча останется без
# объяснения, как это уже случилось в прошлом цикле (защита стояла у трёх чтений из десяти).
# Критерии выписаны по фактическому возврату обработчика, а не по смыслу его имени:
#   get_html                     html         пусто: None
#   get_doc_area_vertical_size   size         пусто: 0 и None
#   get_doc_area_horizontal_size size         пусто: 0 и None
#   get_area_text                text         пусто: None (строка '' — это результат)
#   get_current_area_text        text         пусто: None
#   get_current_area_address     address      пусто: None
#   get_current_area_field       field        пусто: [] (возвращает КОЛЛЕКЦИЮ, не адрес)
#   get_formatted_string_hyperlinks hyperlinks пусто: []
#   included_in_merged_area      merged_area  пусто: None (возвращает АДРЕС строкой, не булево)
#   text_within_area_bounds      fits         пусто: None (False — это результат)
_DOC_READS = ('get_html', 'get_doc_area_vertical_size', 'get_doc_area_horizontal_size',
              'get_area_text', 'get_current_area_text', 'get_current_area_address',
              'get_current_area_field', 'get_formatted_string_hyperlinks',
              'included_in_merged_area', 'text_within_area_bounds')

def _doc_read(c, key, handle, result, empty):
    """Объяснить пустой ответ видом элемента, если его ещё не проверила обёртка действия."""
    if not empty or _spreadsheet_checked.get() == (c, key):
        return result
    return _not_a_document(c, key, handle) or result

def _not_a_document(c, key, handle):
    """Отказ, если пустой ответ объясняется видом элемента. None — оставить ответ как есть:
    неразрешённый вид доказательством неприменимости метода не является."""
    kind = _kind_of(c, key)
    if kind in _NOT_DOC_KINDS:
        return {'ok': False, 'target': key, 'kind': kind, 'error':
                'this element is a %s, not a document field — its content is not readable '
                'through tc_doc' % kind}
    return None

def _unavailable_read(result, field, *, suggested_action=None, message=None):
    """Explain missing values without treating them as empty content."""
    if result.get(field) is not None:
        return result
    result['value_status'] = 'unavailable'
    result['message'] = message or 'No value was returned; this does not establish that the field is empty.'
    if suggested_action:
        result['suggested_action'] = suggested_action
    return result


def _html_target(c, key):
    kind = _kind_of(c, key)
    if kind and kind not in ('FormattedDocumentField', 'HTMLDocumentField'):
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'kind': kind, 'error': 'HTML reading requires a formatted-document or HTML-document field.'}


_TRACKBAR_KIND = 'TrackBarField'      # единственный вид, где применим переход к значению

def _not_applicable(c, key, verdict):
    """Ветка «команда принята, а значение не сдвинулось»: ОДИН адресованный кадр за видом элемента,
    чтобы отличить неприменимый метод от отсутствия эффекта. Неизвестный вид доказательством не
    считается — как и в `_not_a_document`."""
    kind = _kind_of(c, key)
    return verdict(kind) if kind else None

def _committed(c, args, after):
    """Compare the accepted data presentation, never displayed input alone.
    A different representation is inconclusive unless the requested text is still pending.
    Diagnostic reads must not enter a recording.
    """
    want = args.get('text')
    if after is None or not isinstance(want, str):
        return None
    # то же обхождение, что у _observe: диагностическое чтение не смеет ни уронить уже принятое
    # действие, ни попасть в запись сценария — оно не действие пользователя
    tr = getattr(c, '_track', None)
    try:
        c._track = None
        r = c.send_cmd(G.GET_PROPERTY, args.get('key'), kind='read', middle=RC,
                       handle=args.get('handle'))
        accepted = _field_scalar_text(c, args.get('key'), r, G.GET_PROPERTY, handle=args.get('handle'))
        if accepted == want:
            return True
        if after == want:
            return False if accepted is not None else None
        r = c.send_cmd(G.GET_EDIT_TEXT, args.get('key'), kind='read', middle=RS,
                       handle=args.get('handle'))
    except Exception:
        return None                  # прочитать не вышло — оснований судить нет
    finally:
        c._track = tr
    vals = _vals(r)
    return False if (vals and vals[-1] == want) else None

def _target_disabled(c, args):
    """Недоступен ли элемент. Спрашиваем ТОЛЬКО когда ввод не записался: у недоступного элемента
    команда принимается и не делает ничего, и без этого ответ не отличить от «не прочиталось».
    True лишь при явном «нет»; отказ чтения оставляет вопрос открытым."""
    tr = getattr(c, '_track', None)
    try:
        c._track = None
        r = c.send_cmd(G.CURRENT_ENABLE, args.get('key'), kind='read', middle=RS,
                       handle=args.get('handle'))
    except Exception:
        return False
    finally:
        c._track = tr
    return _scalar(r, _bool_from_resp) is False

def _obs_expanded(c, key, handle, row_column=None, row_value=None, pairs=None):
    """Развёрнутость узла ТАБЛИЦЫ. Для группы формы наблюдателя нет: Развернут применим только
    к таблице, и подставлять его группе значило бы измерять не то. Строку выбирает ВЕСЬ критерий
    действия: по одной паре из нескольких нашёлся бы другой узел с тем же значением первой
    колонки, и наблюдение относилось бы не к тому, что меняли."""
    if _key_class(key) != 'Table':
        return None
    mid = tc1c.mk_tree_middle(b'\xe1\xcb\x55', row_column, row_value, pairs=pairs)
    r = c.send_cmd(G.EXPANDED, key, kind='read', middle=mid, handle=handle,
                   pad=tc1c.tree_row_pad(row_column, pairs))
    return _scalar(r, tc1c.decode_expanded)

def _obs_value(c, key, handle):
    """Значение поля: отображаемый текст, иначе представление данных. Два кадра, зато работает
    и на ссылочных полях, у которых отображаемого текста нет."""
    txt, pres = _read_value(c, key, handle)
    return txt or pres

def _obs_window(c, key, handle):
    """Ключ активного окна. Наблюдение для выбора строки: удавшийся выбор закрывает форму
    выбора, то есть активным становится другое окно. Кэш сбрасывается, иначе «до» и «после»
    вернут одно и то же значение из памяти."""
    _state['window_key'] = None
    return _window(c).get('key')

def _resolve_column(c, key, handle, column):
    """ЗАГОЛОВОК колонки -> ИМЯ её элемента. None, если разрешить нельзя.

    Платформа адресует колонку по-разному в соседних методах: поиск строки принимает ЗАГОЛОВОК,
    чтение ячейки — ИМЯ ЭЛЕМЕНТА. Там, где нам достался заголовок, а прочитать надо ячейку,
    перевод делается здесь — единственным местом на оба пути наблюдения.

    Неоднозначность разрешается ОТКАЗОМ: один заголовок могут носить несколько колонок, и выбор
    первой попавшейся вернул бы значение чужой колонки под видом запрошенной."""
    if not column or not isinstance(column, str):
        return None
    # Optional traversal must not poison a supported action on older clients.
    version = _vt(_conn_ver(c))
    if version and version < _vt(TOOL_MIN_VERSION['tc_get_child_objects']):
        return None
    try:
        cols = [i for i in _walk_tree(c, key)
                if i.get('class') == 'EditField' and i.get('title') == column]
    except Exception:
        return None
    if len(cols) != 1:
        return None                      # не нашлось или несколько — наблюдения не будет
    return cols[0].get('name')


def _obs_cell(c, key, handle, column, *, unrecognized=''):
    """Текст ячейки текущей строки в названной колонке. Пустая ячейка — наблюдение '', а не
    отсутствие наблюдения."""
    if column is None or column == '':
        return None
    r = c.send_cmd(G.GET_CELL_TEXT, key, kind='read', middle=tc1c.mk_cell(column), handle=handle)
    if not r['ok']:
        return None
    decoded, value = tc1c.decode_cell_text(r['raw'])
    if decoded:
        return value if value is not None else ''
    vals = _vals(r)
    if vals and vals[-1] == column:
        vals = vals[:-1]
    if vals:
        return vals[-1]
    v = _scalar_text_only_tail(r, G.GET_CELL_TEXT)
    return v if v is not None else unrecognized


def _observe_area(c, key, handle, prepared=None):
    """Зафиксировать адрес до завершения редактирования и прочитать ту же область после."""
    if not _guid_available(c, G.GET_AREA_TEXT):
        return None, None
    if prepared is None:
        r = c.send_cmd(G.GET_CURRENT_AREA_ADDRESS, key, kind='read', middle=RS, handle=handle)
        values = _vals(r)
        area = values[-1] if values else None
    else:
        area = prepared.get('area')
    if not area:
        return None, None
    r = c.send_cmd(G.GET_AREA_TEXT, key, kind='read', middle=tc1c.mk_area(area), handle=handle)
    if not r['ok']:
        return {'kind': 'area_text', 'area': area}, None
    text = _area_value(r['raw'], area, G.GET_AREA_TEXT)
    return {'kind': 'area_text', 'area': area}, text if text is not None else ''

# Действие -> чем наблюдаем. Операции, которых здесь нет, наблюдения не имеют и отдают
# changed=null: у `set_order` проверка потребовала бы перехода на первую строку, то есть
# диагностика меняла бы ровно то, что проверяет.
_OBSERVERS = {
    'input_text': ('displayed_text', _obs_text),
    'clear':      ('displayed_text', _obs_text),
    'expand':     ('expanded', _obs_expanded),
    'collapse':   ('expanded', _obs_expanded),
    'end_edit_current_area': ('area_text', None),
}
for _a in ('goto_first_row', 'goto_last_row', 'goto_next_row', 'goto_previous_row', 'goto_row',
           'go_one_level_up', 'go_one_level_down'):
    _OBSERVERS[_a] = ('cell_text', _obs_cell)
# действия, которые раньше читали значение сами: тот же контракт, одна реализация
for _a in ('set_check', 'goto_date', 'increase_value', 'decrease_value', 'select_option',
           'goto_value', 'choose_from_drop_list', 'execute_choice_from_choice_list'):
    _OBSERVERS[_a] = ('field_value', _obs_value)
# у выбора строки наблюдается не значение, а ОКНО: удавшийся выбор закрывает форму выбора
_OBSERVERS['choose_row'] = ('active_window', _obs_window)

# Операции, чей результат оформляется как наблюдение, даже когда наблюдателя нет. `set_order`
# наблюдать нечем: достоверная проверка сортировки потребовала бы перехода на первую строку, то
# есть диагностика меняла бы ровно то, что проверяет.
_READBACK_ACTIONS = set(_OBSERVERS) | {'set_order', 'switch_row_delete_mark'}

# Те же наблюдатели на уровне ПРОТОКОЛА — для воспроизведения сценария, где операция известна по
# GUID. Построчной навигации здесь нет: наблюдение требует названной колонки, а в шаге сценария
# её нет, и угадывать колонку значило бы наблюдать не то.
_OBS_GUIDS = {
    G.INPUT_TEXT: ('displayed_text', _obs_text),
    G.CLEAR:      ('displayed_text', _obs_text),
    G.END_EDIT_CURRENT_AREA: ('area_text', None),
    G.EXPAND_TABLE:   ('expanded', _obs_expanded),
    G.COLLAPSE_TABLE: ('expanded', _obs_expanded),
    G.SET_CHECK:  ('field_value', _obs_value),
    G.GOTO_DATE:  ('field_value', _obs_value),
    G.INCREASE_VALUE: ('field_value', _obs_value),
    G.DECREASE_VALUE: ('field_value', _obs_value),
    G.SELECT_OPTION:  ('field_value', _obs_value),
    G.GOTO_VALUE:     ('field_value', _obs_value),
    G.CHOOSE_FROM_DROP_LIST: ('field_value', _obs_value),
    G.EXECUTE_CHOICE_FROM_CHOICE_LIST: ('field_value', _obs_value),
    G.GOTO_ROW:   ('cell_text', _obs_cell),   # колонку даёт <Field title=...> самого шага
    G.GO_ONE_LEVEL_UP: ('cell_text', _obs_cell),
    G.GO_ONE_LEVEL_DOWN: ('cell_text', _obs_cell),
    # выбор строки: наблюдается ОКНО, и для этого от шага ничего не требуется — в отличие от
    # построчной навигации, где нужна названная колонка. Поэтому шаг сценария получает то же
    # наблюдение, что и прямой вызов
    G.CHOOSE_ROW: ('active_window', _obs_window),
}

# Операции, чей шаг обязан сказать про наблюдение, даже если наблюдения не вышло. Построчная
# навигация сюда входит: колонки в шаге нет, наблюдения не будет, но ответ должен это сказать —
# ровно как прямой вызов без параметра column.
_READBACK_GUIDS = set(_OBS_GUIDS) | {
    G.SET_ORDER, G.GOTO_FIRST_ROW, G.GOTO_LAST_ROW, G.GOTO_NEXT_ROW, G.GOTO_PREVIOUS_ROW,
    # пометка удаления читаемого признака не имеет: наблюдения не будет, но сказать об этом шаг
    # обязан ровно так же, как прямой вызов
    G.SWITCH_ROW_DELETE_MARK,
    # раскрытие ГРУППЫ формы: наблюдателя нет (Развернут — метод таблицы), но сказать об этом
    # шаг обязан, как это делает прямой вызов
    G.EXPAND_GROUP, G.COLLAPSE_GROUP}

def _observe_guid(c, guid, key, handle, args=None, prepared=None):
    """Наблюдение для шага воспроизведения. Параметры логической операции (строка дерева,
    колонка) приходят из самого шага: наблюдать надо ТОТ узел, который меняем. Как и у
    обработчиков, диагностический кадр не идёт в запись сценария."""
    ent = _OBS_GUIDS.get(guid)
    if not READBACK or not ent or not c or not key:
        return None, None
    kind, fn = ent
    args = args or {}
    tr = getattr(c, '_track', None)
    try:
        c._track = None
        if kind == 'area_text':
            return _observe_area(c, key, handle, prepared)
        if kind == 'expanded':
            val = fn(c, key, handle, args.get('row_column'), args.get('row_value'),
                     args.get('row_pairs'))
        elif kind == 'cell_text':
            if prepared is not None:
                col = prepared.get('column')      # адрес разрешён один раз на операцию
            else:
                col = args.get('column')
                if not col:
                    return None, None
                # в шаге сценария колонка записана как <Field title=...>, то есть ЗАГОЛОВОК,
                # а читать ячейку платформа умеет по имени элемента
                col = _resolve_column(c, key, handle, col)
                if not col:
                    return None, None             # не разрешилось или неоднозначно
            return {'kind': kind, 'column': col}, fn(c, key, handle, col)
        else:
            val = fn(c, key, handle)
        return ({'kind': kind} if val is not None else None), val
    except Exception:
        return None, None
    finally:
        c._track = tr

def _observe(c, action, args, prepared=None):
    """Снять наблюдение. Возвращает (описание, значение) или (None, None), если наблюдения нет.
    Диагностический кадр не идёт в запись сценария — он не действие пользователя."""
    ent = _OBSERVERS.get(action)
    key = args.get('key')
    if not READBACK or not ent or not c or not key:
        return None, None
    kind, fn = ent
    tr = getattr(c, '_track', None)
    try:
        c._track = None
        if kind == 'area_text':
            return _observe_area(c, key, args.get('handle'), prepared)
        if kind == 'cell_text':
            if prepared is not None:
                col = prepared.get('column')      # адрес разрешён один раз на операцию
            else:
                col = args.get('column')
                if col is None or col == '':
                    col = next(iter(args.get('fields') or {}), None)
                if col is None or col == '':
                    return None, None        # без колонки наблюдать нечем
                if action == 'goto_row':
                    # у поиска строки колонка — КРИТЕРИЙ, то есть заголовок; у пошаговой
                    # навигации она лишь НАЗЫВАЕТ наблюдение и уже является именем элемента
                    col = _resolve_column(c, key, args.get('handle'), col)
                    if not col:
                        return None, None    # не разрешилось или неоднозначно
            return {'kind': kind, 'column': col}, fn(c, key, args.get('handle'), col)
        if kind == 'expanded':
            val = fn(c, key, args.get('handle'), args.get('row_column'),
                     args.get('row_value'), args.get('row_pairs') or list((args.get('fields') or {}).items()))
        else:
            val = fn(c, key, args.get('handle'))
        # None означает «наблюдатель к этой цели неприменим» (напр. Развернут на группе формы)
        return ({'kind': kind} if val is not None else None), val
    except Exception:
        return None, None
    finally:
        c._track = tr

# Применимость метода к ВИДУ элемента. Спрашивается только когда значение не сдвинулось:
# False — метод точно не для этого вида, None — вид не запрещает (или неизвестен).
_APPLICABILITY = {
    'increase_value': lambda kind: False if kind == _TRACKBAR_KIND else None,
    'decrease_value': lambda kind: False if kind == _TRACKBAR_KIND else None,
    'goto_value':     lambda kind: False if kind != _TRACKBAR_KIND else None,
}

def _addressed(fn, action):
    """Проверка формы адресов и пары из ранее выданной коллекции, без сетевых команд."""
    sig = inspect.signature(fn)
    if not any(p in sig.parameters for p in ('key', 'root_key', 'handle')):
        return fn
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        c = _state.get('client')
        if c is None or _blocked_by_version(action, c):
            return fn(*a, **kw)
        args = sig.bind(*a, **kw).arguments
        try:
            tc1c.validate_address(args.get('key'), args.get('handle'))
            tc1c.validate_address(args.get('root_key'))
        except ValueError as exc:
            return {'ok': False, 'target_check': 'invalid', 'error': str(exc)}
        nodes = _refs.observed(c)
        key = args.get('key')
        expected = (nodes[key].get('handle') if nodes is not None and key in nodes
                    else getattr(c, '_object_handles', {}).get(key))
        if expected and args.get('handle') and expected.lower() != args['handle'].lower():
            if _element_observation.enhanced(action, args) or _minor_ui.strict_address(sys.modules[__name__], action, args):
                return {'ok': False, 'code': 'ref_unavailable',
                        'error': 'The original element is no longer available. Find it again.'}
            if action in _row_navigation.ACTIONS and _row_navigation.CURRENT.get() is not None:
                return {'ok': False, 'code': 'ref_unavailable', 'target_check': 'invalid',
                        'error': 'The original table address is no longer available. Find the table again.',
                        'suggested_action': 'find_objects'}
            return {'ok': False, 'target_check': 'invalid', 'error':
                    'key and handle do not match; use both values from the same element returned by the tools'}
        return fn(*a, **kw)
    return wrapper


def _verified(fn, action):
    """Обработчик с предполётной проверкой цели — ОДИН раз на логическую операцию.

    Обёртка не встаёт между обработчиком и `_need`: `_need` вызывается ИЗ тела обработчика, и
    `sys._getframe(1)` по-прежнему указывает на него, поэтому версионная защита не снимается.
    Сигнатура и докстринг сохраняются через functools.wraps, поэтому описание действия и схема
    группы строятся как раньше."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        if action in _row_navigation.ACTIONS and _row_navigation.multi(action, sig.bind(*a, **kw).arguments):
            return fn(*a, **kw)  # The composed operation performs its own strict checks and readback.
        if action == 'set_check' and sig.bind(*a, **kw).arguments.get('checked') is not None:
            return fn(*a, **kw)  # Exact desired state owns pending, target and readback checks.
        c = _state['client']
        if c is None or _blocked_by_version(action, c):
            return fn(*a, **kw)          # обработчик сам откажет: без соединения или по версии
        b = sig.bind(*a, **kw); b.apply_defaults()
        key = b.arguments.get('key')
        if action == 'execute_choice_from_menu':
            try:
                context, bad = _context_menu.mode(sys.modules[__name__], c, key, b.arguments.get('handle'), b.arguments['index'])
            except Exception as exc:
                return _minor_ui.error(exc)
            if bad:
                return bad
            if context:
                return _context_menu.run(sys.modules[__name__], c, key, b.arguments.get('handle'), b.arguments['index'])
            if _minor_ui.multiline(b.arguments['index']) and _key_class(key)=='EditField' and getattr(c,'_selection_type_session',None):
                _value_selection.invalidate(c)
        state, visible = _verify_target(c, key, b.arguments.get('handle'))
        if state == 'absent':
            return _absent_error(key)
        if not (key == getattr(c, '_pending_text_input', None) and action in
                ('input_text', 'clear', 'cancel_edit', 'choose_from_drop_list',
                 'execute_choice_from_choice_list', 'activate')):
            error = _check_pending_text_input(c)
            if error:
                return error
        if action in ('goto_first_row', 'goto_last_row', 'goto_next_row', 'goto_previous_row',
                      'go_one_level_up', 'go_one_level_down') and b.arguments.get('column'):
            error = _column_error(c, key, b.arguments['column'])
            if error:
                return error
        obs, before = _observe(c, action, b.arguments)
        tc1c.check_composition(c)
        if action in ('set_order','change_row'):
            res = _scenario_recording.record_exact(sys.modules[__name__],c,action,lambda:fn(*a,**kw))
        else:
            res = fn(*a, **kw)
        if not isinstance(res, dict):
            return res
        if action == 'activate' and res.get('ok'):
            page = _page_activation_result(c, key, b.arguments.get('handle'))
            if page:
                res.update(page)
                state, visible = page['target_check'], page['visible']
        res['target_check'] = state
        if state == 'present' and visible is False:
            # цель СУЩЕСТВУЕТ, но невидима: команду клиент примет, эффекта не будет. Условие
            # включает state: у отсутствующей цели булев результат кадра видимостью не является,
            # иначе ответ утверждал бы «объекта нет» и «объект невидим» одновременно.
            # Поле есть только при true — его отсутствие утверждением о видимости НЕ является
            res['target_hidden'] = True
        if obs is not None:
            _, after = _observe(c, action, b.arguments, prepared=obs)
            res['observed'] = obs
            # true доказывает эффект; false означает лишь «наблюдение не изменилось» и НЕ
            # доказывает отсутствия эффекта — так и сказано в описаниях действий
            # сравнивать можно только ДВА прочитанных значения: если любое наблюдение не
            # получено, ответ null. Иначе ошибка чтения превратилась бы в доказательство эффекта
            res['changed'] = (before != after) if (before is not None and after is not None) else None
            res['value_before'], res['value_after'] = before, after
            if res.get('ok') and action in ('goto_next_row', 'goto_previous_row') and res['changed'] is False:
                res.update(suggested_action='read_rows',
                           message='Equal cell text does not establish a row boundary. Use read_rows to check the table contents and count.')
            if action == 'input_text' and 'committed' not in res:
                res['committed'] = _committed(c, b.arguments, after) if res.get('ok') else None
                res['input_status'] = ('accepted' if res['committed'] is True else
                                       'pending' if res['committed'] is False else 'unverified')
                if res['committed'] is False:
                    res['suggested_action'] = 'goto_next_element'
                    res['message'] = ('Input is pending. Call tc_form(action="goto_next_element") on the owning form '
                                      'to finish input, or activate another focusable element; '
                                      'a reference field may require choosing a matching item.')
                # текст не записан — единственная ветка, где стоит спросить о доступности:
                # у недоступного элемента команда принимается молча
                if state == 'present' and res['committed'] is not True and _target_disabled(c, b.arguments):
                    res['target_disabled'] = True
        elif action in _READBACK_ACTIONS:
            # наблюдателя нет вовсе (set_order) либо он неприменим к этой цели (Развернут на
            # группе формы): в обоих случаях ответ обязан сказать «наблюдения не было»
            res.setdefault('changed', None)
            if action == 'input_text':
                res.setdefault('committed', None)
            if not READBACK:
                res['readback'] = 'off'
        if action == 'input_text' and READBACK and res.get('ok') and obs is None:
            if _kind_of(c, key) == 'TextDocumentField':
                res.update(value_before=None, value_after=None, value_status='unavailable',
                           suggested_action='get_edit_text',
                           message='Displayed text cannot verify this document. Read its editing text with get_edit_text; activate another element to finish input.')
                tr = getattr(c, '_track', None)
                try:
                    c._track = None
                    r = c.send_cmd(G.GET_EDIT_TEXT, key, kind='read', middle=RS,
                                   handle=b.arguments.get('handle'))
                    text = _scalar_text(r, G.GET_EDIT_TEXT)
                    res['buffer_matches'] = text == b.arguments.get('text') if text is not None else None
                except Exception:
                    res['buffer_matches'] = None
                finally:
                    c._track = tr
        # в журнал записи попадает КАЖДОЕ действие из охвата, а не только наблюдаемое: иначе
        # клики исчезали бы из статистики, доля наблюдавшихся оказывалась завышенной, а номера
        # вызовов — неверными
        if action in _APPLICABILITY and res.get('changed') is False:
            # значение не сдвинулось: ОДИН кадр за видом элемента, чтобы отличить «метод не для
            # этого вида поля» от «эффекта не было». Только эта ветка — на успешном пути ноль.
            verdict = _not_applicable(c, key, _APPLICABILITY[action])
            if verdict is not None:
                res['applicable'] = verdict
        _rec_note(action, key, res.get('observed'), res.get('changed'))
        return res
    return wrapper


def _read_target_check(guid, raw):
    """Статус адресата по ответу самого чтения (дополнительный кадр не отправляется)."""
    if not VERIFY_TARGET:
        return 'off'
    return tc1c.decode_target_state(raw) if guid in _TARGET_STATE_READS else 'unknown'

def _window(c, *, native_fallback=True, inspect_file_dialog=False):
    """Read the active object and its exact caption; cache its window key."""
    try:
        reply = c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RC)
    except tc1c.OperationError as exc:
        if not (inspect_file_dialog and exc.status == 15 and exc.correlated):
            raise
        from _native_file_dialog import describe
        _state['window_key'] = None
        return describe(c, exc.result())
    return _window_from_reply(c, reply, native_fallback=native_fallback)


def _window_from_reply(c, r, *, native_fallback=True):
    if not r.get('ok'):
        _state['window_key'] = None
        out = {'ok': False, 'key': None, 'class': None, 'title': None, 'addressable': False,
               'code': 'active_window_read_failed', 'error': '1C refused to report the active window.',
               'suggested_action': 'get_active_window'}
        reason = tc1c.decode_exception_message(r['raw'])
        if reason:
            out['platform_error'] = reason
        return out
    keys = tc1c.extract_object_keys(r['raw'])
    metadata = {}
    if keys:
        try:
            _code_execution.guard(c, G.GET_ACTIVE_WINDOW, keys[0])
        except _code_execution.Failure as exc:
            if exc.result['code'] != 'service_form_protected':
                raise
            _state['window_key'] = None
            return {'ok': True, 'key': None, 'class': None, 'title': None, 'addressable': False,
                    'code': 'no_active_work_window', 'suggested_action': 'execute_command',
                    'message': 'No work window is active. Open a form with execute_command.'}
        metadata = next((it for it in tc1c.decode_collection(r['raw']) if it.get('key') == keys[0]), {})
        if metadata:
            _find_pages.observe(c, [metadata])
            if _state.get('rec_draft') is not None:
                _scenario_draft_capture.observe_objects(sys.modules[__name__],c,[metadata])
    title = metadata.get('title')
    cls = keys[0].split('[')[0] if keys else None
    _state['window_key'] = keys[0] if keys else None
    if not keys:
        native = _native_active_window(c) if native_fallback and _native_window_fallback.get() else None
        out = {'ok': r['ok'], 'key': None, 'class': None, 'title': None, 'addressable': False}
        if native:
            out.update(title=native['title'], native=True, recovery='close_window')
        else:
            out.update(_unavailable_window())
        return out
    return {'ok': r['ok'], 'key': keys[0], 'class': cls, 'title': title, 'addressable': True,
            **{k: metadata[k] for k in ('url', 'home_page', 'is_main') if k in metadata}}


def _native_active_window(c):
    if os.name != 'nt':
        return None
    # PID принадлежит запущенному нами клиенту именно этого локального подключения.
    if (getattr(c, 'port', None) != _state.get('launched_port') or
            getattr(c, 'host', None) not in ('127.0.0.1', 'localhost', '::1')):
        return None
    pid = _state.get('launched_pid')
    if not pid:
        return None
    isolated = _state.get('_isolated_process')
    if isolated is not None:
        try:
            actual_pid, created = _screenshots.resolve_process(c)
            if actual_pid != pid:
                return None
            return isolated.call('active_window', dict(pid=pid, created=created)).get('window')
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    from _native_window import active_secondary_window
    return active_secondary_window(pid)


def _unavailable_window():
    return {'code': 'active_window_unavailable',
            'message': '1C did not provide an active window that these tools can identify or control. '
                       'Its title and type are unknown; local window recovery is unavailable.',
            'recovery': 'Inspect the 1C client on its computer. If a preview or dialog is open, '
                        'close it there, then call get_active_window again.'}

def _form_title(c, window_key):
    """Опознание окна по его дочерней ManagedForm -> (заголовок, имя формы в метаданных).

    Оба сведения приходят одной коллекцией и разбираются декодером, а не выбираются эвристикой
    из строк ответа, поэтому берутся за одно чтение. Заголовок — то, что видит пользователь;
    имя формы — путь в метаданных конфигурации. Любое из двух None, если формы нет или значение
    не пришло."""
    if not window_key:
        return None, None
    try:
        r = c.send_cmd(G.GET_CHILD_OBJECTS, window_key, kind='read', middle=CHILD_MIDDLE)
        for it in _coll(r, window_key):
            if '.ManagedForm[' in (it.get('key') or ''):
                return it.get('title'), it.get('form_name')
    except Exception:
        pass
    return None, None

# ================================ соединение =================================
def _launch_owner_exit(capture, message):
    if capture is not None:
        capture.finalize()
    return _startup_diagnostics.enrich(dict(ok=False, code='launch_owner_exited', stage='handshake',
        error=message, **_startup_diagnostics.exit_details(_state)), capture)


@_action('tc_session')
def tc_connect(port: int, host: str = '127.0.0.1', version: str = None) -> str:
    """Connect to a running test client by host/port or a named profile. Specify the full running version when
    needed. Returns connection_id.

    Details:
    The application must be started with /TESTCLIENT -TPort. Explicit parameters override a profile from
    list_profiles. Omitted version uses the built-in default. Reconnecting to the same host/port retains
    connection_id; find elements again."""
    host, port = _connections.endpoint(host, port)
    launching = _state.get('_launching', False)
    owned = (_connections.owns_launch(_state) and port == _state.get('launched_port') and host == '127.0.0.1')
    capture = _state.get('_startup_capture') if owned else None
    if owned:
        if _state.get('_startup_stage') == 'cleanup' or _state.get('launched_pid') is None:
            return dict(ok=False, code='client_cleanup_required', error='An unfinished launch still owns resources. Retry stop_client first.')
        if _startup_diagnostics.owner_exited(_state):
            return _launch_owner_exit(capture, 'The client owned by this launch has exited. Stop the old entry before connecting to another client.')
        if version is None:
            version = _state.get('_launch_version')
    old = _state.get('client')
    retired = (_html_context_snapshots.retired_sessions(old,_snapshot_storage().limit)
               if old is not None and (getattr(old,'host',None),getattr(old,'port',None))==(host,port) else ())
    c = tc1c.TestClient(host, port)
    c._io_deadline = _state.get('_launch_deadline') or _html_dom.DEADLINE.get()
    if version:
        c.platform_version = version
    c._scenario_version_source = (_state.get('_launch_version_source','declared')
                                  if owned and version and version==_state.get('_launch_version')
                                  else 'declared' if version else 'default_hint')
    try:
        sess = c.connect(retries=1) if launching else c.connect()
        c.attach()                          # attach (программный кадр рукопожатия)
        c._window_retry_until = time.monotonic() + 3.0
        if getattr(c, 's', None) is not None:
            c.s.settimeout(c._recv_timeout())
    except BaseException as exc:
        c.close()
        if isinstance(exc, Exception) and owned and _startup_diagnostics.owner_exited(_state):
            failure = _launch_owner_exit(capture, 'The original launched client exited during attachment.')
            failure['connect_error'] = _startup_diagnostics.safe_error(exc)
            if isinstance(exc, tc1c.ConnectionFailure):
                failure['connection_details'] = {k: v for k, v in exc.result().items() if k in
                    ('stage', 'exception_type', 'reason', 'errno', 'attempts')}
            return failure
        raise
    finally:
        c._io_deadline = None
    peer = 'unknown'
    installed = False
    try:
        if owned:
            # Check the candidate before installing it or attaching any old helper.
            if _startup_diagnostics.owner_exited(_state):
                return _launch_owner_exit(capture, 'The original launched client exited during attachment.')
            peer = _startup_diagnostics.peer_ownership(_state, c)
            if peer == 'mismatch':
                return dict(ok=False, code='launch_owner_mismatch', error='The connected process does not belong to the original launch. Stop its old entry first.')
            if peer == 'matched' and capture is not None:
                capture.update_owner_identity(_state.get('_real_peer'))
        fresh = _state.get('_launch_deadline') is not None and old is None
        _document_exports.connect_queue(_connection_pool(), c, old, fresh=fresh)
        _ui_operations.connect_unsettled(_connection_pool(), c, old, fresh=fresh)
        if old is not None:
            # Its next snapshot request can reclaim this exact old owner.
            if retired:
                c._html_retired_sessions = retired
            old.close()
            _diagnostic_reads.drop_client(_connection_pool(), old)
        _snapshot_storage().drop_contexts(_state.get('_snapshot_owner'))
        _document_export_storage().drop_owner(_state.get('_snapshot_owner'))
        _state['client'] = c
        installed = True
    finally:
        if not installed:
            c.close()
    if owned:
        _state['_attached_launch_peer'] = 'matched' if peer == 'matched' else 'fresh' if launching else 'unknown'
        environment = _state.get('_launch_environment_base')
        if environment and environment.startswith('ws:'):
            pool = _connection_pool()
            with pool.lock:
                entry = pool.entries.get(_state.get('connection_id'))
                if entry is not None:
                    entry.environment_base = environment if launching or peer == 'matched' else None
    history_owner = _state.get('_html_history_owner')
    if history_owner and port == _state.get('launched_port') and host in ('127.0.0.1','localhost','::1'):
        _html_history.bind_owner(c, history_owner)
    _code_execution.install(c)
    isolated = _state.get('_isolated_process')
    if isolated is not None and port == _state.get('launched_port') and host in ('127.0.0.1', 'localhost', '::1'):
        c._isolated_process = isolated
    observer = _state.get('_desktop_opens')
    if (observer is not None and port == _state.get('launched_port') and host in ('127.0.0.1', 'localhost', '::1')
            and observer.matches(c)):
        c._desktop_opens = observer
    _state['window_key'] = None
    _rec_reset(results=True)  # A new transport generation never inherits a capture.
    prepared = False
    if launching:
        # launch_client proves the application root before helper discovery/prepare.
        pass
    elif _state.get('_code_launch_path'):
        if not _state.get('_launch_deadline'):  # launch_client prepares its configured helper after attach.
            try:
                _code_execution.prepare(sys.modules[__name__], c, _state['_code_launch_path'], time.monotonic() + 120)
                prepared = True
            except _code_execution.Failure as exc:
                return _finish_client_launch(dict(exc.result, stage='helper'),
                                             include_diagnostics=peer == 'matched')
            except (OSError, RuntimeError) as exc:
                return _finish_client_launch(dict(ok=False, code='helper_startup_failed', stage='helper',
                    error=_startup_diagnostics.safe_error(exc)), include_diagnostics=peer == 'matched')
    elif _state.get('_code_launch_processor'):
        if not _state.get('_launch_deadline'):
            try:
                _code_execution.prepare_processor(sys.modules[__name__], c, _state['_code_launch_processor'], time.monotonic() + 120)
                prepared = True
            except _code_execution.Failure as exc:
                return _finish_client_launch(dict(exc.result, stage='helper'),
                                             include_diagnostics=peer == 'matched')
            except (OSError, RuntimeError) as exc:
                return _finish_client_launch(dict(ok=False, code='helper_startup_failed', stage='helper',
                    error='The embedded TestPilot helper startup failed (marker /CTestPilot): ' + _startup_diagnostics.safe_error(exc)),
                    include_diagnostics=peer == 'matched')
    elif _execution.get() is None:
        # A helper opened by the application or /Execute can already be present at attach.
        c._io_deadline = _state.get('_launch_deadline')
        try:
            _code_execution.discover(sys.modules[__name__], c)
        except (OSError, RuntimeError) as exc:
            if (isinstance(exc, OSError) or _code_execution.SETTINGS.enabled
                    or not _connections.client_connected(c) or c._pending):
                tc_disconnect()
                raise
        finally:
            c._io_deadline = None
    if prepared and peer == 'matched' and capture is not None:
        capture.discard()
    # версию соединения сообщаем сразу: иначе её неоткуда узнать, кроме текста отказа
    # «метод требует платформу 1С 8.5.1+, подключено …»
    return f'подключено, сессия {sess}, платформа {_conn_ver(c)}'

def _exe_version(path):
    """Platform version from a standard Windows, Linux or macOS installation path."""
    m = re.search(r'[\\/]1cv8[\\/](?:(?:x86_64|i386|amd64|arm64)[\\/])?'
                  r'(\d+(?:\.\d+)+)[\\/](?:bin[\\/])?1cv8c?(?:\.exe)?$', path or '')
    return m.group(1) if m else ''

def _find_1cv8(want_version=None, *, thin=False):
    """Platform executable: env TC1C_PLATFORM_EXE -> совпадение с want_version (точное/по префиксу) ->
    самая новая по ЧИСЛОВОМУ сравнению версии (не строковому). Только стандартные пути установки."""
    env = os.environ.get('TC1C_PLATFORM_EXE')
    if env and os.path.isfile(env):
        if not thin:
            return env
        name = os.path.basename(env).lower()
        if name in ('1cv8c', '1cv8c.exe'):
            return env
        if name in ('1cv8', '1cv8.exe'):
            candidate = os.path.join(os.path.dirname(env), '1cv8c.exe' if name.endswith('.exe') else '1cv8c')
            return candidate if os.path.isfile(candidate) else None
        return None
    patterns = ([r'C:\Program Files\1cv8\*\bin\1cv8.exe',
                 r'C:\Program Files (x86)\1cv8\*\bin\1cv8.exe',
                 r'C:\Program Files\1cv8\*\bin\1cv8c.exe',
                 r'C:\Program Files (x86)\1cv8\*\bin\1cv8c.exe'] if os.name == 'nt' else
                ['/opt/1cv8/*/*/1cv8', '/opt/1cv8/*/*/1cv8c',
                 '/opt/1cv8/*/1cv8', '/opt/1cv8/*/1cv8c'])
    cands = [c for pattern in patterns for c in glob.glob(pattern) if os.path.isfile(c)]
    if thin:
        cands = [c for c in cands if os.path.basename(c).lower() in ('1cv8c', '1cv8c.exe')]
    if not cands:
        return None
    ver = lambda c: tuple(int(x) for x in _exe_version(c).split('.') if x.isdigit())
    if want_version:
        exact = [c for c in cands if _exe_version(c) == want_version]
        if exact:
            return exact[0]
        pref = [c for c in cands if _exe_version(c).startswith(want_version + '.')]
        return max(pref, key=ver) if pref else None   # запрошенной версии нет — не подменять другой
    return max(cands, key=ver)

def _redacted_launch(fn):
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        # Direct handler calls use the same per-launch privacy boundary.
        mask = _launch_config.REDACTOR.get() or _launch_config.Redactor(bound.arguments)
        token = _launch_config.REDACTOR.set(mask)
        try:
            return mask.result(fn(*args, **kwargs))
        finally:
            _launch_config.REDACTOR.reset(token)
    return wrapped


def _build_launch_args(exe, spec, port, user, password, extra_args, noninteractive_startup, helper_path=None):
    args = [exe, 'ENTERPRISE', spec.argument, '/TESTCLIENT', '-TPort' + str(port), '/DisableStartupMessages']
    if user:
        args.append('/N' + user)
    if password:
        args.append('/P' + password)
    args.extend(str(a) for a in extra_args or [])
    if noninteractive_startup and not any(n == 'disablestartupdialogs' for n, _ in _launch_config.scan(extra_args)):
        args.append('/DisableStartupDialogs')
    if helper_path:
        args += ['/Execute', helper_path]
    return args


@_action('tc_session')
@_redacted_launch
def tc_launch_client(base: str, port: int = None, server: bool = False, user: str = None,
                     password: str = None, version: str = None, exe: str = None,
                     extra_args: list = None, wait: int = 120, connect: bool = True,
                     desktop: typing.Literal['default', 'isolated'] = 'default', html_console_history: bool = False,
                     external_open_mode: typing.Literal['forward', 'record', 'open', 'auto'] = 'forward',
                     noninteractive_startup: StrictBool = False,
                     screen_resolution: list[StrictInt] = None) -> dict:
    """Launch and optionally connect to 1C. Use a file base path, server/infobase with server=true, HTTP(S)
    publication URL, or profile. desktop="isolated" uses a separate Windows/Linux desktop. wait bounds
    startup; connect=false waits for the port only. Credentials in arguments or URLs can appear on the
    process command line.

    Details:
    Explicit parameters override the profile. user/password are infobase credentials. exe is the path
    to 1cv8/1cv8c; omission uses configured or
    auto-detected binaries. A version prefix selects the latest matching build. Omitted port uses a free
    local port; each launch creates a connection_id. wait includes readiness and configured helper setup.
    noninteractive_startup=true disables startup dialogs. Linux needs DISPLAY/XAUTHORITY on default, Xvfb on
    isolated. An isolated client is stopped with the server. Failures report stage and available
    platform/process output. html_console_history retains HTML errors on local Windows/Linux. Linux
    external_open_mode=auto records opens on isolated, opens on default. screen_resolution=[width,height]
    sets isolated Linux resolution (default 1920x1080); set_window_geometry resizes the window itself."""
    error=_window_geometry.resolution_error(screen_resolution,desktop)
    if error:return error
    try:
        spec = _launch_config.validate_launch(base, server, extra_args)
    except _launch_config.ConfigError as exc:
        return dict(ok=False, code=exc.code, error=str(exc))
    if type(noninteractive_startup) is not bool:
        return dict(ok=False, code='invalid_arguments', error='noninteractive_startup must be a boolean.')
    if desktop not in ('default', 'isolated'):
        return {'ok': False, 'code': 'invalid_desktop', 'error': 'desktop must be default or isolated.'}
    if external_open_mode not in ('forward', 'record', 'open', 'auto'):
        return dict(ok=False, code='invalid_arguments', error='Use forward, record, open or auto for external_open_mode.')
    auto_opens = external_open_mode == 'auto'
    if auto_opens and sys.platform != 'linux':
        return dict(ok=False, code='external_open_mode_unsupported', error='auto requires a Linux client launch.')
    if external_open_mode in ('record', 'open') and (sys.platform != 'linux' or desktop != 'isolated'):
        return dict(ok=False, code='external_open_mode_unsupported', error='record and open require an isolated Linux client.')
    if auto_opens:
        external_open_mode = 'record' if desktop == 'isolated' else 'open'
    if desktop == 'isolated' and os.name != 'nt' and sys.platform != 'linux':
        return {'ok': False, 'code': 'isolated_desktop_unsupported',
                'error': 'Isolated desktops are supported on Windows 10 or newer and Linux. Use desktop=default.'}
    if _connections.owns_launch(_state):
        return {'ok': False, 'code': 'client_already_launched', 'error': 'Stop the owned client before reusing this connection.'}
    thin = spec.mode == 'ws'
    exe = exe or (_find_1cv8(version, thin=True) if thin else _find_1cv8(version))
    allowed = ('1cv8.exe', '1cv8c.exe') if os.name == 'nt' else ('1cv8', '1cv8c')
    if thin and (not exe or os.path.basename(exe).lower() != allowed[1] or not os.path.isfile(exe)):
        return dict(ok=False, code='thin_client_required', error='A publication requires a matching 1cv8c executable. Pass exe or configure TC1C_PLATFORM_EXE.')
    if not exe or not os.path.isfile(exe):
        return {'ok': False, 'error': '1C platform executable not found ? pass exe or set TC1C_PLATFORM_EXE'}
    if os.path.basename(exe).lower() not in allowed:
        return {'ok': False, 'error': 'only %s may be launched' % ', '.join(allowed)}
    if spec.mode == 'file' and not os.path.isdir(base):
        return {'ok': False, 'error': 'base: no such infobase directory ? %s' % base}
    if desktop == 'default' and sys.platform == 'linux' and not os.environ.get('DISPLAY'):
        return {'ok': False, 'code': 'graphical_session_unavailable',
                'error': 'Launch requires a graphical session. Start the MCP server in the desktop session '
                         'or supply its DISPLAY and XAUTHORITY environment variables.'}
    actual_version = _exe_version(exe) or _exe_version(os.path.realpath(exe))
    if thin and actual_version and version and not (actual_version == version or actual_version.startswith(version + '.')):
        return dict(ok=False, code='thin_client_required', error='The thin-client executable does not match the requested version.')
    if not version or (actual_version and actual_version.startswith(version + '.')):
        version = actual_version or None
    version_source='detected' if actual_version and version==actual_version else 'declared' if version else 'default_hint'
    if port is None:
        port = _connections.free_port()
    try:
        helper = _code_execution.launch_config(_state.get('_code_epf'), _state.get('_code_processor'), python_api=_execution.get() is not None)
    except _code_execution.Failure as exc:
        return dict(exc.result)
    helper_path = helper['path'] if helper and helper.get('mode') == 'epf' else None
    processor = helper['processor'] if helper and helper.get('mode') == 'processor' else None
    has_execute = any(str(a).lower().startswith('/execute') for a in (extra_args or []))
    if helper_path and has_execute:
        return {'ok': False, 'code': 'conflicting_execute_argument',
                'error': 'The configured Testpilot processing already uses /Execute.'}
    if processor and has_execute:
        return {'ok': False, 'code': 'conflicting_execute_argument',
                'error': 'The embedded Testpilot processing (code_processor) does not use /Execute; remove /Execute from extra_args.'}
    args = _build_launch_args(exe, spec, port, user, password, extra_args, noninteractive_startup, helper_path)
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    deadline = time.monotonic() + max(1, wait)
    _state['_startup_stage'] = 'process_start'
    history_port = None
    if html_console_history and sys.platform != 'win32':
        pool = _connection_pool()
        try:
            with pool.lock:
                excluded = {port}
                for entry in pool.entries.values():
                    excluded.update((entry.port, entry.state.get('_html_inspector_port')))
                history_port = _html_history.launch_port(excluded)
                _state['_html_inspector_port'] = history_port
        except (_html_history.InspectorError, OSError) as exc:
            _state.pop('_startup_stage', None)
            return dict(ok=False, code='html_history_unavailable', error=str(exc))
    capture = _startup_diagnostics.Capture(dict(base=base, password=password, extra_args=extra_args),
                                            desktop, deadline, _launch_config.REDACTOR.get())
    _state.update(_startup_capture=capture, desktop=desktop, launched_port=port, _launch_version=version,
                  _launch_version_source=version_source,
                  _code_launch_path=helper_path, _code_launch_processor=processor)
    if _exe_version(os.path.realpath(exe)):
        _state['_launch_native_path'] = os.path.realpath(exe)
    args += capture.platform_args()
    observer = None
    out = dict(ok=True, pid=None, port=port, exe=exe, version=version, desktop=desktop, application_ready=None)
    try:
        if time.monotonic() >= deadline:
            raise TimeoutError('The startup deadline expired before process creation.')
        if desktop == 'isolated':
            if os.name == 'nt':
                from _desktop_windows import IsolatedProcess
                proc = IsolatedProcess()
                # Register the owner before OS acquisition, including partial jobs.
                _state.update(_isolated_process=proc, launched_process=proc)
                proc.start(args, streams=capture.writers)
            else:
                from _desktop_linux import IsolatedProcess
                proc = IsolatedProcess()
                _state.update(_isolated_process=proc, launched_process=proc)
                settings = dict(history_port=history_port, external_open_mode=external_open_mode,
                                startup_capture=capture.supervisor_settings(),
                                capture_platform_output=capture.platform_mode == 'redirected_to_stdout')
                if auto_opens:
                    settings['verify_open_port'] = port
                if screen_resolution is not None:settings['screen_resolution']=screen_resolution
                proc.start(args, deadline=deadline, **settings)
                if getattr(proc,'screen_resolution',None):
                    _state['screen_resolution']=out['screen_resolution']=proc.screen_resolution
        else:
            environment = None
            if auto_opens:
                from _external_opens import DesktopOpens
                observer = DesktopOpens()
                _state['_desktop_opens'] = observer
                environment = observer.environment
            if history_port:
                environment = dict(os.environ if environment is None else environment,
                                   WEBKIT_INSPECTOR_SERVER='127.0.0.1:' + str(history_port))
            proc = subprocess.Popen(args, creationflags=flags, close_fds=True, env=environment,
                                    start_new_session=os.name != 'nt', stdin=subprocess.DEVNULL, **capture.streams())
            _state['launched_process'] = proc
        _state['launched_pid'] = out['pid'] = proc.pid
        identity = _startup_diagnostics.process_identity(proc.pid)
        _state['_launch_identity'] = identity
        if observer is not None:
            observer.verify(port, deadline)
            _state['_real_peer'] = (observer.process.pid, observer.process.create_time())
        running = _startup_diagnostics.running_owner(_state)
        capture.bind_owner(running, _state.get('_real_peer') or identity)
        _state.pop('_html_history_owner', None)
        if html_console_history:
            try:
                history = observer.process if observer is not None else _html_history.psutil.Process(proc.pid)
                _state['_html_history_owner'] = (history.pid, history.create_time(), history_port)
            except _html_history.psutil.Error:
                return _finish_client_launch(dict(ok=False, code='html_history_unavailable', error='Could not identify the launched process.'))
        if auto_opens:
            out['external_open_mode'] = external_open_mode
        _state['_startup_stage'] = 'port'
        up = False
        while time.monotonic() < deadline and running.poll() is None:
            sock = socket.socket()
            try:
                sock.settimeout(max(.001, min(1, deadline - time.monotonic())))
                try:
                    up = sock.connect_ex(('127.0.0.1', port)) == 0
                except OSError:
                    up = False
                if up and not connect:
                    from types import SimpleNamespace
                    if _startup_diagnostics.peer_ownership(_state, SimpleNamespace(s=sock)) == 'mismatch':
                        return _finish_client_launch(dict(ok=False, code='launch_owner_mismatch', error='A different process owns the test-client port.'))
                    capture.update_owner_identity(_state.get('_real_peer'))
            finally:
                sock.close()
            if up:
                break
            time.sleep(max(0, min(.25, deadline - time.monotonic())))
        if not up or running.poll() is not None or time.monotonic() >= deadline:
            return _finish_client_launch(_startup_refusal(out, running, 'The client did not open its test-client port.'))
        if not connect:
            if helper_path:
                out['execution_ready'] = False
            return _finish_client_launch(out)
        _state['_launching'] = True
        _state['_launch_deadline'] = deadline
        last = {}
        while time.monotonic() < deadline and running.poll() is None:
            _state['_startup_stage'] = 'handshake'
            try:
                attached = tc_connect(port, version=version)
                if isinstance(attached, dict) and not attached.get('ok'):
                    return _finish_client_launch({**out, **attached})
                out['connected'] = attached
                client = _state.get('client')
                if not _connections.client_connected(client):
                    raise ConnectionError('The startup attachment did not establish a transport.')
                if observer is not None and getattr(client, '_desktop_opens', None) is not observer:
                    return _finish_client_launch(dict(ok=False, code='external_open_mode_unavailable',
                        error='The connected client does not own the verified opener.'))
                _state['_startup_stage'] = 'application'
                if _connection_readiness.supported(sys.modules[__name__], client):
                    last = _connection_readiness.wait_startup(client, running, deadline)
                    if not last['ok']:
                        return _finish_client_launch(_startup_refusal(out, running,
                            'The application did not become ready.', **{k: v for k, v in last.items() if k != 'ok'}))
                    out['application_ready'] = True
                else:
                    out['readiness_check'] = 'unsupported_platform_version'
                break
            except (OSError, RuntimeError) as exc:
                # A closed transport can be retried only during this owned startup.
                if isinstance(exc, tc1c.ConnectionFailure):
                    last = {'connect_error': _startup_diagnostics.safe_error(exc)}
                    last['connection_details'] = {k: v for k, v in exc.result().items() if k in
                                                  ('stage', 'exception_type', 'reason', 'errno', 'attempts')}
                elif not isinstance(exc, TimeoutError) or not last.get('connection_details'):
                    last['connect_error'] = _startup_diagnostics.safe_error(exc)
                if _state.get('_startup_stage') == 'application' and _connections.client_connected(_state.get('client')):
                    return _finish_client_launch(dict(out, ok=False, code='connection_failed',
                        error='Application readiness could not be established on the attached transport.', **last))
                time.sleep(max(0, min(.25, deadline - time.monotonic())))
        else:
            return _finish_client_launch(_startup_refusal(out, running, 'The client could not be connected before the startup deadline.', **last))
        _state['_startup_stage'] = 'helper'
        if helper_path:
            try:
                _code_execution.prepare(sys.modules[__name__], client, helper_path, deadline)
                out['execution_ready'] = True
            except _code_execution.Failure as exc:
                return _finish_client_launch({**out, **exc.result})
            except (OSError, RuntimeError) as exc:
                return _finish_client_launch(dict(out, ok=False, code='helper_startup_failed',
                    error=_startup_diagnostics.safe_error(exc)))
        elif processor:
            try:
                _code_execution.prepare_processor(sys.modules[__name__], client, processor, deadline)
                out['execution_ready'] = True
            except _code_execution.Failure as exc:
                return _finish_client_launch({**out, **exc.result})
            except (OSError, RuntimeError) as exc:
                return _finish_client_launch(dict(out, ok=False, code='helper_startup_failed',
                    error='The embedded TestPilot helper startup failed (marker /CTestPilot): ' + _startup_diagnostics.safe_error(exc)))
        elif _execution.get() is None and _connection_readiness.supported(sys.modules[__name__], client):
            # Preserve normal MCP discovery, but after readiness and within the
            # same deadline. Python clients without a helper need no full scan.
            with _connection_readiness.transport_budget(client, deadline):
                try:
                    _code_execution.discover(sys.modules[__name__], client)
                except (OSError, RuntimeError) as exc:
                    if (isinstance(exc, OSError) or _code_execution.SETTINGS.enabled
                            or not _connections.client_connected(client) or client._pending or client._pending_uncertain):
                        return _finish_client_launch(dict(out, ok=False, code='connection_failed',
                            error='Could not finish startup discovery.', connect_error=_startup_diagnostics.safe_error(exc)))
        if (time.monotonic() >= deadline or running.poll() is not None or not _connections.client_connected(client)
                or _state.get('client') is not client or client._pending or client._pending_uncertain):
            return _finish_client_launch(_startup_refusal(out, running, 'Startup did not finish on a ready connection.'))
        return _finish_client_launch(out)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        capture.close_writers()
        if _state.get('launched_process') is not None:
            _state['launched_pid'] = getattr(_state['launched_process'], 'pid', None)
            out['pid'] = _state['launched_pid']
        stage = _state.get('_startup_stage', 'process_start')
        code = ('client_start_timeout' if isinstance(exc, TimeoutError) and time.monotonic() >= deadline
                else 'external_open_mode_unavailable' if auto_opens and stage == 'process_start'
                else 'isolated_desktop_unavailable' if desktop == 'isolated' and stage == 'process_start'
                else 'client_start_failed' if stage == 'process_start' else 'connection_failed')
        if observer is not None and not _connections.owns_launch(_state):
            observer.finish()
            _state.pop('_desktop_opens', None)
        return _finish_client_launch(dict(out, ok=False, code=code,
            error='Could not start the test client: ' + _startup_diagnostics.safe_error(exc)))
    except BaseException:
        # Interrupting launch is not permission to lose partially acquired owners.
        _finish_client_launch(dict(ok=False, code='client_start_failed', error='The launch was interrupted.'))
        raise
    finally:
        capture.close_writers()
        _state.pop('_launching', None)
        _state.pop('_launch_deadline', None)


def _startup_refusal(result, owner, message, **details):
    try:
        exited = owner.poll() is not None
    except OSError:
        exited = False
    return dict(result, ok=False, code='client_exited' if exited else 'client_start_timeout',
                error='The test client exited before startup completed. ' + message if exited else message,
                **details)


def _finish_client_launch(result, *, include_diagnostics=True):
    capture = _state.get('_startup_capture')
    if result['ok']:
        if capture is not None and _state.get('client') is not None:
            capture.discard()
        _state.pop('_startup_stage', None)
        return result
    mask = _launch_config.REDACTOR.get() or (capture.mask if capture is not None else None)
    result.setdefault('stage', _state.get('_startup_stage', 'process_start'))
    result.setdefault('application_ready', False)
    if result['stage'] in ('port', 'handshake', 'application', 'helper'):
        result['application_ready'] = result.get('application_ready') is True
    result.update(_startup_diagnostics.exit_details(_state))
    if _connections.owns_launch(_state):
        _state['_startup_stage'] = 'cleanup'
        _state['_collect_startup_output'] = include_diagnostics
        try:
            cleanup = tc_stop_client(graceful_timeout=0)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            cleanup = dict(ok=False, error=_startup_diagnostics.safe_error(exc))
        finally:
            _state.pop('_collect_startup_output', None)
        result['client_stopped'] = cleanup['ok']
        if not cleanup['ok']:
            result['cleanup_error'] = cleanup['error']
    elif capture is not None:
        capture.finalize()
        _state.pop('_startup_capture', None)
        _state.pop('_html_inspector_port', None)
    if include_diagnostics and 'diagnostics' not in result:
        _startup_diagnostics.enrich(result, capture)
    if not _connections.owns_launch(_state):
        _state.pop('_startup_stage', None)
    return mask.result(result) if mask is not None else result


@_action('tc_session')
def tc_stop_client(graceful_timeout: float = 15) -> dict:
    """Stop and disconnect a client started by launch_client. Try normal exit for graceful_timeout seconds, then
    force if needed. 0 forces immediately. Unsaved changes may be lost.

    Details:
    Default wait is 15 seconds, range 0..120. Known exit questions can be confirmed. Returns
    shutdown=graceful/forced/already_exited; forced adds shutdown_reason. A failed stop retains ownership for
    retry."""
    import math
    if (isinstance(graceful_timeout, bool) or not isinstance(graceful_timeout, (int, float))
            or not math.isfinite(graceful_timeout) or not 0 <= graceful_timeout <= 120):
        return {'ok': False, 'code': 'invalid_timeout', 'error': 'graceful_timeout must be a number from 0 to 120 seconds.'}
    pid = _state.get('launched_pid')
    if not _connections.owns_launch(_state):
        return {'ok': False, 'error': 'no client was launched through tc_launch_client'}
    proc = _state.get('launched_process')
    isolated = _state.get('_isolated_process')
    observer = _state.get('_desktop_opens')
    # Validate ownership before disconnecting or signalling anything.
    if isolated is not None:
        if isolated is not proc or pid is not None and proc.pid != pid:
            return {'ok': False, 'pid': pid, 'error': 'The isolated process is no longer owned by this connection.'}
    elif proc is None or proc.pid != pid or pid is None:
        return {'ok': False, 'pid': pid, 'error': 'The launched process is no longer owned by this connection.'}
    port = _state.get('launched_port')
    cl = _state.get('client')
    local = str(getattr(cl, 'host', '') or '').lower() in ('127.0.0.1', 'localhost', '::1', '')
    own_connection = cl is not None and port is not None and getattr(cl, 'port', None) == port and local
    shutdown = {'shutdown': 'already_exited'}
    process = observer if observer is not None and observer.process is not None else proc
    if pid is not None and process.poll() is None:
        if not graceful_timeout:
            reason = {'shutdown_reason': 'graceful_shutdown_disabled'}
        elif not own_connection or getattr(cl, 's', None) is None:
            reason = {'shutdown_reason': 'test_connection_unavailable'}
        else:
            with _code_execution.internal(cl):
                reason = _client_shutdown.graceful_exit(cl, process, graceful_timeout)
        shutdown = {'shutdown': 'forced', **reason} if reason else {'shutdown': 'graceful'}
    if own_connection:
        # Close our socket first: killing 1C first can leave its listening port
        # in TIME_WAIT and prevent an immediate launch on POSIX.
        tc_disconnect(force=True)
    if isolated is not None:
        try:
            isolated.close()
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {'ok': False, 'pid': pid, **shutdown, 'error': 'Could not stop the isolated client: %s' % _startup_diagnostics.safe_error(exc)}
    elif os.name != 'nt':
        try:
            from contextlib import nullcontext
            capture = _state.get('_startup_capture')
            # No watcher/status poll can reap the leader between checking its
            # owned Popen and signalling that session's process group.
            with (capture.owner_lock if capture is not None else nullcontext()):
                if proc.poll() is None:
                    import signal
                    # Each client starts in its own session; never signal the MCP server's group.
                    os.killpg(pid, signal.SIGKILL)
            if observer is not None:
                observer.stop()
            proc.wait(timeout=10)
            if observer is not None:
                observer.finish()
                _state.pop('_desktop_opens', None)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {'ok': False, 'pid': pid, **shutdown, 'error': 'Could not stop the test client: %s' % _startup_diagnostics.safe_error(e)}
    elif proc is None or proc.poll() is None:
        try:
            p = subprocess.run(['taskkill', '/PID', str(pid), '/F', '/T'], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {'ok': False, 'pid': pid, **shutdown, 'error': 'Could not stop the test client: %s' % _startup_diagnostics.safe_error(exc)}
        if p.returncode != 0:
            err = (p.stderr or p.stdout or b'').decode('cp866', 'replace').strip()
            return {'ok': False, 'pid': pid, **shutdown, 'returncode': p.returncode,
                    'error': 'taskkill did not end the process: %s' % (err or 'code %d' % p.returncode)}
        if proc is not None:
            try:
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired) as exc:
                return {'ok': False, 'pid': pid, **shutdown, 'error': 'Could not reap the test client: %s' % _startup_diagnostics.safe_error(exc)}
    capture = _state.get('_startup_capture')
    if capture is not None:
        if _state.get('_collect_startup_output'):
            capture.finalize()
        else:
            capture.release()
        if not capture.stopped_cleanup():
            return dict(ok=False, pid=pid, **shutdown, error='The client stopped, but its startup output could not be released. Retry stop_client.')
        _state.pop('_startup_capture', None)
    _state['launched_pid'] = None
    _state.pop('_isolated_process', None)
    _state.pop('_html_history_owner', None)
    _state.pop('launched_process', None)
    _state.pop('_html_inspector_port', None)
    _state.pop('launched_port', None)
    _state.pop('_code_launch_path', None)
    _state.pop('_code_launch_processor', None)
    for name in ('_startup_stage', '_launch_version', '_launch_version_source', '_launch_identity', '_launch_native_path', '_real_peer',
                 '_launch_environment_base', '_attached_launch_peer'):
        _state.pop(name, None)
    return {'ok': True, 'stopped_pid': pid, **shutdown}

@_action('tc_session')
def tc_disconnect(force: bool = False) -> str:
    """Close the connection to the test client. force=true interrupts a pending network call;
    its result may be unknown. The 1C application remains running."""
    _snapshot_storage().drop_contexts(_state.get('_snapshot_owner'))
    _document_export_storage().drop_owner(_state.get('_snapshot_owner'))
    c = _state['client']
    if c:
        _diagnostic_reads.drop_client(_connection_pool(), c)
        _document_exports.remember_queue(_connection_pool(), c)
        _ui_operations.remember_unsettled(_connection_pool(), c)
        if not force and not vars(c).get('_ui_action_unsettled'):
            _html_context_snapshots.release_session(sys.modules[__name__],c)
        c.close(); _state['client'] = None; _state['window_key'] = None
    _state.pop('_attached_launch_peer', None)
    _rec_reset(results=True)
    return 'disconnected'


@_action('tc_session')
def tc_list_connections() -> dict:
    """List clients and their connection_id, connection/launch state, busy action and elapsed time. Reads manager observations.

    Details:
    Reports profile, host, port, base, user and recording status. connected describes an open connection.
    process_alive tracks owned launches. startup_stage covers startup/cleanup; protocol_state and
    pending_replies describe known replies. Reads local observations."""
    return {'ok': True, 'connections': _connection_pool().list()}


@_action('tc_session')
def tc_wait_client_ready(timeout: float = 30.0) -> dict:
    """Wait for a responsive connected application. Positive seconds, up to 3600, including the queue.

    Details:
    Recover known late replies, then read application windows once. Does not reconnect, repeat edits, or
    complete other pending operations. Does not prove business logic has finished; verify the expected
    application state separately."""
    action = 'wait_client_ready'
    invalid = _connection_readiness.public_error(action, {'timeout': timeout})
    if invalid:
        return invalid
    timeout = _connection_readiness.timeout_value({'timeout': timeout})
    deadline = _html_dom.DEADLINE.get()
    if deadline is None:
        deadline = time.monotonic() + timeout
    def observe_ready():
        capture = _state.get('_startup_capture')
        owned_peer = capture is not None and _state.get('_attached_launch_peer') in ('fresh', 'matched')
        result = _connection_readiness.wait(sys.modules[__name__], _state.get('client'), deadline,
                                           mask=capture.mask if owned_peer else None)
        if result.get('ok') and owned_peer:
            capture.request_discard()
        return result
    admitted = _connection_readiness.ADMISSION.get()
    if admitted is not None:
        return observe_ready()
    # Internal/direct Python-handler invocation must also own the sole reader.
    try:
        admitted = _connection_readiness.capture_admission(_connection_pool(), _state.get('connection_id'))
    except _connections.ConnectionError as exc:
        return _connection_readiness.connection_failure(exc)
    with _connection_readiness.admitted(admitted):
        return _connection_readiness.with_connection(admitted, deadline, observe_ready)


@_action('tc_session')
def tc_list_profiles() -> dict:
    """List named launch/connect profiles and their descriptions and settings, without passwords.
    Pass the name as profile to the listed action. Does not connect to or launch a client."""
    return _profiles.listing()


@_action('tc_execute_code')
def tc_execute_code(code: str, context: typing.Literal['client', 'server'],
                    parameters: dict = None, timeout: float = 180) -> dict:
    """Execute BSL code in client service-form or server context. Read named inputs via Параметры; assign output
    to Результат. Example returning 200: context="server", parameters={"amount":100}, code='Результат = Параметры["amount"] *
    2;'

    Details:
    parameters accepts named values, including strings/numbers/booleans/arrays. Examples (entries can be
    combined): {"amount":100,"text":"Example","numbers":[10,20,30]}
    {"date":{"$type":"date","value":"2026-09-21T12:00:00"}}
    {"item":{"$type":"ref","metadata":"Справочник.Номенклатура","uuid":"..."}}
    {"vat":{"$type":"enum","metadata":"Перечисление.СтавкиНДС","value":"НДС20"}} Typed values and arrays
    become corresponding 1C values; returned references can be reused unchanged. 0<timeout<=3600 seconds
    (default 180). Timeout does not cancel execution; the next call retrieves the pending result before
    accepting new code. Returned dates/references carry type information."""
    return _code_execution.execute(sys.modules[__name__], _need(), mode='code', context=context,
                                   code=code, parameters=parameters, timeout=timeout,
                                   check_permissions=_execution.get() is None)


class TesterApplicationBinding(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra='forbid')

    profile: str
    window_title_pattern: str


@_action('tc_run_compatible_scenario')
def tc_run_compatible_scenario(path: str | list[str], framework: typing.Literal['tester', 'vanessa'] = 'tester', parameters: dict | list | str | int | float | bool = None,
                               roots: list[str] = None, timeout: float = 1800,
                               check_only: bool = False, application_name: str = '', stop_on_failure: bool = False,
                               applications: dict[str, list[str]] = None, metadata_path: str = None,
                               environments_path: str = None,
                               result_mode: typing.Literal['summary', 'full'] = 'summary', settings_path: str = None,
                               application_bindings: dict[str, TesterApplicationBinding] = None) -> dict:
    """Run a compatible scenario from a manager file, directory or ordered file list. check_only validates
    without execution. framework="tester" runs Tester BSL; framework="vanessa" runs Vanessa .feature files.

    Details:
    timeout limits execution in seconds; stop_on_failure stops a suite at its first failure. roots lists
    scenario/library directories. Vanessa accepts settings_path to VAParams.json and named parameters for
    global variables. check_only reports unknown or unsupported phrases. Set application_name or connection_id
    to select the initial 1C client when needed. Tester accepts applications, metadata_path and environments_path.
    application_bindings maps Tester application names to a connection profile and an optional window_title_pattern.
    Returns the source location on failure. result_mode=full adds steps."""
    import compatible_scenarios
    options = {}
    if framework == 'vanessa':
        if application_bindings is not None:
            return dict(ok=False, code='invalid_arguments', error='application_bindings requires framework="tester".')
        options.update(settings_path=settings_path, connection_id=_compatible_origin.get(),
                       deadline=_compatible_deadline.get())
    elif settings_path is not None:
        return dict(ok=False, code='invalid_arguments', error='settings_path requires framework="vanessa".')
    else:
        options['application_bindings'] = application_bindings
    return compatible_scenarios.run(sys.modules[__name__], path=path, framework=framework,
        parameters=parameters, roots=roots, timeout=timeout, check_only=check_only, application_name=application_name,
        stop_on_failure=stop_on_failure, applications=applications, metadata_path=metadata_path,
        environments_path=environments_path, **options)


@_action('tc_execute_query')
def tc_execute_query(query: str, parameters: dict = None, limit: int = 100, timeout: float = 180) -> dict:
    """Execute a 1C query/batch with current user permissions. Bind &name through parameters={"name":"value"}.
    Returns the final selection with columns/rows/returned_rows/truncated; limit is 1–500.

    Details:
    Batches can create/drop temporary tables. В (&numbers) accepts an array. parameters supports strings,
    numbers, booleans, arrays and typed dates/references/enums, e.g.
    {"date":{"$type":"date","value":"2026-09-21T12:00:00"}},
    {"item":{"$type":"ref","metadata":"Справочник.Номенклатура","uuid":"..."}},
    {"vat":{"$type":"enum","metadata":"Перечисление.СтавкиНДС","value":"НДС20"}}. Returned typed references
    can be reused. РАЗРЕШЕННЫЕ is added if absent in the first ВЫБРАТЬ per batch statement. limit defaults to
    100. 0<timeout<=3600 seconds (default 180); the query can continue after timeout."""
    return _code_execution.execute(sys.modules[__name__], _need(), mode='query', context='server',
                                   query=query, parameters=parameters, limit=limit, timeout=timeout,
                                   check_permissions=_execution.get() is None)

@_action('tc_get_metadata')
def tc_get_metadata(name: str = None, meta_type: str = None, search: str = None,
                    field_search: str = None, sections: list[str] = None,
                    limit: int = 100, offset: int = 0, timeout: float = 180) -> dict:
    """Get metadata of the current 1C configuration. No filters: configuration summary. Use name (e.g.
    Документ.ЗаказКлиента) for object details; sections selects fields, table_parts, values, properties. Or
    filter objects by meta_type (e.g. Справочник) and search; field_search finds fields instead. Both
    searches match part of a name or synonym, ignoring case.

    Details:
    Lists: limit 1..500, offset >= 0. timeout: maximum wait in seconds, 0 < timeout <= 3600."""
    from _service_metadata import metadata_options
    options = metadata_options(name, meta_type, search, field_search, sections, limit, offset)
    return _code_execution.execute(sys.modules[__name__], _need(), mode='metadata', context='server',
                                   options=options, timeout=timeout, check_permissions=_execution.get() is None)


@_action('tc_list_custom_bsl_functions')
def tc_list_custom_bsl_functions() -> dict:
    """List available custom BSL functions.
    Returns their names, descriptions, execution contexts, parameters and result descriptions.
    Use tc_execute_custom_bsl_function to run a listed function."""
    from _service_metadata import list_functions
    return list_functions(sys.modules[__name__], _need(), check_permissions=_execution.get() is None)


@_action('tc_execute_custom_bsl_function')
def tc_execute_custom_bsl_function(name: str, parameters: dict = None, timeout: float = 180) -> dict:
    """Execute a custom BSL function. Pass its name and parameters obtained from tc_list_custom_bsl_functions.

    Details:
    The registered function determines the execution context. Returns result. Parameters support JSON values
    and typed objects, e.g. {"$type":"date","value":"2026-09-21T12:00:00"}. ref and enum objects use
    metadata plus uuid or value respectively. timeout is the maximum wait in seconds
    (default 180), greater than 0 and at most 3600. A timeout does not cancel execution; the next execution
    call first reads the pending result."""
    return _code_execution.execute(sys.modules[__name__], _need(), mode='function', context='server',
                                   name=name, parameters=parameters, timeout=timeout,
                                   check_permissions=_execution.get() is None)


# ============================== журнал вызовов ===============================
@_action('tc_session')
def tc_start_logging(screenshot_mode: typing.Literal['off', 'actions', 'all'] = None,
                     reports: list[typing.Literal['html', 'allure', 'pdf', 'none']] = None) -> dict:
    """Start a call journal. screenshot_mode=off/actions/all; reports=["html","allure","pdf"] or ["none"] for
    JSONL only. Stop with stop_logging to finalize reports.

    Details:
    Repeated start keeps the current journal. Omitted options follow server settings; the response lists
    selected reports. actions captures changes and errors. Files are saved on the server. PDF needs
    1c-testpilot[pdf]."""
    if not LOGGING:
        return {'ok': False, 'code': 'logging_disabled', 'error': 'Call logging is disabled.'}
    if _state.get('client') is None and not _state.get('connection_id'):
        return {'ok': False, 'code': 'not_connected', 'error': 'Connect or launch a test client before starting call logging.'}
    if screenshot_mode is not None and screenshot_mode not in _call_logging.MODES:
        return {'ok': False, 'code': 'invalid_logging_mode', 'error': 'screenshot_mode must be off, actions or all.'}
    journal = _state.get('_call_journal')
    if journal is not None and journal.active:
        return {**journal.status(), 'already_active': True}
    if journal is not None:
        journal.stop(wait_pdf=False)
    journal = _journal_store().start(_state.get('connection_id'), screenshot_mode, reports)
    if isinstance(journal, dict):
        return journal
    _state['_call_journal'] = journal
    context=_execution.get()
    if context is not None and 'pdf' in journal.reports:
        context.pdf_journals.add(journal)
    return journal.status()


@_action('tc_session')
def tc_stop_logging() -> dict:
    """Stop call logging, finalize selected reports and return their paths. Does not stop the client."""
    if not LOGGING:
        return {'ok': False, 'code': 'logging_disabled', 'error': 'Call logging is disabled.'}
    journal = _state.get('_call_journal')
    return journal.stop() if journal is not None else {'ok': True, 'active': False}


@_action('tc_session')
def tc_get_logging_status() -> dict:
    """Return call logging status, paths, call count, disk usage and any reason recording stopped."""
    if not LOGGING:
        return {'ok': False, 'code': 'logging_disabled', 'error': 'Call logging is disabled.'}
    journal = _state.get('_call_journal')
    return journal.status() if journal is not None else {'ok': True, 'active': False}


# ============================== окно / дерево ================================
@_action('tc_session')
def tc_get_artifact_link(artifact_id: str = None, logging_id: str = None,
                         report: typing.Literal['pdf'] = None, timeout: StrictFloat | StrictInt = 120) -> dict:
    """Get a temporary HTTP download URL for a produced artifact_id or a completed logging_id (ZIP). Provide
    exactly one ID. With logging_id, report=pdf downloads only the finished PDF.

    Details:
    Works after disconnect; does not read 1C. timeout bounds preparation; links can be reused until expiry.
    Download via HTTP GET; HEAD and Range are supported. Request a new link after expiry."""
    return _artifacts.link(artifact_id,logging_id,report,None,timeout,_html_dom.DEADLINE.get())


def _save_screenshot(shot, target, return_image, *, client=None, socket=None):
    if not isinstance(shot,_screenshots.Screenshot) or target is None:
        return shot
    deadline=_html_dom.DEADLINE.get()
    def check():
        _artifacts.check_deadline(deadline)
        from _html_desktop import CANCELLATION
        cancel=CANCELLATION.get()
        if cancel is not None and cancel.cancelled.is_set():
            _artifacts.fail('artifact_timeout','Screenshot saving was cancelled before publication.')
        if client is not None and (_state.get('client') is not client or vars(client).get('s') is not socket
                or getattr(client,'_interrupted',False)):
            _artifacts.fail('screenshot_client_changed','The screenshot connection changed before saving.')
    try:
        receipt,info=_artifacts.save_png(target,shot.png,check)
        _artifacts.attach_file(receipt,_state.get('connection_id'),info=info,deadline=deadline)
        shot.metadata.update(receipt)
        shot.include_image=return_image
    except _artifacts.ArtifactError as exc:
        shot.metadata.update(exc.result(),captured=True,file_saved=exc.details.get('file_saved',False))
        shot.include_image=False
    return shot


@_action('tc_app')
def tc_get_screenshot(scale: int = 100, grid: bool = False, region: list[int] = None,
                      filename: str = None, return_image: StrictBool = True):
    """Capture the connected 1C window with popups as an image, without changing focus. Requires a local client
    on Windows or Linux with X11/XWayland and desktop access. scale: 25..100 percent. Optional
    region=[x,y,width,height] uses original screenshot pixels; grid labels those coordinates. filename saves
    a PNG inside the Testpilot artifact directory. return_image=false requires filename and returns metadata
    only.

    Details:
    capture_complete=false means some popups are missing. Screenshots are not recorded in scenarios."""
    if not SCREENSHOTS:
        return {'ok': False, 'code': 'screenshots_disabled', 'error': 'Screenshots are disabled on this server.'}
    try:
        target=_artifacts.destination(sys.modules[__name__],filename,return_image)
        client=_need()
        socket=vars(client).get('s')
        return _save_screenshot(_screenshots.capture(client, scale=scale, grid=grid, region=region),target,return_image,
                                client=client,socket=socket)
    except _artifacts.ArtifactError as exc:
        return exc.result()
    except _screenshots.CaptureError as exc:
        return {'ok': False, 'code': exc.code, 'error': str(exc)}


@_action('tc_app')
def tc_get_window_geometry(timeout: StrictFloat | StrictInt = 10) -> dict:
    """Measure the connected client's native main window and screen in pixels.
    Local Windows/Linux X11; works on isolated desktops, independent of active form or screenshot settings."""
    return _window_geometry.request(sys.modules[__name__],_need(),timeout)


@_action('tc_app')
def tc_set_window_geometry(operation: typing.Literal['resize','maximize','restore'] = 'resize',
                           width: StrictInt = None,height: StrictInt = None,
                           timeout: StrictFloat | StrictInt = 10) -> dict:
    """Resize, maximize or restore the local 1C main window (not a logical form). resize requires width and
    height in pixels; maximize fills the owned Linux Xvfb screen.

    Details:
    Returns measured geometry, operation_sent, changed and verified. On refusal/uncertain effect read
    geometry before retrying."""
    return _window_geometry.request(sys.modules[__name__],_need(),timeout,'resize' if operation is None else operation,width,height)


@_action('tc_app')
def tc_get_active_window() -> dict:
    """Read the active 1C window, title, type and address. Use get_child_objects for its form metadata.
    client_busy with dialog.ref can identify a local file dialog for answer_file_dialog.

    Details:
    title is the form caption (null: absent or unreadable); url is empty without a link. form_name is a
    metadata name, only attempted when the window supplies no caption and may remain absent; absence says
    nothing about the form. Platform version belongs to the connection; version refusals report
    available_since. addressable=false means no element address, not a window type. native=true with
    recovery=close_window identifies a local preview. active_window_unavailable gives recovery guidance;
    no_active_work_window means open a form using tc_execute_command. A confirmed local system file dialog
    contains dialog.ref."""
    c = _need()
    w = _window(c, inspect_file_dialog=True)
    if w.get('code') == 'client_busy':
        return w
    if _compatible_raw.get():
        w['_window_caption'] = w.get('title')
    # заголовок берём у дочерней формы: в ответе самого окна его либо нет, либо он неотличим от
    # имени класса. Иначе за ним пришлось бы ходить отдельным обходом на каждое опознание окна.
    # Имя формы приходит тем же чтением, поэтому достаётся даром — но только в этой ветке
    if not w.get('title'):
        w['title'], fname = _form_title(c, w.get('key'))
        if fname is not None:
            w['form_name'] = fname
    w['platform_version'] = _conn_ver(c)
    return w

@_action('tc_window')
def tc_activate_window() -> dict:
    """Activate the current active window. To switch to another managed form,
    use activate with that form's address."""
    c = _need()
    w = _window(c)
    if not w['key']:
        return {'ok': False, 'error': 'no active window'}
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.ACTIVATE, w['key'], kind=kind, middle=b'')['ok'] and ok
    return {'ok': ok, 'window': w['key']}

@_action('tc_app')
def tc_get_child_objects(key: str = None, scope: typing.Literal['window', 'application'] = 'window') -> dict:
    """Read one level: parent and children: [...], with class/title and optional name/type/form_name. type is
    the platform element kind (null if unknown); ManagedForm.form_name is its metadata name. Omitted parent
    uses the last observed active window, querying it if none was observed. scope=application without a
    parent lists application windows.

    Details:
    Windows/command buttons may include url; windows may include home_page/is_main."""
    c = _need()
    if scope not in ('window', 'application') or (scope == 'application' and key):
        return {'ok': False, 'code': 'invalid_argument',
                'error': 'Use scope=application without an element address, or scope=window with an optional parent.'}
    if scope == 'application':
        r = c.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=CHILD_MIDDLE)
        return {'ok': r['ok'], 'parent': None, 'children': _coll(r)}
    target = key or _state.get('window_key')
    if not target:
        target = _window(c)['key']
    if not target:
        return {'ok': False, 'error': 'no object key'}
    r = _read_children(c, target)
    return {'ok': r['ok'], 'parent': target, 'children': _coll(r, target)}

# ============================== ввод / клик ==================================
def _input_text_command(text, c=None, key=None):
    # Обычные поля очищаются Clear, текстовый документ — пустым InputText.
    # Выбор команды общий для инструментов и воспроизведения uilog.
    if text == '' and not (c is not None and _kind_of(c, key) == 'TextDocumentField'):
        return G.CLEAR, b''
    return G.INPUT_TEXT, tc1c.mk_input_text(text)


def _input_current(c, form, *, capture=None):
    r = c.send_cmd(G.FORM_GET_CURRENT_ITEM, form['key'], kind='read', middle=RC,
                   handle=form['handle'])
    items = _coll(r, form['key']) if r.get('ok') else []
    if len(items) == 1:
        if capture is not None:
            capture.update(items[0])
        return items[0].get('key')
    # Empty address means explicitly no current item; None means unknown.
    return '' if r.get('ok') and tc1c.empty_current_form_item(r['raw']) else None


def _finish_input_text(c, key, text, handle):
    """Finish only the addressed field; diagnostic reads are not recorded as actions."""
    result = {'committed': None, 'input_status': 'unverified', 'edit_finished': None}
    track = getattr(c, '_track', None)
    try:
        c._track = None
        required = (G.FORM_GOTO_NEXT_ITEM, G.FORM_GET_CURRENT_ITEM, G.GET_PROPERTY,
                    G.CURRENT_VISIBLE, G.CURRENT_ENABLE, G.CURRENT_READONLY)
        if not all(_guid_available(c, g) for g in required):
            result['message'] = 'This platform cannot verify automatic input completion.'
            return result
        _cell_ready(c, key, handle)
        parent = _collection_parent(key)
        while parent and _key_class(parent) != 'ManagedForm':
            parent = _collection_parent(parent)
        form = _ref_live_object(c, parent) if parent else None
        window = _collection_parent(parent) if parent else None
        if not form or not form.get('handle') or not window or _window(c).get('key') != window:
            result['message'] = 'The owning form is not active or is unavailable. Inspect the active window.'
            return result
        if _input_current(c, form) != key:
            result['message'] = 'The input field did not remain current. Inspect the form before continuing.'
            return result
        error = _check_pending_text_input(c, current=key, form=form)
        if error:
            result.update(error)
            return result
        c._track = track
        ok = True
        for kind in ('action', 'commit'):
            ok = c.send_cmd(G.FORM_GOTO_NEXT_ITEM, form['key'], kind=kind,
                            middle=b'', handle=form['handle'])['ok'] and ok
        c._track = None
        if not ok:
            result.update(ok=False, error='The form could not finish input.')
            return result
        focus = _selection_proof.input_focus_capture(c, form, key, handle)
        destination = {} if focus is not None else None
        if focus is not None:
            focus.destination = destination
        if _window(c).get('key') != window:
            result['message'] = 'The active window changed while finishing input. Inspect it before continuing.'
            return result
        current = _input_current(c, form, capture=destination) if focus is not None else _input_current(c, form)
        result['edit_finished'] = current != key if current is not None else None
        r = c.send_cmd(G.GET_PROPERTY, key, kind='read', middle=RC, handle=handle)
        actual = _field_scalar_text(c, key, r, G.GET_PROPERTY, handle=handle) if r.get('ok') else None
        result['data_presentation'] = actual
        if result['edit_finished'] is True and actual == text:
            result.update(committed=True, input_status='accepted')
        elif result['edit_finished'] is True and _numeric_equivalent(text, actual):
            result.update(verification='numeric_equivalent', message=
                          'Editing finished with an equivalent numeric representation; exact text is not verified.')
        elif result['edit_finished'] is False:
            result.update(committed=False, input_status='pending', message=
                          'Input remains active after form navigation. Inspect validation messages or choose a matching reference value.')
        else:
            result['message'] = 'Input completion or the accepted value could not be verified. Inspect the field and any validation messages.'
        return result
    except _CellEditFailure as exc:
        result.update(ok=False, error=str(exc))
        return result
    finally:
        c._track = track


@_action('tc_field')
def tc_input_text(key: str, text: str, handle: str, finish: bool = True,
                  observe_changes: _action_observation.ObserveChanges | None = None,
                  diagnostics_wait: float | None = None) -> dict:
    """Enter text; text="" clears. finish=true tries to finish ordinary input by moving focus; finish=false keeps it
    pending. committed=true/false/null means accepted/pending/unverified. Choose references when needed. Use set_cell_text for table cells.

    Details:
    A changed pending buffer returns pending_input_changed; re-enter or cancel. edit_finished reports focus
    departure, and changed compares displayed text. Numeric formatting can yield
    verification=numeric_equivalent and committed=null. Save the form separately. Finish a text document with
    activate on a different element, a spreadsheet cell with end_edit_current_area."""
    c = _need()
    guid, middle = _input_text_command(text, c, key)
    ok = True
    try:
        for kind in ('action', 'commit'):
            r = c.send_cmd(guid, key, kind=kind, middle=middle, handle=handle)
            ok = ok and r['ok']
            if tc1c.STRICT_COMPOSITION.get() and not ok:
                break
    except tc1c.OperationError as exc:
        if exc.status != 10 or _kind_of(c, key) != 'InputField':
            raise
        track = getattr(c, '_track', None)
        try:
            c._track = None
            readonly = (_cell_flag(c, G.CURRENT_READONLY, key, handle)
                        if _guid_available(c, G.CURRENT_READONLY) else None)
        except tc1c.OperationError:
            readonly = None
        finally:
            c._track = track
        if readonly is True:
            return dict(exc.result(), code='readonly', input_status='rejected',
                        committed=None, readonly=True,
                        error='The field is read-only.',
                        message='The field is read-only; text input is unavailable.')
        if _table_owner(key):
            return dict(exc.result(), input_status='rejected', committed=None,
                        suggested_action='set_cell_text',
                        message='This is a table column. Use tc_table(action="set_cell_text") '
                                'on its table with the column element name and the requested text.')
        return dict(exc.result(), input_status='rejected', committed=None,
                    suggested_action='start_choosing',
                    message='Text input was refused. If this field selects an object, use start_choosing to select a value.')
    result = {'ok': ok, 'target': key, 'text': text}
    # Input has already succeeded; completion and its diagnostic reads may raise.
    _remember_text_input(c, key, text, ok, handle=handle)
    if ok and finish and text and _key_class(key) == 'EditField' and '.Table[' not in key:
        if _kind_of(c, key) == 'InputField':
            result.update(_finish_input_text(c, key, text, handle))
    _remember_text_input(c, key, text, ok, result)
    return result


def _remember_text_input(c, key, text, input_ok, result=None, handle=None):
    """Share pending-input bookkeeping between direct input and scenario replay."""
    # A failed completion does not undo the preceding successful text input.
    result = result or {}
    if input_ok and _key_class(key) == 'EditField' and '.Table[' not in key:
        # Only one field can own the input focus; keep this per connection, bounded.
        c._pending_text_choice = None
        c._pending_text_input = (key if text and result.get('edit_finished') is not True
                                and result.get('committed') is not True else None)
        if c._pending_text_input is None:
            _batches.clear_pending(c)
        elif handle is not None:
            c._pending_text_value = None
            _batches.remember_native_owner(sys.modules[__name__], c, key, handle)
            if _kind_of(c, key) != 'InputField' or not _guid_available(c, G.GET_EDIT_TEXT):
                return
            track = getattr(c, '_track', None)
            try:
                c._track = None
                actual = _pending_input_value(c, key, handle, G.GET_EDIT_TEXT)
                if actual is not None:
                    c._pending_text_value = dict(key=key, handle=handle, text=actual)
            finally:
                c._track = track


def _pending_input_value(c, key, handle, guid):
    try:
        r = c.send_cmd(guid, key, kind='read', middle=RS if guid == G.GET_EDIT_TEXT else RC,
                       handle=handle)
        return _field_scalar_text(c, key, r, guid) if r.get('ok') else None
    except tc1c.OperationError as exc:
        if exc.status not in (10, 11, 17):
            raise
        return None


def _check_pending_text_input(c, current=None, form=None):
    """Check an observed editing buffer before an action can accept it."""
    pending = getattr(c, '_pending_text_input', None)
    saved = getattr(c, '_pending_text_value', None)
    if pending and getattr(c, '_pending_text_owner', None):
        if getattr(c, '_pending', 0):
            return dict(ok=False, code='input_state_unavailable', target=pending,
                        error='The native input owner could not be checked while a reply is pending.')
        if _batches.native_pending_closed(sys.modules[__name__], c):
            _batches.clear_pending(c)
        return None
    if not pending or not saved or saved['key'] != pending:
        return None
    track = getattr(c, '_track', None)
    try:
        c._track = None
        owner = _batches.owner(sys.modules[__name__], pending)
        if not owner or (form is None and _window(c).get('key') != _collection_parent(owner)):
            return None  # A validation/choice dialog must remain operable.
        if _complete_pending_choice(c):
            return None
        if getattr(c, '_pending', 0):
            return {'ok': False, 'code': 'input_state_unavailable', 'target': pending,
                    'error': 'The choice result could not be checked while a client reply is pending.'}
        form = form or _ref_live_object(c, owner)
        if not form:
            return None
        current = _input_current(c, form) if current is None else current
        if current != pending:
            if current is not None:
                _batches.clear_pending(c)
            return None
        obj = _ref_live_object(c, pending)
        if not obj or obj.get('handle') != saved['handle']:
            _batches.clear_pending(c)
            return None
        text = _pending_input_value(c, pending, saved['handle'], G.GET_EDIT_TEXT)
        accepted = _pending_input_value(c, pending, saved['handle'], G.GET_PROPERTY)
        expected = saved['text']
        if any(value is not None and (value == expected or _numeric_equivalent(expected, value))
               for value in (text, accepted)):
            return None
        if text is None or accepted is None:
            return {'ok': False, 'code': 'input_state_unavailable', 'target': pending,
                    'error': 'Pending text could not be verified. Inspect the field, retry or cancel input.'}
        return {'ok': False, 'code': 'pending_input_changed', 'target': pending,
                'expected_text': expected, 'edit_text': text, 'data_presentation': accepted,
                'error': 'The entered text changed before input was completed. Enter it again or cancel input.'}
    finally:
        c._track = track


def _retire_accepted_table_input(c, window):
    """Keep the former table-activation allowance for already accepted text."""
    pending=vars(c).get('_pending_text_input')
    saved=vars(c).get('_pending_text_value')
    if (not pending or not saved or saved.get('key')!=pending or not saved.get('handle')
            or vars(c).get('_pending_text_owner') or vars(c).get('_pending_text_choice')):
        return
    owner=_batches.owner(sys.modules[__name__],pending)
    if not owner or _collection_parent(owner)!=window:
        return
    form=_form_object(c)
    if not form or form.get('key')!=owner or _input_current(c,form)!=pending:
        return
    obj=_ref_live_object(c,pending)
    if not obj or obj.get('key')!=pending or obj.get('handle')!=saved['handle']:
        return
    text=_pending_input_value(c,pending,saved['handle'],G.GET_EDIT_TEXT)
    accepted=_pending_input_value(c,pending,saved['handle'],G.GET_PROPERTY)
    expected=saved.get('text')
    if (isinstance(text,str) and text==accepted and isinstance(expected,str)
            and (text==expected or _numeric_equivalent(expected,text))):
        _batches.clear_pending(c)


@_action('tc_doc')
def tc_input_html(key: str, html: str, handle: str, attachments: dict = None) -> dict:
    """Replace displayed HTML. HTML-document fields need 1C 8.3.25+ and TC1C_CODE_EXECUTION in MCP.

    Details:
    Use data: URLs for their images. For formatted documents, attachments maps image names (e.g. p1 in <img
    src="p1">) to base64 strings. Names must be identifiers."""
    c = _need()
    return _input_html(c, key, handle, html, attachments)


def _input_html_target(c, key, handle):
    _code_execution.guard(c, G.INPUT_HTML, key)
    target = _ref_live_object(c, key)
    live_handle = target and target.get('handle')
    if not live_handle or not handle or live_handle.casefold() != handle.casefold():
        return None, dict(ok=False, target=key, code='target_unavailable',
                          error='Find the HTML field again and use its current reference.')
    return target.get('type'), None


def _input_html(c, key, handle, html, attachments):
    # Internal requests use only the formatted receiver verified during helper discovery.
    if _code_execution.internal_access(c) and _code_execution.protected(c, key):
        receiver = 'FormattedDocumentField'
    else:
        # Native HTML inspection and replacement share one operation budget,
        # including when the client has disabled individual command timeouts.
        with _html_dom.operation_budget(c, time.monotonic() + 30.):
            receiver, error = _input_html_target(c, key, handle)
            if error:
                return error
            if receiver == 'HTMLDocumentField':
                return _replace_html(c, key, handle, html, attachments)
    if receiver != 'FormattedDocumentField':
        return dict(ok=False, target=key, code='unsupported_element_type', kind=receiver,
                    error='HTML input requires a formatted-document or HTML-document field.')
    att = {k: base64.b64decode(v) for k, v in (attachments or {}).items()}
    mid = tc1c.mk_html(html, att or None)
    pad = tc1c.HTML_ATT_PAD if att else None
    ok = True
    for kind in ('action', 'commit'):
        r = c.send_cmd(G.INPUT_HTML, key, kind=kind, middle=mid, handle=handle, pad=pad)
        ok = ok and r['ok']
    return {'ok': ok, 'target': key, 'len': len(html), 'attachments': sorted(att)}


def _html_input_ready(c, key, handle):
    runtime = sys.modules[__name__]
    owner = _batches.owner(runtime, key)
    if not owner:
        return _html_dom.fail('html_field_unavailable', 'Use an HTML field on a managed form.')
    error = _check_pending_text_input(c)
    if error is not None:
        return error
    if vars(c).get('_pending_text_input') or vars(c).get('_pending_text_value'):
        return _html_dom.fail('pending_input', 'Finish or cancel the pending input before replacing HTML.')
    error = _html_dom.accessible(runtime, c, owner, key, handle, True, strict_pages=True)
    if error is not None:
        return error
    if _cell_flag(c, G.CURRENT_READONLY, key, handle) is not False:
        return _html_dom.fail('readonly', 'The HTML field is read-only or its editability could not be checked.')


def _html_digest(html):
    return hashlib.sha256(html.encode('utf-8', errors='surrogatepass')).digest()


def _html_read_digest(c, key, handle):
    _code_execution.guard(c, G.GET_HTML, key)
    reply = c.send_cmd(G.GET_HTML, key, kind='read', middle=HTML_READ, handle=handle, decode_values=False)
    if not reply['ok']:
        return None, 'rejected'
    # The transport receives the whole frame. Bound markup decoding and hashing here.
    if len(reply['raw']) > _html_documents.PAGE_BYTES:
        return None, 'too_large'
    html = tc1c.decode_html(reply['raw'])
    return (_html_digest(html), 'read') if html is not None else (None, 'unavailable')


def _replace_html(c, key, handle, html, attachments):
    if _vt(_conn_ver(c)) < _vt('8.3.25'):
        return _version_refusal('tc_input_html', '8.3.25', _conn_ver(c))
    if _execution.get() is None and not _code_execution.SETTINGS.code:
        return _html_dom.fail('execution_disabled', 'Replacing an HTML-document field requires TC1C_CODE_EXECUTION in MCP.')
    if attachments:
        return _html_dom.fail('html_attachments_unsupported', 'Embed images in the HTML with data: URLs.')
    error = _html_input_ready(c, key, handle)
    if error is not None:
        return error
    before = None
    track = c._track
    accepted_track = None if track is None else []
    c._track = None
    try:
        reason = 'off'
        if READBACK:
            try:
                before, reason = _html_read_digest(c, key, handle)
            except tc1c.OperationError as exc:
                return dict(exc.result(), stage='read_before', input_attempted=False)
            except (OSError, RuntimeError) as exc:
                return _html_dom.fail('html_read_failed', str(exc), stage='read_before', input_attempted=False)
            if reason == 'rejected':
                return _html_dom.fail('html_read_failed', 'The client refused to read the HTML field before replacement.',
                                      stage='read_before', input_attempted=False)
            receiver, error = _input_html_target(c, key, handle)
            if error or receiver != 'HTMLDocumentField':
                return error or _html_dom.fail('target_unavailable', 'The HTML field changed before replacement.')
            error = _html_input_ready(c, key, handle)
            if error is not None:
                return error
        middle = tc1c.mk_html(html)
        c._track = accepted_track
        for stage in ('action', 'commit'):
            try:
                reply = c.send_cmd(G.INPUT_HTML, key, kind=stage, middle=middle, handle=handle)
                if not reply['ok']:
                    error = _html_dom.fail('html_input_rejected', 'The client refused HTML replacement.')
                    break
            except tc1c.OperationError as exc:
                error = exc.result()
                break
            except (OSError, RuntimeError) as exc:
                error = _html_dom.fail('html_input_unconfirmed', str(exc))
                if stage == 'action' and not isinstance(exc, tc1c.CommandNotSentTimeout):
                    error['result_uncertain'] = True
                break
        else:
            if track is not None:
                track.extend(accepted_track)
            _state['window_key'] = None
            c._track = None
            after = None
            if READBACK:
                try:
                    after, reason = _html_read_digest(c, key, handle)
                except (OSError, RuntimeError):
                    reason = 'unavailable'
            verified = after is not None and after == _html_digest(html)
            return dict(ok=True, target=key, len=len(html), attachments=[], scope='displayed_html',
                        changed=before != after if before is not None and after is not None else None,
                        verified=True if verified else None, readback=reason if not after or verified else 'reserialized_or_changed')
        if stage == 'commit' or error.get('result_uncertain'):
            error['result_uncertain'] = True
            _state['window_key'] = None
            if _state.get('rec_active') and track is not None:
                _state.setdefault('rec_native_errors', []).append('input_html')
        return dict(error, stage=stage, target=key)
    finally:
        c._track = track

def _page_activation_result(c, key, handle):
    """An inactive page may become visible; judge its state only after activation."""
    if (not VERIFY_TARGET or _key_class(key) != 'Group'
            or not _guid_available(c, G.GET_CHILD_OBJECTS) or not _guid_available(c, G.CURRENT_VISIBLE)):
        return {}
    track = getattr(c, '_track', None)
    try:
        c._track = None
        if _kind_of(c, key) != 'Page':
            return {}
        state, visible = _verify_target(c, key, handle)
    finally:
        c._track = track
    result = {'target_check': state, 'visible': visible}
    if state == 'present' and visible is False:
        result.update(ok=False, code='target_hidden', command_accepted=True,
                      error='The page remains hidden after activation.',
                      message='Change the form state to make this page available, or choose another visible page.')
    elif state == 'absent':
        result.update(_absent_error(key))
    return result


@_action('tc_field')
def tc_activate(key: str, handle: str) -> dict:
    """Focus an element, switch a page or make a table column current. Moving to a different focusable element
    can commit pending input.

    Details:
    goto_next_element lets the form choose focus. Reports page visibility; target_hidden means still hidden.
    Verify the displayed text, active page or focused form/table item."""
    c = _need()
    if _key_class(key) == 'ManagedForm':
        # Activating a work form remains possible if the user selected the service tab.
        with _code_execution.internal(c):
            active = _window(c)
        if active.get('native'):
            return {'ok': False, 'target': key, 'error': 'close the active preview with close_window before activating a form'}
        if not active.get('key'):
            info = _unavailable_window()
            return {'ok': False, 'target': key, 'error': info.pop('message'), **info}
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.ACTIVATE, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key, 'action': 'activate'}

def _click_guid(key):
    return {'Button': G.CLICK, 'EditField': G.CLICK_FIELD,
            'Group': G.CLICK_FIELD,
            'Decoration': G.CLICK_DECORATION, 'CIButton': G.CLICK_CI}.get(_key_class(key))


@_action('tc_field')
def tc_click(key: str, handle: str, diagnostics: bool = False, diagnostics_wait: float | None = 2.0,
             diagnostics_stop_on_unmodified: StrictBool = False,
             observe_changes: _action_observation.ObserveChanges | None = None) -> dict:
    """Click a button, group, decoration, field or command. Click a submenu’s descendant button directly. Use
    activate for focus. diagnostics=true reads messages, possibly from earlier actions. diagnostics_wait=0 reads once.

    Details:
    Descendant buttons also work through nested submenus. window is active afterwards; window_changed=false
    preserves the previous description. diagnostics can include old messages. diagnostics_wait=0..60 seconds;
    0 reads once. diagnostics_stop_on_unmodified stops after a final read when the clicked form becomes
    unmodified. Individual reads use set_max_action_time. diagnostics.status is read/unavailable/failed; null
    messages are unknown. Check the outcome in application state as well."""
    error = _action_diagnostics.validate(diagnostics, diagnostics_wait, diagnostics_stop_on_unmodified)
    if error:
        return dict(ok=False, code='invalid_argument', error=error)
    c = _need()
    guid = _click_guid(key)
    if guid is None:
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'Click requires a button, field, form group, decoration or command-interface button.',
                'suggested_action': 'activate'}
    runtime = sys.modules[__name__]
    observation = _action_observation.current(c, 'click', key)
    compare = observation if observation is not None and 'messages' in observation.modes else None
    diagnostic_options = {'comparison': compare} if compare is not None else {}
    form = (_action_diagnostics.modified_form(runtime, c, key, **diagnostic_options)
            if (diagnostics or compare) and diagnostics_wait and diagnostics_stop_on_unmodified else None)
    if observation is not None and observation.transport_unresolved():
        return observation.before_failed(_action_observation.Unavailable(
            'connection_reply_pending', 'A preliminary diagnostics response is unresolved. The click was not sent.'))
    mark = _native_composite_begin(c, 'click') if _key_class(key) == 'Group' else None
    ok = True
    try:
        for kind in ('action', 'commit'):
            r = c.send_cmd(guid, key, kind=kind, middle=b'', handle=handle)
            ok = ok and r['ok']
            if tc1c.STRICT_COMPOSITION.get() and not ok:
                break
    except tc1c.OperationError as exc:
        if exc.status == 8 and _key_class(key) == 'Group' and _kind_of(c, key) == 'Popup':
            return dict(exc.result(), code='submenu_click_unsupported',
                        error='Click cannot open this submenu. Use find_objects with this submenu '
                              'as root_ref and cls="Button", then click the desired button directly. '
                              'This includes nested submenus; opening the menus first is unnecessary.',
                        suggested_action='find_objects')
        raise
    finally:
        if mark is not None:
            _native_composite_end(c, mark, 'click')
    _state['window_key'] = None          # клик мог открыть новое окно — кэш недействителен
    result = {'ok': ok, 'target': key}
    if ok and (READBACK or diagnostics or compare is not None):
        collected = _action_diagnostics.collect(runtime, c, diagnostics or compare is not None,
                                                diagnostics_wait, form, **diagnostic_options)
        if READBACK or diagnostics:
            result.update(collected)
        else:
            result['diagnostics'] = collected['diagnostics']
    return result

@_action('tc_field')
def tc_set_check(key: str, handle: str, checked: StrictBool | None = None,
                 observe_changes: _action_observation.ObserveChanges | None = None,
                 diagnostics_wait: float | None = None) -> dict:
    """Set checked=true/false to a desired state; omit to toggle. On tables activate the checkbox column first.
    Exact mode verifies the value and leaves row editing as it was.

    Details:
    checked=null is also the native toggle. Exact mode requires 8.3.12+ on fields and 8.3.6+ in tables and
    reads back even if general readback is disabled. Returns checked, changed and verified."""
    c = _need()
    if checked is not None:
        return _minor_ui.set_check(sys.modules[__name__], c, key, handle, checked)
    ok = True
    for kind in ('action', 'commit'):
        r = c.send_cmd(G.SET_CHECK, key, kind=kind, middle=b'', handle=handle)
        ok = ok and r['ok']
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key}

# ============================== чтения ======================================
@_action('tc_field')
def tc_get_text(key: str, handle: str) -> dict:
    """Read displayed text (checkbox text follows the client language). An empty input or label field returns
    "". For an edit buffer use get_edit_text.

    Details:
    If text is unavailable, the answer explains the limitation and suggests another reading action where
    applicable. null does not confirm an empty field."""
    c = _need()
    try:
        r = c.send_cmd(G.GET_DISPLAYED_TEXT, key, kind='read', middle=RS, handle=handle)
    except tc1c.OperationError as exc:
        if exc.status not in (10, 17) and not (
                exc.status == 11 and '.Table[' in key and _key_class(key) == 'EditField'):
            raise
        return _display_text_alternative(c, key, dict(exc.result(), text=None))
    result = {'ok': r['ok'], 'text': _field_scalar_text(c, key, r, G.GET_DISPLAYED_TEXT, handle=handle)}
    if result['text'] is not None or not r['ok']:
        return _unavailable_read(result, 'text')
    return _display_text_alternative(c, key, result)


def _display_text_alternative(c, key, result):
    if '.Table[' in key and _key_class(key) == 'EditField':
        return _unavailable_read(result, 'text', suggested_action='get_cell_text',
                                 message='Read this column through its table, using the column element name.')
    kind = _kind_of(c, key)
    if kind == 'SpreadsheetDocumentField':
        return _unavailable_read(result, 'text', suggested_action='read_document',
                                 message='Read spreadsheet cells with read_document.')
    if kind in ('FormattedDocumentField', 'HTMLDocumentField'):
        return _unavailable_read(result, 'text', suggested_action='get_html',
                                 message='Read document content with get_html.')
    if kind in ('CalendarField', 'TrackBarField', 'ProgressBarField', 'InputField'):
        return _unavailable_read(result, 'text', suggested_action='get_data_presentation')
    return _unavailable_read(result, 'text')

@_action('tc_field')
def tc_get_tooltip(key: str, handle: str) -> dict:
    """Read an element's tooltip text (empty → None)."""
    c = _need()
    r = c.send_cmd(G.GET_TOOLTIP, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'target': key, 'tooltip': _scalar_text(r, G.GET_TOOLTIP) or None}

@_action('tc_doc')
def tc_get_html_screenshot(key: str, handle: str, selector: str = None, item_ref: str = None,
                           scale: StrictInt = 100, activate: StrictBool = False, timeout: float = 30,
                           filename: str = None, return_image: StrictBool = True):
    """Capture the visible HTML field or an element by item_ref. Local Windows or Linux/X11. filename
    saves the PNG; return_image=false requires filename.

    Details:
    Uses the current form; activate=true can focus the field. The verification border is cropped.
    Metadata includes screenshot_id when point clicks are available."""
    try:
        target=_artifacts.destination(sys.modules[__name__],filename,return_image)
    except _artifacts.ArtifactError as exc:return exc.result()
    client=_need()
    socket=vars(client).get('s')
    shot=_html_capture.capture(sys.modules[__name__], client, key, handle, item_ref=item_ref,
                                selector=selector, scale=scale, activate=activate, timeout=timeout)
    return _save_screenshot(shot,target,return_image,client=client,socket=socket)


@_action('tc_doc')
def tc_click_html_point(key: str = None, handle: str = None, screenshot_id: str = None,
                        x: StrictInt = None, y: StrictInt = None, timeout: float = 30,
                        request_id: str = None) -> dict:
    """Click a point on a verified get_html_screenshot PNG. Use its screenshot_id and the same field. x and y
    are zero-based pixels of the returned image.

    Details:
    If the area changed, take a fresh screenshot. Pass request_id alone to read an earlier result."""
    result = _html_point.click(sys.modules[__name__], _state.get('client'), key, handle,
                               screenshot_id=screenshot_id, x=x, y=y, timeout=timeout, request_id=request_id)
    if request_id is None and 'input_sent' in result and result['input_sent'] is not False:
        _state['window_key'] = None
    return result


@_action('tc_doc')
def tc_select_html_file(key: str = None, handle: str = None, filename: str = None, item_ref: str = None,
                        selector: str = None, timeout: float = 30, request_id: str = None) -> dict:
    """Pass the HTML field address, the file input's item_ref and an absolute local filename. Replaces the
    selection and dispatches input and change events. Requires local Windows or Linux/X11.

    Details:
    Pass request_id alone to check the outcome of an earlier request."""
    c = _state.get('client')
    if request_id is not None and c is None:
        return _html_dom.fail('request_unavailable', 'The file selection request is unavailable on this connection.')
    return _html_file_picker.select(sys.modules[__name__], c if request_id is not None else _need(), key, handle,
                                    item_ref=item_ref, selector=selector, filename=filename, timeout=timeout,
                                    request_id=request_id)


@_action('tc_doc')
def tc_get_html_context(key: str, handle: str, text: str = None, role: str = None,
                        limit: int = None, cursor: str = None, selector: str = None,
                        exact: bool = None, attrs: bool = None, options_for: str = None,
                        presentation: typing.Literal[('text', 'page', 'file_selection') + _html_dom.PROJECTIONS] = None,
                        all_matches: bool = None, include_hidden: bool = None,
                        within: _html_dom.Scope = None, item_ref: str = None,
                        columns: list[_html_dom.Column] = None, areas: list[_html_dom.Area] = None,
                        selected_only: bool = None, save_as_snapshot: bool = None, snapshot_id: str = None,
                        header: typing.Literal['auto', 'first_row'] = None,
                        result_mode: typing.Literal['full', 'changes'] = None, timeout: float = None) -> dict:
    """Read visible HTML items. Filter by role/text or CSS selector. exact matches the whole name/text.
    attrs includes HTML attributes; item_ref with attrs=true reads only that item.
    options_for lists a select's options by item_ref. Page with cursor and optional timeout.
    timeout bounds reading (default 30 seconds; positive, up to 3600).
    In TOON flat lists retain their order; empty cells mean empty or not applicable."""
    c = _need()
    options = {k:v for k,v in locals().items() if k not in ('key','handle','c') and v is not None}
    invalid = _html_context_snapshots.argument_error(options)
    if invalid:
        return invalid
    read_budget = {'read_timeout': timeout} if timeout is not None else {}
    if _html_context_snapshots.requested(options):
        legacy = (result_mode is None and not _html_context_snapshots.new_cursor(cursor) and
                  (snapshot_id is not None and snapshot_id in vars(c).get('_html_snapshots', {}) or
                   snapshot_id is None and presentation == 'table' and save_as_snapshot is True))
        with _html_context_snapshots.bound_transport(c):
            # Preserve old table snapshots, but recheck the actual helper before
            # using any new capability or saving a new snapshot.
            capable = _html_context_snapshots.available(sys.modules[__name__], c, refresh=True)
            if capable and (not legacy or snapshot_id is None):
                return _html_context_snapshots.run(sys.modules[__name__], c, key, handle, options)
        if not legacy:
            if snapshot_id is not None and not _html_context_snapshots.binding(c,key,handle):
                return _html_dom.fail('html_snapshot_unavailable', 'Create a snapshot of this HTML field again.')
            return _html_dom.fail('helper_version_mismatch', 'Update Testpilot.epf to use HTML context snapshots.')
    if snapshot_id is not None:
        if not re.fullmatch(r'[0-9a-f]{32}', snapshot_id) or any(v is not None for v in (
                text, role, limit, cursor, selector, exact, attrs, options_for, all_matches, include_hidden,
                within, item_ref, columns, areas, selected_only, presentation, save_as_snapshot, header)):
            return _html_dom.fail('invalid_arguments', 'Use snapshot_id with its HTML field and optional timeout.')
        with _html_context_snapshots.bound_transport(c):
            return _html_documents.compare_projection(sys.modules[__name__], c, key, handle, snapshot_id, **read_budget)
    if save_as_snapshot is not None and presentation != 'table' and save_as_snapshot is not False:
        return _html_dom.fail('invalid_arguments', 'save_as_snapshot requires presentation=table.')
    if presentation == 'file_selection':
        invalid = _html_dom.validate('context', item_ref=item_ref, selector=selector, limit=limit, text=text,
            role=role, presentation=presentation, cursor=cursor, exact=exact, attrs=attrs, options_for=options_for,
            all_matches=all_matches, include_hidden=include_hidden, within=within, columns=columns, areas=areas,
            selected_only=selected_only, header=header)
        if invalid:
            return invalid
        return _html_dom.run(sys.modules[__name__], c, 'file_selection', key, handle,
                             item_ref=item_ref, selector=selector, limit=limit, **read_budget)
    if presentation == 'page':
        if any(v is not None for v in (text, role, limit, cursor, selector, exact, attrs, options_for, all_matches,
                                        include_hidden, within, item_ref, columns, areas, selected_only, header)):
            return _html_dom.fail('invalid_arguments', 'Use page presentation with the field reference and optional timeout only.')
        return _html_dom.run(sys.modules[__name__], c, 'page', key, handle, **read_budget)
    with _html_context_snapshots.bound_transport(c):
        result = _html_dom.run(sys.modules[__name__], c, 'context', key, handle,
                              text=text, role=role, limit=limit, cursor=cursor, selector=selector,
                              exact=exact, attrs=attrs, options_for=options_for, presentation=presentation,
                              all_matches=all_matches, include_hidden=include_hidden, within=within, item_ref=item_ref,
                              columns=columns, areas=areas, selected_only=selected_only, header=header,
                              **read_budget,
                              **({'page_coordinates': True} if _html_response.coordinates_requested(c) else {}))
        return (_html_documents.save_projection(c, key, handle, result, storage=_snapshot_storage(),
                                                columns=columns, header=header)
                if save_as_snapshot else result)


@_action('tc_doc')
def tc_click_html_element(key: str = None, handle: str = None, item_ref: str = None,
                          request_id: str = None, mode: typing.Literal['direct', 'mouse'] = None,
                          selector: str = None, allow_generic: bool = None, role: str = None, text: str = None,
                          exact: bool = None, within: _html_dom.Scope = None,
                          validate_form: bool = None, observe_external: bool = None,
                          expect: _html_dom.Expectation = None, timeout: float = None,
                          visible_only: StrictBool = None, ready_timeout: StrictFloat = None,
                          diagnostics: StrictBool = None, diagnostics_wait: StrictFloat = None,
                          diagnostics_stop_on_unmodified: StrictBool = None) -> dict:
    """Click a button or link by item_ref. mode=mouse sends down/up/click at its position.
    After an uncertain timeout use request_id alone to retrieve the outcome."""
    return _html_dom.run(sys.modules[__name__], _need(), 'click', key, handle,
                         item_ref=item_ref, request_id=request_id, mode=mode, selector=selector, allow_generic=allow_generic,
                         role=role, text=text, exact=exact, within=within, validate_form=validate_form,
                         observe_external=observe_external, expect=expect, action_timeout=timeout,
                         visible_only=visible_only, ready_timeout=ready_timeout, diagnostics=diagnostics,
                         diagnostics_wait=diagnostics_wait, diagnostics_stop_on_unmodified=diagnostics_stop_on_unmodified)


@_action('tc_doc')
def tc_set_html_value(key: str = None, handle: str = None, item_ref: str = None,
                      value: str = None, request_id: str = None, append: bool = None, focus: bool = None,
                      setter: typing.Literal['page', 'native'] = None,
                      match_by: typing.Literal['label', 'value'] = None,
                      after_input: typing.Literal['enter', 'submit'] = None, submitter_ref: str = None,
                      selector: str = None, checked: bool = None, role: str = None, text: str = None,
                      exact: bool = None, within: _html_dom.Scope = None,
                      old_text: str = None, values: list[str] = None,
                      expect: _html_dom.Expectation = None, timeout: float = None,
                      visible_only: StrictBool = None, ready_timeout: StrictFloat = None,
                      diagnostics: StrictBool = None, diagnostics_wait: StrictFloat = None,
                      diagnostics_stop_on_unmodified: StrictBool = None) -> dict:
    """Replace HTML editor text. append adds text, focus activates the editor, setter=native uses its native setter.
    Select an option by match_by=label/value. after_input sends Enter or submits a supported form.
    With several submit buttons supply submitter_ref. On timeout retrieve the outcome by request_id alone."""
    return _html_dom.run(sys.modules[__name__], _need(), 'set', key, handle,
                         item_ref=item_ref, value=value, request_id=request_id, append=append, focus=focus,
                         setter=setter, match_by=match_by, after_input=after_input, submitter_ref=submitter_ref,
                         selector=selector, checked=checked, role=role, text=text, exact=exact, within=within,
                         old_text=old_text, values=values, expect=expect, action_timeout=timeout,
                         visible_only=visible_only, ready_timeout=ready_timeout, diagnostics=diagnostics,
                         diagnostics_wait=diagnostics_wait, diagnostics_stop_on_unmodified=diagnostics_stop_on_unmodified)


@_action('tc_doc')
def tc_focus_html_element(key: str = None, handle: str = None, item_ref: str = None, selector: str = None,
                          text: str = None, role: str = None, exact: bool = None, within: _html_dom.Scope = None,
                          request_id: str = None, visible_only: StrictBool = None,
                          ready_timeout: StrictFloat = None, timeout: float = None) -> dict:
    """Focus and verify one HTML control. Pass the HTML field address and item_ref or supported criteria,
    or read an old result by request_id alone."""
    return _html_dom.run(sys.modules[__name__], _need(), 'focus', key, handle, item_ref=item_ref, selector=selector,
                         text=text, role=role, exact=exact, within=within, request_id=request_id,
                         visible_only=visible_only, ready_timeout=ready_timeout, action_timeout=timeout)


@_action('tc_doc')
def tc_send_html_keys(key: str, handle: str, item_ref: str, keys: list[str]) -> dict:
    """Send one shortcut to a local 1C HTML control by item_ref. Checks its field, window and DOM focus."""
    import _keyboard

    c = _need()
    runtime = sys.modules[__name__]
    focused = False
    focus_attempted = False
    try:
        chord = _keyboard.combination(keys)
        _keyboard._local_process(c)
        invalid = _html_dom.target_error(dict(item_ref=item_ref))
        if invalid is not None:
            return invalid
        if _state.get('rec_active'):
            return _html_dom.fail('execution_not_recordable', 'Finish recording before accessing an HTML field.')
        if vars(c).get('_service_pending'):
            return _html_dom.fail('execution_pending', 'Retrieve the previous helper request before sending keys.')
        helper = vars(c).get('_testpilot_service')
        if helper is None:
            helper, _ = _code_execution.discover(runtime, c)
        required = {'html_editor', 'html_conditions'}
        if not helper or not required.issubset(helper.get('capabilities', ())):
            return _html_dom.fail('helper_version_mismatch', 'The connected helper cannot verify HTML keyboard focus.')
        owner = _batches.owner(runtime, key)
        info = _batches.live(runtime, c, dict(key=key, handle=handle))
        if not owner or info.get('type') != 'HTMLDocumentField':
            return _html_dom.fail('unsupported_element_type', 'Use a managed form HTML-document field.')
        error = _check_pending_text_input(c)
        if error:
            return error
        ready = _html_dom.run(runtime, c, 'observe', key, handle,
                              condition=dict(item_ref=item_ref, state='visible'), verify_focus_target=True)
        if not ready.get('ok') or not ready.get('condition_met'):
            return ready if not ready.get('ok') else _html_dom.fail('target_hidden', 'The HTML control is hidden.')
        _keyboard.send_shortcut(runtime, c, _collection_parent(owner), chord, check_only=True)
        focus_attempted = True
        window = _keyboard.activate_target(runtime, c, key, handle)
        result = _html_dom.run(runtime, c, 'focus', key, handle, item_ref=item_ref,
                               expected_document=ready['document_id'])
        if not result.get('ok'):
            return dict(result, sent=False, focus_attempted=True)
        focused = True
        form = _ref_live_object(c, owner)
        if form is None or _input_current(c, form) != key:
            return _html_dom.fail('keyboard_focus_not_confirmed', 'The 1C HTML field lost focus.', sent=False, focus_attempted=True)
        check = _html_dom.run(runtime, c, 'observe', key, handle, expected_document=ready['document_id'],
                              condition=dict(item_ref=item_ref, state='focused'))
        if not check.get('ok') or not check.get('condition_met'):
            return _html_dom.fail('keyboard_focus_not_confirmed', 'The HTML control lost focus.', sent=False, focus_attempted=True)
        _keyboard.send_shortcut(runtime, c, window, chord)
        return dict(ok=True, sent=True, keys=list(chord))
    except _keyboard.KeyboardError as exc:
        uncertain = focused and exc.code in ('keyboard_timeout', 'keyboard_failed')
        return _html_dom.fail(exc.code, str(exc), sent=None if uncertain else False,
                              focus_attempted=focus_attempted, **exc.details)
    finally:
        _state['window_key'] = None


@_action('tc_doc')
def tc_wait_html_element(key: str, handle: str, text: str = None, role: str = None,
                         state: typing.Literal[_html_dom.STATES] = 'visible',
                         timeout: float = 5.0, selector: str = None, exact: bool = None,
                         page_title: str = None, page_url: str = None, previous_document: str = None,
                         within: _html_dom.Scope = None, item_ref: str = None,
                         expected_value: _html_dom.ObservedValue = None,
                         match_by: typing.Literal['label', 'value'] = None) -> dict:
    """Wait for visible HTML text/name, role or CSS selector. gone waits until all visible matches disappear.
    attached/detached check selector presence regardless of visibility. timeout=0 checks once."""
    if any(v is not None for v in (page_title, page_url, previous_document)):
        if any(v is not None for v in (text, role, selector, exact, within, item_ref, expected_value, match_by)) or state != 'visible' or not any((page_title, page_url, previous_document)):
            return _html_dom.fail('invalid_arguments', 'Wait for either a page or an element.')
        return _html_documents.wait_page(sys.modules[__name__], _need(), key, handle, page_title, page_url,
                                         previous_document, timeout)
    return _html_dom.run(sys.modules[__name__], _need(), 'probe', key, handle,
                         text=text, role=role, state=state, timeout=timeout, selector=selector, exact=exact,
                         within=within, item_ref=item_ref, expected_value=expected_value,
                         match_by=match_by)


@_action('tc_doc')
def tc_wait_html_page(page_title: str = None, page_url: str = None, root_key: str = None, timeout: float = 5.0,
                     element: _html_dom.Condition = None) -> dict:
    """Wait for one ready HTML field on the active form by title or URL substring. Returns its address. No field ref needed."""
    return _html_documents.wait_for_page(sys.modules[__name__], _need(), root_key, page_title, page_url, timeout, element)


@_action('tc_doc')
def tc_list_html_pages(root_key: str = None, limit: int = None, cursor: str = None,
                       page_title: str = None, page_url: str = None) -> dict:
    """List HTML fields on the current form with their live title, URL and document ID. Continue with cursor."""
    c = _need()
    if not hasattr(c, '_html_pages'):
        c._html_pages = _find_pages.Store()
    try:
        _find_pages.validate(limit, cursor, (root_key, page_title, page_url))
        if cursor is not None:
            found = c._html_pages.resume(cursor)
        else:
            fields = tc_find_objects(root_key=root_key, type='HTMLDocumentField')
            if not fields.get('ok'):
                return fields
            fields.update(page_title=page_title, page_url=page_url)
            found = c._html_pages.start(fields, limit or 20)
    except _find_pages.Failure as exc:
        return _html_dom.fail(exc.code, str(exc))
    pages = []
    unavailable = 0
    for field in found.get('objects', []):
        page = _html_dom.run(sys.modules[__name__], c, 'page', field['key'], field.get('handle'),
                             strict_pages=bool(found['page_title'] or found['page_url']))
        if found['page_title'] or found['page_url']:
            if not page.get('ok'):
                if page.get('code') not in ('html_field_unavailable','html_document_not_ready','inactive_page','page_state_unavailable'):
                    return page
                unavailable += not _html_documents.unreadable_page(page)
                continue
            if not _html_documents.matches_page(page, found['page_title'], found['page_url']):
                continue
        pages.append({**field, **{k: v for k, v in page.items() if k != 'ok'}, 'available': page.get('ok', False)})
    return dict(ok=True, pages=pages, total_fields=found['total'], has_more=found['has_more'],
                next_cursor=found['next_cursor'], **({'incomplete': True, 'unavailable_fields': unavailable} if unavailable else {}))


@_action('tc_doc')
def tc_get_html_diagnostics(key: str, handle: str, operation: typing.Literal['start','read','stop','history','scripts'] = 'read',
                            cursor: str = None, limit: int = 25, check_scripts: bool = False,
                            include_external: bool = None, timeout: float = None,
                            include_collapsed: _html_dom.StrictBool | None = None) -> dict:
    """Start error collection before the action, then read or stop. check_scripts parses inline classic scripts."""
    invalid = _html_dom.public_error('get_html_diagnostics', locals())
    if invalid is not None:
        return invalid
    if operation == 'scripts':
        if cursor is not None or check_scripts or limit != 25:
            return _html_dom.fail('invalid_arguments', 'scripts accepts include_external and timeout without a log cursor.')
        return _html_documents.inspect_scripts(sys.modules[__name__], _need(), key, handle, include_external, timeout)
    if include_external is not None or timeout is not None:
        return _html_dom.fail('invalid_arguments', 'include_external and timeout require operation=scripts.')
    if operation == 'history':
        if cursor is not None or check_scripts:
            return _html_dom.fail('invalid_arguments', 'History accepts a limit without a cursor or script checking.')
        return _html_history.history(sys.modules[__name__], _need(), key, handle, limit, include_collapsed)
    return _html_documents.diagnostics(sys.modules[__name__], _need(), key, handle, operation, cursor, limit, check_scripts)


@_action('tc_doc')
def tc_download_html_file(key: str = None, handle: str = None, item_ref: str = None, selector: str = None,
                          url: str = None, request_id: str = None, max_mb: int = 50, timeout: float = 60,
                          text: str = None, within: _html_dom.Scope = None, exact: bool = None) -> dict:
    """Save an HTTP(S) resource using the page's session. Pass the HTML field address and item_ref or URL.
    Continue with request_id and optional timeout. Returns path, type, size and SHA-256."""
    return _html_documents.download(sys.modules[__name__], _need(), key, handle, item_ref=item_ref,
                                    selector=selector, url=url, request_id=request_id, max_mb=max_mb, timeout=timeout,
                                    text=text, within=within, exact=exact)


@_action('tc_doc')
def tc_get_html(key: str = None, handle: str = None, presentation: typing.Literal['text','attachment_names','attachment'] = None,
                offset: int = None, limit: int = None, name: str = None, expected_sha256: str = None,
                cursor: str = None) -> dict:
    """Pass the field address to read HTML markup. Use presentation=text for static text, attachment_names to list embedded images,
    or presentation=attachment and name for one image. limit=1–50000 starts markup or text pagination. Pass next_cursor as cursor alone."""
    invalid = _html_documents.get_html_error(locals())
    if invalid is not None:
        return invalid
    if cursor is not None:
        return _html_documents.static_pages(_connection_pool()).resume(_need(), cursor)
    if presentation == 'attachment':
        return _get_html(key, handle, attachment=(name, expected_sha256))
    if presentation == 'attachment_names':
        start = 0 if offset is None else offset
        count = 50 if limit is None else limit
        return _get_html(key, handle, names_page=(start, count))
    if limit is None:
        result = _get_html(key, handle)
        return _html_documents.static_text(result) if presentation == 'text' else result
    c = _need()
    transport = getattr(c, 's', None)
    result = _get_html(key, handle, raw_only=True)
    if not result.get('ok') and 'html' not in result:
        return result
    if result.get('html') is None or result.get('value_status') == 'unavailable':
        return _html_dom.fail('state_unavailable', 'The platform could not read this HTML field.')
    field = presentation or 'html'
    try:
        if field == 'text':
            result = _html_documents.static_text(result, paged=True)
            if not result.get('ok'):
                return result
        return _html_documents.static_pages(_connection_pool()).start(c, transport, field, result[field], limit)
    except _find_pages.Failure as exc:
        return _html_dom.fail(exc.code, str(exc))


def _get_html(key, handle, *, attachments=False, names_page=None, attachment=None, raw_only=False):
    c, error = _need_ver(TOOL_MIN_VERSION['tc_get_html'])
    if error: return error
    _code_execution.guard(c, G.GET_HTML, key)
    error = _html_target(c, key)
    if error:
        return error
    r = c.send_cmd(G.GET_HTML, key, kind='read', middle=HTML_READ, handle=handle,
                   **({'decode_values': False} if raw_only else {}))
    if names_page is not None or attachment is not None:
        if not r.get('ok'):
            return _html_dom.fail('state_unavailable', 'The platform could not read this HTML field.')
        pictures = tc1c.decode_html_attachments(r['raw'])
        if pictures is None:
            return _html_dom.fail('state_unavailable', 'The complete HTML attachment map could not be read.')
        if attachment is not None:
            result=_html_documents.save_attachment(pictures, *attachment)
            if result.get('ok'):_artifacts.attach_file(result,_state.get('connection_id'))
            return result
        names = sorted(pictures)
        start, count = names_page
        return dict(ok=True, names=names[start:start+count], total=len(names), offset=start, has_more=start+count<len(names))
    html = tc1c.decode_html(r['raw']) if r.get('ok') else None
    result = _unavailable_read({'ok': r['ok'], 'html': html}, 'html')
    if attachments and result.get('ok'):
        pictures = tc1c.decode_html_attachments(r['raw'])
        if pictures is None:
            return dict(ok=False, code='state_unavailable', error='The complete HTML attachment map could not be read.')
        result['attachments'] = {name: base64.b64encode(data).decode('ascii') for name, data in pictures.items()}
    return result

@_action('tc_field')
def tc_get_context_menu(key: str, handle: str) -> dict:
    """Get a context-menu root and inspect children with get_child_objects."""
    c = _need()
    r = c.send_cmd(G.GET_CONTEXT_MENU, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'target': key, 'menu': _coll(r, key)}

def _own_handle(c, key):
    """Собственный handle объекта: берём из перечня детей его РОДИТЕЛЯ (один адресованный кадр).
    None, когда родителя в ключе нет или цели среди детей не оказалось."""
    parent = _collection_parent(key) if key else None
    if not parent:
        return None
    try:
        r = c.send_cmd(G.GET_CHILD_OBJECTS, parent, kind='read', middle=CHILD_MIDDLE)
    except Exception:
        return None
    for o in (_coll(r, parent) or []):
        if o.get('key') == key:
            return o.get('handle')
    return None

@_action('tc_app')
def tc_get_parent(key: str, handle: str) -> dict:
    """Get an element's parent in parent: [...]. The server resolves the parent's own address
    and returns it with the available object metadata."""
    c = _need()
    recv = _collection_parent(key) or key
    r = c.send_cmd(G.GET_PARENT, recv, kind='read', middle=tc1c.mk_area(key), handle=handle)
    parent = _coll(r, key, remember=False)
    for o in parent:
        # ответ повторяет handle ЗАПРОСА; подставляем собственный, иначе адресация родителя
        # выглядит как несуществующий объект
        if o.get('handle') == handle:
            o['handle'] = _own_handle(c, o.get('key'))
    return {'ok': r['ok'], 'target': key, 'parent': _remember_handles(parent)}

@_action('tc_table')
def tc_select_rows(key: str, handle: str, direction: typing.Literal['up','down'],
                   count: _row_navigation.Steps = None, include_current: StrictBool | None = False) -> dict:
    """Replace selection with adjacent rows above/below the current row. count is the TOTAL requested selection
    size (null goes to edge); include_current includes the initial row. Single selection limits to one row.
    Do not retry an incomplete selection from the changed cursor.

    Details:
    count bounds 1..10000; include_current=false or omitted excludes the initial row. Needs an active table
    with a finished editor and preserves duplicate rows. Read-only tables are allowed. Returns
    selected_count, complete and boundary_reached. It stops at a proven accessible edge without opening tree
    branches. Read selected values with get_selected_rows."""
    c = _need()
    return _row_selection.run(sys.modules[__name__], c, key, handle, direction, count, include_current)


@_action('tc_table')
def tc_get_selected_rows(key: str, handle: str, max_cell_chars: _row_search.MaxCellChars = 0) -> dict:
    """Read selected rows as displayed column-title maps. Platform chooses columns and order; missing columns
    are unread. Use read_rows for all selectable rows.

    Details:
    Empty text can also represent an omitted value. Values may contain search highlighting."""
    c = _need()
    r = c.send_cmd(G.GET_SELECTED_ROWS, key, kind='read', middle=RC, handle=handle)
    # ответ = массив Соответствий: маркер c04b начинает СТРОКУ, внутри пары <колонка> eb53 <значение>
    rows = _rows(r)
    result={'ok': r['ok'], 'target': key, 'rows': rows}
    if _snapshot_tables.STRICT_ROWS.get() and r.get('ok'):
        try:
            result['_strict_rows']=(tc1c.decode_complete_rows(r['raw'],expected_receiver=key)==rows)
        except (ValueError,KeyError):
            result['_strict_rows']=False
    return result

@_action('tc_field')
def tc_get_choice_list(key: str, handle: str) -> dict:
    """Read radio-button options, an input's open drop-down list or a form's open choice list. For an input,
    open its list immediately before reading: the answer describes whichever drop-down is currently open.

    Details:
    items contains {presentation, text}; presentations contains the displayed texts to select. A closed input
    list may return items=[] with status=unknown."""
    c = _need()
    r = c.send_cmd(G.GET_CHOICE_LIST, key, kind='read818', middle=CHOICE_READ, handle=handle)
    items, status = tc1c.decode_choice_items(r['raw'])
    return {'ok': r['ok'], 'target': key, 'items': items, 'status': status,
            'presentations': [i['text'] for i in items]}

@_action('tc_field')
def tc_is_visible(key: str, handle: str, effective: StrictBool = False) -> dict:
    """Read own visibility; effective=true includes active form, current pages and ancestors. Visibility alone
    does not establish clickability.

    Details:
    An absent object produces an error. Several pages can report visible=true. Effective results include
    own_visible and a reason/blocker or null if unknown. This is protocol visibility; a closed submenu can
    contain clickable commands."""
    if bad := _element_observation.public_error('is_visible', locals()):
        return bad
    c = _need()
    if effective:
        return _element_observation.read_state(sys.modules[__name__], c, key, handle, 'visible')
    r = c.send_cmd(G.CURRENT_VISIBLE, key, kind='read', middle=RS, handle=handle)
    tcheck = _read_target_check(G.CURRENT_VISIBLE, _body(r))
    if tcheck == 'absent':
        return _absent_error(key)
    return {'ok': r['ok'], 'visible': _scalar(r, _bool_from_resp), 'target_check': tcheck}


@_action('tc_field')
def tc_get_element_actions(key: str, handle: str = None) -> dict:
    """List applicable existing actions for an observed element class/type, client version and capabilities.
    actions groups names by MCP tool.

    Details:
    addressing describes exceptions to passing the same element address directly (root address, nested entry,
    special arguments); conditional explains additional requirements. These are compatible routes, NOT proof
    they can succeed now. Does not activate the element or try the listed actions."""
    from _element_actions import read_actions
    return read_actions(sys.modules[__name__], _need(), key, handle)

@_action('tc_field')
def tc_is_enabled(key: str, handle: str, effective: StrictBool = False) -> dict:
    """Read the element's own availability. A command can still refuse execution in the current form state.
    effective=true includes visibility, ancestor and form availability; returns own_enabled,
    reason/blocker or null if the result cannot be established."""
    if bad := _element_observation.public_error('is_enabled', locals()):
        return bad
    c = _need()
    if effective:
        return _element_observation.read_state(sys.modules[__name__], c, key, handle, 'enabled')
    r = c.send_cmd(G.CURRENT_ENABLE, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'enabled': _scalar(r, _bool_from_resp)}

@_action('tc_field')
def tc_is_readonly(key: str, handle: str, effective: StrictBool = False) -> dict:
    """Read the field’s read-only status; effective=true includes containing groups and tables. For whether the
    field is enabled use is_enabled.

    Details:
    readonly=null means the effect of a form restriction is unknown. own_readonly and reason/blocker explain
    constraints. Spreadsheet viewing mode can show cell details on begin_edit_current_area while these
    properties allow edits."""
    if bad := _element_observation.public_error('is_readonly', locals()):
        return bad
    c = _need()
    if effective:
        return _element_observation.read_state(sys.modules[__name__], c, key, handle, 'readonly')
    r = c.send_cmd(G.CURRENT_READONLY, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'readonly': _scalar(r, _bool_from_resp)}

def _bool_from_resp(raw):
    # state-геттеры кодируют булево маркером e2(Да)/e1(Нет) перед эпилогом; иначе строкой
    r = tc1c.decode_bool(raw)
    if r is not None: return r
    for v in tc1c.extract_strings(raw, 2):      # фолбэк: строка Да/Нет
        if v in ('Да', 'Нет'): return v == 'Да'
    return None

def _read_value(c, key, handle):
    """Наблюдаемое значение поля для read-back: (отображаемый текст, представление данных).
    Позволяет action-инструментам вернуть честный флаг changed вместо голого ok=True.
    Read-back НЕОБЯЗАТЕЛЕН: методы, которых нет в версии соединения, пропускаются — иначе
    старый клиент не ответит на неизвестный GUID и вызов провисит до таймаута."""
    txt = pres = None
    if _vt(_conn_ver(c)) >= (8, 3, 12):        # GetDisplayedText — с 8.3.12
        try:
            r = c.send_cmd(G.GET_DISPLAYED_TEXT, key, kind='read', middle=RS, handle=handle)
            txt = _scalar_text(r, G.GET_DISPLAYED_TEXT)   # тот же разбор, что у публичных чтений
            _remember_scalar(c, key, handle, r, G.GET_DISPLAYED_TEXT, txt if r.get('ok') else None)
        except Exception:
            pass
    try:
        r = c.send_cmd(G.GET_PROPERTY, key, kind='read', middle=RC, handle=handle)
        pres = _scalar_text(r, G.GET_PROPERTY)   # у полосы регулирования значение только здесь
        _remember_scalar(c, key, handle, r, G.GET_PROPERTY, pres if r.get('ok') else None)
    except Exception:
        pass
    return (txt, pres)

@_action('tc_app')
def tc_get_current_error() -> dict:
    """Get info about the session's last CLIENT error (none → null). error is the main description; details
    preserves additional text, including nested causes, module locations and stacks.

    Details:
    Application messages (e.g. unfilled fields or posting refusal) are read with tc_get_user_message_texts;
    they may include earlier actions."""
    c = _need()
    r = c.send_cmd(G.GET_CURRENT_ERROR, None, kind='read', middle=ERR_MIDDLE, pad=4)
    vals = _vals(r)
    return {'ok': r['ok'], 'error': vals[0] if vals else None,
            'details': list(dict.fromkeys(vals[1:]))}

@_action('tc_app')
def tc_get_performance(clear: bool = False) -> dict:
    """Get accumulated session performance counters (calls, duration, sent, received).
    Set clear to also reset them, so the next read measures only what happened after this call."""
    c = _need()
    r = c.send_cmd(G.GET_PERFORMANCE, None, kind='read818',
                   middle=PERF_CLEAR if clear else PERF_MIDDLE)
    return {'ok': r['ok'], 'cleared': bool(clear), 'indicators': tc1c.parse_perf(_body(r))}


@_action('tc_app')
def tc_get_event_log(date_from: str = None, date_to: str = None, levels: list[str] = None,
                     events: list[str] = None, session: int | list[int] = None,
                     comment_contains: str = None, columns: list[str] = None, limit: int = 100,
                     max_response_bytes: int = 65536, cursor: str = None, timeout: float = 30) -> dict:
    """Read the client session’s registration log under its EventLog permissions. Filter by dates, levels,
    events or comment_contains. Explicit session numbers require both dates. Continue with next_cursor.
    Requires Testpilot processing.

    Details:
    Dates are server-local YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS. Levels: error/warning/information/note. Event
    names match exactly. Columns: date, session, level, event, comment, user, application, computer,
    metadata, data_presentation, transaction_status. Newest first; limit=1..500. Page with the same
    connection_id and cursor plus optional timeout/max_response_bytes only. Narrow the query if has_more
    lacks a cursor. Log absence leaves the action outcome unknown. Reads run with current permissions."""
    return _diagnostic_reads.dispatch(sys.modules[__name__], 'get_event_log', locals())


@_action('tc_form')
def tc_get_report_job(key: str, handle: str, job_id: str = None, include_job_session: bool = False,
                      timeout: float = 30, max_response_bytes: int = 65536) -> dict:
    """Read the background job of a BSP report ManagedForm. Omit job_id to discover it; include_job_session adds
    the child session when active. Requires Testpilot processing.

    Details:
    Use a job ID observed for this form, connection and reader. not_observed means no job ID is available.
    The child session can narrow an event-log read. Check result document readiness separately."""
    return _diagnostic_reads.dispatch(sys.modules[__name__], 'get_report_job', locals())


@_action('tc_form')
def tc_wait_report_job(key: str, handle: str, job_id: str = None, timeout: float = 120,
                       interval: float = .5, max_response_bytes: int = 65536) -> dict:
    """Wait for an observed BSP report job on its ManagedForm, without cancelling it. On completion check report
    cells or read_document. Requires Testpilot processing.

    Details:
    Returns report_job_not_observed immediately when it has no observed ID; use document checks for
    synchronous or fast reports. failed/canceled/timeout are explicit results; result_ready=null."""
    return _diagnostic_reads.dispatch(sys.modules[__name__], 'wait_report_job', locals())

# ===================== выпадающий список / число / дата =====================
@_action('tc_field')
def tc_open_drop_list(key: str, handle: str) -> dict:
    """Open the drop-down list of a reference/enum field (call before choose_from_drop_list)."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.OPEN_DROP_LIST, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_choose_from_drop_list(key: str, value: str | int, handle: str) -> dict:
    """Pick a value from a field's open drop-down list by its display text (e.g. a colour name) or by its
    0-based index in the list. The value is written at once — no focus change is needed.

    Details:
    changed may come back null here even when the value did change: with the list open the value cannot be
    read. A changed window is returned when readback is enabled; inspect it before continuing.
    window_changed=false reuses the previous window description. Read the field to confirm its new value."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        r = c.send_cmd(G.CHOOSE_FROM_DROP_LIST, key, kind=kind, middle=tc1c.mk_choice(value), handle=handle)
        ok = ok and r['ok']
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    _resolved_text_input(c, key, ok)
    result = {'ok': ok, 'target': key, 'value': value}
    if ok and READBACK:
        result.update(_action_diagnostics.choice_window(sys.modules[__name__], c, key))
    return result

@_action('tc_field')
def tc_increase_value(key: str, handle: str) -> dict:
    """Increment a numeric (spinner) field by one step.

    Details:
    When the value does not move, `applicable: false` in the answer means the method does not fit this kind
    of field."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.INCREASE_VALUE, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_decrease_value(key: str, handle: str) -> dict:
    """Decrement a numeric (spinner) field by one step.

    Details:
    When the value does not move, `applicable: false` in the answer means the method does not fit this kind
    of field."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.DECREASE_VALUE, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key}

@_action('tc_calendar')
def tc_goto_date(key: str, handle: str, year: int, month: int, day: int) -> dict:
    """Go to a date (year, month, day) in a calendar field. Returns changed/value_before/value_after."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_DATE, key, kind=kind, middle=tc1c.mk_date(year, month, day), handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'date': '%04d-%02d-%02d' % (year, month, day)}

@_action('tc_calendar')
def tc_calendar_next_month(key: str, handle: str) -> dict:
    """Move a calendar field to the next month. The command is accepted, but nothing readable about
    the field changes, so this cannot be verified. To move the date use tc_goto_date."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_NEXT_MONTH, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'next_month'}

@_action('tc_calendar')
def tc_calendar_next_year(key: str, handle: str) -> dict:
    """Move a calendar field to the next year. The command is accepted, but nothing readable about
    the field changes, so this cannot be verified. To move the date use tc_goto_date."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_NEXT_YEAR, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'next_year'}

# ============================ таблица: строки ===============================
@_action('tc_table')
def tc_goto_first_row(key: str, handle: str, toggle_selection: bool = False,
                       column: str | int = None) -> dict:
    """Move to first row. toggle_selection toggles it. Optional column element name reads before/after text;
    equal text does not identify a row.

    Details:
    With column set, the response has value_before, value_after and changed. Without column, changed=null."""
    c = _need()
    r = c.send_cmd(G.GOTO_FIRST_ROW, key, kind='read', middle=(b'\xe2' if toggle_selection else RS), handle=handle)
    return {'ok': r['ok'], 'target': key, 'action': 'first_row'}

@_action('tc_table')
def tc_goto_next_row(key: str, handle: str, toggle_selection: bool = False,
                      column: str | int = None, steps: _row_navigation.Steps = 1) -> dict:
    """Move forward steps (1..10000); optionally toggle visited rows. column element name reads before/after
    text. steps_executed counts accepted commands, even at the edge.

    Details:
    Multiple steps check the original table and pending input before continuing. Readback covers the entire
    series and ignores max_cell_chars. With column, value_before/value_after determine changed; equal text
    can occur on different rows. Without column, changed=null. Inspect the confirmed prefix before retrying."""
    c = _need()
    if steps is not None and steps > 1:
        return _row_navigation.run(sys.modules[__name__], c, key, handle, column, toggle_selection)
    r = c.send_cmd(G.GOTO_NEXT_ROW, key, kind='read', middle=(b'\xe2' if toggle_selection else RS), handle=handle)
    return {'ok': r['ok'], 'target': key, 'action': 'next_row'}

@_action('tc_table')
def tc_goto_previous_row(key: str, handle: str, toggle_selection: bool = False,
                          column: str | int = None, steps: _row_navigation.Steps = 1) -> dict:
    """Move backward steps (1..10000); optionally toggle visited rows. column element name reads before/after
    text. steps_executed counts accepted commands, even at the edge.

    Details:
    Readback and partial completion use the same semantics as goto_next_row, including at the first row."""
    c = _need()
    if steps is not None and steps > 1:
        return _row_navigation.run(sys.modules[__name__], c, key, handle, column, toggle_selection)
    r = c.send_cmd(G.GOTO_PREVIOUS_ROW, key, kind='read', middle=(b'\xe2' if toggle_selection else RS), handle=handle)
    return {'ok': r['ok'], 'target': key, 'action': 'prev_row'}

@_action('tc_table')
def tc_goto_last_row(key: str, handle: str, toggle_selection: bool = False,
                      column: str | int = None) -> dict:
    """Move to last row. toggle_selection toggles it. Optional column element name reads before/after text;
    equal text does not identify a row.

    Details:
    With column set, the response has value_before, value_after and changed. Without column, changed=null."""
    c = _need()
    r = c.send_cmd(G.GOTO_LAST_ROW, key, kind='read', middle=(b'\xe2' if toggle_selection else RS), handle=handle)
    return {'ok': r['ok'], 'target': key, 'action': 'last_row'}

@_action('tc_table')
def tc_select_all_rows(key: str, handle: str) -> dict:
    """Select all rows of this table."""
    c = _need()
    stamp=_table_details.transport_stamp(c)
    ok = True
    for kind in ('action', 'commit'):        # два кадра: без commit выделение не применяется
        if _table_details.transport_stamp(c)!=stamp:
            return dict(ok=False,code='connection_changed',error='The connection changed during row selection.')
        ok = c.send_cmd(G.SELECT_ALL_ROWS, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'select_all'}

@_action('tc_table')
def tc_get_current_row(key: str, handle: str, max_cell_chars: _row_search.MaxCellChars = 0) -> dict:
    """Read displayed values of the current row. [] means missing or unreadable. On older platforms, use
    get_cell_text or navigate and use get_selected_rows."""
    c, err = _need_ver('8.5.1')
    if err: return err
    r = c.send_cmd(G.GET_CURRENT_ROW, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'target': key, 'row': tc1c.decode_rows(r['raw']) if r['ok'] else []}

@_action('tc_table')
def tc_select_row(key: str, handle: str) -> dict:
    """Add the current row to selection. On older clients, goto_row(toggle_selection=true) without criteria
    toggles the current row."""
    c, err = _need_ver('8.5.1')
    if err: return err
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.SELECT_ROW, key, kind=kind, middle=RC, handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'select_row'}

@_action('tc_table')
def tc_deselect_row(key: str, handle: str) -> dict:
    """Remove current row from selection. On older platforms, goto_row(toggle_selection=true) without criteria
    toggles the current row."""
    c, err = _need_ver('8.5.1')
    if err: return err
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.DESELECT_ROW, key, kind=kind, middle=RC, handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'deselect_row'}

@_action('tc_table')
def tc_deselect_all_rows(key: str, handle: str) -> dict:
    """Clear all selected rows. On older platforms, normal navigation reduces selection to one row."""
    c, err = _need_ver('8.5.1')
    if err: return err
    stamp=_table_details.transport_stamp(c)
    ok = True
    for kind in ('action', 'commit'):
        if _table_details.transport_stamp(c)!=stamp:
            return dict(ok=False,code='connection_changed',error='The connection changed during row selection cleanup.')
        ok = c.send_cmd(G.DESELECT_ALL_ROWS, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'deselect_all_rows'}


@_action('tc_table')
def tc_read_rows(key: str, handle: str, max_rows: int = 500,
                 columns: _row_search.Columns = None,
                 text_format: typing.Literal['plain', 'raw'] = 'plain',
                 max_cell_chars: _row_search.MaxCellChars = 0,
                 details: _table_details.Details = None,
                 start_row: _row_search.StartRow = 1,
                 include_protocol_stats: StrictBool | None = False) -> dict:
    """Read returned positions under current filters/collapsed groups: start_row=5,max_rows=3 reads 5–7. Each
    call reads afresh; order is not guaranteed. max_rows=0 counts only. columns uses displayed titles or
    column_key. details=["columns","hierarchy","row_data"] adds metadata (row_data reads form data through
    the helper; hierarchy adds visible levels/parents; later slices support only column details). The read
    clears all prior selection and can move the cursor on older clients; unfinished row edits refuse. Check
    row_count, truncated, details_status.

    Details:
    Sequential reads may stop before start_row with row_coverage_unverified. row_count describes the whole
    selection (null if incomplete); truncated also covers unknown coverage. An unresolved row shortage from
    clearing search can also return row_coverage_unverified. Column keys disambiguate
    duplicate titles where possible. Each requested detail has a details_status completeness flag;
    unavailable properties may be unknown. Supports column/group catalogues and visible hierarchy without
    opening tree branches. max_rows=0 can still return metadata. Without details, unique titles use ordinary
    bulk reading. text_format=raw retains search highlighting; plain strips it. Keeps a usable current row;
    older platforms can move an unavailable cursor to first (cursor_repositioned=true). Single-selection
    reading restores the current row and is bounded to 10000 rows and 180 seconds. An inactive containing
    page also refuses. include_protocol_stats adds requests, bytes_received and elapsed_ms."""
    try:
        requested = _table_details.options(details)
        columns = _row_search.output_options(columns, text_format)
    except _row_search.OutputError as exc:
        return dict(ok=False, **exc.details, error=str(exc), selection_changed=False)
    c, error = _need_ver('8.3.6')
    if error:
        return error
    transport = _table_details.transport_stamp(c)
    if _key_class(key) != 'Table':
        return {'ok': False, 'code': 'invalid_table', 'error': 'Read rows requires a table.'}
    if type(max_rows) is not int or not 0 <= max_rows <= 10000:
        return {'ok': False, 'code': 'invalid_row_limit', 'error': 'max_rows must be an integer from 0 to 10000.'}
    start = (start_row or 1) - 1 if max_rows else 0
    end = start + max_rows
    error = _check_pending_text_input(c)
    if error:
        return dict(error, selection_changed=False)
    pending = vars(c).get('_service_pending')
    if pending:
        service = vars(c).get('_testpilot_service')
        recoverable = (bool(requested) and not _form_details.disabled()
                       and not _state.get('rec_active') and
                       _code_execution.owns_form_property_pending(c,service,pending))
        if not recoverable:
            return dict(ok=False,target=key,code='execution_pending',selection_changed=False,
                        error='Recover the pending helper operation before reading table rows.')
    result = {'ok': False, 'target': key, 'rows': [], 'row_count': None,
              'selection_cleared': None, 'scope': 'selectable_rows'}
    if requested:
        result['details_status'] = {}
        if 'hierarchy' in requested:
            result.update(view_mode=None,row_hierarchy=[])
        if 'row_data' in requested:
            result.update(row_data=[],row_data_fields=[],row_data_errors=[])
    rows = None
    attempted = False
    reader = None
    catalog = None
    selection_state = None
    window = None
    record_mark = None
    old_deadline = vars(c).get('_io_deadline')
    started = time.monotonic()
    c._io_deadline = min(old_deadline if old_deadline is not None else float('inf'), started + 180)
    budget = max(0, c._io_deadline - started)
    # Stop starting read steps before the transport deadline, leaving time for
    # cursor restoration and cleanup. In-flight requests retain the full deadline.
    read_deadline = c._io_deadline - min(30, budget / 4)
    restore_deadline = c._io_deadline - min(5, budget / 10)
    try:
        error = _table_page_error(c, key)
        if error:
            return dict(result, **error, selection_changed=False)
        window = _cell_window(c)
        state, visible = _verify_target(c, key, handle)
        if state == 'absent':
            return {**result, **_absent_error(key), 'code': 'target_unavailable', 'selection_changed': False}
        if state == 'present' and visible is False:
            return dict(result, code='target_hidden', target_hidden=True,
                        error='The table is hidden. Open its page or change the form state before reading it.',
                        selection_changed=False)
        mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
        if mode is not False:
            return dict(result, code='row_edit_pending' if mode is True else 'edit_state_unavailable',
                        error='Finish or explicitly cancel row editing before reading the table.',
                        edit_mode=mode, selection_changed=False)
        runtime = sys.modules[__name__]
        form_key = _batches.owner(runtime,key)
        if form_key:
            import _selection_proof as selection_proof
            try:
                _batches.ensure_area_pending(runtime,c,form_key)
                _retire_accepted_table_input(c,window)
                _batches.ensure_pending(runtime,c,None)
                selection_proof.ensure_selection_pending(runtime,c,dict(key=form_key))
            except _batches.Failure as exc:
                if exc.code=='input_pending':
                    raise _CellEditFailure(str(exc),dict(exc.details,code='other_input_pending')) from exc
                raise
        catalog = _table_details.discover(runtime,c,key)
        probe = None
        native_mode = view_mode = None
        if catalog is None:
            titles = _row_search.output_titles(runtime,c,key,columns)
            result['column_integrity'] = 'unverified'
            for section in requested:
                result['details_status'][section] = _table_details.unavailable(
                    'columns_unavailable','The table catalogue could not be established.')
        else:
            catalog.inspect_collisions()
            catalog.validate(columns)
            if 'columns' in requested:
                result['details_status']['columns'] = dict(complete=True)
            if max_rows and (catalog.may_require(columns) or requested.intersection(('hierarchy','row_data'))):
                native_mode = _row_boundary.view_mode(runtime,c,dict(key=key,handle=handle),catalog.nodes)
                view_mode = native_mode
            need_metadata = bool(catalog.groups and (catalog.may_require(columns) or 'columns' in requested))
            if pending or max_rows and (need_metadata or 'row_data' in requested or 'hierarchy' in requested):
                try:
                    probe = _table_row_data.Probe(runtime,c,catalog)
                    if pending or need_metadata or 'hierarchy' in requested or 'row_data' in requested and native_mode is None:
                        helper_mode = probe.metadata(read_deadline)
                        if native_mode is not None and helper_mode is not None and native_mode != helper_mode:
                            raise _CellEditFailure('The observed table view modes disagree.',{'code':'table_view_changed'})
                        view_mode = native_mode or helper_mode
                    if 'row_data' in requested:
                        probe.candidates()
                    _cell_window(c,window)
                    catalog.verify()
                except _table_row_data.Unavailable as exc:
                    if _table_details.unsafe(c):
                        raise
                    probe = None
                    if 'row_data' in requested:
                        result['details_status']['row_data'] = _table_details.unavailable(exc.code,str(exc))
            catalog.validate(columns)
            titles = catalog.candidate_titles()
            if 'hierarchy' in requested:
                result['view_mode'] = view_mode
                if view_mode != 'tree':
                    result['details_status']['hierarchy'] = _table_details.unavailable(
                        'hierarchy_not_tree_view' if view_mode else 'hierarchy_unavailable',
                        'The displayed tree hierarchy could not be established in this table view.')
            # Previous and Shift+Home can leave a hierarchical-list folder
            # even without GoOneLevelUp. Do not use those positional probes
            # for optional detail reads in that representation.
            folder_unsafe = _row_boundary.folder_risk(runtime,dict(key=key,handle=handle),native_mode,catalog.nodes) or bool(probe and probe.folder_unsafe)
            if folder_unsafe:
                if max_rows and catalog.may_require(columns):
                    return dict(result,code='column_read_unavailable',selection_changed=False,
                                error='Repeated column titles cannot be safely recovered within this hierarchical-list folder.')
                if 'row_data' in requested:
                    result['details_status']['row_data'] = _table_details.unavailable(
                        'hierarchy_folder_navigation_unavailable','Additional positional reading could leave the current folder.')
                probe = None
            if _state.get('rec_active'):
                if max_rows and catalog.may_require(columns):
                    return dict(result,code='table_read_not_recordable',selection_changed=False,
                                error='Recovery of repeated column titles cannot be recorded safely as an XML scenario.')
                for section in requested.intersection(('hierarchy','row_data')):
                    result['details_status'][section] = _table_details.unavailable(
                        'execution_not_recordable','Finish scenario recording before requesting these row details.')
                view_mode = None
        if vars(c).get('_service_pending'):
            return dict(result,code='execution_pending',selection_changed=False,
                        error='The pending helper operation must be recovered before changing selection.')
        selection_state = _table_reading.helper_state(runtime, c, key)
        if selection_state is not None:
            _cell_window(c, window)
            mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
            if mode is not False:
                return dict(result, code='row_edit_pending' if mode is True else 'edit_state_unavailable', selection_changed=False,
                            error='Finish row editing before reading the table.')
        if transport!=_table_details.transport_stamp(c):
            return dict(result,code='connection_changed',selection_changed=False,error='The table connection changed before reading.')
        enhanced=bool(catalog and max_rows and not _state.get('rec_active') and (
            catalog.may_require(columns) or 'hierarchy' in requested and view_mode=='tree'
            or 'row_data' in requested and probe is not None))
        entry_witness=_table_details.cursor_witness(runtime,c,dict(key=key,handle=handle),catalog) if enhanced else None
        if transport!=_table_details.transport_stamp(c):
            return dict(result,code='connection_changed',selection_changed=False,error='The table connection changed before reading.')
        record_mark = _native_composite_begin(c)
        if not _guid_available(c, G.DESELECT_ALL_ROWS):
            _table_activate(c, key, handle, window)
            if selection_state is not None:
                selection_state = _table_reading.helper_state(runtime,c,key)
                _cell_window(c,window)
        attempted = True
        reader = _table_reading.Reader(runtime, c, key, handle, window, result,
                                      deadline=read_deadline, restore_deadline=restore_deadline,transport=transport)
        reader.catalog = catalog
        reader.strict = bool(catalog and max_rows and (catalog.may_require(columns)
            or ('hierarchy' in requested and view_mode == 'tree')
            or ('row_data' in requested and probe is not None)))
        rows = reader.read(selection_state, max_rows=max_rows or None)
        row_count = len(rows) if reader.complete else None
        _list_search.verify_read_coverage(runtime, c, key, handle, row_count, reader.guard)
        result['row_count'] = row_count
        observed = rows[start:end]
        if catalog is not None:
            catalog.verify(visibility=True)
            old_keys = {v:k for k,v in catalog.keys.items() if v not in
                        {o.get('title') for o in catalog.columns}}
            catalog.allocate(k for row in rows for k in row)
            if columns and any(col in old_keys and catalog.keys[old_keys[col]] != col for col in columns):
                raise _row_search.OutputError('ambiguous_column','A requested column key overlaps an actual displayed title.')
            catalog.validate(columns)
            titles = catalog.candidate_titles()
            required = catalog.required(columns)
            if max_rows and required and _state.get('rec_active'):
                raise _row_search.OutputError('table_read_not_recordable','The resolved column keys require unrecordable positional reading.')
            if rows and max_rows and (required or ('hierarchy' in requested and view_mode=='tree')
                                      or ('row_data' in requested and probe is not None)):
                after_witness=_table_details.cursor_witness(runtime,c,dict(key=key,handle=handle),catalog)
                changed,reader.entry_verified=_table_details.entry_unchanged(entry_witness,after_witness,
                                                                               rows,reader.complete)
                if changed:
                    result.update(cursor_restored=False,cursor_repositioned=True)
                    raise _CellEditFailure('The current row changed during base selection.',{'code':'current_row_changed'})
                if not start:
                    observed = _table_details.extended(reader,catalog,rows,selection_state,required,
                                                       requested,max_rows,probe,view_mode,native_mode)
                elif observed:
                    raise _row_search.OutputError('column_read_unavailable',
                        'This slice requires positional reading of repeated column titles. Pass columns with unique titles or use start_row=1.')
        elif start and not observed and reader.complete and rows and columns is not None:
            titles = set(titles)
            titles.update(column for row in rows for column in row)
        if start and not observed and not reader.complete:
            result.update(code='row_coverage_unverified', returned_rows=0, truncated=True,
                          error=f'Only {len(rows)} rows were read. The requested start_row={start_row} is outside that prefix.')
            return result
        for section in requested.intersection(('hierarchy','row_data')):
            if not max_rows:
                result['details_status'][section] = dict(complete=True,code='no_rows_requested',observed_rows=0)
            elif not rows and reader.complete:
                result['details_status'][section] = dict(complete=True,observed_rows=0)
            elif section not in result['details_status']:
                result['details_status'][section] = _table_details.unavailable(
                    'row_details_unavailable','The requested row details could not be established.')
        selected = _row_search.project(observed, columns, text_format, titles) if max_rows else []
        if catalog is not None and ('columns' in requested or catalog.collisions):
            catalog.verify_visibility()
            result.update(catalog.presentation(selected,all_details='columns' in requested,requested=columns))
            if catalog.collisions:
                result['column_integrity']='complete'
        result.update(ok=True, rows=selected,
                      returned_rows=len(selected), truncated=not reader.complete or len(rows) > end)
    except Exception as exc:
        failure_details = exc.result() if isinstance(exc, tc1c.OperationError) else getattr(exc, 'details', {})
        if isinstance(exc, _row_search.OutputError):
            failure_details = exc.details
            if catalog is not None and catalog.collisions and attempted:
                result.update(column_integrity='incomplete',
                              column_errors=[dict(exc.details,error=str(exc))])
        elif isinstance(exc, TimeoutError):
            failure_details = {'code': 'row_read_timeout'}
        elif hasattr(exc,'code'):
            failure_details = dict(failure_details,code=exc.code)
        result.update(failure_details, ok=False, error=str(exc))
    finally:
        if attempted:
            try:
                def cleanup_guard():
                    if (_table_details.unsafe(c) or time.monotonic() >= c._io_deadline
                            or transport!=_table_details.transport_stamp(c)
                            or reader is not None and reader.unsafe_navigation):
                        raise RuntimeError('No safe opportunity remains for selection cleanup.')
                def cleanup_call(fn,*args,**kwargs):
                    cleanup_guard()
                    value=fn(*args,**kwargs)
                    cleanup_guard()
                    return value
                reader.deadline=c._io_deadline
                cleanup_call(_cell_window,c,window)
                if cleanup_call(_cell_flag,c,G.CURRENT_MODE_IS_EDIT,key,handle) is not False:
                    raise RuntimeError('Row editing started or could not be checked; it was left untouched.')
                if _guid_available(c, G.DESELECT_ALL_ROWS):
                    _cell_step(cleanup_call(tc_deselect_all_rows,key,handle), 'Selection could not be cleared.')
                    cleanup_call(reader.guard)
                elif (positive := rows if rows is not None else
                      _cell_step(cleanup_call(tc_get_selected_rows,key,handle), 'Selection could not be checked.')['rows']):
                    reader.guard()
                    remaining=reader.establish_current(selection_state,positive)
                    # A successful read already establishes whether rows exist.
                    # Fetching selection here would transfer the entire table again.
                    # Failed reads still need a fresh check before addressing a row.
                    # No search condition: the cursor stays on the same row, even for duplicate rows.
                    if remaining is None:
                        reduced = cleanup_call(tc_goto_row,key,handle=handle)
                        if not reduced.get('ok') and reduced.get('status_code') == 13:
                            remaining=reader.position_first(positive)
                        else:
                            _cell_step(reduced, 'Selection could not be reduced to the current row.')
                            cleanup_call(reader.guard)
                            remaining = _cell_step(cleanup_call(tc_get_selected_rows,key,handle), 'Selection could not be checked.')['rows']
                    if remaining:
                        if len(remaining) != 1:
                            raise RuntimeError('The table did not leave only the current row selected.')
                        cleanup_call(reader.guard)
                        _cell_step(cleanup_call(tc_goto_row,key,handle=handle,toggle_selection=True), 'Selection could not be cleared.')
                        cleanup_call(reader.guard)
                remaining = _cell_step(cleanup_call(tc_get_selected_rows,key,handle), 'Selection could not be checked.')['rows']
                if remaining:
                    raise RuntimeError('The table still has selected rows.')
                result['selection_cleared'] = True
            except Exception as exc:
                cleanup_error = 'Table selection could not be cleared: ' + str(exc)
                if result.get('error'):
                    result.setdefault('code', 'table_read_failed')
                    result['selection_cleanup_error'] = cleanup_error
                else:
                    result.update(code='selection_cleanup_failed', error=cleanup_error,
                                  suggested_action='get_selected_rows')
                result.update(ok=False, selection_cleared=False,
                              response_pending=bool(vars(c).get('_pending')))
        if record_mark is not None:
            try:
                if transport!=_table_details.transport_stamp(c) or _table_details.unsafe(c):
                    raise RuntimeError('The original recording connection is unavailable.')
                _native_composite_end(c, record_mark)
            except Exception as exc:
                if result.get('error'):
                    result['operation_error'] = result['error']
                result.update(ok=False, code='recording_incomplete',
                              error='Scenario recording could not continue after this action: ' + str(exc))
        c._io_deadline = old_deadline
    return result

@_action('tc_table')
def tc_get_list_search_state(key: str, handle: str) -> dict:
    """Inspect search text and view-status items without UI changes. null means unreadable; external additions
    are only candidates. Readable channels do not prove all criteria or comparison modes. View-status needs
    8.3.16+.

    Details:
    observation_complete covers the two readable channels. Acceptance of typed text may be unknown. Works
    without Testpilot.epf."""
    c,err = _need_ver('8.3.5')
    if err:
        return err
    return _list_search_state.read(sys.modules[__name__],c,key,handle)


@_action('tc_table')
def tc_search(key: str, handle: str, text: str, max_rows: int = 500,
              timeout: float = 180, settle_time: float = 2,
              columns: _row_search.Columns = None,
              text_format: typing.Literal['plain', 'raw'] = 'plain',
              max_cell_chars: _row_search.MaxCellChars = 0,
              include_protocol_stats: StrictBool | None = False) -> dict:
    """Set the standard search string (empty clears), preserving filters. Reads stable rows and clears
    selection. search_dialog_required directs to search_advanced. Locating an external search control can
    move focus; remote clients need an internal one.

    Details:
    Reads back the input and waits for two equal row reads settle_time apart. Stability describes those
    reads. max_rows=1..10000; truncated means more rows. 0<settle_time<timeout<=3600, with timeout covering
    the operation. columns uses titles, text_format=raw retains search highlighting. Refuses unfinished row
    edits. On a local client an external search control can require Ctrl+F. If it opens native Find, the
    action cancels its own dialog. If row counts drop while clearing on an older client, a hierarchical list
    may be refreshed once using its identifiable Refresh command. An unresolved shortage returns
    row_coverage_unverified. include_protocol_stats adds requests, bytes_received and elapsed_ms."""
    c = _need()
    return _list_search.run(sys.modules[__name__], c, key, handle, text, max_rows, timeout, settle_time,
                            columns, text_format)


@_action('tc_table')
def tc_get_list_search_fields(key: str, handle: str, search_field: _list_settings.Name = None,
                              timeout: float = 180) -> dict:
    """List field captions in native advanced Find and cancel its dialog. With search_field, check the available
    comparisons and whether they are editable.

    Details:
    Uses the 1C dialog on the addressed table. No keyboard shortcut or helper is required."""
    c, err = _need_ver('8.3.12')
    if err: return err
    return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'get_list_search_fields',
                                 search_field=search_field, timeout=timeout)


@_action('tc_table')
def tc_search_advanced(key: str, handle: str, search_field: _list_settings.Name, text: str,
                       match: _list_settings.MATCH = None, return_rows: bool = True,
                       max_rows: int = 500, timeout: float = 180, settle_time: float = 2,
                       columns: _row_search.Columns = None,
                       text_format: typing.Literal['plain', 'raw'] = 'plain',
                       max_cell_chars: _row_search.MaxCellChars = 0) -> dict:
    """Submit native Find for exact search_field from get_list_search_fields. text is nonempty;
    match=exact/contains/starts_with (contains by default for text), or omit when comparison is disabled.
    Different fields accumulate, same field replaces. return_rows=false skips reading and its selection
    reset; submitted can be true after a later read fails.

    Details:
    Use a displayed text value. clear_list_search clears the criteria. With return_rows=true, reads stable
    rows as search does."""
    c, err = _need_ver('8.3.12')
    if err: return err
    return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'search_advanced',
                                 search_field=search_field, text=text, match=match, return_rows=return_rows,
                                 max_rows=max_rows, timeout=timeout, settle_time=settle_time,
                                 columns=columns, text_format=text_format)


@_action('tc_table')
def tc_clear_list_search(key: str, handle: str, return_rows: bool = True, max_rows: int = 500,
                         timeout: float = 180, settle_time: float = 2, columns: _row_search.Columns = None,
                         text_format: typing.Literal['plain', 'raw'] = 'plain',
                         max_cell_chars: _row_search.MaxCellChars = 0,
                         search_field: _list_settings.Name | None = None) -> dict:
    """Clear native search criteria while keeping list settings. search_field removes only that exact field’s
    direct status item (8.3.16+); inspect get_list_search_state first. E.g.
    search_field="Counterparty",return_rows=false removes just that field and returns remaining status items.
    return_rows=false skips reading and its selection reset.

    Details:
    Clearing all native search works since 8.3.12. An empty view-status line can still accompany criteria.
    The caption alone does not identify a status item’s origin. clear_verified describes the observed
    removal, even after a later row read fails. When clearing all criteria, an older client may refresh
    a hierarchical list once after a detected decrease. Unverified coverage returns row_coverage_unverified."""
    c, err = _need_ver('8.3.12')
    if err: return err
    options = dict(return_rows=return_rows,max_rows=max_rows,timeout=timeout,settle_time=settle_time,
                   columns=columns,text_format=text_format)
    if search_field is not None:
        options['search_field'] = search_field
    if max_cell_chars:
        options['max_cell_chars'] = max_cell_chars
    return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'clear_list_search',
                                 **options)


@_action('tc_table')
def tc_find_rows(key: str, handle: str, conditions: _row_search.Conditions,
                 columns: _row_search.Columns = None, case_sensitive: bool = False,
                 max_rows: int = 500, max_matches: int = 50,
                 text_format: typing.Literal['plain', 'raw'] = 'plain',
                 max_cell_chars: _row_search.MaxCellChars = 0,
                 include_protocol_stats: StrictBool | None = False) -> dict:
    """Find selectable rows in the current table under its filters and collapsed groups. All
    conditions=[{column:"Displayed title",text:"value",match:"contains"}] must match; match also accepts
    exact (default), starts_with, ends_with. Existing search criteria and list settings are preserved. columns projects results. max_rows scans up to 10000;
    max_matches returns up to 1000. complete=false means incomplete scan; matches_truncated means omitted
    matches. Clears selection, can move an unavailable cursor, and refuses unfinished row edits.

    Details:
    Supply 1–32 conditions; matching is literal and case-insensitive by default. Empty text matches displayed
    emptiness. Comparison ignores search highlighting; text_format=raw retains it in results. max_rows bounds
    checked rows. Result order and row IDs are unavailable as guarantees. Use check_row_count to assert a
    count without row values. include_protocol_stats adds requests, bytes_received and elapsed_ms."""
    c, error = _need_ver('8.3.6')
    if error:
        return error
    return _row_search.search(sys.modules[__name__], c, key, handle, conditions, columns,
                              case_sensitive, max_rows, max_matches, text_format)


@_action('tc_table')
def tc_copy_row(key: str, handle: str, confirm: bool = None) -> dict:
    """Copy the current row. A list can ask for confirmation; omit confirm to leave it open."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.COPY_ROW, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    ans = _answer_confirm_dialog(c, confirm, max_wait=2.0)[0] if confirm is not None else None
    _state['window_key'] = None          # мог открыться модальный вопрос — активное окно другое
    return {'ok': ok, 'target': key, 'action': 'copy_row', 'dialog_answered': ans}

@_action('tc_table')
def tc_delete_row(key: str, handle: str, confirm: bool = None) -> dict:
    """Deprecated alias for delete_rows(scope="current")."""
    c = _need()
    return _delete_rows(c, key, handle, confirm, 'current', action='delete_row')


@_action('tc_table')
def tc_delete_rows(key: str, handle: str, confirm: bool = None,
                   scope: typing.Literal['current', 'selected'] = 'current', unmark: bool = False) -> dict:
    """Delete current or selected rows; lists may mark instead. Omit confirm to leave the question open.
    unmark=true reverses marks only in lists supporting a standard marking command. deleted=null means
    unverified; selected and unmark need 8.3.6+."""
    c = _need()
    return _delete_rows(c, key, handle, confirm, scope, unmark=unmark)


def _delete_rows(c, key, handle, confirm, scope, action='delete_rows', unmark=False):
    mark = None
    result = {'ok': False, 'target': key, 'action': action, 'scope': scope, 'deleted': None}
    try:
        if scope not in ('current', 'selected'):
            raise _CellEditFailure('scope must be current or selected.', {'code': 'invalid_scope'})
        if (scope == 'selected' or unmark) and not _guid_available(c, G.GET_SELECTED_ROWS):
            raise _CellEditFailure('Selected deletion and removing deletion marks require platform 8.3.6 or newer.',
                                   {'code': 'unsupported_version'})
        mark = _native_composite_begin(c, action)
        selected = _table_prepare_delete(c, key, handle, scope=scope)
        guid, target, target_handle = G.DELETE_ROW, key, handle
        if scope == 'selected' or unmark:
            command, operation = _selected_delete_command(c, key, handle)
            if unmark and operation != 'mark_for_deletion':
                raise _CellEditFailure('This table deletes rows and does not support deletion marks. '
                                       'Omit unmark to delete rows.', {'code': 'unmark_not_supported'})
            result['operation'] = 'unmark_for_deletion' if unmark else operation
            if unmark and scope == 'current':
                guid = G.SWITCH_ROW_DELETE_MARK
        if scope == 'selected':
            # Metadata reads must not silently replace the intended selection.
            actual = _cell_step(tc_get_selected_rows(key, handle), 'Selection could not be checked.')['rows']
            _require_selected_identity(actual)
            if not _same_selection(selected, actual):
                raise _CellEditFailure('Selection changed before deletion. Select the intended rows again.',
                                       {'code': 'selection_changed'})
            guid, target, target_handle = G.CLICK, command['key'], command['handle']
        elif action == 'delete_rows' and _guid_available(c, G.GET_SELECTED_ROWS):
            _select_delete_current(c, key, handle)
        track = getattr(c, '_track', None)
        track_start = len(track) if track is not None else None
        for kind in ('action', 'commit'):
            _cell_step(c.send_cmd(guid, target, kind=kind, middle=b'', handle=target_handle),
                       'The delete command was refused.')
        if action == 'delete_rows' and track is not None:
            # Logical event only: replay resolves the command again and preserves the scope.
            event = json.dumps({'scope': scope, 'unmark': unmark}).encode('ascii')
            track[track_start:] = [(_DELETE_SELECTED_STEP, key, event, 'action')]
        guard = result.get('operation') in ('mark_for_deletion', 'unmark_for_deletion')
        question_matches = _is_unmark_deletion_question if unmark else _is_mark_deletion_question
        question = None
        if guard:
            ans, question = _answer_confirm_dialog(c, confirm, max_wait=2.0,
                                                   question_guard=question_matches)
        else:
            ans = None
            if confirm is not None:
                # Native DeleteRow may also open a marking question in a list.
                ans, question = _answer_confirm_dialog(c, confirm, max_wait=2.0,
                    question_guard=lambda q: not _is_unmark_deletion_question(q))
        result.update(ok=True, dialog_answered=ans, deletion_status='requested',
                      message='Command accepted; its effect has not been verified.')
        if question:
            result['question'] = question
            if ans is None:
                result['deletion_status'] = 'confirmation_required'
        if ans and confirm is False:
            result.update(deleted=False, deletion_status='cancelled', message='Deletion was cancelled.')
        elif confirm is True and ans == 'Нет':
            result.update(ok=False, deleted=False, deletion_status='cancelled',
                          code='deletion_confirmation_refused',
                          message='The confirmation does not match the requested deletion-mark operation. '
                                  'The question was declined. Inspect operation and question.')
    except Exception as exc:
        details = exc.result() if isinstance(exc, tc1c.OperationError) else getattr(exc, 'details', {})
        result.update(details, ok=False, error=str(exc))
    finally:
        _state['window_key'] = None
        if mark is not None:
            try:
                _native_composite_end(c, mark, action)
            except Exception as exc:
                result.update(ok=False, code='recording_incomplete', error=str(exc))
    return result


_DELETE_SELECTED_STEP = 'testpilot:delete_selected'  # Recording event, never sent to 1C.


def _is_mark_deletion_question(question):
    # Match the whole observed standard prompt; a phrase inside an object's name is insufficient.
    return isinstance(question, str) and (question in (
        'Пометить выделенные элементы на удаление?', 'Mark selected items for deletion?')
        or re.fullmatch(r'(?:Пометить ".*" на удаление\?|Mark ".*" for deletion\?)', question, re.S) is not None)


def _is_unmark_deletion_question(question):
    return isinstance(question, str) and (question in (
        'Снять с выделенных элементов пометку на удаление?',
        'Remove the deletion mark from selected items?')
        or re.fullmatch(r'(?:Снять с ".*" пометку на удаление\?|Remove the deletion mark from ".*"\?)',
                        question, re.S) is not None)


def _selected_delete_target(key):
    """Recognize 1C-generated menu names, never a translated or custom button caption."""
    if not key:
        return None
    menu = _collection_parent(key)
    table = _collection_parent(menu) if menu else None
    if not table or _key_class(table) != 'Table' or menu != table + '.ContextMenu':
        return None
    if _key_class(key) != 'Button':
        return None
    prefix = (_collection.object_name(table) or '') + 'КонтекстноеМеню'
    name = _collection.object_name(key) or ''
    if not name.startswith(prefix):
        return None
    operation = {'Удалить': 'delete', 'УстановитьПометкуУдаления': 'mark_for_deletion'}.get(name[len(prefix):])
    return (table, operation) if operation else None


def _selected_delete_command(c, key, handle):
    menu_result = _cell_step(tc_get_context_menu(key, handle), 'The table context menu could not be read.')
    menu = next((o for o in menu_result['menu'] if o.get('key') == key + '.ContextMenu'), None)
    if menu:
        reply = _cell_step(_read_children(c, menu['key']), 'The table commands could not be read.')
        candidates = [o for o in _coll(reply, menu['key'])
                      if o.get('type') == 'CommandBarButton' and o.get('handle')
                      and (_selected_delete_target(o.get('key')) or (None,))[0] == key]
    else:
        candidates = []
    if len(candidates) != 1:
        raise _CellEditFailure('No unambiguous standard Delete or Mark for deletion command is available. '
                               'Inspect the table context menu and click the intended custom command explicitly.',
                               {'code': 'delete_command_unavailable'})
    command = candidates[0]
    for guid in (G.CURRENT_VISIBLE, G.CURRENT_ENABLE):
        if _cell_flag(c, guid, command['key'], command['handle']) is not True:
            raise _CellEditFailure('The standard deletion command is hidden, disabled, or its availability is unknown.',
                                   {'code': 'delete_command_unavailable'})
    return command, _selected_delete_target(command['key'])[1]


def _require_selected_identity(rows):
    # Cardinality of physical rows without text is readable, but an empty map
    # cannot identify a row across activation or another selection read.
    if any(not row for row in rows):
        raise _CellEditFailure('Selected row identity cannot be verified from empty text maps.',
                               {'code': 'row_identity_unavailable'})


def _same_selection(before, after):
    # Selection order is unspecified; duplicates must be counted, not discarded.
    def canonical(rows):
        return sorted(json.dumps(row, sort_keys=True, ensure_ascii=False) for row in rows)
    return canonical(before) == canonical(after)


def _select_delete_current(c, key, handle):
    """List commands can affect the entire selection, even when invoked by a native row method."""
    window = _cell_window(c)
    if _guid_available(c, G.DESELECT_ALL_ROWS):
        current = _cell_step(tc_get_current_row(key, handle), 'The current row could not be read.')['row']
        if not current:
            raise _CellEditFailure('No current row is available.', {'code': 'no_current_row'})
        _require_selected_identity(current)
        _cell_step(tc_deselect_all_rows(key, handle), 'Selection could not be cleared.')
        _cell_step(tc_select_row(key, handle), 'The current row could not be selected.')
    else:
        # No criterion: use the actual cursor, not potentially non-unique cell values.
        _cell_step(tc_goto_row(key, handle=handle), 'The current row could not be selected.')
    selected = _cell_step(tc_get_selected_rows(key, handle), 'Selection could not be checked.')['rows']
    _require_selected_identity(selected)
    if len(selected) != 1:
        raise _CellEditFailure('Selection could not be restricted to the current row.', {'code': 'selection_changed'})
    if _cell_window(c) != window or _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not False:
        raise _CellEditFailure('The form or row editing state changed while selecting the current row.',
                               {'code': 'target_not_interactive'})


def _table_activate(c, key, handle, window):
    """Prepare a table without committing another element's pending input."""
    error = _check_pending_text_input(c)
    if error:
        raise _CellEditFailure(error['error'], error)
    form = _form_object(c)
    if not form or not key.startswith(form['key'] + '.'):
        raise _CellEditFailure('The table is not on the active form.', {'code': 'target_not_interactive'})
    current = _input_current(c, form)
    other_table = re.match(r'^(.*\.Table\[[^\]]+\])(?:\.|$)', current or '')
    if other_table:
        owner = other_table.group(1)
        if owner != key:
            obj = _ref_live_object(c, owner)
            if not obj or _cell_flag(c, G.CURRENT_MODE_IS_EDIT, owner, obj['handle']) is not False:
                raise _CellEditFailure('Finish or cancel editing in the other table first.',
                                       {'code': 'other_input_pending'})
    elif current and _key_class(current) == 'EditField':
        obj = _ref_live_object(c, current)
        if not obj:
            raise _CellEditFailure('The current field is unavailable.', {'code': 'edit_state_unavailable'})
        kind = _kind_of(c, current)
        if kind == 'InputField' and getattr(c, '_pending_text_input', None) == current:
            try:
                r = c.send_cmd(G.GET_EDIT_TEXT, current, kind='read', middle=RS, handle=obj['handle'])
                text = _field_scalar_text(c, current, r, G.GET_EDIT_TEXT) if r['ok'] else None
            except tc1c.OperationError as exc:
                if exc.status not in (10, 11, 17):
                    raise
                text = None  # This field has no readable input buffer in this state.
            if text is None:
                raise _CellEditFailure('Pending field input could not be checked; finish or cancel it first.',
                                       {'code': 'edit_state_unavailable'})
            if text is not None:
                r = c.send_cmd(G.GET_PROPERTY, current, kind='read', middle=RC, handle=obj['handle'])
                accepted = _field_scalar_text(c, current, r, G.GET_PROPERTY) if r['ok'] else None
                if text != accepted:
                    raise _CellEditFailure('Finish or cancel input in the current field first.',
                                           {'code': 'other_input_pending'})
                _batches.clear_pending(c)
        elif kind == 'SpreadsheetDocumentField':
            if _cell_flag(c, G.CURRENT_MODE_IS_EDIT_FIELD, current, obj['handle']) is not False:
                raise _CellEditFailure('Finish or cancel document editing first.', {'code': 'other_input_pending'})
        elif kind in ('TextDocumentField', 'FormattedDocumentField', 'HTMLDocumentField'):
            raise _CellEditFailure('Activate the table explicitly after finishing document input.',
                                   {'code': 'edit_state_unavailable'})
    _cell_step(tc_activate(key, handle), 'The table could not be activated.')
    _cell_window(c, window)
    if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not False:
        raise _CellEditFailure('Finish or cancel row editing first.', {'code': 'row_edit_pending'})


def _table_prepare_delete(c, key, handle, scope='current'):
    if _key_class(key) != 'Table':
        raise _CellEditFailure('Deletion requires a table.', {'code': 'invalid_table'})
    if not _guid_available(c, G.GET_SELECTED_ROWS):
        # Preserve deletion on 8.3.1--8.3.5 without sending unavailable diagnostics.
        return None
    window = _cell_window(c)
    if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not False:
        raise _CellEditFailure('Finish or cancel row editing before deletion.', {'code': 'row_edit_pending'})
    before = _cell_step(tc_get_selected_rows(key, handle), 'Selection could not be read.')['rows']
    if scope == 'selected' and not before:
        raise _CellEditFailure('No rows are selected. Select the intended rows before deletion.',
                               {'code': 'no_selected_rows'})
    _require_selected_identity(before)
    _table_activate(c, key, handle, window)
    selected = _cell_step(tc_get_selected_rows(key, handle), 'Selection could not be checked.')['rows']
    _require_selected_identity(selected)
    if before:
        if not _same_selection(before, selected):
            raise _CellEditFailure('Selection changed while activating the table. Select the intended rows again.',
                                   {'code': 'selection_changed'})
    else:
        if not selected:
            if _guid_available(c, G.SELECT_ROW):
                current = _cell_step(tc_get_current_row(key, handle), 'The current row could not be read.')['row']
                if not current:
                    raise _CellEditFailure('No current row is available for deletion.', {'code': 'no_current_row'})
                _require_selected_identity(current)
                _cell_step(tc_select_row(key, handle), 'The current row could not be selected.')
            else:
                # No criteria: retain the current row, including when several rows have identical values.
                _cell_step(tc_goto_row(key, handle=handle), 'The current row could not be selected.')
            selected = _cell_step(tc_get_selected_rows(key, handle), 'Selection could not be checked.')['rows']
        if len(selected) != 1:
            raise _CellEditFailure('No single current row is available for deletion.', {'code': 'no_current_row'})
    _require_selected_identity(selected)
    return selected if scope == 'selected' else len(selected)

@_action('tc_table')
def tc_table_add_row(key: str, handle: str) -> dict:
    """Add a form-table row; fill its cells with set_cell_text."""
    c = _need()
    ok = True
    for guid in (G.ACTIVATE, G.ADD_ROW):
        for kind in ('action', 'commit'):
            r = c.send_cmd(guid, key, kind=kind, middle=b'', handle=handle)
            ok = ok and r['ok']
    return {'ok': ok, 'table': key}

# ======================= таблица/дерево: элементы ===========================
@_action('tc_table')
def tc_goto_next_item(key: str, handle: str) -> dict:
    """Move to the next item within the table."""
    if _key_class(key) != 'Table':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a table. For form navigation use '
                         'tc_form(action="goto_next_element") on the managed form.'}
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_NEXT_ITEM, key, kind=kind, middle=tc1c.RES_E2, handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'next_item'}

@_action('tc_table')
def tc_goto_previous_item(key: str, handle: str) -> dict:
    """Move to the previous item within the table."""
    if _key_class(key) != 'Table':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a table. For form navigation use '
                         'tc_form(action="goto_previous_element") on the managed form.'}
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_PREVIOUS_ITEM, key, kind=kind, middle=RS, handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'prev_item'}

@_action('tc_table')
def tc_go_one_level_up(key: str, handle: str, row_column: str = None, row_value=None,
                       column: str | int = None, fields: dict = None) -> dict:
    """Move up one tree level. Use current row, row_column+row_value, or fields={column:text}. Optional column
    reads before/after text; changed refers to that value.

    Details:
    row_column accepts a column name or title; fields is an alternative for several criteria."""
    c = _need()
    stamp=_table_details.transport_stamp(c)
    mid = tc1c.mk_tree_middle(RC, row_column, row_value, pairs=list((fields or {}).items()))
    ok = True
    for kind in ('action', 'commit'):
        if _table_details.transport_stamp(c)!=stamp:
            return dict(ok=False,code='connection_changed',error='The connection changed during the parent-row action.')
        ok = c.send_cmd(G.GO_ONE_LEVEL_UP, key, kind=kind, middle=mid, handle=handle,
                        pad=tc1c.tree_row_pad(row_column, pairs=list((fields or {}).items())))['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'level_up'}

@_action('tc_table')
def tc_go_one_level_down(key: str, handle: str, row_column: str = None, row_value=None,
                         column: str | int = None, fields: dict = None) -> dict:
    """Move down one tree level. Use current row, row_column+row_value, or fields={column:text}. Optional column
    reads before/after text; changed refers to that value.

    Details:
    row_column accepts a column name or title; fields is an alternative for several criteria."""
    c = _need()
    mid = tc1c.mk_tree_middle(RC, row_column, row_value, pairs=list((fields or {}).items()))
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GO_ONE_LEVEL_DOWN, key, kind=kind, middle=mid, handle=handle,
                        pad=tc1c.tree_row_pad(row_column, pairs=list((fields or {}).items())))['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'level_down'}

@_action('tc_table')
def tc_change_row(key: str, handle: str) -> dict:
    """Start editing the current row in the active column; activate that column first. edit_mode confirms entry.
    set_cell_text prepares editing automatically for text.

    Details:
    Needs an existing row outside edit mode. edit_mode=null means entry could not be checked."""
    c = _need()
    check = _guid_available(c, G.CURRENT_MODE_IS_EDIT)
    window = _window(c).get('key') if check else None
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CHANGE_ROW, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    result = {'ok': ok, 'target': key, 'action': 'change_row', 'edit_mode': None}
    if not ok:
        return result
    if not check:
        result['message'] = 'Editing requested; this platform cannot check the row edit mode.'
        return result
    try:
        if not window:
            raise _CellEditFailure('The active window could not be determined.')
        _cell_window(c, window)
        result['edit_mode'] = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
    except Exception:
        pass  # An accepted edit may open another window; do not act on the covered table.
    if result['edit_mode'] is not True:
        result.update(ok=False, command_accepted=True,
                      code='row_edit_refused' if result['edit_mode'] is False else 'edit_state_unavailable',
                      error='Row editing did not start.' if result['edit_mode'] is False
                            else 'The row edit mode could not be verified. Inspect the active window.',
                      suggested_action='get_current_item' if result['edit_mode'] is False else 'get_active_window')
        if result['edit_mode'] is False:
            result['message'] = 'Activate the intended column before change_row, or use set_cell_text for text input.'
    return result

@_action('tc_table')
def tc_switch_row_delete_mark(key: str, handle: str, confirm: bool = True) -> dict:
    """Toggle the current row’s deletion mark; defaults to answering Yes. confirm=false answers No.
    dialog_answered does not prove the mark; repeating can undo it.

    Details:
    In MCP, omit confirm for the default true, or pass a boolean; explicit null is refused. changed=null
    because the mark flag cannot be read."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.SWITCH_ROW_DELETE_MARK, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    # ответить на «Пометить на удаление?»; при confirm=None вопрос остаётся, как у copy_row и delete_rows
    answered, question = _answer_confirm_dialog(c, confirm, max_wait=5.0) if confirm is not None else (None, None)
    _state['window_key'] = None          # диалог мог остаться открытым — окно не то, что было
    result = {'ok': ok, 'target': key, 'confirmed': confirm, 'dialog_answered': answered}
    if _compatible_raw.get() and question:
        result['question'] = question
    return result

@_action('tc_table')
def tc_end_edit_row(key: str, handle: str, cancel: bool = False) -> dict:
    """Finish the current row edit. cancel=true discards the open edit; otherwise commits it."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        mid = b'\xe2' if cancel else RS
        ok = c.send_cmd(G.END_EDIT_ROW, key, kind=kind, middle=mid, handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key, 'action': 'end_edit_row'}

@_action('tc_table')
def tc_expand(key: str, handle: str, row_column: str = None, row_value=None, subordinates: bool = False, fields: dict = None) -> dict:
    """Expand a form group or table node. subordinates also expands child rows. Target a table row with
    row_column+row_value or fields={column:text}; default is current. For form groups, opened/changed are
    observed when available (form-group commands since 8.3.6, state since 8.3.16).

    Details:
    No expandable node is a valid result. An already expanded available group can return opened=true,
    changed=false. Readback must be enabled to observe opened and changed. Null means the state or transition
    could not be established."""
    c = _need()
    if _key_class(key) == 'Group':
        S = sys.modules[__name__]
        result = _minor_ui.native_pair(S,c,'expand',G.EXPAND_GROUP,key,handle,
                                       group_readback=_minor_ui.group_readback(S,c))
        return dict({'opened':None}, **result, action='expand')
    base = b'\xe2\xcb\x55' if subordinates else b'\xe1\xcb\x55'
    pairs = list((fields or {}).items())
    middle = tc1c.mk_tree_middle(base, row_column, row_value, pairs=pairs)
    ok = True
    # Для узла таблицы действие применяется только после завершающего кадра.
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.EXPAND_TABLE, key, kind=kind, middle=middle, handle=handle,
                        pad=tc1c.tree_row_pad(row_column, pairs=pairs))['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'expand'}

@_action('tc_table')
def tc_collapse(key: str, handle: str, row_column: str = None, row_value=None, fields: dict = None) -> dict:
    """Collapse a form group or table node. Target a table row with row_column+row_value or
    fields={column:text}; default is current. For form groups, opened/changed are observed when available
    (form-group commands since 8.3.6, state since 8.3.16).

    Details:
    No collapsible node is a valid result. An already collapsed available group can return opened=false,
    changed=false."""
    c = _need()
    if _key_class(key) == 'Group':
        S = sys.modules[__name__]
        result = _minor_ui.native_pair(S,c,'collapse',G.COLLAPSE_GROUP,key,handle,
                                       group_readback=_minor_ui.group_readback(S,c))
        return dict({'opened':None}, **result, action='collapse')
    pairs = list((fields or {}).items())
    mid = tc1c.mk_tree_middle(RC, row_column, row_value, pairs=pairs)
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.COLLAPSE_TABLE, key, kind=kind, middle=mid, handle=handle,
                        pad=tc1c.tree_row_pad(row_column, pairs=pairs))['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'collapse'}

@_action('tc_field')
def tc_get_current_page(key: str, handle: str) -> dict:
    """Get the current page of a page group. Use tc_activate to switch pages. A checked flag does not identify the active page."""
    c = _need()
    r = c.send_cmd(G.GET_CURRENT_PAGE, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'target': key, 'page': _coll(r, key)}

@_action('tc_field')
def tc_get_command_bar(key: str, handle: str) -> dict:
    """Get an element’s own command panel; use get_child_objects on it for buttons.

    Details:
    If absent, look for a separate command panel in the form. List-table buttons often live in a sibling
    group."""
    c = _need()
    r = c.send_cmd(G.GET_COMMAND_BAR, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'target': key, 'commandbar': _coll(r, key)}

# ===================== окно: навигация / команды / сообщения ================
_WINDOW_STARTUP_ERRORS = tc1c.WINDOW_STARTUP_ERRORS


def _navigation_window(c, *, startup_strict=False):
    if startup_strict and (until := getattr(c, '_window_retry_until', None)) is not None:
        token = tc1c.WINDOW_STARTUP_READ.set((c, until))
        try:
            return _navigation_window(c)
        finally:
            tc1c.WINDOW_STARTUP_READ.reset(token)
    window = _window(c)
    retry_until = getattr(c, '_window_retry_until', None)
    if retry_until is not None and window.get('platform_error') in _WINDOW_STARTUP_ERRORS:
        # One retry budget per attachment. Keep the ordinary timeout on the first read.
        c._window_retry_until = None
        previous = c._io_deadline
        deadline = min(previous, retry_until) if previous is not None else retry_until
        for delay in (0.1, 0.2, 0.4, 0.8, 1.0):
            if time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)
            if time.monotonic() >= deadline:
                break
            try:
                c._io_deadline = deadline
                reply = c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RC)
            except tc1c.CommandNotSentTimeout:
                if time.monotonic() < deadline:
                    raise
                break
            finally:
                c._io_deadline = previous
            window = _window_from_reply(c, reply)
            if window.get('platform_error') not in _WINDOW_STARTUP_ERRORS:
                break
    return window


def _winkey(c, key=None):
    if key is not None:
        if _key_class(key) not in ('MainFrame', 'SecondaryFrame', 'HomePage'):
            raise ValueError('A client application window is required.')
        _code_execution.guard(c, G.GET_ACTIVE_WINDOW, key)
        if _ref_live_object(c, key) is None:
            raise RuntimeError('The window is no longer available.')
        return key
    window = _navigation_window(c)
    if window.get('code') == 'active_window_read_failed':
        raise _ActionRefusal(window)
    k = window['key']
    if window.get('code') == 'no_active_work_window':
        # Application navigation belongs to the main window when only the helper is active.
        mains = [w for w in _read_open_windows(c) if w.get('class') == 'MainFrame'
                 and not _code_execution.protected(c, w.get('key'))]
        if len(mains) == 1:
            k = mains[0]['key']
            _code_execution.guard(c, G.GET_ACTIVE_WINDOW, k)
    if not k:
        raise RuntimeError('no active window')
    return k

@_action('tc_window')
def tc_goto_next_window(key: str = None, handle: str = None) -> dict:
    """Go to the next open window from the addressed main window (active if omitted). The client returns an error if navigation is unavailable."""
    c = _need()
    wk = _winkey(c, key); ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_NEXT_WINDOW, wk, kind=kind, middle=b'')['ok'] and ok
    _state['window_key'] = None          # активным стало ДРУГОЕ окно — кэш ключа недействителен
    return {'ok': ok, 'action': 'next_window'}

@_action('tc_window')
def tc_goto_previous_window(key: str = None, handle: str = None) -> dict:
    """Go to the previous open window from the addressed main window (active if omitted). The client returns an error if navigation is unavailable."""
    c = _need()
    wk = _winkey(c, key); ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_PREVIOUS_WINDOW, wk, kind=kind, middle=b'')['ok'] and ok
    _state['window_key'] = None
    return {'ok': ok, 'action': 'prev_window'}

@_action('tc_window')
def tc_goto_start_page(key: str = None, handle: str = None) -> dict:
    """Go to the start page from the addressed main window (active if omitted). The client returns an error if navigation is unavailable."""
    c = _need()
    wk = _winkey(c, key); ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_START_PAGE, wk, kind=kind, middle=b'')['ok'] and ok
    _state['window_key'] = None
    return {'ok': ok, 'action': 'start_page'}

@_action('tc_window')
def tc_close_window(key: str = None) -> dict:
    """Close the window at key, or the active window if omitted. Returns closed only after verifying that the
    window disappeared. If it remains open, returns window_not_closed and target; inspect the form or answer
    its dialog before retrying.

    Details:
    Also closes an active local print preview when key is omitted."""
    return _close_active_window(_need(), key=key)


def _read_open_windows(c, *, strict=False):
    r = c.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=CHILD_MIDDLE)
    if not r.get('ok'):
        raise RuntimeError('Could not read application windows.')
    _form_observation.record_structure(None, r['raw'])
    if strict:
        from _check_observation import WINDOW_CLASSES
        windows=_form_observation.decode_structure(r['raw'],None)
        for w in windows:
            try:
                tc1c.validate_address(w['key'],w.get('handle'))
            except ValueError as exc:
                raise _scenario_uilog.ScenarioError('window_state_unavailable','A window descriptor has an invalid address.') from exc
            if (w.get('class') not in WINDOW_CLASSES or not _WINDOW_KEY_RE.fullmatch(w['key']) or
                    _collection_parent(w['key'])):
                raise _scenario_uilog.ScenarioError('window_state_unavailable','The window collection includes an unrecognized descriptor.')
        return windows
    return tc1c.decode_collection(r['raw'], None)


def _recorded_close_key(c, node, *, strict=False):
    """Resolve a recorded explicit window without substituting the active window."""
    names = {'targetTitle': 'title', 'targetClass': 'class', 'targetUrl': 'url'}
    matches = [w for w in (_read_open_windows(c,strict=True) if strict else _read_open_windows(c))
               if all((w.get(field) or '') == node.get(attr, '') for attr, field in names.items())]
    if len(matches) != 1:
        raise _CellEditFailure('The recorded window is missing or ambiguous.',
                               {'code': 'window_unavailable'})
    return matches[0]['key']


def _close_active_window(c, send=None, native_only=False, key=None, confirm=None, *, strict=False, recorded=None):
    send = send or c.send_cmd
    if key is not None:
        if not _WINDOW_KEY_RE.fullmatch(key):
            return {'ok': False, 'code': 'invalid_window',
                    'error': 'Pass a window reference, not a form or field reference.'}
        _code_execution.guard(c, G.CLOSE, key)
        initial = _read_open_windows(c,strict=True) if strict else _read_open_windows(c)
        active = next((w for w in initial if w.get('key') == key), None)
        if active is None:
            return {'ok': False, 'code': 'window_unavailable', 'target': key,
                    'error': 'The window is no longer available.'}
    else:
        active = _window(c)
        initial = [active]
        if active.get('code') == 'no_active_work_window':
            raise _code_execution.Failure('service_form_protected',
                'Use the dedicated Testpilot processing tools to access this form.')
    wk = active['key']
    if native_only and not active.get('native'):
        return {'ok': False, 'error': 'the expected preview is not active; no window was closed'}
    if not wk:
        if recorded is not None:
            return dict(ok=False, code='active_window_unavailable',
                        error='Open the recorded work window before replaying this close.')
        native = _native_active_window(c) if active.get('native') else None
        if native:
            _scenario_draft_capture.before_external(c)
            isolated = _state.get('_isolated_process')
            if isolated is not None:
                try:
                    pid, created = _screenshots.resolve_process(c)
                    closed = isolated.call('close_window', dict(pid=pid, created=created, window=native)).get('closed', False)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    closed = False
            else:
                from _native_window import close_secondary_window
                closed = close_secondary_window(native)
            if closed and getattr(c, '_track', None) is not None:
                c._track.append((G.CLOSE, None, b'\xe2', 'action'))
            if closed:
                _scenario_draft_capture.confirm_external(c)
            return {'ok': closed, 'closed': native['title'] if closed else None, 'native': True,
                    **({} if closed else {'error': 'the preview did not close; check the active window'})}
        info = _unavailable_window()
        return {'ok': False, 'closed': None, 'error': info.pop('message'), **info}
    if strict:
        windows = _read_open_windows(c, strict=True)
        if not any(w.get('key') == wk and w.get('class') == active.get('class') for w in windows):
            return dict(ok=False,code='window_state_unavailable',error='The recorded active window could not be confirmed.')
        if recorded is not None:
            _scenario_replay.verify_close_context(recorded, active, windows)
    witness=_scenario_checks.capture_close(sys.modules[__name__],c,active,len(getattr(c,'_track',None) or []))
    try:
        for kind in ('action', 'commit'):
            track = getattr(c, '_track', None)
            start = len(track) if track is not None else 0
            r = send(G.CLOSE, wk, kind=kind, middle=b'')
            if (key is not None or _scenario_draft_capture.recorded_object(active.get('url'))) and kind == 'action' and track is not None:
                # Recording metadata only; the wire command still has an empty middle.
                attrs = {attr: active.get(field) or '' for attr, field in
                         (('targetTitle', 'title'), ('targetClass', 'class'), ('targetUrl', 'url'))}
                for i in range(start, len(track)):
                    if track[i][0] == G.CLOSE and track[i][3] == 'action':
                        track[i] = (G.CLOSE, wk, b'window:' + json.dumps(attrs).encode('utf-8'), 'action')
            if not r.get('ok'):
                return {'ok': False, 'code': r.get('code', 'close_refused'), 'target': wk, 'closed': None,
                        'error': r.get('error', 'The client refused to close the window.')}
    finally:
        _state['window_key'] = None
    _scenario_checks.accepted_close(sys.modules[__name__],c,witness)
    # Replay may contain an explicitly recorded answer to the close question.
    if confirm is not None:
        _answer_confirm_dialog(c, confirm=confirm)
    try:
        deadline = time.monotonic() + 1.0
        while True:
            with _form_observation.structure_evidence(None) as evidence:
                windows = _read_open_windows(c,strict=True) if strict else _read_open_windows(c)
            if not any(w.get('key') == wk for w in windows):
                # Keep the established close-window result. Expire retained
                # history only on a structurally confirmed window collection.
                _forget_closed_window(c, wk, contexts=bool(evidence and all(evidence)))
                _scenario_draft_capture.native_closed(sys.modules[__name__],c,active)
                return {'ok': True, 'closed': wk}
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    except (RuntimeError, OSError) as exc:
        _scenario_draft_capture.closing(sys.modules[__name__],c,initial,(),wk)
        return {'ok': False, 'code': 'close_unverified', 'target': wk, 'closed': None,
                'error': 'The close command was accepted, but its result could not be verified.',
                'verification_error': str(exc)}
    _scenario_draft_capture.closing(sys.modules[__name__],c,initial,windows,wk)
    return {'ok': False, 'code': 'window_not_closed', 'target': wk, 'closed': None,
            'error': 'The window is still open. Inspect the form or answer its dialog before retrying.'}

def _forget_closed_window(c, wk, *, contexts=True):
    writer = _state.get('rec_draft')
    if writer is not None:
        for key in list(writer.locators):
            if key == wk or key.startswith(wk+'.'):
                writer.locators.pop(key)
    if contexts:
        _snapshot_storage().drop_contexts(_state.get('_snapshot_owner'), wk)
    with _html_response._lock(c):
        _action_observation.drop_address(c, wk)
        store = vars(c).get('_html_context_store')
        if store is not None:
            store.drop_address(wk)
        _html_documents.drop_projections(c,wk)


@_action('tc_window')
def tc_convert_to_navigation_link(metadata: str, uuid: str) -> dict:
    """Convert a UUID (8-4-4-4-12 hex) and full metadata name, e.g. Catalog.Partners,
    into a native 1C object navigation_link. Offline, no connection or helper. The link encodes
    the identifier; existence is checked when opening the object."""
    return _navigation_links.to_link(metadata, uuid)


@_action('tc_window')
def tc_convert_from_navigation_link(navigation_link: str) -> dict:
    """Extract metadata and UUID from e1cib/data/...?... or an external e1c://...#e1cib/data/... link.
    Offline, no connection or helper. The result identifies the object, not a UI element address."""
    return _navigation_links.from_link(navigation_link)


@_action('tc_window')
def tc_execute_command(command: str) -> dict:
    """Open a navigation link, e.g. 'e1cib/list/Справочник.Контрагенты', 'e1cib/app/Обработка.Имя' or a URL
    returned by the command interface. For a button name or title, find it and use click.

    Details:
    Returns the resulting window; window_changed=false reuses the previous window description. An opened
    error window is a failure."""
    c = _need()
    if not isinstance(command, str) or not re.fullmatch(
            r'(?:e1cib/\S.*|(?:e1c|https?)://\S.*)', command.strip(), re.IGNORECASE) or any(
                ord(ch) < 32 for ch in command):
        return {'ok': False, 'code': 'invalid_navigation_link',
                'error': 'Pass a navigation link, not a button name or title.',
                'suggested_action': 'find_objects',
                'message': 'Find the button by name or title, then call click on its ref.'}
    command = command.strip()
    wk = _winkey(c); ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.EXECUTE_COMMAND, wk, kind=kind, middle=tc1c.mk_command(command))['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:break
    _state['window_key'] = None          # команда могла открыть/переключить окно
    result = {'ok': ok, 'command': command}
    if ok:
        try:
            window = _window(c)
            result['window'] = window
            if window.get('key'):
                title, form = _form_title(c, window['key'])
                if title is not None:
                    window['title'] = title
                if form:
                    window['form_name'] = form
                if form == 'ErrorWindow':
                    result.update(ok=False, code='navigation_failed',
                                  error='1C opened an error window instead of completing navigation.',
                                  suggested_action='find_objects',
                                  message='Read the fields of the returned error window for details.')
            else:
                result['verification'] = 'window_unavailable'
        except Exception:
            result['verification'] = 'window_unavailable'
    return result

@_action('tc_window')
def tc_open_file(filename: str, timeout: StrictFloat | StrictInt = 30) -> dict:
    """Open a document using an absolute path on the 1C client. Files use the test protocol; external EPF needs
    a verified local client and no queued dialog answers. Check opened and verification.

    Details:
    Document types include TXT, MXL, XLS, XLSX, ODS, PDF, PNG and local HTML. Documents can open over remote
    connections. confirmation_required contains the 1C question to answer explicitly. timeout accepts
    fractional seconds."""
    return _ui_operations.direct(sys.modules[__name__], 'open_file', locals())


@_action('tc_window')
def tc_answer_file_dialog(ref: str, filename: str = None, cancel: StrictBool = False,
                          timeout: StrictFloat | StrictInt = 30) -> dict:
    """Use the observed system file dialog's dialog.ref from client_busy. Choose one existing
    file by absolute filename, or pass cancel=true. Requires the local Windows or Linux/X11 desktop of that
    client.

    Details:
    Read selected/cancelled, dialog_closed and client_ready. Verify the effect of importing a selected file
    separately on the form."""
    return _ui_operations.direct(sys.modules[__name__], 'answer_file_dialog', locals())


@_action('tc_window')
def tc_get_command_interface(key: str = None, all_sections: bool = False,
                             section: str = None, search: str = None,
                             limit: int = 50, offset: int = 0,
                             refresh: bool = False, timeout: float = 120) -> dict:
    """Read the current command tree. all_sections=true scans sections by switching menus and attempts to
    restore them. Keep all_sections=true with section/search for cached commands. Open returned command
    URLs with execute_command.

    Details:
    Default scope is the main window; use a window address for another tree. A scan waits for stable
    windows/menu and stops on a window change. Inspect complete/restored and window_changes within
    scan_error/restoration_error; no section read returns ok=false. Incomplete scans stay cached; inspect the
    window before refresh=true. section accepts the returned identifier or exact title; search is a path
    substring. Pass next_offset as offset; limit=1..200 and 0<timeout<=3600 seconds. Catalogues are kept until
    disconnect, for up to 20 windows."""
    return _command_interface.get(sys.modules[__name__], _need(), key, all_sections,
                                  section, search, limit, offset, refresh, timeout)

@_action('tc_keyboard')
def tc_get_clipboard_text() -> dict:
    """Read Unicode text from the local client's Windows session or Linux X11 clipboard.
    Returns text=null when the clipboard has no text. Isolated desktops are supported.
    On Windows, desktops in the same window station share the clipboard."""
    import _clipboard
    return _clipboard.action(_need())


@_action('tc_keyboard')
def tc_set_clipboard_text(text: str) -> dict:
    """Replace text on the local Windows or Linux X11 clipboard, including the empty string.
    Accepts up to 1 MiB UTF-8. Isolated desktops are supported. On Windows, desktops
    in the same window station share the clipboard."""
    import _clipboard
    if not isinstance(text, str):
        return dict(ok=False, code='invalid_clipboard_text', error='Provide text to write to the clipboard.')
    return _clipboard.action(_need(), text=text)


@_action('tc_keyboard')
def tc_list_shortcuts(search: str = None, category: str = None, limit: int = 20, offset: int = 0) -> dict:
    """Browse standard 1C shortcuts offline (omit connection_id): search English/Russian descriptions or
    shortcut labels; category filters by a returned category. Page with limit=1..100 and pass next_offset as offset.

    Details:
    Each alternatives entry is a keys array for send_keys. Context/focus matters; the catalogue contains
    standard managed-application PC shortcuts; availability depends on the platform version and
    configuration."""
    from _keyboard_shortcuts import catalogue
    return catalogue(search, category, limit, offset)


@_action('tc_keyboard')
def tc_send_keys(keys: list[str], key: str = None, handle: str = None) -> dict:
    """Send one chord like ["CTRL","SHIFT","BACKQUOTE"] to the local active control or an addressed
    window/form/input/table. Focusing a target can finish input or switch pages. Local Windows/Linux
    X11/macOS; on macOS CTRL sends Command.

    Details:
    Addressed delivery checks the window and then focus for an input/table. Table columns require separate
    activation. keys accepts CTRL/SHIFT/ALT modifiers and one primary keystroke (letters, digits, F1..F12,
    named arrows, INSERT/DELETE etc.). See list_shortcuts for names. On shared Windows/Linux desktops 1C must
    have focus. macOS needs Accessibility, ALT sends Option, and INSERT is unavailable. Focus stays on the
    addressed target. Keys may edit data, open dialogs or close windows. Verify the resulting state after
    delivery. Use input_text for text."""
    import _keyboard
    try:
        chord = _keyboard.combination(keys)
        c = _need()
        if key is not None:
            # Check before activating even the owning window: a focus change can
            # otherwise discard the evidence of a lost editing buffer.
            error = _check_pending_text_input(c)
            if error:
                return error
        wk = (_keyboard.activate_target(sys.modules[__name__], c, key, handle)
              if key is not None else _winkey(c))
        _keyboard.send_shortcut(sys.modules[__name__], c, wk, chord)
        if _state.get('rec_active') and _state.get('rec_mode')=='synth' and c._track is not None:
            losses=_state.setdefault('rec_known_losses',[])
            if 'send_keys' not in losses:losses.append('send_keys')
        return dict(ok=True, sent=True, keys=list(chord))
    except _keyboard.KeyboardError as exc:
        return dict(ok=False, code=exc.code, error=str(exc), **exc.details)
    finally:
        _state['window_key'] = None


@_action('tc_window')
def tc_get_user_message_texts(key: str = None, handle: str = None, open_if_closed: bool = True,
                              wait: StrictFloat = 0.0) -> dict:
    """Read window messages. open_if_closed=false is passive; wait accepts fractional seconds and polls before
    opening. Default can temporarily open a closed local panel and restore it. Remote clients require an open
    panel.

    Details:
    The temporary shortcut needs an active window and foreground on a shared desktop. wait is 0..60; a
    readable panel returns at once. A passive read of a closed panel returns user_messages_unavailable.
    Messages can be late or from earlier actions, and persist after closing. A restore failure retains texts
    with ok=false and panel_restored=false."""
    if type(wait) not in (int, float) or not 0 <= wait <= 60:
        return dict(ok=False, code='invalid_argument', error='wait must be a number from 0 to 60 seconds.')
    scope = tc1c.UI_COMPOSITION.get()
    if scope is not None and (scope.step_action!='get_user_message_texts' or scope.step_args.get('open_if_closed') is not True):
        open_if_closed = False
    c = _need()
    wk = _winkey(c, key)
    return _user_messages.panel(sys.modules[__name__], c, wk, open_if_closed=open_if_closed, wait=wait)


@_action('tc_window')
def tc_open_user_messages_panel(key: str = None, handle: str = None) -> dict:
    """Open key's user-message panel (active window if omitted); an open panel is left open.
    Uses Ctrl+Shift+Z: requires a local client and the addressed window active, foreground
    on a shared Windows/Linux desktop. macOS needs Accessibility permission.
    Remote/inaccessible clients return a refusal. Returns opened and panel_open."""
    c = _need()
    return _user_messages.panel(sys.modules[__name__], c, _winkey(c, key), keep_open=True)


def _user_messages_result(r):
    messages = tc1c.decode_user_messages(r['raw']) if r.get('ok') else None
    if messages is None:
        return dict(ok=False, messages=None, code='user_messages_unavailable',
                    message='The message list could not be read; this does not establish that it is empty.')
    return dict(ok=True, messages=messages)


@_action('tc_window')
def tc_choose_user_message(text: str, key: str = None, handle: str = None) -> dict:
    """Click the first user message matching text in the addressed window (active if omitted); * and ? are wildcards.
    Use get_user_message_texts to read the available messages first."""
    c = _need()
    wk = _winkey(c, key)
    middle = tc1c.mk_command(text)
    mark = _native_composite_begin(c, 'choose_user_message')
    try:
        for kind in ('action', 'commit'):
            r = c.send_cmd(G.CHOOSE_USER_MESSAGE, wk, kind=kind, middle=middle)
            if not r['ok']:
                return {'ok': False}
    finally:
        if mark is not None:
            _native_composite_end(c, mark, 'choose_user_message')
    _state['window_key'] = None
    return {'ok': True}

@_action('tc_window')
def tc_answer_dialog(confirm: bool = None, timeout: int | float = 5,
                     button_name: str = None, button_title: str = None,
                     expected_question: _checks.M.TextExpectation = None, optional: StrictBool = None,
                     key: str = None, handle: str = None) -> dict:
    """Answer a standard dialog with button_name, exact button_title, or confirm. Use expected_question and
    optionally a window address to verify the intended dialog and its closing. A confirm-only call uses
    the legacy response without closing verification.

    Details:
    button_name can be Button2; confirm maps to Button0/1. expected_question is an exact string or text
    expectation. optional=true permits confirmed absence. Returns the actual button caption. Decimal timeout
    bounds the operation; 0 checks once. Legacy confirm-only uses default true and the old Yes/No result."""
    options = locals().copy()
    if _ui_operations.enhanced('answer_dialog', options):
        return _ui_operations.direct(sys.modules[__name__], 'answer_dialog',
                                     {k:v for k,v in options.items() if v is not None})
    c = _need()
    ans, question = _answer_confirm_dialog(c, True if confirm is None else confirm, max_wait=max(timeout, 0))
    return {'ok': True, 'answered': ans, 'question': question}


@_action('tc_window')
def tc_close_windows(windows: list[dict] = None, exclude: list[dict] = None,
                     on_modified: typing.Literal['stop','discard'] = 'stop',
                     on_pending_input: typing.Literal['stop','cancel'] = 'stop',
                     answer_save_dialogs: StrictBool = False, timeout: float = 60) -> dict:
    """Close specified working windows or all, with optional exclude. Keep main/service windows. Default stops
    at modified forms or pending edits. on_modified="discard" permits closing a modified form;
    on_pending_input="cancel" cancels its pending edit. answer_save_dialogs=true needs on_modified="discard"
    and permits a standard No answer.

    Details:
    windows/exclude are arrays of window addresses. Omit windows for all, [] for none.
    answer_save_dialogs=true requires discard and authorizes one No per window only at an immediately
    observed standard save prompt. Other dialogs stop the operation. Returns confirmed closed and remaining
    windows; a dialog response does not establish database outcome or its causal owner."""
    return _ui_operations.direct(sys.modules[__name__], 'close_windows', locals())


@_action('tc_window')
def tc_close_function_panel(key: str = None, timeout: float = 5, keyboard_fallback: StrictBool = False) -> dict:
    """Close the transient section functions menu, not the persistent panel. Address MainFrame or omit for the
    only main window. Verifies the menu disappears without other window changes.

    Details:
    Empty open menus may require keyboard_fallback=true for one local Escape with a confirmed clean editor.
    No action if already closed; never toggles another section to guess."""
    return _ui_operations.direct(sys.modules[__name__], 'close_function_panel', locals())

@_action('tc_window')
def tc_close_user_messages_panel(key: str = None, handle: str = None) -> dict:
    """Close the addressed window's user-messages panel (active if omitted). This hides the panel;
    previous messages can reappear when it is reopened. It does not clear message history."""
    c = _need()
    wk = _winkey(c, key); ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CLOSE_USER_MESSAGES_PANEL, wk, kind=kind, middle=b'')['ok'] and ok
    return {'ok': ok}

@_action('tc_form')
def tc_goto_next_element(key: str, handle: str) -> dict:
    """Move focus to the next element in the managed form's tab order. key/handle: the form
    (ManagedForm). This can finish the current field's pending input; read the field's data
    presentation to verify acceptance. Reference fields may still require choosing a value."""
    if _key_class(key) != 'ManagedForm':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a managed form. Address the form containing the element.'}
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.FORM_GOTO_NEXT_ITEM, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'next_element'}

@_action('tc_form')
def tc_goto_previous_element(key: str, handle: str) -> dict:
    """Move focus to the previous element in the managed form's tab order. key/handle: the form
    (ManagedForm). This can finish the current field's pending input; read the field's data
    presentation to verify acceptance."""
    if _key_class(key) != 'ManagedForm':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a managed form. Address the form containing the element.'}
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.FORM_GOTO_PREVIOUS_ITEM, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'previous_element'}

@_action('tc_form')
def tc_get_current_element(key: str, handle: str, details: StrictBool = False,
                           include_row: StrictBool = False) -> dict:
    """Read the focused element of the ManagedForm. details=true reads its editor/column/area; include_row=true
    adds the current table row without moving it.

    Details:
    Returns item addresses or no item after focus leaves the form’s fields. Displayed text, data presentation
    and edit_text can differ. complete=false marks unavailable details; row_complete is row coverage. This is
    a read, not an activation."""
    if bad := _element_observation.public_error('get_current_element', locals()):
        return bad
    if _key_class(key) != 'ManagedForm':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a managed form. Address the form containing the element.'}
    c = _need()
    if details or include_row:
        from _element_focus import read_focus
        return read_focus(sys.modules[__name__], c, key, handle, include_row=bool(include_row))
    r = c.send_cmd(G.FORM_GET_CURRENT_ITEM, key, kind='read', middle=RC, handle=handle)
    items = _coll(r, key)
    result = {'ok': r['ok'], 'item': items}
    if not items:
        result['current_status'] = 'none' if r.get('ok') and tc1c.empty_current_form_item(r['raw']) else 'unavailable'
    return result

@_action('tc_form')
def tc_find_default_button(key: str, handle: str) -> dict:
    """Find the form's default button. key is the form's key."""
    c = _need()
    r = c.send_cmd(G.FIND_DEFAULT_BUTTON, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'button': _coll(r, key)}

@_action('tc_form')
def tc_execute_choice_from_list(key: str, index: int | str, handle: str) -> dict:
    """Pick an item from a modal choice list by 0-based index or display text. Not a field's
    drop-down (use tc_choose_from_drop_list). key/handle: the form (ManagedForm), not a field."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.EXECUTE_CHOICE_FROM_LIST, key, kind=kind, middle=tc1c.mk_choice(index), handle=handle)['ok'] and ok
    _state['window_key'] = None          # модальный выбор закрылся — активное окно другое
    return {'ok': ok, 'target': key, 'index': index}

@_action('tc_form')
def tc_execute_choice_from_menu(key: str, index: int | str, handle: str) -> dict:
    """Run a context-menu command by exact path index="Print\\nDocuments\\nInvoice" on the owner or menu root. For
    a native open menu on a form or spreadsheet, use display text or a 0-based index.

    Details:
    Resolves the whole context-menu path and clicks its last button once, without walking and opening each
    submenu. A popup that was already open may stay open. Native spreadsheet selection requires 8.3.25+.
    Repeat for each native submenu item; multiline text retains native meaning on those receivers."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.EXECUTE_CHOICE_FROM_MENU, key, kind=kind, middle=tc1c.mk_choice(index), handle=handle)['ok'] and ok
    _state['window_key'] = None          # модальный выбор закрылся — активное окно другое
    return {'ok': ok, 'target': key, 'index': index}

# ===================== гиперссылки / порядок / варианты =====================
@_action('tc_doc')
def tc_get_external_opens(cursor: str = None) -> dict:
    """Read external opens from a Linux client with observation enabled or from an isolated Windows client.
    Continue with next_cursor. An empty list cannot rule out navigation."""
    return _external_open_events(_need(), cursor)


def _external_open_events(client, cursor, *, before_click=False, after_click=False, bounded=False):
    isolated = vars(client).get('_isolated_process')
    observer = vars(client).get('_desktop_opens')
    if isolated is None and observer is None:
        return dict(ok=True, observer_available=False)
    if cursor is not None and len(cursor) > 64:
        return dict(ok=False, code='invalid_cursor', error='Use next_cursor from get_external_opens.')
    try:
        request = dict(cursor=cursor)
        deadline = getattr(client, '_io_deadline', None)
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left < .25:
            return dict(ok=False, observer_available=False, code='observer_timeout',
                        error='No time remains to read external openings.')
        if observer is not None:
            return observer.read(cursor)
        if sys.platform == 'win32' and (before_click or after_click):
            wait = .75 if left is None else min(.75, left)
            request.update(wait=wait, before_click=before_click)
        if (bounded or sys.platform == 'linux') and left is not None:
            return isolated.call('external_opens', request, timeout=min(10., left))
        return isolated.call('external_opens', request)
    except TimeoutError:
        return dict(ok=False, observer_available=False, code='observer_timeout', error='Reading external openings timed out.')
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return dict(ok=False, observer_available=False, code='observer_unavailable', error='The isolated desktop is unavailable.')


@_action('tc_doc')
def tc_click_html_hyperlink(key: str, index: int | str, handle: str, observe_external: bool = False) -> dict:
    """Click an HTML link by index. The platform may click the first link even for another valid index.
    Verify the resulting navigation."""
    c = _need()
    before = _external_open_events(c, None, before_click=True) if observe_external else {}
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CLICK_HTML_DOC_HYPERLINK, key, kind=kind, middle=tc1c.mk_choice(index), handle=handle)['ok'] and ok
    _state['window_key'] = None          # переход по ссылке мог сменить активное окно
    result = {'ok': ok, 'target': key, 'index': index}
    if observe_external:
        if before.get('observer_available'):
            result['external_opens'] = _external_open_events(c, before['next_cursor'], after_click=ok)
        else:
            result['external_opens'] = before
    return result

@_action('tc_doc')
def tc_click_formatted_doc_hyperlink(key: str, index: int | str, handle: str) -> dict:
    """Click a hyperlink in a formatted-document field by 0-based index (or by its text).

    Details:
    On a document without links the platform answers the same and puts up its own error window, and
    tc_doc(action="get_formatted_string_hyperlinks") cannot be used to check first: for a formatted DOCUMENT
    it answers with an empty list even when the document does have a link (it lists links only for a
    formatted-string label). Judge by what the click was supposed to do."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CLICK_FORMATTED_DOC_HYPERLINK, key, kind=kind, middle=tc1c.mk_choice(index), handle=handle)['ok'] and ok
    _state['window_key'] = None          # переход по ссылке мог сменить активное окно
    return {'ok': ok, 'target': key, 'index': index}

@_action('tc_doc')
def tc_click_formatted_string_hyperlink(key: str, index: int | str, handle: str) -> dict:
    """Click a hyperlink in a formatted string by 0-based index (or by its text). key/handle may
    be a label field or a form decoration bearing the formatted string."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CLICK_FORMATTED_STRING_HYPERLINK, key, kind=kind, middle=tc1c.mk_choice(index), handle=handle)['ok'] and ok
    _state['window_key'] = None          # переход по ссылке мог сменить активное окно
    return {'ok': ok, 'target': key, 'index': index}

@_action('tc_doc')
def tc_get_formatted_string_hyperlinks(key: str, handle: str) -> dict:
    """Get a formatted string's hyperlink presentations."""
    c = _need()
    r = c.send_cmd(G.GET_FORMATTED_STRING_HYPERLINKS, key, kind='read818', middle=CHOICE_READ, handle=handle)
    vals = _vals(r)
    return _doc_read(c, key, handle, {'ok': r['ok'], 'target': key, 'hyperlinks': vals},
                     not vals)

@_action('tc_table')
def tc_set_order(key: str, column: str | int, handle: str) -> dict:
    """Sort by displayed column title. Calling again for the same column reverses order. Check the first row to
    determine direction."""
    c = _need()
    # тип параметра общий на всю группу: число сюда доходит, но сортировка адресует колонку
    # заголовком — отказываем внятно, а не питоновской ошибкой из сборщика кадра
    if _is_index(column):
        return {'ok': False, 'target': key, 'error': _COLUMN_BY_TITLE}
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.SET_ORDER, key, kind=kind, middle=tc1c.mk_order(column), handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'column': column}

@_action('tc_field')
def tc_goto_value(key: str, percent: int, handle: str) -> dict:
    """Move a TRACK BAR to a value in PERCENT (0..100).

    Details:
    This is a track bar method: on any other kind of field the command is accepted and nothing moves, and the
    answer then carries `applicable: false`. A spinner is stepped with increase_value/decrease_value instead.
    Returns changed/value_before/value_after."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_VALUE, key, kind=kind, middle=tc1c.mk_goto_value(percent), handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'percent': percent}

@_action('tc_field')
def tc_select_option(key: str, value: str | int, handle: str) -> dict:
    """Pick a radio-button option by its display text or by its 0-based index."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        r = c.send_cmd(G.SELECT_OPTION, key, kind=kind, middle=tc1c.mk_choice(value), handle=handle)
        ok = ok and r['ok']
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key, 'value': value}

# ===================== табличный документ: области ==========================
@_action('tc_doc')
def tc_set_current_area(key: str, address: str, handle: str) -> dict:
    """Set the current area of a spreadsheet-document field (e.g. 'R1C1')."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.SET_CURRENT_AREA, key, kind=kind, middle=tc1c.mk_command(address), handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'area': address}

@_action('tc_doc')
def tc_get_current_area_address(key: str, handle: str) -> dict:
    """Get the address of the current spreadsheet-document area."""
    c = _need()
    r = c.send_cmd(G.GET_CURRENT_AREA_ADDRESS, key, kind='read', middle=RS, handle=handle)
    vals = _vals(r)
    address = vals[-1] if vals else None
    return _doc_read(c, key, handle, {'ok': r['ok'], 'address': address}, address is None)

@_action('tc_doc')
def tc_get_current_area_text(key: str, handle: str, area: str = None) -> dict:
    """Read one spreadsheet area’s text (legacy from before 8.3.6). Omit area for the current one."""
    return _area_text_read(_need(), G.GET_CURRENT_AREA_TEXT, key, handle, area)

@_action('tc_doc')
def tc_get_area_text(key: str, handle: str, area: str = None) -> dict:
    """Get the text of ONE spreadsheet-document area; omit area to read the current one.
    tc_doc(action="get_current_area_text") is the older form of this same call and answers
    identically; prefer this one."""
    return _area_text_read(_need(), G.GET_AREA_TEXT, key, handle, area)

@_action('tc_doc')
def tc_get_current_area_field(key: str, handle: str) -> dict:
    """Get the field of the current spreadsheet-document area."""
    c = _need()
    r = c.send_cmd(G.GET_CURRENT_AREA_FIELD, key, kind='read', middle=RC, handle=handle)
    field = _coll(r, key)
    return _doc_read(c, key, handle, {'ok': r['ok'], 'field': field}, not field)

@_action('tc_doc')
def tc_begin_edit_current_area(key: str, handle: str) -> dict:
    """Start editing the current spreadsheet area; follow with input_text and end_edit_current_area.
    In view mode this can instead open a drill-down menu, object or field chooser.
    A menu may leave the active window unchanged."""
    c = _need()
    before = _area_action_window(c)
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.BEGIN_EDIT_CURRENT_AREA, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return _area_edit_started(c, key, handle, before, ok)


def _area_edit_started(c, key, handle, before, ok):
    """Keep the same cell-edit state for direct actions and recorded replay."""
    result = {'ok': ok, 'target': key}
    if ok:
        after = _area_action_window(c)
        changed = before != after if before and after else None
        result['window_changed'] = changed
        mode = None
        if changed is False and _guid_available(c, G.CURRENT_MODE_IS_EDIT_FIELD):
            try:
                mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT_FIELD, key, handle)
            except Exception:
                pass
        result['edit_mode'] = mode
        pending = getattr(c, '_pending_area_edits', set())
        if mode is not False and changed is not True:
            pending.add(key)
        else:
            pending.discard(key)
        c._pending_area_edits = pending
        if changed is True:
            result.update(suggested_action='get_active_window',
                          message='The action changed the active window. Inspect it to continue.')
        elif mode is False:
            result.update(suggested_action='execute_choice_from_menu',
                          message='Cell editing did not start. If this area opens a drill-down menu, use execute_choice_from_menu on this field.')
    return result


def _area_action_window(c):
    if not _guid_available(c, G.GET_ACTIVE_WINDOW):
        return None
    try:
        return _window(c).get('key')
    except Exception:
        return None

def _clear_pending_area_edit(c, key):
    getattr(c, '_pending_area_edits', set()).discard(key)
    if getattr(c, '_pending_text_input', None) == key:
        _batches.clear_pending(c)


@_action('tc_doc')
def tc_end_edit_current_area(key: str, handle: str, cancel: bool = False) -> dict:
    """Finish editing the current spreadsheet-document area. Set cancel to discard the edit instead of
    committing it.

    Details:
    Returns the cell address and its text before/after finishing; changed compares those values, including
    when an edit is cancelled."""
    c = _need()
    ok = True
    # ОтменаРедактирования: маркер e2(Истина)/e1(Ложь) в ОБОИХ кадрах пары
    mid = CANCEL_EDIT_MID if cancel else RS
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.END_EDIT_CURRENT_AREA, key, kind=kind, middle=mid, handle=handle)['ok'] and ok
    if ok:
        _clear_pending_area_edit(c, key)
        _scenario_draft_capture.input_finished(c,key)
    return {'ok': ok, 'target': key, 'cancelled': bool(cancel)}

@_action('tc_doc')
def tc_included_in_merged_area(key: str, address: str, handle: str) -> dict:
    """Return the merged range containing address (e.g. "R1C1") or null. Use get_current_area_address to obtain the current cell.

    Details:
    Null can also mean the cell does not exist. The checker validates address syntax (cell, range, name,
    intersection); existence is determined by the document."""
    c = _need()
    if not _area_form_ok(address):
        return {'ok': False, 'target': key, 'address': address,
                'error': 'this is not an area address: pass a cell (R5C1), a range (R1C1:R1C3), '
                         'an area NAME, or an intersection of two names (Header | Total)'}
    merged, ok = _merged_area(c, key, handle, address)
    return _doc_read(c, key, handle, {'ok': ok, 'merged_area': merged}, merged is None)

@_action('tc_doc')
def tc_text_within_area_bounds(key: str, handle: str, area: str = None) -> dict:
    """Whether the text in a spreadsheet-document area fits within its bounds (True) or is
    clipped to '#####' (False). Pass area (e.g. 'R1C1'); omit to check the current cell."""
    c = _need()
    mid = tc1c.mk_area(area) if area else b'\xe1\x81'
    r = c.send_cmd(G.TEXT_WITHIN_AREA_BOUNDS, key, kind='read', middle=mid, handle=handle)
    # В этом методе маркер перед эпилогом — 82/81 (аналог скалярных e2/e1).
    raw = _body(r)
    end = tc1c.result_end(raw)
    b = raw[end - 1] if end > 0 else None
    fits = True if b in (0x82, 0xe2) else (False if b in (0x81, 0xe1) else None)
    return _doc_read(c, key, handle, {'ok': r['ok'], 'fits': fits}, fits is None)

_RANGE_REFUSAL = ('ranges are not supported: the method returns the text of a single area. '
                  'Read the cells one by one (R1C1, R1C2, …).')

def _guid_available(c, guid):
    """Знает ли подключённый клиент этот метод. Неизвестный GUID старый клиент не отвечает,
    и вызов висит до таймаута сокета, поэтому внутренние команды сверяются с той же таблицей
    версий, что и инструменты."""
    minv = GUID_MIN_VERSION.get(guid)
    cur = _conn_ver(c)
    return not (minv and _vt(cur) and _vt(minv) and _vt(cur) < _vt(minv))

_AREA_FORMS = (
    # координата и диапазон: R<число>C<число>[:R<число>C<число>]
    r'^R\d+C\d+(:R\d+C\d+)?$',
    # имя области: как идентификатор 1С (буквы/цифры/подчёркивание, не с цифры)
    r'^[^\W\d]\w*$',
)

def _area_form_ok(area):
    """Является ли строка ХОТЬ ОДНОЙ из форм адреса: координата, диапазон, имя области или
    пересечение имён («А | Б»). Существование области здесь не проверяется и проверено быть не
    может: имя может быть любым идентификатором, а наличие ячейки зависит от документа."""
    import re as _re
    if not isinstance(area, str) or not area.strip():
        return False
    parts = [p.strip() for p in area.split('|')]
    if any(not p for p in parts):
        return False
    return all(any(_re.match(f, p, _re.UNICODE) for f in _AREA_FORMS) for p in parts)

def _range_refused(key, area):
    return {'ok': False, 'target': key, 'area': area, 'error': _RANGE_REFUSAL}

def _merged_area(c, key, handle, address):
    """Адрес объединённой области, содержащей ячейку, либо None. Ответ несёт ЭХО переданного
    адреса — снимаем его, иначе одиночная ячейка выглядела бы объединённой областью."""
    r = c.send_cmd(G.INCLUDED_IN_MERGED_AREA, key, kind='read',
                   middle=tc1c.mk_area(address), handle=handle)
    text = tc1c.decode_area_text(_body(r), address)
    if text is not None:
        return text, r['ok']
    vals = _vals(r)
    if vals and vals[0] == address:
        vals = vals[1:]  # Remove only the argument echo, even when the result is identical.
    return (vals[-1] if vals else None), r['ok']

def _area_text_read(c, guid, key, handle, area):
    """Текст ОДНОЙ области. Общий для обоих чтений: это один метод платформы, и расхождение
    между ними было бы дефектом само по себе. Клиент передаётся уже полученным — версию
    инструмента проверяет `_need` в самом инструменте, а вызов её отсюда молча отключил бы её.

    Диапазон адресуется только когда он и есть ОДНА область (объединённая). Порядок здесь
    существенный: уточняющая команда `ВходитВОбъединённуюОбласть` отправляется лишь после того,
    как обычное чтение вернуло содержательный ответ, то есть получатель уже доказал, что ведёт
    себя как табличный документ. На пустом ответе она не отправляется вовсе."""
    rng = bool(area) and ':' in area
    if rng and not _guid_available(c, G.INCLUDED_IN_MERGED_AREA):
        return _range_refused(key, area)          # старый клиент: прежний отказ, без команд
    mid = tc1c.mk_area(area) if area else b'\xe1\x81'
    r = c.send_cmd(guid, key, kind='read', middle=mid, handle=handle)
    text = _area_value(_body(r), area, guid)
    if not rng:
        result = _doc_read(c, key, handle, {'ok': r['ok'], 'text': text}, text is None)
        if 'text' in result:
            return _unavailable_read(result, 'text', suggested_action='read_document',
                                     message='No cell text is available; this does not establish that the area is empty. '
                                             'Use read_document to locate readable cells.')
        return result
    if text is None:
        return _doc_read(c, key, handle, _range_refused(key, area), True)
    merged, _ok = _merged_area(c, key, handle, area.split(':')[0])
    same = merged and merged.replace(' ', '').upper() == area.replace(' ', '').upper()
    return {'ok': r['ok'], 'text': text} if same else _range_refused(key, area)

def _scalar_text_only_tail(r, cmd):
    """Только компактная форма хвоста (обычный разбор уже сделан вызывающим)."""
    return _tail_char(r['raw'], cmd) if r.get('ok') else None

def _area_value(raw, area, cmd):
    """Текст области: в ответе рядом с ним лежит ЭХО переданного адреса — снимаем только его
    (хвостовое), иначе теряется значение, совпадающее с адресом области. Если после снятия эха
    строк не осталось, значение может лежать компактной формой «один байт» (так приходят
    односимвольные значения ячеек)."""
    recognized, text = tc1c.decode_area_text_result(raw, area)
    if recognized:
        return text
    vals = tc1c.clean_strings(raw, 1)
    if area and vals and vals[-1] == area:
        vals = vals[:-1]
    if vals:
        return vals[-1]
    return _tail_char(raw, cmd)

def _area_size(raw, values):
    """Размер: компактное значение e1..ea либо eb/ed/ef + 1/2/4 байта числа."""
    end = tc1c.result_end(raw)
    pos = tc1c._reply_status_offset(raw)
    if pos is not None:
        if not raw.startswith(b'\x81\x81\x81', pos) or end < pos:
            return None
        pos += 3
        for tag, width in ((0xeb, 1), (0xed, 2), (0xef, 4)):
            if pos + 1 + width == end and raw[pos] == tag:
                return int.from_bytes(raw[pos + 1:end], 'little', signed=width == 4)
        if pos + 1 == end and 0xe1 <= raw[pos] <= 0xea:
            return raw[pos] - 0xe1
        return None
    ints = [v for k, v in values if k == 'int']
    return ints[-1] if ints else None

@_action('tc_doc')
def tc_get_doc_area_horizontal_size(key: str, handle: str) -> dict:
    """Get the horizontal size (max column number holding data) of a spreadsheet-document."""
    c = _need()
    r = c.send_cmd(G.GET_DOC_AREA_HORIZONTAL_SIZE, key, kind='read', middle=RS, handle=handle)
    size = _area_size(r['raw'], r['values']) if r.get('ok') else None
    return _doc_read(c, key, handle, {'ok': r['ok'], 'size': size}, not size)

# ===================== состояние / просмотр-статус ==========================
@_action('tc_field')
def tc_get_state_presentation(key: str, handle: str, structured: bool = False) -> dict:
    """Read a field's state text. structured=true on a spreadsheet returns visible, text,
    additional_show_mode (none/obsolete), picture_ref (library GUID or null), and
    state_status=present/absent/unavailable. Absence alone does not prove a report is ready."""
    if type(structured) is not bool:
        return dict(ok=False, code='invalid_arguments', error='structured must be a boolean.')
    if structured:
        c, error = _need_ver(TOOL_MIN_VERSION['tc_get_state_presentation'])
        if error: return error
        def unavailable(message, code='state_unavailable', **details):
            return dict(ok=False, code=code, error=message, state_status='unavailable', presentation=None, **details)
        try:
            obj = _ref_live_object(c, key)
            if not obj or not handle or (obj.get('handle') or '').lower() != handle.lower():
                return unavailable('The spreadsheet field is no longer available.', 'ref_unavailable')
            if obj.get('type') != 'SpreadsheetDocumentField' or obj.get('class') != 'EditField':
                return unavailable('Address a spreadsheet-document field.', 'unsupported_element_type')
            _code_execution.guard(c, G.GET_STATE_PRESENTATION, key)
            r = c.send_cmd(G.GET_STATE_PRESENTATION, key, kind='read', middle=RS, handle=handle)
            if not r.get('ok'):
                return unavailable('The state presentation could not be read.')
            value = tc1c.decode_state_presentation(r['raw'], expected_receiver=key)
            return dict(ok=True, state_status='absent' if value is None else 'present', presentation=value)
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            if isinstance(exc, tc1c.OperationError):
                details = exc.result()
                return {**details, 'state_status': 'unavailable', 'presentation': None}
            return unavailable(str(exc) or 'The StatePresentation object could not be decoded.')
    return _get_state_presentation(key, handle)


def _get_state_presentation(key, handle, *, structured=False):
    c, error = _need_ver(TOOL_MIN_VERSION['tc_get_state_presentation'])
    if error: return error
    _code_execution.guard(c, G.GET_STATE_PRESENTATION, key)
    r = c.send_cmd(G.GET_STATE_PRESENTATION, key, kind='read', middle=RS, handle=handle)
    if structured:
        pos = tc1c._reply_status_offset(r['raw'])
        end = tc1c.result_end(r['raw'])
        if r.get('ok') and pos is not None and r['raw'][pos:end] == b'\x81\x81\x81\xe1':
            return {'ok': True, 'presentation': None}
        return {'ok': False, 'code': 'state_unavailable',
                'error': 'The StatePresentation object could not be decoded.'}
    vals = _vals(r)
    text = vals[-1] if vals else None
    return _unavailable_read({'ok': r['ok'], 'presentation': text}, 'presentation',
                             message='The state presentation could not be read; no conclusion about the field state is available.')

@_action('tc_field')
def tc_current_check(key: str, handle: str) -> dict:
    """Read whether a form button is pressed or marked. For a checkbox read get_text; for a page use
    get_current_page.

    Details:
    Other types, including a checkbox field, page or table, report false as a non-applicable operation."""
    c = _need()
    r = c.send_cmd(G.CURRENT_CHECK, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'checked': _scalar(r, _bool_from_resp)}

@_action('tc_field')
def tc_current_mode_is_edit(key: str, handle: str) -> dict:
    """Whether a table row or spreadsheet-document field is currently in edit mode."""
    c = _need()
    cls = _key_class(key)
    if cls == 'Table':
        guid = G.CURRENT_MODE_IS_EDIT
    elif cls == 'EditField' and _kind_of(c, key) == 'SpreadsheetDocumentField':
        guid = G.CURRENT_MODE_IS_EDIT_FIELD
    else:
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'Edit mode can be read for a table row or spreadsheet-document field.'}
    r = c.send_cmd(guid, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'edit_mode': _scalar(r, _bool_from_resp)}

@_action('tc_form')
def tc_current_modified(key: str, handle: str) -> dict:
    """Whether a form has been modified."""
    c = _need()
    r = c.send_cmd(G.CURRENT_MODIFIED, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'modified': _scalar(r, _bool_from_resp)}

@_action('tc_field')
def tc_get_view_status_item_texts(key: str, handle: str) -> dict:
    """Read the ordered displayed items of a view-status addition. Exact text can be used to
    address an item. An empty collection does not establish that all filters/search are absent."""
    c = _need()
    from _choice_search import decode_status
    r = c.send_cmd(G.GET_VIEW_STATUS_ITEM_TEXTS, key, kind='read', middle=RC, handle=handle)
    if not r.get('ok'):
        return dict(ok=False,code='view_status_unavailable',error='The view-status items could not be read.')
    try:
        return dict(ok=True,items=decode_status(r['raw'],key))
    except (ValueError, KeyError) as exc:
        return dict(ok=False,code='view_status_unavailable',error=str(exc))

@_action('tc_field')
def tc_click_view_status_item(key: str, index: int | str, handle: str) -> dict:
    """Click a view-status item by 0-based index or full displayed text.

    Details:
    The command can be accepted even when the item is absent. Use get_view_status_item_texts to identify
    displayed items, and verify any expected effect separately."""
    c = _need()
    r = c.send_cmd(G.CLICK_VIEW_STATUS_ITEM, key, kind='action', middle=tc1c.mk_choice(index), handle=handle)
    return {'ok': r['ok'], 'target': key, 'index': index}

@_action('tc_field')
def tc_delete_view_status_item(key: str, index: int | str, handle: str) -> dict:
    """Remove a view-status item on the addressed addition by full displayed text or 0-based index.

    Details:
    Success means both native phases were accepted; read get_view_status_item_texts again to verify
    disappearance. The item's caption does not identify its origin."""
    c = _need()
    result = _minor_ui.native_pair(sys.modules[__name__],c,'delete_view_status_item',
                                   G.DELETE_VIEW_STATUS_ITEM,key,handle,middle=tc1c.mk_choice(index))
    return dict(result,index=index)

# ============ ссылочное поле: выбор / открытие / очистка / создание =========
@_action('tc_field')
def tc_select_value(key: str, handle: str, value: str = None, match: _value_selection.Match = None,
                    choice_table: str = None, choice_column: str = None, data_type: str = None,
                    expected: str = None, max_rows: int = 500, timeout: float = 180,
                    search_text: str = None, text: str = None, open_create_if_missing: bool = False,
                    search_in_choice: bool = False, observe_changes: _action_observation.ObserveChanges | None = None,
                    diagnostics_wait: float | None = None) -> dict:
    """Select an existing value by exact value or match={displayed column title: exact text}; match needs
    expected to verify. For a large chooser use search_in_choice=true with match or value+choice_column. For
    composite fields use get_value_types then data_type and value/match, or text for a scalar. search_text
    tries autocomplete; open_create_if_missing opens a creation form after proven absence.

    Details:
    Specify exactly one selector. value tries the drop-down then a choice form. search_text is only for value
    without choice/type options. choice_table is an exact technical name, choice_column a displayed title for
    value. Native Find preserves existing criteria and verifies a bounded result; incompatible with
    search_text, text and creation. Continue through the type picker using its source address and repeat the
    search intent. data_type uses the exact displayed name. Creation returns creation_form_opened for
    continuation. max_rows=1..10000, 0<timeout<=3600 seconds. Stops on ambiguity or incomplete evidence.
    Earlier changes may remain. For a table cell, works on the current row and leaves its editor open."""
    c = _need()
    options = dict(value=value, match=match, choice_table=choice_table, choice_column=choice_column,
                   data_type=data_type, expected=expected, max_rows=max_rows, timeout=timeout,
                   search_text=search_text, text=text, open_create_if_missing=open_create_if_missing)
    if search_in_choice is not False:
        options['search_in_choice'] = search_in_choice
    failure = _value_selection.validate_options(**options)
    if failure:
        return failure
    return _selection_recording.run(sys.modules[__name__], c, 'select_value',
        dict(key=key, handle=handle, **options),
        lambda: _value_selection.run(sys.modules[__name__], c, key, handle, **options))


@_action('tc_field')
def tc_select_values(key: str, handle: str, values: _batches.MultiValues,
                     mode: typing.Literal['replace','add','remove'] = 'replace',
                     choice_table: str = None, choice_column: str = None, choice_form: str = None,
                     search_in_choice: bool = False, max_rows: int = 500, timeout: float = 180,
                     observe_changes: _action_observation.ObserveChanges | None = None,
                     diagnostics_wait: float | None = None) -> dict:
    """Set a list-valued input or current table cell. values=["Exact choice"] or
    [{match:{"Code":"123"},expected:"Item"}]; use [{text:"Literal"}] only for a string-list editor.
    mode=replace/add/remove; replace with [] clears. search_in_choice uses exact Find with match or
    value+choice_column, except for removal.

    Details:
    Choose either literal or choice entries. Reads the actual separate values before/after. choice_table and
    choice_form are exact names. choice_column applies to plain string choices. Empty lists require replace
    alone. Ambiguous or unverifiable lists refuse before changes. After failure inspect values_after and the
    open window for partial changes. max_rows=1..10000; timeout is a whole-operation budget. Creation and
    saving are separate actions."""
    c = _need()
    opts = dict(values=[_batches.plain(v) for v in values] if isinstance(values,list) else values,
                mode=mode,choice_table=choice_table,choice_column=choice_column,choice_form=choice_form,
                search_in_choice=search_in_choice,max_rows=max_rows,timeout=timeout)
    failure=_multi_value_selection.public_error(opts)
    if failure:
        return failure
    return _selection_recording.run(sys.modules[__name__],c,'select_values',
        dict(key=key,handle=handle,**opts),
        lambda:_multi_value_selection.run(sys.modules[__name__],c,key,handle,**opts))


@_action('tc_field')
def tc_get_value_types(key: str, handle: str, max_rows: int = 500, timeout: float = 180) -> dict:
    """Open a composite field’s type picker and read available_types. Continue select_value(data_type=…) on the
    returned source field.

    Details:
    Leaves the dialog open, restores its cursor and can open a current-row editor. You can cancel the dialog
    explicitly. max_rows=1..10000, 0<timeout<=3600. Refuses incomplete or unrelated dialogs."""
    c = _need()
    failure = _value_selection.validate_options(value='types', max_rows=max_rows, timeout=timeout)
    if failure:
        return failure
    return _selection_recording.run(sys.modules[__name__], c, 'get_value_types',
        dict(key=key, handle=handle, max_rows=max_rows, timeout=timeout),
        lambda: _value_selection.get_types(sys.modules[__name__], c, key, handle, max_rows, timeout))


@_action('tc_field')
def tc_start_choosing(key: str, handle: str) -> dict:
    """Open a reference field's choice form. Handles focus and table-cell editing.
    For CalendarField, selects the current date like a double-click; use goto_date first.
    Returns opened and the active window. A calendar selection need not open another window."""
    c = _need()
    if not _guid_available(c, G.CURRENT_VISIBLE):
        # The native choice action predates the focus/edit-state inspection methods.
        ok = True
        for kind in ('action', 'commit'):
            ok = c.send_cmd(G.START_CHOOSING, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
        _state['window_key'] = None
        return {'ok': ok, 'target': key, 'opened': None,
                'message': 'Choice requested; this platform cannot verify the opened window.'}
    stage = 'check_target'
    try:
        before = _cell_window(c)
        _cell_ready(c, key, handle)
        calendar = _kind_of(c, key) == 'CalendarField'
        table = _table_owner(key)
        table_handle = _own_handle(c, table) if table else None
        if table and not table_handle:
            raise _CellEditFailure('the owning table could not be found')
        if table:
            _cell_ready(c, table, table_handle)
        stage = 'focus'
        _cell_step(tc_activate(key, handle), 'the field could not be activated')
        _cell_window(c, before)
        if table:
            current = tc_get_current_item(table, table_handle)
            if not current.get('ok') or not any(o.get('key') == key for o in current.get('item', [])):
                raise _CellEditFailure('the requested column did not become current')
            stage = 'begin_edit'
            mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, table, table_handle)
            if mode is False:
                _cell_step(tc_change_row(table, table_handle), 'row editing could not be started')
                mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, table, table_handle)
            _cell_window(c, before)
            if mode is not True:
                raise _CellEditFailure('the table did not enter edit mode')
        stage = 'open_choice'
        for kind in ('action', 'commit'):
            _cell_step(c.send_cmd(G.START_CHOOSING, key, kind=kind, middle=b'', handle=handle),
                       'the choice request was refused')
        _state['window_key'] = None
        window = _window(c)
        opened = bool(window.get('key') and window['key'] != before)
        if calendar:
            return {'ok': True, 'target': key, 'opened': opened, 'window': window}
        result = {'ok': opened, 'target': key, 'opened': opened, 'window': window}
        baseline = getattr(c, '_pending_text_value', None)
        if opened and getattr(c, '_pending_text_input', None) == key and baseline:
            c._pending_text_choice = dict(key=key, handle=handle, window=window['key'],
                                          origin=before, baseline=baseline, selected=False)
        if not opened:
            result.update(code='choice_not_opened', error='No separate choice window opened. Inspect the field or its choice list.')
        return result
    except _CellEditFailure as exc:
        # Never cancel here: another cell or a newly added row may contain pending input.
        return {'ok': False, 'target': key, 'opened': False, 'stage': stage,
                'error': str(exc), **exc.details}

@_action('tc_field')
def tc_start_choosing_from_choice_list(key: str, handle: str) -> dict:
    """Start choosing from a field's choice list."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.START_CHOOSING_FROM_CHOICE_LIST, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    _state['window_key'] = None          # открылся список выбора — активное окно другое
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_execute_choice_from_choice_list(key: str, value: str | int, handle: str) -> dict:
    """Pick from a field's choice list by its display text or by its 0-based index.

    Details:
    Reports changed/value_before/value_after — the field's value read before and after.
    A changed window is returned with readback enabled.
    window_changed=false reuses the previous window description."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.EXECUTE_CHOICE_FROM_CHOICE_LIST, key, kind=kind, middle=tc1c.mk_choice(value), handle=handle)['ok'] and ok
    _state['window_key'] = None          # список выбора закрылся — активное окно другое
    _resolved_text_input(c, key, ok)
    result = {'ok': ok, 'target': key, 'value': value}
    if ok and READBACK:
        result.update(_action_diagnostics.choice_window(sys.modules[__name__], c, key))
    return result

@_action('tc_field')
def tc_open_field(key: str, handle: str) -> dict:
    """Open a reference field's value (F4 / follow the link)."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.OPEN_FIELD, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    _state['window_key'] = None          # открывается новая форма — кэш окна недействителен
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_clear(key: str, handle: str, observe_changes: _action_observation.ObserveChanges | None = None,
             diagnostics_wait: float | None = None) -> dict:
    """Clear an input field's value."""
    c = _need()
    guid, middle = _input_text_command('', c, key)
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(guid, key, kind=kind, middle=middle, handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    _resolved_text_input(c, key, ok)
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_create(key: str, handle: str) -> dict:
    """Create a new object from a reference field: opens the new object's form, as the field's
    '+' does. The field must have the FOCUS first — call tc_activate on it, otherwise the command
    is accepted and nothing opens. Verify by reading the active window."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):    # без коммита платформа команду не выполняет
        ok = c.send_cmd(G.CREATE, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    _state['window_key'] = None          # открывается форма нового объекта
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_cancel_edit(key: str, handle: str) -> dict:
    """Cancel pending input, like Esc. Does not undo values accepted by input_text(finish=true)
    or other actions that finish editing."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CANCEL_EDIT, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    _resolved_text_input(c, key, ok)
    return {'ok': ok, 'target': key}


def _resolved_text_input(c, key, ok):
    # A successful native choice, clear or cancellation replaces the text attempt.
    # Do not release another field, or dismiss an intervening validation dialog.
    if not ok or getattr(c, '_pending_text_input', None) != key or not _guid_available(c, G.GET_ACTIVE_WINDOW):
        return
    track = getattr(c, '_track', None)
    try:
        c._track = None
        form = _batches.native_owner(sys.modules[__name__], key)
        if form and _window(c).get('key') == _collection_parent(form):
            _batches.clear_pending(c)
            _scenario_draft_capture.input_finished(c,key)
    finally:
        c._track = track

def _complete_pending_choice(c):
    """Release only the input whose own choice window accepted a row and closed."""
    choice = getattr(c, '_pending_text_choice', None)
    if not choice:
        return False
    if (getattr(c, '_pending_text_input', None) != choice['key'] or
            getattr(c, '_pending_text_value', None) is not choice['baseline']):
        c._pending_text_choice = None
        return False
    if not choice['selected']:
        return False
    track = getattr(c, '_track', None)
    try:
        c._track = None
        if _window(c).get('key') != choice['origin']:
            return False
        windows = (_batches.strict_children(sys.modules[__name__], c, None)
                   if _batches.STRICT_PENDING.get() else _read_open_windows(c))
        if any(w.get('key') == choice['window'] for w in windows):
            return False
        obj = _ref_live_object(c, choice['key'])
        if not obj or obj.get('handle') != choice['handle']:
            return False
        text = _pending_input_value(c, choice['key'], choice['handle'], G.GET_EDIT_TEXT)
        accepted = _pending_input_value(c, choice['key'], choice['handle'], G.GET_PROPERTY)
        if not accepted or text != accepted:
            return False
        _batches.clear_pending(c)
        _scenario_draft_capture.input_finished(c,choice['key'])
        return True
    except Exception:
        # An unreadable return value is not evidence that pending input was resolved.
        return False
    finally:
        c._track = track


@_action('tc_field')
def tc_drop_list_is_open(key: str, handle: str) -> dict:
    """Whether a field's drop-down list is open."""
    c = _need()
    r = c.send_cmd(G.DROP_LIST_IS_OPEN, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'open': _scalar(r, _bool_from_resp)}

@_action('tc_field')
def tc_close_drop_list(key: str, handle: str) -> dict:
    """Close a field's drop-down list. Verify with tc_field(action="drop_list_is_open")."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):    # без коммита список остаётся открытым
        ok = c.send_cmd(G.CLOSE_DROP_LIST, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
        if tc1c.STRICT_COMPOSITION.get() and not ok:
            break
    return {'ok': ok, 'target': key}

@_action('tc_field')
def tc_get_edit_text(key: str, handle: str) -> dict:
    """Read an input field's edit buffer — what is being typed, which is not necessarily what the
    form holds. Read the data presentation separately for accepted values.
    An empty input buffer returns ""; null means unavailable."""
    c = _need()
    r = c.send_cmd(G.GET_EDIT_TEXT, key, kind='read', middle=RS, handle=handle)
    return {'ok': r['ok'], 'text': _field_scalar_text(c, key, r, G.GET_EDIT_TEXT)}

# ============ календарь: назад ==============================================
@_action('tc_calendar')
def tc_calendar_previous_month(key: str, handle: str) -> dict:
    """Move a calendar field to the previous month. The command is accepted, but nothing readable about
    the field changes, so this cannot be verified. To move the date use tc_goto_date."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_PREVIOUS_MONTH, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'prev_month'}

@_action('tc_calendar')
def tc_calendar_previous_year(key: str, handle: str) -> dict:
    """Move a calendar field to the previous year. The command is accepted, but nothing readable about
    the field changes, so this cannot be verified. To move the date use tc_goto_date."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.GOTO_PREVIOUS_YEAR, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    return {'ok': ok, 'target': key, 'action': 'prev_year'}

# ============ таблица/группа: состояние и элементы ==========================
@_action('tc_table')
def tc_choose_row(key: str, handle: str) -> dict:
    """Double-click/choose current row: accept a choice or open an item card. For a folder this opens its card.
    changed describes the active window; verify the destination value.

    Details:
    If changed=false, the choice can still have succeeded while the window stayed open."""
    c = _need()
    ok = True
    for kind in ('action', 'commit'):
        ok = c.send_cmd(G.CHOOSE_ROW, key, kind=kind, middle=b'', handle=handle)['ok'] and ok
    _state['window_key'] = None          # выбор строки списка открывает форму элемента
    choice = getattr(c, '_pending_text_choice', None)
    form = _batches.owner(sys.modules[__name__], key)
    if ok and choice and form and _collection_parent(form) == choice['window']:
        choice['selected'] = True
        _complete_pending_choice(c)
    return {'ok': ok, 'target': key, 'action': 'choose_row'}

@_action('tc_table')
def tc_can_be_expanded(key: str, handle: str, row_column: str = None, row_value=None) -> dict:
    """Check whether a row can expand. row_column+row_value targets a row by name/title; otherwise use current.
    Verify the effect in the expand result.

    Details:
    Use the expand result or its value_before/value_after pair to confirm what changed."""
    c = _need()
    mid = tc1c.mk_tree_middle(b'\xe1\xcb\x55', row_column, row_value)
    r = c.send_cmd(G.CAN_BE_EXPANDED, key, kind='read', middle=mid, handle=handle,
                   pad=tc1c.tree_row_pad(row_column))
    return {'ok': r['ok'], 'can_expand': _scalar(r, tc1c.decode_expanded)}

@_action('tc_table')
def tc_is_expanded(key: str, handle: str, row_column: str = None, row_value=None) -> dict:
    """Read whether the current tree row is expanded. row_column+row_value reads a particular row by column
    name/title without moving the cursor."""
    c = _need()
    mid = tc1c.mk_tree_middle(b'\xe1\xcb\x55', row_column, row_value)
    r = c.send_cmd(G.EXPANDED, key, kind='read', middle=mid, handle=handle,
                   pad=tc1c.tree_row_pad(row_column))
    if not r['ok'] and row_column is not None:
        # молчаливый expanded=null не отличить от «прочитать не удалось»: называем причину
        return {'ok': False, 'target': key, 'error':
                'row_column: the client refused the row criterion.'}
    return {'ok': r['ok'], 'expanded': _scalar(r, tc1c.decode_expanded)}

@_action('tc_table')
def tc_get_current_item(key: str, handle: str) -> dict:
    """Read the active column descriptor. For the focused row use tc_form(action="get_current_element",
    include_row=true)."""
    if _key_class(key) != 'Table':
        return {'ok': False, 'target': key, 'code': 'unsupported_element_type',
                'error': 'This action requires a table. To read a form\'s focused element use '
                         'tc_form(action="get_current_element") on the managed form.'}
    c = _need()
    r = c.send_cmd(G.GET_CURRENT_ITEM, key, kind='read', middle=RC, handle=handle)
    return {'ok': r['ok'], 'item': _coll(r, key)}

@_action('tc_table')
def tc_get_cell_text(key: str, column: str | int, handle: str) -> dict:
    """Read one current-row cell by column element name or zero-based index. null is unverified; collapsed
    column groups may return neighbouring text or nothing.

    Details:
    Digit strings are indexes. Unknown or ambiguous column names refuse; a matching title suggests the
    element name. Text may include search highlighting. A nonexistent table can also return text=null."""
    c = _need()
    column = _as_index(column)          # '0' — это индекс, а не имя: имя не начинается с цифры
    resolved = []
    error = _column_error(c, key, column, resolved=resolved)
    if error:
        return error
    return _read_cell_text(c, key, handle, column, resolved=resolved)


def _read_cell_text(c, key, handle, column, *, resolved=()):
    """Read a cell after the caller has resolved its column in this operation."""
    r = c.send_cmd(G.GET_CELL_TEXT, key, kind='read', middle=tc1c.mk_cell(column), handle=handle)
    decoded, text = tc1c.decode_cell_text(r['raw']) if r.get('ok') else (False, None)
    if not decoded:
        vals = _vals(r)
        if vals and vals[-1] == column:
            vals = vals[:-1]
        text = vals[-1] if vals else _scalar_text_only_tail(r, G.GET_CELL_TEXT)
    result = _unavailable_read({'ok': r['ok'], 'column': column, 'text': text}, 'text',
                               message='No displayed cell text is available. The column may be hidden or the cell empty; '
                                       'null alone does not distinguish these cases.')
    if text is None and r['ok']:
        if len(resolved) == 1:
            result['suggested_call'] = {'tool': 'tc_field', 'arguments': {
                'action': 'is_visible', 'key': resolved[0]['key'], 'handle': resolved[0]['handle']}}
        else:
            result['suggested_call'] = {'tool': 'tc_find', 'arguments': {
                'action': 'find_objects', 'root_key': key}}
    return result


def _column_error(c, key, column, *, resolved=None):
    """Validate a column before reading or moving the cursor."""
    if _key_class(key) != 'Table':
        return {'ok': False, 'column': column, 'code': 'invalid_table', 'error': 'Address the table containing the cell.'}
    if isinstance(column, str):
        # Preserve native name-based reads before full discovery is exposed.
        version = _vt(_conn_ver(c))
        if version and version < _vt(TOOL_MIN_VERSION['tc_get_child_objects']):
            return None
        cols = _table_columns(c, key)
        matches = [o for o in cols if o.get('name') == column]
        if resolved is not None:
            resolved.extend(matches)
        if len(matches) != 1:
            result = {'ok': False, 'column': column,
                      'code': 'ambiguous_column' if matches else 'column_not_found',
                      'error': 'Use a column element name returned by find_objects for this table.'}
            suggestions = [o['name'] for o in cols if o.get('title') == column and o.get('name')]
            if suggestions:
                result['suggested_columns'] = suggestions
            return result
    elif not isinstance(column, int) or isinstance(column, bool) or column < 0:
        return {'ok': False, 'column': column, 'code': 'invalid_column', 'error': 'Use a column element name or a non-negative integer index.'}
    return None


def _table_owner(key):
    parent = _collection_parent(key)
    while parent:
        if _key_class(parent) == 'Table':
            return parent
        parent = _collection_parent(parent)
    return None


def _table_columns(c, key):
    return [o for o in _walk_tree(c, key) if o.get('class') == 'EditField'
            and _table_owner(o.get('key', '')) == key]


def _row_criteria_error(c, key, pairs):
    """Validate titles without changing criteria or moving the row cursor."""
    if not pairs:
        return None
    if _key_class(key) != 'Table':
        return {'ok': False, 'code': 'invalid_table', 'error': 'Row criteria require a table.'}
    for column, value in pairs:
        if not isinstance(column, str) or not column or _is_index(column):
            return {'ok': False, 'code': 'invalid_column', 'error': _COLUMN_BY_TITLE}
    # Preserve native title-based search before full discovery is exposed.
    version = _vt(_conn_ver(c))
    if version and version < _vt(TOOL_MIN_VERSION['tc_get_child_objects']):
        return None
    track = getattr(c, '_track', None)
    try:
        c._track = None
        columns = _table_columns(c, key)
    except Exception:
        return {'ok': False, 'code': 'columns_unavailable',
                'error': 'The table columns could not be checked. Find the table again before searching.'}
    finally:
        c._track = track
    if not columns:
        return {'ok': False, 'code': 'columns_unavailable', 'error': 'No column titles are available for this table.'}
    for column, value in pairs:
        matches = [o for o in columns if o.get('title') == column]
        if len(matches) != 1:
            named = [o for o in columns if o.get('name') == column]
            # 1C can omit an inherited title, e.g. the row-number title N.
            # Missing metadata is not proof that a displayed title is invalid.
            if not matches and not any(o.get('title') for o in named) and any(
                    not o.get('title') for o in columns):
                continue
            result = {'ok': False, 'column': column,
                      'code': 'ambiguous_column' if matches else 'column_not_found',
                      'error': 'Row search requires a unique column title returned by find_objects for this table.'}
            suggestions = list(dict.fromkeys(o['title'] for o in columns
                               if o.get('name') == column and o.get('title')))
            if suggestions:
                result['suggested_columns'] = suggestions
            return result
    return None


def _row_search_refusal(pairs):
    return {'ok': False, 'code': 'row_criteria_rejected', 'criteria': dict(pairs),
            'error': 'The table rejected the search criteria. Use displayed column titles and values.',
            'message': 'Column titles can also be read from the keys returned by read_rows.'}

@_action('tc_field')
def tc_current_opened(key: str, handle: str) -> dict:
    """Whether a form group is currently open."""
    c = _need()
    r = c.send_cmd(G.CURRENT_OPENED, key, kind='read', middle=RS, handle=handle)
    # CurrentOpened reports the collapsed state on the tested 8.3.27/8.5.1 builds.
    collapsed = _scalar(r, _bool_from_resp)
    return {'ok': r['ok'], 'opened': _minor_ui.opened_value(collapsed)}

@_action('tc_field')
def tc_title_is_shown(key: str, handle: str) -> dict:
    """Whether an element's title is shown."""
    c = _need()
    r = c.send_cmd(G.TITLE_IS_SHOWN, key, kind='read818', middle=tc1c.RES_E2, handle=handle)
    return {'ok': r['ok'], 'title_shown': _scalar(r, _bool_from_resp)}

@_action('tc_table')
def tc_goto_row(key: str, column: str | int = None, value=None, handle: str = None,
                direction: str = 'down', toggle_selection: bool = False, fields: dict = None) -> dict:
    """Seek from the current row, inclusive, without wrapping. Use displayed column title+value or
    fields={title:value}; case-sensitive, * and ? allowed. To find the next match, move off the current row
    first. A miss moves to the directional edge; found=null is unknown. Without criteria, toggle_selection
    toggles the current row without moving.

    Details:
    Values accept int/string. criteria uses titles; observed.column is the element name. Found=null can also
    mean no criteria. Refuses inactive containing pages."""
    c = _need()
    # тип общий на всю группу, поэтому число доходит и сюда; платформа ищет по ЗАГОЛОВКУ и
    # индекса в критерии не принимает — отказываем внятно, а не питоновской ошибкой
    if _is_index(column):
        return {'ok': False, 'target': key, 'error': _COLUMN_BY_TITLE}
    if fields is not None and (column is not None or value is not None):
        return {'ok': False, 'target': key, 'code': 'conflicting_row_criteria',
                'error': 'Use either fields or column/value. Put all search conditions in fields.'}
    pairs = list(fields.items()) if fields else ([(column, value)] if column is not None else [])
    error = _row_criteria_error(c, key, pairs)
    if error:
        return dict(error, target=key)
    error = _table_page_error(c, key)
    if error:
        return dict(error, target=key)
    mid = tc1c.mk_gotorow(fields=pairs, toggle_selection=toggle_selection, direction=direction)
    try:
        r = c.send_cmd(G.GOTO_ROW, key, kind='read', middle=mid,
                       pad=(tc1c.GOTOROW_PAD if pairs else None), handle=handle)
    except tc1c.OperationError as exc:
        if exc.status == 13 and pairs:
            return dict(_row_search_refusal(pairs), target=key)
        raise
    # без условий поиска метод переключает выделение текущей строки и результата поиска не имеет
    return {'ok': r['ok'], 'target': key, 'criteria': dict(pairs),
            'found': _scalar(r, tc1c.decode_goto_row) if pairs else None}

_WRITE_KINDS = _document_exports.KINDS
_SHEET_FORMATS = _document_exports.FORMATS


@_action('tc_doc')
def tc_write_content_to_file(key: str, handle: str, filename: str = None,
                            file_format: str = None, filter_index: int = None,
                            save_as: bool = None,
                            verify_file: typing.Literal['auto', 'required', 'off'] = 'auto',
                            timeout: StrictFloat | StrictInt = 120, publish_artifact: StrictBool = False) -> dict:
    """Save an HTML/formatted/spreadsheet/text field. filename changes the document filename (Save As).
    Spreadsheet format comes from the extension or file_format/filter_index. Use verify_file=required for
    verified output. Verify save_accepted, file_verified and format_verified.

    Details:
    Spreadsheet extensions: mxl/html/pdf/xls/xlsx/ods/docx; filter_index is zero-based. auto checks fresh
    files and format when the client filesystem is accessible; required refuses before saving when
    verification is unavailable. off checks native acceptance only. A failed verification can follow a
    successful save; null means unknown. timeout covers the full verification budget, 0<timeout<=3600.
    Without filename use the current name or prepare the next dialog. Clearing unused dialog answers needs
    8.3.25+."""
    c = _need()
    if publish_artifact:
        invalid=_document_exports.arguments_error('write_content_to_file',locals())
        if invalid:return invalid
        registry=_artifacts.current()
        if registry is None:return dict(ok=False,code='artifact_http_unavailable',error='Artifact publishing requires HTTP.',save_accepted=False)
        with _document_exports.capture_save(sys.modules[__name__],c,key,handle,filename,file_format,
                                            filter_index,save_as,verify_file,timeout) as (result,capture):
            result['artifact_published']=False
            if capture is not None and all(result.get(k) is True for k in ('ok','save_accepted','file_verified','format_verified')):
                try:
                    info=_artifacts.regular(capture.path)
                    if not capture.verified_digest or info.st_size!=result.get('file_size'):
                        _artifacts.fail('artifact_changed','The verified export bytes could not be confirmed.')
                    from pathlib import PureWindowsPath, Path
                    name=PureWindowsPath(filename).name if '\\' in filename else Path(filename).name
                    result['artifact_id']=registry.publish_copy(capture.path,info,capture.verified_digest,
                        _state.get('connection_id'),name,capture.deadline)
                    result['artifact_published']=True
                except (_artifacts.ArtifactError,OSError,RuntimeError,ValueError) as exc:
                    result['artifact_error']=dict(code=getattr(exc,'code','artifact_unavailable'),error='The export was saved, but its download copy could not be published.')
            return result
    with _document_exports.save(sys.modules[__name__], c, key, handle, filename, file_format,
                                filter_index, save_as, verify_file, timeout) as (result, _):
        return result


@_action('tc_field')
def tc_wait_for_drop_list_generation(key: str, handle: str, timeout: int = 60) -> dict:
    """Wait timeout seconds (integer 0..65535) for a generated drop-down; returns generated.

    Details:
    The result is not tied to key and may be true before this field's list opens. Open this field's list
    first, then read it immediately."""
    try:
        middle = tc1c.mk_wait(timeout)
    except ValueError as exc:
        return {'ok': False, 'code': 'invalid_timeout', 'error': str(exc)}
    c = _need()
    # ответ придёт только по окончании ожидания на клиенте -> ждём его дольше самого ожидания
    r = c.send_cmd(G.WAIT_FOR_DROP_LIST_GENERATION, key, kind='wait', middle=middle,
                   handle=handle, timeout=timeout + tc1c.TestClient.RECV_TIMEOUT)
    return {'ok': r['ok'], 'target': key, 'timeout': timeout, 'generated': _scalar(r, tc1c.decode_bool)}

@_action('tc_doc')
def tc_get_doc_area_vertical_size(key: str, handle: str) -> dict:
    """Get the vertical size (max row number holding data) of a spreadsheet-document."""
    c = _need()
    r = c.send_cmd(G.GET_DOC_AREA_VERTICAL_SIZE, key, kind='read', middle=RS, handle=handle)
    size = _area_size(r['raw'], r['values']) if r.get('ok') else None
    return _doc_read(c, key, handle, {'ok': r['ok'], 'size': size}, not size)

@_action('tc_field')
def tc_get_data_presentation(key: str, handle: str) -> dict:
    """Get an element's data presentation. Form fields only — not form decorations, and on a table the answer is
    always null. An empty input or label field returns "".

    Details:
    presentation is null when no value was available; that is not proof that the field has no presentation."""
    c = _need()
    # ПолучитьПредставлениеДанных — метод ПОЛЯ формы. На декорации тест-клиент 1С не
    # возвращает ошибку, а аварийно завершается, унося сессию пользователя, — не шлём кадр.
    if _key_class(key) == 'Decoration':
        return {'ok': False, 'target': key,
                'error': 'a form-field method; not available for a form decoration'}
    r = c.send_cmd(G.GET_PROPERTY, key, kind='read', middle=RC, handle=handle)
    return _unavailable_read({'ok': r['ok'], 'presentation': _field_scalar_text(c, key, r, G.GET_PROPERTY, handle=handle)}, 'presentation')

@_action('tc_field')
def tc_get_linked_window(key: str, handle: str) -> dict:
    """Get the linked window of a command-interface button.

    Details:
    An empty answer means the button has no linked window — but only when `target_check` says the button
    itself is there; a wrong key answers empty too, and the check is what tells the two apart."""
    c = _need()
    try:
        r = c.send_cmd(G.GET_LINKED_WINDOW, key, kind='read', middle=RC, handle=handle)
    except tc1c.OperationError as exc:
        # The native method also reports ObjectNotFound when the button exists
        # but its linked window does not. Do not blame a valid button reference.
        if exc.status == 7 and _key_class(key) == 'CIButton' and _ref_live_object(c, key) is not None:
            return {'ok': True, 'target': key, 'target_check': 'present', 'window': []}
        raise
    win = _coll(r, key)
    if win:
        return {'ok': r['ok'], 'target': key, 'window': win}
    # пусто — и только теперь спрашиваем, есть ли сама кнопка: у несуществующего ключа ответ
    # выглядит так же, а на содержательном ответе лишнего кадра нет (политика ленивой диагностики)
    state, _vis = _verify_target(c, key, handle)
    if state == 'absent':
        return _absent_error(key)
    return {'ok': r['ok'], 'target': key, 'target_check': state, 'window': win}

# =========================== прочие / сессия ================================
@_action('tc_app')
def tc_set_max_action_time(seconds: float) -> dict:
    """Set the seconds allowed for result-returning test-client commands; 0 waits indefinitely.

    Details:
    Stored on this connection without native I/O and affects later commands."""
    c = _need()
    c._max_action_time = seconds
    return {'ok': True, 'max_action_time': seconds,
            'effective_timeout': c._recv_timeout(), 'note': 'local, no network frame'}

@_action('tc_app')
def tc_set_file_dialog_result(result: bool = True, filename: str | list = None,
                              filter_index: int = 0, append: StrictBool = None) -> dict:
    """Before opening a file dialog, prepare its next answer (result=true and filename, or result=false to
    cancel). A filename list chooses several files; filter_index is zero-based. For queues use
    set_file_dialog_results.

    Details:
    Each answer is used once. On 8.3.25+ omission replaces pending answers. Use append=true to add a FIFO
    answer or false to replace it (8.3.25+). For a visible
    system dialog use answer_file_dialog when supported."""
    if append is not None:
        return _ui_operations.direct(sys.modules[__name__], 'set_file_dialog_result', locals())
    return _set_file_dialog_result(result, filename, filter_index)


def _set_file_dialog_result(result, filename=None, filter_index=0, *, replace_pending=True):
    with _file_dialogs.explicit():
        return _set_file_dialog_result_native(result, filename, filter_index, replace_pending=replace_pending)


def _set_file_dialog_result_native(result, filename=None, filter_index=0, *, replace_pending=True):
    c, error = _need_ver(TOOL_MIN_VERSION['tc_set_file_dialog_result'])
    if error: return error
    # Reject deterministic encoding errors before ending the native fragment.
    import struct
    try:middle = tc1c.mk_set_file_dialog_result(result, filename, filter_index)
    except (TypeError,ValueError,OverflowError,AttributeError,struct.error):
        return dict(ok=False,prepared=False,code='invalid_arguments',error='Invalid file-dialog filename or filter_index.')
    return _scenario_recording.record_exact(sys.modules[__name__],c,'set_file_dialog_result',
        lambda:_send_file_dialog_result(c,middle,result,filename,filter_index,replace_pending))


def _send_file_dialog_result(c,middle,result,filename,filter_index,replace_pending):
    can_clear = replace_pending and _guid_available(c, G.CLEAR_FILE_DIALOG_RESULT)
    try:
        # Setting the next answer can succeed even while an already-open native dialog
        # blocks normal commands. Check responsiveness before changing the pending answer.
        ready = c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RC)
        if not ready.get('ok'):
            return {'ok': False, 'prepared': False, 'code': 'client_state_unavailable',
                    'error': 'The client state could not be checked; no file selection was prepared.'}
        cleared = (c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
                   if can_clear else {'ok': True})
    except tc1c.OperationError as exc:
        return dict(exc.result(), prepared=False)
    if not cleared.get('ok'):
        return {'ok': False, 'prepared': False, 'code': 'file_dialog_reset_failed',
                'error': 'The previous file selection could not be cleared; no new selection was prepared.'}
    try:
        r = c.send_cmd(G.SET_FILE_DIALOG_RESULT, None, kind='commit',
                       middle=middle, pad=4)
    except tc1c.OperationError as exc:
        return dict(exc.result(), prepared=False)
    return {'ok': r['ok'], 'result': result, 'filename': filename if result else None,
            'filter_index': filter_index, 'replaces_pending': can_clear,
            'prepared': bool(r['ok']), 'applies_to': 'next_dialog'}

@_action('tc_app')
def tc_clear_file_dialog_result() -> dict:
    """Clear a previously set file-dialog result."""
    c = _need()
    def clear():
        if getattr(c, '_temporary_open_file_answer', None) and getattr(c, '_pending', 0):
            if not c.known_pending():
                return dict(ok=False, code='connection_reconnect_required',
                            error='Reconnect before clearing the unresolved file dialog answer.')
            c.drain_pending(time.monotonic() + (c._recv_timeout() or 5), require_known=True)
        with _file_dialogs.explicit():
            r = c.send_cmd(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
        return {'ok': r['ok']}
    if vars(c).get('_temporary_open_file_answer'):
        track, sock = c._track, c.s
        c._track = None
        try:
            return clear()
        finally:
            if c.s is sock:
                c._track = track
    return _scenario_recording.record_exact(sys.modules[__name__],c,'clear_file_dialog_result',clear)


@_action('tc_app')
def tc_set_file_dialog_results(answers: _file_dialogs.Answers, append: StrictBool = False,
                              timeout: float = 30) -> dict:
    """Before opening dialogs, queue 1–100 FIFO
    answers=[{result:true,filename:"path",filter_index:0},{result:false}]. A filename array chooses several
    files in one dialog. append=false replaces (8.3.25+).

    Details:
    Paths are on the client. prepared_count counts the accepted prefix. Explicit queues are protected from
    automatic export/picker reset. Remove unused answers before operations requiring an idle client."""
    return _ui_operations.direct(sys.modules[__name__], 'set_file_dialog_results', locals())


@_action('tc_app')
def tc_get_max_action_time() -> dict:
    """Get the max action-execution time in seconds (set via tc_set_max_action_time; None if unset)."""
    c = _need()
    return {'ok': True, 'max_action_time': c._max_action_time}

# ================= СИНТЕЗ uilog из вызовов инструментов (режим 'synth') =================
# Собираем сценарий сами из отправленных команд — не полагаясь на клиентский рекордер.
# Это покрывает и то, что платформа НЕ пишет в нативный журнал (setOrder и пр.).
def _synth_dec_str(b):
    """Decode a string written by _enc_like, including eight-byte lengths."""
    if not b:
        return ''
    _, text = tc1c._text_at(b, 0, compact=False)
    return text if text is not None else ''

def _synth_dec_int(b):
    if not b: return None
    if b[0] == 0x8b: return b[1]
    if b[0] == 0x8d: return int.from_bytes(b[1:3], 'little')
    if b[0] == 0x8f: return int.from_bytes(b[1:5], 'little', signed=True)
    return None

def _synth_step(guid, key, middle):
    """(guid, key, middle) -> (tag, attrs, fields) для uilog, либо None (не действие сценария)."""
    m = middle or b''
    if guid in (G.GOTO_ROW, G.EXPAND_TABLE, G.EXPAND_GROUP, G.COLLAPSE_TABLE,
                G.COLLAPSE_GROUP, G.GO_ONE_LEVEL_DOWN, G.GO_ONE_LEVEL_UP):
        rowdesc = _synth_rowdesc(m)
        if rowdesc is None and b'\x23\x95' + tc1c._GOTOROW_MAPTYPE in m:
            return None  # An unreadable description must be reported in lost_actions.
    if guid == _DELETE_SELECTED_STEP:
        options = json.loads(m) if m else {'scope': 'selected', 'unmark': False}
        attrs = {'scope': options['scope']}
        if options['unmark']:
            attrs['unmark'] = 'true'
        return ('deleteRows', attrs, None)
    if guid == G.CHOOSE_USER_MESSAGE:
        return ('chooseUserMessage', {'text': _synth_dec_str(m)}, None)
    if guid == _batches.CHECKED_STEP:
        if m.startswith(b'guarded:'):
            data=json.loads(m[len(b'guarded:'):].decode('utf-8'))
            return ('setChecked',dict(checked='true' if data['checked'] else 'false',guarded='true',
                                      form_name=data['form_name'],path=data['path']),None)
        attrs = {'checked': 'true' if m in (b'1', b'1!') else 'false'}
        if m in (b'1!', b'0!'):
            attrs['guarded'] = 'true'
        return ('setChecked', attrs, None)
    if guid == _batches.ROW_CHECKBOXES_STEP:
        return ('setRowCheckboxes', {'cells': m.decode()}, None)
    if guid == _selection_recording.STEP:
        return (_selection_recording.TAG, {'payload': m.decode('utf-8')}, None)
    def after(pfx): return m[len(pfx):] if m.startswith(pfx) else m
    simple = {G.SET_CHECK: 'setCheck', G.CLICK: 'click', G.CLICK_FIELD: 'click',
              G.CLICK_DECORATION: 'click', G.CLICK_CI: 'click', G.CLEAR: 'clear',
              G.INCREASE_VALUE: 'increaseValue', G.DECREASE_VALUE: 'decreaseValue',
              G.OPEN_DROP_LIST: 'openDropList', G.START_CHOOSING: 'startChoosing',
              G.CHOOSE_ROW: 'choose', G.ADD_ROW: 'addRow', G.DELETE_ROW: 'deleteRow',
              G.COPY_ROW: 'copyRow', G.ACTIVATE: 'activate',
              G.BEGIN_EDIT_CURRENT_AREA: 'beginEditingCurrentArea',
              G.SELECT_ALL_ROWS: 'selectAllRows', G.DESELECT_ALL_ROWS: 'deselectAllRows',
              G.GOTO_NEXT_MONTH: 'gotoNextMonth', G.GOTO_PREVIOUS_MONTH: 'gotoPreviousMonth',
              G.GOTO_NEXT_YEAR: 'gotoNextYear', G.GOTO_PREVIOUS_YEAR: 'gotoPreviousYear',
              G.GOTO_NEXT_ITEM: 'gotoNextItem', G.GOTO_PREVIOUS_ITEM: 'gotoPreviousItem',
              G.FORM_GOTO_NEXT_ITEM: 'gotoNextItem', G.FORM_GOTO_PREVIOUS_ITEM: 'gotoPreviousItem',
              G.CHANGE_ROW: 'changeRow', G.SWITCH_ROW_DELETE_MARK: 'switchRowDeleteMark',
              G.SELECT_ROW: 'selectRow', G.DESELECT_ROW: 'deselectRow',
              G.CREATE: 'create', G.CANCEL_EDIT: 'cancelEdit', G.OPEN_FIELD: 'openField',
              G.CLOSE_DROP_LIST: 'closeDropList', G.WRITE_CONTENT_TO_FILE: 'writeContentToFile',
              G.START_CHOOSING_FROM_CHOICE_LIST: 'startChoosingFromChoiceList'}
    if guid == G.GOTO_NEXT_ITEM:  # == GOTO_PREVIOUS_ITEM (общий GUID): различаем по middle (RES_E2 vs RS)
        return ('gotoNextItem' if m[:1] == b'\xe2' else 'gotoPreviousItem', {}, None)
    rownav = {G.GOTO_FIRST_ROW: 'gotoFirstRow', G.GOTO_NEXT_ROW: 'gotoNextRow',
              G.GOTO_PREVIOUS_ROW: 'gotoPreviousRow', G.GOTO_LAST_ROW: 'gotoLastRow'}
    if guid in rownav:            # middle e2 = переход С ПЕРЕКЛЮЧЕНИЕМ выделения строки (e1 = без)
        return (rownav[guid], ({'toggleSelection': 'true'} if m[:1] == b'\xe2' else {}), None)
    if guid == G.WRITE_CONTENT_TO_FILE:
        return ('writeContentToFile', {'saveAs': 'true'} if m[:1] == b'\xe2' else {}, None)
    if guid in simple: return (simple[guid], {}, None)
    def choice_attr():
        """Аргумент «Строка, Число» -> атрибут тега: e0 4b 4e + (0x81+idx) -> index;
        e0 4b 53 + строка -> presentation (устаревшая форма e0 4b 53 + int -> тоже index)."""
        if m[:3] == b'\xe0\x4b\x4e' and len(m) >= 4:
            # Короткий индекс либо явный int 8b/8d/8f; читаем и прежние synth-записи.
            iv = _synth_dec_int(m[3:]) if len(m) > 4 else None
            return {'index': str(iv if iv is not None else m[3] - 0x81)}
        rest = after(b'\xe0\x4b\x53')
        if rest[:1] in (b'\x8b', b'\x8d', b'\x8f'):
            return {'index': str(_synth_dec_int(rest))}
        return {'presentation': _synth_dec_str(rest)}
    if guid == G.SELECT_OPTION: return ('selectOption', choice_attr(), None)
    if guid == G.EXECUTE_CHOICE_FROM_CHOICE_LIST:
        # тег общий с ВыполнитьВыборИзВыпадающегоСписка (так пишет НАТИВНЫЙ рекордер);
        # method= отмечает, что записан именно ВыполнитьВыборИзСпискаВыбора (другой GUID)
        a = choice_attr(); a['method'] = 'ExecuteChoiceFromChoiceList'
        return ('executeChoiceFromChoiceList', a, None)
    if guid == G.EXECUTE_CHOICE_FROM_LIST: return ('executeChoiceFromList', choice_attr(), None)
    if guid == G.EXECUTE_CHOICE_FROM_MENU: return ('executeChoiceFromMenu', choice_attr(), None)
    if guid == G.CLICK_HTML_DOC_HYPERLINK: return ('clickHTMLHyperlink', choice_attr(), None)
    if guid == G.CLICK_FORMATTED_DOC_HYPERLINK: return ('clickFormattedDocHyperlink', choice_attr(), None)
    if guid == G.CLICK_FORMATTED_STRING_HYPERLINK: return ('clickFormattedStringHyperlink', choice_attr(), None)
    if guid == G.CLICK_VIEW_STATUS_ITEM: return ('clickViewStatusItem', choice_attr(), None)
    if guid == G.DELETE_VIEW_STATUS_ITEM: return ('deleteViewStatusItem', choice_attr(), None)
    if guid in (G.EXPAND_TABLE, G.EXPAND_GROUP):
        # база e2cb55 = развернуть ВМЕСТЕ С подчинёнными строками (e1cb55 — только узел)
        sub = {'subordinates': 'true'} if (guid == G.EXPAND_TABLE and m[:1] == b'\xe2') else {}
        return ('expand', sub, rowdesc)
    if guid in (G.COLLAPSE_TABLE, G.COLLAPSE_GROUP): return ('collapse', {}, rowdesc)
    if guid == G.EXECUTE_COMMAND: return ('executeCommand', {'command': _synth_dec_str(m)}, None)
    if guid == G.INPUT_TEXT: return ('inputText', {'text': _synth_dec_str(after(b'\xe0\x41\x81\x81'))}, None)
    if guid == G.INPUT_HTML:
        a = {'HTML': _synth_dec_str(m)}
        for nm, data in tc1c.dec_attachments(m).items():
            a['attachment.' + nm] = base64.b64encode(data).decode('ascii')
        return ('inputHTML', a, None)
    if guid == G.SET_ORDER: return ('setOrder', {'columnTitle': _synth_dec_str(m)}, None)
    if guid == G.SET_CURRENT_AREA: return ('setCurrentArea', {'area': _synth_dec_str(m)}, None)
    if guid == G.END_EDIT_CURRENT_AREA:
        return ('finishEditingCurrentArea', {'cancel': 'true' if m[:1] == CANCEL_EDIT_MID else 'false'}, None)
    if guid == G.END_EDIT_ROW: return ('endEditRow', {'cancel': 'true' if m[:1] == b'\xe2' else 'false'}, None)
    if guid == G.CHOOSE_FROM_DROP_LIST:   # нативный рекордер пишет его тем же тегом (без method=)
        return ('executeChoiceFromChoiceList', choice_attr(), None)
    if guid == G.GOTO_VALUE:
        return ('gotoValue', {'presentation': str(_synth_dec_int(after(b'\xe0\x4b\x4e')))}, None)
    if guid == G.GOTO_DATE:
        if m[:1] == b'\xf1':
            try: return ('gotoDate', {'date': tc1c.dec_date(m[1:9]).strftime('%Y-%m-%dT%H:%M:%S')}, None)
            except Exception: pass
        return ('gotoDate', {}, None)
    if guid == G.GOTO_ROW:
        attrs = {}
        if len(m) >= 4:
            attrs['direction'] = 'up' if m[3] == 0x81 else 'down'
            if m[1] == 0x82: attrs['switchSelection'] = 'true'
        return ('gotoRow', attrs, rowdesc)
    if guid == G.GO_ONE_LEVEL_DOWN: return ('goOneLevelDown', {}, rowdesc)
    if guid == G.GO_ONE_LEVEL_UP:   return ('goOneLevelUp', {}, rowdesc)
    return None

def _synth_rowdesc(m):
    """Извлечь ВСЕ пары [(колонка, значение)] из middle с ОписаниеСтроки. Пара:
    <c0 | 20 e0> 4b 53 + колонка + eb 53 + значение. None, если описания строки нет."""
    header = b'\x23\x95' + tc1c._GOTOROW_MAPTYPE
    p = m.find(header)
    if p < 0 or p + len(header) >= len(m):
        return None
    i = p + len(header)
    tag = m[i]
    if 0xc1 <= tag <= 0xca:
        count, i = tag - 0xc1, i + 1
    elif tag in (0xcb, 0xcd, 0xcf):
        width = {0xcb: 1, 0xcd: 2, 0xcf: 4}[tag]
        if i + 1 + width > len(m):
            return None
        count = int.from_bytes(m[i + 1:i + 1 + width], 'little')
        i += 1 + width
    else:
        return None
    if count > len(m):
        return None
    out = []
    for index in range(count):
        marker = b'\xc0\x4b\x53' if index == 0 else b'\x20\xe0\x4b\x53'
        if not m.startswith(marker, i):
            return None
        i += len(marker)
        size, col = tc1c._text_at(m, i, compact=False)
        if not size:
            return None
        i += size
        if not m.startswith(b'\xeb\x53', i):
            return None
        i += 2
        if m[i:i+1] in (b'\x8b', b'\x8d', b'\x8f'):
            size = tc1c.value_size(m, i)
            if i + size > len(m):
                return None
            val = str(_synth_dec_int(m[i:i+size]))
        else:
            size, val = tc1c._text_at(m, i, compact=False)
            if not size:
                return None
        out.append((col, val))
        i += size
    return out or None

# Обратная карта GUID->имя и классификация «мутатор» (для контроля покрытия synth).
_GUID2NAME = {v: k for k, v in vars(G).items() if isinstance(v, str) and len(v) == 36}
_SYNTH_READONLY = {'CAN_BE_EXPANDED', 'EXPANDED', 'DROP_LIST_IS_OPEN', 'FIND_DEFAULT_BUTTON',
                   'TITLE_IS_SHOWN', 'TEXT_WITHIN_AREA_BOUNDS', 'INCLUDED_IN_MERGED_AREA',
                   'WAIT_FOR_DROP_LIST_GENERATION', 'UILOG', 'DISCONNECT', 'GET_PROPERTY',
                   'FORM_GET_CURRENT_ITEM',
                   }
def _synth_is_mutator(guid):
    n = _GUID2NAME.get(guid, '')
    if n.startswith('GET_') or n.startswith('CURRENT_'): return False
    return n not in _SYNTH_READONLY

def _synth_unhandled(tracked):
    """Имена вызванных мутаторов, для которых нет обработчика synth (чтобы не терялись молча)."""
    out = []
    for guid, key, mid, kind in tracked:
        if guid in _ui_operations.RECORD_MARKERS or guid==_scenario_checks.STEP:
            continue
        if kind == 'commit' or guid in _SYNTH_WINLEVEL or guid in _SYNTH_COMMIT_ONLY:
            continue      # коммиты, оконные и сессионные команды пишутся отдельными ветками
        if _synth_is_mutator(guid) and _synth_step(guid, key, mid) is None:
            name = _GUID2NAME.get(guid, guid)
            if name not in out:
                out.append(name)
    return out

def _synth_form_id(key):
    m = re.search(r'(?:ManagedForm|UnmanagedForm)\[[^\]]+\]', key or '')
    return m.group(0) if m else (key or '')

def _synth_elem(key):
    ms = re.findall(r'\[([^\[\]]+)\]', key or '')
    return ms[-1] if ms else None

# Оконно-навигационные операции (app-level): пишутся как child <ClientApplicationWindow>, не внутри элемента.
_WINDOW_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]*\[[0-9a-fA-F-]{36}\]$')   # MainFrame[guid]

_SYNTH_WINLEVEL = {G.CLOSE: 'close', G.GOTO_NEXT_WINDOW: 'gotoNextWindow',
                   G.GOTO_PREVIOUS_WINDOW: 'gotoPreviousWindow', G.GOTO_START_PAGE: 'gotoStartPage',
                   G.CLOSE_USER_MESSAGES_PANEL: 'closeUserMessagesPanel'}

# Сессионные команды: ОДИН кадр kind='commit' (не вторая половина пары action+commit) и
# nil-получатель. Пишутся как child <ClientApplicationWindow> — иначе теряются целиком,
# а сценарий «задать результат файлового диалога -> сохранить в файл» невоспроизводим.
_SYNTH_COMMIT_ONLY = {G.SET_FILE_DIALOG_RESULT: 'setFileDialogResult',
                      G.CLEAR_FILE_DIALOG_RESULT: 'clearFileDialogResult'}

def _synth_fdr(m):
    """setFileDialogResult из middle (см. mk_set_file_dialog_result) -> (атрибуты, имена файлов).
    Истина -> e2 <ИндексФильтра> <ЧислоИмён> <имя1 d_> <имя2..N 9_>; Ложь -> e1 81 82 c1."""
    if m[:1] != b'\xe2':
        return {'result': 'false'}, []
    numbers = []; i = 1
    for _ in range(2):
        if i < len(m) and 0x81 <= m[i] <= 0x8a:
            numbers.append(m[i] - 0x81); i += 1
        else:
            size = tc1c.value_size(m, i)
            if not size or i + size > len(m) or m[i] not in (0x8b, 0x8d, 0x8f):
                raise ValueError('Invalid file-dialog integer')
            numbers.append(_synth_dec_int(m[i:i + size])); i += size
    a = {'result': 'true', 'filterIndex': str(numbers[0])}
    count = numbers[1]
    names = []
    while len(names) < count and i < len(m):
        nm = _synth_dec_str(m[i:])
        step = tc1c.value_size(m, i)      # длина имени в кадре зависит от тега (ASCII/UTF-16)
        if not nm or not step:
            break
        names.append(nm)
        i += step
    return a, names

# Действия, после которых платформа задаёт модальный вопрос Да/Нет (на него отвечает
# _answer_confirm_dialog). Ответ пользователя сохраняем атрибутом confirm у САМОГО действия.
_CONFIRM_ACTIONS = {G.DELETE_ROW, G.COPY_ROW, G.SWITCH_ROW_DELETE_MARK, _DELETE_SELECTED_STEP}
_DLG_BUTTON_RE = re.compile(r'\.Group\[Buttons\]\.Button\[Button(\d)\]')

def _synth_confirms(tracked):
    """Клик по кнопке модального «Да/Нет» -> ответ на предыдущее действие.
    Возврат ({индекс действия: 'true'/'false'/'none'}, {индексы кликов-ответов}): сам клик
    отдельным шагом не пишется, иначе replay нажимал бы кнопку уже закрытого диалога.
    Ответа не было (confirm=None — быстрый путь без обработки диалога) -> пишем 'none', иначе
    воспроизведение подтвердит операцию, которую запись не подтверждала."""
    conf = {}; drop = set(); pending = None
    strict_policy = 0
    answer_target = None
    for i, (guid, key, mid, kind) in enumerate(tracked):
        if guid == _ui_operations.RECORD_START:
            strict_policy += 1
            continue
        if guid == _ui_operations.RECORD_END:
            strict_policy = max(0, strict_policy-1)
            answer_target = None
            continue
        if guid == _ui_operations.RECORD_ANSWER:
            answer_target = key
            if pending is not None:
                conf[pending] = 'none'
                pending = None
            continue
        if guid == _ui_operations.RECORD_FORM:
            continue
        if kind == 'commit':
            continue
        if answer_target is not None and guid == G.CLICK and key == answer_target:
            drop.add(i)
            answer_target = None
            continue
        if strict_policy and (guid == G.CLOSE or guid in _CONFIRM_ACTIONS):
            conf[i] = 'none'
            pending = None
            continue
        if guid == G.CLOSE:
            pending = i
            continue
        m = _DLG_BUTTON_RE.search(key or '') if guid == G.CLICK else None
        if m and pending is not None:
            if tracked[pending][0] == G.CLOSE and m.group(1) not in ('0', '1'):
                pending = None
                continue
            conf[pending] = 'true' if m.group(1) == '0' else 'false'   # Button0=Да, Button1=Нет
            drop.add(i); pending = None
            continue
        if pending is not None and tracked[pending][0] == G.CLOSE and _synth_is_mutator(guid):
            pending = None
        if _synth_step(guid, key, mid) is not None:      # чтения (обход дерева) шаг не сбрасывают
            if guid in _CONFIRM_ACTIONS:
                pending = i; conf[i] = 'none'            # перепишется, если ответ последует
            else:
                pending = None
    return conf, drop

def _synth_uilog(tracked, *, locators=None, confirmed_answer=None):
    """Построить uilog XML из списка (guid, key, middle) отправленных команд."""
    from xml.sax.saxutils import quoteattr
    parsed = []
    form_names = {}
    confirms, dlg_clicks = _synth_confirms(tracked)
    if confirmed_answer is not None:
        close, click, answer = confirmed_answer
        confirms[close] = answer
        dlg_clicks.add(click)
    for i, (guid, key, mid, kind) in enumerate(tracked):
        if guid == _ui_operations.RECORD_FORM:
            form_names[key] = mid.decode('utf-8')
            continue
        if guid in _ui_operations.RECORD_MARKERS or (kind == 'commit' and guid not in _SYNTH_COMMIT_ONLY) or i in dlg_clicks:
            continue            # второй кадр пары action+commit / ответ на модальный вопрос
        if guid in _SYNTH_COMMIT_ONLY:
            attrs, files = _synth_fdr(mid or b'') if guid == G.SET_FILE_DIALOG_RESULT else ({}, [])
            parsed.append({'winnav': _SYNTH_COMMIT_ONLY[guid], 'attrs': attrs,
                           'children': [('File', {'name': f}) for f in files]}); continue
        if guid == G.CHOOSE_USER_MESSAGE:
            parsed.append({'winnav': 'chooseUserMessage', 'attrs': {'text': _synth_dec_str(mid)}})
            continue
        if guid in (_selection_recording.STEP,_scenario_checks.STEP):
            parsed.append({'winnav': _selection_recording.TAG if guid==_selection_recording.STEP else _scenario_checks.TAG, 'attrs': {'payload': mid.decode('utf-8')}})
            continue
        if guid==_batches.CHECKED_STEP and mid.startswith(b'guarded:'):
            tag,attrs,_=_synth_step(guid,key,mid)
            parsed.append(dict(winnav=tag,attrs=attrs))
            continue
        if guid in _SYNTH_WINLEVEL:
            attrs = {'native': 'true'} if guid == G.CLOSE and mid == b'\xe2' else {}
            if guid == G.CLOSE and (mid or b'').startswith(b'window:'):
                attrs = json.loads(mid[7:].decode('utf-8'))
            if guid == G.CLOSE and i in confirms:
                attrs['confirm'] = confirms[i]
            parsed.append({'winnav': _SYNTH_WINLEVEL[guid],
                           'attrs': attrs}); continue
        if guid == G.ACTIVATE and _WINDOW_KEY_RE.match(key or ''):
            # активизация ОКНА: элемента с именем-UUID окна на форме нет, шаг оконный
            parsed.append({'winnav': 'activateWindow', 'attrs': {}}); continue
        if guid == G.EXECUTE_COMMAND:
            parsed.append({'wincmd': _synth_dec_str(mid)}); continue
        st = _synth_step(guid, key, mid)
        if not st: continue
        tag, attrs, fields = st
        if i in confirms:
            attrs = dict(attrs); attrs['confirm'] = confirms[i]
        form_path = form_name = None
        if guid in (G.DELETE_VIEW_STATUS_ITEM, G.EXPAND_GROUP, G.COLLAPSE_GROUP):
            form_key = _batches.native_owner(sys.modules[__name__],key)
            if form_key:
                form_path = key[len(form_key):]
                form_name = form_names.get(form_key)
        object_url = None
        if locators and key:
            owner = _batches.native_owner(sys.modules[__name__],key)
            form_name = form_name or locators.get(owner)
            object_url = locators.get(key.split('.',1)[0])
        parsed.append({'form': _synth_form_id(key), 'elem': _synth_elem(key),
                       'form_path': form_path, 'form_name': form_name,
                       'object_url': object_url,
                       'ci_path': key.split('.CI.', 1)[1] if _key_class(key) == 'CIButton' and '.CI.' in key else None,
                       # таблица — это САМА цель, а не любой предок: строка поиска живёт по адресу
                       # Table[Список].Additional[…] и таблицей не является
                       'table': bool(re.search(r'\.Table\[[^\]]+\]$', key or '')),
                       'tag': tag, 'attrs': attrs, 'fields': fields,
                       # получатель — сама форма: элемента с таким именем (UUID формы) не существует
                       'formlevel': bool(re.search(r'(?:ManagedForm|UnmanagedForm)\[[^\]]+\]$', key or ''))})
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<uilog xmlns:d1p1="http://v8.1c.ru/8.3/uilog">']
    st = {'win': False, 'form': object(), 'elem': None, 'etag': None}
    def close_elem():
        if st['elem'] is not None:
            out.append('\t\t\t</%s>' % st['etag']); st['elem'] = None; st['etag'] = None
    def close_win():
        close_elem()
        if st['win']:
            out.append('\t\t</Form>'); out.append('\t</ClientApplicationWindow>'); st['win'] = False
        st['form'] = object()
    for p in parsed:
        if p.get('winnav') or ('wincmd' in p):
            close_elem()
            if not st['win']:
                out.append('\t<ClientApplicationWindow caption="">'); out.append('\t\t<Form title="">'); st['win'] = True
            out.append('\t\t</Form>')
            if 'wincmd' in p:
                out.append('\t\t<executeCommand command=%s/>' % quoteattr(p['wincmd']))
            else:
                astr = ''.join(' %s=%s' % (k, quoteattr(str(v))) for k, v in (p.get('attrs') or {}).items())
                kids = p.get('children') or []
                if kids:
                    out.append('\t\t<%s%s>' % (p['winnav'], astr))
                    for ktag, kattrs in kids:
                        out.append('\t\t\t<%s%s/>' % (ktag, ''.join(
                            ' %s=%s' % (kk, quoteattr(str(kv))) for kk, kv in kattrs.items())))
                    out.append('\t\t</%s>' % p['winnav'])
                else:
                    out.append('\t\t<%s%s/>' % (p['winnav'], astr))
            out.append('\t</ClientApplicationWindow>')
            st['win'] = False; st['form'] = object(); continue
        if p['form'] != st['form'] or p['form_name'] != st.get('form_name'):
            close_win()
            form_name = ' form_name=%s' % quoteattr(p['form_name']) if p['form_name'] else ''
            url = ' objectUrl=%s' % quoteattr(p['object_url']) if p.get('object_url') else ''
            out.append('\t<ClientApplicationWindow caption=""%s>' % url); out.append('\t\t<Form title=""%s>' % form_name)
            st['win'] = True; st['form'] = p['form']
            st['form_name'] = p['form_name']
        if p.get('formlevel') or p['tag'] == 'executeChoiceFromList':
            close_elem()   # действие уровня ФОРМЫ — прямой child <Form>, не внутри элемента
            astr = ''.join(' %s=%s' % (k, quoteattr(str(v))) for k, v in (p['attrs'] or {}).items())
            out.append('\t\t\t<%s%s/>' % (p['tag'], astr)); continue
        etag = 'FormTable' if p['table'] else 'FormField'
        if p['tag']=='deleteViewStatusItem' and p['form_path']:
            etag = 'FormItemAddition'
        if (p['elem'] != st['elem'] or etag != st['etag'] or p.get('ci_path') != st.get('ci_path')
                or p['form_path'] != st.get('form_path')):
            close_elem()
            locator = ' ciPath=%s' % quoteattr(p['ci_path']) if p.get('ci_path') else ''
            if p['form_path']:
                locator += ' formPath=%s' % quoteattr(p['form_path'])
            out.append('\t\t\t<%s name=%s%s>' % (etag, quoteattr(p['elem'] or ''), locator))
            st['elem'] = p['elem']; st['etag'] = etag; st['ci_path'] = p.get('ci_path')
            st['form_path'] = p['form_path']
        astr = ''.join(' %s=%s' % (k, quoteattr(str(v))) for k, v in (p['attrs'] or {}).items())
        if p['fields']:
            out.append('\t\t\t\t<%s%s>' % (p['tag'], astr))
            for ft, fc in p['fields']:
                out.append('\t\t\t\t\t<Field title=%s cellText=%s/>' % (quoteattr(ft), quoteattr(fc)))
            out.append('\t\t\t\t</%s>' % p['tag'])
        else:
            out.append('\t\t\t\t<%s%s/>' % (p['tag'], astr))
    close_win()
    out.append('</uilog>')
    return '\n'.join(out)

# Операции, меняющие состояние формы, но не попадающие в НАТИВНУЮ запись при прямом вызове.
# tc_record_finish вернёт их в lost_actions (актуально для mode='native'; в 'synth' они попадают в сценарий).
_NONREC_MUTATORS = {
    G.SET_ORDER: 'set_order', G.CHANGE_ROW: 'change_row',
    G.WRITE_CONTENT_TO_FILE: 'write_content_to_file',
    G.SET_FILE_DIALOG_RESULT: 'set_file_dialog_result', G.CLEAR_FILE_DIALOG_RESULT: 'clear_file_dialog_result',
}

# Журнал наблюдений сеанса записи. Хранится ОТДЕЛЬНО от _track: там протокольные кадры, здесь —
# что показало наблюдение. Учитываются только логические операции из _VERIFY_ACTIONS (57 из 128);
# execute_command, оконные/сессионные операции и run_scenario сюда не попадают вовсе.
_REC_SCOPE = ('учитываются только мутирующие действия с проверкой цели; execute_command, '
              'оконные и сессионные операции, а также run_scenario не учитываются')

def _rec_note(action, key, obs, changed):
    """Записать наблюдение вызова, если идёт запись сценария и она не на паузе."""
    log = _state.get('rec_obs')
    if log is None:
        return
    log.append({'call': len(log) + 1, 'action': action, 'target': key,
                'observed': obs, 'changed': changed})


def _native_composite_begin(c, action='read_rows'):
    """Keep native events around a composite whose cleanup 1C does not record.

    Close the preceding native fragment before changing selection. Capture the composite
    from its actual accepted commands, then restart native recording. This avoids matching
    or rewriting similar table actions in an unrelated part of the native log.
    """
    if not (_state.get('rec_active') and _state.get('rec_mode') == 'native'
            and c._track is not None):
        return None
    if _state.get('rec_native_stopped') or _state.get('rec_check_recording_unknown') or _state.get('rec_unknown'):
        if _batches._NATIVE_RECORD_OWNER.get() is c:
            # The active batch captures nested commands in its own fragment.
            return None
        raise _CellEditFailure('Finish or cancel the interrupted recording before continuing.',
                               {'code': 'recording_incomplete'})
    try:
        def accept(r,late):
            _state['rec_native_stopped']=True
            xml=tc1c.extract_uilog(_body(r))
            if xml is None:return dict(ok=False,code='recording_incomplete',error='The native recording reply did not contain a valid scenario.')
            _state.setdefault('rec_native_parts',[]).append(xml)
            if late:_state.setdefault('rec_native_errors',[]).append(action)
            return dict(ok=True)
        r=_scenario_recording.control(sys.modules[__name__],c,'finish',accept)
        _cell_step(r,'The preceding scenario fragment could not be captured.')
        if getattr(_state.get('rec_budget'),'overflow',False):
            raise _CellEditFailure('The recording storage limit was reached.',{'code':'recording_incomplete'})
        return len(c._track)
    except Exception:
        _state.setdefault('rec_native_errors', []).append(action)
        raise


def _native_composite_end(c, mark, action='read_rows'):
    try:
        budget=_state.get('rec_budget');work=(budget.size*6+4096) if budget else 0
        if budget and (budget.overflow or not _scenario_recording.reserve(budget.registry,work)):
            budget.overflow=True
            raise _CellEditFailure('The recording storage limit was reached.',{'code':'recording_incomplete'})
        try:_state.setdefault('rec_native_parts', []).append(_synth_uilog(c._track[mark:]))
        finally:
            if budget:_scenario_recording.release(budget.registry,work)
        def accept(r,late):
            _state.pop('rec_native_stopped',None)
            return dict(ok=True)
        r=_scenario_recording.control(sys.modules[__name__],c,'start',accept)
        _cell_step(r, 'Native recording could not be restarted.')
    except Exception:
        _state.setdefault('rec_native_errors', []).append(action)
        raise


def _join_uilogs(parts):
    import xml.etree.ElementTree as ET
    root = ET.Element('uilog')
    for part in parts:
        if part:
            try:
                fragment = ET.fromstring(part)
            except ET.ParseError as exc:
                raise ValueError('Invalid scenario fragment.') from exc
            if fragment.tag.rsplit('}', 1)[-1] != 'uilog':
                raise ValueError('Unexpected scenario fragment root.')
            root.extend(fragment)
    return ET.tostring(root, encoding='unicode', xml_declaration=True)

@_action('tc_scenario')
def tc_record_start(mode: typing.Literal['native', 'synth'] = None, record_checks: StrictBool = False,
                    path: str = None, keep_steps: StrictInt = None) -> dict:
    """Record UILOG in synth (Testpilot actions) or native (platform, including manual input). path saves a
    draft. Continue a draft with the same path and keep_steps; replay the needed range separately.
    record_checks preserves explicit assertions.

    Details:
    TC1C_RECORD_MODE configures the default. Draft writes during synth, at Finish for native. A continuation
    keeps its recorded prefix of complete steps. Recordings can be incomplete even when the application
    action succeeded."""
    invalid = _scenario_uilog.arguments_error(sys.modules[__name__],'record_start',locals())
    return invalid or _record_start(mode, record_checks, compatible=False,path=path,keep_steps=keep_steps)


def _record_start(mode=None, record_checks=False, *, compatible=True,path=None,keep_steps=None):
    c, error = _need_ver(TOOL_MIN_VERSION['tc_record_start'])
    if error:return error
    if mode is None and keep_steps is None:mode = 'native' if os.environ.get('TC1C_RECORD_MODE','').lower()=='native' else 'synth'
    if mode not in (None,'native','synth') or type(record_checks) is not bool:
        return dict(ok=False,code='invalid_arguments',error='Use mode=native or synth and a boolean record_checks.')
    return _scenario_recording.start(sys.modules[__name__],c,mode,record_checks,compatible=compatible,
                                     path=path,keep_steps=keep_steps)


@_action('tc_scenario')
def tc_record_status() -> dict:
    """Read the manager's recording state without querying 1C: idle, recording, paused,
    interrupted or unknown. Reports capture_id and last_capture_id, not the XML."""
    return _scenario_recording.info(_state.data())


@_action('tc_scenario')
def tc_record_get_result(capture_id: str = None, path: str = None) -> dict:
    """Retrieve the last completed recording without sending Finish again. Optional capture_id must select that
    result (or an explicitly requested recoverable provisional capture). path saves the same XML on the
    manager; omit it to return uilog.

    Details:
    Retained until replaced or disconnected. Incomplete/provisional results remain incomplete."""
    state=_state.data()
    with _scenario_recording.snapshot_view(state,capture_id,allow_provisional=True) as out:
        return _scenario_recording.publish(sys.modules[__name__],state,out,path) if 'capture_id' in out else out


def _native_record_losses(tracked, covered, xml):
    # An uncorrelated native event elsewhere in the XML is not
    # proof of a particular accepted command. Exact composite fragments are
    # witnessed separately; all remaining uncertain occurrences retain loss.
    return list(dict.fromkeys(_NONREC_MUTATORS[g] for i,(g,key,mid,kind) in enumerate(tracked)
                  if g in _NONREC_MUTATORS and kind==('commit' if g in _SYNTH_COMMIT_ONLY else 'action')
                  and not any(a<=i<b for a,b in covered)))


def _assemble_recording(c, result, *, confirmed, provisional=False):
    """Build captured material only from the existing accepted track and native parts."""
    state=_state.data();mode=state.get('rec_mode','native');budget=state.get('rec_budget')
    track=state.get('rec_track')
    if track is None:track=c._track if c._track is not None else state.get('rec_paused_track') or []
    parts=state.get('rec_native_parts',[]);errors=list(state.get('rec_native_errors',[]));covered=state.get('rec_native_covered',[])
    stopped=state.get('rec_native_stopped',False);raw=_body(result)
    obs=state.get('rec_obs')
    if obs is None:obs=state.get('rec_obs_paused') or []
    capture=state.get('rec_capture_id')
    if not capture:
        import uuid
        capture='r'+uuid.uuid4().hex;state['rec_capture_id']=capture
    work=(budget.size*6+len(raw)*5+4096) if budget else 0
    acquired=not budget or _scenario_recording.reserve(budget.registry,work)
    xml=None;fragments=None;lost=[]
    try:
        if not acquired:
            errors.append('resource_limit');fragments=list(parts) if parts else None
        else:
            native=None
            try:
                native=tc1c.extract_uilog(raw)
                if mode=='native' and native is None and not stopped:errors.append('native_uilog')
                if mode=='synth':
                    xml=_synth_uilog(track);lost=_synth_unhandled(track)
                else:
                    xml=native
                    if parts:xml=_join_uilogs([*parts,native])
                    lost=_native_record_losses(track,covered,xml)
                if xml is not None:
                    import xml.etree.ElementTree as ET
                    if ET.fromstring(xml).tag.rsplit('}',1)[-1]!='uilog':raise ValueError('Unexpected recording root.')
            except Exception:
                errors.append('invalid_recording_xml')
                fragments=[part for part in ([xml] if xml is not None else [*parts,native]) if part is not None]
                xml=None
        if budget and budget.overflow:errors.append('resource_limit')
        lost.extend(a for a in dict.fromkeys([*state.get('rec_known_losses',[]),*errors]) if a not in lost)
        seen=[e for e in obs if e['changed'] is not None]
        out=dict(ok=bool(confirmed and result.get('ok') and not errors and xml is not None),
                 capture_id=capture,mode=mode,record_checks=bool(state.get('rec_record_checks')),
                 finish_confirmed=confirmed,recording_complete=bool(confirmed and not lost and xml is not None),
                 lost_actions=lost,no_effect=[e for e in obs if e['changed'] is False],
                 readback='on' if READBACK else 'off',observed=len(seen),not_observed=len(obs)-len(seen),scope=_REC_SCOPE,
                 uilog=xml)
        if fragments is not None:out['uilog_fragments']=fragments
        if errors or xml is None:out.update(ok=False,code='recording_incomplete',error='Some actions could not be recorded completely; inspect lost_actions before replay.')
        if provisional:
            out.update(ok=False,provisional=True,code='finish_not_confirmed',finish_confirmed=False,
                       recording_complete=False,error='The platform did not confirm completion. The original recording state is retained.',
                       finish_error={k:v for k,v in result.items() if k!='raw'})
        return out
    finally:
        if budget and acquired:_scenario_recording.release(budget.registry,work)


@_action('tc_scenario')
def tc_record_finish(path: str = None) -> dict:
    """Finish a UILOG capture; return uilog or save it at a manager path. Retains one last result for
    record_get_result, even if saving the file fails.

    Details:
    lost_actions/recording_complete describe known coverage, not proof of every application effect. An
    unconfirmed finish preserves the existing capture and may return provisional XML; do not issue another
    Finish while unknown."""
    c=_need();state=_state.data();S=sys.modules[__name__]
    writer=state.get('rec_draft')
    status=_scenario_recording.status(state)
    if status=='idle':return dict(ok=False,code='not_recording',error='not recording: it was already finished or never started. Use record_get_result for the last result.')
    if status=='unknown':
        result=dict(ok=False,code='recording_state_unknown',error='The recording completion is not confirmed. Inspect record_status or cancel explicitly after recovery.')
        if writer is not None:
            return dict(result,draft=writer.summary)
        if state.get('rec_active') and (state.get('rec_track') is not None or getattr(c,'_track',None) is not None or state.get('rec_native_parts')):
            out=_assemble_recording(c,result,confirmed=False,provisional=True)
            if out.get('uilog') is not None or out.get('uilog_fragments'):
                _scenario_recording.store(S,state,out,provisional=True)
            return out
        return result
    def accepted(result,late):
        try:
            try:
                out=(_scenario_draft_capture.finish(S,c,result) if writer is not None
                     else _assemble_recording(c,result,confirmed=True))
            except Exception as exc:
                out=dict(ok=False,code='recording_incomplete',error='The capture ended but could not be assembled: '+str(exc),
                         capture_id=state.get('rec_capture_id') or 'r'+uuid.uuid4().hex,
                         mode=state.get('rec_mode'),record_checks=bool(state.get('rec_record_checks')),
                         finish_confirmed=True,recording_complete=False,lost_actions=['recording_assembly'],uilog=None)
                if writer is not None:out['draft']=writer.summary
            _scenario_recording.store(S,state,out)
        finally:
            # An accepted native Finish has already ended the capture, even
            # when the local XML or retention cannot be produced.
            _scenario_recording.reset(state)
        return out if late else _scenario_recording.publish(S,state,out,path)
    def provisional(result,late=False):
        if writer is not None:
            return dict(ok=False,code='finish_not_confirmed',finish_confirmed=False,recording_complete=False,
                        error='The platform did not confirm completion. The scenario draft is available for inspection.',
                        draft=writer.summary)
        out=_assemble_recording(c,result,confirmed=False,provisional=True)
        if out.get('uilog') is not None or out.get('uilog_fragments'):
            _scenario_recording.store(S,state,out,provisional=True)
        return out if late else _scenario_recording.publish(S,state,out,path)
    if state.get('rec_native_stopped'):
        return accepted(dict(ok=False,raw=b''),False)
    return _scenario_recording.control(S,c,'finish',accepted,rejected=provisional,unknown=provisional)


@_action('tc_scenario')
def tc_record_pause() -> dict:
    """Pause the active recording; keep the already recorded actions."""
    return _scenario_recording.pause_resume(sys.modules[__name__],_need(),'pause')


@_action('tc_scenario')
def tc_record_resume() -> dict:
    """Resume the paused recording without discarding earlier actions."""
    return _scenario_recording.pause_resume(sys.modules[__name__],_need(),'resume')


@_action('tc_scenario')
def tc_record_cancel() -> dict:
    """Cancel the active recording, not the last completed result. An unknown native state
    may be cancelled only when its original transport is settled."""
    return _scenario_recording.cancel(sys.modules[__name__],_need())


# ====================== сценарий: навигация формы ===========================
# ============ чтение детей, обход для внутренних операций и нативный поиск ============
def _read_children(c, key, *, observed=False):
    """Preserve traversal failures except the native ordinary-form leaf case."""
    try:
        return c.send_cmd(G.GET_CHILD_OBJECTS, key, kind='read', middle=CHILD_MIDDLE)
    except tc1c.OperationError as exc:
        if exc.status not in (7, 17) or _key_class(key) not in ('Button', 'EditField'):
            raise
        parent = _collection_parent(key)
        while parent and _key_class(parent) != 'UnmanagedForm':
            parent = _collection_parent(parent)
        # The native manager returns an empty collection for these leaves locally.
        # A caller-supplied address still needs membership verification.
        if exc.status == 7:
            # Ordinary table label columns report ObjectNotFound for child enumeration,
            # while their native GetChildObjects returns []. Recheck membership first.
            if not parent or _key_class(key) != 'EditField':
                raise
            live = _ref_live_object(c, key)
            if not live or live.get('type') != 'LabelField':
                raise
            return {'ok': True, 'raw': b''}
        if parent and (observed or _ref_live_object(c, key) is not None):
            return {'ok': True, 'raw': b''}
        raise


def _walk_tree(c, root_key=None):
    """Все подчинённые объекты (рекурсивно) от root_key (или активного окна)."""
    start = root_key or _window(c)['key']
    if not start:
        return []
    seen = {start}; out = []; stack = [start]
    while stack:
        key = stack.pop()
        r = _read_children(c, key, observed=key != start)
        if not r.get('ok'):
            raise RuntimeError('Could not read the complete element tree; retry the search.')
        for it in _coll(r, key):
            k = it.get('key')
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(it); stack.append(k)
    return out

def _answer_confirm_dialog(c, confirm=True, max_wait=5.0, *, question_guard=None):
    """Ответить на модальный вопрос Да/Нет, если он появился после действия.
    Активное окно диалога (заголовок «1С:Предприятие») содержит Group[Buttons] с
    Button[Button0]=Да, Button[Button1]=Нет (заголовки в коллекции пусты — матч по ИМЕНИ).
    confirm=True → Да (Button0), иначе Нет (Button1).
    Возврат ПАРОЙ ('Да'/'Нет' либо None, текст вопроса либо None): текст вопроса лежит в
    Decoration[Message] того же дерева, и добывать его отдельным обходом значило бы спрашивать
    дважды об одном. Обход материализуется целиком, потому что декорация с вопросом стоит в дереве
    ПОСЛЕ кнопок; окно диалога маленькое и фиксированное."""
    import time as _t
    if tc1c.UI_COMPOSITION.get() is not None:
        if confirm is not None:
            _ui_operations.fail('unexpected_dialog','Use the explicit answer_dialog operation.')
        # Deletion-mark handlers may pass None to read the question only.
        items = list(_walk_tree(c))
        return None, next((it.get('title') for it in items if it.get('name')=='Message' and it.get('class')=='Decoration'), None)
    want = 'Button0' if confirm else 'Button1'
    deadline = _t.time() + max_wait
    while _t.time() < deadline:
        _state['window_key'] = None                   # активное окно могло смениться на диалог
        items = list(_walk_tree(c))
        question = next((it.get('title') for it in items
                         if it.get('name') == 'Message' and it.get('class') == 'Decoration'
                         and it.get('title')), None)
        if question_guard is not None:
            if confirm is None:
                return None, question
            want = 'Button0' if confirm is True and question_guard(question) else 'Button1'
        for it in items:
            k = it.get('key') or ''
            if it.get('name') == want and '.Group[Buttons].Button[' in k:
                # та же проверка цели, что в MCP-пути и в воспроизведении: адрес взят обходом
                # дерева, но диалог мог закрыться между обходом и кликом — тогда ждём дальше
                if _verify_target(c, k, it.get('handle'))[0] == 'absent':
                    break
                for kind in ('action', 'commit'):
                    c.send_cmd(G.CLICK, k, kind=kind, middle=b'', handle=it.get('handle'))
                _scenario_draft_capture.answered(sys.modules[__name__],c,k,question)
                _state['window_key'] = None
                return ('Да' if want == 'Button0' else 'Нет'), question
        _t.sleep(0.3)
    _state['window_key'] = None
    return None, None

def _name_matcher(pattern):
    """Шаблон имени со знаками подстановки * ? -> регэксп (без учёта регистра)."""
    if not pattern:
        return None
    rx = '^' + re.escape(pattern).replace(r'\*', '.*').replace(r'\?', '.') + r'\Z'
    return re.compile(rx, re.IGNORECASE | re.DOTALL)

def _search_objects(c, root_key=None, *, strict=False):
    """Одна попытка нативного FindObjects; фильтры MCP применяются к этому ответу."""
    _element_search.clear_trace()
    application = root_key is _APPLICATION_ROOT
    transport = _html_response.transport_stamp(c) if application else None
    start = None if application else root_key or _window(c)['key']
    if not start and not application:
        return []
    windows = []
    if application:
        # An unfiltered native application search returns form elements, but omits
        # the windows returned by its typed window search. Include the root collection
        # so local class/title filtering cannot silently lose those native targets.
        r = c.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=CHILD_MIDDLE)
        if not r.get('ok'):
            raise RuntimeError('Could not read application windows; retry the search.')
        windows_raw = r['raw']
        windows = _coll(r)
    r = c.send_cmd(G.GET_CHILD_OBJECTS, start, kind='read', middle=FIND_MIDDLE)
    if not r.get('ok'):
        raise RuntimeError('Could not read the search result; retry the search.')
    if strict:
        return _remember_handles(_form_observation.decode_structure(r['raw'], start), replace_observed=True)
    _element_search.capture(start, r['raw'], windows_raw if application else None)
    _form_observation.record_structure(start, r['raw'])
    if application and _execution.get() is None and not _code_execution.internal_access(c):
        objects = tc1c.decode_collection(r['raw'], start)
        _code_execution.observe_service(sys.modules[__name__], c, objects, transport=transport)
        elements = _remember_handles(objects)
    else:
        elements = _coll(r, start)
    seen = {start}; out = []
    for item in windows + elements:
        key = item.get('key')
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return _code_execution.filter_objects(c, out)


def _find(c, name=None, cls=None, type=None, root_key=None, title=None, seen_classes=None,
          seen_types=None):
    """Объекты нативного поиска по критериям. seen_classes/seen_types (если переданы set)
    наполняются из того же ответа: диагностика не выполняет дополнительный поиск."""
    nm = _name_matcher(name); tm = _name_matcher(title)
    res = []
    for it in _search_objects(c, root_key):
        if seen_classes is not None and it.get('class'):
            seen_classes.add(it['class'])
        if seen_types is not None and it.get('type'):
            seen_types.add(it['type'])
        if cls and it.get('class') != cls:
            continue
        if type and it.get('type') != type:
            continue
        if nm and not nm.match(it.get('name') or ''):
            continue
        if tm and not tm.match(it.get('title') or ''):
            continue
        row = {k: it.get(k) for k in ('key', 'handle', 'name', 'class', 'type', 'title')}
        # form_name добавляется ОТДЕЛЬНО и только при наличии ключа: у прочих классов его нет, и
        # общий it.get поставил бы null в каждую строку каждой выдачи. Способ сборки остальных
        # шести полей не трогаем — иначе изменились бы и ответы, где ни одной формы нет
        for field in ('form_name', 'url', 'home_page', 'is_main'):
            if field in it:
                row[field] = it[field]
        res.append(row)
    return res

def _find_wait(c, name=None, cls=None, type=None, root_key=None, title=None, timeout=0,
               seen_classes=None, seen_types=None):
    """_find с повтором до timeout секунд (0 — один проход): объект может появиться не сразу.
    seen_classes (если передан set) накапливает классы, встреченные ЗА ВРЕМЯ ожидания, — чтобы
    диагностика опиралась на его наблюдения, а не на отдельный обход после таймаута."""
    import time as _t
    deadline = _t.time() + max(timeout or 0, 0)
    while True:
        res = _find(c, name, cls, type, root_key, title, seen_classes=seen_classes,
                    seen_types=seen_types)
        if res or _t.time() >= deadline:
            return res
        _t.sleep(0.5)

@_action('tc_find')
def tc_find_objects(name: str = None, cls: str = None, type: str = None, root_key: str = None,
                    title: str = None, timeout: int = 0,
                    scope: typing.Literal['window', 'application'] = 'window',
                    limit: int = None, cursor: str = None, visible_only: StrictBool = False) -> dict:
    """Find UI objects by name/title (* and ?), cls or type. root_key defaults to the active window;
    scope="application" omits the root. visible_only uses effective form/page visibility. limit pages
    results; continue with next_cursor as cursor. Empty matches can be valid.

    Details:
    Class is the test object class and type the platform kind. timeout retries until any match; 0 reads once.
    Diagnostics list observed classes/types and can suggest spellings or addresses. Windows/command buttons
    may include url. limit=1..1000; no limit returns all. Pages report total/has_more/next_cursor and retain
    the original result for 5 minutes; elements can go stale. Use cursor alone plus connection_id when
    needed. complete=false if requested visibility or scope is unknown."""
    if bad := _element_observation.public_error('find_objects', locals()):
        return bad
    c = _need()
    try:
        _find_pages.validate(limit, cursor, (name, cls, type, root_key, title,
                                           timeout if timeout else None, scope if scope != 'window' else None,
                                           True if visible_only else None))
        if cursor is not None:
            return _find_pages.for_client(c).resume(cursor, client=c)
    except _find_pages.Failure as exc:
        return dict(ok=False, code=exc.code, error=str(exc))
    if scope not in ('window', 'application') or (scope == 'application' and root_key):
        return {'ok': False, 'code': 'invalid_argument',
                'error': 'Use scope=application without a search root, or scope=window with an optional root.'}
    if visible_only:
        return _element_search.run(sys.modules[__name__], c, action='find_objects', name=name, cls=cls,
            type=type, root_key=root_key, title=title, scope=scope, timeout=timeout, visible_only=True, limit=limit)
    if scope == 'application':
        root_key = _APPLICATION_ROOT
    seen_c = set() if cls else None
    seen_t = set() if type else None
    with _element_search.trace() as evidence:
        objs = _find_wait(c, name, cls, type, root_key, title, timeout,
                          seen_classes=seen_c, seen_types=seen_t)
    out = {'ok': True, 'objects': objs}
    if not objs:
        # пустой результат — не ошибка, но и не ответ: без диагностики опечатка в фильтре
        # неотличима от объекта, который ещё не появился
        diag = _empty_find_diag(cls, type, seen_c, seen_t)
        detail = diag.pop('error_detail', None)
        if detail:
            out['note'] = 'nothing matched: ' + detail
        out.update(diag)
        out.update(_element_search.suggestions_from_trace(c, evidence, dict(
            (k, v) for k, v in dict(name=name, title=title, cls=cls, type=type).items() if v)))
    if limit is not None:
        try:
            return _find_pages.for_client(c).start(out, limit)
        except _find_pages.Failure as exc:
            return dict(ok=False, code=exc.code, error=str(exc))
    return out

@_action('tc_find')
def tc_find_object(name: str = None, cls: str = None, type: str = None, root_key: str = None,
                   title: str = None, timeout: int = 0,
                   scope: typing.Literal['window', 'application'] = 'window',
                   visible_only: StrictBool = False, require_unique: StrictBool = False) -> dict:
    """Find the first UI object matching name/title/cls/type (AND). require_unique=true rejects multiple or
    unproved matches. visible_only uses effective form/page visibility.

    Details:
    Same filters and diagnostics as find_objects. ambiguous_object lists up to five candidates when
    uniqueness cannot be proved."""
    if bad := _element_observation.public_error('find_object', locals()):
        return bad
    c = _need()
    if scope not in ('window', 'application') or (scope == 'application' and root_key):
        return {'ok': False, 'code': 'invalid_argument',
                'error': 'Use scope=application without a search root, or scope=window with an optional root.'}
    if visible_only or require_unique:
        return _element_search.run(sys.modules[__name__], c, action='find_object', name=name, cls=cls,
            type=type, root_key=root_key, title=title, scope=scope, timeout=timeout,
            visible_only=bool(visible_only), require_unique=bool(require_unique))
    if scope == 'application':
        root_key = _APPLICATION_ROOT
    seen_c = set() if cls else None
    seen_t = set() if type else None
    with _element_search.trace() as evidence:
        res = _find_wait(c, name, cls, type, root_key, title, timeout,
                         seen_classes=seen_c, seen_types=seen_t)
    out = {'ok': bool(res), 'object': res[0] if res else None}
    if not res:
        diag = _empty_find_diag(cls, type, seen_c, seen_t)
        detail = diag.pop('error_detail', None)
        if detail:
            out['note'] = 'nothing matched: ' + detail
        out.update(diag)
        hints = _element_search.suggestions_from_trace(c, evidence, dict(
            (k, v) for k, v in dict(name=name, title=title, cls=cls, type=type).items() if v))
        out.update(hints)
    return out

def _empty_find_diag(cls, type, seen_classes, seen_types):
    """Диагностика ПУСТОГО поиска: одна на все публичные поиски.

    Без неё опечатка в фильтре неотличима от объекта, который ещё не появился, — и до этой правки
    так и было у find_objects: он отдавал пустой список молча. Сведения берутся из снимка ТОГО ЖЕ
    обхода, который дал пустой результат: второй проход показал бы другое дерево, и два соседних
    поля ответа говорили бы о разном.

    Поля появляются только при пустом результате: у непустого поиска они не нужны и лишь раздували
    бы ответ. Владелец знания о классах и видах — декодер, сервер его не дублирует."""
    out, notes = {}, []
    for kind, plural, want, seen, known_all in (
            ('class', 'classes', cls, seen_classes, _collection.known_classes()),
            ('type', 'types', type, seen_types, _collection.known_types())):
        if not want or seen is None:
            continue
        known = want in known_all
        out['%s_seen' % kind] = want in seen
        out['%s_known' % kind] = known
        out['%s_present' % plural] = sorted(seen)
        if want not in seen:
            notes.append('%s %r was not seen; %s'
                         % (kind, want,
                            'the server knows it, so the object may not have appeared yet' if known
                            else 'and the server does not know it — check the spelling'))
    if notes:
        out['error_detail'] = '; '.join(notes)
    if type and type in _collection.known_classes() and type not in _collection.known_types():
        out['suggested_parameters'] = {'cls': type, 'type': None}
        out['error_detail'] = '%r is an object class. Pass cls=%r and omit type.' % (type, type)
    elif cls and cls in _collection.known_types() and cls not in _collection.known_classes():
        out['suggested_parameters'] = {'cls': None, 'type': cls}
        out['error_detail'] = '%r is an element type. Pass type=%r and omit cls.' % (cls, cls)
    return out


@_action('tc_find')
def tc_wait_for_object_displayed(name: str = None, cls: str = None, type: str = None,
                                 title: str = None, timeout: int = 60) -> dict:
    """Poll the UI tree until an object matching the criteria appears, up to timeout seconds. Returns the
    object, or ok=False on timeout.

    Details:
    Criteria as in tc_find_objects. On timeout the answer says whether a `cls` was seen at all and lists the
    classes that were actually present, so a misspelled class name is distinguishable from an object that
    never appeared."""
    c = _need()
    seen_c = set() if cls else None
    seen_t = set() if type else None
    res = _find_wait(c, name, cls, type, None, title, timeout,
                     seen_classes=seen_c, seen_types=seen_t)
    if res:
        return {'ok': True, 'object': res[0]}
    # ожидание НЕ обрывается досрочно: объект может появиться позже, ради этого метод и нужен.
    # Чинится не длительность, а содержательность отказа — по классам и видам, встреченным ЗА
    # ВРЕМЯ ожидания, без дополнительного обхода после таймаута.
    out = {'ok': False, 'error': 'timeout after %d s; the object did not appear' % timeout}
    diag = _empty_find_diag(cls, type, seen_c, seen_t)
    detail = diag.pop('error_detail', None)
    if detail:
        out['error'] += '; ' + detail
    out.update(diag)
    return out

@_action('tc_form')
def tc_wait_for_closing(window_title: str = None, timeout: int = 60) -> dict:
    """Wait until a window closes, up to timeout seconds. Without window_title, watch the window active AT THE
    MOMENT OF THE CALL. After a close, pass window_title to check the closed window.

    Details:
    Switching windows or opening a preview does not count as closing. If the target cannot be identified or
    its absence confirmed, return ok=False."""
    import time as _t
    c = _need()
    start = _window(c)
    deadline = _t.monotonic() + max(timeout, 0)
    matched_key = None
    if not window_title:
        matched_key = start.get('key')
        if not matched_key:
            return {'ok': False, 'code': 'active_window_unavailable',
                    'error': 'The active window cannot be identified; closing is not confirmed.',
                    'recovery': start.get('recovery') or 'Pass window_title to identify the window.'}
    closed_title = window_title or start.get('title')
    while True:
        # Проверяем существование окна, а не фокус: предпросмотр и другая форма могут
        # перекрывать цель. Отказ перечисления нельзя принимать за пустую коллекцию.
        r = c.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=CHILD_MIDDLE)
        if not r.get('ok'):
            return {'ok': False, 'code': 'window_list_unavailable',
                    'error': 'The open windows could not be read; closing is not confirmed.'}
        windows = tc1c.decode_collection(r['raw'], None)
        unknown_title = False
        if matched_key:
            if not any(w.get('key') == matched_key for w in windows):
                try:
                    confirmed = _form_observation.decode_structure(r['raw'], None)
                except _snapshots.Failure:
                    pass
                else:
                    if not any(w.get('key') == matched_key for w in confirmed):
                        _snapshot_storage().drop_contexts(_state.get('_snapshot_owner'), matched_key)
                return {'ok': True, 'closed_title': closed_title}
        else:
            matches = []
            for w in windows:
                title = w.get('title')
                if title is None:
                    title = _form_title(c, w.get('key'))[0]
                if title is None:
                    unknown_title = True
                elif title == window_title:
                    matches.append(w['key'])
            if start.get('key') in matches:
                matched_key = start['key']
            elif len(matches) == 1:
                matched_key = matches[0]
            elif len(matches) > 1:
                return {'ok': False, 'code': 'ambiguous_window',
                        'error': 'Several windows have this title. Activate the target and wait without window_title.'}
            elif not unknown_title:
                if not start.get('key'):
                    return {'ok': False, 'code': 'active_window_unavailable',
                            'error': 'The target was not found, but the active window cannot be identified; closing is not confirmed.'}
                return {'ok': True, 'closed_title': closed_title}
        remaining = deadline - _t.monotonic()
        if remaining <= 0:
            if unknown_title and not matched_key:
                return {'ok': False, 'code': 'window_title_unavailable',
                        'error': 'An open window caption could not be determined reliably; closing is not confirmed.'}
            return {'ok': False, 'error': 'timeout after %d s; the window is still open' % timeout}
        _t.sleep(min(0.5, remaining))

@_action('tc_form')
def tc_get_context(key: str = None, save_as_snapshot: bool = False,
                   include_tables: bool = False, max_rows: int = 500,
                   root_key: str = None, visible_only: bool = False,
                   include_commands: bool = True,
                   result_mode: typing.Literal['changes', 'full'] = 'changes',
                   read_profile: _form_observation.ReadProfile = None,
                   properties: _form_observation.Properties = None,
                   include_protocol_stats: StrictBool | None = False) -> dict:
    """Read and discover elements on the active ManagedForm, no separate search needed.
    read_profile=structure/availability/interaction_state/field_values/full or explicit properties. For a
    quick visible overview use availability, visible_only=true and include_commands=false.
    result_mode=changes reads differences; save_as_snapshot stores a fixed state. include_tables reads rows
    and can change selection.

    Details:
    structure reads metadata only; availability adds visibility/enabled/pages; interaction_state adds
    readonly/modified/focus/editor; field_values reads
    visibility/enabled/readonly/presentation/modified/pages; full includes optional details.
    properties=["visible","presentation"] specifies only these reads; [] reads structure. With a profile or
    properties, root_key/visible_only/include_commands limit reads and snapshot scope. Without them, filters
    limit output. visible_only excludes hidden and inactive pages and retains unknowns. For one element use
    tc_find_object. Changes mode returns full first, then changed/added elements and removed objects, with
    current other state. A changed scope, missing baseline or incomplete read returns full. context_id works
    with read_snapshot. In TOON element_details joins elements by key; common applies to each group row,
    details_null marks a null detail. include_tables reads up to max_rows per table, can activate rows and
    leaves them selected. Document contents are separate. "-" means skipped, "unknown" failed, null
    unavailable. complete/errors describe observation coverage. Reads are sequential. include_protocol_stats
    returns requests, bytes_received and elapsed_ms."""
    invalid = _protocol_stats.argument_error('get_context', {'include_protocol_stats': include_protocol_stats})
    if invalid is not None:
        return invalid
    return _form_context.run(sys.modules[__name__], key, save_as_snapshot, include_tables, max_rows,
                             root_key, visible_only, include_commands, result_mode, read_profile, properties)


@_action('tc_form')
def tc_create_snapshot(key: str = None, include_tables: bool = False, max_rows: int = 500,
                       root_key: str = None, visible_only: bool = False, include_commands: bool = True,
                       read_profile: _form_observation.ReadProfile = None,
                       properties: _form_observation.Properties = None) -> dict:
    """Save an in-memory form baseline for compare_snapshot/read_snapshot. Use get_context profiles/properties
    to narrow the read. include_tables reads displayed rows and leaves them selected. Returns snapshot_id.

    Details:
    Default reads whole-form flags and scalar values. An explicit profile or properties and
    root/visibility/command filters require the active form; filters alone use full. Table reading from 8.3.6
    needs finished input and limits rows per table to max_rows, without expanding trees. Sequential-only
    tables set table_requires_sequential_read and complete=false. On 8.3 table
    preparation may establish or activate a row. Document contents are separate. Reads are sequential and can
    take seconds."""
    return _snapshots.run(sys.modules[__name__], 'create_snapshot', key=key,
                          include_tables=include_tables, max_rows=max_rows, root_key=root_key,
                          visible_only=visible_only, include_commands=include_commands,
                          read_profile=read_profile, properties=properties)


@_action('tc_form')
def tc_compare_snapshot(snapshot_id: str, key: str = None) -> dict:
    """Compare a baseline snapshot with its original live form. Reports changes, additions/removals and
    completeness. Use a new baseline after reopening. table_changes uses baseline settings and leaves rows selected.

    Details:
    A supplied address must be the same form instance. observed means previously unread values.
    baseline_complete/errors explain gaps. table_changes matches 1-based positions and column titles;
    *_present distinguishes missing and empty cells. Incomplete table coverage prevents comparison of
    truncated tables. "-" means unread, "unknown" failed."""
    return _snapshots.run(sys.modules[__name__], 'compare_snapshot', key=key, snapshot_id=snapshot_id)


@_action('tc_form')
def tc_list_snapshots(key: str = None) -> dict:
    """List saved snapshots for this connection, optionally restricted to one ManagedForm key.

    Details:
    Returns IDs, form titles, timestamps, element counts, sizes and global storage limits. Listing does not
    refresh last_used_at or verify forms are still open; a supplied key is validated."""
    return _snapshots.run(sys.modules[__name__], 'list_snapshots', key=key)


@_action('tc_form')
def tc_delete_snapshot(snapshot_id: str) -> dict:
    """Delete a saved snapshot belonging to this connection."""
    return _snapshots.run(sys.modules[__name__], 'delete_snapshot', snapshot_id=snapshot_id)


@_action('tc_form')
def tc_read_snapshot(snapshot_id: str, section: _form_observation.Section = 'elements',
                     node_id: str = None, depth: int = None, name: str = None, title: str = None,
                     cls: str = None, type: str = None, properties: _form_observation.Properties = None,
                     limit: int = 100, offset: int = 0) -> dict:
    """Read saved snapshot_id or context_id without contacting 1C. Use sections
    summary/elements/tables/table_rows/errors/interaction. table_rows needs node_id. Continue at next_offset
    with the same ID and filters.

    Details:
    summary includes counts, coverage and form/root_node_id. elements supports name/title wildcards, exact
    cls/type, properties and subtree node_id/depth (0=node, 1=direct children). tables lists saved table
    nodes. limit=1..1000. TOON element_details groups join by node_id; common applies to each row. Find the
    live object before acting on a historical node."""
    return _snapshot_history.run(sys.modules[__name__], 'read_snapshot',
        snapshot_id=snapshot_id, section=section, node_id=node_id, depth=depth, name=name, title=title,
        cls=cls, type=type, properties=properties, limit=limit, offset=offset)


@_action('tc_form')
def tc_compare_snapshots(snapshot_id: str, other_snapshot_id: str,
                         section: _form_observation.Section = 'elements',
                         limit: int = 100, offset: int = 0) -> dict:
    """Compare two fixed snapshots of the same form, generation and scope. snapshot_id is before,
    other_snapshot_id is after. Page differences by summary/elements/tables/interaction.

    Details:
    summary reports comparison_complete and counts. Element differences include
    added/removed/replaced/changed/observed/unobserved; tables report positions, columns and status. Unread
    data cannot establish equality. Historical node IDs require live lookup."""
    return _snapshot_history.run(sys.modules[__name__], 'compare_snapshots',
        snapshot_id=snapshot_id, other_snapshot_id=other_snapshot_id, section=section, limit=limit, offset=offset)


def _form_elements(c):
    """Навигация окно->форма->ВСЕ элементы (рекурсивно, включая вложенные в группы).
    Возврат {имя_элемента: {key, handle}}."""
    wk = tc1c.extract_object_keys(
        _body(c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RC)))
    if not wk:
        return {}
    def kids(key):
        return _body(_read_children(c, key))
    forms = [k for k in tc1c.extract_object_keys(kids(wk[0]))
             if _key_class(k) in ('ManagedForm', 'UnmanagedForm')]
    if not forms:
        return {}
    out = {}; seen = set(); stack = [(forms[0], 0)]
    while stack:
        key, d = stack.pop()
        if key in seen or d > 12:
            continue
        seen.add(key)
        for k, h in tc1c.object_handles(kids(key), key).items():
            m = re.search(r'\[([^\[\]]+)\]$', k)
            if m:
                out.setdefault(m.group(1), {'key': k, 'handle': h})
            if k not in seen:
                stack.append((k, d + 1))
    return out

def _command_interface_element(c, path, *, strict=False):
    """Resolve a recorded CI path against the current client's windows, without session IDs."""
    if not isinstance(path, str) or _key_class(path) != 'CIButton':
        return None
    def collection(guid,key,middle,handle=None):
        result=c.send_cmd(guid,key,kind='read',middle=middle,handle=handle)
        if strict:
            if not result.get('ok'):raise _scenario_uilog.ScenarioError('structure_unavailable','Could not prove the command-interface scope.')
            return _form_observation.decode_structure(result['raw'],key,method=guid)
        return _coll(result,key)
    windows = collection(G.GET_CHILD_OBJECTS,None,CHILD_MIDDLE)
    matches = []
    for window in windows:
        wk = window.get('key', '')
        if _key_class(wk) not in ('MainFrame', 'SecondaryFrame'):
            continue
        if strict and _code_execution.protected(c,wk):continue
        roots = collection(G.GET_COMMAND_INTERFACE,wk,RC)
        parent = next((o for o in roots if o.get('key') == wk + '.CI'), None)
        target = wk + '.CI.' + path
        chain = []; part = target
        while part and part != wk + '.CI':
            chain.append(part); part = _collection_parent(part)
        if part is None:
            continue
        for expected in reversed(chain):
            if parent is None:
                break
            children = collection(G.GET_CHILD_OBJECTS,parent['key'],CHILD_MIDDLE,parent.get('handle'))
            parent = next((o for o in children if o.get('key') == expected), None)
        if parent and parent.get('key') == target and parent.get('handle'):
            matches.append(parent)
    return matches[0] if len(matches) == 1 else None


def _form_object(c):
    """Объект формы (ManagedForm) активного окна: {key, handle} или None."""
    wk = tc1c.extract_object_keys(
        _body(c.send_cmd(G.GET_ACTIVE_WINDOW, None, kind='read', middle=RC)))
    if not wk:
        return None
    raw = _body(c.send_cmd(G.GET_CHILD_OBJECTS, wk[0], kind='read', middle=CHILD_MIDDLE))
    for key, h in tc1c.object_handles(raw, wk[0]).items():
        if _key_class(key) in ('ManagedForm', 'UnmanagedForm'):
            return {'key': key, 'handle': h}
    return None

def _table_cells(c, table_key):
    """Колонки/ячейки таблицы: {имя_колонки: {key, handle}}."""
    return {o['name']: {'key': o['key'], 'handle': o['handle']}
            for o in _table_columns(c, table_key) if o.get('name') and o.get('handle')}

@_action('tc_scenario')
def tc_convert_to_python(uilog: str = None, path: str = None, output_path: str = None,
                         capture_id: str = None) -> dict:
    """Convert one recorded UILOG source (uilog, manager-side path, or retained capture_id) into a
    runnable pytest test using the testpilot fixture. No client or UI execution.

    Details:
    Unknown or invalid steps and known incomplete recordings refuse conversion. Returns python unless
    output_path is supplied; never overwrites an existing output file."""
    import _scenario_python
    return _scenario_python.convert(sys.modules[__name__], locals())


@_action('tc_scenario')
def tc_run_scenario(uilog: str = None, path: str = None,
                    result_mode: typing.Literal['summary', 'full'] = 'summary',
                    check_only: StrictBool = False, strict: StrictBool = False,
                    version: str = None, capture_id: str = None,
                    from_step: StrictInt = None, to_step: StrictInt = None) -> dict:
    """Replay UILOG from uilog, manager path or capture_id. check_only validates without UI. strict stops on
    invalid steps or refusals. Drafts accept inclusive 1-based from_step/to_step. Replays can change data.

    Details:
    Optional version checks platform requirements. Strict checking happens before execution; it cannot roll
    back accepted changes. Legacy defaults skip unknown steps. Drafts are always strict. check_only gives
    draft.replayable_through_step. Include the opening step or prepare the correct form before replaying a
    later range. Inspect uncertain results before retrying."""
    S = sys.modules[__name__]
    args = dict(uilog=uilog, path=path, result_mode=result_mode, check_only=check_only,
                strict=strict, version=version, capture_id=capture_id,
                from_step=from_step,to_step=to_step)
    invalid = _scenario_uilog.arguments_error(S, 'run_scenario', args)
    if invalid:
        return invalid
    if check_only:
        return _scenario_uilog.local(S,'run_scenario',args)
    prepared = _scenario_uilog.PREPARED.get()
    plan = None
    try:
        c = _need()
        if prepared is not None:
            plan, owner, stamp = prepared
            if owner is not c or stamp != _scenario_uilog.transport(c):
                return dict(ok=False, code='connection_changed', error='The scenario connection changed before execution.', executed=0, played=0)
        elif _scenario_uilog.prepare_replay('run_scenario',args):
            plan, report = _scenario_uilog.admission(S,args,_state.data())
            if report is not None and not report['ok']:
                return report
        else:
            plan = _scenario_uilog.source(S,uilog,path,capture_id,state=_state.data())
        strict_execution = strict or plan.draft is not None
        token = _scenario_uilog.STRICT.set(strict_execution)
        receipt_token=tc1c.STRICT_COMPOSITION.set(True) if strict_execution else None
        external_bindings=_scenario_checks.EXTERNAL_BINDINGS.get()
        binding_token = _scenario_uilog.BINDINGS.set(external_bindings if external_bindings is not None else {})
        try:
            if strict_execution:tc1c.check_composition(c)
            if plan.draft is not None:
                replay = plan.draft
                with _scenario_draft.replay_lease(S,replay.path,replay.stamp):
                    if not plan.steps:
                        return dict(ok=True,played=0,executed=0,total=0,draft=replay.summary)
                    progress=_scenario_draft_capture.Progress(S,c,replay)
                    with progress.capture():
                        result=_execute_scenario(c,plan,progress=progress)
                    result=progress.result(result)
            else:
                result=_execute_scenario(c,plan)
            if capture_id is not None or strict_execution:
                result.update(source_complete=plan.source_complete)
                if capture_id is not None:result['capture_id']=capture_id
            return result
        finally:
            _scenario_uilog.STRICT.reset(token)
            _scenario_uilog.BINDINGS.reset(binding_token)
            if receipt_token is not None:tc1c.STRICT_COMPOSITION.reset(receipt_token)
    except _scenario_uilog.ScenarioError as exc:
        return dict(exc.result(),**({'validation':'static','executed':0,'played':0} if plan is None and prepared is None else {}))
    except _scenario_draft.DraftError as exc:
        return dict(exc.result(),executed=0,played=0)
    finally:
        if plan is not None and prepared is None:
            plan.release()


def _execute_scenario(c, plan, *, progress=None):
    root = plan.root
    strict = _scenario_uilog.STRICT.get()
    S=sys.modules[__name__]
    _scenario_replay.close_pair(plan)
    consumed_windows=set()
    session=getattr(c,'_selection_type_session',None)
    if session:
        first=plan.steps[0].semantic if plan.steps else None
        continuing=(isinstance(first,dict) and first.get('action')=='select_value'
                    and first.get('options',{}).get('search_in_choice') is True)
        for node in root.iter():
            tag=node.tag.split('}')[-1]
            if tag=='setChecked' and node.get('guarded')=='true':
                return _minor_ui.pending_choice()
            if tag==_selection_recording.TAG:
                try:step=json.loads(node.get('payload',''))
                except (TypeError,ValueError):continue
                if isinstance(step,dict) and _minor_ui.new_selection(step.get('action'),step.get('options') or {}):
                    if not continuing:
                        return _minor_ui.pending_choice()
                if isinstance(step,dict) and (step.get('action') in _selection_recording.MINOR_ACTIONS or
                        isinstance(step.get('options'),dict) and (
                            step.get('action')=='set_list_settings' and _minor_ui.has_date(step['options']) or
                            step.get('action')=='clear_list_search' and step['options'].get('search_field') is not None)):
                    return _minor_ui.pending_choice()
        if not continuing:
            _value_selection.invalidate(c)
    # Любой шаг сначала требует РАЗРЕШЕНИЯ элементов: активное окно + обход детей. Если этих
    # методов в подключённой платформе нет, воспроизводить нечего — отказываем сразу, а не
    # отправляем старому клиенту неизвестный GUID (он не ответит, вызов повиснет).
    for _g in (G.GET_ACTIVE_WINDOW, G.GET_CHILD_OBJECTS):
        _minv = GUID_MIN_VERSION.get(_g)
        if _minv and _vt(_conn_ver(c)) and _vt(_conn_ver(c)) < _vt(_minv):
            return {'ok': False, 'error': 'replaying a scenario needs 1C platform %s+, '
                                          'подключено %s' % (_minv, _conn_ver(c)),
                    'available_since': _minv, 'connected_version': _conn_ver(c)}
    import time as _t
    from contextlib import contextmanager
    steps = []
    stopped_at = None
    journal = _state.get('_call_journal') if LOGGING else None
    logged_attempts = []

    def _begin_logged_step(target, action, arguments=None):
        if journal is None or not journal.active:
            return None
        try:
            return journal.begin('scenario', action,
                                 _profiles.redact(dict(arguments or {}, target=target)), {})
        except Exception:
            journal.pause('log_write_failed')

    def _finish_logged_step(call):
        if call is None:
            return
        try:
            result = call.get('result') or dict(ok=False, error='Scenario step interrupted')
            call['result'] = _profiles.redact(result)
            capture = None
            def can_capture():
                return (_state.get('client') is c and not getattr(c, '_pending', 0)
                        and not getattr(c, '_interrupted', False)
                        and not getattr(c, '_ui_action_unsettled', None) and not result.get('outcome_unknown')
                        and result.get('code') not in ('selection_timeout','batch_interrupted','list_settings_timeout','search_timeout')
                        and (getattr(c, '_io_deadline', None) is None or time.monotonic() < c._io_deadline))
            if journal.mode != 'off' and not result.get('skipped'):
                if can_capture():
                    def capture():
                        if not can_capture():
                            raise _screenshots.CaptureError('scenario_capture_skipped',
                                'The scenario connection, pending state or deadline changed.')
                        return _screenshots.capture(c)
                else:
                    call['capture_skipped'] = 'pending_receipt_or_deadline'
            journal.finish(call, capture)
        except Exception:
            journal.pause('log_write_failed')

    class _ReplayStopped(Exception):
        pass

    @contextmanager
    def _attempt(target, action, arguments=None):
        # Form and nested FormField are containers, not additional replayed actions.
        leaf = action not in ('Form', 'FormField')
        call = _begin_logged_step(target, action, arguments) if leaf else None
        token = _call_logging.CURRENT.set(call) if call is not None else None
        if leaf:
            logged_attempts.append(call)
        try:
            yield
        except _ReplayStopped:
            raise
        except Exception as exc:
            details = exc.result() if isinstance(exc, (tc1c.OperationError,_scenario_uilog.ScenarioError)) else getattr(exc, 'details', {})
            if isinstance(exc, _batches.Failure):
                details = _batches.error(exc)
            _step({'target': target, 'action': action, **details,
                   'ok': False, 'error': str(exc), 'exception_type': type(exc).__name__})
        finally:
            if leaf:
                logged_attempts.pop()
            _finish_logged_step(call)
            if token is not None:
                _call_logging.CURRENT.reset(token)

    # Статус предполётной проверки последнего отправленного кадра шага. Без него шаг с
    # подтверждённым адресом, шаг без доступной проверки и шаг с выключенной проверкой выглядят
    # одинаково — а политика «при unknown выполняем» имеет смысл только вместе с видимым статусом.
    _chk = {'v': None, 'hidden': None, 'extra': {}}
    # наблюдение шага: (описание, до, после). Тот же контракт, что у обработчиков, — иначе
    # одинаковое действие через MCP и через воспроизведение отвечало бы по-разному
    _obs = {'v': None, 'busy': False, 'applies': False, 'args': {}}

    def _step(d):
        if strict and d.get('skipped'):
            d.update(ok=False,skipped=False,code='unsupported_scenario_step',error='The recorded runtime route is unsupported.')
        d.update(_chk['extra'])
        if _chk['v'] is not None:
            d['target_check'] = _chk['v']       # у шага из нескольких кадров — статус последнего
        if _chk['v'] == 'present' and _chk['hidden'] is False:
            d['target_hidden'] = True           # то же правило, что и в прямом пути
        if _obs['v'] is not None:
            desc, before, after = _obs['v']
            d['observed'] = desc
            d['changed'] = (before != after) if (before is not None and after is not None) else None
            d['value_before'], d['value_after'] = before, after
        elif _obs['applies']:
            # операция наблюдаемая, но наблюдения не вышло (нет колонки в шаге, метод неприменим
            # к цели) либо read-back выключен — ответ обязан это сказать, а не молчать
            d['changed'] = None
            if not READBACK:
                d['readback'] = 'off'
        _chk['v'] = None; _chk['hidden'] = None
        _chk['extra'] = {}
        _obs['v'] = None; _obs['applies'] = False; _obs['args'] = {}
        steps.append(d)
        if logged_attempts:
            if logged_attempts[-1] is not None:
                logged_attempts[-1]['result'] = _profiles.redact(d)
        else:
            call = _begin_logged_step(d.get('target'), d.get('action'))
            if call is not None:
                call['result'] = _profiles.redact(d)
                _finish_logged_step(call)
        if not d.get('ok') and not d.get('skipped'):
            raise _ReplayStopped()

    class _VerErr(Exception):
        """Шаг сценария выполнить нельзя: метод новее платформы либо цели нет по адресу."""
        @property
        def details(self):
            cause = self.__cause__
            return ({'code': cause.code, 'status_code': cause.status}
                    if isinstance(cause, tc1c.OperationError) else {})

    class _TgtErr(_VerErr):
        """Объекта по адресу шага не существует (предполётная проверка)."""

    def _guard(guid, key, kind, handle):
        """Проверки, которые обязаны идти ДО наблюдения: версия метода и существование цели.
        Вынесены из _send, чтобы парный путь мог выполнить их перед наблюдением ДО и не читать
        состояние по адресу, который сейчас будет отклонён."""
        minv = GUID_MIN_VERSION.get(guid)
        if minv and _vt(_conn_ver(c)) and _vt(_conn_ver(c)) < _vt(minv):
            raise _VerErr('метод требует платформу 1С %s+, подключено %s' % (minv, _conn_ver(c)))
        if kind != 'commit' and guid in _VERIFY_GUIDS:
            if not (key == getattr(c, '_pending_text_input', None) and guid in
                    (G.INPUT_TEXT, G.CLEAR, G.CANCEL_EDIT, G.CHOOSE_FROM_DROP_LIST,
                     G.EXECUTE_CHOICE_FROM_CHOICE_LIST, G.ACTIVATE)):
                error = _check_pending_text_input(c)
                if error:
                    raise _CellEditFailure(error['error'], error)
            _chk['v'], _chk['hidden'] = _verify_target(c, key, handle)
            if _chk['v'] == 'absent':
                raise _TgtErr('объект по адресу не найден: %s' % key)

    def _send(guid, key, kind='action', middle=b'', handle=None, pad=None, guarded=False):
        """Отправка кадра сценария с проверкой версии: метод новее подключённой платформы
        НЕ шлём — старый клиент не ответит на неизвестный GUID и вызов повиснет до таймаута.
        Здесь же единственная точка проверки цели для воспроизведения: kind='commit' её не
        повторяет, поэтому на пару action+commit приходится одна проверка, как и в MCP-пути."""
        if logged_attempts and logged_attempts[-1] is not None and key:
            logged_attempts[-1]['targets'][key] = dict(key=key, handle=handle)
        if not guarded:
            _guard(guid, key, kind, handle)
        single = kind != 'commit' and not _obs['busy'] and guid in _READBACK_GUIDS
        if single:
            _obs['applies'] = True
        desc, before = _observe_guid(c, guid, key, handle, _obs['args']) if single else (None, None)
        try:
            r = c.send_cmd(guid, key, kind=kind, middle=middle, handle=handle, pad=pad)
        except tc1c.OperationError as exc:
            raise _VerErr(str(exc)) from exc
        if desc is not None:
            _obs['v'] = (desc, before,
                         _observe_guid(c, guid, key, handle, _obs['args'], prepared=desc)[1])
        if guid in _WINDOW_CHANGING:
            _state['window_key'] = None      # шаг мог открыть/закрыть окно
        return r

    def _ac(guid, key, handle, middle=b'', pad=None):
        _guard(guid, key, 'action', handle)     # цель проверяется ДО наблюдения, как и в _verified
        if guid in _READBACK_GUIDS:
            _obs['applies'] = True
        desc, before = _observe_guid(c, guid, key, handle, _obs['args'])
        _obs['busy'] = True                     # одиночный _send внутри пары не наблюдает повторно
        try:
            ok = True
            for kind in ('action', 'commit'):
                ok = _send(guid, key, kind=kind, middle=middle, handle=handle, pad=pad,
                           guarded=True)['ok'] and ok
                if strict and not ok:break
        finally:
            _obs['busy'] = False
        if ok and guid == G.END_EDIT_CURRENT_AREA:
            _clear_pending_area_edit(c, key)
            _scenario_draft_capture.input_finished(c,key)
        if guid in (G.CANCEL_EDIT, G.CHOOSE_FROM_DROP_LIST, G.EXECUTE_CHOICE_FROM_CHOICE_LIST):
            _resolved_text_input(c, key, ok)
        if desc is not None:
            _obs['v'] = (desc, before,
                         _observe_guid(c, guid, key, handle, _obs['args'], prepared=desc)[1])
        return ok

    def _fields_of(act):
        return act.params.get('pairs',[])

    def _choice_mid(act):
        return tc1c.mk_choice(act.params.get('index',act.params.get('value','')))

    def _checked_pair(guid, key, handle, action, middle=b''):
        _guard(guid,key,'action',handle)
        if logged_attempts and logged_attempts[-1] is not None:
            logged_attempts[-1]['targets'][key] = dict(key=key, handle=handle)
        if guid in _READBACK_GUIDS:
            _obs['applies'] = True
        return _minor_ui.native_pair(sys.modules[__name__],c,action,guid,key,handle,middle=middle)

    def _confirm_of(act):
        return act.params.get('confirm',True)

    def decoded(act):
        if act.legacy_error:
            raise ValueError(act.legacy_error)
        return act.params

    def _replay(key, handle, act):
        """Действие над ЭЛЕМЕНТОМ. None = тег не поддержан."""
        a = act.tag
        params=decoded(act)
        if a == 'activate':
            ok = _ac(G.ACTIVATE, key, handle)
            if ok:
                page = _page_activation_result(c, key, handle)
                if page:
                    _chk.update(v=page['target_check'], hidden=page['visible'], extra=page)
                    ok = page.get('ok', True)
            return ok
        if a in ('inputText', 'clear'):
            text = params.get('text', '') if a == 'inputText' else ''
            guid, middle = _input_text_command(text, c, key)
            ok = _ac(guid, key, handle, middle)
            if a == 'inputText':
                _remember_text_input(c, key, text, ok, handle=handle)
            else:
                _resolved_text_input(c, key, ok)
            return ok
        if a == 'inputHTML':
            _guard(G.INPUT_HTML, key, 'action', handle)
            if logged_attempts and logged_attempts[-1] is not None:
                logged_attempts[-1]['targets'][key] = dict(key=key, handle=handle)
            try:
                return _input_html(c, key, handle, params['html'], params['attachments'])
            except tc1c.OperationError as exc:
                raise _VerErr(str(exc)) from exc
        if a == 'setCheck':      return _ac(G.SET_CHECK, key, handle)
        if a == 'setChecked':
            value = act.get('checked')
            if value not in ('true', 'false'):
                raise ValueError('setChecked requires checked="true" or "false"')
            if act.get('guarded') == 'true':
                return tc_set_check(key, handle, checked=value == 'true')
            obj = _ref_live_object(c, key)
            if not obj:
                raise ValueError('The checkbox is no longer available.')
            return _batches.apply_checkbox(sys.modules[__name__], c,
                                          dict(obj, key=key, handle=handle, checked=value == 'true'))['ok']
        if a == 'click':
            guid = _click_guid(key)
            return _ac(guid, key, handle) if guid is not None else False
        if a == 'increaseValue': return _ac(G.INCREASE_VALUE, key, handle)
        if a == 'decreaseValue': return _ac(G.DECREASE_VALUE, key, handle)
        if a == 'openDropList':  return _ac(G.OPEN_DROP_LIST, key, handle)
        if a == 'startChoosing': return _ac(G.START_CHOOSING, key, handle)
        if a == 'executeChoiceFromMenu':
            return _ac(G.EXECUTE_CHOICE_FROM_MENU, key, handle, _choice_mid(act))
        if a == 'chooseRow':     return _ac(G.CHOOSE_ROW, key, handle)
        if a == 'gotoValue':     return _ac(G.GOTO_VALUE, key, handle, tc1c.mk_goto_value(params['percent']))
        if a == 'executeChoiceFromChoiceList':
            # нативная запись пишет этим тегом выбор из ВЫПАДАЮЩЕГО списка; method= (synth)
            # отмечает, что записан ВыполнитьВыборИзСпискаВыбора — у него свой GUID
            g = (G.EXECUTE_CHOICE_FROM_CHOICE_LIST if act.get('method') == 'ExecuteChoiceFromChoiceList'
                 else G.CHOOSE_FROM_DROP_LIST)
            return _ac(g, key, handle, _choice_mid(act))
        if a == 'gotoDate':
            return _ac(G.GOTO_DATE,key,handle,tc1c.mk_date(params['year'],params['month'],params['day']))
        if a == 'setCurrentArea':
            return _ac(G.SET_CURRENT_AREA,key,handle,tc1c.mk_command(params['address']))
        if a == 'beginEditingCurrentArea':
            before = _area_action_window(c)
            ok = _ac(G.BEGIN_EDIT_CURRENT_AREA, key, handle)
            _area_edit_started(c, key, handle, before, ok)
            return ok
        if a == 'finishEditingCurrentArea':
            mid = CANCEL_EDIT_MID if act.params.get('cancel',False) else RS
            return _ac(G.END_EDIT_CURRENT_AREA, key, handle, mid)
        if a == 'selectOption': return _ac(G.SELECT_OPTION, key, handle, _choice_mid(act))
        if a == 'clickHTMLHyperlink': return _ac(G.CLICK_HTML_DOC_HYPERLINK, key, handle, _choice_mid(act))
        if a == 'clickFormattedDocHyperlink': return _ac(G.CLICK_FORMATTED_DOC_HYPERLINK, key, handle, _choice_mid(act))
        if a == 'clickFormattedStringHyperlink': return _ac(G.CLICK_FORMATTED_STRING_HYPERLINK, key, handle, _choice_mid(act))
        if a == 'clickViewStatusItem':
            if strict:
                return _send(G.CLICK_VIEW_STATUS_ITEM,key,handle=handle,middle=_choice_mid(act))['ok']
            return _ac(G.CLICK_VIEW_STATUS_ITEM, key, handle, _choice_mid(act))
        if a == 'deleteViewStatusItem':
            return _checked_pair(G.DELETE_VIEW_STATUS_ITEM,key,handle,'delete_view_status_item',_choice_mid(act))
        if a == 'gotoNextMonth':     return _ac(G.GOTO_NEXT_MONTH, key, handle)
        if a == 'gotoPreviousMonth': return _ac(G.GOTO_PREVIOUS_MONTH, key, handle)
        if a == 'gotoNextYear':      return _ac(G.GOTO_NEXT_YEAR, key, handle)
        if a == 'gotoPreviousYear':  return _ac(G.GOTO_PREVIOUS_YEAR, key, handle)
        if a == 'gotoNextItem':      return _ac(G.GOTO_NEXT_ITEM, key, handle, tc1c.RES_E2)
        if a == 'gotoPreviousItem':  return _ac(G.GOTO_PREVIOUS_ITEM, key, handle, RS)
        if a == 'startChoosingFromChoiceList': return _ac(G.START_CHOOSING_FROM_CHOICE_LIST, key, handle)
        if a == 'writeContentToFile':
            return _ac(G.WRITE_CONTENT_TO_FILE, key, handle, b'\xe2' if params['save_as'] else RS)
        if a == 'openField':  return _ac(G.OPEN_FIELD, key, handle)
        if a == 'cancelEdit': return _ac(G.CANCEL_EDIT, key, handle)
        if a == 'create':        return _ac(G.CREATE, key, handle)
        if a == 'expand':        return _checked_pair(G.EXPAND_GROUP,key,handle,'expand')
        if a == 'collapse':      return _checked_pair(G.COLLAPSE_GROUP,key,handle,'collapse')
        if a == 'closeDropList':
            # Native logs can close a column's list after EndEditRow already closed it.
            # Only a positive read of the same live target permits the redundant close.
            if (_table_owner(key) and _key_class(key) == 'EditField'
                    and _guid_available(c, G.DROP_LIST_IS_OPEN)
                    and _kind_of(c, key) == 'InputField'):
                _guard(G.CLOSE_DROP_LIST, key, 'action', handle)
                if _chk['v'] == 'present':
                    r = _send(G.DROP_LIST_IS_OPEN, key, kind='read', middle=RS, handle=handle)
                    if _scalar(r, _bool_from_resp) is False:
                        return True
            return _ac(G.CLOSE_DROP_LIST, key, handle)
        if a == 'FormField':     # вложенное редактирование области табличного документа: begin + ввод в ту же область
            before = _area_action_window(c)
            ok = _ac(G.BEGIN_EDIT_CURRENT_AREA, key, handle)
            _area_edit_started(c, key, handle, before, ok)
            if not ok:
                return False
            for sub in list(act):
                r = _replay(key, handle, sub)
                if isinstance(r,dict):
                    if not r.get('ok'):return r
                    r=True
                if strict and r is not True:
                    return dict(ok=False,code='recorded_step_failed',error='The recorded area-editor step was refused.',nested_action=sub.tag)
                ok = (r if r is not None else True) and ok
            return ok
        return None

    def _replay_form(formobj, act):
        """Действие на уровне формы. None = не поддержан."""
        a = act.tag
        decoded(act)
        if not formobj:
            return False
        if a == 'activate':
            return _ac(G.ACTIVATE, formobj['key'], formobj['handle'])
        # аргумент: индекс (из synth) приоритетнее презентации (из нативной записи)
        mid = _choice_mid(act)
        if a == 'executeChoiceFromList':
            return _ac(G.EXECUTE_CHOICE_FROM_LIST, formobj['key'], formobj['handle'], mid)
        if a == 'executeChoiceFromMenu':
            return _ac(G.EXECUTE_CHOICE_FROM_MENU, formobj['key'], formobj['handle'], mid)
        # Form navigation has separate next/previous GUIDs and no direction argument.
        if a == 'gotoNextItem':
            return _ac(G.FORM_GOTO_NEXT_ITEM, formobj['key'], formobj['handle'])
        if a == 'gotoPreviousItem':
            return _ac(G.FORM_GOTO_PREVIOUS_ITEM, formobj['key'], formobj['handle'])
        return None

    FORM_ACTIONS = ('executeChoiceFromList', 'executeChoiceFromMenu',
                    'gotoNextItem', 'gotoPreviousItem', 'activate')

    def _process_form(frm):
        if not len(frm):
            return
        # пере-перечисляем активную форму под ЭТОТ блок (мультиформенность: список->карточка->...)
        elems = {} if strict else _form_elements(c)
        formobj = None if strict else _form_object(c)
        def locate(act, fallback):
            if strict or any(t=='FormItemAddition' or 'formPath' in a for t,a in act.ancestors):
                return _scenario_replay.target(S,c,act.ancestors,receiver=act.receiver)
            return fallback

        def _walk(container):                        # рекурсивно, в порядке документа
            for node in list(container):
                tag = node.tag.split('}')[-1]
                if tag in ('FormField', 'FormButton','FormDecoration','FormItemAddition'):
                    name = node.get('name')
                    el = (_command_interface_element(c, node.get('ciPath'))
                          if 'ciPath' in node.attrib and not strict else elems.get(name))
                    for act in list(node):
                        a = act.tag
                        with _attempt(name, a, act.attrib):
                            el=locate(act,el)
                            if not el:
                                _step({'target': name, 'action': a, 'ok': False, 'error': 'element not found'}); continue
                            try:
                                res = _replay(el['key'], el['handle'], act)
                            except _CellEditFailure as e:
                                _step({'action': a, **e.details, 'ok': False, 'error': str(e)}); continue
                            except _VerErr as e:
                                _step({'target': name, 'action': a, 'ok': False, 'error': str(e), **e.details}); continue
                            if isinstance(res, dict):
                                _step(dict(res, target=name, action=a))
                            else:
                                _step({'target': name, 'action': a, 'ok': bool(res), 'skipped': res is None})
                            if a in ('click', 'startChoosing'):
                                _t.sleep(0.8)            # дать открыться новой форме/выбору
                elif tag == 'FormTable':
                    tname = node.get('name'); tel = (_scenario_replay.target(S,c,node.ancestors+(('FormTable',node.attrib),)) if strict else elems.get(tname))
                    if not tel:
                        _step({'target': tname, 'action': 'FormTable', 'ok': False, 'error': 'table not found'}); continue
                    cells = {} if strict else _table_cells(c,tel['key'])
                    for act in list(node):
                        a = act.tag
                        with _attempt(tname, a, act.attrib):
                            try:
                                params=decoded(act)
                                if strict and a not in ('FormField','FormItemAddition'):
                                    tel=locate(act,tel)
                                if a == 'addRow':
                                    ok = _ac(G.ACTIVATE, tel['key'], tel['handle']) and _ac(G.ADD_ROW, tel['key'], tel['handle'])
                                    cells = {} if strict else _table_cells(c,tel['key'])
                                    _step({'target': tname, 'action': 'addRow', 'ok': ok})
                                elif a == 'choose':          # открыть текущую строку (напр. элемент списка)
                                    ok = _ac(G.CHOOSE_ROW, tel['key'], tel['handle'])
                                    _step({'target': tname, 'action': 'choose', 'ok': ok})
                                    _t.sleep(0.8)
                                elif a in ('gotoNextRow', 'gotoPreviousRow', 'gotoFirstRow', 'gotoLastRow'):
                                    guid = {'gotoFirstRow': G.GOTO_FIRST_ROW, 'gotoNextRow': G.GOTO_NEXT_ROW,
                                            'gotoPreviousRow': G.GOTO_PREVIOUS_ROW, 'gotoLastRow': G.GOTO_LAST_ROW}[a]
                                    tgl = params['toggle_selection']
                                    r = _send(guid, tel['key'], kind='read', middle=(b'\xe2' if tgl else RS), handle=tel['handle'])
                                    _step({'target': tname, 'action': a, 'ok': r['ok']})
                                elif a == 'gotoRow':     # поиск строки ПО ЗНАЧЕНИЯМ колонок либо
                                    #                          (без Field) переключение выделения ТЕКУЩЕЙ строки
                                    fields = _fields_of(act)
                                    error = _row_criteria_error(c, tel['key'], fields)
                                    if error:
                                        raise _CellEditFailure(error['error'], error)
                                    if not fields and _guid_available(c, G.CURRENT_MODE_IS_EDIT):
                                        if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, tel['key'], tel['handle']) is not False:
                                            raise _CellEditFailure('Finish or cancel row editing first.', {'code': 'row_edit_pending'})
                                        _table_activate(c, tel['key'], tel['handle'], _cell_window(c))
                                        if _guid_available(c, G.GET_CURRENT_ROW) and not _cell_step(
                                                tc_get_current_row(tel['key'], tel['handle']),
                                                'The current row could not be read.')['row']:
                                            raise _CellEditFailure('No current row is available.', {'code': 'no_current_row'})
                                    _obs['args'] = {'column': fields[0][0]} if fields else {}
                                    tgl = params['toggle_selection']
                                    mid = tc1c.mk_gotorow(fields=fields, toggle_selection=tgl,
                                                          direction=params['direction'])
                                    r = _send(G.GOTO_ROW, tel['key'], kind='read', middle=mid,
                                                   pad=(tc1c.GOTOROW_PAD if fields else None), handle=tel['handle'])
                                    found=_scalar(r,tc1c.decode_goto_row) if fields else None
                                    if strict and fields and found is not True:
                                        _step(dict(ok=False,target=tname,action='gotoRow',found=found,row=dict(fields),
                                                   code='row_not_found' if found is False else 'row_search_unverified',error='The recorded row was not confirmed.'))
                                    else:_step({'target': tname, 'action': 'gotoRow', 'ok': r['ok'], 'row': dict(fields)})
                                elif a == 'setOrder':
                                    col = params['column']
                                    ok = True
                                    for kind in ('action', 'commit'):
                                        ok = _send(G.SET_ORDER, tel['key'], kind=kind, middle=tc1c.mk_order(col), handle=tel['handle'])['ok'] and ok
                                        if strict and not ok:break
                                    _step({'target': tname, 'action': 'setOrder', 'ok': ok})
                                elif a in ('gotoNextItem', 'gotoPreviousItem'):
                                    res = _replay(tel['key'], tel['handle'], act)
                                    _step({'target': tname, 'action': a, 'ok': bool(res), 'skipped': res is None})
                                elif a in ('goOneLevelDown', 'goOneLevelUp'):
                                    guid = G.GO_ONE_LEVEL_DOWN if a == 'goOneLevelDown' else G.GO_ONE_LEVEL_UP
                                    fields = _tree_criteria(c, tel['key'], _fields_of(act))
                                    mid = tc1c.mk_tree_middle(RC, pairs=fields)
                                    ok = _ac(guid, tel['key'], tel['handle'], mid,
                                             pad=tc1c.tree_row_pad(pairs=fields))
                                    _step({'target': tname, 'action': a, 'ok': ok})
                                elif a == 'setRowCheckboxes':
                                    entries = params['cells']
                                    result = tc_set_row_values(tel['key'], tel['handle'], entries)
                                    _step({**result, 'target': tname, 'action': a})
                                elif a == 'endEditRow':
                                    cancel = (act.params.get('cancel',False))
                                    ok = True
                                    for kind in ('action', 'commit'):
                                        mid = b'\xe2' if cancel else RS
                                        ok = _send(G.END_EDIT_ROW, tel['key'], kind=kind, middle=mid, handle=tel['handle'])['ok'] and ok
                                        if strict and not ok:break
                                    _step({'target': tname, 'action': 'endEditRow', 'ok': ok})
                                elif a == 'deleteRow':
                                    want=_confirm_of(act)
                                    def delete_current():
                                        _table_prepare_delete(c,tel['key'],tel['handle'])
                                        return _ac(G.DELETE_ROW,tel['key'],tel['handle'])
                                    if strict:
                                        result=_scenario_replay.table_source(S,c,a,tel['key'],delete_current,want)
                                        _step(dict(result,target=tname,action=a,deleted=None))
                                    else:
                                        ok=delete_current()
                                        if want is not None:
                                            try:_answer_confirm_dialog(c,want,max_wait=2.0)
                                            except Exception:pass
                                        _step(dict(target=tname,action=a,ok=ok,deleted=None))
                                    _t.sleep(0.4)
                                elif a == 'deleteRows':
                                    want=_confirm_of(act)
                                    def delete_rows():
                                        return tc_delete_rows(tel['key'],tel['handle'],confirm=None if strict else want,
                                                              scope=params['scope'],unmark=params['unmark'])
                                    result=(_scenario_replay.table_source(S,c,a,tel['key'],delete_rows,want,unmark=params['unmark'])
                                            if strict else delete_rows())
                                    _step(dict(result,target=tname,action=a))
                                elif a == 'copyRow':
                                    want=_confirm_of(act)
                                    if strict:
                                        result=_scenario_replay.table_source(S,c,a,tel['key'],lambda:_ac(G.COPY_ROW,tel['key'],tel['handle']),want)
                                        _step(dict(result,target=tname,action=a))
                                    else:
                                        ok=_ac(G.COPY_ROW,tel['key'],tel['handle'])
                                        if want is not None:
                                            try:_answer_confirm_dialog(c,want,max_wait=2.0)
                                            except Exception:pass
                                        _step(dict(target=tname,action=a,ok=ok))
                                    _t.sleep(0.4)
                                elif a == 'changeRow':
                                    _step({'target': tname, 'action': 'changeRow', 'ok': _ac(G.CHANGE_ROW, tel['key'], tel['handle'])})
                                elif a in ('selectAllRows', 'deselectAllRows', 'selectRow', 'deselectRow'):
                                    guid = {'selectAllRows': G.SELECT_ALL_ROWS, 'deselectAllRows': G.DESELECT_ALL_ROWS,
                                            'selectRow': G.SELECT_ROW, 'deselectRow': G.DESELECT_ROW}[a]
                                    mid = RC if a in ('selectRow', 'deselectRow') else b''
                                    _step({'target': tname, 'action': a,
                                                  'ok': _ac(guid, tel['key'], tel['handle'], mid)})
                                elif a == 'switchRowDeleteMark':
                                    want=_confirm_of(act)
                                    if strict:
                                        result=_scenario_replay.table_source(S,c,a,tel['key'],lambda:_ac(G.SWITCH_ROW_DELETE_MARK,tel['key'],tel['handle']),want)
                                        _step(dict(result,target=tname,action=a))
                                    else:
                                        ok=_ac(G.SWITCH_ROW_DELETE_MARK,tel['key'],tel['handle'])
                                        if want is not None:
                                            try:_answer_confirm_dialog(c,want,max_wait=3.0)
                                            except Exception:pass
                                        _step(dict(target=tname,action=a,ok=ok))
                                    _t.sleep(0.4)
                                elif a in ('expand', 'collapse'):
                                    fields = _tree_criteria(c, tel['key'], _fields_of(act))
                                    # наблюдение адресуем ТОЙ ЖЕ строке, что и действие
                                    _obs['args'] = {'row_pairs': fields} if fields else {}
                                    if a == 'expand':
                                        # subordinates="true" -> развернуть вместе с подчинёнными строками
                                        base = b'\xe2\xcb\x55' if params['subordinates'] else b'\xe1\xcb\x55'
                                        mid = tc1c.mk_tree_middle(base, pairs=fields); guid = G.EXPAND_TABLE
                                    else:
                                        mid = tc1c.mk_tree_middle(RC, pairs=fields); guid = G.COLLAPSE_TABLE
                                    ok = _ac(guid, tel['key'], tel['handle'], mid, tc1c.tree_row_pad(pairs=fields))
                                    _step({'target': tname, 'action': a, 'ok': ok})
                                elif a in ('FormField','FormItemAddition'):
                                    cn = act.get('name'); cell = cells.get(cn)
                                    for cact in list(act):
                                        ca = cact.tag.split('}')[-1]
                                        with _attempt('%s/%s' % (tname, cn), ca, cact.attrib):
                                            cell=locate(cact,cell)
                                            if not cell:
                                                _step({'target': '%s/%s' % (tname, cn), 'action': ca, 'ok': False, 'error': 'column not found'}); continue
                                            res = _replay(cell['key'], cell['handle'], cact)
                                            if isinstance(res, dict):
                                                _step(dict(res, target='%s/%s' % (tname, cn), action=ca))
                                            else:
                                                _step({'target': '%s/%s' % (tname, cn), 'action': ca, 'ok': bool(res), 'skipped': res is None})
                                else:                          # прочие элементные действия над самой таблицей (view-status, write и т.п.)
                                    res = _replay(tel['key'], tel['handle'], act)
                                    if isinstance(res,dict):_step(dict(res,target=tname,action=a))
                                    else:_step({'target': tname, 'action': a, 'ok': bool(res), 'skipped': res is None})
                            except _CellEditFailure as e:
                                _step({'target': tname, 'action': a, **e.details, 'ok': False, 'error': str(e)})
                            except tc1c.OperationError as e:
                                _step({'target': tname, 'action': a, **e.result()})
                            except _TreeCriterionError as e:
                                _step({'target': tname, 'action': a, 'ok': False, 'code': e.code, 'error': str(e)})
                            except _VerErr as e:   # метод новее подключённой платформы
                                if (a == 'gotoRow' and isinstance(e.__cause__, tc1c.OperationError)
                                        and e.__cause__.status == 13 and _fields_of(act)):
                                    _step({'target': tname, 'action': a, **_row_search_refusal(_fields_of(act))})
                                else:
                                    _step({'target': tname, 'action': a, 'ok': False, 'error': str(e), **e.details})
                elif tag in FORM_ACTIONS:
                    with _attempt('<form>', tag, node.attrib):
                        try:
                            res = _replay_form(locate(node,formobj), node)
                            _step({'target': '<form>', 'action': tag, 'ok': bool(res), 'skipped': res is None})
                        except _CellEditFailure as e:
                            _step({'action': tag, **e.details, 'ok': False, 'error': str(e)})
                        except _VerErr as e:
                            _step({'target': '<form>', 'action': tag, 'ok': False, 'error': str(e), **e.details})
                    _t.sleep(0.4)
                elif len(list(node)) > 0:            # контейнер (FormGroup, командная панель, страницы) — вглубь
                    _walk(node)
                else:
                    _step({'target': node.get('name') or tag, 'action': tag, 'ok': False, 'skipped': True})

        _walk(frm)

    def _window_action(node, tag):
        """Действие уровня окна/сессии из сценария."""
        if tag == 'Form':
            if len(node):
                _process_form(node); _t.sleep(0.4)
        elif tag=='setChecked' and node.get('guarded')=='true' and node.get('path') is not None:
            try:
                if node.get('checked') not in ('true','false'):
                    raise ValueError('setChecked requires checked="true" or "false"')
                step=dict(schema_version=1,action='set_check',form_name=node.get('form_name'),path=node.get('path'),
                          options=dict(checked=node.get('checked')=='true'),outcome='ok')
                result=_selection_recording.replay(sys.modules[__name__],c,step)
            except (ValueError,KeyError,_batches.Failure,_CellEditFailure,tc1c.OperationError) as exc:
                result=dict(ok=False,**_batches.error(exc))
            _step({**result,'action':tag,'target':'<form>'})
        elif tag == _selection_recording.TAG:
            try:
                result = _selection_recording.replay(sys.modules[__name__], c, node.semantic if node.semantic is not None else json.loads(node.attrib['payload']))
            except (ValueError, KeyError, _batches.Failure, _CellEditFailure, tc1c.OperationError) as exc:
                result = dict(ok=False, **_batches.error(exc))
            if 'skipped' in result:
                result['skipped_entries'] = result.pop('skipped')
            _step({**result, 'target': '<form>', 'action': tag})
        elif tag=='testpilotCheck':
            result=_scenario_checks.replay(S,c,node.semantic)
            _step(dict(result,action=tag,target='<check>',ok=result.get('matched') is True and result.get('ok') is True))
        elif tag == 'close':
            bound_key=_scenario_checks.bind(S,c,node) if getattr(node,'bind_targets',None) else None
            key = bound_key or ((_recorded_close_key(c,node,strict=True) if strict else _recorded_close_key(c,node)) if 'targetTitle' in node.attrib else None)
            confirm = node.get('confirm') == 'true' if node.get('confirm') in ('true', 'false') else None
            pair=getattr(node,'close_pair',None)
            native_only=node.params.get('native_only',False)
            if (strict and confirm is not None or pair) and not native_only:
                substeps=[]
                result=_scenario_replay.guarded_close(S,c,node,lambda act,out:substeps.append((act,out)),bound_key=bound_key)
                failed_answer=result.pop('recorded_answer_failure',None)
                def answer_step(act,out):
                    with _attempt(pair[1].get('name'),act.tag,act.attrib):
                        _step(dict(out,target=pair[1].get('name'),action=act.tag,index=act.index,location=act.location))
                if pair and failed_answer and not result.get('ok'):
                    _step(dict(ok=True,target='<window>',action='close',closed=None,close_pending=True,
                               close_request_accepted=True,index=node.index,location=node.location))
                    for act,sub in substeps:answer_step(act,sub)
                    failed=next(a for a in pair[2] if a.tag==failed_answer)
                    answer_step(failed,result)
                else:
                    _step({'target':'<window>','action':'close',**result,'index':node.index,'location':node.location})
                    for act,sub in substeps:answer_step(act,sub)
                    if pair:
                        answer_step(pair[2][-1],dict(ok=True,dialog_answered=result.get('dialog_answered')))
                        consumed_windows.add(id(pair[0]))
            else:
                recorded = node if progress is not None and key is None and not native_only else None
                result = _close_active_window(c, send=_send, native_only=native_only,
                                              key=key, confirm=confirm, strict=strict, recorded=recorded)
                _step({'target': '<window>', 'action': 'close', **result})
            _t.sleep(0.8)
        elif tag in ('gotoNextWindow', 'gotoPreviousWindow', 'gotoStartPage'):
            guid = {'gotoNextWindow': G.GOTO_NEXT_WINDOW, 'gotoPreviousWindow': G.GOTO_PREVIOUS_WINDOW,
                    'gotoStartPage': G.GOTO_START_PAGE}[tag]
            ok = _ac(guid, _winkey(c), None)
            _state['window_key'] = None
            _step({'target': '<window>', 'action': tag, 'ok': ok})
            _t.sleep(0.8)
        elif tag == 'activateWindow':
            ok = _ac(G.ACTIVATE, _winkey(c), None)
            _step({'target': '<window>', 'action': tag, 'ok': ok})
        elif tag == 'closeUserMessagesPanel':
            wk = _winkey(c); ok = True
            for kind in ('action', 'commit'):
                ok = _send(G.CLOSE_USER_MESSAGES_PANEL, wk, kind=kind, middle=b'')['ok'] and ok
            _step({'target': '<window>', 'action': tag, 'ok': ok})
        elif tag == 'chooseUserMessage':
            ok = _ac(G.CHOOSE_USER_MESSAGE, _winkey(c), None,
                     tc1c.mk_command(node.get('text', '')))
            _state['window_key'] = None
            _step({'target': '<window>', 'action': tag, 'ok': ok})
        elif tag == 'setFileDialogResult':
            params=decoded(node)
            mid=tc1c.mk_set_file_dialog_result(params['result'],params['filename'],params['filter_index'])
            with _file_dialogs.explicit():
                r = _send(G.SET_FILE_DIALOG_RESULT, None, kind='commit', middle=mid, pad=4)
            _step({'target': '<session>', 'action': tag, 'ok': r['ok']})
        elif tag == 'clearFileDialogResult':
            with _file_dialogs.explicit():
                r = _send(G.CLEAR_FILE_DIALOG_RESULT, None, kind='commit', middle=b'')
            _step({'target': '<session>', 'action': tag, 'ok': r['ok']})
        elif tag == 'executeCommand':
            if strict:
                result=tc_execute_command(node.params['command'])
                _step(dict(result,target='<window>',action=tag))
                _t.sleep(1.0)
                return
            wk = _winkey(c); ok = True
            for kind in ('action', 'commit'):
                ok = _send(G.EXECUTE_COMMAND, wk, kind=kind, middle=tc1c.mk_command(node.get('command', '')))['ok'] and ok
            _state['window_key'] = None
            _step({'target': '<window>', 'action': 'executeCommand', 'ok': ok})
            _t.sleep(1.0)
        elif len(list(node)) == 0:
            _step({'target': '<window>', 'action': tag, 'ok': False, 'skipped': True})

    # обход по ОКНАМ (ClientApplicationWindow) в порядке документа: форма + закрытие окна
    windows = [w for w in root.iter() if w.tag.split('}')[-1] == 'ClientApplicationWindow']
    try:
        for w in windows:
            if id(w) in consumed_windows:continue
            if progress is not None:progress.enter(w.draft_group)
            for node in list(w):
                tag = node.tag.split('}')[-1]
                try:
                    with _attempt('<form>' if tag == 'Form' else '<window>', tag, node.attrib):
                        _window_action(node, tag)
                except _VerErr as e:
                    _step({'target': '<window>', 'action': tag, 'ok': False, 'error': str(e), **e.details})

    except _ReplayStopped:
        stopped_at = len(steps) - 1

    unsupported = sorted(set(s['action'] for s in steps if s.get('skipped')) | {x['tag'] for x in plan.issues if x['code']=='unknown_container' and x.get('tag')!='uilog'})
    played = [s for s in steps if not s.get('skipped')]
    failure_code = steps[stopped_at].get('code') if stopped_at is not None else None
    return {'ok': all(s['ok'] for s in played) if played else False,
            'played': len(played), 'total': len(steps), 'unsupported': unsupported, 'steps': steps,
            **({'code': failure_code} if failure_code is not None else {}),
            **({'stopped_at': stopped_at} if stopped_at is not None else {})}

class _CellEditFailure(Exception):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


def _cell_step(result, message):
    if not result.get('ok'):
        raise _CellEditFailure(result.get('error') or message, result)
    return result


def _cell_flag(c, guid, key, handle):
    r = c.send_cmd(guid, key, handle=handle, kind='read', middle=RS)
    return _scalar(r, _bool_from_resp)


def _cell_ready(c, key, handle):
    # Composite edits require positive evidence even when optional target checks are off.
    for guid, expected, prop, code, message in (
            (G.CURRENT_VISIBLE, True, 'visible', 'target_hidden', 'the target is not visibly available'),
            (G.CURRENT_ENABLE, True, 'enabled', 'target_disabled', 'the target is not enabled'),
            (G.CURRENT_READONLY, False, 'readonly', 'readonly', 'the target is read-only')):
        if not _guid_available(c, guid):
            raise _CellEditFailure('this platform cannot verify whether the target can be edited')
        value = _cell_flag(c, guid, key, handle)
        if type(value) is not bool:
            raise _CellEditFailure('The target property could not be read: ' + prop,
                                   {'code': 'edit_state_unavailable', 'property': prop, prop: None})
        if value is not expected:
            raise _CellEditFailure(message, {'code': code, 'property': prop, prop: value})


def _table_page_error(c, key, *, strict=False, objects=None):
    """Check containing pages before table navigation or selection changes."""
    available = _guid_available(c, G.GET_CURRENT_PAGE)
    if not available and not strict:
        return None
    ancestors = []
    parent = _collection_parent(key)
    while parent and _key_class(parent) != 'ManagedForm':
        ancestors.append(parent)
        parent = _collection_parent(parent)
    for parent in reversed(ancestors):
        if _key_class(parent) != 'Group':
            continue
        page = objects.get(parent) if objects is not None else _ref_live_object(c, parent)
        if strict and not (page and page.get('type')):
            return dict(ok=False, code='page_state_unavailable', error='Could not identify a containing group.')
        if not page or page.get('type') != 'Page':
            continue
        group_key = _collection_parent(parent)
        group = objects.get(group_key) if objects is not None else _ref_live_object(c, group_key)
        if not group or group.get('type') != 'Pages' or not group.get('handle'):
            if strict:
                return dict(ok=False, code='page_state_unavailable', error='Could not identify the containing page group.')
            continue
        if not available:
            return dict(ok=False, code='page_state_unavailable', error='Could not check the active page on this platform.')
        r = c.send_cmd(G.GET_CURRENT_PAGE, group_key, kind='read', middle=RC, handle=group['handle'])
        current = _coll(r, group_key, remember=False)
        if not r.get('ok') or len(current) != 1 or not current[0].get('key'):
            return dict(ok=False, code='page_state_unavailable',
                        error='The current page could not be determined. Inspect the form before retrying.')
        if current[0]['key'] != parent:
            return dict(ok=False, code='inactive_page', page=page,
                        suggested_action='activate',
                        error='The table is on an inactive page. Activate the returned page, then retry.')
    return None


def _table_edit_diagnostic(c, key, detail):
    """Explain a refused edit only when a page group's current page proves why."""
    try:
        error = _table_page_error(c, key)
        if error and error['code'] == 'inactive_page':
            return dict(detail, **error)
    except Exception as exc:
        # Diagnostics must retain the original refused operation and its status.
        return dict(detail, diagnostic_error=str(exc))
    return detail


def _cell_window(c, expected=None):
    key = _window(c).get('key')
    if not key or (expected is not None and key != expected):
        raise _CellEditFailure('the active window changed or is unavailable; inspect it before continuing')
    return key


def _cell_result(key, before, after, text, stage, error=None):
    verified = stage == 'done' and after is not None and after == text
    result = {'ok': verified and error is None, 'target': key, 'stage': stage,
              'verified': verified, 'value_before': before, 'value_after': after,
              'changed': before != after if before is not None and after is not None else None}
    if stage == 'done' and error is None and not verified and _numeric_equivalent(text, after):
        # The protocol exposes text, not the column's data type. Do not certify codes
        # or arbitrary text as a typed number merely because parsing succeeds.
        result.update(ok=True, verified=None, verification='numeric_equivalent',
                      message='Editing finished with an equivalent numeric representation; exact text is not verified.')
        return result
    if (stage == 'done' and error is None and result['changed'] is True
            and _possibly_rounded(text, after)):
        result.update(verified=None, edit_finished=True, code='value_verification_inconclusive',
                      verification='rounded_display',
                      error='Editing finished, but the displayed precision cannot confirm the requested value.',
                      message='The displayed number is consistent with rounding. Read a more precise representation '
                              'in the form before repeating input; the exact value may already be accepted.')
        return result
    if error or not verified:
        result['error'] = error or 'the cell text after editing does not match the requested text'
    return result


def _numeric_value(value):
    from decimal import Decimal, InvalidOperation
    if not isinstance(value, str):
        return None
    # No leading zero codes, exponents, currency, dates or arbitrary whitespace.
    pattern = r'[+-]?(?:0|[1-9]\d*|[1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+)(?:[.,]\d+)?'
    if not re.fullmatch(pattern, value):
        return None
    try:
        return Decimal(re.sub(r'[ \u00a0\u202f]', '', value).replace(',', '.'))
    except InvalidOperation:
        return None


def _numeric_equivalent(wanted, actual):
    left, right = _numeric_value(wanted), _numeric_value(actual)
    return left is not None and right is not None and left == right


def _possibly_rounded(wanted, actual):
    # This is a reason to leave verification inconclusive, never proof of acceptance.
    from decimal import Decimal, localcontext, ROUND_HALF_UP, ROUND_HALF_EVEN
    left, right = _numeric_value(wanted), _numeric_value(actual)
    if left is None or right is None or left == right:
        return False
    exponent = right.as_tuple().exponent
    if exponent <= left.as_tuple().exponent:
        return False
    with localcontext() as ctx:
        ctx.prec = max(len(left.as_tuple().digits), len(right.as_tuple().digits)) + 2
        unit = Decimal(1).scaleb(exponent)
        return any(left.quantize(unit, rounding=mode) == right for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN))


def _verify_empty_cell(c, key, handle, col, window, *, row_guard=None):
    """Read the committed value behind conditional text, then cancel only our readback edit.

    Verification is excluded from both recording modes: replay needs the accepted input,
    not another edit/cancel cycle. Native fragments before and after it remain intact.
    """
    def current():
        if row_guard is not None:
            row_guard.check()
        _cell_window(c, window)
        r = tc_get_current_item(key, handle)
        if not (r.get('ok') and len(r.get('item', [])) == 1
                and r['item'][0].get('key') == col['key']):
            raise _CellEditFailure('The current editor changed during empty-cell verification.')

    current()
    if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not False:
        raise _CellEditFailure('The row must be out of edit mode before verifying its empty value.')
    mark = _native_composite_begin(c, 'verify_empty_cell')
    track, observations = c._track, _state.get('rec_obs')
    attempted = False
    try:
        c._track, _state['rec_obs'] = None, None
        attempted = True
        _cell_step(tc_change_row(key, handle), 'The cell could not be reopened for verification.')
        current()
        if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not True:
            raise _CellEditFailure('The cell editor is unavailable for verification.')
        r = tc_get_data_presentation(col['key'], col['handle'])
        return r.get('ok') and r.get('presentation') == ''
    finally:
        try:
            if attempted:
                try:
                    if row_guard is not None and (getattr(c, '_pending', 0) or
                            getattr(c, '_io_deadline', None) is not None and time.monotonic() >= c._io_deadline):
                        raise _CellEditFailure('The guarded verification edit cannot safely be restored.')
                    current()
                    mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
                    if mode is True:
                        _cell_step(tc_end_edit_row(key, handle, cancel=True),
                                   'The verification edit could not be cancelled.')
                        current()
                        mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
                    if mode is not False:
                        raise _CellEditFailure('The row edit mode is unavailable after verification.')
                except Exception as exc:
                    raise _CellEditFailure(
                        'Empty-cell verification could not restore the editor state; inspect the current window.',
                        {'code': 'verification_cleanup_failed', 'edit_mode': None}) from exc
        finally:
            c._track, _state['rec_obs'] = track, observations
            if mark is not None:
                _native_composite_end(c, mark, 'verify_empty_cell')


@_action('tc_table')
def tc_set_cell_text(key: str, column: str, text: str, handle: str) -> dict:
    """Set text in current row by column element name; empty clears. Manages edit/focus, finishes and reads
    back. Handle row_edit_pending before moving; a completed edit can have inconclusive readback (e.g.
    formatted zero).

    Details:
    Continues an open edit and preserves other cells. verified/changed describe value_before/value_after.
    empty_value can confirm a formatted blank. Numeric equivalence can yield verified=null. If
    row_edit_pending, continue at the returned editor or cancel with end_edit_row(cancel=true).
    value_verification_inconclusive is a finished edit whose display cannot confirm the exact value."""
    c = _need()
    stage, before, after, editing, window = 'check_target', None, None, False, None
    existing_edit = False
    redirected = None
    columns = []
    try:
        if _key_class(key) != 'Table':
            raise _CellEditFailure('key must address a table')
        if not column or not isinstance(text, str):
            raise _CellEditFailure('provide a column element name and text')
        window = _cell_window(c)
        _cell_ready(c, key, handle)
        if not all(_guid_available(c, g) for g in (G.CURRENT_MODE_IS_EDIT,
                                                  G.GET_CURRENT_ITEM, G.GET_CELL_TEXT)):
            raise _CellEditFailure('this platform cannot verify a complete row edit')
        mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
        if mode is None:
            raise _CellEditFailure('the current row edit mode could not be determined')
        existing_edit = mode is True
        columns = _table_columns(c, key)
        cols = [o for o in columns if o.get('name') == column]
        if len(cols) != 1:
            details = {'code': 'ambiguous_column' if cols else 'column_not_found', 'column': column}
            suggestions = [o['name'] for o in columns if o.get('title') == column and o.get('name')]
            if suggestions:
                details['suggested_columns'] = suggestions
            raise _CellEditFailure('column is missing or ambiguous; use its element name', details)
        col = cols[0]
        if col.get('type') != 'InputField':
            raise _CellEditFailure('the column does not support text input')
        _cell_ready(c, col['key'], col['handle'])
        if _guid_available(c, G.GET_CURRENT_ROW):
            rows = c.send_cmd(G.GET_CURRENT_ROW, key, handle=handle, kind='read', middle=RC)
            if not rows.get('ok') or not _rows(rows):
                raise _CellEditFailure('the table has no readable current row')
        before = _obs_cell(c, key, handle, column)
        if before is None:
            raise _CellEditFailure('the current cell text could not be read')
        stage = 'focus'
        _cell_step(tc_activate(col['key'], col['handle']), 'the column could not be activated')
        _cell_window(c, window)
        current = tc_get_current_item(key, handle)
        if not current.get('ok') or not any(o.get('key') == col['key'] for o in current.get('item', [])):
            redirected = current.get('item', [])
            raise _CellEditFailure('the requested column did not become current')
        stage = 'begin_edit'
        # Activating another column can finish the old cell's edit. Inspect the actual
        # mode before starting a new one; ChangeRow can otherwise toggle an active edit.
        mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
        if mode is False:
            _cell_step(tc_change_row(key, handle), 'row editing could not be started')
            mode = _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle)
        _cell_window(c, window)
        editing = mode is True
        if not editing:
            raise _CellEditFailure('The form did not allow this cell to enter editing.' if mode is False
                                   else 'The row edit mode could not be determined.',
                                   {'code': 'row_edit_refused' if mode is False else 'edit_state_unavailable',
                                    'edit_mode': mode})
        stage = 'input'
        _cell_step(tc_input_text(col['key'], text, col['handle']), 'text input failed')
        _cell_window(c, window)
        stage = 'finish_edit'
        _cell_step(tc_end_edit_row(key, handle), 'row editing could not be finished')
        _cell_window(c, window)
        if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is not False:
            raise _CellEditFailure('the row is still in edit mode')
        editing = False
        stage = 'verify'
        _cell_ready(c, col['key'], col['handle'])
        zero_requested = _numeric_value(text) == 0
        after = _obs_cell(c, key, handle, column, unrecognized=None if zero_requested else '')
        if zero_requested and after in ('', None):
            # Opening another editor can run form handlers and change the committed row.
            if after is None:
                reason = 'readback_unavailable'
                message = 'Editing finished. The displayed cell text could not be read.'
            else:
                reason = 'blank_display'
                message = 'Editing finished. The cell is blank and its format may hide zero.'
            result = _cell_result(key, before, after, text, stage, message + ' Check the stored value before repeating the input.')
            result.update(code='value_verification_inconclusive', verified=None, edit_finished=True,
                          verification=reason)
            return result
        if text == '' and after not in ('', None):
            stage = 'verify_empty'
            if _verify_empty_cell(c, key, handle, col, window):
                result = _cell_result(key, before, after, text, 'done')
                result.pop('error', None)
                result.update(ok=True, verified=True, verification='empty_value')
                return result
        return _cell_result(key, before, after, text, 'done')
    except _CellEditFailure as exc:
        result = _cell_result(key, before, after, text, stage, str(exc))
        for name in ('code', 'status_code', 'suggested_action', 'message', 'recovery', 'edit_mode',
                     'property', 'readonly', 'visible', 'enabled', 'column', 'suggested_columns'):
            if name in exc.details:
                result[name] = exc.details[name]
    except Exception as exc:
        result = _cell_result(key, before, after, text, stage, str(exc))
        if isinstance(exc, tc1c.OperationError):
            result.update(exc.result())
    if result.get('code') == 'row_edit_refused':
        result.update(requested_column=column, suggested_action='choose_row',
                      message='The current cell can be restricted by form rules even when its column is enabled. '
                              'Choosing the current cell may show an explanation or open its associated form; '
                              'then read get_user_message_texts. No text was entered.')
        try:
            _cell_window(c, window)
            after = _obs_cell(c, key, handle, column)
            result.update(value_after=after, changed=before != after if after is not None else None)
            if _guid_available(c, G.GET_USER_MESSAGE_TEXTS):
                messages = tc_get_user_message_texts()
                result['messages'] = messages.get('messages') if messages.get('ok') else None
                if result['messages']:
                    result['messages_scope'] = 'window'
                    result['message'] += ' Existing window messages may include earlier actions.'
        except Exception:
            pass  # Keep the original refusal when supplementary diagnostics are unavailable.
    if stage == 'input' and result.get('suggested_action') in ('start_choosing', 'set_cell_text'):
        # The composite result addresses the table, while choosing addresses its editor.
        result.update(suggested_action='get_current_item',
                      message='Text input was refused. Read the table\'s current editor; '
                              'if it selects an object, choose a value there.')
    if stage == 'finish_edit' and editing:
        try:
            _cell_window(c, window)
            if _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is True:
                current = tc_get_current_item(key, handle)
                result.update(code='row_edit_pending', edit_mode=True, edit_cancelled=False,
                              requested_column=column, current_item=current.get('item', []),
                              suggested_action='get_user_message_texts',
                              message='The row still needs validation or value selection. Input was left in edit mode. '
                                      'Inspect current_item and validation messages, then finish or explicitly cancel the row.')
                matches = [o for o in columns if len(current.get('item', [])) == 1
                           and o.get('key') == current['item'][0].get('key') and o.get('type') == 'InputField']
                if current.get('ok') and len(matches) == 1:
                    actual = matches[0]
                    _cell_ready(c, actual['key'], actual['handle'])
                    result['suggested_call'] = {'tool': 'tc_field', 'arguments': {
                        'action': 'start_choosing', 'key': actual['key'], 'handle': actual['handle']}}
                    result['message'] += ' If the current editor selects an object, use suggested_call to choose it.'
                return result
        except Exception:
            # A changed window or unreadable state must not be presented as a verified editor.
            if result.get('edit_mode') is True:
                return result
    if redirected is not None:
        result.update(code='column_focus_redirected' if redirected else 'current_column_unavailable',
                      requested_column=column,
                      current_item=redirected,
                      suggested_action='set_cell_text' if redirected else 'get_current_item',
                      message=('Inspect current_item and use its column name if it is the intended field. No text was entered.'
                                if redirected else 'The current column could not be read; no text was entered.'))
        # A focus change does not prove that two columns have the same meaning.
        # Offer an explicit retry only for one verified editable column of this table.
        if len(redirected) == 1:
            matches = [o for o in columns if o.get('key') == redirected[0].get('key')]
            if len(matches) == 1 and matches[0].get('type') == 'InputField':
                actual = matches[0]
                try:
                    _cell_window(c, window)
                    _cell_ready(c, actual['key'], actual['handle'])
                    if sum(o.get('name') == actual.get('name') for o in columns) == 1:
                        result['suggested_call'] = {'tool': 'tc_table', 'arguments': {
                            'action': 'set_cell_text', 'key': key, 'handle': handle,
                            'column': actual['name'], 'text': text}}
                        result['message'] = ('The form focused another column. No text was entered. '
                                             'Use suggested_call only if current_item is the intended column.')
                except Exception:
                    pass  # A stale, disabled or unreadable editor must not become a suggested write.
    if editing and not existing_edit:
        try:
            _cell_window(c, window)
            cancel = tc_end_edit_row(key, handle, cancel=True)
            result['edit_cancelled'] = bool(cancel.get('ok') and
                _cell_flag(c, G.CURRENT_MODE_IS_EDIT, key, handle) is False)
        except Exception:
            result['edit_cancelled'] = False
    elif existing_edit:
        # Cancelling here could delete a newly added row or discard another cell's input.
        result['edit_cancelled'] = False
    return result


@_action('tc_doc')
def tc_set_area_text(key: str, address: str, text: str, handle: str) -> dict:
    """Set a spreadsheet cell's text by address, e.g. R2C1. Selects the cell, starts and finishes editing, then
    reads the result. Empty text clears it. Returns verified, changed and value_before/value_after.

    Details:
    Numeric formatting can return verified=null with verification=numeric_equivalent. Rounded output returns
    value_verification_inconclusive: editing finished, but the exact value is not verified. Requires an
    editable document."""
    c = _need()
    stage, before, after, editing, window = 'check_target', None, None, False, None
    try:
        if not re.fullmatch(r'R[1-9]\d*C[1-9]\d*', address or '') or not isinstance(text, str):
            raise _CellEditFailure('provide one cell address such as R2C1 and text')
        if _key_class(key) != 'EditField' or _kind_of(c, key) != 'SpreadsheetDocumentField':
            raise _CellEditFailure('key must address a spreadsheet-document field')
        if not all(_guid_available(c, g) for g in (G.GET_AREA_TEXT, G.GET_CURRENT_AREA_ADDRESS,
                                                  G.BEGIN_EDIT_CURRENT_AREA, G.END_EDIT_CURRENT_AREA)):
            raise _CellEditFailure('this platform cannot verify a complete spreadsheet edit')
        window = _cell_window(c)
        _cell_ready(c, key, handle)
        stage = 'select_cell'
        if key in getattr(c, '_pending_area_edits', set()):
            raise _CellEditFailure('finish or cancel the existing cell edit first')
        _cell_step(tc_set_current_area(key, address, handle), 'the cell could not be selected')
        _cell_window(c, window)
        actual = _cell_step(tc_get_current_area_address(key, handle), 'the selected address is unavailable')['address']
        if actual != address:
            # A single coordinate inside a merged cell selects its entire merged area.
            merged = tc_included_in_merged_area(key, address, handle) if _guid_available(c, G.INCLUDED_IN_MERGED_AREA) else {}
            if not merged.get('ok') or merged.get('merged_area') != actual:
                raise _CellEditFailure('the requested cell did not become current')
        observed, before = _observe_area(c, key, handle, {'area': actual})
        if before is None:
            raise _CellEditFailure('the cell text could not be read')
        if before == text:
            return _cell_result(key, before, before, text, 'done')
        stage = 'begin_edit'
        _cell_step(tc_begin_edit_current_area(key, handle), 'cell editing could not be started')
        _cell_window(c, window)
        _cell_ready(c, key, handle)
        editing = True
        stage = 'input'
        _cell_step(tc_input_text(key, text, handle), 'text input failed')
        _cell_window(c, window)
        stage = 'finish_edit'
        _cell_step(tc_end_edit_current_area(key, handle), 'cell editing could not be finished')
        _cell_window(c, window)
        editing = False
        stage = 'verify'
        _cell_ready(c, key, handle)
        _, after = _observe_area(c, key, handle, {'area': actual})
        return _cell_result(key, before, after, text, 'done')
    except _CellEditFailure as exc:
        result = _cell_result(key, before, after, text, stage, str(exc))
    except Exception as exc:
        result = _cell_result(key, before, after, text, stage, str(exc))
    if editing:
        try:
            _cell_window(c, window)
            result['edit_cancelled'] = tc_end_edit_current_area(key, handle, cancel=True).get('ok', False)
        except Exception:
            result['edit_cancelled'] = False
    return result


def _document_bounds(c, key, handle):
    sizes = []
    for guid in (G.GET_DOC_AREA_VERTICAL_SIZE, G.GET_DOC_AREA_HORIZONTAL_SIZE):
        if not _guid_available(c, guid):
            raise ValueError('Reading document dimensions requires 1C platform 8.3.13 or newer.')
        r = c.send_cmd(guid, key, kind='read', middle=RS, handle=handle)
        size = _area_size(r['raw'], r['values']) if r.get('ok') else None
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError('the document data bounds could not be read')
        sizes.append(size)
    return tuple(sizes)


def _document_cell(address):
    m = re.fullmatch(r'R([1-9]\d*)C([1-9]\d*)', address or '')
    return tuple(map(int, m.groups())) if m else None


def _document_span(area):
    parts = (area or '').split(':')
    if len(parts) != 2:
        return None
    start, end = (_document_cell(p) for p in parts)
    if not start or not end or start[0] > end[0] or start[1] > end[1]:
        return None
    return start[0], start[1], end[0], end[1]


@_action('tc_doc')
def tc_read_document(key: str = None, handle: str = None, start_address: str = None, max_cells: int = 1000,
                     area: str = None, read_mode: typing.Literal['native','export'] = 'native',
                     filename: str = None, export_id: str = None, timeout: StrictFloat | StrictInt = None,
                     source_filename: str = None, source_location: typing.Literal['manager','client'] = None,
                     artifact_id: str = None, area_name: str = None, resolve_presentation: StrictBool = False,
                     max_response_bytes: StrictInt = None,
                     presentation: typing.Literal['cells','table'] = 'cells', header_area: str = None,
                     projection_id: str = None, section: typing.Literal[_reference_state.Details.SECTIONS] = None,
                     limit: StrictInt = None, offset: StrictInt = None) -> dict:
    """Pass a spreadsheet field address for native reading of cells, text and spans. Use area=R2C3:R8C5 on 8.3.25+. presentation="table" structures
    report rows/headers. For a new export use read_mode=export, field address and an absolute client .mxl
    filename (Save As changes the document filename). Continue that export with read_mode=export,
    export_id and start_address=next_address, omitting field address and filename. For an existing MXL,
    use read_mode=export with source_filename or artifact_id. Choose section to read saved MXL properties.

    Details:
    Native mode is passive. max_cells=1..10000 limits scanned positions. timeout is for export mode and
    covers the whole operation, default 120 seconds. New export requires an absolute client .mxl filename
    and verifies the immutable file. For later pages use read_mode=export and export_id as the source, even
    after closing the source window. A fallback to
    native for unknown text/geometry uses the live field. Existing sources use source_filename (manager by
    default; source_location=client for client paths) or artifact_id. area_name selects a saved named area. A
    connected, explicitly addressed helper with resolve_presentation can read typed display values from the
    exact file; unavailable text is reported separately. max_response_bytes defaults to 65536 for new sources
    and limits each page. Table projection discovers row layouts, groups and candidate totals; raw_rows
    preserves other text. source_row and columns.column give original RnCm positions. header_area specifies
    the full-width top. Native automatic header analysis needs the whole area within max_cells; specify a
    header or export larger reports. Reuse projection_id on subsequent pages. Whole-row
    page_coverage_complete is for that page only. Native pages can change. Generate reports separately.
    For saved properties use read_mode=export with section=values/notes/drilldowns/drawings/layout/formatting/printing.
    Read items and continue with the same section, export_id and offset=next_offset. limit defaults to 100.
    layout and printing are whole-document sections. complete reports whether the selected properties could be read."""
    if _reference_state.extended('read_document', locals()):
        return _reference_state.direct(sys.modules[__name__], 'read_document', locals())
    invalid = _document_exports.arguments_error('read_document', dict(key=key, handle=handle,
        read_mode=read_mode, filename=filename, export_id=export_id, timeout=timeout))
    if invalid:
        return dict(invalid, rows=[], complete=False)
    c = _need()
    if read_mode == 'native':
        return _read_document_native(c, key, handle, start_address, max_cells, area)
    tx = _snapshot_delivery.CURRENT.get()
    if tx is None:
        with _snapshot_delivery.delivery(_snapshot_delivery.LOCAL_READER) as direct:
            result = _document_export_pages.read(sys.modules[__name__], c, key, handle,
                        start_address, max_cells, area, filename, export_id, 120 if timeout is None else timeout)
            if direct.has_work:
                direct.note(result)
                if not direct.accepted or not direct.confirm(_state.get('_snapshot_owner'),
                                                             getattr(c, '_snapshot_generation', None)):
                    return direct.fail()
            return result
    return _document_export_pages.read(sys.modules[__name__], c, key, handle,
                        start_address, max_cells, area, filename, export_id, 120 if timeout is None else timeout)


def _read_document_native(c, key, handle, start_address=None, max_cells=1000, area=None, *, closed=None):
    result = {'ok': False, 'target': key, 'rows': [], 'complete': False, 'next_address': None,
              'scanned_cells': 0, 'nonempty_cells': 0}
    pos, width, height, total = None, None, None, None
    top, left, scan_width = 1, 1, None
    def check_cancelled():
        if closed is not None and closed.is_set():
            raise RuntimeError('The export request was cancelled.')
    try:
        check_cancelled()
        if isinstance(max_cells, bool) or not isinstance(max_cells, int) or not 1 <= max_cells <= 10000:
            raise ValueError('max_cells must be an integer from 1 to 10000')
        bounds = None
        if area is not None:
            cell = _document_cell(area)
            bounds = (*cell, *cell) if cell else _document_span(area)
            if bounds is None:
                raise ValueError('area must be a cell or rectangle such as R2C3:R8C5')
            if not _guid_available(c, G.INCLUDED_IN_MERGED_AREA):
                raise ValueError('area reading requires 1C platform 8.3.25 or newer to identify intersecting merged cells')
            top, left = bounds[:2]
            result['area'] = area
        start = _document_cell(start_address) if start_address is not None else (top, left)
        if start is None:
            raise ValueError('start_address must be a cell address such as R2C1')
        for guid in (G.GET_DOC_AREA_VERTICAL_SIZE, G.GET_DOC_AREA_HORIZONTAL_SIZE, G.GET_AREA_TEXT):
            if not _guid_available(c, guid):
                raise ValueError('reading a whole document requires 1C platform 8.3.13 or newer')
        if _key_class(key) != 'EditField' or _kind_of(c, key) != 'SpreadsheetDocumentField':
            raise ValueError('key must address a spreadsheet-document field')
        # A missing/hidden field must never look like a successfully read empty document.
        if _cell_flag(c, G.CURRENT_VISIBLE, key, handle) is not True:
            raise ValueError('the document field is not visibly available')
        height, width = _document_bounds(c, key, handle)
        bottom, right = (min(bounds[2], height), min(bounds[3], width)) if bounds else (height, width)
        scan_width = max(0, right - left + 1)
        result['dimensions'] = {'rows': height, 'columns': width}
        result['merged_cells_identified'] = _guid_available(c, G.INCLUDED_IN_MERGED_AREA)
        if bottom < top or right < left:
            if start_address is not None and start != (top, left):
                raise ValueError('start_address is outside the document data bounds')
            result.update(ok=True, complete=True)
            return result
        if not (top <= start[0] <= bottom and left <= start[1] <= right):
            raise ValueError('start_address is outside the requested area or document data bounds')
        pos = (start[0] - top) * scan_width + start[1] - left
        first, total = pos, (bottom - top + 1) * scan_width
        end = min(total, pos + max_cells)
        spans, rows = [], {}
        deadline = time.monotonic() + 10
        while pos < end:
            check_cancelled()
            if pos > first and time.monotonic() >= deadline:
                break
            row, col = divmod(pos, scan_width)
            row, col = row + top, col + left
            address = 'R%dC%d' % (row, col)
            if any(r1 <= row <= r2 and c1 <= col <= c2 for r1, c1, r2, c2 in spans):
                pos += 1
                result['scanned_cells'] += 1
                continue
            r = c.send_cmd(G.GET_AREA_TEXT, key, kind='read', middle=tc1c.mk_area(address), handle=handle)
            if not r.get('ok'):
                raise ValueError('could not read cell ' + address)
            value = _area_value(r['raw'], address, G.GET_AREA_TEXT)
            span = None
            # A rectangle can start inside an otherwise empty-looking covered cell.
            if area is not None and result['merged_cells_identified']:
                check_cancelled()
                merged, ok = _merged_area(c, key, handle, address)
                if not ok:
                    raise ValueError('could not read the merged area of cell ' + address)
                span = _document_span(merged)
                if span and not (span[0] <= row <= span[2] and span[1] <= col <= span[3]):
                    raise ValueError('inconsistent merged area for cell ' + address)
                if span:
                    anchor_address = 'R%dC%d' % span[:2]
                    if anchor_address != address:
                        check_cancelled()
                        r = c.send_cmd(G.GET_AREA_TEXT, key, kind='read', middle=tc1c.mk_area(anchor_address), handle=handle)
                        if not r.get('ok'):
                            raise ValueError('could not read merged cell ' + anchor_address)
                        value = _area_value(r['raw'], anchor_address, G.GET_AREA_TEXT)
            if value is not None and value != '':
                cell = {'address': address, 'text': value}
                if result['merged_cells_identified'] and area is None:
                    check_cancelled()
                    merged, ok = _merged_area(c, key, handle, address)
                    if not ok:
                        raise ValueError('could not read the merged area of cell ' + address)
                    span = _document_span(merged)
                if span and span[0] <= row <= span[2] and span[1] <= col <= span[3]:
                    spans.append(span)
                    row, col = span[:2]
                    cell.update(address='R%dC%d' % (row, col),
                                row_span=span[2] - row + 1, column_span=span[3] - col + 1)
                # A continuation inside a merged cell does not repeat its earlier anchor.
                anchor = (max(row, top) - top) * scan_width + max(col, left) - left
                if anchor >= first:
                    if row not in rows:
                        rows[row] = {'row': row, 'cells': []}
                        result['rows'].append(rows[row])
                    rows[row]['cells'].append(cell)
                    result['nonempty_cells'] += 1
            pos += 1
            result['scanned_cells'] += 1
        check_cancelled()
        if _cell_flag(c, G.CURRENT_VISIBLE, key, handle) is not True:
            raise ValueError('the document became unavailable while reading')
        if _document_bounds(c, key, handle) != (height, width):
            result['restart_required'] = True
            raise ValueError('the document data bounds changed; read the document again')
        result.update(ok=True, complete=pos == total)
        if pos < total:
            result['next_address'] = 'R%dC%d' % (pos // scan_width + top, pos % scan_width + left)
        return result
    except Exception as exc:
        result['error'] = str(exc)
        if pos is not None and total is not None and pos >= total:
            result['restart_required'] = True
        if pos is not None and scan_width and not result.get('restart_required'):
            result['next_address'] = 'R%dC%d' % (pos // scan_width + top, pos % scan_width + left)
        return result


@_action('tc_doc')
def tc_find_text(key: str = None, handle: str = None, text: str = None, match: typing.Literal['contains', 'exact'] = 'contains',
                 case_sensitive: bool = False, area: str = None, start_address: str = None,
                 max_cells: int = 1000, read_mode: typing.Literal['native','export'] = 'native',
                 filename: str = None, export_id: str = None, timeout: StrictFloat | StrictInt = None,
                 source_filename: str = None, source_location: typing.Literal['manager','client'] = None,
                 artifact_id: str = None, area_name: str = None, resolve_presentation: StrictBool = False,
                 max_response_bytes: StrictInt = None, section: typing.Literal[_reference_state.Details.TEXT_SECTIONS] = None,
                 limit: StrictInt = None, offset: StrictInt = None) -> dict:
    """Find literal text and cell addresses in a spreadsheet. Native mode needs its field address. Use match=contains/exact, optionally area.
    For incomplete results, continue with start_address=next_address and the same search. Use read_mode=export
    for existing MXL files, an export_id or a new export, as in read_document.

    Details:
    Default is case-insensitive. Area restrictions need 8.3.25+ natively; verified exports support them from
    8.3.13. max_cells=1..10000 limits scanned positions. An empty matches list only establishes absence in
    the successfully scanned part. Native mode preserves the selected area; new export takes a live field and
    an absolute .mxl file; reuse export_id for later reads. If read_mode=native comes with fallback_reason,
    continue on the live field. timeout is for export mode. Existing MXL sources, area_name,
    resolve_presentation and max_response_bytes work as in read_document. Output limits apply after matching
    full values. With read_mode=export, section=notes/drawings/layout/printing searches saved translations of
    notes, captions, group names or headers/footers. Continue with the same search, export_id and offset=next_offset."""
    if _reference_state.extended('find_text', locals()):
        return _reference_state.direct(sys.modules[__name__], 'find_text', locals())
    if not isinstance(text, str) or not text or match not in ('contains', 'exact') or type(case_sensitive) is not bool:
        return {'ok': False, 'code': 'invalid_search', 'error': 'Supply nonempty text, match=contains or exact, and a boolean case_sensitive.',
                'matches': [], 'complete': False}
    result = tc_read_document(key, handle, start_address=start_address, max_cells=max_cells, area=area,
                              read_mode=read_mode, filename=filename, export_id=export_id, timeout=timeout)
    rows = result.pop('rows', [])
    result['matches'] = []
    wanted = text if case_sensitive else text.casefold()
    for row in rows:
        for cell in row['cells']:
            actual = cell['text'] if case_sensitive else cell['text'].casefold()
            matches = wanted in actual if match == 'contains' else wanted == actual
            if matches:
                r, col = _document_cell(cell['address'])
                result['matches'].append(dict(address=cell['address'], row=r, column=col,
                    text=cell['text'], row_span=cell.get('row_span', 1), column_span=cell.get('column_span', 1)))
    result.update(text=text, match=match, case_sensitive=case_sensitive, match_count=len(result['matches']))
    return result


@_action('tc_form')
def tc_get_report_settings(key: str, handle: str, include_details: StrictBool = False,
                           max_rows: StrictInt = 500, timeout: StrictInt | StrictFloat = 180) -> dict:
    """Read quick report settings by the report’s ManagedForm address. settings includes logical names, values,
    use flags and comparisons. include_details=true may open and restore standard editors for periods, lists
    and hidden comparisons. Use set_report_settings to change them.

    Details:
    This is the visible quick-settings surface. Default reading is passive. enabled is the setting’s use
    flag; kind, statuses and complete/errors distinguish hidden, empty and unavailable values. Details
    recognize standard period/list/settings editors. An ordinary input title alone does not establish a
    period. Check restored for editor restoration. max_rows bounds each traversal; timeout covers the
    operation including restoration. Generate the report separately."""
    if tc1c.UI_COMPOSITION.get() is None:
        return _ui_operations.direct(sys.modules[__name__],'get_report_settings',locals())
    c=_need()
    return _report_settings.run(sys.modules[__name__],c,'get_report_settings',key,handle,
                                 include_details=include_details,max_rows=max_rows,timeout=timeout)


@_action('tc_form')
def tc_set_report_settings(key: str, handle: str, settings: list[dict],
                           max_rows: StrictInt = 500, timeout: StrictInt | StrictFloat = 180) -> dict:
    """Set quick settings on the report’s active ManagedForm.
    settings=[{name:"Warehouse",value:"Main"},{name:"Details",enabled:true}]. Use a logical name or returned
    live control address. Values can be text, choice, list, comparison or period. Writing a value enables its
    use flag unless enabled=false. Generate separately; changes before a refusal can remain.

    Details:
    Use the form address from get_report_settings. period={start:"2022-01-01",end:"2022-04-30"} uses ISO
    dates; {preset:"Localized period name"} chooses an exact preset. value chooses an existing value; text is
    literal; values replaces a list (empty clears). select uses select_value/select_values arguments, with
    expected for match. A comparison-only edit preserves usage. Only recognized owned editors are used. The
    operation reads back all accepted settings; inspect results/before/after, changes_started and
    completed_count after refusal. Some properties require newer platforms."""
    if tc1c.UI_COMPOSITION.get() is None:
        return _ui_operations.direct(sys.modules[__name__],'set_report_settings',locals())
    c=_need()
    return _report_settings.run(sys.modules[__name__],c,'set_report_settings',key,handle,
                                 settings=settings,max_rows=max_rows,timeout=timeout)


@_action('tc_field')
def tc_read_fields(targets: list[dict], properties: _batches.PropertyList = None,
                   effective: StrictBool = False) -> dict:
    """Read 1–100 field addresses in targets on one active form, without moving focus. properties defaults to ["text"]; use
    presentation, edit_text, visible/enabled/readonly or optional helper-supplied input/choice properties.
    effective checks context for requested flags. Results and TOON groups join by zero-based index. Use
    check_fields for assertions.

    Details:
    Helper properties such as mask, edit_format and type_restriction use one batch. text_edit describes
    permission to edit text. Table columns read the current row. null and unavailable explain unread values;
    choice_list may return a 50-item prefix. In TOON common applies to each group row. own_* and
    state_reasons explain effective restrictions. Read order follows inputs and can observe sequential
    changes."""
    if bad := _element_observation.public_error('read_fields', locals()):
        return bad
    c, error = _need_ver('8.3.12')
    if error: return error
    if _element_observation.enhanced('read_fields', dict(effective=effective, properties=properties)):
        return _element_observation.read_fields(sys.modules[__name__], c, targets, properties)
    return _batches.read_fields(sys.modules[__name__], targets, properties)


@_action('tc_field')
def tc_set_fields(entries: list[dict], key: str = None, handle: str = None,
                  skip_unchanged: bool = False, field_timeout: float = 5,
                  observe_changes: _action_observation.ObserveChanges | None = None,
                  diagnostics_wait: float | None = None) -> dict:
    """Fill 1–100 entries in order: {name,text}, {name,checked} or {name,select}. Supply the form for exact
    names, or give each entry its field address. select uses select_value/select_values arguments. Names
    resolve as fields appear. skip_unchanged compares confirmed values. Earlier changes can remain on
    failure; does not save.

    Details:
    Example select={values:["A","B"]}. field_timeout=0..3600 seconds per name. Matching checkboxes stay as
    they are. skip_unchanged skips exact accepted text or verified lists and reports status=skipped; a
    reference caption alone is insufficient. Named, anchored, skip and extended-selection batches require
    expected for match selections. Final values are rechecked."""
    c, error = _need_ver('8.3.12')
    if error: return error
    if (type(skip_unchanged) is not bool or type(field_timeout) not in (int, float)
            or not math.isfinite(field_timeout) or not 0 <= field_timeout <= 3600 or
            (key is None) != (handle is None)):
        return dict(ok=False, code='invalid_batch', error='Use a form address pair, boolean skip_unchanged and field_timeout=0..3600.')
    if _advanced_batches.strict_fields(entries, key, skip_unchanged):
        args=dict(entries=entries,key=key,handle=handle,skip_unchanged=skip_unchanged,field_timeout=field_timeout)
        return _selection_recording.run(sys.modules[__name__], c, 'set_fields',
            args,lambda: _advanced_batches.new_batch(sys.modules[__name__],c,'set_fields',args,
                lambda:_advanced_batches.form_write(sys.modules[__name__], c, entries, key, handle,
                                                 skip_unchanged, field_timeout)))
    return _batches.write(sys.modules[__name__], entries=entries)


@_action('tc_table')
def tc_add_rows(key: str, handle: str, rows: _batches.RowEntries,
                max_rows: int = 500, skip_unchanged: bool = False) -> dict:
    """Add and fill 1–100 rows, up to 1000 cells. Finish open row editing first.
    rows=[{cells:[{column:"ElementName",text:"…"}]}]. Each cell uses text, checked, or select. Stops at first
    refusal; earlier rows may remain. Does not save. With select or skip_unchanged, the new row must be
    independently identifiable.

    Details:
    Use expected for match selections. max_rows=1..10000 bounds proof scans. skip_unchanged skips accepted
    text or a verified unchanged list. results use 0-based indexes; added=null means creation was
    unconfirmed. Verify each row when filled."""
    c, error = _need_ver('8.3.12')
    if error: return error
    if type(max_rows) is not int or not 1 <= max_rows <= 10000 or type(skip_unchanged) is not bool:
        return dict(ok=False, code='invalid_batch', error='max_rows=1..10000; skip_unchanged is boolean.')
    if skip_unchanged or any(_advanced_batches.strict_rows(_batches.plain(r).get('cells', []), False)
                             for r in rows or [] if isinstance(_batches.plain(r), dict)):
        args=dict(key=key,handle=handle,rows=rows,max_rows=max_rows,skip_unchanged=skip_unchanged)
        return _selection_recording.run(sys.modules[__name__], c, 'add_rows',
            args,lambda:_advanced_batches.new_batch(sys.modules[__name__],c,'add_rows',args,
                lambda:_advanced_batches.add_rows(sys.modules[__name__], c, key, handle, rows, max_rows, skip_unchanged)))
    return _batches.add_rows(sys.modules[__name__], key, handle, rows)


@_action('tc_table')
def tc_set_row_values(key: str, handle: str, cells: _batches.CellEntries,
                      conditions: _row_search.Conditions = None, case_sensitive: bool = False,
                      max_rows: int = 500, skip_unchanged: bool = False) -> dict:
    """Fill cells=[{column:"ElementName",text:"…"}] or use checked/select. Optional conditions use displayed
    titles and must identify one row; default current. select supports single/multiple choice, match needs
    expected; skip_unchanged requires verified value. Finishes editing and verifies; later failure can leave
    earlier changes. Does not save or add rows.

    Details:
    Fill 1–100 cells; select accepts single or multiple choice options (values=["A","B"]). case_sensitive
    defaults false. Selection, conditions and skip operations need an independent row witness or helper
    identity (max_rows=1..10000). Checkbox-only edits can apply directly if Testpilot.epf identifies the
    current row. The normal path enters edit mode. Matching checkboxes stay as they are; accepted text or
    verified lists can be skipped. completed counts entries; stopped_at identifies the failed cell.
    edit_finished and final_verified distinguish closed editing and conclusive verification. Results are
    ordered by zero-based input index. Selection stays in place."""
    c, error = _need_ver('8.3.12')
    if error: return error
    if (type(max_rows) is not int or not 1 <= max_rows <= 10000 or
            type(skip_unchanged) is not bool or type(case_sensitive) is not bool):
        return dict(ok=False, code='invalid_batch', error='max_rows=1..10000; skip_unchanged and case_sensitive are boolean.')
    if _advanced_batches.strict_rows(cells, skip_unchanged, conditions):
        args=dict(key=key,handle=handle,cells=cells,conditions=conditions,case_sensitive=case_sensitive,
                  max_rows=max_rows,skip_unchanged=skip_unchanged)
        return _selection_recording.run(sys.modules[__name__], c, 'set_row_values',
            args,lambda:_advanced_batches.new_batch(sys.modules[__name__],c,'set_row_values',args,
                lambda:_advanced_batches.row_write(sys.modules[__name__], c, key, handle, cells,
                                                conditions, case_sensitive, max_rows, skip_unchanged)))
    return _batches.write(sys.modules[__name__], key=key, handle=handle, cells=cells)


@_action('tc_table')
def tc_get_list_settings(key: str, handle: str, max_rows: int = 500, timeout: float = 180, *,
                         sections: _list_settings.Sections = None, filter_hierarchy: bool = False,
                         conditional_details: bool = False, rule_index: int = None) -> dict:
    """Read standard list settings (filters/orders by default). sections also accepts grouping and
    conditional_appearance. filter_hierarchy adds parent/depth. Include conditional_appearance in sections
    and set conditional_details=true for rule revisions; rule_index limits details to one 0-based rule.
    Reproduce relative dates via value.

    Details:
    Values are displayed text. Convert comparison/group_type/enabled to input values for set_list_settings.
    Filter rows expose date from the Date column (empty string if empty, null if unavailable). For relative
    periods, 1C computes date. max_rows limits each table and total details to 1–10000. Closes only its own
    settings; 0<timeout<=3600."""
    c, error = _need_ver('8.3.12')
    if error: return error
    opts = dict(max_rows=max_rows, timeout=timeout, sections=sections, filter_hierarchy=filter_hierarchy,
                conditional_details=conditional_details, rule_index=rule_index)
    if _list_settings.enhanced('get_list_settings', opts):
        return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'get_list_settings', **opts)
    return _list_settings.run(sys.modules[__name__], c, key, handle, 'get', max_rows=max_rows, timeout=timeout)


@_action('tc_table')
def tc_get_list_settings_fields(key: str, handle: str, section: _list_settings.Section = 'filters',
                                max_rows: int = 500, timeout: float = 180, *,
                                max_depth: int = None, root_path: _list_settings.FieldPath = None) -> dict:
    """List field captions/paths for filters, orders, grouping, conditional_filters or conditional_fields.
    max_depth reads a bounded tree; root_path selects a branch by full path or component list. Check coverage
    flags.

    Details:
    max_depth is 1–16 and defaults to 1 for a specified branch. Tree rows include
    id,parent_id,depth,field,path,children. complete/depth_limited/truncated describe coverage. Closes only
    its own settings. 0<timeout<=3600."""
    c, error = _need_ver('8.3.12')
    if error: return error
    opts = dict(section=section, max_rows=max_rows, timeout=timeout, max_depth=max_depth, root_path=root_path)
    if _list_settings.enhanced('get_list_settings_fields', opts):
        return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'get_list_settings_fields', **opts)
    return _list_settings.run(sys.modules[__name__], c, key, handle, 'fields', section=section, max_rows=max_rows, timeout=timeout)


@_action('tc_table')
def tc_set_list_settings(key: str, handle: str, filters: _list_settings.Filters = None,
                        orders: _list_settings.Orders = None, replace: bool = False,
                        max_rows: int = 500, timeout: float = 180, *,
                        grouping: _list_settings.Groupings = None,
                        conditional_appearance: _list_settings.ConditionalRules = None,
                        conditional_updates: _list_settings.ConditionalUpdates = None) -> dict:
    """Apply filters, sorting, grouping or conditional appearance. Use displayed field caption or field_path.
    filters accept {field,comparison,value} or {group,conditions}; comparison uses English keys such as
    eq/ge/contains. Dates accept date (fixed) or localized value (relative). Append by default; replace=true
    replaces supplied sections only ([] clears one). To patch a rule use conditional_updates with the
    revision from get_list_settings(sections=["conditional_appearance"],conditional_details=true). Do not
    combine a patch with replace or conditional_appearance. On write failure, inspect partial edits before
    retrying.

    Details:
    field_path can be a displayed path or caption components from get_list_settings_fields. For a fixed date
    or time use {field:"Date",comparison:"ge",date:"1981-04-08T12:34:56"}; YYYY-MM-DD means midnight. Use no
    value or Custom date with date. For a relative date use a localized value such as Beginning of this day
    alone. Dates also work in filter groups and appearance rules. groups:
    {group:"and"/"or"/"not",conditions:[...],enabled:true}. Grouping: {field/field_path,enabled}.
    Comparisons: eq/ne/gt/ge/lt/le/contains/not_contains/filled/not_filled. enabled is boolean. Rebuild
    nested filters using parent_id; pass new condition structures instead of readback ids/depth/captions.
    conditional_appearance=[{filters:[{field:"Name",comparison:"contains",value:"x"}],fields:[{field:"Name"}],parameters:{background_color:[255,230,200],font:{size:12,bold:true}}}].
    Empty fields applies to all. conditional_updates=[{index,if_match,parameters:{text_color:[255,0,0]}}].
    Omitted parameters stay; null disables one, false sets a boolean. Applies and closes on success. Finish
    or cancel partial edits before another extended write. 0<timeout<=3600."""
    c, error = _need_ver('8.3.12')
    if error: return error
    opts = dict(filters=filters, orders=orders, replace=replace, max_rows=max_rows, timeout=timeout,
                grouping=grouping, conditional_appearance=conditional_appearance, conditional_updates=conditional_updates)
    if _list_settings.enhanced('set_list_settings', opts):
        return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'set_list_settings', **opts)
    return _list_settings.run(sys.modules[__name__], c, key, handle, 'set', filters=filters, orders=orders,
                              replace=replace, max_rows=max_rows, timeout=timeout)


@_action('tc_table')
def tc_output_list(key: str, handle: str, columns: _list_output.Columns = None,
                   only_selected: StrictBool = False, with_children: StrictBool = False,
                   timeout: StrictFloat | StrictInt = 180) -> dict:
    """Open a new spreadsheet from the standard list output dialog. columns are displayed titles; only_selected
    uses existing marks and with_children includes subordinates. Use returned document with read_document or
    write_content_to_file.

    Details:
    Column order follows the native dialog; omit columns to preserve its marks. The action leaves the source
    cursor and selection in place. On refusal inspect the returned dialog, especially after partial
    preparation."""
    c = _need()
    return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'output_list',
                                 columns=columns, only_selected=only_selected,
                                 with_children=with_children, timeout=timeout)


@_action('tc_table')
def tc_reset_list_settings(key: str, handle: str, max_rows: int = 500, timeout: float = 180) -> dict:
    """Restore all native user settings (filters, ordering, grouping, appearance). Defaults may be nonempty. Use
    clear_list_search to remove search criteria only.

    Details:
    Applies the native Defaults command and reads back the result. Unrecognized confirmation dialogs stay
    open."""
    c, err = _need_ver('8.3.12')
    if err: return err
    return _list_settings.invoke(sys.modules[__name__], c, key, handle, 'reset_list_settings',
                                       max_rows=max_rows, timeout=timeout)


# ===================== публикация групп инструментов ========================
def _ver_tuple(s):
    try: return tuple(int(x) for x in str(s).split('.'))
    except Exception: return ()

# Целевая версия платформы (env TC_PLATFORM_VERSION, напр. '8.3.24.1548'): действия, чей метод в
# этой версии ещё не существует, не публикуются, и она же используется в рукопожатии.
_TARGET = os.environ.get('TC_PLATFORM_VERSION')
if _TARGET:
    tc1c.TestClient.DEFAULT_VER = _TARGET

_CELL_LIMIT_NOTE = ('max_cell_chars limits returned cell text (0/null: full text). truncated_cells maps '
                    'column titles to zero-based indices in the returned rows/matches/row array. '
                    'Matching, counts and completeness use the original values.')


_GROUP_DOC = {
    'tc_field':    'Actions on a form field, button, group or element addition. Choose `action`.',
    'tc_table':    'Read and edit table or tree rows, manage selection and expand or collapse nodes. Choose `action`.',
    'tc_doc':      'Actions on document fields and spreadsheet areas. Choose `action`.',
    'tc_calendar': 'Actions on type="CalendarField" only. For a regular date input field, '
                   'use tc_field(action="input_text").',
    'tc_window':   'Actions on the client application window and offline conversion of object UUIDs and navigation links.',
    'tc_form':     'Actions on the managed form itself, including navigation between form elements '
                   'and reading the focused element. Choose `action`.',
    'tc_find':     'Search the UI tree for objects.',
    'tc_session':  'Connect to, launch or stop the 1C test client.',
    'tc_scenario': 'Record and replay UI scenarios.',
    'tc_app':      'Application-level state: active window, child objects, errors, dialogs, limits.',
    'tc_keyboard': 'Send keys, read or write the local client clipboard, or browse standard shortcuts offline.',
}
@_action('tc_field')
def tc_check_fields(checks: _checks.ChecksAddress, key: str = None, handle: str = None,
                    timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                    max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert one or more fields of a single active form, e.g. checks=[{name:"Amount",text:"10",visible:true}].
    Address the form for exact-name checks; otherwise supply element addresses in checks. Properties: text
    (display), presentation (accepted value), edit_text, visible, enabled, readonly, filled, checked.

    Details:
    Visibility/availability include ancestors and current pages, not clickability. Filled means nonblank
    displayed text; checked is for checkboxes/buttons. Read-only observation, no input or activation."""
    return _checks.run(sys.modules[__name__], 'check_fields', locals())


@_action('tc_table')
def tc_check_rows(key: str, handle: str, expected_rows: _checks.M.ExpectedRows,
                  mode: _checks.M.Mode = 'equals', ordered: StrictBool = False,
                  scope: _checks.M.Scope = 'all', max_rows: _checks.LimitRows = 500,
                  timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                  max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert displayed rows with expected_rows=[{"Displayed title":"Text"}]. equals/contains count duplicates;
    excludes forbids any match. Ordered contains checks a subsequence. ordered=true requires a scope other
    than selected and a mode other than excludes. [] with equals checks emptiness. scope=selected/current is
    passive; all clears selection.

    Details:
    all means selectable rows under current filters and collapsed groups. The action may move the cursor and
    checks restoration. max_rows bounds values compared, not necessarily the total. Column keys are exact
    displayed titles; a value can be {text:"2",match:"numeric"}."""
    return _checks.run(sys.modules[__name__], 'check_rows', locals())


@_action('tc_table')
def tc_check_row_count(key: str, handle: str, expected_count: _checks.M.CountExpectation,
                       conditions: _row_search.Conditions = None, case_sensitive: StrictBool = True,
                       scope: _checks.M.Scope = 'all', max_rows: _checks.LimitRows = 500,
                       timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                       max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert or verify a count without returning row values. expected_count is an integer or {min,max}.
    Example: scope="selected", expected_count=3, conditions=[{column:"Item",text:"Bolt",match:"contains"}].
    scope=selected/current preserves selection; all can clear selection. Read actual_count and matched; a
    partial read can prove a bound, not an exact total.

    Details:
    Either bound in {min,max} may be omitted. All supplied conditions must match. scope=all may move and
    restore the cursor. For form controls in the UI tree use check_objects."""
    return _checks.run(sys.modules[__name__], 'check_row_count', locals())


@_action('tc_field')
def tc_check_choice_list(key: str, handle: str, expected_items: _checks.M.TextList,
                         mode: _checks.M.Mode = 'equals', ordered: StrictBool = False,
                         source: _checks.ChoiceSource = 'auto',
                         timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                         max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert displayed choice texts, e.g. expected_items=["Alpha","Beta"], ordered=true. source=configured
    reads a closed field’s list; open uses an open list; auto picks a confirmed source.

    Details:
    Auto includes radio options. The check neither opens nor selects an item. equals/contains/excludes
    respect duplicates; ordered contains checks a subsequence. Directory-wide searches use a choice form."""
    return _checks.run(sys.modules[__name__], 'check_choice_list', locals())


@_action('tc_find')
def tc_check_objects(expected_count: _checks.M.CountExpectation, name: str = None, title: str = None,
                      cls: str = None, type: str = None, root_key: str = None,
                      scope: _checks.FindScope = 'window', timeout: _checks.Seconds = 0,
                      interval: _checks.Seconds = .25, max_differences: _checks.DifferenceLimit = 20,
                      max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert a structural UI object count with find_objects filters. expected_count=0 waits for absence,
    {min:1} for presence. root_key restricts descendants; scope="application" omits it.

    Details:
    name/title accept case-insensitive * and ?. Without a root, window scope uses the original active window.
    Application scope includes application windows and elements. Counts do not establish visibility or table
    row counts."""
    return _checks.run(sys.modules[__name__], 'check_objects', locals())


@_action('tc_window')
def tc_check_user_messages(expected_messages: _checks.M.TextList, key: str = None, handle: str = None,
                           mode: _checks.M.Mode = 'contains', ordered: StrictBool = False,
                           open_if_closed: StrictBool = False,
                           timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                           max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert window messages, e.g. expected_messages=[{text:"Required",match:"contains"}].
    equals/contains/excludes with duplicate multiplicity; equals [] requires a readable empty list. Default
    passive waiting on the original window; closed/unavailable is unknown, not empty.

    Details:
    open_if_closed=true allows one final local temporary opening/restoration, which may exceed timeout.
    Messages can belong to earlier actions."""
    return _checks.run(sys.modules[__name__], 'check_user_messages', locals())


@_action('tc_form')
def tc_check_form_state(expected_state: _checks.FormState, key: str = None, handle: str = None,
                        timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                        max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert an active managed form's state, e.g. expected_state={modified:false,
    current_pages:[{group:"Pages",page:"Main"}],current_element:"Amount"}. All specified properties must
    match. Use exact technical group/page/element names; address the form or omit for one active managed
    form.

    Details:
    No activation or changes; modified is not proof of successful database posting."""
    return _checks.run(sys.modules[__name__], 'check_form_state', locals())


@_action('tc_window')
def tc_check_window(key: str = None, handle: str = None, window_title: _checks.M.TextExpectation = None,
                    form_name: _checks.M.TextExpectation = None, window_state: _checks.WindowState = 'active',
                    timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                    max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert active/open/closed window by its discovered address, title or metadata form_name (or both
    selectors). For closed with an address, use only that previously observed window instance, even after it
    closes. For closed with selectors, verify no open window matches.

    Details:
    Default active without selectors checks an addressable work window. Native preview/unreadable state is
    unknown. No window activation or closing."""
    return _checks.run(sys.modules[__name__], 'check_window', locals())


@_action('tc_doc')
def tc_check_cells(key: str, handle: str, cells: _checks.Cells,
                   timeout: _checks.Seconds = 0, interval: _checks.Seconds = .25,
                   max_differences: _checks.DifferenceLimit = 20, max_value_chars: _checks.ValueLimit = 500) -> dict:
    """Assert spreadsheet cells, e.g. cells=[{address:"R2C1",text:"Total"},
    {address:"R2C2",text:{text:"100.00",match:"numeric"}}]. Positive RnCm coordinates or an exact merged
    rectangle.

    Details:
    Addresses outside data bounds fail even when expecting empty text; covered cells use the confirmed merged
    anchor. Empty/merged checks need supported merge metadata. Reads only requested cells, without editing or
    exporting."""
    return _checks.run(sys.modules[__name__], 'check_cells', locals())


@_action('tc_scenario')
def tc_execute_actions(steps: _ui_sequences.Steps, bindings: dict = None, timeout: float = 120,
                       result_mode: typing.Literal['summary','full'] = 'summary') -> dict:
    """Run 1–100 existing UI actions synchronously on one connection. Each step has action, target and arguments
    as needed. Use selectors or a binding created with bind, and after_window to verify navigation. Stops at
    refusal; prior changes remain.

    Details:
    Names use the action without tc_. target accepts a live address, {binding:"name"} or a unique
    name/title/cls/type/form_name with root. Bind get_active_window or a unique search.
    after_window={form_name:"...",timeout:10}. Answer dialogs explicitly with expected_question and a button.
    Summary reports stopped_at (zero-based), next_step for a safe suffix and bindings; full adds step
    results. timeout includes the queue. Supports existing UI actions, excluding session management,
    arbitrary code, nested scenarios and snapshots/paging/artifacts. get_context requires full,false without
    tables. Verify business state with check_*."""
    return _ui_operations.direct(sys.modules[__name__], 'execute_actions', locals())


@_action('tc_form')
def tc_save_baseline(filename: str, key: str = None, handle: str = None, snapshot_id: str = None,
                     root_key: str = None, read_profile: str = None, properties: list[str] = None,
                     visible_only: StrictBool = None, include_commands: StrictBool = None,
                     include_tables: StrictBool = None, max_rows: StrictInt = None,
                     elements: list[dict] = None, structure_mode: typing.Literal['equals','contains'] = 'equals',
                     ignore: list[dict] = None, table_rules: list[dict] = None, overwrite: StrictBool = False,
                     timeout: StrictFloat | StrictInt = 120, max_response_bytes: StrictInt = 65536) -> dict:
    """Save an approved portable JSON baseline using the active form or snapshot_id. elements selects stable
    field names; ignore excludes properties. include_tables with table_rules chooses rows and columns. Use a
    memory snapshot for temporary comparisons.

    Details:
    Writes within the manager’s test files. Default live capture uses field_values for the whole form without
    table rows. Example elements=[{name:"Comment"}],
    ignore=[{element:{name:"Date"},properties:["presentation"]}]. Selectors also accept class, type and
    class/name path; subtree=true excludes an entire branch. Example
    table_rules=[{table:{name:"Goods"},columns:["GoodsQuantity"],scope:"all",mode:"equals"}].
    column_by=name|title, scope=all|current|selected, mode=equals|contains; ordered and row_key are optional.
    For historical rows use explicitly proved capture_scope=observed with contains. Keep approved baselines
    when a test fails. If several all-row traversals cannot jointly be verified, use separate table
    baselines."""
    return _reference_state.direct(sys.modules[__name__], 'save_baseline', locals())


@_action('tc_form')
def tc_check_baseline(filename: str, key: str = None, handle: str = None,
                      timeout: StrictFloat | StrictInt = 0, interval: StrictFloat | StrictInt = .25,
                      io_timeout: StrictFloat | StrictInt = 120, max_differences: StrictInt = 20,
                      max_value_chars: StrictInt = 500, max_response_bytes: StrictInt = 65536,
                      diagnostics_dir: str = None) -> dict:
    """Compare the active ManagedForm (address optional) with an existing approved JSON baseline. Uses the saved
    selectors and rules across sessions, never rewrites the baseline. timeout=0 reads once; positive seconds
    poll; io_timeout bounds I/O. matched=true/false/null means proved match/mismatch/unknown.

    Details:
    diagnostics_dir optionally writes full expected/actual evidence under the artifact directory."""
    return _reference_state.direct(sys.modules[__name__], 'check_baseline', locals())


@_action('tc_doc')
def tc_get_document_areas(key: str = None, handle: str = None, filename: str = None, export_id: str = None,
                          source_filename: str = None, source_location: typing.Literal['manager','client'] = None,
                          artifact_id: str = None, name: str = None, limit: StrictInt = 100, offset: StrictInt = 0,
                          timeout: StrictFloat | StrictInt = 120, diagnostics_dir: str = None,
                          max_response_bytes: StrictInt = 65536) -> dict:
    """List named areas of a saved MXL. Use source_filename (source_location=client for client paths),
    artifact_id, export_id or a live field with a new absolute .mxl filename. Continue via export_id and next_offset.
    Use area_name in read_document.

    Details:
    source_filename defaults to a manager path; use source_location=client for a client file. Live export
    performs verified Save As and changes the file association. Name masks filter names with geometry.
    area_name also works with find_text and compare_document. Saved structural data is readable without a
    helper."""
    return _reference_state.direct(sys.modules[__name__], 'get_document_areas', locals())


@_action('tc_doc')
def tc_get_document_images(key: str = None, handle: str = None, filename: str = None, export_id: str = None,
                           source_filename: str = None, source_location: typing.Literal['manager','client'] = None,
                           artifact_id: str = None, image_name: str = None, limit: StrictInt = 100, offset: StrictInt = 0,
                           timeout: StrictFloat | StrictInt = 120, diagnostics_dir: str = None,
                           max_response_bytes: StrictInt = 65536) -> dict:
    """List saved MXL image placements, identities and hashes, without image bytes.
    Same source choices as get_document_areas; image_name filters any matching name/alias.
    Continue with export_id and next_offset. Unsupported or unproved placements are explicit."""
    return _reference_state.direct(sys.modules[__name__], 'get_document_images', locals())


@_action('tc_doc')
def tc_compare_document(baseline_filename: str, key: str = None, handle: str = None, filename: str = None,
                        export_id: str = None, source_filename: str = None,
                        source_location: typing.Literal['manager','client'] = None, artifact_id: str = None,
                        compare: list[str] = None, comparison_mode: typing.Literal['equals','contains'] = 'equals',
                        area: str = None, area_name: str = None,
                        cell_mode: typing.Literal['stored','presentation'] = 'stored', resolve_presentation: StrictBool = False,
                        ignore_cells: list[str] = None, ignore_areas: list[str] = None, ignore_images: list[dict] = None,
                        numeric_rules: list[dict] = None, image_mode: typing.Literal['bytes','pixels','stored'] = 'bytes',
                        image_positions: StrictBool = True, max_differences: StrictInt = 20,
                        max_value_chars: StrictInt = 500, max_response_bytes: StrictInt = 65536,
                        diagnostics_dir: str = None, timeout: StrictFloat | StrictInt = 120) -> dict:
    """Compare an MXL with an approved manager baseline_filename. Sources work as in get_document_areas. Select
    sections/area, ignored cells/areas/images or numeric tolerances. matched=null means evidence unavailable.

    Details:
    Default sections are cells, dimensions, merges, areas and images. Opt in to notes, drilldowns, drawings,
    layout, formatting or printing. Notes and drilldown differences include their cell address.
    contains permits extra content and omits dimensions by default. area or area_name restricts cell-based sections.
    compare=["printing"] checks the whole document's saved page settings, print area, breaks and headers/footers.
    layout compares saved groups, template settings, grid declarations and group/header colors for the whole document.
    image_mode=stored compares saved image references or embedded resources. bytes and pixels require actual content.
    ignore_images=[{name:"Logo"}] can also select by cell or kind:background.
    numeric_rules=[{area:"R1C1",tolerance:"0.01"}], or use area_name and optional decimal_separator. Stored
    values compare without 1C; presentation with resolve_presentation requires an explicitly selected helper."""
    return _reference_state.direct(sys.modules[__name__], 'compare_document', locals())


@_action('tc_session')
def tc_compare_files(baseline_filename: str, actual_filename: str = None,
                     actual_location: typing.Literal['manager','client'] = 'manager', artifact_id: str = None,
                     format: typing.Literal['auto','binary','text','csv','json','xml','xlsx'] = 'auto',
                     encoding: str = 'utf-8-sig', normalize_newlines: StrictBool = False, delimiter: str = ',',
                     ordered: StrictBool = True, columns: list[str] = None, max_differences: StrictInt = 20,
                     max_value_chars: StrictInt = 500, max_response_bytes: StrictInt = 65536,
                     diagnostics_dir: str = None, timeout: StrictFloat | StrictInt = 120) -> dict:
    """Compare baseline_filename and actual_filename on the Testpilot manager, or actual_location=client with an
    absolute path, or artifact_id. Supports binary/text/CSV/JSON/XML/XLSX. For MXL use compare_document.

    Details:
    format=auto infers the comparison. CSV supports delimiter, selected column headers and ordered=false with
    duplicates retained. Limits affect diagnosis only. Use connection_id for a client file when needed;
    omit it for two manager files or an artifact."""
    # The default location is implicit when the caller selects an artifact.
    args = dict(locals())
    for option in ('actual_location','encoding','normalize_newlines','delimiter','ordered'):
        if args[option]==_reference_state.FILES[option]:
            args.pop(option)
    return _reference_state.direct(sys.modules[__name__], 'compare_files', args)


_ACTION_GROUP = {a: g for g, acts in _ACTIONS.items() for a in acts}

# Операции, применимые к объектам любого типа (по справке клиента тестирования). Опубликованы в
# одной группе, поэтому остальным группам нужен явный указатель, где их искать.
_COMMON_ACTIONS = ('is_visible', 'is_enabled', 'get_context_menu', 'get_parent')


_PARAM_NOTE = ('\n* marks a required action parameter; the group schema treats action parameters '
               'as optional. Pass action="name" and only that action\'s parameters.')

_EFFECT_NOTE = ('\nok=true means accepted; verify effects by reading state. target_check: present, '
                'unknown (uncheckable), off (disabled); present does not prove an effect. '
                'target_hidden=true means the target exists but is invisible; it describes the element, '
                'not its ancestors. Its absence says nothing; hidden targets may still act (e.g. activate). '
                'Invalid addresses are rejected only where the address can be checked; an unverified '
                'empty read may mean a missing target. failure_context describes state/editor/choices; '
                'its complete=false means incomplete diagnostics.')



def _common_hint(group, acts, published):
    """Указатель на общие операции, опубликованные в других группах.

    `published` — карта «действие -> группа» по РЕАЛЬНО опубликованным действиям (после отсева по
    целевой версии платформы). Иначе описание рекламировало бы операцию, исключённую из enum, и
    следование указателю упиралось бы в ошибку схемы."""
    if not any('key' in inspect.signature(fn).parameters for fn in acts.values()):
        return ''                                  # группа не работает с объектами по адресу
    other = ['%s(action="%s")' % (published[a], a) for a in _COMMON_ACTIONS
             if published.get(a) and published[a] != group]
    return ('\nAlso available: %s.' % ', '.join(other)
            if other else '')


def _public_parameters(fn, mode=None):
    mode = _address_mode() if mode is None else mode
    for p in inspect.signature(fn).parameters.values():
        if fn.__name__ in ('tc_connect', 'tc_launch_client') and p.name in ('port', 'base'):
            p = p.replace(default=None)
        if fn.__name__ in ('tc_read_fields', 'tc_set_fields') and p.name in ('targets', 'entries'):
            p = p.replace(annotation=_batches.public_type(p.name, mode))
        if fn.__name__ == 'tc_check_fields' and p.name == 'checks':
            p = p.replace(annotation=_checks.ChecksRef if mode == 'id' else _checks.ChecksAddress)
        if fn.__name__ == 'tc_set_report_settings' and p.name == 'settings':
            p = p.replace(annotation=_report_settings.SettingsRef if mode=='id' else _report_settings.SettingsAddress)
        if mode == 'id':
            if p.name == 'handle':
                continue
            if p.name in ('key', 'root_key'):
                p = p.replace(name='ref' if p.name == 'key' else 'root_ref')
        yield p
    if fn.__name__ in ('tc_connect', 'tc_launch_client'):
        yield inspect.Parameter('profile', inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str)


# These operations need explicit address instructions; their common descriptions
# stay independent of the selected public address representation.
_ADDRESS_NOTES = {
    'set_report_settings': {
        'id': 'settings entries use name or a live ref from get_report_settings, all on the addressed report.',
        **dict.fromkeys(('prefix','off'),'settings entries use name or a live key/handle pair from get_report_settings, all on the addressed report.'),
    },
    'close_windows': {
        'id': 'windows/exclude use [{ref:"..."}] with window addresses from discovery.',
        **dict.fromkeys(('prefix', 'off'), 'windows/exclude use [{key:"...",handle:"..."}] with window addresses from discovery; handle is optional.'),
    },
    'execute_actions': {
        'id': 'Use {ref:"..."} for literal target/root/after_window addresses and binding values; arguments use ordinary refs.',
        **dict.fromkeys(('prefix', 'off'), 'Use {key:"...",handle:"..."} for literal target/root/after_window addresses and binding values; arguments use ordinary addresses.'),
    },
    'check_fields': {
        'id': 'checks contains {ref,...} or {name,...}; name requires the form ref.',
        **dict.fromkeys(('prefix', 'off'), 'checks contains {key,handle,...} or {name,...}; name requires the form address.'),
    },
    'read_fields': {
        'id': 'targets is an array of {ref} objects returned by discovery.',
        **dict.fromkeys(('prefix', 'off'), 'targets is an array of {key, handle} pairs returned by discovery.'),
    },
    'set_fields': {
        'id': 'entries contains {ref, text/checked/select} or {name, text/checked/select}; name requires the form ref.',
        **dict.fromkeys(('prefix', 'off'), 'entries contains {key, handle, text/checked/select} or {name, text/checked/select}; name requires the form address.'),
    },
    'get_child_objects': {
        'id': 'Address the parent with ref; children contain ref values. '
              'For a whole subtree, pass root_ref to tc_find(action="find_objects").',
        **dict.fromkeys(('prefix', 'off'),
            'Address the parent with key; children contain key and handle. '
            'Use the pair from the same object for subsequent actions that require both. '
            'For a whole subtree, pass root_key to tc_find(action="find_objects").'),
    },
    'get_parent': {
        'id': 'Address the element with ref; objects in parent contain their own ref values.',
        **dict.fromkeys(('prefix', 'off'),
            'Address the element with key and handle. Objects in parent contain their own key and handle; '
            'if the parent handle cannot be established, it is null.'),
    },
}


_DESCRIPTION_DETAILS = '\n\nDetails:\n'


def _action_description(fn, short=False):
    common, _, details = (inspect.getdoc(fn) or '').partition(_DESCRIPTION_DETAILS)
    return common if short or not details else common + '\n' + details


def _format_parameters(parameters, *, omit_null=False):
    slots = []
    for parameter in parameters:
        if parameter.default is inspect.Parameter.empty:
            slots.append(parameter.name + '*')
        elif parameter.default is None and omit_null:
            slots.append(parameter.name)
        else:
            value = 'null' if parameter.default is None else repr(parameter.default)
            slots.append(f'{parameter.name}={value}')
    return ', '.join(slots)


def _fmt_action(name, fn, *, short=False, extra='', description=None):
    """Строка действия: сигнатура, затем описание с отступом, версия платформы инлайном."""
    # Обязательность параметра отдельного действия видна в сигнатуре, даже если схема группы объявляет его optional.
    signature = _format_parameters(_public_parameters(fn), omit_null=short)
    doc = _action_description(fn, short) if description is None else description
    if extra:
        doc += '\n' + extra
    if _address_mode() == 'id':
        doc = re.sub(r'\bkey/handle\b', 'ref', doc)
        doc = re.sub(r'\broot_key\b', 'root_ref', doc)
        doc = re.sub(r'\bkey\b', 'ref', doc)
        doc = doc.replace('{ref, handle}', '{ref}')
    if name in _ADDRESS_NOTES:
        doc += '\n' + _ADDRESS_NOTES[name][_address_mode()]
    # ссылки на прежние имена инструментов -> пары «группа + действие»
    doc = re.sub(r'\btc_([a-z_]+)\b',
                 lambda m: ('%s(action="%s")' % (_ACTION_GROUP[m.group(1)], m.group(1))
                            if m.group(1) in _ACTION_GROUP and _ACTION_GROUP[m.group(1)] != m.group(0)
                            else m.group(0)), doc)
    lines = [l.strip() for l in doc.splitlines() if l.strip()]
    if short and lines:
        lines = [' '.join(lines)]
    minv = TOOL_MIN_VERSION.get('tc_' + name)
    if minv and _ver_tuple(minv) > (8, 3, 1):
        if not lines:
            lines.append('')
        lines[-1] += f' {minv}+' if short else f' (1C {minv}+)'
    return '\n'.join(['- %s(%s)' % (name, signature)] + ['    ' + line for line in lines])


def _row_arguments_error(action, kw):
    return (_row_search.public_error(action, kw) or _row_navigation.public_error(action, kw)
            or _minor_ui.public_error(action, kw) or _tree_fields_error(action, kw))


def _action_argument_error(fn, kw):
    """Validate public argument names before resolving any UI references."""
    if (fn.__name__ in ('tc_click_html_element', 'tc_set_html_value', 'tc_focus_html_element')
            and kw.get('request_id') is not None
            and any(v is not None for k, v in kw.items() if k not in ('request_id', 'action'))):
        return dict(ok=False, code='invalid_arguments', error='Pass request_id alone to retrieve the HTML action result.')
    public = list(_public_parameters(fn))
    params = {p.name: p for p in public if p.kind not in
              (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)}
    supplied = {k for k, v in kw.items() if v is not None and k != 'action'}
    unexpected = ([] if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in public)
                  else sorted(supplied - params.keys()))
    missing = [p.name for p in params.values()
               if p.default is inspect.Parameter.empty and p.name not in supplied]
    if not unexpected and not missing:
        return (_action_observation.public_error(fn.__name__[3:], kw) or
                _element_observation.public_error(fn.__name__[3:], kw) or
                _row_arguments_error(fn.__name__[3:], kw) or _value_selection.public_error(fn.__name__[3:], kw) or
                _form_observation.public_error(fn.__name__[3:], kw) or
                _list_settings.public_error(fn.__name__[3:], kw) or
                _document_exports.arguments_error(fn.__name__[3:], kw) or
                _html_dom.public_error(fn.__name__[3:], kw))
    signature = ', '.join(p.name if p.default is inspect.Parameter.empty else
                          p.name + '=' + ('null' if p.default is None else repr(p.default))
                          for p in params.values())
    return dict(ok=False, code='invalid_arguments',
                error='Use only the parameters of the selected action; supply all required parameters.',
                unexpected_parameters=unexpected, missing_parameters=missing,
                signature=f'{fn.__name__[3:]}({signature})')


def _resolve_ref_arguments(fn, kw):
    """Resolve only declared target arguments; never interpret text or row data as references."""
    params = inspect.signature(fn).parameters
    registry = _refs.for_client(_state.get('client'))
    out = dict(kw)
    for public, internal in (('ref', 'key'), ('root_ref', 'root_key')):
        if public not in out:
            continue
        if internal not in params:
            raise _refs.RefError('invalid_ref_argument', public + ' is not accepted by this action')
        key, handle = registry.resolve(out.pop(public))
        if (_element_observation.enhanced(fn.__name__[3:], kw) or
                _minor_ui.strict_address(sys.modules[__name__], fn.__name__[3:], kw, key=key)):
            # Keep the original pair; the passive strict reader will establish
            # live membership itself, including for an addressed window root.
            if not handle:
                raise _refs.RefError('ref_unavailable', 'Find the element again; this observation requires its original address.')
            _element_observation.witness_original(sys.modules[__name__],key,handle,registry._lineage.get(key,()))
            out[internal] = key
            if internal == 'key' and 'handle' in params:
                out['handle'] = handle
            continue
        if _row_navigation.CURRENT.get() is not None and fn.__name__[3:] in _row_navigation.ACTIONS:
            # The series checks the original pair and all of its ancestors
            # together. Do not rebind a handle-less or expired table ref.
            if not handle:
                raise _refs.RefError('ref_unavailable', 'Find the table again; multi-step navigation needs its original handle.')
            out.update(key=key, handle=handle)
            continue
        if fn.__name__ == 'tc_click_html_point' and public == 'ref' and handle is not None:
            # The capture and click both verify the stored address with a desktop lease.
            out.update(key=key, handle=handle)
            continue
        # Catalogue pages read saved data, not the current UI object. Resolving
        # ownership is sufficient and must not trigger a live membership probe.
        if fn.__name__ == 'tc_get_command_interface' and _command_interface.is_cached(
                _state.get('client'), key, out.get('all_sections'), out.get('refresh')):
            out[internal] = key
            continue
        # Exact membership check also protects reads against a form closed outside MCP.
        c = _state['client']
        track = getattr(c, '_track', None)
        try:
            c._track = None
            found = _ref_live_object(c, key)
            if found is not None and found.get('class') == 'ManagedForm' and found.get('handle'):
                _snapshots.observe_form(sys.modules[__name__], found)
            if found is None or (handle is not None and _collection_parent(key) is not None
                                 and found.get('handle') != handle):
                registry.discard(key)
                raise _refs.RefError('ref_unavailable', 'The element is no longer available. Find the element again.')
            handle = found.get('handle') or handle
            if internal == 'key' and 'handle' in params and handle is None:
                raise _refs.RefError('ref_unavailable', 'This object cannot be used for this action. Find its form or child elements.')
            registry.remember(key, handle)
            _form_observation.witness_address(key, handle)
        finally:
            c._track = track
        out[internal] = key
        if internal == 'key' and 'handle' in params:
            out['handle'] = handle
    return out


def _collection_parent(key):
    # Separators inside element names are not path separators.
    parts = re.findall(r'[A-Za-z][A-Za-z0-9]*(?:\[[^\[\]]*\])?', key)
    return '.'.join(parts[:-1]) if len(parts) > 1 else None


_DERIVED_REF_SOURCES = {
    'CI': G.GET_COMMAND_INTERFACE,
    'CommandPanel': G.GET_COMMAND_BAR,
    'ContextMenu': G.GET_CONTEXT_MENU,
    'MoxelEditField': G.GET_CURRENT_AREA_FIELD,
}


def _ref_live_object(c, key):
    """Re-read the exact object through its native source, including non-tree subobjects."""
    _code_execution.guard(c, G.GET_CHILD_OBJECTS, key)
    parent = _collection_parent(key)
    if not parent:
        r = c.send_cmd(G.GET_CHILD_OBJECTS, None, kind='read', middle=CHILD_MIDDLE)
        windows = tc1c.decode_collection(r['raw'], None) if r.get('ok') else []
        return next((w for w in windows if w.get('key') == key), None)
    # Named groups/fields use ordinary enumeration even if their names contain dots.
    suffix = key[len(parent) + 1:]
    source = _DERIVED_REF_SOURCES.get(suffix)
    if source:
        owner = _ref_live_object(c, parent)
        if owner is None or (suffix != 'CI' and not owner.get('handle')):
            return None
        if not _guid_available(c, source):
            return None
        r = c.send_cmd(source, parent, kind='read', middle=RC, handle=owner.get('handle'))
    else:
        r = c.send_cmd(G.GET_CHILD_OBJECTS, parent, kind='read', middle=CHILD_MIDDLE)
    candidates = (_form_observation.decode_structure(r['raw'], parent)
                  if r.get('ok') and _refs.observed(c) is not None and not source
                  else tc1c.decode_collection(r['raw'], parent) if r.get('ok') else [])
    if r.get('ok') and source:
        _find_pages.observe(c, candidates)
    return next((o for o in candidates if o.get('key') == key), None)


_LOG_CHANGING = _VERIFY_ACTIONS | frozenset({
    'click_html_point', 'select_rows',
    'connect', 'launch_client', 'disconnect', 'stop_client', 'close_window', 'activate_window',
    'goto_next_window', 'goto_previous_window', 'goto_start_page',
    'execute_command', 'answer_dialog', 'close_user_messages_panel', 'open_user_messages_panel',
    'get_user_message_texts', 'choose_user_message', 'send_keys',
    'set_fields', 'set_row_values', 'add_rows', 'set_cell_text', 'set_area_text', 'run_scenario',
    'get_list_settings', 'get_list_settings_fields', 'set_list_settings',
    'get_report_settings', 'set_report_settings',
    'get_list_search_fields', 'search_advanced', 'clear_list_search', 'reset_list_settings', 'output_list',
    'select_value', 'select_values', 'get_value_types',
    'search', 'click_html_element', 'set_html_value',
    'read_rows', 'find_rows', 'create_snapshot', 'compare_snapshot', 'get_context',
    'execute_code', 'execute_query', 'execute_custom_bsl_function',
})


def _logging_targets(arguments):
    """Resolve journal addresses without changing LRU order or sending 1C requests."""
    registry = getattr(_state.get('client'), '_object_handles', None)
    out = {}
    def visit(value):
        if isinstance(value, dict):
            for name, item in value.items():
                if name in ('ref', 'root_ref') and isinstance(item, str) and isinstance(registry, _refs.Registry):
                    key = registry._keys.get(item)
                    if key is not None:
                        out[item] = {'key': key, 'handle': registry._entries[key][1]}
                elif name in ('key', 'root_key') and isinstance(item, str):
                    out[item] = {'key': item, 'handle': value.get('handle')}
                elif name in ('targets', 'entries', 'checks', 'settings'):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(arguments)
    return out


def _dispatch_connected_action(acts, group, kw, connection_id=None):
    action = kw.get('action')
    transition_error = _scenario_draft_capture.transition_error(sys.modules[__name__],_state.get('client'),action)
    if transition_error is not None:
        return _deliver(transition_error)
    navigation = _row_navigation.CURRENT.get() if _row_navigation.multi(action, kw) else None
    expanded_history = _html_dom.expanded_history(action, kw)
    if not LOGGING or action in _call_logging.ACTIONS:
        return _dispatch_connected_action_impl(acts, group, kw, connection_id)
    journal = _state.get('_call_journal')
    if journal is None and _log_auto_start:
        start_result=tc_start_logging()
        if isinstance(start_result,dict) and start_result.get('ok') is False:
            _state['_auto_logging_error']=start_result
        journal = _state.get('_call_journal')
    call = None
    if journal is not None and journal.active:
        try:
            args = (_call_logging.html_log(action, kw)
                    if action in ('select_html_file', 'get_html_screenshot', 'click_html_point') else dict(kw))
            if action == 'launch_client':
                args = (_launch_config.REDACTOR.get() or _launch_config.Redactor(args)).arguments(args)
            if action == 'set_clipboard_text' and 'text' in args:
                args['text'] = '[clipboard text]'
            invocation = _ui_operations.BOUND.get()
            if invocation is not None:
                args['step_index'] = invocation.index
            call = journal.begin(group, action, args, _logging_targets(args))
        except Exception:
            journal.pause('log_write_failed')
    html_action = action in ('click_html_element', 'set_html_value', 'focus_html_element')
    composed = _html_dom.composed_action(action, kw)
    initial_client = _state.get('client')
    initial_pending = (vars(initial_client).get('_service_pending') or {}) if initial_client is not None else {}
    strict_mode = html_action and (composed or kw.get('visible_only') is True or initial_pending.get('strict_receipt'))
    capture_origin = _html_response.origin(initial_client) if strict_mode and initial_client is not None else None
    token = _call_logging.CURRENT.set(call)
    try:
        return _dispatch_connected_action_impl(acts, group, kw, connection_id)
    except Exception as exc:
        error = _startup_diagnostics.safe_error(exc) if action in ('launch_client', 'connect') else str(exc)
        _call_logging.observe(_profiles.redact({'ok': False, 'exception': type(exc).__name__, 'error': error}))
        raise
    finally:
        _call_logging.CURRENT.reset(token)
        if action not in ('connect','launch_client'):
            _state.pop('_auto_logging_error',None)
        if call is not None:
            try:
                result = call['result']
                failed = isinstance(result, dict) and result.get('ok') is False
                capture = None
                released = (action in ('disconnect', 'stop_client') and isinstance(result, dict)
                            and result.get('ok') is True and _state.get('client') is None)
                client = _state.get('client')
                picker_waiting = client is not None and vars(client).get('_html_file_picker_pending') is True
                point = action == 'click_html_point'
                strict_pending = (vars(client).get('_service_pending') or {}).get('strict_receipt') if client is not None else False
                strict_receipt = False
                if html_action and client is not None and kw.get('request_id'):
                    saved = vars(client).get('_html_receipts', {}).get(kw['request_id'])
                    strict_receipt = bool(saved and saved[0].get('strict_receipt') or strict_pending)
                geometry=action in _window_geometry.ACTIONS
                deadline = _html_dom.DEADLINE.get() if point or composed or geometry or navigation is not None else None
                capture_deadline = None if deadline is None else deadline - .35
                can_capture = not point or (kw.get('request_id') is None
                                            and (capture_deadline is None or capture_deadline > time.monotonic()))
                observed_action = bool(kw.get('observe_changes'))
                if observed_action and (isinstance(result, dict) and result.get('diagnostics_connection_unavailable')
                        or not _action_observation.capture_allowed(initial_client, client)):
                    can_capture = False
                    call['capture_skipped'] = 'diagnostics_state_unavailable'
                if action in ('launch_client', 'wait_client_ready', 'list_connections'):
                    can_capture = False
                    call['capture_skipped'] = 'startup_diagnostics' if action == 'launch_client' else 'connection_status'
                scope = tc1c.UI_COMPOSITION.get()
                if (action == 'select_rows' or action == 'set_check' and kw.get('checked') is not None
                        or action == 'execute_choice_from_menu' and _minor_ui.multiline(kw.get('index'))
                        or action == 'set_list_settings' and _minor_ui.has_date(kw)):
                    if client is None or client is not initial_client or not _minor_ui.safe(client) or failed:
                        can_capture = False
                        call['capture_skipped'] = 'composed_operation_state'
                if _ui_operations.enhanced(action, kw) and _ui_operations.BOUND.get() is None:
                    can_capture = False
                    call['capture_skipped'] = 'composed_operation'
                elif scope is not None and (scope.unknown or scope.pair or not client or getattr(client, '_pending', 0)
                                             or time.monotonic() >= scope.deadline-.35):
                    can_capture = False
                    call['capture_skipped'] = 'composed_operation_state'
                guarded_capture = html_action and (strict_mode or strict_receipt or strict_pending)

                def html_capture_current():
                    return (client is not None and client is initial_client and _state.get('client') is client
                            and _html_response.origin_current(client, capture_origin)
                            and not vars(client).get('_service_pending') and not vars(client).get('_pending', 0)
                            and not vars(client).get('_interrupted')
                            and (capture_deadline is None or capture_deadline > time.monotonic()))

                if guarded_capture:
                    if strict_receipt or not html_capture_current():
                        can_capture = False
                        call['capture_skipped'] = 'pending_receipt_or_deadline'
                selection_capture = (action in ('select_value', 'select_values', 'get_value_types', 'set_fields', 'set_row_values', 'add_rows')
                                     or _list_settings.enhanced(action, kw) or _document_exports.composed(action, kw))
                if selection_capture:
                    if (client is None or vars(client).get('_pending') or vars(client).get('_interrupted')
                            or failed and result.get('code') in ('selection_timeout', 'batch_interrupted', 'list_settings_timeout', 'search_timeout')):
                        can_capture = False
                    selection_deadline = _html_dom.DEADLINE.get()
                    if selection_deadline is not None:
                        capture_deadline = selection_deadline - .35
                        can_capture = can_capture and capture_deadline > time.monotonic()
                    if not can_capture:
                        call['capture_skipped'] = 'pending_receipt_or_deadline'
                if geometry:
                    can_capture=(can_capture and client is initial_client and client is not None
                                 and not _window_geometry.pending(client)
                                 and (capture_deadline is None or capture_deadline>time.monotonic())
                                 and isinstance(result,dict) and result.get('ok') is True)
                    if not can_capture:call['capture_skipped']='geometry_state_or_deadline'
                if navigation is not None:
                    can_capture = (can_capture and navigation.capture_allowed(sys.modules[__name__])
                                   and capture_deadline is not None and capture_deadline > time.monotonic())
                    if not can_capture:
                        call['capture_skipped'] = 'row_navigation_state_or_deadline'
                check_action = action in _checks.ACTIONS
                check_effect = check_action and isinstance(result, dict) and (
                    result.get('selection_changed') or result.get('shortcut_sent') is not False
                    and 'shortcut_sent' in result)
                if check_action:
                    # A refused/uncertain assertion must not provoke another
                    # request on a pending transport or a historical target.
                    can_capture = can_capture and _checks.capture_allowed(client, result)
                    if not can_capture:
                        call['capture_skipped'] = 'check_state_unavailable'
                if action=='get_screenshot' and failed and call.get('picture') is None and (
                        kw.get('filename') is not None or kw.get('return_image') is False
                        or result.get('code') in ('invalid_artifact_filename','artifact_exists','invalid_arguments')):
                    # Rejected explicit save requests have not captured a
                    # picture; automatic logging must not perform the capture.
                    can_capture=False
                    call['capture_skipped']='screenshot_request_refused'
                if (action not in _form_observation.OFFLINE and not _document_exports.historical(action, kw)
                        and action not in ('run_scenario', 'run_compatible_scenario', 'get_html_screenshot', 'select_html_file',
                                           'get_clipboard_text', 'set_clipboard_text')
                        and not (isinstance(result, dict) and (result.get('status_code') == 15 or
                                 isinstance(result.get('dialog'), dict) and result['dialog'].get('kind') == 'file_dialog'))
                        and not released and not picker_waiting and not expanded_history and can_capture
                        and not (action == 'get_html' and kw.get('cursor') is not None)
                        and (journal.mode == 'all' or (journal.mode == 'actions' and (action in _LOG_CHANGING or action=='set_window_geometry' or failed or check_effect)))):
                    def capture():
                        if check_action:
                            if not _checks.capture_allowed(client, result):
                                raise _screenshots.CaptureError('check_capture_skipped','The check connection is no longer available.')
                            with _batches.observations(client), _refs.observation(client):
                                token = _checks.ACTIVE.set(True)
                                try:
                                    return _screenshots.capture(client)
                                finally:
                                    _checks.ACTIVE.reset(token)
                        # The journal writes its finish event before invoking us.
                        # Recheck after that I/O; a forced disconnect may have run.
                        if observed_action and not _action_observation.capture_allowed(client, _state.get('client')):
                            raise _screenshots.CaptureError('diagnostics_capture_skipped', 'The observation connection is no longer available.')
                        if guarded_capture and not html_capture_current():
                            raise _screenshots.CaptureError('html_capture_skipped', 'The HTML connection, pending state or deadline changed.')
                        if selection_capture and (client is not initial_client or _state.get('client') is not client
                                or getattr(client, '_pending', 0) or getattr(client, '_interrupted', False)
                                or capture_deadline is not None and time.monotonic() >= capture_deadline):
                            raise _screenshots.CaptureError('selection_capture_skipped', 'The selection connection, pending state or deadline changed.')
                        if geometry and (client is not initial_client or _state.get('client') is not client
                                or _window_geometry.pending(client)
                                or capture_deadline is not None and time.monotonic()>=capture_deadline):
                            raise _screenshots.CaptureError('window_geometry_capture_skipped','The geometry connection or deadline changed.')
                        if navigation is not None:
                            if not navigation.capture_allowed(sys.modules[__name__]) or time.monotonic() >= capture_deadline:
                                raise _screenshots.CaptureError('row_navigation_capture_skipped', 'The navigation connection or deadline changed.')
                            with _batches.observations(client), _html_dom.operation_budget(client, capture_deadline):
                                return _screenshots.capture(client, deadline=capture_deadline)
                        if capture_deadline is None:
                            return _screenshots.capture(client)
                        with _html_dom.operation_budget(client, capture_deadline):
                            return _screenshots.capture(client, deadline=capture_deadline)
                journal.finish(call, capture)
            except Exception:
                journal.pause('log_write_failed')
        stop_reason = None
        if _state.get('client') is None:
            if action in ('disconnect', 'stop_client'):
                stop_reason = action
            elif action in ('connect', 'launch_client') and not _connections.owns_launch(_state):
                # Pool.finish will discard this connection. Finish its journal first,
                # after recording the failed call, so retention can reclaim it.
                stop_reason = action + '_failed'
        if journal is not None and stop_reason is not None:
            try:
                journal.stop(reason=stop_reason,wait_pdf=False)
            except Exception:
                journal.pause('log_write_failed')


def _dispatch_connected_action_impl(acts, group, kw, connection_id=None):
    echo_target = kw.get('ref', kw.get('key'))
    name = kw.pop('action', None)
    fn = acts.get(name)
    if fn is None:
        raise ValueError('%s: unknown action %r. Available: %s' % (group, name, ', '.join(sorted(acts))))
    bound_step = _ui_operations.BOUND.get()
    if bound_step is not None:
        meter = _protocol_stats.start(bound_step.scope.c, bound_step.args.get('include_protocol_stats'))
        try:
            result = _ui_sequences.invoke_bound(sys.modules[__name__], bound_step, fn)
        finally:
            if meter is not None:
                meter.stop()
                bound_step.protocol_stats = meter.result()
        if meter is not None and isinstance(result, dict):
            result = dict(result, protocol_stats=bound_step.protocol_stats)
        _call_logging.observe(_profiles.redact(result))
        return result
    if _ui_operations.enhanced(name, kw):
        return _ui_operations.connected(sys.modules[__name__], name, kw, connection_id)
    client = _state.get('client')
    if (client is not None and vars(client).get('_ui_action_unsettled')
            and name not in ('connect','launch_client','disconnect','stop_client','list_connections','get_logging_status','stop_logging','list_profiles','list_shortcuts','wait_client_ready')):
        result = tc1c.UnsettledAction().result()
        if connection_id: result['connection_id'] = connection_id
        _call_logging.observe(result)
        return _deliver(result)
    if name in _checks.ACTIONS:
        return _checks.connected(sys.modules[__name__], name, kw, connection_id)
    leave_delete_question = (_compatible_raw.get() and name == 'switch_row_delete_mark'
                             and 'confirm' in kw and kw['confirm'] is None)
    kw = {k: v for k, v in kw.items() if v is not None}
    navigation = _row_navigation.CURRENT.get() if _row_navigation.multi(name, kw) else None
    argument_error = (_batches.property_error(kw.get('properties')) if name == 'read_fields' else None) or _action_argument_error(fn, kw)
    if navigation is not None and argument_error is None:
        try:
            navigation.admission(sys.modules[__name__])
            if _address_mode() == 'id':
                # Resolve only the local witness, before any helper/UI preflight.
                key, handle = _refs.for_client(navigation.client).resolve(kw['ref'])
                if not handle:
                    raise _refs.RefError('ref_unavailable', 'Find the table again; multi-step navigation needs its original handle.')
            else:
                _response.check_ref_args(kw)
                key, handle = kw.get('key'), kw.get('handle')
            try:
                tc1c.validate_address(key, handle)
            except ValueError as exc:
                raise _row_navigation.Refusal('invalid_arguments', 'Use the original table address returned by discovery.', target_check='invalid') from exc
            navigation.key, navigation.handle = key, handle
        except (_row_navigation.Refusal, _refs.RefError, OSError, RuntimeError, ValueError) as exc:
            argument_error = navigation.failure(sys.modules[__name__], exc)
    if argument_error is None and name in ('get_screenshot','get_html_screenshot'):
        try:_artifacts.destination(sys.modules[__name__],kw.get('filename'),kw.get('return_image',True))
        except _artifacts.ArtifactError as exc:argument_error=exc.result()
    if argument_error:
        if navigation is not None:
            argument_error = navigation.result(argument_error)
            if _address_mode() == 'id':
                argument_error = navigation.present(sys.modules[__name__], argument_error)
        if name=='get_state_presentation':
            argument_error=_state_presentation_envelope(argument_error,kw.get('structured'))
        if connection_id is not None:
            argument_error['connection_id'] = connection_id
        _call_logging.observe(argument_error)
        return _deliver(argument_error)
    if leave_delete_question:
        # A compatible step can leave the question for the next step to answer.
        kw['confirm'] = None
    scenario = name in ('run_scenario', 'run_compatible_scenario')
    result_mode = kw.get('result_mode', 'summary')
    if scenario and result_mode not in ('summary', 'full'):
        result = dict(ok=False, code='invalid_result_mode', error='result_mode must be summary or full.')
        if connection_id is not None:
            result['connection_id'] = connection_id
        _call_logging.observe(result)
        return _deliver(result)
    from contextlib import nullcontext
    client = _state.get('client')
    element_receipt = (_element_observation.transport_stamp(client) if client is not None and
                       (_element_observation.enhanced(name, kw) or name == 'find_objects' and kw.get('cursor')) else None)
    deadline = _html_dom.DEADLINE.get()
    if (client is not None and name=='select_html_file' and kw.get('request_id') is None
            and _file_dialogs.reserved(client)):
        result=_file_dialogs.reserved_error(client)
        if connection_id is not None:result['connection_id']=connection_id
        _call_logging.observe(result)
        return _deliver(result)
    local_diagnostic = name in ('wait_client_ready', 'list_connections') or name in _window_geometry.ACTIONS
    budget = (nullcontext() if local_diagnostic or navigation is not None else _html_dom.operation_budget(client, deadline) if deadline is not None else
              _html_dom.wait_budget(client, kw.get('timeout', 5.0))
              if name in ('wait_html_element', 'wait_html_page') and client is not None else nullcontext())
    preflight_token = None
    html_call = (_html_response.begin(client, name, kw)
                 if not local_diagnostic and name not in _form_observation.OFFLINE and not _document_exports.historical(name, kw) and _execution.get() is None and _format_result is not None else None)
    html_token = _html_response.CURRENT.set(html_call) if html_call is not None else None
    meter = _protocol_stats.start(client, kw.get('include_protocol_stats'))
    try:
        with budget, _form_observation.input_witness(), (html_call.bind(kw) if html_call is not None else nullcontext()), \
                (_element_search.address_evidence(client) if name in _element_observation.FIND_ACTIONS and
                 element_receipt is None and client is not None else nullcontext()), \
                (_refs.lineage_capture(client) if element_receipt is not None else nullcontext()):
            if html_call is not None:
                kw = html_call.resolve(kw)
            if (name not in _form_observation.OFFLINE and not _document_exports.historical(name, kw) and client is not None and not (name == 'get_html' and kw.get('cursor') is not None)
                    and vars(client).get('_html_file_picker_pending') is True and name not in (
                    'disconnect', 'stop_client', 'get_logging_status', 'start_logging', 'stop_logging', 'select_html_file',
                    'wait_client_ready', 'list_connections', *_window_geometry.ACTIONS)):
                _html_capture.preflight(client, deadline or time.monotonic() + 3)
                client._html_file_picker_pending = False
            if client is not None and ((name == 'get_html_screenshot' and SCREENSHOTS)
                                       or (name == 'select_html_file' and kw.get('request_id') is None)):
                window = _html_capture.preflight(client, deadline or time.monotonic() + 30, _html_dom.ACTION_FEATURE[name])
                preflight_token = _html_capture.PREFLIGHT.set((client, window))
            if _address_mode() == 'id':
                if any(k in kw for k in ('key', 'handle', 'root_key')):
                    raise _refs.RefError('invalid_ref_argument', 'Use ref or root_ref returned by the tools.')
                if name == 'set_fields':
                    kw = _batches.resolve_arguments(sys.modules[__name__], name, kw)
                if name=='set_report_settings':
                    kw=_report_settings.resolve_arguments(sys.modules[__name__],kw)
                if 'ref' in kw or 'root_ref' in kw:
                    kw = _resolve_ref_arguments(fn, kw)
            else:
                _response.check_ref_args(kw)
                if name=='set_report_settings':
                    kw=_report_settings.resolve_arguments(sys.modules[__name__],kw)
            if name in _batches.FIELD_ACTIONS and not (name == 'set_fields' and _address_mode() == 'id'):
                kw = _batches.resolve_arguments(sys.modules[__name__], name, kw)
            if html_call is not None:
                html_call.check_transport()
            try:
                bound = inspect.signature(fn).bind(**kw)
            except TypeError as e:
                message = str(e)
                if _address_mode() == 'id':
                    message = message.replace("'key'", "'ref'").replace("'root_key'", "'root_ref'")
                raise ValueError('%s(action="%s"): %s' % (group, name, message))
            bound.apply_defaults()
            S = sys.modules[__name__]
            res = _scenario_draft_capture.run(S,client,name,lambda:
                _action_observation.run(S,client,name,bound.arguments,lambda: fn(*bound.args, **bound.kwargs)))
            if meter is not None:
                meter.stop()
            if isinstance(res, _screenshots.Screenshot):
                metadata = dict(res.metadata)
                if connection_id is not None:
                    metadata['connection_id'] = connection_id
                _call_logging.observe(metadata, res)
                if not res.include_image:
                    return _deliver(metadata)
                return _deliver(_screenshots.Screenshot(res.png, metadata))
            if element_receipt is not None:
                with _html_response._lock(client):
                    _element_observation.require_origin(sys.modules[__name__], client, element_receipt)
                    if _address_mode() == 'id':
                        res = _refs.present(res, name, _refs.for_client(client))
                    _element_observation.require_origin(sys.modules[__name__], client, element_receipt)
            elif navigation is None and not local_diagnostic and name not in _form_observation.OFFLINE and _address_mode() == 'id' and _state.get('client') is not None:
                if html_call is not None and html_call.strict_receipt:
                    with _html_response._lock(client):
                        if not _html_response.origin_current(client, html_call.receipt_witness):
                            res = _html_response.historical_result(res)
                            html_call.aliases = False
                        res = _refs.present(res, name, _refs.for_client(_state['client']))
                else:
                    original=None
                    scoped_pair=(name=='delete_view_status_item' or
                                 name in ('expand','collapse') and _key_class(bound.arguments.get('key'))=='Group')
                    if (name in _table_details.ACTIONS or
                            scoped_pair or
                            _minor_ui.strict_address(sys.modules[__name__],name,bound.arguments) and
                            (name!='execute_choice_from_menu' or not res.get('ok') or res.get('mode')=='context_path')):
                        original=(bound.arguments.get('key'),bound.arguments.get('handle'))
                    if original is not None:
                        res = _refs.present(res,name,_refs.for_client(_state['client']),original_target=original)
                    else:
                        res = _refs.present(res,name,_refs.for_client(_state['client']))
            elif _address_mode()!='id' and not _checks.ACTIVE.get() and _state.get('client') is not None:
                _checks.remember_public_windows(_state['client'],name,res)
    except _refs.RefError as exc:
        res = {'ok': False, 'code': exc.code, 'error': str(exc), **_snapshot_delivery.effects()}
        if name == 'select_html_file' and exc.code == 'html_item_stale':
            res.update(stage='check_target', selected=False)
    except _batches.Failure as exc:
        res = {'ok': False, **_batches.error(exc)}
    except _code_execution.Failure as exc:
        res = exc.result
    except _screenshots.CaptureError as exc:
        res = dict(ok=False, code=exc.code, error=str(exc))
        if name == 'select_html_file':
            res.update(stage='check_target', selected=False)
    except tc1c.OperationError as exc:
        res = exc.result()
        if _address_mode() == 'id' and navigation is None:
            res.pop('target', None)
    except (OSError, RuntimeError, ValueError) as exc:
        if navigation is not None:
            res = navigation.failure(sys.modules[__name__], exc)
        elif meter is not None and meter.elapsed_ms is None and isinstance(exc, (OSError, tc1c.ResyncError)):
            res = (exc.result() if isinstance(exc, tc1c.UnsettledAction) else
                   dict(ok=False, code='operation_failed', error=str(exc)))
        else:
            raise
    finally:
        if meter is not None:
            meter.stop()
        if preflight_token is not None:
            _html_capture.PREFLIGHT.reset(preflight_token)
        if html_token is not None:
            _html_response.CURRENT.reset(html_token)
    if name=='get_state_presentation':
        res=_state_presentation_envelope(res,kw.get('structured'))
    if meter is not None and isinstance(res, dict):
        res = dict(res, protocol_stats=meter.result())
    if navigation is not None:
        res = navigation.result(res)
        if _address_mode() == 'id':
            res = navigation.present(sys.modules[__name__], res)
    if connection_id is not None:
        if not isinstance(res, dict):
            res = {'ok': True, 'message': res}
        res = {**res, 'connection_id': connection_id}
        if name in ('set_cell_text', 'get_cell_text') and isinstance(res.get('suggested_call'), dict):
            res['suggested_call']['arguments']['connection_id'] = connection_id
    if name in ('connect', 'launch_client') and _state.get('profile') and isinstance(res, dict):
        res['profile'] = _state['profile']
    if isinstance(res,dict):
        journal=_state.get('_call_journal')
        if name in ('connect','launch_client','stop_client','disconnect') and journal is not None and journal.provenance:
            res.setdefault('logging_id',journal.directory.name)
            if journal.pdf_status is not None:
                res['pdf_status']=('finalizing' if name in ('stop_client','disconnect') and journal.pdf_status=='pending'
                                   and _state.get('client') is None else journal.pdf_status)
        logging_error=_state.pop('_auto_logging_error',None)
        if logging_error is not None:res['logging_error']=logging_error
    res = _profiles.redact(res)
    snapshot_delivery = _snapshot_delivery.CURRENT.get()
    pending_snapshot = snapshot_delivery is not None and snapshot_delivery.has_work
    if name == 'get_clipboard_text' and isinstance(res, dict) and isinstance(res.get('text'), str):
        _call_logging.observe(dict(res, text='[clipboard text]'))
    else:
        _call_logging.observe({**res, 'snapshot_delivery': 'pending'} if pending_snapshot and isinstance(res, dict) else res)
    if local_diagnostic:
        return res if name == 'wait_client_ready' else _deliver(res)
    if scenario:
        res = _response.scenario_result(res, result_mode)
        journal = _state.get('_call_journal')
        if _call_logging.CURRENT.get() is not None and journal is not None:
            try:
                status = journal.status()
                fields=('active','reason','journal','report','allure_results')
                if journal.provenance:fields+=('logging_id','pdf_status','pdf_report','pdf_artifact_id','report_errors')
                res = dict(res,logging={k:status[k] for k in fields if status.get(k) is not None})
            except Exception:
                pass  # Optional report links cannot replace the completed scenario result.
    if _execution.get() is None:
        pool = _connection_pool()
        with pool.lock:
            connection_count = len(pool.entries)
        client = _state.get('client')
        window_state = dict(vars(client).get('_mcp_window_state', {})) if client is not None else {}
        res = _response.compact_result(res, name, echo_target, connection_count, window_state)
        html_delivery = _html_context_snapshots.CURRENT.get()
        if html_delivery is not None and html_delivery.prepared is not None:
            res = html_delivery.present(res, toon=_response.FORMAT == 'toon')
        elif html_call is not None and _response.FORMAT == 'toon':
            res = html_call.present(res)
            if html_call.encoded is not None:
                res = html_call.encoded
        elif html_call is not None and html_call.strict_receipt and not _html_response.origin_current(client, html_call.receipt_witness):
            res = _html_response.historical_result(res)
        delivered = _deliver_form_result(res, name, snapshot_delivery)
        if client is not None:
            client._mcp_window_state = window_state
        return delivered
    html_delivery = _html_context_snapshots.CURRENT.get()
    if html_delivery is not None and html_delivery.prepared is not None:
        res = html_delivery.present(res)
    return _deliver_form_result(res, name, snapshot_delivery)


def _deliver_form_result(result, action, transaction):
    addrs = ('tc_' + action) in _response.ADDR_TOOLS
    mcp = _execution.get() is None and _format_result is not None
    if transaction is not None and transaction.has_work:
        # Capture the intended response BEFORE handing it to the formatter.
        # Pre-encoding TOON here also makes conversion a single pass.
        transaction.note(None, result)
        prepared = _response.respond_action(result, action, addrs=addrs) if mcp else result
        transaction.note(prepared, result)
        return _deliver(prepared)
    if mcp and action in _form_observation.OFFLINE | _form_observation.LIVE | {'compare_snapshot'}:
        try:
            # An isolated UTF-16 code unit is valid in the stored Python
            # value, but not in an unescaped MCP UTF-8 response.
            json.dumps(result, ensure_ascii=False).encode('utf-8')
        except UnicodeError:
            stats = {'protocol_stats': result['protocol_stats']} if 'protocol_stats' in result else {}
            return _deliver(dict(ok=False, code='snapshot_encoding_failed',
                error='A value contains an unpaired UTF-16 code unit that this MCP response cannot encode. '
                      'Saved snapshots are unchanged.', **_snapshot_delivery.effects(), **stats))
    if mcp and (action == 'read_fields' or _response.FORMAT == 'toon' and action in ('get_context', 'read_snapshot')):
        return _deliver(_response.respond_action(result, action, addrs=addrs))
    return _deliver(result, addrs=addrs)


def _finish_registration(connection, pool):
    with pool.lock:
        pool.finish(connection)
        if connection is not None and pool.entries.get(connection.id) is not connection:
            _snapshot_storage().drop_contexts(connection.state.get('_snapshot_owner'))
            _document_export_storage().drop_owner(connection.state.get('_snapshot_owner'))


def _finish_forced_disconnect(connection, pool=None):
    try:
        tc_disconnect()
        journal = _state.get('_call_journal')
        if journal is not None:
            try: journal.stop(reason='disconnect',wait_pdf=False)
            except Exception: journal.pause('log_write_failed')
    finally:
        _finish_registration(connection, pool or _connection_pool())


def _dispatch_action(acts, group, kw):
    name = kw.get('action')
    if name in _diagnostic_reads.ACTIONS and name in acts and _diagnostic_reads.ACTIONS[name] == group:
        return _diagnostic_reads.dispatch(sys.modules[__name__], name, kw)
    if group == 'tc_scenario' and name in acts:
        S=sys.modules[__name__]
        invalid=_scenario_uilog.arguments_error(S,name,kw,raw=False)
        if invalid:return _deliver(invalid)
        if _scenario_uilog.is_local(name,kw):
            return _deliver(_scenario_uilog.local(S,name,kw))
        if _scenario_uilog.prepare_replay(name,kw) and _scenario_uilog.PREPARED.get() is None:
            invalid=_action_argument_error(acts[name],{k:v for k,v in kw.items() if k!='connection_id'})
            if invalid:return _deliver(invalid)
            plan=None
            try:
                pool=_connection_pool()
                entry=pool.select(kw.get('connection_id'),offline=True)
                state=entry.state if entry else _state.data()
                c=state.get('client')
                if c is None:return _deliver(dict(ok=False,code='not_connected',error='Connect to a test client first.',executed=0,played=0))
                stamp=_scenario_uilog.transport(c)
                plan,report=_scenario_uilog.admission(S,kw,state)
                if report is not None and not report['ok']:return _deliver(report)
                token=_scenario_uilog.PREPARED.set((plan,c,stamp))
                try:
                    return _dispatch_action(acts,group,dict(kw,connection_id=entry.id) if entry else kw)
                finally:_scenario_uilog.PREPARED.reset(token)
            except _scenario_uilog.ScenarioError as exc:
                return _deliver(dict(exc.result(),executed=0,played=0))
            except _connections.ConnectionError as exc:
                return _deliver(dict(ok=False,code=exc.code,error=str(exc),**exc.details))
            finally:
                if plan is not None:plan.release()
    if _reference_state.extended(name, kw) and name in acts and _reference_state.ACTIONS.get(name, 'tc_doc') == group:
        return _reference_state.execute(sys.modules[__name__], name, kw)
    if _ui_operations.enhanced(name, kw) and name in acts and group == _ui_operations.GROUPS.get(name):
        return _ui_operations.dispatch(sys.modules[__name__], acts, group, kw)
    if name in _checks.ACTIONS and name in acts and group == _checks.ACTIONS[name]:
        return _checks.dispatch(sys.modules[__name__], acts, group, kw)
    if name in _navigation_links.ACTIONS and name in acts and group == 'tc_window':
        return _deliver(_navigation_links.dispatch(name, kw))
    invalid = (_report_settings.public_error(name,kw,_address_mode()) or _element_observation.public_error(name, kw) or _row_arguments_error(name, kw) or
               (_value_selection.public_error(name,{k:v for k,v in kw.items() if v is not None}) if name=='select_values' or
                name=='select_value' and kw.get('search_in_choice') is not None else None))
    if invalid is not None:
        return _deliver(invalid)
    if (kw.get('action') in _form_observation.LIVE or kw.get('action') in ('read_document', 'find_text')) and _snapshot_delivery.CURRENT.get() is None:
        with _snapshot_delivery.delivery(_snapshot_delivery.LOCAL_READER) as tx:
            result = _dispatch_action(acts, group, kw)
            failure = tx.finish(result == tx.expected)
            return _deliver(failure) if failure is not None else result
    kw = dict(kw)
    name = kw.get('action')
    connection_id = kw.pop('connection_id', None)
    connection = None
    profile = None
    helper_epf = None
    code_processor = None
    client_files_dir = None
    password_token = None
    launch_redactor_token = None
    deadline_limited_queue = False
    try:
        invalid = _form_observation.public_error(name, kw) or _document_exports.arguments_error(name, kw) or _window_geometry.public_error(name, kw)
        if invalid:
            return _deliver(invalid)
        if name not in acts:
            return _dispatch_connected_action(acts, group, kw)
        if name == 'get_artifact_link':
            invalid=_action_argument_error(acts[name],{k:v for k,v in kw.items() if v is not None})
            if invalid:return _deliver(invalid)
            return _deliver(_artifacts.link(kw.get('artifact_id'),kw.get('logging_id'),kw.get('report'),connection_id,
                                            kw.get('timeout') if kw.get('timeout') is not None else 120,_html_dom.DEADLINE.get()))
        if name == 'wait_client_ready':
            invalid = _connection_readiness.public_error(name, kw) or _action_argument_error(acts[name], kw)
            if invalid is not None:
                return _deliver(invalid)
            try:
                witness = _connection_readiness.ADMISSION.get() or _connection_readiness.capture_admission(_connection_pool(), connection_id)
            except _connections.ConnectionError as exc:
                return _deliver(_connection_readiness.connection_failure(exc))
            deadline = _html_dom.DEADLINE.get() or time.monotonic() + _connection_readiness.timeout_value(kw)
            def invoke():
                return _dispatch_connected_action(acts, group, kw, witness.entry.id if witness.entry else None)
            deadline_token = _html_dom.DEADLINE.set(deadline)
            try:
                with _connection_readiness.admitted(witness, _connection_readiness.QUEUE_DEADLINE.get()):
                    result = _connection_readiness.with_connection(witness, deadline, invoke)
            finally:
                _html_dom.DEADLINE.reset(deadline_token)
            return _deliver(result) if isinstance(result, dict) else result
        if name in ('connect', 'launch_client', 'list_connections', 'list_profiles', 'list_shortcuts') or (
                name == 'disconnect' and kw.get('force') is True):
            # The processing path is a launch setting consumed below, not a handler argument.
            arguments = ({k: v for k, v in kw.items() if k not in ('code_epf', 'code_processor')}
                         if name in ('connect', 'launch_client') else kw)
            argument_error = _action_argument_error(acts[name], arguments)
            if argument_error:
                return _deliver(argument_error)
        if name == 'run_compatible_scenario':
            if kw.get('framework') == 'vanessa':
                invalid = _action_argument_error(acts[name], {k: v for k, v in kw.items() if v is not None})
                if invalid:
                    return _deliver(invalid)
                origin = _compatible_origin.set(connection_id)
                try:
                    return _dispatch_connected_action_impl(acts, group, kw)
                finally:
                    _compatible_origin.reset(origin)
            if kw.get('check_only') is True and connection_id is None:
                return _dispatch_connected_action_impl(acts, group, kw)
        if name in ('list_connections', 'list_profiles', 'list_shortcuts'):
            if connection_id is not None:
                raise _connections.ConnectionError('invalid_connection_id', f'{name} does not select a connection; omit connection_id.')
            if name in ('list_profiles', 'list_shortcuts'):
                return _dispatch_connected_action_impl(acts, group, kw)
            return _dispatch_connected_action(acts, group, kw)
        if name in ('connect', 'launch_client'):
            args = {k: v for k, v in kw.items() if k != 'action' and v is not None}
            if ('code_epf' in args or 'code_processor' in args) and (_execution.get() is None or name != 'launch_client'):
                raise _profiles.ProfileError('profile_only_setting', 'The processing path or embedded processor is set in the server settings or a launch profile.')
            args, profile = _profiles.resolve(name, args)
            helper_epf = args.pop('code_epf', None)
            code_processor = args.pop('code_processor', None)
            client_files_dir = args.pop('client_files_dir', None)
            kw = {'action': name, **args}
            if profile is not None:
                password_token = _profiles.PASSWORD.set(args.get('password'))
            bound = inspect.signature(acts[name]).bind(**args)
            bound.apply_defaults()
            params = bound.arguments
            launching = name == 'launch_client'
            spec = None
            if launching:
                invalid=_window_geometry.resolution_error(params.get('screen_resolution'),params.get('desktop'))
                if invalid:return _deliver(invalid)
                launch_redactor_token = _launch_config.REDACTOR.set(_launch_config.Redactor(params))
                spec = _launch_config.validate_launch(params['base'], params.get('server', False), params.get('extra_args'))
                environment = spec.database_key()
            connection = _connection_pool().reserve('127.0.0.1' if launching else params['host'], params['port'],
                launch=launching, connection_id=connection_id,
                base=spec.display if spec is not None else None, user=params.get('user'))
            kw['port'] = connection.port
            if launching:
                connection.environment_base = environment
                connection.state['_launch_environment_base'] = environment
        else:
            refs = [kw[k] for k in ('ref', 'root_ref') if kw.get(k) is not None]
            refs.extend(_batches.refs(name, kw))
            refs.extend(_report_settings.refs(name,kw))
            connection = _connection_pool().select(connection_id, refs, stop=name == 'stop_client',
                                                    offline=name in _form_observation.OFFLINE)
        if name == 'disconnect' and kw.get('force') is True:
            # Validate before interrupting: a malformed request must have no side effects.
            inspect.signature(acts[name]).bind(**{k: v for k, v in kw.items() if k != 'action' and v is not None})
            pool = _connection_pool()
            journal=connection.state.get('_call_journal') if connection is not None else None
            result = pool.force_disconnect(connection, functools.partial(_finish_forced_disconnect, connection, pool))
            if journal is not None and journal.provenance:
                result['logging_id']=journal.directory.name
                if result.get('cleanup_pending'):result['logging_state']='closing'
                if journal.pdf_status is not None:result['pdf_status']=journal.pdf_status
            return _deliver(result)
        queue_budget = _html_dom.queue_budget(_html_dom.DEADLINE.get())
        if queue_budget is not None and queue_budget <= 0:
            if _row_navigation.multi(name, kw):
                return _deliver(_row_navigation.expired_queue(name, kw))
            return _deliver(_html_dom.expired_queue())
        pool = _connection_pool()
        deadline_limited_queue = ((name in ('select_value', 'select_values', 'get_value_types','get_report_settings','set_report_settings') or _minor_ui.new_selection(name,kw) or _row_navigation.multi(name, kw) or name in _window_geometry.ACTIONS or _list_settings.enhanced(name, kw) or _html_dom.expanded_history(name, kw) or _html_dom.composed_action(name, kw) or _document_exports.composed(name, kw)
                                   or _html_dom.bounded_context_read(name, kw)) and queue_budget is not None
                                  and queue_budget <= pool.wait_timeout)
        with pool.use(connection, action=name, timeout=queue_budget), _html_dom.readiness_phase(name, kw):
            prepared=_scenario_uilog.PREPARED.get() if name=='run_scenario' else None
            if prepared is not None:
                _,owner,stamp=prepared
                if _state.get('client') is not owner or _scenario_uilog.transport(owner)!=stamp:
                    return _deliver(dict(ok=False,code='connection_changed',error='The scenario connection changed before execution.',executed=0,played=0))
            if name == 'launch_client':
                _state['_code_epf'] = helper_epf
                _state['_code_processor'] = code_processor
            elif name == 'connect' and (capture := _state.get('_startup_capture')) is not None and capture.mask is not None:
                launch_redactor_token = _launch_config.REDACTOR.set(capture.mask)
            previous_profile = _state.get('profile')
            previous_client = _state.get('client')
            if profile is not None:
                _state['profile'] = profile
            try:
                if _row_navigation.multi(name, kw):
                    with _row_navigation.admitted(sys.modules[__name__], name, kw):
                        return _dispatch_connected_action(acts, group, kw, connection.id if connection else None)
                return _dispatch_connected_action(acts, group, kw, connection.id if connection else None)
            except Exception as exc:
                if name not in ('connect', 'launch_client'): raise
                failure = (exc.result() if isinstance(exc, tc1c.ConnectionFailure) else
                           {'ok': False, 'code': 'connection_failed', 'error': _startup_diagnostics.safe_error(exc)})
                journal=_state.get('_call_journal')
                if journal is not None and journal.provenance:
                    failure['logging_id']=journal.directory.name
                    if journal.pdf_status is not None:failure['pdf_status']=journal.pdf_status
                log_error=_state.pop('_auto_logging_error',None)
                if log_error is not None:failure['logging_error']=log_error
                return _deliver(_profiles.redact({**failure, 'connection_id': connection.id}))
            finally:
                if name in ('connect','launch_client'):_state.pop('_auto_logging_error',None)
                if profile is not None and name == 'connect' and _state.get('client') is previous_client:
                    _state['profile'] = previous_profile
                if name in ('connect','launch_client'):
                    current_client=_state.get('client')
                    if current_client is not previous_client or current_client is None:
                        _state.pop('_client_files_trust',None)
                        if client_files_dir and current_client is not None and _connections.client_connected(current_client):
                            _state['_client_files_trust']=dict(root=client_files_dir,client=current_client,
                                origin=_html_response.transport_stamp(current_client),
                                helper_instance=(vars(current_client).get('_testpilot_service') or {}).get('html_instance'))
                if name in ('connect', 'launch_client', 'disconnect', 'stop_client'):
                    _finish_registration(connection, _connection_pool())
    except (_connections.ConnectionError, _profiles.ProfileError, _launch_config.ConfigError) as exc:
        if (deadline_limited_queue and exc.code == 'connection_busy'
                and 'queue_timeout' in getattr(exc, 'details', {})):
            if _row_navigation.multi(name, kw):
                return _deliver(_row_navigation.expired_queue(name, kw))
            return _deliver(_html_dom.expired_queue())
        if name == 'select_html_file' and kw.get('request_id') and exc.code in ('connection_not_found', 'not_connected'):
            return _deliver(_html_dom.fail('request_unavailable', 'The file selection request is unavailable on this connection.'))
        if name == 'click_html_point' and kw.get('request_id') and exc.code in ('connection_not_found', 'not_connected'):
            return _deliver(_html_dom.fail('request_unavailable', 'The HTML point result is unavailable on this connection.'))
        result = {'ok': False, 'code': exc.code, 'error': str(exc), **getattr(exc, 'details', {})}
        result = _row_navigation.zero(name, kw, result, stage='queue' if exc.code == 'connection_busy' else 'check_target')
        if exc.code in ('connection_required', 'connection_not_found', 'not_connected'):
            result['connections'] = _connection_pool().list()
        if name=='get_state_presentation':
            result=_state_presentation_envelope(result,kw.get('structured'))
        return _deliver(_profiles.redact(result))
    finally:
        if launch_redactor_token is not None:
            _launch_config.REDACTOR.reset(launch_redactor_token)
        if password_token is not None:
            _profiles.PASSWORD.reset(password_token)
