"""Read and edit standard list settings through the test client UI."""
from __future__ import annotations
from collections import Counter
import math
import time
from typing import Annotated, Literal

from pydantic import (BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr,
                      TypeAdapter, ValidationError, model_validator)

import _field_batches as B
import _list_filter_dates as Dates


Name = Annotated[StrictStr, Field(min_length=1)]
FieldPath = Name | Annotated[list[Name], Field(min_length=1, max_length=10000)]


class FieldSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field: Name | None = None
    field_path: FieldPath | None = None
    enabled: StrictBool = True

    @model_validator(mode='after')
    def one_field(self):
        if (self.field is None) == (self.field_path is None):
            raise ValueError('Supply one exact field caption or field_path (full path or caption components).')
        return self


class Filter(FieldSelection):
    comparison: Literal['eq', 'ne', 'gt', 'ge', 'lt', 'le', 'contains', 'not_contains', 'filled', 'not_filled'] = 'eq'
    value: StrictStr = ''
    date: StrictStr | None = Field(default=None, description='Absolute calendar date/time, YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS. Relative dates use value instead.')

    @model_validator(mode='after')
    def usable_comparison(self):
        if self.comparison in ('filled', 'not_filled') and (self.value or self.date is not None):
            raise ValueError('filled and not_filled do not take a value.')
        if self.date is not None:
            Dates.parse(self.date)
            if self.value and self.value not in Dates.CUSTOM:
                raise ValueError('date sets an absolute date; omit value or use Custom date, not a relative or other value.')
        return self


class Order(FieldSelection):
    direction: Literal['asc', 'desc'] = 'asc'


class Grouping(FieldSelection):
    pass


class FilterGroup(BaseModel):
    model_config = ConfigDict(extra='forbid')
    group: Literal['and', 'or', 'not']
    conditions: Annotated[list[Filter | FilterGroup], Field(min_length=1, max_length=100)]
    enabled: StrictBool = True


FilterGroup.model_rebuild()
Filters = Annotated[list[Filter | FilterGroup], Field(max_length=100)]
Orders = Annotated[list[Order], Field(max_length=100)]
Groupings = Annotated[list[Grouping], Field(max_length=100)]
Section = Literal['filters', 'orders', 'grouping', 'conditional_filters', 'conditional_fields']
Sections = Annotated[list[Literal['filters', 'orders', 'grouping', 'conditional_appearance']],
                     Field(min_length=1, max_length=4)]
MATCH = Literal['exact', 'contains', 'starts_with']
RGB = Annotated[list[Annotated[StrictInt, Field(ge=0, le=255)]], Field(min_length=3, max_length=3)]


