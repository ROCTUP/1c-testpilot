"""Compatible steps using the source or selected 1C infobase."""
import time

from ..errors import Failure
from ..shared.bsl.language import value_in
from . import syntax, ui_steps as ui, values
from .catalog import phrase
from .data_steps import _bsl, _date_value, _ident, _meta, _object_create, _reference, _set_constant, _write_document
from .file_steps import path
from .language_steps import async_timeout, observation_attempts, running_settings, save_to_variable
from .project import setting


def _query(run, text, parameters=None, *, source=True, limit=1):
    return run.call('execute_query', query=text, parameters=parameters, limit=limit,
                    source=source, timeout=min(run.left(), 3600))['rows']


def user(run, entry, args, step, *, operation, role=None, language=False):
    name = run.text(args[0])
    if not name.strip():
        raise Failure('invalid_step_arguments', 'The infobase user name is empty.')
    if operation in ('present', 'absent', 'delete'):
        proof = _bsl(run, '''
            Пользователь = ПользователиИнформационнойБазы.НайтиПоИмени(Параметры["name"]);
            Если Параметры["remove"] И Пользователь <> Неопределено Тогда
                Пользователь.Удалить();
            КонецЕсли;
            Результат = ПользователиИнформационнойБазы.НайтиПоИмени(Параметры["name"]) <> Неопределено;
        ''', name=name, remove=operation == 'delete')
        return run.check(proof is (operation == 'present'), 'The infobase user does not have the requested state.')
    password = run.text(args[1])
    if password:
        run.mask.items.add(password)
    selected_role = run.text(args[2]) if role == 'argument' else 'Админ'
    locale = run.text(args[2]) if language else None
    result = _bsl(run, '''
        ИмяРоли = Параметры["role"];
        Роль = Неопределено;
        Если Параметры["validate_role"] И Не ПустаяСтрока(ИмяРоли) Тогда
            Роль = Метаданные.Роли.Найти(ИмяРоли);
            Если Роль = Неопределено Тогда ВызватьИсключение "Infobase role not found: " + ИмяРоли; КонецЕсли;
        КонецЕсли;
        Имя = Параметры["name"];
        Если ПользователиИнформационнойБазы.НайтиПоИмени(Имя) = Неопределено Тогда
            Если Не ПустаяСтрока(ИмяРоли) И Роль = Неопределено Тогда
                Роль = Метаданные.Роли[ИмяРоли];
            КонецЕсли;
            Пользователь = ПользователиИнформационнойБазы.СоздатьПользователя();
            Пользователь.Имя = Имя;
            Пользователь.Пароль = Параметры["password"];
            Пользователь.АутентификацияСтандартная = Истина;
            Пользователь.ПоказыватьВСпискеВыбора = Истина;
            Если Роль <> Неопределено Тогда Пользователь.Роли.Добавить(Роль); КонецЕсли;
            Если Параметры["language"] <> Неопределено Тогда
                Пользователь.Язык = Метаданные.Языки.Найти(Параметры["language"]);
            КонецЕсли;
            Пользователь.Записать();
        КонецЕсли;
        Результат = ПользователиИнформационнойБазы.НайтиПоИмени(Имя) <> Неопределено;
    ''', name=name, password=password, role=selected_role, validate_role=role == 'argument', language=locale)
    return run.check(result is True, 'The infobase user could not be verified.')


def metadata_exists(run, entry, args, step, *, category=None):
    name = run.text(args[0])
    if category is not None:
        name = f'{category}.{_ident(name)}'
    result = _bsl(run, 'Результат = Метаданные.НайтиПоПолномуИмени(Параметры["name"]) <> Неопределено;',
                  name=name)
    return run.check(result is True, 'The metadata object was not found.')


