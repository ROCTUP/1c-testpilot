"""Additional steps that address managed forms and the active test client."""
from datetime import datetime, timedelta
import sys

import _html_documents

from ..errors import Failure
from ..shared.bsl.language import Map
from ..tester.context import TEXT as _FORM_ITEM_TEXT
from . import syntax, ui_steps as ui, values
from .language_steps import async_timeout, save_to_variable, seconds
from .manager_steps import _type


_FIX = {
    'яфиксируюгруппу': ('Group', False),
    'яфиксируюгруппусименем': ('Group', True),
    'яфиксируюформу': ('ManagedForm', False),
    'яфиксируюформусименем': ('ManagedForm', True),
}
_FIELD = {
    'язапоминаюимятекущегополякак': 'name',
    'язапоминаюзаголовоктекущегополякак': 'title',
    'язапоминаюимятекущейтаблицыкак': 'table',
    'язапоминаютиптекущегополявпеременную': 'class',
    'язапоминаювидтекущегополявпеременную': 'type',
    'язапоминаюзначениетекущегополякак': 'value',
    'язапоминаюпредставлениетекущегополякак': 'visible',
}
_MANAGED_CLASSES = {
    'ManagedForm': 'Тестируемая форма', 'EditField': 'Тестируемое поле формы',
    'Table': 'Тестируемая таблица формы', 'Decoration': 'Тестируемая декорация формы',
    'Button': 'Тестируемая кнопка формы', 'Group': 'Тестируемая группа формы',
    'Additional': 'Тестируемое дополнение элемента формы',
    'MainFrame': 'Тестируемое окно клиентского приложения', 'SecondaryFrame': 'Тестируемое окно клиентского приложения',
}
_FIELD_KINDS = {name: labels[0] for name, labels in _FORM_ITEM_TEXT.items()}


def _session_key(run):
    target = run.sessions.target()
    return target.entry.id, target.stamp


def fix_context(run, entry, args, step):
    session = _session_key(run)
    if entry.identifier not in _FIX and entry.identifier != 'яфиксируютекущуюформу':
        run.fixed_forms.pop(session, None)
        return True
    active = ui._window(run)
    if entry.identifier == 'яфиксируютекущуюформу':
        candidate = ui.find(run, None, cls='ManagedForm', root=active['key'], descriptor=True, use_fixed=False)
    else:
        cls, named = _FIX[entry.identifier]
        selector = run.text(args[0])
        if cls == 'ManagedForm':
            matches = _matching_forms(run, selector, named, root=active['key'])
        else:
            matches = ui.candidates(run, selector, cls=cls, named=named, root=active['key'], use_fixed=False)
        if not matches:
            matches = (_matching_forms(run, selector, named) if cls == 'ManagedForm' else
                       ui.candidates(run, selector, cls=cls, named=named, application=True, use_fixed=False))
        candidate = ui._one(matches, 'Cannot identify the form or group to fix.')
    target = ui.address(candidate)
    if not target.get('handle'):
        raise Failure('target_unavailable', 'The form or group has no stable handle.')
    run.fixed_forms[session] = target
    return True


def fix_table(run, entry, args, step):
    session = _session_key(run)
    run.fixed_tables.pop(session, None)
    name = run.text(args[0])
    target = ui.find(run, name, named=True, cls='Table')
    if not target.get('handle'):
        raise Failure('target_unavailable', 'The table has no stable handle.')
    run.fixed_tables[session] = (name, target)
    return True


def current(run, *, column=False):
    form = ui._form(run)
    item = ui._one(run.call('get_current_element', **form).get('item', ()), 'There is no current form element.')
    if column and item.get('class') == 'Table':
        table = item
        item = ui._one(run.call('get_current_item', **ui.address(table)).get('item', ()),
                       'There is no current table column.')
        return item, table
    return item, None


def _observed_text(run, target, action, field):
    data = run.call(action, **target)
    if not isinstance(data.get(field), str) or data.get('value_status') == 'unavailable':
        raise Failure('observation_incomplete', 'The element text is unavailable.')
    return data[field]


def _presentation(run, item):
    target = ui.address(item)
    kind = item.get('type')
    if kind == 'FormattedDocumentField':
        return _observed_text(run, target, 'get_data_presentation', 'presentation')
    if kind == 'HTMLDocumentField':
        return _observed_text(run, {**target, 'presentation': 'text'}, 'get_html', 'text')
    return _observed_text(run, target, 'get_text', 'text')


