"""Bindings from known Vanessa UI steps to the regular Testpilot actions."""
from calendar import monthrange
from datetime import datetime
from decimal import Decimal
from fnmatch import fnmatchcase
import re
import time

from ..errors import Failure
from ..shared.bsl.builtins import filled
from . import syntax, values
from .catalog import key
from .language_steps import action_attempt_count, async_timeout, observation_attempts, running_settings, seconds
from .language_steps import same_spaces as _same_spaces
from .project import setting
from .spreadsheet_steps import spreadsheet


_TABLE_CONTENT_WAITS = ('яждучтотаблицастанетравна', 'яждучтотаблицастанетсодержать',
                        'яждучтотаблицанестанетсодержать')
_TABLE_WAITS = ('яждучтовтаблицеколичествострок', 'яждучтовокневтаблицеколичествострок', *_TABLE_CONTENT_WAITS)
_TABLE_PROPERTIES = ('текстячейкитаблицы', 'тексттекущейячейкитаблицы', 'текущаястрокатаблицыразвернута',
                     'текущаястрокатаблицысвернута', 'таблицаформысименемсодержитизменения')
_CURRENT_CELL_FILL = ('втаблицетекущееполезаполнено', 'втаблицетекущееполенезаполнено',
                      'яждучтовтаблицетекущееполебудетзаполнено', 'яждучтовтаблицетекущееполебудетнезаполнено')
_COUNTS = {
    '=': lambda n: n, 'равно': lambda n: n, '': lambda n: n,
    '>': lambda n: {'min': n + 1}, 'больше': lambda n: {'min': n + 1},
    '<': lambda n: {'max': n - 1}, 'меньше': lambda n: {'max': n - 1},
    '>=': lambda n: {'min': n}, 'большеилиравно': lambda n: {'min': n},
    '<=': lambda n: {'max': n}, 'меньшеилиравно': lambda n: {'max': n},
    'небольше': lambda n: {'max': n}, 'неменьше': lambda n: {'min': n},
}
_COUNT_OPERATORS = {
    'more': '>', 'greater': '>', 'less': '<', 'moreorequal': '>=', 'lessorequal': '<=',
    'equal': '=', 'equalto': '=', 'неравно': '<>', 'unequally': '<>', 'notequal': '<>', 'notequalto': '<>',
}
_MONTHS_RU = ('январь', 'февраль', 'март', 'апрель', 'май', 'июнь', 'июль', 'август',
              'сентябрь', 'октябрь', 'ноябрь', 'декабрь')


def address(obj):
    if not obj.get('key'):
        raise Failure('target_unavailable', 'The object has no Testpilot address.')
    return {k: obj[k] for k in ('key', 'handle') if obj.get(k) is not None}


def _shortcut(chord, entry):
    import _keyboard

    keys = [x.strip().upper() for x in re.split(r'\+|\s+', chord) if x.strip()]
    try:
        return list(_keyboard.combination(keys))
    except _keyboard.KeyboardError as exc:
        raise Failure('unsupported_step', str(exc), reason=exc.code, **entry.reference()) from exc


def check_arguments(project, step, binding, entry, args):
    name = entry.identifier
    try:
        if binding is windows and 'клавиш' in name and args:
            chord = syntax.unquote(args[0])
            if '$' in chord or '{' in chord:
                raise Failure('unresolved_step_arguments', 'The key combination depends on a scenario value.', **entry.reference())
            _shortcut(chord, entry)
        if binding in (spreadsheet, tables) and 'макет' in name and args:
            filename = syntax.unquote(args[-1])
            if '$' in filename or '{' in filename:
                raise Failure('unresolved_step_arguments', 'The MXL layout depends on a scenario value.', **entry.reference())
            _layout_path(project, filename, step)
        if binding is tables and name.startswith((*_TABLE_CONTENT_WAITS, 'таблицаформысименемсодержитизменения')):
            wanted = syntax.table_dicts(step.table, step=step)
            if not wanted and name.startswith(_TABLE_CONTENT_WAITS[1:]):
                raise Failure('invalid_step_arguments', 'The step needs a header and at least one expected row.',
                              **entry.reference())
    except Failure as exc:
        details = {k: v for k, v in exc.result.items() if k not in ('ok', 'code', 'error', 'path', 'line')}
        raise Failure(exc.result['code'], exc.result['error'], **step.at(), **details) from exc


def candidates(run, value, *, named=False, cls=None, root=None, visible=False,
               application=False, use_fixed=True):
    criteria = {'name' if named else 'title': value} if value is not None else {}
    if cls:
        criteria['cls'] = {'FormTable': 'Table', 'FormButton': 'Button', 'FormField': 'EditField'}.get(cls, cls)
    if application:
        criteria['scope'] = 'application'
    if not root and not application and use_fixed and getattr(run, 'fixed_forms', None):
        from .managed_steps import _session_key
        fixed = run.fixed_forms.get(_session_key(run))
        if fixed is not None:
            root = fixed['key']
            resolved = run.call('get_parent', **fixed)
            if not resolved.get('parent'):
                raise Failure('target_unavailable', 'The fixed form or group is no longer available.')
    if root:
        criteria['root_key'] = root
    if visible:
        criteria['visible_only'] = True
    out = run.call('find_objects', **criteria)
    if out.get('complete') is False:
        raise Failure('observation_incomplete', 'The search did not confirm the requested scope.')
    return out['objects']


def _one(objects, message, *, optional=False, first=False):
    if not objects:
        if optional:
            return None
        raise Failure('target_not_found', message)
    if not first and len(objects) > 1:
        raise Failure('ambiguous_target', message, matches=len(objects))
    return objects[0]


def find(run, value, *, named=False, cls=None, root=None, optional=False, first=False, descriptor=False,
         element_type=None, interactive=True, use_fixed=True):
    if cls in ('FormTable', 'Table') and not root and use_fixed and getattr(run, 'fixed_tables', None):
        from .managed_steps import _session_key
        fixed = run.fixed_tables.get(_session_key(run))
        if fixed and value == fixed[0]:
            objects = candidates(run, value, named=True, cls=cls, application=True, use_fixed=False)
            obj = _one([item for item in objects if address(item) == fixed[1]], 'The fixed table is unavailable.')
            return obj if descriptor else address(obj)
    objects = candidates(run, value, named=named, cls=cls, root=root, use_fixed=use_fixed)
    if not named and cls in ('FormTable', 'Table') and not objects:
        objects = candidates(run, value, named=True, cls=cls, root=root)
    if element_type is not None:
        objects = [obj for obj in objects if obj.get('type') == element_type]
    if not named and len(objects) > 1:
        if cls in ('FormButton', 'Button'):
            toolbar = [o for o in objects if not re.search(
                r'\.Group\[[^]]*(?:КонтекстноеМеню|ContextMenu)\]\.', o['key'], re.I)]
            objects = toolbar or objects
        if len(objects) > 1:
            objects = [obj for obj in objects if _observed_value(run, 'is_visible', 'visible', **address(obj)) is True]
        if interactive and len(objects) > 1:
            objects = [obj for obj in objects if _observed_value(run, 'is_enabled', 'enabled', **address(obj)) is True]
        if not root and len(objects) > 1:
            objects = [obj for obj in objects if '.Table[' not in obj['key'].rsplit('.', 1)[0]]
    obj = _one(objects, f'Cannot resolve the form element {value!r} uniquely.', optional=optional, first=first)
    return obj if descriptor or obj is None else address(obj)


def _window(run, title=None, *, optional=False):
    if title is None:
        current = run.call('get_active_window', allow_failure=optional)
        if optional and not current.get('key'):
            return None
        return address(current) if current.get('ok') else None
    current = run.call('get_active_window', allow_failure=True)
    if current.get('ok') and current.get('key') and _window_title_matches(current.get('title'), title):
        return address(current)
    matches = [o for o in run.call('get_child_objects', scope='application')['children']
               if o.get('class') in ('MainFrame', 'HomePage', 'SecondaryFrame', 'Dialog')
               and _window_title_matches(o.get('title'), title)]
    obj = _one(matches, f'Cannot resolve window {title!r} uniquely.', optional=optional)
    return address(obj) if obj else None


def _window_title_matches(actual, pattern):
    if actual is None:
        return False
    if syntax.matches_mask(actual, pattern):
        return True
    if actual.endswith('*'):
        caption = actual[:-1].rstrip()
        return caption == pattern or syntax.matches_mask(caption + ' *', pattern)
    return False


def _form(run):
    active = _window(run)
    return find(run, None, cls='ManagedForm', root=active['key'])


def _match(actual, expected, *, wildcard=False, contains=False, case_sensitive=True):
    actual, expected = str(actual or ''), str(expected or '')
    if not case_sensitive:
        actual, expected = actual.casefold(), expected.casefold()
    if wildcard:
        return fnmatchcase(actual, expected)
    return expected in actual if contains else actual == expected