def object_count(run, entry, args, step, *, category='Справочник', condition):
    if condition == 'named':
        number, name, description = (run.text(a) for a in args)
        params = dict(description=description)
        where = ' ГДЕ О.Наименование = &description'
    else:
        name = run.text(args[0])
        number = run.text(args[1]) if len(args) > 1 else '0'
        params, where = {}, ''
    full, _, _, _ = _meta(name, category)
    rows = _query(run, f'ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК Всего ИЗ {full} КАК О{where}', params)
    count = rows[0]['Всего']
    matched = count > int(number) if condition in ('some', 'minimum') else count == int(number)
    return run.check(matched, 'The infobase object count differs.', actual_count=count)


def verify_catalogue(run, entry, args, step, *, written=False):
    if written:
        catalog, name = 'Справочник1', run.text(args[0])
        attribute, expected = None, None
    else:
        catalog, name, attribute, expected = (run.text(argument) for argument in args)
        _ident(attribute)
    full, _, _, _ = _meta(catalog, 'Справочник')
    proof = _bsl(run, '''
        Запрос = Новый Запрос("ВЫБРАТЬ Ссылка ИЗ " + Параметры["meta"] + " ГДЕ Наименование = &Имя");
        Запрос.УстановитьПараметр("Имя", Параметры["description"]);
        Выборка = Запрос.ВыполнитьПакет()[0].Выбрать();
        Результат = Ложь;
        Пока Выборка.Следующий() Цикл
            Если Параметры["field"] = Неопределено Тогда
                Результат = Истина;
            Иначе
                Результат = Строка(Выборка.Ссылка[Параметры["field"]]) = Параметры["expected"];
            КонецЕсли;
            Если Результат Тогда Прервать; КонецЕсли;
        КонецЦикла;
    ''', meta=full, description=name, field=attribute, expected=expected)
    return run.check(proof is True, 'The named catalogue item or attribute was not found.')


def create_catalogue_object(run, entry, args, step, *, as_user=False):
    full, _, _, name = _meta(run.text(args[0]), 'Справочник')
    if as_user:
        ui._panel_button(run, 'Основная', 'SubSystems', False)
        ui._panel_button(run, name, 'functions', False)
        for label in ('Создать', 'Ввести в наименование имя пользовтаеля', 'Записать и закрыть'):
            run.call('click', **ui.find(run, label, cls='Button'))
        return True
    return _object_create(run, full, {'Наименование': 'Тестовый элемент'}) is not None


def delete_objects(run, entry, args, step, *, category=None, by_name=False):
    full, manager, _, name = _meta(run.text(args[0]), category)
    if category is not None and full.partition('.')[0] != category:
        raise Failure('invalid_step_arguments', f'The step requires metadata of type {category}.')
    if by_name:
        rows = run.table(step)
        if not rows or any(len(row) != 1 for row in rows):
            raise Failure('invalid_step_arguments', 'Supply the catalogue item names as a one-column table.')
        descriptions = [values.text(row[0]) for row in rows]
    else:
        descriptions = None
    if full.startswith('РегистрСведений.'):
        code = f'''
            Набор = {manager}.СоздатьНаборЗаписей();
            Набор.ОбменДанными.Загрузка = Истина;
            Набор.Записать(Истина);
            Результат = Истина;
        '''
    elif full.startswith('Регистр'):
        raise Failure('unsupported_step', 'This operation requires an information register or reference object.')
    else:
        code = '''
            Текст = "ВЫБРАТЬ Ссылка ИЗ " + Параметры["meta"];
            Если Параметры["descriptions"] <> Неопределено Тогда
                Текст = Текст + " ГДЕ Наименование В (&Значения)";
            КонецЕсли;
            Запрос = Новый Запрос(Текст);
            Если Параметры["descriptions"] <> Неопределено Тогда
                Запрос.УстановитьПараметр("Значения", Параметры["descriptions"]);
            КонецЕсли;
            Выборка = Запрос.ВыполнитьПакет()[0].Выбрать();
            Пока Выборка.Следующий() Цикл
                ОбъектЗаписи = Выборка.Ссылка.ПолучитьОбъект();
                Если ОбъектЗаписи = Неопределено Тогда Продолжить; КонецЕсли;
                ОбъектЗаписи.ОбменДанными.Загрузка = Истина;
                ОбъектЗаписи.Удалить();
            КонецЦикла;
            Результат = Истина;
        '''
    return run.check(_bsl(run, code, name=name, meta=full, descriptions=descriptions) is True,
                     'The platform did not confirm the requested deletion.')