def remember_current_field(run, entry, args, step):
    prop = _FIELD[entry.identifier]
    item, table = current(run, column=prop not in ('table', 'value'))
    if prop == 'table':
        if item.get('class') != 'Table':
            raise Failure('unsupported_element_type', 'The current form element is not a table.')
        result = item.get('name')
    elif prop in ('name', 'title'):
        result = item.get(prop, '')
    elif prop == 'class':
        result = _MANAGED_CLASSES.get(item.get('class'))
    elif prop == 'type':
        result = _FIELD_KINDS.get(item.get('type'))
    elif prop == 'visible':
        if table:
            column = item.get('name') or item.get('title')
            shown = run.call('get_text', **ui.address(item), allow_failure=True)
            result = shown.get('text') if shown.get('ok') else None
            if not isinstance(result, str):
                result = _observed_text(run, dict(ui.address(table), column=column), 'get_cell_text', 'text')
        else:
            result = _presentation(run, item)
    elif item.get('class') == 'Table':
        table = ui.address(item)
        column = ui._current_column(run, table)
        if not column:
            raise Failure('target_not_found', 'The current table column is unavailable.')
        result = _observed_text(run, dict(table, column=column), 'get_cell_text', 'text')
    else:
        result = _observed_text(run, ui.address(item), 'get_data_presentation', 'presentation')
    if result is None:
        raise Failure('observation_incomplete', 'The current element property is unavailable.')
    save_to_variable(run, args[0], result)
    return True


def remember_form(run, entry, args, step, *, prop):
    form = ui.find(run, None, cls='ManagedForm', root=ui._window(run)['key'], descriptor=True)
    if form.get(prop) is None:
        raise Failure('observation_incomplete', 'The active form property is unavailable.')
    save_to_variable(run, args[0], form[prop])
    return True


def remember_named_field(run, entry, args, step):
    title, name = (run.text(argument) for argument in args[:2])

    def lookup():
        result = run.call('find_objects', cls='EditField', name=name, title=title, root_key=ui._window(run)['key'])
        if result.get('complete') is False:
            raise Failure('observation_incomplete', 'The field search did not complete.')
        return ui._one(result['objects'], 'The field with the supplied name and title was not found.')

    match = ui._find_after_form_opens(run, lookup)
    save_to_variable(run, args[2], match['name'])
    return True


def field_presentation(run, entry, args, step, *, named=False, compare=False):
    label = run.text(args[0])
    item = ui._find_after_form_opens(run, lambda: ui.find(run, label, named=named, descriptor=True))
    actual = _presentation(run, item)
    if compare:
        expected = run.text(args[1]).replace('\\n', '\n')
        normalize = ui._same_spaces(run)
        return run.check(ui._normalize_spaces(actual, normalize) == ui._normalize_spaces(expected, normalize),
                         'The element presentation differs.')
    save_to_variable(run, args[1], actual)
    return True


def fields_equal(run, entry, args, step, *, mask=False):
    rows = run.table(step)[1:]
    if not rows or any(len(row) not in (2, 3) for row in rows):
        raise Failure('invalid_step_arguments', 'Provide field selectors and expected values below the header.')
    comparisons = []
    for selector, expected, *mode in rows:
        choice = values.text(mode[0]).casefold() if mode else ''
        if choice not in ('', 'поимени', 'позаголовку', 'byname', 'bytitle'):
            raise Failure('invalid_step_arguments', 'The third column must be ByName or ByTitle.')
        comparisons.append((values.text(selector), values.text(expected), choice not in ('позаголовку', 'bytitle')))
    normalize = ui._same_spaces(run)
    for last in ui._action_attempts(run):
        try:
            for label, expected, named in comparisons:
                obj = ui.find(run, label, named=named, descriptor=True)
                actual = ui._normalize_spaces(_presentation(run, obj), normalize)
                expected = ui._normalize_spaces(expected, normalize)
                run.check(syntax.matches_mask(actual, expected) if mask else actual == expected,
                          'The field presentation differs.', field=label)
        except Failure as exc:
            if last or exc.result['code'] not in ('target_not_found', 'assertion_failed', 'observation_incomplete'):
                raise
        else:
            return True


