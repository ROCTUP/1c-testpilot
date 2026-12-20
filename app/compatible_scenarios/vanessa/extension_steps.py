"""Vanessa extension phrases implemented with Testpilot's regular client and BSL actions."""
import json
import re
import secrets
import string

from ..errors import Failure
from ..shared.bsl.language import value_in
from . import ui_steps as ui, values
from .data_steps import _bsl, _ident, _reference
from .file_steps import path
from .infobase_steps import _client
from .language_steps import async_timeout, code_text, save_to_variable


_CURRENT_FORM = '''
    _ТекущееОкно = Неопределено;
    _ОкноПриложения = Неопределено;
    Для Каждого ОкноПриложения Из ПолучитьОкна() Цикл
        Если ОкноПриложения.Заголовок = Параметры["window_title"]
            И ОкноПриложения.Содержимое.Количество() = 1 Тогда
            Если _ТекущееОкно <> Неопределено Тогда
                ВызватьИсключение "The active form title is ambiguous.";
            КонецЕсли;
            _ТекущееОкно = ОкноПриложения.Содержимое[0];
            _ОкноПриложения = ОкноПриложения;
        КонецЕсли;
    КонецЦикла;
    Если _ТекущееОкно = Неопределено Тогда ВызватьИсключение "The active form could not be resolved."; КонецЕсли;
    _CurrentWindow = _ТекущееОкно;
'''


def _form_code(run, code, /, **parameters):
    observed = run.call('get_active_window')
    if not observed.get('key') or not observed.get('title'):
        raise Failure('target_not_found', 'The selected client has no identifiable active window.')
    return _client(run, _CURRENT_FORM + code, window_title=observed['title'], **parameters)


def active_link(run):
    link = _form_code(run, 'Результат = _ОкноПриложения.ПолучитьНавигационнуюСсылку();')
    if not isinstance(link, str) or not link:
        raise Failure('observation_incomplete', 'The current form has no navigation link.')
    return link


def save_link(run, entry, args, step):
    save_to_variable(run, args[0], active_link(run))
    return True


def execute_bsl(run, entry, args, step, *, server=False, clipboard=False):
    code = code_text(run, step, [run.text(a) for a in args])
    if not code.strip():
        raise Failure('invalid_step_arguments', 'The step needs BSL code.')
    if clipboard:
        payload = json.dumps({'НаКлиенте': not server, 'ПривилегированныйРежим': False, 'Код': code},
                             ensure_ascii=False, separators=(',', ':'))
        run.mask.items.add(payload)
        run.call('set_clipboard_text', text=payload)
    runner = _bsl if server else _client
    runner(run, 'ЗначениеДляВозврата = Неопределено;\n' + code
           + '\nЕсли ЗначениеДляВозврата <> Неопределено Тогда Результат = ЗначениеДляВозврата; КонецЕсли;',
           source=False)
    return True


def evaluate(run, entry, args, step, *, server=False, form=False, store=True):
    expression = run.text(args[0])
    if not expression.strip():
        raise Failure('invalid_step_arguments', 'The BSL expression is empty.')
    if form and not store:
        _form_code(run, expression.rstrip(';') + ';\nРезультат = Истина;')
        return True
    code = f'Результат = Строка(({expression}\n));'
    if form:
        result = _form_code(run, code)
    else:
        runner = _bsl if server else _client
        result = runner(run, code, source=False)
    if store:
        save_to_variable(run, args[1], result)
    return True


def dump_form(run, entry, args, step):
    response = run.call('get_context', read_profile='full', result_mode='full', include_tables=True, max_rows=10000)
    if response.get('complete') is False or response.get('truncated'):
        raise Failure('observation_incomplete', 'The active form could not be read completely.')
    run._message(values.text(response))
    return True


def check_extension(run, entry, args, step, *, present):
    name = run.text(args[0])
    result = _bsl(run, '''
        Отбор = Новый Структура("Имя", Параметры["name"]);
        Результат = РасширенияКонфигурации.Получить(Отбор).Количество() > 0;
    ''', name=name)
    return run.check(result is present, 'The applied extension does not have the requested installation state.')


