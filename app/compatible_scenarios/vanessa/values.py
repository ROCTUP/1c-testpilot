"""Vanessa scenario variables and the pure subset of embedded BSL."""
from datetime import datetime
from decimal import Decimal
import re
from types import SimpleNamespace

from ..errors import Failure
from ..shared.bsl import builtins, dates, formatting, language as BSL, strings
from . import syntax


_VARIABLE = re.compile(r'\$([^$\n]+)\$')
_NAMES = {
    'trimall': 'trim', 'сокрлп': 'trim', 'нрег': 'lower', 'врег': 'upper',
    'строка': 'string', 'число': 'number', 'булево': 'boolean', 'значениезаполнено': 'valueisfilled',
    'текущаядата': 'currentdate', 'дата': 'date', 'год': 'year', 'месяц': 'month', 'день': 'day',
    'час': 'hour', 'минута': 'minute', 'секунда': 'second', 'началодня': 'begofday', 'конецдня': 'endofday',
    'добавитьмесяц': 'addmonth', 'началомесяца': 'begofmonth', 'конецмесяца': 'endofmonth',
    'началогода': 'begofyear', 'конецгода': 'endofyear', 'началонедели': 'begofweek',
    'началоквартала': 'begofquarter', 'конецквартала': 'endofquarter', 'конецнедели': 'endofweek',
    'деньнедели': 'weekday', 'деньгода': 'dayofyear', 'формат': 'format', 'нстр': 'nstr',
    'найти': 'find', 'стрнайти': 'strfind', 'стрзаменить': 'strreplace', 'стрразделить': 'strsplit',
    'стрсоединить': 'strconcat', 'стрдлина': 'strlen', 'лев': 'left', 'прав': 'right', 'сред': 'mid',
    'символ': 'char', 'кодсимвола': 'charcode', 'сокрл': 'triml', 'сокрп': 'trimr',
    'стрначинаетсяс': 'strstartswith', 'стрзаканчиваетсяна': 'strendswith',
    'стрчислострок': 'strlinecount', 'стрполучитьстроку': 'strgetline', 'окр': 'round', 'мин': 'min', 'макс': 'max',
}
_DATES = frozenset('date currentdate year month day hour minute second begofday endofday addmonth begofmonth endofmonth '
                   'begofyear endofyear begofquarter endofquarter begofweek endofweek weekday dayofyear'.split())
_STRINGS = frozenset('find strfind strreplace strsplit strconcat strlen left right mid char charcode triml trimr '
                     'strstartswith strendswith strlinecount strgetline'.split())


def text(value):
    if isinstance(value, datetime):
        return value.strftime('%d.%m.%Y %H:%M:%S')
    if isinstance(value, Decimal):
        return format(value, 'f')
    if type(value) in (int, float):
        return format(Decimal(str(value)), 'f')
    return BSL.string(value)