def html_text(run, entry, args, step, *, named=False, mask=False):
    label = run.text(args[0])
    expected = run.text(step.doc if step.doc is not None else args[1])
    same_spaces = ui._same_spaces(run)
    expected = ui._normalize_spaces(expected.replace('\\n', '\n'), same_spaces)
    for last in ui._action_attempts(run):
        try:
            obj = ui.find(run, label, named=named, element_type='HTMLDocumentField')
            document = run.call('get_html', **obj)
            markup = document.get('html')
            if not isinstance(markup, str) or document.get('value_status') == 'unavailable':
                raise Failure('observation_incomplete', 'The HTML document markup is unavailable.')
            actual = ui._normalize_spaces(markup, same_spaces)
            matches = syntax.matches_mask(actual, expected) if mask else actual == expected
            if matches:
                return True
            plain = _html_documents.static_text(document, paged=True)
            if not plain.get('ok'):
                from .data_steps import _bsl
                result = _bsl(run, '''
                    ТекстДокумента = Новый ФорматированныйДокумент;
                    ТекстДокумента.УстановитьHTML(Параметры["html"], Новый Структура);
                    Результат = ТекстДокумента.ПолучитьТекст();
                ''', source=False, html=markup)
            else:
                result = plain.get('text')
            if not isinstance(result, str):
                raise Failure('observation_incomplete', 'The HTML document text is unavailable.')
            strip_chars = ' \t\r'
            actual_lines = [part.strip(strip_chars) for part in ui._normalize_spaces(result, same_spaces).split('\n')]
            expected_lines = [part.strip(strip_chars) for part in expected.split('\n')]
            return run.check(actual_lines == expected_lines, 'The HTML document text differs.')
        except Failure as exc:
            if last or exc.result['code'] not in ('target_not_found', 'assertion_failed', 'observation_incomplete'):
                raise


def _matching_forms(run, label, named, *, root=None):
    models = ui.candidates(run, label if not named else None, cls='ManagedForm',
                           root=root, application=root is None, use_fixed=False)
    if not named:
        return models
    expected = label.casefold()
    return [model for model in models if syntax.matches_mask((model.get('form_name') or '').casefold(), expected)]


def form_lifecycle(run, entry, args, step, *, operation, named=False):
    label = run.text(args[0])
    if operation != 'close':
        delay = async_timeout(run, step, run.value(args[1]))

        def reached():
            if operation == 'open':
                active = ui._window(run, optional=True)
                return active is not None and bool(_matching_forms(run, label, named, root=active['key']))
            return not _matching_forms(run, label, named)

        return run.check(run.poll(delay, reached, interval=1), 'The specified form did not reach the requested state.')
    obj = ui._find_after_form_opens(run, lambda: ui._one(_matching_forms(run, label, named),
                                                       'Cannot identify the form to close.'))
    windows = run.call('get_child_objects', scope='application')['children']
    window = ui._one([o for o in windows if obj['key'].startswith(o['key'] + '.')
                      and o.get('class') in ('MainFrame', 'HomePage', 'SecondaryFrame', 'Dialog')],
                     'The form is not associated with an addressable window.')
    return run.call('close_window', key=window['key'])


def formatted_link(run, entry, args, step, *, named=False, mask=False):
    label, caption = (run.text(value) for value in args)
    target = ui._find_after_form_opens(run, lambda: ui.find(run, label, named=named))
    links = run.call('get_formatted_string_hyperlinks', **target).get('hyperlinks')
    if not isinstance(links, list):
        raise Failure('observation_incomplete', 'The field hyperlinks are unavailable.')
    index = next((i for i, text in enumerate(links) if isinstance(text, str)
                  and (syntax.matches_mask(text, caption) if mask else text == caption)), None)
    if index is None:
        raise Failure('target_not_found', 'The formatted string does not have the requested hyperlink.')
    return run.call('click_formatted_string_hyperlink', **target, index=index)


def calendar(run, entry, args, step):
    target = ui.find(run, run.text(args[0]), named=True, element_type='CalendarField')
    return run.call('start_choosing', **target)


def write_content(run, entry, args, step, *, named=False, save_as=False):
    if args:
        target = ui._find_after_form_opens(run, lambda: ui.find(run, run.text(args[0]), named=named))
    else:
        target = ui.address(current(run)[0])
    return run.call('write_content_to_file', **target, save_as=save_as)


