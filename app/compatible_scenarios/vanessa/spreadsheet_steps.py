"""Vanessa steps addressing a spreadsheet-document field by its form element name."""

from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath, PureWindowsPath
from uuid import uuid4

from _mxl_reader import coordinates

from ..errors import Failure
from . import syntax, values
from .language_steps import async_timeout, save_to_variable


_MOVES = {'вверх': (-1, 0), 'вниз': (1, 0), 'влево': (0, -1), 'вправо': (0, 1)}


def _matches(actual, expected, *, pattern=False, contains=False, insensitive=False):
    if insensitive:
        actual, expected = actual.casefold(), expected.casefold()
    if not pattern:
        return expected in actual if contains else actual == expected
    return syntax.matches_mask(actual, expected)


def _client_mxl_path(run):
    import _reference_files as files

    session = run.sessions.target()
    with run.sessions.context(session):
        local = session.entry.host == '127.0.0.1'
        root = files._configured_root(run.R, session.client, local)
        if root is None and local:
            root = str(files.test_root())
        if root is None:
            raise Failure('dependency_unavailable', 'Set a client test directory for this document comparison.')
        directory = PureWindowsPath(root) if PureWindowsPath(root).drive else PurePosixPath(root)
        return str(directory / f'vanessa-{uuid4().hex}.mxl')


def _target(run, label):
    from .ui_steps import _one, address, candidates

    objects = candidates(run, label, named=True, cls='EditField')
    return address(_one([obj for obj in objects if obj.get('type') == 'SpreadsheetDocumentField'],
                        f'Cannot resolve the spreadsheet field named {label!r}.'))


def remember_current_area(run, entry, raw_args, step):
    from .ui_steps import _find_after_form_opens

    label = run.text(raw_args[0])
    target = _find_after_form_opens(run, lambda: _target(run, label))
    if entry.identifier == 'язапоминаюадрестекущейячейкивпеременную':
        value = run.call('get_current_area_address', **target).get('address')
    else:
        value = run.call('get_current_area_text', **target).get('text')
    if not isinstance(value, str):
        raise Failure('observation_incomplete', 'The current spreadsheet area could not be read.')
    save_to_variable(run, raw_args[1], value)
    return True


def _area_arguments(area):
    if area is None:
        return {}
    if all(coordinates(point) for point in area.split(':', 1)):
        return {'area': area}
    return {'area_name': area}


def _pages(run, source):
    dimensions = None
    arguments = dict(source)
    addresses = set()
    while True:
        page = run.call('read_document', **arguments, max_cells=10000)
        if page.get('coverage_complete') is False or page.get('unavailable_cells'):
            raise Failure('observation_incomplete', 'The spreadsheet has cells with unavailable text.')
        size = page.get('dimensions')
        if dimensions is not None and size != dimensions:
            raise Failure('observation_incomplete', 'The document dimensions changed while reading.')
        dimensions = size
        yield page
        if page.get('complete') is True:
            return
        cursor = page.get('next_address')
        if not coordinates(cursor) or cursor in addresses:
            raise Failure('observation_incomplete', 'The spreadsheet read cannot be continued.')
        addresses.add(cursor)
        export = page.get('export_id')
        if export:
            arguments = {key: value for key, value in source.items() if key in ('area', 'area_name')}
            arguments.update(read_mode='export', export_id=export)
        arguments['start_address'] = cursor


def _grid(run, source):
    rows = {}
    for page in _pages(run, source):
        for row in page.get('rows', ()):
            cells = rows.setdefault(row['row'], {})
            for cell in row['cells']:
                position = coordinates(cell['address'])
                if position is None or not isinstance(cell.get('text'), str):
                    raise Failure('observation_incomplete', 'A spreadsheet cell presentation is unavailable.')
                cells[position[1]] = cell['text'].replace('\n', '\\n')
    return rows, page.get('dimensions') or {}, (page.get('resolved_area') or {}).get('bounds')


