"""Read Vanessa features while retaining the original locations of executable nodes."""
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path
import re

from ..errors import Failure


_DIALECTS = {
    'ru': (
        'Функционал|Функциональность|Функция|Правило', 'Контекст',
        'Сценарий|Пример', 'Структура сценария', 'Примеры',
        'Дано|Допустим|Пусть|Когда|Если|То|Тогда|Затем|И|К тому же|Также|Но|А',
    ),
    'en': (
        'Feature|Functionality|Business Need|Ability|Rule', 'Background',
        'Scenario|Example', 'Scenario Outline|Scenario Template', 'Examples|Scenarios',
        'Given|When|Then|And|But|If',
    ),
    'uk': (
        'Функціонал|Функціональність|Функція|Правило', 'Передумова|Контекст',
        'Сценарій|Приклад', 'Структура сценарію', 'Приклади',
        'Припустимо|Дано|Нехай|Якщо|Коли|Тоді|То|І|Але|А|Та',
    ),
    'ro': (
        'Functionalitate|Funcționalitate|Funcţionalitate|Regula|Regulă', 'Context',
        'Scenariu|Exemplu', 'Structura scenariu|Structură scenariu', 'Exemple',
        'Date fiind|Dat fiind|Dati fiind|Daţi fiind|Dacă|Cand|Când|Atunci|Si|Şi|Și|Dar',
    ),
}
_HEADER_TYPES = ('feature', 'background', 'scenario', 'outline', 'examples')
_STEPS = frozenset(x.casefold() for row in _DIALECTS.values() for x in row[-1].split('|'))
_CONDITION = {'если': 'if', 'if': 'if', 'якщо': 'if', 'dacă': 'if'}
_CONTROL = {
    'иначе': 'else', 'иначеесли': 'elseif', 'else': 'else', 'elseif': 'elseif',
    'попытка': 'try', 'try': 'try', 'исключение': 'except', 'except': 'except',
}
_LOOP_PREFIXES = ('для кажд', 'для числ', 'для всех ', 'пока ', 'for each ', 'while ', 'в течение ')
_DECL = re.compile(r'^([^\W\d]\w*(?:\.[^\W\d]\w*)*)\s*=\s*(.*)$')
_TAG = re.compile(r'@(?:[^\s("\\]+|\("(?:\\.|[^"])*"\))+')
_CASE_VALUE = re.compile(r'"(?:\\.|[^"\\])*"|<([^<>]+)>')
_DOC_MARKS = ('"""', chr(96) * 3)
_MASK_LITERALS = {'?': '[?]', '[': '[[]', ']': '[]]'}


def matches_mask(text, mask, *, same_spaces=False):
    """Vanessa treats the asterisk as a wildcard and other characters as literals."""
    if same_spaces:
        text, mask = text.replace('\xa0', ' '), mask.replace('\xa0', ' ')
    return fnmatchcase(text, ''.join(_MASK_LITERALS.get(char, char) for char in mask))


@dataclass(frozen=True)
class Step:
    path: Path
    line: int
    indent: int
    text: str
    keyword: str = ''
    kind: str = 'action'
    table: tuple[tuple[str, ...], ...] = ()
    table_breaks: tuple[int, ...] = ()
    docs: tuple[str, ...] = ()
    children: tuple = ()
    example_line: int | None = None

    @property
    def doc(self):
        return self.docs[0] if self.docs else None

    def at(self):
        return {'path': str(self.path), 'line': self.line,
                **({'example_line': self.example_line} if self.example_line is not None else {})}


@dataclass
class Examples:
    line: int
    tags: tuple
    rows: list = field(default_factory=list)


@dataclass
class Scenario:
    title: str
    line: int
    tags: tuple
    background: list
    outline: bool = False
    steps: list = field(default_factory=list)
    examples: list = field(default_factory=list)


@dataclass
class Feature:
    path: Path
    title: str
    language: str
    tags: tuple
    digest: str
    scenarios: list
    variables: list

    @property
    def exported(self):
        return any(tag.casefold() == '@exportscenarios' for tag in self.tags)