def _checked(text):
    text = key(text)
    if text in ('истина', 'да', 'true', 'yes', '1'):
        return True
    if text in ('ложь', 'нет', 'false', 'no', '0'):
        return False
    raise Failure('invalid_step_arguments', 'The flag value must be True, False, Yes or No.')


def _column(run, table, selector, named, *, descriptor=False):
    field = _one(candidates(run, selector, named=named, cls='EditField', root=table['key']),
                 f'Cannot resolve column {selector!r} uniquely.')
    return field.get('name') or field.get('title'), field if descriptor else address(field)


def _addition_address(run, entry, raw_args):
    selectors = [run.text(arg) for arg in raw_args]
    root = find(run, selectors[0], named=True, cls='Table')['key'] if len(selectors) == 2 else None
    return find(run, selectors[-1], named=entry.identifier.endswith('сименем'), cls='Additional', root=root)


def _action_attempts(run):
    return observation_attempts(run, action_attempt_count(run))


def _find_after_form_opens(run, lookup):
    for last in _action_attempts(run):
        try:
            return lookup()
        except Failure as exc:
            if exc.result['code'] != 'target_not_found' or last:
                raise


def activate_addition(run, entry, raw_args, step):
    target = _find_after_form_opens(run, lambda: _addition_address(run, entry, raw_args))
    return run.call('activate', **target)


def cancel_addition_edit(run, entry, raw_args, step):
    target = _find_after_form_opens(run, lambda: _addition_address(run, entry, raw_args))
    return run.call('cancel_edit', **target)


def click_html_link(run, entry, raw_args, step):
    index = run.scope.typed_argument(raw_args[1])
    if isinstance(index, Decimal) and index == index.to_integral_value():
        index = int(index)
    if type(index) not in (int, str):
        raise Failure('invalid_step_arguments', 'The HTML hyperlink needs a name or an integer index.')
    selector = run.text(raw_args[0])
    target = _find_after_form_opens(run, lambda: find(run, selector, named='сименем' in entry.identifier,
                                                      cls='EditField', element_type='HTMLDocumentField'))
    return run.call('click_html_hyperlink', **target, index=index)


def button_mark(run, entry, raw_args, step):
    named = entry.identifier.startswith('уэлементаформысименем')
    expected = not entry.identifier.endswith('неустановленапометка')
    selector = run.text(raw_args[0])

    def button():
        return find(run, selector, named=named, cls='Button', interactive=False)

    def read(target):
        checked = run.call('current_check', **target).get('checked')
        if type(checked) is not bool:
            raise Failure('observation_incomplete', 'The button mark could not be read.')
        return checked

    if not expected:
        return run.check(not read(_find_after_form_opens(run, button)), 'The button is marked.')
    for last in _action_attempts(run):
        try:
            target = button()
        except Failure as exc:
            if exc.result['code'] != 'target_not_found' or last:
                raise
            continue
        if read(target):
            return True
    return run.check(False, 'The button is not marked.')


def _field_target(run, name, args):
    named = 'сименем' in name
    table_mode = name.startswith(('втаблице', 'втч', 'воткрытойформевтч', 'вформевт'))
    table = None
    column = None
    offset = 0
    if table_mode:
        table = find(run, args[0], cls='FormTable', named=True)
        offset = 1
    if 'текущееполе' in name:
        current = run.call('get_current_item', **table) if table else run.call('get_current_element', **_form(run))
        target = _one(current.get('item', []), 'There is no current field.')
        if not table and target.get('class') != 'EditField':
            raise Failure('unsupported_element_type', 'Use the table-specific step for a current table field.')
        return target, table, target.get('name') if table else None, offset
    addition = 'вдополнениеформы' in name
    if table is not None and not addition:
        column, field = _column(run, table, args[offset], named, descriptor=True)
    else:
        if not named and 'флаг' in name:
            choices = candidates(run, args[offset], cls='EditField')
            standalone = [obj for obj in choices if '.Table[' not in obj['key']]
            if len(standalone) == 1:
                field = standalone[0]
            else:
                field = find(run, args[offset], cls='EditField', descriptor=True)
        else:
            field = find(run, args[offset], named=named, cls='Additional' if addition else None,
                         root=table['key'] if table else None, descriptor=True)
    return field, table, column, offset + 1


def _state_test(run, name, args):
    negative = any(p in name for p in ('неприсутств', 'недоступ', 'нетолько', 'отсутств', 'невижу',
                                        'невидим', 'неотображ', 'несуществует', 'исчезнет'))
    present = any(p in name for p in ('присутств', 'видим', 'вижу', 'отображ', 'существует', 'отсутств',
                                       'появления', 'исчезнет'))
    editing = 'дляредактирования' in name
    named = 'сименем' in name or editing or (
        name.endswith('тогда') and 'дляпросмотра' in name)
    table_mode = name.startswith(('втаблице', 'втч'))
    timeout = seconds(args[-1]) if 'втечени' in name else min(5, run.left()) if 'яжду' in name else 0
    model = 'is_readonly' if 'просмотра' in name else (
        'is_visible' if present and 'существует' not in name else 'is_enabled')
    values_by_action = {'is_visible': 'visible', 'is_enabled': 'enabled', 'is_readonly': 'readonly'}
    selector = args[1] if table_mode else args[0]
    root = find(run, args[0], cls='FormTable', named=True)['key'] if table_mode else None

    def observe():
        obj = find(run, selector, named=named, root=root, optional=present, descriptor=True,
                   cls='Button' if name.startswith('кнопка') else None, interactive=False)
        if present and model == 'is_enabled':
            return (obj is not None) != negative
        if obj is None:
            return negative and present
        if editing and (obj.get('class') == 'Decoration' or obj.get('type') == 'LabelField'):
            return negative
        rules = getattr(run, 'group_rules', {})
        if model in rules:
            observed = _parent_state(run, model, values_by_action[model], obj, rules[model])
            return observed != negative
        state = run.call(model, **address(obj), effective=bool(run.scope.local.get('УчитыватьДоступностьГрупп')))
        value = state.get(values_by_action[model])
        if value is None:
            raise Failure('observation_incomplete', 'The element property could not be confirmed.')
        return bool(value) != negative

    return run.check(run.poll(timeout, observe), 'The element does not have the expected state.')


def _parent_state(run, action, field, obj, include_groups):
    true_blocks = action == 'is_readonly'
    while True:
        state = run.call(action, **address(obj))
        value = state.get(field)
        if type(value) is not bool:
            raise Failure('observation_incomplete', 'The element property could not be confirmed.')
        if not include_groups or value == true_blocks:
            return value
        parent = run.call('get_parent', **address(obj)).get('parent', ())
        if not parent or parent[0].get('class') not in ('Group', 'Table', 'ManagedForm'):
            return value
        if parent[0]['key'] == obj['key']:
            raise Failure('observation_incomplete', 'The element parent could not be confirmed.')
        obj = parent[0]


def _visible(run, item):
    state = run.call('is_visible', **address(item)).get('visible')
    if type(state) is not bool:
        raise Failure('observation_incomplete', 'The element visibility could not be confirmed.')
    return state


def _visible_group_ancestors(run, item):
    from _element_observation import version

    connected = version(run.sessions.target().client)
    if connected is None or connected < (8, 3, 25):
        return all(_visible(run, group) for group in candidates(run, None, cls='Group')
                   if item['key'].startswith(group['key'] + '.'))
    seen = {item['key']}
    while True:
        parents = run.call('get_parent', **address(item))['parent']
        if not parents or parents[0].get('class') in ('ManagedForm', 'MainFrame', 'HomePage', 'SecondaryFrame'):
            return True
        item = parents[0]
        if item['key'] in seen:
            raise Failure('observation_incomplete', 'The element parent could not be confirmed.')
        seen.add(item['key'])
        if not _visible(run, item):
            return False


def invisible_element(run, entry, args, step, *, named=False):
    selector = run.text(args[0])
    include_groups = run.group_rules.get('is_visible', setting(
        running_settings(run), 'ПроверятьВидимостьЭлементаСУчетомРодителя', default=False)) is True
    for last in _action_attempts(run):
        item = find(run, selector, named=named, descriptor=True, optional=True)
        if item is None:
            if last:
                raise Failure('target_not_found', 'The required form element does not exist.', selector=selector)
            continue
        visible = _visible(run, item) and (not include_groups or _visible_group_ancestors(run, item))
        if visible and item.get('class') in ('Group', 'CIGroup'):
            visible = bool(run.call('get_child_objects', key=item['key'])['children'])
        if not visible:
            return True
    return run.check(False, 'The required form element is still visible.', selector=selector)


