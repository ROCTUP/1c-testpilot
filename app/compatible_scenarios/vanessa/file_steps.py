"""Files on the machine running the Vanessa scenario."""
from decimal import Decimal
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import tarfile
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile, is_zipfile

from ..errors import Failure
from ..shared.bsl.language import value_in
from . import syntax, values
from .language_steps import action_attempt_count, async_timeout, same_spaces, save_to_variable


def path(run, step, name, *, kind=None):
    if not name.strip():
        raise Failure('invalid_step_arguments', 'The file or directory path is empty.')
    project = run.program.project
    result = project.resource(name, step.path, must_exist=kind == 'file')
    if kind == 'directory' and not result.is_dir():
        raise Failure('dependency_unavailable', 'The scenario directory was not found.', resource=name)
    return result


def read_text(file):
    return file.read_bytes().decode('utf-8-sig')


def check_file_text(run, entry, args, step, *, negative=False, wildcard=False):
    filename = run.text(args[0])
    attempts = 1 if negative else action_attempt_count(run)
    for index in range(attempts):
        run.left()
        try:
            source = path(run, step, filename, kind='file')
            raw = source.read_bytes()
            content = raw.decode('utf-8-sig')
        except Failure as exc:
            if exc.result['code'] != 'dependency_unavailable' or index == attempts - 1:
                raise
        except (OSError, UnicodeError) as exc:
            if index == attempts - 1:
                raise Failure('file_read_failed', 'The scenario could not read the file as UTF-8.',
                              filename=filename, detail=str(exc)) from exc
        else:
            break
        time.sleep(min(1, run.left()))

    actual = content.lower().replace('\r\n', '\n').replace('\r', '\n')
    unmatched = []
    normalize = wildcard and same_spaces(run)
    for row in run.table(step, literal_linebreaks=True):
        expected = values.text(row[0])
        needle = expected.lower()
        matched = syntax.matches_mask(actual, needle, same_spaces=normalize) if wildcard else needle in actual
        if matched == negative:
            unmatched.append(expected)
    if step.kind in ('if', 'elseif'):
        return not unmatched
    if unmatched:
        from .reports import stage_allure_attachment

        message = 'Unexpected text occurs in the file.' if negative else 'Expected text is absent from the file.'
        attachment = stage_allure_attachment(run, source.name, raw, content)
        return run.check(False, message, filename=filename, differences=unmatched, **attachment)
    return True


def _invalid_json_constant(token):
    raise ValueError(f'{token} is not a JSON value.')


def check_json_node(run, entry, args, step):
    source = path(run, step, run.text(args[0]), kind='file')
    name = run.text(args[1])
    try:
        data = json.loads(read_text(source), parse_float=Decimal, parse_int=Decimal,
                          parse_constant=_invalid_json_constant)
    except ValueError as exc:
        raise Failure('invalid_json', 'The file does not contain valid UTF-8 JSON.', detail=str(exc)) from exc
    node = {k.lower(): v for k, v in data.items()}.get(name.lower()) if isinstance(data, dict) else None
    if not isinstance(node, list):
        raise Failure('json_node_unavailable', 'The requested JSON node must contain an array of records.', node=name)
    def matches(record, name_to_find, value_to_find):
        item = {k.lower(): v for k, v in record.items()} if isinstance(record, dict) else {}

        def property_text(property_name):
            if property_name not in item or isinstance(item[property_name], (list, dict)):
                raise Failure('invalid_json_node', 'Expected a scalar JSON record property.',
                              node=name, property=property_name)
            return values.text(item[property_name]).lower()

        return property_text('name') == name_to_find and property_text('value') == value_to_find

    missing = []
    for row in run.table(step, literal_linebreaks=True):
        if len(row) < 2:
            raise Failure('invalid_step_arguments', 'The JSON check needs name and value in each table row.')
        pair = tuple(values.text(item) for item in row[:2])
        expected_name, expected_value = (item.lower() for item in pair)
        if not any(matches(record, expected_name, expected_value) for record in node):
            missing.append(pair)
    return run.check(not missing, 'The JSON node is missing expected name/value pairs.', node=name, missing=missing)


def count_files(run, entry, args, step):
    folder = path(run, step, run.text(args[0]), kind='directory')
    save_to_variable(run, args[1], sum(child.is_file() for child in folder.iterdir()))
    return True


