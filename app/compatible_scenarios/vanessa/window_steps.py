"""Read windows and warning text for registered Vanessa steps."""

from contextlib import contextmanager
from decimal import Decimal
import re
import time

import _checks
import _code_execution
import _element_observation
import _refs
import _snapshots
import tc1c

from ..errors import Failure
from ..shared.bsl.language import value_in
from . import syntax, ui_steps as ui, values
from .data_steps import _bsl
from .language_steps import async_timeout, observation_attempts, running_settings, save_to_variable, seconds
from .project import setting


_SYSTEM_TITLES = frozenset({
    '1С:Предприятие', '1C:Enterprise', 'Отчет об ошибке', 'Report about error',
    'Подробный текст ошибки', 'Error info',
})
_MODAL_TITLES = _SYSTEM_TITLES | {
    'Выбор типа данных', 'Список значений', 'Данные были изменены', 'Предупреждение безопасности',
}
_DIALOG_FORMS = {'MessageBox', 'ErrorWindow', 'ОбщаяФорма.Вопрос'}
_FORM_CLASSES = {'ManagedForm', 'UnmanagedForm'}
_WINDOW_CLASSES = {'MainFrame', 'HomePage', 'SecondaryFrame', 'Dialog'}
_PANEL_NAMES = {
    'SubSystems': ('панельразделов', 'разделов', 'sectionpanel', 'sectionspanel', 'panoulcompartimentelor',
                   'thanhlệnphầnhành'),
    'SWINOpened': ('панельоткрытых', 'открытых', 'openitemspanel', 'openeditemspanel', 'panoulcelordeschise',
                   'thanhlệnhmở'),
    'SWINFP': ('менюфункций', 'функций', 'functions', 'functionsmenu', 'functionmenu', 'meniulfuncțiilor',
               'menuchứcnăng'),
    'SWINCSC': ('панельфункцийтекущегораздела', 'функций', 'functions', 'panoulfuncțiilorsecțiuniicurente'),
    'SWINFavorites': ('панельизбранного', 'избранное', 'favoritespanel'),
    'SWINHistory': ('панельистории', 'история', 'historypanel'),
}
_PANEL_TITLE_ALIASES = {
    'панельразделов': _PANEL_NAMES['SubSystems'],
    'панельоткрытых': _PANEL_NAMES['SWINOpened'],
    'менюфункций': _PANEL_NAMES['SWINFP'],
    'панельфункцийтекущегораздела': _PANEL_NAMES['SWINFP'] + _PANEL_NAMES['SWINCSC'],
}
_PANEL_SELECTORS = {'разделов': 'панельразделов', 'открытых': 'панельоткрытых', 'функций': 'панельфункцийтекущегораздела',
                    'functions': 'панельфункцийтекущегораздела'}


def _active(run, *, optional=False):
    result = run.call('get_active_window')
    if result.get('key'):
        return result
    if not optional:
        raise Failure('target_not_found', 'There is no addressable active window.')
    return None


def _reset_context(run):
    from .managed_steps import _session_key

    if not (run.fixed_forms or run.fixed_tables):
        return
    session = _session_key(run)
    run.fixed_forms.pop(session, None)
    run.fixed_tables.pop(session, None)


def _caption(run, window):
    title = window.get('_window_caption', window.get('title'))
    if title is None or ('_window_caption' not in window and 'form_name' in window):
        # get_active_window can report the child form's caption when the window has none.
        saved = next((item for item in _application_windows(run) if item['key'] == window['key']), None)
        title = saved.get('title') if saved is not None else None
    if not isinstance(title, str):
        raise Failure('observation_incomplete', 'The window caption could not be confirmed.')
    return title


def form_opened(run, entry, args, step):
    window = _active(run)
    _reset_context(run)
    title = run.text(args[0])
    def observe():
        return ui._one(ui.candidates(run, title, cls='ManagedForm', root=window['key']),
                       f'Cannot resolve form {title!r} in the active window.', optional=True)

    return run.check(run.poll(15, observe, strict_deadline=True),
                     'The expected form did not open in that window.', title=title)