def fields(run, entry, raw_args, step):
    args = [run.text(a) for a in raw_args]
    name = entry.identifier
    named = 'сименем' in name
    if 'учётомдоступностигрупп' in name or 'учетомдоступностигрупп' in name:
        run.set('УчитыватьДоступностьГрупп', 'выключаю' not in name)
        return True
    if 'элементыформыприсутствуют' in name:
        return all(_state_test(run, 'элементприсутствуетнаформе', [values.text(row[0])]) for row in run.table())
    if 'группыстраниц' in name:
        target = find(run, args[0], named=True, cls='Group')
        expected = args[1]
        timeout = seconds(args[-1]) if len(args) > 2 else 0
        return run.check(run.poll(timeout, lambda: any(expected in (p.get('name'), p.get('title')) for p in
                                                       run.call('get_current_page', **target)['page'])),
                         'The current page differs.')
    if 'имеетзаголовок' in name:
        target = candidates(run, args[0], named=True) if len(args) == 2 else candidates(
            run, args[1], named=True, root=find(run, args[0], named=True, cls='FormTable')['key'])
        return run.check(_one(target, 'Cannot resolve the named element.').get('title') == args[-1],
                         'The element title differs.')
    if 'отображаетсязаголовок' in name:
        target = find(run, args[0], named=named)
        actual = run.call('title_is_shown', **target).get('title_shown')
        if type(actual) is not bool:
            raise Failure('observation_incomplete', 'The visibility of the field title could not be confirmed.')
        return run.check(actual == ('неотображается' not in name), 'The field title has a different visibility.')
    if 'текстподсказкиравен' in name:
        if name.startswith('уполятаблицы'):
            table = find(run, args[0], named=True, cls='FormTable')
            _, target = _column(run, table, args[1], named)
        else:
            target = find(run, args[0], named=named)
        tooltip = run.call('get_tooltip', **target).get('tooltip') or ''
        return run.check(tooltip == args[-1], 'The field tooltip differs.', actual=tooltip)
    if name.startswith(_CURRENT_CELL_FILL):
        def display():
            item = _one(run.call('get_current_element', **_form(run))['item'],
                        'There is no current table.', optional=True)
            if item is None or item.get('class') != 'Table':
                return None
            table = address(item)
            column = _current_column(run, table)
            if column is not None:
                return _observed_value(run, 'get_cell_text', 'text', **table, column=column)

        timeout = async_timeout(run, step, args[0]) if args else 0
        return _check_filled(run, display, 'незаполнено' not in name, timeout, initial_delay=1 if args else 0)
    if 'перестанетбытьпустым' in name or (
            ('заполнено' in name or 'пустоеполе' in name) and not name.startswith(('втаблице', 'втч'))):
        def display():
            field = find(run, args[0], named=named, optional=True, descriptor=True)
            return _field_fill_text(run, field) if field is not None else None

        duration = async_timeout(run, step, args[-1]) if 'перестанетбытьпустым' in name else 0
        expected = 'незаполнено' not in name and 'пустоеполе' not in name
        return _check_filled(run, display, expected, duration)
    if any(p in name for p in ('присутствует', 'доступн', 'доступен', 'отображ', 'видим', 'вижу', 'существует',
                               'отсутств', 'появленияэлемента', 'исчезнетэлемент')):
        return _state_test(run, name, args)
    if 'сворачиваюгруппу' in name or 'разворачиваюгруппу' in name:
        return run.call('collapse' if 'сворачиваю' in name else 'expand',
                        **find(run, args[0], named=named, cls='Group'))
    if 'закладке' in name:
        return run.call('activate', **find(run, args[-1], named=named, cls='Group', element_type='Page',
                                           interactive=False))
    if 'следующемуреквизиту' in name or 'предыдущемуреквизиту' in name:
        action = 'goto_previous_element' if 'предыдущему' in name else 'goto_next_element'
        return run.call(action, **_form(run))
    if 'пунктконтекстногоменю' in name:
        if 'наэлементеформы' in name:
            menu_item, label = args[:2]
        else:
            label, menu_item = args[:2]
        target = find(run, label, named='формысименем' in name or 'полясименем' in name or named)
        run.call('get_context_menu', **target)
        return run.call('execute_choice_from_menu', **target, index=menu_item)
    if name.startswith('вполеhtmlдокумента') and 'гиперссылку' in name:
        target = find(run, args[0], named=named, cls='EditField')
        index = run.value(raw_args[1])
        return run.call('click_html_hyperlink', **target, index=index if isinstance(index, str) else int(index))
    if name.startswith('уполякалендаря') and name.endswith('явыбираюдату'):
        return run.call('start_choosing', **find(run, args[0], named=named, cls='EditField'))
    if name == 'янажимаюнакнопкутекущегомесяца':
        today = datetime.now()
        titles = {_MONTHS_RU[today.month - 1], today.strftime('%B').casefold()}
        matches = [button for button in candidates(run, None, cls='Button')
                   if str(button.get('title') or '').casefold() in titles]
        return run.call('click', **address(_one(matches, 'Cannot resolve the current month button.')))
    if 'явыбираюизсписка' in name:
        target = _form(run)
        choice = args[0]
        if 'пошаблону' in name:
            options = run.call('get_choice_list', **target)
            if options.get('status') == 'unknown':
                raise Failure('observation_incomplete', 'The form choice list is unavailable.')
            choice = next((value for value in options.get('presentations', ()) if syntax.matches_mask(value, choice)), None)
            if choice is None:
                raise Failure('target_not_found', 'No form choice matches the requested mask.')
        return run.call('execute_choice_from_list', **target, index=choice)
    if ('накнопку' in name and not any(t in name for t in ('выбора', 'открытияполя', 'создатьполя', 'очистить'))
            or 'нагиперссылку' in name or 'нагруппу' in name):
        target_type = 'Group' if 'нагруппу' in name else None if 'гиперссылку' in name else 'Button'
        if 'сзаголовкомиименем' in name:
            objects = [o for o in candidates(run, args[1], named=True, cls=target_type) if o.get('title') == args[0]]
            target = address(_one(objects, 'No button matches both name and title.'))
        else:
            target = find(run, args[0], named=named, cls=target_type)
        return run.call('click', **target)
    if 'выпадающийсписокформы' in name:
        return _drop_list(run, name, _window(run), args, step, window=True)
    if 'выпадающ' in name and 'втаблице' in name and step.table and 'сохраня' not in name:
        table = find(run, args[0], cls='FormTable')
        _, target = _column(run, table, args[1], named)
        return _drop_list(run, name, target, args[2:], step)
    field, table, column, pos = _field_target(run, name, args)
    target = address(field)
    extra = args[pos:]
    if 'ввожу' in name:
        if any(token in name for token in ('дату', 'месяца')):
            date = datetime.now()
            if 'следующего' in name:
                date = date.replace(year=date.year + (date.month == 12), month=date.month % 12 + 1, day=1)
            if 'начало' in name:
                date = date.replace(day=1)
            if 'конец' in name:
                date = date.replace(day=monthrange(date.year, date.month)[1])
            value = date.strftime('%d.%m.%Y %H:%M:%S' if 'время' in name else '%d.%m.%Y')
        elif 'ввожузначениепеременной' in name:
            raw_value = syntax.unquote(raw_args[pos])
            value = run.value(raw_args[pos]) if raw_value.startswith('$') and raw_value.endswith('$') else run.scope.required(extra[0])
            if value is None:
                raise Failure('scenario_variable_missing', 'The requested variable has no defined value.')
            value = values.text(value)
        elif 'ввожузначениевыражения' in name:
            try:
                value = values.text(run.scope.evaluate(extra[0]))
            except Failure as exc:
                if exc.result.get('code') not in ('scenario_failed', 'unsupported_expression'):
                    raise
                value = extra[0]
        else:
            value = extra[0]
        if 'изфайла' in name or 'измакета' in name:
            value = run.program.project.resource(value, step.path).read_text(encoding='utf-8-sig')
        if field.get('type') in ('HTMLDocumentField', 'FormattedDocumentField'):
            _activate_field(run, target)
            return run.call('input_html', **target, html=value)
        if table and column and 'втекущееполе' in name:
            editing = run.call('current_mode_is_edit', **table).get('edit_mode')
            if type(editing) is not bool:
                raise Failure('observation_incomplete', 'The current table row edit mode is unavailable.')
            if not editing:
                run.call('change_row', **table)
            return run.call('input_text', **target, text=value, finish=False)
        if table and column:
            return run.call('set_cell_text', **table, column=column, text=value)
        return run.call('input_text', **target, text=value)
    if 'флаг' in name:
        if 'равен' in name:
            state = run.call('get_text', **target)
            actual = state.get('text')
            if actual is None:
                raise Failure('observation_incomplete', 'The flag value could not be read.')
            return run.check(_checked(actual) == _checked(extra[0]), 'The flag differs.', actual=actual)
        checked = None if 'изменяю' in name else 'снимаю' not in name
        _activate_field(run, target)
        if table:
            target = table
        return run.call('set_check', **target, checked=checked)
    if 'переключателя' in name:
        value = values.text(run.scope.required(extra[0])) if 'значениепеременной' in name else extra[0]
        if 'шаблон' in name:
            items = run.call('get_choice_list', **target)['presentations']
            value = _one([item for item in items if _match(item, value, wildcard=True)], 'No unique option matches.')
        return run.call('select_option', **target, value=value)
    if 'дроп' in name or 'выпадающ' in name:
        return _drop_list(run, name, target, extra, step)
    if 'изформысписка' in name or 'кнопкувыбора' in name:
        return run.call('start_choosing', **target)
    for token, action in (
        ('очистить', 'clear'), ('открытияполя', 'open_field'), ('создатьполя', 'create'),
        ('активизирую', 'activate'), ('увеличиваю', 'increase_value'), ('уменьшаю', 'decrease_value'),
    ):
        if token in name:
            return run.call(action, **target)
    if 'перехожукдате' in name:
        date = _date(extra[0])
        return run.call('goto_date', **target, year=date.year, month=date.month, day=date.day)
    if 'полосерегулирования' in name:
        return run.call('goto_value', **target, percent=int(extra[0]))

    def read():
        if 'текстредактирования' in name:
            response = run.call('get_edit_text', **target)
        else:
            response = run.call('get_cell_text', **table, column=column) if table and column else run.call('get_text', **target)
        actual = response.get('text')
        if not isinstance(actual, str):
            raise Failure('observation_incomplete', 'The displayed field value is unavailable.')
        return actual

    if 'запоминаю' in name or 'сохраняю' in name:
        run.set(extra[0], read())
        return True
    if 'заполнено' in name or 'пустоеполе' in name:
        return run.check(bool(read().strip()) != ('незаполнено' in name or 'пусто' in name),
                         'The field has a different fill state.')
    if not extra:
        raise Failure('unsupported_step', 'This field assertion requires an expected value.')
    expected = values.text(run.scope.required(extra[0])) if 'переменной' in name else extra[0]
    negative = any(p in name for p in ('нерав', 'неимеет', 'отличногоот', 'несодержит'))
    waiting = 'яжду' in name
    pattern = 'шаблон' in name
    duration = async_timeout(run, step, extra[-1]) if waiting and 'втечени' in name else (
        seconds(extra[-1]) if 'втечени' in name else min(5, run.left()) if waiting else 0)
    normalize = waiting and not pattern and _same_spaces(run)
    expected = _normalize_spaces(expected, normalize)

    def observe():
        actual = _normalize_spaces(read(), normalize)
        if pattern:
            matched = syntax.matches_mask(actual, expected)
        else:
            matched = _match(actual, expected, contains='содержит' in name, case_sensitive=not waiting)
            if waiting and not matched and field.get('type') == 'CheckBoxField':
                try:
                    matched = _checked(actual) == _checked(expected)
                except Failure:
                    pass
        return matched != negative

    match = run.poll(duration, observe, interval=1 if waiting else .25)
    return run.check(match, 'The field does not match the expected displayed value.', expected=expected)


