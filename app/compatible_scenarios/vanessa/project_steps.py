"""Compatibility for the Vanessa project and report-file steps."""
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET

from ..errors import Failure
from ..shared.bsl.language import NULL, FixedArray, FixedMap, FixedStructure, Map, Structure, value_in
from . import syntax, values
from .file_steps import path, read_text
from .infobase_steps import _client
from .language_steps import save_to_variable
from .manager_steps import _type
from .process_steps import _arguments


def _project_path(run, step, name, *, kind=None):
    root = run.program.project.root
    return path(run, step, str(root / name.replace('\\', '/')), kind=kind)


def editor_version(run, entry, args, step):
    packages = json.loads(read_text(_project_path(run, step, 'lib/packages.json', kind='file')))
    source = read_text(_project_path(run, step, 'VanessaAutomation/Ext/ObjectModule.bsl', kind='file'))
    version = re.search(r'^\s*Функция\s+ВерсияРедактора\(\)[^\n]*\n\s*Возврат\s+"([^"]+)"',
                        source, re.I | re.M)
    declared = next((row.get('version') for row in packages if row.get('repo') == 'VAEditor'), None)
    return run.check(version is not None and declared and version[1] == declared,
                     'The editor version in the module differs from packages.json.')


_METHOD = re.compile(r'^(?:функция|процедура|function|procedure)\s+([^\W\d]\w*)\s*\(', re.I)
_LITERAL_OR_COMMENT = re.compile(r'"(?:""|[^"])*"|//[^\n]*')


def directives(run, entry, args, step, *, match_names=False):
    source = run.text(args[0]) if args else ''
    folder = _project_path(run, step, source or '.', kind='directory')
    methods = []
    checked = 0
    for file in folder.rglob('Module.bsl'):
        run.left()
        parts = tuple(p.casefold() for p in file.relative_to(folder).parts)
        if parts[-3:] != ('ext', 'form', 'module.bsl') or set(parts).intersection(('vendor', 'temp', '.git', 'fixtures')):
            continue
        checked += 1
        source = read_text(file)
        stripped = _LITERAL_OR_COMMENT.sub(lambda m: '\n' * m.group().count('\n'), source)
        previous = ''
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            match = _METHOD.match(line)
            if match and not previous.startswith('&'):
                methods.append(match[1])
            previous = line
    if not checked:
        raise Failure('target_not_found', 'No managed form modules were found.')
    expected = [name.strip() for name in run.text(args[1]).split(',') if name.strip()] if match_names else []
    return run.check(Counter(methods) == Counter(expected), 'The list of methods without directives differs.',
                     methods=methods, expected=expected)


_TEMP_FILES = ('СозданиеОдногоЭлементаСправочникаТовары.feature',
               'СозданиеНесколькихЭлементовСправочникаТовары.feature')


def clean_files(run, entry, args, step, *, operation, filename=None):
    if operation == 'epf':
        file = _project_path(run, step, 'features/Support/Instructions/Core/step_definitions/' + filename)
        file.unlink(missing_ok=True)
        run.set('ИмяEPF', str(file))
    elif operation == 'params':
        folder = _project_path(run, step, 'features/Support/Instructions/Temp')
        folder.mkdir(parents=True, exist_ok=True)
        for name in _TEMP_FILES:
            path(run, step, str(folder / name)).unlink(missing_ok=True)
    else:
        for name in run.scope.local.get('МассивСлужебныхФайловФичи', ()) or ():
            path(run, step, values.text(name)).unlink(missing_ok=True)
    return True


def generated_epf(run, entry, args, step):
    file = path(run, step, run.text(args[0]))
    return run.check(run.poll(20, file.is_file, interval=1), 'The generated external processing file did not appear.')


def report_files(run, entry, args, step, *, folder, extension, stored, first=False, list_files=False, insensitive=False):
    directory = path(run, step, values.text(run.scope.required(folder)), kind='directory')
    found = []
    matching = []
    needle = '.' + extension
    for file in directory.rglob('*'):
        run.left()
        if not file.is_file() or not file.resolve().is_relative_to(directory):
            continue
        name = str(file)
        found.append(name)
        if needle in (name.casefold() if insensitive else name):
            matching.append(name)
            if first:
                break
    if matching:
        run.set(stored, matching[-1])
    run.check(bool(matching) and len(matching) == int(run.value(args[0])), 'The number of report files differs.',
              actual_count=len(matching))
    if list_files:
        run.set('МасссивНайденныхФайлов', found)
    return True