class Scope:
    def __init__(self, initial, project, message=None):
        self.project = project
        self.message = message
        self.global_values = BSL.value_in(initial)
        self.local = BSL.Structure()
        self.fixtures = BSL.Structure()
        self.fixture_definitions = set()
        self.feature_values = BSL.Structure()
        self.feature = None
        self.depth = 0
        self.constants = builtins.constants()

    def use(self, feature, tags=()):
        self.feature = feature
        self.feature_values = self._from_feature(feature, ())
        self.local['ТегиСценария'] = list(tags)
        self.local['КаталогФичи'] = str(feature.path.parent)
        self.local['workspaceRoot'] = str(self.project.root)

    def _from_feature(self, feature, lineage):
        if feature.path in lineage:
            raise Failure('cyclic_dependency', 'Cyclic variable import.', path=feature.path)
        values = BSL.Structure()
        rows = []
        group = ''

        def finish():
            if not rows:
                return
            names, *body = rows
            if any(len(row) != len(names) for row in body):
                raise Failure('invalid_feature', 'Variable table rows must match the header.', path=feature.path)
            table = BSL.Structure({row[0]: BSL.Structure(dict(zip(names, row))) for row in body})
            if group:
                values[group] = table
            else:
                values.update(table)
            rows.clear()

        for kind, line, _, name, value in feature.variables:
            self.project.deadline()
            if kind == 'row':
                rows.append(value)
                continue
            finish()
            if kind == 'table':
                group = name
            elif kind == 'import':
                path = self.project.resource(value, feature.path)
                values.update(self._from_feature(self.project.read(path), (*lineage, feature.path)))
                group = ''
            elif kind == 'value':
                cursor = values
                *parent, end = name.split('.')
                for key in parent:
                    ref = cursor.get(key)
                    if ref is None:
                        ref = BSL.Structure()
                        cursor[key] = ref
                    if not isinstance(ref, BSL.Structure):
                        raise Failure('invalid_feature', 'Variable declaration conflicts with a value.',
                                      path=feature.path, line=line)
                    cursor = ref
                cursor[end] = self.scalar(syntax.unquote(value))
                group = ''
        finish()
        return values

    @staticmethod
    def scalar(value):
        lowered = value.casefold()
        if lowered in ('истина', 'true'):
            return True
        if lowered in ('ложь', 'false'):
            return False
        if lowered in ('неопределено', 'undefined'):
            return None
        if lowered == 'null':
            return BSL.NULL
        if re.fullmatch(r'[-+]?\d+(?:[.,]\d+)?', value):
            return Decimal(value.replace(',', '.'))
        return value

    def lookup(self, name):
        name = name.strip('$')
        root, *path = name.split('.')
        for collection in (self.local, self.global_values, self.feature_values, self.fixtures):
            if collection.actual(root) in collection:
                value = collection[root]
                for part in path:
                    if not isinstance(value, BSL.Structure) or value.actual(part) not in value:
                        return False, None
                    value = value[part]
                return True, value
        if not path:
            if root.casefold() in ('каталогпроекта', 'projectpath'):
                return True, str(self.project.root)
            if root.casefold() == 'featurepath' and self.feature is not None:
                return True, str(self.feature.path.parent)
        return False, None

    def required(self, name):
        found, value = self.lookup(name)
        if not found:
            raise Failure('scenario_variable_missing', f'Variable {name!r} is not defined.')
        return value

    def argument(self, value):
        value = syntax.unquote(value)
        if match := _VARIABLE.fullmatch(value):
            result = self.required(match[1])
            return self.argument(result) if isinstance(result, str) and result.startswith('{!') else result
        if value.startswith('{') and value.endswith('}'):
            return self.evaluate(value[2 if value.startswith('{!') else 1:-1])
        return _VARIABLE.sub(lambda m: text(self.required(m[1])), value)

    def typed_argument(self, argument):
        value = self.argument(argument)
        if isinstance(value, str) and value == argument:
            return self.scalar(value)
        return value

    def evaluate(self, source, *, statements=False):
        program = SimpleNamespace(path=self.feature.path if self.feature else '<vanessa>', functions={})
        parser = BSL.Parser(source, program.path)
        vm = BSL.VM(self, program)
        try:
            if statements:
                nodes, program.functions = parser.parse()
                return vm.run(nodes)
            node = parser.expr()
            parser.accept(';')
            if parser.peek():
                parser.fail('Unexpected text after the expression.')
            return vm.expr(node)
        except BSL.Failure:
            raise
        except (ValueError, KeyError, TypeError, ArithmeticError, IndexError) as exc:
            raise Failure('invalid_expression', str(exc)) from exc

    def tick(self, *args):
        self.project.deadline()

    after_statement = tick

    def initial_locals(self, parameter):
        return dict(контекст=self.local, context=self.local,
                    контекстсохраняемый=self.global_values, persistentcontext=self.global_values)

    def resolve_global(self, name):
        if name in self.constants:
            return True, self.constants[name]
        return self.lookup(name)

    def assign_global(self, name, value):
        if self.local.actual(name) in self.local:
            self.local[name] = value
            return True
        return False

    @staticmethod
    def value_changed(value):
        pass

    @staticmethod
    def inherit_locals(source, target):
        target.update({k: v for k, v in source.items() if k in ('контекст', 'контекстсохраняемый',
                                                              'context', 'persistentcontext')})

    @staticmethod
    def attribute(obj, name):
        raise Failure('unsupported_expression', f'The expression property {name!r} is unavailable.')

    @staticmethod
    def method(obj, name, args):
        raise Failure('unsupported_expression', f'The expression method {name!r} is unavailable.')

    def scenario_language(self):
        return self.feature.language if self.feature is not None else 'ru'

    system_language = scenario_language

    def language_context(self):
        lang = self.scenario_language()
        return lang, 'ru_RU' if lang == 'ru' else 'en_US'

    def number_separators(self):
        return dict(Fractions=',', Groups='\u00a0') if self.scenario_language() == 'ru' else dict(Fractions='.', Groups=',')

    def call(self, name, args, vm):
        name = _NAMES.get(name, name)
        if name in ('сообщить', 'message') and self.message is not None:
            if not 1 <= len(args) <= 2:
                raise Failure('invalid_expression', 'Message requires a text argument and an optional status.')
            self.message(text(args[0]))
            return None
        if name == 'string':
            return text(args[0])
        if name == 'number':
            return builtins.number(args[0])
        if name == 'boolean':
            return BSL.boolean(args[0])
        if name == 'valueisfilled':
            return builtins.filled(args[0])
        if name in ('trim', 'lower', 'upper'):
            return {'trim': str.strip, 'lower': str.lower, 'upper': str.upper}[name](text(args[0]))
        if name in ('round', 'min', 'max'):
            return builtins.numeric(name, args)
        if name in _DATES:
            return dates.date_function(name, args)
        if name in _STRINGS:
            return strings.call(name, args, text, lambda: self.tick())
        if name in ('format', 'nstr'):
            return formatting.call(self, name, args)
        raise Failure('unsupported_expression', f'BSL function {name!r} requires an unavailable context.')