def extension_flags(run, entry, args, step, *, enabled):
    rows = run.table(step)
    if not rows or any(len(row) != 1 for row in rows):
        raise Failure('invalid_step_arguments', 'Provide a one-column table of extension properties.')
    fields = [_ident(values.text(row[0])) for row in rows]
    return run.check(_bsl(run, '''
        Отбор = Новый Структура("Имя", Параметры["name"]);
        Расширения = РасширенияКонфигурации.Получить(Отбор);
        Если Расширения.Количество() = 0 Тогда ВызватьИсключение "The extension was not found."; КонецЕсли;
        Для Каждого Расширение Из Расширения Цикл
            Для Каждого Поле Из Параметры["fields"] Цикл
                Если НРег(Поле) = "защитаотопасныхдействий" Тогда
                    Защита = Новый ОписаниеЗащитыОтОпасныхДействий;
                    Защита.ПредупреждатьОбОпасныхДействиях = Параметры["enabled"];
                    Расширение.ЗащитаОтОпасныхДействий = Защита;
                Иначе
                    Расширение[Поле] = Параметры["enabled"];
                КонецЕсли;
            КонецЦикла;
            Расширение.Записать();
        КонецЦикла;
        Результат = Истина;
    ''', name=run.text(args[0]), fields=fields, enabled=enabled) is True,
                     'The platform did not confirm the extension flag update.')


def list_extensions(run, entry, args, step):
    records = _bsl(run, '''
        Результат = Новый Массив;
        Для Каждого Элемент Из РасширенияКонфигурации.Получить() Цикл
            Результат.Добавить(Новый Структура("Name,Synonym,UID,Version,SafeMode,Active",
                Элемент.Имя, Элемент.Синоним, Строка(Элемент.УникальныйИдентификатор),
                Элемент.Версия, Элемент.БезопасныйРежим, Элемент.Активно));
        КонецЦикла;
    ''', source=False)
    if not isinstance(records, list):
        raise Failure('observation_incomplete', 'Configuration extensions could not be read.')
    for row in records:
        run.set('Extension_' + row['Name'], value_in(row))
    return True


def form_flag(run, entry, args, step, *, readonly=False, expected):
    if readonly:
        value = _form_code(run, 'Результат = _ТекущееОкно.ТолькоПросмотр;')
    else:
        value = run.call('current_modified', **ui._form(run)).get('modified')
    return run.check(value is expected, 'The active form does not have the expected state.')


def sort_table(run, entry, args, step, *, descending):
    table, field = (run.text(a) for a in args)
    ui.find(run, table, named=True, cls='Table')
    result = _form_code(run, '''
        Список = _ТекущееОкно[Параметры["attribute"]];
        Компоновщик = Список.КомпоновщикНастроек;
        Настройки = Компоновщик.Настройки;
        Настройки.Порядок.Элементы.Очистить();
        Условие = Настройки.Порядок.Элементы.Добавить(Тип("ЭлементПорядкаКомпоновкиДанных"));
        Условие.Поле = Новый ПолеКомпоновкиДанных(Параметры["field"]);
        Условие.ТипУпорядочивания = ?(Параметры["descending"], НаправлениеСортировкиКомпоновкиДанных.Убыв,
                                     НаправлениеСортировкиКомпоновкиДанных.Возр);
        Компоновщик.ЗагрузитьНастройки(Настройки);
        Результат = Истина;
    ''', attribute=_ident(table), field=field, descending=descending)
    return run.check(result is True, 'The list order could not be changed.')


def reset_edit_text(run, entry, args, step, *, named=False):
    label = run.text(args[0]) if args else ''
    return run.check(_form_code(run, '''
        Искомое = НРег(Параметры["selector"]);
        Результат = Искомое = "";
        Для Каждого Элемент Из _ТекущееОкно.Элементы Цикл
            Если ТипЗнч(Элемент) <> Тип("ПолеФормы") Тогда Продолжить; КонецЕсли;
            Если Искомое <> "" И Искомое <> НРег(?(Параметры["named"], Элемент.Имя, Элемент.Заголовок)) Тогда
                Продолжить;
            КонецЕсли;
            Результат = Истина;
            Если Элемент.Вид = ВидПоляФормы.ПолеКартинки Или Элемент.Вид = ВидПоляФормы.ПолеHTMLДокумента
                Или Элемент.Вид = ВидПоляФормы.ПолеФлажка Или Элемент.Вид = ВидПоляФормы.ПолеПереключателя
                Или Элемент.Вид = ВидПоляФормы.ПолеТекстовогоДокумента Или Элемент.Вид = ВидПоляФормы.ПолеНадписи
                Или Элемент.Вид = ВидПоляФормы.ПолеПолосыРегулирования Тогда Продолжить; КонецЕсли;
            Попытка
                Элемент.ОбновлениеТекстаРедактирования = ОбновлениеТекстаРедактирования.ПриИзмененииЗначения;
            Исключение
            КонецПопытки;
        КонецЦикла;
    ''', selector=label, named=named) is True, 'No field matches the edit-text update selector.')