def instruction_text(run, entry, args, step, *, present):
    local = run.scope.local
    directory = local.get('КаталогHTML', local.get('КаталогMarkdown'))
    if not directory:
        raise Failure('scenario_variable_missing', 'The instruction report directory has not been set.')
    filename, expected = (run.text(a) for a in args)
    file = path(run, step, str(Path(directory) / filename), kind='file')
    content = read_text(file)
    matched = expected in content if present else not any(expected in line for line in content.splitlines())
    return run.check(matched, 'The text in the instruction file differs.')


def read_cell(run, entry, args, step):
    import _mxl_document
    import _mxl_reader
    from _reference_common import Failure as DocumentFailure

    filename, cell, expected = (run.text(a) for a in args)
    file = path(run, step, filename, kind='file')
    region = {'area': cell} if re.fullmatch(r'R\d+C\d+(?::R\d+C\d+)?', cell, re.I) else {'area_name': cell}
    try:
        model = _mxl_document.read(file, deadline=run.sessions.deadline, sections=['cells'])
        page = model.page(**region, max_cells=1)
    except (_mxl_reader.Unsupported, _mxl_reader.Invalid, DocumentFailure) as exc:
        raise Failure('observation_incomplete', str(exc), resource=str(file)) from exc
    if page.get('unavailable_cells') or page.get('coverage_complete') is False:
        raise Failure('observation_incomplete', 'The MXL cell presentation is unavailable.', area=cell)
    actual = next((item['text'] for row in page['rows'] for item in row['cells']), '')
    return run.check(actual == expected, 'The MXL cell text differs.', area=cell, actual=actual)


def update_mtime(run, entry, args, step):
    file = path(run, step, run.text(args[0]), kind='file')
    file.write_text(read_text(file), encoding='utf-8-sig', newline='')
    return True


def compare_file_lines(run, entry, args, step):
    run.require_args(args, 2)
    first, second = (path(run, step, run.text(a), kind='file') for a in args)
    expected = [line.strip() for line in first.read_text(encoding='cp1251').splitlines() if line.strip()]
    actual = {line.strip() for line in read_text(second).splitlines()}
    return run.check(all(line in actual for line in expected), 'The second file does not contain every nonempty line.')


def feature_file(run, entry, args, step):
    if args:
        stem = run.text(args[0])
        if not stem or stem in ('.', '..') or any(char in stem for char in ('/', '\\', ':')):
            raise Failure('invalid_step_arguments', 'The temporary feature requires a plain name.')
        file = _project_path(run, step, f'Temp/{stem}._feature')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.unlink(missing_ok=True)
        run.set('ИмяВременнойФичи', str(file))
        return True
    file = path(run, step, values.text(run.scope.required('ИмяВременнойФичи')))
    return run.check(file.is_file(), 'The temporary feature file was not found.')


def feature_tags(run, entry, args, step):
    folder = _project_path(run, step, 'features', kind='directory')
    missing = []
    for file in folder.rglob('*.feature'):
        run.left()
        if 'Support' in file.relative_to(folder).parts:
            continue
        contents = read_text(file).casefold()
        if '@ignoreoncimainbuild' in contents:
            continue
        for row in contents.splitlines():
            if row.lstrip().startswith('@uf-part'):
                break
            if row.lstrip().startswith('сценарий:'):
                missing.append(str(file))
                break
        else:
            missing.append(str(file))
    return run.check(not missing, 'Some feature files lack a thread tag before their scenarios.', files=missing)


def feature_lists(run, entry, args, step):
    project = run.program.project
    folder = _project_path(run, step, 'features', kind='directory')
    normal, single = [], []
    for file in project._feature_files(folder):
        run.left()
        feature = project.read(file)
        if feature.exported or not any(project._selected(feature, scenario, feature.tags + scenario.tags, False)
                                       for scenario in feature.scenarios):
            continue
        tags = [Structure(Тег=tag.lstrip('@')) for tag in feature.tags]
        record = Structure(ПолныйПуть=str(file), МассивТегов=tags, ИмяФичи=feature.title)
        (single if any(tag['Тег'].casefold() == 'onethread' for tag in tags) else normal).append(record)
    for key, value in {
        'МассивФичаФайлов': normal, 'ОднопоточныйМассивФичаФайлов': single,
        'ТекущийИДМассивФичаФайлов': -1, 'ТекущийОднопоточныйИДМассивФичаФайлов': -1,
    }.items():
        run.set(key, value, global_scope=True)
    return True


