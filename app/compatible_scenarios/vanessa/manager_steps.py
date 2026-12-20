"""Vanessa steps whose state belongs to the scenario runner."""
from dataclasses import replace
import re
import time
from decimal import Decimal

from ..errors import Failure
from ..shared.bsl.language import NULL, Structure
from . import syntax, values
from .language_steps import observation_attempts, running_settings, seconds
from .project import setting


_NAVIGATION = {
    'явыполняюкомандукомандногоинтерфейса': 'command/',
    'яоткрываюобщуюформу': 'list/ОбщаяФорма.',
    'яоткрываюосновнуюформудокумента': 'data/Документ.',
    'яоткрываюосновнуюформужурналадокументов': 'list/ЖурналДокументов.',
    'яоткрываюосновнуюформуобработки': 'app/Обработка.',
    'яоткрываюосновнуюформуотчета': 'app/Отчет.',
    'яоткрываюосновнуюформупланавидоврасчета': 'data/ПланВидовРасчета.',
    'яоткрываюосновнуюформупланавидовхарактеристик': 'data/ПланВидовХарактеристик.',
    'яоткрываюосновнуюформупланасчетов': 'data/ПланСчетов.',
    'яоткрываюосновнуюформурегистранакопления': 'data/РегистрНакопления.',
    'яоткрываюосновнуюформурегистрасведений': 'data/РегистрСведений.',
    'яоткрываюосновнуюформуспискадокумента': 'list/Документ.',
    'яоткрываюосновнуюформуспискапланавидоврасчета': 'list/ПланВидовРасчета.',
    'яоткрываюосновнуюформуспискапланавидовхарактеристик': 'list/ПланВидовХарактеристик.',
    'яоткрываюосновнуюформуспискапланасчетов': 'list/ПланСчетов.',
    'яоткрываюосновнуюформуспискарегистрабухгалтерии': 'list/РегистрБухгалтерии.',
    'яоткрываюосновнуюформуспискарегистранакопления': 'list/РегистрНакопления.',
    'яоткрываюосновнуюформуспискарегистрарасчета': 'list/РегистрРасчета.',
    'яоткрываюосновнуюформуспискарегистрасведений': 'list/РегистрСведений.',
    'яоткрываюосновнуюформуспискасправочника': 'list/Справочник.',
    'яоткрываюосновнуюформусправочника': 'data/Справочник.',
}


def navigate(run, entry, args, step):
    name = run.text(args[0])
    if not name.strip():
        raise Failure('invalid_step_arguments', 'The name in the navigation command is empty.')
    command = 'e1cib/' + _NAVIGATION[entry.identifier] + name
    attempts = setting(running_settings(run), 'КоличествоПопытокВыполненияДействия', default=1)
    for final in observation_attempts(run, attempts):
        result = run.call('get_child_objects', scope='application')
        main = [item for item in result.get('children', ()) if item.get('class') == 'MainFrame' and item.get('key')]
        if len(main) != 1:
            raise Failure('target_not_found', 'The navigation command requires one identifiable main window.')
        from .ui_steps import address
        run.call('activate', **address(main[0]))
        outcome = run.call('execute_command', command=command, allow_failure=not final)
        if outcome.get('ok') is True:
            return outcome


def empty_step(run, entry, args, step):
    return True


def always_true(run, entry, args, step):
    run.table(step)
    return True


def increment_condition(run, entry, args, step):
    name = 'СлужебнаяПеременная1'
    if name not in run.scope.local:
        raise Failure('scenario_variable_missing', f'Variable {name!r} is not defined.')
    value = run.scope.local[name] + 1
    run.set(name, value)
    return value < 4


def array_count(run, entry, args, step):
    name = run.text(args[0])
    collection = run.scope.global_values.get(name)
    if not isinstance(collection, list):
        raise Failure('scenario_variable_missing', f'Global array {name!r} is not defined.')
    return len(collection) == int(run.value(args[1]))


def message(run, entry, args, step):
    run._message(run.text(step.doc if step.doc is not None else args[0]))
    return True


def console(run, entry, args, step):
    text = run.text(args[0])
    run._message(text if text.endswith('\n') else text + '\n')
    return True


def three_messages(run, entry, args, step):
    for doc in step.docs:
        run._message(run.text(doc).replace('\n', ''))
    return True


def table_messages(run, entry, args, step, *, condition=False):
    for row_index, row in enumerate(run.table(step), 1):
        if condition:
            run._message(values.text(row[0]))
        else:
            for col_index, cell in enumerate(row, 1):
                run._message(f'Строка №{row_index}. Колонка №{col_index}. Значение={values.text(cell)}')
    return True


def _type(value):
    if value is None:
        return 'Неопределено'
    if value is NULL:
        return 'Null'
    if isinstance(value, bool):
        return 'Булево'
    if isinstance(value, (int, float, Decimal)):
        return 'Число'
    if isinstance(value, str):
        return 'Строка'
    if isinstance(value, list):
        return 'Массив'
    if isinstance(value, Structure):
        return 'Структура'
    from datetime import date
    return 'Дата' if isinstance(value, date) else type(value).__name__


def check_parameter_type(run, entry, args, step):
    actual = _type(run.scope.typed_argument(args[0]))
    return run.check(run.text(args[1]).casefold() == actual.casefold(),
                     'The scenario parameter has a different type.', actual_type=actual)


def typed_tables(run, entry, args, step):
    for row in step.table:
        for argument in row:
            cell = run.scope.typed_argument(argument)
            run._message(f'{values.text(cell)}, Тип={_type(cell)}')
    return True


