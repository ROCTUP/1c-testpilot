"""Compatible operations combining 1C form navigation, reports and export."""
import base64
from pathlib import Path
import tempfile
import time

from ..errors import Failure
from . import ui_steps as ui, values
from .data_steps import _bsl, _meta
from .file_steps import path
from .infobase_steps import _client
from .language_steps import seconds
from .managed_steps import _FIELD_KINDS, _MANAGED_CLASSES


_JOB_STATE = '''
    Результат = Новый Структура("done,error", Истина, "");
    Для Каждого Ид Из Параметры["ids"] Цикл
        Задание = ФоновыеЗадания.НайтиПоУникальномуИдентификатору(Новый УникальныйИдентификатор(Ид));
        Если Задание = Неопределено Тогда Продолжить; КонецЕсли;
        Если Задание.Состояние = СостояниеФоновогоЗадания.Активно Тогда
            Результат.done = Ложь;
        ИначеЕсли Задание.Состояние = СостояниеФоновогоЗадания.ЗавершеноАварийно И Результат.error = "" Тогда
            Результат.error = ПодробноеПредставлениеОшибки(Задание.ИнформацияОбОшибке);
        КонецЕсли;
    КонецЦикла;
'''


def report_jobs(run, entry, args, step):
    duration = seconds(run.value(args[0]))
    cohort = _bsl(run, '''
        Отбор = Новый Структура("Состояние,РегламентноеЗадание", СостояниеФоновогоЗадания.Активно, Неопределено);
        Результат = Новый Массив;
        Для Каждого Задание Из ФоновыеЗадания.ПолучитьФоновыеЗадания(Отбор) Цикл
            Результат.Добавить(Строка(Задание.УникальныйИдентификатор));
        КонецЦикла;
    ''')
    if not isinstance(cohort, list):
        raise Failure('observation_incomplete', 'The original background job cohort could not be read.')

    def finished():
        state = _bsl(run, _JOB_STATE, ids=cohort)
        if not isinstance(state, dict) or type(state.get('done')) is not bool:
            raise Failure('observation_incomplete', 'The original background jobs could not be observed.')
        if not state['done']:
            return None
        forms = ui.candidates(run, None, cls='ManagedForm', application=True)
        return state if not any((o.get('form_name') or o.get('name')) in
                                ('ОбщаяФорма.ДлительнаяОперация', 'CommonForm.LongOperation') for o in forms) else None

    state = run.poll(duration + 1, finished, interval=1, initial_delay=1)
    if not state:
        raise Failure('report_job_timeout', 'Background report generation did not finish in time.')
    time.sleep(min(1, run.left()))
    error = run.call('get_current_error').get('error')
    if error or state.get('error'):
        raise Failure('report_job_failed', error or state['error'])
    return True


_COPY_NAMES = ('ФормаСкопировать', 'FormCopy')
_COPY_TITLES = ('Скопировать', 'Копировать', 'Copy')


def _copy_button(run, window):
    buttons = ui.candidates(run, None, cls='Button', root=window)
    for prop, selectors in (('name', _COPY_NAMES), ('title', _COPY_TITLES)):
        for label in selectors:
            matches = [button for button in buttons if button.get(prop) == label and not any(
                part in (button.get('name') or '').casefold() for part in ('вбуферобмена', 'toclipboard'))]
            if prop == 'title':
                matches = [button for button in matches if all(
                    ui._observed_value(run, action, field, **ui.address(button)) is True
                    for action, field in (('is_visible', 'visible'), ('is_enabled', 'enabled')))]
            if len(matches) == 1:
                return matches[0]
    return None


def _windows(run):
    children = run.call('get_child_objects', scope='application')['children']
    return {item['key']: item for item in children if item.get('class') in ('MainFrame', 'SecondaryFrame', 'Dialog')
            and item.get('key')}