def _matrix(run, source):
    rows, dimensions, bounds = _grid(run, source)
    if 'area' in source:
        points = source['area'].split(':', 1)
        top, left = coordinates(points[0])
        bottom, right = coordinates(points[-1])
        bottom = min(bottom, dimensions.get('rows', bottom))
        right = min(right, dimensions.get('columns', right))
    elif 'area_name' in source:
        if not bounds or len(bounds) != 4:
            raise Failure('observation_incomplete', 'The bounds of the named spreadsheet area are unavailable.')
        top, left, bottom, right = bounds
    elif rows:
        top, bottom = min(rows), max(rows)
        left = min(min(row) for row in rows.values())
        right = max(max(row) for row in rows.values())
    else:
        return []
    columns = range(left, right + 1)
    return [[rows.get(number, {}).get(col, '') for col in columns] for number in range(top, bottom + 1)]


def _check_column(run, source, title, raw_expected, operation):
    from .ui_steps import _compare, _normalize_spaces, _same_spaces

    rows, dimensions, _ = _grid(run, source)
    header = next(((number, column) for number, row in sorted(rows.items()) for column, cell in sorted(row.items())
                   if title.casefold() in cell.casefold()), None)
    if header is None:
        raise Failure('target_not_found', 'The spreadsheet column header was not found.', column=title)
    height = dimensions.get('rows')
    if type(height) is not int:
        raise Failure('observation_incomplete', 'The spreadsheet height is unavailable.')
    first, column = header
    normalize = _same_spaces(run)
    expected = run.value(raw_expected)
    if operation is None:
        operation = '='
        expected = values.text(expected)
    else:
        operation = run.text(operation)
        if type(expected) in (int, float, Decimal) or raw_expected[:1] not in ('"', "'"):
            try:
                expected = Decimal(values.text(expected).replace(',', '.'))
            except InvalidOperation:
                expected = values.text(expected)
    if isinstance(expected, str):
        expected = _normalize_spaces(expected, normalize)
    for number in range(first + 1, height + 1):
        run.program.project.deadline()
        cell = rows.get(number, {}).get(column, '')
        actual = _normalize_spaces(cell, normalize)
        if isinstance(expected, Decimal):
            try:
                actual = Decimal(cell.replace('\xa0', '').replace(',', '.'))
            except InvalidOperation:
                return run.check(False, 'A spreadsheet column cell is not numeric.', row=number, actual=cell)
        if not _compare(actual, expected, operation):
            return run.check(False, 'A spreadsheet column cell did not match.', row=number, actual=cell)
    return True


def _text(run, target, area):
    response = run.call('get_area_text', **target, area=area, allow_failure=True)
    if response.get('ok') and isinstance(response.get('text'), str):
        return response['text']
    position = coordinates(area)
    if position and response.get('ok') and response.get('value_status') == 'unavailable':
        page = run.call('read_document', **target, area=area, max_cells=1)
        dimensions = page.get('dimensions', {})
        if (page.get('complete') is True and position[0] <= dimensions.get('rows', 0)
                and position[1] <= dimensions.get('columns', 0)):
            return next((cell['text'] for row in page['rows'] for cell in row['cells']), '')
    raise Failure(response.get('code', 'observation_incomplete'),
                  response.get('error', 'The spreadsheet cell text is unavailable.'))


def _status(run, target):
    result = run.call('get_state_presentation', **target, structured=True)
    if result.get('state_status') == 'absent':
        return ''
    presentation = result.get('presentation')
    if not isinstance(presentation, dict) or not isinstance(presentation.get('text'), str):
        raise Failure('observation_incomplete', 'The spreadsheet state is unavailable.')
    return presentation['text']


def _move(run, target, name, distance):
    selected = run.call('get_current_area_address', **target).get('address')
    position = coordinates((selected or '').rsplit(':', 1)[-1])
    if position is None:
        raise Failure('observation_incomplete', 'The selected spreadsheet cell is unavailable.')
    row_delta, column_delta = next(delta for direction, delta in _MOVES.items() if name.endswith(direction))
    count = int(distance)
    row, col = position[0] + count * row_delta, position[1] + count * column_delta
    if row < 1 or col < 1:
        raise Failure('invalid_step_arguments', 'The requested spreadsheet cell is outside the document.')
    return run.call('set_current_area', **target, address=f'R{row}C{col}')