class Font(BaseModel):
    model_config = ConfigDict(extra='forbid')
    family: Name | None = None
    size: Annotated[StrictInt, Field(ge=0, le=1000)] | None = None
    bold: StrictBool | None = None
    italic: StrictBool | None = None
    underline: StrictBool | None = None
    strikeout: StrictBool | None = None
    scale: Annotated[StrictInt, Field(ge=1, le=1000)] | None = None

    @model_validator(mode='after')
    def supplied(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('Supply at least one font property, without null values.')
        return self


class AppearancePatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    background_color: RGB | None = None
    text_color: RGB | None = None
    font: Font | None = None
    horizontal_position: Literal['left', 'center', 'right', 'justify', 'auto'] | None = None
    format: StrictStr | None = None
    text: StrictStr | None = None
    multiple_values_separator: StrictStr | None = None
    highlight_negative: StrictBool | None = None
    mark_unfilled: StrictBool | None = None
    visibility: StrictBool | None = None
    accessibility: StrictBool | None = None
    show: StrictBool | None = None

    @model_validator(mode='after')
    def nonempty(self):
        if not self.model_fields_set:
            raise ValueError('Supply at least one appearance parameter.')
        return self


class AppearanceParameters(AppearancePatch):
    @model_validator(mode='after')
    def active_parameters(self):
        if any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('New rules require non-null parameter values; use conditional_updates to disable parameters.')
        return self


class ConditionalRule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool = True
    filters: Filters = Field(default_factory=list)
    fields: Groupings = Field(default_factory=list)
    parameters: AppearanceParameters


class ConditionalUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: Annotated[StrictInt, Field(ge=0)]
    if_match: Name
    enabled: StrictBool | None = None
    filters: Filters | None = None
    fields: Groupings | None = None
    parameters: AppearancePatch | None = None

    @model_validator(mode='after')
    def supplied(self):
        edited = self.model_fields_set - {'index', 'if_match'}
        if not edited or any(getattr(self, k) is None for k in edited):
            raise ValueError('Supply at least one changed part; use [] to clear filters/fields and parameter null to disable.')
        return self


ConditionalRules = Annotated[list[ConditionalRule], Field(max_length=100)]
ConditionalUpdates = Annotated[list[ConditionalUpdate], Field(min_length=1, max_length=100)]
ALL_SECTIONS = ('filters', 'orders', 'grouping', 'conditional_appearance')
NEW_ACTIONS = frozenset(('get_list_search_fields', 'search_advanced', 'clear_list_search', 'reset_list_settings', 'output_list'))
SETTINGS_ACTIONS = frozenset(('get_list_settings', 'get_list_settings_fields', 'set_list_settings', 'reset_list_settings'))
COMPARISONS = {
    'eq': ('Равно', 'Equal to'), 'ne': ('Не равно', 'Not equal to'),
    'gt': ('Больше', 'Greater than'), 'ge': ('Больше или равно', 'Greater than or equal to'),
    'lt': ('Меньше', 'Less than'), 'le': ('Меньше или равно', 'Less than or equal to'),
    'contains': ('Содержит', 'Contains'), 'not_contains': ('Не содержит', 'Does not contain'),
    'filled': ('Заполнено', 'Filled'), 'not_filled': ('Не заполнено', 'Not filled'),
}


def supplied(value):
    return value.model_dump(exclude_unset=True) if isinstance(value, BaseModel) else value


def enhanced(action, args):
    if action in NEW_ACTIONS:
        return True
    if action == 'get_list_settings':
        return (args.get('sections') is not None or args.get('filter_hierarchy') not in (None, False)
                or args.get('conditional_details') not in (None, False) or args.get('rule_index') is not None
                or any(k in args and args[k] is not None and type(args[k]) is not bool
                       for k in ('filter_hierarchy', 'conditional_details')))
    if action == 'get_list_settings_fields':
        return args.get('section', 'filters') not in (None, 'filters', 'orders') or args.get('root_path') is not None or args.get('max_depth') is not None
    if action == 'set_list_settings':
        if any(args.get(k) is not None for k in ('grouping', 'conditional_appearance', 'conditional_updates')):
            return True
        for name in ('filters', 'orders'):
            entries = args.get(name)
            if entries is not None and not isinstance(entries, list):
                return True
            for entry in entries or []:
                item = supplied(entry)
                if isinstance(item, dict) and ('group' in item or item.get('field_path') is not None or item.get('date') is not None):
                    return True
    return False


def validate_options(action, args):
    """Validate the new contract before addressing the UI. Keep unset patch keys."""
    opts = dict(args)
    if action == 'output_list':
        from _list_output import validate
        validate(opts)
        return opts
    timeout = opts.get('timeout', 180)
    limit = opts.get('max_rows', 500)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise B.Failure('invalid_timeout', 'timeout must be greater than 0 and at most 3600 seconds.')
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise B.Failure('invalid_row_limit', 'max_rows must be an integer from 1 to 10000.')
    if action in ('search_advanced', 'clear_list_search'):
        from _row_search import output_options, public_error as limit_error
        wait = opts.get('settle_time', 2)
        rows = opts.get('return_rows', True)
        if type(rows) is not bool:
            raise B.Failure('invalid_search', 'return_rows must be a boolean.')
        if type(wait) not in (int, float) or not math.isfinite(wait) or wait <= 0 or rows and wait >= timeout:
            raise B.Failure('invalid_settle_time', 'settle_time must be positive and, when reading rows, less than timeout.')
        opts['columns'] = output_options(opts.get('columns'), opts.get('text_format', 'plain'))
        invalid = limit_error(action,opts)
        if invalid:
            raise B.Failure(invalid['code'],invalid['error'])
    if action == 'clear_list_search' and opts.get('search_field') is not None:
        field = opts['search_field']
        if type(field) is not str or not field.strip() or any(ord(char)<32 or 127<=ord(char)<=159 for char in field):
            raise B.Failure('invalid_search','Use one exact displayed field name in search_field.')
    if action in ('get_list_search_fields', 'search_advanced'):
        field = opts.get('search_field')
        if (field is not None or action == 'search_advanced') and (type(field) is not str or not field):
            raise B.Failure('invalid_search', 'Use an exact nonempty search_field from get_list_search_fields.')
        if action == 'search_advanced':
            t = opts.get('text')
            if type(t) is not str or not t or any(k in t for k in '\0\r\n'):
                raise B.Failure('invalid_search', 'Enter one nonempty line; use clear_list_search to clear criteria.')
            if opts.get('match') not in (None, 'exact', 'contains', 'starts_with'):
                raise B.Failure('invalid_search', 'match must be exact, contains or starts_with.')
    if action == 'get_list_settings':
        sections = opts.get('sections')
        sections = ['filters', 'orders'] if sections is None else TypeAdapter(Sections).validate_python(sections, strict=True)
        if len(set(sections)) != len(sections):
            raise B.Failure('invalid_list_settings', 'sections must contain distinct section names.')
        hierarchy, details, index = opts.get('filter_hierarchy', False), opts.get('conditional_details', False), opts.get('rule_index')
        if (type(hierarchy) is not bool or type(details) is not bool or
                hierarchy and 'filters' not in sections or details and 'conditional_appearance' not in sections or
                index is not None and (type(index) is not int or index < 0 or not details)):
            raise B.Failure('invalid_list_settings', 'Select filters for filter_hierarchy; select conditional_appearance and conditional_details for a nonnegative rule_index.')
        opts['sections'] = sections
    elif action == 'get_list_settings_fields':
        opts['section'] = TypeAdapter(Section).validate_python(opts.get('section', 'filters'))
        depth = opts.get('max_depth')
        if depth is not None and (type(depth) is not int or not 1 <= depth <= 16):
            raise B.Failure('invalid_list_settings', 'max_depth must be an integer from 1 to 16.')
        if opts.get('root_path') is not None:
            opts['root_path'] = TypeAdapter(FieldPath).validate_python(opts['root_path'], strict=True)
    elif action == 'set_list_settings':
        replace = opts.get('replace', False)
        if type(replace) is not bool:
            raise B.Failure('invalid_list_settings', 'replace must be a boolean.')
        names = dict(filters=Filters, orders=Orders, grouping=Groupings,
                     conditional_appearance=ConditionalRules, conditional_updates=ConditionalUpdates)
        if not any(opts.get(k) is not None for k in names):
            raise B.Failure('invalid_list_settings', 'Supply filters, orders, grouping, conditional_appearance or conditional_updates.')
        if opts.get('conditional_updates') is not None and (replace or opts.get('conditional_appearance') is not None):
            raise B.Failure('invalid_list_settings', 'conditional_updates cannot be combined with replace or conditional_appearance.')
        total = 0
        for k, model in names.items():
            v = opts.get(k)
            if v is None:
                continue
            opts[k] = TypeAdapter(model).validate_python(v, strict=True)
            if k != 'filters':
                total += len(opts[k])
        updates = opts.get('conditional_updates') or []
        if len({v.index for v in updates}) != len(updates):
            raise B.Failure('invalid_list_settings', 'Each conditional rule index may be updated only once.')
        trees = [opts.get('filters') or []]
        for rule in (opts.get('conditional_appearance') or []) + updates:
            trees.append(rule.filters or [])
            total += len(rule.fields or []) + (len(rule.parameters.model_fields_set) if rule.parameters else 0)
        for tree in trees:
            count, stack = 0, [(node, 1) for node in tree]
            while stack:
                node, depth = stack.pop()
                count += 1
                if count > 100 or isinstance(node, FilterGroup) and depth > 16:
                    raise B.Failure('invalid_list_settings', 'Each filter tree allows up to 100 nodes and 16 nested groups.')
                if isinstance(node, FilterGroup):
                    stack.extend((v, depth + 1) for v in node.conditions)
            total += count
        if total > 1000:
            raise B.Failure('invalid_list_settings', 'The total number of settings entries exceeds 1000.')
    return opts


def public_error(action, args):
    if action in ('read_rows','find_rows','search') and args.get('columns') is not None:
        from _row_search import output_options, OutputError
        try:
            output_options(args['columns'],args.get('text_format') or 'plain')
        except OutputError as exc:
            return dict(ok=False,code=exc.code,error=str(exc))
    if not enhanced(action, args):
        return None
    # Group dispatch includes unused optional fields with None defaults.
    try:
        validate_options(action, {k: v for k, v in args.items() if v is not None})
    except (ValueError, TypeError, B.Failure) as exc:
        return dict(ok=False, **(B.error(exc) if isinstance(exc, B.Failure) else
                                dict(code='invalid_list_settings', error=validation_message(exc))))


def validation_message(exc):
    if not isinstance(exc, ValidationError):
        return str(exc)
    # Recursive unions produce errors for *both* branches. Present the most
    # specific bad values rather than dumping all rejected model branches.
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    priorities = {'literal_error': 0, 'value_error': 1, 'missing': 3, 'extra_forbidden': 4}
    messages = []
    for item in sorted(errors, key=lambda e: priorities.get(e['type'], 2)):
        loc = '.'.join(str(p) for p in item['loc'] if p not in ('FilterGroup','Filter') and
                       not str(p).startswith('function-'))
        msg = (loc+': ' if loc else '')+item['msg']
        if msg not in messages:
            messages.append(msg)
        if len(messages) == 3:
            break
    return '; '.join(messages)


SELECTIVE_NOT_SUBMITTED = dict(submitted=False,clear_verified=None,input_attempted=False,stage='check_target')


def invoke(S, c, key, handle, action, **options):
    """One deadline and semantic recording boundary for the new workflows."""
    from _list_ui import budget, error
    import _selection_recording
    try:
        opts = validate_options(action, options)
        selective = action == 'clear_list_search' and opts.get('search_field') is not None
        if selective:
            version_error = S._minor_ui.version_error(S,c,action,opts,published=True)
            if version_error:
                return dict(version_error,**SELECTIVE_NOT_SUBMITTED)
            if getattr(c,'_selection_type_session',None):
                return dict(S._minor_ui.pending_choice(),**SELECTIVE_NOT_SUBMITTED)
        with budget(S, c, opts.get('timeout', 180)):
            args = dict(key=key, handle=handle, **opts)
            if selective:
                from _list_search import clear_one
                def execute(scope):
                    return _selection_recording.run(S,c,action,args,lambda: clear_one(scope,key,handle,opts))
                return S._minor_ui.composed(S,c,action,args,execute,seconds=opts.get('timeout',180))
            if action in ('get_list_search_fields', 'search_advanced', 'clear_list_search'):
                from _list_search import advanced as operation
            elif action == 'output_list':
                from _list_output import run as operation
            else:
                from _list_settings_advanced import run as operation
            def recorded():
                return _selection_recording.run(S, c, action, args,
                                                lambda: operation(S, c, key, handle, action, **opts))
            if action == 'set_list_settings' and S._minor_ui.has_date(opts):
                def exact(scope):
                    target = S._minor_ui.Target(scope, key, handle, cls='Table')
                    # The source list may legitimately be read-only. Only
                    # the actual cells in its settings editor need editing.
                    target.flags()
                    target.pending()
                    return recorded()
                return S._minor_ui.composed(S, c, action, args, exact, seconds=opts.get('timeout', 180))
            return recorded()
    except Exception as exc:
        return dict(ok=False, target=key, **error(c, exc))


def require(result):
    if not result.get('ok'):
        raise B.Failure(result.get('code', 'list_settings_failed'),
                        result.get('error', 'The list settings action was refused.'), details={'cause': result})
    return result


def address(obj):
    return {k: obj[k] for k in ('key', 'handle')}


def fingerprint(rows):
    return Counter(tuple(sorted(row.items())) for row in rows)


class Editor:
    def __init__(self, S, c, key, handle, limit):
        self.S, self.c = S, c
        self.target = dict(key=key, handle=handle)
        self.limit = limit
        self.form = None
        self.window = None
        self.stage = 'open'
        self.changes_started = False
        self.completed = []
        self.objects = []
        self.opened = False

    def call(self, action, obj, **kw):
        return require(getattr(self.S, 'tc_' + action)(**address(obj), **kw))

    def one(self, name):
        matches = [o for o in self.objects if o.get('name') == name]
        if len(matches) != 1:
            raise B.Failure('list_settings_unavailable', f'The standard settings control is missing or ambiguous: {name}.')
        return matches[0]

    def refresh(self):
        if self.S._window(self.c)['key'] != self.window:
            raise B.Failure('window_changed', 'Another window is active. Inspect it before continuing.')
        B.live(self.S, self.c, self.form)
        self.objects = self.S._search_objects(self.c, self.form['key'])

    def exists(self, form):
        try:
            obj = self.S._ref_live_object(self.c, form['key'])
        except self.S.tc1c.OperationError as exc:
            if exc.code == 'target_unavailable': return False
            raise
        return bool(obj and obj.get('handle') == form['handle'])

    def open(self):
        target = B.live(self.S, self.c, self.target)
        if target.get('class') != 'Table':
            raise B.Failure('invalid_table', 'Address the list table.')
        remembered = getattr(self.c, '_list_settings_editor', None)
        if remembered and self.exists(remembered['form']):
            if remembered['target'] != self.target:
                raise B.Failure('list_settings_busy', 'Settings for another list are already open.')
            self.form, self.window = remembered['form'], remembered['window']
            self.refresh()
            B.ensure_pending(self.S, self.c, None)
            current = self.S._input_current(self.c, self.form)
            tablekey = current if current and self.S._key_class(current) == 'Table' else (
                self.S._table_owner(current) if current else None)
            if tablekey:
                table = next((o for o in self.objects if o['key'] == tablekey), None)
                if not table or self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(table)) is not False:
                    raise B.Failure('row_edit_pending', 'Finish or cancel editing the settings row before continuing.')
            return
        self.c._list_settings_editor = None
        B.ensure_pending(self.S, self.c, None)
        self.S._cell_ready(self.c, self.target['key'], self.target['handle'])
        if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(target)) is not False:
            raise B.Failure('row_edit_pending', 'Finish editing the list row before opening its settings.')
        owner = B.owner(self.S, target['key'])
        if not owner or self.S._window(self.c)['key'] != owner.split('.ManagedForm[', 1)[0]:
            raise B.Failure('window_changed', 'Activate the window containing the list first.')
        objects = self.S._search_objects(self.c, owner)
        names = tuple(target.get('name', '') + suffix for suffix in ('НастроитьСписок', 'НастройкаСписка', 'ListSettings'))
        buttons = [o for o in objects if o.get('class') == 'Button' and o.get('name') in names]
        if not buttons:
            tables = [o for o in objects if o.get('class') == 'Table']
            if len(tables) != 1:
                raise B.Failure('ambiguous_list_settings', 'The form command cannot be bound to a single list table.')
            buttons = [o for o in objects if o.get('class') == 'Button'
                       and o.get('name') in ('ФормаНастройкаСписка', 'FormListSettings')]
        if len(buttons) != 1:
            raise B.Failure('list_settings_unavailable', 'The list has no unambiguous standard settings command.')
        self.call('activate', target)
        self.call('click', buttons[0])
        window = self.S._window(self.c)['key']
        objects = self.S._search_objects(self.c, window)
        finish = [o for o in objects if o.get('name') in ('ФормаЗакончитьРедактирование', 'FormFinishEditing')]
        if len(finish) != 1 or window == owner.split('.ManagedForm[', 1)[0]:
            raise B.Failure('list_settings_unavailable', 'The standard list settings form did not open.')
        formkey = B.owner(self.S, finish[0]['key'])
        forms = [o for o in objects if o['key'] == formkey]
        if len(forms) != 1:
            raise B.Failure('list_settings_unavailable', 'The settings form could not be identified.')
        self.form, self.window, self.objects = forms[0], window, objects
        self.opened = True
        self.c._list_settings_editor = dict(target=self.target, form=self.form, window=self.window)

    def section(self, section):
        self.refresh()
        suffix = 'Отбор' if section == 'filters' else 'Порядок'
        tables = [o for o in self.objects if o.get('class') == 'Table'
                  and o.get('name', '').startswith('КомпоновщикНастроекПользовательскиеНастройки')
                  and o['name'].endswith(suffix)]
        if len(tables) != 1:
            raise B.Failure('list_settings_unavailable', f'The standard {section} section is missing or ambiguous.')
        table = tables[0]
        prefix = table['name'][:-len(suffix)]
        self.call('activate', self.one(prefix))
        self.refresh()
        return self.one(table['name']), prefix

    def columns(self, table, available=False):
        suffixes = ({'field': 'Заголовок'} if available else
                    {'field': 'ЛевоеЗначение', 'comparison': 'ВидСравнения', 'value': 'ПравоеЗначение',
                     'enabled': 'Использование', 'group_type': 'ТипГруппы', 'caption': 'Представление'}
                    if table['name'].endswith('Отбор') else
                    {'field': 'Поле', 'direction': 'ТипУпорядочивания', 'enabled': 'Использование'})
        result = {k: self.one(table['name'] + suffix) for k, suffix in suffixes.items()}
        if not available and table['name'].endswith('Отбор'):
            dates = [o for o in self.objects if o.get('name') == table['name'] + 'Дата'
                     and o.get('class') == 'EditField' and self.S._table_owner(o['key']) == table['key']]
            if len(dates) == 1 and dates[0].get('handle') and dates[0].get('title') and dates[0]['title'] not in {v.get('title') for v in result.values()}:
                result['date'] = dates[0]
        return result

    def current(self, table, columns):
        result = {}
        for name, col in columns.items():
            if name == 'date':
                continue
            value = self.S._obs_cell(self.c, table['key'], table['handle'], col['name'])
            if value is None:
                raise B.Failure('list_settings_unreadable', 'A settings cell could not be read.')
            result[name] = value
        if 'group_type' in columns and table['name'].endswith('Отбор'):
            import _selection_proof as P
            self._date_raw = None
            col = columns.get('date')
            result['date'] = None
            if col is not None:
                rows = P.collection(self.S, self.c, table, exact_receiver=True)
                if len(rows) != 1 or any(rows[0].get(columns[n]['title']) != v for n, v in result.items() if n != 'date'):
                    raise B.Failure('list_settings_changed', 'The current filter row and native selection disagree.')
                self._date_raw = rows[0].get(col['title'])
                result['date'] = Dates.read_date_cell(self.S, self.c, table, col, self._date_raw)
        return result

    def rows(self, table, available=False):
        # SelectAllRows determines the count, not the ordering. Walk exactly that
        # many rows; identical neighbouring conditions are distinct entries.
        columns = self.columns(table, available)
        # An empty standard sorting table reports one blank selected row on
        # 8.3.27; searching that synthetic row while clearing selection can hang.
        self.call('goto_first_row', table)
        if available or not table['name'].endswith('Отбор'):
            try:
                empty = self.current(table, {'field': columns['field']})['field'] == ''
            except self.S.tc1c.OperationError as exc:
                if exc.code != 'invalid_element_state': raise
                # GetCellText refuses an empty standard table. Confirm that the
                # selection has no populated row without issuing a row search.
                self.call('select_all_rows', table)
                selected = self.call('get_selected_rows', table)
                if 'rows' not in selected or any(any(row.values()) for row in selected['rows']): raise
                self.call('goto_first_row', table)
                empty = True
            if empty:
                return []
        read = self.call('read_rows', table, max_rows=self.limit)
        count = read.get('row_count')
        if type(count) is not int or read.get('truncated') or count > self.limit:
            raise B.Failure('list_settings_limit', f'The settings exceed max_rows={self.limit}.')
        result, witnesses = [], []
        if count:
            self.call('goto_first_row', table)
            for i in range(count):
                if i: self.call('goto_next_row', table)
                row = self.current(table, columns)
                result.append(row)
                witnesses.append(dict(row, date=self._date_raw) if 'date' in row else row)
        # Compare against the independent selection read, so missed navigation,
        # reordered rows and external edits cannot silently change the row set.
        expected = [{name: r[col['title']] for name, col in columns.items() if name != 'date'} for r in read['rows']]
        if 'group_type' in columns:
            col = columns.get('date')
            for row, raw in zip(expected, read['rows']):
                row['date'] = raw.get(col['title']) if col else None
        if fingerprint(witnesses) != fingerprint(expected):
            raise B.Failure('list_settings_changed', 'The settings changed while being read.')
        return result

    def read_section(self, section):
        table, _ = self.section(section)
        if section == 'filters':
            self.call('goto_first_row', table)
            self.call('expand', table, subordinates=True)
        return self.rows(table)

    def fields(self, section):
        _, prefix = self.section(section)
        table = self.one(prefix + 'ДоступныеПоляТаблица')
        return self.rows(table, available=True)

    def locate(self, table, wanted, available=False):
        rows = self.rows(table, available)
        indexes = [i for i, r in enumerate(rows) if r == wanted]
        if len(indexes) != 1:
            raise B.Failure('ambiguous_settings_row', 'The settings row is missing or ambiguous.')
        self.call('goto_first_row', table)
        for _ in range(indexes[0]): self.call('goto_next_row', table)
        if self.current(table, self.columns(table, available)) != wanted:
            raise B.Failure('list_settings_changed', 'The requested row is no longer current.')

    def clear(self, section):
        table, _ = self.section(section)
        rows = self.read_section(section)
        # The filter tree's first row is its non-removable root, not a condition.
        root_count = 1 if section == 'filters' else 0
        if root_count and (not rows or rows[0]['field'] or rows[0]['comparison']):
            raise B.Failure('list_settings_unreadable', 'The filter tree root could not be identified.')
        while len(rows) > root_count:
            self.call('goto_first_row', table)
            if root_count: self.call('goto_next_row', table)
            self.changes_started = True
            self.call('delete_rows', table, scope='current')
            self.refresh()
            new = self.read_section(section)
            if len(new) >= len(rows):
                raise B.Failure('list_settings_delete_failed', 'The settings row was not removed.')
            rows = new

    def set_text(self, table, column, text):
        self.changes_started = True
        result = self.call('set_row_values', table, cells=[{'column': column['name'], 'text': text}])
        if result.get('final_verified') is not True:
            raise B.Failure('list_settings_value_unconfirmed', 'The entered value was not confirmed.', details={'cause': result})
        self.refresh()

    def begin_edit(self, table):
        mark = self.S._native_composite_begin(self.c, 'list_settings_change_row')
        result = {}
        try:
            result = self.call('change_row', table)
        except Exception as exc:
            result.update(ok=False, **B.error(exc))
            raise
        finally:
            B.finish_record(self.S, self.c, mark, 'list_settings_change_row', result)
        require(result)

    def set_choice(self, table, column, text):
        variants=(text,) if isinstance(text,str) else tuple(text)
        if self.current(table, {'value': column})['value'] in variants:
            return
        self.call('activate', column)
        current = self.call('get_current_item', table)
        if not any(o.get('key') == column['key'] for o in current.get('item', [])):
            raise B.Failure('list_settings_changed', 'The requested settings column did not become current.')
        mode = self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(table))
        if mode is False: self.begin_edit(table)
        elif mode is not True:
            raise B.Failure('list_settings_unreadable', 'The settings row edit mode is unknown.')
        self.call('open_drop_list', column)
        choices = self.call('get_choice_list', column).get('presentations', [])
        indexes = [i for i, value in enumerate(choices) if value in variants]
        if len(indexes) != 1:
            self.call('close_drop_list', column)
            raise B.Failure('list_settings_choice_unavailable', 'The field does not offer ' + ' or '.join(variants) + '.',
                            details={'available_choices': choices})
        # InputText("Больше") also matches "Больше или равно" and can leave the
        # row in edit mode. Choose the exact item of the freshly opened list.
        self.call('choose_from_drop_list', column, value=indexes[0])
        if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(table)) is True:
            self.call('end_edit_row', table)
        self.refresh()
        if (self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(table)) is not False
                or self.current(table, {'value': column})['value'] != choices[indexes[0]]):
            raise B.Failure('list_settings_value_unconfirmed', 'The chosen value was not confirmed.')

    def add(self, section, entry):
        table, prefix = self.section(section)
        before = self.read_section(section)
        available = self.one(prefix + 'ДоступныеПоляТаблица')
        self.locate(available, {'field': entry.field}, available=True)
        # Put new filters at the root, not inside whichever group was last read.
        if section == 'filters': self.call('goto_first_row', table)
        self.changes_started = True
        self.call('click', self.one(prefix + 'ДоступныеПоляВыбрать'))
        table, _ = self.section(section)
        after = self.read_section(section)
        added = fingerprint(after) - fingerprint(before)
        if len(after) != len(before) + 1 or sum(added.values()) != 1 or fingerprint(before) - fingerprint(after):
            raise B.Failure('list_settings_add_failed', 'Adding the field did not create exactly one settings row.')
        new = dict(next(iter(added)))
        self.locate(table, new)
        columns = self.columns(table)
        if new['field'] != entry.field:
            raise B.Failure('list_settings_changed', 'Another field was added to the settings.')
        if section == 'filters':
            self.set_choice(table, columns['comparison'], COMPARISONS[entry.comparison])
            if entry.comparison not in ('filled', 'not_filled'):
                self.set_text(table, columns['value'], entry.value)
        else:
            direction = (('По возрастанию', 'Ascending') if entry.direction == 'asc' else ('По убыванию', 'Descending'))
            self.set_choice(table, columns['direction'], direction)
        enabled = columns['enabled']
        self.call('activate', enabled)
        require(B.apply_checkbox(self.S, self.c, dict(enabled, checked=entry.enabled)))
        if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **address(table)) is True:
            self.call('end_edit_row', table)
        row = self.current(table, columns)
        if B.checkbox_state(row['enabled']) != entry.enabled:
            raise B.Failure('list_settings_value_unconfirmed', 'The enabled state was not confirmed.')
        self.completed.append(dict(section=section, index=sum(x['section'] == section for x in self.completed), row=row))

    def close(self, apply):
        self.stage = 'apply' if apply else 'close'
        self.refresh()
        name = 'ФормаЗакончитьРедактирование' if apply else 'ФормаОтменитьРедактирование'
        self.call('click', self.one(name))
        if self.exists(self.form):
            raise B.Failure('list_settings_still_open', 'The settings form is still open. Check its messages.')
        self.c._list_settings_editor = None
        self.form = None