def html_click(run, entry, args, step, *, criterion, button=False):
    label, search = (run.text(a) for a in args)
    target = ui.find(run, label, named=True, element_type='HTMLDocumentField')
    selector = '[type=button]' if button else 'a[href],area[href]'
    expected_count = None
    if criterion in ('href', 'text'):
        selected = _form_code(run, '''
            СсылкиДокумента = _ТекущееОкно.Элементы[Параметры["element"]].Документ.links;
            Результат = Новый Структура("index,count", -1, СсылкиДокумента.length);
            Для ИндексСсылки = 0 По СсылкиДокумента.length - 1 Цикл
                ТекущаяСсылка = СсылкиДокумента[ИндексСсылки];
                ЗначениеСсылки = ?(Параметры["by_href"], ТекущаяСсылка.href, ТекущаяСсылка.text);
                Если ЗначениеСсылки <> Неопределено И ЗначениеСсылки <> Null
                    И Найти(НРег(ЗначениеСсылки), НРег(Параметры["search"])) > 0 Тогда
                    Результат.index = ИндексСсылки;
                    Прервать;
                КонецЕсли;
            КонецЦикла;
        ''', element=_ident(label), search=search, by_href=criterion == 'href')
        if not isinstance(selected, dict) or type(selected.get('index')) is not int or type(selected.get('count')) is not int:
            raise Failure('observation_incomplete', 'The live HTML link index is unavailable.')
        index, expected_count = selected['index'], selected['count']
        if index < 0:
            raise Failure('target_not_found', 'No HTML link matches the step selector.')
    else:
        index = int(search) if criterion == 'index' else None
    if index is not None and index < 0:
        raise Failure('invalid_step_arguments', 'The HTML index starts at zero.')
    options = dict(selector=selector, attrs=button, include_hidden=True, limit=100)
    items = []
    while True:
        page = run.call('get_html_context', **target, **options)
        cursor = page.get('next_cursor')
        if (page.get('complete') is False or page.get('truncated')) and not cursor:
            raise Failure('observation_incomplete', 'The HTML element search was incomplete.')
        if expected_count is None:
            expected_count = page.get('match_count')
        if page.get('match_count') != expected_count:
            raise Failure('observation_incomplete', 'The HTML matches changed during the search.')
        items.extend(page['items'])
        if not cursor:
            break
        options = dict(cursor=cursor)
    if type(expected_count) is not int or len(items) != expected_count:
        raise Failure('observation_incomplete', 'The HTML search could not confirm the element order.')
    if index is not None:
        item = items[index] if index < len(items) else None
    else:
        item = next((item for item in items if (item.get('attrs') or {}).get('name') == search), None)
    if item is None:
        raise Failure('target_not_found', 'No HTML element matches the step selector.')
    if not item.get('item_ref'):
        raise Failure('observation_incomplete', 'The HTML item has no address.')
    return run.call('click_html_element', **target, item_ref=item['item_ref'])


def _clear_document(run, label, target):
    result = _form_code(run, '''
        _ТекущееОкно[Параметры["attribute"]] = Новый ТабличныйДокумент;
        Результат = Истина;
    ''', attribute=_ident(label))
    run.check(result is True, 'The spreadsheet document could not be cleared.')
    version = run.sessions.target().client.platform_version
    if version and tuple(map(int, version.split('.')[:3])) >= (8, 3, 13):
        run.check(run.poll(2, lambda: run.call('get_doc_area_vertical_size', **target).get('size') == 0),
                  'The spreadsheet document remains nonempty.')
    return True


