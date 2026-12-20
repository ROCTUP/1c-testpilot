"""Prepare and verify project data with the existing server BSL and query tools."""
from datetime import datetime
from decimal import Decimal
import re
from urllib.parse import unquote as url_decode

from ..errors import Failure
from ..shared.bsl.language import value_in
from . import syntax, values
from .catalog import key
from .language_steps import async_timeout


_MODE = {'запись': 'Запись', 'write': 'Запись', 'проведение': 'Проведение', 'posting': 'Проведение',
         'отменапроведения': 'ОтменаПроведения', 'undoposting': 'ОтменаПроведения'}
_KINDS = {
    'справочник': ('Справочник', 'Справочники', 'СоздатьЭлемент'), 'справочники': ('Справочник', 'Справочники', 'СоздатьЭлемент'),
    'документ': ('Документ', 'Документы', 'СоздатьДокумент'), 'документы': ('Документ', 'Документы', 'СоздатьДокумент'),
    'регистрсведений': ('РегистрСведений', 'РегистрыСведений', 'СоздатьМенеджерЗаписи'),
    'регистрысведений': ('РегистрСведений', 'РегистрыСведений', 'СоздатьМенеджерЗаписи'),
    'регистрнакопления': ('РегистрНакопления', 'РегистрыНакопления', 'СоздатьНаборЗаписей'),
    'регистрынакопления': ('РегистрНакопления', 'РегистрыНакопления', 'СоздатьНаборЗаписей'),
    'планвидовхарактеристик': ('ПланВидовХарактеристик', 'ПланыВидовХарактеристик', 'СоздатьЭлемент'),
    'планывидовхарактеристик': ('ПланВидовХарактеристик', 'ПланыВидовХарактеристик', 'СоздатьЭлемент'),
    'плансчетов': ('ПланСчетов', 'ПланыСчетов', 'СоздатьСчет'), 'планысчетов': ('ПланСчетов', 'ПланыСчетов', 'СоздатьСчет'),
    'бизнеспроцесс': ('БизнесПроцесс', 'БизнесПроцессы', 'СоздатьБизнесПроцесс'),
    'бизнеспроцессы': ('БизнесПроцесс', 'БизнесПроцессы', 'СоздатьБизнесПроцесс'),
    'задача': ('Задача', 'Задачи', 'СоздатьЗадачу'), 'задачи': ('Задача', 'Задачи', 'СоздатьЗадачу'),
}
_ENGLISH = {
    'catalog': 'справочник', 'catalogs': 'справочник', 'document': 'документ', 'documents': 'документ',
    'informationregister': 'регистрсведений', 'informationregisters': 'регистрсведений',
    'accumulationregister': 'регистрнакопления', 'accumulationregisters': 'регистрнакопления',
    'chartofcharacteristictypes': 'планвидовхарактеристик', 'chartsofcharacteristictypes': 'планвидовхарактеристик',
    'chartofaccounts': 'плансчетов', 'chartsofaccounts': 'плансчетов', 'businessprocess': 'бизнеспроцесс',
    'businessprocesses': 'бизнеспроцесс', 'task': 'задача', 'tasks': 'задача',
}
_ATTRIBUTE_NAMES = {
    'Ref': 'Ссылка', 'Description': 'Наименование', 'Code': 'Код', 'Date': 'Дата', 'Number': 'Номер',
    'IsFolder': 'ЭтоГруппа', 'Parent': 'Родитель', 'Owner': 'Владелец', 'Posted': 'Проведен',
    'DeletionMark': 'ПометкаУдаления', 'Recorder': 'Регистратор', 'Period': 'Период',
    'LineNumber': 'НомерСтроки', 'Active': 'Активность', 'RecordType': 'ВидДвижения',
}
_ATTRIBUTE_NAMES = {name.casefold(): value for name, value in _ATTRIBUTE_NAMES.items()}


def check_arguments(step, binding, entry):
    name = entry.identifier
    required_table = (binding is configured and 'среквизитами' in name
                      or binding is preparation and name.startswith(('япроверяюилисоздаю', 'icheckorcreate',
                                                                      'яперезаполняюдляобъектатабличную', 'irefillobject'))
                      or binding is initiator and any(token in name for token in ('потаблице', 'идентичны')))
    if required_table and not step.table:
        raise Failure('invalid_step_arguments', 'This data step requires a Gherkin table.', **step.at(), **entry.reference())


def _bsl(run, code, /, *, source=True, **params):
    result = run.call('execute_code', context='server', code=code, source=source, parameters=params,
                      timeout=min(run.left(), 3600))
    return result.get('result')


def compatibility_mode(run, entry, args, step):
    expected = run.text(args[0]).replace('.', '_').lower()
    mode = _bsl(run, 'Попытка\n'
                     'Результат = Строка(Метаданные.РежимСовместимости);\n'
                     'Исключение\n'
                     'Результат = Строка(Ложь);\n'
                     'КонецПопытки;')
    if not isinstance(mode, str):
        raise Failure('observation_incomplete', 'The configuration compatibility mode could not be read.')
    return expected in mode.lower()


def _ident(name):
    if not isinstance(name, str) or not re.fullmatch(r'[^\W\d]\w*', name):
        raise Failure('invalid_step_arguments', 'The metadata or attribute name is not an identifier.')
    return name


def _meta(name, default=None):
    parts = name.split('.')
    if len(parts) == 1 and default:
        prefix, name = default, parts[0]
    elif len(parts) == 2:
        prefix, name = parts
    else:
        raise Failure('invalid_step_arguments', 'Use a metadata kind and object name.')
    prefix = key(prefix)
    if (kind := _KINDS.get(_ENGLISH.get(prefix, prefix))) is None:
        raise Failure('invalid_step_arguments', 'The metadata object kind is unavailable in this step.')
    category, manager, create = kind
    name = _ident(name)
    return f'{category}.{name}', f'{manager}[Параметры["name"]]', create, name


def _attribute(field):
    return _ident(_ATTRIBUTE_NAMES.get(field.casefold(), field))


def _find(run, metadata, filters, *, unique=False, allow_empty=False, typed=False, source=True):
    full, _, _, _ = _meta(metadata)
    if not typed:
        filters = _typed_fields(run, full, filters, source=source)
    where, params = [], {}
    for index, (field, value) in enumerate(filters.items()):
        name = f'p{index}'
        where.append(f'Источник.{_attribute(field)} = &{name}')
        params[name] = value
    if not where:
        raise Failure('invalid_step_arguments', 'Specify at least one selection attribute.')
    ref = '1 КАК Найдено' if full.startswith('Регистр') else 'Источник.Ссылка КАК Ссылка'
    query = f'ВЫБРАТЬ ПЕРВЫЕ 2 {ref} ИЗ {full} КАК Источник ГДЕ ' + ' И '.join(where)
    result = run.call('execute_query', query=query, parameters=params, limit=2, source=source, timeout=min(run.left(), 3600))
    rows = result['rows']
    if not rows:
        if allow_empty:
            return _bsl(run, 'Результат = ПредопределенноеЗначение(Параметры["name"]);',
                        name=full + '.ПустаяСсылка', source=source)
        return None
    if len(rows) > 1 and unique:
        raise Failure('ambiguous_target', 'Several objects match the supplied attributes.')
    return rows[0].get('Ссылка') or True