def paired_synonyms(run, entry, args, step):
    folder = _project_path(run, step, 'VanessaAutomation', kind='directory')
    missing = []
    for file in folder.rglob('*.xml'):
        run.left()
        root = ET.parse(file).getroot()
        parents = {child: node for node in root.iter() for child in node}
        tagged = {}
        for lang in root.iter():
            if not lang.tag.endswith('}lang') or lang.text not in ('ru', 'en'):
                continue
            item = parents.get(lang)
            container = parents.get(item)
            if container is None or 'data-composition-system/settings' in container.tag and container.tag.endswith('}presentation'):
                continue
            named = container
            while named is not None and not named.get('name'):
                named = parents.get(named)
            if named is not None:
                tagged.setdefault((named.get('name'), container.tag), set()).add(lang.text)
        missing.extend((str(file), element, tag.rsplit('}', 1)[-1]) for (element, tag), langs in tagged.items()
                       if langs != {'ru', 'en'})
    return run.check(not missing, 'Some form synonyms lack their Russian or English translation.', missing=missing)


def _manager_form(run):
    value = run.scope.required('ОткрытаяФормаVanessaBehavoir')
    if not isinstance(value, dict) or any(not isinstance(value.get(name), str) or not value[name]
                                          for name in ('connection_id', 'key', 'handle')):
        raise Failure('invalid_step_arguments', 'The stored manager form needs its connection_id, key and handle.')
    source = run.sessions.target(source=True)
    if value['connection_id'] != source.entry.id:
        raise Failure('connection_changed', 'The stored manager form belongs to another connection.')
    parent, separator, _ = value['key'].rpartition('.ManagedForm[')
    if not separator or not parent:
        raise Failure('invalid_step_arguments', 'The saved address must identify a managed form.')
    response = run.call('find_objects', cls='ManagedForm', root_key=parent, source=True)
    if response.get('complete') is False:
        raise Failure('observation_incomplete', 'The manager form search did not complete.')
    candidates = [form for form in response['objects']
                  if (form.get('key'), form.get('handle')) == (value['key'], value['handle'])]
    if len(candidates) != 1:
        raise Failure('target_unavailable', 'The stored manager form is unavailable in the original connection.')
    observed = run.call('get_child_objects', scope='application', source=True)
    windows = [window for window in observed['children'] if window.get('key') == parent and window.get('title')]
    if len(windows) != 1:
        raise Failure('target_unavailable', 'The stored manager form has no identifiable enclosing window.')
    return windows[0]['title']


_FIND_MANAGER = '''
    ФормаМенеджера = Неопределено;
    Для Каждого ОкноМенеджера Из ПолучитьОкна() Цикл
        Если ОкноМенеджера.Заголовок <> Параметры["title"] Тогда Продолжить; КонецЕсли;
        Если ФормаМенеджера <> Неопределено Или ОкноМенеджера.Содержимое.Количество() <> 1 Тогда
            ВызватьИсключение "The manager form is ambiguous.";
        КонецЕсли;
        ФормаМенеджера = ОкноМенеджера.Содержимое[0];
    КонецЦикла;
    Если ФормаМенеджера = Неопределено Тогда ВызватьИсключение "The manager form is unavailable."; КонецЕсли;
'''