def spreadsheet_content(run, entry, args, step, *, operation):
    name = run.text(args[0])
    target = ui.find(run, name, named=True, element_type='SpreadsheetDocumentField')
    if operation != 'clear':
        wait = async_timeout(run, step, run.value(args[1]))

        def nonempty():
            height = run.call('get_doc_area_vertical_size', **target).get('size')
            width = run.call('get_doc_area_horizontal_size', **target).get('size')
            if height is None and width is None:
                raise Failure('observation_incomplete', 'The spreadsheet dimensions are unavailable.')
            return (height or 0) > 0 or (width or 0) > 0

        run.check(run.poll(wait, nonempty, interval=1), 'The spreadsheet document remained empty.')
    return _clear_document(run, name, target) if operation != 'wait' else True


def interface(run, entry, args, step, *, expected=None):
    result = _client(run, 'Результат = Строка(КлиентскоеПриложение.ТекущийВариантИнтерфейса());')
    if not isinstance(result, str):
        raise Failure('observation_incomplete', 'The client interface is unavailable.')
    if expected is not None:
        return result.casefold() == expected.casefold()
    save_to_variable(run, args[0], result)
    return True


def database_mode(run, entry, args, step, *, file):
    result = _bsl(run, 'Результат = Найти(НРег(СтрокаСоединенияИнформационнойБазы()), "file=") > 0;', source=False)
    return run.check(result is file, 'The infobase connection mode differs.')


def home_settings(run, entry, args, step):
    return run.check(_client(run, '''
        ФормаНастройки = ПолучитьФорму("sysForm:DesktopCustomization");
        ФормаНастройки.РежимОткрытияОкна = РежимОткрытияОкнаФормы.БлокироватьВесьИнтерфейс;
        ФормаНастройки.Открыть();
        Результат = ФормаНастройки.Открыта();
    ''') is True, 'The home page settings did not open.')


def open_file(run, entry, args, step, *, kind):
    filename = run.text(args[0])
    if kind != 'text' or run.sessions.target().entry.host == '127.0.0.1':
        filename = str(path(run, step, filename, kind='file'))
    if kind == 'text':
        opened = _client(run, '''
            ДокументТекста = Новый ТекстовыйДокумент;
            Если Параметры["encoding"] = "" Тогда ДокументТекста.Прочитать(Параметры["file"]);
            Иначе ДокументТекста.Прочитать(Параметры["file"], Параметры["encoding"]); КонецЕсли;
            ДокументТекста.Показать();
            Результат = Истина;
        ''', file=filename, encoding=run.text(args[1]) if len(args) > 1 else '')
        return run.check(opened is True, 'The platform did not confirm opening the text document.')
    return run.call('open_file', filename=filename)


def open_reference(run, entry, args, step):
    value = run.scope.required(run.text(args[0]))
    if isinstance(value, dict) and value.get('$type') == 'ref':
        ref = value
    elif isinstance(value, str) and value.startswith(('e1cib/', 'e1c://')):
        ref = _reference(run, value, source=False)
    elif isinstance(value, str):
        ref = _bsl(run, 'Результат = ЗначениеИзСтрокиВнутр(Параметры["value"]);', source=False, value=value)
    else:
        raise Failure('invalid_step_arguments', 'The scenario variable must contain a reference.')
    if not isinstance(ref, dict) or ref.get('$type') != 'ref':
        raise Failure('invalid_step_arguments', 'The scenario variable does not identify a reference.')
    link = run.R._navigation_links.to_link(ref['metadata'], ref['uuid'])
    if not link['ok']:
        raise Failure(link['code'], link['error'])
    return run.call('execute_command', command=link['navigation_link'])


def session_parameter(run, entry, args, step):
    name, value = (run.text(a) for a in args)
    _ident(name)
    if '\n' in value or '\r' in value:
        raise Failure('invalid_step_arguments', 'The session parameter value must be one line.')
    return run.check(_bsl(run, '''
        Имя = Параметры["name"];
        МетаданныеПараметра = Метаданные.ПараметрыСеанса.Найти(Имя);
        Если МетаданныеПараметра = Неопределено Тогда ВызватьИсключение "Unknown session parameter."; КонецЕсли;
        Описание = Новый ОписаниеТипов(МетаданныеПараметра.Тип);
        ПараметрыСеанса[Имя] = Описание.ПривестиЗначение(Параметры["value"]);
        Результат = Истина;
    ''', source=False, name=name, value=value) is True, 'The session parameter was not updated.')