def equal_files(run, entry, args, step, *, pattern=False):
    left, right = (read_text(path(run, step, run.text(arg), kind='file')) for arg in args)
    equal = syntax.matches_mask(left, right) or syntax.matches_mask(right, left) if pattern else left == right
    return run.check(equal, 'The specified files differ.')


def wait_for_file(run, entry, args, step):
    file = path(run, step, run.text(args[0]))
    return run.check(run.poll(async_timeout(run, step, run.value(args[1])), file.is_file, interval=1),
                     'The specified file did not appear.')


def replace_text(run, entry, args, step):
    rows = run.table(step)
    if not rows or any(len(row) < 2 for row in rows):
        raise Failure('invalid_step_arguments', 'File replacement requires rows containing old and new text.')
    file = path(run, step, run.text(args[0]), kind='file')
    content = read_text(file)
    for old, new, *_ in rows:
        content = content.replace(values.text(old), values.text(new))
    file.write_text(content, encoding='utf-8-sig', newline='')
    return True


def clear_directory(run, entry, args, step):
    folder = path(run, step, run.text(args[0]), kind='directory')
    if folder in run.program.project.roots:
        raise Failure('invalid_step_arguments', 'Provide a directory inside the scenario roots to clear.')
    for child in folder.iterdir():
        run.left()
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    return True


def file_metadata(run, entry, args, step, *, recursive=False):
    mask = run.text(args[0])
    folder = path(run, step, run.text(args[1]), kind='directory')
    candidates = folder.rglob('*') if recursive else folder.iterdir()
    matches = [file for file in candidates if file.is_file() and syntax.matches_mask(file.name, mask)
               and file.resolve().is_relative_to(folder)]
    run.check(len(matches) == 1, 'Expected exactly one file matching the supplied name.', match_count=len(matches))
    file = matches[0]
    for name, value in {
        '_Имя': file.name, '_ИмяБезРасширения': file.stem, '_ПолноеИмя': str(file),
        '_Путь': str(file.parent) + os.sep, '_Расширение': file.suffix,
    }.items():
        run.set(name, value)
    return True


def _archive_members(members, folder):
    destinations = []
    for name in members:
        relative = PurePosixPath(name.replace('\\', '/'))
        if (relative.is_absolute() or PureWindowsPath(name).drive or '..' in relative.parts
                or not (folder / relative).resolve().is_relative_to(folder)):
            raise Failure('invalid_step_arguments', 'An archive member resolves outside the destination.')
        destinations.append(folder.joinpath(*relative.parts))
    return destinations


def _extract_platform_archive(run, archive, folder):
    from .infobase_steps import _client

    source = run.sessions.target(source=True)
    if source.entry.host != '127.0.0.1':
        raise Failure('dependency_unavailable', 'This archive format needs a local 1C session with Testpilot.')
    names = _client(run, '''
        ЧтениеАрхива = Новый ЧтениеФайлаАрхива(Параметры["archive"]);
        Результат = Новый Массив;
        Для Каждого ЭлементАрхива Из ЧтениеАрхива.Элементы Цикл
            Результат.Добавить(ЭлементАрхива.ПолноеИмя);
        КонецЦикла;
        ЧтениеАрхива.Закрыть();
    ''', source=True, archive=str(archive))
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        raise Failure('observation_incomplete', 'The platform did not expose the archive member names.')
    destinations = _archive_members(names, folder)
    with TemporaryDirectory(prefix='testpilot-vanessa-archive-') as scratch:
        for index in range(len(names)):
            (Path(scratch) / str(index)).mkdir()
        plan = [{'full_name': name, 'directory': name.endswith(('/', '\\'))} for name in names]
        result = _client(run, '''
            ЧтениеАрхива = Новый ЧтениеФайлаАрхива(Параметры["archive"]);
            ПланИзвлечения = Параметры["plan"];
            Если ЧтениеАрхива.Элементы.Количество() <> ПланИзвлечения.Количество() Тогда
                ВызватьИсключение "The archive changed before extraction.";
            КонецЕсли;
            Для ИндексЭлемента = 0 По ПланИзвлечения.Количество() - 1 Цикл
                Если ЧтениеАрхива.Элементы[ИндексЭлемента].ПолноеИмя <> ПланИзвлечения[ИндексЭлемента]["full_name"] Тогда
                    ВызватьИсключение "The archive changed before extraction.";
                КонецЕсли;
            КонецЦикла;
            Для ИндексЭлемента = 0 По ПланИзвлечения.Количество() - 1 Цикл
                Если ПланИзвлечения[ИндексЭлемента]["directory"] Тогда Продолжить; КонецЕсли;
                КаталогИзвлечения = Параметры["scratch"] + Строка(ИндексЭлемента);
                ЧтениеАрхива.Извлечь(ЧтениеАрхива.Элементы[ИндексЭлемента], КаталогИзвлечения,
                    РежимВосстановленияПутейФайлаАрхива.НеВосстанавливать);
            КонецЦикла;
            ЧтениеАрхива.Закрыть();
            Результат = Истина;
        ''', source=True, archive=str(archive), plan=plan, scratch=scratch + os.sep)
        run.check(result is True, 'The platform did not confirm archive extraction.')
        files = []
        for index, (member, destination) in enumerate(zip(plan, destinations, strict=True)):
            if member['directory']:
                files.append((None, destination))
                continue
            directory = Path(scratch) / str(index)
            entries = list(directory.iterdir())
            if len(entries) != 1 or entries[0].is_symlink() or not entries[0].is_file():
                raise Failure('observation_incomplete', 'A platform-extracted entry was not a regular file.')
            files.append((entries[0], destination))
        for file, destination in files:
            run.left()
            if file is None:
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, destination)