def manager_form(run, entry, args, step, *, operation):
    if operation == 'title':
        outcome = _client(run, 'УстановитьЗаголовокПриложения(Параметры["title"]); Результат = Истина;',
                          source=True, title=run.text(args[0]))
        return run.check(outcome is True, 'The manager application title was not confirmed.')
    title = _manager_form(run)
    if operation == 'profile':
        source = run.scope.required(run.text(args[0]))
        names = ('ПортЗапускаТестКлиента', 'ПутьКИнфобазе', 'ТипКлиента', 'Имя')
        if not isinstance(source, dict) or any(name not in source for name in names):
            raise Failure('invalid_step_arguments', 'The scenario variable needs the four client profile fields.')
        outcome = _client(run, _FIND_MANAGER + '''
            СтрокаТаблицы = ФормаМенеджера.ДанныеКлиентовТестирования.Добавить();
            Для Каждого ЗначениеПоля Из Параметры["fields"] Цикл
                СтрокаТаблицы[ЗначениеПоля.Ключ] = ЗначениеПоля.Значение;
            КонецЦикла;
            Результат = Истина;
        ''', source=True, title=title, fields={name: source[name] for name in names})
        return run.check(outcome is True, 'The manager did not confirm the new client profile row.')
    matches = _client(run, _FIND_MANAGER + '''
        Результат = Новый Массив;
        Для Каждого Элемент Из ФормаМенеджера.Элементы Цикл
            Если Прав(НРег(Элемент.Имя), 20) = "расширеннаяподсказка" И ЗначениеЗаполнено(Элемент.Заголовок) Тогда
                Результат.Добавить(Элемент.Имя);
            КонецЕсли;
        КонецЦикла;
    ''', source=True, title=title)
    if not isinstance(matches, list):
        raise Failure('observation_incomplete', 'The manager form hint elements could not be read.')
    code = ['Результат = Новый Массив;',
            'ОбъектКонтекстСохраняемый.Вставить("ИменаЭлементовСРасширеннойПодсказкой", Результат);']
    code.extend('Результат.Добавить("' + name.replace('"', '""') + '");' for name in matches)
    save_to_variable(run, args[0], '\n'.join(code))
    return True


def extra_arguments(run, entry, args, step):
    sessions = run.sessions
    profile = sessions.profiles.get(sessions.profile_row)
    if profile is None:
        raise Failure('profile_not_found', 'There is no selected test client profile.')
    prior = profile.get('extra_args') or []
    arguments = _arguments(prior) if isinstance(prior, str) else prior
    profile['extra_args'] = [*arguments, *_arguments(run.text(args[0]))]
    return True


_CONTEXTS = {'ЛокальныйКонтекст': 'local', 'ГлобальныйКонтекст': 'global_values'}
_INTERNAL = frozenset(('ТегиСценария', 'КаталогФичи', 'workspaceRoot', 'ПоследнийРезультатMCP',
                        'ОткрытаяФормаVanessaBehavoir', 'Пароль'))


def write_json(file, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n',
                                     dir=file.parent, prefix='.vanessa-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(file)
    finally:
        temporary.unlink(missing_ok=True)


def _object_elements(value):
    return value.items() if isinstance(value, (dict, Map)) else None


def _merge_context(target, source):
    for key, value in _object_elements(source):
        if isinstance(target, Structure):
            key = target.actual(key)
        previous = target[key] if isinstance(target, Map) else target.get(key)
        if (_object_elements(previous) is not None and _object_elements(value) is not None
                and not isinstance(previous, (FixedMap, FixedStructure))):
            _merge_context(previous, value)
        else:
            target[key] = value


def _context_for_json(value, active=()):
    if value is None or value is NULL:
        return None
    if isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == int(value) else float(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec='seconds')
    if isinstance(value, (FixedMap, FixedArray, FixedStructure)) or isinstance(value, dict) and '$type' in value:
        return f'<Несериализуемый тип: {_type(value)}>'
    elements = _object_elements(value)
    if elements is not None or isinstance(value, list):
        if id(value) in active:
            raise Failure('invalid_step_arguments', 'The scenario context contains a cyclic value.')
        parents = (*active, id(value))
        if elements is None:
            return [_context_for_json(item, parents) for item in value]
        return {key: _context_for_json(item, parents) for key, item in elements
                if isinstance(key, str) and key not in _INTERNAL}
    return f'<Несериализуемый тип: {_type(value)}>'


def context_file(run, entry, args, step, *, read):
    file = path(run, step, run.text(args[0]), kind='file' if read else None)
    if read:
        data = json.loads(read_text(file))
        if not isinstance(data, dict) or not _CONTEXTS.keys() & data.keys() or any(
                not isinstance(data[key], dict) for key in _CONTEXTS.keys() & data.keys()):
            raise Failure('invalid_step_arguments', 'The file must contain a local or global scenario context.')
        loaded = {attribute: value_in({k: v for k, v in data[key].items() if k not in _INTERNAL})
                  for key, attribute in _CONTEXTS.items() if key in data}
        for attribute, section in loaded.items():
            _merge_context(getattr(run.scope, attribute), section)
    else:
        write_json(file, {key: _context_for_json(getattr(run.scope, attribute)) for key, attribute in _CONTEXTS.items()})
    return True
