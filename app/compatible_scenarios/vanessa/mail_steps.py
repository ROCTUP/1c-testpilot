"""Compatible InternetMail steps for the manager's local test mail server."""
from ..errors import Failure
from .infobase_steps import _client
from .language_steps import observation_attempts, running_settings
from .project import setting


_PROFILE = '''
    Профиль = Новый ИнтернетПочтовыйПрофиль;
    Профиль.АдресСервераIMAP = "localhost";
    Профиль.АдресСервераSMTP = "localhost";
    Профиль.ИспользоватьSSLIMAP = Истина;
    Профиль.ИспользоватьSSLSMTP = Истина;
    Профиль.ПользовательIMAP = Параметры["imap"];
    Профиль.ПарольIMAP = Параметры["imap"];
    Профиль.ПользовательSMTP = Параметры["smtp"];
    Профиль.ПарольSMTP = Параметры["smtp"];
    Профиль.Таймаут = Параметры["timeout"];
    Почта = Новый ИнтернетПочта;
    Почта.Подключиться(Профиль, ПротоколИнтернетПочты.IMAP);
'''


def _session(run, body, /, *, smtp=False, mailbox=None, **parameters):
    source = run.sessions.target(source=True)
    if source.entry.host != '127.0.0.1':
        raise Failure('dependency_unavailable', 'InternetMail requires a local manager infobase connection.')
    profile = run.mail_profile
    if not profile.get('imap') or smtp and not profile.get('smtp'):
        raise Failure('dependency_unavailable', 'Set the IMAP user and, for delivery, the SMTP user first.')
    for login in profile.values():
        if login:
            run.mask.items.add(login)
    if mailbox is not None:
        body = 'Почта.ТекущийПочтовыйЯщик = Параметры["mailbox"];\n' + body
    return _client(run, _PROFILE + 'Попытка\n' + body + '''
        Исключение
            Попытка Почта.Отключиться(); Исключение КонецПопытки;
            ВызватьИсключение;
        КонецПопытки;
        Почта.Отключиться();
    ''', source=True, imap=profile['imap'], smtp=profile.get('smtp', ''),
                    timeout=max(1, min(120, int(run.left()))), mailbox=mailbox, **parameters)


def profile(run, entry, args, step, *, protocol):
    login = run.text(args[0])
    if not login.strip():
        raise Failure('invalid_step_arguments', 'The mail login is empty.')
    run.mask.items.add(login)
    run.mail_profile[protocol] = login
    return True


_HEADER_FIELDS = '''
    Для Каждого ЗаголовокПисьма Из Заголовки Цикл
        Данные = Новый Структура("id,subject,heading,sender,recipients,from_address,reply_to",
            ЗаголовокПисьма.ИдентификаторСообщения, ЗаголовокПисьма.Тема, ЗаголовокПисьма.Заголовок,
            "", Новый Массив, "", "");
        Адрес = ЗаголовокПисьма.Отправитель;
        Если ТипЗнч(Адрес) = Тип("ИнтернетПочтовыйАдрес") Тогда
            Данные.sender = Адрес.ОтображаемоеИмя + " " + Адрес.Адрес;
        Иначе Данные.sender = Строка(Адрес); КонецЕсли;
        Для Каждого Получатель Из ЗаголовокПисьма.Получатели Цикл
            Если ТипЗнч(Получатель) = Тип("ИнтернетПочтовыйАдрес") Тогда
                Если Данные.from_address = "" Тогда Данные.from_address = Получатель.Адрес; КонецЕсли;
                Данные.recipients.Добавить(Получатель.ОтображаемоеИмя + " " + Получатель.Адрес);
            Иначе
                Если Данные.from_address = "" Тогда Данные.from_address = Строка(Получатель); КонецЕсли;
                Данные.recipients.Добавить(Строка(Получатель));
            КонецЕсли;
        КонецЦикла;
        Если ЗаголовокПисьма.ОбратныйАдрес.Количество() > 0 Тогда
            Данные.reply_to = ЗаголовокПисьма.ОбратныйАдрес[0].Адрес;
        КонецЕсли;
        Результат.Добавить(Данные);
    КонецЦикла;
'''


def mailbox(run, entry, args, step, *, clear):
    name = run.text(args[0])
    if clear:
        run.mail_state.update(mailbox=name, filters={})
        body = ('Заголовки = Почта.ПолучитьЗаголовки(Новый Структура);\n'
                'Почта.УдалитьСообщения(Заголовки); Почта.ОчиститьУдаленныеСообщения(); Результат = Истина;')
    else:
        body = ('Если Почта.ПолучитьПочтовыеЯщики().Найти(Параметры["name"]) = Неопределено Тогда\n'
                'Почта.СоздатьПочтовыйЯщик(Параметры["name"]); КонецЕсли; Результат = Истина;')
    result = _session(run, body, mailbox=name if clear else None, name=name)
    return run.check(result is True, 'The operation on the mail folder was not confirmed.')


def query(run, entry, args, step, *, field=None):
    name = run.text(args[0])
    filters = run.mail_state.setdefault('filters', {})
    run.mail_state['mailbox'] = name
    if field is not None:
        filters[field] = run.text(args[1]) if args[1:] else True
    attempts = setting(running_settings(run), 'КоличествоПопытокВыполненияДействия', default=3)
    for last in observation_attempts(run, attempts):
        headers = _session(run, '''
            Отбор = Новый Структура;
            Для Каждого Поле Из Параметры["filters"] Цикл
                Отбор.Вставить(Поле.Ключ, Поле.Значение);
            КонецЦикла;
            Заголовки = Почта.ПолучитьЗаголовки(Отбор);
            Результат = Новый Массив;
        ''' + _HEADER_FIELDS, mailbox=name, filters=filters)
        if not isinstance(headers, list):
            raise Failure('observation_incomplete', 'The mail server did not return a readable header list.')
        if headers:
            run.mail_state['headers'] = headers
            return True
        if last:
            return run.check(False, 'The mailbox contains no matching messages.')