def _typed_fields(run, metadata, fields, *, source=True):
    if not fields:
        return fields
    descriptors = _bsl(run, '''
        Схема = Новый СхемаЗапроса;
        Схема.УстановитьТекстЗапроса("ВЫБРАТЬ * ИЗ " + Параметры["meta"]);
        Результат = Новый Соответствие;
        Для Каждого Поле Из Схема.ПакетЗапросов.Получить(0).Колонки Цикл
            Если ТипЗнч(Поле) = Тип("КолонкаВложеннаяТаблицаСхемыЗапроса") Тогда Продолжить; КонецЕсли;
            Имя = Поле.Псевдоним;
            ИсходноеЗначение = Параметры["fields"][Имя];
            ТипПоля = Поле.ТипЗначения;
            Если ИсходноеЗначение = Неопределено Тогда Продолжить; КонецЕсли;
            Если ТипЗнч(ИсходноеЗначение) = Тип("Соответствие") Тогда
                Результат.Вставить(Имя, Новый Структура("value", ИсходноеЗначение));
                Продолжить;
            КонецЕсли;
            Типы = ТипПоля.Типы();
            Если ТипЗнч(ИсходноеЗначение) = Тип("Строка") И Не ТипПоля.СодержитТип(Тип("Строка"))
                И Типы.Количество() = 1 И ЗначениеЗаполнено(ИсходноеЗначение) Тогда
                МетаданныеПоля = Метаданные.НайтиПоТипу(Типы[0]);
                Если МетаданныеПоля <> Неопределено Тогда
                    Если Метаданные.Справочники.Содержит(МетаданныеПоля) Или Метаданные.ПланыВидовХарактеристик.Содержит(МетаданныеПоля) Тогда
                        ПолеПоиска = "Наименование";
                        Свойства = Метаданные.СвойстваОбъектов;
                        Если МетаданныеПоля.ОсновноеПредставление = Свойства.ОсновноеПредставлениеСправочника.ВВидеКода
                            Или МетаданныеПоля.ОсновноеПредставление = Свойства.ОсновноеПредставлениеПланаВидовХарактеристик.ВВидеКода Тогда
                            ПолеПоиска = "Код";
                        КонецЕсли;
                        Результат.Вставить(Имя, Новый Структура("ref,field,search", МетаданныеПоля.ПолноеИмя(), ПолеПоиска, ИсходноеЗначение));
                        Продолжить;
                    ИначеЕсли Метаданные.Перечисления.Содержит(МетаданныеПоля) Тогда
                        Совпадения = Новый Массив;
                        Для Каждого ЗначениеПеречисления Из МетаданныеПоля.ЗначенияПеречисления Цикл
                            Кандидат = Перечисления[МетаданныеПоля.Имя][ЗначениеПеречисления.Имя];
                            Если Строка(Кандидат) = ИсходноеЗначение Или ЗначениеПеречисления.Имя = ИсходноеЗначение Тогда
                                Совпадения.Добавить(Кандидат);
                            КонецЕсли;
                        КонецЦикла;
                        Если Совпадения.Количество() <> 1 Тогда ВызватьИсключение "The enumeration value is unresolved: " + Имя; КонецЕсли;
                        ИсходноеЗначение = Совпадения[0];
                    КонецЕсли;
                ИначеЕсли Типы[0] = Тип("Число") Тогда
                    ИсходноеЗначение = Число(ИсходноеЗначение);
                ИначеЕсли Типы[0] = Тип("Дата") И Параметры["dates"][Имя] <> Неопределено Тогда
                    ИсходноеЗначение = Параметры["dates"][Имя];
                ИначеЕсли Типы[0] = Тип("Булево") Тогда
                    Флаг = НРег(ИсходноеЗначение);
                    Если Флаг = "true" Или Флаг = "истина" Тогда
                        ИсходноеЗначение = Истина;
                    ИначеЕсли Флаг = "false" Или Флаг = "ложь" Тогда
                        ИсходноеЗначение = Ложь;
                    Иначе
                        ВызватьИсключение "Invalid boolean value: " + Имя;
                    КонецЕсли;
                КонецЕсли;
            КонецЕсли;
            Итог = ТипПоля.ПривестиЗначение(ИсходноеЗначение);
            Если ЗначениеЗаполнено(ИсходноеЗначение) И Не ЗначениеЗаполнено(Итог) Тогда
                ВызватьИсключение "Type conversion would erase the supplied value: " + Имя;
            КонецЕсли;
            Результат.Вставить(Имя, Новый Структура("value", Итог));
        КонецЦикла;
    ''', meta=metadata, fields=fields, source=source, dates={name: parsed for name, value in fields.items()
                                             if isinstance(value, str) and (parsed := _date_value(value)) is not None})
    normalized = {name.casefold(): entry for name, entry in descriptors.items()}
    output = {}
    for name, value in fields.items():
        if value is None:
            output[name] = value
            continue
        entry = normalized.get(name.casefold())
        if entry is None:
            raise Failure('invalid_step_arguments', 'The attribute does not exist in this metadata object.', attribute=name)
        if 'ref' in entry:
            resolved = _find(run, entry['ref'], {entry['field']: entry['search']}, unique=True, typed=True, source=source)
            if not isinstance(resolved, dict) or resolved.get('$type') != 'ref':
                raise Failure('target_not_found', 'The reference presentation was not found.', attribute=name)
            output[name] = resolved
        else:
            output[name] = entry['value']
    return output


def _reference(run, value, *, source=True):
    if isinstance(value, dict) and value.get('$type') == 'ref':
        return value
    if not isinstance(value, str):
        raise Failure('invalid_step_arguments', 'Expected a typed 1C reference or a navigation link.')
    if value.startswith('FindByAttribute:'):
        fields = value[len('FindByAttribute:'):].split(';', 2)
        if len(fields) != 3:
            raise Failure('invalid_step_arguments', 'Use FindByAttribute:Metadata;Attribute;Value.')
        metadata, attribute, search = fields
        return _find(run, metadata, {attribute: search}, allow_empty=True, source=source)
    if '?refName=' in value:
        metadata, ref = url_decode(value).split('?refName=', 1)
        full, _, _, _ = _meta(metadata.split('e1cib/data/', 1)[-1])
        return _bsl(run, 'Результат = ПредопределенноеЗначение(Параметры["name"]);',
                    name=f'{full}.{_ident(ref)}', source=source)
    ref = run.R._navigation_links.from_link(value)
    if not ref['ok']:
        raise Failure(ref['code'], ref['error'])
    return dict(**{'$type': 'ref'}, metadata=ref['metadata'], uuid=ref['uuid'])


