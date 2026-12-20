"""Local scenario operations and bindings for client management and clipboard."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import random
import signal
import subprocess
import tempfile
import time

from ..errors import Failure
from ..shared.bsl.language import Structure, value_equal, value_in
from . import syntax, values
from .catalog import key
from .project import setting


_LOOP_VARIABLE_TRANSLATION = str.maketrans('', '', "\"\n\r <>.,\\/|':;!№%?*()@#$%^&*+-`~↓↑–")


def seconds(value):
    try:
        duration = float(value)
    except (ValueError, TypeError) as exc:
        raise Failure('invalid_step_arguments', 'The duration must be a number.') from exc
    if not math.isfinite(duration) or duration < 0:
        raise Failure('invalid_step_arguments', 'The duration must be finite and nonnegative.')
    return duration


def running_settings(run):
    settings = setting(run.program.project.settings, 'ВыполнениеСценариев', 'RunningScripts', default={})
    if not isinstance(settings, dict):
        raise Failure('invalid_settings', 'RunningScripts must be an object.')
    return settings


def action_attempt_count(run):
    settings = running_settings(run)
    attempts = setting(settings, 'КоличествоПопытокВыполненияДействия', 'numberofattemptstoperformanaction', default=3)
    return max(1, int(seconds(attempts)))


def same_spaces(run):
    return setting(running_settings(run), 'СчитатьОбычныйИНеразрывныйПробелыОдинаковыми',
                   'treatnbspandspaceasequal', default=True) is True


def observation_attempts(run, attempts):
    """Space read attempts one second apart within the scenario deadline."""
    count = max(1, int(seconds(attempts)))
    for index in range(count):
        if index:
            time.sleep(min(1, run.left()))
        run.left()
        yield index == count - 1


def async_timeout(run, step, requested):
    if step.kind in ('if', 'elseif'):
        return max(5, seconds(requested))
    settings = running_settings(run)
    minimum = setting(settings, 'ТаймаутДляАсинхронныхШагов', 'timeoutforasynchronoussteps', default=10)
    return max(seconds(minimum), seconds(requested))


def pure(run, entry, args, step):
    name = entry.identifier
    texts = [run.text(a) for a in args]
    family = entry.library
    if family == 'Пауза':
        duration = seconds(texts[0])
        available = run.left()
        time.sleep(min(duration, available))
        run.left()
    elif family == 'ПеременныеОкружения':
        name, target = texts
        value = os.environ.get(name, '')
        if value and any(secret in name.casefold() for secret in ('password', 'token', 'secret', 'key', 'пароль')):
            run.mask.items.add(value)
        run.set(target, value)
    elif family == 'ГенераторДанных':
        return random_value(run, name, texts)
    elif family == 'Лог':
        run.diagnostics.append(dict(level='info', message=run.mask(texts[0]), **step.at()))
    elif family == 'allure':
        run.metadata.setdefault('allure', []).append(dict(name=entry.report_name, arguments=texts, rows=run.table()))
    elif family == 'ПопыткаИсключение':
        if 'запомина' in name:
            run.set(texts[0], (run.last_error or {}).get('error', ''))
        elif run.last_error:
            raise Failure(run.last_error.get('code', 'application_error'), run.last_error['error'])
        else:
            raise Failure('invalid_step_arguments', 'There is no caught error in the current branch.')
    elif family == 'Условие':
        return memory_condition(run, name, texts)
    elif name.startswith('выражениевнутреннегоязыка'):
        expression, *rest = texts
        if 'имеетзначение' in name:
            actual = run.scope.evaluate(expression)
            return run.check(values.text(actual) == rest[0], 'The expression has a different value.', actual=actual)
        if 'втечениесекунд' in name:
            matched = run.poll(seconds(rest[0]), lambda: run.scope.evaluate(expression))
        else:
            matched = run.scope.evaluate(expression)
        return run.check(matched, 'The BSL expression is false.')
    elif name.startswith('язапоминаюзначениевыражения'):
        run.set(texts[1], run.scope.evaluate(texts[0]), global_scope=name.endswith('глобально'))
    elif name == 'язапоминаюстрокувпеременную':
        run.set(texts[1], texts[0])
    elif name in ('яудаляюпеременную', 'яудаляювсепеременные', 'яудаляювселокальныепеременные', 'яудаляювсеглобальныепеременные'):
        if name == 'яудаляюпеременную':
            for scope in (run.scope.local, run.scope.global_values):
                scope.pop(scope.actual(texts[0]), None)
        else:
            if name != 'яудаляювсеглобальныепеременные':
                run.scope.local.clear()
            if name != 'яудаляювселокальныепеременные':
                run.scope.global_values.clear()
    elif name.startswith('язапоминаюслучайноечисло'):
        lo, hi = (int(texts[0]), int(texts[1])) if len(texts) == 3 else (0, 999999)
        run.set(texts[-1], Decimal(random.randint(lo, hi)))
    elif name.startswith(('явыполняюкодвстроенногоязыка', 'затемявыполняюкодвстроенногоязыка')):
        code = code_text(run, step, texts)
        if 'насервере' in name:
            run.call('execute_code', context='server', code=code, source=True,
                     parameters={'Контекст': value_out_context(run.scope.local), 'КонтекстСохраняемый':
                                 value_out_context(run.scope.global_values)}, timeout=min(run.left(), 3600))
        else:
            run.scope.evaluate(code, statements=True)
    elif name == 'ясоздаюобъектвстроенногоязыкакак':
        if not texts[0].isidentifier():
            raise Failure('invalid_step_arguments', 'A BSL type identifier is required.')
        run.set(texts[1], run.scope.evaluate('Новый ' + texts[0]))
    elif name.startswith('язапоминаюзначениеизтега'):
        tag = texts[0].lstrip('@')
        value = next((t[1:].split('(', 1)[-1].rstrip(')') for t in run.case.tags
                      if t[1:].split('(', 1)[0].casefold() == tag.casefold()), '')
        run.set(texts[1], syntax.unquote(value))
    else:
        raise Failure('unsupported_step', 'This BSL variant requires a Vanessa execution context.')
    return True


def register_caught_error(run, entry, args, step):
    return run.register_caught_error(run.text(args[0]))


def value_out_context(context):
    from ..shared.bsl.language import value_out
    return value_out(context)


def memory_condition(run, name, texts):
    if name == 'тогда':
        return bool(run.scope.evaluate(texts[0]))
    if name == 'явызываюисключение':
        raise Failure('application_error', texts[0])
    if name == 'версияплатформытогда':
        import operator
        functions = {'=': operator.eq, '<>': operator.ne, '>': operator.gt, '<': operator.lt,
                     '>=': operator.ge, '<=': operator.le, 'равна': operator.eq}
        current = run.sessions.target().client.platform_version
        operation, version = texts
        return functions[operation.casefold()](run.R._ver_tuple(current), run.R._ver_tuple(version))
    found, _ = run.scope.lookup(texts[0])
    if name.startswith('несуществует'):
        return not found
    if name.startswith('существует'):
        return found
    raise Failure('unsupported_step', 'Unknown Vanessa memory condition.', **run.step.at())


def variable_equals(run, entry, args, step):
    name_argument, expected_argument = args
    original_name = syntax.unquote(name_argument)
    try:
        name = run.text(name_argument)
    except Failure as exc:
        if exc.result['code'] != 'scenario_variable_missing':
            raise
        name = original_name
    found, actual = run.scope.lookup(name)
    if not found and name != original_name:
        _, actual = run.scope.lookup(original_name)
    expected = run.scope.typed_argument(expected_argument)
    matched = value_equal(actual, expected)
    if step.kind in ('if', 'elseif'):
        return matched
    return run.check(matched, f'Variable {name!r} does not have the expected value.')


def save_to_variable(run, argument, value):
    name = syntax.unquote(argument)
    if name.startswith('$$') and name.endswith('$$'):
        run.set(name[2:-2], value, global_scope=True)
    elif name.startswith('$') and name.endswith('$'):
        run.set(name[1:-1], value)
    else:
        run.set(run.text(argument), value)


def copy_variable(run, entry, args, step):
    source = run.text(args[0])
    local = run.scope.local
    name = local.actual(source)
    if name in local:
        value = local[name]
    else:
        saved = local.get('СохраняемыеЗначения')
        value = saved[source] if saved is not None else None
    save_to_variable(run, args[1], value)
    return True


def remember_file(run, entry, args, step):
    path = run.program.project.resource(run.text(args[0]), step.path)
    save_to_variable(run, args[1], path.read_text(encoding='utf-8-sig'))
    return True


def code_text(run, step, texts):
    if step.doc is not None:
        return run.text(step.doc)
    if step.table:
        return '\n'.join(run.text(row[0]) for row in step.table)
    return texts[0] if texts else ''


def random_value(run, name, texts):
    rng = random.SystemRandom()
    female = 'женск' in name
    if 'фамили' in name:
        value = rng.choice(('Иванов', 'Петров', 'Кузнецов', 'Соколов', 'Смирнов', 'Орлов'))
        if female:
            value += 'а'
    elif 'случайноеимя' in name or 'мужскоеимя' in name or 'женскоеимя' in name:
        value = rng.choice(('Анна', 'Мария', 'Елена', 'Ольга') if female else ('Иван', 'Алексей', 'Андрей', 'Павел'))
    elif 'телефон' in name:
        value = '+7' + ''.join(str(rng.randrange(10)) for _ in range(10))
    elif 'наименование' in name:
        value = rng.choice(('Папка', 'Стол', 'Блокнот', 'Ручка', 'Стул')) + ' ' + str(rng.randrange(1000, 10000))
    elif 'инн' in name:
        personal = 'физического' in name
        digits = [rng.randrange(10) for _ in range(10 if personal else 9)]
        weights = ((7, 2, 4, 10, 3, 5, 9, 4, 6, 8), (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) if personal else (
            (2, 4, 10, 3, 5, 9, 4, 6, 8),)
        for weight in weights:
            digits.append(sum(a * b for a, b in zip(digits, weight)) % 11 % 10)
        value = ''.join(map(str, digits))
    elif 'кпп' in name:
        value = f'{rng.randrange(1000, 10000):04d}01{rng.randrange(1, 1000):03d}'
    elif 'снилс' in name:
        value = f'{rng.randrange(100000000, 1000000000):09d}'
        checksum = sum(int(dig) * weight for dig, weight in zip(value, range(9, 0, -1))) % 101 % 100
        value += f'{checksum:02d}'
    else:
        lo, hi = 0, 90
        if 'старшелет' in name:
            lo, hi = int(texts[0]) + 1, max(90, int(texts[0]) + 1)
        elif 'младшелет' in name:
            hi = max(0, int(texts[0]) - 1)
        elif 'несовершеннолетн' in name:
            hi = 17
        elif 'совершеннолетн' in name:
            lo = 18
        age = rng.randint(lo, hi)
        days = rng.randrange(365)
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        value = today - timedelta(days=age * 365 + days)
    run.set(texts[-1], value)
    return True


def memory_table(run, entry, args, step):
    from .runner import LoopControl

    name = entry.identifier
    if name in ('япрерываюцикл', 'япродолжаюцикл'):
        raise LoopControl('break' if 'прерываю' in name else 'continue')
    if name in ('язадаютаблицустрок', 'ядобавляювтаблицустроки'):
        rows = [value_in(row) for row in syntax.table_dicts(step.table, step=step)]
        label = run.text(args[0])
        if 'добавляю' in name:
            run.scope.required(label).extend(rows)
        else:
            run.set(label, rows)
    elif name == 'ядобавляюэлементкмассивувпамяти':
        target = run.scope.required(run.text(args[1]))
        if not isinstance(target, list):
            raise Failure('invalid_step_arguments', 'The target variable must contain an array.')
        target.append(run.value(args[0]))
    else:
        path = Path(values.text(run.scope.required(run.text(args[0]))))
        run.set(run.text(args[1]), path.stem if 'безрасширения' in name else path.name)
    return True


def loop(run, entry, args, step, *, array_values=False):
    from .runner import LoopControl
    from . import ui_steps

    name = entry.identifier

    def body():
        try:
            run.block(step.children)
        except LoopControl as exc:
            return exc.operation != 'break'
        return True

    if array_values:
        target = run.text(args[0]).translate(_LOOP_VARIABLE_TRANSLATION)
        items = run.value(args[1])
        if isinstance(items, str):
            items = items.split(';')
        if not isinstance(items, list):
            raise Failure('invalid_step_arguments', 'The loop needs an array or a semicolon-separated string.')
        for item in items:
            run.left()
            run.set(target, item)
            if not body():
                break
        return True

    texts = [run.text(a) for a in args]
    if 'покавыражение' in name:
        while run.scope.evaluate(texts[0]) and body():
            run.left()
    elif name == 'втечениесекундявыполняю':
        end = min(run.sessions.deadline, time.monotonic() + seconds(texts[0]))
        while time.monotonic() < end and body():
            run.left()
    elif 'покавтаблице' in name:
        while ui_steps.count(run, texts[0], texts[-2], texts[-1]) and body():
            run.left()
    elif name == 'яделаюраз':
        for index in range(int(texts[0])):
            run.left()
            run.set('НомерИтерации', Decimal(index + 1))
            if not body():
                break
    else:
        target = texts[0] if len(texts) > 1 else 'ТекущаяСтрока'
        if 'файлаjson' in name:
            rows = value_in(json.loads(run.program.project.resource(texts[-1], step.path).read_text(encoding='utf-8-sig')))
        elif 'файлаизкаталога' in name:
            root = run.program.project.resource(texts[-1], step.path, must_exist=False)
            paths = root.rglob('*') if 'подкаталоги' in name else root.iterdir()
            rows = (str(p) for p in paths if p.is_file() and p.resolve().is_relative_to(root))
        elif 'строкифайла' in name:
            rows = run.program.project.resource(texts[-1], step.path).read_text(encoding='utf-8-sig').splitlines()
        elif 'строкитаблицы' in name:
            table = run.value(args[0])
            if isinstance(table, str):
                table = run.scope.feature_values.get(table)
            if not isinstance(table, (list, dict)):
                return _form_table_loop(run, ui_steps, texts, name, body)
            rows = list(table.values()) if isinstance(table, dict) else table
            rows = reversed(rows) if 'обратном' in name else rows
            target = 'ТекущаяСтрока'
        else:
            rows = run.scope.required(texts[-1])
        for row in rows:
            run.left()
            run.set(target, row)
            if isinstance(row, dict):
                for column, value in row.items():
                    run.set(column, value)
            if not body():
                break
    return True


def _form_table_loop(run, ui, arguments, name, body):
    table = ui.find(run, arguments[0], cls='FormTable')
    observed = run.call('read_rows', **table, max_rows=0)
    count = observed.get('row_count')
    if type(count) is not int:
        raise Failure('observation_incomplete', 'The table size needed for the loop is unknown.')
    if count == 0:
        return True
    backwards = 'обратном' in name
    run.call('goto_last_row' if backwards else 'goto_first_row', **table)
    column = arguments[1] if len(arguments) > 1 else None
    position = None
    for iteration in range(count):
        run.left()
        if column is not None:
            cell = run.call('get_cell_text', **table, column=column)
            actual = int(cell['text'].replace(' ', '').replace('\u00a0', ''))
            if position is not None and actual != position:
                raise Failure('observation_incomplete', 'The table cursor did not reach the expected row.')
            position = actual
        if not body() or iteration + 1 == count:
            break
        if column is not None:
            position += -1 if backwards else 1
            move = run.call('goto_row', **table, fields={column: str(position)}, direction='up' if backwards else 'down')
            run.check(move.get('found') is True, 'The next numbered row was not found.')
        else:
            run.call('goto_previous_row' if backwards else 'goto_next_row', **table)
    return True


def clients(run, entry, args, step):
    name = entry.identifier
    texts = [run.text(a) for a in args]
    profile = texts[0] if texts else ''
    sessions = run.sessions
    if name.startswith('язакрываю'):
        sessions.close(profile)
    elif 'синоним' in name:
        sessions.alias(profile)
    elif name == 'заполняюсписоктаблицыданныеклиентовтестирования':
        sessions.prepare_demo_profiles()
    elif name == 'ячитаюданныетекущегопрофиляклиентатестирования':
        for field, value in sessions.current_profile().items():
            run.set(field, value, global_scope=True)
    elif name == 'втаблицеклиентовтестированияяактивизируюстроку':
        sessions.select_profile_row(profile)
    elif 'копирую' in name:
        target, overrides = _client_settings(run, step)
        sessions.copy_profile(target, overrides)
    elif 'активизирую' in name:
        sessions.select(profile)
        if 'окно' in name or name == 'яактивизируюtestclient':
            run.call('activate_window')
    else:
        overrides = {}
        if name.startswith('яоткрылсеансtestclientотимени'):
            profile = ''
            overrides.update(user=texts[0], password=texts[1])
        elif len(texts) >= 3 and ('парол' in name or 'логин' in name):
            overrides.update(user=texts[1], password=texts[2])
        if 'спараметрами' in name:
            profile, configured = _client_settings(run, step)
            overrides.update(configured)
        for field, value in overrides.items():
            if value and ('парол' in field.casefold() or 'password' in field.casefold()):
                run.mask.items.add(values.text(value))
        existing = 'ужезапущенн' in name
        options = dict(connect=True, launch=not existing, overrides=overrides)
        if existing and 'втечениесекунд' in name:
            duration = async_timeout(run, step, texts[-1])
            deadline = time.monotonic() + duration
            last_error = None

            def connect():
                nonlocal last_error
                if time.monotonic() >= deadline:
                    return False
                try:
                    sessions.select(profile, **options, connect_deadline=deadline)
                except Failure as exc:
                    if exc.result.get('code') != 'connection_failed':
                        raise
                    last_error = exc
                    return False
                return True

            if not run.poll(duration, connect, interval=1):
                raise last_error or Failure('connection_failed', 'The running test client was not connected in time.')
        else:
            sessions.select(profile, **options, single_database='одиннаинформационнуюбазу' in name,
                            clean_windows=name == 'язапускаюсценарийоткрытияtestclientилиподключаюужесуществующий')
    return True


def _client_settings(run, step):
    settings = syntax.table_dicts(step.table, step=step)
    if len(settings) != 1:
        raise Failure('invalid_step_arguments', 'Provide a single row of client settings beneath the header.')
    overrides = {name: run.value(value) for name, value in settings[0].items() if value != ''}
    profile = setting(overrides, 'Имя подключения', 'Имя', 'Name', 'ИмяКлиента', 'ИмяПрофиля', default='')
    return values.text(profile), overrides


def require_commands(run):
    if run.sessions.execution is None and not run.R._call_logging.enabled('TC1C_VANESSA_ALLOW_COMMANDS', 'false'):
        raise Failure('dependency_unavailable', 'External commands require the configured Vanessa command allowance.')


def command(run, entry, args, step):
    require_commands(run)
    capture = 'сохраняюрезультат' in entry.identifier
    command_text = code_text(run, step, [run.text(a) for a in args])
    if not command_text.strip():
        raise Failure('invalid_step_arguments', 'The system command is empty.')
    run.mask.items.add(command_text)
    with tempfile.TemporaryFile() as output, tempfile.TemporaryDirectory(prefix='testpilot-vanessa-') as scratch:
        launch = command_text
        shell = True
        if os.name == 'nt' and ('\n' in command_text or '\r' in command_text):
            script = Path(scratch) / 'scenario.cmd'
            script.write_bytes(('@echo off\r\n@chcp 65001 >nul\r\n' + '\r\n'.join(command_text.splitlines()) + '\r\n').encode('utf-8'))
            launch = [os.environ.get('COMSPEC') or 'cmd.exe', '/d', '/c', str(script)]
            shell = False
        process = subprocess.Popen(launch, cwd=step.path.parent, shell=shell, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=os.name != 'nt',
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            process.wait(timeout=run.left())
        except (subprocess.TimeoutExpired, Failure) as exc:
            if os.name == 'nt':
                import psutil
                try:
                    for child in reversed(psutil.Process(process.pid).children(recursive=True)):
                        try:
                            child.kill()
                        except psutil.NoSuchProcess:
                            pass
                except psutil.NoSuchProcess:
                    pass
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            raise Failure('scenario_timeout', 'The Vanessa system command timed out.') from exc
        if capture:
            output.seek(0)
            run.set(run.text(args[1]), output.read().decode('utf-8', errors='replace').strip())
    return True


def clipboard(run, entry, args, step):
    from . import ui_steps

    texts = [run.text(a) for a in args]
    name = entry.identifier
    if 'значениебуфераобменавпеременную' in name:
        value = run.call('get_clipboard_text')['text']
        if value:
            run.mask.items.add(value)
        run.set(texts[0], value)
    elif 'вставляю' in name:
        target = ui_steps.find(run, texts[0], named=True)
        value = run.call('get_clipboard_text')['text'] or ''
        if value:
            run.mask.items.add(value)
        run.call('input_text', **target, text=value)
    else:
        named = 'сименем' in name
        if len(texts) == 2:
            target = ui_steps.find(run, texts[0], cls='FormTable')
            value = run.call('get_cell_text', **target, column=texts[1])['text']
        else:
            target = ui_steps.find(run, texts[0], named=named)
            value = run.call('get_text', **target)['text']
        if value:
            run.mask.items.add(value)
        run.call('set_clipboard_text', text=value)
    return True


def files(run, entry, args, step):
    name = entry.identifier
    texts = [run.text(a) for a in args]
    project = run.program.project
    if 'снимок' in name or 'скриншот' in name:
        return run.call('get_screenshot', filename=texts[-1], return_image=False)
    if 'сравн' in name:
        left, right = (project.resource(t, step.path) for t in texts[:2])
        return run.check(left.read_bytes() == right.read_bytes(), 'The specified files differ.')
    path = project.resource(texts[0], step.path, must_exist=False)
    if 'ждупоявления' in name:
        return run.check(run.poll(seconds(texts[-1]), path.is_file), 'The specified file did not appear.')
    if 'не существует' in name or 'несуществует' in name:
        return run.check(not path.exists(), 'The specified path exists.')
    if 'существует' in name:
        return run.check(path.exists(), 'The specified path does not exist.')
    if not path.is_file():
        raise Failure('dependency_unavailable', 'The specified project file is unavailable.')
    if 'размер' in name:
        run.set(texts[-1], Decimal(path.stat().st_size))
    else:
        content = path.read_text(encoding='utf-8-sig')
        if 'запоминаю' in name:
            run.set(texts[-1], content)
        elif 'несодержит' in name:
            return run.check(texts[-1] not in content, 'The text occurs in the specified file.')
        else:
            return run.check(texts[-1] in content, 'The text is absent from the specified file.')
    return True