def run(S, c, key, handle, action, *, filters=None, orders=None, replace=False,
        section='filters', max_rows=500, timeout=180):
    result = dict(ok=False, target=key)
    try:
        if type(max_rows) is not int or not 1 <= max_rows <= 10000:
            raise B.Failure('invalid_row_limit', 'max_rows must be an integer from 1 to 10000.')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise B.Failure('invalid_timeout', 'timeout must be greater than 0 and at most 3600 seconds.')
        if section not in ('filters', 'orders') or type(replace) is not bool:
            raise B.Failure('invalid_list_settings', 'Use section=filters/orders and a boolean replace.')
        filters = TypeAdapter(Filters).validate_python(filters) if filters is not None else None
        orders = TypeAdapter(Orders).validate_python(orders) if orders is not None else None
        if action == 'set' and filters is None and orders is None:
            raise B.Failure('invalid_list_settings', 'Supply filters or orders; an empty array with replace=true clears that section.')
        if filters and any(f.comparison in ('filled', 'not_filled') and f.value for f in filters):
            raise B.Failure('invalid_list_settings', 'filled and not_filled do not take a value.')
    except (B.Failure, ValidationError) as exc:
        return dict(result, **(B.error(exc) if isinstance(exc, B.Failure) else
                              dict(code='invalid_list_settings', error=str(exc))))
    editor = Editor(S, c, key, handle, max_rows)
    deadline = getattr(c, '_io_deadline', None)
    c._io_deadline = min(deadline if deadline is not None else float('inf'), time.monotonic() + timeout)
    try:
        editor.open()
        editor.stage = 'read'
        if action == 'fields':
            result.update(section=section, fields=editor.fields(section), scope='visible_available_fields')
        elif action == 'get':
            result.update(filters=editor.read_section('filters'), orders=editor.read_section('orders'),
                          filter_layout='expanded_tree_rows')
        else:
            # Resolve every requested field before the first modification.
            for name, entries in (('filters', filters), ('orders', orders)):
                if entries:
                    fields = Counter(r['field'] for r in editor.fields(name))
                    for entry in entries:
                        if fields[entry.field] != 1:
                            raise B.Failure('list_settings_field_unavailable',
                                            f'The available field is missing or ambiguous: {entry.field}.')
            for name, entries in (('filters', filters), ('orders', orders)):
                if entries is None: continue
                editor.stage = name
                if replace: editor.clear(name)
                for entry in entries: editor.add(name, entry)
            result.update(filters=editor.read_section('filters'), orders=editor.read_section('orders'),
                          filter_layout='expanded_tree_rows', completed=editor.completed)
        if action == 'set' or editor.opened:
            editor.close(apply=action == 'set')
        return dict(result, ok=True, settings_open=editor.form is not None,
                    **({'applied': True} if action == 'set' else {}))
    except Exception as exc:
        error = (dict(code='list_settings_timeout', error='Timed out while working with list settings. Inspect the remaining settings before retrying.')
                 if isinstance(exc, TimeoutError) else B.error(exc))
        return dict(result, **error, stage=editor.stage, settings_open=editor.form is not None,
                    changes_started=editor.changes_started, completed=editor.completed,
                    **({'applied': None if editor.changes_started or editor.stage == 'apply' else False} if action == 'set' else {}))
    finally:
        c._io_deadline = deadline
        # Reading the settings can evict the source table from a small registry.
        # Keep its original handle so the returned ref still checks identity.
        S._refs.for_client(c).remember(key, handle)
