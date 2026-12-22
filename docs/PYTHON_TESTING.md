# Python API и pytest

Агент может исследовать форму через MCP, а затем написать Python-тест и повторно
запускать его через pytest. Python API обращается к клиенту тестирования 1С напрямую:
MCP-сервер запускать не нужно. Оба интерфейса используют общую реализацию операций.

Полноценный пример для демобазы УТ: [повторный заказ клиента](../examples/pytest/ut/README.md)
с копированием документа, групповым заполнением, проверкой сумм и повторным открытием.

Пример для демобазы ЗУП: [приём нового сотрудника](../examples/pytest/zup/README.md)
с созданием физлица и сотрудника, назначением оклада, проведением приёма
и проверкой сохранённых кадровых данных.

Поддерживаемые BSL-сценарии Тестера можно запускать методом
[`client.run_compatible_scenario()`](compatible_scenarios/README.md) из обычного Python-кода
и из pytest. Настройка видимости этого инструмента в MCP на Python API не влияет.

## Установка и запуск

Из каталога проекта:

```bash
python -m pip install ".[test]"
```

Задайте `TC1C_PROFILES_FILE` с путём к YAML-файлу профилей. Профили и переменные
`password_env` используются так же, как при работе через MCP. Затем:

```bash
python -m pytest tests/test_document.py --tc-profile ut_admin --tc-artifacts test-results -v
```

Плагин pytest регистрируется при установке пакета. При работе из исходников без
установки добавьте `app` в `PYTHONPATH` и передайте `-p testpilot_pytest`.
Настройки `TC1C_*` должны быть заданы до импорта `testpilot`; pytest сам не читает `.env`.

## Первый тест

`testpilot` — fixture, которая по умолчанию для каждого теста создаёт отдельное подключение.
Профиль с `base` запускает клиент; профиль с `host`/`port` подключает уже запущенный.
После теста запущенный клиент завершается штатно с подтверждением известных вопросов выхода.
Если за 15 секунд он не завершился, процесс останавливается принудительно. Это также
действует для `Client.close()`. Для явной остановки можно вызвать
`client.stop_client(graceful_timeout=30)`; допустимо 0–120 секунд, 0 — сразу принудительно.
Ответ содержит `shutdown`: `graceful`, `forced` или `already_exited`; при `forced`
поле `shutdown_reason` объясняет причину. Несохранённые изменения могут быть потеряны.

Для одного клиента на весь прогон укажите `--tc-client-scope session`; по умолчанию
используется `--tc-client-scope test`. В режиме `session` клиент запускается при первом
обращении, а завершается после прогона. Журналы, скриншоты и вложения Allure остаются
отдельными для каждого теста, включая первый тест и повторные запуски клиента.

Состояние приложения между тестами сохраняется: окна, незавершённый ввод, отборы и
изменённые настройки, включая таймауты. Автоматического сброса нет; нужное начальное
состояние задайте в тесте или своей fixture, использующей `testpilot`.

Перед повторным использованием проверяются локальное состояние соединения и процесс,
запущенный fixture. Если процесс завершился или соединение закрыто, клиент создаётся
заново согласно профилю; причина записывается в предупреждение и `result.json`.
Профиль `host`/`port` только переподключает к внешнему клиенту, не запускает и не завершает
его процесс. При ошибке остановки новый клиент не запускается.

После таймаута fixture пробует дочитать предыдущий ответ с ограничением в 3 секунды.
Если ответ не получен, подготовка теста завершается ошибкой `connection_not_ready`;
приложение автоматически не перезапускается, отправленное действие не повторяется.
Проверочного запроса перед каждым тестом нет: открытое соединение не гарантирует,
что приложение отвечает. Обычная ошибка теста сама по себе не вызывает перезапуск.

С `pytest-xdist` у каждого воркера свой клиент. Для запуска оставьте автоматический
выбор порта; один фиксированный порт нельзя использовать в нескольких воркерах.
Для подключения к внешним клиентам каждому воркеру нужен отдельный адрес/порт.

## Несколько пользователей в одном тесте

Укажите имена профилей в `@pytest.mark.testpilot_users(...)`. Фикстура `testpilot_users`
даёт отдельный `Client` по каждому имени участника. Имена в тесте служат для обращения
к сеансам и отчётам. Пользователь 1С и параметры соединения задаются профилем.

```python
import pytest


@pytest.mark.testpilot_users(author="ut_author", approver="ut_approver")
def test_order_approval(testpilot_users, testpilot_step, order_link):
    with testpilot_step("Автор открывает заказ"):
        testpilot_users["author"].execute_command(command=order_link)
    with testpilot_step("Согласующий видит тот же заказ"):
        approver = testpilot_users["approver"]
        approver.execute_command(command=order_link)
        assert approver.find_object(name="Номер").get_text()
```

`order_link` — фикстура вашего проекта, возвращающая навигационную ссылку на существующий
заказ. Для многопользовательского теста достаточно профилей из маркера. В том же прогоне
обычные тесты с `testpilot` используют `--tc-profile`. В каждом тесте выбирайте одну из
двух клиентских фикстур.

При `--tc-client-scope test` клиенты освобождаются в конце теста. Если второй участник
не подключился, уже запущенные для этой попытки клиенты также освобождаются. При
`session` роли с теми же профилями переиспользуются в пределах воркера. При смене
состава клиенты выбывших участников закрываются, а состояние оставшихся сохраняется.
Профили участников должны устанавливать подключение. Для локальных клиентов удобны
автоматические порты. Для внешних клиентов задавайте разные адреса менеджера по
участникам и воркерам.