def extract_archive(run, entry, args, step):
    archive = path(run, step, run.text(args[0]), kind='file')
    folder = path(run, step, run.text(args[1]))
    client = run.sessions.target(source=True).client
    version = getattr(client, 'platform_version', None)
    if not version or tuple(int(part) for part in version.split('.')[:3]) < (8, 3, 26):
        raise Failure('unsupported_platform_version', 'Archive extraction requires 1C 8.3.26 or later.')
    if is_zipfile(archive):
        with ZipFile(archive) as source:
            members = source.infolist()
            destinations = _archive_members((item.filename for item in members), folder)
            for item, destination in zip(members, destinations, strict=True):
                run.left()
                if item.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with source.open(item) as data, destination.open('wb') as output:
                        shutil.copyfileobj(data, output)
    elif tarfile.is_tarfile(archive):
        with tarfile.open(archive, 'r:*') as source:
            members = source.getmembers()
            if any(not (item.isfile() or item.isdir()) for item in members):
                raise Failure('invalid_step_arguments', 'Archive entries must be regular files or directories.')
            destinations = _archive_members((item.name for item in members), folder)
            for item, destination in zip(members, destinations, strict=True):
                run.left()
                if item.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with source.extractfile(item) as data, destination.open('wb') as output:
                        shutil.copyfileobj(data, output)
    else:
        _extract_platform_archive(run, archive, folder)
    return True


def create_directory(run, entry, args, step):
    folder = path(run, step, run.text(args[0]))
    if not folder.exists():
        folder.mkdir(parents=True, exist_ok=True)
    return True


def create_file(run, entry, args, step):
    file = path(run, step, run.text(args[0]))
    content = run.text(step.doc) if step.doc is not None else '\n'.join(values.text(row[0]) for row in run.table(step))
    file.write_text(content, encoding='utf-8-sig', newline='')
    return True


def read_json(run, entry, args, step):
    from decimal import Decimal

    file = path(run, step, run.text(args[0]), kind='file')
    save_to_variable(run, args[1], value_in(json.loads(read_text(file), parse_float=Decimal)))
    return True


def copy_directory(run, entry, args, step):
    source = path(run, step, run.text(args[0]), kind='directory')
    destination = path(run, step, run.text(args[1]))
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise Failure('invalid_step_arguments', 'Use separate source and destination directories.')
    for item in source.rglob('*'):
        run.left()
        output = destination / item.relative_to(source)
        if item.is_symlink() or not item.resolve().is_relative_to(source) or output.resolve() != output:
            raise Failure('invalid_step_arguments', 'Directory copying requires entries without redirected paths.')
    shutil.copytree(source, destination, dirs_exist_ok=True)
    return True


def copy_file(run, entry, args, step, *, move=False):
    source = path(run, step, run.text(args[0]), kind='file')
    destination = path(run, step, run.text(args[1]))
    if destination == source or destination.is_dir():
        raise Failure('invalid_step_arguments', 'Specify a different destination file.')
    if move:
        shutil.move(source, destination)
    else:
        shutil.copyfile(source, destination)
    return True


def delete_file(run, entry, args, step):
    path(run, step, run.text(args[0])).unlink(missing_ok=True)
    return True