def mark_objects(run, entry, args, step):
    full, _, _, _ = _meta(run.text(args[0]))
    if full.startswith('Регистр'):
        raise Failure('invalid_step_arguments', 'Deletion marking requires a reference object type.')
    return run.check(_bsl(run, '''
        Запрос = Новый Запрос("ВЫБРАТЬ Ссылка ИЗ " + Параметры["meta"] + " ГДЕ НЕ ПометкаУдаления");
        Выборка = Запрос.ВыполнитьПакет()[0].Выбрать();
        Пока Выборка.Следующий() Цикл
            ОбъектЗаписи = Выборка.Ссылка.ПолучитьОбъект();
            Если ОбъектЗаписи <> Неопределено И Не ОбъектЗаписи.ПометкаУдаления Тогда
                ОбъектЗаписи.УстановитьПометкуУдаления(Истина);
            КонецЕсли;
        КонецЦикла;
        Результат = Истина;
    ''', meta=full) is True, 'The objects could not be marked for deletion.')


def constant(run, entry, args, step, *, operation, value=None):
    name = run.text(args[0]) if args else 'ДелатьПодсветку'
    if operation == 'file':
        value = _bsl(run, 'Результат = Константы[Параметры["name"]].Получить();', name=_ident(name))
        return run.check(isinstance(value, str) and (value == 'TestEmbeddedSingle' or (
            bool(value.strip()) and path(run, step, value).is_file())), 'The constant must identify an existing file.')
    if args:
        value = run.value(args[1])
    return run.check(_set_constant(run, name, value) is True, 'The constant value could not be set.')


def subsystem(run, entry, args, step, *, primary=False, extension=False):
    if extension:
        rows = _bsl(run, '''
            Английский = НРег(Метаданные.ОсновнойЯзык.КодЯзыка) = "en";
            Регистр = ?(Английский, "SubsystemsVersions", "ВерсииПодсистем");
            Измерение = ?(Английский, "SubsystemName", "ИмяПодсистемы");
            Поле = ?(Английский, "Version", "Версия");
            Запрос = Новый Запрос("ВЫБРАТЬ " + Поле + " КАК Версия ИЗ РегистрСведений."
                                 + Регистр + " ГДЕ " + Измерение + " = &Имя");
            Запрос.УстановитьПараметр("Имя", Параметры["name"]);
            Выборка = Запрос.ВыполнитьПакет()[0].Выбрать();
            Результат = "";
            Пока Выборка.Следующий() Цикл Результат = Строка(Выборка.Версия); КонецЦикла;
        ''', name=run.text(args[0]), source=False)
        save_to_variable(run, args[1], rows)
        return True
    opened = run.call('execute_command', command='e1cib/list/РегистрСведений.ВерсииПодсистем')
    window = (opened.get('window') or {}).get('key')
    if not window:
        raise Failure('observation_incomplete', 'The subsystem versions form did not open.')
    try:
        table = ui.find(run, 'Список', named=True, cls='Table', root=window)
        if primary:
            data = ui.rows(run, table)
            value = next((row.get('Имя подсистемы') for row in data if row.get('Это основная конфигурация') == 'Да'), None)
            if value is not None:
                save_to_variable(run, args[0], value)
        else:
            run.call('goto_row', **table, column='Имя подсистемы', value=run.text(args[0]))
            row = ui._one(ui.rows(run, table, scope='selected'), 'Expected one selected subsystem.')
            if not isinstance(row.get('Версия'), str):
                raise Failure('observation_incomplete', 'The subsystem version is unavailable.')
            save_to_variable(run, args[1], row['Версия'])
    finally:
        if opened.get('window_changed') is not False:
            run.call('close_window', key=window)
    return True