def wait_other_window(run, entry, args, step):
    title, requested = (run.text(arg) for arg in args)
    _reset_context(run)

    def observe():
        window = _active(run, optional=True)
        return window is not None and _caption(run, window) != title

    timeout = async_timeout(run, step, requested)
    run.check(run.poll(timeout, observe, interval=1, initial_delay=1),
              'No active window with a different caption was observed.', title=title)
    pause = seconds(setting(running_settings(run), 'ПаузаПриОткрытииОкна', 'pauseonwindowopening', default=0))
    if pause:
        time.sleep(min(pause, run.left()))
        run.left()
    return True


def _current_form(run, window):
    return ui._one(ui.candidates(run, None, cls='ManagedForm', root=window['key']),
                   'Cannot resolve the current form uniquely.', optional=True)


def wait_modified(run, entry, args, step, *, expected):
    from .managed_steps import _session_key

    fixed = run.fixed_forms.get(_session_key(run)) if run.fixed_forms else None

    def observe():
        form = fixed
        if form is None:
            window = _active(run, optional=True)
            form = _current_form(run, window) if window is not None else None
        if form is None:
            return False
        modified = run.call('current_modified', **ui.address(form)).get('modified')
        return modified is expected

    timeout = async_timeout(run, step, run.text(args[0]))
    return run.check(run.poll(timeout, observe, interval=1, initial_delay=1),
                     'The form did not reach the expected modification state.', expected=expected)


def remember_window_title(run, entry, args, step):
    _reset_context(run)
    save_to_variable(run, args[0], _caption(run, _active(run)))
    return True


def remember_form_name(run, entry, args, step):
    _reset_context(run)
    form = _current_form(run, _active(run))
    if form is None:
        raise Failure('target_not_found', 'There is no current form in the active window.')
    name = form.get('form_name')
    if not isinstance(name, str):
        raise Failure('observation_incomplete', 'The technical name of the current form is unavailable.')
    save_to_variable(run, args[0], name)
    return True


def remember_object_ref(run, entry, args, step, *, serialized=False):
    link = _active(run).get('url')
    if not link:
        raise Failure('observation_incomplete', 'The active window has no navigation link.')
    decoded = run.R._navigation_links.from_link(link)
    if not decoded['ok']:
        raise Failure(decoded['code'], decoded['error'])
    reference = value_in({'$type': 'ref', 'metadata': decoded['metadata'], 'uuid': decoded['uuid']})
    value = reference
    if serialized:
        value = _bsl(run, 'Результат = ЗначениеВСтрокуВнутр(Параметры["ref"]);', ref=reference)
        if not isinstance(value, str) or not value:
            raise Failure('observation_incomplete', 'The internal reference string could not be read.')
    else:
        source, current = run.sessions.target(source=True), run.sessions.target()
        identity = getattr(source.entry, 'environment_base', None)
        same_base = source is current or bool(identity and identity == getattr(current.entry, 'environment_base', None))
        if not same_base:
            uuid = _bsl(run, 'Результат = XMLСтрока(Параметры["ref"]);', ref=reference)
            if not isinstance(uuid, str) or uuid.lower() != reference['uuid']:
                raise Failure('observation_incomplete', 'The reference could not be resolved in the source infobase.')
    save_to_variable(run, args[0], value)
    return True


def _application_windows(run):
    return [window for window in run.call('get_child_objects', scope='application')['children']
            if window.get('class') in _WINDOW_CLASSES]


def window_from_table(run, entry, args, step):
    texts = [values.text(row[0]).lower() for row in run.table(step, literal_linebreaks=True)]

    def observe():
        if not texts:
            return False
        windows = _application_windows(run)
        captions = [window['title'].lower() for window in windows if isinstance(window.get('title'), str)]
        if any(text in caption for caption in captions for text in texts):
            return True
        if len(captions) != len(windows):
            raise Failure('observation_incomplete', 'An open window has an unknown caption.')
        return False

    if args:
        _reset_context(run)
        if not texts:
            return False
        return run.poll(seconds(run.text(args[0])), observe, interval=1, initial_delay=1)
    result = observe()
    _reset_context(run)
    return result


def _panel_name(text):
    return re.sub(r'[\s_-]', '', text or '').lower()