def _find_cell(run, target, text, patterns):
    from .ui_steps import _normalize_spaces, _same_spaces

    same_spaces = _same_spaces(run)
    search = _normalize_spaces(text, same_spaces)
    for page in _pages(run, target):
        for row in page['rows']:
            for cell in row['cells']:
                actual = _normalize_spaces(cell['text'], same_spaces)
                if _matches(actual, search, pattern=patterns, insensitive=True):
                    return cell['address']
    raise Failure('assertion_failed', 'The spreadsheet does not contain a matching cell.')


def _row_checks(run, actual, expected, name):
    from .ui_steps import _normalize_spaces, _same_spaces

    patterns = 'пошаблону' in name
    same_spaces = _same_spaces(run)

    includes = 'содержитстроки' in name

    def row_matches(row, wanted):
        widths_match = len(row) <= len(wanted) if includes else len(row) == len(wanted)
        return widths_match and all(
            target == '*' or _matches(_normalize_spaces(value.strip(' '), same_spaces),
                                      _normalize_spaces(target.strip(' '), same_spaces), pattern=patterns)
            for value, target in zip(row, wanted))

    if includes:
        matched = all(any(row_matches(row, wanted) for row in actual) for wanted in expected)
        if 'только' in name:
            matched = matched and all(any(row_matches(row, wanted) for wanted in expected) for row in actual)
    else:
        matched = len(actual) == len(expected) and all(row_matches(row, wanted) for row, wanted in zip(actual, expected))
    return run.check(matched, 'The spreadsheet rows differ from the expected rows.')