def group_contains(run, entry, args, step, *, named=False, negative=False):
    label = run.text(args[0])
    group = ui.find(run, label, named=named, cls='Group')
    children = ui.candidates(run, None, root=group['key'])
    for row in run.table(step):
        selector = values.text(row[0])
        by_name = selector.startswith('!')
        if by_name or selector.startswith('\\!'):
            selector = selector[1:]
        field = 'name' if by_name else 'title'
        present = any(o.get(field) == selector for o in children)
        run.check(present != negative, 'The group element check failed.', selector=selector)
    return True


def group_rule(run, entry, args, step, *, prop, enabled):
    run.group_rules[prop] = enabled
    return True


def platform_linux(run, entry, args, step):
    return run.check(sys.platform.startswith('linux'), 'The test runner must be running on Linux.')


def client_kind(run, entry, args, step, *, web):
    target = run.sessions.target()
    launch = target.entry.state.get('_launch')
    if isinstance(launch, dict) and 'web' in launch:
        return bool(launch['web']) is web
    return not web


def dump_variable(run, entry, args, step, *, type_only=False):
    name = run.text(args[0])
    present, value = run.scope.lookup(name)
    value = value if present else name
    run._message(_type(value) if type_only else values.text(value))
    return True


def mask_variable(run, entry, args, step):
    value = values.text(run.scope.required(run.text(args[0])))
    mask = run.text(args[1])
    return run.check(syntax.matches_mask(value, mask), 'The scenario variable does not match the mask.')


def _time(value):
    try:
        return datetime.strptime(value, '%H:%M:%S').time()
    except ValueError as exc:
        raise Failure('invalid_step_arguments', 'Use HH:MM:SS for a time of day.') from exc


def clock(run, entry, args, step):
    now = datetime.now().replace(microsecond=0)
    start = datetime.combine(now.date(), _time(run.text(args[0])))
    if len(args) == 2:
        end = datetime.combine(now.date(), _time(run.text(args[1])))
        if end < start:
            end += timedelta(days=1)
        return run.check(start <= now <= end, 'The current time is outside the expected range.')
    if start < now:
        start += timedelta(days=1)
    delay = (start - now).total_seconds()
    if delay <= 12 * 60 * 60:
        run.check(run.poll(delay + 1, lambda: datetime.now() >= start, interval=1),
                  'The requested time was not reached.')
    return True


def asynchronous(run, entry, args, step):
    run.step_interval = seconds(run.value(args[0])) if args else 0
    return True


def action_timeout(run, entry, args, step):
    return run.call('set_max_action_time', seconds=seconds(run.value(args[0])))


def remember_cell(run, entry, args, step, *, selected=False, compare=False):
    name, column, variable = (run.text(argument) for argument in args)
    table = ui.find(run, name, cls='Table', named=True)
    value = None
    if selected:
        rows = ui.rows(run, table, scope='selected')
        if not rows:
            raise Failure('target_not_found', 'The table has no selected row.')
        value = rows[0].get(column)
    if value is None:
        value = _observed_text(run, dict(table, column=column), 'get_cell_text', 'text')
    if compare:
        normalize = ui._same_spaces(run)
        expected = values.text(run.scope.required(variable))
        return run.check(ui._normalize_spaces(value, normalize) == ui._normalize_spaces(expected, normalize),
                         'The cell differs from the scenario variable.')
    save_to_variable(run, args[2], value)
    return True


def remember_table(run, entry, args, step, *, selected=False):
    table = ui.find(run, run.text(args[0]), cls='Table', named=True)
    result = run.call('get_selected_rows' if selected else 'read_rows', **table,
                      **({} if selected else {'max_rows': 10000}))
    if result.get('complete') is False or result.get('truncated'):
        raise Failure('observation_incomplete', 'The scenario requires complete table rows.')
    rows = result['rows']
    headers = [values.text(row[0]) for row in run.table(step)] if step.table else next(iter(rows), {})
    headers = tuple(dict.fromkeys(header for header in headers if header.strip()))
    header_row = Map()
    for header in headers:
        header_row[header] = header
    stored = [header_row]
    for row in rows:
        record = Map()
        for header in headers:
            record[header] = row.get(header)
        stored.append(record)
    save_to_variable(run, args[1], stored)
    return True