def _observed_value(run, action, field, **target):
    observed = run.call(action, **target, allow_failure=True)
    return observed.get(field) if observed.get('ok') else None


def _field_fill_text(run, field):
    target = address(field)
    kind = field.get('type')
    if kind == 'InputField':
        edit = _observed_value(run, 'get_edit_text', 'text', **target)
        if edit is None:
            return _observed_value(run, 'get_data_presentation', 'presentation', **target)
        if edit.strip():
            return edit
    if kind in ('CalendarField', 'TrackBarField', 'ProgressBarField', 'LabelField', 'CheckBoxField'):
        return _observed_value(run, 'get_data_presentation', 'presentation', **target)
    displayed = _observed_value(run, 'get_text', 'text', **target)
    if (displayed is None and kind == 'InputField') or (not displayed and kind == 'RadioButtonField'):
        return _observed_value(run, 'get_data_presentation', 'presentation', **target)
    return displayed


def _check_filled(run, read, expected, timeout, *, initial_delay=0):
    def observe():
        actual = read()
        return bool(actual.strip()) == expected if isinstance(actual, str) else None

    matched = run.poll(timeout, observe, interval=1, initial_delay=initial_delay)
    if matched is None:
        raise Failure('observation_incomplete', 'The filled state could not be read.')
    return run.check(matched, 'The field has a different fill state.')


def _current_column(run, table):
    item = _one(run.call('get_current_item', **table)['item'], 'There is no current column.', optional=True)
    return item.get('name') if item else None


def _date(value):
    for style in ('%d.%m.%Y', '%Y-%m-%d', '%d.%m.%Y %H:%M:%S', '%Y%m%d'):
        try:
            return datetime.strptime(value, style)
        except ValueError:
            continue
    raise Failure('invalid_step_arguments', 'Expected a calendar date.')


def _activate_field(run, target):
    result = run.call('activate', **target, allow_failure=True)
    if not result.get('ok') and result.get('code') in ('target_hidden', 'inactive_page'):
        state = run.call('is_visible', **target, effective=True)
        blocker = state.get('blocker') or {}
        if state.get('reason') == 'inactive_page' and blocker.get('key') and blocker.get('handle'):
            run.call('activate', **address(blocker))
            return run.call('activate', **target)
    if not result.get('ok'):
        raise Failure(result.get('code', 'activation_failed'), result.get('error', 'The field did not activate.'))
    return result


def _drop_list(run, name, target, args, step, *, window=False):
    if 'язакрываю' in name:
        return run.call('close_drop_list', **target)
    if not window and 'явыбираю' in name:
        if 'свыбором' in name:
            return run.call('select_value', **target, value=args[0])
        run.call('open_drop_list', **target)
        response = run.call('get_choice_list', **target)
        if response.get('status') == 'unknown':
            raise Failure('observation_incomplete', 'The drop-down options are unavailable.')
        matches = [item for item in response['presentations']
                   if _match(item, args[0], contains='точное' not in name)]
        choice = _one(matches, 'Cannot resolve the drop-down value uniquely.')
        return run.call('choose_from_drop_list', **target, value=choice)
    if not window:
        run.call('open_drop_list', **target)
    if 'яоткрываю' in name:
        return True
    response = run.call('get_choice_list', **target)
    if response.get('status') == 'unknown':
        raise Failure('observation_incomplete', 'The drop-down options are unavailable.')
    actual = response['presentations']
    if 'сохраняю' in name:
        run.set(args[0], list(actual))
        return True
    if 'дублирующихся' in name:
        return run.check(len(set(actual)) == len(actual), 'The list has duplicate values.')
    expected = [values.text(row[0]) for row in run.table(step)]
    match = lambda a, b: _match(a, b, wildcard='шаблону' in name)
    if 'равен' in name:
        matched = len(actual) == len(expected) and all(match(a, b) for a, b in zip(actual, expected))
    elif 'несодержит' in name:
        matched = not any(match(a, b) for a in actual for b in expected)
    else:
        matched = all(any(match(a, b) for a in actual) for b in expected)
    return run.check(matched, 'The choice list differs.')


def rows(run, table, *, scope='all'):
    target = find(run, table, cls='FormTable') if isinstance(table, str) else table
    action = {'all': 'read_rows', 'current': 'get_current_row', 'selected': 'get_selected_rows'}[scope]
    options = dict(max_rows=10000) if action == 'read_rows' else {}
    result = run.call(action, **target, **options)
    if result.get('complete') is False or result.get('truncated'):
        raise Failure('observation_incomplete', 'The scenario needs the complete table rows.')
    if scope == 'current':
        return result['row']
    return result['rows']


def count(run, name, operation, limit, *, scope='all'):
    value = int(limit)
    operation = operation.strip()
    operation = _COUNT_OPERATORS.get(key(operation), operation)
    if operation in ('<>', '!='):
        return not count(run, name, '=', value, scope=scope)
    simplified = key(operation)
    bound = _COUNTS.get(operation) or (simplified and _COUNTS.get(simplified))
    if not bound:
        raise Failure('invalid_step_arguments', 'Unknown row-count comparison.')
    if value == 0 and operation in ('<', 'меньше'):
        return False
    target = find(run, name, cls='FormTable') if isinstance(name, str) else name
    expected = bound(value)
    if scope == 'all':
        observed = run.call('read_rows', **target, max_rows=0)
        total = observed.get('row_count')
        if type(total) is int:
            return total == expected if isinstance(expected, int) else (
                expected.get('min', 0) <= total <= expected.get('max', total))
        raise Failure('observation_incomplete', 'The platform did not confirm the entire table count.')
    result = run.call('check_row_count', **target, expected_count=expected, scope=scope, max_rows=10000, allow_failure=True)
    return verdict(result)


def verdict(result):
    matched = result.get('matched')
    if type(matched) is bool:
        return matched
    raise Failure(result.get('code', 'observation_incomplete'), result.get('error', 'The comparison is inconclusive.'),
                  action_result=result)


def _normalize_spaces(text, enabled):
    return text.replace('\xa0', ' ') if enabled else text


def column_visibility(run, entry, args, step, *, named=False, expected):
    table_name, selector = (run.text(arg) for arg in args)
    table = _find_after_form_opens(run, lambda: find(run, table_name, named=True, cls='Table'))
    column = _one(candidates(run, selector, named=named, cls='EditField', root=table['key']),
                  f'Cannot resolve column {selector!r} uniquely.', optional=True)
    return (column is not None and _visible(run, column)) is expected