def _matching_panel(run, items, name, *, direct):
    interface_keys = {item['key'] for item in items if item.get('class') == 'CI'}
    for item in items:
        cls = item.get('class')
        if cls != 'CIGroup' and cls not in _PANEL_NAMES:
            continue
        parent = run.R._collection_parent(item['key']) or ''
        if direct and parent not in interface_keys and not parent.endswith('.CI'):
            continue
        title = _panel_name(item.get('title'))
        if name in (_panel_name(item.get('name')), title, _panel_name(cls)):
            return item
        if name in _PANEL_NAMES.get(cls, ()) or title in _PANEL_TITLE_ALIASES.get(name, ()):
            return item
    return None


def _find_panel(run, selector):
    name = _panel_name(selector)
    name = _PANEL_SELECTORS.get(name, name)
    if not name:
        raise Failure('invalid_step_arguments', 'The panel name is empty.')
    main = ui._one([win for win in _application_windows(run) if win['class'] == 'MainFrame'],
                   'Cannot resolve the main window uniquely.', optional=True)
    trees = {}

    def direct(win):
        if win is None or win['key'] in trees:
            return None
        key = win['key']
        result = run.call('get_command_interface', key=key, allow_failure=True)
        if result.get('ok') is False:
            if result.get('code') == 'command_interface_unavailable':
                return None
            raise Failure(result.get('code', 'observation_incomplete'),
                          result.get('error', 'The command interface could not be read.'), action_result=result)
        items = result['commands']
        trees[key] = items
        if panel := _matching_panel(run, items, name, direct=True):
            return key, panel, items
        return None

    if target := direct(main) or direct(_active(run, optional=True)):
        return target
    for key, items in trees.items():
        if panel := _matching_panel(run, items, name, direct=False):
            return key, panel, items
    raise Failure('target_not_found', 'The requested command panel was not found.', panel=selector)


def choose_panel_command(run, entry, args, step):
    selector, choice = (run.text(arg) for arg in args)
    window, panel, items = _find_panel(run, selector)
    prefix = panel['key'] + '.'
    expected = choice.lower()

    def matches(items, field, *, mask=False):
        return [item for item in items if item.get('class') == 'CIButton' and item['key'].startswith(prefix)
                and isinstance(item.get(field), str)
                and (syntax.matches_mask(item[field].lower(), expected) if mask else item[field].lower() == expected)]

    def read():
        return run.call('get_command_interface', key=window)['commands']

    for field in ('title', 'name'):
        first = True

        def find_unique():
            nonlocal first, items
            if not first:
                items = read()
            first = False
            found = matches(items, field)
            return found[0] if len(found) == 1 else None

        target = run.poll(10, find_unique, interval=1, strict_deadline=True)
        if target is not None:
            break
    else:
        target = ui._one(matches(read(), 'title', mask=True),
                         f'Cannot resolve command {choice!r} in panel {selector!r} uniquely.')
    result = run.call('click', **ui.address(target))
    _reset_context(run)
    return result


def _form(reader, window):
    return next((obj for obj in reader.window_tree(window['key']).values()
                 if obj.get('class') in _FORM_CLASSES), None)


def _message_field(reader, window):
    elements = list(reader.window_tree(window['key']).values())
    version = _element_observation.version(reader.c)
    if version is None or version >= (8, 3, 15):
        named = next((obj for name in ('message', 'поле', 'errorinfo') for obj in elements
                      if (obj.get('name') or '').casefold() == name), None)
        if version is not None:
            return named
    legacy = next((obj for obj in elements if obj.get('class') == 'EditField'), None)
    if version is not None:
        return legacy
    if legacy != named:
        raise Failure('observation_incomplete', 'The platform version is needed to identify the warning text.')
    return legacy


def _find_warning(reader, titles, *, by_form):
    for window in reader.roots(public=True).values():
        if by_form and (window.get('home_page') or window['class'] == 'HomePage'):
            continue
        title = window.get('title')
        if title in titles:
            return window
        if by_form and not window.get('is_main') and window['class'] != 'MainFrame':
            form = _form(reader, window)
            if form:
                form_name = form.get('form_name')
                if form_name is None:
                    raise Failure('observation_incomplete', 'The possible warning form could not be identified.')
                if form_name in _DIALOG_FORMS or not form_name.strip() and _message_field(reader, window) is not None:
                    return window
        if title is None:
            raise Failure('observation_incomplete', 'A window caption could not be confirmed.')
    return None