def _table_value(run, value, *, use_variables=False, date=False):
    value = run.value(value)
    if not isinstance(value, str):
        return value
    if use_variables:
        if run.scope.fixtures.actual(value) in run.scope.fixtures:
            return run.scope.fixtures[value]
        found, saved = run.scope.lookup(value)
        if found:
            return saved
    if value.startswith(('e1cib/data/', 'e1c://', 'FindByAttribute:')):
        return _reference(run, value)
    if value.startswith(('Перечисление.', 'Enum.')) and len(value.split('.')) == 3:
        _, name, member = value.split('.')
        return {'$type': 'enum', 'metadata': 'Перечисление.' + _ident(name), 'value': _ident(member)}
    if value.startswith('ValueStoragePath:'):
        return {'storage_xml': run.program.project.resource(value[17:], run.step.path).read_text(encoding='utf-8-sig')}
    if value.startswith('ValueStorage:'):
        return {'storage_xml': '<d1p1:ValueStorage xmlns:d1p1="http://v8.1c.ru/data">'
                + value[13:] + '</d1p1:ValueStorage>'}
    return (_date_value(value) or value) if date else value


def _date_value(value):
    for style in ('%d.%m.%Y %H:%M:%S', '%d.%m.%Y', '%Y-%m-%d'):
        try:
            result = datetime.strptime(value, style)
        except ValueError:
            continue
        return {'$type': 'date', 'value': result.isoformat()}
    return None


_FILL = '''
Для Каждого Рекв Из Реквизиты Цикл
    ЗначениеРеквизита = Рекв.Значение;
    Если ТипЗнч(ЗначениеРеквизита) = Тип("Соответствие") Тогда
        XML = ЗначениеРеквизита["storage_xml"];
        Если XML <> Неопределено Тогда
            Читатель = Новый ЧтениеXML;
            Читатель.УстановитьСтроку(XML);
            ЗначениеРеквизита = ПрочитатьXML(Читатель);
            Читатель.Закрыть();
        КонецЕсли;
    КонецЕсли;
    ОписаниеРеквизита = Схема.Найти(Рекв.Ключ);
    Если ТипЗнч(ЗначениеРеквизита) = Тип("Строка") И ТипЗнч(ОбъектЗаписи[Рекв.Ключ]) = Тип("Булево") Тогда
        ЗначениеФлага = НРег(ЗначениеРеквизита);
        Если ЗначениеФлага = "true" Или ЗначениеФлага = "истина" Тогда
            ЗначениеРеквизита = Истина;
        ИначеЕсли ЗначениеФлага = "false" Или ЗначениеФлага = "ложь" Тогда
            ЗначениеРеквизита = Ложь;
        КонецЕсли;
    КонецЕсли;
    Если ОписаниеРеквизита <> Неопределено Тогда
        ТипыРеквизита = ОписаниеРеквизита.Тип.Типы();
        Если ТипыРеквизита.Количество() = 1 И ТипыРеквизита[0] = Тип("Число")
            И ТипЗнч(ЗначениеРеквизита) = Тип("Строка") И ЗначениеЗаполнено(ЗначениеРеквизита) Тогда
            ЗначениеРеквизита = Число(ЗначениеРеквизита);
        КонецЕсли;
        ЗначениеПослеПриведения = ОписаниеРеквизита.Тип.ПривестиЗначение(ЗначениеРеквизита);
        Если ЗначениеЗаполнено(ЗначениеРеквизита) И Не ЗначениеЗаполнено(ЗначениеПослеПриведения) Тогда
            ВызватьИсключение "Type conversion would erase the supplied value: " + Рекв.Ключ;
        КонецЕсли;
        ЗначениеРеквизита = ЗначениеПослеПриведения;
    КонецЕсли;
    ОбъектЗаписи[Рекв.Ключ] = ЗначениеРеквизита;
КонецЦикла;
'''


def _field_map(run, row, *, use_variables=False, skip_empty=False, skip=()):
    fields, names = {}, set()
    for column, value in row.items():
        name = _attribute(column)
        if name in skip or skip_empty and value == '':
            continue
        if name.casefold() in names:
            raise Failure('invalid_step_arguments', 'The attribute table repeats a name.', attribute=name)
        names.add(name.casefold())
        fields[name] = _table_value(run, value, use_variables=use_variables, date=name.casefold() in ('дата', 'период'))
    return fields


def _table(run, step, *, use_variables=False):
    return [_field_map(run, row, use_variables=use_variables) for row in syntax.table_dicts(step.table, step=step)]


def _pairs(run, step, *, use_variables=False, header=True):
    if not step.table or len(step.table[0]) != 2 or any(len(row) != 2 for row in step.table):
        raise Failure('invalid_step_arguments', 'Use a two-column table of attribute names and values.')
    rows = step.table[1:] if header else step.table
    if len({row[0].casefold() for row in rows}) != len(rows):
        raise Failure('invalid_step_arguments', 'The attribute table repeats a name.')
    return _field_map(run, dict(rows), use_variables=use_variables)


def _named_object(run, name):
    if run.scope.fixtures.actual(name) in run.scope.fixtures:
        return run.scope.fixtures[name]
    return run.scope.required(name)


def _describe_named(run, spec, variable, *, folder=False, initial=False, day=None):
    full, manager, create, name = _meta(spec)
    identifier = _ident(variable).casefold()
    if identifier in run.scope.fixture_definitions:
        raise Failure('duplicate_variable', 'The Initiator variable has already been described.', variable=variable)
    dated = full.startswith(('Документ.', 'БизнесПроцесс.', 'Задача.'))
    if dated != (day is not None) or dated and folder:
        raise Failure('invalid_step_arguments', 'The Initiator requires a date for documents, tasks and business processes.')
    if day is not None and not (isinstance(day, datetime) or isinstance(day, dict) and day.get('$type') == 'date'):
        raise Failure('invalid_step_arguments', 'The Initiator date argument must be a date.')
    if folder:
        create = 'СоздатьГруппу'
    suffix = day if day is not None else folder if folder else None
    fields = {}
    if full.startswith(('Справочник.', 'План')):
        fields['Наименование'] = variable
    if day is not None:
        fields['Дата'] = day
    template = f'''
    Ключ = Параметры["feature"] + "_" + Параметры["spec"] + "_" + Параметры["variable"] + "_";
    Если Параметры["suffix"] <> Неопределено Тогда Ключ = Ключ + Строка(Параметры["suffix"]); КонецЕсли;
    Хеширование = Новый ХешированиеДанных(ХешФункция.MD5);
    Хеширование.Добавить(Ключ);
    Хеш = НРег(СтрЗаменить(Хеширование.ХешСумма, " ", ""));
    Ид = Лев(Хеш, 8) + "-" + Сред(Хеш, 9, 4) + "-" + Сред(Хеш, 13, 4) + "-" + Сред(Хеш, 17, 4) + "-" + Сред(Хеш, 21, 12);
    Менеджер = {manager};
    Ссылка = Менеджер.ПолучитьСсылку(Новый УникальныйИдентификатор(Ид));
    ОбъектЗаписи = Ссылка.ПолучитьОбъект();
    Если ОбъектЗаписи = Неопределено Тогда
        ОбъектЗаписи = Менеджер.{create}();
        ОбъектЗаписи.УстановитьСсылкуНового(Ссылка);
        Если Параметры["initial"] Тогда ОбъектЗаписи.Заполнить(Неопределено); КонецЕсли;
        Реквизиты = Параметры["fields"];
        Схема = Метаданные.НайтиПоПолномуИмени(Параметры["meta"]).Реквизиты;
        Если Параметры["dated"] И Схема.Найти("Комментарий") <> Неопределено Тогда
            Реквизиты.Вставить("Комментарий", Параметры["variable"]);
        КонецЕсли;
        {_FILL}
        ОбъектЗаписи.Записать();
    КонецЕсли;
    Результат = Ссылка;
    '''
    ref = _bsl(run, template, name=name, spec=spec, meta=full, feature=run.feature.title, variable=variable,
               suffix=suffix, initial=initial, fields=fields, dated=dated)
    run.scope.fixture_definitions.add(identifier)
    run.set_fixture(variable, value_in(ref))
    if hasattr(run, 'initiator_undo'):
        _undo_state(run)['variables'][variable] = ref
    return ref