def table_cell(run, entry, args, step, *, named=False, check):
    from _snapshot_tables import STRICT_ROWS

    table_name, selector = (run.text(arg) for arg in args[:2])
    table = _find_after_form_opens(run, lambda: find(run, table_name, named=True, cls='Table'))
    selected = []
    if not named:
        token = STRICT_ROWS.set(True)
        try:
            data = run.call('get_selected_rows', **table)
        finally:
            STRICT_ROWS.reset(token)
        selected = data.get('rows')
        if data.get('_strict_rows') is False or data.get('complete') is False or not isinstance(selected, list):
            raise Failure('observation_incomplete', 'The selected table rows could not be confirmed.')
    if selected:
        actual = selected[0].get(selector)
    else:
        column = selector if named else _column(run, table, selector, False)[0]
        actual = run.call('get_cell_text', **table, column=column).get('text')
    if not isinstance(actual, str):
        raise Failure('observation_incomplete', 'The table cell text could not be confirmed.', column=selector)
    if check in ('filled', 'empty'):
        matched = filled(actual) == (check == 'filled')
    elif check == 'mask':
        matched = syntax.matches_mask(actual, run.text(args[2]), same_spaces=_same_spaces(run))
    else:
        normalize = _same_spaces(run)
        matched = _normalize_spaces(actual, normalize).lower() == _normalize_spaces(run.text(args[2]), normalize).lower()
    if step.kind in ('if', 'elseif'):
        return matched
    return run.check(matched, 'The table cell has a different value.', column=selector, actual=actual)


def _wait_table(run, name, args, step):
    window_title = args.pop(0) if name.startswith('яждучтовокневтаблице') else None
    table_name = args[0]
    duration = async_timeout(run, step, args[-1])
    if 'количествострок' in name:
        comparison, limit = args[1:3]
        message = 'The table row count differs.'

        def verify(table):
            return count(run, table, comparison, limit)
    else:
        ordered = 'станетравна' in name
        wanted = _table_expectations(run, step)
        if not ordered and not wanted:
            raise Failure('invalid_step_arguments', 'The step needs at least one expected row.')
        same_spaces = _same_spaces(run)
        positive = 'нестанетсодержать' not in name
        message = 'The table does not match the expected rows.'

        def verify(table):
            actual = rows(run, table)
            return _matches_waited_rows(actual, wanted, ordered, same_spaces) == positive

    incomplete = None

    def observe():
        nonlocal incomplete
        scope = None
        if window_title is not None:
            scope = _window(run, window_title)['key']
        table = find(run, table_name, named=True, cls='FormTable', root=scope, optional=window_title is None)
        if table is None:
            return None
        try:
            return verify(table)
        except Failure as exc:
            if exc.result.get('code') != 'observation_incomplete':
                raise
            incomplete = exc
            return None

    matched = run.poll(duration, observe, interval=1, initial_delay=1)
    if matched is None:
        if incomplete is not None:
            raise incomplete
        raise Failure('observation_incomplete', 'The table could not be found while waiting for its rows.')
    return run.check(matched, message)


def _table_expectations(run, step):
    return [{column: run.text(value).replace('\\n', '\n') for column, value in row.items()}
            for row in syntax.table_dicts(step.table, step=step)]


def _matches_waited_rows(actual, expected, ordered, same_spaces):
    def matches(row, wanted):
        for column, value in wanted.items():
            if (value if ordered else value.strip()) == '*':
                continue
            text = row[column]
            if same_spaces:
                text, value = text.replace('\xa0', ' '), value.replace('\xa0', ' ')
            if not (value[:-1] in text if not ordered and value.endswith('*') else value == text):
                return False
        return True

    requested = {column for row in expected for column, value in row.items()
                 if (value if ordered else value.strip()) != '*'}
    if any(not isinstance(row.get(column), str) for row in actual for column in requested):
        raise Failure('observation_incomplete', 'The table is missing values needed for the comparison.')
    if ordered:
        return len(actual) == len(expected) and all(matches(a, e) for a, e in zip(actual, expected))
    return all(any(matches(a, e) for a in actual) for e in expected)