def unquote(text):
    """Keep 1C paths and the contents of quoted arguments distinct from syntax."""
    text = text.strip()
    if len(text) > 1 and text[0] == text[-1] and text[0] in ('"', "'"):
        delimiter = text[0]
        text = text[1:-1]
        return re.sub(r"""\\([\\'\"|])""", r'\1', text).replace(delimiter * 2, delimiter)
    return text


def table_cells(text):
    # Split on separators, retaining empty cells and escaped delimiters.
    if not text.startswith('|') or not text.endswith('|'):
        raise ValueError('A table row must start and end with |.')
    escape = {'n': '\n', '|': '|', '\\': '\\'}
    row, cell = [], []
    position = 1
    while position < len(text):
        char = text[position]
        if char == '\\' and position + 1 < len(text) and text[position + 1] in escape:
            cell.append(escape[text[position + 1]])
            position += 2
            continue
        if char == '|':
            row.append(unquote(''.join(cell)))
            cell.clear()
        else:
            cell.append(char)
        position += 1
    if cell:
        raise ValueError('A table row must end with an unescaped |.')
    return tuple(row)


def split_keyword(text):
    """Split only a complete keyword, preserving words such as 'Иначе'."""
    words = text.split(None, 3)
    for size in range(min(3, len(words) - 1), 0, -1):
        prefix = ' '.join(words[:size])
        if prefix.casefold() in _STEPS or prefix == '*':
            return prefix, text.split(None, size)[-1].strip()
    return '', text.strip()


def _step(path, line, indent, text):
    keyword, body = split_keyword(text)
    if not keyword and re.match(r'^Дано:\s+Имеется\s+метаданное\b', text, re.I):
        keyword, body = 'Дано', text.split(':', 1)[1].lstrip()
    lowered = body.strip(':').casefold()
    if not keyword and lowered.startswith(('я запускаю сеанс ', 'я устанавливаю соединение с сеансом ')):
        from .catalog import phrase
        signature, args = phrase(body, keyword=False)
        if (signature, len(args)) in {
            ('язапускаюсеанс1ссключомtestclient', 0),
            ('язапускаюсеанс1ссключомtestclientслогиномипаролем', 2),
            ('яустанавливаюсоединениессеансомtestclient', 0),
        }:
            keyword = 'И'
    if keyword.casefold() in _CONDITION:
        kind = 'if'
    elif lowered in _CONTROL:
        kind = _CONTROL[lowered]
        body = ''
    elif lowered.startswith(('иначеесли ', 'иначе если ', 'else if ', 'elseif ')):
        kind = 'elseif'
        body = re.sub(r'^(?:иначе\s*если|else\s*if)\s+', '', body, flags=re.I)
    elif lowered.startswith(_LOOP_PREFIXES) or re.fullmatch(r'я делаю .+ раз', lowered):
        kind = 'loop'
    else:
        kind = 'action' if keyword else 'group'
    if kind in ('if', 'elseif'):
        body = re.sub(r'\s+(?:тогда|то|then)\s*:?\s*$', '', body, flags=re.I)
    return Step(path, line, indent, body, keyword, kind)


def _tree(steps, active, *, groups=False):
    if not active:
        return tuple(steps)
    result, parents = [], []
    for step in steps:
        while parents and parents[-1][0].indent >= step.indent:
            parents.pop()
        slot = parents[-1][1] if parents else result
        children = []
        slot.append((step, children))
        parents.append((step, children))

    def freeze(items):
        return tuple(replace(step, children=freeze(children),
                             kind='group' if (groups or step.keyword == '*') and step.kind == 'action' else step.kind)
                     if children else step for step, children in items)

    return freeze(result)


def _read_doc(lines, index, marker, path):
    start = index + 1
    while index + 1 < len(lines):
        index += 1
        if lines[index].strip() == marker:
            content = lines[start:index]
            margin = min((len(s) - len(s.lstrip()) for s in content if s.strip()), default=0)
            return index, '\n'.join(s[margin:] for s in content)
    raise Failure('invalid_feature', 'Unterminated multiline text.', path=path, line=start)