def copy_form_object(run, entry, args, step, *, group):
    full, _, _, _ = _meta(run.text(args[0]))
    active = ui._window(run)['key']
    button = _copy_button(run, active)
    prior = _windows(run)
    source_list = None
    if button is None and not group:
        opened = run.call('execute_command', command='e1cib/list/' + full)
        source_list = (opened.get('window') or {}).get('key')
        if not source_list or source_list in prior:
            raise Failure('observation_incomplete', 'The list for copying did not open in its own window.')
        button = _copy_button(run, source_list)
    try:
        if button is None:
            raise Failure('target_not_found', 'The active form has no unique object-copy command.')
        before = _windows(run)
        run.call('click', **ui.address(button))

        def copied():
            windows = _windows(run)
            if len(windows) != len(before) + 1:
                return None
            key = ui._window(run, optional=True)
            key = key['key'] if key else None
            if key not in windows or key in before:
                return None
            if windows[key].get('class') == 'Dialog':
                raise Failure('application_error', 'The copy command opened a dialog.')
            forms = ui.candidates(run, None, cls='ManagedForm', root=key)
            if len(forms) == 1:
                name = (forms[0].get('form_name') or forms[0].get('name') or '').casefold()
                if name.startswith(full.casefold() + '.'):
                    return key
            return None

        created = run.poll(5, copied)
        if not created:
            raise Failure('observation_incomplete', 'The copy command did not open the expected object form.')
    finally:
        if source_list and source_list in _windows(run):
            run.call('close_window', key=source_list)
    return run.check(created in _windows(run), 'The copied object form closed with the source list.')


_FORMAT = {'mxl': 'MXL', 'xlsx': 'XLSX', 'html': 'HTML5', 'htm': 'HTML5'}


def _report_rows(run):
    window = run.call('get_active_window')
    if not window.get('key'):
        raise Failure('target_not_found', 'The selected client has no active window.')
    rows = [['Имя', 'Заголовок', 'Тип', 'Вид', 'ПредставлениеДанных', 'ОтображаемыйТекст'],
            ['', window.get('title') or '', 'Тестируемое окно клиентского приложения']]
    messages = run.call('get_user_message_texts', key=window['key'], open_if_closed=False, allow_failure=True)
    if messages.get('ok'):
        text = '\n'.join(item if isinstance(item, str) else item.get('text', '') for item in messages.get('messages', ()))
    elif messages.get('code') == 'user_messages_unavailable':
        text = 'Окно сообщений пустое.'
    else:
        raise Failure('observation_incomplete', 'The message pane state could not be confirmed.')
    rows.append(['', 'Окно сообщений', '', '', text])
    objects = ui.candidates(run, None, root=window['key'])
    for obj in sorted(objects, key=lambda item: (item.get('name') or '').casefold()):
        target = ui.address(obj)
        kind = obj.get('class')
        name = obj.get('form_name') if kind == 'ManagedForm' else obj.get('name')
        record = [name or '', obj.get('title') or '',
                  _MANAGED_CLASSES.get(kind, kind or ''),
                  _FIELD_KINDS.get(obj.get('type'), obj.get('type') or ''), '', '']
        if kind == 'EditField' and 'УсловноеОформление' not in (name or ''):
            record[4] = ui._observed_value(run, 'get_data_presentation', 'presentation', **target) or ''
        if kind in ('EditField', 'Decoration'):
            record[5] = ui._observed_value(run, 'get_text', 'text', **target) or ''
        rows.append(record)
        if kind == 'Table':
            table = run.call('read_rows', **target, max_rows=10000, allow_failure=True)
            if not table.get('ok') and table.get('code') in ('inactive_page', 'inactive_form', 'target_hidden'):
                continue
            if not table.get('ok') or table.get('complete') is False or table.get('truncated'):
                raise Failure('observation_incomplete', 'The form report could not read the table completely.',
                              table=name, action_result=table)
            data = table['rows']
            if data:
                headers = sorted(data[0])
                rows.extend([[], headers])
                rows.extend([[values.text(row.get(column, '')) for column in headers] for row in data])
                rows.append([])
    return rows