def tables(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    if name.startswith(_TABLE_WAITS):
        return _wait_table(run, name, args, step)
    root = _window(run, args.pop(0))['key'] if name.startswith('вформе') else None
    if not args and 'редактированиестроки' in name:
        current = _one(run.call('get_current_element', **_form(run))['item'], 'There is no current table.')
        return run.call('end_edit_row', **address(current), cancel='отменяю' in name)
    expand_row = 'разворачиваюстроку' in name or 'разворачиваютекущуюстроку' in name
    collapse_row = 'сворачиваюстроку' in name or 'сворачиваютекущуюстроку' in name
    current_row = ('удаляютекущуюстроку', 'снимаювыделениетекущейстроки', 'помеченанаудаление',
                   'меняюпометкуудаления', 'активнойколонки')
    named = (name.startswith(_TABLE_PROPERTIES) or 'таблицесименем' in name or any(p in name for p in current_row)
             or expand_row or collapse_row
             or name in ('втаблицестрокукоторыхколонка', 'втаблицеяустанавливаюсортировкупоколонке'))
    table = find(run, args[0], named=named, cls='FormTable', root=root)
    rest = args[1:]
    if 'завершаюредактирование' in name or 'отменяюредактирование' in name:
        return run.call('end_edit_row', **table, cancel='отменяю' in name)
    if 'начинаюредактирование' in name or 'изменяюстроку' in name:
        return run.call('change_row', **table)
    if 'удаляювсестроки' in name:
        return _delete_table_rows(run, table)
    if 'удаляютекущуюстроку' in name:
        run.call('activate', **table)
        return run.call('delete_rows', **table)
    if expand_row or collapse_row:
        if 'текущуюстроку' not in name:
            if len(step.table) != 2:
                raise Failure('invalid_step_arguments', 'Supply a header and one row identifying the table node.')
            _find_table_rows(run, table, step, name)
        run.call('activate', **table)
        expanded = run.call('is_expanded', **table).get('expanded')
        if type(expanded) is not bool:
            raise Failure('observation_incomplete', 'The expansion state of the current row could not be confirmed.')
        if expanded == expand_row:
            return True
        if expand_row:
            return run.call('expand', **table, subordinates='сподчиненными' in name)
        return run.call('collapse', **table)
    if 'снимаювыделениетекущейстроки' in name:
        return run.call('deselect_row', **table)
    if 'помеченанаудаление' in name:
        observed = run.call('switch_row_delete_mark', **table, confirm=False)
        question = observed.get('question')
        marked = run.R._is_unmark_deletion_question(question)
        unmarked = run.R._is_mark_deletion_question(question)
        if not (marked or unmarked) or not observed.get('dialog_answered'):
            raise Failure('observation_incomplete', 'The deletion-mark question and its cancellation could not be confirmed.')
        return run.check(marked != ('непомечена' in name), 'The current row has a different deletion mark.')
    if 'активнойколонки' in name:
        active = _one(run.call('get_current_item', **table).get('item', []), 'There is no active table column.')
        prop = 'name' if name.startswith('втаблицеимя') else 'title'
        actual = active.get(prop)
        if not isinstance(actual, str):
            raise Failure('observation_incomplete', 'The active table column could not be identified.')
        return run.check(actual.casefold() == rest[0].casefold(), 'The active table column differs.', actual=actual)
    if name == 'втаблицеяустанавливаюсортировкупоколонке':
        return run.call('set_order', **table, column=rest[0])
    if name == 'втаблицестрокукоторыхколонка' or 'вколонкенетзначения' in name or 'вколонкеестьзначение' in name:
        expected_count, column, comparison, expected = rest if len(rest) == 4 else (None, rest[0], '=', rest[1])
        actual = rows(run, table)
        if any(not isinstance(row.get(column), str) for row in actual):
            raise Failure('observation_incomplete', 'The table is missing the selected column values.')
        normalize = _same_spaces(run)
        expected = _normalize_spaces(expected, normalize)
        matched = sum(_compare(_normalize_spaces(row[column], normalize), expected, comparison)
                      for row in actual)
        if expected_count is not None:
            return run.check(matched == int(expected_count), 'The number of matching rows differs.', actual=matched)
        return run.check(bool(matched) == ('вколонкеестьзначение' in name), 'The column value check failed.')
    if 'меняюпометкуудаления' in name:
        return run.call('switch_row_delete_mark', **table, confirm=None)
    if 'выделяювсестроки' in name and ('вышетекущей' in name or 'нижетекущей' in name):
        return run.call('select_rows', **table, direction='up' if 'выше' in name else 'down')
    if step.table and ('явыделяюстроку' in name or 'снимаювыделениестроки' in name):
        _find_table_rows(run, table, step, name)
        return run.call('deselect_row' if 'снимаю' in name else 'select_row', **table)
    if name.startswith(('текущаястрокатаблицыразвернута', 'текущаястрокатаблицысвернута')):
        expanded = run.call('is_expanded', **table).get('expanded')
        if type(expanded) is not bool:
            raise Failure('observation_incomplete', 'The expansion state of the current row could not be confirmed.')
        return run.check(expanded == name.endswith('развернута'), 'The current row has a different expansion state.')
    if name == 'таблицаформысименемсодержитизменения':
        wanted = _table_expectations(run, step)
        matched = _matches_waited_rows(rows(run, table), wanted, True, _same_spaces(run))
        return run.check(matched, 'The table does not match the expected rows.')
    if 'текст' in name and 'ячейки' in name:
        if 'текущей' in name:
            column = _current_column(run, table)
            if column is None:
                raise Failure('observation_incomplete', 'The current column could not be read.')
        else:
            column, _ = _column(run, table, rest[0], True)
        actual = run.call('get_cell_text', **table, column=column).get('text')
        if not isinstance(actual, str):
            raise Failure('observation_incomplete', 'The displayed cell text is unavailable.')
        expected = rest[-1]
        if _same_spaces(run):
            actual, expected = actual.replace('\xa0', ' '), expected.replace('\xa0', ' ')
        matches = _match(actual, expected, wildcard='шаблон' in name)
        return run.check(matches, 'The cell text differs.', actual=actual)
    if 'кнопку' in name:
        button = find(run, rest[0], named='сименем' in name, cls='Button', root=table['key'])
        return run.call('click', **button)
    if 'количествострок' in name or (rest and 'строк' in name and any(p in name for p in ('больше', 'меньше', 'ровно'))
                                      or re.fullmatch(r'в(?:таблице|тч)(?:строк|строки|строка)', name)):
        if name.startswith('язапоминаю'):
            run.set(rest[-1], len(rows(run, table)))
            return True
        if 'равнопеременной' in name:
            return run.check(count(run, table, '=', run.scope.required(rest[-1])), 'The table row count differs.')
        if len(rest) > 1:
            comparison, limit = rest[:2]
        else:
            comparison = ('больше' if 'больше' in name else 'меньше' if 'меньше' in name else '')
            if comparison and 'илиравно' in name:
                comparison += ' или равно'
            limit = rest[0]
        return run.check(run.poll(seconds(rest[2]) if len(rest) > 2 else 0,
                                  lambda: count(run, table, comparison, limit)), 'The table row count differs.')
    tags = (
        (('первуюстроку', 'кпервойстроке'), 'goto_first_row'), (('последнююстроку', 'кпоследнейстроке'), 'goto_last_row'),
        (('строкувниз', 'кследующейстроке'), 'goto_next_row'), (('строкувверх', 'кпредыдущейстроке'), 'goto_previous_row'),
        (('кследующейячейке',), 'goto_next_item'), (('кпредыдущейячейке',), 'goto_previous_item'),
        (('одинуровеньвниз',), 'go_one_level_down'), (('одинуровеньвверх',), 'go_one_level_up'),
        (('выбираютекущуюстроку',), 'choose_row'), (('копируюстроку',), 'copy_row'), (('удаляюстроку',), 'delete_row'),
        (('выделяювсестроки',), 'select_all_rows'), (('снимаювыделениевсех',), 'deselect_all_rows'),
        (('снимаювыделениестроки',), 'deselect_row'), (('выделяюстроку', 'выделяютекущуюстроку'), 'select_row'),
        (('раскрываюстроку',), 'expand'),
        (('добавляюстроку', 'добавляюновуюстроку'), 'table_add_row'),
    )
    for tokens, action in tags:
        if any(token in name for token in tokens):
            options = dict(toggle_selection=True) if action.startswith('goto_') and 'свыделением' in name else {}
            return run.call(action, **table, **options)
    if 'ячейку' in name and rest:
        _, field = _column(run, table, rest[-1], 'сименем' in name)
        return run.call('activate', **field)
    if 'кстроке' in name or 'выбираюстроку' in name:
        _find_table_rows(run, table, step, name)
        if 'ивыбираю' in name or 'выбираюстроку' in name:
            return run.call('choose_row', **table)
        return True
    if 'колонки' in name or 'колонок' in name:
        names = {o.get('name' if 'колонкисименем' in name or 'колонкасименем' in name else 'title')
                 for o in candidates(run, None, cls='EditField', root=table['key'])}
        wanted = {values.text(row[0]) for row in run.table()} if step.table else set(rest)
        if not wanted:
            raise Failure('invalid_step_arguments', 'Supply at least one column name.')
        matched = not wanted & names if 'нетколонк' in name else wanted <= names
        return matched if step.kind in ('if', 'elseif') else run.check(matched, 'The table column check failed.')
    if 'естьколонка' in name:
        return bool(candidates(run, rest[0], named='сименем' in name, cls='EditField', root=table['key']))
    if 'запоминаю' in name or 'сохраняю' in name:
        run.set(rest[-1], rows(run, table))
        return True
    if any(p in name for p in ('содержит', 'содержать', 'естьстрок', 'нетстрок', 'равна', 'равно', 'равен', 'равной')):
        matrix = _layout_table(run, rest[0], step) if 'макет' in name else step.table
        expected = syntax.table_dicts(matrix, step=step)
        match = 'wildcard' if 'шаблон' in name else 'contains' if 'подстрок' in name else 'exact'
        if 'отличные' in name:
            allowed = [{column: run.text(value) for column, value in row.items()} for row in expected]
            actual = rows(run, table)
            columns = set(matrix[0])
            if any(not columns <= row.keys() for row in actual):
                raise Failure('observation_incomplete', 'The table is missing columns from the comparison.')
            return run.check(all(any(all(_match(row[k], wanted, wildcard=match == 'wildcard',
                                                contains=match == 'contains') for k, wanted in permit.items())
                                     for permit in allowed) for row in actual), 'The table contains an unexpected row.')
        expected = [{k: {'text': run.text(v), 'match': match} for k, v in row.items()} for row in expected]
        mode = 'excludes' if 'несодержит' in name or 'нетстрок' in name else (
            'equals' if any(x in name for x in ('равн', 'только')) else 'contains')
        scope = 'selected' if 'выделенн' in name else ('current' if 'текущаястрока' in name else 'all')

        def verify():
            return verdict(run.call('check_rows', **table, expected_rows=expected, mode=mode, scope=scope, max_rows=10000,
                                    ordered=scope != 'selected' and mode == 'equals', allow_failure=True))
        return run.check(run.poll(seconds(rest[-1]) if 'втечени' in name else 0, verify),
                         'The table does not match the expected rows.')
    raise Failure('unsupported_step', 'This table step variant is unavailable.')


def _delete_table_rows(run, table):
    total = run.call('read_rows', **table, max_rows=0).get('row_count')
    if type(total) is not int:
        raise Failure('observation_incomplete', 'The table size is unknown.')
    for remaining in range(total - 1, -1, -1):
        run.call('goto_last_row', **table)
        run.call('delete_rows', **table, scope='current')
        active = run.call('get_active_window', allow_failure=True)
        if active.get('class') in ('Dialog', 'Warning') or not active.get('ok'):
            raise Failure('row_deletion_unconfirmed', 'The table delete command changed the active window.')
        observed = run.call('read_rows', **table, max_rows=0).get('row_count')
        if observed != remaining:
            raise Failure('row_deletion_unconfirmed', 'The table count did not decrease after deleting its last row.')
    return True


def _layout_path(project, filename, step):
    name = filename if filename.casefold().endswith('.mxl') else filename + '.mxl'
    return project.resource(name, step.path)


def _layout_table(run, filename, step):
    import _mxl_document
    import _mxl_reader

    path = _layout_path(run.program.project, filename, step)
    try:
        document = _mxl_document.read(path, deadline=run.sessions.deadline, sections=['cells'])
    except (_mxl_reader.Unsupported, OSError) as exc:
        raise Failure('observation_incomplete', str(exc), resource=str(path)) from exc
    size = document.data_max
    if 'cells' in document.issues or document.height is None or document.width is None or size[0] * size[1] > 10000:
        raise Failure('observation_incomplete', 'The MXL table could not be read completely.')
    return tuple(tuple(document.cells.get((row, column), {}).get('text') or '' for column in range(1, size[1] + 1))
                 for row in range(1, size[0] + 1))


def _find_table_rows(run, table, step, name):
    criteria = [{column.replace('\\n', '\n'): values.text(run.value(value)) for column, value in row.items()}
                for row in syntax.table_dicts(step.table, step=step)]
    if not criteria:
        raise Failure('invalid_step_arguments', 'The row navigation needs at least one condition row.')
    directions = ('up',) if 'направлениевверх' in name else ('down',) if 'направлениевниз' in name else ('down', 'up')
    toggle = 'переключениемвыделения' in name
    run.call('activate', **table)
    for fields_ in criteria:
        if 'подстрок' in name:
            fields_ = {k: f'*{v}*' for k, v in fields_.items()}
        issue = None

        def find_row():
            nonlocal issue
            for direction in directions:
                result = run.call('goto_row', **table, fields=fields_, direction=direction,
                                  toggle_selection=toggle, allow_failure=True)
                if result.get('found') is True:
                    return True
                if result.get('ok') is False:
                    issue = result
                    if result.get('code') != 'row_criteria_rejected' or len(directions) == 1:
                        raise Failure(result.get('code') or 'action_failed',
                                      result.get('error') or 'The table refused row navigation.', action_result=result)
            return False

        matched = find_row()
        if not matched and len(directions) > 1:
            run.call('goto_first_row', **table)
            matched = find_row()
        if not matched and issue:
            raise Failure(issue['code'], issue['error'], action_result=issue)
        run.check(matched, 'The matching table row could not be confirmed.')


def panels(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    group = None
    if name == 'вкомандноминтерфейсеявыбираю':
        section, command = args
        if section:
            _panel_button(run, section, 'SubSystems', False)
        return _panel_button(run, command, 'functions', False)
    if 'пунктыменю' in name:
        items = run.call('get_command_interface')['commands']
        groups = [obj for obj in items if obj.get('class') != 'CIButton'
                  and _match(obj.get('name' if 'сименем' in name else 'title'), args[0])]
        target = _one(groups, 'Cannot resolve the command group uniquely.')
        titles = {str(obj.get('title') or '').casefold() for obj in items
                  if obj['key'].startswith(target['key'] + '.')}
        entries = run.table(step)
        if not entries or any(len(row) != 1 for row in entries):
            raise Failure('invalid_step_arguments', 'The command check needs a one-column table of titles.')
        expected = {values.text(row[0]).casefold() for row in entries}
        matched = not (expected & titles) if 'несодержит' in name else expected <= titles
        return run.check(matched, 'The function group does not meet the command check.')
    if 'кнопкакомандногоинтерфейса' in name or 'кнопкукомандногоинтерфейса' in name:
        return _panel_button(run, args[0], None, 'естькнопка' in name)
    panel = ('SubSystems' if 'разделов' in name else 'SWINOpened' if 'открытых' in name else 'functions')
    if 'вгруппе' in name:
        group = args[0]
    if name == 'впанелиявыбираю' and len(args) == 2:
        panel = {'разделов': 'SubSystems', 'функций': 'functions', 'открытых': 'SWINOpened'}.get(key(args[0]), args[0])
    return _panel_button(run, args[-1], panel, 'естькоманда' in name, group=group,
                         named='сименем' in name, activate='активизирую' in name)


def _panel_button(run, choice, panel, predicate, *, group=None, named=False, activate=False):
    items = run.call('get_command_interface')['commands']
    class_groups = ('SWINFP', 'SWINCSC') if panel == 'functions' else (panel,)
    roots = [o['key'] for o in items if o.get('class') in class_groups]
    if group:
        roots = [o['key'] for o in items if o.get('title') == group and any(o['key'].startswith(p + '.') for p in roots)]
    matches = [o for o in items if o.get('class') in ('CIButton', 'Button')
               and (panel is None or any(o['key'].startswith(p + '.') for p in roots))
               and _match(o.get('name' if named else 'title'), choice, wildcard=True)]
    if not matches and panel == 'functions' and not roots:
        # Some Taxi layouts return the current functions as a detached command tree.
        matches = [o for o in items if o.get('class') == 'CIButton'
                   and '.SubSystems.' not in o['key'] and '.SWINOpened.' not in o['key']
                   and _match(o.get('title'), choice, wildcard=True)]
    if predicate:
        return bool(matches)
    target = _one(matches, f'Cannot resolve command {choice!r} in the requested panel.')
    return run.call('activate' if activate else 'click', **address(target))


def _warning(run):
    active = run.call('get_active_window', allow_failure=True)
    if not active.get('ok') or not active.get('key') or active.get('class') not in ('Dialog', 'Warning', 'SecondaryFrame'):
        return None, ''
    labels = candidates(run, None, cls='Decoration', root=active['key'])
    message = next((o['title'] for o in labels if o.get('name') == 'Message' and o.get('title')), None)
    if not message and active.get('class') == 'SecondaryFrame':
        return None, ''
    return active, message or '\n'.join(o['title'] for o in labels if o.get('title'))


def windows(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    if 'ссылк' in name:
        if any(p in name for p in ('перехожу', 'открываю')):
            return run.call('execute_command', command=args[0])
        current = run.call('get_active_window')
        url = current.get('url')
        if not url:
            raise Failure('observation_incomplete', 'The active window has no navigation link.')
        run.set(args[0], url)
        return True
    if 'начальнаястраница' in name or 'начальнойстраниц' in name:
        if 'перехожу' in name or 'открываю' in name:
            return run.call('goto_start_page')
        current = run.call('get_active_window')
        return run.check(bool(current.get('home_page') or current.get('class') == 'HomePage') != ('этоне' in name),
                         'The active window has a different type.')
    if 'клавиш' in name:
        return run.call('send_keys', keys=_shortcut(args[0], entry))
    if 'очисткубуферавыборафайлов' in name:
        run.set('ДобавлятьОтветыНаФайловыйДиалог', 'отключаю' in name)
        return True
    if 'очищаюочередь' in name:
        return run.call('clear_file_dialog_result')
    if 'отменяювыборфайла' in name:
        return run.call('set_file_dialog_result', result=False, **_file_queue(run))
    if 'явыбираюфайл' in name or 'будувыбиратьвнешнийфайл' in name:
        filename = args[-1]
        index = int(args[0]) if 'индексом' in name else 0
        return run.call('set_file_dialog_result', filename=filename, filter_index=index, **_file_queue(run))
    if 'открываюфайл' in name:
        return run.call('open_file', filename=str(run.program.project.resource(args[0], step.path)))
    if name.startswith(('закрываювсеокна', 'язакрываювсеокна', 'язакрылвсеокна')):
        exclude = [_window(run, args[0])] if 'кроме' in name else None
        return run.call('close_windows', exclude=exclude, timeout=min(60, run.left()))
    if 'окнопредупреждения' in name and 'закрываю' in name:
        active, _ = _warning(run)
        return run.call('close_window', key=active['key']) if active is not None else True
    if 'окнодиалога' in name and 'нажимаю' in name:
        parameters = dict(timeout=min(5, run.left()), optional='если' in name)
        if args:
            parameters['button_name' if 'сименем' in name else 'button_title'] = args[0]
        else:
            parameters['confirm'] = True
        return run.call('answer_dialog', **parameters)
    if 'выбираюпунктменю' in name or 'вменюформыявыбираю' in name:
        return run.call('execute_choice_from_menu', **_window(run), index=args[0])
    if 'закрыва' in name and not any(p in name for p in ('жду', 'закрылось', 'отсутств')):
        lookup = args[0] if args and 'текущее' not in name else None
        return run.call('close_window', key=_window(run, lookup)['key'])
    if name == 'яактивизируюглавноеокносеансаtestclient':
        def find_main():
            return _one([w for w in run.call('get_child_objects', scope='application')['children']
                         if w.get('class') == 'MainFrame'], 'Cannot resolve the main window.', optional=True)

        main = run.poll(min(5, run.left()), find_main)
        if main is None:
            raise Failure('target_not_found', 'The main window of the connected client was not found.')
        result = run.call('activate', **address(main))
        run.set('ГлавноеОкноТестируемого', main, global_scope=True)
        return result
    if 'активизирую' in name:
        if 'окно' in name:
            return run.call('activate', **_window(run, args[0]))
        return run.call('activate', **find(run, args[0], named='сименем' in name, cls='ManagedForm'))
    if 'запоминаютекущуюформу' in name:
        run.set(args[0], _form(run))
        return True
    if name.startswith('форматекущегоокна'):
        if 'толькопросмотр' in name:
            action, prop, expected = 'is_readonly', 'readonly', 'неимеет' not in name
        elif 'модифицированности' in name:
            action, prop, expected = 'current_modified', 'modified', 'неимеет' not in name
        elif 'доступна' in name:
            action, prop, expected = 'is_enabled', 'enabled', 'недоступна' not in name
        else:
            raise Failure('unsupported_step', 'This current-form state check is unavailable.')
        observed = run.call(action, **_form(run)).get(prop)
        if type(observed) is not bool:
            raise Failure('observation_incomplete', 'The current form state could not be confirmed.')
        return run.check(observed is expected, 'The current form state differs.', actual=observed)
    if name.startswith('язапоминаютекущееокнокак'):
        title = run.call('get_active_window').get('title') or ''
        if 'запретом' in name:
            run.check(bool(title), 'The current window has no title.')
        run.set(args[0], title)
        return True
    if name == 'текущееокноожидаемомуокнутогда':
        actual = run.call('get_active_window').get('title')
        operation, expected = args
        if '*' in expected:
            match = _match(actual, expected, wildcard=True)
            return match if operation in ('=', 'равно') else not match
        present, saved = run.scope.lookup(expected)
        return _compare(actual or '', values.text(saved) if present else expected, operation)
    if name.startswith('имятекущейформы'):
        return verdict(run.call('check_window', form_name=args[0], window_state='active', allow_failure=True))
    if name.startswith('открыласьформа'):
        wanted = args or [values.text(row[0]) for row in run.table(step) if row]
        if not wanted:
            raise Failure('invalid_step_arguments', 'Supply at least one form title or name.')
        named = 'сименем' in name

        def verify_form():
            active = _window(run, optional=True)
            return bool(active and any(candidates(run, form, named=named, cls='ManagedForm', root=active['key'])
                                       for form in wanted))

        timeout = seconds(setting(running_settings(run), 'КоличествоСекундПоискаОкна', default=10))
        return run.check(run.poll(max(1, timeout), verify_form, interval=1), 'The expected form did not open.')
    if 'предупреждени' in name and 'вызываю' not in name:
        titled = name == 'открылосьокнопредупреждениясзаголовкомитекстом'
        expected = args[1] if titled else args[0] if args and 'текст' in name else None
        timeout = seconds(args[-1]) if args and 'втечени' in name else 5 if titled else 0

        def observe():
            active, actual = _warning(run)
            if active is None:
                return False
            if titled and not _window_title_matches(active.get('title'), args[0]):
                return False
            if 'запоминаю' in name and actual:
                run.set(args[-1], actual)
                return True
            present = bool(actual) and (expected is None or _match(actual, expected, wildcard='шаблон' in name,
                                                                   contains=not titled and 'шаблон' not in name,
                                                                   case_sensitive=not titled))
            return present

        return run.check(run.poll(timeout, observe), 'The expected warning was not observed.')
    timeout = seconds(args[-1]) if args and 'втечени' in name else 0
    expect_closed = any(p in name for p in ('закрытияокна', 'закрылось', 'нетокна', 'непоявилось', 'неоткрылось'))
    title = args[0] if args else None
    if name == 'открылосьокно':
        timeout = max(1, seconds(setting(running_settings(run), 'КоличествоСекундПоискаОкна', default=10)))
        titles = args or [values.text(row[0]) for row in run.table(step) if row]
        if not titles:
            raise Failure('invalid_step_arguments', 'Supply at least one window title.')

        def verify():
            active = run.call('get_active_window', allow_failure=True)
            return active.get('ok') and any(_window_title_matches(active.get('title'), wanted) for wanted in titles)
    elif 'текущего' in name or 'текущее' in name or 'текущейформы' in name:
        def verify():
            active = run.call('get_active_window', allow_failure=True)
            if not active.get('ok'):
                return False
            actual = active.get('title')
            wildcard = name != 'текущееокноимеетзаголовоктогда'
            return _match(actual, title, wildcard=wildcard) != expect_closed
    else:
        def verify():
            return (_window(run, title, optional=True) is not None) != expect_closed
    return run.check(run.poll(timeout, verify), 'The expected window state was not observed.', title=title)


def _compare(actual, expected, operation):
    import operator

    predicates = {
        '=': operator.eq, 'равно': operator.eq,
        '<>': operator.ne, '!=': operator.ne, 'неравно': operator.ne,
        '>': operator.gt, 'больше': operator.gt,
        '<': operator.lt, 'меньше': operator.lt,
        '>=': operator.ge, 'большеилиравно': operator.ge,
        '<=': operator.le, 'меньшеилиравно': operator.le,
    }
    operation = str(operation).strip()
    canonical = key(operation)
    predicate = predicates.get(operation) or predicates.get(_COUNT_OPERATORS.get(canonical, canonical))
    if predicate is None:
        raise Failure('invalid_step_arguments', 'Unknown comparison operator.')
    return predicate(actual, expected)


def _file_queue(run):
    return {'append': True} if run.scope.local.get('ДобавлятьОтветыНаФайловыйДиалог') else {}


def _read_messages(run, *, absent_is_empty, require_closed_status=False):
    data = run.call('get_user_message_texts', open_if_closed=False, allow_failure=True)
    if data.get('ok') is True:
        rows = data.get('texts', data.get('messages'))
        if isinstance(rows, list):
            lines = [row.get('text') if isinstance(row, dict) else row for row in rows]
            if all(isinstance(line, str) for line in lines):
                return lines
    if (absent_is_empty and data.get('code') == 'user_messages_unavailable'
            and (not require_closed_status or data.get('status_code') == 17)):
        return []
    raise Failure(data.get('code', 'observation_incomplete'), data.get('error', 'Could not read the message panel.'))


def _messages_match(lines, expected, matches, *, only_list, wildcard, negative):
    if only_list:
        lines = list(dict.fromkeys(lines))
        matched = [[index for index, line in enumerate(lines) if matches(line, text)] for text in expected]
        used = {index for indices in matched for index in (indices if wildcard else indices[:1])}
        return all(matched) and len(used) == len(lines)
    matched = (any(matches(line, text) for line in lines) for text in expected)
    return not any(matched) if negative else all(matched)


def check_messages(run, entry, args, step, *, wildcard=False, whole_list=False, table=False, negative=False,
                   duplicates=False):
    expected = ([values.text(row[0]) for row in run.table(step, literal_linebreaks=True)] if table else
                [run.text(arg) for arg in args])
    same_spaces = wildcard and _same_spaces(run)

    def matches(line, text):
        actual = line.lower()
        variants = (text, text.replace('\\n', '\n')) if table and (wildcard or not whole_list) else (text,)
        if wildcard:
            return any(syntax.matches_mask(actual, pattern.lower(), same_spaces=same_spaces) for pattern in variants)
        return any(fragment.lower() in actual for fragment in variants)

    attempts = action_attempt_count(run)
    for index in range(attempts):
        try:
            lines = _read_messages(run, absent_is_empty=negative, require_closed_status=True)
        except Failure as exc:
            if exc.result['code'] != 'user_messages_unavailable' or index == attempts - 1:
                raise
            passed = False
        else:
            passed = (len(set(lines)) == len(lines) if duplicates else
                      _messages_match(lines, expected, matches, only_list=whole_list, wildcard=wildcard,
                                      negative=negative))
            if passed and not (table or duplicates):
                return True
        if not passed and index < attempts - 1:
            time.sleep(min(1, run.left()))
    message = 'Duplicate application messages.' if duplicates else 'The application messages do not match.'
    return run.check(passed, message, messages=lines)


def messages(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    if 'закрываю' in name or name == 'яочищаюокносообщенийпользователю':
        return run.call('close_user_messages_panel')
    if 'открываю' in name:
        return run.call('open_user_messages_panel')
    if 'выбираю' in name:
        return run.call('choose_user_message', text=args[0])
    if 'вывожутаблицу' in name or 'вывожувокно' in name:
        run.diagnostics.append(dict(level='info', rows=run.table(), **step.at()))
        return True

    normalize = _same_spaces(run)
    wildcard = 'шаблон' in name
    last_message = name.startswith('впоследнемсообщении')
    only_list = 'толькоизсписка' in name
    negative = 'нетстрок' in name

    def matches(line, expected):
        actual = _normalize_spaces(line.casefold(), normalize)
        expected = _normalize_spaces(expected.casefold(), normalize)
        expected_lines = (expected, expected.replace('\\n', '\n'))
        if wildcard:
            return any(syntax.matches_mask(actual, mask) for mask in expected_lines)
        return any(text in actual for text in expected_lines)

    def read():
        return _read_messages(run, absent_is_empty=('нетсообщений' in name or 'естьсообщенияпользователю' in name
                                                   or name.startswith('яжду') or negative and not last_message))

    if name.startswith('яжду'):
        duration = async_timeout(run, step, args[1])
        return run.check(run.poll(duration, lambda: any(matches(line, args[0]) for line in read()),
                                  interval=1, initial_delay=1),
            'The expected application message did not appear.')
    lines = read()
    if name == 'вокнесообщенийпользователюнетсообщений':
        return run.check(not lines, 'The message panel contains messages.', messages=lines)
    if last_message:
        run.check(bool(lines), 'No last application message was observed.')
        lines = lines[-1:]
    if 'одинаковых' in name:
        return run.check(len(set(lines)) == len(lines), 'Duplicate application messages.')
    if 'запоминаю' in name or 'сохраняю' in name:
        run.set(args[-1], ''.join(line + '\n' for line in lines))
        return True
    if 'вызываюисключение' in name:
        message = ''.join(line + '\n' for line in lines)
        if message.strip():
            raise Failure('application_error', message)
        return True
    if 'естьсообщенияпользователю' in name:
        return bool(lines)
    expected = [values.text(row[0]) for row in run.table()] if step.table else args
    if not expected:
        raise Failure('invalid_step_arguments', 'Supply at least one expected message text.')
    passed = _messages_match(lines, expected, matches, only_list=only_list, wildcard=wildcard, negative=negative)
    if step.kind in ('if', 'elseif'):
        return passed
    return run.check(passed, 'The application messages do not match.', messages=lines)