def spreadsheet(run, entry, raw_args, step):
    from .ui_steps import _layout_path, _normalize_spaces, _same_spaces, verdict

    name = entry.identifier
    args = [run.text(a) for a in raw_args]
    same_spaces = _same_spaces(run)
    patterns = 'пошаблону' in name
    if name in ('явключаючтениетабличныхдокументовтолькопоячейкам', 'явыключаючтениетабличныхдокументовтолькопоячейкам'):
        run.set('ТабличныеДокументыТолькоПоЯчейкам', name.startswith('явключаю'))
        return True
    if name == 'значениятабличныхдокументовравны':
        references = [row[0] for row in run.table() if row]
        if len(references) < 2:
            raise Failure('invalid_step_arguments', 'Supply at least two spreadsheet variable names.')
        first, *others = [run.scope.required(ref) for ref in references]
        return run.check(all(value == first for value in others), 'The saved spreadsheets differ.')

    area = args.pop(0) if name.startswith('областьтабличногодокумента') else None
    label, *rest = args
    source = {'source_filename': str(run.program.project.resource(label, step.path)), 'read_mode': 'export'} if (
        'содержитзначения' in name and ('/' in label or '\\' in label)) else _target(run, label)

    if 'текстнаходитсявпределах' in name:
        fits = run.call('text_within_area_bounds', **source, area=rest[0]).get('fits')
        if type(fits) is not bool:
            raise Failure('observation_incomplete', 'Could not verify the spreadsheet cell bounds.')
        return run.check(fits, 'The cell text does not fit in the area.')
    if 'входитвобъединеннуюобласть' in name:
        result = run.call('included_in_merged_area', **source, address=rest[0])
        return run.check(bool(result.get('merged_area')) != ('невходит' in name), 'The merged area differs.')
    if 'двойнойклик' in name:
        return run.call('begin_edit_current_area', **source)
    if 'вменюрасшифровки' in name:
        return run.call('execute_choice_from_menu', **source, index=rest[0])
    if 'содержащ' in name and 'ячейк' in name:
        address = _find_cell(run, source, rest[0], patterns)
        if 'запоминаю' in name:
            run.set(rest[1], address)
            return True
        return run.call('set_current_area', **source, address=address)
    if any(name.endswith('ячеек' + direction) for direction in _MOVES):
        return _move(run, source, name, rest[0])
    if 'перехожукячейке' in name or 'выделяюобласть' in name:
        return run.call('set_current_area', **source, address=rest[0])
    if 'ввожутекст' in name:
        started = run.call('begin_edit_current_area', **source)
        if started.get('window_changed') is True or started.get('edit_mode') is False:
            raise Failure('spreadsheet_edit_unavailable', 'The cell did not enter text editing.')
        run.call('input_text', **source, text=rest[-1], finish=False)
        return run.call('end_edit_current_area', **source)
    if 'состояни' in name:
        if name.startswith('язапоминаю'):
            run.set(rest[0], _status(run, source))
            return True
        if 'яжду' in name:
            matched = run.poll(async_timeout(run, step, rest[-1]), lambda: _status(run, source) == rest[0],
                               interval=1, initial_delay=1)
        else:
            matched = _status(run, source) == rest[0]
        return run.check(matched, 'The spreadsheet state differs.')
    if 'ячейкасадресомравна' in name or 'ячейкастанетравна' in name or 'заполнитсяячейка' in name:
        def verify():
            actual = _normalize_spaces(_text(run, source, rest[0]), same_spaces)
            if 'заполнится' in name:
                return bool(actual.strip())
            expected = _normalize_spaces(rest[1], same_spaces)
            return _matches(actual, expected, pattern=patterns)

        matched = (run.poll(async_timeout(run, step, rest[-1]), verify, interval=1, initial_delay=1)
                   if 'яжду' in name else verify())
        return run.check(matched, 'The spreadsheet cell text differs.')
    if name.startswith('язапоминаюзначениеячейки'):
        run.set(rest[1], _text(run, source, rest[0]))
        return True

    if 'значенияобластей' in name or 'строкивобластях' in name:
        expected = run.table(step)
        if not expected or any(len(row) != 2 for row in expected):
            raise Failure('invalid_step_arguments', 'Supply a two-column table of area names and values.')
        for address, value in expected:
            actual = _normalize_spaces(_text(run, source, values.text(address)), same_spaces)
            wanted = _normalize_spaces(values.text(value).replace('\\n', '\n'), same_spaces)
            run.check(_matches(actual, wanted, pattern=patterns, contains='строкивобластях' in name),
                      'The named spreadsheet area text differs.', area=address)
        return True
    if 'значениявколонке' in name:
        operation = raw_args[-2] if 'соответствуютусловию' in name else "'<>'" if 'неравно' in name else None
        return _check_column(run, source, rest[0], raw_args[-1], operation)

    region = _area_arguments(area)
    if 'area_name' in region and run.scope.local.get('ТабличныеДокументыТолькоПоЯчейкам'):
        raise Failure('dependency_unavailable', 'A named spreadsheet range needs a document export.')
    if 'макет' in name:
        baseline = _layout_path(run.program.project, rest[-1], step)
        if 'изображения' in name:
            compared = run.call('compare_document', **source, baseline_filename=str(baseline),
                                filename=_client_mxl_path(run), compare=['images'], allow_failure=True,
                                timeout=min(120, run.left()))
            return run.check(verdict(compared), 'The spreadsheet images differ from the baseline.')
        expected = _matrix(run, {'source_filename': str(baseline), 'read_mode': 'export'})
    else:
        expected = [[values.text(cell).replace('\n', '\\n') for cell in row] for row in run.table(step)]

    if 'area_name' in region:
        source = dict(source, read_mode='export', filename=_client_mxl_path(run))
    if not region and 'key' in source and getattr(run, 'layout_bounds', None) is not None:
        version = getattr(run.sessions.target().client, 'platform_version', None)
        native_dimensions = version and tuple(int(part) for part in version.split('.')[:3]) >= (8, 3, 13)
        if not native_dimensions:
            row, col, height, width = run.layout_bounds
            region = dict(area=f'R{row}C{col}:R{row + height - 1}C{col + width - 1}')
    actual = _matrix(run, {**source, **region})
    if 'сталпустым' in name:
        return run.check(not actual, 'The spreadsheet is not empty.')
    if name.startswith('язапоминаюзначениетабличногодокумента'):
        run.set(rest[0], actual)
        return True
    if 'содержитзначения' in name:
        cells = [_normalize_spaces(cell, same_spaces).casefold() for row in actual for cell in row]
        matches = [any(_normalize_spaces(row[0], same_spaces).casefold() in cell for cell in cells)
                   for row in expected if row]
        return run.check(not any(matches) if 'несодержит' in name else all(matches),
                         'The spreadsheet content check failed.')
    if 'содержитстроки' in name or any(part in name for part in ('равн', 'равен', 'соответствуетмакету')):
        return _row_checks(run, actual, expected, name)
    raise Failure('unsupported_step', 'This spreadsheet step variant is unavailable.')