def _write_document(run, name, mode, *, navigation=False, throws=False, source=True, skip_unposted=False):
    selected = _MODE.get(key(mode))
    if selected is None:
        raise Failure('invalid_step_arguments', 'Unknown document write mode.')
    try:
        ref = _reference(run, name, source=source) if navigation else _named_object(run, name)
    except Failure as exc:
        if throws or not navigation or exc.result['code'] not in ('invalid_navigation_link', 'invalid_step_arguments'):
            raise
        run.diagnostics.append(exc.result)
        return False
    if not isinstance(ref, dict) or str(ref.get('metadata', '')).split('.')[0].casefold() not in ('документ', 'document'):
        raise Failure('invalid_step_arguments', 'The write step requires a document reference.')
    result = _bsl(run, '''
        Предыдущие = ПолучитьСообщенияПользователю(Истина);
        Результат = Новый Структура("written,error,messages", Ложь, "", Новый Массив);
        Попытка
            ДокОбъект = Параметры["ref"].ПолучитьОбъект();
            Если Не Параметры["skip_unposted"] Или ДокОбъект.Проведен Тогда
                ДокОбъект.Записать(РежимЗаписиДокумента[Параметры["mode"]]);
            КонецЕсли;
            Результат.written = Истина;
        Исключение
            Результат.error = ОписаниеОшибки();
        КонецПопытки;
        Для Каждого Сообщение Из ПолучитьСообщенияПользователю(Истина) Цикл
            Результат.messages.Добавить(Сообщение.Текст);
            Если Результат.written Тогда Сообщение.Сообщить(); КонецЕсли;
        КонецЦикла;
        Для Каждого Сообщение Из Предыдущие Цикл Сообщение.Сообщить(); КонецЦикла;
    ''', ref=ref, mode=selected, source=source, skip_unposted=skip_unposted)
    if result.get('written') is not True:
        details = dict(code='document_write_failed', error=result.get('error', 'Document write failed.'),
                       messages=result.get('messages', []))
        if throws:
            raise Failure(details['code'], details['error'], messages=details['messages'])
        run.diagnostics.append(dict(details, **run.step.at()))
    return result.get('written') is True


def _property_values(run, ref, fields):
    return _bsl(run, '''
        ОбъектЗаписи = Параметры["ref"].ПолучитьОбъект();
        Результат = Новый Соответствие;
        Для Каждого Имя Из Параметры["fields"] Цикл Результат.Вставить(Имя, ОбъектЗаписи[Имя]); КонецЦикла;
    ''', ref=ref, fields=list(fields))


def _edit_properties(run, ref, fields, *, filters=None):
    return _bsl(run, '''
        ОбъектЗаписи = Параметры["ref"].ПолучитьОбъект();
        Для Каждого Условие Из Параметры["filters"] Цикл
            Если ОбъектЗаписи[Условие.Ключ] <> Условие.Значение Тогда
                ВызватьИсключение "The selected object no longer matches the original criteria.";
            КонецЕсли;
        КонецЦикла;
        Реквизиты = Параметры["fields"];
        Схема = ОбъектЗаписи.Метаданные().Реквизиты;
    ''' + _FILL + '''
        ОбъектЗаписи.Записать();
        Результат = ОбъектЗаписи.Ссылка;
    ''', ref=ref, fields=fields, filters=filters or {})


def _collection(run, ref, selector, rows, *, movements=False, compare=False, exchange=False):
    # Select the actual tabular part or document movement set by metadata name.
    selector = _ident(selector.split('.')[-1])
    collection = 'Документ.Движения[Параметры["part"]]' if movements else 'Документ[Параметры["part"]]'
    metadata = ('Коллекция.Метаданные()' if movements else
                'Документ.Метаданные().ТабличныеЧасти.Найти(Параметры["part"])')
    head = f'Документ = Параметры["ref"].ПолучитьОбъект(); Коллекция = {collection};\n'
    if movements:
        head += 'Коллекция.Отбор.Регистратор.Установить(Параметры["ref"]);\n'
    if compare:
        if movements:
            head += 'Коллекция.Прочитать();\n'
        actual = _bsl(run, head + '''
            Результат = Новый Массив;
            Для Каждого СтрокаКоллекции Из Коллекция Цикл
                Значения = Новый Соответствие;
                Для Каждого Имя Из Параметры["columns"] Цикл
                    Значения.Вставить(Имя, СтрокаКоллекции[Имя]);
                КонецЦикла;
                Результат.Добавить(Значения);
            КонецЦикла;
        ''', ref=ref, part=selector, columns=list(rows[0]) if rows else [])
        return run.check(_same_data(actual, rows), 'The document rows or movements differ.', actual=actual, expected=rows)
    fill = _FILL
    if movements:
        fill = '''
            ОбъектЗаписи.Регистратор = Параметры["ref"];
            Если Реквизиты["Период"] = Неопределено Или Реквизиты["Период"] = "" Тогда
                Реквизиты.Вставить("Период", Документ.Дата);
            КонецЕсли;
        ''' + _REGISTER_FILL
    return _bsl(run, head + f'''
        Описание = {metadata};
        Схема = Описание.Реквизиты;
        Коллекция.Очистить();
        Для Каждого Реквизиты Из Параметры["rows"] Цикл
            ОбъектЗаписи = Коллекция.Добавить();
            {fill}
        КонецЦикла;
    ''' + ('Коллекция.Записать();' if movements else
           'Документ.ОбменДанными.Загрузка = Параметры["exchange"]; Документ.Записать();') + ' Результат = Истина;',
                ref=ref, part=selector, rows=rows, exchange=exchange)


def _comparable(value):
    if isinstance(value, dict):
        if value.get('$type') == 'ref':
            return value.get('metadata'), value.get('uuid')
        if value.get('$type') == 'date':
            return value.get('value')
        return {k: _comparable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_comparable(item) for item in value]
    return values.text(value)


def _same_data(actual, expected):
    if type(actual) is bool and isinstance(expected, str):
        return expected.casefold() in (('истина', 'true', 'да', 'yes') if actual else ('ложь', 'false', 'нет', 'no'))
    if isinstance(actual, (int, float, Decimal)) and type(actual) is not bool and isinstance(expected, str):
        return bool(re.fullmatch(r'[-+]?\d+(?:[.,]\d+)?', expected)) and Decimal(str(actual)) == Decimal(expected.replace(',', '.'))
    if isinstance(actual, dict) and isinstance(expected, dict) and '$type' not in actual:
        return set(actual) == set(expected) and all(_same_data(actual[k], expected[k]) for k in actual)
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(_same_data(a, b) for a, b in zip(actual, expected))
    return _comparable(actual) == _comparable(expected)