def _client(run, code, /, *, source=False, **parameters):
    return run.call('execute_code', context='client', code=code, parameters=parameters,
                    source=source, timeout=min(run.left(), 3600)).get('result')


def smoke_form(run, entry, args, step, *, posted):
    name = _ident(run.text(args[0]))
    base = _ident(run.text(args[1]))
    query = (f'ВЫБРАТЬ ПЕРВЫЕ 1 Ссылка ИЗ Документ.{base} '
             'ГДЕ НЕ ПометкаУдаления И Проведен = &posted')
    suffix = ' УПОРЯДОЧИТЬ ПО Дата УБЫВ'
    records = None
    if len(args) == 4:
        day = _date_value(run.text(args[3]))
        if day is None:
            raise Failure('invalid_step_arguments', 'The document date is invalid.')
        records = _query(run, query + ' И Номер = &number И Дата = &date' + suffix,
                         dict(posted=posted, number=run.text(args[2]), date=day))
    if not records:
        records = _query(run, query + suffix, dict(posted=posted))
    if not records or not records[0].get('Ссылка'):
        raise Failure('target_not_found', 'No suitable base document was found.')
    result = _client(run, '''
        ФормаОбъекта = ОткрытьФорму(Параметры["form"], Новый Структура("Основание", Параметры["base"]),
                                   , Параметры["identity"]);
        Результат = ФормаОбъекта <> Неопределено И ФормаОбъекта.Открыта();
        Если ФормаОбъекта <> Неопределено Тогда
            ФормаОбъекта.ОбновитьОтображениеДанных();
            ФормаОбъекта.Модифицированность = Ложь;
            ФормаОбъекта.Закрыть();
        КонецЕсли;
    ''', source=True, form=f'Документ.{name}.ФормаОбъекта', base=records[0]['Ссылка'],
                     identity=f'testpilot-smoke-{time.monotonic_ns()}')
    return run.check(result is True, 'The form of the document based on the selected document did not open.')


def _wait_jobs(run, step):
    from .data_steps import background

    timeout = async_timeout(run, step, 100)
    background(run, None, (), step, timeout=timeout or 200)


def document_write(run, entry, args, step, *, undo=False, expected=None):
    link = run.text(args[0])
    _reference(run, link, source=False)
    _wait_jobs(run, step)
    try:
        _write_document(run, link, 'ОтменаПроведения' if undo else 'Проведение', navigation=True,
                        throws=True, source=False, skip_unposted=undo)
    except Failure as exc:
        if not expected or exc.result['code'] != 'document_write_failed':
            raise
        pattern = run.text(args[1]).casefold()
        errors = [exc.result.get('error', ''), *exc.result.get('messages', ())]
        texts = [str(error).casefold() for error in errors]
        matched = any(syntax.matches_mask(text, pattern) if expected == 'mask' else text == pattern
                      for text in texts)
        return run.check(matched, 'The document failed with a different application error.', actual=errors)
    return run.check(expected is None, 'The document write succeeded without the expected error.')


def _steps_in_order(steps):
    for step in steps:
        yield step
        yield from _steps_in_order(step.children)


def _links_for_batch(run, *, posted_only):
    links = {}
    for node in reversed(list(_steps_in_order(run.case.steps))):
        if posted_only:
            entry, args = run.program.catalog.match(node.text, parsed=True)
            if not entry or entry.identifier != 'явыполняюпроведениедокументапонавигационнойссылкерасширение':
                continue
        else:
            _, args = phrase(node.text, keyword=False)
        for argument in args:
            try:
                link = run.value(argument)
            except Failure as exc:
                if exc.result['code'] == 'scenario_variable_missing':
                    continue
                raise
            if isinstance(link, str):
                normalized = link.strip().casefold()
                if normalized.startswith(('e1cib/data/документ.', 'e1cib/data/document.')):
                    links.setdefault(normalized, link.strip())
    return list(links.values())