def _header(text, dialect):
    label, colon, title = text.partition(':')
    if not colon:
        return None, ''
    label = label.strip().casefold()
    if label in ('переменные', 'variables', 'змінні'):
        return 'variables', title.strip()
    if label in ('rule', 'правило', 'regulă', 'regula'):
        return 'rule', title.strip()
    return next(((kind, title.strip()) for kind, choices in zip(_HEADER_TYPES, dialect)
                 if label in choices.casefold().split('|')), (None, ''))


def read(path):
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Failure('invalid_feature', f'Cannot read UTF-8 feature: {exc}', path=path) from exc
    return parse(raw, path)


def parse(raw, path):
    try:
        lines = raw.decode('utf-8-sig').splitlines()
    except UnicodeError as exc:
        raise Failure('invalid_feature', f'Cannot read UTF-8 feature: {exc}', path=path) from exc
    language = next((match[1].lower() for line in lines[:20]
                     if (match := re.match(r'\s*#\s*language\s*:\s*([\w-]+)', line, re.I))), 'ru')
    dialect = _DIALECTS.get(language)
    if dialect is None:
        raise Failure('unsupported_dialect', f'Unsupported feature dialect: {language}.', path=path)
    feature = None
    preamble = []
    tags, background, steps = [], [], None
    scenario = examples = None
    section = None
    index = -1
    last_table_line = 0
    while index + 1 < len(lines):
        index += 1
        line = index + 1
        raw_line = lines[index]
        line_text = raw_line.strip()
        if not line_text or line_text.startswith(('#', '//')):
            continue
        if line_text.startswith('@'):
            tags.extend(_TAG.findall(line_text))
            continue
        kind, title = _header(line_text, dialect)
        # A header without a language declaration follows the source's keyword.
        if feature is None and kind not in ('feature', 'variables') and not (kind is None and section == 'variables'):
            if language == 'ru' and _header(line_text, _DIALECTS['en'])[0] == 'feature':
                language, dialect = 'en', _DIALECTS['en']
                kind, title = _header(line_text, dialect)
            else:
                raise Failure('invalid_feature', 'Expected a Feature header.', path=path, line=line)
        if kind is not None:
            section = kind
            if kind == 'feature':
                if feature is not None:
                    raise Failure('invalid_feature', 'Only one Feature per file.', path=path, line=line)
                feature = Feature(path, title, language, tuple(tags), sha256(raw).hexdigest(), [], preamble)
            elif kind in ('scenario', 'outline'):
                scenario = Scenario(title, line, tuple(tags), list(background), kind == 'outline')
                feature.scenarios.append(scenario)
                steps, examples = scenario.steps, None
            elif kind == 'examples':
                if not scenario or not scenario.outline:
                    raise Failure('invalid_feature', 'Examples require a Scenario Outline.', path=path, line=line)
                examples = Examples(line, tuple(tags))
                scenario.examples.append(examples)
            elif kind == 'background':
                background = []
                steps, scenario = background, None
            elif kind == 'rule':
                background = list(background)
            if kind != 'variables' or feature is not None:
                tags.clear()
            continue
        indent = len(raw_line.expandtabs(4)) - len(raw_line.expandtabs(4).lstrip())
        if section == 'variables':
            variables = feature.variables if feature else preamble
            if declaration := _DECL.fullmatch(line_text):
                name, value = declaration.groups()
                if not value and index + 1 < len(lines) and lines[index + 1].strip()[:3] in _DOC_MARKS:
                    index, value = _read_doc(lines, index + 1, lines[index + 1].strip()[:3], path)
                variables.append(('value', line, indent, name, value))
            elif line_text.startswith('|'):
                variables.append(('row', line, indent, '', table_cells(line_text)))
            elif line_text.startswith('*'):
                variables.append(('table', line, indent, line_text[1:].strip(), None))
            elif re.match(r'^(?:импорт|import)\s', line_text, re.I):
                variables.append(('import', line, indent, '', unquote(line_text.split(None, 1)[1])))
            else:
                raise Failure('invalid_feature', 'Unexpected variable declaration.', path=path, line=line)
            continue
        if not line_text.startswith('|') and line_text[:3] in _DOC_MARKS:
            if not steps or section == 'examples':
                raise Failure('invalid_feature', 'Multiline text needs a step.', path=path, line=line)
            index, doc = _read_doc(lines, index, line_text[:3], path)
            steps[-1] = replace(steps[-1], docs=(*steps[-1].docs, doc))
        elif line_text.startswith('|'):
            try:
                row = table_cells(line_text)
            except ValueError as exc:
                raise Failure('invalid_feature', str(exc), path=path, line=line) from exc
            if section == 'examples':
                examples.rows.append((line, row))
            elif steps:
                previous = steps[-1]
                breaks = previous.table_breaks
                if previous.table and last_table_line + 1 != line:
                    breaks = (*breaks, len(previous.table))
                steps[-1] = replace(previous, table=(*previous.table, row), table_breaks=breaks)
                last_table_line = line
            else:
                raise Failure('invalid_feature', 'A table needs a step or an Examples section.', path=path, line=line)
        elif section in ('scenario', 'outline', 'background'):
            node = _step(path, line, indent, line_text)
            if node.kind != 'group' or steps or any(t.casefold() == '@tree' for t in feature.tags):
                steps.append(node)
        elif section == 'examples':
            raise Failure('invalid_feature', 'Expected an Examples table.', path=path, line=line)
    if feature is None:
        raise Failure('invalid_feature', 'Missing Feature header.', path=path, line=1)
    for scenario in feature.scenarios:
        groups = any(t.casefold() == '@tree' for t in feature.tags + scenario.tags)
        use_tree = groups or any(s.kind in ('if', 'try', 'loop') for s in scenario.steps + scenario.background)
        scenario.steps = _tree(scenario.steps, use_tree, groups=groups)
        scenario.background = _tree(scenario.background, use_tree, groups=groups)
    return feature