def initiator(run, entry, raw_args, step):
    args = [run.text(a) for a in raw_args]
    name = entry.identifier
    if name.startswith('янахожуилисоздаю'):
        return _describe_named(run, args[0], args[1], folder='группу' in name, initial='начальным' in name,
                               day=_table_value(run, raw_args[2], date=True) if len(args) == 3 else None)
    if name.startswith('язаписываюдокумент'):
        return _write_document(run, *args, navigation='навигационной' in name, throws='исключения' in name)
    if 'параметрсеанса' in name:
        run.set_fixture(args[1], value_in(_bsl(run, 'Результат = ПараметрыСеанса[Параметры["name"]];', name=_ident(args[0]))))
        return True
    if name == 'язапоминаювпеременнуюзначение':
        value = run.value(raw_args[1])
        run.set_fixture(args[0], value)
        if hasattr(run, 'initiator_values'):
            run.initiator_values.add(args[0])
        return True
    if 'константу' in name:
        value = _named_object(run, args[1])
        if hasattr(run, 'initiator_undo'):
            state = _undo_state(run)
            name = _ident(args[0])
            if not any(existing.casefold() == name.casefold() for existing in state['constants']):
                old = _bsl(run, 'Результат = Новый Структура("value", Константы[Параметры["name"]].Получить());',
                           name=name)
                if not isinstance(old, dict) or 'value' not in old:
                    raise Failure('observation_incomplete', 'The original constant value could not be saved.')
                state['constants'][name] = old['value']
        return _set_constant(run, args[0], value)
    if 'записирегистрасведений' in name:
        metadata = 'РегистрСведений.' + args[0]
        rows = _table(run, step, use_variables=True)
        if not hasattr(run, 'initiator_undo'):
            return _record(run, metadata, rows, use_sets=True, exchange=True)
        state = _undo_state(run)
        recorded = _record(run, metadata, rows, use_sets=True, exchange=True, capture=True)
        if not isinstance(recorded, list):
            raise Failure('observation_incomplete', 'The Initiator did not confirm the keys of its saved records.')
        state['registers'].extend(recorded)
        return True
    if 'движени' in name or 'табличнуючасть' in name:
        check = 'проверяю' in name
        first, second = args[:2]
        selector, variable = (second, first) if 'идентичны' in name else (first, second)
        return _collection(run, _named_object(run, variable), selector, _table(run, step, use_variables=True),
                           movements='движени' in name, compare=check)
    ref = _named_object(run, args[0])
    if 'заполненияобъекта' in name:
        matched = _bsl(run, 'Результат = Параметры["ref"].ПолучитьОбъект().ПроверитьЗаполнение();', ref=ref)
        return run.check(matched is True, 'The platform fill check failed.')
    fields = _pairs(run, step, use_variables=True)
    if 'проверяю' in name:
        actual = _property_values(run, ref, fields)
        return run.check(_same_data(actual, fields), 'The object attributes differ.',
                         actual=actual, expected=fields)
    return _edit_properties(run, ref, fields)


def _set_constant(run, name, value):
    return _bsl(run, 'Константы[Параметры["name"]].Установить(Параметры["value"]); Результат = Истина;',
                name=_ident(name), value=value)


def _undo_state(run, *, create=True):
    case = run.case
    source = run.sessions.target(source=True)
    key = (source.entry.id, source.stamp, case.feature.path, case.scenario.line, case.example_line)
    state = run.initiator_undo
    if create:
        return state.setdefault(key, dict(constants={}, variables={}, registers=[]))
    return state.get(key)


def undo_fixtures(run, entry, args, step):
    state = _undo_state(run, create=False) if run.initiator_undo else None
    state = state or dict(constants={}, variables={}, registers=[])
    references = [value for value in state['variables'].values()
                  if isinstance(value, dict) and value.get('$type') == 'ref']
    if state['constants'] or state['registers'] or references:
        restored = _bsl(run, '''
            НачатьТранзакцию();
            Попытка
                Для Каждого Запись Из Параметры["constants"] Цикл
                    Константы[Запись.Ключ].Установить(Запись.Значение);
                КонецЦикла;
                Для Каждого Запись Из Параметры["registers"] Цикл
                    Менеджер = РегистрыСведений[Запись["name"]];
                    Если Запись["recorder"] Тогда
                        Набор = Менеджер.СоздатьНаборЗаписей();
                        Набор.Отбор.Регистратор.Установить(Запись["fields"]["Регистратор"]);
                        Набор.ОбменДанными.Загрузка = Истина;
                        Набор.Записать(Истина);
                    Иначе
                        СтрокаРегистра = Менеджер.СоздатьМенеджерЗаписи();
                        Для Каждого Поле Из Запись["fields"] Цикл
                            СтрокаРегистра[Поле.Ключ] = Поле.Значение;
                        КонецЦикла;
                        СтрокаРегистра.Удалить();
                    КонецЕсли;
                КонецЦикла;
                Для Каждого Ссылка Из Параметры["refs"] Цикл
                    МетаОбъект = Ссылка.Метаданные();
                    Если Метаданные.Перечисления.Содержит(МетаОбъект) Тогда Продолжить; КонецЕсли;
                    ОбъектЗаписи = Ссылка.ПолучитьОбъект();
                    Если ОбъектЗаписи <> Неопределено Тогда
                        Если Метаданные.Справочники.Содержит(МетаОбъект)
                            И ОбъектЗаписи.Предопределенный Тогда Продолжить; КонецЕсли;
                        Если Метаданные.Документы.Содержит(МетаОбъект) Тогда
                            Для Каждого НаборДвижений Из ОбъектЗаписи.Движения Цикл
                                НаборДвижений.Очистить();
                                НаборДвижений.Записывать = Истина;
                            КонецЦикла;
                            ОбъектЗаписи.Движения.Записать();
                        КонецЕсли;
                        ОбъектЗаписи.ОбменДанными.Загрузка = Истина;
                        ОбъектЗаписи.Удалить();
                    КонецЕсли;
                КонецЦикла;
                ЗафиксироватьТранзакцию();
                Результат = Истина;
            Исключение
                ОтменитьТранзакцию();
                ВызватьИсключение;
            КонецПопытки;
        ''', constants=state['constants'], registers=state['registers'], refs=references)
        run.check(restored is True, 'The platform did not confirm the Initiator rollback.')
    for variable in state['variables'].keys() | run.initiator_values:
        run.scope.fixtures.pop(run.scope.fixtures.actual(variable), None)
        run.scope.local.pop(run.scope.local.actual(variable), None)
        run.scope.fixture_definitions.discard(variable.casefold())
    state['constants'].clear()
    state['registers'].clear()
    state['variables'].clear()
    run.initiator_values.clear()
    return True