def object_state(run, entry, args, step, *, current=False):
    form = None
    if current:
        form = _form_code(run, '''
            Результат = Новый Структура("ref,title", _ТекущееОкно.Объект.Ссылка, _ОкноПриложения.Заголовок);
        ''')
        if not isinstance(form, dict) or not form.get('ref') or 'title' not in form:
            raise Failure('observation_incomplete', 'The active form did not identify its object.')
    ref = _reference(run, form['ref'] if form else run.text(args[0]), source=False)
    result = _bsl(run, '''
        Ссылка = Параметры["ref"];
        ПолноеИмя = НРег(Ссылка.Метаданные().ПолноеИмя());
        Результат = Новый Структура("ТипЭлемента,ПометкаУдаления", "Неопределено", Ссылка.ПометкаУдаления);
        Если СтрНачинаетсяС(ПолноеИмя, "документ.") Или СтрНачинаетсяС(ПолноеИмя, "document.") Тогда
            Результат.ТипЭлемента = "Документ";
            Результат.Вставить("Проведен", Ссылка.Проведен);
            Результат.Вставить("Номер", Ссылка.Номер);
            Результат.Вставить("Дата", Ссылка.Дата);
        ИначеЕсли СтрНачинаетсяС(ПолноеИмя, "справочник.") Или СтрНачинаетсяС(ПолноеИмя, "catalog.") Тогда
            Результат.ТипЭлемента = "Справочник";
            Результат.Вставить("Код", "");
            Попытка
                Результат.Код = Ссылка.Код;
            Исключение
            КонецПопытки;
        КонецЕсли;
    ''', source=False, ref=ref)
    if not isinstance(result, dict):
        raise Failure('observation_incomplete', 'The object state could not be read.')
    for name, value in result.items():
        run.set(name, value_in(value))
    if form is not None:
        run.set('ЗаголовокОкна', form['title'])
    return True


def _serial(length, alphabet):
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def marking_code(run, entry, args, step, *, package=False):
    first, second = (run.text(a) for a in args[:2])
    if package:
        prefix = first or '1234567'
        if not re.fullmatch(r'[0-9]{1,16}', prefix) or not re.fullmatch(r'[0-9]', second):
            raise Failure('invalid_step_arguments', 'SSCC expects a numeric company prefix and one level digit.')
        payload = second + prefix + _serial(16 - len(prefix), string.digits)
        checksum = sum(int(digit) * (3 if index % 2 == 0 else 1)
                       for index, digit in enumerate(reversed(payload)))
        result = '00' + payload + str((-checksum) % 10)
    else:
        gtin = first or '12345678901231'
        prefix = '01' + gtin + '21'
        normal = string.ascii_letters + string.digits
        extended = normal + '!"%&\'()*+,-./_:;=<>?'
        if second in ('30', '31', '23'):
            result = prefix + '5' + _serial(12, extended)
        else:
            result = prefix + _serial(13 if second == '5' else 30, normal if second == '5' else extended)
        if second in ('5', '30', '31'):
            result += r'\x_GS911234\x_GS92vanessaautomationtestcodeforexternalevents44'
        elif second == '23':
            result += r'\x_GS931234'
    save_to_variable(run, args[2], result)
    return True


def scan_barcode(run, entry, args, step):
    barcode = run.text(args[0]).replace(r'\\x_GS', chr(29)).replace(r'\x_GS', chr(29))
    run.call('set_clipboard_text', text=barcode)
    return run.check(_client(run, '''
        Модуль = МенеджерОборудованияКлиент;
        Сканеры = Модуль.ПолучитьПодключенныеУстройства("СканерШтрихкода");
        Источник = ?(Сканеры.Количество() > 0, Сканеры[0].ИДУстройства, "");
        Событие = Новый Структура("Источник,Событие,Данные", Источник, "Штрихкод", Параметры["barcode"]);
        ТекстОшибки = "";
        Результат = Модуль.ОбработатьСобытиеОтУстройства(Событие, ТекстОшибки);
        Если Не Результат И ТекстОшибки <> "" Тогда ВызватьИсключение ТекстОшибки; КонецЕсли;
    ''', barcode=barcode) is True, 'The configuration did not accept the barcode event.')