def table_subset(run, entry, args, step):
    expected, actual = (run.scope.required(run.text(argument)) for argument in args)
    if any(not isinstance(table, list) or not table for table in (expected, actual)):
        raise Failure('invalid_step_arguments', 'Both scenario variables must contain a header and table rows.')

    def row_values(row):
        fields = row.items() if isinstance(row, (Map, dict)) else None
        if fields is None:
            raise Failure('invalid_step_arguments', 'The stored table rows must be column maps.')
        return {key: ui._normalize_spaces(values.text(value), ui._same_spaces(run)) for key, value in fields}

    run.check(row_values(actual[0]).keys() == row_values(expected[0]).keys(), 'The table columns differ.')
    rows = [row_values(row) for row in actual[1:]]
    for row in expected[1:]:
        run.left()
        run.check(row_values(row) in rows, 'The second table does not contain an expected row.')
    return True


def fill_table(run, entry, args, step):
    data = [[values.text(cell) for cell in row] for row in run.table(step)]
    if len(data) < 2 or not data[0] or any(len(row) != len(data[0]) for row in data):
        raise Failure('invalid_step_arguments', 'Provide a header and rectangular rows of table values.')
    table = ui.find(run, run.text(args[0]), cls='Table', named=True)
    fields = ui.candidates(run, None, cls='EditField', root=table['key'])
    columns = []
    for label in data[0]:
        candidates = [field for field in fields if (field.get('title') or '').replace('\n', '\\n') == label]
        if not candidates:
            candidates = [field for field in fields if field.get('name') == label]
        field = ui._one(candidates, 'A table column heading is absent or ambiguous.')
        columns.append(field)
    entries = []
    for row in data[1:]:
        cells = []
        for field, cell in zip(columns, row, strict=True):
            if cell == '*':
                continue
            value = dict(checked=ui._checked(cell)) if field.get('type') == 'CheckBoxField' else dict(text=cell)
            cells.append(dict(column=field['name'], **value))
        entries.append(cells)
    for cells in entries:
        if cells:
            run.call('add_rows', **table, rows=[dict(cells=cells)])
        else:
            run.call('table_add_row', **table)
            run.call('end_edit_row', **table)
    return True


_PANEL_ALIASES = {
    'панельразделов': ('SubSystems',), 'разделов': ('SubSystems',), 'sectionpanel': ('SubSystems',),
    'панельфункций': ('SWINFP', 'SWINCSC'), 'функций': ('SWINFP', 'SWINCSC'),
    'functionpanel': ('SWINFP', 'SWINCSC'), 'панельфункцийтекущегораздела': ('SWINFP', 'SWINCSC'),
    'панельоткрытых': ('SWINOpened',), 'панельизбранного': ('SWINFavorites',), 'панельистории': ('SWINHistory',),
}


def panel(run, entry, args, step, *, role=None, operation):
    label = run.text(args[0]) if role is None else role
    classes = _PANEL_ALIASES.get(ui.key(label), ())

    def read(window=None):
        response = run.call('get_command_interface', **({'key': window} if window else {}))
        if response.get('complete') is False or response.get('has_more'):
            raise Failure('observation_incomplete', 'The command interface is incomplete.')
        commands = response['commands']
        groups = [item for item in commands if item.get('class') != 'CIButton'
                  and (item.get('class') in classes or any(
                      ui.key(item.get(prop) or '') == ui.key(label) for prop in ('name', 'title', 'class')))]
        return commands, groups

    commands, groups = read()
    if not groups and role is None:
        active = ui._window(run, optional=True)
        if active:
            commands, groups = read(active['key'])
    target = ui._one(groups, f'Cannot identify the named command panel {label!r}.')
    if operation == 'exists':
        return True
    prefix = target['key'] + '.'
    children = [obj for obj in commands if obj['key'].startswith(prefix)
                and '.' not in obj['key'][len(prefix):]]
    actual = [str(item.get('title') or '') for item in children]
    normalized = [value.casefold() for value in actual]
    wanted = [values.text(row[0]).casefold() for row in run.table(step)]
    if operation == 'equal':
        matched = normalized == wanted
    elif operation == 'contains':
        matched = all(item in normalized for item in wanted)
    else:
        matched = all(item not in normalized for item in wanted)
    return run.check(matched, 'The panel does not match the requested menu items.', actual=actual)