_REGISTER_SCHEMA = '''
Описание = Метаданные.НайтиПоПолномуИмени(Параметры["meta"]);
Схема = Описание.Реквизиты;
ПоляКлюча = Новый Массив;
Для Каждого Измерение Из Описание.Измерения Цикл
    ПоляКлюча.Добавить(Измерение.Имя);
КонецЦикла;
Для Каждого СтандартноеПоле Из Описание.СтандартныеРеквизиты Цикл
    Если СтандартноеПоле.Имя = "Период" Тогда ПоляКлюча.Добавить("Период"); КонецЕсли;
КонецЦикла;
'''


_REGISTER_FILL = _FILL.replace('ОписаниеРеквизита = Схема.Найти(Рекв.Ключ);', '''
    Если Рекв.Ключ = "ВидДвижения" И ТипЗнч(ЗначениеРеквизита) = Тип("Строка") Тогда
        Если НРег(ЗначениеРеквизита) = "receipt" Тогда ЗначениеРеквизита = "Приход"; КонецЕсли;
        Если НРег(ЗначениеРеквизита) = "expense" Тогда ЗначениеРеквизита = "Расход"; КонецЕсли;
        ЗначениеРеквизита = ВидДвиженияНакопления[ЗначениеРеквизита];
    КонецЕсли;
    ОписаниеРеквизита = Схема.Найти(Рекв.Ключ);
    Если ОписаниеРеквизита = Неопределено Тогда ОписаниеРеквизита = Описание.Измерения.Найти(Рекв.Ключ); КонецЕсли;
    Если ОписаниеРеквизита = Неопределено Тогда ОписаниеРеквизита = Описание.Ресурсы.Найти(Рекв.Ключ); КонецЕсли;
    Если ОписаниеРеквизита = Неопределено Тогда
        Для Каждого СтандартноеПоле Из Описание.СтандартныеРеквизиты Цикл
            Если НРег(СтандартноеПоле.Имя) = НРег(Рекв.Ключ) Тогда
                ОписаниеРеквизита = СтандартноеПоле;
                Прервать;
            КонецЕсли;
        КонецЦикла;
    КонецЕсли;
''')


def _record(run, metadata, rows, *, use_sets=False, exchange=False, capture=False):
    full, manager, _, name = _meta(metadata)
    by_recorder = 'Истина' if full.startswith('РегистрНакопления.') else (
        'Описание.WriteMode = Metadata.ObjectProperties.RegisterWriteMode.RecorderSubordinate')
    code = _REGISTER_SCHEMA + f'''
        Менеджер = {manager};
        ПоРегистратору = {by_recorder};
        Если ПоРегистратору Тогда
            ПоляКлюча.Очистить();
            ПоляКлюча.Добавить("Регистратор");
        КонецЕсли;
        КлючиЗаписей = Новый Массив;
        Наборы = Новый Соответствие;
        Для Каждого Реквизиты Из Параметры["rows"] Цикл
            Если ПоРегистратору Или (Параметры["sets"] Или Параметры["exchange"]) И ПоляКлюча.Количество() > 0 Тогда
                Буфер = Менеджер.СоздатьНаборЗаписей();
                ОбъектЗаписи = Буфер.Добавить();
                {_REGISTER_FILL}
                ЗначенияКлюча = Новый Массив;
                Для Каждого ИмяКлюча Из ПоляКлюча Цикл
                    Если Реквизиты[ИмяКлюча] = Неопределено Тогда
                        ВызватьИсключение "The record set needs a complete filter: " + ИмяКлюча;
                    КонецЕсли;
                    ЗначенияКлюча.Добавить(ОбъектЗаписи[ИмяКлюча]);
                КонецЦикла;
                Если ПоРегистратору И Не ЗначениеЗаполнено(ЗначенияКлюча[0]) Тогда
                    ВызватьИсключение "The record set needs a nonempty recorder reference.";
                КонецЕсли;
                КлючНабора = ЗначениеВСтрокуВнутр(ЗначенияКлюча);
                Набор = Наборы[КлючНабора];
                Если Набор = Неопределено Тогда
                    Набор = Менеджер.СоздатьНаборЗаписей();
                    Для Каждого ИмяКлюча Из ПоляКлюча Цикл
                        Набор.Отбор[ИмяКлюча].Установить(ОбъектЗаписи[ИмяКлюча]);
                    КонецЦикла;
                    Набор.ОбменДанными.Загрузка = Параметры["exchange"];
                    Наборы.Вставить(КлючНабора, Набор);
                    Если Параметры["capture"] Тогда
                        КлючЗаписи = Новый Структура;
                        Для Каждого ИмяКлюча Из ПоляКлюча Цикл
                            КлючЗаписи.Вставить(ИмяКлюча, ОбъектЗаписи[ИмяКлюча]);
                        КонецЦикла;
                        КлючиЗаписей.Добавить(Новый Структура("name,recorder,fields",
                                                                   Параметры["name"], ПоРегистратору, КлючЗаписи));
                    КонецЕсли;
                КонецЕсли;
                ЗаполнитьЗначенияСвойств(Набор.Добавить(), ОбъектЗаписи);
            Иначе
                ОбъектЗаписи = Менеджер.СоздатьМенеджерЗаписи();
                {_REGISTER_FILL}
                ОбъектЗаписи.Записать(Истина);
                Если Параметры["capture"] Тогда
                    КлючЗаписи = Новый Структура;
                    Для Каждого ИмяКлюча Из ПоляКлюча Цикл
                        КлючЗаписи.Вставить(ИмяКлюча, ОбъектЗаписи[ИмяКлюча]);
                    КонецЦикла;
                    КлючиЗаписей.Добавить(Новый Структура("name,recorder,fields",
                                                               Параметры["name"], ПоРегистратору, КлючЗаписи));
                КонецЕсли;
            КонецЕсли;
        КонецЦикла;
        Для Каждого ЭлементНабора Из Наборы Цикл
            ЭлементНабора.Значение.Записать(Истина);
        КонецЦикла;
        Результат = ?(Параметры["capture"], КлючиЗаписей, Истина);
    '''
    if capture:
        code = ('НачатьТранзакцию(); Попытка\n' + code + '\nЗафиксироватьТранзакцию();\n'
                'Исключение ОтменитьТранзакцию(); ВызватьИсключение; КонецПопытки;')
    return _bsl(run, code, name=name, meta=full, rows=rows, sets=use_sets, exchange=exchange, capture=capture)


