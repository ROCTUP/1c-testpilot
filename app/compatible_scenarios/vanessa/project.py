"""Project selection, exported features and file dependencies for Vanessa runs."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
import json
import re

from ..errors import Failure
from . import syntax
from .catalog import phrase


_JSON_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|,(?=\s*[]}])')
_EXCLUDED = ('ignore', 'игнорировать')
_PROJECT_KEYS = {
    'РабочийКаталог': 'workspaceRoot', 'КаталогПроекта': 'workspaceRoot', 'КаталогФич': 'path',
    'КаталогиБиблиотек': 'librarycatalogs', 'Библиотеки': 'librarycatalogs',
    'СписокТеговИсключение': 'ignoretags', 'ТегиИсключение': 'ignoretags',
    'СписокТеговОтбор': 'filtertags', 'ТегиОтбор': 'filtertags',
    'СписокСценариевДляВыполнения': 'scenariofilter', 'ИменаСценариевДляВыполнения': 'scenariofilter',
    'СписокФичДляВыполнения': 'FeaturesToRun',
    'ДанныеКлиентовТестирования': 'TestClients', 'ГлобальныеПеременные': 'GlobalVars',
}


def _json_text(source):
    return _JSON_TOKEN.sub(lambda m: m[0] if m[0].startswith('"') else '', source)


def setting(settings, *names, default=None):
    mapping = {str(k).casefold(): v for k, v in settings.items()}
    return next((mapping[n.casefold()] for n in names if n.casefold() in mapping), default)


def enabled(settings, *names):
    value = setting(settings, *names)
    return value is True or isinstance(value, str) and value.strip().casefold() in ('true', 'истина', 'yes', 'да', '1')


def _values(value):
    if isinstance(value, str):
        return [v.strip() for v in re.split(r'[,;\n]', value) if v.strip()]
    if isinstance(value, (tuple, list)):
        return [v for v in value if isinstance(v, str) and v.strip()]
    return []


def _name_matches(text, pattern):
    return fnmatchcase(text.casefold(), pattern.casefold())


def _document_filter(rule, tags):
    """Evaluate tag expressions and the legacy comma-separated OR form."""
    if isinstance(rule, list):
        return any(_document_filter(r, tags) for r in rule)
    if not isinstance(rule, str) or not rule.strip():
        return False
    tokens = re.findall(r'\(|\)|,|[^\s(),]+', rule.casefold())
    position = 0

    def expression(level=0):
        nonlocal position
        if position == len(tokens):
            raise ValueError('incomplete tag filter')
        token = tokens[position]
        position += 1
        if token in ('not', 'не'):
            value = not expression(3)
        elif token == '(':
            value = expression()
            if position == len(tokens) or tokens[position] != ')':
                raise ValueError('unclosed tag filter group')
            position += 1
        else:
            value = any(_name_matches(tag.lstrip('@'), token.lstrip('@')) for tag in tags)
        operations = {'and': 2, 'и': 2, 'or': 1, 'или': 1, ',': 1}
        while position < len(tokens) and tokens[position] != ')':
            operator = tokens[position]
            weight = operations.get(operator)
            if weight is not None and weight <= level:
                break
            if weight is not None:
                position += 1
            other = expression(weight or 1)
            value = value and other if weight == 2 else value or other
        return value

    matched = expression()
    if position != len(tokens):
        raise ValueError('unexpected tag filter token')
    return matched


@dataclass(frozen=True)
class Case:
    feature: syntax.Feature
    scenario: syntax.Scenario
    steps: tuple
    tags: tuple
    example_line: int | None = None


class Project:
    def __init__(self, path, roots=None, settings_path=None, *, deadline):
        self.deadline = deadline
        self.inputs = path if isinstance(path, list) else [path]
        if not self.inputs or any(not isinstance(p, (str, Path)) or not str(p).strip() for p in self.inputs):
            raise Failure('invalid_scenario_path', 'Provide a .feature file, directory or list of files.')
        self.inputs = tuple(Path(p).expanduser().resolve() for p in self.inputs)
        supplied = Path(settings_path).expanduser().resolve() if settings_path is not None else None
        self.settings_file = supplied
        self.settings = self._settings(supplied)
        base = supplied.parent if supplied else self.inputs[0].parent if self.inputs[0].is_file() else self.inputs[0]
        workspace = setting(self.settings, 'workspaceRoot', 'КаталогПроекта', default='')
        if not isinstance(workspace, str):
            raise Failure('invalid_settings', 'The project directory must be text.', path=supplied)
        self.root = (base / workspace).resolve()
        if roots is not None and (not isinstance(roots, (list, tuple)) or any(not isinstance(r, (str, Path)) for r in roots)):
            raise Failure('invalid_scenario_path', 'roots must contain directory paths.')
        explicit = [Path(p).expanduser().resolve() for p in (roots or ())]
        self.input_roots = tuple(p if p.is_dir() else p.parent for p in self.inputs)
        libraries = setting(self.settings, 'librarycatalogs', 'libraries', default=[])
        if isinstance(libraries, list):
            libraries = [setting(item, 'Каталог', 'Path', 'Library', default='') if isinstance(item, dict) else item
                         for item in libraries]
        extra = [self.resource_name(p, self.root) for p in _values(libraries)]
        self.roots = tuple(dict.fromkeys([*self.input_roots, self.root, *explicit, *extra]))
        self.recursive_roots = set(explicit + extra) | {p for p in self.inputs if p.is_dir()}
        if supplied is not None:
            self.recursive_roots.add(self.root)
        self.features = {}
        self.library_errors = []
        self.exports = {}
        self.shadowed = []
        self.inputs_resolved = self._inputs()

    @staticmethod
    def _settings(path):
        if path is None:
            return {}
        try:
            value = json.loads(_json_text(path.read_text(encoding='utf-8-sig')))
        except (ValueError, OSError) as exc:
            raise Failure('invalid_settings', f'Cannot read VAParams: {exc}', path=path) from exc
        if not isinstance(value, dict):
            raise Failure('invalid_settings', 'VAParams must contain a JSON object.', path=path)
        return {_PROJECT_KEYS.get(k, k): v for k, v in value.items()}

    def resource_name(self, name, directory):
        # Vanessa stores Windows separators in checked-in cross-platform projects.
        expanded = name.replace('$workspaceRoot$', str(self.root)).replace('$workspaceRoot', str(self.root))
        for variable in ('$КаталогПроекта$', '$ProjectPath$'):
            expanded = expanded.replace(variable, str(self.root))
        for variable in ('$КаталогФичи$', '$FeaturePath$'):
            expanded = expanded.replace(variable, str(directory))
        expanded = expanded.replace('$instrumentsRoot$', str(self.root)).replace('$instrumentsRoot', str(self.root))
        return (directory / expanded.replace('\\', '/')).resolve()

    def resource(self, name, caller, *, must_exist=True):
        directory = caller.parent if isinstance(caller, Path) else self.root
        candidates = tuple(dict.fromkeys(self.resource_name(name, p) for p in (directory, *self.roots)))
        permitted = [p for p in candidates if any(p.is_relative_to(r) for r in self.roots)]
        if not permitted:
            raise Failure('unsupported_dependency', 'The resource path resolves outside the scenario roots.', path=caller)
        if not must_exist:
            return permitted[0]
        result = next((p for p in permitted if p.is_file()), None)
        if result is None:
            raise Failure('dependency_unavailable', 'The scenario resource was not found.', path=caller, resource=name)
        return result

    def _feature_files(self, directory):
        for path in sorted(directory.rglob('*'), key=lambda p: p.as_posix().casefold()):
            self.deadline()
            if path.suffix.casefold() != '.feature' or not path.is_file():
                continue
            if not path.resolve().is_relative_to(directory):
                raise Failure('invalid_scenario_path', 'A feature resolves outside its directory.', path=path)
            yield path.resolve()

    def _inputs(self):
        paths = []
        ordered = setting(self.settings, 'FeaturesToRun', default=[])
        for source in self.inputs:
            if source.is_file() and source.suffix.casefold() == '.feature':
                paths.append((source, True))
                continue
            if not source.is_dir():
                raise Failure('invalid_scenario_path', 'A .feature file or directory was not found.', path=source)
            if ordered:
                for item in ordered if isinstance(ordered, list) else _values(ordered):
                    if isinstance(item, dict):
                        if setting(item, 'Use', 'Использовать', default=True) is False:
                            continue
                        item = setting(item, 'Path', 'Feature', 'Путь', 'ИмяФайла', default=None)
                    if isinstance(item, str):
                        feature_path = self._ordered_feature(source, item)
                        paths.append((feature_path, False))
            else:
                paths.extend((p, False) for p in self._feature_files(source))
        return tuple(dict.fromkeys(paths))

    def _ordered_feature(self, source, name):
        if not name.casefold().endswith('.feature'):
            name += '.feature'
        direct = self.resource(name, source / 'project.feature', must_exist=False)
        if direct.is_file():
            return direct
        if '/' not in name and '\\' not in name:
            matches = [path for path in self._feature_files(source) if path.name.casefold() == name.casefold()]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise Failure('ambiguous_feature', 'FeaturesToRun matches several feature files.',
                              path=source, candidates=matches)
        return self.resource(name, source / 'project.feature')

    def read(self, path):
        self.deadline()
        if path not in self.features:
            self.features[path] = syntax.read(path)
        return self.features[path]

    def _export(self, feature):
        if not feature.exported:
            return
        for scenario in feature.scenarios:
            marker, args = phrase(scenario.title)
            identity = marker, len(args)
            first = self.exports.get(identity)
            if first is None:
                self.exports[identity] = feature, scenario
            elif first[0].path != feature.path:
                self.shadowed.append((feature.path, scenario.line, scenario.title))

    def index(self):
        candidates = dict.fromkeys(p for p, _ in self.inputs_resolved)
        for root in self.roots:
            # A feature quoted as a library can also sit next to the explicit entry.
            if root.is_dir():
                paths = self._feature_files(root) if root in self.recursive_roots else (
                    p.resolve() for p in sorted(root.glob('*.feature'))
                    if p.is_file() and p.resolve().is_relative_to(root))
                for path in paths:
                    candidates.setdefault(path, None)
        for path in candidates:
            self.deadline()
            if path not in self.features:
                try:
                    with path.open(encoding='utf-8-sig') as source:
                        if not any(line.strip().casefold().startswith('@exportscenarios') for line in source):
                            continue
                except (OSError, UnicodeError) as exc:
                    raise Failure('invalid_feature', f'Cannot read library feature: {exc}', path=path) from exc
            try:
                self._export(self.read(path))
            except Failure as exc:
                if path in {source for source, _ in self.inputs_resolved}:
                    raise
                self.library_errors.append(exc.result)

    def nested(self, feature, text):
        marker, args = phrase(text)
        for scenario in feature.scenarios:
            name, params = phrase(scenario.title)
            if marker == name and len(args) == len(params):
                return feature, scenario, dict(zip(map(syntax.unquote, params), map(syntax.unquote, args)))
        exported = self.exports.get((marker, len(args)))
        if exported:
            other, scenario = exported
            _, params = phrase(scenario.title)
            return other, scenario, dict(zip(map(syntax.unquote, params), map(syntax.unquote, args)))
        return None

    def hooks(self, feature):
        candidates = [p / 'step_definitions' / (feature.path.stem + '.epf')
                      for p in (feature.path.parent, *self.roots)]
        return tuple(dict.fromkeys(p for p in candidates if p.is_file()))

    def _selected(self, feature, scenario, tags, explicit):
        include = setting(self.settings, 'filtertags', 'IncludeTags')
        exclude = setting(self.settings, 'ignoretags', 'ExcludeTags')
        names = _values(setting(self.settings, 'scenariofilter', 'ИменаСценариевДляВыполнения'))
        if names and not any(_name_matches(scenario.title, name) for name in names):
            return False
        if _document_filter(exclude, tags) or include and not _document_filter(include, tags):
            return False
        active = tags if not explicit else tuple(t for t in tags if t not in feature.tags)
        return not any(t.lstrip('@').casefold() in _EXCLUDED for t in active)

    def cases(self):
        mode = enabled(self.settings, 'UseExternalGherkinParser', 'ИспользоватьПарсерGherkinВместоВстроенного',
                       'ИспользоватьВнешнийПарсерGherkin')
        for path, explicit in self.inputs_resolved:
            feature = self.read(path)
            if feature.exported and not explicit:
                continue
            for scenario in feature.scenarios:
                tags = feature.tags + scenario.tags
                steps = scenario.background + scenario.steps
                if not scenario.outline:
                    if self._selected(feature, scenario, tags, explicit):
                        yield Case(feature, scenario, steps, tags)
                    continue
                for example in scenario.examples:
                    if not example.rows:
                        continue
                    _, names = example.rows[0]
                    example_tags = tags + example.tags
                    if not self._selected(feature, scenario, example_tags, explicit):
                        continue
                    for line, row in example.rows[1:]:
                        if len(row) != len(names) or len(set(names)) != len(names):
                            raise Failure('invalid_feature', 'Example values must match unique column names.',
                                          path=path, line=line)
                        yield Case(feature, scenario, syntax.expand_steps(steps, dict(zip(names, row)), line,
                                                                          builtin=not mode), example_tags, line)