def remember_deletion_link(run, entry, args, step, *, current=False):
    if current:
        from .extension_steps import active_link
        link = active_link(run)
    else:
        link = run.text(args[0])
    links = run.scope.local.setdefault('LinksToDelete', [])
    if not isinstance(links, list):
        raise Failure('invalid_step_arguments', 'LinksToDelete must be an array.')
    links.append(link)
    return True


def _mark_link(run, link):
    ref = _reference(run, link, source=False)
    result = _bsl(run, '''
        Результат = "";
        Попытка
            ОбъектЗаписи = Параметры["ref"].ПолучитьОбъект();
            Если ОбъектЗаписи = Неопределено Тогда ВызватьИсключение "The object was not found."; КонецЕсли;
            Если Не ОбъектЗаписи.ПометкаУдаления Тогда
                ОбъектЗаписи.УстановитьПометкуУдаления(Истина);
            КонецЕсли;
        Исключение
            Результат = ОписаниеОшибки();
        КонецПопытки;
    ''', source=False, ref=ref)
    if not isinstance(result, str):
        raise Failure('observation_incomplete', 'The deletion mark was not confirmed.')
    if result:
        raise Failure('document_write_failed', result)


def document_batch(run, entry, args, step, *, operation):
    mark = operation == 'mark'
    links = run.scope.local.get('LinksToDelete', []) if mark else _links_for_batch(run, posted_only=operation == 'posted')
    if not isinstance(links, list) or any(not isinstance(link, str) for link in links):
        raise Failure('invalid_step_arguments', 'Provide a list of navigation links for the batch.')
    if not links:
        return True
    _wait_jobs(run, step)
    for _ in range(2):
        failed = {}
        for link in links:
            try:
                if mark:
                    _mark_link(run, link)
                else:
                    _write_document(run, link, 'ОтменаПроведения', navigation=True,
                                    throws=True, source=False, skip_unposted=True)
            except Failure as exc:
                if exc.result['code'] != 'document_write_failed':
                    raise
                failed[link] = exc.result['error']
        if not failed:
            return True
        links = list(failed)
    raise Failure('document_write_failed', 'Some objects could not be updated.', errors=failed)


def mark_by_comment(run, entry, args, step):
    full, _, _, _ = _meta(run.text(args[0]), 'Документ')
    mask = '%' + run.text(args[1]) + '%'
    limit = setting(running_settings(run), 'КоличествоПопытокВыполненияДействия', default=3)
    for last in observation_attempts(run, max(int(limit), 5)):
        errors = _bsl(run, '''
            Запрос = Новый Запрос("ВЫБРАТЬ Ссылка ИЗ " + Параметры["meta"]
                                 + " ГДЕ НЕ ПометкаУдаления И Комментарий ПОДОБНО &Маска");
            Запрос.УстановитьПараметр("Маска", Параметры["mask"]);
            Выборка = Запрос.ВыполнитьПакет()[0].Выбрать();
            Результат = Новый Массив;
            Пока Выборка.Следующий() Цикл
                Попытка
                    ОбъектЗаписи = Выборка.Ссылка.ПолучитьОбъект();
                    Если ОбъектЗаписи <> Неопределено И Не ОбъектЗаписи.ПометкаУдаления Тогда
                        ОбъектЗаписи.УстановитьПометкуУдаления(Истина);
                    КонецЕсли;
                Исключение
                    Результат.Добавить(ОписаниеОшибки());
                КонецПопытки;
            КонецЦикла;
        ''', source=False, meta=full, mask=mask)
        if not isinstance(errors, list):
            raise Failure('observation_incomplete', 'The deletion marks were not confirmed.')
        if not errors:
            return True
        if last:
            raise Failure('document_write_failed', 'Some documents could not be marked for deletion.', errors=errors)