@contextmanager
def _reading(run, *, ordered=False):
    sessions = run.sessions
    target = sessions.target()
    try:
        with sessions.context(target):
            with _element_observation.observing(run.R, target.client, 'vanessa_windows') as reader:
                yield reader
                reader.verify(ordered=ordered)
    except (_checks.Failure, _code_execution.Failure, _refs.RefError, _snapshots.Failure, OSError,
            tc1c.OperationError, tc1c.UnsettledAction, tc1c.ConnectionFailure, tc1c.ResyncError) as exc:
        result = _element_observation.failure(exc)
        code = result['code']
        reconnect = (code == 'connection_reconnect_required' or isinstance(exc, (tc1c.UncertainReply, tc1c.ResyncError))
                     or getattr(target.client, '_pending_uncertain', False)
                     or not run.R._connections.client_connected(target.client))
        if reconnect:
            result.update(reconnect_required=True, suggested_action='connect')
        if isinstance(exc, OSError) and not isinstance(exc, (TimeoutError, tc1c.UncertainReply)):
            code = 'transport_error'
        elif reconnect:
            code = 'connection_reconnect_required'
        elif _element_observation.transport_stamp(target.client) != target.stamp:
            code = 'connection_changed'
        elif code == 'connection_reply_pending' or isinstance(exc, TimeoutError) and getattr(target.client, '_pending', 0):
            code = 'transport_error'
            result.update(code='connection_reply_pending', suggested_action='wait_client_ready')
        if time.monotonic() >= sessions.deadline:
            code = 'scenario_timeout'
        raise Failure(code, result['error'], action_result=result) from exc


def _observe(run, titles, *, read_text, by_form=False):
    with _reading(run, ordered=read_text) as reader:
        window = _find_warning(reader, titles, by_form=by_form)
        if window is None:
            return None if read_text else False
        if reader.public(window) is not True:
            raise Failure('observation_incomplete', 'The warning window could not be addressed.')
        if not read_text:
            return True
        field = _message_field(reader, window)
        if field is None or reader.public(field) is not True or not isinstance(field.get('title'), str):
            raise Failure('observation_incomplete', 'The warning text could not be read.')
        return field['title']


def remember_window_count(run, entry, raw_args, step):
    with _reading(run) as reader:
        count = len(reader.roots(public=True))
    save_to_variable(run, raw_args[0], Decimal(count))
    return True


def remember_field_title(run, entry, raw_args, step):
    name = run.text(raw_args[0]).casefold()
    with _reading(run, ordered=True) as reader:
        window = reader.active()
        if reader.public(window) is not True:
            raise Failure('observation_incomplete', 'The active window could not be addressed.')
        field = next((obj for obj in reader.window_tree(window['key']).values()
                      if (obj.get('name') or '').casefold() == name), None)
        if field is None:
            raise Failure('target_not_found', 'The named element is absent from the active window.')
        if reader.public(field) is not True or not isinstance(field.get('title'), str):
            raise Failure('observation_incomplete', 'The element title could not be read.')
        title = field['title']
    save_to_variable(run, raw_args[1], title)
    return True


def warning_text_absent(run, entry, raw_args, step):
    expected = run.text(raw_args[0])
    actual = _observe(run, _MODAL_TITLES, read_text=True)
    if actual is None:
        raise Failure('target_not_found', 'The warning window was not found.')
    return expected.lower() not in actual.lower()


def system_warning(run, entry, raw_args, step):
    expected = entry.identifier == 'появилосьокнопредупреждениясистемы'
    found = _observe(run, _SYSTEM_TITLES, read_text=False)
    message = 'The system warning did not appear.' if expected else 'An unexpected system warning appeared.'
    return run.check(found is expected, message)


def warning_contains(run, entry, raw_args, step):
    expected = run.text(raw_args[0]).lower()

    def observe():
        actual = _observe(run, _SYSTEM_TITLES, read_text=True, by_form=True)
        return actual is not None and expected in actual.lower()

    if step.kind in ('if', 'elseif'):
        return observe()
    attempts = setting(running_settings(run), 'КоличествоСекундПоискаОкна', 'timetofindwindow', default=5)
    for _ in observation_attempts(run, attempts):
        if observe():
            return True
    return run.check(False, 'The expected warning text was not observed.')