Каталог участника указан в `result.json` под `users[имя].directory`. Относительно него
записаны пути его снимков и диагностики. Журнал, файлы и отчёты каждого участника
хранятся в его каталоге, Allure собирает шаги всех участников в одном тесте.
Когда проверка второго пользователя начинается с открытия только что записанной
карточки по известному наименованию, используйте [переход к строке списка](#открытие-известной-строки-списка).

## Метрики платформы

Опция `--tc-performance` дополнительно измеряет изменение четырёх накопленных
показателей сеанса 1С за время использования fixture тестом. Например:

```bash
python -m pytest --tc-profile ut_admin --tc-client-scope session --tc-performance
```

В `result.json` и существующем вложении Allure `Testpilot result` появляется
`platform_performance`: status=measured, calls, duration, sent_bytes, received_bytes.
В многопользовательском тесте эти данные находятся в `users[имя].platform_performance`.
Duration — время по счётчику самой платформы, не полное время теста.
Выполняются два чтения без очистки счётчиков: непосредственно перед передачей Client
тесту и до диагностики падения и остановки клиента. Это не профилировщик отдельных
действий и не число запросов MCP; учитывается вся активность этого сеанса.
При сбросе счётчиков через Testpilot, смене подключения или недостоверном чтении
результат будет status=unavailable с причиной, а не нулевые значения.
Скрытые сбросы вне Testpilot, если новые значения уже превысили исходные,
могут быть не обнаружены. Опция выключена по умолчанию, не требует Testpilot.epf
и действует и при отключённом журнале вызовов.

Следующий пример рассчитан на конфигурацию с документом `ЗаказКлиента` и полем
`Комментарий`. Имена нужно предварительно проверить в вашей базе через MCP.

```python
import pytest


@pytest.fixture
def document(testpilot):
    testpilot.execute_command(command="e1cib/data/Документ.ЗаказКлиента")
    form = testpilot.find_object(cls="ManagedForm", timeout=30)
    context = form.get_context()
    assert context["form"]["form_name"].startswith("Документ.ЗаказКлиента.")
    return form


def test_comment(testpilot, document):
    comment = document.find_object(name="Комментарий")
    comment.input_text(text="Проверка заполнения")
    assert comment.get_data_presentation() == "Проверка заполнения"
```

Проверка имени формы отличает целевую карточку от неожиданного диалога при открытии.
В примере документ не записывается. Подготовку обязательных данных, запись и очистку
созданных документов определяет конкретный тест.

## Интерфейс Python

```python
from testpilot import Client, ActionError

with Client(profile="ut_admin") as client:
    window = client.get_active_window()
    field = client.find_object(name="Комментарий")
    field.input_text(text="Проверка")
    assert field.get_text() == "Проверка"
```

Также можно создать `Client()` и явно вызвать `connect(...)` или `launch_client(...)`.
Вызовы синхронные. Действия одного клиента выполняются последовательно; для
параллельных тестов нужны отдельные клиенты и подходящие тестовые данные.
Два теста не должны одновременно управлять одним и тем же внешним клиентом 1С.

Для опубликованной базы передайте URL в `launch_client(base=...)`: Testpilot выберет тонкий
клиент и `/WS`. `noninteractive_startup=True` полезен для автоматического запуска с известными
данными входа. При отказе `ActionError.result` содержит стадию запуска и доступную диагностику.

Если действие вернуло таймаут, не повторяйте изменение автоматически:

```python
status = client.wait_client_ready(timeout=20.0, check=False)
if status["ok"]:
    # Соединение снова отвечает. Теперь проверьте результат исходного действия.
    window = client.get_active_window()
```

Ожидание дочитывает известные поздние ответы и проверяет приложение, но не повторяет действие
и не переподключает клиент. `list_connections()` показывает локальное состояние без запросов к 1С.
Коды отказов и параметры описаны в [tc_session](TOOLS.md#tc_session--connect-to-launch-or-stop-the-1c-test-client).

- `client.call("действие", **параметры)` предоставляет все действия из
  [справочника инструментов](TOOLS.md). Префикс группы `tc_field` не нужен.
- `client.input_text(...)` и другие методы с именем действия эквивалентны `call`.
- `client.find_objects(...)` возвращает список `Element`;
  `client.find_object(...)` требует **ровно одно** совпадение. Если нужно штатное
  поведение поиска первого объекта, используйте `client.call("find_object", ...)`.
- `element.call("действие", ...)` и `element.input_text(...)` сами передают адрес
  элемента. `element.find_object(...)` ищет внутри него.
- `element.get_text()` и `element.get_data_presentation()` возвращают строку.
  Недоступное значение вызывает `ActionError`, прочитанное пустое значение — `""`.
- Остальные действия возвращают исходные словари и списки Python. Полные адреса
  находятся в `key`/`handle`, независимо от настроек JSON/TOON и коротких ссылок MCP.
- `get_screenshot()` возвращает `Screenshot` с полями `png: bytes` и `metadata: dict`.
  `get_screenshot(filename="form.png", return_image=False)` сохраняет PNG и возвращает
  словарь с путём и метаданными; в pytest путь разрешается относительно каталога теста.
  Для `get_html_screenshot` действуют те же параметры. Размер окна измеряется
  `get_window_geometry()`, меняется `set_window_geometry(width=1280,height=800)`.

Сохраните в сценарии имена элементов и условия поиска. Получайте `Element` заново
при каждом прогоне; после переподключения прежние объекты недействительны.

Без лимита `find_objects` возвращает весь список. С `limit` — список `SearchPage`
с полями `total`, `offset`, `has_more`, `next_cursor`:

```python
page = client.find_objects(cls="EditField", limit=20)
while True:
    for element in page:
        print(element.info["name"])
    if not page.has_more:
        break
    page = client.find_objects(cursor=page.next_cursor)
```

Курсор продолжает исходный поиск, без повторного обхода интерфейса. Действует до 5 минут
в том же подключении; может быть вытеснен новыми поисками. Для результата в виде словаря
используйте `client.call("find_objects", limit=20)`.

```python
button = client.find_object(title="Записать", cls="Button", visible_only=True)
state = button.is_enabled(effective=True)
routes = button.get_element_actions()
focused = form.get_current_element(details=True, include_row=True)
```

`visible_only=True` отбирает подтверждённо видимые элементы текущей формы/страницы.
Удобный `find_object` уже требует одно совпадение; в сыром вызове
`client.call("find_object", ..., require_unique=True)` эта проверка опциональна.
При ошибке поиска подсказки доступны в `ActionError.result`; для метаданных пустого
или неполного множественного поиска используйте `client.call("find_objects", ...,
check=False)`. Расширенное чтение состояния возвращает `own_*` и причину
ограничения. `details=True` читает текущий редактор, `include_row=True` — текущую
строку с явной полнотой; ни одно из этих чтений не меняет фокус и не завершает ввод.

`input_text(..., finish=False)` оставляет текст в буфере поля. Перед последующими
действиями проверяется, сохранился ли прочитанный после ввода текст в буфере или
принятом значении. Если он изменился, действие останавливается с
`ActionError` с кодом `pending_input_changed`; в `result` находятся `expected_text`,
`edit_text` и `data_presentation`. Можно повторно ввести текст, отменить ввод через
`cancel_edit()` или явно выбрать нужное значение. Эквивалентное числовое
форматирование допускается. Проверка действует также при воспроизведении сценария.

## Команды разделов

`get_command_interface()` читает текущее дерево главного окна без нажатий.
Полный обход переключает разделы и пытается восстановить меню; проверяйте
`complete` и `restored`. Если раздел открывает форму, обход останавливается и оставляет её открытой.

```python
overview = client.get_command_interface(all_sections=True)
print(overview["sections"])  # разделы и количество команд, без полного списка
page = client.get_command_interface(all_sections=True, search="заказ", limit=10)
for command in page["commands"]:
    print(command["path"], command["url"])
if page["has_more"]:
    next_page = client.get_command_interface(
        all_sections=True, search="заказ", limit=10, offset=page["next_offset"])
# После выбора нужной команды: client.execute_command(command=command["url"])
```

Вместо `search` можно передать `section` из обзора или точное название раздела.
Поиск и страницы читаются из памяти; `refresh=True` повторяет обход.
Для другого окна передайте `key=window.key`. Подробнее — [параметры и результаты](TOOLS.md#tc_window--actions-on-the-client-application-window).

## Несколько полей, таблицы и снимки

```python
# Найдите элементы по именам из своей формы.
client.set_fields({comment: "Тест", enabled_checkbox: True})
# Выбор значения, ввод текста и флажок в одном вызове:
client.set_fields({
    counterparty: {"select": {"match": {"Наименование": "Ромашка", "ИНН": "7701234567"}}},
    comment: "Тест",
    enabled_checkbox: True,
})
result = client.read_fields([comment], properties=["presentation", "readonly"])
assert result["results"][0]["values"]["presentation"] == "Тест"
state = client.read_fields([comment], properties=["visible", "enabled", "readonly"],
                           effective=True)
# С подключённой обработкой можно запросить настройки ввода:
details = client.read_fields([comment], properties=["mask", "multiline", "edit_format"])

table.set_row_values(cells=[{"column": "ИмяКолонки", "text": "Значение"}])
table.add_rows(rows=[{"cells": [{"column": "ИмяКолонки", "text": "Ещё значение"}]}])
rows = table.read_rows()
assert rows["row_count"] == 2

baseline = form.create_snapshot(include_tables=True)
# Действие, результат которого проверяем.
changes = client.compare_snapshot(snapshot_id=baseline["snapshot_id"])
```

Пример с таблицей предполагает одну существующую строку и возможность ввести эти
значения. Строки читаются с текущими отборами и свёрнутыми узлами. Семантика действий,
включая завершение ввода и подготовку таблицы, совпадает с MCP.

### Проверка изменений после действия

```python
client.read_fields([kpp], properties=["presentation"])
changed = kind.select_value(value="Физическое лицо", observe_changes=["fields"])
assert changed["diagnostics"]["fields"]["changes"] == [
    {"name": "КПП", "property": "presentation", "before": "770101001", "after": ""}
]

# Текущие сообщения после проведения и наблюдаемое добавление к предыдущему списку.
result = post_button.click(observe_changes=["messages"], diagnostics_wait=1.5)
messages = result["diagnostics"]["messages"]
added = result["diagnostics"]["added_messages"]
```

В примере КПП был заполнен перед сменой вида контрагента. Для сравнения
используется последнее подтверждённое значение, включая успешный ввод в одном из
предыдущих шагов. `added=None` означает, что сравнение списков не удалось.
При закрытой исходной панели ориентируйтесь на `messages` и `message_changes_status`.
Опрос сам панель не открывает.

Те же параметры можно передать в `arguments` шага `execute_actions`. В кратком
ответе сравнение возвращается в `step_receipts[].diagnostics`.
[Параметры и поля ответа](TOOLS.md#изменения-после-действия).

В `read_rows`, `find_rows` и `search` можно передать `columns=["Код", "Наименование"]`.
При совпадающих заголовках используйте точные `column_key` из `column_details`,
который возвращает `read_rows`. Для дополнительного описания колонок, видимой
иерархии и доступных исходных полей строк можно запросить:

```python
catalog = table.read_rows(max_rows=0, details=["columns"])
sample = table.read_rows(max_rows=10, details=["hierarchy", "row_data"])
search_state = table.get_list_search_state()
```

Проверяйте `details_status` для запрошенных секций. `row_data` требует актуальной
Testpilot.epf, а обычное чтение и пассивное состояние поиска работают и без неё.
См. [дополнительные сведения о таблице](TOOLS.md#tc_table--actions-on-a-form-table-choose-action).
Также можно ограничить возвращаемые текстовые значения через `max_cell_chars=200`;
`truncated_cells` содержит колонки и индексы усечённых строк. Поиск продолжает
сравнивать полные значения. `table.goto_next_row(steps=3)` и
`table.goto_previous_row(steps=3)` возвращают число подтверждённых команд, а не
фактически пройденных строк. При `ActionError` частичный результат в `result`.

Конвертация навигационных ссылок доступна даже до подключения:
`client.convert_to_navigation_link(metadata="Catalog.Partners", uuid="c3314ae6-6899-11e8-8780-b06ebf2faaf6")`
и `client.convert_from_navigation_link(navigation_link=...)`. Для открытия используйте
обычный `client.execute_command(command=...)`.
По умолчанию текст возвращается без подсветки поиска 1С; `text_format="raw"` сохраняет её.
При ограниченном построчном чтении `row_count=None` означает неизвестное общее число строк,
а `truncated=True` — наличие строк за пределами `max_rows`. Для полного подсчёта используйте
`read_rows(max_rows=0)`; он требует чтения всего списка.

```python
portion = table.read_rows(start_row=5, max_rows=3, include_protocol_stats=True)
rows = portion["rows"]               # позиции 5–7 в прочитанном массиве
stats = portion["protocol_stats"]    # requests, bytes_received, elapsed_ms
```

Срез строится из результата обычного чтения. При построчном чтении результат может
закончиться до заданной позиции, тогда причина отказа — `row_coverage_unverified`.
`include_protocol_stats` доступен также в `find_rows`, `search` и `get_context`.
Замер охватывает работу обработчика и очистку, предварительная проверка адреса
в `Element` выполняется до него. Если обработчик возвращает ошибку, полученные
счётчики доступны в `ActionError.result` либо в словаре при `check=False`.

Для краткого обзора формы используйте
`client.get_context(read_profile="availability", root_key=group.address["key"], visible_only=True, include_commands=False)`:
поддерево группы, без заведомо скрытых элементов, кнопок и командных групп.
С профилем или `properties` фильтры ограничивают само чтение и сохраняемый снимок;
без них — только выдачу `get_context`. Профили описаны в [справочнике действий](TOOLS.md#профили-чтения-формы).

`client.get_context()` и `form.get_context()` по умолчанию возвращают полное первое
описание, затем новые и изменившиеся элементы в `elements` и удалённые в `removed`.
Каждое возвращённое описание элемента заменяет прежнее; остальные элементы сохраняются.
Для полного описания при каждом вызове используйте `result_mode="full"`.
Фактический режим указан в ответе, `changed=False` означает отсутствие изменений.
Автоматическая точка сравнения обновляется только после полного успешного чтения;
`save_as_snapshot=True` по-прежнему создаёт отдельный фиксированный снимок для
`compare_snapshot`. Сохранённые снимки можно читать и сравнивать без обращения к 1С:

```python
before = form.create_snapshot(read_profile="field_values")
# Действия с формой.
after = form.create_snapshot(read_profile="field_values")
summary = client.compare_snapshots(snapshot_id=before["snapshot_id"],
                                   other_snapshot_id=after["snapshot_id"], section="summary")
page = client.read_snapshot(snapshot_id=after["snapshot_id"], cls="EditField", limit=20)
if page["has_more"]:
    next_page = client.read_snapshot(snapshot_id=after["snapshot_id"], cls="EditField",
                                     limit=20, offset=page["next_offset"])
```

`read_snapshot` также принимает сохранённый `context_id`. Исторический `node_id`
используется только в снимках; для действий с формой требуется актуальный объект.

Для полного ответа чтения используйте `element.call("get_data_presentation")`.
Для передачи готовых массивов `{key, handle, ...}` используйте
`client.call("set_fields", entries=...)` или `client.call("read_fields", targets=...)`.
В `set_fields` запись `{"select": {...}}` принимает параметры `select_value`
или `select_values` (с ключом `values` для множественного выбора).
Поля заполняются в порядке словаря; в конце проверяются все заданные значения.
Отказ останавливает заполнение без отката предыдущих изменений.

Значение поля можно выбрать через выпадающий список или форму выбора:

```python
counterparty = client.find_object(name="Контрагент")
counterparty.select_value(value="Ромашка")
# Для одноимённых элементов — точные значения колонок формы выбора:
counterparty.select_value(match={"Наименование": "Ромашка", "ИНН": "7701234567"})
counterparty.select_value(value="Ромашка", search_text="Ромаш")
# Для большого справочника — расширенный поиск внутри формы выбора:
counterparty.select_value(match={"ИНН": "7701234567"}, expected="Ромашка",
                          search_in_choice=True)
field.get_value_types()
field.select_value(data_type="Строка", text="Комментарий")
# Создание только открывает карточку; проверить остановочный исход через check=False:
result = counterparty.select_value(value="Новый", open_create_if_missing=True, check=False)

# Поля, которых ещё нет на форме, разрешаются перед заполнением.
client.set_fields({switch: True, "ДополнительноеПоле": "Тест"},
                  form=form, skip_unchanged=True)
table.set_row_values(
    conditions=[{"column": "Код", "text": "000001"}],
    cells=[{"column": "ТоварыНоменклатура", "select": {"value": "Товар А"}},
           {"column": "ТоварыКоличество", "text": "5"}],
    skip_unchanged=True)
table.add_rows(rows=[{"cells": [
    {"column": "ТоварыНоменклатура", "select": {"value": "Товар Б"}}
]}])
```

`expected` дополнительно проверяет текст поля после выбора. Неоднозначность и
превышение `max_rows` останавливают действие. Для ячейки таблицы сначала установите
нужную строку; после одиночного выбора её редактирование остаётся открытым. Служебная обработка
не требуется. [Параметры выбора](TOOLS.md#tc_field--actions-on-a-form-field-button-group-or-element-addition-choose-action).

Множественный выбор спискового поля:

```python
payments = client.find_object(name="ВидыОплаты")
payments.select_values(values=["Наличные", "Карта"])
payments.select_values(values=["Перевод"], mode="add")
payments.select_values(values=["Наличные"], mode="remove")
payments.select_values(values=[])  # Очистить список.
form.set_fields(entries=[
    {"name": "ВидыОплаты", "select": {"values": ["Карта", "Перевод"]}},
])
```

Результат содержит `values_before`, `values_after` и `verified`. Для
различения записей можно использовать `{"match": {"Код": "00123"},
"expected": "Ромашка"}` вместо строки. `search_in_choice=True`
работает с точными критериями. Для строкового отбора «В списке»
используйте отдельные элементы `{"text": "000000005"}`.
Те же параметры в `select` принимают `set_row_values` и `add_rows`.
Прямой вызов `select_values` для ячейки завершает принадлежащий ему
редактор строки; в пакетной операции строка завершается один раз.
Проверяется отдельный фактический состав, а не разделённая строка
представления. Неподтверждённые прикладные редакторы отклоняются.

Поиск средствами самой 1С запускается одним действием:

```python
table = client.find_object(name="Список", cls="Table")
result = table.search(text="Ромашка", max_rows=100)
rows = result["rows"]
table.search(text="")  # Очистить поиск, сохранив отборы списка.
```

Действие проверяет текст поиска и совпадение двух чтений с интервалом `settle_time=2`
секунды. `truncated` показывает неполную выдачу; `timeout=180` ограничивает всю операцию.
При медленном обновлении списка интервал наблюдения можно увеличить.

Стандартный диалог поиска доступен отдельно от строки поиска:

```python
fields = table.get_list_search_fields()
table.search_advanced(search_field="Наименование", text="Кабель", match="contains")
table.search_advanced(search_field="Код", text="T0005", match="exact", return_rows=False)
result = table.clear_list_search(search_field="Код", return_rows=False)
assert result["clear_verified"]
```

С 8.3.16 `search_field` выбирает один отображаемый пункт собственного дополнения
таблицы по точному имени поля. По подписи нельзя отличить результат поиска от
прикладного отбора. Для отдельно расположенного дополнения получите его ссылку
через `get_list_search_state` или дерево формы и передайте точный текст пункта
в `delete_view_status_item(index=...)`. Вызов `table.clear_list_search()` целиком
отменяет критерии поиска.

Сворачиваемой группе формы можно задать состояние методами `group.expand()` и
`group.collapse()`. При подтверждённом повторном вызове `changed=False`, а `opened`
содержит текущее состояние. Наблюдение доступно с 8.3.16 при включённом чтении
результата. Подробнее в [описании действий с таблицами и группами](TOOLS.md#tc_table--read-and-edit-table-or-tree-rows-manage-selection-and-expand-or-collapse-nodes-choose-action).

Для списка со стандартной командой «Настройка списка» доступны чтение и изменение
отборов, сортировки, группировки и условного оформления:

```python
table = client.find_object(name="Список")
fields = table.get_list_settings_fields(section="filters")
settings = table.get_list_settings()
table.set_list_settings(
    filters=[{"field": "Наименование", "comparison": "contains", "value": "Кабель"}],
    orders=[{"field": "Наименование", "direction": "asc"}],
    replace=True,
)
table.set_list_settings(filters=[], replace=True)  # Убрать отбор, оставить сортировку.
tree = table.get_list_settings_fields(section="grouping", max_depth=2)
table.set_list_settings(grouping=[{"field_path": ["Родитель", "Наименование"]}], replace=True)
table.get_list_settings(sections=["filters", "grouping"], filter_hierarchy=True)
table.reset_list_settings()  # Все стандартные настройки, не пустые разделы.
```

Названия полей берутся из `get_list_settings_fields`, значения передаются текстом,
как при ручном вводе. По умолчанию настройки дополняются; `replace=True` заменяет
только переданные разделы. При ошибке частичные изменения остаются в открытой форме.
Подробности параметров — в [описании действий таблицы](TOOLS.md#tc_table--read-and-edit-table-or-tree-rows-manage-selection-and-expand-or-collapse-nodes-choose-action).

### Открытие известной строки списка

Для открытия карточки по известному значению достаточно `goto_row` и `choose_row`.
`goto_row` принимает видимый заголовок колонки. Найдите его по техническому имени
элемента, чтобы один тест работал и с английскими заголовками.

```python
table = approver.find_object(name="Список", cls="Table", timeout=10)
title = table.find_object(name="Наименование").info["title"]
table.goto_row(column=title, value=card_name)
table.choose_row()
```

### Вывод и чтение табличного документа

```python
output = table.output_list(columns=["Код", "Наименование"])
doc = output["document"]
address = {k: doc[k] for k in ("key", "handle")}
client.write_content_to_file(**address, filename="D:/Reports/List.xlsx", verify_file="required")
page = client.read_document(**address, read_mode="export", filename="D:/Reports/List.mxl")
while not page["complete"]:
    if page.get("export_id"):
        page = client.read_document(read_mode="export", export_id=page["export_id"],
                                    start_address=page["next_address"])
    else:
        page = client.read_document(**address, start_address=page["next_address"])
```

Путь относится к клиенту 1С. Файл сохраняется один раз; страницы с `export_id` не зависят
от открытости формы. `find_text` также принимает `export_id`. Если точное представление
типизированных значений или геометрию нельзя получить из сохранённых данных, возможна
нативная подстановка. В этом случае страницы читаются на живом поле, а не по снимку.
Подробности проверки файла и альтернативы: [TOOLS.md](TOOLS.md#табличные-документы-и-вывод-списков).

### Быстрые настройки отчёта и табличный результат

```python
# report — открытая управляемая форма отчёта, найденная через find_object.
settings = report.get_report_settings(include_details=True)
report.set_report_settings(settings=[
    {"name": "Период", "period": {"start": "2024-01-01", "end": "2024-12-31"}},
    {"name": "Склад", "value": "Центральный склад"},
])
# Формирование — отдельное действие в тесте.
report.find_object(title="Сформировать", cls="Button").click()
# document — найденное поле сформированного табличного документа.
page = document.read_document(presentation="table")
```

При чтении `enabled` относится к использованию настройки, а `writable` —
к доступности её контролов. Состав списков и режим периода читаются в
деталях, если редактор можно однозначно определить и безопасно открыть.
При изменении нет автоматического формирования/сохранения варианта.
Используйте обычные проверки готовности результата, если отчёт формируется в фоне.

Для крупного отчёта сохраните MXL один раз и читайте повторные страницы
из этой же неизменяемой модели:

```python
page = document.read_document(presentation="table", read_mode="export",
                              filename="D:/Reports/Report.mxl")
export_id, projection_id = page["export_id"], page["projection_id"]
while True:
    assert page["page_coverage_complete"], page
    for table in page["tables"]:
        for row in table["rows"]:
            print(row["source_row"], row)
    if page["complete"]:
        break
    page = client.read_document(presentation="table", read_mode="export",
                                export_id=export_id, projection_id=projection_id,
                                start_address=page["next_address"])
```

Названия колонок, заголовки и кандидаты на итоги находятся отдельно от строк.
Если структура не распознана, исходные значения сохраняются в `raw_rows`.
Подробнее: [настройки отчёта](TOOLS.md#быстрые-настройки-отчёта) и
[структурированное чтение](TOOLS.md#структурированное-чтение-отчётов).

### Переносимые эталоны и файлы

Однократно сохраните утверждённое состояние; в последующих тестах
сравнивайте открытую форму, не обновляя эталон при несовпадении.

```python
form.save_baseline(filename="baselines/order.json",
                   elements=[{"name":"Организация"}, {"name":"Склад"}],
                   properties=["presentation"])
# В другом тесте, на заново найденной форме:
form.check_baseline(filename="baselines/order.json", timeout=3)
```

Менеджерские пути находятся внутри TC1C_TEST_FILES_DIR. Сохранённые
документы и выгрузки можно проверить без запуска клиента:

```python
from testpilot import Client

with Client() as reader:
    catalog = reader.get_document_areas(source_filename="reports/invoice.mxl")
    page = reader.read_document(read_mode="export", export_id=catalog["export_id"],
                                area_name="Итого")
    reader.compare_document(export_id=catalog["export_id"],
                            baseline_filename="baselines/invoice.mxl")
    reader.compare_files(baseline_filename="baselines/data.json",
                         actual_filename="exports/data.json")
```

check=False возвращает структуру отказа с matched, complete, differences
и необязательной диагностикой. Подробности в [TOOLS.md](TOOLS.md).

## Открытие файлов и системные диалоги

`client.open_file(filename=...)` открывает файл по абсолютному пути на компьютере
клиента 1С. Для обычного документа проверьте `opened` и `verification`.

```python
opened = client.open_file(filename=r"C:\QA\Отчёт.mxl")
assert opened["opened"] and opened["verification"] == "path_and_type"
```

При открытии EPF используйте `check=False`, если ожидается штатный вопрос безопасности.
Из результата `confirmation_required` возьмите адрес и текст `dialog`, ответьте
отдельным `answer_dialog` и проверьте форму обработки. Если обычное действие формы
уже открыло системный выбор файла, сначала прочитайте состояние с `check=False`.

```python
state = client.get_active_window(check=False)
assert state["code"] == "client_busy" and state["dialog"]["kind"] == "file_dialog"
result = client.answer_file_dialog(ref=state["dialog"]["ref"], filename=r"C:\QA\Импорт.txt")
assert result["selected"] and result["client_ready"]
```

Для отмены передайте `cancel=True` вместо `filename`. Подтверждение выбора описывает
состояние диалога. Результат обработки файла проверяйте на форме.

## Проверки ожидаемого состояния

Все девять действий `check_*` из [TOOLS.md](TOOLS.md#проверки-ожидаемого-состояния)
доступны через Python API. `check=True` по умолчанию выбрасывает `ActionError`
как при несовпадении, так и при невозможности подтвердить состояние. Для
проверки ожидаемого отказа используйте `check=False` и читайте `matched`,
`complete`, `code` и `differences`.

```python
client.check_fields({
    customer: {"text": "Ромашка", "enabled": True},
    amount: {"presentation": {"text": "1250.00", "match": "numeric"}},
}, timeout=2)
client.check_fields({"Комментарий": {"filled": True}}, form=form)
table.check_rows(expected_rows=[{"Номенклатура": "Товар А"}], mode="contains")
table.check_row_count(expected_count={"min": 1}, timeout=3)
field.check_choice_list(expected_items=["Да", "Нет"])
form.check_form_state(expected_state={"modified": False})
client.check_objects(name="ДополнительноеПоле", expected_count=1, timeout=3)
client.check_user_messages(expected_messages=[{"text": "Не заполнено", "match": "contains"}],
                           timeout=3)
document.check_cells(cells=[{"address": "R1C1", "text": "Итого"}])
window.check_window(window_state="closed", timeout=3)

result = table.check_row_count(expected_count=0, check=False)
assert result["matched"] is False  # Отличается от неизвестного состояния (None).
```

`timeout` задаёт ожидание условия, не сетевой таймаут. Проверки пассивны,
кроме полной проверки таблицы (может перемещать строку и снимает выделение)
и явно разрешённого открытия закрытой панели сообщений. На 8.3 пассивное
чтение текущих ячеек может быть недоступно; оно не активирует строку ради проверки.

## Ошибки и отчёты

Панель сообщений открывается через `client.open_user_messages_panel()` или
`window.open_user_messages_panel()`. `get_user_message_texts()` временно открывает
закрытую панель и восстанавливает её состояние после чтения. Автоматическое открытие
требует локального клиента Windows/Linux с доступным активным окном; на обычном рабочем
столе оно должно быть на переднем плане. Закрытие панели не удаляет сообщения.
После «Провести» вызов `client.get_user_message_texts(wait=0.75, open_if_closed=False)`
до 0,75 секунды ждёт, пока 1С сама откроет панель. Уже открытую панель он читает сразу.

Ожидание результата можно явно оформить через `wait_until`:

```python
def read_startup_window():
    result = client.call("get_active_window", check=False)
    if result.get("error") or result.get("exception"):
        raise ActionError("get_active_window", result)
    return result

window = client.wait_until(
    "Ожидание готовности клиента",
    read_startup_window,
    condition=lambda result: bool(result.get("ok") and result.get("key")),
    timeout=120,
    interval=1,
)
```

Первый callback читает состояние, `condition` проверяет результат. При выполнении
условия возвращается прочитанный результат. Проверки повторяются только при ложном
условии; исключения сразу прерывают ожидание. По таймауту возникает `ActionError`
с кодом `wait_timeout` и последним ответом в `result["last_result"]`.
Таймаут ограничивает цикл опроса; уже выполняющийся вызов ограничивается собственным
таймаутом операции. Вложенные ожидания не поддерживаются.

В HTML-журнале это один этап с длительностью, количеством проверок и результатом.
Ответы проверок находятся внутри свёрнутого блока подробностей. В фильтр ошибок
попадает неуспешный этап ожидания. Проверки внутри ожидания не создают скриншоты
журнала, в том числе в режиме `all`. В JSONL сохраняются отдельные вызовы с `wait_id`
и события `wait_start`/`wait_finish`. Вне `wait_until` оформление вызовов прежнее:
сам по себе `check=False` не меняет их статус в журнале. Без журналирования
ожидание выполняется так же.

После успешного отключения или остановки клиента журнал также не пытается снять
экран уже освобождённого подключения.

Отказ действия вызывает `ActionError`. В `error.action`, `error.code` и
`error.result` доступны название действия, код и полный результат, включая
успешно выполненную часть групповой операции. Несовпадение ожидаемого значения
проверяется обычным `assert`; отсутствие элемента — отдельная ошибка поиска.

```python
with pytest.raises(ActionError) as error:
    form.find_object(name="НесуществующееПоле")
assert error.value.code == "object_not_found"

# Когда отказ — ожидаемый результат, его можно проверить без исключения.
result = table.call("delete_rows", scope="selected", check=False)
assert result["code"] == "no_selected_rows"
```

При `--tc-client-scope test` fixture после теста останавливает запущенный ею клиент либо
отключается от внешнего. При `session` это происходит в конце прогона; после каждого
теста завершается его журнал. Ошибка остановки видна на фазе `teardown`.
Созданные в базе данные автоматически не удаляются и не откатываются.

## Диагностика падений

В `--tc-artifacts` создаётся каталог каждого теста. `result.json` содержит общий итог
и вердикты `setup`, `call`, `teardown` в `phases`. При падении смотрите `failure_phase`,
ошибку этой фазы и `diagnostics` для нужного сеанса. Для одной роли диагностические
данные лежат в корне результата, для `testpilot_users` — внутри `users[имя]`.
Первый доступный контекст видимых полей активной формы сохраняется как `context.json`,
контексты отдельных фаз — как `context-setup.json`, `context-call.json` или
`context-teardown.json`. Это чтение использует `field_values` с ограничением времени.
Диагностика показывает состояние окна в момент наблюдения. Сообщения 1С могут
относиться к предыдущим действиям, а для уже закрытого клиента в отчёте будет
указана недоступность материалов.
Путь к каталогу также включается в JUnit XML, если передан `--junitxml report.xml`.

Файлы из `download_html_file()` сохраняются в `testpilot_artifacts/downloads` текущего теста
даже при выключенном журналировании. При одинаковых именах добавляется номер.
В режиме `--tc-client-scope session` каждый тест получает свой каталог и свои квитанции скачиваний.

Чтобы снимать окно только при падении pytest, используйте `--tc-screenshots on-failure`.
Достаточно, чтобы `TC1C_SCREENSHOTS` разрешал захват. Снимок сохраняется до закрытия
доступного клиента, включая ошибку `teardown`. `check=False` в прошедшем тесте и ожидаемый
`xfail` снимок не создают. Путь к PNG указан в `diagnostics[фаза].screenshot.path`.

```bash
python -m pytest tests/test_document.py --tc-profile ut_admin --tc-screenshots on-failure
```

Скриншоты журнала по умолчанию выключены. `--tc-screenshots actions` и
`--tc-screenshots all` используют настройки `TC1C_SCREENSHOTS`, `TC1C_LOGGING`
и `TC1C_LOG_SCREENSHOTS`. При `TC1C_LOG_SCREENSHOTS=false` снимок по явно выбранному
`on-failure` сохраняется только как файл диагностики. В отчётах доступна текстовая
диагностика. Явный `get_screenshot` в тесте использует `TC1C_SCREENSHOTS`.

## Дополнительные свойства формы

`client.get_context()` может дополнять элементы подсказками ввода, ограничениями типов
и настройками выбора. Настройка `TC1C_FORM_DETAILS=auto` включена по умолчанию:
свойства читаются, если клиент запущен с обновлённой Testpilot.epf. Для отключения
укажите `TC1C_FORM_DETAILS=false` до импорта `testpilot`.

В Python API обработка подключается через `code_epf` в аргументах запуска или профиле,
либо через общий путь `TC1C_CODE_EPF`. Явный `code_epf=""` оставляет запуск без обработки.
Разрешать инструменты выполнения кода или запросов в MCP для этого не требуется.

Свойства находятся в `elements[].details`, состояние дополнительного чтения — в
`form_details`. Его ошибка не заменяет основной результат формы и сама по себе не
вызывает `ActionError`. Поля и режимы описаны в [справочнике действий](TOOLS.md#дополнительные-свойства-формы).
Явный `read_fields` возвращает частичный результат при недоступном свойстве; получить его
без исключения можно через `client.call("read_fields", targets=[comment.address],
properties=["mask", "multiline"], check=False)` либо из `ActionError.result`.

## Форматы отчётов

`--tc-reports` выбирает `html`, `allure`, `pdf`, их комбинации или `none` (только JSONL).
По умолчанию используется `TC1C_LOG_REPORTS`, а если переменная не задана — `html`.
Журнал и скриншоты собираются один раз; HTML и Allure используют одни и те же события.
`TC1C_LOGGING` включает журналирование, `--tc-screenshots` задаёт режим снимков.

Для Allure установите дополнительную зависимость:

```bash
pip install "1c-testpilot[allure]"
python -m pytest examples/pytest/zup/test_hire_employee.py --tc-profile zup_demo --tc-reports html,allure --tc-screenshots actions --tc-artifacts test-results/zup --junitxml test-results/zup.xml
```

При выборе Allure результаты сохраняются в `<tc-artifacts>/allure-results`.
Путь можно переопределить стандартным `--alluredir`. Для сборки и просмотра нужен
[Allure Report](https://allurereport.org/docs/install/):

```bash
allure generate test-results/zup/allure-results -o allure-report
allure open allure-report
```

Каждый pytest-тест имеет собственный результат Allure. Действия Testpilot отображаются
как шаги с параметрами, ответами и скриншотами; `wait_until` группирует проверки ожидания,
а `run_scenario` — шаги воспроизведения. При падении прикладывается полученный контекст формы.
Итог фаз прикладывается к результату теста как `Testpilot result`. Ошибка
закрытия видна в шаге `Testpilot cleanup` и в итоговой фазе, в том числе когда
Allure присвоил самому тесту статус `skipped` после пропуска его тела.
Ожидаемый отказ, прочитанный с `check=False`, остаётся виден в шаге, но итог теста определяет pytest.
Фикстура `testpilot_step` сохраняет именованные этапы во всех включённых отчётах.
Используйте `with testpilot_step("Проверить состояние заказа"):` вокруг действий
и обычных `assert`. Этапы могут вкладываться. В HTML и PDF каждого пользователя
видна структура этапов и его вызовы. В Allure этап содержит вызовы всех участников
с подписями. Вложение со снимком при падении подписано фазой, участником и путём
этапа, когда исключение вышло из этого этапа.

Для PDF установите `pip install "1c-testpilot[pdf]"` и укажите
`--tc-reports pdf` или `--tc-reports html,pdf`. В каталоге журнала каждого теста
после завершения появится `report.pdf`; `result.json` содержит pdf_reports и report_errors.
Ошибки формирования PDF не меняют исход pytest-теста. Отчёт формируется из записанных событий,
без повторного запуска теста. Самостоятельный Python Client также может вызвать
`start_logging(reports=["pdf"])` и `stop_logging()`.

JUnit XML независимо включается параметром `--junitxml`. Каталог результатов Allure
управляется плагином `allure-pytest`; лимит `TC1C_LOG_MAX_MB` относится к журналам Testpilot.

Запись XML-сценариев и `run_scenario` доступны через тот же Python API. Для новых
pytest-тестов действия и проверки можно писать непосредственно на Python.
`client.run_scenario(path="scenario.xml")` по умолчанию возвращает сводку;
`result_mode="full"` добавляет список `steps`. При включённом логировании подробности
сохраняются в журнале в обоих режимах, пути к нему и отчётам находятся в `logging`.

### Запись и преобразование в pytest

```python
capture = client.record_start(mode="native", record_checks=True)
# Ручные действия пользователя либо обычные вызовы Python API.
# Явные проверки ожидаемого состояния будут записаны как проверки.
client.record_finish(path="scenario.xml")
client.run_scenario(path="scenario.xml", check_only=True, version="8.3.27.1936")
client.convert_to_python(path="scenario.xml", output_path="test_scenario.py")
# pytest test_scenario.py --tc-profile <имя профиля>
```

`record_status()` не обращается к 1С. Последний результат можно получить повторно
через `record_get_result(capture_id=capture["capture_id"])` и сохранить в файл;
повторный Finish для этого не нужен. `synth` (режим по умолчанию) видит только
действия Testpilot, `native` также записывает действия пользователя. `strict=True`
при replay проверяет весь документ до первого изменения UI, но не откатывает
уже выполненные действия при ошибке времени исполнения.

Конвертация XML не требует работающего клиента. Сгенерированный тест использует
фикстуру `testpilot` и обычные действия `Client`/`Element`. Для специальных шагов,
где требуется сохранить точный guard и порядок нативной записи, он вызывает
`Client.execute_recorded_step` с типизированным описанием записанного шага.
Это часть Python API для конвертации, не отдельный MCP-инструмент. Ссылки на
элементы разрешаются заново при выполнении. Файл теста можно редактировать;
не заменяйте проверку результата одним чтением значения. Пропущенные действия
исходного захвата конвертер восстановить не может.

### Продолжение записи из файла

```python
client.record_start(path="order-test.jsonl", mode="synth", record_checks=True)
# Выполните действия через Client и Element.

# В следующем подключении, в подходящем начальном состоянии.
report = client.run_scenario(path="order-test.jsonl", check_only=True, check=False)
last = report["draft"]["replayable_through_step"]
if last:
    client.run_scenario(path="order-test.jsonl", to_step=last)
client.record_start(path="order-test.jsonl", keep_steps=last, record_checks=True)
# Выполните новые действия.
client.record_finish(path="order-test.xml")
```

`check=False` возвращает и сведения о прерванном рабочем файле. Если
`draft.blocked_step` указывает на неизвестный результат, проверьте эффект
действия на форме или в базе перед воспроизведением и продолжением. Для части
сценария используйте `from_step` и `to_step`, обе границы включены. Подготовьте
нужную форму до запуска фрагмента, который начинается с ввода или клика.

Файл JSONL сохраняет действия `synth` по мере выполнения. Для ручной
записи `native` завершайте отдельные отрезки вызовом `record_finish()`.
Затем продолжайте в том же файле с числом завершённых отрезков в `keep_steps`.

## Последовательности действий и диалоги

`client.execute_actions` выполняет несколько обычных действий синхронно
в одном подключении. Не нужно создавать XML или новый сценарий заранее.
Адрес из ранее полученного `Element.address` можно передать в `target`;
для появляющихся позднее элементов используйте имя или binding.

```python
result = client.execute_actions(steps=[
    {"action": "input_text", "target": {"name": "Наименование", "cls": "EditField"},
     "arguments": {"text": "Тестовый элемент"}},
    {"action": "check_fields", "target": {"cls": "ManagedForm"},
     "arguments": {"checks": [{"name": "Наименование", "text": "Тестовый элемент"}]}}
], timeout=20, check=False)
assert result["ok"], result
```

По умолчанию возвращается сводка; `result_mode="full"` добавляет результаты
шагов. Для выборочного снятия критерия и раскрытия или сворачивания группы
сводка включает `step_receipts` с подтверждённым эффектом. Там же возвращаются
`protocol_stats` шагов, у которых включён `include_protocol_stats`. При `check=True` (по умолчанию) отказ вызывает обычный `ActionError`,
с результатом операции. Выполненные шаги не откатываются. Для явного
перехода на новую форму передайте `after_window`, а для выбора кнопки вопроса
— отдельный шаг `answer_dialog` с `expected_question` и `button_title`
или `button_name`. Полный контракт: [TOOLS.md](TOOLS.md#выполнение-последовательности-ui-действий).

Вне цепочки те же составные операции доступны отдельно:

```python
client.answer_dialog(button_title="Отмена", expected_question="Данные были изменены. Сохранить изменения?")
client.close_windows(exclude=[report_window.address])  # только чистые рабочие окна
client.close_function_panel()
client.set_file_dialog_results(answers=[
    {"result": True, "filename": "/tmp/A.txt"},
    {"result": False}
])
```

Очередь подготавливается до открытия диалогов; имена файлов относятся к машине,
на которой запущен клиент 1С. `append=True` добавляет ответы без очистки.
Остаток явно подготовленной очереди не сбрасывается служебным экспортом;
для освобождения используйте `clear_file_dialog_result()` на поддерживающей
её платформе. Групповое закрытие по умолчанию не отбрасывает несохранённые данные
и не отменяет ввод. Подробнее — [закрытие окон](TOOLS.md#диалоги-и-закрытие-окон)
и [файловые диалоги](TOOLS.md#очередь-ответов-на-файловые-диалоги).

## Код и запросы в текущем сеансе 1С

Для `execute_code` и `execute_query` запустите клиент с
[внешней обработкой Testpilot](../onec/Testpilot/README.md).
В профиле, выбранном через `--tc-profile`, укажите `code_epf`:

```yaml
profiles:
  demo:
    base: 'D:/Bases/Demo'
    code_epf: 'D:/Tools/1c-testpilot/onec/Testpilot/Testpilot.epf'
```

При запуске профиля обработка автоматически открывается и проверяется на готовность.
После этого доступны `execute_code`, `execute_query`, `get_metadata`,
`list_custom_bsl_functions` и `execute_custom_bsl_function`. Настройки публикации
MCP (`TC1C_CODE_EXECUTION`, `TC1C_QUERY_EXECUTION`, `TC1C_METADATA`, `TC1C_FUNCTIONS`)
для Python-тестов не требуются. Пользовательские функции добавляются в
[реестр обработки](../onec/Testpilot/CUSTOM_FUNCTIONS.md).

Вместо внешней обработки можно использовать встроенную обработку расширения:
в профиле или аргументе `launch_client` укажите `code_processor: 'Обработка.ЮТТестПилот'`.
`code_processor` взаимоисключающий с `code_epf`; при его использовании `/Execute` не передаётся,
а расширение открывает форму Helper по маркеру `/CTestPilot`. Формы Helper и FilePicker
распознаются как `Обработка.<Имя>.Форма.*` и `DataProcessor.<Имя>.Form.*`.

При запуске из кода путь можно передать непосредственно:

```python
from testpilot import Client

with Client() as client:
    client.launch_client(
        base="D:/Bases/Demo",
        code_epf="D:/Tools/1c-testpilot/onec/Testpilot/Testpilot.epf",
    )
    assert client.execute_query(query="ВЫБРАТЬ 1 КАК Число")["rows"] == [{"Число": 1}]
```

Общий путь можно задать через `TC1C_CODE_EPF` до импорта `testpilot`.
Приоритет: аргумент `code_epf`, затем профиль, затем переменная окружения.
`code_epf=""` в `launch_client` или `start` запускает клиент без обработки даже при
заданном пути в профиле или окружении. При подключении к работающему клиенту
используется уже открытая обработка; если её нет, выполнение сообщает `helper_not_ready`.

Пример теста со стандартной фикстурой и профилем с `code_epf`:

```python
def test_document_was_saved(testpilot):
    # Перед этим тест создаёт документ через обычные действия над формой.
    rows = testpilot.execute_query(
        query="ВЫБРАТЬ Номер, Проведен ИЗ Документ.ЗаказКлиента ГДЕ Номер = &Номер",
        parameters={"Номер": "ТД00-000001"},
        limit=2,
    )
    assert rows["returned_rows"] == 1
    assert rows["rows"][0]["Проведен"] is True

    value = testpilot.execute_code(
        context="client",
        code='Результат = Параметры["текст"] + "!";',
        parameters={"текст": "Проверка"},
    )
    assert value["result"] == "Проверка!"
```

Запросы учитывают текущие права пользователя 1С.
Возвращаемые даты, ссылки и перечисления имеют явное JSON-представление,
описанное в документации обработки. Ошибки возвращаются через `ActionError`.

## Сочетания клавиш

`client.send_keys(keys=["CTRL", "SHIFT", "BACKQUOTE"])` отправляет сочетание активному
локальному окну; здесь — переключает панели. `client.list_shortcuts(search="панели")`
ищет сочетания в справочнике без подключения. Отправка не подтверждает выполнение
команды: проверяйте результат. Подробнее — [сочетания клавиш](TOOLS.md#tc_keyboard--сочетания-клавиш).

`field.send_keys(keys=["HOME"])` переключает на окно найденного поля, устанавливает
фокус и отправляет клавишу после проверки адресата. Аналогично работает
`table.send_keys(keys=["CTRL", "END"])`. Активация может завершить незаконченный ввод;
прежний фокус не восстанавливается.