def string_and_table(run, entry, args, step):
    rows = run.table(step)
    if not rows or not rows[0]:
        raise Failure('invalid_step_arguments', 'The step needs a table with a first cell.')
    run._message(run.text(step.doc if step.doc is not None else args[0]))
    run._message(values.text(rows[0][0]))
    return True


def async_exception(run, entry, args, step):
    time.sleep(min(.1, run.left()))
    run.left()
    raise Failure('scenario_failed', 'ИсключениеВАсинхронномШагеVAТогдаОбработчик')


def sync_or_async(run, entry, args, step):
    value = run.text(args[0])
    run._message('ЗначениеПараметра=' + value)
    if value == 'Нет':
        return True
    time.sleep(min(.1, run.left()))
    run.left()
    raise Failure('scenario_failed', 'Исключение_ОбработчикЯВызываюСинхронно_асинхронныйШаг')


def clipboard(run, entry, args, step):
    value = run.text(args[0]).replace('\\n', '\n')
    run.mask.items.update([value] if value else [])
    return run.call('set_clipboard_text', text=value)


def set_interval(run, entry, args, step):
    run.step_interval = seconds(run.value(args[0]))
    return True


def previous_case_passed(run, entry, args, step):
    return run.check(run.previous_case is not None and run.previous_case['status'] == 'passed',
                     'The previous scenario did not finish successfully.')


def stop(run, entry, args, step, *, target='case'):
    from .runner import StopCase
    status = run.text(args[0]).casefold() if args else 'passed'
    if status not in ('passed', 'failed', 'skipped', 'pending', 'broken'):
        raise Failure('invalid_step_arguments', 'Unknown Vanessa result status.')
    raise StopCase(target, status)


def configure_layout(run, entry, args, step, *, from_area=False):
    if from_area:
        area = run.text(args[0])
        parsed = re.fullmatch(r'R(\d+)C(\d+)(?::R(\d+)C(\d+))?', area, re.I)
        if not parsed:
            raise Failure('invalid_step_arguments', 'Use R1C1:R2C2 syntax for a layout area.')
        first_row, first_col, last_row, last_col = parsed.groups()
        start_row, start_col = int(first_row), int(first_col)
        last_row, last_col = int(last_row or first_row), int(last_col or first_col)
        bounds = start_row, start_col, last_row - start_row + 1, last_col - start_col + 1
    else:
        bounds = tuple(int(run.value(argument)) for argument in args)
    if any(n < 1 for n in bounds):
        raise Failure('invalid_step_arguments', 'Layout coordinates and counts must be positive.')
    run.layout_bounds = bounds
    return True


def check_mcp_result(run, entry, args, step, *, operation):
    result = run.scope.local.get('ПоследнийРезультатMCP')
    if not isinstance(result, Structure) or any(
        not isinstance(result.get(key), str) for key in ('Имя', 'Статус', 'КодОшибки', 'Текст')
    ):
        raise Failure('scenario_variable_missing', 'This scenario has no explicitly saved MCP result.')
    text = result['Текст']
    if operation == 'success':
        return run.check(result['Статус'] == 'Успех', 'Expected a successful MCP result.')
    if operation in ('error', 'error_text'):
        run.check(result['Статус'] == 'Ошибка' and result['КодОшибки'] == run.text(args[0]),
                  'The MCP error code or status differs.')
        if operation == 'error':
            return True
        return run.check(run.text(args[1]).casefold() in text.casefold(), 'The MCP error text differs.')
    if operation == 'length':
        return run.check(len(text) < int(run.text(args[0])), 'The MCP response is too long.')
    if operation == 'prefix':
        prefix = run.text(args[0])
        line = next((line for line in text.split('\n') if line.startswith(prefix)), None)
        return run.check(line is not None and run.text(args[1]).casefold() not in line.casefold(),
                         'The expected MCP response line is absent or contains the text.')
    contains = run.text(args[0]).casefold() in text.casefold()
    return run.check(contains == (operation == 'contains'), 'The MCP response does not meet the text requirement.')


def inline_steps(run, entry, args, step, *, expect_failure):
    from .runner import _must_stop

    text = run.text(step.doc) if step.doc is not None else '\n'.join(values.text(row[0]) for row in run.table(step))
    if not text.strip() or len(run.calls) >= 64:
        raise Failure('invalid_step_arguments', 'The inline step needs a nonempty, nonrecursive list of steps.')
    if run.feature.language == 'en':
        header = '# language: en\nFeature: Inline steps\nScenario: Steps\n'
    else:
        header = 'Функционал: Вложенные шаги\nСценарий: Шаги\n'
    block = '\n'.join('    ' + line for line in text.splitlines())
    parsed = syntax.parse((header + block).encode('utf-8'), step.path)
    if len(parsed.scenarios) != 1 or not parsed.scenarios[0].steps:
        raise Failure('invalid_step_arguments', 'Inline text must contain scenario steps.')

    def relocate(nodes):
        return tuple(replace(node, line=step.line, children=relocate(node.children)) for node in nodes)

    program = relocate(parsed.scenarios[0].steps)
    issues = [issue for issue in run.program._inspect(run.feature, program, tuple(run.calls), False)
              if not issue.get('conditional')]
    if issues:
        first = issues[0]
        raise Failure(first['code'], first['error'])
    start = len(run.steps)
    run.calls.append(step)
    try:
        run.block(program)
    except Failure as exc:
        if not expect_failure or _must_stop(exc.result):
            raise
        for report in run.steps[start:]:
            if not report['ok']:
                report['handled'] = True
        run.set('ТекстОшибкиВозникшейВИсключении', exc.result['error'])
        return True
    finally:
        run.calls.pop()
    return run.check(not expect_failure, 'The inline steps completed without the expected exception.')