_BODY_FILTER = '''
    Заголовки = Почта.ПолучитьЗаголовки(Новый Структура);
    Результат = Новый Массив;
    Для Каждого Цель Из Параметры["headers"] Цикл
        Выбранные = Новый Массив;
        Для Каждого ЗаголовокПисьма Из Заголовки Цикл
            Если ЗаголовокПисьма.ИдентификаторСообщения = Цель["id"]
                И ЗаголовокПисьма.Заголовок = Цель["heading"] Тогда
                Выбранные.Добавить(ЗаголовокПисьма);
            КонецЕсли;
        КонецЦикла;
        Если Выбранные.Количество() > 1 Тогда ВызватьИсключение "The selected mail header is ambiguous."; КонецЕсли;
        Если Выбранные.Количество() = 0 Тогда Продолжить; КонецЕсли;
        Сообщения = Почта.Выбрать(Ложь, Выбранные, Ложь);
        Если Сообщения.Количество() <> 1 Тогда Продолжить; КонецЕсли;
        Сообщение = Сообщения[0];
        Найдено = Ложь;
        Если Параметры["attachment"] Тогда
            Для Каждого Вложение Из Сообщение.Вложения Цикл
                Если ТипЗнч(Вложение.Данные) <> Тип("ДвоичныеДанные") Тогда Продолжить; КонецЕсли;
                Поток = Вложение.Данные.ОткрытьПотокДляЧтения();
                Чтение = Новый ЧтениеТекста(Поток, "UTF-8");
                Попытка
                    Стр = Чтение.ПрочитатьСтроку();
                    Пока Стр <> Неопределено Цикл
                        Если Найти(Стр, Параметры["text"]) > 0 Тогда Найдено = Истина; Прервать; КонецЕсли;
                        Стр = Чтение.ПрочитатьСтроку();
                    КонецЦикла;
                Исключение
                    Чтение.Закрыть(); Поток.Закрыть(); ВызватьИсключение;
                КонецПопытки;
                Чтение.Закрыть();
                Поток.Закрыть();
                Если Найдено Тогда Прервать; КонецЕсли;
            КонецЦикла;
        Иначе
            Для Каждого Часть Из Сообщение.Тексты Цикл
                Если Найти(Часть.Текст, Параметры["text"]) > 0 Тогда Найдено = Истина; Прервать; КонецЕсли;
            КонецЦикла;
        КонецЕсли;
        Если Найдено Тогда Результат.Добавить(Цель); КонецЕсли;
    КонецЦикла;
'''


def filter_selection(run, entry, args, step, *, field):
    state = run.mail_state
    if 'headers' not in state:
        raise Failure('scenario_variable_missing', 'Obtain mail headers in the current scenario before filtering them.')
    headers = state['headers']
    value = run.text(args[0])
    if field in ('text', 'attachment'):
        headers = _session(run, _BODY_FILTER, mailbox=state['mailbox'], headers=headers,
                           text=value, attachment=field == 'attachment')
        if not isinstance(headers, list):
            raise Failure('observation_incomplete', 'The selected messages could not be read.')
    elif field == 'recipients':
        headers = [header for header in headers if any(value in address for address in header[field])]
    else:
        headers = [header for header in headers if value in header[field]]
    state['headers'] = headers
    return run.check(bool(headers), 'None of the selected messages matches the filter.')


def send(run, entry, args, step, *, reply=False):
    message_id = ''
    if reply:
        headers = run.mail_state.get('headers', ())
        if not headers:
            raise Failure('scenario_variable_missing', 'Select a message in the current scenario before replying.')
        header = headers[0]
        sender, recipient = header['from_address'], header['reply_to']
        subject, message_id = 'Re: ' + header['subject'], header['id'].strip()
        if message_id and not message_id.startswith('<'):
            message_id = f'<{message_id}>'
    else:
        sender, recipient, subject = (run.text(a) for a in args)
    if not sender or not recipient:
        raise Failure('invalid_step_arguments', 'The message requires a sender and a recipient.')
    undelivered = _session(run, '''
        Письмо = Новый ИнтернетПочтовоеСообщение;
        Письмо.Отправитель = Параметры["sender"];
        Письмо.Получатели.Добавить(Параметры["recipient"]);
        Письмо.Тема = Параметры["subject"];
        Если Параметры["message_id"] <> "" Тогда
            Кодировка = СпособКодированияНеASCIIСимволовИнтернетПочтовогоСообщения.БезКодирования;
            Письмо.УстановитьПолеЗаголовка("In-Reply-To", Параметры["message_id"], Кодировка);
            Письмо.УстановитьПолеЗаголовка("References", Параметры["message_id"], Кодировка);
        КонецЕсли;
        Недоставленные = Почта.Послать(Письмо);
        Результат = Новый Массив;
        Если Недоставленные <> Неопределено Тогда
            Для Каждого Получатель Из Недоставленные Цикл
                Результат.Добавить(Строка(Получатель.Ключ) + ": " + Строка(Получатель.Значение));
            КонецЦикла;
        КонецЕсли;
    ''', smtp=True, sender=sender, recipient=recipient, subject=subject, message_id=message_id)
    return run.check(undelivered == [], 'The mail server did not confirm delivery.', undelivered=undelivered)