def _edit_record(run, metadata, fields, *, delete=False):
    full, manager, _, name = _meta(metadata)
    if not fields:
        raise Failure('invalid_step_arguments', 'Provide selection values for the record.')
    opening = _REGISTER_SCHEMA + f'''
        Если Описание.WriteMode = Metadata.ObjectProperties.RegisterWriteMode.RecorderSubordinate Тогда
            ВызватьИсключение "A single-record operation requires an independent information register.";
        КонецЕсли;
        ОбъектЗаписи = {manager}.СоздатьМенеджерЗаписи();
    '''
    prepare = f'Реквизиты = Параметры["fields"];\n{_REGISTER_FILL}'
    read_record = '''
        ОбъектЗаписи.Прочитать();
        Если Не ОбъектЗаписи.Выбран() Тогда
            ВызватьИсключение "The selected register record is no longer available.";
        КонецЕсли;
    '''
    if not delete:
        return _bsl(run, opening + prepare + '''
        Для Каждого ИмяКлюча Из ПоляКлюча Цикл
            Если Реквизиты[ИмяКлюча] = Неопределено Тогда
                ВызватьИсключение "The register update needs a complete key: " + ИмяКлюча;
            КонецЕсли;
        КонецЦикла;
        ''' + read_record + _REGISTER_FILL + 'ОбъектЗаписи.Записать(Истина); Результат = Истина;',
                    name=name, meta=full, fields=fields)
    selection = _bsl(run, opening + prepare + '''
        Фильтр = Новый Соответствие;
        Для Каждого Поле Из Реквизиты Цикл
            Фильтр.Вставить(Поле.Ключ, ОбъектЗаписи[Поле.Ключ]);
        КонецЦикла;
        Результат = Новый Структура("keys,filter", ПоляКлюча, Фильтр);
    ''', name=name, meta=full, fields=fields)
    keys, filters = selection['keys'], selection['filter']
    conditions = {f'p{index}': (_ident(column), value) for index, (column, value) in enumerate(filters.items())}
    where = ' И '.join(f'Данные.{column} = &{param}' for param, (column, _) in conditions.items())
    columns = ', '.join(f'Данные.{_ident(column)} КАК {column}' for column in keys) or '1 КАК Найдено'
    query = f'ВЫБРАТЬ ПЕРВЫЕ 2 {columns} ИЗ {full} КАК Данные ГДЕ {where}'
    candidates = run.call('execute_query', query=query, parameters={p: v for p, (_, v) in conditions.items()},
                          limit=2, source=True, timeout=min(run.left(), 3600))['rows']
    if len(candidates) != 1:
        raise Failure('ambiguous_target' if candidates else 'target_not_found',
                      'The supplied register filters must match exactly one record.')
    return _bsl(run, opening + '''
        Для Каждого ИмяКлюча Из ПоляКлюча Цикл
            ОбъектЗаписи[ИмяКлюча] = Параметры["record_key"][ИмяКлюча];
        КонецЦикла;
    ''' + read_record + '''
        Для Каждого Поле Из Параметры["filter"] Цикл
            Если ОбъектЗаписи[Поле.Ключ] <> Поле.Значение Тогда
                ВызватьИсключение "The selected register record no longer matches the filters.";
            КонецЕсли;
        КонецЦикла;
        ОбъектЗаписи.Удалить();
        Результат = Истина;
    ''', name=name, meta=full, record_key=candidates[0], filter=filters)


def _object_create(run, metadata, fields, *, ref=None, folder=False, posted=False, exchange=False):
    full, manager, create, name = _meta(metadata)
    if folder:
        create = 'СоздатьГруппу'
    return _bsl(run, f'''
        Ссылка = Параметры["ref"];
        ОбъектЗаписи = Неопределено;
        Если Ссылка <> Неопределено Тогда ОбъектЗаписи = Ссылка.ПолучитьОбъект(); КонецЕсли;
        Если ОбъектЗаписи = Неопределено Тогда
            ОбъектЗаписи = {manager}.{create}();
            Если Ссылка <> Неопределено Тогда ОбъектЗаписи.УстановитьСсылкуНового(Ссылка); КонецЕсли;
        КонецЕсли;
        Реквизиты = Параметры["fields"];
        Схема = Метаданные.НайтиПоПолномуИмени(Параметры["meta"]).Реквизиты;
        {_FILL}
        ОбъектЗаписи.ОбменДанными.Загрузка = Параметры["exchange"];
        Если Параметры["document"] И Не ЗначениеЗаполнено(ОбъектЗаписи.Номер) Тогда
            ОбъектЗаписи.УстановитьНовыйНомер();
        КонецЕсли;
        ОбъектЗаписи.Записать();
        Если Параметры["posted"] Тогда
            ОбъектЗаписи.ОбменДанными.Загрузка = Ложь;
            ОбъектЗаписи.Записать(РежимЗаписиДокумента.Проведение);
        КонецЕсли;
        Результат = ОбъектЗаписи.Ссылка;
    ''', name=name, meta=full, ref=ref, fields=fields, posted=posted, exchange=exchange,
                document=full.startswith('Документ.'))


def _default_kind(name):
    for prefixes, kind in (
        (('планавидовхарактеристик', 'chartofcharacteristictypes'), 'ПланВидовХарактеристик'),
        (('планасчетов', 'chartofaccounts'), 'ПланСчетов'),
        (('регистранакоплен', 'accumulationregister'), 'РегистрНакопления'),
        (('регистрасведен', 'informationregister'), 'РегистрСведений'),
        (('бизнеспроцесс', 'businessprocess'), 'БизнесПроцесс'),
        (('документ', 'document'), 'Документ'),
    ):
        if any(s in name for s in prefixes):
            return kind
    return 'Справочник'