_EXPORT = '''
    ДокументОтчета = Новый ТабличныйДокумент;
    Стр = 0;
    Для Каждого Линия Из Параметры["rows"] Цикл
        Стр = Стр + 1;
        Кол = 0;
        Для Каждого Ячейка Из Линия Цикл
            Кол = Кол + 1;
            ДокументОтчета.Область(Стр, Кол, Стр, Кол).Текст = Ячейка;
        КонецЦикла;
    КонецЦикла;
    ДокументОтчета.ФиксацияСверху = 1;
    Ширины = Новый Массив;
    Ширины.Добавить(40); Ширины.Добавить(30); Ширины.Добавить(32);
    Ширины.Добавить(30); Ширины.Добавить(30); Ширины.Добавить(30);
    Для Кол = 1 По 6 Цикл
        ДокументОтчета.Область(1, Кол, 1, Кол).ШиринаКолонки = Ширины[Кол - 1];
    КонецЦикла;
    ДокументОтчета.Область(1, 1, 1, 6).Шрифт = Новый Шрифт(, 10, Истина);
    ДокументОтчета.Область(2, 2, 2, 2).Шрифт = Новый Шрифт(, 12);
    ИмяФайла = ПолучитьИмяВременногоФайла(Параметры["extension"]);
    Попытка
        ДокументОтчета.Записать(ИмяФайла, ТипФайлаТабличногоДокумента[Параметры["format"]]);
        ФайлОтчета = Новый Файл(ИмяФайла);
        Результат = Новый Структура("file,size", ИмяФайла, ФайлОтчета.Размер());
    Исключение
        УдалитьФайлы(ИмяФайла);
        ВызватьИсключение;
    КонецПопытки;
'''


def export_form(run, entry, args, step):
    import _export_files

    file = path(run, step, run.text(args[0]))
    extension = file.suffix.lower().lstrip('.')
    if extension not in _FORMAT:
        raise Failure('invalid_step_arguments', 'The form report supports XLSX, MXL, HTML and HTM.')
    rows = _report_rows(run)
    if extension == 'xlsx':
        if len(rows) > 1048576 or max(map(len, rows)) > 16384:
            raise Failure('observation_incomplete', 'The form report exceeds XLSX worksheet dimensions.')
        rows = [[cell[:32767] for cell in row] for row in rows]
    output = _client(run, _EXPORT, rows=rows, extension=extension, format=_FORMAT[extension])
    if not isinstance(output, dict) or not output.get('file'):
        raise Failure('observation_incomplete', 'The 1C client did not report a saved form export.')
    try:
        size = output.get('size')
        if type(size) is not int or size < 1:
            raise Failure('observation_incomplete', 'The form export size was not confirmed.')
        with tempfile.TemporaryDirectory(dir=file.parent, prefix='.vanessa-report-') as scratch:
            temporary = Path(scratch) / file.name
            with temporary.open('wb') as stream:
                for offset in range(0, size, 90 * 1024):
                    count = min(90 * 1024, size - offset)
                    block = _client(run, '''
                        ДанныеФайла = Новый ДвоичныеДанные(Параметры["file"]);
                        Поток = ДанныеФайла.ОткрытьПотокДляЧтения();
                        Поток.Перейти(Параметры["offset"], ПозицияВПотоке.Начало);
                        Чтение = Новый ЧтениеДанных(Поток);
                        Буфер = Чтение.Прочитать(Параметры["count"]);
                        Чтение.Закрыть();
                        Результат = Base64Строка(Буфер.ПолучитьДвоичныеДанные());
                    ''', file=output['file'], offset=offset, count=count)
                    if not isinstance(block, str):
                        raise Failure('observation_incomplete', 'The form report chunk is unavailable.')
                    data = base64.b64decode(block.replace('\r', '').replace('\n', ''), validate=True)
                    if len(data) != count:
                        raise Failure('observation_incomplete', 'A part of the form report was not transferred completely.')
                    stream.write(data)
            verified = _export_files.verify_format(temporary, 'html' if extension == 'htm' else extension,
                                                   deadline=run.sessions.deadline)
            if verified.get('format_verified') is not True:
                raise Failure(verified['code'], verified['error'])
            temporary.replace(file)
    finally:
        _client(run, 'УдалитьФайлы(Параметры["file"]); Результат = Истина;', file=output['file'])
    return True