def table_dicts(table, *, step):
    if not table:
        raise Failure('invalid_step_arguments', 'The step needs a table.', **step.at())
    header = table[0]
    if len(set(header)) != len(header) or any(len(row) != len(header) for row in table):
        raise Failure('invalid_step_arguments', 'Table rows must match unique column names.', **step.at())
    return [dict(zip(header, row)) for row in table[1:]]


def substitute_example(text, params, *, builtin):
    if not builtin:
        return re.sub(r'<([^<>]+)>', lambda m: params.get(m[1], m[0]), text)
    return _CASE_VALUE.sub(lambda m: params.get(m[1], m[0]) if m[1] else m[0], text)


def expand_steps(steps, params, line, *, builtin=True):
    def expand(text):
        return substitute_example(text, params, builtin=builtin)

    return tuple(replace(step, text=expand(step.text), example_line=line,
                         table=tuple(tuple(expand(cell) for cell in row) for row in step.table),
                         docs=tuple(expand(doc) for doc in step.docs),
                         children=expand_steps(step.children, params, line, builtin=builtin))
                 for step in steps)


def nested_steps(scenario, call, parameters):
    steps = expand_steps(scenario.background + scenario.steps, parameters, call.example_line)
    if not call.docs and not call.table:
        return steps
    blocks = iter(call.docs)
    tables = iter(_table_blocks(call))

    def apply(arguments):
        result = []
        for node in arguments:
            docs = tuple(next(blocks, fallback) for fallback in node.docs)
            table = node.table
            breaks = node.table_breaks
            if call.table and table:
                supplied = (next(tables, (('',),)) for _ in range(1 + len(breaks)))
                sections = [keep if incoming == (('',),) else incoming
                            for keep, incoming in zip(_table_blocks(node), supplied)]
                table = tuple(row for section in sections for row in section)
                breaks = tuple(sum(len(section) for section in sections[:index]) for index in range(1, len(sections)))
            result.append(replace(node, docs=docs, table=table, table_breaks=breaks, children=apply(node.children)))
        return tuple(result)

    bound = apply(steps)
    if next(blocks, None) is not None or next(tables, None) is not None:
        raise Failure('invalid_step_arguments', 'The exported scenario has too few slots for the supplied blocks or tables.',
                      **call.at())
    return bound


def _table_blocks(step):
    if step.table:
        boundaries = (0, *step.table_breaks, len(step.table))
        yield from (step.table[start:end] for start, end in zip(boundaries, boundaries[1:]))