def preparation(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    if name in ('явыполняюкодивставляювпеременную', 'iexecutecodeandputtovarible'):
        run.set(args[1], value_in(_bsl(run, 'Результат = ' + args[0] + ';')))
        return True
    if 'константу' in name or 'refillconstant' in name:
        return _set_constant(run, args[0], _table_value(run, raw_args[1]))
    if 'параметрсеанса' in name:
        return _bsl(run, 'ПараметрыСеанса[Параметры["name"]] = Параметры["value"]; Результат = Истина;',
                    name=_ident(args[0]), value=_table_value(run, raw_args[1]))
    rows = syntax.table_dicts(step.table, step=step)
    if 'табличнуючасть' in name or 'refillobjecttabularsection' in name:
        if not rows:
            raise Failure('invalid_step_arguments', 'The tabular part needs an object reference.')
        by_ref = {}
        for row in rows:
            link = row.get('Ссылка', row.get('Ref'))
            if not link:
                raise Failure('invalid_step_arguments', 'A tabular-part row needs a Ref column.')
            by_ref.setdefault(link, []).append(_field_map(run, row, skip=('Ссылка', 'НомерСтроки'), skip_empty=True))
        for link, group in by_ref.items():
            _collection(run, _reference(run, link), args[0], group, exchange=True)
        return True
    default_kind = _default_kind(name)
    full, _, _, _ = _meta(args[0], default_kind)
    exchange = full.startswith('Документ.') or 'обменданными' in name or 'dataexchangeload' in name
    if full.startswith('Регистр'):
        sets = 'наборы' in name or 'recordsets' in name
        return _record(run, full, [_field_map(run, row, skip=('НомерСтроки',), skip_empty=True) for row in rows],
                       use_sets=sets, exchange=exchange)
    for row in rows:
        link = row.get('Ссылка', row.get('Ref'))
        if not link:
            raise Failure('invalid_step_arguments', 'A prepared object row needs its navigation link in Ref.')
        ref = _reference(run, link)
        if not isinstance(ref, dict) or ref.get('metadata', '').casefold() != full.casefold():
            raise Failure('invalid_step_arguments', 'The prepared object reference points to another type.')
        fields = _field_map(run, row, skip=('Ссылка', 'ЭтоГруппа', 'Проведен'), skip_empty=True)
        _object_create(run, full, fields, ref=ref, folder=key(row.get('ЭтоГруппа', row.get('IsFolder', ''))) in ('true', 'истина'),
                       posted=key(row.get('Проведен', row.get('Posted', ''))) in ('true', 'истина'), exchange=exchange)
    return True


def configured(run, entry, raw_args, step):
    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    saving = name.startswith('ясохраняювпеременнуюссылку')
    meta = args[1] if saving else args[0]
    full, _, _, _ = _meta(meta, _default_kind(name))
    criteria = None
    tail = raw_args[2:] if saving else raw_args[1:]
    if len(tail) == 2:
        criteria = {_attribute(run.text(tail[0])): _table_value(run, tail[1], use_variables=True)}
    fields = _pairs(run, step, use_variables=True, header=False) if step.table else {}
    fields = _typed_fields(run, full, fields)
    if criteria and fields:
        criteria = _typed_fields(run, full, criteria)
    if 'создаю' in name and not saving:
        if full.startswith('Регистр'):
            return _record(run, full, [fields])
        return _object_create(run, full, fields)
    if full.startswith('РегистрСведений.') and ('изменяю' in name or 'удаляю' in name):
        return _edit_record(run, full, fields, delete='удаляю' in name)
    reference = _find(run, full, criteria or fields, unique='изменяю' in name or 'удаляю' in name,
                      typed=bool(fields))
    if saving:
        run.check(reference is not None and reference is not True, 'The object reference was not found.')
        run.set(args[0], value_in(reference))
    elif 'существует' in name:
        matched = (reference is not None) != name.startswith('не')
        return matched if step.kind in ('if', 'elseif') else run.check(matched, 'The database object existence differs.')
    elif 'изменяю' in name:
        run.check(reference is not None and reference is not True, 'The object to change needs a confirmed reference.')
        return _edit_properties(run, reference, fields, filters=criteria or fields)
    elif 'удаляю' in name:
        run.check(reference is not None and reference is not True, 'The object to delete needs a confirmed reference.')
        return _bsl(run, '''
            ОбъектЗаписи = Параметры["ref"].ПолучитьОбъект();
            Для Каждого Условие Из Параметры["fields"] Цикл
                Если ОбъектЗаписи[Условие.Ключ] <> Условие.Значение Тогда
                    ВызватьИсключение "The selected object no longer matches the criteria.";
                КонецЕсли;
            КонецЦикла;
            ОбъектЗаписи.Удалить();
            Результат = Истина;
        ''', ref=reference, fields=fields)
    return True


def platform(run, entry, args, step):
    name = run.text(args[0])
    if entry.library == 'Роли':
        available = _bsl(run, 'Результат = РольДоступна(Параметры["role"]);', role=name)
        expected = entry.identifier == 'мнедоступнароль'
        return run.check(type(available) is bool and available is expected,
                         'The 1C role availability differs.')
    full, manager, _, name = _meta(name, 'Документ')
    return _bsl(run, f'{manager}.ОбновитьНумерациюОбъектов(); Результат = Истина;', name=name, meta=full)


def background(run, entry, args, step, *, timeout=None):
    conditional = step.kind in ('if', 'elseif')
    if timeout is None:
        timeout = async_timeout(run, step, run.text(args[0]) if args else 30)
    if timeout > 86400:
        raise Failure('invalid_step_arguments', 'The background job timeout must be 0–86400 seconds.')

    def idle():
        observed = _bsl(run, '''
            Результат = Новый Структура("idle,reason", Неопределено, "insufficient_rights");
            Если ПравоДоступа("Администрирование", Метаданные) Тогда
                Результат.reason = "";
                Отбор = Новый Структура("Состояние", СостояниеФоновогоЗадания.Активно);
                Если ФоновыеЗадания.ПолучитьФоновыеЗадания(Отбор).Количество() > 0 Тогда
                    Результат.idle = Ложь;
                Иначе
                    Попытка
                        Для Каждого Реквизит Из Метаданные.ОбщиеРеквизиты Цикл
                            Если Реквизит.РазделениеДанных
                                <> Метаданные.СвойстваОбъектов.РазделениеДанныхОбщегоРеквизита.Разделять Тогда
                                Продолжить;
                            КонецЕсли;
                            УсловиеРазделения = Реквизит.УсловноеРазделение;
                            Если УсловиеРазделения <> Неопределено
                                И Метаданные.Константы.Найти(УсловиеРазделения.Имя) = УсловиеРазделения
                                И Константы[УсловиеРазделения.Имя].Получить() = Ложь Тогда
                                Продолжить;
                            КонецЕсли;
                            Если Реквизит.ИспользованиеРазделяемыхДанных
                                = Метаданные.СвойстваОбъектов.ИспользованиеРазделяемыхДанныхОбщегоРеквизита.Независимо
                                Или ПараметрыСеанса[Реквизит.ИспользованиеРазделенияДанных.Имя] <> Ложь Тогда
                                Результат.reason = "data_scope_limited";
                                Прервать;
                            КонецЕсли;
                        КонецЦикла;
                    Исключение
                        Результат.reason = "data_scope_unavailable";
                    КонецПопытки;
                КонецЕсли;
                Если Результат.idle = Неопределено И Результат.reason = "" Тогда
                    Режим = НРег(Лев(СокрЛП(СтрокаСоединенияИнформационнойБазы()), 4));
                    Если Режим = "srvr" Тогда
                        Результат.idle = Истина;
                    ИначеЕсли Режим = "file" Тогда
                        Результат.reason = "sessions_unavailable";
                        Попытка
                            Сеансы = ПолучитьСеансыИнформационнойБазы();
                            Если Сеансы.Количество() > 1 Тогда
                                Результат.reason = "file_database_other_sessions";
                            ИначеЕсли Сеансы.Количество() = 1
                                И Сеансы[0].НомерСеанса = ПолучитьТекущийСеансИнформационнойБазы().НомерСеанса Тогда
                                Результат.idle = Истина;
                                Результат.reason = "";
                            КонецЕсли;
                        Исключение
                            Результат.reason = "sessions_unavailable";
                        КонецПопытки;
                    Иначе
                        Результат.reason = "database_mode_unavailable";
                    КонецЕсли;
                КонецЕсли;
            КонецЕсли;
        ''', source=False)
        if isinstance(observed, dict) and type(observed.get('idle')) is bool:
            return observed['idle']
        reason = observed.get('reason') if isinstance(observed, dict) else None
        message = {
            'data_scope_limited': 'Data separation limits which background jobs the selected session can see.',
            'data_scope_unavailable': 'The client could not confirm the background job visibility across data areas.',
            'file_database_other_sessions': 'Other sessions are connected to the file infobase. '
                                            '1C only exposes programmatic background jobs started by this client.',
            'sessions_unavailable': 'The client could not confirm the connected sessions of the file infobase.',
            'database_mode_unavailable': 'The connection mode of the infobase could not be established.',
        }.get(reason, 'The selected client user cannot confirm all infobase background jobs.')
        raise Failure('dependency_unavailable', message, reason=reason)

    matched = run.poll(timeout, idle, interval=1)
    return matched if conditional else run.check(matched, 'Active background jobs remain.')
